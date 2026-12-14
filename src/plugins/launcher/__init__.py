"""脚本运行插件。

移植自 D:/workspace/gu/vscode/launcher。原插件是编辑器标题栏上那个 ▶：
打开 .bat / .cmd / .ps1 点一下就跑，工作目录默认是脚本所在目录，
并且记住最近跑过哪些脚本。

web_agent 里已经有通用的 run_command，所以这里不重复造轮子，
只补上它缺的那几件事：
    * 按脚本类型挑解释器（.ps1 要用 powershell，.sh 要用 sh，.py 要用 python）
    * 工作目录自动落到脚本所在目录（原插件的默认行为）
    * 记住最近跑过的脚本，方便再来一次

界面上只有一个入口：编辑器标题栏的 ▶（打开 .bat/.cmd/.ps1/.sh/.py 时出现）。
活动栏那个 ▶ 图标已经去掉（列表形态没人用），但看历史仍然可以问模型
`run_script(action="recent")`。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil

import threading
import time

from .._shared import wspath   # 相对路径的基准是工作区根，不是进程 cwd
from .._shared import wsdata    # 插件数据目录统一在 <工作区>/.ai/temp/<插件名>/
from .._shared.proc import NO_WINDOW, run_stoppable

try:
    import ssh_workspace
except Exception:                 # noqa: BLE001  单独跑测试脚本时可能不在 sys.path
    ssh_workspace = None
try:
    import platform_compat
except Exception:                 # noqa: BLE001  同上
    platform_compat = None

NAME = "launcher"
DESCRIPTION = "运行脚本（.bat/.cmd/.ps1/.sh/.py），自动选解释器；编译/推送优先用它"

SCHEMA = {
    "type": "function",
    "function": {
        "name": "run_script",
        "description": (
            ""
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["run", "recent"],
                    "description": "",
                },
                "path": {"type": "string",
                         "description": ""},
                "args": {"type": "array", "items": {"type": "string"},
                         "description": ""},
                "cwd": {"type": "string",
                        "description": ""},
                "timeout": {"type": "integer", "description": ""},
            },
            "required": ["action", "path", "args", "cwd", "timeout"],
        },
    },
}

# 活动栏图标：声明了，但 **hidden=True** —— 不占活动栏，从底部 ⚙ 的「设置」
# 菜单里进（"▶ 脚本"）。
#
# 为什么留视图而不干脆删掉：「最近运行过的脚本」列表偶尔还要看一眼，删了
# 就彻底没入口了；但常驻一个 ▶ 图标确实没人点，活动栏还越来越挤。
VIEWS = [
    {"view": "script", "icon": "▶", "title": "脚本", "after": "files",
     "hidden": True},
]

# 前端资源（放 launcher/web/ 下）。只有声明了 ACTIONS/VIEWS 还不够 ——
# 按钮点下去要有实现，那些函数在这个 js 里。
WEB = {"js": ["script.js"]}

# 编辑器顶栏按钮。以前 `<button id="edRun">` 写死在 index.html，靠前端
# runnerOf() 查扩展名 + 手写 PLUGIN_DISABLED 判断来兜 —— 两条腿不一致，
# 插件禁了按钮还在。现在和 VIEWS 一样由插件声明，禁用即消失。
# when="script"：当前打开的是可执行脚本时出现（哪些算"可执行"由前端 RUN_EXT 定，
# 插件不需要懂文件类型）。
ACTIONS = [
    {"action": "run", "label": "▶ 运行", "title": "在下方终端里运行这个脚本",
     "when": "script", "order": 10},
]

EXPOSE = {
    "recent": "给界面用：返回 {scripts:[{path, name, lastRun, exitCode, count, remote}]}"
              "（按 count 降序；remote=True 表示这条是在 ssh:// 远程工作区上跑的）",
    "command_line": "给界面用（编辑器标题栏的 ▶）：算出在终端里执行这个脚本要敲什么",
    "mark": "给界面用：把脚本记进「最近运行」",
    "progress": "给界面用：正在跑的那次脚本的最后一行输出"
                "（{running, line, age, n, elapsed}），用来判断卡没卡住",
}

MAX_HISTORY = 30
MAX_TEXT = 20000
DEFAULT_TIMEOUT = 300

# 正在跑的那次脚本的「最后一行输出」。
#
# 为什么要这张表：do_run 是**同步**跑完才返回的，执行期间后端一条事件都不发，
# 前端卡片上只有入参。于是「编译到一半」和「卡死」在界面上完全一样。
# _reader 的 on_line 回调把最近一行写在这里，前端每秒 tick 时来问 progress()。
# key 用绝对路径；跑完（含停止 / 超时 / 抛异常）就摘掉，绝不留残留。
_PROGRESS = {}
_PROGRESS_LOCK = threading.Lock()
# 最近一次开始运行的是哪个：前端拿不到 path（工具卡片的 args 是压缩短串，
# 里面没有可解析的路径），只能问「最近开始的那次」。
_LAST = {"path": "", "t0": 0.0}

# 扩展名 -> 解释器。None 表示直接执行（Windows 下会走关联程序）
RUNNERS = {
    ".ps1": ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"],
    ".sh": ["sh"],
    ".bash": ["bash"],
    ".py": ["python3"],
    ".bat": None,
    ".cmd": None,
    ".exe": None,
}

# `.py` 的解释器名不写死：这台机器上叫什么、有没有，由 PATH 说了算。
#
# 以前表里固定 `python` —— 而 macOS 自带的是 `python3`，`python` 根本不存在
# （实测 PATH 里 `command -v python` 为空）。于是「本机跑一个 .py」永远报
# `[Errno 2] No such file or directory: 'python'`，被当成「脚本需要的解释器
# 可能没装」，跟脚本内容毫无关系。反过来也有只装了 `python`（Windows 常见、
# 老 python2 环境）而没 `python3` 的机器，所以不能一刀切成 python3。
# 按顺序探测，第一个在 PATH 里存在的就用；一个都没有就由调用方报错。
_PY_CANDIDATES = ("python3", "python")


def _pick_python() -> str:
    """PATH 里第一个能用的 Python 解释器名；都没有返回空串。"""
    for name in _PY_CANDIDATES:
        if shutil.which(name):
            return name
    return ""


def _runner_for(path: str) -> tuple:
    """返回 (命令行前缀, 错误信息)。"""
    ext = os.path.splitext(path)[1].lower()
    if ext not in RUNNERS:
        return None, (f"不认识的脚本类型：{ext or '(无扩展名)'}。"
                      f"支持：{'、'.join(sorted(RUNNERS))}")
    prefix = RUNNERS[ext]
    if ext == ".py":
        # 表里那个名字只是「首选」，实际用哪个由 PATH 决定；一个都没有就明确
        # 说清缺什么，别让调用方去看 subprocess 的 'No such file or directory'。
        py = _pick_python()
        if not py:
            return None, ("这台机器上没有 Python 解释器（PATH 里既没有 python3 "
                          "也没有 python）。装上再跑，或改用别的脚本类型。")
        prefix = [py]
    return (prefix or []), ""


# 编辑器接线：这些扩展名的文件在编辑器里显示 ▶ 运行。
#
# 直接由 RUNNERS 的键推出来 —— 以前前端 80-editor.js 里有一份**手抄**的
# RUN_EXT 数组，注释写着「和后端 RUNNERS 保持一致」，实际上加了新解释器就得
# 两边一起改，漏一边就是"能跑但按钮不出现"。现在只有一个真源。
EDITOR = {
    "run_exts": sorted(k.lstrip(".") for k in RUNNERS),
    "action": "run",          # 对应下面 ACTIONS 里那个按钮
}


def _decode(raw: bytes) -> str:
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _history_path(src: dict) -> str:
    """历史记录落在 `<工作区>/.ai/temp/launcher/scripts.json`。

    参数既可以是 ctx 也可以是 args：走 HTTP 时插件框架只给 payload、不给 ctx，
    它会往 payload 里塞一个 `workspace`（见 web_agent 的 call_exposed 调用处）。
    只看 ctx 的话，界面「最近运行过的脚本」会去读用户主目录下那份，永远空着。
    """
    s = src or {}
    ws = str(s.get("workspace") or "").strip()
    if not ws:
        ws = str((s.get("ctx") or {}).get("workspace") or "").strip()
    # ssh:// 工作区没有本地目录：`os.path.isdir("ssh://...")` 恒 False，
    # 掉到下面那句就整段回落用户主目录 —— gp 工程的「最近运行」于是读出一堆
    # 本机脚本，还和本机那份共用一个文件、互相覆盖。远程按工程各存一份。
    if wspath.is_remote(ws):
        return os.path.join(wsdata.data_dir(ws, "launcher"), "scripts.json")
    base = ws if ws and os.path.isdir(ws) else os.path.expanduser("~")
    # 统一在 .ai/temp 下（见 _shared/wsdata.py）。老位置是 `<工作区>/.ai/scripts.json`，
    # 里面可能还有用户要留的历史，第一次取路径时搬过来。
    return wsdata.migrate_file(
        os.path.join(wsdata.data_dir(base, "launcher"), "scripts.json"),
        os.path.join(base, ".ai", "scripts.json"))


def _load_history(ctx: dict) -> list:
    try:
        with open(_history_path(ctx), "r", encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("scripts") if isinstance(data, dict) else data
        out = [x for x in (items or []) if isinstance(x, dict)]
        # 存量记录没有 remote 字段（这版之前存的）。在这里按 path 补算一次，
        # 免得那些记录要各自重跑一遍才带上标记 —— 它们本来就是 ssh:// 的。
        for it in out:
            it.setdefault("remote", str(it.get("path") or "").startswith("ssh://"))
        return out
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []


def _save_history(ctx: dict, items: list) -> None:
    path = _history_path(ctx)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"scripts": items[-MAX_HISTORY:]}, f,
                      ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError:
        pass


def _remember(ctx: dict, path: str, exit_code) -> None:
    """记一次运行。同一个脚本只占一条，累加 `count`。

    去重按 path（同一脚本跑一百次也不该占一百条，MAX_HISTORY 只有 30），
    但把次数留在记录里 —— 这是「哪个脚本常用」的唯一数据源：每轮请求开头
    那行常用脚本（`agent_tools.core.script_freq_digest`）、recent 的排序都读它。
    """
    items = _load_history(ctx)
    key = os.path.abspath(path)
    old = {}
    keep = []
    for x in items:
        if os.path.abspath(x.get("path", "")) == key:
            old = x
        else:
            keep.append(x)
    keep.append({"path": path, "name": os.path.basename(path),
                 "lastRun": time.time(), "exitCode": exit_code,
                 # 远程脚本记下来源：recent 里本地和 ssh:// 是混着排的，
                 # 不标就只能靠看 path 前缀分辨，界面上完全看不出。
                 "remote": str(path).startswith("ssh://"),
                 "count": int(old.get("count") or 0) + 1})
    _save_history(ctx, keep)


def _runner_for(path: str) -> tuple:
    """返回 (命令行前缀, 错误信息)。"""
    ext = os.path.splitext(path)[1].lower()
    if ext not in RUNNERS:
        return None, (f"不认识的脚本类型：{ext or '(无扩展名)'}。"
                      f"支持：{'、'.join(sorted(RUNNERS))}")
    prefix = RUNNERS[ext]
    return (prefix or []), ""


def _plain_dir(p) -> str:
    """`ssh://user@host:port/abs` → 服务器上的 `/abs`。

    远程执行前必须过这一步：`cd ssh://dev@host:9400/home/dev/project` 在服务器上是
    「找不到这个目录」—— ssh:// 只是本工具表示工作区的写法，服务器不认识它。
    """
    s = str(p or "")
    if s.startswith("ssh://"):
        from urllib.parse import urlsplit
        return urlsplit(s).path or "/"
    return s


#: 远端能跑什么**不再由这里决定** —— 服务器可能是 Linux 也可能是 Windows，
#: 两张表分别在 `platform_compat.Platform.remote_runner()`（POSIX 默认）和
#: `RemoteWin.RUNNERS`（Windows）。这里原本写死 `{".sh": "sh", ...}`，等于
#: 假设「远程 = Linux」，于是 jv（Windows）上的 `.bat` 直接被判「跑不了」。


#: 失败摘要带一句报错，长度上限：卡片一行放得下，又够看出一条路径 / 一行 SQL。
_SUMMARY_HEAD_CHARS = 80


def _head_line(text) -> str:
    """取第一个非空行并压平空白（远端输出是 CRLF，`\r` 必须一起去掉）。

    和 `agent_actions._first_line` 同口径。前端失败卡片只显示 summary
    （`agent_llm.py` 的 tool_result 事件里 content 不进 SSE），摘要里没有这句
    报错，卡片上就只剩「退出码 3（远程）」，看不出脚本里哪一步炸的。
    """
    for line in str(text or "").replace("\r", "").split("\n"):
        line = " ".join(line.split())
        if line:
            return (line[:_SUMMARY_HEAD_CHARS] + "…"
                    if len(line) > _SUMMARY_HEAD_CHARS else line)
    return ""


def _run_remote(path: str, args: dict, ctx: dict) -> dict:
    """在 ssh:// 那台服务器上执行脚本，结果形状与本地分支一致。"""
    if ssh_workspace is None:
        return {"ok": False, "summary": "SSH 支持不可用",
                "content": "ssh_workspace 模块没加载，远程工作区的脚本跑不了。"}
    cfg = ssh_workspace.target(path)
    if not cfg:
        return {"ok": False,
                "summary": "这个 ssh:// 工作区没登记连接参数",
                "content": (f"{path} 在服务器上，但拿不到连接参数（host / user）。"
                            "去设置里补一次，或确认 .ai/ssh_targets.json 里有这台机器。"
                            "别当成跑过了。")}

    # 远端是 Linux 还是 Windows，决定「这个扩展名能不能跑、怎么跑」。
    # probe_remote 有缓存，不会每次多一次 SSH 往返。
    plat = platform_compat.probe_remote(cfg) if platform_compat else None
    if plat is None:
        return {"ok": False, "summary": "平台判定不可用",
                "content": "platform_compat 模块没加载，判断不了远端是哪种系统。"}

    rpath = _plain_dir(path)
    ext = os.path.splitext(rpath)[1].lower()
    prefix, why = plat.remote_runner(ext)
    if prefix is None:
        return {"ok": False,
                "summary": f"远端跑不了 {ext or '(无扩展名)'}",
                "content": why}

    try:
        timeout = max(5, min(int(args.get("timeout") or DEFAULT_TIMEOUT), 3600))
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT

    extra = args.get("args")
    extra = [str(a) for a in extra] if isinstance(extra, list) else []

    # paramiko 的 exec_command 每次都是新登录 shell，cwd 永远是家目录 ——
    # 每条命令都得自己 cd 进去（同 git_tools/_exec.py:120 的结论）。
    # 拼接交给平台对象：Windows 远端要 `cd /d "D:\…" &`，POSIX 是 `cd '…' &&`；
    # fallback=False 保持「目录不对就整条不跑」，别退到别的目录去执行脚本。
    rd = os.path.dirname(rpath) or "/"
    # prefix 原样：`call` / `sh` / `powershell -File` 是命令名和固定参数，
    # 包上引号 cmd 反而不认（实测 `"call" "x.bat"` → 不是内部或外部命令）。
    # 脚本名和用户参数才交给平台的 quote（POSIX 单引号、Windows 双引号）。
    line = " ".join([*prefix, plat.quote(os.path.basename(rpath)),
                     *[plat.quote(str(a)) for a in extra]])
    cmd = plat.run_script(rd, line, fallback=False)

    key = path
    t0 = time.time()
    with _PROGRESS_LOCK:
        # 远程是一整段取回、拿不到逐行输出：给一句占位，前端至少知道在跑。
        _PROGRESS[key] = {"path": key, "name": os.path.basename(rpath),
                          "line": "（远程执行中）", "ts": t0, "t0": t0, "n": 0}
        _LAST["path"] = key
        _LAST["t0"] = t0
    try:
        rc, out, err = ssh_workspace.run_stream(
            cfg, cmd, timeout=timeout,
            should_cancel=(ctx or {}).get("should_cancel"))
    except Exception as e:                    # noqa: BLE001
        return {"ok": False, "summary": f"SSH 执行失败：{e}",
                "content": f"$ {cmd}\nSSH 执行失败：{e}"}
    finally:
        with _PROGRESS_LOCK:
            _PROGRESS.pop(key, None)

    # run_stream 的 out/err 可能是 bytes（见 git_tools/_exec.py:150 同款处理）
    out = out if isinstance(out, str) else _decode(out or b"")
    err = err if isinstance(err, str) else _decode(err or b"")
    _remember(_src(args, ctx), path, "stopped" if rc == -2 else rc)

    body = out + (("\n[stderr]\n" + err) if err.strip() else "")
    if rc == -2:
        return {"ok": False,
                "summary": f"{os.path.basename(rpath)} 已停止",
                "content": (f"$ {cmd}\n远端目录：{rd}\n"
                            "用户点了停止，SSH 通道已关。\n"
                            "**这不是脚本报错**：别改脚本、也别原样重试，"
                            "需要结果就重跑一次。\n\n"
                            + (body.strip()[:MAX_TEXT] or "（还没输出就被停了）")),
                "data": {"path": path, "exitCode": rc, "cwd": rd,
                         "remote": True, "stopped": True}}

    state = "成功" if rc == 0 else f"退出码 {rc}"
    if rc == 0 and err.strip():
        state = "退出码 0，但 stderr 有输出（脚本可能中途报错、没中断）"
    # 出了问题时把第一句报错塞进摘要：失败卡片只显示 summary，光一个
    # 「退出码 3（远程）」看不出是脚本里哪一步炸的。stderr 优先，其次 stdout
    # （有的脚本用 echo 报错）。成功且没 stderr 就保持原样，不加噪音。
    failure = ""
    if rc != 0 or err.strip():
        failure = _head_line(err) or _head_line(out) or "（脚本没有任何输出）"
    return {
        "ok": rc == 0,
        "summary": (f"{os.path.basename(rpath)} {state}（远程）"
                    + (f"：{failure}" if failure else "")),
        "content": (f"$ {cmd}\n远端目录：{rd}\n{state}\n\n"
                    + (body.strip()[:MAX_TEXT] or "（没有输出）")),
        "data": {"path": path, "exitCode": rc, "cwd": rd, "remote": True},
    }


