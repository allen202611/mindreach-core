# -*- coding: utf-8 -*-
"""进程内 UIA 事件订阅加速层（可选；不可用时零回归回退指纹轮询）。

为什么有这一层：
  旧桥是「一次性子进程 aiuia.cmd」架构，进程退出后无法持有 UIA 事件回调，
  所以等待只能靠结构指纹轮询 + 指数退避（见 a11y_wait）。本模块在**本进程内**
  用 comtypes 直接挂 UIA 事件订阅：StructureChanged / PropertyChanged /
  FocusChanged / Invoke / Selection / RangeValue / TextEditChanged，
  事件到了就提前唤醒等待，超时仍回退既有指纹轮询，行为与旧路径完全一致。

纪律（与 AGENTS.md 三条铁律一致）：
  * 事件只用来「提前醒」，出现/消失的最终判定仍由快照回读给出，事件 alone 不算成功；
  * COM 回调里不做重活、不调可能再次进 COM 的复杂方法，只摘参数入队；
  * 任何 COM 初始化 / 订阅失败都被吞掉并标记 unavailable，调用方自动回落轮询，
    绝不因为事件层崩掉主流程。

环境开关：
  QIAOSHOU_UIA_EVENTS=0 强制关闭事件层（等同旧版纯轮询），排障/回归用。
"""
from __future__ import annotations

import os
import queue
import threading
import time
from collections import deque

from .util import envelope

# UIA 事件类别（与订阅的 sink 一一对应）
EVENT_KINDS = (
    "structure",     # StructureChanged：子树增删 / 重排
    "property",      # PropertyChanged：名称 / 启用态 / 状态位变化
    "focus",         # FocusChanged：键盘焦点移动
    "invoke",        # InvokePattern 被调用
    "selection",     # Selection / SelectionItem 选择变化
    "rangevalue",    # RangeValue 数值变化
    "text",          # TextEditChanged 文本编辑变化
)

# 属性变更订阅的属性白名单（只挂常用项，避免事件风暴）
_PROPERTY_IDS = (
    30005,  # UIA_NamePropertyId
    30002,  # UIA_AutomationIdPropertyId
    30010,  # UIA_IsEnabledPropertyId
    30015,  # UIA_ToggleToggleStatePropertyId
    30023,  # UIA_ValueValuePropertyId
)

_QUEUE_MAX = 500


