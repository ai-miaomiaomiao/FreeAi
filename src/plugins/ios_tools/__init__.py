"""iOS 真机 UI 自动化：把 iPhone 当成"一台设备"来操作。

对标 `adb_tools` 那一套（ui 出控件表 → tap 按坐标点 → screen_shot 看画面），
只是对象从 Android 换成 iOS。模型侧没有独立工具名，由 `device` 工具按
serial 分流过来（见 `plugins/device_tools/__init__.py`）。

## 为什么走 Appium 而不是 devicectl

Mac 自带 `xcrun devicectl` 只有 capture / install / process / simulate，
**没有 tap、也没有控件树** —— 它做不了 UI 自动化。iOS 上唯一能做"点一下"的
官方机制是 XCUITest，而 XCUITest 只能跑在**签过名的 WebDriverAgent** 里。
Appium 的 xcuitest driver 就是替我们干这件事的：它负责编译 / 安装 WDA、
维持 session、把 tap / swipe / source 翻译成 XCUITest 调用。

所以这里的定位是 **Appium 的薄 HTTP 客户端**：不引入 appium-python-client
（那要多装一个包、还随版本改 API），只用 urllib 打 WebDriver 协议。
协议稳定、字段少，出问题一眼能看出是哪一跳。

## 前置条件（缺一样都起不来，报错里逐条写了怎么办）

1. `appium server` 在跑（默认 http://127.0.0.1:4723，可用 APPIUM_URL 覆盖）
2. xcuitest driver 已安装（`appium driver install xcuitest`）
3. 真机 WDA **必须签名**：Xcode 里登录 Apple ID 生成开发证书，并把 team id
   填进 `IOS_TEAM_ID`（也支持 caps 里直接给）。没证书时 Appium 会卡在
   building WDA 然后报 signing 错 —— 这不是本插件的 bug，是苹果的规矩。
4. iPhone 上「设置 → 隐私与安全性 → 开发者模式」要打开，且信任该证书。

## session 的生命周期

`_sessions` 按 serial 缓存 session id。WDA 的 session 建一次要几秒到几十秒
（首次还要编译安装 WDA），每调一次 tap 都重建会把交互拖成分钟级。
缓存失效（Appium 重启 / WDA 崩）时按 `invalid session id` 识别并自动重建一次。
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from .._shared import wsdata     # 工作区本地数据根（远程 → <应用根>/remote/<名>）

NAME = "ios_tools"

DESCRIPTION = ("底层实现：iOS 真机（Appium + WebDriverAgent）的控件表（ui）、点按（tap）、"
               "滑动（swipe）、输入文字（text）、按键（key）、截屏（screen_shot）。"
               "模型侧没有独立工具名，由 device 工具按 iOS serial / UDID 转发。")

# 这里**不写** TOOL_CAPS：本插件不提供独立工具名（模型侧只有 `device`），
# 而 TOOL_CAPS 的键必须是工具名、值必须是字符串或列表 —— 写成 {"iosui": True}
# 会被内核判成坏插件（实测报 "TOOL_CAPS[iosui] 必须是字符串或列表"）。
# 能力声明挂在使用方那里：device_tools 的 {"device": ["winui"]}。

#: 单次返回正文上限（字符），和 adb_tools / win_tools 对齐。
MAX_TEXT = 30000

#: Appium 服务地址。端口改了或跑在别的机器上时用环境变量覆盖。
APPIUM_URL = os.environ.get("APPIUM_URL", "http://127.0.0.1:4723").rstrip("/")

#: 建 session 的超时。首次要现场编译安装 WDA（几分钟），所以给得比别的动作大。
SESSION_TIMEOUT = int(os.environ.get("IOS_SESSION_TIMEOUT", "600"))

#: 普通动作超时。
ACTION_TIMEOUT = int(os.environ.get("IOS_ACTION_TIMEOUT", "60"))

#: 点按 / 滑动固定 400ms，与 adb_tools 的 do_swipe 保持一致（手感对齐）。
SWIPE_MS = 400

#: serial → {"id": session_id, "ts": 上次使用时间}
_sessions = {}

#: 不带 id 的"辅助"动作，用不到 session。
_SESSIONLESS = {"status"}


class _AppiumError(Exception):
    """Appium 返回的错误。`body` 留着原样，报给模型时能带上 WDA 的原话。"""

    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.body = body


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _req(method, path, payload=None, timeout=None):
    """打一次 WebDriver 请求，返回解析后的 JSON dict。

    失败一律抛 `_AppiumError`：连接层（服务没起）和协议层（WDA 报错）
    分开写清楚 —— 前者是环境问题、后者是设备问题，混成一句没法排查。
    """
    url = APPIUM_URL + path
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout or ACTION_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        msg, body = _unwrap_error(raw)
        raise _AppiumError(msg or ("HTTP %s" % exc.code), status=exc.code, body=body)
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise _AppiumError(
            "连不上 Appium（%s）：%s\n"
            "先把服务起起来：`appium server -p 4723`（前台跑着别关）。" % (APPIUM_URL, reason))
    except Exception as exc:  # 超时 / 连接被重置
        raise _AppiumError("请求 Appium 失败（%s %s）：%s" % (method, path, exc))
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        raise _AppiumError("Appium 返回的不是 JSON：%s" % raw[:300])


def _unwrap_error(raw):
    """从 WebDriver 错误体里抠出人话。抠不出来就返回原文前 300 字。"""
    try:
        obj = json.loads(raw)
    except ValueError:
        return raw[:300].strip(), None
    value = obj.get("value") if isinstance(obj, dict) else None
    if isinstance(value, dict):
        text = value.get("message") or value.get("error") or ""
        if text:
            return str(text).strip(), value
    if isinstance(value, str) and value.strip():
        return value.strip(), value
    return raw[:300].strip(), value


def _status():
    """Appium 是否在线。顺带把 xcuitest driver 版本带出来，报错时有用。"""
    info = _req("GET", "/status", timeout=10)
    value = info.get("value") or {}
    ready = bool(value.get("ready"))
    build = value.get("build") or {}
    drivers = (build.get("drivers") or {}) if isinstance(build, dict) else {}
    xc = None
    for item in drivers.values():
        if isinstance(item, dict) and str(item.get("name")) == "xcuitest":
            xc = item.get("version")
    # Appium 4 的 /status 里没有驱动清单（实测只有 version / ready），
    # 所以 xc 多半是 None —— 别把它显示成"未安装"，那是假的。
    return {"ready": ready, "xcuitest": xc, "raw": value}


# ---------------------------------------------------------------------------
# session
# ---------------------------------------------------------------------------

#: 环境变量的落盘备份。为什么需要：agent 是常驻进程，`IOS_TEAM_ID` 这种
#: "Xcode 登录完才知道"的值没法回填进它的 environ —— 改环境变量得重启进程，
#: 而重启会把正在进行的对话打断。写这个文件就能当场生效，不用重启。
CONFIG_PATH = os.path.expanduser("~/.agent_ios.json")


def _conf(key):
    """读一个配置：环境变量优先，其次 `~/.agent_ios.json`，都没有返回空串。"""
    value = str(os.environ.get(key) or "").strip()
    if value:
        return value
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fp:
            data = json.load(fp)
        return str((data or {}).get(key) or "").strip()
    except Exception:
        # 文件不存在 / 不是合法 JSON 都当成"没配"，报错留给建会话那一步 ——
        # 在这里抛只会把一个"没配"变成"插件坏了"。
        return ""


def _caps(serial):
    """建 session 用的 capabilities。

    真机 WDA 必须签名，所以 team id 是这个函数里最关键的一项：
    · `IOS_TEAM_ID` 有值 → 交给 Appium 现编现装 WDA（首选，用户只登了 Apple ID 就能跑）
    · 没有 → 附上说明，让报错能直接指向"去 Xcode 登录 Apple ID"
    """
    caps = {
        "platformName": "iOS",
        "appium:automationName": "XCUITest",
        "appium:udid": serial,
        "appium:noReset": True,
        "appium:newCommandTimeout": 300,
        # 关掉"等 app 启动再返回"，我们要的是控制整机当前界面，不是某个 app。
        "appium:autoLaunch": False,
    }
    # bundleId：XCUITest 的 session 必须挂在一个目标 app 上。默认挂"设置"——
    # 它一定存在、一定是系统自带，用户能立刻看到点按生效。
    bundle = _conf("IOS_BUNDLE_ID")
    if bundle:
        caps["appium:bundleId"] = bundle
    platform = _conf("IOS_PLATFORM_VERSION")
    if platform:
        caps["appium:platformVersion"] = platform
    device = _conf("IOS_DEVICE_NAME")
    if device:
        caps["appium:deviceName"] = device
    team = _conf("IOS_TEAM_ID")
    if team:
        caps["appium:xcodeOrgId"] = team
        caps["appium:xcodeSigningId"] = "Apple Development"
        # 免费证书下 WDA 的 bundle id 必须全局唯一，否则装不上。
        caps["appium:updatedWDABundleId"] = (
            _conf("IOS_WDA_BUNDLE_ID") or "com.agent.wda.runner")
        # 免费个人 team 的 profile 里默认没有这台设备，不开这个会报
        # "device not in profile" —— 注册一次就写进账号了。
        caps["appium:allowProvisioningDeviceRegistration"] = True
    # 编 WDA 失败时唯一的排查入口：xcodebuild 的原文只在这份日志里
    # （报错体里只有 "code 65" 一句话）。
    if _conf("IOS_SHOW_XCODE_LOG").lower() in ("1", "true", "yes"):
        caps["appium:showXcodeLog"] = True
    return caps


#: serial 里认作「随便来一台在线的 iPhone」的写法（具体是哪台去 devicectl 查）。
_ALIAS = {"", "ios", "iphone", "ipad", "apple"}

_UDID_RE = re.compile(r"\b([0-9A-Fa-f]{8}-[0-9A-Fa-f]{16})\b")


def _resolve(serial):
    """把 `ios` / 空串解析成真机 UDID（只认 devicectl 报 paired 的那台）。

    为什么要这一层：模型手里通常没有 UDID，为了填 serial 先去跑一条
    `xcrun devicectl list devices` 再把十六进制抄进来，纯属浪费一轮；
    抄错了（少一位）比不填更难查。
    """
    s = str(serial or "").strip()
    if s.lower() not in _ALIAS:
        return s
    try:
        out = subprocess.run(["xcrun", "devicectl", "list", "devices"],
                             capture_output=True, text=True, timeout=30).stdout
    except Exception as exc:
        raise _AppiumError("调 devicectl 查设备失败：%s" % exc)
    for line in out.splitlines():
        if "paired" not in line:
            continue
        hit = _UDID_RE.search(line)
        if hit:
            return hit.group(1)
    raise _AppiumError(
        "没找到已配对的 iPhone。\n"
        "`xcrun devicectl list devices` 里得有 available (paired)；"
        "没有就在 iPhone 上点「信任此电脑」再插一次。")


def _session(serial, force_new=False):
    """取（必要时建）session id。"""
    serial = _resolve(serial)
    if not serial:
        raise _AppiumError("没给 iOS 设备 UDID（serial=…）。先用 `xcrun devicectl list devices` 查。")
    cached = _sessions.get(serial)
    if cached and not force_new:
        cached["ts"] = time.time()
        return cached["id"]
    if cached:
        _drop_session(serial)
    try:
        resp = _req("POST", "/session",
                    {"capabilities": {"alwaysMatch": _caps(serial)}},
                    timeout=SESSION_TIMEOUT)
    except _AppiumError as exc:
        raise _AppiumError(_session_hint(serial, exc.message), body=exc.body)
    sid = (resp.get("value") or {}).get("sessionId") or resp.get("sessionId")
    if not sid:
        raise _AppiumError(_session_hint(serial, "建 session 没返回 sessionId：%s"
                                         % json.dumps(resp)[:300]))
    _sessions[serial] = {"id": sid, "ts": time.time()}
    return sid


def _session_hint(serial, msg):
    """把 Appium 的原始报错翻译成"下一步该干什么"。

    这一层不是装饰：WDA 建 session 的失败原因几乎都长一个样（一堆 xcodebuild
    日志），不翻译的话模型只能重试同一件事。
    """
    low = str(msg or "").lower()
    tips = []
    # 实测（2026-12-05，本机 0 个签名身份）：没证书时 Appium 报的就是这句
    # "xcodebuild failed with code 65"，里面**一个字都不提签名** —— 不专门认它，
    # 模型会去怀疑 Xcode 版本或驱动版本，白折腾几轮。
    if "code 65" in low or "xcodebuild failed" in low:
        tips.append("编 WDA 挂了（xcodebuild 65）。真机必须要签名：Xcode → "
                    "Settings → Accounts 登录 Apple ID 生成开发证书，把 team id 填进 "
                    "环境变量 IOS_TEAM_ID（用 `security find-identity -v -p codesigning` "
                    "括号里那串就是）后重启 Appium。想看编译原文就设 "
                    "IOS_SHOW_XCODE_LOG=1 再跑一次，日志进 appium.log。")
    if "sign" in low or "provision" in low or "certificate" in low or "team" in low:
        tips.append("WDA 没签名：Xcode → Settings → Accounts 登录 Apple ID，"
                    "把团队 id 填进环境变量 IOS_TEAM_ID 后重启 Appium。")
    if "developer mode" in low or "developer image" in low or "not been enabled" in low:
        tips.append("iPhone 上没开开发者模式：设置 → 隐私与安全性 → 开发者模式。")
    if "device is locked" in low or "unlock" in low:
        tips.append("iPhone 锁屏了，先解锁再建 session。")
    if "already in use" in low or "port" in low:
        tips.append("WDA 端口被占：重启 Appium，或换 APPIUM_URL 指向另一个服务。")
    if not tips:
        tips.append("先确认 `appium driver list --installed` 里有 xcuitest，"
                    "并且 `xcrun devicectl list devices` 能看到这台机 paired。")
    return ("建 iOS session 失败（udid=%s）\n原因：%s\n下一步：\n  - %s"
            % (serial, str(msg or "").strip()[:800], "\n  - ".join(tips)))


def _drop_session(serial):
    info = _sessions.pop(str(serial or "").strip(), None)
    if not info:
        return
    try:
        _req("DELETE", "/session/%s" % info["id"], timeout=15)
    except Exception:
        # 关不掉就算了：WDA 那边的 session 会自己超时。这里不能因为清理失败
        # 把真正的错误盖掉。
        pass


def _call(serial, method, path, payload=None, timeout=None, retry=True):
    """带 session 的一次调用。session 失效时重建一次再试。"""
    sid = _session(serial)
    try:
        return _req(method, "/session/%s%s" % (sid, path), payload, timeout)
    except _AppiumError as exc:
        low = str(exc.message or "").lower()
        if retry and ("invalid session id" in low or "session is either terminated" in low
                      or exc.status == 404):
            sid = _session(serial, force_new=True)
            return _req(method, "/session/%s%s" % (sid, path), payload, timeout)
        raise


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def _err(summary, content=""):
    return {"ok": False, "summary": summary, "content": content or summary}


def _clip(text):
    text = str(text or "")
    if len(text) <= MAX_TEXT:
        return text
    return text[:MAX_TEXT] + "\n…（已截断到 %d 字符）" % MAX_TEXT


def _int(v, default=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _shot_dir(ctx):
    """截图落盘目录：`history/<工作区名>/temp/screenshot/`。"""
    ws = ""
    if isinstance(ctx, dict):
        ws = str(ctx.get("workspace") or ctx.get("base_dir") or "").strip()
    ws = ws or os.getcwd()
    # wsdata.local_base 已经远程换成本地目录（history/<名>），照着拼就行
    path = os.path.join(wsdata.local_base(ws), "temp", "screenshot")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        path = os.getcwd()
    return path


def _window(serial):
    """屏幕尺寸。滑动要按比例算起止点，没有它就只能瞎猜。"""
    resp = _call(serial, "GET", "/window/rect")
    value = resp.get("value") or {}
    w = _int(value.get("width"))
    h = _int(value.get("height"))
    if w <= 0 or h <= 0:
        raise _AppiumError("拿不到屏幕尺寸（/window/rect 返回 %s）" % json.dumps(resp)[:200])
    return w, h


# ---------------------------------------------------------------------------
# 控件表
# ---------------------------------------------------------------------------

#: 值得列出来的控件类型。iOS 的控件树比 Android 深得多，不筛的话一屏几百个
#: 全是 XCUIElementTypeOther（纯容器），模型照着念一遍就烧掉几千 token。
_INTERESTING = {
    "Button", "Cell", "StaticText", "TextField", "SecureTextField", "Switch",
    "Slider", "SegmentedControl", "TabBar", "Tab", "NavigationBar", "SearchField",
    "Image", "Icon", "Link", "Toggle", "Stepper", "PickerWheel", "TextView",
    "CollectionViewCell", "Table", "TableIndex", "Alert", "Sheet", "Toolbar",
}


def _parse_nodes(xml_text, want_all=False):
    """把 WDA 的 page source（XML）折成控件列表。

    WDA 给的每个节点带 x / y / width / height（新版本）或只带 frame 字符串，
    两种都认。只留"有名字 + 可见 + 有面积"的，其余是容器。
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise _AppiumError("解析控件树失败：%s" % exc)
    nodes = []
    for el in root.iter():
        tag = el.tag if isinstance(el.tag, str) else ""
        if not tag.startswith("XCUIElementType"):
            continue
        kind = tag[len("XCUIElementType"):]
        attrs = el.attrib
        if not want_all and kind not in _INTERESTING:
            continue
        if str(attrs.get("visible", "true")).lower() == "false":
            continue
        if str(attrs.get("enabled", "true")).lower() == "false" and not want_all:
            continue
        x = _int(attrs.get("x"), None)
        y = _int(attrs.get("y"), None)
        w = _int(attrs.get("width"), None)
        h = _int(attrs.get("height"), None)
        if x is None or y is None or w is None or h is None:
            frame = str(attrs.get("frame") or "")
            parsed = _parse_frame(frame)
            if not parsed:
                continue
            x, y, w, h = parsed
        if w <= 0 or h <= 0:
            continue
        label = (attrs.get("label") or attrs.get("name") or attrs.get("value") or "").strip()
        if not label and not want_all:
            continue
        nodes.append({
            "kind": kind,
            "label": label,
            "name": (attrs.get("name") or "").strip(),
            "value": (attrs.get("value") or "").strip(),
            "cx": x + w // 2,
            "cy": y + h // 2,
            "w": w, "h": h,
        })
    return nodes


