"""操作提示光（"AI 正在操作你的屏幕"的可视化标记）。

设计口径（用户定，勿擅自改风格）：

* 每个显示器四条**细边光带**（厚 12px，贴着工作区边缘，不进任务栏）：
  分层无边框置顶窗，扩展样式
  ``WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST``
  —— 点击穿透、不开任务栏缩略、绝不抢焦点、不改变 ``GetForegroundWindow``。
* 有目标窗口时，围着目标窗口实时矩形再描一圈同类色光框（30ms 跟随移动/缩放/换屏）；
  拿不到 hwnd 就只亮边缘。
* 节奏是**呼吸式脉冲**：透明度 0.35 → 1.0、约 1.1Hz，不是硬开关闪。
* 颜色：别人（豆包里的其他 agent / 外部调用）= 荧光黄 ``#E8FF00``；
  巧手自己在操作 = 红 ``#FF2B2B``。
* 空闲 3 秒自动淡出；``hold=True``（长任务）保持亮着；``off()`` 立刻收。

另外两个必须遵守的点：

1. **截图/取证不能把光带拍进去**（会污染模板匹配和证据图）。
   所有抓屏入口在取帧前调 :func:`suspend`，取完 :func:`resume`；
   CLI 侧另有 ``--no-glow-in-shot``（默认开）兜底。
2. 光带窗口只是"装饰"，任何异常都必须退化成"不亮"，不能把调用方的工作弄挂：
   所有对外函数都不抛异常（内部吞掉并记到 ``status()['last_error']``）。
"""

from __future__ import annotations

import ctypes
import math
import threading
import time
from dataclasses import dataclass, field

# ---------------------------------------------------------------- 常量

YELLOW = "#E8FF00"   # 别人在动屏幕
RED = "#FF2B2B"      # 巧手自己在动
GREEN = "#2BFF88"    # 常驻待命（人一眼看见"我在线"）

_THICK = 12          # 边缘光带厚度（10~14 之间）
_THICK_TARGET = 8     # 目标窗口描边厚度
_ALPHA_MIN = 0.35
_ALPHA_MAX = 1.0
_HZ = 1.1            # 呼吸频率
_TTL = 3.0           # 空闲多少秒后开始淡出
_FADE = 0.35         # 淡出时长
_TICK = 0.02         # 工作线程节拍（≈50Hz）
_TARGET_POLL = 0.03  # 目标窗口矩形轮询（30ms）

_WS_EX = (0x00000080     # WS_EX_TOOLWINDOW
          | 0x00000020   # WS_EX_TRANSPARENT（点击穿透）
          | 0x00080000   # WS_EX_LAYERED
          | 0x08000000   # WS_EX_NOACTIVATE
          | 0x00000008)  # WS_EX_TOPMOST


def _hex_to_colorref(hex_color: str) -> int:
    """``#RRGGBB`` → Win32 COLORREF（0x00BBGGRR）。"""
    h = (hex_color or "").lstrip("#")
    if len(h) != 6:
        return 0x00000000
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return (b << 16) | (g << 8) | r


COLORREF = {"yellow": _hex_to_colorref(YELLOW), "red": _hex_to_colorref(RED),
            "green": _hex_to_colorref(GREEN)}


def normalize_color(name: str | None) -> str:
    """``yellow|red|#RRGGBB`` → ``yellow`` / ``red``；未知一律当 yellow。"""
    n = (name or "").strip().lower()
    if n in ("red", "qiaoshou", "巧手", "self", "#ff2b2b"):
        return "red"
    if n in ("yellow", "other", "别的", "#e8ff00", "e8ff00"):
        return "yellow"
    if n in ("green", "standby", "待命", "#2bff88", "2bff88"):
        return "green"
    return "yellow"