def _src(args: dict, ctx: dict) -> dict:
    """history 的来源：ctx 带 workspace 就用 ctx，否则退回 args。

    工具入口给的是 `(args, ctx)`，workspace 在 ctx 里；HTTP 入口（`mark`）
    只给 payload，workspace 被塞在 payload 里。以前两处都直接传 args，导致
    跑脚本的记录全落到用户主目录（`_history_path` 取不到 ws 就回退 `~`），
    工作区那份 `scripts.json` 永远是空的 —— 频次统计和「常用脚本」因此
    一直读不到东西。
    """
    return ctx if str((ctx or {}).get("workspace") or "").strip() else args


def do_recent(args: dict, ctx: dict) -> dict:
    items = _load_history(_src(args, ctx))
    if not items:
        return {"ok": True, "summary": "还没有运行记录",
                "content": "还没有跑过脚本。用 run 跑一个，之后这里会记住。",
                "data": {"scripts": []}}

    items = sorted(items, key=lambda x: (-(x.get("count") or 0),
                                         -(x.get("lastRun") or 0)))
    lines = [f"最近跑过的 {len(items)} 个脚本（按累计运行次数降序）："]
    for it in items:
        t = it.get("lastRun")
        when = time.strftime("%m-%d %H:%M", time.localtime(t)) if t else "?"
        # 历史里 exitCode 不只数字：用户点停止记 "stopped"、超时记 "timeout"。
        # 一律当数字拼会印出「退出码 stopped」这种话。
        code = it.get("exitCode")
        if code == "stopped":
            mark = "  已停止"
        elif code == "timeout":
            mark = "  超时"
        elif code in (0, None):
            mark = ""
        else:
            mark = f"  退出码 {code}"
        # 本地和 ssh:// 的脚本排在同一张列表里，来源必须显式标出来：
        # 只靠 path 前缀区分的话，模型（和人）在文字里扫不出来。
        tag = "  （远程）" if it.get("remote") else ""
        lines.append(f"   {when}  ×{it.get('count') or 0}  {it.get('name')}{tag}{mark}")
        lines.append(f"      {it.get('path')}")

    return {"ok": True, "summary": f"{len(items)} 条记录",
            "content": "\n".join(lines), "data": {"scripts": items}}


