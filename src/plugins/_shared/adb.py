"""lkadb.py —— 跟 adb 打交道的那层。

搬自 `lk.device-file-1.2.4/adb.js` 与同插件 `parser.js` 的路径/引号部分。
原版是纯 Node 模块（不 require vscode），所以能整体搬过来。

**这里最要紧的是 `shell_quote`。** 之前移植时漏了它，所有 `adb shell` 命令都是
直接把路径当独立 argv 传的 —— 而 adb 会把 `shell` 后面的参数**拼成一条字符串**
交给设备上的 shell，于是带空格的路径必炸：

    adb shell ls -la /sdcard/My Documents     # 设备上变成 ls -la /sdcard/My 和 Documents
    adb shell ls -la '/sdcard/My Documents'   # 正确

本地那边的 argv 由 subprocess 直接传，不经 cmd.exe/bash，所以本地路径不用管引号；
**要管的只有远端**。
"""

import platform_compat as _plat
import os
import re
import subprocess
import threading
import time

from . import proc as _proc   # 可中断子进程：点了停止能立刻掐断

MAX_BUFFER = 32 * 1024 * 1024
DEFAULT_TIMEOUT = 15.0
PUSH_TIMEOUT = 30 * 60.0          # 推大包（几百 MB）别被默认超时打断

DEFAULT_ADB = _plat.exe("adb")


# ---------------------------------------------------------------------------
# 找 adb
# ---------------------------------------------------------------------------