def alpha_at(t_seconds: float) -> float:
    """呼吸曲线：0.35 → 1.0，1.1Hz。纯函数，便于单测。"""
    phase = 2 * math.pi * _HZ * max(0.0, t_seconds)
    return _ALPHA_MIN + (_ALPHA_MAX - _ALPHA_MIN) * (0.5 - 0.5 * math.cos(phase))


def fade_factor(age: float, ttl: float = _TTL, fade: float = _FADE) -> float:
    """空闲超过 ttl 之后线性淡出的系数（1.0 表示还没到时间）。"""
    if age <= ttl:
        return 1.0
    left = fade - (age - ttl)
    if left <= 0:
        return 0.0
    return max(0.0, left / fade)


# ---------------------------------------------------------------- 显示器几何

class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", _RECT),
                ("rcWork", _RECT), ("dwFlags", ctypes.c_ulong)]


_MONITORENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                                     ctypes.POINTER(_RECT), ctypes.c_void_p)


def monitor_work_rects() -> list[tuple[int, int, int, int]]:
    """所有显示器的工作区 ``(x, y, w, h)``——用工作区不用整屏，免得盖住任务栏。"""
    out: list[tuple[int, int, int, int]] = []

    def _cb(hmon, hdc, lprc, data):
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        try:
            if ctypes.windll.user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                r = mi.rcWork
                out.append((int(r.left), int(r.top),
                            int(r.right - r.left), int(r.bottom - r.top)))
        except Exception:
            pass
        return 1

    try:
        ctypes.windll.user32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(_cb), None)
    except Exception:
        pass
    if not out:
        try:
            import win32api
            w, h = win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)
            out = [(0, 0, int(w), int(h))]
        except Exception:
            out = [(0, 0, 1920, 1080)]
    return out


def band_rects(rect: tuple[int, int, int, int],
               thick: int = _THICK) -> list[tuple[int, int, int, int]]:
    """一个矩形 → 四条边带（上/下/左/右），内切、不越界。纯函数。"""
    x, y, w, h = (int(v) for v in rect)
    if w <= 2 * thick or h <= 2 * thick:
        return [(x, y, w, h)] if w > 0 and h > 0 else []
    return [
        (x, y, w, thick),                          # 上
        (x, y + h - thick, w, thick),              # 下
        (x, y + thick, thick, h - 2 * thick),      # 左
        (x + w - thick, y + thick, thick, h - 2 * thick),  # 右
    ]


def outline_rects(rect: tuple[int, int, int, int],
                  thick: int = _THICK_TARGET, pad: int = 2) -> list[tuple[int, int, int, int]]:
    """目标窗口矩形 → 外侧描边四条（贴在窗口外面，不盖窗口内容）。纯函数。"""
    x, y, w, h = (int(v) for v in rect)
    if w <= 0 or h <= 0:
        return []
    x, y, w, h = x - pad, y - pad, w + 2 * pad, h + 2 * pad
    return band_rects((x, y, w, h), thick)


# ---------------------------------------------------------------- 状态

@dataclass
class _State:
    color: str | None = None
    hwnd: int | None = None
    hold: bool = False
    steady: bool = False
    rects: list | None = None       # 只亮指定矩形（常驻单条光带用；None=每屏四边）
    rebuild: bool = False
    ttl: float = _TTL
    touched: float = 0.0
    suspended: int = 0
    stop: bool = False
    last_error: str = ""
    visible: bool = False
    alpha: float = 0.0


_lock = threading.Lock()
_state = _State()
_worker: threading.Thread | None = None
_windows: dict[str, list[int]] = {"bands": [], "target": []}
_colorref: dict[int, int] = {}
_hinst = None
_class_atom = None
_class_name = "DPGlowBand"
_geo = {"monitors": []}


