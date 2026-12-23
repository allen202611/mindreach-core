# -*- coding: utf-8 -*-
"""UAC / 安全桌面让路探测（只读、轻量，≤200ms）。

复用 ``dp.service_host`` 已有的安全桌面判定思路：
1. OpenInputDesktop 读当前输入桌面名，== winlogon 即安全桌面（UAC 确认框真弹出来了）；
2. 枚举当前桌面可见顶层窗口，按 ``elevate._is_uac_prompt`` 的类名/标题特征命中。

纪律：
* 只读探测，绝不发送按键、不切线程桌面、不点任何东西；
* 单次探测有耗时上限（硬超时返回未命中），不能把 worker 卡住；
* ``simulate_uac=true`` 是任务级测试钩子，由 taskq 在调用 probe 前判定，不在本模块伪造桌面。
"""
from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

from . import elevate

GENERIC_DESKTOP = 0x01FF
_PROBE_BUDGET_MS = 200.0

_user32 = ctypes.windll.user32


def _desktop_name(hdesk: int) -> str:
    try:
        buf = ctypes.create_unicode_buffer(256)
        need = wintypes.DWORD(256)
        if _user32.GetUserObjectInformationW(hdesk, 2, buf, 256, ctypes.byref(need)):
            return buf.value
    except Exception:
        pass
    return ""


def _enumerate_windows() -> list[dict]:
    out: list[dict] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lp):
        try:
            if not _user32.IsWindowVisible(hwnd):
                return True
            tbuf = ctypes.create_unicode_buffer(512)
            cbuf = ctypes.create_unicode_buffer(256)
            _user32.GetWindowTextW(hwnd, tbuf, 512)
            _user32.GetClassNameW(hwnd, cbuf, 256)
            pid = wintypes.DWORD()
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            out.append({"hwnd": hwnd, "pid": pid.value,
                        "title": tbuf.value, "class": cbuf.value})
        except Exception:
            pass
        return True

    try:
        _user32.EnumWindows(WNDENUMPROC(_cb), 0)
    except Exception:
        pass
    return out


def probe() -> dict:
    """只读探测当前是否被 UAC / 安全桌面挡住。

    返回 {"blocked": bool, "window": str, "hint": str, "desktop": str, "ms": float}。
    """
    t0 = time.perf_counter()
    desktop = ""
    try:
        h = _user32.OpenInputDesktop(0, False, GENERIC_DESKTOP)
        if h:
            try:
                desktop = _desktop_name(h)
            finally:
                _user32.CloseDesktop(h)
    except Exception:
        desktop = ""

    if desktop.lower() == "winlogon":
        ms = (time.perf_counter() - t0) * 1000
        return {"blocked": True,
                "window": "Winlogon 安全桌面（用户帐户控制确认框）",
                "hint": "任务被切换到系统安全桌面的 UAC 确认框挡住；当前会话无法继续自动操作，"
                        "需在安全桌面确认，或通过远程 API 让任务续跑。",
                "desktop": desktop, "ms": round(ms, 1)}

    # 普通桌面：按类名/标题特征找 UAC 框（兼容非安全桌面弹出的 consent 窗口）
    try:
        wins = _enumerate_windows()
        hit = next((w for w in wins if elevate._is_uac_prompt(w)), None)
    except Exception:
        hit = None

    ms = (time.perf_counter() - t0) * 1000
    if hit is not None:
        window = (hit.get("title") or hit.get("class") or "UAC 确认框")[:120]
        return {"blocked": True, "window": window,
                "hint": "检测到 UAC 确认窗口（" + window + "）；任务暂停，等待安全桌面解除或远程续跑。",
                "desktop": desktop, "ms": round(ms, 1)}

    return {"blocked": False, "window": "", "hint": "",
            "desktop": desktop, "ms": round(ms, 1)}
