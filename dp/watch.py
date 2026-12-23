# -*- coding: utf-8 -*-
"""L1 感知层：用户态事件驱动，弹窗创建即被通知，不再靠截图轮询。

为什么是 SetWinEventHook 而不是 WH_CBT
-------------------------------------
* SetWinEventHook(WINEVENT_OUTOFCONTEXT) 是**系统替我们跨进程投递**的用户态通知：
  不注入、不改目标进程、不需要签名 DLL，普通用户态进程就能装。
* WH_CBT 要覆盖别的进程必须 `SetWindowsHookEx(WH_CBT, proc, hDll, 0)`，其中 hDll 是
  一个真 DLL，系统会把它注入到每个目标进程——那已经是 L2（注入）的代价了：与杀软
  冲突、位数/运行时匹配、注入失败就没有事件。所以本模块只做 WinEvent，不碰 CBT。
* 事件回调跑在系统投递线程里，**回调里只允许记 hwnd 入队**；任何一次超时都会让系统
  静默摘钩（这是 WinEvent 最容易踩的坑：代码看着没报错，从此再也收不到事件）。

失效与降级
----------
* `start()` 装不上钩子（服务会话、被策略拦、系统版本裁剪）返回 {"ok": False}，调用方
  退回轮询；`stats()["hook"]` 给出钩子句柄与已收事件数，供设置页显示"现在是哪一档在跑"。
* 钩子线程带消息泵；`stop()` 用 PostThreadMessage(WM_QUIT) 让它干净退出。
"""
from __future__ import annotations

import ctypes
import queue
import threading
import time
from ctypes import wintypes as wt

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_SYSTEM_ALERT = 0x0002
EVENT_SYSTEM_DIALOGSTART = 0x0010
EVENT_OBJECT_CREATE = 0x8000
EVENT_OBJECT_SHOW = 0x8002
EVENT_OBJECT_NAMECHANGE = 0x800C
EVENT_OBJECT_STATECHANGE = 0x800A

WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002
OBJID_WINDOW = 0
OBJID_CLIENT = -4
WM_QUIT = 0x0012

# 一次交给上层的最大事件条数；超过就说明桌面在抖，宁可丢旧的也别把队撑爆
MAX_QUEUE = 512

WinEventProc = ctypes.WINFUNCTYPE(
    None, wt.HANDLE, wt.DWORD, wt.HWND, wt.LONG, wt.LONG, wt.DWORD, wt.DWORD)


def _title_class(hwnd: int) -> tuple[str, str]:
    t = ctypes.create_unicode_buffer(512)
    c = ctypes.create_unicode_buffer(256)
    try:
        user32.GetWindowTextW(hwnd, t, 512)
        user32.GetClassNameW(hwnd, c, 256)
    except Exception:
        pass
    return t.value, c.value