def _ensure_class() -> None:
    global _class_atom
    if _class_atom is not None:
        return
    import win32api
    import win32gui

    hinst = win32api.GetModuleHandle(None)

    def _proc(hwnd, msg, wp, lp):
        try:
            if msg == 0x0081:  # WM_NCCREATE → 必须回 TRUE，不然 CreateWindowEx 直接失败
                # 踩过的坑：以前这里落到最后的 return 0，结果第一条光带能建、后面 7 条全被
                # 系统当"创建失败"回收（band_windows 只剩 1），真机上一眼看不出所以然。
                return 1
            if msg == 0x000F:  # WM_PAINT
                hdc, ps = win32gui.BeginPaint(hwnd)
                rc = win32gui.GetClientRect(hwnd)
                brush = win32gui.CreateSolidBrush(_colorref.get(hwnd, 0x00000000))
                win32gui.FillRect(hdc, rc, brush)
                win32gui.DeleteObject(brush)
                win32gui.EndPaint(hwnd, ps)
                return 0
            if msg == 0x0014:  # WM_ERASEBKGND
                return 1
            if msg == 0x0084:  # WM_NCHITTEST → 明确告诉系统"这地方不算我的"
                return -1      # HTTRANSPARENT
            if msg == 0x0010:  # WM_CLOSE
                win32gui.ShowWindow(hwnd, 0)
                return 0
        except Exception:
            pass
        return 0

    wc = win32gui.WNDCLASS()
    wc.lpfnWndProc = _proc          # 保持引用，防止回调被 GC
    wc.lpszClassName = _class_name
    wc.hInstance = hinst
    wc.style = 0
    try:
        _class_atom = win32gui.RegisterClass(wc)
    except Exception:
        _class_atom = 1             # 已注册过也算成功
    _globals_keep.append(wc)


_globals_keep: list = []            # 回调/结构体保活


def _create_band(rect: tuple[int, int, int, int], colorref: int) -> int | None:
    import win32api
    import win32gui
    x, y, w, h = (int(v) for v in rect)
    if w <= 0 or h <= 0:
        return None
    try:
        hwnd = win32gui.CreateWindowEx(_WS_EX, _class_name, "", 0x80000000,  # WS_POPUP
                                       x, y, w, h, None, None,
                                       win32api.GetModuleHandle(None), None)
    except Exception as e:
        _state.last_error = f"CreateWindowEx: {type(e).__name__}: {e}"
        return None
    _colorref[hwnd] = colorref
    try:
        win32gui.SetLayeredWindowAttributes(hwnd, 0, 0, 0x2)  # LWA_ALPHA
        win32gui.ShowWindow(hwnd, 4)                          # SW_SHOWNOACTIVATE
        win32gui.SetWindowPos(hwnd, -1, x, y, w, h, 0x0010 | 0x0040 | 0x0002 | 0x0001)
        # 关键一步（2026-12-23 真机查到的"灯不亮"）：分层窗口必须先真正画一帧，
        # 否则窗口在、alpha 在，屏幕上却什么都没有——PumpWaitingMessages 不会
        # 自己产生 WM_PAINT。这里同步 UpdateWindow，把底色涂上。
        win32gui.UpdateWindow(hwnd)
    except Exception as e:
        _state.last_error = f"show: {type(e).__name__}: {e}"
    return hwnd


def _move_band(hwnd: int, rect: tuple[int, int, int, int]) -> None:
    import win32gui
    try:
        win32gui.SetWindowPos(hwnd, -1, int(rect[0]), int(rect[1]), int(rect[2]),
                              int(rect[3]), 0x0010 | 0x0040 | 0x0004 | 0x0008)
        win32gui.InvalidateRect(hwnd, None, True)
        win32gui.UpdateWindow(hwnd)
    except Exception:
        pass


def _set_alpha(hwnd: int, a: float) -> None:
    import win32gui
    try:
        win32gui.SetLayeredWindowAttributes(hwnd, 0, max(0, min(255, int(a * 255))), 0x2)
    except Exception:
        pass


