# -*- coding: utf-8 -*-
"""物理急停（ESTOP）：长按某个键立即中止当前流程。

设计要点（不依赖语音、不依赖界面、不依赖屏幕）：
  * 触发键默认 ESC，长按 `hold_s`（默认 1.5 秒）即置急停；阈值可配置；
  * 停止标志落盘成文件，进程崩了下一次运行 `tripped()` 仍能读到；
  * 本模块只负责标志、按键监听与自测；**不改动 `dp/routine.py`**，
    是否在执行循环里检查 `tripped()` 由流程线负责接线。

对外函数：
  arm(key="ESC", hold_s=1.5, poll_s=0.05) -> dict   启动监听并清标志
  tripped() -> dict                                  读持久化标志（进程重启后仍有效）
  clear() -> dict                                    清除急停标志
  status() -> dict                                   监听是否在跑 + 标志详情

失败不抛异常，返回统一信封。
"""
from __future__ import annotations

import ctypes
import json
import threading
import time
from pathlib import Path

from .util import envelope, LOGDIR, now_iso

FLAG_PATH = LOGDIR / "estop.flag"

# 监听线程句柄与停止事件（模块级单例）
_lock = threading.Lock()
_thread: threading.Thread | None = None
_stop = threading.Event()
_config: dict = {"key": "ESC", "hold_s": 1.5, "poll_s": 0.05}

_VK = {"ESC": 0x1B, "ESCAPE": 0x1B, "SPACE": 0x20, "CTRL": 0x11, "ALT": 0x12}

user32 = ctypes.windll.user32


def _read() -> dict:
    try:
        if FLAG_PATH.exists():
            data = json.loads(FLAG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
            # 标志形状损坏：按已触发处理（fail-safe，宁可多停一次）
            return {"tripped": True, "at": None, "by": None, "error": "bad_shape"}
        return {"tripped": False, "at": None, "by": None}
    except Exception as e:
        # 标志损坏/不可读：按已触发处理，绝不当成"未触发"放行
        return {"tripped": True, "at": None, "by": None,
                "error": f"read_failed:{type(e).__name__}"}


def _write(state: dict) -> None:
    FLAG_PATH.parent.mkdir(parents=True, exist_ok=True)
    FLAG_PATH.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def _key_down(vk: int) -> bool:
    # GetAsyncKeyState 最高位为 1 表示键当前按下
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def _listener() -> None:
    vk = _VK.get(_config["key"].upper(), 0x1B)
    hold_s = float(_config["hold_s"])
    poll_s = float(_config["poll_s"])
    down_since: float | None = None
    while not _stop.is_set():
        if _key_down(vk):
            if down_since is None:
                down_since = time.monotonic()
            elif time.monotonic() - down_since >= hold_s:
                cur = _read()
                if not cur.get("tripped"):
                    _write({"tripped": True, "at": now_iso(),
                            "by": f"{_config['key']}_longpress"})
                down_since = None
        else:
            down_since = None
        _stop.wait(poll_s)


def arm(key: str = "ESC", hold_s: float = 1.5, poll_s: float = 0.05) -> dict:
    """启动急停监听并清除旧标志。重复调用会先停旧线程再重起。"""
    global _thread, _config, _stop
    with _lock:
        _stop.set()
        if _thread is not None:
            _thread.join(timeout=1.0)
        _config = {"key": str(key).upper(), "hold_s": float(hold_s),
                   "poll_s": float(poll_s)}
        _write({"tripped": False, "at": None, "by": None})
        _stop = threading.Event()
        _thread = threading.Thread(target=_listener, daemon=True,
                                   name="estop-listener")
        _thread.start()
    return envelope("estop.arm", {"listening": True, "config": _config})


def tripped() -> dict:
    """读持久化急停标志；进程重启后仍能读到上次未清除的急停。"""
    state = _read()
    return envelope("estop.tripped", {"tripped": bool(state.get("tripped")),
                                      "at": state.get("at"), "by": state.get("by")})


def trip(by: str = "im") -> dict:
    """外部触发急停（微信一句「停」/语音「停」/界面按钮）。

    只写标志，不动任何正在跑的动作线程——执行循环每步会自己读到并收手。
    """
    try:
        _write({"tripped": True, "at": now_iso(), "by": str(by or "im")})
        return envelope("estop.trip", {"tripped": True, "by": by})
    except Exception as e:
        return envelope("estop.trip", ok=False, code="TRIP_FAIL",
                        msg=f"写急停标志失败：{type(e).__name__}", data={"by": by})


def clear() -> dict:
    """清除急停标志（人工确认恢复后调用）。"""
    _write({"tripped": False, "at": None, "by": None})
    return envelope("estop.clear", {"tripped": False})


def status() -> dict:
    """监听线程是否在跑 + 标志详情（只读）。"""
    listening = bool(_thread is not None and _thread.is_alive())
    return envelope("estop.status", {"listening": listening,
                                      "config": _config, **_read()})
