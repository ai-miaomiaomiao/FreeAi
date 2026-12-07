"""AI 改过哪些文件的「脏表」（进程内，给界面短轮询）。

为什么需要它：编辑器里自己保存文件是会通知界面的（html/js/80-editor.js 保存后
调 svn 的局部刷新），但 **AI 用工具改盘没有任何通知** —— 以前只能靠 SVN 面板
30 秒一次的全量兜底扫描，而一次全量 status 要遍历几十个副本、约 2 秒。

做法：工具执行完在这里记一笔，界面每 2.5 秒取一次增量，只重扫那几个文件所属的
子树。为什么不推送：全工程没有 SSE 广播通道（web_agent 里那条 text/event-stream
是单次聊天用的），为这件事新开一条链路不划算，而 2.5 秒的延迟用户感知不到。

独立成模块是为了断开循环 import：`agent_actions`（记账方）不能导入插件，
`plugins/svn_tools`（读账方）又不该被下层依赖。
"""

from __future__ import annotations

import threading

#: 环形上限。界面 2.5 秒拉一次，正常攒不到这么多；真到顶就丢最老的 ——
#: 丢的是"界面已经来不及处理的旧记录"，丢掉它们比无限增长好。
MAX_EVENTS = 500

#: 定位不到具体文件的记账（跑命令 / 跑脚本）。界面见到它退回全量刷新。
ANY = "*"

_LOCK = threading.Lock()
_seq = 0
_events = []          # [(seq, (path, ...)), ...]


def mark(paths) -> None:
    """记一笔：这些路径刚被改过。重复记无害（读的时候按路径去重）。"""
    global _seq
    if isinstance(paths, str):
        paths = [paths]
    items = []
    for p in (paths or ()):
        s = str(p or "").strip()
        if s and s not in items:
            items.append(s)
    if not items:
        return
    with _LOCK:
        _seq += 1
        _events.append((_seq, tuple(items)))
        if len(_events) > MAX_EVENTS:
            del _events[:len(_events) - MAX_EVENTS]


def since(cursor: int = 0):
    """读走 cursor 之后记下的路径，返回 (新 cursor, 路径列表)。

    cursor 传负数表示「不要历史，只要当前位置」—— 界面刚打开时用这个，
    否则会把上一次会话的旧记录当成"刚刚改的"，白扫一遍。
    cursor 比当前值还大（服务重启、计数器归零）时当作从头开始：
    那些记录本来也已经没了。
    """
    global _seq
    with _LOCK:
        cur = _seq
        if cursor < 0:
            return cur, []
        out = []
        for seq, paths in _events:
            if seq <= cursor:
                continue
            for p in paths:
                if p not in out:
                    out.append(p)
        return cur, out


def clear() -> None:
    """清空（测试用）。"""
    global _seq
    with _LOCK:
        _seq = 0
        _events.clear()
