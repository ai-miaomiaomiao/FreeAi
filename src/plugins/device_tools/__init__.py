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

SCHEMA = {
    "type": "function",
    "function": {
        "name": "device",
        "description": (
            ""
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["ui", "tap", "mouse", "swipe", "text", "key", "screenshot"],
                    "description": "",
                },
                "direction": {
                    "type": "string",
                    "enum": ["left", "right", "up", "down"],
                    "description": "",
                },
                "span": {
                    "type": "number",
                    "description": "",
                },
                "from_x": {
                    "type": "integer",
                    "description": "",
                },
                "from_y": {
                    "type": "integer",
                    "description": "",
                },
                "serial": {
                    "type": "string",
                    "description": "",
                },
                "filter": {
                    "type": "string",
                    "description": "",
                },
                "all": {
                    "type": "boolean",
                    "description": "",
                },
                "limit": {
                    "type": "integer",
                    "description": "",
                },
                "deep": {
                    "type": "boolean",
                    "description": "",
                },
                "budget": {
                    "type": "integer",
                    "description": "",
                },
                "ref": {
                    "type": "integer",
                    "description": "",
                },
                "x": {
                    "type": "integer",
                    "description": "",
                },
                "y": {
                    "type": "integer",
                    "description": "",
                },
                "points": {
                    "type": "string",
                    "description": "",
                },
                "text": {
                    "type": "string",
                    "description": "",
                },
                "key": {
                    "type": "string",
                    "description": "",
                },
                "hold": {
                    "type": "integer",
                    "description": "",
                },
                "double": {
                    "type": "boolean",
                    "description": "",
                },
                "button": {
                    "type": "string",
                    "enum": ["left", "right", "middle"],
                    "description": "",
                },
                "hwnd": {
                    "type": "integer",
                    "description": "",
                },
                "title": {
                    "type": "string",
                    "description": "",
                },
                "keep": {
                    "type": "integer",
                    "description": "",
                },
                "tag": {
                    "type": "string",
                    "description": "",
                },
                "full": {
                    "type": "boolean",
                    "description": "",
                },
                "max_side": {
                    "type": "integer",
                    "description": "",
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
