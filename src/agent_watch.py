"""服务端卡死现场取证：在飞请求表 + 全局阻塞判定 + 全线程栈落盘。

为什么需要它：2026-11-16 09:45~09:47 那次「所有会话一起中断」，事后能证明的
只有「整体停摆 → 看门狗 8 秒连探两次失败 → Stop-Process 强杀」，证明不了
**卡在哪一行** —— 原进程没留线程栈，日志里也没有请求开始/结束时间。

这里只做观测，不改任何业务分支：
- 每个 HTTP 请求进来记一条、出去删一条（`enter` / `leave`）；
- 一个守护线程每 5 秒扫一遍，当「同一时刻有 ≥3 个**短**请求在飞、且各自已超
  90 秒」就认定全局阻塞。用「≥3 个」而不是「单个超 20 秒」，是为了不把
  `run_command` / `/api/chat/live` 这类本来就慢的长请求误判成卡死；
- 触发时用 faulthandler 把所有线程的栈 dump 到 `.ai/hang-<时间戳>.log`，
  同一次卡死只 dump 一次，全部恢复后才允许下一次。

正常运行时它零输出、零磁盘写入。
"""

from __future__ import annotations

import faulthandler
import os
import threading
import time

# 在飞表：tok -> (path, kind, t0, thread_name)
_inflight: dict[int, tuple] = {}
_lock = threading.Lock()
_seq = 0

_CHECK_EVERY = 5.0      # 守护线程扫描间隔（秒）
# 单个短请求在飞多久算可疑（秒）。
#
# 15 秒太短了：`/api/chat/stream` 的绝大部分时间就是**等上游模型吐字**，正常一轮
# 回答本来就超过 15 秒。用户开两三个标签页并行提问时必然满足「同时 3 个超 15 秒」，
# 于是每次都在 `.ai/` 下写一份 hang-*.log —— 2026-11-19 20:07 那份就是这么来的：
# 三个请求的栈全在 `iter_lines()` / `socket.readinto()`，主线程每 0.2 秒轮询一次
# 停止位，都是健康的，一条死锁特征都没有。
#
# 90 秒仍小于 `agent_llm._SSE_IDLE_LIMIT`（120 秒，上游真死时由它收尾），
# 所以真卡死在一个半分钟内照样留得下证据，而正常的长回答不再误报。
_STUCK_AFTER = 90.0    # 单个短请求在飞多久算可疑（秒）
_STUCK_COUNT = 3       # 同时几个可疑短请求才认定全局阻塞

_dumped = False         # 本次卡死是否已经 dump 过
_started = False
_base_provider = None   # () -> ai_dir，由 web_agent 在启动时注入


def set_base_provider(fn) -> None:
    """注入「当前 ai_dir」的取值函数（web_agent 启动时调一次）。"""
    global _base_provider
    _base_provider = fn


def enter(path: str, kind: str = "short") -> int:
    """记一条在飞请求，返回用于 `leave` 的令牌。"""
    global _seq
    with _lock:
        _seq += 1
        tok = _seq
        _inflight[tok] = (str(path or ""), str(kind or "short"), time.time(),
                          threading.current_thread().name)
        return tok


def leave(tok: int) -> None:
    """请求结束，移出在飞表。"""
    with _lock:
        _inflight.pop(tok, None)


def snapshot() -> list:
    """当前在飞请求的快照（按耗时降序由调用方排）。"""
    with _lock:
        items = list(_inflight.items())
    now = time.time()
    return [{"tok": t, "path": p, "kind": k, "ms": int((now - t0) * 1000),
             "thread": th} for t, (p, k, t0, th) in items]


def _ai_dir() -> str:
    """把注入的 ai_dir 归一成真正能写的目录（兼容带 / 不带 `.ai` 两种）。"""
    b = str((_base_provider() if _base_provider else "") or "")
    if not b:
        return os.path.join(os.getcwd(), ".ai")
    tail = b.rstrip("\\/").replace("\\", "/").split("/")[-1]
    return b if tail == ".ai" else os.path.join(b, ".ai")


def _write_dump(reason: str, items: list) -> str:
    """把线程栈和现场写进 `.ai/hang-<时间戳>.log`，返回路径（失败给空串）。"""
    d = _ai_dir()
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        d = os.getcwd()
    ts = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(d, "hang-%s.log" % ts)
    try:
        fd = open(path, "a", encoding="utf-8")
    except OSError:
        return ""
    try:
        fd.write("=== %s ===\n" % ts)
        fd.write("原因：%s\n" % reason)
        fd.write("线程数：%d\n" % threading.active_count())
        try:
            import psutil
            fd.write("RSS：%.0f MB\n" % (psutil.Process().memory_info().rss / 1048576.0))
        except Exception:
            pass
        fd.write("在飞请求：%d 个\n" % len(items))
        for it in sorted(items, key=lambda x: -x["ms"]):
            fd.write("  %8.1fs  %-6s %s  thread=%s\n"
                     % (it["ms"] / 1000.0, it["kind"], it["path"][:140], it["thread"]))
        fd.write("\n--- 全部线程栈（faulthandler）---\n")
        fd.flush()
        try:
            faulthandler.dump_traceback(file=fd, all_threads=True)
        except Exception as e:
            fd.write("dump 失败：%s\n" % e)
        fd.flush()
    finally:
        try:
            fd.close()
        except Exception:
            pass
    return path


def _loop() -> None:
    global _dumped
    while True:
        time.sleep(_CHECK_EVERY)
        try:
            items = snapshot()
            hot = [x for x in items
                   if x["kind"] == "short" and x["ms"] >= _STUCK_AFTER * 1000]
            if len(hot) >= _STUCK_COUNT:
                if not _dumped:
                    _dumped = True
                    reason = ("同时 %d 个短请求在飞且均超 %.0f 秒"
                              % (len(hot), _STUCK_AFTER))
                    path = _write_dump(reason, items)
                    print("[watch] 检测到全局阻塞：%s，栈已写入 %s" % (reason, path),
                          flush=True)
            elif _dumped and not hot:
                _dumped = False
                print("[watch] 已恢复（可疑短请求已清空）", flush=True)
        except Exception as e:              # 观测线程自己不能挂
            print("[watch] 扫描失败：%s" % e, flush=True)


def start() -> None:
    """起守护线程（重复调用无副作用）。"""
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, daemon=True, name="agent-watch").start()
