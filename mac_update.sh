#!/usr/bin/env bash
# Web AI Agent - macOS 版「从局域网共享全量覆盖本目录」
#
# 对应 Windows 的 update.bat（\\example.com\share\freeai -> 本目录），
# 与 update.bat 的差异只有一处，是本机环境决定的：
#   不实现 update.bat 的 /mir（镜像删除）。本地没有版本库兜底（这份是普通文件
#   副本，无 .svn / .git），删掉的本地文件就是永久没了；这里只拉不删。
#   想先看清单再决定，加 --dry-run。
#
# 用法：
#   ./mac_update.sh              真拷覆盖（默认，与 update.bat 一致）
#   ./mac_update.sh --dry-run    只出差异清单，不动任何文件（-n 同义）
#   ./mac_update.sh freeai       换远端子目录（默认 freeai）
#
# 挂载点固定 .ai/temp/smb_mnt，脚本退出时自动卸载（.ai 本身不参与拷贝）。
set -u

# 始终以脚本所在目录为工作目录（双击 / 从别处调用都一样）
cd "$(dirname "$0")" || exit 1
ROOT="$PWD"

SHARE_HOST=example.com
SHARE_NAME=share
SHARE_USER=share
SHARE_PASS=1
SRC_DIR=freeai

MOUNT="$ROOT/.ai/temp/smb_mnt"
RUN=1                    # 1 = 真拷（默认，与 update.bat 一致），0 = 只比对（--dry-run）
MOUNTED_BY_US=0          # 1 = 这次自己挂的，退出时要卸

# ---- 参数 ---------------------------------------------------------------
usage() {
    cat <<'EOF'
用法：
  ./mac_update.sh                 真拷，覆盖本地同名文件（默认，只拉不删）
  ./mac_update.sh --dry-run       只出差异清单，不动任何文件（-n 同义）
  ./mac_update.sh freeai          换远端子目录名（默认 freeai）
  ./mac_update.sh --run           同上「真拷」，保留给旧写法

说明：只拉不删 —— 共享里没有的文件，本地不会被删（update.bat 的 /MIR
      会删，这里故意不做，理由见 md/mac从共享全量覆盖.md）。
EOF
}
while [ $# -gt 0 ]; do
    case "$1" in
        --run)          RUN=1; shift ;;
        --dry-run | -n) RUN=0; shift ;;
        -h | --help)    usage; exit 0 ;;
        -*)             echo "[error] 不认识的参数：$1"; usage; exit 2 ;;
        *)              SRC_DIR="$1"; shift ;;
    esac
done

# ---- 小工具 -------------------------------------------------------------
# macOS 的 mount 输出形如
#   //share@example.com/share on /Users/x/.ai/temp/smb_mnt (smbfs, ...)
# 用 " on <点> " 定位，避免前缀相同的兄弟目录误判。
is_mounted() {
    mount | grep -F " on $MOUNT (" >/dev/null 2>&1
}

# 退出时收尾：只卸自己挂的那次，别人挂着的（比如 Finder 连的）不动。
# umount 失败再退一步用 diskutil unmount，都不成才提示手动。
cleanup() {
    [ -n "${TMP_ERR:-}" ] && rm -f "$TMP_ERR"
    [ "$MOUNTED_BY_US" = "1" ] || return 0
    umount "$MOUNT" 2>/dev/null || diskutil unmount "$MOUNT" >/dev/null 2>&1 \
        || diskutil unmount force "$MOUNT" >/dev/null 2>&1
    if is_mounted; then
        echo "[warn] 卸载失败，挂载点还在：$MOUNT"
        echo "       手动卸载： umount '$MOUNT'    （或 diskutil unmount '$MOUNT'）"
    fi
}
trap cleanup EXIT INT TERM

count_changes() {   # $1 = rsync itemize 输出文件；只数"要传的文件"，不数目录属性变化
    grep -cE '^>f' "$1" 2>/dev/null || true
}

# 完整差异清单落盘到 .ai/temp（.ai 本身被排除，不会拷进任何地方），
# 终端只回显前 30 行，要看全的上文件里翻。
mkdir -p "$ROOT/.ai/temp" || exit 1
TMP_OUT="$ROOT/.ai/temp/mac_update_diff.txt"
TMP_ERR="$(mktemp "${TMPDIR:-/tmp}/mac_update_err.XXXXXX")" || exit 1

echo "============================================"
echo "  FREE_AI 从共享更新（macOS）"
echo "============================================"
echo "  远端：//${SHARE_USER}@${SHARE_HOST}/${SHARE_NAME}/${SRC_DIR}"
echo "  本地：${ROOT}"
if [ "$RUN" = "1" ]; then
    echo "  模式：真拷（只拉不删，本地多出来的文件保留）"
