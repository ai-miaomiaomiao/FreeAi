"""MCP 客户端（Model Context Protocol，stdio 传输）。

## 为什么要它

插件模型是「一个插件 = 一个 SCHEMA + 一个 run()」（见 agent_plugins.py）。
接一个带 18 个工具的外部服务（Figma、playwright…）就得写 18 个插件、18 份
schema。MCP server 反过来：它自己用 `tools/list` 报出全部工具、用 `tools/call`
执行，客户端只负责搬 JSON。所以这里走**旁路**接入，不动 agent_plugins 的插件模型。

## 怎么配

`.ai/mcp.json`（和 agent_config.json 同级，都在 `web/` 下）：

    {"servers": {"figma": {
        "command": ["npx", "-y", "figma-developer-mcp", "--stdio"],
        "env": {"FIGMA_API_KEY": "figd_xxx"},
        "cwd": "",
        "enabled": true,
        "always": false,
        "timeout": 60,
        "tools": ["get_code", "get_image"]
    }}}

- `command`：argv 数组，`shell=False`（命令来自用户自己写的配置，与 ffmpeg
  插件放开 args 同源取舍，不做白名单）
- `env`：**增量**环境变量，不覆盖继承来的 PATH
- `tools`：可选白名单，只暴露这几个（大 server 动辄 20+ 工具）。
  **没写 / `null` = 全要；`[]` = 一个都不要**（后者配合 `figma` 那种转发插件
  用：能力照样全，但工具表里不占位）
- `always`：true 时这些工具按 ALWAYS_TOOLS 待遇常驻（见 agent_modes.filter_schemas）
- 文件不存在 = 没有 server，静默返回空

## 名字与生命周期

工具名拼成 `mcp_<server>_<tool>`，非 `[A-Za-z0-9_-]` 换成 `_`、截到 64 字符 ——
上游网关对不合规的名字直接 400（见 agent_actions._TOOL_NAME_RE）。

server **惰性启动**（首次取工具表时拉起），进程死了下次自动重启，`atexit` 兜底关掉。
配置按 mtime 自动重读，改了不用重启本进程（`.ai/mcp.json` 不在插件的指纹扫描范围内，
改它本来也不会触发插件重载）。
"""

from __future__ import annotations

import atexit
import collections
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time

#: `src/` 的父目录 = 工程根（web/）
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(ROOT, ".ai", "mcp.json")

#: 握手里报的协议版本。用 2024-11-05：新版实现都向后兼容它。
PROTOCOL = "2024-11-05"

#: 工具名前缀，一眼看出这工具来自 MCP 而不是插件
PREFIX = "mcp_"

#: 单次请求超时（秒），server 配置里的 timeout 可覆盖
DEF_TIMEOUT = 60
#: 启动 + 握手超时（秒）。npx 第一次拉包要几十秒
START_TIMEOUT = 120

#: Windows 上 Popen 不弹黑窗
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")

_lock = threading.RLock()
_servers: dict = {}     # server 名 → _Server
_routes: dict = {}      # 工具名 → (server 名, server 侧原始工具名)
_cfg: dict = {}         # server 名 → 配置
_sig = object()         # 配置文件指纹（哨兵：还没读过）
_keeper = None          # keepalive 守护线程

#: keepalive 巡检间隔（秒）。bridge 挂了在这里被拉起来，插件那边最迟这么久后能连上
KEEP_IDLE = 5.0

atexit.register(lambda: close_all())


class McpError(Exception):
    """server 侧或通信层的问题（直接回给模型看）。"""


# ---------------------------------------------------------------------------
# 单个 server 进程
# ---------------------------------------------------------------------------

