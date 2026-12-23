# -*- coding: utf-8 -*-
"""0.17.0 Fluent 自绘控件（纯 Tk，不换框架）。

提供：RoundedCard（圆角卡片 + 假阴影）、Switch（滑动开关）、Segmented（分段控件）、
PrimaryButton（圆角大按钮）、ListRow（≥44 行高的列表行）、ProgressLine（文字+细条）。

口径见 docs/UI-重做方案.md §10：不做 Mica/毛玻璃，用纯色分层 + 细描边表达层次；
三态（悬停/按下/焦点）齐备；焦点框 3px 常显；所有控件都能用 Tab + 空格/回车操作。
"""
from __future__ import annotations

import tkinter as tk

from . import ui_theme as theme


def _blend(hex_color: str, factor: float) -> str:
    """把颜色按 factor 提亮(>1)/压暗(<1)，用于悬停与按下态。"""
    try:
        h = hex_color.lstrip("#")
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
        if factor >= 1:
            r, g, b = (int(c + (255 - c) * (factor - 1)) for c in (r, g, b))
        else:
            r, g, b = (int(c * factor) for c in (r, g, b))
        return "#%02x%02x%02x" % (max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b)))
    except Exception:
        return hex_color


def _round_rect(cv: tk.Canvas, x1, y1, x2, y2, r, **kw):
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return cv.create_polygon(pts, smooth=True, splinesteps=12, **kw)


class RoundedCard(tk.Frame):
    """圆角卡片（Canvas 做底 + 真 Frame 放内容，避免 create_window 的尺寸扯皮）。

    层次：外层 Frame 定高 → 底层 Canvas 画 8px 圆角矩形（1px 描边 + gray25 阴影叠层）
    → 内容 Frame 叠在上面，内边距 24px。
    """

    def __init__(self, parent: tk.Widget, th: theme.Theme | None = None,
                 title: str = "", pad: int | None = None, gap: int | None = None,
                 bg: str | None = None, border: str | None = None,
                 radius: int | None = None, shadow: bool = True):
        th = th or theme.load_theme()
        self.th = th
        super().__init__(parent, bg=theme.BG_APP)
        self._pad = int(pad if pad is not None else theme.TOKENS["card_pad"])
        self._r = int(radius if radius is not None else theme.TOKENS["radius"])
        self._bg = bg or theme.BG_CARD
        self._border = border or theme.BORDER
        self._shadow = shadow
        super().pack(fill="x", pady=(0, gap if gap is not None else theme.TOKENS["space"]))

        self.cv = tk.Canvas(self, bg=theme.BG_APP, highlightthickness=0)
        self.cv.place(x=0, y=0, relwidth=1, relheight=1)
        self.inner = tk.Frame(self, bg=self._bg)
        self.inner.place(x=self._pad, y=self._pad)
        if title:
            tk.Label(self.inner, text=title, bg=self._bg, fg=theme.TEXT_PRIMARY,
                     font=th.font("h2"), anchor="w").grid(row=0, column=0, sticky="w",
                                                         pady=(0, th.spacing("xs")))
        self.body = tk.Frame(self.inner, bg=self._bg)
        self.body.grid(row=1, column=0, sticky="we")
        self.inner.grid_columnconfigure(0, weight=1)
        self.inner.bind("<Configure>", self._sync)
        self.bind("<Configure>", self._sync)
        # 内容换行后高度会变，隔一拍再同步一次，避免白底溢出圆角
        self.after(40, self._sync)

    def _sync(self, _evt=None) -> None:
        try:
            w = self.winfo_width()
            inner_h = max(1, self.inner.winfo_reqheight())
            h = inner_h + self._pad * 2
            inner_w = max(40, w - self._pad * 2)
            self.inner.place_configure(width=inner_w)
            if abs(int(self.winfo_height()) - h - theme.TOKENS["shadow_px"]) > 1:
                self.configure(height=h + (theme.TOKENS["shadow_px"] if self._shadow else 0))
            self.cv.delete("card")
            if self._shadow:
                _round_rect(self.cv, 1, 2, max(20, w - 2), max(12, h - 1), self._r,
                            fill="#000000", outline="", stipple="gray25", tags="card")
            _round_rect(self.cv, 0, 0, max(20, w - 3), max(10, h - theme.TOKENS["shadow_px"]),
                        self._r, fill=self._bg, outline=self._border, width=1, tags="card")
            self.cv.tag_lower("card")
        except tk.TclError:
            pass


