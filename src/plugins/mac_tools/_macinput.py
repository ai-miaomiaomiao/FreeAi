"""Mac 键盘注入：System Events 的 keystroke / key code。

## 为什么不发 CGEvent

CGEventPost 要走 Quartz（pyobjc），这台机器上的服务 Python 3.9 没装。而
System Events 的 `keystroke` 是 AppleScript 层最简单的入口 —— 代价是它
同样需要「辅助功能」权限，而且**只发给当前前台 App**（跟 SendInput 一样，
抢焦点、会打断用户正在打的字）。返回里必须写明这一点。

## 组合键的写法

模型给的是 `ctrl+s` / `cmd+shift+z` 这种串，拆成「修饰键 + 主键」：
主键是单个字符就 `keystroke "s" using {...}`，是名字（enter / tab / f5 …）
就 `key code N using {...}`。键码表是 Carbon 的老常量，值几十年没变过。
"""

from __future__ import annotations

from . import _ax

#: macOS 虚拟键码（HIToolbox/Events.h）。只收常用的 —— 表越长越容易写错，
#: 缺的让用户给字符而不是名字。
KEY_CODES = {
    "return": 36, "enter": 36, "tab": 48, "space": 49, "esc": 53,
    "escape": 53, "delete": 51, "backspace": 51, "forwarddelete": 117,
    "up": 126, "down": 125, "left": 123, "right": 124,
    "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
}

#: 修饰键别名 → 脚本里的参数位（顺序：cmd, shift, alt, ctrl）。
_MODS = {
    "cmd": 0, "command": 0, "meta": 0, "super": 0,
    "shift": 1,
    "alt": 2, "option": 2, "opt": 2,
    "ctrl": 3, "control": 3,
}

_TYPING = '''
on run argv
	set txt to item 1 of argv
	set useCode to (item 2 of argv) as integer
	set keyNum to (item 3 of argv) as integer
	set mc to (item 4 of argv) as integer
	set ms to (item 5 of argv) as integer
	set ma to (item 6 of argv) as integer
	set mt to (item 7 of argv) as integer
	set mods to {}
	if mc is 1 then set mods to mods & {command down}
	if ms is 1 then set mods to mods & {shift down}
	if ma is 1 then set mods to mods & {option down}
	if mt is 1 then set mods to mods & {control down}
	tell application "System Events"
		if useCode is 1 then
			if mods is {} then
				key code keyNum
			else
				key code keyNum using mods
			end if
		else
			if mods is {} then
				keystroke txt
			else
				keystroke txt using mods
			end if
		end if
	end tell
	return "ok"
end run
'''


def _fire(text: str = "", code: int = 0, mods=None) -> tuple:
    m = mods or [0, 0, 0, 0]
    ok, _out, err = _ax._osa(
        _TYPING,
        [text, 1 if code else 0, int(code or 0), m[0], m[1], m[2], m[3]])
    return bool(ok), ("" if ok else _ax.explain(err))


def type_text(s: str) -> tuple:
    """逐字敲入一串字符。空串直接算成功（没什么可敲的）。"""
    if not s:
        return True, ""
    return _fire(text=str(s))


def parse_key(key: str) -> tuple:
    """`ctrl+shift+s` → (主键, [cmd, shift, alt, ctrl])。看不懂返回 (None, why)。"""
    raw = str(key or "").strip()
    if not raw:
        return None, "key 是空的"
    parts = [p for p in raw.replace(" ", "").split("+") if p]
    if not parts:
        return None, "key 是空的"
    mods = [0, 0, 0, 0]
    for p in parts[:-1]:
        idx = _MODS.get(p.lower())
        if idx is None:
            return None, ("认不出修饰键 %r。只认 cmd / shift / alt / ctrl"
                          "（例：cmd+s、ctrl+shift+z）" % p)
        mods[idx] = 1
    return parts[-1], mods


def press_key(key: str) -> tuple:
    """按一个键或组合键。返回 (ok, err)。"""
    main, mods = parse_key(key)
    if main is None:
        return False, mods
    low = main.lower()
    if low in KEY_CODES:
        return _fire(code=KEY_CODES[low], mods=mods)
    if len(main) == 1:
        return _fire(text=main, mods=mods)
    return False, ("认不出 %r。要么给单个字符（如 s），要么给键名：%s"
                   % (main, "、".join(sorted(KEY_CODES))))