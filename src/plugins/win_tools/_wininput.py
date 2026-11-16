"""鼠标键盘注入：SendInput 封装 + 滚轮 + 拖拽。

## 为什么用 SendInput 而不是 mouse_event / keybd_event

后两个是 1990 年代的 API，微软文档明确写了"已被 SendInput 取代"：
它们有 32 位整数溢出问题、无法在同一次调用里混发鼠标和键盘事件，
而且被某些注入保护（如游戏、部分 UWP）直接忽略。SendInput 一次调用
发一串事件，原子性好得多。

## 注入会抢走用户的鼠标

这是**真实后果**，SCHEMA 里必须写明：SendInput 是"系统级"输入，等于
真有人动了鼠标 —— 用户正在打字时会被打断。所以 `_uia.act()` 能走的
就先走（Invoke / Value 不碰光标），只有 UIA 那条路走不通才回落到这里。

`PostMessage` 的那一层（不抢焦点）也在这里：给 hwnd + 屏幕坐标，
换算成客户区坐标发给窗口。它不移动光标，但**只对老式 Win32 控件有效**，
现代 UI（WPF / Chromium / UWP）多半不认 —— 所以它排第二，最后才 SendInput。
"""

from __future__ import annotations

import os
import time

IS_WIN = os.name == "nt"


def available() -> bool:
    return IS_WIN


