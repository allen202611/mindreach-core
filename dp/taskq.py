# -*- coding: utf-8 -*-
"""无人值守任务队列（taskq）。

持久化布局（全部在本机工程目录内，不碰其它目录）：
    data/taskq/queue/<id>.json   排队/执行中任务
    data/taskq/done/<id>.json    终态任务（ok / fail）
    data/taskq/worker.json      单实例心跳：pid / started / last_tick / current_id
    data/taskq/stop.flag         优雅停止标志位
    logs/taskq.jsonl             队列事件流水（enqueue/start/ok/retry/fail/...）
    logs/ladder.jsonl            审计追加，列结构与现有行兼容

任务字段：id, text, kind, created, status, attempts, max_attempts, next_at,
          last_err, elapsed_ms。
状态：queued | running | ok | fail。
重试：max_attempts=4（1 次执行 + 3 次退避重试），退避 3s / 10s / 30s。

kind：
    probe   本机无副作用动作：临时文件写回读删 + 主机名/用户；绝不触碰任何窗口。
            支持 fail_times=N：前 N 次尝试人为失败，用于验证退避与审计。
    intent  走现有 dp.ladder / dp.planner 链路；无 API key 时按现有 L2 ready=false
            逻辑自然失败，不额外造 key。
"""
from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .util import ROOT, DATA, LOGDIR, envelope, load_config, now_iso
from . import uac_watch, alerts, elevation_window

BASE = DATA / "taskq"
QUEUE_DIR = BASE / "queue"
DONE_DIR = BASE / "done"
WORKER_FILE = BASE / "worker.json"
STOP_FLAG = BASE / "stop.flag"
EVENT_LOG = LOGDIR / "taskq.jsonl"
AUDIT_LOG = LOGDIR / "ladder.jsonl"

MAX_ATTEMPTS = 4
RETRY_DELAYS = [3, 10, 30]          # 第 1/2/3 次失败后的退避秒数
POLL_S = 1.0
HEARTBEAT_TIMEOUT_S = 90            # worker 心跳超时：超过判陈旧，允许接管
HUMAN_DEADLINE_S = 1800             # waiting_human 二次超时（再 30 分钟）转 dead-letter

# UAC 让路状态机阈值（config.json 的 taskq.uac 段覆盖，缺省用这里的默认值）
UAC_DEFAULTS = {
    "probe_before_run": True,    # 执行前先只读探测安全桌面/UAC
    "block_remind_s": 300,       # 阻塞 5 分钟未恢复再发一次提醒
    "human_after_s": 1800,       # 阻塞 30 分钟转 waiting_human
    "human_deadline_s": 1800,    # waiting_human 再 30 分钟转 dead-letter 终态
    "auto_resume_on_clear": False,  # 探测恢复后是否自动续跑（默认走远程 API 续跑）
}


def _uac_cfg() -> dict:
    cfg = load_config()
    raw = (cfg.get("taskq") or {}).get("uac") or {}
    out = dict(UAC_DEFAULTS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in out and isinstance(v, type(out[k])):
                out[k] = v
    return out
REG_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
# 历史标识，勿改（改了会断链）：注册表 Run 值名
REG_VALUE_NAME = "QiaoshouTaskWorker"

# 默认任务档位：新装无 current 概念时，队列任务按 L1 计（不改 tier.py 的 L3 门禁）。
DEFAULT_TIER = "L1"


# ------------------------------------------------------------------ 基础读写
def _ensure() -> None:
    for d in (BASE, QUEUE_DIR, DONE_DIR):
        d.mkdir(parents=True, exist_ok=True)


def _write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None


def _event(ev: str, **fields) -> None:
    """追加一行事件到 logs/taskq.jsonl（只追加，不截断）。"""
    try:
        EVENT_LOG.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": now_iso(), "ev": ev}
        rec.update({k: v for k, v in fields.items() if v is not None})
        with EVENT_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _audit(task: dict, attempt: int, ok: bool, err: str | None,
           latency_ms: float) -> None:
    """向 logs/ladder.jsonl 追加兼容列：ts,tier,task_id,step,phase,rule,ok,err,
    provider,model,latency_ms。phase=taskq，tier 用任务档位。"""
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": now_iso(),
            "tier": task.get("tier") or DEFAULT_TIER,
            "task_id": task.get("id") or "",
            "step": attempt,
            "phase": "taskq",
            "rule": "",
            "ok": bool(ok),
            "err": err,
            "provider": task.get("kind") or "",
            "model": "",
            "latency_ms": round(float(latency_ms), 1),
        }
        with AUDIT_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ------------------------------------------------------------------ 进程探测
