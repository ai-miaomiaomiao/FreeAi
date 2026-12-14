#!/usr/bin/env bash
# Web AI Agent - macOS 启动脚本
#
# 为什么单独一份，而不是让 start.sh 兼容 macOS：
#   1. start.sh 用 `ss -ltn` 查端口，macOS 没有 ss，会静默退化成"查不了"，
#      于是后台启动后的"等端口起来"那段永远等不到（见 start.sh:174-178）；
#   2. start.sh 用 `hostname -I` 打局域网地址，macOS 没有该选项（GNU 专有），
#      `ipconfig getifaddr en0` 才是 macOS 的写法；
#   3. macOS 的 `python3` 有三个来源（Homebrew ARM / Homebrew Intel / CLT），
#      还有 PEP 668 的外部管理环境，pip 装法跟 Linux 不一样。
#   改 start.sh 会把 Linux 那条已经跑熟的路一起动，风险不值当。
#
# 用法：
#   ./startinmac.sh               # 后台启动，监听 0.0.0.0:8000（默认）
#   ./startinmac.sh 8000          # 后台启动，换端口
#   ./startinmac.sh fg            # 前台启动，日志打在终端，Ctrl+C 停
#   ./startinmac.sh stop          # 停止后台服务
#   ./startinmac.sh status        # 看运行状态（PID / 监听 / 日志尾巴）
#   ./startinmac.sh restart       # 重启
#   ./startinmac.sh netip         # 只按规则定本机 IP，不动服务（单独验证用）
#
# 访问：http://<本机IP>:8000
# 首次启动时 macOS 会弹「是否允许 python 接受传入网络连接」——必须点允许，
# 否则只有 127.0.0.1 能连，局域网内打不开。
set -u

# 始终以脚本所在目录为工作目录（双击 / 从别处调用都一样）
cd "$(dirname "$0")" || exit 1
ROOT="$PWD"

# 服务进程的环境就继承这里。macOS 默认 PATH 里既没有 /opt/homebrew/bin，
# 也没有 android platform-tools，而 /usr/local/bin 属 root:wheel、写不进软链 ——
# 结果 `svn` 这类 brew 装的工具在服务里找不到，插件的 `resolve_adb()` 也降到裸名
# `adb`（logcat 报「没有设备」，设备其实一直在 USB 上）。
#
# 只补 brew 的 bin：**ANDROID_HOME / ADB 故意不在这写死** —— adb.py 的 resolve_adb()
# 会沿工作区往上找 `<工作区>/.ai/tools/platform-tools/adb`，写死路径换台机器、
# 或者平台从 mac 换成 Windows（adb.exe）就指错了。谁该管哪层分开管。
case ":$PATH:" in
    *":/opt/homebrew/bin:"*) ;;
    *) export PATH="/opt/homebrew/bin:$PATH" ;;
esac

HOST="${AGENT_HOST:-0.0.0.0}"
PORT="${AGENT_PORT:-8000}"
PY="${PYTHON:-}"
PYVER=""
LOG="${AGENT_LOG:-$ROOT/.ai/server.log}"
PATTERN='web_agent\.py'

# 定 IP 用的配置。sudo 密码明文写在这，是因为这台机器 sudo 要密码、而
# osascript 弹框方案用户否掉了（每次启动都弹一次更烦）。代价照实说：任何能
# 读到本文件的人都能拿到它。想换：启动前设 AGENT_SUDO_PASS=xxx。
#
# 候选地址按顺序试：199 空闲就 199，被占则 198，两个都被占就回 DHCP。
# 用环境变量能覆盖，换网段（不是 192.0.2.x）时不必改脚本。
SUDO_PASS="${AGENT_SUDO_PASS:-change_me}"
STATIC_IPS="${AGENT_STATIC_IPS:-192.0.2.199 192.0.2.198}"
NET_GW="${AGENT_NET_GW:-192.0.2.1}"
NET_MASK="${AGENT_NET_MASK:-255.255.255.0}"
NET_DNS="${AGENT_NET_DNS:-223.5.5.5 114.114.114.114}"

if [ ! -f "$ROOT/src/web_agent.py" ]; then
    echo "[error] 找不到 src/web_agent.py"
    echo "        请把本脚本放在工程根目录（和 src/ 同级）再运行。"
    exit 1
fi

