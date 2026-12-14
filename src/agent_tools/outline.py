# -*- coding: utf-8 -*-
"""抽「声明在第几行」的骨架，给大文件先用一眼。

read_file 只能按 offset 分段读：七千行的文件要找某个方法，只能猜行号翻几次。
这里把 class / def / fun / function / #define / md 标题连行号一次列出来，
模型看完骨架再决定读哪一段，省的是往返轮次。

**不做 IO**：文本由调用方读好传进来（本地读盘、远程 SFTP 都能喂同一份），
所以正则只有一处、单测不用建文件。

规则按扩展名分开写，不合成一条大正则：Java 的 `public void foo()` 和 JS 的
`const foo = () =>` 形状差得远，合成一条要么漏一半，要么把每行赋值都捞进来。
"""

from __future__ import annotations

import re

#: 每类文件一组 (类别, 正则)。开头用命名组 `ind` 拿缩进（还原层级），
#: `name` 拿名字 —— 名字组的定义位置各语言不同，靠命名组省掉「第几组」的约定。
_RAW_RULES = {
    "py": [
        ("class", r"^(?P<ind>[ \t]*)class\s+(?P<name>[A-Za-z_]\w*)"),
        ("def", r"^(?P<ind>[ \t]*)(?:async\s+)?def\s+(?P<name>[A-Za-z_]\w*)"),
    ],
    "js": [
        ("class", r"^(?P<ind>[ \t]*)(?:export\s+)?(?:default\s+)?"
                  r"(?:abstract\s+)?class\s+(?P<name>\w+)"),
        ("function", r"^(?P<ind>[ \t]*)(?:export\s+)?(?:default\s+)?"
                     r"(?:async\s+)?function\s*\*?\s*(?P<name>\w+)"),
        # 箭头函数 / 函数表达式：`const foo = (a) =>` / `const foo = async function`
        ("function", r"^(?P<ind>[ \t]*)(?:export\s+)?(?:const|let|var)\s+"
                     r"(?P<name>\w+)\s*=\s*(?:async\s*)?(?:function\b|\()"),
    ],
    "java": [
        ("type", r"^(?P<ind>[ \t]*)(?:@\w+\s*)*"
                 r"(?:(?:public|private|protected|internal|open|final|abstract|"
                 r"static|data|sealed|inner|annotation|enum)\s+)*"
                 r"(?:class|interface|enum|object|record|@interface)\s+(?P<name>\w+)"),
        # Kotlin：`override suspend fun foo(`
        ("fun", r"^(?P<ind>[ \t]+)(?:@\w+\s*)*"
                r"(?:(?:public|private|protected|internal|open|final|abstract|"
                r"override|suspend|inline|operator|infix|tailrec|external)\s+)*"
                r"fun\s+(?:<[^>]*>\s*)?(?:[\w.<>?, ]+\.)?(?P<name>\w+)\s*\("),
        # Java：`public static String foo(`，修饰符至少要有一个 —— 没有修饰符的
        # 行在 Java 里几乎都是调用，放进来会把整个方法体淹掉。
        ("method", r"^(?P<ind>[ \t]+)(?:(?:public|private|protected|static|final|"
                   r"abstract|synchronized|native|default)\s+)+"
                   r"[\w<>\[\],.\s?]{1,60}?\b(?P<name>\w+)\s*\("),
    ],
    "c": [
        ("define", r"^(?P<ind>[ \t]*)#\s*define\s+(?P<name>\w+)"),
        ("func", r"^(?P<ind>[ \t]*)(?:[\w]+[\s*&]+)+[\w*&]+\s+(?P<name>\w+)\s*\("),
    ],
    "md": [
        ("h1", r"^(?P<ind>#{1}\s+)(?P<name>\S.*)$"),
        ("h2", r"^(?P<ind>#{2}\s+)(?P<name>\S.*)$"),
        ("h3", r"^(?P<ind>#{3}\s+)(?P<name>\S.*)$"),
    ],
}

_EXT_ALIAS = {
    ".py": "py", ".pyw": "py",
    ".js": "js", ".mjs": "js", ".cjs": "js", ".jsx": "js",
    ".ts": "js", ".tsx": "js", ".vue": "js",
    ".java": "java", ".kt": "java", ".kts": "java", ".aidl": "java",
    ".c": "c", ".h": "c", ".cc": "c", ".cpp": "c", ".cxx": "c", ".hpp": "c",
    ".md": "md",
}

#: C/C++ 那条函数正则太松，靠这张表把控制流关键字滤掉。
_C_NOT_NAME = frozenset({
    "if", "for", "while", "switch", "return", "sizeof", "else", "do", "case",
    "defined", "and", "or", "not", "typedef", "struct", "union", "enum",
})

_RULES = {k: [(kind, re.compile(rx)) for kind, rx in v]
          for k, v in _RAW_RULES.items()}

#: 名字最长留多少字符：md 标题可能一整句，骨架里占的位不值得。
_NAME_MAX = 60


def family(ext: str) -> str:
    """扩展名（带不带点都行）→ 规则组名；不认识的返回空串。"""
    e = str(ext or "").strip().lower()
    if e and not e.startswith("."):
        e = "." + e
    return _EXT_ALIAS.get(e, "")


def symbols(text: str, ext: str) -> list:
    """抽声明行，返回 `[{line, indent, kind, name}]`，按行号升序。

    `line` 从 1 开始（和 read_file 的行号一致，模型能直接拿去做 offset）。
    `indent` 是原行的缩进字符数，调用方按它还原层级。
    """
    rules = _RULES.get(family(ext))
    if not rules or not text:
        return []
    out = []
    for lineno, line in enumerate(str(text).splitlines(), 1):
        if not line.strip():
            continue
        for kind, rx in rules:
            m = rx.match(line)
            if not m:
                continue
            name = (m.group("name") or "").strip()
            if not name:
                break
            if kind in ("func", "method", "fun") and name in _C_NOT_NAME:
                break
            out.append({
                "line": lineno,
                "indent": len(m.group("ind").expandtabs(4)),
                "kind": kind,
                "name": name[:_NAME_MAX],
            })
            break
    return out