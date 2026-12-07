"""adb 命令行工具插件。

模型侧工具名 `adb`，只管两件事：按 pattern / path 搜日志（logcat_search，参数同
search_text）、先起流再由人复现（logcat_start）；其余 adb 子命令用 `args` 原样透传。

为什么和 `device` 拆开：device 是跨平台那一层（看控件表 / 点按 / 滑动 / 截屏，
两种设备同一套写法）；logcat、shell、install 只有安卓有。混在一张卡里，模型很容易以为
`serial="win"` 也能 logcat，反过来又要在一段描述里读两套主题。

实现仍在 adb_tools 插件里放着（adb.exe 的查找、多设备选择、日志落盘都在那边）——
本插件只做转发和参数收口，不重复一份逻辑。同理，界面上的「设备文件 / Logcat」
两个面板照样直连 adb_tools。
"""

from __future__ import annotations

import os
import re

NAME = "adb_cli_tools"

# 能力声明：内核按能力找提供者（agent_plugins.find_by_cap），不认工具名。
# dumpsys 是 handoff 的操作时间线采集要的（agent_actions._capture）——
# 采集要跑 dumpsys 采样，和第 2 步那套「看界面」无关，所以挂在 adb 这边。
TOOL_CAPS = {
    "adb": ["dumpsys"],
}

DESCRIPTION = ("adb：按 pattern 搜日志（logcat_search，参数同 search_text）、先起流再复现（logcat_start）；"
               "其余 adb 子命令用 args 原样透传（args 可与 action 同时给，两条串行跑）。"
               "看界面 / 点按 / 截屏用 device 工具。")

