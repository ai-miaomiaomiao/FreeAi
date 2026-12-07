"""MCP 客户端的管理面（工具 `mcp`）。

日常调用**不经过这个工具**：配置里每个 server 的工具会以 `mcp_<server>_<tool>`
的独立名字直接进工具表（见 src/mcp_client.py）。这里只放排查 / 维护用的四个动作：

  · list   —— 各 server 起没起来、几个工具、报什么错
  · reload —— 重读 `web/.ai/mcp.json` 并重启 server（改了配置又不想重启本进程）
  · tools  —— 某个 server 的原始 tools/list（配上 tools 白名单时用来挑名字）
  · call   —— 手动调一次 `<server>.<tool>`（验证 token / 参数，不必等模型去试）

为什么不把「日常调用」也放这里：那样模型得先知道 server 名和工具名再去拼字符串，
MCP 报上来的 schema 就用不上了（参数只能靠猜），等于把手写插件的麻烦又做了一遍。
"""

from __future__ import annotations

import mcp_client

NAME = "mcp_tools"
DESCRIPTION = "MCP 客户端：查看 / 重载 / 调试外部 MCP server"

# ---- 中文原文（原 SCHEMA 描述，改英文前留档）----
# SCHEMA = {
#     "type": "function",
#     "function": {
#         "name": "mcp",
#         "description": (
#             "MCP（Model Context Protocol）客户端的管理工具。"
#             "各 server 的工具已经以 `mcp_<server>_<tool>` 的名字**直接进工具表**，"
#             "平时不用调这个；这里只管配置与排查。"
#             "action=list 看每个 server 起没起来 / 几个工具 / 报什么错；"
#             "action=reload 改完 web/.ai/mcp.json 后重载（会重启所有 server 进程）；"
#             "action=tools 看某个 server 原始工具清单（用来挑 tools 白名单）；"
#             "action=call 手动调一次 <server>.<tool>，验证 token / 参数。"
#         ),
#         "parameters": {
#             "type": "object",
#             "properties": {
#                 "action": {
#                     "type": "string",
#                     "enum": ["list", "reload", "tools", "call"],
#                     "description": "list=状态；reload=重载配置；tools=原始工具清单；call=手动调一次。",
#                 },
#                 "server": {
#                     "type": "string",
#                     "description": "server 名（`.ai/mcp.json` 的 servers 键）。action=tools / call 时必填。",
#                 },
#                 "tool": {
#                     "type": "string",
#                     "description": "server 侧的**原始**工具名（不是 mcp_ 前缀那个）。action=call 时必填。",
#                 },
#                 "arguments": {
#                     "type": "object",
#                     "description": "透传给该工具的 JSON 参数对象，原样转发。action=call 时用。",
#                 },
#             },
#             "required": ["action"],
#         },
#     },
# }

SCHEMA = {
    "type": "function",
    "function": {
        "name": "mcp",
        "description": (
            "Management tool for the MCP (Model Context Protocol) client. Each server's tools already enter the tool table **directly** as `mcp_<server>_<tool>`, so you don't normally call this; it is only for configuration and troubleshooting — the actions (list / reload / tools / call) are described in the action param."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "reload", "tools", "call"],
                    "description": "list=status; reload=reload config; tools=raw tool list; call=call once "
                                   "by hand.",
                },
                "server": {
                    "type": "string",
                    "description": "Server name (a servers key in `.ai/mcp.json`). Required for "
                                   "action=tools / call.",
                },
                "tool": {
                    "type": "string",
                    "description": "The server's **raw** tool name (not the mcp_-prefixed one). Required "
                                   "for action=call.",
                },
                "arguments": {
                    "type": "object",
                    "description": "JSON argument object passed through to that tool verbatim. Used with "
                                   "action=call.",
                },
            },
            "required": ["action", "server", "tool", "arguments"],
        },
    },
}

TOOL_CAPS = {"mcp": ["mcp"]}


