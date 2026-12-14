# -*- coding: utf-8 -*-
"""工作区数据根：`<应用根>/history/<工作区名>/`。

    本地 D:\\workspace\\demo              → history/gp/
    远程 ssh://dev@h:9400/home/dev/project   → history/gp/

两处同名时靠目录里的 `.ws` 标记改成 `gp@主机名` / `gp@local`，两份数据不会
混在一个目录里。认得出来是哪个工程，也就能直接备份、直接手改。

以前这些数据分两处：本地写 `<工作区>/.ai/`（跟着仓库走，还得挨个补 ignore），
远程写 `<应用根>/.ai/remote/<hash>`（hash 名，认不出是哪个工程）。都是用户
找不到的位置。

调用方只关心两件事：

    home(ws)             这个工作区的数据根（建好、带 `.ws` 标记）
    spot(ws, "a", "b")   数据根下面的某一项

本模块**不 import 任何本项目模块**：它被 core / 插件 / 日志各处引用，引谁都是
循环依赖。
"""

import os
import re

#: 应用根（= src 的上一级）；与 ssh_workspace.ROOT_DIR 同一个值
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
#: 所有工作区数据的根
HISTORY_DIR = os.path.join(ROOT_DIR, "history")

#: 目录名里不能出现的字符（Windows 那边不认的更多，一套用到底）
_BAD_NAME = re.compile(r'[\\/:*?"<>|\s]+')
#: 认主标记：目录里记着它属于哪个工作区。重名时靠它决定要不要加后缀
MARK_FILE = ".ws"
#: 数据根下 AI 写文档的那层（prompt 里点名让写 `md\`）
MD_SUBDIR = "md"


def _split(ws):
    """(目录名, 重名后缀)：本地取末级目录名，远程取 posix 末级 + `@主机`。"""
    t = str(ws or "").strip().replace("\\", "/").rstrip("/")
    m = re.match(r"^ssh://(?:[^@/]+@)?([^:/]+)", t)
    if m:
        name = _BAD_NAME.sub("_", t.rsplit("/", 1)[-1]).strip("._") or "remote"
        return name, "@" + _BAD_NAME.sub("_", m.group(1))
    name = _BAD_NAME.sub("_", t.rsplit("/", 1)[-1]).strip("._")
    return name or "workspace", "@local"


def _ensure(d, owner) -> str:
    """建目录 + 没标记就写标记。建不动也照样返回路径 —— 一个数据目录拉不起来，
    不值得挡住对话。

    顺手把 `md/` 也建出来：prompt 让模型把文档写到那儿，目录不存在时它得先
    自己判断要不要新建，干脆由这里建好。
    """
    try:
        os.makedirs(d, exist_ok=True)
        os.makedirs(os.path.join(d, MD_SUBDIR), exist_ok=True)
        mk = os.path.join(d, MARK_FILE)
        if not os.path.isfile(mk):
            with open(mk, "w", encoding="utf-8") as f:
                f.write(owner)
    except OSError:
        pass
    return d


def home(ws) -> str:
    """这个工作区的数据根，空白工作区返回 `""`。"""
    s = str(ws or "").strip()
    if not s:
        return ""
    try:                                  # 传进来的已经是映射过的目录 → 原样返回
        if (os.path.normcase(os.path.dirname(os.path.abspath(s)))
                == os.path.normcase(HISTORY_DIR)
                and os.path.isfile(os.path.join(s, MARK_FILE))):
            return s
    except OSError:
        pass
    name, suffix = _split(s)
    for cand in (name, name + suffix, name + suffix + "_2"):
        d = os.path.join(HISTORY_DIR, cand)
        owner = ""
        try:
            with open(os.path.join(d, MARK_FILE), "r", encoding="utf-8") as f:
                owner = f.read().strip()
        except (OSError, ValueError):
            owner = ""
        if owner and owner != s:
            continue                      # 这个目录已经是别的工程的了
        return _ensure(d, s)
    return _ensure(os.path.join(HISTORY_DIR, name + suffix + "_2"), s)


def spot(ws, *parts) -> str:
    """数据根下面的某一项：`spot(ws, "temp", "logcat")`。工作区为空 → `""`。"""
    d = home(ws)
    if not d:
        return ""
    return os.path.join(d, *[str(p) for p in parts])
