# ai
"""统一路径归一（fixFilePath）：所有碰文件的工具，路径都从这儿过一遍。

以前三套判据各管一段，对不上时模型看到的就是「路径不存在」，然后自己换写法重试
—— 一次调用白烧两轮：

· `agent_actions._is_local_abs` / `_rmt_path` —— 只看**写法**判方向，不看文件在不在；
· `agent_tools.core.resolve` —— 只管本机 abspath + fs_roots 范围；
· `plugins/_shared/wspath.abs_path` —— 插件侧又抄了一遍。

现在收成一份，两个参数说清方向：

    fix_path(remote, path, ctx, base="") -> str

`remote=True`：归一成**当前远程工作区**上的写法 —— `ssh://` 降成裸的远端路径、
相对路径拼 root、本机写法里夹着 root 段的剥掉那一段、明确的远端绝对路径原样。
`remote=False`：归一成**本机**上的写法 —— `ssh://` 与裸远端路径迁到镜像目录
`<应用根>/history/<工作区名>`，`~` 展开、相对路径拼 base。

判完再看文件在不在：首选那侧不到就换另一侧再判一次（「文件在，只是模型把方向
写错了」是最常见的一种失败），两侧都没有时 `must_exist=True` 抛 `PathNotFound`，
消息里列出试过的每个候选 —— 模型一轮就能看明白，不用再猜。

**开销**：只有写法本身有歧义的（盘符 + Windows 远端、`/…` + POSIX 远端、
本机模式下看着像远端路径的）才 stat，而且先 stat 本机（微秒级）；远程 stat 只在
「本机也有同名文件」时才发一次。纯相对路径 / `ssh://` / 明确的远端绝对路径
零额外往返。
"""

from __future__ import annotations

import os
import re

try:
    import ssh_workspace as _ssh
except Exception:                    # noqa: BLE001  单独跑测试脚本时可能不在 sys.path
    _ssh = None
try:
    import platform_compat as _pc
except Exception:                    # noqa: BLE001  同上
    _pc = None

REMOTE = "remote"
LOCAL = "local"

_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
# `/D:/workspace/jv`：带前导斜杠的盘符路径，SSH 标识里的 root 就是这种形态。
_DRIVE_SLASH_RE = re.compile(r"^/[A-Za-z]:")

#: 远端是 POSIX 时这些顶层目录**两边都有**，同名路径一律让给远端。
#:
#: 不加这道阀门的话，Linux 远端会话里 `read_file("/etc/hosts")` 会静默读成
#: 本机那份 —— 读错机器比读不到难发现得多，而 `/etc`、`/usr`、`/var` 恰恰是
#: 最常让 AI 去服务器上看的几个目录。本机自己的东西在 `/Users/…`、`~/…` 下。
_POSIX_SHARED = ("/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/opt",
                 "/proc", "/sbin", "/srv", "/sys", "/tmp", "/usr", "/var")


class PathNotFound(Exception):
    """两个方向都判不到这个路径。`tried` 是试过的 `(方向, 候选)` 列表。"""

    def __init__(self, path, tried=()):
        self.path = str(path or "")
        self.tried = list(tried or [])
        detail = "、".join(f"{side}:{cand}" for side, cand in self.tried)
        super().__init__(f"路径不存在：{self.path}（试过 {detail or '无'}）")


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _cfg(ctx):
    """会话的远端配置（`ctx["remote"]`）；本机会话是 None。"""
    return (ctx or {}).get("remote") or None


def _root(cfg) -> str:
    return str((cfg or {}).get("root") or "").rstrip("/")


def _single(p: str) -> str:
    """统一成 `/` 分隔（远端两种系统都认，Windows 本机路径不经过这里）。"""
    return str(p or "").strip().replace("\\", "/")


