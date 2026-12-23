# -*- coding: utf-8 -*-
"""模板匹配定位原语：在屏幕（或指定区域）里找一张模板图，返回可直接点击的坐标。

实现说明
--------
不依赖 OpenCV：用积分图算局部窗口的和/平方和，用 FFT 算窗口内 patch 与模板的
乘积和，两者合起来就是**归一化互相关（NCC）**：

    NCC(x,y) = Σ(I-μI)(T-μT) / sqrt( Σ(I-μI)² · Σ(T-μT)² )

NCC 对整体亮度/对比度变化不敏感（换主题、调亮度后模板依然有效），
比直接做差值平方（SSD）稳得多，这就是它被选作默认算法的原因。

坐标约定：一律返回**虚拟屏绝对坐标**（多显示器时含负偏移），可直接交给 control.click。
"""
from __future__ import annotations

import io
import time
from pathlib import Path

import numpy as np

EPS = 1e-9

# 多尺度档：基础 0.8–1.25 覆盖常规缩放；1.2 / 1.5 / 1.75 覆盖 120%/150%/175%
# 高 DPI（红队 D1：旧档只到 1.25，150% 屏下学的模板搜不到）。
SCALES = (0.8, 0.9, 1.0, 1.1, 1.2, 1.25, 1.5, 1.75)


def dpi_scale_ratio(learn_dpi: int, current_dpi: int) -> float:
    """学习时 DPI / 当前 DPI 的反比：当前屏 DPI 越高，模板相对画面越小，
    匹配时要把模板放大 ``current / learn`` 倍。两值缺省按 96 算。
    """
    ld = float(learn_dpi or 96)
    cd = float(current_dpi or 96)
    if ld <= 0 or cd <= 0:
        return 1.0
    return cd / ld


def candidate_scales(dpi_ratio: float = 1.0) -> tuple[float, ...]:
    """按 DPI 比返回尺度档：常规走基础档；高 DPI（ratio>1.05）补齐 1.5/1.75。"""
    base = list(SCALES)
    if dpi_ratio and dpi_ratio > 1.05:
        for band in (1.2, 1.5, 1.75):
            if band not in base:
                base.append(band)
    return tuple(sorted(set(base)))


# ---------------------------------------------------------------- 基础运算

def _to_gray_array(img) -> np.ndarray:
    """PIL Image / ndarray(BGRA|RGBA|L) -> float32 灰度 (H,W)。"""
    if isinstance(img, np.ndarray):
        a = img
        if a.ndim == 3:
            if a.shape[2] == 4:
                b, g, r = a[:, :, 0], a[:, :, 1], a[:, :, 2]
            else:
                r, g, b = a[:, :, 0], a[:, :, 1], a[:, :, 2]
            a = 0.299 * r + 0.587 * g + 0.114 * b
        return a.astype(np.float32)
    return np.asarray(img.convert("L"), dtype=np.float32)


def _load_template(path: str | Path) -> np.ndarray:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(str(p))
    from PIL import Image
    try:
        im = Image.open(io.BytesIO(p.read_bytes()))
        im.load()
    except Exception as e:  # 不是图片 / 文件损坏
        raise ValueError(f"模板无法解码为图片: {e}")
    g = _to_gray_array(im)
    if g.size == 0:
        raise ValueError("模板是空图")
    return g


def _box_sum(a: np.ndarray, h: int, w: int) -> np.ndarray:
    """每个 h×w 窗口的元素和，返回 (H-h+1, W-w+1)。"""
    ii = np.zeros((a.shape[0] + 1, a.shape[1] + 1), dtype=np.float64)
    ii[1:, 1:] = a.cumsum(0).cumsum(1)
    return ii[h:, w:] - ii[:-h, w:] - ii[h:, :-w] + ii[:-h, :-w]


def _correlate(img: np.ndarray, tmpl: np.ndarray) -> np.ndarray:
    """窗口内 patch 与模板的乘积和，返回 (H-h+1, W-w+1)。

    卷积核取模板翻转，full 卷积再把起点从 (h-1,w-1) 挪回 (0,0)，即得相关。
    """
    H, W = img.shape
    h, w = tmpl.shape
    fh, fw = H + h - 1, W + w - 1
    FI = np.fft.rfft2(img, (fh, fw))
    FT = np.fft.rfft2(tmpl[::-1, ::-1], (fh, fw))
    full = np.fft.irfft2(FI * FT, (fh, fw))
    return full[h - 1:H, w - 1:W]


