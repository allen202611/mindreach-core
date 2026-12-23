# -*- coding: utf-8 -*-
"""资源占用持续采样（线十二 · 无人值守可靠性）。

职责：
  * 按间隔采样目标进程（默认本进程）的 CPU%、RSS MB、句柄数、线程数、唤醒次数；
  * 样本落 ``data/resource/<YYYY-MM-DD>.jsonl``，并出日聚合 ``agg-<date>.json``；
  * 超预算（CPU% / RSS）告警并记遥测；阈值读 ``budget.resmon_budget()``；
  * 采样循环用 ``Event.wait(interval)`` 空闲闸阻塞，**不忙轮询空转**。

口径与纪律：
  * 只做只读采样：OpenProcess(QUERY_LIMITED_INFORMATION) + 公开性能计数，不注入、不挂钩；
  * 不依赖 psutil（本环境未装）；CPU 时间走 GetProcessTimes，RSS/句柄走 PSAPI；
  * provider / clock 可注入，离线自测用假采样，不起真窗口、不抓屏；
  * ``status / sample / report`` 均为只读读数；设置页接线由总控完成（见钩子说明书）。
"""
from __future__ import annotations

import ctypes
import json
import os
import threading
import time
from ctypes import wintypes as wt
from pathlib import Path
from typing import Any, Callable

from .util import DATA, envelope, now_iso
from . import budget
from .i18n import t

RES_DIR = DATA / "resource"
DEFAULT_INTERVAL_S = 30.0
#: CPU 时间刻度单位（100ns）；delta_ticks/1e7 = CPU 秒
_TICKS_PER_SEC = 10_000_000

_kernel32 = ctypes.windll.kernel32
try:
    _psapi = ctypes.WinDLL("psapi.dll")
except OSError:  # 非 Windows / 精简环境降级
    _psapi = None


# ---------------------------------------------------------------- 进程采样
class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wt.DWORD), ("dwHighDateTime", wt.DWORD)]


class _PROCESS_TIMES(ctypes.Structure):
    _fields_ = [("CreationTime", _FILETIME), ("ExitTime", _FILETIME),
                ("KernelTime", _FILETIME), ("UserTime", _FILETIME)]


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def _ft_ticks(ft: _FILETIME) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def _open(pid: int):
    if not pid or pid <= 0:
        return None
    h = _kernel32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
    return h or None


def default_provider(pid: int) -> dict[str, Any]:
    """默认采样器：CPU 刻度 / RSS 字节 / 句柄数 / 线程数；取不到给 None。"""
    h = _open(pid)
    if not h:
        return {"cpu_ticks": None, "rss_bytes": None, "handles": None, "threads": None}
    try:
        pt = _PROCESS_TIMES()
        cpu_ticks = None
        if _kernel32.GetProcessTimes(h, ctypes.byref(pt.CreationTime),
                                      ctypes.byref(pt.ExitTime),
                                      ctypes.byref(pt.KernelTime),
                                      ctypes.byref(pt.UserTime)):
            cpu_ticks = _ft_ticks(pt.KernelTime) + _ft_ticks(pt.UserTime)

        rss = None
        if _psapi is not None:
            pmc = _PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
            if _psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), ctypes.sizeof(pmc)):
                rss = int(pmc.WorkingSetSize)

        handles = wt.DWORD()
        if not _kernel32.GetProcessHandleCount(h, ctypes.byref(handles)):
            handles.value = 0
        return {"cpu_ticks": cpu_ticks, "rss_bytes": rss,
                "handles": int(handles.value), "threads": None}
    except Exception:
        return {"cpu_ticks": None, "rss_bytes": None, "handles": None, "threads": None}
    finally:
        _kernel32.CloseHandle(h)


