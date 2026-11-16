"""Windows UI Automation 封装：枚举窗口、dump 控件树、按 ref 操作控件。

## 为什么要单独一个常驻线程

UIA 是 COM 接口，`comtypes.CoInitialize()` 给的是 STA。COM 元素在 A 线程
创建、拿到 B 线程去用，轻则 `RPC_E_WRONG_THREAD`，重则直接访问违例。
而 web 服务是线程池 + 每轮请求线程不固定 —— 工具调用天然跨线程。

所以这里起一个专用 worker 线程：**所有** COM 调用都投递进去执行，
元素缓存（ref → 元素）也只在那个线程里读写。调用方拿到的只有可 pickle
的普通数据（字符串 / 整数 / dict），跨线程没有 COM 指针流出去。

## 为什么 ref 不是坐标

坐标会漂：窗口一动、滚动一下，上一轮 dump 出来的 center 就指到别的地方了。
ref 绑的是"元素本身"，执行前会先确认它还活着。真失效了就明确报错让调用方
重跑 ui，而不是照着旧坐标盲点一下 —— 后者点错一个按钮，代价比多跑一次 dump 大。

## 非 Windows

`available()` 返回 False，所有入口都返回 `err`，调用方按普通失败处理。
"""

from __future__ import annotations

import os
import queue
import threading
import time

#: 是否 Windows。整个模块的其他函数都假定它是 True。
IS_WIN = os.name == "nt"

#: 单次 dump 的元素属性访问预算（毫秒）。默认 5s：早先 1.2s 的代价是
#: 「树尾那一项永远轮不到」，菜单 / 对话框里的目标控件被截断掉了，模型据此
#: 判定"界面上没有这一项"—— 比多等几秒糟得多。调用方可用 budget 覆盖。
ATTR_BUDGET_MS = 5000

#: dump 时最多看多少个元素（FindAll 的结果可能有几千个，属性全取太贵）
MAX_SCAN = 20000

#: dump 默认列多少行 / 最多列多少行。早先硬卡 120：树尾控件（菜单项、
#: 列表底部）一律排在 limit 之后看不见。默认 400，调用方可用 limit 提到 MAX_ROWS。
DEFAULT_ROWS = 400
MAX_ROWS = 2000


def available() -> bool:
    return IS_WIN


# ---------------------------------------------------------------------------
# 窗口枚举（纯 win32，不走 COM，毫秒级）
# ---------------------------------------------------------------------------

