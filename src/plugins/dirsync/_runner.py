"""dirsync 的执行层：本地 / SSH 两条路，只暴露「列树 / 读 / 写 / 删」。

**为什么不复用 `git_tools/_exec.py`**：那是带 `_` 前缀的私有模块，插件之间
只共享 `_shared/`（见 `output_md/插件API.md`）。而且它绑着 git 的语义
（`-c core.quotepath=false`、远端 1.9 兼容），dirsync 只跑 `find` 和读写，
照抄过来还得绕开那些东西 —— 不如自己写这 200 行。

路径有两种形态，混用必炸：

  · 本地        `D:\\work\\a`、`/home/lk/a`
  · 远程工作区   `ssh://dev@host:9400/home/dev/project`（**服务器上的路径**）

远程根绝不能 `os.path.abspath`：会拍成 `C:\\...\\ssh:\\dev@host...`，
本机也没有那个目录。所有命令都得先在服务器上 `cd` 到剥掉 `ssh://` 前缀后的
真实路径 —— 服务器不认识 `ssh://` 这个写法。
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import shlex

try:
    import ssh_workspace
except Exception:                    # noqa: BLE001  单独跑脚本时可能不在 sys.path
    ssh_workspace = None

#: 单条远程命令超时。`find` 一棵几十万文件的树要几十秒，留足余量。
TIMEOUT = 180

REMOTE_PREFIX = "ssh://"


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------
def is_remote(path) -> bool:
    """这个路径是不是 ssh:// 工作区（要在服务器上执行）。"""
    s = str(path or "")
    if ssh_workspace is not None:
        try:
            return bool(ssh_workspace.is_remote(s))
        except Exception:            # noqa: BLE001
            pass
    return s.startswith(REMOTE_PREFIX)


def plain(path) -> str:
    """`ssh://user@host:port/abs` → `/abs`（服务器上的真实路径）。"""
    s = str(path or "")
    if s.startswith(REMOTE_PREFIX):
        from urllib.parse import urlsplit
        return urlsplit(s).path or "/"
    return s


def norm_root(path) -> str:
    """规整成「可以直接拿去用」的根路径。空串表示没给。

    本地走 `abspath`（用户可能给相对路径 / `~`），远程原样保留 —— 连末尾
    斜杠都只去掉一层，因为 `ssh://` 那一串是本工具自己的标识，不能改写。
    """
    s = str(path or "").strip()
    if not s:
        return ""
    if is_remote(s):
        return s.rstrip("/") or s
    return os.path.abspath(os.path.expanduser(s))


def cfg_of(root):
    """远程根的 SSH 连接参数。返回 `(cfg, 错误信息)`，本地永远返回 `(None, "")`。"""
    if ssh_workspace is None:
        return None, "SSH 支持不可用（ssh_workspace 模块没加载）"
    cfg = ssh_workspace.target(root)
    if not cfg:
        return None, ("这个 ssh:// 路径没有登记连接参数（host / user）："
                      "请在设置里补一次，或确认 ssh_targets.json 里有这台机器")
    return cfg, ""


def local_full(root, rel) -> str:
    """本地根 + 相对路径 → 本机完整路径。**只在本地侧调用。**"""
    return os.path.join(norm_root(root), str(rel).replace("/", os.sep))


def _exec(cfg, cmd, timeout=TIMEOUT):
    """在服务器上跑一条 shell 命令 → `(rc, out, err)`。"""
    if ssh_workspace is None:
        return 1, "", "SSH 支持不可用（ssh_workspace 模块没加载）"
    try:
        rc, out, err = ssh_workspace.run(cfg, cmd, timeout=timeout)
    except Exception as e:           # noqa: BLE001
        return 1, "", "SSH 执行失败：%s" % e
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    return rc, out or "", err or ""


# ---------------------------------------------------------------------------
# 列树
# ---------------------------------------------------------------------------
def list_files(root, exclude=(), max_files=50000) -> dict:
    """枚举 `root` 下所有文件。

    返回 `{"root", "files": {相对路径: {"size", "mtime"}}, "truncated", "error"}`。
    相对路径统一用 `/` 分隔（两侧 key 才能对得上，Windows 的 `\\` 一律换掉）。

    `max_files` 是硬上限：AOSP 级目录有几十万文件，一次全收会把 plan 的
    JSON 撑到几百 MB，最后卡死的是浏览器不是模型。
    """
    root = norm_root(root)
    out = {"root": root, "files": {}, "truncated": False, "error": ""}
    if not root:
        out["error"] = "路径为空"
        return out
    limit = max(1, int(max_files or 50000))
    if is_remote(root):
        return _list_remote(root, exclude, limit, out)
    return _list_local(root, exclude, limit, out)