def _parse_frame(frame):
    """`{{0, 0}, {390, 44}}` → (x, y, w, h)。"""
    nums = re.findall(r"-?\d+(?:\.\d+)?", str(frame or ""))
    if len(nums) < 4:
        return None
    return (_int(nums[0]), _int(nums[1]), _int(nums[2]), _int(nums[3]))


def _render_nodes(nodes, limit, want_all):
    lines = []
    for i, n in enumerate(nodes[:limit], 1):
        text = n["label"] or n["name"] or "（无名）"
        extra = ""
        if n["value"] and n["value"] != text:
            extra = "  value=%s" % n["value"][:40]
        lines.append("%2d. %-14s %-24s center=%d,%d  %dx%d%s"
                     % (i, n["kind"], text[:24], n["cx"], n["cy"], n["w"], n["h"], extra))
    if len(nodes) > len(lines):
        lines.append("…还有 %d 个没列（加 limit= 或 filter= 收窄）" % (len(nodes) - len(lines)))
    return lines


def _dump_source(serial):
    resp = _call(serial, "GET", "/source")
    return str(resp.get("value") or "")


# ---------------------------------------------------------------------------
# 动作
# ---------------------------------------------------------------------------

def do_ui(args, ctx):
    serial = args.get("serial")
    want_all = bool(args.get("all"))
    limit = _int(args.get("limit"), 0) or (120 if want_all else 100)
    limit = max(1, min(limit, 200))
    filt = str(args.get("filter") or "").strip().lower()

    nodes = _parse_nodes(_dump_source(serial), want_all=want_all)
    total = len(nodes)
    if filt:
        nodes = [n for n in nodes
                 if filt in (n["label"] + " " + n["name"] + " " + n["value"]).lower()]
        if not nodes:
            unfiltered = _parse_nodes(_dump_source(serial), want_all=want_all)
            body = ["过滤「%s」没命中（界面共 %d 个控件）。" % (args.get("filter"), len(unfiltered))]
            body.append("下面是当前界面的全部 %d 个控件（没过滤的那份，可以直接照着点）："
                        % min(len(unfiltered), limit))
            body.extend(_render_nodes(unfiltered, limit, want_all))
            body.append("点第 N 个：device action=tap x=<center.x> y=<center.y>，"
                        "或 device action=tap text=<那一行开头的名字>")
            return {"ok": True,
                    "summary": "过滤「%s」没命中（界面共 %d 个控件）" % (args.get("filter"), len(unfiltered)),
                    "content": _clip("\n".join(body))}
    if not nodes:
        return _err("控件树里没有可点控件（共 0 个）",
                    "可能是界面还在动 / 全是自绘。用 action=screenshot 看一眼，"
                    "或者加 all=true 连容器一起列。")
    lines = ["iOS 界面控件 %d 个（列出前 %d 个）：" % (total, min(total, limit))]
    lines.extend(_render_nodes(nodes, limit, want_all))
    lines.append("点第 N 个：device action=tap x=<center.x> y=<center.y>"
                 "（坐标直接用上面的 center，别从截图上目测）；"
                 "不想抄坐标就 device action=tap text=<那一行开头的名字>")
    return {"ok": True,
            "summary": "iOS 控件表 %d 个（列出 %d 个）" % (total, min(total, limit)),
            "content": _clip("\n".join(lines))}


