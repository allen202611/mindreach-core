# -*- coding: utf-8 -*-
"""Qiaoshou 设置页统一视觉主题模块。

只依赖 Windows 自带字体（Microsoft YaHei UI / Segoe UI / Consolas），不引入
网络字体与 CDN。集中管理：调色板、字号层级、间距刻度、圆角卡片、按钮三档、
状态徽标、空状态、ttk 表格样式与无障碍缩放。

settings_ui.py 只负责业务数据与布局，视觉取值一律从这里取。
"""
from __future__ import annotations

import json
import os
import tempfile
import tkinter as tk
from tkinter import ttk

from .util import load_config, CONFIG_PATH

# ---------------------------------------------------------------------------
# 字体（系统自带，不联网）
# ---------------------------------------------------------------------------
FONT_UI = "Microsoft YaHei UI"
FONT_MONO = "Consolas"

# ---------------------------------------------------------------------------
# 调色板：Fluent 取向（浅色内容区 + 深色标题区），主色 #0F6CBD
# 深色与高对比主题由 ui_a11y.apply_contrast 按角色换色，见 CONTRAST_PALETTES。
# ---------------------------------------------------------------------------
BG_APP = "#f3f3f3"          # 页面底色（Fluent 浅灰，衬托白卡片）
BG_CARD = "#ffffff"         # 卡片底色
BG_NAV = "#fafafa"          # 左侧导航底色
BG_HEADER = "#1f242d"      # 顶部深色标题带
BG_SUBTLE = "#f3f6fa"      # 次级填充 / 次按钮底
BG_HOVER = "#e9eff7"       # 悬停填充
BG_ZEBRA = "#f8fafc"        # 表格斑马纹
BG_SELECT = "#dce9f8"       # 表格选中

TEXT_PRIMARY = "#1a1a1a"    # 正文（对白底对比度 ≈15.8:1）
TEXT_SECONDARY = "#555555"  # 次级说明（对白底 ≈7.4:1）
TEXT_MUTED = "#767676"      # 装饰/占位（不用于关键正文，对比度也守住 4.5:1）
TEXT_ON_DARK = "#ffffff"
TEXT_ON_DARK_SUB = "#c8c8c8"

BORDER = "#e1e1e1"
BORDER_STRONG = "#c4c4c4"

ACCENT = "#0F6CBD"          # Fluent 主色（主按钮实心 / 焦点框）
ACCENT_HOVER = "#0C5AA0"
ACCENT_SOFT = "#E8F1FA"

# 语义状态色：正常 / 进行中 / 等待 / 警告 / 失败 / 中性
STATUS = {
    "ok":     {"bg": "#e6f4ea", "fg": "#1c6b34", "dot": "#2ea44f"},
    "run":    {"bg": "#e8f0fe", "fg": "#1f4fa8", "dot": "#3b73d9"},
    "wait":   {"bg": "#fff4e0", "fg": "#8a5a00", "dot": "#e8a13a"},
    "warn":   {"bg": "#fff1e6", "fg": "#9a4a12", "dot": "#e2742e"},
    "fail":   {"bg": "#fdecec", "fg": "#a32222", "dot": "#d64545"},
    "neutral": {"bg": "#eef0f3", "fg": "#5b6470", "dot": "#8a929e"},
}

DANGER = "#c0392b"
DANGER_SOFT_BG = "#fdecec"
SUCCESS = "#1c6b34"
SUCCESS_SOFT_BG = "#e8f5ec"

# 间距刻度（8px 栅格）
SPACE = {"xs": 4, "sm": 8, "md": 12, "lg": 16, "xl": 20}
RADIUS = 10                 # 卡片圆角（近似值）
RADIUS_SM = 6               # 徽标/按钮圆角（近似值）

# 字号层级（单位＝像素；Tk 用负值表示像素，避免 DPI 换算吃掉字号）
# 0.17.0 UI 重做：正文 18 / 标题 24 / 关键按钮 20，caption 不低于 16，不再出现小字号脚注。
_TYPE_SCALE = {"h1": 24, "h2": 24, "body": 18, "button": 20, "caption": 16, "mono": 16}

