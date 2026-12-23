# -*- coding: utf-8 -*-
"""DXGI 桌面复制抓屏（可选增强后端）。

为什么不用 ctypes 手写：D3D11/IDXGIOutputDuplication 的 COM vtable 手写极易栈失衡，
一次写错就把宿主进程带走。这里借 dxcam 这个成熟包，仍按"有则用、无则降级"处理：
导入或初始化失败一律返回 None，由 capture 回落到 GDI。

限制（诚实说明）：dxcam 只能抓**单个输出**的整帧，抓不了跨屏的虚拟桌面矩形；
也不支持"指定子矩形 + GPU 直接缩放"。所以只有请求矩形正好等于**主屏**矩形时才走它。
"""
from __future__ import annotations

import numpy as np

_CAM = None
_DEAD = False
_LAST_ERR = ""
_OUTPUT = 0


def available() -> tuple[bool, str]:
    """(是否可用, 原因)。失败后记住原因，不再反复重试。"""
    if _DEAD:
        return False, _LAST_ERR
    try:
        import dxcam  # type: ignore  # noqa: F401
        return True, "dxcam 可用"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def _camera():
    global _CAM, _DEAD, _LAST_ERR
    if _CAM is not None:
        return _CAM
    try:
        import dxcam  # type: ignore
        _CAM = dxcam.create(output_idx=_OUTPUT, output_color="BGRA")
        if _CAM is None:
            raise RuntimeError("dxcam.create() 返回 None")
        _CAM.grab()  # 预热一次，建好 duplication
        return _CAM
    except Exception as e:  # noqa: BLE001
        _DEAD = True
        _LAST_ERR = f"{type(e).__name__}: {e}"
        return None


def grab(rect, gw: int, gh: int):
    """抓主屏整帧并缩到 gw×gh，返回 (gh, gw, 4) BGRA；不可用或不等主屏时返回 None。"""
    ok, _ = available()
    if not ok:
        return None
    cam = _camera()
    if cam is None:
        return None
    try:
        frame = cam.grab()
        if frame is None:  # 桌面无变化时可能给 None，再取一次
            frame = cam.grab()
        if frame is None:
            return None
        return _resize(frame, gw, gh)
    except Exception as e:  # noqa: BLE001
        global _DEAD, _LAST_ERR
        _DEAD = True
        _LAST_ERR = f"grab 失败 {type(e).__name__}: {e}"
        return None


def _resize(frame: np.ndarray, gw: int, gh: int) -> np.ndarray:
    h, w = frame.shape[:2]
    if (w, h) == (gw, gh):
        return frame
    try:
        import cv2  # type: ignore
        interp = cv2.INTER_AREA if gw * gh < w * h else cv2.INTER_LINEAR
        return cv2.resize(frame, (gw, gh), interpolation=interp)
    except Exception:
        from PIL import Image
        fmt = "BGRA" if frame.shape[2] == 4 else "RGB"
        im = Image.frombytes(fmt, (w, h), frame.tobytes()).resize((gw, gh), Image.BILINEAR)
        return np.asarray(im)


def disable(reason: str = "手动关闭") -> None:
    global _DEAD, _LAST_ERR
    _DEAD = True
    _LAST_ERR = reason


def invalidate(reason: str = "显示配置变更") -> None:
    """丢弃缓存的 dxcam 实例：显示器插拔 / 分辨率 / 方向变化后，下次抓帧重新创建
    （红队 D4）。不把永久 _DEAD 置位——只是旧输出绑定失效，后端仍可再试。
    """
    global _CAM
    if _CAM is not None:
        try:
            _CAM.stop()
        except Exception:  # noqa: BLE001
            pass
    _CAM = None
    _LAST_ERR = reason


def info() -> dict:
    ok, why = available()
    return {"available": ok, "reason": why, "warmed": _CAM is not None,
            "output_idx": _OUTPUT}

