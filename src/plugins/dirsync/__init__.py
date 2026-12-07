"""目录对比 / 合并插件（`dir_sync`）。

## 这个插件解决什么

「把 A 目录的改动合并到 B 目录」——典型的两个场景：

  · 两份工程拷贝之间搬改动（老版本 → 新版本、同事的目录 → 我的目录）
  · 本地 ↔ SSH 远程工作区之间对齐（远程只能靠 SFTP，一条条手抄不现实）

`diff_text` 比的是**两段文本**，给不了「这棵目录里哪些文件不一样」的全局
视图；`git_tools` / `svn_tools` 比的是**同一份工作副本的工作区/某个版本**，
跨两个目录（尤其跨机器）用不上。所以这里单独做一层。

## 分工：AI 判内容，插件算和搬

不在这里做"自动合并"：三方合并需要 base 版本，而两个任意目录之间没有 base。
实际流程是：

    scan   → 算出差异清单（plan），只回摘要
    plan   → 分页看清单，决定哪些要动
    diff   → 看单文件差异，判断该不该整文件覆盖
    apply  → 按显式清单落地（默认预演）

内容层面的冲突（两边都改过的文件）由模型看完 diff 后用 `edit_file` 改，
插件只负责"整文件从这里搬到那里"——这是它唯一能保证正确的事。

## 安全底线（写进工具描述，不靠模型自己记）

· `apply` 默认 `dry_run=true`，真写要显式 `dry_run=false`
· `apply` 的 `paths` 必填，空清单直接拒绝
· 覆盖/删除前先备份到 `<工作区>/.ai/temp/dirsync/backup/<plan_id>/`，
  备份失败整体中止，一个文件都不动
· `delete_extra` 默认 false —— 目标侧多出来的文件不会被动
· 默认排除版本库元数据与产物目录（`.git` / `build` / `out` / `__pycache__` 等）
"""

from __future__ import annotations

import time

from . import _apply as applymod
from . import _diff as diffmod
from . import _plan as planmod
from . import _rows as rowsmod
from . import _runner as runnermod
from . import _scan as scanmod

NAME = "dirsync"
DESCRIPTION = "对比两个目录（本地 / SSH 远程）生成合并计划，按清单受控落地"

#: 默认排除的目录名。**不是正则，是目录名精确匹配**（`os.walk` 剪枝和
#: `find -name` 都按名字比）。都是"比了也没意义、搬了还可能出问题"的东西：
#: 版本库元数据、构建产物、缓存、工作区私有的 `.ai`。
DEFAULT_EXCLUDE = [
    ".git", ".svn", ".hg", ".repo", ".gradle", ".ccache",
    ".ai", ".idea", ".vscode", "__pycache__",
    "node_modules", "build", "out", "out_sys", "target", "dist",
]

#: plan 清单里每个状态的简写标记（模型看 `[L]` 比看 `only_left` 省 token）
_STATE_MARK = {"only_left": "L", "only_right": "R",
               "modified": "M", "same": "="}

#: diff 里 a/ 恒为左侧、b/ 恒为右侧，跟 apply 的 direction 无关。
_SIDE_NOTE = {"only_left": "只在左侧存在（同步到右侧 = 新增）",
              "only_right": "只在右侧存在（同步到左侧 = 新增）",
              "modified": "两侧都有且内容不同"}

