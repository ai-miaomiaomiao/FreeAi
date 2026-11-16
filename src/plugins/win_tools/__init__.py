"""电脑 UI 自动化：把这台 Windows 机器当成"一台设备"来操作。

对标 `adb_tools` 那一套（ui 出控件表 → tap 按坐标点 → screen_shot 看画面），
只是对象从 Android 换成 Windows 桌面。工具名 `win`，和 `adb` 平级。

## 为什么单独一个插件，不塞进 adb_tools

`adb_tools` 已经 5000 行、`run` 里所有 action 都默认"有一台设备"（`_NEEDS_DEVICE`
+ `_require_device`）。PC 没有"设备"这个概念 —— 插进去要给每个前置检查加
`if os.name == "nt"` 分支，两条完全不同的语义会缠在同一个函数里。

按名字分插件之后，模型看一眼工具表就知道"操作手机用 adb，操作电脑用 win"。

## 三层注入，从最不打扰用户的开始

1. **UIA pattern**（`tap ref=N`）—— Invoke / Toggle / SetValue，**不移动光标**，
   不抢焦点。窗口可以被别的窗口挡住照样能点。是首选。
2. **PostMessage**（`tap ref=N` 回落到坐标时先试这个）—— 不抢焦点，但只对
   吃 WM_LBUTTONDOWN 的老式控件有效。
3. **SendInput**（`tap x= y=` 明确给定坐标 / ref 用不了时）—— 真的移动鼠标、
   抢焦点。**会打断用户正在做的事**，返回里会明确标出这一条走的哪层。

## 和 handoff 的分工

"采一段时间的过程证据"（人操作、我在旁边记）不是本工具的能力 ——
那是 `handoff` 的 `capture` 参数（它同时记设备界面和电脑前台窗口）。
本工具只负责"现在这一下"：看一眼、点一下、截一张。
"""

from __future__ import annotations

import os
import time

from . import _uia
from . import _wininput
from . import _winshot

NAME = "win_tools"

# 能力声明：内核按能力找提供者（agent_plugins.find_by_cap），改工具名不用动内核。
# 「winui」= 能看 / 操作本机桌面。目前没有内核链路依赖它，先声明着，
# 免得将来又要在内核里写死 has_tool("win")。
TOOL_CAPS = {
    "win": ["winui"],
}

DESCRIPTION = ("操作本机 Windows 桌面：列窗口、dump 控件树、点按钮、输入文字、"
               "滚轮、截屏。对标 adb，只是对象是这台电脑而不是安卓设备。"
               "**看界面优先用 ui**（约 1~2KB），比截图省 100 倍；"
               "**点按钮用 tap ref=N** —— 走 UIA 的 Invoke，不移动你的鼠标。"
               "**按 ref 操作完全不需要窗口在前台**：ui / tap ref / text ref / "
               "screen_shot 都按句柄直接读写，窗口在后台、被别的窗口盖住都行。"
               "只有 tap x= y=（真移光标）/ key / scroll 用系统级 SendInput，"
               "必须窗口在前台，否则打到的是盖在上面的那个窗口 —— 这类回落"
               "返回里会点名实际落到谁身上。"
               "过程证据采集（人操作、我在旁记录）不在这里，用 handoff 的 capture。")