# ---- 参数 ---------------------------------------------------------------
# 第一个参数可以是子命令，也可以是纯数字端口（只认纯数字，其它原样透传给
# web_agent.py，和 start.sh 的约定保持一致）。
MODE="bg"
case "${1:-}" in
    start | --start)        MODE="bg";      shift ;;
    fg | foreground | --fg) MODE="fg";      shift ;;
    stop | --stop)          MODE="stop";    shift ;;
    status | --status)      MODE="status";  shift ;;
    restart | --restart)    MODE="restart"; shift ;;
    netip | --netip)        MODE="netip";   shift ;;
esac
case "${1:-}" in
    "" | *[!0-9]*) ;;
    *) PORT="$1"; shift ;;
esac

# ---- 小工具 -------------------------------------------------------------
# 监听本端口的 PID。macOS 自带 lsof，没有 ss。
port_pids() {
    command -v lsof >/dev/null 2>&1 || return 0
    lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null || true
}
port_taken() {
    [ -n "$(port_pids)" ]
}

# 只处理 web_agent.py，避免误杀编辑器自带的解释器。/bin/bash 3.2 的 pgrep
# 对 -f 的匹配串有长度限制（MAXCOMLEN），这个模式足够短，安全。
find_pids() {
    pgrep -f "$PATTERN" 2>/dev/null || true
}

# 先温柔后强硬：SIGTERM 让会话落盘，5 秒不退就 kill -9
stop_all() {
    local pids pid
    pids="$(find_pids)"
    if [ -z "$pids" ]; then
        echo "      无旧实例"
        return 0
    fi
    for pid in $pids; do
        [ "$pid" = "$$" ] && continue
        kill "$pid" 2>/dev/null || true
    done
    for _ in $(seq 1 50); do
        [ -z "$(find_pids)" ] && break
        sleep 0.1
    done
    pids="$(find_pids)"
    if [ -n "$pids" ]; then
        for pid in $pids; do
            [ "$pid" = "$$" ] && continue
            kill -9 "$pid" 2>/dev/null || true
        done
    fi
    echo "      已清理旧实例"
}

# 局域网地址：en0 是有线/雷雳，en1 通常是 Wi-Fi（Apple Silicon 上 Wi-Fi 也是 en0）
local_ip() {
    local ifc ip
    for ifc in en0 en1; do
        ip="$(ipconfig getifaddr "$ifc" 2>/dev/null || true)"
        if [ -n "$ip" ]; then
            echo "$ip"
            return 0
        fi
    done
    return 1
}

# ---- 固定本机 IP --------------------------------------------------------
# 为什么要在启动脚本里定：本机走 DHCP 且租期只有 2 小时，地址会在
# 192.0.2.x 之间漂（实测从 .23 漂到 .70）。车机 192.0.2.10、Windows
# 192.0.2.80 上那些配置和书签都写着本机 IP，一漂就全线连不上。
#
# 顺序：199 空闲用 199 → 被占试 198 → 两个都被占回 DHCP。
# 全程只 warn 不 exit：定 IP 失败不该拦着服务起来，最差就是继续用 DHCP。
# 真根治得在软路由上按 MAC（1c:91:80:d9:0d:91）绑定，脚本只能做到"尽量"。

# en0 对应的网络服务名。networksetup 只认服务名（这台是 `Wi-Fi`），不认 en0；
# 服务名随系统语言变，所以必须反查而不是写死。
netif_service_for() {
    local dev="$1"
    # 格式：(4) Wi-Fi / (Hardware Port: Wi-Fi, Device: en0)
    # 服务名在 "(n) " 那行，设备在同一组的第二行、结尾带右括号。
    networksetup -listnetworkserviceorder 2>/dev/null |
        awk -v dev="$dev" '
            /^\([0-9]+\) / { svc = $0; sub(/^\([0-9]+\) /, "", svc); sub(/[ \t]+$/, "", svc) }
            index($0, "Device: " dev ")") { print svc; exit }
        ' || true
}

# 这个地址有没有别人在用。判据从便宜到贵：
#   1. 就是本机当前地址 -> 不算占用（否则每次启动都会把自己判成"被占"而退到 198）
#   2. ping 通 -> 占用
#   3. ping 不通但 ARP 有 MAC -> 占用。只 ping 会把"防火墙挡 ICMP 的机器"当成
#      空闲，两台设备撞同一个 IP 比多试一次贵得多。
ip_in_use() {
    local ip="$1" cur mac
    cur="$(ipconfig getifaddr en0 2>/dev/null || true)"
    [ "$cur" = "$ip" ] && return 1
    if ping -c 1 -t 1 "$ip" >/dev/null 2>&1; then
        return 0
    fi
    mac="$(arp -n "$ip" 2>/dev/null | awk '/ at / { print $4; exit }')"
    [ -n "$mac" ] && [ "$mac" != "(incomplete)" ] && [ "$mac" != "incomplete" ] && return 0
    return 1
}