# ---- 中文原文（原 SCHEMA 描述，改英文前留档）----
# SCHEMA = {
#     "type": "function",
#     "function": {
#         "name": "dir_sync",
#         "description": (
#             "对比两个目录并生成合并计划。left / right 各是本地绝对路径或 "
#             "ssh:// 远程工作区路径，可以一个本地一个远程。"
#             "四步用法：① action=scan 扫一遍 → 返回统计 + plan_id（差异清单存在"
#             "计划文件里，不占上下文）；② action=plan 按 plan_id 分页看清单"
#             "（only 可选 changed / only_left / only_right / modified / same / all）；"
#             "③ action=diff 看单个文件的 unified diff，据此判断是整文件覆盖还是"
#             "自己用 edit_file 改；④ action=apply 按**显式 paths 清单**落地。"
#             "apply 默认 dry_run=true 只预演；真写要 dry_run=false。"
#             "覆盖/删除前自动备份到工作区 .ai/temp/dirsync/backup/，备份失败整体中止。"
#             "目标侧多出来的文件默认不删（delete_extra=false）。"
#             "默认排除 .git .svn .repo .ai build out node_modules __pycache__ 等目录。"
#             "注：两个任意目录之间没有共同 base，所以本工具不做三方合并 —— "
#             "同一文件两边都改过时，用 diff 看完内容再 edit_file 改。"
#         ),
#         "parameters": {
#             "type": "object",
#             "properties": {
#                 "action": {
#                     "type": "string",
#                     "enum": ["scan", "plan", "diff", "apply", "status"],
#                     "description": "scan 扫描生成计划；plan 看清单；diff 看单文件差异；"
#                                    "apply 落地；status 看最近的计划与备份目录",
#                 },
#                 # ---- scan ----
#                 "left": {"type": "string",
#                          "description": "左侧目录（本地绝对路径或 ssh:// 远程路径）"},
#                 "right": {"type": "string",
#                           "description": "右侧目录（同上）。direction=left2right 时它是目标"},
#                 "glob": {"type": "string",
#                          "description": "只比匹配的文件，如 *.c 或 device/**/*.kt（fnmatch）"},
#                 "exclude": {"type": "array", "items": {"type": "string"},
#                             "description": "额外的排除目录名（精确匹配）。"
#                                            "不传用默认清单；传空数组表示不排除任何目录"},
#                 "use_hash": {"type": "boolean",
#                              "description": "size 相同但 mtime 不同的文件，算 sha1 比内容"
#                                             "（更准，但要逐个读文件，默认 false）"},
#                 "max_files": {"type": "integer",
#                               "description": "每侧最多扫多少个文件，默认 50000，超了标 truncated"},
#                 # ---- plan / diff / apply ----
#                 "plan_id": {"type": "string", "description": "scan 返回的计划 id"},
#                 "only": {"type": "string",
#                          "enum": ["changed", "only_left", "only_right", "modified",
#                                   "same", "all"],
#                          "description": "plan 只看哪一类，默认 changed（除一致之外的）"},
#                 "limit": {"type": "integer", "description": "plan 最多列几条，默认 80"},
#                 "offset": {"type": "integer", "description": "plan 从第几条开始（分页），默认 0"},
#                 "path": {"type": "string",
#                          "description": "diff 用：单个文件的**相对路径**（用 plan 清单里的写法）"},
#                 "context_lines": {"type": "integer", "description": "diff 上下文行数，默认 3"},
#                 "paths": {"type": "array", "items": {"type": "string"},
#                           "description": "apply 用：要落地的文件相对路径清单（必填，空清单会被拒绝）"},
#                 "direction": {"type": "string", "enum": ["left2right", "right2left"],
#                               "description": "apply 的方向，默认 left2right（左覆盖右）"},
#                 "dry_run": {"type": "boolean",
#                             "description": "apply 只预演不写盘，**默认 true**；真写必须显式传 false"},
#                 "delete_extra": {"type": "boolean",
#                                  "description": "apply 时把目标侧独有（源侧没有）的文件也删掉，"
#                                                 "默认 false"},
#                 "backup": {"type": "boolean",
#                            "description": "覆盖/删除前备份，默认 true。没工作区时无法备份，"
#                                           "会被拒绝——除非显式传 false 承担风险"},
#                 "max_bytes": {"type": "integer",
#                               "description": "单个文件超过这个字节数就跳过（不读不写不备份），"
#                                              "默认 32MB"},
#             },
#             "required": ["action"],
#         },
#     },
# }

