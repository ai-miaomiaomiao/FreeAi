"""把 search_text 的命中按源码结构展开成整段（KDoc + 函数体）。

只回「文件:行: 那一行的文本」对 java / kt 太亏：一行的签名承载不了信息量，
@param、副作用、踩过的坑全在 KDoc 里，函数体的分支出入也不在签名上。模型
拿到一行只能再 read_file 一次，白花一趟往返。

这里按后缀分派 handler：命中的是哪一行，就把**包住它的那个函数整段**取出来。

为什么单独成一个内核模块：这套括号配平逻辑既被 agent_actions 用，也被
code_search 插件用，而内核从不 import 插件（插件 → 内核是单向的）。所以纯
文本解析放在这里，插件反向 import，两边不再各维护一份。
"""

from __future__ import annotations

import os
import re

_ASCII = re.ASCII

_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_STR_DQ_RE = re.compile(r'"(?:\\.|[^"\\])*"')
_STR_SQ_RE = re.compile(r"'(?:\\.|[^'\\])*'")
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)

_TYPE_KW_ALL_RE = re.compile(
    r"\b(class|interface|enum|object|record|trait|struct)\b", _ASCII)

#: 一行函数声明：`<修饰符>… <返回类型> 名字(`。Kotlin 的 `fun` 会被当成返回
#: 类型那一格，实际正则不关心这个 —— 只取括号前那个标识符当名字。
FUNC_DECL_RE = re.compile(
    r"^\s*(?:@\w+(?:\([^)]*\))?\s*)*"
    r"(?:public|private|protected|internal|static|final|abstract|synchronized|native|"
    r"override|open|suspend|inline|external|operator|infix|tailrec|expect|actual|default|\s)*"
    r"[\w<>\[\],?.]{1,60}\s+(\w+)\s*\(", _ASCII)

#: 关键字后面跟括号，长得像函数声明但不是声明。
NOT_A_FUNC = {"if", "else", "for", "while", "switch", "catch", "return", "new",
              "throw", "super", "this", "when", "do", "try", "finally"}

#: Kotlin 的 `fun` 声明单独一条：`FUNC_DECL_RE` 认不出 `fun Foo.bar(`
#: （接收者 `Foo.` 和名字之间没有空格，不符合「类型 空格 名字」）。
_KT_FUN_RE = re.compile(
    r"^\s*(?:@\w+(?:\([^)]*\))?\s*)*"
    r"(?:(?:public|private|protected|internal|open|override|suspend|inline|"
    r"operator|infix|tailrec|external|abstract|final|actual|expect)\s+)*"
    r"fun\s+(?:<[^>]{1,80}>\s*)?(?:[\w.]{1,60}\.)?(\w+)\s*\(", _ASCII)


def is_comment_line(t) -> bool:
    s = str(t or "").strip()
    return s.startswith("*") or s.startswith("//") or \
        s.startswith("/*") or s.startswith("*/")


def brace_delta(t) -> int:
    """一行的花括号净增（`}` 为正、`{` 为负）。

    先把字符串字面量与注释剥掉 —— 否则 `Log.d(TAG, "…{…}")` 这类行会把深度
    算歪，深度一歪就认不出「我在哪个类/函数里」。
    """
    s = str(t or "")
    s = _STR_DQ_RE.sub('""', s)
    s = _STR_SQ_RE.sub("''", s)
    s = _LINE_COMMENT_RE.sub("", s)
    s = _BLOCK_COMMENT_RE.sub("", s)
    return s.count("}") - s.count("{")


def type_decl_name(line) -> str:
    """取一行里类型声明的名字。

    找**最后一个**关键字再取它后面的标识符 —— 这样 `enum class Step` /
    `data class Foo` / `sealed class Bar` 得到的是 `Step` / `Foo` / `Bar`，
    而不是把 `class` 当成名字。
    """
    if not line:
        return ""
    end = -1
    for m in _TYPE_KW_ALL_RE.finditer(str(line)):
        end = m.end()
    if end < 0:
        return ""
    m = re.match(r"^\s+([A-Za-z_$][\w$]*)", str(line)[end:], _ASCII)
    return m.group(1) if m else ""