def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    except Exception:
        try:
            r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                               capture_output=True, timeout=8,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return str(pid) in (r.stdout or b"").decode("mbcs", errors="replace")
        except Exception:
            return False


def _worker_meta() -> dict:
    m = _read_json(WORKER_FILE) or {}
    pid = int(m.get("pid") or 0)
    alive = _pid_alive(pid)
    last_tick = m.get("last_tick")
    stale = False
    if alive and isinstance(last_tick, (int, float)):
        stale = (time.time() - float(last_tick)) > HEARTBEAT_TIMEOUT_S
    return {"pid": pid, "started": m.get("started"),
            "last_tick": last_tick, "current_id": m.get("current_id"),
            "token": m.get("token") or "", "alive": alive, "stale": stale}


def _caller_identity(channel: str) -> dict:
    """远程写操作（resume/cancel）调用方留证：pid / SID / 父进程链 / 二进制路径。

    SID 取不到标 UNKNOWN；不单独信任可伪造的 USERNAME 环境变量。
    """
    ident: dict = {"channel": channel, "pid": os.getpid(), "sid": "UNKNOWN",
                   "user": os.environ.get("USERNAME", "")}
    try:
        from . import svc_exec
        ident.update(svc_exec._capture_identity(channel))
    except Exception:
        pass
    return ident


# ------------------------------------------------------------------ 入队
def enqueue(text: str, kind: str = "probe", fail_times: int = 0,
            tier: str = "", delay_s: float = 0, sleep_s: float = 0,
            simulate_uac: bool = False, needs_elevation: bool = False,
            idem_key: str = "") -> dict:
    """入队一条任务。返回 {"ok":True,"task":{...}}；sleep_s 仅 probe 用（演示/测试占用时长）。

    simulate_uac=true 是测试钩子：执行前直接进入 blocked_uac，不伪造任何桌面/输入。
    idem_key 幂等键：同键已有在途任务（queued/running/blocked_uac）时直接返回既有任务，
    不重复入队第二遍。
    """
    _ensure()
    text = str(text or "").strip()
    if not text:
        return envelope("taskq.enqueue", ok=False, code="NO_TEXT", msg="任务文本为空")
    if kind not in ("probe", "intent"):
        return envelope("taskq.enqueue", ok=False, code="BAD_KIND",
                        msg=f"kind 只能是 probe/intent，收到 {kind}")
    if idem_key:
        for existing in _load_queue():
            if existing.get("idem_key") == idem_key and existing.get("status") in (
                    "queued", "running", "blocked_uac"):
                _event("enqueue-dedup", idem_key=idem_key, id=existing["id"],
                        status=existing["status"])
                return {"ok": True, "dedup": True, "task": existing}
    fail_times = max(0, int(fail_times or 0))
    delay_s = max(0.0, float(delay_s or 0))
    sleep_s = max(0.0, min(float(sleep_s or 0), 30.0))
    task_id = secrets.token_hex(6)
    now = time.time()
    task = {
        "id": task_id,
        "text": text,
        "kind": kind,
        "created": now_iso(),
        "status": "queued",
        "attempts": 0,
        "max_attempts": MAX_ATTEMPTS,
        "next_at": now + delay_s,
        "last_err": None,
        "elapsed_ms": None,
        "fail_times": fail_times,
        "sleep_s": sleep_s,
        "tier": tier or DEFAULT_TIER,
        "started_at": None,
        "attempt_log": [],
        "simulate_uac": bool(simulate_uac),
        "needs_elevation": bool(needs_elevation),
        "blocked_at": None,
        "blocked_window": None,
        "blocked_hint": None,
        "reminded_at": None,
        "resume_requested": False,
        "resumed_from": None,
        "blocked_ms": None,
        "resume_succeeded": False,
        "cancelled": False,
        "idem_key": str(idem_key or ""),
    }
    _write_json(QUEUE_DIR / f"{task_id}.json", task)
    _event("enqueue", id=task_id, kind=kind, text=text, fail_times=fail_times)
    return {"ok": True, "task": task}


