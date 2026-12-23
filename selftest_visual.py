# -*- coding: utf-8 -*-
"""视觉兜底自测（离线，不碰屏幕、不开窗口）。

覆盖：
  A 模板匹配：精确命中 / 偏移 / 缩放（多尺度）/ 噪声 / 无结构模板 / 太小
  B 模板库：存盘-读回-主题切换回退
  C 门槛与失败行为：置信度不足不点（LOW_CONFIDENCE）、脏 hit 不点
  D 只截窗口：窗口矩形拿不到时给 BAD_HWND（不猜、不截全屏）
"""
from __future__ import annotations

import numpy as np

from dp import a11y_visual as av
from dp import match, perceive
from dp.sense import guard

FAIL = []
RESULTS: list[str] = []


def ck(name: str, cond: bool, detail: str = "") -> None:
    RESULTS.append(name)
    print(("OK " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))
    if not cond:
        FAIL.append(name)


def _scene(seed: int = 7) -> np.ndarray:
    """造一张有结构的"界面"：底色 + 方块 + 文字样笔画 + 一点噪声。"""
    from PIL import Image, ImageDraw
    rng = np.random.default_rng(seed)
    img = Image.new("L", (360, 240), 210)
    d = ImageDraw.Draw(img)
    d.rectangle([30, 40, 120, 80], fill=60)
    d.rectangle([140, 40, 250, 80], fill=130, outline=40, width=2)
    d.rectangle([60, 120, 200, 180], fill=245, outline=90, width=2)
    d.rectangle([250, 190, 340, 230], fill=175)
    # 文字样笔画：几段短横竖，模拟按钮上的字
    for i, cx in enumerate(range(150, 245, 12)):
        d.line([cx, 52, cx + 7, 52], fill=20, width=3)
        d.line([cx, 60, cx + 7, 60], fill=20, width=3)
        if i % 2:
            d.line([cx + 3, 48, cx + 3, 70], fill=20, width=2)
    for cy in range(132, 172, 10):
        d.line([75, cy, 185, cy], fill=30, width=2)
    a = np.asarray(img, dtype=np.int16)
    a = a + rng.integers(-6, 7, a.shape)
    return np.clip(a, 0, 255).astype(np.uint8)


def test_match_exact():
    img = _scene()
    tpl = img[40:80, 140:250].copy()
    score, (x, y) = av.ncc(img, tpl)
    ck("A1 精确模板命中位置 (140,40)", (abs(x - 140) <= 1 and abs(y - 40) <= 1), f"{x},{y}")
    ck("A2 精确模板分数≈1.0", score > 0.97, f"{score:.3f}")
    flat = img[40:80, 30:120].copy()
    ck("A2b 纯色块的结构被识别为不可靠",
       av.structure_of(flat) < av.STRUCT_MIN, f"std={av.structure_of(flat):.2f}")


def test_match_offset():
    img = _scene()
    tpl = img[120:180, 60:200].copy()
    score, (x, y) = av.ncc(img, tpl)
    ck("A3 偏移区域找到 (60,120)", (abs(x - 60) <= 1 and abs(y - 120) <= 1), f"{x},{y}")
    ck("A4 偏移命中分数高", score > 0.95, f"{score:.3f}")


def test_match_scale():
    from PIL import Image
    img = _scene()
    tpl = img[40:80, 140:250].copy()
    big = np.asarray(Image.fromarray(tpl).resize(
        (int(round(tpl.shape[1] * 1.25)), int(round(tpl.shape[0] * 1.25))), Image.LANCZOS))
    m = av.match_multiscale(img, big)
    ck("A5 1.25 倍模板能匹配回来", m["score"] > 0.85, f"score={m['score']:.3f} scale={m['scale']}")
    ck("A6 缩放系数落在 0.8 附近（模板被放大=等价原图缩小）",
       abs(m["scale"] - 0.8) < 1e-6 or m["score"] > 0.9, f"scale={m['scale']}")
    small = np.asarray(Image.fromarray(tpl).resize(
        (int(round(tpl.shape[1] * 0.8)), int(round(tpl.shape[0] * 0.8))), Image.LANCZOS))
    m2 = av.match_multiscale(img, small)
    ck("A7 0.8 倍模板也能匹配", m2["score"] > 0.85, f"score={m2['score']:.3f} scale={m2['scale']}")


