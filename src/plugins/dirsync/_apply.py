"""受控写盘：把 plan 里点名的那些文件从一个目录搬到另一个目录。

三条底线，全部写死在代码里（不指望模型记参数说明）：

1. **只动 `paths` 里点名的文件**。空清单直接拒绝 —— 「把整个 plan 落地」
   不是一个能被撤销的动作，必须一条条点名。
2. **默认 `dry_run`**（在 `__init__.py` 判默认值）。这里收到的 `dry_run=True`
   就只算不动。
3. **备份失败就不写**。先把要覆盖 / 删除的目标文件全部复制到
   `<工作区>/.ai/temp/dirsync/backup/<plan_id>/`，一个失败就整体中止，
   不进入执行阶段。

顺序也是刻意的：先**算完整张动作表并校验**，再统一执行。边算边写的话，
中途某个文件超限/备份失败，前一半已经落地了 —— 那种"改了一半"的目录
比没改更难受。
"""

from __future__ import annotations

import os
import shutil

from . import _plan, _runner


def _norm_paths(paths) -> list:
    """`paths` 参数 → 相对路径清单（`/` 分隔、去 `./` 前缀、去重保序）。"""
    if isinstance(paths, str):
        paths = [p for p in paths.replace("\n", ",").split(",")]
    out = []
    seen = set()
    for p in paths or []:
        s = str(p or "").strip().replace("\\", "/")
        if s.startswith("./"):
            s = s[2:]
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def _backup_file(root, rel, dest_root) -> str:
    """把 `root:rel` 复制到 `dest_root/rel`，返回错误信息（成功为空串）。

    远程侧只能整文件读回本地（SFTP 没有"服务端复制到本机"的通道），
    所以大文件的风险由调用方的 `max_bytes` 挡住。
    """
    full = os.path.join(dest_root, rel.replace("/", os.sep))
    try:
        os.makedirs(os.path.dirname(full) or dest_root, exist_ok=True)
        if _runner.is_remote(root):
            data = _runner.read_bytes(root, rel)
            with open(full, "wb") as f:
                f.write(data)
        else:
            shutil.copy2(_runner.local_full(root, rel), full)
    except Exception as e:           # noqa: BLE001  权限/空间/网络，一律当备份失败
        return "备份 %s 失败：%s" % (rel, e)
    return ""