def _proc_name(pid: int) -> str:
    """pid → exe 名；失败返回空串。"""
    try:
        import win32api
        import win32con
        import win32process
        h = win32api.OpenProcess(
            win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        try:
            return os.path.basename(
                win32process.GetModuleFileNameEx(h, 0) or "")
        finally:
            win32api.CloseHandle(h)
    except Exception:                                  # noqa: BLE001
        return ""


def _is_real_window(hwnd: int) -> bool:
    """顶层窗口里的"真窗口"：可见、有标题、不是工具窗口。"""
    import win32gui
    if not win32gui.IsWindowVisible(hwnd):
        return False
    if not win32gui.GetWindowText(hwnd).strip():
        return False
    # WS_EX_TOOLWINDOW：输入法候选框、托盘气泡这类不该算"窗口"
    if win32gui.GetWindowLong(hwnd, -20) & 0x00000080:
        return False
    return True


def list_windows(include_hidden: bool = False, max_n: int = 60) -> list:
    """枚举顶层窗口，前台排第一，其余按 Z 序。

    每项：{hwnd, title, cls, pid, proc, rect:[l,t,w,h], foreground}
    """
    if not IS_WIN:
        return []
    import win32gui
    import win32process

    fg = win32gui.GetForegroundWindow()
    out = []

    def cb(hwnd, _):
        try:
            if not (include_hidden or _is_real_window(hwnd)):
                return True
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            out.append({
                "hwnd": int(hwnd),
                "title": win32gui.GetWindowText(hwnd)[:120],
                "cls": win32gui.GetClassName(hwnd),
                "pid": int(pid),
                "proc": _proc_name(pid),
                "rect": [int(l), int(t), int(r - l), int(b - t)],
                "foreground": hwnd == fg,
                "visible": bool(win32gui.IsWindowVisible(hwnd)),
            })
        except Exception:                              # noqa: BLE001
            pass
        return True

    win32gui.EnumWindows(cb, None)
    # 前台排最前，其余保持 EnumWindows 的 Z 序（顶部窗口在前）
    out.sort(key=lambda w: (not w["foreground"],))
    return out[:max(1, int(max_n or 60))]


def pick_window(hwnd: int = 0, title: str = "") -> dict:
    """按 hwnd 或标题子串挑一个窗口。挑不到返回 {}。

    `title` 忽略大小写做子串匹配；多个命中取**最前面**（Z 序最顶）那个 ——
    用户说"那个记事本"时，他看的是最上面那个。
    """
    if not IS_WIN:
        return {}
    if hwnd:
        import win32gui
        if not win32gui.IsWindow(int(hwnd)):
            return {}
        l, t, r, b = win32gui.GetWindowRect(int(hwnd))
        import win32process
        _, pid = win32process.GetWindowThreadProcessId(int(hwnd))
        return {"hwnd": int(hwnd), "title": win32gui.GetWindowText(int(hwnd)),
                "cls": win32gui.GetClassName(int(hwnd)), "pid": int(pid),
                "proc": _proc_name(pid),
                "rect": [int(l), int(t), int(r - l), int(b - t)],
                "foreground": int(hwnd) == win32gui.GetForegroundWindow(),
                "visible": bool(win32gui.IsWindowVisible(int(hwnd)))}
    key = str(title or "").strip().lower()
    if not key:
        return {}
    for w in list_windows(include_hidden=True, max_n=200):
        if key in (w["title"] or "").lower():
            return w
    return {}


def foreground() -> dict:
    """前台窗口（拿不到返回 {}）。"""
    if not IS_WIN:
        return {}
    import win32gui
    h = win32gui.GetForegroundWindow()
    return pick_window(hwnd=int(h)) if h else {}


# ---------------------------------------------------------------------------
# UIA 工作线程
# ---------------------------------------------------------------------------

class _Worker:
    """一个常驻 STA 线程，所有 UIA 调用都在它上面跑。

    调用方式是 `call(fn)`，`fn(uia)` 在 worker 线程里执行，返回值 / 异常
    原样带回调用方线程。这样调用方写起来和普通函数没区别，也不用关心 COM。
    """

    def __init__(self):
        self._q = queue.Queue()
        self._ready = threading.Event()
        self.err = ""
        self.uia = None
        self.t = threading.Thread(target=self._loop, daemon=True,
                                  name="win-uia")
        self.t.start()
        self._ready.wait(20)

    def _loop(self):
        try:
            import comtypes
            import comtypes.client as cc
            comtypes.CoInitialize()                    # STA
            dll = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                               "System32", "UIAutomationCore.dll")
            cc.GetModule(dll)
            import comtypes.gen.UIAutomationClient as UIA
            self.uia = cc.CreateObject(UIA.CUIAutomation,
                                       interface=UIA.IUIAutomation)
            self.UIA = UIA
            _UIA_MODULE[0] = UIA
        except Exception as e:                         # noqa: BLE001
            self.err = "%s: %s" % (type(e).__name__, e)
            self._ready.set()
            return
        self._ready.set()

        while True:
            fn, box = self._q.get()
            try:
                box["r"] = fn(self)
            except Exception as e:                     # noqa: BLE001
                box["e"] = e
            finally:
                box["ev"].set()

    def call(self, fn, timeout: float = 30.0):
        if self.err:
            raise RuntimeError("UIA 初始化失败：%s" % self.err)
        box = {"ev": threading.Event()}
        self._q.put((fn, box))
        if not box["ev"].wait(timeout):
            raise TimeoutError("UIA 操作超时（%d 秒）" % int(timeout))
        if "e" in box:
            raise box["e"]
        return box.get("r")


_worker = None
_worker_lock = threading.Lock()

#: 当前 UIA 类型库模块（worker 线程初始化时填）。`_patterns_of` 要拿它
#: 做 QueryInterface，而它只在 worker 线程里被读到 —— 不存在跨线程写。
_UIA_MODULE = [None]


def _w() -> _Worker:
    global _worker
    with _worker_lock:
        if _worker is None:
            _worker = _Worker()
        return _worker


#: ref → 元素。只在 worker 线程里读写（见模块文档：COM 指针不跨线程）。
_REFS = {}
_REF_SEQ = [0]

