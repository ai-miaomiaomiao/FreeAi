"""plan 的比对与落盘。

为什么要「先 scan 出一个 plan，再分次查 / 分次落地」：

一个真实目录对比动辄几千条差异。全部一次性塞进模型上下文既塞不下也没用
（人只看清单里那几十条）。所以把比对结果存成 plan（JSON），模型用
`plan` 分页看、用 `diff` 看单文件、用 `apply` 点名落地 —— 上下文里只走
「摘要 + 需要的几条」。

落盘位置固定 `<工作区>/.ai/temp/dirsync/plan-<id>.json`（`_shared/wsdata`）。
**拿不到工作区就不落盘**（不许退回 `<对比目录>/.ai`，那会在别人的工程里
长出一堆 .ai 目录），此时改用进程内字典缓存，同一个会话里照样能用。
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid

from .._shared import wsdata

#: plan 文件名的合法 id：只允许这几个字符，防 `../` 之类的路径穿越。
_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")

#: 内存里留几份 plan（没有工作区时是唯一存储，有工作区时是热缓存）
MEM_MAX = 8

_MEM: dict = {}


def new_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]


def data_dir(ctx) -> str:
    """`<工作区>/.ai/temp/dirsync/`，拿不到工作区返回空串。

    优先 `workspace`；只给了 `ai_dir` 时从它反推工作区（`ai_dir` 就是
    `<工作区>/.ai`）。两者都没有 → 空串，调用方据此改走内存。
    """
    ctx = ctx or {}
    ws = str(ctx.get("workspace") or ctx.get("ws") or "").strip()
    if not ws:
        ai = str(ctx.get("ai_dir") or "").strip()
        if ai:
            ws = os.path.dirname(ai.rstrip("/\\"))
    if not ws:
        return ""
    return wsdata.data_dir(ws, "dirsync")


# ---------------------------------------------------------------------------
# 比对
# ---------------------------------------------------------------------------
def _same(rel, l, r, lroot, rroot, use_hash) -> bool:
    """两侧这条文件算不算「一样」。

    顺序有讲究：size 不同直接判不同（最便宜）；size 和 mtime 都相同就当一样
    （`cp -p` / rsync 之后就是这个状态，这也是绝大多数文件的结果）；
    只有 mtime 不同且开了 `use_hash` 才真读内容比对 —— 那意味着 N 次文件读，
    远程还要走 SFTP，所以默认关。
    """
    if int(l.get("size") or 0) != int(r.get("size") or 0):
        return False
    if int(l.get("mtime") or 0) == int(r.get("mtime") or 0):
        return True
    if use_hash:
        a = _runner_sha1(lroot, rel)
        b = _runner_sha1(rroot, rel)
        if a and b:
            return a == b
    return False


def _runner_sha1(root, rel):
    # 单独包一层：`_runner` 在 `_plan` 顶部导入会形成 _plan → _runner 的
    # 直接依赖，这里只在真要算哈希时才用，保持比对路径轻。
    from . import _runner
    return _runner.sha1(root, rel)


def compare(left: dict, right: dict, use_hash: bool = False) -> tuple:
    """两侧扫描结果 → `(entries, counts)`。

    `entries` 按相对路径排序（保证同一个 plan 每次输出顺序一致，模型
    上一次看到的顺序和这一次不会错位）。
    """
    lf = left.get("files") or {}
    rf = right.get("files") or {}
    lroot = left.get("root") or ""
    rroot = right.get("root") or ""
    counts = {"only_left": 0, "only_right": 0, "modified": 0, "same": 0}
    entries = []

    for rel in sorted(set(lf) | set(rf)):
        l = lf.get(rel)
        r = rf.get(rel)
        if l is not None and r is None:
            state = "only_left"
        elif r is not None and l is None:
            state = "only_right"
        elif _same(rel, l, r, lroot, rroot, use_hash):
            state = "same"
        else:
            state = "modified"
        counts[state] = counts.get(state, 0) + 1
        entries.append({
            "rel": rel,
            "state": state,
            "l": dict(l) if l else None,
            "r": dict(r) if r else None,
        })
    return entries, counts


# ---------------------------------------------------------------------------
# 存取
# ---------------------------------------------------------------------------
def save(plan: dict, ctx) -> str:
    """存 plan，返回落盘路径（只在内存里时返回空串）。"""
    pid = plan.get("id") or ""
    if not pid:
        return ""
    _MEM[pid] = plan
    while len(_MEM) > MEM_MAX:
        _MEM.pop(next(iter(_MEM)), None)

    d = data_dir(ctx)
    if not d:
        return ""
    try:
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "plan-%s.json" % pid)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False)
        os.replace(tmp, path)      # 原子替换：读到的永远是完整 JSON
        return path
    except OSError:
        return ""


def load(ctx, plan_id):
    """按 id 取 plan（内存优先）。取不到返回 None。"""
    pid = str(plan_id or "").strip()
    if not _ID_RE.match(pid):
        return None
    hit = _MEM.get(pid)
    if hit is not None:
        return hit
    d = data_dir(ctx)
    if not d:
        return None
    path = os.path.join(d, "plan-%s.json" % pid)
    try:
        with open(path, "r", encoding="utf-8") as f:
            plan = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(plan, dict) and plan.get("id"):
        _MEM[pid] = plan
        return plan
    return None


def list_plans(ctx, limit: int = 10) -> list:
    """最近的 plan（磁盘按 mtime 倒序，再补上还没落盘的内存份）。"""
    out = []
    d = data_dir(ctx)
    if d and os.path.isdir(d):
        items = []
        try:
            for n in os.listdir(d):
                if n.startswith("plan-") and n.endswith(".json"):
                    full = os.path.join(d, n)
                    try:
                        items.append((os.path.getmtime(full), n, full))
                    except OSError:
                        continue
        except OSError:
            items = []
        items.sort(reverse=True)
        for mt, n, full in items[:limit]:
            info = {"plan_id": n[len("plan-"):-len(".json")],
                    "saved": int(mt)}
            try:
                with open(full, "r", encoding="utf-8") as f:
                    p = json.load(f)
                info.update({
                    "left": (p.get("left") or {}).get("root"),
                    "right": (p.get("right") or {}).get("root"),
                    "counts": p.get("counts"),
                    "created": p.get("created"),
                })
            except (OSError, ValueError):
                pass
            out.append(info)

    known = {x["plan_id"] for x in out}
    for pid, p in list(_MEM.items()):
        if pid in known:
            continue
        out.append({
            "plan_id": pid,
            "saved": 0,
            "left": (p.get("left") or {}).get("root"),
            "right": (p.get("right") or {}).get("root"),
            "counts": p.get("counts"),
            "created": p.get("created"),
            "note": "只在内存里（没有工作区，或还没落盘）",
        })
    return out
