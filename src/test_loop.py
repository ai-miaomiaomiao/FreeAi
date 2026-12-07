#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试模式的**外围驱动器**：无人值守地一条条往下跑用例。

## 为什么需要它

`test` 智能体（`modes/test.json`）的流程是 prepare → test ↔ doc → deliver，
每跑完一条用例要 2 跳（test → doc → test）。

它最初存在的理由是抹平内核的阶段跳转上限（当时 `MAX_HOPS = 24`，即一条
消息最多跑十来条用例）。那个上限已经删掉，内核现在**不限跳数**，一条消息
可以一路跑到底 —— 所以这里的定位从「必须的外壳」降级成**可选的外壳**。
留着的理由换成两条：跨消息续跑（上游偶发断流、进程重启后能接着跑）和
把每条用例的过程记成一份日志。逻辑本身不动。

用户要的是「24 小时不停、直到这份 md 完整走一遍」，所以这里的做法是：
每轮结束 → 读一次 `.ai/test/plan.json` → 还有 pending 就再发一句
「继续下一条」。

## 凭什么能续跑

进度全在 `.ai/test/plan.json` 里（prepare 那一步建的，test 每跑完一条回写
status）。每一轮新消息都从 `entry_stage = prepare` 重进，prepare 的提示词第一句
就是「plan.json 存在就直接读它续跑」，所以跨消息接得上。

## 职责边界

- 只管**发消息 + 判停 + 记日志**，不碰设备、不跑用例、不改被测工程
  （那些是智能体在流程里做的事）。
- 只 import `cli` 的 `Client / load_cfg / base_url`，不改 `cli.py`。
- 确认卡片（`run_command` 的危险命令确认）**一律按拒绝回答**：无人值守时
  自动放行等于把用户的手点没了。拒绝用的是卡片上的真实选项「拒绝执行」，
  免得白等到超时。

用法见 `test_loop.bat`；参数见 `--help`。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cli  # noqa: E402  —— 同目录，只借它的 HTTP 客户端与配置读取

#: 相对**测试根**（不是本工程根！）的进度文件。prepare 那一步创建，test 回写。
PLAN_REL = os.path.join(".ai", "test", "plan.json")
LOG_REL = os.path.join(".ai", "test", "loop.log")
#: bat 落盘日志的目录。驱动器扫这里面的 `VERDICT=` 来回写状态。
LOGS_REL = os.path.join(".ai", "test", "logs")
#: 给人读的产物都放这儿（用户点名的位置）：`测试结果/cases/<id>-<标题>.md`
#: 和 `测试结果/<用例集>_<年>_<月日>_<时分>测试结果.md`。
RESULT_REL = "测试结果"
#: 相对测试根的用例小结目录（doc 阶段写这里）。
CASES_REL = os.path.join(RESULT_REL, "cases")
#: 失败用例的日志归档目录（相对测试根）：`测试日志/<用例集>/<YYYYMMDD>/`。
#: 只归档 status=fail 的用例 —— 归档是给「报缺陷」用的，PASS/SKIP 不占地方。
FAILLOG_REL = "测试日志"

#: 脚本末行约定的判定行：`VERDICT=PASS 原因`。
VERDICT_RE = re.compile(r"VERDICT\s*=\s*(PASS|FAIL|SKIP)\b[ \t]*(.*)", re.I)
#: 日志文件名**开头**的用例号：`01-launch_speed.txt` → `01`，`13b-probe.log` → `13`。
LOG_ID_RE = re.compile(r"^(?:t_)?(\d{1,3})")
#: 夹在名字**中间**的用例号：`case_01.log` / `case-13.log` / `t_05_scan.bat`
#: → 01 / 13 / 05。实测测试脚本自己写的是 `case_%s.log`
#: （`测试脚本/项目脚本/KC1J0101-V80/kclib.py:280`），只认「数字开头」会一条都扫不到。
LOG_MID_ID_RE = re.compile(r"(?:^|[_\-.])(\d{1,3})(?=[_\-.]|$)")
#: 脚本的收尾行：`===== case 01 end rc=0 =====`。打了这句却没打 VERDICT，
#: 说明脚本跑完了但没下判定 —— 按 FAIL 落账，否则状态永远停在 pending。
END_RE = re.compile(r"case\s+(\S+)\s+end\s+rc=(-?\d+)", re.I)
#: 认这两种日志后缀：`.txt` 是提示词里写的约定，`.log` 是实测写法（kclib 自己 tee）。
LOG_SUFFIX = (".txt", ".log")
#: VERDICT → plan.json 的 status。
STATUS_OF = {"PASS": "done", "FAIL": "fail", "SKIP": "skip"}
#: 见过的非标准写法 → 标准值。`stages.json` 只允许 pending/doing/done/fail/skip，
#: 但实测 AI 写出过 `pass`（`D:\test\.ai\test\plan.json` 里 17 条都是），
#: 而 `pass` 既不在 done 里也不在 pending 里 —— 计数会漏成 0。这里统一掰回来。
STATUS_ALIAS = {"pass": "done", "passed": "done", "ok": "done",
                "success": "done", "finished": "done",
                "failed": "fail", "error": "fail", "ng": "fail",
                "skipped": "skip", "na": "skip", "n/a": "skip"}


def _norm_status(v) -> str:
    """把 status 掰成五个标准值之一（不认识的原样返回，交给调用方判断）。"""
    s = str(v or "pending").strip().lower() or "pending"
    return STATUS_ALIAS.get(s, s)