def _auto_dir(args: dict, ctx: dict) -> str:
    """脚本的默认目录：`<工作区数据根>/auto`，即 `history/<工作区名>/auto`。

    远程工作区返回空串：那种脚本要在服务器上跑，落到本机数据根没有意义
    （`do_run` 对 `ssh://` 路径已经提前转给 `_run_remote`）。
    """
    s = args or {}
    ws = (str(s.get("workspace") or "").strip()
          or str((ctx or {}).get("workspace") or "").strip())
    if not ws or wspath.is_remote(ws):
        return ""
    return os.path.join(wsdata.local_base(ws), "auto")


def do_run(args: dict, ctx: dict) -> dict:
    raw = str(args.get("path") or "").strip()
    if not raw:
        return {"ok": False, "summary": "缺少 path", "content": "要跑哪个脚本？"}

    path = wspath.abs_path(raw, args, ctx)
    if wspath.is_remote(path):
        # 远程工作区（gp / BSP 那些 ssh:// 工程）的脚本交给那台服务器跑。
        # 以前这里直接返回失败，BSP 编译全被推回 run_command 手拼 ssh ——
        # 也正因为如此，模型干脆不用 run_script。
        return _run_remote(path, args, ctx)
    # 模型常常只传文件名（脚本都堆在默认目录里）。默认目录的真源只有一个：工作区
    # 数据根下的 `auto/`（`history/<工作区名>/auto`），和会话 / 记忆 / md 同一棵树，
    # 工程目录里不留东西。老位置 `<工作区>/.ai/auto` 只作**只读兜底** —— 存量脚本
    # 还在那儿，能找到就照跑，但新脚本一律写新位置。
    if not os.path.isfile(path) and os.path.basename(raw) == raw:
        for cand in (_auto_dir(args, ctx), wspath.abs_path(".ai/auto", args, ctx)):
            if not cand or wspath.is_remote(cand):
                continue
            hit = os.path.join(cand, raw)
            if os.path.isfile(hit):
                path = hit
                break

    if not os.path.isfile(path):
        # 调用方是「拼好名字直接跑」，所以走到这里不是执行失败，是这个脚本还没写。
        # 只在失败时出现，不占常驻 schema：把范本和硬规则一次给全，别让模型再猜一轮。
        return {"ok": False, "summary": f"没有这个脚本：{raw}",
                "content": (
                    f"没有这个脚本：{path}\n"
                    + ("（auto/ 下也没有）\n"
                       if os.path.basename(raw) == raw else "")
                    + "（不是它跑失败了 —— 是这个文件还没写。）\n\n"
                    f"现在要把要跑的东西写成脚本：write_file 落到 "
                    f"{_auto_dir(args, ctx) or 'auto/'} 下，"
                    "然后 action=run 同一个 path，名字别改。\n"
                    "1) 文件名 <工程目录>__<模块目录>__<动作>.bat，双下划线分隔，"
                    "如 321_AACP__AA__build_install.bat\n"
                    "   动作只用 build / install / clean / test / push / pull / "
                    "init / start / stop / status / reset / md5，多个按顺序用单下划线连\n"
                    "2) 设备序列号、绝对路径、模块名直接写死在脚本里，别留 %1 %2；"
                    "失败必须 exit /b 非零；校验类动作（md5）要拿真值对比，"
                    "不一致同样 exit /b 非零\n"
                    "3) 骨架照 free/src/tool_call.py 抄：开头一段写这个脚本干什么，"
                    "参数集中声明，失败走统一出口（py 用 die() + sys.exit，"
                    "bat 用 exit /b 非零），main 收尾\n"
                    "4) 写完直接 action=run 同一个 path，不要重起一个名字"
                )}

    prefix, err = _runner_for(path)
    if err:
        return {"ok": False, "summary": "不支持的脚本类型", "content": err}

    # 原插件的默认行为：工作目录跟着脚本走
    workdir = wspath.abs_path(args.get("cwd"), args, ctx) or os.path.dirname(path)
    if not os.path.isdir(workdir):
        workdir = os.path.dirname(path)

    extra = args.get("args")
    extra = [str(a) for a in extra] if isinstance(extra, list) else []

    try:
        timeout = max(5, min(int(args.get("timeout") or DEFAULT_TIMEOUT), 3600))
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT

    # .bat/.cmd 只认 CRLF：带裸 LF 时 cmd 会把标签行、多行 for/if 块切错位置，
    # 报出来的错跟换行毫无关系（「命令语法不正确」「此时不应有 xxx」），能排一整天。
    # 落盘口（write_file / edit_file）已经强制 CRLF，但存量脚本、别人拷进来的、
    # 更早版本的工具写下的都可能是 LF —— **执行前就地修一次**，比让模型自己转可靠：
    # 模型去转很容易写成 open(p,'wb').write(open(p,'rb').read()...)，
    # 先截断后读，直接把脚本清成 0 字节（这坑已经踩过一次，别再把锅推给调用方）。
    eol_fixed = 0
    if os.path.splitext(path)[1].lower() in (".bat", ".cmd"):
        try:
            raw = open(path, "rb").read()
        except OSError as e:
            return {"ok": False, "summary": f"读不到脚本：{e}",
                    "content": f"读不到脚本：{e}"}
        # 0 字节的 bat：cmd 跑它什么都不做、还返回 0，界面上看着像「成功」，
        # 用户得到的却是「脚本没干活」。必须当成失败报出来。
        if not raw.strip():
            return {"ok": False,
                    "summary": f"{os.path.basename(path)} 是空文件（0 字节）",
                    "content": (f"{path} 是空文件，cmd 跑它什么也不做、还返回 0，"
                                "看起来像成功了。先用 write_file 把内容写进去再跑。")}
        lf = raw.count(b"\n") - raw.count(b"\r\n")
        if lf:
            try:
                # 一次写完：先读全再覆盖，绝不能 wb 打开后再去读同一个文件
                with open(path, "wb") as f:
                    f.write(raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
            except OSError as e:
                return {"ok": False, "summary": f"修正换行失败：{e}",
                        "content": f"修正换行失败：{e}"}
            eol_fixed = lf

    cmd = [*prefix, path, *extra]
    display = " ".join(f'"{c}"' if " " in c else c for c in cmd)

    key = os.path.abspath(path)
    t0 = time.time()

    def on_line(line, stream):
        # stderr 的行加 `!` 前缀：卡片上只有一行位置，不带标记就没法区分
        # 「脚本正常在跑」和「已经在报错了」。
        text = line.strip() if stream == "out" else "!" + line.strip()
        if text in ("", "!"):
            return
        with _PROGRESS_LOCK:
            cur = _PROGRESS.get(key)
            if cur is None:
                return          # 已经跑完摘掉了，迟到的行直接丢
            cur["line"] = text[:200]
            cur["ts"] = time.time()
            cur["n"] += 1

    with _PROGRESS_LOCK:
        _PROGRESS[key] = {"path": key, "name": os.path.basename(path),
                          "line": "", "ts": t0, "t0": t0, "n": 0}
        _LAST["path"] = key
        _LAST["t0"] = t0

    try:
        try:
            # run_stoppable：脚本动辄跑几分钟，用户点停止要能**立刻**掐掉整棵进程树。
            # 以前是 subprocess.run —— 那几分钟里点停止只改了个标记，进程照跑，
            # 这一轮的 _INFLIGHT 也不释放，下一条消息还会被"正在回答上一条"挡回去。
            # NO_WINDOW：输出已经走管道，后端本身没控制台，不传这个 flag 每次弹黑框。
            p = run_stoppable(cmd, cwd=workdir, timeout=timeout,
                              creationflags=NO_WINDOW,
                              should_cancel=ctx.get("should_cancel"),
                              on_line=on_line)
            out, errout = _decode(p.stdout), _decode(p.stderr)
            code = p.returncode
            _remember(_src(args, ctx), path, "stopped" if p.stopped else code)
        finally:
            # 跑完 / 被停止 / 抛异常都必须摘掉。留着的话前端下次拉到的是上一轮
            # 的残留行，界面上看着像这一轮卡在那儿不动了。
            with _PROGRESS_LOCK:
                _PROGRESS.pop(key, None)
    except FileNotFoundError as e:
        return {"ok": False, "summary": "解释器不可用",
                "content": f"执行失败：{e}。脚本需要的解释器可能没装。"}
    except OSError as e:
        return {"ok": False, "summary": f"{type(e).__name__}: {e}",
                "content": f"执行失败：{e}"}

    body = out + (("\n[stderr]\n" + errout) if errout.strip() else "")

    # 被掐断的两种情形要分开说：停止是用户的意思、超时是参数给短了。
    # ok 都是 False —— 这轮没有结果可用；但文案必须点明「不是脚本报错」，
    # 否则模型会拿去改一个本来没问题的脚本，或者原样重跑再等一轮超时。
    if p.stopped:
        return {"ok": False,
                "summary": f"{os.path.basename(path)} 已停止",
                "content": f"$ {display}\n工作目录：{workdir}\n"
                           "用户点了停止，整棵进程树已经杀掉。\n"
                           "**这不是脚本报错**：别改脚本、也别原样重试，需要结果就重跑一次。\n\n"
                           + (body.strip()[:MAX_TEXT] or "（还没输出就被停了）"),
                "data": {"path": path, "exitCode": code, "cwd": workdir,
                         "stopped": True}}
    if p.timed_out:
        return {"ok": False,
                "summary": f"{os.path.basename(path)} 超时（>{timeout}s）",
                "content": f"$ {display}\n工作目录：{workdir}\n"
                           f"跑了 {timeout}s 还没结束，已掐断整棵进程树。\n"
                           "要么给它更大 timeout，要么检查是不是在等输入 / 死循环。\n\n"
                           + (body.strip()[:MAX_TEXT] or "（没有输出）"),
                "data": {"path": path, "exitCode": code, "cwd": workdir,
                         "timedOut": True}}

    state = "成功" if code == 0 else f"退出码 {code}"
    # 退出码 0 但 stderr 有东西：cmd 里某条命令失败后接着往下跑、PowerShell 的
    # 非终止错误，都长这样。进程自己说成功，用户看到的是满屏红字 ——
    # 在 summary 里点一句，别让人以为脚本干干净净跑完了。
    # ok 仍是 True：这是脚本没管住自己的失败，不是工具执行失败，
    # 报成 False 会让模型以为工具坏了、重跑一遍。
    if code == 0 and errout.strip():
        state = "退出码 0，但 stderr 有输出（脚本可能中途报错、没中断）"

    note = ("\n（脚本原本有 %d 处裸 LF，已就地转成 CRLF 再执行）" % eol_fixed
            if eol_fixed else "")
    return {
        "ok": code == 0,
        "summary": f"{os.path.basename(path)} {state}",
        "content": f"$ {display}\n工作目录：{workdir}\n{state}{note}\n\n"
                   + (body.strip()[:MAX_TEXT] or "（没有输出）"),
        "data": {"path": path, "exitCode": code, "cwd": workdir},
    }


_ACTIONS = {"run": do_run, "recent": do_recent}


def _run(args: dict, ctx: dict) -> dict:
    action = str((args or {}).get("action") or "").strip().lower()
    fn = _ACTIONS.get(action)
    if fn is None:
        return {"ok": False, "summary": f"不支持的操作：{action}",
                "content": f"action 只能是：{'、'.join(_ACTIONS)}"}
    try:
        return fn(args or {}, ctx or {})
    except Exception as e:
        return {"ok": False, "summary": f"{type(e).__name__}: {e}",
                "content": f"运行脚本出错：{type(e).__name__}: {e}"}


def run(args: dict, ctx: dict) -> dict:
    return _run(args, ctx)


def _remote_script_cwd(path: str) -> str:
    """`ssh://u@h:p/D:/w/.ai/auto/x.bat` → `ssh://u@h:p/D:/w/.ai/auto`。

    必须保留 `ssh://` 原串：终端把它当 cwd 交给 `/api/exec`，由
    `web_agent._remote_term_ctx` 再换成服务器上的绝对路径。拆成裸
    `/D:/w/...` 本机这边就不知道它是哪台机器上的目录了。
    """
    s = str(path or "")
    i = s.rfind("/")
    # `i` 落在 scheme 的 `//` 里（`ssh://host` 没有路径）时原样返回
    return s[:i] if i > s.find("://") + 2 else s


def _command_line_remote(path: str, args: dict) -> dict:
    """ssh:// 脚本 → 在**服务器**上该敲的那一行（编辑器 ▶ 与「脚本」视图用）。

    命令本身不带 `cd`：终端的 cwd 就是脚本目录，`/api/exec` 的远端分支
    自己拼 `cd /d "D:\\…" & <cmd>`（`_handle_exec` → `_remote_term_ctx`）。
    这里只管「垫哪个解释器、引号怎么打」—— 与 `_run_remote` 同一套表
    （`platform_compat.probe_remote` → `remote_runner`），远端是 Windows 还是
    POSIX 由探测结果决定，不再假设「远程 = Linux」。
    """
    if ssh_workspace is None or platform_compat is None:
        return {"ok": False, "summary": "SSH 支持不可用",
                "error": "ssh_workspace / platform_compat 没加载，算不出远程执行命令"}
    cfg = ssh_workspace.target(path)
    if not cfg:
        return {"ok": False, "summary": "这个 ssh:// 工作区没登记连接参数",
                "error": ("%s 在服务器上，但拿不到连接参数（host / user）。"
                          "去设置里补一次，或确认 .ai/ssh_targets.json 里有这台机器。"
                          % path)}
    try:
        plat = platform_compat.probe_remote(cfg)
    except Exception as e:                    # noqa: BLE001
        plat = None
        err = f"{type(e).__name__}: {e}"
    else:
        err = ""
    if plat is None:
        return {"ok": False, "summary": "平台判定不可用",
                "error": err or "判断不了远端是 Windows 还是 POSIX，算不出执行命令"}

    rpath = _plain_dir(path)      # ssh:// 是本工具的写法，服务器不认
    prefix, why = plat.remote_runner(os.path.splitext(rpath)[1].lower())
    if prefix is None:
        return {"ok": False, "summary": "远端跑不了这个脚本", "error": why}

    extra = args.get("args")
    extra = [str(a) for a in extra] if isinstance(extra, list) else []
    # prefix 原样（`call` / `powershell …` 是命令名，包引号 cmd 反而不认，
    # 见 _run_remote 的注释），脚本名和用户参数才交给平台的 quote。
    line = " ".join([*prefix, plat.quote(os.path.basename(rpath)),
                     *[plat.quote(a) for a in extra]])
    return {"ok": True, "command": line, "cwd": _remote_script_cwd(path),
            "path": path, "name": os.path.basename(rpath), "remote": True,
            "runner": prefix[0] if prefix else ""}


def command_line(payload: dict) -> dict:
    r"""算出「在终端里执行这个脚本要敲什么」。

    编辑器标题栏那个 ▶ 用的就是它。为什么不直接在这里执行：

      · `do_run` 是同步的（`run_stoppable` + 捕获输出），给模型用合适 ——
        它要拿到输出才能往下推理。脚本再久也只是"等得久"，用户点停止
        0.2s 内就掐断（同步等待不等于停不下来）。
      · 交给内置终端就不一样了：命令看得见、输出实时滚、随时能掐掉。

    Windows 上 `.bat` / `.cmd` / `.exe` 直接敲路径就能跑（`RUNNERS` 里是 None），
    别的类型前面要挂解释器（`.ps1` 要 `powershell -File`、`.py` 挂本机探测到的
    python3 / python，见 `_pick_python`）。

    执行环境跟着**脚本自己**走：`ssh://` 的脚本交远端，本机路径的脚本留本机。
    返回的 `cwd` 就是这条判据的载体 —— `/api/exec` 只看 cwd（`_remote_term_ctx`），
    所以本机脚本即使当前会话在远程工作区，也不会被送到服务器上跑。

    `ssh://` 的脚本同样交给终端，但命令要在**服务器**上成立 → 走
    `_command_line_remote`（远端系统由 `platform_compat.probe_remote` 判），
    返回的 cwd 是 `ssh://` 原串，`/api/exec` 的远端分支负责换成服务器路径
    并 cd 过去。远程能跑什么扩展名由那台机器的系统决定，不再一律拒绝。
    """
    args = dict(payload or {})
    raw = str(args.get("path") or "").strip()
    if not raw:
        return {"ok": False, "error": "缺少 path"}

    path = wspath.abs_path(raw, args)
    if wspath.is_remote(path):
        return _command_line_remote(path, args)
    if not os.path.isfile(path):
        return {"ok": False, "error": "文件不存在：%s" % raw}

    prefix, err = _runner_for(path)
    if err:
        return {"ok": False, "error": err}

    workdir = wspath.abs_path(args.get("cwd"), args) or os.path.dirname(path)
    if not os.path.isdir(workdir):
        workdir = os.path.dirname(path)

    extra = args.get("args")
    extra = [str(a) for a in extra] if isinstance(extra, list) else []

    cmd = [*prefix, path, *extra]
    # 带空格的路径要引号 —— 但引号规则跟着终端走：cmd 用双引号，
    # POSIX shell 也一样吃双引号，所以这里统一双引号是安全的。
    line = " ".join('"%s"' % c if (" " in c or "\t" in c) else c for c in cmd)

    return {"ok": True, "command": line, "cwd": workdir, "path": path,
            "name": os.path.basename(path),
            "runner": prefix[0] if prefix else ""}


def mark(payload: dict) -> dict:
    """HTTP 入口：把某个脚本记进「最近运行」。

    走终端执行的脚本，后端不知道它跑没跑（是 `/api/exec` 在执行），
    所以由前端在跑完之后回来打一声招呼。不记的话，从编辑器 ▶ 跑过的脚本
    不会出现在「脚本」视图里 —— 而那个视图的全部意义就是"最近跑过什么"。
    """
    args = dict(payload or {})
    path = str(args.get("path") or "").strip()
    if not path:
        return {"ok": False, "error": "缺少 path"}

    code = args.get("exitCode")
    try:
        code = int(code) if code is not None else None
    except (TypeError, ValueError):
        code = str(code)

    # ssh:// 不能过 abspath：那会拼成 `C:\…\ssh:\dev@host/home/…` 这种本机脏路径，
    # 来源标记和去重 key 一起废掉（编辑器里打开远程文件、点 ▶ 跑的就是这条）。
    p = str(path)
    if not p.startswith("ssh://"):
        p = os.path.abspath(os.path.expanduser(p))
    _remember(args, p, code)
    return {"ok": True, "path": path}


def recent(payload: dict) -> dict:
    """HTTP 入口：历史记录。"""
    r = do_recent(payload or {}, {})
    return {"ok": r.get("ok"), "summary": r.get("summary", ""),
            "scripts": (r.get("data") or {}).get("scripts", [])}


def progress(payload: dict) -> dict:
    """HTTP 入口：正在跑的那次脚本，最后一行输出是什么。

    工具卡片在执行期间只有入参 —— 后端要等脚本跑完才拼 content 返回，中间
    一条事件都不发。所以前端每秒 tick 时顺手拉一次这里，把最后一行和
    「距上次输出几秒」写进结果列，用户才看得出是真的在动还是卡住了。

    前端传不了 path（段里的 args 是压缩过的短串），所以不带 path 时答
    「最近开始的那次运行」。没有在跑的：`{ok, running: False}`。
    """
    args = dict(payload or {})
    path = str(args.get("path") or "").strip()
    now = time.time()
    with _PROGRESS_LOCK:
        key = os.path.abspath(path) if path else str(_LAST.get("path") or "")
        rec = _PROGRESS.get(key) if key else None
        if not rec:
            return {"ok": True, "running": False}
        return {"ok": True,
                "running": True,
                "path": rec.get("path", ""),
                "name": rec.get("name", ""),
                "line": rec.get("line", ""),
                "n": rec.get("n", 0),
                # age = 距最后一行输出的秒数；一直没输出就从开跑算起，
                # 前端据此显示「还没输出（12s）」，同样能看出卡没卡。
                "age": round(max(0.0, now - float(rec.get("ts") or now)), 1),
                "elapsed": round(max(0.0, now - float(rec.get("t0") or now)), 1)}