# ---- 中文原文（原 SCHEMA 描述，改英文前留档）----
# SCHEMA = {
#     "type": "function",
#     "function": {
#         "name": "adb",
#         "description": (
#             "跑 adb，安卓专属。"
#             "要操作设备（看界面 / 点按 / 滑动 / 截屏）用 device 工具，别在这里手写 shell input。"
#             "**查日志用 logcat_search，它的参数和 search_text 一模一样**（pattern / path / "
#             "regex / context …），不用自己拼 adb logcat，也不用手动停流。"
#             "不给 path 就把设备缓冲（main/system/crash）全量 dump 成一份独立文件再搜，"
#             "秒回、不用等，崩溃栈和上一次复现都在里面。"
#             "**两条 action 都要 serial（等价 adb -s）**：多台在线时不指定就直接报错并列出设备。"
#             "搜源码 / 工程文件不在本工具，用 search_text。"
#             "其余 adb 子命令用 args 原样透传，一个 token 一个元素：[\"devices\",\"-l\"] 列设备、"
#             "[\"shell\",\"pm\",\"list\",\"packages\"] 列包名。"
#         ),
#         "parameters": {
#             "type": "object",
#             "properties": {
#                 "action": {
#                     "type": "string",
#                     "enum": ["logcat_start", "logcat_search"],
#                     "description": "logcat_start serial=… 起流落盘（返回路径，适合边操作边看；"
#                                    "写固定名 current.log，覆盖重建）。"
#                                    "logcat_search pattern=… serial=… 按 pattern 搜（见下）："
#                                    "流在跑时先 flush 再搜那条流；没跑就 dump 设备缓冲再搜；"
#                                    "给了 path 只读搜盘上的文件。两条都要 serial（等价 adb -s）。",
#                 },
#                 "pattern": {
#                     "type": "string",
#                     "description": "logcat_search 用：搜什么。regex=false 时按纯文本"
#                                    "（`|` 只是竖线，不是“或”）；出现 \\. \\d (? [^ 这类写法必须 "
#                                    "regex=true；普通关键字给 false。",
#                 },
#                 "path": {
#                     "type": "string",
#                     "description": "logcat_search 用：空串 = 搜这次的日志 —— 流在跑就搜那条流落盘的"
#                                    "那份；没在跑就把设备缓冲（main/system/crash）全量 dump 成 "
#                                    "current-<设备>-<时间>.log 独立一份再搜，秒回、不用等；"
#                                    "给文件或目录"
#                                    "（相对工作区或绝对路径）就只读搜盘上的文件 —— 回看历史崩溃"
#                                    "缓冲、翻归档 logcat-<时间>.log 都走这条，不动正在跑的流。"
#                                    "给的文件不存在不会只报错：改搜盘上最新那份日志（这台设备的"
#                                    "优先）并在结果里说明改搜了哪份；日志实际在 "
#                                    "`<工作区>/.ai/temp/logcat/` 下。",
#                 },
#                 "max_results": {
#                     "type": "integer", "minimum": 1, "maximum": 200,
#                     "description": "logcat_search 用：最多返回多少条命中，1-200；常规 50。",
#                 },
#                 "glob": {
#                     "type": "string",
#                     "description": "logcat_search 用：要搜的文件格式，如 *.log；多个用逗号分隔；"
#                                    "不确定写 `*`。",
#                 },
#                 "exclude": {
#                     "type": "string",
#                     "description": "logcat_search 用：不搜的文件/目录，如 *.txt；没有填空串。",
#                 },
#                 "regex": {
#                     "type": "boolean",
#                     "description": "logcat_search 用：true=pattern 按正则解释。",
#                 },
#                 "whole_word": {
#                     "type": "boolean",
#                     "description": "logcat_search 用：true=只匹配整词。",
#                 },
#                 "context": {
#                     "type": "integer", "minimum": 0, "maximum": 30,
#                     "description": "logcat_search 用：每条命中带前后几行，0-30；常规 0。",
#                 },
#                 "ignore_case": {
#                     "type": "boolean",
#                     "description": "logcat_search 用：**默认 true，和 search_text 相反** —— "
#                                    "日志 tag 大小写不统一，按区分搜必漏；要精确匹配才传 false。",
#                 },
#                 "files_only": {
#                     "type": "boolean",
#                     "description": "logcat_search 用：true=只列含命中的文件名，不返回命中行。",
#                 },
#                 "args": {
#                     "type": "array",
#                     "items": {"type": "string"},
#                     "description": "adb 命令，原样透传，一个 token 一个元素，"
#                                    "例 [\"devices\",\"-l\"]、[\"shell\",\"getprop\",\"ro.product.model\"]。",
#                 },
#                 "serial": {
#                     "type": "string",
#                     "description": "设备序列号，等价 adb -s。logcat_start / logcat_search "
#                                    "**必传**（logcat_search 给了 path 搜盘上文件时可省）；"
#                                    "缺了直接报错并列出现有设备——多台在线时不指定就抓错/抓不到。",
#                 },
#                 "buffers": {
#                     "type": "string",
#                     "description": "默认 main,system,crash。",
#                 },
#                 "timeout": {
#                     "type": "integer",
#                     "description": "单条 adb 命令的超时秒数，默认 30。",
#                 },
#             },
#             "required": [],
#         },
#     },
# }