#: 一轮最多等多久（秒）。内核已经不限阶段跳数，一条消息可能跑很久；
#: 900 秒（cli 的默认）明显不够，这里给 1 小时，超了就按「这轮没跑完」处理
#: （不判失败，下一轮接着发「继续下一条」）。
ROUND_TIMEOUT = 3600.0

#: 确认卡片的拒绝文案。必须与 `agent_actions._CONFIRM_OPTIONS` 里的一致
#: （那五个选项是封闭集合，语义完全靠字面值）。
REJECT = "拒绝执行"


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
class Log:
    """同时往 stderr 和 `.ai/test/loop.log` 写 —— 24 小时跑完必须能回查。"""

    def __init__(self, path: str):
        self.path = path
        self.fh = None
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self.fh = open(path, "a", encoding="utf-8")
        except OSError as e:                    # noqa: BLE001
            cli.say("[warn] 日志打不开（%s），只写屏幕：%s" % (path, e))

    def __call__(self, msg: str) -> str:
        line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
        cli.say(line)
        if self.fh:
            try:
                self.fh.write(line + "\n")
                self.fh.flush()
            except OSError:
                pass
        return line

    def close(self) -> None:
        if self.fh:
            try:
                self.fh.close()
            except OSError:
                pass
            self.fh = None


# ---------------------------------------------------------------------------
# plan.json
# ---------------------------------------------------------------------------
#: 算「还没跑完」的状态。doing 也算：上一轮跑到一半被打断就停在这里，
#: 当成 pending 重新跑一遍，比漏掉一条强。
OPEN_STATUS = ("pending", "doing")


def read_plan(root: str) -> dict | None:
    """读进度。没有文件返回 None，读坏了返回 {"error": ...}。"""
    path = os.path.join(root, PLAN_REL)
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:          # noqa: BLE001
        return {"error": "%s: %s" % (type(e).__name__, e)}
    cases = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(cases, list):
        return {"error": "plan.json 里没有 cases 数组"}
    counts = {}
    remaining = []
    for c in cases:
        if not isinstance(c, dict):
            continue
        st = _norm_status(c.get("status"))
        counts[st] = counts.get(st, 0) + 1
        if st in OPEN_STATUS:
            remaining.append("%s %s" % (c.get("id") or "?", c.get("title") or ""))
    #: 指纹：只由 (id, status) 组成。用它判断「这一轮有没有推进」——
    #: 用例内容变了但状态没变的，不算推进（否则原地打转会被当成有进展）。
    fp = tuple(sorted((str(c.get("id") or ""), _norm_status(c.get("status")))
                      for c in cases if isinstance(c, dict)))
    return {"total": len(cases), "counts": counts, "remaining": remaining,
            "fp": fp, "path": path, "md": str(data.get("md") or "")}


def resolve_root(ws: str) -> str:
    """定位**测试根**（`plan.json` / `logs` / `测试结果` 都相对它）。

    `D:\\web_bk` 是智能体自己的代码目录，测试数据在 `D:\\test` —— 两者不是
    一回事。以前这里回落到 `cli.project_root()`，于是驱动器一直在
    `D:\\web_bk\\.ai\\test\\plan.json` 上读一个不存在的文件：进度恒空 →
    指纹恒 stale → 三轮回 rc=4 退出，而那 20 条用例其实跑在 `D:\\test` 上。

    顺序（先到先用）：`--ws` → 环境变量 `AGENT_TEST_ROOT` →
    `agent_config.json` 的 `test_root` → 从 `test_script_dir` 逐级向上找带
    `.ai/test/plan.json` 的那一级 → 都没有返回空串，由调用方报错，**不再
    静默回落到本工程**。
    """
    for cand in (ws, os.environ.get("AGENT_TEST_ROOT") or ""):
        if cand.strip():
            return os.path.abspath(cand.strip())

    script = script_dir()
    cfg_root = ""
    try:
        with open(os.path.join(cli.project_root(), "agent_config.json"),
                  "r", encoding="utf-8-sig") as f:
            data = json.load(f) or {}
        cfg_root = str(data.get("test_root") or "").strip()
        script = script or str(data.get("test_script_dir") or "").strip()
    except (OSError, ValueError):               # noqa: BLE001
        pass
    if cfg_root:
        return os.path.abspath(cfg_root)

    here = os.path.abspath(script) if script else ""
    for _ in range(6):                          # 最多往上爬 6 级，防死循环
        if not here:
            break
        if os.path.isfile(os.path.join(here, PLAN_REL)):
            return here
        parent = os.path.dirname(here)
        if parent == here:
            break
        here = parent
    return ""


def case_set_name(plan: dict | None) -> str:
    """用例集名：plan.json 的 `md` 去掉目录和扩展名。

    `.../KC1J0101-V80.md` → `KC1J0101-V80`。报告的 `<用例集>_<日期>_<时分>测试结果.md`
    和归档目录 `测试日志/<用例集>/<日期>/` 都用它，所以抽出来共用一份解析。
    """
    if isinstance(plan, dict):
        md = str(plan.get("md") or "").replace("\\", "/")
        if md:
            return os.path.splitext(os.path.basename(md))[0]
    return ""


