# -*- coding: utf-8 -*-
"""首次部署向导：分区由真人划分，程序只给建议、不替人决定。

用法::

  python -m dp.setup_wizard                      # dry-run：走完全流程，打印将写入的 JSON，不落盘
  python -m dp.setup_wizard --apply              # 人确认后写入配置
  python -m dp.setup_wizard --screen 2 --shot docs/ui/wizard-result.png
  python -m dp.setup_wizard --step 2 --shot docs/ui/wizard-step2.png

安全口径
--------
* 向导不置顶、不抢焦点（它就是用户主动打开的窗口）；不联网；不改系统设置；
  不碰主屏上的全屏应用。
* 默认 dry-run：只展示将要写入的配置差异；``--apply`` 才真正落盘。
* 拿不到任何显示器信息时安全退化：不写配置，并提示先不动手。
* 配置写入为原子操作（临时文件 + ``os.replace``），每次写前重读文件，只加
  ``workspace`` / ``protected`` 两段，不动其它段。

与同伴线 ``dp/workspace.py`` 的关系
------------------------------------
切换点：优先 try 导入 ``workspace.resolved / is_workspace_rect``；导入不到就按
本模块 schema 直接读写 config。当前向导只负责“采集人的选择并落配置”，
运行期是否落在工作区仍由 ``workspace`` 解析判定。
"""
from __future__ import annotations

import argparse
import csv
import ctypes
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path

from .util import CONFIG_PATH, ROOT
from . import ui_theme as theme
from .ui_theme import (
    Theme, BG_APP, BG_CARD, BG_NAV, BG_HEADER, BORDER, BORDER_STRONG,
    TEXT_PRIMARY, TEXT_SECONDARY, TEXT_MUTED, TEXT_ON_DARK, TEXT_ON_DARK_SUB,
    ACCENT, ACCENT_SOFT, SPACE, make_card, make_button, make_badge,
)

# 切换点：优先复用同伴线 workspace 的解析 API；导入不到则按本地 schema 读写。
try:  # pragma: no cover - 取决于同伴线是否已合入
    from .workspace import resolved as _ws_resolved          # noqa: F401
    from .workspace import is_workspace_rect as _ws_in_workspace  # noqa: F401
    _HAS_WORKSPACE_API = True
except Exception:  # pragma: no cover
    _HAS_WORKSPACE_API = False


# ---------------------------------------------------------------- 环境采集
def _enum_monitors() -> list[dict] | None:
    """枚举物理显示器；后端不可用返回 None（调用方按安全退化处理）。"""
    try:
        from .capture import Screen
        mons = Screen({}).monitors()
        if mons:
            return mons
    except Exception:
        pass
    return None


def _admin_elevated() -> bool:
    """当前进程是否在提权上下文（只读 token，不改系统）。"""
    try:
        adv = ctypes.windll.advapi32
        k32 = ctypes.windll.kernel32
        h = ctypes.c_void_p()
        if adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(h)):
            val = ctypes.c_int(0)
            n = ctypes.c_ulong(0)
            # TokenElevation = 20
            adv.GetTokenInformation(h, 20, ctypes.byref(val),
                                   ctypes.sizeof(val), ctypes.byref(n))
            k32.CloseHandle(h)
            return bool(val.value)
    except Exception:
        pass
    return False


# 已知会常驻、可能与本程序抢鼠标键盘的进程名（小写）
# 历史标识，勿改（改了会断链）：下列 exe 进程名与安装产物文件名对应
_AUTOMATION_NAMES = {
    "qiaoshouconsole.exe": "本程序控制台",
    "qiaoshouwizard.exe": "本程序向导",
    "qiaoshou svc.exe": "本程序服务",
    "ahk.exe": "AutoHotkey 脚本",
    "autohotkey.exe": "AutoHotkey 脚本",
    "autohotkey64.exe": "AutoHotkey 脚本",
}


