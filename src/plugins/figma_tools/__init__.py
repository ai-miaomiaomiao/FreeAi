"""Figma 操作插件（工具 `figma`）：一个参数 `args`，解析成"子命令 + 参数"后
原样转给 `.ai/mcp.json` 里的 Figma MCP server。

## 为什么只有一个参数

转发链路上真正认参数的是 MCP server 自己（它的 `tools/list` 每天都在变），
本插件不是那套 schema 的作者。把 server 的工具逐个抄成字段 = 天天跟着它改，
而且抄错一个字段名，错误会发生在 server 侧、报得还很难看。

所以这里只做两件事：**定位 server**（`_pick_server`）和**把一条命令拆成
工具名 + 参数对象**（`_parse`）。语法、例子、错误怎么读全在
`md/Figma插件语法.md`，不在这个 schema 里复述 —— 工具面描述要短。

## 边界

- 超时、命令、环境变量都在 `web/.ai/mcp.json` 里配，本插件不开放第二个入口。
- 不做工具名白名单：server 报上来什么就能调什么，拼错回它的真实清单。
- 不碰 `mcp_client` 的握手与进程管理，出了问题先用 `mcp` 工具 `action=list` 看。
"""

from __future__ import annotations

import json
import os
import re
import time

import mcp_client

NAME = "figma_tools"
DESCRIPTION = "Figma 画布 / 设计稿操作（经 MCP server 转发，单参数 args）"

# ---- 中文原文（原 SCHEMA 描述，改英文前留档）----
# SCHEMA = {
#     "type": "function",
#     "function": {
#         "name": "figma",
#         "description": (
#             "操作 Figma：读设计稿结构树、往画布写 / 改节点、导出图片。"
#             "单个 `args` 参数写「子命令 + 参数」：`list` 看 server 有哪些工具、"
#             "`show <工具名>` 看参数形状、`<工具名> key=value …` 调一次；"
#             "配了多个 server 用 `<server>.<工具名> …`。"
#             "工具名写错会回真实清单。速查见 md/figma速查.md。"
#             "碰 Figma 界面按优先级选一条路，别每级都调：proxy > `device ui` > "
#             "`device tap ref=N` > `image`；都别按坐标点击（会抢鼠标）。"
#         ),
#         "parameters": {
#             "type": "object",
#             "properties": {
#                 "args": {
#                     "type": "string",
#                     "description": (
#                         "**必传**。要执行的子命令，如 `list`、"
#                         "`get_figma_data fileKey=abc nodeId=1:2`、"
#                         "`create_frame {json}`。"
#                     ),
#                 },
#             },
#             "required": ["args"],
#         },
#     },
# }

SCHEMA = {
    "type": "function",
    "function": {
        "name": "figma",
        "description": (
            "Operate Figma: read the design tree, write / change nodes on the canvas, export images. The single `args` param carries \"subcommand + params\" — its shape lives in that parameter. When touching the Figma UI pick one route by priority instead of trying every level: proxy > `device ui` > `device tap ref=N` > `image`; never click by coordinates (it grabs the mouse)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "args": {
                    "type": "string",
                    "description": (
                        "The subcommand to run, e.g. `list`, "
                        "`get_figma_data fileKey=abc nodeId=1:2`, `create_frame {json}`."
                    ),
                },
            },
            "required": ["args"],
        },
    },
}

#: 能力声明：内核按能力找工具，不写死插件名。
TOOL_CAPS = {"figma": ["design"]}

#: 没配 server 时回给模型的原文（比一句"没有 server"有用得多）。
CONFIG_HINT = (
    "还没有配置 Figma MCP server。在 web/.ai/mcp.json 里写：\n"
    '{"servers": {"figma": {"command": ["cmd","/c","npx","-y",'
    '"figma-developer-mcp","--stdio"], "env": {"FIGMA_API_KEY": "<令牌>"},'
    ' "timeout": 120}}}\n'
    "改完调 `mcp` 工具 action=reload 生效。"
)


class _Bad(Exception):
    """参数不合法（直接回给模型，不是内部错误）。"""


#: 允许「位置参数」（裸工具名、不写 `key=value`）的子命令。
_BARE_SUB = ("show", "help")

#: 收位置参数、但要拆成多个字段的子命令（`at <nodeId> [方向] [gap=N]`）。
_POS_SUB = ("at",)

#: `at` 的默认间距和方向全集。
_AT_GAP = 10
_AT_DIRS = ("right", "left", "below", "above")

#: `geom` 默认列多少个节点（插件端 limit 上限 100）。
_GEOM_LIMIT = 50