def _remote_is_win(cfg) -> bool:
    if not cfg or _pc is None:
        return False
    try:
        return bool(_pc.plat({"remote": cfg}).is_win)
    except Exception:                # noqa: BLE001  判不出来就当 POSIX（退错方向更糟）
        return False


def _to_remote_abs(cfg, p: str) -> str:
    """平台认得的那种「远端绝对路径」写法 → 原样；不是绝对路径回空串。"""
    if not cfg or _pc is None:
        return ""
    try:
        return str(_pc.plat({"remote": cfg}).to_remote_path(p) or "")
    except Exception:                # noqa: BLE001
        return ""


def _shared_posix(p: str) -> bool:
    for d in _POSIX_SHARED:
        if p == d or p.startswith(d + "/"):
            return True
    return False


def _local_exists(p) -> bool:
    try:
        return os.path.exists(os.path.expanduser(str(p)))
    except OSError:
        return False


def is_abs(p) -> bool:
    """绝对路径（含 `/home/x` 这种"从当前盘符根开始"的写法）。

    不单靠 `os.path.isabs`：Python 3.14 起 Windows 上 `isabs("/home/x")`
    返回 False（它要求盘符或 UNC），而 cmd / PowerShell 里 `/home/x` 明明
    就是从当前盘符根往下找 —— 只信 isabs 会把它当相对路径拼到 base 后面。
    """
    s = str(p or "")
    return bool(os.path.isabs(s)) or s.startswith("/") or s.startswith("\\\\")


def _remote_exists(cfg, p) -> bool:
    if not cfg or not p or _ssh is None:
        return False
    try:
        return bool(_ssh.exists(cfg, p))
    except Exception:                # noqa: BLE001  连不上就当"不在"，别让判路径把工具搞挂
        return False


# ---------------------------------------------------------------------------
# 已登记工作区 ↔ 本机镜像目录
# ---------------------------------------------------------------------------
def _registrations() -> list:
    if _ssh is None:
        return []
    try:
        return [r for r in (_ssh.list_workspaces() or []) if r.get("local_dir")]
    except Exception:                # noqa: BLE001
        return []


def _match_ws(root: str, host: str = "", port: int = 0):
    """按远端绝对路径的 root 前缀找登记过的工作区（越长越准）。"""
    best = None
    for r in _registrations():
        rr = _single(r.get("root")).rstrip("/") or "/"
        if host and (str(r.get("host")) != str(host)
                     or int(r.get("port") or 22) != int(port or 22)):
            continue
        if root == rr or root.startswith(rr + "/"):
            if best is None or len(rr) > best[0]:
                best = (len(rr), r, rr)
    return best


def _under_home(reg, rr: str, path: str) -> str:
    home = str(reg.get("local_dir") or "")
    if not home:
        return ""
    tail = path[len(rr):].lstrip("/")
    if not tail:
        return home
    return os.path.join(home, tail.replace("/", os.sep))


def to_local_path(raw) -> str:
    """`ssh://u@h:9400/home/dev/project/md/x.md` → 本机镜像 `<history>/gp/md/x.md`。

    认不出目标（没登记过、或者不是 `ssh://` 写法）返回空串，调用方自己决定
    退回什么 —— 这里**不猜测**，猜错等于静默读错机器。
    """
    p = _single(raw)
    if not p.lower().startswith("ssh://") or _ssh is None:
        return ""
    info = _ssh.parse(p)
    if not info:
        return ""
    root = _single(info.get("root")).rstrip("/") or "/"
    hit = _match_ws(root, info.get("host"), info.get("port"))
    if not hit:
        return ""
    return _under_home(hit[1], hit[2], root)


def remote_to_local(p: str) -> str:
    """本机模式下的裸远端路径（`/home/dev/project/md/x.md`）→ 本机镜像；认不出回空串。"""
    s = _single(p).rstrip("/") or ""
    if not s.startswith("/") and not _DRIVE_RE.match(s):
        return ""
    hit = _match_ws(s)
    if not hit:
        return ""
    return _under_home(hit[1], hit[2], s)


