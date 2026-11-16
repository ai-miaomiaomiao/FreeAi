"""触控注入的纯逻辑层：`sendevent` 快路径的解析 / 坐标映射 / 命令拼装。

## 为什么要有这一层（慢在哪）

实测同一台机器上：
    adb shell echo 往返       48 ms
    adb shell input tap      931 ms

差的 880ms **不在网络上**，也不在 adb.exe 进程启动上：`input` 是
`/system/bin/input`，它是个 shell 脚本，每次都 `exec app_process` 起一个
全新的 JVM（+ 加载框架类）。所以换传输层（走 HTTP 连开发工具、常驻 shell）
只会多绕一层序列化，一点都省不掉 —— 只有换**注入手段**才省得掉。

## 快路径用 print 内建写节点，不用 sendevent

`sendevent` 是原生小程序，但它**每次调用都要 fork + exec**。实测一次点击
要 8 条 sendevent，Android 9 上约 36ms/条，合计 **290ms** —— 早先注释里写的
"一次 5~15ms" 是低估的。所以真正的零 fork 做法是：把 8 条事件按
`struct input_event` 的二进制布局拼成一串 `\\xHH` 转义，用 **shell 内建的
`print -n`** 一次性写进 /dev/input/eventN。实测 `print -n` 写 192 字节
（8×24）在 /proc/uptime 精度内（<10ms），点击真实生效。

只有一个坑：`print` 必须是**内建**（Android 的 /system/bin/sh 是 mksh，
print 是内建且 `\\xHH` 转义可靠、NUL 不截断；bash 没有 print，会变成
fork 外部命令或者直接报错）。这件事和"节点能不能写"一起由上层探测，
探不过就永久回落 `input`。

代价：写设备节点需要 root（或节点对 shell 开放写权限，且 SELinux 放行）。
所以它只是"快路径"，能不能走由上层探测决定。

## 为什么单独一层

和 `_scrcpy.py` 同样的理由：解析 getevent、坐标映射这些纯函数最容易错
（错一位就是"点偏了几十像素"），单独放一层可以不碰设备、不连 adb
就直接对着字符串测。本文件**不 import 本项目其它模块**。
"""
import re
import struct

# --- Linux input 事件常量（只列用得到的） -------------------------------
EV_SYN = 0
EV_KEY = 1
EV_ABS = 3

SYN_REPORT = 0
BTN_TOUCH = 330

ABS_MT_SLOT = 47           # 0x2f
ABS_MT_TRACKING_ID = 57    # 0x39
ABS_MT_POSITION_X = 53     # 0x35
ABS_MT_POSITION_Y = 54     # 0x36

#: 判定"写不了设备节点"的特征串。命中就永久回落 input，不再每次多付探测。
_PERM_RE = re.compile(
    r"Permission denied|Operation not permitted|Permission failure"
    r"|not permitted|Permission", re.I)

_RE_ADD = re.compile(r"^add device\s+\d+:\s*(/\S+)\s*$")
_RE_NAME = re.compile(r'^\s*name:\s*"(.*)"\s*$')
_RE_KEYLINE = re.compile(r"^\s*(?:KEY|BTN)\s*\(0001\):(.*)$")
#: ABS 行有两种：首行带 "ABS_MT_XXX :"，后续行只有对齐的名字
_RE_ABS = re.compile(
    r"(ABS_MT_POSITION_X|ABS_MT_POSITION_Y|ABS_MT_SLOT|ABS_MT_TRACKING_ID)"
    r"\s*:\s*value\s+-?\d+,\s*min\s+(-?\d+),\s*max\s+(-?\d+)")

#: 名字 → 数字 code。`abs` 字典必须以**数字**为键，因为下游
#: （`is_touch` / `has_range` / `down_events` / `up_events`）一律按
#: `ABS_MT_POSITION_X` 这类常量取值。早先这里直接拿正则里的名字当键，
#: 于是下游一个都命中不了 —— 表现是「永远探测不到触摸节点」，
#: 快路径静默回落 `input`，一次都没真正跑过（2026-11 上机实测才发现）。
_ABS_NAMES = {
    "ABS_MT_POSITION_X": ABS_MT_POSITION_X,
    "ABS_MT_POSITION_Y": ABS_MT_POSITION_Y,
    "ABS_MT_SLOT": ABS_MT_SLOT,
    "ABS_MT_TRACKING_ID": ABS_MT_TRACKING_ID,
}


