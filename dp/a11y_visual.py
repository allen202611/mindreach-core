# -*- coding: utf-8 -*-
"""视觉兜底：a11y 回退链的第 6 档（自绘控件 / 无 UIA 节点）。

为什么要有这一档：前面五档（aid → name_exact → name_contains → ctype_path → anchor）
全靠 UIA 节点。自绘控件（Canvas 画的按钮、游戏化界面、部分 Electron/DirectUI 面板）
在 UIA 树里根本不存在，前面五档一律 NOT_FOUND。这一档用"看得见的样子"兜底。

两条路子，永远先图后字：
  1. visual_template  按教过的模板做灰度多尺度归一化互相关（0.8~1.25 覆盖缩放）
  2. visual_ocr       模板找不到时，用 Windows OCR 定位文字中心（图标类可按
                      「图标模板 + 邻近文字」组合判定）

硬规矩（写死在代码里，不给调用方绕过）：
  * 置信度 < CONF_MIN（0.85）→ LOW_CONFIDENCE，一个字都不点；
  * 只截目标窗口，不截全屏；窗口不在工作区（竖屏）内 → 直接拒，不猜；
  * 点完必须回读：重拍一次比对点击邻域，没变化报 VISUAL_UNCONFIRMED 并停手；
  * 同一目标最多重试 1 次（RETRY_MAX），不做"多点几次总能中"。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import numpy as np

from .util import ROOT, envelope
from . import a11y_human
# 放行 / 回读 / 连续动作门槛复用视觉主线常量，不复制数字（红队 B1）
from .vision_llm import CONF_MIN, CONF_RECHECK, CONF_GO, TEMPLATE_ASK_FLOOR

STRUCT_MIN = 6.0          # 模板灰度标准差低于它 = 几乎纯色，不当锚点
PATCH_STD_MIN = 3.0       # 画面里这一块本身太平（空白/纯色）时不给分
SCALES = (0.8, 0.9, 1.0, 1.1, 1.25)
RETRY_MAX = 1             # 同目标最多重试 1 次
CHANGE_MIN = 2.0          # 点击前后邻域平均灰度差阈值（低于它算"没变化"）
TPL_DIR = ROOT / "templates"
EVID_DIR = ROOT / "logs" / "visual"


# ---------------------------------------------------------------- 主题 / DPI

def current_theme() -> str:
    """当前系统主题：light / dark。读注册表，读不到按 light 处理。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            v, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
            return "light" if int(v) else "dark"
    except Exception:  # noqa: BLE001
        return "light"


def _window_dpi(hwnd: int) -> int:
    try:
        import ctypes
        return int(ctypes.windll.user32.GetDpiForWindow(hwnd) or 96)
    except Exception:  # noqa: BLE001
        return 96


# ---------------------------------------------------------------- 截图

def window_rect(hwnd: int) -> list[int] | None:
    """窗口外框 [x, y, w, h]；最小化（-32000）返回 None。"""
    try:
        import ctypes
        from ctypes import wintypes
        r = wintypes.RECT()
        if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return None
        x, y, w, h = int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top)
        if w <= 0 or h <= 0 or x <= -30000 or y <= -30000:
            return None
        return [x, y, w, h]
    except Exception:  # noqa: BLE001
        return None


def capture_gray(cfg: dict, hwnd: int, rect: list[int] | None = None) -> dict:
    """只截目标窗口（或其内部一块），返回灰度图。

    不截全屏：先取窗口外框，只抓这一块；rect 给的是"相对窗口的偏移矩形"。
    """
    from .capture import Screen, to_gray

    wr = window_rect(hwnd)
    if not wr:
        return {"ok": False, "code": "BAD_HWND", "msg": "窗口不可见或已最小化，抓不到图"}
    wx, wy, ww, wh = wr
    ax, ay, aw, ah = wx, wy, ww, wh
    if rect:
        ax, ay, aw, ah = wx + int(rect[0]), wy + int(rect[1]), int(rect[2]), int(rect[3])
        # 夹回窗口内，绝不越界去抓别处
        ax = max(wx, min(ax, wx + ww - 1))
        ay = max(wy, min(ay, wy + wh - 1))
        aw = max(1, min(aw, wx + ww - ax))
        ah = max(1, min(ah, wy + wh - ay))
    sc = Screen((cfg or {}).get("capture") or {})
    try:
        bgra = sc.grab(aw, ah, (ax, ay, aw, ah))
        gray = to_gray(bgra)
    finally:
        try:
            sc.close()
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "gray": gray, "abs_rect": [ax, ay, aw, ah],
            "win_rect": wr, "offset": [ax - wx, ay - wy]}