SCHEMA = {
    "type": "function",
    "function": {
        "name": "dir_sync",
        "description": (
            "Compare two directories and produce a merge plan; one side may be local and the other a remote workspace. The order is fixed: scan once → plan pages through the result by plan_id → diff one file → apply with an explicit paths list, and the difference list never sits in context. apply rehearses by default, backs up before overwrite/delete and aborts everything if the backup fails. No three-way merge: when both sides changed the same file, read the diff and edit_file it."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["scan", "plan", "diff", "apply", "status"],
                    "description": "scan builds a plan; plan shows the list; diff shows one file's "
                                   "difference; apply writes; status shows the latest plan and backup dir",
                },
                # ---- scan ----
                "left": {"type": "string",
                         "description": "Left directory (local absolute path or ssh:// remote path)"},
                "right": {"type": "string",
                          "description": "Right directory (same). With direction=left2right it is the target"},
                "glob": {"type": "string",
                         "description": "Compare only matching files, e.g. *.c or device/**/*.kt (fnmatch)"},
                "exclude": {"type": "array", "items": {"type": "string"},
                            "description": "Extra directory names to exclude (exact match); "
                                           "an empty array = the default list, [\"\"] = exclude nothing"},
                "use_hash": {"type": "boolean",
                             "description": "For files of equal size but different mtime, compare sha1 "
                                            "content (more accurate, reads every file; default false)"},
                "max_files": {"type": "integer",
                              "description": "Max files scanned per side, default 50000, flagged truncated "
                                             "when exceeded"},
                # ---- plan / diff / apply ----
                "plan_id": {"type": "string", "description": "Plan id returned by scan"},
                "only": {"type": "string",
                         "enum": ["changed", "only_left", "only_right", "modified", "same", "all"],
                         "description": "plan: which class to show, default changed (everything but identical)"},
                "limit": {"type": "integer", "description": "plan: max entries listed, default 80"},
                "offset": {"type": "integer", "description": "plan: start index for paging, default 0"},
                "path": {"type": "string",
                         "description": "diff: one file's **relative path** (as written in the plan list)"},
                "context_lines": {"type": "integer", "description": "diff context lines, default 3"},
                "paths": {"type": "array", "items": {"type": "string"},
                          "description": "apply: relative paths to write (required; an empty list is refused)"},
                "direction": {"type": "string", "enum": ["left2right", "right2left"],
                              "description": "apply direction, default left2right (left overwrites right)"},
                "dry_run": {"type": "boolean",
                            "description": "apply rehearses without writing, **default true**; real writes "
                                           "must pass false explicitly"},
                "delete_extra": {"type": "boolean",
                                 "description": "apply also deletes files only on the target side (absent "
                                                "from the source), default false"},
                "backup": {"type": "boolean",
                           "description": "Back up before overwrite/delete, default true. Without a "
                                          "workspace it cannot back up and is refused — unless you pass "
                                          "false and take the risk"},
                "max_bytes": {"type": "integer",
                              "description": "Skip files larger than this (not read, written or backed "
                                             "up), default 32MB"},
            },
            "required": ["action", "left", "right", "glob", "exclude", "use_hash", "max_files", "plan_id", "only", "limit", "offset", "path", "context_lines", "paths", "direction", "dry_run", "delete_extra", "backup", "max_bytes"],
        },
    },
}

#: 活动栏入口（⇄）。只看不落地 —— `apply` 那套写盘能力**不给界面**，
#: 界面里的「合并」是模型按 diff 用 edit_file 改，这里只负责"看清楚差在哪"。
#:
#: `ondemand: True` —— 这是个**临时用的**视图：绝大多数时候没在对比任何东西，
#: 图标常驻只是占位置。改成默认藏起来，右键「与他人比较」那一刻才出现
#: （前端 viewReveal），面板上的 ✕ 又能把它连同图标一起收起
#: （viewConceal）。注意它不是 `hidden`：hidden 是连按钮都不建、只能从
#: ⚙ 菜单进，而这里按钮一直留着，只是先藏着，显出来时不用重建 DOM。
VIEWS = [
    {"view": "dirsync", "icon": "⇄", "title": "目录对比", "after": "svn",
     "ondemand": True},
]

#: 前端资源（放 dirsync/web/ 下）
WEB = {"js": ["dirsync.js"]}

#: 给界面用的接口。**EXPOSE 只传 payload、不注入 ctx**（见
#: `agent_plugins.call_exposed`），所以每个包装自己从 payload 取 ws 组 ctx。
EXPOSE = {
    "status": "最近生成的合并计划列表（含落盘位置）",
    "scan": "扫描两个目录生成计划，返回统计 + plan_id（界面用）",
    "plan_list": "按 plan_id 取差异清单，结构化、可分页（界面用）",
    "file_diff": "对比两个文件，返回并排逐行结构（界面用）",
}


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _ok(summary, content="", data=None) -> dict:
    out = {"ok": True, "summary": summary, "content": content}
    if data is not None:
        out["data"] = data
    return out


def _fail(summary, content="") -> dict:
    return {"ok": False, "summary": summary, "content": content or summary}


