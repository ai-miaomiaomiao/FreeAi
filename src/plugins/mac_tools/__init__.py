"""Mac UI 自动化：把运行服务的这台 Mac 当成"一台设备"来操作。

对标 `win_tools`，只是把 UIA 换成 System Events、SendInput 换成 AppleScript、
Pillow 截图换成 screencapture。模型侧**没有独立工具名**，由 `device` 工具
`serial="mac"` 转发（和 win_tools / ios_tools 同一个形状）。

## 为什么不开新工具，而是塞在 device 后面

模型看到的就是"看 / 点 / 输 / 按 / 截"这五件事，安卓、iOS、Windows、macOS
完全同构。多一个工具名只会让工具表变长、让模型在四张相似的卡里挑错。

## 硬门槛：辅助功能授权

macOS 不授权「辅助功能」就**读不到控件树、发不了键盘事件**（报 -1719）。
这是 TCC 的硬规则，代码绕不过去，只能让用户去系统设置勾一次。没勾的时候
`ui` / `tap` / `text` / `key` 都会返回同一段指引 —— 不是工具坏了。
`screenshot` 不受影响（走 screencapture，权限是「屏幕录制」）。
"""

from __future__ import annotations

import sys

from . import _ax
from . import _macinput
from . import _macshot

NAME = "mac_tools"

DESCRIPTION = ("底层实现：这台 Mac 的控件表（ui，走 System Events）、点按"
               "（tap ref=N，走 AXPress）、输入文字 / 按键、截屏（screencapture）。"
               "模型侧没有独立工具名，由 device 工具 serial=\"mac\" 转发。"
               "硬门槛是「辅助功能」授权，未授权时 ui/tap/text/key 都会返回同一段"
               "去系统设置勾选的指引。")

#: 单次返回的正文上限。跟 win_tools / adb_tools 对齐。
MAX_TEXT = 30000

#: 授权指引：四个动作共用，只在真没权限时出现。
_AUTH_HINT = _ax.explain("-1719 assistive access")


def _clip(text: str, max_chars: int = MAX_TEXT) -> str:
    if len(text) <= max_chars:
        return text
    lines = text.split("\n")
    out, used = [], 0
    for ln in lines:
        if used + len(ln) + 1 > max_chars:
            break
        out.append(ln)
        used += len(ln) + 1
    rest = len(lines) - len(out)
    return "\n".join(out) + ("\n（正文超出上限，还有 %d 行没显示：用 filter 收窄，"
                             "或调小 limit）" % rest if rest > 0 else "")


def _no_auth() -> dict:
    return {"ok": False, "summary": "没有辅助功能权限",
            "content": _AUTH_HINT, "data": {"need_access": True}}


def _app_of(args: dict) -> str:
    """目标进程名。device 侧没有单独的 app 字段，借用 title。"""
    return str(args.get("title") or "").strip()


# ---------------------------------------------------------------------------
# 动作
# ---------------------------------------------------------------------------

def do_ui(args: dict, ctx: dict) -> dict:
    if not _ax.ax_enabled():
        return _no_auth()
    try:
        limit = int(args.get("limit") or 0) or 100
    except (TypeError, ValueError):
        limit = 100
    r = _ax.dump(app=_app_of(args), show_all=bool(args.get("all")),
                 limit=limit)
    if r.get("err"):
        return {"ok": False, "summary": "控件树读取失败",
                "content": r["err"], "data": {"need_access": r.get("need_access")}}
    rows = r["rows"]
    flt = str(args.get("filter") or "").strip()
    if flt:
        low = flt.lower()
        rows = [it for it in rows
                if low in (it.get("name") or "").lower()
                or low in (it.get("value") or "").lower()
                or low in (it.get("role") or "").lower()]
        if not rows:
            return {"ok": False, "summary": "没有匹配的控件",
                    "content": ("%s 里有 %d 个元素，但没有一个含 %r。\n"
                                "去掉 filter 看全表，或者换个词（界面上真实看得到的字）。\n"
                                "（长文本元素的 value 只取前 120 字符：文档 / 网页靠后"
                                "的内容搜不到，那种情况用 action=screenshot 看画面。）"
                                % (r.get("app") or "前台窗口", r.get("total") or 0, flt)),
                    "data": {"app": r.get("app"), "total": r.get("total")}}
    if not rows:
        return {"ok": False, "summary": "没有可列的控件",
                "content": ("%s 里展开出 %d 个元素，但都不可操作（或是纯容器）。\n"
                            "加 all=1 看容器在不在；自绘界面 / 全屏游戏本来就没有控件，"
                            "直接用 action=screenshot 看画面。"
                            % (r.get("app") or "前台窗口", r.get("total") or 0)),
                "data": {"app": r.get("app"), "total": r.get("total")}}

    head = ("屏幕：%s\n元素 %d/%d 个%s（%dms）"
            % (r.get("app") or "?", len(rows), r.get("total") or 0,
               "（已截断）" if r.get("truncated") else "", r.get("ms") or 0))
    lines = []
    for it in rows:
        c = it["center"]
        label = ('"%s"' % it["name"]) if it["name"] else "(无文本)"
        if it.get("value"):
            label += ' = "%s"' % it["value"]
        lines.append("%3d  %-14s %s  @%d,%d  %dx%d%s" % (
            it["ref"], it.get("role_short") or "-", label,
            c[0], c[1], it["size"][0], it["size"][1],
            "  [坐标不可靠]" if it.get("unreliable") else ""))
    body = head + "\n" + "\n".join(lines)
    if r.get("truncated"):
        body += "\n（还有元素没列出来：用 filter=关键词 收窄，或调大 limit）"
    body += ("\n\n点第 %d 个：tap ref=%d（走 AXPress，不移动鼠标）"
             % (rows[0]["ref"], rows[0]["ref"]))
    return {"ok": True, "summary": "控件 %d/%d 个" % (len(rows), r.get("total") or 0),
            "content": _clip(body),
            "data": {"app": r.get("app"), "rows": rows, "total": r.get("total")}}


