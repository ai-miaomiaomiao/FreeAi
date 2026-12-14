# ai: 原 free/src/probe_image.py 的统计与判读文案原样搬到这里，供 image(probe=true) 调用
"""算出图片的像素事实：通道是否恒定 / alpha 直方图 / 主色 / 明暗方向 / 与参考图的 MAE。

`image(probe=true)` 的实现，不单独当工具暴露 —— 「取像素事实」和「把图交给模型看」
本来就是看同一张图的两种看法，拆成两个工具时模型总去挑纯文本那个。

只读、纯统计。Pillow 在这里是**延迟 import**：没装时抛 NoPillow，由调用方翻成
一句人话；agent_image.py（多模态读图那半边）仍然只用标准库。
"""

from __future__ import annotations

import os
import shlex
import warnings
from collections import Counter

#: 超过这么多像素先降采样再统计：逐像素扫是 Python 循环，2000x2000 要好几秒
MAX_PIXELS = 1_000_000
#: 主色报几条
TOP_COLORS = 5

#: args 里认的开关 -> 缺值时的提示。别的名字一律报错，别让拼错的参数静默失效
_FLAGS = {
    "--roi": "x,y,w,h 四个整数",
    "--bg": "R,G,B 三个整数",
    "--drop-bg": "R,G,B 三个整数，或 none",
    "--cur": "作为基准的对比图路径",
}


class PixelError(Exception):
    """参数或文件本身的问题：消息是给人看的，直接当工具失败原因用。"""


class NoPillow(PixelError):
    """本机没装 Pillow，取不了像素事实。"""


def _pil():
    """拿到 PIL.Image 模块；没装就抛 NoPillow。

    延迟 import 是硬要求：agent_image 那条路守着「纯标准库」，不能因为
    同目录多了一个用 Pillow 的模块就变成启动依赖。
    """
    try:
        from PIL import Image
    except ImportError:
        raise NoPillow("这台机器没装 Pillow，取不了像素事实（pip install pillow）")
    return Image


def _parse(args_text):
    """``--roi 10,20,86,78 --bg 0,0,0 --drop-bg none --cur 另图`` -> dict。

    解析失败抛 PixelError：报错原文要让模型知道该改哪个参数，不能静默忽略 ——
    拼成 ``--rot`` 之类时它只会以为「ROI 不生效」，然后拿全图统计去下结论。
    """
    toks = [t.strip("\"'") for t in shlex.split(args_text or "", posix=False)]
    opts = {"roi": None, "bg": None, "drop_bg": None, "cur": None}
    i = 0
    while i < len(toks):
        name = toks[i]
        if name not in _FLAGS:
            raise PixelError("args 里不认识的参数：%s（可用 %s）"
                             % (name, " / ".join(_FLAGS)))
        if i + 1 >= len(toks):
            raise PixelError("%s 后面缺值（%s）" % (name, _FLAGS[name]))
        val = toks[i + 1]
        if name == "--cur":
            opts["cur"] = val
        elif name == "--drop-bg":
            opts["drop_bg"] = ("none" if val.lower() == "none"
                               else _ints(name, val, 3))
        elif name == "--roi":
            opts["roi"] = _ints(name, val, 4)
        else:
            opts["bg"] = _ints(name, val, 3)
        i += 2
    if opts["roi"] is not None and (opts["roi"][2] <= 0 or opts["roi"][3] <= 0):
        raise PixelError("--roi 的宽高必须为正：%d,%d" % opts["roi"][2:])
    return opts


def _ints(name, raw, count):
    """``"10,20,86,78"`` -> 元组；个数不对或不是整数就报错。"""
    hint = _FLAGS.get(name, "")
    try:
        vals = [int(v) for v in raw.split(",")]
    except ValueError:
        raise PixelError("%s 需要%s，给的是 %s" % (name, hint, raw))
    if len(vals) != count:
        raise PixelError("%s 需要%s，给的是 %s" % (name, hint, raw))
    return tuple(vals)


def load_rgba(path):
    """打开图片并转成 RGBA，返回 (尺寸, 原模式, RGBA 图)。"""
    Image = _pil()
    if not os.path.isfile(path):
        raise PixelError("文件不存在：%s" % path)
    try:
        im = Image.open(path)
        im.load()
    except Exception as e:                                    # noqa: BLE001
        raise PixelError("打不开图片：%s" % e)
    return im.size, im.mode, im.convert("RGBA")