def report_path(root: str, plan: dict | None = None,
                stamp: str | None = None) -> str:
    """人读报告的落盘路径：`测试结果/<用例集>_<年>_<月日>_<时分>测试结果.md`。

    用例集名见 `case_set_name`，时间用当下，所以是
    `KC1J0101-V80_2026_1105_1740测试结果.md` 这种。**带到分钟**：同一天
    常跑好几轮（改脚本重跑、补测），只到日的话第二轮要么盖掉第一轮，
    要么被迫往同一份里追加，翻起来分不清哪段是哪一轮。
    `stamp` 只给测试 / 外部固定时间用，默认取当前时间。
    """
    stamp = stamp or time.strftime("%Y_%m%d_%H%M")
    return os.path.join(root, RESULT_REL,
                        "%s_%s测试结果.md" % (case_set_name(plan) or "测试",
                                            stamp))


def find_report(root: str, plan: dict | None = None,
                since: float = 0.0) -> tuple:
    """找**已经生成**的报告：按 `<用例集>_*测试结果.md` 取 mtime 最新的一份。

    为什么要它：报告名带分钟，`report_path()` 每轮算出来的都不一样，
    拿它去做 `os.path.isfile()` 判「报告生成了没有」会永远判否 ——
    那样 `main` 会一直发「去写报告」，而 deliver 写的是另一个名字。
    所以判停要反过来找文件，`since` 用来排除上一轮留下的旧报告
    （`main` 传的是本进程的 `started`）。
    返回 `(路径, mtime)`；一份都没找到时返回 `(None, 0.0)`。
    """
    base = case_set_name(plan) or "测试"
    best, best_mt = None, 0.0
    pat = os.path.join(root, RESULT_REL, glob.escape(base) + "_*测试结果.md")
    for p in glob.glob(pat):
        try:
            mt = os.path.getmtime(p)
        except OSError:
            continue
        if mt + 1e-6 < since:                    # 上一轮的旧报告，不算
            continue
        if mt > best_mt:
            best, best_mt = p, mt
    return best, best_mt


def _case_key(cid) -> str:
    """用例号归一：`1` / `01` / `01 ` 都当成 `01`。"""
    s = str(cid or "").strip()
    return s.zfill(2) if s.isdigit() else s.lower()


def _case_of_name(nm: str) -> str:
    """从日志文件名里挖用例号，挖不到返回空串。

    `01-launch_speed.txt` / `13b-probe.log` → `01` / `13`（数字开头，见 LOG_ID_RE）；
    `case_01.log` / `t_05_scan.bat` → `01` / `05`（夹在中间，见 LOG_MID_ID_RE）。
    两个都试一遍是有代价的教训：以前只 match 开头，脚本写 `case_01.log`
    时 18 个日志一个都认不出来。
    """
    stem = os.path.splitext(str(nm or ""))[0].strip()
    for rex in (LOG_ID_RE, LOG_MID_ID_RE):
        m = rex.match(stem) or rex.search(stem)
        if m:
            return _case_key(m.group(1))
    return ""


def scan_verdicts(root: str) -> dict:
    """扫 `<root>/.ai/test/logs/*.txt|*.log`，取每个用例号**最后一条** `VERDICT=`。

    返回 `{"01": {"verdict": "PASS", "note": "...", "log": "...", "mtime": ...}}`。
    同一用例号有多个日志时取 mtime 最新的那条 —— 后跑的才是最终结论。

    两条实测踩过的坑（见 `md/测试模式VERDICT扫不到导致零落账.md`）：
    - 只认 `.txt` + 「文件名数字开头」时，脚本自己写的 `case_01.log`
      （`kclib.py:280`）两道过滤全挂 → 20 条用例 0 条落账；
    - 日志里只有 `===== case 01 end rc=0 =====`、没有 VERDICT 时，以前直接
      continue → status 永远 pending、`--stale` 检测也跟着失效。现在按 **FAIL**
      落账，note 写明「脚本退出但没打 VERDICT（rc=N）」。
    """
    d = os.path.join(root, LOGS_REL)
    try:
        names = os.listdir(d)
    except OSError:
        return {}
    out = {}
    for nm in names:
        if not nm.lower().endswith(LOG_SUFFIX):
            continue
        key = _case_of_name(nm)
        if not key:
            continue
        path = os.path.join(d, nm)
        try:
            mtime = os.path.getmtime(path)
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                text = f.read()
        except OSError:
            continue
        hit = None
        end = None
        for line in text.splitlines():
            mm = VERDICT_RE.search(line)
            if mm:
                hit = mm                        # 留最后一条：脚本中途也可能打
            me = END_RE.search(line)
            if me:
                end = me
        if hit:
            verdict = hit.group(1).upper()
            note = (hit.group(2) or "").strip()[:200]
        elif end:
            verdict = "FAIL"
            note = "脚本退出但没打 VERDICT（rc=%s）" % end.group(2)
        else:
            continue
        cur = out.get(key)
        if cur is not None and mtime < cur["mtime"]:
            continue
        out[key] = {"verdict": verdict, "note": note,
                    "log": os.path.join(LOGS_REL, nm).replace("\\", "/"),
                    "mtime": mtime}
    return out