def _int(value, default, low, high) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _exclude(args) -> list:
    """排除目录清单。

    区分「没传」和「传了空数组」很重要：前者用默认清单，后者是用户明确说
    「一个都别排除」。所以这里不能用 `args.get("exclude") or DEFAULT`。
    """
    if "exclude" not in (args or {}):
        return list(DEFAULT_EXCLUDE)
    raw = args.get("exclude")
    if raw is None:
        return list(DEFAULT_EXCLUDE)
    if isinstance(raw, str):
        return [x.strip() for x in raw.split(",") if x.strip()]
    return [str(x).strip() for x in raw if str(x).strip()]


def _plan_or_fail(args, ctx):
    pid = str(args.get("plan_id") or "").strip()
    if not pid:
        return None, _fail("要给 plan_id",
                           "plan_id 由 action=\"scan\" 返回。之前的计划可以用 "
                           "action=\"status\" 查。")
    plan = planmod.load(ctx, pid)
    if plan is None:
        return None, _fail(
            "找不到这个计划：%s" % pid,
            "计划文件按工作区存在 <工作区>/.ai/temp/dirsync/plan-<id>.json，"
            "服务重启后内存缓存会丢，但落盘的还在。"
            "如果工作区换过、或这份计划只在内存里（没有工作区时），就得重新 scan。")
    return plan, None


# ---------------------------------------------------------------------------
# scan
# ---------------------------------------------------------------------------
def _do_scan(args, ctx) -> dict:
    left = runnermod.norm_root(args.get("left"))
    right = runnermod.norm_root(args.get("right"))
    if not left or not right:
        return _fail("left / right 都要给",
                     "两个都必须是目录：本地绝对路径（D:\\work\\a）或 "
                     "ssh://user@host:port/abs/path 形式的远程工作区。")
    if left == right:
        return _fail("left 和 right 是同一个目录，没法对比")

    exclude = _exclude(args)
    glob = str(args.get("glob") or "").strip()
    use_hash = bool(args.get("use_hash"))
    max_files = _int(args.get("max_files"), 50000, 100, 200000)

    t0 = time.time()
    ls = scanmod.scan(left, exclude, glob, max_files)
    if ls["error"]:
        return _fail("左侧读不到：%s" % ls["error"],
                     "左侧=%s\n%s" % (left, ls["error"]))
    rs = scanmod.scan(right, exclude, glob, max_files)
    if rs["error"]:
        return _fail("右侧读不到：%s" % rs["error"],
                     "右侧=%s\n%s" % (right, rs["error"]))

    entries, counts = planmod.compare(ls, rs, use_hash=use_hash)
    pid = planmod.new_id()
    plan = {
        "version": 1,
        "id": pid,
        "created": int(time.time()),
        "left": {"root": ls["root"], "total": ls["total"],
                 "kept": len(ls["files"]), "truncated": ls["truncated"]},
        "right": {"root": rs["root"], "total": rs["total"],
                  "kept": len(rs["files"]), "truncated": rs["truncated"]},
        "glob": glob,
        "exclude": exclude,
        "use_hash": use_hash,
        "counts": counts,
        "entries": entries,
    }
    saved = planmod.save(plan, ctx)

    cost = time.time() - t0
    summary = ("左 %d 文件 / 右 %d 文件；只在左 %d、只在右 %d、内容不同 %d、一致 %d"
               % (len(ls["files"]), len(rs["files"]), counts["only_left"],
                  counts["only_right"], counts["modified"], counts["same"]))
    lines = [summary, ""]
    lines.append("左侧  %s（扫到 %d，glob 命中 %d）"
                 % (ls["root"], ls["total"], len(ls["files"])))
    lines.append("右侧  %s（扫到 %d，glob 命中 %d）"
                 % (rs["root"], rs["total"], len(rs["files"])))
    if ls["truncated"] or rs["truncated"]:
        lines.append("⚠ 有 %d 文件上限截断，结果可能不完整（可调 max_files 或先用 glob 收窄）"
                     % max_files)
    if glob:
        lines.append("glob  %s" % glob)
    lines.append("排除  %s" % ("、".join(exclude) if exclude else "（无）"))
    lines.append("耗时  %.1fs" % cost)
    lines.append("")
    lines.append("plan_id = %s（%s）"
                 % (pid, saved or "只在进程内存里：没有工作区，重启即失效"))
    lines.append("")
    lines.append("下一步：")
    lines.append("  dir_sync(action=\"plan\", plan_id=\"%s\", only=\"changed\", limit=80)" % pid)
    lines.append("  dir_sync(action=\"diff\", plan_id=\"%s\", path=\"<清单里的相对路径>\")" % pid)
    lines.append("  dir_sync(action=\"apply\", plan_id=\"%s\", paths=[...], direction=\"left2right\")" % pid)
    return _ok(summary, "\n".join(lines), data={
        "plan_id": pid,
        "counts": counts,
        "left": plan["left"],
        "right": plan["right"],
        "plan_file": saved,
    })


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------
def _pick(entry, only) -> bool:
    state = entry.get("state")
    if only in ("", "all"):
        return True
    if only == "changed":
        return state != "same"
    return state == only