class _Server:
    """一个常驻 MCP server 进程：按行 JSON-RPC 收发。

    每个 server 一把 RLock，请求串行化 —— 并行要按 id 分发响应，收益不值。
    """

    def __init__(self, name: str, cfg: dict):
        self.name = name
        self.cfg = cfg or {}
        self.proc = None
        self.inbox = queue.Queue()
        self.raw: list = []     # 握手拿到的全量工具，不受白名单影响
        self.tools: list = []   # 白名单过滤后的可见工具
        self.error = ""
        self.ready = False
        self._id = 0
        self._lock = threading.RLock()
        self._err = collections.deque(maxlen=40)

    # ---- 生命周期 ----
    def ensure(self) -> None:
        """确保进程活着且已握手（幂等）。"""
        with self._lock:
            if self.ready and self.proc is not None and self.proc.poll() is None:
                return
            self._start_locked()

    def close(self) -> None:
        p, self.proc = self.proc, None
        self.raw = []
        self.tools = []
        self.ready = False
        if p is None:
            return
        if p.poll() is not None:
            return
        # 杀整棵树：npx 会派生出 node，只 terminate 外壳等于没停
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=6, check=False,
                               creationflags=_NO_WINDOW)
            else:
                p.kill()
        except Exception:            # noqa: BLE001
            pass
        try:
            p.wait(timeout=3)
        except Exception:            # noqa: BLE001
            pass

    def _start_locked(self) -> None:
        self.close()
        # command 必须是数组；写成字符串（VSCode mcp.json 是这种）时不能直接遍历 —— 那样会
        # 被拆成单个字符，报「找不到文件」还看不出原因。
        raw = self.cfg.get("command") or []
        argv = [raw] if isinstance(raw, str) else [str(x) for x in raw]
        argv = [x for x in argv if str(x).strip()]
        if not argv:
            raise McpError("server %s 没有配 command" % self.name)
        # Windows 上 npx 实际是 npx.CMD，直接 Popen 裸名会 FileNotFoundError
        argv[0] = shutil.which(argv[0]) or argv[0]
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in (self.cfg.get("env") or {}).items()})
        cwd = str(self.cfg.get("cwd") or "").strip() or None
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env=env, cwd=cwd, shell=False,
                creationflags=_NO_WINDOW)
        except OSError as e:
            raise McpError("server %s 起不来：%s（命令：%s）"
                           % (self.name, e, " ".join(argv)))
        self.proc = proc
        self.inbox = queue.Queue()
        threading.Thread(target=self._read_out, args=(proc, self.inbox),
                         daemon=True).start()
        threading.Thread(target=self._read_err, args=(proc,),
                         daemon=True).start()
        self._handshake_locked()

    def _read_out(self, proc, inbox) -> None:
        for line in iter(proc.stdout.readline, b""):
            s = line.decode("utf-8", "replace").strip()
            if not s:
                continue
            try:
                inbox.put(json.loads(s))
            except ValueError:
                continue             # server 打到 stdout 的日志，不是协议消息
        inbox.put(None)              # 哨兵：进程结束

    def _read_err(self, proc) -> None:
        # 必须读走：管道写满后 server 会卡在 write 上，等于卡住整个握手
        for line in iter(proc.stderr.readline, b""):
            s = line.decode("utf-8", "replace").strip()
            if s:
                self._err.append(s)

    def _tail(self) -> str:
        return " | ".join(list(self._err)[-5:]) or "（无输出）"

    # ---- 协议 ----
    def _handshake_locked(self) -> None:
        # 超时取配置里的 timeout（客户端愿意等这个 server 多久），没配才用 START_TIMEOUT。
        # 写死 START_TIMEOUT 的话，一个卡住的 server 会让首次取工具表白等 2 分钟。
        limit = float(self.cfg.get("timeout") or START_TIMEOUT)
        self._request_locked("initialize", {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "web_agent", "version": "1.0"},
        }, timeout=limit)
        self._send_locked({"jsonrpc": "2.0", "method": "notifications/initialized",
                           "params": {}})
        res = self._request_locked("tools/list", {}, timeout=limit) or {}
        self.raw = [t for t in (res.get("tools") or [])
                    if isinstance(t, dict) and t.get("name")]
        self.apply_allow()
        self.ready = True

    def apply_allow(self) -> None:
        """按当前配置的 `tools` 白名单重算可见工具（不需要重启进程）。

        两种写法语义不同，判的是**值是不是 None**而不是真假（`modes/*.json`
        里也是 `"tools": null` 表示不限制）：
        · 没写 `tools` / `"tools": null` → 全量进工具表；
        · `"tools": []` → 一个都不进（靠 `figma` 那种转发插件调全量即可）。

        白名单是**改配置最常见的原因**（加一个工具就动一次）。若在握手时就把
        非白名单工具丢掉，那么改白名单只能靠重启 server —— 而重启等于把
        bridge 一起杀了，Figma 插件那边 1s 后报「已断开，等待重连」，
        而 agent 空闲时没人再拉它起来，看起来就是一直重连。
        """
        if self.cfg.get("tools") is None:
            self.tools = list(self.raw)
            return
        allow = {str(x) for x in (self.cfg.get("tools") or ())}
        self.tools = [t for t in self.raw if str(t["name"]) in allow]

    def _send_locked(self, obj: dict) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            raise McpError("server %s 没在运行（stderr：%s）" % (self.name, self._tail()))
        try:
            proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            proc.stdin.flush()
        except OSError as e:
            raise McpError("server %s 写不进去：%s" % (self.name, e))

    def _request_locked(self, method: str, params: dict, timeout=None):
        self._id += 1
        rid = self._id
        self._send_locked({"jsonrpc": "2.0", "id": rid, "method": method,
                           "params": params or {}})
        limit = float(timeout or self.cfg.get("timeout") or DEF_TIMEOUT)
        deadline = time.time() + limit
        while True:
            left = deadline - time.time()
            if left <= 0:
                self.close()
                raise McpError("server %s 在 %s 秒内没响应 %s，已杀掉（stderr：%s）"
                               % (self.name, int(limit), method, self._tail()))
            try:
                msg = self.inbox.get(timeout=min(left, 0.5))
            except queue.Empty:
                continue
            if msg is None:
                self.close()
                raise McpError("server %s 已退出（stderr：%s）"
                               % (self.name, self._tail()))
            if not isinstance(msg, dict) or msg.get("id") != rid:
                continue             # 通知 / 别人的响应，丢掉
            err = msg.get("error")
            if err:
                msg_ = err.get("message") if isinstance(err, dict) else err
                raise McpError("%s 返回错误：%s" % (method, msg_ or err))
            return msg.get("result")

    def call(self, tool: str, args: dict, timeout=None):
        """调一次 `tools/call`，返回 server 的原始 result。"""
        with self._lock:
            self.ensure()
            return self._request_locked("tools/call",
                                        {"name": tool, "arguments": args or {}},
                                        timeout=timeout)


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def _file_sig():
    try:
        st = os.stat(CONFIG)
    except OSError:
        return None
    return (int(st.st_mtime), st.st_size)