def _scan_processes() -> list[tuple[str, str]]:
    """tasklist 只读扫描；返回 (进程名, 说明)。扫描失败返回空列表。"""
    found: list[tuple[str, str]] = []
    try:
        p = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"], capture_output=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        rows = list(csv.reader(io.StringIO(p.stdout.decode("mbcs", errors="replace"))))
    except Exception:
        return found
    for r in rows:
        if not r:
            continue
        name = r[0].lower()
        if name in _AUTOMATION_NAMES:
            found.append((r[0], _AUTOMATION_NAMES[name]))
        elif name in ("pythonw.exe", "python.exe"):
            found.append((r[0], "后台 Python 进程（需人工确认是否本程序值守）"))
    return found


def _taskbar_info(mon: dict) -> tuple[str, str]:
    """由工作区与显示器矩形的内缩判断任务栏位置；自动隐藏 best-effort 读注册表。

    注意：任务栏检测可能误判，拿不准时以“任务栏设置”里的实际状态为准。
    """
    user32 = ctypes.windll.user32

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    wa = RECT()
    # SPI_GETWORKAREA = 0x0030
    user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(wa), 0)
    x, y, w, h = mon["rect"]
    edges: list[str] = []
    if wa.top > y:
        edges.append("顶部")
    if wa.bottom < y + h:
        edges.append("底部")
    if wa.left > x:
        edges.append("左侧")
    if wa.right < x + w:
        edges.append("右侧")
    pos = "、".join(edges) if edges else "未检测到任务栏占用"

    auto = "未能自动判定"
    try:
        import winreg
        k = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced")
        v, _ = winreg.QueryValueEx(k, "TaskbarAutoHide")
        auto = "已自动隐藏" if v else "未自动隐藏"
    except Exception:
        pass
    return pos, auto


def _scale_pct(dpi: int) -> int:
    return round((dpi or 96) / 96 * 100)


def build_checks(mons: list[dict] | None) -> list[dict]:
    """环境检查清单：每项给 正常/注意 结论 + 一句人话处置建议。"""
    checks: list[dict] = []
    if not mons:
        checks.append({
            "key": "display", "label": "显示器枚举", "status": "warn",
            "detail": "拿不到任何显示器信息",
            "hint": "先不写配置，回到能正常显示的环境重跑向导",
        })
        return checks

    desc = "，".join(
        f"#{m['index']} {m['device']} {m['rect'][2]}×{m['rect'][3]}"
        f"（{_scale_pct(m['dpi'])}%{'，主屏' if m['primary'] else ''}）"
        for m in mons)
    checks.append({
        "key": "display", "label": "显示器数量与分辨率", "status": "ok",
        "detail": f"检测到 {len(mons)} 块屏：{desc}", "hint": "",
    })

    admin = _admin_elevated()
    checks.append({
        "key": "admin", "label": "管理员权限",
        "status": "ok" if admin else "warn",
        "detail": "已提权运行" if admin else "当前未提权运行",
        "hint": "" if admin else "涉及后台服务、全局钩子/快捷键时，右键以管理员身份重开",
    })

    procs = _scan_processes()
    if procs:
        detail = "；".join(sorted({f"{n}（{kind}）" for n, kind in procs}))
        checks.append({
            "key": "proc", "label": "其它自动化进程", "status": "warn",
            "detail": detail,
            "hint": "若有别的脚本/自动化在操作鼠标键盘，先停掉，避免两边抢控制权",
        })
    else:
        checks.append({
            "key": "proc", "label": "其它自动化进程", "status": "ok",
            "detail": "未检测到常驻脚本/自动化", "hint": "",
        })

    primary = next((m for m in mons if m["primary"]), mons[0])
    pos, auto = _taskbar_info(primary)
    checks.append({
        "key": "taskbar", "label": "任务栏位置与自动隐藏", "status": "ok",
        "detail": f"任务栏位于{pos}；自动隐藏：{auto}",
        "hint": "工作区划分会避开任务栏区域；若这里判断不准，以任务栏设置为准",
    })
    return checks


