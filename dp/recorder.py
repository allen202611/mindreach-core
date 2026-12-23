# -*- coding: utf-8 -*-
"""第 4 条线 · 录制层：真人演示录制（record → lift → replay 的第一段）。

做什么：
  * 低级鼠标 / 键盘钩子（WH_MOUSE_LL / WH_KEYBOARD_LL），独立线程跑 GetMessage
    循环；钩子回调里只做"塞队列"，绝不在回调里查 UIA / 抓屏 / 写盘——
    回调拖慢会让系统鼠标卡顿。
  * 队列消费线程逐条做重活：光标下 UIA 元素身份、所属窗口、缩略图、结构指纹。
  * 数据只落本地 data/recordings/<id>/，不写 logs/（那是运行审计日志）。

硬约束（与线1/线2/线3 共享的铁律）：
  * 只录竖屏（非主屏）。事件坐标落在主屏区域直接丢弃，不记录主屏任何内容。
  * 不联网、不装软件、不改系统设置。
  * 定位 / UIA 查询调用 dp/uia_bridge，不在本模块重写。
    待线1 的新 API（resolve_multi / pattern 覆盖 / 回读校验）落地后切换入口；
    本模块只按现有签名调用。

入口（organizer 最后统一接进 cli.py，本模块自带 __main__）：
  python -m dp.recorder start --id notepad-demo [--hwnd N]
  python -m dp.recorder stop  [--id notepad-demo]
  python -m dp.recorder status
  python -m dp.recorder list
  python -m dp.recorder _worker --id <id>   # 内部：后台进程
"""
from __future__ import annotations

import argparse
import ctypes
import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from .util import ROOT, envelope, load_config, now_iso, safe_name

REC_DIR = ROOT / "data" / "recordings"
LOCK_FILE = REC_DIR / "_instance.lock"

# Win32 常量
WH_MOUSE_LL = 14
WH_KEYBOARD_LL = 13
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
GA_ROOT = 2
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000

MOD_VK = {0x10: "SHIFT", 0x11: "CTRL", 0x12: "ALT",
          0x5B: "WIN", 0x5C: "WIN",
          0xA0: "SHIFT", 0xA1: "SHIFT",      # LSHIFT / RSHIFT
          0xA2: "CTRL", 0xA3: "CTRL",        # LCONTROL / RCONTROL
          0xA4: "ALT", 0xA5: "ALT"}          # LMENU / RMENU

user32 = ctypes.windll.user32
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                  ctypes.c_void_p, ctypes.c_void_p]
user32.CallNextHookEx.restype = ctypes.c_long


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", POINT), ("mouseData", ctypes.c_ulong),
                ("flags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.c_void_p)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", ctypes.c_ulong), ("scanCode", ctypes.c_ulong),
                ("flags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.c_void_p)]


class MSG(ctypes.Structure):
    _fields_ = [("hwnd", ctypes.c_void_p), ("message", ctypes.c_ulong),
                ("wParam", ctypes.c_void_p), ("lParam", ctypes.c_void_p),
                ("time", ctypes.c_ulong), ("pt", POINT)]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_int,
                              ctypes.c_void_p, ctypes.c_void_p)


# ------------------------------------------------------------------ 屏幕区域
def _portrait_rect() -> list[int]:
    """竖屏（非主屏）物理矩形 [l, t, r, b]；枚举不到则退回约定的 -900 区域。

    注意：Control._monitors() 的 rect 已是 [l, t, r, b]（不是宽高），
    与 window_list 的 [l, t, w, h] 口径不同，这里直接透传。
    """
    try:
        from .control import Control
        c = Control(load_config())
        mons = [m for m in c._monitors() if not m.get("primary")]
        if mons:
            return [int(v) for v in mons[0]["rect"]]
    except Exception:
        pass
    return [-900, 0, 0, 1440]


