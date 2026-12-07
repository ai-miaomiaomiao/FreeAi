"""可复用脚本插件（`free`）：`free/src` 下**已登记的可复用** Python 脚本的入口。

## 定位：复用才走 free

`web/free/` 是**资产库**，不是草稿本。判断标准只有一条：

    这段 Python 以后还会再跑吗？

- **会**（同一个解析器反复用来查不同文件、同一个批处理换一批参数再来一次）
  → 写进 `free/src/`，在 `free/md/free_list.md` 里登记一行，以后 `action="run"`。
  它是一份要维护的东西，所以值得有索引、有 docstring、有 `__params__`。
- **不会**（这次算个数、临时扫一遍目录、验证一个猜法）
  → **不要进 free**：`write_file` 写到 `<工作区>/.ai/temp/tmp_py/xxx.py`，
  再 `run_command` 跑 `python <那个文件>`。`.ai` 在搜索/提交的跳过表里，
  不会污染仓库；run_command 对 python 命令是 ok 档，不弹卡，一步到位。

  这里说的是**纯 Python 计算**。编译 / adb / win 这类命令脚本不在本插件的讨论
  范围里，它们一律写到 `<工作区>/.ai/auto/` 用 `run_script` 跑（见该工具 description）。

以前这里反着写（"free = 临时脚本的最后手段"），结果是所有一次性脚本都被
驱赶到 free/src 里堆着，全是没人会再跑的残渣 —— 索引越长越没用。

## 谁拦、拦什么

`action="run"` 前有一道闸门（`agent_actions._free_gate`）：**已登记的放行，
未登记的弹确认卡片**。登记与否查的就是 `free/md/free_list.md` 那张表 ——
登记这个动作本身是人写的，等于人已经看过这段代码同意它是资产，不必每次都问。

## 三个动作

    action="list"  递归扫 free/src，回相对路径 + docstring 首行 + mtime + __params__ + 是否已登记
    action="run"   跑一个脚本（解释器 = 本服务的 sys.executable，cwd 默认脚本所在目录）
    action="log"   读留痕文件，回最近几次执行

## 脚本约定（三条，前两条为了 list 能报准，第三条为了闸门能放行）

1. 模块 docstring 首行 = 一句话说明（这个脚本干什么）
2. 可选 `__params__ = {"名字": "说明"}` 声明它要哪些参数
3. 在 `free/md/free_list.md` 的「脚本清单」表里登记一行（路径 + 用途 + 参数）

第 1、2 条不强制，没写就显示空；第 3 条决定 run 要不要弹卡，别忘。
**不 import 脚本**：`list` 用 `ast` 静态解析，
`run` 用 `sys.executable` 起子进程 —— 脚本里写 `sys.exit()`、死循环、
改全局状态都伤不到服务进程。

## 边界

- `run` 的 `path` 必须 realpath 之后仍在 `free/src` 之内（`..` / 软链逃逸直接拒）。
  这是本插件唯一的路径守卫；**写盘仍归 `write_file` 自己管**，不在这重复一遍。
- 跑起来走 `run_stoppable`：用户点停止，最多 0.2s 杀掉整棵进程树。
- 超时默认 300s，上限 600s（脚本死循环不该挂住整场会话）。
- 每条流最多收 4MB，超了就**截断并在返回里注明**（`_shared/proc.py:_reader`）。
  静默截断比不截更坏：模型会把半截输出当成脚本本身的全部结果。
- 每次 `run` 往 `<工作区>/.ai/temp/free_tools/runs.jsonl` 追一行留痕
  （时间 / 脚本 / 参数 / 退出码 / 耗时 / stdout 前 200 字）。这一条是
  "脚本落盘留痕"那条路线的兑现处：没有它，跑过的东西等于没来过。
- 累计次数另记一份 `<web根>/.ai/temp/free_tools/stats.json`（每脚本一条
  `{count, lastAt}`）：`runs.jsonl` 只留最近 200 行、且按工作区各一份，
  窗口外的次数会跑丢，而「哪个脚本常用」要的是全机全量。记忆尾部那行
  「常用 free 脚本」读的就是这份 —— 脚本库和执行都在本机，次数不按工作区
  拆（拆了 ssh:// 会话拼出的路径不是本地路径，读写都静默落空）。

## 这不是沙箱（诚实版）

脚本由**本服务的同一个解释器、同一个用户、同一个工作目录**起子进程跑，
它想读什么写什么删什么都能干 —— 插件拦的只有「跑哪个文件」，拦不住脚本里
任何一行代码。所以：

- `action="run"` 前有一道人工闸门（和 run_command 的危险命令确认是同一张、
  同样五档：允许一次 / 本轮自动放行 / 本会话自动放行 / 永久放行 / 拒绝执行），
  **只拦未登记的脚本** —— 登记过的是人认可的资产，见上文「谁拦、拦什么」。
  闸门在 `agent_actions.execute` 入口，不在这里：那里才能看到本阶段工具表。
  例外：模式配置里写了 `free_no_ask: true`（自由模式 / 永久模式），闸门直接放行。
- 真正会导致整机出事的三条路已经堵住：输出刷屏（收 4MB 封顶）、死循环
  （600s 超时）、残留进程树（停/超时都 `_kill_tree`）。
- 用户文件系统本身的风险**没有任何技术手段兜底**，只能靠上面那道人工闸门。
"""

