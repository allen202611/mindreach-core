# -*- coding: utf-8 -*-
"""端到端自检：造一个"像广告"的窗口，跑通 判定 → 动作 → 审计 → 撤销。

两种跑法：
  * 脱机（默认 / DP_SAFE=1 / --offline）：只跑纯函数判定与审计链校验，
    不建窗口、不碰键鼠、不抓屏；
  * 真机（显式 --live）：建 topmost 自检窗口，跑通 PostMessage 关窗 → 记录 → 回滚。

为什么要有这个自检
------------------
policy 的自检只验判定（纯函数），consent 的只读自检只验"能看见窗口"。真正会出事的
是最后那一步：PostMessage 关窗、ShowWindow 隐藏、记录、撤销。这几步必须有一个
可以反复跑、又不会碰到客户真实窗口的用例。

做法（--live）：本进程用 Win32 建一个 topmost、无标题、类名 AdWnd 的窗口（命中知识
库里 class_blacklist 的 AdWnd 条目），并让它在收到 WM_CLOSE 时**隐藏而不是销毁**——
真实广告弹窗大多也这样，隐藏后还能被"撤销"恢复，正好用来验回滚。

跑法：
    .venv/Scripts/python.exe -X utf8 selftest_consent_act.py          # 脱机
    .venv/Scripts/python.exe -X utf8 selftest_consent_act.py --live  # 真机建窗
"""
import ctypes
import json
import os
import sys
import time
from ctypes import wintypes as wt

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
gdi32 = ctypes.windll.gdi32

WS_EX_TOPMOST = 0x8
WS_POPUP = 0x80000000
WS_VISIBLE = 0x10000000
WM_CLOSE = 0x00000000
WM_DESTROY = 0x0002

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_longlong, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON), ("hCursor", wt.HANDLE),
                ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                ("lpszClassName", wt.LPCWSTR)]


hwnd_holder = {"hwnd": 0}
_PROC = None   # 必须保活：回调对象被 GC 掉会让系统回调野指针，直接崩进程


def _wndproc(hwnd, msg, wparam, lparam):
    # 收到关闭请求时只隐藏，不销毁：这样才能验证"撤销"能把窗口恢复出来
    if msg == WM_CLOSE:
        user32.ShowWindow(hwnd, 0)
        return 0
    if msg == WM_DESTROY:
        user32.PostQuitMessage(0)
        return 0
    return user32.DefWindowProcW(hwnd, msg, wt.WPARAM(wparam), wt.LPARAM(lparam))


def make_fake_ad() -> int:
    global _PROC
    hinst = kernel32.GetModuleHandleW(None)
    proc = WNDPROC(_wndproc)
    _PROC = proc
    wc = WNDCLASSW()
    wc.style = 0
    wc.lpfnWndProc = proc
    wc.hInstance = hinst
    wc.lpszClassName = "AdWnd"     # 命中知识库 class_blacklist
    if not user32.RegisterClassW(ctypes.byref(wc)):
        err = ctypes.get_last_error()
        if err != 1410:  # 类已注册
            raise OSError(f"RegisterClassW 失败 err={err}")
    hwnd = user32.CreateWindowExW(
        WS_EX_TOPMOST, "AdWnd", "", WS_POPUP | WS_VISIBLE,
        200, 200, 420, 260, None, None, hinst, None)
    if not hwnd:
        raise OSError("CreateWindowExW 失败")
    gdi32.SetBkMode(0, 1)
    user32.ShowWindow(hwnd, 5)
    user32.UpdateWindow(hwnd)
    return hwnd