def _find_element(serial, text):
    """按 label / name 找元素，返回它的 center 或 None。

    要挑"最具体"的那个：整屏容器（application / window）的 label 常常就是
    App 名，按文档顺序取第一个会点到屏幕正中。所以先把占屏超过 60% 的容器
    排掉，再按面积从小到大挑 —— 同一个文字有多个命中时，小的那个才是按钮。
    """
    want = str(text or "").strip()
    if not want:
        return None
    nodes = _parse_nodes(_dump_source(serial), want_all=True)
    if not nodes:
        return None
    biggest = max(n["w"] * n["h"] for n in nodes)

    def pick(pool):
        small = [n for n in pool if n["w"] * n["h"] < biggest * 0.6]
        pool = small or pool
        if not pool:
            return None
        pool.sort(key=lambda n: n["w"] * n["h"])
        return pool[0]

    exact = [n for n in nodes if n["label"] == want or n["name"] == want]
    hit = pick(exact)
    if hit:
        return hit
    low = want.lower()
    fuzzy = [n for n in nodes
             if low in (n["label"] + " " + n["name"]).lower()]
    return pick(fuzzy)


def _pointer(moves):
    """W3C 动作序列：一次单指手势。

    appium-xcuitest 新版本删掉了 /wda/tap、/wda/dragfromtoforduration 这批私有
    端点（实测 404），点按和滑动只能走标准 /actions。duration 单位是秒，
    pointerMove 的 duration=0 表示瞬移到位。
    """
    return {"actions": [{"type": "pointer", "id": "finger1",
                         "parameters": {"pointerType": "touch"},
                         "actions": moves}]}


