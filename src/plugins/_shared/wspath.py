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
    import path_fix              # 路径归一：和内置文件工具同一套判据
except Exception:                # noqa: BLE001  单独跑测试脚本时可能不在 sys.path
    path_fix = None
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


def _is_abs(p: str) -> bool:
    """绝对路径。判据走 `path_fix.is_abs`：Python 3.14 起 Windows 上
    `os.path.isabs("/home/x")` 返回 False，可那个写法在 cmd 里就是从当前
    盘符根往下找，当成相对路径拼 base 会拼出个谁都不认识的东西。"""
    if path_fix is not None:
        return path_fix.is_abs(p)
    return os.path.isabs(p) or p.startswith("/")


def _pf_side_is_local(p: str, base: str) -> bool:
    """`p` 该走**本机**还是远端：拿 base 对应的远端配置问 `path_fix`
    （判据和内置文件工具同一份，含"本机确实有这个文件"的交叉验证）。

    问不出来（path_fix 没装、base 解析不了）一律当远端 —— 那正是改动前的
    行为，宁可照旧也不要把远端文件静默读成本机那份。
    """
    if path_fix is None or _ssh is None:
        return False
    try:
        cfg = _ssh.target(base)
    except Exception:                # noqa: BLE001
        cfg = None
    if not cfg:
        return False
    return path_fix.side_of(p, {"remote": cfg}) == path_fix.LOCAL


def abs_path(raw, args=None, ctx=None) -> str:
    """入参路径 → 绝对路径（远程工作区则仍是 `ssh://` 标识）。

    · 空串原样返回（调用方自己给默认值）
    · `ssh://` 标识：工作区是**本机**时迁到它的镜像目录
      （`<应用根>/history/<工作区名>`），否则一个字符都不动
    · 绝对路径原样返回（`~` 展开）
    · 相对路径拼 `base_of()`；**拿不到工作区才**回落到进程目录

    「这是本机还是远端的路径」统一交给 `path_fix`（和内置文件工具同一套判据）：
    远端没有、本机却有同名的，就走本机；反过来本机模式的远端路径落到镜像目录。
    """
    p = str(raw or "").strip()
    if not p:
        return ""
    base = base_of(args, ctx)
    if is_remote(p):
        # 本机会话里拿到别的会话的 `ssh://` 标识：落到它的镜像目录，别去
        # abspath 一个名字里带冒号的怪路径（那必然 isdir 为假）
        if base and not is_remote(base) and path_fix is not None:
            hit = path_fix.to_local_path(p)
            if hit:
                return hit
        return p

    p = os.path.expanduser(p)
    if not base:
        return os.path.abspath(p)
    if is_remote(base):
        hit = _abs_on_remote(base, p)
        if hit:
            return hit
        if _pf_side_is_local(p, base):
            return os.path.abspath(p)
        return p if _is_abs(p) else _join_remote(base, p)
    if _is_abs(p):
        if os.path.exists(p):
            return os.path.abspath(p)
        mapped = path_fix.remote_to_local(p) if path_fix is not None else ""
        return mapped or os.path.abspath(p)
    return os.path.abspath(os.path.join(base, p))
