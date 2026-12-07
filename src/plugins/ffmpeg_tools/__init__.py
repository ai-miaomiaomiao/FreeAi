"""音视频处理插件（`ffmpeg`）：一个参数，参数原样透传。

## 为什么只有一个参数

工程里躺着 `ffmpeg/bin`（ffmpeg / ffplay / ffprobe，各 200MB 级），但 PATH 里
没有，`src/` 全树对它零引用 —— 模型只知道"好像有个 ffmpeg"，既不知道路径、
也拿不到一个稳定的调用面，最后只能拼 `run_command` 跑剪映安装目录下的 exe
（gp 会话里实测 40 次，一次都没走本插件）。

所以本插件只解决**两件**事：

  ① **二进制在哪** —— `ROOT/ffmpeg/bin`（配置可覆盖），返回里带 `source`，
     一眼看出这次跑的是哪一份；
  ② **参数面** —— `args` 一个字段，整条 ffmpeg 命令行原样透传（`-f` /
     `-filter_complex` / `-map` / `-metadata` / 滤镜链的 `;` 什么都行），
     插件不认白名单、不改写、不补参数。

早先版本有 action / path / output / ar / ac / in_fmt / in_args / af / ss / t …
十几个参数，工具面描述 1474 字符。那套东西的每个分支都要重新解释一遍
ffmpeg 自己的语义（裸 PCM 必须 `-f s16le -ar 8000 -ac 1`、`-ar` 放 `-i` 前还是
后、给了编码器要不要补默认……），结果既挡了刁钻用法，又让模型在"填充哪个
字段"上猜错。**ffmpeg 的参数空间不该由本插件重新实现一遍**。

## 边界

- 命令是 list 传参 + `shell=False`；`; | &` 只是 ffmpeg 自己的 filtergraph
  语法，不构成命令注入 —— 这正是要放开的东西。
- 强制加 `-nostdin`（服务进程的 stdin 不是终端，ffmpeg 等输入会挂到超时）。
  除它以外不追加任何参数，包括 `-hide_banner` / `-y`。
- 超时固定 `DEF_TIMEOUT`（900 秒），不开放给模型调 —— 逐个给可调参数又会
  长出第二套"参数怎么传"的说明书。
- **不做 fs_roots 校验**：参数全自由后无从判定哪个 token 是输出路径（路径
  可能夹在任何位置、也可能由 `-filter_complex` 里的表达式决定）。这是
  放开参数面的**代价**，不是遗漏 —— 要守路径就得回到"插件自己拼参数"那条
  老路上去。写到这里是为了让后来人知道它是选择。
- **不碰 CVSD 解码**：`gp` 的 `adbpush/wavify.py` 自己实现了标准 CVSD 解码，
  那是链路 dump 的专用格式，ffmpeg 不认识。分工是「wavify 出可听的 wav →
  本插件做转换 / 电平统计」。
"""

from __future__ import annotations
import platform_compat as _plat

import json
import os
import shlex
import shutil

from .._shared.proc import NO_WINDOW, run_stoppable

NAME = "ffmpeg_tools"
DESCRIPTION = "音视频处理（调用工程自带的 ffmpeg，参数原样透传）"

#: 本文件在 `<根>/src/plugins/ffmpeg_tools/` 下，往上四层是工程根（= web/）。
#: 自己算而不 import 上层：这一层要能被单独 import 起来测。
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))

#: 工程自带的那份所在（相对 ROOT）
DEFAULT_DIR = os.path.join("ffmpeg", "bin")

#: Windows 上"真的能执行"的扩展名。照抄 `agent_rg.py` 的判据 —— 那边踩过
#: 「同目录放了 Linux 版二进制，isfile 判断挑中它，Popen 一辈子起不来」。
WIN_EXE = (".exe", ".bat", ".cmd", ".com")

#: 每个可执行文件在安装目录里的候选名
BIN_NAMES = {
    "ffmpeg": ("ffmpeg.exe", "ffmpeg"),
    "ffprobe": ("ffprobe.exe", "ffprobe"),
}

#: 命令超时（秒）。转码大文件本来就要几分钟，给得比一般工具宽。
DEF_TIMEOUT = 900

#: 回给模型的 stderr 最多留多少字符（ffmpeg 的日志动辄上千行，全给等于烧上下文）
ERR_TAIL = 4000


class _Bad(Exception):
    """参数不合法（直接回给模型，不是内部错误）。"""