# ---------------------------------------------------------------------------
# 两个方向各自的写法
# ---------------------------------------------------------------------------
def _root_tail(p: str, root: str) -> str:
    """`p` 中间夹着 root 段时返回 root 之后那一截（`""` = 就是 root 本身），否则 None。

    典型的坏路径是 root 被拼了两遍（`/D:/jv/D:/jv/md/x`），或者本机镜像前缀
    + 完整远端路径（`…/history/jv/D:/jv/md/x`）：直接当相对路径拼会得到
    `<root>/<root>/md/x`，cmd 报「系统找不到指定的路径」。root 在开头不算
    夹在中间，那种情况本来就该原样返回。
    """
    if not root or root == "/":
        return None
    for probe in (root, root.lstrip("/")):
        i = p.find(probe)
        if i <= 0:
            continue
        end = i + len(probe)
        # 两端都得是路径边界：`/home/dev/projectx/md` 里的 `home/work/gp` 只是一段
        # 相同前缀，切它会把好路径改成另一个目录。
        if p[i - 1] != "/" or p[end:end + 1] not in ("", "/"):
            continue
        return p[end:].lstrip("/")
    return None


def remote_form(path, cfg, base="") -> str:
    """把 `path` 归一成**当前远程工作区**上的写法（不判断存在性）。"""
    p = _single(path)
    root = _root(cfg)
    if not p:
        return base or root
    if p.lower().startswith("ssh://"):
        info = _ssh.parse(p) if _ssh else None
        if info:
            sub = _single(info.get("root"))
            same = (str(info.get("host") or "") == str((cfg or {}).get("host") or "")
                    and int(info.get("port") or 22) == int((cfg or {}).get("port") or 22))
            under = bool(root) and (sub == root or sub.startswith(root + "/"))
            if same or under:
                return sub or root
        # 别的机器：原样返回，让它照常报「路径不存在」，别拼成谁都读不懂的怪路径
        return p
    tail = _root_tail(p, root)
    if tail is not None:
        p = tail
    abs_p = _to_remote_abs(cfg, p)
    if abs_p:
        return abs_p
    while p.startswith("./"):
        p = p[2:]
    if p in ("", "."):
        return root
    return f"{root}/{p.lstrip('/')}" if root else p


def _local_base(ctx=None, base="") -> str:
    for cand in (base, (ctx or {}).get("workspace"), (ctx or {}).get("cwd")):
        s = str(cand or "").strip()
        if not s:
            continue
        if s.lower().startswith("ssh://"):
            return to_local_path(s)
        return os.path.expanduser(s)
    return ""


def local_form(path, ctx=None, base="") -> str:
    """把 `path` 归一成**本机**上的写法（不判断存在性）。"""
    p = str(path or "").strip()
    if not p:
        return os.path.abspath(_local_base(ctx, base) or ".")
    if p.lower().startswith("ssh://"):
        return to_local_path(p) or (_ssh.parse(p) or {}).get("root") or p
    p = os.path.expanduser(p)
    if is_abs(p):
        if _local_exists(p):
            return os.path.abspath(p)
        return remote_to_local(p) or os.path.abspath(p)
    b = _local_base(ctx, base)
    return os.path.abspath(os.path.join(b, p)) if b else os.path.abspath(p)