class Switch(tk.Frame):
    """自绘滑动开关：轨道 44×24，圆点 20；右侧强制跟文字状态（不靠颜色表意）。"""

    def __init__(self, parent: tk.Widget, on: bool = False, text_on: str = "已开启",
                 text_off: str = "已关闭", command=None, th: theme.Theme | None = None):
        th = th or theme.load_theme()
        super().__init__(parent, bg=theme.BG_CARD)
        self.on = bool(on)
        self.command = command
        self._text_on, self._text_off = text_on, text_off
        self.cv = tk.Canvas(self, width=44 * 2, height=44, bg=theme.BG_CARD, highlightthickness=3,
                            highlightbackground=theme.BORDER, highlightcolor=theme.ACCENT)
        self.cv.pack(side="left")
        self.lbl = tk.Label(self, text=self._text_on if self.on else self._text_off,
                            bg=theme.BG_CARD, fg=theme.TEXT_PRIMARY, font=th.font("body"))
        self.lbl.pack(side="left", padx=(10, 0))
        self.cv.bind("<Button-1>", lambda e: self.toggle())
        self.cv.bind("<space>", lambda e: self.toggle())
        self.cv.bind("<Return>", lambda e: self.toggle())
        self.cv.bind("<FocusIn>", lambda e: self.cv.configure(highlightbackground=theme.ACCENT))
        self.cv.bind("<FocusOut>", lambda e: self.cv.configure(highlightbackground=theme.BORDER))
        self.cv.configure(takefocus=1)
        self._draw()

    def _draw(self) -> None:
        self.cv.delete("all")
        track = theme.ACCENT if self.on else "#8a8a8a"
        _round_rect(self.cv, 2, 10, 86, 34, 12, fill=track, outline="")
        x = 68 if self.on else 20
        self.cv.create_oval(x - 10, 12, x + 10, 32, fill="#ffffff", outline="")
        self.lbl.configure(text=self._text_on if self.on else self._text_off)

    def toggle(self) -> None:
        self.on = not self.on
        self._draw()
        if self.command:
            self.command(self.on)

    def set(self, on: bool) -> None:
        self.on = bool(on)
        self._draw()


class Segmented(tk.Frame):
    """分段控件：选中态为主色块 + 白字；未选中为描边；支持左右键切换。"""

    def __init__(self, parent: tk.Widget, options: list[str], value: str | None = None,
                 command=None, th: theme.Theme | None = None):
        th = th or theme.load_theme()
        super().__init__(parent, bg=theme.BG_CARD)
        self.options = list(options)
        self.value = value or self.options[0]
        self.command = command
        self._btns: dict[str, tk.Button] = {}
        for i, opt in enumerate(self.options):
            b = tk.Button(self, text=opt, relief="flat", borderwidth=0, cursor="hand2",
                          font=th.font("body"), padx=14, pady=8,
                          command=lambda o=opt: self.select(o))
            b.pack(side="left", padx=(0 if i == 0 else 6, 0))
            self._btns[opt] = b
        self.bind("<Left>", lambda e: self._step(-1))
        self.bind("<Right>", lambda e: self._step(1))
        self._paint()

    def _paint(self) -> None:
        for opt, b in self._btns.items():
            if opt == self.value:
                b.configure(bg=theme.ACCENT, fg="#ffffff", activebackground=theme.ACCENT_HOVER,
                            highlightthickness=2, highlightbackground=theme.ACCENT)
            else:
                b.configure(bg=theme.BG_CARD, fg=theme.TEXT_PRIMARY, activebackground=theme.BG_HOVER,
                            highlightthickness=2, highlightbackground=theme.BORDER_STRONG)

    def _step(self, delta: int) -> None:
        i = self.options.index(self.value)
        self.select(self.options[(i + delta) % len(self.options)])

    def select(self, opt: str) -> None:
        self.value = opt
        self._paint()
        if self.command:
            self.command(opt)


