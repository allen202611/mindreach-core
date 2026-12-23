# -*- coding: utf-8 -*-
"""无障碍设置：大字、高对比、每步播报、焦点跟随；Win11 系统状态只读探测；预设入口。

为什么要单独一份：
  无障碍不是"顺手加两个开关"，它有三条硬要求：
    1) 每步都要说（播报），不能只在最后报一句"完成"；
    2) 做错了能撤回（撤销台账在 hygiene.undo，这里只管"说"和"看得见"）；
    3) 界面本身要能被低视力用户用：字号放大、对比度拉高、焦点跟着走。
  这些开关必须能**从微信里改**——不然眼睛看不清屏幕的人根本点不到设置窗口。

Win11 适配口径（只读系统状态，不改系统设置）：
  * 高对比：SPI_GETHIGHCONTRAST 读系统高对比开关与方案名；主题切换后下次调用重取；
  * 文本缩放：系统 DPI 只读上报，巧手不写系统 DPI / 缩放；
  * 减少动画：SPI_GETCLIENTAREAANIMATION 只读上报；应用内动画按预设 reduce_animation 收；
  * 焦点环加粗 + 当前焦点行整行高亮只作用巧手自身界面；
  * Tab 序与 AccessKey 通路由动作层 Focus() + 加速键退路保证；重复播报由播报层去重。
"""
from __future__ import annotations

import ctypes
import json
from ctypes import wintypes
from pathlib import Path

from .util import CONFIG_PATH, load_config
from . import a11y_preset

DEFAULTS = {"large_font": False, "high_contrast": False,
            "step_announce": True, "focus_follow": True,
            "scale": 1.0}


def current() -> dict:
    d = dict(DEFAULTS)
    d.update(((load_config().get("ui") or {}).get("accessibility") or {}))
    if d.get("large_font") and float(d.get("scale") or 1.0) < 1.25:
        d["scale"] = 1.35
    return d


def _write(patch: dict) -> dict:
    p = Path(CONFIG_PATH)
    try:
        cfg = json.loads(p.read_text(encoding="utf-8-sig")) if p.exists() else {}
    except Exception:
        cfg = {}
    ui = cfg.setdefault("ui", {})
    acc = ui.setdefault("accessibility", {})
    acc.update(patch)
    p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return current()


def set_flag(name: str, on: bool) -> dict:
    m = {"large_font": "large_font", "大字": "large_font", "大字模式": "large_font",
         "high_contrast": "high_contrast", "高对比": "high_contrast",
         "step_announce": "step_announce", "播报": "step_announce",
         "focus_follow": "focus_follow", "焦点跟随": "focus_follow"}
    k = m.get(str(name))
    if not k:
        return {"ok": False, "code": "BAD_ARG", "msg": f"没有这个开关：{name}"}
    patch = {k: bool(on)}
    if k == "large_font":
        patch["scale"] = 1.35 if on else 1.0
    return {"ok": True, **{"changed": k, "on": bool(on)}, "now": _write(patch)}


# ---------------------------------------------------------------------------
# Win11 系统状态（只读；绝不写系统光标 / DPI / 主题 / 缩放）
# ---------------------------------------------------------------------------

class _HIGHCONTRASTW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwFlags", wintypes.DWORD),
                ("lpszDefaultScheme", wintypes.LPWSTR)]


def high_contrast_state() -> dict:
    """读系统高对比状态；失败回落 unknown，不抛穿。"""
    try:
        hc = _HIGHCONTRASTW()
        hc.cbSize = ctypes.sizeof(_HIGHCONTRASTW)
        SPI_GETHIGHCONTRAST = 0x0042
        ok = ctypes.windll.user32.SystemParametersInfoW(
            SPI_GETHIGHCONTRAST, ctypes.sizeof(hc), ctypes.byref(hc), 0)
        if not ok:
            return {"on": None, "scheme": None, "source": "unknown"}
        return {"on": bool(hc.dwFlags & 0x1), "scheme": hc.lpszDefaultScheme or "",
                "source": "system"}
    except Exception:  # noqa: BLE001
        return {"on": None, "scheme": None, "source": "unavailable"}


def system_dpi() -> dict:
    """读系统 DPI（只读）；换算百分比供界面参考，不写系统缩放。"""
    try:
        dpi = 96
        try:
            dpi = int(ctypes.windll.user32.GetDpiForSystem())
        except Exception:  # noqa: BLE001
            dc = ctypes.windll.user32.GetDC(0)
            dpi = int(ctypes.windll.user32.GetDeviceCaps(dc, 88))  # LOGPIXELSX
            ctypes.windll.user32.ReleaseDC(0, dc)
        return {"dpi": dpi, "scale_pct": round(dpi / 96 * 100), "source": "system"}
    except Exception:  # noqa: BLE001
        return {"dpi": 96, "scale_pct": 100, "source": "unavailable"}


def reduce_animation() -> dict:
    """读系统「减少动画」开关（SPI_GETCLIENTAREAANIMATION）。"""
    try:
        SPI_GETCLIENTAREAANIMATION = 0x1042
        val = wintypes.BOOL()
        ok = ctypes.windll.user32.SystemParametersInfoW(
            SPI_GETCLIENTAREAANIMATION, 0, ctypes.byref(val), 0)
        if not ok:
            return {"on": None, "source": "unknown"}
        return {"on": not bool(val.value), "source": "system"}
    except Exception:  # noqa: BLE001
        return {"on": None, "source": "unavailable"}