def sdk_dir_from_local_properties(root: str) -> str:
    """从工作区 local.properties 里读 sdk.dir（Android Studio 生成的）。"""
    if not root:
        return ""
    try:
        with open(os.path.join(root, "local.properties"), "r",
                  encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return ""

    m = re.search(r"^[ \t]*sdk\.dir[ \t]*=[ \t]*(.+)$", text, re.M)
    if not m:
        return ""
    # properties 文件里 `\:` `\\` `\ ` 是转义，按原版一样还原
    return (m.group(1).strip()
            .replace("\\:", ":").replace("\\\\", "\\").replace("\\ ", " "))


def resolve_adb(root: str = "", explicit: str = "") -> dict:
    """找 adb：本插件设置 → ANDROID_HOME / ANDROID_SDK_ROOT → local.properties → PATH。

    返回 {"command": 可执行文件, "source": 从哪找到的}。
    原版是 resolveAdb()，这里是同一套降级顺序。
    """
    custom = str(explicit or "").strip()
    if custom:
        return {"command": custom, "source": "设置里的 adbPath"}

    candidates = []
    env_home = (os.environ.get("ANDROID_HOME")
                or os.environ.get("ANDROID_SDK_ROOT") or "")
    if env_home:
        candidates.append((env_home, "环境变量 ANDROID_HOME"))
    # `ADB` 环境变量直接指到可执行文件（scrcpy 也认这个名字，见 _scrcpy.build_env）。
    # 这是唯一不用改界面设置、也不用把 adb 塞进 PATH 的旋钮 —— macOS 上 /usr/local/bin
    # 属 root、brew 又只装 subversion 不装 android-platform-tools 时，就靠它。
    env_adb = str(os.environ.get("ADB") or "").strip()
    if env_adb and os.path.exists(env_adb):
        return {"command": env_adb, "source": "环境变量 ADB"}
    # 工作区自带的 portable platform-tools：<工作区>/.ai/tools/platform-tools/adb。
    # 排在 local.properties 之前 —— 那份是 Android Studio 生成的，可能指着一个只在
    # 某台机器上存在的 sdk.dir；工作区里现成的这份才是当下真能跑的。
    # 沿祖先链找：工作区可能就是 `<仓库>/ats` 这种子目录，platform-tools 却在仓库根的
    # `.ai/tools` 里。不往上走一层，同一台机器换个工作区就又"没有设备"了。
    # 只在工作区之上四层内找 —— 再往上就是 `~/`、`/`，那是别人的地盘。
    root_s = str(root or "").strip()
    probe_roots, cur = [], root_s
    while cur and len(probe_roots) < 5:
        probe_roots.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur or parent in ("/", os.path.expanduser("~")):
            break
        cur = parent
    for i, base_root in enumerate(probe_roots):
        candidates.append((os.path.join(base_root, ".ai", "tools"),
                           "工作区 .ai/tools" if i == 0 else "上级目录 .ai/tools"))
    local = sdk_dir_from_local_properties(root)
    if local:
        candidates.append((local, "local.properties 的 sdk.dir"))

    for base, source in candidates:
        for cand in (os.path.join(base, "platform-tools", DEFAULT_ADB),
                     os.path.join(base, DEFAULT_ADB)):
            if os.path.exists(cand):
                return {"command": cand, "source": "%s（%s）" % (source, base)}

    return {"command": DEFAULT_ADB, "source": "PATH"}


def adb_env() -> dict:
    """给子进程用的一份环境副本。

    原版这里是把外部工具（scrcpy）用 `ADB` 环境变量指到我们这份 adb。
    真正的拼装现在在 `adb_tools/_scrcpy.build_env` —— 挪过去是因为那边能被单测直接覆盖
    （原版 scrcpy.js 单开一层就是为了这个）。这里只留个拿干净副本的入口。
    """
    return dict(os.environ)


# ---------------------------------------------------------------------------
# 路径工具（POSIX，设备端视角）
# ---------------------------------------------------------------------------

def is_absolute_posix(p) -> bool:
    return str(p or "").startswith("/")


def join_posix(directory, name) -> str:
    """拼 POSIX 路径，边界只留一个斜杠。"""
    d = str(directory if directory is not None else "")
    n = str(name if name is not None else "")
    if not d:
        return n
    if d == "/":
        return "/" + n
    return d.rstrip("/") + "/" + n


def normalize_posix(p) -> str:
    """纯词法规范化：塌掉 `//`、消掉 `.` 与 `..`、去末尾斜杠。不碰符号链接。

    `/a/b/../c/` → `/a/c`
    """
    s = str(p if p is not None else "")
    if not s:
        return ""
    absolute = s.startswith("/")
    stack = []
    for part in s.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            if stack and stack[-1] != "..":
                stack.pop()
            elif not absolute:
                stack.append("..")
            # 绝对路径的 `..` 越过根就丢掉（/.. → /）
            continue
        stack.append(part)
    body = "/".join(stack)
    return ("/" + body) if absolute else body


def parent_of(p) -> str:
    """`/a/b` → `/a`；`/` → `/`；`a` → ''。"""
    s = str(p if p is not None else "")
    if not s or s == "/":
        return "/" if s == "/" else ""
    t = s.rstrip("/")
    i = t.rfind("/")
    if i < 0:
        return ""
    if i == 0:
        return "/"
    return t[:i]


def base_name(p) -> str:
    """末段名字：`/a/b/` → `b`。"""
    s = str(p if p is not None else "").rstrip("/")
    if not s:
        return ""
    i = s.rfind("/")
    return s if i < 0 else s[i + 1:]


def to_slashes(p) -> str:
    """反斜杠换正斜杠（只在拼显示文字时用）。"""
    return str(p if p is not None else "").replace("\\", "/")


def host_base_name(p) -> str:
    """**本地**路径的末段名。

    和 base_name() 的区别：base_name 只认 `/`，拿它切 `c:\\Users\\x\\y.log` 会切不出来、
    原样返回整条路径 —— 于是「把本地文件推到设备目录」算出的文件名就成了那串完整本地路径。
    Linux 上 `\\` 和 `:` 都是合法的文件名字符，真能在设备上建出这么一个文件（原版踩过）。
    """
    s = to_slashes(p).rstrip("/")
    i = s.rfind("/")
    base = s if i < 0 else s[i + 1:]
    # 整个盘符（`C:`）不算文件名：宁可报错，也别在设备上建一个叫 `C:` 的东西
    return "" if re.match(r"^[A-Za-z]:$", base) else base


def shell_quote(s) -> str:
    """给**设备端 shell** 用的单引号引用。

    里面出现的 `'` 按 POSIX 经典办法拆开：`it's` → `'it'\\''s'`。
    注意这是远端 shell 的引号，跟 Windows 的 cmd 无关（argv 由 subprocess 直接传）。
    """
    return "'" + str(s if s is not None else "").replace("'", "'\\''") + "'"


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------

class AdbError(Exception):
    pass


def exec_capture(command, args, timeout=DEFAULT_TIMEOUT, max_buffer=MAX_BUFFER,
                 should_cancel=None):
    """跑一条 adb 命令，把输出收全。

    返回 {"code", "stdout", "stderr", "killed", "error"}；**不抛异常**，失败也返回。

    ``should_cancel``：可调用，返回 True 立刻掐掉子进程（用户点了停止）。
    走 `proc.run_stoppable` 而不是裸 `subprocess.run` —— 后者是一整个阻塞调用，
    中间没有任何检查点，30s 的命令点了停止也得等满，界面就一直挂着「运行中」。
    """
    timeout = max(1.0, float(timeout or DEFAULT_TIMEOUT))
    try:
        r = _proc.run_stoppable(
            [command, *[str(a) for a in args]],
            timeout=timeout, should_cancel=should_cancel,
            creationflags=(_plat.no_window()),
        )
    except FileNotFoundError:
        return {"code": 1, "stdout": "", "stderr": "",
                "killed": False, "error": "找不到 adb 可执行文件：%s" % command}
    except OSError as e:
        return {"code": 1, "stdout": "", "stderr": str(e),
                "killed": False, "error": str(e)}

    if r.stopped:
        return {"code": 130, "stdout": _decode(r.stdout), "stderr": _decode(r.stderr),
                "killed": True, "error": "已停止"}
    if r.timed_out:
        return {"code": 124, "stdout": _decode(r.stdout), "stderr": _decode(r.stderr),
                "killed": True,
                "error": "超时（%ds）" % int(round(timeout))}

    return {"code": r.returncode,
            "stdout": _decode((r.stdout or b"")[:max_buffer]),
            "stderr": _decode((r.stderr or b"")[:max_buffer]),
            "killed": False, "error": None}


def _as_text(v):
    if v is None:
        return ""
    if isinstance(v, bytes):
        return _decode(v)
    return str(v)


def _decode(raw: bytes) -> str:
    """设备输出编码很杂：先 utf-8，再 gbk，最后容错替换。

    （原版只做 utf8；中文车型的设备日志经常是 gbk，多这层兜底反而更稳。）
    """
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def run_streaming(command, args, on_line=None, timeout=PUSH_TIMEOUT,
                  should_cancel=None):
    """边跑边读（push / pull 用）：把 stdout+stderr 按行喂给 on_line。

    on_line(text, stream)，stream 是 "stdout" / "stderr"。
    返回 {"code", "stdout", "stderr", "killed", "cancelled", "command"}。

    ``should_cancel``：原来 ``proc.wait(timeout=整段)`` 是一整个阻塞调用，
    中间没有检查点 —— push 一个大包时点停止，得等它推完才轮得到上层看停止位。
    改成 0.5 秒一轮的轮询，命中就杀掉进程树并回 ``cancelled``。
    """
    cmdline = command + " " + " ".join(
        ('"%s"' % a) if " " in str(a) else str(a) for a in args)

    try:
        proc = subprocess.Popen(
            [command, *[str(a) for a in args]],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, bufsize=0,
            creationflags=(_plat.no_window()),
        )
    except (OSError, FileNotFoundError) as e:
        return {"code": 1, "stdout": "", "stderr": str(e),
                "killed": False, "command": cmdline, "error": str(e)}

    chunks = {"stdout": [], "stderr": []}
    pending = {"stdout": "", "stderr": ""}
    lock = threading.Lock()

    def reader(stream_name, pipe):
        pending_local = ""
        while True:
            line = pipe.readline()
            if not line:
                break
            text = _decode(line)
            with lock:
                chunks[stream_name].append(text)
            if not on_line:
                continue
            buf = pending_local + text
            parts = buf.split("\n")
            pending_local = parts.pop()
            for part in parts:
                clean = part.rstrip("\r")
                try:
                    on_line(clean, stream_name)
                except Exception:
                    pass
        # 收尾时可能还有半行没换行，别丢
        if on_line and pending_local:
            try:
                on_line(pending_local.rstrip("\r"), stream_name)
            except Exception:
                pass

    threads = []
    for name, pipe in (("stdout", proc.stdout), ("stderr", proc.stderr)):
        if pipe is None:
            continue
        t = threading.Thread(target=reader, args=(name, pipe), daemon=True)
        t.start()
        threads.append(t)

    killed = False
    cancelled = False
    deadline = time.time() + max(1.0, float(timeout or PUSH_TIMEOUT))
    while True:
        try:
            proc.wait(timeout=0.5)
            break
        except subprocess.TimeoutExpired:
            pass
        if should_cancel is not None:
            try:
                if should_cancel():
                    cancelled = True
                    _kill_tree(proc)
                    break
            except Exception:
                pass
        if time.time() >= deadline:
            killed = True
            _kill_tree(proc)
            break
    if cancelled or killed:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    for t in threads:
        t.join(timeout=2)

    with lock:
        out = "".join(chunks["stdout"])
        err = "".join(chunks["stderr"])

    return {"code": proc.returncode if proc.returncode is not None else 1,
            "stdout": out, "stderr": err, "killed": killed,
            "cancelled": cancelled,
            "command": cmdline, "error": None}


def _kill_tree(proc):
    """Windows 下 taskkill /T 杀整棵树，否则只杀外壳、里面的 adb 还在跑。"""
    if _plat.is_win():
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=8, check=False,
                           # 后端在 pythonw 下没有控制台，不传这个 Flag 就闪一个黑框
                           creationflags=getattr(subprocess,
                                                 "CREATE_NO_WINDOW", 0))
            return
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def serial_args(serial) -> list:
    """`-s <serial>`；serial 为空时返回 []（交给 adb 的默认设备）。"""
    return ["-s", str(serial)] if serial else []


