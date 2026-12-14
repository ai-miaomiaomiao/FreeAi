"""ADB 工具插件。

合并了 D:/workspace/gu/vscode 下的两个插件：
    device_file —— 设备文件浏览 / push / pull / 改完写回
    logcat      —— 实时日志过滤面板

原版是 VS Code 的树视图和面板，这里抽掉 UI，保留它们真正做的事：
设备列表、设备目录浏览、文件互传、跑 shell、抓 logcat 并过滤。
"""

from __future__ import annotations
import platform_compat as _plat

import fnmatch
import glob
import html
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import zipfile

from .._shared import adb          # adb 路径查找 / 引号 / 路径工具
from .._shared import device       # 设备与 ls 解析、报错归类
from .._shared import wspath       # 相对路径的基准是工作区根，不是进程 cwd
from .._shared import wsdata       # 插件数据的本地落盘根（logcat / 截图都在这儿）
from . import _logcat              # 日志行解析与过滤（含常驻 LogcatEngine）
from . import _inject              # 点击快路径：sendevent 解析 / 坐标映射 / 拼命令
from . import _scrcpy              # 投屏参数拼装 / 退出分类
from . import _scrserver           # 常驻注入：scrcpy-server control socket 协议
from . import _screen              # 定时截屏流（落盘到 .ai/adb_screen）
from . import _timeline            # 操作时间线：定时采 dumpsys，供和 logcat 合并

NAME = "adb_tools"

DESCRIPTION = ("底层实现：安卓 / 车机设备的控件表（ui）、点按、截屏、logcat、操作时间线。"
               "模型侧没有独立工具名，由 device（看 / 点 / 截屏）和 adb（日志 / 透传）转发；"
               "界面上的「设备文件」「Logcat」两个面板也直连本插件")

# 活动栏入口。前端照这个建按钮（图标 / 标题 / 顺序），`view` 必须和
# index.html 里的 `<div id="viewXxx">` 以及 js 里的 init*View 对得上。
# 放在插件里而不是前端静态 HTML：插件被禁用时这段代码根本不 import，
# 入口自然就不出现，不用前端再猜一遍。
VIEWS = [
    # `scope: "local"`：这两个视图只在**本地**工作区有意义。
    # 远程（ssh://）工作区上点了只会报"没有设备" —— 设备插在本机上，
    # 服务器既没有 adb 服务、也没有那台设备。以前它们在远程工作区常显，
    # 用户看着一堆点了没反应的图标。判据由 agent_viewgate 执行（不扫盘，
    # 只看工作区自己是不是远程，连不上也不影响这个结论）。
    {"view": "device", "icon": "📱", "title": "设备文件（adb）", "after": "svn",
     "detect": {"scope": "local"}},
    {"view": "log", "icon": "📋", "title": "Logcat", "after": "device",
     "detect": {"scope": "local"}},
]

# 前端资源（放 adb_tools/web/ 下）。device.js / logcat.js 加起来 ~2400 行，
# 以前躺在 src/html/js/ 里，插件禁用了也照样加载、照样去调注定 404 的接口。
WEB = {"js": ["device.js", "logcat.js", "probe.js"]}

EXPOSE = {
    "devices": "给界面用：返回 {devices:[{serial, state, model}]}",
    "logcat": "给界面用：抓一段日志并按条件过滤",
    "ls": "给界面用：列设备目录，返回 {path, entries:[{name, isDir, size, link, mode, mtimeMs}]}",
    "pull_text": "给界面用：把设备上的小文本文件读到内存（用于在编辑器里打开）",
    # 装包（设备下拉框右键 →「安装 APK…」）
    "install": "给界面用：装一个本地 apk，入参 {serial, local}",
    "apks": "给界面用：列 platforms/ 里的 apk，"
            "返回 {dir, apks:[{name, path, size, mtime}]}",
    # 副屏（设备下拉框右键 →「副屏（spacedesk）…」）
    "secondary": "给界面用：adb reverse 28252 + 拉起 viewer，入参 {serial}",
    "secondary_off": "给界面用：清空这台设备的 reverse 隧道（断开副屏）",
    # 传文件
    "push": "给界面用：本地 → 设备（覆盖前记权限位、推完还原）",
    "pull": "给界面用：设备 → 本地磁盘",
    # 提权（改系统分区前要）
    "root": "给界面用：adb root",
    "remount": "给界面用：adb remount（把 /system 挂成可写）",
    # 无线调试（端口固定 5555，可写成 persist 重启也生效）
    "tcpip": "给界面用：adb tcpip <端口>（默认 5555），"
             "可选写 persist.adb.tcp.port 并自动 adb connect",
    # 设备端写操作
    "stat": "给界面用：查单个路径的属性（权限 / 属主 / 大小 / mtime）",
    "mkdir": "给界面用：在设备上建目录",
    "delete": "给界面用：删除设备上的文件或目录",
    "rename": "给界面用：改名 / 移动",
    "chmod": "给界面用：改权限位",
    # 实时日志（常驻长连接 + 本地环形缓冲）
    "logcat_start": "给界面用：启动实时日志（常驻 adb logcat）",
    "logcat_stop": "给界面用：停止实时日志。可选 only_origin（只在流的归属"
                   "等于它时才停，界面关面板传 \"panel\"）与 only_idle（最近"
                   "这么多秒没人 poll 才停，用于回收刷新 / 关标签留下的孤儿流）；"
                   "两个都不传 = 无条件停止",
    "logcat_poll": "给界面用：增量拉新日志，入参 {since, jump}，"
                   "返回 {entries, cursor, backlog}",
    "logcat_filters": "给界面用：改过滤条件并原地重筛（不重连）",
    "logcat_follow": "给界面用：跟随最新开关（关闭且缓冲满 → 冻结；"
                     "重新打开时从 current.log 回灌冻结期间的行）",
    "logcat_snapshot": "给界面用：取当前可见日志与状态",
    # 操作时间线：界面靠轮询 status 决定「结束采集」按钮显不显示
    "probe_status": "给界面用：采集状态 {running, elapsed, count}",
    "probe_stop": "给界面用：用户点「结束采集」时停掉采样",
    # 落盘文件
    "logcat_candidates": "给界面用：过滤条件的候选值（Tag 带行数 / 设备包名）",
    "logcat_data": "给界面用：落盘目录与各文件状态（current.log / ps.txt / …）",
    "logcat_data_read": "给界面用：读一个落盘文件的内容",
    "logcat_procs": "给界面用：刷 PID→包名表",
    "logcat_clear": "给界面用：清空本地缓冲（设备缓冲不动）",
    "logcat_clear_device": "给界面用：清空设备日志缓冲（adb logcat -c）",
    "logcat_export": "给界面用：把当前可见日志导成文本，"
                     "由前端选目录写盘并在编辑器里打开",
    # 进程操作
    "kill_process": "给界面用：结束进程（kill -9）",
    "force_stop": "给界面用：强制停止应用（am force-stop，会从进程名推包名）",
    # 提权与写回
    "push_text": "给界面用：把一段文本写进设备文件（编辑器 Ctrl+S 写回）",
    "root_remount": "给界面用：adb root + adb remount（手动提权 / 重新提权）",
    "privilege": "给界面用：看当前提权状态（缓存 / 免提权前缀）",
    # 投屏
    "scrcpy": "给界面用：投屏。入参 {serial, dry_run, extra, always_on_top}",
    "scrcpy_status": "给界面用：投屏还在不在、上次怎么退出的",
    "scrcpy_stop": "给界面用：结束投屏",
    # 阶段收口（内核交棒时自动调，界面不用它）
    "sweep": "给内核用：阶段结束时收口 —— AI 起的实时日志流还在跑就停掉，"
             "返回 {stopped, lines, bytes, path}；面板起的流（origin=panel）不动",
}

DEFAULT_TIMEOUT = 30
MAX_TEXT = 20000

# 单次 logcat_poll 最多回多少行。超出的**不丢**，留在引擎缓冲里等下一轮：
# cursor 停在本批最后一条的 seq，下一轮从那儿接着拉。
POLL_BATCH = 2000

# logcat_start 顺带回多少行"尾巴"给界面（不然面板刚起来是空的，要等新日志）。
INIT_TAIL = 800

# 日志行的正则在 _logcat 里（原版 parser.js 那套，支持 threadtime/time/brief
# 三种格式，级别含 A/S，还会单独识别 `--------- beginning of` 标记行）。


def _decode(raw: bytes) -> str:
    return adb._decode(raw)


# ---------------------------------------------------------------------------
# adb 可执行文件的定位
# ---------------------------------------------------------------------------
# 原来这里写死了 "adb"，只认 PATH。原版是四级降级：
#   插件设置 → ANDROID_HOME / ANDROID_SDK_ROOT → 工作区 local.properties 的 sdk.dir → PATH
# 车机上常从 Android Studio 里拿路径，ANDROID_HOME 未必设，靠的就是 local.properties。
_WORKSPACE = {"path": ""}
_RUNNER = {"key": None, "obj": None}


def set_workspace(path: str) -> None:
    """告知当前工作区（用于 local.properties 查找）。变了就重建 runner。"""
    p = str(path or "")
    if p != _WORKSPACE["path"]:
        _WORKSPACE["path"] = p
        _RUNNER["key"] = None


def _use_ctx(source) -> None:
    """从 ctx 或 EXPOSE 的 payload 里顺手捞一下 workspace。"""
    if not isinstance(source, dict):
        return
    ws = source.get("workspace") or source.get("workdir") or ""
    if ws:
        set_workspace(ws)


def _runner():
    key = _WORKSPACE["path"]
    if _RUNNER["key"] != key or _RUNNER["obj"] is None:
        _RUNNER["key"] = key
        _RUNNER["obj"] = adb.make_runner(key)
    return _RUNNER["obj"]


def adb_info() -> dict:
    """当前用的是哪个 adb、从哪找到的（诊断用）。"""
    r = _runner()
    return {"command": r.adb, "source": r.source, "workspace": _WORKSPACE["path"]}


def _adb(args: list, timeout: int = DEFAULT_TIMEOUT) -> tuple:
    """跑一条 adb 命令，返回 (ok, stdout, stderr)。

    真正的活儿在 adb：多级路径查找、编码兜底（utf-8 → gbk）、
    Windows 下不弹黑框，都在那里。
    """
    r = _runner().capture(args, timeout=timeout)
    ok = r["code"] == 0
    err = (r.get("stderr") or "") or (r.get("error") or "")
    return ok, r.get("stdout") or "", err


def _pre(args: dict) -> list:
    """带 -s 的前缀，指定设备时用。"""
    serial = str(args.get("serial") or "").strip()
    return ["-s", serial] if serial else []


# adb 的全局选项里带参数的那几个：剥 -s 时不能把它们后面的值当成子命令起点
_ADB_GLOBAL_WITH_ARG = ("-t", "-h", "-p", "-l")


def _split_serial(argv: list) -> tuple:
    """把命令串**开头全局选项区**里自带的设备参数剥出来，返回 (剥完的 argv, 序列号)。

    为什么要剥：调用方经常既给顶层 `serial`、又在 args 里手抄一遍
    `-s <serial>`，两处都拼进命令行就成了 `adb -s X -s X shell date`。
    adb 取最后一个所以跑得对，但命令行长得像出了 bug，也没法判断到底
    以哪个设备为准。这里统一由顶层 `serial` 决定，args 里那份只在顶层
    没给时兜底。

    **只认子命令之前那一段**：遇到第一个不以 `-` 开头的 token 就当成子命令开始，
    剩下的原样收尾。子命令自己的 `-s` 是别的东西 —— `shell pm list packages -s`
    里是「只看系统包」、`shell am start … -s <uri>` 里是 intent 参数，一律剥掉就是
    静默改语义（结果看着正常、其实查的是另一批东西）。

    带参数的全局选项（`-t/-H/-P/-L`）连它的值一起跳过，否则 `-t 5 -s X shell`
    里的 `5` 会被当成子命令起点、`-s X` 反倒漏剥，末尾又拼成 `-s X -s X`。

    认三种写法：`-s X`、`--serial X`、`--serial=X`。
    """
    out, serial = [], ""
    i, n = 0, len(argv)
    while i < n:
        tok = argv[i]
        low = tok.lower()
        if not tok.startswith("-"):
            out.extend(argv[i:])         # 子命令开始，后面一概不动
            break
        if low in ("-s", "--serial"):
            if i + 1 < n:
                serial = argv[i + 1]
                i += 2
                continue
            i += 1                       # 光杆一个 -s，直接扔掉
            continue
        if low.startswith("--serial="):
            serial = tok[len("--serial="):]
            i += 1
            continue
        if low in _ADB_GLOBAL_WITH_ARG and i + 1 < n:
            out.extend(argv[i:i + 2])
            i += 2
            continue
        out.append(tok)
        i += 1
    return out, serial


def _timeout(args: dict) -> int:
    try:
        return max(3, min(int(args.get("timeout") or DEFAULT_TIMEOUT), 300))
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT


def _cfg_get(name: str, default=None):
    """读 agent_config.json 里的一个配置项（读不到 / 文件坏掉返回 default）。

    只读一个键而不是把整份配置缓存起来：这份文件用户随时会手工改（改完
    重启服务），缓存反而是坑。读一次的开销是毫秒级，只在「建常驻连接」
    这种冷路径上调用，不进点按热路径。
    """
    try:
        root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))))
        with open(os.path.join(root, "agent_config.json"), "r",
                  encoding="utf-8") as f:
            return json.load(f).get(name, default)
    except Exception:          # noqa: BLE001
        return default


def _cfg_flag(name: str) -> bool:
    """读 agent_config.json 里的一个布尔开关（缺省 / 读不到一律 False）。

    为什么要插件自己读一遍文件：插件 API 只给 `ctx`（工作区、ai_dir），
    没有「服务配置」这一项；而这里要的开关（`adb_auto_root`，要不要替
    用户 `adb root`）是**服务级**取舍 —— 它改的是设备状态，不是工作区
    偏要记住的事，塞进工作区记忆反而会让「换个工作区行为就变了」。

    路径按插件自身位置推导：<项目根>/src/plugins/adb_tools/__init__.py
    往上四级就是 <项目根>（代码在 src/、配置在根，两者不可混用）。
    读失败**不缓存**也不报错：配置是可选增强，坏掉就当没配。
    """
    return bool(_cfg_get(name))


# ---------------------------------------------------------------------------
# 设备
# ---------------------------------------------------------------------------
def parse_devices(text: str) -> list:
    """解析 `adb devices -l`（搬自 device-file/parser.js 的 parseDevices）。

    原实现只是按空白切两列、既不校验 state 也不认 `product/model/transport_id`，
    于是 `adb server version (41) doesn't match this client (39)` 这种提示行
    也会被当成一台设备列出来。
    """
    return device.parse_devices(text)


def _require_device(args: dict) -> tuple:
    """确认有在线设备。

    adb 在没有设备时不会立刻报错，而是**一直等**（logcat 尤其明显，
    能挂到超时）。所以每类操作前先探一下，没设备就马上返回。
    """
    ok, out, err = _adb(["devices"], 8)
    if not ok:
        return False, (err or out).strip() or "adb devices 执行失败"

    online = [d for d in parse_devices(out) if d["state"] == "device"]
    serial = str(args.get("serial") or "").strip()

    if serial:
        if any(d["serial"] == serial for d in online):
            return True, ""
        others = [d["serial"] for d in online]
        hint = f"（当前在线：{', '.join(others)}）" if others else "（当前没有在线设备）"
        return False, f"设备 {serial} 不在线，可能未授权或已断开 {hint}"

    if not online:
        states = [f"{d['serial']}({d['state']})" for d in parse_devices(out)]
        extra = f"检测到：{', '.join(states)}" if states else "一个都没检测到"
        return False, f"没有在线的设备。{extra}。检查 USB 连接或先 `adb connect <ip>`"
    return True, ""


#: 设备序列号 → Android 版本。`adb devices -l` 只给型号，系统版本得另跑 getprop。
#: **缓存住** —— 侧边栏每次重枚举都跑一遍 getprop 的话，一轮就是好几个 adb 进程，
#: 而版本号一天也不会变。
_DEV_ANDROID = {}


def _device_android(serial: str) -> str:
    key = str(serial or "")
    if key in _DEV_ANDROID:
        return _DEV_ANDROID[key]
    ver = ""
    try:
        ok, out, _ = _adb(["-s", key, "shell", "getprop",
                           "ro.build.version.release"], 8)
        if ok and (out or "").strip():
            ver = out.strip().splitlines()[0].strip()
    except Exception:
        ver = ""
    _DEV_ANDROID[key] = ver
    return ver


def do_devices(args: dict, ctx: dict) -> dict:
    ok, out, err = _adb(["devices", "-l"], _timeout(args))
    if not ok:
        return {"ok": False, "summary": "adb devices 失败", "content": err.strip() or out}

    # model 由 device.parse_devices 直接解析出来了，不用再拿正则从尾巴抠
    devs = parse_devices(out)

    if not devs:
        return {"ok": True, "summary": "没有设备",
                "content": "没有检测到设备。检查 USB 连接，或先 `adb connect <ip>`。",
                "data": {"devices": []}}

    # 顺手把系统版本补上（侧边栏里写着 `demo_device · Android 13` 比裸序列号有用）
    for d in devs:
        d["android"] = _device_android(d["serial"]) if d["state"] == "device" else ""

    lines = []
    for d in devs:
        bits = [d["serial"], d["state"]]
        if d.get("model"):
            bits.append(d["model"])
        if d.get("android"):
            bits.append("Android " + d["android"])
        lines.append("  ".join(bits))
    return {"ok": True, "summary": f"{len(devs)} 个设备",
            "content": "\n".join(lines), "data": {"devices": devs}}


# ---------------------------------------------------------------------------
# 文件
# ---------------------------------------------------------------------------
def do_ls(args: dict, ctx: dict) -> dict:
    remote = str(args.get("remote") or "/").strip()
    # 远端路径必须自己加引号并拼成一整条：
    # adb 会把 `shell` 之后的参数用空格连接后丢给设备 shell，
    # 所以 ["shell","ls","-la","/sdcard/My Doc"] 到设备上会变成两个参数。
    ok, out, err = _adb([*_pre(args), "shell",
                         "ls -la " + adb.shell_quote(remote)], _timeout(args))
    if not ok:
        return {"ok": False, "summary": f"列目录失败：{remote}",
                "content": err.strip() or out}
    return {"ok": True, "summary": f"{remote} 的内容",
            "content": out.strip()[:MAX_TEXT], "data": {"raw": out.strip()}}


# ---------------------------------------------------------------------------
# 提权（搬自 device-file/ops.js 的 forceRootRemount / ensureWritable）
# ---------------------------------------------------------------------------
#
# 原版 ops.js 开头把这条规矩写得很清楚：「push 前先 adb root + adb remount」
# 这套规矩**只有一份实现**。
#
# 为什么值得单独拆一层：裸调 adb root 有几个坑，散在每个写操作里必然漏掉一两个 ——
#
#   · adbd 已经在 root 时不会重启，只有**真的重启了**才需要 wait-for-device
#   · user 版固件根本开不了 root，得给可操作的说法，不能在那儿干等
#   · 有些固件只回一句不认识的话但退出码是 0，要当作成功 ——
#     否则 rooted 永远是 false，每次写文件都重跑 adb root（adbd 反复重启，很慢）
#   · /sdcard 这类免提权路径根本不用跑，而跑一次 root+remount 要好几秒
_PRIV = {"lock": threading.Lock(), "by": {}}


def _priv_state(serial: str) -> dict:
    """提权状态（按设备序列号记）。原版 ops.js 的 state 就这几项。"""
    with _PRIV["lock"]:
        return _PRIV["by"].setdefault(
            serial, {"rooted": False, "remounted": False, "at": 0,
                     "rootMsg": "", "remountMsg": ""})


def _run_raw(argv, timeout=DEFAULT_TIMEOUT):
    """跑一条 adb 命令，返回 (退出码, stdout+stderr 合并文本)。

    `adb root` / `remount` 的结果判定必须看**两路输出的合并** ——
    "adbd is already running as root" 有的固件走 stdout、有的走 stderr。
    """
    r = _runner().capture(argv, timeout=timeout)
    text = ((r.get("stdout") or "") + "\n"
            + (r.get("stderr") or r.get("error") or ""))
    return r.get("code"), text


def _force_root_remount(args: dict) -> dict:
    """adb root + adb remount（原版 forceRootRemount）。"""
    st = _priv_state(str(args.get("serial") or "").strip())
    steps = []
    out = {"root": None, "remount": None, "ok": False}

    auto_root = str(args.get("auto_root", "true")).lower() not in ("0", "false", "no")
    auto_remount = str(args.get("auto_remount", "true")).lower() not in ("0", "false", "no")

    if auto_root:
        code, text = _run_raw([*_pre(args), "root"], 60)
        v = device.root_verdict(text, code)
        st["rootMsg"] = v["msg"]
        st["rooted"] = v["ok"]
        out["root"] = {"ok": v["ok"], "already": v["already"], "msg": v["msg"]}
        steps.append("$ adb root → " + (v["msg"] or "（无输出）"))
        if v["ok"] and not v["already"]:
            # 真重启了 adbd 就得等它回来，否则紧接着的 push 必然 device not found
            _runner().capture([*_pre(args), "wait-for-device"], timeout=30)
            steps.append("$ adb wait-for-device → 等 adbd 回来")
    else:
        out["root"] = {"ok": False, "already": False, "msg": "调用方关掉了自动 adb root"}

    if auto_remount:
        code, text = _run_raw([*_pre(args), "remount"], 60)
        v = device.remount_verdict(text, code)
        st["remountMsg"] = v["msg"]
        st["remounted"] = v["ok"]
        out["remount"] = {"ok": v["ok"], "msg": v["msg"]}
        steps.append("$ adb remount → " + (v["msg"] or "（无输出）"))
    else:
        out["remount"] = {"ok": False, "msg": "调用方关掉了自动 adb remount"}

    st["at"] = int(time.time() * 1000)
    # remount 失败**不算整体失败**：有些设备 remount 报错但 /data 照样能写
    out["ok"] = bool(st["rooted"] or (out["remount"] or {}).get("ok"))
    out["steps"] = steps
    out["privilege"] = dict(st)
    return out


def _ensure_writable(args: dict, remote_path: str) -> dict:
    """这条路径要不要提权？要的话按策略决定「现在跑」还是「用缓存的」。

    `privilege_mode` 三档：

      · `never`  从不提权（权限不够就让操作自己失败）
      · `once`   每台设备只跑一次，跑过就复用（默认，原版也是这个）
      · `always` 每次都跑
    """
    mode = str(args.get("privilege_mode") or "once").strip().lower()
    if mode == "never":
        return {"skipped": "never", "ok": False}

    prefixes = args.get("writable_paths")
    if prefixes is None:
        prefixes = device.DEFAULT_WRITABLE_PREFIXES    # 没指定就用默认那几段

    if device.is_writable_by_default(remote_path, prefixes):
        return {"skipped": "writable-path", "ok": True,
                "steps": ["%s 在免提权前缀里，跳过 adb root / remount" % remote_path]}

    st = _priv_state(str(args.get("serial") or "").strip())
    if mode == "once" and st["rooted"] and st["remounted"]:
        return {"skipped": "cached", "ok": True,
                "steps": ["这台设备已提权过，复用（%s / %s）"
                          % (st["rootMsg"] or "root", st["remountMsg"] or "remount")]}

    r = _force_root_remount(args)
    r["skipped"] = ""
    return r


def do_push(args: dict, ctx: dict) -> dict:
    local = str(args.get("local") or "").strip()
    remote = str(args.get("remote") or "").strip()
    if not local or not remote:
        return {"ok": False, "summary": "push 需要 local 和 remote",
                "content": "用法：local=本地文件, remote=设备目标路径"}
    if not os.path.exists(local):
        return {"ok": False, "summary": f"本地文件不存在：{local}", "content": local}

    target = device.normalize_posix(remote)
    is_dir = os.path.isdir(local)

    # ① 目标落在哪儿 / 目标原本是文件还是目录。
    #
    #    推到「一个已存在的目录」上 = 进这个目录里（跟资源管理器一致）。
    #    base 必须用 host_base_name（认反斜杠）—— 本地路径在 Windows 上是
    #    `c:\a\b.log`，用设备端那套 POSIX base_name 会把整条当文件名，
    #    在设备上建出一个名字就叫 `c:\a\b.log` 的文件。
    target_stat = {} if is_dir else _stat_one(target, args)
    base = adb.host_base_name(local)
    dest = device.push_dest(bool(target_stat.get("isDir")), target, base)

    # 顺便记下目标原本的权限位：adb push 过去是 644，覆盖 /system/bin 里的
    # 可执行文件会**直接丢掉 x 位**，推完那个文件就起不来了
    # （原版 ops.js 的 preserveRemoteMode 就是干这个的）。
    old_mode = ""
    if str(args.get("preserve_mode", "true")).lower() not in ("0", "false", "no"):
        st = target_stat if dest == target else _stat_one(dest, args)
        if st.get("ok") and not st.get("isDir") and st.get("mode"):
            old_mode = st["mode"]

    # ② 提权：免提权前缀会跳过，提过一次的会复用（跑一次 root+remount 要好几秒）
    priv = _ensure_writable(args, dest)
    steps = list(priv.get("steps") or [])

    # ③ push。失败且像权限问题 → 重新 root + remount 再试一次
    #    （原版 pushFromFile 里那段 worthReRoot 重试）
    ok, out, err = _adb([*_pre(args), "push", local, dest], max(_timeout(args), 120))
    retried = False
    if not ok and str(args.get("auto_retry", "true")).lower() not in ("0", "false", "no"):
        code = device.classify_adb_error((out or "") + "\n" + (err or ""))
        if device.worth_re_root(code):
            steps.append("push 失败（%s），重新 adb root + remount 后重试一次" % code)
            _priv_state(str(args.get("serial") or "").strip()).update(
                {"rooted": False, "remounted": False})
            steps += _force_root_remount(args).get("steps") or []
            retried = True
            ok, out, err = _adb([*_pre(args), "push", local, dest], max(_timeout(args), 120))

    # ④ 还原权限位
    if ok and not is_dir and old_mode:
        c = _runner().capture([*_pre(args), "shell",
                               "chmod %s %s" % (old_mode, adb.shell_quote(dest))],
                              timeout=_timeout(args))
        steps.append("chmod %s %s -> %s" % (
            old_mode, dest, "ok" if c["code"] == 0 else "失败（不影响推送）"))

    nbytes = device.parse_push_bytes((out or "") + (err or ""))
    body = "\n".join(steps + ["", (out or err).strip()]).strip()
    summary = "%s %s -> %s" % ("已推送" if ok else "推送失败",
                               os.path.basename(local), dest)
    if ok and old_mode:
        summary += "（权限已还原 %s）" % old_mode
    if retried and ok:
        summary += "（重新提权后成功）"
    return {"ok": ok, "summary": summary, "content": body[:MAX_TEXT],
            "data": {"mode": old_mode, "path": dest, "bytes": nbytes,
                     "retried": retried, "privilege": priv}}


def do_push_text(args: dict, ctx: dict) -> dict:
    """把一段文本写进设备上的文件（编辑器 Ctrl+S 写回用）。

    走「落本地暂存 → push」这条路（原版 ops.js 的 writeBuffer）。
    没有用 `adb shell "cat > file"`：那个方式对换行、特殊字符都不安全，
    而且没法保留原权限位 —— 覆盖一个可执行文件会把 x 位弄丢。
    """
    remote = str(args.get("remote") or "").strip()
    if not remote:
        return {"ok": False, "summary": "缺少 remote", "content": "要写到设备的哪个路径？"}
    text = args.get("text")
    if text is None:
        return {"ok": False, "summary": "缺少 text", "content": "没有内容可写"}

    s = str(text)
    # 换行按文件原来那套来，别把别人的 CRLF 悄悄改成 LF
    if str(args.get("eol") or "lf").lower() == "crlf":
        s = s.replace("\r\n", "\n").replace("\n", "\r\n")
    raw = s.encode("utf-8")

    fd, tmp = tempfile.mkstemp(prefix="devwrite-", suffix=".txt")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        sub = dict(args)
        sub["local"] = tmp
        r = do_push(sub, ctx)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass

    if r.get("ok"):
        name = adb.host_base_name(remote)
        r = dict(r)
        r["summary"] = "已写回设备 %s（%d 字节%s）" % (
            name, len(raw), ("，权限已还原 %s" % r["data"]["mode"]) if r["data"].get("mode") else "")
        r["content"] = r["summary"]
        r["data"] = dict(r["data"], written=len(raw))
    else:
        r = dict(r)
        r["summary"] = "写回设备失败：%s" % adb.host_base_name(remote)
    return r


def do_root_remount(args: dict, ctx: dict) -> dict:
    """手动 adb root + adb remount（也是界面的「重新提权」按钮）。"""
    r = _force_root_remount(args)
    root_msg = (r["root"] or {}).get("msg") or ""
    remount_msg = (r["remount"] or {}).get("msg") or ""

    body = list(r.get("steps") or [])
    if not r["ok"]:
        body += ["", "提权没成功。",
                 "user 版固件无法 adb root；verity 卡住时可以在终端试 "
                 "`adb disable-verity` 之后重启设备。"]
    return {"ok": r["ok"],
            "summary": "；".join([m for m in (root_msg, remount_msg) if m]) or "提权完成",
            "content": "\n".join(body),
            "data": {"root": r["root"], "remount": r["remount"],
                     "privilege": r["privilege"]}}


def do_privilege(args: dict, ctx: dict) -> dict:
    """看当前的提权状态（缓存了什么、免提权前缀是哪几段）。"""
    st = _priv_state(str(args.get("serial") or "").strip())
    lines = [
        "adb root    : %s" % (st["rootMsg"] or "（还没跑过）"),
        "adb remount : %s" % (st["remountMsg"] or "（还没跑过）"),
        "当前免提权  : rooted=%s remounted=%s" % (
            "是" if st["rooted"] else "否", "是" if st["remounted"] else "否"),
        "",
        "这些路径不做 root / remount（本来就写得进去）：",
    ]
    lines += ["   " + p for p in device.DEFAULT_WRITABLE_PREFIXES]
    return {"ok": True, "summary": "已提权" if st["rooted"] else "未提权",
            "content": "\n".join(lines), "data": dict(st)}


def do_pull(args: dict, ctx: dict) -> dict:
    remote = str(args.get("remote") or "").strip()
    local = str(args.get("local") or "").strip()
    if not remote or not local:
        return {"ok": False, "summary": "pull 需要 remote 和 local",
                "content": "用法：remote=设备文件, local=本地保存路径"}
    parent = os.path.dirname(local)
    if parent:
        os.makedirs(parent, exist_ok=True)

    ok, out, err = _adb([*_pre(args), "pull", remote, local], max(_timeout(args), 120))
    return {"ok": ok,
            "summary": f"{'已拉取' if ok else '拉取失败'} {remote} -> {local}",
            "content": (out or err).strip()}


# ---------------------------------------------------------------------------
# 设备端写操作
# ---------------------------------------------------------------------------
# 搬自 device-file/ops.js 的 mkdir / remove / rename / chmod。
# 原来这四个全缺 —— 设备文件面板只能看不能改。
def _need(args: dict, key: str) -> str:
    return str(args.get(key) or "").strip()


def do_stat(args: dict, ctx: dict) -> dict:
    remote = _need(args, "remote")
    if not remote:
        return {"ok": False, "summary": "stat 需要 remote", "content": "给一个设备路径"}
    e = _stat_one(remote, args)
    if not e.get("ok"):
        return {"ok": False, "summary": "读取属性失败：%s" % remote,
                "content": e.get("error") or "", "data": e}

    desc = device.describe_type(e)
    lines = [
        "路径：%s" % e["path"],
        "类型：%s" % desc,
        "权限：%s（%s）" % (e["perms"], e["mode"]),
        "属主：%s:%s" % (e["owner"], e["group"]),
        "大小：%s（%d 字节）" % (device.human_size(e["size"]), e["size"]),
        "修改时间：%s" % (device.format_time(e["mtimeMs"]) or "（解析不出）"),
        "硬链接：%d" % e["links"],
    ]
    return {"ok": True, "summary": "%s  %s" % (e["name"], desc),
            "content": "\n".join(lines), "data": e}


def do_mkdir(args: dict, ctx: dict) -> dict:
    remote = _need(args, "remote")
    if not remote:
        return {"ok": False, "summary": "mkdir 需要 remote", "content": "给目录路径"}
    target = device.normalize_posix(remote)

    if _stat_one(target, args).get("ok"):
        return {"ok": False, "summary": "已存在：%s" % target,
                "content": "目录已经在了，换个名字或者直接进去"}

    ok, out, err = _adb([*_pre(args), "shell",
                         "mkdir -p " + adb.shell_quote(target)], _timeout(args))
    if not ok:
        return {"ok": False, "summary": "建目录失败：%s" % target,
                "content": (err or out).strip()[:400]}
    return {"ok": True, "summary": "已建目录 %s" % target, "content": target}


def do_delete(args: dict, ctx: dict) -> dict:
    remote = _need(args, "remote")
    if not remote:
        return {"ok": False, "summary": "delete 需要 remote", "content": "给要删的路径"}
    target = device.normalize_posix(remote)

    # 根目录绝对不删
    if target in ("", "/"):
        return {"ok": False, "summary": "拒绝删除根目录", "content": "/ 不能删"}

    st = _stat_one(target, args)
    if not st.get("ok"):
        return {"ok": False, "summary": "路径不存在：%s" % target,
                "content": st.get("error") or ""}

    recursive = (bool(st.get("isDir")) or bool(st.get("targetIsDir"))
                 or bool(args.get("recursive", True)))
    cmd = "rm -rf " if recursive else "rm -f "
    ok, out, err = _adb([*_pre(args), "shell",
                         cmd + adb.shell_quote(target)], _timeout(args))
    if not ok:
        return {"ok": False, "summary": "删除失败：%s" % target,
                "content": (err or out).strip()[:400]}
    return {"ok": True, "summary": "已删除 %s" % target,
            "content": target, "data": st}


def do_rename(args: dict, ctx: dict) -> dict:
    src = _need(args, "remote") or _need(args, "source")
    dst = _need(args, "to")
    if not src or not dst:
        return {"ok": False, "summary": "rename 需要 remote 和 to",
                "content": "用法：remote=原路径, to=新路径"}
    a = device.normalize_posix(src)
    b = device.normalize_posix(dst)

    overwrite = bool(args.get("overwrite"))
    if not overwrite and _stat_one(b, args).get("ok"):
        return {"ok": False, "summary": "目标已存在：%s" % b,
                "content": "加 overwrite=true 覆盖它"}

    ok, out, err = _adb([*_pre(args), "shell",
                         "mv %s%s %s" % ("-f " if overwrite else "",
                                         adb.shell_quote(a),
                                         adb.shell_quote(b))], _timeout(args))
    if not ok:
        return {"ok": False, "summary": "改名 / 移动失败",
                "content": (err or out).strip()[:400]}
    return {"ok": True, "summary": "%s → %s" % (a, b), "content": b}


def do_chmod(args: dict, ctx: dict) -> dict:
    remote = _need(args, "remote")
    mode = _need(args, "mode")
    if not remote or not mode:
        return {"ok": False, "summary": "chmod 需要 remote 和 mode",
                "content": "用法：remote=/system/bin/x, mode=755"}
    if not re.match(r"^[0-7]{3,4}$", mode):
        return {"ok": False, "summary": "权限写法不对：%s" % mode,
                "content": "mode 只能是三位或四位八进制，比如 755"}

    target = device.normalize_posix(remote)
    ok, out, err = _adb([*_pre(args), "shell",
                         "chmod %s %s" % (mode, adb.shell_quote(target))],
                        _timeout(args))
    if not ok:
        return {"ok": False, "summary": "chmod 失败：%s" % target,
                "content": (err or out).strip()[:400]}
    return {"ok": True, "summary": "chmod %s %s" % (mode, target),
            "content": "%s 即 %s" % (mode, device.octal_to_mode(mode))}


# ---------------------------------------------------------------------------
# shell / install / 提权
# ---------------------------------------------------------------------------
def do_shell(args: dict, ctx: dict) -> dict:
    cmd = str(args.get("command") or "").strip()
    if not cmd:
        return {"ok": False, "summary": "shell 需要 command", "content": "给一个要执行的命令"}

    ok, out, err = _adb([*_pre(args), "shell", cmd], _timeout(args))
    text = (out or "") + (("\n[stderr]\n" + err) if err.strip() else "")
    return {"ok": ok, "summary": f"$ {cmd[:60]}",
            "content": text.strip()[:MAX_TEXT] or "（没有输出）",
            "data": {"stdout": out, "stderr": err}}


def _xapk_split(local: str) -> tuple:
    """把 .xapk 里的分片 apk 解到临时目录，返回 (临时目录, [apk 路径…])。

    为什么不能只装 base：spacedesk 这类包 base 里带 split 名，单装报
    INSTALL_FAILED_MISSING_SPLIT —— split 只能 install-multiple 一次交齐。
    """
    d = tempfile.mkdtemp(prefix="xapk_")
    with zipfile.ZipFile(local) as z:
        names = [n for n in z.namelist() if n.lower().endswith(".apk")]
        z.extractall(d, names)
    paths = [os.path.join(d, n) for n in names]
    # base 排第一：install-multiple 按顺序认主包，config.* 只是分片
    paths.sort(key=lambda p: os.path.basename(p).startswith("config."))
    return d, paths


def do_install(args: dict, ctx: dict) -> dict:
    local = str(args.get("local") or "").strip()
    if not local:
        return {"ok": False, "summary": "install 需要 local", "content": "给 apk 路径"}
    if not os.path.exists(local):
        return {"ok": False, "summary": f"文件不存在：{local}", "content": local}

    if local.lower().endswith(".xapk"):
        try:
            tmp, paths = _xapk_split(local)
        except (OSError, zipfile.BadZipFile) as exc:
            return {"ok": False,
                    "summary": f"解不开 xapk：{os.path.basename(local)}",
                    "content": str(exc)}
        ok, out, err = _adb([*_pre(args), "install-multiple", "-r", *paths], 300)
        shutil.rmtree(tmp, ignore_errors=True)
    else:
        ok, out, err = _adb([*_pre(args), "install", "-r", local], 300)
    return {"ok": ok,
            "summary": f"{'已安装' if ok else '安装失败'} {os.path.basename(local)}",
            "content": (out or err).strip()[:MAX_TEXT]}