def _positional(tool: str, rest: str):
    """位置参数：`show <工具名>`、`at <nodeId> [方向] [gap=N]` 这类。

    只对 `_BARE_SUB` / `_POS_SUB` 放开 —— 其它子命令漏写 `=` 仍然报错，
    否则参数名拼错会静默变成 `{name: "..."}`，最难查的那种错。
    """
    low = str(tool or "").lower()
    text = str(rest or "").strip()
    if not text:
        return None
    if low in _BARE_SUB:
        if "=" in text:
            return None
        return {"name": text}
    if low not in _POS_SUB:
        return None
    try:
        tokens = _tokens(text)
    except _Bad:
        return None
    bare, tail = [], []
    for idx, tok in enumerate(tokens):
        if "=" in tok:
            tail = tokens[idx:]
            break
        bare.append(tok)
    if not bare:
        return None                      # 全是 key=value，交给 _kv
    opts = _kv(tail) if tail else {}
    opts["nodeId"] = bare[0]
    if len(bare) > 1 and bare[1]:
        opts["dir"] = bare[1]
    return opts


# ---------------------------------------------------------------------------
# server / 工具定位
# ---------------------------------------------------------------------------

def _split_server(tool: str) -> tuple:
    """把 `<server>.<工具名>` 拆成 `(server, 工具名)`。

    点前必须是一台**已配置**的 server（大小写不敏感），否则原样返回、不当前缀 ——
    工具名里本来就可能有 `figma.get_node` 这种写法，猜错比不猜更糟。
    """
    want = str(tool or "")
    if "." not in want:
        return "", want
    head, _, rest = want.partition(".")
    if not head or not rest:
        return "", want
    low = {n.lower(): n for n in mcp_client.servers()}
    hit = low.get(head.lower())
    if hit:
        return hit, rest
    return "", want


def _pick_server(want: str = "") -> str:
    """挑出要转发的 server。

    `want` 给了就只认它（`_split_server` 拆出来的前缀），
    否则名字含 figma 的那个；只有一个 server 时就用它。
    """
    cfg = mcp_client.servers()
    if not cfg:
        raise _Bad(CONFIG_HINT)
    if want:
        for name in cfg:
            if name.lower() == str(want).lower():
                return name
        raise _Bad("没有这个 server：%s（已配：%s）"
                   % (want, "、".join(cfg)))
    hits = [n for n in cfg if "figma" in n.lower()]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise _Bad("有多个 server 名字含 figma（%s），请用 `<server>.<工具名>`"
                   " 写明走哪台" % "、".join(hits))
    if len(cfg) == 1:
        return next(iter(cfg))
    raise _Bad("配了多个 server（%s）但没有一个名字含 figma，"
               "请用 `<server>.<工具名>` 写明走哪台" % "、".join(cfg))


def _tool_names(server: str) -> list:
    """某个 server 的工具名清单；握手失败就当它没有（兜底路由不该把主路拖挂）。"""
    try:
        return [str(t.get("name") or "") for t in mcp_client.raw_tools(server)]
    except Exception:                # noqa: BLE001  起不来的 server 直接跳过
        return []


def _route(tool: str) -> tuple:
    """决定这次走哪台 server、调哪个工具：`(server, 真实工具名, 是否跨台兜底)`。

    写了 `<server>.<工具名>` 就只走那台（它没有就报错，不偷换）；
    没写前缀且首选 server 上没有这个名字，才挨个问其它 server ——
    这样「读 + 写两个 server」不写前缀也能调，前提是工具名不撞。
    """
    server, name = _split_server(tool)
    explicit = bool(server)
    server = _pick_server(server)
    if name.lower() in ("list", "tools"):
        return server, name, False
    names = _tool_names(server)
    if explicit or name in names or not names:
        return server, name, False
    for other in mcp_client.servers():
        if other == server:
            continue
        if name in _tool_names(other):
            return other, name, True
    return server, name, False



def _real_tool(server: str, want: str) -> str:
    """把模型写的工具名还原成 server 侧原名。

    三种写法都收：server 原名、本工程名 `mcp_<server>_<tool>`、`<server>.<tool>`。
    都不对时回该 server 的真实清单 —— 这才是模型下一步需要的信息。
    """
    names = [str(t.get("name") or "") for t in mcp_client.raw_tools(server)]
    want = str(want or "").strip()
    if want in names:
        return want
    alias = {"%s.%s" % (server, n): n for n in names}
    alias.update({mcp_client.tool_name(server, n): n for n in names})
    if want in alias:
        return alias[want]
    raise _Bad("server %s 没有工具 %s。它有的是：%s"
               % (server, want, "、".join(n for n in names if n) or "（一个都没有）"))