SCHEMA = {
    "type": "function",
    "function": {
        "name": "win",
        "description": DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["windows", "ui", "tap", "text", "key",
                             "scroll", "focus", "screen_shot",
                             "clicktext", "clickid", "batch"],
                    "description": "要做的操作。"
                                   "**windows** 列顶层窗口（hwnd/标题/进程/矩形/是否前台）；"
                                   "**ui** 把窗口的控件树 dump 成一张表"
                                   "（ref/类型/文本/id/中心坐标/可用操作），点之前先用它拿 ref；"
                                   "**tap** 按 ref 或 x,y 点（hold=长按毫秒，double=双击，"
                                   "right=右键）；给 ref 时自动挑最不打搅你的方式"
                                   "（Invoke/Toggle 不移动光标），给 x,y 则是真实鼠标点击；"
                                   "**text** 往当前焦点或 ref 输入文字（ValuePattern 优先，"
                                   "回退逐字 SendInput，中文/emoji 都能发）；"
                                   "**key** 发组合键，如 ctrl+s / alt+tab / enter；"
                                   "**scroll** 滚轮（direction=up/down/left/right，amount=格数）；"
                                   "**focus** 把窗口提到前台；"
                                   "**screen_shot** 截一张图，返回路径后用 image 工具看"
                                   "（不给 hwnd 就截整块虚拟屏，含副屏）；"
                                    "**clicktext** 按文本一次找控件并点击（自动 dump → 查 → "
                                    "ref → 点，比「先 ui 再 tap」省一轮，也不会拿到过期 ref）；"
                                    "**clickid** 同上，按控件 id；"
                                    "**batch** 一次跑多步（见 batch 参数）。",
                },
                "hwnd": {"type": "integer",
                         "description": "目标窗口句柄（windows 返回的 hwnd）。"
                                        "不给就用 title 找，再不给就用前台窗口"},
                "title": {"type": "string",
                          "description": "按标题子串找窗口（忽略大小写），"
                                         "多个命中取最上面那个"},
                "filter": {"type": "string",
                           "description": "ui 用：只列文本 / id 含这个子串的控件"
                                          "（一屏几十个时用它收窄，填界面上真实看得到的字）"},
                "all": {"type": "boolean",
                        "description": "ui 用：连不可操作的容器 / 自绘区域一起列出来，"
                                       "用来判断「某块东西在不在」。"
                                       "判断存在性优先用它 —— 输出约 2KB，比截图省 100 倍"},
                "limit": {"type": "integer",
                          "description": "ui 用：最多列几个控件。默认 400，上限 2000。"
                                         "没列全时表尾会报剩余数"},
                "budget": {"type": "integer",
                           "description": "ui 用：这次 dump 最多花多少毫秒（默认 5000）。"
                                          "控件特别多的窗口（浏览器 / 大型 IDE）调大它，"
                                          "否则表尾控件轮不到"},
                "batch": {"type": "array",
                          "description": "一次做多步（**优先用它**）：每项是一串 "
                                         "`action k=v ...`，如 "
                                         "[\"focus hwnd=123\", \"tap ref=8\", "
                                         "\"clicktext=Plugins\", \"ui filter=plugin\"]。"
                                         "ref 只在同一次 dump 之后有效，跨调用会失效 —— "
                                         "所以「dump → 点」必须串在同一个 batch 里。"
                                         "任何一步失败就停，返回每步结果。",
                          "items": {"type": "string"}},
                "ref": {"type": "integer",
                        "description": "ui 返回的 ref（只在最近几次 dump 内有效）。"
                                       "tap / text / focus 用它定位控件"},
                "x": {"type": "integer",
                      "description": "屏幕坐标 x（虚拟屏绝对像素，多屏可能是负数）"},
                "y": {"type": "integer", "description": "屏幕坐标 y"},
                "hold": {"type": "integer",
                         "description": "tap 用：按住多少毫秒（长按）"},
                "double": {"type": "boolean", "description": "tap 用：双击"},
                "button": {"type": "string", "enum": ["left", "right", "middle"],
                           "description": "tap 用：哪个键，默认 left"},
                "text": {"type": "string", "description": "text 用：要输入的文字"},
                "key": {"type": "string",
                        "description": "key 用：组合键，如 ctrl+s、alt+tab、enter、f5"},
                "direction": {"type": "string",
                              "enum": ["up", "down", "left", "right"],
                              "description": "scroll 用：往哪个方向滚"},
                "amount": {"type": "integer",
                           "description": "scroll 用：滚几格，默认 3（一格=120）"},
                "keep": {"type": "integer",
                         "description": "screen_shot 用：截图最多留几张，默认 20"},
                "tag": {"type": "string",
                        "description": "screen_shot 用：文件名后缀，方便区分（如 before/after）"},
                "full": {"type": "boolean",
                         "description": "screen_shot 用：存原始分辨率，不缩到长边 1920。"
                                        "默认会缩（整屏 4480x1440 缩到 1920x617，"
                                        "体积从 618KB 降到 150KB 量级）—— 只有真要"
                                        "逐像素抠细节时才加它"},
                "max_side": {"type": "integer",
                             "description": "screen_shot 用：自定义长边上限（像素），"
                                            "0 = 不缩。一般不用给，默认 1920 够看"},
            },
            "required": ["action"],
        },
    },
}

#: 走 HTTP 暴露给界面的动作（工具调用不走这里）。
EXPOSE = {
    "windows": "给界面用：列顶层窗口",
    "screen_shot": "给界面用：截一张本机画面",
}