def do_apks(args: dict, ctx: dict) -> dict:
    """列本地 apk 目录，给界面「安装 APK…」弹窗选包用。

    默认目录是工程自带的 `platforms/` —— 用户把 apk 丢那儿，不递归：
    装包用的 apk 都是平铺放的，递归会把 node_modules 之类拖进来。
    """
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))))
    d = str(args.get("dir") or "").strip() or os.path.join(root, "platforms")
    if not os.path.isdir(d):
        return {"ok": False, "summary": f"目录不存在：{d}", "content": d}

    try:
        names = sorted(os.listdir(d))
    except OSError as exc:
        return {"ok": False, "summary": f"读不了目录：{d}", "content": str(exc)}

    items = []
    for name in names:
        if not name.lower().endswith((".apk", ".xapk")):
            continue
        full = os.path.join(d, name)
        try:
            st = os.stat(full)
        except OSError:
            continue
        items.append({"name": name, "path": full,
                      "size": st.st_size, "mtime": int(st.st_mtime * 1000)})
    # 新下的排最前：刚丢进目录的那个，通常就是这次要装的那个
    items.sort(key=lambda a: a["mtime"], reverse=True)
    return {"ok": True,
            "summary": "%s：%d 个 apk" % (d, len(items)),
            "content": "\n".join("%s\t%s" % (a["name"], a["size"])
                                 for a in items) or "（这个目录里没有 apk）",
            "data": {"dir": d, "apks": items}}


#: spacedesk 的端口。PC 端 spacedeskService 就在这个端口上听，viewer 也按它找
#: 服务器 —— 换端口得两头都改，没有收益。
SECONDARY_PORT = 28252
SECONDARY_PKG = "ph.spacedesk.beta"
#: 实测这台上还有 SAActivityDisplayUsb，但那是自家的 USB 直连显示协议，不走 TCP。
SECONDARY_ACT = "ph.spacedesk.httpwww.spacedesk.SAActivityConnect"


def _reverse_list(args: dict) -> list:
    """读这台设备当前的 reverse 隧道，返回 ['tcp:28252', …]。"""
    ok, out, _ = _adb([*_pre(args), "reverse", "--list"], 15)
    if not ok:
        return []
    return [ln.split()[-1] for ln in (out or "").splitlines() if ln.strip()]


def do_secondary(args: dict, ctx: dict) -> dict:
    """把设备变成电脑的副屏（spacedesk，走 USB 线）。

    两件事：① `adb reverse` 让设备侧的 28252 转回电脑，viewer 连
    `127.0.0.1:28252` 就等于连到 PC 上的 spacedeskService —— 不用同 Wi-Fi，
    也不受车机切换网络影响；② 把 viewer 拉起来。

    **服务器地址写不进去**：viewer 的服务器 IP 不在 shared_prefs 里（那儿只有
    一个 boolean），只能人手在界面上点「+」输入。所以这里只把通道和界面备好，
    最后一步留给用户。
    """
    serial = str(args.get("serial") or "").strip() or _effective_serial(args)
    if not serial:
        return {"ok": False, "summary": "先选一台设备",
                "content": "副屏是给**某一台**设备开的，多台同时在线时得指定 serial。"}
    a = dict(args)
    a["serial"] = serial
    try:
        port = int(args.get("port") or SECONDARY_PORT)
    except (TypeError, ValueError):
        port = SECONDARY_PORT

    dev = "tcp:%d" % port
    steps = []
    ok, out, err = _adb([*_pre(a), "reverse", dev, dev], 20)
    text = ((out or "") + (err or "")).strip()
    steps.append("$ adb -s %s reverse %s %s → %s"
                 % (serial, dev, dev, text or "（无输出）"))
    if not ok:
        low = text.lower()
        hint = ""
        if "no devices" in low or "offline" in low:
            hint = "\n设备不在线：USB 线插好 —— 这条通道只能走数据线。"
        elif "more than one" in low:
            hint = "\n连了多台设备，得指定 serial。"
        elif not text:
            hint = "\nadb 没回话：先确认 `adb devices` 里这台还在。"
        return {"ok": False, "summary": "没建起 reverse 通道",
                "content": "\n".join(steps) + hint,
                "data": {"serial": serial, "port": port}}

    # 拉起界面。am start 失败时退出码仍是 0，只能按文本判 —— 别信 ok。
    sok, sout, serr = _adb([*_pre(a), "shell",
                            "am start -n %s/%s" % (SECONDARY_PKG, SECONDARY_ACT)], 25)
    stext = ((sout or "") + (serr or "")).strip()
    started = bool(sok) and "Error" not in stext and "Exception" not in stext
    steps.append("$ am start -n %s/%s → %s"
                 % (SECONDARY_PKG, SECONDARY_ACT, stext or "（无输出）"))

    # 实测结论写进返回里，别只写「已建好」让用户以为差一步就能用：
    #   · TCP 通道本身是通的（从设备 nc 127.0.0.1:28252 打到 PC 侧 127.0.0.1:28252）；
    #   · 但 viewer 2.1.40 的手动填 IP 会卡在 IP-Validation，期间 PC 侧一条到 28252
    #     的连接都没有 —— 它校验不走 TCP，走 UDP 发现，adb reverse 只转 TCP；
    #   · 这台机也没有 USB 网络共享兜底（`svc usb setFunctions rndis,adb` 回 opId
    #     但 gadget 配置没变、也没有 rndis0 接口）。
    # 换台机器 / 换 app 版本可能就通了，所以动作留着，把判定摆明。
    tips = ("通道已建好（设备 tcp:%d → 本机 tcp:%d），TCP 实测能到 PC 的 spacedeskService。\n"
            "viewer 里点 + 填 127.0.0.1；若一直停在 IP-Validation，就是这个版本的已知问题：\n"
            "它校验走 UDP 发现，adb reverse 只转 TCP，接不住。"
            % (port, port))
    if not started:
        tips += "\n\n界面没拉起来：到设备上手动打开 spacedesk 再填地址。"
    return {"ok": True,
            "summary": "副屏通道已建 tcp:%d（%s）" % (port, serial),
            "content": "\n".join(steps) + "\n\n" + tips,
            "data": {"serial": serial, "port": port, "started": started,
                     "reverse": _reverse_list(a)}}


def do_secondary_off(args: dict, ctx: dict) -> dict:
    """拆掉副屏通道（一次清空这台设备的所有 reverse 隧道）。

    目前只有副屏在用 reverse，留半条反而更难查：`--list` 里看不出是谁建的。
    """
    serial = str(args.get("serial") or "").strip() or _effective_serial(args)
    if not serial:
        return {"ok": False, "summary": "先选一台设备", "content": "断开也得知道断哪一台。"}
    a = dict(args)
    a["serial"] = serial

    ok, out, err = _adb([*_pre(a), "reverse", "--remove-all"], 15)
    text = ((out or "") + (err or "")).strip()
    left = _reverse_list(a)
    return {"ok": ok,
            "summary": ("已断开副屏通道" if ok else "断开失败") + "（%s）" % serial,
            "content": ("$ adb -s %s reverse --remove-all → %s\n剩余隧道：%s"
                        % (serial, text or "（无输出）",
                           "、".join(left) if left else "（没有）")),
            "data": {"serial": serial, "left": left}}


#: `args` 透传的固定超时。够 push/pull 一个中等文件，又不至于卡死一轮；
#: 不开放给模型调 —— 给了就得再写一份「什么时候该调多大」的说明书，
#: 这正是原来那 41 个 action 长出来的路径（照 ffmpeg 插件的取舍）。
ARGS_TIMEOUT = 120

#: 这些 adb 子命令不需要先探设备。探了反而挡路：`adb devices` 本身就是探测，
#: 而 connect / start-server 是给「还没有设备」的场景用的。
_NO_DEVICE_CMDS = {"devices", "version", "start-server", "kill-server",
                   "connect", "disconnect", "help"}

#: `args` 透传时要**收成一条命令串**的子命令：它们把后面的参数用空格 join 起来
#: 交给设备 sh，多元素形态过不了 Windows 这一关 —— subprocess 为带空格的元素
#: 加的双引号在 adb.exe 的 argv 解析阶段就被吃掉了，join 出来自然没有了：
#: `["shell","echo","a  b"]` 到设备上是 `echo a  b`（双空格塌成单空格，
#: **不报错，只是结果错**）。收成单参数跟 `do_shell` 一致，是根治。
_SHELL_WRAP_CMDS = {"shell", "exec-out"}

#: shell 自己的这些选项要留在命令串**前面**，不能混进命令里。
_SHELL_FLAGS_WITH_VALUE = {"-t"}


def _needs_quote(tok: str) -> bool:
    """裸元素要不要补一层引号：**含空白、且自己一个引号都没带**。

    只在"空格会丢"时才补。带 `|` `>` 这类元字符的不补 —— 模型给
    `["shell","ls","|","grep","x"]` 的本意就是管道，补引号会把管道变成字面量；
    自己写过引号的也不重包，避免出现 `'"a b"'` 这种双向引用。
    """
    if not any(ch.isspace() for ch in tok):
        return False
    return not any(q in tok for q in "\"'")


def _collapse_shell_argv(argv: list) -> list:
    """把 `shell` / `exec-out` 后面的散参数收成**一条**命令串。

        ["shell","echo","a  b"]  →  ["shell","echo 'a  b'"]
        ["shell","sh","-c","for i in 1 2; do echo $i; done"]
                                 →  ["shell","sh -c 'for i in 1 2; do echo $i; done'"]

    引号用 `adb.shell_quote`（POSIX 单引号）：设备 sh 把整串当一个命令解析，
    `$i` 之类留给内层命令自己展开。其他子命令（push / pull / devices）不经过
    设备 sh，原样返回。
    """
    if len(argv) < 2 or str(argv[0]).lower() not in _SHELL_WRAP_CMDS:
        return argv

    head = [argv[0]]
    rest = [str(x) for x in argv[1:]]
    while rest and rest[0].startswith("-"):
        cur = rest.pop(0)
        head.append(cur)
        if cur in _SHELL_FLAGS_WITH_VALUE and rest:
            head.append(rest.pop(0))
    if not rest:
        return head

    cmd = " ".join(adb.shell_quote(t) if _needs_quote(t) else t for t in rest)
    return [*head, cmd]


def do_adb_args(args: dict, ctx: dict) -> dict:
    """把 `args` 原样当 adb 命令行跑（不含 `adb` 三个字母）。

    为什么留这条：devices / push / pull / shell / root / tcpip 都是 adb 自己的
    子命令，把它们各包一层 action 等于把 adb 手册重抄一遍，还挡了刁钻用法。
    这里不认白名单、不补参数 —— 加的只有三样：`-s <serial>` 前缀、固定超时，
    以及把 `shell` / `exec-out` 后面的散参数收成一条命令串（`_collapse_shell_argv`：
    不收的话引号在 adb.exe 那层就被吃掉，空格会静默塌掉）。反过来的事也做一件：
    args **开头全局选项区**里自带的 `-s` / `--serial` 先剥掉，只留顶层 serial 那一份；
    子命令后面的 `-s` 是它自己的参数（`pm list packages -s`），原样留着。
    """
    argv = [str(x) for x in (args.get("args") or []) if str(x).strip()]
    if not argv:
        return {
            "ok": False,
            "summary": "args 需要一条 adb 命令",
            "content": (
                "给一个字符串数组，第一个元素是 adb 子命令（不含 `adb` 本身）：\n"
                "  [\"devices\",\"-l\"]\n"
                "  [\"shell\",\"getprop\",\"ro.product.model\"]\n"
                "  [\"push\",\"D:/a.apk\",\"/sdcard/\"]\n"
                "看控件 / 点按 / 划屏 / 截屏走 device 工具（ui / tap / swipe / "
                "screenshot），日志走本工具的 action=logcat_start / logcat_search。"),
        }

    # 先剥掉 args 里自带的设备参数：顶层 serial 已经拼了一次 -s，再留着就成
    # `adb -s X -s X ...`。顶层没给时用剥出来的那个兜底（等价于用户原来的意思）。
    argv, inner_serial = _split_serial(argv)
    if not argv:
        return {"ok": False, "summary": "args 只有设备参数",
                "content": "剥掉 `-s <serial>` 之后没剩下子命令，补一条（如 shell）。"}
    if not str(args.get("serial") or "").strip() and inner_serial:
        args = dict(args)
        args["serial"] = inner_serial

    if argv[0].lower() not in _NO_DEVICE_CMDS:
        ok, why = _require_device(args)
        if not ok:
            return {"ok": False, "summary": "没有可用设备", "content": why}

    orig_argv = argv
    exec_argv = _collapse_shell_argv(argv)
    argv = [*_pre(args), *exec_argv]
    ok, out, err = _adb(argv, ARGS_TIMEOUT)
    text = (out or "") + (("\n[stderr]\n" + err) if err.strip() else "")
    return {"ok": ok,
            "summary": "adb " + " ".join(argv)[:60],
            "content": text.strip()[:MAX_TEXT] or "（没有输出）",
            "data": {"argv": argv, "collapsed": exec_argv != orig_argv,
                     "stdout": out, "stderr": err}}


def do_root(args: dict, ctx: dict) -> dict:
    ok, out, err = _adb([*_pre(args), "root"], _timeout(args))
    return {"ok": ok, "summary": "adb root", "content": (out or err).strip()}


def do_remount(args: dict, ctx: dict) -> dict:
    ok, out, err = _adb([*_pre(args), "remount"], _timeout(args))
    return {"ok": ok, "summary": "adb remount", "content": (out or err).strip()}


# ---------------------------------------------------------------------------
# 无线调试：端口固定 5555
# ---------------------------------------------------------------------------
# 车机上最常用的一步：USB 插着的时候把 adbd 切到 TCP 模式、**端口固定 5555**，
# 之后就不用再摸那根线（`adb connect <ip>:5555` 就回来）。
#
# 为什么要"固定"：
#   · Android 11+ 自带的「无线调试」每次都是**随机端口**，换一次就要重新配对一次；
#   · `adb tcpip 5555` 是自己指定端口的，adbd 重启后就一直听着 5555；
#   · 但设备一重启 adbd 又回到 USB-only —— 想跨重启也固定，得写
#     `persist.adb.tcp.port=5555`（要 root，工程版车机一般都能写）。
#
# 所以这里做三件事：写 persist 属性 → adb tcpip 5555 → 顺着问到的 IP 连上去。
TCPIP_PORT = 5555

_RE_SRC_IP = re.compile(r"\bsrc\s+(\d{1,3}(?:\.\d{1,3}){3})")
_RE_INET_IP = re.compile(r"\binet\s+(\d{1,3}(?:\.\d{1,3}){3})")
_RE_ANY_IP = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3})")


def _skip_ip(ip: str) -> bool:
    """回环 / 全零地址不能拿去 connect。"""
    return (not ip) or ip.startswith("127.") or ip == "0.0.0.0"


def _device_ip(args: dict) -> str:
    """问设备自己的 IP。四级降级：默认路由的 src → wlan0 → eth0 → dhcp 属性。

    `ip route` 里 `default ... src <ip>` 那个最准：车机常常同时挂着 wifi 和
    usb 网卡，只有默认路由用的那个地址是别人真能连过来的。
    精简过的车机未必有 `ip` 命令，退回 `getprop dhcp.*`（那是 dhcp 客户端
    拿到的地址，wifi 断了就是空的，所以顺序必须从"真在用的"往下退）。
    """
    probe = [
        ("ip route", _RE_SRC_IP),
        ("ip -f inet addr show wlan0", _RE_INET_IP),
        ("ip -f inet addr show eth0", _RE_INET_IP),
        ("getprop dhcp.wlan0.ipaddress", _RE_ANY_IP),
        ("getprop dhcp.eth0.ipaddress", _RE_ANY_IP),
    ]
    for cmd, rx in probe:
        ok, out, _ = _adb([*_pre(args), "shell", cmd], 8)
        if not ok or not (out or "").strip():
            continue
        lines = [ln for ln in out.splitlines() if ln.strip()]
        if cmd == "ip route":
            # 默认路由优先：别的路由（比如 usb 网段）也带 src，但不是对外的那个。
            # 默认路由那行**未必**带 src（常见写法只有 `default via … dev wlan0`），
            # 所以后面还要接着看别的行，不能因为默认行没 src 就整条放弃。
            head = [ln for ln in lines if ln.strip().startswith("default")]
            lines = head + [ln for ln in lines if ln not in head]
        for line in lines:
            hit = rx.search(line)
            if hit and not _skip_ip(hit.group(1)):
                return hit.group(1)
    return ""


def _address_online(address: str) -> bool:
    """adb devices 里有没有这条 ip:port（且状态是 device）。"""
    ok, out, _ = _adb(["devices"], 8)
    if not ok:
        return False
    return any(d["serial"] == address and d["state"] == "device"
               for d in parse_devices(out))


def do_tcpip(args: dict, ctx: dict) -> dict:
    """把 adbd 切到 TCP 模式（端口默认固定 5555），并顺手 adb connect。

    顺序是刻意的 —— **先问 IP，再切 TCP**。`adb tcpip` 会让 adbd 重启，
    USB 传输跟着闪断一两秒；那时候再去 `shell getprop` 经常正好撞上
    device offline，白失败一次（提示还很难看：像是设备坏了）。
    """
    serial = str(args.get("serial") or "").strip() or _effective_serial(args)
    if not serial:
        return {"ok": False, "summary": "先选一台设备",
                "content": "端口是给**某一台**设备切的，多台同时在线时得指定 serial。"}

    try:
        port = int(args.get("port") or TCPIP_PORT)
    except (TypeError, ValueError):
        port = TCPIP_PORT
    if not (1024 <= port <= 65535):
        return {"ok": False, "summary": "端口不合法：%s" % port,
                "content": "端口只能是 1024–65535（默认 5555）。"}

    # 后面所有命令都按这一台设备来（调用方可能根本没传 serial）
    a = dict(args)
    a["serial"] = serial

    want_connect = str(args.get("connect", "true")).lower() not in ("0", "false", "no")
    want_persist = str(args.get("persist", "true")).lower() not in ("0", "false", "no")

    steps = []
    warnings = []

    # ① IP：网络连接直接取，USB 连接就去问设备
    ip = str(args.get("ip") or "").strip()
    if not ip:
        if ":" in serial:
            ip = serial.split(":")[0]
            steps.append("当前是网络连接，IP 直接取 %s" % ip)
        else:
            ip = _device_ip(a)
            steps.append("设备 IP：%s" % (ip or "（没问出来，wifi 没连？）"))

    # ② 跨重启固定：persist.adb.tcp.port（要 root；写不上不算失败）
    persisted = None
    if want_persist:
        pok, pout, perr = _adb([*_pre(a), "shell",
                                "setprop persist.adb.tcp.port %d" % port], 10)
        ptext = (pout or perr or "").strip()
        # setprop 写不进去时**退出码常常还是 0**，所以得回头读一遍才算数
        gok, gout, _ = _adb([*_pre(a), "shell",
                             "getprop persist.adb.tcp.port"], 8)
        got = (gout or "").strip().splitlines()[0].strip() if gok and gout else ""
        persisted = bool(pok and got == str(port))
        steps.append("$ setprop persist.adb.tcp.port %d → %s"
                     % (port, ("已固定（重启也生效）" if persisted
                               else ("没写进去（需要 root；本次仍然照切）"
                                     + ("：" + ptext if ptext else "")))))
        if not persisted:
            warnings.append("persist.adb.tcp.port 没固定成功：设备重启后要重新切一次。"
                            "（先 `adb root` 再试，或者到开发者选项里开「无线调试」）")

    # ③ 切 TCP 模式。这一句会让 adbd 重启，USB 那一路会闪断
    ok, out, err = _adb([*_pre(a), "tcpip", str(port)], 25)
    text = ((out or "") + "\n" + (err or "")).strip()
    steps.append("$ adb -s %s tcpip %d → %s" % (serial, port, text or "（无输出）"))

    if not ok:
        low = text.lower()
        hint = ""
        if "not found" in low or "offline" in low or "no devices" in low:
            hint = "\n设备不在线：插好 USB（或先 `adb connect`）再试。"
        elif "root" in low or "permission" in low or "denied" in low:
            hint = ("\n有些固件要求 adbd 是 root 才能切 TCP —— 先 `adb root` 再试；"
                    "Android 11+ 也可以在开发者选项里开「无线调试」。")
        elif not text:
            hint = "\nadb 没回话。先用 `adb devices` 确认这台还在。"
        return {"ok": False, "summary": "adb tcpip %d 失败" % port,
                "content": "\n".join(steps) + hint,
                "data": {"serial": serial, "port": port, "ip": ip,
                         "persisted": persisted, "connected": False,
                         "steps": steps}}

    # ④ 等 adbd 回来（已经是网络连接时没有"USB 那一路"可等，别干等 20 秒）
    if ":" not in serial:
        _adb([*_pre(a), "wait-for-device"], 20)
        steps.append("$ adb wait-for-device → 等 adbd 回来")

    # ⑤ 连上去。连不上不算整体失败 —— tcpip 本身已经生效了，
    #    只是 IP 没问到 / wifi 没连 / 端口被占，界面要能把原因说清楚
    address = ""
    connected = False
    if ip:
        address = "%s:%d" % (ip, port)
        if want_connect:
            # adbd 刚被 tcpip 重启，可能还没开始监听 —— 立刻 connect 会被拒一次。
            # 试三轮（每轮 1 秒），别把"重启慢了"报成"连不上"。
            ctext = ""
            for attempt in range(3):
                cok, cout, cerr = _adb(["connect", address], 15)
                ctext = ((cout or "") + "\n" + (cerr or "")).strip()
                connected = bool(re.search(r"connected to|already connected",
                                          ctext, re.I)) or _address_online(address)
                if connected:
                    break
                if attempt < 2:
                    time.sleep(1.0)
            steps.append("$ adb connect %s → %s%s"
                         % (address, ctext or "（无输出）",
                            "" if connected or attempt == 0
                            else "（重试 %d 次后仍失败）" % (attempt + 1)))
            if not connected:
                warnings.append("tcpip 已经生效，但 %s 没连上（检查设备 wifi 与本机"
                                "是否同一网段；也可以手动 adb connect %s）"
                                % (address, address))
    else:
        warnings.append("没问出设备 IP —— 设备 wifi 没连的话是问不到的。"
                        "连上 wifi 后手动：adb connect <ip>:%d" % port)

    head = ("已切到 TCP 模式，端口固定 %d" % port) if connected \
        else ("已切到 TCP 模式（端口 %d）" % port)
    if connected:
        head += "，已连上 %s" % address
    if persisted:
        head += "；重启后仍然固定在 %d" % port

    body = steps[:]
    if warnings:
        body += ["", "注意："] + ["· " + w for w in warnings]
    body += ["", "以后不用插线：adb connect %s" % (address or "<设备IP>:%d" % port),
             "拔掉 USB 也不影响这条连接（USB 拔掉后 adb devices 里只剩这一条）。"]

    return {"ok": True,
            "summary": head,
            "content": "\n".join(body),
            "data": {"serial": serial, "port": port, "ip": ip,
                     "address": address, "connected": connected,
                     "persisted": persisted, "steps": steps,
                     "warnings": warnings}}


# ---------------------------------------------------------------------------
# 投屏（搬自 device-file/scrcpy.js）
# ---------------------------------------------------------------------------
#
# ⚠ 镜像窗口开在**跑后端的这台机器**上。后端在远端时你看不到它 ——
#   那种情况用 dry_run 拿命令，在你自己机器上跑。
#
# 参数拼装与退出分类这些纯逻辑在 _scrcpy，这里只负责「起进程、接输出、判结果」。
_SCRCPY = {"lock": threading.Lock(), "proc": None, "buf": None, "bin": "",
           "source": "", "args": [], "serial": "", "started": 0, "last": None}


def _visible_startupinfo():
    """Windows 下保证子进程窗口**可见**（对应原版的 `windowsHide: false`）。

    scrcpy 是 SDL GUI 程序：给它设 `STARTF_USESHOWWINDOW` + `SW_HIDE` 时，
    SDL 创建的第一个窗口会继承"隐藏启动" —— 表现为「日志里明明在投
    （`INFO: Texture: WxH`），屏幕上却什么都没有」。所以必须是 SW_SHOWNORMAL。

    （Python 的 `subprocess.Popen` 没有 `windowsHide` 参数，那个是 `run()` 的；
    这里显式给一份 startupinfo，把意图写清楚，不靠默认值。）
    """
    if not _plat.is_win():
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 1          # SW_SHOWNORMAL
    return si


def _scrcpy_pump(buf, stream, pipe):
    """把一路输出喂进 LineBuffer（后台线程）。"""
    try:
        for raw in iter(pipe.readline, b""):
            buf.push(stream, adb._decode(raw))
    except Exception:
        pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def _scrcpy_watch(proc, buf):
    """等 scrcpy 退出，按原版 classifyOutcome 归档这次的结果。

    为什么单独守着：投屏**正常结束**（用户关窗口）不该报错，而「投了 66 秒
    被链路掐断」也不该报「投屏失败」—— 那会让用户觉得"我明明投成功了，
    怎么提示失败"。分类逻辑在 `_scrcpy.classify_outcome`，这里只记录结果，
    让 `scrcpy_status` 能查。
    """
    try:
        proc.wait()
    except Exception:
        pass
    ms = max(0, int(time.time() * 1000) - int(_SCRCPY.get("started") or 0))
    tail = buf.tail()
    outcome = _scrcpy.classify_outcome({
        "code": proc.returncode, "tail": tail, "ms": ms,
        "try_no": 1, "device_back": False,
    })
    with _SCRCPY["lock"]:
        _SCRCPY["last"] = {"outcome": outcome, "exit": proc.returncode,
                           "ms": ms, "tail": tail, "at": int(time.time() * 1000)}


def do_scrcpy(args: dict, ctx: dict) -> dict:
    """投屏（scrcpy）。

    三件事按原版的顺序来，每件都对应一个实测踩过的坑：

      ① **输出必须接住** —— 原版最一开始用 `stdio:'ignore'`，于是 scrcpy 秒退
         （adb 版本不一致 / 设备未授权 / 连不上）时界面**完全没反应**，
         用户只能看到「点了没反应」。这里接住输出，并在启动后等 2.5 秒：
         进程已经退出就把原因直接返回。
      ② **adb 版本要对上** —— 车机上一般挂着某个具体 SDK 的 adb，scrcpy 默认
         自己找 PATH 上的，Windows 上很容易撞 `adb server version (41) doesn't
         match this client (39)`。scrcpy 3.x 没有 `--adb` 选项，但它认 `ADB`
         环境变量，所以用环境变量指过去。
      ③ **多设备必须带 -s** —— 否则 scrcpy 只回一句 `Multiple devices` 就退出。
    """
    project = (wspath.base_of(args, ctx) or str(args.get("project") or "").strip()
               or os.getcwd())
    cfg = _scrcpy.resolve_bin(str(args.get("scrcpy_path") or _cfg_get("scrcpy_path", "") or ""),
                              dir_hint=_cfg_get("scrcpy_dir", ""))

    serial = str(args.get("serial") or "").strip()
    blocked = ""
    if not serial:
        # 只连一台就自动用它；多台必须显式选 —— 不然 scrcpy 只会回 Multiple devices
        d = _list_devices(project)
        serial = device.auto_serial(d["devices"])
        if not serial:
            online = [x for x in d["devices"] if x.get("state") == "device"]
            if len(online) > 1:
                blocked = ("连了 %d 台设备，没法替你选 —— 指定 serial 再投。\n"
                           "（不指定的话 scrcpy 只会回一句 Multiple devices 就退出）"
                           % len(online))
            elif not online:
                blocked = "没有在线设备，投不了。"

    extra = args.get("extra")
    if extra is None:
        extra = str(args.get("scrcpy_args") or "")
    argv = _scrcpy.build_args({
        "serial": serial,
        "window_title": str(args.get("window_title") or "")
                        or ("scrcpy · " + (serial or "设备")),
        "extra": extra,
        "always_on_top": str(args.get("always_on_top", "")).lower() in ("1", "true", "yes"),
    })
    # `resolve_adb` 在环境变量 / local.properties 都没命中时会退回**裸名**
    # （`adb.exe`）。裸名指不了路 —— scrcpy 照样自己去 PATH 上找，等于第 ② 条
    # 那个坑没解决。所以先按 PATH 把它解成绝对路径再塞进 ADB。
    adb_cmd = _runner().adb
    if adb_cmd and not os.path.isabs(adb_cmd):
        adb_cmd = _scrcpy.which(adb_cmd) or adb_cmd
    env = _scrcpy.build_env(os.environ, adb_cmd,
                            server_path=str(_cfg_get("scrcpy_server", "") or ""))
    line = " ".join([cfg["bin"]] + argv)
    meta = {"command": line, "bin": cfg["bin"], "source": cfg["source"],
            "args": argv, "serial": serial, "ADB": env.get("ADB", "")}

    # 只要命令：给「后端在远端、窗口得在自己机器上开」的场合用
    if blocked or str(args.get("dry_run", "")).lower() in ("1", "true", "yes"):
        return {"ok": not blocked,
                "summary": blocked or line,
                "content": (blocked + "\n\n" + line) if blocked else line,
                "data": meta}

    buf = _scrcpy.LineBuffer()
    try:
        proc = subprocess.Popen(
            [cfg["bin"]] + argv,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            startupinfo=_visible_startupinfo(),
            # **别**加 DETACHED_PROCESS：scrcpy 会失去控制台，它拉起设备端 server
            # 时 Windows 会给那个 adb **另开一个可见黑窗**。用户顺手关掉 = 投屏
            # 立刻 Device disconnected 退出，表现成「关不掉的 adb + 投屏莫名失败」。
            creationflags=0,
        )
    except (FileNotFoundError, OSError) as e:
        return {"ok": False, "summary": "找不到 scrcpy",
                "content": ("起不来：%s\n\n给的位置：%s（%s）\n"
                            "把它放到项目根的 scrcpy/ 目录（里面应有 scrcpy.exe 和"
                            " scrcpy-server），或在 agent_config.json 里填 "
                            "scrcpy_dir / scrcpy_path 指过去。"
                            % (e, cfg["bin"], cfg["source"])),
                "data": dict(meta, error=str(e))}

    for stream, pipe in (("out", proc.stdout), ("err", proc.stderr)):
        threading.Thread(target=_scrcpy_pump, args=(buf, stream, pipe),
                         daemon=True).start()

    # 等一小会儿再看：秒退（版本对不上 / 未授权 / 连不上）都发生在这几秒内。
    # 少了这一步，用户只会看到一句"已启动"，然后屏幕上什么都没有 —— 无从下手。
    deadline = time.time() + 2.5
    while time.time() < deadline and proc.poll() is None:
        time.sleep(0.1)

    if proc.poll() is not None:
        tail = buf.tail()
        broken = _scrcpy.classify_exit({"code": proc.returncode, "tail": tail}) == "broken"
        hint = ""
        if "Multiple devices" in tail:
            hint = "\n（多台设备：指定 serial 再投）"
        elif "doesn't match this client" in tail or "adb server version" in tail:
            hint = "\n（adb 版本不一致：让 ADB 环境变量指向同一份 adb）"
        elif _scrcpy.is_link_break(tail):
            hint = "\n（链路类问题：设备掉了或者 adb server 被重启，插好设备再试）"
        content = ["scrcpy 立刻退出了（启动后 %.1f 秒内）"
                   % max(0.0, 2.5 - (deadline - time.time())),
                   ("判定：链路 / 执行失败" if broken else "判定：没有报错就退了"), ""]
        if tail:
            content += ["输出：", tail, ""]
        if hint:
            content.append(hint.strip())
            content.append("")
        content += ["$ " + line,
                    "用的 scrcpy：%s（%s）" % (cfg["bin"], cfg["source"]),
                    "ADB：%s" % (env.get("ADB") or "（未改，scrcpy 自己找）")]
        return {"ok": False,
                "summary": "scrcpy 立刻退出（退出码 %s）" % proc.returncode,
                "content": "\n".join(content),
                "data": dict(meta, exit=proc.returncode, outcome="failed", tail=tail)}

    with _SCRCPY["lock"]:
        old = _SCRCPY.get("proc")
        if old is not None and old.poll() is None:
            try:
                old.terminate()          # 一次只留一个镜像窗口
            except Exception:
                pass
        _SCRCPY.update({"proc": proc, "buf": buf, "bin": cfg["bin"],
                        "source": cfg["source"], "args": argv, "serial": serial,
                        "started": int(time.time() * 1000), "last": None})
    threading.Thread(target=_scrcpy_watch, args=(proc, buf), daemon=True).start()

    return {"ok": True, "summary": "投屏已启动（pid %s）" % proc.pid,
            "content": ("$ %s\n\n用的 scrcpy：%s（%s）\nADB：%s\n\n"
                        "镜像窗口开在**跑后端的这台机器**上 —— 后端在远端的话"
                        "你看不到它，那就用 dry_run 拿命令在自己机器上跑。\n"
                        "关掉镜像窗口即可结束，也可以调 scrcpy_stop。"
                        % (line, cfg["bin"], cfg["source"],
                           env.get("ADB") or "（未改，scrcpy 自己找）")),
            "data": dict(meta, pid=proc.pid)}


def do_scrcpy_status(args: dict, ctx: dict) -> dict:
    """看投屏还活着没、上一次是怎么退出的。"""
    with _SCRCPY["lock"]:
        snap = dict(_SCRCPY)
    proc = snap.get("proc")
    running = proc is not None and proc.poll() is None
    last = snap.get("last")

    lines = ["scrcpy: %s" % (snap.get("bin") or "（还没起过）")]
    if snap.get("source"):
        lines.append("来源  : " + snap["source"])
    lines.append("状态  : " + ("运行中（pid %s）" % proc.pid if running
                               else ("已退出" if proc is not None else "没起过")))
    if last:
        lines += ["", "上次退出：%s（退出码 %s，跑了 %.1f 秒）"
                  % (last["outcome"], last["exit"], last["ms"] / 1000.0)]
        if last.get("tail"):
            lines += ["", last["tail"]]
    return {"ok": True,
            "summary": ("运行中 pid %s" % proc.pid) if running else "未运行",
            "content": "\n".join(lines),
            "data": {"running": running, "pid": proc.pid if running else None,
                     "command": " ".join([snap.get("bin") or ""] + (snap.get("args") or [])).strip(),
                     "last": last}}


def do_scrcpy_stop(args: dict, ctx: dict) -> dict:
    """结束投屏（等价于关掉镜像窗口）。"""
    with _SCRCPY["lock"]:
        proc = _SCRCPY.get("proc")
    if proc is None or proc.poll() is not None:
        return {"ok": True, "summary": "没有在跑的投屏", "content": ""}
    try:
        proc.terminate()
    except Exception as e:
        return {"ok": False, "summary": "结束失败", "content": str(e)}
    return {"ok": True, "summary": "已结束投屏（pid %s）" % proc.pid,
            "content": "（窗口可能还要一两秒才关掉）"}


# ---------------------------------------------------------------------------
# 截屏流（<工作区>/.ai/adb_screen/）
# ---------------------------------------------------------------------------
# 定位：让模型"看到"设备画面。每秒一张存到磁盘，要看的时候取最新那张，
# 交给 image 工具转成多模态内容 —— 不在这里直接发图，因为图片走的是
# 内置 image 工具那条裁剪链路（它有 90 万字符额度，插件没有）。

def _screen_dir(ctx: dict) -> str:
    """截屏落盘目录：`<ai_dir>/adb_screen`。没工作区就没地方存。"""
    ai = str((ctx or {}).get("ai_dir") or "").strip()
    return os.path.join(ai, "adb_screen") if ai else ""


def _screen_params(args: dict) -> tuple:
    """把 interval / keep 收进合法范围，别让模型填出 0.01 秒或 99999 张。"""
    try:
        interval = float(args.get("interval") or _screen.DEFAULT_INTERVAL)
    except (TypeError, ValueError):
        interval = _screen.DEFAULT_INTERVAL
    interval = max(_screen.MIN_INTERVAL, min(interval, _screen.MAX_INTERVAL))
    try:
        keep = int(args.get("keep") or _screen.DEFAULT_KEEP)
    except (TypeError, ValueError):
        keep = _screen.DEFAULT_KEEP
    keep = max(1, min(keep, _screen.MAX_KEEP))
    return interval, keep


def _screen_lead(path: str) -> str:
    """给模型的操作指引：直接给出 image 的调用参数，省得它自己拼。"""
    return ("要看画面：image({\"path\": \"%s\"})（image 在工具表里才用得上）。" % path)


def do_screen_start(args: dict, ctx: dict) -> dict:
    """开始定时截屏。先同步截一张，顺便验证设备真能出图。"""
    out = _screen_dir(ctx)
    if not out:
        return {"ok": False, "summary": "没有工作区",
                "content": "截屏要落到工作区的 .ai 下，请先打开一个工作区。"}
    interval, keep = _screen_params(args)
    rec = _screen.start(_runner().adb, _pre(args), out, interval, keep,
                        serial=str(args.get("serial") or ""))
    first = rec.capture_once()
    st = rec.status()
    if not first:
        rec.stop()
        _screen.stop()
        return {"ok": False, "summary": "截屏失败：%s" % (st.get("error") or "未知原因"),
                "content": "设备连不上或没有截屏权限。先用 adb({action:\"devices\"}) "
                           "确认设备在线，必要时 root 后再试。"}
    return {
        "ok": True,
        "summary": "已开始截屏（每 %.1f 秒一张，留最近 %d 张）" % (interval, keep),
        "content": ("已开始截屏。\n目录：%s\n间隔：%.1f 秒，只保留最近 %d 张"
                    "（更早的会被自动删掉）。\n最新一张：%s\n\n%s"
                    % (out, interval, keep, first, _screen_lead(first))),
        "data": st,
    }


def do_screen_stop(args: dict, ctx: dict) -> dict:
    """停止截屏流。已经停着也回 ok —— 重复调用不该报错。"""
    rec = _screen.stop()
    if rec is None:
        return {"ok": True, "summary": "没有在跑的截屏", "content": ""}
    st = rec.status()
    return {"ok": True,
            "summary": "已停止截屏（共 %d 张）" % st.get("count", 0),
            "content": ("文件留在 %s，需要时还能用 image 看。"
                        % st.get("dir")),
            "data": st}


def do_screen_status(args: dict, ctx: dict) -> dict:
    """看截屏流的状态：在不在跑、目录里有什么、最新一张是哪张。"""
    out = _screen_dir(ctx)
    rec = _screen.current()
    if rec is not None:
        st = rec.status()
    else:
        # 没在跑：也给一份"目录里还剩什么"，否则用户不知道之前截的还有没有
        files = []
        if out and os.path.isdir(out):
            files = sorted(glob.glob(os.path.join(out, "f*.png")),
                           key=lambda p: os.path.getmtime(p))
        st = {"running": False, "dir": out, "interval": 0,
              "keep": _screen.DEFAULT_KEEP, "serial": "", "count": 0,
              "latest": files[-1] if files else "",
              "files": len(files), "bytes": 0, "elapsed": 0, "error": ""}
    latest = st.get("latest") or ""
    line = ("在跑：每 %.1f 秒一张，已截 %d 张，目录里 %d 张（%.1f MB）"
            % (st.get("interval") or 0, st.get("count") or 0,
               st.get("files") or 0, (st.get("bytes") or 0) / 1048576.0)
            if st.get("running") else
            "没在跑；目录里还有 %d 张历史截图" % (st.get("files") or 0))
    body = line + ("\n最新一张：%s\n%s" % (latest, _screen_lead(latest))
                   if latest else "")
    if st.get("error"):
        body += "\n最近一次失败：%s" % st["error"]
    return {"ok": True, "summary": line.split("；")[0], "content": body, "data": st}