def _hide_all() -> None:
    """收光：**销毁**窗口，而不是只 ShowWindow(0)。

    踩过的坑（2026-12-21）：原来只隐藏，`_windows["bands"]` 里还留着句柄，
    于是下一轮 `_tick()` 见"已有窗口"就不再重建，只改 alpha —— 窗口是隐藏的，
    第二次提示光就再也亮不起来；收工时 window_count() 也清不到 0。
    每次亮起重建（8 条边 × 屏幕数，代价可忽略），换"收工残留必为 0"。
    """
    import win32gui
    for key in ("bands", "target"):
        for h in _windows[key]:
            try:
                win32gui.DestroyWindow(h)
            except Exception:
                pass
        _windows[key] = []
    _state.visible = False


def _rebuild_bands(color_key: str) -> None:
    import win32gui
    for h in _windows["bands"]:
        try:
            win32gui.DestroyWindow(h)
        except Exception:
            pass
    _windows["bands"] = []
    colorref = COLORREF[color_key]
    # rects 有值 → 只亮这几条指定矩形（常驻单条光带用）；None → 每屏四边全套
    target_bands = list(_state.rects) if _state.rects else \
        [br for r in monitor_work_rects() for br in band_rects(r)]
    out = []
    for br in target_bands:
        h = _create_band(tuple(br), colorref)
        if h:
            out.append(h)
    _windows["bands"] = out


def _target_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    import win32gui
    try:
        if not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
            return None
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        if r - l <= 0 or b - t <= 0:
            return None
        if win32gui.IsIconic(hwnd):
            return None
        return (int(l), int(t), int(r - l), int(b - t))
    except Exception:
        return None


def _sync_target(hwnd: int | None, color_key: str) -> None:
    import win32gui
    rect = _target_rect(hwnd) if hwnd else None
    want = outline_rects(rect) if rect else []
    have = _windows["target"]
    if len(want) != 4:
        for h in have:
            try:
                win32gui.DestroyWindow(h)
            except Exception:
                pass
        _windows["target"] = []
        return
    colorref = COLORREF[color_key]
    if len(have) != 4:
        for h in have:
            try:
                win32gui.DestroyWindow(h)
            except Exception:
                pass
        _windows["target"] = [_create_band(r, colorref) for r in want]
        _windows["target"] = [h for h in _windows["target"] if h]
        return
    for h, r in zip(have, want):
        _colorref[h] = colorref
        _move_band(h, r)


def _tick() -> None:
    import win32gui

    with _lock:
        st = _state
        color_key = st.color
        hwnd = st.hwnd
        suspended = st.suspended > 0
        hold = st.hold
        steady = st.steady
        touched = st.touched
        ttl = st.ttl
    now = time.time()
    age = now - touched

    if color_key and not suspended and age <= ttl + _FADE:
        if _state.rebuild and color_key:
            _rebuild_bands(color_key)
            _state.rebuild = False
        if not _windows["bands"]:
            _rebuild_bands(color_key)
        _sync_target(hwnd, color_key)
        fade = fade_factor(age, ttl) if not hold else 1.0
        # steady=True：常亮（不呼吸），用于「无人值守亮红灯」
        a = (_ALPHA_MAX if steady else alpha_at(age)) * fade
        for h in _windows["bands"]:
            _set_alpha(h, a)
        for h in _windows["target"]:
            _set_alpha(h, a)
        _state.visible = True
        _state.alpha = round(a, 3)
        if fade <= 0:
            _hide_all()
            with _lock:
                _state.color = None
        return

    if _state.visible:
        _hide_all()
    with _lock:
        if _state.color and age > ttl + _FADE:
            _state.color = None


def _loop() -> None:
    import win32gui
    _ensure_class()
    while True:
        with _lock:
            if _state.stop:
                # 退出前在**本线程**把窗口拆干净（跨线程 DestroyWindow 会静默失败）
                _hide_all()
                break
        try:
            _tick()
            win32gui.PumpWaitingMessages()
        except Exception as e:      # 装饰层不许把调用方弄挂
            _state.last_error = f"tick: {type(e).__name__}: {e}"
        time.sleep(_TICK)


