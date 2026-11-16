"""两侧目录树扫描 + glob 过滤。

扫描本身在 `_runner`（本地 `os.walk` / 远程 `find`），这里只负责
「按 glob 收窄」和「把两侧结果统一成同一份结构」，好让 `_plan` 直接比对。
"""

from __future__ import annotations

import fnmatch
import posixpath

from . import _runner


def match(rel, pattern) -> bool:
    """`glob` 过滤：带 `/` 的按整条相对路径匹配，否则只比文件名。

    没有实现 `**` 语义：`fnmatch` 的 `*` 本来就能跨目录，`device/*.c` 会连
    `device/sub/a.c` 一起命中。对「先粗筛要同步哪些文件」这件事，跨不跨层
    几乎不影响，但少一套 `**` 解析少一堆边界。
    """
    if not pattern:
        return True
    p = str(pattern).replace("\\", "/").strip()
    if not p:
        return True
    rel = str(rel).replace("\\", "/")
    if "/" in p:
        return fnmatch.fnmatch(rel, p)
    return fnmatch.fnmatch(posixpath.basename(rel), p)


def scan(root, exclude=(), glob="", max_files=50000) -> dict:
    """扫一侧 → `{"root", "files", "total", "truncated", "error"}`。

    `total` 是**过滤前**的文件数，用来告诉用户「glob 排掉了多少」；
    `files` 只留命中 glob 的。
    """
    res = _runner.list_files(root, exclude=exclude, max_files=max_files)
    files = res.get("files") or {}
    kept = {rel: meta for rel, meta in files.items() if match(rel, glob)}
    return {
        "root": res.get("root") or "",
        "files": kept,
        "total": len(files),
        "truncated": bool(res.get("truncated")),
        "error": res.get("error") or "",
    }