_LIST_DETAIL_MAX = 12    # 工具数超过这个就把每项压成一行


def _list_text(server: str) -> str:
    """`list` 子命令的输出：server 名 + 工具清单（`*` 标必填、`★` 标已进工具表）。

    36 个工具逐个展开参数是 150+ 行，模型一次读不动，所以超过
    `_LIST_DETAIL_MAX` 就压成「名字 + 必填参数 + 描述首句」一行一个。
    """
    rows = mcp_client.raw_tools(server)
    try:
        allow = {str(t.get("name") or "")
                 for t in mcp_client._server(server).tools}
    except Exception:                # noqa: BLE001  拿不到就当白名单为空
        allow = set()
    detail = len(rows) <= _LIST_DETAIL_MAX
    head = "server：%s，共 %d 个工具" % (server, len(rows))
    tip = "（`show <工具名>` 看完整参数）"
    if not detail:
        head += ("（★ = 已进模型工具表，可直接调；其余用 `figma <工具名> ...` 调）"
                 + tip)
    lines = [head]
    for t in rows:
        name = str(t.get("name") or "")
        schema = t.get("inputSchema") or {}
        props = schema.get("properties") or {}
        need = schema.get("required") or ()
        req = [k for k in props if k in set(need)]
        mark = "★" if name in allow else "·"
        desc = str(t.get("description") or "").strip().splitlines()
        first = desc[0][:160] if desc else ""
        if detail:
            lines.append("%s %s" % (mark, name))
            if first:
                lines.append("    %s" % first)
            if props:
                lines.append("    参数：%s" % ", ".join(
                    ("%s*" % k if k in req else k) for k in props))
        else:
            arg = ("（必填 %s）" % ",".join(req)) if req else ""
            lines.append("%s %s%s %s" % (mark, name, arg, first[:60]))
    if detail:
        lines.append(tip)
    return "\n".join(lines)


_SHOW_MAX_PROPS = 40     # 参数行上限
_SHOW_DESC_MAX = 700     # 工具描述截断
_OBJ_KEYS = 8            # 嵌套对象最多展开几个键


def _type_str(spec: dict) -> str:
    """把一个 JSON-Schema 片段压成一行类型说明。

    `list` 只给参数名，形状得靠 `show` —— schema 里的 `anyOf` / `enum` /
    数值范围正是当初「翻源码查参数」的原因，所以这里尽量展开。
    """
    spec = spec or {}
    if "enum" in spec:
        return "enum: %s" % " | ".join(str(x) for x in spec["enum"])
    if "anyOf" in spec:
        return " / ".join(_type_str(x) for x in spec["anyOf"] if isinstance(x, dict))
    if "oneOf" in spec:
        return " / ".join(_type_str(x) for x in spec["oneOf"] if isinstance(x, dict))
    kind = str(spec.get("type") or "any")
    if kind == "object" and spec.get("properties"):
        # 展开一层并带类型：写成 `object{fontSize}` 等于没说，
        # 当初翻源码查的就是这一层（`gradientStops[].color` 要带 a）。
        inner = ["%s:%s" % (k, _type_str(v))
                 for k, v in list(spec["properties"].items())[:_OBJ_KEYS]]
        if len(spec["properties"]) > _OBJ_KEYS:
            inner.append("…/%d" % len(spec["properties"]))
        return "object{%s}" % ",".join(inner)
    if kind == "array":
        return "%s[]" % _type_str(spec.get("items") or {})
    lo, hi = spec.get("minimum"), spec.get("maximum")
    if lo is not None or hi is not None:
        return "%s %s~%s" % (kind, "-∞" if lo is None else lo,
                             "∞" if hi is None else hi)
    if spec.get("maxLength") is not None:
        return "%s(≤%s)" % (kind, spec["maxLength"])
    return kind