#: 单次返回的正文上限（字符）。和 adb_tools 的 MAX_TEXT 对齐。
#: 早先 8000：400 行控件表（每行约 70 字符）会被腰斩，最后几十行永远看不到。
#: 现在按「行」截断（_clip），不会把一行切成半截。
MAX_TEXT = 30000


# ---------------------------------------------------------------------------
# 窗口解析
# ---------------------------------------------------------------------------

def _target(args: dict) -> dict:
    """按 hwnd / title / 前台 挑窗口。挑不到返回 {}。"""
    hwnd = args.get("hwnd")
    try:
        hwnd = int(hwnd or 0)
    except (TypeError, ValueError):
        hwnd = 0
    w = _uia.pick_window(hwnd=hwnd, title=str(args.get("title") or ""))
    if not w and not hwnd and not str(args.get("title") or "").strip():
        w = _uia.foreground()
    return w


def _win_line(w: dict) -> str:
    r = w.get("rect") or [0, 0, 0, 0]
    return "hwnd=%s  %sx%s@%s,%s  %s%s  %s" % (
        w.get("hwnd"), r[2], r[3], r[0], r[1],
        w.get("proc") or "?", "  [前台]" if w.get("foreground") else "",
        (w.get("title") or "")[:80])


def _activate_window(hwnd: int) -> dict:
    """把窗口带到前台（最小化的先还原）。返回窗口信息，挑不到就是 {}。

    **任何要逐字敲键盘的回落路径都必须先走这里**：SendInput 是系统级输入，
    只打到前台窗口。只 `SetFocus` 控件是不够的 —— 焦点进了控件，但窗口还在
    后台，敲出来的字全落进原来那个前台窗口（微信在副屏后台发消息失败就是这么来的）。
    """
    hwnd = int(hwnd or 0)
    if not hwnd:
        return {}
    win = _uia.pick_window(hwnd=hwnd)
    if not win:
        return {}
    try:
        import win32gui
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, 9)               # SW_RESTORE
        win32gui.SetForegroundWindow(hwnd)
        time.sleep(0.08)
    except Exception:                                  # noqa: BLE001
        pass                                           # 抢不到前台也算"尽力了"，调用方照样能试
    return win


def _window_at(x: int, y: int) -> dict:
    """屏幕上 (x, y) 这一点真正会收到点击的顶层窗口。拿不到返回 {}。

    用来回答"我这一下到底点到谁了"：目标窗口被别的窗口盖住时，
    SendInput 点的是盖上来的那个，不是模型以为的那个。
    """
    try:
        import win32gui
        h = win32gui.WindowFromPoint((int(x), int(y)))
        h = win32gui.GetAncestor(h, 2)                 # GA_ROOT
        return _uia.pick_window(hwnd=int(h)) if h else {}
    except Exception:                                  # noqa: BLE001
        return {}


def _hit_hint(x: int, y: int, expect_hwnd: int = 0) -> str:
    """坐标点击后补一句"实际点到的是哪个窗口"。不需要提醒时返回空串。"""
    w = _window_at(x, y)
    if not w:
        return ""
    if expect_hwnd and int(w.get("hwnd") or 0) == int(expect_hwnd):
        return ""
    return ("\n（屏幕 %d,%d 这一点上盖着的是 hwnd=%s %s —— 真实鼠标点击会落到它身上，"
            "不是你以为的那个窗口。想点后台窗口请用 tap ref=N）"
            % (x, y, w.get("hwnd"), (w.get("title") or "?")[:60]))


def _focus_hint(what: str) -> str:
    """键盘 / 滚轮发给的是前台窗口，返回里点名是哪个，免得模型以为是目标窗口。"""
    w = _uia.foreground()
    if not w:
        return ""
    return ("\n（%s 发给**当前前台窗口**：hwnd=%s %s。要操作别的窗口先 focus 它；"
            "能按控件点的用 tap ref=N，那条路不需要前台）"
            % (what, w.get("hwnd"), (w.get("title") or "?")[:60]))


# ---------------------------------------------------------------------------
# 动作
# ---------------------------------------------------------------------------

def _clip(text: str, max_chars: int = MAX_TEXT) -> str:
    """按**行**截断，不把一行切成半截（截了就明说还剩多少行）。"""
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


