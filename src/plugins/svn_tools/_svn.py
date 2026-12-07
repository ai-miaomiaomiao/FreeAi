"""_svn.py —— SVN 纯逻辑层。

搬自 `lk.svn-local-changes-1.2.0/svn.js`（1239 行）。

## 为什么值得整体搬

原来的实现是「`svn status` 纯文本 + 位置正则切 7 列」，问题一堆：

  · **没有 `G`(merged) 状态** —— 状态字母表只到 `A/D/M/R/C/X/I/?/!/~`，漏了合并
  · **属性变更完全看不见** —— `svn status` 里 `props="modified"` 才是唯一线索，
    纯文本模式下它是独立的第 3 列，位置正则一错就丢
  · **扁平一层分组** —— 原版是「只含有改动的目录」的**嵌套树** + 递归计数 +
    目录按最要紧的状态着色
  · **`.svn` 不排除** —— 嵌套副本的元数据会被当成"未纳入版本"列一屏出来

原版用 `svn status --xml -q`：一次命令覆盖**所有**工作副本（55 个副本约 2s），
按 `<entry` 分块取属性 —— 比切文本列稳得多，路径含空格 / 编码 / 换行排版都不怕。
"""
import platform_compat as _plat
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

# ---------------------------------------------------------------------------
# 状态表
# ---------------------------------------------------------------------------
# `letter` 就是界面上那个色块里的字母，`rank` 决定目录图标取谁的颜色（越大越要紧）。
STATUS_META = {
    "modified":    {"letter": "M", "label": "已修改",     "rank": 30},
    "added":       {"letter": "A", "label": "已添加",     "rank": 20},
    "deleted":     {"letter": "D", "label": "已删除",     "rank": 10},
    "missing":     {"letter": "!", "label": "文件丢失",   "rank": 5},
    "replaced":    {"letter": "R", "label": "已替换",     "rank": 25},
    "conflicted":  {"letter": "C", "label": "冲突",       "rank": 100},
    "merged":      {"letter": "G", "label": "合并过",     "rank": 28},
    "obstructed":  {"letter": "~", "label": "被遮挡",     "rank": 6},
    "incomplete":  {"letter": "!", "label": "不完整",     "rank": 7},
    "external":    {"letter": "X", "label": "外部定义",   "rank": 40},
    "unversioned": {"letter": "?", "label": "未纳入版本", "rank": 15},
    "ignored":     {"letter": "I", "label": "已忽略",     "rank": 50},
}


def status_meta(status) -> dict:
    """未知状态（新版 svn 新增的 item 值）也要能显示，别丢信息。"""
    s = str(status or "")
    if s in STATUS_META:
        return STATUS_META[s]
    return {"letter": (s[:1] or "?").upper(), "label": s or "未知", "rank": 60}


# ---------------------------------------------------------------------------
# 路径工具
# ---------------------------------------------------------------------------

def to_slash(p) -> str:
    return str("" if p is None else p).replace("\\", "/")


def lower(p) -> str:
    """Windows 上路径比较不分大小写。"""
    s = to_slash(p)
    return _plat.casefold(s)


def join_path(a, b) -> str:
    return to_slash(a).rstrip("/") + "/" + str(b).lstrip("/")


def base_name(p) -> str:
    s = to_slash(p).rstrip("/")
    i = s.rfind("/")
    return s if i < 0 else s[i + 1:]


def is_under(child, parent) -> bool:
    """child 是否在 parent 之下（含自身）。"""
    c = lower(child)
    p = lower(parent).rstrip("/")
    return c == p or c.startswith(p + "/")


def natural_key(name) -> list:
    """「自然序」排序键：pkg2 排在 pkg10 前面（原版用 localeCompare 的 numeric）。

    纯字符串比较会得到 pkg10 < pkg2 —— 模块一多，树里的顺序就很难看。
    元素做成 `(0, 数字, "")` / `(1, 0, 文本)` 两种形状，避免 int 和 str
    直接比大小抛 TypeError（比如 `1.txt` 撞上 `a.txt`）。
    """
    out = []
    for part in re.split(r"(\d+)", str(name or "")):
        if not part:
            continue
        if part.isdigit():
            out.append((0, int(part), ""))
        else:
            out.append((1, 0, part.lower()))
    return out


def wc_of_path(file_path, roots):
    """文件属于哪个工作副本（取最深的那个根）。"""
    best = None
    for r in roots or []:
        root = r if isinstance(r, str) else (r or {}).get("root")
        if root and is_under(file_path, root):
            if best is None or len(to_slash(root)) > len(to_slash(best)):
                best = root
    return best


def is_dir(p) -> bool:
    """路径是不是目录。远程路径走 `_RFS` 缓存（`probe_remote` 批量填的）。"""
    s = to_slash(p or "")
    if s.startswith("ssh://"):
        hit = _RFS.get(lower(s.rstrip("/")))
        if hit is None:
            probe_remote([s])
            hit = _RFS.get(lower(s.rstrip("/")))
        return bool(hit and hit[0])
    try:
        return os.path.isdir(p)
    except OSError:
        return False


# ---------------------------------------------------------------------------
# 排除名单
# ---------------------------------------------------------------------------
# `ALWAYS_EXCLUDE` 跟用户怎么配无关，硬排除。
# 为什么必须排除 `.svn`：嵌套的工作副本（或从别处拷进来的模块）会带一个自己的
# `.svn`，对当前副本来说它只是个"未纳入版本目录" —— 展开时会列一屏 svn 自己的
# 元数据出来。这东西永远没有展示价值。
ALWAYS_EXCLUDE = [".svn"]

# 跟原版 package.json 的 excludeDirs 对齐（原版：.svn/build/.gradle/.idea/
# node_modules/out/temp/tmp），再补上本站工作区常见的 .git/__pycache__/dist。
# 少了 temp/tmp 的话，构建产物会被当成"未纳入版本"列一屏。
DEFAULT_EXCLUDE = [".svn", ".git", "node_modules", "build", ".gradle",
                   "__pycache__", ".idea", "out", "dist", "temp", "tmp"]


def exclude_set(exclude_dirs=None) -> set:
    items = DEFAULT_EXCLUDE if exclude_dirs is None else exclude_dirs
    if isinstance(items, str):
        items = re.split(r"[,;\n]", items)
    out = {str(x).strip().lower() for x in (items or []) if str(x).strip()}
    out.update(ALWAYS_EXCLUDE)
    return out


def has_svn_meta(p) -> bool:
    """路径里是不是含 `.svn` 段（嵌套副本的元数据）。"""
    for seg in to_slash(p).split("/"):
        if seg == ".svn":
            return True
    return False


# ---------------------------------------------------------------------------
# 找工作副本
# ---------------------------------------------------------------------------