# ------------------------------------------------------------------ 执行器
def _run_probe(task: dict) -> dict:
    """无副作用探针：临时文件写→读→删；取主机名/用户。不触碰任何窗口。"""
    fail_times = int(task.get("fail_times") or 0)
    attempt = int(task.get("attempts") or 0)
    if fail_times > 0 and attempt <= fail_times:
        raise RuntimeError(f"probe simulated failure (attempt {attempt}/{fail_times})")

    sleep_s = float(task.get("sleep_s") or 0)
    if sleep_s > 0:
        time.sleep(min(sleep_s, 30.0))

    fd, tmp = tempfile.mkstemp(prefix="dp_taskq_", suffix=".tmp")
    try:
        payload = f"qiaoshou-taskq {task['id']} {socket.gethostname()}".encode("utf-8")  # 历史标识，勿改（改了会断链）：队列线协议前缀
        os.write(fd, payload)
        os.close(fd)
        with open(tmp, "rb") as f:
            back = f.read()
        if back != payload:
            raise RuntimeError("probe readback mismatch")
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return {"host": socket.gethostname(),
            "user": os.environ.get("USERNAME", ""),
            "probe_bytes": len(payload)}


def _run_intent(task: dict) -> dict:
    """走现有 ladder/planner 链路；无 key 时自然 NO_MODEL 失败。"""
    cfg = load_config()
    from .planner import Planner
    planner = Planner(cfg, perceiver=None)
    res = planner.run(task["text"], max_steps=2)
    if not res.get("ok"):
        code = (res.get("error") or {}).get("code") or "INTENT_FAIL"
        msg = (res.get("error") or {}).get("msg") or ""
        raise RuntimeError(f"{code}: {msg}"[:300])
    return res.get("data") or {}


def _execute(task: dict) -> dict:
    if task["kind"] == "probe":
        return _run_probe(task)
    return _run_intent(task)


# ------------------------------------------------------------------ 队列扫描
def _load_queue() -> list[dict]:
    out: list[dict] = []
    for f in sorted(QUEUE_DIR.glob("*.json")):
        t = _read_json(f)
        if t and t.get("id"):
            out.append(t)
    return out


def _load_done() -> list[dict]:
    out: list[dict] = []
    for f in sorted(DONE_DIR.glob("*.json")):
        t = _read_json(f)
        if t and t.get("id"):
            out.append(t)
    return out


def _pick_due(now: float) -> dict | None:
    """取最早到期的任务。

    - queued：到期即执行；
    - blocked_uac：仅当带远程续跑标记（resume_requested）才取回执行；
    - waiting_human：不自动取回，必须经 resume API 回到 queued。
    """
    due = [t for t in _load_queue() if (
        (t.get("status") == "queued" and float(t.get("next_at") or 0) <= now)
        or (t.get("status") == "blocked_uac" and t.get("resume_requested")
            and float(t.get("next_at") or 0) <= now))]
    if not due:
        return None
    due.sort(key=lambda t: float(t.get("next_at") or 0))
    return due[0]


def _save(task: dict) -> None:
    _write_json(QUEUE_DIR / f"{task['id']}.json", task)


def _load_task(task_id: str) -> dict | None:
    for d in (QUEUE_DIR, DONE_DIR):
        p = d / f"{task_id}.json"
        if p.exists():
            return _read_json(p)
    return None


# ------------------------------------------------------------------ UAC 让路
def _uac_blocked(task: dict) -> dict | None:
    """执行前探测是否被 UAC/安全桌面挡住。返回 probe 结果（未命中返回 None）。"""
    if task.get("simulate_uac") and not task.get("resume_requested"):
        return {"blocked": True,
                "window": "（测试钩子）simulate_uac=true 模拟的 UAC 阻塞",
                "hint": "测试用模拟阻塞：不伪造桌面/输入，仅用于验证 blocked_uac 状态机与远程续跑链路。",
                "desktop": "simulated", "ms": 0.0}
    if not _uac_cfg().get("probe_before_run", True):
        return None
    res = uac_watch.probe()
    return res if res.get("blocked") else None