SCHEMA = {
    "type": "function",
    "function": {
        "name": "adb",
        "description": (
            "Run adb, Android only. ★ To operate the device (look at UI / tap / swipe / screenshot) use the device tool, never hand-write shell input here. ★ **For logs use logcat_search** — no hand-built adb logcat, no manual stream stop; a crash stack and the last repro are already in the device buffers. ★ Searching source / project files is not this tool, use search_text. Other adb subcommands pass through args verbatim, one token per element."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["logcat_start", "logcat_search"],
                    "description": "logcat_start serial=… starts a stream to disk (returns the path, good "
                                   "for watching while acting; fixed name current.log, recreated). "
                                   "logcat_search pattern=… serial=… searches by pattern (below): with a "
                                   "stream running, flush then search that stream; otherwise dump device "
                                   "buffers and search; with path it reads only files on disk. Both need "
                                   "serial (same as adb -s).",
                },
                "pattern": {
                    "type": "string",
                    "description": "logcat_search: what to search. regex=false is plain text "
                                   "(`|` is just a pipe, not \"or\"); patterns like \\. \\d (? [^ "
                                   "require regex=true; plain keywords pass false.",
                },
                "path": {
                    "type": "string",
                    "description": "logcat_search: empty string = search this run's log — with a stream "
                                   "running, that stream's file; otherwise dump the device buffers "
                                   "(main/system/crash) into a separate current-<device>-<time>.log and "
                                   "search it, instant; a file or directory (relative to the workspace or "
                                   "absolute) only reads files on disk — for old crash buffers and "
                                   "archived logcat-<time>.log, without touching a running stream. A "
                                   "missing file isn't just an error: it searches the newest log on disk "
                                   "(this device first) and says which one it used; logs actually live "
                                   "under `<workspace>/.ai/temp/logcat/`.",
                },
                "max_results": {
                    "type": "integer", "minimum": 1, "maximum": 200,
                    "description": "logcat_search: max hits to return, 1-200; normally 50.",
                },
                "glob": {
                    "type": "string",
                    "description": "logcat_search: file formats to search, e.g. *.log; several separated "
                                   "by commas; write `*` when unsure.",
                },
                "exclude": {
                    "type": "string",
                    "description": "logcat_search: files/dirs to skip, e.g. *.txt; empty string when none.",
                },
                "regex": {
                    "type": "boolean",
                    "description": "logcat_search: true = pattern is a regex.",
                },
                "whole_word": {
                    "type": "boolean",
                    "description": "logcat_search: true = whole word only.",
                },
                "context": {
                    "type": "integer", "minimum": 0, "maximum": 30,
                    "description": "logcat_search: context lines per hit, 0-30; normally 0.",
                },
                "ignore_case": {
                    "type": "boolean",
                    "description": "logcat_search: **defaults to true, the opposite of search_text** — "
                                   "log tags differ in case, a case-sensitive search misses hits; pass "
                                   "false only for an exact match.",
                },
                "files_only": {
                    "type": "boolean",
                    "description": "logcat_search: true = list only the files containing a hit, no hit lines.",
                },
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "The adb command, passed through verbatim, one token per element, "
                                   "e.g. [\"devices\",\"-l\"], [\"shell\",\"getprop\",\"ro.product.model\"]. "
                                   "**May be given together with action**: both run in sequence — "
                                   "with logcat_start right after the stream starts (its output lands in "
                                   "the stream), with logcat_search first so the search covers its effect. "
                                   "Never put `logcat` in args; use action instead.",
                },
                "serial": {
                    "type": "string",
                    "description": "Device serial, same as adb -s. **Required for logcat_start / "
                                   "logcat_search**; **pass an empty string** for logcat_search when path points at a file "
                                   "on disk); a missing one errors out and lists devices — with several "
                                   "online, leaving it out grabs the wrong device or nothing.",
                },
                "buffers": {
                    "type": "string",
                    "description": "Default main,system,crash.",
                },
                "timeout": {
                    "type": "integer",
                    "description": "Timeout seconds for a single adb command, default 30.",
                },
            },
            "required": ["action", "pattern", "path", "max_results", "glob", "exclude", "regex", "whole_word", "context", "ignore_case", "files_only", "args", "serial", "buffers", "timeout"],
        },
    },
}

#: 模型侧具名 action —— 与 SCHEMA 的 enum 逐字一致。
_ACTIONS = {"logcat_start", "logcat_search"}

#: 内核内部协议：handoff.capture 的采集。按能力找到本工具后把 action 直接塞
#: 进来，名字是能力契约的一部分，不能在这里改。
#: timeline 也留在这里：采集结束时 `agent_actions._capture({"action":"timeline"})`
#: 要它把已采到的采样排成时间轴。模型侧没有这个 action（SCHEMA 里没有），
#: 但内核这条路必须通 —— 少放行一个，handoff 收尾就静默报「action 已删」。
_INTERNAL = {"probe_start", "probe_stop", "probe_status", "timeline"}

