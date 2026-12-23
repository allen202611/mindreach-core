# -*- coding: utf-8 -*-
"""肢体自检：证明「巧手是 Agent 的手和眼」这条链真的活着。

为什么要有它：
  0.15.0 起给所有点击加了落点归属校验（target_hwnd 必须对），
  结果坐标点击和语义点击都被悄悄打死——外壳还是 ok:true，里面是 NO_TARGET。
  更阴的是 CLI 每次都是新进程，自己的上一发点击会被当成"人回来了"，
  连点第二下就 HUMAN_TOOK_OVER。这三处都是"看起来能、实际不能"。
  所以验收必须：走真实 CLI 子进程 + 每步回读断言。

用法：
  dp regress limb            # 全套（自动起探针窗口，跑完关掉）
  dp regress limb --clicks 8
  dp regress limb --keep     # 跑完不关探针，方便人眼复看
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

from .util import ROOT, DATA

PROBE = ROOT / "_cache" / "probe_limb.py"
STATE = ROOT / "_cache" / "probe_state.json"
GEOM = ROOT / "_cache" / "probe_geom.json"
STOP = ROOT / "_cache" / "probe_stop.flag"
TITLE_KEY = "ProbeLimb"


def _cli(*args, timeout: int = 90) -> dict:
    """走真正的 CLI 子进程（这才是 Agent 调巧手的实际通道）。"""
    cmd = [sys.executable, "-X", "utf8", "-m", "dp.cli", *args]
    t0 = time.perf_counter()
    try:
        p = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, timeout=timeout)
        out = (p.stdout or b"").decode("utf-8", "replace").strip()
        if not out:
            err = (p.stderr or b"").decode("utf-8", "replace").strip()[:200]
            return {"ok": False, "error": {"code": "NO_OUTPUT", "msg": err},
                    "ms": round((time.perf_counter() - t0) * 1000, 1)}
        return json.loads(out)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": {"code": "TIMEOUT"},
                "ms": round((time.perf_counter() - t0) * 1000, 1)}
    except Exception as e:                              # noqa: BLE001
        return {"ok": False, "error": {"code": type(e).__name__, "msg": str(e)[:200]},
                "ms": round((time.perf_counter() - t0) * 1000, 1)}


def _geom() -> dict:
    """探针把自己控件的真实屏幕矩形写出来，我们照它点，不猜坐标。"""
    try:
        return json.loads(GEOM.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _center(rect, fallback):
    if rect and len(rect) == 4 and rect[2] and rect[3]:
        return int(rect[0]) + int(rect[2]) // 2, int(rect[1]) + int(rect[3]) // 2
    return fallback


def _st() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _count() -> int:
    try:
        return int(json.loads(STATE.read_text(encoding="utf-8")).get("count") or 0)
    except Exception:
        return -1


def _probe_window() -> dict | None:
    r = _cli("control", "windows", "--filter", TITLE_KEY)
    ws = ((r.get("data") or {}).get("windows") or []) if r.get("ok") else []
    return ws[0] if ws else None


def _launch_probe() -> None:
    try:
        STOP.unlink()
    except Exception:
        pass
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = pyw if pyw.exists() else Path(sys.executable)
    subprocess.Popen([str(exe), "-X", "utf8", str(PROBE)], cwd=str(ROOT),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def run(clicks: int = 5, keep: bool = False) -> dict:
    rows: list[dict] = []

    def add(name: str, ok: bool, ms: float, detail: str = "") -> None:
        rows.append({"step": name, "ok": bool(ok), "ms": round(ms, 1), "detail": detail})

    # 1. 感知：显示器
    r = _cli("monitors")
    n = len((r.get("data") or {}).get("monitors") or [])
    add("看屏幕几何(monitors)", r.get("ok") and n >= 1, r.get("ms", 0), f"{n} 个显示器")

    # 2. 感知：元素树来源
    r = _cli("sense", "providers")
    provs = [p.get("name") for p in ((r.get("data") or {}).get("providers") or []) if p.get("available")]
    add("元素树来源(sense)", r.get("ok") and bool(provs), r.get("ms", 0), ",".join(map(str, provs)))

    # 3. 清场：上一次跑挂了会留下探针窗口，两份叠在一起会让落点归属校验
    #    看到"上层是另一个探针"→ WINDOW_OCCLUDED，看起来像点击失灵（踩过）。
    for _w in ((_cli("control", "windows", "--filter", TITLE_KEY).get("data") or {}).get("windows") or []):
        _cli("control", "close", "--hwnd", str(_w.get("hwnd")))
    for _ in range(10):
        if not _probe_window():
            break
        time.sleep(0.3)

    # 4. 找目标窗口（没有就自己起探针）
    win = _probe_window()
    launched = False
    if not win:
        # 起之前把上一遍留下的状态/几何清掉：过期 geom 会让这一遍照旧坐标点，
        # 窗口位置一变就全丢（踩过：连跑第二遍莫名 11/14）
        for _f in (GEOM, STATE):
            try:
                _f.unlink()
            except Exception:
                pass
        t_launch = time.time()
        _launch_probe()
        launched = True
        for _ in range(20):
            time.sleep(0.5)
            win = _probe_window()
            if win:
                break
        # 再等它把控件真实几何写出来（最多 4s），没 geom 就先别往下点
        for _ in range(16):
            try:
                if GEOM.stat().st_mtime >= t_launch - 1:
                    break
            except Exception:
                pass
            time.sleep(0.25)
    add("找到目标窗口", bool(win), 0.0,
        (f"hwnd {win.get('hwnd')} rect {win.get('rect')}" if win else "起不来"))
    if not win:
        return {"ok": False, "pass": 0, "fail": len(rows), "rows": rows, "note": "探针窗口没起来"}

    hwnd = int(win["hwnd"])
    rect = list(win.get("rect") or [])
    rect_arg = ",".join(str(int(v)) for v in rect) if len(rect) == 4 else ""

    # 把目标窗口提到最前：竖屏上别的窗口压在上面时，
    # 落点归属校验会（正确地）拒点 → WINDOW_OCCLUDED，看起来像点击失灵。
    rf = _cli("control", "focus", "--hwnd", str(hwnd))
    time.sleep(0.4)
    add("把目标窗口提到最前(focus)", bool(rf.get("ok")), rf.get("ms", 0),
        "已置前" if rf.get("ok") else str((rf.get("error") or {}).get("code")))

    # 5. 感知：元素树（顺手把按钮矩形捞出来，点击坐标就不靠猜）
    r = _cli("elements", "--hwnd", str(hwnd))
    d = r.get("data") or {}
    nodes = int(d.get("count") or 0)
    btn = None
    for e in (d.get("elements") or d.get("nodes") or []):
        if str(e.get("type") or "").lower() == "button" and e.get("rect"):
            btn = e["rect"]
            break
    add("读元素树(elements)", r.get("ok") and nodes > 0, r.get("ms", 0),
        f"{nodes} 个节点" + (f"，按钮 rect {btn}" if btn else "，没抓到按钮矩形"))

    if btn:
        cx = int((btn[0] + btn[2]) / 2)
        cy = int((btn[1] + btn[3]) / 2)
    else:
        cx = int(rect[0] + rect[2] * 0.5)
        cy = int(rect[1] + rect[3] * 0.59)

    # 5. 动作：坐标点击 ×N + 逐次回读计数
    hit = 0
    base = _count()
    detail = []
    total_ms = 0.0
    for i in range(1, clicks + 1):
        rr = _cli("control", "click", str(cx), str(cy), "--hwnd", str(hwnd))
        total_ms += rr.get("ms", 0)
        time.sleep(0.6)
        st = _count()
        good = bool(rr.get("ok")) and st == base + i
        hit += 1 if good else 0
        if not good:
            detail.append(f"#{i}:{rr.get('error', {}).get('code') or 'MISS'} exp{base+i} got{st}")
    add(f"连点 {clicks} 次(坐标+回读)", hit == clicks, total_ms,
        f"{hit}/{clicks} 通过 " + " ".join(detail[:3]))

    # 键盘：先把窗口提到最前，再点输入框把键盘焦点真拿过来，最后按 Return
    # （Tab 会被 Tk 的焦点遍历吃掉，踩过；键盘事件只到"前台那个焦点控件"）
    # 显式 focus 不能省：连点之后前台常被别的窗口抢走，键盘会全空/只进半截
    g = _geom()
    ex, ey = _center(g.get("entry") or [], (cx, cy + 50))
    rf = _cli("control", "focus", "--hwnd", str(hwnd))
    time.sleep(0.2)
    rkc = _cli("control", "click", str(ex), str(ey), "--hwnd", str(hwnd))
    time.sleep(0.3)
    rk = _cli("control", "key", "--keys", "Return", "--hwnd", str(hwnd))
    time.sleep(0.5)
    add("键盘(key)", bool(rk.get("ok")) and _st().get("last_key") == "Return",
        rf.get("ms", 0) + rkc.get("ms", 0) + rk.get("ms", 0), f"last_key={_st().get('last_key')!r}")

    # 输入：同一个输入框里打 abc123，回读框内内容（同样先抢回前台）
    # 丢字是输入法的常态（框里只进了一两个字符）：按"已进的前缀"补打剩下的，最多补 3 轮
    target = "abc123"
    typed_total_ms = 0.0
    rt = {}
    for _try in range(3):
        _cli("control", "focus", "--hwnd", str(hwnd))
        time.sleep(0.2)
        got = str(_st().get("typed") or "")
        if got.endswith(target):
            break
        common = 0
        for a, b in zip(got, target):
            if a != b:
                break
            common += 1
        rest = target[common:] if common else target
        rt = _cli("control", "type", "--text", rest, "--hwnd", str(hwnd))
        typed_total_ms += rt.get("ms", 0)
        time.sleep(0.4)
        if _try == 2:
            break
    typed_ok = bool(rt.get("ok", True)) and str(_st().get("typed") or "").endswith(target)
    add("输入文字(type)", typed_ok, typed_total_ms, f"框内={_st().get('typed')!r}")

    # 滚动：滚轮必须真的到窗口
    _w0 = int(_st().get("wheel") or 0)
    rs = _cli("control", "scroll", "--dy", "-120")
    time.sleep(0.4)
    add("滚动(scroll)", bool(rs.get("ok")) and int(_st().get("wheel") or 0) != _w0,
        rs.get("ms", 0), f"wheel={_st().get('wheel')}")

    # 拖拽：起点在自己窗口里，横向拖 90px，回读拖动位移
    rx = int(cx + 60)
    ry = int(cy)
    rd = _cli("control", "drag", str(rx), str(ry), "--x2", str(rx + 90),
              "--y2", str(ry), "--hwnd", str(hwnd))
    time.sleep(0.4)
    dr = int(abs(int(_st().get("drag") or 0)))
    add("拖拽(drag)", bool(rd.get("ok")) and dr >= 40, rd.get("ms", 0), f"位移={dr}px")

    # 安全护栏：不给目标窗口的坐标点击必须被拒（证明它不会"瞎点"到别处）
    rgu = _cli("control", "click", str(cx), str(cy))
    bad = (not rgu.get("ok")) and str((rgu.get("error") or {}).get("code") or "") == "NO_TARGET"
    add("无目标拒点(NO_TARGET)", bad, rgu.get("ms", 0),
        "已拒绝" if bad else f"没拒绝：{rgu.get('error', {}).get('code')}")

    # 6. 感知：截图
    r = _cli("shot", "--width", "1280")
    add("截图(shot)", bool(r.get("ok")), r.get("ms", 0),
        Path(str((r.get("data") or {}).get("path") or "")).name)

    # 7. 感知：OCR 回读界面文字
    r = _cli("ocr", f"--rect={rect_arg}", "--grep", "已点击") if rect_arg else {"ok": False}
    hits = ((r.get("data") or {}).get("hits") or [])
    add("读界面文字(ocr)", r.get("ok") and bool(hits), r.get("ms", 0),
        (hits[0].get("text") if hits else "没读到"))

    # 8. 动作：按名字语义点击「关闭」，再回读窗口是否真的没了
    r = _cli("control", "click", "--hwnd", str(hwnd), "--name", "关闭")
    for _ in range(10):
        time.sleep(0.4)
        if not _probe_window():
            break
    gone = not _probe_window()
    # 以"效果"为验收标准：窗口真没了就算过。
    # （点关闭会让窗口当场销毁，UIA 收尾那一步可能报 ERROR——那是噪声，不是失败。）
    code = str((r.get("error") or {}).get("code") or "")
    add("语义点击关窗(--name)", gone, r.get("ms", 0),
        "窗口已关闭" if gone else f"窗口还在（{code or '没点到'}）")

    # 收尾
    if keep and not _probe_window():
        _launch_probe()
    if not keep and _probe_window():
        try:
            STOP.write_text("1", encoding="utf-8")
        except Exception:
            pass

    passed = sum(1 for x in rows if x["ok"])
    return {"ok": passed == len(rows), "pass": passed, "fail": len(rows) - passed,
            "rows": rows, "hwnd": hwnd, "launched": launched}
