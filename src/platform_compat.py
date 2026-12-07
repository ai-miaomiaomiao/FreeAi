"""平台能力抽象：一个基类 + 六个叶子类，按「本机/远端 × win/mac/linux」分派。

## 为什么要有这个文件

全仓原来散着 44 处 `os.name == "nt"` 和 9 处 `_rmt_win(cfg)` 分支，同一个问题
（"这台机器的命令怎么拼、路径怎么写、进程怎么杀"）在十几个文件里各写一遍。
写错一处的代价不是报错，而是**悄悄跑错一套语义**：`os.access(X_OK)` 在 Windows
上恒真、`cmd` 里 `;` 不是分隔符、`/Users/x` 不是绝对路径。

把差异收进「一个方法」之后，调用方只写 `p.quote(x)` / `p.exe("adb")`，不再看平台。
新增平台只加一个类、override 有差异的那几个方法 —— 父类里是 POSIX 本机的默认实现，
绝大多数方法在六个类里是一样的，**实际需要 override 的只有四五个**：

| 方法 | 谁 override | 差异 |
|---|---|---|
| `shell_argv(cmd, user_shell)` | LocalWin | `bash -lc` ↔ 直接交给 cmd |
| `quote(p)` / `join_cmds(lines)` | RemoteWin | `'x'` ↔ `"x"`；`;` ↔ `&` |
| `to_remote_path(p)` | RemoteWin | 认 `D:/x` 这种盘符绝对路径 |
| `recursive_list(cfg, path, depth)` | RemoteWin / RemotePosix | `find -printf` ↔ SFTP 逐层 |
| `run_script(cwd, cmd)` | RemoteWin | `cd … 2>/dev/null` ↔ `cd /d … 2>nul` |
| 属性 `no_window` / `cmd_sep` / 大小写 | LocalWin | `CREATE_NO_WINDOW`、` & `、lower |
| `exe(name)` / `exec_ok(p)` | LocalWin | `adb` → `adb.exe`；X_OK 无意义 |
| `kill_tree(proc)` | LocalWin | `terminate` ↔ `taskkill /T /F` |

## 两个不能做错的取舍

1. **路径归属判据（`_is_local_abs` / `_cwd_local`）不在这里**。它判的是"这条路径
   属于哪台机器"，属性是**会话事实**（两端都可能是 Windows），不是 OS 方言。
   放进类里会变成"Windows 类永远返回 True"，正是 2026-12 那个 bug 的形状。
2. **远端是 mac 还是 linux 只能探测**。盘符能看出 Windows，但 `/home/x` 与
   `/Users/x` 形态上分不开。`probe_remote()` 连一次跑 `uname -s`，结果按
   `(host, port, root)` 缓存 —— 只吃第一次 RTT，探测失败回落到 RemotePosix。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys

#: Windows 上「别给子进程开控制台窗口」。mac/linux 上没有这个概念，取 0。
#: 用 getattr 是因为这个常量只在 Windows 的 subprocess 里存在。
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_DRIVE_SLASH_RE = re.compile(r"^[A-Za-z]:/")

#: POSIX 远端（Linux/macOS）上跑得了的解释器，供 `Platform.remote_runner()`
#: 的默认实现用。Windows 远端那张表在 `RemoteWin.RUNNERS`。
_POSIX_REMOTE_RUNNERS = {".sh": "sh", ".bash": "bash", ".py": "python3"}


class RemotePathMissing(RuntimeError):
    """远端路径不存在。

    和「连不上」分开：前者要在提示里说清路径写错了，后者要建议先 list_dir
    确认连接。合成一个异常的话，调用方只能笼统写一句"失败"。
    """


def _ssh():
    """延迟 import —— platform_compat 被 agent_tools / plugins 依赖，
    顶层 import ssh_workspace 会把那条链路上的模块全拉起来，容易成环。"""
    import ssh_workspace
    return ssh_workspace


# ---------------------------------------------------------------------------
# 基类：POSIX 本机的默认实现
# ---------------------------------------------------------------------------

class Platform:
    """一个平台的行为集合。默认实现 = POSIX 本机（mac / linux 共用）。

    子类只 override 真正有差异的方法；其余继承这里的实现。
    """

    #: 供日志 / 报错文案用，别拿它做分支判断。
    name = "posix"
    is_win = False
    is_mac = False
    is_remote = False

    #: Popen 的 creationflags（"别开黑框"）。非 Windows 恒 0。
    no_window = 0
    #: 一条命令里串多条语句的分隔符。
    cmd_sep = "; "
    #: 路径比较是否忽略大小写（Windows 是）。
    case_insensitive = False

    # -- 可执行文件 ------------------------------------------------------
    def exe(self, name: str) -> str:
        """`"adb"` → 该平台上实际的可执行名。"""
        return name

    def exec_ok(self, path: str) -> bool:
        """这个文件能不能直接执行（`X_OK` 在 Windows 上无意义）。"""
        return os.access(os.path.expanduser(path), os.X_OK)

    # -- 路径 -------------------------------------------------------------
    def casefold(self, s: str) -> str:
        """比较路径大小写前先归一（Windows 不区分）。"""
        return s

    def native_path(self, p) -> str:
        """把 `/a/b` 这种通用写法转成本平台的路径分隔符。

        只在要给**本机原生工具**（svn、gradle 之类会自己解析路径的）喂路径时用；
        我们自己拼命令时一律用 `/`，Windows 的 cmd 也认。
        """
        return str(p)

    def quote(self, s) -> str:
        """把一个参数包成 shell 里放心的字面量（POSIX：单引号）。"""
        return "'" + str(s).replace("'", "'\\''") + "'"

    def join_cmds(self, lines) -> str:
        """多行命令拼成一行（POSIX：`;`，Windows：`&`）。"""
        return self.cmd_sep.join(str(x).strip() for x in lines if str(x).strip())

    def to_remote_path(self, p: str):
        """本地写法 → 远端绝对路径；**不是绝对路径**返回 None。

        基类（POSIX 远端）：只认以 `/` 开头的。`D:/x` 在 POSIX 上就是一个
        名字带冒号的相对目录，不能当绝对路径。
        """
        return p if str(p or "").startswith("/") else None

    def abs_remote_path(self, base: str, p: str):
        """`p` 在**远端那台机器**上是不是绝对路径；是就返回 `ssh://` 标识。

        返回 None = 「不归我管，调用方照原逻辑拼」。用 None 而不是抛错，
        与 `recursive_list()` 的约定一致（None = 快路不接管）。

        基类（POSIX 远端）：永远 None。远端是 Linux/macOS 时 `p` 的形态和
        本机一样（`/home/x`），调用方那句 `os.path.isabs(p)` 本来就对，
        不需要平台插手 —— 只有 Windows 远端的盘符是本机语义判不出来的。
        """
        return None

    def run_script(self, cwd: str, cmd: str, fallback: bool = True) -> str:
        """把「切到 cwd 再跑 cmd」拼成远端 shell 能跑的一条命令。

        `fallback=True`（默认）：cd 失败就退到 `/` 继续跑。给 `_rmt_run` 用 ——
        那里目录写错时把命令本身跑出来比只报一句"找不到目录"有用。
        `fallback=False`：cd 失败就整条不跑（`&&` 短路）。给 launcher 用 ——
        脚本必须跑在它自己的目录里，退到 `/` 执行等于拿错误的 cwd 去骗人。
        """
        if fallback:
            return "cd %s 2>/dev/null || cd /; %s" % (self.quote(cwd), cmd)
        return "cd %s && %s" % (self.quote(cwd), cmd)

    def remote_runner(self, ext: str) -> tuple:
        """远端跑某个扩展名要加什么命令行前缀 → `(prefix, 不支持时的说明)`。

        `prefix` 为 None 表示这台机器跑不了该类型；空列表 `[]` 表示**直接执行**
        （Windows 的 `.bat` / `.exe` 靠关联程序，不需要解释器垫在前面）。
        """
        interp = _POSIX_REMOTE_RUNNERS.get(str(ext or "").lower())
        if interp is None:
            return None, (
                "远端的 %s 文件跑不了：这台服务器是 Linux/macOS，只能跑 %s。"
                "要跑别的类型就换成 shell 脚本（.sh），"
                "或者用 run_command（cwd 填这个 ssh:// 路径）直接发命令。"
                % (ext or "(无扩展名)", "、".join(sorted(_POSIX_REMOTE_RUNNERS))))
        return [interp], ""

    def recursive_list(self, cfg, path: str, max_depth: int, skip,
                       max_entries: int = 400):
        """递归列目录 → `[(typ, rel_path)]`；返回 None 表示"本平台没有快路"。

        `typ`：`d` 目录 / `f` 文件 / `D` 被 skip 剪掉的噪音目录（照列不进去）。
        `max_entries` 由调用方传（它才知道自己的上限常量），这里只负责"别列
        超过它"。
        返回 None 时调用方走自己的实现（agent_actions 里是 find + SFTP 兜底）。
        """
        return None

    # -- 本机进程 ---------------------------------------------------------
    def shell_argv(self, cmd: str, user_shell: bool):
        """返回 `(argv, use_shell)`。

        POSIX：用户自己的终端走 `$SHELL -lc` —— `shell=True` 用的是 `/bin/sh`
        （多数发行版是 dash），`[[ ]]` / `source` / brace expansion 全不认。

        为什么不再写死 `bash -lc`：mac 的默认 shell 是 zsh，PATH 加在
        `~/.zprofile` / `~/.zshenv` 里（adb 这类工具就在那儿），而
        `bash -lc` 读的是 `~/.bash_profile` —— 一个字都读不到，结果就是
        `run_command` 里 `adb`、`gradle` 全 command not found。
        `$SHELL` 取不到或不可执行时退回 bash，再不行退回 `shell=True`。
        """
        if not user_shell:
            return cmd, True
        for cand in (os.environ.get("SHELL") or "", shutil.which("bash") or ""):
            if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
                return [cand, "-lc", cmd], False
        return cmd, True

    # -- 交互式终端（网页里那条常驻 shell） -------------------------------
    def interactive_argv(self):
        """起一条常驻终端用哪条命令。

        不用 `/bin/sh -i`：mac 的 /bin/sh 是 bash 3.2 的 POSIX 模式，既不读
        `~/.zshrc`（只在那儿加进 PATH 的工具全丢），提示符还是 `sh-3.2$`，
        并先打一句 `no job control in this shell` —— 用户看到的那一屏就是它。
        用 `$SHELL`：用户平时在哪个 shell 里敲命令，网页终端就是哪个。
        """
        sh = (os.environ.get("SHELL") or "").strip()
        if sh and os.path.isfile(sh) and os.access(sh, os.X_OK):
            return [sh, "-i"]
        return ["/bin/sh", "-i"]

    def shell_marker(self, mark: str) -> str:
        """一条命令跑完后的哨兵：`echo <mark><退出码>#<当前目录>`。

        `mark` 由调用方传（那条正则的主人在它手里），这里只决定退出码和
        目录怎么写。`$PWD` **不加引号**：加了 `(.*)$` 那侧就多一层引号，
        而目录里的空格本来就由 `(.*)$` 吃掉。
        """
        return "echo " + str(mark) + "$?#$PWD"

    def line_sep(self) -> str:
        """写进 shell 的 stdin 时用的行尾（LF）。

        POSIX 上必须是 LF：发 CRLF 时多出来的那个 CR 被 shell 当普通字符，
        `echo hi` 输出 `hi\\r`，网页终端里显示成 `hi^M`。
        """
        return "\n"

    def popup_flags(self) -> int:
        """起终端 shell 的 creationflags（"别开黑框"）。POSIX 没有这个概念。"""
        return 0

    def kill_tree(self, proc) -> None:
        """杀**整棵**进程树（默认只 terminate 直接子进程）。"""
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
        except Exception:                 # noqa: BLE001  已经退出 / 无权
            pass


# ---------------------------------------------------------------------------
# 本机
# ---------------------------------------------------------------------------

class LocalPosix(Platform):
    """本机是 POSIX（mac / linux）—— 基类的默认实现就是它。"""

    name = "posix"

    def kill_tree(self, proc) -> None:
        """POSIX：`shell=True` 会多套一层 `/bin/sh`，只 terminate 杀不掉真正
        在干活的孙进程（gradle → java）。所以先按进程组杀。"""
        if proc.poll() is not None:
            return
        if getattr(proc, "_term_own_group", False):
            try:
                os.killpg(os.getpgid(proc.pid), 15)
            except Exception:             # noqa: BLE001
                pass
        try:
            proc.terminate()
        except Exception:                 # noqa: BLE001
            pass


class LocalMac(LocalPosix):
    name = "mac"
    is_mac = True


class LocalLinux(LocalPosix):
    name = "linux"


class LocalWin(Platform):
    """本机是 Windows。差异集中在「路径大小写 / 可执行名 / 开黑框 / 杀进程树」。"""

    name = "windows"
    is_win = True
    no_window = _CREATE_NO_WINDOW
    cmd_sep = " & "
    case_insensitive = True

    def exe(self, name: str) -> str:
        n = str(name)
        return n if n.lower().endswith(".exe") else n + ".exe"

    def exec_ok(self, path: str) -> bool:
        # Windows 没有 X_OK 语义：`os.access(f, os.X_OK)` 对任何存在的文件都
        # 返回 True，用它筛"可执行脚本"等于没筛。存在即算。
        return os.path.exists(os.path.expanduser(path))

    def casefold(self, s: str) -> str:
        return str(s).lower()

    def native_path(self, p) -> str:
        return str(p).replace("/", "\\")

    def quote(self, s) -> str:
        """cmd 参数：双引号包起来，内部 `"` 去掉。

        不做转义 —— cmd 里 `^"` 只在特定位置有效，去掉反而稳定；路径和搜索词
        里带双引号本身就不是合法输入。
        """
        return '"' + str(s).replace('"', '') + '"'

    def to_remote_path(self, p: str):
        s = str(p or "")
        if _DRIVE_ABS_RE.match(s):        # `D:\work` / `D:/work`
            return s.replace("\\", "/")
        return s if s.startswith("/") else None

    def shell_argv(self, cmd: str, user_shell: bool):
        # Windows 上 `$SHELL -lc` 只有在装了 WSL/git-bash 时才有，且路径语义
        # 和 cmd 不通用。交给 cmd 自己解析，行为可预期。
        return cmd, True

    def interactive_argv(self):
        # 常驻终端：UTF-8 代码页 + 不回显命令（/Q，否则每条命令在界面上打两遍）。
        # `/K` 让 chcp 跑完继续留在 shell 里，不退出。
        return ["cmd.exe", "/Q", "/K", "chcp 65001>nul"]

    def shell_marker(self, mark: str) -> str:
        return "echo " + str(mark) + "%ERRORLEVEL%#%CD%"

    def line_sep(self) -> str:
        # cmd 只认 CRLF：喂 LF 时它会把下一行当成上一行的一部分接着读。
        return "\r\n"

    def popup_flags(self) -> int:
        # 两个 flag 缺一不可：NO_WINDOW 防桌面上凭空多出黑框（服务是 pythonw
        # 起的，没有控制台可继承）；NEW_PROCESS_GROUP 供 taskkill /T 停整棵树。
        return (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def kill_tree(self, proc) -> None:
        """`gradlew.bat` → cmd.exe → java.exe → 一堆 worker。`terminate()`
        只作用于直接子进程（那个 cmd 壳），java 会继续把构建跑完 ——
        用户看到的正是"点了停止，CPU 还在满转"。必须 `taskkill /T`。"""
        if proc.poll() is not None:
            return
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=6, check=False, creationflags=self.no_window)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            return
        except Exception:                 # noqa: BLE001  没有 taskkill 就退回 terminate
            pass
        try:
            proc.terminate()
        except Exception:                 # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# 远端
# ---------------------------------------------------------------------------

class RemotePosix(Platform):
    """远端是 Linux / macOS：命令拼装和本机 POSIX 几乎一样，差的只是
    「在别的机器上跑」这件事本身（由调用方的 ssh 通道负责）。"""

    name = "remote-posix"
    is_remote = True

    def recursive_list(self, cfg, path: str, max_depth: int, skip):
        """POSIX 远端优先走 `find -printf`（一次往返列完，比逐层 SFTP 快得多）。

        返回 None 让调用方执行那条 find：这里只声明"快路存在"，真正跑哪条
        命令由 agent_actions 负责（它才知道超时、停止标记、输出上限怎么给）。
        busybox 之类没有 `-printf` 的远端会失败，调用方再回头用
        `walk_tree` —— **降级必须在**，否则这类远端会从"慢但能用"变成"列不出"。
        """
        return None


class RemoteMac(RemotePosix):
    name = "remote-mac"
    is_mac = True


class RemoteLinux(RemotePosix):
    name = "remote-linux"


class RemoteWin(Platform):
    """远端是 Windows + OpenSSH（默认 shell 是 cmd.exe）。

    jv 那台实测的坑都在这个类里，每条注释都对应一次真实报错。
    """

    name = "remote-windows"
    is_win = True
    is_remote = True
    cmd_sep = " & "

    #: 扩展名 → 解释器前缀。空列表 = **直接执行**。
    #: `.bat`/`.cmd` 垫 `call`：cmd 内建，专门用来在一条命令行里执行另一个
    #: 批处理。不垫它时脚本名被引号包住（路径有空格就得包），cmd 会把
    #: `"x.bat"` 当成字符串而不是命令。
    #: `python3` 不在这里：Windows 装的是 `python`，照抄 POSIX 那张表会让
    #: `.py` 在 jv 上报 command not found。
    RUNNERS = {
        ".bat": ["call"],
        ".cmd": ["call"],
        ".exe": [],
        ".ps1": ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"],
        ".py": ["python"],
    }

    def exe(self, name: str) -> str:
        n = str(name)
        return n if n.lower().endswith(".exe") else n + ".exe"

    def exec_ok(self, path: str) -> bool:
        return os.path.exists(os.path.expanduser(path))

    def quote(self, s) -> str:
        return '"' + str(s).replace('"', '') + '"'

    def join_cmds(self, lines) -> str:
        """多行必须拼成一行：cmd 对含换行的脚本**只执行第一行**
        （`echo a` + 换行 + `echo b` 只出 a、rc=0 —— 静默丢后半段，
        比报错更难查）。"""
        return " & ".join(str(x).strip() for x in lines if str(x).strip())

    def to_remote_path(self, p: str):
        s = str(p or "")
        # `D:/workspace/jv` 是**绝对路径**，不是相对路径。按相对拼会得到
        # `/D:/workspace/jv/D:/workspace/jv`，cmd 报「系统找不到指定的路径」。
        if _DRIVE_SLASH_RE.match(s):
            return s
        # `/D:/workspace/jv` 是远端盘符的另一种写法。
        if re.match(r"^/[A-Za-z]:/", s):
            return s
        return s if s.startswith("/") else None

    def abs_remote_path(self, base: str, p: str):
        """远端 Windows 的盘符路径 → `ssh://user@host:port/D:/…`。

        `D:\\work\\x.bat` / `D:/work/x.bat` 在服务器上都是**绝对路径**，但本机
        （mac）的 `os.path.isabs` 不认盘符 —— 插件侧于是把它当相对路径拼到
        工作区根下，得到 `…/jv/D:/workspace/jv/.ai/auto/x.bat`（实测，两种写法
        都中），文件当然不存在。

        UNC（`\\\\host\\share`）**不接管**，返回 None：那是 SMB 共享，SFTP 通道
        能不能碰到取决于服务器怎么映射，这里不假装支持，让调用方报原错。
        """
        s = str(p or "").strip()
        if not _DRIVE_ABS_RE.match(s):
            return None
        info = _ssh().parse(base)
        if not info:
            return None
        return "ssh://%s@%s:%d/%s" % (
            info["user"], info["host"], info["port"],
            s.replace("\\", "/").lstrip("/"))

    def remote_runner(self, ext: str) -> tuple:
        """Windows 远端：`.bat`/`.cmd`/`.exe` 直接执行，`.ps1` 要 powershell。

        POSIX 那张表（sh/bash/python3）在这台机器上全是错的 —— cmd 里没有
        `sh`，`python3` 也不在 PATH 里。
        """
        key = str(ext or "").lower()
        if key in self.RUNNERS:
            return list(self.RUNNERS[key]), ""
        return None, (
            "远端的 %s 文件跑不了：这台服务器是 Windows，能跑 %s。"
            "要跑别的类型就用 run_command（cwd 填这个 ssh:// 路径）直接发命令。"
            % (ext or "(无扩展名)", "、".join(sorted(self.RUNNERS))))

    def run_script(self, cwd: str, cmd: str, fallback: bool = True) -> str:
        """cwd + 命令 → cmd.exe 能跑的一行。

        `fallback` 在这条路上恒按「严格」处理：下面那句 `|| (echo … & exit /b 9)`
        本来就是 cd 失败即退出，不会退到盘符根继续跑。

        `cd X 2>/dev/null || cd /; cmd` 里的 `2>/dev/null` 被 cmd 当成普通参数、
        `;` 也不是语句分隔符 —— 实测 rc=1、stderr「系统找不到指定的路径。」，
        用户敲的命令一行都没执行。

        `|| (echo … & exit /b 9)` 的括号不能省：cmd 的 `||` 和 `&` 同优先级、
        从左往右，不加括号会被解析成 `(cd || echo) & exit ...`，后面照样往下跑。
        """
        wdir = self._cmd_path(cwd)
        body = self.join_cmds(str(cmd or "").splitlines())
        return ("cd /d %s 2>nul || (echo [远程目录不存在] & exit /b 9) & %s"
                % (self.quote(wdir), body))

    @staticmethod
    def _cmd_path(p) -> str:
        """盘符路径 → cmd 写法：`/d:/work` → `D:\\work`。

        cmd 只认反斜杠；`D:` 单独一个表示"该盘的当前目录"，根要写成 `D:\\`。
        不是盘符路径就原样返回，由调用方引号。
        """
        s = str(p or "").replace("\\", "/")
        m = re.match(r"^/?([A-Za-z]):(?:/(.*))?$", s)
        if not m:
            return str(p or "")
        rest = (m.group(2) or "").replace("/", "\\")
        return "%s:\\%s" % (m.group(1), rest)

    def recursive_list(self, cfg, path: str, max_depth: int, skip,
                       max_entries: int = 400):
        """Windows 那台的 `find` 不是 GNU find，`-printf` 一跑就失败，再被
        降级成「只列了一层」。改走 SFTP 逐层（`walk_tree`）：方言无关，
        深度 / 截断 / 跳过标记都和本地一致。"""
        ssh = _ssh()
        try:
            exists = bool(ssh.kind(cfg, path))
        except Exception:                 # noqa: BLE001  探测失败就照常往下走
            exists = True
        if not exists:
            raise RemotePathMissing(path)
        return ssh.walk_tree(cfg, path, max_depth=max_depth, skip=skip,
                             max_entries=max_entries + 1)


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------

_LOCAL = None
#: 远端探测结果缓存：`(host, port, root)` → 平台对象。
#: 只吃第一次往返；同一个远端反复调 `plat(cfg)` 不会反复连。
_REMOTE_CACHE: dict = {}


def local() -> Platform:
    """本机平台对象（进程内恒定，缓存一份就够）。"""
    global _LOCAL
    if _LOCAL is None:
        if os.name == "nt":
            _LOCAL = LocalWin()
        elif sys.platform == "darwin":
            _LOCAL = LocalMac()
        else:
            _LOCAL = LocalLinux()
    return _LOCAL


def _cache_key(cfg) -> tuple:
    cfg = cfg or {}
    return (str(cfg.get("host") or ""), int(cfg.get("port") or 0),
            str(cfg.get("root") or ""))


def probe_remote(cfg) -> Platform:
    """判断远端是什么系统。盘符能定 Windows，其余跑一次 `uname -s`。

    `uname` 失败（远端是 Windows 的 cmd、或连接抖动）→ 回落到 RemotePosix：
    POSIX 的拼法在两边都至少能跑出一条报错，而 Windows 那套跑到 Linux 上
    是语法错误，退错方向更糟。
    """
    key = _cache_key(cfg)
    hit = _REMOTE_CACHE.get(key)
    if hit is not None:
        return hit
    ssh = _ssh()
    plat = None
    try:
        if ssh.is_win_path(str((cfg or {}).get("root") or "")):
            plat = RemoteWin()
    except Exception:                     # noqa: BLE001
        plat = None
    if plat is None:
        name = ""
        try:
            _rc, out, _err = ssh.run(cfg, "uname -s", timeout=15)
            name = (out or "").strip().lower()
        except Exception:                 # noqa: BLE001  探测失败就按 POSIX 算
            name = ""
        if name.startswith("darwin"):
            plat = RemoteMac()
        elif name.startswith("linux"):
            plat = RemoteLinux()
        elif name.startswith("microsoft") or name.startswith("mingw"):
            plat = RemoteWin()
        else:
            plat = RemotePosix()
    _REMOTE_CACHE[key] = plat
    return plat


def plat(ctx=None) -> Platform:
    """按上下文取平台对象。

    `ctx["remote"]` 有值 = 这个工具正在远程工作区里干活 → 远端平台；
    否则本机平台。**注意**：远程会话里操作本机路径时，`_cwd_local` /
    `_is_local_abs` 判成"本机"之后，调用方要显式改用 `local()`。
    """
    cfg = None
    if isinstance(ctx, dict):
        cfg = ctx.get("remote")
    if cfg:
        return probe_remote(cfg)
    return local()


def reset_cache() -> None:
    """测试 / 登记信息变了之后清缓存。"""
    _REMOTE_CACHE.clear()


# ---------------------------------------------------------------------------
# 模块级代理：给「只问一句话」的调用点用（plugins 里那批 flags / 可执行名）
# ---------------------------------------------------------------------------
#
# 这些函数都只问**本机**（子进程是我们自己 Popen 的，跟远端无关）。
# 有 `os.name == "nt"` 的地方可以直接换成 `is_win()`，有
# `X if os.name == "nt" else Y` 的换成对应取值方法 —— 语义一样，但判断只在一处。

def is_win() -> bool:
    return local().is_win


def no_window() -> int:
    """Popen 的 `creationflags`：Windows 上别弹黑框，其他平台 0。

    直接替掉 `subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0` ——
    那个常量在非 Windows 上根本不存在，所以才要套 if。
    """
    return local().no_window


def exe(name: str) -> str:
    return local().exe(name)


def exec_ok(path) -> bool:
    return local().exec_ok(path)


def cmd_sep() -> str:
    return local().cmd_sep


def casefold(s) -> str:
    return local().casefold(s)


def native_path(p) -> str:
    return local().native_path(p)


def kill_tree(proc) -> None:
    return local().kill_tree(proc)