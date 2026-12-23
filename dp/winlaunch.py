# -*- coding: utf-8 -*-
"""测试用窗口拉起器：**一律开在竖屏（工作区）内，绝不落到主屏**。

自检脚本原来直接 `subprocess.Popen(["notepad.exe"])`，新窗口会落在主屏（用户正在用的
那块），既挡人也不合"所有 GUI 测试窗口只在 x∈[-900,0)"这条现场纪律。这里把"拉起 →
认领窗口 → 搬进工作区"做成一个函数，自检脚本只调它。
"""
from __future__ import annotations

import subprocess
import time

from .control import Control
from .util import load_config

MARGIN = 20          # 距工作区左上角的留白
POLL_S = 0.35
TIMEOUT_S = 8.0

# 记事本判定：按**进程可执行文件名**判，不认界面语言
# （英文系统标题是「*哎 - Notepad」，中文才是「记事本」；按标题找，换台机器就一个都找不到）
NP_EXE = "notepad.exe"


def np_wins(ctl: Control | None = None, cfg: dict | None = None) -> list[dict]:
    """把记事本窗口找全：按 exe 判（语言无关），不看标题里有没有「记事本」。"""
    ctl = ctl or Control(cfg or load_config())
    return ctl.window_list({"exe": NP_EXE})


# ---------------------------------------------------------------- 归属台账
# 只有本工具拉起过的窗口才算"我的靶子"。收工清场只清台账里的，
# 用户自己的记事本（哪怕带未保存改动）永远不在台账里，因此永远不会被误关。

def _ledger_path():
    from .util import ROOT as _R
    return _R / "logs" / "winlaunch_owned.json"


def _ledger_read() -> list[dict]:
    import json
    p = _ledger_path()
    try:
        return json.loads(p.read_text(encoding="utf-8")) or []
    except Exception:  # noqa: BLE001
        return []


def _ledger_write(items: list[dict]) -> None:
    import json
    p = _ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def record_owned(hwnd: int, pid: int, exe: str, title: str = "") -> None:
    """把"我拉起的窗口"记进台账。teardown 只对这些 hwnd/pid 下手。"""
    items = _ledger_read()
    items.append({"hwnd": int(hwnd), "pid": int(pid), "exe": exe,
                  "title": (title or "")[:80], "ts": time.strftime("%Y-%m-%dT%H:%M:%S")})
    _ledger_write(items)


def owned() -> dict:
    """台账内容：{"hwnds": set, "pids": set, "items": [...]}。"""
    items = _ledger_read()
    return {"hwnds": {int(x["hwnd"]) for x in items if x.get("hwnd")},
            "pids": {int(x["pid"]) for x in items if x.get("pid")}, "items": items}


def forget_owned(hwnds: set[int] | None = None) -> None:
    """清台账（传 hwnds 就只删这些）。收工清场后调用。"""
    items = _ledger_read()
    if hwnds is None:
        _ledger_write([])
        return
    _ledger_write([x for x in items if int(x.get("hwnd") or 0) not in hwnds])


def workspace_rect(cfg: dict | None = None) -> list[int] | None:
    """返回工作区显示器的 [left, top, right, bottom]；一块屏都没有才返回 None。

    配置里点名的显示器优先（老用户的多屏分工仍照旧）。**没有配置时按运行时探测**：
      ① 单屏机器 → 就用这块屏（产品默认口径：一块屏也要能干活）；
      ② 多屏 → 优先非主屏的竖屏（副屏最大化）；
      ③ 再退到任意非主屏；
      ④ 最后才落到主屏。
    坐标一律来自 GetMonitorInfo 的实时结果，不写死任何数字。
    """
    cfg = cfg or load_config()
    names = (cfg.get("workspace") or {}).get("displays") or []
    ctl = Control(cfg)
    mons = ctl._monitors() or []
    if not mons:
        return None
    for m in mons:
        dev = str(m.get("device") or "")
        if names and any(n and n in dev for n in names):
            return list(m["rect"])
    if names:
        # 点名的屏不在了（换机/拔线）：退回自动探测，不停手
        pass
    if len(mons) == 1:
        return list(mons[0]["rect"])
    for m in mons:
        if not m.get("primary") and m.get("portrait"):
            return list(m["rect"])
    for m in mons:
        if not m.get("primary"):
            return list(m["rect"])
    return list(mons[0]["rect"])


def _find_new(exe_keys: list[str], before: set[int]) -> int | None:
    """认领新窗口。优先挑"空白新窗口"：Win11 记事本"恢复上次会话"会把旧标签一起拉起来，
    那些（标题带 * 或带旧文稿名）不该当靶子——否则会往用户的旧文稿里打字。"""
    ctl = Control(load_config())
    deadline = time.time() + TIMEOUT_S
    cands: list[dict] = []
    while time.time() < deadline:
        cands = [w for w in ctl.window_list()
                 if w["hwnd"] not in before
                 and any(k in str(w.get("exe") or "").lower() for k in exe_keys)
                 and (w.get("title") or "")]
        if cands:
            break
        time.sleep(POLL_S)
    if not cands:
        return None
    fresh = [w for w in cands if not (w.get("title") or "").startswith("*")]
    for w in fresh:
        t = (w.get("title") or "").lower()
        if "无标题" in t or "untitled" in t or t in ("记事本", "notepad"):
            return w["hwnd"]
    if fresh:
        return fresh[0]["hwnd"]
    return cands[0]["hwnd"]


