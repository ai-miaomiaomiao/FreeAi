"""macOS 控件树：用 osascript(JXA) 问 System Events 要界面元素。

## 为什么是 osascript，不是 pyobjc / Quartz

原生 AX API 走 `AXUIElementCopyAttributeValue`，快、字段全，但要多装
pyobjc-framework-ApplicationServices。这台机器上跑服务的是 Xcode 自带的
Python 3.9（`/Applications/Xcode.app/.../Python3.framework`），里面没有
pyobjc、也没有 Pillow；往里装 arm64 wheel 未必能匹配 macOS 27，退回源码
编译的话用户当场就用不了。而 `osascript` 是系统自带的，零依赖。

## 为什么是 JXA，不是 AppleScript

AppleScript 的 `entire contents` 本来是最省事的（一次拿整棵树），但这台
macOS 上它**返回 0 个元素**（TextEdit / Safari / Finder 全是 0），只有
`UI elements of window 1` 能拿到 8 个。整树只能自己递归 —— 而 AppleScript
写递归要在 `on handler` 之间来回传列表，慢且没法中途截断。JXA 是真正的
JS，递归、提前 return、JSON 输出都是一行的事。

## 慢在哪里，怎么压

每次属性访问都是一次跨进程 IPC。初版逐个取 role/name/value/position/size
（5 次往返），TextEdit 400 个元素要 **68 秒**；改成 `el.properties()` 一次
拿全部之后是 **23 秒**，200 个元素 / 3 层只要 6 秒。所以：

* `MAX_SCAN` 默认 400、`MAX_DEPTH` 默认 5 —— 再深就是在翻无意义的容器；
* `properties()` 一次性取，value 截断到 120 字符（TextArea 的 value 可能是
  整篇文档，几万字符全走 IPC 纯浪费）。

## 两套编号必须对齐

`tap ref=N` 要重新遍历一遍才能拿到元素对象。DFS 序遍历出来的第 N 个元素
就是 dump 时第 N 个 —— 所以 press 必须用**完全相同**的 `MAX_DEPTH`。
dump 和 press 共用 `MAX_DEPTH` 常量，改一处两边同时生效。
"""

from __future__ import annotations

import json
import subprocess
import time

OSASCRIPT = "/usr/bin/osascript"

#: 单次调用上限（秒）。JXA 遍历 400 个元素实测 23 秒，留两倍余量。
OSA_TIMEOUT = 60

#: 未授权时 osascript 的报错：错误码会变（-1719 / -1728 / -25211 都见过），
#: 但正文里一定有"辅助访问"。中文系统给的是"不允许辅助访问"，英文是
#: "is not allowed assistive access" —— 只认英文关键词的话，中文机器上
#: 这段会被当成普通报错原样吐给模型，用户根本不知道要去勾设置。
_NEED_ACCESS = ("-1719", "-25211", "assistive access", "辅助访问")
_NEED_EVENTS = ("-1743", "not authorized to send apple events",
                "未获授权发送 apple 事件", "apple 事件")

#: 一次 dump 最多展开多少个元素。Xcode / 浏览器能有 3000+ 个，全灌进正文
#: 等于把模型上下文烧掉一半，而且 95% 是无名容器。
MAX_SCAN = 400

#: 递归深度上限。dump 和 press **必须一致**，否则第 N 个元素对不上。
MAX_DEPTH = 5

#: 这些 role 才可能是「能点 / 有信息量」的。AXGroup / AXSplitGroup 这类
#: 纯容器默认不列（all=true 才列）。
_INTERESTING = {
    "AXButton", "AXCheckBox", "AXRadioButton", "AXTextField", "AXTextArea",
    "AXSearchField", "AXComboBox", "AXPopUpButton", "AXMenuItem",
    "AXMenuBarItem", "AXMenuButton", "AXLink", "AXStaticText", "AXCell",
    "AXRow", "AXSlider", "AXTabGroup", "AXDisclosureTriangle", "AXToolbar",
    "AXWindow", "AXSheet", "AXImage", "AXList", "AXOutline", "AXScrollArea",
}

#: 只有这些 role 的 value 才算"信息"。RulerMarker / ScrollBar 的 value 是
#: 0.1851… 这种内部比例值，按 value 非空就收的话，一条标尺能把整张表塞满。
_HAS_VALUE = {
    "AXTextField", "AXTextArea", "AXCheckBox", "AXRadioButton", "AXSlider",
    "AXStaticText", "AXComboBox", "AXPopUpButton", "AXMenuButton",
}

#: UI elements enabled 的缓存：每次 ui 都问一遍要多付一次进程启动。
_AX_CACHE = [None, 0.0]