def do_windows(args: dict, ctx: dict) -> dict:
    include_hidden = bool(args.get("all"))
    wins = _uia.list_windows(include_hidden=include_hidden, max_n=60)
    if not wins:
        return {"ok": False, "summary": "没有可见窗口（非 Windows？）",
                "content": "本机不是 Windows，或当前没有任何可见窗口。"}
    lines = ["%s" % _win_line(w) for w in wins]
    head = "顶层窗口 %d 个（前台在最前）：" % len(wins)
    return {"ok": True, "summary": "列出 %d 个窗口" % len(wins),
            "content": _clip(head + "\n" + "\n".join(lines)),
            "data": {"windows": wins}}


def do_ui(args: dict, ctx: dict) -> dict:
    w = _target(args)
    if not w:
        return {"ok": False, "summary": "找不到窗口",
                "content": "先用 action=windows 看有哪些窗口，"
                           "再用 hwnd=... 或 title=... 指定一个。"}
    limit = args.get("limit") or 0
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 0
    budget = args.get("budget") or 0
    try:
        budget = int(budget)
    except (TypeError, ValueError):
        budget = 0
    r = _uia.dump(w["hwnd"], contains=str(args.get("filter") or ""),
                  show_all=bool(args.get("all")), limit=limit,
                  budget_ms=budget)
    if r.get("err"):
        return {"ok": False, "summary": "控件树读取失败",
                "content": "%s\n（窗口：%s）" % (r["err"], _win_line(w)),
                "data": {"window": w}}
    rows = r["rows"]
    flt = str(args.get("filter") or "").strip()
    if not rows:
        if flt:
            tip = ("窗口里有 %s 个控件，但没有一个的文本 / id / 输入值含 %r。"
                   "去掉 filter 看全表，或者换个词（界面上真实看得到的字）。"
                   % (r.get("total") or 0, flt))
        else:
            tip = ("这个窗口没有任何可控控件。自绘界面 / 游戏 / 视频区域通常这样 —— "
                   "加 all=1 看容器在不在，或者直接 screen_shot 看画面。"
                   "（tkinter / Qt 这类没有 UIA provider 的界面也是这个表现："
                   "不是工具坏了，是它真的不对外暴露控件。）")
        return {"ok": False, "summary": "没有匹配的控件",
                "content": "%s\n窗口：%s" % (tip, _win_line(w)),
                "data": {"window": w, "total": r.get("total")}}

    head = ("窗口：%s\n控件 %d/%d 个%s（%dms）"
            % (_win_line(w), r["shown"], r["total"],
               "（已截断）" if r.get("truncated") else "", r.get("ms") or 0))
    lines = []
    for it in rows:
        c = it["center"]
        pats = "/".join(it["patterns"])
        label = ('"%s"' % it["name"]) if it["name"] else "(无文本)"
        if it.get("value"):
            label += ' = "%s"' % it["value"]
        lines.append("%3d  %-9s %s%s  @%d,%d  %sx%s  %s%s" % (
            it["ref"], it["type"], label,
            (" #" + it["id"]) if it["id"] else "",
            c[0], c[1], it["size"][0], it["size"][1],
            pats or "-", "  [屏外]" if it.get("offscreen") else ""))
    body = head + "\n" + "\n".join(lines)
    if r.get("truncated"):
        body += ("\n（还有控件没列出来：用 filter=关键词 收窄，"
                 "或调大 limit / budget）")
    return {"ok": True, "summary": "控件 %d/%d 个" % (r["shown"], r["total"]),
            "content": _clip(body),
            "data": {"window": w, "rows": rows, "total": r["total"],
                     "truncated": bool(r.get("truncated")),
                     "ms": r.get("ms")}}