def _enter_blocked(task: dict, probe_res: dict) -> None:
    """进入 blocked_uac：暂停、不失败、不消耗 attempts，现场落盘。"""
    now = time.time()
    task["status"] = "blocked_uac"
    task["blocked_at"] = now
    task["blocked_window"] = probe_res.get("window")
    task["blocked_hint"] = probe_res.get("hint")
    task["started_at"] = None
    task["next_at"] = now + POLL_S
    task.setdefault("blocked_events", []).append(
        {"ts": now_iso(), "ev": "blocked", "window": probe_res.get("window")})
    _save(task)
    _event("blocked_uac", id=task["id"], window=probe_res.get("window"),
           hint=probe_res.get("hint"), attempts=task.get("attempts"))
    _audit(task, task["attempts"], False, "BLOCKED_UAC", 0)
    alerts.send("blocked", task, window=probe_res.get("window") or "",
                hint=probe_res.get("hint") or "")


def _maintain_blocked(now: float) -> None:
    """阻塞/等待人工任务的超时推进：5 分钟提醒一次，30 分钟转 waiting_human；
    waiting_human 再超二次时限（默认 30 分钟）转 dead-letter 终态 fail，留审计与告警。
    """
    cfg = _uac_cfg()
    remind_s = float(cfg["block_remind_s"])
    human_s = float(cfg["human_after_s"])
    deadline_s = float(cfg.get("human_deadline_s") or HUMAN_DEADLINE_S)
    for t in _load_queue():
        st = t.get("status")
        if st not in ("blocked_uac", "waiting_human"):
            continue
        blocked_at = float(t.get("blocked_at") or now)
        age = now - blocked_at
        if st == "blocked_uac" and age >= human_s:
            t["status"] = "waiting_human"
            t["last_err"] = "BLOCKED_UAC: 等待人工接管"
            _save(t)
            _event("waiting_human", id=t["id"], age_s=round(age, 1))
            _audit(t, t["attempts"], False, "WAITING_HUMAN", age * 1000)
            alerts.send("human", t, window=t.get("blocked_window") or "",
                         hint=t.get("blocked_hint") or "")
        elif st == "blocked_uac" and age >= remind_s and not t.get("reminded_at"):
            t["reminded_at"] = now
            _save(t)
            _event("blocked_remind", id=t["id"], age_s=round(age, 1))
            alerts.send("remind", t, window=t.get("blocked_window") or "",
                        hint=t.get("blocked_hint") or "")
        elif st == "waiting_human" and age >= human_s + deadline_s:
            # 二次超时：远程通道不可达/无人确认 → 转 dead-letter 终态，不再永久挂起
            t["status"] = "fail"
            t["last_err"] = "DEAD_LETTER: waiting_human 二次超时，转终态待人工介入"
            t["blocked_ms"] = round(age * 1000, 1)
            t["elapsed_ms"] = t.get("elapsed_ms") or 0
            src = QUEUE_DIR / f"{t['id']}.json"
            dst = DONE_DIR / f"{t['id']}.json"
            if src.exists():
                src.unlink()
            _write_json(dst, t)
            _event("dead_letter", id=t["id"], age_s=round(age, 1),
                   blocked_ms=t["blocked_ms"], idem_key=t.get("idem_key"))
            _audit(t, t["attempts"], False, "DEAD_LETTER", age * 1000)
            alerts.send("human", t, window=t.get("blocked_window") or "",
                        hint="waiting_human 二次超时已转 dead-letter，需人工介入")


def resume(task_id: str, confirm: bool) -> dict:
    """远程续跑：blocked_uac / waiting_human → queued，worker 下一轮（≤2s）取回执行。"""
    if not confirm:
        return envelope("taskq.resume", ok=False, code="NEED_CONFIRM",
                        msg="续跑是写操作，body 里要带 confirm=true")
    task = _load_task(task_id)
    if task is None:
        return envelope("taskq.resume", ok=False, code="NOT_FOUND",
                        msg=f"任务 {task_id} 不存在")
    if task["status"] not in ("blocked_uac", "waiting_human"):
        return envelope("taskq.resume", ok=False, code="BAD_STATE",
                        msg=f"任务状态 {task['status']} 不可续跑（仅 blocked_uac/waiting_human 可续跑）")
    now = time.time()
    if task.get("blocked_at"):
        task["blocked_ms"] = round((now - float(task["blocked_at"])) * 1000, 1)
    task["resume_requested"] = True
    task["resumed_from"] = task["status"]
    task["status"] = "queued"
    task["next_at"] = now
    task["last_err"] = None
    ident = _caller_identity("remote-resume")
    task["last_actor"] = ident
    _save(task)
    _event("resume", id=task_id, from_=task["resumed_from"],
           blocked_ms=task["blocked_ms"], actor=ident)
    _audit(task, task["attempts"], True, "RESUME_REQUESTED", task["blocked_ms"] or 0)
    return {"ok": True, "task": task}