# 喂密码走 sudo -S。`-k` 每次重新认证，避免缓存的凭据把"密码错"掩盖成成功；
# `-p ''` 清掉提示符，否则 stderr 里会多一行 "[sudo] password for xxx"。
sudo_run() {
    printf '%s\n' "$SUDO_PASS" | sudo -S -k -p '' "$@" 2>/dev/null
}

# 设成静态地址。DNS 必须一起设 —— 静态模式没有 DHCP 下发的 DNS，只改 IP
# 会让域名解析直接挂（配套分支，漏了就是"能 ping 通 IP 但打不开网页"）。
set_static_ip() {
    local svc="$1" ip="$2"
    sudo_run networksetup -setmanual "$svc" "$ip" "$NET_MASK" "$NET_GW" || return 1
    # shellcheck disable=SC2086  # NET_DNS 里是空格分隔的多个地址，要拆成多个参数
    sudo_run networksetup -setdnsservers "$svc" $NET_DNS || true
    return 0
}

# networksetup 改完是异步生效的：命令返回 0，但立刻 ipconfig getifaddr 可能
# 还是空的。不补这段的话，后面 print_url 会打一句"未取到 IP"吓人 —— 实测
# 已经设成功、只是晚 1~3 秒才挂上去。
wait_ip() {
    local want="$1" i cur
    for i in 1 2 3 4 5 6 7 8 9 10; do
        cur="$(ipconfig getifaddr en0 2>/dev/null || true)"
        [ "$cur" = "$want" ] && return 0
        sleep 0.5
    done
    echo "      [warn] ${want} 设完 5 秒还没生效（可能仍在分配中）"
    return 0
}

# 主流程。幂等：已经是目标地址就原样返回 —— 改一次网络会瞬断几秒，
# 每次启动都重设一遍没有意义。
ensure_static_ip() {
    local svc cur ip
    svc="$(netif_service_for en0)"
    if [ -z "$svc" ]; then
        echo "      [warn] 找不到 en0 对应的网络服务名，跳过定 IP"
        return 0
    fi
    cur="$(ipconfig getifaddr en0 2>/dev/null || true)"
    echo "      当前：${cur:-（没有地址）}    服务：${svc}"

    for ip in $STATIC_IPS; do
        if [ "$cur" = "$ip" ]; then
            echo "      已经是 ${ip}，跳过（不重复改网络）"
            return 0
        fi
        if ip_in_use "$ip"; then
            echo "      $ip 已被占用，试下一个"
            continue
        fi
        if set_static_ip "$svc" "$ip"; then
            echo "      [ok] 已固定为 ${ip}（掩码 ${NET_MASK}，网关 ${NET_GW}）"
            echo "           DNS：$NET_DNS"
            wait_ip "$ip"
            return 0
        fi
        echo "      [warn] 设置 $ip 失败，试下一个"
    done

    echo "      [warn] $STATIC_IPS 都不可用，回到 DHCP"
    sudo_run networksetup -setdhcp "$svc" || true
    # 静态那轮设过的 DNS 得清掉，否则回到 DHCP 后仍然用写死的 DNS
    sudo_run networksetup -setdnsservers "$svc" Empty || true
    # DHCP 也是异步的：不等的话这里会打"未取到地址"，看着像失败
    for _ in $(seq 1 20); do
        [ -n "$(ipconfig getifaddr en0 2>/dev/null || true)" ] && break
        sleep 0.5
    done
    echo "      当前：$(ipconfig getifaddr en0 2>/dev/null || echo 未取到地址)"
    return 0
}

print_url() {
    local ip
    echo "      本机：http://127.0.0.1:${PORT}"
    if ip="$(local_ip)"; then
        echo "      局域网：http://${ip}:${PORT}"
    else
        echo "      局域网：未取到 IP（Wi-Fi 未连上，或地址还在生效）"
    fi
}

# ---- 子命令：status / stop ---------------------------------------------
if [ "$MODE" = "status" ]; then
    PIDS="$(find_pids)"
    if [ -n "$PIDS" ]; then
        echo "运行中    : 是（PID $(echo $PIDS | tr '\n' ' ')）"
    else
        echo "运行中    : 否"
    fi
    echo "监听      :"
    if command -v lsof >/dev/null 2>&1; then
        if port_taken; then
            lsof -nP -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | sed 's/^/          /'
        else
            echo "          端口 ${PORT} 上没有服务"
        fi
    else
        echo "          没有 lsof，查不了"
    fi
    echo "日志      : ${LOG}"
    if [ -f "$LOG" ]; then
        echo "最近日志  :"
        tail -n 5 "$LOG" | sed 's/^/          /'
    fi
    exit 0