else
    echo "  模式：dry-run 只比对，不动任何文件（要真拷去掉 --dry-run）"
fi
echo

# ---- [1/4] 环境自检 -----------------------------------------------------
echo "[1/4] 检查本机环境 ..."
for bin in mount_smbfs rsync; do
    if ! command -v "$bin" >/dev/null 2>&1; then
        echo "[error] 缺少 $bin"
        [ "$bin" = "rsync" ] && echo "        macOS 自带 rsync，正常不会缺；报这个说明 PATH 被改了。"
        exit 1
    fi
done
echo "      mount_smbfs / rsync 都在"

# ---- [2/4] 挂载共享 -----------------------------------------------------
echo "[2/4] 挂载 //${SHARE_HOST}/${SHARE_NAME} ..."
if is_mounted; then
    echo "      已挂载，复用：$MOUNT（退出不卸）"
else
    mkdir -p "$MOUNT" || { echo "[error] 建不了挂载点：$MOUNT"; exit 1; }
    if ! mount_smbfs "//${SHARE_USER}:${SHARE_PASS}@${SHARE_HOST}/${SHARE_NAME}" "$MOUNT" 2>"$TMP_ERR"; then
        echo "[error] 挂载失败"
        [ -s "$TMP_ERR" ] && sed 's/^/          /' "$TMP_ERR"
        echo "        按顺序排查："
        echo "          1. 网络：  ping ${SHARE_HOST}"
        echo "          2. 共享在：smbutil view -N //${SHARE_USER}:${SHARE_PASS}@${SHARE_HOST}"
        echo "          3. 手动连一次：Finder 里 Cmd+K 输入 smb://${SHARE_HOST}/${SHARE_NAME}"
        echo "             连上后先在 Finder 里「断开连接」，否则同名会话会占着，挂载照样失败。"
        echo "          4. 挂载点不是空目录也会失败：rm -rf '$MOUNT' 后重试。"
        exit 1
    fi
    MOUNTED_BY_US=1
    echo "      已挂载到 $MOUNT"
fi

# 远端目录必须在，否则 rsync 会「成功」地拷 0 个文件，看着像更新了。
SRC="$MOUNT/$SRC_DIR"
if [ ! -d "$SRC" ]; then
    echo "[error] 远端目录不存在：$SRC"
    echo "        共享能打开，但里面没有 ${SRC_DIR}/。现有内容："
    ls -1 "$MOUNT" 2>/dev/null | sed 's/^/          /'
    exit 1
fi

# ---- [3/4] 比对 / 拷贝 --------------------------------------------------
# 排除项与 update.bat 的 /XD .ai .git .svn __pycache__ temp /XF *.pyc 一一对齐，
# 另加 .DS_Store（mac 专有垃圾，从共享拉一份进来没有意义）。
# 一律用裸名：rsync 的 exclude 不带前导 / 时匹配任意层级，和 /XD 裸名语义相同。
EXCLUDES=(
    --exclude=.ai/
    --exclude=.git/
    --exclude=.svn/
    --exclude=__pycache__/
    --exclude=temp/
    --exclude=.DS_Store
    --exclude=*.pyc
)
# --modify-window=1：SMB 的 mtime 只有 1~2 秒精度，不给它一个容差，
# 内容相同的文件会被反复当成「较新」重拷一遍。
# --8-bit-output：不给它，md/ 下 327 篇中文文件名会被转义成 \#221 这种字面量，
# 清单直接看不懂（openrsync 默认开转义）。
RS_OPTS=(-rlt --modify-window=1 --itemize-changes --8-bit-output)

if [ "$RUN" = "1" ]; then
    # 备份必须在拷贝之前（update.bat 是 [2/4] 备份、[3/4] 拷）：
    # 拷完再备份，备份到的就是远端版本，本地那份凭据/网关/端口等于没留。
    if [ -f "$ROOT/agent_config.json" ]; then
        cp -p "$ROOT/agent_config.json" "$ROOT/agent_config.json.bak" \
            && echo "      已备份本地 agent_config.json -> agent_config.json.bak"
    fi
    echo "[3/4] 拷贝 ..."
    echo "      ！用共享里的同名文件覆盖本地，本地多出来的文件保留（agent_config.json 已先备份）"
    echo "      远端 2673 个文件：实测扫描约 1 分钟、拷贝约 6 分钟，期间没有任何输出，不是卡死"
    rsync "${RS_OPTS[@]}" "${EXCLUDES[@]}" "$SRC/" "$ROOT/" >"$TMP_OUT" 2>"$TMP_ERR"