def _in_rect(x: int, y: int, rect: list[int]) -> bool:
    l, t, r, b = rect
    return l <= x < r and t <= y < b


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_ulong), ("rc", RECT),
                ("rcWork", RECT), ("dwFlags", ctypes.c_ulong),
                ("szDevice", ctypes.c_wchar * 32)]


def _monitor_is_portrait(hmon: int, portrait: list[int]) -> bool:
    """该监视器是否就是竖屏（按矩形重合判断，不用 x<0 启发式——主屏边框可能溢出到 -8）。"""
    if not hmon:
        return False
    info = _MONITORINFOEXW()
    info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
    if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
        return False
    l, t, r, b = portrait
    return (info.rc.left == l and info.rc.top == t
            and info.rc.right == r and info.rc.bottom == b)


def _point_portrait(x: int, y: int, portrait: list[int]) -> bool:
    pt = POINT(x, y)
    return _monitor_is_portrait(user32.MonitorFromPoint(pt, 2), portrait)


def _window_portrait(hwnd: int, portrait: list[int]) -> bool:
    if not hwnd:
        return False
    return _monitor_is_portrait(user32.MonitorFromWindow(int(hwnd), 2), portrait)


# ------------------------------------------------------------------ 窗口归属
def _window_at(x: int, y: int) -> dict:
    """坐标下的顶层窗口：hwnd / title / exe / rect；拿不到就给空壳。"""
    import win32gui
    import win32process
    try:
        hwnd = win32gui.WindowFromPoint((x, y))
        hwnd = win32gui.GetAncestor(hwnd, GA_ROOT)
        title = win32gui.GetWindowText(hwnd) or ""
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        exe = ""
        try:
            from .control import Control
            exe = Control(load_config())._exe_name(pid)
        except Exception:
            exe = ""
        return {"hwnd": int(hwnd), "title": title, "exe": exe,
                "rect": [int(l), int(t), int(r), int(b)]}
    except Exception as e:
        return {"hwnd": 0, "title": "", "exe": "", "rect": [0, 0, 0, 0],
                "error": str(e)}


def _foreground_window() -> dict:
    try:
        import win32gui
        hwnd = int(user32.GetForegroundWindow())
        title = win32gui.GetWindowText(hwnd) or ""
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        return {"hwnd": hwnd, "title": title, "rect": [int(l), int(t), int(r), int(b)]}
    except Exception:
        return {"hwnd": 0, "title": "", "rect": [0, 0, 0, 0]}