# ---------------------------------------------------------------- 模板匹配

def _box_sums(a: np.ndarray, h: int, w: int) -> np.ndarray:
    """(H,W) 上每个 h×w 窗口的和，返回 (H-h+1, W-w+1)。"""
    ii = np.zeros((a.shape[0] + 1, a.shape[1] + 1), dtype=np.float64)
    ii[1:, 1:] = np.cumsum(np.cumsum(a, axis=0), axis=1)
    return (ii[h:, w:] - ii[:-h, w:] - ii[h:, :-w] + ii[:-h, :-w])


def _prep(a: np.ndarray) -> np.ndarray:
    """轻微高斯模糊：压掉屏幕噪声/抗锯齿毛刺，保留边和文字笔画。"""
    if a.shape[0] < 3 or a.shape[1] < 3:
        return a.astype(np.float32, copy=False)
    from PIL import Image, ImageFilter
    im = Image.fromarray(a.astype(np.uint8)).filter(ImageFilter.GaussianBlur(0.6))
    return np.asarray(im, dtype=np.float32)


def structure_of(tpl: np.ndarray) -> float:
    """模板的结构强度（灰度标准差）。太小的模板不值得信：一片纯色哪里都像。"""
    return float(np.std(tpl.astype(np.float32)))


def ncc(img: np.ndarray, tpl: np.ndarray, prepared: bool = False) -> tuple[float, tuple[int, int]]:
    """归一化互相关（零均值、按局部标准差归一）。

    prepared=True 表示两边的模糊已由调用方做过（多尺度循环里避免重复模糊）。
    返回 (最高分 0~1, (x, y) 左上角)。图或模板太小时返回 (0, (0,0))。
    """
    H, W = img.shape
    h, w = tpl.shape
    if h > H or w > W or h < 2 or w < 2:
        return 0.0, (0, 0)
    img = img.astype(np.float32, copy=False) if prepared else _prep(img)
    tpl = tpl.astype(np.float32, copy=False) if prepared else _prep(tpl)
    tpl_c = tpl - float(tpl.mean())
    std_t = float(np.sqrt((tpl_c ** 2).sum()))
    if std_t < 1e-6:                      # 纯色模板没有可匹配的结构
        return 0.0, (0, 0)

    s1 = _box_sums(img.astype(np.float64), h, w)
    s2 = _box_sums(img.astype(np.float64) ** 2, h, w)
    n = float(h * w)
    var = s2 - (s1 ** 2) / n
    std_patch = np.sqrt(np.maximum(var, 0.0))
    # 空白处（局部几乎没有起伏）不能给分：除以极小的 std 会把纯色算成 1.0，
    # 那正是"点错地方"的来源。低于 PATCH_STD_MIN 的位置直接判为不可信。
    flat = std_patch < PATCH_STD_MIN
    std_safe = np.where(flat, 1.0, std_patch)

    # 相关：用 FFT 算 sum(img_patch * tpl_c)
    pad = np.zeros((H, W), dtype=np.float32)
    pad[:h, :w] = tpl_c
    corr = np.real(np.fft.ifft2(np.fft.fft2(img) * np.conj(np.fft.fft2(pad))))
    corr = corr[: H - h + 1, : W - w + 1]

    ncc_map = corr / (std_safe * std_t)
    ncc_map[flat] = -1.0
    idx = int(np.argmax(ncc_map))
    score = float(ncc_map.ravel()[idx])
    y, x = divmod(idx, ncc_map.shape[1])
    return max(0.0, min(1.0, score)), (int(x), int(y))


def _resize(gray: np.ndarray, scale: float) -> np.ndarray:
    if abs(scale - 1.0) < 1e-6:
        return gray
    from PIL import Image
    im = Image.fromarray(gray.astype(np.uint8))
    nw = max(2, int(round(im.width * scale)))
    nh = max(2, int(round(im.height * scale)))
    return np.asarray(im.resize((nw, nh), Image.LANCZOS), dtype=np.uint8)


def match_multiscale(img: np.ndarray, tpl: np.ndarray,
                     scales: tuple[float, ...] = SCALES) -> dict:
    """多尺度匹配，返回最优 {score, scale, box}。

    box 是 1:1 尺度下的 [(x, y, w, h)]（已换算回原因尺寸），便于上层直接用。
    """
    best = {"score": 0.0, "scale": 1.0, "box": [0, 0, int(tpl.shape[1]), int(tpl.shape[0])]}
    img_p = _prep(img)                    # 模糊一次，五个尺度复用
    for s in scales:
        t = _resize(tpl, s)
        if t.shape[0] > img.shape[0] or t.shape[1] > img.shape[1]:
            continue
        score, (x, y) = ncc(img_p, t, prepared=True)
        if score > best["score"]:
            w1 = int(round(t.shape[1] / s))
            h1 = int(round(t.shape[0] / s))
            best = {"score": score, "scale": s,
                    "box": [int(round(x / s)), int(round(y / s)), w1, h1]}
    return best