#: 已经删掉、但模型照旧名字会调的那个。不回「不支持的 action」—— 那样它会换个
#: 写法继续试，而这件事有明确的新去处。
_GONE = {
    "logcat_stop": ("日志不用手动停：抓一段并搜掉用 logcat_search（它自己会停流）；"
                    "要停界面上的流，让用户点 Logcat 面板的停止。"
                    "归档不在搜索时做 —— 下一次 logcat_start 覆盖 current.log 之前才存一份"
            "（自动抓的那些落成 current-<时间>.log，各自独立、不覆盖也不进归档）。"),
}

#: 转发给底层时带过去的字段。整包转发会把模型编出来的键也塞进去，
#: 反而让底层的报错变成「参数看不懂」。
_PASS_KEYS = ("serial", "buffers", "pattern", "path", "max_results", "glob",
              "exclude", "regex", "whole_word", "context", "ignore_case",
              "files_only", "timeout", "session_id", "workspace",
              "owner_title", "owner_kind",
              # 下面这几个模型侧 schema 里已经没有了，留着给内部通道：handoff 的
              # 采集走 probe_* / timeline（_capture 也是转给本插件的 run），
              # 时长 / 间隔 / 采哪几路 / 过滤词都靠它们带过去。
              "seconds", "interval", "sources", "cmd", "keywords")


def _adb():
    """延迟取 adb_tools。

    插件是按文件夹逐个 import 的，模块顶层互相 import 会让加载顺序取决于目录
    顺序；禁用其中一个时还会连带 import 到没启用的那个。
    """
    from .. import adb_tools
    return adb_tools


def _err(summary: str, content: str = "") -> dict:
    return {"ok": False, "summary": summary, "content": content or summary}


def _extra(args: dict) -> dict:
    return {k: args[k] for k in _PASS_KEYS if args.get(k) not in (None, "")}


def _online_serials() -> tuple:
    """当前在线设备的序列号列表，返回 (列表, 取不到时的原因)。"""
    adb = _adb()
    try:
        ok, out, err = adb._adb(["devices"], 8)
    except Exception as exc:                    # 引擎层起不来也不能让人摸不着头脑
        return [], "取设备列表失败：%s" % exc
    if not ok:
        return [], (err or out).strip() or "adb devices 执行失败"
    return [d["serial"] for d in adb.parse_devices(out) if d["state"] == "device"], ""


def _need_serial(action: str, args: dict):
    """logcat 的两条具名 action 必须指定设备；缺了就地报，并列出在线序列号。

    为什么要在门面拦：多台在线时 `adb logcat` 不加 `-s` 直接报
    "more than one device/emulator"，而底层 `_effective_serial` 恰好也在多台时
    返回空串 —— 那次起流注定失败，返回文案却写着「默认设备」，对不上号。
    唯一例外是 logcat_search 给了 path：那是在搜盘上的文件，与设备无关。
    """
    if str(args.get("serial") or "").strip():
        return None
    if action == "logcat_search" and str(args.get("path") or "").strip():
        return None
    serials, why = _online_serials()
    if not serials:
        return _err("缺 serial，而且没有在线设备",
                    why or "当前没有在线设备。检查 USB 连接或先 `adb connect <ip>`。")
    return _err(
        "缺 serial：logcat 必须指定设备（等价 adb -s）",
        "当前在线：\n%s\n例：action=%s serial=\"%s\"\n"
        "（logcat_search 只有在给 path 搜盘上文件时才不用 serial）"
        % ("\n".join("  " + s for s in serials), action, serials[0]))