# ------------------------------------------------------------------ 录制会话
class Recorder:
    """一次录制会话。钩子装在本线程（消息循环线程），重活交给消费线程。"""

    def __init__(self, rec_id: str, hwnd_filter: int | None = None):
        self.rec_id = safe_name(rec_id)
        self.dir = REC_DIR / self.rec_id
        self.thumbs = self.dir / "thumbs"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.thumbs.mkdir(parents=True, exist_ok=True)
        self.hwnd_filter = int(hwnd_filter) if hwnd_filter else None
        self.q: "queue.Queue[dict]" = queue.Queue(maxsize=2000)
        self._stop = threading.Event()
        self._hooks: list[int] = []
        self._seq = 0
        self._mods: dict[int, bool] = {}
        self._screen = None
        self._fp_dir: dict[int, str] = {}
        self.meta = {
            "id": self.rec_id,
            "started_at": now_iso(),
            "stopped_at": None,
            "monitor": _portrait_rect(),
            "hwnd_filter": self.hwnd_filter,
            "events": 0,
            "note": "本目录为录制原始数据，只存本地；敏感文本由 lift 层打码。",
        }
        self._write_meta()

    # ---- 元数据 / 落盘 ----
    def _write_meta(self) -> None:
        (self.dir / "meta.json").write_text(
            json.dumps(self.meta, ensure_ascii=False, indent=2), encoding="utf-8")

    def _append_event(self, rec: dict) -> None:
        self._seq += 1
        rec["seq"] = self._seq
        with (self.dir / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.meta["events"] = self._seq
        self._write_meta()

    # ---- 消费线程：重活都在这里 ----
    def _consumer_loop(self) -> None:
        from . import uistate
        from .capture import Screen
        self._screen = Screen(load_config()["capture"])
        portrait = self.meta["monitor"]
        while not self._stop.is_set() or not self.q.empty():
            try:
                raw = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self._consume(raw, uistate, portrait)
            except Exception as e:  # 单条坏事件不能拖垮整个录制
                self._append_event({"type": "consumer_error", "error": str(e),
                                    "raw": raw})
            finally:
                self.q.task_done()
        try:
            self._screen.close()
        except Exception:
            pass

    def _consume(self, raw: dict, uistate, portrait: list[int]) -> None:
        if raw["kind"] == "mouse":
            win = _window_at(raw["x"], raw["y"])
        else:
            # 键盘归属：优先取光标下窗口（前台锁被主屏全屏应用占住时，
            # GetForegroundWindow 会失真；光标位置更接近真实输入目标）。
            if raw.get("x") is not None:
                win = _window_at(raw["x"], raw["y"])
            else:
                win = _foreground_window()
        # 窗口过滤：指定 hwnd 时只收该窗口
        if self.hwnd_filter and win.get("hwnd") != self.hwnd_filter:
            return
        hwnd = int(win.get("hwnd") or 0)

        nodes = uistate.snapshot_nodes(hwnd) if hwnd else []
        fp = uistate.digest(nodes)
        element = self._element_at(raw, nodes) if hwnd else None
        labels = sorted({(n.get("name") or "").strip() for n in nodes
                         if (n.get("name") or "").strip()})
        # A6：录制即补锚点（kind/value/结构化线索/兄弟候选），供抬升层回读。
        anchor = self._anchor(element, nodes) if hwnd else {}

        thumb = self._thumb(win, portrait)
        rec = {
            "ts": now_iso(),
            "type": raw["type"],
            "x": raw.get("x"), "y": raw.get("y"),
            "button": raw.get("button"),
            "vk": raw.get("vk"), "scan": raw.get("scan"),
            "flags": raw.get("flags"),
            "mods": raw.get("mods"),
            "element": element,
            "anchor_kind": anchor.get("anchor_kind"),
            "anchor_value": anchor.get("anchor_value"),
            "anchor_ctx": anchor.get("anchor_ctx"),
            "siblings": anchor.get("siblings"),
            "window": win,
            "labels": labels,
            "fp": fp,
            "thumb": thumb,
        }
        self._append_event(rec)

    def _element_at(self, raw: dict, nodes: list[dict]) -> dict | None:
        """光标下最深的命中节点；返回身份字段子集，找不到返回 None。"""
        if raw["kind"] != "mouse":
            # 键盘事件：元素取当前焦点不易拿，留空，由 lift 按窗口默认控件处理
            return None
        x, y = raw["x"], raw["y"]
        best, best_area = None, None
        for n in nodes:
            rect = n.get("rect")
            if not rect or len(rect) != 4:
                continue
            l, t, r, b = (int(v) for v in rect)
            if not (l <= x < r and t <= y < b):
                continue
            if n.get("offscreen"):
                continue
            area = max(0, r - l) * max(0, b - t)
            if best is None or area < best_area:
                best, best_area = n, area
        if best is None:
            return None
        return {k: best.get(k) for k in ("name", "aid", "type", "class", "path",
                                         "rect", "enabled", "labeled_by",
                                         "tabindex")}

    def _anchor(self, element: dict | None, nodes: list[dict]) -> dict:
        """录制时补锚点：走 lift 四级兜底链，落 anchor_kind/anchor_value + 结构化线索。

        纯身份字段进事件；rect 不随锚点带出（坐标只留在录制原始数据）。
        """
        from . import lift
        eds = [n for n in nodes if lift.is_editable(n)]

        def _same(a: dict, b: dict) -> bool:
            return (str(a.get("aid") or "") == str(b.get("aid") or "")
                    and str(a.get("name") or "") == str(b.get("name") or ""))

        idx = -1
        if element:
            for i, n in enumerate(nodes):
                if _same(element, n):
                    idx = i
                    break
        label, prev_btn = "", ""
        if idx >= 0:
            for n in reversed(nodes[:idx]):
                t = str(n.get("type") or "")
                nm = str(n.get("name") or "").strip()
                if not nm:
                    continue
                if t == "Button" and not prev_btn:
                    prev_btn = nm
                elif t in ("Text", "Label", "Static") and not label:
                    label = nm
        ordinal = None
        if element:
            for j, n in enumerate(eds, 1):
                if _same(element, n):
                    ordinal = j
                    break
        ctx = {"anchor": {
            "label": label or None,
            "preceding_button": prev_btn or None,
            "tabindex": element.get("tabindex") if element else None,
            "ordinal": ordinal, "editable_count": len(eds)}}
        res = lift.resolve_anchor(element, candidates=eds, context=ctx)
        siblings = [{k: n.get(k) for k in
                     ("name", "aid", "type", "class", "path", "labeled_by",
                      "tabindex")} for n in eds]
        return {"anchor_kind": res["anchor_kind"],
                "anchor_value": res["anchor_value"],
                "anchor_ctx": ctx, "siblings": siblings}

    def _thumb(self, win: dict, portrait: list[int]) -> str | None:
        """窗口矩形 ∩ 竖屏区域的缩略图；退化区域不截图。"""
        rect = win.get("rect") or [0, 0, 0, 0]
        l, t, r, b = rect
        pl, pt, pr, pb = portrait
        cl, ct = max(l, pl), max(t, pt)
        cr, cb = min(r, pr), min(b, pb)
        if cr - cl < 8 or cb - ct < 8:
            return None
        try:
            png = self._screen.region_png([cl, ct, cr - cl, cb - ct], max_w=480)
            self._seq += 1
            name = f"{self._seq:04d}.png"
            (self.thumbs / name).write_bytes(png)
            return f"thumbs/{name}"
        except Exception:
            return None

    # ---- 钩子回调：只塞队列 ----
    def _mouse_cb(self, ncode, wparam, lparam):
        try:
            if ncode >= 0:
                info = MSLLHOOKSTRUCT.from_address(lparam)
                x, y = int(info.pt.x), int(info.pt.y)
                if _point_portrait(x, y, self.meta["monitor"]):
                    msg = int(wparam)
                    button = None
                    if msg in (WM_LBUTTONDOWN,):
                        button = "left"
                        etype = "mouse_down"
                    elif msg == WM_LBUTTONUP:
                        button = "left"
                        etype = "mouse_up"
                    elif msg == WM_RBUTTONDOWN:
                        button = "right"
                        etype = "mouse_down"
                    elif msg == WM_RBUTTONUP:
                        button = "right"
                        etype = "mouse_up"
                    elif msg == WM_MBUTTONDOWN:
                        button = "middle"
                        etype = "mouse_down"
                    elif msg == WM_MBUTTONUP:
                        button = "middle"
                        etype = "mouse_up"
                    elif msg == WM_MOUSEWHEEL:
                        etype = "wheel"
                    elif msg == WM_MOUSEMOVE:
                        # 纯移动不产生动作，且会刷屏队列 / 拖慢 UIA 快照，直接丢弃
                        return user32.CallNextHookEx(0, ncode, wparam, lparam)
                    else:
                        etype = "mouse_other"
                    self.q.put({"kind": "mouse", "type": etype, "x": x, "y": y,
                                "button": button, "flags": int(info.flags),
                                "scan": None, "vk": None, "mods": list(self._mods)},
                               block=False)
        except Exception:
            pass
        return user32.CallNextHookEx(0, ncode, wparam, lparam)

    def _key_cb(self, ncode, wparam, lparam):
        try:
            if ncode >= 0:
                info = KBDLLHOOKSTRUCT.from_address(lparam)
                vk, scan = int(info.vkCode), int(info.scanCode)
                msg = int(wparam)
                down = msg in (WM_KEYDOWN, WM_SYSKEYDOWN)
                # 修饰键状态先更新，再判断是否落盘；否则组合键按下时修饰键事件
                # 落在主屏被丢，后续按键就拿不到 mods
                if vk in MOD_VK:
                    self._mods[MOD_VK[vk]] = down
                pt = POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                if _point_portrait(pt.x, pt.y, self.meta["monitor"]):
                    etype = "key_down" if down else "key_up"
                    self.q.put({"kind": "key", "type": etype, "x": int(pt.x),
                                "y": int(pt.y), "button": None, "vk": vk,
                                "scan": scan, "flags": int(info.flags),
                                "mods": [m for m, d in self._mods.items() if d]},
                               block=False)
        except Exception:
            pass
        return user32.CallNextHookEx(0, ncode, wparam, lparam)

    # ---- 主循环（钩子必须装在跑消息循环的线程上）----
    def run(self) -> None:
        mouse_proc = HOOKPROC(self._mouse_cb)
        key_proc = HOOKPROC(self._key_cb)
        # 全局低级钩子：hMod 传 NULL（钩子过程在本进程内），dwThreadId=0
        self._hooks.append(user32.SetWindowsHookExW(WH_MOUSE_LL, mouse_proc, None, 0))
        self._hooks.append(user32.SetWindowsHookExW(WH_KEYBOARD_LL, key_proc, None, 0))
        consumer = threading.Thread(target=self._consumer_loop, daemon=True)
        consumer.start()

        msg = MSG()
        try:
            while not self._stop.is_set():
                # 阻塞取消息；无消息时线程挂起，不空转
                got = user32.GetMessageW(ctypes.byref(msg), 0, 0, 0)
                if got == 0 or got == -1:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._stop.set()
            for h in self._hooks:
                try:
                    user32.UnhookWindowsHookEx(h)
                except Exception:
                    pass
            consumer.join(timeout=2.0)
            self.meta["stopped_at"] = now_iso()
            self._write_meta()


# ------------------------------------------------------------------ 进程控制
def _read_lock() -> dict:
    if not LOCK_FILE.exists():
        return {}
    try:
        return json.loads(LOCK_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    ctypes.windll.kernel32.CloseHandle(h)
    return True


def _write_lock(pid: int, rec_id: str) -> None:
    LOCK_FILE.write_text(json.dumps({"pid": pid, "id": rec_id,
                                      "ts": now_iso()}, ensure_ascii=False),
                         encoding="utf-8")


def cmd_start(args: argparse.Namespace) -> dict:
    existing = _read_lock()
    if existing.get("pid") and _pid_alive(int(existing["pid"])):
        return envelope("recorder.start", ok=False, code="BUSY",
                        msg=f"已有录制会话在跑（id={existing.get('id')} pid={existing['pid']}）")
    rec_id = safe_name(args.id)
    outdir = REC_DIR / rec_id
    outdir.mkdir(parents=True, exist_ok=True)
    log = (outdir / "worker.log").open("a", encoding="utf-8")
    # 子进程用 pythonw（无控制台），避免父控制台关闭时子进程收到 CTRL_CLOSE 退出
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        exe = exe[:-len("python.exe")] + "pythonw.exe"
    if not Path(exe).exists():
        exe = sys.executable
    popen = subprocess.Popen(
        [exe, "-X", "utf8", "-m", "dp.recorder", "_worker", "--id", rec_id]
        + (["--hwnd", str(args.hwnd)] if args.hwnd else []),
        cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT,
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW,
        close_fds=True)
    # 等 worker 把 pidfile / meta 写出来
    for _ in range(20):
        time.sleep(0.2)
        lock = _read_lock()
        if lock.get("id") == rec_id and _pid_alive(int(lock.get("pid") or 0)):
            return envelope("recorder.start", {"id": rec_id, "pid": popen.pid,
                                               "dir": str(outdir)})
    return envelope("recorder.start", ok=False, code="WORKER_FAIL",
                    msg="录制后台进程未在 4s 内就绪，见 worker.log")


def cmd_stop(args: argparse.Namespace) -> dict:
    lock = _read_lock()
    pid = int(lock.get("pid") or 0)
    if not pid or not _pid_alive(pid):
        LOCK_FILE.unlink(missing_ok=True)
        return envelope("recorder.stop", {"stopped": False, "reason": "无在跑会话"})
    if args.id and lock.get("id") != args.id:
        return envelope("recorder.stop", ok=False, code="ID_MISMATCH",
                        msg=f"在跑会话是 {lock.get('id')}，与 --id {args.id} 不符")
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                   capture_output=True)
    time.sleep(0.3)
    LOCK_FILE.unlink(missing_ok=True)
    return envelope("recorder.stop", {"stopped": True, "pid": pid})


def cmd_status(_args: argparse.Namespace) -> dict:
    lock = _read_lock()
    pid = int(lock.get("pid") or 0)
    alive = _pid_alive(pid)
    body = {"running": alive, "lock": lock}
    if lock.get("id"):
        meta = REC_DIR / lock["id"] / "meta.json"
        if meta.exists():
            body["meta"] = json.loads(meta.read_text(encoding="utf-8"))
    return envelope("recorder.status", body)


def cmd_list(_args: argparse.Namespace) -> dict:
    items = []
    if REC_DIR.exists():
        for d in sorted(REC_DIR.iterdir()):
            m = d / "meta.json"
            if m.exists():
                try:
                    items.append(json.loads(m.read_text(encoding="utf-8")))
                except Exception as e:
                    items.append({"id": d.name, "error": str(e)})
    return envelope("recorder.list", {"dir": str(REC_DIR), "items": items})


def cmd_worker(args: argparse.Namespace) -> None:
    rec = Recorder(args.id, hwnd_filter=args.hwnd)
    _write_lock(ctypes.windll.kernel32.GetCurrentProcessId(), rec.rec_id)
    try:
        rec.run()
    finally:
        LOCK_FILE.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> dict:
    p = argparse.ArgumentParser(prog="dp.recorder")
    sub = p.add_subparsers(dest="op", required=True)
    s = sub.add_parser("start")
    s.add_argument("--id", required=True)
    s.add_argument("--hwnd", type=int, default=None)
    st = sub.add_parser("stop")
    st.add_argument("--id", default=None)
    sub.add_parser("status")
    sub.add_parser("list")
    w = sub.add_parser("_worker")
    w.add_argument("--id", required=True)
    w.add_argument("--hwnd", type=int, default=None)
    args = p.parse_args(argv)

    if args.op == "start":
        return cmd_start(args)
    if args.op == "stop":
        return cmd_stop(args)
    if args.op == "status":
        return cmd_status(args)
    if args.op == "list":
        return cmd_list(args)
    if args.op == "_worker":
        cmd_worker(args)
        return envelope("recorder.worker", {"ok": True})
    return envelope("recorder", ok=False, code="BAD_OP", msg=f"未知命令 {args.op}")


def cli(argv: list[str]) -> dict:
    """统一入口适配：复用 main 的参数解析，返回信封而不是打印。

    argparse 解析失败（SystemExit）或运行期异常都转成 ok=False 信封，不外抛。
    """
    try:
        return main(argv)
    except SystemExit as e:
        return envelope("record", ok=False, code="ARG_FAIL",
                        msg=f"参数解析退出（code={e.code}）")
    except Exception as e:
        return envelope("record", ok=False, code="ERROR", msg=str(e))


if __name__ == "__main__":
    out = cli(sys.argv[1:])
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(0 if out.get("ok") else 1)
