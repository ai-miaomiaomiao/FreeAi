# -*- coding: utf-8 -*-
"""会话结算：一轮结束时算一遍账，**只在发现问题时**往 `free/todo/待办.md` 追加。

为什么不让模型来写点评：结算是机械判断 —— 命中率 / 压缩次数 / 清单余项 /
异常原因 / 耗时全是现成的数，再叫一次模型要几秒到几十秒，还会把「这轮干了什么」
写成一篇没有信息量的总结。规则命中才写字，没命中一个字节都不写 ——
那个文件是给人看的待办清单，不是日志。

目录取 `<工作区>/free/todo/`，**不存在就静默跳过**：别人的工程里没这个目录，
不能给它凭空造一个。

另有一份**跨工作区**的经验候选池 `<web_runtime>/free/ai_memory/经验候选.md`，
和 `free/todo/待办.md` 并列：一个记待办，一个记经验。同一个坑在几个工程里反复
出现，说明它是「这套环境的问题」而不是「这个工程的问题」—— 这类东西写在工作区
`.ai/` 里带不走，所以按工作区名集中记一份。刻意**不**自动写进 `~/.web_ai/记忆.md`：
那份所有工作区共享，写坏一次影响全部对话，候选池等人认。
"""

from __future__ import annotations

import os
import time

import agent_todo

#: 上报文件（相对工作区根，逐级拼）
REPORT_REL = ("free", "todo", "待办.md")

#: 经验候选（相对宿主目录，逐级拼）。和待办并列放在 `<web_runtime>/free/` 下：
#: 一个记「还没办的事」，一个记「踩过的坑」。**仍然不自动进全局记忆** ——
#: `~/.web_ai/记忆.md` 所有工作区共享，写坏会影响全部对话；候选池等人认。
NOTE_REL = ("free", "ai_memory", "经验候选.md")

#: 宿主目录的覆盖变量（测试用；正常走 DEFAULT_NOTE_HOME）
NOTE_HOME_ENV = "WEB_AI_MEMORY_HOME"
#: `free/` 的宿主：跨工作区共用一份，所以固定在 web_runtime 下
DEFAULT_NOTE_HOME = r"%USERPROFILE%\web_runtime"

#: miss 占比高于这个值就上报
CACHE_MISS_RATIO = 0.15
#: 低于这个量级不看命中率：短会话 miss 天然高（前缀还没建起来），报了是噪音
CACHE_MISS_MIN_TOKENS = 500000
#: 当前上下文占到窗口这个比例、还一次没压缩过 → 上报。
#: 判据**不能**用累计 token：累计只说明聊得久，当前历史可能只占窗口几个点，
#: 那时本来就不该压缩（折叠的触发条件见 agent_llm.py 的 _maybe_compact），
#: 拿累计值判会把长会话全部误报。
NO_COMPACT_CTX_RATIO = 0.5
#: 单轮耗时超过这个值（10 分钟）→ 上报
SLOW_ROUND_MS = 600000
#: 清单余项最多列几条（再多这一行就没法看了）
MAX_TODO_LINES = 5


def _num(n) -> str:
    """千分位。上线时人眼要能一眼分出 9 万和 964 万。"""
    return "{:,}".format(int(n or 0))


