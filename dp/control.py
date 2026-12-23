# -*- coding: utf-8 -*-
"""control.py：键鼠 / 窗口执行器。

- 键鼠模拟一律走 ctypes 的 SendInput（INPUT / MOUSEINPUT / KEYBDINPUT 结构体），
  不用 pyautogui，不做驱动级模拟；Unicode 输入用 KEYEVENTF_UNICODE 逐字发送。
- 坐标一律是虚拟桌面物理像素。
- restore_cursor：只有 AI 自己把光标挪走时才还原；用户中途动过鼠标就不还原
  （依据：动作结束后光标是否还停在 AI 的落点上，GetCursorPos 前后对比判定）。
"""
from __future__ import annotations

import ctypes
import re
import time

from . import i18n
from .util import envelope, dpi_aware, Trace


def _glow(x: int | None = None, y: int | None = None,
          hwnd: int | None = None) -> None:
    """真动手之前亮一下红光（"巧手正在操作你的屏幕"）。

    * 没人在（空闲 ≥120 秒）→ **红灯常亮**：无人值守，机器在自动跑。
    * 人在 → 按动作呼吸脉冲（原来口径）。

    提示光是装饰层：任何异常都吞掉，绝不允许因为它把动作本身弄挂。
    """
    try:
        from . import indicator, idle
        if not idle.human_present():
            indicator.unattended_red(hwnd=hwnd)
        else:
            indicator.mark(x, y, hwnd=hwnd, color="red")
    except Exception:
        pass


def _glow_done() -> None:
    """动作结束（成功或失败）都续一下计时，3 秒后自动灭。"""
    try:
        from . import indicator
        indicator.done()
    except Exception:
        pass


# ---------------------------------------------------------------- 结构体常量

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_NOMOVE = 0x0002
SW_RESTORE = 9
SWP_SHOWWINDOW = 0x0040
HWND_TOP = 0
WM_CLOSE = 0x0010
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x0008

VK_MAP = {
    "ENTER": 0x0D, "RETURN": 0x0D, "ESC": 0x1B, "ESCAPE": 0x1B,
    "TAB": 0x09, "BACKSPACE": 0x08, "BKSP": 0x08,
    "DEL": 0x2E, "DELETE": 0x2E, "SPACE": 0x20,
    "UP": 0x26, "DOWN": 0x28, "LEFT": 0x25, "RIGHT": 0x27,
    "HOME": 0x24, "END": 0x23, "PAGEUP": 0x21, "PAGEDOWN": 0x22,
    "CAPSLOCK": 0x14, "SHIFT": 0x10, "CTRL": 0x11, "CONTROL": 0x11,
    "ALT": 0x12, "WIN": 0x5B, "META": 0x5B,
}
for _i in range(12):
    VK_MAP[f"F{_i + 1}"] = 0x70 + _i
# 符号键：`key` 是按 "+" 切分的，符号必须用命名键，否则 "CTRL++" 没法表达
VK_MAP.update({
    "PLUS": 0xBB, "MINUS": 0xBD, "EQUALS": 0xBB, "PERIOD": 0xBE,
    "COMMA": 0xBC, "SLASH": 0xBF, "SEMICOLON": 0xBA, "QUOTE": 0xDE,
    "LBRACKET": 0xDB, "RBRACKET": 0xDD, "BACKSLASH": 0xDC, "GRAVE": 0xC0,
    "INSERT": 0x2D, "PRTSCN": 0x2C, "PRINTSCREEN": 0x2C,
    "NUMLOCK": 0x90, "SCROLLLOCK": 0x91, "PAUSE": 0x13,
    "APPS": 0x5D, "MENU": 0x5D,
})
# 多媒体媒体键（VK_VOLUME_* / VK_MEDIA_*）：码值来自 Microsoft Learn
# Virtual-Key Codes 文档（https://learn.microsoft.com/windows/win32/inputdev/virtual-key-codes）
VK_MAP.update({
    "VOLUMEMUTE": 0xAD, "VOLUMEDOWN": 0xAE, "VOLUMEUP": 0xAF,
    "MEDIANEXT": 0xB0, "MEDIAPREV": 0xB1, "MEDIASTOP": 0xB2,
    "MEDIAPLAYPAUSE": 0xB3,
})

_MODIFIERS = {"CTRL", "CONTROL", "ALT", "SHIFT", "WIN", "META"}

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# 窗口族判定常量（Win32：GetAncestor / GetWindow）
GA_PARENT = 1
GA_ROOT = 2
GW_OWNER = 4

user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
user32.GetAncestor.restype = ctypes.c_void_p
user32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
user32.GetWindow.restype = ctypes.c_void_p
user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
user32.GetWindowThreadProcessId.restype = ctypes.c_uint
user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int


def _set_window_pos(hwnd, x, y, cx, cy, flags):
    """SetWindowPos 兼容解析：优先 W 版，缺失时回退无后缀导出。"""
    fn = getattr(user32, "SetWindowPosW", None) or getattr(user32, "SetWindowPos")
    return fn(hwnd, 0, x, y, cx, cy, flags)

# 剪贴板 / 内存句柄：64 位下必须显式声明指针返回类型，否则句柄被截断成 32 位
user32.OpenClipboard.argtypes = [ctypes.c_void_p]
user32.OpenClipboard.restype = ctypes.c_int
user32.GetClipboardData.argtypes = [ctypes.c_uint]
user32.GetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p
user32.EmptyClipboard.restype = ctypes.c_int
user32.CloseClipboard.restype = ctypes.c_int
kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.restype = ctypes.c_int
# 剪贴板序号：每被任何进程改一次就 +1，用来判"别的东西刚动过剪贴板"
try:
    user32.GetClipboardSequenceNumber.argtypes = []
    user32.GetClipboardSequenceNumber.restype = ctypes.c_uint
except AttributeError:  # 极老系统没有这个导出
    pass
shcore = ctypes.windll.shcore

# MDT_EFFECTIVE_DPI=0；GetDpiForMonitor 取每屏有效 DPI（96=100%）
shcore.GetDpiForMonitor.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                    ctypes.POINTER(ctypes.c_uint),
                                    ctypes.POINTER(ctypes.c_uint)]


def _set_window_pos(hwnd, x, y, cx, cy, flags):
    """SetWindowPos 兼容解析：优先 W 版，缺失时回退无后缀导出。"""
    fn = getattr(user32, "SetWindowPosW", None) or getattr(user32, "SetWindowPos")
    return fn(hwnd, 0, x, y, cx, cy, flags)

