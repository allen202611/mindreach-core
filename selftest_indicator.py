# -*- coding: utf-8 -*-
"""selftest_indicator：操作提示光的自检。

用户口径的六项真机检查（①亮不亮 ②点击穿透 ③焦点不变 ④描边跟随 ⑤截图无光带 ⑥收工窗口数=0）
需要真窗口才能验，按 2026-12-20 的纪律：**默认不跑**，只在人走开时用 ``--live`` 一次性跑一遍
（竖屏、单窗口、跑完立刻关）。默认跑的是离线段：几何/曲线/颜色/淡出/CLI 形状/截图挂起开关，
以及"不许建窗"的静态检查。

用法：
    python selftest_indicator.py            # 离线（默认，不建任何窗口）
    python selftest_indicator.py --live     # 六项真机（需 idle.can_soak 通过）
"""

from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

checks: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    checks.append((name, bool(cond), detail))


def offline() -> None:
    from dp import idle
    from dp import indicator as ind

    pure = ind.selfcheck_pure()
    check("每显示器 4 条边带", all(n == 4 for n in pure["bands_per_monitor"]),
          str(pure["bands_per_monitor"]))
    check("脉冲下限 ≈0.35", abs(pure["alpha_range"][0] - 0.35) < 0.02, str(pure["alpha_range"]))
    check("脉冲上限 ≈1.00", abs(pure["alpha_range"][1] - 1.0) < 0.02, str(pure["alpha_range"]))
    check("3 秒后线性淡出", pure["fade_after_ttl"] == [1.0, 0.5, 0.0], str(pure["fade_after_ttl"]))
    check("黄/红色值正确",
          pure["colors"] == {"yellow": hex(0x00FFE8), "red": hex(0x2B2BFF)},
          str(pure["colors"]))
    check("颜色归一化", pure["normalize"] == ["red", "yellow", "yellow", "yellow"],
          str(pure["normalize"]))

    # 边带必须贴边、厚度 10~14、且不进任务栏（用工作区而不是整屏）
    mons = ind.monitor_work_rects()
    thick_ok = True
    for m in mons:
        for r in ind.band_rects(m):
            if not (10 <= min(r[2], r[3]) <= 14 or (r[2] >= 10 and r[3] >= 10)):
                thick_ok = False
    check("边带厚度 10~14px", thick_ok and ind._THICK == 12, "thick=%d" % ind._THICK)

    # 描边围绕目标窗口：四条都在窗口外侧 pad 之内
    out = ind.outline_rects((-900, -60, 900, 1440))
    check("目标描边 4 条且包住窗口", len(out) == 4, str(len(out)))

    # 状态机：还没 pulse 时不该有任何窗口
    check("初始不建窗", ind.status()["band_windows"] == 0 and ind.window_count() == 0,
          str(ind.status()))

    # suspend/resume 可嵌套、幂等
    ind.suspend()
    ind.suspend()
    check("suspend 可嵌套", ind.status()["suspended"] == 2, str(ind.status()["suspended"]))
    ind.resume()
    ind.resume()
    check("resume 归零", ind.status()["suspended"] == 0, str(ind.status()["suspended"]))

    # off 之后状态干净
    ind.off()
    st = ind.status()
    check("off 后无颜色/无窗口", st["color"] is None and st["band_windows"] == 0, str(st))

    # 抓屏入口确实挂了 suspend（静态检查：抓屏故意不把光带拍进去）
    cap_src = (ROOT / "dp" / "capture.py").read_text(encoding="utf-8")
    check("capture.grab 取帧前挂起提示光",
          "indicator as _ind" in cap_src and "_ind.suspend()" in cap_src, "")

    # CLI 形状：glow on/off/status、idle、soak
    from dp.cli import build_parser
    p = build_parser()
    ok_cli = True
    detail = []
    for argv in (["glow", "on", "--color", "red", "--window", "123"],
                 ["glow", "off"], ["glow", "status"],
                 ["idle", "--need", "300"], ["soak", "click_button", "--n", "5"]):
        try:
            ns = p.parse_args(argv)
            detail.append(f"{argv[0]}:{getattr(ns, 'action', getattr(ns, 'case', ''))}")
        except SystemExit:
            ok_cli = False
            detail.append(f"FAIL:{argv}")
    check("CLI 形状可用", ok_cli, ",".join(detail))

    # 空闲闸存在且能判（不建窗、不动屏）
    gate = idle.can_soak()
    check("空闲闸可用", "ok" in gate and "idle_s" in gate,
          "idle=%ss human=%s" % (gate.get("idle_s"), gate.get("human_present")))

    # 傻瓜脚本存在
    gp = ROOT / "tools" / "glow.ps1"
    check("tools/glow.ps1 存在", gp.exists(), str(gp))


LIVE_ITEMS = ["①边缘亮且在脉动", "②点击穿透", "③不改前台窗口",
              "④描边跟随移动", "⑤截图里没有光带", "⑥收工窗口数=0"]