fi

if [ "$MODE" = "stop" ]; then
    echo "============================================"
    echo "  Web AI Agent  停止服务"
    echo "============================================"
    stop_all
    if port_taken; then
        echo "[warn] 端口 ${PORT} 上还有别的进程在听（不是 web_agent.py）"
        lsof -nP -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | sed 's/^/       /'
    else
        echo "      已停止"
    fi
    exit 0
fi

# 只定 IP、不动服务。单独验证这段逻辑时用这个 —— 走 start/restart 会先
# stop_all 把当前正在对话的这个服务进程杀掉。
if [ "$MODE" = "netip" ]; then
    echo "============================================"
    echo "  Web AI Agent  固定本机 IP"
    echo "============================================"
    ensure_static_ip
    echo "--------------------------------------------"
    print_url
    exit 0
fi

# ---- 以下都是"启动/重启" ------------------------------------------------
echo "============================================"
echo "  Web AI Agent  启动脚本 (macOS，端口 ${PORT}，$([ "$MODE" = "fg" ] && echo 前台 || echo 后台))"
echo "============================================"

# 1) 找解释器。macOS 上 python3 的来源很杂，逐个探测"真能跑且版本够"：
#    Windows 那种 WindowsApps 假 stub 在 macOS 上对应的是没装 CLT 时的
#    /usr/bin/python3（它会弹 Xcode 安装框），所以只看文件存在不够。
probe_py() {
    local cand="$1" ver
    [ -n "$PY" ] && return 0
    [ -n "$cand" ] || return 0
    [ -x "$cand" ] || return 0
    ver="$("$cand" -c 'import sys;print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" || return 0
    case "$ver" in
        3.[89] | 3.[1-9][0-9])
            PY="$cand"
            PYVER="$ver"
            ;;
    esac
}

for cand in \
    "$PY" \
    "$(command -v python3 2>/dev/null || true)" \
    /opt/homebrew/bin/python3 \
    /opt/homebrew/opt/python@3.12/bin/python3 \
    /usr/local/bin/python3 \
    /usr/local/opt/python@3.12/bin/python3 \
    /usr/bin/python3; do
    probe_py "$cand"
done

if [ -z "$PY" ]; then
    echo "[error] 没找到可用的 Python 3.8+"
    echo "        Apple 自带的 /usr/bin/python3 需要先装命令行工具："
    echo "          xcode-select --install"
    echo "        或用 Homebrew："
    echo "          brew install python"
    echo "        装好后重跑本脚本，也可以显式指定：PYTHON=/path/to/python3 ./startinmac.sh"
    exit 1
fi
echo "[1/4] 解释器：$PY (Python $PYVER)"

# 2) 依赖。只有 requests 是硬依赖（agent_llm.py 直接 import）；
#    paramiko / psutil 缺了只是功能降级，在这里提示一句就好，不必拦启动。
echo "[2/4] 检查依赖..."
if ! "$PY" -c "import requests" >/dev/null 2>&1; then
    echo "[error] 缺少 Python 依赖：requests"
    echo "        安装（三选一）："
    echo "          $PY -m pip install --user requests"
    echo "          $PY -m pip install --user --break-system-packages requests   # Homebrew 的 python 属于外部管理环境，必须加这个"
    echo "          $PY -m venv .venv && . .venv/bin/activate && pip install requests   # 推荐：不动系统环境"
    echo "        装完再跑本脚本；用虚拟环境时先 activate，或 PYTHON=\$PWD/.venv/bin/python ./startinmac.sh"
    exit 1
fi
if ! "$PY" -c "import paramiko" >/dev/null 2>&1; then
    echo "      [warn] 没有 paramiko：SSH 远程工作区不可用"
    echo "             需要就装：$PY -m pip install --user paramiko"
fi