from __future__ import annotations

import ast
import json
import os
import sys
import time
from datetime import datetime

from .._shared import wsdata
from .._shared.proc import NO_WINDOW, run_stoppable

NAME = "free_tools"
DESCRIPTION = "可复用脚本（free/src 下已登记的 Python 资产，已登记的免卡片；一次性的别放这）"

#: 本文件在 `<根>/src/plugins/free_tools/` 下，往上四层是工程根（= web/）。
#: 自己算而不 import 上层：这一层要能被单独 import 起来测。
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))

SRC = os.path.join(ROOT, "free", "src")
MD = os.path.join(ROOT, "free", "md")

#: 人写的那份登记表。闸门靠它判断「这个脚本是不是人认可的资产」。
LIST_MD = os.path.join(MD, "free_list.md")

#: 超时（秒）。临时脚本正常几秒就完事，给到 5 分钟已经很宽。
DEF_TIMEOUT = 300
#: 上限。别再放宽：脚本死循环不该挂住整场会话，用户等 10 分钟只会以为服务坏了。
MAX_TIMEOUT = 600

#: 每条流最多收多少字节。模型现写的脚本可能刷满屏，全量收进内存就是拿服务换日志
#: （见 `_shared/proc.py:_reader`）。4 MB 够看，再多也不该往上下文里塞。
MAX_BYTES = 4 * 1024 * 1024

#: 回给模型的 stdout / stderr 最多留多少字符（脚本可能刷几千行，全给等于烧上下文）
TAIL = 8000

#: 留痕文件最多留多少行（超过就整体重写成最近一半）
LOG_KEEP = 200

#: `log` 默认回几次
LOG_DEF = 10


class _Bad(Exception):
    """参数不合法（直接回给模型，不是内部错误）。"""