# ---------------------------------------------------------------- 采样器
class ResourceSampler:
    """持续采样器。provider/clock 可注入；离线自测用假 provider。"""

    def __init__(self, pid: int | None = None, interval_s: float = DEFAULT_INTERVAL_S,
                 provider: Callable[[int], dict] | None = None, clock=time.time,
                 cfg: dict | None = None, res_dir: Path | None = None):
        self.pid = pid or os.getpid()
        self.interval_s = float(interval_s)
        self.provider = provider or default_provider
        self._clock = clock
        self.budget = budget.resmon_budget(cfg)
        self.res_dir = Path(res_dir) if res_dir else RES_DIR
        self._prev: dict[str, Any] | None = None
        self.wakeups = 0
        self._stop = threading.Event()
        self.last: dict[str, Any] = {}

    # -- 单样本 --
    def sample_once(self) -> dict[str, Any]:
        now = self._clock()
        raw = self.provider(self.pid)
        cpu_ticks = raw.get("cpu_ticks")
        cpu_pct: float | None = None
        if self._prev and cpu_ticks is not None and self._prev.get("cpu_ticks") is not None:
            dt = now - self._prev["ts"]
            if dt > 0:
                d_ticks = cpu_ticks - self._prev["cpu_ticks"]
                if d_ticks >= 0:
                    cpu_pct = round((d_ticks / _TICKS_PER_SEC) / dt * 100.0, 2)
        rss_bytes = raw.get("rss_bytes")
        rss_mb = round(rss_bytes / (1024 * 1024), 1) if rss_bytes is not None else None

        breaches: list[str] = []
        if cpu_pct is not None and cpu_pct > self.budget["cpu_pct"]:
            breaches.append("cpu")
        if rss_mb is not None and rss_mb > self.budget["rss_mb"]:
            breaches.append("rss")

        rec = {"ts": now, "at": now_iso(), "pid": self.pid,
               "cpu_pct": cpu_pct, "rss_mb": rss_mb,
               "handles": raw.get("handles"), "threads": raw.get("threads"),
               "wakeups": self.wakeups, "breaches": breaches,
               "budget": self.budget}
        self._prev = {"ts": now, "cpu_ticks": cpu_ticks}
        self.last = rec
        self._persist(rec)
        self._notify(rec)
        return rec

    def _persist(self, rec: dict[str, Any]) -> None:
        self.res_dir.mkdir(parents=True, exist_ok=True)
        day = time.strftime("%Y-%m-%d", time.localtime(rec["ts"]))
        p = self.res_dir / f"{day}.jsonl"
        try:
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _notify(self, rec: dict[str, Any]) -> None:
        """超预算告警：记遥测 + 本地告警日志；不阻塞采样，失败不外抛。"""
        if not rec["breaches"]:
            return
        try:
            from . import telemetry
            telemetry.record_resource("breach", ",".join(rec["breaches"]),
                                      rec["cpu_pct"] or rec["rss_mb"] or 0, "pct_or_mb")
        except Exception:
            pass
        try:
            from . import alerts
            alerts.send("remind", {"id": "resmon", "text": "资源占用超预算"},
                        hint=f"breaches={rec['breaches']} cpu={rec['cpu_pct']} rss={rec['rss_mb']}")
        except Exception:
            pass

    # -- 循环（空闲闸） --
    def run_loop(self) -> None:
        """常驻循环：``Event.wait`` 阻塞到下一间隔，不空转；stop() 可退出。"""
        while not self._stop.is_set():
            if self._stop.wait(self.interval_s):
                break
            self.wakeups += 1
            self.sample_once()

    def stop(self) -> None:
        self._stop.set()


# ---------------------------------------------------------------- 日聚合
def _day_file(day: str | None = None) -> Path:
    return RES_DIR / f"{day or time.strftime('%Y-%m-%d')}.jsonl"


def aggregate(day: str | None = None, res_dir: Path | None = None) -> dict[str, Any]:
    """读当日 JSONL 出聚合：样本数 / CPU 均值与 p95 / RSS 峰值 / 句柄峰值 / 超预算次数。"""
    base = Path(res_dir) if res_dir else RES_DIR
    day = day or time.strftime("%Y-%m-%d")
    p = base / f"{day}.jsonl"
    rows: list[dict] = []
    files = [p] if p.exists() else sorted(base.glob("*.jsonl"))
    for fp in files:
        for line in fp.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue

    def _p95(arr: list[float]) -> float:
        if not arr:
            return 0.0
        s = sorted(arr)
        return round(s[min(len(s) - 1, int(len(s) * 0.95))], 2)

    cpus = [r["cpu_pct"] for r in rows if r.get("cpu_pct") is not None]
    rss = [r["rss_mb"] for r in rows if r.get("rss_mb") is not None]
    handles = [r["handles"] for r in rows if r.get("handles") is not None]
    breaches = sum(1 for r in rows if r.get("breaches"))
    agg = {"day": day or time.strftime("%Y-%m-%d"), "samples": len(rows),
           "cpu_avg": round(sum(cpus) / len(cpus), 2) if cpus else 0.0,
           "cpu_p95": _p95(cpus), "rss_max_mb": round(max(rss), 1) if rss else 0.0,
           "handles_max": max(handles) if handles else 0,
           "breaches": breaches,
           "budget": budget.resmon_budget()}
    try:
        base.mkdir(parents=True, exist_ok=True)
        ap = base / f"agg-{agg['day']}.json"
        ap.write_text(json.dumps(agg, ensure_ascii=False, indent=2), encoding="utf-8")
        agg["agg_file"] = str(ap)
    except Exception:
        pass
    return agg