# ---- 中文原文（原 SCHEMA 描述，改英文前留档）----
# SCHEMA = {
#     "type": "function",
#     "function": {
#         "name": "ffmpeg",
#         "description": (
#             "调用工程自带的 ffmpeg。`args` 原样透传：把整条命令行去掉 `ffmpeg` "
#             "本身，按顺序写进去，插件不改写、不加白名单。裸流必须自己给 "
#             "-f/-ar/-ac 且写在 -i 之前，否则报 Invalid data found。"
#             "也能转图片格式 / 缩放 / 抽帧。速查见 md/ffmpeg速查.md。"
#         ),
#         "parameters": {
#             "type": "object",
#             "properties": {
#                 "args": {
#                     "type": "array",
#                     "items": {"type": "string"},
#                     "description": (
#                         "**必传**。ffmpeg 的参数，按命令行顺序原样给（不含 "
#                         "`ffmpeg` 本身）。如 "
#                         "[\"-i\",\"a.wav\",\"-c:a\",\"libopus\",\"b.opus\"]、"
#                         "[\"-i\",\"in.pcm\",\"-f\",\"s16le\",\"-ar\",\"8000\","
#                         "\"-ac\",\"1\",\"-af\",\"astats,ebur128\","
#                         "\"-f\",\"null\",\"-\"]。"
#                     ),
#                 },
#             },
#             "required": ["args"],
#         },
#     },
# }

SCHEMA = {
    "type": "function",
    "function": {
        "name": "ffmpeg",
        "description": (
            "Call the project's bundled ffmpeg. `args` passes through verbatim: the whole command line "
            "minus `ffmpeg` itself, in order; the plugin rewrites nothing and applies no whitelist. A raw "
            "stream must give -f/-ar/-ac itself and they must come before -i, otherwise it reports "
            "Invalid data found. It also converts image formats / scales / extracts frames. Quick "
            "reference: md/ffmpeg速查.md."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "ffmpeg arguments in command-line order, verbatim (without "
                        "`ffmpeg` itself). E.g. "
                        "[\"-i\",\"a.wav\",\"-c:a\",\"libopus\",\"b.opus\"], "
                        "[\"-i\",\"in.pcm\",\"-f\",\"s16le\",\"-ar\",\"8000\","
                        "\"-ac\",\"1\",\"-af\",\"astats,ebur128\","
                        "\"-f\",\"null\",\"-\"]."
                    ),
                },
            },
            "required": ["args"],
        },
    },
}

#: 能力声明：内核按能力找工具，不写死插件名。
#: `media` 表示"能读音视频元信息"，以后 media_preview 想复用会走这里。
TOOL_CAPS = {"ffmpeg": ["media"]}


# ---------------------------------------------------------------------------
# 二进制定位
# ---------------------------------------------------------------------------

def _cfg(name, default=""):
    """读 `agent_config.json` 的一个键，读不到返回 default。

    照 `adb_tools._cfg_get` 的做法每次现读：这份文件用户随时手改，
    缓存反而是坑；本函数只在每次工具调用的冷路径上跑一次，毫秒级。
    """
    try:
        with open(os.path.join(ROOT, "agent_config.json"), encoding="utf-8") as f:
            return json.load(f).get(name, default)
    except Exception:                # noqa: BLE001
        return default


def _runnable(path: str) -> bool:
    """这个文件能不能真的执行（Windows 只看扩展名；POSIX 看可执行位）。"""
    if not path or not os.path.isfile(path):
        return False
    if _plat.is_win():
        return path.lower().endswith(WIN_EXE)
    return os.access(path, os.X_OK)


def _abs_under_root(p: str) -> str:
    """相对路径按 ROOT 解析（用户写 `ffmpeg/bin` 时，进程 cwd 不可信）。"""
    p = str(p or "").strip()
    if not p:
        return ""
    return os.path.normpath(p if os.path.isabs(p) else os.path.join(ROOT, p))