def find_wc_root_upward(path, max_up=8) -> str:
    """从 path 往上找最近的 `.svn` —— 也就是它所属的工作副本根。

    `find_working_copies` 只**向下**找，因为原版跑在 VS Code 里，工作区根通常
    就是副本根。但这里的工作区经常是副本的**子目录** —— 实测这台机器上
    工作区是 `.../ai/web`，而副本根是 `.../ai`（`svn info` 的
    `Working Copy Root Path` 这么报的）—— 只向下找就会得出
    「这里不是 SVN 工作副本」这种明显错误的结论。
    """
    if is_remote(path):
        return remote_wc_root(path)
    cur = os.path.abspath(str(path or "."))
    for _ in range(max(1, int(max_up))):
        if os.path.isdir(os.path.join(cur, ".svn")):
            return to_slash(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return ""


#: 工作副本探测结果的进程内缓存：key → (时间戳, 列表)。
#:
#: 为什么要缓存：这一步是纯目录遍历，`nested_depth=6` 在 gu 那种「56 个副本
#: + AOSP 大树」的工程上要 4.8 秒，而目录结构几乎不变 —— 每次刷新都重扫一遍
#: 纯属白烧磁盘。60 秒内的连续刷新（保存一个文件就刷一次）直接命中缓存。
_WC_CACHE: dict = {}
_WC_CACHE_TTL = 60.0


def _wc_cache_load(path, key):
    """读持久化的副本清单；对不上 / 文件坏了 / 有副本已不存在 → None（重扫）。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("key") != key:
        return None
    roots = data.get("roots")
    if not isinstance(roots, list) or not roots:
        return None
    out = [x for x in roots if isinstance(x, dict) and x.get("root")]
    if not out:
        return None
    # 副本被删掉 / 盘符没挂上：拿一份过期清单去跑 svn 只会报一堆错，直接重扫
    if any(not is_dir(x["root"]) for x in out):
        return None
    return out


def wc_cache_age(path) -> int:
    """副本清单缓存写了多久（秒）；没缓存 / 读不出返回 -1。

    清单是"扫一次、之后直接读"的，新 checkout 出来的副本**不会自己进清单** ——
    那些副本里的改动就永远看不到。所以调用方要能把"清单是什么时候扫的"告诉
    用户/模型，别让一份过期清单冒充"工作副本是干净的"。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            saved = int(json.load(f).get("saved_at") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return -1
    if saved <= 0:
        return -1
    return max(0, int(time.time() - saved))


def _wc_cache_save(path, key, roots) -> None:
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"key": key, "saved_at": int(time.time()),
                       "roots": [dict(x) for x in roots]},
                      f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError:
        pass


def find_working_copies(start_dirs, depth=2, nested_depth=0,
                        exclude_dirs=None, use_cache=True,
                        cache_file="", force=False) -> list:
    """从起始目录往下找带 `.svn` 的目录（工作副本）。

    `nested_depth` > 0 时会继续往副本内部探，用来发现"副本里的副本"。

    两种缓存：
    · `cache_file` 给了 → **持久化**到那个 JSON（每工作区一份）。第一次扫盘
      （可以扫很深），之后直接读文件，用户点「重新扫描」才传 `force=True`
      再来一次。目录结构几天都不变，没必要每次刷新都遍历几十万目录。
    · 没给 → 只有 `_WC_CACHE_TTL` 秒的进程内缓存。
    """
    exclude = exclude_set(exclude_dirs)
    now = time.time()
    dirs = [d for d in (start_dirs or []) if d]
    rdirs = [d for d in dirs if is_remote(d)]
    if rdirs:
        # 远程不能逐层 listdir（那是逐层 SSH）；一条命令交回远程 shell 找
        return remote_working_copies(rdirs, depth, nested_depth, exclude, force)
    sig = "d%d|n%d|%s|%s" % (int(depth), int(nested_depth),
                             "|".join(lower(d) for d in dirs),
                             ",".join(sorted(exclude)))
    mkey = (tuple(sorted(lower(d) for d in dirs)),
            int(depth), int(nested_depth), tuple(sorted(exclude)))

    # 进程内缓存优先，**必须在 cache_file 分支之前**。
    # 以前这段在 cache_file 分支后面，而那个分支命中就 `return got` ——
    # 于是走 cache_file 的调用方（`_status_compute` 每次刷新都走）永远用不到
    # 进程内这份，每次都重新读一遍 json 再重算 sig。291 个副本的清单
    # 一次十几毫秒，刷新几十次就是白花。
    if use_cache and not force:
        hit = _WC_CACHE.get(mkey)
        if hit and now - hit[0] < _WC_CACHE_TTL:
            return [dict(x) for x in hit[1]]

    if cache_file and not force:
        got = _wc_cache_load(cache_file, sig)
        if got is not None:
            _WC_CACHE[mkey] = (now, [dict(x) for x in got])
            return got

    out = []
    seen = set()

    def push(d):
        root = to_slash(d).rstrip("/")
        key = lower(root)
        if key in seen:
            return
        seen.add(key)
        out.append({"root": root, "name": base_name(root), "rel": ""})

    def walk(d, left, inner_left, in_wc):
        root = to_slash(d).rstrip("/")
        if base_name(root).lower() in exclude:
            return
        hit = is_dir(join_path(root, ".svn"))
        if hit:
            push(root)
            if inner_left <= 0:
                return
            in_wc = True
        elif (inner_left <= 0) if in_wc else (left <= 0):
            return

        try:
            names = sorted(os.listdir(root))
        except OSError:
            return
        for name in names:
            child = join_path(root, name)
            if not is_dir(child):
                continue
            if hit or in_wc:
                walk(child, left, inner_left - 1, True)
            else:
                walk(child, left - 1, inner_left, False)

    for d in dirs:
        walk(d, depth, nested_depth, False)

    for wc in out:
        rel = ""
        for d in (start_dirs or []):
            if is_under(wc["root"], d):
                if lower(wc["root"]) == lower(d):
                    rel = ""
                else:
                    rel = to_slash(wc["root"])[len(to_slash(d).rstrip("/")) + 1:]
                break
        wc["rel"] = rel
    if cache_file:
        _wc_cache_save(cache_file, sig, out)
    elif use_cache:
        _WC_CACHE[mkey] = (now, [dict(x) for x in out])
    return out


# ---------------------------------------------------------------------------
# 跑 svn
# ---------------------------------------------------------------------------

DEFAULT_TIMEOUT = 90

# ---------------------------------------------------------------------------
# 远程工作区（ssh://）
# ---------------------------------------------------------------------------
# 远程工作区在插件里就是一个字符串：`ssh://user@host:22/D:/workspace/jv`。
# **命令必须在那台机器上跑**，路径也必须翻译成它认的样子。
#
# 2026-12 之前没有这层：`find_wc_root_upward` 拿 `os.path.abspath("ssh://…")` 拼到
# 进程 cwd 上，一路向上找到本机的 web 目录；随后 `svn status` 对 ssh:// 报错、代码
# 回落到 `up_root`（本机 web），于是 jv 面板扫的是**本机**副本 —— 标题写「5 项改动
# （未纳入版本 5）」，树却是空的（`is_under` 对着 ssh:// 一条都不成立）。
#
# 这里的规矩只有一条：远程路径**要么走远程、要么明确报错**，绝不悄悄回落到本机。
# 本机路径完全不走下面的分支（`is_remote()` 为假就原样走老代码）。

REMOTE_SCHEME = "ssh://"

#: 已解析过的远程工作区：`lower(ws)` → (ws, cfg)。命中率接近 100%（条目路径都在
#: 同一个工作区里），避免每个条目都去读一次 agent_config.json。
_WS_KNOWN: dict = {}
_WS_KNOWN_MAX = 64

#: 远程路径的文件系统事实：`lower(path)` → (is_dir, has_svn)。由 `probe_remote`
#: 一条命令批量填，`is_dir()` 命中就不再单条往返。
_RFS: dict = {}
_RFS_MAX = 4000


def _sshw():
    """惰性 import：ssh_workspace 会拖进 paramiko，本地工作区不该付这个启动成本。"""
    import ssh_workspace
    return ssh_workspace


def _sshs():
    import ssh_search
    return ssh_search


def is_remote(p) -> bool:
    """是不是 `ssh://` 远程工作区标识（本机路径一律 False）。"""
    return to_slash(p or "").startswith(REMOTE_SCHEME)


def _is_win_root(root) -> bool:
    """远程根是不是盘符写法（`D:` / `/D:/`）。只凭这一个特征决定用哪套 shell。"""
    return bool(re.match(r"^/?[a-zA-Z]:", to_slash(root or "")))


def remote_ctx(p):
    """`ssh://…` → `{"ws": 工作区根, "cfg": 连接配置}`；本机路径 / 没注册 → None。

    `ws` 用**注册过的**那一串（`ssh_workspace.target()` 认的就是它），查询可能是
    工作区里的子路径，所以先拿已解析过的工作区前缀匹配，再去尾逐级找。
    """
    s = to_slash(p or "").rstrip("/")
    if not s.startswith(REMOTE_SCHEME):
        return None
    key = lower(s)
    for lk, (ws, cfg) in list(_WS_KNOWN.items()):
        if key == lk or key.startswith(lk + "/"):
            return {"ws": ws, "cfg": cfg}
    sshw = _sshw()
    cur = s
    for _ in range(12):
        try:
            cfg = sshw.target(cur)
        except Exception:                              # noqa: BLE001 配置读不出来也不能崩
            cfg = None
        if cfg:
            if len(_WS_KNOWN) > _WS_KNOWN_MAX:
                _WS_KNOWN.clear()
            _WS_KNOWN[lower(cur)] = (cur, cfg)
            return {"ws": cur, "cfg": cfg}
        head, sep, tail = cur.partition("://")
        cut = tail.rfind("/")
        if not sep or cut <= 0:
            return None
        cur = (head + sep + tail[:cut]).rstrip("/")
        if cur.endswith("://"):
            return None
    return None


def _remote_root(ctx) -> str:
    """远程工作区在**那台机器上**的根（Windows 去掉盘符前的斜杠）。"""
    root = to_slash((ctx or {}).get("cfg", {}).get("root") or "/").rstrip("/")
    return root.lstrip("/") if _is_win_root(root) else root


def to_plain(p) -> str:
    """`ssh://…` → 那台机器上的本机路径（Windows `D:/a/b`，POSIX `/home/x`）。"""
    s = to_slash(p or "").rstrip("/")
    if not s.startswith(REMOTE_SCHEME):
        return s
    ctx = remote_ctx(s)
    if not ctx:
        return s
    rest = s[len(ctx["ws"]):]
    root = _remote_root(ctx)
    return (root + rest) or root


def from_plain(ctx, plain) -> str:
    """远程 svn 输出里的路径 → `ssh://` 标识。

    必须转：树、归属判定（`is_under` / `wc_of_path`）和界面都按 `ssh://` 这一种
    形式走。不转就会重演「roots 是 ssh://、entries 是 D:\\…，一条都对不上」。
    """
    p = to_slash(plain or "").rstrip("/")
    if not p or is_remote(p) or not ctx:
        return p
    root = _remote_root(ctx)
    if not root:
        return p
    if lower(p) == lower(root):
        return ctx["ws"]
    if lower(p).startswith(lower(root) + "/"):
        return ctx["ws"] + p[len(root):]
    return "%s/%s" % (ctx["ws"], p.lstrip("/"))


def _sh_quote(p) -> str:
    """POSIX shell 单引号。"""
    return "'" + str(p).replace("'", "'\\''") + "'"


def _cmd_quote(p) -> str:
    """cmd.exe 的引号：有空格 / 特殊字符才加双引号。

    路径统一走 `to_slash`（正斜杠），避开了「反斜杠紧贴收尾引号把引号吃掉」
    这个 cmd 老坑；路径里真有 `"` 就按 cmd 的规矩写成 `""`。
    """
    s = str(p)
    if not s or re.search(r'[\s"&|<>^()]', s):
        return '"' + s.replace('"', '""') + '"'
    return s


def _ps_quote(p) -> str:
    """PowerShell 单引号字面量（内部 `'` 写两遍）。"""
    return "'" + str(p).replace("'", "''") + "'"


def _shell_of(cfg) -> dict:
    win = _is_win_root((cfg or {}).get("root") or "")
    return {"win": win, "quote": _cmd_quote if win else _sh_quote}


def remote_run(cfg, cmd, timeout=DEFAULT_TIMEOUT) -> tuple:
    """在远程跑一条命令 → (退出码, stdout, stderr)；连不上时返回 -1 + 原因。

    用 `ssh_search.run_cancellable`（边跑边 64KB 一张地读）而不是 `run`：
    `run` 是 `recv_exit_status()` + `out.read()` —— 输出超过 SSH 通道窗口
    （约 2MB）时远程进程写不进缓冲区会**卡住不退出**，这边就永远等下去。
    实测 `svn diff` 一个 15MB 的文件直接把整条请求挂到 600 秒不动。
    """
    try:
        ss = _sshs()
        fn = getattr(ss, "run_cancellable", None) or ss.run
        rc, out, err = fn(cfg, cmd, timeout=timeout)
    except Exception as e:                             # noqa: BLE001
        return (-1, "", "远程执行失败：%s: %s" % (type(e).__name__, e))
    return (rc, out, err)


#: 远程命令串上限：cmd.exe 一条命令 8191 字符，留点余量。超了**报错**，
#: 不截断 —— 截断的 svn 命令行会静默少操作几个路径。
REMOTE_CMD_MAX = 7000


def run_svn_remote(ctx, args, timeout=DEFAULT_TIMEOUT) -> dict:
    """在远程跑一条 svn，返回值和 `run_svn()` 完全一样（上层不用分叉）。"""
    cfg = ctx.get("cfg") or {}
    sh = _shell_of(cfg)
    parts = []
    for a in (args or []):
        a = str(a)
        parts.append(sh["quote"](to_plain(a) if is_remote(a) else a))
    body = "svn " + " ".join(parts)
    # `cd` 落在**工作区根**上，不落在调用方给的 cwd 上：cwd 常常是一个文件
    # （`do_revert` 传的就是文件路径），`cd /d <文件>` 会在 stderr 里留一句
    # 「系统找不到指定的路径」，看起来像出错。参数全是绝对路径，cwd 只影响
    # 相对路径，用工作区根最稳。
    base = to_plain(ctx.get("ws") or "")
    if sh["win"]:
        # `cd /d` 才跨盘；用 `&` 不用 `&&` —— 就算 cd 失败，参数全是绝对路径，
        # svn 照样能跑，svn 自己的报错比 cmd 的「系统找不到指定的路径」有用。
        cmd = "cd /d %s & %s" % (sh["quote"](base), body)
    else:
        cmd = "cd %s && %s" % (sh["quote"](base), body)
    if len(cmd) > REMOTE_CMD_MAX:
        return {"code": 1, "stdout": "", "stderr": "",
                "error": "远程 svn 命令行太长（%d 字符，上限 %d），请分批操作"
                         % (len(cmd), REMOTE_CMD_MAX)}
    rc, out, err = remote_run(cfg, cmd, timeout=timeout)
    return {"code": rc, "stdout": out, "stderr": err,
            "error": None if rc == 0 else (err or out or "").strip()[:2000]}


def remote_wc_root(p, timeout=DEFAULT_TIMEOUT) -> str:
    """远程路径所属的工作副本根（`ssh://` 形式）；不在任何副本里 → 空串。

    用 `svn info --show-item wc-root` 一次问出来（1.9+），比逐级探测 `.svn`
    少 N 次 SSH 往返。**失败就是失败**，不回落到本机路径向上找。
    """
    ctx = remote_ctx(p)
    if not ctx:
        return ""
    plain = to_plain(p)
    if not plain:
        return ""
    r = run_svn_remote(ctx, ["info", "--show-item", "wc-root", plain],
                       timeout=timeout)
    if (r.get("code") or 0) != 0:
        return ""
    for line in reversed((r.get("stdout") or "").splitlines()):
        line = line.strip()
        if line:
            return from_plain(ctx, line)
    return ""


#: 探一次的路径条数上限。一条 `if exist` 大概 60 字符，20 条刚好在一屏内，
#: 又不会因为某个路径特别长顶到 `REMOTE_CMD_MAX`。
_PROBE_CHUNK = 20


def probe_remote(paths, timeout=DEFAULT_TIMEOUT) -> None:
    """一条远程命令测一批路径：是不是目录、是不是工作副本根。

    为什么必须批：`is_dir()` 是**逐条目**调的（一次 status 几十个条目），
    一条一往返就是几十次 SSH、十几秒。批完落进 `_RFS`，`is_dir()` 直接命中。
    本机路径忽略（不是远程的条目不该为别人的探测付钱）。
    """
    groups: dict = {}
    for p in (paths or []):
        s = to_slash(p or "").rstrip("/")
        if not s.startswith(REMOTE_SCHEME) or lower(s) in _RFS:
            continue
        groups.setdefault(s, None)
    if not groups:
        return
    by_ws: dict = {}
    for s in groups:
        ctx = remote_ctx(s)
        if ctx:
            by_ws.setdefault(ctx["ws"], []).append(s)
    for ws, items in by_ws.items():
        ctx = remote_ctx(ws)
        if not ctx:
            continue
        for i in range(0, len(items), _PROBE_CHUNK):
            _probe_chunk(ctx, items[i:i + _PROBE_CHUNK], timeout)


def _probe_chunk(ctx, chunk, timeout=DEFAULT_TIMEOUT) -> None:
    cfg = ctx.get("cfg") or {}
    win = _shell_of(cfg)["win"]
    lines = []
    for idx, s in enumerate(chunk):
        plain = to_plain(s)
        if win:
            lines.append("if exist %s (echo D%d) else (echo F%d)"
                         % (_cmd_quote(plain + "/*"), idx, idx))
            lines.append("if exist %s (echo S%d)"
                         % (_cmd_quote(plain + "/.svn/*"), idx))
        else:
            lines.append("if [ -d %s ]; then echo D%d; else echo F%d; fi"
                         % (_sh_quote(plain), idx, idx))
            lines.append("if [ -d %s ]; then echo S%d; fi"
                         % (_sh_quote(plain + "/.svn"), idx))
    rc, out, err = remote_run(cfg, " & ".join(lines) if win else "\n".join(lines),
                              timeout=timeout)
    if rc != 0 and not out:
        # 探测失败不写缓存：下次还会重试，而不是把「测不出来」固化成「不是目录」
        return
    is_dir_at = {}
    svn_at = set()
    for line in (out or "").splitlines():
        line = line.strip()
        if len(line) < 2:
            continue
        try:
            idx = int(line[1:])
        except ValueError:
            continue
        if 0 <= idx < len(chunk):
            if line[0] in "DF":
                is_dir_at[idx] = line[0] == "D"
            elif line[0] == "S":
                svn_at.add(idx)
    if len(_RFS) > _RFS_MAX:
        _RFS.clear()
    for idx, s in enumerate(chunk):
        if idx in is_dir_at:
            _RFS[lower(s)] = (is_dir_at[idx], idx in svn_at)


def remote_working_copies(dirs, depth=2, nested_depth=0, exclude=None,
                          force=False) -> list:
    """远程版的 `find_working_copies()`：**一条命令**列完。

    本机那套是逐层 `os.listdir`，远程等价物是逐层 SSH —— 不可能这么干。
    这里按「有没有 `.svn`」交给对方的 shell 一次问完：
      · Windows 用 PowerShell `Get-ChildItem -Depth`（有深度上限，不会把整棵
        AOSP 树拖下来）
      · POSIX 用 `find -maxdepth … -name .svn`
    结果进 `_WC_CACHE`（进程内 60 秒）。远程**不落盘**持久缓存：写远程文件
    要额外的失败分支，而这份清单本来就只省一次遍历。
    """
    key = ("remote", tuple(lower(d) for d in dirs), int(depth or 0),
           int(nested_depth or 0))
    now = time.time()
    if not force:
        hit = _WC_CACHE.get(key)
        if hit and now - hit[0] < _WC_CACHE_TTL:
            return [dict(x) for x in hit[1]]

    out, seen = [], set()
    for d in dirs:
        ctx = remote_ctx(d)
        if not ctx:
            continue
        cfg = ctx.get("cfg") or {}
        win = _shell_of(cfg)["win"]
        # 只探 `depth` 层，**不加** `nested_depth`：实测 jv 上 -Depth 3 是 3 秒，
        # -Depth 5 要 26 秒，而两层往下**一个副本都没多找到**（都是 62 个）。
        # 更深的嵌套副本由 `nested_wc_roots()` 按「svn 报的未纳管目录」补探，
        # 那才是本机那套的分工 —— 别为了省一次补探把每次刷新拖到半分钟。
        max_depth = max(1, int(depth or 0))
        base = to_plain(d)
        if win:
            cmd = ("powershell -NoProfile -Command \""
                   "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                   "Get-ChildItem -LiteralPath %s -Directory -Force "
                   "-ErrorAction SilentlyContinue -Depth %d | "
                   "Where-Object { Test-Path -LiteralPath "
                   "(Join-Path $_.FullName '.svn') } | "
                   "ForEach-Object { $_.FullName }\"" % (_ps_quote(base), max_depth))
        else:
            cmd = "find %s -maxdepth %d -type d -name .svn -print" % (
                _sh_quote(base), max_depth + 1)
        rc, so, se = remote_run(cfg, cmd, timeout=180)
        if rc != 0 and not (so or "").strip():
            continue
        for line in (so or "").splitlines():
            line = line.strip()
            if not line:
                continue
            if not win and line.endswith("/.svn"):
                line = line[:-len("/.svn")]
            root = from_plain(ctx, line)
            k = lower(root)
            if not root or k in seen:
                continue
            seen.add(k)
            rel = ""
            lws = lower(ctx["ws"])
            if k.startswith(lws + "/"):
                rel = root[len(ctx["ws"]) + 1:]
            out.append({"root": root, "name": base_name(root), "rel": rel})

    _WC_CACHE[key] = (now, [dict(x) for x in out])
    return out


def _remote_append_targets(args, items, max_len) -> tuple:
    """远程版的 `append_targets()`：临时文件必须落**在那台机器上**。

    本机写一个文件、再把本机路径交给远程 svn，等于让远程去读一个不存在的路径
    （svn 报 E200002，报错里完全看不出是"路径在另一台机器"）。文件写在远程
    工作区的 `.ai/temp/svn_tools/` 下，用完由 `_cleanup_tmp` 远程删。
    返回的临时文件路径是 `ssh://` 形式 —— 调用方的删除逻辑才认得出这是远程的。
    """
    total = sum(len(p) + 1 for p in items)
    if total <= max_len:
        return list(args) + items, ""
    ctx = remote_ctx(items[0])
    if not ctx:
        return list(args) + items, ""
    cfg = ctx.get("cfg") or {}
    win = _shell_of(cfg)["win"]
    d = _remote_root(ctx).rstrip("/") + "/.ai/temp/svn_tools"
    plain = "%s/targets-%d.txt" % (d, int(time.time() * 1000))
    if win:
        wd = d.replace("/", "\\")
        mk = "if not exist %s mkdir %s" % (_cmd_quote(wd), _cmd_quote(wd))
    else:
        mk = "mkdir -p %s" % _sh_quote(d)
    remote_run(cfg, mk, timeout=30)
    body = "\n".join(to_plain(p) for p in items) + "\n"
    try:
        _sshw().write_bytes(cfg, plain, body.encode("utf-8"))
    except Exception:                                  # noqa: BLE001
        # 写不进去就退回内联：命令可能超长，但至少不是静默少提交几个路径
        return list(args) + items, ""
    tmp = from_plain(ctx, plain)
    return list(args) + ["--targets", tmp], tmp


def _read_remote_children(dir_path, exclude_dirs=None, max_children=200) -> dict:
    """远程版的 `read_unversioned_children()`：一层列完，`isDir` 一起带回来。

    一次往返 —— 名字和「是不是目录」必须同一条命令取，分两次就是两倍延迟
    加上"列完又变了"的不一致。
    """
    ctx = remote_ctx(dir_path)
    if not ctx:
        return {"children": [], "hidden": 0,
                "error": "不是注册过的远程工作区：%s" % dir_path}
    cfg = ctx.get("cfg") or {}
    win = _shell_of(cfg)["win"]
    base = to_plain(dir_path)
    if win:
        cmd = ("powershell -NoProfile -Command \""
               "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
               "Get-ChildItem -LiteralPath %s -Force -ErrorAction Stop | "
               "ForEach-Object { $(if ($_.PSIsContainer) {'D|'} else {'F|'}) "
               "+ $_.Name }\"" % _ps_quote(base))
    else:
        cmd = (
            "find %s -mindepth 1 -maxdepth 1 -exec sh -c "
            "'for f; do if [ -d \"$f\" ]; then echo \"D|${f##*/}\"; "
            "else echo \"F|${f##*/}\"; fi; done' _ {} +" % _sh_quote(base))
    rc, out, err = remote_run(cfg, cmd, timeout=60)
    if rc != 0:
        return {"children": [], "hidden": 0,
                "error": (err or out or "").strip()[:500] or "远程列目录失败"}
    exclude = exclude_set(exclude_dirs)
    dirs, files = [], []
    for line in (out or "").splitlines():
        if "|" not in line:
            continue
        kind, name = line.split("|", 1)
        name = name.strip()
        if not name or name.lower() in exclude:
            continue
        d = kind.strip().upper() == "D"
        (dirs if d else files).append({
            "name": name, "path": join_path(dir_path, name), "isDir": d,
            "status": "unversioned", "lazy": d})
    dirs.sort(key=lambda it: natural_key(it["name"]))
    files.sort(key=lambda it: natural_key(it["name"]))
    all_items = dirs + files
    limit = max(1, int(max_children or 200))
    shown = all_items[:limit]
    return {"children": shown, "hidden": max(0, len(all_items) - len(shown)),
            "error": None}


def remove_remote(p) -> bool:
    """删掉一个远程文件（`--targets` / propset 用的临时文件）。失败返回 False，不抛。

    直接复用 `delete_remote`：cmd 那句 `if exist X del /f /q X` 实测返回 0 却
    没删掉文件（`svn:ignore` 的临时文件就这么留在了 `ai_test` 下），而
    `delete_remote` 是删完再用 `Test-Path` 复判一次的写法，靠得住。临时文件
    留着不会被 svn 报错，只会慢慢变成工作副本里的垃圾 —— 这种错最难被发现。
    """
    ok_n, _fails = delete_remote([p], timeout=30)
    return ok_n > 0


#: 一次 `probe_kinds` 的路径条数上限：一条命令里塞 20 条 `Test-Path`，
#: 长度还稳稳在 `REMOTE_CMD_MAX` 之内。
_KIND_CHUNK = 20


def probe_kinds(paths, timeout=DEFAULT_TIMEOUT) -> dict:
    """批量问「存在吗、是文件还是目录」→ `{lower(path): "dir"/"file"/""}`。

    为什么不复用 `probe_remote`：那个函数把「不存在」和「是文件」都记成
    `is_dir=False`（它只回答 `is_dir()` 的布尔问题）。`_pick_existing_roots`
    却必须把「已经被删掉」和「还在、但不是工作副本」分开 —— 前者跳过即可，
    后者要报出来，混在一起就会把好好的副本当垃圾跳过。
    """
    out = {}
    by_ws = {}
    for p in (paths or []):
        s = to_slash(p or "").rstrip("/")
        if not s.startswith(REMOTE_SCHEME):
            continue                                   # 本机路径不归这里管
        ctx = remote_ctx(s)
        if ctx:
            by_ws.setdefault(ctx["ws"], []).append(s)
    for ws, items in by_ws.items():
        ctx = remote_ctx(ws)
        if not ctx:
            continue
        for i in range(0, len(items), _KIND_CHUNK):
            _kind_chunk(ctx, items[i:i + _KIND_CHUNK], out, timeout)
    return out


def _kind_chunk(ctx, chunk, out, timeout=DEFAULT_TIMEOUT) -> None:
    cfg = ctx.get("cfg") or {}
    if _shell_of(cfg)["win"]:
        # 回显序号而不是路径：路径里有空格 / 引号 / 中文时，回显再解析最容易
        # 出错；序号是纯整数，两边按位置对得上就行。
        names = ",".join(_ps_quote(to_plain(s)) for s in chunk)
        cmd = ("powershell -NoProfile -Command \""
               "[Console]::OutputEncoding=[Text.Encoding]::UTF8; $i=0; "
               "foreach ($p in @(%s)) { "
               "if (Test-Path -LiteralPath $p) { "
               "if ((Get-Item -LiteralPath $p -Force).PSIsContainer) "
               "{'D' + $i} else {'F' + $i} } else {'N' + $i}; $i++ }\"" % names)
    else:
        cmd = "\n".join(
            "if [ -d %s ]; then echo D%d; elif [ -e %s ]; then echo F%d; "
            "else echo N%d; fi"
            % (_sh_quote(to_plain(s)), i, _sh_quote(to_plain(s)), i, i)
            for i, s in enumerate(chunk))
    rc, stdout, _err = remote_run(cfg, cmd, timeout=timeout)
    if rc != 0 and not stdout:
        return                                          # 探测失败不写缓存，下次重试
    for line in (stdout or "").splitlines():
        line = line.strip()
        if len(line) < 2 or line[0] not in "DFN":
            continue
        try:
            idx = int(line[1:])
        except ValueError:
            continue
        if 0 <= idx < len(chunk):
            out[lower(chunk[idx])] = {"D": "dir", "F": "file", "N": ""}[line[0]]


def path_kind(p, timeout=DEFAULT_TIMEOUT) -> str:
    """单个路径 → `"dir"` / `"file"` / `""`（不存在）。远程走批量探测那条路。"""
    s = to_slash(p or "").rstrip("/")
    if not s.startswith(REMOTE_SCHEME):
        try:
            if os.path.isdir(p):
                return "dir"
            return "file" if os.path.exists(p) else ""
        except OSError:
            return ""
    return probe_kinds([s], timeout=timeout).get(lower(s), "")


#: 远程单文件读的上限。base64 走 SSH 通道，8MB 原文 → 约 11MB 文本；
#: 再大就不是「看一处改动」该付的成本了，直接报错让用户换个做法。
REMOTE_READ_MAX = 8 * 1024 * 1024


def decode_bytes(raw) -> tuple:
    """字节 → (文本, 编码)。UTF-8 优先，退回 GBK，最后带替换硬解。

    BOM 单独判：不能无脑先试 `utf-8-sig` 再拿同一个编码写回去 —— 没有 BOM 的
    文件也会被 `utf-8-sig` 编码出一颗 BOM 来，等于给文件平白加了三个字节。
    """
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8-sig"
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace"), "utf-8"


def remote_read_text(p, timeout=DEFAULT_TIMEOUT) -> tuple:
    """读远程文件 → (文本, 编码)，契约和 `__init__._read_text_file` 一致。

    必须走 base64 拿**原始字节**：SSH 回来的是文本流，`_decode` 只认 utf-8/gbk，
    一个 GBK 源文件在传输层就已经坏了，之后怎么猜编码都救不回来。
    """
    import base64
    ctx = remote_ctx(p)
    if not ctx:
        raise OSError("不是注册过的远程工作区：%s" % p)
    cfg = ctx.get("cfg") or {}
    plain = to_plain(p)
    if _shell_of(cfg)["win"]:
        cmd = ("powershell -NoProfile -Command \""
               "[Convert]::ToBase64String([IO.File]::ReadAllBytes(%s))\""
               % _ps_quote(plain))
    else:
        cmd = "base64 %s" % _sh_quote(plain)
    rc, stdout, err = remote_run(cfg, cmd, timeout=timeout)
    if rc != 0:
        raise OSError((err or stdout or "").strip()[:500] or "远程读文件失败：%s" % p)
    try:
        raw = base64.b64decode("".join((stdout or "").split()))
    except Exception as e:                             # noqa: BLE001 坏响应要变成可读错误
        raise OSError("远程读文件失败：%s: %s" % (type(e).__name__, e))
    if len(raw) > REMOTE_READ_MAX:
        raise OSError("文件太大（%d 字节），远程暂不支持单块还原" % len(raw))
    return decode_bytes(raw)


#: 一条命令能带的 base64 字符数。`REMOTE_CMD_MAX` 是 7000，减掉 PowerShell
#: 包装的约 200 字符再留余量：4500 个字符 = 3375 字节原文。
_WRITE_CHUNK = 4500


def remote_write_bytes(p, data: bytes, timeout=DEFAULT_TIMEOUT) -> None:
    """把字节写到远程文件：先写同目录临时文件，成功后再覆盖目标。

    保留 `_write_text_file` 的原子语义 —— 写到一半失败，原文件仍是完整的。
    分块是必须的：base64 把体积撑到 4/3，`REMOTE_CMD_MAX` 让一个 5KB 的源文件
    就顶线。这里宁可多发几条命令，也不让「单块还原」对中型文件永久失效；
    真正超大的文件由 `REMOTE_READ_MAX` 在读的那一步就拦掉了。
    """
    import base64
    ctx = remote_ctx(p)
    if not ctx:
        raise OSError("不是注册过的远程工作区：%s" % p)
    cfg = ctx.get("cfg") or {}
    win = _shell_of(cfg)["win"]
    plain = to_plain(p)
    tmp = plain + ".svnrevert.tmp"
    b64 = base64.b64encode(data or b"").decode("ascii")
    chunks = [b64[i:i + _WRITE_CHUNK] for i in range(0, len(b64), _WRITE_CHUNK)] or [""]
    for i, part in enumerate(chunks):
        if win:
            if i == 0:
                cmd = ("powershell -NoProfile -Command \"[IO.File]::WriteAllBytes(%s,"
                       "[Convert]::FromBase64String('%s'))\"" % (_ps_quote(tmp), part))
            else:
                cmd = ("powershell -NoProfile -Command \""
                       "$b=[Convert]::FromBase64String('%s');"
                       "$f=[IO.File]::Open(%s,'Append');"
                       "$f.Write($b,0,$b.Length);$f.Close()\"" % (part, _ps_quote(tmp)))
        else:
            cmd = "printf %%s '%s' | base64 -d %s %s" % (
                part, ">" if i == 0 else ">>", _sh_quote(tmp))
        rc, stdout, err = remote_run(cfg, cmd, timeout=timeout)
        if rc != 0:
            raise OSError((err or stdout or "").strip()[:500]
                          or "远程写文件失败（第 %d/%d 块）：%s"
                             % (i + 1, len(chunks), p))
    if win:
        cmd = ("powershell -NoProfile -Command \"Copy-Item -LiteralPath %s "
               "-Destination %s -Force; Remove-Item -LiteralPath %s -Force\""
               % (_ps_quote(tmp), _ps_quote(plain), _ps_quote(tmp)))
    else:
        cmd = "mv -f %s %s" % (_sh_quote(tmp), _sh_quote(plain))
    rc, stdout, err = remote_run(cfg, cmd, timeout=timeout)
    if rc != 0:
        raise OSError((err or stdout or "").strip()[:500] or "远程替换文件失败：%s" % p)


def remote_write_prop_text(p, text, timeout=DEFAULT_TIMEOUT) -> None:
    """把 svn 属性值写到远程临时文件 —— 给 `propset --file` 读的那种。

    **不能复用 `remote_write_bytes`**：Windows 上的 svn 按系统 ANSI 代码页
    （中文机器是 GBK）去读 `--file`，我们写 UTF-8 进去，它会把字节直接当 GBK
    解释，`测试日志` 就变成 `娴嬭瘯鏃ュ織` 存进仓库属性。实测已经这么坏过一次，
    而且是「看着 propset 成功、值却读不懂」的那种坏。

    POSIX 那边 locale 基本是 UTF-8，原样写即可。属性值通常只有几十字节，
    这里不做分块，超长直接报错（正常 ignore 列表不会到那个量级）。
    """
    import base64
    ctx = remote_ctx(p)
    if not ctx:
        raise OSError("不是注册过的远程工作区：%s" % p)
    cfg = ctx.get("cfg") or {}
    plain = to_plain(p)
    b64 = base64.b64encode((text or "").encode("utf-8")).decode("ascii")
    if len(b64) > _WRITE_CHUNK:
        raise OSError("属性值太长（%d 字节），远程暂不支持" % len(b64))
    if _shell_of(cfg)["win"]:
        cmd = ("powershell -NoProfile -Command \""
               "$t=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('%s'));"
               "$e=[Text.Encoding]::GetEncoding("
               "[Globalization.CultureInfo]::CurrentCulture.TextInfo.ANSICodePage);"
               "[IO.File]::WriteAllBytes(%s,$e.GetBytes($t))\""
               % (b64, _ps_quote(plain)))
    else:
        cmd = "printf %%s '%s' | base64 -d > %s" % (b64, _sh_quote(plain))
    rc, stdout, err = remote_run(cfg, cmd, timeout=timeout)
    if rc != 0:
        raise OSError((err or stdout or "").strip()[:500]
                      or "远程写属性临时文件失败：%s" % p)


def delete_remote(paths, timeout=DEFAULT_TIMEOUT) -> tuple:
    """远程删一批路径 → (成功数, 失败列表)。**删掉就没了，不可恢复。**

    远程没有回收站可言（SSH 那头只是个 shell），只能 `rd /s /q` / `rm -rf`。
    所以调用方必须在返回文案里说清「远程是永久删除」，别照本机「进了回收站」
    的口径去写 —— 否则用户以为还能捡回来，那是这类工具最不该犯的错。

    Windows 这边两条命令都发、最后按「还在不在」判成败：目标是文件时 `rd`
    会失败，是目录时 `del` 会失败，单看某一条的退出码必然误报。
    """
    ok_n, fails = 0, []
    for p in (paths or []):
        ctx = remote_ctx(p)
        if not ctx:
            fails.append("%s：不是注册过的远程工作区" % p)
            continue
        cfg = ctx.get("cfg") or {}
        plain = to_plain(p)
        if _shell_of(cfg)["win"]:
            # 一条 Remove-Item -Recurse 对文件和目录都成立，比 `del` + `rd` 拼两条
            # 干净。注意 PowerShell 删失败时退出码**仍是 0**（错误只进 stderr），
            # 所以成败只能靠删完再 Test-Path 一次来判。
            q = _ps_quote(plain)
            cmd = ("powershell -NoProfile -Command \""
                   "if (Test-Path -LiteralPath %s) { Remove-Item -LiteralPath %s "
                   "-Recurse -Force -ErrorAction SilentlyContinue }; "
                   "if (Test-Path -LiteralPath %s) { exit 1 } else { exit 0 }\""
                   % (q, q, q))
        else:
            cmd = "rm -rf %s" % _sh_quote(plain)
        rc, stdout, err = remote_run(cfg, cmd, timeout=timeout)
        if rc == 0:
            ok_n += 1
        else:
            fails.append("%s：%s" % (p, (err or stdout or "").strip()[:200]))
    return ok_n, fails


def run_svn(svn_path, args, cwd=None, timeout=DEFAULT_TIMEOUT) -> dict:
    """跑一条 svn 命令，收全输出（不抛异常）。

    `cwd` 是 `ssh://…` 时整条命令发到远程（`args` 里的 `ssh://` 参数会被翻成
    远程本机路径，见 `run_svn_remote`）；本机路径照旧走子进程。
    """
    ctx = remote_ctx(cwd) if cwd else None
    if ctx:
        return run_svn_remote(ctx, args, timeout=timeout)
    try:
        p = subprocess.run(
            [svn_path, *[str(a) for a in args]],
            capture_output=True, timeout=timeout, cwd=cwd,
            creationflags=(_plat.no_window()))
    except FileNotFoundError:
        return {"code": 127, "stdout": "", "stderr": "",
                "error": "找不到 svn 可执行文件：%s" % svn_path}
    except subprocess.TimeoutExpired:
        return {"code": 124, "stdout": "", "stderr": "",
                "error": "超时（%ds）" % int(timeout)}
    except OSError as e:
        return {"code": 1, "stdout": "", "stderr": str(e), "error": str(e)}

    return {"code": p.returncode, "stdout": _decode(p.stdout),
            "stderr": _decode(p.stderr), "error": None}


def _decode(raw) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


#: svn 可执行文件的解析结果缓存。`key` 是"配置值"，配置变了才重新探测。
_SVN_BIN = {"key": None, "path": ""}


def svn_candidates(configured="") -> list:
    """候选 svn 路径，按优先级排（纯函数，便于单测）。

    为什么需要这一串：TortoiseSVN 默认**不把 svn.exe 写进 PATH**，
    只写注册表。以前直接调 "svn.exe"，这种机器上就只会得到
    「找不到 svn 命令，请确认已安装并加入 PATH」—— 用户明明装了。
    原版就是按这个顺序降级的（`svn.js` 的 probeSvn）。
    """
    out = []
    c = str(configured or "").strip()
    if c:
        out.append(c)
    if _plat.is_win():
        out += [
            "svn.exe", "svn",
            r"C:\Program Files\TortoiseSVN\bin\svn.exe",
            r"C:\Program Files (x86)\TortoiseSVN\bin\svn.exe",
            r"C:\Program Files\SlikSvn\bin\svn.exe",
            r"C:\Program Files (x86)\SlikSvn\bin\svn.exe",
        ]
        for base in (os.environ.get("ProgramFiles"),
                     os.environ.get("ProgramFiles(x86)")):
            if base:
                out.append(os.path.join(base, "TortoiseSVN", "bin", "svn.exe"))
    else:
        out += ["svn", "/usr/bin/svn", "/usr/local/bin/svn",
                "/opt/homebrew/bin/svn"]
    seen, uniq = set(), []
    for p in out:
        k = p.lower()
        if k in seen:
            continue
        seen.add(k)
        uniq.append(p)
    return uniq


def resolve_svn(configured="") -> str:
    """找一个能用的 svn，返回它的路径（找不到返回 ""）。

    结果按 `configured` 缓存：`_run_svn` 每条命令都要问一次，
    不缓存的话"探测失败的那些候选"会被反复 spawn（每次好几个进程）。
    """
    key = str(configured or "")
    if _SVN_BIN["key"] == key:
        return _SVN_BIN["path"]

    found = ""
    for cand in svn_candidates(key):
        r = run_svn(cand, ["--version", "--quiet"], timeout=8)
        if r["code"] == 0 and (r.get("stdout") or "").strip():
            found = cand
            break
    _SVN_BIN.update({"key": key, "path": found})
    return found


# （`probe_svn` 已删：它跟 `resolve_svn` 做的是同一件事，且全仓库没有调用点。
# 要版本号就 `_run_svn(["--version", "--quiet"])`。）


# ---------------------------------------------------------------------------
# status --xml
# ---------------------------------------------------------------------------

_ATTR_RE = {
    "path": re.compile(r'path="([^"]*)"'),
    "item": re.compile(r'item="([^"]*)"'),
    "props": re.compile(r'props="([^"]*)"'),
    "kind": re.compile(r'kind="([^"]*)"'),
}


def unescape_xml(s) -> str:
    return (str(s)
            .replace("&lt;", "<").replace("&gt;", ">")
            .replace("&quot;", '"').replace("&apos;", "'")
            .replace("&amp;", "&"))


def parse_status_xml(xml) -> list:
    """解析 `svn status --xml` 的输出。

    svn 会把 `<entry` 的属性换行排版，所以**按 `<entry` 分块**后逐块取属性，
    别指望单行正则（原版注释里也强调了这点）。
    """
    out = []
    text = str(xml or "")
    if not text:
        return out
    for block in text.split("<entry")[1:]:
        m = _ATTR_RE["path"].search(block)
        if not m:
            continue
        item = _ATTR_RE["item"].search(block)
        props = _ATTR_RE["props"].search(block)
        kind = _ATTR_RE["kind"].search(block)
        out.append({
            "path": unescape_xml(m.group(1)),
            "status": item.group(1) if item else "none",
            "props": props.group(1) if props else "none",
            "kind": kind.group(1) if kind else "",
        })
    return out


def parse_info_xml(xml) -> dict:
    """解析 `svn info --xml`（纯函数）。

    为什么用 XML 而不是解析文本：文本的字段名/顺序随 svn 版本和语言变，
    XML 是稳定契约。原版也是这个理由。

    返回 `{path, url, relativeUrl, repoRoot, revision, wcRoot}`，
    取不到的字段是空串（比如老 svn 没有 wcroot-abspath）。
    """
    s = str(xml or "")

    def pick(tag):
        m = re.search(r"<" + tag + r"\s*>([\s\S]*?)</" + tag + r">", s)
        return unescape_xml(m.group(1).strip()) if m else ""

    entry = re.search(r"<entry\b[^>]*>", s)
    path = ""
    rev = ""
    if entry:
        pm = re.search(r'\bpath="([^"]*)"', entry.group(0))
        if pm:
            path = unescape_xml(pm.group(1))
        rm = re.search(r'\brevision="(\d+)"', entry.group(0))
        if rm:
            rev = rm.group(1)
    root = re.search(r"<repository\s*>[\s\S]*?<root>([\s\S]*?)</root>", s)
    return {
        "path": path,
        "url": pick("url"),
        "relativeUrl": pick("relative-url"),
        "repoRoot": unescape_xml(root.group(1).strip()) if root else "",
        "revision": rev,
        "wcRoot": pick("wcroot-abspath"),
    }


def status(svn_path, wc_roots, timeout=DEFAULT_TIMEOUT, parallel=4) -> dict:
    """扫**所有**工作副本的本地改动。

    多个根时会**分组并发**跑：`svn status` 是单线程的，56 个副本喂一条命令
    要 2.2 秒；按 4 组并行实测 0.9 秒（条目数完全一致）。这也是"为什么比
    VSCode 扩展里感觉慢"的答案 —— 那边一次刷新只扫一个工作区，这边把整棵
    目录下的 56 个副本都扫了，所以更应该并发。

    `parallel=1` 时退回单进程（根很少时没必要多起进程）。
    """
    roots = [to_slash(r if isinstance(r, str) else (r or {}).get("root"))
             for r in (wc_roots or [])]
    roots = [r for r in roots if r]
    if not roots:
        return {"code": 0, "stdout": "", "stderr": "", "entries": [],
                "error": None}

    n = max(1, min(int(parallel or 1), len(roots)))
    # 跨步切分（i::n）而不是连续切：同一层目录下的副本大小往往相近，连续切
    # 容易一组全是大家伙，谁也快不起来。
    groups = [roots[i::n] for i in range(n)] if n > 1 else [roots]

    # 远程：整条 status 发到远程跑；chunk 里的 `ssh://` 由 `run_svn_remote`
    # 翻成那台机器的本机路径。
    rctx = remote_ctx(roots[0])

    def _one(chunk):
        if rctx:
            return run_svn_remote(
                rctx, ["status", "--xml", "-q", "--non-interactive", *chunk],
                timeout=timeout)
        return run_svn(svn_path,
                       ["status", "--xml", "-q", "--non-interactive", *chunk],
                       timeout=timeout)

    if len(groups) == 1:
        parts = [_one(groups[0])]
    else:
        with ThreadPoolExecutor(max_workers=len(groups)) as pool:
            parts = list(pool.map(_one, groups))

    ok = [p for p in parts if (p.get("code") or 0) == 0]
    stdout = "".join(p.get("stdout") or "" for p in ok)
    stderr = "\n".join((p.get("stderr") or "").strip()
                       for p in parts if (p.get("stderr") or "").strip())
    # 只要有一组跑成功就返回结果（另一组失败的 stderr 一起带上，界面能看见）；
    # 全失败才算整体失败。
    #
    # **但失败的组必须点名**：并发分组是 4 组，一组挂掉就少一整片条目，而外面
    # 看起来仍然是"成功、只有 2 个改动"。实测踩过：AI 拿这个残缺列表去反驳用户
    # 截图里的 4 个 M，坚称"你的 Commit 对话框是过期快照"—— 其实它自己的数据
    # 少了一片。`partial=True` 就是让调用方有资格说"这次结果不全"。
    failed = [r for g, p in zip(groups, parts)
              if (p.get("code") or 0) != 0 for r in g]
    code = 0 if ok else next((p.get("code") or 1 for p in parts), 1)
    out = {"code": code, "stdout": stdout, "stderr": stderr,
           "partial": bool(ok) and bool(failed), "failed_roots": failed,
           "error": None if ok else next((p.get("error") for p in parts if p.get("error")), None)}
    out["entries"] = parse_status_xml(stdout)
    if rctx:
        # 远程 svn 报的是 `D:\workspace\jv\…`。统一翻回 `ssh://` —— 归属判定
        # （`wc_of_path`）、建树（`is_under`）和界面都只认这一种形式；混着两种
        # 路径，树就永远是空的（这轮修的正是这个）。
        for e in out["entries"]:
            e["path"] = from_plain(rctx, e.get("path"))
    return out


def nested_wc_roots(raw, roots, max_probe=50) -> list:
    """从 status 结果里挑出「其实是嵌套工作副本、但副本清单里没有」的目录。

    为什么需要：副本清单（`working_copies.json`）是「扫一次、之后直接读文件」，
    而 `_wc_cache_load` 的失效判据**只有**「旧副本已不存在」——
    **新出现一个副本不会触发重扫**。嵌套副本被删过又恢复之后，它不在 roots 里，
    于是归属算给外层副本，`build_tree` 把它挂成 `unvdir`（界面上一行
    `? config_custom/`）。那行和「真的未纳管目录」长得一模一样，用户照着它点
    「清理未纳管」就会把一整个工作副本删掉 —— 2026-10-14 就是这么删掉
    `ModuleConfig/KT_Base/config_custom` 的。

    svn 对「未纳入版本的目录」**不发 kind="dir"**，所以这里只能问文件系统
    （条目通常几十个，多几次 stat 可以忽略）。`max_probe` 兜异常情况：某个
    外层副本被整个 checkout 成未纳管时条目会成百上千，没必要全探。

    返回 `[{root, name, rel}]`，形状与 `find_working_copies` 一致，
    调用方可以直接 append 进 roots / tree_roots。
    """
    out = []
    seen = {lower((r if isinstance(r, str) else (r or {}).get("root")) or "")
            for r in (roots or [])}
    # 远程：`is_dir / Test-Path` 逐条目往返太贵，一条命令批完（本地是空操作）
    probe_remote([e.get("path") for e in (raw or [])[:max_probe]])
    for e in (raw or []):
        if len(out) >= max_probe:
            break
        if e.get("status") != "unversioned":
            continue
        p = to_slash(e.get("path") or "").rstrip("/")
        if not p or has_svn_meta(p):
            continue
        k = lower(p)
        if k in seen:
            continue
        # 两个条件同时成立才是「副本根」：
        # · 目录本身存在（svn 对未纳管目录不发 kind，只能 stat）
        # · 它下面有 .svn —— 否则就是普通的未纳管目录，
        #   正是原逻辑**该**挂 unvdir 的那种，不能一并当成副本
        if not is_dir(p) or not is_dir(join_path(p, ".svn")):
            continue
        seen.add(k)
        out.append({"root": p, "name": base_name(p), "rel": ""})
    return out


def normalize_entries(raw, roots, show_unversioned=True,
                      show_ignored=False) -> list:
    """过滤 + 归一：只留"要看"的条目，并挂上所属工作副本。"""
    out = []
    # 远程条目要靠 `is_dir` 判 isDir；先批量探一次，别一条目一次 SSH
    probe_remote([e.get("path") for e in (raw or [])])
    for e in (raw or []):
        st = e.get("status")
        prop_change = e.get("props") == "modified"

        if st in ("none", "normal"):
            # item 没动但属性动了 —— 也算一处本地更改（svn status -q 会报出来）
            if not prop_change:
                continue
            st = "modified"

        if st == "ignored" and not show_ignored:
            continue
        if st == "unversioned" and not show_unversioned:
            continue

        wc = wc_of_path(e["path"], roots)
        if not wc:
            continue

        p = to_slash(e["path"])
        if has_svn_meta(p):                      # 嵌套副本里的 .svn 不是"本地更改"
            continue
        if lower(p) == lower(wc):                # 副本根自己不算一处改动
            continue

        out.append({
            "path": p,
            "status": st,
            "kind": e.get("kind") or "",
            # 是不是目录不能只看 XML：svn 对"未纳入版本的目录"不发 kind="dir"，
            # 只能问文件系统（条目通常只有几十个，stat 一次可以忽略）
            "isDir": is_dir(p),
            "propChange": prop_change,
            "wc": wc,
        })
    return out


# ---------------------------------------------------------------------------
# 树构建
# ---------------------------------------------------------------------------

def make_dir_node(name, fs_path, kind, wc) -> dict:
    return {"kind": kind, "name": name, "fsPath": fs_path, "wc": wc,
            "status": None, "propChange": False, "children": [],
            "total": 0, "counts": {}}


def make_file_node(name, fs_path, entry, wc) -> dict:
    return {"kind": "file", "name": name, "fsPath": fs_path, "wc": wc,
            "status": entry.get("status"), "propChange": bool(entry.get("propChange")),
            "isDirEntry": entry.get("kind") == "dir" or bool(entry.get("isDir")),
            "children": [], "total": 0, "counts": {}}


def make_unv_dir_node(name, fs_path, wc) -> dict:
    return {"kind": "unvdir", "name": name, "fsPath": fs_path, "wc": wc,
            "status": "unversioned", "lazy": True, "children": [],
            "total": 0, "counts": {}}


def is_dir_node(n) -> bool:
    return n.get("kind") != "file" or bool(n.get("isDirEntry"))


def _sort_key(node):
    return (0 if is_dir_node(node) else 1, natural_key(node.get("name", "")))


def count_up(node) -> int:
    """递归统计：每个目录节点算出 total、按状态的计数、以及主状态。"""
    counts = {}
    total = 0
    for c in node.get("children") or []:
        total += count_up(c)
        for k, v in (c.get("counts") or {}).items():
            counts[k] = counts.get(k, 0) + v
    if node.get("status"):
        total += 1
        counts[node["status"]] = counts.get(node["status"], 0) + 1
    node["total"] = total
    node["counts"] = counts
    # 目录图标该用哪个状态的颜色：取最要紧的那个（前端直接用，省得自己排 rank）
    node["dominant"] = dominant_status(counts)
    return total


def sort_tree(node) -> None:
    for c in node.get("children") or []:
        sort_tree(c)
    (node.get("children") or []).sort(key=_sort_key)


def build_tree(entries, roots) -> list:
    """把归一后的条目拼成树：**只含有改动的目录**，没改动的一律不出现。"""
    nodes = []
    for wc in (roots or []):
        wc_root = wc if isinstance(wc, str) else (wc or {}).get("root")
        wc_name = base_name(wc_root) if isinstance(wc, str) else (wc or {}).get("name")
        if not wc_root:
            continue
        base0 = to_slash(wc_root).rstrip("/")

        # 归属判断（不能只看 is_under，会造成嵌套副本重复显示）：
        #   · wc == base0      —— 正常情况：条目就属于这棵树
        #   · base0 在 wc 之下 —— 建的是**副本子目录**的树（工作区常是子目录，
        #                       而 wc 是副本根，实测就踩到了这个）
        #   · 嵌套副本（wc 在 base0 之下）不满足上面任一条 → 不会重复挂到父树上
        mine = [e for e in (entries or [])
                if is_under(e["path"], base0) and not has_svn_meta(e["path"])
                and (not e.get("wc") or lower(e["wc"]) == lower(base0)
                     or is_under(base0, e["wc"]))]
        if not mine:
            continue

        # 统一用**条目里的真实大小写**：Windows 上 VS Code 给小写盘符、svn 报大写，
        # 混用会让"根行路径"和"子孙行路径"大小写不一致，提交界面按字符串比路径时就失灵
        base = to_slash(mine[0]["path"])[:len(base0)] or base0

        # 根路径本身就是**一个文件**时（右键单个文件 →「提交」：do_status 把
        # 文件路径当成 tree_roots 交进来，`svn status <文件>` 只回那一条），
        # 不能造成 wc 目录节点 —— 文件不是工作副本根。造成目录的后果是：
        # 下面的骨架循环因为 `rel` 恒为空全部 continue，② 轮又把状态打在
        # 根节点自己身上而 children 永远是空的；前端 collectTargets 对
        # `kind === "wc"` 无条件向下穿透，于是**一个目标都收不到** ——
        # 界面明明显示「已选 1 / 1 项」，点提交却弹「什么都没勾」。
        # 建成 file 节点后它就是普通叶子，计数、勾选、提交参数三者重新对齐。
        self_entry = None
        for e in mine:
            if lower(to_slash(e["path"])) == lower(base):
                self_entry = e
                break
        file_root = (self_entry is not None
                     and not (self_entry.get("isDir")
                              or self_entry.get("kind") == "dir"))
        if file_root:
            root_node = make_file_node(wc_name or base_name(base), base,
                                       self_entry, base)
        else:
            root_node = make_dir_node(wc_name or base_name(base), base, "wc", base)
        # 即便根是文件也要登记进 dir_index：② 轮靠它吸收「这一条就是根」的
        # 命中，否则同一个文件会被再当成 child 挂一次，界面上出现两行。
        dir_index = {lower(base): root_node}

        # ① 先建目录骨架（只建"被改动路径"经过的那些目录）
        for e in mine:
            rel = to_slash(e["path"])[len(base):].lstrip("/")
            if not rel:
                continue
            segs = rel.split("/")
            cur, cur_path = root_node, base
            for seg in segs[:-1]:
                cur_path = join_path(cur_path, seg)
                n = dir_index.get(lower(cur_path))
                if n is None:
                    n = make_dir_node(seg, cur_path, "dir", base)
                    dir_index[lower(cur_path)] = n
                    cur["children"].append(n)
                cur = n

        # ② 再挂条目：路径命中已有目录节点的，就是"这个目录自己被改了"
        for e in mine:
            p = to_slash(e["path"])
            dn = dir_index.get(lower(p))
            if dn is not None:
                dn["status"] = e["status"]
                dn["propChange"] = bool(e.get("propChange"))
                continue

            cut = p.rfind("/")
            parent = dir_index.get(lower(p[:cut] if cut > 0 else base)) or root_node
            name = base_name(p)

            # 未纳入版本的目录：做成**可展开**节点，否则会被当成一个不能展开的"文件"
            if e["status"] == "unversioned" and e.get("isDir"):
                parent["children"].append(make_unv_dir_node(name, p, base))
                continue
            parent["children"].append(make_file_node(name, p, e, base))

        count_up(root_node)
        sort_tree(root_node)
        if root_node["total"] > 0:
            nodes.append(root_node)

    nodes.sort(key=lambda n: natural_key(n.get("name", "")))
    return nodes


def dominant_status(counts) -> str:
    """目录图标取"最要紧"的那个状态（conflicted 最优先）。"""
    best = None
    for k in (counts or {}):
        if best is None or status_meta(k)["rank"] > status_meta(best)["rank"]:
            best = k
    return best or ""


def read_unversioned_children(dir_path, exclude_dirs=None,
                              max_children=200) -> dict:
    """懒展开"未纳入版本"的目录：svn 只报目录本身、不列内容，这里读文件系统补齐。

    只读一层，子目录继续懒展开，不至于一次扫爆。

    返回 `{children, hidden, error}`：
      · `children` 按「目录优先、名字不分大小写」排好，形状同树节点
        `{name, path, isDir, status, lazy}`，界面直接渲染
      · `hidden` 是因为上限没列出来的条数 —— **必须回给界面**。
        静默截断会让人以为那个目录是空的（原版专门插一条「还有 N 项未显示」）。
    """
    if is_remote(dir_path):
        return _read_remote_children(dir_path, exclude_dirs, max_children)
    exclude = exclude_set(exclude_dirs)
    try:
        names = os.listdir(dir_path)
    except OSError as e:
        return {"children": [], "hidden": 0, "error": str(e)}

    dirs, files = [], []
    for name in names:
        if name.lower() in exclude:
            continue
        full = join_path(dir_path, name)
        is_dir_ = is_dir(full)
        (dirs if is_dir_ else files).append({
            "name": name, "path": full, "isDir": is_dir_,
            "status": "unversioned", "lazy": is_dir_})

    dirs.sort(key=lambda it: natural_key(it["name"]))
    files.sort(key=lambda it: natural_key(it["name"]))

    all_items = dirs + files
    limit = max(1, int(max_children or 200))
    shown = all_items[:limit]
    return {"children": shown, "hidden": max(0, len(all_items) - len(shown)),
            "error": None}


# ---------------------------------------------------------------------------
# 提交规划
# ---------------------------------------------------------------------------

def parse_commit_revision(output) -> str:
    """从 `svn commit` 的输出里抠出版本号。"""
    m = re.search(r"Committed revision\s+(\d+)", str(output or ""), re.I)
    return m.group(1) if m else ""


def dedupe_targets(paths) -> list:
    """收敛路径：去重，并去掉「被同批另一个路径包住」的那些（纯函数）。

    `svn commit` 对目录是递归的 —— `modA` 和 `modA/src` 同时传，留 `modA` 一个
    效果完全一样。不收敛的话"全选几十个副本的上百个文件"会把上千条路径塞进
    命令行，Windows 直接顶爆长度上限（CreateProcess 失败，报的还不是 svn 的错）。

    排序按长度升序：短的先入列，后面的才判断得出"已经被覆盖"。
    """
    uniq, seen = [], set()
    for p in (paths or []):
        s = to_slash(p).rstrip("/")
        if not s:
            continue
        k = lower(s)
        if k in seen:
            continue
        seen.add(k)
        uniq.append(s)
    uniq.sort(key=len)
    kept = []
    for p in uniq:
        if any(is_under(p, k) for k in kept):
            continue
        kept.append(p)
    return kept


#: 一条命令行最多带多少字符的路径。Windows 上限约 32k，取保守值。
TARGETS_MAX_CHARS = 6000


def append_targets(args, paths, max_len=TARGETS_MAX_CHARS) -> tuple:
    """把目标路径拼进 svn 参数；太长就落成 `--targets <临时文件>`。

    返回 `(args, 临时文件路径或 "")` —— **临时文件由调用方删**
    （用 try/finally，别在异常路径上留垃圾）。

    为什么要这条：Windows 命令行上限约 32k，55 个副本全选一次提交轻松超，
    超了是 CreateProcess 失败，报错跟 svn 毫无关系，极难查。
    文件按 UTF-8 写（本仓库路径都是 ASCII，等于没有编码歧义）。
    """
    items = [to_slash(p) for p in (paths or []) if p]
    if not items:
        return list(args), ""
    if is_remote(items[0]):
        return _remote_append_targets(args, items, max_len)
    total = sum(len(p) + 1 for p in items)
    if total <= max_len:
        return list(args) + items, ""

    import tempfile
    fd, path = tempfile.mkstemp(prefix="svn-targets-", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(items))
    return list(args) + ["--targets", path], path


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------

def parse_out_of_date_paths(text) -> list:
    """从错误文本里挑出「哪些路径过期了」。

    svn 的说法是：
        svn: E155011: Directory 'D:\\workspace\\demo\\vscode' is out of date
    更新那几个目录就够了，不必全仓 update（55 个副本要几十秒）。
    """
    out = []
    for m in re.finditer(r"'([^']+)'\s+is out of date", str(text or ""), re.I):
        p = to_slash(m.group(1))
        if p and p not in out:
            out.append(p)
    return out


def is_out_of_date(text) -> bool:
    # 错误码跟原版一致：E155011（目录过期）、E160024（资源过期）；
    # 再加一条短语兜底 —— 有些 svn 版本的 message 不带码。
    t = str(text or "")
    return bool(re.search(r"is out of date|out of date; try updating"
                          r"|E155011|E160024|E160028", t, re.I))


#: 「提交清单缺父目录」的原文特征。
#:
#: svn 对这种情况的报错长这样（一条报一对父子）：
#: <pre>
#: svn: E200009: Commit failed (details follow):
#: svn: E200009: 'D:\ws\audio-ai' is not known to exist in the repository
#:               and is not part of the commit, yet its child
#:               'D:\ws\audio-ai\src' is part of the commit
#: </pre>
#:
#: **不是"仓库路径不存在"**：URL 完全没问题，缺的是这次提交清单里的父目录 ——
#: 典型于「新增一个目录，提交时只挑了它下面的子项」。所以不能归到 notfound，
#: 那份 hint 会让人跑去查 URL，方向全错。
RE_MISSING_PARENT = re.compile(
    r"'([^']+)'\s+is not known to exist in the repository"
    r"\s+and is not part of the commit", re.I)


def parse_missing_parents(text) -> list:
    """从 svn 原文里捞出「没进提交清单的父目录」路径（去重、保持顺序）。

    调用方拿它把父目录并回提交目标后**重试一次** —— 这是能自动修掉的一类
    失败，让用户自己去命令行重来一遍没道理。
    """
    out = []
    for m in RE_MISSING_PARENT.finditer(str(text or "")):
        p = (m.group(1) or "").strip()
        if p and not any(lower(p) == lower(x) for x in out):
            out.append(p)
    return out


#: svn 失败的归类表：`(kind, summary, hint, 错误码, 短语)`。
#:
#: **为什么需要它**：以前提交失败一律回 `summary="提交失败"` + `content=<原文>`，
#: 而界面 toast 只显示 summary —— 用户永远只看到四个字，真正的原因
#: （`E175013` 没权限 / `pre-commit hook` 拒绝 / `E160013` 路径不存在）全被吞掉。
#: 归类之后 summary 给得出结论，原文照样原样带回界面。
#:
#: **顺序有讲究**：错误码优先于短语（各版本 svn 的译文不统一，码是稳的），
#: 且 timeout 排第一 —— "超时"这个词会出现在网络类报错里，先认它免得误判。
#: 过期（out of date）不在这张表里：它有独立的下一步（更新并重试），
#: 调用方在 `do_commit` 里先判 `is_out_of_date`。
_ERROR_RULES = [
    ("timeout", "超时（svn 命令没在时限内跑完）",
     "多半是仓库大或网络慢，**不代表这次改动作废**。\n"
     "先去命令行跑一次 `svn status` / `svn log -l 1 <路径>`，"
     "确认到底提交上没有，再决定要不要重试。",
     ("E175002: timed out", "E170013: timed out"),
     ("超时", "timed out", "timeout", "operation timed out")),
    ("cert", "服务器证书校验失败",
     "自签名 / 过期证书会被 svn 直接拒掉。\n"
     "· 命令行对本仓库跑一次 `svn ls <URL>`，看到证书提示时选 p（永久接受）；\n"
     "· 或在 TortoiseSVN 设置里把该服务器加进受信列表。",
     ("E230001", "E175002: certificate"),
     ("certificate", "server certificate verification failed")),
    ("auth", "认证失败（账号或密码不对）",
     "服务器连上了，但没通过认证。\n"
     "· `svn auth` 能列出已缓存的凭据，确认是不是旧密码；\n"
     "· 密码改过 / 账号被锁：先 `svn auth --remove ...` 删掉旧凭据再试；\n"
     "· 在命令行跑一次提交、按提示输一次密码，凭据才会重新缓存 —— "
     "插件里跑的是非交互模式，它不会弹密码框。",
     ("E170001", "E215004", "E175012"),
     ("authorization failed", "authentication failed",
      "could not authenticate", "no more credentials")),
    ("forbidden", "没有提交权限（服务器拒绝）",
     "读得到、写不了 —— 这个路径不对你的账号开放提交。\n"
     "· 找管理员确认账号在该路径上的写权限；\n"
     "· 也确认提交目标是你要提交的那个仓库 / 分支，不是只读的镜像。",
     ("E175013", "E195013", "403 Forbidden"),
     ("forbidden", "access denied", "not authorized")),
    ("hook", "被服务器端 hook 拒绝",
     "服务器上的钩子脚本拦下了这次提交（权限本身没问题）。\n"
     "· 原文里通常有一句人话说明规则（提交说明格式 / 文件类型 / 单文件大小）；\n"
     "· 按那句话改完再提交；看不明白就把原文发给仓库管理员。",
     ("E165001", "E165004", "E165011"),
     ("hook", "pre-commit", "post-commit", "commit blocked")),
    ("locked", "路径被锁（别人或别的进程持有）",
     "· 别人锁的：等他 `svn unlock`，或等锁过期；\n"
     "· 自己误锁的：`svn unlock --force <路径>`；\n"
     "· 本地工作副本被另一个 svn 进程占着：等它跑完再来。",
     ("E155004", "E200033", "E195020"),
     ("is already locked", "working copy locked", "run 'svn cleanup'")),
    # **必须排在 notfound 之前**：这类报错的错误码也是 E200009，而
    # notfound 的码表里有 E200009（`is not under version control` 那种才该归它）。
    # 判定靠短语而不是码，所以 codes 留空、只匹配这句特征话。
    ("parent_missing", "提交清单缺父目录（新增目录要连同父目录一起提交）",
     "服务器要求：提交里出现子项，父目录就必须在同一份提交里。\n"
     "· 直接再提交一次即可 —— 后端会自动把缺的父目录补进清单重试；\n"
     "· 还不行就用顶部「⇧ 提交」整棵目录提交：新增目录在 svn 层面只能"
     "整棵提交，逐个子项挑没有用。",
     (),
     ("is not part of the commit",)),
    ("notfound", "仓库路径不存在",
     "服务器上没有这个路径 —— 多半是本地副本的 URL 指错了，"
     "或者父目录还没先提交（新目录第一次提交得先有父级）。\n"
     "· `svn info` 看 URL 对不对；\n"
     "· `svn info -r HEAD <URL>` 确认远端真有这个目录。",
     ("E160013", "E170000", "E200009", "W170000", "E155007"),
     ("non-existent in revision", "does not exist", "path not found")),
    ("net", "连不上服务器",
     "网络层就没通，跟提交内容无关。\n"
     "· 确认 VPN / 内网通不通：`svn info` 或 `svn ls <URL>` 试一下；\n"
     "· 代理配置（svn 的 servers 文件）有时会把内网地址也代理走。",
     ("E170013", "E731001", "E175002", "E210002"),
     ("unable to connect", "could not resolve hostname",
      "connection refused", "connection timed out",
      "network is unreachable")),
]


def classify_error(text) -> dict:
    """把 svn 的报错文本归成一类 → ``{kind, summary, hint}``。

    <pre>
    svn: E175013: Commit failed (details follow):
    svn: E175013: Access to '/svn/android/trunk/foo' forbidden
    </pre>
    → ``{"kind": "forbidden", "summary": "没有提交权限（服务器拒绝）", ...}``

    认不出来时给 ``kind="unknown"`` + 通用建议 —— **绝不吞原文**，
    调用方始终把 svn 原文原样带回界面。
    """
    t = str(text or "")
    low = t.lower()
    for kind, summary, hint, codes, phrases in _ERROR_RULES:
        for c in codes:
            if c.lower() in low:
                return {"kind": kind, "summary": summary, "hint": hint}
        for p in phrases:
            if p.lower() in low:
                return {"kind": kind, "summary": summary, "hint": hint}
    return {"kind": "unknown", "summary": "svn 报错（未能归类）",
            "hint": "下面这段是 svn 的原话，通常第一行就写了原因。\n"
                    "· 想自己复现：在命令行对这个路径跑一次同样的操作；\n"
                    "· 实在看不懂，把原文发给仓库管理员。"}


#: `svn update` 的条目前缀：一个字母 + 最多两个「字母或空格」，后面必须是空白。
#:
#: **不能只看行首字母**：`Updating 'D:\workspace\modA':`、`At revision 89012.`、
#: `Restored 'x'`、`Summary of conflicts:` 全都以大写字母开头，按首字母统计
#: 会把它们算成 U/A/R，于是每跑一次 update 都凭空多出几条"更新/新增"。
#: 原版就是这条正则（`^([A-Z][A-Z ]{0,2})\s+(\S.*)$`），照抄。
RE_UPDATE_LEVEL = re.compile(r"^([A-Z][A-Z ]{0,2})\s+(\S.*)$")


def parse_update_summary(stdout) -> dict:
    """`svn update` 的输出 → {revision, updated, added, deleted, conflicted,
    merged, other}（计数）。

    <pre>
    Updating 'D:\\workspace\\modA':
    U    src\\a.kt
    A    src\\new.kt
    C    src\\conflict.kt
    Updated to revision 89012.
    </pre>
    """
    text = str(stdout or "")
    out = {"revision": "", "updated": 0, "added": 0, "deleted": 0,
           "conflicted": 0, "merged": 0, "other": 0}

    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        m = re.search(r"(?:Updated to|At) revision\s+(\d+)", s, re.I)
        if m:
            out["revision"] = m.group(1)
            continue
        m = RE_UPDATE_LEVEL.match(s)
        if not m:
            continue
        code = m.group(1).strip().upper()
        if code in ("U", "P"):          # P = patched，效果等同"这份文件被更新了"
            out["updated"] += 1
        elif code == "A":
            out["added"] += 1
        elif code == "D":
            out["deleted"] += 1
        elif code == "C":
            out["conflicted"] += 1
        elif code == "G":
            out["merged"] += 1
        elif code in ("E", "R"):
            out["other"] += 1
    return out


def add_ignore_name(existing, name) -> list:
    """把名字加进 svn:ignore 列表（去重、保持原有顺序）。"""
    out = []
    for line in str(existing or "").splitlines():
        s = line.strip()
        if s and s not in out:
            out.append(s)
    n = str(name or "").strip()
    if n and n not in out:
        out.append(n)
    return out