def cancel(task_id: str, confirm: bool) -> dict:
    """远程取消：结束未终态任务，落 done 并记审计。"""
    if not confirm:
        return envelope("taskq.cancel", ok=False, code="NEED_CONFIRM",
                        msg="取消是写操作，body 里要带 confirm=true")
    task = _load_task(task_id)
    if task is None:
        return envelope("taskq.cancel", ok=False, code="NOT_FOUND",
                        msg=f"任务 {task_id} 不存在")
    if task["status"] in ("ok", "fail"):
        return envelope("taskq.cancel", ok=False, code="BAD_STATE",
                        msg=f"任务已终态（{task['status']}），无需取消")
    task["status"] = "fail"
    task["cancelled"] = True
    task["last_err"] = "CANCELLED_BY_REMOTE"
    task["elapsed_ms"] = task.get("elapsed_ms") or 0
    task["last_actor"] = _caller_identity("remote-cancel")
    src = QUEUE_DIR / f"{task_id}.json"
    dst = DONE_DIR / f"{task_id}.json"
    if src.exists():
        src.unlink()
    _write_json(dst, task)
    _event("cancel", id=task_id, from_=task.get("resumed_from") or task["status"],
           actor=task["last_actor"])
    _audit(task, task["attempts"], False, "CANCELLED_BY_REMOTE", task["elapsed_ms"])
    return {"ok": True, "task": task}


def _finish(task: dict, status: str, err: str | None, elapsed_ms: float,
            result: dict) -> None:
    task["status"] = status
    task["last_err"] = err
    task["elapsed_ms"] = round(float(elapsed_ms), 1)
    task["started_at"] = task.get("started_at")
    src = QUEUE_DIR / f"{task['id']}.json"
    dst = DONE_DIR / f"{task['id']}.json"
    if src.exists():
        src.unlink()
    _write_json(dst, task)


def _recover_running() -> int:
    """启动时把残留 running 任务按原 attempts 重新排队（断电/强杀恢复）。

    恢复即跨进程/跨重启接续：记恢复次数与证据事件，幂等键保留供去重。
    幂等键已在 done 终态出现过 → 不再重跑（避免副作用动作二次执行），直接清理残留。
    """
    n = 0
    now = time.time()
    done_idem = {str(d.get("idem_key") or "") for d in _load_done()}
    for t in _load_queue():
        if t.get("status") != "running":
            continue
        idem = str(t.get("idem_key") or "")
        if idem and idem in done_idem:
            src = QUEUE_DIR / f"{t['id']}.json"
            if src.exists():
                src.unlink()
            _event("recover-skip-done", id=t["id"], idem_key=idem)
            continue
        t["status"] = "queued"
        t["next_at"] = now
        t["started_at"] = None
        t["recoveries"] = int(t.get("recoveries") or 0) + 1
        _write_json(QUEUE_DIR / f"{t['id']}.json", t)
        _event("recover", id=t["id"], attempts=t["attempts"],
               recoveries=t["recoveries"], idem_key=t.get("idem_key"))
        n += 1
    return n


# ------------------------------------------------------------------ worker 循环
def _tick_worker(current_id: str | None) -> None:
    prev = _read_json(WORKER_FILE) or {}
    meta = {"pid": os.getpid(), "started": prev.get("started") or now_iso(),
            "last_tick": time.time(), "current_id": current_id,
            "token": prev.get("token") or secrets.token_hex(8)}
    _write_json(WORKER_FILE, meta)


def _worker_started() -> None:
    started = now_iso()
    _write_json(WORKER_FILE, {"pid": os.getpid(), "started": started,
                              "last_tick": time.time(), "current_id": None,
                              "token": secrets.token_hex(8)})


def _stop_requested() -> bool:
    return STOP_FLAG.exists()