def opens_block(lines, i, t) -> bool:
    """这一行声明的类型/函数是不是**真的开了一段块**（后面还有内容包住我）。

    只认名字不够：`data class BlockInfo(val a: Int, val b: Foo?)` 这种单行
    声明没有 `{`，它下面什么都不包；`enum class Step {` 才开块。`{` 也可能
    在下一行（Kotlin 常见的 `class Foo(` / `) {` 换行写法）。
    """
    d = brace_delta(t)
    if d < 0:                            # 本行有未闭合的 `{`
        return True
    if d > 0:
        return False
    for j in range(i + 1, min(len(lines), i + 4)):
        s = str(lines[j] or "").strip()
        if not s or is_comment_line(s):
            continue
        return s.startswith("{")
    return False


class Block:
    """一处可以整段回灌的源码结构。行号全 0-based，输出时 +1。"""

    __slots__ = ("name", "cls", "decl", "start", "end")

    def __init__(self, name, cls, decl, start, end):
        self.name = name
        self.cls = cls
        self.decl = decl          # 函数声明那一行
        self.start = start        # 含 KDoc 的起始行
        self.end = end

    @property
    def label(self) -> str:
        return f"{self.cls}.{self.name}" if self.cls else self.name

    @property
    def length(self) -> int:
        return self.end - self.start + 1


class CBraceHandler:
    """花括号配平的通用实现，java / kt 共用，子类只换声明识别。"""

    exts = ()

    # ---------------------------------------------------------------- 声明识别
    def decl_name(self, line) -> str:
        m = FUNC_DECL_RE.match(str(line or ""))
        if not m:
            return ""
        name = m.group(1)
        if name in NOT_A_FUNC:
            return ""
        # `return doSomething(` / `new Foo(` 也会匹配到正则，靠关键字挡掉
        if re.search(r"\b(return|throw|new)\b", str(line)):
            return ""
        return name

    # ---------------------------------------------------------------- 向上找
    def find_decl(self, lines, idx):
        """从 idx 向上找**仍然包住**它的最近函数声明 → (行号, 名字)。"""
        total = len(lines or [])
        if not total:
            return -1, ""
        start = min(max(int(idx), 0), total - 1)
        depth = 0
        for i in range(start, max(-1, start - 300), -1):
            t = lines[i]
            if not t or is_comment_line(t):
                continue
            before = depth
            if i != start:
                # 命中行自己的开括号属于「我所在的块」，不计入，否则深度偏移一格
                depth += brace_delta(t)
            # before > 0 = 上面已经有未被抵消的 `}`，说明早就走出这一层了。
            # 不能要求 before == 0：命中在 `if (x) {` 里时，这一行的 `{` 会让
            # 深度变成负数，外层函数声明就永远判不到（`return false;` 掉回原样）。
            if before > 0:
                continue
            name = self.decl_name(t)
            # `void noBody();` 这种接口/抽象方法没有花括号，只有命中**落在它自己
            # 那一行**时才认它 —— 它包不住下面任何代码，放宽到"往上任意一行"会
            # 让 60 行外的一个 native 声明抢走本该属于外层方法的命中。
            if name and (opens_block(lines, i, t) or
                         (i == start and str(t).strip().endswith(";"))):
                return i, name
        return -1, ""

    def find_kdoc(self, lines, decl):
        """声明行正上方那段 `/** … */` 的起始行；没有就 -1。

        中间可能夹注解（`@Override`、`@SuppressWarnings(...)`），要跨过去 ——
        否则 java 里每个重写方法都拿不到 KDoc，而这恰恰是最常被搜的那些。
        """
        i = decl - 1
        while i >= 0:
            s = str(lines[i] or "").strip()
            if not s:
                return -1            # 空行 = 这段注释不属于我
            if s.startswith("@"):
                i -= 1
                continue
            break
        if i < 0 or not str(lines[i] or "").strip().endswith("*/"):
            return -1
        j = i
        while j >= 0 and i - j <= 80:
            s = str(lines[j] or "").strip()
            if s.startswith("/**"):
                return j
            if s.startswith("/*"):
                return -1            # 普通块注释（`/* xx */`），不当 KDoc
            j -= 1
        return -1

    def find_end(self, lines, decl):
        """声明块闭合的那一行。接口/抽象方法没有花括号，结束在 `;`。"""
        total = len(lines or [])
        limit = min(total, decl + 400)
        depth = 0
        seen_open = False
        for i in range(decl, limit):
            t = lines[i]
            if i == decl and str(t or "").strip().endswith(";"):
                return decl                   # `void foo();`
            d = brace_delta(t)
            if d != 0:
                seen_open = True
            depth -= d
            if seen_open and depth <= 0:
                return i
            if not seen_open and i - decl >= 2:
                # 表达式体（`fun f() = expr`）没有花括号，别一路扫到文件尾
                return decl
        return max(decl, limit - 1)

    def enclosing_type(self, lines, idx):
        total = len(lines or [])
        if not total:
            return ""
        start = min(max(int(idx), 0), total - 1)
        depth = 0
        for i in range(start, max(-1, start - 300), -1):
            t = lines[i]
            if not t or is_comment_line(t):
                continue
            before = depth
            if i != start:
                depth += brace_delta(t)
            if before > 0:           # 同上：`if` 块里的命中也要能找回外层类
                continue
            name = type_decl_name(t)
            if name and opens_block(lines, i, t):
                return name
        return ""

    # ---------------------------------------------------------------- 对外
    def block_at(self, lines, idx):
        """命中行所在的整段；认不出来返回 None。"""
        decl, name = self.find_decl(lines, idx)
        if decl < 0:
            return None
        kdoc = self.find_kdoc(lines, decl)
        end = self.find_end(lines, decl)
        cls = self.enclosing_type(lines, decl)
        return Block(name, cls, decl, kdoc if kdoc >= 0 else decl, end)