# 3) 源码预检。这个工程会被 AI 自己改，一个手滑的字符就能让服务带 traceback
#    起来；先编译一遍，坏在哪一行这里就能看到。缓存重定向到临时目录，
#    不在工作区里留下 __pycache__（会污染 svn status）。
echo "[3/4] 检查源码..."
PYC_TMP="$(mktemp -d -t wa_mac 2>/dev/null || true)"
if [ -n "$PYC_TMP" ]; then
    OUT="$(PYTHONPYCACHEPREFIX="$PYC_TMP" "$PY" -m compileall -q "$ROOT/src" 2>&1)" || {
        echo "[error] 源码在 Python $PYVER 下编译不通过："
        echo "$OUT" | sed 's/^/        /'
        rm -rf "$PYC_TMP"
        exit 1
    }
    rm -rf "$PYC_TMP"
else
    OUT="$("$PY" -m compileall -q "$ROOT/src" 2>&1)" || {
        echo "[error] 源码在 Python $PYVER 下编译不通过："
        echo "$OUT" | sed 's/^/        /'
        exit 1
    }
fi

# 4) ripgrep。仓库 ripgrep/ 下三份二进制各归各平台：rg 是 Linux ELF、rg.exe 是
#    Windows PE、rg.macos 才是 mac 能跑的（Mach-O arm64）。agent_rg.py 在 darwin
#    上只认 rg.macos 这个名字（_CAND_NAMES），所以仓库版存在就一定不会被冒充。
#    顺序：仓库 rg.macos 实测 --version 通过 → PATH 里的 rg（export RG_PATH，
#    它优先级最高）→ warn。rg 缺失时搜索会静默退化成自遍历，得如实讲清楚。
echo "[4/4] 检查 ripgrep..."
LOCAL_RG="$ROOT/ripgrep/rg.macos"
SYS_RG="$(command -v rg 2>/dev/null || true)"
RG_OK=0
if [ -f "$LOCAL_RG" ] && "$LOCAL_RG" --version >/dev/null 2>&1; then
    echo "      rg：仓库自带 ${LOCAL_RG}（$(head -1 <<< "$("$LOCAL_RG" --version 2>/dev/null)")）"
    RG_OK=1
elif [ -n "$SYS_RG" ]; then
    export RG_PATH="$SYS_RG"
    echo "      rg：${SYS_RG}（RG_PATH；仓库里没有能跑的 ripgrep/rg.macos）"
    RG_OK=1
else
    echo "      [warn] 没有可用的 rg：代码搜索会退化成慢速遍历（一次搜索可能十几秒）"
    echo "             解决：把 macOS 版 rg 放到 ripgrep/rg.macos，或 brew install ripgrep"
fi

# 定 IP 放在起服务之前：起完再改的话，第一次访问拿到的还是旧地址（网络
# 瞬断那几秒里请求也是断的）。失败只 warn，不拦服务起来。
echo "[net] 固定本机 IP..."
ensure_static_ip

# ---- 启动 ---------------------------------------------------------------
# 单实例锁：不先停的话新进程会直接退出，看起来像"启动失败"
stop_all

echo "      检查端口 ${PORT}..."
if port_taken; then
    OWN="$(port_pids | tr '\n' ' ')"
    echo "[error] 端口 ${PORT} 已被占用（PID ${OWN}）"
    lsof -nP -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | sed 's/^/        /'
    echo "        先释放它，或换端口：./startinmac.sh 8000"
    exit 1
fi

echo "      启动服务（监听 ${HOST}:${PORT}）..."
if [ "$MODE" = "fg" ]; then
    print_url
    echo "      Ctrl+C 停止"
    echo "---------------------------------------------"
    echo
    AGENT_HOST="$HOST" AGENT_PORT="$PORT" exec "$PY" src/web_agent.py "$@"
fi

mkdir -p "$(dirname "$LOG")"
echo "      日志：${LOG}"
AGENT_HOST="$HOST" AGENT_PORT="$PORT" nohup "$PY" src/web_agent.py "$@" >>"$LOG" 2>&1 &
PID=$!

# 等端口监听起来（最多 15 秒）。进程提前退出 = 启动失败，直接把日志尾巴打出来
READY=0
for _ in $(seq 1 75); do
    if port_taken; then
        READY=1
        break
    fi
    kill -0 "$PID" 2>/dev/null || break
    sleep 0.2
done

if [ "$READY" = "1" ]; then
    echo "      已启动：PID ${PID}"
    print_url
    [ "$RG_OK" = "1" ] || echo "      [warn] rg 不可用，search_text / code_search 会很慢"
    echo "      看状态：./startinmac.sh status   停止：./startinmac.sh stop"
else
    echo "[error] 没能起来（端口 ${PORT} 未监听）"
    echo "        最近的日志："
    tail -n 20 "$LOG" 2>/dev/null | sed 's/^/          /'
    exit 1
fi