def _parse() -> dict:
    try:
        with open(CONFIG, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    raw = (data or {}).get("servers") if isinstance(data, dict) else None
    out = {}
    for name, cfg in (raw or {}).items():
        if not isinstance(cfg, dict) or not cfg.get("command"):
            continue
        if cfg.get("enabled") is False:
            continue
        out[str(name)] = cfg
    return out


def _cfg_sig(cfg: dict):
    """判断「必须重启进程」的那部分配置。

    `tools` 白名单**不在**里面：它只决定哪些工具可见，握手拿全量后
    用 apply_allow() 重算即可（`_Server.raw` 保留全量）。
    `timeout` 也不在：它只作用于后续请求，不用换进程。
    """
    raw = cfg.get("command") or []
    cmd = [raw] if isinstance(raw, str) else [str(x) for x in raw]
    return (tuple(x for x in cmd if str(x).strip()),
            tuple(sorted((str(k), str(v)) for k, v in (cfg.get("env") or {}).items())),
            str(cfg.get("cwd") or ""))


def _drop_routes(sname: str) -> None:
    """摘掉某个 server 的路由（它的进程要重启了，旧工具名作废）。"""
    with _lock:
        for tname, (s, _t) in list(_routes.items()):
            if s == sname:
                _routes.pop(tname, None)


def _refresh() -> None:
    """配置变了就重读，只重启**启动参数**变了的 server。

    以前的实现是「文件指纹一变就 close_all()」，于是往 `.ai/mcp.json` 的
    白名单里加一个工具就会把 figma bridge 一起杀掉：插件那边 ws 立刻断
    （`figma/plugin/ui.html:344` onclose → `scheduleReconnect` 无上限重试），
    而 agent 空闲时没人再 ensure()，界面上就一直是「已断开，等待重连…」。
    """
    global _sig
    with _lock:
        sig = _file_sig()
        if sig == _sig:
            return
        _sig = sig
        new = _parse()
        for name in list(_servers):
            srv = _servers[name]
            if name not in new:
                _servers.pop(name).close()
                _drop_routes(name)
            elif _cfg_sig(srv.cfg) != _cfg_sig(new[name]):
                _servers.pop(name).close()
                _drop_routes(name)
            else:
                # 同一台进程可以继续用：换配置对象、按新白名单重算工具
                srv.cfg = new[name]
                srv.apply_allow()
        _cfg.clear()
        _cfg.update(new)
    _start_keeper()


def _keep_loop() -> None:
    """常驻巡检：把配了 `keepalive: true` 的 server 拉起来并保持。

    server 原来是**纯惰性**的（只在构建工具表时 ensure）：agent 空闲时进程
    死了没人管，Figma 插件就一直「等待重连」。配了 keepalive 的 server
    才有这条兜底，不配的保持原来的惰性行为。
    """
    while True:
        time.sleep(KEEP_IDLE)
        with _lock:
            todo = [(n, c) for n, c in _cfg.items() if c.get("keepalive")]
            for name, _c in todo:
                if name not in _servers:
                    _servers[name] = _Server(name, _c)
        for name, _c in todo:
            srv = _server(name)
            try:
                srv.ensure()
                # 首次 ensure 只补进程，路由表还得建一次，否则 handles() 认不出这些工具
                with _lock:
                    has = any(s == name for s, _t in _routes.values())
                if not has:
                    with _lock:
                        for t in srv.tools:
                            _routes[tool_name(name, str(t["name"]))] = (name, str(t["name"]))
            except Exception:        # noqa: BLE001  巡检失败下一轮再试，不许杀线程
                pass


def _start_keeper() -> None:
    """有 keepalive server 时确保巡检线程在跑（幂等）。"""
    global _keeper
    with _lock:
        if _keeper is not None and _keeper.is_alive():
            return
        if not any(c.get("keepalive") for c in _cfg.values()):
            return
        _keeper = threading.Thread(target=_keep_loop, name="mcp-keepalive",
                                   daemon=True)
        _keeper.start()


def reload() -> list:
    """强制重启所有 server，返回各 server 的状态。

    这是**唯一**会全杀重来的入口（管理面 `mcp` 工具的 action=reload）。
    平时改配置不用它 —— `_refresh()` 只重启启动参数变了的 server，
    改 `tools` 白名单连进程都不用动。
    """
    global _sig
    with _lock:
        _sig = object()
        close_all()
    _refresh()
    return status()


def servers() -> dict:
    """当前生效的 server 配置（server 名 → 配置）。"""
    _refresh()
    return dict(_cfg)


def _server(name: str) -> _Server:
    with _lock:
        srv = _servers.get(name)
        if srv is None:
            srv = _Server(name, _cfg.get(name) or {})
            _servers[name] = srv
        return srv


def close_all() -> None:
    with _lock:
        for srv in list(_servers.values()):
            srv.close()
        _servers.clear()
        _routes.clear()


# ---------------------------------------------------------------------------
# 工具表
# ---------------------------------------------------------------------------

def tool_name(server: str, tool: str) -> str:
    """MCP 工具名 → 本工程的工具名（`mcp_<server>_<tool>`，符合上游命名规则）。"""
    return _NAME_RE.sub("_", "%s%s_%s" % (PREFIX, server, tool))[:64]


def _schema(name: str, tool: dict) -> dict:
    params = tool.get("inputSchema")
    if not isinstance(params, dict) or not params:
        params = {"type": "object", "properties": {}}
    return {"type": "function", "function": {
        "name": name,
        "description": str(tool.get("description") or tool.get("name") or ""),
        "parameters": params,
    }}


def tool_schemas() -> list:
    """所有启用 server 的工具（OpenAI function 格式）。起不来的 server 跳过并记错误。"""
    _refresh()
    out = []
    for name, cfg in list(_cfg.items()):
        srv = _server(name)
        try:
            srv.ensure()
        except Exception as e:       # noqa: BLE001  一个 server 坏了不影响别的
            srv.error = str(e)
            continue
        srv.error = ""
        for t in srv.tools:
            tname = tool_name(name, str(t["name"]))
            with _lock:
                _routes[tname] = (name, str(t["name"]))
            out.append(_schema(tname, t))
    return out


def always_tool_names() -> set:
    """配置里 `always: true` 的 server 提供的工具名（给 agent_modes 常驻用）。"""
    tool_schemas()
    out = set()
    with _lock:
        routes = dict(_routes)
    for tname, (sname, _t) in routes.items():
        if (_cfg.get(sname) or {}).get("always"):
            out.add(tname)
    return out


def handles(name: str) -> bool:
    """这个名字是不是 MCP 工具。"""
    _refresh()
    with _lock:
        return name in _routes


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------

def _flatten(res: dict) -> tuple:
    """MCP 的 content 数组 → (文本, 是否出错)。"""
    res = res or {}
    parts = []
    for item in res.get("content") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "")
        if kind == "text":
            parts.append(str(item.get("text") or ""))
        elif kind == "image":
            parts.append("[图片 %s，约 %s 字节：MCP 返回的是 base64，"
                         "要看它得先落盘再交给 image 工具]"
                         % (item.get("mimeType") or "image",
                            int(len(str(item.get("data") or "")) * 0.75)))
        else:
            parts.append("[%s] %s" % (kind, json.dumps(item, ensure_ascii=False)[:400]))
    text = "\n".join(p for p in parts if p).strip()
    if not text:
        text = json.dumps(res, ensure_ascii=False)[:4000] or "（MCP 返回空）"
    return text, bool(res.get("isError"))