def _tap_by_ref(ref: int, args: dict) -> dict:
    """按 ref 点：先 UIA pattern，再 PostMessage，最后 SendInput。"""
    how = ""
    holder = str(args.get("button") or "left").lower()
    if holder in ("right", "middle"):
        how = "coords"                 # 右键/中键 UIA 没有对应 pattern
    r = _uia.act(ref, how=how)
    if r.get("ok"):
        return {"ok": True, "via": "UIA/" + (r.get("how") or ""),
                "summary": "已点击（UIA %s，没有移动光标）" % r.get("how"),
                "content": ""}
    uia_err = r.get("err") or ""

    # 第二层：PostMessage（不抢焦点）
    rect = _uia.element_rect(ref)
    if not rect.get("ok"):
        return {"ok": False, "via": "", "summary": "ref 已失效",
                "content": "%s\n（%s）先重新跑一次 ui 拿新的 ref。"
                           % (rect.get("err") or "", uia_err)}
    cx, cy = rect["center"]
    # 第二层的目标必须是 **ref 所属窗口**，不是前台窗口 —— 早先这里取的是
    # `_uia.foreground()`，微信在后台时消息就打到用户正在用的那个窗口上了。
    own = _uia.owner_hwnd(ref)
    win = _uia.pick_window(hwnd=own) if own else {}
    if win:
        ok, err = _wininput.post_click(win["hwnd"], cx, cy)
        if ok:
            return {"ok": True, "via": "PostMessage",
                    "summary": "已点击（PostMessage 到 %s，没有移动光标）"
                               % (win.get("title") or "")[:40],
                    "content": "UIA 那条路不通（%s），改走 PostMessage。"
                               "如果界面没反应，说明它不认这条消息 —— "
                               "用 tap x=%d y=%d 走真实鼠标点击。" % (uia_err, cx, cy)}

    # 第三层：SendInput（真动鼠标）
    n = _wininput.click(cx, cy, button=holder,
                        double=bool(args.get("double")),
                        hold=int(args.get("hold") or 0))
    ok = n > 0
    return {"ok": ok, "via": "SendInput",
            "summary": "已点击（SendInput，**移动了鼠标**）" if ok else "点击失败",
            "content": ("" if ok else "SendInput 没有发出事件（权限 / UIPI？）")
                       + "\n★ 这一下是真的移动鼠标点的，坐标 %d,%d。" % (cx, cy)
                       + _hit_hint(cx, cy, own)}


def _tap_by_coords(args: dict) -> dict:
    x = args.get("x")
    y = args.get("y")
    if x is None or y is None:
        return {"ok": False, "summary": "缺少坐标", "content": "tap 需要 ref 或 x/y。"}
    try:
        x, y = int(x), int(y)
    except (TypeError, ValueError):
        return {"ok": False, "summary": "坐标不是整数",
                "content": "x / y 要给屏幕像素整数。"}
    button = str(args.get("button") or "left").lower()
    hold = int(args.get("hold") or 0)
    if hold > 0:
        n = _wininput.click_hold(x, y, hold, button)
    else:
        n = _wininput.click(x, y, button=button,
                            double=bool(args.get("double")))
    ok = n > 0
    return {"ok": ok, "via": "SendInput",
            "summary": "已点击 %d,%d（SendInput）" % (x, y) if ok else "点击失败",
            "content": ("" if ok else "SendInput 没有发出事件（权限 / UIPI？）")
                       + _hit_hint(x, y)}


def do_tap(args: dict, ctx: dict) -> dict:
    ref = args.get("ref")
    try:
        ref = int(ref or 0)
    except (TypeError, ValueError):
        ref = 0
    if ref:
        return _tap_by_ref(ref, args)
    return _tap_by_coords(args)


def do_text(args: dict, ctx: dict) -> dict:
    s = args.get("text")
    if s is None:
        return {"ok": False, "summary": "没有内容", "content": "text 参数是空的。"}
    s = str(s)
    ref = args.get("ref")
    try:
        ref = int(ref or 0)
    except (TypeError, ValueError):
        ref = 0

    if ref:
        r = _uia.act(ref, how="value", value=s)
        if r.get("ok"):
            return {"ok": True, "via": "UIA/SetValue",
                    "summary": "已写入输入框（不碰光标、不按键）",
                    "content": ""}
        # SetValue 不行就回落到逐字敲键盘。SendInput **只发到前台窗口**，
        # 所以先把控件所属窗口激活、再 SetFocus —— 只 SetFocus 的话焦点进了控件，
        # 窗口还在后台，字全打进原来那个前台窗口（实测微信发消息踩过）。
        own = _uia.owner_hwnd(ref)
        win = _activate_window(own)
        tgt = _uia.act(ref, how="focus")
        if not tgt.get("ok"):
            rect = _uia.element_rect(ref)
            if rect.get("ok"):
                _wininput.click(rect["center"][0], rect["center"][1])
                time.sleep(0.05)

    ok, err = _wininput.type_text(s)
    return {"ok": ok, "via": "SendInput",
            "summary": "已逐字输入 %d 个字符" % len(s) if ok else "输入失败",
            "content": err + (_focus_hint("这次逐字输入") if ok else "")}