def run(plan, paths, direction="left2right", dry_run=True, delete_extra=False,
        backup=True, ctx=None, max_bytes=32 * 1024 * 1024) -> dict:
    """按清单落地。返回 `{ok, summary, content, data}`。"""
    direction = str(direction or "left2right").strip().lower()
    if direction not in ("left2right", "right2left"):
        return {"ok": False, "summary": "direction 只能是 left2right / right2left",
                "content": "direction=%s" % direction}

    src = "l" if direction == "left2right" else "r"
    dst = "r" if direction == "left2right" else "l"
    src_root = (plan.get("left") or {}).get("root") if src == "l" \
        else (plan.get("right") or {}).get("root")
    dst_root = (plan.get("right") or {}).get("root") if dst == "r" \
        else (plan.get("left") or {}).get("root")
    src_name = "左侧" if src == "l" else "右侧"
    dst_name = "右侧" if dst == "r" else "左侧"

    wanted = _norm_paths(paths)
    if not wanted:
        return {
            "ok": False,
            "summary": "paths 为空，拒绝执行",
            "content": ("apply 必须显式列出要落地的文件（相对路径，一次可以给多个）。"
                        "空清单等于「把整棵目录覆盖过去」，这个动作不可撤销，不做。"
                        "先用 action=\"plan\" 看清单，再点名。"),
        }

    by_rel = {e.get("rel"): e for e in (plan.get("entries") or [])}
    actions, skipped = [], []

    # ---- 第一遍：只算动作，不碰文件 ----
    for rel in wanted:
        e = by_rel.get(rel)
        if e is None:
            skipped.append((rel, "不在这个 plan 里（路径写错，或 plan 已过期）"))
            continue
        state = e.get("state")
        src_has = state in ("only_" + ("left" if src == "l" else "right"), "modified")
        dst_has = state in ("only_" + ("left" if dst == "l" else "right"), "modified")

        if src_has:
            size = int(((e.get(src) or {}).get("size")) or 0)
            if size > int(max_bytes):
                skipped.append((rel, "文件 %d 字节，超过 max_bytes=%d"
                                % (size, int(max_bytes))))
                continue
            actions.append({"rel": rel, "op": "copy", "size": size,
                            "overwrite": bool(dst_has)})
        elif dst_has:
            if not delete_extra:
                skipped.append((rel, "%s独有；要删它得给 delete_extra=true"
                                % dst_name))
                continue
            actions.append({"rel": rel, "op": "delete", "size": 0,
                            "overwrite": False})
        else:
            skipped.append((rel, "两侧已一致，不用动"))

    if not actions:
        return {
            "ok": True,
            "summary": "没有可执行的动作（%d 条被跳过）" % len(skipped),
            "content": "\n".join("- %s：%s" % (r, why) for r, why in skipped[:50])
                       or "清单里全是已一致的文件",
            "data": {"actions": 0, "skipped": len(skipped), "dry_run": bool(dry_run)},
        }

    # ---- 第二遍：备份（要覆盖 / 要删的那些）----
    #
    # dry_run 时只**校验备份能力**、不真复制：预演必须完全不碰磁盘，
    # 否则「我只是想看看」也会在工作区里落一堆文件。
    backup_dir = ""
    if backup:
        need = [a for a in actions if a["op"] == "delete" or a["overwrite"]]
        if need:
            d = _plan.data_dir(ctx)
            if not d:
                return {
                    "ok": False,
                    "summary": "没有工作区，无法备份 —— 不写盘",
                    "content": ("这次调用拿不到工作区目录（ctx 里没有 workspace / ai_dir），"
                                "备份没地方放。要覆盖或删除的 %d 个文件不能在没有备份的"
                                "情况下动。确认能接受这个风险时，显式传 backup=false 再来。"
                                % len(need)),
                }
            backup_dir = os.path.join(d, "backup", plan.get("id") or "noplan")
            if not dry_run:
                for a in need:
                    err = _backup_file(dst_root, a["rel"], backup_dir)
                    if err:
                        return {
                            "ok": False,
                            "summary": "备份失败，已中止（一个文件都没动）",
                            "content": err + "\n备份目录：%s" % backup_dir,
                        }

    # ---- 第三遍：执行 ----
    done, failed = [], []
    for a in actions:
        rel = a["rel"]
        if dry_run:
            done.append((rel, "%s（dry_run，只预演）" % a["op"]))
            continue
        try:
            if a["op"] == "copy":
                data = _runner.read_bytes(src_root, rel)
                _runner.write_bytes(dst_root, rel, data)
                done.append((rel, "copy %d 字节 ← %s" % (len(data), src_name)))
            else:
                _runner.remove_file(dst_root, rel)
                done.append((rel, "delete（只在%s存在）" % dst_name))
        except Exception as e:       # noqa: BLE001
            failed.append((rel, "%s: %s" % (type(e).__name__, e)))

    lines = []
    for rel, what in done:
        lines.append("· %s  %s" % (rel, what))
    for rel, why in failed:
        lines.append("✗ %s  失败：%s" % (rel, why))
    for rel, why in skipped:
        lines.append("- %s  跳过：%s" % (rel, why))
    if backup_dir:
        lines.append("\n备份：%s%s"
                     % (backup_dir, "（预演，没真复制）" if dry_run else ""))
    if dry_run:
        lines.append("\n这是预演（dry_run=true），磁盘上什么都没动。"
                     "确认无误后同样的调用带 dry_run=false 才真写。")
    elif done:
        lines.append("\n已经落盘。**这个 plan 现在是过期状态**（目标文件已被改过）："
                     "继续动同一批目录前先 action=\"scan\" 重新扫一次，"
                     "拿旧清单再 apply 覆盖的是已经变了的内容。")

    head = ("%s → %s：%d 个动作%s，%d 跳过，%d 失败"
            % (src_name, dst_name, len(actions),
               "（预演）" if dry_run else "", len(skipped), len(failed)))
    return {
        "ok": not failed,
        "summary": head,
        "content": "\n".join(lines),
        "data": {"actions": len(actions), "skipped": len(skipped),
                 "failed": len(failed), "dry_run": bool(dry_run),
                 "backup_dir": backup_dir},
    }
