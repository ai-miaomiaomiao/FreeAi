"""并排结构化 diff —— 给**界面**用（模型工具走 `_diff.make` 的 unified 文本）。

为什么不直接把 unified diff 丢给前端解析：
  · `difflib.unified_diff` 的输出要靠 `@@ -a,b +c,d @@` 推算两边行号，解析器
    写错一处就是整栏行号错位，而这种错在界面上极难发现；
  · 并排视图需要「左这行 / 右那行」的**逐行对应**，unified 文本里根本没有这层
    信息（replace 只有一串 - 行跟一串 + 行）。

所以这里直接按行对齐算好，交给前端：

    {"k": "ctx", "ln": 12, "rn": 12, "l": "左边原文", "r": "右边原文"}
    {"k": "del", "ln": 13, "rn": None, "l": "...", "r": ""}
    {"k": "add", "ln": None, "rn": 14, "l": "", "r": "..."}
    {"k": "fold", "n": 120}            ← 折叠的未改动段（点开再要一次 context 大的）

`replace` 一律拆成「先删后加」：左右没有行与行的对应关系，硬配对只会让两边
错行（VSCode 的并排 diff 也是这么处理的）。
"""

from __future__ import annotations

import difflib
import os
import posixpath

from . import _diff as diffmod
from . import _runner as runnermod

#: 单文件最多读这么多字节。和 `_diff.MAX_READ` 取同一个值：两边读不到的东西
#: 一样就一样，别让"模型看到 diff、界面看不到"。
MAX_READ = diffmod.MAX_READ

#: 一次最多给前端多少行。一个 AOSP 级 .c 文件几千行，全塞进 JSON 有几 MB，
#: 浏览器画几万个 DOM 节点会直接卡死。
MAX_ROWS = 8000


def split_file(path) -> tuple:
    """文件路径 → `(root, rel)`，喂给 `_runner.read_bytes`。

    远程要特别小心：`ssh://user@host:9400/home/a/b.c` 的 root 必须是
    `ssh://user@host:9400/home/a`（**带 ssh:// 前缀**），而不能拿服务器上的
    `/home/a` —— 后者在本机会被判成本地路径。所以按 plain 路径的末段长度
    从原始串尾部切，前缀原样保留。
    """
    p = runnermod.norm_root(path)
    if not p:
        return "", ""
    if runnermod.is_remote(p):
        plainp = runnermod.plain(p).rstrip("/")
        base = posixpath.basename(plainp)
        parent = posixpath.dirname(plainp)
        cut = len(plainp) - len(parent)
        root = p[:len(p) - cut].rstrip("/") if cut > 0 else p
        return root, base
    return os.path.dirname(p), os.path.basename(p)


def read_side(path, limit=MAX_READ) -> dict:
    """读一侧。读不到**不抛异常** —— 界面要的是"那边没有/读不了"这个事实。"""
    info = {"path": str(path or ""), "exists": False, "size": 0,
            "binary": False, "error": "", "truncated": False, "lines": []}
    if not info["path"]:
        return info
    root, rel = split_file(info["path"])
    if not root or not rel:
        info["error"] = "路径不完整（要给到文件名）"
        return info
    try:
        raw = runnermod.read_bytes(root, rel, limit=limit + 1)
    except FileNotFoundError:
        info["error"] = "文件不存在"
        return info
    except IsADirectoryError:
        info["error"] = "这是一个目录"
        return info
    except OSError as e:
        info["error"] = "读取失败：%s" % e
        return info
    info["exists"] = True
    info["size"] = len(raw)
    if len(raw) > limit:
        # 超限只报大小：读半个文件画出来比"看不全"更误导
        info["truncated"] = True
        info["lines"] = []
        return info
    if diffmod._is_binary(raw):
        info["binary"] = True
        return info
    info["lines"] = runnermod.decode(raw).splitlines()
    return info


