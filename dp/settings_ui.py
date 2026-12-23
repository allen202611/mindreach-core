# -*- coding: utf-8 -*-
"""唯一设置页：初始化 + 看状态 + 教名单 + 回滚。除此之外不提供任何界面。

设计口径（用户要求）
--------------------
* 客户只看这一个窗口；其余能力全部后台静默，AI 侧走 CLI/HTTP，不再弹第二个窗。
* 窗口不置顶、不抢焦点；关掉窗口不影响后台值守（守护是独立进程）。
* 首启三步：同意并自检 → 开启后台 → 确认在跑。每步的成功判据都落到可检测状态，
  不靠"看起来像成功"。

视觉取值一律来自 dp.ui_theme，本文件不写裸色值与间距魔数。

用法：
  python -m dp.settings_ui            # 打开设置
  python -m dp.settings_ui --shot x.png   # 打开、截图、退出（给验收/文档用）
"""
from __future__ import annotations

import json
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox

from .util import VERSION, ROOT, load_config, PACKAGED, EDITION_LABEL
from .i18n import available as available_languages, current as i18n_current, set_language, localize_tree, t as i18n_t
from . import policy, consent as consent_mod
from . import routine_wizard as wizard_mod
from . import ui_theme as theme
from . import ui_a11y
# 迁移模块由并行任务落盘；未就绪时设置页「账号与迁移」卡片降级为禁用提示，不抛栈。
try:
    from . import migrate as _migrate
except ImportError:
    _migrate = None
from .ui_theme import (
    Theme, load_theme, make_card, make_button, make_empty_state, make_badge,
    apply_ttk_styles, BG_APP, BG_CARD, BG_NAV, BG_HEADER, BG_ZEBRA,
    BORDER, TEXT_PRIMARY, TEXT_SECONDARY, TEXT_MUTED, TEXT_ON_DARK,
    TEXT_ON_DARK_SUB, PROFILE_FIELDS, DEFAULT_PROFILE, persist_ui, load_profiles,
)


# 0.17.0 信息架构：11 段 → 3 页（口径见 docs/UI-重做方案.md §3）。
# 每个旧页面的 builder 一个都不删，只是搬进三页的 primary / more 两个容器里。
NAV = [("home", i18n_t("常用")),
       ("device", i18n_t("设备与同步")),
       ("advanced", i18n_t("高级"))]

PAGE_SECTIONS = {
    "home": {"primary": ["status", "langquick"], "more": ["voice"]},
    "device": {"primary": ["migrate", "vault", "license", "backer"], "more": ["init", "lists"]},
    "advanced": {"primary": [], "more": ["records", "wizard", "profiles", "a11y", "learn", "about"]},
}

# 简明模式落地页三大入口（一屏 ≤5 个可点元素）
SIMPLE_BUTTONS = [
    ("start", i18n_t("开始帮我做"), "primary"),
    ("unattended", i18n_t("一键开启无人值守"), "secondary"),
    ("resume", i18n_t("找我的东西·继续上次"), "secondary"),
]

TXT_RUNNING = i18n_t("正在为你值守")
TXT_MONITOR = i18n_t("只记录，不操作")
TXT_PAUSED = i18n_t("已暂停")

# 配套软件（密码保险柜）默认位置；可在 config.json → ecosystem.vault_html 覆盖
DEFAULT_VAULT_HTML = r"C:\Apps\PwmVault\密码本.html"  # 文件名沿用旧名：changing 它会丢 localStorage 里的库