class PrimaryButton(tk.Canvas):
    """圆角大按钮（主按钮）：大色块 + 白字 + 圆角 8，最小高 44，含三态。"""

    def __init__(self, parent: tk.Widget, text: str, command=None,
                 th: theme.Theme | None = None, kind: str = "primary",
                 width: int | None = None, height: int | None = None):
        th = th or theme.load_theme()
        self.th = th
        h = int(height or max(theme.TOKENS["min_button_h"], 20 + theme.TOKENS["font_button"] * 1.4))
        super().__init__(parent, height=h, width=width or 10, bg=theme.BG_APP,
                         highlightthickness=3, highlightbackground=theme.ACCENT,
                         highlightcolor=theme.ACCENT, takefocus=1)
        self._text = text
        self._cmd = command
        self._kind = kind
        self._state = "normal"
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Button-1>", lambda e: self._press())
        self.bind("<ButtonRelease-1>", lambda e: self._release())
        self.bind("<Enter>", lambda e: self._set("hover"))
        self.bind("<Leave>", lambda e: self._set("normal"))
        self.bind("<space>", lambda e: self._release())
        self.bind("<Return>", lambda e: self._release())
        self._draw()

    def _colors(self):
        if self._kind == "primary":
            base, fg = theme.ACCENT, "#ffffff"
        elif self._kind == "secondary":
            base, fg = theme.BG_CARD, theme.TEXT_PRIMARY
        else:
            base, fg = theme.BG_SUBTLE, theme.TEXT_PRIMARY
        if self._state == "hover":
            base = _blend(base, 0.92) if self._kind != "primary" else theme.ACCENT_HOVER
        if self._state == "press":
            base = _blend(base, 0.84)
        return base, fg

    def _set(self, state: str) -> None:
        self._state = state
        self._draw()

    def _press(self) -> None:
        self._set("press")

    def _release(self) -> None:
        self._set("hover")
        if self._cmd:
            self._cmd()

    def _draw(self) -> None:
        self.delete("all")
        w = max(40, self.winfo_width())
        h = max(30, self.winfo_height())
        base, fg = self._colors()
        outline = theme.BORDER_STRONG if self._kind != "primary" else base
        _round_rect(self, 2, 2, w - 2, h - 2, theme.TOKENS["radius"],
                    fill=base, outline=outline, width=2)
        self.create_text(w // 2, h // 2, text=self._text, fill=fg,
                         font=self.th.font("button"))

    def set_text(self, text: str) -> None:
        self._text = text
        self._draw()


class ListRow(tk.Frame):
    """列表行：行高 ≥44，左图标/标题 + 右侧控件，整行可点。"""

    def __init__(self, parent: tk.Widget, title: str, subtitle: str = "",
                 trailing: tk.Widget | None = None, command=None,
                 th: theme.Theme | None = None, bg: str | None = None):
        th = th or theme.load_theme()
        bg = bg or theme.BG_CARD
        super().__init__(parent, bg=bg, height=theme.TOKENS["min_button_h"])
        self.pack_propagate(False)
        left = tk.Frame(self, bg=bg)
        left.pack(side="left", fill="both", expand=True, padx=(0, 8))
        tk.Label(left, text=title, bg=bg, fg=theme.TEXT_PRIMARY,
                 font=th.font("body"), anchor="w").pack(anchor="w")
        if subtitle:
            tk.Label(left, text=subtitle, bg=bg, fg=theme.TEXT_SECONDARY,
                     font=th.font("body"), anchor="w").pack(anchor="w")
        if trailing is not None:
            trailing.pack(side="right")
        if command:
            for w in (self, left):
                w.bind("<Button-1>", lambda e: command())