def _do_plan(args, ctx) -> dict:
    plan, err = _plan_or_fail(args, ctx)
    if err:
        return err
    only = str(args.get("only") or "changed").strip().lower()
    limit = _int(args.get("limit"), 80, 1, 2000)
    offset = _int(args.get("offset"), 0, 0, 10 ** 9)

    rows = [e for e in (plan.get("entries") or []) if _pick(e, only)]
    page = rows[offset:offset + limit]

    counts = plan.get("counts") or {}
    head = ("plan %s：共 %d 条，only=%s 命中 %d，%s"
            % (plan.get("id"), len(plan.get("entries") or []), only,
               len(rows),
               ("本次显示 %d-%d" % (offset + 1, offset + len(page)))
               if page else "本次一条都没有"))
    lines = [head,
             "统计：只在左 %d / 只在右 %d / 内容不同 %d / 一致 %d"
             % (counts.get("only_left", 0), counts.get("only_right", 0),
                counts.get("modified", 0), counts.get("same", 0)),
             "",
             "标记：L=只在左（同步到右=新增）  R=只在右（同步到右=删除）  "
             "M=内容不同  =（等号）=两侧一致"]
    for e in page:
        mark = _STATE_MARK.get(e.get("state"), "?")
        ls = (e.get("l") or {}).get("size")
        rs = (e.get("r") or {}).get("size")
        if e.get("state") == "modified":
            extra = "  %s → %s 字节" % (ls, rs)
        elif e.get("state") == "only_left":
            extra = "  %s 字节（右无）" % ls
        elif e.get("state") == "only_right":
            extra = "  %s 字节（左无）" % rs
        else:
            extra = ""
        lines.append("[%s] %s%s" % (mark, e.get("rel"), extra))

    rest = len(rows) - offset - len(page)
    if rest > 0:
        lines.append("")
        lines.append("…还有 %d 条：offset=%d 接着看，或调大 limit"
                     % (rest, offset + len(page)))
    if not rows:
        lines.append("（这一类一条都没有。only 换成 changed / all 试试）")
    lines.append("")
    lines.append("看某个文件的差异：dir_sync(action=\"diff\", plan_id=\"%s\", path=\"<相对路径>\")"
                 % plan.get("id"))
    return _ok(head, "\n".join(lines), data={"plan_id": plan.get("id"),
                                             "only": only,
                                             "total": len(rows),
                                             "offset": offset})


# ---------------------------------------------------------------------------
# diff
# ---------------------------------------------------------------------------
def _do_diff(args, ctx) -> dict:
    plan, err = _plan_or_fail(args, ctx)
    if err:
        return err
    rel = str(args.get("path") or "").strip()
    if not rel:
        return _fail("要给 path", "path 是 plan 清单里的**相对路径**（比如 src/main.c）。"
                                  "可以先用 action=\"plan\" 看清单。")
    ctx_lines = _int(args.get("context_lines"), 3, 0, 30)
    entry = diffmod.entry_of(plan, rel)
    text, err2 = diffmod.make(plan, rel, context=ctx_lines)
    if err2:
        return _fail(err2, err2)
    note = _SIDE_NOTE.get((entry or {}).get("state"), "")
    summary = "diff %s（%d 行%s）" % (rel, len(text.splitlines()),
                                     "，" + note if note else "")
    body = text
    if note:
        body = "# a/ = 左侧  b/ = 右侧；%s\n%s" % (note, text)
    return _ok(summary, body, data={"path": rel,
                                    "state": (entry or {}).get("state")})


