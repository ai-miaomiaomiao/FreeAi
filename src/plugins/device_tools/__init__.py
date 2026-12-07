"""设备工具插件（门面）。

模型侧一个工具 `device`，只管四件「三端都成立」的事：看控件表（ui）、
点（tap）、滑动（swipe）、截屏（screenshot）。不给 `serial` 或给安卓序列号走安卓
（转发 adb_tools），`serial="win"` 走这台 Windows 桌面（转发 win_tools），
`serial="mac"` 走这台 Mac（转发 mac_tools，System Events + screencapture），
`serial` 给 iOS UDID（`00008120-0011045C1A69A01E` 这种）或 `ios` / `iphone`
时走 iOS 真机（转发 ios_tools，Appium + WebDriverAgent）。

mac 那条为什么不是 `win` 的别名：两者的底层完全不同（UIA vs System Events），
而且 mac 有「辅助功能授权」这道硬门槛 —— 混成一个分支的话，报错信息没法说清
到底该去点哪个设置面板。

iOS 为什么必须过 Appium：Mac 自带的 `xcrun devicectl` 只有 capture / install /
process，**没有 tap，也没有控件树** —— 截屏能出图，点按做不了。iOS 上唯一能
"点一下"的机制是 XCUITest，而 XCUITest 只能跑在签过名的 WebDriverAgent 里，
连 Appium 是绕不过去的那段成本（见 ios_tools 开头的说明）。

为什么只留这四个：跨平台的共性就到「看 / 点 / 划 / 截」为止。再往上（logcat、
shell、install）只有安卓有，硬塞进来会让这张卡的主题变模糊 —— 那些归 `adb` 工具。

swipe 单独补进来是因为它曾是条死路：adb 那边一直拦手写的 `input swipe`，给的两条
替代路径一条指向本工具（那时没有 swipe），另一条是 `adb args=["shell","input",
"swipe"]`（刚被拦下的那条），模型只能反复撞墙。底层 do_swipe 早就写好了
（固定 400ms、跨屏 60%、按 direction 算起止点），缺的只是这道门开没开。

为什么不再用命令行式 args：四个动作的参数形状差得远（ui 是过滤条件，tap 是坐标 /
ref / 一串点，screenshot 是缩放），拼进一个字符串数组就得自己写解析、还失去了
schema 校验；换成平铺字段后模型填错的代价小一半。
"""

from __future__ import annotations

import re

import platform_compat as _plat

NAME = "device_tools"

#: 本机平台。判的是**跑服务的这台机器**，客户端浏览器在哪台机器上（win / mac）
#: 完全不参与 —— serial 是模型填的工具参数，工具在服务进程里执行。
_HOST = _plat.local()

# 能力声明：内核按能力找提供者（agent_plugins.find_by_cap），不认工具名。
# winui = 这台电脑的控件树。目前没有内核消费者，声明着免得将来又写死工具名；
# dumpsys（handoff 的采集）挂在 adb 工具那边 —— 那是安卓独有的。
TOOL_CAPS = {
    "device": ["winui"],
}

#: serial 参数里「这台电脑」那半句（SCHEMA 用，英文）。按宿主拼的原因：写成静态
#: 文本的话，在 Mac 上起服务时模型照样读到 serial="win"，然后被 win 分支整条拒掉。
_THIS_COMPUTER = (
    "serial=\"win\" operates this Windows computer (the machine running this server); "
    "serial=\"mac\" operates a Mac, which this host is not"
    if _HOST.is_win else
    "serial=\"mac\" operates this Mac (the machine running this server); never pass "
    "\"win\" — that branch is Windows-only and refuses every action on this host"
    if _HOST.is_mac else
    "this host is Linux and has no \"this computer\" branch: both \"win\" and \"mac\" refuse"
)

#: 上面那句的中文版（DESCRIPTION 用，界面/插件列表展示）
_THIS_COMPUTER_ZH = (
    "serial=\"win\" 是这台 Windows 电脑，serial=\"mac\" 是别的 Mac。"
    if _HOST.is_win else
    "serial=\"mac\" 是这台 Mac，不要传 \"win\"（那一路只认 Windows）。"
    if _HOST.is_mac else
    "本机是 Linux，没有「这台电脑」这一路。"
)