def _tap_moves(x, y, hold=0):
    moves = [{"type": "pointerMove", "duration": 0, "x": x, "y": y},
             {"type": "pointerDown", "button": 0}]
    if hold > 0:
        moves.append({"type": "pause", "duration": hold / 1000.0})
    moves.append({"type": "pointerUp", "button": 0})
    return moves


def do_tap(args, ctx):
    serial = args.get("serial")
    hold = _int(args.get("hold"), 0)
    points = str(args.get("points") or "").strip()
    text = str(args.get("text") or "").strip()
    x = args.get("x")
    y = args.get("y")

    targets = []
    if points:
        for chunk in points.split():
            if "," not in chunk:
                return _err("points 格式不对：%s" % chunk, '要形如 "100,200 150,300"（空白分开每个点）。')
            xs, ys = chunk.split(",", 1)
            targets.append((_int(xs), _int(ys)))
        if len(targets) > 24:
            targets = targets[:24]
    elif text:
        node = _find_element(serial, text)
        if not node:
            return _err("按文字找不到控件：%s" % text,
                        "先 device action=ui 看控件表里到底叫什么（iOS 的 name 和 label "
                        "经常不一样），或者直接用 ui 表里的 center 给 x / y。")
        targets.append((node["cx"], node["cy"]))
    elif x not in (None, "") and y not in (None, ""):
        targets.append((_int(x), _int(y)))
    else:
        return _err("tap 要坐标或文字",
                    '给 x / y（ui 表里的 center）、或 text="控件文字"、'
                    '或 points="100,200 150,300"。')

    for px, py in targets:
        # 长按 = down 和 up 之间插一段 pause，不需要单独的 touchAndHold 端点
        _call(serial, "POST", "/actions", _pointer(_tap_moves(px, py, hold)))
    desc = "、".join("%d,%d" % p for p in targets[:6])
    return {"ok": True,
            "summary": "点了 %d 个点（%s）%s" % (len(targets), desc, "长按" if hold else ""),
            "content": "已点：%s%s。要确认结果就 action=screenshot 或 ui 再看一眼。"
                       % (desc, "（长按 %dms）" % hold if hold else "")}