def parse_getevent(text) -> list:
    """解析 `getevent -pl` 的输出，返回节点列表。

    每个节点：``{dev, name, abs: {名字: (min, max)}, btn_touch: bool,
    tracking: bool}``。解析不出来就是空列表 —— 上层据此回落 input，
    不抛异常（这函数在点击热路径上，不能让一次畸形输出把点击带崩）。
    """
    s = str(text or "")
    nodes = []
    cur = None
    for line in s.splitlines():
        m = _RE_ADD.match(line.strip())
        if m:
            cur = {"dev": m.group(1), "name": "", "abs": {},
                   "btn_touch": False, "tracking": False}
            nodes.append(cur)
            continue
        if cur is None:
            continue
        m = _RE_NAME.match(line)
        if m:
            cur["name"] = m.group(1)
            continue
        m = _RE_ABS.search(line)
        if m:
            code = _ABS_NAMES.get(m.group(1))
            if code is not None:
                cur["abs"][code] = (int(m.group(2)), int(m.group(3)))
            continue
        # BTN_TOUCH 不能只看 `KEY (0001):` 那一行：能力列表会折行，而本机
        # BTN_TOUCH 正好落在**续行**上（没有 KEY 前缀），旧写法因此漏判。
        # 后果很重：发出去的事件里就没有 BTN_TOUCH，驱动收到 MT 坐标却
        # 不认这是一次按压 —— 写节点 rc=0、看起来完全"成功"，屏幕一点
        # 反应都没有（2026-11 上机实测才发现，之前一直以为快路径在用）。
        # KEY 能力是按设备列的，所以本设备块里出现过就算有。
        if "BTN_TOUCH" in line:
            cur["btn_touch"] = True
    for n in nodes:
        n["tracking"] = ABS_MT_TRACKING_ID in n["abs"] or _has_tracking_hint(n)
    return nodes


def _has_tracking_hint(node) -> bool:
    """老平台不一定把 ABS_MT_TRACKING_ID 列进 ABS 行（有的只在驱动里），
    但有 ABS_MT_SLOT 的多点屏几乎都支持 tracking id。宁可多发一条 57，
    也不要漏发 —— 漏发的后果是松手不生效（指针卡住），比多点一条严重。
    """
    return ABS_MT_SLOT in node["abs"]


def is_touch(node) -> bool:
    """像不像一块触摸屏。"""
    a = node["abs"]
    if ABS_MT_POSITION_X in a and ABS_MT_POSITION_Y in a:
        return True
    return "touch" in node["name"].lower()


def has_range(node) -> bool:
    """坐标范围可算：min/max 都在且 max > min。"""
    a = node["abs"]
    for code in (ABS_MT_POSITION_X, ABS_MT_POSITION_Y):
        if code not in a:
            return False
        lo, hi = a[code]
        if hi <= lo:
            return False
    return True


def pick_touch_device(nodes) -> tuple:
    """挑唯一那块触摸屏，返回 ``(node 或 None, 说明)``。

    **只在恰好一个候选时返回它**。多候选（车机常见：主屏 + 副屏、
    或者一颗触摸 + 一颗"虚拟按键"也带 ABS_MT 的那种子设备）无法靠
    名字排序猜哪个是用户正在看的那块 —— 猜错就是"点了，但点在另一块屏上"，
    这种错比慢 20 倍难查得多，所以直接回 None 走 input（input 由系统
    按显示分发，天然不会错屏）。
    """
    cands = [n for n in nodes if is_touch(n)]
    if not cands:
        return None, "没有触摸节点（getevent -pl 里没有 ABS_MT_POSITION_X/Y）"
    usable = [n for n in cands if has_range(n)]
    if not usable:
        return None, ("触摸节点没有可用的坐标范围（min/max 缺失或相等），"
                      "无法换算：%s" % ", ".join(n["dev"] for n in cands))
    if len(usable) > 1:
        return None, ("有 %d 个触摸节点，无法确定哪块是当前屏幕：%s"
                      % (len(usable),
                         ", ".join("%s(%s)" % (n["dev"], n["name"] or "?")
                                   for n in usable)))
    return usable[0], ""


def scale(px: int, screen: int, lo: int, hi: int) -> int:
    """屏幕坐标 → 设备原始坐标（线性映射，clamp 到 [lo, hi]）。

    分母用 ``screen - 1`` 而不是 ``screen``：屏幕像素是 0..screen-1，
    常见平台 ABS 的 max 正好等于 screen-1（1080 屏 → max 1079）。
    用 screen 当分母的话最右一列永远点到不到、还会整体左偏一像素。
    """
    if screen <= 1:
        return lo
    v = int(round(lo + (hi - lo) * float(px) / float(screen - 1)))
    return max(lo, min(hi, v))


