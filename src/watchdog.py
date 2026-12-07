#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""看门狗：盯着 web_agent.py 活着，死了只记日志，**绝不自动重启**。

为什么单独写一个进程，而不是放进 web_agent 自己里：
    进程被 kill / OOM / 崩溃时，它自己已经没有机会执行任何代码了。
    "自己监控自己"在原理上就不成立，必须有一个独立的监工。

为什么只观察、不动手：
    2026-11-28 12:07 那次故障：服务只是被几条长连接 + 高频轮询挤到
    "几秒内 accept 不过来"，看门狗按「连续 3 次探测失败」判死，
    Stop-Process 把整个进程杀了 —— 在途的 stream 全断、掉一张待办卡、
    还要重新登录。误杀的代价远大于"多红几分钟"，所以这里只管记录：
    探不到就写一行，人看到红托盘自己决定要不要重启。

怎么判断"活着"：
    端口（默认 8000）上有人 listening 就算活着 —— 最硬也最便宜的证据，
    不依赖进程句柄和 PID 文件。连续 FAIL_THRESHOLD 次探不到才记一行
    "无响应"，免得"刚要 listen、主线程正忙"那一刻的抖动刷出假告警。

启动方式（不需要管理员权限）：
    python src/watchdog.py            # 前台跑，Ctrl+C 停
    pythonw src/watchdog.py           # 无窗口后台跑（推荐，配合开机自启）
    python src/watchdog.py --once     # 开机自启用：没在跑就拉一次，然后退出
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time

# ---------------------------------------------------------------------------
# 路径 / 常量
# ---------------------------------------------------------------------------

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(SRC_DIR)

#: 服务端口。和 web_agent 的默认值一致；环境变量 AGENT_PORT 可覆盖。
PORT = int(os.environ.get("AGENT_PORT", "8000"))

#: PID 锁文件。web_agent 自己写，这里只读。
PID_FILE = os.path.join(ROOT_DIR, ".ai", "server.pid")

#: 看门狗自己的日志。和服务的 agent.log 分开，否则服务死了就没人写它了。
LOG_FILE = os.path.join(ROOT_DIR, ".ai", "watchdog.log")

#: 连续多少次探测失败才记一行"无响应"。别调小：服务刚要 listen、或者主线程
#: 正跑长任务的那一两秒里，connect 会失败但服务其实是活的。
FAIL_THRESHOLD = 3

#: 两轮探测之间的间隔（秒）。探测本身只是一次 connect，代价很低；
#: 「几次算无响应」由 FAIL_THRESHOLD 决定，这里不用为省 CPU 拉长间隔。
CHECK_INTERVAL = 4.0

#: 取进程列表的 PowerShell 前缀（托盘判活的回落路径用，见 `_tray_running`）。
#: Windows 7 自带 PowerShell **2.0**，`Get-CimInstance` 是 PS3 才加的；直接用它
#: 会抛 CommandNotFoundException，被 `capture_output` 吞进 stderr，于是"托盘在
#: 不在"静默失效：判活永远 False，托盘被反复拉起（界面上就是越积越多）。
#: 先探一次再调用，PS2 走 Get-WmiObject，PS3+ 走 Get-CimInstance（2026-11-23 实测）。
_PS_PROC_QUERY = (
    "$q = 'Get-WmiObject'; "
    "if (Get-Command Get-CimInstance -ErrorAction SilentlyContinue) "
    "{ $q = 'Get-CimInstance' }; "
    "& $q Win32_Process "
)

#: 单次端口探测（connect）的最长等待。见 _port_listening 的说明。
PROBE_TIMEOUT = 3.0

#: `--once` 拉起后等端口监听的最长时间。等不到就记一笔（带子进程日志尾巴）退出。
START_TIMEOUT = 45.0

#: 日志超过这个大小就轮转一份 .1（只留一代，够查问题了）。
LOG_MAX_BYTES = 2 * 1024 * 1024

#: 托盘重启的退避：30 秒起，每次翻倍，封顶 5 分钟。
#: 托盘不该常死；这条曲线是为了让"托盘一上来就崩"的 bug 不会变成无限刷进程。
TRAY_BACKOFF_MIN = 30.0
TRAY_BACKOFF_MAX = 300.0