def place_in_workspace(hwnd: int, cfg: dict | None = None,
                       want: tuple[int, int] | None = None) -> dict:
    """把窗口搬进工作区左上角并夹成不越界。工作区宽度/高度不够就缩窗口，绝不压在主屏上。"""
    cfg = cfg or load_config()
    wr = workspace_rect(cfg)
    if not wr:
        return {"ok": False, "code": "WORKSPACE_UNKNOWN",
                "msg": "配置里没有工作区显示器，不敢开窗（不往主屏放窗口）"}
    l, t, r, b = wr
    x, y = l + MARGIN, t + MARGIN
    max_w, max_h = (r - l) - 2 * MARGIN, (b - t) - 2 * MARGIN
    ctl = Control(cfg)
    res = ctl.window_move(hwnd, x, y)
    w = min(want[0], max_w) if want else None
    h = min(want[1], max_h) if want else None
    # 没给尺寸就按窗口当前尺寸裁：默认 1440 宽的记事本会压到主屏去
    cur = next((w0["rect"] for w0 in ctl.window_list() if w0["hwnd"] == hwnd), None)
    if cur:
        w = min(w or cur[2], max_w)
        h = min(h or cur[3], max_h)
        res = ctl.window_resize(hwnd, w, h) or res
        ctl.window_move(hwnd, x, y)
    return {"ok": bool(res.get("ok")), "rect": [x, y, w, h], "detail": res}


def launch(exe: str, args: list[str] | None = None,
           exe_keys: list[str] | None = None, cfg: dict | None = None,
           activate: bool = True, fresh: bool = True) -> dict:
    """拉起一个测试窗口并搬进工作区。返回 {ok, hwnd, pid, place}。

    activate=True 会把该窗口请到前台（关起门来打字用；窗口已在竖屏，不碰主屏）。
    """
    cfg = cfg or load_config()
    if not workspace_rect(cfg):
        return {"ok": False, "code": "WORKSPACE_UNKNOWN",
                "msg": "配置里没有工作区显示器，不敢开窗"}
    ctl = Control(cfg)
    before = {w["hwnd"] for w in ctl.window_list()}
    proc = subprocess.Popen([exe, *(args or [])])
    hwnd = _find_new(exe_keys or [exe.replace(".exe", "")], before)
    if not hwnd:
        return {"ok": False, "code": "NO_WINDOW", "pid": proc.pid,
                "msg": f"{exe} 起来了但没等到窗口"}
    place = place_in_workspace(hwnd, cfg)
    title = next((w0.get("title") or "" for w0 in ctl.window_list()
                  if w0["hwnd"] == hwnd), "")
    record_owned(hwnd, proc.pid, exe, title)   # 记进归属台账：只有这里记下的才允许被清场关掉
    if activate:
        import win32gui
        for _ in range(8):
            ctl.window_focus(hwnd)
            try:
                win32gui.SetForegroundWindow(hwnd)
            except Exception:  # noqa: BLE001
                pass
            if win32gui.GetForegroundWindow() == hwnd:
                break
            time.sleep(0.3)
    res = {"ok": place.get("ok", False), "hwnd": hwnd, "pid": proc.pid,
           "place": place}
    # 记事本会「恢复上次会话」，拉起来的常常是带旧内容/旧标签的：先清空，
    # 保证"输入后回读"这类断言从空白开始（只清台账里本工具自己拉起的窗口）。
    # 清空失败不改判 ok：它只是"让断言更好看"的便利步骤，窗口确实开起来/落位成功才算数。
    if fresh and exe.lower().endswith("notepad.exe"):
        res["clear"] = clear_scratch(hwnd, cfg)
    return res


def force_fg(hwnd: int, tries: int = 8) -> bool:
    """把目标窗口真正请到前台（AttachThreadInput + SetForegroundWindow + BringWindowToTop）。

    从后台进程直接 SetForegroundWindow 会被系统忽略，所以先附着到当前前台线程。
    返回是否成功——调用方必须拿到 True 才发键盘，否则键会打到别人窗口里。
    """
    import ctypes
    u32 = ctypes.windll.user32
    if u32.GetForegroundWindow() == hwnd:
        return True
    for _ in range(tries):
        try:
            fg = u32.GetForegroundWindow()
            fg_tid = u32.GetWindowThreadProcessId(fg, None)
            my_tid = ctypes.windll.kernel32.GetCurrentThreadId()
            u32.AttachThreadInput(my_tid, fg_tid, True)
            try:
                u32.SetForegroundWindow(hwnd)
                u32.BringWindowToTop(hwnd)
            finally:
                u32.AttachThreadInput(my_tid, fg_tid, False)
        except Exception:  # noqa: BLE001
            pass
        if u32.GetForegroundWindow() == hwnd:
            return True
        time.sleep(0.25)
    return u32.GetForegroundWindow() == hwnd


