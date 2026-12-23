# -*- coding: utf-8 -*-
"""设置页主题/界面自测（离线、无头）。

校验：
* dp.ui_theme 主题常量齐备（语义色、底色、字体层级、间距）；
* SettingsApp 全部页签 _build 成功，不抛异常；
* 按钮三档（primary / secondary / danger）都能创建；
* 两个预置无障碍档位存在；切换后 target_scale 等生效；right_priority 不是默认；
* config 写入为原子写回且不改动其它段；
* 窗口只在竖屏区域创建（几何负坐标），建窗后立即 withdraw 再 destroy，不弹主屏。

运行：
  .venv\\Scripts\\python.exe selftest_ui.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import tkinter as tk
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import ui_theme as theme
from dp.settings_ui import SettingsApp, NAV
from dp.util import CONFIG_PATH


def check_theme_constants() -> list[str]:
    problems: list[str] = []
    for key in ("BG_APP", "BG_CARD", "BG_NAV", "BG_HEADER", "BORDER",
                "TEXT_PRIMARY", "TEXT_SECONDARY", "ACCENT"):
        if not isinstance(getattr(theme, key, None), str):
            problems.append(f"主题常量缺失或非字符串: {key}")
    for key in ("ok", "run", "wait", "warn", "fail", "neutral"):
        pal = theme.STATUS.get(key)
        if not pal or not all(k in pal for k in ("bg", "fg", "dot")):
            problems.append(f"状态色不全: {key}")
    th = theme.load_theme()
    for role in ("h1", "h2", "body", "caption", "mono"):
        family, size, _ = th.font(role)
        if size < 8 or not family:
            problems.append(f"字体层级异常: {role}")
    for key in ("xs", "sm", "md", "lg", "xl"):
        if th.spacing(key) <= 0:
            problems.append(f"间距刻度异常: {key}")
    return problems


def check_profiles() -> list[str]:
    problems: list[str] = []
    profiles, active = theme.load_profiles()

    # 两个预置档必须存在
    for name in ("default", "elder_right_hand"):
        if name not in profiles:
            problems.append(f"缺少预置档: {name}")

    default = profiles.get("default", {})
    elder = profiles.get("elder_right_hand", {})

    # default 全部中性
    if default.get("target_scale") != 1.0:
        problems.append("default 档 target_scale 应为 1.0")
    if default.get("min_target_px") != 24:
        problems.append("default 档 min_target_px 应为 24")
    if default.get("layout") != "standard":
        problems.append("layout 默认必须是 standard，不得默认 right_priority")

    # elder 示例档取值
    expect = {
        "target_scale": 1.25, "min_target_px": 44, "hit_padding": 8,
        "dblclick_to_single": True, "guard_hold_ms": 200,
        "layout": "standard", "voice": True, "speak_rate": 0.85,
        "speak_volume": 0.8, "confirm_level": "strict",
    }
    for k, v in expect.items():
        if elder.get(k) != v:
            problems.append(f"elder 档 {k}={elder.get(k)}，应为 {v}")

    # right_priority 只能作为可选项，不能是默认
    if theme.DEFAULT_PROFILE["layout"] != "standard":
        problems.append("DEFAULT_PROFILE.layout 必须为 standard")

    # 损坏字段钳制/回落，不抛异常
    sanitized = theme._sanitize({"target_scale": 99, "layout": "bogus",
                                 "voice": "yes"}, default)
    if sanitized["target_scale"] != 1.5:
        problems.append("越界 target_scale 未被钳制到上限 1.5")
    if sanitized["layout"] != "standard":
        problems.append("非法 layout 未回落 standard")
    if sanitized["voice"] is not True:
        problems.append("字符串 yes 未被识别为布尔真")
    return problems


def check_persist_atomic() -> list[str]:
    """原子写回：只改 ui 段，其它顶层段原样保留。测完还原现场。"""
    problems: list[str] = []
    raw_before = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    before_keys = set(raw_before.keys())
    safety_before = raw_before.get("safety")
    try:
        theme.persist_ui({"active_profile": active_name(raw_before)})
        raw_after = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        if set(raw_after.keys()) != before_keys:
            problems.append("写入后顶层段发生增减")
        if raw_after.get("safety") != safety_before:
            problems.append("写入改动了 safety 段（越界）")
        if raw_after.get("ui", {}).get("active_profile") != active_name(raw_before):
            problems.append("ui.active_profile 未按预期写回")
    finally:
        # 还原被测配置，不留测试残留
        fd, tmp = tempfile.mkstemp(dir=str(CONFIG_PATH.parent), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(raw_before, f, ensure_ascii=False, indent=2)
        os.replace(tmp, str(CONFIG_PATH))
    return problems


def active_name(cfg: dict) -> str:
    return (cfg.get("ui") or {}).get("active_profile") or "default"


def main() -> int:
    problems = check_theme_constants()
    problems += check_profiles()
    problems += check_persist_atomic()

    app = SettingsApp(shot_path=None)
    # 建窗后立即隐藏：几何固定竖屏负坐标，绝不映射到主屏
    app.root.geometry("860x740+-870+100")
    app.root.withdraw()

    try:
        # 全部页签都已构建
        for key, _ in NAV:
            if key not in app.frames:
                problems.append(f"页签未构建: {key}")
            elif not app.frames[key].winfo_children():
                problems.append(f"页签为空: {key}")

        # 三档按钮都能创建（挂到隐藏窗口上，不显示）
        for kind in ("primary", "secondary", "danger"):
            btn = theme.make_button(app.root, "自测", kind=kind, th=app.th)
            btn.pack_forget()
            btn.destroy()

        # 切换档位立即生效：default → elder → default
        if abs(app.th.scale - 1.0) > 0.01:
            problems.append(f"初始档位 scale 应为 1.0，实际 {app.th.scale}")
        app.selected = "elder_right_hand"
        app.on_profile_switch()
        if abs(app.th.scale - 1.25) > 0.01:
            problems.append(f"切到 elder 后 scale 应为 1.25，实际 {app.th.scale}")
        if app.th.min_target != 44:
            problems.append(f"切到 elder 后 min_target 应为 44，实际 {app.th.min_target}")
        if app.th.guard_hold_ms != 200:
            problems.append("elder 档 guard_hold_ms 未生效")
        app.selected = "default"
        app.on_profile_switch()
        if abs(app.th.scale - 1.0) > 0.01:
            problems.append("切回 default 后 scale 未恢复 1.0")

        # 业务按钮存在性：按文案找
        texts = {"一键初始化", "暂停 30 分钟", "撤销这条处理", "校验审计链",
                 "切换到此档", "保存"}
        found: set[str] = set()

        def walk(w: tk.Widget):
            try:
                if isinstance(w, tk.Button):
                    found.add(w.cget("text"))
            except Exception:
                pass
            for c in w.winfo_children():
                walk(c)

        walk(app.root)
        for t in texts:
            if t not in found:
                problems.append(f"缺少业务按钮: {t}")

        # 几何校验：rootx 必须落在竖屏 x∈[-900,0)
        app.root.update_idletasks()
        if app.root.winfo_rootx() >= 0:
            problems.append(f"窗口越界到主屏: rootx={app.root.winfo_rootx()}")
    finally:
        app.root.destroy()

    if problems:
        print("SELFTEST FAIL")
        for p in problems:
            print(" -", p)
        return 1
    print("SELFTEST OK: 主题齐备，六页签构建成功，两档切换生效，原子写回不动其它段，窗口位于竖屏。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