def scan_diag(root: str) -> str:
    """扫不到 VERDICT 时给一句「到底扫到了什么」的体检结论。

    以前 `sync_plan` 扫到 0 条就 `return 0` 静默退出：loop.log 上什么都不写，
    AI 和人都不知情，于是同一批 106 字节的空壳日志白跑了整轮、20 条用例 0 落账
    （`D:\\test\\.ai\\test\\logs` 2026-11-05 16:36–16:56 的现场）。
    返回空串 = 没必要提醒（真的一条日志都没有、或已经扫到 VERDICT）。
    """
    d = os.path.join(root, LOGS_REL)
    try:
        names = sorted(n for n in os.listdir(d) if n.lower().endswith(LOG_SUFFIX))
    except OSError:
        return "日志目录不存在（%s）—— 脚本的输出没重定向进去？" % d
    if not names:
        return "日志目录是空的（%s）—— 脚本还没跑，或输出没重定向进去" % d
    if scan_verdicts(root):
        return ""
    bad = [n for n in names if not _case_of_name(n)]
    if bad:
        head = ("扫了 %d 个日志、0 条 VERDICT；%d 个文件名里认不出用例号"
                "（前 3 个：%s）" % (len(names), len(bad), "、".join(bad[:3])))
    else:
        head = ("扫了 %d 个日志、0 条 VERDICT；文件名都能认出用例号，"
                "是日志内容里没有 `VERDICT=`（前 3 个：%s）"
                % (len(names), "、".join(names[:3])))
    return (head + "。日志要落到 `%s`、名字里带用例号"
                  "（`case_01.log` / `01-x.txt` 都认），内容最后必须有 "
                  "`VERDICT=PASS|FAIL|SKIP 原因`" % LOGS_REL.replace("\\", "/"))


def archive_fail_logs(root: str, log) -> tuple:
    """把**失败用例**的日志拷到 `测试日志/<用例集>/<YYYYMMDD>/`。

    返回 `(真拷了几份, 目标目录)`；目标目录在没找到可拷文件时是空串。

    为什么由驱动器干、不让 AI 在 doc 阶段顺手拷：归档必须**确定性**落盘。
    AI 写小结时可能忘、可能把路径写成相对 `..\\`、也可能只贴摘要；而这里
    掌握 plan.json 全量状态和日志的真实相对路径，VERDICT 一回写成 fail 就能
    立刻归档，`--once` / 到时间 / 连续无推进这些退出路径也覆盖得到。

    规则：
    - 只归档 `status=fail` 的用例（PASS / SKIP 不归档）；
    - 只拷 `.txt` / `.log`，**跳过 `t_*.bat`** —— AI 会把脚本路径也填进 `logs`；
    - 目标已存在且大小相同就跳过 → 幂等，收尾再跑一次不会重复拷；
    - 用例的 `logs` 为空时，用 `scan_verdicts` 里该用例的 FAIL 日志兜底。
    """
    path = os.path.join(root, PLAN_REL)
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return 0, ""
    cases = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(cases, list):
        return 0, ""

    dest = os.path.join(root, FAILLOG_REL, case_set_name(data) or "测试",
                        time.strftime("%Y%m%d"))
    verds = None
    n = 0
    for c in cases:
        if not isinstance(c, dict):
            continue
        if _norm_status(c.get("status")) != "fail":
            continue
        raw = c.get("logs")
        if isinstance(raw, str):
            logs = [raw]
        elif isinstance(raw, list):
            logs = [x for x in raw if x is not None]
        else:
            logs = []
        logs = [str(x).strip() for x in logs if str(x or "").strip()]
        if not logs:
            if verds is None:
                verds = scan_verdicts(root)
            v = verds.get(_case_key(c.get("id"))) or {}
            if v.get("verdict") == "FAIL" and v.get("log"):
                logs = [v["log"]]
        for rel in logs:
            nm = os.path.basename(rel.replace("\\", "/"))
            low = nm.lower()
            if not nm or low.endswith(".bat") or not low.endswith((".txt", ".log")):
                continue
            src = rel if os.path.isabs(rel) else os.path.join(root, rel)
            if not os.path.isfile(src):
                continue
            try:
                os.makedirs(dest, exist_ok=True)
                dst = os.path.join(dest, nm)
                if os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src):
                    continue
                shutil.copy2(src, dst)
                n += 1
            except OSError as e:                # noqa: BLE001
                log("归档失败日志出错（%s）：%s" % (nm, e))
    return n, dest


def sync_plan(root: str, log) -> tuple:
    """把日志里的 `VERDICT=` 回写进 plan.json，返回 `(改了几条, 扫描体检结论)`。

    为什么要驱动器干：靠 AI 在 test 阶段自觉 `edit_file`，实测 20 条全停在
    pending —— 于是「有没有推进」永远检测不到，几轮后 rc=4 退出。脚本一定会
    打印 VERDICT，拿它当唯一可信的推进来源，`stale` 检测才有意义。

    第二个返回值只在「扫到 0 条 VERDICT」时非空（见 `scan_diag`）：主循环把它
    写进 loop.log 并带进下一轮消息 —— 静默失败踩过一次，代价是整轮白跑。

    已经写过结论的用例（AI 已填成 done/fail/skip）**不覆盖**，只补 `logs`。
    """
    path = os.path.join(root, PLAN_REL)
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return 0, ""
    cases = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(cases, list):
        return 0, ""
    verds = scan_verdicts(root)
    if not verds:
        return 0, scan_diag(root)
    changed = 0
    for c in cases:
        if not isinstance(c, dict):
            continue
        cur = _norm_status(c.get("status"))
        raw = str(c.get("status") if c.get("status") is not None else "").strip().lower()
        raw_logs = c.get("logs")
        if isinstance(raw_logs, str):            # 实测 AI 会写成字符串而不是数组
            logs = [raw_logs] if raw_logs.strip() else []
        elif isinstance(raw_logs, list):
            logs = list(raw_logs)
        else:
            logs = []
        dirty = isinstance(raw_logs, str)        # 顺手把字符串掰成 schema 要的数组
        if raw and raw != cur:
            c["status"] = cur                    # pass / failed 这类别名掰回标准词
            dirty = True
        v = verds.get(_case_key(c.get("id")))
        if v:
            want = STATUS_OF.get(v["verdict"])
            if want and cur in OPEN_STATUS and cur != want:
                c["status"] = want
                if v["note"] and not str(c.get("note") or "").strip():
                    c["note"] = "VERDICT=%s %s" % (v["verdict"], v["note"])
                dirty = True
            if want and v["log"] not in logs:
                logs.append(v["log"])
                dirty = True
        if dirty:
            c["logs"] = logs
            changed += 1
    if not changed:
        return 0, ""
    # 原子替换 + 留 .bak：这个文件有两方在写（AI 的 edit_file / 这里），
    # 写一半崩掉会让下一轮读不出进度。
    try:
        shutil.copy2(path, path + ".bak")
    except OSError:
        pass
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except OSError as e:                        # noqa: BLE001
        log("回写 plan.json 失败：%s" % e)
        return 0, ""
    return changed, ""