def _osa(script: str, argv=None, timeout: int = OSA_TIMEOUT,
         lang: str = "") -> tuple:
    """跑一段 osascript。返回 (ok, stdout, stderr)。

    `argv` 走 `run(argv)` —— 不把 app 名拼进脚本正文，省掉转义地狱
    （进程名里带引号的情况真实存在，比如编辑器里没存过的文稿）。
    """
    cmd = [OSASCRIPT]
    if lang:
        cmd += ["-l", lang]
    cmd += ["-e", script]
    if argv:
        cmd += [str(a) for a in argv]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "", ("osascript 超时（%ds）。界面元素太多，"
                           "给 title 收窄到具体 App，或者调小 limit。" % timeout)
    except OSError as e:
        return False, "", "调不起 osascript：%s" % e
    out = (p.stdout or "").strip()
    err = (p.stderr or "").strip()
    if p.returncode != 0:
        return False, out, err
    return True, out, err


def explain(err: str) -> str:
    """把 osascript 的原始报错翻成人话 + 该点哪儿。"""
    low = (err or "").lower()
    if any(k in low for k in _NEED_ACCESS):
        return ("没有「辅助功能」权限，读不到界面元素。\n"
                "去 系统设置 → 隐私与安全性 → 辅助功能，把 **osascript** 勾上"
                "（列表里没有的话点 + 手动加 /System/Library/CoreServices/osascript，"
                "或先把终端 / 跑服务的 App 勾上）。\n"
                "改完不用重启服务，下一次调用就生效。\n原始报错：%s" % err)
    if any(k in low for k in _NEED_EVENTS):
        return ("没有「自动化」权限（控制 System Events）。\n"
                "去 系统设置 → 隐私与安全性 → 自动化，把 **osascript**（或终端 / "
                "跑服务的 App）下面的 **System Events** 勾上。\n原始报错：%s" % err)
    if "-1700" in low:
        return ("这个 App 的某段界面树转不过去（SwiftUI 应用常见，典型是"
                "「系统设置」）。已经拿到的部分照常返回；要更全就换个 App，"
                "或者直接用 action=screenshot 看画面。\n原始报错：%s" % err)
    return err


def ax_enabled(force: bool = False) -> bool:
    """辅助功能授权开了没有。缓存 60 秒 —— 用户可能正开着设置面板逐步勾。"""
    now = time.time()
    if not force and _AX_CACHE[0] is not None and now - _AX_CACHE[1] < 60:
        return bool(_AX_CACHE[0])
    ok, out, _err = _osa(
        'tell application "System Events" to get UI elements enabled', timeout=10)
    val = ok and out.strip().lower() == "true"
    _AX_CACHE[0] = val
    _AX_CACHE[1] = now
    return val


# ---------------------------------------------------------------------------
# 控件树
# ---------------------------------------------------------------------------

#: 参数：appName / maxN / maxD。空 appName = 前台进程。
#:
#: `properties()` 一次拿全部属性是这里唯一的性能命门（逐个取要 3 倍时间）。
#: 属性名在 JXA 里是小驼峰：role / name / value / position / size。
#: value 截断到 120 字符并压掉换行 —— AXTextArea 的 value 是整篇文档。
_JXA_DUMP = r'''
function run(argv) {
  var appName = argv.length ? String(argv[0]) : "";
  var maxN = argv.length > 1 ? parseInt(argv[1], 10) : 400;
  var maxD = argv.length > 2 ? parseInt(argv[2], 10) : 5;
  var se = Application("System Events");
  var t0 = Date.now();
  var proc;
  if (appName) {
    var list = se.processes.whose({ name: { _contains: appName } });
    if (!list.length) return "!" + "没有进程名含 " + appName;
    proc = list[0];
  } else {
    var f = se.processes.whose({ frontmost: true });
    if (!f.length) return "!" + "没有前台进程";
    proc = f[0];
  }
  function clip(s, n) {
    s = (s === undefined || s === null) ? "" : String(s);
    s = s.replace(/[\t\n\r]+/g, " ");
    return s.length > n ? s.slice(0, n) : s;
  }
  var rows = [];
  // 永远 push 一行：_JXA_PRESS 的 walk 对每个 kids[i] 无条件 n++ 定位，
  // 这里只要有一支 return 不 push，它之后的序号就整体偏移一位，
  // tap 会打到相邻元素上（表现是「点了没反应 / 点到别的东西」）。
  // 取不到 properties 时用空值占位：真实属性缺失一律给 0 / 空串，
  // 这类行在 dump() 里会被 keep 过滤掉（无面积且无 name），不影响显示。
  function push(el, depth) {
    var p = null;
    try { p = el.properties(); } catch (e) { p = null; }
    var pos = (p && p.position) || [0, 0];
    var sz = (p && p.size) || [0, 0];
    rows.push({
      d: depth,
      r: clip(p && p.role, 40),
      n: clip(p && p.name, 80),
      v: clip(p && p.value, 120),
      x: pos[0] | 0, y: pos[1] | 0, w: sz[0] | 0, h: sz[1] | 0
    });
  }
  function walk(el, depth) {
    if (rows.length >= maxN || depth > maxD) return;
    var kids = [];
    try { kids = el.uiElements(); } catch (e) { return; }
    for (var i = 0; i < kids.length; i++) {
      if (rows.length >= maxN) return;
      push(kids[i], depth);
      walk(kids[i], depth + 1);
    }
  }
  try { walk(proc, 0); } catch (e) { /* 某个分支转不过去，已拿到的照样返回 */ }
  var app = "";
  try { app = String(proc.name()); } catch (e) {}
  return JSON.stringify({ app: app, n: rows.length,
                          ms: Date.now() - t0, rows: rows });
}
'''