def ncc_map(img: np.ndarray, tmpl: np.ndarray) -> np.ndarray:
    """归一化互相关图，值域 [-1,1]，形状 (H-h+1, W-w+1)。"""
    img = img.astype(np.float64)
    tmpl = tmpl.astype(np.float64)
    H, W = img.shape
    h, w = tmpl.shape
    if h > H or w > W:
        raise ValueError(f"模板 {w}x{h} 大于搜索区域 {W}x{H}")

    n = float(h * w)
    s1 = _box_sum(img, h, w)                 # ΣI
    s2 = _box_sum(img * img, h, w)           # ΣI²
    mean = s1 / n
    var = np.maximum(s2 - s1 * s1 / n, 0.0)  # Σ(I-μI)²

    tm = tmpl - tmpl.mean()
    t_var = float((tm * tm).sum())
    if t_var <= EPS:
        raise ValueError("模板是纯色图，NCC 无法定位（换一张有纹理的模板）")

    st = _correlate(img, tm) - mean * tm.sum()
    denom = np.sqrt(np.maximum(var, 0.0) * t_var) + EPS
    return st / denom


# ---------------------------------------------------------------- 主入口

def _parse_rect(rect) -> list[int] | None:
    if not rect:
        return None
    if isinstance(rect, str):
        rect = [p for p in rect.replace(";", ",").split(",") if p.strip()]
    try:
        vals = [int(round(float(x))) for x in rect]
    except Exception:
        raise ValueError(f"rect 需要 x,y,w,h 四个整数，收到 {rect!r}")
    if len(vals) != 4 or vals[2] <= 0 or vals[3] <= 0:
        raise ValueError(f"rect 需要 x,y,w,h 四个整数（宽高为正），收到 {rect!r}")
    import ctypes
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass
    return vals


def _virtual_screen(cfg: dict) -> tuple[list[int], list[dict]]:
    """虚拟屏整体 bbox 与显示器清单。"""
    from . import capture as cap
    mons = cap.Screen(cfg or {}).monitors()
    if not mons:
        return [0, 0, 1920, 1080], []
    x0 = min(m["rect"][0] for m in mons)
    y0 = min(m["rect"][1] for m in mons)
    x1 = max(m["rect"][0] + m["rect"][2] for m in mons)
    y1 = max(m["rect"][1] + m["rect"][3] for m in mons)
    return [x0, y0, x1 - x0, y1 - y0], mons