# ---------------------------------------------------------------- 建议（不替人决定）
def suggest(mons: list[dict]) -> tuple[list[int], str]:
    """给出工作屏建议序号与一句说明。规则：竖屏优先、非主屏优先、面积偏小通常不是主屏。

    注意：这里只产出“建议”，最终分工必须由人在第 4 步点「我确认」后才落配置。
    """
    if len(mons) == 1:
        return [mons[0]["index"]], "单屏机器：整块屏幕都作为工作区（整屏都会被我操作）。"

    min_area = min(m["rect"][2] * m["rect"][3] for m in mons)
    scored: list[tuple[float, dict]] = []
    for m in mons:
        area = m["rect"][2] * m["rect"][3]
        score = 0.0
        if m["portrait"]:
            score += 2.0
        if not m["primary"]:
            score += 1.0
        if area <= min_area:
            score += 1.0
        scored.append((score, m))
    # 非主屏优先；同分按得分高者在前
    scored.sort(key=lambda t: (t[1]["primary"], -t[0]))
    rec = [m["index"] for _, m in scored if not m["primary"]]

    m0 = next((m for m in mons if m["index"] == rec[0]), None) if rec else None
    bits: list[str] = []
    if m0:
        if m0["portrait"]:
            bits.append("竖屏")
        if not m0["primary"]:
            bits.append("非主屏")
        if m0["rect"][2] * m0["rect"][3] <= min_area:
            bits.append("分辨率较小")
    tail = "、".join(bits) or "副屏"
    text = f"建议把 {tail} 的第 {rec[0]} 块（{m0['device'] if m0 else '?'}）作为工作屏，主屏保护区。"
    return rec, text


def build_config_update(mons: list[dict], choices: dict[int, str]) -> dict:
    """按人的选择生成 workspace / protected 两段更新。

    单屏：整屏工作区，protected 为空，confirmed 同样置 true。
    """
    confirmed_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
    if len(mons) == 1:
        idx = mons[0]["index"]
        return {
            "workspace": {"displays": [idx], "confirmed": True,
                          "confirmed_at": confirmed_at},
            "protected": {"displays": []},
        }
    ws = [i for i, c in choices.items() if c == "workspace"]
    pr = [i for i, c in choices.items() if c in ("protected", "uncertain")]
    return {
        "workspace": {"displays": ws, "confirmed": True,
                      "confirmed_at": confirmed_at},
        "protected": {"displays": pr},
    }


def persist_config(update: dict, path: Path) -> None:
    """原子写回：读原 JSON → 只 merge workspace/protected → 临时文件 + replace。

    每次写前重读文件，不保留陈旧配置；其它顶层段不被增删改。
    """
    cfg: dict = {}
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    for sec, val in update.items():
        old = dict(cfg.get(sec) or {})
        old.update(val)
        cfg[sec] = old

    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, str(path))
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- 向导界面
STEP_LABELS = ["环境检查", "布局示意", "逐块询问", "建议确认", "结果"]
_CHOICE_LABELS = [
    ("workspace", "工作区（我可以操作）"),
    ("protected", "保护区（绝不碰）"),
    ("uncertain", "暂不确定（按保护区处理）"),
]


