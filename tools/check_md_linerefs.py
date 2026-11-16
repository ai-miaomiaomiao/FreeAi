# -*- coding: utf-8 -*-
"""md 文档里的「文件:行号」引用自检。

md/ 下几千处 `agent_modes.py:669` 这种引用，改代码一挪行就全漂，而且漂了没人报错 ——
照旧文档改代码会去改一堆已经不存在的键。这个脚本把可判定的失效项挑出来。

判据分三档，可信度依次下降：
  ① 越界    —— 行号 > 目标文件实际行数。**一定是错的**，没有歧义。
  ② 符号不合 —— 引用附近那个符号名，行号不落在它自己的定义区间内。可信：
                  区间法比邻近定义行稳得多，几行到上千行的函数体都算命中。
                  **符号怎么选**见 `_pick_symbols`：先取引用左侧最近的、认得
                  出是符号的那个，左侧一个都认不出才往右看；认得这层别名
                  `remote_fetch` → `agent_actions` 里的 `_t_remote_fetch`，
                  也认得 `agent_actions._auto_check`
                  这种带模块前缀的写法（取末段）。以前把整行的反引号词全塞进去
                  逐个判，`remote_fetch` 那条引用被行尾的 `execute` 判成
                  漂移，这是上一版最大的误报源。
                  **排除使用点**：引用覆盖的那几行正文里出现过符号名，说明指
                  的是用到它的地方（`MAX_NOTES` 定义在 :94、截断发生在 :695），
                  不算漂移。
  ③ 需人工  —— 同一行有多个引用、或带裸 `:1971` 续引，符号到底对应哪一个
                 分不清，只列出来不判定。

`__init__.py` 裸名（不带插件目录）单独标记跳过：18 个同名文件、5~5111 行，
猜哪个都是错的，只能靠人看上下文。

用法：
    python tools/check_md_linerefs.py            # 全部报告
    python tools/check_md_linerefs.py --strict    # 有越界则退出码 1
    python tools/check_md_linerefs.py --only ①   # 只看某一档（①/②/③）
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MD_DIR = os.path.join(ROOT, "md")

# 索引整个 web/ 但不进这些目录：.ai 里是会话和日志、ffmpeg 是几百 MB 的二进制
SKIP_DIRS = {".ai", ".svn", ".git", "__pycache__", "ffmpeg", "node_modules", ".idea"}

REF_RE = re.compile(
    r"([A-Za-z0-9_./\\\-]+\.(?:py|json|jsonl|js|html|css|md|kt|java|xml|bat|sh|gradle|txt|log))"
    r":(\d+)(?:\s*-\s*(\d+))?"
)
# 反引号里的符号名。允许中间带点（`agent_actions._auto_check` 这种带模块前缀的
# 写法在 md 里很常见），取最后一段当符号名。长度 >=3 是为了滤掉 `0`、`x`、
# 以及被连带的 `agent_modes.py`（末段是 `py`，长度 2，会被滤掉）。
SYM_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_.]*[A-Za-z0-9_])`")
# 裸 `:1971`（不带文件名的续引）。前面不能是文件名/数字，否则会把
# `agent_modes.py:669` 的尾巴和 `12:34`、`:9400` 端口号也算进来。
BARE_RE = re.compile(r"(?<![A-Za-z0-9_./\\]):(\d+)")
DEF_RE = re.compile(r"^(\s*)(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)")
CONST_RE = re.compile(r"^([A-Z_][A-Z0-9_]{2,})\s*[:=]")

CODE_EXT = {".py", ".js", ".kt", ".java", ".css", ".xml", ".gradle", ".sh", ".bat"}
CONST_SLACK = 3          # 常量只占一行，允许 ±3 的邻近写法


def norm(p):
    return p.replace("\\", "/").lower()


def build_index():
    """basename -> [绝对路径]，用来把 `agent_modes.py` 这种短名解析成真实文件。"""
    idx = {}
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in files:
            idx.setdefault(f.lower(), []).append(os.path.join(base, f))
    return idx


class SrcFile(object):
    """一个源文件的行数和符号区间表。只解析一次，几千处引用共用。"""

    def __init__(self, path):
        self.path = path
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                self.lines = fh.read().split("\n")
        except OSError:
            self.lines = []
        # 按 read_file 的行号口径算：结尾换行不算多一行，否则整篇引用的
        # 「最后一行」会被误判成越界（实测 debug.json 就差了这 1 行）
        self.total = len(self.lines)
        if self.lines and self.lines[-1] == "" and self.total > 1:
            self.total -= 1
        self.ranges = {}      # 符号名 -> (起, 止)，同一名字取第一个定义
        self.consts = {}      # 单行常量名 -> 行号
        self._use_cache = {}  # 符号名 -> 出现过它的行号集合，用到才算（见 use_lines）
        if os.path.splitext(path)[1].lower() != ".py":
            return
        marks = []
        for i, line in enumerate(self.lines, 1):
            m = DEF_RE.match(line)
            if m:
                marks.append((i, m.group(2), len(m.group(1))))
                continue
            m = CONST_RE.match(line)
            if m:
                # `X = {` / `X = [` 这种多行字面量必须当区间，不能当单行常量：
                # 引用经常指向字典体的中间（`web_agent.py:114` 指的是 `DEFAULTS`
                # 里的 `endpoints` 那一行），按 ±CONST_SLACK 判会整片报成漂移。
                span = self._block_range(i, line, m.end())
                if span:
                    self.ranges.setdefault(m.group(1), span)
                else:
                    self.consts.setdefault(m.group(1), i)
        for i, (line, name, indent) in enumerate(marks):
            end = self.total
            for line2, _n2, indent2 in marks[i + 1:]:
                if indent2 <= indent:      # 嵌套函数归它的父函数，方法归类之后的下一个
                    end = line2 - 1
                    break
            self.ranges.setdefault(name, (line, end))

    def _block_range(self, i, line, from_col):
        """`X = {` / `X = [` 这种多行字面量的 (起, 止)；单行的返回 None。

        为什么必须分出来：`DEFAULTS = {` 后面整个字典体都归它，而引用经常指向
        字典体的中间。当单行常量按 ±CONST_SLACK 判，整片都会被报成漂移 ——
        实测 `DEFAULTS → @99` 就是这么来的。只认**顶格**的收括号：缩进的那个
        属于嵌套结构，外层的还在后面，认错了区间就变成把后面几千行都算进去。
        """
        rest = line[from_col:]
        pos = [rest.index(c) for c in "{[(" if c in rest]
        if not pos:
            return None
        start = min(pos)
        closer = {"{": "}", "[": "]", "(": ")"}[rest[start]]
        if closer in rest[start + 1:]:
            return None                  # 同一行就闭合了 → 当单行常量
        for j in range(i + 1, self.total + 1):
            if self.lines[j - 1][:1] == closer:
                return (i, j)
        return None

    def use_lines(self, sym):
        """出现过这个符号名的行号集合。

        只在判定 miss 之后才算（几千处引用全建表没必要），按符号名缓存：
        真正被判 miss 的只有一百多处，为它们各扫一遍文件比预建全表便宜得多。
        用途见 check_symbol 上面的"使用点"说明。
        """
        hit = self._use_cache.get(sym)
        if hit is None:
            hit = set(n for n, line in enumerate(self.lines, 1) if sym in line)
            self._use_cache[sym] = hit
        return hit

    def check_symbol(self, sym, line_no):
        """返回 (结论, 说明)。结论取 ok / miss / unknown。

        `:334` / `:347` / `:360` 这种**表格式连引**（一行里几个反引号数字，
        分别对应几个白名单集合）在 ③ 档已经按「多引用需人工」跳过，这里的
        line_no 只可能来自单引用行，不需要额外处理。
        """
        # 内置工具在 md 里一律按对外名写（`remote_fetch`、`list_dir`），
        # 实现却是 `_t_remote_fetch` / `_t_list_dir`。不认这层别名的话这种
        # 引用会判成 unknown，然后落到行尾不相干的符号上 —— 实测
        # `工具API.md:105` 就是这么被 `execute` 判成漂移的。
        if sym not in self.ranges and sym not in self.consts:
            alias = "_t_" + sym
            if alias in self.ranges or alias in self.consts:
                sym = alias
        if sym in self.ranges:
            lo, hi = self.ranges[sym]
            if lo <= line_no <= hi:
                return "ok", ""
            return "miss", "%s @%d-%d" % (sym, lo, hi)
        if sym in self.consts:
            at = self.consts[sym]
            if abs(at - line_no) <= CONST_SLACK:
                return "ok", ""
            return "miss", "%s @%d" % (sym, at)
        return "unknown", ""


def _pick_symbols(words, hit):
    """挑出这条引用可能说的是哪个符号，按可信度排序（左近 → 右近）。

    调用方遇到认不出的词会 continue，所以实际顺序是「左侧最近的那个**认识的**
    符号」优先，左侧全都不认识才轮到右侧。

    为什么不干脆只取左侧：实测只取左侧会少报 66 条真漂移（引用前面常先出现
    `src/web_agent.py`、`ask` 这类反引号词，它们不是符号，却把窗口占住）。
    为什么不干脆取整行：`remote_fetch` 那条引用会被行尾的 `execute`
    顶替 —— execute 在 agent_actions.py 里是真符号，判出来是 miss，于是
    正确的那条被改坏的假象就来了。这是上一版最大的误报源。
    """
    left = [w for w in words if w.end() <= hit.start()]
    left.sort(key=lambda w: hit.start() - w.end())
    right = [w for w in words if w.start() >= hit.end()]
    right.sort(key=lambda w: w.start() - hit.end())
    # 末段才是符号名：`agent_actions._auto_check` → `_auto_check`，
    # `agent_modes.py` → `py`（查不到，调用方当 unknown 跳过）
    return [w.group(1).split(".")[-1] for w in left + right]


def scan_md(idx, cache):
    """返回 (refs, 统计)。refs 是每一处引用的记录。"""
    refs = []
    md_files = []
    for base, dirs, files in os.walk(MD_DIR):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in files:
            if f.lower().endswith(".md"):
                md_files.append(os.path.join(base, f))
    md_files.sort()

    for path in md_files:
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                lines = fh.read().split("\n")
        except OSError:
            continue
        in_fence = False
        for i, line in enumerate(lines, 1):
            if line.strip().startswith("```") or line.strip().startswith("~~~"):
                in_fence = not in_fence
                continue
            if in_fence:                 # 代码块里的路径多半是示例，不判
                continue
            hits = list(REF_RE.finditer(line))
            if not hits:
                continue
            # 裸 `:1971` 是同行的**续引**（`（`:1971`）` 这种、沿用前一个文件名）。
            # 有续引就分不清哪个符号对应哪个行号，一律归入「需人工」——
            # 实测不加这一条会误报大量续引行（人工作业:254 那次就是）。
            bare = len(BARE_RE.findall(line)) - len(hits)
            words = list(SYM_RE.finditer(line))
            for h in hits:
                refs.append({
                    "md": path,
                    "md_line": i,
                    "text": h.group(0),
                    "name": h.group(1),
                    "line": int(h.group(2)),
                    "line2": int(h.group(3)) if h.group(3) else None,
                    "nrefs": len(hits),
                    "bare": max(0, bare),
                    "symbols": _pick_symbols(words, h),
                    "span": h.span(),
                })
    return refs, len(md_files)


def resolve(name, idx):
    """短名 -> 候选文件列表。带目录的引用优先按路径后缀精确匹配。"""
    base = os.path.basename(norm(name))
    cands = idx.get(base, [])
    if "/" in norm(name):
        suffix = norm(name)
        narrowed = [c for c in cands if norm(c).endswith(suffix)]
        if narrowed:
            return narrowed
    return cands


def main():
    only = ""
    strict = False
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--strict":
            strict = True
        elif a == "--only" and i + 1 < len(argv):
            only = argv[i + 1]

    if not os.path.isdir(MD_DIR):
        print("找不到 md 目录：%s" % MD_DIR)
        return 2

    idx = build_index()
    cache = {}
    refs, n_md = scan_md(idx, cache)

    out_of_range = []     # ①
    mismatch = []         # ②
    manual = []           # ③
    ambiguous = []        # 裸 __init__.py 之类，无法定文件
    resolved = 0
    sym_checked = 0

    for r in refs:
        cands = resolve(r["name"], idx)
        if len(cands) != 1:
            ambiguous.append(r)
            continue
        path = cands[0]
        resolved += 1
        if path not in cache:
            cache[path] = SrcFile(path)
        src = cache[path]

        top = r["line2"] or r["line"]
        if top > src.total:
            out_of_range.append((r, src, top))
            continue

        if r["nrefs"] > 1 or r["bare"]:
            manual.append((r, src))
            continue

        sym_checked += 1
        verdict, note = "unknown", ""
        lo = max(1, r["line"])
        hi = min(r["line2"] or r["line"], src.total)
        for sym in r["symbols"]:
            v, n = src.check_symbol(sym, r["line"])
            if v == "unknown":
                continue                      # 行内没有能认的符号名，不猜
            if v == "ok":
                verdict, note = "ok", ""
                break
            # 引用可能指**使用点**而不是定义点（例如「`MAX_NOTES` 定义在 :94、
            # 截断发生在 :695」—— 695 那行里出现过 MAX_NOTES，却不是定义行）。
            # 这类引用判 miss 会把大量正确引用报成漂移，实测 192 条里有一批就是
            # 这么来的。判据：引用覆盖的那几行正文里出现过符号名，就算对上。
            if any(k in src.use_lines(sym) for k in range(lo, hi + 1)):
                verdict, note = "ok", ""
            else:
                verdict, note = "miss", n
            break                             # 只认最可信的那一个候选
        if verdict == "miss":
            mismatch.append((r, src, note))

    def brief(r):
        return "%s:%d  %s" % (os.path.relpath(r["md"], ROOT), r["md_line"], r["text"])

    print("md 文件 %d 篇，引用 %d 处，能定位到唯一文件 %d 处，符号可判 %d 处"
          % (n_md, len(refs), resolved, sym_checked))
    print()

    if not only or only == "①":
        print("== ① 越界（一定错） %d 处 ==" % len(out_of_range))
        for r, src, top in out_of_range:
            print("  %s  → 实际只有 %d 行（%s）"
                  % (brief(r), src.total, os.path.relpath(src.path, ROOT)))
        print()

    if not only or only == "②":
        print("== ② 行号不在符号区间内（可信） %d 处 ==" % len(mismatch))
        for r, src, note in mismatch:
            print("  %s  → %s" % (brief(r), note))
        print()

    if not only or only == "③":
        print("== ③ 一行多引用 / 带续引，需人工 %d 处 ==" % len(manual))
        for r, src in manual:
            print("  %s" % brief(r))
        print()

    print("== 其它：目标文件不唯一（歧义跳过） %d 处 ==" % len(ambiguous))
    bare_init = [r for r in ambiguous if os.path.basename(norm(r["name"])) == "__init__.py"]
    print("  其中裸 `__init__.py` %d 处（18 个同名文件，需人看上下文）" % len(bare_init))
    others = [r for r in ambiguous if r not in bare_init]
    for r in others[:20]:
        print("  %s" % brief(r))
    if len(others) > 20:
        print("  …另有 %d 处" % (len(others) - 20))

    if strict and out_of_range:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