def do_tap(args: dict, ctx: dict) -> dict:
    ref = args.get("ref")
    try:
        ref = int(ref or 0)
    except (TypeError, ValueError):
        ref = 0
    if not ref:
        return {"ok": False, "summary": "tap 需要 ref",
                "content": ("tap 用 ui 返回的 ref 点。要按坐标点用 action=mouse"
                            "（x / y 屏幕绝对坐标，同样不动鼠标）。")}
    if not _ax.ax_enabled():
        return _no_auth()
    it = _ax.find_ref(ref)
    if not it:
        return {"ok": False, "summary": "ref 已失效",
                "content": "ref=%d 不在最近一次 ui 的结果里。先重跑一次 ui 拿新 ref。" % ref}
    ok, err = _ax.press(it["idx"], _ax.last().get("app") or "")
    if ok:
        return {"ok": True, "summary": "已点击 ref=%d（AXPress）" % ref,
                "content": "", "data": it}
    if it.get("unreliable"):
        # 尺寸是负的 = 它在滚动文档里，AX 给的坐标是文档内坐标，按它点会点到
        # 屏幕外。这种情况下 keystroke 才是正解：它发给前台第一响应者，不用点。
        return {"ok": False, "summary": "这个元素没法按坐标点",
                "content": ("AXPress 走不通（%s），而它的 AX 尺寸是负的"
                            "（滚动文档里的元素，坐标不可信），所以没回落坐标点击。\n"
                            "要往里打字直接用 action=text（文字发给当前前台的"
                            "第一响应者，不用先点）；要看位置用 action=screenshot。"
                            % err),
                "data": it}
    cx, cy = it["center"]
    ok2, err2 = _ax.click_at(cx, cy)
    if ok2:
        return {"ok": True, "summary": "已点击 ref=%d（按坐标）" % ref,
                "content": ("这个控件不支持 AXPress（%s），改成按坐标 %d,%d 点的。"
                            "如果界面没反应，说明它不认合成事件 —— 得用户自己点。"
                            % (err, cx, cy)), "data": it}
    return {"ok": False, "summary": "点不动 ref=%d" % ref,
            "content": ("AXPress 失败：%s\n按坐标点也失败：%s\n"
                        "坐标是 %d,%d。要不要改成 action=mouse 再试一次？" % (err, err2, cx, cy)),
            "data": it}


def do_mouse(args: dict, ctx: dict) -> dict:
    x, y = args.get("x"), args.get("y")
    if x is None or y is None:
        return {"ok": False, "summary": "缺少坐标",
                "content": "mouse 需要 x / y（屏幕绝对像素）。"}
    try:
        x, y = int(x), int(y)
    except (TypeError, ValueError):
        return {"ok": False, "summary": "坐标不是整数",
                "content": "x / y 要给屏幕像素整数。"}
    if not _ax.ax_enabled():
        return _no_auth()
    ok, err = _ax.click_at(x, y)
    if ok:
        return {"ok": True, "summary": "已点击 %d,%d" % (x, y),
                "content": ("这一下是合成事件（AppleScript `click at`），"
                            "全屏游戏 / 部分自绘界面可能不认。")}
    return {"ok": False, "summary": "点击失败", "content": err}


def do_text(args: dict, ctx: dict) -> dict:
    s = args.get("text")
    if s is None:
        return {"ok": False, "summary": "没有内容", "content": "text 参数是空的。"}
    if not _ax.ax_enabled():
        return _no_auth()
    # 先按 ref 点一下把焦点放进去 —— keystroke 只发给当前前台 App 的第一响应者，
    # 不聚焦的话字会落进上一个输入框。给了 title 还要先把那个 App 提到前台。
    note = ""
    app = _app_of(args)
    if app:
        ok, err = _ax.activate(app)
        if not ok:
            note = "\n（把 %r 提到前台失败：%s —— 字可能落到别的前台 App）" % (app, err)
    ref = args.get("ref")
    try:
        ref = int(ref or 0)
    except (TypeError, ValueError):
        ref = 0
    if ref:
        it = _ax.find_ref(ref)
        if it:
            ok, _err = _ax.press(it["idx"], _ax.last().get("app") or "")
            if not ok:
                ok, _err = _ax.click_at(it["center"][0], it["center"][1])
            if not ok:
                note = "\n（先点 ref=%d 失败了，字可能落进别的输入框）" % ref
        else:
            note = "\n（ref=%d 已失效，没有先聚焦）" % ref
    ok, err = _macinput.type_text(str(s))
    if not ok:
        return {"ok": False, "summary": "输入失败", "content": err}
    return {"ok": True, "summary": "已输入 %d 个字符" % len(str(s)),
            "content": ("字是逐字敲给**当前前台 App** 的，会打断用户正在打的字。" + note)}