def _ensure_worker() -> None:
    global _worker
    if _worker and _worker.is_alive():
        return
    _worker = threading.Thread(target=_loop, name="dp-glow", daemon=True)
    _worker.start()
    time.sleep(0.01)


# ---------------------------------------------------------------- 对外 API

def enabled_by_config() -> bool:
    """设置页「显示操作提示光」开关（config.ui.glow_show，默认开）。"""
    try:
        from .util import load_config
        return bool((load_config().get("ui") or {}).get("glow_show", True))
    except Exception:
        return True


def pulse(color: str = "yellow", hwnd: int | None = None,
          hold: bool = False, ttl: float = _TTL, force: bool = False,
          steady: bool = False, rects: list | None = None) -> dict:
    """亮起提示光；同一进程内重复调用只是刷新计时（不重建窗口）。

    ``steady=True`` 常亮不呼吸（无人值守/人在用两态用）；
    ``force=True`` 绕过设置页开关（CLI ``glow on`` 用）；巧手内部自动接线走默认，
    用户把"显示操作提示光"关掉之后就不再亮。
    """
    try:
        if not force and not enabled_by_config():
            return {"ok": True, "skipped": "glow_show=false"}
        key = normalize_color(color)
        want = [tuple(int(v) for v in r) for r in rects] if rects else None
        with _lock:
            if want != _state.rects:
                _state.rebuild = True          # 交给渲染线程重建，跨线程 DestroyWindow 会静默失败
                _state.rects = want
            _state.color = key
            _state.hwnd = int(hwnd) if hwnd else None
            _state.hold = bool(hold)
            _state.steady = bool(steady)
            _state.ttl = float(ttl)
            _state.touched = time.time()
        _ensure_worker()
        return status()
    except Exception as e:
        _state.last_error = f"pulse: {type(e).__name__}: {e}"
        return {"ok": False, "error": _state.last_error}


def unattended_red(hwnd: int | None = None) -> dict:
    """无人值守：红灯**常亮**（不呼吸）——机器在自动跑，没人守这块屏。

    每一步动作都会刷新计时，所以跑起来是常亮；停下来 3 秒自动淡出，不留常驻光源。
    """
    return pulse(RED, hwnd=hwnd, hold=False, steady=True, ttl=_TTL)


def yielding(hwnd: int | None = None) -> dict:
    """人在用 → 巧手让路：黄灯**常亮**，看得见「我让开了」，15 秒后自动灭。"""
    return pulse(YELLOW, hwnd=hwnd, hold=False, steady=True, ttl=15.0)


def standby_breath(color: str = "red", hwnd: int | None = None,
                   ttl: float = 3600.0) -> dict:
    """待命呼吸灯：等着下指令，慢呼吸（默认红）。用 ``off()`` 收。"""
    return pulse(color, hwnd=hwnd, hold=True, steady=False, ttl=ttl)


def bar(color: str = "green", edge: str = "top", monitor: int = 0,
        thick: int = 6, hwnd: int | None = None) -> dict:
    """常驻**一条**光带（托盘进程用）：默认主屏顶部 6px、呼吸、一直亮到 ``off()``。

    和 ``standby_breath`` 的区别：那个是每屏四边 12px 全套，这个只画一条细带，
    常驻时不至于把整块屏都框起来。
    """
    try:
        rects_now = monitor_work_rects()
        r = rects_now[monitor] if 0 <= int(monitor) < len(rects_now) else rects_now[0]
        x, y, w, h = (int(v) for v in r)
        e = (edge or "top").lower()
        if e == "bottom":
            br = (x, y + h - thick, w, thick)
        elif e == "left":
            br = (x, y, thick, h)
        elif e == "right":
            br = (x + w - thick, y, thick, h)
        else:
            br = (x, y, w, thick)
        return pulse(color, hwnd=hwnd, hold=True, steady=False, ttl=3600.0,
                     rects=[br], force=True)
    except Exception as e:
        _state.last_error = f"bar: {type(e).__name__}: {e}"
        return {"ok": False, "error": _state.last_error}