DESCRIPTION = ("设备：看控件表（ui）/ 点按（tap）/ 滑动（swipe）/ 输入文字（text）/"
               "按键（key）/ 截屏（screenshot），安卓 / iOS 真机 / 这台电脑同一套调用。"
               + _THIS_COMPUTER_ZH
               + "给 Android 序列号、iOS UDID 或 \"ios\" 走真机。")

# ---- 中文原文（原 SCHEMA 描述，改英文前留档）----
# SCHEMA = {
#     "type": "function",
#     "function": {
#         "name": "device",
#         "description": (
#             "看界面 / 点按 / 截屏，安卓 / iOS / 这台电脑同一套调用。"
#             "**点界面固定两步：先 ui 再 tap。**"
#             "翻页 / 滚列表 / 下拉用 action=swipe：direction 是**手指方向**"
#             "（left=看右边一页、up=看下面内容），默认跨屏 60%、400ms；"
#             "只滚某一区域加 from_x/from_y。"
#             "serial：\"win\"=这台 Windows、\"mac\"=这台 Mac（需先在"
#             "系统设置→隐私与安全性→辅助功能 勾上 osascript，否则 ui/tap/text/key 报这一条）、"
#             "iOS UDID 或 \"ios\"=苹果手机（走 Appium，首次会话几十秒）、"
#             "省略或安卓序列号=安卓设备。"
#             "action=ui 出可点控件表，表尾给「点第 N 个：tap x=… y=…」照抄即可，"
#             "**别从截图目测**；只判存在性加 all=true。"
#             "安卓连续输入用 tap points=\"x,y x,y …\" 一次点完整串，按文字点用 tap text。"
#             "电脑用 tap ref=N（走 UIA，不移动鼠标）或给 x/y；"
#             "text / key 在电脑侧走 SendInput，**只发给当前前台窗口**，"
#             "先 tap ref=N 聚焦；安卓 input text 只认 ASCII。"
#             "action=screenshot 只在 ui 答不了时用，返回路径、用 image 工具看；"
#             "电脑侧给 hwnd / title 只截那个窗口。"
#             "安卓日志（logcat）与其余 adb 命令**不在本工具**，用 adb。"
#         ),
#         "parameters": {
#             "type": "object",
#             "properties": {
#                 "action": {
#                     "type": "string",
#                     "enum": ["ui", "tap", "mouse", "swipe", "text", "key", "screenshot"],
#                     "description": "ui 看控件表、tap 按 ref 点（走 UIA / PostMessage，"
#                                    "不移动鼠标）、mouse 按坐标点（**只电脑侧**，会移动你的鼠标，"
#                                    "执行前会先问你）、swipe 滑动、text 输入文字、"
#                                    "key 按键 / 组合键、screenshot 截屏。",
#                 },
#                 "direction": {
#                     "type": "string",
#                     "enum": ["left", "right", "up", "down"],
#                     "description": "swipe 用：手指划动方向。left=看右边一页、up=看下面内容，"
#                                    "right / down 反向（下拉 / 回顶部）。",
#                 },
#                 "span": {
#                     "type": "number",
#                     "description": "swipe 用：划动跨度占屏幕比例，默认 0.6，范围 0.2~0.9；"
#                                    "列表想小步滚动就调小它。",
#                 },
#                 "from_x": {
#                     "type": "integer",
#                     "description": "swipe 用：划动中心的横坐标，只滚某一块区域时给；0 = 屏幕中线。",
#                 },
#                 "from_y": {
#                     "type": "integer",
#                     "description": "swipe 用：划动中心的纵坐标，只滚某一块区域时给；0 = 屏幕中线。",
#                 },
#                 "serial": {
#                     "type": "string",
#                     "description": "设备：给 \"win\" 操作这台 Windows 电脑、\"mac\" 操作这台 Mac；"
#                                    "给序列号（如 demo_device_p）操作该安卓设备；"
#                                    "给 iOS UDID（如 00008120-0011045C1A69A01E）或 \"ios\" 操作苹果手机；"
#                                    "省略用唯一在线的那台安卓设备。",
#                 },
#                 "filter": {
#                     "type": "string",
#                     "description": "ui 用：只列文本 / id 含这个子串的控件，一屏几十个时用它收窄。",
#                 },
#                 "all": {
#                     "type": "boolean",
#                     "description": "ui 用：连容器 / 自绘区一起列，用来判断某块东西在不在。",
#                 },
#                 "limit": {
#                     "type": "integer",
#                     "description": "ui 用：最多列几个控件，默认 100（all 时 120）。",
#                 },
#                 "deep": {
#                     "type": "boolean",
#                     "description": "ui 用：补回被裁掉的控件。",
#                 },
#                 "budget": {
#                     "type": "integer",
#                     "description": "ui 用（电脑侧）：本次 dump 最多花多少毫秒，默认 5000；"
#                                    "浏览器 / 大型 IDE 这种控件特别多的窗口调大它。",
#                 },
#                 "ref": {
#                     "type": "integer",
#                     "description": "tap 用（电脑侧）：ui 返回的 ref。只在最近几次 ui 之后有效。",
#                 },
#                 "x": {
#                     "type": "integer",
#                     "description": "mouse 用：横坐标（屏幕绝对像素）。tap 不要给坐标，"
#                                    "它只认 ref。",
#                 },
#                 "y": {
#                     "type": "integer",
#                     "description": "mouse 用：纵坐标（屏幕绝对像素）。",
#                 },
#                 "points": {
#                     "type": "string",
#                     "description": "tap 用（安卓）：一次点一串坐标，形如 \"1,2 3,4\"，"
#                                    "整串只付一次 adb 往返，一屏最多 24 个点。",
#                 },
#                 "text": {
#                     "type": "string",
#                     "description": "tap 用（安卓）：按控件文字 / id 找中心点再点，省一次 ui；"
#                                    "text 动作时是要输入的那串字符（安卓只认 ASCII）。",
#                 },
#                 "key": {
#                     "type": "string",
#                     "description": "key 动作：键名或组合键。电脑侧认 enter / tab / esc / "
#                                    "backspace / 方向键，以及 ctrl+s、alt+tab 这类组合；"
#                                    "安卓侧只认单键（enter / back / home / tab / 方向 / "
#                                    "字母数字，或 keycode_66 这种码值），不支持 + 组合。",
#                 },
#                 "hold": {
#                     "type": "integer",
#                     "description": "tap 用：按住多少毫秒（长按）。",
#                 },
#                 "double": {
#                     "type": "boolean",
#                     "description": "tap 用（电脑侧）：双击。",
#                 },
#                 "button": {
#                     "type": "string",
#                     "enum": ["left", "right", "middle"],
#                     "description": "tap 用（电脑侧）：哪个键，默认 left。",
#                 },
#                 "hwnd": {
#                     "type": "integer",
#                     "description": "电脑侧：目标窗口句柄。不给就用 title 找，再不给用前台窗口。",
#                 },
#                 "title": {
#                     "type": "string",
#                     "description": "电脑侧：按标题子串找窗口（忽略大小写），多个命中取最上面那个。",
#                 },
#                 "keep": {
#                     "type": "integer",
#                     "description": "screenshot 用（电脑侧）：截图最多留几张，默认 20。",
#                 },
#                 "tag": {
#                     "type": "string",
#                     "description": "screenshot 用（电脑侧）：文件名后缀，方便区分 before / after。",
#                 },
#                 "full": {
#                     "type": "boolean",
#                     "description": "screenshot 用（电脑侧）：存原始分辨率不缩放，只有要逐像素抠细节才加。",
#                 },
#                 "max_side": {
#                     "type": "integer",
#                     "description": "screenshot 用（电脑侧）：自定义长边上限（像素），0 = 不缩。",
#                 },
#             },
#             "required": ["action"],
#         },
#     },
# }

