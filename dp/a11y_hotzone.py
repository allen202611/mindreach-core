# -*- coding: utf-8 -*-
"""热区扩大与焦点语义（动作层支持，不做坐标点击）。

背景：最终用户是不能用手的老人，目标元素有时偏小；动作层在不发鼠标坐标的前提下，
提供两件事：
  1. 热区扩大：元素包围矩形四周外扩 `pad`（默认 8px），并夹回同一窗口内，
     供后续语义定位 / 滚动到可见区使用；不据此移动鼠标或落点。
  2. 焦点语义：语义动作前先把 UIA 焦点交给目标元素，系统焦点环（focus ring）随之可见；
     键盘退路只发 Tab / 方向键 / 回车 / 加速键，全程不碰坐标。

焦点环可见的保证（写进矩阵文档）：
  - 动作层先 `Focus()` 目标元素，再发按键；焦点落在哪个控件，系统焦点环就画在哪个控件上；
  - 不调用鼠标点击，避免焦点被鼠标位置抢走；
  - 若目标 `IsKeyboardFocusable` 为 False，焦点退路走其可聚焦的父级 / 邻近控件。
  - 应用内加粗焦点环 + 当前焦点行整行高亮只作用于巧手自身界面，不改系统主题 / 光标。
"""
from __future__ import annotations


def expand_rect(rect: list[int] | None, pad: int = 8,
                 bounds: list[int] | None = None) -> dict:
    """外扩元素热区并夹回窗口边界。

    参数：
      rect: [l, t, r, b] 元素包围矩形；
      pad: 四周外扩像素，默认 8；
      bounds: [bl, bt, br, bb] 同一窗口矩形；给定时把热区夹在窗口内。
    返回：
      {rect: 最终矩形, expanded: 外扩后未裁剪矩形, clamped: 是否触到边界裁剪,
       valid: 矩形是否非退化}
    """
    if not rect or len(rect) != 4:
        return {"rect": None, "expanded": None, "clamped": False, "valid": False}
    l, t, r, b = (int(v) for v in rect)
    if r <= l or b <= t:
        return {"rect": [l, t, r, b], "expanded": None, "clamped": False, "valid": False}

    el = max(0, pad)
    expanded = [l - el, t - el, r + el, b + el]
    out = list(expanded)
    clamped = False

    if bounds and len(bounds) == 4:
        bl, bt, br, bb = (int(v) for v in bounds)
        if out[0] < bl:
            out[0], clamped = bl, True
        if out[1] < bt:
            out[1], clamped = bt, True
        if out[2] > br:
            out[2], clamped = br, True
        if out[3] > bb:
            out[3], clamped = bb, True

    return {"rect": out, "expanded": expanded, "clamped": clamped, "valid": True}


def access_key(hit: dict | None) -> str:
    """目标的加速键（AccessKey，如 Alt+F）；没有返回空串。"""
    return str((hit or {}).get("access_key") or "").strip()


def focus_note(hit: dict | None, preset: dict | None = None) -> dict:
    """返回目标元素的焦点语义说明（只读，不动作）。

    preset: 当前无障碍预设（可选）；用于带出应用内焦点环加粗 / 整行高亮策略。
    """
    hit = hit or {}
    preset = preset or {}
    return {
        "focusable": bool(hit.get("enabled", True)),
        "is_keyboard_focusable": hit.get("isKeyboardFocusable", None),
        "access_key": access_key(hit),
        "labeled_by": str(hit.get("labeled_by") or hit.get("name_from") or ""),
        "strategy": "Focus() 目标元素 → 系统焦点环可见 → 键盘退路发按键",
        "fallback": "不可聚焦时退到可聚焦父级 / 邻近控件，Tab 顺序移动",
        "focus_ring": {
            "bold": bool(preset.get("focus_ring_bold", True)),
            "row_highlight": bool(preset.get("row_highlight", True)),
            "scope": "仅巧手自身界面；不改系统主题 / 光标 / DPI",
        },
        "target": hit,
    }