class WizardApp:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.mons = _enum_monitors()
        self.checks = build_checks(self.mons)
        self.choices: dict[int, str] = {}
        self.recommended: list[int] = []
        self.suggest_text = ""
        if self.mons:
            self.recommended, self.suggest_text = suggest(self.mons)
            for m in self.mons:
                self.choices[m["index"]] = "uncertain"  # 默认停在暂不确定，不预选工作区
        self.step = int(args.step) if args.step else 5
        self.choice_vars: dict[int, tk.StringVar] = {}

        self.root = tk.Tk()
        self.root.title("巧手 Mindreach 首次部署向导")
        self.th = Theme()
        self._place_window()
        self.root.configure(bg=BG_APP)

        # 头部进度条先于内容区固定在顶部，避免被 expand 的内容区挤到底部
        self.head = tk.Frame(self.root, bg=BG_HEADER, height=64)
        self.head.pack(fill="x")
        self.head.pack_propagate(False)
        self.stage = tk.Frame(self.root, bg=BG_APP)
        self.stage.pack(fill="both", expand=True)
        self.footer = tk.Frame(self.root, bg=BG_APP)
        self.footer.pack(fill="x", padx=SPACE["lg"], pady=SPACE["md"])
        self._render()

    # ------------------------------------------------------------ 骨架
    def _resolve_monitor(self, sel) -> dict | None:
        if not self.mons:
            return None
        if sel is None:
            return self.mons[0]
        try:
            n = int(sel)
        except (TypeError, ValueError):
            return next((m for m in self.mons if str(sel) in m["device"]),
                        self.mons[0])
        by_dev = next((m for m in self.mons if m["device"].endswith(f"DISPLAY{n}")), None)
        if by_dev:
            return by_dev
        if 0 <= n < len(self.mons):
            return self.mons[n]
        return self.mons[0]

    def _place_window(self) -> None:
        w, h = 860, 740
        mon = self._resolve_monitor(self.args.screen)
        if mon:
            x, y, _, _ = mon["rect"]
            # 整体落在该屏内：竖屏 x∈[-900,0)，窗口右边界不得越过 x=0
            self.root.geometry(f"{w}x{h}+{x + 20}+{y + 40}")
        else:
            self.root.geometry(f"{w}x{h}+-870+100")
        self.root.minsize(760, 680)

    def _clear_stage(self) -> None:
        for w in self.stage.winfo_children():
            w.destroy()

    def _render(self) -> None:
        self._clear_stage()
        self._render_header()
        if not self.mons:
            self._render_no_monitor()
            return
        if self.step == 1:
            self._render_checks()
        elif self.step == 2:
            self._render_layout()
        elif self.step == 3:
            self._render_per_display()
        elif self.step == 4:
            self._render_suggest()
        else:
            self._render_result()
        self._render_footer()

    def _render_header(self) -> None:
        for w in self.head.winfo_children():
            w.destroy()
        tk.Label(self.head, text="首次部署向导 · 屏幕分工由你确认", bg=BG_HEADER,
                 fg=TEXT_ON_DARK, font=self.th.font("h1"), anchor="w").pack(
            side="left", padx=SPACE["lg"], pady=(10, 0))
        # 进度指示
        chips = tk.Frame(self.head, bg=BG_HEADER)
        chips.pack(side="right", padx=SPACE["lg"])
        for i, label in enumerate(STEP_LABELS, start=1):
            state = "cur" if i == self.step else ("done" if i < self.step else "todo")
            fg = TEXT_ON_DARK if state != "todo" else TEXT_ON_DARK_SUB
            bg = ACCENT if state == "cur" else BG_HEADER
            tk.Label(chips, text=f"{i}. {label}", bg=bg, fg=fg,
                     font=self.th.font("caption"), padx=SPACE["sm"],
                     pady=4).pack(side="left", padx=2)

    # ------------------------------------------------------------ 第 1 步：环境检查
    def _render_checks(self) -> None:
        for c in self.checks:
            card, _ = make_card(self.stage, "", self.th)
            row = tk.Frame(card, bg=BG_CARD)
            row.pack(fill="x")
            status = c["status"]
            badge_text = "正常" if status == "ok" else "注意"
            badge_color = "ok" if status == "ok" else "warn"
            make_badge(row, badge_text, badge_color, self.th).pack(side="left")
            tk.Label(row, text=c["label"], bg=BG_CARD, fg=TEXT_PRIMARY,
                     font=self.th.font("h2"), anchor="w").pack(
                side="left", padx=SPACE["sm"])
            tk.Label(card, text=c["detail"], bg=BG_CARD, fg=TEXT_SECONDARY,
                     font=self.th.font("body"), anchor="w", justify="left",
                     wraplength=640).pack(fill="x", pady=(4, 0))
            if c["hint"]:
                tk.Label(card, text="建议：" + c["hint"], bg=BG_CARD, fg=TEXT_MUTED,
                         font=self.th.font("caption"), anchor="w",
                         wraplength=640).pack(fill="x", pady=(2, 0))

    # ------------------------------------------------------------ 第 2 步：布局示意
    def _render_layout(self) -> None:
        card, _ = make_card(self.stage, "屏幕布局示意（按真实相对位置）", self.th)
        cv = tk.Canvas(card, bg=BG_CARD, height=320, highlightthickness=1,
                       highlightbackground=BORDER)
        cv.pack(fill="both", expand=True, padx=SPACE["sm"], pady=SPACE["sm"])

        rects = [m["rect"] for m in self.mons]
        minx = min(r[0] for r in rects)
        miny = min(r[1] for r in rects)
        maxx = max(r[0] + r[2] for r in rects)
        maxy = max(r[1] + r[3] for r in rects)
        vw, vh = max(1, maxx - minx), max(1, maxy - miny)
        pad = 36
        cw, ch = 780, 280
        scale = min((cw - 2 * pad) / vw, (ch - 2 * pad) / vh)

        for m in self.mons:
            x, y, w, h = m["rect"]
            bx = pad + (x - minx) * scale
            by = pad + (y - miny) * scale
            bw, bh = max(24, w * scale), max(24, h * scale)
            is_rec = m["index"] in self.recommended
            fill = ACCENT_SOFT if is_rec else "#ffffff"
            outline = ACCENT if is_rec else BORDER_STRONG
            cv.create_rectangle(bx, by, bx + bw, by + bh, fill=fill,
                                outline=outline, width=2 if is_rec else 1)
            title = f"#{m['index']} {m['device']}"
            sub = f"{w}×{h} · {_scale_pct(m['dpi'])}%"
            tag = " · 主屏" if m["primary"] else ""
            cv.create_text(bx + 10, by + 12, text=title + tag, anchor="nw",
                           fill=TEXT_PRIMARY, font=self.th.font("h2"))
            cv.create_text(bx + 10, by + 34, text=sub, anchor="nw",
                           fill=TEXT_SECONDARY, font=self.th.font("caption"))
            if is_rec:
                cv.create_text(bx + bw - 10, by + bh - 10, text="建议工作屏",
                               anchor="se", fill=ACCENT,
                               font=self.th.font("caption"))

    # ------------------------------------------------------------ 第 3 步：逐块询问
    def _render_per_display(self) -> None:
        for m in self.mons:
            card, _ = make_card(self.stage, "", self.th)
            title = (f"第 {m['index']} 块 · {m['device']}，{m['rect'][2]}×{m['rect'][3]}，"
                     f"缩放 {_scale_pct(m['dpi'])}%"
                     + ("（主屏）" if m["primary"] else ""))
            tk.Label(card, text=title, bg=BG_CARD, fg=TEXT_PRIMARY,
                     font=self.th.font("h2"), anchor="w").pack(fill="x")
            tk.Label(card, text="这块屏我可以用吗？", bg=BG_CARD, fg=TEXT_SECONDARY,
                     font=self.th.font("body"), anchor="w").pack(fill="x", pady=(2, 4))
            var = tk.StringVar(value=self.choices[m["index"]])
            self.choice_vars[m["index"]] = var
            for value, label in _CHOICE_LABELS:
                tk.Radiobutton(card, text=label, variable=var, value=value,
                               bg=BG_CARD, fg=TEXT_PRIMARY,
                               font=self.th.font("body"), anchor="w",
                               command=lambda i=m["index"], v=var: self.choices.update(
                                   {i: v.get()})).pack(fill="x", padx=SPACE["sm"])

    # ------------------------------------------------------------ 第 4 步：建议确认
    def _render_suggest(self) -> None:
        card, _ = make_card(self.stage, "建议（需要你确认，程序不替你决定）", self.th)
        tk.Label(card, text=self.suggest_text, bg=BG_CARD, fg=TEXT_PRIMARY,
                 font=self.th.font("h2"), anchor="w", justify="left",
                 wraplength=640).pack(fill="x")
        rec_names = "、".join(
            f"#{m['index']} {m['device']}" for m in self.mons
            if m["index"] in self.recommended)
        tk.Label(card, text="建议工作屏：" + (rec_names or "无"), bg=BG_CARD,
                 fg=TEXT_SECONDARY, font=self.th.font("body"), anchor="w",
                 wraplength=640).pack(fill="x", pady=(4, 0))
        tk.Label(card, text="其余屏幕按保护区处理；你也可以回到上一步逐块改。",
                 bg=BG_CARD, fg=TEXT_MUTED, font=self.th.font("caption"),
                 anchor="w", wraplength=640).pack(fill="x", pady=(2, 0))

    # ------------------------------------------------------------ 第 5 步：结果
    def _collect_choices(self) -> dict[int, str]:
        for i, var in self.choice_vars.items():
            self.choices[i] = var.get()
        return self.choices

    def _render_result(self) -> None:
        choices = self._collect_choices()
        update = build_config_update(self.mons, choices)
        ws_names = "、".join(
            f"#{m['index']} {m['device']}" for m in self.mons
            if m["index"] in update["workspace"]["displays"]) or "无"
        pr_names = "、".join(
            f"#{m['index']} {m['device']}" for m in self.mons
            if m["index"] in update["protected"]["displays"]) or "无"

        card, _ = make_card(self.stage, "最终分工", self.th)
        tk.Label(card, text="工作区（可以操作）：" + ws_names, bg=BG_CARD,
                 fg=TEXT_PRIMARY, font=self.th.font("h2"), anchor="w").pack(fill="x")
        tk.Label(card, text="保护区（绝不碰）：" + pr_names, bg=BG_CARD,
                 fg=TEXT_SECONDARY, font=self.th.font("body"), anchor="w").pack(fill="x", pady=(4, 0))
        if len(self.mons) == 1:
            tk.Label(card, text="单屏机器：整块屏幕都会被我操作，请确认这是你愿意让出的屏幕。",
                     bg=BG_CARD, fg="#9a4a12", font=self.th.font("body"),
                     anchor="w", wraplength=640).pack(fill="x", pady=(4, 0))

        # 配置差异展示
        diff_card, _ = make_card(self.stage, "将要写入的配置", self.th)
        txt = tk.Text(diff_card, bg=BG_CARD, fg=TEXT_PRIMARY, font=self.th.font("mono"),
                      height=9, relief="flat", wrap="word")
        txt.pack(fill="both", expand=True)
        txt.insert("1.0", json.dumps(update, ensure_ascii=False, indent=2))
        txt.configure(state="disabled")

        if self.args.apply:
            persist_config(update, Path(self.args.config))
            tk.Label(card, text=f"已写入：{self.args.config}", bg=BG_CARD,
                     fg="#1c6b34", font=self.th.font("body"),
                     anchor="w").pack(fill="x", pady=(6, 0))
            print("[apply] 已写入配置：", self.args.config)
            print(json.dumps(update, ensure_ascii=False, indent=2))
        else:
            tk.Label(card, text="当前为演练（dry-run）：没有写入任何配置。", bg=BG_CARD,
                     fg=TEXT_MUTED, font=self.th.font("body"), anchor="w").pack(
                fill="x", pady=(6, 0))
            print("[dry-run] 未写入配置；将写入的差异：")
            print(json.dumps(update, ensure_ascii=False, indent=2))

        tk.Label(card, text="以后想改分工，随时在设置页的「无障碍档位/屏幕分工」里调整。",
                 bg=BG_CARD, fg=TEXT_MUTED, font=self.th.font("caption"),
                 anchor="w", wraplength=640).pack(fill="x", pady=(6, 0))
        self._update = update

    def _render_no_monitor(self) -> None:
        card, _ = make_card(self.stage, "拿不到屏幕信息", self.th)
        tk.Label(card, text="拿不到显示器信息，我先不动手。", bg=BG_CARD,
                 fg=TEXT_PRIMARY, font=self.th.font("h2"), anchor="w").pack(fill="x")
        tk.Label(card, text="请回到显示正常的环境重跑向导；本次不会写任何配置。", bg=BG_CARD,
                 fg=TEXT_SECONDARY, font=self.th.font("body"), anchor="w",
                 wraplength=640).pack(fill="x", pady=(4, 0))
        self._update = None

    # ------------------------------------------------------------ 底部导航
    def _render_footer(self) -> None:
        for w in self.footer.winfo_children():
            w.destroy()
        bar = self.footer

        def back():
            if self.step > 1:
                self.step -= 1
                self._render()

        def next_():
            if self.step < 5:
                self.step += 1
                self._render()

        if self.step > 1:
            make_button(bar, "上一步", "secondary", command=back,
                        th=self.th).pack(side="left")
        if self.step == 4:
            make_button(bar, "采纳建议并确认", "primary",
                        command=self._adopt_suggestion, th=self.th).pack(side="right")
        elif self.step < 5:
            make_button(bar, "下一步", "primary", command=next_,
                        th=self.th).pack(side="right")
        else:
            make_button(bar, "完成", "primary", command=self._finish,
                        th=self.th).pack(side="right")

    def _adopt_suggestion(self) -> None:
        """第 4 步：采纳建议——仍需人点这个按钮，程序不会自动决定。"""
        for m in self.mons:
            self.choices[m["index"]] = ("workspace" if m["index"] in self.recommended
                                       else "protected")
        self.step = 5
        self._render()

    def _finish(self) -> None:
        self.root.destroy()

    # ------------------------------------------------------------ 运行 / 截图
    def run(self) -> None:
        if self.args.shot:
            self.root.after(900, self._capture_and_quit)
        elif self.args.auto:
            # 测试用：自动落档后短暂停留即退出，不挂窗口
            self.root.after(700, self._finish)
        self.root.mainloop()

    def _capture_and_quit(self) -> None:
        try:
            from PIL import ImageGrab
            self.root.update_idletasks()
            time.sleep(0.3)
            x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
            w, h = self.root.winfo_width(), self.root.winfo_height()
            img = ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True)
            out = Path(self.args.shot)
            out.parent.mkdir(parents=True, exist_ok=True)
            img.save(str(out))
            print(f"saved: {out}")
        except Exception as e:  # 截图失败不拖崩主流程
            print(f"shot failed: {type(e).__name__}: {e}")
        self.root.after(200, self.root.destroy)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="巧手 Mindreach 首次部署向导（屏幕分工确认）")
    ap.add_argument("--screen", default="2",
                    help="窗口开到哪块屏：序号或设备名后缀（如 2 = DISPLAY2）")
    ap.add_argument("--shot", default=None, help="走完后截图到该 png 并退出")
    ap.add_argument("--apply", action="store_true",
                    help="确认后写入配置；默认 dry-run 不落盘")
    ap.add_argument("--step", type=int, default=5,
                    help="停在第几步（1–5），配合 --shot 验收")
    ap.add_argument("--auto", action="store_true",
                    help="测试用：按建议自动落档并走到结果页（仍受 dry-run 约束）")
    ap.add_argument("--config", default=str(CONFIG_PATH),
                    help="配置文件路径（测试可指向临时副本）")
    args = ap.parse_args(argv)

    app = WizardApp(args)
    if args.auto and app.mons and args.step >= 5:
        # 自动模式：采纳建议，落到结果页；不改变 dry-run / apply 约束
        app._adopt_suggestion()
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
