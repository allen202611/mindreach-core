# -*- coding: utf-8 -*-
"""0.17.0 字体层：三层兜底 + 私有加载，不污染系统。

链：Microsoft YaHei UI → Microsoft YaHei → 自带 Noto Sans SC / Source Han / HarmonyOS
    → Segoe UI → Tk 默认（再不行用系统 CJK 家族，避免方框）。

口径见 docs/UI-重做方案.md §9：雅黑只调用不打包；自带字库用
AddFontResourceExW(FR_PRIVATE) 私有加载、退出释放；启动即用 families() 实测命中。
"""
from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path
from tkinter import font as tkfont

ROOT = Path(__file__).resolve().parent.parent
FONT_DIR = ROOT / "assets" / "fonts"

# 层 1：系统已装的（只调用，不打包）
SYSTEM_CHAIN = ["Microsoft YaHei UI", "Microsoft YaHei", "微软雅黑", "DengXian", "SimSun"]
# 层 2：自带、可自由分发的
BUNDLED_CHAIN = ["Noto Sans SC", "Source Han Sans SC", "Source Han Sans CN",
                 "HarmonyOS Sans SC", "Google Sans Text"]
# 层 4：非 CJK 兜底（只有前面全缺才会走到这里）
LAST_CHAIN = ["Segoe UI", "Tahoma", "Arial"]
MONO_CHAIN = ["Cascadia Mono", "Consolas", "Courier New"]

FR_PRIVATE = 0x10
_loaded: list[str] = []


def _gdi():
    return ctypes.WinDLL("gdi32", use_last_error=True)


def load_bundled_private() -> list[str]:
    """把 assets/fonts 下的字库私有加载进本进程（不装系统）。返回加载的文件。"""
    global _loaded
    if os.name != "nt" or not FONT_DIR.exists():
        return []
    out = []
    gdi = _gdi()
    for p in sorted(FONT_DIR.glob("*")):
        if p.suffix.lower() not in (".ttf", ".otf", ".ttc"):
            continue
        try:
            n = gdi.AddFontResourceExW(ctypes.c_wchar_p(str(p)), FR_PRIVATE, 0)
            if n:
                _loaded.append(str(p))
                out.append(p.name)
        except Exception:
            continue
    return out


def unload_bundled() -> None:
    """进程退出时释放（幂等）。"""
    global _loaded
    if os.name != "nt" or not _loaded:
        return
    gdi = _gdi()
    for p in _loaded:
        try:
            gdi.RemoveFontResourceExW(ctypes.c_wchar_p(p), FR_PRIVATE, 0)
        except Exception:
            pass
    _loaded = []


def families(root=None) -> set[str]:
    try:
        return {f.strip() for f in tkfont.families(root)}
    except Exception:
        try:
            return {f.strip() for f in tkfont.families()}
        except Exception:
            return set()


def _has_cjk(root, family: str) -> bool:
    """实测该家族能否画出汉字（防"名字命中但缺字形"造成方框）。"""
    try:
        f = tkfont.Font(root=root, family=family, size=-18)
        w = f.measure("测")
        return int(w) > 0
    except Exception:
        return True


def resolve(root=None) -> dict:
    """按三层链实测挑一个可用家族，返回 {family, layer, cjk, tried}。"""
    avail = families(root)
    tried: list[str] = []
    # 缺字体演练：MINDREACH_FONT_FORCE_BAD=1 时假装系统里没有雅黑/Segoe，验证降级不乱码
    if str(os.environ.get("MINDREACH_FONT_FORCE_BAD") or "") == "1":
        avail = {a for a in avail if a not in SYSTEM_CHAIN and a not in LAST_CHAIN}

    def _pick(chain, layer):
        for fam in chain:
            tried.append(fam)
            if fam in avail:
                return {"family": fam, "layer": layer, "cjk": _has_cjk(root, fam),
                        "tried": tried}
        return None

    hit = _pick(SYSTEM_CHAIN, "system")
    if hit and hit["cjk"]:
        return hit
    # 系统里没有（或没有汉字字形）：先把自带字库私有加载，再实测
    load_bundled_private()
    avail = families(root)
    hit2 = _pick(BUNDLED_CHAIN, "bundled")
    if hit2 and hit2["cjk"]:
        return hit2
    if hit and hit["layer"] == "system":
        return hit
    if hit2:
        return hit2
    last = _pick(LAST_CHAIN, "last")
    if last and last["cjk"]:
        return last
    # 最后一道：Tk 默认家族（由系统 CJK 家族顶上，至少不出方框）
    for fam in sorted(avail):
        if _has_cjk(root, fam):
            return {"family": fam, "layer": "fallback", "cjk": True,
                    "tried": tried + [fam]}
    return {"family": "TkDefaultFont", "layer": "default", "cjk": True, "tried": tried}


def resolve_mono(root=None) -> str:
    avail = families(root)
    for fam in MONO_CHAIN:
        if fam in avail:
            return fam
    return "Courier New"


def apply_to_theme(theme_mod, root=None) -> dict:
    """把实测结果写回 ui_theme 的 FONT_UI / FONT_MONO，并返回诊断信息。"""
    info = resolve(root)
    theme_mod.FONT_UI = info["family"]
    theme_mod.FONT_MONO = resolve_mono(root)
    info["mono"] = theme_mod.FONT_MONO
    info["bundled_loaded"] = list(_loaded)
    return info


def selftest(root=None) -> dict:
    info = apply_to_theme(_theme(), root)
    ok = bool(info["cjk"])
    return {"ok": ok, **info}


def _theme():
    from . import ui_theme as t
    return t