# ---- 中文原文（原 SCHEMA 描述，改英文前留档）----
# SCHEMA = {
#     "type": "function",
#     "function": {
#         "name": "free",
#         "description": (
#             "**动手写 Python 之前先 `action=\"list\"` 扫一眼有没有现成的** —— "
#             "清单很短，比现写一段 `python -c` 便宜。"
#             "跑 `free/src` 下**已登记的可复用** Python 脚本。判断标准只有一条："
#             "这段 Python **以后还会再跑吗**？会 → 用本工具：先 action=\"list\" "
#             "看有没有现成的，不够用就 read_file + edit_file 就地改再 run（别新建"
#             "近似的）；不会（临时算个数 / 扫一遍）→ **不要进 free**，写 "
#             "`.ai/temp/tmp_py/xxx.py` 再用 run_command 跑（仅限纯 Python 计算；"
#             "编译 / adb / win 这类脚本一律写 `.ai/auto/` 用 run_script）。"
#             "每次运行都留痕，action=\"log\" 可回看。速查见 md/free速查.md。"
#         ),
#         "parameters": {
#             "type": "object",
#             "properties": {
#                 "action": {
#                     "type": "string",
#                     "enum": ["list", "run", "log"],
#                     "description": (
#                         "**必传**。list=看有哪些脚本（含用途与参数）；"
#                         "run=运行一个脚本；log=回看最近几次执行留痕。"
#                     ),
#                 },
#                 "path": {
#                     "type": "string",
#                     "description": (
#                         "action=run 时**必传**：脚本路径，用 list 返回的那种写法"
#                         "（相对 web/ 的 `free/src/xxx.py` 或干脆只写 `xxx.py` 都认）。"
#                         "必须落在 free/src 之内。"
#                         "action=log 时可给：只回这个脚本的记录（不给=全部）。"
#                     ),
#                 },
#                 "args": {
#                     "type": "array",
#                     "items": {"type": "string"},
#                     "description": (
#                         "action=run 时传给脚本的 argv（按顺序，一个元素一个参数）。"
#                         "脚本里用 sys.argv 取。不给=不传。"
#                         "**字符串会被当成一个参数**，要拆成多个请用数组。"
#                     ),
#                 },
#                 "timeout": {
#                     "type": "integer",
#                     "description": (
#                         "action=run 时最长跑多少秒，默认 300，上限 600。"
#                         "超过就杀掉整棵进程树并判失败。"
#                     ),
#                 },
#                 "cwd": {
#                     "type": "string",
#                     "description": (
#                         "action=run 时的工作目录，默认=脚本所在目录。"
#                         "给了就必须也在 free/src 之内。"
#                     ),
#                 },
#                 "count": {
#                     "type": "integer",
#                     "description": "action=log 时回最近几次，默认 10。",
#                 },
#             },
#             "required": ["action"],
#         },
#     },
# }

SCHEMA = {
    "type": "function",
    "function": {
        "name": "free",
        "description": (
            "Runs **registered, reusable** Python scripts under `free/src`. The only test: **will this Python run again later**? Yes → use this tool (`action=\"list\"` first, and if nothing fits, edit an existing script in place instead of creating a near-duplicate); No (a one-off calculation / single sweep) → **don't put it in free**, write `.ai/temp/tmp_py/xxx.py` and run it with run_command; build / adb / win scripts always go to `.ai/auto/` and run_script. Every run is logged. Quick reference: md/free速查.md."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "run", "log"],
                    "description": (
                        "list = which scripts exist (with purpose and params); "
                        "run = run one script; log = replay the last few runs."
                    ),
                },
                "path": {
                    "type": "string",
                    "description": (
                        "**Required for action=run**: script path, in the form list returns (either "
                        "`free/src/xxx.py` relative to web/ or just `xxx.py`). Must stay inside free/src. "
                        "For action=log it may be given: replay only that script's runs (**pass an empty string** = all)."
                    ),
                },
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "argv passed to the script for action=run (in order, one element per param), read "
                        "from sys.argv there. **Pass an empty array** = pass nothing. "
                        "**A string is taken as one param**; to split into several use the array."
                    ),
                },
                "timeout": {
                    "type": "integer",
                    "description": (
                        "Longest run time in seconds for action=run, default 300, cap 600. Beyond it the "
                        "whole process tree is killed and the run fails."
                    ),
                },
                "cwd": {
                    "type": "string",
                    "description": (
                        "Working directory for action=run, default = the script's own directory. When "
                        "given it must also stay inside free/src."
                    ),
                },
                "count": {
                    "type": "integer",
                    "description": "action=log: how many recent runs, default 10.",
                },
            },
            "required": ["action", "path", "args", "timeout", "cwd", "count"],
        },
    },
}


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------