def channel_stats(pixels, idx):
    """某一通道（idx 0-3 = R/G/B/A）的取值个数、最小、最大、中位数。"""
    vals = [p[idx] for p in pixels]
    return {
        "unique": len(set(vals)),
        "min": min(vals),
        "max": max(vals),
        "median": sorted(vals)[len(vals) // 2],
    }


def pearson(xs, ys):
    n = len(xs)
    if n < 2:
        return 0.0
    mx = sum(xs) / float(n)
    my = sum(ys) / float(n)
    sxy = sxx = syy = 0.0
    for x, y in zip(xs, ys):
        dx = x - mx
        dy = y - my
        sxy += dx * dy
        sxx += dx * dx
        syy += dy * dy
    if sxx <= 0.0 or syy <= 0.0:
        return 0.0
    return sxy / (sxx * syy) ** 0.5


def plane_fit(points):
    """points = [(x, y, v)]；解 v = a*x + b*y + c，返回 (a, b, c, 相关系数)。"""
    n = float(len(points))
    if n < 3:
        return 0.0, 0.0, 0.0, 0.0
    sxx = sxy = sx = syy = sy = sv = sxv = syv = 0.0
    for x, y, v in points:
        sxx += x * x
        sxy += x * y
        sx += x
        syy += y * y
        sy += y
        sv += v
        sxv += x * v
        syv += y * v
    # 3x3 正规方程，克拉默法则
    m = [[sxx, sxy, sx], [sxy, syy, sy], [sx, sy, n]]
    rhs = [sxv, syv, sv]

    def det3(mat):
        return (mat[0][0] * (mat[1][1] * mat[2][2] - mat[1][2] * mat[2][1])
                - mat[0][1] * (mat[1][0] * mat[2][2] - mat[1][2] * mat[2][0])
                + mat[0][2] * (mat[1][0] * mat[2][1] - mat[1][1] * mat[2][0]))

    d = det3(m)
    if abs(d) < 1e-9:
        return 0.0, 0.0, sv / n, 0.0
    sol = []
    for col in range(3):
        mm = [row[:] for row in m]
        for r in range(3):
            mm[r][col] = rhs[r]
        sol.append(det3(mm) / d)
    a, b, c = sol
    pred = [a * x + b * y + c for x, y, _ in points]
    actual = [v for _, _, v in points]
    return a, b, c, pearson(actual, pred)


def radial_corr(points):
    """明暗值与「到质心距离」的相关系数：正数=越靠外越亮（径向渐变）。"""
    n = float(len(points))
    if n < 3:
        return 0.0
    mx = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    dists = [((p[0] - mx) ** 2 + (p[1] - my) ** 2) ** 0.5 for p in points]
    vals = [p[2] for p in points]
    return pearson(vals, dists)


def drop_background(pts, drop, alpha_flat, tol=8):
    """pts = [(x,y,r,g,b,a)]，返回 (前景点集, 报告行)。

    ``drop``：None=自动取众数色；"none"=不剔除；(R,G,B)=按指定色剔除。

    背景是「一整块同色、且占了可观面积」的像素。截图（alpha 全 255）里那圈黑框
    就是背景，不剔掉的话它的梯度≈0，会把前景的明暗方向稀释掉 —— 一个 86x78 的
    图标 ROI 里背景占 58%，拟合出的方向跟图标本体没关系。

    自动模式只在整图不透明时生效：alpha 图（图标 PNG）里「同色大面积」往往就是
    图标本体，按背景剔掉等于把对象删了。
    """
    if not pts:
        return [], []
    if drop == "none":
        return list(pts), ["未剔除（--drop-bg none）"]
    if isinstance(drop, tuple):
        base, why = drop, "指定色"
    elif alpha_flat:
        base = Counter((p[2], p[3], p[4]) for p in pts).most_common(1)[0][0]
        why = "自动取众数色"
    else:
        return list(pts), ["未剔除：alpha 不平（含透明像素），"
                           "同色大面积可能是图标本体，不按背景处理"]

    br, bgc, bb = base

    def is_bg(p):
        return (abs(p[2] - br) <= tol and abs(p[3] - bgc) <= tol
                and abs(p[4] - bb) <= tol)

    bg_cnt = sum(1 for p in pts if is_bg(p))
    pct = 100.0 * bg_cnt / len(pts)
    # 渐变图里「众数色」只是量程中段的某一个值，占一两成，剔掉等于在图上挖一个洞
    # 并把连续性打断（会让分区地图凭空出现阶跃）。背景的判据是「占得够多」，
    # 不是「出现得最多」。
    if bg_cnt * 4 < len(pts):
        return list(pts), ["%s #%02X%02X%02X ±%d 只占 %.2f%%，不到 25%%，不按背景剔除"
                           % (why, br, bgc, bb, tol, pct)]
    fg = [p for p in pts if not is_bg(p)]
    lines = ["%s #%02X%02X%02X ±%d：背景 %d px（%.2f%%），前景 %d px"
             % (why, br, bgc, bb, tol, bg_cnt, pct, len(fg))]
    if not fg or len(fg) * 20 < len(pts):
        return list(pts), lines + ["!! 剔除后前景不足 5%，判定不可信，按不剔除处理"]
    return fg, lines


def grid_map(pts, sw, sh, field_idx, n=4):
    """n×n 分区，返回 (报告行, 阶跃列表)；每格报前景明暗中位数 / 像素数，左上起。

    分界线是二阶特征：平面拟合（一阶）天然看不见它，人眼靠「分组」才看出来。
    分区地图把这一步补上 —— 两个平台值差多少、过渡带在哪一格，一眼能读。
    """
    cells = [[[] for _ in range(n)] for _ in range(n)]
    for p in pts:
        gx = min(n - 1, int(p[0] * n / max(sw, 1)))
        gy = min(n - 1, int(p[1] * n / max(sh, 1)))
        cells[gy][gx].append(p[5] if field_idx is not None
                             else (p[2] + p[3] + p[4]) / 3.0)

    lines = ["----- %d×%d 分区（前景中位数/像素数，左上起）-----" % (n, n)]
    for gy in range(n):
        row = []
        for gx in range(n):
            vals = sorted(cells[gy][gx])
            if vals:
                row.append("%6.1f/%-5d" % (vals[len(vals) // 2], len(vals)))
            else:
                row.append("%-12s" % " 无前景")
        lines.append("  ".join(row))
    return lines, detect_step(cells, n)


def detect_step(cells, n, ratio=0.35, min_px=10):
    """在 n×n 分区上找阶跃，返回 [] 或 [(轴, 分界序号, 前段中位数, 后段中位数, 跳变)]。

    一阶拟合永远描述不了「这边整块亮、那边整块暗」：两张平台值拉一条斜线，R 还
    可能很高（实测 R=0.696），但那是把阶跃平均成了一个方向。所以要在分区上再扫
    一遍行/列中位数，跳变超过量程 ratio 就判为分界线。
    """
    def med(vals):
        if not vals:
            return None
        vals = sorted(vals)
        return vals[len(vals) // 2]

    def scan(groups, axis):
        ms = [med(g) for g in groups]
        live = [m for m in ms if m is not None]
        if len(live) < 2:
            return None
        span = max(live) - min(live)
        if span <= 0:
            return None
        best = None
        for i in range(len(groups) - 1):
            if ms[i] is None or ms[i + 1] is None:
                continue
            if len(groups[i]) < min_px or len(groups[i + 1]) < min_px:
                continue
            d = ms[i + 1] - ms[i]
            if best is None or abs(d) > abs(best[4]):
                best = (axis, i, ms[i], ms[i + 1], d)
        if best is None or abs(best[4]) < ratio * span:
            return None
        return best

    row_groups = [[v for gx in range(n) for v in cells[gy][gx]] for gy in range(n)]
    col_groups = [[v for gy in range(n) for v in cells[gy][gx]] for gx in range(n)]
    cands = [c for c in (scan(row_groups, "行"), scan(col_groups, "列")) if c]
    if not cands:
        return []
    # 行、列各可能有一处，都留着：只报幅度最大的那个会把另一条真正的分界吃掉
    cands.sort(key=lambda c: -abs(c[4]))
    return cands


def crop_roi(im, roi, path):
    if roi is None:
        return im
    x, y, w, h = roi
    W, H = im.size
    if x < 0 or y < 0 or x + w > W or y + h > H:
        raise PixelError("--roi %d,%d,%d,%d 超出图片范围（图 %dx%d）：%s"
                         % (x, y, w, h, W, H, path))
    return im.crop((x, y, x + w, y + h))


def bbox_of(pixels, size):
    """不透明像素的外接框 (x, y, w, h)；全透明返回 None。"""
    w, h = size
    xs = []
    ys = []
    for i, p in enumerate(pixels):
        if p[3] > 0:
            xs.append(i % w)
            ys.append(i // w)
    if not xs:
        return None
    return (min(xs), min(ys), max(xs) - min(xs) + 1, max(ys) - min(ys) + 1)


def diff_report(ref_path, cur_path, bg, roi):
    """同 ROI 下比两张图，返回报告文本。

    口径不同的数字不可互比，所以把口径整段打出来 —— 换过口径的记录拿去做结论，
    就是「改了没变 / 变了其实没改」的来源。
    """
    Image = _pil()
    (rw, rh), _, ref_im = load_rgba(ref_path)
    (cw, ch), _, cur_im = load_rgba(cur_path)
    ref_im = crop_roi(ref_im, roi, ref_path)
    # cur 已经是「ref 的同一块裁切产物」时尺寸正好等于 ROI，再裁一次就裁空了
    preset = roi is not None and cur_im.size == (roi[2], roi[3])
    if not preset:
        cur_im = crop_roi(cur_im, roi, cur_path)

    out = ["----- 口径记录（换过口径的数字不可与其它记录比较）-----",
           "ref  : %s  (%dx%d)" % (ref_path, rw, rh),
           "cur  : %s  (%dx%d)" % (cur_path, cw, ch),
           "ROI  : %s" % ("未给，各取全图" if roi is None else "%d,%d,%d,%d" % roi)]
    if preset:
        out.append("        cur 尺寸恰等于 ROI，视为已裁好，未二次裁切")
    out.append("背景 : %s" % ("不合成" if bg is None else "%s 合成" % (bg,)))
    out.append("度量 : R/G/B/A 逐像素绝对差均值（MAE），量纲 0-255")
    out.append("")

    if ref_im.size != cur_im.size:
        out.append("!! 裁后尺寸不一致 ref %dx%d  cur %dx%d —— "
                   "先统一尺寸和 ROI，否则 MAE 没有意义" % (ref_im.size + cur_im.size))
        return "\n".join(out)
    out.append("裁后尺寸一致: %dx%d" % ref_im.size)

    if bg is not None:
        canvas = Image.new("RGBA", ref_im.size, (bg[0], bg[1], bg[2], 255))
        ref_im = Image.alpha_composite(canvas, ref_im)
        canvas = Image.new("RGBA", cur_im.size, (bg[0], bg[1], bg[2], 255))
        cur_im = Image.alpha_composite(canvas, cur_im)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        prefs = list(ref_im.getdata())
        pcurs = list(cur_im.getdata())

    n = float(len(prefs))
    mae_rgb = sum(abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2])
                  for a, b in zip(prefs, pcurs)) / (3.0 * n)
    mae_a = sum(abs(a[3] - b[3]) for a, b in zip(prefs, pcurs)) / n
    out.append("MAE(RGB) = %.2f    MAE(alpha) = %.2f" % (mae_rgb, mae_a))

    if bg is not None:
        out.append("bbox : 已合成背景，alpha 恒为 255，不报 bbox")
        return "\n".join(out)
    br = bbox_of(prefs, ref_im.size)
    bc = bbox_of(pcurs, cur_im.size)
    if br is None or bc is None:
        out.append("bbox : %s" % ("ref 全透明" if br is None else "cur 全透明"))
        return "\n".join(out)
    out.append("bbox ref=(%d,%d,%d,%d)  cur=(%d,%d,%d,%d)  dx=%d dy=%d dW=%d dH=%d"
               % (br + bc + (bc[0] - br[0], bc[1] - br[1],
                             bc[2] - br[2], bc[3] - br[3])))
    return "\n".join(out)


def probe(path, args=""):
    """返回一份纯文本的像素事实报告。

    ``args`` 是 ``--roi x,y,w,h`` / ``--bg R,G,B`` / ``--drop-bg R,G,B|none`` /
    ``--cur 对比图`` 拼起来的一段（给了 --cur 就走对照模式）；坏参数抛 PixelError。
    """
    path = str(path or "").strip()
    if not path:
        raise PixelError("没给图片路径")
    opts = _parse(args)
    if opts["cur"]:
        return diff_report(path, opts["cur"], opts["bg"], opts["roi"])

    Image = _pil()
    roi, bg = opts["roi"], opts["bg"]
    (w, h), mode, im = load_rgba(path)
    im = crop_roi(im, roi, path)
    scaled = ""
    if w * h > MAX_PIXELS:
        k = (MAX_PIXELS / float(w * h)) ** 0.5
        im = im.resize((max(1, int(w * k)), max(1, int(h * k))), Image.NEAREST)
        scaled = "（超 %d 万像素，已缩放 %d%% 统计）" % (MAX_PIXELS // 10000, int(k * 100))

    note = ""
    if bg:
        canvas = Image.new("RGBA", im.size, (bg[0], bg[1], bg[2], 255))
        im = Image.alpha_composite(canvas, im)
        note = "（已合成到背景 %s）" % (bg,)

    sw, sh = im.size
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        all_pixels = list(im.getdata())
    # 完全透明的像素 RGB 恒为 (0,0,0)，那是填充值不是颜色 ——
    # 判 RGB 是否恒定必须只看不透明区
    visible = [p for p in all_pixels if p[3] > 0] or all_pixels

    out = ["文件: %s" % path,
           "尺寸: %dx%d%s  模式: %s%s%s"
           % (w, h, "" if roi is None else " → ROI %d,%d,%d,%d 裁后 %dx%d"
              % (roi + im.size), mode, scaled, note),
           "",
           "----- 通道（RGB 只看不透明像素，alpha 看全部）-----"]
    stats = [channel_stats(visible, i) for i in range(3)] + [channel_stats(all_pixels, 3)]
    for name, st in zip(("R", "G", "B", "A(alpha)"), stats):
        out.append("%-9s unique=%-5d min=%-4d max=%-4d median=%-4d"
                   % (name, st["unique"], st["min"], st["max"], st["median"]))
    out.append("")

    rgb_flat = all(st["unique"] == 1 for st in stats[:3])
    alpha_flat = stats[3]["unique"] == 1

    if rgb_flat and not alpha_flat:
        out.append(">>> RGB 恒定 = (%d,%d,%d)，明暗全部由 alpha 承载"
                   % (stats[0]["min"], stats[1]["min"], stats[2]["min"]))
        out.append(">>> 这是「单色 + 透明度」图：图层面板里没有任何渐变可调，")
        out.append("    要改观感只能换色值 / 叠渐变；照缩略图猜 RGB 明暗必错")
    elif rgb_flat and alpha_flat:
        out.append(">>> RGB 与 alpha 都恒定：纯色块，不含明暗信息")
    elif alpha_flat:
        out.append(">>> alpha 恒定（全不透明），明暗在 RGB 色值上，按普通彩色图处理")
    else:
        out.append(">>> 明暗同时分布在 RGB 与 alpha 上，两条都要看")

    if not alpha_flat:
        out.append("")
        out.append("----- alpha 直方图（像素占比）-----")
        total = float(len(all_pixels))
        bins = [(0, 0, "=0（完全透明）"), (1, 63, "1-63"), (64, 127, "64-127"),
                (128, 191, "128-191"), (192, 254, "192-254"), (255, 255, "=255（完全不透明）")]
        for lo, hi, label in bins:
            cnt = sum(1 for p in all_pixels if lo <= p[3] <= hi)
            out.append("%-18s %6.2f%%  (%d px)" % (label, 100.0 * cnt / total, cnt))
        out.append("")

    opaque_pts = []
    for y in range(sh):
        row = y * sw
        for x in range(sw):
            p = all_pixels[row + x]
            if p[3] > 0:
                opaque_pts.append((x, y, p[0], p[1], p[2], p[3]))

    out.append("----- 背景剔除 -----")
    fg_pts, bg_lines = drop_background(opaque_pts, opts["drop_bg"], alpha_flat)
    out.extend(bg_lines)

    out.append("")
    out.append("----- 主色（只看前景像素）-----")
    if not fg_pts:
        out.append("（全部像素 alpha=0）")
    else:
        counter = Counter((p[2], p[3], p[4]) for p in fg_pts)
        tot = float(len(fg_pts))
        for (r, g, b), cnt in counter.most_common(TOP_COLORS):
            out.append("#%02X%02X%02X  %6.2f%%" % (r, g, b, 100.0 * cnt / tot))

    field_idx = 3 if not alpha_flat else None
    if field_idx is not None:
        points = [(p[0], p[1], p[5]) for p in fg_pts]
    else:
        points = [(p[0], p[1], (p[2] + p[3] + p[4]) / 3.0) for p in fg_pts]
    field_name = "alpha" if field_idx is not None else "灰度"

    steps = []
    if fg_pts:
        grid_lines, steps = grid_map(fg_pts, sw, sh, field_idx)
        out.extend(grid_lines)

    if len(points) >= 3 and roi is None:
        out.append("")
        out.append("!! 未给 --roi：下面的拟合把整张图（含背景）当成了对象。")
        out.append("   若在看的是局部元素（图标 / 按钮 / 单行文字），这个方向不能用 —— "
                   "先 --roi 框住它再跑。")

    if len(points) >= 3:
        vals = [p[2] for p in points]
        if max(vals) - min(vals) < 1e-6:
            out.append("")
            out.append("----- 明暗方向 -----")
            out.append("%s 没有变化范围，无方向可拟合" % field_name)
        else:
            a_c, b_c, c_c, r_lin = plane_fit(points)
            r_rad = radial_corr(points)
            out.append("")
            out.append("----- 明暗主方向（对 %s 做平面拟合）-----" % field_name)
            out.append("%s ≈ %.5f*x + %.5f*y + %.2f   线性相关 R=%.3f"
                       % (field_name, a_c, b_c, c_c, r_lin))
            if abs(r_lin) < 0.5:
                out.append("无主导方向（|R|=%.3f 过低，只解释 %.0f%% 的明暗方差），"
                           "看上方分区地图" % (abs(r_lin), 100.0 * r_lin * r_lin))
            else:
                toward = [("右" if a_c > 0 else "左"), ("下" if b_c > 0 else "上")]
                out.append("增亮方向: %s" % " 且 ".join(toward))
            out.append("径向相关 R=%.3f" % r_rad)
            if steps:
                for axis, i, a, b, d in steps:
                    out.append(">>> 检出阶跃：%s分界在 第 %d/%d %s（%.0f → %.0f，跳变 %.0f）"
                               % ("上下" if axis == "行" else "左右", i + 1, i + 2,
                                  axis, a, b, d))
                out.append("    明暗是「两块平台 + 过渡带」，不是单一渐变 —— 分段处理，")
                out.append("    别用一个渐变通吃；上面那个方向/相关系数是把阶跃平均后的结果")
            elif abs(r_lin) < 0.5 and abs(r_rad) < 0.5:
                out.append(">>> 线性与径向都解释不了半数以上的明暗变化：明暗不是单一渐变，")
                out.append("    按上方分区地图分段处理（每段一个平台值，过渡带单独一层）")
            elif abs(r_lin) > abs(r_rad) + 0.05:
                out.append(">>> 主结构是线性渐变，做矢量用 GRADIENT_LINEAR，"
                           "起止点按上面方向取")
            elif abs(r_rad) > abs(r_lin) + 0.05:
                out.append(">>> 主结构是径向渐变，做矢量用 GRADIENT_RADIAL")
            else:
                out.append(">>> 线性与径向都拟合不好，明暗是多段或局部高光，"
                           "单一渐变表达不了")

    return "\n".join(out)


def headline(report):
    """从报告里挑一行当工具结果摘要：优先第一条 ``>>>`` 结论。"""
    for line in (report or "").splitlines():
        if line.startswith(">>>"):
            return line[3:].strip()
    for line in (report or "").splitlines():
        if line.startswith("MAE"):
            return line.strip()
    return "像素事实报告"