def _fold(rows, context) -> list:
    """把长段未改动折叠成 `{"k":"fold"}`，头尾各留 `context` 行。

    不做折叠的话，一个 3000 行、只改 3 行的文件，界面就要画 3000 行 DOM，
    而用户真正要看的改动块可能只有三处。
    """
    if context is None or context < 0:
        return rows
    keep = max(0, int(context))
    out = []
    i = 0
    n = len(rows)
    while i < n:
        if rows[i]["k"] != "ctx":
            out.append(rows[i])
            i += 1
            continue
        j = i
        while j < n and rows[j]["k"] == "ctx":
            j += 1
        run = j - i
        head_ok = bool(out)         # 开头那段没有"上一处改动"，全留没意义但也没害处
        tail_ok = j < n             # 结尾那段同理
        if run > keep * 2 + 1 and head_ok and tail_ok:
            for k in range(i, i + keep):
                out.append(rows[k])
            out.append({"k": "fold", "n": run - keep * 2, "ln": rows[i + keep]["ln"],
                        "rn": rows[i + keep]["rn"]})
            for k in range(j - keep, j):
                out.append(rows[k])
        else:
            for k in range(i, j):
                out.append(rows[k])
        i = j
    return out


def build(left, right, context=6, max_rows=MAX_ROWS) -> dict:
    """算一份并排 diff。`left` / `right` 是**文件完整路径**，空串表示那一侧没有。"""
    la = read_side(left)
    lb = read_side(right)

    # 两侧都读不到（也就没有一条能显示的行）时把原因说清楚，别给前端一屏空白
    if not la["exists"] and not lb["exists"]:
        err = la["error"] or lb["error"] or "两侧都没读到"
        return {"error": err, "left": _pub(la), "right": _pub(lb), "rows": [],
                "counts": {"add": 0, "del": 0}, "truncated": False}

    if la["binary"] or lb["binary"]:
        return {"error": "", "left": _pub(la), "right": _pub(lb), "rows": [],
                "counts": {"add": 0, "del": 0}, "truncated": False,
                "note": "二进制文件，不做按行对比（只比大小）"}

    if la["truncated"] or lb["truncated"]:
        return {"error": "", "left": _pub(la), "right": _pub(lb), "rows": [],
                "counts": {"add": 0, "del": 0}, "truncated": True,
                "note": "文件超过 %d MB，不做按行对比（只比大小）"
                        % (MAX_READ // (1024 * 1024))}

    al, bl = la["lines"], lb["lines"]
    sm = difflib.SequenceMatcher(None, al, bl, autojunk=False)

    rows = []
    ln = rn = 1
    add = dele = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                rows.append({"k": "ctx", "ln": ln, "rn": rn,
                             "l": al[i1 + k], "r": bl[j1 + k]})
                ln += 1
                rn += 1
        elif tag == "delete":
            for k in range(i1, i2):
                rows.append({"k": "del", "ln": ln, "rn": None, "l": al[k], "r": ""})
                ln += 1
                dele += 1
        elif tag == "insert":
            for k in range(j1, j2):
                rows.append({"k": "add", "ln": None, "rn": rn, "l": "", "r": bl[k]})
                rn += 1
                add += 1
        else:                       # replace → 先删后加
            for k in range(i1, i2):
                rows.append({"k": "del", "ln": ln, "rn": None, "l": al[k], "r": ""})
                ln += 1
                dele += 1
            for k in range(j1, j2):
                rows.append({"k": "add", "ln": None, "rn": rn, "l": "", "r": bl[k]})
                rn += 1
                add += 1

    truncated = False
    folded = _fold(rows, context)
    if len(folded) > max_rows:
        folded = folded[:max_rows]
        truncated = True

    return {"error": "", "left": _pub(la), "right": _pub(lb), "rows": folded,
            "counts": {"add": add, "del": dele}, "truncated": truncated,
            "total_rows": len(rows), "context": context}


def _pub(side) -> dict:
    """给前端的单侧摘要（不把 lines 原样再传一遍，rows 里已经有了）。"""
    return {"path": side.get("path"), "exists": bool(side.get("exists")),
            "size": side.get("size") or 0, "binary": bool(side.get("binary")),
            "error": side.get("error") or "", "truncated": bool(side.get("truncated")),
            "line_count": len(side.get("lines") or [])}