def _rel(full: str) -> str:
    """相对 ROOT 显示（`free/src/xxx.py`）—— 模型照抄就能填回 path。"""
    try:
        return os.path.relpath(full, ROOT).replace("\\", "/")
    except Exception:
        return full


def _under(full: str) -> bool:
    """`full` 是否在 SRC 之内。normcase 才能正确比 Windows 的大小写。"""
    a = os.path.normcase(os.path.abspath(full))
    b = os.path.normcase(os.path.abspath(SRC))
    return a == b or a.startswith(b + os.sep)


def _resolve(raw) -> str:
    """把模型给的路径解析成 realpath，并守住 `free/src` 这条线。

    认三种写法：绝对路径、相对 ROOT（`free/src/x.py`）、相对 SRC（`x.py`）。
    前两个候选都不存在时再试 SRC —— 因为 `list` 回的是 ROOT 相对路径，
    但模型经常顺手只写文件名。
    """
    p = str(raw or "").strip()
    if not p:
        raise _Bad("path 必填：要跑哪个脚本（先 action=\"list\" 看一眼有哪些）")
    cands = [p] if os.path.isabs(p) else [os.path.join(ROOT, p),
                                          os.path.join(SRC, p)]
    full = ""
    for c in cands:
        if os.path.isfile(c):
            full = c
            break
    if not full:
        raise _Bad("找不到脚本 %s。先在 free/src 下放好，或用 action=\"list\" "
                   "看现有哪些；要新建就用 write_file 写进 free/src/。" % p)
    real = os.path.realpath(full)
    if not _under(real):
        raise _Bad("path 必须是 free/src 之内的脚本，收到的是 %s（解析后落在 %s）"
                   % (p, real))
    return real


# ---------------------------------------------------------------------------
# 静态解析脚本元信息
# ---------------------------------------------------------------------------

def _meta(full: str) -> tuple:
    """返回 (docstring 首行, __params__, 备注)。

    **静态解析，不执行脚本** —— 一个语法错的脚本不该让整张 list 消失，
    所以解析失败只记进备注，照样把它列出来。
    """
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            tree = ast.parse(f.read())
    except Exception as e:  # 语法错 / 读不到：列出来但标一笔
        return "", None, "解析失败：%s" % e

    doc = (ast.get_docstring(tree) or "").strip()
    doc = doc.splitlines()[0].strip() if doc else ""

    params = None
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == "__params__":
                try:
                    params = ast.literal_eval(node.value)
                except Exception:
                    params = None
    return doc, params, ""


def _scripts() -> list:
    """递归列 free/src 下的脚本。`_` 开头的（工具/私有）和 __pycache__ 跳过。"""
    if not os.path.isdir(SRC):
        return []
    out = []
    for dirpath, dirnames, filenames in os.walk(SRC):
        dirnames[:] = [d for d in dirnames
                       if not d.startswith("_") and d != "__pycache__"]
        for name in filenames:
            if name.endswith(".py") and not name.startswith("_"):
                out.append(os.path.join(dirpath, name))
    out.sort()
    return out


# ---------------------------------------------------------------------------
# 留痕
# ---------------------------------------------------------------------------

def _log_file(ctx: dict) -> str:
    """`<工作区>/.ai/temp/free_tools/runs.jsonl`；没有工作区就空串（不落盘）。"""
    d = wsdata.data_dir(ctx.get("workspace"), "free_tools")
    return os.path.join(d, "runs.jsonl") if d else ""