def offline_check() -> dict:
    """脱机：纯函数判定 + 审计链校验，不建窗口、不碰键鼠。"""
    from dp import policy

    out = {"steps": [], "mode": "offline"}
    # 合成无签名 + 顶置工具窗形态（推广弹窗典型特征），期望 deny/close
    f = {"title": "", "exe": "ad.exe", "class": "AdWnd", "signed": False,
         "exstyle": WS_EX_TOPMOST | 0x80, "rect": [0, 0, 420, 260]}
    r = policy.decide(f)
    out["steps"].append({"step": "decide", "state": r.get("state"),
                         "action": r.get("action"), "priority": r.get("priority"),
                         "reasons": r.get("reasons")})
    aud = policy.verify_audit()
    out["steps"].append({"step": "audit_chain", "ok": aud.get("ok"),
                         "count": aud.get("count")})
    out["ok"] = bool(r.get("state") == policy.STATE_DENY and aud.get("ok"))
    out["summary"] = {"判定命中": r.get("state") == policy.STATE_DENY,
                      "审计可校验": bool(aud.get("ok"))}
    return out


def live_check() -> int:
    sys.path.insert(0, ".")
    from dp import consent as consent_mod
    from dp import policy

    out = {"steps": [], "mode": "live"}
    hwnd = make_fake_ad()
    hwnd_holder["hwnd"] = hwnd
    # 让窗口消息先跑起来
    for _ in range(10):
        user32.PumpWaitingMessages() if hasattr(user32, "PumpWaitingMessages") else None
        time.sleep(0.02)
    out["steps"].append({"step": "create", "hwnd": hwnd,
                         "visible": bool(user32.IsWindowVisible(hwnd))})

    g = consent_mod.ConsentGuard()
    g.pcfg["mode"] = "kb"          # 强制动作档，自检不看配置
    g.pcfg["allow_click"] = False  # 自检窗口没有按钮，别去起 aiuia 进程
    g.pcfg["pause_until"] = 0
    w = consent_mod.describe(hwnd)
    out["steps"].append({"step": "describe", "ok": bool(w and w.get("exe")),
                         "class": (w or {}).get("class")})
    if not w:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1
    # 自检窗口刚建好必然是前台，而"前台不动手"是硬护栏（另有单测覆盖）。
    # 这里模拟真实场景：推广弹窗弹在你正在用的软件背后，不是前台。
    w["foreground"] = False

    r = g.handle(w, act=True)
    out["steps"].append({"step": "handle", "result": {k: r.get(k) for k in
                                                     ("state", "action", "done", "strikes")},
                         "verdict_prio": (r.get("verdict") or {}).get("priority"),
                         "entry": (r.get("verdict") or {}).get("entry_id")})
    time.sleep(0.2)
    visible_after = bool(user32.IsWindowVisible(hwnd))
    out["steps"].append({"step": "after_action", "visible": visible_after})
    acted = not visible_after

    aid = r.get("action_id")
    out["steps"].append({"step": "action_recorded", "id": aid,
                         "found": bool(aid and policy.find_action(aid))})
    aud = policy.verify_audit()
    out["steps"].append({"step": "audit", "ok": aud.get("ok"), "count": aud.get("count")})

    rb = policy.rollback(aid) if aid else {"ok": False}
    time.sleep(0.2)
    visible_back = bool(user32.IsWindowVisible(hwnd))
    out["steps"].append({"step": "rollback", "ok": rb.get("ok"),
                         "via": (rb.get("rollback") or {}).get("via"),
                         "visible_again": visible_back})

    # 清理：真正销毁自检窗口
    try:
        user32.DestroyWindow(hwnd)
    except Exception:
        pass

    out["ok"] = bool(acted and aid and visible_back)
    out["summary"] = {
        "判定命中": bool(r.get("verdict", {}).get("entry_id") or
                         (r.get("verdict") or {}).get("priority") in (20, 40)),
        "动作生效": acted, "记录可查": bool(aid and policy.find_action(aid)),
        "审计可校验": bool(aud.get("ok")), "撤销可恢复": visible_back,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["ok"] else 1


def main() -> int:
    live = "--live" in sys.argv
    safe = os.environ.get("DP_SAFE") == "1" or "--offline" in sys.argv
    if live and not safe:
        return live_check()
    out = offline_check()
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