SCHEMA = {
    "type": "function",
    "function": {
        "name": "device",
        "description": (
            "Look at the UI / tap / screenshot — Android, iOS and this computer share one set of calls. **Operating the UI is always two steps: ui first, then tap.** action=ui returns a tappable control table and its tail gives \"tap item N: tap x=… y=…\" — copy it verbatim, **never eyeball coordinates from a screenshot**. action=screenshot only when ui can't answer; it returns a path, read it with the image tool. Android logs (logcat) and other adb commands are **not this tool**, use adb. Per-parameter details (serial / direction / span / ref / points / text / key / hwnd) live in the parameter descriptions."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["ui", "tap", "mouse", "swipe", "text", "key", "screenshot"],
                    "description": "ui shows the control table, tap clicks by ref (through UIA / "
                                   "PostMessage, doesn't move the mouse), mouse clicks by coordinates "
                                   "(**computer side only**, moves your mouse and asks first), swipe "
                                   "scrolls, text types, key presses a key / combo, screenshot captures.",
                },
                "direction": {
                    "type": "string",
                    "enum": ["left", "right", "up", "down"],
                    "description": "swipe: finger direction. left = look at the page on the right, up = "
                                   "look further down, right / down the reverse (pull down / back to top). "
                                   "swipe exists only on touch devices (Android / iOS): on a computer "
                                   "scroll with action=key + key=down / pagedown (tap the list first so "
                                   "the focus is inside it).",
                },
                "span": {
                    "type": "number",
                    "description": "swipe: fraction of the screen to travel, default 0.6, range 0.2~0.9; "
                                   "shrink it to nudge a list a little.",
                },
                "from_x": {
                    "type": "integer",
                    "description": "swipe: x of the swipe center, pass it to scroll one region only; "
                                   "0 = screen center line.",
                },
                "from_y": {
                    "type": "integer",
                    "description": "swipe: y of the swipe center, pass it to scroll one region only; "
                                   "0 = screen center line.",
                },
                "serial": {
                    "type": "string",
                    "description": "Device: " + _THIS_COMPUTER +
                                   "; a serial (e.g. demo_device_p) operates that Android device; an iOS UDID "
                                   "(e.g. 00008120-0011045C1A69A01E) or \"ios\" operates an iPhone; "
                                   "**pass an empty string** to use the single online Android device.",
                },
                "filter": {
                    "type": "string",
                    "description": "ui: list only controls whose text / id contains this substring, to "
                                   "narrow a screen with dozens of them.",
                },
                "all": {
                    "type": "boolean",
                    "description": "ui: include containers / self-drawn regions, to tell whether "
                                   "something exists at all.",
                },
                "limit": {
                    "type": "integer",
                    "description": "ui: max controls listed, default 100 (120 with all).",
                },
                "deep": {
                    "type": "boolean",
                    "description": "ui: bring back the trimmed-away controls.",
                },
                "budget": {
                    "type": "integer",
                    "description": "ui (computer side): how many milliseconds this dump may take, "
                                   "default 5000; raise it for windows with a huge number of controls "
                                   "such as browsers / big IDEs.",
                },
                "ref": {
                    "type": "integer",
                    "description": "tap (computer side): the ref returned by ui. Only valid for the last "
                                   "few ui calls.",
                },
                "x": {
                    "type": "integer",
                    "description": "mouse: x coordinate (absolute screen pixels). tap takes no "
                                   "coordinates, it only knows ref.",
                },
                "y": {
                    "type": "integer",
                    "description": "mouse: y coordinate (absolute screen pixels).",
                },
                "points": {
                    "type": "string",
                    "description": "tap (Android): tap a string of coordinates at once, shaped like "
                                   "\"1,2 3,4\", one adb round trip for the whole string, up to 24 points "
                                   "per screen.",
                },
                "text": {
                    "type": "string",
                    "description": "tap (Android): find the center by control text / id and tap it, "
                                   "saving a ui call; for the text action it is the string to type "
                                   "(Android accepts ASCII only).",
                },
                "key": {
                    "type": "string",
                    "description": "key action: key name or combo. The computer side knows enter / tab / "
                                   "esc / backspace / arrow keys and combos like ctrl+s, alt+tab; the "
                                   "Android side knows single keys only (enter / back / home / tab / "
                                   "arrows / letters and digits, or a code like keycode_66), no + combos.",
                },
                "hold": {
                    "type": "integer",
                    "description": "tap: how many milliseconds to hold (long press).",
                },
                "double": {
                    "type": "boolean",
                    "description": "tap (computer side): double click.",
                },
                "button": {
                    "type": "string",
                    "enum": ["left", "right", "middle"],
                    "description": "tap (computer side): which button, default left.",
                },
                "hwnd": {
                    "type": "integer",
                    "description": "Computer side: target window handle. **Pass 0** to find it by title, "
                                   "otherwise the foreground window.",
                },
                "title": {
                    "type": "string",
                    "description": "Computer side: find a window by title substring (case-insensitive); "
                                   "several hits take the topmost.",
                },
                "keep": {
                    "type": "integer",
                    "description": "screenshot (computer side): how many screenshots to keep, default 20.",
                },
                "tag": {
                    "type": "string",
                    "description": "screenshot (computer side): filename suffix, to tell before / after apart.",
                },
                "full": {
                    "type": "boolean",
                    "description": "screenshot (computer side): store the original resolution unscaled, "
                                   "only when picking details pixel by pixel.",
                },
                "max_side": {
                    "type": "integer",
                    "description": "screenshot (computer side): custom long-edge cap in pixels, 0 = no scaling.",
                },
            },
            "required": ["action", "direction", "span", "from_x", "from_y", "serial", "filter", "all", "limit", "deep", "budget", "ref", "x", "y", "points", "text", "key", "hold", "double", "button", "hwnd", "title", "keep", "tag", "full", "max_side"],
        },
    },
}

