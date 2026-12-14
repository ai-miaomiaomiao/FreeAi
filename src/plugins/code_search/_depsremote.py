"""远程工作区（`ssh://`）的依赖表扫描：只实现 `_deps.scan_graph` 要的那个 `fs`。

建表逻辑（include / projectDir 映射、模块识别、依赖边、wc 与 src 归属）在
`_deps.py` 里，**一行都不重写** —— 那里把「问文件系统」的几步收进了一个 `fs`
对象，本文件只把那几步换成 SSH 版。

为什么不「把整棵树镜像到本地再跑原版」（实测过，已否掉）：
`cmd /c dir /s /b /ad`（全树目录）在 jv 上 **240 秒没走完**，AOSP 量级的树
逐目录列举这条路根本不可行。所以这里只走两条窄路径：

· **文件清单**：一条 `dir /s /b /a-d "*.gradle*"`（jv 实测 13.97 秒），
  一次拿全，之后全是内存计算；
· **目录快照**：`list_dir` 按需取，只取 `scan_graph` 真正问到的层
  （wc 祖先链、src 变体探测），并且每层只问一次。
"""

import posixpath
import re

import ssh_workspace as sw

#: 与 `_deps.MAX_GRADLE_FILES` 对齐：超大的树上别把内存和 SSH 都拖死
MAX_FILES = 3000

_GRADLE_RE = re.compile(r"\.gradle(\.kts)?$", re.I)


def _run_text(cfg, cmd, timeout=120):
    """跑一条远程命令，只取 stdout 文本；失败返回空串（建表失败不该影响跳转）。"""
    try:
        r = sw.run(cfg, cmd, timeout=timeout)
    except Exception:                       # noqa: BLE001
        return ""
    if isinstance(r, tuple):
        for x in r[1:]:
            if isinstance(x, str) and x:
                return x
        return ""
    return r if isinstance(r, str) else ""


def _remote_root(ws):
    """`ssh://u@h:22/D:/jv` → 远端认的 `/D:/jv`。

    这个转换不能省：后面所有路径判断（`is_win_path` / `win_cmd_path` /
    posixpath 拼装）都要求拿到**远端那一侧的路径**，而不是 ssh:// 串。
    """
    p = sw.parse(ws) or {}
    return str(p.get("root") or ws)


def _list_cmd(root):
    """列 gradle 文件的远程命令（Windows 走 cmd，POSIX 走 find）。"""
    if sw.is_win_path(root):
        # 路径必须走 win_cmd_path：`/D:/a/b` 直接 replace("/","\\") 会得到
        # `\D:\a\b`，前导反斜杠让 cmd 认不出来（实测直接 0 条）。它把盘符
        # 拆成 `D:\a\b`，cmd 才认。
        return 'cmd /c dir /s /b /a-d "%s"' % sw.win_cmd_path(
            posixpath.join(root, "*.gradle*"))
    return ("find '%s' -type f \\( -name '*.gradle' -o -name '*.gradle.kts' \\)"
            % str(root).replace("'", "'\\''"))


def gradle_files(cfg, ws, timeout=180):
    """远端所有 `*.gradle` / `*.gradle.kts` 的绝对路径（`/` 分隔）。

    两个坑都踩过：

    · `dir /s /b "*.gradle"` 会把**名叫 `.gradle` 的目录**也列出来（jv 的
      `D:\\workspace\\jv\\.gradle`、`100_Common\\bhd-annotation-proxy\\.gradle`），
      所以必须加 `/a-d` 只列文件；
    · `.gradle.kts` 用 `*.gradle*` 一次拿全，再本地用 `_GRADLE_RE` 滤掉
      `.gradle.bak` 这类 —— 一条命令比两条命令少一次 SSH 握手。
    """
    cmd = _list_cmd(_remote_root(ws))
    text = _run_text(cfg, cmd, timeout=timeout)
    out = []
    for line in text.splitlines():
        p = line.strip().replace("\\", "/")
        if not p or not _GRADLE_RE.search(p):
            continue
        out.append(p)
        if len(out) >= MAX_FILES:
            break
    return sorted(set(out))