# 剪贴板 / 内存句柄：64 位下必须显式声明指针返回类型，否则句柄被截断成 32 位
user32.OpenClipboard.argtypes = [ctypes.c_void_p]
user32.OpenClipboard.restype = ctypes.c_int
user32.GetClipboardData.argtypes = [ctypes.c_uint]
user32.GetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p
user32.EmptyClipboard.restype = ctypes.c_int
user32.CloseClipboard.restype = ctypes.c_int
kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.restype = ctypes.c_int


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_ulong), ("rc", RECT), ("rcWork", RECT),
                ("dwFlags", ctypes.c_ulong), ("szDevice", ctypes.c_wchar * 32)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class _INPUTunion(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUTunion)]


user32.WindowFromPoint.argtypes = [POINT]
user32.WindowFromPoint.restype = ctypes.c_void_p


# ---------------------------------------------------------------- 窗口族判定

def _owner_chain(hwnd: int) -> set[int]:
    """沿 GW_OWNER 向上的 owner 链（含自身）。"""
    seen: set[int] = set()
    cur = int(hwnd)
    while cur and cur not in seen:
        seen.add(cur)
        cur = int(user32.GetWindow(ctypes.c_void_p(cur), GW_OWNER) or 0)
    return seen


def _ancestor_chain(hwnd: int) -> set[int]:
    """沿父窗口向上的祖先链（含自身）。"""
    seen: set[int] = set()
    cur = int(hwnd)
    while cur:
        seen.add(cur)
        cur = int(user32.GetAncestor(ctypes.c_void_p(cur), GA_PARENT) or 0)
    return seen


def _is_family(target: int, at: int,
               owners_t: set[int], anc_t: set[int],
               owners_a: set[int], anc_a: set[int]) -> bool:
    """纯函数：落点窗口 at 是否属于目标窗口族 target。

    族内 = 自身 / 互为 owner / 父子链上（at 是 target 的祖先，或 target 是 at 的祖先）。
    """
    if not target or not at:
        return False
    if target == at:
        return True
    if at in owners_t or target in owners_a:
        return True
    if at in anc_t or target in anc_a:
        return True
    return False


def is_in_family(target: int | None, at: int | None) -> bool:
    """ctypes 版窗口族判定：自身 / owner / 子孙 / 父祖先 任一命中即族内。"""
    if not target or not at:
        return False
    target, at = int(target), int(at)
    return _is_family(target, at,
                      _owner_chain(target), _ancestor_chain(target),
                      _owner_chain(at), _ancestor_chain(at))


def _pid_of(hwnd: int) -> int:
    pid = ctypes.c_uint(0)
    try:
        user32.GetWindowThreadProcessId(ctypes.c_void_p(int(hwnd)), ctypes.byref(pid))
    except Exception:
        return 0
    return pid.value


def _class_name(hwnd: int) -> str:
    try:
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(ctypes.c_void_p(int(hwnd)), buf, 256)
        return buf.value
    except Exception:
        return ""


# ---------------------------------------------------------------- 屏区口径
#
# 屏区（screen）口径：运行时用 EnumDisplayMonitors 取各显示器物理矩形，
# 与 config 的 workspace/protected.displays 选择器对齐。屏区只用于**判定与
# 记录**，不改变"只在竖屏工作区操作"的总体约定；坐标一律为虚拟桌面物理
# 像素（与 SendInput 绝对坐标口径一致）。
#
# 配置段兼容两种写法：workspace / ws、protected 段；选择器写法与
# dp.workspace._match 对齐（int 序号 / str 设备名后缀 / {"index"|"device"}）。

def _cfg_section(cfg: dict, name: str) -> dict:
    """取配置段；兼容 ``workspace``/``ws`` 两种段名，缺段返回 {}。"""
    sec = cfg.get(name)
    if isinstance(sec, dict):
        return sec
    alt = "ws" if name == "workspace" else "workspace"
    sec = cfg.get(alt)
    return sec if isinstance(sec, dict) else {}


def _sel_match(mon: dict, sel) -> bool:
    """显示器字典与配置选择器是否命中（与 dp.workspace._match 同口径）。"""
    if isinstance(sel, bool) or sel is None:
        return False
    if isinstance(sel, int):
        return mon.get("index") == sel
    if isinstance(sel, str):
        dev = str(mon.get("device") or "")
        return dev == sel or dev.endswith(sel)
    if isinstance(sel, dict):
        if "index" in sel and mon.get("index") != sel["index"]:
            return False
        if "device" in sel:
            dev = str(mon.get("device") or "")
            want = str(sel["device"])
            if not (dev == want or dev.endswith(want)):
                return False
        return True
    return False


# ---------------------------------------------------------------- 窗口过滤

def _window_matches(w: dict, filt) -> bool:
    """窗口过滤判据（纯函数，自测可脱机验）。

    filt 两种写法：
      "notepad.exe"                  → 标题或可执行文件路径的大小写不敏感子串（老写法）
      {"exe": "notepad.exe", ...}    → 结构化：exe/title 子串，pid 精确
    结构化写法是为了不靠界面语言：英文系统标题是「- Notepad」，中文是「记事本」，
    按 exe 判才不会换台机器就红一片。
    """
    if isinstance(filt, dict):
        for k, v in filt.items():
            if v is None or v == "":
                continue
            if k == "pid":
                if str(w.get("pid")) != str(v):
                    return False
                continue
            field = str(w.get(k) or "").lower()
            if str(v).lower() not in field:
                return False
        return True
    f = str(filt).lower()
    return f in (w.get("title") or "").lower() or f in (w.get("exe") or "").lower()


# ---------------------------------------------------------------- 执行器