def do_key(args: dict, ctx: dict) -> dict:
    key = str(args.get("key") or "").strip()
    if not key:
        return {"ok": False, "summary": "缺少 key",
                "content": "key 要按键名给，如 enter / tab / cmd+s / ctrl+shift+z。"}
    if not _ax.ax_enabled():
        return _no_auth()
    app = _app_of(args)
    note = ""
    if app:
        ok, err = _ax.activate(app)
        if not ok:
            note = "\n（把 %r 提到前台失败：%s —— 快捷键可能发给别的前台 App）" % (app, err)
    ok, err = _macinput.press_key(key)
    if not ok:
        return {"ok": False, "summary": "按键失败", "content": err}
    return {"ok": True, "summary": "已按 %s" % key,
            "content": "发给**当前前台 App**（会打断用户）。" + note}


def do_screen_shot(args: dict, ctx: dict) -> dict:
    out_dir = _macshot.shot_dir(ctx)
    if not out_dir:
        return {"ok": False, "summary": "没有工作区",
                "content": "截图要落在工作区里（ctx.ai_dir 为空）。"}
    keep = args.get("keep") or _macshot.DEFAULT_KEEP
    try:
        keep = int(keep)
    except (TypeError, ValueError):
        keep = _macshot.DEFAULT_KEEP
    max_side = 0 if args.get("full") else args.get("max_side")
    if max_side is None:
        max_side = _macshot.DEFAULT_MAX_SIDE
    try:
        max_side = int(max_side)
    except (TypeError, ValueError):
        max_side = _macshot.DEFAULT_MAX_SIDE
    if args.get("hwnd") or args.get("title"):
        # mac 侧没有 hwnd，窗口定位要 AppleScript 反查 bounds，还没实现。
        # 明说而不是静默忽略 —— 不然模型会以为截的是那个窗口。
        note = "\n（mac 侧目前只截主屏，hwnd / title 不支持，要局部就传 x/y 那块）"
    else:
        note = ""
    r = _macshot.grab(out_dir, keep=keep, tag=str(args.get("tag") or ""),
                      max_side=max_side)
    if r.get("err"):
        return {"ok": False, "summary": "截屏失败", "content": r["err"]}
    desc = ("截图已存：%s\n%dx%d" % (r["path"], r["width"], r["height"]))
    if r.get("scaled"):
        desc += ("\n（原画面 %dx%d，已等比缩到长边 %d 省体积；要原分辨率加 full=true）"
                 % (r["orig_width"], r["orig_height"], max(r["width"], r["height"])))
    desc += "\n%d KB。用 image 工具打开这个路径看画面。" % (r.get("bytes", 0) // 1024)
    return {"ok": True, "summary": "截图 %dx%d" % (r["width"], r["height"]),
            "content": desc + note, "data": r}


_ACTIONS = {
    "ui": do_ui,
    "tap": do_tap,
    "mouse": do_mouse,
    "text": do_text,
    "key": do_key,
    "screen_shot": do_screen_shot,
}


def _precheck(action: str, args: dict) -> str:
    if action == "tap" and not args.get("ref"):
        return "tap 需要 ref（ui 返回的）。按坐标点用 action=mouse、给 x / y。"
    if action == "mouse" and (args.get("x") is None or args.get("y") is None):
        return "mouse 需要 x / y（屏幕绝对像素）。"
    if action == "text" and args.get("text") is None:
        return "text 把要输入的内容放在 text 参数里。"
    if action == "key" and not str(args.get("key") or "").strip():
        return "key 要给键名或组合键，如 enter / cmd+s。"
    return ""


def run(args: dict, ctx: dict) -> dict:
    args = args or {}
    ctx = ctx or {}
    if sys.platform != "darwin":
        return {"ok": False, "summary": "只支持 macOS",
                "content": "本插件操作的是运行服务的这台 Mac；当前系统是 %s。"
                           % sys.platform}
    action = str(args.get("action") or "").strip().lower()
    fn = _ACTIONS.get(action)
    if fn is None:
        return {"ok": False, "summary": "不支持的操作：%s" % (action or "（空）"),
                "content": "action 只能是：%s" % "、".join(_ACTIONS)}
    why = _precheck(action, args)
    if why:
        return {"ok": False, "summary": why, "content": why}
    try:
        return fn(args, ctx)
    except Exception as e:                             # noqa: BLE001
        return {"ok": False, "summary": "%s: %s" % (type(e).__name__, e),
                "content": "mac 操作出错：%s: %s" % (type(e).__name__, e)}