def _show_text(server: str, name: str) -> str:
    """`show <工具名>` 的输出：description 全文 + 必填 + 每个参数的用法。

    存在理由是实测代价：写文字渐变时靠读 `tool-registry.js` 源码才弄清
    `gradientStops[].color` 要带 `a`、`gradientTransform` 是什么形状，
    一次花掉三轮。参数形状应该一条命令就查得到。
    """
    real = _real_tool(server, name)
    spec = next((t for t in mcp_client.raw_tools(server)
                 if t.get("name") == real), {})
    schema = spec.get("inputSchema") or {}
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    auto = set(_SESSION_KEYS) | {"operationId"}

    desc = str(spec.get("description") or "").strip()
    if len(desc) > _SHOW_DESC_MAX:
        desc = desc[:_SHOW_DESC_MAX] + "…"

    lines = ["工具：%s（server %s）" % (real, server)]
    if desc:
        lines.append("说明：%s" % desc)
    req = [k for k in props if k in required]
    lines.append("必填：%s" % (", ".join(req) if req else "（无）"))

    order = ([k for k in props if k in required]
             + [k for k in props if k not in required])
    if order:
        lines.append("参数：")
        for key in order[: _SHOW_MAX_PROPS]:
            note = "  ← 自动补" if key in auto else ""
            star = "*" if key in required else " "
            lines.append("  %s %-20s %s%s"
                         % (star, key, _type_str(props.get(key)), note))
        if len(order) > _SHOW_MAX_PROPS:
            lines.append("  …还有 %d 个参数没列（`mcp` 工具 action=tools 看全量）"
                         % (len(order) - _SHOW_MAX_PROPS))
    # 调法行只列**真必填**。`figma_create_node` 的 required 前三个是会话参数，
    # 由 `_fill_session` 自动补，照原样写出来等于教模型填废字段，而唯一真必填的
    # `type` 反倒被 req[:3] 截掉。
    real_need = [k for k in req if k not in auto]
    if real_need:
        lines.append("调法：figma %s %s"
                     % (real, " ".join("%s=…" % k for k in real_need)))
    else:
        lines.append("调法：figma %s（无必填，会话参数自动补）" % real)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 语法解析
# ---------------------------------------------------------------------------

def _tokens(text: str) -> list:
    """按空白切 token，引号里的空白不切（引号保留，交给 `_value` 剥）。"""
    out, buf, quote = [], [], ""
    for ch in text:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
            buf.append(ch)
        elif ch.isspace():
            if buf:
                out.append("".join(buf))
                buf = []
        else:
            buf.append(ch)
    if quote:
        raise _Bad("引号没配对：%s" % text)
    if buf:
        out.append("".join(buf))
    return out


_INT_RE = re.compile(r"-?\d+")
_FLOAT_RE = re.compile(r"-?\d*\.\d+(?:[eE][-+]?\d+)?")


def _value(raw: str):
    """`key=value` 的值：带引号当字符串，其余按字面量推断（与 JSON 同感）。"""
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if raw[:1] in ("[", "{"):
        try:
            return json.loads(raw)
        except ValueError:
            pass                    # 不是 JSON 就当普通字符串
    if _INT_RE.fullmatch(raw):
        return int(raw)
    if _FLOAT_RE.fullmatch(raw):
        return float(raw)
    return raw


def _kv_error(tok: str, last) -> str:
    """`_kv` 遇到没有 `=` 的 token 时的报错文案。

    `last` 是上一个成功解析的 `(key, 原始值文本)`：值里带空格时它会被切成多个
    token，剩下的片段就会走到这里 —— 直接点名"这是上一个参数的值"，并给出能
    照抄的写法，比只说"不是 key=value 形式"少一轮试错。
    """
    if not last:
        return ("参数 %r 不是 key=value 形式（第一个参数就缺 =）"
                "（值里带空格就加双引号，或整段写成 {json}）" % tok)
    key, raw = last
    value = (raw.strip().strip('"').strip("'") + " " + tok).strip()
    quoted = json.dumps(value, ensure_ascii=False)
    return ("参数 %r 不是 key=value 形式；它像是上一个参数 %s 的值的后半段 —— "
            "改成 %s=%s，或整段写成 {\"%s\": %s}"
            % (tok, key, key, quoted, key, quoted))


def _kv(tokens) -> dict:
    """把一组 `key=value` token 解析成参数 dict。"""
    payload = {}
    last = None
    for tok in tokens:
        tok = str(tok).strip()
        if not tok:
            continue
        if "=" not in tok:
            raise _Bad(_kv_error(tok, last))
        key, val = tok.split("=", 1)
        last = (key.strip(), val.strip())
        payload[last[0]] = _value(last[1])
    return payload


def _json_obj(text: str) -> dict:
    """解析整段 `{json}` 形式的参数。"""
    try:
        obj = json.loads(text)
    except ValueError as e:
        raise _Bad("参数 JSON 解析失败：%s" % e)
    if not isinstance(obj, dict):
        raise _Bad("参数 JSON 要写成对象 {..}，收到的是 %s"
                   % type(obj).__name__)
    return obj