# --- 二进制打包：struct input_event -------------------------------------
# 布局（64 位 ABI）：timeval{tv_sec 8, tv_usec 8} + type 2 + code 2 + value 4 = 24
# 布局（32 位 ABI）：timeval{tv_sec 4, tv_usec 4} + type 2 + code 2 + value 4 = 16
# 写错宽度的后果不是"慢一点"，是内核直接回 EINVAL —— 点了完全没反应，
# 比慢难查得多，所以宽度必须按设备 ABI 来，不能写死。
_EVENT_SIZE_64 = 24
_EVENT_SIZE_32 = 16


def event_size(abi=None) -> int:
    """按 `getprop ro.product.cpu.abilist` 判断 input_event 有多大。

    第一个 ABI 才是进程实际跑的位数（"arm64-v8a,armeabi-v7a" → 24 字节）。
    认不出来按 24 赌一把：现在的设备绝大多数是 64 位 ABI。
    """
    first = str(abi or "").replace(" ", "").split(",")[0].lower()
    if "64" in first:
        return _EVENT_SIZE_64
    if first in ("armeabi-v7a", "armeabi", "x86", "mips", "riscv32"):
        return _EVENT_SIZE_32
    return _EVENT_SIZE_64


def pack_event(typ: int, code: int, val: int, size: int = _EVENT_SIZE_64) -> bytes:
    """一个 input_event 的二进制。

    时间戳填 0：evdev 收到写入时会用当前时间重填，这里填什么都不影响。
    """
    if size == _EVENT_SIZE_32:
        return struct.pack("<iiHHi", 0, 0, typ, code, val)
    return struct.pack("<qqHHi", 0, 0, typ, code, val)


def down_events(node, px: int, py: int, size: int = _EVENT_SIZE_64) -> bytes:
    """手指按下这一帧。

    顺序按 Linux MT 协议 B：slot → tracking id → 坐标 → BTN_TOUCH → SYN。
    缺 tracking id 时很多驱动只在第一次能点响，第二次就没反应（指针没
    复位），所以 tracking / BTN_TOUCH 是"有就发"，两个都没有才只发坐标。
    """
    ev = []
    if ABS_MT_SLOT in node["abs"]:
        ev.append(pack_event(EV_ABS, ABS_MT_SLOT, 0, size))
    if node["tracking"]:
        ev.append(pack_event(EV_ABS, ABS_MT_TRACKING_ID, 1, size))
    ev.append(pack_event(EV_ABS, ABS_MT_POSITION_X, px, size))
    ev.append(pack_event(EV_ABS, ABS_MT_POSITION_Y, py, size))
    if node["btn_touch"]:
        ev.append(pack_event(EV_KEY, BTN_TOUCH, 1, size))
    ev.append(pack_event(EV_SYN, SYN_REPORT, 0, size))
    return b"".join(ev)


def move_events(px: int, py: int, size: int = _EVENT_SIZE_64) -> bytes:
    """按住移动一帧：只改坐标，不重复发 tracking id（重复会变成新手势）。"""
    return b"".join([pack_event(EV_ABS, ABS_MT_POSITION_X, px, size),
                     pack_event(EV_ABS, ABS_MT_POSITION_Y, py, size),
                     pack_event(EV_SYN, SYN_REPORT, 0, size)])


def up_events(node, size: int = _EVENT_SIZE_64) -> bytes:
    """抬手。BTN_TOUCH 0 和 tracking id -1 缺哪个都可能让驱动卡住指针。"""
    ev = []
    if node["btn_touch"]:
        ev.append(pack_event(EV_KEY, BTN_TOUCH, 0, size))
    if node["tracking"]:
        ev.append(pack_event(EV_ABS, ABS_MT_TRACKING_ID, -1, size))
    ev.append(pack_event(EV_SYN, SYN_REPORT, 0, size))
    return b"".join(ev)


def _esc(data) -> str:
    """字节 → `\\xHH` 转义串。

    产物里只有反斜杠 / x / 十六进制，没有单引号、`$`、反引号，所以
    整段丢进 shell 的单引号里最省事，不需要再做任何转义。
    """
    return "".join("\\x%02x" % b for b in data)


def _secs(ms) -> str:
    s = ("%.3f" % (max(1, int(ms)) / 1000.0)).rstrip("0").rstrip(".")
    return s or "0.001"