#: 参数：appName / 第几个 / maxD。遍历顺序与 _JXA_DUMP 完全一致。
#:
#: AXPress 走的是「元素的 actions 里那个 AXPress」；找不到再往下试
#: `actions.whose(...)`。两条都失败说明这个元素根本不可按（AXStaticText
#: 就常常这样），调用方回落到按坐标点。
_JXA_PRESS = r'''
function run(argv) {
  var appName = argv.length ? String(argv[0]) : "";
  var want = parseInt(argv[1], 10);
  var maxD = argv.length > 2 ? parseInt(argv[2], 10) : 5;
  var se = Application("System Events");
  var proc;
  if (appName) {
    var list = se.processes.whose({ name: { _contains: appName } });
    if (!list.length) return "!" + "没有进程名含 " + appName;
    proc = list[0];
  } else {
    var f = se.processes.whose({ frontmost: true });
    if (!f.length) return "!" + "没有前台进程";
    proc = f[0];
  }
  var hit = null, n = 0;
  function walk(el, depth) {
    if (hit || depth > maxD) return;
    var kids = [];
    try { kids = el.uiElements(); } catch (e) { return; }
    for (var i = 0; i < kids.length; i++) {
      if (hit) return;
      n++;
      if (n === want) { hit = kids[i]; return; }
      walk(kids[i], depth + 1);
    }
  }
  try { walk(proc, 0); } catch (e) {}
  if (!hit) return "!" + "界面上没有第 " + want + " 个元素（界面变过了？重跑 ui）";
  try {
    hit.actions.byName("AXPress").perform();
    return "ok";
  } catch (e1) {
    try {
      var a = hit.actions();
      for (var j = 0; j < a.length; j++) {
        if (String(a[j].name()) === "AXPress") { a[j].perform(); return "ok"; }
      }
    } catch (e2) {}
    return "!" + (e1.message || "这个元素不支持 AXPress");
  }
}
'''

#: 最近一次 dump 的结果。`tap ref=N` 靠它把 ref 换成 DFS 序号，
#: 换不到时退回缓存里的坐标。
_LAST = [{"app": "", "rows": [], "max_n": MAX_SCAN}]


def last() -> dict:
    return _LAST[0] or {"app": "", "rows": [], "max_n": MAX_SCAN}


def find_ref(ref: int) -> dict:
    for it in (last().get("rows") or []):
        if it.get("ref") == ref:
            return it
    return {}


def _short_role(role: str) -> str:
    """AXButton → button：表里省 2 个字符 x 上百行，肉眼也好认。"""
    return role[2:] if role.startswith("AX") else (role or "-")


