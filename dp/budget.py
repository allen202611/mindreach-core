# -*- coding: utf-8 -*-
"""资源预算：把"少吃资源"写成可验收的数字，并给出量法与判据。

预算表（默认值，config.json 的 budget 段可覆盖）
------------------------------------------------
L0 常驻空闲
  cpu_pct_idle   <= 0.5   （单核百分比，60s 平均）
  rss_mb_idle    <= 80    （常驻内存，含解释器）
  idle_wakeups   == 0     （无窗口事件时，不得出现 scan / round 记录）
L1 单事件处理
  l1_ms_p95      <= 50    （只取窗口元数据：类名/标题/进程/exstyle/rect）
  l1_ms_hard     <= 300   （硬超时，超了直接判 unknown 只记录）
L2 需要上下文才升级
  l2_ms_hard     <= 1500  （签名/进程树/命令行，超时降级 unknown）
  esc_cooldown_s == 60    （同一个 hwnd 60s 内最多升级一次）
  esc_per_exe    <= 3     （同一 exe 5 分钟内最多升级 3 次）
L3 深挖
  默认关闭（注入/代理启动），只在人工指定目标上开，用完即退，冷却 300s
限流
  events_per_min <= 600   （10/s）
  burst          <= 120   （1s 内超过则背压 5s，同 hwnd 合并）

为什么必须"常驻同一进程 + 零轮询"
--------------------------------
* 事件钩子（SetWinEventHook）是进程内的钩子表 + 系统投递线程；钩子与消费在同一进程
  才省掉进程间唤醒，也才能保证"事件到了立刻处理"。
* 任何 `while True: scan(); sleep(0.7)` 都会让 CPU 与内存常驻在"每秒都在干活"的状态，
  并且与事件路径重复判定，属于设计缺陷。本模块的验收项 `idle_wakeups == 0` 就是用来
  钉死这一点：空闲 60s 内 trace 里不允许出现 scan/round。
* 事件与兜底的关系：钩子挂上后**不做定时兜底**；用 EVENT_SYSTEM_FOREGROUND 这类天然
  节拍做"事件驱动的对账"（有人切窗口时顺手校一次可见窗口集合），既不掉线也不轮询。
"""
from __future__ import annotations

import json
import time

THRESHOLDS = {
    "cpu_pct_idle": 0.5,
    "rss_mb_idle": 80.0,
    "idle_wakeups": 0,
    "l1_ms_p95": 50.0,
    "l1_ms_hard": 300.0,
    "l2_ms_hard": 1500.0,
    "esc_cooldown_s": 60.0,
    "esc_per_exe": 3,
    "esc_exe_window_s": 300.0,
    "events_per_min": 600,
    "burst_per_s": 120,
    "backpressure_s": 5.0,
    "l3_cooldown_s": 300.0,
}


def load(cfg: dict | None = None) -> dict:
    """预算 = 默认值 <- config.json 的 budget 段。"""
    b = dict(THRESHOLDS)
    try:
        from .util import load_config
        cfg = cfg if cfg is not None else load_config()
        for k, v in (cfg.get("budget") or {}).items():
            if k in b:
                b[k] = v
    except Exception:
        pass
    return b


class RateGate:
    """每分钟事件上限 + 突发背压。超限不丢判定，只延后并合并同 hwnd。"""

    def __init__(self, per_min: int = 600, burst: int = 120, cool_s: float = 5.0):
        self.per_min = int(per_min)
        self.burst = int(burst)
        self.cool_s = float(cool_s)
        self._stamps: list[float] = []
        self._cool_until = 0.0
        self.dropped = 0
        self.backpressure_hits = 0

    def allow(self, n: int = 1) -> bool:
        now = time.time()
        if now < self._cool_until:
            self.dropped += n
            return False
        self._stamps = [t for t in self._stamps if now - t < 60.0]
        recent = sum(1 for t in self._stamps if now - t < 1.0)
        if recent + n > self.burst or len(self._stamps) + n > self.per_min:
            self._cool_until = now + self.cool_s
            self.backpressure_hits += 1
            self.dropped += n
            return False
        self._stamps.extend([now] * n)
        return True

    def stats(self) -> dict:
        now = time.time()
        return {"last_min": sum(1 for t in self._stamps if now - t < 60.0),
                "cooling": now < self._cool_until,
                "dropped": self.dropped, "backpressure": self.backpressure_hits}


class EscalationGate:
    """L2 升级闸：同 hwnd 冷却 + 同 exe 计数，防止弹窗抖动导致反复取签名。"""

    def __init__(self, cooldown_s: float = 60.0, per_exe: int = 3,
                 exe_window_s: float = 300.0):
        self.cooldown_s = float(cooldown_s)
        self.per_exe = int(per_exe)
        self.exe_window_s = float(exe_window_s)
        self._hwnd: dict[int, float] = {}
        self._exe: dict[str, list[float]] = {}

    def allow(self, hwnd: int, exe: str) -> bool:
        now = time.time()
        if now - self._hwnd.get(int(hwnd or 0), 0.0) < self.cooldown_s:
            return False
        hist = [t for t in self._exe.get(exe, []) if now - t < self.exe_window_s]
        if len(hist) >= self.per_exe:
            self._exe[exe] = hist
            return False
        hist.append(now)
        self._exe[exe] = hist
        self._hwnd[int(hwnd or 0)] = now
        return True

    def stats(self) -> dict:
        return {"hwnd_tracked": len(self._hwnd), "exe_tracked": len(self._exe)}


