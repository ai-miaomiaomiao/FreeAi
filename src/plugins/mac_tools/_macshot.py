"""Mac 截屏：screencapture 落盘 + sips 缩放 + 环形清理。

和 `win_tools/_winshot.py` 的差别只有一个：**没有 Pillow**。这台机器上跑
服务的是 Xcode 自带的 Python 3.9，import PIL 直接失败。缩图改用系统自带的
`sips -Z`（等比缩到长边），尺寸用 `sips -g` 读 —— 都是子进程，零依赖。

落盘目录 `<ai_dir>/mac_screen/`，和 win_screen、adb 的截图分开：三者的
文件名规则和清理策略不同，混在一起迟早互相删。
"""

from __future__ import annotations

import glob
import os
import subprocess
import time

SCREENCAPTURE = "/usr/sbin/screencapture"
SIPS = "/usr/bin/sips"

#: 留多少张。1280x800 的 PNG 约 400KB，20 张 8MB，够回看"刚才那个弹窗"。
DEFAULT_KEEP = 20
MAX_KEEP = 200

#: 落盘长边上限。0 = 不缩。Retina 屏整屏截图 2880x1800，PNG 约 2MB，
#: base64 后塞进图片工具很浪费；缩到 1920 看布局和大字完全够。
DEFAULT_MAX_SIDE = 1920


def shot_dir(ctx: dict) -> str:
    ai = str((ctx or {}).get("ai_dir") or "").strip()
    return os.path.join(ai, "mac_screen") if ai else ""


def _prune(out_dir: str, keep: int) -> int:
    keep = max(1, min(MAX_KEEP, int(keep or DEFAULT_KEEP)))
    files = []
    for p in glob.glob(os.path.join(out_dir, "shot_*.png")):
        try:
            files.append((os.path.getmtime(p), p))
        except OSError:
            pass
    files.sort(reverse=True)
    n = 0
    for _, p in files[keep:]:
        try:
            os.remove(p)
            n += 1
        except OSError:
            pass
    return n


def _dims(path: str) -> tuple:
    """用 sips 读宽高。读不到返回 (0, 0)。"""
    try:
        p = subprocess.run([SIPS, "-g", "pixelWidth", "-g", "pixelHeight", path],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return 0, 0
    w = h = 0
    for ln in (p.stdout or "").splitlines():
        ln = ln.strip()
        if ln.startswith("pixelWidth:"):
            w = int(ln.split(":", 1)[1])
        elif ln.startswith("pixelHeight:"):
            h = int(ln.split(":", 1)[1])
    return w, h


def grab(out_dir: str, keep: int = DEFAULT_KEEP, tag: str = "",
         max_side: int = DEFAULT_MAX_SIDE, rect=None) -> dict:
    """截一张。返回 {path,width,height,orig_width,orig_height,scaled,bytes,err}。

    `rect` 给 (x, y, w, h) 就只截那一块（screencapture -R），不给截主屏。
    多显示器时副屏不在主屏矩形里 —— 不传 -D 就只截主屏，这是 screencapture
    的默认行为，不是没截到。
    """
    if not out_dir:
        return {"err": "没有工作区，没地方存截图"}
    os.makedirs(out_dir, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    ms = int((time.time() % 1) * 1000)
    nm = "shot_%s%03d%s.png" % (ts, ms, ("_" + tag) if tag else "")
    path = os.path.join(out_dir, nm)
    tmp = path[:-4] + ".part.png"

    cmd = [SCREENCAPTURE, "-x", "-t", "png"]
    if rect:
        try:
            x, y, w, h = [int(v) for v in rect]
        except (TypeError, ValueError):
            return {"err": "rect 要是 (x, y, w, h) 四个整数"}
        if w <= 0 or h <= 0:
            return {"err": "rect 宽度 / 高度必须大于 0（窗口最小化了？）"}
        cmd += ["-R", "%d,%d,%d,%d" % (x, y, w, h)]
    cmd.append(tmp)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"err": "screencapture 跑不起来：%s" % e}
    if p.returncode != 0 or not os.path.exists(tmp):
        err = (p.stderr or "").strip() or "退出码 %s" % p.returncode
        if "screen recording" in err.lower():
            err += ("\n（屏幕录制权限：系统设置 → 隐私与安全性 → 屏幕录制，"
                    "把跑服务的 App / 终端勾上，勾完要重启那个 App）")
        return {"err": "截屏失败：%s" % err}

    ow, oh = _dims(tmp)
    side = int(max_side or 0)
    scaled = False
    if side > 0 and max(ow, oh) > side:
        try:
            r = subprocess.run([SIPS, "-Z", str(side), "--out", path, tmp],
                               capture_output=True, text=True, timeout=30)
            if r.returncode == 0 and os.path.exists(path):
                scaled = True
            else:
                raise RuntimeError((r.stderr or "").strip() or "sips 退出码 %s"
                                   % r.returncode)
        except Exception:                              # noqa: BLE001
            # 缩不了就留着原图，不值得为省体积把截图整个丢掉
            try:
                os.replace(tmp, path)
            except OSError as e:
                return {"err": "截图存不下来：%s" % e}
    else:
        try:
            os.replace(tmp, path)
        except OSError as e:
            return {"err": "截图存不下来：%s" % e}
    try:
        os.remove(tmp)
    except OSError:
        pass

    w, h = _dims(path)
    _prune(out_dir, keep)
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    return {"path": path, "width": w or ow, "height": h or oh,
            "orig_width": ow, "orig_height": oh, "scaled": scaled,
            "bytes": size, "err": ""}