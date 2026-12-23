# -*- coding: utf-8 -*-
"""空闲闸：判断"人在不在"，决定能不能动真机。

用户口径（2026-12-20）：

* 动作前查 ``GetLastInputInfo``：最近 **120 秒**内有键鼠输入 → 视为"人在"，
  只允许脱机用例或竖屏静默用例；白天不许真机压测（soak）。
* 持续空闲 **≥5 分钟** → 视为"人走开"，才允许真机 soak，且**两块屏都能用**。
* 用户一回来（**2 秒**内有输入）→ 立刻让路：当前一步做完就停，窗口全关、鼠标还回去。
* 时段不限，只看空闲，不看钟点。

本模块只做"判断"，不做动作；谁要用谁先问 :func:`can_soak`，跑的过程每步问
:func:`should_yield`。
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

HUMAN_WINDOW = 120.0     # 这么久内有输入 = 人在
SOAK_IDLE = 300.0        # 连续空闲这么久 = 人走开，可以真机 soak
YIELD_WINDOW = 2.0       # 这么久内有输入 = 用户回来了，立刻让路


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def idle_seconds() -> float:
    """系统级"最近一次键鼠输入"距今多少秒（取整毫秒）。取不到返回 0（保守：当人在）。"""
    try:
        li = _LASTINPUTINFO()
        li.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li)):
            return 0.0
        # GetTickCount 是 32 位且会回绕（约 49.7 天），用无符号差值算才对
        now = ctypes.windll.kernel32.GetTickCount()
        delta = (int(now) - int(li.dwTime)) & 0xFFFFFFFF
        return delta / 1000.0
    except Exception:
        return 0.0


def last_input_tick() -> int:
    """系统记录的"最后一次键鼠输入"的 tick（毫秒，32 位）。取不到返回 -1。

    用途：压测自己造的点击会被 GetLastInputInfo 记成"有人在动"，soak 里要能把
    "自己刚发的那一下"和"人后来又动了"区分开（见 dp\\soak.py 的自输入识别）。
    """
    try:
        li = _LASTINPUTINFO()
        li.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li)):
            return -1
        return int(li.dwTime) & 0xFFFFFFFF
    except Exception:
        return -1


def human_present(window_s: float = HUMAN_WINDOW) -> bool:
    """最近 window_s 秒内有键鼠输入 → 人在。"""
    return idle_seconds() < float(window_s)


def should_yield(window_s: float = YIELD_WINDOW) -> bool:
    """用户回来了（window_s 秒内有输入）→ 正在跑的真机动作该收手。"""
    return idle_seconds() < float(window_s)


def can_soak(idle_need_s: float = SOAK_IDLE, human_s: float = HUMAN_WINDOW) -> dict:
    """能不能开真机 soak。返回结构化判断，便于写进报告和日志。"""
    idle = idle_seconds()
    ok = idle >= float(idle_need_s)
    return {
        "ok": ok,
        "idle_s": round(idle, 1),
        "need_idle_s": float(idle_need_s),
        "human_window_s": float(human_s),
        "human_present": idle < float(human_s),
        "why": ("可以真机压测（人已离开 %.0f 秒）" % idle) if ok
               else ("不行：最近一次键鼠输入在 %.1f 秒前（需空闲 ≥%.0f 秒）" % (idle, idle_need_s)),
        "decided_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def can_touch_screen(portrait_only: bool = True) -> dict:
    """一般真机动作的门槛：人在 → 只能竖屏静默；人走开 → 双屏都行。"""
    idle = idle_seconds()
    return {
        "ok": True,
        "idle_s": round(idle, 1),
        "scope": "portrait" if (portrait_only and idle < HUMAN_WINDOW) else "all",
        "human_present": idle < HUMAN_WINDOW,
        "why": ("人在：只允许竖屏静默用例" if idle < HUMAN_WINDOW
                else "人走开：双屏可用"),
    }


def cli_status(need: float = SOAK_IDLE) -> dict:
    st = can_soak(idle_need_s=need)
    st["yield_now"] = should_yield()
    st["scope"] = can_touch_screen()["scope"]
    return st