def do_screen_shot(args: dict, ctx: dict) -> dict:
    """立刻截一张（不依赖后台流在不在跑），返回路径供 image 使用。"""
    out = _screen_dir(ctx)
    if not out:
        return {"ok": False, "summary": "没有工作区",
                "content": "截屏要落到工作区的 .ai 下，请先打开一个工作区。"}
    rec = _screen.current()
    if rec is None or not rec.running():
        # 没开流：用一个不启动线程的临时 Recorder，行为一致（同一套命名/清理）
        interval, keep = _screen_params(args)
        rec = _screen.Recorder(_runner().adb, _pre(args), out, interval, keep,
                               serial=str(args.get("serial") or ""))
        os.makedirs(out, exist_ok=True)
        rec._trim()
    path = rec.capture_once()
    if not path:
        return {"ok": False,
                "summary": "截屏失败：%s" % (rec.last_error or "未知原因"),
                "content": "设备连不上或没有截屏权限。先用 adb({action:\"devices\"}) "
                           "确认设备在线。"}
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    # 把「图多大 / 屏幕多大」一起给出来：模型看图点位置时最容易犯的错，是把
    # 缩略图上量到的坐标直接拿去 input tap。两个尺寸摆在一起，换算比例就不用猜；
    # 要精确点某个控件还是走 action=ui（那里直接给控件中心点）。
    img_w, img_h = _png_size(path)
    dev = _ui_size(args)
    body = "刚截到的画面：%s\n%s" % (path, _screen_lead(path))
    if img_w and dev:
        body += "\n" + _scale_note(img_w, img_h, dev)
    return {"ok": True,
            "summary": "已截一张（%.1f MB）" % (size / 1048576.0),
            "content": body,
            "data": {"path": path, "bytes": size,
                     "image": [img_w, img_h], "device": dev}}


def _png_size(path: str) -> tuple:
    """PNG 的 IHDR：宽高在第 16~23 字节，大端。读不出来返回 (0, 0)。"""
    try:
        with open(path, "rb") as fp:
            head = fp.read(24)
    except OSError:
        return (0, 0)
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        return (0, 0)
    return (int.from_bytes(head[16:20], "big"),
            int.from_bytes(head[20:24], "big"))


#: 分辨率缓存（per serial）。`wm size` 是一次 adb 往返（实测 133ms），而点按
#: 快路径每次都要用它把屏幕坐标换成设备坐标 —— 不缓存等于每点一下白付 133ms。
#: 带 600 秒过期：改过 `wm size` override 或折叠屏换形态之后不至于长期用错的数。
_WM = {}
_WM_TTL = 600


def _wm_size(args: dict) -> str:
    """设备的真实分辨率，如 "1080x2400"。拿不到返回空串。"""
    key = str(args.get("serial") or "").strip() or "_default"
    hit = _WM.get(key)
    now = time.time()
    if hit and now - hit[1] < _WM_TTL:
        return hit[0]
    try:
        ok, out, _ = _adb([*_pre(args), "shell", "wm size"], 15)
    except Exception:      # noqa: BLE001
        return ""
    m = re.search(r"(\d+)x(\d+)", out or "") if ok else None
    if not m:
        return ""
    _WM[key] = (m.group(0), now)
    return m.group(0)


#: 界面坐标系尺寸缓存（per serial）。跟 `_WM` 分开存：`_WM` 是 native（`wm size`），
#: 这个才是当前方向下的 UI 尺寸 —— 横屏设备上两者是互换的。
_UI_SZ = {}


def _ui_size(args: dict) -> str:
    """UI 坐标系的尺寸，如横屏下的 "1280x720"。拿不到回落 `_wm_size`。

    为什么不能直接用 `wm size`：它报的是 **native（rotation 之前）** 的尺寸，
    而控件树 bounds、截图、滑动起止点用的都是**当前方向**的逻辑尺寸。
    竖屏上两者相同，横屏（车机 / 电视盒子）上正好互换。拿 native 去比控件树，
    会误报「控件树没铺满，底部 N px 没有节点」；拿它算滑动起止点也会偏。
    `dumpsys window displays` 里的 `cur=WxH` 才是逻辑尺寸。

    注入路径也必须用这个。scrcpy 服务端的 screen size 取的就是 display 的
    `deviceSize`，sendevent 的心跳也是按显示坐标系算 ABS 归一化 —— 两处都不认
    `wm size` 那个 native。拿 native 去算，横屏机型上 x 轴被放大、y 轴被缩小：
    实测 1280x720 的面板按 720x1280 换算，x 乘 1.78、y 乘 0.56，点 (974,240)
    实际注入 (1731,135) 落到屏幕外，而 x 小的点偏得少，看起来「偶尔能中」。
    """
    key = str(args.get("serial") or "").strip() or "_default"
    hit = _UI_SZ.get(key)
    now = time.time()
    if hit and now - hit[1] < _WM_TTL:
        return hit[0]
    try:
        ok, out, _ = _adb([*_pre(args), "shell", "dumpsys window displays"], 20)
    except Exception:      # noqa: BLE001
        ok, out = False, ""
    m = re.search(r"\bcur=(\d+x\d+)", out or "") if ok else None
    if not m:
        return _wm_size(args)
    _UI_SZ[key] = (m.group(1), now)
    return m.group(1)


def _scale_note(img_w: int, img_h: int, dev: str) -> str:
    """图上坐标 → 设备坐标，给出这一张的具体倍数和一个例子。"""
    m = re.match(r"(\d+)x(\d+)", dev or "")
    if not m:
        return ""
    dev_w, dev_h = int(m.group(1)), int(m.group(2))
    if (dev_w, dev_h) == (img_w, img_h):
        return ("这张图和屏幕一样大（%dx%d），图上坐标就是设备坐标。" % (img_w, img_h))
    ratio = dev_w / float(img_w) if img_w else 1.0
    return ("这张图 %dx%d，屏幕 %dx%d：图上量到的 (x, y) 要乘 %.2f 才是设备坐标"
            "（例：图上 (300, 800) → 设备 (%d, %d)）。"
            "要精确点某个控件别靠这个，用 device action=ui 直接拿控件中心点。"
            % (img_w, img_h, dev_w, dev_h, ratio,
               round(300 * ratio), round(800 * ratio)))


# ---------------------------------------------------------------------------
# 界面控件坐标（uiautomator dump）
# ---------------------------------------------------------------------------
# 为什么专门加这一个动作：模型"点错位置"是这套流程里最常见的失败 —— 它看的是
# 截图，靠目测估坐标，1080 宽的图上偏 30 像素就点到隔壁去了（实测点不进图标）。
# uiautomator dump 给的是控件真实 bounds，取中心点直接 input tap，不经过任何
# 缩放换算，也不靠眼睛。
_UI_NODE_RE = re.compile(r"<node\b([^>]*)/?>")
_UI_ATTR_RE = re.compile(r'([\w:-]+)="([^"]*)"')
_UI_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def _ui_text(raw) -> str:
    """dump 里的属性值是 XML 转义过的（`&amp;` / `&quot;`），转回原文再看。"""
    return html.unescape(raw or "").strip()


#: 这几个类名说明「这块区域是自绘 / 内嵌渲染」，dump 里看不到里面的控件：
#: 地图、视频、WebView、Flutter 都是这样。判断「卡片在不在」时它们是关键
#: 证据 —— 有一块 900x200 的 SurfaceView 在，就说明那块东西确实在画，
#: 只是它里面的文字不会出现在控件树里。
_RENDER_CLASSES = ("android.view.SurfaceView", "android.view.TextureView",
                   "android.webkit.WebView", "android.view.View",
                   "android.widget.VideoView")