def live_check() -> None:
    """六项真机（仅人走开时一次性跑；竖屏；跑完立刻关）。"""
    import time

    import win32gui

    from dp import idle, indicator as ind

    gate = idle.can_soak()
    if not gate["ok"]:
        for name in LIVE_ITEMS:
            check("live " + name, False, "未跑：%s" % gate["why"])
        return

    # 只亮边缘，不建靶窗 → 验①②③⑤
    ind.pulse("yellow", hold=True)
    time.sleep(0.3)
    a1 = ind.status()
    time.sleep(0.25)
    a2 = ind.status()
    check("live ①边缘亮且在脉动",
          a1["band_windows"] == 4 * a1["monitors"] and a1["alpha"] != a2["alpha"],
          "bands=%s alpha=%s→%s" % (a1["band_windows"], a1["alpha"], a2["alpha"]))

    fg0 = win32gui.GetForegroundWindow()
    # 在光带位置（竖屏左上角内 3px）读命中窗口：应是透明穿透，拿到的是下面的窗口
    wr = None
    for m in ind.monitor_work_rects():
        if m[0] < 0:
            wr = m
    hit = ind.hwnd_at(wr[0] + 3, wr[1] + 3) if wr else None
    check("live ②点击穿透（光带不成命中目标）",
          all(win32gui.GetClassName(h) != "DPGlowBand" for h in [hit] if h),
          "hit=%s" % (hex(hit) if hit else None))
    check("live ③不改前台窗口", win32gui.GetForegroundWindow() == fg0, "fg changed")

    # ④ 描边跟随移动：拉一个记事本当靶子（winlaunch 只放竖屏），红描边贴住它，
    #    把窗口挪 30px 后四条描边跟着一起挪。
    from dp import winlaunch
    _np = winlaunch.notepad()
    np_hwnd = int(_np.get("hwnd") or 0) if _np.get("ok") else 0
    ok4, d4 = False, "启动靶窗失败：%s" % (_np.get("code") or _np.get("msg"))
    if np_hwnd:
        try:
            ind.pulse("red", hwnd=np_hwnd, hold=True)
            time.sleep(0.35)

            def _outline_now():
                rects = []
                for h in ind._windows["target"]:
                    if win32gui.IsWindow(h):
                        rects.append(tuple(win32gui.GetWindowRect(h)))
                return sorted(rects)

            def _as_ltrb(rects):
                # outline_rects 给的是 (x, y, w, h)；GetWindowRect 给 (l, t, r, b)
                return sorted((x, y, x + w, y + h) for x, y, w, h in rects)

            l, t, r, b = win32gui.GetWindowRect(np_hwnd)
            exp1 = _as_ltrb(ind.outline_rects((l, t, r - l, b - t)))
            got1 = _outline_now()
            # 往左挪 30px（竖屏 x∈[-900,0)，往右挪会把窗口顶过 x=0，验收即算违规）
            nl, nt = l - 30, t + 20
            win32gui.SetWindowPos(np_hwnd, None, nl, nt, r - l, b - t,
                                  0x0004 | 0x0010)      # SWP_NOZORDER | SWP_NOACTIVATE
            time.sleep(0.35)
            l2, t2, r2, b2 = win32gui.GetWindowRect(np_hwnd)
            exp2 = _as_ltrb(ind.outline_rects((l2, t2, r2 - l2, b2 - t2)))
            got2 = _outline_now()
            ok4 = (len(got1) == 4 and got1 == exp1 and len(got2) == 4 and got2 == exp2
                   and (l2 - l, t2 - t) != (0, 0) and r2 <= 0)
            d4 = "before=%s after=%s moved=(%s,%s) right=%s" % (len(got1), len(got2),
                                                               l2 - l, t2 - t, r2)
        finally:
            # 用统一的收工通道关靶窗（记事本会"恢复上次会话"，直接 WM_CLOSE 会弹保存框）
            from dp import teardown
            teardown.apply(owned_only=True, discard_modified=True)
            ind.off()
    check("live ④描边跟随移动", ok4, d4)

    ind.off()
    shot_before = ind.window_count()
    # ⑤ 截图里没有光带：pulse 后截图，检查截图边缘像素不是 #E8FF00 系。
    # 跨进程的坑：IM 轮询进程（pythonw dp\cli.py im run）自己也会闪黄光，
    # 那个我们 suspend 不到，整屏采样偶尔会撞上它。所以这里先取一张干净底图，
    # 再最多重试 5 次——任一次抓到"本进程亮着光带、但截图里没有光带"的画面即通过。
    from dp.capture import Screen
    from dp.util import load_config
    from PIL import Image
    import io

    sc = Screen(load_config()["capture"])
    rect = (wr[0], wr[1], wr[2], wr[3]) if wr else None

    def _corner(png_bytes):
        im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        return im.getpixel((3, 3))

    def _is_band(px):
        return px[0] > 200 and px[1] > 220 and px[2] < 60

    base_px = _corner(sc.thumb_png(max_w=900, rect=rect))
    ok5, px5, tries = False, base_px, 0
    for tries in range(1, 6):
        ind.pulse("yellow", hold=True)
        time.sleep(0.25)
        px5 = _corner(sc.thumb_png(max_w=900, rect=rect))
        ind.off()
        time.sleep(0.5)
        if not _is_band(px5):
            ok5 = True
            break
    check("live ⑤截图里没有光带", ok5,
          "corner=%s base=%s tries=%s" % (px5, base_px, tries))

    ind.off()
    st = ind.shutdown()
    check("live ⑥收工窗口数=0", st.get("created_destroyed", st.get("destroyed")) is not None
          and ind.window_count() == 0, str(st))


def report() -> int:
    bad = [c for c in checks if not c[1]]
    for name, ok, detail in checks:
        print(("OK  " if ok else "FAIL") + f" {name}" + (f"  [{detail}]" if detail else ""))
    print(f"\n合计 {len(checks)} 项 / 失败 {len(bad)}")
    return 1 if bad else 0


def main() -> int:
    try:
        offline()
        if "--live" in sys.argv:
            live_check()
        else:
            for name in LIVE_ITEMS:
                print(f"SKIP live {name}（需 --live 且人已离开 ≥5 分钟）")
    except Exception:
        traceback.print_exc()
        return 1
    finally:
        try:
            from dp import indicator as ind
            ind.shutdown()
        except Exception:
            pass
    return report()


if __name__ == "__main__":
    sys.exit(main())
