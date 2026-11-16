#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# svn_scrcpy.sh - 把 scrcpy 目录换成「项目内 web/scrcpy/」这一份
#
# 背景：scrcpy 从版本库里的 scrcpy-win64-v5.0.1 挪成了 web/scrcpy/（同一个
#       5.0.1，只是改了目录名并放到工程里）。所以版本库里那条路径现在是
#       missing（svn status 显示 `!`），新目录是未纳管（`?`）。
#
# 现状（跑脚本前可以先自己看一眼）：
#   ! scrcpy-win64-v5.0.1    本地已不存在，版本库里还记着
#   ? scrcpy                 本地有，51MB，16 个文件，未纳管
#
# 为什么交给你执行：这两条都是**写操作**（要进版本库 / 要删库里的路径），
# 而且「51MB 二进制要不要入库」是取舍：入库换「换台机器不用配 PATH」，
# 不入库就得每台机器自己放一份 scrcpy/（运行时代码照样能找到，只是拷不到）。
#
# 用法（在 web/ 目录下，Git Bash / WSL / Linux 都行；需要 PATH 里有 svn）：
#   bash svn_scrcpy.sh            # 只做 rm + add，不提交
#   bash svn_scrcpy.sh --commit   # 顺手提交（会写远端，自己确认后再跑）
#
# 注意：本文件是 LF 换行，别用记事本存成 CRLF。
# ---------------------------------------------------------------------------
set -u

cd "$(dirname "$0")" || exit 1

DO_COMMIT=0
[ "${1:-}" = "--commit" ] && DO_COMMIT=1

if ! command -v svn >/dev/null 2>&1; then
    echo "找不到 svn，先把 SVN 命令行加进 PATH" >&2
    exit 1
fi

echo "== 1/3 现状 =="
svn status . --depth immediates | grep -Ei 'scrcpy' || echo "(没有 scrcpy 相关条目)"

echo
echo "== 2/3 从版本库删掉旧路径 scrcpy-win64-v5.0.1 =="
# 本地已经是 missing 状态，用 --force 才不会因为没有工作副本文件而报错。
# 这一步只改「待提交的改动」，不提交，随时可以 svn revert 撤销。
svn delete --force scrcpy-win64-v5.0.1 || echo "(跳过：可能已经不在了)"

echo
echo "== 3/3 把 scrcpy/ 纳管 =="
# 只 add 需要的类型，别把 51MB 里的临时文件也带上；目录里实际就这些。
svn add --force scrcpy

echo
echo "== 结果 =="
svn status . --depth immediates | grep -Ei 'scrcpy' || echo "(没有 scrcpy 相关条目)"

if [ "$DO_COMMIT" = "1" ]; then
    echo
    echo "== 提交（cwd = web/，只提交本目录下的改动）=="
    svn commit -m "scrcpy 收进项目目录：scrcpy-win64-v5.0.1 -> scrcpy/（投屏与注入都改为项目内相对路径，不再依赖 PATH）" .
else
    echo
    echo "未提交。确认无误后自己执行："
    echo "  svn commit -m \"scrcpy 收进项目目录\""
    echo "想反悔：svn revert --depth infinity scrcpy scrcpy-win64-v5.0.1"
fi