def do_swipe(args, ctx):
    serial = args.get("serial")
    direction = str(args.get("direction") or "").strip().lower()
    if direction not in ("left", "right", "up", "down"):
        return _err("swipe 要 direction=left/right/up/down",
                    "left=看右边一页、up=看下面内容（手指方向）。")
    try:
        span = float(args.get("span") or 0.6)
    except (TypeError, ValueError):
        span = 0.6
    span = min(0.9, max(0.2, span))

    w, h = _window(serial)
    cx = _int(args.get("from_x"), 0) or w // 2
    cy = _int(args.get("from_y"), 0) or h // 2
    half_x = int(span * w / 2)
    half_y = int(span * h / 2)

    if direction == "up":
        x1, y1, x2, y2 = cx, cy + half_y, cx, cy - half_y
    elif direction == "down":
        x1, y1, x2, y2 = cx, cy - half_y, cx, cy + half_y
    elif direction == "left":
        x1, y1, x2, y2 = cx + half_x, cy, cx - half_x, cy
    else:
        x1, y1, x2, y2 = cx - half_x, cy, cx + half_x, cy

    x1 = max(1, min(x1, w - 2)); x2 = max(1, min(x2, w - 2))
    y1 = max(1, min(y1, h - 2)); y2 = max(1, min(y2, h - 2))

    _call(serial, "POST", "/actions", _pointer([
        {"type": "pointerMove", "duration": 0, "x": x1, "y": y1},
        {"type": "pointerDown", "button": 0},
        {"type": "pointerMove", "duration": SWIPE_MS / 1000.0, "x": x2, "y": y2},
        {"type": "pointerUp", "button": 0},
    ]))
    return {"ok": True,
            "summary": "从 %d,%d 划到 %d,%d（%s，跨屏 %d%%）"
                       % (x1, y1, x2, y2, direction, int(span * 100)),
            "content": "已滑动（手指方向 %s，%dms）。屏幕 %dx%d。"
                       % (direction, SWIPE_MS, w, h)}