def resolve_bin(which: str = "ffmpeg", cfg_path: str = "", cfg_dir: str = "") -> dict:
    """决定用哪个 ffmpeg / ffprobe。

    优先级：配置里的 `ffmpeg_path`（仅对 ffmpeg 本身）→
            配置里的 `ffmpeg_dir` → **工程自带 `ROOT/ffmpeg/bin`** → PATH。

    工程自带那份排在 PATH 前面，理由和 scrcpy 一样：跟着仓库走的那份在哪台
    机器上都是同一个版本，而 PATH 上可能压根没有（本机实测：PATH 里 0 命中）。

    返回 `{bin, source}`；`source` 会原样写进返回文案，方便一眼看出用的是哪份。
    """
    exe = str(which or "ffmpeg").lower()
    names = BIN_NAMES.get(exe) or BIN_NAMES["ffmpeg"]

    # ① 显式路径。只在它确实指向 ffmpeg 时用；指 ffprobe 时去同目录找兄弟，
    #    找不到不算失败 —— 用户填 ffmpeg 路径时不该被迫再填一次 ffprobe。
    p = _abs_under_root(cfg_path)
    if p and os.path.isfile(p):
        base = os.path.basename(p)
        if exe == "ffmpeg" or base.lower().startswith("ffmpeg"):
            if exe == "ffmpeg":
                return {"bin": p, "source": "配置 ffmpeg_path"}
            sib = os.path.join(os.path.dirname(p),
                               base.replace("ffmpeg", "ffprobe"))
            if os.path.isfile(sib):
                return {"bin": sib, "source": "配置 ffmpeg_path 的同目录"}

    # ② 目录（配置 → 工程自带）
    d = _abs_under_root(cfg_dir) or os.path.join(ROOT, DEFAULT_DIR)
    for name in names:
        full = os.path.join(d, name)
        if _runnable(full):
            src = ("配置 ffmpeg_dir" if _abs_under_root(cfg_dir)
                   else "工程内 ffmpeg/bin")
            return {"bin": full, "source": src}

    # ③ PATH
    found = shutil.which(exe)
    if found:
        return {"bin": found, "source": "PATH（工程内 ffmpeg/bin 里没找到）"}
    return {"bin": exe, "source": "未找到（将按裸名试一次）"}


# ---------------------------------------------------------------------------
# 参数解析与执行
# ---------------------------------------------------------------------------

def _argv(raw) -> list:
    """把 `args` 解析成 argv 列表（原样透传，不认白名单、不改写）。

    接受数组（首选）或字符串。字符串走 `shlex.split(posix=False)`：
    不能用 posix=True —— 它会把 Windows 路径的 `\\` 当转义吃掉
    （`-i D:\\a\\b.wav` 变成 `D:ab.wav`），这个坑比"引号没剥净"严重得多。
    posix=False 的副作用是引号会留在 token 上，所以逐 token 再剥一层。

    空串 / 空数组 / None 都报错：ffmpeg 不带参数只会打印版本横幅然后退出，
    静默成功最糟 —— 模型会以为它干了活。
    """
    if raw in (None, "", []):
        raise _Bad(
            "args 不能为空：要把 ffmpeg 的参数原样写进来（不含 `ffmpeg` 本身），"
            "例如 [\"-i\",\"in.pcm\",\"-f\",\"s16le\",\"-ar\",\"8000\","
            "\"-ac\",\"1\",\"out.wav\"]")
    if isinstance(raw, str):
        try:
            toks = shlex.split(raw, posix=False)
        except ValueError as e:
            raise _Bad("args 解析失败（引号没配对？）：%s" % e)
    elif isinstance(raw, (list, tuple)):
        toks = [str(x) for x in raw]
    else:
        raise _Bad("args 要是字符串数组（也可以是一整条字符串），收到的是 %s"
                   % type(raw).__name__)
    out = []
    for t in toks:
        s = str(t).strip()
        # posix=False 只认成对的双引号；单引号在这里是普通字符，剥了反而错。
        if len(s) >= 2 and s[0] == s[-1] == '"':
            s = s[1:-1]
        if s:
            out.append(s)
    if not out:
        raise _Bad("args 解析之后是空的，没法执行")
    return out


def _exec(cmd, timeout, should_cancel=None) -> tuple:
    """跑一条命令，返回 `(rc, stdout, stderr)`。

    `-nostdin` 由调用方加：服务进程的 stdin 不是终端，ffmpeg 等输入会挂住
    直到超时（以前在别的工具上踩过）。

    `should_cancel` 由调用方从 ctx 取：转大文件本来就要几分钟，以前是
    `subprocess.run` 干等，那几分钟里用户点停止完全没反应，这一轮的
    `_INFLIGHT` 也不释放（详见 `_shared/proc.py` 的文件头）。
    """
    try:
        proc = run_stoppable(cmd, timeout=timeout, creationflags=NO_WINDOW,
                             should_cancel=should_cancel)
    except FileNotFoundError:
        raise _Bad("找不到可执行文件：%s" % cmd[0])
    if proc.stopped:
        raise _Bad("用户点了停止，ffmpeg 已中断。这不是参数错误 —— "
                   "别改命令重试，需要结果就再跑一次。")
    if proc.timed_out:
        # 超时那一刻的 stdout/stderr 往往已经说明了卡在哪一步（读到第几帧、
        # 哪个流在等），一个字不给的话模型只会原样再跑一次、再等 900 秒。
        parts = []
        for label, v in (("stdout", proc.stdout), ("stderr", proc.stderr)):
            if not v:
                continue
            t = (v.decode("utf-8", "replace")
                 if isinstance(v, (bytes, bytearray)) else str(v)).strip()
            if t:
                parts.append("%s：%s" % (label, _head_tail(t, 1000)))
        msg = ("命令超过 %s 秒被中止（ffmpeg 的转码参数写错了会一直等输入，"
               "先检查 -i / 输出路径）" % timeout)
        if parts:
            msg += "\n超时前的输出：\n" + "\n".join(parts)
        raise _Bad(msg)
    out = (proc.stdout or b"").decode("utf-8", "replace")
    err = (proc.stderr or b"").decode("utf-8", "replace")
    return proc.returncode, out, err