def _stats_file() -> str:
    """`<web根>/.ai/temp/free_tools/stats.json` —— 累计次数，**本机唯一一份**。

    与 `runs.jsonl` 分工：那边是**明细**（`LOG_KEEP=200`，超了截断成最近
    一半）且按工作区各存一份（执行明细属于那次会话），这边是**累计**（每脚本
    一条 `{count, lastAt}`，不受窗口影响）。「哪个脚本常用」只能读这份。

    **不按工作区**：`free/src` 是本机资产库（`ROOT` 见上，与 workspace 无关）、
    执行也是本机子进程 —— 同一批脚本被不同工作区反复用，次数理应合在一起。
    按工作区拆的话，ssh:// 工作区会拼出 `ssh://….ai/temp/free_tools` 这种非法
    本地路径，`_stats_bump` 静默失败，远程会话下每个脚本永远「未跑过」。
    """
    return os.path.join(ROOT, ".ai", "temp", "free_tools", "stats.json")


def _stats_bump(script: str) -> None:
    """给某个脚本的累计次数 +1。**失败静默**：统计是附带产物。"""
    if not script:
        return
    path = _stats_file()
    try:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            data = {}
        old = data.get(script)
        old = old if isinstance(old, dict) else {}
        data[script] = {"count": int(old.get("count") or 0) + 1,
                        "lastAt": time.time()}
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError:
        pass


def _log_append(ctx: dict, entry: dict) -> None:
    """追一行留痕。**写失败不报错**：留痕是附带产物，不该把运行结果吃掉。"""
    path = _log_file(ctx)
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        if len(lines) > LOG_KEEP * 2:
            with open(path, "w", encoding="utf-8") as f:
                f.writelines(lines[-LOG_KEEP:])
    except Exception:
        pass


def _log_read(ctx: dict, count: int) -> list:
    path = _log_file(ctx)
    if not path or not os.path.isfile(path):
        return []
    entries = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except Exception:
                    continue
    except OSError:
        return []
    return entries[-count:]


# ---------------------------------------------------------------------------
# 登记判定（free/md/free_list.md 是人工写的资产索引）
# ---------------------------------------------------------------------------

def reg_lines() -> list:
    """`free_list.md` 里以 `|` 开头的行（= 表格行）。读不到就是空列表。

    只认表格行：正文段落里也会提到脚本名（比如「维护约定」那段举例），
    拿全文做子串匹配会把随便一句提及当成登记。
    """
    try:
        with open(LIST_MD, encoding="utf-8", errors="replace") as f:
            return [ln for ln in f if ln.lstrip().startswith("|")]
    except OSError:
        return []


def _reg_forms(full: str) -> list:
    """一个脚本在表里可能被写成的几种路径形态（越长越先比，减少误判）。"""
    forms = [
        _rel(full),                                              # free/src/x.py
        os.path.relpath(full, SRC).replace("\\", "/"),           # x.py / sub/x.py
        os.path.basename(full),                                  # x.py
    ]
    out = []
    for f in forms:
        f = str(f or "").strip()
        if f and f not in out:
            out.append(f)
    return out


def registered(raw, lines=None) -> bool:
    """`raw` 指向的脚本是否在 `free_list.md` 的表格里登记过。

    三种写法都认（`free/src/x.py` / `x.py` / 绝对路径），比较时统一成 `/`：
    表是人手写的，不该因为分隔符或大小写写歪就判成"未登记"而白弹一张卡。

    **判不出来一律返回 False**（路径不存在、表读不到、文件被删）—— 这条
    判据是"免掉确认卡片"的依据，宁可多问一次，不能把没登记过的放过去。
    """
    try:
        full = _resolve(raw)
    except _Bad:
        return False
    rows = lines if lines is not None else reg_lines()
    if not rows:
        return False
    forms = _reg_forms(full)
    for ln in rows:
        cell = str(ln).replace("\\", "/").lower()
        for f in forms:
            # 带反引号的写法最准（表里的惯例）；不带反引号时要求带 `.py`，
            # 免得纯文件名恰好出现在一句无关的描述里。
            if ("`%s`" % f).lower() in cell:
                return True
            if f.lower().endswith(".py") and f.lower() in cell:
                return True
    return False