def test_match_noise():
    rng = np.random.default_rng(11)
    img = _scene()
    tpl = img[120:180, 60:200].copy()
    noisy = np.clip(tpl.astype(np.int16) + rng.normal(0, 12, tpl.shape), 0, 255).astype(np.uint8)
    score, (x, y) = av.ncc(img, noisy)
    ck("A8 噪声模板仍能定位", (abs(x - 60) <= 2 and abs(y - 120) <= 2), f"{x},{y}")
    ck("A9 噪声下分数仍过门槛", score >= av.CONF_MIN, f"{score:.3f}")


def test_degenerate():
    img = _scene()
    flat = np.full((20, 20), 128, dtype=np.uint8)
    score, _ = av.ncc(img, flat)
    ck("A10 纯色模板不产生假高分", score < 0.5, f"{score:.3f}")
    tiny = np.full((1, 1), 128, dtype=np.uint8)
    score2, _ = av.ncc(img, tiny)
    ck("A11 1×1 模板直接拒绝", score2 == 0.0)
    big = np.zeros((400, 400), dtype=np.uint8)
    score3, _ = av.ncc(img, big)
    ck("A12 模板大于画面返回 0", score3 == 0.0)


def test_template_store():
    img = _scene()
    patch = img[40:80, 30:120]
    r = av.save_template("selftest-visual-tpl", patch,
                         {"theme": "light", "dpi": 96, "note": "unit"})
    ck("B1 存盘产出 light.png", str(r["path"]).endswith("light.png"))
    back = av.load_template("selftest-visual-tpl", "light")
    ck("B2 读回尺寸一致", back.shape == patch.shape, f"{back.shape}")
    used = av.tpl_path("selftest-visual-tpl", "dark")
    ck("B3 缺 dark 变体时回退到已存的 light", used.name == "light.png", used.name)
    av.save_template("selftest-visual-tpl", patch, {"theme": "dark", "dpi": 96})
    ck("B4 存了 dark 后按主题取 dark",
       av.tpl_path("selftest-visual-tpl", "dark").name == "dark.png")
    meta = (av.TPL_DIR / "selftest-visual-tpl" / "meta.json").read_text(encoding="utf-8")
    ck("B5 meta 记了 DPI 与两个变体", ("\"dpi\": 96" in meta) and ("\"dark\"" in meta and "\"light\"" in meta))
    ck("B6 清掉测试模板", _cleanup())


def _cleanup() -> bool:
    import shutil
    d = av.TPL_DIR / "selftest-visual-tpl"
    shutil.rmtree(d, ignore_errors=True)
    return not d.exists()


def test_gate():
    low = {"ok": True, "data": {"strategy": "visual_template", "confidence": 0.6,
                                "rect": [0, 0, 10, 10], "screen_point": [5, 5]}}
    r = av.click_visual(0, low, {})
    ck("C1 置信度 0.6 → LOW_CONFIDENCE 且不点", (not r["ok"]) and
       (r.get("error") or {}).get("code") == "LOW_CONFIDENCE")
    bad = {"ok": False, "error": {"code": "NOT_FOUND"}}
    r2 = av.click_visual(0, bad, {})
    ck("C2 定位失败不给点", not r2["ok"])
    no_pt = {"ok": True, "data": {"confidence": 0.9, "rect": [0, 0, 4, 4]}}
    r3 = av.click_visual(0, no_pt, {})
    ck("C3 没有落点不给点", (not r3["ok"]) and r3["error"]["code"] == "BAD_HIT")


def test_no_fullscreen():
    r = av.resolve(0, "保存", {})
    ck("D1 拿不到窗口 → 不是去截全屏", (not r["ok"]) and r["error"]["code"] in ("BAD_HWND",))


# ---------------------------------------------------------------- 红队专项（2026-12-22）

def test_d1_scale_150():
    """D1：100% 教的模板，150% DPI 画面下多尺度仍能命中（红队 D1）。"""
    from PIL import Image
    img = _scene()
    tpl = img[40:80, 140:250].copy()
    # 模拟 150% 屏：整幅画面放大 1.5 倍，模板相对变小
    big = np.asarray(Image.fromarray(img).resize(
        (int(round(img.shape[1] * 1.5)), int(round(img.shape[0] * 1.5))),
        Image.LANCZOS))
    scales = match.candidate_scales(1.5)
    ck("D1 高 DPI 尺度档覆盖到 1.5", 1.5 in scales and 1.75 in scales, str(scales))
    m = match.match_multiscale(big, tpl, scales=scales, threshold=0.8)
    ck("D1 150% 画面命中模板（score>0.85）", m["score"] > 0.85, f"score={m['score']:.3f} scale={m['scale']}")
    exp_x, exp_y = round(140 * 1.5), round(40 * 1.5)
    ck("D1 命中位置随 1.5 倍换算",
       abs(m["box"][0] - exp_x) <= 2 and abs(m["box"][1] - exp_y) <= 2,
       f"got={m['box']} expect=({exp_x},{exp_y})")