if IS_WIN:                                             # pragma: no cover
    import ctypes
    import ctypes.wintypes as _w

    _user32 = ctypes.WinDLL("user32", use_last_error=True)

    _INPUT_MOUSE = 0
    _INPUT_KEYBOARD = 1

    _MOUSEEVENTF_MOVE = 0x0001
    _MOUSEEVENTF_LEFTDOWN = 0x0002
    _MOUSEEVENTF_LEFTUP = 0x0004
    _MOUSEEVENTF_RIGHTDOWN = 0x0008
    _MOUSEEVENTF_RIGHTUP = 0x0010
    _MOUSEEVENTF_MIDDLEDOWN = 0x0020
    _MOUSEEVENTF_MIDDLEUP = 0x0040
    _MOUSEEVENTF_WHEEL = 0x0800
    _MOUSEEVENTF_HWHEEL = 0x1000
    _MOUSEEVENTF_ABSOLUTE = 0x8000
    _MOUSEEVENTF_VIRTUALDESK = 0x4000

    _KEYEVENTF_KEYUP = 0x0002
    _KEYEVENTF_UNICODE = 0x0004
    _KEYEVENTF_SCANCODE = 0x0008

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", _w.LONG), ("dy", _w.LONG),
                    ("mouseData", _w.DWORD), ("dwFlags", _w.DWORD),
                    ("time", _w.DWORD), ("dwExtraInfo", ctypes.c_void_p)]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", _w.WORD), ("wScan", _w.WORD),
                    ("dwFlags", _w.DWORD), ("time", _w.DWORD),
                    ("dwExtraInfo", ctypes.c_void_p)]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", _w.DWORD), ("wParamL", _w.WORD),
                    ("wParamH", _w.WORD)]

    class _INPUT(ctypes.Structure):
        class _U(ctypes.Union):
            _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT),
                        ("hi", _HARDWAREINPUT)]
        _anonymous_ = ("u",)
        _fields_ = [("type", _w.DWORD), ("u", _U)]

    _user32.SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(_INPUT),
                                  ctypes.c_int]
    _user32.SendInput.restype = ctypes.c_uint

    def _send(*items) -> int:
        arr = (_INPUT * len(items))(*items)
        return int(_user32.SendInput(len(items), arr,
                                     ctypes.sizeof(_INPUT)))

    def _mouse(flags: int, dx: int = 0, dy: int = 0, data: int = 0):
        it = _INPUT(type=_INPUT_MOUSE)
        it.mi = _MOUSEINPUT(dx=dx, dy=dy, mouseData=data & 0xFFFFFFFF,
                            dwFlags=flags, time=0, dwExtraInfo=None)
        return it

    def _key(vk: int = 0, scan: int = 0, flags: int = 0):
        it = _INPUT(type=_INPUT_KEYBOARD)
        it.ki = _KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0,
                            dwExtraInfo=None)
        return it

    def dpi_aware() -> bool:
        """声明 DPI 感知（Per-Monitor V2）。

        不声明的话，在缩放 125%/150% 的屏幕上 UIA 给的坐标是**物理像素**，
        而 SetCursorPos 收的是**逻辑像素** —— 两边差一个缩放比例，界面越
        靠右/靠下偏得越多，看着"明明点的是那个按钮"却点到隔壁。
        """
        try:
            # -4 = DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
            return bool(_user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)))
        except Exception:                              # noqa: BLE001
            try:                                       # Win7/8 兜底
                return bool(_user32.SetProcessDPIAware())
            except Exception:                          # noqa: BLE001
                return False

    def screen_size() -> tuple:
        """整块虚拟屏 (x, y, w, h)。多显示器时 x/y 可能是负数。"""
        vx = _user32.GetSystemMetrics(76)
        vy = _user32.GetSystemMetrics(77)
        vw = _user32.GetSystemMetrics(78)
        vh = _user32.GetSystemMetrics(79)
        if vw <= 0 or vh <= 0:
            vw, vh, vx, vy = (_user32.GetSystemMetrics(0),
                              _user32.GetSystemMetrics(1), 0, 0)
        return int(vx), int(vy), int(vw), int(vh)

    def cursor_pos() -> tuple:
        pt = _w.POINT()
        _user32.GetCursorPos(ctypes.byref(pt))
        return int(pt.x), int(pt.y)

    def _to_abs(x: int, y: int) -> tuple:
        """屏幕绝对像素 → SendInput 的 0..65535 归一化坐标。

        注意归一化是按**整块虚拟屏**算的：多屏时副屏坐标会是负的，只按主屏
        宽度归一化会把副屏上的点全挤到主屏右边缘。
        """
        vx, vy, vw, vh = screen_size()
        ax = int(round((x - vx) * 65535.0 / max(1, vw - 1)))
        ay = int(round((y - vy) * 65535.0 / max(1, vh - 1)))
        return max(0, min(65535, ax)), max(0, min(65535, ay))

    def move(x: int, y: int) -> None:
        ax, ay = _to_abs(x, y)
        _send(_mouse(_MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE |
                     _MOUSEEVENTF_VIRTUALDESK, ax, ay))

    def click(x: int = -1, y: int = -1, button: str = "left",
              hold: int = 0, double: bool = False) -> int:
        """点一下。x/y 给 -1 就用当前光标位置。返回实际发送的事件数。"""
        if x >= 0 and y >= 0:
            move(x, y)
            time.sleep(0.02)
        b = (button or "left").lower()
        down, up = {
            "left": (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP),
            "right": (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP),
            "middle": (_MOUSEEVENTF_MIDDLEDOWN, _MOUSEEVENTF_MIDDLEUP),
        }.get(b, (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP))
        n = 0
        h = int(hold or 0)
        if h > 0:
            # 长按必须在 down 和 up 之间等，不能发完 down/up 再补一次 down
            # （那已经是两次点击了）。
            n += _send(_mouse(down))
            time.sleep(h / 1000.0)
            n += _send(_mouse(up))
            return n
        rounds = 2 if double else 1
        for _ in range(rounds):
            n += _send(_mouse(down), _mouse(up))
            if rounds > 1:
                time.sleep(0.04)
        return n

    def click_hold(x: int, y: int, ms: int = 600, button: str = "left") -> int:
        """按住 ms 毫秒再松开（长按 / 拖拽的起点）。"""
        move(x, y)
        time.sleep(0.02)
        b = (button or "left").lower()
        down, up = {
            "left": (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP),
            "right": (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP),
            "middle": (_MOUSEEVENTF_MIDDLEDOWN, _MOUSEEVENTF_MIDDLEUP),
        }.get(b, (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP))
        n = _send(_mouse(down))
        time.sleep(max(0.05, ms / 1000.0))
        n += _send(_mouse(up))
        return n

    def drag(x1: int, y1: int, x2: int, y2: int, ms: int = 400) -> int:
        """从 (x1,y1) 按住拖到 (x2,y2)。中途分步移动，一步到位会被当成点击。"""
        move(x1, y1)
        time.sleep(0.03)
        n = _send(_mouse(_MOUSEEVENTF_LEFTDOWN))
        steps = max(4, min(30, int(ms / 20)))
        for i in range(1, steps + 1):
            x = int(x1 + (x2 - x1) * i / steps)
            y = int(y1 + (y2 - y1) * i / steps)
            move(x, y)
            time.sleep(max(0.002, ms / 1000.0 / steps))
        n += _send(_mouse(_MOUSEEVENTF_LEFTUP))
        return n

    def wheel(delta: int, horizontal: bool = False) -> int:
        """滚轮。delta 正数向上/向左，一格 = 120。"""
        flag = _MOUSEEVENTF_HWHEEL if horizontal else _MOUSEEVENTF_WHEEL
        return _send(_mouse(flag, data=int(delta)))

    # -- 键盘 ---------------------------------------------------------------
    #: 组合键里的修饰键名 → (vk, 是否要先松开)
    MODIFIERS = {
        "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10,
        "win": 0x5B, "meta": 0x5B,
    }

    #: 单键名 → 虚拟键码。字母数字走 ord()，这里只列特殊键。
    KEYS = {
        "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B,
        "escape": 0x1B, "space": 0x20, "backspace": 0x08, "bs": 0x08,
        "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "ins": 0x2D,
        "home": 0x24, "end": 0x23, "pageup": 0x21, "pgup": 0x21,
        "pagedown": 0x22, "pgdn": 0x22,
        "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
        "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74,
        "f6": 0x75, "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79,
        "f11": 0x7A, "f12": 0x7B,
        "capslock": 0x14, "printscreen": 0x2C, "pause": 0x13,
        "menu": 0x5D, "apps": 0x5D,
    }

    def _vk_of(name: str) -> int:
        n = (name or "").strip().lower()
        if not n:
            return 0
        if n in KEYS:
            return KEYS[n]
        if len(n) == 1:
            return _user32.VkKeyScanW(ord(n)) & 0xFF
        return 0

    def key_combo(combo: str) -> tuple:
        """发一个组合键，如 "ctrl+s" / "alt+tab" / "enter"。返回 (ok, err)。"""
        parts = [p.strip() for p in str(combo or "").split("+") if p.strip()]
        if not parts:
            return False, "没有按键（key 参数是空的）"
        mods = []
        for p in parts[:-1]:
            vk = MODIFIERS.get(p.lower())
            if not vk:
                return False, "不认识的修饰键：%s" % p
            mods.append(vk)
        vk = _vk_of(parts[-1])
        if not vk:
            return False, "不认识的按键：%s" % parts[-1]
        items = [_key(vk=m, flags=0) for m in mods]
        items.append(_key(vk=vk, flags=0))
        items.append(_key(vk=vk, flags=_KEYEVENTF_KEYUP))
        items.extend(_key(vk=m, flags=_KEYEVENTF_KEYUP) for m in reversed(mods))
        n = _send(*items)
        return (n > 0), ("" if n > 0 else "SendInput 被拒绝（UIPI？以管理员运行的窗口不接受普通权限的输入）")

    def type_text(text: str) -> tuple:
        """按字符发文本（走 KEYEVENTF_UNICODE，不经过键盘布局）。

        比 `key_combo` 逐字拼更可靠：中文、emoji、符号都能发，
        也不受当前输入法状态影响。
        """
        s = str(text or "")
        if not s:
            return False, "没有内容（text 是空的）"
        n = 0
        for ch in s:
            code = ord(ch)
            # 需要代理对的字符要拆成两个 UTF-16 单元
            if code > 0xFFFF:
                code -= 0x10000
                units = [0xD800 + (code >> 10), 0xDC00 + (code & 0x3FF)]
            else:
                units = [code]
            for u in units:
                n += _send(_key(scan=u, flags=_KEYEVENTF_UNICODE),
                           _key(scan=u, flags=_KEYEVENTF_UNICODE |
                                _KEYEVENTF_KEYUP))
            time.sleep(0.005)
        return (n > 0), ("" if n > 0 else "SendInput 被拒绝")

    def post_click(hwnd: int, x: int, y: int) -> tuple:
        """不抢焦点的点击：把屏幕坐标换算成客户区坐标，PostMessage 给窗口。

        只对吃 WM_LBUTTONDOWN 的老式控件有效。现代 UI 框架自己画、自己
        处理消息循环，多半直接忽略 —— 所以它是降级链的第二层，不是首选。
        返回 (ok, err)。
        """
        try:
            pt = _w.POINT(int(x), int(y))
            _user32.ScreenToClient(int(hwnd), ctypes.byref(pt))
            lp = (int(pt.y) << 16) | (int(pt.x) & 0xFFFF)
            _user32.PostMessageW(int(hwnd), 0x0200, 0, lp)   # WM_MOUSEMOVE
            _user32.PostMessageW(int(hwnd), 0x0201, 1, lp)   # WM_LBUTTONDOWN
            _user32.PostMessageW(int(hwnd), 0x0202, 0, lp)   # WM_LBUTTONUP
            return True, ""
        except Exception as e:                         # noqa: BLE001
            return False, "%s: %s" % (type(e).__name__, e)

else:                                                  # pragma: no cover
    def dpi_aware() -> bool:
        return False

    def screen_size() -> tuple:
        return 0, 0, 0, 0

    def cursor_pos() -> tuple:
        return 0, 0

    def move(x: int, y: int) -> None:
        return None

    def click(x: int = -1, y: int = -1, button: str = "left",
              hold: int = 0, double: bool = False) -> int:
        return 0

    def click_hold(x: int, y: int, ms: int = 600, button: str = "left") -> int:
        return 0

    def drag(x1: int, y1: int, x2: int, y2: int, ms: int = 400) -> int:
        return 0

    def wheel(delta: int, horizontal: bool = False) -> int:
        return 0

    def key_combo(combo: str) -> tuple:
        return False, "只支持 Windows"

    def type_text(text: str) -> tuple:
        return False, "只支持 Windows"

    def post_click(hwnd: int, x: int, y: int) -> tuple:
        return False, "只支持 Windows"