class JavaCode(CBraceHandler):
    exts = (".java",)


class KotlinCode(CBraceHandler):
    exts = (".kt", ".kts")

    def decl_name(self, line) -> str:
        m = _KT_FUN_RE.match(str(line or ""))
        if not m:
            return ""
        name = m.group(1)
        return "" if name in NOT_A_FUNC else name


_HANDLERS = (JavaCode(), KotlinCode())


def handler_for(path):
    """按后缀挑 handler；不认识的后缀返回 None（原样返回那行）。"""
    ext = os.path.splitext(str(path or ""))[1].lower()
    for h in _HANDLERS:
        if ext in h.exts:
            return h
    return None


# ---------------------------------------------------------------------------
# 命中行 → 整段
# ---------------------------------------------------------------------------

#: 命中行是 `path:12: 文本`、上下文行是 `path-12- 文本`，两条正则都非贪婪 ——
#: Windows 的 `C:` 盘符本身带冒号，贪婪会从盘符那儿断错。
_HIT_RE = re.compile(r"^(.*?):(\d+): (.*)$", re.S)
_CTX_RE = re.compile(r"^(.*?)-(\d+)- (.*)$", re.S)

MAX_BLOCKS = 3            # 一次最多展开几段
NO_EXPAND_HITS = 10       # 命中超过这个数就不展开，只标 [类.函数]
MAX_BLOCK_LINES = 120     # 单段超过这个行数也不展开（多半命中在类声明上）


def parse_hit(line):
    """→ (path, 行号, 文本, 是否命中行)；解析不了返回 None。"""
    s = str(line or "")
    m = _HIT_RE.match(s)
    if m:
        return m.group(1), int(m.group(2)), m.group(3), True
    m = _CTX_RE.match(s)
    if m:
        return m.group(1), int(m.group(2)), m.group(3), False
    return None


def _load(path, cache):
    if path in cache:
        return cache[path]
    lines = None
    try:
        if os.path.getsize(path) <= 4 * 1024 * 1024:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
    except OSError:
        lines = None
    cache[path] = lines
    return lines


