"""scrcpy-server 的 control socket 协议（纯逻辑层）。

## 为什么再加一条注入路径

`print` 零 fork 路径已经把 JVM 冷启动砍掉了，剩下的成本几乎全在
「一条 `adb shell` 往返」上（实测 43~52ms，其中约 25ms 是每次新起
adb.exe 的进程创建）。要再往下走，只能**让 adb 别参与每次点击**：

    scrcpy-server 在设备上常驻 → 主机侧 adb forward 一个本地端口
    → 本地 socket 写 32 字节 INJECT_TOUCH 消息

实测同一台 demo_device_p（Android 15）：
    一次点击 = socket 写 64 字节（DOWN+UP 合一个包）≈ 0.2ms
    一次滑动 400ms = 按下 + 8 帧移动 + 抬起 ≈ 400ms（print 路 740ms）

## 协议事实（都是实测出来的，不要凭印象改）

1. **启动参数是 `key=value`，版本号是第一个位置参数，且强校验**。
   版本对不上 server 直接抛 `IllegalArgumentException: The server version
   (5.0.1) does not match the client (9.9.9)` 然后退出 —— 而 adb forward
   已经建立，客户端只会拿到一个立刻 EOF 的空连接。所以版本必须从 jar 里读
   （`jar_version`），不能瞎填。
2. **scid 必须能按十六进制解析成 int**：`abcdef01` 会报
   `NumberFormatException`（超出 int 正数范围），所以取 0x10000000~0x1FFFFFFF
   这一段 —— 既保证是 8 位十六进制（不会因为丢前导零对不上 socket 名），
   又保证不进负数。
3. **socket 名是 `scrcpy_<scid>`**（abstract socket），与参数里传的
   `scid=` 一一对应；不传 scid 就是 `scrcpy`，会和用户手动开的投屏撞车。
4. **control socket 连上后，服务端先发 64 字节 device meta**（实测内容
   `\\x00` + 设备名 + NUL 补齐）。不支持 `send_device_meta=false` 关掉它
   （5.0.1 的 server 里那个参数已经没了），所以每次都**必须读掉**再写，
   否则这 64 字节会被当成我们的消息回过去 —— 表现是"发了但什么都没发生"。
   meta 和 video 无关：`video=false` 时它照样发。
5. `video=false audio=false control=true tunnel_forward=true` 是合法的
   control-only 组合：服务端只 accept 一个 socket，那一个就是 control。
6. **客户端断开，server 进程就退出**（实测 2 秒内）。所以主机侧必须
   一直握着这个 socket，断了就得整条重建。

## 消息布局（scrcpy develop.md，共 32 字节）

    INJECT_TOUCH_EVENT
      type           u8   = 2
      action         u8   = 0 DOWN / 1 UP / 2 MOVE
      pointer_id     u64
      x, y           i32 i32
      width, height  u16 u16   屏幕像素（服务端拿它算坐标归一化）
      pressure       u16       0xFFFF = 1.0
      action_button  u32       DOWN/UP 给 1（PRIMARY），MOVE 给 0
      buttons        u32       DOWN/MOVE 给 1（按着），UP 给 0

`action_button` 和 `buttons` 分不清的后果很直接：DOWN 不给 buttons，系统
认为这是"悬停移动"，控件根本收不到点击 —— 而且日志里一切正常。

本文件**不 import 本项目其它模块**，只依赖标准库，可以脱离设备单测。
"""
import hashlib
import os
import re
import struct
import zipfile

#: control 消息类型
TYPE_TOUCH = 2

#: 触摸动作
ACTION_DOWN = 0
ACTION_UP = 1
ACTION_MOVE = 2

#: MOTION_EVENT_BUTTON_PRIMARY
BUTTON_PRIMARY = 1

#: 服务端在 control socket 上先发的 device meta 长度
META_LEN = 64

#: INJECT_TOUCH_EVENT 固定长度（1+1+8+4+4+2+2+2+4+4）
TOUCH_LEN = 32

#: scid 取值区间：8 位十六进制且为正 int（见文件头第 2 条）
_SCID_BASE = 0x10000000
_SCID_MASK = 0x0FFFFFFF