#: adb 里带一个参数的全局选项（`-s SERIAL`、`-P 端口`）。只为了让 `_logcat_sub`
#: 别把 SERIAL 当成子命令。
_OPT_WITH_ARG = ("-s", "-P")


def _logcat_sub(tokens: list) -> str:
    """认出这条 args 里的子命令名（跳过前置全局选项），用来判断是不是在鼓捣 logcat。

    只做「第一个非选项 token 是谁」这一件事，不解析整条命令：漏判的代价是模型
    继续按老习惯拼（和拦之前一样），误判的代价是挡住一条无关命令 —— 后者更贵。
    """
    i = 0
    n = len(tokens)
    while i < n:
        t = str(tokens[i])
        if t in _OPT_WITH_ARG:
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        return t
    return ""


#: `logcat` 作为**词**出现（不是 `logcat.txt`、`/data/logcat_dir/x` 这类路径的一部分）。
#: 为什么需要它：`shell sh -c "logcat -d | grep X"`、`shell logcat -d`、
#: `exec-out logcat -d` 这三种写法里 logcat 都不是独立的 argv token —— `sh -c`
#: 后面是一整串、exec-out 的第一个 token 是 exec-out 自己。只比 token 相等
#: 它们全部漏网（实测过）。边界排除 `[\w./\\-]`：文件名 / 目录名不该拦。
_RE_LOGCAT_WORD = re.compile(r"(?<![\w./\\-])logcat(?![\w./\\-])")


def _mentions_logcat(tokens: list) -> bool:
    """这条 args 里有没有把 `logcat` 当命令词提到。

    只在 `shell` / `exec-out` 下用 —— 这两种子命令后面跟的是一整串命令，
    logcat 藏在外层引号里也照样要认出来。别的子命令（push / pull / devices…）
    里出现 logcat 多半是文件名，拦它就是误拦。

    取舍：`shell echo logcat` 这种「logcat 只是普通参数」也会被拦。这类形状在
    真机上几乎不出现，拦住了只是多一句提示、模型换个写法就过；而漏判的代价是
    它继续 `-c` 销毁现场、拿 `-d` 抓错时间窗 —— 两害取轻，宁可宽一点。
    """
    return any(_RE_LOGCAT_WORD.search(str(t)) for t in tokens)


def _recent_log(extra: dict, n: int = 200):
    """读盘上最近那份日志的尾部 n 行，返回 (正文, 头部说明)。

    拦下「自己拼 adb logcat」时给这份材料，模型不用再来一轮就能看到内容。
    直接读文件而不是调 logcat_search：那条要喂一个 pattern 才动，硬塞就是改语义
    （而且要么全量 dump 一次缓冲、要么搜一条正在跑的流），这里只是「看看最近几行」。

    **不调 `_get_engine`**：那条路一旦发现设备号不同就把正在跑的流 `stop()` 掉
    （见 `adb_tools._get_engine` 的换设备分支）—— 闸门为了附证据顺手掐掉用户的
    实时采集，说不通。这里只读现成引擎的 sink，设备对不上就按设备去盘上找
    （`DataSink.latest_for`），一个副作用都不许有。
    """
    adb = _adb()
    try:
        want = str(dict(extra).get("serial") or "").strip()
        if not want:
            want = adb._effective_serial(dict(extra))
    except Exception:
        want = ""
    eng = adb._ENGINE.get("obj")
    sink = getattr(eng, "sink", None)
    if sink is None:
        # 从没起过流（重启后第一次调用常见）：借一个空 sink 只为拿数据目录，
        # 盘上照样可能有上一次会话留下的日志。
        try:
            sink = adb._logcat.DataSink(
                workspace=adb._WORKSPACE["path"], log=lambda *a: None)
        except Exception:
            sink = None
    if sink is None:
        return "", ("（还没有落盘的日志：action=logcat_start 起一条流，"
                    "过一会儿再 action=logcat_search pattern=\"...\"）\n")
    live_serial = str(getattr(eng, "serial", "") or "") if eng is not None else ""
    try:
        running = bool(eng.running()) if eng is not None else False
    except Exception:
        running = False
    path = ""
    if running and live_serial and (not want or want == live_serial):
        path = getattr(sink, "log_file", "") or ""
    if not path and want:
        path = sink.latest_for(want)
    if not path:
        path = getattr(sink, "log_file", "") or ""
    if not path:
        d = sink.data_dir()
        path = os.path.join(d, "current.log") if d else ""
    if not path or not os.path.isfile(path):
        return "", ("（%s 还没有落盘的日志：action=logcat_start 起一条流，"
                    "过一会儿再 action=logcat_search pattern=\"...\"）\n"
                    % (want or "设备"))
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - 256 * 1024))
            raw = f.read()
    except OSError as exc:
        return "", "（读不了 %s：%s）\n" % (path, exc)
    lines = raw.decode("utf-8", "replace").splitlines()
    if size > 256 * 1024 and lines:
        lines = lines[1:]                       # 从中间切进去的第一行多半是半截
    tail = lines[-n:]
    if running and (not want or want == live_serial):
        where = "流还在写"
    else:
        where = "流没在写，这是盘上最近的一份"
    where += "，最近 %d 行" % len(tail)
    return "\n".join(tail), "📄 %s（%s）\n" % (path, where)