def call(name: str, args: dict, ctx: dict = None) -> dict:
    """执行一个 MCP 工具，返回 {ok, summary, content}。`ctx` 未用，只为与插件 run 对齐。"""
    _refresh()
    with _lock:
        route = _routes.get(name)
    if not route:
        return {"ok": False, "summary": "未知 MCP 工具 %s" % name,
                "content": ("没有配置提供工具 %s。检查 web/.ai/mcp.json 里的 servers，"
                            "或用 `mcp` 工具 action=list 看各 server 状态。" % name)}
    sname, tname = route
    try:
        res = _server(sname).call(tname, args or {})
    except McpError as e:
        return {"ok": False, "summary": str(e)[:120], "content": "MCP 调用失败：%s" % e}
    except Exception as e:           # noqa: BLE001  插件级异常不许穿透到 agent 循环
        return {"ok": False, "summary": "%s: %s" % (type(e).__name__, e),
                "content": "MCP 调用异常：%s: %s" % (type(e).__name__, e)}
    text, bad = _flatten(res)
    return {"ok": not bad,
            "summary": text[:120].replace("\n", " "),
            "content": text,
            "data": {"server": sname, "tool": tname}}


# ---------------------------------------------------------------------------
# 状态（给管理插件 / 排查用）
# ---------------------------------------------------------------------------