# ---------------------------------------------------------------------------
# apply
# ---------------------------------------------------------------------------
def _do_apply(args, ctx) -> dict:
    plan, err = _plan_or_fail(args, ctx)
    if err:
        return err

    dry = args.get("dry_run")
    dry_run = True if dry is None else bool(dry)   # 默认预演：忘了传就不会误写
    bak = args.get("backup")
    backup = True if bak is None else bool(bak)

    return applymod.run(
        plan,
        args.get("paths"),
        direction=str(args.get("direction") or "left2right"),
        dry_run=dry_run,
        delete_extra=bool(args.get("delete_extra")),
        backup=backup,
        ctx=ctx,
        max_bytes=_int(args.get("max_bytes"), 32 * 1024 * 1024, 1024, 1024 ** 3),
    )


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------
def _status_payload(ctx) -> dict:
    plans = planmod.list_plans(ctx, limit=20)
    return {"dir": planmod.data_dir(ctx), "plans": plans}


def _do_status(args, ctx) -> dict:
    data = _status_payload(ctx)
    lines = []
    if data["dir"]:
        lines.append("数据目录：%s" % data["dir"])
    else:
        lines.append("数据目录：无（这次调用没有工作区，计划只存在内存里）")
    if not data["plans"]:
        lines.append("还没有任何计划。用 action=\"scan\" 扫一次。")
    else:
        lines.append("")
        for p in data["plans"]:
            c = p.get("counts") or {}
            lines.append("· %s  %s → %s" % (p.get("plan_id"), p.get("left"),
                                            p.get("right")))
            lines.append("   只在左 %d / 只在右 %d / 不同 %d / 一致 %d%s"
                         % (c.get("only_left", 0), c.get("only_right", 0),
                            c.get("modified", 0), c.get("same", 0),
                            "  " + p["note"] if p.get("note") else ""))
    return _ok("%d 个计划" % len(data["plans"]), "\n".join(lines), data=data)


# ---------------------------------------------------------------------------
# EXPOSE（前端只读）
# ---------------------------------------------------------------------------
def status(payload: dict = None):
    """给界面用：最近计划列表。`payload` 由内核按位置传入。"""
    payload = payload or {}
    ctx = {
        "workspace": payload.get("ws") or payload.get("workspace") or "",
        "ai_dir": payload.get("ai_dir") or "",
    }
    return _status_payload(ctx)


# ---------------------------------------------------------------------------
# EXPOSE 包装：界面入口
# ---------------------------------------------------------------------------
def _ctx_of(payload) -> dict:
    """payload → `_plan.data_dir` 认的 ctx。

    ⚠ 内核只把 payload 传进来（`fn(payload or {})`），**不会**注入 ws，所以每个
    界面入口都要自己取一遍；漏了只会表现成"计划存不下来、plan_list 说找不到"。
    """
    p = payload or {}
    return {"workspace": p.get("ws") or p.get("workspace") or "",
            "ai_dir": p.get("ai_dir") or ""}


def scan(payload=None):
    """界面入口：扫两个目录，返回统计 + plan_id（清单留在计划文件里）。"""
    p = payload or {}
    args = {"left": p.get("left"), "right": p.get("right"),
            "glob": p.get("glob") or "", "use_hash": bool(p.get("use_hash")),
            "max_files": p.get("max_files") or 50000}
    if isinstance(p.get("exclude"), list):
        args["exclude"] = p["exclude"]
    res = _do_scan(args, _ctx_of(p))
    if not res.get("ok"):
        return {"ok": False, "summary": res.get("summary") or "扫描失败",
                "content": res.get("content") or ""}
    d = res.get("data") or {}
    return {"ok": True, "summary": res.get("summary") or "",
            "plan_id": d.get("plan_id"),
            "counts": d.get("counts") or {},
            "left": d.get("left") or {}, "right": d.get("right") or {},
            "plan_file": d.get("plan_file") or ""}


