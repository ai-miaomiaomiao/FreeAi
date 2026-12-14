"""给 AI 用的工具（function calling）。

每个工具是 schema + executor 一对：
    schema   —— 交给上游的 OpenAI 格式定义
    executor —— 真正在本机执行，返回给模型看的文本结果

执行入口是 execute(name, args, ctx)，ctx 需要 {"roots": [...], "workspace": "..."}。

除了下面的内置工具，plugins/ 目录下的插件也能注册工具，
它们通过 all_schemas() 一起交给模型，执行时由 execute() 回退派发。
"""

from __future__ import annotations

import fnmatch
import io
import json
import os
import re
import shlex
import subprocess
import threading
import time
import traceback
import urllib.parse
import uuid

import wshome          # 工作区数据根：<应用根>/history/<工作区名>
import agent_fsdirty  # 改过哪些文件，界面短轮询它（见 md/界面自动刷新-AI改盘.md）
import agent_handoff  # 人工作业：派活给人工，自己不阻塞（见 md/人工作业-边跑边等人.md）
import agent_llm      # 只做一次性的纯文本调用（把用户手写的一句拆成 todo 清单）
import agent_log      # 只给选择题的等待过程留痕（ask.emit / ask.end）
import agent_modes    # 只用来判「这一步需要的实质动作做了没有」（阶段 need）
import mcp_client     # MCP server 的工具（见 md/MCP客户端.md）
import path_fix          # 路径归一：文件类工具的路径都从这儿过（见 path_fix 文件头）
import platform_compat as _plat  # 平台差异：一个基类 + 六个叶子类
import agent_plugins
import agent_remind
import agent_rg
import agent_todo
import agent_tools
import model_tips       # 工具描述可外置到 modeltips/tools.json（改文案不用重启）

try:
    import ssh_search as _ssh     # 远程工作区（UNC）走 SSH 搜索
except Exception:                 # noqa: BLE001
    _ssh = None

try:
    import ssh_workspace as _ssh_ws   # 远程工作区（ssh://）：读写/执行都落远端
except Exception:                     # noqa: BLE001
    _ssh_ws = None

MAX_RESULT_CHARS = 20000     # 单个工具结果回给模型的上限
MAX_READ_LINES = 2000        # 单次读文件最多多少行
# 网页终端里一条命令的硬超时。以前是 120 秒 —— 用户自己敲 `make` / `repo sync`
# 动不动十几分钟，两分钟就被杀掉，等于不能用。终端是用户自己的东西，给足时间；
# 真卡死还有界面上的「停止」（前端 abort -> 后端发现写不出去 -> 杀进程树）。
TERM_TIMEOUT = 3600
CMD_TIMEOUT = 120            # 命令超时兜底值（秒）。工具调用改为必填 timeout，
                             # 这个只留给网页右侧的手动终端用。
# 搜索默认跳过的目录。
#
# out / out_sys / target 是构建产物：AOSP 那种整机源码树，out 下面动辄几十万
# 个文件，不跳的话一次 search_text 要跑几分钟，命中的还全是编译中间物
# （用户原话："不要搜索 out 目录"）。插件那边（code_search.SKIP_DIRS）早就有
# 这几个了，这里对齐 —— 两边搜同一个仓库不该给出不同结果。
SKIP_DIRS = {".git", ".svn", ".hg", ".idea", ".vscode",
             "node_modules", "__pycache__", ".venv", "venv", "env",
             "dist", "build", "out", "out_sys", "target", "obj"}

#: 目录名命中这张表才跳过 —— **不按「以点开头」一刀切**：`.ai`（工作区记忆 /
#: 设计文档 / 日志）必须能搜，`.kilo` / `.github` 这类以后要搜的也一样；靠白名单
#: 一个个放行等于每加一个目录就改一次代码。要剪的目录一律显式写进上面这张表。
def _dir_skip(name: str) -> bool:
    """这个目录名该跳过吗（只认 `SKIP_DIRS` 黑名单，不看它是不是以点开头）。"""
    return name in SKIP_DIRS

# 命令里"在整棵树里搜内容"的形状：grep -r… / findstr /s / dir /s。
# 命中时在结果尾部提醒一句"用 search_text"（见 _t_run_command）。
_CMD_SEARCH_RE = re.compile(
    r"\bgrep\b[^\n|]*-[a-zA-Z]*r|\bfindstr\b[^\n|]*/s|\bdir\b[^\n|]*/s",
    re.I)

#: 会"搜文件"的命令名。命中就拦一次，让模型改用 search_text。
_GREP_FAMILY = {"grep", "egrep", "fgrep", "rg", "ack", "ag", "findstr"}

#: 这些语境里的 grep 是在**过滤程序输出**（进程 / 日志 / 设备），没有替代工具，
#: 不能拦：`adb logcat | grep X`、`ps aux | grep app` 本来就是 shell 的活。
_GREP_ALLOW_CTX = ("ps ", "adb ", "logcat", "dumpsys", "systemctl", "journalctl",
                   "netstat", "pgrep", "tasklist", "ifconfig", "ipconfig",
                   "getprop", "service ", "top ", "ss -", "git log", "git diff",
                   "git show", "git status", "stat ", "df ", "mount")

#: 带一个值的 grep 选项：解析时要把后面那个值一起吃掉，别把它当成 pattern。
_GREP_VALUE_OPTS = {"-e", "-A", "-B", "-C", "-m", "-f", "--include",
                    "--exclude", "--exclude-dir", "--include-dir", "--context"}

def _grep_file_search(cmd: str):
    r"""这条命令是不是"用 grep 搜文件"；是就返回能照抄的 search_text 参数。

    只认**管道第一个**命令里的 grep：`logcat | grep X`、`git log | grep fix`
    是在过滤输出，本来就没有替代工具 —— 那类必须放行，否则用户想看个日志都
    被拦。返回 `{"pattern": ..., "path": ..., "regex": bool}`，认不出就返回
    None（宁可不拦）。

    为什么要有这一关：`grep -rn` / `sed -n` / `wc -l` 这类在 shell 里做的事，
    search_text / read_file 都能做，而且会把 out/ build/ 跳过、把行号带回来。
    只靠工具描述里那句"别用 grep"，实测没用 —— 模型连着几轮照旧。
    """
    text = str(cmd or "")
    if not text.strip():
        return None
    low = text.lower()
    if any(k in low for k in _GREP_ALLOW_CTX):
        return None
    for seg in re.split(r"&&|\|\||[;\n]", text):
        # 按 shlex 切，而不是 `seg.split("|")` —— pattern 里本来就可能有竖线
        # （`grep -n "A|B" x.cpp`），裸切会把引号切断、这一条就漏拦。
        try:
            tokens = shlex.split(seg, posix=True)
        except ValueError:
            tokens = seg.split()
        pipe_at = tokens.index("|") if "|" in tokens else len(tokens)
        idx = next((i for i, t in enumerate(tokens[:pipe_at])
                    if os.path.basename(str(t)).lower() in _GREP_FAMILY), None)
        if idx is None:
            continue
        args_ = tokens[idx + 1:pipe_at]
        pat, paths, recursive, fixed = "", [], False, False
        have_pat = False
        i = 0
        while i < len(args_):
            t = str(args_[i])
            # findstr 用 `/s` `/i` 这种 Windows 风格选项，别把它当成 pattern。
            if t.startswith("/") and 1 < len(t) <= 3:
                if "s" in t.lower():
                    recursive = True
                i += 1
                continue
            if t.startswith("-"):
                if t in _GREP_VALUE_OPTS and i + 1 < len(args_):
                    if t == "-e":
                        pat, have_pat = str(args_[i + 1]), True
                    i += 2
                    continue
                if re.match(r"^-[a-zA-Z]*[rR]", t):
                    recursive = True
                if t == "-F":
                    fixed = True
                i += 1
                continue
            if not have_pat:
                pat, have_pat = t, True
            else:
                paths.append(t)
            i += 1
        if not paths and not recursive:
            return None                    # 读 stdin / 重定向，不是文件搜索
        # `grep -c "" x.cpp` 是"数行数"，空模式没法给 search_text，用 read_file。
        if not pat.strip():
            return {"pattern": None, "path": paths[-1] if paths else "."}
        looks_rx = bool(_REGEX_LOOK_RE.search(pat))
        return {"pattern": pat,
                "path": paths[-1] if paths else ".",
                "regex": looks_rx and not fixed}
    return None

def _glob_list(value) -> list:
    """把 glob / exclude 参数规整成列表。

    允许三种写法（模型和人都可能这么给）：
        "*.kt"               单个
        "*.kt,*.java"        逗号分隔
        ["*.kt", "*.java"]   数组
    顺便去掉空项，免得 rg 收到一个空 --glob。
    """
    if isinstance(value, (list, tuple)):
        raw = ",".join(str(x) for x in value)
    else:
        raw = str(value or "")
    return [p.strip() for p in re.split(r"[,;]", raw) if p.strip()]

def _expand_bare_dirs(pats: list) -> list:
    """把「裸目录名」补一条 `目录/**`。

    `glob=device` 的意图几乎都是"只搜 device 目录"，但通配符只跟文件名/相对
    路径比，`device/x.kt` 不匹配 `device` —— 结果是"填了范围却一条没有"。
    和插件侧（code_search._expand_pats）保持**同一口径**，否则同一句搜索
    界面能搜到、模型搜不到，这种差异最难查。

    带通配符的（`*.kt`）和像扩展名的（`.gitignore`）不动。
    """
    out = []
    for p in pats or []:
        out.append(p)
        if not any(ch in p for ch in "*?[") and "." not in p:
            out.append(p + "/**")
    return out

def _include_dir_prefixes(pats: list, root: str = "") -> list:
    """include 里能当目录前缀用的部分，用来在兜底扫描时剪枝。

    `device/**` → ["device/"]；`*.kt` 没有前缀 → 返回 []（表示不能剪枝）。
    裸名字（`device`）只有在 root 下确实是目录时才当前缀用 —— 它也可能是
    文件名（`Makefile`），那种情况不能剪，否则会漏。
    """
    out = []
    for p in pats or []:
        p = str(p).replace("\\", "/").strip()
        if not p:
            continue
        bare = not any(ch in p for ch in "*?[") and "." not in p
        if bare:
            if root and os.path.isdir(os.path.join(root, p)):
                out.append(p.rstrip("/").lower() + "/")
                continue
            return []
        cut = len(p)
        for ch in "*?[":
            i = p.find(ch)
            if i >= 0:
                cut = min(cut, i)
        head = p[:cut]
        slash = head.rfind("/")
        if slash <= 0:
            return []
        out.append(head[:slash + 1].lower())
    return out

def _dir_in_scope(rel_dir: str, prefixes: list) -> bool:
    """这个目录里还可能命中 include 吗（正好是前缀、在其下、或是它的上级）。"""
    if not prefixes:
        return True
    rel = rel_dir.lower()
    for pref in prefixes:
        p = pref.rstrip("/")
        if rel == p or rel.startswith(p + "/") or p.startswith(rel + "/"):
            return True
    return False

def _match_any(name: str, patterns: list) -> bool:
    """name 命中 patterns 里任意一个通配符（大小写不敏感）。

    大小写不敏感是有意的：Windows 上 `*.KT` 和 `*.kt` 是同一批文件，
    而用户/模型写哪个都可能。
    """
    low = name.lower()
    return any(fnmatch.fnmatch(low, p.lower()) for p in (patterns or []))

# 工具描述**只**在 src/modeltips/tools.json 一份 —— 下面每个工具的 description
# 都是空串，运行期由 model_tips.apply_tools 填进去。缺项 / 参数名写错会直接抛
# 异常（不再回退到代码里的默认文案）。改文案改 JSON，下一轮请求就生效。
#
# 下发的一律是**中文短描述**：一句话说清「这是干什么」，每个参数 20 字以内的
# hint；长版（★ 那些坑、默认值、副作用）放在同一个工具对象的 `full` 里，模型要
# 动手前用 search_tools 按名字取。工具表每轮约 3.7k token（21 个工具整张序列化，
# 一句话描述合计只占 485），长版 full 另约 2.4k、只在 search_tools 时取 —— 所以
# **不再有「低频工具延迟下发」那套机制**，留着只会多绕一轮。
# 曾经的中文留档 tools.zh.json 已删除：description 本身就是中文，两份必然分叉。
TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string",
                             "description": ""},
                    "recursive": {"type": "boolean",
                                  "description": ""},
                    "depth": {"type": "integer",
                              "minimum": 1, "maximum": 6,
                              "description": ""},
                },
                "required": ["path", "recursive", "depth"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": ""},
                    "offset": {"type": "integer", "minimum": 1,
                                                  "description": ""},
                    "limit": {"type": "integer", "minimum": 1,
                                                 "maximum": 2000, "description": ""},
                },
                "required": ["path", "offset", "limit"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": ""},
                    "content": {"type": "string", "description": ""},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": ""},
                    "old_str": {"type": "string",
                                "description": ""},
                    "new_str": {"type": "string",
                                "description": ""},
                    "replace_all": {"type": "boolean",
                                    "description": ""},
                },
                "required": ["path", "old_str", "new_str", "replace_all"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "cmd": {"type": "string", "description": ""},
                    "cwd": {"type": "string",
                            "description": ""},
                    "timeout": {
                        "type": "integer",
                        "description": "",
                        "minimum": 5,
                        "maximum": 1800,
                    },
                    "_confirmed": {
                        "type": "boolean",
                        "description": "",
                    },
                    "local": {
                        "type": "boolean",
                        "description": "",
                    },
                },
                "required": ["cmd", "cwd", "timeout", "_confirmed", "local"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_text",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string",
                                "description": ""},
                    "path": {"type": "string",
                             "description": ""},
                    "max_results": {"type": "integer",
                                    "minimum": 1, "maximum": 200,
                                    "description": ""},
                    "glob": {"type": "string",
                             "description": ""},
                    "exclude": {"type": "string",
                                "description": ""},
                    "regex": {"type": "boolean",
                              "description": ""},
                    "whole_word": {"type": "boolean",
                                   "description": ""},
                    "context": {"type": "integer",
                                "minimum": 0, "maximum": 30,
                                "description": ""},
                    "ignore_case": {"type": "boolean", "description": ""},
                    "files_only": {"type": "boolean",
                                   "description": ""},
                },
                # regex 以前是可选的、默认 false，结果模型把 `init\.carlink`
                # 这类正则写法直接填进 pattern 却忘了开开关，按字面量必然 0 命中，
                # 然后得出"文件里没有"。设成必填，逼它每次都显式表态。
                #
                # glob 也设成必填：搜索必须先说清"要搜什么格式"。**搜哪些文件
                # 完全由它决定** —— 服务端不再按扩展名筛一遍，否则 `*.so` / `*.inc`
                # 这种会被静默挡掉，模型还会以为"文件里没有"。不限格式写 `*`。
                #
                # 其余参数也全部必填：默认值最容易制造"我以为是这样"——
                # 比如 ignore_case 默认 false（和界面相反），模型不写就按区分大小写，
                # 搜不到时根本想不到是这里；context 默认 0、max_results 默认 50
                # 同理。逼它把每个参数都写出来，"不想限制"就写空串 / 0 / false，
                # 至少意图是明确的（执行层仍保留了兜底，漏传不会炸）。
                "required": ["pattern", "path", "max_results", "glob", "exclude", "regex", "whole_word", "context", "ignore_case", "files_only"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_files",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string",
                             "description": ""},
                    "path": {"type": "string",
                             "description": ""},
                    "limit": {"type": "integer",
                              "minimum": 1, "maximum": 200,
                              "description": ""},
                },
                "required": ["name", "path", "limit"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "diff_text",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "old": {"type": "string", "description": ""},
                    "new": {"type": "string", "description": ""},
                    "path": {"type": "string",
                             "description": ""},
                },
                "required": ["old", "new", "path"],
            },
        },
    },
    # ---- 找符号：比 search_text 更准，能区分"定义"和"引用" ----
    #
    # 只有这一份实现：纯正则在本地扫，不依赖插件，插件加载失败也照样能用。
    # 名字别再动 —— 改成和别的插件工具撞名的，agent_plugins 会直接忽略插件
    # 那份（内置优先），那一家就成了模型永远调不到的死代码。
    {
        "type": "function",
        "function": {
            "name": "outline",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": ""},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recent_files",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": ""},
                    "minutes": {"type": "integer", "minimum": 1,
                                                    "description": ""},
                    "limit": {"type": "integer", "minimum": 1,
                                                  "maximum": 200,
                                                  "description": ""},
                },
                "required": ["path", "minutes", "limit"],
            },
        },
    },
    # ---- 看图 ----
    {
        "type": "function",
        "function": {
            "name": "image",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": ""},
                    "probe": {"type": "boolean", "description": ""},
                    "args": {"type": "string", "description": ""},
                },
                "required": ["path"],
            },
        },
    },
    # ---- 多步任务追踪 ----
    {
        "type": "function",
        "function": {
            "name": "todo",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": ["add", "update", "clear", "get", "ask"],
                               "description": ""},
                    "question": {"type": "string", "description": ""},
                    "items": {
                        "type": "array",
                        "description": "",
                        "items": {
                            "type": "object",
                            "properties": {
                                "index": {"type": "integer", "description": ""},
                                "text": {"type": "string", "description": ""},
                                "status": {"type": "string",
                                           "enum": ["pending", "doing", "done"],
                                           "description": ""},
                            },
                            "required": [],
                        },
                    },
                    # ask 用它定清单：1-4 套，一律摆成卡让人勾选（1 套就是确认这一组，见 _todo_plans）。
                    # 参数名必须和 tools.json 对齐，否则 apply_tools 会判
                    # 「参数名对不上」直接抛，整轮工具表加载失败。
                    "plans": {
                        "type": "array",
                        "description": "",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string", "description": ""},
                                "items": {
                                    "type": "array",
                                    "description": "",
                                    "items": {"type": "string"},
                                },
                            },
                            "required": ["title", "items"],
                        },
                    },
                },
                "required": ["action", "question", "items", "plans"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remind",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": ["list", "add", "remove", "preview"]},
                    "time": {"type": "string",
                             "description": ""},
                    "text": {"type": "string",
                             "description": ""},
                    "days": {
                        "type": "array", "items": {"type": "string"},
                        "description": "",
                    },
                    "id": {"type": "string", "description": ""},
                },
                "required": ["action", "time", "text", "days", "id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "plugin_admin",
            "description": "",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": ["list", "reload", "disable", "enable"]},
                    "name": {"type": "string",
                             "description": ""},
                },
                "required": ["action", "name"],
            },
        },
    },
]

# ---------------------------------------------------------------------------
# 执行入口
# ---------------------------------------------------------------------------

#: 工具名允许的字符：上游网关对不合规的名字直接 400。
#: 报错原文是 "the tool name is invalid or duplicated"，两种毛病一起出现，
#: 所以名字规范化和去重都得在这儿兜住。
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

def _clean_schemas(schemas) -> list:
    """过滤 + 去重工具表。

    去重是硬要求：两个工具重名时上游会 400 duplicated，整轮对话全废。
    `_clean_schemas` 这道兜底必须留着 —— 插件是用户自己写的，和内置撞名、
    或两个插件彼此撞名都是常事。
    这里按「先出现者优先」（内置在前）丢掉后面的重名。

    名字不合规（空、带空格/点/中文、超长）的一律丢掉：发过去只会 400，
    不如不发 —— 那种工具模型本来也用不上。
    """
    out = []
    seen = set()
    for schema in schemas or []:
        if not isinstance(schema, dict):
            continue
        fn = schema.get("function") or {}
        name = str(fn.get("name") or "").strip()
        if not _TOOL_NAME_RE.match(name):
            continue
        low = name.lower()          # 上游按不分大小写判重
        if low in seen:
            continue
        seen.add(low)
        out.append(schema)
    return out

def all_schemas() -> list:
    """发给模型的工具表（全量）。

    这里是**全量**：每轮发多少、发给谁，由 `agent_modes.filter_schemas` 按
    「当前智能体 + 当前阶段」的白名单裁。以前还有一层 core/extra 分档配
    `load_tools` 现场加载，现在阶段白名单本身就是按需的 —— 摸现状只发只读
    工具、落代码才给写工具，再叠一层"先加载才能用"只会让模型多绕一步，
    也把阶段白名单绕过去了（加载过的工具在当时那一步就一直在表里）。
    """
    # 顺手看看插件代码有没有改过（改了才真重载，见 agent_plugins.auto_reload）。
    # 放在这里是因为：①它是"工具表即将发给模型"的唯一时机，重载后立刻生效；
    # ②不需要常驻后台线程轮询。失败也不能挡住工具表，所以整段兜住。
    try:
        agent_plugins.auto_reload()
    except Exception:
        pass
    builtin = _clean_schemas(list(TOOL_SCHEMAS))
    # 插件工具的描述在 modeltips/plugin_tools.json（和内置工具同一套机制，
    # 只是宽松校验：插件能热插拔，缺描述只剔除那个工具，不连坐整张表）。
    plugin = model_tips.apply_plugin_tools(list(agent_plugins.tool_schemas()))
    schemas = _clean_schemas(builtin + plugin)
    # MCP server 的工具走旁路（不改插件模型，见 mcp_client 文件头）：
    # 一个 server 报多少工具就进多少个，名字是 mcp_<server>_<tool>。
    # 整段兜住 —— 某个 server 起不来（token 没了 / npx 拉不到包）不能连累内置工具表。
    try:
        schemas = _clean_schemas(schemas + mcp_client.tool_schemas())
    except Exception as e:           # noqa: BLE001
        print("[warn] MCP 工具表读取失败：%s" % e)
    # 描述只有 src/modeltips/tools.json 一份：上面 TOOL_SCHEMAS 里的 description
    # 全是空串（代码侧不再留兜底）。表里缺项 / 参数名写错，apply_tools 会直接抛，
    # 不会再悄悄退回一份旧文案。
    return model_tips.apply_tools(
        schemas, required={s["function"]["name"] for s in builtin})

def _report(ctx: dict, message: str) -> None:
    """把工具异常交给上层写日志（ctx 里塞的是 web_agent._log_error）。"""
    fn = (ctx or {}).get("on_error")
    if fn is None:
        return
    try:
        fn(message, "tool")
    except BaseException:
        # 连"报错"这一步自己不也允许掀翻整轮：日志写失败（磁盘满、句柄坏）
        # 跟工具本身失败是两件事，不能因为记不下来就把这轮整个丢掉。
        pass

def _norm_result(name: str, result) -> dict:
    """把 handler 返回值归一化成 {ok, summary, content}。

    下游（agent_llm 的回填 / 失败计数 / 轨迹）一律直接 `result.get(...)`，
    handler 漏一句 `return` 就会返回 None，那里抛 AttributeError 把整轮掀翻。
    """
    if isinstance(result, dict):
        return result
    if result is None:
        # 没返回值不等于失败：很多工具只靠副作用（写盘、重启服务）。
        return {"ok": True, "summary": "完成（工具没有返回值）",
                "content": f"`{name}` 执行完毕，但没有返回任何内容。"}
    text = str(result)
    return {"ok": True, "summary": text[:120] or "完成", "content": text}

#: 不挂待办计数的工具。todo 是自己（结果里本来就有整份清单，挂了是重复）；
#: finish_stage 是阶段收口的最后一句，后面再挂个计数，模型会以为还有活
#: 没交代、又去交一遍；image 的 content 要么是空串（图太大）、要么只有一行
#: 摘要，混进别的文字会被当成图片描述（见 `_t_image`）。
_TODO_BRIEF_SKIP = ("todo", "finish_stage", "image")

def todo_brief(ctx: dict) -> str:
    """本会话的待办进度计数，形如 `[todo 1/5]`；没有清单返回空串。

    为什么挂在每个工具结果的尾巴上：清单只在模型主动调 todo 时才变，而它
    常常连着调十几个工具都不更新 —— 界面上就一直是 0/5（实测一份 5 条的清单，
    两条活都干完了还是一格没勾）。一个计数贴在它每次工具返回的末尾足够了：
    不动 system 提示（那会逐轮打断前缀缓存），也不占一轮。要「还剩哪几条」
    就自己调 todo get，别把清单再复制一遍进来占 token。
    """
    ctx = ctx or {}
    key = str(ctx.get("session_id") or ctx.get("bot_id") or "_global")
    ai_dir = str(ctx.get("ai_dir") or "").strip()
    items = _todo_load(key, ai_dir, _todo_key(ai_dir, key))
    if not items:
        return ""
    done = sum(1 for it in items if it.get("status") == "done")
    return "[todo %d/%d]" % (done, len(items))

#: 记账口径：改盘的工具才记，只读工具记了只会让界面白扫一遍。
#: 前一组取 args.path，后一组（跑命令 / 跑脚本，落点看不出来）记通配。
_DIRTY_BY_PATH = ("write_file", "edit_file")
_DIRTY_ANY = ("run_command", "free", "run_script")

def _note_fsdirty(name: str, args: dict, result) -> None:
    """把「这次改了哪些文件」记进脏表，供界面短轮询（见 agent_fsdirty）。

    失败的工具不记：它多半压根没写盘，记了等于让界面白扫一遍。
    整个函数包在 try 里 —— 记账是旁路，绝不能因为它改了工具结果。
    """
    try:
        if not isinstance(result, dict) or not result.get("ok"):
            return
        a = args or {}
        if name in _DIRTY_BY_PATH:
            p = str(a.get("path") or "").strip()
            if p:
                agent_fsdirty.mark([p])
        elif name in _DIRTY_ANY:
            agent_fsdirty.mark([agent_fsdirty.ANY])
    except Exception as e:          # noqa: BLE001
        print("[warn] 脏表记账失败（不影响工具结果）：%s" % e)

def execute(name: str, args: dict, ctx: dict) -> dict:
    """执行一个工具调用。返回 {ok, summary, content}。

    等于 `_execute_raw` 之后再把本会话的待办进度记进 `result["todo_brief"]`
    （见 `todo_brief`）。**拼进回灌文本的位置在 agent_llm、裁剪之后**：
    直接挂在 content 尾部的话，read_file / search_text 这种常态超上限的输出
    会把那一行裁掉，等于没有。
    """
    result = _execute_raw(name, args, ctx)
    _note_fsdirty(name, args, result)
    if name in _TODO_BRIEF_SKIP or not isinstance(result, dict):
        return result
    try:
        brief = todo_brief(ctx)
    except Exception as e:          # noqa: BLE001
        # 摘要只是提醒：清单读不出来不能连累工具结果本身
        print("[warn] 待办摘要生成失败（照常返回工具结果）：%s" % e)
        return result
    if brief:
        result["todo_brief"] = brief
    return result

def _execute_raw(name: str, args: dict, ctx: dict) -> dict:
    """执行一个工具调用。返回 {ok, summary, content}。

    先查内置，再交给插件 —— 插件不能覆盖内置工具（加载时已拒绝重名）。

    **这里是全链路唯一的统一入口**，所以兜底放在这里：任何工具 / 插件
    抛出的任何异常（包括 sys.exit() 抛的 SystemExit）都只能变成
    `{ok: False, ...}` 这一次调用的失败，不许穿透到 agent 循环。
    """
    handler = _HANDLERS.get(name)
    if handler is None:
        if agent_plugins.has_tool(name):
            # free 的前置同意闸门：它能跑 free/src 下的任意 Python，所以
            # 未登记的要**在执行之前**拦一次，而不是靠提示词里的一句「先问用户」——
            # 那句话模型经常跳过（它觉得"顺手算一下"不算什么大事）。已登记的
            # （free_list.md 表里有）直接放行，见 `_free_gate`。
            # 弹的是和 run_command ASK 档同一张确认卡片（五档选项完全一致），
            # 判据、放行条件、为什么 test / yolo 模式直接放行，全在 `_free_gate`
            # 的 docstring。
            # 位置放在 `has_tool` 之内：插件被禁用时该报"未知工具"，不该报"要确认"。
            if name == "free":
                deny = _free_gate(ctx or {}, args or {})
                if deny:
                    return deny
            if name == "device":
                deny = _mouse_gate(ctx or {}, args or {})
                if deny:
                    return deny
            return _norm_result(name,
                                agent_plugins.run_tool(name, args or {}, ctx or {}))
        # MCP 工具：名字在 mcp_client 的路由表里就走它（不存在时 handles 返回 False）
        if mcp_client.handles(name):
            return _norm_result(name, mcp_client.call(name, args or {}, ctx or {}))
        names = list(_HANDLERS) + [s["function"]["name"]
                                   for s in agent_plugins.tool_schemas()]
        return {"ok": False, "summary": f"未知工具 {name}",
                "content": f"未知工具：{name}。可用工具：{', '.join(names)}"}
    try:
        return _norm_result(name, handler(args or {}, ctx or {}))
    except agent_tools.ToolError as e:
        # 参数/权限类问题，是"预期内的失败"，不值得刷日志
        return {"ok": False, "summary": str(e), "content": f"失败：{e}"}
    except KeyboardInterrupt:
        # Ctrl+C 是用户要停服务，不是工具失败 —— 吞掉就按不死了
        raise
    except BaseException as e:
        _report(ctx, "工具 %s 异常：%s: %s\n%s"
                % (name, type(e).__name__, e, traceback.format_exc()))
        return {"ok": False, "summary": f"{type(e).__name__}: {e}",
                "content": f"失败：{type(e).__name__}: {e}"}

def _default_target(ctx: dict) -> str:
    r"""没显式给路径时的默认目标。

    坑：fs_roots 配成 ["*"]（不限制范围）时，roots[0] 是字面量 "*"，
    它不是路径。直接拿去当目录用会炸出
    `NotADirectoryError: [WinError 267] 目录名称无效` —— 因为
    abspath("*") 会拼成 `C:\当前目录\*`。所以这里要把 "*" 换成一个
    真实存在的起点：优先工作区，其次项目根，最后当前进程目录。
    """
    ws = ctx.get("workspace") or ""
    if ws:
        return ws

    roots = ctx.get("roots") or []
    if roots:
        first = str(roots[0])
        if first and first != agent_tools.UNRESTRICTED:
            return first

    # 不限制范围 / roots 为空：退回到项目根（进程启动目录就是项目根）
    return ctx.get("cwd") or os.getcwd()

# ---------------------------------------------------------------------------
# 远程工作区（ssh://）：同一套工具，落到远端执行
#
# 会话数据仍然在本地 `.ai/remote/<hash>`，只有"碰文件/跑命令"这部分过 SSH ——
# 远程可能是个只读的编译容器，把状态散过去只会更难维护。
# ---------------------------------------------------------------------------
def _rmt(ctx):
    return (ctx or {}).get("remote") or None

def _is_local_abs(path, ctx=None) -> bool:
    """这个路径是**本机**的绝对路径，不能转给远程执行。

    判据全在 `path_fix.side_of`：写法能定的直接定（盘符 / UNC、Windows 远端下
    的 `/Users/…` 只可能是本机），写法两边都成立时才问磁盘 —— 先问本机
    （微秒级），本机确实有同名文件时才发一次 SFTP 确认远端有没有，远端也没有
    就归本机。以前只看写法不看文件在不在，于是 jv（Windows 远端）会话里读本机
    `C:/…/md/x.md` 被送进 SFTP，报「远程路径不存在」，而文件明明在本机躺着。
    """
    return path_fix.side_of(path, ctx) == path_fix.LOCAL

def _route_file_args(args, ctx):
    """文件类工具的统一分流：`(cfg, args, ctx)`，`cfg is None` = 走本机。

    三个判断全在 `path_fix.route`：路径自带 `ssh://`、本机写法、裸远端路径落在
    **别的**登记工作区 root 下。各入口只认这一个返回值，不再各自写「先按当前
    会话判远程、再看 ssh://」—— 那个顺序让跨工作区的路径永远走不到目标机器上
    （gp 会话里的 9401 路径会被 9400 那台 stat 成不存在）。
    """
    cfg, path, rctx = path_fix.route(args.get("path"), ctx)
    if cfg is None:
        return None, args, ctx
    a = dict(args)
    p = str(path or "").strip()
    if p:
        a["path"] = p
    else:
        # 空 path 的语义是「就用工作区根」，别给远程分支塞一个空串
        a.pop("path", None)
    return cfg, a, rctx

def _cwd_local(cfg, cwd) -> bool:
    """`run_command` 的 cwd 该在**本机**跑（True），还是交给远端。

    见 `path_fix.cwd_side`：**盘符算远端** —— `D:/workspace/jv` 既是本机绝对
    路径的写法，也是 Windows 远端会话里最常用的 cwd，判成本机会让命令跑到本机
    那份代码上。空 cwd 同理：它的语义是"在工作区根跑"，远程会话里那就是远端。
    """
    return path_fix.cwd_side(cfg, cwd)

def _rmt_path(cfg, path, base="") -> str:
    """本地写法 → 远程绝对路径。相对路径以工作区 root 为基准。

    实现在 `path_fix.remote_form`：`ssh://` 同目标降成裸路径、明确的远端绝对
    路径（`/…`、`D:/x`）原样、本机写法里夹着 root 段的剥掉那一段、其余拼
    root。对已经算出来的绝对路径**幂等** —— `_rmt_paths` 逐段复用靠的就是它。
    """
    return path_fix.remote_form(path, cfg, base)

def _rmt_paths(cfg, path) -> list:
    """`_rmt_path` 的多根版：`md,.ai/md` → 两个远程绝对路径。

    远端那几个搜索工具（search_text / find_files）的 `path`
    参数对模型承诺的是「多个用逗号分隔」，本机那侧（`_t_search_text_core`
    的 `re.split(r"[,;]", raw_path)`）早就这么做了，远程却一直把整串当**一个**
    路径去拼 —— `path="md,.ai/md"` 被拼成 `/D:/workspace/jv/md,.ai/md`，
    必然不存在，模型看到的就是「远程路径不存在」，只能自己拆成两次调用重试
    （`.ai/remote/4ec5dc98b05f/sessions/s1.json` 实测：连败 2 次、每次 2s）。

    逐段复用 `_rmt_path` 的语义（空→root、`/` 开头原样、`D:/x` 原样、否则
    root+p），所以对已经算出来的绝对路径是**幂等**的 —— 多根分派时把绝对路径
    再传回来不会二次拼接，这也是下面 `_rmt_search` 能直接递归自己的前提。
    """
    raw = str(path or "").strip()
    segs = [s.strip() for s in re.split(r"[,;]", raw) if s.strip()] if raw else []
    if not segs:
        segs = [""]
    out = []
    for s in segs:
        p = _rmt_path(cfg, s)
        if p and p not in out:
            out.append(p)
    return out or [_rmt_path(cfg, "")]

def _entry_name(e) -> str:
    """`ssh_workspace.list_dir` 的元素取名字（dict / 属性对象 / 裸字符串都认）。"""
    if isinstance(e, dict):
        return str(e.get("name") or e.get("filename") or "")
    return str(getattr(e, "filename", "") or e or "")

def _rmt_miss_hint(cfg, root) -> str:
    """路径不存在时的自纠信息。

    以前三处报错都只说一句「服务器上没有这个路径：%s（远程）。先用 list_dir
    确认。」—— 模型拿不到「到底拼成了什么」，只能猜：截图那轮它连试 3 次不同
    相对路径都失败，靠推理才想到「路径被拼到当前工作区后面了」。这里直接把
    拼出来的绝对路径和工作区根下一层目录列出来，一次就能改对。
    """
    out = ["拼成的绝对路径：%s（远程）" % root]
    base = str((cfg or {}).get("root") or "").rstrip("/")
    if base and base != str(root or "").rstrip("/"):
        out.append("工作区根：%s（相对路径以它为基准拼接）" % base)
    try:
        entries = list(_ssh_ws.list_dir(cfg, base or root) or [])
    except Exception:                 # noqa: BLE001
        entries = []
    dirs = []
    for e in entries:
        nm = _entry_name(e)
        if not nm or nm.startswith("."):
            continue
        if isinstance(e, dict) and not e.get("isDir"):
            continue        # 只列目录：模型要找的是"工程在哪一层"，文件名帮不上
        dirs.append(nm)
    if dirs:
        out.append("根下面有：%s" % "、".join(dirs))
    out.append("先用 list_dir 确认目录名再搜；相对路径以工作区根为基准，"
               "别带工程外的前缀，也可以传空串 = 整个工作区。")
    return "\n".join(out)

def _rmt_merge(subs, roots, label, args, limit_key="max_results", default=50) -> dict:
    """多根结果合并：命中行去重、说清搜了哪几个根、失败的根逐条列出。

    `subs` 与 `roots` 一一对应（每个元素是单根调用的返回 dict）。每根内部已经
    各自截到上限，合并后再按上限截一次 —— 多根时总条数不放大，模型继续收窄。
    """
    subs = list(subs or [])
    roots = list(roots or [])
    try:
        limit = max(1, min(int(args.get(limit_key) or 0) or default, 200))
    except (TypeError, ValueError):
        limit = default
    hits, seen, detail = [], set(), []
    for i, s in enumerate(subs):
        root = roots[i] if i < len(roots) else ""
        if not (s or {}).get("ok"):
            # 失败根把报错首行（「拼成的绝对路径：…」）带进明细 —— 多根里只坏一根
            # 时整个调用仍是 ok=True，模型看不到子结果 content，得在这里给线索。
            head = ((s or {}).get("content") or "").strip().splitlines()
            detail.append("· %s：%s%s" % (root, (s or {}).get("summary") or "失败",
                                          ("；" + head[0]) if head else ""))
            continue
        got = ((s or {}).get("data") or {}).get("lines") or []
        detail.append("· %s：命中 %s 条" % (root, len(got) if got else 0))
        for ln in got:
            k = str(ln)
            if k not in seen:
                seen.add(k)
                hits.append(k)
    note = "\n根明细：\n" + "\n".join(detail)
    if not hits:
        bad = [s for s in subs if not (s or {}).get("ok")]
        if bad and len(bad) == len(subs):
            # 全都失败：把每根的报错原文带上（里面已经有拼成的绝对路径和子目录）
            return {"ok": False, "summary": "远程路径都不存在",
                    "content": "\n\n".join((s or {}).get("content") or ""
                                           for s in subs),
                    "data": {"total": 0, "remote": True, "roots": roots}}
        return {"ok": True, "summary": "未找到（%d 个根）" % len(roots),
                "content": "在 %d 个根下%s都没找到（远程）：%s%s"
                           % (len(roots), label, "、".join(roots), note),
                "data": {"total": 0, "remote": True, "roots": roots,
                         "lines": []}}
    more = len(hits) > limit
    shown = hits[:limit]
    head = ("在 %d 个根下%s（远程）：%s\n（合并去重后共 %d 条%s）\n"
            % (len(roots), label, "、".join(roots), len(hits),
               "，只显示前 %d 条，用 glob / path 收窄" % limit if more else ""))
    # 命中行先让位给根明细：截断只切正文，别把「哪一根失败了」切掉。
    room = max(500, MAX_RESULT_CHARS - len(head) - len(note))
    return {"ok": True,
            "summary": "命中 %d 条（远程，%d 个根）" % (len(shown), len(roots)),
            "content": head + "\n".join(shown)[:room] + note,
            "data": {"total": len(shown), "remote": True, "roots": roots,
                     "lines": shown}}

def _ssh_path_ctx(path, ctx=None):
    """`ssh://user@host:port/abs` → (只指向该目标的 ctx, 远端绝对路径)。

    为什么需要单独一条：`_rmt(ctx)` 只认「**当前会话**就在远程工作区」，
    而实际用法经常是反过来的 —— 会话在本地（`D:\\svn`），用户让 AI 看一眼
    另一台机器上的工程。这时 path 里带着完整的 ssh:// 标识，得按**那个**
    目标去连，不能按会话判断。

    `ctx` 是原上下文：`ai_dir` / `session_id` 要带过去，否则远程写入不会记进
    `.ai/edits/` → 数据根的 `edits/`（下一轮 system 的"上一轮改了什么"就会漏掉这些改动）。

    不是 ssh:// / 没登记 / 缺连接参数 → (None, "")，调用方照本地处理。
    """
    p = str(path or "").strip()
    if not _ssh_ws or not p.startswith("ssh://"):
        return None, ""
    info = _ssh_ws.parse(p)
    if not info:
        return None, ""
    cfg = _ssh_ws.target(p)
    if not cfg:
        return None, ""
    base = ctx or {}
    return ({"remote": cfg, "workspace": info["root"], "roots": [],
             "ai_dir": base.get("ai_dir") or "",
             "session_id": base.get("session_id") or "",
             "should_cancel": base.get("should_cancel")},
            info["root"])

def _rmt_sh(s) -> str:
    return "'" + str(s).replace("'", "'\\''") + "'"

#: Windows 远端单条命令最多收多少字节。cmd 里没有 `head -n`，
#: 只能读够就在 Python 侧关通道（`run_stream(max_bytes=)`）。
_WIN_OUT_CAP = 4 * 1024 * 1024

def _platform(cfg=None):
    """这个 cfg 对应的平台对象（None = 本机）。

    远端系统的判据只有一条：root 是不是盘符写法（`/D:/...`）—— 盘符是登记时
    用户自己写下的事实，不像 `uname` 那样要额外一次往返、探测失败还得猜。
    mac / linux 远端在命令拼装上没有差别，所以探测失败回落 POSIX 就够。
    """
    if not cfg:
        return _plat.local()
    return _plat.probe_remote(cfg)


def _rmt_win(cfg) -> bool:
    """远端是不是 Windows（短判据保留：调用点多，读起来最直观）。"""
    return bool(_ssh_ws and _platform(cfg).is_win)

def _win_q(s) -> str:
    """cmd 参数：双引号包起来，内部 `"` 去掉。

    不做转义 —— cmd 里 `^"` 只在特定位置有效，去掉反而稳定；
    路径和搜索词里带双引号本身就不是合法输入。
    """
    return '"' + str(s).replace('"', '') + '"'

def _rel_prefix(s: str) -> str:
    """去掉命中行里重复的前导 `./`。

    只能用字符串前缀剥。`s.lstrip("./")` 是按**字符集**剥，`.ai/temp/x` 首字符
    就是 `.`，会被剥成 `ai/temp/x` —— 返回给模型的路径点开头的目录全没了。
    """
    s = str(s or "")
    while s.startswith("./"):
        s = s[2:]
    return s

def _join_hit(root, rel: str) -> str:
    """命中路径拼回绝对路径。

    rel 已是绝对路径时直接用：path 传的是单个文件（远端 `TGT="$T"`），rg 回的就是
    全路径，再拼一次 root 会变成 `…/envsetup.sh/envsetup.sh`。
    """
    rel = str(rel or "")
    if rel.startswith("/"):
        return rel
    return str(root or "").rstrip("/") + "/" + rel

def _win_hit_path(root, rel: str) -> str:
    """cmd 那侧回来的路径 → 工作区标识里那套绝对路径（`/D:/work/a/b`）。

    rg 在 cwd 里给的是 `./a/b`（相对），单独指一个文件时给的是
    `D:/work/a/b`（绝对、带盘符）。两种都得归一：盘符的补一个前导 `/`，
    相对的才拼 root —— 否则绝对路径又拼一次 root，变成
    `/D:/work/D:/work/a/b`。
    """
    p = str(rel or "").strip().replace("\\", "/")
    if re.match(r"^[A-Za-z]:", p):
        return "/" + p
    p = _rel_prefix(p)
    base = str(root or "").rstrip("/")
    return (base + "/" + p) if p else base

def _rmt_decode_enc(raw: bytes) -> tuple:
    """解成文本，同时告诉调用方用的是哪个编码 —— 和本地 `core._decode_enc` 同一份判据。

    以前这里只试 utf-8 / gbk 两种，而且**不剥 BOM**：`\\ufeff` 留在正文里，
    于是 edit_file 的 old_str 首行带上隐形字符就匹配不到（本地剥了、远程没剥，
    同一个文件两边行为不一致）。写回时又硬编码 utf-8，GBK 远程文件被整体转码。
    """
    return agent_tools._decode_enc(raw)

def _rmt_decode(raw: bytes) -> str:
    return _rmt_decode_enc(raw)[0]

def _enc_bytes(text: str, enc: str) -> bytes:
    """按编码编回字节。分支和 `core.write_file` 保持一致，别各写一套。"""
    e = str(enc or "utf-8").lower()
    if e == "utf-8-bom":
        return b"\xef\xbb\xbf" + text.encode("utf-8", "replace")
    if e in ("gb18030", "gbk"):
        return text.encode(e, "replace")
    return text.encode("utf-8", "replace")

#: 远程失败的统一尾巴。远程报错几乎只有两种根因 —— 连不上、路径写错，
#: 但模型看到「失败」的第一反应常是换个命令再试；不指向 list_dir 就会盲试下去。
_RMT_FAIL_TAIL = ("（远程端可能连不上，或路径不存在 —— 先用 list_dir "
                  "同一路径确认能连上、路径没写错）")

def _rmt_local_hint(cfg, path) -> str:
    """远程失败时补一句：「这条路径本机存在，却按远程发了」。

    只在 Win 远端 + `/…` 这个组合上说话 —— 那是唯一能确定误判的场景
    （判据见 `_is_local_abs`）。不点破的话，模型下一轮会继续换个工具盲试，
    用户看到的是一连串"No such file"。
    """
    p = str(path or "").strip()
    if not p.startswith("/") or not (cfg and _rmt_win(cfg)):
        return ""
    if re.match(r"^/[A-Za-z]:", p) or not os.path.exists(os.path.expanduser(p)):
        return ""
    return ("\n[提示] 这条路径**本机存在**、远端 Windows 上没有（cmd 里不存在 "
            "`/Users/…` 这种写法）—— 它看着是本机路径，却按远程发了。"
            "要读服务器上的文件，路径写成 `ssh://<host>/<盘符>:/…` 形态。")

def _rmt_read(args, ctx) -> dict:
    cfg = _rmt(ctx)
    path = _rmt_path(cfg, args.get("path"))
    # 和本地 read_file 一样限字节：远程整文件读进内存，拿它读 200MB 日志会顶上去。
    cap = agent_tools.MAX_READ_BYTES
    try:
        raw = _ssh_ws.read_bytes(cfg, path, limit=cap + 1)
    except Exception as e:            # noqa: BLE001
        raise agent_tools.ToolError(
            f"远程读取失败（{path}）：{e}" + _RMT_FAIL_TAIL
            + _rmt_local_hint(cfg, args.get("path")))
    clipped = len(raw) > cap
    if clipped:
        raw = raw[:cap]
    text = _rmt_decode(raw)
    lines = text.splitlines()
    total = len(lines)
    try:
        offset = max(1, int(args.get("offset") or 1))
        limit = max(1, min(int(args.get("limit") or 500), MAX_READ_LINES))
    except (TypeError, ValueError):
        offset, limit = 1, 500
    chunk = lines[offset - 1: offset - 1 + limit]
    # 行号格式和本地 read_file 对齐（`行号| 内容`）：两边的返回长得一样，
    # 模型就不用记两套，粘给用户看也一致。
    body = "\n".join(f"{i}| {ln}" for i, ln in enumerate(chunk, offset))
    more = "" if offset - 1 + len(chunk) >= total else \
        f"\n…（还有 {total - (offset - 1 + len(chunk))} 行，用 offset 继续）"
    if clipped:
        more += ("\n[文件超过 %d KB，只读到前 %d KB（共 %d 行是已读部分）。"
                 "要后面的内容：用 search_text 定位行号，或 run_command 跑 "
                 "`sed -n 'A,Bp' 文件` 分块看]"
                 % (cap // 1024, cap // 1024, total))
    head = (f"文件：{path}（共 {total} 行%s，远程）\n"
            % ("以上" if clipped else ""))
    # 先留出提示的位置再切正文：以前直接对整段做 [:MAX] 截断，
    # "文件过大只读了前 512KB"这种提示正好在末尾，被切掉了 —— 模型看到的
    # 就是一份看起来完整、其实只有前半段的文件。
    budget = max(0, MAX_RESULT_CHARS - len(head) - len(more) - 1)
    shown = body[:budget]
    # 记账用**实际回灌出去**的行数，不是 chunk 的行数：上面 body 是按字符
    # 预算切的，末尾可能只剩半截 —— 按 chunk 记会把没给出去的行也算成"读过"，
    # 模型据此跳过，就真的漏了。远程路径和本地一样记，实测里远程读占多数。
    returned = (shown.count("\n") + 1) if shown else 0
    seg = _read_seg_note(ctx, path, offset, returned)
    return {
        "ok": True,
        "summary": f"读取 {path}（{len(chunk)}/{total} 行%s）" % (
            "，已截断" if clipped else ""),
        "content": head + shown + seg + more,
        "data": {"path": path, "total": total, "offset": offset,
                 "lines": len(chunk), "remote": True, "truncated": clipped},
    }

def _rmt_write(args, ctx) -> dict:
    cfg = _rmt(ctx)
    path = _rmt_path(cfg, args.get("path"))
    content = args.get("content")
    if content is None:
        raise agent_tools.ToolError("content 不能为空")
    try:
        # 先探一下远程文件原本的编码（新建文件读不到 → utf-8），
        # 否则整篇写一次就把 BOM 抹了 / GBK 转成 UTF-8。
        try:
            enc = _rmt_decode_enc(_ssh_ws.read_bytes(cfg, path, limit=65536))[1]
        except Exception:                 # noqa: BLE001
            enc = "utf-8"
        _ssh_ws.write_bytes(cfg, path, _enc_bytes(str(content), enc))
    except Exception as e:            # noqa: BLE001
        raise agent_tools.ToolError(f"远程写入失败（{path}）：{e}" + _RMT_FAIL_TAIL)
    # 远程写和本地一样要清「本轮已读」账：实测里远程读占多数，AOSP 那种
    # 大文件改一段再读是最常见的组合（详见 _read_seg_forget 的注释）。
    _read_seg_forget(ctx, path)
    # 和本地 write_file 一样记进 edits：下一轮 system 的 edit_note 靠它，
    # 不记的话"上一轮改了什么"在远程工作区里永远是空的，模型跨轮容易失忆
    agent_tools.edits.record(
        (ctx or {}).get("ai_dir") or "", (ctx or {}).get("session_id") or "",
        "write_file", path=path, ok=True, old_str=None, new_str=str(content))
    n = str(content).count("\n") + 1
    return {"ok": True, "summary": f"已写入 {path}",
            "content": f"已写入 {path}（{n} 行，远程）",
            "data": {"path": path, "lines": n, "remote": True}}

def _rmt_edit(args, ctx) -> dict:
    cfg = _rmt(ctx)
    path = _rmt_path(cfg, args.get("path"))
    old = args.get("old_str")
    if old is None:
        old = args.get("old") or ""
    new = args.get("new_str")
    if new is None:
        new = args.get("new")
    if new is None:
        new = ""
    try:
        raw = _ssh_ws.read_bytes(cfg, path)
    except Exception as e:            # noqa: BLE001
        raise agent_tools.ToolError(f"远程读取失败（{path}）：{e}" + _RMT_FAIL_TAIL)
    text, enc = _rmt_decode_enc(raw)
    # 行尾：`_rmt_decode_enc` 只解码、不归一（归一在 read_file 里做），这里拿到
    # 的是原文。Windows 远端文件基本是 CRLF，而 _rmt_read 回灌给模型时按
    # `splitlines()` 拼行、`\r` 被吃掉 —— 模型手上那版一定是 \n 连接的多行文本。
    # 直接拿原文匹配就必然 0 命中，报「没找到要替换的内容」，可模型看的就是这份
    # 文件、以为 old_str 一字不差。所以匹配和替换统一在 \n 归一的文本上做，
    # 写回前再按原文件的行尾还原（纯 LF 远端归一前后一模一样，行为不变）。
    eol = "crlf" if "\r\n" in text else ("cr" if "\r" in text else "lf")
    work = text.replace("\r\n", "\n").replace("\r", "\n")
    old_m = old.replace("\r\n", "\n").replace("\r", "\n")
    new_m = new.replace("\r\n", "\n").replace("\r", "\n")
    found = work.count(old_m)
    if found == 0:
        return {"ok": False, "summary": "没找到要替换的内容",
                "content": f"{path} 里找不到 old_str 那段（远程，行尾 CRLF / LF "
                           "都试过了）。多半是缩进或上下文不一致，"
                           "先 read_file 看一眼。"}
    if found > 1 and not args.get("replace_all"):
        # 本地 edit_file 在匹配多处时是**失败**的（要求 old_str 带够上下文保证
        # 唯一）。远程以前只替换第一处，模型以为改对了、其实动的是另一段 ——
        # 在 AOSP 里同一种写法出现几十次时最容易踩。这里对齐本地行为，连行号
        # 一起给（只说"匹配到 N 处"模型还得自己数）。
        rows = []
        start = 0
        while len(rows) < 8:
            idx = work.find(old_m, start)
            if idx < 0:
                break
            rows.append(_line_at(work, idx))
            start = idx + len(old_m)
        return {"ok": False, "summary": f"匹配到 {found} 处",
                "content": f"{path} 里有 {found} 处匹配 old_str（远程，第 "
                           f"{', '.join(map(str, rows))} 行）。"
                           "请把 old_str 带到足够上下文保证唯一；"
                           "确实要全改就传 replace_all=true。"}
    count = found if args.get("replace_all") else 1
    work = work.replace(old_m, new_m, -1 if args.get("replace_all") else 1)
    # 还原行尾：CRLF 文件整篇回 \r\n，否则 svn 里整个文件都会显示成改动。
    if eol == "crlf":
        work = work.replace("\n", "\r\n")
    elif eol == "cr":
        work = work.replace("\n", "\r")
    try:
        _ssh_ws.write_bytes(cfg, path, _enc_bytes(work, enc))
    except Exception as e:            # noqa: BLE001
        raise agent_tools.ToolError(f"远程写入失败（{path}）：{e}" + _RMT_FAIL_TAIL)
    _read_seg_forget(ctx, path)
    agent_tools.edits.record(
        (ctx or {}).get("ai_dir") or "", (ctx or {}).get("session_id") or "",
        "edit_file", path=path, ok=True, old_str=old, new_str=new)
    return {"ok": True, "summary": f"已替换 {count} 处",
            "content": f"已修改 {path}（替换 {count} 处，远程）",
            "data": {"path": path, "count": count, "remote": True}}

#: Windows 远端（cmd.exe）「方言用错」的典型 stderr。出现这几句基本可以断定
#: 模型把 Linux 写法丢给了 cmd，而不是权限或路径问题。
_WIN_FAIL_MARKS = ("不是内部或外部命令", "系统找不到指定的路径",
                   "is not recognized as an internal or external command")

_WIN_CMD_HINT = (
    "\n[提示] 这台远端是 **Windows（cmd.exe）**，不是 Linux —— 用 cmd 方言："
    "列目录 `dir`、看文件 `type`、搜文本 `findstr`、切盘 `cd /d \"D:\\目录\"`；"
    "没有 `2>/dev/null`（用 `2>nul`）、没有 `;`（用 `&`）、没有 `$VAR`（用 `%VAR%`）。")


#: 失败摘要里那段「人话」最多留多少字。失败卡片只有一行，80 字够放下
#: cmd 的典型报错（`'adb' 不是内部或外部命令…`），再长会被卡片截掉。
_SUMMARY_HEAD_CHARS = 80


def _first_line(text) -> str:
    """取第一个非空行并压平空白（cmd 输出是 CRLF，`\r` 必须一起去掉）。"""
    for line in str(text or "").replace("\r", "").split("\n"):
        line = " ".join(line.split())
        if line:
            return line[:_SUMMARY_HEAD_CHARS]
    return ""


def _rc_summary(rc: int, cwd: str, win: bool, out, err) -> str:
    """远程命令的摘要：退出码 + 位置 + **一句真实报错**。

    为什么要从 err/out 里抠这一行：摘要是一行、失败卡片上最先被看到的东西，
    只写「退出码 1」等于把唯一的诊断线索藏起来 —— 用户只能反复问
    「这报错是啥」。现在 `agent_llm._result_detail` 还会把 content 截 800 字
    一起发给 UI（失败行展开成长文本），但那一份要滚动才看得全，摘要这一行
    仍然是第一眼，两边都不能空。

    取 stderr 优先、其次 stdout：cmd.exe 的「不是内部或外部命令」有时进
    stdout，而 PowerShell 的报错在 stderr，两边都看才不漏。
    """
    where = "远程 %s%s" % (cwd, "，cmd.exe" if win else "")
    err_head, out_head = _first_line(err), _first_line(out)
    if rc == 0:
        # 成功但 stderr 有东西（脚本中途报错没中断、cmd 的警告）也要说出来，
        # 否则「退出码 0」会骗人；这里不影响 ok。**只报 stderr**：stdout 的
        # 首行（`hello`、`BUILD SUCCESSFUL`）不是失败线索，写进来会被误读成报错。
        return "退出码 0（%s）%s" % (
            where, "，stderr：" + err_head if err_head else "")
    head = err_head or out_head
    if not head:
        head = "命令没有任何输出（stdout/stderr 都为空，多半是 cd 失败或那一行没执行）"
    return "退出码 %d（%s）：%s" % (rc, where, head)


def _rmt_run(args, ctx) -> dict:
    cfg = _rmt(ctx)
    cmd = str(args.get("cmd") or "")
    if not cmd.strip():
        raise agent_tools.ToolError("cmd 不能为空")
    cwd = _rmt_path(cfg, args.get("cwd") or "")
    timeout = _parse_timeout(args)
    p = _platform(cfg)
    win = p.is_win
    # 「切到 cwd 再跑」整套语法交给平台对象：cmd.exe 的
    # `cd /d … 2>nul || (… & exit /b 9)` 和 POSIX 的 `cd … 2>/dev/null || cd /`
    # 差的不是引号，是 `;` 能不能当分隔符、多行会不会被丢掉。
    script = p.run_script(cwd, cmd)
    try:
        # run_stream：边读边看停止标记，点了「停止」能马上关通道，
        # 远程进程收到 SIGPIPE 自己退出（run() 会一直阻塞到 EOF）
        rc, out, err = _ssh_ws.run_stream(
            cfg, script, timeout=timeout,
            should_cancel=(ctx or {}).get("should_cancel"))
    except Exception as e:            # noqa: BLE001
        return {"ok": False, "summary": "远程执行失败",
                "content": f"{type(e).__name__}: {e}" + _RMT_FAIL_TAIL}
    if rc == -2:
        return {"ok": True, "summary": "已取消",
                "content": "用户点了停止，远程命令已中断。",
                "data": {"exit": -2, "cwd": cwd, "remote": True,
                         "cancelled": True}}
    text = out or ""
    if (err or "").strip():
        text += "\n[stderr]\n" + err
    if win and rc not in (0, -2):
        # 光把 cmd 的报错原样转给模型不够：它下一轮照旧写 `ls -l`。
        # 这几句 stderr 是「方言用错」的典型信号，直接点明这台是 Windows。
        if any(mk in (err or "") + text for mk in _WIN_FAIL_MARKS):
            text += _WIN_CMD_HINT
    text = text[:MAX_RESULT_CHARS]
    return {"ok": rc == 0,
            # 摘要必须自带一句真实报错 —— 前端卡片只显示这一行。
            "summary": _rc_summary(rc, cwd, win, out, err),
            "content": text or "（没有输出）",
            "data": {"exit": rc, "cwd": cwd, "remote": True, "win": win}}

#: 递归列目录时**不进去**的目录（和本地 `_list_dir_recursive` / `SKIP_DIRS` 同一套）。
#: 注意是"不进去"，不是"看不见"：列表里照常出现，并标「（内容不扫描）」。
#:
#: `.ai` **故意留在这里**：搜索（search_text / find_files）进得去，但递归列表不进
#: —— 否则 `list_dir(recursive=true)` 会一次吐出 logcat 的几万行日志和成百上千张
#: 截图。要直接看 `.ai` 就把路径显式传给它，一层层列。
_LIST_SKIP = ("__pycache__", "node_modules", ".git", ".svn", ".hg", ".idea",
              ".vscode", ".gradle", ".ai", ".tox", ".repo", ".ccache",
              ".mypy_cache", ".pytest_cache", ".vs", "build", "dist", "out",
              "out_sys", "target", "obj", "venv", ".venv", "env")

def _rmt_render_rows(path: str, rows: list, max_depth: int) -> dict:
    """`[(typ, rel)]` → 递归列表的返回值（POSIX 的 find 与 Windows 的 SFTP 共用）。

    `typ` 三态：`d` 目录、`f` 文件、`D` 命中 `_LIST_SKIP` 的目录（**照列不进去**）。
    两条路产出同一种 rows，渲染就只有这一份 —— 否则 Windows 和 POSIX 的输出
    格式会慢慢跑偏，模型得学两套。
    """
    rows = sorted(rows, key=lambda x: x[1].lower())
    cut = len(rows) > RECURSIVE_LIST_LIMIT
    rows = rows[:RECURSIVE_LIST_LIMIT]
    lines, dirs, files = [], 0, 0
    for typ, p in rows:
        parts = p.split("/")
        indent = "  " * (len(parts) - 1)
        name = parts[-1]
        if typ == "D":                 # 被剪掉的噪音目录：留个标记，别让人以为没有
            lines.append("%s[跳过 %s/]" % (indent, name))
        elif typ == "d":
            dirs += 1
            lines.append(indent + name + "/")
        else:
            files += 1
            lines.append(indent + name)
    note = ("\n[已达上限 %d 行，后面还有没列出来的：用更小的 depth，"
            "或对子目录单独列一次]" % RECURSIVE_LIST_LIMIT) if cut else ""
    return {"ok": True,
            "summary": ("递归列出 %d 个目录 / %d 个文件（远程%s）"
                        % (dirs, files, "，已截断" if cut else "")),
            "content": (f"目录：{path}（远程，递归 {max_depth} 层）\n"
                        + "\n".join(lines) + note)[:MAX_RESULT_CHARS],
            "data": {"path": path, "total": len(rows), "remote": True,
                     "truncated": cut, "dirs": dirs, "files": files}}


def _rmt_list_recursive(cfg, path: str, args: dict, ctx: dict) -> dict:
    """远程递归列目录 —— 和本地 `_list_dir_recursive` 对齐。

    以前远程**根本不看 `recursive` / `depth`**，永远只列一层：用户让模型
    `list_dir(recursive=true, depth=3)`，拿回来的却是 7 个顶层目录，模型据此
    以为这棵树很浅，接着就去猜文件路径（2026-10 carplay-r16 那轮）。
    """
    try:
        max_depth = max(1, min(int(args.get("depth") or 3), 6))
    except (TypeError, ValueError):
        max_depth = 3
    # 平台对象给快路：Windows 远端走 SFTP 逐层（那台的 find 不是 GNU find，
    # `-printf` 一跑就失败），POSIX 远端返回 None，交给下面那条 find。
    # 注意这里只是"首选实现"，降级仍在（busybox 是 Linux 但同样没有 -printf，
    # 那条 find 失败后照样要回落到 walk_tree）。
    try:
        rows = _platform(cfg).recursive_list(
            cfg, path, max_depth, _LIST_SKIP, RECURSIVE_LIST_LIMIT)
    except _plat.RemotePathMissing:
        raise agent_tools.ToolError(
            "远程路径不存在（%s）" % path + _RMT_FAIL_TAIL)
    except Exception as e:            # noqa: BLE001
        raise agent_tools.ToolError(
            f"远程递归列目录失败（{path}）：{e}" + _RMT_FAIL_TAIL)
    if rows is not None:
        return _rmt_render_rows(path, rows, max_depth)
    terms = " -o ".join("-name %s" % _rmt_sh(d) for d in _LIST_SKIP)
    script = ("cd %s 2>/dev/null || exit 9; "
              "find . -mindepth 1 -maxdepth %d "
              "\\( -type d \\( %s \\) \\) -prune -printf 'D\\t%%p\\n' "
              "-o -printf '%%y\\t%%p\\n' 2>/dev/null | head -n %d"
              % (_rmt_sh(path), max_depth, terms, RECURSIVE_LIST_LIMIT + 1))
    try:
        _rc, out, err = _ssh_ws.run_stream(
            cfg, script, timeout=120,
            should_cancel=(ctx or {}).get("should_cancel"))
    except Exception as e:            # noqa: BLE001
        raise agent_tools.ToolError(f"远程递归列目录失败（{path}）：{e}" + _RMT_FAIL_TAIL)
    if _rc == -2:
        return {"ok": True, "summary": "已取消",
                "content": "用户点了停止，远程列目录已中断。",
                "data": {"path": path, "total": 0, "remote": True,
                         "cancelled": True}}

    rows = []
    for ln in (out or "").splitlines():
        if "\t" not in ln:
            continue
        typ, p = ln.split("\t", 1)
        p = p.strip()
        while p.startswith("./"):
            p = p[2:]
        if p:
            rows.append((typ, p))
    if not rows:
        # 远端 find 没有 -printf（busybox 之类）：退回一层列目录，并说清楚
        # ttl=0：agent 可能刚在远程跑过 mkdir / rm 才来列目录验证，
        # 用文件树那 8 秒短缓存会看到旧结果，把"已经改好了"判断成"没改"。
        entries = _ssh_ws.list_dir(cfg, path, ttl=0)
        flat = ["  %s%s" % (e["name"], "/" if e["isDir"] else "")
                for e in entries]
        return {"ok": True,
                "summary": "%d 项（远程，只列了一层）" % len(entries),
                "content": ("目录：%s（远程；这台机器的 find 不支持递归输出，"
                            "只列了一层，depth 未生效）\n" % path
                            + "\n".join(flat))[:MAX_RESULT_CHARS],
                "data": {"path": path, "total": len(entries), "remote": True,
                         "truncated": False, "depth_ignored": True}}

    return _rmt_render_rows(path, rows, max_depth)

def _rmt_list(args, ctx) -> dict:
    cfg = _rmt(ctx)
    path = _rmt_path(cfg, args.get("path"))
    if args.get("recursive"):
        return _rmt_list_recursive(cfg, path, args, ctx)
    try:
        # ttl=0：agent 可能刚在远程跑过 mkdir / rm 才来列目录验证，
        # 用文件树那 8 秒短缓存会看到旧结果，把"已经改好了"判断成"没改"。
        entries = _ssh_ws.list_dir(cfg, path, ttl=0)
    except Exception as e:            # noqa: BLE001
        raise agent_tools.ToolError(
            f"远程列目录失败（{path}）：{e}" + _RMT_FAIL_TAIL
            + _rmt_local_hint(cfg, args.get("path")))
    # 和本地 list_dir 对齐：全部照列（含 `.git` / `.idea`），只给"不进去"的
    # 目录标一句 —— 藏起来会让"这里是不是版本库"变成要跑命令才能回答的问题。
    if not entries:
        return {"ok": True, "summary": "空目录",
                "content": f"目录 {path} 是空的（远程）",
                "data": {"path": path, "total": 0, "remote": True}}
    lines = []
    for e in entries:
        if e["isDir"]:
            lines.append("  " + e["name"] + "/"
                         + ("  （内容不扫描）" if e["name"] in _LIST_SKIP else ""))
        else:
            lines.append("  %s  (%d B)" % (e["name"], e["size"]))
    return {"ok": True,
            "summary": f"{len(entries)} 项（远程）",
            "content": (f"目录：{path}（远程）\n" + "\n".join(lines))[:MAX_RESULT_CHARS],
            "data": {"path": path, "total": len(entries), "remote": True}}

# ---------------------------------------------------------------------------
# 各工具实现
# ---------------------------------------------------------------------------

def _t_list_dir(args: dict, ctx: dict) -> dict:
    # 本机写法 / 当前工作区 / 另一个登记工作区 / 自带 ssh://：全在 route 里一次判完
    rcfg, rargs, rctx = _route_file_args(args, ctx)
    if rcfg is not None:
        return _rmt_list(rargs, rctx)
    target = args.get("path") or _default_target(ctx)
    roots = ctx.get("roots") or []

    if args.get("recursive"):
        # 递归列表最多能走到 600 行，在 AOSP / 大工程那种树上单次要几秒，
        # 所以把取消信号传下去：用户点停止后它带着**已有结果**提前收尾，
        # 而不是硬走完（以前它完全不响应，是"停止不了"里最长的一根刺）。
        return _list_dir_recursive(target, roots, args.get("depth"),
                                   ctx.get("workspace") or ctx.get("cwd") or "",
                                   ctx.get("should_cancel"))

    # show_hidden=True：AI 要看得见 `.git` / `.svn` / `.idea`（界面树那边仍默认
    # 隐藏，两边诉求不同）。看见但不进去，见下面的「（内容不扫描）」标注。
    data = agent_tools.list_dir(target, roots, show_hidden=True,
                                base=ctx.get("workspace") or ctx.get("cwd") or "")
    if not data["entries"]:
        return {"ok": True, "summary": "空目录",
                "content": f"目录 {data['path']} 是空的",
                "data": {"path": data["path"], "total": 0, "truncated": False}}

    # 跳过目录（.git / .idea / build…）**照列**，只标一句"内容不扫描"。
    # 以前干脆不列（点条目），模型就不知道这里是不是版本库；列出来但不进去，
    # 和"空目录"是同一个语义：看得见，没内容。
    lines = ["%s %s%s%s" % ("DIR " if e["is_dir"] else "FILE", e["name"],
                            "/" if e["is_dir"] else "",
                            "  （内容不扫描）" if e.get("skip") else "")
             for e in data["entries"]]
    return {
        "ok": True,
        "summary": f"列出 {len(lines)} 项",
        "content": f"目录：{data['path']}\n" + "\n".join(lines),
        # total 给 agent_llm 的裁剪逻辑用：截断时说得出"共几项"
        "data": {"path": data["path"], "total": len(lines),
                 "truncated": bool(data.get("truncated"))},
    }

#: 递归列表最多回灌多少行。超过就停 —— 整棵树几千个文件，回灌下去
#: 模型也读不完，还占满上下文。宁可让它缩小 depth 再列。
RECURSIVE_LIST_LIMIT = 600

#: 递归列表的**时间**预算（秒）。到点就带着已有结果收尾。
#:
#: 为什么光有行数上限不够：行数上限只在「列出来之后」才生效，而真正慢的是
#: 遍历本身 —— 慢盘 / 网络盘 / 烂软链上单个 scandir 就要几百毫秒，几千个
#: 目录走一遍轻松几分钟。这段等待里没有任何异常，`_safe_exec` 兜不住，
#: 整轮对话就永久 pending（界面停在最后一条 tool_call，历史不落盘）。
#: 30 秒是给正常工程留足余量后的值（本仓 depth=6 整树实测约 1 秒）。
RECURSIVE_LIST_BUDGET = 30.0

def _list_dir_recursive(target: str, roots, depth, base: str = "",
                        should_cancel=None,
                        budget: float = RECURSIVE_LIST_BUDGET) -> dict:
    """递归列目录（`list_dir recursive=true`）。

    为什么不直接用 `dir /s`：Windows 下那会把整个树（含 .git）怼出来，
    动辄几万行，一超过单次结果上限就被截断，模型只看到前几百个文件，
    反而更容易误判"目录里就这些"。这里自己 walk、自己限深、自己跳过
    噪音目录，并在超限时明确告诉模型"还有更多，请缩小范围"。
    """
    try:
        max_depth = max(1, min(int(depth or 3), 6))
    except (TypeError, ValueError):
        max_depth = 3

    base = agent_tools.resolve(target, roots, base)
    if not os.path.isdir(base):
        raise agent_tools.ToolError(
            "不是目录：%s 是个文件。要看它的内容用 read_file，要看它所在目录"
            "用 list_dir(path=%r)" % (base, os.path.dirname(base)))

    # 和 `_LIST_SKIP` / 本地 `core._FIND_SKIP` 同一套：只影响"进不进去"，
    # 不影响"看不看得见"（下面会打 [跳过 X/]）。
    skip = set(_LIST_SKIP)

    lines = []
    dirs = files = 0
    total_size = 0
    cut = False
    #: 用户点了停止：带着**已有结果**提前收尾。这里刻意不抛异常 —— 抛出去
    #: 会把这一批工具的回填打断，模型那边就缺一条 tool 结果（上游直接 400），
    #: 而"已经列到的结构"对模型仍然有用。
    aborted = False
    #: 走了 budget 秒还没列完：和「用户停止」分开记账，note / summary 要说清
    #: 是哪种收尾 —— 一个该缩小范围重试，一个该直接问用户要不要继续。
    timed_out = False
    budget = max(1.0, float(budget or RECURSIVE_LIST_BUDGET))
    deadline = time.time() + budget
    seen_n = 0

    def walk(d: str, depth_now: int, indent: str) -> None:
        nonlocal dirs, files, total_size, cut, aborted, timed_out, seen_n
        if cut or aborted or timed_out:
            return
        try:
            with os.scandir(d) as it:
                entries = sorted(it, key=lambda e: (not e.is_dir(), e.name.lower()))
        except OSError:
            return
        for e in entries:
            # 每 200 个条目看一眼预算和停止标记：够密（纯内存判断），又不用在
            # 每个 scandir 上都摸一遍锁。计数是**全局**的，不是每个目录重置 ——
            # 否则一堆小目录永远轮不到检查。
            seen_n += 1
            if seen_n % 200 == 0 or seen_n == 1:
                if time.time() > deadline:
                    timed_out = True
                    return
                if should_cancel is not None:
                    try:
                        if should_cancel():
                            aborted = True
                            return
                    except Exception:
                        pass              # 判据出错不能把列目录带崩
            if e.name in skip:
                lines.append(f"{indent}[跳过 {e.name}/]")
                if len(lines) >= RECURSIVE_LIST_LIMIT:
                    cut = True
                    return
                continue
            try:
                is_dir = e.is_dir()
            except OSError:
                continue
            if is_dir:
                dirs += 1
                lines.append(f"{indent}{e.name}/")
                if len(lines) >= RECURSIVE_LIST_LIMIT:
                    cut = True
                    return
                if depth_now + 1 < max_depth:
                    walk(e.path, depth_now + 1, indent + "  ")
            else:
                files += 1
                try:
                    total_size += e.stat().st_size
                except OSError:
                    pass
                lines.append(f"{indent}{e.name}")
                if len(lines) >= RECURSIVE_LIST_LIMIT:
                    cut = True
                    return

    walk(base, 0, "")

    if not lines:
        if timed_out:
            # 一项都没列出来就已经超预算：不能报「空目录」，那会让模型以为
            # 这儿真的没东西，转头去猜路径。ok=False 也顺手挡住原样重试。
            return {"ok": False,
                    "summary": f"递归列目录超时（{budget:g} 秒内一项没列出来）",
                    "content": (f"目录 {base} 在 {budget:g} 秒的预算内"
                                "一项都没列出来（盘太慢或目录挂载异常）。"
                                "换个小一点的 path、或先不带 recursive 列一层看看。"),
                    "data": {"path": base, "total": 0, "truncated": False,
                             "timed_out": True}}
        if aborted:
            return {"ok": True, "summary": "已停止（还没列出内容）",
                    "content": f"用户点了停止，{base} 还没来得及列内容。",
                    "data": {"path": base, "total": 0, "truncated": False,
                             "aborted": True}}
        return {"ok": True, "summary": "空目录",
                "content": f"目录 {base} 是空的（递归 {max_depth} 层内没有内容）",
                "data": {"path": base, "total": 0, "truncated": False}}

    note = ""
    if cut:
        note = (f"\n[已达上限 {RECURSIVE_LIST_LIMIT} 行，后面还有没列出来的。"
                "用更小的 depth、或对子目录单独列一次。]")
    if timed_out:
        note += (f"\n[列到 {budget:g} 秒的时间预算就先收尾了，"
                 "后面还有没列出来的（目录太大或盘太慢）。"
                 "用更小的 depth、或对子目录单独列一次，别原样重试。]")
    if aborted:
        note += ("\n[用户点了停止，只列到这里。要继续就用 path 指到子目录、"
                 "或把 depth 调小再列一次。]")

    summary = (f"递归列出 {dirs} 个目录 / {files} 个文件"
               f"（{total_size / 1024:.1f} KB）" + ("（已截断）" if cut else "")
               + ("（超时收尾）" if timed_out else "")
               + ("（已停止）" if aborted else ""))
    return {
        "ok": True,
        "summary": summary,
        "content": (f"目录：{base}（递归 {max_depth} 层）\n"
                    + "\n".join(lines) + note)[:MAX_RESULT_CHARS],
        "data": {"path": base, "total": len(lines), "truncated": cut,
                 "dirs": dirs, "files": files, "bytes": total_size,
                 "aborted": aborted, "timed_out": timed_out},
    }

#: 「本轮已读行段」这本账的上限：单文件记这么多段，整轮记这么多文件。
#: 它不是日志，只是给模型看「这个文件我读过哪儿」，超出就丢最旧的。
_READ_SEG_MAX = 30
_READ_SEG_FILES = 80

def _merge_read_spans(spans):
    """把若干 [起, 止] 行段合并成不重叠的区间，按起始行升序。"""
    out = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out

def _read_seg_note(ctx, path, offset, returned) -> str:
    """记下这次读了哪几行，返回一句「本文件本轮读过 …」。

    为什么要在这里记账：`_t_read_file` 原本是纯函数，模型无从知道自己刚才
    读过哪儿，于是同一个大文件被反复分段读。实测一轮里对同一份
    `btif_dm.cc` 读了 5 次（offset 2795 / 670 / 300 / 495 / 360），顺序乱、
    区间还可能重叠 —— 白烧上下文，而它自认为每次都是「新的一处」。

    账记在 ctx 里：ctx 每轮重建，不需要跨轮清理，也不会串到别的会话。

    并发注意：只读工具会走线程池，这里可能多个线程同时读改写同一个 dict。
    所以统一用「取出旧列表 → 拼好新列表 → 整体赋值」，不用 append + 原地
    sort：后者会和另一个线程的遍历交错，把列表读成半截。

    写文件要清账（`_read_seg_forget`）：这本账记的是**当时那份内容**的坐标，
    文件一改就不作数了。不清的话模型会拿着改前的行号、或者被告知「内容见
    前面那次返回」而前面那次是旧代码 —— 详见 _read_seg_forget 的注释。
    """
    # 判 `is None` 而不是真假值：ctx 一开始是空 dict（假值），用 `not ctx`
    # 会把**每一次**读都当成"没有上下文"直接返回空，记账等于没做。
    if ctx is None or not path:
        return ""
    try:
        start = max(1, int(offset))
        n = int(returned)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    end = start + n - 1

    book = ctx.get("read_seg")
    if not isinstance(book, dict):
        book = {}
        ctx["read_seg"] = book
    key = str(path)
    old = list(book.get(key) or [])
    book[key] = (old + [(start, end)])[-_READ_SEG_MAX:]
    if len(book) > _READ_SEG_FILES:
        for k in list(book)[:-_READ_SEG_FILES]:
            book.pop(k, None)

    # 和前几次的重叠量：过半就当「这段刚读过」。只提示、不省略内容 ——
    # 省略等于赌模型记得住，而它记不住。
    #
    # 必须先合并再算：old 里本身可能有被包含的段（读过 300-359、360-419，
    # 又重读一次 300-419，后者就把前两段整个盖住）。直接逐个相加会把
    # 同一批行数两遍 —— 实测 1/3 的重叠被算成 2/3，误报「刚读过」。
    merged = _merge_read_spans(old)
    overlap = 0
    for s, e in merged:
        lo, hi = max(s, start), min(e, end)
        if hi >= lo:
            overlap += hi - lo + 1

    spans = _merge_read_spans(merged + [(start, end)])
    covered = sum(e - s + 1 for s, e in spans)
    shown = spans[-8:]                       # 段太多反而看不懂，只列最近的
    text = "、".join(f"{s}-{e}" if e > s else str(s) for s, e in shown)
    if len(spans) > len(shown):
        text = "…、" + text
    dup = ""
    if overlap and overlap * 2 >= (end - start + 1):
        # 后半句是兜底：写工具改文件会清账（_read_seg_forget），但
        # `run_command` 里 sed -i / 脚本改的不经过写工具，账还留着。
        dup = ("；[这段刚读过（与上文重复 %d 行），内容见前面那次返回；"
               "若该文件之后被改过，以本次返回为准]" % overlap)
    return "\n[本文件本轮已读：%s（合计 %d 行）%s]" % (text, covered, dup)

def _read_seg_forget(ctx, path) -> None:
    """文件被改过之后，把它的「本轮已读」账作废。

    为什么写要清账：那本账只记「读过哪几行」，记的是**当时那份内容**。
    文件一改，两件事同时失真 ——
      ① 行号会平移、总行数会变，`[本文件本轮已读：300-419（合计 N 行）]`
         报的是改前的坐标；
      ② 改完再读同一区间会追加「这段刚读过……内容见前面那次返回」，而
         「前面那次」返回的是改前的内容，等于诱导模型拿旧代码下结论。

    清账**不影响正文**：read_file 永远完整回灌（见 _read_seg_note 里「只
    提示、不省略」那条底线），少一句提示而已。

    清不掉的一种情况：`run_command` 里跑 `sed -i` / 脚本改文件，不经过写
    工具 → 账会残留。所以 dup 文案自己也带了「若该文件之后被改过，以本次
    返回为准」，那句话是这里的兜底。

    路径口径：读时记 `info["path"]`（`agent_tools.resolve` / `_rmt_path`
    规范化之后的），写时这四处传进来的也都是同一套规范化结果 —— 能精确匹配，
    所以按 key 只删该文件，不用整本清空。

    跨轮不需要清：ctx 每轮重建（`web_agent.py` 的 `_handle_chat` /
    `_handle_chat_stream`），账天然不跨轮、不串会话。但同一轮里的 4 个流程
    阶段共用同一个 ctx，所以「读 → 改 → 再读」全都发生在同一轮内。
    """
    if ctx is None or not path:
        return
    book = ctx.get("read_seg")
    if not isinstance(book, dict):
        return
    book.pop(str(path), None)

def _t_read_file(args: dict, ctx: dict) -> dict:
    rcfg, rargs, rctx = _route_file_args(args, ctx)
    if rcfg is not None:
        return _rmt_read(rargs, rctx)
    path = args.get("path") or ""
    if not path:
        raise agent_tools.ToolError("path 不能为空")

    info = agent_tools.read_file(path, ctx.get("roots") or [],
                                 base=ctx.get("workspace") or ctx.get("cwd") or "")
    lines = info["text"].splitlines()
    total = len(lines)

    try:
        offset = max(1, int(args.get("offset") or 1))
        limit = max(1, min(int(args.get("limit") or 500), MAX_READ_LINES))
    except (TypeError, ValueError):
        offset, limit = 1, 500

    chunk = lines[offset - 1: offset - 1 + limit]
    head = (f"文件：{info['path']}（共 {total} 行，本次返回第 "
            f"{offset}-{offset + len(chunk) - 1} 行）"
            + ("\n[文件超过 512KB，只读了前面一部分；更后面请用 search_text 定位]"
               if info["truncated"] else ""))

    # 结果长度也要限。按**行**裁而不是切字符串：切在半行上，模型会以为
    # 那一行本来就不完整；而且不告诉它"读到第几行"，它只能从头重读。
    budget = MAX_RESULT_CHARS - len(head) - 200
    kept, used = [], 0
    for i, line in enumerate(chunk):
        piece = f"{i + offset}| {line}"
        cost = len(piece) + 1
        if used + cost > budget:
            break
        kept.append(piece)
        used += cost

    note = ""
    if offset - 1 + len(kept) < total:
        next_offset = offset + len(kept)
        note = (f"\n[已截断：本次只回灌到第 {next_offset - 1} 行（单次结果上限 "
                f"{MAX_RESULT_CHARS} 字符）。继续读请用 offset={next_offset}]")

    # 「本轮已读过哪儿」放正文尾巴、截断续读提示之前：后者带着具体的
    # offset= 数字，更该挨着模型的眼睛，别被这句挤到中间。
    seg = _read_seg_note(ctx, info["path"], offset, len(kept))

    return {
        "ok": True,
        "summary": f"读取 {os.path.basename(info['path'])} 第 {offset} 行起 {len(kept)} 行",
        "content": f"{head}\n" + "\n".join(kept) + seg + note,
        # 结构化元信息：agent_llm 的裁剪逻辑靠它算出"下次从哪读"
        "data": {"path": info["path"], "offset": offset,
                 "returned": len(kept), "total": total,
                 "next": offset + len(kept) if note else None},
    }

def _file_eol(path: str) -> str:
    """探一下文件当前的换行风格，写回时照原样还回去。

    不这么做的话，agent 改过一次的 CRLF 文件就变成 LF 了 ——
    在 Windows 工程里这会让整文件在 diff / svn status 里显示成全改。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(65536)
    except OSError:
        return "lf"
    if b"\r\n" in head:
        return "crlf"
    if b"\r" in head:
        return "cr"
    return "lf"

def _file_encoding(path: str) -> str:
    """探一下文件当前的编码，写回时照原样还回去（和 `_file_eol` 一对）。

    不这么做的话，agent 整篇写一次 BOM 文件就把 BOM 抹了、GBK 文件就变
    UTF-8 —— svn diff 里整个文件都是改动，编译器还可能报乱码。
    文件不存在（新建）时返回 utf-8：不能让新文件凭空长出一个 BOM。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(65536)
    except OSError:
        return "utf-8"
    # 复用 read_file 那套判据，保证「读出来的编码」和「写回去的编码」同一个名字
    return agent_tools._decode_enc(head)[1]

def _line_at(text: str, index: int) -> int:
    return text.count("\n", 0, max(0, index)) + 1

def _auto_check(path: str) -> dict:
    """edit_file 落盘后就地校验一次，返回 `agent_tools.check_file` 的结论。

    只挂 **edit_file**（不挂 write_file）：精确替换是最容易改坏结构的动作
    （少了右括号、删了半行），而「整篇写」之后通常紧接着还要 edit，同一份
    改动会验两遍。整篇写坏的那种，交付核对（`agent_llm._audit`）那一遍
    批量校验兜得住 —— 校验只留这两处。

    为什么由写入动作自己触发、而不是留给模型调 check_files：模型改坏那一刻
    它**并不知情** —— 要么想不起来校验，要么等到交付才发现，而交付那一步
    没有编辑工具，改都改不了。

    失败**不影响写入结果**：文件确实写进去了，报 ok=False 会让模型以为没写
    成功，接着重写一遍 —— 那才是真的丢内容。
    """
    try:
        return agent_tools.check_file(path)
    except Exception as e:      # 校验器自己崩了，不能连累已经成功的写入
        return {"file": path, "kind": "error", "ok": True,
                "supported": False,
                "output": "%s: %s" % (type(e).__name__, e)}

def _check_line(chk: dict) -> str:
    """把校验结论拼成给模型看的一小段话。空串 = 这个后缀没有校验器，不吭声。

    没有校验器时保持沉默（.md 走的就是这条）：多一句「未校验（markdown）」
    只会让它以为出了事，去跑一遍 check_files 求心安。
    """
    if not isinstance(chk, dict) or not chk.get("supported"):
        return ""
    rel = os.path.basename(str(chk.get("file") or ""))
    out = "\n".join((chk.get("output") or "").splitlines()[:12])
    if chk.get("ok"):
        return "校验：✓ %s 通过（%s）" % (rel, chk.get("kind") or "")
    return ("⚠ 校验没通过：%s（%s）\n%s\n"
            "写入本身是成功的，但这份文件现在结构有问题 —— 当场按上面的报错"
            "改掉，别留到交棒。" % (rel, chk.get("kind") or "", out))

def _t_write_file(args: dict, ctx: dict) -> dict:
    rcfg, rargs, rctx = _route_file_args(args, ctx)
    if rcfg is not None:
        return _rmt_write(rargs, rctx)
    path = args.get("path") or ""
    content = args.get("content")
    if not path:
        raise agent_tools.ToolError("path 不能为空")
    if content is None:
        raise agent_tools.ToolError("content 不能为空")

    roots = ctx.get("roots") or []
    base = ctx.get("workspace") or ctx.get("cwd") or ""
    target = agent_tools.resolve(path, roots, base)
    eol = _file_eol(target) if os.path.isfile(target) else "lf"
    enc = _file_encoding(target)

    try:
        agent_tools.write_file(target, str(content), roots, eol=eol,
                               encoding=enc, base=base)
    except OSError as e:
        raise agent_tools.ToolError(f"写入失败：{e}")
    # 整篇重写之后，之前记下的行段全部作废（行号会平移，总行数也变了）。
    # 必须放在写入**成功之后**：写失败时文件没变，旧账仍然有效。
    _read_seg_forget(ctx, target)

    size = len(str(content))
    # 改动记录：落盘索引 + 正文。新建时 old_str 为空，方便以后看出是「从无到有」
    agent_tools.edits.record(
        ctx.get("ai_dir") or "", ctx.get("session_id") or "",
        "write_file", path=target, ok=True,
        old_str=None, new_str=str(content))
    # 这里**不校验**：整篇写的坏文件由交付核对（agent_llm._audit）那一遍兜。
    # 写一次验一次的代价是同一份改动被验两遍（新建完通常接着 edit）。
    return {
        "ok": True,
        "summary": f"写入 {os.path.basename(target)}（{size} 字符）",
        "content": f"已写入 {target}，共 {size} 字符。",
        "data": {"path": target},
    }

def _xfer_remote(args, ctx):
    """`remote` 参数 → (cfg, 远程绝对路径)。

    两种写法都要认：
      - `ssh://user@host:port/abs`：指定目标，和工作区无关（会话在本地也能用）
      - 普通路径 / 相对路径：按**当前会话**的远程工作区补全
    """
    if not _ssh_ws:
        raise agent_tools.ToolError("这个版本没加载 SSH 远程工作区模块")
    raw = str(args.get("remote") or "").strip()
    if not raw:
        raise agent_tools.ToolError("remote 不能为空")
    rctx, rpath = _ssh_path_ctx(raw, ctx)
    if rctx:
        return rctx["remote"], rpath
    cfg = _rmt(ctx)
    if not cfg:
        raise agent_tools.ToolError(
            "当前会话不是 SSH 远程工作区，remote 必须写完整路径 "
            "`ssh://user@host:port/abs/path`")
    return cfg, _rmt_path(cfg, raw, (ctx or {}).get("workspace") or "")

def _t_remote_fetch(args: dict, ctx: dict) -> dict:
    """远程 → 本机。目录会递归展开，`pattern` 过滤文件名。"""
    cfg, rsrc = _xfer_remote(args, ctx)
    local = str(args.get("local") or "").strip()
    if not local:
        raise agent_tools.ToolError("local 不能为空（本机目标路径）")
    recursive = bool(args.get("recursive"))
    pattern = str(args.get("pattern") or "").strip()
    overwrite = bool(args.get("overwrite"))

    roots = ctx.get("roots") or []
    base = ctx.get("workspace") or ctx.get("cwd") or ""
    # 落到**本机磁盘**，所以必须过 fs_roots 守卫 —— 和 write_file 同一套规矩，
    # 否则等于给模型开了一个任意写盘的口子。
    dest = agent_tools.resolve(local, roots, base)

    is_dir = False
    try:
        cli, s = _ssh_ws._sftp(cfg)
        try:
            is_dir = _ssh_ws._is_dir(s, rsrc)
        finally:
            try:
                s.close()
            finally:
                cli.close()
    except Exception as e:                      # noqa: BLE001
        raise agent_tools.ToolError(f"连不上远程或路径不存在：{e}" + _RMT_FAIL_TAIL)

    items = [{"remote": rsrc, "rel": os.path.basename(rsrc), "size": 0}]
    if is_dir:
        if not recursive:
            raise agent_tools.ToolError(
                f"{rsrc} 是目录，要下载目录请把 recursive 设成 true"
                "（可配合 pattern 只取 *.so 这类文件）")
        items = _ssh_ws.walk(cfg, rsrc, recursive=True, pattern=pattern)
        if not items:
            return {"ok": False, "summary": "远程没有匹配的文件",
                    "content": f"{rsrc} 下没有符合 pattern={pattern or '(全部)'} 的文件。"}

    ok, failed, total = [], [], 0
    for it in items:
        target = os.path.join(dest, it["rel"].replace("/", os.sep))
        try:
            r = _ssh_ws.download(cfg, it["remote"], target, overwrite=overwrite)
            total += r["size"]
            ok.append(it["rel"])
        except Exception as e:                  # noqa: BLE001
            failed.append(f"{it['rel']}: {e}")

    if not ok:
        raise agent_tools.ToolError(
            "一个都没下载成功：\n" + "\n".join(failed[:10]))
    head = f"已下载 {len(ok)} 个文件（{_human_size(total)}）→ {dest}"
    detail = "\n".join(ok[:50]) + ("\n…" if len(ok) > 50 else "")
    if failed:
        detail += "\n\n失败 %d 个：\n%s" % (len(failed), "\n".join(failed[:10]))
    return {"ok": True, "summary": head,
            "content": head + ("\n" + detail if detail else "")}

def _t_remote_push(args: dict, ctx: dict) -> dict:
    """本机 → 远程。方向反过来，规矩一样。"""
    cfg, rdst = _xfer_remote(args, ctx)
    local = str(args.get("local") or "").strip()
    if not local:
        raise agent_tools.ToolError("local 不能为空（本机源路径）")
    overwrite = bool(args.get("overwrite"))
    pattern = str(args.get("pattern") or "").strip()
    recursive = bool(args.get("recursive"))

    roots = ctx.get("roots") or []
    base = ctx.get("workspace") or ctx.get("cwd") or ""
    src = agent_tools.resolve(local, roots, base)
    if not os.path.exists(src):
        raise agent_tools.ToolError(
            f"本机没有这个路径：{src}。先 list_dir 确认目录名拼对了；"
            "local 给相对路径时是相对工作区根，不是相对进程 cwd")

    items = [{"local": src, "rel": os.path.basename(src)}]
    if os.path.isdir(src):
        if not recursive:
            raise agent_tools.ToolError(
                f"{src} 是目录，要上传目录请把 recursive 设成 true")
        import fnmatch
        items = []
        for dp, dns, fns in os.walk(src):
            dns[:] = [d for d in dns if d not in _ssh_ws.XFER_SKIP_DIRS]
            for fn in fns:
                if pattern and not fnmatch.fnmatch(fn, pattern):
                    continue
                full = os.path.join(dp, fn)
                rel = os.path.relpath(full, src).replace(os.sep, "/")
                items.append({"local": full, "rel": rel})
        if not items:
            return {"ok": False, "summary": "本机没有匹配的文件",
                    "content": f"{src} 下没有符合 pattern={pattern or '(全部)'} 的文件。"}

    ok, failed = [], []
    for it in items:
        rel = it["rel"] if len(items) > 1 or os.path.isdir(src) else \
            os.path.basename(it["rel"])
        target = rdst.rstrip("/") + "/" + rel
        try:
            _ssh_ws.upload(cfg, it["local"], target, overwrite=overwrite)
            ok.append(rel)
        except Exception as e:                  # noqa: BLE001
            failed.append(f"{rel}: {e}")

    if not ok:
        raise agent_tools.ToolError("一个都没上传成功：\n" + "\n".join(failed[:10]))
    head = f"已上传 {len(ok)} 个文件 → {rdst}"
    detail = "\n".join(ok[:50]) + ("\n…" if len(ok) > 50 else "")
    if failed:
        detail += "\n\n失败 %d 个：\n%s" % (len(failed), "\n".join(failed[:10]))
    return {"ok": True, "summary": head,
            "content": head + ("\n" + detail if detail else "")}

def _human_size(n: int) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%.1f GB" % n

def _not_found_hint(text: str, old: str) -> str:
    """old_str 没匹配上时，尽量告诉模型"差在哪"，别让它盲改。"""
    tip = ("old_str 必须和文件里的内容逐字符一致（含缩进、空格、换行）。"
           "请先用 read_file 看一眼那段代码，再原样复制。")
    stripped = old.strip()
    if not stripped:
        return "old_str 不能为空。"
    first = stripped.splitlines()[0].strip()
    hits = []
    start = 0
    while len(hits) < 5:
        idx = text.find(first, start)
        if idx < 0:
            break
        hits.append(_line_at(text, idx))
        start = idx + len(first)
    if hits:
        return (f"没匹配到整段 old_str，但文件第 {', '.join(map(str, hits))} 行"
                f"出现过它的首行 `{first[:60]}` —— 多半是缩进或上下文不一致。" + tip)
    return f"文件里找不到 `{first[:60]}` 这段内容。" + tip

def _t_edit_file(args: dict, ctx: dict) -> dict:
    """精确替换：只动 old_str 那一段，其余字节原样保留。

    为什么要有它：只有 write_file 的时候，改一行也得先整篇读、再整篇写，
    一轮至少两次调用加几千 token，还容易顺手改坏别处。
    """
    rcfg, rargs, rctx = _route_file_args(args, ctx)
    if rcfg is not None:
        return _rmt_edit(rargs, rctx)
    path = args.get("path") or ""
    if not path:
        raise agent_tools.ToolError("path 不能为空")

    old = args.get("old_str")
    if old is None:
        old = args.get("old")
    new = args.get("new_str")
    if new is None:
        new = args.get("new")
    if not isinstance(old, (str, int, float)) or str(old) == "":
        raise agent_tools.ToolError("old_str 不能为空；要新建内容请用 write_file")
    if new is None:
        new = ""
    old, new = str(old), str(new)
    replace_all = bool(args.get("replace_all"))

    roots = ctx.get("roots") or []
    # 这里要的是**整篇**文本（old_str 可能落在文件末尾），所以按编辑上限读，
    # 不能吃 read_file 那个 512KB 的默认值 —— 那个是给模型看内容的闸门。
    info = agent_tools.read_file(path, roots,
                                 base=ctx.get("workspace") or ctx.get("cwd") or "",
                                 max_bytes=agent_tools.MAX_EDIT_BYTES)
    if info.get("truncated"):
        raise agent_tools.ToolError(
            "文件超过编辑上限（%d MB），没读全就没法保证 old_str 唯一匹配。"
            "兜底两条：write_file 整篇重写、run_command 配 sed/awk 按行改。"
            % (agent_tools.MAX_EDIT_BYTES // (1024 * 1024)))

    text = info["text"]
    count = text.count(old)
    if count == 0:
        raise agent_tools.ToolError(_not_found_hint(text, old))

    if count > 1 and not replace_all:
        rows = []
        start = 0
        while len(rows) < 8:
            idx = text.find(old, start)
            if idx < 0:
                break
            rows.append(_line_at(text, idx))
            start = idx + len(old)
        raise agent_tools.ToolError(
            f"old_str 匹配到 {count} 处（第 {', '.join(map(str, rows))} 行），"
            "无法确定改哪一处。请带上更多上下文使它唯一，"
            "或确认都要改时传 replace_all=true。")

    updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    line = _line_at(text, text.find(old))
    # encoding 必须一起传：read_file 说了它用的是哪个编码（utf-8-bom / gbk），
    # 不传的话 write_file 默认 utf-8 —— 带 BOM 的文件改一行就丢了 BOM，
    # GBK 文件整篇被重编码，diff 里整个文件都是改动。
    agent_tools.write_file(info["path"], updated, roots,
                           eol=info.get("eol") or "lf",
                           encoding=info.get("encoding") or "utf-8")
    # 编辑只动了一段，但后面所有行的行号都平移了，之前记的行段不再对得上
    # 那份新内容 —— 整个文件的账一起作废，宁可让模型重读一次。
    _read_seg_forget(ctx, info["path"])

    removed = max(1, len(old.splitlines()))
    added = max(1, len(new.splitlines())) if new.strip() else 0
    times = count if replace_all else 1
    tail = f"，共 {times} 处" if times > 1 else ""

    # 给一段替换后的上下文：模型能立刻看出位置对不对，省掉一次 read_file
    lines = updated.splitlines()
    lo = max(1, line - 2)
    hi = min(len(lines), line + max(added, 1) + 2)
    snippet = "\n".join(f"{i}| {lines[i - 1]}" for i in range(lo, hi + 1))

    # 改动记录：old/new 全文落到 NNNN.json，索引里只留元信息 + 指向正文
    agent_tools.edits.record(
        ctx.get("ai_dir") or "", ctx.get("session_id") or "",
        "edit_file", path=info["path"], ok=True, old_str=old, new_str=new,
        line=line, added=added, removed=removed)

    chk = _auto_check(info["path"])
    note = _check_line(chk)
    head = ""
    if note:
        # 没通过时**顶到最前面**：snippet 有十几行，报错埋在底下等于没报。
        head = note + "\n\n"
    return {
        "ok": True,
        "summary": f"编辑 {os.path.basename(info['path'])}（第 {line} 行附近，"
                   f"-{removed} +{added} 行{tail}）"
                   + ("，校验没通过" if note and not chk.get("ok") else ""),
        "content": (head + f"已编辑 {info['path']}：第 {line} 行起，"
                    f"-{removed} +{added} 行{tail}。\n{snippet}")[:MAX_RESULT_CHARS],
        "data": {"path": info["path"], "check": chk},
    }

def _parse_timeout(args: dict) -> int:
    """取模型给的超时秒数。

    必填：没有就拒绝执行。这不是为难模型 —— 它比用户更清楚命令要跑多久，
    让它每题一次，比所有命令都吃一个硬编码的 120s 靠谱得多。
    """
    raw = args.get("timeout")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise agent_tools.ToolError(
            "run_command 必须带 timeout 参数（秒）。请自己估一个："
            "查看类 10-30，单次脚本 60-120，构建/全量检查 180-300，"
            "装依赖类 240-600。不确定就取小值，超时会明确告诉你，再加大重跑。")
    try:
        sec = int(float(raw))
    except (TypeError, ValueError):
        raise agent_tools.ToolError(f"timeout 必须是数字（秒），收到的是 {raw!r}")
    # 下限 5 秒免得模型填 0 把所有命令秒杀；上限 30 分钟，
    # 再长就不该在对话里同步等，应该丢后台。
    return max(5, min(1800, sec))

#: `gradlew tasks` 的形状。`tasks` / `task` 都认（Gradle 8 起规范名是 tasks，
#: 但脚本里写 `task 名字 { }` 的工程一大把，模型照抄时不一定会改）。
_GRADLE_TASKS_RE = re.compile(r"\bgradlew?(?:\.bat)?\b[^\n|]*\btasks?\b", re.I)

#: 管道后这些命令 = 按关键词**过滤任务名**（不是要看全量）。
_GRADLE_FILTER_FAMILY = {"findstr", "grep", "egrep", "fgrep", "rg", "ack", "ag",
                         "select-string", "sls"}

def _gradle_tasks_keywords(cmd: str):
    """这条命令是不是「为了按关键词找任务名去跑 Gradle」；是就返回关键词列表。

    为什么要专门拦：`gradlew tasks --all` 的耗时**几乎全在配置阶段** —— Gradle
    要把每个模块的 build.gradle evaluate 一遍（Android 工程还要加载 AGP），
    而"只想看 makeConfig / exportConfig 两个名字"跟这个成本完全不成比例：
    `D:\\workspace\\demo` 实测一条 `gradlew tasks --all | findstr …` 跑 90 秒，
    界面上就是"卡住不动"（java 子进程满载，python 主进程 CPU 一点没涨）。
    任务名本身就是 build.gradle 里的字面量，搜一下就到，还能看到文件:行号。

    只拦**带过滤**的那种：`| findstr X` / `| grep X` 说明它只找特定几个名字；
    不带管道的 `gradlew tasks` 是真要看全量列表，放行。认不出返回 None。
    """
    text = str(cmd or "")
    if not text.strip() or "|" not in text:
        return None
    if not _GRADLE_TASKS_RE.search(text):
        return None
    words = []
    for seg in text.split("|")[1:]:
        try:
            tokens = shlex.split(seg, posix=True)
        except ValueError:
            tokens = seg.split()
        for i, t in enumerate(tokens):
            if os.path.basename(str(t)).lower() not in _GRADLE_FILTER_FAMILY:
                continue
            for w in tokens[i + 1:]:
                w = str(w)
                if w.startswith("--"):
                    continue
                if w.startswith("/") or w.startswith("-"):
                    # `findstr /c:"a b"`：关键词藏在选项里
                    if ":" not in w:
                        continue
                    w = w.split(":", 1)[1]
                for piece in w.replace('"', " ").replace("'", " ").split():
                    if re.search(r"[A-Za-z_]", piece):
                        words.append(piece)
    return words or None

def _t_run_command(args: dict, ctx: dict) -> dict:
    # ---- 拦一次"用 shell 搜文件" ----
    # 只在**本轮第一次**拦：同一轮里第二次还这么写，说明它就是要用 shell
    # （管道、特殊过滤），这次真跑，别把任务卡死。ctx 是本轮共享的，下一轮
    # 用户再说一句话时计数自动清零 —— 既不会永久禁用，也不会反复骚扰。
    cmd_text = str(args.get("cmd") or "")
    hint = _grep_file_search(cmd_text)
    if hint and not int(ctx.get("grep_search_blocked") or 0):
        ctx["grep_search_blocked"] = 1
        if hint.get("pattern"):
            sug = "search_text(%s)" % ", ".join(
                "%s=%s" % (k, json.dumps(v, ensure_ascii=False)
                           if isinstance(v, str) else ("true" if v else "false"))
                for k, v in hint.items())
        else:
            # `grep -c ""` 这种是在数行数：read_file 的返回里就带 (已读/总行数)
            sug = "read_file(path=%s) —— 返回里就写着总行数" % json.dumps(
                hint.get("path") or "", ensure_ascii=False)
        return {
            "ok": False,
            "summary": "已拦截：文件搜索请用 search_text",
            "content": (
                "这条命令是在**搜文件内容**，被拦下了，没有执行。\n"
                "这类活有专用工具（同样在服务器本机跑，但会跳过 out/ build/、"
                "限制条数、带行号，输出也省 token）。\n\n"
                "照着这条调用（推荐，一次就够）：\n%s\n\n"
                "★ 如果确实必须用 shell（要管道给别的命令、要 -A/-B 之外的"
                "特殊处理），**原样再调用一次本工具**，这次会真的执行。"
                "不要改用 sed / awk / cat 绕过 —— 那些同样有替代工具。"
                % sug),
            "data": {"blocked": True, "suggestion": hint},
        }

    # ---- 拦一次「跑 Gradle 只为按名字找任务」 ----
    # 和上面那条的区别：这不是"有替代工具"，而是同样的结果**贵两个数量级**
    # （90 秒 vs 1 秒），而且界面上表现为卡死。同样只在本轮第一次拦。
    gwords = _gradle_tasks_keywords(cmd_text)
    if gwords and not int(ctx.get("gradle_tasks_blocked") or 0):
        ctx["gradle_tasks_blocked"] = 1
        return {
            "ok": False,
            "summary": "已拦截：找 Gradle 任务名用 search_text",
            "content": (
                "这条命令没执行：`gradlew tasks` 的耗时**几乎全在配置阶段**"
                "（Gradle 要把每个模块的 build.gradle evaluate 一遍，Android 工程"
                "还要加载 AGP），只为看几个任务名不值得 —— `D:\\workspace\\demo` "
                "实测 90 秒。\n"
                "任务名本身就是 build.gradle / *.gradle.kts 里的字面量"
                "（`tasks.register(\"makeConfig\", …)` 或 `task makeConfig(type: …)`），"
                "搜一下一秒出结果，还能顺带看到它在哪个文件哪一行。\n\n"
                "照着这条调用（推荐）：\n"
                "search_text(pattern=%s, path=%s, glob=\"*.gradle,*.kts,*.gradle.kts\", "
                "regex=true)\n\n"
                "★ 确实要看**全量任务列表**（不是按名字找）时，去掉管道"
                "（`| findstr` / `| grep`）直接跑 `gradlew tasks --all`，那种不拦。\n"
                "★ 确实必须看 Gradle 的真实解析结果时，**原样再调用一次本工具**，"
                "这次会真的执行。"
                % (json.dumps("|".join(re.escape(w) for w in gwords),
                              ensure_ascii=False),
                   json.dumps(args.get("cwd") or "", ensure_ascii=False))),
            "data": {"blocked": True, "suggestion": {"keywords": gwords}},
        }

    # cwd 直接给 ssh:// 目标：会话在本地也去**那台机器上**跑（git / make /
    # grep 这些文件工具替代不了的事）。走的是登记好的密码（paramiko），
    # 和系统 ssh 的 ~/.ssh 密钥无关 —— 后者在这种机器上通常根本没配。
    #
    # 必须排在下面那个远程分支**之前**：远程会话里 cwd 带 ssh:// 时先走
    # `_rmt_path` 会把它当相对路径拼到 root 下（实测拼出
    # `/D:/workspace/jv/ssh://user@192.0.2.80:22/D:`）。
    rctx, rpath = _ssh_path_ctx(args.get("cwd"), ctx)
    if rctx:
        return _rmt_run(dict(args, cwd=rpath), rctx)
    # 远程会话不剥夺本机执行：cwd 是本机路径就在本机跑。以前这里无条件
    # `return _rmt_run`，于是 jv 会话里 cwd=/Users/… 的命令被拼成
    # `cd /d "/Users/…"`，cmd 报「系统找不到指定的路径」、退出码 9 ——
    # 用户看到的是"远程跑失败了"，而那条命令本来该在本机跑。
    rcfg = _rmt(ctx)
    # local:true = 明说"这条在本机跑"，盖过 cwd 判据。光靠 _cwd_local 不够：
    # 它的语义是"这条路径只可能在本机"，而**空 cwd 的语义是"在工作区根跑"**
    # —— 远程会话里那就是远端。于是 `uname -a && ls -la /Users/…` 这种明显
    # 冲本机来的命令被发到 Windows cmd，`uname`/`ls` 都不存在、0 秒退出码 1。
    if (rcfg and _ssh_ws and not bool(args.get("local"))
            and not _cwd_local(rcfg, args.get("cwd"))):
        return _rmt_run(args, ctx)
    cmd = args.get("cmd") or ""
    if not cmd.strip():
        raise agent_tools.ToolError("cmd 不能为空")

    # 空 cwd 的落点**按 local 分流**，不是报错 —— 模型经常省略它，而这三种
    # 落点各自都有唯一合理解释：
    #   local=false + 远程会话 → 远端工作区根（上面那个分支已 return，到不了这）
    #   local=true  + 远程会话 → 本机数据目录 `remote/<工程>`（ctx["local_dir"]）
    #   本地会话（无 remote）  → 本机工作区根（_default_target 的答案）
    # 以前这里一律 `raw or _default_target(ctx)`：远程会话里 _default_target 返回
    # `ssh://user@…`，本机 Popen 拿它当目录 →
    # `FileNotFoundError: [Errno 2] No such file or directory: 'ssh://…'`（实测）。
    #
    # local=true 的空 cwd 为什么落到 `remote/<工程>` 而不是用户主目录：那个目录
    # 是远程工作区在这台机器上的数据根（ssh_workspace.local_dir_for 建的，
    # 笔记 / 产物都存那儿），"在本机跑这条命令"最常见的落点就是它。
    # 只有拿不到 local_dir（非 ssh 工作区 / 老调用点没传）才退到主目录。
    want_local = bool(args.get("local")) and bool(rcfg)
    raw_cwd = str(args.get("cwd") or "").strip()
    if raw_cwd:
        cwd = raw_cwd
    elif want_local:
        cwd = (str(ctx.get("local_dir") or "").strip()
               or os.path.expanduser("~"))
    else:
        cwd = _default_target(ctx)
    # 远程会话里 ctx["roots"] 首位是 `ssh://…`（web_agent.py:8911-8913 拼的）。
    # 本机执行时它既不是路径、也不会是任何本机目录的前缀，留着只会让边界检查
    # 把合法的本机 cwd 判成越界；全被过滤掉时把边界收成这条 cwd 本身。
    roots = [r for r in (ctx.get("roots") or [])
             if not str(r).startswith("ssh://")]
    if not roots:
        roots = [cwd]
    timeout = _parse_timeout(args)
    confirmed = bool(args.get(agent_tools.CONFIRM_ARG))
    # ASK 档（删除 / reset --hard / revert / kill 这类）：**先问用户**，问到才放行。
    # 以前是「拒绝 + 让模型自己带 _confirmed 重来一次」—— 界面上一张卡都没有，
    # 用户在气泡里看到一条命令的同时，模型下一轮就替他把"确认"点了。
    # 顺序也有讲究：放在远程分支（上面已 return）之后、真正跑之前 ——
    # 远程命令的定级在服务器那侧的 core 里做，本地弹卡片问的是**另一台机器**上
    # 会发生什么，问了也不算数。
    if not confirmed:
        level, why = agent_tools.classify_command(cmd)
        if level == "ask":
            if agent_modes.no_confirm_of(ctx.get("mode")):
                # 模式级全权授权（永久模式）：这个模式下用户已经放弃逐条点头。
                # 取不到 mode / 字段缺失一律按"要问"处理（no_confirm_of 的默认 False）。
                confirmed = True
            elif _confirm_allowed(ctx, why):
                confirmed = True
            else:
                picked = _ask_confirm(cmd, why, ctx)
                if picked == "拒绝执行":
                    agent_tools.edits.record(
                        ctx.get("ai_dir") or "", ctx.get("session_id") or "",
                        "run_command", ok=False, cmd=cmd, note="用户拒绝执行")
                    return {
                        "ok": False,
                        "summary": "用户拒绝执行",
                        "content": (
                            "用户在确认卡片里点了「拒绝执行」，这条命令**没有跑**。\n"
                            "不要重试，也不要换个写法绕过去（`python -c`、`sed`、"
                            "`xargs`、先写脚本再跑，都算绕过）。\n"
                            "要么先问用户这条路还要不要走，要么改用别的方式达成目的；"
                            "都不行就把现状和原因告诉用户。"),
                        "data": {"rejected": True, "reason": why},
                    }
                if picked:
                    _confirm_allow(ctx, why, picked)
                    confirmed = True
    # 用户点「停止」时它返回 True：跳出循环 -> 生成器关闭 -> 进程被 kill
    should_cancel = ctx.get("should_cancel")
    out = []
    size = 0
    total_lines = 0
    truncated = False

    # stop_when 必须在这里传下去：core 的读循环每 0.1 秒空转一次，空转时
    # 就问它（core.py:1532-1537），命中立刻 _terminate 杀进程树 —— 这是
    # **一声不响的命令**唯一能被停下的通道。不传的话，pip 下载这种进度条
    # 一直刷同一行的命令永远不 readline 出新行，下面 for 里的检查点根本
    # 轮不到，只能等模型自报的 timeout（上限 1800 秒），界面上就是
    # 「点了停止没反应」。终端那条路早就这么传了（web_agent.py:8370 的
    # stop_when=_should_stop）。
    for line in agent_tools.run_command(cmd, cwd, roots,
                                        confirmed=confirmed, timeout=timeout,
                                        stop_when=should_cancel):
        out.append(line)
        size += len(line)
        total_lines += 1
        if should_cancel is not None and should_cancel():
            out.append("\n[已被用户中断]\n")
            truncated = True
            break
        if size > MAX_RESULT_CHARS:
            # 关键：要明确告诉模型"被截了、一共多少行"，否则它会以为
            # 命令本来就只输出这些，然后基于不完整的结果下结论。
            truncated = True
            break

    # core 走「被停止」分支时**不发结束标记**（core.py:1552-1557），外层看到的
    # 只是生成器正常结束，跟「命令自己跑完了」长得一模一样。这里补一刀把两者
    # 区分开：否则「跑了一半被杀」会被 edits.record 记成 ok=True，模型也会以为
    # 命令已经完成、接着去做下一步。
    stopped_by_user = False
    if not truncated and should_cancel is not None:
        try:
            stopped_by_user = bool(should_cancel())
        except Exception:
            stopped_by_user = False
    if stopped_by_user:
        out.append(
            "\n[已被用户中断：命令进程树已强制终止，这条命令**没有跑完**。"
            "不要当成执行成功，也不要原样重跑 —— 先确认用户还要不要继续。]\n")

    if truncated:
        out.append(
            f"\n[输出被截断：已捕获约 {total_lines} 行 / {size} 字符，"
            f"超过单次上限 {MAX_RESULT_CHARS} 字符。"
            "后面的内容没看到。建议：用 search_text 过滤关键字、"
            "给命令加 | findstr / head / tail 之类的管道收窄输出，"
            "或分目录分批次跑，不要 dir /s 整棵树。]\n")

    text = "".join(out) or "（没有输出）"
    # 模型很爱用 run_command 手写 grep 全树搜。拦下来是不对的（有时它确实要做
    # 特殊过滤），但每次都指望它自己选对也不现实 —— 在结果里点一句，下一轮就换了。
    if _CMD_SEARCH_RE.search(cmd or ""):
        text += ("\n[提示] 这类全树内容搜索下次直接用 search_text：同样在服务器上"
                 "跑 grep，但会跳过 out/ build/、限制条数，输出也省 token。\n")
    # 改动记录：命令原文进索引即可，不用另存正文。
    # 失败/被中断也要记 —— 「跑了但没成」和「没跑」必须区分开。
    agent_tools.edits.record(
        ctx.get("ai_dir") or "", ctx.get("session_id") or "",
        "run_command", ok=not (truncated or stopped_by_user), cmd=cmd,
        note=("被用户中断" if stopped_by_user
              else ("被中断或超时/截断" if truncated else "")))
    # 返回照样 ok=True：工具调用本身是成功的（命令真跑了、结果如实回来了），
    # 失败语义走 content 和 data.aborted。抛错会打断这一批的 tool 配对回填，
    # 整轮对话就丢了 —— 和 list_dir 取消时的处理保持一致。
    # 远程会话里在本机跑：不说清楚的话，用户看到输出会以为那是服务器上的
    # 结果 —— 同一个 `pwd` / `df -h` 在两台机器上的结论可能完全相反。
    # 本地会话不加这个后缀，那本来就是本机，写了只是噪音。
    where = "（本机，非远程工作区）" if rcfg else ""
    if rcfg:
        text = "在本机 %s 执行（不是远程工作区）：\n%s" % (cwd, text)
    return {
        "ok": True,
        "summary": (f"用户已停止，{total_lines} 行" if stopped_by_user
                    else (f"执行完毕，{total_lines} 行"
                          + ("（已截断）" if truncated else ""))) + where,
        "content": text[:MAX_RESULT_CHARS + 2000],
        "data": {"truncated": truncated, "lines": total_lines,
                 "aborted": stopped_by_user, "local_in_remote": bool(rcfg)},
    }

def _rg_find_files(name: str, root: str, limit: int, should_cancel=None):
    """用 `rg --files --glob` 按文件名找；rg 不可用/出错返回 None。

    返回 ``(命中路径列表, 是否被中断)``。

    为什么不用 os.walk：AOSP 这种树有 150 万个文件，`agent_tools.find_files`
    扫到 `max_scan=200000` 就停了 —— 排在后面的目录**永远找不到**，表现为
    "这个文件不存在"（实测 `apprun.sh` 明明在 device/bhd 下，返回 0 个）。
    rg 走一遍 0.9 秒，而且不设扫描上限。

    大小写不敏感：旧的 find_files 是 `lower()` 比较的（Windows 用户习惯），
    rg 的 glob 默认区分，所以显式加 `--glob-case-insensitive`。

    ``should_cancel``：以前这里用 `subprocess.run(timeout=30)` 阻塞到底，
    在 AOSP / gp 这种树上用户点了停止也要干等几十秒 —— 和 search_text 同款的
    「停止没反应」。现在逐行读、每 64 行看一次停止标记。
    """
    rg = agent_rg.find_rg()
    if not rg or not root:
        return None
    base = root if os.path.isdir(root) else (os.path.dirname(root) or ".")
    # `--hidden`：rg 默认不列隐藏文件，不加它 `.ai` 里的东西永远找不到。
    # 跳过哪些目录只由下面的 `SKIP_DIRS` 决定，不按「点开头」一刀切。
    # 排除目录两段都写，且放在 `--glob name` 之后（后写的覆盖先写的）。
    cmd = [rg, "--files", "--no-ignore", "--hidden", "--glob-case-insensitive",
           "--glob", name, "."]
    for d in sorted(SKIP_DIRS):
        cmd += ["--glob", "!" + d, "--glob", "!" + d + "/**"]
    kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL, "cwd": base,
              "creationflags": _plat.no_window()}
    try:
        proc = subprocess.Popen(cmd, **kwargs)
    except OSError:
        return None
    out = []
    aborted = False
    seen = 0
    try:
        for raw in proc.stdout:
            seen += 1
            if (should_cancel is not None and seen % 64 == 0
                    and should_cancel()):
                aborted = True
                break
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            path = os.path.normpath(os.path.join(base, line))
            parts = os.path.relpath(path, base).replace(os.sep, "/").split("/")
            if any(_dir_skip(x) for x in parts[:-1]):
                continue
            out.append(path)
            if len(out) >= limit:
                break
    finally:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except Exception:               # noqa: BLE001
            try:
                proc.kill()
            except OSError:
                pass
    # rg 出错（比如 cwd 不存在）时退出码不是 0/1 且没有输出 —— 交回上层走
    # os.walk 兜底，别把"引擎跑挂了"报成"没找到这个文件"。
    if not out and not aborted and proc.returncode not in (0, 1):
        return None
    return out, aborted

def _find_files_result(name: str, root: str, hits: list) -> dict:
    """`find_files` 的返回格式（两条引擎共用，别写出两种口吻）。"""
    if not hits:
        return {"ok": True, "summary": "没找到同名文件",
                "content": f"在 {root or '工作区'} 下没有找到名为 {name!r} 的文件。\n"
                           "提示：文件名要精确（含扩展名）；"
                           "找内容请用 search_text，支持 glob 过滤。",
                "data": {"total": 0}}
    lines = [h if isinstance(h, str) else str(h) for h in hits]
    return {
        "ok": True,
        "summary": f"找到 {len(lines)} 个文件",
        "content": f"在 {root or '工作区'} 下按文件名 {name!r} 找到 "
                   f"{len(lines)} 个：\n" + "\n".join(lines),
        "data": {"total": len(lines)},
    }

def _t_find_files(args: dict, ctx: dict) -> dict:
    """按文件名找文件。

    agent_tools.find_files 早就写好了（日志里点栈帧跳转要用），但一直
    没挂成工具 —— 模型只能靠 search_text 搜内容反推文件名，很别扭。
    """
    name = str(args.get("name") or "").strip()
    if not name:
        raise agent_tools.ToolError("name 不能为空")

    # 当前工作区 / 自带 ssh:// / 落在别的工作区 root 下的裸路径：全在 route 里判完。
    # 本机这条路只认本地路径，`ssh://…` 拿去 resolve 会变成 C:\…\ssh:\… 再空扫
    # 一遍本机目录 —— 又慢又必然 0 命中。
    rcfg, rargs, rctx = _route_file_args(args, ctx)
    if rcfg is not None:
        return _rmt_find_files(rargs, rctx)

    roots = ctx.get("roots") or []
    base = args.get("path") or _default_target(ctx)
    # fs_roots 配成 ["*"] 时 _default_target 会返回字面量 "*"，
    # 直接拿去 resolve 会得到 "C:\ai\web\*"，find_files 再当根目录就扫不到子目录。
    # 通配根要落到真实的起点：有工作区用工作区，没有就用项目根。
    if base in ("*", "**", ""):
        base = ctx.get("workspace") or ctx.get("cwd") or ""
    if base in ("*", "**"):
        base = ctx.get("cwd") or ""
    root = agent_tools.resolve(base, roots,
                               ctx.get("workspace") or ctx.get("cwd") or "") if base else ""

    try:
        limit = max(1, min(int(args.get("limit") or 30), 200))
    except (TypeError, ValueError):
        limit = 30

    # 先试 rg：大工程上快一个量级，而且**不会因为扫描上限漏文件**。
    # 通配（*.gradle / Foo*.kt）也交给它，比下面按后缀过滤更准。
    stop_ok = (ctx or {}).get("should_cancel")
    rg_hits = _rg_find_files(name, root, limit, should_cancel=stop_ok)
    if rg_hits is not None:
        hits, aborted = rg_hits
        res = _find_files_result(name, root, hits)
        if aborted:
            res["summary"] = "已中断（不完整）：" + str(res.get("summary") or "")
            res["content"] = (str(res.get("content") or "")
                              + "\n…（用户点了停止：只列出中断前扫到的这些，"
                                "不代表全部）")
            res["data"] = dict(res.get("data") or {}, aborted=True)
        return res

    # 没有 rg：带通配的退化成"按后缀过滤"，其余走 agent_tools.find_files
    if "*" in name or "?" in name:
        return _find_by_suffix(name, root, roots, limit,
                               should_cancel=stop_ok)

    hits = agent_tools.find_files(name, [root] if root else roots,
                                  limit=limit)
    return _find_files_result(name, root, hits)

# 遍历目录时要跳过的噪音：和 core._FIND_SKIP 是同一套，但那边是私有名，
# `from .core import *` 导不出来，所以这里自己写一份。
_WALK_SKIP = {
    ".git", ".svn", ".hg", "node_modules", "__pycache__", ".idea",
    ".gradle", "build", "dist", "out", "venv", ".venv", "env",
    ".tox", ".mypy_cache", ".pytest_cache", ".vs",
}

def _find_by_suffix(pattern: str, root: str, roots: list, limit: int,
                    should_cancel=None) -> dict:
    """把 *.gradle / Foo*.kt 这种通配退化成路径匹配。"""
    import fnmatch

    root = root or (roots[0] if roots else "")
    if not root:
        raise agent_tools.ToolError(
            "没有可搜索的目录：这次没给 root，工作区也没配默认根。"
            "先 list_dir(\"\") 看一眼工作区，或者把 path 写成绝对路径")
    if agent_tools.is_unrestricted(roots) and root == agent_tools.UNRESTRICTED:
        root = os.getcwd()

    hits = []
    scanned = 0
    aborted = False
    for dirpath, dirnames, filenames in os.walk(root):
        # 和 core.find_files 保持同一套噪音目录，但不能直接引用它的
        # `_FIND_SKIP` —— 下划线开头，`from .core import *` 导不出来。
        dirnames[:] = [d for d in dirnames if d not in _WALK_SKIP]
        # 每进一个目录看一次停止标记：这条路只在没有 rg 时走，但大树上
        # 一样要几十秒，不接停止点就是「点了停止还在扫」。
        if should_cancel is not None and should_cancel():
            aborted = True
            break
        for fn in filenames:
            scanned += 1
            if fnmatch.fnmatch(fn.lower(), pattern.lower()):
                hits.append(os.path.join(dirpath, fn))
                if len(hits) >= limit:
                    break
        if len(hits) >= limit:
            break

    if aborted:
        return {"ok": True, "summary": f"已中断（已扫描 {scanned} 个）",
                "content": (f"用户点了停止：在 {root} 下按 {pattern!r} 只扫到 "
                            f"{len(hits)} 个就中断了，**不代表只有这些**。"),
                "data": {"total": len(hits), "aborted": True}}

    if not hits:
        return {"ok": True, "summary": "没找到匹配文件",
                "content": f"在 {root} 下没有匹配 {pattern!r} 的文件"
                           f"（已扫描 {scanned} 个）。",
                "data": {"total": 0}}

    return {
        "ok": True,
        "summary": f"找到 {len(hits)} 个（已扫描 {scanned} 个）",
        "content": f"在 {root} 下匹配 {pattern!r} 的文件 {len(hits)} 个：\n"
                   + "\n".join(hits),
        "data": {"total": len(hits)},
    }

def _text_of_path(path: str, ctx: dict) -> tuple:
    """读一段文本（本地或远程），返回 `(内容, 显示用的文件名)`。

    以前只有 diff_text 是"本地专用"：给 `ssh://…` 路径会拿去 resolve 成本地
    路径再报错。远程和本地在这件事上没有理由不一样，统一从这里取。
    """
    rcfg, rargs, rctx = _route_file_args({"path": path}, ctx)
    if rcfg is not None:
        p = str(rargs.get("path") or "")
        raw = _ssh_ws.read_bytes(rcfg, p, limit=agent_tools.MAX_READ_BYTES)
        return _rmt_decode(raw), os.path.basename(p)
    info = agent_tools.read_file(path, ctx.get("roots") or [],
                                 base=ctx.get("workspace") or ctx.get("cwd") or "")
    return info["text"], os.path.basename(info["path"])

def _t_diff_text(args: dict, ctx: dict) -> dict:
    """比较两段文本。纯只读，不写任何文件。远程路径同样支持。"""
    import difflib

    new = args.get("new")
    if new is None:
        raise agent_tools.ToolError("new 不能为空")

    path = str(args.get("path") or "").strip()
    if path:
        old, label = _text_of_path(path, ctx)
    else:
        old = args.get("old")
        if old is None:
            raise agent_tools.ToolError(
                "要么给 old（原文），要么给 path（磁盘文件路径）")
        old = str(old)
        label = "文本"

    old, new = str(old), str(new)
    if old == new:
        return {"ok": True, "summary": "无差异",
                "content": f"{label}：两段文本完全一致，没有差异。"}

    diff = list(difflib.unified_diff(
        old.splitlines(), new.splitlines(),
        fromfile=f"{label}（原）", tofile=f"{label}（新）", lineterm="", n=3))

    plus = sum(1 for d in diff if d.startswith("+") and not d.startswith("+++"))
    minus = sum(1 for d in diff if d.startswith("-") and not d.startswith("---"))

    body = "\n".join(diff)
    clipped = len(body) > MAX_RESULT_CHARS
    if clipped:
        body = body[:MAX_RESULT_CHARS]

    return {
        "ok": True,
        "summary": f"+{plus} -{minus} 行" + ("（已截断）" if clipped else ""),
        "content": (f"{label} 的差异（+{plus} 新增，-{minus} 删除）：\n"
                    + body
                    + ("\n[差异过长，已截断；可以缩小范围后重新比较]"
                       if clipped else "")),
        "data": {"added": plus, "removed": minus, "truncated": clipped},
    }

#: rg 输出的一行：`路径:行号:内容`（context 行整行用 `-` 分隔）
#: 两个分隔符都单独捕获 —— 只靠最后一个判断不出"这行是命中还是上下文"。
_RG_LINE_RE = re.compile(r"^(.*?)([-:])(\d+)([-:])(.*)$")

#: 搜索超时（秒）。整盘扫到一半卡住比搜不到更糟 —— 模型会一直等。
SEARCH_TIMEOUT = 60

def _open_text(fp):
    """把文件当文本行迭代；打不开返回 None。

    **不做任何二进制判断**：搜哪些文件完全由模型的 `glob` 决定（那是必填项），
    服务端不再自己筛一遍 —— 否则"我要搜 *.so"会被静默挡掉。
    `errors="ignore"` 只保证读到非法字节时不会抛异常。
    """
    try:
        return open(fp, "r", encoding="utf-8", errors="ignore")
    except (OSError, ValueError):
        return None

def _path_ok(path: str, base: str, max_bytes: int = 0) -> bool:
    """这条路径会被搜到吗（黑名单目录 / 隐藏目录）。

    `max_bytes=0` = **不限制大小**，也是现在的默认。以前这里和 `_walk_search`
    各有一条 2MB 上限，结果一份 35MB 的构建日志被静默跳过、报"未找到"
    （用户自己在编辑器里明明能搜到）。现在不再按大小跳过：读文件的地方
    改成逐行流式扫描，几 GB 的日志也只是慢一点，不会把内存顶爆。
    """
    parts = os.path.relpath(path, base).replace(os.sep, "/").split("/")
    if any(_dir_skip(p) for p in parts[:-1]):
        return False
    if max_bytes <= 0:
        return True
    try:
        return os.path.getsize(path) <= max_bytes
    except OSError:
        return False

def _rg_search(pattern, root, limit, includes, excludes, use_regex, ctx_lines,
               ignore_case, whole_word=False, files_only=False,
               should_cancel=None):
    """用 ripgrep 搜。返回 ``(命中行, 命中数, 是否截断, 是否超时, 是否被中断)``；
    rg 不可用/出错返回 None。

    ``should_cancel`` = 上层那个「用户点了停止」探针（同 `run_command`）。
    没有它的时候，rg 在大仓上可能几十秒一行都不输出，读循环是阻塞的 ——
    用户点了停止也只能等超时看门狗到点，界面上看着就是「停止没反应」。

    includes / excludes 都是通配符列表，分别变成 `--glob 模式` 和
    `--glob !模式`。另外把 SKIP_DIRS 也显式传给 rg —— 它只认 .gitignore，
    而 AOSP 的 out/ 常常没被忽略，不显式排除就会跑进几十万个构建产物里。

    两个和"模型体验"直接相关的取舍：

    1. **边读边停**：以前用 `subprocess.run` 等它扫完整个树，哪怕前 50 条
       命中的就在第一个目录里。现在用 Popen 逐行读，够 limit 立刻掐掉进程
       —— 大工程上差的是几十秒，而且这类调用一多就直接顶到 60s 超时。
    2. **上下文行保留 `-` 分隔**：以前上下文行也被写成 `路径:行号: 内容`，
       模型分不清哪行是命中、哪行只是附近代码，会把旁边一行当成结果引用。
    """
    # 优先用仓库自带的 ripgrep（Windows 是 ripgrep/rg.exe），其次 PATH。
    # 见 agent_rg：以前只认 PATH，用户把二进制放进仓库也不生效。
    rg = agent_rg.find_rg()
    if not rg:
        return None

    # --no-ignore：Python 兜底不认 .gitignore（只按 SKIP_DIRS 剪目录），
    # rg 默认认 —— 不关掉的话"被 git 忽略但文件还在"的目录两边结果会不一样。
    # --glob-case-insensitive：兜底那条路（_match_any）是两边转小写比的，而 rg 的
    # glob 默认区分大小写 —— 不加上它，`glob=Foo/*.c` 有 rg 时 0 命中、没 rg 时能
    # 命中，又是一个"环境差异"型的假阴性。
    # --with-filename：搜**单个文件**时 rg 默认只输出 `行号:内容`（不带文件名），
    # 下面按 `文件:行号:内容` 解析就一条都对不上 —— 表现同样是"0 命中"。
    # 远程那侧一直带着这个参数，本地漏了，两边结果因此不一致。
    cmd = [rg, "--no-messages", "--color", "never", "--no-ignore",
           "--with-filename", "--glob-case-insensitive", "--hidden"]
    if files_only:
        # 只要"谁包含"，不要命中行 —— 结果尺寸小一个数量级
        cmd.append("--files-with-matches")
    else:
        cmd += ["--line-number", "--no-heading", "--max-columns", "300",
                "--max-columns-preview", "--max-count", "100"]
    for g in includes or []:
        cmd += ["--glob", g]
    for g in excludes or []:
        cmd += ["--glob", "!" + g.lstrip("!")]
    for d in sorted(SKIP_DIRS):
        # `--hidden` 之后 rg 会进 .git 这类隐藏目录：光有 `!d` 只挡住目录
        # 本身，挡不住里面的文件，所以再来一条 `!d/**`。
        cmd += ["--glob", "!" + d, "--glob", "!" + d + "/**"]
    if ignore_case:
        cmd.append("-i")
    if whole_word:
        cmd.append("-w")
    if not use_regex:
        cmd.append("-F")          # 纯文本：别把 . ( ) 当成元字符
    if ctx_lines and not files_only:
        cmd += ["-C", str(min(30, ctx_lines))]
    # rg 的 --glob 是**相对进程 cwd** 匹配的：直接传绝对 root 时，`device/**`
    # 这类带目录的 glob 一条都匹配不上（实测 include=device 返回 0 命中）。
    # 所以以 root 为 cwd、搜索目标传 "."，再把输出路径拼回绝对路径。
    base = root if os.path.isdir(root) else (os.path.dirname(root) or ".")
    target = "." if os.path.isdir(root) else os.path.basename(root)
    cmd += ["-e", pattern, target]

    kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL, "cwd": base}
    # 后端多半是无控制台的，弹一个黑框出来会吓人一跳
    kwargs["creationflags"] = _plat.no_window()

    try:
        proc = subprocess.Popen(cmd, **kwargs)
    except OSError:
        return None

    # 超时看门狗：rg 正在扫但一行都没输出时，读循环是阻塞的，判不出超时。
    # 到点直接 kill，已读到的行照样返回（比"全丢、退回 Python 再扫一遍"好）。
    timed_out = {"hit": False}

    def _kill():
        timed_out["hit"] = True
        proc.kill()

    killer = threading.Timer(SEARCH_TIMEOUT, _kill)
    killer.daemon = True
    killer.start()

    hits = []
    matched = 0
    truncated = False
    aborted = False
    seen = 0
    try:
        for raw in proc.stdout:
            # 每 64 行看一次停止标记：rg 在大仓上可能几十秒不出行，那段
            # 时间读循环是阻塞的，不在这里插检查就等于「停止不起作用」。
            seen += 1
            if (should_cancel is not None and seen % 64 == 0
                    and should_cancel()):
                aborted = True
                break
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if files_only:
                if not line.strip():
                    continue
                path = os.path.normpath(os.path.join(base, line.strip()))
                if not _path_ok(path, base):
                    continue
                matched += 1
                hits.append(path)
                if matched >= limit:
                    truncated = True
                    break
                continue
            m = _RG_LINE_RE.match(line)
            if not m:
                continue
            body = m.group(5).strip()[:200]
            # cwd=base，所以 rg 给的是相对路径（`./device/x.kt`），拼回绝对路径 ——
            # 模型拿到相对路径再传给 read_file 时基准不一样，会读错文件。
            path = os.path.normpath(os.path.join(base, m.group(1)))
            # rg 的 `--glob !bin` 剪不掉 `system/bin/xxx`，二进制/超大文件它也会
            # 自己跳过 —— 这里按 Python 兜底同一套规则复核，保证两边结果一致。
            if not _path_ok(path, base):
                continue
            if m.group(2) == "-":         # 上下文行（rg 用 `-` 分隔）
                hits.append(f"{path}-{m.group(3)}- {body}")
                continue
            matched += 1
            hits.append(f"{path}:{m.group(3)}: {body}")
            if matched >= limit:
                truncated = True
                break
            # 注意：matched 只数 `:` 行，`-` 行是上下文，不进命中数
    finally:
        killer.cancel()
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass

    # 超时且一条都没搜到：不能回"未找到"（那是假阴性，而且退回 Python 再扫
    # 一遍只会更慢）。直接报超时，让模型自己收窄范围 —— 这也是它唯一能做的。
    # **被中断不报错**：用户按停止就是要它停，回一句"超时/失败"反而误导。
    if timed_out["hit"] and not hits and not aborted:
        raise agent_tools.ToolError(
            f"搜索超时（{SEARCH_TIMEOUT} 秒，范围 {root}）。"
            "请用 path 收窄到子目录，或加 glob / exclude 缩小范围后重试。")

    # 超时 / 到上限 / 被中断必须分开报：超时的时候让模型调大 max_results 是
    # 反效果（扫得更久），被中断则连"没搜到"都不能说 —— 只是**没搜完**。
    return (hits, matched, truncated or timed_out["hit"] or aborted,
            timed_out["hit"], aborted)

def _walk_search(pattern, root, limit, includes, excludes, use_regex, ctx_lines,
                 ignore_case, whole_word=False, files_only=False,
                 should_cancel=None):
    """rg 不在时的兜底：纯 Python 扫一遍。

    ``should_cancel`` 同 `_rg_search`：这个兜底是**逐行读文件**的，一个大仓库
    扫到 SEARCH_TIMEOUT 才收工；不接停止标记的话，rg 那条路停了它还在跑。

    返回 ``(所有输出行, 命中数, 扫描文件数, 是否截断, 是否超时, 是否被中断)``。
    输出行里带上下文（`-` 分隔），命中数只算 `:` 行 —— 两者不能混用，
    否则开 context=3 时"命中 1 处"会变成"命中 7 处"。

    includes / excludes 的匹配口径和 rg 对齐：文件名（basename）或相对路径
    命中任意一个模式即算。目录名命中 exclude 时整棵剪掉（不然 `out` 这种
    目录还是要靠 os.walk 走一遍，白花时间）。

    另外跳过 `.` 开头的目录：rg 默认就不搜隐藏目录，兜底路径要是不跳，
    在 AOSP 里会一头扎进 `.repo`（几十万个 git 对象）—— 同一句搜索，
    有 rg 时 2 秒、没 rg 时 2 分钟，这种"环境差异"最难查。
    """
    flags = re.I if ignore_case else 0
    matcher = None
    if use_regex or whole_word:
        body = pattern if use_regex else re.escape(pattern)
        if whole_word:
            body = r"(?<![\w$])(?:" + body + r")(?![\w$])"
        try:
            matcher = re.compile(body, flags)
        except re.error as e:
            raise agent_tools.ToolError(
                f"正则写法有误：{e}（regex=true 时 ( ) [ ] . | * 都按正则解释；"
                f"搜普通关键字就把 regex 设成 false）")
    needle = pattern.lower() if ignore_case else pattern

    def _hit(line: str) -> bool:
        """这一行算不算命中（正则 / 字面量两条路，流式扫描里反复用）。"""
        return bool(matcher.search(line)) if matcher else (
            needle in (line.lower() if ignore_case else line))

    hits = []
    scanned = 0
    matched = 0
    truncated = False
    timed_out = False
    aborted = False
    seen_files = 0
    deadline = time.time() + SEARCH_TIMEOUT
    # include 能给出目录前缀时（`device/**`），只走那几个目录 —— 否则
    # `glob=device` 在大工程上照样把整棵树 os.walk 一遍。
    # path 可能直接是**一个文件**（「在这个文件里查几个关键词」）。
    # os.walk 对文件路径返回空 —— 报"未找到"，而 rg 那条路是支持的，
    # 于是就变成"装了 rg 能搜、没装 rg 搜不到"这种最难查的环境差异。
    # 这里造一个只含该文件的遍历项，相对路径基准换成父目录（glob 按文件名匹配）。
    single = os.path.isfile(root)
    if single:
        walk_base = os.path.dirname(root)
        walk_entries = [(walk_base, [], [os.path.basename(root)])]
    else:
        walk_base = root
        walk_entries = os.walk(root)
    inc_prefixes = _include_dir_prefixes(includes, walk_base)
    for dirpath, dirnames, filenames in walk_entries:
        # 兜底路径以前没有超时：rg 超时后回落到这里，再全量扫一遍，
        # 就成了"点了停止也停不下来"。给同一个 60 秒预算，到点收工。
        if time.time() > deadline:
            truncated = True
            timed_out = True
            break
        # 每进一个目录看一次停止标记：纯 Python 遍历在 AOSP 这种树上
        # 一层就要几百毫秒，只在文件循环里看会让停止迟一大拍。
        if should_cancel is not None and should_cancel():
            aborted = True
            break
        kept = []
        for d in dirnames:
            if _dir_skip(d) or _match_any(d, excludes):
                continue
            try:
                rel_dir = os.path.relpath(os.path.join(dirpath, d), walk_base).replace(os.sep, "/")
            except ValueError:
                continue          # 保留设备名（nul/con）这类怪路径，同上
            if not _dir_in_scope(rel_dir, inc_prefixes):
                continue
            kept.append(d)
        dirnames[:] = kept
        for fn in filenames:
            fp = os.path.join(dirpath, fn)
            try:
                rel = os.path.relpath(fp, walk_base).replace(os.sep, "/")
            except ValueError:
                # `nul` / `con` 这类 Windows 保留设备名：relpath 会把它当成
                # `\\.\nul` 这个"另一个盘"而抛 ValueError。一个这样的文件能把
                # 整次搜索炸掉，跳过最干净（它们本来也不是要搜的东西）。
                continue
            if includes and not (_match_any(fn, includes)
                                 or _match_any(rel, includes)):
                continue
            if _match_any(fn, excludes) or _match_any(rel, excludes):
                continue
            # 大小一律不看：几 GB 的日志也照搜（context=0 时逐行流式，内存恒定）
            # 每 200 个文件插一次停止检查：单个大文件内部是逐行读的，
            # 一次几十 MB 也能拖上几秒，光靠目录级检查会漏掉。
            seen_files += 1
            if (should_cancel is not None and seen_files % 200 == 0
                    and should_cancel()):
                aborted = True
                break
            fh = _open_text(fp)
            if fh is None:
                continue
            scanned += 1
            with fh:
                if files_only:
                    # 只关心"这个文件有没有"，找到第一条就停
                    for line in fh:
                        if _hit(line):
                            hits.append(fp)
                            matched += 1
                            break
                    if matched >= limit:
                        truncated = True
                        break
                    continue
                if ctx_lines <= 0:
                    for i, raw in enumerate(fh, 1):
                        line = raw.rstrip("\n").rstrip("\r")
                        if _hit(line):
                            hits.append(f"{fp}:{i}: {line.strip()[:200]}")
                            matched += 1
                            if matched >= limit:
                                truncated = True
                                break
                    if truncated:
                        break
                    continue
                lines = fh.read().splitlines()
            # 先找齐这个文件的命中行，再统一铺上下文：
            # 相邻命中的上下文会重叠，同一行只能输出一次；而且"既是命中、
            # 又落在上一条命中的上下文里"的行必须标成命中（`:`）而不是 `-`。
            # 边扫边输出做不到这一点（先当上下文输出去了就改不回来）。
            hit_idx = []
            left = limit - matched
            for i, line in enumerate(lines):
                if (matcher.search(line) if matcher
                        else needle in (line.lower() if ignore_case else line)):
                    hit_idx.append(i)
                    if len(hit_idx) >= left:
                        break
            if not hit_idx:
                continue
            hit_set = set(hit_idx)
            emit = []
            emitted = set()
            for i in hit_idx:
                lo = max(0, i - ctx_lines) if ctx_lines else i
                hi = min(len(lines), i + ctx_lines + 1) if ctx_lines else i + 1
                for j in range(lo, hi):
                    if j in emitted:
                        continue
                    emitted.add(j)
                    emit.append(j)
            for j in sorted(emit):
                sep = ":" if j in hit_set else "-"
                hits.append(f"{fp}{sep}{j + 1}{sep} {lines[j].strip()[:200]}")
            # 命中数按**匹配行**算，不按回灌的行数算 —— 上下文一开 30 行，
            # 一条命中就会带出 61 行，拿 len(hits) 报"命中 61 处"是错的。
            matched += len(hit_idx)
            # 输出行数上限 = 命中上限 × (上下文 + 1)，但至少要 500 行 ——
            # 原来直接取 limit*(ctx+1)：context=10、max_results=20 时只有
            # 220 行预算，18 处命中（每处带 21 行）刚好撑满，于是"命中 18 处"
            # 后面跟着一个"已截断"，看着像 18 就是总数。放宽容量的下限，
            # 让"命中数"先撞线，而不是被上下文行数提前掐掉。
            if matched >= limit or len(hits) >= max(limit * (ctx_lines + 1), 500):
                truncated = True
                break
        if truncated or aborted:
            break
    if timed_out and not hits and not aborted:
        raise agent_tools.ToolError(
            f"搜索超时（{SEARCH_TIMEOUT} 秒，范围 {root}）。"
            "请用 path 收窄到子目录，或加 glob / exclude 缩小范围后重试。")
    return hits, matched, scanned, truncated, timed_out, aborted

def _ssh_search_remote(root, pattern, limit, includes, excludes, use_regex,
                       ctx_lines, ignore_case, whole_word, files_only,
                       should_cancel=None):
    """远程工作区改走 SSH；本地路径 / 没配 SSH / 连不上都返回 None（回退本机）。

    返回 ``(命中行, 命中数, 是否截断, 是否被中断)``。
    ``should_cancel`` 一路传到 `ssh_search.grep_lines` —— 那里面以前是
    `out.read()` 阻塞到命令结束，远程大仓要几分钟，停止标记完全没作用。
    """
    if _ssh is None:
        return None
    try:
        info = _ssh.resolve(root)
        if not info or not info.get("unc") or not info.get("configured"):
            return None
        return _ssh.grep_lines(
            info["cfg"], root, pattern,
            include=",".join(includes or []),
            exclude=",".join(excludes or []),
            regex=use_regex, ignore_case=ignore_case,
            whole_word=whole_word, limit=limit,
            context=ctx_lines, files_only=files_only,
            should_cancel=should_cancel)
    except Exception:             # noqa: BLE001  连不上就静默回退本地扫描
        return None

#: 远程 find 要剪掉的目录：本地 SKIP_DIRS 那套，再补 AOSP / Gradle 经常出现的
#: 大目录。不剪的话 find 全树要跑几分钟，用户看到的就是"远程也慢"。
_RMT_FIND_SKIP = sorted(SKIP_DIRS | {".gradle", ".repo", ".ccache", ".tox"})

#: 远程内容搜索要排除的目录：版本库元数据 / 编译产物 / 缓存。
#:
#: 故意**不含 build、dist、target、obj**：AOSP 的 build/ 是构建系统源码
#: （build/make/**），Gradle 项目的 build/ 才是产物 —— 名字撞车，宁可多扫
#: 一点也不能把源码漏掉。真正几十 GB 的是 out / .repo，剪掉它们就够了。
#:
#: **不含 `.ai`**：本地那份 `SKIP_DIRS` 同样不含它，远程要和本地一致 ——
#: 否则同一个工作区走 SSH 就搜不到记忆 / 设计文档 / 日志。
_RMT_SEARCH_SKIP = sorted({".git", ".svn", ".hg", ".repo", ".gradle", ".ccache",
                           "out", "out_sys", "node_modules", "__pycache__",
                           ".venv", "venv", ".tox", ".idea"})

def skip_dirs_note() -> str:
    """「搜索会跳过哪些目录」这张表（Markdown），写进工作区记忆用。

    为什么要写进记忆：模型看不到这些常量，搜不到就直接回答"项目里没有"，
    用户还得回来解释一遍。放进记忆后每轮对话都带着，它自己会先怀疑是不是
    被剪掉了。

    表由代码生成（重建记忆时刷新），**不要手改** —— 下次重建会整节替换。
    """
    def row(label, dirs):
        return "| %s | %s |" % (label, "、".join(sorted(dirs)))

    local_find = getattr(agent_tools, "FIND_SKIP_DIRS", set())
    return "\n".join([
        "## 搜索会跳过的目录（自动生成）",
        "",
        "下面这些目录在搜索 / 查找时被剪掉，**不代表里面没有东西**。",
        "搜不到时先用 `path` 指到具体子目录再试一次。",
        "",
        "| 场景 | 跳过的目录 |",
        "| --- | --- |",
        row("远程内容搜索 search_text", _RMT_SEARCH_SKIP),
        row("远程按文件名找 find_files", _RMT_FIND_SKIP),
        row("本地内容搜索 search_text", SKIP_DIRS),
        row("本地按文件名找 find_files", local_find),
        "",
        "来源：`agent_actions.py` 的 `_RMT_SEARCH_SKIP` / `_RMT_FIND_SKIP` / "
        "`SKIP_DIRS`、`agent_tools/core.py` 的 `FIND_SKIP_DIRS`。",
        "都是写死的常量，不是配置项；重建工作区记忆时本表自动刷新。",
        "",
    ])

def remote_rg_script(rg_own="", cfg=None) -> str:
    """拼「在远端找 rg」那段 shell；跑完可执行路径留在 `$RG` 里（空 = 没找到）。

    顺序：已知路径（`rg_own`）→ 全局默认（agent_config.json 的 `remote_rg`，
    可用 `;` 写多个）→ 几个常见目录 → PATH。编译机上 rg 常常是手动解压的一份、
    不在 PATH 里，只认 `command -v` 的话就只能退回慢一个量级的 grep / find。

    `$HOME/.web_ai/bin/rg` 排在最前：那是**本应用自己部署**的那份
    （见 `md/远程工作区自动部署ripgrep.md`），比用户手工放的更该优先认。

    独立成公开函数的原因：登记远程工作区时（web_agent 的那次 `cd … && pwd -P`）
    要顺手探测一次，省一个往返。候选顺序只留这一份 —— 两边各写一遍必然漂移。

    **返回的片段以 `; ` 结尾**，调用方可以直接再接一条命令。
    """
    cands = []
    own = str(rg_own or "").strip()
    if own:
        cands.append(_rmt_sh(own))
    for p in re.split(r"[;\n]", str((cfg or {}).get("remote_rg") or "")):
        p = p.strip()
        if p:
            cands.append(_rmt_sh(p))          # 单引号：路径里的空格 / $ 原样传
    for p in ("$HOME/.web_ai/bin/rg", "$HOME/bin/rg", "$HOME/.local/bin/rg",
              "/usr/local/bin/rg", "/usr/bin/rg", "$HOME/.cargo/bin/rg"):
        cands.append('"%s"' % p)               # 双引号：要的就是远端展开 $HOME
    return ('RG=""; for c in %s; do [ -x "$c" ] && { RG="$c"; break; }; done; '
            '[ -n "$RG" ] || RG=$(command -v rg 2>/dev/null); '
            % " ".join(cands))

def _remote_rg_probe(ctx) -> str:
    """`remote_rg_script` 的 ctx 版：从当前工具上下文里取路径和配置。"""
    return remote_rg_script(str((_rmt(ctx) or {}).get("rg") or ""), ctx.get("cfg"))

def _rmt_find_files(args, ctx) -> dict:
    """远程工作区里按文件名找：`rg` / `find` 跑在服务器上，只把路径传回来。

    以前这条路是缺的：`find_files` 把 `ssh://…` 当成本机路径去 resolve，
    最后空扫一遍本机目录 —— 又慢、又必然找不到（用户看到的就是"远程模式
    怎么还这么慢"）。这里和 search_text 一样分一条远程分支出来。
    """
    cfg = _rmt(ctx)
    name = str(args.get("name") or "").strip()
    if not name:
        raise agent_tools.ToolError("name 不能为空")
    roots = _rmt_paths(cfg, args.get("path") or "")
    if len(roots) > 1:
        # 多根（`md,src`）：同 `_rmt_search`，逐根递归 + 合并，每根一次往返。
        return _rmt_merge([_rmt_find_files(dict(args, path=r), ctx) for r in roots],
                          roots, "按文件名 %r 找" % name, args,
                          limit_key="limit", default=30)
    root = roots[0]
    try:
        limit = max(1, min(int(args.get("limit") or 30), 200))
    except (TypeError, ValueError):
        limit = 30

    win = _rmt_win(cfg)
    cap = None
    if win:
        # ---- Windows 远端：cmd 语法 ----
        # 下面那套 POSIX 脚本（`[ -x "$c" ]`、`command -v`、`head -n`、
        # `2>/dev/null`）在 cmd.exe 里一条都跑不了，所以整段另写一份。
        # rg 只认登记好的绝对路径：cmd 下 `command -v` 不存在，找不找得到全看
        # 用户的 PATH，还不如让他在登记时写死。
        rg_exe = str((cfg or {}).get("rg") or "").strip()
        if not rg_exe:
            return {"ok": False, "summary": "远程没登记 rg",
                    "content": "这台 Windows 远端没登记 rg.exe 的路径"
                               "（`ssh_targets.json` 的 rg 字段），而 cmd 下也没有 "
                               "`find` 可退。先补上 rg 再找文件。"}
        w_excl = " ".join("--glob %s" % _win_q("!**/%s/**" % d)
                          for d in _RMT_FIND_SKIP)
        # `|| exit /b 9`：root 不在时把退出码带回来，而不是混进「没找到同名文件」
        script = ("cd /d %s 2>nul || exit /b 9 & "
                  "%s --files --no-ignore --hidden --glob-case-insensitive "
                  "%s --glob %s . 2>nul"
                  % (_win_q(_ssh_ws.win_cmd_path(root)), _win_q(rg_exe),
                     w_excl, _win_q(name)))
        cap = _WIN_OUT_CAP
    else:
        prune = " ".join("-name %s -prune -o" % _rmt_sh(d) for d in _RMT_FIND_SKIP)
        rg_excl = " ".join('--glob "!**/%s/**"' % d for d in _RMT_FIND_SKIP)
        probe = _remote_rg_probe(ctx)
        # 有 rg 就用（AOSP 全树 1 秒级；排除大目录是为了别把 build/out 也爬一遍），
        # 没有才退回 find。探测和搜索写在同一条命令里，不多跑一次往返。
        # -iname：本地 find_files 是 lower() 比较（Windows 习惯），远程保持一致；
        # `*.gradle` 这类通配两边都认。
        script = (
            "cd %s 2>/dev/null || exit 9; "
            "%s"
            'if [ -n "$RG" ]; then '
            '"$RG" --files --no-ignore --hidden --glob-case-insensitive %s '
            "--glob %s . 2>/dev/null; "
            "else "
            "find . %s -type f -iname %s -print 2>/dev/null; "
            "fi | head -n %d"
        ) % (_rmt_sh(root), probe, rg_excl, _rmt_sh(name),
             prune, _rmt_sh(name), limit)
    try:
        # run_stream：边读边看停止标记，远端全树扫描时用户点「停止」能立刻收手
        _rc, out, err = _ssh_ws.run_stream(
            cfg, script, timeout=180,
            should_cancel=(ctx or {}).get("should_cancel"), max_bytes=cap)
    except Exception as e:            # noqa: BLE001
        return {"ok": False, "summary": "远程查找失败",
                "content": "%s: %s" % (type(e).__name__, e)}
    if _rc == -2:
        return {"ok": True, "summary": "已取消",
                "content": "用户点了停止，远程查找已中断。",
                "data": {"total": 0, "remote": True, "cancelled": True}}
    if _rc == 9:
        # 报错要能自纠：把拼成的绝对路径、工作区根、根下一层目录一起给出来。
        return {"ok": False, "summary": "远程路径不存在",
                "content": _rmt_miss_hint(cfg, root),
                "data": {"total": 0, "remote": True, "rc": _rc}}

    hits = []
    base = root.rstrip("/")
    for raw in (out or "").splitlines():
        rel = raw.strip()
        if win:
            # cmd 里的 rg 输出 `.\\Tools\\Tools.gradle`：先统一成正斜杠，
            # 下面拼回 root 才和 SFTP 那侧的 `/D:/workspace/jv/...` 对得上
            rel = rel.replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        if not rel or rel == ".":
            continue
        # rg 带 --no-ignore 会把 .git / build 里的也吐出来，这里再滤一道。
        # 只认 `_WALK_SKIP`：点目录不因为"以点开头"被剪掉（`.ai` 就在里面）。
        parts = rel.split("/")
        if any(p in _WALK_SKIP for p in parts[:-1]):
            continue
        hits.append(base + "/" + rel)
        if len(hits) >= limit:
            break
    if not hits:
        return {"ok": True, "summary": "没找到同名文件",
                "content": f"在 {root} 下没有找到名为 {name!r} 的文件（远程）。\n"
                           + (("stderr: " + (err or "")[:300] + "\n")
                              if (err or "").strip() else "")
                           + "提示：文件名要精确（含扩展名）；"
                             "找内容请用 search_text，支持 glob 过滤。",
                "data": {"total": 0, "remote": True, "lines": []}}
    return {"ok": True,
            "summary": f"找到 {len(hits)} 个文件（远程）",
            "content": (f"在 {root} 下按文件名 {name!r} 找到 {len(hits)} 个：\n"
                        + "\n".join(hits))[:MAX_RESULT_CHARS],
            # lines 给多根合并用（`_rmt_merge` 只认这个字段），和 search 对齐。
            "data": {"total": len(hits), "remote": True, "lines": list(hits)}}

def _rmt_search(args, ctx) -> dict:
    """远程工作区里的内容搜索：优先 rg、否则 grep，都跑在服务器上。

    以前只有 grep，而且**什么都没排除** —— 在 AOSP 根目录搜一个字符串，等于
    把 `out`、`.repo` 这些几十 GB 的目录也一起扫，用户看到的就是"一分钟了还
    没完"。现在：有 rg 就用 rg（快一个量级，还会自动跳过二进制和隐藏目录），
    没有也至少把编译产物剪掉。
    """
    cfg = _rmt(ctx)
    pattern = str(args.get("pattern") or "")
    if not pattern:
        raise agent_tools.ToolError("pattern 不能为空")
    roots = _rmt_paths(cfg, args.get("path") or "")
    if len(roots) > 1:
        # 多根：逐根递归自己（path 传绝对路径时 `_rmt_paths` 幂等，不会再进这条
        # 分支），再合并命中。rg 的 --glob 是相对**进程 cwd** 匹配的，多根没法
        # 共用一次 cwd —— 本机那侧也是拆根跑（见 `_t_search_text_core`）。
        return _rmt_merge([_rmt_search(dict(args, path=r), ctx) for r in roots],
                          roots, "搜索 %r" % pattern, args)
    root = roots[0]
    try:
        limit = max(1, min(int(args.get("max_results") or 50), 200))
    except (TypeError, ValueError):
        limit = 50
    case_sensitive = bool(args.get("case_sensitive"))
    regex = bool(args.get("regex"))
    files_only = bool(args.get("files_only"))

    inc = [g.strip() for g in str(args.get("glob") or "").replace(";", ",").split(",")
           if g.strip()]
    exc = [g.strip() for g in str(args.get("exclude") or "").replace(";", ",").split(",")
           if g.strip()]

    # ---- rg ----
    # 不再设 --max-filesize：本地那侧已经取消所有大小上限，远程保持一致。
    # 大文件靠 rg 自己的二进制探测（NUL）跳过，而不是"按大小猜"。
    # `--hidden`：rg 默认不搜隐藏文件/目录，不加它 `.ai` 根本进不去（即使
    # `_RMT_SEARCH_SKIP` 里已经放行）。加了之后 `.git` 等也会被遍历，靠下面
    # 的 `!**/d/**` 排除 glob 挡住（那个形状连目录内部一起挡，够用）。
    rg_args = ["--no-heading", "--color", "never", "--no-ignore", "--hidden",
               "--with-filename",
               "--files-with-matches" if files_only else "--line-number"]
    if not case_sensitive:
        rg_args.append("--ignore-case")
    if not regex:
        rg_args.append("--fixed-strings")
    for g in inc:
        rg_args.extend(["--glob", g])
    for g in exc:
        rg_args.extend(["--glob", "!" + g])
    for d in _RMT_SEARCH_SKIP:
        rg_args.extend(["--glob", "!**/%s/**" % d])

    win = _rmt_win(cfg)
    cap = None
    if win:
        # ---- Windows 远端：cmd 语法 ----
        # 下面那套（`[ -d ]`、`basename`/`dirname`、`head -n`、`$TGT`）cmd 里没有
        # 等价物，整段另写。目标类型靠 `if exist "<path>\\."` 判目录 —— cmd 里
        # `if exist "X\"` 结尾反斜杠会被当成引号转义，必须补一个 `.` 才判得准。
        rg_exe = str((cfg or {}).get("rg") or "").strip()
        if not rg_exe:
            return {"ok": False, "summary": "远程没登记 rg",
                    "content": "这台 Windows 远端没登记 rg.exe 的路径"
                               "（`ssh_targets.json` 的 rg 字段），而 cmd 下也没有 "
                               "`grep` 可退。先补上 rg 再搜。"}
        w_args = " ".join(_win_q(a) for a in rg_args)
        w_path = _ssh_ws.win_cmd_path(root)
        # 目录 / 文件先由 SFTP 判一次（`ssh_workspace.kind`），命令里就不必有分支：
        # cmd 的 `if exist "X\*" ... else ...` 一旦前面再挂一条带 `&` 的命令就
        # 整段不执行（实测 rc=0、无输出），这种坑不值得在远端绕。
        w_kind = _ssh_ws.kind(cfg, _ssh_ws.win_sftp_path(root))
        if not w_kind:
            return {"ok": False, "summary": "远程路径不存在",
                    "content": _rmt_miss_hint(cfg, root),
                    "data": {"total": 0, "remote": True}}
        if w_kind == "dir":
            cmd = "cd /d %s & %s %s -e %s . 2>nul" % (
                _win_q(w_path), _win_q(rg_exe), w_args, _win_q(pattern))
        else:
            cmd = "%s %s -e %s %s 2>nul" % (
                _win_q(rg_exe), w_args, _win_q(pattern), _win_q(w_path))
        cap = _WIN_OUT_CAP
    else:
        rg_cmd = '"$RG" %s -e %s "$TGT" 2>/dev/null' % (
            " ".join(_rmt_sh(a) for a in rg_args), _rmt_sh(pattern))

    # ---- grep 兜底（远端没 rg 时） ----
        # -H：搜**单个文件**时 grep 默认不输出文件名（只给 `行号:内容`），下面按
        # `文件:行号:内容` 解析就会全部丢掉 —— 表现为"0 命中"。加上 -H 后行为一致。
        gf = ["-r", "-H", "-I", "-l" if files_only else "-n"]
        if not case_sensitive:
            gf.append("-i")
        # 正则必须显式 -E：grep 默认是 BRE，`a|b` 在 BRE 里是**字面竖线**，
        # 于是 regex=true 也搜不到 —— 实测这条让远程 `a|b|c` 全变成 0 命中。
        gf.append("-E" if regex else "-F")
        for d in _RMT_SEARCH_SKIP:
            gf.append("--exclude-dir=" + d)
        for g in inc:
            gf.append("--include=" + g)
        for g in exc:
            gf.append("--exclude=" + g)
        gf.extend(["-e", _rmt_sh(pattern), '"$TGT"'])
        grep_cmd = "grep %s" % " ".join(gf)

        # path 可能是**目录**，也可能是**单个文件**（模型很爱直接给某个 .cpp）。
        # 以前一律 `cd <目标>`：给文件时 cd 失败、整条命令以 exit 9 结束，而下面
        # 把"没有输出"当成"未找到" —— 于是同一个路径 grep 明明有 41 处命中，
        # search_text 却回 0 命中，模型只好判定"工具坏了改用 grep"（2026-10
        # carplay-r16 那轮）。现在远端先判类型：目录 cd 进去搜 `.`，文件 cd 到
        # 它的父目录、按文件名搜。
        locate = ('T=%s; '
                  'if [ -d "$T" ]; then TGT=.; cd "$T" || exit 9; '
                  'elif [ -e "$T" ]; then TGT="$T"; '
                  'cd "$(dirname "$T")" || exit 9; '
                  'else echo "路径不存在: $T" >&2; exit 3; fi; '
                  % _rmt_sh(root))
        cmd = (locate + "%s"
               'if [ -n "$RG" ]; then %s; else %s; fi | head -n %d'
               % (_remote_rg_probe(ctx), rg_cmd, grep_cmd, limit))
    try:
        # run_stream：边读边看停止标记 —— 用户点「停止」时立刻关通道，
        # 远程搜索收到 SIGPIPE 自己就退了，不用等它在服务器上扫完
        _rc, out, err = _ssh_ws.run_stream(
            cfg, cmd, timeout=600,
            should_cancel=(ctx or {}).get("should_cancel"), max_bytes=cap)
    except Exception as e:            # noqa: BLE001
        return {"ok": False, "summary": "远程搜索失败",
                "content": "%s: %s" % (type(e).__name__, e)}
    if _rc == -2:
        return {"ok": True, "summary": "已取消",
                "content": "用户点了停止，远程搜索已中断。",
                "data": {"total": 0, "remote": True, "cancelled": True}}
    # 退出码必须说出来。以前只解析 stdout，`cd` 失败（exit 9）也当成"未找到"，
    # 模型看到的就是"0 命中"，只能怀疑自己或怀疑工具 —— 实际是路径都不对。
    if _rc == 3:
        return {"ok": False, "summary": "远程路径不存在",
                "content": _rmt_miss_hint(cfg, root),
                "data": {"total": 0, "remote": True, "rc": _rc}}
    if _rc not in (0, 1):
        return {"ok": False, "summary": "远程搜索失败（exit %s）" % _rc,
                "content": "搜索在服务器上失败（exit %s）%s"
                           % (_rc, (("：" + err.strip()[:300])
                                    if (err or "").strip() else "，没有输出")),
                "data": {"total": 0, "remote": True, "rc": _rc}}
    hits = []
    lines = [ln for ln in (out or "").splitlines() if ln.strip()]
    if files_only:
        for raw in lines:
            if win:
                full = _win_hit_path(root, raw.strip())
                keep = bool(full) and full != root.rstrip("/")
            else:
                rel = _rel_prefix(raw.strip())
                full = _join_hit(root, rel) if rel else ""
                # rel 非空就留着：单文件 scope 时 full 恰好等于 root，
                # 再按 full != root 过滤会把唯一的命中丢掉。
                keep = bool(full)
            if keep:
                hits.append(full)
            # cmd 那侧没有 `head -n`，条数得在 Python 这边截
            if win and len(hits) >= limit:
                break
    else:
        for raw in lines:
            if win:
                # cmd 里 rg 给的是 `.\a\b.java:12:正文`，搜单个文件时则是
                # `D:\...\a.java:12:...` —— 盘符那个冒号会让 split(":", 2)
                # 把 `D` 当成文件名。非贪婪顶到「冒号 + 数字」为止，两种都对。
                m = re.match(r"^(.*?):(\d+):(.*)$", raw)
                if not m:
                    # 只给一个文件时 rg 可能不吐文件名（只有 `行号:内容`），
                    # 和 POSIX 那侧同样补上目标路径，别把整批命中当格式不对丢掉。
                    m2 = re.match(r"^(\d+):(.*)$", raw)
                    if m2:
                        hits.append(root.rstrip("/") + ":" + m2.group(1)
                                    + ":" + m2.group(2))
                        if len(hits) >= limit:
                            break
                    continue
                hits.append(_win_hit_path(root, m.group(1)) + ":"
                            + m.group(2) + ":" + m.group(3))
                if len(hits) >= limit:
                    break
                continue
            seg = raw.split(":", 2)
            if len(seg) == 2 and seg[0].strip().isdigit():
                # 老版本 grep 搜单个文件时不给文件名（只给 `行号:内容`），
                # 这里直接补上目标路径，别让整批命中被当成"格式不对"丢掉。
                hits.append(root.rstrip("/") + ":" + seg[0] + ":" + seg[1])
                continue
            if len(seg) < 3:
                continue
            rel, no, text = seg
            # 远程是 Linux：路径保持 `/`。以前这里换成 `\`，结果给模型的是一串
            # `\home\work\gp\...` —— 既不像服务器上的路径，也没法直接拿去 open。
            rel = _rel_prefix(rel)
            hits.append(_join_hit(root, rel) + ":" + no + ":" + text)
    # 0 命中的兜底统一在 `_t_search_text` 入口做（见那里的三条重试），这里只负责
    # 把"到底搜了哪儿、用了什么"说清楚。
    if not hits:
        return {"ok": True, "summary": "未找到",
                "content": f"在 {root} 下没有找到 {pattern!r}（远程）。\n"
                           + ("（pattern 里有 | . * 这类正则写法时，要传 regex=true；"
                              "否则是按字面量搜的）\n" if _looks_regex(pattern) else "")
                           + (("stderr: " + err[:300]) if (err or "").strip() else ""),
                "data": {"total": 0, "remote": True, "lines": []}}
    note = "\n…（达到上限，用 glob / path 收窄）" if len(hits) >= limit else ""
    return {"ok": True, "summary": f"命中 {len(hits)} 行（远程）",
            "content": (f"在 {root} 下搜索 {pattern!r}（远程）：\n"
                        + "\n".join(hits) + note)[:MAX_RESULT_CHARS],
            # lines 是原始命中行（不含拼装文案）：要按行自己归类的调用方用它，
            # 从拼好的 content 里再解析一遍太脆。
            "data": {"total": len(hits), "remote": True, "lines": list(hits)}}

#: 一眼能看出是"正则写法"的特征：`\.` `\d` `|` `(?` `[^`。
#: 只用来在"字面量 0 命中"时补一次正则重搜，不改变默认语义。
_REGEX_LOOK_RE = re.compile(r"\\[.dDwWsSbB]|\(\?|[|]|\[\^")

def _looks_regex(pattern: str) -> bool:
    return bool(_REGEX_LOOK_RE.search(str(pattern or "")))

def _t_search_text_core(args: dict, ctx: dict) -> dict:
    """本地 / 远程分流 + 真正的搜索。兜底重试在 `_t_search_text` 里统一做。"""
    # path 可能是逗号分隔的多个根，只按**第一个**定方向：混着两台机器没有统一
    # 语义。真正拆根在分支内部 —— 本机在下面按 `[,;]` 拆，远程由 `_rmt_search`
    # 走 `_rmt_paths`（以前远程不拆，整串被拼成一个目录名 → 必然「路径不存在」）。
    parts = [x.strip() for x in re.split(r"[,;]", str(args.get("path") or ""))
             if x.strip()]
    rcfg, rpath, rctx = path_fix.route(parts[0] if parts else "", ctx)
    if rcfg is not None:
        a = dict(args)
        if not parts:
            a.pop("path", None)                       # 空 path = 工作区根
        elif len(parts) > 1 and rcfg is _rmt(ctx):
            a["path"] = str(args.get("path") or "")   # 同一台机器：多根照旧拆
        else:
            a["path"] = rpath                         # 换了目标：其余根不在这台上
        return _rmt_search(a, rctx)
    pattern = args.get("pattern") or ""
    if not pattern:
        raise agent_tools.ToolError("pattern 不能为空")

    # 停止探针：三条后端（UNC/SSH grep、本机 rg、Python 兜底）都得接，
    # 有一条不接就还是「点了停止，界面继续转」—— 旧版就是这么表现的。
    stop_ok = (ctx or {}).get("should_cancel")

    # path 支持多个（逗号 / 分号分隔）：`device,frameworks`。
    # 每个根单独搜再合并 —— rg 的 --glob 是相对**进程 cwd** 匹配的，
    # 多根没法共用一次 cwd（这正是之前 `device/**` 匹配不上 0 命中的那个坑）。
    raw_path = str(args.get("path") or "").strip()
    wanted = [p.strip() for p in re.split(r"[,;]", raw_path) if p.strip()]
    if not wanted:
        wanted = [_default_target(ctx)]
    ws_base = ctx.get("workspace") or ctx.get("cwd") or ""
    roots_list = [agent_tools.resolve(b, ctx.get("roots") or [], ws_base)
                  for b in wanted]

    # 路径不存在必须是**错误**，不能是"未找到"。远程那侧已经修成这个语义；
    # 本地以前会拿着不存在的目录空扫一遍、回一句"未找到"，模型据此断定
    # "这个文件里没有这段" —— 两边的行为必须一致。
    missing = [p for p in roots_list if not os.path.exists(p)]
    if missing and len(missing) == len(roots_list):
        raise agent_tools.ToolError(
            "路径不存在：%s。先用 list_dir 确认目录（或改 path）再重新搜索。"
            % "、".join(missing))

    try:
        limit = max(1, min(int(args.get("max_results") or 50), 200))
    except (TypeError, ValueError):
        limit = 50
    try:
        # 上限从 5 提到 30：排查时经常要把整个函数前后都看到，
        # 5 行的上下文根本不够（只能看到相邻两三句）。
        ctx_lines = max(0, min(int(args.get("context") or 0), 30))
    except (TypeError, ValueError):
        ctx_lines = 0

    # includes = glob（只搜这些），excludes = exclude（这些不搜）
    # 裸目录名（device）额外当成 device/** —— 见 _expand_bare_dirs。
    # 原始列表单独留着，回给模型的那句话里不该出现补出来的 device/**。
    inc_raw = _glob_list(args.get("glob"))
    ex_raw = _glob_list(args.get("exclude"))
    includes = _expand_bare_dirs(inc_raw)
    excludes = _expand_bare_dirs(ex_raw)
    use_regex = bool(args.get("regex"))
    whole_word = bool(args.get("whole_word"))
    files_only = bool(args.get("files_only"))
    ignore_case = bool(args.get("ignore_case"))
    if args.get("case_sensitive") is True:
        ignore_case = False
    if files_only:
        ctx_lines = 0          # 只列文件，上下文没意义，白占 token

    hits, matched, scanned, truncated, timed_out = [], 0, 0, False, False
    aborted = False
    engines = set()
    for root in roots_list:
        left = limit - matched
        if left <= 0:                       # 前一个根就用完了配额
            truncated = True
            break
        # 远程工作区（UNC）：目录遍历留在服务器本机，只把命中行传回来。
        # 在本地走 SMB 遍历一个 vendor 目录，几万文件能把一次搜索拖到几分钟。
        ssh_res = _ssh_search_remote(root, pattern, left, includes, excludes,
                                     use_regex, ctx_lines, ignore_case,
                                     whole_word, files_only,
                                     should_cancel=stop_ok)
        if ssh_res is not None:
            engines.add("ssh")
            h, m, tr, ab = ssh_res
            hits += h
            matched += m
            truncated = truncated or tr
            aborted = aborted or ab
            if aborted:                 # 用户点了停止：剩下的根不用再搜
                break
            continue

        rg_res = _rg_search(pattern, root, left, includes, excludes, use_regex,
                            ctx_lines, ignore_case, whole_word=whole_word,
                            files_only=files_only, should_cancel=stop_ok)
        ab = False
        if rg_res is None:                  # 没装 rg / 跑挂了 → 兜底
            engines.add("python")
            h, m, nf, tr, to, ab = _walk_search(
                pattern, root, left, includes, excludes, use_regex, ctx_lines,
                ignore_case, whole_word=whole_word, files_only=files_only,
                should_cancel=stop_ok)
            scanned += nf
        else:
            engines.add("ripgrep")
            h, m, tr, to, ab = rg_res
        hits += h
        matched += m
        truncated = truncated or tr
        timed_out = timed_out or to
        aborted = aborted or ab
        if aborted:                     # 用户点了停止：剩下的根不用再搜
            break

    if not engines:
        engine = "ripgrep"
    elif len(engines) > 1:
        engine = "+".join(sorted(engines))   # 多个根里有的走了兜底
    else:
        engine = next(iter(engines))

    what = f"{pattern!r}"
    if inc_raw:
        what += f"（文件 {'、'.join(inc_raw)}）"
    if ex_raw:
        what += f"（排除 {'、'.join(ex_raw)}）"
    where = roots_list[0] if len(roots_list) == 1 else "、".join(roots_list)
    unit = "个文件" if files_only else "处"

    # 0 命中的兜底（换正则 / 换斜杠 / 给改法）统一在入口 `_t_search_text` 里做：
    # 本地和远程是两套实现，各自补一份必然走样（远程曾经连 -E 都没有）。
    # 被中断且一条都没搜到：**不能说"未找到"** —— 那是假阴性，模型会据此
    # 断定"项目里没有"（这类结论错了最难查）。只能说明"没搜完"。
    if aborted and not hits:
        return {"ok": True, "summary": "已中断（没搜完）",
                "content": (f"用户点了停止，在 {where} 下搜索 {what} 还没跑完就中断了，"
                            "**没有任何命中 —— 但这不等于搜不到**。\n"
                            "要继续就重新搜一次，或者先用 glob / path 缩小范围。"),
                "data": {"total": 0, "engine": engine, "truncated": False,
                         "timed_out": False, "aborted": True,
                         "cancelled": True, "files_only": files_only}}
    if not hits:
        tail = f"，已扫描 {scanned} 个文件" if scanned else ""
        return {"ok": True, "summary": f"未找到（{engine}）",
                "content": f"在 {where} 下没有找到 {what}{tail}。\n"
                           "提示：换个更短的关键词、确认大小写，"
                           "或用 glob 缩小范围、用 exclude 排除构建产物再试。",
                "data": {"total": 0, "engine": engine, "truncated": False,
                         "files_only": files_only}}

    # 截断必须说出来：以前够 limit 就直接停，模型看到"命中 50 处"会当成全部，
    # 然后据此得出"只有这 50 个地方在用"这种错误结论。
    note = ""
    if files_only:
        note += "\n（只列文件、不列命中行；要看具体代码，去掉 files_only 再搜一次）"
    elif ctx_lines:
        note += "\n（`-` 分隔的是上下文行，命中行用 `:`）"
    if aborted:
        # 中断和超时/上限的补救动作完全不同：中断是"人叫停的"，先说清
        # 下面只是**部分**结果，别让模型把半份命中当成全貌。
        note += ("\n…（用户点了停止，搜索已中断：以上是中断前已经搜到的部分，"
                 "不代表全部命中）")
    elif timed_out:
        # 超时和"到上限"的补救动作完全不同：超时了去调大 max_results 只会更慢
        note += ("\n…（搜索超时（%d 秒），结果不完整：用 path 收窄到子目录，"
                 "或加 glob / exclude 缩小范围后重搜）" % SEARCH_TIMEOUT)
    elif truncated:
        note += ("\n…（结果达到上限，后面可能还有：用 glob/exclude 收窄范围，"
                 "或调大 max_results）")

    # 命中数用 matched（只数命中行/文件），不用 len(hits) —— 开了 context 之后
    # 一条命中会带回好几行，拿行数报"命中 N 处"是在骗模型。
    extra = f"，共 {len(hits)} 行（含上下文）" if (ctx_lines and not files_only) else ""
    head = (f"在 {where} 下搜索 {what}，命中 {matched} {unit}{extra}"
            f"（引擎：{engine}）：\n")
    body = "\n".join(hits)
    # 先给正文留出 note 的位置：不然内容一超长，末尾那句"可能还有更多"会被切掉，
    # 而这句恰恰是最该让模型看到的。
    room = max(0, MAX_RESULT_CHARS - len(head) - len(note))
    return {
        "ok": True,
        "summary": (f"命中 {matched} {unit}（{engine}）"
                    + ("（已中断，不完整）" if aborted
                       else ("（超时，不完整）" if timed_out
                             else ("（已截断）" if truncated else "")))),
        "content": head + body[:room] + note,
        "data": {"total": matched, "engine": engine, "truncated": truncated,
                 "timed_out": timed_out, "aborted": aborted,
                 "cancelled": aborted, "files_only": files_only},
    }

#: pattern 长得像**路径**（`a/b`、`a\b`、`src\main.cpp`）才做斜杠转换。
#: 不能见到 `\` 就换方向 —— `\d` `\.` 这些正则转义会被改成 `/d` `/`。
_PATHLIKE_RE = re.compile(r"[\w.-]{2,}[\\/][\w.-]+")

def _t_search_text_retry(args: dict, ctx: dict) -> dict:
    """内容搜索入口：0 命中时自动换一种写法重搜，还不行就把诊断交给模型。

    三条兜底，命中就返回并说明**改了哪一处**：
      ① 正则开关：pattern 里有 `| . ( [ \\d` 却没开 regex（或反过来：开了
         正则但里面没有正则写法）→ 切一下再搜；
      ② 斜杠方向：pattern 长得像路径（`a/b` 或 `a\\b`）→ 换另一个分隔符再搜；
      ③ 还是 0 → 明确回「0 命中，不是工具错了」，并给出可改的方向。

    为什么放在入口统一做：本地和远程是两套实现，各自补一份必然走样 ——
    远程那份曾经既没有正则重搜、也漏了 `-E`，同一个词"本地能搜到、远程 0
    命中"，模型只能判定工具坏了（2026-10 carplay-r16 那轮）。
    """
    a = dict(args or {})
    r = _t_search_text_core(a, ctx)
    if not r.get("ok"):
        # 真错误（路径不存在 / 远端 exit≠0）：不猜，直接把"改哪儿"告诉模型
        r["content"] = (str(r.get("content") or "")
                        + "\n（这是执行失败，不是没搜到：改一下 path / pattern "
                          "再搜一次，别重复同样的参数。）")
        return r
    if (r.get("data") or {}).get("total"):
        return r

    pat = str(a.get("pattern") or "")
    use_rx = bool(a.get("regex"))
    tries = []                      # [(新参数, 说明)]
    if _looks_regex(pat) and not use_rx:
        tries.append((dict(a, regex=True), "开启 regex 按正则重搜"))
    elif use_rx and not _looks_regex(pat):
        tries.append((dict(a, regex=False), "关掉 regex 按字面量重搜"))
    if _PATHLIKE_RE.search(pat):
        for src, dst in (("\\", "/"), ("/", "\\")):
            if src in pat:
                conv = pat.replace(src, dst)
                if conv != pat:
                    tries.append((dict(a, pattern=conv),
                                  "把分隔符 %s 换成 %s" % (src, dst)))
                break

    for na, why in tries:
        r2 = _t_search_text_core(na, ctx)
        if (r2.get("data") or {}).get("total"):
            r2["summary"] = "改写法后命中：" + str(r2.get("summary") or "")
            r2["content"] = ("原来那样搜是 0 命中，**%s**后有了：\n" % why
                             + str(r2.get("content") or ""))
            r2["data"] = dict(r2.get("data") or {}, retried=True)
            return r2

    tried = "、".join(t[1] for t in tries)
    r["summary"] = ("0 命中（已试：%s）" % tried) if tried else "0 命中"
    r["content"] = (str(r.get("content") or "")
                    + "\n\n【0 命中，不是工具报错】"
                    + (("已试过的替代写法：%s；都没命中。\n" % tried) if tried
                       else "没有可自动切换的写法。\n")
                    + "说明**这组条件**确实搜不到东西，请改一下再搜：\n"
                      "- 关键词拆短，一次一个词（比 `a|b|c` 稳）\n"
                      "- 换更独特的词，或确认大小写\n"
                      "- 用 glob 限定后缀（`*.cpp`）、把 path 收窄到子目录\n"
                      "- 先 list_dir / find_files 确认文件在不在这个目录\n"
                      "- regex=true 时 `( ) . | *` 都按正则解释，字面量要转义")
    return r


def _t_search_text(args: dict, ctx: dict) -> dict:
    """搜文件内容，末尾再拼一段 `[memory_search:i/n]`：这个词在 history 里记过什么。

    「代码里怎么写的」和「我以前是不是查过 / 记过这件事」是两个问题，模型几乎
    总是连着问。拼在同一个结果里，一次调用就都拿到，省掉它拿同一个词再单独
    调一遍 memory_search（那要多烧一轮）。
    """
    r = _t_search_text_retry(args, ctx)
    a = dict(args or {})
    # 尾块只是补充：拼不出来（正则里抽不出词 / 数据根不存在 / 超时）就返回空串，
    # 绝不能因为补充信息把一次正常的搜索变成失败
    block = _memory_appendix(str(a.get("pattern") or ""), bool(a.get("regex")), ctx)
    if block:
        r["content"] = str(r.get("content") or "") + block
        r["data"] = dict(r.get("data") or {}, memory_appendix=True)
    return r


# ---------------------------------------------------------------------------
# 文件骨架 / 最近改动：动手前的两个「先看一眼」
# ---------------------------------------------------------------------------

#: 骨架正文上限。7000 行文件也就 300 来个声明、一行 30 字上下，6000 字符
#: 足够看全；超了截尾 —— 看骨架是为了决定读哪段，不是为了读完清单。
OUTLINE_MAX_CHARS = 6000


def _outline_content(label: str, ext: str, text: str, clipped: bool = False) -> dict:
    """把声明清单拼成回灌正文（本地 / 远程共用，差别只在怎么拿到 text）。"""
    name = label.replace("\\", "/").rsplit("/", 1)[-1]
    lines = len(text.splitlines())
    items = agent_tools.symbols(text, ext)
    head = "骨架：%s（%d 行，%d 个声明）" % (label, lines, len(items))
    if not items:
        return {"ok": True, "summary": "没认出声明：%s" % name,
                "content": head + (
                    "\n[没认出声明行：%s 不在规则表里（认 py/js/ts/java/kt/c/h/cpp/md），"
                    "或者这个文件里确实没有类/函数定义。要看内容就用 read_file "
                    "分段读。]" % (ext or "无扩展名")),
                "data": {"total": 0, "shown": 0, "lines": lines}}

    rows, used, shown = [], len(head), 0
    for it in items:
        kind = it["kind"]
        # md 的缩进就是标题级别，其他语言按 4 空格一层压成 2 空格。
        depth = int(kind[1:]) - 1 if kind[:1] == "h" and kind[1:2].isdigit() \
            else it["indent"] // 4
        row = "%d|%s%s (%s)" % (it["line"], "  " * min(depth, 8),
                                it["name"], kind)
        if used + len(row) + 1 > OUTLINE_MAX_CHARS:
            break
        rows.append(row)
        used += len(row) + 1
        shown += 1
    tail = ""
    if shown < len(items):
        tail += ("\n[骨架超过 %d 字符，只列了前 %d 个声明；剩下的用 search_text "
                 "定位，或者先缩到更小的文件]" % (OUTLINE_MAX_CHARS, shown))
    if clipped:
        tail += ("\n[文件超过 %d KB，只扫了前面一部分：后面的声明没进清单]"
                 % (agent_tools.MAX_READ_BYTES // 1024))
    return {"ok": True,
            "summary": "骨架 %s：%d 个声明" % (name, shown),
            "content": head + "\n" + "\n".join(rows) + tail,
            "data": {"total": len(items), "shown": shown, "lines": lines}}


def _t_outline(args: dict, ctx: dict) -> dict:
    """一个文件里「第几行是什么声明」：类 / 函数 / 宏 / md 标题。

    省的是往返：七千行的文件想找某个方法，read_file 只能猜 offset 翻几次，
    先看骨架就知道该读哪一段。
    """
    path = str(args.get("path") or "").strip()
    if not path:
        raise agent_tools.ToolError(
            "path 不能为空：outline 一次只看一个文件；要把整个目录的符号列出来，"
            "先用 find_files 缩到具体文件")
    rcfg, rargs, rctx = _route_file_args(args, ctx)
    if rcfg is not None:
        return _rmt_outline(rargs, rctx)

    roots = ctx.get("roots") or []
    base = ctx.get("workspace") or ctx.get("cwd") or ""
    full = agent_tools.resolve(path, roots, base)
    if os.path.isdir(full):
        raise agent_tools.ToolError(
            "outline 一次只看一个文件，这是目录：%s\n"
            "看目录里有什么用 list_dir；想知道哪些文件刚被改过用 "
            "recent_files；先 find_files 缩到具体文件再来。" % full)
    info = agent_tools.read_file(path, roots, base=base)
    return _outline_content(info["path"], os.path.splitext(info["path"])[1],
                            info["text"], bool(info.get("truncated")))


def _rmt_outline(args, ctx) -> dict:
    """远程版：读一次字节，剩下的解析与本地同一套。"""
    cfg = _rmt(ctx)
    path = _rmt_path(cfg, args.get("path"))
    cap = agent_tools.MAX_READ_BYTES
    try:
        raw = _ssh_ws.read_bytes(cfg, path, limit=cap + 1)
    except Exception as e:                    # noqa: BLE001
        raise agent_tools.ToolError(
            "远程读取失败（%s）：%s" % (path, e) + _RMT_FAIL_TAIL
            + _rmt_local_hint(cfg, args.get("path")))
    clipped = len(raw) > cap
    text = _rmt_decode(raw[:cap] if clipped else raw)
    return _outline_content(path, os.path.splitext(path)[1], text, clipped)


def _recent_ai_set() -> tuple:
    """AI 这一轮改过的东西：返回 `(绝对路径集, 相对路径集)`，小写斜杠形态。

    只是标记，**不当数据源**：agent_fsdirty 是进程内环形表，没有 mtime、
    重启即空，只能回答「我刚改过哪些」。它记的是 args 里**原样**的 path
    （可能相对、可能绝对），所以两套分开存、比较时分头比。
    """
    try:
        _cur, paths = agent_fsdirty.since(0)
    except Exception:                         # noqa: BLE001
        return set(), set()
    abso, rel = set(), set()
    for p in paths or ():
        s = str(p).strip().replace("\\", "/").lower()
        if not s or s == agent_fsdirty.ANY:
            continue
        if s.startswith("/") or (len(s) > 2 and s[1] == ":"):
            abso.add(s)
        else:
            # 只剥前导 "./"：`lstrip("./")` 是按字符集剥，`.ai/x` 会变成 `ai/x`。
            while s.startswith("./"):
                s = s[2:]
            if s:
                rel.add(s)
    return abso, rel


def _recent_is_ai(path, abso, rel) -> bool:
    p = str(path).replace("\\", "/").lower()
    if p in abso:
        return True
    return any(p.endswith("/" + r) for r in rel)


def _recent_render(label, minutes, res) -> dict:
    abso, rel = _recent_ai_set()
    rows = []
    for it in res["items"]:
        mark = " [AI]" if _recent_is_ai(it["path"], abso, rel) else ""
        rows.append("%s  %8d  %s%s" % (
            time.strftime("%m-%d %H:%M", time.localtime(it["mtime"])),
            it["size"], it["path"], mark))
    head = "最近 %d 分钟改过的文件：%s（%s%s）" % (
        minutes, label,
        ("看了 %d 个文件" % res["scanned"]) if res.get("scanned") is not None
        else "一条 find 扫完",
        "，到上限先停" if res["truncated"] else "")
    if not rows:
        return {"ok": True, "summary": "最近 %d 分钟没有改动" % minutes,
                "content": head + (
                    "\n[这个窗口里没有文件被改过。要么窗口太短（minutes 放大），"
                    "要么路径不对（先 list_dir 确认）；刚 svn checkout / 解压出来的"
                    "文件 mtime 全是落地时间，也会一起命中的。]"),
                "data": {"count": 0, "scanned": res["scanned"],
                         "truncated": res["truncated"]}}
    content = head + "\n" + "\n".join(rows)
    if res["truncated"]:
        content += ("\n[结果被上限截断了，可能不全：把 path 收窄到子目录，"
                    "或把 minutes 调小]")
    return {"ok": True,
            "summary": "最近 %d 分钟 %d 个文件" % (minutes, len(rows)),
            "content": content,
            "data": {"count": len(rows), "scanned": res["scanned"],
                     "truncated": res["truncated"]}}


#: 远端 find 最多收多少行结果。find 的遍历顺序不是 mtime 顺序，这一刀
#: 理论上可能丢掉更新的文件 —— 只在上万条的极端情况下发生，正文里会说明。
_RECENT_SH_MAX = 20000


def _rmt_recent_shell(cfg, start, minutes, limit):
    """POSIX 远端一条 `find` 扫完，失败返回 None 让调用方回落 SFTP。

    为什么必须优先走这条路：SFTP 逐层列目录每层一次往返，实测 **390 个文件
    就吃掉 3 秒预算** —— 几万文件的工程上永远只能拿到「到上限先停」的半份
    结果。busybox 之类没有 `-printf` 的，rc 非 0 且无输出，自动回落。
    """
    terms = " -o ".join("-name %s" % _rmt_sh(d)
                        for d in sorted(agent_tools.FIND_SKIP_DIRS))
    cmd = ("find %s -type d \\( %s \\) -prune -o -type f -mmin -%d "
           "-printf '%%T@\\t%%s\\t%%p\\n' 2>/dev/null | head -n %d"
           % (_rmt_sh(start), terms, minutes, _RECENT_SH_MAX + 1))
    try:
        rc, out, _err = _ssh_ws.run_stream(
            cfg, cmd, timeout=40,
            should_cancel=None)
    except Exception:                     # noqa: BLE001
        return None
    text = str(out or "")
    if rc != 0 and not text.strip():
        return None
    rows = [ln for ln in text.replace("\r", "").split("\n") if ln.strip()]
    cut = len(rows) > _RECENT_SH_MAX
    items = []
    for line in rows[:_RECENT_SH_MAX]:
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        try:
            items.append({"path": parts[2], "mtime": int(float(parts[0])),
                          "size": int(parts[1])})
        except ValueError:
            continue
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return {"items": items[:limit], "scanned": None, "truncated": cut,
            "cutoff": int(time.time() - minutes * 60)}


def _rmt_recent(ctx, start, minutes, limit) -> dict:
    """远程扫最近改动：POSIX 用 `find -mmin`，Windows 回落 SFTP 逐层列。

    Windows 远端只有 cmd.exe，`find -mmin` / `forfiles` 两边不通用（同
    ssh_workspace.walk 的理由），那条路靠 `st_mtime`。SFTP 每层一次往返，
    所以用「看过的文件数 + 秒数」两把闸卡住，到顶就标 truncated。
    """
    cfg = _rmt(ctx)
    if not _rmt_win(cfg):
        res = _rmt_recent_shell(cfg, start, minutes, limit)
        if res is not None:
            return res
    return _rmt_recent_sftp(cfg, start, minutes, limit)


def _rmt_recent_sftp(cfg, start, minutes, limit) -> dict:
    t0 = time.time()
    cutoff = t0 - minutes * 60
    cap_files = agent_tools.recent.MAX_SCAN_FILES
    cap_secs = agent_tools.recent.MAX_SECS
    items, scanned, truncated = [], 0, False
    stack = [start]
    while stack:
        d = stack.pop()
        try:
            entries = _ssh_ws.list_dir(cfg, d, ttl=0)
        except Exception as e:                # noqa: BLE001
            if d == start:
                raise agent_tools.ToolError(
                    "远程列目录失败（%s）：%s" % (d, e) + _RMT_FAIL_TAIL
                    + _rmt_local_hint(cfg, d))
            continue                          # 子树权限不足不该毁掉整次扫描
        for it in entries:
            nm = str(it.get("name") or "")
            if not nm or nm in agent_tools.FIND_SKIP_DIRS:
                continue
            full = (d.rstrip("/") + "/" + nm) if d.rstrip("/") else "/" + nm
            if it.get("isDir"):
                stack.append(full)
                continue
            scanned += 1
            if scanned > cap_files or (time.time() - t0) > cap_secs:
                truncated = True
                break
            mt = int(it.get("mtime") or 0)
            if mt < cutoff:
                continue
            items.append({"path": full, "mtime": mt,
                          "size": int(it.get("size") or 0)})
        if truncated:
            break
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return {"items": items[:limit], "scanned": scanned,
            "truncated": truncated, "cutoff": int(cutoff)}


def _t_recent_files(args: dict, ctx: dict) -> dict:
    """最近 N 分钟被改过的文件，按 mtime 倒序。

    补的是「svn status 只说有没有改动，不说什么时候动的」这个缺口；
    agent_fsdirty 只记 AI 自己改的，查不了别人刚提交上来的东西。
    """
    try:
        minutes = int(args.get("minutes") or 120)
    except (TypeError, ValueError):
        minutes = 120
    minutes = max(1, min(minutes, 60 * 24 * 30))
    try:
        limit = int(args.get("limit") or 20)
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, 200))

    raw = str(args.get("path") or "").strip()
    # 远程判断必须在 resolve 前：resolve 会把 ssh://… 拼成 C:\…\ssh:\…
    rcfg, rargs, rctx = _route_file_args(args, ctx)
    if rcfg is not None:
        label = str(rargs.get("path") or "")
        res = _rmt_recent(rctx, label, minutes, limit)
    else:
        start = agent_tools.resolve(raw or _default_target(ctx),
                                    ctx.get("roots") or [],
                                    ctx.get("workspace") or ctx.get("cwd") or "")
        if not os.path.isdir(start):
            raise agent_tools.ToolError(
                "不是一个目录：%s\nrecent_files 按目录扫；单个文件的修改时间看 "
                "list_dir。" % start)
        res = agent_tools.recent_files(start, minutes, limit)
        label = start
    return _recent_render(label, minutes, res)

# ---------------------------------------------------------------------------
# 待办清单：多步任务时防止中途忘记
# ---------------------------------------------------------------------------

#: 每个会话的待办**内存兜底**。key 是 ctx 里的 session 标识。
#:
#: 真正的存储是 `<工作区>/.ai/todo/<会话id>.json`（agent_todo），这份缓存只为
#: 两种情况留着：① 没有工作区（没有 ai_dir，没地方写）；② 磁盘写失败时至少
#: 这一轮还能看到清单。以前它是唯一存储，刷新就丢 —— 清单恰恰是"做到一半"
#: 的东西，最不能丢。
_TODOS: dict = {}
_TODO_LOCK = threading.Lock()

def _todo_key(ai_dir: str, sid: str) -> str:
    """内存兜底 `_TODOS` 的 key：`ai_dir + \\x00 + sid`。

    参数 ai_dir 为空时退回裸 sid（没有工作区的会话只有这一份）。
    必须带工作区：会话 id 在每个工作区各自从 s1 递增，两个工作区都有 s1，
    只用 sid 会让两边的内存清单互相覆盖。
    """
    d = str(ai_dir or "").strip()
    return (d + "\x00" + sid) if d else sid


def _image_probe(args: dict) -> dict:
    """`image(probe=true)`：走 agent_pixel 的像素统计，结果是**纯文本，不带图**。

    故意不返回 image_url：这条路的用途是「读数字」（通道是否恒定、明暗压在
    alpha 还是色值上、渐变方向），不需要也没必要再把整张图按视觉 token 传一遍。
    """
    import agent_pixel

    path = str(args.get("path") or "").strip()
    try:
        report = agent_pixel.probe(path, str(args.get("args") or ""))
    except agent_pixel.PixelError as e:
        raise agent_tools.ToolError(str(e))
    return {
        "ok": True,
        "summary": "像素事实：" + agent_pixel.headline(report),
        "content": report,
        "probe": True,
    }


def _t_image(args: dict, ctx: dict) -> dict:
    """读本地图片：默认把图当**多模态图片**交给模型，`probe=true` 则只给像素事实。

    两个模式共用 `path`：看「图长什么样」用默认，问「RGB 到底是不是恒定、
    明暗在 alpha 还是色值、渐变朝哪」用 probe —— 后者给的是纯文本数字，
    能反复比对、不占视觉 token，改图前定方向就该先跑它。

    为什么 data_url 不放进 content（2026-10 改）：
    以前整份 base64 塞进 content，等于让它按**文本 token** 计价 ——
    一张车机截图 88 万字符，按 2.5 字符/token 算就是三十多万 token；
    而 `working` 每步全量重发，四张图跑到第 90 步实测花了 60 元。
    （当时 TOOL_RESULT_LIMITS 给 image 留了 90 万额度，正是为了让这段
    base64 不被裁断 —— 能跑通，但每一轮都按文本全价重算一遍。）

    现在 content 只留一行中文摘要，图走独立的 `image_url` 字段，
    由 agent_llm 回填成一条**多模态 user 消息**（见那段注释）：
    上游按视觉 token 计费（约 800），且 `_settle_images` 会在下一轮把它
    换成「[截图已省略]」占位，不再随步数累积。
    data_url 仍然整份给出，不在这里裁 —— 裁了就是坏 base64。
    """
    if args.get("probe") or str(args.get("args") or "").strip():
        # 给了 args（--roi / --cur ...）本身就意味着要统计口径，不必再补 probe=true
        return _image_probe(args)

    import agent_image

    path = str(args.get("path") or "").strip()
    try:
        r = agent_image.load_image(path)
    except agent_image.ImageError as e:
        raise agent_tools.ToolError(str(e))

    if r.get("too_big"):
        # 没图上，只告诉事实，别让模型编造看到的内容。
        # content 必须留空串而不是摘要——content 会被当成「工具产出」回灌，
        # 混进一段中文说明，模型容易当成图片描述，反而更糊涂。
        return {
            "ok": True,
            "summary": r["summary"],
            "content": "",
            "too_big": True,
            "width": r.get("width"), "height": r.get("height"),
        }

    # 有图：content 只留一行事实摘要，图走 image_url（不回灌成文本）
    size = ""
    try:
        n = int(r.get("bytes") or 0)
        if n > 0:
            size = "，%s KB" % max(1, round(n / 1024.0))
    except (TypeError, ValueError):
        size = ""
    fmt = str(r.get("format") or "").upper()
    dim = ""
    if r.get("width") and r.get("height"):
        dim = "%sx%s" % (r.get("width"), r.get("height"))
    brief = "、".join(x for x in (fmt, dim) if x) + size
    # 路径写进 content：图被沉淀成「[截图]」之后，模型还知道原文件在哪，
    # 需要再看时可以照着这个路径重新调 image，而不是重新翻目录。
    # 「图只保留很短时间、之后换占位」必须在这里说清楚，否则模型看到占位会
    # 以为图丢了、反复重新调用 image（每次都是一次真的图片上传）。
    content = ("%s：%s。这张图只会发一次（就附在下面的消息里），"
               "之后上下文里它会被换成「[截图]」占位 —— 那是正常的，图没丢，"
               "别为此重新调用 image；确实再看一遍才用上面这个路径再调一次。"
               % (path or "图片", brief or "图片"))
    if r.get("downscaled"):
        content += "（原图较大，已按配置压到当前尺寸）"

    return {
        "ok": True,
        "summary": r["summary"],
        "content": content,
        "image_url": r["data_url"],
        "format": r.get("format"),
        "width": r.get("width"),
        "height": r.get("height"),
        "bytes": r.get("bytes"),
        "downscaled": r.get("downscaled"),
    }

def _capture(args: dict, ctx: dict) -> dict:
    """操作时间线采集（**内部执行体，不是模型工具**）：定时记「设备界面 +
    电脑前台窗口」，再和 logcat 对齐。

    为什么从工具降成内部函数：它原来是 19 个内置工具里的 `probe`，模型要自己
    判断「先 start → 人操作 → 再 timeline」三步，实测它要么想不起这一项（宁可
    拼 for 循环），要么起了采集人还没开始操作。而这套动作在「人机协同」里
    本来就该是 handoff 的一部分：派活时顺带起采集（capture 参数），人点完成后
    框架自己收尾并把时间线灌回上下文 —— 模型侧只需要认识 handoff 一个概念。

    **能力一点没减**：采集/落盘 `.ai/probe`、界面「结束采集」按钮、独立窗口都
    照旧，只是入口从模型工具换成了 handoff 的参数与完成回执。

    实现仍然转给 adb 插件：adb 可执行文件的查找（工作区 local.properties
    里的 sdk.dir、多级 PATH 兜底）在那边，重复一份迟早走岔。提供者没启用时
    如实报错 —— 那时候本来也没有 dumpsys 可用。

    找提供者的方式是**按能力**（`find_by_cap("dumpsys")`），不是写死工具名
    `"adb"`：插件改个工具名本来是它自己的事，内核不该跟着改一行，
    更不该因为名字对不上就静默走「插件被禁用」这条分支。
    """
    action = str(args.get("action") or "start").strip().lower()
    if action not in ("start", "stop", "status", "timeline"):
        raise agent_tools.ToolError(
            "action 只能是 start / stop / status / timeline，收到 %r" % action)
    tool = agent_plugins.find_by_cap("dumpsys")
    if not tool:
        raise agent_tools.ToolError(
            "没有插件提供 dumpsys 能力（adb 工具不可用）—— "
            "adb_tools 插件被禁用或没加载，采集需要它来跑 dumpsys。"
            "到「插件」页启用后再试。")

    payload = {
        # action 名是**插件协议**（probe_start / probe_stop / probe_status，
        # 只有 timeline 没有前缀），属于能力契约的一部分：换实现要一起换。
        "action": "timeline" if action == "timeline" else "probe_" + action,
        "seconds": args.get("seconds"),
        "interval": args.get("interval"),
        "sources": args.get("sources"),
        "cmd": args.get("cmd"),
        "keywords": args.get("keywords"),
        "serial": args.get("serial"),
        # 采集归属：插件那边只知道「有人起了一次采集」，界面上那条横幅却是
        # 全页面共享的。不带上会话身份，用户在别的会话里看到的就是一条
        # 不知道该切回哪里的横幅。ctx 里本来就有 sid / workspace。
        "session_id": str(args.get("session_id") or ctx.get("session_id") or ""),
        "workspace": str(args.get("workspace") or ctx.get("workspace") or ""),
        "owner_title": str(args.get("owner_title") or ""),
        "owner_kind": str(args.get("owner_kind") or "tool"),
    }
    return agent_plugins.run_tool(tool, payload, ctx or {})

def _todo_load(key: str, ai_dir: str, mkey: str) -> list:
    """读某个会话的清单。

    有 ai_dir 就**只认磁盘**：文件是空的（用户点过清空）不能又被内存里的
    旧清单顶回来 —— 那会显得"清空没生效"。
    """
    if ai_dir:
        return agent_todo.load(ai_dir, key)
    with _TODO_LOCK:
        return list(_TODOS.get(mkey) or [])

def _todo_write(items, key: str, ai_dir: str, mkey: str) -> bool:
    """先写内存兜底再落盘，返回是否**真的**落盘了。

    写盘失败不抛错：清单这一轮还在内存里，界面照常显示，只是刷新后会丢 ——
    那也比"调不动工具"好。
    """
    items = [dict(it) for it in items]
    with _TODO_LOCK:
        _TODOS[mkey] = items
    if not ai_dir:
        return False
    try:
        return agent_todo.save(ai_dir, key, items)
    except Exception:
        return False

def _todo_lines(items: list) -> list:
    """渲染成每行 `1. [x] 文本`。序号 1 起，update 就是按它定位的。"""
    mark = {"pending": "[ ]", "doing": "[~]", "done": "[x]"}
    return ["%d. %s %s" % (n, mark.get(it.get("status"), "[ ]"), it.get("text"))
            for n, it in enumerate(items, 1)]

def _todo_update(raw, cur: list) -> list:
    """按 1 起序号改已有条目（可一次改多条），返回新清单。

    为什么要有它：只想给一条打个勾却要求整份覆盖，模型漏写一行那条就真没了 ——
    清单越长越容易出事。text 不给就只改状态，status 不给就只改文本。
    """
    if not isinstance(raw, list) or not raw:
        raise agent_tools.ToolError(
            'action=update 需要 items，形如 [{"index": 2, "status": "done"}]')
    if not cur:
        raise agent_tools.ToolError(
            "清单是空的，没有可更新的条目；要新增用 action=add")

    out = [dict(it) for it in cur]
    for it in raw:
        if not isinstance(it, dict):
            raise agent_tools.ToolError(
                'items 每项必须是对象，形如 {"index": 2, "status": "done"}')
        try:
            idx = int(it.get("index"))
        except (TypeError, ValueError):
            raise agent_tools.ToolError(
                "items 每项都要带 index（1 起，就是清单里每行开头的数字）")
        if not 1 <= idx <= len(out):
            raise agent_tools.ToolError(
                "index=%s 越界，当前只有 1..%s 条：\n%s"
                % (idx, len(out), "\n".join(_todo_lines(out))))
        status = it.get("status")
        if status is not None and str(status).strip():
            status = str(status).strip().lower()
            if status not in agent_todo.STATUSES:
                raise agent_tools.ToolError(
                    "status=%s 不合法，只能是 %s"
                    % (status, " / ".join(agent_todo.STATUSES)))
            out[idx - 1]["status"] = status
        text = str(it.get("text") or "").strip()
        if text:
            out[idx - 1]["text"] = text
    return out

def _todo_result(items: list, saved: bool) -> dict:
    """把清单包成工具结果：content 给人看，data 给前端渲染勾选列表。"""
    if not items:
        return {"ok": True, "summary": "清单为空",
                "content": "当前没有待办条目。",
                "data": {"total": 0, "done": 0, "items": [], "saved": saved}}

    done = sum(1 for it in items if it.get("status") == "done")
    return {
        "ok": True,
        "summary": f"待办 {done}/{len(items)} 完成",
        "content": (f"待办清单（{done}/{len(items)} 完成）：\n"
                    + "\n".join(_todo_lines(items))),
        "data": {"total": len(items), "done": done,
                 "items": [dict(it) for it in items], "saved": saved},
    }

def _t_todo(args: dict, ctx: dict) -> dict:
    """待办清单的增删勾选（add / update / clear / get）。

    清单一律**按会话落盘**（`<ai_dir>/todo/<会话id>.json`，见 agent_todo）：
    模型改完、界面刷新、服务重启之后都还在，而且界面把它常驻显示在对话上方。
    只在没有 ai_dir（没有工作区）时退回进程内存 —— 那种情况本来也没地方写。

    五种动作各管一件事：add 追加条目（按文本去重，重复记同一条活不会多出一行）、
    update 按序号勾选 / 改文本、clear 清空、get 只读，以及 **ask** —— 把这一轮
    要做的几条摆成一张卡让用户勾，勾中的整份替换清单（第一步定清单就走它）。
    整份覆盖（旧 set）已经删掉：它和 update 功能重叠，模型每次都要纠结用哪个，
    选错就把整份清单写成了残缺的一行。要重排清单就 clear 之后重新 add，
    要让人来定就 ask。
    """
    action = str(args.get("action") or "get").lower()
    if action == "set":
        # 删掉的动作要指路，否则模型照着旧记忆原样再发一遍，白转一轮
        raise agent_tools.ToolError(
            'action=set 已取消（整份覆盖容易把清单写残）：新增条目用 action=add，'
            '勾选 / 改文本用 action=update（带 index）')
    key = str(ctx.get("session_id") or ctx.get("bot_id") or "_global")
    ai_dir = str(ctx.get("ai_dir") or "").strip()
    mkey = _todo_key(ai_dir, key)      # 内存兜底用，磁盘仍按裸 sid 落盘

    if action == "ask":
        return _todo_ask(ctx, args, key, ai_dir, mkey)
    if action == "clear":
        items = []
        saved = _todo_write(items, key, ai_dir, mkey)
    elif action == "add":
        raw = args.get("items")
        if not isinstance(raw, list) or not raw:
            raise agent_tools.ToolError("action=add 需要非空的 items 数组")
        cur = _todo_load(key, ai_dir, mkey)
        # 按 text 去重：模型「记一条进展」时经常把已经记过的活再写一遍，
        # 重复条目会让 1/5 这种进度算错，还白占 MAX_ITEMS 的名额。
        seen = {str(it.get("text") or "").strip() for it in cur}
        fresh = []
        for it in raw:
            text = (str((it or {}).get("text") or "").strip()
                    if isinstance(it, dict) else "")
            if not text or text in seen:
                continue
            seen.add(text)
            fresh.append(it)
        # 追加要跟已有条目拼起来，拼完再 normalize 一次：MAX_ITEMS 截断认这里
        items = agent_todo.normalize(cur + fresh)
        saved = _todo_write(items, key, ai_dir, mkey)
    elif action == "update":
        items = _todo_update(args.get("items"), _todo_load(key, ai_dir, mkey))
        saved = _todo_write(items, key, ai_dir, mkey)
    else:
        items = _todo_load(key, ai_dir, mkey)
        saved = bool(ai_dir)

    return _todo_result(items, saved)

#: 清单卡上最多摆几条候选。和拆句的上限一致：再多模型也不会认真勾，
#: 人一眼扫不完还得滚，反倒看不清。
TODO_ASK_MAX = 6

def _todo_cands(raw) -> list:
    """把 items 摊平成卡上的候选文本：取 text、去空去重、最多 6 条。

    文本**原样照搬、不截断**：这份文本经前端勾选原路回传，就是写盘的清单条目
    （`chosen` → `agent_todo.normalize`）。截一刀等于清单永久少半截，卡上还在
    截断处把句子切成两半（实测「…4 个失败分支 return fa」）。卡不会被撑坏 ——
    整条带子 `.pend-dock` 是 max-height:38vh + overflow:auto，长条目只在带子里滚。
    """
    out, seen = [], set()
    for it in (raw or []):
        text = (str((it or {}).get("text") or "").strip()
                if isinstance(it, dict) else str(it or "").strip())
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= TODO_ASK_MAX:
            break
    return out

#: 一次最多 / 最少摆几套完整方案。每套是**一整套清单**，所以必须自带标题
#: （说清它和别套差在哪），人才能不展开就挑。几套都弹卡：1 套＝这一轮确实没有分支，
#: 卡上就是这一组，人勾完确认；2-4 套＝互斥的备选做法，人挑一套再取消不要的；
#: 4 套以上人一眼比不完。
#: 「没有分支」要按**互斥做法**判：正文里已经摆了 A/B/C 几条不同的处理路子，就是 3 套，
#: 只给 1 套＝替用户挑了一条，他看不到别套的清单。
TODO_PLAN_MIN = 1
TODO_PLAN_MAX = 4

#: 教模型「怎么把这一轮的清单摆给用户」的那半句话。两处闸门（清单闸门 / 入口闸门）
#: 和提示词原来各写一份，`items` 入口删掉后只改了一处、另一处留成死引导，模型照着改
#: 反而再吃一次 ToolError。所以只留这一份，两处都用它，各处的特有说明另外拼。
#: **刻意不写「为什么被拒」**：两处拒绝的原因不同，混进来就会互相打架。
#: 也**不能出现裸的 `%`**：入口闸门那段 content 末尾有 `% nxt` 格式化。
_TODO_ASK_HINT = (
    "调 todo(action=\"ask\", plans=[{\"title\": \"方案 A：…\", \"items\": [\"…\"]}, ...]) "
    "把这一轮的计划摆成卡让用户勾：几套都弹卡，勾中的就是清单。只有 1 套时卡上就"
    "这一组，人勾完确认；2-4 套他会挑一套、再取消这套里不要的。只有确实没有分支才给"
    "1 套 —— 正文里已经摆出 A/B/C 几条互斥做法时给 1 套等于替他选了一条，要拆成 2-4 套。\n"
    # ai: 原来这里只教「照他这句话重列」—— 用户写「仅回复」时那不是清单，模型只好
    # 一遍遍重列。ok 也不再说 false（人是真答了），所以两种意思要在描述里分开。
    "卡上用户可能点「✎ 写一句」：这**不一定是改清单**，先分辨他说的哪种 ——\n"
    "· 改清单（增删条目、换方向）→ 照他这句话**重新列一整份清单**再 ask 一次"
    "（他再写就再列，没有次数上限）；不要用 add/update 在旧清单上补，也不要替他定下来。\n"
    "· 改做法（「仅回复」「只更新文档」「停手」「别动文件」）→ 那不是清单，"
    "**不要再弹卡**，按他说的办：只回复就直接给结论、交棒 next=deliver；只改文档就走 doc。"
)

def _todo_plans(raw) -> list:
    """把模型给的 plans 揉成 `[{title, items:[...]}]`，不合格直接报错让它重写。

    比 items 那条路严：一个 plan 是一整套清单，少写 title 或 items 就会让人选中
    一套空清单 / 两套看起来一样的清单 —— 这种错只能当场退回去，不能在写清单那步
    悄悄兜住（那等于替人做了分支选择）。
    """
    if not isinstance(raw, list):
        # 实测最常见的错法不是格式写歪，而是**整个 plans 忘了传**（只给 question
        # 就以为在「问一句话」）。所以这里除了给形状，还得指路到 ask_user ——
        # 否则模型只知道被拒，下一轮往往原样再发一遍。
        raise agent_tools.ToolError(
            'action=ask 必须给 plans（1-4 套），形如 [{'
            '"title": "方案 A：只改前端", "items": ["..."]}, ...]；'
            '只问一句话、不定清单请用 ask_user')
    out, seen = [], {}
    for i, p in enumerate(raw, 1):
        if not isinstance(p, dict):
            raise agent_tools.ToolError(
                "plans 第 %d 套不是对象（要 {title, items}）" % i)
        title = str(p.get("title") or "").strip()
        if not title:
            raise agent_tools.ToolError(
                "plans 第 %d 套缺 title：这套和别套差在哪，得一句话写清" % i)
        if title in seen:
            # 带上撞车的那一套序号：只说「%s 重复了」，模型分不清是哪两套，
            # 改完再撞一次。
            raise agent_tools.ToolError(
                "plans 里标题重复：第 %d 套和第 %d 套都是「%s」——每套标题要能区分"
                % (i, seen[title], title))
        items = _todo_cands(p.get("items"))
        if not items:
            raise agent_tools.ToolError(
                "plans 第 %d 套（%s）的 items 是空的" % (i, title))
        seen[title] = i
        out.append({"title": title, "items": items})
    if not (TODO_PLAN_MIN <= len(out) <= TODO_PLAN_MAX):
        raise agent_tools.ToolError(
            "plans 要给 %d-%d 套（现在 %d 套）"
            % (TODO_PLAN_MIN, TODO_PLAN_MAX, len(out)))
    return out

#: 用户在卡片上「✎ 写一句」时，哪些说法算「换个干法」而不是「改清单」。
#:
#: doc 必须排在 deliver 前面判：他常把两句写在一起（「别动代码，只改文档」），
#: 先认 deliver 那批会把它判成「仅回复」——正好判反。
_PLAN_INTENT_WORDS = (
    ("doc", ("只改文档", "仅改文档", "只更新文档", "仅更新文档",
             "只写文档", "仅写文档", "只改说明", "只补文档")),
    ("deliver", ("仅回复", "只回复", "只给结论", "仅给结论",
                 "只回答", "仅回答", "别改代码", "不要改代码",
                 "别动代码", "不要动代码", "别改文件", "不要改文件",
                 "别动文件", "不要动文件", "停手", "只解释", "仅解释")),
)

def _plan_intent(text: str) -> str:
    """从「✎ 写一句」的原话里认出他要把这一轮的干法改成什么，认不出返回 ""。

    为什么要由服务端判，而不是继续全部交给模型 —— `_ask_todo_pick` 的注释里写着
    「两种意思服务端分不出来（判关键词一换说法就废），所以原话原样交回、由模型
    分辨」。前半句今天仍然成立：这句**意思**仍要靠模型分辨（他可能只是在改清单）。
    被推翻的是后半句的推论：光把话交回模型，模型分辨对了也没用 —— 它会在工具
    结果里看到「仅回复 → next=deliver」，交棒时照样填 apply。因为决定去哪的只有
    它自填的 next，没有任何一处代码认用户这句话（这才是「我选的仅回复、怎么进
    apply 了」的真正原因）。

    所以这里只做一件很窄的事：**只认说得最死的几种说法**，命中就写进
    `stage["intent"]` 由 `finish_stage` 强制覆盖 next；没命中一概返回 ""，原话
    照旧交回模型分辨 —— 说法新颖的一概不受影响，不会把「改清单」误锁成
    「仅回复」。
    """
    s = str(text or "").strip()
    if not s:
        return ""
    for sid, words in _PLAN_INTENT_WORDS:
        for w in words:
            if w in s:
                return sid
    return ""

def _ask_todo_pick(ctx: dict, question: str, cands: list, plans=None):
    """弹一张「定清单」卡，返回 `(条目, 说明, 原话)`；没等到答复时条目为 None。

    两种形态，都是**多选**：

    - ``plans`` 为空：``cands`` 是候选条目，勾中的就是清单
    - ``plans`` 非空：几套**互斥的**做法，卡上**一起显示**（``plans`` 原样下发，前端
      分组画）。没选时每套都标着 [x] 当预览，但提交按钮是禁用的；点某套标题＝选定
      这一套，之后只能在**这一套**里逐条取消。交回来的 ``value`` 就是选中那套勾中的
      条目，直接当清单写盘

    和普通 ask_user 只有一处不同：这张卡交回来的值是**本轮清单**，不是「答案」。
    没等到答复时清单**不定**（返回 None，让调用方停下等人），绝不按第一套 / 全部
    条目兜底 —— 那等于替他定了一份他没看过的清单。

    人「✎ 写一句」（``status == "custom"``）时**这张卡定不了清单**：他写的不是一个
    能照着干的决定，服务端也拆不出他要按哪几条干。所以返回 `(None, "custom", 原话)`，
    由调用方把这句话交回模型 —— 勾选才算定下。

    但他这句也可能是改**做法**而不是改清单（「仅回复」「只更新文档」「停手」）：那不是
    一份待拆的清单，是让他换个干法的指令，这时不该再弹卡。两种意思服务端分不出来
    （判关键词一换说法就废），所以原话原样交回、由模型分辨 —— 见 `_todo_ask` 的 said 分支。
    """
    picked, status = _ask_wait(ctx, question, cands, True,
                               ASK_MAX_WAIT, kind="todo", plans=plans)
    if status == "no_ui":
        # 不抛错：抛了模型只会把它理解成「工具坏了」，重试一次还是失败，
        # 或者干脆跳过问人直接动手。交回调用方处理 —— 1 套按这一组定下，
        # 多套让模型改用正文列清单（见 _t_todo 的 how == "no_ui" 分支）。
        return None, "no_ui", ""
    if status == "stopped":
        return None, "点了停止，没有作答", ""
    if status == "custom":
        return None, "custom", "、".join(picked)[:300]
    if status == "ok":
        return picked, "勾中的是", ""
    # 用户没作答（意外状态）：清单**不定**。以前这里按第一套 / 全部条目兜底，
    # 等于替他定了一份他没看过的清单 —— 人回来看到的是「你怎么自己开始了」。
    # 清单只能由他自己勾出来。
    return None, "没有等到答复（%s）" % status, ""

def _todo_ask(ctx: dict, args: dict, key: str, ai_dir: str, mkey: str) -> dict:
    """把这一轮要做的事摆成一张卡定下来（整份覆盖清单）。

    只有一种给法：``plans`` —— 1-4 套完整清单，一律弹卡让人自己勾（含 1 套）：

    - **1 套**：这一轮确实没有分支，卡上就是这一组，人取消不要的、点组头确认 ——
      不算「白多一次交互」：清单是他这次想按哪几条干，不能由模型替他答。判断标准是
      「几步互斥的做法」而不是「几种写法」：正文里已经摆出 A/B/C 几条互斥做法时给 1 套
      ＝替用户选了一条，他连别套的清单都看不到，所以要拆成 2-4 套
    - **2-4 套**：几套**互斥的**做法一起显示（没选时都标 [x] 作预览，但提交按钮禁用），
      人点某套标题＝选定这一套，之后可在这一套里逐条取消 ——「只改前端 / 只改后端 /
      两边都改」是几种做法，不是几条都要做

    旧的 ``items`` 入口已删：它表达不了"分支"，而服务端把单组和 plans 包成同一个形状
    之后，两条入口只是多一处判错的地方。传 items 直接报错，让模型改成 plans —— 静默
    当 1 组会把"漏写分支"这种错一直藏下去。

    为什么清单单独走这里、而不是让模型先 ask_user 再 add：用户的原话是
    「第一步的时候 todo 需要 ask 才生成，其他时候 ask_user 还是正常询问」。
    挂在 todo 上还有个好处 —— 填清单和定清单是同一个工具，模型不会漏掉一步。
    """
    # ★ 他已经在上一张卡上把这一轮的干法定死了（「✎ 写一句」写了「仅回复 /
    # 只改文档」，`_plan_intent` 认出来锁进 stage["intent"]）。这时候再弹一张卡，
    # 等于把他那句指令当成「清单没写清」—— 实测他会连说两三遍、卡一张接一张。
    # 所以直接打回，但仍照旧 append "todo:ask" 标记：闸门问的是「问过用户没有」，
    # 标记不打会让 finish_stage 的清单闸门判「还没把清单摆给用户勾」把流程锁死。
    #
    # 回 ok=True 而不是 False：这不是工具失败（他人确实答了），回 False 会让同一个
    # 指纹重试两次就吃 failure 刹车、整轮 0 字收场 —— 而他要的正是「别再问了，
    # 照我说的办」。
    _intent_locked = ""
    _st_now = ctx.get("stage")
    if isinstance(_st_now, dict):
        _intent_locked = str(_st_now.get("intent") or "")
    if _intent_locked:
        bucket = ctx.get("stage_tools")
        if not isinstance(bucket, list):
            bucket = ctx["stage_tools"] = []
        if "todo:ask" not in bucket:
            bucket.append("todo:ask")
        _what = "只改文档" if _intent_locked == "doc" else "仅回复（只给结论）"
        return {"ok": True,
                "summary": "用户已把干法定为%s，不要再弹卡" % _what,
                "content": ("用户已经用「✎ 写一句」把这一轮的干法定为「%s」，"
                            "不会再回答清单卡：**不要再调 todo(action=\"ask\")**，"
                            "也不要重列清单。\n"
                            "照他说的办，干完直接交棒，next 填 %s。"
                            % (_what, _intent_locked))}
    # 删掉 items 入口之后，模型手里还留着旧习惯（老版本 tools.json 写过「没分支就给
    # items」）。静默当 1 组会把"漏写分支"一直藏下去，所以直接退回去教它改成 plans。
    if args.get("items"):
        raise agent_tools.ToolError(
            'action=ask 现在只收 plans：把这一轮要做的清单写成一套，'
            '形如 plans=[{"title": "本轮清单", "items": ["..."]}]；'
            'items 只在 add / update 里用（新增 / 修改条目）')
    plans = _todo_plans(args.get("plans"))
    # 几套做法是**互斥**的：卡上只能选中一组、提交那组勾中的条目。这份 options
    # 只用于「超时兜底 / 非网页通道」和服务端自己的记录，所以按**第一组**的条目给
    # —— 超时文案里会说清用的是哪一组。前端的勾选身份由 pdPickOf 按「组号 + 条目」
    # 自己算，不读这份 options，所以这里取哪一组都不影响卡上怎么画。
    cands = _todo_cands(plans[0]["items"])
    agent_log.record(
        "todo.ask", "plans=%d cands=%d key=%s" % (len(plans), len(cands), str(key or "")[:16]),
        base=str(ctx.get("workspace") or ""))
    question = str(args.get("question") or "").strip() or (
        "先点一套方案（点组标题），再取消这套里不要的，也可以「✎ 写一句」说怎么改："
        if len(plans) > 1
        else "这一轮就按这几条做，勾选确认（不要的可以取消，也可以「✎ 写一句」补一条）：")
    # 1 套也弹卡：清单要人看过、勾过才算定下 —— 「他这次想按哪几条干」不能由模型替他答
    # （单套时报过现场：模型替人点了确认，回过头才发现清单里多了一条他不想要的）。
    try:
        chosen, how, said = _ask_todo_pick(ctx, question, cands, plans)
    except agent_tools.ToolError as e:
        # 弹卡这条路自己坏了（不是没身份 —— 那个走 how == "no_ui" 的返回值）。
        # 当没界面处理，下面会按套数决定兜底还是交回模型用文字问。
        chosen, how, said = None, "弹卡失败：%s" % e, ""
    if how == "no_ui" and len(plans) <= 1:
        # 1 套本来就没有分支可挑，无界面时按这一组定下；2-4 套得人自己挑，
        # 仍退回去让他用文字列清楚 —— 替他选一套正是这次要修掉的行为。
        chosen, how = cands[:], "没有界面可弹卡，按这一组定下"
    if said:
        # ai: 人「✎ 写一句」有两种意思，以前只认「改清单」那一种，于是「仅回复」
        # 「只更新文档」这类指令被当成「清单没写清」，模型越问越久（用户连说两遍
        # 仅回复，照样被推回去重列）。现在两种都交回模型分辨：
        #   · 改清单 —— 照原话重列一整份，再弹一张新卡，勾中才算数（次数不限）
        #   · 改做法 —— 那是换个干法的指令，照办即可，不要重列
        # ok 由 False 改 True：人是真回答了，工具没失败。以前回 False 会让同一个指纹
        # 重列两次就吃 failure 刹车（agent_llm `_blocked_result`），越问越死。
        # 标记照打：闸门问的是「问过用户没有」，清单定没定由 todo 文件决定。以前这里
        # 清标记 = 把「清单没定」编码成「没问过」，于是 next=doc 被闸门打回「还没把
        # 清单摆给用户勾」，模型只能再弹卡。
        # ★ 他这句如果是在改**干法**（仅回复 / 只改文档），顺手锁进本步的 stage：
        # 以前只把它写进工具结果里劝模型，模型也确实分辨对了，可交棒时照样填
        # apply —— 因为 next 是它自填的，没有一处代码认用户这句话。
        # 锁在 stage 上而不是 ctx 顶层：阶段推进时 stage 整体重建
        # （web_agent 进阶段处），下一段路天然清掉，不会串到下一轮。
        _intent = _plan_intent(said)
        _st_cur = ctx.get("stage")
        if _intent and isinstance(_st_cur, dict):
            _st_cur["intent"] = _intent
            print("[flow] 用户在清单卡上把干法定为 %s：%s"
                  % (_intent, said[:40]))
        _lock_note = ""
        if _intent:
            _lock_note = ("（框架已把这一轮的出口锁成 %s：交棒时 next 填 %s，"
                          "填别的会被覆盖；清单这次不需要定。）\n"
                          % ("只改文档" if _intent == "doc" else "仅回复（只给结论）",
                             _intent))
        bucket = ctx.get("stage_tools")
        if not isinstance(bucket, list):
            bucket = ctx["stage_tools"] = []
        if "todo:ask" not in bucket:
            bucket.append("todo:ask")
        return {"ok": True,
                "summary": "用户写了：「%s」" % said[:40],
                "content": (_lock_note + "用户没有勾选，而是写了一句：「%s」。\n"
                            "先分辨他这句是哪种意思，再决定做哪件：\n"
                            "1) 在改这份清单（增删条目、换方向）→ 按他这句话**重新列一整份"
                            "清单**，再调 todo(action=\"ask\", plans=[...]) 摆一张新卡；"
                            "不要用 add/update 在旧清单上补，也不要自己替他定下来。\n"
                            "2) 在改这次的干法（仅回复 / 只更新文档 / 停手 / 别动文件）→ "
                            "那不是清单，**不要再弹卡、不要重列**，就按他说的办：只回复就"
                            "直接把结论写出来、交棒用 next=deliver；只改文档就走 doc。\n"
                            "两种情况下清单都还没定：要么他自己勾出来，要么这次没有清单。"
                            % said)}
    if chosen is None:
        if how == "no_ui":
            # 多套方案又弹不出卡：不改计划、不替他选，改成正文一条条问。
            return {"ok": False,
                    "summary": "弹不出卡片（没有会话身份），改用文字列清单",
                    "content": ("这张会话没有可弹卡的界面（ctx 里没有 session_id），"
                                "卡片登记不了，重试 todo(action=\"ask\") 也只会再失败一次。"
                                "不要替他定下来：把这几套方案在正文里列清楚"
                                "（每套标题 + 条目一条一行），请他回一句话或一个套号。")}
        return {"ok": False, "summary": "清单没有定下来",
                "content": "用户%s。清单还没有定：不要替他定，也不要继续动手 —— "
                           "把当前进展说清楚，停下等他回话。" % how}
    items = agent_todo.normalize([{"text": x, "status": "pending"} for x in chosen])
    saved = _todo_write(items, key, ai_dir, mkey)
    # 闸门核对用：finish_stage 只认这个标记，不认「清单里有条目」——
    # 条目可能是上一轮留下的，标记只在本阶段被清零（web_agent 进阶段重建 list）。
    bucket = ctx.get("stage_tools")
    if not isinstance(bucket, list):
        bucket = ctx["stage_tools"] = []
    bucket.append("todo:ask")
    res = _todo_result(items, saved)
    res["summary"] = "用户定了清单：" + "、".join(chosen)
    res["content"] = ("用户%s：%s。就按这几条继续，不要再问一遍；"
                      "动手前先 todo(action=get) 看一遍，做完一条勾一条。"
                      % (how, "、".join(chosen)))
    res["data"].update({"question": question, "options": cands,
                        "value": chosen, "kind": "todo", "plans": plans})
    return res

def _t_remind(args: dict, ctx: dict) -> dict:
    """打卡提醒的增删查（走 agent_remind，数据落在 ai_dir/remind.json）。

    为什么必须有这个 handler：schema 里一直挂着 `remind`，但没有对应实现，
    模型一旦调用就报「没有这个工具」。这种"清单里有、实现没有"的工具比
    不加更糟 —— 模型会反复试、反复失败，最后编个理由告诉你做不到。
    """
    action = str(args.get("action") or "list").lower()
    ai_dir = ctx.get("ai_dir") or ""
    if not ai_dir:
        raise agent_tools.ToolError("当前上下文没有 ai_dir，无法读写提醒清单")

    entries = agent_remind.load_entries(ai_dir)

    if action == "list":
        if not entries:
            return {"ok": True, "summary": "没有提醒",
                    "content": "当前没有任何打卡提醒。",
                    "data": {"total": 0, "entries": []}}
        lines = [f"- [{e['id']}] {agent_remind.describe(e)}" for e in entries]
        return {"ok": True, "summary": f"{len(entries)} 条提醒",
                "content": "当前提醒：\n" + "\n".join(lines),
                "data": {"total": len(entries), "entries": entries}}

    if action == "add":
        hhmm = agent_remind.parse_time(args.get("time") or "")
        if not hhmm:
            raise agent_tools.ToolError(
                f"时间格式不对：{args.get('time')!r}（要 HH:MM，如 08:28）")
        text = str(args.get("text") or "").strip()
        if not text:
            raise agent_tools.ToolError("text 不能为空")
        entry = {
            "id": uuid.uuid4().hex[:8],
            "time": "%02d:%02d" % hhmm,
            "days": agent_remind.normalize_days(args.get("days")),
            "text": text,
            "enabled": True,
        }
        entries.append(entry)
        agent_remind.save_entries(ai_dir, entries)
        return {"ok": True, "summary": f"已加 {entry['time']} 的提醒",
                "content": f"已添加：{agent_remind.describe(entry)}\n"
                           f"（id={entry['id']}）",
                "data": {"entry": entry, "total": len(entries)}}

    if action == "remove":
        rid = str(args.get("id") or "").strip()
        if not rid:
            raise agent_tools.ToolError("remove 需要给出 id（先用 action=list 看）")
        kept = [e for e in entries if e["id"] != rid]
        if len(kept) == len(entries):
            raise agent_tools.ToolError(
                "没找到 id 为 %s 的提醒（先 action=list 看现有 id：%s）"
                % (rid, "、".join(e["id"] for e in entries) or "（一条都没有）"))
        agent_remind.save_entries(ai_dir, kept)
        return {"ok": True, "summary": f"已删除 {rid}",
                "content": f"已删除 id={rid} 的提醒，还剩 {len(kept)} 条。",
                "data": {"total": len(kept)}}

    if action == "preview":
        send = ctx.get("send_fn")
        if not callable(send):
            raise agent_tools.ToolError("当前上下文不能发微信，无法试发")
        text = str(args.get("text") or "").strip()
        if not text:
            raise agent_tools.ToolError("preview 需要给出 text")
        try:
            send(text)
        except Exception as e:
            raise agent_tools.ToolError(f"发送失败：{e}")
        return {"ok": True, "summary": "已试发",
                "content": f"已把这条消息发到微信：{text[:80]}"}

    raise agent_tools.ToolError(
        f"不认识的 action：{action}（只能是 list/add/remove/preview）")

def _t_check_files(args: dict, ctx: dict) -> dict:
    """按后缀逐个校验改动过的文件（交付前自查用）。

    为什么给 roots：传入的相对路径要按当前工作区的 fs_roots 解析，
    和 read_file / edit_file 走同一套守卫 —— 不能让这个工具成为
    "任意路径探测文件存不存在"的口子。

    paths 只给一个字符串也认（模型经常这么传）。
    """
    paths = args.get("paths") or args.get("files") or []
    if isinstance(paths, str):
        paths = [paths]
    if not paths:
        raise agent_tools.ToolError(
            '缺少 paths（需要 {"paths": ["src/a.py", "app/build.gradle"]}）')
    roots = ctx.get("roots") or []
    return agent_tools.check_files(paths, roots=roots)

#: 一次最多回几条：这是「我以前记过吗」的确认，不是检索 —— 三条原文已经能
#: 占满上下文，再多会把真正要用的挤掉。要看全用 search_text。
MEMORY_SEARCH_MAX = 3

#: 标签名本身。`[memory_search]` 是无结果的短句；有命中时每条前面挂
#: `[memory_search:i/n]`，所以序号那半边要拼在这里（见 _t_memory_search）
MEMORY_SEARCH_TAG = "memory_search"

#: 认的后缀：历史数据根里值得回看的就是笔记（md）、工具输出（json / log）、纯文本
MEMORY_SEARCH_GLOBS = ["*.md", "*.json", "*.log", "*.txt"]

#: 跳过的目录：屏幕截图、上传附件、备份都挂在这几个名字下，又大又跟「记过什么」无关
MEMORY_SEARCH_SKIPS = ["adb_screen", "win_screen", "uploads", "backup", "bak"]

#: 过程流水（会话正文 / 每轮改盘 diff / 运行日志）：每轮都在重写，按文件 mtime
#: 倒序取前 3 条时必然霸榜 —— 搜「落盘」，回的 3 条全是本会话刚写的记录，
#: 「记过什么」被自己的流水挤空了。所以默认排掉，`include_sessions=true` 才给。
#:
#: 只在这里排、**不动 `SKIP_DIRS`**：那张表管的是 search_text 的目录剪枝，
#: 而 search_text 必须还能回看会话正文与日志（排查就靠它）。
#:
#: `sessions` 写两条是因为两套引擎的 `*` 口径不同：rg 的 `*` 不跨 `/`，要 `**/`
#: 才跨；fnmatch（没装 rg 的兜底路）的 `*` 跨 `/`，但 `**/sessions/**` 又要求
#: sessions 前还有一段。只留任一条都会漏掉「直接躺在 sessions/ 下的 <会话>.json」
#: 这个最常见的位置（实测 rg 用 `*/sessions/*.json` 命中 0）。
#: `agent.log` 两边都按文件名匹配，一条就够。
#: 别把 `sessions` 整个目录排掉：只排它的 json 正文就够，整目录排会把人工放进去的
#: md 一起藏了。旧注释说的 `sessions/history/*.md` 核对过数据根：0 处（代码也不往
#: 那儿写），下面 `**/history/*.md` 命中的全是压缩底稿。
#:
#: 压缩底稿（`archive/compact/<会话>-<时间>.md`，路径见 agent_llm.compact_archive_dir）
#: 也在这里排：它是被判给摘要的模型消息碎片，不是会话记录、更不是笔记 ——
#: 每压一轮重写一遍、mtime 恒最新，一样会把「记过什么」挤空。要完整流水去搜
#: `sessions/` 与 `edits/`，那两份才是全程。
#: 它同样写两条：`**/archive/**` 管 rg 的文件命中，裸名 `archive` 管 Python 兜底
#: 路的目录剪枝 —— `_walk_search` 只把**目录名**交给 `_match_any` 比，
#: 带 `/` 的模式匹配不上目录名。
#: `**/history/*.md` 兜的是早期落点：底稿一度写在 `<ai_dir>/history/` 下
#: （现存 history\ai\history\20261214-130128-s19.md 就是那种）。这里用 `**/`
#: 而不是 `*/`：rg 那侧的路径带 `./` 前缀，单个 `*` 不跨 `/` 就命中不了
#: （同 `*/sessions/*.json` 实测命中 0 的原因），而 fnmatch 的 `*` 跨 `/`，
#: 一条同时管两条路。只匹配「直接躺在 history/ 下的 md」，`ai/md/*.md` 是笔记，照搜。
MEMORY_SEARCH_FLOW_GLOBS = ["**/sessions/**/*.json", "*/sessions/*.json",
                            "**/edits/**", "agent.log",
                            "**/archive/**", "archive", "**/history/*.md"]

#: 扫描额度（不是返回额度）：结果要按文件 mtime 倒序才准，扫到 limit 就停的话
#: 拿到的是「谁先被扫到」。实测数据根 4.5GB / 38977 文件全扫约 0.3s、命中行峰值
#: 不到 900，2000 够用又不至于把结果留在内存里。
MEMORY_SEARCH_SCAN = 2000


def _history_hit_line(line: str, root: str) -> str:
    """把搜索器的 `<绝对路径>:<行号>: <内容>` 改写成 `history/<工作区>/<相对路径>:<行号>: <内容>`。

    绝对路径又长又是本机的，模型抄不进 read_file 的入参；换成相对数据根的前缀，
    换个工作区、换台机器都还认得出来是哪个文件。Windows 盘符里也有冒号，
    所以从右边找": "和":<数字>"来拆，不能按第一个冒号切。
    """
    head, body = line, ""
    cut = line.rfind(": ")
    if cut > 0:
        head, body = line[:cut], line[cut + 2:]
    no = ""
    m = re.match(r"^(.*):(\d+)$", head)
    if m:
        head, no = m.group(1), m.group(2)
    try:
        rel = os.path.relpath(head, root).replace(os.sep, "/")
    except ValueError:                  # 不同盘符：relpath 抛 ValueError，原样留着
        rel = head
    out = "history/" + rel + (":" + no if no else "")
    return out + (": " + body if body else "")


def _hit_file_mtime(path: str, cache: dict) -> float:
    """文件 mtime，一次搜索里每个文件只 stat 一次；stat 失败当最旧（排最后）。"""
    if path not in cache:
        try:
            cache[path] = os.path.getmtime(path)
        except OSError:
            cache[path] = 0.0
    return cache[path]


def _newest_hits(hits: list, limit: int) -> tuple:
    """按「文件 mtime 倒序、同文件行号升序」取前 limit 条，返回 ``(行, 总命中数)``。

    搜索器吐的是目录遍历序：额度一到就停，命中谁完全看磁盘上哪个目录先被读到。
    所以扫描额度放大到 `MEMORY_SEARCH_SCAN` 扫完整根，排序在这里做 —— 回的是
    「最近改过的文件里先说的事」，而不是「碰巧排在前面的事」。

    上下文行（`-` 分隔）丢掉：本工具传的 ctx_lines=0，真出现也是同文件的邻近行，
    混进排序只会把三条额度占掉。
    """
    rows, cache = [], {}
    for ln in hits:
        m = _RG_LINE_RE.match(ln)
        if not m or m.group(2) == "-":
            continue
        path = m.group(1)
        rows.append((-_hit_file_mtime(path, cache), path, int(m.group(3)), ln))
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    return [r[3] for r in rows[:limit]], len(rows)


def _t_memory_search(args: dict, ctx: dict) -> dict:
    """按关键词在所有工作区的历史数据根 `history/` 里搜，回最近改动的至多 3 条。

    记忆、笔记（md）、工具输出（json / log / txt）都落在
    `history/<工作区名>/` 下，所以「这件事我以前记过 / 查过吗」问这里。
    结果按**文件修改时间倒序**：最新写的排最前，用来回答「最近怎么样」比
    命中密度更靠得住（见 `_newest_hits`）。每条给成
    `[memory_search:i/n] history/<工作区名>/<相对路径>:<行号>: <原文>`，能直接
    拿去 read_file；`n` 是这套关键词在数据根里的总命中处数，所以 `1/121` 一眼
    能看出「只回了最新的一条、剩下 120 处没看」。
    关键词要具体（命令名 / 路径 / 报错片段）：拿「怎么」这种词在整个数据根上扫，
    60 秒配额扫不完，那就一条都拿不回来。

    默认**不搜过程流水**（会话正文 `sessions/**/*.json`、每轮改盘 diff
    `edits/`、运行日志 `agent.log`、压缩底稿 `archive/compact/*.md`，见
    `MEMORY_SEARCH_FLOW_GLOBS`）：这几样每轮都在重写，按 mtime 倒序必然霸榜，
    等于把「记过什么」挤空。要连它们一起搜，传 `include_sessions=True`。
    压缩底稿尤其别当笔记用：它只是被判给摘要的消息碎片，原文在 `sessions/`。
    """
    kw = str(args.get("keyword") or args.get("query") or "").strip()
    if not kw:
        raise agent_tools.ToolError("缺少 keyword（要在历史里找什么）")
    try:
        limit = int(args.get("limit") or MEMORY_SEARCH_MAX)
    except (TypeError, ValueError):
        limit = MEMORY_SEARCH_MAX
    limit = max(1, min(MEMORY_SEARCH_MAX, limit))
    # 过程流水默认排掉（原因见 MEMORY_SEARCH_FLOW_GLOBS）；显式要才给
    include_flow = bool(args.get("include_sessions"))
    excludes = list(MEMORY_SEARCH_SKIPS)
    if not include_flow:
        excludes += MEMORY_SEARCH_FLOW_GLOBS

    root = wshome.HISTORY_DIR
    if not os.path.isdir(root):
        return {"ok": True,
                "content": "历史数据根还不存在：%s（还没有工作区落过数据）。" % root,
                "data": {"keyword": kw, "total": 0, "error": "root_missing"}}
    # 停止探针和 search_text 一样要接：数据根有几十万文件，点了停止得真停
    stop_ok = (ctx or {}).get("should_cancel")
    # 扫描额度 ≠ 返回额度：给到 MEMORY_SEARCH_SCAN 才能扫完整根再按时间排
    scan = max(limit, MEMORY_SEARCH_SCAN)
    try:
        rg_res = _rg_search(kw, root, scan, MEMORY_SEARCH_GLOBS,
                            excludes, False, 0, True,
                            should_cancel=stop_ok)
        if rg_res is None:                  # 没装 rg / 跑挂了 → 逐行扫的兜底
            hits, _matched, _nf, truncated, _to, _ab = _walk_search(
                kw, root, scan, MEMORY_SEARCH_GLOBS, excludes,
                False, 0, True, should_cancel=stop_ok)
        else:
            hits, _matched, truncated, _to, _ab = rg_res
    except agent_tools.ToolError as e:      # 超时：说清楚，别让模型当成「没记过」
        return {"ok": True,
                "content": "搜索没跑完：%s\n换成更具体的关键词（命令 / 路径 / "
                           "报错片段）再搜；或用 search_text，path 指到 %s 下"
                           "某个工作区目录收窄范围。" % (e, root),
                "data": {"keyword": kw, "total": 0, "error": "timeout"}}
    # 收集时每文件最多 100 行（见 _rg_search 的 --max-count），总量在排序后截
    picks, total = _newest_hits(hits, limit)
    # 跳过规则要写在正文里：模型看不见就不知道，会把「本会话刚写的流水被排掉了」
    # 读成「历史里没记过」，然后转头用 search_text 把同一件事再扫一遍
    skip_note = "" if include_flow else \
        "；会话正文 / 改盘记录 / 运行日志 / 压缩底稿已跳过，要这些传 " \
        "include_sessions=true"
    if not picks:
        return {"ok": True,
                "content": "history 里没有搜到「%s」（搜的是 %s 下所有工作区的 "
                           "md / json / log / txt%s）。" % (kw, root, skip_note),
                "data": {"keyword": kw, "total": 0, "shown": 0,
                         "include_sessions": include_flow}}
    # 每条前面挂序号 `[memory_search:i/n]`：i 是这一批里的第几条，n 是这套关键词
    # 在数据根里命中的总处数（不是回灌条数）。看到 [memory_search:1/121] 就知道
    # 拿到的是最新一条、还有 120 处没看，自己决定要不要换更具体的词 —— 光写「回了
    # 3 条」看不出总量，模型会以为已经看全了。扫描被额度截断时分母记 `n+`。
    denom = "%d%s" % (total, "+" if truncated else "")
    lines = ["[%s:%d/%s] %s" % (MEMORY_SEARCH_TAG, i, denom, _history_hit_line(ln, root))
             for i, ln in enumerate(picks, 1)]
    if total > limit or truncated:
        # 截断时 total 只是额度内的下界，别写成确定的「共 N 处」
        more = ("还命中 %d 处" % total) if total > limit else \
               ("至少命中 %d 处（扫描被额度截断）" % total)
        lines.append("…（按文件修改时间倒序取最新的 %d 条，这套关键词 %s："
                     "要更早的用 search_text，path 填 %s 下的某个工作区目录）"
                     % (limit, more, root))
    if not include_flow:
        # 命中时也要提一句：不然「流水被排掉」只体现在少的那些条数上，模型看
        # 到 3 条命中就以为这就是全部了
        lines.append("（会话正文 / 改盘记录 / 运行日志 / 压缩底稿已跳过；"
                     "要这些传 include_sessions=true）")
    return {"ok": True, "content": "\n".join(lines),
            "data": {"keyword": kw, "total": total, "shown": len(picks),
                     "include_sessions": include_flow}}


#: search_text 结果末尾那一块的标签：模型看到这行就知道下面是「历史里记过的」，不是代码
MEMORY_APPENDIX_TAG = "[" + MEMORY_SEARCH_TAG + "]"

#: 从正则里切字面量用的分隔：转义序列（\s / \d）和元字符都算分隔符
_REGEX_SPLIT_RE = re.compile(r"\\[A-Za-z]+|[\^$.|?*+()\[\]{}\\]")

#: 路径型 pattern 取文件名用
_PATH_SPLIT_RE = re.compile(r"[\\/]+")


def _memory_keyword(pat: str, use_regex: bool) -> str:
    """把 search_text 的 pattern 变成 memory_search 能用的字面量关键词。

    memory_search 按字面量搜（use_regex=False），正则整串塞进去必然 0 命中 ——
    拼出一句「history 里没记过」比不拼更误导。规则三条：
      - 路径（`D:\\x\\y.py`）：取文件名去后缀。历史里存的是「哪天改过哪个文件」，
        整条路径几乎不会原样出现；不这么处理会退化成搜盘符 `D:`。
      - 正则：抽出最长的一段字面量；等长取靠后的那段（正则里靠前的多是
        def / class 这类通用词）。
      - 字面量：原样用。
    抽不出够长的词就返回空串，调用方整块不拼。
    """
    p = str(pat or "").strip()
    if not p:
        return ""
    if not use_regex:
        if "\\" in p or "/" in p:
            base = _PATH_SPLIT_RE.split(p.strip("\\/"))[-1]
            stem = base.rsplit(".", 1)[0] if "." in base.lstrip(".") else base
            return stem if len(stem) >= 3 else ""
        if not _looks_regex(p):
            return p if len(p) >= 2 else ""
    parts = [s.strip() for s in _REGEX_SPLIT_RE.split(p) if len(s.strip()) >= 2]
    if not parts:
        return ""
    longest = max(len(s) for s in parts)
    return [s for s in parts if len(s) == longest][-1]


def _memory_appendix(pat: str, use_regex: bool, ctx: dict) -> str:
    """search_text 末尾追加的 `[memory_search]` 块（连前面的空行一起返回）。

    有命中时正文每行自带 `[memory_search:i/n]` 序号，这里只补两个换行、原样接上；
    数据根不存在 / 超时照实说一句；没命中只回一行短的 —— 「这个词 history 里没有」
    本身有用，模型不必再单独调一次 memory_search。
    """
    kw = _memory_keyword(pat, use_regex)
    if not kw:
        return ""
    try:
        # 故意不传 include_sessions：这块是 search_text 的附属信息，把当前会话
        # 正文塞回来，「历史上记过什么」就退化成流水复读
        r = _t_memory_search({"keyword": kw, "limit": MEMORY_SEARCH_MAX}, ctx)
    except agent_tools.ToolError:       # 空关键词之类：不拼，别弄脏搜索结果
        return ""
    d = r.get("data") or {}
    body = str(r.get("content") or "").strip()
    if d.get("total"):
        # 命中时正文每行已经带着 `[memory_search:i/n]` 序号，够说明来源和总量了；
        # 再来一行「记过 N 处」纯属重复，白占上下文，所以直接接正文
        return "\n\n" + body
    if d.get("error") == "timeout":
        return "\n\n%s %s" % (MEMORY_APPENDIX_TAG, body)
    if d.get("error"):
        return "\n\n%s 历史数据根还不可用，这次没查。" % MEMORY_APPENDIX_TAG
    return "\n\n%s history 里没有「%s」的记录。" % (MEMORY_APPENDIX_TAG, kw)


def _t_plugin_admin(args: dict, ctx: dict) -> dict:
    """插件管理：看列表 / 重载 / 禁用 / 启用。

    base_dir 从 ctx 拿：插件目录是 `src/plugins`（CODE_DIR），
    不是工作区 —— 跟 `web_agent` 启动时 load_plugins(CODE_DIR) 保持一致。
    """
    action = str(args.get("action") or "list").lower()
    base = str(ctx.get("code_dir") or "")

    if action == "list":
        items = agent_plugins.list_plugins()
        errs = agent_plugins.load_errors()
        lines = []
        for it in items:
            state = "（已禁用）" if it.get("disabled") else ""
            lines.append("- %s%s：%s" % (it["name"], state,
                                        it.get("description") or "（无说明）"))
        if not items:
            lines.append("（没有任何插件）")
        if errs:
            lines.append("")
            lines.append("加载失败：")
            lines += ["- %s：%s" % (e["file"], e["error"]) for e in errs]
        return {"ok": True, "summary": "%d 个插件" % len(items),
                "content": "插件清单：\n" + "\n".join(lines),
                "data": {"plugins": items, "errors": errs}}

    if action == "reload":
        info = agent_plugins.reload_plugins(base)
        return {"ok": True,
                "summary": "已重载 %d 个插件" % len(info["plugins"]),
                "content": "重载完成。已加载：%s\n已禁用：%s"
                           % ("、".join(info["plugins"]) or "（无）",
                              "、".join(info["skipped"]) or "（无）"),
                "data": info}

    if action in ("disable", "enable"):
        name = str(args.get("name") or "").strip()
        if not name:
            raise agent_tools.ToolError(f"{action} 需要给出 name（插件文件夹名）")
        r = agent_plugins.set_enabled(name, action == "enable", base)
        if not r.get("ok"):
            raise agent_tools.ToolError(
                (r.get("error") or "操作失败")
                + "（先用 action=list 看插件文件夹名拼对没）")
        verb = "启用" if action == "enable" else "禁用"
        return {"ok": True, "summary": "已%s %s" % (verb, name),
                "content": "已%s %s，当前生效插件：%s"
                           % (verb, name, "、".join(r["plugins"]) or "（无）"),
                "data": r}

    raise agent_tools.ToolError(
        "不认识的 action：%s（只能是 list/reload/enable/disable）" % action)

def _profiles_of_host(url: str, cfg: dict) -> list:
    """返回 login_url 与 url 同 host:port 的 fetch_profiles 名字，按配置顺序。

    为什么按 host 反查：报错里只写 `login_profile="名字"`，模型不知道本机
    配过哪几个名字，只能猜一个再失败一次。这个函数的输出就是要补进报错里
    的那几个候选名。
    """
    try:
        u = urllib.parse.urlparse(str(url or ""))
        host = (u.hostname or "").lower()
        port = u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        return []
    if not host:
        return []
    profs = (cfg or {}).get("fetch_profiles") or {}
    if not isinstance(profs, dict):
        return []
    out = []
    for name, prof in profs.items():
        if not isinstance(prof, dict):
            continue
        try:
            p = urllib.parse.urlparse(str(prof.get("login_url") or ""))
            pport = p.port or (443 if p.scheme == "https" else 80)
        except ValueError:
            continue
        if (p.hostname or "").lower() == host and pport == port:
            out.append(str(name))
    return out

def _login_profile_hint(url: str, cfg: dict) -> str:
    """撞登录页时前置一句「本机已配哪个 profile」，一个都没配就返回空串。"""
    names = _profiles_of_host(url, cfg)
    if not names:
        return "【本机没配这个站点的 profile】要自动登录得先让用户在 " \
               "agent_config.json 的 fetch_profiles 加一条。\n"
    if len(names) == 1:
        pick = '重试直接带 login_profile="%s"' % names[0]
    else:
        pick = ("重试时挑一个带上 login_profile（按目标站点选）：%s"
                % " / ".join('"%s"' % n for n in names))
    return "【本机已配 profile】%s。\n" % pick

def _save_web_text(ctx: dict, url: str, text: str) -> str:
    """把抓回来的正文落到 `<工作区数据目录>/temp/web/<host>-<时间戳>.txt`，返回绝对路径。

    为什么落数据根的 `temp/web`：全工作区的"可重建数据"都归在那儿（`plugins/_shared/wsdata.py`
    的约定），在仓库外面，删了不心疼，也不会污染工作区。

    没有工作区、或正文为空时返回空串 —— 调用方按"没落盘"退回普通回灌。
    """
    ws = str((ctx or {}).get("workspace") or "").strip()
    if not ws or not text:
        return ""
    import time as _time
    m = re.match(r"^https?://([^/?#]+)", url or "", re.I)
    host = re.sub(r"[^0-9A-Za-z._-]+", "_", (m.group(1) if m else ""))[:60] or "page"
    # `ssh://…` 是协议串，直接 join 会在应用根下造出 `ssh:/user@host:22/…` 的残骸
    # 目录；换名 + 落到 history/<名> 都由 wshome 负责
    d = wshome.spot(ws, "temp", "web")
    try:
        os.makedirs(d, exist_ok=True)
        base = os.path.join(d, "%s-%s" % (host, _time.strftime("%Y%m%d-%H%M%S")))
        path, i = base + ".txt", 1
        while os.path.exists(path):     # 同一秒抓同一站，别互相覆盖
            i += 1
            path = "%s-%d.txt" % (base, i)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    except Exception:      # noqa: BLE001  落盘失败不该让整次抓取变成失败
        # 正文已经拿到了：写不了盘就退回"全文回灌"，把最后 12000 字给模型，
        # 比整次报错、一个字都拿不到要好。
        return ""
    return path

def _t_fetch_url(args: dict, ctx: dict) -> dict:
    """联网取一个网页的正文（只 GET + 剥标签，实现在 agent_web）。

    以前这个能力只挂在**微信助理**身上（agent_profile 里那份工具表），
    网页端的智能体根本没有 fetch_url —— 被问到"能联网吗"只能答不能。
    两边共用同一份实现：默认不碰文件系统、跑不了命令，最坏是取回一堆文本；
    只有显式 `save=true` 时写一个文件到 `<工作区>/.ai/temp/web/`（长文落盘，
    回灌只给预览），写不进去就退回全文回灌。

    登录态靠调用方**显式**给 cookie / headers —— 工具层不读浏览器凭据、
    凭据本身也不写盘，所以带这两样时必须直连，不能走 DeepSeek 官方 fetch
    （那份请求从对面发出，Cookie 带不过去，只会抓回一个未登录页）。

    内网站点（Redmine 这类）没法让模型手传账号密码：那会把凭据写进 tool
    参数、trace、报错和会话历史。所以改传 ``login_profile`` —— 一个名字，
    真凭据留在 agent_config.json 的 fetch_profiles 里，由 agent_web 自己去
    走表单登录。带 profile 的请求同样必须本地发。
    """
    url = str(args.get("url") or args.get("link") or args.get("href") or "").strip()
    if not url:
        raise agent_tools.ToolError('缺少 url（需要 {"url": "https://..."}）')
    if not re.match(r"^https?://", url, re.I):
        raise agent_tools.ToolError("只支持 http/https 地址：%s" % url)

    cookie = args.get("cookie")
    headers = args.get("headers")
    if isinstance(headers, str):
        # 模型有时把 headers 写成一整串 "K: V\nK2: V2"，顺手拆成字典，
        # 免得它为了传一个 Referer 还要拼 JSON。
        parsed = {}
        for line in headers.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip():
                    parsed[k.strip()] = v.strip()
        headers = parsed
    if not isinstance(headers, dict):
        headers = {}

    def _num(key: str) -> int:
        try:
            return int(args.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    kw = {}
    if _num("max_text") > 0:
        kw["max_text"] = _num("max_text")
    if _num("timeout") > 0:
        kw["timeout"] = _num("timeout")
    grep = str(args.get("grep") or "").strip()
    if grep:
        kw["grep"] = grep
    render = args.get("render")
    if isinstance(render, str):
        render = render.strip().lower() in ("1", "true", "yes", "y", "on")
    else:
        render = bool(render)
    if render:
        kw["render"] = True
    save = args.get("save")
    if isinstance(save, str):
        save = save.strip().lower() in ("1", "true", "yes", "y", "on")
    else:
        save = bool(save)

    cfg = (ctx or {}).get("cfg") or {}
    login = None
    prof_name = str(args.get("login_profile") or "").strip()
    if not prof_name:
        # 模型把 login_profile 传成空串是常事（注意力全在那条长 url 上，
        # 实测 gu 的会话就是这样：同一站点前两次带了名字，第三次漏了）。
        # 配置里若只有一个 profile 的 host:port 跟目标一致，意图就没有歧义，
        # 直接带上 —— 省掉「撞登录页 → 读报错 → 再重试」一整轮。
        # 多个候选时不猜：那说明确实分不清该用哪个，留给模型/用户选。
        cand = _profiles_of_host(url, cfg)
        if len(cand) == 1:
            prof_name = cand[0]
    if prof_name:
        # 只认配置里的名字：凭据不进 tool 参数，就不会出现在 trace / 报错 /
        # 会话历史里。取不到时只回这个名字，不把其它 profile 名列出来。
        profs = cfg.get("fetch_profiles") or {}
        prof = profs.get(prof_name) if isinstance(profs, dict) else None
        if not isinstance(prof, dict):
            raise agent_tools.ToolError(
                "agent_config.json 里没有 fetch_profiles.%s（需要 login_url / "
                "username / password）" % prof_name)
        login = dict(prof)
        login["name"] = prof_name
    try:
        import agent_web
        if save:
            # 落盘要的是**全文**：grep 会让 fetch 先筛一遍，落下去就成了片段。
            # 所以 save 时把 grep 从 fetch 参数里摘掉、max_text 抬到上限，
            # 过滤改在落盘之后本地做，只影响回灌给模型的那段预览。
            kw.pop("grep", None)
            kw["max_text"] = agent_web.MAX_TEXT_CAP
        if render or login:
            # 渲染只能本地做（官方 fetch 不跑 JS）；带登录态的也必须本地发 ——
            # 官方那份请求从对面发出，Cookie 带不过去，只会抓回一个未登录页。
            out = agent_web.fetch(url, cookie=cookie, headers=headers,
                                  login=login, **kw)
        elif cookie or headers:
            out = agent_web.fetch(url, cookie=cookie, headers=headers, **kw)
        elif str(cfg.get("search_api_key") or "").strip():
            # 配了 DeepSeek 官方 key 就走官方 Fetch：返回的是清洗好的 Markdown，
            # 不会吃反爬。失败（403/404/余额不足）再退回本地抓取 —— 两条路
            # 至少有一条能通，别让模型以为"这个网页打不开"。
            out = agent_web.fetch_api(url, cfg, max_text=kw.get("max_text"))
            if not out.get("ok"):
                out = agent_web.fetch(url, **kw)
            elif grep:
                # 官方接口不收 grep（参数传不过去），拿回 Markdown 后本地筛。
                # 不筛的话模型以为过滤了，实际拿到的是全文前 N 字。
                body, hits = agent_web.grep_text(str(out.get("text") or ""), grep)
                out["text"] = out["content"] = body
                out["chars"] = len(body)
                out["note"] = (("已按「%s」过滤（官方 fetch）：命中 %d 行"
                                % (grep, hits)) if hits else
                               ("「%s」在这个页面里一处都没命中，以下是原文" % grep))
        else:
            out = agent_web.fetch(url, **kw)
    except Exception as e:
        raise agent_tools.ToolError(
            "抓取失败：%s: %s（先确认这个 URL 在浏览器里能直接打开；要登录态的"
            "站点看本机有没有配 login_profile；超时就改小 max_text 或加 render）"
            % (type(e).__name__, e))
    if not isinstance(out, dict):
        return {"ok": True, "summary": "已抓取", "content": str(out)[:12000]}
    if not out.get("ok"):
        msg = str(out.get("error") or "抓取失败")
        # 只有像登录页的失败才补 profile 名：404 / 连不上补上去是噪音，
        # 反倒让人以为"配个 profile 就能打开"。
        if "登录" in msg or "拦截" in msg or "验证" in msg:
            msg = _login_profile_hint(str(out.get("url") or url), cfg) + msg
        raise agent_tools.ToolError(msg)

    text = str(out.get("text") or "")
    title = str(out.get("title") or "")
    status = out.get("status")
    note = str(out.get("note") or "")
    # render 走的是无头浏览器，没有 HTTP 状态码（status 是 None）—— 别印出 "HTTP 0"
    http = ("（HTTP %s）" % status) if status else ""
    if title:
        head = "%s%s\n" % (title, http)
    else:
        head = ("HTTP %s\n" % status) if status else ""

    if save and text:
        # 落盘模式：全文留在磁盘，回灌只给「路径 + 前 30 行预览」。
        # 一份 6 万字的页面全塞进历史，之后每一轮都要跟着重发一遍，纯亏。
        saved_path = _save_web_text(ctx, str(out.get("url") or url), text)
        if saved_path:
            if grep:
                body, hits = agent_web.grep_text(text, grep)
                lead = (("按「%s」预筛：命中 %d 行（只用于下面这段预览）" % (grep, hits))
                        if hits else ("「%s」一处都没命中，下面是原文开头" % grep))
            else:
                body, lead = text, ""
            preview = "\n".join(body.splitlines()[:30])
            if len(preview) > 4000:
                preview = preview[:4000] + "…"
            lines = text.count("\n") + 1
            content = (head
                       + "全文已落盘：%s\n（原文 %d 字 / %d 行；下面只是前 30 行预览，"
                         "要看别处用 read_file 配 offset/limit 分段读）"
                         % (saved_path, len(text), lines))
            if lead:
                content += "\n[%s]" % lead
            content += "\n\n" + preview
            if note:
                content += "\n\n[%s]" % note
            return {
                "ok": True,
                "summary": ("%s 全文 %d 字已落盘，只回灌了预览"
                            % (title or url, len(text))),
                "content": content,
                "data": {"url": out.get("url") or url, "status": status,
                         "title": title, "chars": out.get("chars"),
                         "total_chars": out.get("total_chars"),
                         "saved_path": saved_path, "saved_lines": lines},
            }
        note = (note + "；" if note else "") + \
               "save=true 但没落盘（没有工作区或写盘失败），这次仍然是全文回灌"

    if not text:
        content = (head + "（抓到了页面但正文是空的 —— 多半需要 JS 渲染，"
                          "试试 render=true，或换个来源）")
    else:
        content = head + text
    if note:
        content += "\n\n[%s]" % note
    return {
        "ok": True,
        "summary": (title or url) + ((" HTTP %s" % status) if status else "")
                   + ("（%s）" % note if note else ""),
        "content": content,
        "data": {"url": out.get("url") or url, "status": status, "title": title,
                 "chars": out.get("chars"), "total_chars": out.get("total_chars")},
    }

# 工具表定义在文件前部，这里补一条：位置（末尾）不重要，模块加载完就在里面了。
TOOL_SCHEMAS.append({
    "type": "function",
    "function": {
        "name": "fetch_url",
        "description": "",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string",
                        "description": ""},
                "cookie": {
                    "type": "string",
                    "description": "需要登录态时显式传的 Cookie 整串（a=1; b=2）；"
                                   "也接受 {\"a\": \"1\"} 这种对象写法。"
                                   "工具不读浏览器凭据、不保存，传一次用一次。",
                },
                "login_profile": {
                    "type": "string",
                    "description": "内网站点要登录时，传 agent_config.json 里"
                                   "fetch_profiles 的**名字**（如 redmine_intra），"
                                   "工具自己去表单登录。只写名字，凭据在配置里，"
                                   "**不要在这里传账号密码**。配了 cookie 时以 cookie 为准。",
                },
                # 不写 "type": "object"：模型经常直接把 header 拼成一整串
                # "K: V\nK2: V2" 传过来，声明成 object 会被 provider 先在
                # 参数校验那步拒掉，跑不到下面的字符串兜底里。
                "headers": {
                    "description": "额外请求头，如 {\"Referer\": \"https://...\"}；"
                                   "对象或 \"K: V\" 换行串都行。只透传不加工。",
                },
                "grep": {
                    "type": "string",
                    "description": "只保留命中关键词的行（±2 行），多个词用 | 或空格"
                                   "分隔。长页面取某几段时用它，别指望截前 N 字。",
                },
                "max_text": {
                    "type": "integer",
                    "description": "正文最多返回多少字，默认 12000，上限 60000。",
                },
                "timeout": {
                    "type": "integer",
                    "description": "请求超时秒数，默认 15，范围 5~60。",
                },
                "render": {
                    "type": "boolean",
                    "description": "需要 JS 渲染的站点（知乎、微博、大部分后台 SPA）"
                                   "传 true：用本机无头 Chrome 把页面跑完再取正文。"
                                   "拿不到 HTTP 状态码，且带不了 cookie —— "
                                   "要登录态的页面仍然传 cookie、不要开 render。",
                },
                "save": {
                    "type": "boolean",
                    "description": "长页面（文档 / 列表 / 论坛帖）传 true：正文全文"
                                   "落盘到 <工作区数据目录>/temp/web/，回灌只给路径 + 前 30 行"
                                   "预览，省 token；之后按需用 read_file 配 offset/limit"
                                   "分段读。只查一两处关键词的话别用它，传 grep 更省。",
                },
            },
            "required": ["url", "cookie", "login_profile", "headers", "grep", "max_text", "timeout", "render", "save"],
        },
    },
})

def _t_web_search(args: dict, ctx: dict) -> dict:
    """用搜索引擎查资料（baidu / bing / google）。

    只返回「标题 / 链接 / 摘要」，正文让模型自己决定用 fetch_url 打开哪几条 ——
    把所有结果页都抓成正文既慢又烧 token。
    """
    q = str(args.get("query") or args.get("q") or "").strip()
    if not q:
        raise agent_tools.ToolError('缺少 query（需要 {"query": "关键词"}）')
    # 不传就交给 agent_web 的默认引擎（sogou）—— 这里别硬编码 baidu，
    # 桌面版百度基本必弹安全验证。
    engine = str(args.get("engine") or "").strip().lower()
    cfg = (ctx or {}).get("cfg") or {}
    limit = max(1, min(int(args.get("count") or 8), 20))
    try:
        import agent_web
        if str(cfg.get("search_api_key") or "").strip():
            # 官方 Search：结构化结果 + 搜索语法，且没有反爬风险（按次计费）。
            # 失败时退回抓取，别因为一次 402/429 就整个用不了。
            out = agent_web.search_api(q, limit, cfg)
            if not out.get("ok"):
                alt = agent_web.search(q, engine, limit)
                if alt.get("ok"):
                    out = alt
        else:
            out = agent_web.search(q, engine, limit)
    except Exception as e:
        raise agent_tools.ToolError(
            "搜索失败：%s: %s（网络到不了搜索引擎；本机直连得到的站点改用 "
            "fetch_url）" % (type(e).__name__, e))
    if not out.get("ok"):
        raise agent_tools.ToolError(
            str(out.get("error") or "搜索失败")
            + "（配了 search_api_key 的话先查 key 和额度；不配也能用内置引擎，"
              "本机能直连的站点直接用 fetch_url）")

    results = out.get("results") or []
    lines = []
    for i, it in enumerate(results, 1):
        lines.append("%d. %s\n   %s\n   %s"
                     % (i, it.get("title") or "", it.get("url") or "",
                        it.get("snippet") or ""))
    return {
        "ok": True,
        "summary": "「%s」找到 %d 条（%s）"
                   % (q, len(results), out.get("engine") or engine),
        "content": "\n".join(lines),
        "data": {"engine": out.get("engine"), "query": q, "results": results},
    }

TOOL_SCHEMAS.append({
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": ""},
                "engine": {"type": "string",
                           "enum": ["sogou", "so360", "baidu", "bing", "google"],
                           "description": ""},
                "count": {"type": "integer",
                          "minimum": 1, "maximum": 20,
                          "description": ""},
            },
            "required": ["query", "engine", "count"],
        },
    },
})

TOOL_SCHEMAS.append({
    "type": "function",
    "function": {
        "name": "check_files",
        "description": "",
        "parameters": {
            "type": "object",
            "properties": {
                "paths": {"type": "array",
                          "items": {"type": "string"},
                          "description": ""},
            },
            "required": ["paths"],
        },
    },
})

TOOL_SCHEMAS.append({
    "type": "function",
    "function": {
        "name": "memory_search",
        "description": "",
        "parameters": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": ""},
                "limit": {"type": "integer", "description": ""},
                "include_sessions": {"type": "boolean", "description": ""},
            },
            "required": ["keyword", "limit"],
        },
    },
})

TOOL_SCHEMAS.append({
    "type": "function",
    "function": {
        "name": "remote_fetch",
        "description": "",
        "parameters": {
            "type": "object",
            "properties": {
                "remote": {"type": "string", "description": ""},
                "local": {"type": "string", "description": ""},
                "recursive": {"type": "boolean", "description": ""},
                "pattern": {"type": "string", "description": ""},
                "overwrite": {"type": "boolean", "description": ""},
            },
            "required": ["remote", "local", "recursive", "pattern", "overwrite"],
        },
    },
})

TOOL_SCHEMAS.append({
    "type": "function",
    "function": {
        "name": "remote_push",
        "description": "",
        "parameters": {
            "type": "object",
            "properties": {
                "local": {"type": "string", "description": ""},
                "remote": {"type": "string", "description": ""},
                "recursive": {"type": "boolean", "description": ""},
                "pattern": {"type": "string", "description": ""},
                "overwrite": {"type": "boolean", "description": ""},
            },
            "required": ["local", "remote", "recursive", "pattern", "overwrite"],
        },
    },
})

TOOL_SCHEMAS.append({
    "type": "function",
    "function": {
        "name": "ask_user",
        "description": "",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": ""},
                # minItems 从 2 放宽到 1：只给一个 option 就成了「完成按钮」，
                # 用来让这一轮阻塞等人做完（见 _ask_options 的注释）。单个选项
                # 不许是确认 / 是非词，那道守卫在 _ASK_ONE_FORBIDDEN。
                "options": {"type": "array", "items": {"type": "string"},
                            "minItems": 1, "maxItems": 6,
                            "description": ""},
                "multi": {"type": "boolean", "description": ""},
                # 没有 timeout 参数：等多久不该由模型猜。固定 ASK_MAX_WAIT（2 小时），
                # 用户随时可以点选项、点停止结束等待，不需要模型来调短。
            },
            "required": ["question", "options", "multi"],
        },
    },
})

# ---------------------------------------------------------------------------
# 选择题（ask_user）：把选项推到界面上，等用户点一下，再把答案当工具结果交回模型
# ---------------------------------------------------------------------------
# 为什么要在工具里**真的阻塞**：模型的下一步完全取决于用户选了什么。走
# 「返回一句提示、让模型下一轮再问」那条路，等于每问一次就多烧一轮请求，而且
# 用户还没点，模型已经把这一轮跑完了 —— 只能靠用户再发一条消息把上下文接上，
# 体验上是两轮对话而不是一次确认。
#
# 通道限制：只有 Web 对话窗口（SSE）能弹卡片 —— ctx 里得有 `emit`。微信 /
# 非流式接口没有 emit，直接报错让模型改用文字问，比让一张卡片凭空消失好。
#
# ★ ask_user **绝对不能**进 agent_llm.READ_ONLY_TOOLS：它在执行中途直接往
#   SSE 里写事件，那条连接是同一条请求线程在用的。并发执行（线程池）时两边
#   会同时写 wfile，事件就会交错成半截 JSON。

#: 一张卡的有效期（秒），也是 ask_user / todo **续期**的间隔：到期没人点不结束，
#: 起点往后推一轮接着等（`_ask_wait` 的 renew_on_timeout）。人常走开再回来，按
#: 2 小时给；想早结束，点选项或点停止即可。危险命令确认卡传 False，到期按拒绝。
ASK_MAX_WAIT = 7200.0
#: 轮询「用户点了没有 / 要不要停」的间隔。0.2s 跟手，也不烧 CPU
ASK_POLL_SEC = 0.2
#: 超过 deadline 这么久还没被回答的记录直接清掉（前端崩了 / 页面关了也不会再有
#: 人答）。判据用 deadline 不用 created —— 续期的活卡片 created 一直很老，按
#: created 清会把一张还在等人点的卡删掉，人点了对不上号。
_ASK_TTL_SEC = ASK_MAX_WAIT + 900.0

#: ask_id -> {"event", "value", "options", "multi", "created"}
_ASKS: dict = {}
_ASKS_LOCK = threading.Lock()

def answer_ask(ask_id: str, value, custom: bool = False) -> bool:
    """把用户的选择交给正卡在 ask_user 里等的那一轮（`POST /api/ask/answer`）。

    返回 False 表示这张卡片已经失效（超时 / 已作答 / 那一轮早结束了）——
    前端据此把卡片置灰，而不是让用户以为点上了。

    `custom=True`：用户点的是「✎ 写一句」，value 是他自己写的一句话。
    这个标记要跟着答案走到 `_t_ask_user`：那句话不是一个能照着干的决定，
    拿它当答案只会让模型猜着办；正确做法是先拆成 todo 清单再让人勾一遍。
    """
    ask_id = str(ask_id or "").strip()
    if not ask_id:
        return False
    with _ASKS_LOCK:
        rec = _ASKS.get(ask_id)
        if rec is None or rec["event"].is_set():
            return False
        rec["value"] = value
        # 【AI改】诊断：这次提交和卡上候选是什么关系。用户报过「一张勾选卡
        # 我一眼没点，清单却自己定下来了」。若日志里 same=1，说明提交上来的
        # 恰好就是全部候选（等于"全勾提交"）；extra>0 说明 value 里混进了不在
        # 候选里的文本（把对象当字符串渲染时就会这样，[object Object]）。
        # 纯诊断：try/except 包死，绝不因为记日志失败把答案吞掉。
        try:
            _cands = [str(x) for x in (rec.get("options") or [])]
            _picked = [str(x) for x in (value if isinstance(value, list) else [value])]
            agent_log.record(
                "ask.answer.rec",
                "id=%s picked=%d cands=%d same=%d extra=%d multi=%d kind=%s"
                % (ask_id[:6], len(_picked), len(_cands),
                   int(bool(_picked) and sorted(_picked) == sorted(_cands)),
                   len([p for p in _picked if p not in _cands]),
                   int(bool(rec.get("multi"))), str(rec.get("kind") or "-")),
                base=str(rec.get("session_id") or ""))
        except Exception:
            pass
        rec["custom_answer"] = bool(custom)
        rec["event"].set()
        return True

def _ws_key(ws) -> str:
    """工作区路径的比对键：统一斜杠、去尾斜杠、转小写。

    不能用 `==` 直接比：前端传的是 `D:\\\\workspace\\\\gu`，而这个函数对面
    （`ctx["workspace"]` / `_req_ws` 的返回值）可能是 normcase 过的形式
    （`d:\\\\workspace\\\\gu`）。差一个字母的大小写就被判成"两个工作区"，
    卡片反而画不出来 —— 那是把串台修成了不显示。
    """
    return str(ws or "").replace("\\", "/").rstrip("/").lower()

def pending_asks(session_id: str, ws: str = "", all_ws: bool = False) -> list:
    """这个会话里**还没被回答**的选择题（`GET /api/chat/live` 带上它）。

    为什么需要：ask 卡片是靠 `ctx["emit"]` 直接写进发起那条 SSE 的，独立
    任务台窗口收不到 —— 它只轮询 live。以前的表现就是「模型问了，界面没问，
    一直等到超时」，用户以为卡死。live 每轮带上待答项，任何窗口都能补画。

    **ws 为空 = 返回空列表**（fail-closed），不是「不过滤」。
    这两件事以前混在一起：判据写成 `if ws and …`，于是调用点漏传 ws 时过滤
    整体失效，同 sid 的**所有**工作区的题都被推回来 —— gu 和 web 都有 s1/s2，
    sid 这一层完全挡不住，表现就是「我在 web 点完，gu 那边也弹一张」。
    真要跨工作区拿全部，显式传 `all_ws=True`（只给调试 / 内部用）。
    """
    sid = str(session_id or "").strip()
    if not sid:
        return []
    if not all_ws and not _ws_key(ws):
        return []             # 调用方没说自己是谁：宁可一张不画，也别画错
    now = time.time()
    out = []
    with _ASKS_LOCK:
        for ask_id, rec in list(_ASKS.items()):
            if rec["event"].is_set():
                continue          # 已经答过了，卡片该置灰
            if str(rec.get("session_id") or "") != sid:
                continue
            # 工作区必须**严格**相等才算同一个会话：不同工作区会撞 sid
            # （gu 和 web 都有 s1/s2，唯一的分辨依据就是 ws）。
            if not all_ws and _ws_key(rec.get("ws")) != _ws_key(ws):
                continue
            left = float(rec.get("deadline") or now) - now
            if left <= 0:
                continue
            out.append({"id": ask_id,
                        # ws/sid 带出去：后端过滤万一漏网（老服务端 / 新调用点
                        # 忘了传 ws），前端还能靠这两个字段自己复核归属。
                        "ws": str(rec.get("ws") or ""),
                        "sid": str(rec.get("session_id") or ""),
                        "question": rec.get("question") or "",
                        "options": list(rec.get("options") or []),
                        "multi": bool(rec.get("multi")),
                        # kind 必须带出去：独立任务台窗口靠 live 轮询补画卡片，
                        # 丢了这个字段，危险命令确认卡在那边就退化成一张普通
                        # 选择题（提示语、配色都不对，用户不知道点错会怎样）。
                        "kind": str(rec.get("kind") or ""),
                        "timeout": int(max(1, left))})
    return out

def asks_snapshot() -> list:
    """**全部**会话里还没被回答的选择题（`GET /api/chat/active` 带上它）。

    和 `pending_asks` 的分工：那个是「这个会话有没有题」，给 live 补画卡片用；
    这个是「**别的**会话在问我什么」，给左栏标「!」用。

    为什么需要：用户坐在 gu 的会话里等，模型可能在 web 的会话 2 上问了问题。
    以前左栏只有「运行中」一种状态，那一行没有任何提示 —— 用户不知道别的会话
    在等他，只能干等到超时。任务台要把这些会话标出来，他才会去点。
    """
    now = time.time()
    out = []
    with _ASKS_LOCK:
        for rec in list(_ASKS.values()):
            if rec["event"].is_set():
                continue          # 已经答过，标记该去掉
            left = float(rec.get("deadline") or now) - now
            if left <= 0:
                continue
            out.append({"ws": str(rec.get("ws") or ""),
                        "sid": str(rec.get("session_id") or ""),
                        "question": str(rec.get("question") or ""),
                        "timeout": int(max(1, left))})
    return out

def _log_brief(text, n: int = 24) -> str:
    """把可能带换行的文本压成一行前 n 字，给日志用（只要能对上号）。"""
    s = " ".join(str(text or "").split())
    return s[:n] if len(s) > n else s

#: 上一次 `asks_full_snapshot` 的 ask id 集合。只用来判断"变了没有"，不是缓存 ——
#: 每次照样全量扫 `_ASKS`。
_PEND_SIG = [None]

def _dump_pending(out: list) -> None:
    """待办带快照**变了**才记一条 `pending.dump`。

    为什么限流：前端 2 秒轮询一次 `/api/pending`，无脑打点一晚上就把 agent.log
    刷满了。而这条日志只为一件事 —— 把「服务端 `_ASKS` 里本来就有这条」
    和「前端凭空画出来的」分开。判据是同一个 ask id 前 6 位在两侧的出现情况：
    这里 `pending.dump` 有、`ask.emit` 没有，说明这张卡不是 `_ask_wait` 发的。
    """
    sig = tuple(sorted(str(a.get("id") or "") for a in out))
    if _PEND_SIG[0] == sig:
        return
    _PEND_SIG[0] = sig
    if not out:
        agent_log.record("pending.dump", "ask=0")
        return
    agent_log.record("pending.dump",
                     "ask=%d %s" % (len(out), " | ".join(
                         "%s %s %s" % (str(a.get("id") or "")[:6],
                                       str(a.get("kind") or "-"),
                                       _log_brief(a.get("question")))
                         for a in out[:8])),
                     base=str(out[0].get("ws") or ""))

def asks_full_snapshot(want_ws=None) -> list:
    """**全部**会话里还没被回答的选择题，带完整选项（`GET /api/pending` 用它）。

    和 `asks_snapshot` 的分工：那个只带左栏标「!」用的最小字段集，画不出一张
    能答题的卡；固定待办带要让人**在带子上直接选**，所以必须带上 ask_id、
    options、multi、kind —— 前端拿着它就能原地 POST `/api/ask/answer`，
    不必等哪一路 SSE 把卡片补画过来（那条路一断，题就永远看不见了）。

    `want_ws`：要哪几个工作区的；给空就**全给**（跟 `pending_asks` 的
    fail-closed 刻意不同）。那条路画的是"这个会话的卡"，ws 漏传就会串台；
    这条画的是用户主动看的全局待办带，每条都自带 ws / sid 且显示着工作区名，
    提交时按它自己的 ws 路由（前端 api() 显式带 opts.ws），不存在认错归属。
    """
    want = set()
    for w in (want_ws or []):
        key = _ws_key(w)
        if key:
            want.add(key)
    now = time.time()
    out = []
    with _ASKS_LOCK:
        for ask_id, rec in list(_ASKS.items()):
            if rec["event"].is_set():
                continue          # 已经答过
            left = float(rec.get("deadline") or now) - now
            if left <= 0:
                continue          # 已经超时（模型那边早就按超时走了）
            ws = str(rec.get("ws") or "")
            if want and _ws_key(ws) not in want:
                continue
            out.append({"id": str(ask_id),
                        "ws": ws,
                        "sid": str(rec.get("session_id") or ""),
                        "question": str(rec.get("question") or ""),
                        "options": list(rec.get("options") or []),
                        "multi": bool(rec.get("multi")),
                        # 分套方案要一起带上，否则刷新 / 任务台只看到几个标题、
                        # 看不到每套里到底有哪些条目，等于没法挑。
                        "plans": list(rec.get("plans") or []),
                        "kind": str(rec.get("kind") or ""),
                        "timeout": int(max(1, left))})
    _dump_pending(out)
    return out

def _ask_options(args: dict) -> list:
    """把模型给的 options 规整成去重后的字符串列表（1-6 个）。

    允许 1 个是为了「阻塞版等人」：只给一个「✓ 已完成」，界面上就是一个
    完成按钮，人做完点一下这一轮继续。前端 renderAsk 只判空（`!options.length`），
    所以不需要为单个选项另做渲染。但单个选项必须是**具体动作**，不能落在
    确认 / 是非词上 —— 那道守卫见 _ASK_ONE_FORBIDDEN。
    """
    raw = args.get("options")
    if isinstance(raw, str):
        # 模型偶尔把数组写成 "A / B / C" 或换行分隔
        raw = [x for x in re.split(r"[\n/|、]+", raw)]
    if not isinstance(raw, list):
        raise agent_tools.ToolError(
            'options 必须是字符串数组，例如 ["方案 A", "方案 B"]')
    out = []
    for item in raw:
        if isinstance(item, dict):
            item = item.get("text") or item.get("label") or ""
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    # 1 个也放行：那是「等人做完点一下」的完成按钮（见 docstring）。但单个
    # 选项必须是**具体动作**，落到确认 / 是非词上就等于单按钮确认卡 ——
    # 那正是全局规矩里明令不许的东西，这里用代码兜住（提示词拦不干净）。
    if not out:
        raise agent_tools.ToolError("options 至少要 1 个不重复的选项")
    if len(out) == 1 and _ask_norm(out[0]) in _ASK_ONE_FORBIDDEN:
        raise agent_tools.ToolError(
            "单个选项不能是「%s」这种确认 / 是非词：只放一个按钮等于让用户替你"
            "做决定。是要人做一件事就写那个动作（如「✓ 已完成」）；是「要不要"
            "动手」就直接做，别弹卡片。" % out[0])
    if len(out) > 6:
        raise agent_tools.ToolError(
            "options 最多 6 个（当前 %d 个）。选项太多说明该先把方案收敛" % len(out))
    if _ask_is_yesno(out):
        raise agent_tools.ToolError(
            "这是是非题（只有一个动作可做）：%s。不要做成选择题 —— "
            "直接做，做完在回复里说明你选了它、依据是什么。"
            "确实有两条不同的路时，把选项写成互不等价的具体做法（比如"
            "「自愈放 onAttachedToWindow」「并入 onWindowFocusChanged」），"
            "不要写成「改 / 不改」。" % " / ".join(out))
    return out

#: 是非题的选项词：两个选项都落在这里，说明这个"提问"只有一个动作可做。
#: 为什么要在代码里拦：提示词已经写明是非题不许弹卡片，但模型照样会把
#: 「要不要按这个改」凑成 ["改", "不改"] 推上来（实测）—— 用户看到的就是
#: 一张只有一个按钮的确认卡片，点一下等于替模型做决定。
_YESNO_WORDS = frozenset({
    "是", "否", "对", "不对", "要", "不要", "好", "好的", "行", "不行",
    "可以", "不可以", "继续", "不继续", "停止", "取消", "确定", "算了",
    "同意", "不同意", "改", "不改", "做", "不做", "动", "不动",
    "现在做", "先不做", "按这个改", "先不改", "就这样", "再想想",
    "yes", "no", "ok", "cancel", "continue", "go",
})

#: 单个选项时**不许**出现的词：这些是「做 / 不做」型的确认词，只放一个按钮
#: 就等于让用户替模型做决定（和 _YESNO_WORDS 同一条理由）。
#: 注意「完成 / 已完成」故意不收 —— 那正是「等人做完」要用的那个动作。
_ASK_ONE_FORBIDDEN = _YESNO_WORDS | frozenset({
    "确认", "执行", "开始", "运行", "确认执行", "继续执行", "请确认",
})

def _ask_norm(x) -> str:
    """归一化选项文本：去标点 / 空白 / 客套前后缀，供是非题与单选项判定。

    抽成模块级（原来是 _ask_is_yesno 里的闭包）：单个选项那道守卫也要用，
    两处归一化必须同口径，否则「好的」在一边算确认词、在另一边不算。
    """
    x = re.sub(r"[\s，。、！？：:,.!?;；\"'“”‘’（）()\[\]]", "", str(x or "")).lower()
    for pre in ("那就", "就按", "建议", "直接", "还是"):
        if x.startswith(pre):
            x = x[len(pre):]
    return x

def _ask_is_yesno(options) -> bool:
    """这两个选项是不是「做 / 不做」的补集（是非题）。"""
    opts = [str(o or "").strip() for o in (options or [])]
    if len(opts) != 2:
        return False
    a, b = _ask_norm(opts[0]), _ask_norm(opts[1])
    if not a or not b:
        return False
    if a in _YESNO_WORDS and b in _YESNO_WORDS:
        return True
    # 「改」/「不改」、「按 A 改」/「不按 A 改」：一个是另一个的子串，
    # 且只差一个否定字 —— 同样只有一个动作
    if (a in b or b in a) and abs(len(a) - len(b)) <= 2:
        return True
    return False

def _ask_picked(value) -> list:
    """前端回传的答案 → 规整成字符串列表（顺带滤掉空串和重复）。"""
    if isinstance(value, list):
        raw = value
    elif value in (None, ""):
        raw = []
    else:
        raw = [value]
    picked = []
    for v in raw:
        text = str(v).strip()
        if text and text not in picked:
            picked.append(text)
    return picked

def _ask_wait(ctx: dict, question: str, options: list, multi: bool,
              timeout: float, kind: str = "", plans=None,
              renew_on_timeout: bool = True) -> tuple:
    """把一张卡片推到界面上，阻塞等用户点，返回 ``(picked, status)``。

    status 只有下面几个，其中**真出口只有两个**（用户答了 / 用户点停止）：

    ``ok``       用户点了，picked 非空
    ``custom``   用户点的是「✎ 写一句」，picked[0] 是他自己写的一句话。
                 它**不是一个能照着干的决定**，调用方要拿它再拆一轮
                 （见 `_t_ask_user` 的 custom 分支）
    ``no_ui``    这条会话没有身份（`ctx["session_id"]` 为空），卡片登记不了，
                 任何界面都画不出来。**不抛错**：调用方改用正文把问题列出来
                  （todo 多套时交回模型重列，ask_user 直接改文字提问），并且这里
                  会记一条 `ask.no_ui` 诊断日志反查是哪个入口造出的 ctx
    ``stopped``  用户点了「停止」
    ``timeout``  只有 ``renew_on_timeout=False`` 时才会出现（危险命令确认卡）

    ``timeout`` 是**这张卡的有效期**，不是这一问的总时长：到期没人点就续一轮
    （``renew_on_timeout=True``，ask_user / todo 走这条）。危险命令确认是封闭
    五档、等不到按最保守一档走代价小，所以传 False，到期返回 ``timeout`` 由
    调用方按拒绝处理。

    断线和空提交**都不是出口**：SSE 断了只记 ask.gone，卡靠 `/api/pending`
    补画；空提交把卡恢复成可答接着等。以前这两条都会当场放行 —— 卡片其实
    还亮在界面上，后端已经把这一轮收尾了，用户回头点只得到「那一轮已结束」，
    表现出来的就是「ask 没卡住流程」。

    为什么要抽出来：`ask_user` 和「危险命令确认」要的是**同一套等待**——同一个
    `_ASKS` 表、同一个轮询间隔、同样要能被「停止」打断、同样要让独立任务台窗口
    能靠 `/api/chat/live` 补画。复制一份的后果是以后改超时策略得改两处，
    漏一处就是两套行为（实测过的坑：一处改了 TTL、另一处没改，卡片永远不消失）。
    """
    emit = ctx.get("emit")
    # 判据用「有没有会话身份」，不是「有没有 SSE 出口」：任务台 / 非流式接口
    # 那条 ctx 本来就没装 emit，但用户照样能在待办带上看到并点这张卡
    # （26-pending.js 每 2 秒轮询 /api/pending，后端 asks_full_snapshot 从
    # _ASKS 生成）。以前拿 emit 当判据，这些通道一律 no_ui —— todo / ask_user
    # 直接抛 ToolError，危险命令确认拿到空值等于替用户点了同意。
    sid = str(ctx.get("session_id") or "").strip()
    if not sid:
        # 空身份 = 没有任何界面画得出这张卡（前端 renderAsk 一律转待办带，
        # 而带子只回有 ws 的卡）。这条日志是唯一能反查「谁把 ctx 弄丢了」
        # 的痕迹：记下 ctx 有哪些键、哪个工作区 / 阶段 / 工具。复现一次就能
        # 钉住是哪个入口造的 ctx —— 只靠读代码已经查不出第五条路。
        try:
            keys = ",".join(sorted(k for k in ctx.keys()
                                   if not callable(ctx.get(k))))
            agent_log.record(
                "ask.no_ui", "kind=%s keys=%s stage=%s"
                % (kind or "-", keys,
                   str((ctx.get("stage") or {}).get("id") or "-")),
                base=str(ctx.get("workspace") or ""))
        except Exception:
            # 诊断日志坏了绝不能影响主流程：没有身份照样要往下走。
            pass
        return [], "no_ui"

    ask_id = uuid.uuid4().hex[:12]
    ev = threading.Event()
    # session_id / ws 一并记下：卡片只有发出去的那条 SSE 连接能看到，
    # 用户要是开的是独立任务台窗口（它靠 /api/chat/live 轮询），那张卡片
    # 就等于没弹 —— 他只能看着"生成中"卡到超时。live 接口按这两个字段
    # 把待答的问题捞出来补画（见 pending_asks）。
    rec = {"event": ev, "value": None, "options": options,
           "multi": multi, "created": time.time(),
           # plans 只在「一次摆几套完整方案」时非空（见 _todo_plans）：options 那时
           # 是各套标题，plans 才带着每套的条目，前端靠它画分块。
           "plans": list(plans or []),
           "kind": str(kind or ""),
           "question": question,
           "custom_answer": False,
           "session_id": sid,
           "ws": str(ctx.get("workspace") or ""),
           "deadline": time.time() + timeout}
    with _ASKS_LOCK:
        now = time.time()
        # 判据用 deadline 而不是 created：续期的活卡片 created 一直很老，
        # 按 created 清会把一张还在等人点的卡从待办带上抹掉 —— 那一问就再也
        # 答不上来了（而等它的线程还挂着）。
        stale = [k for k, v in _ASKS.items()
                 if now - float(v.get("deadline") or now) > _ASK_TTL_SEC]
        for k in stale:
            _ASKS.pop(k, None)
        _ASKS[ask_id] = rec

    # 诊断三连（发出 / 断线 / 收尾），专治「连续提问第二张卡不出来、整轮卡满
    # 几个小时」这种报告：这条链路一旦卡住，界面上只剩「生成中」，事后无法区分
    # 是卡片没发出去、发出去了没人点、还是点了没进 _ASKS。三种情况刚好对应
    # 下面三行日志的组合（详见 md/连续问话卡住.md）。
    #
    # 为什么写 agent.log 而不是 print：start.bat 是前台窗口，滚过去就没了；
    # 而 `.ai/agent.log` 能事后 search_text 查，也带时间戳能对上用户的操作时刻。
    # base 传会话所属工作区，并行的两个工作区不会串到一起。
    _log_base = str(rec.get("ws") or "")
    # 两种落法分开记：ask.emit = 卡片推给了某条 SSE；ask.wait = 只登记了 _ASKS，
    # 等人从待办带（/api/pending）上点。混成一条的话，事后看到「有 ask.emit」
    # 会以为卡片一定送到过眼前，排查方向就歪了。
    if callable(emit):
        agent_log.record("ask.emit",
                         "id=%s sid=%s ws=%s opts=%d kind=%s timeout=%ds q=%s"
                         % (ask_id[:6], rec.get("session_id") or "-",
                            _log_base or "-", len(options),
                            rec.get("kind") or "-", int(timeout),
                            _log_brief(question)),
                         base=_log_base)
    else:
        agent_log.record("ask.wait",
                         "id=%s sid=%s ws=%s opts=%d kind=%s timeout=%ds "
                         "无 SSE 出口，等待办带上点 q=%s"
                         % (ask_id[:6], rec.get("session_id") or "-",
                            _log_base or "-", len(options),
                            rec.get("kind") or "-", int(timeout),
                            _log_brief(question)),
                         base=_log_base)

    timed_out = False
    stopped = False
    try:
        if callable(emit):
            ok = emit({"ask": {"id": ask_id, "question": question,
                               "options": options, "multi": multi,
                               "plans": list(rec.get("plans") or []),
                               "kind": str(kind or ""),
                               # ws / sid 一并往外发：卡片开头要标「哪个工作区在问」。
                               # 这两项 rec 里本来就记了（见上），只是以前没往外送，
                               # 于是 SSE 这条路卡片上无从判断自己属于哪个空间 ——
                               # 而 live 补画那条路（pending_asks）是带的，两边字段
                               # 不一样，前端想标也标不出来。
                               "ws": str(rec.get("ws") or ""),
                               "sid": str(rec.get("session_id") or ""),
                               "timeout": int(timeout)}})
            if ok is False:
                # 写不出去 = 那条 SSE 已经断了（F5 / 关窗口 / 中间层掐掉）。
                # 以前这里直接 return "gone"：卡片其实已经画到界面上了，后端却
                # 当场放行，这一轮继续往下收尾 —— 用户回头点卡只得到「那一轮
                # 已结束」。现在只留痕，接着等：卡靠 /api/pending（26-pending.js
                # 每 2 秒轮询）补画，人回来照样点得上。
                agent_log.record("ask.gone",
                                 "id=%s emit 返回 False（SSE 已断，改走待办带补画）"
                                 % ask_id[:6], base=_log_base)
        deadline = time.time() + timeout
        while True:
            if ev.wait(ASK_POLL_SEC):
                if _ask_picked(rec.get("value")) or rec.get("custom_answer"):
                    break                      # 真答复了：唯一的正常出口
                # 提交了却一项都没勾（前端本该拦住，手改请求 / 别的客户端能塞进来）。
                # 这不是答复：把卡恢复成可答接着等 —— 以前返回 empty，调用方就
                # 按「用户没选，你替他挑一个」继续跑了。
                with _ASKS_LOCK:
                    rec["value"] = None
                    rec["event"].clear()
                agent_log.record("ask.empty",
                                 "id=%s 空提交，卡片恢复可答，继续等" % ask_id[:6],
                                 base=_log_base)
                continue
            cancel = ctx.get("should_cancel")
            if callable(cancel):
                try:
                    if cancel():
                        stopped = True
                        break
                except Exception:
                    pass
            if time.time() >= deadline:
                if not renew_on_timeout:
                    timed_out = True
                    break
                # 到期不结束，续一轮接着等。卡片上的倒计时也跟着重来（前端按
                # ask.timeout 自己数，见 30-chat.js 的 renderAsk）。
                deadline = time.time() + timeout
                with _ASKS_LOCK:
                    rec["deadline"] = deadline
                agent_log.record("ask.renew",
                                 "id=%s 到期没人点，续 %ds 继续等"
                                 % (ask_id[:6], int(timeout)), base=_log_base)
    finally:
        with _ASKS_LOCK:
            _ASKS.pop(ask_id, None)

    # 收尾一行：和上面的 ask.emit 配起来就能判死因 ——
    # 只有 emit 没有 end = 这一问还在等（人没点；界面断过也没关系，卡在待办带上）；
    # status=answered = 人真答了（waited 很短就是当场答的）；
    # status=stopped  = 用户点了停止；
    # status=timeout  = 只有危险命令确认卡（renew_on_timeout=False），到期按拒绝。
    _waited = time.time() - float(rec.get("created") or time.time())
    agent_log.record(
        "ask.end",
        "id=%s status=%s waited=%.1fs value=%s"
        % (ask_id[:6],
           "stopped" if stopped else ("timeout" if timed_out else "answered"),
           _waited,
           "有" if rec.get("value") else "无"),
        base=_log_base)

    if stopped:
        return [], "stopped"
    if timed_out:
        return [], "timeout"
    picked = _ask_picked(rec.get("value"))
    if not picked:
        return [], "empty"
    # ai: 真正的回答落一条隐藏历史（kind="ask_done"，由 web_agent._note_ask 记）——
    # 卡片和它的回答都只活在这一轮，精简档跨轮只剩用户消息和各步结论，不记的话
    # 模型下一轮会把同一件事照同样的选项再问一遍。危险命令确认（kind="confirm"）
    # 不给：那是那一轮的机械回执，记下来等于每轮重发一串命令。
    if kind in ("", "todo"):
        _note = ctx.get("ask_note")
        if callable(_note):
            try:
                _note(kind, question, list(picked))
            except Exception as e:      # noqa: BLE001
                agent_log.record("ask.note_fail",
                                 "%s: %s" % (type(e).__name__, e),
                                 base=_log_base)
    # 「✎ 写一句」交上来的是一句话，不是一个能照着干的决定 —— 单独一个状态交给
    # 调用方：普通 ask_user 里这句话**就是答案**（原样回给模型，它自己拆）；
    # 清单卡（todo 的 ask）上它定不了清单，由模型照它重列整份清单再弹一张。
    # 混进 ok 就等于直接执行 / 直接按旧清单定下。
    if rec.get("custom_answer"):
        return picked, "custom"
    return picked, "ok"

def _ask_custom_reply(question: str, text: str, options: list) -> dict:
    """「用户自己写了一句」的兜底回包。"""
    return {"ok": True,
            "summary": "用户自己写了：" + text,
            "content": ("用户没有选你给的选项，而是自己写了：%s。就按这个继续 —— "
                        "不要再说「用户没有选择」，也不要再问一遍。" % text),
            "data": {"question": question, "options": options,
                     "multi": False, "value": [text], "custom": [text]}}

def _t_ask_user(args: dict, ctx: dict) -> dict:
    """弹一张选项卡片，阻塞等用户点（见上面那段说明）。"""
    question = str(args.get("question") or "").strip()
    if not question:
        raise agent_tools.ToolError("question 不能为空")
    options = _ask_options(args)
    multi = bool(args.get("multi"))

    # 卡的有效期固定 2 小时（ASK_MAX_WAIT），参数已从 schema 删除。为什么不让
    # 模型传：它以前老传 120（tools.json 教它「常规传 120」），用户反馈「我记得
    # 不是 600s 吗，怎么只有一百多秒」。人经常走开再回来，几分钟也不够，而这种
    # 「等多久」本来就不该由模型来猜 —— 用户想早结束，点选项或点停止即可。
    # 到期**不是放弃**：`_ask_wait` 会续一轮接着等（renew_on_timeout 默认开），
    # 所以这张卡只要他不点就一直有效。
    # 老模型按旧习惯仍传 timeout 时不报错，直接忽略。
    timeout = ASK_MAX_WAIT

    picked, status = _ask_wait(ctx, question, options, multi, timeout)
    if status == "no_ui":
        # 没身份就弹不出卡。不抛错（抛了模型当成「工具坏了」重试，或直接把
        # 选项塞进正文没人看得见）—— 明确让它转成文字提问，用户回一句话继续。
        return {"ok": False,
                "summary": "这条会话弹不出卡片（没有会话身份），改用文字提问",
                "content": ("这张会话没有可弹卡的界面（ctx 里没有 session_id），"
                            "卡片登记不了，重试 ask_user 也是同一个结果。"
                            "不要替他挑：把问题和每个选项写成正文（带序号），"
                            "请他直接回一个序号或一句话。")}
    if status == "stopped":
        return {"ok": False, "summary": "用户中断了提问",
                "content": "用户点了停止，没有作答。这一轮到此为止："
                           "不要再提问，也不要继续动手。"}
    # 兜底：gone / timeout / empty 已经不是 `_ask_wait` 的出口了，走到这里只能是
    # 意外状态。**绝不能**退化成「你替他挑一个」—— 那等于拿模型猜的答案冒充
    # 实答；用户回头看见卡还亮在界面上，说的正是「不知道哪个 ask 有问题，
    # 没卡住流程」。
    if status not in ("ok", "custom"):
        return {"ok": False, "summary": "提问没有等到答复（%s）" % status,
                "content": "用户没有作答（%s）。这件事**还没有定下来**：不要替他选，"
                           "也不要继续动手。把当前进展和这一问原样写给人，停下等他回话。"
                           % status}
    # 用户点的是「✎ 写一句」：这句话**就是答案**，原样回给模型。
    # 曾经在这里把它拆成 todo 清单、再弹一张卡让人勾一遍 —— 做过头了，用户反馈
    # 「第一步 todo 需要 ask 才生成，其他时候 ask_user 还是正常询问」。定清单只有
    # 一个入口：todo(action="ask")。
    if status == "custom":
        return _ask_custom_reply(question, "、".join(picked), options)
    if not multi:
        picked = picked[:1]
    label = "、".join(picked)
    return {"ok": True,
            "summary": "用户选择：" + label,
            "content": "用户从选项里选了：%s。就按这个继续，不要再问一遍。" % label,
            "data": {"question": question, "options": options,
                     "multi": multi, "value": picked, "custom": []}}

# ---------------------------------------------------------------------------
# 人工作业（handoff）：派一件必须**人**做的事，AI 自己接着往下跑
# ---------------------------------------------------------------------------
# 和 ask_user 的区别（这两件事以前混在一起，用户反馈「probe 不是我想要的」）：
#
#   ask_user  下一步完全取决于答案 → 必须当场阻塞等（_ask_wait 死等 ASK_MAX_WAIT）；
#   handoff   下一步不依赖它 → **立刻返回**，人做完点一下，结果在下一次
#             上下文里自动出现（见 agent_handoff.notes_for）。
#
# 所以这里**绝不能**出现任何等待：一旦等，它就和 ask_user 一样把整轮冻住，
# 「AI 一边跑一边喊人干活」这件事就不成立了。
#
# ★ 也不进 agent_llm.READ_ONLY_TOOLS：dispatch 要往 SSE 里写卡片，
#   和 ask_user 同一条限制（并发写会把事件撕成半截 JSON）。

#: 派活时顺带起的采集默认时长（秒）。人打电话 / 手动操作一般是几分钟，
#: 而插件那边 300 秒就是上限 —— 取上限，宁多采也别人还在操作就断了。
CAPTURE_DEFAULT_SEC = 300

def _start_capture(want: dict, ctx: dict, title: str = "") -> tuple:
    """按 handoff 的 `capture` 参数起一次采集。返回 (成不成, 一句话)。

    `title` 是这件人工作业的标题，只用来给界面显示「这次采集是哪件活起的」
    （横幅是进程级共享的，光有会话 id 用户还是认不出是哪一件事）。

    **失败绝不抛**：采集起不来是「少了证据」，不是「活派不出去」。adb 插件被
    禁用 / 设备不在线 / 没有 serial 都只回一句话，dispatch 照常返回 —— 否则
    模型会因为「采集失败」把整件人工作业当成没派出去，重新派第二遍。
    """
    payload = {"action": "start",
               "seconds": int(want.get("seconds") or CAPTURE_DEFAULT_SEC),
               "interval": want.get("interval") or 1,
               "sources": want.get("sources") or "adb,win",
               "cmd": want.get("cmd") or "",
               "keywords": want.get("keywords") or "",
               "serial": want.get("serial") or "",
               "owner_title": str(title or ""),
               "owner_kind": "handoff"}
    try:
        res = _capture(payload, ctx or {})
    except Exception as e:
        return False, str(e)
    if isinstance(res, dict) and res.get("ok") is False:
        return False, str(res.get("error") or res.get("summary") or "采集没起来")
    return True, "已在后台开始采集（%d 秒）" % payload["seconds"]

def _handoff_card(entry: dict, ws: str, sid: str) -> dict:
    """条目 → 卡片载荷（SSE 和 /api/chat/live 共用同一形状）。"""
    return {"id": entry.get("id") or "",
            "title": entry.get("title") or "",
            "detail": entry.get("detail") or "",
            "status": entry.get("status") or "pending",
            "result": entry.get("result") or "",
            "ws": ws,
            "sid": sid,
            "wsid": ws,
            "ats": [{"at": a.get("at"), "label": a.get("label") or "",
                     "fired": bool(a.get("fired"))}
                    for a in (entry.get("ats") or [])]}

def _t_handoff(args: dict, ctx: dict) -> dict:
    """人工作业的增查改（数据落在 ai_dir/handoff/<sid>.json）。"""
    action = str(args.get("action") or "list").strip().lower()
    ai_dir = ctx.get("ai_dir") or ""
    sid = str(ctx.get("session_id") or "")
    if not ai_dir or not sid:
        raise agent_tools.ToolError(
            "当前上下文没有 ai_dir / session_id，无法记录人工作业")
    agent_handoff.remember_dir(sid, ai_dir)
    ws = str(ctx.get("workspace") or "")

    def _emit(entry) -> None:
        emit = ctx.get("emit")
        if not callable(emit):
            return          # 微信 / 非流式：没界面，只落盘（模型照样在 notes 里看到）
        try:
            emit({"handoff": _handoff_card(entry, ws, sid)})
        except Exception:
            pass            # 卡片推不出去不该让工具失败：盘上已经有了

    if action == "list":
        items = agent_handoff.load(ai_dir, sid)
        if not items:
            return {"ok": True, "summary": "没有人工作业",
                    "content": "当前没有人工作业。",
                    "data": {"total": 0, "items": []}}
        lines = []
        for it in items:
            state = {"pending": "进行中", "done": "已完成",
                     "cancelled": "已取消"}.get(it["status"], it["status"])
            lines.append("- [%s] %s ｜ %s" % (it["id"], state,
                                             agent_handoff.summary_line(it)))
        return {"ok": True, "summary": "%d 条人工作业" % len(items),
                "content": "人工作业：\n" + "\n".join(lines),
                "data": {"total": len(items), "items": items}}

    if action == "dispatch":
        title = str(args.get("title") or "").strip()
        if not title:
            raise agent_tools.ToolError("dispatch 需要 title（一句话说清要人做什么）")
        detail = str(args.get("detail") or "").strip()
        # capture：派活的同一刻把「过程证据」也采起来。给了非空值才算要采
        # （schema 要求每个字段都传，模型常给一串空串，那等于不要）。
        want = args.get("capture")
        cap = None
        if isinstance(want, dict) and any(
                want.get(k) not in (None, "", 0) for k in
                ("seconds", "interval", "sources", "cmd", "keywords", "serial")):
            cap = {"on": True, "started": time.time(),
                   "seconds": int(want.get("seconds") or CAPTURE_DEFAULT_SEC),
                   "sources": str(want.get("sources") or "adb,win"),
                   "serial": str(want.get("serial") or "")}
        entry = agent_handoff.dispatch(ai_dir, sid, title, detail,
                                       args.get("at") or [], capture=cap)
        cap_msg = ""
        if cap:
            cap_ok, cap_msg = _start_capture(want, ctx, title)
            cap["live"] = cap_ok
            if not cap_ok:
                cap["error"] = cap_msg
            # 写回盘上：人点「完成」时后端靠这个字段决定要不要收尾取时间线。
            # 重启之后也得能读到，所以不能只留在内存 / 只留给模型看。
            entry = agent_handoff.set_capture(ai_dir, sid, entry["id"],
                                              cap) or entry
        _emit(entry)
        # 返回文案是这段逻辑的关键：模型很容易把「派了个活」理解成「要去盯着它」，
        # 于是在这里反复 list / 反复问「做完了吗」，整轮就退化成了阻塞等待。
        whens = ""
        for a in entry.get("ats") or []:
            whens += "；提醒：%s（%s）" % (a.get("label") or "",
                                         agent_handoff.fmt_ts(a.get("at")))
        return {"ok": True,
                "summary": "已派发人工作业：" + title,
                "content": ("已派发人工作业 [%s]：%s%s。\n"
                            "这件活由**人**去做：不要在这里等它，也不要反复 list / 追问"
                            "「做完了吗」—— 那会把这一轮退化成阻塞等待。\n"
                            "本步**还能推进的活继续干**（抓数据 / 调查 / 准备都行），但"
                            "**不要交棒**：还有未结的人工作业时 `finish_stage` 会被拒"
                            "（回执里会说明在等哪几件），这不算失败，也不用重试。\n"
                            "人做完会点卡片上的「完成」，框架从**这一步**接着跑，结果和"
                            "这段时间的证据会自动出现在下一轮的上下文里，前面做完的不用"
                            "重做。\n"
                            "%s\n"
                            "★ 唯一的例外：这件活你自己就能干完、根本不用人动手 —— 那"
                            "一开始就不该派。\n"
                            "★ 后面发现它**已经不用做了**（前提变了 / 问题不复现 / 已有"
                            "别的证据能替代），直接调 `handoff(action=\"cancel\", note="
                            "\"<为什么不用做了>\")` 结掉再继续，不用等人做、也不用问用户。\n"
                            "（需要额外日志就用 adb 工具的 logcat_start，它和采集"
                            "不冲突；用不着就别开。）"
                            % (entry["id"], title, whens,
                               ("已顺带开始采集过程时间线：" + cap_msg + " 人点完成后"
                                "会自动停采并把时间线交给下一轮的你，你不用再管它。")
                               if cap and cap.get("live") else
                               ("采集没起来（%s），这件活照常派了；要证据就自己用 "
                                "adb / device 取。" % (cap_msg or "未知原因")) if cap else
                               "这件活没有顺带采集过程（真需要证据时，派活时给 "
                               "capture 参数，别自己再分两步做）。")),
                "data": {"entry": entry}}

    if action in ("done", "cancel"):
        hid = str(args.get("id") or "").strip()
        if not hid:
            opens = agent_handoff.open_items(ai_dir, sid)
            if len(opens) == 1:
                hid = opens[0]["id"]          # 只有一条时不用模型再报 id
            elif not opens:
                return {"ok": False, "summary": "没有未结的人工作业",
                        "content": "当前没有进行中的人工作业，不需要标记。"}
            else:
                raise agent_tools.ToolError(
                    "有多条进行中的人工作业，done/cancel 必须给出 id："
                    + "、".join(o["id"] for o in opens))
        note = str(args.get("note") or "").strip()
        fn = agent_handoff.complete if action == "done" else agent_handoff.cancel
        hit = fn(ai_dir, sid, hid, note)
        if hit is None:
            raise agent_tools.ToolError(
                "没找到 id 为 %s 的人工作业（先 action=list 看还没结的有哪些）"
                % hid)
        _emit(hit)
        word = "已完成" if action == "done" else "已取消"
        return {"ok": True,
                "summary": "%s：%s" % (word, hit.get("title") or hid),
                "content": "人工作业 [%s] 已标记%s。%s"
                           % (hid, word, ("备注：" + note) if note else ""),
                "data": {"entry": hit}}

    raise agent_tools.ToolError(
        "action 只能是 dispatch / done / cancel / list，收到：%r" % action)

# ---------------------------------------------------------------------------
# 危险命令确认（run_command 的 ASK 档）：弹卡片，而不是让模型自己带 _confirmed
# ---------------------------------------------------------------------------
# 以前的做法是「拒绝 + 告诉模型：原样再调一次、带上 _confirmed: true」。那等于
# 把确认按钮交给了模型 —— 用户桌面上什么都没弹，只在气泡里看到一条命令，
# 下一轮它自己就"确认"过了。删文件、revert 这类操作必须由人在界面上点头。
#
# 保留 _confirmed 的理由：类微信那种没有会话身份（session_id 为空）的通道，
# 卡片登记不了、任何界面都画不出来。那种通道下只能退回老路，所以参数不能删，
# 只是模型**不再需要自己猜**。

#: 卡片上的选项。文案即语义，别改成「是 / 否」——那是非题，信息量太低。
#: 「允许一次」只放这一条；后三档按**定级理由**放（见 _confirm_allowed），
#: 所以永久放行「rm 会删除文件」= 以后 rm 类不再问，而不是只放行这一条命令。
_CONFIRM_OPTIONS = ["允许一次", "本轮自动放行", "本会话自动放行",
                    "永久放行", "拒绝执行"]

#: 确认卡片等多久。**有意比 ask_user 的 2 小时短得多**：确认卡是「命令已经算好、
#: 只等他点头」的封闭五档，等不到就按最保守的一档走，代价小；而 ask_user 是
#: 真在问路，等不到只能瞎猜，所以那边要等满。别照抄成同一套数值。
CONFIRM_WAIT_SEC = 180.0

#: 永久放行清单落在 `.ai/confirm_allow.json`（跟用户走、不进版本控制），
#: 对齐 `.ai/plugins_disabled.json` 那套先例。内容是**定级理由**集合。
_CONFIRM_FILE = "confirm_allow.json"

#: 本会话放行：进程内内存，重启失效。键是 (session_id, workspace)。
_CONFIRM_SESS: dict = {}
_CONFIRM_LOCK = threading.Lock()

def _confirm_load(ai_dir: str) -> set:
    """读永久放行清单。文件不存在 / 写坏了都当空 —— 不能因此拦住命令。"""
    if not ai_dir:
        return set()
    path = os.path.join(ai_dir, _CONFIRM_FILE)
    if not os.path.isfile(path):
        return set()
    try:
        with io.open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return set()
    raw = data.get("allow") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        return set()
    return {str(x) for x in raw if str(x).strip()}

def _confirm_save(ai_dir: str, allow: set) -> None:
    """写永久放行清单。写盘失败就算了：这一条已经放行了，没必要因为存不下而重跑。"""
    if not ai_dir:
        return
    try:
        os.makedirs(ai_dir, exist_ok=True)
        with io.open(os.path.join(ai_dir, _CONFIRM_FILE), "w",
                     encoding="utf-8") as f:
            json.dump({"allow": sorted(allow)}, f, ensure_ascii=False, indent=2)
    except OSError:
        pass

def confirm_allow_path(ai_dir: str) -> str:
    """放行清单文件的绝对路径（界面显示用：让人知道改的是哪个文件）。"""
    return os.path.join(ai_dir, _CONFIRM_FILE) if ai_dir else ""

def confirm_allow_list(ai_dir: str) -> list:
    """永久放行清单（排序后的定级理由列表）。给界面看当前放了哪些。"""
    return sorted(_confirm_load(ai_dir))

def confirm_allow_update(ai_dir: str, remove=None, add=None,
                         allowed=None, clear: bool = False) -> list:
    """改永久放行清单：清空 / 逐条删 / 逐条加。返回改完的清单。

    「加」只接受 `allowed` 里有的**现存定级理由**（调用方传
    `core.ask_rules()` 的 why 列表）。为什么不放开任意字符串：这份清单是
    拿来做匹配的，塞进去一个拼错的值不会报错、只是永远不命中 —— 用户会
    以为"放行了却还问"，查起来极难。校验一次，成本一行。
    """
    allow = set() if clear else _confirm_load(ai_dir)
    valid = {str(x) for x in (allowed or [])}
    for x in (add or []):
        key = str(x)
        if key and (not valid or key in valid):
            allow.add(key)
    for x in (remove or []):
        allow.discard(str(x))
    _confirm_save(ai_dir, allow)
    return sorted(allow)

def _confirm_scope_key(ctx: dict) -> tuple:
    return (str(ctx.get("session_id") or ""), str(ctx.get("workspace") or ""))

def _confirm_allowed(ctx: dict, why: str) -> bool:
    """这一条还需要问用户吗？三个层次任一命中就不用问。

    ① 本轮：`ctx` 每轮新给一份，用户下一句话自动清零 —— 这正是「本轮自动放行」
       的语义，不用额外清理代码。
    ② 本会话：进程内记住 (session, ws)，重启失效。
    ③ 永久：`.ai/confirm_allow.json`。
    """
    key = str(why or "")
    if not key:
        return False
    bucket = ctx.get("confirm_allow")
    if isinstance(bucket, (list, tuple, set)) and key in bucket:
        return True
    with _CONFIRM_LOCK:
        if key in _CONFIRM_SESS.get(_confirm_scope_key(ctx), ()):
            return True
    return key in _confirm_load(str(ctx.get("ai_dir") or ""))

def _confirm_allow(ctx: dict, why: str, picked: str) -> None:
    """把用户选的范围记下来。「允许一次」不记 —— 它只对当前这条生效。"""
    key = str(why or "")
    if not key:
        return
    if picked == "本轮自动放行":
        bucket = ctx.get("confirm_allow")
        if not isinstance(bucket, list):
            bucket = ctx["confirm_allow"] = []
        if key not in bucket:
            bucket.append(key)
    elif picked == "本会话自动放行":
        with _CONFIRM_LOCK:
            _CONFIRM_SESS.setdefault(_confirm_scope_key(ctx), set()).add(key)
    elif picked == "永久放行":
        ai = str(ctx.get("ai_dir") or "")
        allow = _confirm_load(ai)
        if key not in allow:
            allow.add(key)
            _confirm_save(ai, allow)

def _ask_confirm(cmd: str, why: str, ctx: dict, title: str = "") -> str:
    """弹确认卡片，返回用户选的文本。

    title 是本条卡片的标题（缺省「要执行这条命令吗？」）。free 传自己的标题，
    正文换成脚本体 —— 选项仍然是同一套 `_CONFIRM_OPTIONS`，前端也照旧按
    `kind="confirm"` 收尾（超时不带「✎ 自定义」入口），所以复用它不用动前端。

    空串 = 这个通道没界面 / 等超时 / 用户点了停止 —— 三种都**按拒绝处理**
    （不自动放行）。返回空串时调用方不要再说什么，交给 core 抛原有的
    「需要确认」错误即可，模型拿到的是老文案，行为不至于突变。

    超时**不续期**（`renew_on_timeout=False`）：确认卡是封闭五档、等不到按最
    保守一档走代价小，让线程挂死在这里没有收益。界面断线则照旧继续等 ——
    断线不是「用户拒绝」，而这里宁可等到超时按拒绝，也不能在用户没看见的
    时候把命令放行。
    """
    body = str(cmd or "")
    if len(body) > 600:
        body = body[:600] + "…（后面还有 %d 字）" % (len(body) - 600)
    question = "%s\n%s\n\n（%s）" % (title or "要执行这条命令吗？", body, why)
    picked, _status = _ask_wait(ctx, question, list(_CONFIRM_OPTIONS), False,
                                CONFIRM_WAIT_SEC, kind="confirm",
                                renew_on_timeout=False)
    if not picked:
        return ""
    # 白名单兜底：确认卡片的选项是**封闭**的五档，语义完全靠这几个字面值
    # （`run_command` 按返回的文本决定允许一次 / 本轮放行 / 拒绝）。前端不给
    # 自定义入口，但手改请求、以后误加自定义、或别的客户端（微信侧）都能塞
    # 任意文本进来 —— 一旦漏过去，「允许一次」的判据就可能被一段凑巧匹配的
    # 自由文本满足。不在表里的一律按拒绝处理，成本一行。
    if picked[0] not in _CONFIRM_OPTIONS:
        return ""
    return picked[0]

#: free 的放行清单键（写进 `.ai/confirm_allow.json` 的「定级理由」）。
#: 和 run_command 走同一套 `_confirm_allowed` / `_confirm_allow`：界面上
#: `/api/confirm/allow` 能看到、能删。措辞要说清「同意的是什么」——永久放行
#: 按这个字面值匹配，改字 = 用户以前点过的永久放行全部失效。
#: 2026-11 改过一次字（原为「free 会执行模型现写的 Python 脚本」）：那次
#: 的语义是「跑任何脚本都要点头」，现在已登记的不再问了，同意的范围确实变了。
FREE_CONFIRM_KEY = "free 会执行 free/src 下未登记的 Python 脚本"

#: 鼠标闸门的放行清单键。措辞同样要说清「同意的是什么」——永久放行按字面值
#: 匹配，改字 = 用户以前点过的永久放行全部失效。
MOUSE_CONFIRM_KEY = "device 会移动这台电脑的鼠标去点屏幕坐标"

def _free_registered(args: dict) -> bool:
    """这个 `run` 指向的脚本是否已在 `free/md/free_list.md` 登记过。

    判据住在插件里（`free_tools.registered`），这里只负责把模块取出来 ——
    表是插件自己的资产，匹配规则跟着它走，不要在两处各写一份。
    取不到插件 / 判定抛异常一律按「未登记」处理（安全默认）。
    """
    try:
        mod = agent_plugins.plugin_module("free", "free")
        if mod is None:
            return False
        return bool(mod.registered(args.get("path")))
    except Exception:                       # noqa: BLE001
        return False

def _free_path_ok(args: dict) -> bool:
    """`path` 能不能解析成一个真的、落在 free/src 里的脚本。

    解析不了（不存在 / 越界 / 没给）时闸门直接放行，让插件自己去报错：
    先弹一张「要不要跑」的卡片、点完再说「找不到这个文件」，等于白问一次。
    """
    try:
        mod = agent_plugins.plugin_module("free", "free")
        if mod is None:
            return False
        mod._resolve(args.get("path"))
        return True
    except Exception:                       # noqa: BLE001
        return False

def _win_serial_words() -> set:
    """电脑侧 serial 的写法。

    判据住在 `device_tools._WIN_WORDS` 里（门面按它决定转给 adb 还是 win_tools），
    这里只把模块取出来 —— 两处各写一份迟早不一致。取不到时用同一套字面值兜底。
    """
    try:
        mod = agent_plugins.plugin_module("device")
        words = getattr(mod, "_WIN_WORDS", None)
        if words:
            return {str(x).strip().lower() for x in words}
    except Exception:                       # noqa: BLE001
        pass
    return {"win", "windows", "pc", "local", "desktop"}

def _mouse_gate(ctx: dict, args: dict):
    """`device` + `action=mouse` 的前置同意闸门。返回 None = 放行，否则是回给模型的结果。

    为什么要问：`mouse` 走 SendInput，是真的把用户的光标挪过去再按下去 —— 他可能
    正在打字、正在拖窗口，这一下会直接打断操作，甚至点在接受不了的控件上。
    `tap` 走 UIA / PostMessage，全程不碰光标，所以不在这里拦。

    放行条件（顺序即优先级）：
      ① `action` 不是 `mouse` —— 别的动作不碰鼠标。
      ② `serial` 给了但不是电脑侧写法 —— 安卓侧没有这个动作，交给插件报参数错；
         先弹一张卡、点完再说「不支持」，等于白问一次。
      ③ 本阶段工具表里没有 ask_user（无人值守）—— 卡片 180 秒没人点，白卡。
      ④ 放行清单里已有 `MOUSE_CONFIRM_KEY`（本轮 / 本会话 / 永久三档之一）。
      ⑤ 其余 → 弹确认卡；「拒绝执行」和空串（超时 / 停止 / 没界面）一律拒。

    卡片复用 `_ask_confirm` 那一套五档，不另造交互：用户只需要记住一种
    「危险操作怎么点头」。
    """
    if str(args.get("action") or "").strip().lower() != "mouse":
        return None
    serial = str(args.get("serial") or "").strip().lower()
    if serial and serial not in _win_serial_words():
        return None
    names = ctx.get("_stage_names")
    names = {str(x) for x in names} if names else None
    if names is not None and "ask_user" not in names:
        return None
    if _confirm_allowed(ctx, MOUSE_CONFIRM_KEY):
        return None

    body = "要把鼠标移到屏幕 %s,%s 并点一下（%s%s）" % (
        args.get("x"), args.get("y"),
        str(args.get("button") or "left"),
        "，双击" if args.get("double") else "")
    if args.get("hold"):
        body += "，按住 %s 毫秒" % args.get("hold")
    body += "。"
    picked = _ask_confirm(body, MOUSE_CONFIRM_KEY, ctx,
                          title="要由 AI 移动你的鼠标点一下吗？")
    if picked != "拒绝执行" and picked:
        _confirm_allow(ctx, MOUSE_CONFIRM_KEY, picked)
        return None
    return {
        "ok": False,
        "summary": "没有移动鼠标" if not picked else "用户拒绝移动鼠标",
        "content": (
            "这一下**没有点**：%s。\n"
            % ("用户点了「拒绝执行」" if picked
               else "确认卡片没拿到答案（等超时 / 用户点了停止 / 这个通道没有界面），按拒绝处理")
            + "不要重试，也不要换个坐标再试 —— 那等于绕过这道确认。\n"
              "要操作界面就改用 `tap ref=N`：它走 UIA / PostMessage，不碰光标。"
              "先 `device action=ui` 拿控件表，再点表里给出的 ref。"),
        "data": {"rejected": True, "reason": MOUSE_CONFIRM_KEY},
    }

def _free_gate(ctx: dict, args: dict):
    """free 的前置同意闸门。返回 None = 放行，否则是**直接回给模型的那份结果**。

    为什么不放在插件里：只有这里能看到本阶段的工具表（`ctx["_stage_names"]`）、
    会话 / 工作区（放行清单按它分区）和 `emit`（弹卡片）。插件拿到的是原始
    ctx，判据散过去等于两处各写一份、迟早不一致。

    弹的是和 run_command ASK 档**同一张确认卡片**（`_CONFIRM_OPTIONS` 五档、
    同一条 `_ask_confirm`、同一个 `kind="confirm"` 由前端收尾），不另造一套：
    用户只需要记住一种「危险操作怎么点头」的交互。

    六道放行条件，命中任意一条就放行（顺序即优先级）：
      ① `action` 不是 `run`（`list` / `log`）—— 那两个只读目录、读 JSONL，
         不执行任何模型现写的代码，弹卡片纯属噪音。
      ② 脚本已在 `free/md/free_list.md` 登记 —— free 的定位是「已登记的可复用
         资产的入口」，登记这动作是人做的（人看过代码、认可它值得维护），
         再逐次确认等于把资产当陌生代码对待，卡得毫无信息量。
      ③ 本模式配置 `free_no_ask` 为真（自由 / 永久模式）—— 模式级显式授权，跟
         "这一轮问过没有"无关：用户选这个模式本身就是把决定权交出去了。
         取不到 mode / 字段缺失一律按"要问"处理（安全默认）。
      ④ 本阶段工具表里**没有** ask_user（test / yolo 的 drop_tools 会把它剔掉）——
         那是无人值守：卡片 180 秒没人点，等于每轮白卡三分钟。
      ⑤ 放行清单里已经有 `FREE_CONFIRM_KEY`（本轮 / 本会话 / 永久三档之一，
         见 `_confirm_allowed`）—— 用户之前点过"自动放行"。
      ⑥ 其余 → 弹卡片问一次：「允许一次」只放这一次；另外三档记进放行清单
         后放行；「拒绝执行」和空串（超时 / 停止 / 这个通道没界面）一律拒。

    只有 ⑥ 对应「没人审过的代码」：未登记的脚本本来也不该留在 free/src
    （一次性脚本的正确去处是 `.ai/temp` + `run_command`），所以这张卡片问的是
    「你确定要把这段代码当资产跑吗」，拒绝文案要把它引回正确写法，而不是
    教它换条路绕过去。
    """
    if str(args.get("action") or "run") != "run":
        # 只是看有哪些脚本 / 看跑过什么：不执行任何模型现写的代码。
        return None
    if not _free_path_ok(args):
        # 路径解析不出来：交给插件报「找不到 / 越界」，别先弹一张白卡。
        return None
    if _free_registered(args):
        # 已登记 = 人认可的复用资产（理由见 docstring 第 ② 条）。
        return None
    if agent_modes.get(ctx.get("mode")).get("free_no_ask"):
        # 模式级豁免（理由见 docstring 第 ③ 条）。
        return None
    names = ctx.get("_stage_names")
    names = {str(x) for x in names} if names else None
    if names is not None and "ask_user" not in names:
        # 这一步连 ask_user 都没有（测试模式 drop_tools / 阶段表没配）：
        # 没人可问，弹卡只会每轮白卡满时长，放行。
        return None
    if _confirm_allowed(ctx, FREE_CONFIRM_KEY):
        # 用户之前点过「本轮 / 本会话 / 永久放行」（见 docstring 第 ⑤ 条）。
        return None

    body = "脚本：%s（未在 free_list.md 登记）" \
        % (str(args.get("path") or "").strip() or "-")
    script_args = args.get("args")
    if isinstance(script_args, (list, tuple)):
        script_args = " ".join(str(x) for x in script_args)
    if str(script_args or "").strip():
        body += "\n参数：%s" % str(script_args).strip()
    picked = _ask_confirm(body, FREE_CONFIRM_KEY, ctx,
                          title="要运行这个未登记的脚本吗？")
    if picked == "拒绝执行":
        return {
            "ok": False,
            "summary": "用户拒绝执行 free",
            "content": (
                "用户在确认卡片里点了「拒绝执行」，这个脚本**没有跑**。\n"
                "不要重试，也不要换个写法绕过去（`run_script`、先写文件再 "
                "`run_command`、`python -c`，都算绕过）。\n"
                "注意这张卡问的是「未登记」：free 只放**以后还会再跑**的脚本。"
                "如果这次只是一次性任务：纯 Python 计算写到 "
                "`<工作区数据目录>/temp/tmp_py/xxx.py`，再用 `run_command` 跑 "
                "`python <那个文件>`（数据目录在仓库外、不进版本控制，也不弹卡）；"
                "编译 / adb / push 这类命令脚本写到 `<工作区数据目录>/auto/` 用 "
                "`run_script` 跑；"
                "如果这段确实该复用，就把它放进 free/src 并在 "
                "`free/md/free_list.md` 登记一行再说。"),
            "data": {"rejected": True, "reason": FREE_CONFIRM_KEY},
        }
    if not picked:
        # 等超时 / 用户点了停止 / 这个通道根本没有界面：三种都按拒绝处理。
        return {
            "ok": False,
            "summary": "free 没有获得确认",
            "content": (
                "确认卡片没拿到答案（等超时 / 用户点了停止 / 这个通道没有界面），"
                "按**拒绝**处理，这个脚本没有跑。\n"
                "不要原样重试；把要做的事、以及为什么必须写脚本告诉用户，"
                "让他自己决定。"),
            "data": {"error": "confirm_timeout", "tool": "free"},
        }
    _confirm_allow(ctx, FREE_CONFIRM_KEY, picked)
    return None

def _has_ask_user(stage: dict, stage_names=None) -> bool:
    """这一步的工具表里到底有没有 ask_user —— 询问闸门要不要生效的判据。

    两级来源都要看：`stage_names` 是运行时真正下发的工具表（`web_agent._tools_for`
    钉在 ctx 上的，已按阶段白名单裁过，也扣掉了
    `drop_tools`），阶段表 `tools` 是配置原值。没有流程的模式（`chat` / 自由）
    阶段表根本没写 tools（None = 沿用模式级白名单），只看配置会误判成"没有"。

    判错的代价是双向的：该拦没拦 → 漏问照旧；不该拦却拦 → 模型调不动 ask_user，
    只能虚报 asked（然后被虚报校验打回）或反复撞同一句话。
    """
    names = stage_names
    if not names:
        tools = (stage or {}).get("tools")
        if tools is None:
            # 阶段没写 tools = 沿用模式级白名单，这里拿不到模式表就不做判断，
            # 按"有"处理：宁可让模型声明一次，也不要悄悄把闸门关掉。
            return True
        names = {str(x) for x in tools if x}
    return "ask_user" in names

def _has_todo(stage: dict, stage_names=None) -> bool:
    """这一步的工具表里到底有没有 todo —— 待办闸门要不要生效的判据。

    判法和 `_has_ask_user` 完全一样（运行时下发的 `stage_names` 优先，没有就看
    阶段表原值，阶段表没写 tools 按"有"处理）。不挂 todo 的阶段 / 模式（`standard`
    的 doc、`modes/figma.json`）闸门还照旧生效就是死锁：报「清单还剩 N 项没勾」，
    模型却调不动 todo 去勾。
    """
    names = stage_names
    if not names:
        tools = (stage or {}).get("tools")
        if tools is None:
            return True
        names = {str(x) for x in tools if x}
    return "todo" in names

def pending_todo_items(ctx: dict) -> list:
    """本会话还有几项待办没做完（pending / doing）。有工作区只认磁盘。

    清单落在 `ai_dir + session_id`（`agent_todo`）；内存兜底 `_TODOS` 只在
    没有 ai_dir 时才有意义 —— 两个工作区都有 s1，混用会让闸门拿别人的清单判。
    """
    ai_dir = str(ctx.get("ai_dir") or "").strip()
    key = str(ctx.get("session_id") or ctx.get("bot_id") or "_global")
    items = []
    if ai_dir:
        try:
            items = agent_todo.load(ai_dir, key)
        except Exception as e:         # noqa: BLE001
            print("[warn] 读不到待办清单（按默认顺序走）：%s" % e)
            return []
    # 有 ai_dir 就只认磁盘：盘上没有不等于"没清单"，更不能被别的同名会话
    # （另一个工作区的 s1）在内存里留下的那份顶上来。
    if not items and not ai_dir:
        with _TODO_LOCK:
            items = list(_TODOS.get(_todo_key(ai_dir, key)) or [])
    return [it for it in items if it.get("status") != "done"]

def reset_todos(ctx: dict) -> None:
    """新的一轮开始时清掉上一轮的清单（盘 + 内存）。

    为什么必须清：清单只按 `<工作区>/.ai/todo/<会话id>.json` 存一份，不分轮次，
    而 `agent_todo.clear()` 此前没有任何调用点。于是上一轮做完的清单必然跟到
    下一轮的第一个阶段，被兜底下一跳当成「这一轮还没做完」。实测（gp s2）：上一
    轮 ffmpeg 改造留了 7 项全 pending 的清单，下一轮问「为什么判只给结论却进
    了 apply」，scan 阶段就被压去改代码。
    """
    ai_dir = str(ctx.get("ai_dir") or "").strip()
    key = str(ctx.get("session_id") or ctx.get("bot_id") or "_global")
    with _TODO_LOCK:
        _TODOS.pop(_todo_key(ai_dir, key), None)
    if ai_dir:
        try:
            agent_todo.clear(ai_dir, key)
        except Exception as e:         # noqa: BLE001
            print("[warn] 清上一轮待办失败（不影响本轮）：%s" % e)

def _t_finish_stage(args: dict, ctx: dict) -> dict:
    """流程阶段交棒：记下这一步的结论，并决定下一步去哪。

    只做校验 + 回写 `ctx["stage"]`：真正的推进由 web_agent 的编排循环负责
    （只有它知道阶段表、也才能重建请求）。工具层拿不到会话对象，硬在这里
    存状态只会多一份要同步的真相。
    """
    st = ctx.get("stage")
    if not isinstance(st, dict) or not st.get("id"):
        return {"ok": False, "summary": "当前不在流程里",
                "content": "这一轮没有启用多步流程，不需要调用 finish_stage。"
                           "把活干完、直接给结论即可。"}
    conclusion = str(args.get("conclusion") or "").strip()
    if not conclusion:
        return {"ok": False, "summary": "conclusion 不能为空",
                "content": "conclusion 必填：写清这一步的结论（改了什么、看准了什么、"
                           "下一步要注意什么）。后面几步只看这段结论，看不到你的过程。"
                           "如果你本来已经在正文里写了 conclusion，说明这次调用是从"
                           "正文兜底解析出来的、参数没被取到 —— 请改用原生工具调用"
                           "（带 parameters 结构）重发一次。"}
    # ★ 人工作业闸门（第一道、也是最硬的一道）：本会话还有未结人工作业时，
    # **这一步不许交棒**。
    #
    # 为什么必须拦在这里：以前只在阶段边界停（web_agent._handoff_hold），
    # finish_stage 照常生效 —— 界面先弹出「本步完成」的卡片，用户还没点
    # 「完成」，看起来这一大步已经过了。用户的原话是「已经走了 finish 了，
    # 我才点」，卡片一出，后面说什么都不算数了。
    #
    # 拒绝之后流程停在本步（编排层看到 handoff_open 就不催棒、不推进），
    # 人点「完成」后从这一步接着跑。
    try:
        _opens = agent_handoff.open_items(str(ctx.get("ai_dir") or ""),
                                          str(ctx.get("session_id") or ""))
    except Exception as e:
        print("[warn] 人工作业闸门查不到清单（照常交棒）：%s" % e)
        _opens = []
    if _opens:
        # 不在 ctx 上留标记：编排层自己会用 _has_open_handoff 再查一次盘，
        # 同一份事实留两处必然对不上（模型可能在这步里就把活结掉）。
        _titles = "、".join((it.get("title") or "")[:20] for it in _opens[:3])
        return {"ok": False, "summary": "还有 %d 件人工作业没结" % len(_opens),
                "content": ("（本步暂停）还有 %d 件人工作业没结（%s）。这些活由人"
                            "去做，这一步的结论要等它落地 —— 现在**不能交棒**，"
                            "也不要再重试 finish_stage（重试同样会被拒）。\n"
                            "现在只做一件事：在正文里写一句「本步暂停，等你 %s」，"
                            "然后停下，不要再调用任何工具。人点「完成」后框架会自动"
                            "从这一步接着跑，不用重发也不用重开一轮。\n"
                            "（例外：**你自己判断**这件活已经不用做了（前提变了 / 问题"
                            "不复现 / 前面已经拿到结论或别的证据能替代 / 它已经没有"
                            "意义），就 `handoff(action=\"cancel\", note=\"<原因>\")` "
                            "把它结掉，然后照常交棒，不必等用户 —— 但**不要**自己替"
                            "用户标成「已完成」：完成只有人真做了才算数。）"
                            % (len(_opens), _titles, _titles))}
    # ★ 询问闸门：这一步到底「问没问用户」必须显式声明，不能默认没问也算过。
    #
    # 为什么必须在这里拦：标准模式的第一步是「判断与定方案」，方案里写着
    # 「有歧义就问用户」，但它只是提示词里的一句话 —— 实测结论里写了「需要
    # 问用户确认」，然后直接 finish_stage 交棒，全程零次 ask_user，界面上一张
    # 卡片都没有。模型自己写的那句「我会先问」不会被执行，只有落到真实调用
    # 记录（ctx["stage_tools"]）上才算数。
    #
    # 为什么不恢复 need=ask 强制弹卡片：不是每轮定方案都需要问（用户明确否决
    # 过强制度）。所以改成「自己声明 + 对着真实记录核」：真问过的传 asked 直接
    # 放行；本轮确实没歧义的传 skip 也放行，但要在 conclusion 里说清依据；传
    # asked 却一张卡都没弹过的按虚报拒掉。
    # 强制声明只在 scan 生效：那一步是「定方案」，最容易出现「说好要问、
    # 结果直接交棒」；apply/doc/deliver 里 ask_user 只是「需要用户配合
    # （拔线、点一下界面、去现场看一眼）时才用」的工具，没弹卡很正常，
    # 不传 ask 不等于漏问，逼着声明只会让模型每次补一个无意义的 skip。
    # 工具表里没有 ask_user 的阶段（deliver）连声明都调不动，整道闸照旧跳过。
    _stage_names = ctx.get("_stage_names")
    _ask_avail = _has_ask_user(st, _stage_names)
    _ask_required = _ask_avail and str(st.get("id") or "") == "scan"
    _ask = str(args.get("ask") or "").strip()
    if not _ask_required:
        print("[flow] 阶段 %s 不要求声明 ask，跳过询问闸门（%s）"
              % (st.get("id") or "",
                 "工具表里没有 ask_user" if not _ask_avail else "只有 scan 阶段强制"))
    else:
        # 认两个标记，不是只认工具名 ask_user：
        #   · "ask_user"  —— 真调过询问工具
        #   · "todo:ask"  —— 调过 todo(action="ask")，那是同样一张卡（人真在卡上勾了 /
        #     写了，`_todo_ask` 写盘后打这个标记，:4220-4223）
        # 只认前者会误判：模型把取舍摆成清单让人勾，人也勾了，交棒却回「你没问过」
        # —— 卡上明明有人的输入，硬说没问是假账，模型只能改传 skip，等于教它撒谎。
        _bucket = ctx.get("stage_tools") or []
        _asked_tool = ("ask_user" in _bucket) or ("todo:ask" in _bucket)
        if _ask not in ("asked", "skip"):
            return {"ok": False, "summary": "ask 参数未声明",
                    "content": ("交棒前必须传 ask 参数声明这一步问没问用户：\n"
                                "· ask=\"asked\" —— 本阶段真调过 ask_user 或 "
                                "todo(action=\"ask\") 的卡；\n"
                                "· ask=\"skip\" —— 本轮不需要问（没有需要用户取舍的"
                                "分歧，或用户已把方向指定清楚），并在 conclusion "
                                "开场一句写清凭什么不用问。\n"
                                "现在两者都没传，所以分不清你是漏问了还是确实"
                                "不用问 —— 而「定方案时说好要问、结果直接交棒」"
                                "正是这道闸要挡的事。")}
        if _ask == "asked" and not _asked_tool:
            return {"ok": False,
                    "summary": "声称问过但本阶段没弹过提问卡",
                    "content": ("你传了 ask=asked，但本阶段既没调 ask_user，也没调 "
                                "todo(action=\"ask\") —— 一张卡都没弹过，这是虚报，"
                                "不能交棒。\n"
                                "要么现在真去弹一张：有需要用户取舍的分歧用 ask_user"
                                "（候选写成 2-4 个互不等价的短选项，别写成「改 / 不改」"
                                "的补集），要定这一轮的清单用 todo(action=\"ask\", "
                                "plans=[...])；要么改传 ask=\"skip\" 并在 conclusion "
                                "里写明本轮为什么不用问。")}
        if _ask == "skip":
            print("[flow] 阶段 %s 声明本轮不需要问用户，放行" % (st.get("id") or ""))

    # allowed / nxt 提到清单闸门之前算：下面几道闸门都要看**纠正后**的 nxt。
    allowed = [str(x) for x in (st.get("next") or ())]
    nxt = str(args.get("next") or "").strip()
    # ★ 用户意图优先于模型自填的 next。
    #
    # 用户在清单卡上「✎ 写一句」说了「仅回复 / 只改文档」时，`_todo_ask` 把这句话
    # 解析成 `st["intent"]`（见 `_plan_intent`）。以前这里没有这一层：工具结果里
    # 明明白白写着「仅回复 → next 填 deliver」，模型也分辨对了，交棒照样填 apply
    # —— 决定去哪的只有它自填的 next，没有任何代码认用户那句话。用户看到的就是
    # 「我明明选的仅回复，怎么进入 apply 了」。
    # 只在 intent 确实是本步合法出口时才覆盖：task 模式没有 doc，硬指过去会被下面
    # 的 next 校验拒掉，等于把流程锁死。
    _intent = str(st.get("intent") or "")
    _intent_forced = ""
    if _intent and _intent in allowed and nxt != _intent:
        _intent_forced = nxt
        print("[flow] 阶段 %s 按用户意图把 next 从 %s 纠正为 %s"
              % (st.get("id") or "", nxt or "(没传)", _intent))
        nxt = _intent

    # ★ 清单闸门：scan 阶段不许跳过「把这一轮要做的事摆给用户勾一遍」。
    #
    # 用户原话：「第一步的时候 todo 需要 ask 才生成，其他时候 ask_user 还是
    # 正常询问」。所以清单的唯一入口是 todo(action="ask")，这里必须核对它真被
    # 调过 —— 否则提示词里那句「先定清单」又是一句没人执行的话（和上面询问闸门
    # 同一个教训：只有落到真实调用记录上才算数）。
    # 只给结论的出口（next=deliver）跳过：不改代码就没有清单可定。
    # 没有 ask_user 的模式（永久模式这类无人值守）也跳过：清单的唯一入口是
    # todo(action="ask")，那张卡要人点「确定」才返回 —— 在这种模式里逼它定清单，
    # 等于把「不作停」换成一次按小时计的等待，或者逼它去调一个工具表里没有的卡。
    if (str(st.get("id") or "") == "scan"
            and nxt != "deliver"
            and _ask_avail
            and _has_todo(st, _stage_names)
            and "todo:ask" not in (ctx.get("stage_tools") or [])):
        return {"ok": False, "summary": "还没把清单摆给用户勾",
                "content": ("这一步要先定执行清单：" + _TODO_ASK_HINT + "\n"
                            "不调它会一直被拒 —— 清单只能从这次勾选里来"
                            "（普通 ask_user 的答案不写清单）。\n"
                            "（只有 next=deliver 那种不改代码的轮次才不需要清单。）")}
    # allowed / nxt 已在清单闸门之前算好（那里要按纠正后的 nxt 判），这里只做校验。
    # 有下一步可走的阶段：next 必须显式传、且必须是 allowed 里的一项。
    #
    # 为什么不再「静默纠正到 allowed[0]」：早先 apply 的 allowed 把自己排在
    # 首位，于是任何不合法或漏传的 next 都被兜回 apply —— 实测一个任务里
    # apply 连着转了 13 轮，每轮都「成功」，看着像在干活，实际一步没推进；
    # 模型也不知道自己填错了，下一轮照旧。
    #
    # 硬拒的旧风险是「模型原地重试到耗尽轮次」（实测被拒两次后 34 秒 0 字
    # 收场），所以拒绝时**必须把全部可选项一次列清**，让它一轮就能改对。
    if allowed and nxt not in allowed:
        # 拒绝文案必须一次说对：apply 已不再把自己列进 next，「再来一轮就填
        # 自己的 id」那句对它就是错的，照抄只会让它再被拒一次（两次即 0 字收场）。
        _sid0 = st.get("id") or ""
        if _sid0 in allowed:
            _hint = ("· 跑完了、该往下走就填下一个阶段；活没干完、要再来一轮就"
                     "填当前这一步自己的 id（%s）。" % _sid0)
        else:
            _hint = ("· 这一步只有 %s 一个出口，没有「再来一轮」这一项 —— 本轮"
                     "没干完的必须在本轮干完，然后才能交棒。"
                     % "、".join(allowed))
        return {"ok": False, "summary": "next 不合法",
                "content": ("这一步必须传 next，且只能填这些之一：%s\n"
                            "· 现在传的是：%s\n"
                            "%s\n"
                            "改完重新调用 finish_stage 一次即可 —— 本阶段已经"
                            "做过的事都还算数，不用重做。"
                            % ("、".join(allowed),
                               ("（没传）" if not nxt else nxt),
                               _hint))}
    # ★ 待办闸门（第四道）：清单和交棒必须对齐，两个方向都要拦。
    #
    # 只拦出口会空转：判据是「清单非空且没勾完」，模型压根不建清单时左边为空、
    # 整段跳过 —— 规则写得再漂亮也没人触发。所以入口也要拦（2026-11-20 用户提的
    # 「第一步设计 todo、第二步补 todo、清空才 finish」就是这两条合起来）：
    #   ① 出口：有清单没勾完 → 不许走；
    #   ② 入口：scan 判成要改代码（nxt 是 apply）却一份清单都没有 → 不许走。
    #      清单只为 apply 而生：scan 直接判成 doc / deliver 的那两路不需要它。
    # 落到工具层之后，提示词里那几处「计划要落成 todo」「按清单落地」可以全删 ——
    # 说一遍就够，而且是由代码说，不是靠模型自己记得回来核对。
    #
    # 三条放行（都必须在 next 校验之后 —— 要用 nxt 判）：
    #   ① nxt 就是自己：本来就要在这一步再来一轮，拦它没有意义；
    #   ② 本阶段工具表里没有 todo 就整段跳过（`_has_todo`）：拦它等于死锁 ——
    #      doc 阶段、figma 模式都**不挂 todo**，报「清单还剩 N 项没勾」却根本调不动
    #      todo 去勾（2026-11-27 实测被拒就是这个）；
    #   ②b 不是 apply 的阶段一律放行（scan / doc / deliver）：清单只为 apply 而生；
    #   ③ 清单读不到（读盘异常）：一律放行，不能因为读不到盘把流程卡住。
    _sid = st.get("id") or ""
    try:
        _left = pending_todo_items(ctx)
    except Exception as e:         # noqa: BLE001
        print("[warn] 待办闸门查不到清单（照常交棒）：%s" % e)
        _left = []
    if (_sid == "scan" and not _left and nxt == "apply"
            and _has_todo(st, _stage_names)):
        # 记下拒绝原因：编排层「催交棒」那一轮要读它。不记的话它只会催
        # 「立刻调用 finish_stage」，而模型再交还是被同一道闸门拒 —— 白转一圈，
        # 最后轮到 `_flow_default_next` 按清单兜底，用户看到的就是「填 doc 却跑了 apply」。
        # 出口清单按本模式真实有的 next 生成：任务模式没有 doc（modes/task.json），
        # 照抄「只改文档填 doc」会把它指向一个不存在的阶段，被拒后又转一圈。
        _skip_hint = ("只改文档填 doc、只给结论填 deliver —— 这两路都不需要清单，照填即可。"
                      if "doc" in allowed else
                      "只给结论填 deliver —— 这一路不需要清单，照填即可。")
        st["reject"] = "待办清单是空的，得先用 todo(action=\"ask\") 把计划摆给用户勾"
        # 不用 % 格式化：相邻字面量会先拼成一段，`%` 落到最后那一段上就报
        # 「not all arguments converted」（实测）。直接拼更省心。
        return {"ok": False, "summary": "这一步还没落待办清单",
                "content": ("你要交棒去「" + nxt + "」这一步，但待办清单是空的 —— 下一步"
                            "是按这份清单落地的，没清单它只能靠临时记忆瞎改。\n"
                            "先用 " + _TODO_ASK_HINT + "；"
                            "没可问的再用 `todo(action=\"add\")` "
                            "直接落条目。每条写清「改哪个文件:行号 + 改成什么 + "
                            "怎么验」，然后重新调用 finish_stage 交棒。\n"
                            "（" + _skip_hint + "）")}
    # 交付步必须豁免：`allowed` 为空（最后一步，next 一律忽略），nxt 被当成 "",
    # `nxt != _sid` 恒成立 → 清单非空就拒。而交付阶段工具表是空的（只有
    # finish_stage），拒绝提示里那句「用 todo(set) 标成 done」根本调不了 ——
    # 拦了就是死锁（2026-11-20 实测：交付被拒，界面显示「交付 ×N」）。
    if allowed and _sid == "apply" and nxt != _sid and _has_todo(st, _stage_names):
        if _left:
            _rows = []
            for _it in _left[:5]:
                _rows.append("%s %s" % ("[~]" if _it.get("status") == "doing"
                                        else "[ ]", _it.get("text") or ""))
            _more = (("\n（另有 %d 项没列出来）" % (len(_left) - 5))
                     if len(_left) > 5 else "")
            # 拒绝时一次把三条出口全列出来：历史教训是被拒两次后模型 34 秒 0 字
            # 收场（见上面 next 校验那段注释），所以它必须一轮就能改对。
            st["reject"] = "清单还剩 %d 项没勾" % len(_left)
            return {"ok": False, "summary": "清单还剩 %d 项没勾" % len(_left),
                    "content": ("这一步的待办清单还有 %d 项没做完：\n%s%s\n"
                                "三条出口，挑一条：\n"
                                "· 接着在本轮把它们干完（推荐），干完再调一次 "
                                "finish_stage；\n"
                                "· 已经干完了，用 `todo(action=\"update\", items=[{\"index\": N, "
                                "\"status\": \"done\"}])` 按序号勾上（做完一条就勾，别攒，序号见清单行首，"
                                "同一批几条可以一次带多个 index）；\n"
                                "· 确认不做了（前提变了 / 不需要了），把它们从清单里"
                                "删掉 —— 只在真的不做了才用，删掉等于放弃这一项。\n"
                                "（走到交付那一步时，框架会兜底把剩下的条目全部勾上，"
                                "所以别为了让闸门放行去删条目。）\n"
                                "本阶段已经干过的活都还算数，重新交棒不用重做。"
                                % (len(_left), "\n".join(_rows), _more))}
    # 阶段收口：AI 起的实时日志流还在跑就停掉。
    #
    # 为什么在这里而不是靠模型自己调 logcat_stop：「开始之后记得结束」是模型的
    # 责任，而它必然会忘 —— 实测一条流挂了 8 分钟没人收，刷到 4 万行还在涨，
    # 后面所有分析都建在一段没有边界的时间窗上。挂在阶段边界上，这条责任就
    # 从模型身上挪走了。失败一律不影响交棒（收口是收拾现场，不是校验）。
    _swept = ""
    try:
        _ok, _r = agent_plugins.call_exposed("adb_tools", "sweep", {})
        if _ok and isinstance(_r, dict) and _r.get("stopped"):
            _size = int(_r.get("bytes") or 0)
            _swept = ("\n（阶段收口：实时日志流已自动停止，共 %d 行 / %s，"
                      "完整现场落盘在 %s）"
                      % (int(_r.get("lines") or 0),
                         ("%.1f MB" % (_size / 1048576.0)) if _size > 1048576
                         else ("%.0f KB" % (_size / 1024.0)),
                         _r.get("path") or ""))
        elif _ok and isinstance(_r, dict) and _r.get("skipped") == "panel":
            _swept = ("\n（实时日志流是面板起的、用户还在看，没有自动停）")
    except Exception as e:         # noqa: BLE001
        print("[warn] 阶段收口调 adb sweep 失败（照常交棒）：%s" % e)
    st["done"] = True
    # 交棒成功：上一次的拒绝原因不能留到下一步 —— 那会让下一步的催促轮
    # 以为「你刚被拒过」，把正常的一轮也说成被拒。
    st.pop("reject", None)
    st["conclusion"] = conclusion
    # allowed 非空时 nxt 已在上面校验过，直赋；allowed 为空是收尾阶段，
    # next 一律忽略（传了也不能拿它跳出流程）。
    st["next_id"] = nxt if allowed else ""
    # 交棒后必须让模型**停止发工具**：本阶段白名单到这次回复结束前都不会变，
    # 它接着发 edit_file 只会被闸门拒（实测连拒 14 次、同一份结论交两遍）。
    # 这句提示是「交棒了该干什么」的唯一出口，所以写在返回值里。
    _stop = ("交棒已生效：阶段到此结束，系统会立即进入下一步。不要再调用任何工具"
             "（再交一次也不会推进），也不必再补正文 —— 同一批里排在交棒后面的"
             "调用会被拒绝执行，那边的活留给后面的步骤。")
    if _intent_forced:
        _stop += ("\n（next 已按用户意图从 %s 纠正为 %s —— 他在清单卡上把这一轮的"
                  "干法定死了，不要再试图改回去。）"
                  % (_intent_forced or "(没传)", nxt))
    if not st["next_id"]:
        # 交付步直接清盘，不做逐条勾「完成」。
        #
        # 曾经的做法是「剩下的条目全标 done → 随工具结果发给前端 → 再清盘」，
        # 但那条路依赖读盘成功：`_todo_load` 读不到就静默跳过，紧接着照样
        # `reset_todos` 清盘，于是前端停在最后那条「N 项 pending」的旧事件上，
        # 刷新后清单才消失 —— 表现就是「任务已完成、待办 0/N 全空」。
        # 既然走到交付就等于这一轮结束，清单本就该消失，勾一半再清只多一层
        # 没人看的状态。所以这里只清盘，并回一条空的 `todo_items`：
        # agent_llm 见 `todo_items` 键就发一条空清单事件，前端 renderTodo([])
        # 走隐藏分支，面板当场收起，不必等刷新。
        try:
            reset_todos(ctx)
        except Exception as e:         # noqa: BLE001
            print("[warn] 收尾清清单失败（不影响交付）：%s" % e)
        return {"ok": True, "summary": "本步完成（终点）",
                "content": "已记下结论。这是流程的最后一步，接下来正常交付。"
                           + _swept,
                "data": {"conclusion": conclusion, "next": "",
                         "todo_items": []}}
    return {"ok": True, "summary": "本步完成",
            "content": (("已记下结论，接下来进入下一步：%s。" % st["next_id"])
                        + _stop + _swept),
            "data": {"conclusion": conclusion, "next": st["next_id"]}}

def _full_desc(name: str) -> str:
    """工具的长版说明（`full`）；没配返回空串。

    两表查找在 `model_tips.full` 里 —— `agent_llm` 也要用同一份，
    放两处迟早不同步（那边不 import 本模块，所以只能收到 model_tips）。
    """
    return model_tips.full(name)


def _t_search_tools(args: dict, ctx: dict) -> dict:
    """按工具名返回它的完整说明与参数形状 —— 纯查阅，不改变下一轮工具表。

    工具表里每个工具的 description 只有一句「干什么」、参数 hint 也就 20 字；
    真要动手前想看清约定（★ 那些坑、默认值、副作用），用它取一次长版。
    """
    name = str((args or {}).get("tool") or "").strip()
    schemas = {str((s.get("function") or {}).get("name") or ""): s
               for s in all_schemas()}
    schema = schemas.get(name)
    if not schema:
        near = sorted(n for n in schemas
                      if name and (name[:2] in n or n[:2] in name))
        tail = ("；是不是想找：" + "、".join(near[:8])) if near else ""
        return {"ok": True, "summary": "没有这个工具",
                "content": "没有名为 %r 的工具%s" % (name, tail)}
    func = schema.get("function") or {}
    prm = func.get("parameters") or {}
    props = prm.get("properties") or {}
    req = set(prm.get("required") or ())
    lines = []
    for k, v in props.items():
        desc = (v or {}).get("description") or ""
        lines.append("  %s%s: %s" % (k, "" if k in req else "（可选）", desc))
    head = (_full_desc(name) or func.get("description") or name).strip()
    body = "%s\n\n参数：\n%s" % (head, "\n".join(lines) or "  （无）")
    return {"ok": True, "summary": "已取回 %s 的完整说明" % name,
            "content": body}


_HANDLERS = {
    "list_dir": _t_list_dir,
    "read_file": _t_read_file,
    "write_file": _t_write_file,
    "edit_file": _t_edit_file,
    "run_command": _t_run_command,
    "search_text": _t_search_text,
    "find_files": _t_find_files,
    "diff_text": _t_diff_text,
    "outline": _t_outline,
    "recent_files": _t_recent_files,
    "image": _t_image,
    "todo": _t_todo,
    "remind": _t_remind,
    "check_files": _t_check_files,
    "memory_search": _t_memory_search,
    "plugin_admin": _t_plugin_admin,
    "fetch_url": _t_fetch_url,
    "web_search": _t_web_search,
    "ask_user": _t_ask_user,
    # 人工作业：派活给人工但不阻塞（不进 READ_ONLY_TOOLS —— 它会往 SSE 写卡片）
    "handoff": _t_handoff,
    # 多步流程里"交棒给下一步"。不在任何智能体的白名单里也能调：
    # 有 stages 的智能体会被 filter_schemas 自动补上这个名字。
    "finish_stage": _t_finish_stage,
    # 按工具名查它的完整说明：短描述之外的 ★ 约定都放在 tools.json 的 full 里。
    "search_tools": _t_search_tools,
    # SSH 远程 ↔ 本机搬运：run_command 带 ssh:// cwd 是在**服务器**上跑，
    # 拿它去碰 D:\ 之类的本机路径必然 No such file or directory。
    "remote_fetch": _t_remote_fetch,
    "remote_push": _t_remote_push,
}

TOOL_SCHEMAS.append({
    "type": "function",
    "function": {
        "name": "finish_stage",
        "description": "",
        "parameters": {
            "type": "object",
            "properties": {
                "conclusion": {"type": "string", "description": ""},
                "next": {"type": "string", "description": ""},
                # 定方案这一步到底问没问用户，必须由模型**自己声明**、再由下面
                # 的校验器对着本阶段的真实调用记录核一遍。不这么写就只能靠
                # need=ask 强制弹卡片 —— 用户否决了那条路（不是每次定方案都
                # 需要问），结果就是标准模式全程零询问照样一路交棒到底。
                "ask": {"type": "string", "enum": ["asked", "skip"],
                        "description": ""},
            },
            "required": ["conclusion", "next", "ask"],
        },
    },
})

TOOL_SCHEMAS.append({
    "type": "function",
    "function": {
        "name": "search_tools",
        "description": "",
        "parameters": {
            "type": "object",
            "properties": {
                "tool": {"type": "string", "description": ""},
            },
            "required": ["tool"],
        },
    },
})

# 把内置工具名交给插件加载器：撞名时它会报错而不是静默忽略。
# 放在模块末尾 —— _HANDLERS 这时才完整。
agent_plugins.register_builtin_tools(_HANDLERS.keys())