class SettingsApp:
    def __init__(self, shot_path: str | None = None, page: str | None = None,
                 contrast: str | None = None, scale: float | None = None,
                 size: str | None = None, only_section: str | None = None):
        self.profiles, self.active = load_profiles()
        self.selected = self.active
        # 先建 root（字体实测要用到它），再按三层兜底定 FONT_UI，然后才算字号
        self.root = tk.Tk()
        try:
            from .util import ROOT as _ROOT
            _ico = _ROOT / "assets" / "qiaoshou.ico"
            if _ico.exists():
                self.root.iconbitmap(default=str(_ico))
            _png = _ROOT / "assets" / "icon_256.png"
            if _png.exists():
                self._app_icon = tk.PhotoImage(file=str(_png))
                self.root.iconphoto(True, self._app_icon)
        except Exception:
            self._app_icon = None
        try:
            from . import ui_fonts
            self.font_info = ui_fonts.apply_to_theme(theme, self.root)
        except Exception:
            self.font_info = None
        if self.font_info:
            self.profiles[self.active].setdefault("family", self.font_info["family"])
        self.th: Theme = Theme(self.profiles[self.active])
        _prefs = ui_a11y.load_ui_prefs()
        self.ui_mode = _prefs["mode"]
        self.ui_contrast = contrast or _prefs["contrast"]
        _scale = float(scale) if scale else _prefs["scale"]
        if _scale and abs(_scale - self.th.scale) > 0.01:
            self.profiles[self.active]["target_scale"] = _scale
            self.th = Theme(self.profiles[self.active])
        self._start_page = page
        self._win_size = size
        self._only_section = only_section
        self.root.title(f"巧手 Mindreach {EDITION_LABEL} 设置  v{VERSION}")
        # 窗口只落在竖屏 DISPLAY2（虚拟桌面 x∈[-900,0)），不弹到主屏 DISPLAY1。
        self.root.geometry(self._win_size or "860x740+-870+100")
        self.root.minsize(760, 680)
        self.root.configure(bg=BG_APP)
        apply_ttk_styles(self.th, self.root)
        self._shot = shot_path
        self.frames: dict[str, tk.Frame] = {}
        self.nav_buttons: dict[str, tk.Button] = {}
        self.data: dict = {}
        self._build()
        self.refresh()
        if self._only_section:
            self._show_single_section(self._only_section)
        if shot_path:
            self.root.after(1200, self._capture_and_quit)
        else:
            # 赞助提示：第一次成功任务后延迟 3 秒弹一次（非模态、可 Esc、不抢焦点）
            self.root.after(3000, self._maybe_sponsor_prompt)
            # 免费版首次使用：告知使用范围（只提示一次，不检测、不联网）
            self.root.after(1500, self._org_notice_once)
        self.root.after(900, self._auto_license_import)

    # ------------------------------------------------------------ 骨架
    def _build(self) -> None:
        self._build_header()
        self._more_boxes: dict[str, tk.Frame] = {}
        self._more_buttons: dict[str, tk.Button] = {}
        self._more_open: dict[str, bool] = {}

        body = tk.Frame(self.root, bg=BG_APP)
        body.pack(fill="both", expand=True)
        nav = tk.Frame(body, bg=BG_NAV, width=int(176 * min(2.0, max(1.0, self.th.scale))))
        nav.pack(side="left", fill="y")
        nav.pack_propagate(False)
        for key, text in NAV:
            b = tk.Button(nav, text=text, anchor="w", padx=16, relief="flat",
                          bg=BG_NAV, fg=TEXT_SECONDARY, font=self.th.font("body"),
                          activebackground=theme.BG_HOVER,
                          activeforeground=TEXT_PRIMARY, borderwidth=0,
                          cursor="hand2",
                          command=lambda k=key: self.show(k))
            b.pack(fill="x", pady=6, padx=8)
            self.nav_buttons[key] = b
        # 回简明模式（任何时候都能一键回）
        self.btn_simple = make_button(nav, i18n_t("回到简明模式"), "secondary",
                                      command=lambda: self.show("simple"), th=self.th)
        self.btn_simple.pack(side="bottom", fill="x", padx=8, pady=10)

        self.stage = tk.Frame(body, bg=BG_APP)
        self.stage.pack(side="left", fill="both", expand=True, padx=14, pady=8)

        # 简明落地页
        self.simple_frame = tk.Frame(self.stage, bg=BG_APP)
        self._build_simple(self.simple_frame)

        # 三页：每页一个可滚动容器 = primary 区 + 折叠的 more 区
        builders = {
            "status": self._build_status, "init": self._build_init, "lists": self._build_lists,
            "records": self._build_records, "wizard": self._build_wizard,
            "profiles": self._build_profiles, "voice": self._build_voice,
            "a11y": self._build_a11y, "migrate": self._build_migrate,
            "vault": self._build_vault, "learn": self._build_learn,
            "about": self._build_about, "langquick": self._build_langquick,
            "license": self._build_license, "backer": self._build_backer,
        }
        self.sections: dict[str, tk.Frame] = {}
        for page, text in NAV:
            page_frame, inner = self._make_scroll_page(self.stage)
            self.frames[page] = page_frame
            primary_box = tk.Frame(inner, bg=BG_APP)
            primary_box.pack(fill="x")
            more_box = tk.Frame(inner, bg=BG_APP)
            self._more_boxes[page] = more_box
            self._more_open[page] = False
            spec = PAGE_SECTIONS[page]
            for key in spec["primary"]:
                f = tk.Frame(primary_box, bg=BG_APP)
                f.pack(fill="x")
                self.sections[key] = f
                builders[key](f)
            for key in spec["more"]:
                f = tk.Frame(more_box, bg=BG_APP)
                self.sections[key] = f
                builders[key](f)
            if spec["more"]:
                btn = make_button(inner, i18n_t("更多设置（{n} 项）").replace("{n}", str(len(spec["more"]))),
                                  "secondary", command=lambda p=page: self._toggle_more(p), th=self.th)
                btn.pack(anchor="w", pady=(theme.TOKENS["space"], 4))
                self._more_buttons[page] = btn
        # 高级页默认只给一个展开入口
        self.show(self._start_page or ("simple" if self.ui_mode == "simple" else "home"))
        localize_tree(self.root)
        self._apply_look()

    # ------------------------------------------------------------ 简明 / 三页骨架helper
    def _make_scroll_page(self, parent: tk.Frame) -> tuple[tk.Frame, tk.Frame]:
        """可滚动页面：Canvas + 内层 Frame + 竖向滚动条（200% 字号下靠它不裁切）。"""
        outer = tk.Frame(parent, bg=BG_APP)
        canvas = tk.Canvas(outer, bg=BG_APP, highlightthickness=0)
        bar = tk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=BG_APP)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=bar.set)
        canvas.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")

        def _on_conf(_e=None):
            canvas.configure(scrollregion=canvas.bbox("all"))

        def _on_inner(_e=None):
            canvas.itemconfigure(win, width=canvas.winfo_width())

        inner.bind("<Configure>", _on_conf)
        canvas.bind("<Configure>", _on_inner)
        canvas.bind_all("<MouseWheel>",
                        lambda e: canvas.yview_scroll(int(-e.delta / 120), "units")
                        if canvas.winfo_exists() and canvas.winfo_ismapped() else None)
        return outer, inner

    def _toggle_more(self, page: str) -> None:
        box = self._more_boxes.get(page)
        if box is None:
            return
        if self._more_open.get(page):
            box.pack_forget()
            self._more_open[page] = False
            self._more_buttons[page].configure(text=i18n_t("更多设置（{n} 项）").replace(
                "{n}", str(len(PAGE_SECTIONS[page]["more"]))))
        else:
            box.pack(fill="x")
            self._more_open[page] = True
            self._more_buttons[page].configure(text=i18n_t("收起更多设置"))
        self._apply_look()

    def _build_simple(self, f: tk.Frame) -> None:
        """简明模式：三个大字大按钮，其余入口收进「设置」。"""
        tk.Label(f, text=i18n_t("你现在想做什么？"), bg=BG_APP, fg=TEXT_PRIMARY,
                 font=self.th.font("h1")).pack(anchor="w", pady=(12, theme.TOKENS["space"]))
        for key, text, kind in SIMPLE_BUTTONS:
            cmd = (lambda k=key: self._simple_action(k))
            b = make_button(f, text, kind, command=cmd, th=self.th)
            b.configure(font=self.th.font("button"))
            b.pack(fill="x", pady=6, ipady=10)
        row = tk.Frame(f, bg=BG_APP)
        row.pack(anchor="w", pady=(theme.TOKENS["space"], 4))
        make_button(row, i18n_t("设置（更多功能）"), "secondary",
                    command=lambda: self.show("home"), th=self.th).pack(side="left")
        tk.Label(f, text=i18n_t("状态：{s}").replace("{s}", i18n_t("正在为你值守")),
                 bg=BG_APP, fg=TEXT_SECONDARY, font=self.th.font("body")).pack(anchor="w", pady=(8, 0))

    def _simple_action(self, key: str) -> None:
        """简明模式三个按钮的真实动作（都走既有能力，不新增旁路）。"""
        if key in ("start", "resume"):
            self.show("home" if key == "start" else "advanced")
            return
        # 一键开启无人值守 = 把档位切到 L2（允许规则 + 单模型自动推进，仍受 Gate 约束）
        from tkinter import messagebox
        if not messagebox.askyesno(i18n_t("开启无人值守"), i18n_t(
                "开启后，巧手会在你不在时继续推进安全的操作；遇到需要提权或花钱的步骤仍会停下来等你。要开启吗？")):
            return
        try:
            from . import tier as tier_mod
            res = tier_mod.set_tier("L2")
            ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
            self.lbl_sub.configure(text=(i18n_t("无人值守已开启（档位 L2）") if ok
                                         else i18n_t("没能开启：{m}").replace("{m}", str(res))))
        except Exception as exc:  # 出错也要说人话 + 下一步
            self.lbl_sub.configure(text=i18n_t(
                "没能开启无人值守。请先在「高级」页做一次环境体检，再回来点这个按钮。（原因：{m}）"
            ).replace("{m}", str(exc)))

    def _apply_look(self) -> None:
        """统一套用当前外观：高对比 + 3px 焦点框（不依赖各处零散配置）。"""
        try:
            mode = getattr(self, "ui_contrast", "normal")
            if mode and mode != "normal":
                ui_a11y.apply_contrast(self.root, mode)
            else:
                ui_a11y.apply_contrast(self.root, "normal")
            ui_a11y.apply_focus_rings(self.root, theme.TOKENS["focus_px"],
                                      theme.ACCENT if mode == "normal" else "#FFFFFF")
        except Exception:
            pass

    def _rebuild(self) -> None:
        """按当前 self.th / self.profiles 立即重绘整个窗口（切换档位不重启）。"""
        for w in self.root.winfo_children():
            w.destroy()
        self.frames = {}
        self.nav_buttons = {}
        self._build()
        self.refresh()

    def _build_header(self) -> None:
        s = min(2.0, max(1.0, self.th.scale))
        head_h = int(76 * s)
        head = tk.Frame(self.root, bg=BG_HEADER, height=head_h)
        head.pack(fill="x")
        head.pack_propagate(False)

        left = tk.Frame(head, bg=BG_HEADER)
        left.place(x=18, y=max(6, int(head_h * 0.14)))
        self._head_dot = tk.Canvas(left, bg=BG_HEADER, highlightthickness=0,
                                   width=12, height=12)
        self._head_dot.pack(side="left", padx=(0, 10))
        self.lbl_title = tk.Label(left, text=TXT_MONITOR, bg=BG_HEADER,
                                  fg=TEXT_ON_DARK, font=self.th.font("h1"))
        self.lbl_title.pack(side="left")
        self.lbl_sub = tk.Label(head, text="", bg=BG_HEADER, fg=TEXT_ON_DARK_SUB,
                                font=self.th.font("caption"))
        self.lbl_sub.place(x=18, y=int(head_h * 0.62))

        # 三个按钮整组靠右；字号放大后自动换到标题下方一行，避免互相压住
        btns = tk.Frame(head, bg=BG_HEADER)
        btns.place(relx=1.0, x=-16, rely=(0.82 if s >= 1.5 else 0.5), anchor="e")
        self.btn_pause = make_button(btns, i18n_t("暂停 30 分钟"), "secondary",
                                     command=self.on_pause, th=self.th)
        # 深色标题带上的次按钮：深色底 + 浅描边
        self.btn_pause.configure(bg="#2f3540", fg="#ffffff",
                                 activebackground="#3b4250",
                                 highlightbackground="#3b4250",
                                 highlightcolor="#3b4250")
        # 一键加大字号 / 一键切高对比（就近可达，标题带右侧）
        self.btn_scale = make_button(btns, i18n_t("字号 {p}%").replace("{p}", str(int(self.th.scale * 100))),
                                     "secondary", command=self._cycle_scale, th=self.th)
        self.btn_scale.configure(bg="#2f3540", fg="#ffffff", activebackground="#3b4250",
                                 highlightbackground="#3b4250", highlightcolor="#3b4250")
        _cname = {"normal": i18n_t("高对比：关"),
                  "hc_black_yellow": i18n_t("高对比：黑底黄字"),
                  "hc_white_black": i18n_t("高对比：白底黑字")}
        self.btn_contrast = make_button(btns, _cname.get(self.ui_contrast, i18n_t("高对比：关")),
                                        "secondary", command=self._cycle_contrast, th=self.th)
        self.btn_contrast.configure(bg="#2f3540", fg="#ffffff", activebackground="#3b4250",
                                    highlightbackground="#3b4250", highlightcolor="#3b4250")
        for b in (self.btn_pause, self.btn_scale, self.btn_contrast):
            b.configure(font=self.th.font("button") if s >= 1.5 else self.th.font("body"),
                        pady=(6 if s >= 1.5 else 10))
            b.pack(side="right", padx=(6, 0))

    def _cycle_scale(self) -> None:
        steps = list(theme.TOKENS["scale_steps"])
        cur = min(steps, key=lambda s: abs(s - self.th.scale))
        nxt = steps[(steps.index(cur) + 1) % len(steps)]
        self.profiles[self.active]["target_scale"] = nxt
        try:
            ui_a11y.save_ui_prefs(scale=nxt)
        except Exception:
            pass
        self._rebuild()

    def _cycle_contrast(self) -> None:
        modes = ["normal", "dark", "hc_black_yellow", "hc_white_black"]
        nxt = modes[(modes.index(self.ui_contrast) + 1) % len(modes)] if self.ui_contrast in modes else "normal"
        self.ui_contrast = nxt
        try:
            ui_a11y.save_ui_prefs(contrast=nxt)
        except Exception:
            pass
        self._rebuild()

    # ------------------------------------------------------------ 基础构件
    def _row(self, parent: tk.Frame, label: str, value: str = "-") -> tk.Label:
        line = tk.Frame(parent, bg=BG_CARD)
        line.pack(fill="x", pady=2)
        _s = max(1.0, self.th.scale)
        # 用像素宽度定标签列（Tk 的 width= 是"字符数"，随字号放大会把正文挤出去）
        _col = max(96, int((120 if i18n_current().startswith("zh") else 200) * min(_s, 1.6)))
        line.grid_columnconfigure(0, minsize=_col)
        line.grid_columnconfigure(1, weight=1)
        tk.Label(line, text=label, anchor="w", bg=BG_CARD,
                 fg=TEXT_SECONDARY, font=self.th.font("caption")).grid(row=0, column=0, sticky="w")
        v = tk.Label(line, text=value, anchor="w", bg=BG_CARD, justify="left",
                     wraplength=max(160, int(540 / _s)),
                     fg=TEXT_PRIMARY, font=self.th.font("body"))
        v.grid(row=0, column=1, sticky="w")

        # 200% 字号下"值"必须按实际可用宽度换行，否则会被卡片右边缘裁掉
        def _rewrap(ev, lbl=v, col=_col):
            lbl.configure(wraplength=max(120, int(ev.width) - col - 16))

        line.bind("<Configure>", _rewrap)
        return v

    def _style_tree(self, tree: ttk.Treeview) -> None:
        tree.configure(style="DP.Treeview")
        tree.tag_configure("odd", background=BG_ZEBRA)

    def _show_empty(self, tree: ttk.Treeview, empty_box: tk.Frame,
                    empty: bool) -> None:
        if empty:
            tree.pack_forget()
            empty_box.pack(fill="both", expand=True)
        else:
            empty_box.pack_forget()
            tree.pack(fill="x")

    # ------------------------------------------------------------ 状态
    def _build_status(self, f: tk.Frame) -> None:
        c1, _ = make_card(f, i18n_t("现在在做什么"), self.th)
        self.s_mode = self._row(c1, i18n_t("值守档位"))
        self.s_perception = self._row(c1, i18n_t("识别方式"))
        self.s_service = self._row(c1, i18n_t("后台服务"))
        self.s_jobs = self._row(c1, i18n_t("免弹窗通道"))
        self.s_uac = self._row(c1, i18n_t("提权确认"))

        c2, _ = make_card(f, i18n_t("今天帮你做了什么"), self.th)
        self.s_today = self._row(c2, i18n_t("已处理"))
        self.s_pending = self._row(c2, i18n_t("待你确认"))
        btn_row = tk.Frame(c2, bg=BG_CARD)
        btn_row.pack(fill="x", pady=(6, 0))
        make_button(btn_row, i18n_t("去确认这些程序"), "secondary",
                    command=lambda: self.show("lists"), th=self.th).pack(side="left")

        c3, _ = make_card(f, i18n_t("资源占用（验收项，不是口头原则）"), self.th)
        self.s_res = self._row(c3, i18n_t("空闲实测"))
        self.s_lat = self._row(c3, i18n_t("单事件耗时"))
        self.s_bud = self._row(c3, i18n_t("预算上限"))
        rowres = tk.Frame(c3, bg=BG_CARD)
        rowres.pack(fill="x", pady=(6, 0))
        make_button(rowres, i18n_t("测一次资源（8 秒）"), "secondary",
                    command=self.on_measure, th=self.th).pack(side="left")

        c4, _ = make_card(f, i18n_t("知识库与审计"), self.th)
        self.s_kb = self._row(c4, i18n_t("特征库"))
        self.s_audit = self._row(c4, i18n_t("审计链"))
        btn_row2 = tk.Frame(c4, bg=BG_CARD)
        btn_row2.pack(fill="x", pady=(6, 0))
        make_button(btn_row2, i18n_t("刷新"), "secondary", command=self.refresh,
                    th=self.th).pack(side="left")
        make_button(btn_row2, i18n_t("体检一次"), "secondary", command=self.on_check,
                    th=self.th).pack(side="left", padx=8)

    # ------------------------------------------------------------ 初始化
    def _build_init(self, f: tk.Frame) -> None:
        c, _ = make_card(f, i18n_t("三步就能无人值守"), self.th)
        self.i_step1 = self._row(c, i18n_t("第 1 步 自检"))
        self.i_step2 = self._row(c, i18n_t("第 2 步 后台服务"))
        self.i_step3 = self._row(c, i18n_t("第 3 步 值守进程"))
        tk.Label(c, text=i18n_t("同意范围：只在本机识别窗口与进程特征，不上传截图，随时可暂停。"),
                 bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("caption"),
                 wraplength=560, justify="left").pack(anchor="w", pady=(8, 6))

        # 显示操作提示光：黄=别的 AI 在动屏幕，红=巧手自己在动（默认开）
        glow_row = tk.Frame(c, bg=BG_CARD)
        glow_row.pack(fill="x", pady=(0, 6))
        try:
            from .util import load_config
            self.glow_var = tk.BooleanVar(
                value=bool((load_config().get("ui") or {}).get("glow_show", True)))
        except Exception:
            self.glow_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(glow_row, variable=self.glow_var, text="",
                        command=self.on_toggle_glow).pack(side="left")
        tk.Label(glow_row, text=i18n_t("显示操作提示光（屏幕边缘黄=别的 AI 在操作，红=巧手在操作）"),
                 bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("caption"),
                 anchor="w").pack(side="left")

        row = tk.Frame(c, bg=BG_CARD)
        row.pack(fill="x")
        make_button(row, i18n_t("一键初始化"), "primary", command=self.on_init,
                    th=self.th).pack(side="left")
        make_button(row, i18n_t("开启后台服务"), "secondary",
                    command=self.on_install_service, th=self.th).pack(side="left", padx=8)
        make_button(row, i18n_t("只开值守（不装服务）"), "secondary",
                    command=self.on_start_guard, th=self.th).pack(side="left", padx=8)
        self.i_out = tk.Text(f, height=7, bg=BG_CARD, relief="flat",
                             highlightbackground=BORDER, highlightthickness=1,
                             font=self.th.font("mono"), fg=TEXT_PRIMARY,
                             padx=10, pady=8)
        self.i_out.pack(fill="x", pady=(8, 0))
        self.i_out.insert("1.0", i18n_t("点「一键初始化」，这里会显示每一步的结果。"))

    # ------------------------------------------------------------ 名单
    def on_toggle_glow(self) -> None:
        """「显示操作提示光」开关：写回 config.ui.glow_show（关掉就立刻收灯）。"""
        on = bool(self.glow_var.get())
        try:
            persist_ui({"glow_show": on})
        except Exception as e:
            try:
                self.i_out.insert("end", "\n[提示光] 写配置失败：%s" % e)
            except Exception:
                pass
            return
        try:
            from . import indicator
            if on:
                indicator.pulse("yellow", hold=False)
            else:
                indicator.off()
        except Exception:
            pass

    def _build_lists(self, f: tk.Frame) -> None:
        c1, _ = make_card(f, i18n_t("这些我认不出来，你教一次就记住"), self.th)
        self.pend_tree = ttk.Treeview(c1, columns=("exe", "title", "why"),
                                      show="headings", height=6)
        for cid, text, w in (("exe", i18n_t("程序"), 220), ("title", i18n_t("窗口标题"), 260),
                             ("why", i18n_t("为什么没把握"), 220)):
            self.pend_tree.heading(cid, text=text)
            self.pend_tree.column(cid, width=w, anchor="w")
        self._style_tree(self.pend_tree)
        self.pend_tree.pack(fill="x")
        self.pend_empty = make_empty_state(
            c1, i18n_t("还没有拿不准的程序"),
            i18n_t("处理不把握的弹窗会出现在这里，你教一次它就记住。"),
            self.th, action_text=i18n_t("刷新"), command=self.refresh)
        self._show_empty(self.pend_tree, self.pend_empty, True)

        row = tk.Frame(c1, bg=BG_CARD)
        row.pack(fill="x", pady=(8, 0))
        make_button(row, i18n_t("这是常用软件，放行"), "success",
                    command=lambda: self.on_teach("allow"), th=self.th).pack(side="left")
        make_button(row, i18n_t("这是广告，关掉"), "danger",
                    command=lambda: self.on_teach("deny"), th=self.th).pack(side="left", padx=8)
        make_button(row, i18n_t("忽略这批"), "secondary", command=self.on_clear_pending,
                    th=self.th).pack(side="left", padx=8)

        c2, _ = make_card(f, i18n_t("知识库"), self.th)
        self.lbl_kb = tk.Label(c2, text="", bg=BG_CARD, fg=TEXT_SECONDARY,
                               font=self.th.font("caption"), anchor="w")
        self.lbl_kb.pack(fill="x")
        self.kb_tree = ttk.Treeview(c2, columns=("kind", "id", "action", "why"),
                                    show="headings", height=8)
        for cid, text, w in (("kind", i18n_t("类型"), 70), ("id", i18n_t("条目"), 240),
                             ("action", i18n_t("动作"), 90), ("why", i18n_t("依据"), 320)):
            self.kb_tree.heading(cid, text=text)
            self.kb_tree.column(cid, width=w, anchor="w")
        self._style_tree(self.kb_tree)
        self.kb_tree.pack(fill="x")
        self.kb_empty = make_empty_state(
            c2, i18n_t("知识库为空"), i18n_t("暂时没有收录条目，将使用内置规则。"), self.th)
        row2 = tk.Frame(c2, bg=BG_CARD)
        row2.pack(fill="x", pady=(8, 0))
        make_button(row2, i18n_t("重载知识库"), "secondary", command=self.refresh,
                    th=self.th).pack(side="left")
        make_button(row2, i18n_t("从旧规则导入"), "secondary", command=self.on_import,
                    th=self.th).pack(side="left", padx=8)

    # ------------------------------------------------------------ 记录
    def _build_records(self, f: tk.Frame) -> None:
        c, _ = make_card(f, i18n_t("最近处理（选中一条可以撤销）"), self.th)
        self.act_tree = ttk.Treeview(c, columns=("ts", "exe", "action", "ok", "entry"),
                                     show="headings", height=12)
        for cid, text, w in (("ts", i18n_t("时间"), 120), ("exe", i18n_t("程序"), 200),
                             ("action", i18n_t("动作"), 110), ("ok", i18n_t("结果"), 80),
                             ("entry", i18n_t("依据"), 260)):
            self.act_tree.heading(cid, text=text)
            self.act_tree.column(cid, width=w, anchor="w")
        self._style_tree(self.act_tree)
        self.act_tree.pack(fill="both", expand=True)
        self.act_empty = make_empty_state(
            c, i18n_t("今天还没有处理记录"), i18n_t("处理过的弹窗会列在这里，可逐条撤销。"), self.th)
        row = tk.Frame(c, bg=BG_CARD)
        row.pack(fill="x", pady=(8, 0))
        make_button(row, i18n_t("撤销这条处理"), "warn", command=self.on_rollback,
                    th=self.th).pack(side="left")
        make_button(row, i18n_t("校验审计链"), "secondary", command=self.on_verify,
                    th=self.th).pack(side="left", padx=8)
        self.r_out = tk.Label(c, text="", bg=BG_CARD, fg=TEXT_SECONDARY,
                              font=self.th.font("caption"), anchor="w")
        self.r_out.pack(fill="x", pady=(6, 0))

    # ------------------------------------------------------------ 剧本编辑向导
    def _build_wizard(self, f: tk.Frame) -> None:
        self.wiz_selected_id: str | None = None
        self.wiz_entries: list[dict] = []
        self.wiz_routines: list[dict] = []

        card, _ = make_card(f, i18n_t("剧本编辑向导"), self.th)
        body = tk.Frame(card, bg=BG_CARD)
        body.pack(fill="both", expand=True)

        # 左列：剧本列表
        left = tk.Frame(body, bg=BG_CARD, width=230)
        left.pack(side="left", fill="y", padx=(0, 12))
        tk.Label(left, text=i18n_t("剧本列表"), bg=BG_CARD, fg=TEXT_SECONDARY,
                 font=self.th.font("caption"), anchor="w").pack(anchor="w", pady=(0, 4))
        self.wiz_tree = ttk.Treeview(left, columns=("id", "title", "steps", "source"),
                                     show="headings", height=10)
        for cid, text, w in (("id", i18n_t("ID"), 90), ("title", i18n_t("标题"), 150),
                              ("steps", i18n_t("步数"), 50), ("source", i18n_t("来源"), 70)):
            self.wiz_tree.heading(cid, text=text)
            self.wiz_tree.column(cid, width=w, anchor="w")
        self._style_tree(self.wiz_tree)
        self.wiz_tree.pack(fill="y")
        self.wiz_tree.bind("<<TreeviewSelect>>", self._wiz_on_select)

        # 中列：步骤编辑
        mid = tk.Frame(body, bg=BG_CARD)
        mid.pack(side="left", fill="both", expand=True)
        tk.Label(mid, text=i18n_t("步骤编辑"), bg=BG_CARD, fg=TEXT_SECONDARY,
                 font=self.th.font("caption"), anchor="w").pack(anchor="w", pady=(0, 4))
        self.wiz_steps_list = tk.Listbox(
            mid, bg=BG_CARD, fg=TEXT_PRIMARY, font=self.th.font("body"),
            relief="flat", highlightthickness=1, highlightbackground=BORDER,
            selectbackground=theme.BG_HOVER, selectforeground=TEXT_PRIMARY,
            height=10, activestyle="none")
        self.wiz_steps_list.pack(fill="both", expand=True)

        input_row = tk.Frame(mid, bg=BG_CARD)
        input_row.pack(fill="x", pady=(6, 0))
        tk.Label(input_row, text=i18n_t("追加一行（行协议）："), bg=BG_CARD,
                 fg=TEXT_SECONDARY, font=self.th.font("caption")).pack(side="left")
        self.wiz_step_input = tk.Entry(
            input_row, bg=BG_CARD, fg=TEXT_PRIMARY, font=self.th.font("body"),
            highlightthickness=1, highlightbackground=BORDER)
        self.wiz_step_input.pack(side="left", fill="x", expand=True)

        btn_row = tk.Frame(mid, bg=BG_CARD)
        btn_row.pack(fill="x", pady=(6, 0))
        make_button(btn_row, i18n_t("追加"), "primary", command=self._wiz_add_step,
                    th=self.th).pack(side="left")
        make_button(btn_row, i18n_t("上移"), "secondary", command=lambda: self._wiz_move(-1),
                    th=self.th).pack(side="left", padx=6)
        make_button(btn_row, i18n_t("下移"), "secondary", command=lambda: self._wiz_move(1),
                    th=self.th).pack(side="left", padx=6)
        make_button(btn_row, i18n_t("删除"), "warn", command=self._wiz_delete_step,
                    th=self.th).pack(side="left", padx=6)
        tk.Label(mid, text=i18n_t("点按请用窗口/控件语义，如 uia invoke name=<控件名>；输入用 uia set_text name=<控件名> value=<文本>。"),
                bg=BG_CARD, fg=TEXT_MUTED, font=self.th.font("caption"),
                wraplength=380, justify="left").pack(anchor="w", pady=(6, 0))

        # 右列：dry-run + 保存
        right = tk.Frame(body, bg=BG_CARD, width=300)
        right.pack(side="left", fill="y", padx=(12, 0))
        tk.Label(right, text=i18n_t("dry-run 演练（不点鼠标）"), bg=BG_CARD, fg=TEXT_SECONDARY,
                 font=self.th.font("caption"), anchor="w").pack(anchor="w", pady=(0, 4))
        self.wiz_dry = tk.Text(right, height=10, bg=BG_CARD, relief="flat",
                               highlightbackground=BORDER, highlightthickness=1,
                               font=self.th.font("mono"), fg=TEXT_PRIMARY,
                               padx=8, pady=6, wrap="word")
        self.wiz_dry.pack(fill="both", expand=True)
        dry_btn = tk.Frame(right, bg=BG_CARD)
        dry_btn.pack(fill="x", pady=(6, 0))
        make_button(dry_btn, i18n_t("试跑（不点鼠标）"), "secondary",
                    command=self._wiz_dryrun, th=self.th).pack(side="left")
        make_button(dry_btn, i18n_t("保存剧本"), "primary",
                    command=self._wiz_save, th=self.th).pack(side="left", padx=6)
        self.wiz_status = tk.Label(right, text="", bg=BG_CARD, fg=TEXT_SECONDARY,
                                   font=self.th.font("caption"), anchor="w",
                                   wraplength=280, justify="left")
        self.wiz_status.pack(fill="x", pady=(6, 0))

        self._wiz_refresh_list()

    def _wiz_source_label(self, tag: str) -> str:
        return {"recorded": i18n_t("录制"), "live": i18n_t("真机调校")}.get(
            tag, i18n_t("手工"))

    def _wiz_refresh_list(self) -> None:
        for i in self.wiz_tree.get_children():
            self.wiz_tree.delete(i)
        self.wiz_routines = wizard_mod.list_routines()
        for r in self.wiz_routines:
            self.wiz_tree.insert(
                "", "end", iid=r["id"],
                values=(r["id"], r["title"], r["steps_count"],
                        self._wiz_source_label(r["source_tag"])))

    def _wiz_refresh_steps(self) -> None:
        self.wiz_steps_list.delete(0, "end")
        for e in self.wiz_entries:
            self.wiz_steps_list.insert("end", e["line"])

    def _wiz_clear_dry(self) -> None:
        self.wiz_dry.delete("1.0", "end")

    def _wiz_status(self, text: str, ok: bool = True) -> None:
        self.wiz_status.configure(text=text, fg=TEXT_SECONDARY if ok else "#ff8f8f")

    def _wiz_on_select(self, _event=None) -> None:
        sel = self.wiz_tree.selection()
        if not sel:
            return
        rid = sel[0]
        try:
            loaded = wizard_mod.load_routine(rid)
        except Exception as e:  # 读不懂的剧本不崩，状态行说明
            self._wiz_status(f"{i18n_t('载入剧本失败：')}{type(e).__name__}: {e}", ok=False)
            return
        self.wiz_selected_id = rid
        self.wiz_entries = loaded["entries"]
        self._wiz_refresh_steps()
        self._wiz_clear_dry()
        self._wiz_status(i18n_t("已就绪"), ok=True)

    def _wiz_add_step(self) -> None:
        line = self.wiz_step_input.get().strip()
        if not line:
            self._wiz_status(i18n_t("请先输入一行协议命令"), ok=False)
            return
        v = wizard_mod.validate_line(line)
        if not v["ok"]:
            self._wiz_status(v["reason"], ok=False)
            return
        self.wiz_entries.append({"kind": "line", "line": line, "step": None,
                                "orig_index": None})
        self.wiz_step_input.delete(0, "end")
        self._wiz_refresh_steps()
        self._wiz_status(i18n_t("已追加一行"), ok=True)

    def _wiz_delete_step(self) -> None:
        sel = self.wiz_steps_list.curselection()
        if not sel:
            self._wiz_status(i18n_t("未选择步骤"), ok=False)
            return
        idx = sel[0]
        self.wiz_entries.pop(idx)
        self._wiz_refresh_steps()
        self._wiz_status(i18n_t("已删除一行"), ok=True)

    def _wiz_move(self, delta: int) -> None:
        sel = self.wiz_steps_list.curselection()
        if not sel:
            return
        idx = sel[0]
        new = idx + delta
        if new < 0 or new >= len(self.wiz_entries):
            return
        self.wiz_entries[idx], self.wiz_entries[new] = (
            self.wiz_entries[new], self.wiz_entries[idx])
        self._wiz_refresh_steps()
        self.wiz_steps_list.selection_set(new)
        self._wiz_status(i18n_t("已移动步骤"), ok=True)

    def _wiz_dryrun(self) -> None:
        if not self.wiz_selected_id:
            self._wiz_status(i18n_t("请先在左侧选择一个剧本"), ok=False)
            return
        lines = [e["line"] for e in self.wiz_entries if e["kind"] == "line"]
        plan = wizard_mod.plan_dry_run(lines)
        self._wiz_clear_dry()
        for s in plan["steps"]:
            if s["skipped"]:
                continue
            if s["feasible"]:
                self.wiz_dry.insert("end", f"{s['index']}. {i18n_t('可行')}  {s['line']}\n")
            else:
                self.wiz_dry.insert(
                    "end", f"{s['index']}. {i18n_t('不可行')} — {s['reason']}\n")
        if plan["ok"]:
            self._wiz_status(i18n_t("dry-run：全部可行"), ok=True)
        else:
            self._wiz_status(i18n_t("dry-run 存在不可行步骤，未写盘"), ok=False)

    def _wiz_save(self) -> None:
        if not self.wiz_selected_id:
            self._wiz_status(i18n_t("请先在左侧选择一个剧本"), ok=False)
            return
        res = wizard_mod.save_routine(self.wiz_selected_id, self.wiz_entries)
        if res["ok"]:
            self._wiz_status(f"{i18n_t('保存成功，已留备份：')}{res['backup']}", ok=True)
            self._wiz_refresh_list()
        else:
            self._wiz_status(f"{i18n_t('写回失败：')}{res['reason']}", ok=False)

    # ------------------------------------------------------------ 关于
    def _build_about(self, f: tk.Frame) -> None:
        c, _ = make_card(f, f"巧手 Mindreach v{VERSION}", self.th)
        for k, v in ((i18n_t("定位"), i18n_t("后台静默值守：帮你点掉弹窗，不打扰你干活")),
                     (i18n_t("数据边界"), i18n_t("只在本机提取窗口与进程特征；不上传截图；不收集正文")),
                     (i18n_t("可逆"), i18n_t("关窗可撤销；结束进程会记录启动参数并可一键重启")),
                     (i18n_t("解码位置"), "config.json / rules\\popup_kb.json / data\\policy\\")):
            self._row(c, k, v)
        self._row(c, i18n_t("联系邮箱"), "13069937@qq.com")
        c2, _ = make_card(f, i18n_t("关掉设置页不影响值守"), self.th)
        tk.Label(c2, text=i18n_t("值守由独立后台进程负责；关窗只是关掉这个设置界面。"),
                 bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("caption"),
                 wraplength=560, justify="left").pack(anchor="w")

        # 生态：配套软件互相介绍
        # 商店版（MSIX）只留一句、无按钮无外链 —— 商店政策 10.9.4/10.10.x：
        # 通知与推广只能指向你在商店里发布的产品，且不得成为内容主体。
        # 完整入口只给 Win32 / GitHub 版。
        if PACKAGED:
            c3, _ = make_card(f, i18n_t("本版本（商店版 Lite）的能力边界"), self.th)
            tk.Label(c3, text=i18n_t("含：读屏识别、语义点按、键鼠执行、剧本回放、审计记录、托盘值守；不含：以管理员提权运行、UAC 弹窗自动点击、后台服务常驻、开机自启带参数；原因：商店安装的应用不能申请管理员权限，也不能安装系统服务；需要这些能力，请在商店搜索「巧手 Mindreach」安装完整版。"),
                     bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("caption"),
                     wraplength=560, justify="left").pack(anchor="w")
            tk.Label(c3, text=i18n_t("Lite 版免费。"),
                     bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("caption"),
                     wraplength=560, justify="left").pack(anchor="w")

            c3b, _ = make_card(f, i18n_t("同作者的另一款本机工具"), self.th)
            tk.Label(c3b, text=i18n_t("密码保险柜：单文件、本机加密的密码保险柜，无云端无账号。巧手不保存你的密码，需要时从它取一次、用完即弃。"),
                     bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("caption"),
                     wraplength=560, justify="left").pack(anchor="w")
        else:
            c3, _ = make_card(f, i18n_t("配套软件 · 密码保险柜 PwmVault"), self.th)
            tk.Label(c3, text=i18n_t("一个单文件网页密码保险柜：本机加密（Argon2id + AES-256-GCM）、无云端无账号、导出仍是密文；带一次性动态码。装好它，巧手就能在需要填密码时只取一次、用完即弃，不必替你保管任何密码。"),
                     bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("caption"),
                     wraplength=560, justify="left").pack(anchor="w")
            rowb = tk.Frame(c3, bg=BG_CARD)
            rowb.pack(anchor="w", pady=(8, 0))

            def _open_vault() -> None:
                import os
                p = (load_config().get("ecosystem") or {}).get("vault_html") or DEFAULT_VAULT_HTML
                if os.path.exists(p):
                    os.startfile(p)  # noqa: S606 - 用户主动点击打开自己的文件
                else:
                    from tkinter import messagebox
                    messagebox.showinfo(i18n_t("密码保险柜未找到"), f"没在这个位置找到密码保险柜：\n{p}\n\n"
                                                     "可在 config.json 的 ecosystem.vault_html 指定路径。")

            make_button(rowb, i18n_t("打开密码保险柜"), _open_vault, self.th).pack(side="left")
            tk.Label(rowb, text=i18n_t("它不认识巧手也没关系：备份文件留在本机，巧手只读加密备份。"),
                     bg=BG_CARD, fg=TEXT_MUTED, font=self.th.font("caption")).pack(side="left", padx=(10, 0))

        # 界面语言已搬到「常用」页（0.17.0 三页重排），这里只留一句指引
        c4, _ = make_card(f, i18n_t("界面语言 / Language"), self.th)
        tk.Label(c4, text=i18n_t("界面语言在「常用」页第一个卡片里切换，切换后立即生效。"),
                 bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("body"),
                 wraplength=560, justify="left").pack(anchor="w")

        # 支持巧手（按渠道分：商店版只有「输入感谢码/致谢名单/我的徽章」）
        c5, _ = make_card(f, i18n_t("支持巧手"), self.th)
        if PACKAGED:
            tk.Label(c5, text=i18n_t("如果你在其他渠道支持过巧手，可以在这里输入感谢码点亮徽章。"),
                     bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("body"),
                     wraplength=560, justify="left").pack(anchor="w")
            rowp = tk.Frame(c5, bg=BG_CARD)
            rowp.pack(anchor="w", pady=(10, 0))
            make_button(rowp, i18n_t("输入感谢码 / 看我的徽章"), "secondary",
                        command=lambda: self.show("device"), th=self.th).pack(side="left")
        else:
            tk.Label(c5, text=i18n_t("巧手免费使用，赞助完全自愿，不换取任何功能。"),
                     bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("body"),
                     wraplength=560, justify="left").pack(anchor="w")
            rowp = tk.Frame(c5, bg=BG_CARD)
            rowp.pack(anchor="w", pady=(10, 0))
            make_button(rowp, i18n_t("支持巧手"), "primary",
                        command=self._open_support, th=self.th).pack(side="left")
            make_button(rowp, i18n_t("输入感谢码"), "secondary",
                        command=lambda: self.show("device"), th=self.th).pack(side="left", padx=(8, 0))

    def _open_support(self) -> None:
        """非商店版：有爱发电链接就打开浏览器，没有就落到「支持与致谢」页（不在商店版出现）。"""
        if PACKAGED:
            self.show("device")
            return
        try:
            url = str(((load_config().get("sponsor") or {}).get("afdian_url")) or "")
        except Exception:
            url = ""
        if url.startswith("http"):
            import webbrowser
            webbrowser.open(url)  # noqa: S310 - 用户主动点击自己的赞助页
        else:
            self.show("device")

    def _build_langquick(self, f: tk.Frame) -> None:
        """常用页：说话声音 / 界面语言（人话化的两个最常用项）。"""
        c, _ = make_card(f, i18n_t("说话声音与界面语言"), self.th)
        rowl = tk.Frame(c, bg=BG_CARD)
        rowl.pack(anchor="w", pady=(0, 6))
        tk.Label(rowl, text=i18n_t("界面语言："), bg=BG_CARD, fg=TEXT_SECONDARY,
                 font=self.th.font("body")).pack(side="left")
        _cur = i18n_current()

        def _switch_lang(choice: str) -> None:
            set_language("zh-CN" if choice.startswith("中文") else "en-US")
            self._rebuild()

        self._lang_var = tk.StringVar(value="中文（简体）" if _cur.startswith("zh") else "English")
        om = tk.OptionMenu(rowl, self._lang_var, *["中文（简体）", "English"], command=_switch_lang)
        om.configure(bg=BG_CARD, fg=TEXT_PRIMARY, activebackground=BG_CARD, relief="flat",
                     font=self.th.font("body"), highlightthickness=0)
        om.pack(side="left", padx=(6, 0))
        tk.Label(c, text=i18n_t("切换立即生效；没翻译到的条目会显示中文原文。"),
                 bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("body"),
                 wraplength=560, justify="left").pack(anchor="w")
        rowv = tk.Frame(c, bg=BG_CARD)
        rowv.pack(anchor="w", pady=(10, 0))
        make_button(rowv, i18n_t("去调说话声音"), "secondary",
                    command=lambda: self.show("home") or self._toggle_more("home"),
                    th=self.th).pack(side="left")

    def _build_backer(self, f: tk.Frame) -> None:
        """支持与致谢（0.17.0）：称号/徽章/加入天数/致谢墙/输入码/成本表。

        商店版（PACKAGED）只展示称号与输入码，不出现任何赞助入口或价格。
        """
        from . import backer as bk
        st = bk.status() or {}
        on = bool(st.get("on"))
        card, _ = make_card(f, i18n_t("支持者档案"), self.th)
        row = tk.Frame(card, bg=BG_CARD)
        row.pack(anchor="w")
        from .ui_widgets import Badge
        tier = st.get("tier") or "supporter"
        anniv = bk.anniversary_badge(st.get("granted") or "") if on else ""
        badge = Badge(row, tier=tier, title=(st.get("title") or ""), anniversary=anniv, th=self.th)
        badge.pack(side="left")
        info = tk.Frame(row, bg=BG_CARD)
        info.pack(side="left", padx=(16, 0), anchor="n")
        if on:
            tk.Label(info, text=i18n_t("称号：{t}").replace("{t}", st.get("title") or ""),
                     bg=BG_CARD, fg=TEXT_PRIMARY, font=self.th.font("body")).pack(anchor="w")
            days = bk.days_since(st.get("granted") or "")
            exp = i18n_t("永久有效") if st.get("forever") else (st.get("exp") or "-")
            tk.Label(info, text=i18n_t("加入 {d} 天 · 有效期：{e}").replace("{d}", str(days)).replace("{e}", exp),
                     bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("body")).pack(anchor="w")
            if anniv:
                tk.Label(info, text=anniv, bg=BG_CARD, fg=TEXT_SECONDARY,
                         font=self.th.font("body")).pack(anchor="w")
        else:
            tk.Label(info, text=i18n_t("还没有称号。输入感谢码后，这里会点亮徽章。"),
                     bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("body"),
                     wraplength=420, justify="left").pack(anchor="w")
        tk.Label(card, text=i18n_t("赞助是自愿支持，不换取任何功能。巧手免费版不因赞助而改变；赞助只点亮称号与徽章。"),
                 bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("body"),
                 wraplength=560, justify="left").pack(anchor="w", pady=(12, 0))

        # 输入感谢码（用户主动行为；商店版同样允许）
        c2, _ = make_card(f, i18n_t("输入感谢码"), self.th)
        self._backer_var = tk.StringVar(value="")
        ent = tk.Entry(c2, textvariable=self._backer_var, font=self.th.font("body"),
                       bg=BG_CARD, fg=TEXT_PRIMARY, relief="solid", bd=1,
                       highlightthickness=3, highlightbackground=BORDER,
                       highlightcolor=theme.ACCENT)
        ent.pack(fill="x", ipady=8)
        rowb = tk.Frame(c2, bg=BG_CARD)
        rowb.pack(anchor="w", pady=(10, 0))
        self._backer_msg = tk.Label(c2, text="", bg=BG_CARD, fg=TEXT_SECONDARY,
                                    font=self.th.font("body"), wraplength=560, justify="left")

        def _save() -> None:
            res = bk.save(self._backer_var.get())
            if res.get("ok"):
                self._backer_msg.configure(text=i18n_t("点亮成功：{t}。").replace(
                    "{t}", bk.title_of(res.get("tier") or "supporter")))
                self._thanks_popup(res.get("tier") or "supporter", res.get("granted") or "")
                self._rebuild()
            else:
                self._backer_msg.configure(text=i18n_t(
                    "这枚码没用成（{c}）。请核对是否完整复制；仍不行就把码发给作者重签一次。").replace(
                    "{c}", str(res.get("code") or "?")))
        make_button(rowb, i18n_t("点亮徽章"), "primary", command=_save, th=self.th).pack(side="left")
        make_button(rowb, i18n_t("我暂时不要称号"), "secondary",
                    command=self._clear_backer, th=self.th).pack(side="left", padx=(8, 0))
        self._backer_msg.pack(anchor="w", pady=(8, 0))

        # 致谢墙 · 排行榜（爱发电数据由 backer_worker 汇总成 ranking.json；离线读本地缓存）
        c3, _ = make_card(f, i18n_t("致谢墙 · 排行榜"), self.th)
        from . import ranking as rk
        _hc = self.ui_contrast in ("hc_black_yellow", "hc_white_black")
        _dark = self.ui_contrast == "dark"
        _rank = rk.get_ranking()
        _rows = _rank.get("rows") or []
        if _rows:
            for w in _rows[:12]:
                _tier = str(w.get("tier") or "supporter")
                col = bk.tier_color(_tier, high_contrast=_hc, dark=_dark, bg_card=BG_CARD)
                row = tk.Frame(c3, bg=BG_CARD)
                row.pack(anchor="w", pady=2)
                # 名次
                tk.Label(row, text=f"#{w.get('rank')}", bg=BG_CARD, fg=TEXT_SECONDARY,
                         font=self.th.font("caption")).pack(side="left")
                # 称号（档位靠称号文字 + 颜色区分，高对比下加描边，绝不用纯色块）
                lbl = tk.Label(row, text="  " + bk.TIERS.get(_tier, {}).get("zh", ""),
                               bg=BG_CARD, fg=col, font=self.th.font("h2"))
                lbl.pack(side="left")
                _nm = "匿名同行者" if w.get("anonymous") else str(w.get("name") or "")
                shown, full = bk.display_name(_nm) if _nm else ("匿名同行者", "")
                tk.Label(row, text=f"  {shown}", bg=BG_CARD, fg=TEXT_PRIMARY,
                         font=self.th.font("body")).pack(side="left")
                tk.Label(row, text="  " + rk.band_of(int(w.get("months") or 0)),
                         bg=BG_CARD, fg=TEXT_SECONDARY,
                         font=self.th.font("caption")).pack(side="left")
                if _hc:
                    for lb in row.winfo_children():
                        try:
                            lb.configure(highlightthickness=2,
                                         highlightbackground=col, highlightcolor=col)
                        except tk.TclError:
                            pass
            _upd = str(_rank.get("updated") or "")
            tk.Label(c3, text=i18n_t("榜单按档位与连续同行月数排序，金额只用于排序、不对外展示；不愿留名的一律匿名。")
                     + (f"\n{i18n_t('更新于')} {_upd}" if _upd else ""),
                     bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("caption"),
                     wraplength=560, justify="left").pack(anchor="w", pady=(8, 0))

            def _refresh_rank() -> None:
                try:
                    rk.get_ranking(force=True)
                except Exception:
                    pass
                self._rebuild()

            make_button(c3, i18n_t("刷新榜单"), "secondary",
                        command=_refresh_rank, th=self.th).pack(anchor="w", pady=(8, 0))
        else:
            tk.Label(c3, text=i18n_t("这里会按档位列出愿意留名的同行者；不愿留名的一律匿名。"),
                     bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("body"),
                     wraplength=560, justify="left").pack(anchor="w")

        # 克制的口径（不做成本表，不卖惨）
        c4, _ = make_card(f, i18n_t("关于赞助"), self.th)
        tk.Label(c4, text=i18n_t("巧手免费使用，赞助完全自愿，不换取任何功能。"),
                 bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("body"),
                 wraplength=560, justify="left").pack(anchor="w")
        from .ui_widgets import Switch
        sp = bk.prompt_state()
        rowp = tk.Frame(c4, bg=BG_CARD)
        rowp.pack(anchor="w", pady=(10, 0))

        def _toggle_prompt(on: bool) -> None:
            bk.set_prompt(on)

        Switch(rowp, on=(sp.get("prompt") != "off"), text_on=i18n_t("允许每月最多提示一次"),
               text_off=i18n_t("以后不再提示"), command=_toggle_prompt, th=self.th).pack(anchor="w")
        tk.Label(c4, text=i18n_t("提示只在第一次成功完成任务后出现；同机每 30 天最多一次，失败多的时候不提示。"),
                 bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("body"),
                 wraplength=560, justify="left").pack(anchor="w", pady=(6, 0))

        if not PACKAGED:
            # 只有非商店版才出现赞助入口（商店政策禁止应用内引导站外购买）
            c5, _ = make_card(f, i18n_t("如果愿意一起分担"), self.th)
            tk.Label(c5, text=i18n_t("赞助完全自愿，不换取任何功能；不想留名也可以。"),
                     bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("body"),
                     wraplength=560, justify="left").pack(anchor="w")
            make_button(c5, i18n_t("支持巧手"), "primary",
                        command=self._open_support, th=self.th).pack(anchor="w", pady=(10, 0))

    def _clear_backer(self) -> None:
        from . import backer as bk
        bk.clear()
        self._rebuild()

    def _maybe_sponsor_prompt(self) -> None:
        """克制的赞助提示：第一次成功任务后一次，之后每 30 天≤1 次；可 Esc 关、可永久关。"""
        from . import backer as bk
        try:
            st = bk.should_prompt()
        except Exception:
            return
        if not st.get("due"):
            return
        try:
            top = tk.Toplevel(self.root)
            top.title(i18n_t("巧手"))
            top.configure(bg=BG_CARD)
            top.attributes("-topmost", False)
            top.geometry("460x220+%d+%d" % (self.root.winfo_rootx() + 60,
                                            self.root.winfo_rooty() + 120))

            def _close(_e=None):
                top.destroy()

            top.bind("<Escape>", _close)
            tk.Label(top, text=i18n_t("巧手免费使用，赞助完全自愿，不换取任何功能。"),
                     bg=BG_CARD, fg=TEXT_PRIMARY, font=self.th.font("body"),
                     wraplength=400, justify="left").pack(anchor="w", padx=20, pady=(18, 6))
            tk.Label(top, text=i18n_t("如果你愿意，也可以点亮一个称号、留个名字；不愿意完全不影响使用。"),
                     bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("body"),
                     wraplength=400, justify="left").pack(anchor="w", padx=20)
            row = tk.Frame(top, bg=BG_CARD)
            row.pack(anchor="w", padx=20, pady=(14, 0))
            make_button(row, i18n_t("下次再说"), "secondary", command=_close, th=self.th).pack(side="left")
            make_button(row, i18n_t("不再提示"), "ghost",
                        command=lambda: (bk.set_prompt(False), _close()), th=self.th).pack(side="left", padx=(8, 0))
            make_button(row, i18n_t("去看看"), "primary",
                        command=lambda: (self.show("device"), _close()), th=self.th).pack(side="left", padx=(8, 0))
            top.after(60, lambda: top.focus_set())
            bk.mark_prompted()
        except Exception:
            pass

    def _thanks_popup(self, tier: str, granted: str) -> None:
        """输码成功的一次金色卡片（动画可关：ui.animations=off）。"""
        from . import backer as bk
        try:
            anim = bool((load_config().get("ui") or {}).get("animations", True))
        except Exception:
            anim = True
        top = tk.Toplevel(self.root)
        top.overrideredirect(True)
        w, h = 520, 260
        top.geometry(f"{w}x{h}+{self.root.winfo_rootx() + 120}+{self.root.winfo_rooty() + 160}")
        top.configure(bg="#F5D26A")
        tk.Label(top, text=i18n_t("谢谢你把巧手推着往前走"), bg="#F5D26A", fg="#3A2A00",
                 font=self.th.font("h1")).pack(pady=(36, 8))
        tk.Label(top, text=bk.thanks_line("", tier), bg="#F5D26A", fg="#3A2A00",
                 font=self.th.font("body"), wraplength=440, justify="center").pack()
        tk.Label(top, text=(i18n_t("称号：{t} · {d}").replace("{t}", bk.title_of(tier))
                            .replace("{d}", granted or "")), bg="#F5D26A", fg="#3A2A00",
                 font=self.th.font("body")).pack(pady=(12, 0))
        delay = 1400 if anim else 600
        top.after(delay, top.destroy)

    def _build_license(self, f: tk.Frame) -> None:
        c, _ = make_card(f, i18n_t("许可"), self.th)
        try:
            from . import license as lic
            st = lic.status() if hasattr(lic, "status") else {}
        except Exception:
            st = {}
        self._row(c, i18n_t("当前版本"), f"{VERSION}")
        self._row(c, i18n_t("发行版"), i18n_t(EDITION_LABEL))
        self._lic_state_lbl = self._row(c, i18n_t("授权状态"),
                                        str((st or {}).get("edition") or i18n_t("本机免费使用")))
        self._row(c, i18n_t("本机指纹"), str((st or {}).get("device") or "-"))
        tk.Label(c, text=i18n_t("巧手不联网校验授权；换机、迁移都在「账号与迁移」里，自带搬迁包。"),
                 bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("body"),
                 wraplength=560, justify="left").pack(anchor="w", pady=(6, 0))

        # 激活入口：把签发方给的整段激活码粘进来，点激活即可（离线验签，不联网）
        row = tk.Frame(c, bg=BG_CARD)
        row.pack(fill="x", pady=(10, 0))
        self._lic_entry = tk.Entry(row, font=self.th.font("body"), relief="flat",
                                   bg="#FFFFFF", fg=TEXT_PRIMARY, insertbackground=TEXT_PRIMARY,
                                   highlightthickness=1, highlightbackground="#D9D9D9",
                                   highlightcolor=theme.ACCENT)
        self._lic_entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))
        self._lic_btn = tk.Button(row, text=i18n_t("激活"), command=self._do_activate,
                                  bg=theme.ACCENT, fg="#FFFFFF", activebackground=theme.ACCENT_HOVER,
                                  activeforeground="#FFFFFF", relief="flat", bd=0, padx=18, pady=6,
                                  cursor="hand2", font=self.th.font("body"))
        self._lic_btn.pack(side="left")
        self._lic_msg = tk.Label(c, text=i18n_t("授权文件放进「巧手目录\\data\\license_inbox」或下载目录会自动识别；也可整段粘进来点激活。"),
                                 bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("body"),
                                 wraplength=560, justify="left")
        self._lic_msg.pack(anchor="w", pady=(6, 0))

    def _auto_license_import(self) -> None:
        """零输入激活：收件目录/下载目录/剪贴板里发现有效授权就自动导入，不弹窗打断。"""
        try:
            from . import license as lic
            if lic.edition() != "free":
                return
            r = lic.auto_import()
            if not r.get("ok"):
                return
            st = lic.status()
            lbl = getattr(self, "_lic_state_lbl", None)
            if lbl is not None:
                lbl.config(text=str(st.get("edition") or "free"))
            msg = getattr(self, "_lic_msg", None)
            if msg is not None:
                msg.config(text=i18n_t("已自动导入授权，无需输入激活码。"))
        except Exception:
            return

    def _org_notice_once(self) -> None:
        """免费版首次打开设置：告知使用范围（只提示一次，不检测、不联网、不改变功能）。"""
        try:
            from . import license as lic
            from .util import DATA
            if lic.edition() != "free":
                return
            marker = DATA / "org_notice_shown.json"
            if marker.exists():
                return
            messagebox.showinfo(
                i18n_t("关于使用范围"),
                i18n_t("巧手个人使用免费：个人自用、无障碍辅助、学习研究都可以；不联网、不上传。\n\n"
                       "公司、学校、康复机构等单位部署，请按台购买授权——"
                       "设置页「设备与同步 → 许可」可以输入激活码。\n\n"
                       "本条只提示一次，不影响任何功能。"),
                parent=self.root)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(
                json.dumps({"evt": "org_notice", "ts": time.strftime("%Y-%m-%dT%H:%M:%S")},
                           ensure_ascii=False),
                encoding="utf-8")
        except Exception:
            return

    def _do_activate(self) -> None:
        code = (self._lic_entry.get() or "").strip()
        if not code:
            self._lic_msg.config(text=i18n_t("先把授权码整段粘进来。"))
            return
        try:
            from . import license as lic
            res = lic.activate(code)
        except Exception as e:  # noqa: BLE001
            self._lic_msg.config(text=f"{i18n_t('激活失败')}：{e}")
            return
        if not res.get("ok"):
            self._lic_msg.config(text=f"{i18n_t('激活失败')}：{res.get('msg') or res.get('code')}")
            return
        st = lic.status()
        self._lic_state_lbl.config(text=str(st.get("edition") or "free"))
        b = res.get("bound") or {}
        if b.get("code"):
            self._lic_msg.config(text=f"{i18n_t('已激活')}（{res.get('edition')}）；{b.get('msg') or b.get('code')}")
        else:
            self._lic_msg.config(
                text=f"{i18n_t('已激活')}（{res.get('edition')}）；"
                     f"{i18n_t('本机已绑定')} {b.get('bound')}/{b.get('max_devices')} 台")
        self._lic_entry.delete(0, "end")
        try:
            self._lic_state_lbl.update_idletasks()
        except Exception:
            pass

    # ------------------------------------------------------------ 无障碍档位
    def _build_profiles(self, f: tk.Frame) -> None:
        card, _ = make_card(f, i18n_t("无障碍档位"), self.th)
        body = tk.Frame(card, bg=BG_CARD)
        body.pack(fill="both", expand=True)

        # 左：档案列表
        left = tk.Frame(body, bg=BG_CARD, width=200)
        left.pack(side="left", fill="y", padx=(0, 12))
        self._prof_rows: dict[str, tk.Frame] = {}
        for name in self.profiles:
            row = tk.Frame(left, bg=BG_CARD)
            row.pack(fill="x", pady=2)
            lbl = tk.Label(row, text=name, bg=BG_CARD, fg=TEXT_PRIMARY,
                           font=self.th.font("body"), anchor="w")
            lbl.pack(side="left", fill="x", expand=True)
            if name == self.active:
                make_badge(row, i18n_t("当前生效"), "ok", self.th).pack(side="right")
            row.bind("<Button-1>", lambda e, n=name: self._select_profile(n))
            lbl.bind("<Button-1>", lambda e, n=name: self._select_profile(n))
            self._prof_rows[name] = row

        # 右：参数表单
        right = tk.Frame(body, bg=BG_CARD)
        right.pack(side="left", fill="both", expand=True)

        name_row = tk.Frame(right, bg=BG_CARD)
        name_row.pack(fill="x", pady=(0, 6))
        tk.Label(name_row, text=i18n_t("档位名称"), bg=BG_CARD, fg=TEXT_SECONDARY,
                 font=self.th.font("caption"), width=14, anchor="w").pack(side="left")
        self.prof_name_var = tk.StringVar(value=self.selected)
        tk.Entry(name_row, textvariable=self.prof_name_var,
                 font=self.th.font("body"), bg=BG_CARD, fg=TEXT_PRIMARY,
                 highlightthickness=1, highlightbackground=BORDER).pack(side="left")

        self.form_vars: dict[str, tk.Variable] = {}
        for fld in PROFILE_FIELDS:
            k = fld["key"]
            line = tk.Frame(right, bg=BG_CARD)
            line.pack(fill="x", pady=2)
            tk.Label(line, text=fld["label"], bg=BG_CARD, fg=TEXT_SECONDARY,
                     font=self.th.font("caption"), width=14, anchor="w").pack(side="left")
            val = self.profiles[self.selected][k]
            if fld["type"] == "bool":
                v = tk.BooleanVar(value=bool(val))
                ctrl = ttk.Checkbutton(line, variable=v, text="")
            elif fld["type"] in ("choice", "scale", "rate"):
                v = tk.StringVar(value=str(val))
                ctrl = ttk.Combobox(line, textvariable=v,
                                    values=[str(o) for o in fld["options"]],
                                    state="readonly", width=10,
                                    font=self.th.font("body"))
            else:
                v = tk.StringVar(value=str(val))
                ctrl = ttk.Spinbox(line, from_=fld["range"][0], to=fld["range"][1],
                                   textvariable=v, width=8, font=self.th.font("body"))
            ctrl.pack(side="left", padx=(0, 8))
            tk.Label(line, text=fld["hint"], bg=BG_CARD, fg=TEXT_MUTED,
                     font=self.th.font("caption"), anchor="w", wraplength=230,
                     justify="left").pack(side="left", fill="x", expand=True)
            self.form_vars[k] = v

        btns = tk.Frame(card, bg=BG_CARD)
        btns.pack(fill="x", pady=(8, 0))
        make_button(btns, i18n_t("切换到此档"), "primary", command=self.on_profile_switch,
                    th=self.th).pack(side="left")
        make_button(btns, i18n_t("复制为新档"), "secondary", command=self.on_profile_copy,
                    th=self.th).pack(side="left", padx=8)
        make_button(btns, i18n_t("恢复默认"), "secondary", command=self.on_profile_reset,
                    th=self.th).pack(side="left", padx=8)
        make_button(btns, i18n_t("保存"), "primary", command=self.on_profile_save,
                    th=self.th, guard_ms=self.th.guard_hold_ms).pack(side="left", padx=8)

    def _select_profile(self, name: str) -> None:
        if name not in self.profiles:
            return
        self.selected = name
        self.prof_name_var.set(name)
        for fld in PROFILE_FIELDS:
            k = fld["key"]
            val = self.profiles[name][k]
            if fld["type"] == "bool":
                self.form_vars[k].set(bool(val))
            else:
                self.form_vars[k].set(str(val))

    def _form_to_profile(self) -> dict:
        out: dict = {}
        for fld in PROFILE_FIELDS:
            k = fld["key"]
            v = self.form_vars[k].get()
            if fld["type"] == "bool":
                out[k] = bool(v)
            elif fld["type"] in ("scale", "rate"):
                out[k] = round(float(v), 2)
            elif fld["type"] in ("px", "ms"):
                out[k] = int(float(v))
            else:
                out[k] = v
        return out

    def _unique_name(self, base: str) -> str:
        n = f"{base} 副本"
        i = 2
        while n in self.profiles:
            n = f"{base} 副本 {i}"
            i += 1
        return n

    def on_profile_switch(self) -> None:
        name = self.selected
        self.active = name
        self.th = Theme(self.profiles[name])
        persist_ui({"active_profile": name})
        self._rebuild()

    def on_profile_save(self) -> None:
        new_name = self.prof_name_var.get().strip() or self.selected
        prof = self._form_to_profile()
        if new_name != self.selected and new_name in self.profiles:
            new_name = self._unique_name(new_name)
        self.profiles[new_name] = prof
        if new_name != self.selected and self.selected != self.active:
            self.profiles.pop(self.selected, None)
        self.selected = new_name
        persist_ui({"profiles": self.profiles, "active_profile": self.active})
        if new_name == self.active:
            self.th = Theme(prof)
        self._rebuild()

    def on_profile_copy(self) -> None:
        base = self.profiles[self.selected]
        new_name = self._unique_name(self.selected)
        self.profiles[new_name] = dict(base)
        self.selected = new_name
        self._rebuild()
        self.show("profiles")

    def on_profile_reset(self) -> None:
        self.profiles[self.selected] = dict(DEFAULT_PROFILE)
        self._rebuild()
        self.show("profiles")

    # ------------------------------------------------------------ 语音播报
    _VOICE_ENGINES = [("auto", i18n_t("自动（推荐：本地优先，逐级兜底）")),
                      ("piper", i18n_t("Piper 本地神经（离线）")),
                      ("edge", i18n_t("Edge 在线神经（需联网）")),
                      ("azure", i18n_t("Azure 付费在线（需密钥）")),
                      ("sapi", i18n_t("SAPI 本地兜底"))]
    _PACE = [("slow", i18n_t("慢")), ("normal", i18n_t("常速")), ("fast", i18n_t("快"))]

    def _dot(self, parent: tk.Frame, color: str) -> tk.Canvas:
        c = tk.Canvas(parent, width=10, height=10, bg=BG_CARD, highlightthickness=0)
        c.create_oval(2, 2, 8, 8, fill=color, outline="")
        return c

    def _set_dot(self, c: tk.Canvas, color: str) -> None:
        c.delete("all")
        c.create_oval(2, 2, 8, 8, fill=color, outline="")

    def _build_voice(self, f: tk.Frame) -> None:
        from .voice import config as voice_cfg
        from .voice import tts as vtts
        cfg = voice_cfg.get()
        card, _ = make_card(f, i18n_t("语音播报"), self.th)

        self._engine_by_label = {lbl: key for key, lbl in self._VOICE_ENGINES}
        self._engine_by_key = {key: lbl for key, lbl in self._VOICE_ENGINES}
        self._pace_by_label = {lbl: key for key, lbl in self._PACE}
        self._pace_by_key = {key: lbl for key, lbl in self._PACE}

        row1 = tk.Frame(card, bg=BG_CARD)
        row1.pack(fill="x", pady=2)
        tk.Label(row1, text=i18n_t("播报引擎"), bg=BG_CARD, fg=TEXT_SECONDARY,
                 font=self.th.font("caption"), width=14, anchor="w").pack(side="left")
        cur_eng = cfg.get("engine") if cfg.get("engine") in self._engine_by_key else "auto"
        self.v_engine_var = tk.StringVar(value=self._engine_by_key[cur_eng])
        combo = ttk.Combobox(row1, textvariable=self.v_engine_var, state="readonly",
                             width=30, font=self.th.font("body"),
                             values=list(self._engine_by_label))
        combo.pack(side="left")

        row2 = tk.Frame(card, bg=BG_CARD)
        row2.pack(fill="x", pady=2)
        tk.Label(row2, text=i18n_t("语速档位"), bg=BG_CARD, fg=TEXT_SECONDARY,
                 font=self.th.font("caption"), width=14, anchor="w").pack(side="left")
        cur_pace = cfg.get("pace") if cfg.get("pace") in self._pace_by_key else "normal"
        self.v_pace_var = tk.StringVar(value=self._pace_by_key[cur_pace])
        ttk.Combobox(row2, textvariable=self.v_pace_var, state="readonly", width=10,
                     font=self.th.font("body"),
                     values=list(self._pace_by_label)).pack(side="left")

        row3 = tk.Frame(card, bg=BG_CARD)
        row3.pack(fill="x", pady=2)
        tk.Label(row3, text=i18n_t("停顿强度"), bg=BG_CARD, fg=TEXT_SECONDARY,
                 font=self.th.font("caption"), width=14, anchor="w").pack(side="left")
        self.v_pause_var = tk.DoubleVar(value=float(cfg.get("pause_scale", 1.0)))
        ttk.Scale(row3, from_=0.5, to=1.5, variable=self.v_pause_var,
                  length=180).pack(side="left")
        self.v_pause_lbl = tk.Label(row3, text="1.0", bg=BG_CARD, fg=TEXT_MUTED,
                                    font=self.th.font("caption"))
        self.v_pause_lbl.pack(side="left", padx=8)
        self.v_pause_var.trace_add("write", lambda *a: self.v_pause_lbl.configure(
            text=f"{self.v_pause_var.get():.1f}"))

        note = tk.Label(card, text=i18n_t("在线档（Edge / Azure）需联网，播报文本会离开本机；默认关闭，仅在你主动选择时使用。"),
                        bg=BG_CARD, fg=TEXT_MUTED, font=self.th.font("caption"),
                        wraplength=560, justify="left")
        note.pack(anchor="w", pady=(6, 4))

        st = vtts.available()
        row4 = tk.Frame(card, bg=BG_CARD)
        row4.pack(fill="x", pady=2)
        self._dot(row4, "#2ecc71" if st.get("ok") else "#e74c3c").pack(side="left")
        self.v_status = tk.Label(row4, text=self._voice_status_text(st), bg=BG_CARD,
                                 fg=TEXT_SECONDARY, font=self.th.font("caption"), anchor="w")
        self.v_status.pack(side="left", padx=8)

        btns = tk.Frame(card, bg=BG_CARD)
        btns.pack(fill="x", pady=(8, 0))
        make_button(btns, i18n_t("保存语音设置"), "primary", command=self.on_voice_save,
                    th=self.th).pack(side="left")
        make_button(btns, i18n_t("试听一句"), "secondary", command=self.on_voice_test,
                    th=self.th).pack(side="left", padx=8)

    def _voice_status_text(self, st: dict) -> str:
        parts = []
        for e in st.get("engines") or []:
            s = e.get("status") or {}
            mark = i18n_t("可用") if s.get("ok") else s.get("code", i18n_t("不可用"))
            parts.append(f"{e['id']}: {mark}")
        return i18n_t("回落链：") + " → ".join(st.get("chain") or []) + "｜" + "，".join(parts)

    def on_voice_save(self) -> None:
        from .voice import config as voice_cfg
        eng = self._engine_by_label.get(self.v_engine_var.get(), "auto")
        pace = self._pace_by_label.get(self.v_pace_var.get(), "normal")
        r = voice_cfg.update_prefs(engine=eng, pace=pace,
                                   pause_scale=round(float(self.v_pause_var.get()), 2))
        self.v_status.configure(text=(i18n_t("已保存") if r.get("ok") else f"保存失败：{r.get('why')}"))

    def on_voice_test(self) -> None:
        from .voice import tts as vtts
        vtts.speak(i18n_t("这是一句试听，你好，我是巧手。"), play=True)

    # ------------------------------------------------------------ 无障碍预设
    def _a11y_dot_color(self, active: str | None) -> str:
        return "#2ecc71" if active else "#95a5a6"

    def _a11y_status_text(self, active: str | None) -> str:
        if not active:
            return i18n_t("未应用预设（中性基准）")
        p = self._a11y_by_name.get(active)
        return f"当前：{p['label']}" if p else f"当前：{active}"

    def _build_a11y(self, f: tk.Frame) -> None:
        from . import a11y_api, a11y_preset
        card, _ = make_card(f, i18n_t("无障碍预设"), self.th)
        try:
            presets = a11y_api.list_presets()["presets"]
        except Exception as e:
            tk.Label(card, text=f"预设清单读取失败：{type(e).__name__}: {e}",
                     bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("caption")).pack(anchor="w")
            return

        self._a11y_by_name = {p["name"]: p for p in presets}
        # 当前值只回读 `ui.a11y_preset` 的 active / flags，不在这里写配置。
        seg = a11y_preset.config_init(
            (load_config().get("ui") or {}).get("a11y_preset"))
        self.a_active = seg.get("active")
        self.a_flags = seg.get("flags")
        self.a_radio_var = tk.StringVar(value=self.a_active or "")

        for p in presets:
            name, label, hint = p["name"], p["label"], p["hint"]
            row = tk.Frame(card, bg=BG_CARD)
            row.pack(fill="x", pady=3, anchor="w")
            ttk.Radiobutton(row, variable=self.a_radio_var, value=name,
                            text=label).pack(side="left")
            tk.Label(row, text=hint, bg=BG_CARD, fg=TEXT_MUTED,
                     font=self.th.font("caption"), anchor="w",
                     wraplength=380, justify="left").pack(side="left", padx=10)

        rowst = tk.Frame(card, bg=BG_CARD)
        rowst.pack(fill="x", pady=(6, 2))
        self.a_dot = self._dot(rowst, self._a11y_dot_color(self.a_active))
        self.a_dot.pack(side="left")
        self.a_status = tk.Label(rowst, text=self._a11y_status_text(self.a_active),
                                 bg=BG_CARD, fg=TEXT_SECONDARY,
                                 font=self.th.font("caption"))
        self.a_status.pack(side="left", padx=8)

        center = tk.Frame(card, bg=BG_CARD)
        center.pack(pady=(8, 0))
        make_button(center, i18n_t("应用这一档"), "primary", command=self.on_a11y_apply,
                    th=self.th).pack(side="left")
        make_button(center, i18n_t("回滚上一档"), "secondary", command=self.on_a11y_rollback,
                    th=self.th).pack(side="left", padx=8)
        tk.Label(card, text=i18n_t("预设只调整巧手自身的字号、热区、焦点环、播报与确认强度；不改系统光标、DPI、主题、缩放。"),
                 bg=BG_CARD, fg=TEXT_MUTED, font=self.th.font("caption"),
                 wraplength=560, justify="left").pack(anchor="w", pady=(6, 0))

    def on_a11y_apply(self) -> None:
        from . import a11y_api
        name = self.a_radio_var.get()
        if not name:
            self._set_dot(self.a_dot, "#e74c3c")
            self.a_status.configure(text=i18n_t("先选一档再应用。"))
            return
        r = a11y_api.commit_preset(name)
        if r.get("ok"):
            seg = r.get("segment") or {}
            self.a_active = seg.get("active")
            self.a_flags = seg.get("flags")
            preset = r.get("preset") or {}
            self.a_radio_var.set(self.a_active or "")
            self._set_dot(self.a_dot, "#2ecc71")
            self.a_status.configure(text=f"当前：{preset.get('label') or self.a_active}")
        else:
            self._set_dot(self.a_dot, "#e74c3c")
            self.a_status.configure(text=f"应用失败：{r.get('msg') or r.get('code')}")

    def on_a11y_rollback(self) -> None:
        from . import a11y_api
        r = a11y_api.commit_rollback_preset()
        if r.get("ok"):
            seg = r.get("segment") or {}
            self.a_active = seg.get("active")
            self.a_flags = seg.get("flags")
            preset = r.get("preset")
            self.a_radio_var.set(self.a_active or "")
            if preset:
                self._set_dot(self.a_dot, "#2ecc71")
                self.a_status.configure(text=f"已回滚：{preset.get('label')}")
            else:
                self._set_dot(self.a_dot, "#95a5a6")
                self.a_status.configure(text=i18n_t("已回到中性基准"))
        else:
            self._set_dot(self.a_dot, "#e74c3c")
            self.a_status.configure(text=f"回滚失败：{r.get('msg') or r.get('code')}")

    # ------------------------------------------------------------ 账号与迁移
    def _build_migrate(self, f: tk.Frame) -> None:
        # 迁移模块未就绪：整卡降级提示，按钮不创建、不抛栈。
        if _migrate is None:
            card, _ = make_card(f, i18n_t("账号与迁移"), self.th)
            tk.Label(card, text=i18n_t("迁移模块未就绪（正在落盘）"), bg=BG_CARD,
                     fg=TEXT_MUTED, font=self.th.font("caption"), wraplength=560,
                     justify="left").pack(anchor="w", pady=8)
            return

        # 1) 本机设置包：导出 + 最近导出只读行
        c1, _ = make_card(f, i18n_t("本机设置包"), self.th)
        row1 = tk.Frame(c1, bg=BG_CARD)
        row1.pack(fill="x")
        make_button(row1, i18n_t("导出配置包"), "primary",
                    command=self.on_migrate_export, th=self.th).pack(side="left")
        self.mig_export_status = tk.Label(c1, text="", bg=BG_CARD, fg=TEXT_SECONDARY,
                                          font=self.th.font("caption"), anchor="w",
                                          wraplength=560, justify="left")
        self.mig_export_status.pack(fill="x", pady=(6, 0))
        self.mig_last_row = tk.Label(
            c1, text=i18n_t("查看最近导出") + "：" + self._mig_last_export_text(),
            bg=BG_CARD, fg=TEXT_MUTED, font=self.th.font("caption"), anchor="w",
            wraplength=560, justify="left")
        self.mig_last_row.pack(fill="x", pady=(4, 0))

        # 2) 导入配置包：文件 + 口令 + 覆盖策略
        c2, _ = make_card(f, i18n_t("导入配置包"), self.th)
        frow = tk.Frame(c2, bg=BG_CARD)
        frow.pack(fill="x", pady=2)
        tk.Label(frow, text=i18n_t("选择文件"), bg=BG_CARD, fg=TEXT_SECONDARY,
                 font=self.th.font("caption"), width=10, anchor="w").pack(side="left")
        self.mig_import_path = tk.StringVar(value="")
        tk.Label(frow, textvariable=self.mig_import_path, bg=BG_CARD, fg=TEXT_PRIMARY,
                 font=self.th.font("caption"), anchor="w").pack(side="left", padx=8)
        make_button(frow, i18n_t("选择文件"), "secondary",
                    command=self.on_migrate_pick_file, th=self.th).pack(side="right")
        prow = tk.Frame(c2, bg=BG_CARD)
        prow.pack(fill="x", pady=2)
        tk.Label(prow, text=i18n_t("口令"), bg=BG_CARD, fg=TEXT_SECONDARY,
                 font=self.th.font("caption"), width=10, anchor="w").pack(side="left")
        self.mig_import_pw = tk.Entry(prow, show="•", font=self.th.font("body"),
                                     bg=BG_CARD, fg=TEXT_PRIMARY, highlightthickness=1,
                                     highlightbackground=BORDER)
        self.mig_import_pw.pack(side="left")
        self.mig_mode = tk.StringVar(value="overwrite")
        ttk.Radiobutton(c2, text=i18n_t("全部覆盖"), variable=self.mig_mode,
                        value="overwrite").pack(anchor="w", pady=(4, 0))
        ttk.Radiobutton(c2, text=i18n_t("仅补缺失"), variable=self.mig_mode,
                        value="fill").pack(anchor="w")
        make_button(c2, i18n_t("导入"), "primary",
                    command=self.on_migrate_import, th=self.th).pack(anchor="w", pady=6)
        self.mig_import_status = tk.Label(c2, text="", bg=BG_CARD, fg=TEXT_SECONDARY,
                                          font=self.th.font("caption"), anchor="w",
                                          wraplength=560, justify="left")
        self.mig_import_status.pack(fill="x")

        # 3) 本机发送（同一局域网）：六位配对码 + 可选二维码
        c3, _ = make_card(f, i18n_t("本机发送（同一局域网）"), self.th)
        tk.Label(c3, text=i18n_t("第一步点开始发送；第二步让对方输这六位码"),
                 bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("caption"),
                 anchor="w", wraplength=560, justify="left").pack(anchor="w")
        srow = tk.Frame(c3, bg=BG_CARD)
        srow.pack(fill="x", pady=(6, 0))
        make_button(srow, i18n_t("开始发送"), "primary",
                    command=self.on_migrate_send, th=self.th).pack(side="left")
        self.mig_code_lbl = tk.Label(c3, text="", bg=BG_CARD, fg=TEXT_PRIMARY,
                                     font=("Consolas", 30, "bold"), anchor="w")
        self.mig_code_lbl.pack(anchor="w", pady=6)
        self.mig_send_hint = tk.Label(c3, text="", bg=BG_CARD, fg=TEXT_SECONDARY,
                                      font=self.th.font("caption"), anchor="w",
                                      wraplength=560, justify="left")
        self.mig_send_hint.pack(fill="x")
        self.mig_addr_lbl = tk.Label(c3, text="", bg=BG_CARD, fg=TEXT_MUTED,
                                     font=self.th.font("caption"), anchor="w")
        self.mig_addr_lbl.pack(fill="x")
        self.mig_qr_box = tk.Frame(c3, bg=BG_CARD)
        self.mig_qr_box.pack(anchor="w", pady=(6, 0))
        self.mig_send_status = tk.Label(c3, text="", bg=BG_CARD, fg=TEXT_MUTED,
                                        font=self.th.font("caption"), anchor="w",
                                        wraplength=560, justify="left")
        self.mig_send_status.pack(fill="x", pady=(4, 0))
        self._mig_send_timer = None

        # 4) 本机接收：对端地址 / 端口 / 六位码
        c4, _ = make_card(f, i18n_t("本机接收"), self.th)
        for key, lbl in (("host", i18n_t("对端地址")), ("port", i18n_t("端口")),
                         ("code", i18n_t("六位码"))):
            r = tk.Frame(c4, bg=BG_CARD)
            r.pack(fill="x", pady=2)
            tk.Label(r, text=lbl, bg=BG_CARD, fg=TEXT_SECONDARY,
                     font=self.th.font("caption"), width=10, anchor="w").pack(side="left")
            setattr(self, "mig_" + key, tk.Entry(r, font=self.th.font("body"),
                    bg=BG_CARD, fg=TEXT_PRIMARY, highlightthickness=1,
                    highlightbackground=BORDER))
            getattr(self, "mig_" + key).pack(side="left")
        make_button(c4, i18n_t("接收"), "primary",
                    command=self.on_migrate_receive, th=self.th).pack(anchor="w", pady=6)
        self.mig_recv_status = tk.Label(c4, text="", bg=BG_CARD, fg=TEXT_SECONDARY,
                                        font=self.th.font("caption"), anchor="w",
                                        wraplength=560, justify="left")
        self.mig_recv_status.pack(fill="x")

        # 5) 账号同步：本版本不做账号，只给说明；无登录框 / 假按钮。
        c5, _ = make_card(f, i18n_t("账号同步"), self.th)
        tk.Label(c5, text=i18n_t("需云服务，当前未启用"), bg=BG_CARD, fg=TEXT_MUTED,
                 font=self.th.font("caption"), anchor="w", wraplength=560,
                 justify="left").pack(anchor="w")
        make_button(c5, i18n_t("了解详情"), "secondary",
                    command=self._mig_account_info, th=self.th).pack(anchor="w", pady=6)

    # ------------------------------------------------------------ 迁移：动作
    def _mig_last_export_text(self) -> str:
        """data/migrate/ 下最新一份配置包的只读摘要；目录/文件缺失时给占位文案。"""
        try:
            d = ROOT / "data" / "migrate"
            if not d.exists():
                return i18n_t("未找到最近导出")
            files = [p for p in d.iterdir() if p.is_file()]
            if not files:
                return i18n_t("未找到最近导出")
            latest = max(files, key=lambda p: p.stat().st_mtime)
            st = latest.stat()
            import hashlib, datetime
            digest = hashlib.sha256(latest.read_bytes()).hexdigest()[:12]
            mtime = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
            return f"{latest.name} · {st.st_size} B · {digest} · {mtime}"
        except Exception:
            return i18n_t("未找到最近导出")

    def _mig_gate(self, verb: str, note: str) -> bool:
        from . import safety
        gate = safety.Gate(load_config())
        try:
            return bool(gate.confirm({"verb": verb, "note": note, "target": "config bundle"}))
        finally:
            gate.close()

    def on_migrate_export(self) -> None:
        from tkinter import filedialog, simpledialog
        if not self._mig_gate("migrate.export", i18n_t("导出配置包")):
            self.mig_export_status.configure(text=i18n_t("导出被取消"))
            return
        pw = simpledialog.askstring(i18n_t("口令"), i18n_t("输入配置包口令（掩码，不落盘）"),
                                    show="•", parent=self.root)
        if pw is None:
            self.mig_export_status.configure(text=i18n_t("导出被取消"))
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".mrprofile", parent=self.root,
            filetypes=[("配置包", "*.mrprofile")])
        if not path:
            self.mig_export_status.configure(text=i18n_t("导出被取消"))
            return
        try:
            r = _migrate.export_bundle(path, pw)
            detail = ""
            if isinstance(r, dict):
                detail = str(r.get("path") or r.get("file") or "")
            self.mig_export_status.configure(
                text=i18n_t("导出完成") + (f"：{detail}" if detail else ""))
            self.mig_last_row.configure(
                text=i18n_t("查看最近导出") + "：" + self._mig_last_export_text())
        except Exception as e:
            self.mig_export_status.configure(
                text=f"导出失败：{type(e).__name__}: {e}")
        finally:
            pw = None

    def on_migrate_pick_file(self) -> None:
        from tkinter import filedialog
        p = filedialog.askopenfilename(parent=self.root,
                                       filetypes=[("配置包", "*.mrprofile")])
        if p:
            self.mig_import_path.set(p)

    def on_migrate_import(self) -> None:
        path = self.mig_import_path.get().strip()
        if not path:
            self.mig_import_status.configure(text=i18n_t("请先选择配置包文件"))
            return
        pw = self.mig_import_pw.get()
        if not self._mig_gate("migrate.import", i18n_t("导入配置包")):
            self.mig_import_status.configure(text=i18n_t("导入被取消"))
            self.mig_import_pw.delete(0, "end")
            return
        mode = self.mig_mode.get()
        try:
            r = _migrate.import_bundle(path, pw, mode=mode)
            applied = (r or {}).get("applied", 0)
            skipped = (r or {}).get("skipped", 0)
            self.mig_import_status.configure(
                text=f"导入完成：已应用 {applied} 项，跳过 {skipped} 项")
        except Exception as e:
            self.mig_import_status.configure(
                text=f"导入失败：{type(e).__name__}: {e}")
        finally:
            self.mig_import_pw.delete(0, "end")  # 口令不落盘、用完即清
            pw = None

    def on_migrate_send(self) -> None:
        self.mig_send_status.configure(text=i18n_t("等待对方接收…"))

        def work() -> None:
            try:
                _migrate.serve_once(on_state=self._mig_on_send_state)
            except Exception as e:
                def _fail() -> None:
                    self.mig_send_status.configure(
                        text=f"发送失败：{type(e).__name__}: {e}")
                try:
                    self.root.after(0, _fail)
                except Exception:
                    _fail()

        threading.Thread(target=work, daemon=True).start()
        if self._mig_send_timer is not None:
            self.root.after_cancel(self._mig_send_timer)
        self._mig_send_timer = self.root.after(60000, self._mig_send_timeout)

    def _mig_on_send_state(self, state: dict) -> None:
        def upd() -> None:
            code = str((state or {}).get("code6") or "")
            self.mig_code_lbl.configure(text=code)
            self.mig_send_hint.configure(
                text=i18n_t("让对方在这台电脑上点『本机接收』并输入这六位数字"))
            port = str((state or {}).get("port") or "")
            host = self._mig_local_host() or str((state or {}).get("host") or "")
            self.mig_addr_lbl.configure(text=f"{host} : {port}")
            qr_text = None
            try:
                qr_text = _migrate.qr_text({"host": host, "port": port,
                                            "code6": code,
                                            "token": str((state or {}).get("token") or "")})
            except Exception:
                qr_text = None
            self._mig_render_qr(qr_text)
        try:
            self.root.after(0, upd)
        except Exception:
            upd()

    @staticmethod
    def _mig_local_host() -> str:
        import socket
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        except OSError:
            return ""
        finally:
            try:
                s.close()
            except Exception:
                pass

    def _mig_render_qr(self, qr_text: str | None) -> None:
        for c in self.mig_qr_box.winfo_children():
            c.destroy()
        avail = False
        try:
            avail = bool(_migrate.qr_available())
        except Exception:
            avail = False
        if avail and qr_text:
            cv = tk.Canvas(self.mig_qr_box, width=120, height=120, bg=BG_CARD,
                           highlightthickness=1, highlightbackground=BORDER)
            cv.pack(side="left")
            tk.Label(self.mig_qr_box, text=qr_text, bg=BG_CARD, fg=TEXT_MUTED,
                     font=self.th.font("caption"), wraplength=160,
                     justify="left").pack(side="left", padx=10)
        else:
            tk.Label(self.mig_qr_box,
                     text=i18n_t("本机不能显示二维码，请用六位码 —— 这是正常的降级，不影响传输"),
                     bg=BG_CARD, fg=TEXT_MUTED, font=self.th.font("caption"),
                     anchor="w", wraplength=560, justify="left").pack(anchor="w")

    def _mig_send_timeout(self) -> None:
        self._mig_send_timer = None
        self.mig_code_lbl.configure(text="")
        self.mig_send_hint.configure(text="")
        self.mig_addr_lbl.configure(text="")
        self.mig_send_status.configure(text=i18n_t("已取消，重新开始请再点一次"))
        for c in self.mig_qr_box.winfo_children():
            c.destroy()
        tk.Label(self.mig_qr_box,
                 text=i18n_t("本机不能显示二维码，请用六位码 —— 这是正常的降级，不影响传输"),
                 bg=BG_CARD, fg=TEXT_MUTED, font=self.th.font("caption"),
                 anchor="w", wraplength=560, justify="left").pack(anchor="w")

    def on_migrate_receive(self) -> None:
        host = self.mig_host.get().strip()
        port = self.mig_port.get().strip()
        code6 = self.mig_code.get().strip()
        if not host or not port or not code6:
            self.mig_recv_status.configure(text=i18n_t("请填全对端地址、端口与六位码"))
            return
        try:
            r = _migrate.send_to(host, port, code6, None, password=None)
        except Exception as e:
            self.mig_recv_status.configure(
                text=f"接收失败：{type(e).__name__}: {e}")
            return
        r = r or {}
        if r.get("ok"):
            self.mig_recv_status.configure(
                text=i18n_t("已收到 {文件名}，SHA256 校验通过").format(
                    文件名=r.get("received_path") or r.get("file") or code6))
            return
        code = r.get("code")
        errs = {
            "BAD_PAIR_CODE": i18n_t("配对码不对，请让对方念一遍那六位数字"),
            "UNREACHABLE": i18n_t("连不上对方（同一局域网/防火墙？）"),
            "PAIR_TIMEOUT": i18n_t("60 秒没等到，请重新开始"),
        }
        self.mig_recv_status.configure(
            text=errs.get(code, f"接收失败：{r.get('msg') or code}"))

    def _mig_account_info(self) -> None:
        from tkinter import messagebox
        messagebox.showinfo(
            i18n_t("账号同步"),
            i18n_t("本版本不联网、不做账号，配置包迁移就是替代方案。"),
            parent=self.root)

    # ------------------------------------------------------------ 密码保险柜
    def _build_vault(self, f: tk.Frame) -> None:
        card, _ = make_card(f, i18n_t("密码保险柜"), self.th)

        rowst = tk.Frame(card, bg=BG_CARD)
        rowst.pack(fill="x", pady=2)
        self.v_dot = self._dot(rowst, "#95a5a6")
        self.v_dot.pack(side="left")
        self.v_status = tk.Label(rowst, text="", bg=BG_CARD, fg=TEXT_SECONDARY,
                                 font=self.th.font("caption"), anchor="w")
        self.v_status.pack(side="left", padx=8)

        self.v_bridge = self._row(card, i18n_t("桥状态"))
        self.v_state = self._row(card, i18n_t("库状态"))
        self.v_dir = self._row(card, i18n_t("监听目录"))
        self.v_change = self._row(card, i18n_t("最近变更"))
        self.v_files = self._row(card, i18n_t("备份文件"))

        switch_row = tk.Frame(card, bg=BG_CARD)
        switch_row.pack(fill="x", pady=(8, 2))
        cfg = load_config()
        self.v_unatt_var = tk.BooleanVar(
            value=bool((cfg.get("vault") or {}).get("allow_unattended", False)))
        ttk.Checkbutton(switch_row, variable=self.v_unatt_var, text="",
                        command=self.on_vault_unattended).pack(side="left")
        tk.Label(switch_row, text=i18n_t("允许无人值守填充密码"),
                 bg=BG_CARD, fg=TEXT_SECONDARY, font=self.th.font("caption"),
                 anchor="w").pack(side="left", padx=8)
        self.v_unatt_hint = tk.Label(
            card, text=i18n_t("默认关：填充一律先停手问人；打开需二次确认。"),
            bg=BG_CARD, fg=TEXT_MUTED, font=self.th.font("caption"),
            wraplength=560, justify="left")
        self.v_unatt_hint.pack(anchor="w")

        pw_row = tk.Frame(card, bg=BG_CARD)
        pw_row.pack(fill="x", pady=(8, 2))
        tk.Label(pw_row, text=i18n_t("主密码"), bg=BG_CARD, fg=TEXT_SECONDARY,
                 font=self.th.font("caption"), width=14, anchor="w").pack(side="left")
        self.v_pw = tk.Entry(pw_row, show="•", font=self.th.font("body"),
                             bg=BG_CARD, fg=TEXT_PRIMARY, highlightthickness=1,
                             highlightbackground=BORDER)
        self.v_pw.pack(side="left")

        btns = tk.Frame(card, bg=BG_CARD)
        btns.pack(fill="x", pady=(8, 0))
        make_button(btns, i18n_t("刷新状态"), "secondary",
                    command=self.on_vault_refresh, th=self.th).pack(side="left")
        make_button(btns, i18n_t("解锁"), "primary",
                    command=self.on_vault_unlock, th=self.th).pack(side="left", padx=8)
        make_button(btns, i18n_t("锁定"), "secondary",
                    command=self.on_vault_lock, th=self.th).pack(side="left", padx=8)

        vault_html = (cfg.get("ecosystem") or {}).get("vault_html") or DEFAULT_VAULT_HTML
        tk.Label(card,
                 text=i18n_t("主库磁盘文件仍是 {path}，巧手不动它、不迁移。", path=vault_html),
                 bg=BG_CARD, fg=TEXT_MUTED, font=self.th.font("caption"),
                 wraplength=560, justify="left").pack(anchor="w", pady=(6, 2))
        tk.Label(card,
                 text=i18n_t("填充一律「先停手问人」；无人值守只在上面开关显式打开后生效。"),
                 bg=BG_CARD, fg=TEXT_MUTED, font=self.th.font("caption"),
                 wraplength=560, justify="left").pack(anchor="w")

        self.on_vault_refresh()

    def on_vault_refresh(self) -> None:
        from . import vault
        try:
            r = vault.cli(["status"])
            data = r.get("data") or {}
        except Exception as e:
            data = {"bridge": {"ok": False, "error": f"{type(e).__name__}: {e}"}}
        bridge = data.get("bridge") or {}
        bridge_ok = bool(bridge.get("ok"))
        unlocked = bool(data.get("unlocked"))
        watcher = data.get("watcher") or {}
        last_change = watcher.get("last_change") or {}
        files = watcher.get("files") or []

        self.v_bridge.configure(
            text=i18n_t("桥通") if bridge_ok
            else i18n_t("不通：") + str(bridge.get("error") or i18n_t("桥未运行")))
        self.v_state.configure(text=i18n_t("已解锁") if unlocked else i18n_t("未解锁"))
        self.v_dir.configure(text=str(watcher.get("dir") or "-"))
        if last_change.get("reason"):
            self.v_change.configure(
                text=f"{last_change.get('reason')}（{last_change.get('at') or '-'}）")
        else:
            self.v_change.configure(text=i18n_t("暂无变更"))
        self.v_files.configure(text=str(len(files)))

        if not bridge_ok:
            self._set_dot(self.v_dot, "#e74c3c")
            self.v_status.configure(text=i18n_t("回环桥不可达；密码保险柜未连接。"))
        elif unlocked:
            self._set_dot(self.v_dot, "#2ecc71")
            self.v_status.configure(text=i18n_t("桥已连接，库已解锁。"))
        else:
            self._set_dot(self.v_dot, "#95a5a6")
            self.v_status.configure(text=i18n_t("桥已连接，库未解锁。"))

    def on_vault_unattended(self) -> None:
        from . import vault, safety
        want = bool(self.v_unatt_var.get())
        cfg = load_config()
        if want:
            gate = safety.Gate(cfg)
            try:
                approved = gate.confirm({
                    "verb": "vault.fill",
                    "note": i18n_t("允许无人值守自动填充密码"),
                    "target": i18n_t("密码保险柜"),
                })
            finally:
                gate.close()
            if not approved:
                self.v_unatt_var.set(False)
                self.v_unatt_hint.configure(
                    text=i18n_t("已取消：未获人确认，保持关闭。"))
                return
        r = vault.set_allow_unattended(want)
        if r.get("ok"):
            self.v_unatt_hint.configure(
                text=i18n_t("已开启无人值守填充（仍只在本机，不取明文出机）。") if want
                else i18n_t("已关闭：填充前必须先问人。"))
        else:
            self.v_unatt_var.set(not want)
            self.v_unatt_hint.configure(
                text=f"写配置失败：{r.get('msg') or r.get('code')}")

    def on_vault_unlock(self) -> None:
        from . import vault
        pw = self.v_pw.get()
        if not pw:
            self.v_unatt_hint.configure(
                text=i18n_t("请先输入主密码（掩码显示，不落盘）。"))
            return
        try:
            r = vault.unlock(password=pw, cfg=load_config())
        except Exception as e:
            r = {"ok": False, "code": type(e).__name__, "msg": str(e)}
        self.v_pw.delete(0, "end")  # 明文不留界面、不落盘
        if r.get("ok"):
            self.v_unatt_hint.configure(text=i18n_t("解锁成功，密钥只在内存。"))
        else:
            self.v_unatt_hint.configure(
                text=f"解锁失败：{r.get('msg') or r.get('code')}")
        self.on_vault_refresh()

    def on_vault_lock(self) -> None:
        from . import vault
        try:
            r = vault.cli(["lock"])
        except Exception as e:
            r = {"ok": False, "msg": str(e)}
        self.v_unatt_hint.configure(
            text=i18n_t("已锁定，内存密钥已清除。") if r.get("ok")
            else f"锁定失败：{r.get('msg')}")
        self.on_vault_refresh()

    # ------------------------------------------------------------ 命中率与待教
    def _build_learn(self, f: tk.Frame) -> None:
        card1, _ = make_card(f, i18n_t("命中率（近 7 天）"), self.th)
        self.l_rule = self._row(card1, i18n_t("规则命中率"))
        self.l_kb = self._row(card1, i18n_t("知识库命中率"))
        self.l_t0 = self._row(card1, i18n_t("T0 命中"))
        self.l_t1 = self._row(card1, i18n_t("T1 命中"))
        self.l_model = self._row(card1, i18n_t("模型兜底占比"))
        self.l_sample = tk.Label(card1, text="", bg=BG_CARD, fg=TEXT_MUTED,
                                 font=self.th.font("caption"), anchor="w")
        self.l_sample.pack(fill="x")

        card2, _ = make_card(f, i18n_t("待教说法（长尾 Top 5）"), self.th)
        self.l_tree = ttk.Treeview(card2, columns=("text", "count", "status"),
                                   show="headings", height=6)
        for cid, text, w in (("text", i18n_t("说法"), 380), ("count", i18n_t("次数"), 90),
                             ("status", i18n_t("状态"), 110)):
            self.l_tree.heading(cid, text=text)
            self.l_tree.column(cid, width=w, anchor="w")
        self._style_tree(self.l_tree)
        self.l_tree.pack(fill="x")
        self.l_empty = make_empty_state(
            card2, i18n_t("暂无待教说法"),
            i18n_t("识别没把握的说法会自动列在这里；升档是后台的活。"), self.th)
        row = tk.Frame(card2, bg=BG_CARD)
        row.pack(fill="x", pady=(8, 0))
        make_button(row, i18n_t("刷新"), "secondary",
                    command=self.on_learn_refresh, th=self.th).pack(side="left")
        self.on_learn_refresh()

    def on_learn_refresh(self) -> None:
        from . import kb
        try:
            stats = kb.hit_stats(days=7)
        except Exception:
            stats = {"total": 0, "rule_rate": 0.0, "kb_rate": 0.0,
                     "t0": 0, "t1": 0, "model_share": 0.0}

        def _pct(x: object) -> str:
            return f"{round(float(x or 0) * 100, 1)}%"

        self.l_rule.configure(text=_pct(stats.get("rule_rate")))
        self.l_kb.configure(text=_pct(stats.get("kb_rate")))
        self.l_t0.configure(text=f"{stats.get('t0', 0)} 条")
        self.l_t1.configure(text=f"{stats.get('t1', 0)} 条")
        self.l_model.configure(text=_pct(stats.get("model_share")))
        self.l_sample.configure(
            text=i18n_t("样本太少，仅供参考。") if int(stats.get("total") or 0) < 10 else "")

        try:
            teach = kb.teach_list(limit=5)
        except Exception:
            teach = {"count": 0, "top": []}
        for i in self.l_tree.get_children():
            self.l_tree.delete(i)
        top = teach.get("top") or []
        for idx, item in enumerate(top):
            self.l_tree.insert(
                "", "end", iid=str(item.get("entry_id") or idx),
                tags=("odd",) if idx % 2 else (),
                values=(str(item.get("text") or "-"),
                        int(item.get("count") or 0),
                        str(item.get("status") or "-")))
        self._show_empty(self.l_tree, self.l_empty, not top)

    # ------------------------------------------------------------ 导航
    def _show_single_section(self, key: str) -> None:
        """截图/检视用：只显示某一张卡（如 about 的「支持巧手」）。不影响正常三页。"""
        builders = {
            "about": self._build_about, "backer": self._build_backer,
            "license": self._build_license, "vault": self._build_vault,
        }
        fn = builders.get(key)
        if not fn:
            return
        for f in self.frames.values():
            f.pack_forget()
        self.simple_frame.pack_forget()
        frame, inner = self._make_scroll_page(self.stage)
        box = tk.Frame(inner, bg=BG_APP)
        box.pack(fill="x")
        fn(box)
        frame.pack(fill="both", expand=True)
        localize_tree(self.root)

    def show(self, key: str) -> None:
        for k, frame in self.frames.items():
            frame.pack_forget()
            if k in self.nav_buttons:
                self.nav_buttons[k].configure(bg=BG_NAV, fg=TEXT_SECONDARY)
        self.simple_frame.pack_forget()
        if key == "simple":
            self.simple_frame.pack(fill="both", expand=True)
            self.ui_mode = "simple"
            ui_a11y.save_ui_prefs(mode="simple")
            return
        if key not in self.frames:
            key = "home"
        self.frames[key].pack(fill="both", expand=True)
        if key in self.nav_buttons:
            self.nav_buttons[key].configure(bg=theme.BG_HOVER, fg=TEXT_PRIMARY)
        self.ui_mode = "standard"
        ui_a11y.save_ui_prefs(mode="standard")

    # ------------------------------------------------------------ 数据
    def collect(self) -> dict:
        d: dict = {}
        try:
            d["svc"] = __import__("dp.service", fromlist=["status"]).status()
        except Exception as e:
            d["svc"] = {"installed": False, "error": str(e)}
        try:
            d["jobs"] = __import__("dp.jobs", fromlist=["status"]).status()
        except Exception as e:
            d["jobs"] = {"armed": {"armed": False}, "error": str(e)}
        try:
            d["consent"] = consent_mod.status()
        except Exception as e:
            d["consent"] = {"error": str(e), "today": {}, "kb": {}}
        try:
            from . import watch
            d["watch"] = watch.probe(0.25)
        except Exception as e:
            d["watch"] = {"ok": False, "error": str(e)}
        d["actions"] = policy.actions(30)
        d["pending"] = policy.pending(30)
        d["kb"] = policy.load_kb()
        return d

    def refresh(self) -> None:
        self.data = self.collect()
        c = self.data.get("consent") or {}
        paused = bool(c.get("paused"))
        mode = str(c.get("effective_mode") or c.get("mode") or "kb")
        if paused:
            left = int(float(c.get("pause_left_s") or 0) // 60) + 1
            self.lbl_title.configure(text=f"{TXT_PAUSED}（还剩 {left} 分钟）",
                                     fg="#ffcc66")
            self._head_dot.configure(background=BG_HEADER)
            self._head_dot.delete("all")
            self._head_dot.create_oval(3, 3, 9, 9, fill=theme.STATUS["wait"]["dot"],
                                       outline="")
            self.btn_pause.configure(text=i18n_t("立即恢复"), command=self.on_resume)
        else:
            running = mode != "monitor"
            self.lbl_title.configure(text=TXT_RUNNING if running else TXT_MONITOR,
                                     fg="#8ff0a4" if running else "#ffcc66")
            self._head_dot.delete("all")
            self._head_dot.create_oval(
                3, 3, 9, 9,
                fill=theme.STATUS["ok" if running else "wait"]["dot"], outline="")
            self.btn_pause.configure(text=i18n_t("暂停 30 分钟"), command=self.on_pause)
        kb = c.get("kb") or {}
        self.lbl_sub.configure(text=f"知识库 {kb.get('version', '-')} · "
                                    f"{kb.get('entries', 0)} 条特征 · "
                                    f"今天已处理 {int((c.get('today') or {}).get('actions', 0))} 次")

        mode_txt = {"monitor": i18n_t("只记录，不操作"), "kb": i18n_t("按知识库处理"),
                    "aggressive": i18n_t("全部处理（排障用）")}.get(mode, mode)
        self.s_mode.configure(text=mode_txt)
        w = self.data.get("watch") or {}
        self.s_perception.configure(
            text=(f"事件驱动（{w.get('hooks', 0)} 个钩子，弹窗出现即响应）" if w.get("ok")
                  else i18n_t("轮询（事件钩子不可用，已自动降级）")))
        svc = self.data.get("svc") or {}
        self.s_service.configure(text=f"{svc.get('state', '未安装')} · 启动类型 "
                                      f"{svc.get('start_type', '-')}"
                                      if svc.get("installed") else i18n_t("未安装"))
        jobs = self.data.get("jobs") or {}
        armed = (jobs.get("armed") or {}).get("armed")
        self.s_jobs.configure(text=i18n_t("已武装（不需要弹 UAC）") if armed else i18n_t("未武装（有需要时再开）"))
        self.s_uac.configure(text=i18n_t("已开启") if (load_config().get("elevate") or {}).get(
            "enabled") else i18n_t("未开启（默认靠免弹窗通道）"))

        today = c.get("today") or {}
        self.s_today.configure(text=f"关窗 {today.get('closed', 0)} · "
                                    f"结束进程 {today.get('killed', 0)} · "
                                    f"替你点了 {today.get('clicked', 0)}")
        self.s_pending.configure(text=f"{c.get('pending', 0)} 个程序等你决定")
        self.s_kb.configure(text=f"{kb.get('version', '-')}（{kb.get('entries', 0)} 条，"
                                 f"信任发布者 {kb.get('trusted', 0)} 个）")
        b = self._budget_view()
        self.s_res.configure(text=("空闲 CPU %.1f%% · 内存 %.0f MB · 空闲唤醒 %d 次"
                                   % (b.get("cpu_pct", 0), b.get("rss_mb", 0),
                                      b.get("scans", 0))) if b.get("ok") is not None
                             else i18n_t("还没测过：点下面「测一次资源」"))
        self.s_lat.configure(text=("L1 p95 %.0f ms · 硬超时 %s ms"
                                   % (b.get("l1_p95_ms", 0),
                                      (b.get("budget") or {}).get("l1_ms_hard", "-")))
                             if b.get("ok") is not None else "-")
        self.s_bud.configure(text=("空闲 CPU≤%.1f%% / 内存≤%.0fMB / 零轮询 · %s"
                                   % (float((b.get("budget") or {}).get("cpu_pct_idle", 0.5)),
                                      float((b.get("budget") or {}).get("rss_mb_idle", 80)),
                                      i18n_t("已通过") if b.get("ok") else i18n_t("未通过")
                                      if b.get("ok") is not None else i18n_t("未测")))
                             if b.get("ok") is not None else i18n_t("空闲 CPU≤0.5% / 内存≤80MB / 零轮询"))
        au = c.get("audit") or {}
        self.s_audit.configure(text=("完整（%d 条）" % au.get("count", 0)) if au.get("ok")
                               else f"异常：{au.get('reason', '未知')}")

        chk = self._selfcheck()
        self.i_step1.configure(text=chk["text"])
        self.i_step2.configure(text=f"{'已完成' if svc.get('installed') and str(svc.get('state')) == 'RUNNING' else '待完成'} · {svc.get('state', '未安装')}")
        self.i_step3.configure(text=f"{'已完成' if chk['guard'] else '待完成'} · "
                                    f"值守进程{'在跑' if chk['guard'] else '未跑'}")

        self._fill_pending()
        self._fill_kb()
        self._fill_actions()

    def _budget_view(self) -> dict:
        """读最近一次空闲实测（data/policy/budget_last.json），没有就返回空。"""
        try:
            p = policy.DATA_DIR / "budget_last.json"
            if p.exists():
                return json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception:
            pass
        return {}

    def _selfcheck(self) -> dict:
        from . import service
        svc = self.data.get("svc") or {}
        guard = False
        try:
            import psutil
            for p in psutil.process_iter(["cmdline"]):
                cl = " ".join(p.info.get("cmdline") or [])
                if "dp.consent" in cl and "run" in cl:
                    guard = True
                    break
        except Exception:
            pass
        ok = bool(svc.get("installed") and str(svc.get("state")) == "RUNNING")
        text = (i18n_t("通过：服务在跑，事件钩子可用") if ok and (self.data.get("watch") or {}).get("ok")
                else i18n_t("通过（服务在跑，识别走轮询）") if ok
                else i18n_t("待完成：先开后台服务，再开值守"))
        return {"ok": ok, "guard": guard, "text": text}

    def _fill_pending(self) -> None:
        for i in self.pend_tree.get_children():
            self.pend_tree.delete(i)
        for idx, rec in enumerate(self.data.get("pending") or []):
            why = ",".join((rec.get("reasons") or [])[:2])
            self.pend_tree.insert("", "end", iid=rec.get("sig"),
                                  tags=("odd",) if idx % 2 else (),
                                  values=(rec.get("exe_name") or rec.get("exe") or "-",
                                          rec.get("title") or "-", why))
        self._show_empty(self.pend_tree, self.pend_empty,
                         not self.pend_tree.get_children())

    def _fill_kb(self) -> None:
        kb = self.data.get("kb") or {}
        self.lbl_kb.configure(text=f"版本 {kb.get('kb_version')} · 更新于 "
                                   f"{kb.get('updated_at') or '-'} · 来源 "
                                   f"{kb.get('source') or '-'}")
        for i in self.kb_tree.get_children():
            self.kb_tree.delete(i)
        for idx, e in enumerate((kb.get("entries") or [])[:200]):
            self.kb_tree.insert("", "end", tags=("odd",) if idx % 2 else (),
                                values=(e.get("kind"), e.get("id"), e.get("action"),
                                        str(e.get("rationale") or "")[:60]))
        self._show_empty(self.kb_tree, self.kb_empty,
                         not self.kb_tree.get_children())

    def _fill_actions(self) -> None:
        for i in self.act_tree.get_children():
            self.act_tree.delete(i)
        for idx, a in enumerate(reversed(self.data.get("actions") or [])):
            ts = time.strftime("%m-%d %H:%M:%S", time.localtime(float(a.get("ts") or 0)))
            self.act_tree.insert("", "end", iid=str(a.get("id")),
                                 tags=("odd",) if idx % 2 else (),
                                 values=(ts, a.get("exe_name") or a.get("exe") or "-",
                                         a.get("action"), i18n_t("成功") if a.get("done") else i18n_t("失败"),
                                         a.get("entry_id") or i18n_t("启发式")))
        self._show_empty(self.act_tree, self.act_empty,
                         not self.act_tree.get_children())

    # ------------------------------------------------------------ 动作
    def _say(self, text: str) -> None:
        self.i_out.delete("1.0", "end")
        self.i_out.insert("1.0", text)

    def on_pause(self) -> None:
        r = consent_mod._write_consent({"pause_until": round(time.time() + 1800, 3)})
        self._say(f"已暂停 30 分钟：{r}")
        self.refresh()

    def on_resume(self) -> None:
        r = consent_mod._write_consent({"pause_until": 0})
        self._say(f"已恢复：{r}")
        self.refresh()

    def on_check(self) -> None:
        self._say(i18n_t("体检中…"))
        def work():
            out = []
            w = self.data.get("watch") or {}
            out.append(f"事件钩子：{'可用' if w.get('ok') else '不可用'}")
            au = policy.verify_audit()
            out.append(f"审计链：{'完整' if au.get('ok') else '异常 ' + str(au.get('reason'))}")
            out.append(f"知识库：{len((self.data.get('kb') or {}).get('entries') or [])} 条")
            self.root.after(0, lambda: self._say("\n".join(out)))
        threading.Thread(target=work, daemon=True).start()

    def on_measure(self) -> None:
        self._say(i18n_t("正在测资源（8 秒，期间请别切窗口）…"))
        def work():
            from . import budget as _budget
            r = _budget.measure(8.0)
            txt = (f"空闲 CPU {r['cpu_pct']}% / 内存 {r['rss_mb']}MB / 空闲唤醒 {r['scans']} 次\n"
                   f"结论：{'通过' if r.get('ok') else '未通过 ' + str(r.get('pass'))}")
            self.root.after(0, lambda: (self._say(txt), self.refresh()))
        threading.Thread(target=work, daemon=True).start()

    def on_init(self) -> None:
        self._say(i18n_t("正在初始化…"))
        def work():
            lines = []
            try:
                from . import service
                st = service.status()
                if not st.get("installed"):
                    r = service.install(yes=False)
                    lines.append(f"安装服务：{r.get('code') or r.get('state') or r}")
                    if r.get("code") == "NEEDS_ELEVATION":
                        lines.append(i18n_t("需要管理员权限：请右键以管理员身份运行一次 setup.cmd"))
                else:
                    lines.append(f"服务已安装：{st.get('state')}")
            except Exception as e:
                lines.append(f"安装服务失败：{type(e).__name__}: {e}")
            try:
                r = consent_mod.set_mode("kb")
                lines.append(f"值守档位：{r.get('mode')}")
            except Exception as e:
                lines.append(f"设置档位失败：{e}")
            self.root.after(0, lambda: (self._say("\n".join(lines)), self.refresh()))
        threading.Thread(target=work, daemon=True).start()

    def on_install_service(self) -> None:
        self._say(i18n_t("安装/启动后台服务…"))
        def work():
            from . import service
            st = service.status()
            r = service.start() if st.get("installed") else service.install(yes=False)
            self.root.after(0, lambda: (self._say(json.dumps(r, ensure_ascii=False)),
                                        self.refresh()))
        threading.Thread(target=work, daemon=True).start()

    def on_start_guard(self) -> None:
        self._say(i18n_t("正在拉起值守进程…"))
        try:
            import subprocess
            py = ROOT / ".venv" / "Scripts" / "pythonw.exe"
            exe = str(py) if py.exists() else sys.executable
            subprocess.Popen([exe, "-X", "utf8", "-m", "dp.consent", "run"], cwd=str(ROOT),
                             creationflags=0x00000008 | 0x08000000)
            self._say(i18n_t("已拉起。关掉这个设置页也不影响。"))
        except Exception as e:
            self._say(f"拉起失败：{type(e).__name__}: {e}")
        self.refresh()

    def on_teach(self, kind: str) -> None:
        sel = self.pend_tree.selection()
        if not sel:
            self._say(i18n_t("先在上面选一条。"))
            return
        done = []
        for sig in sel:
            r = policy.teach(sig, kind)
            done.append(f"{sig[:8]} → {r.get('entry', {}).get('id') if r.get('ok') else r.get('code')}")
        self._say("已记住：\n" + "\n".join(done))
        self.refresh()

    def on_clear_pending(self) -> None:
        n = policy.clear_pending()
        self._say(f"已清空待确认，剩 {n} 条。")
        self.refresh()

    def on_import(self) -> None:
        r = policy.import_legacy()
        self._say(f"导入结果：{json.dumps(r, ensure_ascii=False)}")
        self.refresh()

    def on_rollback(self) -> None:
        sel = self.act_tree.selection()
        if not sel:
            self.r_out.configure(text=i18n_t("先在表格里选一条。"))
            return
        r = policy.rollback(sel[0])
        self.r_out.configure(text=f"撤销结果：{r.get('rollback')}")
        self.refresh()

    def on_verify(self) -> None:
        v = policy.verify_audit()
        self.r_out.configure(text=f"审计链：{v}")

    # ------------------------------------------------------------ 截图/退出
    def _capture_and_quit(self) -> None:
        try:
            from PIL import ImageGrab
            self.root.update_idletasks()
            self.root.attributes("-topmost", True)
            self.root.lift()
            time.sleep(0.4)
            x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
            w, h = self.root.winfo_width(), self.root.winfo_height()
            img = ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True)
            img.save(self._shot)
            print(f"saved: {self._shot}")
        except Exception as e:
            print(f"shot failed: {type(e).__name__}: {e}")
        self.root.after(200, self.root.destroy)

    def _wire_keyboard(self) -> None:
        """键盘可达：Esc 关窗、F5 刷新、Ctrl+Enter 刷新、Tab 遍历、空格/回车触发。

        Tk 对读屏器（UIA/MSAA）几乎不暴露控件树，所以"读得到"这件事主要靠微信
        文本通道承担；这里把键盘这一半做扎实，保证不接鼠标也能走完常用流程。
        """
        self.root.bind("<Escape>", lambda e: self.root.destroy())
        self.root.bind("<F5>", lambda e: self.refresh())
        self.root.bind("<Control-Return>", lambda e: self.refresh())

        def walk(w):
            try:
                if "takefocus" in w.keys():
                    w.configure(takefocus=True)
            except Exception:
                pass
            for c in w.winfo_children():
                walk(c)

        walk(self.root)
        try:
            from .im import tts as tts_mod
            tts_mod.speak_local(i18n_t("巧手设置已打开，Tab 切换，回车触发，Esc 关闭"), rate=2)
        except Exception:
            pass

    def run(self) -> None:
        try:
            self._wire_keyboard()
        except Exception:
            pass
        self.root.mainloop()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    shot = None
    if "--shot" in argv:
        i = argv.index("--shot")
        shot = argv[i + 1] if len(argv) > i + 1 else str(ROOT / "_cache" / "settings.png")
    kwargs = {}
    for flag, key in (("--page", "page"), ("--contrast", "contrast"),
                      ("--scale", "scale"), ("--size", "size")):
        if flag in argv:
            i = argv.index(flag)
            val = argv[i + 1] if len(argv) > i + 1 else None
            kwargs[key] = float(val) if key == "scale" and val else val
    # --section <key>：只为截图/检视某个卡片（about 等），不进三页导航
    if "--section" in argv:
        i = argv.index("--section")
        kwargs["only_section"] = argv[i + 1] if len(argv) > i + 1 else None
    app = SettingsApp(shot_path=shot, **kwargs)
    app.run()
    return 0


def cli(argv: list[str]) -> dict:
    """CLI 桥：`qiaoshou settings` 打开唯一的设置页。

    优先用系统自带的 WPF 版（settings.ps1）：客户机不一定装了带 Tk 的 Python，
    tkinter 版只作为开发机上的后备。
    """
    from .util import envelope
    ps = ROOT / "settings.ps1"
    if ps.exists():
        try:
            import subprocess
            subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                            "-File", str(ps)], cwd=str(ROOT))
            return envelope("settings", {"via": "wpf", "closed": True})
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        else:
            last_err = ""
    else:
        last_err = i18n_t("settings.ps1 缺失")
    try:
        rc = main(argv)
        return envelope("settings", {"via": "tkinter", "closed": True, "rc": rc,
                                     "wpf_error": last_err}, ok=rc == 0)
    except Exception as e:
        return envelope("settings", ok=False, code="UI_FAIL",
                        msg=f"WPF: {last_err}; Tk: {type(e).__name__}: {e}")


if __name__ == "__main__":
    raise SystemExit(main())