def remaining_text(st: dict | None, limit: int = 8) -> str:
    if not st:
        return "plan.json 还没建出来"
    if st.get("error"):
        return "plan.json 读不了（%s）" % st["error"]
    n = len(st["remaining"])
    if not n:
        return "共 %d 条，全部已结束" % st["total"]
    head = "；".join(st["remaining"][:limit])
    if n > limit:
        head += " …（还有 %d 条）" % (n - limit)
    c = st["counts"]
    return ("共 %d 条｜done %d｜fail %d｜skip %d｜**还剩 %d 条**：%s"
            % (st["total"], c.get("done", 0), c.get("fail", 0),
               c.get("skip", 0), n, head))


# ---------------------------------------------------------------------------
# 一轮
# ---------------------------------------------------------------------------
class Round:
    """一轮（一条消息）的观测量。事件含义见 `web_agent._chat_stream`。"""

    def __init__(self, answer=None):
        self.text = []
        self.stages = []          # 走过的阶段名
        self.finished = False     # 到过终点阶段（stage_done.final）
        self.card = None          # 交付卡片（有它说明这一轮交付了）
        self.error = ""
        self.asked = 0            # 自动作答的卡片数
        #: 作答回调：cli.Client.answer(ask_id, value) -> bool
        self.answer = answer or (lambda aid, value: False)

    def feed(self, ev: dict) -> None:
        if "delta" in ev:
            piece = ev.get("delta")
            if isinstance(piece, str):
                self.text.append(piece)
            return
        if "stage" in ev:
            st = ev.get("stage") or {}
            nm = st.get("name") or st.get("id") or ""
            if nm and nm not in self.stages:
                self.stages.append(nm)
            return
        if "stage_done" in ev:
            sd = ev.get("stage_done") or {}
            if sd.get("final"):
                self.finished = True
            return
        if "card" in ev:
            self.card = ev.get("card")
            return
        if "error" in ev:
            self.error = str(ev.get("error") or "")
            return
        if "ask" in ev:
            self._auto_answer(ev.get("ask") or {})
            return
        # tool / tool_args / tool_result / notice …：故意不看，屏幕上的进度
        # 由 run_round 的 feed 打一行工具名就够（24 小时日志不能无限长）。

    def _auto_answer(self, ask: dict) -> None:
        """无人值守：确认卡按拒绝，其它卡片挑第一个选项，别让整轮卡到超时。"""
        aid = str(ask.get("id") or "")
        kind = str(ask.get("kind") or "")
        opts = [str(o) for o in (ask.get("options") or [])]
        if not aid:
            return
        if kind == "confirm":
            value = REJECT if REJECT in opts else (opts[-1] if opts else REJECT)
            why = "危险命令确认 → 按拒绝（无人值守不放行）"
        else:
            value = opts[0] if opts else ""
            why = "选择题 → 按第一个选项"
        ok = self.answer(aid, value)
        self.asked += 1
        cli.say("  [自动作答] %s：%s%s" % (why, value or "（空）",
                                        "" if ok else "（提交失败，那一轮已结束）"))


def run_round(client: "cli.Client", sid: str, ws: str, msg: str,
              timeout: float, log: Log) -> Round:
    r = Round(answer=client.answer)

    def feed(ev: dict) -> None:
        r.feed(ev)
        if "tool" in ev:
            t = ev.get("tool") or {}
            name = str(t.get("name") or "")
            if name and name != "finish_stage":
                cli.say("  · %s" % name)

    body = {"message": msg, "sid": sid}
    if ws:
        body["ws"] = ws
    body["agent"] = "test"
    client.stream_chat(body, feed, timeout=timeout)
    return r


# ---------------------------------------------------------------------------
# 消息文案
# ---------------------------------------------------------------------------
def script_dir() -> str:
    """配置里的 `test_script_dir`（能复用的现成 bat 放哪）。

    为什么由驱动器读：阶段提示是静态文案，写死一个绝对路径就等于把
    「脚本放哪」变成改 json；这里读一次塞进消息，换目录只改
    agent_config.json（或环境变量 AGENT_TEST_SCRIPT_DIR）。
    """
    path = os.path.join(cli.project_root(), "agent_config.json")
    val = os.environ.get("AGENT_TEST_SCRIPT_DIR") or ""
    if not val:
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f) or {}
            val = str(data.get("test_script_dir") or "")
        except (OSError, ValueError):           # noqa: BLE001
            val = ""
    return val.strip()