def do_key(args: dict, ctx: dict) -> dict:
    combo = str(args.get("key") or "").strip()
    if not combo:
        return {"ok": False, "summary": "缺少按键",
                "content": "key 要给组合键，如 ctrl+s。"}
    ok, err = _wininput.key_combo(combo)
    return {"ok": ok, "via": "SendInput",
            "summary": "已发送 %s" % combo if ok else "发送失败",
            "content": err + (_focus_hint("组合键 %s" % combo) if ok else "")}


def do_scroll(args: dict, ctx: dict) -> dict:
    d = str(args.get("direction") or "down").lower()
    try:
        n = int(args.get("amount") or 3)
    except (TypeError, ValueError):
        n = 3
    n = max(1, min(50, abs(n)))
    sign = {"up": 1, "down": -1, "left": 1, "right": -1}.get(d)
    if sign is None:
        return {"ok": False, "summary": "方向不对",
                "content": "direction 只能是 up / down / left / right。"}
    horiz = d in ("left", "right")
    sent = _wininput.wheel(sign * 120 * n, horizontal=horiz)
    ok = sent > 0
    return {"ok": ok, "via": "SendInput",
            "summary": "已滚动 %s %d 格" % (d, n) if ok else "滚动失败",
            "content": ("" if ok else "SendInput 没有发出事件。")
                       + (_focus_hint("滚轮") if ok else "")}


def do_focus(args: dict, ctx: dict) -> dict:
    ref = args.get("ref")
    try:
        ref = int(ref or 0)
    except (TypeError, ValueError):
        ref = 0

    # ref 给了就先把**它所在的窗口**带到前台，再 SetFocus 那个控件。
    # 只 SetFocus 不激活窗口的话，焦点进了控件但窗口在后台 —— 后面 SendInput
    # 敲的字全打在原来那个前台窗口里（实测踩过）。
    if ref:
        rect = _uia.element_rect(ref)
        if not rect.get("ok"):
            return {"ok": False, "summary": "ref 已失效",
                    "content": "%s\n先重新跑一次 ui 拿新的 ref。"
                               % (rect.get("err") or "")}
        hwnd = _uia.owner_hwnd(ref)
        win = _activate_window(hwnd)
        r = _uia.act(ref, how="focus")
        if not r.get("ok"):
            return {"ok": False, "summary": "SetFocus 失败",
                    "content": r.get("err") or ""}
        return {"ok": True, "summary": "已把焦点给控件 %d" % ref,
                "content": ("窗口：%s" % _win_line(win)) if win else "",
                "data": {"window": win, "ref": ref}}

    w = _target(args)
    if not w:
        return {"ok": False, "summary": "找不到窗口",
                "content": "先用 action=windows 看有哪些窗口。"}
    try:
        import win32gui
        # 最小化的窗口要先还原，否则 SetForegroundWindow 只闪任务栏图标
        if win32gui.IsIconic(w["hwnd"]):
            win32gui.ShowWindow(w["hwnd"], 9)          # SW_RESTORE
        win32gui.SetForegroundWindow(w["hwnd"])
        time.sleep(0.08)
        return {"ok": True, "summary": "已切到前台",
                "content": _win_line(w), "data": {"window": w}}
    except Exception as e:                             # noqa: BLE001
        return {"ok": False, "summary": "切前台失败",
                "content": ("%s: %s\n（Windows 只允许**前台进程**或"
                            "刚收到用户输入的进程抢前台。真被拒了，"
                            "让用户点一下那个窗口，或用 tap 直接点它）"
                            % (type(e).__name__, e))}