# ---------------------------------------------------------------------------
# 0.17.0 视觉令牌（与 docs/UI-重做方案.md 逐条对应；改这里就是改全局）
# ---------------------------------------------------------------------------
TOKENS = {
    "font_body": 18,          # 正文字号（px）
    "font_title": 24,         # 标题
    "font_button": 20,        # 关键按钮
    "min_button_h": 44,       # 按钮最小高（含 padding）
    "space": 16,              # 卡片内/卡片间统一间距
    "radius": 8,              # 卡片与按钮圆角
    "focus_px": 3,            # 焦点框粗（始终可见）
    "card_pad": 24,           # Fluent 卡片内边距
    "shadow_px": 3,           # 卡片阴影叠层厚度（Tk 用半透明描边近似）
    "scale_steps": [1.0, 1.25, 1.5, 2.0],   # 一键加大字号：100/125/150/200%
}

# 高对比调色板：键为普通主题里的颜色，值为对比主题下的替身。
# 用法见 apply_contrast()——按控件现有颜色查表替换，不清空布局。
CONTRAST_PALETTES = {
    "dark": {
        "bg": "#202020", "card": "#2B2B2B", "fg": "#FFFFFF",
        "fg2": "#D6D6D6", "muted": "#D6D6D6", "border": "#4D4D4D",
        "accent": "#6CB4F0", "accent_fg": "#0B1B2A",
    },
    "hc_black_yellow": {
        "bg": "#000000", "card": "#000000", "fg": "#FFD400",
        "fg2": "#FFD400", "muted": "#FFD400", "border": "#FFD400",
        "accent": "#FFFFFF", "accent_fg": "#000000",
    },
    "hc_white_black": {
        "bg": "#FFFFFF", "card": "#FFFFFF", "fg": "#000000",
        "fg2": "#000000", "muted": "#000000", "border": "#000000",
        "accent": "#000000", "accent_fg": "#FFFFFF",
    },
}



# ---------------------------------------------------------------------------
# 无障碍配置档（Accessibility Profile）
#
# 原则（同时写进 ACCESSIBILITY-PROFILE.md）：
# * 每人一套参数，界面不写死任何特定人的情况；读不到配置一律回落 default。
# * layout: right_priority 默认必须是 standard，且只是预留项，不写死任何“靠右”假设。
# * 不改系统光标大小、不改 DPI、不改系统主题；“更显眼”只做应用内焦点环/整行高亮。
# * guard_hold_ms 仅在界面侧落地为长按确认；引擎侧长按语义由另一条线负责。
# ---------------------------------------------------------------------------
PROFILE_FIELDS = [
    {"key": "target_scale", "label": "字号/控件缩放",
     "hint": "整体放大字号、行高与按钮内边距；1.0 为标准。",
     "type": "scale", "options": [0.8, 1.0, 1.15, 1.25, 1.5], "range": (0.8, 1.5)},
    {"key": "min_target_px", "label": "最小可点尺寸",
     "hint": "按钮等控件的最小宽/高，方便按准；24 标准，44 大手。",
     "type": "choice", "options": [24, 44]},
    {"key": "hit_padding", "label": "热区外扩",
     "hint": "可点区域向四周外扩的像素，不改变外观大小。",
     "type": "px", "range": (0, 16)},
    {"key": "dblclick_to_single", "label": "单击替代双击",
     "hint": "需要双击的地方按一次即可（引擎侧支持的前提下）。",
     "type": "bool"},
    {"key": "guard_hold_ms", "label": "高危按钮长按确认",
     "hint": "保存/删除/发送类按钮按住达到该毫秒数才触发，0 为不启用。",
     "type": "ms", "range": (0, 2000)},
    {"key": "layout", "label": "布局优先级",
     "hint": "实验性：重要控件/状态/关闭按钮靠右（待确认是否存在左侧注意忽略）；默认 standard。",
     "type": "choice", "options": ["standard", "right_priority"]},
    {"key": "voice", "label": "语音提示",
     "hint": "操作结果用语音播报。",
     "type": "bool"},
    {"key": "speak_rate", "label": "播报语速",
     "hint": "语速倍率，0.5 最慢，1.0 正常。",
     "type": "rate", "options": [0.5, 0.75, 0.85, 1.0, 1.25], "range": (0.5, 1.5)},
    {"key": "speak_volume", "label": "播报音量",
     "hint": "0 静音，1.0 最大。",
     "type": "rate", "options": [0, 0.4, 0.6, 0.8, 1.0], "range": (0.0, 1.0)},
    {"key": "confirm_level", "label": "确认强度",
     "hint": "strict：高危动作二次确认；normal：按既有规则。",
     "type": "choice", "options": ["normal", "strict"]},
]