def run_worker(once: bool = False) -> dict:
    """单实例 worker 主循环。once=True 只跑一遍到期任务（drain 用）。"""
    _ensure()
    if STOP_FLAG.exists():
        try:
            STOP_FLAG.unlink()
        except OSError:
            pass
    # 单实例：已有存活且心跳新鲜的实例就拒绝再起；心跳陈旧（挂死）允许接管
    meta = _worker_meta()
    if meta["alive"] and meta["pid"] != os.getpid() and not meta["stale"]:
        return {"ok": False, "code": "ALREADY_RUNNING",
                "msg": f"worker 已在运行 pid={meta['pid']}", "worker": meta}
    if meta["alive"] and meta["stale"]:
        _event("worker_stale_takeover", pid=meta["pid"],
               last_tick=meta["last_tick"], idle_s=round(
                   time.time() - float(meta["last_tick"] or 0), 1))

    recovered = _recover_running()
    _worker_started()
    # 登录自启：worker 启动时确保 HKCU Run 值存在（pythonw + 绝对路径，无需提权）；
    # taskq stop 不删该值，保持常驻自启。
    try:
        autostart(True)
    except Exception:
        pass
    _event("worker_start", pid=os.getpid(), recovered=recovered)

    ran = 0
    try:
        while True:
            if _stop_requested():
                _event("worker_stop", pid=os.getpid(), reason="stop.flag")
                break
            now = time.time()
            _maintain_blocked(now)
            task = _pick_due(now)
            if task is None:
                _tick_worker(None)
                if once:
                    break
                time.sleep(POLL_S)
                continue

            # 执行前 UAC 探测：挡住就进 blocked_uac，不消耗 attempts、不判失败。
            blocked = _uac_blocked(task)
            if blocked is not None:
                _enter_blocked(task, blocked)
                _tick_worker(None)
                if once:
                    break
                time.sleep(POLL_S)
                continue

            task["attempts"] = int(task.get("attempts") or 0) + 1
            task["status"] = "running"
            task["started_at"] = now_iso()
            _save(task)
            _tick_worker(task["id"])
            _event("start", id=task["id"], attempt=task["attempts"],
                   kind=task["kind"], text=task["text"])

            # 任务级静默提权窗口：需要提权的任务执行前开窗，结束（成功/失败/重试）后还原。
            elev_opened = False
            if task.get("needs_elevation"):
                try:
                    ow = elevation_window.open_window(task["id"], actor="service")
                    elev_opened = bool(ow.get("opened"))
                except Exception as e:
                    _event("elevation_open_err", id=task["id"],
                           err=f"{type(e).__name__}: {e}")

            t0 = time.perf_counter()
            err: str | None = None
            result: dict = {}
            try:
                result = _execute(task)
                elapsed = (time.perf_counter() - t0) * 1000
            except Exception as e:
                elapsed = (time.perf_counter() - t0) * 1000
                err = f"{type(e).__name__}: {e}"[:300]

            ok = err is None
            task["attempt_log"].append({"attempt": task["attempts"],
                                        "ts": now_iso(), "ok": ok, "err": err,
                                        "elapsed_ms": round(elapsed, 1)})
            _audit(task, task["attempts"], ok, err, elapsed)

            if ok:
                if task.get("resumed_from"):
                    task["resume_succeeded"] = True
                _finish(task, "ok", None, elapsed, result)
                _event("ok", id=task["id"], attempt=task["attempts"],
                       elapsed_ms=round(elapsed, 1),
                       resumed_from=task.get("resumed_from"))
            elif task["attempts"] >= MAX_ATTEMPTS:
                _finish(task, "fail", err, elapsed, result)
                _event("fail", id=task["id"], attempt=task["attempts"], err=err)
            else:
                delay = RETRY_DELAYS[min(task["attempts"], len(RETRY_DELAYS)) - 1]
                task["status"] = "queued"
                task["next_at"] = time.time() + delay
                task["last_err"] = err
                task["elapsed_ms"] = round(elapsed, 1)
                task["started_at"] = None
                _write_json(QUEUE_DIR / f"{task['id']}.json", task)
                _event("retry", id=task["id"], attempt=task["attempts"],
                       delay_s=delay, next_at=task["next_at"], err=err)

            if elev_opened:
                try:
                    elevation_window.close_window(task["id"])
                except Exception:
                    pass
            ran += 1
            if once:
                break
            time.sleep(POLL_S)
    finally:
        try:
            WORKER_FILE.unlink(missing_ok=True)
        except Exception:
            pass
    return {"ok": True, "ran": ran, "recovered": recovered}