def _parse(raw) -> tuple:
    """把 `args` 解析成 `(工具名, 参数 dict)`。"""
    if isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
        # 首元素是纯工具名：其余元素逐个当参数，不拼接 —— 值里的空格原样保留。
        head = items[0].strip() if items else ""
        if len(items) > 1 and head and not re.search(r"\s", head):
            body = [x.strip() for x in items[1:] if x.strip()]
            if not body:
                return head, {}
            if len(body) == 1 and body[0].startswith("{"):
                return head, _json_obj(body[0])
            pos = _positional(head, " ".join(body))
            if pos is not None:
                return head, pos
            return head, _kv(body)
        raw = " ".join(items)        # 整条命令塞进一个元素：照旧按文本切
    text = str(raw or "").strip()
    if not text:
        raise _Bad("args 不能为空：写 `list` 看有哪些工具，"
                   "或 `<工具名> key=value …` 调一次")
    match = re.match(r"(\S+)\s*(.*)", text, re.S)
    tool, rest = match.group(1), match.group(2).strip()
    if not rest:
        return tool, {}
    if rest.startswith("{"):
        return tool, _json_obj(rest)
    pos = _positional(tool, rest)
    if pos is not None:
        return tool, pos
    return tool, _kv(_tokens(rest))


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

# canvas 侧每个「动页面」的工具都必填这四个会话参数，值只能从
# figma_canvas_status 现取（重连就变），模型手填不现实，所以自动补。
_SESSION_KEYS = ("sessionId", "pageId", "pageRevision")

#: 连线不通时的提示。链路任何一段断了，server 都只会回一句误导性的
#: `arguments 缺少 sessionId`，看起来像参数写错 —— 实测踩过，所以这里先拦。
_CONN_HINT = {
    "bridge_down": (
        "Figma 链路没通：MCP server / bridge 没起来。\n"
        "先用 `mcp` 工具 action=list 看 server 起没起来、端口 9753 有没有在听，"
        "再回来重试。"
    ),
    "not_running": (
        "Figma 插件面板没在运行（canvas status: connected=false）。\n"
        "去 Figma 里用 Plugins → Development → figma-canvas-writer 把面板拉起来，"
        "面板显示已连接后再重试。\n"
        "如果 bridge 也没起，先看 `mcp` 工具 action=list。"
    ),
    "not_authorized": (
        "Figma 插件面板在跑但没配对（authorized=false）。\n"
        "面板上会显示配对提示，确认一次即可；面板重开要重走一遍。"
    ),
}