def _pick_peaks(score: np.ndarray, threshold: float, limit: int,
                tw: int, th: int) -> list[tuple[int, int, float]]:
    """按分数降序取峰，并按模板尺寸做非极大值抑制。"""
    ys, xs = np.where(score >= threshold)
    if ys.size == 0:
        return []
    order = np.argsort(score[ys, xs])[::-1]
    keep: list[tuple[int, int, float]] = []
    min_dx, min_dy = max(2, tw // 2), max(2, th // 2)
    for k in order:
        y, x = int(ys[k]), int(xs[k])
        if any(abs(x - kx) < min_dx and abs(y - ky) < min_dy for kx, ky, _ in keep):
            continue
        keep.append((x, y, float(score[y, x])))
        if len(keep) >= limit:
            break
    return keep


def find_on_screen(capture_cfg: dict | None, template_path: str | Path,
                   rect=None, threshold: float = 0.85, max_results: int = 5,
                   max_w: int = 0) -> dict:
    """在屏幕上找模板，返回可直接点击的命中列表。

    rect       : [x,y,w,h] 只搜这块区域（屏幕绝对坐标），None 为整屏
    threshold  : NCC 阈值，0~1，默认 0.85
    max_results: 最多返回几个命中（互相重叠的会被抑制）
    max_w      : >0 时先把画面缩到这个宽度再匹配，快但精度略降
    """
    t0 = time.perf_counter()
    tmpl = _load_template(template_path)
    th, tw = tmpl.shape

    from . import capture as cap
    sc = cap.Screen(capture_cfg or {})
    vscreen, mons = _virtual_screen(capture_cfg or {})

    area = _parse_rect(rect) or list(vscreen)
    ax, ay, aw, ah = area

    bgra = sc.grab(aw, ah, rect=area)
    img = _to_gray_array(bgra)
    scale = 1.0

    if max_w and aw > max_w:
        from PIL import Image
        scale = max_w / float(aw)
        img = _to_gray_array(Image.fromarray(img).resize(
            (max_w, max(1, int(round(ah * scale)))), Image.Resampling.BILINEAR))
        tmpl_s = _to_gray_array(Image.fromarray(tmpl).resize(
            (max(1, int(round(tw * scale))), max(1, int(round(th * scale)))),
            Image.Resampling.BILINEAR))
        tw_s, th_s = tmpl_s.shape[1], tmpl_s.shape[0]
    else:
        tmpl_s, tw_s, th_s = tmpl, tw, th

    if th_s > img.shape[0] or tw_s > img.shape[1]:
        raise ValueError(f"模板缩放后 {tw_s}x{th_s} 仍大于搜索区域 {img.shape[1]}x{img.shape[0]}")

    score = ncc_map(img, tmpl_s)
    peaks = _pick_peaks(score, float(threshold), max(1, int(max_results)), tw_s, th_s)

    hits = []
    for x, y, s in peaks:
        sx = ax + int(round(x / scale))
        sy = ay + int(round(y / scale))
        hits.append({
            "rect": [sx, sy, tw, th],
            "center": [sx + tw // 2, sy + th // 2],
            "score": round(s, 4),
        })

    return {
        "template": str(template_path),
        "template_size": [tw, th],
        "screen": [vscreen[2], vscreen[3]],
        "area": area,
        "scale": round(scale, 4),
        "threshold": float(threshold),
        "count": len(hits),
        "hits": hits,
        "monitors": len(mons),
        "ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def find_in_image(img, template, threshold: float = 0.85, max_results: int = 5) -> dict:
    """纯内存版（供自检/回归用），坐标相对传入图像左上角。"""
    g = _to_gray_array(img)
    tmpl = _to_gray_array(template) if not isinstance(template, (str, Path)) else _load_template(template)
    th, tw = tmpl.shape
    score = ncc_map(g, tmpl)
    peaks = _pick_peaks(score, float(threshold), max(1, int(max_results)), tw, th)
    hits = [{"rect": [x, y, tw, th], "center": [x + tw // 2, y + th // 2],
             "score": round(s, 4)} for x, y, s in peaks]
    return {"count": len(hits), "hits": hits, "template_size": [tw, th]}


def match_multiscale(img, tmpl, scales: tuple[float, ...] = SCALES,
                     threshold: float = 0.85) -> dict:
    """逐档缩放模板做 NCC，返回最优命中（红队 D1 多尺度原语）。

    返回 ``{"score","scale","box","center"}``；无命中时 score=0、box 为模板原尺寸。
    与 a11y_visual.match_multiscale 同口径，但本函数不依赖无障碍层。
    """
    from PIL import Image
    g = _to_gray_array(img)
    t = _to_gray_array(tmpl)
    th0, tw0 = t.shape
    best: dict = {"score": 0.0, "scale": 1.0,
                  "box": [0, 0, tw0, th0], "center": [tw0 // 2, th0 // 2]}
    for s in scales:
        if abs(s - 1.0) < 1e-6:
            ts = t
        else:
            nw = max(2, int(round(tw0 * s)))
            nh = max(2, int(round(th0 * s)))
            ts = np.asarray(Image.fromarray(t.astype(np.uint8)).resize(
                (nw, nh), Image.LANCZOS), dtype=np.float32)
        if ts.shape[0] > g.shape[0] or ts.shape[1] > g.shape[1]:
            continue
        try:
            score = ncc_map(g, ts)
        except ValueError:
            continue
        ys, xs = np.where(score >= threshold)
        if ys.size == 0:
            continue
        i = int(np.argmax(score[ys, xs]))
        y, x = int(ys[i]), int(xs[i])
        sc = float(score[y, x])
        if sc > best["score"]:
            best = {"score": round(sc, 4), "scale": round(s, 3),
                    "box": [x, y, ts.shape[1], ts.shape[0]],
                    "center": [x + ts.shape[1] // 2, y + ts.shape[0] // 2]}
    return best


def selftest() -> dict:
    """造一张带纹理的假屏，裁一块当模板，验证能原样找回。"""
    rng = np.random.default_rng(7)
    screen = (rng.random((240, 360)) * 120 + 60).astype(np.float32)
    # 画一个高对比的十字，避免纯噪声自相关导致峰过宽
    screen[100:130, 150:180] = 250.0
    screen[112:118, 140:190] = 10.0
    tmpl = screen[96:136, 144:186].copy()
    r = find_in_image(screen, tmpl, threshold=0.6)
    best = r["hits"][0] if r["hits"] else None
    ok = bool(best) and abs(best["rect"][0] - 144) <= 1 and abs(best["rect"][1] - 96) <= 1
    return {"ok": ok, "expect": [144, 96], "got": (best or {}).get("rect"),
            "score": (best or {}).get("score"), "hits": r["count"]}


if __name__ == "__main__":
    import json
    print(json.dumps(selftest(), ensure_ascii=False))
