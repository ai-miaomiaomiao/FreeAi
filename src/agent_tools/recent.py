# -*- coding: utf-8 -*-
"""按 mtime 找「最近改过的文件」。

排查「谁刚动过盘」时原来没有工具可用：`agent_fsdirty` 只记 AI 自己改过的、
进程内、重启即空，不能当数据源。这里直接扫盘按 mtime 过滤，跟是谁改的无关。

**必须带上限**：一个 svn 工作区几十万文件，全走一遍几十秒，工具就废了。
所以按下限两把闸 —— 看过的文件数、跑了多少秒 —— 任一到顶就置 `truncated`，
让调用方在正文里说清「只扫了一部分」，而不是默默给个不完整的排序。
"""

from __future__ import annotations

import os
import time

from .core import FIND_SKIP_DIRS

#: 看多少个文件后不再往下走（是「看过的文件数」，不是返回条数）。
MAX_SCAN_FILES = 30000
#: 秒级预算。网络盘 / 慢盘上宁可给部分结果，也别把工具卡在那儿。
MAX_SECS = 3.0


def recent_files(start, minutes=120, limit=20, skip_dirs=None,
                 max_scan=MAX_SCAN_FILES, max_secs=MAX_SECS) -> dict:
    """扫 `start` 下 mtime 落在最近 `minutes` 分钟的文件。

    返回 `{items, scanned, truncated, cutoff}`：
    `items` 按 mtime 倒序（新的在前），最多 `limit` 条，每条
    `{path, mtime, size}`；`truncated` 说明「没扫完」而不是「没有更多」。
    """
    skip = FIND_SKIP_DIRS if skip_dirs is None else skip_dirs
    start = str(start or "")
    t0 = time.time()
    cutoff = t0 - max(1, int(minutes)) * 60

    items = []
    scanned = 0
    truncated = False
    for root, dirs, files in os.walk(start):
        # 原地剪：os.walk 靠改 dirs 决定还进不进这些子目录。
        dirs[:] = [d for d in dirs if d not in skip]
        for fn in files:
            scanned += 1
            if scanned > max_scan or (time.time() - t0) > max_secs:
                truncated = True
                break
            full = os.path.join(root, fn)
            try:
                st = os.stat(full)
            except OSError:
                continue
            if st.st_mtime < cutoff:
                continue
            items.append({"path": full, "mtime": int(st.st_mtime),
                          "size": int(st.st_size)})
        if truncated:
            break

    items.sort(key=lambda x: x["mtime"], reverse=True)
    return {"items": items[:max(1, int(limit))], "scanned": scanned,
            "truncated": truncated, "cutoff": int(cutoff)}