# ---------------------------------------------------------------------------
# 三个动作
# ---------------------------------------------------------------------------

def _do_list(args, ctx):
    files = _scripts()
    if not files:
        return {
            "ok": True,
            "summary": "free/src 下还没有脚本（共 0 个）",
            "content": (
                "free/src 下还没有脚本。\n"
                "**只有「以后还会再跑」的脚本才放这里**：write_file 写到 `%s`，"
                "顶部一行 docstring 说明用途，需要参数就加 "
                "`__params__ = {\"名字\": \"说明\"}`，再到 `%s` 的表格里登记一行，"
                "然后 action=\"run\" 跑它。\n"
                "一次性脚本别进来：纯 Python 计算写到 "
                "`<工作区>/.ai/temp/tmp_py/xxx.py` 用 run_command 跑（不弹卡、不污染仓库）；"
                "编译 / adb / win 这类写到 `<工作区>/.ai/auto/` 用 run_script 跑。\n"
                "（约定见 md/free插件-脚本自由能力.md）"
            ) % (_rel(os.path.join(SRC, "your_script.py")),
                 _rel(LIST_MD)),
            "data": {"total": 0, "scripts": []},
        }

    regs = reg_lines()
    items = []
    lines = ["free/src 共 %d 个脚本（%s）" % (len(files), SRC), ""]
    for full in files:
        doc, params, note = _meta(full)
        try:
            mtime = datetime.fromtimestamp(os.path.getmtime(full)) \
                .strftime("%Y-%m-%d %H:%M")
        except OSError:
            mtime = "?"
        reg = registered(full, regs)
        items.append({"path": _rel(full), "doc": doc, "mtime": mtime,
                      "params": params, "note": note, "registered": reg})
        head = "%-34s %s  %s%s" % (_rel(full), mtime,
                                   "" if reg else "[未登记] ",
                                   doc or "（没写 docstring）")
        lines.append(head.rstrip())
        if isinstance(params, dict) and params:
            for k, v in params.items():
                lines.append("    参数 %s：%s" % (k, v))
        elif params is not None:
            lines.append("    __params__ 不是 {名字: 说明} 这种字典，已忽略")
        if note:
            lines.append("    ⚠ %s" % note)
        if not reg:
            lines.append("    ⚠ 未在 %s 登记：能跑，但会弹确认卡片"
                         % _rel(LIST_MD))
        lines.append("")

    lines.append("跑其中一个：action=\"run\", path=\"%s\"" % items[0]["path"])
    lines.append("都不满足？**别新建一个近似的** —— read_file 读最接近的那个，"
                 "edit_file 就地改（改完同步它顶部的 docstring 和 %s 的用途/参数列），"
                 "再 run。"
                 % _rel(LIST_MD))
    return {"ok": True,
            "summary": "free/src 共 %d 个脚本（未登记 %d 个）"
                       % (len(items), sum(1 for i in items if not i["registered"])),
            "content": "\n".join(lines).rstrip(),
            "data": {"total": len(items), "scripts": items,
                     "root": SRC}}


def _argv(raw) -> list:
    if raw in (None, "", []):
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw]
    if isinstance(raw, str):
        return [raw]
    raise _Bad("args 要是字符串数组（一个元素一个参数），收到的是 %s"
               % type(raw).__name__)


def _tail(text: str) -> str:
    s = str(text or "").strip()
    return s if len(s) <= TAIL else "…（前略，只留尾部）\n" + s[-TAIL:]