# ---------------------------------------------------------------------------
# 常用命令
# ---------------------------------------------------------------------------

def make_runner(root="", explicit_adb="", should_cancel=None):
    """返回一个绑好 adb 路径的 runner，省得每次调用都重新解析。

    用法：
        run = make_runner(workspace)
        r = run.capture(["devices", "-l"], timeout=12)
        r = run.shell(serial, "ls -la " + shell_quote("/sdcard"))
    """
    resolved = resolve_adb(root, explicit_adb)
    command = resolved["command"]

    class Runner:
        adb = command
        source = resolved["source"]
        # 停止位：建 runner 时传进来（ctx["should_cancel"]），下面每条命令都会
        # 带上。不带的话点了停止只是「记了个标记」，adb 照样跑满自己那 15~30
        # 秒 —— 界面就一直挂着「运行中」。
        stop = None

        def capture(self, args, **kw):
            kw.setdefault("should_cancel", self.stop)
            return exec_capture(self.adb, args, **kw)

        def streaming(self, args, on_line=None, **kw):
            kw.setdefault("should_cancel", self.stop)
            return run_streaming(self.adb, args, on_line, **kw)

        def devices(self, **kw):
            return self.capture(["devices", "-l"], timeout=12, **kw)

        def shell(self, serial, cmd, **kw):
            """cmd 是**一整条**远端命令；里面的路径自己用 shell_quote 加引号。"""
            return self.capture([*serial_args(serial), "shell", str(cmd)], **kw)

        def root(self, serial, **kw):
            return self.capture([*serial_args(serial), "root"], timeout=30, **kw)

        def remount(self, serial, **kw):
            return self.capture([*serial_args(serial), "remount"], timeout=60, **kw)

        def wait_for_device(self, serial, **kw):
            return self.capture([*serial_args(serial), "wait-for-device"],
                                timeout=30, **kw)

    return Runner()


def probe(root: str = "") -> dict:
    """诊断信息：adb 在哪、什么版本（给 /api 或命令行调试用）。

    `root` 要传工作区 —— 早先这里写死空串，于是 probe 永远看不见工作区自带的那份
    platform-tools，诊断结果和真实调用对不上（查出来 source=PATH，实际调用却能找到）。
    """
    info = resolve_adb(root)
    r = exec_capture(info["command"], ["version"], timeout=8)
    return {"command": info["command"], "source": info["source"],
            "ok": r["code"] == 0,
            "version": r["stdout"].splitlines()[0] if r["stdout"] else "",
            "error": r.get("error")}