else
    echo "[3/4] 比对（dry-run）..."
    rsync "${RS_OPTS[@]}" -n "${EXCLUDES[@]}" "$SRC/" "$ROOT/" >"$TMP_OUT" 2>"$TMP_ERR"
fi
RC=$?
[ -s "$TMP_ERR" ] && sed 's/^/      [rsync] /' "$TMP_ERR"

# rsync: 0 正常；23/24 是「部分文件传不过去 / 源文件在扫描后消失」，警告级。
if [ "$RC" -ge 23 ]; then
    echo "[error] rsync 退出码 $RC（23 = 部分文件没传成，24 = 源文件中途消失）"
    echo "        21 = 单文件超限，20 = 被 SIGTERM/INT 打断。"
    exit 1
fi

CHANGED=$(count_changes "$TMP_OUT")

# itemize 的形状是 YXcstpoguax，第 4 位是 size：
#   新增       >f+++++++  （openrsync 是 7 个 +，GNU rsync 是 9 个，按前缀判）
#   大小变了   >f.st....  大小和时间都变，内容基本确定变了
#   只差时间   >f..t....  大小相同、无 -c 校验，rsync 就当同一份内容
# 远端 2673 个文件里七成属于最后一类（本地是拷来的副本，mtime 本来就不同），
# 不分类的话真变化全被时间戳噪音盖住。
NEW_F="$TMP_OUT.new"; SIZE_F="$TMP_OUT.size"; TIME_F="$TMP_OUT.time"
: >"$NEW_F"; : >"$SIZE_F"; : >"$TIME_F"
CLASSIFY=$(awk -v newf="$NEW_F" -v sizef="$SIZE_F" -v timef="$TIME_F" '
    /^>f/ {
        if ($0 ~ /^>f\+\+\+/) { print > newf; n++; next }
        if (substr($0, 4, 1) == "s") { print > sizef; s++; next }
        print > timef; t++
    }
    END { printf "%d %d %d", n + 0, s + 0, t + 0 }
' "$TMP_OUT")
NEW=$(echo "$CLASSIFY" | cut -d' ' -f1)
SIZE=$(echo "$CLASSIFY" | cut -d' ' -f2)
TIMEONLY=$(echo "$CLASSIFY" | cut -d' ' -f3)

# 实拷时只差时间的那批也会被重传（rsync 默认比 size+mtime，和 robocopy 一样），
# 内容不会错，只是多走一遍网络。
if [ "$CHANGED" = "0" ]; then
    echo "      无差异：本地已经是远端的最新内容"
else
    REAL=$((NEW + SIZE))
    if [ "$RUN" = "1" ]; then
        echo "      已传输 ${CHANGED} 个文件（其中新增 ${NEW}、大小不同 ${SIZE}、只差时间 ${TIMEONLY}）"
    else
        echo "      内容有变化的 ${REAL} 个文件（新增 ${NEW}、大小不同 ${SIZE}）："
        cat "$NEW_F" "$SIZE_F" | head -n 30 | sed 's/^/          /'
        [ "$REAL" -gt 30 ] && echo "          ...（还有 $((REAL - 30)) 个）"
        if [ "$TIMEONLY" != "0" ]; then
            echo "      另有 ${TIMEONLY} 个只差修改时间（大小相同，无 -c 校验就按相同处理）："
            head -n 5 "$TIME_F" | sed 's/^/          /'
            [ "$TIMEONLY" -gt 5 ] && echo "          ...（还有 $((TIMEONLY - 5)) 个）"
        fi
        echo "      完整清单：$TMP_OUT"
    fi
fi
rm -f "$NEW_F" "$SIZE_F" "$TIME_F"

if [ "$RUN" = "1" ]; then
    echo "      完成，rsync 退出码 $RC"
else
    echo
    echo "      ↑ 以上是 dry-run 结果，本地文件一个都没动。"
    echo "        要真的拷： ./mac_update.sh"
fi

# ---- [4/4] 收尾 ---------------------------------------------------------
# update.bat 会先把本地 agent_config.json 备份一份：远端若有同名文件，
# 覆盖后凭据 / 网关地址 / 端口就换了。这里保持同样行为（备份，不是保护）。
echo "[4/4] 收尾 ..."
if [ "$RUN" = "1" ] && [ -f "$ROOT/agent_config.json.bak" ]; then
    echo "      本地 agent_config.json 的更新前版本：agent_config.json.bak"
    echo "      被远端版换掉导致端口/凭据不对时还原："
    echo "        cp -p agent_config.json.bak agent_config.json"
fi

echo
echo "全部完成。新代码要重启服务才生效： ./startinmac.sh restart"
if [ "$RUN" != "1" ]; then
    echo "（本次是 --dry-run，什么都没改）"
fi
exit 0