#: serial 里认作「这台电脑」的写法。
_WIN_WORDS = {"win", "windows", "pc", "local", "desktop"}

#: serial 里认作「这台 Mac」的写法。和 _WIN_WORDS 没有交集，但判断顺序上
#: 放在 win 前面 —— 两者都含 "local"/"desktop" 这种口语词时，Mac 上有
#: System Events 可用、Windows 上没有，先判 mac 不会错判。
_MAC_WORDS = {"mac", "macos", "osx"}

#: serial 里认作「来一台在线的 iPhone」的写法（具体 UDID 由 ios_tools 去 devicectl 查）。
_IOS_WORDS = {"ios", "iphone", "ipad", "apple"}

#: iOS 真机 UDID：8 位十六进制 + '-' + 16 位（devicectl / Xcode / Appium 都这么写）。
#: 安卓序列号（demo_device_p）不会长成这样，所以按形状分流不会误判。
_IOS_UDID = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}$")

#: 模型侧 action（与 SCHEMA 的 enum 逐字一致）→ 底层 action。
_ACTIONS = {
    "ui": "ui",
    "tap": "tap",
    "mouse": "mouse",
    "swipe": "swipe",
    "text": "text",
    "key": "key",
    "screenshot": "screen_shot",
}

#: 转发时带过去的字段：只管这几个动作用得到的，模型编出来的键不进底层。
#: direction / span / from_x / from_y 与 adb_tools 的 `_EXTRA_FIELDS["swipe"]`
#: 逐字一致 —— 那边正是按这四个键读参数，名字对不上不会报错，只会「滑了个空」。
_PASS_KEYS = ("serial", "filter", "all", "limit", "deep", "budget",
              "ref", "x", "y", "points", "text", "key", "hold", "double", "button",
              "hwnd", "title", "keep", "tag", "full", "max_side",
              "direction", "span", "from_x", "from_y")


