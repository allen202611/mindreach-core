# -*- coding: utf-8 -*-
"""0.17.0 无障碍外观辅助：高对比换肤、焦点框、字号/模式偏好读写。

设计口径见 docs/UI-重做方案.md：
* 高对比两套（黑底黄字 / 白底黑字），不靠颜色单独表意；
* 焦点框 3px，始终可见（不只在获得焦点时出现）；
* 界面模式（简明/标准）、对比主题、字号档位都落到 config.json 的 ui 段。
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from . import ui_theme as theme
from .util import load_config

# 普通主题颜色 → 高对比替身的映射表（键是 ui_theme 里的常量值）
_FG_ROLES = {
    theme.TEXT_PRIMARY: "fg",
    theme.TEXT_SECONDARY: "fg2",
    theme.TEXT_MUTED: "muted",
    theme.TEXT_ON_DARK: "fg",
    theme.TEXT_ON_DARK_SUB: "fg2",
}
_BG_ROLES = {
    theme.BG_APP: "bg",
    theme.BG_CARD: "card",
    theme.BG_NAV: "card",
    theme.BG_SUBTLE: "card",
    theme.BG_HOVER: "card",
    theme.BG_ZEBRA: "card",
    theme.BG_SELECT: "card",
    theme.BG_HEADER: "bg",
}
_BORDER_ROLES = {theme.BORDER: "border", theme.BORDER_STRONG: "border"}
_ACCENT_ROLES = {theme.ACCENT: "accent", theme.ACCENT_HOVER: "accent"}


def _palette(mode: str) -> dict:
    return theme.CONTRAST_PALETTES.get(mode, {}) or {}


def apply_contrast(root: tk.Misc, mode: str = "normal") -> int:
    """按 mode 给整棵控件树换肤；返回改过的控件数。normal 时还原普通主题。"""
    pal = _palette(mode)
    changed = 0
    normal = mode == "normal"

    def _map_bg(color: str) -> str | None:
        if normal:
            return _NORMAL_BG.get(color)
        role = _BG_ROLES.get(color)
        return pal.get(role) if role else pal["card"] if color in (
            theme.BG_SUBTLE, theme.BG_HOVER, theme.BG_ZEBRA, theme.BG_SELECT, theme.BG_NAV) else None

    def _map_fg(color: str) -> str | None:
        if normal:
            return _NORMAL_FG.get(color)
        role = _FG_ROLES.get(color)
        return pal.get(role) if role else None

    def walk(w: tk.Misc) -> None:
        nonlocal changed
        cls = w.winfo_class()
        try:
            if cls in ("Frame", "Label", "Button", "Checkbutton", "Radiobutton", "Canvas", "Listbox", "Toplevel", "Tk"):
                bg = str(w.cget("bg")) if cls != "Tk" else str(w.cget("background"))
                new = _map_bg(bg.lower())
                if new and new != bg:
                    w.configure(bg=new) if cls != "Tk" else w.configure(background=new)
                    changed += 1
                if cls in ("Label", "Button", "Checkbutton", "Radiobutton"):
                    fg = str(w.cget("fg")).lower()
                    nf = _map_fg(fg)
                    if nf and nf != fg:
                        w.configure(fg=nf)
                        changed += 1
                if cls == "Canvas":
                    for item in w.find_all():
                        try:
                            if w.type(item) in ("text", "rectangle", "oval", "polygon", "line"):
                                f = str(w.itemcget(item, "fill")).lower()
                                nf = _map_fg(f) or _map_bg(f)
                                if nf:
                                    w.itemconfigure(item, fill=nf)
                        except tk.TclError:
                            pass
        except (tk.TclError, AttributeError):
            pass
        for c in w.winfo_children():
            walk(c)

    walk(root)
    # ttk 部分用样式统一改（表格/滚动条）
    try:
        st = ttk.Style(root)
        if normal:
            theme.apply_ttk_styles(theme.Theme(), root)
        else:
            st.configure("Treeview", background=pal["card"], fieldbackground=pal["card"],
                         foreground=pal["fg"], rowheight=theme.TOKENS["min_button_h"] - 8,
                         font=(theme.FONT_UI, -theme.TOKENS["font_body"]))
            st.configure("Treeview.Heading", background=pal["bg"], foreground=pal["fg"],
                         font=(theme.FONT_UI, -theme.TOKENS["font_body"], "bold"))
            st.map("Treeview", background=[("selected", pal["accent"])],
                   foreground=[("selected", pal["accent_fg"])])
    except tk.TclError:
        pass
    return changed


# 从高对比切回普通主题时的还原表（高对比值 → 普通值）
_NORMAL_BG: dict[str, str] = {}
_NORMAL_FG: dict[str, str] = {}
for _m in theme.CONTRAST_PALETTES.values():
    for _k, _v in _m.items():
        if _k in ("bg",):
            _NORMAL_BG.setdefault(_v, theme.BG_APP)
        elif _k == "card":
            _NORMAL_BG.setdefault(_v, theme.BG_CARD)
        elif _k in ("fg", "fg2", "muted"):
            _NORMAL_FG.setdefault(_v, theme.TEXT_PRIMARY)
        elif _k == "accent":
            _NORMAL_BG.setdefault(_v, theme.ACCENT)
            _NORMAL_FG.setdefault(_v, theme.TEXT_ON_DARK)


def apply_focus_rings(root: tk.Misc, px: int | None = None, color: str | None = None) -> int:
    """给所有可点控件加常显 3px 焦点框（不只在键盘聚焦时才有）。"""
    px = int(px or theme.TOKENS["focus_px"])
    color = color or theme.ACCENT
    changed = 0

    def walk(w: tk.Misc) -> None:
        nonlocal changed
        if w.winfo_class() in ("Button", "Checkbutton", "Radiobutton", "Entry", "Text", "Listbox"):
            try:
                w.configure(highlightthickness=px, highlightbackground=color,
                            highlightcolor=color)
                changed += 1
            except tk.TclError:
                pass
        for c in w.winfo_children():
            walk(c)

    walk(root)
    return changed


def load_ui_prefs() -> dict:
    """读 ui 段：mode / contrast / scale（缺省：简明模式、普通主题、1.0）。"""
    cfg = {}
    try:
        cfg = load_config() or {}
    except Exception:
        cfg = {}
    ui = (cfg.get("ui") or {}) if isinstance(cfg, dict) else {}
    return {
        "mode": str(ui.get("mode") or "simple"),
        "contrast": str(ui.get("contrast") or "normal"),
        "scale": float(ui.get("scale") or 1.0),
    }


def save_ui_prefs(**kw) -> None:
    """写回 ui 段（mode/contrast/scale），原子写由 ui_theme.persist_ui 负责。"""
    from .ui_theme import persist_ui
    persist_ui({k: v for k, v in kw.items() if k in ("mode", "contrast", "scale")})