_RE_VER = re.compile(rb"(\d+\.\d+(?:\.\d+)?)")


def scid_for(serial) -> int:
    """设备序列号 → 稳定的 scid（同一台设备永远同一个值）。

    为什么要稳定：scid 决定 abstract socket 名，也决定 `adb forward` 的
    目标。每次变的话，残留的 forward 会越积越多，而 forward 是**全局**
    列表（跨工作区、跨进程都看得见）。
    """
    s = str(serial or "_default").encode("utf-8", "replace")
    h = int(hashlib.md5(s).hexdigest()[:8], 16)
    return _SCID_BASE | (h & _SCID_MASK)


def scid_hex(val: int) -> str:
    """scid → 8 位十六进制（参数和 socket 名都用它，只留一份格式）。"""
    return "%08x" % int(val)


def socket_name(val: int) -> str:
    """服务端监听的 abstract socket 名。"""
    return "scrcpy_" + scid_hex(val)


def touch_msg(action: int, x: int, y: int, w: int, h: int,
              pid: int = 0, pressure: int = 0xFFFF) -> bytes:
    """一条 INJECT_TOUCH_EVENT（32 字节）。"""
    pressed = action != ACTION_UP
    return struct.pack(
        ">BBQiiHHHII",
        TYPE_TOUCH,
        int(action),
        int(pid),
        int(x), int(y),
        int(w) & 0xFFFF, int(h) & 0xFFFF,
        int(pressure) & 0xFFFF,
        BUTTON_PRIMARY if action != ACTION_MOVE else 0,
        BUTTON_PRIMARY if pressed else 0,
    )


def tap_payload(x: int, y: int, w: int, h: int) -> bytes:
    """一次普通点击的完整 payload（DOWN+UP 合一个包，64 字节）。

    合成一个包再发：`input tap` 本身就是零时长的 DOWN→UP，系统照样认；
    分两次 send 只会多一次 syscall 和一次线程唤醒（实测中间插 50ms 的
    按住，一次点击就从 0.2ms 变成 50ms，白丢掉全部优势）。
    长按走 `touch_msg` 自己拼：那时候等的时长是用户要的，不算开销。
    """
    return (touch_msg(ACTION_DOWN, x, y, w, h)
            + touch_msg(ACTION_UP, x, y, w, h))


def is_hold(hold_ms) -> bool:
    """这次是不是长按（长按要 DOWN → 等 → UP 分三次）。"""
    try:
        return int(hold_ms or 0) > 0
    except (TypeError, ValueError):
        return False