def _list_local(root, exclude, limit, out):
    if not os.path.isdir(root):
        out["error"] = "不是目录（或不存在）：%s" % root
        return out
    names = {str(x) for x in (exclude or ()) if str(x)}
    files = out["files"]
    for dirpath, dirnames, filenames in os.walk(root):
        # 就地改 dirnames 才是真正的剪枝：改完 os.walk 就不往下走了
        dirnames[:] = [d for d in dirnames if d not in names]
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            try:
                st = os.stat(full)
            except OSError:
                continue         # 权限 / 刚被删：少一个文件不影响整体对比
            rel = os.path.relpath(full, root).replace("\\", "/")
            files[rel] = {"size": int(st.st_size), "mtime": int(st.st_mtime)}
            if len(files) >= limit:
                out["truncated"] = True
                return out
    return out


def _list_remote(root, exclude, limit, out):
    """一条 `find -printf` 把整棵树拉回来。

    为什么不用 SFTP 递归 `listdir_attr`：每个目录一次往返（0.3~1s），
    几千个目录的树要跑几分钟；`find` 在服务器本机遍历，只有一份输出传回来。
    """
    cfg, err = cfg_of(root)
    if err:
        out["error"] = err
        return out

    names = sorted({str(x).strip() for x in (exclude or ()) if str(x).strip()})
    if names:
        # `( -name a -o -name b ) -prune` 是 find 里唯一不踩进去的写法
        prune = " -o ".join("-name %s" % shlex.quote(n) for n in names)
        expr = (r"\( %s \) -prune -o -type f "
                r"-printf '%%s\t%%T@\t%%p\n'") % prune
    else:
        expr = r"-type f -printf '%s\t%T@\t%p\n'"

    cmd = ("cd %s && find . %s 2>/dev/null | head -n %d"
           % (shlex.quote(plain(root)), expr, limit + 1))
    rc, text, err2 = _exec(cfg, cmd)
    if rc != 0 and not text:
        out["error"] = "列远端目录失败：%s" % (err2.strip() or "rc=%s" % rc)
        return out

    files = out["files"]
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        size, mt, p = parts[0], parts[1], "\t".join(parts[2:])
        if p.startswith("./"):
            p = p[2:]
        if not p or p.startswith("../"):
            continue
        try:
            files[p] = {"size": int(size or 0), "mtime": int(float(mt or 0))}
        except ValueError:
            continue
        if len(files) > limit:
            out["truncated"] = True
            break
    if out["truncated"]:
        for k in list(files)[limit:]:
            files.pop(k, None)
    return out


# ---------------------------------------------------------------------------
# 读写 / 删除
# ---------------------------------------------------------------------------
def decode(raw: bytes) -> str:
    """字节 → 文本。UTF-8 优先，退 GBK，最后 replace。

    中文工程里两者混着来（老 .c 文件常是 GBK），直接 `decode("utf-8")` 会
    抛 UnicodeDecodeError 把整个 diff 打断。
    """
    if not raw:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def read_bytes(root, rel, limit=0) -> bytes:
    rel = str(rel or "")
    if is_remote(root):
        cfg, err = cfg_of(root)
        if err:
            raise OSError(err)
        return ssh_workspace.read_bytes(
            cfg, posixpath.join(plain(root), rel), limit=limit or 0)
    with open(local_full(root, rel), "rb") as f:
        return f.read(limit) if limit and limit > 0 else f.read()


def read_text(root, rel, limit=2 * 1024 * 1024) -> str:
    return decode(read_bytes(root, rel, limit=limit))


def write_bytes(root, rel, data: bytes) -> None:
    rel = str(rel or "")
    if is_remote(root):
        cfg, err = cfg_of(root)
        if err:
            raise OSError(err)
        ssh_workspace.write_bytes(cfg, posixpath.join(plain(root), rel), data)
        return
    full = local_full(root, rel)
    parent = os.path.dirname(full)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(full, "wb") as f:
        f.write(data)


def remove_file(root, rel) -> None:
    rel = str(rel or "")
    if is_remote(root):
        cfg, err = cfg_of(root)
        if err:
            raise OSError(err)
        rc, _o, e = _exec(cfg, "rm -f -- %s"
                          % shlex.quote(posixpath.join(plain(root), rel)))
        if rc != 0:
            raise OSError(e.strip() or "删除失败（rc=%s）" % rc)
        return
    try:
        os.remove(local_full(root, rel))
    except FileNotFoundError:
        pass


def sha1(root, rel) -> str:
    """文件内容的 sha1（十六进制）。读不到返回空串 —— 调用方据此判"没法比较"。"""
    try:
        return hashlib.sha1(read_bytes(root, rel)).hexdigest()
    except Exception:                # noqa: BLE001  权限 / 消失 / 目录，都当读不到
        return ""