def _tokens(args: dict) -> list:
    """取出 args 里的命令 token：数组直接用，字符串按空白切，其余当没给。"""
    tokens = args.get("args")
    if isinstance(tokens, str):
        tokens = tokens.split()
    if not isinstance(tokens, list):
        return []
    return [str(t) for t in tokens if str(t).strip()]


def _logcat_gate(tokens: list, extra: dict):
    """模型自己拼 adb logcat 时拦住，返回拒绝文案；不拦返回 None。"""
    sub = _logcat_sub(tokens)
    if not (sub == "logcat" or (sub in ("shell", "exec-out") and _mentions_logcat(tokens))):
        return None
    tail, head = _recent_log(extra)
    return _err(
        "别自己拼 adb logcat，用 action=logcat_start / logcat_search",
        "这两条已经把「落盘、时间窗、界面操作时间线」都处理好了：\n"
        "· 直接搜设备缓冲里已经有的日志：action=logcat_search "
        "pattern=\"NullPointer\"（参数同 search_text；不给 path 就把 "
        "main/system/crash 全量 dump 成一份新文件再搜，秒回，不用等）\n"
        "· 要人手动复现：先 action=logcat_start 起流，点完再 "
        "action=logcat_search（不给 path 就搜这条流；流在跑时不会再等）\n"
        "· 看历史崩溃缓冲 / 归档日志：action=logcat_search pattern=\"…\" "
        "path=\".ai/temp/logcat/logcat-<时间>.log\"（只读，不动正在跑的流）\n"
        "★ 别用 logcat -c 清缓冲 —— 现象多是在复现之后才来看，清空即销毁现场。\n"
        + head + (tail + "\n" if tail else ""))


#: 合并返回时给两块内容编号 —— 编号就是执行顺序。
_MARKS = ("①", "②")


