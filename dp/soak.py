# -*- coding: utf-8 -*-
"""soak：稳定性压测（同一位置、同一动作重复 N 次），产出一份能看的报告。

这不是"再点一次看看"。用户 2026-12-20 定口径：没有下面四项产出的重复跑就是在扰人，禁止跑。

1. **成功率**：N 次成功 k 次、失败率多少（偶发失败才是 bug）。
2. **误命中**：点到非目标控件几次（宁可不点也不能点错）。
3. **耗时分布**：P50/P95/最大，看是否越跑越慢（句柄泄漏、UIA 缓存膨胀）。
4. **失败样本**：每次失败的 ``run_id`` + 截图 + 当时窗口/控件快照，可复现。

报告落 ``logs/soak/<ts>-<case>/report.json`` + ``report.md``，正文一句话结论。

另外两条硬约束：

* 开跑前必须过空闲闸（:mod:`dp.idle`）：`can_soak()` 通过才允许真机；跑的过程每步查
  ``should_yield()``，用户一回来立刻收手（当前一步做完就停，窗口全关）。
* 收工 ``teardown`` 必须为 0，并写进报告。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import idle

ROOT = Path(__file__).resolve().parent.parent
SOAK_DIR = ROOT / "logs" / "soak"


def pct(values: list[float], q: float) -> float:
    """线性插值百分位（避免 numpy 依赖，便于单测）。"""
    if not values:
        return 0.0
    xs = sorted(float(v) for v in values)
    if len(xs) == 1:
        return xs[0]
    pos = (len(xs) - 1) * max(0.0, min(1.0, q))
    lo, hi = int(pos), min(int(pos) + 1, len(xs) - 1)
    frac = pos - lo
    return xs[lo] + (xs[hi] - xs[lo]) * frac


def summarize(records: list[dict]) -> dict:
    """把逐次记录算成四项指标（纯函数，单测就测这个）。"""
    n = len(records)
    oks = [r for r in records if r.get("ok")]
    bad = [r for r in records if not r.get("ok")]
    mis = [r for r in records if r.get("mis_hit")]
    ms = [r.get("ms") or 0.0 for r in records]
    # 失败集中度：最后一个失败发生在第几次（用来报"集中在第 N 分钟后"）
    first_fail = bad[0]["i"] if bad else None
    last_fail = bad[-1]["i"] if bad else None
    return {
        "n": n,
        "ok": len(oks),
        "fail": len(bad),
        "success_rate": round(len(oks) / n, 4) if n else 0.0,
        "mis_hits": len(mis),
        "ms_p50": round(pct(ms, 0.50), 1),
        "ms_p95": round(pct(ms, 0.95), 1),
        "ms_max": round(max(ms), 1) if ms else 0.0,
        "fail_codes": sorted({(r.get("code") or "?") for r in bad}),
        "first_fail_at": first_fail,
        "last_fail_at": last_fail,
        "fail_samples": [
            {"i": r.get("i"), "run_id": r.get("run_id"), "code": r.get("code"),
             "ms": round(r.get("ms") or 0.0, 1), "shot": r.get("shot"),
             "snapshot": r.get("snapshot"), "note": r.get("note")}
            for r in bad[:20]
        ],
    }


def one_line(stats: dict, case: str, yielded: bool = False) -> str:
    """一句话结论（报告开头那一行）。"""
    base = (f"{case}: {stats['n']} 次成功 {stats['ok']}"
            f"（成功率 {stats['success_rate'] * 100:.1f}%），误命中 {stats['mis_hits']} 次，"
            f"耗时 P50/P95/最大 = {stats['ms_p50']}/{stats['ms_p95']}/{stats['ms_max']} ms")
    if stats["fail"]:
        base += (f"，{stats['fail']} 次失败（{','.join(stats['fail_codes'])}），"
                 f"集中在第 {stats['first_fail_at']}–{stats['last_fail_at']} 次"
                 if stats["first_fail_at"] != stats["last_fail_at"]
                 else f"，{stats['fail']} 次失败（{','.join(stats['fail_codes'])}），"
                      f"首现于第 {stats['first_fail_at']} 次")
        base = base.replace(" 次，集中在第", " 次，集中在第")
    else:
        base += "，无失败"
    if yielded:
        base += "；中途用户返回，已让路提前收手"
    return base


def write_report(case: str, stats: dict, extra: dict | None = None,
                 out_dir: Path | None = None) -> dict:
    """落 report.json + report.md，返回两个绝对路径。"""
    ts = time.strftime("%Y%m%d-%H%M%S")
    d = Path(out_dir) if out_dir else (SOAK_DIR / f"{ts}-{case}")
    d.mkdir(parents=True, exist_ok=True)
    extra = extra or {}
    # 线十二：顺带记一份资源采样快照到报告；失败不影响 soak 主报告
    try:
        from . import resmon
        extra.setdefault("resmon", resmon.sample_once())
    except Exception:
        pass
    payload = {"case": case, "ts": ts, "stats": stats, **extra}
    rj = d / "report.json"
    rj.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [f"# soak · {case}", "",
              f"**结论**：{one_line(stats, case, bool(extra.get('yielded')))}", "",
              "## 四项指标", "",
              f"- 成功率：{stats['ok']}/{stats['n']}（{stats['success_rate'] * 100:.1f}%）",
              f"- 误命中：{stats['mis_hits']} 次",
              f"- 耗时：P50 {stats['ms_p50']} ms / P95 {stats['ms_p95']} ms / 最大 {stats['ms_max']} ms",
              f"- 失败样本：{len(stats['fail_samples'])} 条（详情见 report.json 的 stats.fail_samples）",
              ""]
    for k, v in extra.items():
        lines.append(f"- {k}：{v if not isinstance(v, (dict, list)) else json.dumps(v, ensure_ascii=False)}")
    if stats["fail_samples"]:
        lines += ["", "## 失败样本（前 20）", "",
                  "| # | run_id | code | ms | 截图 |", "|---|---|---|---|---|"]
        for s in stats["fail_samples"]:
            lines.append(f"| {s['i']} | {s['run_id']} | {s['code']} | {s['ms']} | {s.get('shot') or '-'} |")
    rm = d / "report.md"
    rm.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"dir": str(d), "json": str(rj), "md": str(rm), "conclusion": one_line(stats, case,
            bool(extra.get("yielded")))}


def run_case(case: str, step, n: int = 200, interval: float = 0.5,
             prepare=None, cleanup=None, idle_need: float = idle.SOAK_IDLE,
             allow_human: bool = False, out_dir: Path | None = None,
             self_input: bool = False) -> dict:
    """跑一次 soak。

    ``step(i) -> dict``：自己负责一次动作，返回 ``{ok, code, ms, mis_hit, shot, snapshot, note}``。
    ``prepare() -> None`` / ``cleanup() -> None``：建靶/收尾（cleanup 一定会被调）。
    ``self_input``：压测会自己发键鼠，GetLastInputInfo 会把"自己那一下"也算成有人在动。
    置 True 时只在"最后一次输入不是自己刚发的那一下"（即人真动手了）才让路，
    人的输入一律立刻 yield，绝不抢人。
    """
    gate = idle.can_soak(idle_need_s=idle_need)
    if not gate["ok"] and not allow_human:
        return {"ok": False, "code": "HUMAN_PRESENT", "gate": gate,
                "msg": gate["why"] + "；真机 soak 需要人走开（默认 5 分钟空闲），白天不许跑"}

    records: list[dict] = []
    yielded = False
    own_tick = idle.last_input_tick() if self_input else -1
    # 开场那一下的 tick 记为"开场基线"：allow_human 已经明确允许在有人时起跑，
    # 若把它当成"人来了"就会一上步就让路（n=0），指标永远跑不出来。
    own_ticks: dict[int, float] = ({own_tick: time.time()} if own_tick >= 0 else {})
    yield_why = None
    t_all = time.time()
    run_id = f"soak-{case}-{time.strftime('%Y%m%d-%H%M%S')}"
    if prepare:
        prepare()
    try:
        for i in range(1, int(n) + 1):
            if idle.should_yield():
                tick_now = idle.last_input_tick()
                # 自己刚发的那一下：tick 相同，或落在"自己发过的 tick 表"里（点击的系统输入
                # 事件可能比我们读水印晚几十毫秒才落到 GetLastInputInfo，靠时间窗兜住）。
                ours = (self_input and tick_now >= 0
                        and (tick_now == own_tick or tick_now in own_ticks))
                if ours:
                    pass                     # 自己发的那一下 / 还没发过（开场已过 allow_human 门槛）
                else:
                    yielded = True
                    yield_why = ("用户回来了：最后一次键鼠输入 %.1f 秒前（自己发的不算）"
                                 % idle.idle_seconds())
                    break
            r = step(i) or {}
            # 自己的输入 tick 由 step 在"刚发完那一下"之后取（step 不提供才退回当前值）。
            # 不能用"这一步结束时"的 tick：人若在这一步末尾动手，会被误当成我们自己发的。
            own_tick = int(r.get("tick") if r.get("tick") is not None
                           else idle.last_input_tick())
            if own_tick >= 0:
                own_ticks[own_tick] = time.time()
                if len(own_ticks) > 512:                  # 只留最近的一小撮
                    for k in sorted(own_ticks, key=lambda x: own_ticks[x])[:-256]:
                        own_ticks.pop(k, None)
            rec = {"i": i, "run_id": f"{run_id}#{i}", "ok": bool(r.get("ok")),
                   "code": r.get("code") or (None if r.get("ok") else "UNKNOWN"),
                   "ms": float(r.get("ms") or 0.0), "mis_hit": bool(r.get("mis_hit")),
                   "shot": r.get("shot"), "snapshot": r.get("snapshot"),
                   "note": r.get("note")}
            records.append(rec)
            time.sleep(max(0.0, float(interval)))
    finally:
        if cleanup:
            try:
                cleanup()
            except Exception as e:
                records.append({"i": len(records) + 1, "run_id": run_id, "ok": False,
                                "code": "CLEANUP_FAIL", "ms": 0.0, "mis_hit": False,
                                "note": f"{type(e).__name__}: {e}"})

    stats = summarize(records)
    extra = {"gate": gate, "yielded": yielded,
             "elapsed_s": round(time.time() - t_all, 1),
             "interval_s": interval, "records": records}
    rep = write_report(case, stats, extra, out_dir)
    return {"ok": stats["fail"] == 0 and stats["mis_hits"] == 0 and not yielded,
            "stats": stats, "report": rep, "yielded": yielded}


# ---------------------------------------------------------------- 内置用例
def case_click_button(n: int = 200, interval: float = 0.6, **kw) -> dict:
    """用例：竖屏靶窗里的普通按钮点 N 次。

    判据：按钮点击计数涨了 = ok；落点不属于靶窗 = mis_hit（不点错窗口）。
    """
    import threading

    import win32api
    import win32con
    import win32gui

    from .control import Control
    from .util import load_config
    from .winlaunch import workspace_rect

    cfg = load_config()
    ctl = Control(cfg)
    st: dict = {"clicks": 0, "hwnd": None, "btn": None, "ready": threading.Event()}

    def proc(hwnd, msg, wp, lp):
        if msg == win32con.WM_COMMAND and win32api.LOWORD(wp) == 1001:
            st["clicks"] += 1
        if msg == win32con.WM_DESTROY:
            win32gui.PostQuitMessage(0)
        return win32gui.DefWindowProc(hwnd, msg, wp, lp)

    def prepare():
        def mk():
            hinst = win32api.GetModuleHandle(None)
            wc = win32gui.WNDCLASS()
            wc.lpfnWndProc = proc
            wc.lpszClassName = "DPSoakWnd"
            wc.hInstance = hinst
            try:
                win32gui.RegisterClass(wc)
            except Exception:
                pass
            wr = workspace_rect(cfg)          # [l,t,r,b]（Control 口径）
            l_, t_, r_, b_ = (int(v) for v in wr)
            x, y = int(wr[0]) + 40, int(wr[1]) + 220
            h = win32gui.CreateWindow(wc.lpszClassName, "未命名 - 写字板",
                                      win32con.WS_OVERLAPPEDWINDOW, x, y, 380, 260,
                                      None, None, hinst, None)
            st["hwnd"] = h
            st["btn"] = win32gui.CreateWindow("BUTTON", "普通按钮", win32con.WS_CHILD |
                                              win32con.WS_VISIBLE, 60, 90, 160, 44,
                                              h, 1001, hinst, None)
            win32gui.ShowWindow(h, win32con.SW_SHOWNOACTIVATE)

            def _probe_ok() -> bool:
                """按钮中心点下面必须是我们自己（别人的对话框/浏览器压着就不算）。"""
                try:
                    br = win32gui.GetWindowRect(st["btn"])
                    pt = ((br[0] + br[2]) // 2, (br[1] + br[3]) // 2)
                    root = win32gui.GetAncestor(win32gui.WindowFromPoint(pt), 2)
                    return int(root or 0) == int(h)
                except Exception:
                    return False

            # 竖屏上可能压着用户自己的窗口/别人弹出的对话框（实测遇到过一张"打开"文件框），
            # 这里换几个位置试一下，挑一块"按钮真的在最上面"的地方；仍然不行就留在原地，
            # 让 step 如实记 MIS_HIT（不粉饰）。
            w_, h_ = 380, 260
            spots = [(l_ + 40, t_ + 220), (l_ + 40, b_ - 320),
                     (r_ - w_ - 40, b_ - 320), (r_ - w_ - 40, t_ + 700)]

            def _raise():
                """把自己的靶窗抬到普通窗口层最上面。
                实测（2026-12-21）：进程非前台时单纯 HWND_TOP 抬不动，窗口会留在别人
                （用户浏览器）下面；先 HWND_TOPMOST 再 HWND_NOTOPMOST 这一趟就能落到最上层，
                且全程 SWP_NOACTIVATE —— 不抢前台、不激活。"""
                try:
                    win32gui.SetWindowPos(h, win32con.HWND_TOPMOST, 0, 0, 0, 0,
                                          win32con.SWP_NOMOVE | win32con.SWP_NOSIZE |
                                          win32con.SWP_NOACTIVATE)
                    win32gui.SetWindowPos(h, win32con.HWND_NOTOPMOST, 0, 0, 0, 0,
                                          win32con.SWP_NOMOVE | win32con.SWP_NOSIZE |
                                          win32con.SWP_NOACTIVATE)
                except Exception:
                    pass

            st["raise"] = _raise
            for sx, sy in spots:
                sx = min(int(sx), int(r_ - w_))      # 不许越到主屏（x>=0）
                sy = min(int(sy), int(b_ - h_))
                sy = max(sy, int(t_))
                try:
                    win32gui.SetWindowPos(h, win32con.HWND_TOP, sx, sy, w_, h_,
                                          win32con.SWP_NOACTIVATE)
                    _raise()
                except Exception:
                    pass
                time.sleep(0.15)
                if _probe_ok():
                    st["placed"] = True
                    break
            st["ready"].set()
            win32gui.PumpMessages()

        threading.Thread(target=mk, daemon=True).start()
        st["ready"].wait(3)

    def cleanup():
        try:
            if st["hwnd"] and win32gui.IsWindow(st["hwnd"]):
                win32gui.PostMessage(st["hwnd"], win32con.WM_CLOSE, 0, 0)
        except Exception:
            pass

    def step(i):
        hwnd = st["hwnd"]
        if not hwnd or not win32gui.IsWindow(hwnd):
            return {"ok": False, "code": "WINDOW_GONE"}
        # 没有任何一块位置能让按钮真在最上面 → 一下都不许发（防止盲点落到别人窗口上，
        # 实测盲点会点开豆包客户端的"打开文件"模态框，把整轮点击全堵死）。
        if not st.get("placed"):
            return {"ok": False, "code": "NO_SPACE", "mis_hit": False, "ms": 0.0,
                    "snapshot": {"hwnd": hex(int(hwnd)), "placed": False},
                    "note": "工作区被别的窗口/对话框压住，找不到可点位置；未发送任何点击"}
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        bx, by = win32gui.GetWindowRect(st["btn"])[0] + 80, win32gui.GetWindowRect(st["btn"])[1] + 22
        import time as _t
        # 点之前先验一遍落点归属：不是自己就绝不发点击。
        # 被别人挤下去了（实测用户窗口会浮上来）就先把自己抬回顶层再验一次；
        # 仍然不是自己 → 这一下不发（记为 OCCLUDED，但不算误命中，因为压根没点出去）。
        owner0 = win32gui.GetAncestor(win32gui.WindowFromPoint((int(bx), int(by))), 2)
        if int(owner0 or 0) != int(hwnd):
            raiser = st.get("raise")
            if raiser:
                try:
                    raiser()
                except Exception:
                    pass
                _t.sleep(0.12)
                owner0 = win32gui.GetAncestor(win32gui.WindowFromPoint((int(bx), int(by))), 2)
        if int(owner0 or 0) != int(hwnd):
            return {"ok": False, "code": "OCCLUDED", "mis_hit": False, "ms": 0.0,
                    "snapshot": {"hwnd": hex(int(hwnd)), "point": [int(bx), int(by)],
                                 "owner": hex(int(owner0 or 0))},
                    "note": "落点被别的窗口占着，本次不发点击（防误点弹模态框）"}
        t0 = _t.perf_counter()
        before = st["clicks"]
        pre_tick = idle.last_input_tick()
        res = ctl.click(bx, by, restore=False)
        # 自己这一下的水印：点击的输入事件比函数返回晚几十毫秒才落进 GetLastInputInfo，
        # 立刻读会读到"上一 tick"，后面就被当成"人来了"（实测每轮十几下就误判 yield）。
        own_tick = idle.last_input_tick()
        deadline_t = _t.perf_counter() + 0.15
        while own_tick == pre_tick and _t.perf_counter() < deadline_t:
            _t.sleep(0.005)
            own_tick = idle.last_input_tick()
        ms = (_t.perf_counter() - t0) * 1000
        owner = win32gui.GetAncestor(win32gui.WindowFromPoint((int(bx), int(by))), 2)
        mis = int(owner or 0) != int(hwnd)
        # 回读：按钮计数必须涨。WM_COMMAND 由窗口线程的消息泵处理，点完那一刻可能还没跑完，
        # 这里最多等 0.3s 轮询（原来立刻读会全判 NO_EFFECT）。
        if not mis:
            deadline = _t.perf_counter() + 0.3
            while st["clicks"] <= before and _t.perf_counter() < deadline:
                _t.sleep(0.01)
        ok = bool(res.get("ok")) and st["clicks"] > before and not mis
        return {"ok": ok, "code": None if ok else ("MIS_HIT" if mis else "NO_EFFECT"),
                "ms": ms, "mis_hit": mis, "tick": own_tick,
                "snapshot": {"clicks": st["clicks"], "hwnd": hex(hwnd),
                             "point": [int(bx), int(by)], "owner": hex(int(owner or 0))}}

    return run_case("click_button", step, n=n, interval=interval,
                    prepare=prepare, cleanup=cleanup, **kw)


CASES = {"click_button": case_click_button}