def touch(color: str | None = None, hwnd: int | None = None,
          hold: bool | None = None, steady: bool | None = None) -> None:
    """只续命（不换色）：动作结束时调用。"""
    try:
        with _lock:
            if color:
                _state.color = normalize_color(color)
            if hwnd:
                _state.hwnd = int(hwnd)
            if hold is not None:
                _state.hold = bool(hold)
            if steady is not None:
                _state.steady = bool(steady)
            _state.touched = time.time()
    except Exception:
        pass


def _wait_cleared(timeout: float = 0.5) -> bool:
    """等渲染线程把窗口真拆掉（窗口只在它自己的线程里创建/销毁）。"""
    import time as _t
    deadline = _t.time() + timeout
    while _t.time() < deadline:
        if (not _windows["bands"] and not _windows["target"]
                and not _state.visible):
            return True
        _t.sleep(0.01)
    return False


def off() -> dict:
    """立刻收（用户要求：off 不淡出，直接消失）。

    只在主线程改状态，真正的 DestroyWindow 交给渲染线程做——Win32 规定窗口只能由
    创建它的线程销毁，跨线程调 DestroyWindow 会失败但**不报错**，结果就是
    `_windows` 清空了、屏幕上的黄框还挂着（2026-12-21 真机查到的幽灵窗口）。
    """
    try:
        with _lock:
            _state.color = None
            _state.hwnd = None
            _state.hold = False
            _state.touched = 0.0
        if not _ensure_worker_running():
            _hide_all()          # 没线程（从没亮过）就自己收，本来也没窗口
        _wait_cleared()
        return status()
    except Exception as e:
        return {"ok": False, "error": str(e)}


def suspend() -> dict:
    """截图/取证前挂起：立刻隐藏所有光带（可嵌套）。"""
    try:
        with _lock:
            _state.suspended += 1
        if not _ensure_worker_running():
            _hide_all()
        _wait_cleared()
        return {"ok": True, "suspended": _state.suspended}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _ensure_worker_running() -> bool:
    """渲染线程是否在跑（不新建线程，只判断）。"""
    return bool(_worker and _worker.is_alive())


def resume() -> dict:
    try:
        with _lock:
            _state.suspended = max(0, _state.suspended - 1)
            if _state.color:
                _state.touched = time.time()   # 恢复后重新从亮起开始呼吸
        return {"ok": True, "suspended": _state.suspended}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _visible_count(key: str) -> int:
    import win32gui
    n = 0
    for h in _windows.get(key, []):
        try:
            if win32gui.IsWindow(h) and win32gui.IsWindowVisible(h):
                n += 1
        except Exception:
            pass
    return n


def status() -> dict:
    return {
        "ok": True,
        "color": _state.color,
        "hex": YELLOW if _state.color == "yellow" else (RED if _state.color == "red" else None),
        "hwnd": _state.hwnd,
        "hold": _state.hold,
        "steady": bool(_state.steady),
        "ttl": _state.ttl,
        "suspended": _state.suspended,
        "visible": bool(_state.visible),
        "alpha": _state.alpha,
        "band_windows": _visible_count("bands"),
        "target_windows": _visible_count("target"),
        "check": "band_windows/target_windows 只算可见窗口；收工看 window_count()=0（含隐藏）",
        "monitors": len(_geo["monitors"]) or len(monitor_work_rects()),
        "thick": _THICK,
        "hz": _HZ,
        "last_error": _state.last_error,
    }