def _num(v) -> str:
    """`123.0` → `123`，`123.5` → `123.5`（坐标基本都是整数，别刷一串 .0）。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if f == int(f):
        return str(int(f))
    return ("%.3f" % f).rstrip("0").rstrip(".")


def _node_geom(server: str, node_id: str) -> dict:
    """取一个节点的 x/y/width/height。

    走 `figma_read_field` 而不是 `figma_query_nodes`：后者按条件扫描，同名节点会撞；
    前者按 id 直取，且每格带 `status`，读不到能当场说清楚是哪一格。
    """
    payload = _fill_session(server, "figma_read_field",
                            {"nodeIds": [node_id],
                             "fields": ["x", "y", "width", "height"]})
    res = mcp_client._server(server).call("figma_read_field", payload)
    text, bad = mcp_client._flatten(res)
    if bad:
        raise _Bad("读节点 %s 失败：%s" % (node_id, text[:300]))
    try:
        data = json.loads(text).get("data") or {}
    except ValueError:
        raise _Bad("读节点 %s 的返回不是 JSON：%s" % (node_id, text[:200]))
    rows = data.get("results") or []
    if not rows:
        raise _Bad("读不到节点 %s（不在当前页面？）" % node_id)
    fields = rows[0].get("fields") or {}
    out = {}
    for key in ("x", "y", "width", "height"):
        cell = fields.get(key) or {}
        if cell.get("status") != "value":
            raise _Bad("节点 %s 的 %s 读不到（status=%s）"
                       % (node_id, key, cell.get("status") or "missing"))
        out[key] = cell.get("value")
    return out


def _at_text(server: str, opts: dict) -> str:
    """`at`：读一个节点的框，算「放它右边 / 左边 / 下面 / 上面」的坐标。

    只回建议、不写画布 —— 写什么还得人来定（字号一变框宽就变）。
    存在理由是实测代价：为把「世界」放到「你好」右边，读了 4 次才心算出 x=210。
    """
    node_id = str(opts.get("nodeId") or "").strip()
    if not node_id or node_id.lower() in _AT_DIRS:
        # `at right` 这种漏写 id 的：方向词会被当成节点 id 传给 server，
        # 报出来是「节点不存在」，看不出真正缺的是 id。
        raise _Bad("`at` 后面要跟节点 id，如 `at 5:3 right gap=10`"
                   "（不知道 id 就先 `geom` 列一下）")
    try:
        gap = float(opts.get("gap", _AT_GAP))
    except (TypeError, ValueError):
        raise _Bad("gap 要给数字，收到 %r" % opts.get("gap"))
    want = str(opts.get("dir") or "").strip().lower()
    if want and want not in _AT_DIRS:
        raise _Bad("方向只能是 %s，收到 %r"
                   % (" / ".join(_AT_DIRS), opts.get("dir")))

    g = _node_geom(server, node_id)
    x, y = float(g["x"]), float(g["y"])
    w, h = float(g["width"]), float(g["height"])
    calc = {
        "right": (x + w + gap, y),
        "left": (x - gap, y),
        "below": (x, y + h + gap),
        "above": (x, y - gap),
    }
    lines = ["源 %s x=%s y=%s w=%s h=%s（gap=%s）"
             % (node_id, _num(x), _num(y), _num(w), _num(h), _num(gap))]
    for name in ([want] if want else list(_AT_DIRS)):
        nx, ny = calc[name]
        lines.append("%-6s → x=%s y=%s" % (name, _num(nx), _num(ny)))
    lines.append("（只给建议，没动画布。间距按「节点框」算，不是字形宽 —— "
                 "显式给了 width 时框里含右侧空白）")
    return "\n".join(lines)


def _geom_text(server: str, opts: dict) -> str:
    """`geom`：把「页面上有什么、各在哪」压成一屏，替代逐个 `read_field`。"""
    raw = opts.get("limit", _GEOM_LIMIT)
    try:
        limit = int(raw)
    except (TypeError, ValueError):
        raise _Bad("limit 要给整数，收到 %r" % raw)
    limit = max(1, min(limit, 100))          # 插件端就限 1~100
    payload = {"projection": ["id", "type", "name", "x", "y",
                              "width", "height"],
               "limit": limit}
    for key in ("type", "nameContains", "exactName"):
        if opts.get(key) is not None:
            payload[key] = opts[key]
    payload = _fill_session(server, "figma_query_nodes", payload)
    res = mcp_client._server(server).call("figma_query_nodes", payload)
    text, bad = mcp_client._flatten(res)
    if bad:
        raise _Bad("查节点失败：%s" % text[:300])
    try:
        data = json.loads(text).get("data") or {}
    except ValueError:
        raise _Bad("查节点的返回不是 JSON：%s" % text[:200])
    nodes = data.get("nodes") or []
    total = data.get("total")
    lines = ["%d / %s 个节点（r = 右边界 = x+width）"
             % (len(nodes), total if total is not None else "?")]
    for n in nodes:
        nx, nw = n.get("x"), n.get("width")
        right = _num(nx) if nx is None or nw is None else _num(
            float(nx) + float(nw))
        lines.append("%-8s %-10s %-22s x=%-7s y=%-7s w=%-7s h=%-7s r=%s"
                     % (str(n.get("id") or ""),
                        str(n.get("type") or ""),
                        str(n.get("name") or "")[:22],
                        _num(nx), _num(n.get("y")),
                        _num(nw), _num(n.get("height")), right))
    if data.get("nextCursor"):
        lines.append("还有更多没列（limit=%d 已满）：用 type= / nameContains= 收窄"
                     % limit)
    return "\n".join(lines)


#: 三条「文案与真实原因不符」的报错 —— server 只透传原文，人不该顺着错文案走。
_SERVER_HINT = (
    (("INVALID_TARGET", "页面上下文"),
     "两种成因：① `create_node` 的 `parentId` 只能给 FRAME，落到页面根要"
     "**整个省略** parentId（传页面 id 仍报这句）；② 真在读页面根节点。"
     "写节点时先按 ① 排除，别去调 getContext。"),
    (("PROP_APPLY_FAILED", "gradientStops"),
     "渐变 stop 的 color 必须带 `a`（alpha）。schema 只写 required r/g/b，"
     "Figma 端会拒，实际要 `{\"r\":1,\"g\":0,\"b\":0,\"a\":1}`。"),
    (("INVALID_PARAM", "operationId"),
     "确认跑的是新版插件：`operationId` 现在由 `_fill_session` 自动发号，"
     "不用手填。仍报这句说明 payload 里带了一个空值 —— 把它删掉重试。"),
)


def _hint_for(text: str) -> str:
    """按 server 原报错的 code + 关键词匹配一条本地提示；没命中回空串。"""
    low = str(text or "")
    for keys, hint in _SERVER_HINT:
        if all(k.lower() in low.lower() for k in keys):
            return "提示：%s" % hint
    return ""


def _canvas_status(server: str) -> dict:
    """取一次 canvas status 的 `data`。

    链路断了就抛 `_Bad`（带 `bridge_down` 提示），不再回 `{}` —— 回空字典时
    上层只能一路放行，最后拿 server 那句「arguments 缺少 sessionId」收场，
    排查方向会被带偏到参数上。
    """
    try:
        st = mcp_client._server(server).call("figma_canvas_status", {})
    except mcp_client.McpError as e:
        raise _Bad("%s\n\nserver 原话：%s" % (_CONN_HINT["bridge_down"], e))
    text, bad = mcp_client._flatten(st)
    if bad:
        raise _Bad("%s\n\nserver 原话：%s" % (
            _CONN_HINT["bridge_down"], str(text)[:300]))
    try:
        return json.loads(text).get("data") or {}
    except ValueError:
        raise _Bad("%s\n\nfigma_canvas_status 回的不是 JSON：%s" % (
            _CONN_HINT["bridge_down"], str(text)[:300]))


def _fill_session(server: str, real: str, payload: dict) -> dict:
    """缺哪个会话参数就用 canvas status 现取的值补上；已给的保留。"""
    if not real.startswith("figma_") or real == "figma_canvas_status":
        return payload
    try:
        spec = next((t for t in mcp_client.raw_tools(server)
                     if t.get("name") == real), {})
    except Exception:                # noqa: BLE001
        return payload
    schema = spec.get("inputSchema") or {}
    required = schema.get("required") or []
    props = schema.get("properties") or {}
    # operationId 是幂等键，每次调用必须唯一 —— 模型填一个固定值会撞车，这里直接发号。
    # 判据是「schema 声明了它」，不是「它在 required 里」：`figma_text_range`
    # 的 required 没有它，但插件端 setStyles 硬要，实测报
    # `INVALID_PARAM: 写入需要 operationId`。
    if "operationId" in props and not payload.get("operationId"):
        payload["operationId"] = "ui-%s-%s" % (
            int(time.time() * 1000), os.getpid())
    need = [k for k in required if k in _SESSION_KEYS]
    if not need or all(k in payload for k in need):
        return payload
    # 不吞异常：链路断了要让 `bridge_down` 直接冒出去。吞掉就会走到 server 那句
    # 「arguments 缺少 sessionId」，模型去改参数 —— 方向完全错。
    data = _canvas_status(server)
    if not data:
        raise _Bad(_CONN_HINT["bridge_down"])
    if data.get("connected") is False:
        raise _Bad(_CONN_HINT["not_running"])
    if data.get("authorized") is False:
        raise _Bad(_CONN_HINT["not_authorized"])
    ctx = data.get("context") or {}
    for k in need:
        if k not in payload and ctx.get(k) is not None:
            payload[k] = ctx[k]
    miss = [k for k in need if k not in payload]
    if miss:
        raise _Bad(
            "画布连上了，但 canvas status 没给 %s（context 里只有 %s）。\n"
            "先 `figma figma_canvas_status` 看一眼 actual context，"
            "必要时在 Figma 里重新拉起面板。"
            % (" / ".join(miss), ", ".join(sorted(ctx)) or "空"))
    return payload


#: 会撞 Figma 侧 `setReactionsAsync` 的工具名（工具名 / batch 里的 command 两种写法）
_REACT_TOOLS = ("figma_set_reactions", "setReactions")


def _fix_one(payload: dict, where: str = "") -> dict:
    """校验 / 补齐一个 setReactions 参数对象。`where` 是报错前缀，用于定位到第几步。

    三处服务端硬要求，都是实测踩出来的。`code.js:4762-4813` 只做浅校验
    （只对 NAVIGATE / SWAP 查 destinationId），真正严格的是 Figma 侧的
    `setReactionsAsync`，它一失败就是三四千字的一长串 anyOf 报错，
    从里面看不出该改哪个字段：

    1. `action.transition` 这个键必须存在，静止态要给 `null` —— 整个省略会失败；
    2. 给对象就得带齐 Figma 侧字段（`easing` 等），schema 里的枚举比运行时少；
    3. `navigation=CHANGE_TO` 也要 `destinationId`，漏了会静默写进一个没目标的跳转。
    """
    if payload.get("action") != "set":
        return payload
    reactions = payload.get("reactions")
    if not isinstance(reactions, list):
        return payload
    fixed = []
    for i, item in enumerate(reactions):
        if not isinstance(item, dict):
            raise _Bad("%sreactions[%d] 要写成 {trigger, action} 对象" % (where, i))
        act = item.get("action")
        if not isinstance(act, dict):
            raise _Bad("%sreactions[%d] 少了 action" % (where, i))
        act = dict(act)
        if act.get("type") == "NODE" and not act.get("destinationId"):
            raise _Bad(
                "%sreactions[%d].action 是 NODE 跳转却没给 destinationId"
                "（navigation=%s 也得给；server 只对 NAVIGATE / SWAP 强校验，"
                "漏了会静默写进一个没目标的跳转）"
                % (where, i, act.get("navigation") or "-"))
        if "transition" not in act:
            act["transition"] = None
        elif act["transition"] is not None:
            trans = act["transition"]
            miss = [k for k in ("type", "easing") if not trans.get(k)]
            if miss:
                raise _Bad(
                    "%sreactions[%d].action.transition 缺 %s。schema 的枚举比 "
                    "Figma 运行时少（运行时还要 direction / matchLayers / easing），"
                    "不做动画就直接 `transition=null`"
                    % (where, i, " / ".join(miss)))
        fixed.append(dict(item, action=act))
    payload["reactions"] = fixed
    if payload.get("prototypeStartNodeId"):
        raise _Bad("%sprototypeStartNodeId 在这台 Figma 上写不了"
                   "（server 回 no setter for property）；把这个参数去掉，"
                   "跳转起点在 Figma 里手点一次即可" % where)
    return payload


def _fix_reactions(payload: dict, real: str = "figma_set_reactions") -> dict:
    """按工具名分派：单独调走 `_fix_one`，`figma_batch` 则逐 step 下沉。

    批量那条必须单独处理：`steps[].params` 在 schema 里是全自由的
    （`tool-registry.js:399`），本地不拦就一路直送，插件端
    `code.js:4895-4916` 才逐 step `validateSchema` —— 报错文案带的是 step
    索引，看不出是哪个工具，正是要靠这里在本地就拦下。
    """
    if real == "figma_set_reactions":
        return _fix_one(payload, "")
    if real != "figma_batch":
        return payload
    steps = payload.get("steps")
    if not isinstance(steps, list):
        return payload
    out = []
    for i, step in enumerate(steps):
        if isinstance(step, dict):
            cmd = str(step.get("command") or "")
            params = step.get("params")
            if cmd in _REACT_TOOLS and isinstance(params, dict):
                step = dict(step, params=_fix_one(dict(params), "steps[%d]." % i))
        out.append(step)
    payload["steps"] = out
    return payload


def run(args: dict, ctx: dict) -> dict:
    """工具入口。`ctx` 只为签名统一，未使用。"""
    args = args or {}
    try:
        tool, payload = _parse(args.get("args"))
        server, want, bounced = _route(tool)
        low = want.lower()
        if low in ("list", "tools"):
            return {"ok": True, "summary": "%s 的工具清单" % server,
                    "content": _list_text(server)}
        if low in _BARE_SUB:
            name = str(payload.get("name") or "").strip()
            if not name:
                raise _Bad("`%s` 后面要跟工具名，如 `%s figma_text_range`"
                           "（不知道有哪些就先 `list`）" % (want, want))
            return {"ok": True, "summary": "%s 的参数" % name,
                    "content": _show_text(server, name)}
        if low == "at":
            return {"ok": True, "summary": "避让坐标建议",
                    "content": _at_text(server, payload)}
        if low == "geom":
            return {"ok": True, "summary": "节点几何一览",
                    "content": _geom_text(server, payload)}
        real = _real_tool(server, want)
        payload = _fill_session(server, real, payload)
        payload = _fix_reactions(payload, real)
        res = mcp_client._server(server).call(real, payload)
        text, bad = mcp_client._flatten(res)
        if bad:
            hint = _hint_for(text)
            if hint:
                text = "%s\n\n%s" % (text, hint)
        if bounced:
            text = "%s\n\n（实际走的是 server %s —— 默认 server 上没有 %s）" % (
                text, server, tool)
        return {"ok": not bad,
                "summary": text[:120].replace("\n", " "),
                "content": text,
                "data": {"server": server, "tool": real, "arguments": payload}}
    except _Bad as e:
        return {"ok": False, "summary": str(e)[:120],
                "content": "figma 参数不合法：%s" % e}
    except mcp_client.McpError as e:
        return {"ok": False, "summary": str(e)[:120],
                "content": "Figma MCP 调用失败：%s\n\n先用 `mcp` 工具 action=list "
                           "看 server 起没起来。" % e}
    except Exception as e:           # noqa: BLE001  插件异常不许穿透到 agent 循环
        name = type(e).__name__
        return {"ok": False, "summary": "%s: %s" % (name, e),
                "content": "figma 抛异常：%s: %s" % (name, e)}