def as_print_cmd(dev: str, segs) -> str:
    """把若干段 `(payload, 等待毫秒)` 拼成**一条**零 fork 的 shell 命令。

    为什么是 print 而不是 echo：echo 在 mksh 里对 `\\xHH` 的解释不保证
    （有的实现原样吐出四个字符，写进节点就是一批垃圾事件）。为什么必须
    `-n`：不加的话 print 自己补一个换行，多写 1 字节 = 一个畸形事件。
    为什么用 `>>` 而不是 `>`：对字符设备两者等价，但 `>>` 语义是"追加"，
    不会被误读成"清空设备"。
    """
    parts = []
    for data, wait in segs:
        if data:
            parts.append("print -n '%s' >> %s" % (_esc(data), dev))
        if wait:
            parts.append("sleep %s" % _secs(wait))
    return " ; ".join(parts) or "true"


def seq_tap_cmd(node, points, w: int, h: int, gap_ms: int = 60,
                hold_ms: int = 0, size: int = _EVENT_SIZE_64) -> str:
    """一串坐标 → **一条** shell 命令（点越多只多 sleep，不多 adb 往返）。

    为什么值得：一次 `adb shell` 往返实测 48ms，而点与点之间又必须留空
    —— 实测无间隔连发时后面那一下会被吞掉（键盘上最后一位没进输入框）。
    11 个数字分开点 = 11 次往返 + 11 次点间等待；合成一条 = 1 次往返。

    点间等待为什么不能省：它必须 sleep，而 `sleep` 每次 fork 一个
    /system/bin/sleep，实测约 90ms —— 这是批量点按唯一省不掉的成本。
    `gap_ms` 默认 60 是实测**能生效**的最小值，别为了"更快"改成 0。

    `hold_ms` > 0 时每个点都是长按（按下 → 等 hold_ms → 抬起）；0 就是
    按下紧接着抬起（纯点击）。最后一个点后面不再等 gap —— 没人在看它。
    """
    pts = [(int(x), int(y)) for x, y in points]
    if not pts:
        return "true"
    ax = node["abs"][ABS_MT_POSITION_X]
    ay = node["abs"][ABS_MT_POSITION_Y]
    gap = max(1, int(gap_ms or 0))
    hold = max(0, int(hold_ms or 0))
    segs = []
    for i, (x, y) in enumerate(pts):
        segs.append((down_events(node, scale(x, w, ax[0], ax[1]),
                                 scale(y, h, ay[0], ay[1]), size), 0))
        if hold:
            segs.append((b"", hold))
        segs.append((up_events(node, size), 0))
        if i != len(pts) - 1:
            segs.append((b"", gap))
    return as_print_cmd(node["dev"], segs)


def tap_cmd(node, x: int, y: int, w: int, h: int, hold: int = 0,
            size: int = _EVENT_SIZE_64) -> str:
    """一次点击 / 长按，拼成一条 shell 命令（整条只付一次 adb 往返）。

    长按才需要中间那次 sleep（= 一次 fork），普通点击全程零 fork。
    单点只是 `seq_tap_cmd` 少一个点的退化情形 —— 拼装逻辑只留一份，
    免得"批量"和"单点"两条路各改一半、行为悄悄分叉。
    """
    return seq_tap_cmd(node, [(x, y)], w, h, hold_ms=hold, size=size)


def swipe_cmd(node, x1: int, y1: int, x2: int, y2: int, w: int, h: int,
              dur: int = 400, steps: int = 8, size: int = _EVENT_SIZE_64) -> str:
    """一次滑动。`input swipe` 要付一次 JVM 冷启动（实测约 900ms），
    这里把位移切成 steps 帧、帧间 sleep。

    steps 不是越大越好：每段 sleep 都 fork 一次 /system/bin/sleep，
    实测 Android 9 上 8 帧的整条命令 740ms（input swipe 同一段是 1330ms），
    再多分几帧就反过来亏了。
    """
    steps = max(2, min(int(steps or 8), 30))
    dur = max(120, int(dur or 400))
    ax = node["abs"][ABS_MT_POSITION_X]
    ay = node["abs"][ABS_MT_POSITION_Y]
    segs = [(down_events(node, scale(x1, w, ax[0], ax[1]),
                         scale(y1, h, ay[0], ay[1]), size), 0)]
    gap = max(10, dur // steps)
    for i in range(1, steps + 1):
        px = int(round(x1 + (x2 - x1) * i / float(steps)))
        py = int(round(y1 + (y2 - y1) * i / float(steps)))
        segs.append((move_events(scale(px, w, ax[0], ax[1]),
                                 scale(py, h, ay[0], ay[1]), size), gap))
    segs.append((up_events(node, size), 0))
    return as_print_cmd(node["dev"], segs)


def is_perm_error(text) -> bool:
    """输出里有没有"写不了设备节点"的痕迹。"""
    return bool(_PERM_RE.search(str(text or "")))