def dump(app: str = "", show_all: bool = False, limit: int = 100,
         max_n: int = 0) -> dict:
    """枚举一个进程的界面元素。

    返回 {app, total, rows, shown, truncated, scanned, ms, err}。
    `rows` 每行：{ref, idx, role, name, value, center, size}。
    `idx` 是 DFS 序号（1 起），`tap` 拿它去重新遍历定位。
    """
    if not ax_enabled():
        return {"app": "", "total": 0, "rows": [], "shown": 0,
                "truncated": False, "scanned": 0, "need_access": True,
                "err": "没有辅助功能权限，读不到控件树"}
    limit = max(1, min(300, int(limit or 100)))
    cap = min(MAX_SCAN, int(max_n or MAX_SCAN))
    ok, out, err = _osa(_JXA_DUMP, [str(app or ""), cap, MAX_DEPTH],
                        lang="JavaScript")
    if not ok:
        return {"app": "", "total": 0, "rows": [], "shown": 0,
                "truncated": False, "scanned": 0,
                "need_access": bool(any(k in (err or "").lower()
                                        for k in _NEED_ACCESS)),
                "err": explain(err)}
    if out.startswith("!"):
        return {"app": "", "total": 0, "rows": [], "shown": 0,
                "truncated": False, "scanned": 0, "need_access": False,
                "err": explain(out[1:])}
    try:
        data = json.loads(out)
    except ValueError as e:
        return {"app": "", "total": 0, "rows": [], "shown": 0,
                "truncated": False, "scanned": 0, "need_access": False,
                "err": "控件树解析失败（%s）：%s" % (e, (out or "")[:200])}

    raw = data.get("rows") or []
    keep = []
    for i, it in enumerate(raw, 1):
        role = it.get("r") or ""
        name = it.get("n") or ""
        value = it.get("v") or ""
        w, h = int(it.get("w") or 0), int(it.get("h") or 0)
        x, y = int(it.get("x") or 0), int(it.get("y") or 0)
        # AX 对滚动文档里的元素会给负的高（TextEdit 的 AXTextArea 实测
        # h=-21823、y=22634 —— 那是文档内坐标，不是屏幕坐标）。尺寸取绝对值
        # 只为了判断"有没有面积"，同时打个标记：这种元素按坐标点一定点错。
        odd = w <= 0 or h <= 0
        w, h = abs(w), abs(h)
        area = w > 0 and h > 0
        if not show_all:
            # 默认只留"能点 / 有字 / 有面积"的：AXGroup / AXSplitGroup 这类
            # 布局容器漫天都是，全列出来会把真正的按钮挤出 limit。
            if not (area and (role in _INTERESTING or name
                              or (value and role in _HAS_VALUE))):
                continue
        elif not area:
            continue
        keep.append({"ref": 0, "idx": i, "role": role,
                     "role_short": _short_role(role), "name": name,
                     "value": value,
                     "center": (x + w // 2, y + h // 2),
                     "size": (w, h), "depth": it.get("d", 0),
                     "unreliable": bool(odd)})
    shown = keep[:limit]
    for i, it in enumerate(shown, 1):
        it["ref"] = i
    _LAST[0] = {"app": data.get("app") or "", "rows": shown,
                "max_n": cap, "keep_total": len(keep)}
    return {"app": data.get("app") or "", "total": len(raw), "rows": shown,
            "shown": len(shown), "scanned": len(raw),
            "truncated": bool(len(keep) > limit or len(raw) >= cap),
            "ms": data.get("ms") or 0, "err": ""}


def press(idx: int, app: str = "", max_n: int = 0) -> tuple:
    """按 DFS 序号做一个 AXPress。返回 (ok, err)。

    `idx` 必须来自**同一次会话**的 dump —— 界面一变（切页、弹窗）序号就错位，
    点到的会是别的控件。所以 idx 超出时明确让调用方重跑 ui。
    """
    cap = int(max_n or MAX_SCAN)
    ok, out, err = _osa(_JXA_PRESS, [str(app or ""), int(idx), MAX_DEPTH],
                        lang="JavaScript")
    if not ok:
        return False, explain(err)
    if out.startswith("!"):
        return False, explain(out[1:])
    return True, ""


_ACTIVATE = '''
on run argv
	tell application (item 1 of argv) to activate
	return "ok"
end run
'''


def activate(app: str) -> tuple:
    """把某个 App 提到前台。返回 (ok, err)。

    为什么需要它：`keystroke` 只发给**当前前台 App 的第一响应者**。跑脚本时
    前台可能是终端，字就敲进终端了 —— 实测往 TextEdit 输入文字时正是这样，
    字全落到了别处。给了 title 就先 activate，落点才确定。
    """
    if not str(app or "").strip():
        return True, ""
    ok, _out, err = _osa(_ACTIVATE, [str(app)])
    if not ok:
        return False, explain(err)
    time.sleep(0.3)          # 等窗口真正成为 key window，否则 keystroke 仍发给旧的
    return True, ""


_CLICK_AT = '''
on run argv
	set px to (item 1 of argv) as integer
	set py to (item 2 of argv) as integer
	tell application "System Events"
		click at {px, py}
	end tell
	return "ok"
end run
'''


def click_at(x: int, y: int) -> tuple:
    """按屏幕绝对坐标点一下。返回 (ok, err)。

    ⚠️ 这是 AXPress 走不通时的回落路径：AppleScript 的 `click at` 发的是
    合成事件，全屏游戏 / 部分自绘界面点了没反应。真点不动只能让用户自己点。
    """
    ok, _out, err = _osa(_CLICK_AT, [int(x), int(y)])
    return bool(ok), ("" if ok else explain(err))