def _render(path, lines, block, hitlines, room):
    """整段的回灌文本：`行号| 源码`，行号让模型还能接着 read_file 定位。"""
    where = "、".join(str(n) for n in sorted(set(hitlines)))
    head = (f"{path}:{block.start + 1}-{block.end + 1}: [{block.label}]"
            f"（命中第 {where} 行）\n")
    rows = [f"{n + 1}| {lines[n]}" for n in range(block.start, block.end + 1)]
    body = head + "\n".join(rows)
    if len(body) <= room:
        return body
    # 预算不够先退到「KDoc + 签名」，还不够就整段放弃
    rows = [f"{n + 1}| {lines[n]}" for n in range(block.start, block.decl + 1)]
    body = head + "\n".join(rows)
    return body if len(body) <= room else ""


def expand_hits(hits, room=6000):
    """把 java/kt 的命中行换成整段，其它后缀的行原样保留。

    命中少（≤ NO_EXPAND_HITS）→ 最多展开 MAX_BLOCKS 段完整函数，这是模型
    真正想要的东西；命中多的时候展开几段纯属浪费预算，改为在每行前面挂
    `[类.函数]`：位置信息一个不丢，模型能自己判断该看哪几个。

    同一个函数里命中好几处时只贴一遍整段（块头写清命中在哪几行），其余
    命中行退回 `[类.函数]` 前缀 —— 把同一段源码贴三遍只会把预算吃光。

    `room` 是留给正文的字符数，超了先退到「KDoc + 签名」，再不行就放弃展开。
    """
    out = list(hits or [])
    parsed = [parse_hit(h) for h in out]
    hit_idx = [i for i, p in enumerate(parsed) if p and p[3]]
    if not hit_idx:
        return out

    cache = {}
    groups = {}
    order = []
    for i in hit_idx:
        path, lno, text, _ = parsed[i]
        hd = handler_for(path)
        if not hd:
            continue
        lines = _load(path, cache)
        if not lines or lno < 1 or lno > len(lines):
            continue
        block = hd.block_at(lines, lno - 1)
        if not block:
            # 不在任何函数里（类声明的 KDoc、字段、import 行）：至少把类名挂上，
            # 命中多的场景下模型靠它就能判断该看哪几个文件。
            cls = hd.enclosing_type(lines, lno - 1)
            if cls:
                out[i] = f"{path}:{lno}: [{cls}] {text}"
            continue
        key = (path, block.start, block.end)
        g = groups.get(key)
        if g is None:
            g = {"path": path, "block": block, "lines": lines,
                 "items": [], "first": i}
            groups[key] = g
            order.append(key)
        g["items"].append((i, lno))

    dense = len(hit_idx) > NO_EXPAND_HITS
    used = 0
    shown = 0
    covered = []
    # 小块先派名额：匿名内部类 / lambda 里的方法区间被外层方法包住，两块都展开
    # 等于把内层那段源码贴两遍。内层更贴近命中，外层只需要知道「命中在这个
    # 方法里」，所以先让小的占名额；大的发现被已展开的区间包住就退回前缀。
    for key in sorted(order, key=lambda k: groups[k]["block"].length):
        g = groups[key]
        block = g["block"]
        body = ""
        # 判据是「当前块把已展开的某一波包住了」：`c` 是已经贴出去的区间，
        # 它在 block 里面就说明这段源码已经出现过，再贴一遍是重复。
        duplicated = any(c[0] == g["path"] and block.start <= c[1] and c[2] <= block.end
                         for c in covered)
        if (not dense and not duplicated and shown < MAX_BLOCKS
                and block.length <= MAX_BLOCK_LINES):
            body = _render(g["path"], g["lines"], block,
                           [n for _, n in g["items"]], max(0, room - used))
        for i, lno in g["items"]:
            if body and i == g["first"]:
                out[i] = body
            elif body:
                # 整段已经把这几行包含进去了，再单独列一遍是重复烧预算；
                # 命中在哪几行由块头「命中第 … 行」交代。
                out[i] = ""
            else:
                out[i] = f"{g['path']}:{lno}: [{block.label}] {parsed[i][2]}"
        if body:
            used += len(body)
            shown += 1
            covered.append((g["path"], block.start, block.end))
            if used >= room:
                break
    return [x for x in out if x]