# ---------------------------------------------------------------- 模板库

def tpl_path(name: str, theme: str | None = None) -> Path:
    base = TPL_DIR / name
    theme = theme or current_theme()
    cand = base / f"{theme}.png"
    if cand.exists():
        return cand
    other = "dark" if theme == "light" else "light"
    alt = base / f"{other}.png"
    return alt if alt.exists() else base / "tpl.png"


def load_template(name: str, theme: str | None = None) -> np.ndarray:
    from PIL import Image
    p = tpl_path(name, theme)
    im = Image.open(p).convert("L")
    return np.asarray(im, dtype=np.uint8)


def save_template(name: str, gray: np.ndarray, meta: dict | None = None) -> dict:
    """存一套模板：<name>/light.png 或 dark.png + meta.json（DPI、主题、来源）。"""
    from PIL import Image
    d = TPL_DIR / name
    d.mkdir(parents=True, exist_ok=True)
    theme = (meta or {}).get("theme") or current_theme()
    Image.fromarray(gray.astype(np.uint8)).save(d / f"{theme}.png")
    m = dict(meta or {})
    m.setdefault("theme", theme)
    m.setdefault("saved_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
    mp = d / "meta.json"
    old = {}
    if mp.exists():
        try:
            old = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            old = {}
    old.update(m)
    old.setdefault("variants", {})
    old["variants"][theme] = {"size": [int(gray.shape[1]), int(gray.shape[0])],
                              "dpi": m.get("dpi"), "at": m["saved_at"]}
    mp.write_text(json.dumps(old, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"path": str(d / f"{theme}.png"), "meta": str(mp), "theme": theme}


# ---------------------------------------------------------------- 定位

def _in_workspace(cfg: dict, wr: list[int]) -> dict:
    """窗口必须落在工作区（竖屏）里，否则不碰——主屏是别人的。"""
    try:
        from . import workspace
        r = workspace.resolved(cfg or {})
        if r.get("code") != "OK":
            return {"ok": False, "code": r.get("code") or "WORKSPACE_UNKNOWN",
                    "msg": "还不清楚哪块屏可以用，先确认屏幕分区"}
        x, y, w, h = wr                      # [x, y, w, h]
        ws = workspace.is_workspace_rect(cfg or {}, [x, y, w, h])
        if ws.get("inside"):
            return {"ok": True}
        pr = workspace.is_protected_rect(cfg or {}, [x, y, w, h])
        code = "IN_PROTECTED_AREA" if pr.get("inside") else "WINDOW_OFF_ALLOWED_SCREEN"
        return {"ok": False, "code": code, "msg": "目标窗口不在工作区里，我不动手"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "code": "WORKSPACE_UNKNOWN", "msg": str(e)}


def _evidence(tag: str, payload: dict) -> str:
    """把一次视觉判定的证据落到 logs/visual/，返回文件路径。"""
    try:
        EVID_DIR.mkdir(parents=True, exist_ok=True)
        p = EVID_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{tag}.json"
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(p)
    except Exception:  # noqa: BLE001
        return ""


def resolve(hwnd: int, desc, cfg: dict | None = None, region: list[int] | None = None,
            theme: str | None = None, scales: tuple[float, ...] = SCALES) -> dict:
    """视觉定位：先模板、后 OCR。

    desc 三种写法：
      "保存"                                  → 纯文字（走 OCR）
      {"text": "保存"}                        → 同上，显式
      {"template": "notepad-save"}            → 纯模板
      {"template": "notepad-save", "text": "保存"}  → 图 + 邻近文字组合判定
    region：相对窗口的搜索区域 [dx, dy, w, h]；不给就整窗。
    """
    cfg = cfg or {}
    wr = window_rect(hwnd)
    if not wr:
        return _fail("BAD_HWND", "窗口不可见或已最小化")
    ws = _in_workspace(cfg, wr)
    if not ws.get("ok"):
        return _fail(ws["code"], ws["msg"])
    cov = _covered(hwnd, wr)
    if not cov.get("ok"):
        return _fail(cov["code"], cov["msg"])

    if isinstance(desc, str):
        desc = {"text": desc}
    if not isinstance(desc, dict) or not (desc.get("template") or desc.get("text")):
        return _fail("BAD_DESC", "desc 要么是文字，要么给 {template|text}")

    cap = capture_gray(cfg, hwnd, region)
    if not cap.get("ok"):
        return _fail(cap["code"], cap["msg"])
    img = cap["gray"]
    ox, oy = cap["offset"]
    win_x, win_y = wr[0], wr[1]
    tpl_name = desc.get("template")
    want_text = desc.get("text")

    ev: dict = {"hwnd": hwnd, "win_rect": wr, "region": region,
                "offset": [ox, oy], "theme": theme or current_theme(),
                "dpi": _window_dpi(hwnd), "desc": desc, "scale_used": 1.0}

    # ① 模板
    tpl_box = None
    if tpl_name:
        try:
            tpl = load_template(tpl_name, theme)
            ev["template"] = str(tpl_path(tpl_name, theme))
            ev["tpl_size"] = [int(tpl.shape[1]), int(tpl.shape[0])]
            ev["tpl_structure"] = round(structure_of(tpl), 2)
            if ev["tpl_structure"] < STRUCT_MIN:
                env = _fail("LOW_STRUCTURE",
                            f"模板几乎没有结构（std={ev['tpl_structure']} < {STRUCT_MIN}），"
                            "一片纯色在哪都像，没法当锚点")
                env["data"] = {"evidence": _evidence("lowstructure", ev)}
                env["human"] = "这个模板太素了，我拿它比对容易认错，得重新框一块有字或边框的"
                return env
            m = match_multiscale(img, tpl, scales)
            ev["template_score"] = round(m["score"], 4)
            ev["scale_used"] = m["scale"]
            tpl_box = m["box"]
        except FileNotFoundError:
            ev["template"] = "missing"
        except Exception as e:  # noqa: BLE001
            ev["template_error"] = str(e)

    if tpl_box and ev.get("template_score", 0) >= CONF_MIN:
        x, y, w, h = tpl_box
        # 图 + 邻近文字：模板命中后再用 OCR 在附近找一眼，找到就加强证据
        if want_text:
            near = [x - 4, y - 4, w + 8, h + 8]
            hit = _ocr_in(img, near, want_text, cfg)
            if hit:
                ev["nearby_text"] = hit
            else:
                ev["nearby_text"] = None
                ev["note"] = "模板命中但邻近没读到文字，按模板结果算"
        ev["evidence"] = _evidence("tpl", ev)
        return _ok("visual_template", [win_x + x, win_y + y, w, h], ev["template_score"],
                   ev, screen_point=[win_x + x + w // 2, win_y + y + h // 2])

    # ①' 本地视觉复核（只在"中间地带"用：模板分落在 [ASK_FLOOR, 0.85) 才问视觉模型）
    #    ≥0.85 上面已经直接用；<ASK_FLOOR 后面直接判 LOW_CONFIDENCE 不点。
    score_mid = float(ev.get("template_score") or 0.0)
    try:
        from . import vision_llm
        vlm_on = bool((((cfg or {}).get("vision_llm") or {}).get("enabled", True)))
    except Exception:
        vision_llm = None
        vlm_on = False
    if vision_llm and vlm_on and tpl_name and score_mid > 0 and \
            TEMPLATE_ASK_FLOOR <= score_mid < CONF_MIN:
        try:
            from PIL import Image
            pil = Image.fromarray(img)          # 灰度窗口图（已含 region 偏移，无需再裁）
            d = vision_llm.recheck(
                hwnd, want_text or tpl_name, None, cfg or {}, score_mid,
                action_id=f"resolve:{hwnd}:{tpl_name}",
                task_id=str((cfg or {}).get("_task_id") or "resolve"),
                frame=pil)
        except Exception as e:                   # 视觉只是"多看一眼"，坏了不能把解析弄挂
            d = {"use": False, "path": "none", "why": f"{type(e).__name__}: {e}"}
        ev["vision_llm"] = {k: d.get(k) for k in ("use", "path", "score", "why")}
        if d.get("use") and d.get("path") == "vision" and d.get("rect"):
            vlm_score = float(d.get("score") or 0.0)
            # 放行门槛与视觉主线 CONF_MIN 对齐；<0.85 只提示不点（红队 B1）
            if vlm_score < CONF_MIN:
                env = _fail("LOW_CONFIDENCE",
                            f"视觉把握 {vlm_score:.2f} < {CONF_MIN}，只提示不点")
                env["data"] = {"best_score": vlm_score,
                               "evidence": _evidence("lowconf", ev)}
                return env
            x, y, w, h = (int(v) for v in d["rect"])
            # d["rect"] 已由 vision_llm.restore_rect 除回原图（裁剪后）坐标；
            # 这里再加窗口左上角 + region 偏移映射到屏幕。
            sx = win_x + ox + x
            sy = win_y + oy + y
            ev["vision_rect"] = [sx, sy, w, h]
            ev["evidence"] = _evidence("vlm", ev)
            # 0.85–0.95 放行但点完必回读；≥0.95 才允许不回读连续动作
            requires_recheck = vlm_score < CONF_GO
            return _ok("visual_llm", [sx, sy, w, h], vlm_score, ev,
                       screen_point=[sx + w // 2, sy + h // 2],
                       requires_recheck=requires_recheck,
                       continuous_ok=not requires_recheck)

    # ② OCR
    if want_text:
        hit = _ocr_in(img, [0, 0, img.shape[1], img.shape[0]], want_text, cfg)
        if hit:
            x, y, w, h = hit["rect"]
            ev["ocr"] = hit
            ev["evidence"] = _evidence("ocr", ev)
            return _ok("visual_ocr", [win_x + x, win_y + y, w, h], float(hit["conf"]),
                       ev, screen_point=[win_x + x + w // 2, win_y + y + h // 2])

    # 都不行：模板分数不够要单独报，别混成"没找到"
    score = float(ev.get("template_score") or 0.0)
    if tpl_name and score > 0 and score < CONF_MIN:
        env = _fail("LOW_CONFIDENCE",
                    f"最像的位置只有 {score:.2f}，低于门槛 {CONF_MIN}，不点")
        env["data"] = {"best_score": score, "evidence": _evidence("lowconf", ev),
                       "strategy": "visual_template" if score else ""}
        env["human"] = "我没看清那个控件在哪，不敢乱点"
        return env
    env = _fail("NOT_FOUND", "模板没命中、文字也没读到")
    env["data"] = {"evidence": _evidence("miss", ev)}
    env["human"] = a11y_human.failure_sentence("NOT_FOUND", None)
    return env


def _norm_text(s: str) -> str:
    """比较用：去空白、转小写。OCR 会把中文逐字拆开加空格（"文 件"）。"""
    return re.sub(r"\s+", "", s or "").lower()


def _ocr_in(img: np.ndarray, rel_rect: list[int], text: str, cfg: dict) -> dict | None:
    """在当前灰度图的一块里做 OCR 找文字；坐标是相对整窗的。"""
    from . import ocr as ocr_mod
    from PIL import Image
    x, y, w, h = [max(0, int(v)) for v in rel_rect]
    x2, y2 = min(img.shape[1], x + w), min(img.shape[0], y + h)
    if x2 <= x or y2 <= y:
        return None
    import io
    buf = io.BytesIO()
    Image.fromarray(img[y:y2, x:x2].astype(np.uint8)).save(buf, format="PNG")
    EVID_DIR.mkdir(parents=True, exist_ok=True)
    tmp = EVID_DIR / f"_ocr_{int(time.time() * 1000)}.png"
    try:
        tmp.write_bytes(buf.getvalue())
        data = ocr_mod.ocr_image(tmp)
    except Exception:  # noqa: BLE001
        return None
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass

    want = _norm_text(text)
    best = None
    for ln in (data or {}).get("lines") or []:
        got = _norm_text(ln.get("text") or "")
        if not got:
            continue
        if got == want:
            best, exact = ln, True
            break
        if want in got and best is None:
            best, exact = ln, False
    if best is None:
        return None
    bx, by, bw, bh = best["rect"]
    # OCR 置信度：Windows OCR 不逐行给分，用"文字完全相等"给高分、"包含"给次分
    conf = 0.93 if exact else 0.86
    return {"text": best.get("text"), "rect": [x + bx, y + by, bw, bh],
            "conf": conf, "exact": exact}


def _ok(strategy: str, rect: list[int], conf: float, ev: dict,
        screen_point: list[int] | None = None,
        requires_recheck: bool = False, continuous_ok: bool = False) -> dict:
    env = envelope("a11y.visual", {"strategy": strategy, "rect": list(rect),
                                   "confidence": round(float(conf), 4),
                                   "evidence": ev.get("evidence", ""),
                                   "screen_point": screen_point,
                                   "requires_recheck": requires_recheck,
                                   "continuous_ok": continuous_ok,
                                   "detail": ev})
    env["human"] = f"看着像『{strategy == 'visual_ocr' and '文字' or '图标'}』，把握 {conf:.2f}"
    return env


def _fail(code: str, msg: str) -> dict:
    env = envelope("a11y.visual", ok=False, code=code, msg=msg)
    env["human"] = a11y_human.failure_sentence(code, None)
    return env


# ---------------------------------------------------------------- 点击 + 回读

def _patch_mean(gray: np.ndarray, box: list[int]) -> np.ndarray:
    x, y, w, h = [int(v) for v in box]
    x, y = max(0, x), max(0, y)
    return gray[y:y + max(1, h), x:x + max(1, w)].astype(np.float32)


def click_visual(hwnd: int, hit: dict, cfg: dict | None = None,
                 click=None, retry: int = RETRY_MAX) -> dict:
    """点一次并回读：先拍、点、再拍，邻域没变化就 VISUAL_UNCONFIRMED。

    click：可注入的点击函数 (x, y) -> dict，测试用；默认走 control.Control。
    返回信封 data = {strategy, rect, confidence, changed, tries, evidence}
    """
    cfg = cfg or {}
    if not hit.get("ok"):
        return {"ok": False, "error": {"code": (hit.get("error") or {}).get("code") or "BAD_HIT",
                                       "msg": "定位没成功，不能点"}}
    data = hit.get("data") or {}
    conf = float(data.get("confidence") or 0)
    if conf < CONF_MIN:
        return _fail("LOW_CONFIDENCE", f"把握只有 {conf:.2f}，不够 {CONF_MIN}，不点")
    pt = data.get("screen_point") or []
    if len(pt) != 2:
        return _fail("BAD_HIT", "命中结果里没有落点")

    wr = window_rect(hwnd)
    box = data.get("rect") or [0, 0, 1, 1]
    # 点击前工作区复查（红队 D2）：落点压保护区 / 不在工作区 / 状态不确定一律拒，
    # 保守原则：拿不到显示器或配置解析失败也不许动作。
    from .sense import guard
    gr = guard.check_click_rect(cfg, box)
    if not gr.get("ok"):
        return _fail(gr.get("code") or "NOT_WORKSPACE",
                     gr.get("human") or "落点不在允许操作的工作区屏幕上，不点")
    # 点之前再确认一次：落点现在是不是还是我的窗口（别人盖上来就绝不点）
    own = owner_at(pt[0], pt[1])
    if own and own != int(hwnd):
        return _fail("WINDOW_OCCLUDED",
                     f"落点 ({pt[0]},{pt[1]}) 现在属于 hwnd {own}，不是我该点的窗口，不点")
    if wr:
        cov = _covered(hwnd, wr)
        if not cov.get("ok"):
            return _fail(cov["code"], cov["msg"])
    rel = [box[0] - wr[0], box[1] - wr[1], box[2], box[3]]
    pad = 6
    rel_pad = [rel[0] - pad, rel[1] - pad, rel[2] + 2 * pad, rel[3] + 2 * pad]

    before = capture_gray(cfg, hwnd, rel_pad)
    if not before.get("ok"):
        return _fail(before["code"], before["msg"])

    if click is None:
        def click(x, y):  # noqa: ANN001
            from .control import Control
            return Control(cfg).click(int(x), int(y))

    tries = 0
    while tries <= retry:
        tries += 1
        res = click(pt[0], pt[1]) or {}
        time.sleep(0.45)
        after = capture_gray(cfg, hwnd, rel_pad)
        if not after.get("ok"):
            break
        a, b = before["gray"], after["gray"]
        if a.shape != b.shape:
            changed, diff = True, 999.0
        else:
            diff = float(np.abs(a.astype(np.float32) - b.astype(np.float32)).mean())
            changed = diff >= CHANGE_MIN
        ev = {"hwnd": hwnd, "rect": box, "point": pt, "confidence": conf,
              "diff": round(diff, 3), "changed": changed, "try": tries}
        if changed:
            ev["evidence"] = _evidence("click-ok", ev)
            return envelope("a11y.visual.click",
                            {"strategy": data.get("strategy"), "rect": box,
                             "confidence": conf, "changed": True, "diff": round(diff, 3),
                             "tries": tries, "evidence": ev["evidence"],
                             "click": res if isinstance(res, dict) else None})
        before = after          # 用这一帧做下一次的基线

    ev["evidence"] = _evidence("click-unconfirmed", ev)
    env = _fail("VISUAL_UNCONFIRMED",
                f"点了 {tries} 次，界面没变化（灰度差 {ev.get('diff')} < {CHANGE_MIN}），停手")
    env["data"] = {"rect": box, "confidence": conf, "tries": tries,
                   "evidence": ev["evidence"]}
    env["human"] = "我按了，但画面没动，可能没点中，我先停下"
    return env


# ---------------------------------------------------------------- 教模板

def learn(hwnd: int, rel_rect: list[int], name: str, cfg: dict | None = None,
          text: str | None = None) -> dict:
    """从目标窗口的一块区域裁模板存盘（主题、DPI 一起记）。

    rel_rect 是相对窗口左上角的 [dx, dy, w, h]。
    """
    cfg = cfg or {}
    wr0 = window_rect(hwnd)
    if not wr0:
        return _fail("BAD_HWND", "目标窗口不可见或已最小化")
    cov = _covered(hwnd, wr0)
    if not cov.get("ok"):
        return _fail(cov["code"], cov["msg"] + "（教模板时被挡住会学到别人的画面）")
    cap = capture_gray(cfg, hwnd, rel_rect)
    if not cap.get("ok"):
        return _fail(cap["code"], cap["msg"])
    wr = cap["win_rect"]
    meta = {"name": name, "hwnd": hwnd, "win_title": _win_title(hwnd),
            "rect_in_window": [int(v) for v in rel_rect],
            "abs_rect": cap["abs_rect"], "dpi": _window_dpi(hwnd),
            "theme": current_theme(), "text": text}
    saved = save_template(name, cap["gray"], meta)
    return envelope("a11y.learn", {"name": name, "path": saved["path"],
                                   "meta": saved["meta"], "theme": saved["theme"],
                                   "dpi": meta["dpi"], "size": list(cap["gray"].shape[::-1])})


def _win_title(hwnd: int) -> str:
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(512)
        ctypes.windll.user32.GetWindowTextW(hwnd, buf, 512)
        return buf.value
    except Exception:  # noqa: BLE001
        return ""


def focused_hwnd() -> int:
    """当前前台窗口。没窗口返回 0（上层据此报 BAD_HWND，不会去截全屏）。"""
    try:
        import ctypes
        return int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:  # noqa: BLE001
        return 0


def owner_at(x: int, y: int) -> int:
    """屏幕上那一点归谁：返回顶层窗口 hwnd（没窗口返回 0）。"""
    try:
        import ctypes
        u = ctypes.windll.user32
        h = u.WindowFromPoint(ctypes.wintypes.POINT(int(x), int(y)))
        if not h:
            return 0
        root = u.GetAncestor(h, 2)          # GA_ROOT
        return int(root or h)
    except Exception:  # noqa: BLE001
        return 0


def _covered(hwnd: int, wr: list[int]) -> dict:
    """截屏前先确认那块地方确实是我的窗口：被别的窗口压住就报 WINDOW_OCCLUDED。

    否则截到的是别人的画面，模板会"匹配成功"然后点到别处——这是最危险的一种错。
    """
    x, y, w, h = wr
    probes = [(x + w // 2, y + h // 2), (x + w // 4, y + h // 3), (x + 3 * w // 4, y + h // 3)]
    for px, py in probes:
        own = owner_at(px, py)
        if own and own != int(hwnd):
            return {"ok": False, "code": "WINDOW_OCCLUDED",
                    "msg": f"目标窗口被另一个窗口压住了（{px},{py} 属于 hwnd {own}），"
                           "先把它提到前面再说"}
    return {"ok": True}


def pick_rect(hwnd: int, title_hint: str = "") -> dict:
    """在目标窗口上拉一个框（半透明遮罩，只覆盖该窗口，不碰别处）。

    返回 {ok, rect:[dx,dy,w,h]}（相对窗口左上角）；取消返回 CANCELLED。
    """
    wr = window_rect(hwnd)
    if not wr:
        return {"ok": False, "code": "BAD_HWND", "msg": "目标窗口不可见或已最小化"}
    try:
        import tkinter as tk
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "code": "NO_TK", "msg": f"没有 tkinter：{e}"}

    x, y, w, h = wr
    state: dict = {"start": None, "rect": None}
    root = tk.Tk()
    root.title("learn-target")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.attributes("-alpha", 0.30)
    root.geometry(f"{w}x{h}+{x}+{y}")
    root.configure(bg="#101418")
    cv = tk.Canvas(root, bg="#101418", highlightthickness=0, cursor="crosshair")
    cv.pack(fill="both", expand=True)
    cv.create_text(12, 12, anchor="nw", fill="#7dd3fc",
                   text=f"{title_hint or _win_title(hwnd)}\n拖一个框把目标圈起来 · Esc 取消")

    def on_down(e):  # noqa: ANN001
        state["start"] = (e.x, e.y)

    def on_drag(e):  # noqa: ANN001
        if state["start"]:
            cv.delete("sel")
            cv.create_rectangle(*state["start"], e.x, e.y,
                                outline="#22d3ee", width=2, tag="sel")

    def on_up(e):  # noqa: ANN001
        s = state["start"]
        if s:
            state["rect"] = [min(s[0], e.x), min(s[1], e.y), abs(e.x - s[0]), abs(e.y - s[1])]
        root.destroy()

    cv.bind("<ButtonPress-1>", on_down)
    cv.bind("<B1-Motion>", on_drag)
    cv.bind("<ButtonRelease-1>", on_up)
    root.bind("<Escape>", lambda _e: root.destroy())
    root.lift()
    try:
        root.focus_force()
    except Exception:  # noqa: BLE001
        pass
    root.mainloop()

    r = state["rect"]
    if not r or r[2] < 6 or r[3] < 6:
        return {"ok": False, "code": "CANCELLED", "msg": "没有框出有效区域"}
    return {"ok": True, "rect": r}


# ---------------------------------------------------------------- CLI

def _usage() -> str:
    return ("用完：learn-target --name <模板名> [--hwnd H] [--rect dx,dy,w,h] [--text 文字] "
            "[--both]\n      resolve --template <名字>|--text <文字> [--hwnd H]\n"
            "      click --template <名字>|--text <文字> [--hwnd H]")


def cli(argv: list[str]) -> dict:
    """巧手 learn-target / a11y-visual 的子命令入口。"""
    import argparse
    from .util import load_config
    p = argparse.ArgumentParser(prog="learn-target", add_help=False)
    p.add_argument("action", nargs="?", default="learn-target")
    p.add_argument("--name")
    p.add_argument("--hwnd", type=int, default=0)
    p.add_argument("--rect")
    p.add_argument("--text")
    p.add_argument("--template")
    p.add_argument("--both", action="store_true", help="深浅色各存一套（需人工切主题两次）")
    p.add_argument("--region")
    p.add_argument("extra", nargs="*", help="也可直接把要找的文字放这里（顶层会搬走 --text）")
    args, unknown = p.parse_known_args(list(argv or []))
    if args.action in ("resolve", "click") and not args.text:
        # 顶层 main() 会把 --text 提到最前面吃掉，这里用位置参数兜住
        cand = [a for a in list(args.extra) + list(unknown) if not str(a).startswith("-")]
        if cand:
            args.text = cand[0]
    cfg = load_config()
    hwnd = int(args.hwnd or 0) or focused_hwnd()

    if args.action in ("learn-target", "learn"):
        if not args.name:
            return envelope("a11y.visual.cli", ok=False, code="BAD_ARGS",
                            msg="要 --name <模板名>\n" + _usage())
        if not hwnd:
            return _fail("BAD_HWND", "现在没有前台窗口，先点一下目标窗口再来")
        wr = window_rect(hwnd)
        if not wr:
            return _fail("BAD_HWND", f"窗口 {hwnd} 不可见")
        ws = _in_workspace(cfg, wr)
        if not ws.get("ok"):
            return _fail(ws["code"], ws["msg"] + "（只在竖屏里教模板）")

        rounds = 2 if args.both else 1
        out = []
        for i in range(rounds):
            if args.rect and i == 0:
                rel = [int(v) for v in str(args.rect).split(",")]
            else:
                if i == 1:
                    print("请把系统/应用主题切到另一套（深色↔浅色），回车继续…", flush=True)
                    try:
                        input()
                    except EOFError:
                        pass
                picked = pick_rect(hwnd, args.name)
                if not picked.get("ok"):
                    return _fail(picked["code"], picked["msg"])
                rel = picked["rect"]
            time.sleep(0.15)                       # 让遮罩彻底消失再截图
            r = learn(hwnd, rel, args.name, cfg, text=args.text)
            if not r.get("ok"):
                return r
            out.append(r["data"])
            print(f"[{i + 1}/{rounds}] 已存 {r['data']['theme']} 变体 "
                  f"{r['data']['size']} dpi={r['data']['dpi']} → {r['data']['path']}", flush=True)
        d = out[-1]
        d["variants"] = [x["theme"] for x in out]
        env = envelope("a11y.visual.learn", d)
        env["human"] = (f"模板『{args.name}』教好了（{'/'.join(d['variants'])}），"
                        f"剧本里写 {{\"visual\": {{\"template\": \"{args.name}\"}}}} 就能用它")
        return env

    if args.action in ("resolve", "click"):
        desc = {}
        if args.template:
            desc["template"] = args.template
        if args.text:
            desc["text"] = args.text
        if not desc:
            return envelope("a11y.visual.cli", ok=False, code="BAD_ARGS", msg=_usage())
        region = [int(v) for v in args.region.split(",")] if args.region else None
        if not hwnd:
            return _fail("BAD_HWND", "现在没有前台窗口")
        hit = resolve(hwnd, desc, cfg, region=region)
        if args.action == "resolve" or not hit.get("ok"):
            return hit
        return click_visual(hwnd, hit, cfg)

    return envelope("a11y.visual.cli", ok=False, code="BAD_ACTION",
                    msg=f"不认识的动作 {args.action}\n{_usage()}")