def shutdown() -> dict:
    """收工：停线程、销毁所有窗口（自检第⑥项就看这里）。"""
    global _worker
    try:
        with _lock:
            _state.stop = True
            _state.color = None
        t = _worker
        if t and t.is_alive():
            t.join(timeout=1.5)      # 线程自己在退出前收窗口（同线程才拆得掉）
        _wait_cleared(1.0)
        import win32gui
        n = 0                             # 兜底：真剩残余就在这层再拆一次（同线程已退出，尽力而为）
        for key in ("target", "bands"):
            for h in _windows[key]:
                try:
                    win32gui.DestroyWindow(h)
                    n += 1
                except Exception:
                    pass
            _windows[key] = []
        _colorref.clear()
        _state.visible = False
        _worker = None
        with _lock:
            _state.stop = False       # 允许下次重新启动线程
        return {"ok": True, "destroyed": n, "band_windows": _visible_count("bands"),
                "target_windows": _visible_count("target")}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def window_count() -> int:
    import win32gui
    n = 0
    for hs in _windows.values():
        for h in hs:
            try:
                if win32gui.IsWindow(h):
                    n += 1
            except Exception:
                pass
    return n


def hwnd_at(x: int, y: int) -> int | None:
    """屏幕点 → 顶层窗口（给"巧手点这里"自动接 hwnd 用）。"""
    try:
        import win32gui
        h = win32gui.WindowFromPoint((int(x), int(y)))
        if not h:
            return None
        return int(win32gui.GetAncestor(h, 2))   # GA_ROOT
    except Exception:
        return None


def find_window(spec) -> int | None:
    """``hwnd 十进制/十六进制`` 或标题子串 → hwnd；找不到返回 None。"""
    if spec is None or spec == "":
        return None
    if isinstance(spec, int):
        return spec
    s = str(spec).strip()
    try:
        return int(s, 0)
    except Exception:
        pass
    try:
        from .control import Control
        from .util import load_config
        ctl = Control(load_config())
        low = s.lower()
        for w in ctl.window_list():
            if low in (w.get("title") or "").lower():
                return int(w["hwnd"])
    except Exception:
        return None
    return None


def pulse_at(x: int, y: int, color: str = "red", hold: bool = False) -> dict:
    """点了某坐标：先找落点所属顶层窗口，再亮灯（拿不到就只亮边缘）。"""
    return pulse(color, hwnd=hwnd_at(x, y), hold=hold)


def mark(x: int | None = None, y: int | None = None, hwnd: int | None = None,
         color: str = "red", hold: bool = False) -> dict:
    """巧手自己要动手了：默认红光。优先用给定 hwnd，其次坐标落点，最后前台窗口。"""
    try:
        if not enabled_by_config():
            return {"ok": True, "skipped": "glow_show=false"}
        if not hwnd:
            if x is not None and y is not None:
                hwnd = hwnd_at(x, y)
            else:
                import win32gui
                hwnd = int(win32gui.GetForegroundWindow())
        return pulse(color, hwnd=hwnd, hold=hold)
    except Exception as e:
        _state.last_error = f"mark: {type(e).__name__}: {e}"
        return {"ok": False, "error": _state.last_error}


def done() -> None:
    """动作结束：续 3 秒后自动灭（失败路径也调这个）。"""
    touch()


# ---------------------------------------------------------------- 自检用纯函数钩子

def selfcheck_pure() -> dict:
    """不建窗、不点屏的离线自检：几何/曲线/颜色/淡出。"""
    res = {}
    res["bands_per_monitor"] = [len(band_rects(r)) for r in monitor_work_rects()]
    res["alpha_range"] = [round(min(alpha_at(t / 20) for t in range(0, 200)), 3),
                          round(max(alpha_at(t / 20) for t in range(0, 200)), 3)]
    res["fade_after_ttl"] = [round(fade_factor(_TTL), 3),
                             round(fade_factor(_TTL + _FADE / 2), 3),
                             round(fade_factor(_TTL + _FADE + 0.1), 3)]
    res["colors"] = {"yellow": hex(COLORREF["yellow"]), "red": hex(COLORREF["red"])}
    res["normalize"] = [normalize_color("RED"), normalize_color("#E8FF00"),
                        normalize_color("紫"), normalize_color(None)]
    return res