def status() -> list:
    """各 server 的状态：起没起进程、几个工具、错误、命令。"""
    _refresh()
    out = []
    for name, cfg in list(_cfg.items()):
        with _lock:
            srv = _servers.get(name)
        out.append({
            "server": name,
            "running": bool(srv and srv.proc and srv.proc.poll() is None),
            "tools": [tool_name(name, str(t["name"])) for t in (srv.tools if srv else [])],
            "error": (srv.error if srv else ""),
            "command": [str(x) for x in (cfg.get("command") or [])],
            "always": bool(cfg.get("always")),
            "keepalive": bool(cfg.get("keepalive")),
        })
    return out


def raw_tools(name: str) -> list:
    """某个 server 原始 `tools/list` 结果（名字 / 描述 / inputSchema）。

    返回的是 `raw`（握手拿到的全量），**不是** `tools`（白名单过滤后的可见集）：
    `figma` / `mcp` 两个插件靠它做「名字还原、`list`、跨 server 兜底、自动补
    会话参数」，白名单只该管进不进模型工具表，不该管这些。工具表规模由
    `tool_schemas()`（走 `srv.tools`）守。
    """
    _refresh()
    if name not in _cfg:
        raise McpError("没有这个 server：%s（已有：%s）"
                       % (name, "、".join(_cfg) or "无"))
    srv = _server(name)
    srv.ensure()
    return [{"name": t.get("name"),
             "description": t.get("description") or "",
             "inputSchema": t.get("inputSchema") or {}} for t in srv.raw]