class Control:
    def __init__(self, cfg: dict, trace: Trace | None = None):
        self.cfg = cfg or {}
        self.trace = trace
        safety = self.cfg.get("safety", {}) or {}
        self._restore_default = bool(safety.get("restore_cursor", True))
        dpi_aware()
        self._mon_cache: list[dict] | None = None
        self._screen_cache: dict[str, str] | None = None
        # 落点归属查询可被测试桩替换；默认走真实 WindowFromPoint
        self._wfp = user32.WindowFromPoint
        # 让人优先：记住「自己刚发的那一下」的输入 tick，免得把自己的动作当成有人在动。
        # CLI 每次都是新进程，所以先从盘上读上一次的 tick（不读就会被自己上一发挡住）
        self._self_tick = self._load_self_tick()

    # ---- 我方输入 tick 的跨进程记忆 ----
    def _self_tick_path(self):
        from pathlib import Path
        from .util import DATA
        return Path(DATA) / "control" / "self_tick.json"

    def _remember_self_tick(self, tick: int) -> None:
        try:
            import json
            import time as _t
            p = self._self_tick_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"tick": int(tick), "epoch": round(_t.time(), 3)}),
                         encoding="utf-8")
        except Exception:
            pass

    def _load_self_tick(self) -> int:
        try:
            import json
            import time as _t
            p = self._self_tick_path()
            if not p.exists():
                return -1
            d = json.loads(p.read_text(encoding="utf-8"))
            # 不再按"5 秒新鲜度"丢弃：命令行每次都是新进程，隔几秒再点就被当成
            # "人回来了"（HUMAN_TOOK_OVER），连点/长链一路失败。
            # 安全性靠调用处的严格比对兜底：只有"当前 tick 与记录完全相等"或
            # "相差 <=120ms"才算自己；人只要真按键鼠，tick 立刻差出去。
            return int(d.get("tick") or -1)
        except Exception:
            return -1

    # ---- 让路闸：人在动键鼠就立刻收手（人回来优先）----

    def _yield_gate(self, cmd: str) -> dict | None:
        """动作前检查人是否回来了。回来就返回错误信封，调用方直接不执行。"""
        try:
            from . import idle, indicator
            if not idle.should_yield():
                return None
            t = idle.last_input_tick()
            if t >= 0 and t == self._self_tick:
                return None          # 就是自己刚发的那一下，不算人
            _last = self._load_self_tick()
            # 容差 600ms：命令行每个动作都是独立进程，上一发自己的输入和这一发
            # 之间隔几次进程启动/磁盘往返，120ms 会在连点时随机判成"人回来了"。
            # 600ms 仍远短于真人"看到再动手"的反应，让路语义不变。
            if t >= 0 and _last >= 0 and abs(t - _last) <= 600:
                return None          # 上一个进程发的（差一两帧也算自己，命令行驱动必须认）
            try:
                indicator.yielding()
            except Exception:
                pass
            if self.trace:
                self.trace.event("control.yield", cmd=cmd, idle_s=round(idle.idle_seconds(), 2))
            return envelope(cmd, ok=False, code="HUMAN_TOOK_OVER",
                            msg=i18n.t("err.HUMAN_TOOK_OVER", "你回来了，我先让开", code="HUMAN_TOOK_OVER"),
                            data={"ok": False, "code": "HUMAN_TOOK_OVER",
                                  "idle_s": round(idle.idle_seconds(), 2)})
        except Exception:
            return None

    # ---- 显示器枚举（每屏物理矩形 + 每屏 DPI，不写死系统 DPI）----

    def _monitors(self, refresh: bool = False) -> list[dict]:
        if self._mon_cache is not None and not refresh:
            return self._mon_cache

        found: list[dict] = []

        def _cb(hmon, _hdc, _rect, _lp):
            info = _MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
            if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                return True
            dpi_x = ctypes.c_uint(96)
            dpi_y = ctypes.c_uint(96)
            try:
                shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dpi_x),
                                        ctypes.byref(dpi_y))
            except Exception:
                pass
            rc = info.rc
            w = rc.right - rc.left
            h = rc.bottom - rc.top
            found.append({
                "device": info.szDevice,
                "rect": [rc.left, rc.top, rc.right, rc.bottom],
                "size": [w, h],
                "primary": bool(info.dwFlags & 1),
                "portrait": h > w,
                "dpi": int(dpi_x.value),
                "scale": round(dpi_x.value / 96 * 100, 1),
            })
            return True

        EnumProc = ctypes.WINFUNCTYPE(
            ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p)
        user32.EnumDisplayMonitors(0, 0, EnumProc(_cb), 0)
        found.sort(key=lambda m: (m["rect"][0], m["rect"][1]))
        self._mon_cache = found
        return found

    def _virtual_rect(self) -> tuple[int, int, int, int]:
        # 虚拟桌面物理像素矩形：优先按每屏物理矩形取并集（混合 DPI 下
        # GetSystemMetrics 同样返回物理像素，二者等价；取并集更显式）。
        mons = self._monitors()
        if not mons:
            return (user32.GetSystemMetrics(76), user32.GetSystemMetrics(77),
                    user32.GetSystemMetrics(78), user32.GetSystemMetrics(79))
        l = min(m["rect"][0] for m in mons)
        t = min(m["rect"][1] for m in mons)
        r = max(m["rect"][2] for m in mons)
        b = max(m["rect"][3] for m in mons)
        return (l, t, r - l, b - t)

    # ---- 屏区（screen）口径 ----

    def _config_selectors(self) -> list:
        """配置里声明的显示器选择器（workspace / protected 两段）。"""
        out: list = []
        for sec_name in ("workspace", "protected"):
            sec = _cfg_section(self.cfg, sec_name)
            for s in (sec.get("displays") or []):
                out.append(s)
        return out

    def _screen_map(self) -> dict[str, str]:
        """设备名 → 对外屏区标识；结果缓存。

        标识优先复用配置选择器字符串（如 ``"DISPLAY2"``），便于审计与配置
        对齐；匹配不到选择器时退回系统设备名短名（``\\.\\DISPLAY1`` →
        ``DISPLAY1``）。
        """
        if self._screen_cache is not None:
            return self._screen_cache
        sels = self._config_selectors()
        mapping: dict[str, str] = {}
        for m in self._monitors():
            dev = str(m.get("device") or "")
            short = dev.rsplit("\\", 1)[-1] or dev
            sid = next((str(s) for s in sels if _sel_match(m, s)), short)
            mapping[dev] = sid
        self._screen_cache = mapping
        return mapping

    def screen_of(self, x: int, y: int) -> str | None:
        """坐标落在哪个屏区；坐标落在任何屏外返回 ``None``。

        口径：屏区只用于**判定与记录**，不改变"只在竖屏工作区操作"的总体
        约定；返回标识来自 :meth:`_screen_map`。坐标为虚拟桌面物理像素，
        矩形判定为左/上含、右/下不含（``l <= x < r, t <= y < b``）。
        """
        for m in self._monitors():
            l, t, r, b = m["rect"]
            if l <= int(x) < r and t <= int(y) < b:
                return self._screen_map().get(str(m.get("device") or ""))
        return None

    def _allow_cross_screen(self) -> bool:
        """是否允许跨屏拖拽。

        读取 ``workspace.allow_cross_screen``（兼容 ``ws`` 段）；键缺失 /
        读不懂一律按 ``False``（拒跨屏），不崩。
        """
        ws = _cfg_section(self.cfg, "workspace")
        val = ws.get("allow_cross_screen")
        if val is None:
            val = (self.cfg.get("ws") or {}).get("allow_cross_screen") \
                if isinstance(self.cfg.get("ws"), dict) else None
        return bool(val)

    # ---- 底层 SendInput ----

    def _send(self, inputs: list[INPUT]) -> bool:
        n = len(inputs)
        arr = (INPUT * n)(*inputs)
        sent = user32.SendInput(n, arr, ctypes.sizeof(INPUT))
        # 自己发的这一下会刷新系统 LastInputTime，记下它的 tick，
        # 让路闸据此区分「自己动」和「人动」
        try:
            from . import idle
            import time as _t
            # SendInput 之后系统 tick 要过一帧才刷新，立刻读会读到"上一发"的数，
            # 下一发就跟盘上的对不上 → 把自己当成人在场（HUMAN_TOOK_OVER 的真根因）。
            tk = self._self_tick
            for _ in range(6):
                _t.sleep(0.015)
                tk2 = idle.last_input_tick()
                if tk2 != tk:
                    tk = tk2
                    break
            self._self_tick = tk
            self._remember_self_tick(self._self_tick)
        except Exception:
            pass
        return sent == n

    def _cursor_pos(self) -> tuple[int, int]:
        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        return pt.x, pt.y

    def _abs_input(self, x: int, y: int) -> INPUT:
        l, t, w, h = self._virtual_rect()
        # 绝对坐标归一化到 0..65535，基准是整个虚拟桌面（必须带
        # MOUSEEVENTF_VIRTUALDESK，否则系统只按主屏映射，副屏/负坐标会跑偏）。
        ax = int(round((x - l) * 65535 / max(w, 1)))
        ay = int(round((y - t) * 65535 / max(h, 1)))
        ax = max(0, min(65535, ax))
        ay = max(0, min(65535, ay))
        mi = MOUSEINPUT(ax, ay, 0,
                        MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE
                        | MOUSEEVENTF_VIRTUALDESK,
                        0, None)
        return INPUT(INPUT_MOUSE, _INPUTunion(mi=mi))

    def _button(self, button: str, down: bool) -> None:
        if button == "right":
            flags = MOUSEEVENTF_RIGHTDOWN if down else MOUSEEVENTF_RIGHTUP
        elif button == "middle":
            flags = MOUSEEVENTF_MIDDLEDOWN if down else MOUSEEVENTF_MIDDLEUP
        else:
            flags = MOUSEEVENTF_LEFTDOWN if down else MOUSEEVENTF_LEFTUP
        mi = MOUSEINPUT(0, 0, 0, flags, 0, None)
        self._send([INPUT(INPUT_MOUSE, _INPUTunion(mi=mi))])

    def _scan(self, vk: int) -> int:
        """把虚拟键码换成扫描码。

        SendInput 只给 wVk、wScan=0 时，有的窗口（Tk/Qt 自绘）收到的 keycode
        映射不出 keysym（Tk 会记成 "??"），键盘看起来"发了但没反应"。
        补上扫描码后与真实键盘一致，实测 Tk 能拿到 Return。
        """
        try:
            return int(user32.MapVirtualKeyW(int(vk), 0)) & 0xFFFF
        except Exception:
            return 0

    def _key_down(self, vk: int) -> None:
        ki = KEYBDINPUT(vk, self._scan(vk), 0, 0, None)
        self._send([INPUT(INPUT_KEYBOARD, _INPUTunion(ki=ki))])

    def _key_up(self, vk: int) -> None:
        ki = KEYBDINPUT(vk, self._scan(vk), KEYEVENTF_KEYUP, 0, None)
        self._send([INPUT(INPUT_KEYBOARD, _INPUTunion(ki=ki))])

    # ---- 鼠标动作 ----

    def move(self, x: int, y: int, duration: float = 0.0) -> dict:
        t0 = time.perf_counter()
        gate = self._yield_gate("move")
        if gate:
            return gate
        try:
            x, y = int(x), int(y)
            if duration and duration > 0:
                sx, sy = self._cursor_pos()
                steps = max(1, int(duration / 0.015))
                for i in range(1, steps + 1):
                    fx = int(sx + (x - sx) * i / steps)
                    fy = int(sy + (y - sy) * i / steps)
                    self._send([self._abs_input(fx, fy)])
                    time.sleep(duration / steps)
            else:
                self._send([self._abs_input(x, y)])
            if self.trace:
                self.trace.event("control.move", x=x, y=y)
            return envelope("move", {"x": x, "y": y}, ms=time.perf_counter() - t0)
        except Exception as e:
            return envelope("move", ok=False, code="MOVE_FAIL", msg=str(e),
                            ms=time.perf_counter() - t0)

    def _occlusion(self, x: int | None, y: int | None,
                   target_hwnd: int | None) -> dict:
        """落点归属校验：WindowFromPoint 得到的 hwnd 必须属于目标窗口族。

        - 不传目标 hwnd → NO_TARGET，不默认放行；
        - 取不到归属窗口 → WINDOW_OCCLUDED（fail-closed）；
        - 落点在别的窗口族 → WINDOW_OCCLUDED，带遮挡进程/类名。
        """
        if not target_hwnd:
            return {"ok": False, "code": "NO_TARGET",
                    "msg": i18n.t("err.NO_TARGET"),
                    "data": {"ok": False, "code": "NO_TARGET",
                             "point": {"x": x, "y": y}, "target_hwnd": None}}
        pt = POINT(int(x), int(y))
        at = int(self._wfp(pt) or 0)
        detail = {"ok": False, "code": "WINDOW_OCCLUDED",
                  "point": {"x": int(x), "y": int(y)},
                  "target_hwnd": int(target_hwnd), "hwnd_at_point": at or None}
        if not at:
            return {"ok": False, "code": "WINDOW_OCCLUDED",
                    "msg": i18n.t("err.WINDOW_OCCLUDED"), "data": detail}
        if is_in_family(int(target_hwnd), at):
            detail["ok"] = True
            detail["code"] = None
            return {"ok": True, "code": None, "data": detail}
        detail["blocking_class"] = _class_name(at)
        detail["blocking_proc"] = self._exe_name(_pid_of(at))
        return {"ok": False, "code": "WINDOW_OCCLUDED",
                "msg": i18n.t("err.WINDOW_OCCLUDED"),
                "data": detail}

    def click(self, x: int | None = None, y: int | None = None,
              button: str = "left", clicks: int = 1,
              restore: bool | None = None,
              target_hwnd: int | None = None) -> dict:
        t0 = time.perf_counter()
        gate = self._yield_gate("click")
        if gate:
            return gate
        _glow(x, y)
        try:
            restore_flag = self._restore_default if restore is None else bool(restore)
            before = self._cursor_pos()
            ai_moved = False
            if x is not None and y is not None:
                # 点击前落点归属校验：不属于目标族就不点（无 hwnd → NO_TARGET）
                occ = self._occlusion(x, y, target_hwnd)
                if not occ["ok"]:
                    return envelope("click", ok=False, code=occ["code"],
                                    msg=occ.get("msg"), data=occ["data"],
                                    ms=time.perf_counter() - t0)
                self.move(x, y)
                ai_moved = True
                # 光标到位后二次校验：落点归属必须仍属目标族，否则不发按键
                occ2 = self._occlusion(x, y, target_hwnd)
                if not occ2["ok"]:
                    return envelope("click", ok=False, code=occ2["code"],
                                    msg=occ2.get("msg"), data=occ2["data"],
                                    ms=time.perf_counter() - t0)
            else:
                # 未给坐标：对当前光标位置校验，同样必须带目标 hwnd
                cx, cy = self._cursor_pos()
                occ = self._occlusion(cx, cy, target_hwnd)
                if not occ["ok"]:
                    return envelope("click", ok=False, code=occ["code"],
                                    msg=occ.get("msg"), data=occ["data"],
                                    ms=time.perf_counter() - t0)

            for _ in range(max(1, int(clicks))):
                self._button(button, True)
                self._button(button, False)
                if clicks > 1:
                    time.sleep(0.05)

            restored = False
            if restore_flag and ai_moved:
                after = self._cursor_pos()
                # 光标还停在 AI 的落点上，说明用户没中途抢鼠标，还原到原位；
                # 否则视为用户自己挪走，不还原。
                if after == (int(x), int(y)):
                    self.move(before[0], before[1])
                    restored = True

            if self.trace:
                self.trace.event("control.click", x=x, y=y, button=button,
                                 clicks=clicks, restored=restored,
                                 target_hwnd=target_hwnd)
            return envelope("click", {"x": x, "y": y, "button": button,
                                      "clicks": clicks, "restored": restored,
                                      "target_hwnd": target_hwnd},
                            ms=time.perf_counter() - t0)
        except Exception as e:
            return envelope("click", ok=False, code="CLICK_FAIL", msg=str(e),
                            ms=time.perf_counter() - t0)
        finally:
            _glow_done()

    def double_click(self, x: int | None = None, y: int | None = None,
                     restore: bool | None = None,
                     target_hwnd: int | None = None) -> dict:
        return self.click(x, y, button="left", clicks=2, restore=restore,
                          target_hwnd=target_hwnd)

    def right_click(self, x: int | None = None, y: int | None = None,
                    restore: bool | None = None,
                    target_hwnd: int | None = None) -> dict:
        return self.click(x, y, button="right", clicks=1, restore=restore,
                          target_hwnd=target_hwnd)

    def click_by_element(self, hwnd: int | None = None, name: str | None = None,
                         aid: str | None = None, contains: bool = False,
                         button: str = "left", clicks: int = 1,
                         restore: bool | None = None) -> dict:
        """按 UIA 语义定位元素并点其矩形中心。

        定位走 uia_bridge.resolve（含失效重定位、name 包含兜底链）；任一步失败
        返回明确错误信封，不吐坐标、不盲点点到无关窗口。
        """
        t0 = time.perf_counter()
        try:
            from . import uia_bridge
            if hwnd is None:
                import ctypes as _ct
                hwnd = int(_ct.windll.user32.GetForegroundWindow())
            hwnd = int(hwnd)
            _glow(hwnd=hwnd)
            # 目标窗口须处于激活态，UIA 提供程序才稳定暴露；先还原并前置，
            # 否则新窗口激活后一段时间内 attach 会返回 ELEMENTNOTAVAILABLE。
            self.window_focus(hwnd)
            r = uia_bridge.resolve(hwnd, name=name, aid=aid,
                                   contains=contains)
            if not r.get("ok"):
                err = r.get("error") or {}
                return envelope("control.click", ok=False,
                                code=err.get("code") or "NOT_FOUND",
                                msg=err.get("msg") or "未定位到元素",
                                ms=time.perf_counter() - t0)
            data0 = r.get("data") or {}
            hit = data0.get("hit") or {}
            rect = hit.get("rect")
            if not rect:
                return envelope("control.click", ok=False, code="NO_RECT",
                                msg="元素没有包围矩形，无法落点",
                                ms=time.perf_counter() - t0)
            cx = int(round((rect[0] + rect[2]) / 2))
            cy = int(round((rect[1] + rect[3]) / 2))
            res = self.click(cx, cy, button=button, clicks=clicks,
                             restore=restore, target_hwnd=hwnd)
            if isinstance(res, dict) and not res.get("ok"):
                return res
            body = dict((res.get("data") if isinstance(res, dict) else None) or {})
            body["target"] = hit
            body["point"] = {"x": cx, "y": cy}
            body["chain"] = data0.get("chain") or []
            if self.trace:
                self.trace.event("control.click_by_element", aid=aid, name=name,
                                 x=cx, y=cy, chain=body["chain"])
            return envelope("control.click", body, ms=time.perf_counter() - t0)
        except Exception as e:
            return envelope("control.click", ok=False, code="CLICK_FAIL",
                            msg=str(e), ms=time.perf_counter() - t0)

    def drag(self, x1: int, y1: int, x2: int, y2: int,
             duration: float = 0.3, target_hwnd: int | None = None) -> dict:
        t0 = time.perf_counter()
        _glow(x1, y1)
        pressed = False
        try:
            x1, y1, x2, y2 = int(x1), int(y1), int(x2), int(y2)

            # 屏区判定：起点 / 终点各落在哪块屏；屏外为 None。
            s1 = self.screen_of(x1, y1)
            s2 = self.screen_of(x2, y2)
            cross_screen = bool(s1 is not None and s2 is not None and s1 != s2)
            from_screen, to_screen = s1, s2
            # 跨屏记录字段：所有失败信封都带，便于上层与审计追溯。
            base = {"cross_screen": cross_screen, "from_screen": from_screen,
                    "to_screen": to_screen}

            def _reject(code: str, phase: str, reason: str, released: bool,
                         extra: dict | None = None) -> dict:
                """拒绝路径统一明细：data 自带 ok=false/code，避免上层把失败
                误读成成功（CLI 拆平信封后外层 ok 默认 true，失败信号必须落进
                data 里）。"""
                d = {"ok": False, "code": code, "phase": phase, "reason": reason,
                     "released": bool(released), **base}
                if extra:
                    d.update(extra)
                return d

            # ① 起点屏区：屏外 → NO_TARGET(reason=off_screen)，零鼠标事件。
            if s1 is None:
                data = _reject("NO_TARGET", "down", "off_screen", False,
                               {"point": {"x": x1, "y": y1}})
                return envelope("drag", ok=False, code="NO_TARGET",
                                msg=i18n.t("err.NO_TARGET"), data=data,
                                ms=time.perf_counter() - t0)
            # ② 终点屏区：屏外 → NO_TARGET(reason=off_screen)；尚未按下，零事件。
            if s2 is None:
                data = _reject("NO_TARGET", "down", "off_screen", False,
                               {"point": {"x": x2, "y": y2}})
                return envelope("drag", ok=False, code="NO_TARGET",
                                msg=i18n.t("err.NO_TARGET"), data=data,
                                ms=time.perf_counter() - t0)

            # ③ 跨屏策略：默认拒跨屏（WINDOW_OCCLUDED，phase=down，零事件）。
            #    策略放行后才进入窗口族复核；跨屏同样要过终点归属复核。
            if cross_screen and not self._allow_cross_screen():
                data = _reject("WINDOW_OCCLUDED", "down",
                               "cross_screen_blocked", False)
                return envelope("drag", ok=False, code="WINDOW_OCCLUDED",
                                msg=i18n.t("err.WINDOW_OCCLUDED"), data=data,
                                ms=time.perf_counter() - t0)

            # ④ 起点（按下点）归属校验：无 hwnd 直接 NO_TARGET，不默认放行
            occ = self._occlusion(x1, y1, target_hwnd)
            if not occ["ok"]:
                reason = "no_target" if occ["code"] == "NO_TARGET" else "occluded"
                data = _reject(occ["code"], "down", reason, False,
                               dict(occ["data"]))
                return envelope("drag", ok=False, code=occ["code"],
                                msg=occ.get("msg"), data=data,
                                ms=time.perf_counter() - t0)
            self.move(x1, y1)
            self._button("left", True)
            pressed = True
            steps = max(1, int(duration / 0.015))
            for i in range(1, steps + 1):
                fx = int(x1 + (x2 - x1) * i / steps)
                fy = int(y1 + (y2 - y1) * i / steps)
                self._send([self._abs_input(fx, fy)])
                time.sleep(duration / steps)
            # ⑤ 终点（抬起点）归属复核：已按下，被挡则立刻补发抬起清除按下状态；
            #    跨屏时同样复核终点落点所在窗口必须属于拖拽目标窗口族。
            occ2 = self._occlusion(x2, y2, target_hwnd)
            if not occ2["ok"]:
                self._button("left", False)
                pressed = False
                data = _reject(occ2["code"], "up", "occluded", True,
                               {**occ2["data"], "aborted": True,
                                "note": "拖拽已中止；按下状态已补发抬起清除"})
                return envelope("drag", ok=False, code=occ2["code"],
                                msg=i18n.t("err.WINDOW_OCCLUDED"), data=data,
                                ms=time.perf_counter() - t0)
            self._button("left", False)
            pressed = False
            if self.trace:
                self.trace.event("control.drag", x1=x1, y1=y1, x2=x2, y2=y2,
                                 cross_screen=cross_screen,
                                 from_screen=from_screen, to_screen=to_screen)
            return envelope("drag", {"x1": x1, "y1": y1, "x2": x2, "y2": y2,
                                     "ok": True, "code": None, **base},
                            ms=time.perf_counter() - t0)
        except Exception as e:
            # 异常兜底：若处于按下态，补发抬起，避免留下卡住的左键
            if pressed:
                try:
                    self._button("left", False)
                except Exception:
                    pass
            return envelope("drag", ok=False, code="DRAG_FAIL", msg=str(e),
                            ms=time.perf_counter() - t0)
        finally:
            _glow_done()

    def scroll(self, dx: int = 0, dy: int = 0,
               x: int | None = None, y: int | None = None) -> dict:
        t0 = time.perf_counter()
        try:
            if x is not None and y is not None:
                self.move(x, y)
            if dy:
                mi = MOUSEINPUT(0, 0, int(dy * 120), MOUSEEVENTF_WHEEL, 0, None)
                self._send([INPUT(INPUT_MOUSE, _INPUTunion(mi=mi))])
            if dx:
                mi = MOUSEINPUT(0, 0, int(dx * 120), MOUSEEVENTF_HWHEEL, 0, None)
                self._send([INPUT(INPUT_MOUSE, _INPUTunion(mi=mi))])
            if self.trace:
                self.trace.event("control.scroll", dx=dx, dy=dy)
            return envelope("scroll", {"dx": dx, "dy": dy},
                            ms=time.perf_counter() - t0)
        except Exception as e:
            return envelope("scroll", ok=False, code="SCROLL_FAIL", msg=str(e),
                            ms=time.perf_counter() - t0)

    # ---- 键盘动作 ----

    @staticmethod
    def _vk(name: str) -> int:
        up = name.upper()
        if up in VK_MAP:
            return VK_MAP[up]
        if len(up) == 1:
            return ord(up)
        raise ValueError(f"无法识别的键: {name}")

    def key(self, combo: str) -> dict:
        t0 = time.perf_counter()
        gate = self._yield_gate("key")
        if gate:
            return gate
        _glow()
        try:
            parts = [p.strip().upper() for p in str(combo).split("+") if p.strip()]
            if not parts:
                raise ValueError("空组合键")
            mod_names = [p for p in parts[:-1] if p in _MODIFIERS]
            vk = self._vk(parts[-1])

            for m in mod_names:
                self._key_down(VK_MAP[m])
            self._key_down(vk)
            self._key_up(vk)
            for m in reversed(mod_names):
                self._key_up(VK_MAP[m])

            if self.trace:
                self.trace.event("control.key", combo=combo)
            return envelope("key", {"combo": combo, "vk": vk},
                            ms=time.perf_counter() - t0)
        except Exception as e:
            # 失败也要灭灯（用户口径：失败也灭）
            return envelope("key", ok=False, code="KEY_FAIL", msg=str(e),
                            ms=time.perf_counter() - t0)
        finally:
            _glow_done()

    def type_text(self, text: str) -> dict:
        t0 = time.perf_counter()
        _glow()
        try:
            text = str(text)
            for ch in text:
                code = ord(ch)
                ki = KEYBDINPUT(0, code, KEYEVENTF_UNICODE, 0, None)
                self._send([INPUT(INPUT_KEYBOARD, _INPUTunion(ki=ki))])
                ki_up = KEYBDINPUT(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, None)
                self._send([INPUT(INPUT_KEYBOARD, _INPUTunion(ki=ki_up))])
                # 逐字之间留一点空档：一口气灌进去时，Tk/Qt 的输入队列会丢字
                # （实测 6 个字只进 1~3 个），12ms 与真人打字速度相当，不影响体感。
                time.sleep(0.012)
            if self.trace:
                self.trace.event("control.type_text", chars=len(text))
            return envelope("type_text", {"chars": len(text)},
                            ms=time.perf_counter() - t0)
        except Exception as e:
            return envelope("type_text", ok=False, code="TYPE_FAIL", msg=str(e),
                            ms=time.perf_counter() - t0)
        finally:
            _glow_done()

    # ---- 光标 / 显示器 ----

    def cursor(self) -> dict:
        t0 = time.perf_counter()
        try:
            x, y = self._cursor_pos()
            mon = self._monitor_at(x, y)
            return envelope("cursor", {"x": x, "y": y, "monitor": mon},
                            ms=time.perf_counter() - t0)
        except Exception as e:
            return envelope("cursor", ok=False, code="CURSOR_FAIL", msg=str(e),
                            ms=time.perf_counter() - t0)

    def _monitor_at(self, x: int, y: int) -> dict:
        hmon = user32.MonitorFromPoint(POINT(x, y), 1)  # MONITOR_DEFAULTTONULL
        if not hmon:
            return {"device": "", "rect": [0, 0, 0, 0],
                    "primary": False, "portrait": False,
                    "dpi": 96, "scale": 100.0}
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return {"device": "", "rect": [0, 0, 0, 0],
                    "primary": False, "portrait": False,
                    "dpi": 96, "scale": 100.0}
        rc = info.rc
        l, t, r, b = rc.left, rc.top, rc.right, rc.bottom
        # 每屏 DPI 现取，不按系统 DPI 写死；96 DPI = 100% 缩放。
        dpi_x = ctypes.c_uint(96)
        dpi_y = ctypes.c_uint(96)
        try:
            shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dpi_x),
                                    ctypes.byref(dpi_y))
        except Exception:
            pass
        return {
            "device": info.szDevice,
            "rect": [l, t, r - l, b - t],
            "primary": bool(info.dwFlags & 1),
            "portrait": (b - t) > (r - l),
            "dpi": int(dpi_x.value),
            "scale": round(dpi_x.value / 96 * 100, 1),
        }

    # ---- 窗口枚举 ----

    def _exe_name(self, pid: int) -> str:
        if pid <= 0:
            return ""
        try:
            import win32api
            import win32process
            h = win32api.OpenProcess(0x1F0FFF, False, pid)
            try:
                full = win32process.GetModuleFileNameEx(h, 0)
                return full.rsplit("\\", 1)[-1]
            finally:
                win32api.CloseHandle(h)
        except Exception:
            h = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFO
            if not h:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = ctypes.c_uint(1024)
                if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    return buf.value.rsplit("\\", 1)[-1]
                return ""
            finally:
                kernel32.CloseHandle(h)

    def window_list(self, filter: str | None = None) -> list[dict]:
        results: list[dict] = []
        try:
            import win32gui
            import win32process

            def _cb(hwnd: int, _) -> None:
                if not win32gui.IsWindowVisible(hwnd):
                    return
                title = win32gui.GetWindowText(hwnd)
                pid = 0
                try:
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                except Exception:
                    pass
                exe = self._exe_name(pid)
                try:
                    l, t, r, b = win32gui.GetWindowRect(hwnd)
                    rect = [l, t, r - l, b - t]
                except Exception:
                    rect = [0, 0, 0, 0]
                exstyle = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
                results.append({
                    "hwnd": hwnd, "pid": pid, "exe": exe, "title": title,
                    "rect": rect, "visible": True,
                    "topmost": bool(exstyle & WS_EX_TOPMOST),
                })

            win32gui.EnumWindows(_cb, None)
        except Exception:
            results = self._window_list_ctypes()

        if filter:
            results = [w for w in results if _window_matches(w, filter)]
        return results

    def _window_list_ctypes(self) -> list[dict]:
        results: list[dict] = []

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p,
                                         ctypes.c_void_p)

        def _cb(hwnd, _):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(max(length + 1, 1))
            user32.GetWindowTextW(hwnd, buf, length + 1)
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            exe = self._exe_name(pid.value)
            rect = ctypes.c_long * 4
            rc = rect()
            user32.GetWindowRect(hwnd, ctypes.byref(rc))
            exstyle = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
            results.append({
                "hwnd": int(hwnd), "pid": pid.value, "exe": exe,
                "title": buf.value,
                "rect": [rc[0], rc[1], rc[2] - rc[0], rc[3] - rc[1]],
                "visible": True, "topmost": bool(exstyle & WS_EX_TOPMOST),
            })
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), None)
        return results

    # ---- 窗口操作 ----

    def window_focus(self, hwnd: int) -> dict:
        t0 = time.perf_counter()
        try:
            hwnd = int(hwnd)
            try:
                import win32gui
                win32gui.ShowWindow(hwnd, SW_RESTORE)
                win32gui.SetForegroundWindow(hwnd)
            except Exception:
                user32.ShowWindow(hwnd, SW_RESTORE)
                user32.SetForegroundWindow(hwnd)
            # 前台锁（用户正在用别的窗口）会让 SetForegroundWindow 静默失败，
            # 于是"已置前"但实际还被压着。补一发 SetWindowPos(HWND_TOP) 提到最上层，
            # 不然落点归属校验会一直 WINDOW_OCCLUDED。
            # 前台锁（用户正用别的窗口）会让 SetForegroundWindow 静默失败，
            # 于是"已置前"是假的，键盘输入也进不去。两步兜底：
            # ① 借前台线程输入队列再抢前台；② HWND_TOP 保证不被压（否则 WINDOW_OCCLUDED）。
            try:
                fg0 = user32.GetForegroundWindow()
                if fg0 and int(fg0) != hwnd:
                    tid_fg = user32.GetWindowThreadProcessId(fg0, None)
                    tid_me = kernel32.GetCurrentThreadId()
                    user32.AttachThreadInput(tid_me, tid_fg, True)
                    user32.SetForegroundWindow(hwnd)
                    user32.AttachThreadInput(tid_me, tid_fg, False)
            except Exception:
                pass
            user32.SetWindowPos(hwnd, HWND_TOP, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)

            # 抢前台是"尽力而为"的：别的程序随时可能把前台弹回去（实测连跑三遍里
            # 有一遍键盘全空就是这个原因）。这里改成最多 8 轮小步重试，再补一发
            # SwitchToThisWindow，最后把真实的前台状态如实回包，不再"报成功但没抢到"。
            def _try_fore():
                fgt = int(user32.GetForegroundWindow() or 0)
                if fgt == hwnd:
                    return True
                try:
                    user32.SwitchToThisWindow(hwnd, True)
                except Exception:
                    try:
                        user32.SetForegroundWindow(hwnd)
                    except Exception:
                        pass
                return int(user32.GetForegroundWindow() or 0) == hwnd

            got = _try_fore()
            for _ in range(8):
                if got:
                    break
                time.sleep(0.04)
                got = _try_fore()

            fg = user32.GetForegroundWindow()
            return envelope("window_focus",
                            {"hwnd": hwnd, "foreground": got or int(fg or 0) == hwnd},
                            ms=time.perf_counter() - t0)
        except Exception as e:
            return envelope("window_focus", ok=False, code="FOCUS_FAIL", msg=str(e),
                            ms=time.perf_counter() - t0)

    def window_close(self, hwnd: int) -> dict:
        t0 = time.perf_counter()
        try:
            hwnd = int(hwnd)
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            return envelope("window_close", {"hwnd": hwnd},
                            ms=time.perf_counter() - t0)
        except Exception as e:
            return envelope("window_close", ok=False, code="CLOSE_FAIL", msg=str(e),
                            ms=time.perf_counter() - t0)

    def window_move(self, hwnd: int, x: int, y: int) -> dict:
        t0 = time.perf_counter()
        try:
            hwnd, x, y = int(hwnd), int(x), int(y)
            _set_window_pos(hwnd, x, y, 0, 0,
                            SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
            return envelope("window_move", {"hwnd": hwnd, "x": x, "y": y},
                            ms=time.perf_counter() - t0)
        except Exception as e:
            return envelope("window_move", ok=False, code="MOVE_WIN_FAIL",
                            msg=str(e), ms=time.perf_counter() - t0)

    def window_resize(self, hwnd: int, w: int, h: int) -> dict:
        t0 = time.perf_counter()
        try:
            hwnd, w, h = int(hwnd), int(w), int(h)
            _set_window_pos(hwnd, 0, 0, w, h,
                            SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE)
            return envelope("window_resize", {"hwnd": hwnd, "w": w, "h": h},
                            ms=time.perf_counter() - t0)
        except Exception as e:
            return envelope("window_resize", ok=False, code="RESIZE_FAIL",
                            msg=str(e), ms=time.perf_counter() - t0)

    # ---- 剪贴板 ----

    CF_UNICODETEXT = 13

    def clipboard_get(self) -> dict:
        """读剪贴板 Unicode 文本，返回 {"text": str}。"""
        t0 = time.perf_counter()
        try:
            if not user32.OpenClipboard(0):
                return envelope("clipboard", ok=False, code="CLIPBOARD_BUSY",
                                 msg="剪贴板被占用", ms=time.perf_counter() - t0)
            try:
                handle = user32.GetClipboardData(self.CF_UNICODETEXT)
                text = ""
                if handle:
                    locked = kernel32.GlobalLock(handle)
                    try:
                        text = ctypes.wstring_at(locked)
                    finally:
                        kernel32.GlobalUnlock(handle)
            finally:
                user32.CloseClipboard()
            if self.trace:
                self.trace.event("control.clipboard_get", chars=len(text))
            return envelope("clipboard", {"text": text},
                            ms=time.perf_counter() - t0)
        except Exception as e:
            return envelope("clipboard", ok=False, code="CLIPBOARD_FAIL",
                            msg=str(e), ms=time.perf_counter() - t0)

    def clipboard_seq(self) -> int:
        """剪贴板序号：任何进程每改一次剪贴板就 +1。用来判"交接期间被人插队"。"""
        try:
            return int(user32.GetClipboardSequenceNumber())
        except Exception:  # noqa: BLE001
            return -1  # -1 = 这台机器拿不到序号，下面的校验自动降级为"不判插队"

    def clipboard_set(self, text: str) -> dict:
        """写剪贴板 Unicode 文本，写完回读 + 稳定窗校验（交接口径）。

        并发校验分两层，判据都是"内容"，不看序号增量——本机剪贴板历史和云同步会
        自己把序号多跳好几格，按 +1 判必然误报（实测 53→58）。
        * 立即回读：内容对不上 → CLIPBOARD_VERIFY_FAIL；
        * 稳定窗：隔 80ms 再读一次，内容变了 → CLIPBOARD_RACED（有别的程序插队）；
        * 序号只当证据（data.seq）随结果带出去，不做硬判据。
        """
        t0 = time.perf_counter()
        try:
            payload = str(text).encode("utf-16-le") + b"\x00\x00"
            handle = kernel32.GlobalAlloc(0x0042, len(payload))  # GMEM_MOVEABLE|ZEROINIT
            if not handle:
                return envelope("clipboard", ok=False, code="CLIPBOARD_ALLOC",
                                 msg="GlobalAlloc 失败", ms=time.perf_counter() - t0)
            locked = kernel32.GlobalLock(handle)
            try:
                ctypes.memmove(locked, payload, len(payload))
            finally:
                kernel32.GlobalUnlock(handle)
            seq0 = self.clipboard_seq()
            if not user32.OpenClipboard(0):
                return envelope("clipboard", ok=False, code="CLIPBOARD_BUSY",
                                 msg="剪贴板被占用", ms=time.perf_counter() - t0)
            try:
                user32.EmptyClipboard()
                user32.SetClipboardData(self.CF_UNICODETEXT, handle)
            finally:
                user32.CloseClipboard()
            got1 = ((self.clipboard_get() or {}).get("data") or {}).get("text")
            time.sleep(0.08)  # 稳定窗：给云剪贴板/历史同步一个插队的机会暴露出来
            seq1 = self.clipboard_seq()
            got2 = ((self.clipboard_get() or {}).get("data") or {}).get("text")
            data = {"chars": len(str(text)),
                    "seq": seq1 if seq1 >= 0 else seq0,
                    "readback_ok": got1 == str(text),
                    "stable_ok": got2 == str(text),
                    "readback_chars": len(got1) if isinstance(got1, str) else None}
            if self.trace:
                self.trace.event("control.clipboard_set", chars=len(str(text)),
                                 seq0=seq0, seq1=seq1,
                                 readback_ok=data["readback_ok"],
                                 stable_ok=data["stable_ok"])
            if not data["readback_ok"]:
                return envelope("clipboard", data, ok=False, code="CLIPBOARD_VERIFY_FAIL",
                                msg="剪贴板回读和刚写进去的内容不一致（被别的程序改写）",
                                ms=time.perf_counter() - t0)
            if not data["stable_ok"]:
                return envelope("clipboard", data, ok=False, code="CLIPBOARD_RACED",
                                msg=(f"写完 80ms 内剪贴板又被别的程序改了"
                                     f"（现内容 {len(got2 or '')} 字，不是我们写的），交接内容不可信，请重试"),
                                ms=time.perf_counter() - t0)
            return envelope("clipboard", data, ms=time.perf_counter() - t0)
        except Exception as e:
            return envelope("clipboard", ok=False, code="CLIPBOARD_FAIL",
                            msg=str(e), ms=time.perf_counter() - t0)

    # ---- 条件等待 ----

    def waitfor(self, filter: str, timeout_s: float = 10.0) -> dict:
        """轮询窗口列表，直到出现标题/进程命中 filter 的窗口或超时。

        filter 含 `|` 或括号时按正则匹配标题（例如 `记事本|Notepad`）——
        同一台机器上应用界面语言可能是英文，规则要能两种标题都等到。
        """
        t0 = time.perf_counter()
        deadline = time.perf_counter() + max(0.0, float(timeout_s))
        pat = None
        if "|" in str(filter) or "(" in str(filter):
            try:
                pat = re.compile(str(filter), re.I)
            except Exception:
                pat = None
        while True:
            hits = self.window_list(filter)
            if hits:
                return envelope("waitfor", {"found": True, "window": hits[0]},
                                ms=time.perf_counter() - t0)
            if pat is not None:
                for w in self.window_list():
                    if pat.search(w.get("title") or "") or pat.search(w.get("exe") or ""):
                        return envelope("waitfor", {"found": True, "window": w},
                                        ms=time.perf_counter() - t0)
            if time.perf_counter() >= deadline:
                return envelope("waitfor", {"found": False, "filter": str(filter)},
                                ok=False, code="TIMEOUT",
                                msg=f"等待窗口超时: {filter}",
                                ms=time.perf_counter() - t0)
            time.sleep(0.3)