class _Hub:
    """独占 COM 的后台线程；回调只往队列里塞纯 dict，不跨线程传 COM 对象。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ready = False
        self._error: str | None = None
        self._queued: deque[dict] = deque(maxlen=_QUEUE_MAX)
        self._subscriptions: list[str] = []
        self._uia = None
        self._root = None

    # ---- 生命周期 -------------------------------------------------------
    def start(self, hwnd: int = 0) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self._ready
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, args=(int(hwnd),), daemon=True,
                name="dp-a11y-events")
            self._thread.start()
            return True

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None:
            t.join(timeout=1.0)
        self._thread = None
        self._ready = False

    # ---- 后台 COM 线程 ---------------------------------------------------
    def _run(self, hwnd: int) -> None:
        try:
            import comtypes
            import comtypes.client
            comtypes.CoInitializeEx(0x2)  # APARTMENTTHREADED
            comtypes.client.GetModule("UIAutomationCore.dll")
            from comtypes.gen import UIAutomationClient as UIA  # type: ignore

            self._uia = comtypes.client.CreateObject("CUIAutomation.CUIAutomation")
            if hwnd:
                self._root = self._uia.ElementFromHandle(comtypes.wintypes.HWND(hwnd))
            else:
                self._root = self._uia.GetRootElement()

            sinks = self._build_sinks(UIA)
            scope = UIA.TreeScope_Subtree
            try:
                self._uia.AddStructureChangedEventHandler(self._root, scope, None, sinks["structure"])
                self._subscriptions.append("structure")
            except Exception as e:  # noqa: BLE001
                self._note("structure", e)
            try:
                self._uia.AddPropertyChangedEventHandler(
                    self._root, scope, None, list(_PROPERTY_IDS), sinks["property"])
                self._subscriptions.append("property")
            except Exception as e:  # noqa: BLE001
                self._note("property", e)
            try:
                self._uia.AddFocusChangedEventHandler(None, sinks["focus"])
                self._subscriptions.append("focus")
            except Exception as e:  # noqa: BLE001
                self._note("focus", e)

            self._ready = True
            while not self._stop.is_set():
                time.sleep(0.1)
        except Exception as e:  # noqa: BLE001
            self._error = f"{type(e).__name__}: {e}"
        finally:
            try:
                comtypes.CoUninitialize()
            except Exception:  # noqa: BLE001
                pass

    def _note(self, kind: str, err: Exception) -> None:
        self._queued.append({"kind": kind, "when": time.monotonic(),
                              "detail": {"error": f"{type(err).__name__}: {err}"}})

    def _build_sinks(self, UIA):
        hub = self

        class _StructureSink(UIA.IUIAutomationStructureChangedEventHandler):
            def HandleStructureChanged(self, sender, changeType, runtimeId):
                hub._push("structure", {"changeType": int(changeType or 0)})

        class _PropertySink(UIA.IUIAutomationPropertyChangedEventHandler):
            def HandlePropertyChanged(self, sender, propertyId, newValue):
                hub._push("property", {"propertyId": int(propertyId or 0)})

        class _FocusSink(UIA.IUIAutomationFocusChangedEventHandler):
            def HandleFocusChanged(self, sender):
                hub._push("focus", {})

        class _InvokeSink(UIA.IUIAutomationInvokePatternInvokedEventHandler):
            def HandleInvokePatternInvoked(self, sender):
                hub._push("invoke", {})

        class _SelectionSink(UIA.IUIAutomationSelectionPatternHandler):
            def HandleSelectionPatternEvent(self, sender):
                hub._push("selection", {})

        class _RangeSink(UIA.IUIAutomationRangeValuePatternChangedEventHandler):
            def HandleRangeValuePatternChanged(self, sender, changeType, newValue):
                hub._push("rangevalue", {"changeType": int(changeType or 0)})

        class _TextSink(UIA.IUIAutomationTextEditTextChangedEventHandler):
            def HandleTextEditTextChanged(self, sender, changeType, changedText):
                hub._push("text", {"changeType": int(changeType or 0)})

        return {"structure": _StructureSink(), "property": _PropertySink(),
                "focus": _FocusSink(), "invoke": _InvokeSink(),
                "selection": _SelectionSink(), "rangevalue": _RangeSink(),
                "text": _TextSink()}

    def _push(self, kind: str, detail: dict) -> None:
        try:
            self._queued.append({"kind": kind, "when": time.monotonic(), "detail": detail})
        except Exception:  # noqa: BLE001
            pass

    # ---- 对外读取 ---------------------------------------------------------
    def drain(self) -> list[dict]:
        out: list[dict] = []
        while self._queued:
            out.append(self._queued.popleft())
        return out

    def status(self) -> dict:
        return {
            "started": self._thread is not None,
            "ready": self._ready,
            "queued": len(self._queued),
            "subscriptions": list(self._subscriptions),
            "last_error": self._error,
        }


_state: dict[str, object] = {"hub": None, "probe": None}


def _probe() -> bool:
    """离线探测：comtypes 可导入即视为可用；真正的 COM 初始化在后台线程里做。"""
    if os.environ.get("QIAOSHOU_UIA_EVENTS") == "0":  # 历史标识，勿改（改了会断链）：环境变量名
        return False
    try:
        import comtypes  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def available() -> bool:
    if _state["probe"] is None:
        _state["probe"] = _probe()
    return bool(_state["probe"])


def _hub() -> _Hub | None:
    if not available():
        return None
    if _state["hub"] is None:
        h = _Hub()
        h.start()
        _state["hub"] = h
    return _state["hub"]


def status() -> dict:
    """事件层健康状态（只读）。供 CLI / 矩阵 / 自测读取。"""
    hub = _state["hub"]
    base = {"available": available(), "env_disabled": os.environ.get("QIAOSHOU_UIA_EVENTS") == "0"}  # 历史标识，勿改（改了会断链）：环境变量名
    if hub is None:
        base.update({"started": False, "ready": False, "queued": 0,
                     "subscriptions": [], "last_error": None})
    else:
        base.update(hub.status())
    return base


def stop() -> None:
    """拆掉后台 COM 线程（自测 / 退出时调用）。"""
    hub = _state["hub"]
    if hub is not None:
        hub.stop()


def wait_event(kind: str, match=None, timeout_s: float = 1.0) -> dict:
    """等一类事件；命中返回 {hit, event, waited_s, source}。

    match: callable(detail) -> bool；不给则同类事件即算命中。
    事件层不可用 / 未就绪时直接 hit=False、source="unavailable"，由调用方走轮询兜底。
    """
    t0 = time.monotonic()
    hub = _hub()
    if hub is None or not hub.status()["ready"]:
        return {"hit": False, "event": None,
                "waited_s": round(time.monotonic() - t0, 3),
                "source": "unavailable"}

    deadline = t0 + max(0.05, float(timeout_s))
    while time.monotonic() < deadline:
        for ev in hub.drain():
            if ev["kind"] != kind:
                continue
            if match is None or bool(match(ev.get("detail") or {})):
                return {"hit": True, "event": ev,
                        "waited_s": round(time.monotonic() - t0, 3),
                        "source": "event"}
        time.sleep(0.05)
    return {"hit": False, "event": None,
            "waited_s": round(time.monotonic() - t0, 3),
            "source": "timeout"}


def wait_appear(hwnd: int, name: str | None, aid: str | None,
                ctype: str | None, timeout_s: float, label: str,
                poll_fallback) -> dict:
    """等元素出现：事件优先唤醒，最终判定仍走快照回读；超时回退轮询兜底。

    poll_fallback: callable(timeout_s) -> 既有 a11y_wait 轮询信封（注入，避免循环 import）。
    返回信封 data 带 strategy / event / polls / waited_s / source。
    """
    event_deadline = min(float(timeout_s), 1.5)
    if available():
        ev = wait_event("structure", timeout_s=event_deadline)
        if ev["hit"]:
            # 事件只负责提前醒；出现与否交给快照兜底判定（不在事件回调里判）
            fb = poll_fallback(max(0.1, float(timeout_s) - ev["waited_s"]))
            data = fb.get("data") or {}
            data["strategy"] = "event_then_poll"
            data["event"] = True
            data["event_wait"] = ev
            fb["data"] = data
            return fb

    fb = poll_fallback(float(timeout_s))
    data = fb.get("data") or {}
    if not data.get("event"):
        data["strategy"] = "poll_fingerprint"
        data["event"] = False
        data["event_reason"] = "unavailable" if not available() else "event_timeout"
    fb["data"] = data
    return fb


def wait_gone(hwnd: int, name: str | None, aid: str | None,
              ctype: str | None, timeout_s: float, label: str,
              poll_fallback) -> dict:
    """等元素消失：结构事件优先，回退轮询（口径同 wait_appear）。"""
    event_deadline = min(float(timeout_s), 1.5)
    if available():
        ev = wait_event("structure", timeout_s=event_deadline)
        if ev["hit"]:
            fb = poll_fallback(max(0.1, float(timeout_s) - ev["waited_s"]))
            data = fb.get("data") or {}
            data["strategy"] = "event_then_poll"
            data["event"] = True
            data["event_wait"] = ev
            fb["data"] = data
            return fb

    fb = poll_fallback(float(timeout_s))
    data = fb.get("data") or {}
    if not data.get("event"):
        data["strategy"] = "poll_fingerprint"
        data["event"] = False
        data["event_reason"] = "unavailable" if not available() else "event_timeout"
    fb["data"] = data
    return fb


def status_envelope() -> dict:
    return envelope("a11y.events", status())