#: 控件类型编号 → 名字（UIA_ControlTypeIds）。只收常见的，其余原样报数字。
CONTROL_TYPES = {
    50000: "Button", 50001: "Calendar", 50002: "CheckBox",
    50003: "ComboBox", 50004: "Edit", 50005: "Hyperlink",
    50006: "Image", 50007: "ListItem", 50008: "List",
    50009: "Menu", 50010: "MenuBar", 50011: "MenuItem",
    50012: "ProgressBar", 50013: "RadioButton", 50014: "ScrollBar",
    50015: "Slider", 50016: "Spinner", 50017: "StatusBar",
    50018: "Tab", 50019: "TabItem", 50020: "Text",
    50021: "ToolBar", 50022: "ToolTip", 50023: "Tree",
    50024: "TreeItem", 50025: "Custom", 50026: "Group",
    50027: "Thumb", 50028: "DataGrid", 50029: "DataItem",
    50030: "Document", 50031: "SplitButton", 50032: "Window",
    50033: "Pane", 50034: "Header", 50035: "HeaderItem",
    50036: "Table", 50037: "TitleBar", 50038: "Separator",
}
# 表里没列到的类型显示成 "ct<数字>"：宁可显示编号，也不要编一个猜的名字 ——
# 模型照着猜出来的类型名去找控件，找不到时根本不知道是名字错了。

#: 这些 pattern 说明元素"能被操作"，dump 时标出来给模型看。
_PAT_INVOKE = 10000
_PAT_VALUE = 10002
_PAT_TOGGLE = 10015
_PAT_SELECTIONITEM = 10010
_PAT_EXPANDCOLLAPSE = 10005


def _safe(getter, default=""):
    """取 COM 属性：元素可能在扫描过程中被销毁 / 不支持这个属性。"""
    try:
        v = getter()
        return default if v is None else v
    except Exception:                                  # noqa: BLE001
        return default


def _runtime_key(el) -> str:
    """元素的稳定标识：RuntimeId 拼成字符串。取不到返回空串。"""
    try:
        rid = el.GetRuntimeId()
        return ".".join(str(x) for x in rid)
    except Exception:                                  # noqa: BLE001
        return ""


def _patterns_of(el) -> tuple:
    """元素真正支持哪些可操作 pattern，以及它的当前值。返回 (pats, value)。

    这里**必须**用 QueryInterface 验证，不能只看 `GetCurrentPattern` 返回非
    None：Chromium / UWP 的元素对**任何** pattern 都会返回一个非空 IUnknown，
    只有 QI 到具体接口时才失败。只看非空的话，dump 出来每个元素都写着
    "Invoke/Value/..."，等于没有信息 —— 模型会去 Invoke 一个纯文本，
    然后拿到一个莫名其妙的错。

    顺便把 ValuePattern 的当前值读出来：输入框的"现在写了什么"只存在这里，
    Name 永远是空的（实测 Edit 控件的 CurrentName 是空串）。不读它，
    `text ref=N` 写完就没法回读确认，模型只能靠截图猜。
    """
    UIA = _UIA_MODULE[0]
    if UIA is None:
        return [], ""
    out = []
    value = ""
    try:
        p = el.GetCurrentPattern(_PAT_INVOKE)
        if p is not None:
            p.QueryInterface(UIA.IUIAutomationInvokePattern)
            out.append("Invoke")
    except Exception:                                  # noqa: BLE001
        pass
    try:
        p = el.GetCurrentPattern(_PAT_VALUE)
        if p is not None:
            vp = p.QueryInterface(UIA.IUIAutomationValuePattern)
            out.append("Value")
            value = _safe(lambda: vp.CurrentValue) or ""
    except Exception:                                  # noqa: BLE001
        pass
    return out, str(value)