def plan_list(payload=None):
    """界面入口：按 plan_id 取结构化清单（分页）。

    和模型用的 `_do_plan` 不同 —— 那边输出的是给人读的文本，界面要的是
    `[{rel, state, ls, rs}]`，自己排版比解析文本可靠。
    """
    p = payload or {}
    ctx = _ctx_of(p)
    pid = str(p.get("plan_id") or "").strip()
    if not pid:
        return {"ok": False, "summary": "要给 plan_id"}
    plan = planmod.load(ctx, pid)
    if plan is None:
        return {"ok": False, "summary": "找不到这个计划：%s" % pid,
                "content": "计划文件在 <工作区>/.ai/temp/dirsync/ 下；"
                           "工作区换过、或服务重启且没落盘时得重新扫描。"}
    only = str(p.get("only") or "changed").strip().lower()
    limit = _int(p.get("limit"), 500, 1, 5000)
    offset = _int(p.get("offset"), 0, 0, 10 ** 9)

    rows = [e for e in (plan.get("entries") or []) if _pick(e, only)]
    page = []
    for e in rows[offset:offset + limit]:
        page.append({"rel": e.get("rel"), "state": e.get("state"),
                     "ls": (e.get("l") or {}).get("size"),
                     "rs": (e.get("r") or {}).get("size")})
    return {"ok": True,
            "summary": "%d 条（%s）" % (len(rows), only),
            "plan_id": pid, "only": only,
            "total": len(rows), "offset": offset, "rows": page,
            "counts": plan.get("counts") or {},
            "left": plan.get("left") or {}, "right": plan.get("right") or {},
            "glob": plan.get("glob") or "",
            "created": plan.get("created") or 0}


def file_diff(payload=None):
    """界面入口：两个**文件**的并排逐行对比。

    左右可以只给一边（那边当作"没有这个文件"），所以「只在左 / 只在右」的条目
    也能直接用同一个面板看：全是绿行或全是红行。
    """
    p = payload or {}
    left = str(p.get("left") or "").strip()
    right = str(p.get("right") or "").strip()
    if not left and not right:
        return {"ok": False, "summary": "left / right 至少要给一个"}
    context = _int(p.get("context"), 6, -1, 100000)
    data = rowsmod.build(left, right, context=context,
                         max_rows=_int(p.get("max_rows"), rowsmod.MAX_ROWS,
                                       100, 50000))
    if data.get("error"):
        return {"ok": False, "summary": data["error"],
                "content": data["error"], "left": data.get("left"),
                "right": data.get("right")}
    lc = data["left"].get("line_count")
    rc = data["right"].get("line_count")
    summary = ("%d 行 → %d 行；+%d / -%d 行"
               % (lc, rc, data["counts"]["add"], data["counts"]["del"]))
    if data.get("note"):
        summary += "　（%s）" % data["note"]
    out = {"ok": True, "summary": summary}
    out.update(data)
    # 两边都"存在但 0 字节"→ 很可能其实是**目录**（远程 `read_bytes` 读目录只会
    # 拿到空），调用方（界面手输路径时）据此改走目录扫描。本地读目录会抛异常，
    # 所以这条只对远程生效，不会让"真的空文件"被误判成目录 —— 除非它确实两边
    # 都空，那时退回目录扫描最多报一句"不是目录"，没有副作用。
    if (data["left"].get("exists") and data["right"].get("exists")
            and not data["left"].get("size") and not data["right"].get("size")
            and not lc and not rc):
        out["dir_hint"] = True
    return out


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def run(args: dict, ctx: dict) -> dict:
    """工具入口。`args` 是模型给的参数，`ctx` 是内核的上下文。

    **工作区只能从 ctx 取**：`args` 是模型填的，SCHEMA 里没有 workspace，
    它永远不会带（`output_md/插件API.md` 里 adb_tools 踩过这个坑）。
    """
    args = args or {}
    ctx = ctx or {}
    action = str(args.get("action") or "").strip().lower()
    try:
        if action == "scan":
            return _do_scan(args, ctx)
        if action == "plan":
            return _do_plan(args, ctx)
        if action == "diff":
            return _do_diff(args, ctx)
        if action == "apply":
            return _do_apply(args, ctx)
        if action == "status":
            return _do_status(args, ctx)
        return _fail("未知 action：%s" % (action or "（空）"),
                     "可用：scan / plan / diff / apply / status")
    except Exception as e:           # noqa: BLE001  插件里的异常不许穿透到 agent 循环
        return _fail("%s: %s" % (type(e).__name__, e),
                     "dir_sync(action=%r) 抛异常：%s: %s"
                     % (action, type(e).__name__, e))