def win11_state() -> dict:
    """汇总 Win11 无障碍相关系统状态（只读快照）。

    主题 / 高对比切换后，下次调用重新读取；不在此订阅系统主题变更事件。
    """
    return {
        "high_contrast": high_contrast_state(),
        "system_dpi": system_dpi(),
        "reduce_animation": reduce_animation(),
        "system_touch_guard": {
            "cursor": "未读取/未修改：系统光标不在本模块管辖",
            "dpi": "只读上报，不写系统缩放",
            "theme": "只读上报，不改系统主题",
        },
    }


# ---------------------------------------------------------------------------
# 无障碍预设（plan 层；落盘由总控入口统一执行，本模块不直接写 config.json）
# ---------------------------------------------------------------------------

def preset_segment() -> dict:
    """读当前 ui.a11y_preset 段并归一化（幂等 config_init）。"""
    cfg = load_config()
    seg = (cfg.get("ui") or {}).get("a11y_preset")
    return a11y_preset.config_init(seg)


def preset_list() -> list[dict]:
    return a11y_preset.list_presets()


def preset_plan_apply(name: str) -> dict:
    """计算应用预设的补丁（不落盘）。"""
    return a11y_preset.plan_apply(name, preset_segment())


def preset_plan_rollback() -> dict:
    """计算回滚补丁（不落盘）。"""
    return a11y_preset.plan_rollback(preset_segment())


def apply_tk(root) -> dict:
    """把配置应用到 Tk 窗口：缩放、配色、字体。失败不抛（界面不能因为美化崩掉）。"""
    a = current()
    out = {"applied": {}, "scale": a.get("scale")}
    try:
        import tkinter as tk
        from tkinter import ttk
        sc = float(a.get("scale") or 1.0)
        try:
            root.tk.call("tk", "scaling", sc * root.tk.call("tk", "scaling"))
            out["applied"]["scaling"] = sc
        except Exception:
            pass
        cols = {"bg": "#F5F6F8", "fg": "#1A1A1A", "card": "#FFFFFF"}
        if a.get("high_contrast"):
            cols = {"bg": "#000000", "fg": "#FFFFFF", "card": "#111111"}
        try:
            root.configure(bg=cols["bg"])
        except Exception:
            pass
        st = ttk.Style(root)
        for name in ("TFrame", "TLabelframe", "TLabel", "TCheckbutton", "TButton"):
            try:
                st.configure(name, background=cols["bg"], foreground=cols["fg"])
            except Exception:
                continue
        out["applied"]["colors"] = cols
        out["applied"]["font"] = ("Microsoft YaHei UI", 14 if a.get("large_font") else 10)
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def _cli_opts(argv: list[str]) -> dict:
    """解析 --key value 形式的诊断参数；子命令本身不算参数。"""
    out: dict[str, str | None] = {}
    i = 1
    while i < len(argv):
        a = argv[i]
        if a.startswith("--"):
            out[a[2:]] = argv[i + 1] if i + 1 < len(argv) else None
            i += 2
        else:
            i += 1
    return out


def cli(argv: list[str] | None = None) -> dict:
    from .util import envelope
    argv = list(argv or [])
    if not argv or argv[0] in ("status", "show"):
        return envelope("a11y.status", current())

    # 诊断子命令：matrix / patterns / probe / win11 / preset（只读或 plan）
    if argv[0] == "matrix":
        from . import a11y_matrix
        return envelope("a11y.matrix", a11y_matrix.summary())
    if argv[0] == "events":
        from . import a11y_events
        return envelope("a11y.events", a11y_events.status())
    if argv[0] == "win11":
        return envelope("a11y.win11", win11_state())
    if argv[0] == "preset":
        dry_run = "--dry-run" in argv[1:]
        rest = [a for a in argv[1:] if a != "--dry-run"]
        sub = rest[0] if rest else "list"
        if sub == "list":
            return envelope("a11y.preset", {"presets": preset_list(),
                                             "active": preset_segment()})
        if sub == "apply" and len(rest) > 1:
            if dry_run:
                plan = preset_plan_apply(rest[1])
                return envelope("a11y.preset.apply", plan, ok=plan["ok"],
                                code=None if plan["ok"] else plan["code"],
                                msg=plan.get("msg"))
            r = a11y_preset.commit(name=rest[1])
            return envelope("a11y.preset.apply", r, ok=bool(r.get("ok")),
                            code=None if r.get("ok") else r.get("code"),
                            msg=r.get("msg"))
        if sub == "rollback":
            if dry_run:
                plan = preset_plan_rollback()
                return envelope("a11y.preset.rollback", plan, ok=plan["ok"])
            r = a11y_preset.commit(rollback=True)
            return envelope("a11y.preset.rollback", r, ok=bool(r.get("ok")),
                            code=None if r.get("ok") else r.get("code"),
                            msg=r.get("msg"))
        return envelope("a11y.preset", ok=False, code="BAD_ARG",
                        msg="用法: preset list | apply <档名> | rollback [--dry-run]")
    if argv[0] in ("patterns", "probe"):
        from . import a11y_action
        opts = _cli_opts(argv)
        hwnd = int(opts.get("hwnd") or 0)
        if not hwnd:
            return envelope("a11y.probe", ok=False, code="NO_HWND",
                            msg="需要 --hwnd N")
        r = a11y_action.probe(hwnd, {"aid": opts.get("aid"),
                                     "name": opts.get("name"),
                                     "path": opts.get("path")})
        return envelope("a11y.probe", r.get("data"), ok=bool(r.get("ok")),
                        code=(r.get("error") or {}).get("code"),
                        msg=(r.get("error") or {}).get("msg"))

    name = argv[0]
    on = True
    if len(argv) > 1:
        on = argv[1].lower() in ("on", "1", "true", "开")
    r = set_flag(name, on)
    return envelope("a11y.set", r, ok=bool(r.get("ok")), code=r.get("code"),
                    msg=r.get("msg"))