def _hms(ms: int) -> str:
    sec = int((ms or 0) / 1000)
    if sec < 60:
        return "%d 秒" % sec
    return "%d 分 %d 秒" % (sec // 60, sec % 60)


def _cache_text(hit: int, miss: int) -> str:
    tot = int(hit or 0) + int(miss or 0)
    if not tot:
        return "无数据"
    return "%.1f%%" % (100.0 * int(hit or 0) / tot)


def findings(sess, ai_dir: str, stats: dict, usage: dict | None = None) -> list:
    """跑一遍规则，返回命中的问题列表，每项 `(key, 写进文件的那一行)`。

    纯计算：只读 `sess` 的累计字段和本轮的 `stats`，外加读一次 todo 清单。

    usage: `sess.usage(cfg)` 的返回值，用其中的 `estimated_tokens`（当前历史
        估算）和 `context_tokens`（窗口上限）判断上下文占用；拿不到时那条规则不报。
    """
    out = []
    stats = stats or {}
    hit = int(getattr(sess, "total_cache_hit", 0) or 0)
    miss = int(getattr(sess, "total_cache_miss", 0) or 0)
    total = int(getattr(sess, "total_tokens", 0) or 0)
    compacted = int(getattr(sess, "compact_count", 0) or 0)

    if total >= CACHE_MISS_MIN_TOKENS and (hit + miss) > 0:
        ratio = float(miss) / (hit + miss)
        if ratio > CACHE_MISS_RATIO:
            out.append((
                "cache_miss",
                "缓存命中率只有 %s（miss %s tk）→ 折叠/裁剪在反复动历史中段，"
                "看 md/上下文预算-只超87token就整轮报废.md"
                % (_cache_text(hit, miss), _num(miss))))

    ctx = int((usage or {}).get("context_tokens") or 0)
    used = int((usage or {}).get("estimated_tokens") or 0)
    # ctx <= 0 表示拿不到窗口大小（调用方没传 usage）：宁可漏报，也别拿累计值瞎猜。
    if ctx > 0 and not compacted and float(used) / ctx >= NO_COMPACT_CTX_RATIO:
        out.append((
            "no_compact",
            "当前上下文 %s / %s tk（%.0f%%）一次都没压缩过 → 每轮全量重发历史，"
            "看 md/上下文预算-只超87token就整轮报废.md"
            % (_num(used), _num(ctx), 100.0 * used / ctx)))

    sid = str(getattr(sess, "id", "") or "")
    try:
        left = [x for x in agent_todo.load(ai_dir, sid)
                if str(x.get("status") or "") in ("pending", "doing")]
    except Exception:
        left = []
    if left:
        heads = "；".join(str(x.get("text") or "")[:40] for x in left[:MAX_TODO_LINES])
        out.append((
            "todo_left",
            "清单还剩 %d 项没做完：%s" % (len(left), heads)))

    abort = str(stats.get("abort_reason") or "").strip()
    if abort:
        out.append(("abort", "上一轮异常中断：%s" % abort[:160]))

    ms = int(stats.get("elapsed_ms") or 0)
    if ms >= SLOW_ROUND_MS:
        out.append((
            "slow",
            "单轮耗时 %s → 看 .ai/runtime.log 里的 api.slow / ui.stall" % _hms(ms)))
    return out


def report_path(ws_root: str) -> str:
    return os.path.join(ws_root, *REPORT_REL) if ws_root else ""


def _note_home() -> str:
    """候选池的宿主目录：环境变量 → 固定目录 → `~/.web_ai` 兜底。

    固定目录是为了和 `free/todo` 并列、跨工作区共用一份。兜底只在 web_runtime
    不在本机时走到，那时路径会变成 `~/.web_ai/free/ai_memory/…`。
    """
    env = (os.environ.get(NOTE_HOME_ENV) or "").strip()
    if env:
        return env
    if DEFAULT_NOTE_HOME and os.path.isdir(DEFAULT_NOTE_HOME):
        return DEFAULT_NOTE_HOME
    return _global_dir()


def _global_dir() -> str:
    """`~/.web_ai`。只在 `_note_home()` 的固定目录不存在时兜底，不参与正确性。"""
    try:
        import agent_tools
        return agent_tools.global_memory_dir()
    except Exception:
        try:
            return os.path.join(os.path.expanduser("~"), ".web_ai")
        except Exception:
            return ""


def note_path() -> str:
    home = _note_home()
    return os.path.join(home, *NOTE_REL) if home else ""


def _ws_name(ws_root: str) -> str:
    """工作区名（只看末级目录）—— 候选池里必须能看出这条属于哪个工程。"""
    try:
        name = os.path.basename(os.path.normpath(ws_root)) if ws_root else ""
    except Exception:
        name = ""
    return name or "未知工作区"


def pile(items, sess, ws_root: str) -> int:
    """把命中的问题按工作区追加到 `free/ai_memory/经验候选.md`，返回写了几条。

    去重靠行尾的 `<!-- note:<sid>:<key> -->`：不靠内存，进程重启后照样有效。
    """
    path = note_path()
    if not items or not path:
        return 0
    sid = str(getattr(sess, "id", "") or "") or "?"
    try:
        old = ""
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                old = f.read()
        add = []
        for key, text in items:
            tag = "<!-- note:%s:%s -->" % (sid, key)
            if tag in old:
                continue
            add.append("- [ ] [%s] %s %s" % (_ws_name(ws_root), text, tag))
        if not add:
            return 0
        head = ""
        if not old:
            head = ("# 跨工作区经验候选\n\n"
                    "和 `free/todo/待办.md` 并列：那个记待办，这里记踩过的坑。\n"
                    "由会话结算自动追加，**不会自动进入 `记忆.md`**。\n"
                    "确认可复用就手动挪进 `~/.web_ai/记忆.md`，然后删掉这一行。\n\n")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(head + "\n".join(add) + "\n")
        return len(add)
    except Exception:
        return 0


def digest(limit: int = 12) -> list:
    """候选池里最近的几条（人读的 markdown 行），给「哪些坑反复出现」用。"""
    path = note_path()
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            rows = [ln.strip() for ln in f if ln.startswith("- [ ]")]
    except Exception:
        return []
    return rows[-int(limit):] if limit else rows


def after_round(sess, ws_root: str, ai_dir: str, stats: dict,
                usage: dict | None = None) -> dict:
    """一轮结束后调用。**永不抛异常**（它在 finally 里，抛出去会盖住真错误）。

    返回 `{"written": 写了几行, "problems": [...], "skipped": 原因}`。
    同一个会话只报一次：文件里已有 `<!-- settle:<sid> -->` 就跳过。

    usage: `sess.usage(cfg)` 的结果，原样转给 `findings`（判断上下文占用）。
    """
    try:
        items = findings(sess, ai_dir, stats, usage)
    except Exception:
        return {"written": 0, "problems": []}
    if not items:
        return {"written": 0, "problems": []}

    # 候选池和工作区清单互不影响：工程里可能没有 free/todo（那就不写项目清单），
    # 但「这个坑别的项目也踩过」仍然值得攒，所以先 pile 一次。
    notes = pile(items, sess, ws_root)

    path = report_path(ws_root)
    sid = str(getattr(sess, "id", "") or "") or "?"
    try:
        # 目录是**人**在用的（web_runtime/free/todo）；没有就不写，别自己造。
        if not path or not os.path.isdir(os.path.dirname(path)):
            return {"written": 0, "notes": notes, "problems": items, "skipped": "no_dir"}

        tag = "<!-- settle:%s -->" % sid
        old = ""
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    old = f.read()
            except Exception:
                old = ""
        if tag in old:
            return {"written": 0, "notes": notes, "problems": items, "skipped": "dup"}

        head = "\n## %s · %s · 累计 %s tk / 命中 %s\n" % (
            sid, time.strftime("%Y-%m-%d %H:%M"),
            _num(getattr(sess, "total_tokens", 0)),
            _cache_text(getattr(sess, "total_cache_hit", 0),
                        getattr(sess, "total_cache_miss", 0)))
        body = head + "\n".join("- [ ] %s" % text for _, text in items) + "\n" + tag + "\n"
        with open(path, "a", encoding="utf-8") as f:
            f.write(body)
        return {"written": len(items), "notes": notes, "problems": items}
    except Exception:
        # 写盘失败不能挡住对话：这只是一份备忘。
        return {"written": 0, "notes": notes, "problems": items}