def _adb():
    """延迟取 adb_tools / win_tools。

    插件按文件夹逐个 import，顶层互相 import 会让加载顺序取决于目录顺序，
    禁用其中一个时还会连带 import 到没启用的那个。
    """
    from .. import adb_tools
    return adb_tools


def _win():
    from .. import win_tools
    return win_tools


def _ios():
    from .. import ios_tools
    return ios_tools


def _mac():
    from .. import mac_tools
    return mac_tools


def _err(summary: str, content: str = "") -> dict:
    return {"ok": False, "summary": summary, "content": content or summary}


def run(args: dict, ctx: dict) -> dict:
    """按 serial 分流：不带或带序列号 → 安卓，`win` → 这台电脑。"""
    args = args or {}
    ctx = ctx or {}
    action = str(args.get("action") or "").strip().lower()

    fn = _ACTIONS.get(action)
    if fn is None:
        if action in ("logcat_start", "logcat_search", "logcat_stop", "timeline", "args"):
            return _err(
                "logcat / 时间线 / 命令透传用 adb 工具，不在 device 里",
                "device 只有 ui / tap / swipe / text / key / screenshot 六个 action。"
                "抓日志用 adb 工具：action=logcat_search pattern=\"…\" 搜日志"
                "（参数同 search_text）、action=logcat_start 起流；"
                "其余 adb 命令 args=[\"shell\",...] 也走 adb 工具。")
        return _err(
            "不支持的 action：%s" % (action or "（空）"),
            "device 只有 ui / tap / swipe / text / key / screenshot：action=ui 看控件表、"
            "action=tap 点、action=swipe 滑动（direction=up/down/left/right）、"
            "action=text 输入文字（text=…）、action=key 按键（key=enter / ctrl+s）、"
            "action=screenshot 截屏。")

    payload = {k: args[k] for k in _PASS_KEYS if args.get(k) not in (None, "")}
    payload["action"] = fn

    serial = str(args.get("serial") or "").strip()
    if serial.lower() in _MAC_WORDS:
        # Mac 没有「滑动」：触控板手势 System Events 发不出来，滚列表只能用
        # key=down / pagedown。直接转发会让 mac_tools 回「不支持的 action」，
        # 把「本来就没有」误报成「参数填错」。
        if action == "swipe":
            return _err(
                "Mac 侧没有滑动",
                "swipe 只在触屏设备上有。Mac 上翻页 / 滚列表用 action=key、"
                "key=down（或 pagedown），前提是先 tap ref=N 把焦点放进那个列表。"
                "serial=\"mac\" 支持 ui / tap / mouse / text / key / screenshot。")
        payload.pop("serial", None)
        return _mac().run(payload, ctx)
    if serial.lower() in _WIN_WORDS:
        # 「前端是 Windows」不是用 win 的理由：判的是跑服务的这台机器。
        # win_tools 自己那句「只支持 Windows」没告诉模型该怎么办，先在门面说清。
        if not _HOST.is_win:
            return _err(
                "这台不是 Windows",
                "serial=\"win\" 操作的是**跑服务的这台电脑**，它现在是 "
                + ("macOS，本机控制请改用 serial=\"mac\"。" if _HOST.is_mac else
                   "Linux，没有本机桌面控制这一路。")
                + "浏览器（前端）在哪台机器上不影响这个判断。")
        # 滑动是触屏动作，这台电脑的 UIA 侧没有对应实现。这里必须明说：直接转发
        # 会让 win_tools 回「不支持的 action」，把「本来就没有」误报成「参数填错」。
        if action == "swipe":
            return _err(
                "电脑侧没有滑动",
                "swipe 只在安卓上有（触屏翻页 / 滚列表）。去掉 serial 或给设备"
                "序列号再调；serial=\"win\" 支持 ui / tap / text / key / screenshot。")
        # win_tools 不认识 serial，别带过去
        payload.pop("serial", None)
        return _win().run(payload, ctx)
    if serial.lower() in _IOS_WORDS or _IOS_UDID.match(serial):
        # swipe 在 iOS 上是有的（XCUITest 的 dragfromtoforduration），所以不像
        # 上面 win 那条要拦。`mouse` 才是电脑独有 —— 不在这里拦，交给 ios_tools
        # 报「不支持的 action」，那份报错会顺带说清 iOS 有哪六个动作。
        return _ios().run(payload, ctx)
    return _adb()._run(payload, ctx)