# ---------------------------------------------------------------------------
# 判方向
# ---------------------------------------------------------------------------
def _decide_remote_first(path, cfg, base=""):
    """`(方向, 归一后的路径)`。远端优先，写法歧义时才交叉验证另一侧。"""
    pref = remote_form(path, cfg, base)
    p = _single(path)
    if not p or p.lower().startswith("ssh://"):
        return REMOTE, pref
    is_drive = bool(_DRIVE_RE.match(p)) or bool(_DRIVE_SLASH_RE.match(p))
    win = _remote_is_win(cfg)
    if not is_drive and not p.startswith("/"):
        # 相对路径：工作区里的文件，两边都不用问磁盘
        return REMOTE, pref
    if is_drive and not win:
        # POSIX 远端上根本没有盘符写法，只可能是本机
        return LOCAL, local_form(path)
    if not is_drive and win:
        # Windows 远端 + `/Users/x`：cmd 里这叫"当前盘符根下的 Users\x"，
        # 用户打出来想要的绝不是这个意思 —— 只可能是本机。不看 exists：
        # 待写的新文件也可能还不存在。
        if len(p) <= 1:
            return REMOTE, pref
        return LOCAL, local_form(path)
    if not is_drive:
        # POSIX 远端 + `/…`：两边形态一模一样，只能问磁盘。先本机（便宜），
        # 系统同名目录让给远端。
        if _shared_posix(p):
            return REMOTE, pref
        if _local_exists(p):
            return LOCAL, local_form(path)
        return REMOTE, pref
    # 盘符 + Windows 远端：两边都可能是绝对路径。本机没有同名文件就直接当
    # 远端（一次 SFTP 都不发，这是绝大多数情况）；本机有才发一次确认。
    if not _local_exists(p):
        return REMOTE, pref
    if _remote_exists(cfg, pref):
        return REMOTE, pref
    return LOCAL, local_form(path)


def side_of(path, ctx=None, base="") -> str:
    """这个路径该由**本机**还是**远端**处理。`agent_actions._is_local_abs` 的真身。"""
    cfg = _cfg(ctx)
    if not cfg:
        return LOCAL
    return _decide_remote_first(path, cfg, base)[0]


def cwd_side(cfg, cwd) -> bool:
    """`run_command` 的 cwd 是不是在**本机**（`True` = 本机）。

    和 `side_of` 只差一条：**盘符算远端**。`D:/workspace/jv` 是 Windows 远端
    会话里最常用的 cwd 写法，连同下面的本机判定一起判成本机会让命令跑到本机
    那份代码上（实测踩到，见 agent_actions._cwd_local 原注释）。
    """
    p = _single(cwd)
    if not p or not p.startswith("/") or _DRIVE_SLASH_RE.match(p):
        return False
    if not cfg:
        return False
    if _remote_is_win(cfg):
        return len(p) > 1
    return _local_exists(p) and not _shared_posix(p)


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
def fix_path(remote, path, ctx=None, base="", must_exist=False) -> str:
    """`fixFilePath`：把 `path` 归一成 `remote` 那一侧的写法并返回。

    `remote=True`  → 当前远程工作区上的写法（`ssh://` 降裸路径、相对拼 root、
                     本机写法里夹着 root 段的剥段）
    `remote=False` → 本机上的写法（`ssh://` / 裸远端路径迁到 `history/<工作区名>`
                     镜像，`~` 展开、相对拼 base）
    `base`        路径为空或相对时拼在谁后面
    `must_exist`  两侧都没有这个文件时抛 `PathNotFound`（消息里列出候选）；
                  默认 False —— 调用方自己的「文件不存在」文案通常更贴上下文

    首选侧不到就自动换另一侧再判一次，这一步调用方不用重复做。
    """
    cfg = _cfg(ctx) if remote else None
    if remote and cfg:
        side, out = _decide_remote_first(path, cfg, base)
    else:
        side, out = LOCAL, local_form(path, ctx, base)
    if not must_exist:
        return out
    if _side_exists(side, out, cfg):
        return out
    other_side = LOCAL if side == REMOTE else REMOTE
    other = (local_form(path, ctx, base) if other_side == LOCAL
             else remote_form(path, cfg, base))
    if _side_exists(other_side, other, cfg):
        return other
    raise PathNotFound(path, [(side, out), (other_side, other)])