def swipe_frames(x1: int, y1: int, x2: int, y2: int, w: int, h: int,
                 dur: int = 400, steps: int = 8):
    """一次滑动 → `[(等待秒数, payload 字节)]`。

    和 `_inject.swipe_cmd` 同一套语义（按下 → 若干帧移动 → 抬起），区别是
    帧间的等待变成**本地 sleep**：不 fork 任何进程，所以整条滑动的时间
    就是 `dur` 本身（print 路要 740ms 是因为 8 次 sleep 各 fork 一次）。

    steps 少一点更好：每帧一次 sendall + 一次 sleep，实测 8 帧在 400ms 的
    滑动里已经看不出台阶；帧太多反而会让每帧间隔小到被输入系统合并。
    """
    steps = max(2, min(int(steps or 8), 30))
    dur = max(120, int(dur or 400))
    gap = max(10, dur // steps) / 1000.0
    out = [(0.0, touch_msg(ACTION_DOWN, x1, y1, w, h))]
    for i in range(1, steps + 1):
        px = int(round(x1 + (x2 - x1) * i / float(steps)))
        py = int(round(y1 + (y2 - y1) * i / float(steps)))
        out.append((gap, touch_msg(ACTION_MOVE, px, py, w, h)))
    out.append((0.0, touch_msg(ACTION_UP, x2, y2, w, h)))
    return out


def parse_meta(data) -> str:
    """64 字节 device meta → 设备名（只用于日志和报错，认不出就返回空串）。

    实测首字节是 0x00，后面跟 UTF-8 设备名、再用 NUL 补齐。这里不假设
    "首字节一定是 0"：直接把 NUL 剥掉取第一段可打印内容，换台设备格式
    略有差别也不至于抛异常。
    """
    raw = bytes(data or b"")[:META_LEN]
    if not raw:
        return ""
    parts = [p for p in raw.split(b"\x00") if p.strip()]
    if not parts:
        return ""
    try:
        return parts[0].decode("utf-8", "replace")
    except Exception:      # noqa: BLE001
        return ""


def server_cmd(jar_remote: str, version: str, scid: int,
               log_level: str = "info") -> str:
    """设备侧起 server 的命令行（交给 `adb shell` 执行）。

    `cleanup=false`：scrcpy 默认退出时会把推上去的 jar 一起删掉，那样每次
    重建服务都得重推 700KB；我们自己的 jar 文件放在 /data/local/tmp 下，
    留着更划算。
    """
    return ("CLASSPATH=%s app_process / com.genymobile.scrcpy.Server %s "
            "log_level=%s scid=%s video=false audio=false control=true "
            "tunnel_forward=true cleanup=false"
            % (jar_remote, version, log_level, scid_hex(scid)))


def kill_cmd(scid: int) -> str:
    """只杀掉**我们自己这个 scid** 的 server。

    不按 jar 路径杀（同一个 jar 可能被别的 scid 用着，也可能用户自己开的
    投屏正好也用这个 jar）；scid 是每台设备唯一的，杀它不会误伤。
    """
    return "pkill -f 'scrcpy.Server.*scid=%s'" % scid_hex(scid)


def jar_version(path: str) -> str:
    """从 scrcpy-server 里读出服务端版本号（启动参数要用它，且强校验）。

    为什么读包而不是解析目录名：目录名是 `scrcpy-win64-v5.0.1` 这种
    "碰巧带版本"的约定，用户完全可能把目录改名成 `scrcpy`（本项目就是这么
    放的）、或者把 server 单独搬到别处。版本号在**包里**才是权威来源。

    读的顺序（都是实测出来的，别凭印象改）：

      ① `com/genymobile/scrcpy/BuildConfig.class` 的字符串常量池 ——
         只对 **.jar** 打包的 server 成立；
      ② `AndroidManifest.xml` 字符串池里 UTF-16LE 的 versionName ——
         scrcpy 3.x 起官方发的是 **classes.dex** 打包（解包 13 项，没有
         BuildConfig.class）。实测 5.0.1 的 server 里 ASCII 扫 0 命中、
         UTF-16 扫恰好 1 个 `5.0.1`；
      ③ 目录名 / 文件名的第一段版本号，再不行返回空串（上层据此判死）。

    ②的候选**必须唯一**才采用：包里还有别的版本形状的串（classes.dex 里
    躺着 AGP 的 `9.1.31`），多命中说明分不清哪个是 versionName，那还不如
    老实回落到③。
    """
    p = str(path or "").strip()
    if not p or not os.path.isfile(p):
        return ""
    try:
        with zipfile.ZipFile(p) as z:
            names = z.namelist()
            if "com/genymobile/scrcpy/BuildConfig.class" in names:
                raw = z.read("com/genymobile/scrcpy/BuildConfig.class")
                cands = [m.group(1).decode("ascii") for m in _RE_VER.finditer(raw)]
                # 版本号里点最多、长度最长的最像 "5.0.1"（常量池可能还有 "1.0"）
                cands.sort(key=lambda v: (v.count("."), len(v)), reverse=True)
                if cands:
                    return cands[0]
            if "AndroidManifest.xml" in names:
                # 二进制 XML：字符串池是 UTF-16LE，按 UTF-16 解出来再找版本形状
                txt = z.read("AndroidManifest.xml").decode("utf-16-le", "ignore")
                uniq = sorted(set(re.findall(r"\d+\.\d+\.\d+", txt)))
                if len(uniq) == 1:
                    return uniq[0]
    except Exception:      # noqa: BLE001
        pass
    m = _RE_VER.search(os.path.basename(os.path.dirname(p)).encode()) \
        or _RE_VER.search(os.path.basename(p).encode())
    return m.group(1).decode("ascii") if m else ""