class ProgressLine(tk.Frame):
    """进度：文字百分比 + 细条（细条仅辅助，不单独表意）。"""

    def __init__(self, parent: tk.Widget, value: float = 0.0, label: str = "",
                 th: theme.Theme | None = None):
        th = th or load_th()
        super().__init__(parent, bg=theme.BG_CARD)
        self.cv = tk.Canvas(self, height=8, bg=theme.BG_CARD, highlightthickness=0)
        self.cv.pack(fill="x", pady=(4, 0))
        self.lbl = tk.Label(self, text=label or f"{int(value * 100)}%", bg=theme.BG_CARD,
                            fg=theme.TEXT_SECONDARY, font=th.font("body"))
        self.lbl.pack(anchor="w")
        self._value = value
        self.cv.bind("<Configure>", lambda e: self._draw())

    def _draw(self) -> None:
        w = self.cv.winfo_width()
        self.cv.delete("all")
        self.cv.create_rectangle(0, 1, w, 7, fill=theme.BG_SUBTLE, outline="")
        self.cv.create_rectangle(0, 1, int(w * max(0.0, min(1.0, self._value))), 7,
                                 fill=theme.ACCENT, outline="")

    def set(self, value: float, label: str | None = None) -> None:
        self._value = value
        if label is not None:
            self.lbl.configure(text=label)
        self._draw()


class Badge(tk.Canvas):
    """赞助徽章（Canvas 自绘）：铜环/银环/金环/星芒/星轨+环状金边。

    无障碍：takefocus=1，且始终有一行文字说明（读屏读得出"徽章：X，称号：Y"）。
    """

    def __init__(self, parent: tk.Widget, tier: str = "supporter", title: str = "",
                 anniversary: str = "", th: theme.Theme | None = None, size: int = 84):
        th = th or theme.load_theme()
        bg = parent.cget("bg") if isinstance(parent, tk.Frame) else theme.BG_CARD
        super().__init__(parent, width=size, height=size, bg=bg,
                         highlightthickness=3, highlightbackground=theme.BORDER,
                         highlightcolor=theme.ACCENT, takefocus=1)
        self.size = size
        self.text = f"徽章：{title or tier}"
        self.bind("<FocusIn>", lambda e: self.configure(highlightbackground=theme.ACCENT))
        self.bind("<FocusOut>", lambda e: self.configure(highlightbackground=theme.BORDER))
        self.draw(tier, title, anniversary)

    def draw(self, tier: str, title: str = "", anniversary: str = "") -> None:
        from .backer import badge_of, TIERS
        name, color = badge_of(tier)
        s = self.size
        pad = 8
        self.delete("all")
        self.text = f"徽章：{name}，称号：{title or TIERS.get(tier, {}).get('zh', tier)}"
        if anniversary:
            self.text += f"，{anniversary}"
        if "星轨" in name:
            for r in (s // 2 - pad, int(s / 2.6), int(s / 3.6)):
                self.create_oval(s // 2 - r, s // 2 - r, s // 2 + r, s // 2 + r,
                                 outline=color, width=3)
            for i in range(8):
                import math
                a = i * math.pi / 4
                x1 = s / 2 + math.cos(a) * (s / 2 - pad - 6)
                y1 = s / 2 + math.sin(a) * (s / 2 - pad - 6)
                self.create_oval(x1 - 3, y1 - 3, x1 + 3, y1 + 3, fill=color, outline="")
            if "金边" in name:
                self.create_oval(2, 2, s - 2, s - 2, outline="#C9A227", width=4)
        elif "星芒" in name:
            import math
            for i in range(5):
                a = math.pi / 2 + i * 2 * math.pi / 5
                x1, y1 = s / 2, s / 2
                x2 = x1 + math.cos(a) * (s / 2 - pad)
                y2 = y1 - math.sin(a) * (s / 2 - pad)
                self.create_line(x1, y1, x2, y2, fill=color, width=3)
            self.create_oval(pad, pad, s - pad, s - pad, outline=color, width=3)
        else:
            w = {"铜环": 3, "银环": 3, "金环": 4}.get(name, 3)
            self.create_oval(pad, pad, s - pad, s - pad, outline=color, width=w)
            self.create_oval(pad + 12, pad + 12, s - pad - 12, s - pad - 12,
                             outline=color, width=1)
        if anniversary:
            self.create_text(s - 6, s - 8, text="★", fill=color, anchor="se",
                             font=("Segoe UI", -12))


def load_th():
    return theme.load_theme()