# ------------------------------------------------------------------ 状态/查询
def _counts() -> dict:
    q = _load_queue()
    d = _load_done()
    counts = {"queued": 0, "running": 0, "ok": 0, "fail": 0,
              "blocked_uac": 0, "waiting_human": 0}
    for t in q:
        st = t.get("status")
        if st in counts:
            counts[st] += 1
    for t in d:
        st = t.get("status")
        if st in counts:
            counts[st] += 1
    counts["total"] = len(q) + len(d)
    return counts


def _blocked_view() -> list[dict]:
    out = []
    for t in _load_queue():
        if t.get("status") in ("blocked_uac", "waiting_human"):
            out.append({"id": t.get("id"), "text": t.get("text"),
                        "status": t.get("status"),
                        "blocked_window": t.get("blocked_window"),
                        "blocked_at": t.get("blocked_at"),
                        "blocked_ms": t.get("blocked_ms"),
                        "reminded_at": t.get("reminded_at"),
                        "resume_requested": t.get("resume_requested")})
    return out


def _stats() -> dict:
    all_t = _load_queue() + _load_done()
    blocked = [t for t in all_t if t.get("blocked_at")
               or t.get("status") in ("blocked_uac", "waiting_human")
               or t.get("resumed_from")]
    blocked_uac_count = len(blocked)
    bms = [float(t["blocked_ms"]) for t in blocked if t.get("blocked_ms")]
    avg_blocked_ms = round(sum(bms) / len(bms), 1) if bms else 0.0
    requested = sum(1 for t in all_t if t.get("resume_requested"))
    succeeded = sum(1 for t in all_t if t.get("resume_succeeded"))
    resume_success_rate = round(succeeded / requested * 100, 1) if requested else 100.0
    human = sum(1 for t in all_t if t.get("status") == "waiting_human"
                or t.get("human_intervention"))
    return {"blocked_uac_count": blocked_uac_count, "avg_blocked_ms": avg_blocked_ms,
            "resume_success_rate": resume_success_rate,
            "human_intervention_count": human,
            "resume_requested": requested, "resume_succeeded": succeeded}


def _recent(limit: int = 20) -> list[dict]:
    rows = []
    for t in _load_queue() + _load_done():
        rows.append({
            "id": t.get("id"), "text": t.get("text"),
            "status": t.get("status"), "attempts": t.get("attempts"),
            "elapsed_ms": t.get("elapsed_ms"), "err": t.get("last_err"),
            "ts": t.get("created"),
        })
    rows.sort(key=lambda r: r.get("ts") or "", reverse=True)
    return rows[:limit]


def status() -> dict:
    meta = _worker_meta()
    current = None
    for t in _load_queue():
        if t.get("status") == "running":
            current = {"id": t["id"], "text": t.get("text"),
                       "attempt": t.get("attempts"),
                       "started_ms": t.get("started_at")}
            break
    return {"counts": _counts(), "current": current,
            "recent": _recent(20), "blocked": _blocked_view(), "stats": _stats(),
            "worker": meta,
            "default_tier": DEFAULT_TIER,
            "note": "新装无 current 概念；队列任务默认按 L1 计，未改动 L3 门禁逻辑"}


def drain() -> dict:
    """一次性把到期任务跑完（不常驻）。"""
    return run_worker(once=True)


# ------------------------------------------------------------------ 自启注册表
def _reg_command() -> str:
    pythonw = sys.executable.replace("python.exe", "pythonw.exe")
    script = str(ROOT / "dp" / "cli.py")
    return f'"{pythonw}" -X utf8 "{script}" taskq worker'


def autostart(on: bool) -> dict:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, REG_VALUE_NAME, 0, winreg.REG_SZ,
                                  _reg_command())
            else:
                try:
                    winreg.DeleteValue(k, REG_VALUE_NAME)
                except FileNotFoundError:
                    pass
        _event("autostart", on=on, command=_reg_command())
        return {"ok": True, "autostart": on, "command": _reg_command()}
    except Exception as e:
        return {"ok": False, "code": "REG_FAIL", "msg": f"{type(e).__name__}: {e}"}


def autostart_state() -> dict:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_KEY, 0,
                            winreg.KEY_READ) as k:
            try:
                cmd, _ = winreg.QueryValueEx(k, REG_VALUE_NAME)
                return {"autostart": True, "command": cmd}
            except FileNotFoundError:
                return {"autostart": False, "command": ""}
    except Exception as e:
        return {"autostart": False, "error": f"{type(e).__name__}: {e}"}


