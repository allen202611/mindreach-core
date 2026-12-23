# -*- coding: utf-8 -*-
"""巧手 Mindreach 统一入口：所有能力从这里出去，输出一行 JSON 或纯文本。

用法见 README.md；命令清单用 `qiaoshou info`（即 python -m dp.cli info）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path

if __package__ in (None, ""):  # 支持 python dp\cli.py 直接跑
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from dp.util import (VERSION, ROOT, CACHE, load_config, envelope, emit, Trace,  # noqa: E402
                         dpi_aware, Timer, LOGDIR, latest_trace, read_trace)
else:
    from .util import (VERSION, ROOT, CACHE, load_config, envelope, emit, Trace,  # noqa: E402
                       dpi_aware, Timer, LOGDIR, latest_trace, read_trace)

def _fail(cmd: str, code: str, msg: str, t: Timer | None = None) -> dict:
    return envelope(cmd, ok=False, code=code, msg=msg, ms=t.ms if t else None)

def _need(mod: str):
    """惰性导入子模块，缺文件时给出明确错误码而不是 traceback。"""
    try:
        return __import__(mod, fromlist=["*"])
    except Exception as e:
        raise RuntimeError(f"模块 {mod} 不可用: {e}") from e

# ---------------------------------------------------------------- info
def cmd_info(args, cfg) -> dict:
    data = {"version": VERSION, "root": str(ROOT), "python": sys.version.split()[0],
            "exe": sys.executable, "dpi": dpi_aware(),
            "config": str(ROOT / "config.json"), "logs": str(LOGDIR),
            "commands": ["info", "doctor", "monitors", "peek", "watch", "shot", "thumb",
                         "ocr", "find", "elements", "control", "uia", "run", "script",
                         "mode", "setup", "replay", "adshield", "mcp", "extras",
                         "routine", "storage", "record", "lift", "a11y",
                         "learn-target", "a11y-visual", "demo-pack", "teardown", "winlaunch"],
            "modules": {}}
    for name in ("capture", "perceive", "control", "uia_bridge", "safety", "planner",
                 "onboard", "trace_view", "adshield", "ocr", "match", "mcp_server",
                 "extras"):
        try:
            __import__(f"dp.{name}", fromlist=["*"])
            data["modules"][name] = "ok"
        except Exception as e:
            data["modules"][name] = f"MISSING: {type(e).__name__}: {e}"
    return envelope("info", data)

def cmd_extras(args, cfg) -> dict:
    """可选增强依赖现状：装了哪些、缺哪些、缺了会退化成什么。"""
    ex = _need("dp.extras")
    return envelope("extras", ex.probe())

def cmd_doctor(args, cfg) -> dict:
    """体检：屏幕、模块、模型、广告盾、日志，逐项给结论。"""
    dpi_aware()
    checks = []
    try:
        cap = _need("dp.capture")
        sc = cap.Screen(cfg["capture"])
        mons = sc.monitors()
        checks.append({"item": "显示器", "ok": True,
                       "detail": "; ".join(f"{m.get('device')} {m.get('rect')} 主屏={m.get('primary')}" for m in mons)})
        with Timer() as t:
            sc.grid()
        checks.append({"item": "抓屏", "ok": t.ms < 400, "detail": f"整屏灰度一帧 {t.ms:.0f}ms"})
    except Exception as e:
        checks.append({"item": "屏幕感知", "ok": False, "detail": f"{type(e).__name__}: {e}"})

    for name in ("dp.control", "dp.uia_bridge", "dp.safety", "dp.planner", "dp.adshield",
                 "dp.trace_view", "dp.ladder", "dp.l0"):
        try:
            mod = _need(name)
            extra = ""
            if name == "dp.uia_bridge" and hasattr(mod, "uia"):
                r = mod.uia("info", timeout=20)
                extra = "aiuia 在线" if r.get("ok") else f"aiuia 不可用({r.get('error')})"
            if name == "dp.l0":
                rep = mod.validate_all()
                extra = (f"{rep['rules']} 条规则，错误 {len(rep['errors'])}，"
                         f"警告 {len(rep['warnings'])}")
                checks.append({"item": name, "ok": bool(rep["ok"]), "detail": extra})
                continue
            checks.append({"item": name, "ok": True, "detail": extra or "已加载"})
        except Exception as e:
            checks.append({"item": name, "ok": False, "detail": f"{type(e).__name__}: {e}"})

    try:
        pl = _need("dp.planner")
        avail = pl.available(cfg["llm"]) if hasattr(pl, "available") else {"ok": None}
        checks.append({"item": "模型", "ok": bool(avail.get("ok")), "detail": avail})
    except Exception as e:
        checks.append({"item": "模型", "ok": False, "detail": f"{type(e).__name__}: {e}"})

    ok = sum(1 for c in checks if c["ok"])
    return envelope("doctor", {"checks": checks, "ok_count": ok, "total": len(checks),
                               "mode": cfg["safety"]["mode"],
                               "adshield_dry_run": cfg["adshield"]["dry_run"]})

# ---------------------------------------------------------------- 感知
def cmd_monitors(args, cfg) -> dict:
    cap = _need("dp.capture")
    return envelope("monitors", {"monitors": cap.Screen(cfg["capture"]).monitors()})

def cmd_peek(args, cfg) -> dict:
    per = _need("dp.perceive")
    p = per.Perceiver(cfg["capture"])
    with Timer() as t:
        fr = p.snapshot()
    text = p.describe(fr, style=args.style)
    data = {"text": text, "meta": {"ratio": fr.ratio, "changed": fr.changed,
                                   "bbox": fr.bbox, "cells": fr.cells[:12],
                                   "hash": fr.hash, "chars": len(text)}}
    if args.style == "clip":
        data["text"] = p.clip_text(fr)
    if args.save:
        data["thumb"] = p.save_thumb(fr)
    return envelope("peek", data, ms=t.ms)

def cmd_watch(args, cfg) -> dict:
    per = _need("dp.perceive")
    t = Trace("watch")
    p = per.Perceiver(cfg["capture"])
    frames, changes, cap_ms = 0, 0, []
    import time as _t
    end = None if not args.seconds else _t.time() + args.seconds
    while True:
        with Timer() as tt:
            fr = p.snapshot()
        cap_ms.append(tt.ms)
        frames += 1
        if fr.changed:
            changes += 1
            t.event("change", ratio=round(fr.ratio, 4), bbox=fr.bbox, cells=fr.cells[:6])
            if args.echo:
                print(f"[{frames}] 变化 {fr.ratio*100:.1f}% bbox={fr.bbox}", file=sys.stderr)
        if end and _t.time() >= end:
            break
        _t.sleep(args.interval)
    cap_ms.sort()
    return envelope("watch", {"frames": frames, "changes": changes,
                              "cap_ms_avg": round(sum(cap_ms) / max(len(cap_ms), 1), 1),
                              "cap_ms_p95": round(cap_ms[int(len(cap_ms) * 0.95)] if cap_ms else 0, 1),
                              "trace": str(t.path)})

def cmd_idle(args, cfg) -> dict:
    dl = _need("dp.idle")
    st = dl.cli_status(getattr(args, "need", 300.0))
    # 命令本身成功（查到了状态）；"能不能跑"放在 can_soak 字段里
    st["can_soak"] = st.pop("ok", False)
    return envelope("idle", st, ok=True)


def cmd_soak(args, cfg) -> dict:
    so = _need("dp.soak")
    fn = so.CASES.get(args.case)
    if not fn:
        return _fail("soak", "NO_CASE", f"没有这个用例：{args.case}")
    with Timer() as t:
        res = fn(n=args.n, interval=args.interval, allow_human=bool(args.allow_human),
                 self_input=bool(getattr(args, "self_input", False)))
    return envelope("soak", res, ok=bool(res.get("ok")),
                    code=res.get("code"), msg=res.get("msg"), ms=t.ms)


def cmd_glow(args, cfg) -> dict:
    """操作提示光：给别的 agent / 巧手自己用的可视标记（黄=别人在动，红=巧手在动）。"""
    ind = _need("dp.indicator")
    st = getattr(args, "state", None)
    if st == "standby":
        d = ind.standby_breath()
        return envelope("glow", {**d, "mode": "standby"})
    if st == "unattended":
        d = ind.unattended_red()
        return envelope("glow", {**d, "mode": "unattended"})
    if st == "yield":
        d = ind.yielding()
        return envelope("glow", {**d, "mode": "yield"})
    if args.action == "off":
        return envelope("glow", ind.off())
    if args.action == "status":
        return envelope("glow", ind.status())
    hwnd = None
    if args.window:
        hwnd = ind.find_window(args.window)
        if hwnd is None:
            return _fail("glow", "WINDOW_NOT_FOUND", f"没找到窗口：{args.window}")
    data = ind.pulse(args.color, hwnd=hwnd, hold=bool(args.hold), ttl=float(args.ttl),
                     force=True)
    data["mode"] = "on"
    return envelope("glow", data)


def cmd_thumb(args, cfg) -> dict:
    per = _need("dp.perceive")
    p = per.Perceiver(cfg["capture"])
    fr = p.snapshot()
    path = p.save_thumb(fr)
    return envelope("thumb", {"path": path, "ratio": fr.ratio, "hash": fr.hash})

def cmd_shot(args, cfg) -> dict:
    """高清整屏帧：落 PNG 到缓存目录，返回路径与尺寸，供外部大脑读图核对。"""
    cap = _need("dp.capture")
    sc = cap.Screen(cfg["capture"])
    png = sc.thumb_png(max_w=args.width or 1280)
    path = CACHE / "screens" / f"shot_{int(time.time() * 1000)}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)
    w = h = None
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(png))
        w, h = im.size
    except Exception:
        pass
    return envelope("shot", {"path": str(path), "width": w, "height": h,
                             "bytes": len(png)})

def _parse_rect(s):
    """把 "x,y,w,h" 解析成 [x,y,w,h]；空返回 None。"""
    if not s:
        return None
    parts = [p.strip() for p in str(s).split(",")]
    if len(parts) != 4:
        raise ValueError("--rect 要写成 x,y,w,h")
    return [int(float(p)) for p in parts]

def cmd_ocr(args, cfg) -> dict:
    """屏幕取字：默认整屏识别，返回每行文字与虚拟桌面坐标。"""
    ocr = _need("dp.ocr")
    with Timer() as t:
        try:
            if args.image:
                data = ocr.ocr_image(args.image, lang=args.lang)
            else:
                data = ocr.ocr_rect(cfg["capture"], rect=_parse_rect(args.rect),
                                    lang=args.lang, max_w=args.max_width,
                                    scale=args.scale)
        except ocr.OcrError as e:
            return _fail("ocr", e.code, str(e))
    lines = [{"text": ln.get("text"), "rect": ln.get("rect")}
             for ln in (data.get("lines") or [])]
    hits = []
    if args.grep:
        hits = ocr.find_text(args.grep, data, contains=not args.exact)
        lines = [{"text": h["text"], "rect": h["rect"], "center": h["center"]} for h in hits]
    return envelope("ocr", {"text": data.get("text"), "lang": data.get("lang"),
                            "lines": lines, "count": len(lines),
                            "grep": args.grep, "hits": hits,
                            "region": data.get("region")}, ms=t.ms)

def cmd_find(args, cfg) -> dict:
    """模板匹配找图：命中就能直接拿去 click。"""
    if not args.template:
        return _fail("find", "NO_TEMPLATE", "需要 --template 指向一张模板 PNG")
    m = _need("dp.match")
    with Timer() as t:
        try:
            res = m.find_on_screen(cfg["capture"], args.template, rect=_parse_rect(args.rect),
                                   threshold=args.threshold, max_results=args.max,
                                   max_w=args.max_width)
        except FileNotFoundError:
            return _fail("find", "NO_FILE", f"模板不存在: {args.template}")
        except ValueError as e:
            return _fail("find", "BAD_TEMPLATE", str(e))
    return envelope("find", res, ms=t.ms)

def _foreground_hwnd() -> int:
    import ctypes
    return int(ctypes.windll.user32.GetForegroundWindow())

def cmd_elements(args, cfg) -> dict:
    """UIA 元素清单：默认前台窗口，可按名称过滤，返回 name/aid/type/rect/path 等。

    --limit 只是"输出条数"，--max 才是"扫描节点上限"。别再拿 --limit 当扫描上限用，
    否则排在树后段的弹出菜单项会查不到，误判成"菜单没打开"。
    """
    br = _need("dp.uia_bridge")
    hwnd = args.hwnd or _foreground_hwnd()
    max_nodes = getattr(args, "max_nodes", 4000) or 4000
    r = br.uia(f"snapshot --hwnd {hwnd} --depth {args.depth} --max {max_nodes}",
               timeout=args.timeout)
    if not r.get("ok"):
        return envelope("elements", ok=False,
                        code=(r.get("error") or {}).get("code"),
                        msg=(r.get("error") or {}).get("msg"))
    nodes = (r.get("data") or {}).get("nodes") or []
    if args.filter:
        f = args.filter.lower()
        nodes = [n for n in nodes if f in (n.get("name") or "").lower()]
    slim = [{k: n.get(k) for k in ("name", "aid", "type", "class", "rect", "path",
                                    "enabled", "offscreen")} for n in nodes]
    if getattr(args, "limit", 0) and len(slim) > args.limit:
        slim = slim[:args.limit]
    try:
        rb = _need("dp.refs")
        book = rb.publish(hwnd, slim)
        led = rb.load(hwnd) or {}
        by_aid = {e.get("aid"): e.get("ref")
                  for e in (led.get("entries") or []) if e.get("aid")}
        by_name = {}
        for e in led.get("entries") or []:
            by_name.setdefault(e.get("name"), e.get("ref"))
        for n in slim:
            n["ref"] = by_aid.get(n.get("aid")) or by_name.get(n.get("name"))
    except Exception as e:
        book = {"error": f"{type(e).__name__}: {e}"}
    return envelope("elements", {"hwnd": hwnd, "count": len(slim),
                                 "nodes": slim, "refs": book.get("refs"),
                                 "refs_path": book.get("path"),
                                 "refs_error": book.get("error")})

# ---------------------------------------------------------------- 执行器
def _click_by_element(ctl, args) -> dict:
    """按 UIA 语义定位元素并点其矩形中心；定位失败/无矩形直接返回错误信封。"""
    br = _need("dp.uia_bridge")
    hwnd = args.hwnd or _foreground_hwnd()
    # limit 给 10：多匹配时把候选摊开，别悄悄点第一个（点错同名控件的经典事故）
    r = br.resolve(hwnd, name=args.name, aid=args.aid, contains=args.contains, limit=10)
    if not r.get("ok"):
        return _fail("control", (r.get("error") or {}).get("code") or "NOT_FOUND",
                     (r.get("error") or {}).get("msg") or "未定位到元素")
    d = r.get("data") or {}
    hit = d.get("hit") or {}
    cands = d.get("hits") or [hit]
    if args.dry_run:
        return envelope("control.click", {"dry_run": True, "hwnd": hwnd,
                                          "n": len(cands), "candidates": cands},
                        ok=True)
    rect = hit.get("rect")
    if not rect:
        return _fail("control", "NO_RECT", "元素没有包围矩形，无法落点")
    cx = int(round((rect[0] + rect[2]) / 2))
    cy = int(round((rect[1] + rect[3]) / 2))
    # 语义点击同样要过落点归属校验，必须把目标 hwnd 传下去（否则恒定 NO_TARGET）
    res = ctl.click(cx, cy, button=args.button, clicks=args.clicks, target_hwnd=hwnd)
    if isinstance(res, dict) and set(res) >= {"ok", "cmd"} and "data" in res:
        res = res.get("data")
    res = res or {}
    res["target"] = hit
    res["point"] = {"x": cx, "y": cy}
    if len(cands) > 1:
        # 不做硬失败（老脚本仍按第一个走），但必须把"其实有多个"说清楚
        res["ambiguous"] = {"n": len(cands),
                            "others": [{"name": x.get("name"), "rect": x.get("rect")}
                                       for x in cands[1:4]]}
    # 外壳 ok 必须跟着动作真伪：曾经这里恒 ok:true 而内层是 NO_TARGET，
    # Agent 会把"点空了"读成"点到了"——最危险的一类误判。
    return envelope("control.click", res, ok=bool(res.get("ok")) and not res.get("code"))

def _act_by_ref(args, cfg) -> dict:
    """按引用执行动作（闭环校验）：control act --ref e03 --op invoke。"""
    ac = _need("dp.act")
    return ac.act(hwnd=args.hwnd, ref=args.ref, aid=args.aid, name=args.name,
                  op=args.act_op or "click", value=args.value,
                  verify=not args.no_verify, wait_s=args.wait,
                  allow_no_change=args.allow_no_change, confirm=args.confirm,
                  cfg=cfg)

def cmd_control(args, cfg) -> dict:
    ctl = _need("dp.control")
    c = ctl.Control(cfg)
    op = args.op
    with Timer() as t:
        if op == "act":
            return _act_by_ref(args, cfg)
        if op == "click" and args.ref:
            args.act_op = args.act_op or "click"
            return _act_by_ref(args, cfg)
        if op == "click" and (args.aid or args.name):
            return _click_by_element(c, args)
        if op == "move":
            r = c.move(args.x, args.y)
        elif op == "click":
            # 落点归属校验必须拿到目标窗口，否则一律 NO_TARGET（0.15.0 口径）；
            # 以前这里漏传 args.hwnd，导致「坐标点击」对 Agent 完全不可用（2026-12-23 实测踩到）。
            r = c.click(args.x, args.y, button=args.button, clicks=args.clicks,
                        target_hwnd=args.hwnd)
        elif op == "scroll":
            r = c.scroll(args.dx, args.dy)
        elif op == "key":
            # 传了 --hwnd 就先在同一个进程里把目标窗口抢到前台再按键：
            # 分成两条命令时（focus → key）前台常被别的窗口弹回来，键盘就"发了但没人收"。
            if args.hwnd:
                c.window_focus(args.hwnd)
            r = c.key(args.keys)
        elif op == "type":
            if args.hwnd:
                c.window_focus(args.hwnd)
            r = c.type_text(args.text)
        elif op == "cursor":
            r = c.cursor()
        elif op == "windows":
            r = {"windows": c.window_list(args.filter)}
        elif op == "focus":
            r = c.window_focus(args.hwnd)
        elif op == "close":
            r = c.window_close(args.hwnd)
        elif op == "clipboard":
            if args.clipboard_text is not None:
                r = c.clipboard_set(args.clipboard_text)
            else:
                r = c.clipboard_get()
        elif op == "waitfor":
            r = c.waitfor(args.filter, args.timeout)
        elif op == "drag":
            # target_hwnd 传下去，drag 才能做"起点/终点族归属"校验；
            # 不传时纯坐标 drag 一律按 NO_TARGET 拒绝（0.15.0 起口径）。
            r = c.drag(args.x, args.y, args.x2, args.y2,
                       target_hwnd=args.hwnd)
        else:
            return _fail("control", "BAD_OP", f"未知操作 {op}")
    if isinstance(r, dict) and set(r) >= {"ok", "cmd"} and "data" in r:
        r = r.get("data")  # 执行器内部也用了信封，这里拆平给调用方
    # 拒绝路径必须让外层也看到失败：执行器把 ok/code 落在 data 里（如跨屏拦截），
    # 拆平后如果 data.ok 是 False，就把外层信封也置失败，避免"失败被当成成功"。
    if isinstance(r, dict) and r.get("ok") is False:
        return envelope(f"control.{op}", r, ok=False,
                        code=str(r.get("code") or "FAILED"),
                        msg=str(r.get("note") or r.get("reason") or ""),
                        ms=t.ms)
    return envelope(f"control.{op}", r, ms=t.ms)

def cmd_uia(args, cfg) -> dict:
    br = _need("dp.uia_bridge")
    # 只有真动手的动词才亮灯（snapshot/elements 只是读，不动屏幕）
    verb = (args.cmdline[0] if args.cmdline else "").lower()
    hwnd = None
    if verb in ("click", "invoke", "toggle", "select", "set", "type", "focus", "expand", "collapse"):
        for i, a in enumerate(args.cmdline):
            if a == "--hwnd" and i + 1 < len(args.cmdline):
                try:
                    hwnd = int(args.cmdline[i + 1], 0)
                except Exception:
                    hwnd = None
        try:
            from . import indicator
            indicator.mark(hwnd=hwnd, color="red")
        except Exception:
            pass
    with Timer() as t:
        r = br.uia(" ".join(args.cmdline), timeout=args.timeout)
    return envelope("uia", r, ok=bool(r.get("ok")), code=(r.get("error") or {}).get("code"),
                    msg=(r.get("error") or {}).get("msg"), ms=t.ms)

# ---------------------------------------------------------------- 规划执行
def cmd_run(args, cfg) -> dict:
    mode = args.mode or cfg["safety"]["mode"]
    cfg["safety"]["mode"] = mode
    if args.dry_run:
        cfg["safety"]["mode"] = "dry-run"
    pl = _need("dp.planner")
    pc = _need("dp.perceive")
    perceiver = None
    try:
        perceiver = pc.Perceiver(cfg["capture"])
    except Exception:
        perceiver = None   # 感知层不可用就退化为纯文本规划，不阻断 run
    with Timer() as t:
        res = pl.Planner(cfg, perceiver=perceiver).run(args.goal, max_steps=args.max_steps or None)
    if isinstance(res, dict) and set(res) >= {"ok", "cmd"} and "data" in res:
        res = {**res.get("data", {}), **({"error": res["error"]} if res.get("error") else {})}
    env = envelope("run", res, ok=bool(res.get("ok", True)),
                   code=(res.get("error") or {}).get("code"),
                   msg=(res.get("error") or {}).get("msg"), ms=t.ms)
    return env

def cmd_script(args, cfg) -> dict:
    """确定性执行：把行协议写进文件（或 --lines）交给安全门跑，不需要模型。"""
    mode = args.mode or cfg["safety"]["mode"]
    cfg["safety"]["mode"] = "dry-run" if args.dry_run else mode
    lines: list[str] = []
    if args.file:
        lines += Path(args.file).read_text(encoding="utf-8-sig").splitlines()
    if args.lines:
        lines += [s for s in args.lines.replace("|", "\n").splitlines()]
    if not lines:
        return _fail("script", "NO_LINES", "没有可执行的命令行（--file 或 --lines）")
    pl = _need("dp.planner")
    per = _need("dp.perceive")
    with Timer() as t:
        p = pl.Planner(cfg, perceiver=per.Perceiver(cfg["capture"]))
        res = p.run_script(lines, max_steps=args.max_steps or None)
    if isinstance(res, dict) and set(res) >= {"ok", "cmd"} and "data" in res:
        res = {**res.get("data", {}), **({"error": res["error"]} if res.get("error") else {})}
    return envelope("script", res, ok=bool(res.get("ok", True)),
                    code=(res.get("error") or {}).get("code"),
                    msg=(res.get("error") or {}).get("msg"), ms=t.ms)

def cmd_mode(args, cfg) -> dict:
    """改配置文件里的默认模式；切到可执行档位前先弹窗确认。"""
    p = ROOT / "config.json"
    cur = json.loads(p.read_text(encoding="utf-8-sig")) if p.exists() else {}
    old_mode = cur.get("safety", {}).get("mode") or cfg["safety"]["mode"]
    ob = _need("dp.onboard")
    decision = ob.confirm_mode_change(old_mode, args.mode)
    if not decision["approved"]:
        return _fail("mode", "MODE_DENIED", "切换权限档位未获确认，配置未改动")
    cur.setdefault("safety", {})["mode"] = args.mode
    p.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    return envelope("mode", {"mode": args.mode, "previous": old_mode,
                             "confirm": decision, "path": str(p)})

def cmd_setup(args, cfg) -> dict:
    """接入引导：模型供应商目录、当前模型状态、安全模式建议与步骤。"""
    ob = _need("dp.onboard")
    return envelope("setup", ob.model_guide(cfg))

# ---------------------------------------------------------------- 回放
def cmd_replay(args, cfg) -> dict:
    tv = _need("dp.trace_view")
    path = Path(args.path) if args.path else (latest_trace() or Path(""))
    if not str(path) or not path.exists():
        return _fail("replay", "NO_TRACE", "没有找到 JSONL 记录")
    if args.summary:
        return envelope("replay", tv.summary(path))
    return envelope("replay", {"lines": tv.replay(path, upto=args.upto, with_shots=args.shots)})

# ---------------------------------------------------------------- 广告盾
def cmd_adshield(args, cfg) -> dict:
    ad = _need("dp.adshield")
    trace = Trace("adshield")
    if args.live:
        cfg["adshield"]["dry_run"] = False
    if args.close:
        cfg["adshield"]["action"] = "close"
    shield = ad.AdShield(cfg["adshield"], trace=trace)
    if args.action == "scan":
        with Timer() as t:
            hits = shield.scan()
        return envelope("adshield.scan", {"hits": hits, "count": len(hits),
                                          "dry_run": cfg["adshield"]["dry_run"],
                                          "action": cfg["adshield"]["action"]}, ms=t.ms)
    if args.action == "audit":
        with Timer() as t:
            rows = shield.inspect_all()
        return envelope("adshield.audit", {"windows": rows, "count": len(rows)}, ms=t.ms)
    if args.action == "run":
        with Timer() as t:
            r = shield.run(seconds=args.seconds or None)
        return envelope("adshield.run", r, ms=t.ms)
    if args.action == "daemon":
        import threading
        PIDFILE.write_text(str(os.getpid()), encoding="utf-8")
        trace.event("daemon.start", pid=os.getpid(), dry_run=cfg["adshield"]["dry_run"],
                    action=cfg["adshield"]["action"])
        try:
            r = shield.run(seconds=None, stop_event=threading.Event())
        except KeyboardInterrupt:
            r = shield.stats()
        finally:
            PIDFILE.unlink(missing_ok=True)
            trace.event("daemon.stop", stats=r)
        return envelope("adshield.daemon", r)
    if args.action == "stop":
        return _stop_daemon()
    if args.action == "stats":
        return envelope("adshield.stats", shield.stats())
    return _fail("adshield", "BAD_OP", f"未知动作 {args.action}")

PIDFILE = LOGDIR / "adshield.pid"

def _stop_daemon() -> dict:
    if not PIDFILE.exists():
        return envelope("adshield.stop", {"stopped": False, "why": "没有运行中的守护进程"})
    try:
        pid = int(PIDFILE.read_text(encoding="utf-8").strip())
    except Exception:
        PIDFILE.unlink(missing_ok=True)
        return _fail("adshield.stop", "BAD_PID", "pid 文件损坏，已清理")
    import subprocess
    r = subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    PIDFILE.unlink(missing_ok=True)
    return envelope("adshield.stop", {"stopped": r.returncode == 0, "pid": pid,
                                      "out": (r.stdout or r.stderr or "").strip()[:120]})

# ---------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    # prog 是用户/Agent 在报错和使用说明里直接看到的那一行，必须是巧手，
    # 不能露出内部代号（以前这里写死 qiaoshou，用法报错就冒出旧名字）。
    p = argparse.ArgumentParser(prog="qiaoshou", description="巧手 Mindreach — Windows 本地电脑操控体")
    p.add_argument("--text", action="store_true", help="人类可读输出（默认 JSON 信封）")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("info")
    sub.add_parser("extras")
    sub.add_parser("doctor")

    sub.add_parser("monitors")

    pk = sub.add_parser("peek")
    pk.add_argument("--style", default="blocks", choices=["blocks", "clip"])
    pk.add_argument("--save", action="store_true", help="同时落一张缩略图")

    w = sub.add_parser("watch")
    w.add_argument("--seconds", type=float, default=10)
    w.add_argument("--interval", type=float, default=0.5)
    w.add_argument("--echo", action="store_true")

    sub.add_parser("thumb")

    c = sub.add_parser("control")
    c.add_argument("op", choices=["move", "click", "scroll", "key", "type", "cursor",
                                  "windows", "focus", "close", "drag", "act",
                                  "clipboard", "waitfor"])
    c.add_argument("x", nargs="?", type=int)
    c.add_argument("y", nargs="?", type=int)
    c.add_argument("--ref", help="elements 给出的引用号（e01…），按引用点击/操作并校验闭环")
    c.add_argument("--op", dest="act_op",
                   choices=["click", "invoke", "toggle", "select", "set", "expand",
                            "collapse", "focus"],
                   help="act 的具体动作（默认 click：先语义后坐标）")
    c.add_argument("--value", help="set 的赋值内容")
    c.add_argument("--no-verify", action="store_true", help="不校验界面变化（不推荐）")
    c.add_argument("--allow-no-change", action="store_true",
                   help="界面没变化也算成功（幂等动作，如 focus 已在前台）")
    c.add_argument("--confirm", action="store_true",
                   help="目标命中高危词（删除/支付/密码）时确认执行")
    c.add_argument("--dry-run", action="store_true",
                   help="只报告会点哪个元素（矩形/名称），不动手")
    c.add_argument("--wait", type=float, default=2.0, help="等待界面变化的秒数")
    c.add_argument("--x2", type=int)
    c.add_argument("--y2", type=int)
    c.add_argument("--dx", type=int, default=0)
    c.add_argument("--dy", type=int, default=0)
    c.add_argument("--button", default="left")
    c.add_argument("--clicks", type=int, default=1)
    c.add_argument("--keys")
    c.add_argument("--text")
    c.add_argument("--clipboard-text")
    c.add_argument("--filter")
    c.add_argument("--timeout", type=float, default=10.0)
    c.add_argument("--hwnd", type=int)
    c.add_argument("--aid")
    c.add_argument("--name")
    c.add_argument("--contains", action="store_true")
    c.add_argument("--human", action="store_true", help="输出人读文本")

    gl = sub.add_parser("glow", help="操作提示光：屏边荧光黄=别的 AI 在动屏幕，红=巧手自己在动")
    gl.add_argument("action", nargs="?", default="status", choices=["on", "off", "status"])
    gl.add_argument("--color", default="yellow", choices=["yellow", "red"],
                    help="yellow（默认，别人在操作）/ red（巧手自己操作）")
    gl.add_argument("--window", help="目标窗口：hwnd（十进制/0x 十六进制）或标题子串")
    gl.add_argument("--hold", action="store_true", help="长任务：保持亮着不自动淡出")
    gl.add_argument("--ttl", type=float, default=3.0, help="空闲多少秒后淡出（默认 3）")
    gl.add_argument("--state", choices=["standby", "unattended", "yield"],
                    help="三态语义灯：standby=待命呼吸 / unattended=无人值守常亮红 / "
                         "yield=人在用常亮黄（人在让路）")

    idlep = sub.add_parser("idle", help="空闲闸：判断人在不在，决定能不能动真机")
    idlep.add_argument("--need", type=float, default=300.0,
                       help="真机 soak 需要的连续空闲秒数（默认 300=5 分钟）")

    sk = sub.add_parser("soak", help="稳定性压测：同一动作重复 N 次，产出成功率/误命中/耗时/失败样本")
    sk.add_argument("case", nargs="?", default="click_button", choices=["click_button"])
    sk.add_argument("--n", type=int, default=200)
    sk.add_argument("--interval", type=float, default=0.6)
    sk.add_argument("--allow-human", action="store_true",
                    help="允许在有人在场时跑（默认禁止，白天不许真机压测）")
    sk.add_argument("--self-input", action="store_true",
                    help="压测自己发的键鼠会被 GetLastInputInfo 记成'有人在动'；"
                         "加这个开关只忽略'自己刚发的那一下'，人真动手仍然立刻让路（人回来优先）")

    e = sub.add_parser("elements")
    e.add_argument("--hwnd", type=int)
    e.add_argument("--filter")
    e.add_argument("--depth", type=int, default=30,
                   help="树的最大深度；豆包这类 Electron 应用要到 30 才把弹出菜单包进来（默认 8 会漏）")
    e.add_argument("--limit", type=int, default=0,
                   help="输出条数上限（0=不限，只管显示，不影响扫描范围）")
    e.add_argument("--max", dest="max_nodes", type=int, default=4000,
                   help="扫描节点上限；调小了会漏掉排在树后段的菜单项（踩过）")
    e.add_argument("--timeout", type=float, default=25)

    sh = sub.add_parser("shot")
    sh.add_argument("--width", type=int, default=1280)

    oc = sub.add_parser("ocr")
    oc.add_argument("--image", help="识别一张已有图片；省略则抓屏识别")
    oc.add_argument("--rect", help="识别区域 x,y,w,h（虚拟桌面物理像素）")
    oc.add_argument("--lang", default="zh-Hans-CN")
    oc.add_argument("--max-width", type=int, default=0, help="抓屏先缩到该宽度，0=原分辨率")
    oc.add_argument("--scale", type=float, default=2.0, help="识别前放大倍数，默认 2（小字更准，耗时翻倍）")
    oc.add_argument("--grep", help="只返回包含该关键词的行，并给出中心点")
    oc.add_argument("--exact", action="store_true", help="grep 用全等而非包含")

    fi = sub.add_parser("find")
    fi.add_argument("--template", help="模板 PNG 绝对路径")
    fi.add_argument("--rect", help="搜索区域 x,y,w,h")
    fi.add_argument("--threshold", type=float, default=0.85)
    fi.add_argument("--max", type=int, default=5)
    fi.add_argument("--max-width", type=int, default=0)

    u = sub.add_parser("uia")
    u.add_argument("cmdline", nargs=argparse.REMAINDER)
    u.add_argument("--timeout", type=float, default=25)

    r = sub.add_parser("run")
    r.add_argument("goal")
    r.add_argument("--mode", choices=["dry-run", "guide", "background", "drive"])
    r.add_argument("--max-steps", type=int, default=0)
    r.add_argument("--dry-run", action="store_true")

    m = sub.add_parser("mode")
    m.add_argument("mode", choices=["dry-run", "guide", "background", "drive"])

    sub.add_parser("setup")

    sc = sub.add_parser("script")
    sc.add_argument("--file", help="行协议文本文件（每行一条）")
    sc.add_argument("--lines", help='内联命令行，用 | 分隔，如 "open notepad|wait 1|type 你好"')
    sc.add_argument("--mode", choices=["dry-run", "guide", "background", "drive"])
    sc.add_argument("--dry-run", action="store_true")
    sc.add_argument("--max-steps", type=int, default=0)

    rp = sub.add_parser("replay")
    rp.add_argument("path", nargs="?")
    rp.add_argument("--summary", action="store_true")
    rp.add_argument("--upto", type=int)
    rp.add_argument("--shots", action="store_true")

    a = sub.add_parser("adshield")
    a.add_argument("action", nargs="?", default="scan",
                   choices=["scan", "audit", "run", "stats", "daemon", "stop"])
    a.add_argument("--seconds", type=float, default=0)
    a.add_argument("--live", action="store_true", help="本次真的动手（否则只记录）")
    a.add_argument("--close", action="store_true", help="用关闭代替隐藏")

    # 扩展子命令：参数原样透传给各模块的 cli(argv)，由模块自己解析。
    # 这样新模块（brain/mem/pack/svc/elevate）不用改本文件的命令表。
    for name, text in EXT_COMMANDS.items():
        ep = sub.add_parser(name, help=text)
        if name == "snapshot":
            # 带自己的开关，不靠 REMAINDER（否则首个参数是 --xxx 会被顶层判成未知参数）
            ep.add_argument("--out", help="顺手写出纯快照 JSON 的路径")
            ep.add_argument("--audit", type=int, default=5, help="审计条数，默认 5")
            continue
        ep.add_argument("rest", nargs=argparse.REMAINDER)
    return p

# 子命令 -> 模块；模块须提供 cli(argv: list[str]) -> dict（统一信封）
EXT_COMMANDS = {
    "brain": "外部大脑通道：本地 HTTP 服务（/health /tools /call），默认只绑 127.0.0.1",
    "askai": "求助大脑：本地搞不定就落求助单（ask/pending/answers），等 AI 回来给方案",
    "tray": "常驻托盘与光带：status/run/quit/wake（手动退出后看门狗随之停）",
    "mem": "持久记忆库：remember/recall/search/forget/kinds",
    "pack": "打包交付：env-report/requirements-check/make-launcher/check-delivery",
    "svc": "SYSTEM 服务管理：install/uninstall/start/stop/status（默认不安装）",
    "elevate": "安全桌面提权确认：status/enable/disable/request/audit/verify",
    "jobs": "作业通道（不弹 UAC）：status/arm/disarm/submit/result/audit/verify/drain",
    "l0": "L0 规则库：list/doctor/match/run/stats（零成本确定性规则）",
    "ladder": "分层总览与交接：status/l2-probe/l3-report（L0/L1/L2/L3）",
    "env": "部署前环境体检与修复：scan/report/fix/verify/guide（只读优先，修复写审计）",
    "tier": "权限档位与能力开关：status/set L0–L3/cap list|on|off（切档写审计）",
    "license": "商业授权：status/gate <feature>/usage/activate <码>/bind（离线验签，不联网）",
    "backer": "赞助者称号：status/tiers/redeem --code <感谢码>/clear（离线验签，不联网）",
    "consent": "同意范围与值守：status/run/once/mode/inspect/selftest/pause/resume/budget（设置页读数入口）",
    "policy": "知识库判定与回滚：status/kb/decide/pending/teach/actions/rollback/audit/verify/import/prune",
    "serve": "控制台本地 API：run/status/token/stop（只绑 127.0.0.1，带一次性 token）",
    "taskq": "无人值守任务队列：enqueue/list/worker/status/stop/drain/autostart（持久化+退避重试）",
    "svcexec": "服务代跑：run/list/tail/export/table（svc 动作由 LocalSystem 代跑，session 动作留会话）",
    "elevation": "静默提权窗口：status/open/close/heal/fixture（任务期开窗，结束还原）",
    "im": "IM 遥控通道：status/selftest/push/poll/table/audit（阶段1只接本地桥，无真实 IM）",
    "clean": "清单模式：status/scan/show/apply/undo/trash/expire（先出清单，确认才动手）",
    "auth": "接入授权：list/create/revoke/enable/rotate/who/audit（密钥+权限等级）",
    "profile": "应用图谱/磁盘画像（只读）：apps|disk",
    "prefs": "习惯/偏好/记忆自适应：status/observe/suggest/taste/set/correct/candidates/digest/drafts/export/clear",
    "a11y": "无障碍开关：status|大字模式|高对比|播报|焦点跟随",
    "boot": "自启/看门狗/自检/日报/唤醒：status/install/verify/watch/digest/wol/rtc/resume",
    "resmon": "资源占用持续采样：status|sample|report [--days N]|loop --interval S（超预算告警）",
    "kb": "本地知识库：stats/match/learn/import/rollback/teach（零 token 命中、待教清单）",
    "vault": "密码保险柜：status/unlock/lock/list/totp/fill/audit（fill 默认要人确认；备份文件变更自动重解）",
    "regress": "回归测试与知识库冷启动：run/seed/cases（改动必跑）",
    "telemetry": "事件流与分析：report/longtail/variants/fails/rephrase/scenes/consent/export/purge",
    "sense": "P1 统一元素树：providers/tree/find/check/resolve（只读接口，零截图）",
    "guard": "自我保护 T0–T2：status/init/verify/repair/watch/code/uninstall/disable/audit/audit export",
    "snapshot": "工作台快照：status --out snapshot.json（只读，导出运维台首页所需数据）",
    "routine": "固定流程（剧本）：list/show/run --live/audit（按控件名点，默认预演）",
    "storage": "存储治理：status/prune/optimize-images（默认 dry-run，--apply 才动手）",
    "record": "真人演示录制：start/stop/status/list（低级钩子事件 + 控件身份 + 结构指纹）",
    "lift": "录制抬升：把 events.jsonl 抬成语义剧本（routines/*.json，含等待条件与 expect）",
    "voice": "语音控制层（耳朵和嘴）：status/parse/say/answer/wav/listen/estop/lock",
    "learn-target": "教视觉模板：在竖屏窗口上框一次存档（记 DPI + 深浅色两套）",
    "a11y-visual": "视觉兜底定位：resolve / click（置信度<0.85 不点，点后回读）",
    "demo-pack": "演示包装：证据截图 → 带高亮框+字幕的 mp4（没 ffmpeg 时只出帧）",
    "teardown": "收工清场：check（查残留+主屏越界）/ apply（关掉记事本·探针·对话框，断言 notepad=0）",
    "winlaunch": "测试窗口拉起看门狗：--watch 常驻把越界窗口拉回竖屏 / --stop 停",
}

def _run_ext(name: str, argv: list[str], cfg: dict) -> dict:
    """把扩展子命令转发给对应模块；模块缺失/异常都转成信封，不外抛。"""
    mod = _need(f"dp.{EXT_MODULES[name]}")
    fn = getattr(mod, "cli", None)
    if not callable(fn):
        return _fail(name, "NO_CLI", f"模块 dp.{EXT_MODULES[name]} 未提供 cli(argv)")
    out = fn(list(argv or []))
    if not isinstance(out, dict):
        return _fail(name, "BAD_RETURN", f"{name} 返回了非信封对象: {type(out).__name__}")
    return out

EXT_MODULES = {"brain": "brain_server", "askai": "brain_ask", "tray": "tray", "backer": "backer", "consent": "consent", "policy": "policy", "mem": "memory", "pack": "pack",
               "svc": "service", "elevate": "elevate", "jobs": "jobs",
               "l0": "l0", "ladder": "cli_ladder", "env": "cli_env", "tier": "tier",
               "license": "license",
               "serve": "serve", "taskq": "taskq", "svcexec": "svc_exec",
               "elevation": "elevation_window", "im": "im",
               "sense": "sense.cli", "guard": "guard.cli", "snapshot": "snapshot",
               "clean": "hygiene", "auth": "auth", "telemetry": "telemetry",
               "kb": "kb", "regress": "regress", "boot": "boot", "a11y": "a11y", "profile": "profile",
               "prefs": "prefs", "resmon": "resmon", "routine": "routine",
               "storage": "storage", "record": "recorder", "lift": "lift",
               "vault": "vault",
               "voice": "voice.cli", "learn-target": "a11y_visual",
               "a11y-visual": "a11y_visual", "demo-pack": "demo_pack",
               "teardown": "teardown", "winlaunch": "winlaunch"}

def main(argv=None) -> int:
    # 控制台编码兜底：中文 Windows 默认 GBK，遇到无法编码的字符（如 sc.exe 输出里的
    # 替换符 U+FFFD）print 会抛 UnicodeEncodeError 把命令整体打断，这里改成 lossy 输出。
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(errors="replace")
        except Exception:
            pass
    argv = list(sys.argv[1:] if argv is None else argv)
    # `--text` 允许出现在任意位置（`qiaoshou peek --text` 与 `qiaoshou --text peek`
    # 等价）。argparse 的顶层选项默认只能前置，这里先把它挪到最前面。
    # 例外：`control` 子命令自己也有 --text（是要输入的正文），不能抢。
    _first_pos = next((a for a in argv if not a.startswith("-")), None)
    if "--text" in argv and _first_pos != "control":
        _rest = [a for a in argv if a != "--text"]
        argv = ["--text", *_rest]
    args = build_parser().parse_args(argv)
    if not args.cmd:
        args.cmd = "info"
    dpi_aware()
    cfg = load_config()
    table = {"info": cmd_info, "doctor": cmd_doctor, "monitors": cmd_monitors,
             "peek": cmd_peek, "watch": cmd_watch, "thumb": cmd_thumb,
             "shot": cmd_shot, "elements": cmd_elements,
             "ocr": cmd_ocr, "find": cmd_find, "extras": cmd_extras,
             "control": cmd_control, "uia": cmd_uia, "run": cmd_run,
             "script": cmd_script, "mode": cmd_mode, "setup": cmd_setup,
             "replay": cmd_replay, "adshield": cmd_adshield, "glow": cmd_glow,
             "idle": cmd_idle, "soak": cmd_soak}
    fn = table.get(args.cmd, cmd_info)
    with Timer() as t:
        try:
            if args.cmd in EXT_COMMANDS:
                rest = getattr(args, "rest", None)
                if rest is None:  # snapshot：自有开关，转成模块 argv
                    rest = []
                    if getattr(args, "out", None):
                        rest += ["--out", args.out]
                    rest += ["--audit", str(getattr(args, "audit", 5) or 5)]
                env = _run_ext(args.cmd, rest, cfg)
            else:
                env = fn(args, cfg)
        except Exception as e:
            env = _fail(args.cmd, "EXC", f"{type(e).__name__}: {e}")
            if os.environ.get("DP_DEBUG"):
                traceback.print_exc()
    if env.get("ms") is None:
        env["ms"] = round(t.ms, 1)
    # 人读输出只认 --human。以前拿 args.text 当开关，
    # 于是 `control type --text abc` 把"要打的字"误判成人读模式：输出退化成一个裸 data，
    # 连 ok 字段都没了（Agent 端会看成"打字成功但信封缺失"，2026-12-23 实测踩到）。
    if getattr(args, "human", False):
        print(_human(env))
    else:
        emit(env)
    return 0 if env.get("ok") else 1

def _human(env: dict) -> str:
    cmd = env.get("cmd", "")
    if not env.get("ok"):
        e = env.get("error") or {}
        return f"[{cmd}] 失败 {e.get('code')}: {e.get('msg')}"
    d = env.get("data") or {}
    if cmd == "peek":
        return d.get("text", "")
    if cmd == "doctor":
        lines = [f"巧手 Mindreach {VERSION} 体检（{d.get('ok_count')}/{d.get('total')} 通过，模式 {d.get('mode')}）"]
        for c in d["checks"]:
            mark = "OK " if c["ok"] else "!! "
            detail = c["detail"]
            if not isinstance(detail, str):
                detail = json.dumps(detail, ensure_ascii=False)
            lines.append(f" {mark}{c['item']}: {detail}")
        return "\n".join(lines)
    if cmd.startswith("voice.") and isinstance(d.get("text"), str):
        return d["text"]
    return json.dumps(d, ensure_ascii=False, indent=2)

if __name__ == "__main__":
    sys.exit(main())

