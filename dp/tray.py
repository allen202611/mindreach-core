# -*- coding: utf-8 -*-
"""常驻托盘 + 常驻光带 + 看门狗（三合一，一个进程）。

用户口径（2026-12-23）：
  * 屏幕上要**常驻一条光带**，一眼看见巧手在线；
  * 托盘右下角要有巧手图标，能看状态、能**手动退出巧手**；
  * 手动退出以后，看门狗**跟着停**，不许它把通道又拉起来；
  * 下次只有人主动点「唤醒巧手」才重新上线。

所以这里一个进程同时干三件事：
  1. 托盘图标（pystray）+ 菜单：状态 / 光带开关 / 重启通道 / 退出巧手；
  2. 常驻光带（`indicator.bar()`，主屏顶部 6px 呼吸，进程活着就一直亮）；
  3. 看门狗：每 45 秒看一眼微信通道（`dp.cli im run`），死了才拉起；
     一旦 `data/lifecycle/quit.flag` 存在（用户手动退出），**一次都不拉**。

退出链路（菜单「退出巧手」）：
  置 quit.flag → 关光带 → 杀通道进程 → 删托盘图标 → 本进程退出。
  之后开机项/看门狗读到 flag 都不会再起，直到用户点「唤醒巧手」。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import lifecycle
from .util import LOGDIR, ROOT, envelope, now_iso

LOG = LOGDIR / "tray.jsonl"
_MUTEX_NAME = "Local\\QiaoshouTraySingle"
_mutex_handle = None
_stop = threading.Event()


def _log(rec: dict) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": now_iso(), **rec}
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------- 微信通道进程

_PS_FIND = (
    "Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='pythonw.exe'\" | "
    "Where-Object { $_.CommandLine -match 'cli.*im run' } | "
    "ForEach-Object { \"$($_.ProcessId)\" }")


def _run_ps(cmd: str) -> list[str]:
    try:
        p = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                            "-Command", cmd], capture_output=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = (p.stdout or b"").decode("utf-8", "ignore")
        return [x.strip() for x in out.splitlines() if x.strip().isdigit()]
    except Exception:
        return []


def channel_pids() -> list[int]:
    """在跑的微信通道进程（`dp.cli im run`）PID。"""
    return [int(x) for x in _run_ps(_PS_FIND)]


_PS_SETTINGS = (
    "Get-CimInstance Win32_Process -Filter \"Name='powershell.exe' or Name='powershell_ise.exe' or Name='pwsh.exe'\" | "
    "Where-Object { $_.CommandLine -match 'settings\\.ps1' } | "
    "ForEach-Object { \"$($_.ProcessId)\" }")


def settings_pids() -> list[int]:
    """已经在跑的设置页（settings.ps1）进程（仅参考，判断以窗口为准）。"""
    return [int(x) for x in _run_ps(_PS_SETTINGS)]


_SETTINGS_TITLES = ("巧手 Mindreach 设置", "巧手设置", "设置", "Qiaoshou 设置")


def settings_windows() -> list[tuple[int, int]]:
    """已打开的设置页窗口 (hwnd, 面积)。

    为什么不靠进程判断：settings.ps1 的 WPF 窗口和启动它的 powershell 不是
    一一对应，实测会出现"窗口在、进程查不到"，于是连点就开出好几个窗口。
    以窗口为准才稳。
    """
    try:
        import ctypes
        from ctypes import wintypes
        u32 = ctypes.windll.user32
        out: list[tuple[int, int]] = []

        def _cb(h, _):
            try:
                if u32.IsWindowVisible(h):
                    n = u32.GetWindowTextLengthW(h)
                    if n:
                        buf = ctypes.create_unicode_buffer(n + 1)
                        u32.GetWindowTextW(h, buf, n + 1)
                        if buf.value.strip() in _SETTINGS_TITLES:
                            r = wintypes.RECT()
                            u32.GetWindowRect(h, ctypes.byref(r))
                            out.append((int(h), (r.right - r.left) * (r.bottom - r.top)))
            except Exception:
                pass
            return True

        u32.EnumWindows(ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p,
                                          ctypes.c_void_p)(_cb), None)
        return sorted(out, key=lambda x: -x[1])
    except Exception:
        return []


def start_channel() -> dict:
    try:
        from .boot import pull_up
        return pull_up(reason="tray-wake")
    except Exception as e:
        return {"ok": False, "msg": f"{type(e).__name__}: {e}"}


def stop_channel() -> dict:
    """杀微信通道进程。只杀命令行里带 `cli ... im run` 的，不碰别的 python。"""
    killed = []
    for pid in channel_pids():
        try:
            subprocess.run(["taskkill.exe", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            killed.append(pid)
        except Exception as e:
            _log({"event": "kill_fail", "pid": pid, "err": f"{type(e).__name__}: {e}"})
    return {"ok": True, "killed": killed}


# ---------------------------------------------------------------- 托盘

def _icon_image():
    # 优先用设计好的图标资源；缺文件时退回程序绘制的兜底图标
    try:
        from .util import ROOT  # noqa: PLC0415
        for name in ("icon_64.png", "icon_256.png", "icon_1024.png"):
            p = ROOT / "assets" / name
            if p.exists():
                from PIL import Image  # noqa: PLC0415
                return Image.open(p).convert("RGBA").resize((64, 64))
    except Exception:
        pass
    from PIL import Image, ImageDraw
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([4, 4, size - 5, size - 5], radius=14, fill=(18, 24, 32, 255),
                        outline=(43, 255, 136, 255), width=3)
    # 一只"手"的抽象：掌心圆 + 三根短指
    d.ellipse([20, 30, 44, 52], fill=(43, 255, 136, 255))
    for x in (24, 32, 40):
        d.rounded_rectangle([x - 3, 18, x + 3, 36], radius=3, fill=(43, 255, 136, 255))
    return img


class _App:
    def __init__(self, light_on: bool = True):
        self.light_on = light_on
        self.icon = None
        self._wd = None

    # ---- 光带
    def light(self, on: bool) -> dict:
        from . import indicator
        try:
            if on:
                st = indicator.bar("green", edge="top", monitor=0, thick=8)
            else:
                st = indicator.off()
            self.light_on = bool(on)
            _log({"event": "light", "on": bool(on), "ok": bool(st.get("ok"))})
            return st
        except Exception as e:
            _log({"event": "light_fail", "err": f"{type(e).__name__}: {e}"})
            return {"ok": False, "error": str(e)}

    # ---- 状态一句话
    def status_text(self) -> str:
        pids = channel_pids()
        q = lifecycle.state()
        return (f"通道：{'在线 ' + str(pids) if pids else '离线'}\n"
                f"光带：{'亮' if self.light_on else '灭'}\n"
                f"手动退出标记：{'有（看门狗已停）' if q.get('quit') else '无'}")

    def _notify(self, text: str) -> None:
        """不动系统气泡。

        2026-12-23 用户反馈：右下角老弹「巧手通道在线」还带提示音，是因为左键
        默认项挂在「状态」上、每点一次就 icon.notify 一次。现在状态只写日志 +
        改鼠标悬停提示，屏幕上一个气泡都不弹，也没声音。
        """
        _log({"event": "notify_silent", "text": text})
        try:
            if self.icon:
                first = text.splitlines()[0] if text else ""
                self.icon.title = f"巧手（{first}）"
        except Exception:
            pass

    # ---- 菜单动作
    def open_settings(self) -> dict:
        """左键点图标 → 打开唯一的交互页面（settings.ps1，WPF）。"""
        try:
            wins = settings_windows()
            if wins:
                import ctypes
                u32 = ctypes.windll.user32
                hwnd = wins[0][0]
                try:
                    if u32.IsIconic(hwnd):
                        u32.ShowWindow(hwnd, 9)       # SW_RESTORE
                    u32.SetForegroundWindow(hwnd)     # 已经在 → 提到前面，不再开窗
                except Exception:
                    pass
                _log({"event": "settings_open_skip", "why": "already_open", "hwnd": hwnd})
                return {"ok": True, "already": True}
            subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-File", str(ROOT / "settings.ps1")], cwd=str(ROOT),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            _log({"event": "settings_open"})
            return {"ok": True}
        except Exception as e:
            _log({"event": "settings_open_fail", "err": f"{type(e).__name__}: {e}"})
            return {"ok": False, "err": f"{type(e).__name__}: {e}"}

    def m_settings(self, *_):
        self.open_settings()

    def m_status(self, *_):
        _log({"event": "menu_status", "text": self.status_text()})
        self._notify(self.status_text())

    def m_toggle_light(self, *_):
        self.light(not self.light_on)
        self._notify("光带：" + ("亮" if self.light_on else "灭"))

    def m_restart_channel(self, *_):
        stop_channel()
        time.sleep(1.0)
        r = start_channel()
        _log({"event": "menu_restart", "res": r})
        self._notify("通道重启：" + ("成功" if r.get("ok") else str(r.get("code") or r.get("msg"))))

    def m_quit(self, *_):
        """退出巧手：置退出标记 → 关灯 → 停通道 → 托盘消失 → 本进程退出。"""
        try:
            import ctypes
            if ctypes.windll.user32.MessageBoxW(
                    0, "确定退出巧手？\n退出后微信通道与看门狗都会停，"
                       "需要时再点「唤醒巧手」。", "巧手", 4 | 0x40) != 6:   # 6=是
                return
        except Exception:
            pass
        lifecycle.mark_quit("tray")
        self.light(False)
        killed = stop_channel()
        _log({"event": "user_quit", "killed": killed.get("killed")})
        _stop.set()
        try:
            if self.icon:
                self.icon.stop()
        except Exception:
            pass
        os._exit(0)

    # ---- 看门狗
    def _watchdog(self):
        n = 0
        while not _stop.wait(45.0):
            n += 1
            try:
                if lifecycle.is_quit():
                    # 手动退出（可能是菜单点的，也可能是命令行 `dp tray quit` 置的）：
                    # 关灯、收图标、退出本进程——看门狗随之停。
                    _log({"event": "watchdog_seen_quit", "round": n})
                    self.light(False)
                    _stop.set()
                    try:
                        if self.icon:
                            self.icon.stop()
                    except Exception:
                        pass
                    return
                if not channel_pids():
                    r = start_channel()
                    _log({"event": "watchdog_pull", "round": n, "res": r})
            except Exception as e:
                _log({"event": "watchdog_err", "err": f"{type(e).__name__}: {e}"})

    def run(self, notify_at_start: bool = True) -> dict:
        import pystray
        self.light(self.light_on)
        t = threading.Thread(target=self._watchdog, name="qiaoshou-watchdog", daemon=True)
        t.start()
        self._wd = t
        menu = pystray.Menu(
            pystray.MenuItem("打开设置（左键）", self.m_settings, default=True),
            pystray.MenuItem("刷新状态", self.m_status),
            pystray.MenuItem("光带 开/关", self.m_toggle_light),
            pystray.MenuItem("重启微信通道", self.m_restart_channel),
            pystray.MenuItem("退出巧手", self.m_quit),
        )
        self.icon = pystray.Icon("qiaoshou", _icon_image(), "巧手（在线）", menu)
        _log({"event": "tray_start", "pids": channel_pids(),
              "quit_flag": lifecycle.state().get("quit")})
        self.icon.run()          # 阻塞到 icon.stop()
        return {"ok": True, "stopped": True}


# ---------------------------------------------------------------- CLI

def _single_instance() -> bool:
    """同一时间只允许一个托盘进程（再点一次唤醒不会冒出第二个图标）。"""
    global _mutex_handle
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        _mutex_handle = k32.CreateMutexW(None, False, _MUTEX_NAME)
        # 已存在时 CreateMutex 仍成功，靠 GetLastError()==183 判"别人已经拿着"
        if _mutex_handle and k32.GetLastError() == 183:
            return False
        return True
    except Exception:
        return True


def _status() -> dict:
    q = lifecycle.state()
    return envelope("tray.status", {
        "channel_pids": channel_pids(),
        "quit": q,
        "log": str(LOG),
    })


def cli(argv: list[str] | None = None) -> dict:
    import argparse
    p = argparse.ArgumentParser(prog="dp tray", add_help=True)
    sub = p.add_subparsers(dest="op")
    r = sub.add_parser("run")
    r.add_argument("--auto", action="store_true",
                   help="开机自启用：如果存在手动退出标记就直接退出，不点亮")
    r.add_argument("--no-light", action="store_true")
    sub.add_parser("status")
    sub.add_parser("quit")
    sub.add_parser("wake")
    sub.add_parser("settings")
    a = p.parse_args(argv or [])
    if a.op == "status":
        return _status()
    if a.op == "quit":
        lifecycle.mark_quit("cli")
        stop_channel()
        return envelope("tray.quit", {"quit": True})
    if a.op == "wake":
        lifecycle.clear_quit()
        start_channel()
        return envelope("tray.wake", {"quit": False})
    if a.op == "settings":
        _App().open_settings()
        return envelope("tray.settings", {"open": True, "pids": settings_pids()})

    # run
    if a.auto and lifecycle.is_quit():
        _log({"event": "auto_skip", "why": "quit_flag"})
        return envelope("tray.run", {"skipped": "quit_flag"})
    if not _single_instance():
        return envelope("tray.run", {"skipped": "already_running"})
    lifecycle.clear_quit()
    app = _App(light_on=not a.no_light)
    if not channel_pids():
        start_channel()
    try:
        app.run()
    finally:
        _stop.set()
    return envelope("tray.run", {"exit": True})


if __name__ == "__main__":
    print(json.dumps(cli(sys.argv[1:]), ensure_ascii=False, indent=2))
