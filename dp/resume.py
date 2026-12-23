# -*- coding: utf-8 -*-
"""空闲续跑：人走之后，自动接着做上一件没做完的事。

角色分工：
1) 任务侧（soak / 签到剧本 / 安装链 / 批量渲染）
   - 要收手（让路、超时、中断）时调 ``save()`` 落一个检查点，说明"我是谁、
     从哪一步接着跑、怎么起"；
   - 正常做完调 ``done()`` 把检查点清掉，避免被无意义地重跑。

2) 监督侧（``dp/resume_watch.py``，登录常驻）
   - 每 ``WATCH_INTERVAL`` 秒看一次：桌面必须已解锁（输入桌面是 Default）+
     连续空闲 ≥ 检查点里的 ``min_idle_s``（默认 600s，和"闲置 10 分钟"口径一致）
     → 原子认领（.json → .running.json）→ 分离进程起 ``resume_cmd``。
   - 一任务一时刻只认领一次；起不来也计数，``attempts >= max_attempts`` 就停机留证，
     不无限重试（避免"人不在就一直点"）。
   - 人在时绝不认领；任务脚本自己仍必须调 ``dp.idle.should_yield()``，
     人一回来立刻收手并重新 ``save()`` 回来。

安全约定：
- 只认领显式 ``auto_resume=True`` 的检查点；未声明的一律等人。
- 起进程用 DETACHED_PROCESS，不继承本进程控制台，避免把监督者一起弄死。
- 所有认领/起进程/失败都写 ``data/resume/resume.jsonl``，可事后追。
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from .util import ROOT, DATA

RESUME_DIR = DATA / "resume"
AUDIT_PATH = RESUME_DIR / "resume.jsonl"
EVIDENCE_DIR = RESUME_DIR / "evidence"
DEFAULT_MIN_IDLE_S = 600.0        # 人走多久才接手：10 分钟
DEFAULT_MAX_ATTEMPTS = 3
WATCH_INTERVAL = 15.0

_SAFE_CHARS = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-_"


def _dir() -> Path:
    RESUME_DIR.mkdir(parents=True, exist_ok=True)
    return RESUME_DIR


def _key(task: str) -> str:
    """任务名 → 安全文件名（只留字母数字和 -_，其余变 _）。中文任务名做哈希后缀。"""
    t = str(task or "").strip()
    if not t:
        raise ValueError("task 不能为空")
    body = "".join(c if c in _SAFE_CHARS else "_" for c in t)[:40]
    if body.strip("_") == "" or any(ord(c) > 127 for c in t):
        import hashlib
        body = (body[:20] + "-" + hashlib.sha1(t.encode("utf-8")).hexdigest()[:8])
    return body


def _audit(ev: dict) -> None:
    try:
        ev = dict(ev)
        ev.setdefault("ts", time.strftime("%Y-%m-%d %H:%M:%S"))
        with _dir().joinpath("resume.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _path(task: str, state: str = "pending") -> Path:
    k = _key(task)
    if state == "pending":
        return _dir() / f"{k}.json"
    if state == "running":
        return _dir() / f"{k}.running.json"
    if state == "failed":
        return _dir() / f"{k}.failed.json"
    return _dir() / f"{k}.{state}.json"


def save(task: str, resume_cmd, cwd=None, min_idle_s: float = DEFAULT_MIN_IDLE_S,
         max_attempts: int = DEFAULT_MAX_ATTEMPTS, stage: str = "", note: str = "",
         auto_resume: bool = True, extra: dict | None = None,
         idem_key: str = "") -> dict:
    """落/更新检查点。resume_cmd 是 argv 列表，例如
    ["D:\\\\Apps\\\\Qiaoshou\\\\.venv\\\\Scripts\\\\python.exe", "-X", "utf8", "_cache\\\\soak_3h.py", ...]。

    idem_key 幂等键：同键已有 pending/running 检查点时直接返回既有记录，
    不重复落第二份（避免同一任务被重复拉起两遍）。
    """
    if isinstance(resume_cmd, str):
        resume_cmd = [resume_cmd]
    cmd = [str(x) for x in (resume_cmd or [])]
    if not cmd:
        raise ValueError("resume_cmd 不能为空")
    prev = load(task) or {}
    # 幂等去重：同键已在排队/执行中的检查点，不重复武装
    if idem_key:
        for existing in list_all():
            if existing.get("idem_key") == idem_key and existing.get("_state") in (
                    "pending", "running"):
                return existing
    rec = {
        "task": str(task),
        "stage": str(stage or prev.get("stage") or ""),
        "note": str(note or prev.get("note") or ""),
        "resume_cmd": cmd,
        "cwd": str(cwd or prev.get("cwd") or ROOT),
        "auto_resume": bool(auto_resume),
        "min_idle_s": float(min_idle_s),
        "max_attempts": int(max_attempts),
        "attempts": int(prev.get("attempts") or 0),
        "idem_key": str(idem_key or prev.get("idem_key") or ""),
        "created": prev.get("created") or time.strftime("%Y-%m-%d %H:%M:%S"),
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "extra": dict(extra or prev.get("extra") or {}),
    }
    p = _path(rec["task"], "pending")
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    _audit({"ev": "arm", "task": rec["task"], "stage": rec["stage"],
            "attempts": rec["attempts"], "min_idle_s": rec["min_idle_s"],
            "idem_key": rec["idem_key"], "cmd": cmd})
    return rec


def load(task: str) -> dict | None:
    for st in ("pending", "running"):
        p = _path(task, st)
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
    return None


def list_all() -> list[dict]:
    out = []
    d = _dir()
    for p in sorted(d.glob("*.running.json")) + sorted(d.glob("*.json")):
        if p.name == "resume.jsonl":
            continue
        try:
            rec = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        rec["_state"] = "running" if p.name.endswith(".running.json") else "pending"
        rec["_path"] = str(p)
        out.append(rec)
    return out


def done(task: str, result: str = "ok") -> None:
    """任务正常完成：清掉检查点（连同残留的 running / failed 态）。"""
    removed = []
    for st in ("pending", "running", "failed"):
        p = _path(task, st)
        if p.exists():
            try:
                p.unlink()
                removed.append(st)
            except OSError:
                pass
    _audit({"ev": "done", "task": _key(task), "result": result, "removed": removed})


def is_eligible(rec: dict, idle_s: float, unlocked: bool) -> tuple[bool, str]:
    """纯函数，便于离线用例。返回 (能不能续跑, 原因)。"""
    if not rec.get("auto_resume"):
        return False, "no-auto-resume"
    if not unlocked:
        return False, "locked-screen"
    if int(rec.get("attempts") or 0) >= int(rec.get("max_attempts") or DEFAULT_MAX_ATTEMPTS):
        return False, "attempts-exhausted"
    need = float(rec.get("min_idle_s") or DEFAULT_MIN_IDLE_S)
    if float(idle_s) < need:
        return False, "user-present"
    return True, "ok"


def claim(task: str) -> dict | None:
    """原子认领：pending → running。抢不到（已被人拿走）返回 None。"""
    src = _path(task, "pending")
    dst = _path(task, "running")
    if not src.exists():
        return None
    try:
        os.replace(src, dst)          # 同盘改名是原子的，谁先改谁拿到
    except OSError:
        return None
    rec = load(task) or {}
    rec["attempts"] = int(rec.get("attempts") or 0) + 1
    rec["claimed"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp = dst.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, dst)
    _audit({"ev": "claim", "task": _key(task), "attempts": rec["attempts"],
            "stage": rec.get("stage")})
    return rec


def set_pid(task: str, pid: int) -> None:
    """把续跑进程号记进 running 记录，供监督者判活。"""
    p = _path(task, "running")
    if not p.exists():
        return
    try:
        rec = json.loads(p.read_text(encoding="utf-8-sig"))
        rec["pid"] = int(pid)
        p.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def spawn(rec: dict, resume: bool = True) -> dict:
    """分离起任务进程；输出/错误落 data/resume/<task>.log，不阻塞监督者。"""
    cmd = list(rec.get("resume_cmd") or [])
    if not cmd:
        return {"ok": False, "why": "empty-cmd"}
    cwd = rec.get("cwd") or str(ROOT)
    env = dict(os.environ)
    if resume:
        env["DP_RESUME"] = "1"
        env["DP_RESUME_STAGE"] = str(rec.get("stage") or "")
    logp = _dir() / (_key(rec["task"]) + ".log")
    flags = 0
    if os.name == "nt":
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                 | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    try:
        with logp.open("a", encoding="utf-8") as lg:
            lg.write(f"\n===== resume {time.strftime('%Y-%m-%d %H:%M:%S')} "
                     f"stage={rec.get('stage')} attempts={rec.get('attempts')} =====\n")
            p = subprocess.Popen(cmd, cwd=cwd, env=env,
                                 stdout=lg, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, creationflags=flags,
                                 close_fds=True)
    except Exception as e:
        _audit({"ev": "spawn-fail", "task": _key(rec.get("task")), "why": f"{type(e).__name__}: {e}"})
        return {"ok": False, "why": f"{type(e).__name__}: {e}"}
    _audit({"ev": "spawn", "task": _key(rec.get("task")), "pid": p.pid,
            "stage": rec.get("stage"), "cmd": cmd})
    return {"ok": True, "pid": p.pid, "log": str(logp)}


def release_back(task: str, why: str = "") -> None:
    """认领后起不来：退回 pending 并保留 attempts 计数，等下一次空闲（有上限）。"""
    src = _path(task, "running")
    if not src.exists():
        return
    try:
        os.replace(src, _path(task, "pending"))
    except OSError:
        return
    _audit({"ev": "release", "task": _key(task), "why": why})


def give_up(task: str, why: str = "") -> None:
    """重试用尽：转 failed 态留证，不再自动接手。"""
    src = _path(task, "running")
    if not src.exists():
        return
    try:
        os.replace(src, _path(task, "failed"))
    except OSError:
        return
    _audit({"ev": "give-up", "task": _key(task), "why": why})


# ---------------------------------------------------------------- 线十二：续跑证据
def write_evidence(task: str, action: str, detail: dict | None = None) -> Path:
    """写一份续跑证据 JSON：data/resume/evidence/<task>.json。

    记录「什么时候、由谁、为哪个任务、做了什么接续动作、结果如何」，
    供重启后复盘与设置页只读展示；只写本地文件，不出网。
    """
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    rec = {
        "task": str(task),
        "action": str(action),
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ts": time.time(),
        "detail": dict(detail or {}),
    }
    p = EVIDENCE_DIR / f"{_key(task)}.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return p


def pending_for_boot() -> list[dict]:
    """跨重启待续跑清单：auto_resume 且未用尽尝试次数的检查点（只读汇总）。"""
    out: list[dict] = []
    for r in list_all():
        if not r.get("auto_resume"):
            continue
        if int(r.get("attempts") or 0) >= int(r.get("max_attempts") or DEFAULT_MAX_ATTEMPTS):
            continue
        out.append({"task": r.get("task"), "state": r.get("_state"),
                    "stage": r.get("stage"), "attempts": r.get("attempts"),
                    "idem_key": r.get("idem_key")})
    return out


def find_by_idem_key(key: str) -> dict | None:
    """按幂等键找在途检查点（重复武装去重）。"""
    if not key:
        return None
    for r in list_all():
        if r.get("idem_key") == key:
            return r
    return None