#: 托盘的进程名判据用不到也没关系 —— 现在优先问互斥体（见 `_tray_running`）。
TRAY_MUTEX = "Local\\WebAIAgentTray"

#: 看门狗自己的单实例互斥体名。**必须和 tray.py 里的常量逐字一致**：
#: 托盘靠它判断"守护在不在"，对不上不会报错，只会永远显示"守护:无"。
WATCHDOG_MUTEX = "Local\\WebAIAgentWatchdog"

#: 托盘脚本。看门狗负责把它拉起来 —— 让看门狗当唯一"总开关"，
#: 托盘和服务要死一起死、要活一起活，用户不用记两套启动方式。
TRAY_SCRIPT = os.path.join(SRC_DIR, "tray.py")


#: 服务子进程的 stdout / stderr 落在这里（见 `_launch`）。服务起不来的真正
#: 原因（缺 api_key、端口被别的程序占了、Python traceback）全在这个文件里，
#: 而 watchdog.log 只记「拉起 / 退出码」。所以出错时要把它摘几行进 watchdog.log。
CHILD_LOG = os.path.join(ROOT_DIR, ".ai", "watchdog-child.log")

#: 出错时从子进程日志摘多少行。8 行足够盖住一条 traceback 的尾巴 + 前面那行
#: 主动打印的错误说明。
CHILD_TAIL_LINES = 8


def _open_log_append():
    """以追加方式打开看门狗日志，**文件是新建的才写 BOM**。

    为什么非要有 BOM：watchdog.log 几乎全是中文，而 PowerShell 的
    Get-Content、记事本都是「看到 BOM 才当 UTF-8，看不到就按系统 ANSI
    （中文机器上是 GBK）解码」。无 BOM 的 UTF-8 中文在那里读出来就是
    `宸叉媺璧锋湇鍔★細PID` 这种乱码 —— 用户第一反应是"日志坏了"，
    排查从这里就断掉了。

    为什么不能一直用 utf-8-sig 追加：那个编码器**每新建一次就写一次 BOM**，
    追加模式下会变成**每一行前面都插个 BOM**，文件直接毁掉。
    所以只对空文件用带 BOM 的方式打开，后续一律纯 utf-8 追加。
    """
    enc = "utf-8"
    try:
        if not os.path.exists(LOG_FILE) or os.path.getsize(LOG_FILE) == 0:
            enc = "utf-8-sig"
    except OSError:
        pass
    return open(LOG_FILE, "a", encoding=enc)


def _log(msg: str) -> None:
    """写一行日志。时间 + 内容，同时打到控制台（前台跑时能直接看）。"""
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        try:
            if os.path.getsize(LOG_FILE) > LOG_MAX_BYTES:
                old = LOG_FILE + ".1"
                if os.path.exists(old):
                    os.remove(old)
                os.replace(LOG_FILE, old)
        except OSError:
            pass
        with _open_log_append() as f:
            f.write(line + "\n")
    except OSError:
        pass          # 日志写不了不能影响看门狗本职


# ---------------------------------------------------------------------------
# 存活判断
# ---------------------------------------------------------------------------

def _port_listening(port: int = PORT, host: str = "127.0.0.1") -> bool:
    """端口上有人在听吗。

    用 connect 而不是 bind：bind 成功只说明"没人占"，不代表"服务起来了"；
    能连上才说明确实有一个 HTTP 服务在 8000 上答应。

    超时取 3 秒而不是 1 秒：服务主线程被长任务拖住时（svn status 1.6s、
    board/state 9.5s），connect 不会立刻被拒，而是排在 backlog 里等，1 秒
    根本不够 —— 19:50 那次假死就是这么被误判成"死了"的。端口真关着时
    connect 走的是 ECONNREFUSED，立刻返回，不吃这个超时。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(PROBE_TIMEOUT)
    try:
        s.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def _pid_alive(pid: int) -> bool:
    """这个 PID 还活着吗。

    和 web_agent._pid_alive 同一套做法：Windows 上不能 `os.kill(pid, 0)`
    （那会真的把进程杀掉），必须走 OpenProcess + GetExitCodeProcess。
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
            if not h:
                return False
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(h)
            return bool(ok) and code.value == 259      # STILL_ACTIVE
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_pid() -> int:
    """读 .ai/server.pid。读不到或内容不是数字都返回 0。"""
    try:
        with open(PID_FILE, "r", encoding="utf-8") as f:
            return int((f.read() or "").strip() or 0)
    except (OSError, ValueError):
        return 0


