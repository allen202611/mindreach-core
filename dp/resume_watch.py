# -*- coding: utf-8 -*-
"""空闲续跑监督者：每 15 秒看一次「人走了没有、桌面锁没锁」，
合格就认领 data/resume/ 下的检查点，分离起任务；人一回来任务自己让路再落检查点。

用法：
  python -X utf8 dp\\resume_watch.py --once        # 跑一轮（给计划任务用）
  python -X utf8 dp\\resume_watch.py --status      # 看有哪些检查点
  python -X utf8 dp\\resume_watch.py --loop 15     # 常驻（登录时拉起）

安全：
- 锁屏不清醒（输入桌面不是 Default）→ 一律不动；
- 同一时刻只允许一个续跑任务在跑，避免两个任务抢屏幕；
- 只认 auto_resume=True 的检查点；重试到上限转 failed，不再自动接手。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dp import resume                      # noqa: E402
from dp.idle import idle_seconds           # noqa: E402

UOI_NAME = 2
DESKTOP_READOBJECTS = 0x0001


def input_desktop_name() -> str:
    """当前输入桌面名。锁屏时通常是 Winlogon/LogonUI，正常是 Default。"""
    try:
        u = ctypes.windll.user32
        h = u.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
        if not h:
            return ""
        try:
            buf = ctypes.create_string_buffer(256)
            need = ctypes.c_ulong(0)
            if not u.GetUserObjectInformationA(ctypes.c_void_p(h), UOI_NAME,
                                               buf, 256, ctypes.byref(need)):
                return ""
            return buf.value.decode("mbcs", "replace")
        finally:
            u.CloseDesktop(ctypes.c_void_p(h))
    except Exception:
        return ""


def is_unlocked() -> bool:
    name = input_desktop_name()
    # 拿不到名字时保守判成"锁着"，宁可不接手
    return name.strip().lower() == "default"


def _pid_alive(pid: int | None) -> bool:
    """进程还在不在。Windows 用 OpenProcess 判，避免 os.kill(pid,0) 在 Win 上语义不一致。"""
    if not pid:
        return False
    try:
        import os as _os
        if _os.name == "nt":
            k = ctypes.windll.kernel32
            h = k.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            code = ctypes.c_ulong(0)
            try:
                if not k.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code)):
                    return False
                return code.value == 259                     # STILL_ACTIVE
            finally:
                k.CloseHandle(ctypes.c_void_p(h))
        _os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def _task_running() -> dict | None:
    """已经有一个续跑任务在跑（pid 还活着）就返回它。"""
    for rec in resume.list_all():
        if rec.get("_state") == "running" and _pid_alive(rec.get("pid")):
            return rec
    return None


def tick(dry_run: bool = False) -> list[dict]:
    idle = idle_seconds()
    unlocked = is_unlocked()
    actions: list[dict] = []

    # 1) 清理"起过但进程已死"的残留 running 态：回退 pending 保留检查点，
    #    不直接删文件（否则检查点丢失、无法按幂等键重跑）；重试用尽转 failed。
    for rec in resume.list_all():
        if rec.get("_state") != "running":
            continue
        if rec.get("pid") and not _pid_alive(rec["pid"]):
            ev = "stale-release"
            if not dry_run:
                attempts = int(rec.get("attempts") or 0)
                max_a = int(rec.get("max_attempts") or 3)
                if attempts >= max_a:
                    resume.give_up(rec["task"], "stale-process-exited-exhausted")
                    ev = "stale-giveup"
                else:
                    resume.release_back(rec["task"], "stale-process-exited")
            actions.append({"ev": ev, "task": rec.get("task"),
                            "pid": rec.get("pid"), "attempts": rec.get("attempts")})

    # 2) 同一时刻只跑一个
    busy = _task_running()
    if busy:
        return actions + [{"ev": "busy", "task": busy.get("task"),
                           "idle_s": round(idle, 1), "unlocked": unlocked}]

    # 3) 按空闲时长从久到近，认领合格的
    pend = [r for r in resume.list_all() if r.get("_state") == "pending"]
    pend.sort(key=lambda r: -float(r.get("min_idle_s") or 0))
    for rec in pend:
        ok, why = resume.is_eligible(rec, idle, unlocked)
        if not ok:
            actions.append({"ev": "skip", "task": rec.get("task"), "why": why,
                            "idle_s": round(idle, 1)})
            continue
        if dry_run:
            actions.append({"ev": "would-claim", "task": rec.get("task")})
            continue
        claimed = resume.claim(rec["task"])
        if not claimed:
            actions.append({"ev": "claim-race", "task": rec.get("task")})
            continue
        sp = resume.spawn(claimed, resume=True)
        if sp.get("ok"):
            resume.set_pid(claimed["task"], sp["pid"])
            actions.append({"ev": "resumed", "task": claimed.get("task"),
                            "stage": claimed.get("stage"), "pid": sp["pid"],
                            "attempts": claimed.get("attempts")})
            resume.write_evidence(claimed["task"], "spawn",
                                  {"pid": sp["pid"], "stage": claimed.get("stage"),
                                   "attempts": claimed.get("attempts")})
        else:
            if int(claimed.get("attempts") or 0) >= int(claimed.get("max_attempts") or 3):
                resume.give_up(claimed["task"], sp.get("why") or "")
                actions.append({"ev": "give-up", "task": claimed.get("task"),
                                "why": sp.get("why")})
                resume.write_evidence(claimed["task"], "give-up",
                                      {"why": sp.get("why")})
            else:
                resume.release_back(claimed["task"], sp.get("why") or "")
                actions.append({"ev": "release", "task": claimed.get("task"),
                                "why": sp.get("why")})
        break          # 一次只接一个
    return actions


def status() -> dict:
    idle = idle_seconds()
    unlocked = is_unlocked()
    recs = []
    for r in resume.list_all():
        ok, why = resume.is_eligible(r, idle, unlocked)
        recs.append({"task": r.get("task"), "state": r.get("_state"),
                     "stage": r.get("stage"), "attempts": r.get("attempts"),
                     "min_idle_s": r.get("min_idle_s"), "eligible": ok, "why": why})
    return {"idle_s": round(idle, 1), "unlocked": unlocked,
            "desktop": input_desktop_name(), "checkpoints": recs}


def _single_instance() -> bool:
    """只允许一个常驻监督者；已有活着的就退出（防手动重复拉起打架）。

    pidfile 记 pid / started / token（锁口令）；旧 pid 已死则覆盖接管，
    不沿用旧口令。PID 复用后无关进程不会被误判为存量监督者。
    """
    import os
    import json
    import secrets
    pidf = resume._dir() / "watch.pid"
    rec: dict = {}
    try:
        if pidf.exists():
            rec = json.loads(pidf.read_text(encoding="utf-8-sig"))
    except Exception:
        rec = {}
    old = int(rec.get("pid") or 0)
    if old and old != os.getpid() and _pid_alive(old):
        return False
    payload = {"pid": os.getpid(), "started": time.time(),
               "token": secrets.token_hex(8)}
    try:
        pidf.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="空闲续跑监督者")
    ap.add_argument("--once", action="store_true", help="跑一轮就退出（计划任务用）")
    ap.add_argument("--loop", type=float, default=0, help="常驻间隔秒（默认 15）")
    ap.add_argument("--interval", type=float, default=resume.WATCH_INTERVAL)
    ap.add_argument("--status", action="store_true", help="只看状态，不动手")
    ap.add_argument("--dry-run", action="store_true", help="只判不跑")
    a = ap.parse_args()

    if a.status:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
        return 0
    if a.once:
        acts = tick(dry_run=a.dry_run)
        print(json.dumps(acts, ensure_ascii=False))
        return 0
    iv = float(a.loop or a.interval or resume.WATCH_INTERVAL)
    if not _single_instance():
        print("[resume-watch] 已有监督者在跑，退出", flush=True)
        return 0
    print(f"[resume-watch] loop {iv}s pid={__import__('os').getpid()}", flush=True)
    while True:
        try:
            acts = tick()
            for ev in acts:
                print(json.dumps(ev, ensure_ascii=False), flush=True)
        except Exception as e:
            print(json.dumps({"ev": "tick-error", "why": f"{type(e).__name__}: {e}"},
                             ensure_ascii=False), flush=True)
        time.sleep(iv)


if __name__ == "__main__":
    raise SystemExit(main())