def do_text(args, ctx):
    serial = args.get("serial")
    value = str(args.get("text") or "")
    if not value:
        return _err("text 动作要 text=要输入的内容", '例如 action=text text="hello"。')
    # /keys 只往当前焦点打字：先 tap 输入框聚焦再调。value 必须按字符拆开，
    # 整串塞进去会被当成一串键码逐字解析。
    _call(serial, "POST", "/keys", {"value": [ch for ch in value], "text": value})
    return {"ok": True,
            "summary": "输入了 %d 个字符" % len(value),
            "content": "已键入：%s（打到当前焦点，iOS 支持非 ASCII）" % value}


#: iOS 上 pressButton 只认这三个硬件键（没有 Android 那种 keycode 表）。
#: lock / 电源键 XCUITest 不暴露，写进来只会让人以为能用。
_KEYS = {
    "home": "home", "volumeup": "volumeUp", "volumedown": "volumeDown",
    "volume_up": "volumeUp", "volume_down": "volumeDown",
    "sid": "home",
}


def do_key(args, ctx):
    serial = args.get("serial")
    key = str(args.get("key") or "").strip()
    if not key:
        return _err("key 动作要 key=键名",
                    "iOS 只认 home / volumeUp / volumeDown；"
                    "返回上一页请点界面上的返回按钮（ui 表里找 Back），iOS 没有全局返回键。")
    if "+" in key:
        return _err("iOS 不支持组合键：%s" % key,
                    "组合键只有电脑侧有。iOS 的 XCUITest 只暴露 home / 音量键。")
    name = _KEYS.get(key.lower().replace(" ", ""))
    if not name:
        return _err("iOS 不认这个键：%s" % key,
                    "只能是 home / volumeUp / volumeDown。要回桌面用 key=home。")
    # 旧的 /wda/pressButton 已删，走 execute/sync 的 mobile: pressButton
    _call(serial, "POST", "/execute/sync",
          {"script": "mobile: pressButton", "args": [{"name": name}]})
    return {"ok": True, "summary": "按了 %s" % name, "content": "已按下 %s。" % name}