def platform_dir() -> str:
    """配置里的 `test_platform_dir`（各机型的前置条件资料放哪）。

    和 `script_dir()` 同一个理由：阶段提示是静态文案，平台目录一换就得改
    json，所以由驱动器读好塞进消息。目录下一级是机型（`demo`），再下一级
    是 `<机型>平台.md` + 需要 push 的文件。
    """
    path = os.path.join(cli.project_root(), "agent_config.json")
    val = os.environ.get("AGENT_TEST_PLATFORM_DIR") or ""
    if not val:
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f) or {}
            val = str(data.get("test_platform_dir") or "")
        except (OSError, ValueError):           # noqa: BLE001
            val = ""
    return val.strip()


def script_line() -> str:
    d = script_dir()
    where = ("`%s`" % d) if d else "`D:\\test\\测试脚本\\通用脚本`（默认，配置里没写）"
    p = platform_dir()
    plat = ("`%s`" % p) if p else "（配置里没写 `test_platform_dir`）"
    return ("脚本目录：%s —— 写脚本前先 `list_dir` 看一眼有没有能复用的现成 bat / "
            "python 测试脚本（如 demo.bat 的 adb HTTP 封装）；命中就复用，没有再新建，"
            "bat 命名 `t_<用例号>_<动作>.bat`，纯 ASCII + CRLF。\n"
            "平台前置条件目录：%s —— 下一级是机型（如 `demo`），每个机型一份 "
            "`platform_init.bat`（幂等：自己 adb 认机型、比对设备上文件 md5、"
            "一致就不 push 不重启、不一致才推+重启并等开机）。**prepare 第一步就跑 "
            "`call \"<脚本目录>\\platform_init.bat\" \"<平台目录>\"`**，只读它末几行的 "
            "`PLATFORM_INIT=` / `DEVICE=` / `HTTP=`，别自己一步步 adb。"
            "用例 md 里通常不写前置条件。\n"
            "**日志与判定的硬约定**（驱动器按这个回写进度，写错了状态就永远停在 pending）：\n"
            "  1. 日志落到 `.ai/test/logs/`，**名字里要带用例号**，后缀 `.txt` / `.log` "
            "都认 —— `case_01.log`、`01-launch_speed.txt`、`t_13b-probe.txt` 都能认出"
            "用例号（写成 `case_01.log` 这种最常见，照用即可）；\n"
            "  2. 脚本末行 `VERDICT=PASS 原因` / `FAIL 原因` / `SKIP 原因`"
            "（python 脚本直接 `print`，不必为了「没 adb」再包一层 bat）；\n"
            "  3. 驱动器每轮结束扫这些文件，自动把 plan.json 的 status 改成 "
            "done / fail / skip，并把路径填进 `logs`；只打了 "
            "`===== case NN end rc=` 却漏打 VERDICT 的，按 fail 落账并在 note 里注明；\n"
            "  4. **test 阶段可以直接 `run_command` / `run_script` 跑 python 测试脚本**"
            "（这一步工具表里没有 device / adb 工具，但 adb_tools 插件有 HTTP 接口："
            "`POST /api/plugin/adb_tools/<fn>`，脚本内部走它就行）。\n"
            % (where, plat))


# ---------------------------------------------------------------------------
# 消息文案
# ---------------------------------------------------------------------------
def kickoff_msg(md: str) -> str:
    src = ("用例来源：`%s`。" % md) if md else \
        "用例来源：**没指定**，在 prepare 那一步自己找工作区里最近改动的 `*.md`，" \
        "并在 conclusion 里写明你选了哪篇。"
    return ("【测试任务】开始跑测试。%s\n%s"
            "流程：prepare 建 `.ai/test/plan.json` 并备好环境 → test 逐条执行并验收 → "
            "doc 每条写小结到 `%s` → deliver 汇总成 "
            "`%s/<用例集>_<年>_<月日>_<时分>测试结果.md`"
            "（例：`KC1J0101-V80_2026_1105_1740测试结果.md`；"
            "**文件名里的时分照这个格式自己取当前时间**；同一分钟内重跑才同名，"
            "那时才**追加** `## R2` 段，隔分钟就是新文件、各存一轮）。\n"
            "**执行阶段（test）的工具表里没有 adb / gradle / svn 工具**：只有读 / 写 / "
            "`run_command` / `run_script` / `image`。碰设备两条路，按顺手选：\n"
            "  ① 直接 `run_command` 跑 python 测试脚本，脚本内部 "
            "`POST /api/plugin/adb_tools/<fn>` 走 HTTP 打 adb_tools 插件；\n"
            "  ② 需要留下可复跑的命令入口时，写成 `t_<用例号>_<动作>.bat` 再 call 它。\n"
            "两条路都必须让脚本自己判完、把 `VERDICT=` 写进 `.ai/test/logs/` 的日志，"
            "AI 只跑脚本、读落盘日志判验收。"
            "**`VERDICT=` 由驱动器负责回写 plan.json**，你不用每轮手改状态；"
            "判成 fail 的用例，日志会被自动拷到 `%s/<用例集>/<YYYYMMDD>/`，"
            "写小结/报告时引用这份归档。\n"
            "**全程无人值守**（本模式没有 handoff / ask_user）：缺信息自己查，"
            "解不了的记 fail 接着下一条，不许停下来等人。\n"
            "这一轮从 prepare 开始，能跑几条跑几条；跑不完就交棒，驱动器会接着发"
            "「继续」，下一轮从 plan.json 续跑，**不要从头重来**。"
            % (src, script_line(), CASES_REL.replace("\\", "/"), RESULT_REL,
               FAILLOG_REL))


