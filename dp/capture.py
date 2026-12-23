# -*- coding: utf-8 -*-
"""屏幕抓取与降采样：GDI StretchBlt + HALFTONE（探针验证过的唯一够快路径）。

坐标一律使用虚拟桌面物理像素；负数坐标（竖屏在主屏左侧）直接交给 GDI。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt

import numpy as np
from PIL import Image

from .util import dpi_aware

# GDI / Win32 常量
SRCCOPY = 0x00CC0020
HALFTONE = 4
COLORONCOLOR = 3
DIB_RGB_COLORS = 0
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
MONITORINFOF_PRIMARY = 0x00000001

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
shcore = ctypes.WinDLL("shcore", use_last_error=True)


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", wt.RECT),
        ("rcWork", wt.RECT),
        ("dwFlags", wt.DWORD),
        ("szDevice", wt.WCHAR * 32),
    ]


_MONITORENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, wt.LPRECT, wt.LPARAM)

# 函数原型
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.StretchBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                             wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                             wt.DWORD]
gdi32.SetStretchBltMode.argtypes = [wt.HDC, ctypes.c_int]
gdi32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p,
                            ctypes.POINTER(_BITMAPINFO), wt.UINT]
gdi32.CreateDIBSection.restype = wt.HBITMAP
gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.POINTER(_BITMAPINFO), wt.UINT,
                                   ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wt.HDC]
user32.GetDC.restype = wt.HDC
user32.GetDC.argtypes = [wt.HWND]
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
user32.GetGuiResources.restype = ctypes.c_int
user32.GetGuiResources.argtypes = [wt.HANDLE, wt.UINT]
user32.GetMonitorInfoW.restype = wt.BOOL
user32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ctypes.POINTER(_MONITORINFOEXW)]
user32.EnumDisplayMonitors.argtypes = [wt.HDC, ctypes.c_void_p, _MONITORENUMPROC, wt.LPARAM]
shcore.GetDpiForMonitor.argtypes = [wt.HMONITOR, ctypes.c_int,
                                    ctypes.POINTER(wt.UINT), ctypes.POINTER(wt.UINT)]


def to_gray(bgra: np.ndarray) -> np.ndarray:
    """BGRA uint8 -> 灰度 uint8（BT.601 权重）。"""
    g = (bgra[:, :, 2] * 0.299 + bgra[:, :, 1] * 0.587 + bgra[:, :, 0] * 0.114)
    return g.round().astype(np.uint8)


GR_GDIOBJECTS = 0
GR_USEROBJECTS = 1


def gdi_object_count(pid: int = 0, kind: int = GR_GDIOBJECTS) -> int | None:
    """进程当前 GDI 对象数（pid=0 为本进程）；不可用返回 None。

    供离线/真机断言：连续抓 N 帧后 GDI 对象数不应单调增长（红队 C1）。
    """
    try:
        n = user32.GetGuiResources(wt.HANDLE(int(pid)), int(kind))
        return int(n) if n else None
    except Exception:  # noqa: BLE001
        return None


def png_to_data_url(png: bytes) -> str:
    """PNG bytes -> data:image/png;base64,<...>（纯本地编码，不写任何外网地址）。

    供多模态消息把截图帧带进模型；空字节串返回空串，调用方自行判断是否附带。
    """
    import base64

    if not png:
        return ""
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


class _Surface:
    """DIB 段表面：屏幕 DC + 内存 DC + 自管像素缓冲，跨帧复用。

    比"每帧 CreateCompatibleBitmap + GetDIBits"快一截：省掉了 GDI 回读拷贝，
    像素直接落在我们自己的内存里，numpy 只是包了一层视图。
    """

    def __init__(self, gw: int, gh: int):
        self.gw, self.gh = int(gw), int(gh)
        self.screen = user32.GetDC(0)
        self.mem = gdi32.CreateCompatibleDC(self.screen)
        bi = _BITMAPINFO()
        bi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bi.bmiHeader.biWidth = self.gw
        bi.bmiHeader.biHeight = -self.gh  # 负高度 = 自上而下
        bi.bmiHeader.biPlanes = 1
        bi.bmiHeader.biBitCount = 32
        bi.bmiHeader.biCompression = 0
        self.bits = ctypes.c_void_p()
        self.bmp = gdi32.CreateDIBSection(self.screen, ctypes.byref(bi), DIB_RGB_COLORS,
                                          ctypes.byref(self.bits), None, 0)
        if not self.bmp or not self.bits:
            raise OSError("CreateDIBSection 失败")
        self.old = gdi32.SelectObject(self.mem, self.bmp)
        buf_type = ctypes.c_ubyte * (self.gw * self.gh * 4)
        self._buf = buf_type.from_address(self.bits.value)
        self._view = np.frombuffer(self._buf, dtype=np.uint8).reshape(self.gh, self.gw, 4)

    def blit(self, rx: int, ry: int, rw: int, rh: int, mode: int = HALFTONE) -> None:
        if getattr(self, "_mode", None) != mode:  # 切模式要过 GDI，能省则省
            gdi32.SetStretchBltMode(self.mem, mode)
            self._mode = mode
        gdi32.StretchBlt(self.mem, 0, 0, self.gw, self.gh, self.screen, rx, ry, rw, rh, SRCCOPY)

    def array(self) -> np.ndarray:
        return self._view.copy()

    def close(self) -> None:
        try:
            gdi32.SelectObject(self.mem, self.old)
            gdi32.DeleteObject(self.bmp)
            gdi32.DeleteDC(self.mem)
            user32.ReleaseDC(0, self.screen)
        except Exception:
            pass
        self.bmp = None


def backend_info() -> dict:
    """抓屏后端现状：主力 GDI 复用 DIB 表面；主屏整屏请求走可选 DXGI（dxcam）。"""
    from . import dxgi
    ok, why = dxgi.available()
    return {
        "backend": "gdi-dibsection + dxgi(dxcam) 可选",
        "dxgi": ok,
        "dxgi_reason": why,
        "dxgi_scope": "只对\"正好等于主屏矩形\"的请求生效（单输出限制），其余回落 GDI",
        "measured": {"1920x1080": {"dxgi": "10.1ms", "gdi": "34.2ms"},
                     "96x60": {"dxgi": "11.2ms", "gdi": "33.1ms"},
                     "96x60_smooth": {"dxgi": "15.2ms", "gdi": "43.8ms"}},
        "why_not_ctypes": "不手写 D3D11/IDXGIOutputDuplication 的 COM vtable：栈失衡会带走整个进程，"
                          "改用成熟包 dxcam，且失败即永久回落 GDI，不影响主流程",
    }


class Screen:
    """抓屏与降采样入口。cfg 为 load_config()["capture"]。"""

    def __init__(self, cfg: dict):
        self.cfg = cfg or {}
        dpi_aware()
        gw, gh = self.cfg.get("grid", [96, 60])
        self.grid_size = (int(gw), int(gh))
        self.levels = int(self.cfg.get("levels", 4))
        self._surfs: dict[tuple[int, int], _Surface] = {}
        self._surf_order: list[tuple[int, int]] = []
        self._primary_rect: tuple | None = None
        self._primary_sig: tuple | None = None
        self._last_backend = "gdi"

    # ---- 表面池 ----

    def _surface(self, gw: int, gh: int) -> _Surface:
        key = (gw, gh)
        s = self._surfs.get(key)
        if s is None:
            s = _Surface(gw, gh)
            self._surfs[key] = s
            self._surf_order.append(key)
            while len(self._surf_order) > 4:  # 只留最近 4 种尺寸，防内存膨胀
                old = self._surf_order.pop(0)
                old_surf = self._surfs.pop(old, None)
                # 逐出即释放 HDC/HBITMAP/DIB，不许把 GDI 句柄留在池里（红队 C1）
                if old_surf is not None:
                    old_surf.close()
        return s

    def close(self) -> None:
        for s in self._surfs.values():
            s.close()
        self._surfs.clear()
        self._surf_order.clear()
        self._primary_rect = None
        self._primary_sig = None

    # ---- 几何 ----

    def virtual_rect(self) -> tuple[int, int, int, int]:
        """虚拟桌面物理像素 (x, y, w, h)，左上角可负。"""
        x = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        y = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        w = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
        h = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
        return int(x), int(y), int(w), int(h)

    def monitors(self) -> list[dict]:
        """枚举物理显示器，按 x 排序返回。

        [{"index","device","rect":[x,y,w,h],"primary","portrait","dpi"}]
        """
        found: list[dict] = []

        def _cb(hmon: wt.HMONITOR, _hdc, _prect, _lp):
            info = _MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
            if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                return True
            rc = info.rcMonitor
            w = rc.right - rc.left
            h = rc.bottom - rc.top
            dpi_x = wt.UINT(96)
            dpi_y = wt.UINT(96)
            try:
                shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
            except Exception:
                pass
            device = info.szDevice.split("\\")[-1] or info.szDevice
            found.append({
                "index": len(found),
                "device": device,
                "rect": [int(rc.left), int(rc.top), int(w), int(h)],
                "primary": bool(info.dwFlags & MONITORINFOF_PRIMARY),
                "portrait": h > w,
                "dpi": int(dpi_x.value),
            })
            return True

        user32.EnumDisplayMonitors(0, None, _MONITORENUMPROC(_cb), 0)
        found.sort(key=lambda m: (m["rect"][0], m["rect"][1]))
        for i, m in enumerate(found):
            m["index"] = i
        return found

    # ---- 抓取 ----

    def grab(self, gw: int, gh: int, rect=None, smooth: bool = True) -> np.ndarray:
        """抓屏（外层门面）：取帧期间**挂起操作提示光**，免得光带被拍进模板/证据图。"""
        # 挂起不是"立刻没了"：真正隐藏/销毁窗口发生在渲染线程的下一拍（_TICK），
        # 所以要先等 status 里 band/target 都为 0 再抓；否则刚 pulse 完就截，
        # 边缘像素还是 #E8FF00（2026-12-21 真机第⑤项就是这么红的）。
        from . import indicator as _ind
        _ind.suspend()
        try:
            import time as _t
            deadline = _t.time() + 0.5
            while _t.time() < deadline:
                st = _ind.status()
                if not st.get("band_windows") and not st.get("target_windows"):
                    break
                _t.sleep(0.01)
            return self._grab_raw(gw, gh, rect=rect, smooth=smooth)
        finally:
            _ind.resume()

    def _grab_raw(self, gw: int, gh: int, rect=None, smooth: bool = True) -> np.ndarray:
        """StretchBlt 直接缩到 gw×gh，返回 (gh, gw, 4) BGRA uint8。

        smooth=True 用 HALFTONE（缩图质量好，给 PNG 用）；
        smooth=False 用 COLORONCOLOR（最近邻，实测整虚拟屏 96×60 从 67ms 降到 49ms，
        只给变化检测的灰度栅格用，看得清亮暗就够）。
        """
        if rect is None:
            rx, ry, rw, rh = self.virtual_rect()
        else:
            rx, ry, rw, rh = rect
        gw, gh = int(gw), int(gh)

        # DXGI 快路：只在"请求正好是主屏整屏"且后端允许时走 GPU 抓帧
        backend = str(self.cfg.get("backend", "auto")).lower()
        if backend in ("auto", "dxgi") and self._is_primary(int(rx), int(ry), int(rw), int(rh)):
            from . import dxgi
            arr = dxgi.grab((rx, ry, rw, rh), gw, gh)
            if arr is not None and arr.shape[0] == gh and arr.shape[1] == gw:
                self._last_backend = "dxgi"
                return arr

        s = self._surface(gw, gh)
        s.blit(rx, ry, rw, rh, HALFTONE if smooth else COLORONCOLOR)
        self._last_backend = "gdi"
        return s.array()

    def _monitor_signature(self) -> tuple | None:
        """当前显示器布局签名（矩形 + primary 标记）；枚举失败返回 None 不动缓存。"""
        try:
            mons = self.monitors()
        except Exception:  # noqa: BLE001
            return None
        if not mons:
            return None
        return tuple((tuple(m["rect"]), bool(m["primary"])) for m in mons)

    def invalidate_monitor_cache(self) -> None:
        """显示变更 / 分辨率 / 插拔后强制重取主屏矩形（红队 D4）。"""
        self._primary_rect = None
        self._primary_sig = None

    def _is_primary(self, rx: int, ry: int, rw: int, rh: int) -> bool:
        """请求矩形是否正好等于主屏（DXGI 单输出限制）。

        主屏矩形按布局签名缓存：显示器插拔 / 分辨率 / 方向一变，签名对不上即失效重取，
        不沿用旧矩形（红队 D4）。
        """
        sig = self._monitor_signature()
        if sig is not None and sig != self._primary_sig:
            self._primary_rect = None
            self._primary_sig = sig
            try:
                from . import dxgi
                dxgi.invalidate("显示器布局变更，丢弃旧 dxcam 绑定")
            except Exception:  # noqa: BLE001
                pass
        if self._primary_rect is None:
            try:
                for m in self.monitors():
                    if m["primary"]:
                        self._primary_rect = tuple(m["rect"])
                        break
            except Exception:  # noqa: BLE001
                pass
        return self._primary_rect == (rx, ry, rw, rh) and bool(self._primary_rect)

    def grid(self, rect=None) -> np.ndarray:
        """(gh, gw) uint8 灰度流，尺寸取 cfg["grid"]。走最近邻，够看变化即可。"""
        gw, gh = self.grid_size
        return to_gray(self.grab(gw, gh, rect, smooth=False))

    def blocks(self, gw: int = 12, gh: int = 8, rect=None) -> np.ndarray:
        """(gh, gw) uint8 量化级，0..levels-1。"""
        gray = to_gray(self.grab(int(gw), int(gh), rect, smooth=False))
        return self.blocks_from_gray(gray, gw, gh)

    def blocks_from_gray(self, gray: np.ndarray, gw: int = 12, gh: int = 8) -> np.ndarray:
        """从灰度流池化到 gw×gh 再量化，避免第二次读屏。"""
        h, w = gray.shape
        ys = np.linspace(0, h, gh + 1).astype(int)
        xs = np.linspace(0, w, gw + 1).astype(int)
        out = np.empty((gh, gw), dtype=np.float32)
        for r in range(gh):
            row = gray[ys[r]:ys[r + 1]].mean(axis=0)
            for c in range(gw):
                out[r, c] = row[xs[c]:xs[c + 1]].mean()
        q = (out * self.levels // 256).astype(np.uint8)
        return np.clip(q, 0, self.levels - 1)

    # ---- 图片输出 ----

    def _scale_size(self, w: int, h: int, max_w: int) -> tuple[int, int]:
        scale = min(1.0, max_w / max(1, w))
        tw = max(1, round(w * scale))
        th = max(1, round(h * scale))
        return tw, th

    def _encode_png(self, arr: np.ndarray, compress_level: int) -> bytes:
        h, w = arr.shape[:2]
        rgb = arr[:, :, [2, 1, 0]]  # BGRA -> RGB；GDI 帧 A 通道恒 0，直接丢弃避免透明叠白
        img = Image.frombytes("RGB", (w, h), rgb.tobytes())
        import io
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=int(compress_level))
        return buf.getvalue()

    def thumb_png(self, max_w: int = 480, rect=None, quality: int = 6) -> bytes:
        """整屏缩略图 PNG bytes，宽不超过 max_w（quality 映射为 PNG compress_level）。"""
        if rect is None:
            rx, ry, rw, rh = self.virtual_rect()
        else:
            rx, ry, rw, rh = rect
        if not max_w:
            max_w = int(self.cfg.get("thumb_w", 480))
        tw, th = self._scale_size(rw, rh, max_w)
        return self._encode_png(self.grab(tw, th, (rx, ry, rw, rh)), quality)

    def region_png(self, rect, max_w: int = 960) -> bytes:
        """指定区域 (x,y,w,h) 放大/缩小到宽 max_w，返回 PNG bytes。"""
        rx, ry, rw, rh = rect
        tw, th = self._scale_size(rw, rh, max_w)
        return self._encode_png(self.grab(tw, th, (rx, ry, rw, rh)), 6)

    # ---- 性能 ----

    def bench(self, gw: int = 96, gh: int = 60, rect=None, repeat: int = 20,
              smooth: bool = True) -> dict:
        """跑 repeat 次抓帧，给 warm（复用表面）的均值/中位/p95。"""
        import statistics
        import time as _t
        self.grab(gw, gh, rect, smooth=smooth)  # 预热：第一次要建表面
        samples = []
        for _ in range(repeat):
            t0 = _t.perf_counter()
            self.grab(gw, gh, rect, smooth=smooth)
            samples.append((_t.perf_counter() - t0) * 1000)
        samples.sort()
        return {"size": [int(gw), int(gh)], "smooth": smooth, "repeat": repeat,
                "avg_ms": round(statistics.mean(samples), 1),
                "median_ms": round(samples[len(samples) // 2], 1),
                "p95_ms": round(samples[int(len(samples) * 0.95)] if len(samples) > 1 else samples[0], 1),
                "min_ms": round(samples[0], 1)}


def selftest() -> dict:
    """模块自检：后端、显示器、两条抓帧路径（变化检测/出图）的耗时。"""
    from .util import load_config

    sc = Screen(load_config()["capture"])
    rx, ry, rw, rh = sc.virtual_rect()
    out = {"backend": backend_info(), "virtual_rect": [rx, ry, rw, rh],
           "monitors": sc.monitors()}
    out["grid_96x60_fast"] = sc.bench(96, 60, smooth=False)
    out["grid_96x60_smooth"] = sc.bench(96, 60, smooth=True)
    out["png_720x480_smooth"] = sc.bench(720, 480, smooth=True)
    mons = sc.monitors()
    if mons:
        mx, my, mw, mh = mons[-1]["rect"]
        out["primary_native"] = sc.bench(mw, mh, (mx, my, mw, mh), repeat=10)
    import time as _t
    t0 = _t.perf_counter()
    png = sc.thumb_png(1280)
    out["png_ms"] = round((_t.perf_counter() - t0) * 1000, 1)
    out["png_bytes"] = len(png)
    sc.close()
    return out


if __name__ == "__main__":
    import sys

    from .util import emit
    emit({"ok": True, "cmd": "capture.selftest", "data": selftest()})
    sys.exit(0)