# ------------------------------------------------------------------ 停止
def stop(wait_s: float = 6.0) -> dict:
    """标志位 + pid 优雅停；不删自启注册表值。"""
    _ensure()
    meta = _worker_meta()
    if not meta["alive"]:
        try:
            STOP_FLAG.unlink(missing_ok=True)
        except Exception:
            pass
        return {"stopped": False, "why": "没有运行中的 worker", "worker": meta}

    STOP_FLAG.write_text("stop", encoding="utf-8")
    deadline = time.time() + wait_s
    stopped = False
    while time.time() < deadline:
        time.sleep(0.5)
        if not _pid_alive(meta["pid"]):
            stopped = True
            break
    if not stopped:
        # 兜底：标志位没被及时响应再强杀（仅 worker 进程）
        try:
            subprocess.run(["taskkill", "/PID", str(meta["pid"]), "/F"],
                           capture_output=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            stopped = not _pid_alive(meta["pid"])
        except Exception:
            stopped = False
    try:
        STOP_FLAG.unlink(missing_ok=True)
    except Exception:
        pass
    return {"stopped": stopped, "pid": meta["pid"], "worker": _worker_meta()}


# ------------------------------------------------------------------ CLI
USAGE = "enqueue --text .. --kind probe|intent [--fail-times N] | list | worker | status | stop | drain | autostart on|off"


def cli(argv: list[str]) -> dict:
    import argparse
    p = argparse.ArgumentParser(prog="dp taskq", add_help=True)
    p.add_argument("action", nargs="?",
                   choices=["enqueue", "list", "worker", "status", "stop", "drain",
                            "autostart", "resume", "cancel"])
    p.add_argument("--goal", default="", help="任务文本（避免与全局 --text 冲突）")
    p.add_argument("--kind", default="probe", choices=["probe", "intent"])
    p.add_argument("--fail-times", type=int, default=0)
    p.add_argument("--tier", default="")
    p.add_argument("--delay-s", type=float, default=0.0)
    p.add_argument("--sleep-s", type=float, default=0.0)
    p.add_argument("--simulate-uac", action="store_true", help="测试钩子：进入 blocked_uac")
    p.add_argument("--idem-key", default="", help="幂等键：同键在途任务不重复入队")
    p.add_argument("--id", default="", help="resume/cancel 的任务 id")
    p.add_argument("--confirm", action="store_true", help="写操作确认位")
    p.add_argument("--on", action="store_true")
    p.add_argument("--off", action="store_true")
    try:
        a = p.parse_args(argv)
    except SystemExit:
        return envelope("taskq", ok=False, code="BAD_ARGS")

    action = a.action or "status"

    if action == "enqueue":
        r = enqueue(a.goal, a.kind, a.fail_times, a.tier, a.delay_s, a.sleep_s,
                    simulate_uac=a.simulate_uac, idem_key=a.idem_key)
        return envelope("taskq.enqueue", r, ok=bool(r.get("ok")),
                        code=None if r.get("ok") else r.get("code"),
                        msg=r.get("msg"))
    if action == "resume":
        r = resume(a.id, a.confirm)
        return envelope("taskq.resume", r, ok=bool(r.get("ok")),
                        code=None if r.get("ok") else r.get("code"),
                        msg=r.get("msg"))
    if action == "cancel":
        r = cancel(a.id, a.confirm)
        return envelope("taskq.cancel", r, ok=bool(r.get("ok")),
                        code=None if r.get("ok") else r.get("code"),
                        msg=r.get("msg"))
    if action in ("status", "list"):
        return envelope("taskq.status", status())
    if action == "worker":
        r = run_worker(once=False)
        return envelope("taskq.worker", r, ok=bool(r.get("ok")),
                        code=None if r.get("ok") else r.get("code"),
                        msg=r.get("msg"))
    if action == "drain":
        return envelope("taskq.drain", drain())
    if action == "stop":
        return envelope("taskq.stop", stop())
    if action == "autostart":
        if a.off:
            r = autostart(False)
        elif a.on:
            r = autostart(True)
        else:
            r = autostart_state()
        return envelope("taskq.autostart", r, ok=bool(r.get("ok", True)),
                        code=None if r.get("ok", True) else r.get("code"),
                        msg=r.get("msg"))
    return envelope("taskq", {"usage": USAGE}, ok=False, code="BAD_ARG",
                    msg=f"未知子命令 {action}")