def _do_run(args, ctx):
    full = _resolve(args.get("path"))
    argv = _argv(args.get("args"))

    try:
        timeout = int(args.get("timeout") or DEF_TIMEOUT)
    except (TypeError, ValueError):
        raise _Bad("timeout 要是整数秒，收到的是 %r" % (args.get("timeout"),))
    timeout = max(1, min(timeout, MAX_TIMEOUT))

    cwd = os.path.dirname(full)
    raw_cwd = str(args.get("cwd") or "").strip()
    if raw_cwd:
        c = raw_cwd if os.path.isabs(raw_cwd) else os.path.join(SRC, raw_cwd)
        c = os.path.realpath(c)
        if not _under(c):
            raise _Bad("cwd 也必须落在 free/src 之内，收到的是 %s" % raw_cwd)
        if not os.path.isdir(c):
            raise _Bad("cwd 不存在：%s" % raw_cwd)
        cwd = c

    cmd = [sys.executable, "-X", "utf8", full] + argv
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    # 脚本不该靠 `..` 数层数去猜自己在哪：这两个变量就是绝对路径的权威来源。
    # 值按本插件自己的位置算（ROOT 往上是 web/），所以「web 装在哪就是哪份 free」。
    env["FREE_ROOT"] = ROOT
    env["FREE_SRC"] = SRC

    started = time.time()
    proc = run_stoppable(cmd, cwd=cwd, timeout=timeout, env=env,
                         # 后端在 pythonw.exe 下没有控制台，子 python.exe 是控制台
                         # 程序：不传这个 Flag，Windows 每跑一次脚本就给用户弹一个
                         # 黑框（输出早就从管道收了，窗口纯多余）。
                         creationflags=NO_WINDOW,
                         should_cancel=ctx.get("should_cancel"),
                         max_bytes=MAX_BYTES)
    cost = time.time() - started
    out = (proc.stdout or b"").decode("utf-8", "replace")
    err = (proc.stderr or b"").decode("utf-8", "replace")

    _log_append(ctx, {
        "t": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "script": _rel(full), "args": argv, "rc": proc.returncode,
        "ms": int(cost * 1000), "stopped": bool(proc.stopped),
        "timed_out": bool(proc.timed_out),
        "out": _tail(out)[:200],
    })
    _stats_bump(_rel(full))

    if proc.stopped:
        return {"ok": False,
                "summary": "已中断（用户点了停止）",
                "content": "脚本 %s 被用户点了停止，进程树已经杀掉（跑了 %.1fs）。\n"
                           "**不要当成脚本报错去改它**，需要结果就重新跑一次。"
                           % (_rel(full), cost),
                "data": {"script": _rel(full), "returncode": proc.returncode,
                         "stopped": True, "seconds": round(cost, 2)}}
    if proc.timed_out:
        return {"ok": False,
                "summary": "超过 %ds 没跑完，已掐断" % timeout,
                "content": "脚本 %s 超过 %d 秒没结束，整棵进程树已杀掉。\n"
                           "要么给它更大 timeout（上限 %d），"
                           "要么检查是不是在等输入 / 死循环。\n"
                           "--- 掐断前 stdout ---\n%s"
                           % (_rel(full), timeout, MAX_TIMEOUT,
                              _tail(out) or "（空）"),
                "data": {"script": _rel(full), "returncode": proc.returncode,
                         "timed_out": True, "seconds": round(cost, 2)}}

    ok = proc.returncode == 0
    body = ["脚本：%s" % _rel(full),
            "退出码：%s（耗时 %.1fs）" % (proc.returncode, cost)]
    if argv:
        body.insert(1, "参数：%s" % " ".join(argv))
    if out.strip():
        body += ["--- stdout ---", _tail(out)]
        if proc.truncated_out:
            body.append("（stdout 超过 %d MB，后面的已经丢弃 —— 要全量请让脚本"
                        "自己写文件，别往终端刷）" % (MAX_BYTES // 1048576))
    if err.strip():
        body += ["--- stderr ---", _tail(err)]
        if proc.truncated_err:
            body.append("（stderr 超过 %d MB，后面的已经丢弃）"
                        % (MAX_BYTES // 1048576))
    if not out.strip() and not err.strip():
        body.append("（脚本没有输出任何东西）")

    return {"ok": ok,
            "summary": "%s 退出码 %s（%.1fs）"
                       % (os.path.basename(full), proc.returncode, cost),
            "content": "\n".join(body),
            "data": {"script": _rel(full), "returncode": proc.returncode,
                     "seconds": round(cost, 2), "args": argv,
                     "stdout_chars": len(out), "stderr_chars": len(err),
                     "truncated_out": bool(proc.truncated_out),
                     "truncated_err": bool(proc.truncated_err)}}


def _do_log(args, ctx):
    try:
        count = int(args.get("count") or LOG_DEF)
    except (TypeError, ValueError):
        raise _Bad("count 要是整数，收到的是 %r" % (args.get("count"),))
    count = max(1, min(count, LOG_KEEP))

    entries = _log_read(ctx, LOG_KEEP)
    filt = str(args.get("path") or "").strip().replace("\\", "/")
    if filt:
        entries = [e for e in entries
                   if filt in str(e.get("script", ""))]
    entries = entries[-count:]

    path = _log_file(ctx)
    if not entries:
        return {"ok": True,
                "summary": "还没有执行记录" if not filt else "这个脚本没有执行记录",
                "content": ("还没有执行记录（留痕文件：%s）。" % path) if not filt
                           else ("没有匹配 %s 的执行记录。" % filt),
                "data": {"total": 0, "log": path}}

    lines = ["最近 %d 次执行（留痕：%s）" % (len(entries), path), ""]
    for e in entries:
        flag = " [停止]" if e.get("stopped") else \
            (" [超时]" if e.get("timed_out") else "")
        lines.append("%s  %s  rc=%s  %.1fs%s"
                     % (e.get("t", "?"), e.get("script", "?"),
                        e.get("rc"), (e.get("ms") or 0) / 1000.0, flag))
        if e.get("args"):
            lines.append("    参数：%s" % " ".join(str(a) for a in e["args"]))
        if e.get("out"):
            lines.append("    输出：%s" % e["out"].splitlines()[0][:160])
    return {"ok": True,
            "summary": "最近 %d 次执行" % len(entries),
            "content": "\n".join(lines),
            "data": {"total": len(entries), "log": path}}


_ACTIONS = {"list": _do_list, "run": _do_run, "log": _do_log}


def run(args: dict, ctx: dict) -> dict:
    """工具入口。args / ctx 见 md/插件API.md。"""
    args = args or {}
    ctx = ctx or {}
    action = str(args.get("action") or "").strip().lower()
    fn = _ACTIONS.get(action)
    if fn is None:
        return {"ok": False,
                "summary": "action 只能是 list / run / log，收到 %r" % (action,),
                "content": "action 必传，三选一：\n"
                           "  list —— 看 free/src 下有哪些脚本\n"
                           "  run  —— 跑一个（要带 path）\n"
                           "  log  —— 回看最近几次执行"}
    try:
        return fn(args, ctx)
    except _Bad as e:
        return {"ok": False, "summary": str(e), "content": str(e)}
    except KeyboardInterrupt:
        # Ctrl+C 是用户要停服务，不是脚本失败 —— 吞掉就按不死了（execute 入口
        # 也是这么处理的，两边必须一致）。
        raise
    except BaseException as e:
        # 兜到 BaseException：脚本或插件里一句 sys.exit() 抛的是 SystemExit，
        # 它不属于 Exception，漏出去就掀翻整轮对话。这里唯一的职责是把它变成
        # 一次失败返回 —— 服务本身绝不能因为一个临时脚本崩掉。
        return {"ok": False,
                "summary": "free 插件内部错误：%s: %s" % (type(e).__name__, e),
                "content": "free 插件执行 %s 时抛异常：%r（这一轮只是这次调用"
                           "失败，服务不受影响；需要的话重跑一次）" % (action, e)}