def do_screen_shot(args, ctx):
    serial = str(args.get("serial") or "").strip()
    resp = _call(serial, "GET", "/screenshot")
    b64 = resp.get("value")
    if not b64:
        raise _AppiumError("截图没返回数据：%s" % json.dumps(resp)[:200])
    stamp = time.strftime("%Y%m%d-%H%M%S")
    tag = str(args.get("tag") or "").strip()
    name = "ios-%s-%s%s.png" % (serial[:8] or "dev", stamp, ("-" + tag) if tag else "")
    path = os.path.join(_shot_dir(ctx), name)
    with open(path, "wb") as fp:
        fp.write(base64.b64decode(b64))
    size = os.path.getsize(path)
    return {"ok": True,
            "summary": "截图 %s（%.1f KB）" % (os.path.basename(path), size / 1024.0),
            "content": "整机截图已落盘：%s\n用 image 工具看这个路径。" % path,
            "path": path}


_ACTIONS = {
    "ui": do_ui,
    "tap": do_tap,
    "swipe": do_swipe,
    "text": do_text,
    "key": do_key,
    "screen_shot": do_screen_shot,
    "screenshot": do_screen_shot,
}


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def run(args, ctx=None):
    """执行一个 action，返回 {"ok", "summary", "content"}。

    由 `device_tools.run` 按 serial 分流过来，payload 的 action 已经是底层名字
    （`screen_shot` 而不是 `screenshot`，与 adb_tools 一致）。
    """
    args = args or {}
    ctx = ctx or {}
    action = str(args.get("action") or "").strip().lower()

    if action in _SESSIONLESS:
        try:
            info = _status()
        except _AppiumError as exc:
            return _err("Appium 没起来", exc.message)
        ver = info.get("xcuitest")
        return {"ok": True,
                "summary": "Appium 在线%s" % ("（xcuitest %s）" % ver if ver else ""),
                "content": "APPIUM_URL=%s\nready=%s\nxcuitest=%s"
                           % (APPIUM_URL, info["ready"],
                              ver or "未在 /status 里报（用 `appium driver list --installed` 查）")}

    fn = _ACTIONS.get(action)
    if fn is None:
        return _err("iOS 不支持的 action：%s" % (action or "（空）"),
                    "iOS 侧只有 ui / tap / swipe / text / key / screenshot 六个动作。")

    try:
        return fn(args, ctx)
    except _AppiumError as exc:
        return _err(str(exc.message).split("\n")[0][:120] or "iOS 操作失败", exc.message)
    except Exception as exc:  # 兜底：别把栈丢给模型
        return _err("iOS 操作异常：%s" % exc,
                    "%s: %s" % (type(exc).__name__, exc))