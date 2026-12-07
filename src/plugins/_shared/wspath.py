"""插件侧路径基准：相对路径一律相对**工作区根**。

插件的入参路径以前都自己 `os.path.abspath(os.path.expanduser(...))`，相对路径
落在**服务进程的 cwd**（`python src/web_agent.py` 的副作用）—— 于是模型说
「跑 .ai/auto/x.bat」，实际找的是 `src/.ai/auto/x.bat`。界面发起的调用更糟：
框架只给 payload 不给 ctx，每个插件再各猜一次基准。

这里统一成工作区根，与内置文件工具（`agent_tools/core.py` 的 `resolve`）
同一套语义。远程工作区（`ssh://user@host:port/abs`）的相对路径拼成远程标识
原样透传，**绝不 abspath** —— 那会得到 `C:\\...\\ssh:\\dev@host\\...` 这种
本地不存在的路径，后面 isdir 必然为假。
"""

from __future__ import annotations

import os

try:
    import ssh_workspace as _ssh
except Exception:                    # noqa: BLE001  单独跑测试脚本时可能不在 sys.path
    _ssh = None
try:
    import platform_compat as _pc
except Exception:                    # noqa: BLE001  同上
    _pc = None


def base_of(args: dict, ctx: dict) -> str:
    """这次调用该用哪个工作区根：`args["workspace"]` > `ctx["workspace"]` > `ctx["cwd"]`。

    第一个必须是 args：走 HTTP 时插件框架只给 payload、不给 ctx，它会往
    payload 里塞一个 `workspace`（见 web_agent 的 call_exposed 调用处）。
    都取不到返回空串 —— 调用方自己决定是回落进程目录还是报错。
    """
    for src in ((args or {}).get("workspace"),
                (ctx or {}).get("workspace"),
                (ctx or {}).get("cwd")):
        ws = str(src or "").strip()
        if ws:
            return ws
    return ""


def is_remote(path) -> bool:
    return str(path or "").strip().lower().startswith("ssh://")


def _join_remote(ws: str, rel: str) -> str:
    if _ssh is not None:
        return _ssh.join(ws, rel)
    return str(ws).rstrip("/") + "/" + str(rel or "").replace("\\", "/").lstrip("/")


def _abs_on_remote(ws: str, p: str):
    """`p` 在工作区那台机器上是不是绝对路径；是就返回 `ssh://` 标识。

    只有「远端是 Windows + 传的是盘符」这一种会命中：那种路径在服务器上是
    绝对的，可本机 `os.path.isabs` 不认盘符，下面那段会把它当相对路径拼到
    工作区根下，得到 `…/jv/D:/workspace/jv/.ai/auto/x.bat`（实测，正反斜杠
    两种写法都中）。判定本身在平台对象里，这里只负责把 cfg 递过去。
    """
    if _ssh is None or _pc is None:
        return None
    try:
        cfg = _ssh.target(ws)
        if not cfg:
            return None
        return _pc.plat({"remote": cfg}).abs_remote_path(ws, p)
    except Exception:                # noqa: BLE001  判不出来就走原逻辑，不因此报错
        return None


def abs_path(raw, args=None, ctx=None) -> str:
    """入参路径 → 绝对路径（远程工作区则仍是 `ssh://` 标识）。

    · 空串原样返回（调用方自己给默认值）
    · 绝对路径原样返回（`~` 展开，`ssh://` 一个字符都不动）
    · 相对路径拼 `base_of()`；**拿不到工作区才**回落到进程目录
    """
    p = str(raw or "").strip()
    if not p:
        return ""
    if is_remote(p):
        return p

    p = os.path.expanduser(p)
    base = base_of(args, ctx)
    if not base:
        return os.path.abspath(p)
    if is_remote(base):
        hit = _abs_on_remote(base, p)
        if hit:
            return hit
        return p if os.path.isabs(p) else _join_remote(base, p)
    if os.path.isabs(p):
        return os.path.abspath(p)
    return os.path.abspath(os.path.join(base, p))