class Timer:
    """带硬超时的阶段计时；超时由调用方转成 unknown，不抛异常打断主循环。"""

    def __init__(self, hard_ms: float, label: str = ""):
        self.hard_ms = float(hard_ms)
        self.label = label
        self.t0 = 0.0
        self.elapsed_ms = 0.0

    def __enter__(self):
        self.t0 = time.perf_counter()
        return self

    def __exit__(self, *exc):
        self.elapsed_ms = (time.perf_counter() - self.t0) * 1000.0
        return False

    @property
    def over(self) -> bool:
        return self.elapsed_ms > self.hard_ms


class Metrics:
    """滚动指标：p95 用最近 200 个样本，够验收且不占内存。"""

    KEEP = 200

    def __init__(self):
        self.l1: list[float] = []
        self.l2: list[float] = []
        self.events = 0
        self.scans = 0
        self.escalations = 0
        self.timeouts = 0
        self.reconciles = 0

    def add(self, bucket: str, ms: float) -> None:
        arr = getattr(self, bucket)
        arr.append(round(ms, 2))
        if len(arr) > self.KEEP:
            del arr[: len(arr) - self.KEEP]

    @staticmethod
    def p95(arr: list[float]) -> float:
        if not arr:
            return 0.0
        s = sorted(arr)
        return s[min(len(s) - 1, int(len(s) * 0.95))]

    def stats(self) -> dict:
        return {"l1_p95_ms": self.p95(self.l1), "l1_max_ms": max(self.l1 or [0]),
                "l2_max_ms": max(self.l2 or [0]), "events": self.events,
                "scans": self.scans, "escalations": self.escalations,
                "timeouts": self.timeouts, "reconciles": self.reconciles}


def resmon_budget(cfg: dict | None = None) -> dict:
    """持续采样用的预算口径：CPU%、RSS MB、空闲唤醒次数阈值（只读读数）。"""
    b = load(cfg)
    return {"cpu_pct": float(b["cpu_pct_idle"]), "rss_mb": float(b["rss_mb_idle"]),
            "idle_wakeups": int(b["idle_wakeups"])}


def measure(seconds: float = 60.0, cfg: dict | None = None) -> dict:
    """空闲实测：装钩子、常驻、不产生任何事件时，量 CPU/内存/唤醒次数。

    判据（全部满足才算过）：
      cpu_pct <= cpu_pct_idle, rss_mb <= rss_mb_idle, scans == 0（零轮询）
    """
    import os
    import psutil
    from . import consent as consent_mod
    from . import watch as watch_mod
    from .util import load_config

    cfg = cfg or load_config()
    b = load(cfg)
    guard = consent_mod.ConsentGuard(cfg=cfg)
    guard.budget = b
    proc = psutil.Process(os.getpid())
    watcher = watch_mod.WinEventWatcher()
    st = watcher.start()
    err = ""
    if not st.get("ok"):
        err = "hook_install_failed: %s" % (st.get("error") or st)
    guard.perception = "event" if st.get("ok") else "poll"
    guard.metrics.scans = 0
    proc.cpu_percent(None)
    t0 = time.time()
    end = t0 + seconds
    try:
        while True:
            remain = end - time.time()
            if remain <= 0:
                break
            if watcher.healthy():
                try:
                    evs = watcher.take(timeout=remain)   # 一次阻塞，绝无定时轮询
                except Exception as e:                    # 钩子被摘/消息泵出错：如实记录，不当成"零事件"
                    err = err or ("take_failed: %s: %s" % (type(e).__name__, e))
                    break
                for ev in evs:
                    w = consent_mod.describe(ev.get("hwnd"))
                    if not w or not w.get("exe"):
                        continue
                    guard.handle(w, act=False)
                if not evs:
                    break
            else:
                time.sleep(remain)
                break
    finally:
        cpu = proc.cpu_percent(None)
        watcher.stop()
    rss_mb = proc.memory_info().rss / (1024 * 1024)
    st = guard.metrics.stats()
    res = {
        "seconds": round(time.time() - t0, 2),
        "perception": guard.perception,
        "cpu_pct": round(cpu, 2),
        "rss_mb": round(rss_mb, 1),
        "scans": st["scans"],
        "events_handled": st["events"],
        "l1_p95_ms": st["l1_p95_ms"],
        "l2_max_ms": st["l2_max_ms"],
        "budget": {k: b[k] for k in ("cpu_pct_idle", "rss_mb_idle", "idle_wakeups",
                                     "l1_ms_p95", "l1_ms_hard", "l2_ms_hard")},
    }
    if err:
        res["error"] = err
    res["pass"] = {
        "cpu": res["cpu_pct"] <= float(b["cpu_pct_idle"]),
        "rss": res["rss_mb"] <= float(b["rss_mb_idle"]),
        "zero_polling": res["scans"] <= int(b["idle_wakeups"]),
    }
    res["ok"] = all(res["pass"].values()) and not err
    res["measured_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    try:
        from . import policy as _policy
        _policy._ensure()
        p = _policy.DATA_DIR / "budget_last.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
        import os as _os
        _os.replace(tmp, p)
    except Exception:
        pass
    return res


if __name__ == "__main__":
    print(json.dumps(measure(20.0), ensure_ascii=False, indent=2))