def _run_both(action: str, payload: dict, tokens: list, ctx: dict) -> dict:
    """action 和 args 一起跑：串行两条，结果合并成一份返回。

    顺序按采集口径定，不按参数书写顺序：
      · logcat_start —— 先起流再跑 args：命令自己的动静（am start、崩溃栈）
        才会落进这条流里，随后一次 logcat_search 就能搜到；
      · logcat_search —— 先跑 args 再搜：args 造成的现象要算进本次搜索；
        而且 search 不给 path 时会停流归档，是收口动作，必须最后跑。
    """
    arg_payload = dict(payload)
    arg_payload.pop("action", None)          # 没有 action 才落到 do_adb_args
    arg_payload["args"] = tokens
    runs = [("action", payload), ("args", arg_payload)]
    if action == "logcat_search":
        runs.reverse()
    got = [(tag, _adb()._run(p, ctx)) for tag, p in runs]

    blocks, done, bad = [], [], []
    for mark, (tag, res) in zip(_MARKS, got):
        head = ("%s action=%s" % (mark, action) if tag == "action"
                else "%s args：adb %s" % (mark, " ".join(tokens)[:60]))
        body = str(res.get("content") or "").strip() or "（没有输出）"
        blocks.append("%s —— %s\n%s" % (head, res.get("summary") or "", body))
        if res.get("ok"):
            done.append("%s %s" % (mark, res.get("summary") or "完成"))
        else:
            bad.append("%s 失败：%s" % (mark, res.get("summary") or "见正文"))
    return {"ok": all(bool(r.get("ok")) for _t, r in got),
            "summary": "；".join(done + bad),
            "content": "\n\n".join(blocks),
            "data": {tag: res.get("data") for tag, res in got}}


def run(args: dict, ctx: dict) -> dict:
    """分发一次调用：具名 action 走日志，否则整条命令透传。

    action 与 args 同时给时两条都跑（串行，见 `_run_both`）：
    `action=logcat_start` + `args=["shell","am","start",…]` 一次调用就完成
    「起流 + 触发复现」，不用再来回两轮。
    """
    args = args or {}
    ctx = ctx or {}
    action = str(args.get("action") or "").strip().lower()

    if action in _ACTIONS:
        miss = _need_serial(action, args)
        if miss:
            return miss

    if action in _ACTIONS or action in _INTERNAL:
        payload = _extra(args)
        payload["action"] = action
        tokens = _tokens(args) if action in _ACTIONS else []
        if tokens:
            # args 那条照样过闸门：否则 action=logcat_search + args=["logcat","-c"]
            # 就绕过了「别清缓冲」。命中时连 action 也不跑 —— 跑了会白停一条流。
            blocked = _logcat_gate(tokens, payload)
            if blocked:
                return blocked
            return _run_both(action, payload, tokens, ctx)
        return _adb()._run(payload, ctx)

    if action in _GONE:
        return _err("action=%s 已删" % action, _GONE[action])

    if action in ("ui", "tap", "screenshot", "screen_shot", "swipe",
                  "screen_start", "screen_stop", "screen_status"):
        return _err(
            "看界面 / 点按 / 滑动 / 截屏用 device 工具，不在 adb 里",
            "device action=ui 出控件表、action=tap 点、action=swipe 滑"
            "（direction=up/down/left/right）、action=screenshot 截屏；"
            "serial=\"win\" 是这台电脑。本工具只管 logcat 和其余 adb 命令。")

    if action:
        return _err(
            "不支持的 action：%s" % action,
            "adb 的 action 只有 logcat_start / logcat_search；"
            "其余 adb 子命令用 args 原样透传，例如 [\"devices\",\"-l\"]、"
            "[\"shell\",\"pm\",\"list\",\"packages\"]。")

    tokens = _tokens(args)
    if not tokens:
        return _err(
            "要么给 action，要么给 args",
            "例：action=logcat_search pattern=\"NullPointer\" 搜日志；"
            "args=[\"devices\",\"-l\"] 列设备；"
            "args=[\"shell\",\"pm\",\"list\",\"packages\"] 列包名。")
    # 拼 adb logcat 是这台工具上最容易做错的一件事：`logcat -d` 抓的是「此刻」
    # 而不是「复现的那段时间」，`logcat -c` 直接销毁现场，自己存文件还会漏掉
    # 界面操作时间线。这些在 logcat_start / logcat_search 里都已经处理好。
    blocked = _logcat_gate(tokens, _extra(args))
    if blocked:
        return blocked
    payload = _extra(args)
    payload["args"] = tokens
    return _adb()._run(payload, ctx)