class RemoteFs:
    """`_deps.scan_graph` 眼里的文件系统，实现落在 SSH 上。

    路径一律 `/` 分隔（`ssh_workspace.parse` 已把盘符根写成 `/D:/`），所以
    `posixpath` 对 Windows 和 POSIX 两台服务器都成立。
    """

    remote = True

    def __init__(self, cfg, root):
        self.cfg = cfg
        self.ws = str(root)
        self.root = self.abspath(_remote_root(root))
        self._dirs = {}          # 目录 → [(name, is_dir)]，每层只问一次
        self._text = {}          # 文件 → 文本
        self._preloaded = False
        self.list_calls = 0      # 诊断用：这次建表问了多少层目录
        self._sess = None        # 建表期间独占的一条 SFTP channel（见 _listing）

    # ---- 路径：纯字符串，不碰本地 os.path ----

    def join(self, *a):
        parts = [str(x) for x in a if str(x) != ""]
        return posixpath.join(*parts) if parts else "/"

    def dirname(self, p):
        return posixpath.dirname(str(p))

    def basename(self, p):
        return posixpath.basename(str(p).rstrip("/"))

    def abspath(self, p):
        s = str(p or "").replace("\\", "/").rstrip("/")
        return s or "/"

    def relpath(self, p, start):
        p, s = self.abspath(p), self.abspath(start)
        if p == s:
            return "."
        s = s.rstrip("/")
        return p[len(s) + 1:] if p.startswith(s + "/") else ""

    # ---- 目录 ----

    def _session(self):
        if self._sess is None:
            self._sess = sw.ListSession(self.cfg).open()
        return self._sess

    def close(self) -> None:
        """关掉建表期间那条 channel。建表结束 / 异常退出都要调。

        池里只有 SSH 连接（它归池所有，不由这里关）；channel 留着会一直占着
        远端一个 sftp-server 进程。
        """
        if self._sess is not None:
            self._sess.close()
            self._sess = None

    def _listing(self, d):
        d = self.abspath(d)
        hit = self._dirs.get(d)
        if hit is not None:
            return hit
        out = []
        self.list_calls += 1
        try:
            # 整轮建表共用一条 SFTP channel：每层现开一条约 101ms，其中 83ms
            # 是 channel 建立（Windows OpenSSH 每条 channel 起一个 sftp-server
            # 进程），列目录本身 18ms。1075 层就是 108 秒 vs 19 秒。
            # 同一条 channel 上仍走 `LIST_TTL` 短缓存：同一个祖先链会被多个
            # 模块反复问，命中一次就省一次往返。
            for it in self._session().listdir(d):
                name = str(it.get("name") or "")
                if name:
                    out.append((name, bool(it.get("isDir"))))
        except Exception:                   # noqa: BLE001
            out = []
        self._dirs[d] = out
        return out

    def listdir(self, d):
        return self._listing(d)

    def isdir(self, p):
        p = self.abspath(p)
        if p == self.root:
            return True
        parent, name = posixpath.dirname(p), posixpath.basename(p)
        if not parent or not name:
            return False
        return any(n == name and d for n, d in self._listing(parent))

    def exists(self, p):
        p = self.abspath(p)
        if p == self.root:
            return True
        parent, name = posixpath.dirname(p), posixpath.basename(p)
        if not parent or not name:
            return False
        return any(n == name for n, _ in self._listing(parent))

    # ---- 文件内容 ----

    def preload(self, files):
        """一次 SFTP 连接读完所有 gradle 脚本。

        `scan_graph` 会对同一批文件问三轮文本（src 解析、include 映射、依赖边），
        逐个读就是 N × 0.3 秒的握手；合成一条连接只要几十毫秒。
        """
        todo = [f for f in files if f not in self._text]
        if not todo:
            return
        self._preloaded = True
        try:
            raw = sw.read_many(self.cfg, todo)
        except Exception:                   # noqa: BLE001
            raw = {}
        for f in todo:
            b = raw.get(f) or b""
            try:
                self._text[f] = b.decode("utf-8")
            except UnicodeDecodeError:
                self._text[f] = b.decode("gbk", "replace")

    def read_text(self, f):
        if f not in self._text:
            self.preload([f])
        return self._text.get(f, "")