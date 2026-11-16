"""PC 截屏：抓整块虚拟屏或单个窗口，落盘 + 环形清理。

和 `adb_tools/_screen.py` 的差别：那边是定时流（每秒一张、留最近几张），
这边是"要一张就看一眼"，所以只做单次抓取 —— 电脑上没有"每秒截一张"
的刚需，真需要连拍用 screen_start 那种流反而会把磁盘塞满。

落盘目录是 `<ai_dir>/win_screen/`：跟工作区走，不和 adb 的截图混在一起
（两者的文件名、清理策略都不同，混着迟早互相删）。
"""

from __future__ import annotations

import glob
import os
import time

#: 默认留多少张。1080p PNG 一张约 1~3MB，20 张够回看"刚才那个弹窗"。
DEFAULT_KEEP = 20
MAX_KEEP = 200

#: 落盘时图片长边的上限（像素）。0 = 不缩。
#:
#: 整块虚拟屏 4480x1440（双屏拼接）的 PNG 实测 618KB，base64 后约 82 万字符，
#: 啃掉 agent_image.MAX_DATA_URL_CHARS（100 万）的八成；一旦超了就落到
#: agent_image._downscale_png 那条纯 Python 反滤波 + 最近邻的慢路径上（几十秒）。
#: 而 Pillow 本来就在用（ImageGrab 来自它），缩一下是 C 实现、毫秒级 ——
#: 缩到长边 1920 后约 150KB，模型看布局和大字完全够，不值得为几像素细节付那个代价。
DEFAULT_MAX_SIDE = 1920


def shot_dir(ctx: dict) -> str:
    """截屏落盘目录：`<ai_dir>/win_screen`。没工作区就没地方存。"""
    ai = str((ctx or {}).get("ai_dir") or "").strip()
    return os.path.join(ai, "win_screen") if ai else ""


def _prune(out_dir: str, keep: int) -> int:
    """只留最近 keep 张（按 mtime），返回删掉的张数。"""
    keep = max(1, min(MAX_KEEP, int(keep or DEFAULT_KEEP)))
    files = []
    for pat in ("shot_*.png", "shot_*.jpg"):
        for p in glob.glob(os.path.join(out_dir, pat)):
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


def _virtual_box():
    """整块虚拟屏的 (x, y, w, h)。多显示器时 x/y 可能是负数。"""
    import ctypes
    u = ctypes.windll.user32
    vx = u.GetSystemMetrics(76)          # SM_XVIRTUALSCREEN
    vy = u.GetSystemMetrics(77)          # SM_YVIRTUALSCREEN
    vw = u.GetSystemMetrics(78)          # SM_CXVIRTUALSCREEN
    vh = u.GetSystemMetrics(79)          # SM_CYVIRTUALSCREEN
    if vw <= 0 or vh <= 0:
        vw = u.GetSystemMetrics(0)
        vh = u.GetSystemMetrics(1)
    return vx, vy, vw, vh


def grab(out_dir: str, keep: int = DEFAULT_KEEP, hwnd: int = 0,
         tag: str = "", max_side: int = DEFAULT_MAX_SIDE) -> dict:
    """截一张 PNG。返回 {"path","width","height","orig_width","orig_height",
    "scaled","err"}。

    `hwnd` 给了就只裁那个窗口的矩形（窗口被别的窗口挡住时裁出来还是挡住的
    样子 —— 这是屏幕截图，不是窗口重绘）。`hwnd=0` 抓整块虚拟屏。
    `max_side` 是落盘长边上限，超了就等比缩；0 表示按原始分辨率存。
    """
    if not out_dir:
        return {"err": "没有工作区，没地方存截图"}
    try:
        from PIL import Image, ImageGrab
    except Exception as e:                             # noqa: BLE001
        return {"err": "需要 Pillow（pip install pillow）：%s" % e}

    box = None
    if hwnd:
        import win32gui
        try:
            l, t, r, b = win32gui.GetWindowRect(int(hwnd))
        except Exception as e:                         # noqa: BLE001
            return {"err": "取窗口位置失败：%s" % e}
        if r - l <= 0 or b - t <= 0:
            return {"err": "窗口没有可见区域（最小化了？）"}
        box = (l, t, r, b)

    os.makedirs(out_dir, exist_ok=True)
    try:
        side = int(max_side or 0)
    except (TypeError, ValueError):
        side = DEFAULT_MAX_SIDE
    ts = time.strftime("%Y%m%d_%H%M%S")
    # 整屏默认存 JPEG q90：同样 1920 长边，PNG 554KB / JPEG 173KB；
    # 实测 1920x1039 的窗口截图也是 PNG 592KB / JPEG 255KB —— 截图是给模型
    # 扫一眼布局和大字，PNG 的无损用不上，白占 image 工具的字符预算。
    # 只有显式要原分辨率（max_side=0，即 full=1）时才存 PNG 无损。
    fmt = "PNG" if side <= 0 else "JPEG"
    ext = ".png" if fmt == "PNG" else ".jpg"
    # 毫秒后缀：同一秒里连截几张（batch 就会）否则后一张覆盖前一张
    ms = int((time.time() % 1) * 1000)
    nm = "shot_%s%03d%s%s" % (ts, ms, ("_" + tag) if tag else "", ext)
    path = os.path.join(out_dir, nm)
    tmp = path + ".part"

    try:
        # all_screens=True 才抓得到副屏；不传的话只抓主屏，多屏机器上
        # 窗口落在副屏时截出来是全黑 —— 这个坑排查起来极其费时。
        img = ImageGrab.grab(bbox=box, all_screens=True)
    except Exception as e:                             # noqa: BLE001
        return {"err": "截屏失败：%s" % e}
    if img is None:
        return {"err": "截屏失败：没拿到画面"}
    ow, oh = img.size
    scaled = False
    if side > 0 and max(ow, oh) > side:
        try:
            # thumbnail 原地等比缩，LANCZOS 是 C 实现，缩一张 4480x1440 只要几毫秒
            img.thumbnail((side, side), Image.LANCZOS)
            scaled = True
        except Exception:                              # noqa: BLE001
            scaled = False                             # 缩不了就存原图，别把截屏搞没
    try:
        if fmt == "JPEG":
            img.convert("RGB").save(tmp, "JPEG", quality=90, optimize=True)
        else:
            img.save(tmp, "PNG")
        # 先写 .part 再改名：环形清理可能正好在扫这个目录，半张图会被当成一张
        os.replace(tmp, path)
    except Exception as e:                             # noqa: BLE001
        try:
            os.remove(tmp)
        except OSError:
            pass
        return {"err": "保存截图失败：%s" % e}

    _prune(out_dir, keep)
    w, h = img.size
    return {"path": path, "width": int(w), "height": int(h),
            "orig_width": int(ow), "orig_height": int(oh), "scaled": scaled,
            "format": fmt.lower(), "bytes": os.path.getsize(path),
            "box": box or _virtual_box(), "err": ""}