class WinEventWatcher:
    """跨进程窗口事件源。线程里装钩子 + 跑消息泵，主线程从队列消费。"""

    def __init__(self, events: tuple = (EVENT_SYSTEM_ALERT, EVENT_SYSTEM_DIALOGSTART,
                                        EVENT_OBJECT_SHOW, EVENT_OBJECT_CREATE)):
        self.events = events
        self._q: queue.Queue = queue.Queue(maxsize=MAX_QUEUE)
        self._thread: threading.Thread | None = None
        self._tid = 0
        self._hooks: list[int] = []
        self._proc = None          # 回调对象必须保住引用，否则被 GC 后系统回调野指针
        self._started = threading.Event()
        self._stop = threading.Event()
        self._host = 0             # 事件循环所在线程 id，用于 PostThreadMessage
        self._seen = 0
        self._dropped = 0
        self._installed = False
        self._abort = 0
        self._last_events: dict[int, float] = {}

    # ---------- 生命周期 ----------
    def start(self) -> dict:
        if self._thread and self._thread.is_alive():
            return {"ok": True, "already": True, "hooks": self._hooks}
        self._thread = threading.Thread(target=self._run, name="dp-winevent", daemon=True)
        self._thread.start()
        self._started.wait(timeout=3.0)
        return {"ok": self._installed, "hooks": self._hooks,
                "events": [hex(e) for e in self.events]}

    def stop(self, join_s: float = 2.0) -> None:
        self._stop.set()
        if self._host:
            try:
                user32.PostThreadMessageW(self._host, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=join_s)

    # ---------- 内部 ----------
    def _callback(self, hHook, event, hwnd, idObject, idChild, _tid, _ms):
        """系统投递线程里执行：只做记录与入队，绝不判定、绝不截图。

        超时会让系统摘钩，所以这里连 GetWindowText 都放到消费侧做，这里只取 hwnd。
        """
        try:
            self._seen += 1
            if not hwnd:
                return
            if event in (EVENT_OBJECT_SHOW, EVENT_OBJECT_CREATE, EVENT_OBJECT_NAMECHANGE) \
                    and (idObject != OBJID_WINDOW or idChild != 0):
                return  # 子控件/文本变化不进队，否则一次重绘能刷出上百条
            rec = {"event": event, "hwnd": int(hwnd), "ts": time.time()}
            try:
                self._q.put_nowait(rec)
            except queue.Full:
                try:
                    self._q.get_nowait()
                    self._dropped += 1
                    self._q.put_nowait(rec)
                except Exception:
                    pass
        except Exception:
            pass

    def _run(self) -> None:
        self._host = kernel32.GetCurrentThreadId()
        self._proc = WinEventProc(self._callback)
        flags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS
        try:
            for ev in self.events:
                h = user32.SetWinEventHook(ev, ev, None, self._proc, 0, 0, flags)
                if h:
                    self._hooks.append(h)
            self._installed = bool(self._hooks)
        except Exception:
            self._installed = False
        self._started.set()
        if not self._installed:
            return

        msg = wt.MSG()
        while not self._stop.is_set():
            got = user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1)  # PM_REMOVE
            if got:
                if msg.message == WM_QUIT:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            else:
                time.sleep(0.02)
        for h in self._hooks:
            try:
                user32.UnhookWinEvent(h)
            except Exception:
                pass
        self._hooks = []

    # ---------- 对外 ----------
    def take(self, timeout: float | None = 2.0, limit: int = 64) -> list[dict]:
        """取一批事件（已去重）：同一 hwnd 在 3s 内只交一次，避免 SHOW+CREATE+NAME 三连。

        timeout=None 表示**一直阻塞到有事件**——空闲时进程完全睡在队列上，不耗 CPU。
        """
        out: list[dict] = []
        end = None if timeout is None else time.time() + max(0.0, timeout)
        while len(out) < limit:
            if end is None:
                # 无超时 = 先阻塞等第一条，之后只把队列里已有的取干，避免一次卡住
                wait = None if not out else 0.0
            else:
                wait = max(0.0, end - time.time())
                if wait <= 0:
                    break
            try:
                rec = self._q.get(timeout=wait) if wait is not None else self._q.get()
            except queue.Empty:
                break
            now = time.time()
            last = self._last_events.get(rec["hwnd"], 0.0)
            if now - last < 3.0:
                continue
            self._last_events[rec["hwnd"]] = now
            if len(self._last_events) > 500:
                self._last_events = {k: v for k, v in self._last_events.items()
                                     if now - v < 60}
            title, cls = _title_class(rec["hwnd"])
            out.append({**rec, "title": title, "class": cls})
        return out

    def stats(self) -> dict:
        return {"installed": self._installed, "hooks": len(self._hooks),
                "seen": self._seen, "dropped": self._dropped,
                "queued": self._q.qsize(), "thread_alive": bool(
                    self._thread and self._thread.is_alive())}

    def healthy(self) -> bool:
        """钩子还在、线程还活着。设置页用它显示"事件档在跑"还是"退回轮询"。"""
        return bool(self._installed and self._thread and self._thread.is_alive()
                    and self._hooks)


def probe(seconds: float = 2.0) -> dict:
    """装钩子、跑几秒、报告收到多少事件（桌面静止时 0 条也正常）。"""
    w = WinEventWatcher()
    r = w.start()
    t0 = time.time()
    total = 0
    while time.time() - t0 < max(0.5, seconds):
        evs = w.take(timeout=0.5)
        total += len(evs)
    st = w.stats()
    w.stop()
    return {"ok": bool(r.get("ok")), "installed": st["installed"],
            "hooks": st["hooks"], "events": st["seen"], "delivered": total,
            "dropped": st["dropped"], "seconds": round(time.time() - t0, 2)}


if __name__ == "__main__":
    import json
    print(json.dumps(probe(2.0), ensure_ascii=False, indent=2))