DEFAULT_PROFILE = {
    "target_scale": 1.0,
    "min_target_px": 24,
    "hit_padding": 0,
    "dblclick_to_single": False,
    "guard_hold_ms": 0,
    "layout": "standard",
    "voice": False,
    "speak_rate": 1.0,
    "speak_volume": 0.8,
    "confirm_level": "normal",
}

# 示例档：右侧肢体可用、左侧神经损伤、语音可能不清。仅作预置示例，可被删除/改写。
ELDER_PROFILE = {
    "target_scale": 1.25,
    "min_target_px": 44,
    "hit_padding": 8,
    "dblclick_to_single": True,
    "guard_hold_ms": 200,
    "layout": "standard",
    "voice": True,
    "speak_rate": 0.85,
    "speak_volume": 0.8,
    "confirm_level": "strict",
}


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _sanitize(raw: dict, base: dict) -> dict:
    """按字段元数据回填默认值、校正类型与取值范围；坏字段不拖死主流程。"""
    out = dict(base)
    for f in PROFILE_FIELDS:
        k = f["key"]
        v = raw.get(k, base.get(k))
        try:
            if f["type"] == "bool":
                v = bool(v)
            elif f["type"] in ("scale", "rate"):
                lo, hi = f["range"]
                v = round(_clamp(float(v), lo, hi), 2)
            elif f["type"] in ("px", "ms"):
                lo, hi = f["range"]
                v = int(_clamp(float(v), lo, hi))
            elif f["type"] == "choice":
                v = v if v in f["options"] else base[k]
        except (TypeError, ValueError):
            v = base[k]
        out[k] = v
    return out


def load_profiles() -> tuple[dict, str]:
    """返回 (profiles, active_name)。读不到/损坏一律回落 default，不抛异常。"""
    profiles = {"default": dict(DEFAULT_PROFILE),
                "elder_right_hand": dict(ELDER_PROFILE)}
    active = "default"
    try:
        cfg = load_config() or {}
        ui = cfg.get("ui") or {}
        raw = ui.get("profiles") or {}
        if isinstance(raw, dict):
            for name, rec in raw.items():
                if isinstance(name, str) and isinstance(rec, dict):
                    profiles[name] = _sanitize(rec, profiles.get(name, DEFAULT_PROFILE))
        active = ui.get("active_profile") or "default"
        if active not in profiles:
            active = "default"
    except Exception:
        pass
    return profiles, active