# ---------------------------------------------------------------- 只读读数
def status(pid: int | None = None) -> dict[str, Any]:
    """最新样本 + 预算口径；无样本时返回基线。"""
    s = ResourceSampler(pid=pid)
    latest = s.last
    return {"pid": s.pid, "budget": s.budget, "latest": latest or None,
            "dir": str(RES_DIR)}


def sample_once(pid: int | None = None, provider=None) -> dict[str, Any]:
    """采一次样并落盘（只读采样 + 追加记录）。"""
    s = ResourceSampler(pid=pid, provider=provider)
    return s.sample_once()


def report(days: int = 1) -> dict[str, Any]:
    """近 N 天聚合汇总（只读）。"""
    out: list[dict] = []
    for i in range(max(1, days)):
        day = time.strftime("%Y-%m-%d", time.localtime(time.time() - i * 86400))
        out.append(aggregate(day))
    return {"days": days, "by_day": out}


# ---------------------------------------------------------------- CLI
def cli(argv: list[str] | None = None) -> dict:
    argv = list(argv or [])
    sub = (argv[0] if argv else "status").lower()
    rest = argv[1:]

    def opt(name, default=None):
        if name in rest:
            i = rest.index(name)
            if i + 1 < len(rest):
                return rest[i + 1]
        return default

    pid = int(opt("--pid", 0) or 0) or None
    if sub == "status":
        return envelope("resmon.status", status(pid))
    if sub == "sample":
        return envelope("resmon.sample", sample_once(pid))
    if sub == "report":
        return envelope("resmon.report", report(int(opt("--days", 1))))
    if sub == "loop":
        # 真机常驻由计划任务/总控拉起；离线自测不调用此分支
        s = ResourceSampler(pid=pid, interval_s=float(opt("--interval", DEFAULT_INTERVAL_S)))
        s.run_loop()
        return envelope("resmon.loop", s.last)
    return envelope("resmon", ok=False, code="BAD_ARG",
                    msg=t("用法: dp resmon status|sample|report [--days N]|[loop --interval S]"))


# ---------------------------------------------------------------- 离线自测（假采样）
def selftest() -> dict[str, Any]:
    """离线自测：假 provider 脚本化 CPU/RSS/句柄，验证采样、聚合、预算判定，不起真进程。"""
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="dp_resmon_selftest_"))

    script = [
        {"cpu_ticks": 10_000_000, "rss_bytes": 40 * 1024 * 1024, "handles": 30},
        {"cpu_ticks": 20_000_000, "rss_bytes": 90 * 1024 * 1024, "handles": 40},  # RSS 超预算
        {"cpu_ticks": 20_000_000, "rss_bytes": 90 * 1024 * 1024, "handles": 40},  # CPU 无进展
    ]
    idx = {"n": 0}

    def fake_provider(_pid: int) -> dict[str, Any]:
        rec = script[min(idx["n"], len(script) - 1)]
        idx["n"] += 1
        return dict(rec)

    clk = [0.0]

    def fake_clock() -> float:
        clk[0] += 1.0
        return clk[0]

    s = ResourceSampler(pid=1234, provider=fake_provider, clock=fake_clock, res_dir=tmp)
    r1 = s.sample_once()
    r2 = s.sample_once()
    r3 = s.sample_once()
    agg = aggregate(res_dir=tmp)

    checks = {
        "first_no_cpu_pct": r1["cpu_pct"] is None,          # 首份无基线
        "second_rss_breach": "rss" in r2["breaches"],
        "third_cpu_stall": r3["cpu_pct"] == 0.0,
        "agg_samples": agg["samples"] == 3,
        "agg_breaches": agg["breaches"] >= 1,
    }
    ok = all(checks.values())
    return {"ok": ok, "checks": checks, "samples": [r1, r2, r3], "aggregate": agg,
            "dir": str(tmp)}


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        out = selftest()
        print(json.dumps(out, ensure_ascii=False, indent=2))
        sys.exit(0 if out["ok"] else 1)
    out = cli(sys.argv[1:])
    from .util import emit
    emit(out)
    sys.exit(0 if out.get("ok") else 1)