def _status_text() -> str:
    rows = mcp_client.status()
    if not rows:
        return ("还没有配置任何 MCP server。在 web/.ai/mcp.json 里写：\n"
                '{"servers": {"名字": {"command": ["npx","-y","某个-mcp-server","--stdio"],'
                ' "env": {"TOKEN": "..."}}}}')
    lines = []
    for r in rows:
        lines.append("· %s  %s%s" % (
            r["server"],
            "运行中" if r["running"] else "未启动",
            "（always）" if r["always"] else ""))
        lines.append("    命令：%s" % " ".join(r["command"]))
        lines.append("    工具：%d 个%s" % (len(r["tools"]),
                                          ("  " + ", ".join(r["tools"]))
                                          if r["tools"] else ""))
        if r["error"]:
            lines.append("    错误：%s" % r["error"])
    return "\n".join(lines)


_TOOLS_DETAIL_MAX = 12   # 工具数超过这个就只列名字


def run(args: dict, ctx: dict) -> dict:
    args = args or {}
    action = str(args.get("action") or "list").strip().lower()
    try:
        if action == "list":
            # 先摸一遍工具表：这一步会尝试拉起没起的 server，把失败原因记进
            # srv.error —— 否则 status() 只显示「未启动」，看不出是 token 没了
            # 还是命令写错了。
            mcp_client.tool_schemas()
            rows = mcp_client.status()
            return {"ok": True, "summary": "%d 个 MCP server" % len(rows),
                    "content": _status_text()}
        if action == "reload":
            rows = mcp_client.reload()
            return {"ok": True, "summary": "重载完成，%d 个 server" % len(rows),
                    "content": "已重读 web/.ai/mcp.json 并重启 server。\n\n"
                               + _status_text()}
        if action == "tools":
            name = str(args.get("server") or "").strip()
            if not name:
                return {"ok": False, "summary": "缺少 server 参数",
                        "content": "action=tools 要指定 server（.ai/mcp.json 里的键名）。\n\n"
                                   + _status_text()}
            rows = mcp_client.raw_tools(name)
            detail = len(rows) <= _TOOLS_DETAIL_MAX
            head = "%s 共 %d 个工具" % (name, len(rows))
            if not detail:
                head += ("（工具多，只列名字；要看某个工具的完整参数用 "
                         "`figma <工具名>` 或直接调）")
            lines = [head + "："]
            for t in rows:
                tname = t["name"]
                if not detail:
                    lines.append("· %s（本工程名 %s）" % (
                        tname, mcp_client.tool_name(name, tname)))
                    continue
                props = ((t["inputSchema"] or {}).get("properties") or {})
                lines.append("· %s（本工程工具名 %s）" % (
                    tname, mcp_client.tool_name(name, tname)))
                lines.append("    %s" % (t["description"] or "（无描述）"))
                if props:
                    lines.append("    参数：%s" % ", ".join(props))
            return {"ok": True, "summary": "%s 有 %d 个工具" % (name, len(rows)),
                    "content": "\n".join(lines)}
        if action == "call":
            name = str(args.get("server") or "").strip()
            tool = str(args.get("tool") or "").strip()
            if not name or not tool:
                return {"ok": False, "summary": "缺少 server / tool 参数",
                        "content": "action=call 要同时给 server 和 tool（server 侧的原始工具名）。"}
            payload = args.get("arguments") or {}
            if not isinstance(payload, dict):
                return {"ok": False, "summary": "arguments 必须是对象",
                        "content": "arguments 要写成 JSON 对象，收到的是 %s"
                                   % type(payload).__name__}
            res = mcp_client._server(name).call(tool, payload)
            text, bad = mcp_client._flatten(res)
            return {"ok": not bad, "summary": text[:120].replace("\n", " "),
                    "content": text}
        return {"ok": False, "summary": "未知 action：%s" % action,
                "content": "action 只能是 list / reload / tools / call。"}
    except Exception as e:           # noqa: BLE001  插件异常不许穿透到 agent 循环
        return {"ok": False, "summary": "%s: %s" % (type(e).__name__, e),
                "content": "mcp 工具执行失败：%s: %s" % (type(e).__name__, e)}


def debug_status(payload: dict) -> dict:
    """给 `/api/plugin/mcp_tools/status` 用的只读快照。"""
    return {"servers": mcp_client.status(),
            "config": str(mcp_client.CONFIG)}


EXPOSE = {"status": debug_status}
