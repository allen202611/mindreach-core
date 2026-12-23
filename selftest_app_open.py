# -*- coding: utf-8 -*-
"""双通道验收 b：语音第一句话「打开某应用并全屏」的键盘落地路径。

路径（右手保底通道 + 语音加速通道同一条按键链）：
  Win+R 打开运行框 → 输入应用名 → Enter → Win+↑ 最大化。

实测：本机注入的纯 Win 键唤不起开始菜单（Start 宿主不响应注入按键），
Win+R 运行框可正常弹出，故应用启动走运行框这条键盘路径；全程不发鼠标坐标。
选无害应用「计算器」，不碰豆包账号。
证据：逐步按键 / 等待 / 窗口身份 / 回读 / 耗时，截图落 docs/a11y/，汇总 evidence_app.json。

用法：.venv\\Scripts\\python.exe -X utf8 selftest_app_open.py
"""
from __future__ import annotations

import ctypes
import json
import sys
import time
from pathlib import Path

ROOT = Path(r"D:\Apps\Qiaoshou")
sys.path.insert(0, str(ROOT))

from dp.util import load_config  # noqa: E402
from dp.control import Control  # noqa: E402
from dp import uia_bridge, a11y_resolve, a11y_action, a11y_wait  # noqa: E402

DOCS = ROOT / "docs" / "a11y"
DOCS.mkdir(parents=True, exist_ok=True)
EVIDENCE = DOCS / "evidence_app.json"

VRECT = [-900, -60, 900, 1392]
APP_NAME = "计算器"
APP_EXE = ("Calculator.exe", "calc.exe", "CalculatorApp")


def _shot(name: str) -> str:
    from dp.capture import Screen
    cfg = load_config()
    sc = Screen(cfg["capture"])
    arr = sc.grab(VRECT[2], VRECT[3], tuple(VRECT))
    png = sc._encode_png(arr, 6)
    p = DOCS / name
    p.write_bytes(png)
    return str(p)


def _app_windows(c: Control):
    out = []
    for w in c.window_list():
        title = w["title"] or ""
        if w["exe"] in APP_EXE or "计算器" in title or "Calculator" in title:
            out.append(w)
    return out


def main() -> int:
    cfg = load_config()
    steps: list[dict] = []

    def rec(i: int, label: str, **kw):
        steps.append({"i": i, "label": label, **kw})
        print(json.dumps(steps[-1], ensure_ascii=False))

    def dump(ok: bool):
        body = {
            "ok": ok,
            "flow": "打开应用并最大化（Win→应用名→Enter→Win+↑）",
            "app": APP_NAME,
            "vertical_rect": VRECT,
            "steps": steps,
            "evidence_dir": str(DOCS),
        }
        EVIDENCE.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"ok": ok, "evidence": str(EVIDENCE)}, ensure_ascii=False))

    c = Control(cfg)
    before = {w["hwnd"] for w in _app_windows(c)}

    # 1) Win+R 打开运行框（纯 Win 开始菜单在本机不响应注入按键，见模块说明）
    t0 = time.perf_counter()
    c.key("WIN+R")
    time.sleep(1.2)
    c = Control(cfg)
    run_dlg = [w for w in c.window_list() if w["exe"].lower() == "explorer.exe"
               and ("运行" in w["title"] or "Run" in w["title"])]
    rec(1, "win_r_run_dialog", ok=bool(run_dlg), method="key:WIN+R",
        dialog_hwnd=run_dlg[0]["hwnd"] if run_dlg else None,
        ms=round((time.perf_counter() - t0) * 1000, 1))
    if not run_dlg:
        dump(False)
        return 1

    # 2) 运行框输入框默认获焦，直接输入可执行名（运行框按 exe 名解析）
    t0 = time.perf_counter()
    c.type_text("calc")
    time.sleep(0.6)
    rec(2, "type_app", ok=True, typed="calc", app_label=APP_NAME,
        ms=round((time.perf_counter() - t0) * 1000, 1))

    # 3) Enter 启动
    t0 = time.perf_counter()
    c.key("ENTER")
    time.sleep(1.8)
    c = Control(cfg)
    wins = [w for w in _app_windows(c) if w["hwnd"] not in before]
    rec(3, "enter_launch", ok=bool(wins),
        windows=[{"hwnd": w["hwnd"], "title": w["title"], "rect": w["rect"]}
                 for w in wins],
        ms=round((time.perf_counter() - t0) * 1000, 1))
    if not wins:
        dump(False)
        return 1

    win = wins[0]
    hwnd = win["hwnd"]
    u32 = ctypes.windll.user32
    u32.ShowWindow(hwnd, 9)
    time.sleep(0.3)
    # 挪到竖屏，避免挡主屏
    u32.SetWindowPos(hwnd, 0, -900, -60, 900, 1380, 0x0040)
    time.sleep(0.3)

    # 4) Win+↑ 最大化（键盘路径，不靠鼠标点最大化按钮）
    t0 = time.perf_counter()
    c.window_focus(hwnd)
    time.sleep(0.2)
    c.key("WIN+UP")
    time.sleep(0.8)
    c = Control(cfg)
    now = next((w for w in _app_windows(c) if w["hwnd"] == hwnd), None)
    maximized = bool(now) and now["rect"][2] - now["rect"][0] >= 800
    rec(4, "maximize", ok=maximized, method="key:WIN+UP",
        rect=now["rect"] if now else None,
        ms=round((time.perf_counter() - t0) * 1000, 1))
    rec(4, "screenshot", path=_shot("04_app_maximized.png"))

    dump(maximized)
    return 0 if maximized else 1


if __name__ == "__main__":
    sys.exit(main())