def _strip_banner(text: str) -> str:
    """去掉 ffmpeg 每次启动都打的版本横幅。

    横幅 1200+ 字符（`configuration:` 那一行就上千），会先把「开头」额度占满，
    真正的错误行被挤进省略段 —— 那比原来只给尾部更糟。所以取开头之前先剥它。
    """
    lines = text.splitlines()
    if not lines or not lines[0].lstrip().startswith("ffmpeg version"):
        return text
    for i, l in enumerate(lines):
        if l.lstrip().startswith("configuration:"):
            rest = lines[i + 1:]
            # 紧跟的是一组 `  libavutil      60. 8.100 / 60. 8.100` 版本行
            while rest and rest[0].startswith("  lib"):
                rest = rest[1:]
            return "\n".join(rest).strip()
    return text


def _head_tail(text: str, n: int = ERR_TAIL) -> str:
    """长输出取「开头 + 结尾」，中间省略。

    ffmpeg 的报错**关键行在开头**（`Invalid data found when processing input` /
    `Unknown encoder 'x'` / `No such file or directory`），尾部只有 `Conversion
    failed!` 之类的收尾。以前只留尾部，模型看得到"失败了"却看不到"为什么失败"，
    它唯一能做的就是原样再跑一次 —— 两次之后被重复调用保护拦下。
    """
    s = _strip_banner(str(text or "")).strip()
    if len(s) <= n:
        return s
    head = n * 3 // 8                     # 4000 → 1500
    tail = n - head                       # 4000 → 2500
    return "%s\n…（中间略 %d 字符）…\n%s" % (s[:head], len(s) - n, s[-tail:])


def _rc(code) -> str:
    """退出码按“人话”显示。

    Windows 上 ffmpeg 被信号打断时 subprocess 拿到的是 4280007274（= -22 的
    无符号形式），直接把那个数字吐给模型只会让人去查一个不存在的错误码。
    """
    try:
        c = int(code)
    except (TypeError, ValueError):
        return str(code)
    if c > 0x7FFFFFFF:
        c -= 0x100000000
    return "%d" % c


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def run(args: dict, ctx: dict) -> dict:
    """工具入口。

    `ctx` 只取一件事：`should_cancel`（用户点停止时转码要能立刻断）。
    路径范围不归它管 —— 见文件头「边界」一节的取舍。
    """
    args = args or {}
    try:
        argv = _argv(args.get("args"))
        cfg = resolve_bin("ffmpeg", _cfg("ffmpeg_path"), _cfg("ffmpeg_dir"))
        cmd = [cfg["bin"], "-nostdin"] + argv
        rc, out, err = _exec(cmd, DEF_TIMEOUT, ctx.get("should_cancel"))
        ok = (rc == 0)
        lines = ["工具：%s（来自 %s）" % (cfg["bin"], cfg["source"]),
                 "命令：%s" % " ".join(cmd),
                 "退出码：%s" % _rc(rc)]
        if (out or "").strip():
            lines += ["", "stdout：", _head_tail(out)]
        if (err or "").strip():
            lines += ["", "stderr（开头 + 结尾）：", _head_tail(err)]
        if not ok and not (err or "").strip():
            lines.append("提示：ffmpeg 没输出就失败了，多半是参数顺序不对 —— "
                         "输入侧的 -f / -ar / -ac 必须写在 -i 之前。")
        return {"ok": ok,
                "summary": ("ffmpeg 成功（退出码 0）" if ok
                            else "ffmpeg 失败（退出码 %s）" % _rc(rc)),
                "content": "\n".join(lines),
                "data": {"cmd": cmd, "returncode": rc}}
    except _Bad as e:
        return {"ok": False, "summary": str(e),
                "content": "ffmpeg 参数不合法：%s" % e}
    except Exception as e:           # noqa: BLE001  插件异常不许穿透到 agent 循环
        name = type(e).__name__
        return {"ok": False, "summary": "%s: %s" % (name, e),
                "content": "ffmpeg 抛异常：%s: %s" % (name, e)}