def cont_msg(st: dict | None, diag: str = "") -> str:
    warn = ("**上一轮扫描告警**：%s。先按这个把日志命名 / `VERDICT=` 修对，"
            "否则这一轮还是白跑。\n" % diag) if diag else ""
    return ("【继续】上一轮结束了。当前进度：%s\n%s%s"
            "从 prepare 重新进（它会读 `.ai/test/plan.json` 直接续跑），"
            "接着跑第一条 pending 的用例；**已经 done 的不要重跑**，"
            "**上一轮已经就绪的环境（装包 / push / HTTP 自检）不要重做**。"
            % (remaining_text(st), warn, script_line()))


def final_msg(st: dict | None, rep: str) -> str:
    return ("【收尾】用例已全部结束：%s\n"
            "报告 `%s` 还没生成 —— 进 deliver，把 `%s` 下各条小结汇总成"
            "这份报告交给用户。**文件名就用上面这个路径**（时分是照跑的这一刻算的，"
            "不要自己重算）；同一分钟内重跑才同名，那时才**追加** `## R2` 段，"
            "隔分钟就是新文件、各存一轮，不要覆盖前几轮。"
            % (remaining_text(st), rep,
               CASES_REL.replace("\\", "/")))


# ---------------------------------------------------------------------------
# 主循环
# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    cli._init_stdio()                            # noqa: SLF001 —— 同项目的编码兜底
    ap = argparse.ArgumentParser(
        prog="test_loop",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=("例子：\n"
                "  test_loop.bat                                 跑 24 小时\n"
                "  test_loop.bat --md md/用例.md --once          只跑一轮\n"
                "  test_loop.bat --hours 2 --interval 5          跑 2 小时\n"
                "  test_loop.bat --dry-run                       只看首条消息\n\n"
                "环境变量：AGENT_URL / AGENT_HOST / AGENT_PORT / AGENT_PASSWORD\n"))
    ap.add_argument("--md", default="", help="用例 md 的路径（相对工作区）")
    ap.add_argument("--ws", default="", help="工作区路径（默认本工程根）")
    ap.add_argument("--sid", default="", help="复用已有会话 id；不给就新建")
    ap.add_argument("--hours", type=float, default=24.0, help="最多跑多少小时（默认 24）")
    ap.add_argument("--rounds", type=int, default=0, help="最多跑几轮（0 = 不限制）")
    ap.add_argument("--interval", type=float, default=3.0, help="两轮之间等几秒（默认 3）")
    ap.add_argument("--timeout", type=float, default=ROUND_TIMEOUT,
                    help="单轮等待上限秒数（默认 %.0f）" % ROUND_TIMEOUT)
    ap.add_argument("--stale", type=int, default=3,
                    help="连续几轮没有任何推进就停（默认 3，0 = 不停）")
    ap.add_argument("--rotate", type=int, default=0,
                    help="每 N 轮换一个新会话（默认 0 = 全程复用同一个）。"
                         "同一会话累积得很快（实测一轮 35 分钟 1365 万 token、"
                         "改好落账后一轮 20 条约 130 万），轮换靠 plan.json 续跑")
    ap.add_argument("--once", action="store_true", help="只跑一轮（验证用）")
    ap.add_argument("--dry-run", action="store_true", help="只打印首条消息，不发请求")
    args = ap.parse_args(argv)

    root = resolve_root(args.ws)
    if not root:
        cli.say("[x] 找不到测试根：没有 --ws，agent_config.json 里也没有 test_root，"
                "从 test_script_dir 逐级向上也没找到 .ai/test/plan.json。")
        return 3
    log = Log(os.path.join(root, LOG_REL))
    # 目录必须先建好：bat 里 `> .ai\test\logs\01-x.txt` 在目录不存在时直接失败，
    # 那样 VERDICT 永远不会生成，用例永远停在 pending（实测 16:18 重建 plan.json
    # 后 logs\ 就没了）。
    for rel in (LOGS_REL, CASES_REL, FAILLOG_REL):
        try:
            os.makedirs(os.path.join(root, rel), exist_ok=True)
        except OSError as e:                    # noqa: BLE001
            log("建目录失败 %s：%s" % (rel, e))

    st0 = read_plan(root)
    log("测试驱动器启动：测试根 %s" % root)
    log("当前进度：%s" % remaining_text(st0))

    if args.dry_run:
        print("--- 首条消息 ---")
        print(kickoff_msg(args.md) if st0 is None else cont_msg(st0))
        log.close()
        return 0

    cfg = cli.load_cfg()
    client = cli.Client(cli.base_url(cfg), cfg["password"], timeout=args.timeout)
    try:
        client.login()
    except cli.ConnectError as e:
        log("连不上服务：%s" % e)
        log.close()
        return 3

    try:
        sid = client.resolve_session(args.sid or None, args.ws)
    except cli.ApiError as e:
        log("建会话失败：%s" % e)
        log.close()
        return 1
    log("会话 %s，模式 test，单轮上限 %.0f 秒" % (sid, args.timeout))

    started = time.time()
    deadline = started + args.hours * 3600.0
    rounds = 0
    stale = 0
    last_fp = st0["fp"] if st0 and not st0.get("error") else None
    last_diag = ""               # 上一轮「扫不到 VERDICT」的体检结论，带进下一轮消息
    bad = 0                      # 连续报错轮数
    rc = 0

    while True:
        now = time.time()
        if now >= deadline:
            log("到时间了（跑了 %.1f 小时），停。" % ((now - started) / 3600.0))
            break
        if args.rounds and rounds >= args.rounds:
            log("到轮数上限（%d 轮），停。" % args.rounds)
            break

        st = read_plan(root)
        rep = report_path(root, st)
        if st and not st.get("error") and not st["remaining"]:
            # 用例跑完了 —— 再确认一次报告有没有生成。**不能拿 rep 比存在性**：
            # 名字带分钟，每轮算出来的都不同，那样会永远判否、一直催「去写报告」。
            # 改成按 `<用例集>_*测试结果.md` 找本轮（started 之后）落盘的那份。
            got, _mt = find_report(root, st, since=started)
            if got:
                log("全部用例已结束，报告已生成，任务完成：%s" % got)
                break
            msg, last = final_msg(st, rep), True
        else:
            msg, last = (kickoff_msg(args.md) if rounds == 0
                         else cont_msg(st, last_diag)), False

        rounds += 1
        # --rotate：每 N 轮换一个新会话。同一会话跑 12 轮会线性涨到上千万 token
        # （实测一轮 35 分钟 1365 万），而进度全在 plan.json 里，换会话不丢东西。
        if args.rotate > 0 and rounds > 1 and (rounds - 1) % args.rotate == 0:
            try:
                new_sid = client.resolve_session(None, args.ws)
            except (Exception, SystemExit) as e:    # noqa: BLE001
                # cli.resolve_session 建会话失败时走 fail()（抛 SystemExit），
                # 那种情况只该放弃「换会话」，不该把整个 24 小时任务带走。
                log("换会话失败（继续用 %s）：%s" % (sid, e))
            else:
                if new_sid and new_sid != sid:
                    log("按 --rotate %d 换会话：%s → %s（进度在 plan.json，不影响续跑）"
                        % (args.rotate, sid, new_sid))
                    sid = new_sid
        log("===== 第 %d 轮开始（%s）=====" % (rounds, remaining_text(st)))
        try:
            r = run_round(client, sid, args.ws, msg, args.timeout, log)
        except cli.ConnectError as e:
            bad += 1
            log("第 %d 轮连不上服务：%s（连续失败 %d 次）" % (rounds, e, bad))
            if bad >= 5:
                rc = 3
                break
            time.sleep(min(60.0, args.interval * bad))
            continue
        except KeyboardInterrupt:
            log("收到中断，通知服务端停止…")
            client.stop(sid, args.ws)
            rc = 130
            break
        except cli.ApiError as e:
            bad += 1
            log("第 %d 轮服务端报错：%s" % (rounds, e.msg))
            if bad >= 5:
                rc = 1
                break
            time.sleep(min(60.0, args.interval * bad))
            continue
        finally:
            if log.fh:
                try:
                    log.fh.write("\n")
                    log.fh.flush()
                except OSError:
                    pass

        bad = 0
        tail = "".join(r.text).strip()
        log("第 %d 轮结束：阶段 %s｜%s｜正文 %d 字%s"
            % (rounds, "→".join(r.stages) or "（无）",
               "到终点了" if r.finished else ("交付了" if r.card else "没到终点"),
               len(tail), "｜自动作答 %d 次" % r.asked if r.asked else ""))
        if r.error:
            log("  这一轮的错：%s" % r.error)
        if tail:
            one = " ".join(tail.split())
            log("  末段：%s" % (one[-300:] if len(one) > 300 else one))

        if last:
            log("收尾轮已发，结束。")
            break
        if args.once:
            log("--once：只跑一轮，结束。")
            break

        # 先让驱动器把日志里的 VERDICT 落进 plan.json，再看指纹 —— 顺序反了的话
        # 「这一轮其实跑了 3 条」永远检测不到（AI 不一定记得回写）。
        n_up, diag = sync_plan(root, log)
        if n_up:
            log("VERDICT 回写：%d 条用例状态已更新" % n_up)
            last_diag = ""
        elif diag:
            log("本轮没扫到 VERDICT：%s" % diag)
            last_diag = diag         # 下一轮消息里点名，逼 AI 先把日志命名改对

        # 归到 fail 的日志当场拷一份到 测试日志/<用例集>/<日期>/：中途中断也留了现场
        n_fl, fl_dir = archive_fail_logs(root, log)
        if n_fl:
            log("失败日志归档：%d 份 → %s" % (n_fl, fl_dir))

        # 有没有推进：只看 plan.json 的 (id, status) 指纹
        st2 = read_plan(root)
        fp = st2["fp"] if st2 and not st2.get("error") else None
        if fp is not None and fp != last_fp:
            stale = 0
            last_fp = fp
            log("推进了：%s" % remaining_text(st2))
        else:
            stale += 1
            log("这一轮没有推进 plan.json（连续 %d 轮）" % stale)
            if args.stale and stale >= args.stale:
                log("连续 %d 轮没有推进，判定卡住，停。" % stale)
                rc = 4
                break

        left = deadline - time.time()
        if left <= 0:
            continue
        time.sleep(max(0.0, min(args.interval, left)))

    st = read_plan(root)
    log("驱动结束（跑了 %d 轮 / %.1f 小时）：%s"
        % (rounds, (time.time() - started) / 3600.0, remaining_text(st)))
    # 再归档一次：覆盖 --once / 到时间 / rc=4 / 收尾轮这些**不走**主循环尾部的
    # 退出路径。幂等（同大小跳过），重复调用不会拷两遍。
    n_fl, fl_dir = archive_fail_logs(root, log)
    if n_fl:
        log("失败日志归档：%d 份 → %s" % (n_fl, fl_dir))
    log.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())