def do_screen_shot(args: dict, ctx: dict) -> dict:
    out_dir = _winshot.shot_dir(ctx)
    hwnd = 0
    w = {}
    if args.get("hwnd") or str(args.get("title") or "").strip():
        w = _target(args)
        if w:
            hwnd = w["hwnd"]
    keep = args.get("keep") or _winshot.DEFAULT_KEEP
    try:
        keep = int(keep)
    except (TypeError, ValueError):
        keep = _winshot.DEFAULT_KEEP
    # full=1 就是不要缩：长边上限给 0
    max_side = 0 if args.get("full") else args.get("max_side")
    if max_side is None:
        max_side = _winshot.DEFAULT_MAX_SIDE
    try:
        max_side = int(max_side)
    except (TypeError, ValueError):
        max_side = _winshot.DEFAULT_MAX_SIDE
    r = _winshot.grab(out_dir, keep=keep, hwnd=hwnd,
                      tag=str(args.get("tag") or ""), max_side=max_side)
    if r.get("err"):
        return {"ok": False, "summary": "截屏失败", "content": r["err"]}
    box = r.get("box") or (0, 0, 0, 0)
    desc = ("截图已存：%s\n%dx%d，box=%s,%s"
            % (r["path"], r["width"], r["height"], box[0], box[1]))
    if r.get("scaled"):
        desc += ("\n（原画面 %dx%d，已等比缩到长边 %d 省体积；"
                 "真要原分辨率就加 full=1）"
                 % (r["orig_width"], r["orig_height"], max(r["width"], r["height"])))
    desc += "\n格式 %s，%d KB。用 image 工具打开这个路径看画面。" % (
        str(r.get("format") or "png").upper(), r.get("bytes", 0) // 1024)
    if w:
        desc += "\n只截了窗口：%s" % _win_line(w)
    elif not r.get("scaled"):
        desc += ("\n这是整块虚拟屏（多屏横向拼在一起）。只想看某一个程序就给 "
                 "hwnd / title，体积小 5~10 倍也好认位置。")
    return {"ok": True, "summary": "截图 %dx%d" % (r["width"], r["height"]),
            "content": desc, "data": r}


_ACTIONS = {
    "windows": do_windows,
    "ui": do_ui,
    "tap": do_tap,
    "text": do_text,
    "key": do_key,
    "scroll": do_scroll,
    "focus": do_focus,
    "screen_shot": do_screen_shot,
}


def _precheck(action: str, args: dict) -> str:
    """纯参数校验：能在这里判出来的错，别拖到调用 win32 之后。"""
    if action == "tap":
        has_ref = bool(args.get("ref"))
        has_xy = args.get("x") is not None and args.get("y") is not None
        if not has_ref and not has_xy:
            return ("tap 需要 ref（ui 返回的）或 x / y 坐标；"
                    "两者都不给就不知道点哪里。")
    if action == "text" and args.get("text") is None:
        return "text 把要输入的内容放在 text 参数里。"
    if action == "key" and not str(args.get("key") or "").strip():
        return "key 要给组合键，如 ctrl+s。"
    return ""


def run(args: dict, ctx: dict) -> dict:
    args = args or {}
    ctx = ctx or {}
    if not _uia.available():
        return {"ok": False, "summary": "只支持 Windows",
                "content": "本工具操作的是运行服务的这台 Windows 电脑；"
                           "当前系统不是 Windows。"}
    if not _wininput.dpi_aware():
        # 只影响坐标精度，不影响功能，所以只记一笔不报错
        pass
    action = str(args.get("action") or "").strip().lower()
    fn = _ACTIONS.get(action)
    if fn is None:
        return {"ok": False, "summary": "不支持的操作：%s" % action,
                "content": "action 只能是：%s" % "、".join(_ACTIONS)}
    why = _precheck(action, args)
    if why:
        return {"ok": False, "summary": why, "content": why}
    try:
        res = fn(args, ctx)
    except Exception as e:                             # noqa: BLE001
        return {"ok": False, "summary": "%s: %s" % (type(e).__name__, e),
                "content": "win 操作出错：%s: %s" % (type(e).__name__, e)}
    # summary 里带上"走了哪一层注入"：模型下次就知道该不该继续用 ref
    via = res.get("via")
    if via and res.get("ok") and "SendInput" not in str(res.get("summary")):
        res["summary"] = "%s（%s）" % (res.get("summary"), via)
    return res


# ---------------------------------------------------------------------------
# HTTP 暴露（给界面用，签名收 payload）
# ---------------------------------------------------------------------------

def windows(payload: dict) -> dict:
    return run({"action": "windows", "all": bool((payload or {}).get("all"))},
               {"ai_dir": (payload or {}).get("ai_dir") or ""})


def screen_shot(payload: dict) -> dict:
    p = payload or {}
    return run({"action": "screen_shot",
                "hwnd": p.get("hwnd"), "title": p.get("title"),
                "tag": p.get("tag"), "keep": p.get("keep")},
               {"ai_dir": p.get("ai_dir") or ""})