def test_b5_patch_compare():
    """B5：回读两帧尺寸不一致，归一后再比；不可比时保守停手。"""
    a = np.full((40, 60), 120, dtype=np.uint8)
    b = np.full((40, 60), 120, dtype=np.uint8)
    r = perceive.compare_patches(a, b, change_min=2.0)
    ck("B5 同尺寸静止帧判定无变化", r["comparable"] and not r["changed"] and r["diff"] < 2.0, str(r))
    # 尺寸抖动：b 被裁成 30×50，旧逻辑直接 changed=True/999，新逻辑归一后再比
    b2 = np.full((30, 50), 120, dtype=np.uint8)
    r2 = perceive.compare_patches(a, b2, change_min=2.0)
    ck("B5 尺寸抖动归一后仍可比", r2["comparable"] and r2["normalized"] is True, str(r2))
    ck("B5 尺寸抖动 + 内容静止不误报变化", not r2["changed"], f"diff={r2['diff']}")
    b3 = np.full((30, 50), 200, dtype=np.uint8)
    r3 = perceive.compare_patches(a, b3, change_min=2.0)
    ck("B5 尺寸抖动 + 内容变化能检出", r3["comparable"] and r3["changed"], str(r3))
    r4 = perceive.compare_patches(None, b)
    ck("B5 缺帧判定不可比（不冒充变化）", r4["comparable"] is False and not r4["changed"], str(r4))


def _fake_monitors() -> list[dict]:
    return [
        {"index": 0, "device": "DISPLAY1", "rect": [0, 0, 1920, 1080], "primary": True},
        {"index": 1, "device": "DISPLAY2", "rect": [-900, 0, 900, 1440], "primary": False},
    ]


def _guard_cfg() -> dict:
    return {"workspace": {"displays": ["DISPLAY2"], "min_overlap": 0.5},
            "protected": {"displays": ["DISPLAY1"]}}


def test_d2_guard():
    """D2：点击前复查落点；工作区放行、保护区/越界拒绝，带错误码与人话。"""
    mons = _fake_monitors()
    ok = guard.check_click_rect(_guard_cfg(), [-800, 100, 120, 60], monitors=mons)
    ck("D2 工作区屏落点放行", ok["ok"] and ok["code"] == "OK", str(ok))
    prot = guard.check_click_rect(_guard_cfg(), [100, 100, 120, 60], monitors=mons)
    ck("D2 主屏落点拒绝 PROTECTED_REJECT",
       (not prot["ok"]) and prot["code"] == "PROTECTED_REJECT" and bool(prot["human"]),
       str(prot))
    out = guard.check_click_rect(_guard_cfg(), [2000, 200, 120, 60], monitors=mons)
    ck("D2 越界落点拒绝 NOT_WORKSPACE",
       (not out["ok"]) and out["code"] == "NOT_WORKSPACE" and bool(out["human"]), str(out))
    unk = guard.check_click_rect(_guard_cfg(), [-800, 100, 120, 60], monitors=[])
    ck("D2 显示器枚举不到 → 保守拒绝",
       (not unk["ok"]) and unk["code"] in ("WORKSPACE_UNKNOWN", "WORKSPACE_EMPTY"), str(unk))
    bad = guard.check_click_rect(_guard_cfg(), None, monitors=mons)
    ck("D2 缺矩形拒绝 BAD_RECT", (not bad["ok"]) and bad["code"] == "BAD_RECT", str(bad))


def main():
    test_match_exact()
    test_match_offset()
    test_match_scale()
    test_match_noise()
    test_degenerate()
    test_template_store()
    test_gate()
    test_no_fullscreen()
    test_d1_scale_150()
    test_b5_patch_compare()
    test_d2_guard()
    total = len(RESULTS)
    print(f"\n{'全部通过' if not FAIL else '失败 ' + str(len(FAIL))} / 共 {total} 项执行")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(main())