def _parse_ui_xml(xml: str, keep_all: bool = False) -> list:
    """把 dump 出来的 XML 拍成控件表。

    默认只留「可能被点」的那些。`keep_all=True` 时额外保留有 resource-id 的
    容器和自绘/渲染类节点 —— 这是为了回答「这块东西在不在」，那种判断不需要
    坐标，只需要证据；纯布局的 FrameLayout 仍然不列（一屏三十几个全是噪声）。

    逐个 node 用正则扫，不走 ElementTree：这份 XML 里属性值带 `&quot;`、
    还夹着中文和 emoji，真当结构化解有一半概率抛 ParseError，而它本质上
    就是一行一个 node 的扁平结构。
    """
    out = []
    for hit in _UI_NODE_RE.finditer(xml or ""):
        attrs = {k: v for k, v in _UI_ATTR_RE.findall(hit.group(1))}
        bounds = _UI_BOUNDS_RE.search(attrs.get("bounds") or "")
        if not bounds:
            continue
        l, t, r, b = (int(x) for x in bounds.groups())
        if r <= l or b <= t:
            continue
        text = _ui_text(attrs.get("text"))
        desc = _ui_text(attrs.get("content-desc"))
        rid = _ui_text(attrs.get("resource-id"))
        cls = _ui_text(attrs.get("class"))
        clickable = (attrs.get("clickable") or "").lower() == "true"
        # scrollable 是"这里能滑"的唯一可靠来源：桌面翻页、列表滚动、
        # 下拉刷新都在它身上。模型找不着目标时最容易漏的就是这个 ——
        # 它看到一个空界面就断定"控件不在"，其实是卡片在下一页。
        scrollable = (attrs.get("scrollable") or "").lower() == "true"
        # 文本 / 描述 / id 全空又不可点、也不可滑的，是纯布局容器
        if not (clickable or scrollable or text or desc):
            if not keep_all:
                continue
            # keep_all 也不把纯容器全倒出来：只留有 id 的（说明作者给它起过名，
            # 通常是有意义的模块）和自绘/渲染类（证明这里画了东西）。
            if not (rid or cls in _RENDER_CLASSES):
                continue
        label = text or desc or rid.split("/")[-1] or cls.split(".")[-1] or "(空)"
        out.append({"label": label, "text": text, "desc": desc, "id": rid,
                    "class": cls, "clickable": clickable,
                    "scrollable": scrollable,
                    "bounds": [l, t, r, b],
                    "center": [(l + r) // 2, (t + b) // 2],
                    "size": [r - l, b - t]})
    # 按视觉顺序排：先上后下、先左后右。dump 的原始顺序有时是 z 序，读起来乱。
    out.sort(key=lambda n: (n["bounds"][1] // 24, n["bounds"][0]))
    return out


def _ui_cover(xml: str, dev: str) -> str:
    """控件树的覆盖范围 vs 屏幕尺寸，不铺满就返回一句报警（否则空串）。

    为什么需要这条：`uiautomator dump` 吐的是 accessibility 的树，而它会先
    按**可见区**裁剪 —— 节点跟可见区求交为空就整枝不进树。被裁掉那部分的
    控件在 XML 里**根本不存在**。这不是 ui 漏读，不是 app 没画，也**不是
    布局溢出**（实测那台车机 DecorView 到 LinearLayout 都是 0,0-1280,720，
    铺满整屏，GridLayout 也在容器内）。

    实测（Android 9 车机 `com.server.btui/.HfpMainActivity` 拨号盘）：
    根节点 `action_bar_root` 只有 `0,0-1280,559`，屏幕 1280x720，
    `hfp_dial_key_0` 在整份 XML 里都不存在（`all=1` 全量 22 个节点也没有），
    底下一整行 `* 0 #` 被裁掉 —— 但那一行肉眼看得见、tap 也点得中，
    `dumpsys activity top` 的 View Hierarchy 里它就在（绝对 354,585-482,669）。
    模型于是把「表里没有」读成「界面上没有」，转头去截图目测、或者按网格
    硬算坐标，两种情况都实测发生过，所以这个判断必须由工具主动说，
    而且说了之后要自己用 View Hierarchy 补 —— 不能指望读的人自己去比对。

    判据：dump 里**第一个** node 的 bounds（就是根容器，纯布局节点，
    `_parse_ui_xml` 会把它过滤掉，所以这里直接在原文上取），和 `wm size` 比。
    只认「锚在左上角 + 宽度过半」的根节点：真正的布局裁剪是这种形态
    （实测就是 `0,0-1280,559`）。弹窗 / 底部弹层的根节点要么不从 (0,0) 起、
    要么上下留白居中，它们「没铺满」是有意的，报出来只会变噪声
    （实测 CarPlay 配对弹窗正是这种）。
    差 5% 以内也不报：状态栏占位、圆角留白都在这条线里。
    """
    m = re.search(r"(\d+)\s*x\s*(\d+)", dev or "")
    hit = _UI_NODE_RE.search(xml or "")
    if not (m and hit):
        return ""
    sw, sh = int(m.group(1)), int(m.group(2))
    if sw <= 0 or sh <= 0:
        return ""
    attrs = {k: v for k, v in _UI_ATTR_RE.findall(hit.group(1))}
    b = _UI_BOUNDS_RE.search(attrs.get("bounds") or "")
    if not b:
        return ""
    l, t, r, bo = (int(x) for x in b.groups())
    if l > 5 or t > 5 or (r - l) < sw * 0.5:
        return ""
    tol_w, tol_h = max(8, sw * 0.05), max(8, sh * 0.05)
    gap_r, gap_b = sw - r, sh - bo
    if gap_r <= tol_w and gap_b <= tol_h:
        return ""
    where = []
    if gap_b > tol_h:
        where.append("底部 %d px" % gap_b)
    if gap_r > tol_w:
        where.append("右侧 %d px" % gap_r)
    return ("**报警：控件树没铺满屏幕** —— 只覆盖 (%d,%d)-(%d,%d)，屏幕 %dx%d，"
            "%s 里**根本没有节点**。\n"
            "  这不是 ui 漏读，也不是布局溢出：uiautomator 的树是按 accessibility"
            "的**可见区**裁过的，节点跟可见区求交为空就整枝不进树。\n"
            "  → 下面会顺手用 `dumpsys activity top` 的 View Hierarchy 把屏外那些"
            "控件补回表里（标 [VH补]，绝对坐标，直接 tap 就行）。\n"
            "  → 补不回来才需要 screen_shot + image：这张表答「结构」（在不在、坐标、"
            "文本、层级），图答「渲染」（自绘文字长什么样、图标是哪个、颜色/花屏）。"
            % (l, t, r, bo, sw, sh, " / ".join(where) or "这块区域"))


#: 问前台窗口的那一段 shell。`do_ui` 会把它拼进合并命令（同一次 adb 往返），
#: 单独调用时也走这条 —— 两处必须是**同一个** grep，否则合并之后报出来的前台
#: 和单独问的对不上，排查时会怀疑「到底哪个是真的」。
_FOCUS_GREP = ("dumpsys window 2>/dev/null"
               " | grep -E 'mCurrentFocus|mFocusedApp'")

#: 取控件树的那条 shell：dump + cat + 前台窗口一次拿齐。
#: do_ui 和「tap 按文字找中心点」共用 —— 两处各写一份，改参数时必然漏一处。
_UI_DUMP_CMD = ("uiautomator dump %s 2>&1; echo __DUMP_END__; cat %s 2>/dev/null;"
                " echo __XML_END__; %s")


def _parse_focus(text) -> str:
    """从 _FOCUS_GREP 的输出里取 `包名/Activity`。"""
    hits = re.findall(r"[A-Za-z][\w.]*/[\w.$]+", text or "")
    hits = [h for h in hits if not h.startswith("android.view.")]
    return hits[0] if hits else ""


def _current_focus(args: dict) -> str:
    """当前前台窗口，形如 com.android.launcher3/.activity.MainActivity。

    顺手一起取，是因为模型每到一个新界面都要用 shell 跑一遍 dumpsys 问「这是哪
    个页面」，一次一调、还经常写错 grep。dump 本身就要连设备，捎带一句话几乎
    不增加等待，却能省掉一整轮工具调用。
    """
    try:
        ok, out, _ = _adb([*_pre(args), "shell", _FOCUS_GREP], 25)
    except Exception:      # noqa: BLE001
        return ""
    if not ok:
        return ""
    return _parse_focus(out)


def _window_layers(args: dict, limit: int = 8) -> list:
    """当前在渲染的窗口 / 图层里带包名的那几个，形如 包名/Activity。

    为什么需要这条：uiautomator 只 dump**当前 Activity 的 View 树**。桌面上
    的导航卡片如果是 MapView / SurfaceView 自绘的，控件树里连节点都没有，
    模型就会断言「卡片不存在」，转头去查 launcher 进程。图层清单能证明
    「这块东西确实在渲染」，而且滤完只有几行 —— 比截图便宜三个数量级。

    只取带 `包名/Activity` 的行：其余是 Magnification / Leaf 之类的系统合成
    层，对判断业务界面没有意义（实测 101 行里只有 4~5 行有用）。
    """
    try:
        ok, out, _ = _adb([*_pre(args), "shell",
                           "dumpsys SurfaceFlinger --list"], 25)
    except Exception:      # noqa: BLE001
        return []
    if not ok:
        return []
    names = []
    for line in (out or "").splitlines():
        m = re.search(r"(?:u0 )?([A-Za-z][\w.]*)/([\w.$]+)", line)
        if not m:
            continue
        one = "%s/%s" % (m.group(1), m.group(2))
        if one not in names:
            names.append(one)
    return names[:limit]


#: `dumpsys activity top` 里每个 Activity 段的头：`ACTIVITY com.x/.Y 1a2b3c pid=1234`
_VH_ACT_RE = re.compile(r"^\s*ACTIVITY\s+(\S+)\s+\S*\s*pid=(\d+)")
#: View Hierarchy 的节点行：`<缩进><类名>{<hash> <flags> <相对父的 bounds> [#id 名]}`
#: 第一行（DecorView@1a2b3c[MainActivity]）没有花括号，只有 `类名@hash[tag]`。
_VH_LINE_RE = re.compile(r"^(\s+)([A-Za-z_$][\w.$]*)(.*)$")
_VH_BOUNDS_IN_RE = re.compile(r"(-?\d+),(-?\d+)-(-?\d+),(-?\d+)")
_VH_ID_RE = re.compile(r"\b([\w.]+):id/([\w.]+)")


def _view_hierarchy(args: dict, focus: str = "", limit: int = 40) -> list:
    """从 `dumpsys activity top` 的 View Hierarchy 段取控件，**含屏外那些**。

    为什么需要这条路：`uiautomator dump` 的树是 accessibility 按「可见区」
    裁过的 —— 节点跟可见区求交为空就整枝不进树，于是「肉眼看得见、tap 也
    点得中」的控件在 ui 表里**根本不存在**。实测 Android 9 车机
    `com.server.btui/.HfpMainActivity` 拨号盘：根节点只有 `0,0-1280,559`，
    屏幕 1280x720，底下整行 `* 0 #` 全被裁掉，模型只能退回截图目测。

    dumpsys 打的是 app 进程里真实的 View 树，没有这层裁切。代价：
    只有类名 / 资源 id / bounds，**没有 text / content-desc**（那是
    accessibility 才有的东西），所以它只能补坐标，补不了显示值。

    bounds 是**相对父容器**的，必须按缩进维护祖先栈累加，不能当绝对坐标用：
    实测 key_0 = `140,288-268,372`，父链累加后才是 (354,585)-(482,669)。
    """
    try:
        ok, out, _ = _adb([*_pre(args), "shell", "dumpsys activity top"], 60)
    except Exception:      # noqa: BLE001
        return []
    if not ok:
        return []
    lines = str(out or "").splitlines()
    # 先划出每个 Activity 段，取「跟前台对得上」的那一段；对不上就取第一个
    # 带 View Hierarchy 的段 —— 车机上 dumpsys 会把整个任务栈都打出来，
    # 后面那些是已经 stop 的页面，坐标毫无意义。
    heads = [i for i, s in enumerate(lines) if s.lstrip().startswith("ACTIVITY ")]
    segs = [(i, heads[k + 1] if k + 1 < len(heads) else len(lines))
            for k, i in enumerate(heads)]
    chosen = None
    pkg, _, act = (focus or "").strip().partition("/")
    act_tail = act.lstrip(".") if act else ""
    for s, e in segs:
        m = _VH_ACT_RE.match(lines[s])
        if not m or not any("View Hierarchy:" in x for x in lines[s:e]):
            continue
        name = m.group(1)
        if act_tail and (name == (pkg + act if act.startswith(".") else act)
                         or name.endswith("." + act_tail)):
            chosen = (s, e)
            break
        if chosen is None:
            chosen = (s, e)
    if not chosen:
        return []
    s, e = chosen
    start = next((i for i in range(s, e) if "View Hierarchy:" in lines[i]), -1)
    if start < 0:
        return []
    base = len(lines[start]) - len(lines[start].lstrip())
    stack = []          # [(缩进, 该容器的绝对左上 x, y)]
    nodes, seen = [], set()
    for line in lines[start + 1:e]:
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        # 回到 View Hierarchy 的缩进 = 这段 View 树打完了（后面是 Looper 等）
        if indent <= base:
            break
        m = _VH_LINE_RE.match(line)
        if not m:
            continue
        cls, rest = m.group(2), m.group(3)
        # 非节点行（`Looper (main, tid 2) {…}` 之类）不认；`DecorView@1a[Tag]`
        # 没有点号，靠后面的 `@` 认出来。
        if "." not in cls and not rest.startswith("@"):
            continue
        # 同级/回溯：缩进不再深于栈顶，就把它弹出
        while stack and stack[-1][0] >= indent:
            stack.pop()
        px, py = (stack[-1][1], stack[-1][2]) if stack else (0, 0)
        bm = _VH_BOUNDS_IN_RE.search(rest)
        if not bm:
            # 没有 bounds 的节点（DecorView 那种）只当容器，偏移照传下去
            stack.append((indent, px, py))
            continue
        l, t, r, b = (int(x) for x in bm.groups())
        al, at, ar, ab = px + l, py + t, px + r, py + b
        stack.append((indent, al, at))
        # 0,0-0,0 是「没布局 / 不可见」，收进来只会引发乱点
        if r <= l or b <= t:
            continue
        idm = _VH_ID_RE.search(rest)
        if not idm or idm.group(1).startswith("android") or len(nodes) >= limit:
            continue
        rid = "%s:id/%s" % (idm.group(1), idm.group(2))
        if rid in seen:
            continue
        seen.add(rid)
        nodes.append({"label": idm.group(2), "text": "", "desc": "", "id": rid,
                      "class": cls, "clickable": False, "scrollable": False,
                      "bounds": [al, at, ar, ab],
                      "center": [(al + ar) // 2, (at + ab) // 2],
                      "size": [ar - al, ab - at], "from_vh": True})
    nodes.sort(key=lambda n: (n["bounds"][1] // 24, n["bounds"][0]))
    return nodes


def _vh_supplement(args: dict, known, focus: str = "", xml: str = ""):
    """把 View Hierarchy 里 uiautomator 缺的控件补上，返回 (新节点, 一句说明)。"""
    have = {n["id"].split("/")[-1] for n in known if n["id"]}
    # 「它已经知道的东西」按 uiautomator 原文里**有有效 bounds** 的 id 全集算
    # （keep_all=True 才能带出纯容器）。两个坑都要避：
    #  · 只拿 keep_all=False 那份表去比 → 漏掉纯容器，View Hierarchy 把十几个
    #    容器当「新控件」补回来，表更吵，真控件被挤到 limit 之外；
    #  · 直接正则扫 `resource-id=` → 把 bounds 已经被裁成 `[0,0][0,0]` 的节点
    #    也当成「已有」，于是真正该补的 key_0 一个都不补（实测就是补了 3 个
    #    无关容器、屏幕下方那行还是缺）。
    have = {n["id"].split("/")[-1] for n in _parse_ui_xml(xml, keep_all=True)
            if n["id"]} or have
    got = _view_hierarchy(args, focus)
    add = [n for n in got if n["id"].split("/")[-1] not in have]
    if not add:
        return [], ("`dumpsys activity top` 的 View Hierarchy 里也没补到新控件 —— "
                    "那块东西要么真没画，要么没写 id；只剩 screen_shot + image 这条路。")
    return add, ("已用 `dumpsys activity top` 的 View Hierarchy **补齐 %d 个**"
                 "被 uiautomator 裁掉的控件（表里标 [VH补]，坐标是绝对坐标，"
                 "直接 tap）。这条路只有类名 / id / 坐标，**没有 text**，"
                 "读显示值仍要 ui 一次。" % len(add))


#: 控件表的字符预算（只约束正文，不含表头那几行）。
#:
#: 为什么要单独设：回灌上限是 `agent_llm.DEFAULT_TOOL_RESULT_LIMIT = 12000`
#: （agent_llm.py:2399，TOOL_RESULT_LIMITS 里没有 adb），超了会**按换行裁断**
#: （agent_llm.py:2434-2437）。一行控件约 70~130 字符，100 行就在 7000~13000
#: 之间飘 —— 一旦撞上 12000 被裁，裁掉的恰好是表尾那句「还有 N 个没列」，
#: 模型于是把「表里没有」读成「界面上没有」，这正是要防的误判。
#: 所以宁可在插件层先停手，保证「还剩多少」永远留在可见区。
UI_TEXT_BUDGET = 11000


def _render_nodes(nodes, limit, want_all):
    """控件表的正文行。

    抽出来是因为**两个分支都要列**：命中时列命中项，零命中时列全量。
    以前只有命中分支在拼格式，另一处只能写一句话 —— 于是"零命中 = 空"
    这个错觉就从文案一路传到了模型脑子里。格式只留这一份，别处不再复制。

    实际列几行由**两个上限**共同决定：`limit`（模型自己要的条数）和
    `UI_TEXT_BUDGET`（防被回灌层裁断）。谁先到就按谁停，并说清是哪个停的。
    """
    lines = []
    used = 0
    shown = 0
    noted = False       # 已经给过「无文本」的全称解释了吗（见下面的标注分支）
    for i, n in enumerate(nodes[:limit], 1):
        has_txt = bool(n["text"] or n["desc"])
        if n.get("from_vh"):
            # 从 dumpsys 的 View Hierarchy 补来的：它天生没有 text，也不能从
            # clickable/scrollable 判断（dumpsys 那行没有这两个属性），
            # 不能再套下面的「无文本 / 不可点」标注 —— 那会让模型以为
            # 这些是自绘噪声，转头回去截图目测。
            tag = "  [VH补：uiautomator 判为屏外，坐标可直接点]"
        else:
            tag = "  [可滑动]" if n["scrollable"] else ""
            if not (n["clickable"] or n["scrollable"]):
                # 有 text 却不能点 —— 这是**显示值**（输入框里的号码、当前频率、
                # 开关状态）。它存在的意义就是被读，不是被点：验收输入/状态时
                # 「再 ui 一次」就能读到结果，完全不必截图。旧文案写的是
                # 「不可点，可能要点它的父控件」，把这行唯一的可读证据说成了
                # "点歪了"，模型于是根本不拿它验收，转而截图 —— 这是拨号那几轮
                # 反复截图的最初原因。
                tag += ("  [显示值]" if has_txt
                        else ("  [容器]" if want_all else "  （不可点）"))
            # text/desc 全空：纯图标按钮，或 app 用 onDraw 自绘、dump 里确实没有字。
            # 不标注的话模型会以为「再 dump 一次也许就有内容」，于是原地重试、
            # 再去截图复核 —— 实测就是这么掉进截图循环的。
            # 但**空 text 不等于 dump 不到**：控件在树里就一定带着 text 属性，框里
            # 没内容时它才是空串（拨号框 `hfp_dial_num` 空时读成 ""，输完 10000
            # 再读就是 10000）。判断"读不读得到"看它有没有出现在表里，不看这次
            # 的值空不空 —— 别据此断言自绘。
            # 只第一次给全称，其余给短标记：一句话省不下这张表，但也不能每行都
            # 塞 20 个字把 UI_TEXT_BUDGET 吃光（Android 15 媒体界面 30 个可点控件里
            # 有 13 个是这种）。
            if not has_txt:
                tag += ("  （无文本：自绘或纯图标，内容 dump 不到，坐标照样可信）"
                        if not noted else "  （无文本）")
                noted = True
        one = ("[%2d] %s  center=(%d,%d)  区域=%dx%d%s%s%s" % (
            i, n["label"][:40], n["center"][0], n["center"][1],
            n["size"][0], n["size"][1],
            ("  id=" + n["id"]) if n["id"] else "",
            ("  " + n["class"].split(".")[-1]) if want_all and n["class"] else "",
            tag))
        if shown and used + len(one) > UI_TEXT_BUDGET:
            break
        lines.append(one)
        used += len(one) + 1
        shown += 1
    if len(nodes) > shown:
        # 两种停法必须分开说：limit 停是「你自己只要这么多」，还能靠调大解决；
        # 预算停是「再列下去会被裁断」，调大 limit 反而更糟 —— 得改用 filter 或滑屏分页。
        why = ("已到单次输出预算，再列会被截断" if shown < limit
               else "到 limit 了")
        lines.append("……还有 %d 个没列（%s）。"
                     "用 filter 收窄，或滑一屏再看" % (len(nodes) - shown, why))
    return lines


def do_ui(args: dict, ctx: dict) -> dict:
    """当前界面的可点控件表（带中心坐标），用来精确点击。"""
    remote = "/sdcard/window_dump.xml"
    # 首选常驻 dump 服务：accessibility 只连一次，之后每次 10~14ms。
    # `uiautomator dump` 每条命令都要冷启 app_process + 重连 accessibility，
    # 实测 879ms～2930ms，而这点时间几乎全花在启动上（真取树只要几十毫秒）。
    #
    # 它回不来（没 jar / 起不来 / 半路断了）才走原来那条，而且**必须先拆掉
    # 常驻连接**：两者都连 UiAutomation，它不退出的话回落那条会崩在
    # "UiAutomationService ... already registered"，报错还完全看不出原因。
    err = ""
    xml, focus, why = _ui_xml(args)
    dump_txt = ""
    if xml is None:
        _ui_drop(args)
        # 一次 adb 拿齐三样：dump 的输出 / 控件树 XML / 前台窗口。
        # 改前这里是 **3 次往返**（dump 2338ms + cat 53ms + dumpsys|grep 130ms
        # ≈ 2.5s），合并后只多付 shell 内部那 180ms，两次 adb 启动开销全免。
        # 大头动不了：`uiautomator dump` 内部等 idle 是固定的 2.3s，实测
        # `/dev/tty` 2326ms、`--compressed` 2313ms、连续两次 2361/2844ms，
        # 参数级没有可调的 —— 所以只能省往返，不能指望它变快。
        #
        # dump 的 stdout+stderr 故意留着（不丢 >/dev/null）：失败时那句话就是
        # 唯一的线索（"could not get idle state" 之类），丢掉只能报「失败」不给原因。
        # 也不用 `uiautomator dump /dev/tty`：一样慢，而 Android 9 车机不一定
        # 吐得出来 —— 落文件 + cat 是唯一稳的。
        ok, out, err = _adb(
            [*_pre(args), "shell",
             _UI_DUMP_CMD % (remote, remote, _FOCUS_GREP)], 90)
        raw = str(out or "")
        dump_txt, _, rest = raw.partition("__DUMP_END__")
        xml, _, focus_txt = rest.partition("__XML_END__")
        focus = _parse_focus(focus_txt)
    if "<hierarchy" not in xml:
        layers = _window_layers(args)
        # 走了回落就把「常驻那条为什么没用上」也说出来：不说的话，看到的是
        # 回落自己的失败原因，会去查界面 / 权限，而真凶可能在常驻服务那边。
        tip = ("（常驻 dump 服务没用上：%s，下面是回落结果）\n" % why) if why else ""
        if "dumped to" in dump_txt.lower():
            # dump 自己说成功了，那就是文件读不回来（权限 / 路径不对 / 被清了）
            head = (tip + "dump 说成功了（%s），但读回来不是控件树。\n"
                    "换个路子：screen_shot + image 看画面。"
                    % dump_txt.strip()[:200])
        else:
            dump_msg = (dump_txt or err or "").strip()
            if "more than one" in dump_msg.lower():
                # 两台上线时 adb 不替我们挑设备，报错文案却长得像「界面在动」——
                # 照着那句去等界面只会白等一轮。单独说清楚。
                head = (tip + "uiautomator dump 失败：%s\n"
                        "原因是**接了不止一台设备**，adb 不肯替我们挑；"
                        "给 serial 再来一次（adb args=[\"devices\",\"-l\"] 看有哪几台）。\n"
                        % dump_msg[:300])
            else:
                head = (tip + "uiautomator dump 失败：%s\n"
                        "最常见的原因是界面一直在动（动画 / 视频 / 地图转场），"
                        "uiautomator 等不到 idle；或者这界面是自绘的。\n"
                        % dump_msg[:300])
        return {"ok": False, "summary": "取不到控件树",
                "content": (head
                            + ("正在渲染的窗口：\n"
                               + "\n".join("  " + s for s in layers) + "\n"
                               if layers else "")
                            + "下一步：等界面停下来再 ui 一次；还不行用 all=1 看全部节点；"
                              "最后才 screen_shot + image 看画面。"),
                "data": {"layers": layers}}
    want_all = str(args.get("all") or "").strip().lower() in ("1", "true", "yes", "all")
    nodes = _parse_ui_xml(xml, keep_all=want_all)
    dev = _ui_size(args)
    # 控件树覆盖范围体检（判据见 _ui_cover 的注释）：dump 只吐当前窗口的
    # View 树，窗口没铺满屏时，被裁掉那部分的控件**在 XML 里根本不存在**。
    cover = _ui_cover(xml, dev)
    deep = str(args.get("deep") or "").strip().lower() in ("1", "true", "yes")
    vh_note = ""
    # 既然已经判定「这张表缺了一块」，就在这里当场补回来：dumpsys 的
    # View Hierarchy 是 app 进程里的真实 View 树，没有 accessibility 那层
    # 可见区裁切。让模型拿着半张表自己去换算坐标 / 去截图，正是这条报警
    # 想掐掉的退化路径。deep=1 则无条件补（表看着铺满了也可能少东西）。
    if cover or deep:
        vh_nodes, vh_note = _vh_supplement(args, nodes, focus, xml)
        if vh_nodes:
            nodes = nodes + vh_nodes
            nodes.sort(key=lambda n: (n["bounds"][1] // 24, n["bounds"][0]))
    raw_total = len(nodes)
    # 过滤前的全量单独留一份：零命中分支要把它整个列出来，
    # 只报 raw_total 这个数字的话模型看不到"控件树其实是好的"。
    raw_nodes = nodes
    kw = str(args.get("filter") or "").strip().lower()
    if kw:
        nodes = [n for n in nodes
                 if kw in n["label"].lower() or kw in n["id"].lower()
                 or kw in n["class"].lower()]
    # 默认 100（all=1 时 120）：原来的 40 太小，列表页截尾截的是**屏幕下方**
    # （_parse_ui_xml 按 (y//24, x) 视觉顺序排），底部控件常年看不见，
    # 模型只好退化成 uiautomator dump + 自己算坐标。
    # 上限仍留 120：它只是兜底，真正的闸门是 _render_nodes 的 UI_TEXT_BUDGET。
    try:
        limit = int(args.get("limit") or (120 if want_all else 100))
    except (TypeError, ValueError):
        limit = 120 if want_all else 100
    limit = max(1, min(limit, 120))
    total = len(nodes)
    # 自绘文本 / 纯图标：这类节点 text 和 desc 都为空（app 用 onDraw 画的字，
    # 或者干脆只有 id 没写 desc），label 只能落到 id 尾段。它们的**坐标照样
    # 可信** —— ui 答不了的只是「它显示的内容对不对」。所以只在真出现时提
    # 一句，且必须说清「别为了找坐标去截图」，否则这句提示反而会把模型推回
    # 截图那条路（Android 15 媒体界面 30 个可点控件里有 13 个是这种）。
    # 注意统计对象用 `nodes or raw_nodes`：过滤零命中时 `nodes` 是空的，
    # 但表里列的是**全量那份**（raw_nodes），只按 nodes 数会得出「0 个」
    # 这种跟正文自相矛盾的结论。
    no_txt = sum(1 for n in (nodes or raw_nodes) if not (n["text"] or n["desc"]))
    extra = ([cover] if cover else [])
    if vh_note:
        extra.append(vh_note)
    if no_txt:
        extra.append("其中 %d 个节点 text/desc 都空（纯图标按钮，或 app 用 onDraw "
                     "自绘的文字，表里标了「无文本」）：它们的**坐标照样可信**，"
                     "该点就点，不要为了「再 dump 一次看看有没有文字」原地重查。"
                     "截图只用来答**这张表答不了**的问题（图标是哪个、自绘图文、"
                     "颜色/花屏、动画中间态），想看就截、截几张取决于要看几帧。"
                     "**输入框、当前值、开关状态这类有 text 的显示值不在上面的"
                     "统计里** —— 它们标 [显示值]，再 ui 一次就能读到。"
                     % no_txt)
    # focus 已经在上面那条合并命令里取到了（省掉一次 dumpsys 往返）：
    # 原来这里是一次独立的 `dumpsys window | grep`，约 130ms。
    kind = "节点" if want_all else "可点控件"
    if kw:
        # 先报全量、再报命中。顺序是有意的：模型看到的第一句必须是
        # 「界面有 24 个控件」，后面才轮到「过滤命中 0 个」—— 反过来先写
        # 「可点控件 0 个」的话，读的人第一反应是控件树坏了 / 工具坏了，
        # 而实际上树是完整的，只是没匹配上（目标在屏外、或被剪成了容器）。
        head = ("当前界面%s %d 个（过滤「%s」命中 %d 个）%s%s"
                % (kind, raw_total, kw, total,
                   ("，前台 %s" % focus) if focus else "",
                   ("，屏幕 %s" % dev) if dev else ""))
    else:
        head = ("当前界面%s %d 个%s%s"
                % (kind, total,
                   ("，前台 %s" % focus) if focus else "",
                   ("，屏幕 %s" % dev) if dev else ""))
    if not total:
        if raw_total:
            # 零命中是**有效的查询结果**，不是工具故障。
            # ok=False 会一路走下去变成 failures[key]+=1（agent_llm:3556-3559），
            # 同参数累计到 MAX_SAME_FAILURE=2 就被 _blocked_result 拦死 ——
            # 于是「滑一屏再用同一个 filter」这种最正常的重试，第三次根本执行不了。
            # 自绘的卡片 / 地图 / 图片在控件树里可能只是一块没有文字的空白区域，
            # 按 label/id 永远匹配不到，那也不该算失败。
            lines = [head] + extra + [
                     "**控件树是好的**（上面那句里的全量就是证据），只是没有节点"
                     "匹配「%s」。这不等于「它不在界面上」，常见三种原因：" % kw,
                     "  ① 目标还没滚进可见区 —— 先滑一下再看："
                     "adb args=[\"shell\",\"input\",\"swipe\",…]（下面「可滑动区域」给了起止点）",
                     "  ② 被剪成了纯容器 / 自绘区域 —— 加 all=1 再列一次"
                     "（含容器和 SurfaceView，上面这个数是 %d）" % raw_total,
                     "  ③ 在别的界面或弹窗后面 —— 看上面「前台」，点掉弹窗再来",
                     "",
                     "下面是**当前界面的全部 %d 个%s**（没过滤的那份，"
                     "可以直接照着点）：" % (raw_total, kind)]
            lines.extend(_render_nodes(raw_nodes, limit, want_all))
            lines.append("点第 N 个：device action=tap x=<center.x> y=<center.y>"
                         "，或 device action=tap text=<那一行开头的名字>")
            return {"ok": True,
                    "summary": "过滤「%s」没命中（界面共 %d 个%s）"
                               % (kw, raw_total, kind),
                    "content": "\n".join(lines)[:MAX_TEXT],
                    "data": {"total": 0, "raw_total": raw_total,
                             "device": dev, "nodes": raw_nodes[:limit]}}
        layers = _window_layers(args)
        # ok=True：与上面 :2376 那条原则同一条 —— 这是**有效的查询结果**，
        # 不是工具故障。ok=False 会变成 failures[key]+=1，同参数累计到
        # MAX_SAME_FAILURE=2 就被 _blocked_result 拦死；而自绘界面（车机上遍地都是）
        # 本来就是 0 个可点控件，连查两次就再也调不动，只剩截图一条路。
        # summary 仍说「没有可点控件」—— 结论要明确，只是不再算失败。
        return {"ok": True, "summary": "没有可点控件",
                "content": ("%s\n%s这个界面没有暴露可点控件"
                            "（多半是自绘界面 / 动画进行中 / 全屏渲染）。\n"
                            % (head, "".join(x + "\n" for x in extra)))
                           + ("正在渲染的窗口：\n"
                              + "\n".join("  " + s for s in layers) + "\n"
                              if layers else "")
                           + "下一步：device action=ui all=true 看全部节点"
                             "（含容器和 SurfaceView）；它也是空的，"
                             "才用 screen_shot + image 看画面。",
                "data": {"total": 0, "layers": layers}}
    # 自绘界面上「控件 1 个」读起来像白调了一次，但那个往往就是整块自绘区域，
    # 坐标照样可信。这句紧跟 head —— 模型最先读到的位置，别压在 extra
    # （no_txt / 覆盖体检）和节点表后面，否则等于没写。
    lines = [head] + ([
        "这不是白调了一次：自绘界面常见「整块区域就一个节点」，"
        "上面给的 center 就是它能点的位置 —— 坐标照样可信、该点就点；"
        "这张表答不了的只是「它显示什么」。"] if total <= 2 else []) + extra
    lines.extend(_render_nodes(nodes, limit, want_all))
    # 这里**不提** `shell command="input tap"`：那条路每条都重连一次 adb、
    # 比 tap 的 scrcpy control socket 慢约 900 倍，而且它就在 shell 旁路
    # 守卫的拦截名单里（见本文件工具描述「手工劣化版」那段）。
    # 写在表尾等于把模型往慢路径上推 —— 上一版真出过这个副作用。
    lines.append("点第 N 个：device action=tap x=<center.x> y=<center.y>"
                 "（坐标直接用上面的 center，别从截图上目测）；"
                 "不想抄坐标就 device action=tap text=<那一行开头的名字>"
                 "（工具自己 dump 一次取中心点）")
    # 对话框会把底下那个界面整个挡在 dump 外面：这时候"控件只有三四个"
    # 不代表桌面/列表是空的，而是被盖住了（实测把 CarPlay 配对弹窗当成
    # "桌面没有 navi 卡片"，转头去查 launcher 进程）。
    looks_dialog = any(("button" in n["id"]) or ("Dialog" in n["class"])
                       for n in nodes)
    if looks_dialog and total <= 8:
        lines.append("注意：这像是**一个对话框**（有 button1/button2 这类系统按钮），"
                     "它底下的界面现在 dump 不出来 —— 先把它点掉，再 ui 看真正的内容。")
    # 界面上有可滚动的容器就说清楚：目标找不到时先滑，别急着断言"没有这个控件"。
    # 排序必须按**面积**倒序，不能取 nodes 里的第一个：dump 出来的节点顺序是遍历顺序，
    # 下拉框常常排在真正的列表前面（实测 V61 / PCTS Verifier 界面：先出现的是
    # huinfo_spinner 1026x155，能滚的 list 1058x1541 排在后面）。按第一个报"最外层"，
    # 模型照着给的坐标去滑就滑在下拉框上，反而把界面弄乱 —— 这正是要防的误判。
    scrollers = sorted((n for n in nodes if n["scrollable"]),
                       key=lambda n: n["size"][0] * n["size"][1], reverse=True)
    if scrollers:
        s = scrollers[0]
        s_name = s["label"][:24] or s["class"].split(".")[-1]
        # do_swipe 的位移按**整屏**算（up/down 位移 = screen_h * span），只给
        # from_x/from_y 而不改 span，位移仍是整屏 60%（1080x2400 上是 1440px）：
        # 实测 from_y=1555（list/1541 高）滑出来是 `input swipe 540 2275 540 835`。
        # 所以「只滑这一块」靠的是 span，不是 from，这里按容器尺寸回算一个 span
        # 并直接给成可复制的命令。
        # scr_w / scr_h 必须在分支外先初始化：下面「其余可滑区域」也要用 scr_h，
        # 只写在 `if m:` 里的话，wm size 读不到就会 NameError。
        span = 0.0
        scr_w = scr_h = 0
        m = re.match(r"(\d+)x(\d+)", dev or "")
        if m:
            scr_w, scr_h = int(m.group(1)), int(m.group(2))
            if scr_w and scr_h:
                span = 0.8 * min(s["size"][0] / float(scr_w),
                                 s["size"][1] / float(scr_h))
        if not (scr_w and scr_h):
            # 拿不到分辨率 ≠ 区域小：这只是 wm size 读不到，span 算不出来而已。
            # 以前这里和下面的 else 共用文案，会把 1541px 高的 list 说成
            # "相对屏幕太小，滑它大概率滑出边界" —— 判断依据是错的。
            lines.append("这个界面有 %d 处可滑动区域，最大的是 %s center=(%d,%d) 区域=%dx%d。"
                         "读不到屏幕分辨率，给不了可靠的 span —— 要么手写坐标 "
                         "x1 y1 x2 y2，要么先跑 adb args=[\"shell\",\"wm\",\"size\"] 确认分辨率。"
                         % (len(scrollers), s_name, s["center"][0],
                            s["center"][1], s["size"][0], s["size"][1]))
        elif span >= 0.25:
            span = max(0.2, min(0.9, span))
            lines.append("这个界面有 %d 处可滑动区域，最大的是 %s center=(%d,%d) 区域=%dx%d。"
                         "滚它用：adb args=[\"shell\",\"input\",\"swipe\",…]（起点 x=%d y=%d，跨度 span=%.2f，方向 up）"
                         "（左右翻页就把起止点改成横向）。"
                         "span 已按这个区域的尺寸算过，位移不会滑出它 —— 漏了 span 就是整屏"
                         "60%%，会把旁边的东西一起拖。"
                         "**列出的控件里没有目标时先滑一下再看**，别直接说「界面上没有」。"
                         % (len(scrollers), s_name,
                            s["center"][0], s["center"][1],
                            s["size"][0], s["size"][1],
                            s["center"][0], s["center"][1], span))
        else:
            lines.append("这个界面有 %d 处可滑动区域，最大的是 %s center=(%d,%d) 区域=%dx%d，"
                         "但它相对屏幕太小，滑它大概率滑出边界 —— 先用 filter 收窄找目标，"
                         "别整屏乱滑。"
                         % (len(scrollers), s_name, s["center"][0],
                            s["center"][1], s["size"][0], s["size"][1]))
        if len(scrollers) > 1:
            # 小容器（下拉框 / 单行 spinner）不要拿去翻页：do_swipe 的 span 有 0.2
            # 下限，实测 155px 高的下拉框算出来位移仍有 480px = 自身高度 3.1 倍，
            # 手指必然落到旁边的控件上。这类只需要"知道它是什么"，不需要滑。
            # 门槛取屏幕高的 6%：2400 屏上是 144px，正好把下拉框（155/126）和
            # 真列表（1541）分开；判定只用高度，不看宽度 —— 下拉框宽度是满屏的。
            tiny_h = (scr_h * 0.06) if scr_h else 144
            big_rest = [n for n in scrollers[1:] if n["size"][1] >= tiny_h]
            tiny = [n for n in scrollers[1:] if n["size"][1] < tiny_h]
            if big_rest:
                lines.append("其余可滑区域（要滑先按同样方式算 span）："
                             + "；".join(
                                 "%s center=(%d,%d) 区域=%dx%d"
                                 % (n["label"][:16] or n["class"].split(".")[-1],
                                    n["center"][0], n["center"][1],
                                    n["size"][0], n["size"][1])
                                 for n in big_rest[:2]))
            if tiny:
                # 这里没有 % 运算，百分号必须写成单个 —— 写成 %% 会原样输出 "6%%"
                lines.append("下面这些**别拿去翻页**（高度小于屏幕 6%，"
                             "滑一下位移就超出它、手指落到隔壁控件上）："
                             + "；".join("%s 区域=%dx%d"
                                        % (n["label"][:16] or n["class"].split(".")[-1],
                                           n["size"][0], n["size"][1])
                                        for n in tiny[:3]))
    # summary 只上卡片（`30-chat.js:1031` → `.tool-row` 单行省略号），模型读的是
    # content（`agent_llm.py:2968-2972` 优先取 content）。所以这里只说数量，
    # 「1 个也照样可点」那句放 content 里，别塞 summary 被截掉。
    return {"ok": True, "summary": "控件 %d 个" % total,
            "content": "\n".join(lines)[:MAX_TEXT],
            "data": {"total": total, "device": dev, "nodes": nodes[:limit]}}


def _num(raw, default=0):
    """宽松取数：模型偶尔把坐标写成 "796" / 796.0 / "796px"。"""
    m = re.search(r"-?\d+(?:\.\d+)?", str(raw))
    if not m:
        return default
    try:
        return int(round(float(m.group(0))))
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# 点击注入方式：sendevent 快路径
# ---------------------------------------------------------------------------
# 实测同一台机器：`adb shell echo` 48ms，`adb shell input tap` 931ms。
# 差的 880ms 不是 adb 往返，而是 `input` 每次 exec app_process 冷启动一个 JVM
# （详见 _inject.py 开头）。所以换传输层没用，只有换注入手段。
# sendevent 是原生小程序，直接写 /dev/input/eventN，整条点击合成一条
# shell 命令发过去 —— 但要能写设备节点。探不过就**永久回落** input。
#: 每台设备只探一次：{key: {"node": 节点或 None, "why": 为什么不能用}}
_INJECT = {}


def _inject_key(args: dict) -> str:
    return str(args.get("serial") or "").strip() or "_default"


def _probe_dev(args: dict) -> dict:
    """真正跑一趟探测（两次 adb 往返），**不**读缓存、也不动 adb root。

    三件事怎么问清：
      · 哪个节点是触摸屏 —— `getevent -pl`，顺手用 echo 把 abi 一起打出来
        （一次往返拿两样，省掉单独一条 getprop）
      · input_event 多宽 —— `getprop ro.product.cpu.abilist`
      · 能不能零 fork 写节点 —— **写 0 字节试权限**（`print -n '' >> 节点`）。
        空串不产生任何事件，所以判失败时也不会在屏幕上"点出一个空点"；
        旧实现拿一次真实点击当探针，Enforcing 的机器上那一下就白点了。
        同一条命令里顺手确认 `print` 是 shell 内建 —— 外部的 print 每次
        都要 fork，零 fork 就无从谈起。
    """
    # 输出在**设备侧**先按解析器真正会读的四种行过滤：`add device` /
    # `name:` / `ABS_MT_*` / 含 BTN_TOUCH 的 KEY 行。其余设备的事件码一律
    # 丢掉 —— 车机上 `getevent -pl` 动辄几 KB（主屏 + 副屏 + 一堆按键
    # 子设备），全拉回来只会让这条命令更接近输出上限，而解析器一个字节
    # 都用不上。过滤是无损的：`parse_getevent` 只认这四类行。
    ok, out, err = _adb(
        [*_pre(args), "shell",
         "getevent -pl 2>/dev/null"
         " | grep -E 'add device|name:|ABS_MT_|BTN_TOUCH'"
         "; echo __ABI__; getprop ro.product.cpu.abilist"], 25)
    if not ok:
        return {"node": None,
                "why": "getevent -pl 跑不通：%s"
                       % (((err or out or "").strip()[:120]) or "无输出")}
    body, _, abi_txt = str(out or "").partition("__ABI__")
    node, why = _inject.pick_touch_device(_inject.parse_getevent(body))
    abi = (abi_txt or "").strip().splitlines()
    abi = abi[0].strip() if abi else ""
    hit = {"node": node, "why": why, "abi": abi,
           "size": _inject.event_size(abi)}
    if node:
        # 判内建必须看 `type` 的输出：`command -v print` 对内建同样返回
        # "print" + rc=0（mksh 实测），拿它当判据会把每台 Android 都误判成
        # "外挂 print" 然后永久回落 input —— 白改。
        chk = ("if type print 2>/dev/null | grep -q builtin;"
               " then echo PRINT=builtin; else echo PRINT=ext; fi ; "
               "if print -n '' >> %s 2>/dev/null; then echo W=ok;"
               " else echo W=deny; fi" % node["dev"])
        _ok, out2, err2 = _adb([*_pre(args), "shell", chk], 15)
        txt = str(out2 or "")
        if "W=ok" not in txt:
            hit["node"] = None
            # denied=1 只是「**权限**不够」，不是「找不到触摸节点」也不是
            # 「print 不是内建」—— 只有这一种可能靠 `adb root` 救回来，
            # 所以后面只对 denied 才去试 / 去提示。
            hit["denied"] = True
            hit["why"] = ("设备节点 %s 不可写（%s），只能走 input"
                          % (node["dev"],
                             ((err2 or "").strip()[:80]
                              or "没有 root / SELinux 不放行")))
        elif "PRINT=ext" in txt:
            hit["node"] = None
            hit["why"] = ("这台设备的 sh 没有内建 print（写节点得 fork 外部"
                          "命令，省不掉时间），只能走 input")
    return hit


def _adb_try_root(args: dict) -> str:
    """替用户 `adb root` 一次，成功返回空串、失败返回原因。

    **默认不调**（只有 agent_config.json 里显式写了 `"adb_auto_root": true`
    才走到这里）：`adb root` 会重启 adbd、把 shell 从 u:r:shell:s0 换到
    u:r:su:s0 —— 改的是**设备状态**，不只是本工具的设置。用完之后要复原得
    自己 `adb unroot`，所以这不该由工具擅自决定。

    成功之后必须**等 adbd 回来**再返回：adbd 一重启，紧接着发的探测命令会
    撞上 "device offline"，探针就会误判成「节点还是写不了」。
    """
    ok, out, err = _adb([*_pre(args), "root"], 25)
    txt = ((out or "") + " " + (err or "")).strip()
    if not ok or "cannot run as root" in txt or "adbd cannot" in txt:
        return txt[:120] or "adb root 失败"
    deadline = time.time() + 8
    while time.time() < deadline:
        ok2, out2, _ = _adb([*_pre(args), "shell", "echo ok"], 5)
        if ok2 and "ok" in (out2 or ""):
            return ""
        time.sleep(0.4)
    return "adb root 之后设备一直没回来（adb devices 看看是不是 offline）"


def _debuggable_hint(args: dict, why: str) -> str:
    """节点写不了时，把「这台机器还有没有救」说清楚。

    为什么值得多一次 getprop：只回一句「只能走 input」的话，用户看到
    900ms 就以为是天花板 —— 而 Android 上这一条命令能把同一次点击降到
    50ms。不说清楚，等于把唯一的解法藏起来。

    只有 `ro.debuggable=1`（userdebug/eng）的 build 才允许 `adb root`，
    所以查不到 / 不是 1 就原样返回，不瞎给建议。
    """
    try:
        ok, out, _ = _adb([*_pre(args), "shell", "getprop ro.debuggable"], 15)
    except Exception:      # noqa: BLE001
        return why
    if ok and (out or "").strip() == "1":
        return (why + "；不过这台 ro.debuggable=1：`adb root` 之后同一次点击"
                "从约 930ms 降到约 50ms（会重启 adbd，点完可以 adb unroot 复原；"
                "嫌麻烦就把 agent_config.json 的 adb_auto_root 设成 true，"
                "本工具会自己来）")
    return why


def _inject_probe(args: dict) -> dict:
    """探一次「触摸节点 / ABI / 能不能零 fork 写节点」，按设备缓存。

    为什么必须缓存：探测是两次 adb 往返（约 230ms）。点按是热路径
    （一次操作连点十几下很常见），每下都探一次等于把省下的 800ms 还回去。

    `adb root` 只在**两种**情况下发生：配置里开了 adb_auto_root，或者用户
    自己已经 root 过（那探针本来就过了）。否则只把「有这条路」写进 why。
    """
    key = _inject_key(args)
    hit = _INJECT.get(key)
    if hit is not None:
        return hit
    hit = _probe_dev(args)
    if hit.get("denied"):
        note = ""
        if _cfg_flag("adb_auto_root"):
            bad = _adb_try_root(args)
            if not bad:
                again = _probe_dev(args)
                if again.get("node"):
                    again["why"] = ("已按 agent_config 的 adb_auto_root 替你"
                                    " adb root，快路径可用")
                    _INJECT[key] = again
                    return again
                note = "（已经 adb root，但节点仍然写不了）"
            else:
                note = ("（adb_auto_root 开着，但 adb root 没成功：%s）" % bad)
        hit["why"] = _debuggable_hint(args, hit.get("why") or "") + note
    _INJECT[key] = hit
    return hit


def _sendevent_taps(args: dict, points, hold: int):
    """走一次零 fork 注入，**一串坐标合成一条命令**。返回 (ok, out, err, cmd)。

    不该走这条路时返回 None。三种情况：没有唯一触摸节点 / 读不到分辨率 /
    节点写不了或 print 不是内建 —— 三种都在 `_inject_probe` 里就断定了
    （探针写 0 字节，不产生事件），这里不再拿真实点击试错。

    为什么批量走同一条命令：点与点之间必须留 ~60ms（实测不留会被吞键），
    而每点单独发一次 adb 就多付一次 48ms 往返 + 一次调度。11 个数字键
    合成一条，时间花在「点间等待」上而不是「往返」上。

    权限错的兜底保留：探针过得去、真写 payload 却仍报权限错的情况虽然罕见
    （SELinux 策略会按写入长度/次数放行），但一旦发生就是"点了没反应"，
    所以见到权限错照样记账永久回落，调用方紧接着用 input 重发这一次。
    """
    p = _inject_probe(args)
    node = p.get("node")
    if not node:
        return None
    m = re.match(r"(\d+)x(\d+)", _ui_size(args) or "")
    if not m:
        return None
    cmd = _inject.seq_tap_cmd(node, points, int(m.group(1)), int(m.group(2)),
                              hold_ms=hold, size=int(p.get("size") or 24))
    ok, out, err = _adb([*_pre(args), "shell", cmd], _timeout(args))
    if not ok and _inject.is_perm_error((out or "") + " " + (err or "")):
        _INJECT[_inject_key(args)] = {
            "node": None,
            "why": "设备节点 %s 不可写，没有 root，改用 input"
                   % node["dev"]}
        return None
    return ok, out, err, cmd


def _sendevent_tap(args: dict, x: int, y: int, hold: int):
    """单点版（老签名）—— 内部就是 `_sendevent_taps` 一个点。

    保留它是因为它是对外的一层约定：签名一变，所有调用处都得跟着动，
    而这里没有任何新东西可给单点加。
    """
    return _sendevent_taps(args, [(x, y)], hold)


def _sendevent_swipe(args: dict, x1: int, y1: int, x2: int, y2: int, dur: int):
    """滑动也走零 fork。返回 (ok, out, err, cmd)；不该走这条路时返回 None。

    为什么值得：`input swipe` 要付一次 JVM 冷启动（约 900ms）+ 滑块时长。
    这里按下 → 8 帧移动 → 抬起，只有 8 次 sleep 要 fork，实测整条
    740ms（input swipe 同一段 1330ms）。手感也更接近真手指：位置是有
    间隔地一点点挪过去，而不是"起点跳到终点"。
    """
    p = _inject_probe(args)
    node = p.get("node")
    if not node:
        return None
    m = re.match(r"(\d+)x(\d+)", _ui_size(args) or "")
    if not m:
        return None
    cmd = _inject.swipe_cmd(node, x1, y1, x2, y2,
                            int(m.group(1)), int(m.group(2)), dur,
                            size=int(p.get("size") or 24))
    ok, out, err = _adb([*_pre(args), "shell", cmd], _timeout(args))
    if not ok and _inject.is_perm_error((out or "") + " " + (err or "")):
        _INJECT[_inject_key(args)] = {
            "node": None,
            "why": "设备节点 %s 不可写，没有 root，改用 input" % node["dev"]}
        return None
    return ok, out, err, cmd


# ---------------------------------------------------------------------------
# 点击注入方式（第 1 层）：scrcpy-server 常驻 + control socket
# ---------------------------------------------------------------------------
# 三层顺序：control socket（约 1ms）→ print 零 fork（约 52ms，一次 adb 往返）
# → input（约 900ms，每次冷启动 JVM）。三层的成本与原理分别写在
# _scrserver.py / _inject.py 的文件头里。
#
# 这一层为什么要常驻：socket 本身几乎不要钱（写 64 字节 0.2ms），贵的是
# **建连一次**（推 jar + 起 app_process + 等服务端 accept，实测 2~3 秒）。
# 所以按设备缓存一条长连接，点按热路径上只剩一次 sendall。
#: 每台设备一条：{serial: {sock, proc, port, scid, jar, ver, log, t}}
_SCR = {}
#: 建不起来的原因 + 时间戳：{serial: (t, why)}。带 TTL 是为了「插上设备
#: 之前先点了一次」这种时序問題不至于把这台设备永久判死 —— 过一会儿再试。
_SCR_DEAD = {}
#: 最近一次连接中断的原因（只为把回落理由写在返回里，不进判定）
_SCR_LAST = {}
_SCR_LOCK = threading.Lock()
#: 建不起来之后多久再试一次（秒）
_SCR_RETRY = 300
#: 点与点之间的间隔。和 print 路同一个值：不留空会被吞键（实测）。
_SCR_GAP = 60
#: Windows 下别弹黑框（adb shell 会开一个控制台窗口）
_NO_WIN = _plat.no_window()


def _scr_key(args: dict) -> str:
    return str(args.get("serial") or "").strip() or "_default"


def _scr_dead(args: dict, why: str) -> None:
    """记下「这台设备这一层用不了」，并带上时间戳（过 _SCR_RETRY 秒再试）。"""
    _SCR_DEAD[_scr_key(args)] = (time.time(), str(why or "未知原因"))
    _SCR_LAST[_scr_key(args)] = str(why or "未知原因")


def _scr_why(args: dict) -> str:
    """这一层现在为什么没在用（给回落提示用，没原因就返回空串）。"""
    hit = _SCR_DEAD.get(_scr_key(args))
    if hit and time.time() - hit[0] < _SCR_RETRY:
        return hit[1]
    return _SCR_LAST.get(_scr_key(args)) or ""


def _scr_live(args: dict) -> bool:
    """这台设备的常驻连接还活着吗（纯内存判断，不碰 adb）。

    用来跳过 `_require_device`：那条 `adb devices` 要新起一个 adb.exe，
    实测 29ms —— 比一次 socket 注入本身（0.2ms）贵两个数量级。连接活着
    就说明设备在线、服务端在跑，没必要再问一遍。
    """
    st = _SCR.get(_scr_key(args))
    return bool(st) and st.get("sock") is not None \
        and st["proc"].poll() is None


def _scr_reap(args: dict, scid: int) -> None:
    """建连之前把「同一个 scid 的旧现场」清掉。

    为什么必须有这一步：本服务被强杀时（start.bat 重启、任务管理器结束），
    设备上的 server 进程和 `adb forward` 都不会自己消失。下次重建时
    - 旧 server 还占着 `scrcpy_<scid>` 这个 abstract socket，新 server
      bind 直接 EADDRINUSE 崩掉，而我们只会看到「连上了立刻 EOF」；
    - forward 条目越攒越多（实测两轮测试就留下两条），端口永远不回收。
    scid 是按设备唯一派生的，只清自己的，不会碰到用户手动开的投屏。
    """
    name = "localabstract:" + _scrserver.socket_name(scid)
    try:
        ok, out, _e = _adb(["forward", "--list"], 10)
    except Exception:          # noqa: BLE001
        ok, out = False, ""
    for line in str(out or "").splitlines():
        if name not in line:
            continue
        m = re.search(r"tcp:(\d+)", line)
        if not m:
            continue
        try:
            _adb([*_pre(args), "forward", "--remove", "tcp:%s" % m.group(1)], 10)
        except Exception:      # noqa: BLE001
            pass
    try:
        _adb([*_pre(args), "shell", _scrserver.kill_cmd(scid)], 10)
    except Exception:          # noqa: BLE001
        pass
    # 给 pkill 一点时间让 socket 真正释放：紧接着就起新 server 的话，
    # 偶尔还会撞上上一轮还没退干净的进程。
    time.sleep(0.25)


def _scr_jar(args: dict) -> str:
    """找 scrcpy-server 这个 jar：配置优先，其次 scrcpy 安装目录旁边。

    为什么允许配置：这个文件不叫 `scrcpy.exe`，很多人是从解压目录里单独
    拷出来用的，PATH 上根本不会有它；而 `scrcpy.exe` 在 PATH 上时，jar
    一定和它在同一个目录（发行包就是这么打的）—— 所以「按 scrcpy 的位置
    推一下」能覆盖绝大多数情况，剩下的用 `scrcpy_server` 兜。
    """
    p = str(_cfg_get("scrcpy_server", "") or "").strip()
    if p and os.path.isfile(p):
        return p
    binp = str(args.get("scrcpy_path") or _cfg_get("scrcpy_path", "") or "")
    base = os.path.dirname(_scrcpy.resolve_bin(
        binp, dir_hint=_cfg_get("scrcpy_dir", "")).get("bin") or "")
    if not base:
        return ""
    for name in ("scrcpy-server", "scrcpy-server.jar"):
        cand = os.path.join(base, name)
        if os.path.isfile(cand):
            return cand
    return ""


def _scr_teardown(args: dict, st: dict) -> None:
    """拆掉一条常驻连接：关 socket、杀进程、撤 forward。

    forward 必须撤：它是 adb server 的**全局**状态，留着不会自己消失，
    攒多了 `adb forward --list` 一屏都是死端口，而且下次同 scid 再建会
    报 "cannot rebind"。
    """
    sock = (st or {}).get("sock")
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass
    proc = (st or {}).get("proc")
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    port = (st or {}).get("port")
    if port:
        try:
            _adb([*_pre(args), "forward", "--remove", "tcp:%d" % port], 10)
        except Exception:      # noqa: BLE001
            pass
    scid = (st or {}).get("scid")
    if scid is not None:
        try:
            _adb([*_pre(args), "shell", _scrserver.kill_cmd(scid)], 10)
        except Exception:      # noqa: BLE001
            pass


def _scr_drop(args: dict, why: str = "") -> None:
    """丢掉这台设备的连接（下次调用会重建）。why 只用于回落提示。"""
    key = _scr_key(args)
    st = _SCR.pop(key, None)
    if st is not None:
        _scr_teardown(args, st)
    if why:
        _SCR_LAST[key] = why


def _scr_build(args: dict):
    """真正建一条常驻连接。成功返回状态字典，失败返回 None（已记原因）。

    步骤里每一步失败的后果都不一样，所以错误信息必须带上是哪一步 ——
    实测踩过的坑：版本号填错时 `adb forward` **照样成功**，客户端只是
    拿到一个立刻 EOF 的空连接，不把 server 自己的日志接出来根本不知道
    是版本对不上（见 _scrserver.py 文件头第 1 条）。
    """
    jar = _scr_jar(args)
    if not jar:
        _scr_dead(args, "本机没找到 scrcpy-server（它应该和 scrcpy.exe 一起放在"
                        "项目根的 scrcpy/ 目录；放别处就在 agent_config.json 里"
                        "把 scrcpy_server 配成完整路径）")
        return None
    ver = _scrserver.jar_version(jar)
    if not ver:
        _scr_dead(args, "读不出 %s 里的服务端版本号，起不了 server"
                        "（换成官方发行包里那份 scrcpy-server 再试）"
                  % os.path.basename(jar))
        return None
    key = _scr_key(args)
    scid = _scrserver.scid_for(key)
    remote = "/data/local/tmp/wa-scrcpy-%s.jar" % ver

    # 先清旧现场（上一轮进程被强杀时留下的 server / forward），见 _scr_reap
    _scr_reap(args, scid)

    # 已经推过同样大小的就不重推：733KB 虽小，但每次重建都推一遍要在
    # 点按流程里平白多等 1 秒多。大小不同说明换了版本，必须重推。
    size = os.path.getsize(jar)
    ok, out, _err = _adb([*_pre(args), "shell",
                          "stat -c %%s %s 2>/dev/null" % remote], 15)
    if not ok or str(out or "").strip() != str(size):
        ok, out, err = _adb([*_pre(args), "push", jar, remote], 120)
        if not ok:
            _scr_dead(args, "推 scrcpy-server 到设备失败：%s"
                      % (((err or out or "").strip()[:150]) or "无输出"))
            return None

    # tcp:0 = 让 adb 自己挑一个空闲端口（省掉「先探测空闲端口再 bind」的
    # 竞态），它会把选中的端口号打出来。
    ok, out, err = _adb([*_pre(args), "forward", "tcp:0",
                         "localabstract:" + _scrserver.socket_name(scid)], 20)
    m = re.search(r"\d+", str(out or ""))
    if not ok or not m:
        _scr_dead(args, "adb forward 失败：%s"
                  % (((err or out or "").strip()[:150]) or "无输出"))
        return None
    port = int(m.group(0))

    log = []
    proc = subprocess.Popen(
        [_runner().adb, *_pre(args), "shell",
         _scrserver.server_cmd(remote, ver, scid)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, creationflags=_NO_WIN)

    def _pump():
        # 服务端日志必须接住：它在设备上跑，出错只体现在这几行里
        # （版本不匹配、SELinux、jar 损坏）。不接住就只剩「点了没反应」。
        try:
            for line in iter(proc.stdout.readline, b""):
                log.append(line.decode("utf-8", "replace").rstrip())
                del log[:-_SCR_LOG_MAX]
        except Exception:      # noqa: BLE001
            pass

    threading.Thread(target=_pump, daemon=True).start()

    st = {"sock": None, "proc": proc, "port": port, "scid": scid,
          "jar": remote, "ver": ver, "log": log, "t": time.time()}
    deadline = time.time() + 15
    last = ""
    sock = None
    while time.time() < deadline:
        if proc.poll() is not None:
            last = "server 启动后立刻退出：%s" % (" / ".join(log[-3:])
                                                 or "无输出")
            break
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=1.0)
            sock.settimeout(3.0)
            meta = b""
            while len(meta) < _scrserver.META_LEN:
                chunk = sock.recv(_scrserver.META_LEN - len(meta))
                if not chunk:
                    break
                meta += chunk
            if len(meta) < _scrserver.META_LEN:
                # 连上了却立刻 EOF：server 崩了或者 forward 指到了一个
                # 不存在的 abstract socket。不能把这种当成功。
                raise OSError("control socket 立刻断开（只读到 %d/%d 字节）"
                              % (len(meta), _scrserver.META_LEN))
            st["dev"] = _scrserver.parse_meta(meta)
            st["sock"] = sock
            return st
        except OSError as exc:
            last = str(exc)
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            sock = None
            time.sleep(0.2)

    _scr_teardown(args, st)
    _scr_dead(args, "建不起 control socket：%s%s"
              % (last, ("（" + " / ".join(log[-2:]) + "）") if log else ""))
    return None


#: 服务端日志留几行（够定位，又不至于把内存拖大）
_SCR_LOG_MAX = 20


def _scr_ensure(args: dict):
    """拿到这台设备的常驻连接，必要时建一次。返回状态字典或 None。"""
    key = _scr_key(args)
    st = _SCR.get(key)
    if st is not None:
        if st["proc"].poll() is None and st.get("sock") is not None:
            return st
        _scr_drop(args, "常驻 server 已经退出（客户端断开后它会自己退）")
    hit = _SCR_DEAD.get(key)
    if hit and time.time() - hit[0] < _SCR_RETRY:
        return None
    with _SCR_LOCK:
        st = _SCR.get(key)
        if st is not None and st["proc"].poll() is None:
            return st
        hit = _SCR_DEAD.get(key)
        if hit and time.time() - hit[0] < _SCR_RETRY:
            return None
        if hit:
            _SCR_DEAD.pop(key, None)
        # 配置开关只在这里读一次（读一次文件约 0.5ms，但这是点按热路径，
        # 每点都读一次毫无必要）。关掉之后会和其它失败一样进 _SCR_DEAD，
        # 由 TTL 管着重试，不是每次点按都来读一遍盘。
        if _cfg_get("adb_scrcpy_inject", True) is False:
            _scr_dead(args, "配置里 adb_scrcpy_inject=false，这一层关掉了")
            return None
        try:
            st = _scr_build(args)
        except Exception as exc:      # noqa: BLE001
            _scr_dead(args, "建 control socket 时出错：%s: %s"
                      % (type(exc).__name__, exc))
            return None
        if st is None:
            return None
        _SCR[key] = st
        return st


# ---------------- 常驻 uiautomator dump ----------------
#
# 为什么要有这一层：`uiautomator dump` 每次都要冷启一个 app_process、连一遍
# accessibility（把设备上的无障碍服务全读一遍、注册监听），实测 879ms～2930ms，
# 而真取树只要十几毫秒。do_ui 是「看一眼界面」的高频动作，一次 3 秒的代价
# 直接把模型赶到截图那边去了（截图 663ms，还看得见真实画面）。
#
# 这一层把启动开销摊成一次：进程常驻、连一次 accessibility，之后每来一条
# dump 命令就地重刷（实测首次 75ms、之后 10~14ms）。
#
# 代价（必须知道）：常驻进程占着 UiAutomation 不放，同一台设备上再跑
# `uiautomator dump` 会直接崩在 `UiAutomationService ... already registered`。
# 所以**回落之前必须先 _ui_drop**，否则回落也失败，而且失败信息完全看不出
# 跟常驻服务有关。

#: 每台设备一条常驻连接：key -> {proc, port, sock, buf, log, t}
_UI = {}
#: 建不起来的设备及原因（否则每次 do_ui 都要白等十几秒去撞同一个坑）
_UI_DEAD = {}
#: 上次尝试时间，配合 _UI_RETRY 做退避
_UI_LAST = {}
_UI_LOCK = threading.Lock()
_UI_RETRY = 300
_UI_LOG_MAX = 30
_UI_SOCK = "wa-uidaemon"
_UI_REMOTE = "/data/local/tmp/wa-uidaemon.jar"
_UI_XML = "/data/local/tmp/wa-ui.xml"


def _ui_key(args: dict) -> str:
    return str(args.get("serial") or "").strip() or "_default"


def _ui_dead(args: dict, why: str) -> None:
    _UI_DEAD[_ui_key(args)] = (time.time(), why)


def _ui_why(args: dict) -> str:
    hit = _UI_DEAD.get(_ui_key(args))
    return hit[1] if hit else ""


def _ui_readline(sock, st: dict) -> str:
    """从 socket 读一行。缓冲挂在 st 上，避免一次读到半截就把下次的读坏。"""
    data = st.get("buf") or b""
    while b"\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise OSError("常驻 dump 服务断开连接")
        data += chunk
    line, rest = data.split(b"\n", 1)
    st["buf"] = rest
    return line.decode("utf-8", "replace")


def _ui_jar() -> str:
    """跟插件同目录的 uidaemon.jar。

    不放 plugins_src：运行副本里只有 src/ 那一份，源码目录旁边的产物
    进程根本看不到。build_uidaemon.bat 会把产物拷到这里。
    """
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uidaemon.jar")
    return p if os.path.isfile(p) else ""


def _ui_teardown(args: dict, st: dict) -> None:
    """拆连接：关 socket、杀 adb shell、撤 forward。

    forward 必须撤 —— 它是 adb server 的**全局**状态，留着不会自己消失，
    攒多了下次同端口再建会报 cannot rebind。
    """
    st = st or {}
    sock = st.get("sock")
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass
    proc = st.get("proc")
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    port = st.get("port")
    if port:
        try:
            _adb([*_pre(args), "forward", "--remove", "tcp:%d" % port], 10)
        except Exception:      # noqa: BLE001
            pass


def _ui_drop(args: dict, why: str = "") -> None:
    """丢掉这台设备的常驻连接（下次调用会重建）。why 只用于提示。"""
    key = _ui_key(args)
    st = _UI.pop(key, None)
    if st is not None:
        _ui_teardown(args, st)
    if why:
        _UI_LAST[key] = why


def _ui_build(args: dict):
    """真正起一条常驻连接。成功返回状态字典，失败返回 None（已记原因）。"""
    jar = _ui_jar()
    if not jar:
        _ui_dead(args, "本机没有 uidaemon.jar —— 先跑 run_script "
                       "build_uidaemon.bat（在工作区数据目录的 auto/ 下）")
        return None

    # 上一轮被强杀时可能留下孤儿进程 / forward，先清一遍
    _ui_drop(args)

    size = os.path.getsize(jar)
    ok, out, _err = _adb([*_pre(args), "shell",
                          "stat -c %%s %s 2>/dev/null" % _UI_REMOTE], 15)
    if not ok or str(out or "").strip() != str(size):
        ok, out, err = _adb([*_pre(args), "push", jar, _UI_REMOTE], 120)
        if not ok:
            _ui_dead(args, "推 uidaemon.jar 到设备失败：%s"
                     % (((err or out or "").strip()[:150]) or "无输出"))
            return None

    # tcp:0 让 adb 自己挑空闲端口，省掉「先探测再 bind」的竞态
    ok, out, err = _adb([*_pre(args), "forward", "tcp:0",
                         "localabstract:" + _UI_SOCK], 20)
    m = re.search(r"\d+", str(out or ""))
    if not ok or not m:
        _ui_dead(args, "adb forward 失败：%s"
                 % (((err or out or "").strip()[:150]) or "无输出"))
        return None
    port = int(m.group(0))

    log = []
    cmd = ("CLASSPATH=%s:/system/framework/uiautomator.jar app_process "
           "/system/bin uidaemon.UiDaemon %s %s"
           % (_UI_REMOTE, _UI_SOCK, _UI_XML))
    proc = subprocess.Popen(
        [_runner().adb, *_pre(args), "shell", cmd],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, creationflags=_NO_WIN)

    def _pump():
        # 服务端日志必须接住：它跑在设备上，起不来只体现在这几行里
        # （classpath 错、SELinux、jar 损坏）。不接住就只剩「dump 超时」。
        try:
            for line in iter(proc.stdout.readline, b""):
                log.append(line.decode("utf-8", "replace").rstrip())
                del log[:-_UI_LOG_MAX]
        except Exception:      # noqa: BLE001
            pass

    threading.Thread(target=_pump, daemon=True).start()

    st = {"proc": proc, "port": port, "sock": None, "buf": b"", "log": log,
          "t": time.time()}
    deadline = time.time() + 12
    last = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            last = "服务进程立刻退出：%s" % (" / ".join(log[-3:]) or "无输出")
            break
        sock = None
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=1.0)
            sock.settimeout(3.0)
            sock.sendall(b"ping\n")
            line = _ui_readline(sock, st)
            if line.strip() != "PONG":
                raise OSError("ping 应答异常：%r" % line[:60])
            st["sock"] = sock
            return st
        except OSError as exc:
            last = str(exc)
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            time.sleep(0.2)

    _ui_teardown(args, st)
    _ui_dead(args, "常驻 dump 服务起不来：%s%s"
             % (last, ("（" + " / ".join(log[-2:]) + "）") if log else ""))
    return None


def _ui_ensure(args: dict):
    """拿到这台设备的常驻连接，必要时建一次。返回状态字典或 None。"""
    key = _ui_key(args)
    hit = _UI_DEAD.get(key)
    if hit and time.time() - hit[0] < _UI_RETRY:
        return None
    with _UI_LOCK:
        st = _UI.get(key)
        if (st is not None and st["proc"].poll() is None
                and st.get("sock") is not None):
            return st
        hit = _UI_DEAD.get(key)
        if hit and time.time() - hit[0] < _UI_RETRY:
            return None
        if hit:
            _UI_DEAD.pop(key, None)
        try:
            st = _ui_build(args)
        except Exception as exc:      # noqa: BLE001
            _ui_dead(args, "起常驻 dump 服务时出错：%s: %s"
                     % (type(exc).__name__, exc))
            return None
        if st is None:
            return None
        _UI[key] = st
        return st


def _ui_xml(args: dict):
    """走常驻服务拿一次 XML。返回 `(xml, focus, 原因)`，失败时 xml 为 None。

    focus 搭同一次 adb 调用取（`cat` + `dumpsys|grep` 拼在一条 shell 里）：
    分开取要多付一次 adb.exe 启动的约 60ms，而这两样永远是同时要的。

    调用方拿到原因后如果还想回落 `uiautomator dump`，**必须先 `_ui_drop`**：
    两者都连 UiAutomation，常驻进程不退出，回落那条会崩在
    `UiAutomationService ... already registered`。
    """
    st = _ui_ensure(args)
    if st is None:
        return None, "", _ui_why(args)
    try:
        st["sock"].sendall(b"dump\n")
        line = _ui_readline(st["sock"], st).strip()
    except OSError as exc:
        why = "常驻 dump 服务失去响应：%s" % exc
        _ui_drop(args, why)
        return None, "", why
    if not line.startswith("OK"):
        why = "常驻服务回：%s" % line[:120]
        _ui_drop(args, why)
        return None, "", why
    ok, out, err = _adb(
        [*_pre(args), "shell",
         "cat %s 2>/dev/null; echo __XML_END__; %s" % (_UI_XML, _FOCUS_GREP)], 30)
    if not ok:
        return None, "", "读不回 dump 文件：%s" % (
            ((err or out or "").strip()[:150]) or "无输出")
    raw = str(out or "")
    xml, _, focus_txt = raw.partition("__XML_END__")
    if "<hierarchy" not in xml:
        # 文件在、但不是树：多半被别的东西覆盖了，当失败处理别硬解析
        return None, "", "dump 文件内容不是控件树（%d 字符）" % len(xml)
    return xml, _parse_focus(focus_txt), ""


def _scr_tap(args: dict, points, hold: int):
    """第 1 层注入：往常驻 socket 写 control 消息。

    返回 `(说明, 注入方式)`；这一层不可用返回 None（调用方继续往下回落，
    **不在这里重试**：重建一次要 2~3 秒，来不及救这一次点按，而且下一次
    调用本来就会重建）。

    一个点就是一次 sendall（DOWN+UP 合成 64 字节）。多点之间还是留 60ms，
    但那是**本地 sleep**，不 fork 任何东西 —— 所以 11 位号码的耗时从
    print 路的约 1 秒降到约 0.7 秒，而且是"每点多等 60ms"这个物理下限，
    再压就吞键。
    """
    st = _scr_ensure(args)
    if st is None:
        return None
    m = re.match(r"(\d+)x(\d+)", _ui_size(args) or "")
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    sock = st["sock"]
    try:
        for i, (x, y) in enumerate(points):
            if hold > 0:
                sock.sendall(_scrserver.touch_msg(
                    _scrserver.ACTION_DOWN, x, y, w, h))
                time.sleep(max(hold, 200) / 1000.0)
                sock.sendall(_scrserver.touch_msg(
                    _scrserver.ACTION_UP, x, y, w, h))
            else:
                sock.sendall(_scrserver.tap_payload(x, y, w, h))
            if i != len(points) - 1:
                time.sleep(_SCR_GAP / 1000.0)
    except OSError as exc:
        _scr_drop(args, "control socket 写失败：%s" % exc)
        return None
    head = ("INJECT_TOUCH %s" % " ".join("(%d,%d)" % p for p in points))
    if len(points) > 1:
        head = "%s ×%d" % (head[:60], len(points))
    how = ("scrcpy control socket（一次点击约 1ms = 写 64 字节，"
           "常驻转发端口，不新起任何进程）"
           if len(points) == 1 else
           "scrcpy control socket（%d 个点各 64 字节，点间 60ms 是"
           "本地 sleep，不 fork）" % len(points))
    return head + "（64 字节/点）", how


def _scr_swipe(args: dict, x1: int, y1: int, x2: int, y2: int, dur: int):
    """第 1 层滑动：按下 → 若干帧 MOVE → 抬起。返回 (说明, 注入方式) 或 None。

    整条滑动的耗时就是 `dur` 本身（print 路是 740ms 起，因为 8 次 sleep
    各要 fork 一个 /system/bin/sleep；`input swipe` 更贵，得多付一次 JVM
    冷启动）。手感也更像真手指：位置一格一格挪过去。
    """
    st = _scr_ensure(args)
    if st is None:
        return None
    m = re.match(r"(\d+)x(\d+)", _ui_size(args) or "")
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    frames = _scrserver.swipe_frames(x1, y1, x2, y2, w, h, dur)
    sock = st["sock"]
    try:
        for wait, payload in frames:
            sock.sendall(payload)
            if wait:
                time.sleep(wait)
    except OSError as exc:
        _scr_drop(args, "control socket 写失败：%s" % exc)
        return None
    return ("INJECT_TOUCH (%d,%d)→(%d,%d) %d 帧"
            % (x1, y1, x2, y2, len(frames)),
            "注入方式：scrcpy control socket（整条约 %dms = 滑动时长本身，"
            "帧间是本地 sleep）" % max(120, dur))


#: 一次最多点多少个点。不是防手滑，是防**命令行超长**：每个点在 mksh 里
#: 转义后约 870 个字符（216 字节 × 4），Windows 的 CreateProcess 命令行
#: 上限 32KB —— 24 点约 21KB，留足余量。键盘最多 15 个键，正常场景用不满。
_MAX_TAPS = 24


def _input_one(pt, hold: int) -> str:
    """回落路径（走 `input`）的单点命令。"""
    x, y = pt
    if hold > 0:
        # 长按就是原地点住：input swipe 同坐标 + 时长，比 input tap 可靠
        return "input swipe %d %d %d %d %d" % (x, y, x, y, max(hold, 200))
    return "input tap %d %d" % (x, y)


def _tap_points(args: dict):
    """(points, 错误说明)。多点是 `points` 首选，`x`/`y` 也兼容逗号写法。

    `points` 为什么是新的字符串参数、而不是让 `x` 收逗号串：工具表里 `x`
    声明的是 `integer`，改成 string 有被上游参数校验直接拒掉的风险 ——
    那种失败连函数都进不来，提示还看不出是参数类型问题。新加一个 string
    参数的代价是 0。
    """
    raw = str(args.get("points") or "").strip()
    if raw:
        pts = []
        for chunk in re.split(r"[;\s|]+", raw):
            chunk = chunk.strip().strip("([").rstrip(")]")
            if not chunk:
                continue
            m = re.match(r"^(-?\d+)\s*,\s*(-?\d+)$", chunk)
            if not m:
                return None, ("points 里有一段读不出坐标：%r。格式是 "
                              "\"x,y x,y ...\"（空格或分号分隔）" % chunk)
            pts.append((int(m.group(1)), int(m.group(2))))
        if not pts:
            return None, "points 给了但是空的"
        if len(pts) > _MAX_TAPS:
            return None, ("一次最多 %d 个点（再多命令行会超长），收到 %d 个"
                          % (_MAX_TAPS, len(pts)))
        return pts, ""
    xs = str(args.get("x") if args.get("x") is not None else "")
    ys = str(args.get("y") if args.get("y") is not None else "")
    if "," in xs or "," in ys:
        ax = [int(v) for v in re.findall(r"-?\d+", xs)]
        ay = [int(v) for v in re.findall(r"-?\d+", ys)]
        if len(ax) != len(ay):
            return None, ("x 给了 %d 个坐标、y 给了 %d 个，数量必须一致"
                          % (len(ax), len(ay)))
        if not ax:
            return None, "x / y 里没有读得出来的坐标"
        if len(ax) > _MAX_TAPS:
            return None, "一次最多 %d 个点，收到 %d 个" % (_MAX_TAPS, len(ax))
        return list(zip(ax, ay)), ""
    x, y = _num(args.get("x"), -1), _num(args.get("y"), -1)
    # (0,0) 也算"没给"：早先 schema 要求参数全传，模型有「用不上填 0」的惯性，
    # 而 (0,0) 是屏幕左上角 —— 真按它点一下就是"什么都没发生"，还会被读成
    # "点了但没反应"。required 已改成 []，但这条判定留着兜住旧习惯。
    if x < 0 or y < 0 or (x == 0 and y == 0):
        return None, ("需要 x / y（设备像素，取 device action=ui 里的 center），"
                      "或 points=\"x,y x,y ...\" 一次点一串")
    return [(x, y)], ""


def _ui_nodes_now(args: dict):
    """跑一次 dump 拿控件表：(nodes, 错误说明)。

    只服务「tap 按文字点」：它不要前台窗口、不要覆盖体检、不要 VH 补全 ——
    那些是 do_ui 为了让模型读懂整张表做的加工，这条路只要中心点。

    和 do_ui 共用同一条常驻连接：`ui` 看完紧接着 `tap text=` 是很常见的用法，
    各起一套的话第二下又要冷启一次（3 秒），白等。
    """
    why = ""
    dump_txt = err = ""
    xml, _focus, why = _ui_xml(args)
    if xml is None:
        # 回落前必须拆：常驻进程占着 UiAutomation，留着它这条会崩 already registered
        _ui_drop(args)
        ok, out, err = _adb(
            [*_pre(args), "shell",
             _UI_DUMP_CMD % ("/sdcard/window_dump.xml", "/sdcard/window_dump.xml",
                             _FOCUS_GREP)], 90)
        raw = str(out or "")
        dump_txt, _, rest = raw.partition("__DUMP_END__")
        xml, _, _focus = rest.partition("__XML_END__")
    if "<hierarchy" not in xml:
        return [], ("按文字点之前要 dump 一次控件树，没取到：%s\n"
                    "界面一直在动 / 自绘界面都会这样。下一步：等它停下来"
                    "再点，或先 device action=ui 看现在是什么界面。"
                    % ((dump_txt or err or why or "").strip()[:200] or "无输出"))
    return _parse_ui_xml(xml), ""


def _ui_pick(nodes: list, want: str):
    """按文字挑一个控件：(node, 匹配层级, 同级的其余候选)。

    分级从严到松，顺序本身就是取舍：
      ① 文字 / 描述 / id 完全相同 —— 模型一般直接把 ui 表里的字抄过来
      ② id 末段相同 —— 表里显示的就是末段（`com.x:id/wpc51` → `wpc51`）
      ③ label 相同 —— label 是 text/desc/id/class 依次兜底出来的那个词
      ④ 文字包含 —— 只作兜底，命中先说清是「包含」而不是「等于」
    同一级里可点的优先、面积小的优先：一个按钮外面常套着整块 clickable
    容器，取面积大的那一下就点到空白处了。

    其余候选**全量**返回：do_tap 要靠它们判「究竟是不是同一个地方」，
    只留前两个会把第三个同名的漏掉 —— 那恰好就是点错的那种情形。
    """
    w = (want or "").strip().lower()
    if not w:
        return None, "", []
    tiers = [
        ("完全相同", lambda n: w in (n["text"].lower(), n["desc"].lower(),
                                     n["id"].lower())),
        ("id 末段相同", lambda n: w == n["id"].split("/")[-1].lower()),
        ("名字相同", lambda n: w == n["label"].lower()),
        ("文字包含", lambda n: w in (n["text"] + n["desc"] + n["id"]).lower()),
    ]
    for how, hit in tiers:
        got = [n for n in nodes if hit(n)]
        if got:
            got.sort(key=lambda n: (not n["clickable"],
                                    n["size"][0] * n["size"][1]))
            return got[0], how, got[1:]
    return None, "", []


def _ui_same_spot(a: dict, b: dict) -> bool:
    """两个控件是不是同一处：中心差 ≤8px，或一方中心落在另一方矩形里。

    为什么需要它：第④级「文字包含」经常把父容器和它里面的按钮一起命中，
    但点下去落点一样，不算歧义；把它们判成冲突，会让 `tap text=` 在真实
    界面上动不动就失败（尤其列表项 / 带文字的图标按钮）。
    """
    ax, ay = a["center"]
    bx, by = b["center"]
    if abs(ax - bx) <= 8 and abs(ay - by) <= 8:
        return True

    def covers(o, pt):
        w, h = o["size"]
        return (abs(pt[0] - o["center"][0]) <= w // 2
                and abs(pt[1] - o["center"][1]) <= h // 2)

    return covers(a, (bx, by)) or covers(b, (ax, ay))


def _ui_brief(nodes: list, n: int = 6) -> str:
    """当前屏前 n 个有名字的控件：名字 + 中心点。零命中时给模型当对照表。"""
    seen, out = set(), []
    for node in nodes:
        lab = node["label"]
        if lab in seen or lab == "(空)":
            continue
        seen.add(lab)
        out.append("%s (%d,%d)" % (lab, node["center"][0], node["center"][1]))
        if len(out) >= n:
            break
    return " / ".join(out)


#: 安卓 input keyevent 认的键名 → KEYCODE。字母数字在 _keycode() 里按区间算，
#: 这里只列名字不是单个字符的那些。
_KEYCODES = {
    "enter": 66, "return": 66, "tab": 61, "space": 62,
    "backspace": 67, "del": 67, "delete": 112,
    "back": 4, "home": 3, "menu": 82, "search": 84, "escape": 111, "esc": 111,
    "up": 19, "down": 20, "left": 21, "right": 22,
    "pageup": 92, "pagedown": 93, "movehome": 122, "moveend": 123,
    "power": 26, "camera": 27, "volumeup": 24, "volumedown": 25, "volume": 164,
}


def _keycode(name: str) -> tuple:
    """键名 → (KEYCODE, 错误原因)。

    单个数字是**数字键**（"7" → KEYCODE_7 = 14）；给码值要写 keycode_66，
    或者多位的纯数字 —— 一位数字当码值没有意义（KEYCODE_0 才 7）。
    """
    n = str(name or "").strip().lower()
    if not n:
        return 0, "key 是空的"
    if n in _KEYCODES:
        return _KEYCODES[n], ""
    if len(n) == 1 and "a" <= n <= "z":
        return 29 + ord(n) - 97, ""          # KEYCODE_A = 29，a..z 连号
    if len(n) == 1 and n.isdigit():
        return 7 + int(n), ""                # KEYCODE_0 = 7，0..9 连号
    if n.isdigit():
        return int(n), ""
    if n.startswith("keycode_"):
        rest = n[len("keycode_"):]
        if rest.isdigit():
            return int(rest), ""
        if rest in _KEYCODES:
            return _KEYCODES[rest], ""
    return 0, ("不认识的键：%s。认 enter / tab / space / back / home / 方向键 / "
               "单个字母数字，也可以给 keycode_66 这种码值" % n)


def do_text(args: dict, ctx: dict) -> dict:
    """往当前焦点输入一串字符（安卓 `input text`，只吃 ASCII）。"""
    s = args.get("text")
    if s is None or not str(s):
        return {"ok": False, "summary": "没有要输入的内容",
                "content": "text 参数是空的：要输入的那串文字放 text="}
    s = str(s)
    bad = [c for c in s if not (32 <= ord(c) < 127)]
    if bad:
        return {"ok": False, "summary": "安卓 input 打不了这串（有非 ASCII）",
                "content": ("这串里有 %d 个非 ASCII 字符（%s）。`input text` 只认 ASCII，"
                            "中文 / 表情发过去会被丢掉或变成空格。两条替代：\n"
                            "  · 先 tap 进输入框，再用 adb 工具 args=[\"shell\",\"am\",\"broadcast\",…] "
                            "走设备上你自己装的输入法；\n"
                            "  · 内容固定的话，先 push 一个文件进设备再让应用读。\n"
                            "纯英文 / 数字 / 标点这条路是通的。"
                            % (len(bad), "".join(bad[:8]))),
                "data": {"bad_chars": len(bad)}}
    # shell 会解释这些字符；input text 自己认 %s 当空格
    body = s.replace(" ", "%s")
    for ch in "&<>|;()'\"$`\\":
        body = body.replace(ch, "\\" + ch)
    ok, out, err = _adb(_pre(args) + ["shell", "input", "text", body], _timeout(args))
    if not ok:
        return {"ok": False, "summary": "输入失败", "content": (err or out or "").strip()[:MAX_TEXT],
                "data": {"cmd": body}}
    return {"ok": True, "summary": "已输入 %d 个字符" % len(s), "content": "",
            "data": {"chars": len(s), "cmd": body}}


def do_key(args: dict, ctx: dict) -> dict:
    """按一个键（安卓 `input keyevent`）。组合键不支持 —— input keyevent 不认。"""
    raw = str(args.get("key") or "").strip()
    if not raw:
        return {"ok": False, "summary": "没有指定按键",
                "content": "key 参数是空的：按键名放 key=，如 key=enter / key=back / key=7"}
    if "+" in raw:
        return {"ok": False, "summary": "安卓不支持组合键",
                "content": ("`input keyevent` 一次只发一个键码，ctrl+a / alt+tab 这类组合发不出来。\n"
                            "要看界面就 tap 控件；确实需要组合键，只能 adb 工具 args 里手写 shell 命令。")}
    code, why = _keycode(raw)
    if not code:
        return {"ok": False, "summary": "不认识的按键：%s" % raw, "content": why}
    ok, out, err = _adb(_pre(args) + ["shell", "input", "keyevent", str(code)], _timeout(args))
    if not ok:
        return {"ok": False, "summary": "按键失败", "content": (err or out or "").strip()[:MAX_TEXT],
                "data": {"key": raw, "code": code}}
    return {"ok": True, "summary": "已按键 %s（%d）" % (raw, code), "content": "",
            "data": {"key": raw, "code": code}}


def do_tap(args: dict, ctx: dict) -> dict:
    """点一下（或长按，或一次点一串）。坐标取自 device action=ui 的 center，
    也可以只给 text —— 按控件文字定位，内部自己 dump 一次取中心点。

    三层注入，从上往下试（成本见各层文件头）：
      ① scrcpy control socket —— 写 64 字节，约 1ms
      ② print 零 fork 写设备节点 —— 一次 adb 往返，约 50ms
      ③ input —— 每次冷启动 JVM，约 900ms
    多点一律**在本地串起来**发：点间 60ms 是必须的（不留空会被吞键），
    但那是本地 sleep，不再为每个点付一次 adb 往返。
    """
    points, bad = _tap_points(args)
    want = str(args.get("text") or "").strip()
    found, hit_label = "", ""
    if not points and want:
        # 按文字点：自己 dump 一次拿中心点。为什么不让模型「先 ui 再 tap」：
        # 那两步之间界面会动（弹窗 / 列表滚动），抄来的坐标落地时可能已经
        # 换了内容；一次 dump 内定位 + 立刻点，间隔只有注入耗时。
        nodes, why = _ui_nodes_now(args)
        if why:
            return {"ok": False, "summary": "按文字点：取不到控件树",
                    "content": why}
        node, how, more = _ui_pick(nodes, want)
        if not node:
            brief = _ui_brief(nodes)
            return {"ok": False, "summary": "没找到「%s」" % want,
                    "content": ("当前屏 %d 个控件里没有「%s」。对照下面这些名字"
                                "再给一次（原样抄，别猜缩写 / 别加空格）：\n  %s\n"
                                "  · 目标不在这一屏 → 先 adb args=[\"shell\",\"input\",\"swipe\",…] 翻页"
                                "（或 left/right）翻页再点\n"
                                "  · 上面一个都没有 → device action=ui all=true 看全部节点"
                                "（自绘区 / 弹窗里）\n"
                                % (len(nodes), want,
                                   brief or "（这一屏没有可读文字的控件）"))}
        # 多命中：同一处的（嵌套容器 / 中心重合）不算歧义；其余一律**不点** ——
        # 点到错的那个比不点更贵，模型还能照着候选改口再说一次。
        clash = [m for m in more if not _ui_same_spot(node, m)]
        if clash:
            cand = [node] + clash
            shown = cand[:6]
            lines = ["「%s」在当前屏匹配到 %d 个控件（%s），**没点**。"
                     % (want, len(cand), how)]
            for i, c in enumerate(shown, 1):
                lines.append("  %d) %s  center=(%d,%d)  id=%s"
                             % (i, c["label"], c["center"][0], c["center"][1],
                                c["id"] or "(无)"))
            if len(cand) > len(shown):
                lines.append("  …还有 %d 个" % (len(cand) - len(shown)))
            lines.append("要哪一个，四选一：")
            lines.append("  · 把文字给准：抄 ui 表里那一行的名字，**完全一致**"
                         "（别加空格、别缩写）")
            lines.append("  · 精准到 id：device action=tap text=<上面某行 id= 的末段>"
                         "（如 num_1；按末段精确相等比较，不会误中 num_11）")
            lines.append("  · 直接给坐标：device action=tap x=<center.x> y=<center.y>")
            lines.append("  · 它们其实在不同的屏 → 先 swipe 翻页 / 切换界面再点")
            return {"ok": False,
                    "summary": "「%s」匹配到 %d 个，没说清是哪个"
                               % (want, len(cand)),
                    "content": "\n".join(lines)}
        points = [tuple(node["center"])]
        hit_label = node["label"]
        found = ("按文字「%s」找到 %s（%s）center=(%d,%d)"
                 % (want, hit_label, how, node["center"][0], node["center"][1]))
        if more:
            # 走到这儿说明 more 全与命中节点同处（嵌套容器 / 中心重合），
            # 点哪个落点都一样，点一句就行，别把整屏同名字都铺出来。
            found += "；同一处还有 %d 个嵌套节点（%s），点哪儿都一样" % (
                len(more), " / ".join(
                    "%s(%d,%d)" % (m["label"], m["center"][0], m["center"][1])
                    for m in more[:3]))
    if not points:
        return {"ok": False, "summary": "缺坐标", "content": bad}
    hold = _num(args.get("hold"), 0)
    many = len(points) > 1

    hit = _scr_tap(args, points, hold)
    if hit is not None:
        cmd, how = hit
        ok, out, err = True, "", ""
    else:
        fast = _sendevent_taps(args, points, hold)
        if fast is not None:
            ok, out, err, cmd = fast
            how = ("print 零 fork（%d 个点一条命令，点间各 fork 一次 sleep，"
                   "约 %.1fs + 一次 adb 往返）"
                   % (len(points), len(points) * 0.09)
                   if many else
                   "print 零 fork（一次点击约 50ms，等于一次 echo 往返）")
            why_sc = _scr_why(args)
            if why_sc:
                how += "；没走 control socket：%s" % why_sc
        else:
            # 回落也别逐点各发一次 adb：串成一条命令，代价是每点一次 JVM
            # 冷启动（约 900ms），但往返只付一次。
            cmds = [_input_one(p, hold) for p in points]
            cmd = " ; sleep 0.06 ; ".join(cmds) if many else cmds[0]
            ok, out, err = _adb([*_pre(args), "shell", cmd], _timeout(args))
            why = (_inject_probe(args).get("why") or "").strip()
            if many:
                how = ("input（%d 个点，每点一次 JVM 冷启动约 900ms，但只付"
                       "一次 adb 往返%s）"
                       % (len(points), ("；快路径不可用：" + why)
                          if why else ""))
            else:
                how = "input（每次约 900ms%s）" % (("；快路径不可用：" + why)
                                                  if why else "")

    what = ("长按 %dms" % max(hold, 200)) if hold > 0 else "点击"
    coord = " ".join("(%d,%d)" % p for p in points)
    # 整串 payload 转义后有几 KB，原样回灌会把返回体撑爆：截断，但把长度说清。
    shown = cmd if len(cmd) <= 400 else "%s …（共 %d 字符）" % (cmd[:400], len(cmd))
    body = "%s%s %s：%s\n注入方式：%s" % (found + "\n" if found else "",
                                        what, coord, shown, how)
    if not ok:
        return {"ok": False, "summary": "点按失败",
                "content": body + "\n失败：" + ((err or out or "").strip()[:300])}
    return {"ok": True,
            "summary": (("%s%s (%d,%d)" % (what, hit_label, points[0][0],
                                           points[0][1])) if found else
                        (("%s %d 个点" % (what, len(points))) if many else
                         ("%s (%d,%d)" % (what, points[0][0], points[0][1])))),
            "content": body + "\n下一步：**只有还需要新坐标时才 ui**（换界面、换目标）。"
                              "别用「再 dump 一次看变了没有」验收 —— 拨号盘数字键、"
                              "键盘、开关这类界面点完控件树**本来就不变**，"
                              "那个判据在这里恒为「没变」，会让你原地重复点同一点。\n"
                              "  · 验收界面跳转：ui 看前台包名 / 控件数变了没有\n"
                              "  · 验收输入 / 状态：**再 ui 一次**，标 [显示值] 的那行就是结果"
                              "（如 `hfp_dial_num  10000`、当前频率、开关状态）。"
                              "只有整张表都读不到（无文本节点）才 screen_shot\n"
                              "  · 原样重复点同一坐标，结果不会变（目标本身要双击/连点的除外）：没反应先 ui 复看落点，或换坐标 / 先滑屏",
            "data": {"points": [list(p) for p in points], "count": len(points),
                     "text": hit_label, "hold": hold, "cmd": shown}}


#: 滑动方向 → (起点比例, 终点比例)。比例按屏幕宽高算。
#: 语义是**手指**往哪划：left 手指往左 → 内容往左走 → 看到右边一页。
_SWIPE_DIRS = {
    "left": ((0.80, 0.50), (0.20, 0.50)),
    "right": ((0.20, 0.50), (0.80, 0.50)),
    "up": ((0.50, 0.80), (0.50, 0.20)),
    "down": ((0.50, 0.20), (0.50, 0.80)),
}


def do_swipe(args: dict, ctx: dict) -> dict:
    """滑一下：翻页 / 滚列表 / 下拉刷新。

    单独做成动作而不是让模型拼 `input swipe`，因为拼错的方式太多：
    漏了时长会被当 fling（一甩到底，直接翻过目标页），时长写成 0 或 50
    又可能被当成点击；起止点手填更是每次都不同。这里固定 400ms、跨屏
    60%，是"稳稳翻一页"的手感。
    """
    x1, y1 = _num(args.get("x1"), -1), _num(args.get("y1"), -1)
    x2, y2 = _num(args.get("x2"), -1), _num(args.get("y2"), -1)
    dur = _num(args.get("duration"), 400)
    dur = max(120, min(dur, 3000))
    direction = str(args.get("direction") or "").strip().lower()

    # 四个坐标是不是**真的给了**。不能只看 `>= 0`：工具表要求每个参数都传，
    # 用不上时调用方只能填 0，于是「direction=up」这种正常请求会被判成
    # 「显式坐标 0 0 0 0」，真发出去就是 `input swipe 0 0 0 0` ——
    # 手指原地不动，等于什么都没做，而返回还写着「滑了一下」（实测踩到过）。
    # 所以额外排掉两种：全 0（没给）、起止点相同（位移为 0，本来就不是滑动）。
    has_coords = (x1 >= 0 and y1 >= 0 and x2 >= 0 and y2 >= 0
                  and any(v > 0 for v in (x1, y1, x2, y2))
                  and (x1, y1) != (x2, y2))

    if has_coords:
        what = "按坐标滑动"
    else:
        if not direction:
            return {"ok": False, "summary": "缺方向",
                    "content": "给 direction=left/right/up/down"
                              "（手指方向：left=看右边一页，up=看下面内容），"
                              "或直接给 x1 y1 x2 y2。"}
        if direction not in _SWIPE_DIRS:
            return {"ok": False, "summary": "方向不认识",
                    "content": "direction 只能是 left / right / up / down，收到「%s」。"
                              % direction}
        dev = _ui_size(args)
        m = re.match(r"(\d+)x(\d+)", dev or "")
        if not m:
            return {"ok": False, "summary": "拿不到分辨率",
                    "content": "界面尺寸读不到（`dumpsys window displays` 的 cur= "
                              "和 `wm size` 都空），改用手写坐标：direction 之外再给 "
                              "x1 y1 x2 y2。"}
        w, h = int(m.group(1)), int(m.group(2))
        # from 给了就绕它做中心，用于"只滑列表那一块，不滑整个屏幕"。
        # 0 当没给：工具表要求每个参数都传，用不上时只能填 0，而 (0,0)
        # 是屏幕左上角 —— 真按它滑，滑动整段落在屏幕外，什么也不会动。
        fx, fy = _num(args.get("from_x"), -1), _num(args.get("from_y"), -1)
        span = float(args.get("span") or 0.6)
        span = max(0.2, min(span, 0.9))
        a, b = _SWIPE_DIRS[direction]
        cx = fx if fx > 0 else w // 2
        cy = fy if fy > 0 else h // 2
        dx = int(w * (b[0] - a[0])) if a[1] == b[1] else 0
        dy = int(h * (b[1] - a[1])) if a[0] == b[0] else 0
        dx, dy = int(dx * (span / 0.6)), int(dy * (span / 0.6))
        x1, y1 = cx - dx // 2, cy - dy // 2
        x2, y2 = cx + dx // 2, cy + dy // 2
        what = {"left": "手指向左划（看右边一页）",
                "right": "手指向右划（看左边一页）",
                "up": "手指向上划（看下面内容）",
                "down": "手指向下划（下拉 / 回顶部）"}[direction]

    hit = _scr_swipe(args, x1, y1, x2, y2, dur)
    if hit is not None:
        cmd, how = hit
        ok, out, err = True, "", ""
    else:
        fast = _sendevent_swipe(args, x1, y1, x2, y2, dur)
        if fast is not None:
            ok, out, err, cmd = fast
            how = "注入方式：print 零 fork（约 740ms，帧间 sleep 各 fork 一次）"
            why_sc = _scr_why(args)
            if why_sc:
                how += "；没走 control socket：%s" % why_sc
        else:
            cmd = "input swipe %d %d %d %d %d" % (x1, y1, x2, y2, dur)
            ok, out, err = _adb([*_pre(args), "shell", cmd], _timeout(args))
            why = (_inject_probe(args).get("why") or "").strip()
            how = "注入方式：input（约 900ms%s）" % (("；快路径不可用：" + why)
                                                   if why else "")
    if not ok:
        return {"ok": False, "summary": "滑动失败",
                "content": "%s 失败：%s" % (cmd, (err or out or "").strip()[:300])}
    return {"ok": True, "summary": "滑了一下",
            "content": "%s\n%s\n%s\n下一步：device action=ui 看内容变了没有 —— "
                       "目标出现了就别再滑；没变说明到底了或者滑错了区域，"
                       "换方向或换 from_x/from_y 再试一次。" % (what, cmd, how),
            "data": {"cmd": cmd, "duration": dur,
                     "from": [x1, y1], "to": [x2, y2]}}


# ---------------------------------------------------------------------------
# logcat
# ---------------------------------------------------------------------------
def parse_logcat(text: str) -> list:
    """把 logcat 原文解析成条目列表。

    真正的解析在 _logcat.merge_lines（搬自 logcat-filter/parser.js），
    这里只把字段名拍成界面那边的叫法（message），并保留 marker 行。
    """
    out = []
    for e in _logcat.merge_lines(text):
        kind = e.get("kind")
        if kind == "marker":
            out.append({"date": "", "time": "", "pid": "", "tid": "",
                        "level": "", "tag": "", "message": e.get("text", ""),
                        "marker": True})
            continue
        if kind != "log":
            continue          # 没有上一条可挂的落单 raw 行，丢掉
        out.append({
            "date": e.get("date", ""),
            "time": e.get("time", ""),
            "pid": e.get("pid", ""),
            "tid": e.get("tid", ""),
            "level": e.get("level", ""),
            "tag": e.get("tag", ""),
            "message": e.get("msg", ""),
        })
    return out



# ---------------------------------------------------------------------------
# 操作时间线（dumpsys 采样 + 和 logcat 合并）
# ---------------------------------------------------------------------------
# 排查"点了没反应 / 跳转错乱 / ANR 前因"时，缺的不是日志，而是"日志那一刻
# 屏幕上是什么"。dumpsys 能回答，但它没有时间戳 —— 所以得定时采、自己打时间。

def _probe_dir(ctx: dict) -> str:
    ai = str((ctx or {}).get("ai_dir") or "").strip()
    return os.path.join(ai, "probe") if ai else ""


def _probe_secs(args: dict, default: int, hi: int) -> int:
    try:
        v = int(args.get("seconds") or default)
    except (TypeError, ValueError):
        v = default
    return max(5, min(v, hi))


def do_probe_start(args: dict, ctx: dict) -> dict:
    """开始采集：每 interval 秒跑一遍 window / input 的 dumpsys。"""
    out = _probe_dir(ctx)
    if not out:
        return {"ok": False, "summary": "没有工作区",
                "content": "采样要落到工作区数据目录的 probe 下，请先打开一个工作区。"}
    secs = _probe_secs(args, _timeline.DEFAULT_SECONDS, _timeline.MAX_SECONDS)
    try:
        interval = float(args.get("interval") or _timeline.DEFAULT_INTERVAL)
    except (TypeError, ValueError):
        interval = _timeline.DEFAULT_INTERVAL
    interval = max(_timeline.MIN_INTERVAL, min(interval, 5.0))

    # 上一轮**归档**而不是删掉：probe 的用处就是"事后回来看"，用户常常是
    # 点了结束、聊几轮、再回头问"刚才那一下怎么了"。删掉就永远问不到了。
    # 归档不会把两轮混在一起 —— timeline 回读时按时间窗自己筛。
    _timeline.archive_run(out)

    extra = str(args.get("cmd") or "").strip()
    sources = str(args.get("sources") or "adb,win").strip()
    # 采集归属：谁起的这次采集。界面上那条「采集中」横幅是**全页面共享**的
    # （采集器是进程级单例），没有归属的话，在 B 会话看到的就是一条无主横幅
    # —— 用户的原话是「我看不出哪个会话在采集」。
    #
    # 身份只能由调用方带进来：这个函数只有 args 和 ctx，HTTP 那条路（界面轮询
    # /api/plugin/…）的 ctx 是空的，所以前端把自己的 session_id / ws / 标题
    # 一起塞进 payload；AI 侧起采（handoff 的 capture）由 agent_actions 填。
    owner = {"sid": str(args.get("session_id") or "").strip(),
             "ws": str(args.get("workspace") or args.get("ws") or "").strip(),
             "title": str(args.get("owner_title") or "").strip(),
             "kind": str(args.get("owner_kind") or "tool").strip()}
    # 设备只在采集源含 adb 时才必须有：`sources=win` 是纯电脑侧排查
    # （谁抢了前台、切窗口后设备没反应），跟 adb 一点关系都没有，
    # 这时候还要求"至少一台设备在线"就把这条路堵死了。
    if "adb" in {x.strip().lower() for x in sources.split(",")}:
        ok, why = _require_device(args)
        if not ok:
            return {"ok": False, "summary": "没有可用设备",
                    "content": why + "\n只想采电脑前台窗口的话，把 sources 设成 \"win\"。"}
    try:
        adb_path = _runner().adb
    except Exception:              # noqa: BLE001 —— 找不到 adb 不该阻止纯 win 采集
        adb_path = ""
    p = _timeline.start(adb_path, str(args.get("serial") or "").strip(),
                        out, interval, secs, extra, sources, owner)
    time.sleep(min(1.0, interval + 0.4))     # 先采一批，别让第一眼是空的
    st = p.status()
    return {
        "ok": True,
        "summary": ("已开始采集（最多 %d 秒）；界面上的「结束采集」按钮"
                    "点一下就会自动让我继续分析" % secs),
        "content": ("已开始采集：每 %.1f 秒一次，最长 %d 秒，到点自动停。\n"
                    "**请在界面输入框上方点「结束采集」**（任务台里也有同一个按钮）"
                    "—— 点完会自动给我发一条消息，**用户不需要再打字告诉我**。\n"
                    "现在请用户正常操作（拔线 / 点界面 / 切窗口），操作完点那个按钮即可。\n"
                    "已经采到 %d 条（%s%s%s），边采边写 `%s` —— "
                    "落盘会保留最近 %d 轮，所以之后几轮里再回来问也能分析。"
                    % (interval, secs, st.get("count") or 0,
                       "设备窗口/焦点/input" if "adb" in sources else "设备侧未开",
                       " + 电脑前台窗口" if "win" in sources else "",
                       " + 自定义命令" if extra else "",
                       st.get("file") or out, _timeline.ROUND_KEEP)),
        "data": st,
    }


def do_probe_stop(args: dict, ctx: dict) -> dict:
    """停止采集。记录**保留**，之后 timeline 还要读。"""
    p = _timeline.stop()
    if p is None:
        return {"ok": True, "summary": "没有在采集", "content": ""}
    st = p.status()
    # 谁起的这次采集，一起回给界面 —— 点「结束采集」的那个会话可能并不是
    # 起采集的会话（横幅是全页面共享的），分析结果落在谁的对话里要写清楚。
    who = (st.get("owner") or {}).get("title") or ""
    return {
        "ok": True,
        "summary": "已停止采集（%d 秒，%d 条）" % (st["elapsed"], st["count"]),
        "content": ("已停止。现在可以调 timeline 拉这段时间的时间线来分析。"
                    + ("（这次采集由「%s」发起）" % who if who else "")
                    if st["count"] else
                    "已停止，但一条都没采到 —— 设备可能没连上或 dumpsys 被禁。"),
        "data": st,
    }


def do_probe_status(args: dict, ctx: dict) -> dict:
    """看采集状态（界面轮询它来决定「结束采集」按钮显不显示）。"""
    p = _timeline.current()
    if p is None:
        return {"ok": True, "summary": "没在采集", "data": {"running": False}}
    st = p.status()
    return {"ok": True,
            "summary": ("采集中 %d 秒 / %d 条" % (st["elapsed"], st["count"])
                        if st["running"] else
                        "已停止（%d 条）" % st["count"]),
            "data": st}


def do_timeline(args: dict, ctx: dict) -> dict:
    """把最近 N 秒的 logcat 和 dumpsys 采样按时间合并成一条时间轴。"""
    secs = _probe_secs(args, _timeline.DEFAULT_SECONDS, _timeline.MAX_SECONDS)
    p = _timeline.current()
    offset = p.offset_ms if p is not None else 0
    now_ms = int(time.time() * 1000) + offset
    t0 = now_ms - secs * 1000

    # 内存（当前这一轮，最全）+ 落盘的 `.ai/probe/`（含归档的历史轮次）一起读。
    # 只读内存的话，服务重启 / 换会话 / 隔了几轮再回来问就什么都拿不到。
    out_dir = _probe_dir(ctx)
    mem_rows = p.records(0) if p is not None else []
    probe_rows = _timeline.collect(mem_rows, out_dir, t0)

    # 窗口已经滑过采集的尾巴（最常见：用户点了「结束采集」，又聊了几句才回来
    # 问"刚才那一下怎么了"）。这时把窗口对齐到最后一轮采样的末尾，而不是
    # 干巴巴回一句"这段时间没有数据" —— 数据明明就在磁盘上躺着。
    anchored = False
    if not probe_rows:
        tail = _timeline.collect(mem_rows, out_dir, 0)
        if tail:
            t0 = max(0, int(tail[-1].get("t") or 0) - secs * 1000)
            probe_rows = [r for r in tail if int(r.get("t") or 0) >= t0]
            anchored = bool(probe_rows)

    words = [w.strip().lower()
             for w in re.split(r"[,;\s]+", str(args.get("keywords") or ""))
             if w.strip()]
    if words:
        probe_rows = [r for r in probe_rows
                      if any(w in (r.get("v") or "").lower() for w in words)]

    log_rows = []
    try:
        eng = _get_engine(args)
        log_rows = (eng.snapshot(50000) or {}).get("entries") or []
    except Exception:
        log_rows = []          # 引擎没起 / 抓不了：只给 dumpsys 也行

    if words and log_rows:
        log_rows = [r for r in log_rows
                    if any(w in ("%s %s %s" % (r.get("tag", ""), r.get("msg", ""),
                                               r.get("level", ""))).lower()
                           for w in words)]

    text = _timeline.merge(log_rows, probe_rows, t0, limit=400)
    if not text:
        return {"ok": False,
                "summary": "这段时间没有可分析的数据",
                "content": ("最近 %d 秒里既没有 logcat 也没有界面采样"
                            "（也查过 <工作区数据目录>/probe 下归档的历史轮次）。"
                            "检查：① logcat 流有没有在跑（logcat_start）；"
                            "② 派活时带没带 capture 参数（或界面点过「开始采集」）；"
                            "③ keywords 是不是太窄。"
                            % secs)}
    head = ("以下按**时间顺序**排列，T+0 是窗口起点。"
            "[window] / [input] 是设备界面状态（dumpsys 采样），"
            "[log] 是 logcat。\n")
    if anchored:
        head = ("（这段时间没有新采样，已把窗口对齐到上一轮采集的末尾 —— "
                "采样落在工作区数据目录的 probe/ 下，隔几轮回来问也还能分析。）\n" + head)
    return {
        "ok": True,
        "summary": "时间线 %d 秒 / %d 行%s" % (
            secs, text.count("\n") + 1, "（已对齐到上一轮采集）" if anchored else ""),
        "content": head + "\n" + text + _act_block(None, t0 - offset),
        "data": {"seconds": secs, "probe_rows": len(probe_rows),
                 "log_rows": len(log_rows), "anchored": anchored,
                 "dir": out_dir},
    }

def _pid_of(package: str, args: dict) -> str:
    ok, out, _ = _adb([*_pre(args), "shell", "pidof", package], _timeout(args))
    if ok and out.strip():
        return out.split()[0]
    return ""


# ---------------------------------------------------------------------------
# 实时日志引擎（进程内单例）
# ---------------------------------------------------------------------------
# 原来是 `adb logcat -d` 抓一段就断。这里换成常驻长连接 + 本地环形缓冲：
# 崩溃发生的那一刻也能抓到，改过滤条件原地重筛，不用重连。
# 前端用「轮询增量」拉新行（比 SSE 简单，也不用动 web_agent 的路由）。
# 两条流 = 两个引擎实例，各占一个槽：
#   `panel` —— 界面面板（origin="panel"）起的，用户在看，关面板才停；
#   `ai`    —— 工具 / AI 起的，`logcat_search` 和 sweep 都只碰这一槽。
# 为什么必须分开：`open_log` 是 `"w"` 截断，共用一个实例时谁后 start 谁把对方的
# current.log 清掉，面板正看着的那段历史就没了；stop / 换设备也会互相连坐。
_ENGINE = {"ai": None, "panel": None, "lock": threading.Lock()}


def _engine_slot(args: dict = None) -> str:
    """这次调用该落到哪个槽：面板（"panel"）还是 AI（"ai"）。

    只由 `origin` 决定 —— 前端每个 `logcat_*` 请求都带 `origin="panel"`
    （web/logcat.js 的 `logArgs`），工具侧永远不带，所以 AI 的调用默认落 ai 槽。
    """
    return ("panel" if str((args or {}).get("origin") or "").strip() == "panel"
            else "ai")


def _online_serials() -> list:
    """当前在线的设备序列号（取不到 / 没设备就是空列表）。"""
    ok, out, _ = _adb(["devices"], 8)
    if not ok:
        return []
    return [d["serial"] for d in parse_devices(out) if d["state"] == "device"]


def _effective_serial(args: dict) -> str:
    """把"没指定设备"解析成真实序列号（只有一台在线就用它，多台返回空）。

    为什么非要解析出来：引擎是**按序列号复用**的（见 _get_engine），
    留空的话它和"指定了某台"就成了两个不同的身份，后面的调用会被误判成换设备。
    返回空 = 「多台在线、没指定」，调用方要自己决定是报错还是兜底。
    """
    serial = str((args or {}).get("serial") or "").strip()
    if serial:
        return serial
    online = _online_serials()
    return online[0] if len(online) == 1 else ""


def _get_engine(args: dict = None):
    """取（必要时新建）日志引擎。**只有明确指定了另一台设备**才会重建。

    ⚠️ 这里踩过一个很难看的坑：原来是 `eng.serial != serial` 就重建，
    而空序列号（"没指定"）也算不等 —— 于是 `logcat_poll` / `logcat_procs`
    这些**不带序列号**的调用，每 900ms 就把正在跑的流掐掉重建一次。
    表现是：点「● 实时」明明显示"运行中"，面板却永远 **0/0 行**、
    侧边栏那行也是 0/0，而且一句报错都没有。

    「没指定」不等于「要换一台」—— 前者是"接着用现在这台"，后者才是重建。
    """
    a = args or {}
    serial = str(a.get("serial") or "").strip()
    # 工作区**不能只从 args 取**。SCHEMA 里根本没有 workspace 这个字段（它该由
    # 内核经 ctx 注入，不该让模型自己填），所以历史实现里这一行取到的永远是空串：
    #   ws="" → LogcatEngine(workspace="") → DataSink.data_dir() 返回 ""
    #   → ensure_dir() 只置一句 error「还没有工作区」→ open_log() 直接 return
    #   → current.log 从头到尾没被打开过。
    # 症状很隐蔽：日志在面板上照常滚动、logcat_snapshot 也拿得到，
    # 但落盘那个文件是**上一次留下的 0 字节旧文件**，事后 search_text 一行都搜不到；
    # _act_block 还会把它降级成「这次没有落盘」，指向"环境没工作区"这个错误结论。
    # 而 _run / do_logcat_start 早就在入口调过 _use_ctx(ctx) 把 ctx 的 workspace
    # 写进了 _WORKSPACE，信息一直都在，只是这里没去取。兜底取它即可，
    # 模型侧参数一个都不用改。
    ws = (str(a.get("workspace") or "").strip()
          or str(_WORKSPACE["path"] or "").strip())
    slot = _engine_slot(a)
    with _ENGINE["lock"]:
        eng = _ENGINE[slot]
        if eng is not None and serial and eng.serial != serial:
            # 换设备之前先把上一台那份存下来。`stop()` 只关文件不归档，
            # 新建的引擎用的是自己的 Sink 实例（`log_file` 为空），
            # `_archive_previous` 会直接 return —— 于是 a 那份被 b 的
            # current.log 截断掉，事后 search a 一行都找不到。
            try:
                eng.sink.archive_current()
            except Exception:
                pass
            try:
                eng.stop()
            except Exception:
                pass
            eng = None
        if eng is None:
            try:
                max_lines = max(500, min(
                    int(a.get("max_lines") or _logcat.DEFAULT_MAX_LINES), 200000))
            except (TypeError, ValueError):
                max_lines = _logcat.DEFAULT_MAX_LINES
            eng = _logcat.LogcatEngine(
                _runner(), serial=serial, max_lines=max_lines,
                workspace=ws,
                snapshot_dir=str(a.get("snapshot_dir") or "").strip(),
                save_to_file=str(a.get("save_to_file", "true")).lower()
                            not in ("0", "false", "no"),
                ps_command=str(a.get("ps_command") or "ps -e").strip(),
                # 面板那条流落进 `<工作区>/.ai/temp/logcat/panel/`，AI 那条留在根上。
                # 不分层的话两条 current.log 会互相覆盖。
                subdir=("panel" if slot == "panel" else ""))
            _ENGINE[slot] = eng
        else:
            # 换工作区后，**下一次 start** 落到新目录的 .ai/temp/logcat/。
            # 正在跑的那条流不动 —— 不然 current.log 会在中途跳到另一个文件，
            # 一半在这个工程、一半在那个工程，两边都不完整。
            if ws:
                eng.workspace = ws
                eng.sink.workspace = ws
        return eng


def _entry_brief(e: dict) -> dict:
    """给界面用的精简条目（顺带把源码位置解出来，供点击跳转）。"""
    kind = e.get("kind") or "log"
    out = {
        "kind": kind,
        "seq": e.get("seq", 0),
        "date": e.get("date", ""),
        "time": e.get("time", ""),
        "pid": e.get("pid", ""),
        "tid": e.get("tid", ""),
        "level": e.get("level", ""),
        "tag": e.get("tag", ""),
        "msg": e.get("msg", ""),
        "pkg": e.get("pkg", ""),
    }
    if kind == "sys":
        out["msg"] = e.get("msg", "")
    links = _logcat.find_src_links(out["msg"])
    if links:
        out["src"] = links          # [{start, end, file, line}]
    return out


def _head_note(eng) -> str:
    """告诉模型「文件头第一行有电脑/车机两个时间」，免得它拿电脑时间去搜车机日志。

    这句话本身就是最常踩的坑：正文行首是**车机**时钟（实测差 8 小时），
    模型按自己这一侧的 `date` 去 search_text 会 0 命中，然后误判「日志丢了」。
    """
    dev = getattr(eng, "dev_clock_text", "") or ""
    path = getattr(eng.sink, "log_file", "") or ""
    if not path:
        return "（本次没有落盘，save_to_file=false）"
    # 路径必须出现在返回值里：logcat_data 从模型侧删掉之后，这是它唯一的来源。
    # 不写的话模型只能靠描述里那句固定路径硬记 —— 工作区一换就错。
    head = ("📄 落盘 %s\n（停流后 search_text 搜它、或 read_file 配 offset 读尾部；"
            "落盘在过滤之前，面板挡掉的行文件里也有）\n" % path)
    if not dev:
        return head + "文件头第一行记了电脑时间（车机时间没取到）。正文行首是车机时钟。"
    return (head + "文件头第一行记了「电脑时间 · 车机时间 %s（含时差）」。"
            "正文每行行首是**车机**时钟，别拿电脑时间去搜。" % dev)


def do_logcat_start(args: dict, ctx: dict) -> dict:
    _use_ctx(ctx)
    # 先把"没指定"解析成真实序列号再进引擎 —— 引擎按序列号复用，
    # 留着空的话下一次不带序列号的调用（poll / procs）就可能被当成换设备
    args = dict(args)
    args["serial"] = _effective_serial(args)
    if not args["serial"]:
        # 多台在线又没指定：不能再往下走。引擎拿空序列号拼不出 `-s`，
        # adb logcat 直接报 "more than one device/emulator"，而返回文案却会写成
        # 「默认设备」—— 现象和原因完全对不上号。单台在线时上一行已经兜住了，
        # 所以这里只剩「多台」这一种可能（0 台交给 _require_device 报）。
        online = _online_serials()
        if len(online) > 1:
            return {"ok": False, "summary": "没有指定设备",
                    "content": ("多台设备在线，起流必须给 serial（等价 adb -s）：\n%s\n"
                                "例：action=logcat_start serial=\"%s\""
                                % ("\n".join("  " + s for s in online), online[0]))}
    ok, why = _require_device(args)
    if not ok:
        return {"ok": False, "summary": "没有可用设备", "content": why}

    eng = _get_engine(args)
    # 起之前先记一下：已经在跑的话，这次 start 只是「顺带把跟随打开」，
    # 不算新起一条流，归属标记不能被后来的调用者改写。
    was_running = eng.running()
    if args.get("buffers") is not None:
        b = args.get("buffers")
        eng.buffers = ([x for x in re.split(r"[\s,]+", b) if x]
                       if isinstance(b, str) else b)
    if args.get("filters") is not None:
        eng.set_filters(args["filters"])

    # 新开一条流 = 「我要看最新的」：后端的跟随**强制打开**。
    # 不能指望前端那个开关：打开面板时 LOGSTREAM.on 还是 false，同步请求会被
    # 跳过；而引擎是进程内单例，可能还停在上次"冻结"的状态里。于是
    # 缓冲满 + follow=False → accept 把新行全丢掉，面板永远 0 行，
    # 状态栏却只写一句「冻结中（未跟随）」。
    eng.set_follow(True)

    # `stamp_name` 让这次的流落成 `current-<设备>-<时间>.log` 独立一份，不顶掉
    # 手动起的那条 current.log（界面自己起的流不带它）。
    st = eng.start(stamp=bool(args.get("stamp_name")))
    # 起流时顺手清一次 3 天前的归档。清理挂在「抓日志」这个动作上就够了：
    # 挂定时器进程一重启就没了，而每次开抓都是一次自然的清扫时机。
    sink = getattr(eng, "sink", None)
    if sink is not None:
        try:
            sink.prune()
        except Exception:          # noqa: BLE001 —— 清理失败不该把起流带塌
            pass
    # 归属只在**新起一条流**时写：AI 正在抓的那条不会被面板打开时的 start 抢走，
    # 否则用户关面板就把它一起停了。
    if not was_running:
        eng.origin = str(args.get("origin") or "").strip()
    eng.watch_at = time.time()
    # 起流顺带校准「设备时钟 - 主机时钟」：动作表记的是主机时刻，logcat 的
    # 时间戳是设备时钟，不校准的话「点了之后哪几条日志是它引起的」会整段错位。
    _sync_act_clock(args)
    # 顺带回一屏尾巴：面板刚起来是空的，只靠增量要等新日志才有东西，
    # 可后端缓冲里其实已经有（设备缓冲在 attach 时也会先吐一批）。
    # 游标和尾巴**在同一把锁里**取，保证不重不漏（accept 也在锁里追加）。
    with eng._lock:
        cursor = eng.seq
        tail = [_entry_brief(e) for e in eng.visible[-INIT_TAIL:]]
    # 工具卡只渲染 summary，而 summary 以前给的是 adb 程序路径 —— 模型真正要的
    # 是「这次日志落到哪个文件」，好看清这条流在写盘、下一条 search / read_file
    # 能直接引它。文件名进 summary，全路径进 data。
    log_path = str(getattr(sink, "log_file", "") or "")
    if log_path:
        summary = "实时日志已启动 · 落盘 %s" % os.path.basename(log_path)
    else:
        summary = "实时日志已启动（未落盘，搜的时候改 dump 设备缓冲）"
    return {"ok": True, "summary": summary,
            "content": "正在抓 %s，缓冲区 %s。\n崩溃缓冲（crash）也在内，"
                       "所以 native 崩溃、tombstone 都能收到。\n"
                       "%s"
                       % (eng.serial or "默认设备",
                          ",".join(eng.buffers or _logcat.DEFAULT_BUFFERS),
                          _head_note(eng)),
            "data": {"status": st, "cursor": cursor, "entries": tail,
                     "path": log_path}}


def do_logcat_stop(args: dict, ctx: dict) -> dict:
    """停止实时日志。**不带参数时行为和以前完全一样**（无条件停）。

    带条件时是「有条件停」，给界面用：

    · `only_origin="panel"` —— 只在「这条流是面板起的」时才停。界面关面板
      就发这个：AI 正在抓的那条要留着，用户关个面板不该把它带走。
    · `only_idle=10` —— 最近 10 秒内没人 poll / snapshot 才停。用来回收页面
      刷新、直接关标签留下的孤儿流（前端那一下来不及发 stop）。
    """
    eng = _get_engine(args)

    # 本来就没在跑：别返回那句「不是面板起的，保留」—— 会让人以为有条流在后台
    if not eng.running():
        eng.origin = ""
        eng.watch_at = 0.0
        return {"ok": True, "summary": "实时日志已停止",
                "content": _act_block(eng).strip(),
                "data": {"status": eng.status()}}

    only_origin = str(args.get("only_origin") or "").strip()
    if only_origin and (eng.origin or "") != only_origin:
        return {"ok": True, "summary": "这条流不是面板起的，保留",
                "content": "",
                "data": {"status": eng.status(), "skipped": True}}

    try:
        only_idle = float(args.get("only_idle") or 0)
    except (TypeError, ValueError):
        only_idle = 0.0
    if only_idle > 0:
        st0 = eng.status()
        idle = st0.get("watch_idle")
        # idle 为 None = 从来没被看过（老流 / 刚起就没人轮询）：也算没人看，停掉
        if idle is not None and idle < only_idle:
            return {"ok": True, "summary": "还有窗口在看，保留",
                    "content": "",
                    "data": {"status": st0, "skipped": True}}

    st = eng.stop()
    eng.origin = ""
    eng.watch_at = 0.0
    return {"ok": True, "summary": "实时日志已停止",
            "content": _act_block(eng).strip(),
            "data": {"status": st}}


#: logcat_search 没起流时那次全量 dump 的超时。
#: 看的是「缓冲里已经有的东西」，几 MB 走 USB 也就几秒；给到 2 分钟是兜住
#: 设备卡顿 / 缓冲特别大，超了要明说「dump 超时」，别让人误以为是没命中。
DUMP_TIMEOUT = 120
#: 更长的窗口不用调参数：先 `logcat_start`、人手动复现、再 `logcat_search`
#: （那时流已经在跑，它只 flush 后直接搜，一天也不等）。
#: 命中回多少行就截断。再多模型也读不完，细节让它 read_file 读归档。
SEARCH_HIT_MAX_LINES = 80


def _split_keywords(raw) -> list:
    """`keywords` 拆成词表。逗号 / 空格 / 顿号都认，数组原样收。"""
    if isinstance(raw, (list, tuple)):
        parts = [str(x) for x in raw]
    else:
        parts = re.split(r"[,，、\s]+", str(raw or ""))
    return [p.strip() for p in parts if p and p.strip()]


def _truthy(v) -> bool:
    """把 JSON 里的开关收成真值。模型常把布尔写成字符串 "false"。"""
    if isinstance(v, str):
        return v.strip().lower() not in ("", "0", "false", "no")
    return bool(v)


#: 扫目录时不进的名字。日志目录本身不会有这些；但 path 一旦被指到工程根，
#: 一头扎进 .git / node_modules 只会把时间耗在这儿。
_SCAN_SKIP_DIRS = {".git", ".svn", ".idea", ".gradle", "__pycache__",
                   "node_modules", "build", "out", "dist", "target"}

#: 一次最多扫多少个文件、单个文件读多少字节。path 指错时宁可截断：
#: 工具卡在同步读几十万文件上时，前端只有一张不动的卡，没有任何进度。
_SCAN_MAX_FILES = 400
_SCAN_MAX_BYTES = 32 * 1024 * 1024


def _scan_pattern(pattern: str, regex: bool, whole_word: bool, ignore_case: bool):
    """把 pattern 编成一条正则。非 regex 走字面量转义，whole_word 再加词边界。"""
    body = pattern if regex else re.escape(pattern)
    if whole_word:
        body = r"\b(?:%s)\b" % body
    return re.compile(body, re.I if ignore_case else 0)


def _scan_log(pattern: str, target: str, regex: bool = False,
              whole_word: bool = False, ignore_case: bool = True,
              ctx_lines: int = 2, max_results: int = SEARCH_HIT_MAX_LINES,
              glob_pat: str = "", exclude_pat: str = "",
              files_only: bool = False) -> dict:
    """扫日志文件（单文件或整个目录），返回命中行。

    参数口径刻意和 `search_text` 一致 —— 模型不用为「搜日志」另学一套：
    `regex` 决定 pattern 是正则还是纯文本，`whole_word` 加词边界，
    `glob` / `exclude` 只对目录生效，`files_only` 只回文件名不读内容。

    自己实现而不去调 search_text：插件不能依赖宿主那套工具（记忆：
    插件不能直接调 agent_tools），而且日志目录要跳过 .git 这类树。

    `rows` 是 `[(文件, 行号, 文本, 是否命中)]`：两处命中挨得近时前后文会重叠，
    按行号去重后再输出，否则同一行会贴两遍。
    """
    try:
        rx = _scan_pattern(pattern, regex, whole_word, ignore_case)
    except re.error as e:
        return {"rows": [], "hits": 0, "files": [], "truncated": False,
                "error": "pattern 编不过：%s" % e}
    ctx_lines = max(0, min(int(ctx_lines or 0), 5))
    try:
        max_results = max(1, int(max_results or SEARCH_HIT_MAX_LINES))
    except (TypeError, ValueError):
        max_results = SEARCH_HIT_MAX_LINES

    pats = [p.strip() for p in str(glob_pat or "").split(",") if p.strip()] or ["*"]
    exs = [p.strip() for p in str(exclude_pat or "").split(",") if p.strip()]

    def _match_any(name, rel, ps):
        return any(fnmatch.fnmatch(name, p) or fnmatch.fnmatch(rel, p) for p in ps)

    rows, files = [], []
    hits, truncated = 0, False

    def _scan_one(fp: str, disp: str):
        nonlocal hits, truncated
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read(_SCAN_MAX_BYTES).splitlines()
        except OSError:
            return
        hit_no = [no for no, t in enumerate(lines, 1) if rx.search(t)]
        if not hit_no:
            return
        files.append(disp)
        hits += len(hit_no)
        if files_only:
            return
        seen, emitted = {}, 0
        for no in hit_no:
            if emitted >= max_results:
                truncated = True
                break
            emitted += 1
            lo = max(1, no - ctx_lines)
            hi = min(len(lines), no + ctx_lines)
            for k in range(lo, hi + 1):
                if k not in seen:
                    t = lines[k - 1]
                    seen[k] = (k, t, bool(rx.search(t)))
        for k in sorted(seen):
            rows.append((disp,) + seen[k])

    if os.path.isfile(target):
        _scan_one(target, os.path.basename(target))
        return {"rows": rows, "hits": hits, "files": files, "scanned": 1,
                "truncated": truncated}
    if not os.path.isdir(target):
        return {"rows": [], "hits": 0, "files": [], "truncated": False,
                "error": "路径不存在：%s" % target}

    n, stop = 0, False
    for dirpath, dirnames, names in os.walk(target):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in _SCAN_SKIP_DIRS and not d.startswith("."))
        for nm in sorted(names):
            rel = os.path.relpath(os.path.join(dirpath, nm),
                                  target).replace(os.sep, "/")
            if _match_any(nm, rel, exs) or not _match_any(nm, rel, pats):
                continue
            if n >= _SCAN_MAX_FILES:
                truncated = stop = True
                break
            n += 1
            _scan_one(os.path.join(dirpath, nm), rel)
        if stop:
            break
    return {"rows": rows, "hits": hits, "files": files, "scanned": n,
            "truncated": truncated}


def _search_reply(pattern: str, got: dict, head: str, extra: str = "",
                  path: str = "") -> dict:
    """把扫描结果拼成工具返回：命中行按 `文件:行号: 内容`，与 search_text 同形。

    `path` 是这次搜的那份日志，文件名进 summary 的括号里 —— 工具卡只渲染
    summary，不带它的话模型和用户都看不出「搜的是哪一份」，只看到命中数。
    """
    hits = got.get("hits") or 0
    rows = got.get("rows") or []
    files = got.get("files") or []
    tag = ("（%s）" % os.path.basename(path)) if path else ""
    if got.get("files_only"):
        content = (head + extra + "pattern %s —— %d 个文件里出现：\n%s\n"
                   % (pattern, len(files), "\n".join(files)))
        return {"ok": True,
                "summary": "命中 %d 个文件：%s%s" % (len(files), pattern, tag),
                "content": content,
                "data": {"hits": hits, "files": files, "files_only": True,
                         "truncated": got.get("truncated")}}
    if not hits:
        return {"ok": True, "summary": "没命中：%s%s" % (pattern, tag),
                "content": head + extra +
                ("pattern %s 一行都没搜到。先确认现象复现了；日志就在上面这个文件里，"
                 "read_file 配 offset 直接翻也行，或者把 regex 打开放宽写法。\n" % pattern),
                "data": {"hits": 0, "files": files}}
    body = "\n".join("%s:%d: %s" % (fn, no, text) for fn, no, text, _h in rows)
    more = ""
    if got.get("truncated"):
        more = ("\n… 还有更多命中没贴（本次只回 %d 行）。缩窄 pattern，"
                "或用 glob / path 把范围限死再看。\n" % len(rows))
    content = (head + extra +
               "pattern %s —— 共命中 %d 行（%d 个文件），下面贴 %d 行：\n"
               % (pattern, hits, len(files), len(rows)) + body + more)
    return {"ok": True, "summary": "命中 %d 行：%s%s" % (hits, pattern, tag),
            "content": content,
            "data": {"hits": hits, "files": files, "lines": len(rows),
                     "truncated": got.get("truncated")}}


def _search_timeline(ctx: dict, t0_ms: int, max_rows: int = 20) -> str:
    """这次抓取窗口内的界面 / 输入采样，排成几行「时刻 + 动作」。

    数据只来自采集（handoff 的 capture、或界面上点「开始采集」）；没采过就是
    空串。有它才能把「点了没反应」对到「哪个控件的哪一下」—— 这正是原来
    `action=timeline` 干的活，现在并进 logcat_search 一起返回，模型不用
    再多调一次、也不用自己算两边的窗口。
    """
    p = None
    try:
        p = _timeline.current()
        mem = p.records(0) if p is not None else []
        rows = _timeline.collect(mem, _probe_dir(ctx), t0_ms)
    except Exception:                 # noqa: BLE001 —— 没时间线不影响日志结果
        return ""
    if not rows:
        return ""
    offset = p.offset_ms if p is not None else 0
    lines = []
    for r in rows[-max_rows:]:
        t = int(r.get("t") or 0)
        try:
            hm = time.strftime("%H:%M:%S", time.localtime((t - offset) / 1000.0))
        except (ValueError, OSError):
            hm = "--:--:--"
        lines.append("  %s  %s" % (hm, (r.get("v") or "").strip()[:120]))
    more = ("" if len(rows) <= max_rows
            else "\n  …（共 %d 条，只贴最后 %d 条）" % (len(rows), max_rows))
    return ("\n---- 同窗口的界面操作（采集到的，共 %d 条）----\n%s%s\n"
            % (len(rows), "\n".join(lines), more))


def _dump_logcat(args: dict) -> dict:
    """把设备**当前**的日志缓冲全量倒出一份独立文件，返回 `{"path":…}` 或 `{"error":…}`。

    `logcat -d` 是「把缓冲里已有的吐出来就退出」，跟起流（从现在开始抓）正好互补：
    排查日志时要的几乎总是**已经发生过**的那段（崩溃栈、上一次复现），起一条流
    再等十秒既等不到它，又把这段时间刷屏的新日志混进来。

    文件名 `current-<设备>-<时间>.log` 与引擎自动抓的那份同形：`RE_ARCHIVE`
    认得出、按天清理，也不会顶掉用户手动起的那条 `current.log`。
    """
    eng = _get_engine(args)
    sink = getattr(eng, "sink", None)
    d = sink.ensure_dir() if sink is not None else ""
    if not d:
        return {"error": "还没有工作区，没法落盘"}
    serial = str(args.get("serial") or "").strip()
    mid = (_logcat.safe_serial(serial) + "-") if serial else ""
    stem = "%s%s%s" % (_logcat.CURRENT_STAMP_PREFIX, mid,
                       time.strftime("%Y%m%d-%H%M%S", time.localtime()))
    path = os.path.join(d, stem + ".log")
    # 同一秒里连调两次别互相覆盖：第二次 dump 也有它自己的现场。
    n = 1
    while os.path.exists(path):
        n += 1
        path = os.path.join(d, "%s-%d.log" % (stem, n))

    argv = [*_pre(args), *_logcat.build_logcat_args(
        fmt="threadtime", buffers=args.get("buffers"), extra=["-d"])]
    ok, out, err = _adb(argv, DUMP_TIMEOUT)
    if not ok:
        why = (err or "").strip()
        if "timeout" in why.lower() or "超时" in why:
            return {"error": "dump 超时（%d 秒），设备缓冲可能特别大：%s"
                             % (DUMP_TIMEOUT, why[:200])}
        return {"error": "dump 失败：%s" % (why[:300] or "adb 返回非 0")}
    try:
        with open(path, "w", encoding="utf-8", errors="replace",
                  newline="\n") as f:
            f.write(out)
    except OSError as e:
        return {"error": "写 %s 失败：%s" % (path, e)}
    return {"path": path, "bytes": len(out.encode("utf-8", "replace"))}


def _latest_log_file(serial: str) -> str:
    """盘上最新的一份落盘日志：先找这台设备的，没有就退到目录里最新的一份。

    只给「给了个不存在的 path」兜底用。为什么不干脆报路径不存在：写错的多半
    是漏了 `.ai/temp/logcat` 这一层、或者把工作区路径当成日志路径，这时盘上
    明明有日志，报错只能让它下一条再猜一次。

    退到别的设备那份是有意的（有总比没有强），所以调用方**必须**在 summary
    里说明「你要的那份不存在，搜的是这一份」，否则它会把别人的行当成自己的。
    """
    live = _ENGINE.get("ai")
    sink = getattr(live, "sink", None)
    if sink is None:
        ws = str(_WORKSPACE["path"] or "").strip()
        if not ws:
            return ""
        # 没起过流：拼一个只为读目录的 DataSink（`data_dir()` 不建目录，
        # 拿不到就空串）。
        sink = _logcat.DataSink(workspace=ws)
    path = sink.latest_for(serial)
    if not path and serial:
        path = sink.latest_for("")
    return path


def do_logcat_search(args: dict, ctx: dict) -> dict:
    """搜日志。参数与 `search_text` 一致，不用先起流、也不用自己算时间窗。

    三种用法：
    · 不给 `path`、流在跑（先 `logcat_start`、人手动复现完）—— 搜这条流落盘的
      那份：**先归档备份、再停流**，搜的就是那份归档（一次 search = 一次收口，
      不用记得 stop；面板那条流在另一个引擎，不受影响）。
    · 不给 `path`、流没在跑 —— 用 `logcat -d` 把设备缓冲（main/system/crash）
      **全量** dump 成独立一份 `current-<设备>-<时间>.log` 再搜。看的是缓冲里
      已经有的东西，秒回、不用等，也顶不掉手动起的那条 `current.log`。
    · 给 `path`（文件或目录）—— 只读搜盘上的日志，一点不碰正在跑的流。
      回看历史崩溃缓冲、翻归档 `logcat-<设备>-<时间>.log`、查别人拷来的日志都走这条。

    显式给了**另一台**设备的序列号时（正在跑的是 b、问的是 a）：b 的流不动、
    也不另起一条，改搜盘上 a 最新那份（`Sink.latest_for`）。这么定是因为
    「回看 a 的历史」不该以杀掉 b 的实时流为代价，而且返回文案得说清楚
    搜的是哪一份。

    参数形状对齐 `search_text` 是刻意的：老版是 `keywords` + `seconds`，模型每回
    搜日志都得先判断「要不要先起流、窗口从哪算」，而 search_text 里根本没有这套
    判断 —— 于是它干脆拿 search_text 去搜日志，一条都搜不到。
    """
    _use_ctx(ctx)
    args = dict(args)
    pattern = str(args.get("pattern") or "").strip()
    if not pattern:
        return {"ok": False, "summary": "缺少 pattern",
                "content": "给 pattern 才能搜。参数和 search_text 一样：regex 决定它是"
                           "正则还是纯文本，context 带前后几行，不给 path 就搜当前落盘的日志。"}
    got_kw = dict(
        regex=_truthy(args.get("regex")),
        whole_word=_truthy(args.get("whole_word")),
        # 默认不区分大小写：日志里 tag 的大小写并不统一，按区分搜必然漏。
        ignore_case=(True if args.get("ignore_case") is None
                     else _truthy(args.get("ignore_case"))),
        ctx_lines=2 if args.get("context") is None else args.get("context"),
        max_results=(args.get("max_results") if args.get("max_results") is not None
                     else SEARCH_HIT_MAX_LINES),
        glob_pat=args.get("glob"),
        exclude_pat=args.get("exclude"),
        files_only=_truthy(args.get("files_only")),
    )

    # ① 给了 path：只读搜盘上的文件，不动流
    target = str(args.get("path") or "").strip()
    if target:
        # 日志落在**本机**（`wsdata.data_dir` 那一层），基准就得是本地可写根：
        # 拿 `ssh://…` 这种协议串去 join，拼出来的路径 os.path.exists 永远为假，
        # 于是「文件明明在盘上」也会掉进下面的「改搜最新那一份」。
        base = wsdata.local_base(str(_WORKSPACE["path"] or "").strip())
        path = target if os.path.isabs(target) else (
            os.path.join(base, target) if base else target)
        # 路径写错是常事。盘上本来就有日志，回一句「搜不了」只会让它下一条再猜
        # 一次 —— 改搜最新那份；但 summary 得点明「你要的那份不存在」，否则它
        # 以为搜的就是自己给的文件，读到的行全是别人的。
        if not os.path.exists(path):
            alt = _latest_log_file(str(args.get("serial") or "").strip())
            if not alt:
                return {"ok": False,
                        "summary": "搜不了：%s（路径不存在）" % target,
                        "content": (
                            "盘上一份日志都没有，没法兜底。\n"
                            "要设备缓冲里已经有的东西：不给 path 直接再调一次 "
                            "logcat_search，会自动 `logcat -d` dump 成一份 "
                            "`current-<设备>-<时间>.log` 再搜（秒回，不用起流）。\n"
                            "要指定文件：日志落在 `<工作区数据目录>/temp/logcat/` 下，"
                            "把路径写全。")}
            got = _scan_log(pattern, alt, **got_kw)
            if not got.get("error"):
                head = ("📄 搜 %s\n（给的那个 %s 不存在，改搜了盘上最新这份；"
                        "只读，不动正在跑的流）\n" % (alt, target))
                out = _search_reply(pattern, got, head, path=alt)
                out["data"].update({"path": alt, "stream": False,
                                    "requested_path": target, "fallback": True})
                out["summary"] = ("搜不了：%s（路径不存在），改搜了 %s"
                                  % (target, os.path.basename(alt)))
                return out
            return {"ok": False,
                    "summary": "搜不了：%s（路径不存在）" % target,
                    "content": "盘上最新那份也读不了：%s" % got["error"]}
        got = _scan_log(pattern, path, **got_kw)
        if got.get("error"):
            # 工具卡只渲染 summary，原因不并进去等于只说「搜不了」
            why = str(got["error"]).splitlines()[0].split("：")[0].strip()
            return {"ok": False, "summary": "搜不了：%s（%s）" % (target, why),
                    "content": got["error"]}
        head = "📄 搜 %s（只读，不动正在跑的流）\n" % path
        out = _search_reply(pattern, got, head, path=path)
        out["data"].update({"path": path, "stream": False})
        return out

    # ② 没给 path：搜 AI 这条流落盘的那份 —— **停流 → 归档备份 → 搜归档那份**。
    # 一次 search 就是一次收口：模型不用记得 stop，也不会出现「搜完流还在
    # 后台白刷」。面板那条流在另一个引擎（`panel` 槽），这里一根手指都不碰。
    # 显式给了 serial 就听它的；没给就沿用「这条流」的序列号 ——
    # 先 logcat_start 再 logcat_search 是常见两连，第二次没必要再报一次设备。
    live = _ENGINE["ai"]
    live_running = bool(live is not None and live.running())
    live_serial = str(getattr(live, "serial", "") or "") if live_running else ""
    serial = str(args.get("serial") or "").strip() or live_serial
    # 指定的是**另一台设备**：不回放、也不重建引擎。
    # `_get_engine` 一看见设备号不同就 `stop()` 掉正在跑的那条流 —— 用户只是想
    # 看一眼 a 的历史，b 那条实时流却没了，返回文案里一个字都不提。
    # 改法：b 的流一根手指不碰，去盘上找 a 最新那份来搜（`latest_for`）。
    if live_running and live_serial and serial != live_serial:
        sink = getattr(live, "sink", None)
        path = sink.latest_for(serial) if sink is not None else ""
        if not path:
            return {"ok": False,
                    "summary": "%s 没有落盘的日志" % serial,
                    "content": ("盘上没有 %s 的日志 —— 正在跑的是 %s 的流，"
                                "这条流没动它，也没另起一条。\n"
                                "要看 %s 的实时日志：logcat_start serial=\"%s\"；"
                                "翻它之前那条流抓到的东西：先 logcat_start 一次"
                                "（会把旧那份存档），再搜。"
                                % (serial, live_serial, serial, serial))}
        got = _scan_log(pattern, path, **got_kw)
        if got.get("error"):
            return {"ok": False, "summary": "读日志文件失败",
                    "content": got["error"]}
        head = ("📄 日志 %s\n（%s 上一次落盘的那份；正在跑的是 %s 的流，"
                "只读没动它，也没另起一条）\n" % (path, serial, live_serial))
        out = _search_reply(pattern, got, head, path=path)
        out["data"].update({"path": path, "stream": False,
                            "serial": serial, "live_serial": live_serial})
        return out
    args["serial"] = serial or _effective_serial(args)
    eng = _get_engine(args)
    if not eng.running():
        # 流没在跑 = 用户想看**设备缓冲里已经有的**东西（崩溃栈、刚才那次复现）。
        # 起一条流抓十秒是反的：那十秒里多半什么都没发生，真现场早就躺在缓冲里，
        # 白等十秒还混进一堆新日志。`logcat -d` 一次全量吐出来，秒回。
        dump = _dump_logcat(args)
        if dump.get("error"):
            return {"ok": False, "summary": "读日志缓冲失败",
                    "content": dump["error"]}
        path = dump["path"]
        got = _scan_log(pattern, path, **got_kw)
        if got.get("error"):
            return {"ok": False, "summary": "读日志文件失败",
                    "content": got["error"]}
        bufs = args.get("buffers")
        if isinstance(bufs, str):
            bufs = [x for x in re.split(r"[\s,]+", bufs) if x]
        head = ("📄 日志 %s\n（流没在跑：把设备缓冲 %s 全量 dump 成这一份"
                "（%.1f KB），不用等；独立一份，不会被下次 dump 覆盖，留 %d 天）\n"
                % (path, ",".join(bufs or _logcat.DEFAULT_BUFFERS),
                   (dump.get("bytes") or 0) / 1024.0,
                   _logcat.ARCHIVE_KEEP_DAYS))
        # 时间线按「不限起点」取（传 0）：dump 覆盖的是过去一整段缓冲，
        # 拿「现在」当起点只会把它整段切掉。
        out = _search_reply(pattern, got, head, _search_timeline(ctx, 0),
                            path=path)
        out["data"].update({"path": path, "stream": False, "dump": True,
                            "serial": serial})
        return out

    sink = getattr(eng, "sink", None)
    if sink is None:
        return {"ok": False, "summary": "取不到日志引擎", "content": ""}
    # 窗口起点取「起流那一刻」：复现的那串点击发生在两轮调用之间，
    # 按固定秒数往回切只会切出一段空白。
    t0_ms = int(getattr(sink, "log_opened_at", 0) or 0) or int(time.time() * 1000)
    # 块缓冲 64KB：不刷的话最近几秒的行还在用户态缓冲里，搜出来是空的。
    sink.flush()
    src = getattr(sink, "log_file", "") or ""
    if not src:
        d = sink.data_dir()
        src = os.path.join(d, "current.log") if d else ""
    # **先归档再停**：`stop()` 只关文件不归档，新建的引擎（下次 start）拿着自己的
    # Sink，不知道旧文件在哪 —— 先停再想存就来不及了。
    archive = ""
    if src and os.path.isfile(src):
        try:
            archive = sink.archive_current() or ""
        except Exception:      # noqa: BLE001 —— 归档失败按「没落盘」处理
            archive = ""
        # `archive_current` 对 `current-<设备>-<时间>.log`（stamp 起的独立份）
        # 故意返回空 —— 它本身就是归档，拿自己复制自己没意义。这时搜它自己。
        if not archive and os.path.getsize(src) > 0:
            archive = src
    try:
        eng.stop()
    except Exception:          # noqa: BLE001 —— 停不下来不该让这次搜索失败
        pass
    eng.origin = ""
    eng.watch_at = 0.0

    if not archive:
        # 流在跑但一个字节都没落盘（save_to_file=false / 没有工作区）。设备缓冲
        # 里那一段还在，dump 一份全量来搜，比回一句「没有落盘」有用 —— 这条路上
        # 原本就是那个词把人引向错误结论。
        dump = _dump_logcat(args)
        if dump.get("error"):
            return {"ok": False, "summary": "读日志缓冲失败",
                    "content": dump["error"]}
        path = dump["path"]
        got = _scan_log(pattern, path, **got_kw)
        if got.get("error"):
            return {"ok": False, "summary": "读日志文件失败",
                    "content": got["error"]}
        head = ("📄 日志 %s\n（那条流没落盘 —— save_to_file=false 或没有工作区；"
                "已经把它停掉，改把设备缓冲全量 dump 成这一份（%.1f KB），"
                "独立一份、留 %d 天）\n"
                % (path, (dump.get("bytes") or 0) / 1024.0,
                   _logcat.ARCHIVE_KEEP_DAYS))
        # 时间线按「不限起点」取：dump 覆盖的是过去一整段缓冲。
        out = _search_reply(pattern, got, head, _search_timeline(ctx, 0),
                            path=path)
        out["data"].update({"path": path, "stream": False, "dump": True,
                            "stopped": True, "serial": serial})
        return out

    got = _scan_log(pattern, archive, **got_kw)
    if got.get("error"):
        return {"ok": False, "summary": "读日志文件失败", "content": got["error"]}
    head = ("📄 日志 %s\n（这条流已停止，并归档备份成这一份（留 %d 天，不会被下次 "
            "logcat_start 覆盖）；要看新的再 logcat_start 一次）\n"
            % (archive, _logcat.ARCHIVE_KEEP_DAYS))
    out = _search_reply(pattern, got, head, _search_timeline(ctx, t0_ms),
                        path=archive)
    out["data"].update({"path": archive, "stream": False, "was_running": True,
                        "stopped": True, "archive": archive != src,
                        "source": src, "serial": serial})
    return out


def do_logcat_poll(args: dict, ctx: dict) -> dict:
    """增量拉新行：只看 seq > since 的（前端按 cursor 轮询）。

    一次最多回 POLL_BATCH 条，而且回的是**最旧**那批：cursor 只推进到这批的
    最后一条，剩下的算 `backlog` 等下一轮。跳过的说到底是延迟，不是数据。
    `jump=True` 是「我不管积压了，给我最新一屏」。
    """
    eng = _get_engine(args)
    eng.watch_at = time.time()      # 「有窗口在看」的心跳，给 only_idle 判活用
    try:
        since = int(args.get("since") or 0)
    except (TypeError, ValueError):
        since = 0

    jump = bool(args.get("jump"))
    with eng._lock:
        rows = [e for e in eng.visible if (e.get("seq") or 0) > since]
        st = eng.status()
        bad = list(eng.matcher.bad)
        if jump:
            # 「跳到最新」：用户主动放弃积压，直接给尾部这一屏。
            skipped = max(0, len(rows) - POLL_BATCH)
            rows = list(eng.visible[-POLL_BATCH:])
            cursor = eng.seq
            backlog = 0
        else:
            skipped = 0
            # 只回**最旧**的一批，cursor 指向本批最后一条 —— 下一轮从这儿
            # 接着拉。以前是丢掉最旧的、cursor 直接跳到 eng.seq：高吞吐时
            # （设备启动 / 崩溃 / 某个 Tag 刷屏）面板会静默少一段，用户只能
            # 事后去 grep current.log。现在不丢，代价是积压变成延迟，状态栏
            # 报「积压 N 行」，点一下走上面的 jump 分支追平。
            batch = rows[:POLL_BATCH]
            backlog = len(rows) - len(batch)
            # 没有新行时 cursor 至少停在 since，别倒退；eng.seq 更大说明中间
            # 那批已经被环形缓冲淘汰了（无法补），只能跳到最新。
            cursor = (batch[-1].get("seq") or since) if batch \
                else max(int(eng.seq or 0), since)
            rows = batch

    return {"ok": True,
            "summary": "已跳到最新" if jump else "%d 条新日志" % len(rows),
            "content": "",
            "data": {"entries": [_entry_brief(e) for e in rows],
                     "cursor": cursor, "status": st, "bad": bad,
                     "backlog": backlog, "skipped": skipped, "dropped": 0}}


def do_logcat_follow(args: dict, ctx: dict) -> dict:
    """「跟随最新」开关。

    关掉且缓冲满时引擎会**冻结**：不再收新行，保留用户正在翻的那一段；
    日志照旧落盘。切回「开」时，如果冻结期间挡掉过行，就从 `current.log`
    尾部回灌一次 —— 那些行只在文件里，不补的话面板会缺一截。

    只在"真的冻结过"时才回灌：正常滚到底也走这个接口，每次都重建 10 万行
    缓冲是白费。
    """
    eng = _get_engine(args)
    on = bool(args.get("follow", True))
    was = int(getattr(eng, "frozen_dropped", 0) or 0)
    eng.set_follow(on)

    loaded = 0
    error = ""
    if on and was:
        r = eng.resync_from_log_file()
        loaded = int(r.get("loaded") or 0)
        error = r.get("error") or ""

    st = eng.status()
    return {
        "ok": True,
        "summary": ("跟随已开启（从 current.log 同步 %d 行）" % loaded) if on
                   else "已停止跟随（缓冲满了会冻结，不再收新行）",
        "content": error,
        "data": {"status": st, "cursor": eng.seq,
                 "loaded": loaded, "frozenDropped": was},
    }


def do_logcat_filters(args: dict, ctx: dict) -> dict:
    """改过滤条件并原地重筛（不用重连，历史也能重新筛）。"""
    eng = _get_engine(args)
    vis = eng.set_filters(args.get("filters") or {})
    try:
        limit = max(1, min(int(args.get("lines") or 800), 5000))
    except (TypeError, ValueError):
        limit = 800
    with eng._lock:
        st = eng.status()
        bad = list(eng.matcher.bad)
    return {"ok": True,
            "summary": "重筛完成：%d / %d 条" % (min(len(vis), limit), len(vis)),
            "content": "",
            "data": {"entries": [_entry_brief(e) for e in vis[-limit:]],
                     "cursor": eng.seq, "status": st, "bad": bad,
                     "counts": eng.counts()}}


def do_logcat_snapshot(args: dict, ctx: dict) -> dict:
    eng = _get_engine(args)
    eng.watch_at = time.time()      # 同 poll：有人拉快照就算有人在看
    try:
        limit = max(0, min(int(args.get("lines") or 800), 20000))
    except (TypeError, ValueError):
        limit = 800
    snap = eng.snapshot(limit)
    # 带上 cursor：界面上「暂停」恢复之后要拿它把游标接回去，
    # 否则下一次增量拉取会从暂停前的旧位置重来一遍，白拉一堆。
    return {"ok": True, "summary": "%d 条" % len(snap["entries"]),
            "content": "",
            "data": {"entries": [_entry_brief(e) for e in snap["entries"]],
                     "status": snap["status"], "bad": snap["bad"],
                     "tags": eng.top_tags(20),
                     "counts": eng.counts(),
                     "cursor": eng.seq}}


def do_logcat_candidates(args: dict, ctx: dict) -> dict:
    """过滤条件的候选值 —— 点「＋」弹的那个列表。

    `what=tags`（默认）：日志里出现过的 Tag，**带行数**（按行数排序）——
    "哪个 Tag 在刷屏"一眼就看出来了。

    `what=packages`：设备装的包名（`pm list packages`，`-3` 那批标出第三方），
    再并上"日志里真的出现过"的包名 —— 有些包名 `pm` 列不出来（被精简过 /
    是别的分区装的），但日志里确实在打，不给候选就只能靠猜。

    原版用的是 VS Code 原生 QuickPick（可多选 + 模糊搜）；web 这边没有那个，
    用自己那个弹窗列表，选择逻辑一样。
    """
    what = str(args.get("what") or "tags").strip()
    eng = _get_engine(args)

    if what == "packages":
        ok, why = _require_device(args)
        if not ok:
            return {"ok": False, "summary": "没有可用设备", "content": why}

        ok3, out3, _ = _adb([*_pre(args), "shell", "pm", "list", "packages", "-3"],
                            max(_timeout(args), 20))
        third = set(_logcat.parse_package_list(out3)) if ok3 else set()
        ok1, out1, err1 = _adb([*_pre(args), "shell", "pm", "list", "packages"],
                               max(_timeout(args), 20))
        if not ok1:
            return {"ok": False, "summary": "读包名列表失败",
                    "content": (err1 or out1).strip()[:500]}

        pkgs = list(_logcat.parse_package_list(out1))
        for n in set(eng.pid_names.values()):
            p = _logcat.process_package(str(n))
            if p and p not in pkgs:
                pkgs.append(p)
        pkgs = _logcat.uniq_strings(pkgs)
        return {"ok": bool(pkgs), "summary": "%d 个包名（其中 %d 个第三方）"
                                          % (len(pkgs), len(third & set(pkgs))),
                "content": "",
                "data": {"what": "packages",
                         "items": [{"value": p, "third": p in third}
                                   for p in sorted(pkgs)]}}

    tags = eng.top_tags(300)
    return {"ok": bool(tags), "summary": "%d 个 Tag" % len(tags), "content": "",
            "data": {"what": "tags",
                     "items": [{"value": t, "hits": c} for t, c in tags]}}


def do_logcat_procs(args: dict, ctx: dict) -> dict:
    """刷 PID → 包名表 + **累计**进程清单。

    清单是累计的：进程死掉先留着（标 `alive: false` 排在后面），
    只在**打开 Logcat 面板**时清一次（入参 `reset: true`）——
    这是原版的行为，也是"进程列表"这个功能的意义所在：崩溃后重启换了 PID，
    老的那条还得在，不然你回头看不出它刚才死过。
    """
    eng = _get_engine(args)

    if str(args.get("reset", "")).lower() in ("1", "true", "yes"):
        n = eng.clear_proc_list()
        if n:
            eng.log("[logcat] 打开面板，清空累计进程清单（%d 条）" % n)

    r = eng.refresh_processes(str(args.get("reason") or "手动刷新"))
    return {"ok": bool(r.get("count")),
            "summary": "%d 活 / %d 已退出" % (r.get("alive", 0), r.get("dead", 0)),
            "content": "", "data": r}


# ---------------------------------------------------------------------------
# 落盘文件（<工作区>/.ai/temp/logcat/）
# ---------------------------------------------------------------------------
# 环形缓冲是「看的窗口」，这几个文件才是「历史」。
#
# 面板里只留得下最近 10 万行（DOM 更少，3000 行）—— 实测那台车机 2 万行就要 3 秒。
# 所以"刚才到底打了什么"这种问题，答案只在文件里。

LOGCAT_FILES = ("current.log", "ps.txt", "snapshot.json", "state.json",
                "filter.log")


def _human_size(n) -> str:
    n = int(n or 0)
    if n < 1024:
        return "%d B" % n
    if n < 1024 * 1024:
        return "%.1f KB" % (n / 1024.0)
    return "%.1f MB" % (n / 1048576.0)


def _stamp(ms) -> str:
    if not ms:
        return "—"
    return time.strftime("%m-%d %H:%M:%S", time.localtime(int(ms) / 1000.0))


def _read_tail(path, lines, max_bytes=2 * 1024 * 1024,
               whole_if_small=256 * 1024):
    """读文件内容，返回 (行列表, 总行数或 None, 文件大小)。

    小文件整个给。`ps.txt` / `snapshot.json` / `state.json` / `filter.log`
    都是这个量级，而它们的**头部**才是关键 —— ps.txt 头部写着"每个包名解析成了
    哪些 PID"、snapshot.json 头部是设备与命令。只回尾部恰恰把最该看的切掉了
    （这个坑实测踩过一次：文件明明有内容，界面上看到的却是一堆 ps 原始输出）。

    大文件（`current.log`，几百 MB）只从尾部倒着取一段 —— 整个读进来会先把服务撑死。
    """
    size = os.path.getsize(path)
    if size <= whole_if_small:
        with open(path, encoding="utf-8", errors="replace") as f:
            all_lines = f.read().splitlines()
        return all_lines, len(all_lines), size

    with open(path, "rb") as f:
        f.seek(max(0, size - max_bytes))
        chunk = f.read()
    text = chunk.decode("utf-8", "replace")
    # 第一行是从字节中间切进去的，可能是半截，丢掉
    parts = text.split("\n")
    if parts:
        parts = parts[1:]
    return parts[-lines:], None, size


def do_logcat_data(args: dict, ctx: dict) -> dict:
    """落盘目录 + 各文件状态（界面上那行「数据」按钮用它）。"""
    eng = _get_engine(args)
    info = eng.sink.info()

    lines = ["目录：%s" % (info["dir"] or "（还没有工作区）")]
    if info["error"]:
        lines.append("落盘出错：%s" % info["error"])
    if not info["saveToFile"]:
        lines.append("（save_to_file = false，原始日志不落盘）")
    lines.append("")
    for name in LOGCAT_FILES:
        f = info["files"].get(name) or {}
        lines.append("  %-16s %10s  %s"
                     % (name, _human_size(f.get("bytes")),
                        _stamp(f.get("at"))))
    lines += [
        "",
        "current.log     未过滤的全量原始日志。每次「启动」覆盖重建、文件名固定，",
        "                所以外面可以一直 tail -f 它。",
        "ps.txt          每轮 ps 的原始输出 + 头部注释；头部会写清「每个包名解析",
        "                成了哪些 PID」—— 面板说「显示 0 条」时靠这句分辨是",
        "                「包名没匹配到进程」还是「匹配上了但没打日志」。",
        "snapshot.json   同一时刻的结构化快照：设备 / ps 命令与进程数 / 完整过滤",
        "                条件 / 包名→PID / 当前日志文件。",
        "state.json      当前过滤条件 + 选中设备。**故意不含 PID** ——",
        "                那是这次会话里手动点出来的，不该跨会话挂着。",
        "filter.log      过滤条件变更历史，一行一条 JSON。",
    ]
    return {"ok": True,
            "summary": "已收 %s 行 · %s" % (info["received"],
                                           info["dir"] or "无目录"),
            "content": "\n".join(lines), "data": info}


def do_logcat_data_read(args: dict, ctx: dict) -> dict:
    """读一个落盘文件的内容（默认只回尾部，够界面瞄一眼）。"""
    name = str(args.get("name") or "").strip()
    if name not in LOGCAT_FILES:
        return {"ok": False, "summary": "不认这个文件",
                "content": "只能读：%s" % "、".join(LOGCAT_FILES)}

    eng = _get_engine(args)
    d = eng.sink.data_dir()
    if not d:
        return {"ok": False, "summary": "还没有工作区", "content": ""}

    path = os.path.join(d, name)
    try:
        limit = max(1, min(int(args.get("lines") or 2000), 20000))
    except (TypeError, ValueError):
        limit = 2000

    try:
        rows, total, size = _read_tail(path, limit)
    except OSError as e:
        return {"ok": False, "summary": "读不了 %s" % name,
                "content": "%s\n\n%s" % (path, e)}

    text = "\n".join(rows)
    head = "%s（%s%s）\n\n" % (path, _human_size(size),
                              ("，共 %d 行" % total) if total
                              else "，太大只看了尾部 %d 行" % len(rows))
    return {"ok": True, "summary": "%s · %d 行" % (name, len(rows)),
            "content": head + text,
            "data": {"name": name, "path": path, "text": text,
                     "lines": len(rows), "total": total, "bytes": size}}


def do_logcat_clear(args: dict, ctx: dict) -> dict:
    """清空**本地**缓冲（面板里那一堆）。设备缓冲不动。"""
    eng = _get_engine(args)
    r = eng.clear_buffer()
    return {"ok": True,
            "summary": "已清空本地缓冲（%d 条）" % r["cleared"],
            "content": "设备那边的 logcat 缓冲没动 —— 想连它一起清就点「清设备」。",
            "data": r}


def do_logcat_clear_device(args: dict, ctx: dict) -> dict:
    """清**设备**的 logcat 缓冲（`adb logcat -c`）。"""
    ok, why = _require_device(args)
    if not ok:
        return {"ok": False, "summary": "没有可用设备", "content": why}

    ok2, out, err = _adb([*_pre(args), "logcat", "-c"], _timeout(args))
    if not ok2:
        return {"ok": False, "summary": "清设备缓冲失败",
                "content": (err or out).strip()[:500] or "adb logcat -c 没成功"}
    return {"ok": True, "summary": "已清空设备日志缓冲",
            "content": "adb logcat -c 执行完成。\n"
                       "之后抓到的从这一刻开始 —— 复现问题前先清一下，"
                       "日志里就不会混着上一次的。"}


def do_logcat_export(args: dict, ctx: dict) -> dict:
    r"""把当前**过滤后**的结果导成文本，交给前端去落盘。

    这里**只负责生成内容**。写盘由前端选完目录后走 `/api/fs/write` ——
    那条路已经按 `fs_roots` 白名单校验过（和编辑器 Ctrl+S 同一套），
    而插件拿不到 roots，自己往任意路径写等于绕过那个守卫。

    `save=true`（默认）时顺手在 `<工作区>/.ai/temp/logcat/` 留一份，
    给"我没记住刚才导到哪了"兜底；界面现在自己选目录，会传 false ——
    一份导出落两个文件，下次谁也说不清该看哪个。

    头部带过滤条件：过两天回头看这份日志，得知道"当时是按什么筛的"。
    """
    eng = _get_engine(args)
    try:
        limit = max(0, min(int(args.get("lines") or 0), 200000))
    except (TypeError, ValueError):
        limit = 0

    rows = eng.snapshot(limit)["entries"]
    if not rows:
        return {"ok": False, "summary": "没有日志可导出",
                "content": "当前过滤条件下一条都没有。"}

    out = []
    for e in rows:
        if e.get("kind") == "log":
            # 还原成 logcat 的 threadtime 样子 —— 贴给别人、丢进别的工具都能直接看
            out.append("%s %s %5s %5s %s %s: %s" % (
                e.get("date", ""), e.get("time", ""), e.get("pid", ""),
                e.get("tid", ""), e.get("level", ""), e.get("tag", ""),
                e.get("msg", "")))
        else:
            out.append(str(e.get("msg") or ""))

    head = ("# Logcat 导出 —— **过滤后**的结果\n"
            "# 时间: %s\n"
            "# 设备: %s\n"
            "# 条件: %s\n"
            "# 行数: %d\n"
            "#\n"
            "# （未过滤的全量日志在同一个目录的 current.log）\n"
            % (time.strftime("%Y-%m-%d %H:%M:%S"), eng.serial or "(默认设备)",
               _logcat._filters_brief(eng.matcher.filters), len(out)))
    text = head + "\n".join(out) + "\n"

    saved = ""
    if str(args.get("save", "true")).lower() not in ("0", "false", "no"):
        try:
            d = eng.sink.ensure_dir()
            if d:
                saved = os.path.join(d, "export-%s.log" % time.strftime("%Y%m%d-%H%M%S"))
                with open(saved, "w", encoding="utf-8", errors="replace",
                          newline="\n") as f:
                    f.write(text)
        except OSError:
            saved = ""

    return {"ok": True, "summary": "%d 行" % len(out),
            "content": "导出 %d 行（%.1f KB）%s"
                       % (len(out), len(text) / 1024.0,
                          ("\n项目里也留了一份：\n" + saved) if saved else ""),
            "data": {"text": text, "lines": len(out), "bytes": len(text),
                     "saved": saved,
                     # 默认文件名**固定**，不带时间戳。
                     #
                     # 以前是 `logcat-20261021-163818.log`：每导一次就是一个新文件，
                     # 编辑器也就跟着**新开一个标签**，而且从不自动关。导出十几次
                     # 标签栏里就躺着一排 logcat-*.log，看着像"每次导出都打开一堆标签"。
                     # 固定名 → 同目录覆盖 → openInEditor 复用同一个标签。
                     # 需要留多份时，弹窗里改个名就是（时间信息在导出文件的头部里）。
                     "name": "logcat.log"}}


def do_kill_process(args: dict, ctx: dict) -> dict:
    """结束进程（`adb shell kill -9 <pid>`）。"""
    pid = str(args.get("pid") or "").strip()
    if not pid:
        return {"ok": False, "summary": "缺少 pid", "content": "要结束哪个进程？"}
    # 这个值会拼进 shell 命令，格式必须卡死 —— 否则就是一条命令注入
    if not re.match(r"^\d+$", pid):
        return {"ok": False, "summary": "pid 不合法",
                "content": "pid 只能是数字，拿到的是 %r" % pid}

    ok, out, err = _adb([*_pre(args), "shell", "kill -9 %s" % pid], _timeout(args))
    if not ok:
        return {"ok": False, "summary": "结束进程失败",
                "content": ((err or out).strip()[:500]
                            or "kill -9 没成功 —— 普通应用杀不了别的进程，多半是权限不够")}
    return {"ok": True, "summary": "已结束进程 %s" % pid,
            "content": "kill -9 %s 已发出。\n"
                       "应用如果有守护进程或会被系统拉起，可能马上就回来了。" % pid}


def do_force_stop(args: dict, ctx: dict) -> dict:
    """强制停止应用（`adb shell am force-stop <包名>`）。

    原版这个命令最有用的地方：**从进程名推出能用的包名**。
    `com.x.y:remote` 是子进程，直接拿它去 force-stop 是不生效的，得先砍掉
    `:remote`；HAL 服务 / 内核线程则根本不是应用，推不出包名就不该瞎调。
    """
    pkg = str(args.get("package") or "").strip()

    if not pkg:
        name = str(args.get("name") or "").strip()
        pid = str(args.get("pid") or "").strip()
        if not name and pid:
            eng = _get_engine(args)
            name = eng.pid_names.get(pid, "")
        pkg = _logcat.process_package(name)
        if not pkg:
            return {"ok": False, "summary": "推不出包名",
                    "content": "这个进程名不是应用（HAL 服务 / 内核线程 / init 之类），"
                               "force-stop 对它没意义。\n原始名字：%r" % (name or pid)}

    if not re.match(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$", pkg):
        return {"ok": False, "summary": "包名不合法", "content": "拿到的是 %r" % pkg}

    ok, out, err = _adb([*_pre(args), "shell", "am force-stop %s" % pkg], _timeout(args))
    if not ok:
        return {"ok": False, "summary": "强制停止失败",
                "content": (err or out).strip()[:500]}
    return {"ok": True, "summary": "已强制停止 %s" % pkg,
            "content": "am force-stop %s 执行完成。" % pkg}


def _levels_from_threshold(level: str) -> list:
    """`I` → ['I','W','E','F','S']。界面给的是「I+」这种阈值语义。

    原版内部用的是「级别集合」（可多选、可乱选），这里把阈值翻译成集合，
    两种入口都走得通。
    """
    order = _logcat.LEVELS
    lv = (level or "V").upper()
    if lv not in order:
        return list(order)
    return order[order.index(lv):]


def do_logcat(args: dict, ctx: dict) -> dict:
    _use_ctx(ctx)
    try:
        want = max(1, min(int(args.get("lines") or 200), 5000))
    except (TypeError, ValueError):
        want = 200

    pid = str(args.get("pid") or "").strip()
    pkg = str(args.get("package") or "").strip()
    if not pid and pkg:
        pid = _pid_of(pkg, args)

    # ---- 拼命令 ----
    # **缓冲区一定要带 crash**：native 崩溃、tombstone、Fatal signal 全在
    # crash 缓冲里，不带的话这些一条都抓不到（原版默认就是 main,system,crash）。
    buffers = args.get("buffers")
    if buffers is None:
        buffers = _logcat.DEFAULT_BUFFERS

    parts = _logcat.build_logcat_args(
        fmt=str(args.get("format") or "threadtime"),
        buffers=buffers,
        extra=str(args.get("extra") or "").strip())

    # -d：一次性 dump 完退出。要实时流得开长连接，那是另一套（原版 engine 的做法）
    #
    # ---- 下推 `-t`：只让设备吐最近若干行 ----
    # 实测设备侧 `logcat -d -b main,system,crash` 全量是 **101898 行 / 8.1MB**：
    # adb 传输 721ms + 本地 split_lines/parse_line 十万行 385ms ≈ 1.1 秒，
    # 而最后只 `kept[-want:]` 取 200 条 —— 99.8% 是白抓白解析。
    # `-t N` 是 logcat 自己的参数（只输出最近 N 行），实测 `-t 500` 只要 109ms。
    #
    # 但下推不能是唯一路径：过滤条件筛的可能是**很早**的日志（崩溃过几分钟
    # 才来看现场），裁掉就凭空消失了。所以只在「抓回的行数已经贴到 -t 上限、
    # 而命中数还不够 want」时补一次全量 —— 语义仍是「过滤后取最近 want 条」，
    # 那 1.1 秒只在真要老日志时才付。
    #
    # 为什么 -t 给 want*50（下限 2000、上限 20000）而不是 want 本身：
    # 本地还要按级别/tag/正文过滤，2000 行里常常只剩几条；给 50 倍是留够
    # 「同一 tag 夹在一堆无关日志中间」的余量。5000 条以上不下推 —— 那时候
    # 全量的 8MB 本来就要能装下，-t 省不了什么还多一层截断风险。
    extra = str(args.get("extra") or "").strip()
    tail_n = 0
    if want < 5000 and not re.search(r"(?:^|\s)-[tT](?:\s|$)", extra):
        tail_n = min(max(want * 50, 2000), 20000)

    def _dump(limit_n):
        """limit_n=0 表示不下推（全量）。-t 必须排在 filterspec 之前。"""
        c = [*_pre(args), parts[0], "-d"]
        if limit_n:
            c += ["-t", str(limit_n)]
        c += list(parts[1:])
        if pid:
            c += ["--pid", pid]
        return _adb(c, max(_timeout(args), 60))

    # ---- 过滤条件先建好 ----
    # 下面要「边抓边判这一档够不够」，所以 matcher 必须比抓取先就位。
    level = str(args.get("level") or "V").upper()
    levels = args.get("levels")
    if not isinstance(levels, (list, tuple)) or not levels:
        levels = _levels_from_threshold(level)

    tag = str(args.get("tag") or "").strip()
    msg = str(args.get("message") or "").strip()
    excl = str(args.get("exclude") or "").strip()
    show_markers = bool(args.get("show_markers", True))

    m = _logcat.Matcher({
        "levels": levels,
        "tag_include": [tag] if tag else [],
        "msg_include": [msg] if msg else [],
        "msg_exclude": [excl] if excl else [],
        "regex": bool(args.get("regex")),
        "show_markers": show_markers,
    })

    def _flt(ents):
        """按 m 过一遍（marker 行只在 show_markers 时保留）。"""
        hit = []
        for e in ents:
            if e.get("marker"):
                if show_markers:
                    hit.append(e)
                continue
            probe = dict(e, msg=e.get("message", ""))   # Matcher 认 msg 字段
            if m.test(probe, pkg):
                hit.append(e)
        return hit

    # ---- 抓：先 -t 小档，不够再按**命中密度**估一次要多少行 ----
    # 实测设备侧各档很便宜（demo_device_p / 全量 10 万行）：
    #     -t 2000  → 114ms / 2105 行
    #     -t 20000 → 138ms / 20971 行
    #     -t 50000 → 249ms / 52417 行
    #     全量     → 569ms 传输 + 385ms 本地解析 ≈ 1.1s
    # 带 tag / 级别过滤时第一档常常凑不够 want（实测 ActivityManager:E
    # 在 2000 行里只有 47 条），这时**不能直接跳全量**：按第一档的命中
    # 密度反推需要多少行（47/2000 → 要 200 条约 8500 行），补一档就够。
    # 命中 0 条时估不出来（可能 tag 写错了），那种情况才走全量 ——
    # 必须让「设备上确实没有」这个结论有全量做证据。
    lim, tried = tail_n, 0
    kept, entries = [], []
    while True:
        ok, out, err = _dump(lim)
        if not ok:
            return {"ok": False, "summary": "adb logcat 失败",
                    "content": (err or out).strip()[:MAX_TEXT]}
        entries = parse_logcat(out)
        kept = _flt(entries)
        if len(kept) >= want:
            break
        # 没触顶 = 设备本来就没这么多行，再放大拿到的是同一份，别白跑一趟
        if not lim or len(entries) < lim * 0.9:
            break
        tried += 1
        if tried >= 2 or not kept:
            lim = 0                      # 已经补过一档 / 密度为 0：走全量
        else:
            need = int(want * len(entries) / float(len(kept)) * 1.3) + 200
            lim = 0 if need > 50000 else need

    kept = kept[-want:]

    conds = []
    if pkg:
        conds.append(f"包名={pkg}" + (f"(pid {pid})" if pid else "(没找到进程)"))
    if tag:
        conds.append(f"tag~{tag}")
    if msg:
        conds.append(f"正文~{msg}")
    if excl:
        conds.append(f"排除~{excl}")
    if level != "V":
        conds.append(f"级别>={level}")
    if buffers != _logcat.DEFAULT_BUFFERS:
        conds.append("缓冲=" + (",".join(buffers) if isinstance(buffers, (list, tuple))
                                else str(buffers)))
    if m.bad:
        conds.append("无效正则:" + ",".join(m.bad))
    desc = "、".join(conds) or "无过滤"

    if not kept:
        return {"ok": True, "summary": f"没有匹配的日志（{desc}）",
                "content": f"过滤条件：{desc}\n原始 {len(entries)} 条，过滤后 0 条。",
                "data": {"entries": [], "total": len(entries), "filter": desc}}

    lines = []
    for e in kept:
        if e.get("marker"):
            lines.append(e["message"])
            continue
        stamp = (e["date"] + " " + e["time"]).strip()
        lines.append(f"{stamp} {e['level']} {e['tag']}: {e['message']}")

    return {
        "ok": True,
        "summary": f"{len(kept)} 条日志（{desc}）",
        "content": f"过滤条件：{desc}\n原始 {len(entries)} 条 -> 命中 {len(kept)} 条\n\n"
                   + "\n".join(lines)[:MAX_TEXT],
        "data": {"entries": kept, "total": len(entries), "filter": desc},
    }


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
# shell 旁路守卫：手写 uiautomator / input 时拦一次，直接把控件表递出去
# ---------------------------------------------------------------------------
# 为什么需要这道门：`do_ui` / `do_tap` / `do_swipe` 早就把这几件事做对了
# （带中心坐标、按屏幕比例算滑动、dump 失败有明确下一步提示），但它们在
# `_ACTIONS` 里与 `shell` 平级 —— 模型完全可以绕开，去手写：
#
#   adb shell uiautomator dump /sdcard/v61.xml > /dev/null 2>&1
#   adb shell cat /sdcard/v61.xml | tr '>' '>\n' | grep -oE 'bounds="[0-9,\[\]]*"'
#   adb shell input swipe 540 2100 540 900     ← 同一条连发两次，直接滑过目标页
#
# 实测这样一轮 10 条 shell、>30 秒、留下十几个 /sdcard/v61*.xml 垃圾文件，
# 而且坐标要自己从 bounds 里心算。只改工具描述救不了（描述里写了它照样绕），
# 所以必须在运行时拦。
#
# 拦法对齐 `agent_actions._t_run_command` 里已经用熟的那套：**本轮只拦第一次**，
# `ctx["adb_ui_blocked"]` 由本轮共享，下一轮用户再说一句话自动清零 ——
# 既不会永久禁用（真有特殊情况要手写时第二次原样放行），也不会反复骚扰。
# ctx 里没有 key 就说明是界面 EXPOSE 调用或非 agent 上下文，那本来也不该拦。

#: 命中即拦的 shell 片段（正则，匹配的是整条命令文本）
_GUARD_UI_RE = {
    # 拿控件树自己解析
    "ui": re.compile(r"uiautomator\s+(?:dump|events)|window_dump|<hierarchy"
                     r"|bounds\s*=", re.I),
    # 手写触控
    "touch": re.compile(r"\binput\s+(?:tap|swipe|touchscreen|draganddrop|roll)\b"
                        r"|\binput\s+motionevent\b", re.I),
}


def _guard_ui_shell(args: dict, ctx: dict):
    """手写 uiautomator / input 的 shell **第一次**拦下，并直接返回控件表。

    返回 None 表示放行（不匹配、已拦过一次、或不是 agent 上下文）。

    为什么拦截时顺手把 `do_ui` 跑一遍：模型被拦后最需要的就是控件坐标。
    只回一句「请用 ui」它还得再花一轮，等于把一次调用拆成两次；这里直接
    把控件表塞进结果，模型下一句话就能拿着 center 去 tap。
    """
    cmd = str(args.get("command") or "")
    if not cmd:
        # args 透传：把整条命令拼回一串给同一套正则匹配
        cmd = " ".join(str(x) for x in (args.get("args") or []))
    hit = [k for k, rx in _GUARD_UI_RE.items() if rx.search(cmd)]
    if not hit:
        return None
    # 不是 agent 调用的（界面按钮 / EXPOSE）不拦：那边是用户自己点的命令
    if not ctx:
        return None
    if int(ctx.get("adb_ui_blocked") or 0):
        return None                    # 本轮已经拦过一次，第二次真跑
    ctx["adb_ui_blocked"] = 1

    touch_only = hit == ["touch"]
    head = ("这条 shell 没执行：`%s` 是**手写触控 / 控件树解析**，"
            "本工具有专门动作负责同一件事，而且不用自己算坐标。\n"
            % cmd.strip()[:120])
    if touch_only:
        how = ("照着这条调用：`device action=tap x=<center.x> y=<center.y>`"
               "（长按再加 hold=<毫秒>）；翻页 / 滚列表 / 下拉用 "
               "`device action=swipe direction=up`（left/right/up/down 是手指方向，"
               "默认跨屏 60%、400ms，不会一甩到底；只滚某一块区域加 from_x/from_y）。\n"
               "坐标从哪来：`device action=ui`（下面就是现成的）。")
    else:
        how = ("照着这条调用：`device action=ui filter=界面上看得到的那几个字`，"
               "它一条命令就返回 文本 / id / center 坐标 / 可滑动区域，"
               "dump 失败还会告诉你下一步怎么办（不用 `>/dev/null 2>&1` 吞输出）。\n"
               "★ 别自己 cat window_dump.xml 再 grep bounds：同一个界面要连三四次 "
               "adb，中心点还得自己从 bounds 里算，算偏几十像素就点到隔壁。")
    lines = [head, how]
    if not touch_only:
        # 顺手把控件表跑出来：省一轮，也让模型看到「坐标本来就是现成的」
        try:
            # 把 ctx 一起带上：找 adb.exe 要靠工作区里的 local.properties，
            # 只传 action 参数的话守卫内部这一下会退化成「找不到 adb」
            sub = dict(ctx)
            sub.update({k: v for k, v in args.items()
                        if k in ("serial", "filter", "all", "limit", "timeout")})
            ui = do_ui(sub, ctx)
        except Exception as e:         # noqa: BLE001 —— 拦人不能因为拦而生新错
            ui = {"ok": False, "content": "（顺手取控件表失败：%s: %s）"
                                          % (type(e).__name__, e)}
        lines.append("\n---- 当前界面控件表（`device action=ui` 的输出）----")
        lines.append(str(ui.get("content") or "")[:MAX_TEXT])
    lines.append("\n★ 确实必须手写（要管道给别的命令、要 -A/-B 之外的"
                 "特殊处理），**原样再调用一次本工具**，这次会真的执行；"
                 "不要改用别的写法绕过。")
    return {"ok": False,
            "summary": "已拦截：界面控件用 device 的 ui / tap / swipe，别手写 shell",
            "content": "\n".join(lines)[:MAX_TEXT],
            "data": {"blocked": True, "matched": hit}}


# ---------------------------------------------------------------------------
_ACTIONS = {
    # 模型侧入口只剩两个：具名 action（ui/tap/logcat/…）和 `args` 透传。
    # 下面这些 do_* 仍留在这张表里 —— 界面按钮（EXPOSE）和 handoff 采集都还按
    # action 名调它们，只是不再写进 SCHEMA 的 enum；模型再按老名字调会被 run()
    # 挡回去并提示改走 args（enum 只是提示，历史会话里它照样会按旧名调）。
    "adb": do_adb_args,
    "devices": do_devices, "ls": do_ls, "push": do_push, "pull": do_pull,
    "shell": do_shell, "install": do_install, "apks": do_apks,
    "secondary": do_secondary, "secondary_off": do_secondary_off,
    "root": do_root,
    "remount": do_remount, "tcpip": do_tcpip, "logcat": do_logcat,
    # 提权策略与写回（搬自 device-file/ops.js 的 forceRootRemount / writeBuffer）
    "root_remount": do_root_remount, "privilege": do_privilege,
    "push_text": do_push_text,
    # 投屏（搬自 device-file/scrcpy.js）
    "scrcpy": do_scrcpy, "scrcpy_status": do_scrcpy_status,
    "scrcpy_stop": do_scrcpy_stop,
    # 设备端写操作（搬自 device-file/ops.js）
    "stat": do_stat, "mkdir": do_mkdir, "delete": do_delete,
    "rename": do_rename, "chmod": do_chmod,
    # 实时日志（搬自 logcat-filter/engine.js）
    "logcat_start": do_logcat_start, "logcat_stop": do_logcat_stop,
    "logcat_search": do_logcat_search,
    "logcat_poll": do_logcat_poll, "logcat_follow": do_logcat_follow,
    "logcat_filters": do_logcat_filters,
    "logcat_snapshot": do_logcat_snapshot, "logcat_procs": do_logcat_procs,
    "logcat_candidates": do_logcat_candidates,
    # 落盘文件（<工作区>/.ai/temp/logcat/）
    "logcat_data": do_logcat_data, "logcat_data_read": do_logcat_data_read,
    # 缓冲清理与导出（搬自 logcat-filter 的 clear / clearDevice / export）
    "logcat_clear": do_logcat_clear,
    "logcat_clear_device": do_logcat_clear_device,
    "logcat_export": do_logcat_export,
    # 进程操作（搬自 logcat-filter 的 killProcess / forceStopProcess）
    "kill_process": do_kill_process, "force_stop": do_force_stop,
    # 截屏流（<工作区>/.ai/adb_screen/）
    "screen_start": do_screen_start, "screen_stop": do_screen_stop,
    "screen_status": do_screen_status, "screen_shot": do_screen_shot,
    # 界面控件表（uiautomator dump → 中心坐标，点按前取坐标用）
    "ui": do_ui, "tap": do_tap, "swipe": do_swipe,
    "text": do_text, "key": do_key,
    # 操作时间线
    "probe_start": do_probe_start, "probe_stop": do_probe_stop,
    "probe_status": do_probe_status, "timeline": do_timeline,
}

#: 模型能直接用的 action —— 必须与 SCHEMA 的 enum 逐字一致。
#: 两处都写是故意的：enum 只在"模型看得见的说明书"里生效，老会话、被裁过的
#: schema、以及模型照训练记忆写出来的名字都绕得过去，所以执行口还要再拦一道。
_MODEL_ACTIONS = {
    "ui", "tap", "swipe", "text", "key",
    "screen_shot", "screen_start", "screen_stop", "screen_status",
    "logcat_start", "logcat_search",
}
# logcat_stop / timeline 已从模型侧删掉：
#   · 抓一段并搜掉这件事合成 logcat_search（起流 → 等 → 停 → 搜），
#     模型不再需要自己 stop、也不再需要读落盘文件；
#   · 操作时间线改由 handoff 的 capture 承担（它走 probe_* 内部通道），
#     do_timeline 留着给界面和内部调用。

# logcat 系只留起停，其余十个（logcat / poll / filters / snapshot / procs /
# data / data_read / clear / clear_device / export）仍然留在 _ACTIONS 里 ——
# 界面日志面板走 EXPOSE 直连 `_run(args, {})`，绕过白名单，不靠这个名字表。
# 删实现会连带打断面板，所以这里只做「模型侧瘦身」。
#
# install / scrcpy / scrcpy_status / scrcpy_stop 同理已移出白名单：
# 装包走 args=["install","-r","<apk>"]（还能顺手带上 -g / -d），
# 投屏是独立程序、adb 拼不出来 —— 由界面投屏按钮负责。四个实现都还在
# _ACTIONS 与 EXPOSE 里，删了界面就废。

#: 内部调用用的 action（handoff.capture 的采集、日志流引擎的别名）。
#: 其中 probe_* / logcat_follow / logcat_candidates 不进 enum，只是要放行 ——
#: 否则采集链路会走「不支持的操作」那条分支。timeline 已移出 _MODEL_ACTIONS，
#: 这里保留它只为不打断老会话、界面按钮与内部调用。
_INTERNAL_ACTIONS = {"adb", "probe_start", "probe_stop", "probe_status",
                     "timeline", "logcat_follow", "logcat_candidates"}

#: 老名字 → 建议的 args，只在被挡回去时用来举例。
_ARGS_HINT = {
    "devices": ["devices", "-l"],
    "ls": ["shell", "ls", "-l", "/sdcard/"],
    "stat": ["shell", "ls", "-ld", "<路径>"],
    "push": ["push", "<本地路径>", "<设备路径>"],
    "pull": ["pull", "<设备路径>", "<本地路径>"],
    "shell": ["shell", "<命令>"],
    "root": ["root"],
    "remount": ["remount"],
    "tcpip": ["tcpip", "5555"],
    "kill_process": ["shell", "kill", "<pid>"],
    "force_stop": ["shell", "am", "force-stop", "<包名>"],
    "uninstall": ["uninstall", "<包名>"],
    # 已从模型侧删掉的 logcat 同族：能等价换命令的给 args，
    # 换不了的（本地缓冲、导出）指向落盘文件 —— 那条路更准。
    "logcat": ["logcat", "-d", "-t", "200"],
    "logcat_poll": ["logcat", "-d", "-t", "200"],
    "logcat_data": ["logcat", "-d", "-t", "200"],
    "logcat_data_read": ["logcat", "-d", "-t", "200"],
    "logcat_procs": ["shell", "ps", "-A"],
    "logcat_clear_device": ["logcat", "-c"],
    "logcat_filters": ["logcat", "-d", "-t", "200"],
    "logcat_snapshot": ["logcat", "-d", "-t", "200"],
    "logcat_clear": ["logcat", "-d", "-t", "200"],
    "logcat_export": ["logcat", "-d", "-t", "200"],
    # 模型侧移除、但有等价命令的。不给条目会走 fallback 拼 `adb install`（漏 -r）、
    # `adb mkdir`（根本没这个子命令）—— 比不给提示更糟，所以逐个登记。
    "install": ["install", "-r", "<apk 路径>"],
    "mkdir": ["shell", "mkdir", "-p", "<目录>"],
    "rename": ["shell", "mv", "<旧路径>", "<新路径>"],
    "delete": ["shell", "rm", "-rf", "<路径>"],
    "chmod": ["shell", "chmod", "<权限位>", "<路径>"],
    "push_text": ["shell", "printf", "'<文本>'", ">", "<设备文件>"],
}

#: 从模型侧删掉、但**没有**等价 adb 命令的动作 —— 只能回界面用。
#: 单列一张表是为了跟「漏登记」分开：fallback 用 [action] 拼会拼出
#: `adb scrcpy` 这种不存在的子命令，比直说「只能用界面」更误导。
_NO_EQUIV = {"scrcpy", "scrcpy_status", "scrcpy_stop"}


# 除了 devices / root / remount，其余都需要真有设备在线。
# 实时日志的 stop/poll/filters/snapshot 不用 —— 引擎可能已经在跑了，
# 这时候板子掉了也应该能停下来、能看到已有内容。
_NEEDS_DEVICE = {"ls", "push", "pull", "shell", "logcat", "install",
                 "stat", "mkdir", "delete", "rename", "chmod",
                 # tcpip 是给某台设备切网络模式，设备不在线就没意义
                 "tcpip",
                 "logcat_start", "logcat_procs",
                 # 这几个都要真连设备才行；而 clear / export 不用 ——
                 # 引擎可能已经在跑，板子掉了也应该能清、能导出已有内容
                 "logcat_clear_device", "kill_process", "force_stop",
                 # 提权与写回
                 "root_remount", "push_text",
                 # 截屏必须真有设备；stop / status 不用 ——
                 # 板子掉了也应该能停下来、能看到已经存了哪些图
                 "screen_start", "screen_shot",
                # 控件树 / 点按 / 滑屏都只能对真机做
                "ui", "tap", "swipe"}
# probe_start **不在**这里：采不采设备由 sources 决定（`sources=win` 只采
# 电脑前台窗口，不需要任何设备），这一条在 do_probe_start 里自己判。
# probe_stop / probe_status / timeline 也从来不要求设备 —— 板子掉了也得能停、
# 能分析已经采到的数据。
# 注意 scrcpy 故意不在这里：dry_run 只要算一条命令，不需要设备在线。
# 要真投的时候由 do_scrcpy 自己判（并给出「多台设备 / 没设备」的具体说法）。


#: 这些 action **不进时间线**：纯读取、或者日志/截屏/采样自己的控制流。
#: 记进去只会把真正改变了设备状态的那几步埋掉（时间线会被刷成流水账）。
_NOTE_QUIET = {
    "devices", "ls", "stat", "pull",
    "logcat", "logcat_start", "logcat_stop", "logcat_search",
    "logcat_poll", "logcat_follow",
    "logcat_filters", "logcat_snapshot", "logcat_procs", "logcat_candidates",
    "logcat_data", "logcat_data_read", "logcat_export",
    "screen_start", "screen_stop", "screen_status", "screen_shot",
    "scrcpy", "scrcpy_status", "scrcpy_stop",
    "probe_start", "probe_stop", "probe_status", "timeline",
}

#: 每个 action 记哪几个参数（按顺序拼成一句）。没列到的用默认那组。
_NOTE_FIELDS = {
    "shell": ("command",),
    "push": ("local", "remote"),
    "install": ("local",),
    "delete": ("remote",),
    "mkdir": ("remote",),
    "rename": ("remote", "to"),
    "chmod": ("mode", "remote"),
    "push_text": ("remote",),
    "kill_process": ("package", "pid"),
    "force_stop": ("package",),
    "tcpip": ("port",),
    # 界面动作：坐标 / 方向必须记下来。以前落到默认那组
    # （command/remote/local/package），tap 记成光秃秃一个 "tap 540,1600" 里的
    # 坐标算走运、ui 记成 "ui"（连 filter 都没了）—— 事后根本对不回
    # 「我点的是哪个控件」。而验收功能时最需要的恰恰是这个。
    "ui": ("filter",),
    "tap": ("x", "y", "hold"),
    "swipe": ("direction", "span", "from_x", "from_y"),
    "screen_shot": (),
    "logcat_start": (),
    "logcat_stop": (),
    # 参数形状对齐 search_text：pattern 是搜什么，path 是搜哪儿。
    "logcat_search": ("pattern", "path"),
}

#: 这些 action **不进动作表**（见 _timeline.note_act）：纯读取，或者
#: 采样/投屏自己的控制流。记进去只会把真正那几下埋掉。
#: 注意和 `_NOTE_QUIET` 不是一回事：那个是「probe 时间线不收」，
#: 而 probe 时间线**本来就只在采集时存在**；动作表是常驻的，
#: 所以 logcat_start / logcat_stop 这类在 probe 里算噪音的，
#: 在动作表里恰恰是最关键的锚点。
_ACT_SKIP = {
    "devices", "ls", "stat", "pull",
    "logcat", "logcat_poll", "logcat_follow", "logcat_filters",
    "logcat_snapshot", "logcat_procs", "logcat_candidates",
    "logcat_data", "logcat_data_read", "logcat_export",
    "logcat_clear", "logcat_clear_device",
    "screen_start", "screen_stop", "screen_status", "screen_shot",
    "scrcpy", "scrcpy_status", "scrcpy_stop",
    # 设备页面的**每 1~2 秒轮询**一次。实测一条 30 秒的日志流里它占了
    # 40 多条，把真正那三下（swipe / tap / ui）淹没了 —— 动作表的用处
    # 恰恰是稀疏，轮询进来就退化成流水账。probe_status / probe_records
    # 同理（看采集状态，不是动作）。
    "probe_status", "probe_records", "timeline",
}


def _sync_act_clock(args: dict) -> int:
    """量一次「设备时钟 - 主机时钟」并交给动作表（起日志流时调一次）。

    为什么非要量：动作表记的是**我们这边的时刻**（主机），而 logcat 的
    时间戳是**设备时钟**。差几十毫秒无所谓，差几秒就会把「点了之后设备
    打了什么日志」整段对错位置 —— 而验收功能全靠这个对应关系。
    量不到（老设备只有秒 / 离线）就记 0：不阻塞，只是对位精度差一点。
    """
    off = 0
    try:
        ok, out, _ = _adb([*_pre(args), "shell", "date +%s%3N"], 8)
    except Exception:          # noqa: BLE001 —— 量不到时钟不该影响起流
        ok, out = False, ""
    if ok:
        txt = (out or "").strip()
        try:
            v = int(txt.split()[-1])
            if len(txt) <= 10:          # 老设备不支持 %3N，只有秒
                v *= 1000
            off = int(v - time.time() * 1000)
        except (ValueError, IndexError):
            off = 0
    try:
        _timeline.set_clock(str((args or {}).get("serial") or ""), off)
    except Exception:          # noqa: BLE001
        pass
    return off


def _act_since_start() -> int:
    """动作表里「本条日志流」的起点（主机毫秒）。没有 start 记录就是 0。"""
    try:
        rows = _timeline.acts(0)
    except Exception:          # noqa: BLE001
        return 0
    for r in reversed(rows):
        if r.get("a") == "logcat_start":
            return int(r.get("h") or 0)
    return 0


def _act_block(eng=None, since_host_ms: int = 0) -> str:
    """把「本条日志流内的动作」+ 落盘日志路径 + 验收口径拼成一段。

    贴在 logcat_stop 的返回里，解决一个反复踩的坑：日志有了、动作也做了，
    但两边对不上号 —— 只能退回去看截图判断功能有没有生效。而截图看的
    只是**渲染结果**：按钮变色了、toast 弹出来了，都不等于逻辑走对了
    （回调没触发 / 状态没落库 / 参数传错，画面上往往一模一样）。
    """
    try:
        since = int(since_host_ms or _act_since_start())
    except (TypeError, ValueError):
        since = 0
    try:
        body = _timeline.format_acts(since, limit=40,
                                     title="本条日志流内的动作（设备时钟）")
    except Exception:          # noqa: BLE001 —— 拼不出来就当没有
        return ""
    if not body:
        return ""
    path = ""
    try:
        d = eng.sink.data_dir() if eng is not None else ""
        if d:
            path = os.path.join(d, LOGCAT_FILES[0])
    except Exception:          # noqa: BLE001
        path = ""
    parts = [body]
    if path:
        parts.append("  落盘日志：%s" % path)
    else:
        # sink 是空的（`data_dir()` 返回 ""）。这里不能只把路径那行静默省掉 ——
        # 模型会以为「日志没落盘」而不去查，实际上它这次起流压根没写文件。
        # 但要分清**两种空**，否则会把内部 bug 说成环境问题：
        #   · _WORKSPACE 也是空的 → 真的没打开工作区，让用户开一个就好
        #   · _WORKSPACE 有值      → 工作区在，是引擎没拿到（_get_engine 的兜底
        #     失效时才可能走到这里），说出来，别再让人去"打开工作区"
        if str(_WORKSPACE["path"] or "").strip():
            parts.append("  ⚠ 这次**没有落盘**：工作区是 %s，但日志引擎没拿到它"
                         "（内部参数没传进去）。请把这条返回原样报给开发者，"
                         "别当成「没打开工作区」。"
                         % _WORKSPACE["path"])
        else:
            parts.append("  ⚠ 这次**没有落盘**：没有工作区，落盘目录取不到。"
                         "要事后能查，请先打开一个工作区再 logcat_start；"
                         "临时也能用 action=logcat（只回最近的、不落盘）。")
    parts.append("  ★ 功能有没有生效，看这份日志里**对应时刻**的打印"
                 "（tag + 时间 + 原文），并与动作逐条对应；"
                 "截图只是渲染结果，逻辑对不对它看不出来 ——"
                 "只在渲染类问题（花屏 / 位置 / 颜色）或日志确实没有任何信号时才截图兜底。")
    return "\n\n" + "\n".join(parts)


def _act_text(action: str, args: dict, ok: bool) -> str:
    """动作表的一句话描述：`tap x=540 y=1600`、`shell uiautomator dump ...`。"""
    keys = _NOTE_FIELDS.get(action) or ("command", "remote", "local", "package")
    parts = []
    for k in keys:
        v = str(args.get(k) or "").strip()
        if not v:
            continue
        parts.append(v if k == "command" else "%s=%s" % (k, v))
    text = (action + (" " + " ".join(parts) if parts else "")).replace("\n", " ")
    return text[:240] + ("" if ok else "（失败）")


def _note_adb(action: str, args: dict, ok: bool, host_ms: int, ai: bool,
              ctx=None) -> None:
    """把这次 adb 动作记进**两处**：常驻动作表 + probe 时间线（若在采）。

    记的是「谁在什么时候动了设备」，不是 adb 的输出 —— 输出在 logcat 和
    工具结果里都有，时间线要的只是那条因果链上的动作点。

    `ai` 区分是谁点的：工具调用（ctx 里带会话/工作区）标 `[ai]`，
    设备页面上点出来的标 `[ui]`。两类动作混在一起会让人误判因果。

    **动作表那条是无条件的**：以前只写 probe，而 probe 只在用户明确
    「采集一段时间」时才在，AI 自己 tap 三五下验收功能时压根没有 ——
    于是 logcat 里那一段永远反查不出是谁触发的，只能退回去看截图，
    而截图判断「功能有没有生效」本来就不准（渲染对 ≠ 逻辑对）。
    """
    text = _act_text(action, args, ok)
    if action not in _ACT_SKIP:
        try:
            _timeline.note_act(action, ("[ai] " if ai else "[ui] ") + text,
                               host_ms)
        except Exception:      # noqa: BLE001 —— 记动作表失败绝不能影响 adb
            pass
    if action in _NOTE_QUIET:
        return
    try:
        _timeline.note(text, "ai" if ai else "ui", host_ms)
    except Exception:          # noqa: BLE001 —— 记时间线失败绝不能影响 adb 本身
        pass


def _logcat_tail_note(res: dict) -> dict:
    """一次性 logcat 的返回尾巴补一条事实：这次的现场已经整段落在盘上。

    这个动作只回最近 N 行，而排查要的往往是「那几秒的全部行」；文件本来就在，
    说一句就不用再抓一遍（再抓一遍还会因为缓冲滚动拿不到原来那段）。
    只认**流正在跑**时的 current.log —— 没起流时那个文件是上次留下的旧内容，
    拿它当「本次现场」会指向完全错误的结论。
    """
    if not isinstance(res, dict) or not res.get("ok"):
        return res
    try:
        eng = _ENGINE["ai"]
    except Exception:          # noqa: BLE001
        return res
    if eng is None or not eng.running():
        return res
    path = str(getattr(getattr(eng, "sink", None), "log_file", "") or "")
    if not path or not os.path.exists(path):
        return res
    try:
        size = os.path.getsize(path)
    except OSError:
        return res
    res = dict(res)
    res["content"] = (str(res.get("content") or "")
                      + "\n\n（这条动作只回最近几条。**完整现场**已落盘在 %s（%s），"
                        "要某几秒的全部行就直接 search_text / read_file 读它，"
                        "不要再 logcat 一遍。）"
                      % (path, ("%.1f MB" % (size / 1048576.0)) if size > 1048576
                         else ("%.0f KB" % (size / 1024.0))))
    return res


def sweep(payload: dict = None) -> dict:
    """阶段收口：AI 起的实时日志流还开着就停掉，并交代落盘在哪。

    为什么必须有这一下：「logcat_start 之后记得 stop」是**模型的责任**，而它会
    忘 —— 实测一条流挂了 8 分钟没人收，日志刷到 4 万行还在涨，后面的截图 / ui
    全落在了错误的前提上。把收口挂在阶段边界（内核交棒时调），这件事就不再需要
    模型记得。

    只停 AI 自己起的那条（`ai` 槽）：面板那条（`panel` 槽）用户还在看，
    顺手停掉等于把人家的排查现场掐了。
    """
    try:
        eng = _ENGINE["ai"]
    except Exception:          # noqa: BLE001
        eng = None
    # 没建过引擎 = 这一轮压根没抓过日志。不为了「问一句」去构造 Runner
    # （那会去找 adb.exe，可能白付一次磁盘扫描）。
    if eng is None:
        return {"ok": True, "stopped": False, "lines": 0, "bytes": 0, "path": ""}
    try:
        running = eng.running()
    except Exception:          # noqa: BLE001
        running = False
    if not running:
        return {"ok": True, "stopped": False, "lines": 0, "bytes": 0, "path": ""}
    if (getattr(eng, "origin", "") or "") == "panel":
        return {"ok": True, "stopped": False, "skipped": "panel",
                "lines": 0, "bytes": 0, "path": ""}
    path = str(getattr(getattr(eng, "sink", None), "log_file", "") or "")
    try:
        lines = int(getattr(eng.sink, "received", 0) or 0)
    except Exception:          # noqa: BLE001
        lines = 0
    try:
        do_logcat_stop(dict(payload or {}), {})
    except Exception as e:     # noqa: BLE001 —— 收口失败不该让交棒失败
        return {"ok": False, "stopped": False, "error": "%s: %s"
                % (type(e).__name__, e), "lines": lines, "path": path}
    try:
        size = os.path.getsize(path) if (path and os.path.exists(path)) else 0
    except OSError:
        size = 0
    return {"ok": True, "stopped": True, "lines": lines,
            "bytes": size, "path": path}


def _run(args: dict, ctx: dict, from_model: bool = False) -> dict:
    """执行一个 action。

    `from_model` 只由 `run()` 传 True（模型入口）；界面 `_expose_action` 与
    内部调用都用默认 False。来源必须靠显式参数：下面 `ctx = ctx or {}` 之后
    再判 `ctx is not None` 恒为真，界面传的 `{}` 会被当成模型调用挡掉
    （实测 devices / ls 全空，日志面板"没有设备"）。
    """
    args = args or {}
    ctx = ctx or {}
    # 工作区可能从两处来：工具调用的 ctx，或 HTTP payload 里的 workspace
    # （找 adb.exe 时要在工作区的 local.properties 里读 sdk.dir）
    _use_ctx(ctx)
    _use_ctx(args)
    # 停止位交给 runner：_adb 打出去的每条命令都从它身上取 should_cancel，
    # 点了停止才能从 15~30 秒的阻塞调用里退出来（见 _shared/adb.exec_capture）。
    _runner().stop = ctx.get("should_cancel")

    action = str(args.get("action") or "").strip().lower()
    # 没给 action、只给了 args → 原样透传一条 adb 命令。
    # "args" 不在 enum 里，但模型看「用 args 原样透传」这句会把 action 填成
    # "args"（实测就报出「args 不在模型侧 action 里」）。这明显是想透传，
    # 认下来比挡回去省一轮；真把子命令写错由 do_adb_args 报 adb 自己的错。
    if action in ("", "args") and args.get("args"):
        action = "adb"
    if not action:
        return {
            "ok": False,
            "summary": "要么给 action，要么给 args",
            "content": (
                "看控件 / 点按 / 划屏 / 截屏用 device 的 "
                "action=ui / tap / swipe / screenshot；\n"
                "日志用本工具的 action=logcat_start / logcat_search；\n"
                "装包和其余 adb 子命令用 args 原样透传，例如 [\"install\",\"-r\",\"a.apk\"]、"
                "[\"devices\",\"-l\"]、[\"shell\",\"getprop\",\"ro.product.model\"]。"),
        }

    # 老名字（devices / push / shell …）已经收进 args 透传。从 enum 里删掉它们
    # 只够挡住"照着 schema 填"的调用 —— 历史会话和训练记忆里这些名字还会冒出来，
    # 所以执行口再拦一道，并**顺手给出等价的 args**：只回一句「不支持」等于让
    # 模型下一轮自己猜命令长什么样。界面 / 内部调用 from_model=False，一律放行。
    if from_model and action not in _MODEL_ACTIONS and action not in _INTERNAL_ACTIONS:
        if action in _NO_EQUIV:
            return {
                "ok": False,
                "summary": f"{action} 只能用界面",
                "content": (
                    "投屏（scrcpy）是独立程序，不是 adb 子命令，args 透传也拼不出来。\n"
                    "要让用户投屏就直说「请点右上角投屏按钮」；"
                    "自己看画面用 screen_shot（静态）或 screen_start（每秒一张）。"),
            }
        hint = _ARGS_HINT.get(action)
        if hint is None:
            return {
                "ok": False,
                "summary": f"{action} 不在模型侧 action 里，也没有登记等价命令",
                "content": (
                    "别猜命令长相。能用的只有 ui / tap / swipe / screen_shot / "
                    "screen_start / screen_stop / screen_status / logcat_start / "
                    "logcat_search；其余 adb 子命令用 args 原样透传，按 `adb --help` 自己拼。"),
            }
        return {
            "ok": False,
            "summary": f"{action} 不再是 action，改用 args 透传",
            "content": (
                "adb 子命令不再单独包一层 action —— 这条等价于：\n"
                "  args=[%s]\n"
                "看控件 / 点按 / 划屏仍用 action=ui / tap / swipe，"
                "截屏用 screen_shot，日志用 logcat_start / logcat_search。"
                % ", ".join('"%s"' % x for x in hint)),
        }

    fn = _ACTIONS.get(action)
    if fn is None:
        return {"ok": False, "summary": f"不支持的操作：{action}",
                "content": f"action 只能是：{'、'.join(sorted(_MODEL_ACTIONS))}"}

    # 纯参数校验排在设备检查**前面**：不然「删根目录」「权限位写错」
    # 这类错误会被「没有可用设备」挡住，提示驴唇不对马嘴。
    why = _precheck(action, args)
    if why:
        return {"ok": False, "summary": why, "content": why}

    if action in _NEEDS_DEVICE:
        # 点按 / 滑动在常驻连接活着时跳过设备探测：`adb devices` 要新起一个
        # adb.exe（实测 29ms），比一次 socket 注入贵两个数量级，而连接活着
        # 本身就证明设备在线。真断了也跑不掉 —— socket 写失败会往下回落，
        # 回落里第一条 adb 命令就会把真实原因报回来。
        if not (action in ("tap", "swipe") and _scr_live(args)):
            ok, why = _require_device(args)
            if not ok:
                return {"ok": False, "summary": "没有可用设备", "content": why}

    # shell 是一条完全敞开的旁路：在这里手写 uiautomator / input 时，
    # 拼错没人拦、失败还能 grep 空输出糊过去，所以必须单独上一道门。
    # args 透传也是同一条旁路（`args=["shell","input","tap",...]`），一起过闸。
    if action in ("shell", "adb"):
        blocked = _guard_ui_shell(args, ctx)
        if blocked is not None:
            return blocked

    # t0 是**发起**时刻：动作引起的反应（界面变化 / 日志）都在它之后，
    # 用结束时刻打点会让后面几百毫秒的因果链整体错位。
    t0 = time.time()
    try:
        res = fn(args, ctx or {})
    except Exception as e:
        res = {"ok": False, "summary": f"{type(e).__name__}: {e}",
               "content": f"ADB 操作出错：{type(e).__name__}: {e}"}
    _note_adb(action, args, bool(res.get("ok")), int(t0 * 1000),
              ai=bool(ctx), ctx=ctx)
    if action == "logcat":
        res = _logcat_tail_note(res)
    return res


def _precheck(action: str, args: dict) -> str:
    """连 adb **之前**就能判断出来的错误：缺参数、格式不对、危险操作。

    返回空串表示没问题。这些必须先拦 —— 尤其 `delete /`，
    要是被后面的设备检查挡住，这道闸就等于不存在。
    """
    missing = _missing_args(action, args)
    if missing:
        return "%s 缺少参数：%s" % (action, missing)

    def norm(key):
        return device.normalize_posix(str(args.get(key) or ""))

    if action == "chmod":
        mode = str(args.get("mode") or "").strip()
        if not re.match(r"^[0-7]{3,4}$", mode):
            return "mode 只能是三位或四位八进制，比如 755"

    if action == "delete":
        p = norm("remote")
        if p in ("", "/"):
            return "/ 不能删"
        if p == "/sdcard" or p == "/storage/emulated":
            return "拒绝删除 %s（整个存储根）" % p

    if action == "rename":
        a, b = norm("remote"), norm("to")
        if not a or not b:
            return "rename 需要 remote 和 to"
        if a == b:
            return "原路径和目标一样，不用改"

    if action in ("mkdir", "stat") and not norm("remote"):
        return "%s 的 remote 不能为空" % action

    return ""


def _missing_args(action: str, args: dict) -> str:
    need = {
        "push": ("local", "remote"),
        "pull": ("remote", "local"),
        "shell": ("command",),
        "install": ("local",),
        "stat": ("remote",),
        "mkdir": ("remote",),
        "delete": ("remote",),
        "rename": ("remote", "to"),
        "chmod": ("remote", "mode"),
    }.get(action)
    if not need:
        return ""
    lack = [k for k in need if not str(args.get(k) or "").strip()]
    return "、".join(lack) if lack else ""


def run(args: dict, ctx: dict) -> dict:
    return _run(args, ctx, from_model=True)


def devices(payload: dict) -> dict:
    """HTTP 入口：列设备。"""
    args = dict(payload or {})
    args["action"] = "devices"
    r = _run(args, {})
    return {"ok": r.get("ok"), "summary": r.get("summary", ""),
            "devices": (r.get("data") or {}).get("devices", [])}


def parse_ls(text: str, remote: str = "") -> list:
    """解析 `ls -la` 的输出（搬自 device-file/parser.js 的 parseLs）。

    比原来多出来的字段：权限位 mode、属主、属组、mtime、硬链接数、链接目标。
    大小支持千分位逗号，类型位支持 `?`，权限尾部支持 `.`/`+`/`@`（SELinux/ACL）。
    """
    out = device.parse_ls(text, remote)
    for e in out:
        e["link"] = e.get("linkTarget") or ""      # 兼容界面原来的字段名
    return sorted(out, key=lambda x: (not x["isDir"], x["name"].lower()))


def ls(payload: dict) -> dict:
    """HTTP 入口：列设备目录。"""
    args = dict(payload or {})
    remote = str(args.get("remote") or "/").strip() or "/"
    args["action"] = "ls"
    args["remote"] = remote

    ok, why = _require_device(args)
    if not ok:
        return {"ok": False, "error": why, "path": remote, "entries": []}

    r = _run(args, {})
    if not r.get("ok"):
        return {"ok": False, "error": r.get("content") or r.get("summary"),
                "path": remote, "entries": []}

    raw = (r.get("data") or {}).get("raw") or ""
    return {"ok": True, "path": remote, "entries": parse_ls(raw)}


def _human_size(n) -> str:
    v = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if v < 1024 or unit == "GB":
            return ("%d %s" % (v, unit)) if unit == "B" else ("%.1f %s" % (v, unit))
        v /= 1024
    return "%.1f GB" % v


def _stat_one(remote: str, args: dict) -> dict:
    """看设备上一个路径的属性（不拉内容）。

    `ls -lad` 只出一行，比 cat 便宜几个数量级。**必须先问大小再决定拉不拉** ——
    原来的写法是先 cat 整个文件、读进内存之后才按 max_bytes 截断，
    等于要拉 500MB 才能知道它超限了（内存直接爆）。原版 devicefs 就是先 stat 的。

    链接会额外用 `readlink -f` 解析一次目标，好让上层知道它到底指向目录还是文件
    （`/system/bin/sh` 这类全是链接，不解析就没法展开）。
    """
    ok, out, err = _adb([*_pre(args), "shell",
                         "ls -lad " + adb.shell_quote(remote)], _timeout(args))
    if not ok:
        text = (err or "") + "\n" + (out or "")
        code = device.classify_adb_error(text)
        if code == "notfound":
            return {"ok": False, "missing": True, "error": "路径不存在：%s" % remote}
        return {"ok": False, "error": (err or out).strip()[:200] or "读取属性失败"}

    entry = None
    for line in out.splitlines():
        entry = device.parse_ls_line(line.rstrip())
        if entry:
            break
    if not entry:
        return {"ok": False, "error": "解析不了 ls 输出"}

    entry["path"] = device.normalize_posix(remote)

    if entry["isLink"] and entry["linkTarget"]:
        # 解析链接指向哪儿；失败就当它不是目录（宁可不展开，也别点进去报错）
        r = _adb([*_pre(args), "shell",
                  "readlink -f " + adb.shell_quote(remote)], _timeout(args))
        target = ""
        if r[0]:
            target = (r[1] or "").strip().splitlines()[0:1]
            target = target[0] if target else ""
        if target:
            st = _adb([*_pre(args), "shell",
                       "ls -lad " + adb.shell_quote(target)], _timeout(args))
            if st[0]:
                for line in st[1].splitlines():
                    e2 = device.parse_ls_line(line.rstrip())
                    if e2:
                        entry["targetIsDir"] = e2["isDir"]
                        break
        entry.setdefault("targetIsDir", False)

    return {"ok": True, **entry}


def pull_text(payload: dict) -> dict:
    """HTTP 入口：把设备上的小文本读进内存（给编辑器打开用）。

    两道闸：先 `ls -lad` 问大小，超限直接拒绝；真拉的时候再用 `head -c` 兜住上界，
    避免 stat 和读取之间文件被写大。
    """
    args = dict(payload or {})
    _use_ctx(args)
    remote = str(args.get("remote") or "").strip()
    if not remote:
        return {"ok": False, "error": "缺少 remote"}

    try:
        limit = max(1024, min(int(args.get("max_bytes") or 512 * 1024), 4 * 1024 * 1024))
    except (TypeError, ValueError):
        limit = 512 * 1024

    ok, why = _require_device(args)
    if not ok:
        return {"ok": False, "error": why}

    # 第一道闸：先问大小
    st = _stat_one(remote, args)
    if st.get("ok"):
        if st["isDir"]:
            return {"ok": False, "error": "这是个目录，没法按文本打开"}
        if st["size"] > limit:
            return {"ok": False,
                    "error": "文件 %s 超过上限 %s，不拉取（需要的话调大 max_bytes）"
                             % (_human_size(st["size"]), _human_size(limit))}

    # 第二道闸：head -c 兜底。toybox 支持，老设备没有就退回 cat
    quoted = adb.shell_quote(remote)
    code, out, err = _adb(
        [*_pre(args), "shell", "head -c %d %s" % (limit, quoted)],
        max(_timeout(args), 30))
    if not code:
        code, out, err = _adb([*_pre(args), "shell", "cat " + quoted],
                              max(_timeout(args), 30))
    if not code:
        return {"ok": False, "error": (err or out).strip()[:300] or "读取失败"}

    text = out if isinstance(out, str) else _decode(out)
    truncated = False
    if len(text) > limit:
        text = text[:limit]
        truncated = True

    if "\x00" in text[:4096]:
        return {"ok": False, "error": "看起来是二进制文件，没法在编辑器里打开"}

    return {"ok": True, "remote": remote, "truncated": truncated,
            "size": (st.get("size") if st.get("ok") else None),
            "text": text.replace("\r\n", "\n").replace("\r", "\n")}


def _expose_action(action: str):
    """把某个 action 包成 HTTP 入口，省得五个写操作各抄一遍。"""
    def fn(payload: dict) -> dict:
        args = dict(payload or {})
        args["action"] = action
        r = _run(args, {})
        out = {"ok": r.get("ok"), "summary": r.get("summary", ""),
               "content": r.get("content", "")}
        if r.get("data") is not None:
            out["data"] = r["data"]
        return out
    fn.__name__ = action
    fn.__doc__ = "HTTP 入口：%s" % action
    return fn


# 传文件：给界面直接调用
push = _expose_action("push")
pull = _expose_action("pull")

# 装包：右键设备 →「安装 APK…」（apks 只读本地目录，不碰设备）
install = _expose_action("install")
apks = _expose_action("apks")

# 副屏：右键设备 →「副屏（spacedesk）…」/「断开副屏」
secondary = _expose_action("secondary")
secondary_off = _expose_action("secondary_off")

# 提权
root = _expose_action("root")
remount = _expose_action("remount")

# 无线调试（端口固定 5555）
tcpip = _expose_action("tcpip")

# 设备端写操作：给界面直接调用
stat = _expose_action("stat")
mkdir = _expose_action("mkdir")
delete = _expose_action("delete")
rename = _expose_action("rename")
chmod = _expose_action("chmod")

# 实时日志：给界面直接调用
logcat_start = _expose_action("logcat_start")
logcat_stop = _expose_action("logcat_stop")
logcat_poll = _expose_action("logcat_poll")
logcat_follow = _expose_action("logcat_follow")
logcat_filters = _expose_action("logcat_filters")
logcat_snapshot = _expose_action("logcat_snapshot")
logcat_candidates = _expose_action("logcat_candidates")

# 操作时间线（界面上的「结束采集」按钮）
probe_status = _expose_action("probe_status")
probe_stop = _expose_action("probe_stop")
logcat_data = _expose_action("logcat_data")
logcat_data_read = _expose_action("logcat_data_read")
logcat_procs = _expose_action("logcat_procs")
logcat_clear = _expose_action("logcat_clear")
logcat_clear_device = _expose_action("logcat_clear_device")
logcat_export = _expose_action("logcat_export")

# 进程操作
kill_process = _expose_action("kill_process")
force_stop = _expose_action("force_stop")

# 提权与写回
push_text = _expose_action("push_text")
root_remount = _expose_action("root_remount")
privilege = _expose_action("privilege")

# 投屏
scrcpy = _expose_action("scrcpy")
scrcpy_status = _expose_action("scrcpy_status")
scrcpy_stop = _expose_action("scrcpy_stop")


def logcat(payload: dict) -> dict:
    """HTTP 入口：抓日志（界面可直接传过滤条件）。"""
    args = dict(payload or {})
    args["action"] = "logcat"
    r = _run(args, {})
    return {"ok": r.get("ok"), "summary": r.get("summary", ""),
            "content": r.get("content", ""),
            "entries": (r.get("data") or {}).get("entries", [])}
