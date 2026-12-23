# -*- coding: utf-8 -*-
"""【待总控串行真机】非豆包验收：记事本多步无障碍语义操作（只走 UIA 语义 / 键盘，不发坐标点击）。

> 真机纪律：本脚本会拉起记事本、抓屏、落证据，**只能由总控在空闲闸放行后串行执行**；
> 离线 / 并行 agent 不得运行。靶子只落竖屏 DISPLAY2（x<0），不碰主屏 DISPLAY1。
> 证据目录 docs/a11y/；跑完按台账关掉本线拉起的窗口。

流程：
  1. 定位并恢复/聚焦目标记事本窗口；
  2. 定位编辑器（Document，多策略）→ 清空旧文 → 文本赋值（TextPattern 选区替换优先，
     退 ValueSet / 键盘）→ 回读 Value；
  3. TextPattern 回读（RichEdit 可能返回空，回退 Name/Value）；
  4. 打开「文件」菜单（Invoke），等待菜单项出现（事件优先，轮询兜底）；
  5. 关菜单回编辑器 → Ctrl+S 另存 → 对话框填文件名（键盘录入）→ Invoke 保存按钮；
  6. 聚焦后 Ctrl+W 关闭本线标签页，验证消失；
  7. 旁路只读探针：事件层状态、直连 UIA 可用性、Win11 系统状态、预设 plan、读屏器差异表。

用法：.venv\\Scripts\\python.exe -X utf8 selftest_a11y_live.py
"""
from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp.util import load_config  # noqa: E402
from dp.control import Control  # noqa: E402
from dp import (uia_bridge, a11y_resolve, a11y_action, a11y_wait,  # noqa: E402
                a11y_events, a11y_preset, a11y_narrate, a11y)  # noqa: E402

DOCS = ROOT / "docs" / "a11y"
DOCS.mkdir(parents=True, exist_ok=True)
EVIDENCE = DOCS / "evidence.json"

VRECT = [-900, -60, 900, 1392]
FILENAME = "a11y_probe_note.txt"
TEXT = "无障碍链路验收：a11y 语义操作自检 12345"
SAVE_DIR = Path.home() / "Documents"
MARKER = "无障碍链路验收"


def _shot(name: str) -> str:
    from dp.capture import Screen
    cfg = load_config()
    sc = Screen(cfg["capture"])
    arr = sc.grab(VRECT[2], VRECT[3], tuple(VRECT))
    png = sc._encode_png(arr, 6)
    p = DOCS / name
    p.write_bytes(png)
    return str(p)


def _notepad_windows(c: Control):
    return [w for w in c.window_list() if w["exe"] == "Notepad.exe"]


def _sidecar_probes(steps: list[dict]) -> None:
    """旁路只读探针：事件层 / 直连 UIA / Win11 状态 / 预设 plan / 读屏器差异。"""
    ev = a11y_events.status()
    steps.append({"i": 90, "label": "events_status", "ok": True,
                  "available": ev.get("available"), "ready": ev.get("ready"),
                  "subscriptions": ev.get("subscriptions"),
                  "queued": ev.get("queued"), "last_error": ev.get("last_error")})
    steps.append({"i": 91, "label": "direct_uia", "ok": True,
                  "status": uia_bridge.direct_status()})
    steps.append({"i": 92, "label": "win11_state", "ok": True,
                  "state": a11y.win11_state()})
    plan = a11y_preset.plan_apply("elder")
    steps.append({"i": 93, "label": "preset_plan", "ok": plan["ok"],
                  "preset": plan.get("preset"), "flags_keys":
                  sorted((plan.get("patch") or {}).get("flags", {}).keys())})
    steps.append({"i": 94, "label": "readers", "ok": True,
                  "notes": a11y_narrate.READER_NOTES})