def dump(hwnd: int, contains: str = "", show_all: bool = False,
         limit: int = 0, budget_ms: int = 0) -> dict:
    """把一个窗口的控件树 dump 成一张表。

    返回 {rows, total, scanned, truncated, ms, window}。
    每行是 dict：ref / type / name / value / id / center / size / offscreen /
    enabled / patterns。

    `contains` 同时匹配 name / id / **value**：输入框的 Name 永远是空的，
    只匹配 name 的话「找那个写着 xxx 的框」永远找不到。

    `limit` / `budget_ms` 传 0 = 取默认值（DEFAULT_ROWS / ATTR_BUDGET_MS）。
    `show_all` 同时放两类东西：不可操作的容器，以及**屏外元素**。
    """
    if not IS_WIN:
        return {"rows": [], "total": 0, "shown": 0, "truncated": False,
                "scanned": 0, "ms": 0, "window": {}, "err": "只支持 Windows"}
    key = str(contains or "").strip().lower()
    limit = max(1, min(MAX_ROWS, int(limit or DEFAULT_ROWS)))
    budget_ms = int(budget_ms or ATTR_BUDGET_MS)

    def job(w):
        uia = w.uia
        t0 = time.time()
        root = uia.ElementFromHandle(int(hwnd))
        if root is None:
            return {"rows": [], "total": 0, "shown": 0, "truncated": False,
                    "ms": 0, "window": {}, "err": "窗口不可访问（已关闭？）"}
        els = root.FindAll(4, uia.CreateTrueCondition())   # Descendants
        total = els.Length
        rows = []
        truncated = False
        scanned = 0
        for i in range(total):
            if scanned >= MAX_SCAN or (time.time() - t0) * 1000 > budget_ms:
                truncated = True
                break
            el = els.GetElement(i)
            scanned += 1
            name = _safe(lambda: el.CurrentName).strip()
            aid = _safe(lambda: el.CurrentAutomationId)
            ct = _safe(lambda: el.CurrentControlType, 0)
            off = bool(_safe(lambda: el.CurrentIsOffscreen, False))
            en = bool(_safe(lambda: el.CurrentIsEnabled, True))
            r = _safe(lambda: el.CurrentBoundingRectangle, None)
            if r is None:
                box = (0, 0, 0, 0)
            else:
                box = (r.left, r.top, r.right - r.left, r.bottom - r.top)
            w_, h_ = box[2], box[3]
            tname = CONTROL_TYPES.get(ct, "ct%s" % ct)

            # 默认只留"有信息量"的元素：有名字或 id、有实际面积。
            # 容器 / 布局 Pane 漫天都是，全列出来只会把真正的按钮挤出预算。
            # 屏外元素：只有 all=1 才保留。菜单项 / 滚出视区的列表项都挂在
            # 视区外，早先无条件丢弃 —— 于是"菜单明明展开着，控件表里却没有它"。
            if w_ <= 0 or h_ <= 0:
                continue
            if off and not show_all:
                continue
            pats, val = _patterns_of(el)
            if key:
                hay = "%s\n%s\n%s" % (name.lower(), aid.lower(), val.lower())
                if key not in hay:
                    continue
            elif not show_all and not name and not aid:
                continue

            if len(rows) >= limit:
                truncated = True
                break
            if not show_all and not pats and tname in ("Pane", "Group",
                                                       "Custom", "Image"):
                # 既不可操作、又只是个容器 —— 不列（除非 show_all）
                continue

            _REF_SEQ[0] += 1
            ref = _REF_SEQ[0]
            _REFS[ref] = el
            rows.append({
                "ref": ref, "type": tname, "name": name[:80],
                "id": aid[:60], "value": val[:200],
                "center": [box[0] + w_ // 2, box[1] + h_ // 2],
                "size": [w_, h_],
                "offscreen": off, "enabled": en, "patterns": pats,
            })
        return {"rows": rows, "total": int(total), "shown": len(rows),
                "truncated": truncated,
                "ms": int((time.time() - t0) * 1000), "window": {}, "err": ""}

    try:
        return _w().call(job)
    except Exception as e:                             # noqa: BLE001
        return {"rows": [], "total": 0, "shown": 0, "truncated": False,
                "ms": 0, "window": {}, "err": "%s: %s" % (type(e).__name__, e)}


def _ref_el(ref: int):
    """取 ref 对应的元素；不在就抛。只在 worker 线程里调。"""
    el = _REFS.get(int(ref))
    if el is None:
        raise KeyError("ref=%s 不存在（ui 重新 dump 过？ref 只在最近几次 dump 内有效）"
                       % ref)
    return el


def act(ref: int, how: str = "", value: str = "") -> dict:
    """按 ref 操作控件：invoke / toggle / focus / value。

    `how` 为空时自动挑：能 Invoke 就 Invoke，否则能 Toggle 就 Toggle。
    返回 {ok, how, err}。
    """
    if not IS_WIN:
        return {"ok": False, "how": "", "err": "只支持 Windows"}

    def job(w):
        el = _ref_el(ref)
        UIA = w.UIA
        plans = []
        h = (how or "").strip().lower()
        if h in ("invoke", ""):
            plans.append(("invoke", _PAT_INVOKE, "IUIAutomationInvokePattern"))
        if h in ("toggle", ""):
            plans.append(("toggle", _PAT_TOGGLE, "IUIAutomationTogglePattern"))
        if h in ("select", ""):
            plans.append(("select", _PAT_SELECTIONITEM,
                          "IUIAutomationSelectionItemPattern"))
        if h in ("expand", ""):
            plans.append(("expand", _PAT_EXPANDCOLLAPSE,
                          "IUIAutomationExpandCollapsePattern"))
        if h in ("value", ""):
            plans.append(("value", _PAT_VALUE, "IUIAutomationValuePattern"))
        if h == "focus":
            el.SetFocus()
            return {"ok": True, "how": "focus", "err": ""}

        last = ""
        for nm, pid, itf in plans:
            try:
                p = el.GetCurrentPattern(pid)
                if p is None:
                    last = "%s 不支持" % nm
                    continue
                p = p.QueryInterface(getattr(UIA, itf))
                if nm == "invoke":
                    p.Invoke()
                elif nm == "toggle":
                    p.Toggle()
                elif nm == "select":
                    p.Select()
                elif nm == "expand":
                    p.Expand()
                elif nm == "value":
                    if not p.CurrentIsReadOnly:
                        p.SetValue(str(value or ""))
                    else:
                        last = "输入框是只读的"
                        continue
                return {"ok": True, "how": nm, "err": ""}
            except Exception as e:                     # noqa: BLE001
                last = "%s: %s" % (nm, e)
        return {"ok": False, "how": "", "err": last or "没有可用的操作方式"}

    try:
        return _w().call(job)
    except Exception as e:                             # noqa: BLE001
        return {"ok": False, "how": "",
                "err": "%s: %s" % (type(e).__name__, e)}


def owner_hwnd(ref: int) -> int:
    """ref 元素所属的顶层窗口句柄（沿 UIA 父链走到 Window 类型）。

    为什么不用 `WindowFromPoint(center)`：那个拿的是**屏幕上盖在上面**的
    窗口。目标窗口被别的窗口挡住时（桌面上这是常态），反查出来的完全是
    另一个程序，focus 就会把用户正在用的窗口抬到前台。
    """
    if not IS_WIN:
        return 0

    def job(w):
        el = _ref_el(ref)
        UIA = w.UIA
        walker = w.uia.ControlViewWalker
        cur = el
        for _ in range(40):
            if cur is None:
                break
            try:
                if cur.CurrentControlType == 50032:       # Window
                    h = cur.CurrentNativeWindowHandle
                    if h:
                        return int(h)
            except Exception:                             # noqa: BLE001
                pass
            try:
                cur = walker.GetParentElement(cur)
            except Exception:                             # noqa: BLE001
                break
        try:
            return int(el.CurrentNativeWindowHandle or 0)
        except Exception:                                 # noqa: BLE001
            return 0

    try:
        return _w().call(job) or 0
    except Exception:                                     # noqa: BLE001
        return 0


def element_rect(ref: int) -> dict:
    """ref 对应的元素现在的矩形 / 是否还活着。"""
    if not IS_WIN:
        return {}

    def job(w):
        el = _ref_el(ref)
        r = el.CurrentBoundingRectangle
        return {"ok": True,
                "rect": [int(r.left), int(r.top),
                         int(r.right - r.left), int(r.bottom - r.top)],
                "center": [int((r.left + r.right) // 2),
                           int((r.top + r.bottom) // 2)],
                "name": _safe(lambda: el.CurrentName),
                "offscreen": bool(_safe(lambda: el.CurrentIsOffscreen, False))}

    try:
        return _w().call(job)
    except Exception as e:                             # noqa: BLE001
        return {"ok": False, "err": "%s: %s" % (type(e).__name__, e)}


def clear_refs() -> int:
    """清掉 ref 缓存，返回清掉的个数。"""
    n = len(_REFS)
    _REFS.clear()
    return n