def persist_ui(ui_update: dict) -> None:
    """原子写回 config.json 的 ui 段：临时文件 + os.replace，不动其它段。

    任何读不到/损坏的既有配置按空字典处理；写失败会抛出由调用方提示。
    """
    cfg: dict = {}
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    ui = dict(cfg.get("ui") or {})
    ui.update(ui_update)
    cfg["ui"] = ui

    fd, tmp = tempfile.mkstemp(dir=str(CONFIG_PATH.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, str(CONFIG_PATH))
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


class Theme:
    """承载当前生效配置档的缩放、最小可点尺寸与按钮间距取值。"""

    def __init__(self, profile: dict | None = None, scale: float = 1.0):
        p = dict(profile or {})
        self.p = p
        self.scale = _clamp(float(p.get("target_scale", scale) or scale), 1.0, 2.0)
        self.min_target = max(TOKENS["min_button_h"], int(p.get("min_target_px", 24) or 24))
        self.hit_padding = int(p.get("hit_padding", 0) or 0)
        self.guard_hold_ms = int(p.get("guard_hold_ms", 0) or 0)
        self.layout = str(p.get("layout") or "standard")
        self.contrast = str(p.get("contrast") or "normal")

    def font(self, role: str = "body") -> tuple[str, int, str]:
        base = _TYPE_SCALE.get(role, _TYPE_SCALE["body"])
        size = max(16, round(base * self.scale))
        family = FONT_MONO if role == "mono" else FONT_UI
        weight = "bold" if role in ("h1", "h2") else "normal"
        # 负值 = 像素高度，写死字号不被 DPI 缩放二次打折
        return (family, -size, weight)

    def spacing(self, key: str) -> int:
        return round(SPACE.get(key, 8) * self.scale)

    @property
    def rowheight(self) -> int:
        return round(28 * self.scale)

    @property
    def button_pad_y(self) -> int:
        """补足最小可点尺寸：正文行约 16px，上下 padding 凑到 min_target。"""
        return max(3, round((self.min_target - 16) / 2))

    @property
    def button_pad_x(self) -> int:
        return self.spacing("md")


def load_theme() -> Theme:
    """按当前生效配置档构造主题；配置缺失/损坏回落 default。"""
    profiles, active = load_profiles()
    return Theme(profiles[active])


# ---------------------------------------------------------------------------
# 基础绘制辅助
# ---------------------------------------------------------------------------
def _rounded_polygon(cv: tk.Canvas, x: int, y: int, w: int, h: int,
                     r: int, fill: str, outline: str | None = None,
                     width: int = 1) -> None:
    r = min(r, w // 2, h // 2)
    pts = [
        x + r, y, x + w - r, y, x + w, y, x + w, y + r,
        x + w, y + h - r, x + w, y + h, x + w - r, y + h,
        x + r, y + h, x, y + h, x, y + h - r, x, y + r, x, y,
    ]
    cv.create_polygon(pts, smooth=True, fill=fill, outline=outline or "",
                      width=width)


def apply_ttk_styles(th: Theme, root: tk.Tk) -> None:
    """统一 ttk 表格：表头、斑马纹、行高、选中色；中文不乱码。"""
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(
        "DP.Treeview",
        background=BG_CARD, fieldbackground=BG_CARD, foreground=TEXT_PRIMARY,
        bordercolor=BORDER, borderwidth=1, rowheight=th.rowheight,
        font=th.font("body"),
    )
    style.configure(
        "DP.Treeview.Heading",
        background=BG_NAV, foreground=TEXT_PRIMARY, relief="flat",
        font=th.font("h2"), padding=6,
    )
    style.map(
        "DP.Treeview",
        background=[("selected", BG_SELECT)],
        foreground=[("selected", TEXT_PRIMARY)],
    )
    style.map(
        "DP.Treeview.Heading",
        background=[("active", BG_HOVER)],
    )


# ---------------------------------------------------------------------------
# 卡片
# ---------------------------------------------------------------------------
def make_card(parent: tk.Widget, title: str, th: Theme,
              pad_x: int | None = None, pad_y: int | None = None,
              gap: int | None = None) -> tuple[tk.Frame, tk.Frame]:
    """卡片：返回 (内容体 Frame, 外层 Frame)。

    0.17.0 起走 Fluent 自绘圆角卡（RoundedCard：8px 圆角 + 1px 描边 + 半透明阴影），
    内边距 24px；调用点仍按旧签名拿 body 往里塞控件，不用改 40 多个调用处。
    """
    from .ui_widgets import RoundedCard
    pad = int(pad_x if pad_x is not None else TOKENS["card_pad"])
    card = RoundedCard(parent, th=th, title=title, pad=pad, shadow=False,
                       gap=(gap if gap is not None else TOKENS["space"]))
    return card.body, card


# ---------------------------------------------------------------------------
# 按钮：primary / secondary / danger / success / ghost / warn
# ---------------------------------------------------------------------------
# 次级按钮极浅底（与卡片白底拉开，避免看起来像纯文字链接）
BG_SECONDARY_BTN = "#f6f8fb"


def _button_colors(kind: str) -> dict:
    if kind == "primary":
        return dict(bg=ACCENT, fg="#ffffff", active=ACCENT_HOVER,
                    outline=ACCENT, bordered=True)
    if kind == "danger":
        return dict(bg=DANGER, fg="#ffffff", active="#a93226",
                    outline=DANGER, bordered=True)
    if kind == "success":
        return dict(bg=SUCCESS_SOFT_BG, fg=SUCCESS, active="#dceedf",
                    outline=SUCCESS, bordered=True)
    if kind == "warn":
        return dict(bg="#fff4e0", fg="#8a5a00", active="#ffedc7",
                    outline="#e8a13a", bordered=True)
    # ghost/link：仅用于真正的次要链接（如“了解更多”），无描边无填充，
    # 不得用在刷新/体检/去确认等动作按钮上。
    if kind == "ghost":
        return dict(bg=BG_CARD, fg=TEXT_SECONDARY, active=BG_SUBTLE,
                    outline=BG_CARD, bordered=False)
    # secondary：2px 强调色描边 + 浅底，看得见是按钮（不再用细线浅灰）
    return dict(bg=BG_SECONDARY_BTN, fg=TEXT_PRIMARY, active=BG_SUBTLE,
                outline=ACCENT, bordered=True, border_px=2)


def make_button(parent: tk.Widget, text: str, kind: str = "secondary",
                command=None, width: int | None = None,
                th: Theme | None = None, guard_ms: int = 0) -> tk.Button:
    col = _button_colors(kind)
    th = th or load_theme()
    btn = tk.Button(
        parent, text=text, relief="flat",
        bg=col["bg"], fg=col["fg"], activebackground=col["active"],
        activeforeground=col["fg"],
        highlightthickness=int(col.get("border_px", 1)) if col["bordered"] else 0,
        highlightbackground=col["outline"], highlightcolor=ACCENT,
        font=th.font("button"), padx=th.button_pad_x,
        pady=max(10, (TOKENS["min_button_h"] - TOKENS["font_button"]) // 2),
        borderwidth=0, cursor="hand2",
    )
    if width:
        btn.configure(width=width)

    # 高危按钮长按确认：按住达到 guard_ms 才触发，松开中断。
    # guard_ms=0 走普通点击。引擎侧长按语义不在此模块实现。
    if command and guard_ms and guard_ms > 0:
        btn._guard_id: int | None = None

        def _press(_evt=None):
            btn._guard_id = btn.after(guard_ms, _fire)

        def _release(_evt=None):
            if btn._guard_id is not None:
                btn.after_cancel(btn._guard_id)
                btn._guard_id = None

        def _fire():
            btn._guard_id = None
            command()

        btn.bind("<ButtonPress-1>", _press)
        btn.bind("<ButtonRelease-1>", _release)
    elif command:
        btn.configure(command=command)
    return btn


# ---------------------------------------------------------------------------
# 状态徽标（色点 + 文案）
# ---------------------------------------------------------------------------
def make_badge(parent: tk.Widget, text: str, status: str = "neutral",
               th: Theme | None = None, dot: bool = True) -> tk.Frame:
    th = th or load_theme()
    pal = STATUS.get(status, STATUS["neutral"])
    wrap = tk.Frame(parent, bg=pal["bg"], highlightthickness=0)
    pad = th.spacing("xs")
    if dot:
        cv = tk.Canvas(wrap, bg=pal["bg"], highlightthickness=0,
                       width=12, height=12)
        cv.create_oval(3, 3, 9, 9, fill=pal["dot"], outline="")
        cv.pack(side="left", padx=(pad, 4), pady=pad)
    tk.Label(wrap, text=text, bg=pal["bg"], fg=pal["fg"],
             font=th.font("caption")).pack(
        side="left", padx=(0 if dot else pad, pad), pady=pad)
    return wrap


# ---------------------------------------------------------------------------
# 空状态：图标位 + 一句说明 + 引导按钮
# ---------------------------------------------------------------------------
def make_empty_state(parent: tk.Widget, title: str, hint: str,
                     th: Theme, action_text: str | None = None,
                     command=None) -> tk.Frame:
    box = tk.Frame(parent, bg=BG_CARD)
    box.pack(fill="both", expand=True, pady=th.spacing("md"))

    icon = tk.Canvas(box, bg=BG_CARD, highlightthickness=0, width=44, height=44)
    icon.create_oval(8, 8, 36, 36, outline=BORDER_STRONG, width=2)
    icon.create_line(15, 15, 29, 29, fill=BORDER_STRONG, width=2)
    icon.create_line(29, 15, 15, 29, fill=BORDER_STRONG, width=2)
    icon.pack(pady=(th.spacing("sm"), th.spacing("xs")))

    tk.Label(box, text=title, bg=BG_CARD, fg=TEXT_PRIMARY,
             font=th.font("h2")).pack()
    tk.Label(box, text=hint, bg=BG_CARD, fg=TEXT_SECONDARY,
             font=th.font("caption"), wraplength=420,
             justify="center").pack(pady=(th.spacing("xs"), 0))
    if action_text and command:
        make_button(box, action_text, "secondary", command=command,
                    th=th).pack(pady=(th.spacing("md"), 0))
    return box