def clear_scratch(hwnd: int, cfg: dict | None = None) -> dict:
    """把测试靶子窗口清空，让每轮从空白开始。

    为什么需要：Win11 记事本会「恢复上次会话」，拉起来的窗口常常是带回旧标签的，
    旧内容会让"输入后回读==样本"这类断言假红。只清本工具自己拉起（台账里）的窗口，
    用户的窗口一个都不碰；拿不到前台就一个键都不发（宁可失败，别把按键打进终端）。
    """
    if hwnd not in owned():
        return {"ok": False, "code": "NOT_OWNED",
                "msg": "不在归属台账里，不敢清内容"}
    ctl = Control(cfg or load_config())
    if not force_fg(hwnd):
        # 抢前台被系统挡下时，退一步用"真点一下自己窗口"（真实点击会激活窗口）。
        cur = next((w0["rect"] for w0 in ctl.window_list() if w0["hwnd"] == hwnd), None)
        if cur:
            x, y, ww, hh = cur
            ctl.click(x + ww // 2, y + min(hh // 3, 120))
            time.sleep(0.4)
    if not force_fg(hwnd):
        return {"ok": False, "code": "NOT_FOREGROUND",
                "msg": "拿不到前台，没敢发按键"}
    for combo in ("CTRL+A", "DELETE"):
        d = ctl.key(combo)
        if d.get("ok") is False:
            return {"ok": False, "code": d.get("code", "KEY_FAIL"),
                    "msg": d.get("msg", "")}
    return {"ok": True, "code": None}


def notepad(path: str | None = None, cfg: dict | None = None,
            fresh: bool = True) -> dict:
    """fresh=True 时顺手清空文档（靶子窗口专用）。"""
    args = [path] if path else []
    return launch("notepad.exe", args, exe_keys=["notepad"], cfg=cfg, fresh=fresh)


def calc(cfg: dict | None = None) -> dict:
    return launch("calc.exe", [], exe_keys=["applicationframehost", "calculator"],
                  cfg=cfg)


def probe_app(script: str, cfg: dict | None = None) -> dict:
    """跑 _probe 下的 tkinter/pwsh 靶子，同样搬进工作区。"""
    cfg = cfg or load_config()
    if script.endswith(".ps1"):
        return launch("pwsh", ["-NoProfile", "-File", script],
                      exe_keys=["pwsh", "powershell"], cfg=cfg)
    return launch(getattr(__import__("sys"), "executable"), [script],
                  exe_keys=["python"], cfg=cfg)


# ---------------------------------------------------------------- 看门狗
def _pid_file():
    from .util import ROOT as _R
    return _R / "logs" / "winlaunch_watch.pid"


def watch(stop_file: str | None = None, every: float = 0.6) -> dict:
    """看门狗：持续把测试应用（记事本/探针）越界窗口拉回竖屏。自检跑的时候常驻。"""
    from . import teardown
    moved = 0
    t0 = time.time()
    while True:
        try:
            s = teardown.scan()
            for w in s["violations"]:
                place_in_workspace(w["hwnd"])
                moved += 1
        except Exception:  # noqa: BLE001  看门狗不许把自己搞死
            pass
        if stop_file and __import__("pathlib").Path(stop_file).exists():
            break
        if stop_file is None and time.time() - t0 > 3600:
            break
        time.sleep(every)
    return {"moved": moved}


def cli(argv: list[str]) -> dict:
    from .util import envelope
    if argv and argv[0] == "--watch":
        pidf = _pid_file()
        pidf.parent.mkdir(parents=True, exist_ok=True)
        stopf = pidf.with_suffix(".stop")
        stopf.unlink(missing_ok=True)
        pidf.write_text(str(__import__("os").getpid()), encoding="utf-8")
        r = watch(stop_file=str(stopf))
        pidf.unlink(missing_ok=True)
        return envelope("winlaunch.watch", r, ok=True)
    if argv and argv[0] == "--stop":
        import os
        pidf = _pid_file()
        pidf.with_suffix(".stop").write_text("1", encoding="utf-8")
        pid = int(pidf.read_text(encoding="utf-8")) if pidf.exists() else 0
        time.sleep(1.2)
        if pid:
            try:
                os.kill(pid, 9)
            except Exception:  # noqa: BLE001
                pass
        return envelope("winlaunch.stop", {"pid": pid}, ok=True)
    return envelope("winlaunch", ok=False, code="BAD_OP", msg="用法：--watch | --stop")