def main() -> int:
    cfg = load_config()
    steps: list[dict] = []

    def rec(i: int, label: str, **kw):
        steps.append({"i": i, "label": label, **kw})
        print(json.dumps(steps[-1], ensure_ascii=False))

    def dump(ok: bool):
        body = {
            "ok": ok,
            "app": "记事本 Notepad.exe（非豆包）",
            "vertical_rect": VRECT,
            "steps": steps,
            "evidence_dir": str(DOCS),
        }
        EVIDENCE.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"ok": ok, "evidence": str(EVIDENCE)}, ensure_ascii=False))

    c = Control(cfg)
    mine = [w for w in _notepad_windows(c) if MARKER in w["title"]]
    if not mine:
        before = {w["hwnd"] for w in _notepad_windows(c)}
        subprocess.Popen(["notepad.exe"])
        time.sleep(4.0)
        c = Control(cfg)
        mine = [w for w in _notepad_windows(c) if w["hwnd"] not in before]
    if not mine:
        dump(False)
        print(json.dumps({"ok": False, "code": "NO_WINDOW"}, ensure_ascii=False))
        return 1

    win = mine[0]
    hwnd = win["hwnd"]
    u32 = ctypes.windll.user32
    u32.ShowWindow(hwnd, 9)  # SW_RESTORE
    time.sleep(0.3)
    u32.SetWindowPos(hwnd, 0, -900, -60, 900, 1380, 0x0040)
    u32.SetForegroundWindow(hwnd)
    time.sleep(0.5)
    rec(0, "launch", ok=True, hwnd=hwnd, title=win["title"], rect=win["rect"])

    # 1) 定位编辑器（多策略定位）
    t0 = time.perf_counter()
    r = a11y_resolve.resolve(hwnd, name="文本编辑器", ctype="Document", contains=True)
    ms = round((time.perf_counter() - t0) * 1000, 1)
    if not r.get("ok"):
        rec(1, "resolve_editor", ok=False, code=r["error"]["code"], ms=ms)
        dump(False)
        return 1
    hit = r["data"]["hit"]
    rec(1, "resolve_editor", ok=True, strategy=r["data"]["strategy"],
        chain=r["data"]["chain"], hit=hit, ms=ms)

    # 2) 清空旧文 → 文本赋值（选区替换优先）→ 回读
    a11y_action.focus_then_keys(hwnd, hit, keys="CTRL+A")
    c2 = Control(cfg)
    c2.key("DELETE")
    time.sleep(0.3)
    t0 = time.perf_counter()
    act = a11y_action.act(hwnd, hit, "set", value=TEXT)
    ms = round((time.perf_counter() - t0) * 1000, 1)
    rec(2, "set_value", ok=act.get("ok"), method=act.get("data", {}).get("method"),
        verify=act.get("data", {}).get("verify"), ms=ms,
        before=act.get("data", {}).get("before", {}).get("state"),
        after=act.get("data", {}).get("after", {}).get("state"))
    if not act.get("ok"):
        dump(False)
        return 1

    # 3) TextPattern 回读（RichEdit 可能返回空，回退 Name/Value）
    t0 = time.perf_counter()
    txt = a11y_action.act(hwnd, hit, "text")
    ms = round((time.perf_counter() - t0) * 1000, 1)
    rec(3, "read_text", ok=txt.get("ok"), text=txt.get("data", {}).get("text"),
        fallback="Name/Value 回读", ms=ms)
    rec(3, "screenshot", path=_shot("01_after_type.png"))

    # 4) 打开「文件」菜单（Invoke），等待「另存为」菜单项出现（事件优先 / 轮询兜底）
    t0 = time.perf_counter()
    menu = a11y_resolve.resolve(hwnd, aid="File", name="文件")
    if not menu.get("ok"):
        rec(4, "resolve_menu", ok=False, code=menu["error"]["code"], ms=0)
    else:
        mhit = menu["data"]["hit"]
        inv = a11y_action.act(hwnd, mhit, "invoke")
        wait = a11y_wait.wait_appear(hwnd, name="另存为", timeout=3.0)
        ms = round((time.perf_counter() - t0) * 1000, 1)
        rec(4, "open_menu", ok=inv.get("ok"), strategy=menu["data"]["strategy"],
            method=inv.get("data", {}).get("method"),
            menu_item_appear=wait.get("ok"),
            wait_strategy=(wait.get("data") or {}).get("strategy"),
            wait_event=(wait.get("data") or {}).get("event"),
            polls=(wait.get("data") or {}).get("polls"), ms=ms)

    # 5) 关菜单 -> 回编辑器 -> Ctrl+S 另存；找对话框，填文件名，Invoke 保存
    c2 = Control(cfg)
    c2.key("ESCAPE")
    c2.window_focus(hwnd)
    a11y_action.focus_then_keys(hwnd, hit, keys=None)
    time.sleep(0.4)
    c2.key("CTRL+S")
    time.sleep(2.0)
    c2 = Control(cfg)
    dlgs = [w for w in _notepad_windows(c2)
            if w["hwnd"] != hwnd and ("另存为" in w["title"] or "打开" in w["title"])]
    if not dlgs:
        rec(5, "save_dialog", ok=False, code="DIALOG_NOT_FOUND",
            note="未在记事本进程发现另存对话框")
    else:
        dh = dlgs[0]["hwnd"]
        edit = a11y_resolve.resolve(dh, aid="1001")
        if edit.get("ok"):
            eh = edit["data"]["hit"]
            a11y_action.focus_then_keys(dh, eh, keys="CTRL+A")
            c2 = Control(cfg)
            c2.key("DELETE")
            c2.type_text(FILENAME)
            probe = a11y_action.probe(dh, eh).get("data", {})
            rec(5, "dialog_filename", ok=True, edit=eh,
                readback_value=probe.get("state", {}).get("value"),
                typed=FILENAME)
        _shot("02_save_dialog.png")
        save = a11y_resolve.resolve(dh, name="保存(S)", ctype="Button")
        if save.get("ok"):
            sv = a11y_action.act(dh, save["data"]["hit"], "invoke")
            rec(5, "save_invoke", ok=sv.get("ok"),
                method=sv.get("data", {}).get("method"),
                strategy=save["data"]["strategy"])
        else:
            rec(5, "save_invoke", ok=False, code=save["error"]["code"])
        time.sleep(1.5)
        saved = (SAVE_DIR / FILENAME).exists()
        rec(5, "save_dialog", ok=True, dialog_hwnd=dh,
            file_exists=saved, save_dir=str(SAVE_DIR))
        _shot("03_after_save.png")

    # 6) 关闭本线标签页（聚焦后 Ctrl+W 键盘可达），验证消失
    c2 = Control(cfg)
    c2.window_focus(hwnd)
    time.sleep(0.3)
    c2.key("CTRL+W")
    time.sleep(1.2)
    gone = not any(w["hwnd"] == hwnd for w in _notepad_windows(Control(cfg)))
    rec(6, "close_tab", ok=gone, method="keyboard:CTRL+W",
        note="标签页已关闭" if gone else "窗口仍在")

    # 7) 旁路只读探针（不动手）
    _sidecar_probes(steps)

    dump(gone)
    return 0 if gone else 1


if __name__ == "__main__":
    sys.exit(main())