def _side_exists(side, cand, cfg) -> bool:
    if not cand:
        return False
    if side == LOCAL:
        return _local_exists(cand)
    return _remote_exists(cfg, cand)


# ---------------------------------------------------------------------------
# 跨工作区路由：一次调用定「哪台机器 + 裸路径」
# ---------------------------------------------------------------------------
def _ctx_for(cfg, root, ctx=None) -> dict:
    """给**另一个**远程目标用的 ctx：换 workspace，保留会话级字段。

    `cwd` 要丢掉：本机会话的 cwd 是本地目录，留着会被远程分支当成相对路径的
    基准。`ai_dir` / `session_id` / `should_cancel` 必须透传，否则写入不落
    `.ai/edits/`、「停止」按钮也传不到那一层。
    """
    out = dict(ctx or {})
    out.pop("cwd", None)
    out["remote"] = cfg
    out["workspace"] = root or _root(cfg)
    out["roots"] = []
    return out


def _other_ws(p: str, cfg):
    """裸远端绝对路径落在**另一台**登记工作区的 root 下 → `(那台 cfg, root)`。"""
    if _ssh is None or not p.startswith("/"):
        return None
    hit = _match_ws(_single(p))
    if not hit:
        return None
    reg, rr = hit[1], hit[2]
    same = (str(reg.get("host")) == str((cfg or {}).get("host"))
            and int(reg.get("port") or 22) == int((cfg or {}).get("port") or 22)
            and rr == (_single(_root(cfg)).rstrip("/") or "/"))
    if same:
        return None
    tgt = _ssh.target(reg.get("ws")) if reg.get("ws") else None
    if not tgt:
        tgt = {"root": reg.get("root"), "host": reg.get("host"),
               "port": reg.get("port"), "user": reg.get("user")}
    return tgt, rr


def route(path, ctx=None, base=""):
    """`(cfg, 路径, ctx)` —— 这条路径由**哪台机器**处理、在那台上是什么写法。

    `cfg is None` = 本机，此时路径**原样**返回（本机分支怎么解释就怎么解释，
    这里不改写，避免跟 resolve / fs_roots 守卫抢解释权）。

    一个入口管三件事：
      - `ssh://…`：按**那个目标**连。与当前会话无关 —— 会话在本地也能读远程，
        会话在 gp(9400) 也能读 demo_new_v(9401)
      - 本机写法（盘符 / UNC、Windows 远端下只可能是本机的 `/Users/…`）：
        交本机，判据复用 `side_of`
      - 裸远端绝对路径落在**别的**登记工作区 root 下：换那台机器的 cfg。
        缺这条时 gp 会话里 `/work/bsp/demo_new_v/device` 会被拼成 9400 上的
        路径去 stat，必然「路径不存在」

    返回值第三项只在远程时有用，是给那个目标用的 ctx（见 `_ctx_for`）。
    """
    cfg = _cfg(ctx)
    p = str(path or "").strip()
    if p.lower().startswith("ssh://") and _ssh is not None:
        info = _ssh.parse(p) or {}
        tgt = _ssh.target(p)
        if info and tgt:
            # 路径本身是点名的完整路径；workspace 取**登记过的**那几个 root 里
            # 包含它的那个（相对路径以它为基准），脱离登记范围才回落到 cfg root
            want = _single(info.get("root")) or "/"
            hit = _match_ws(want)
            root = hit[2] if hit else (_root(tgt) or want)
            return tgt, want, _ctx_for(tgt, root, ctx)
        # 没登记 / 缺连接参数：落到下面按当前会话判，报错文案跟以前一致
    if not cfg:
        return None, p, ctx
    if p and side_of(p, ctx, base) == LOCAL:
        return None, p, ctx
    hit = _other_ws(p, cfg) if p else None
    if hit:
        tgt, root = hit
        return tgt, remote_form(p, tgt, base), _ctx_for(tgt, root, ctx)
    return cfg, remote_form(p, cfg, base), ctx