def _child_tail(lines: int = CHILD_TAIL_LINES) -> list:
    """摘子进程日志最后几行。

    服务为什么起不来（缺 api_key、端口被占、导入报错）写在
    `watchdog-child.log` 里，而用户/排查的人通常只看 `watchdog.log`。
    把尾巴抄过来，一个文件就能看出根因，不用再教别人去翻第二个文件。
    """
    try:
        with open(CHILD_LOG, "r", encoding="utf-8", errors="replace") as f:
            rows = f.read().splitlines()
    except OSError:
        return []
    rows = [r.rstrip() for r in rows if r.strip()]
    return rows[-lines:] if lines > 0 else rows


def _log_child_error(head: str) -> None:
    """把子进程日志的尾巴抄进 watchdog.log。

    用户/同事只会看 watchdog.log（甚至只看托盘颜色）。服务起不来的真原因
    （缺 api_key、端口被别的程序占了、traceback）原本只在另一个文件里，
    所以这里主动搬运一次，让单文件排查成立。
    """
    tail = _child_tail()
    if not tail:
        _log(head + "（watchdog-child.log 为空或读不到）")
        return
    _log(head + "（watchdog-child.log 末尾 %d 行）" % len(tail))
    for row in tail:
        _log("  | " + row)


def _config_port() -> int:
    """读 agent_config.json 里的 port；读不到返回 0。

    本文件、`tray.py`、`start.bat` 都只认 AGENT_PORT 环境变量（缺省 8000），
    而服务真正的端口来自 agent_config.json。两者一旦不一致，就是
    「服务监听 A、这里探 B」→ 每次探测都失败 → 托盘一直红（历史故障，
    见 md/开机自启-托盘-应用模式.md 第一节）。

    这里**只告警、不自动跟随**：自动跟随会让「环境变量 > 配置文件」这条
    既定优先级变得不可推理，而且托盘、看门狗各自去读配置，三方谁赢就更说不清。
    """
    import json
    path = os.path.join(ROOT_DIR, "agent_config.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return int(json.load(f).get("port") or 0)
    except Exception:
        return 0


def _warn_port_mismatch() -> None:
    """端口三处不一致时留一条能直接照着改的日志。"""
    if os.environ.get("AGENT_PORT"):
        return          # 显式给了环境变量，配置文件的 port 本来就不生效
    want = _config_port()
    if want and want != PORT:
        _log("⚠ 端口不一致：看门狗按 %d 探测，但 agent_config.json 写的是 %d。"
             "服务会去监听 %d，于是这里永远探不到，托盘会一直红。"
             "处理：把 agent_config.json 的 port 改成 %d，"
             "或设 AGENT_PORT=%d 后重启看门狗。"
             % (PORT, want, want, PORT, want))


def _resolve_python() -> str:
    """找解释器。

    坑：`python` 有时是 PyManager 那种启动器，它拉起子进程后自己立刻退出。
    那样看门狗手上的 subprocess 句柄会马上 poll() 成"已退出"，于是误判
    服务死了，反复重启。所以优先用 sys.executable —— 那是当前正在运行的
    真实二进制，最可靠。
    """
    if sys.executable and os.path.exists(sys.executable):
        # 用 python.ex 启动自己时，executable 就是那个 exe；但要拉的是
        # web_agent.py，用同一个解释器最省事。
        return sys.executable
    for cand in ("python.exe", "python"):
        try:
            r = subprocess.run([cand, "-c", "import sys;print(sys.executable)"],
                               capture_output=True, timeout=10, text=True,
                               # 只是试探解释器路径，别在桌面上闪一个黑框
                               creationflags=getattr(subprocess,
                                                     "CREATE_NO_WINDOW", 0))
            p = (r.stdout or "").strip()
            if r.returncode == 0 and p and os.path.exists(p):
                return p
        except Exception:
            continue
    return "python"


def _has_module(py: str, name: str) -> bool:
    """这个解释器里有没有某个包。

    探不动（起不来 / 超时）按"有"处理：宁可让服务自己去报错，也不要因为看门狗
    探测失败就拒绝启动。
    """
    try:
        r = subprocess.run([py, "-c", "import " + name],
                           capture_output=True, timeout=20,
                           creationflags=getattr(subprocess,
                                                 "CREATE_NO_WINDOW", 0))
        return r.returncode == 0
    except Exception:
        return True


def _launch() -> subprocess.Popen | None:
    """拉起服务。返回子进程对象，失败返回 None。

    和 start.bat 的关键差异：这里**不阻塞**（Popen 立刻返回），所以 `--once`
    拉起后能立刻往下走；同时不经过 cmd，没有 `pause` 把进程挂住。

    输出重定向到 .ai/watchdog-child.log：服务自己的 agent.log 只记 handler
    异常，标准输出里的启动报错、Python traceback 都在这里。
    """
    py = _resolve_python()
    script = os.path.join(SRC_DIR, "web_agent.py")
    if not os.path.exists(script):
        _log("找不到 %s，放弃启动" % script)
        return None

    # 缺 requests 时 Popen 照样成功，子进程在 import 阶段就死了，看门狗这边只
    # 看到"没起来"，真正的 ModuleNotFoundError 埋在 CHILD_LOG 里。先用**将要
    # 拉起子进程的那个解释器**探一次 —— 不能拿 sys.executable 探，_resolve_python()
    # 返回的可能不是同一个（比如指定了别的 python.exe）。
    if not _has_module(py, "requests"):
        _log("⚠ %s 缺 requests，服务起不来；装它：\"%s\" -m pip install requests"
             % (py, py))
        return None

    out_path = CHILD_LOG
    try:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        out = open(out_path, "a", encoding="utf-8", errors="replace")
    except OSError:
        out = subprocess.DEVNULL

    env = dict(os.environ)
    env.setdefault("PYTHONUNBUFFERED", "1")     # 否则重定向后输出是块缓冲，看不到实时日志
    env.setdefault("PYTHONIOENCODING", "utf-8")

    creation = 0
    if os.name == "nt":
        # 独立进程组：看门狗自己被 Ctrl+C 结束时，不要连带把服务干掉；
        # 同时避免服务继承控制台信号。
        creation = 0x00000200      # CREATE_NEW_PROCESS_GROUP

    try:
        p = subprocess.Popen(
            [py, script],
            cwd=ROOT_DIR,             # 和 start.bat 的 `cd /d "%~dp0"` 一致
            stdout=out, stderr=subprocess.STDOUT,
            env=env,
            creationflags=creation,
            close_fds=True,
        )
        _log("已拉起服务：PID %d（%s）" % (p.pid, py))
        return p
    except Exception as e:
        _log("拉起服务失败：%s" % e)
        return None
    finally:
        if out is not subprocess.DEVNULL:
            try:
                out.close()
            except OSError:
                pass


def _wait_ready(proc: subprocess.Popen | None, timeout: float = START_TIMEOUT) -> bool:
    """等它把 8000 真正监听起来。"""
    end = time.time() + timeout
    while time.time() < end:
        if proc is not None and proc.poll() is not None:
            return False           # 已经退出了，别等了
        if _port_listening():
            return True
        time.sleep(0.5)
    return False


# ---------------------------------------------------------------------------
# 托盘
# ---------------------------------------------------------------------------

def _mutex_exists(name: str):
    """这个会话里有没有同名互斥体。True 有 / False 没有 / None 查不了。

    用 OpenMutexW 只查存在性，不会干扰持有者；一次系统调用，不 spawn 子进程。
    比原来 spawn PowerShell 查 CIM 快几个数量级，也不会因为超时被误判成"不在"。
    """
    if os.name != "nt":
        return None
    import ctypes
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenMutexW.restype = ctypes.c_void_p
        k32.OpenMutexW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
        k32.CloseHandle.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k32.OpenMutexW(0x00100000, False, name)     # SYNCHRONIZE
    except Exception:
        return None
    if not h:
        return False
    try:
        k32.CloseHandle(ctypes.c_void_p(h))
    except Exception:
        pass
    return True


def _tray_running() -> bool:
    """托盘进程还活着吗。

    先问托盘的互斥体（`Local\\WebAIAgentTray`，见 tray.py 的 `_acquire_guard`）：
    托盘活着就一定持有它，进程一死系统自动释放，没有残留 —— 这是最准也最便宜的
    判据。问不到（老版本托盘、非 Windows）才退回数进程。

    为什么要留回落：旧版本托盘没有互斥体，退回数进程至少还能把它认出来，
    免得升看门狗时又拉出第二个图标。
    """
    if os.name != "nt":
        return False
    if not os.path.exists(TRAY_SCRIPT):
        return False
    m = _mutex_exists(TRAY_MUTEX)
    if m is not None:
        return m
    ps = (_PS_PROC_QUERY +
          "-Filter \"name='python.exe' OR name='pythonw.exe'\" | "
          "Where-Object { $_.CommandLine -like '*tray.py*' } | "
          "ForEach-Object { $_.ProcessId }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, timeout=15, text=True,
                           creationflags=0x08000000)     # CREATE_NO_WINDOW
        return any(x.strip().isdigit() for x in (r.stdout or "").splitlines())
    except Exception:
        return False


#: 单实例互斥体句柄。**必须一直持住**：进程活着就一直持有，退出时系统自动释放。
_GUARD = None


def _acquire_guard():
    """拿"每个会话一个"的命名互斥体，返回句柄 / None（已有实例）/ True（不适用）。

    为什么用互斥体而不是"数进程"：这台机器的 pythonw 是 PyManager 的启动器，
    它会以**同一条命令行**再拉起真正的解释器并陪跑 —— 按命令行数进程会数到
    两个"看门狗"，用最小 PID 判胜还可能出现"两个都退、谁都没跑"。

    为什么是 `Local\\` 而不是 `Global\\`：`Global` 需要额外权限，而且我们要的
    本来就是"每个登录会话一个"。开机触发的任务现在只跑 `--once`（起完服务就退），
    常驻的那个只可能来自登录触发。
    """
    if os.name != "nt":
        return True

    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    try:
        h = k32.CreateMutexW(None, 0, WATCHDOG_MUTEX)
    except Exception:
        return True                 # 拿不到就别拦着，宁可多跑一个也别谁都不跑
    err = ctypes.get_last_error()
    if not h:
        return True
    if err == 183:                  # ERROR_ALREADY_EXISTS
        try:
            k32.CloseHandle(ctypes.c_void_p(h))
        except Exception:
            pass
        return None
    return h


def _launch_tray() -> subprocess.Popen | None:
    """拉起托盘，返回子进程对象。

    用 pythonw.exe：托盘是常驻的小东西，不该在桌面上留一个黑窗口。
    pythonw 没有控制台，所以托盘自己会把异常写 .ai/tray.log。
    """
    if os.name != "nt" or not os.path.exists(TRAY_SCRIPT):
        return None
    if _tray_running():
        return None

    py = _resolve_python()
    # 把 python.exe 换成 pythonw.exe（同目录，成对存在）
    d, name = os.path.split(py)
    if name.lower() == "python.exe":
        cand = os.path.join(d, "pythonw.exe")
        if os.path.exists(cand):
            py = cand

    env = dict(os.environ)
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        p = subprocess.Popen(
            [py, TRAY_SCRIPT],
            cwd=ROOT_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=0x00000200 | 0x08000000,   # NEW_PROCESS_GROUP | NO_WINDOW
            close_fds=True,
        )
        _log("已拉起托盘：PID %d" % p.pid)
        return p
    except Exception as e:
        _log("拉起托盘失败：%s" % e)
        return None


# ---------------------------------------------------------------------------
# 主循环
# ---------------------------------------------------------------------------

def run_forever() -> int:
    # 单实例：两个计划任务 / 重复双击都会各拉一个，多实例会让"托盘该由谁拉起"
    # 变得不确定（见 _acquire_guard 的注释）。
    global _GUARD
    _GUARD = _acquire_guard()
    if _GUARD is None:
        _log("已有看门狗在运行（单实例互斥体已存在），本进程退出。")
        return 0

    _log("看门狗启动（只观察，不重启）。端口 %d，每 %.0fs 探测一次。"
         % (PORT, CHECK_INTERVAL))
    _log("日志：%s" % LOG_FILE)
    _warn_port_mismatch()

    tray_backoff = TRAY_BACKOFF_MIN  # 下次补托盘的等待（30,60,…封顶 300）
    last_tray = 0.0           # 上次尝试拉起托盘的时间

    # 托盘：右下角显示状态。崩了就补一次，但间隔按退避曲线拉长，
    # 免得托盘代码有 bug 时和看门狗互相刷重启、把整机拖死。
    _launch_tray()
    last_tray = time.time()

    if _port_listening():
        pid = _read_pid()
        _log("检测到服务已在运行（端口 %d，PID 文件=%s），开始监控。" % (PORT, pid or "无"))
    else:
        _log("启动时端口 %d 没有监听。看门狗只记录不拉起，需要服务请手动跑 start.bat。"
             % PORT)

    fails = 0          # 连续探测失败次数
    reported = False   # 这一轮"无响应"记过没有：记过就不再每 4 秒刷一行

    while True:
        try:
            # 托盘顺带看一眼：按退避曲线补，托盘正常在跑就把间隔收回 30s
            if time.time() - last_tray >= tray_backoff:
                last_tray = time.time()
                if _tray_running():
                    tray_backoff = TRAY_BACKOFF_MIN
                else:
                    _log("托盘不在了，重新拉起（下次补拉前等 %.0fs）。" % tray_backoff)
                    _launch_tray()
                    tray_backoff = min(tray_backoff * 2, TRAY_BACKOFF_MAX)

            if _port_listening():
                if reported:
                    _log("服务恢复响应（端口 %d）。" % PORT)
                    reported = False
                fails = 0
                time.sleep(CHECK_INTERVAL)
                continue

            fails += 1
            # 单次探不到很正常，连续失败才值得记；记过就安静等它自己好。
            if fails >= FAIL_THRESHOLD and not reported:
                reported = True
                pid = _read_pid()
                _log("服务无响应（连续 %d 次探测失败，端口 %d）。PID 文件=%s（%s）。"
                     "看门狗不自动重启：要恢复请手动跑 start.bat。"
                     % (fails, PORT, pid or "无",
                        "进程还在，多半是卡住了" if _pid_alive(pid) else "进程已不在"))
            time.sleep(CHECK_INTERVAL)

        except KeyboardInterrupt:
            _log("看门狗收到 Ctrl+C，退出（服务不受影响）。")
            return 0
        except Exception as e:      # 看门狗自己不能因为一次异常就退出
            _log("看门狗循环异常：%r，5 秒后继续。" % (e,))
            time.sleep(5)


def main(argv: list[str]) -> int:
    if "--once" in argv:
        # 开机自启用的（install_autostart.bat 的 WRAPBOOT）：看一眼，没在跑就
        # 拉一次，然后退出。**不杀任何进程** —— 端口上已经有人应答就说明服务
        # 活着，这里碰它就是 2026-11-28 那次事故的翻版。
        _warn_port_mismatch()
        if _port_listening():
            _log("服务在运行（端口 %d）。" % PORT)
            return 0
        _log("服务没在运行，拉起一次（不动任何已有进程）。")
        proc = _launch()
        if proc is None:
            _log_child_error("拉起失败，子进程输出如下：")
            return 1
        ok = _wait_ready(proc)
        _log("拉起%s。" % ("成功" if ok else "失败，请看 watchdog-child.log"))
        if not ok:
            _log_child_error("这次启动失败，子进程输出如下：")
        return 0 if ok else 1

    if "--tray" in argv:
        # 手动拉起托盘（不需要跟着看门狗跑时用）
        p = _launch_tray()
        if p is None:
            print("托盘已在运行，或拉起失败（看 .ai/watchdog.log / .ai/tray.log）")
            return 0 if _tray_running() else 1
        print("已拉起托盘：PID %d" % p.pid)
        return 0

    if "--status" in argv:
        pid = _read_pid()
        listening = _port_listening()
        print("端口 %d：%s" % (PORT, "LISTENING" if listening else "无监听"))
        print("PID 文件：%s（%s）" % (pid or "无",
                                    "活着" if _pid_alive(pid) else "不在"))
        print("托盘：%s" % ("在运行" if _tray_running() else "没在运行"))
        return 0 if listening else 1

    return run_forever()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
