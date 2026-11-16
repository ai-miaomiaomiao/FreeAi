"""单文件 unified diff。

**为什么不用 `git diff --no-index`**（原方案的第一选择）：它要求两个路径都在
**同一台机器**上。dirsync 的主场景是「本地 ↔ SSH 远程」，而远程文件在本机根本
不存在——想用 git 就得先把文件拉回来，那不如直接把两边内容读进来算。
于是统一用 `difflib.unified_diff`：本地/远程一套代码，没有 git 依赖。

代价是少了两样东西：`git` 的「binary files differ」标记（这里自己判 `\\x00`）
和重命名检测（本来也不需要——按相对路径逐个文件对齐）。
"""

from __future__ import annotations

import difflib

from . import _runner

#: 单文件最多读这么多字节做 diff。再大就不给正文了，只报大小差。
MAX_READ = 2 * 1024 * 1024

#: 单个文件的 diff 最多输出这么多行。整文件重写时 diff 等于原文，几千行塞进
#: 上下文会直接把这一轮聊死 —— 截断并明确告诉模型"后面还有"。
MAX_LINES = 4000


def _is_binary(raw: bytes) -> bool:
    """看前 8KB 有没有 NUL。`file` 命令大概也是这么判的，够用。"""
    return b"\x00" in (raw or b"")[:8192]


def entry_of(plan, rel):
    rel = str(rel or "").replace("\\", "/").strip()
    for e in plan.get("entries") or []:
        if e.get("rel") == rel:
            return e
    return None


def make(plan, rel, context=3) -> tuple:
    """返回 `(diff 文本, 错误信息)`，成功时错误为空串。"""
    e = entry_of(plan, rel)
    if e is None:
        return "", ("plan 里没有这个文件：%s（先 dir_sync(action=\"plan\") 看清单，"
                    "路径用清单里的相对路径）" % rel)
    rel = e["rel"]
    lroot = (plan.get("left") or {}).get("root") or ""
    rroot = (plan.get("right") or {}).get("root") or ""
    state = e.get("state")

    a = b = None
    try:
        if state != "only_right":
            a = _runner.read_bytes(lroot, rel, limit=MAX_READ)
        if state != "only_left":
            b = _runner.read_bytes(rroot, rel, limit=MAX_READ)
    except OSError as err:
        return "", "读文件失败：%s" % err

    if _is_binary(a) or _is_binary(b):
        return ("（二进制文件，不做内容对比）\n左 %s 字节 / 右 %s 字节"
                % (len(a) if a is not None else "无",
                   len(b) if b is not None else "无")), ""

    al = _runner.decode(a).splitlines() if a is not None else []
    bl = _runner.decode(b).splitlines() if b is not None else []
    fromfile = ("a/" + rel) if a is not None else "/dev/null"
    tofile = ("b/" + rel) if b is not None else "/dev/null"

    lines = list(difflib.unified_diff(
        al, bl, fromfile=fromfile, tofile=tofile,
        n=max(0, int(context)), lineterm=""))

    if not lines:
        return "（两侧内容一致，plan 可能已经过期——重新 scan 一次）", ""
    if len(lines) > MAX_LINES:
        lines = lines[:MAX_LINES] + ["...（还有 %d 行，用 context_lines=0 或直接读文件看）"
                                     % (len(lines) - MAX_LINES)]
    return "\n".join(lines), ""
