# -*- coding: utf-8 -*-
"""adshield 守护进程单实例锁：PID 文件（JSON，兼容旧版纯数字）+ 命令行存活校验。

纪律：
- 模块不自己 print 业务内容，返回 dict；
- 存活判定走 OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)；
- psutil 仅用于读命令行/父进程，缺失时降级为只信 pidfile，不抛异常；
- 不碰注册表、不碰自启；终止沿用现有 taskkill 思路，只收匹配本工程的守护进程。
"""
from __future__ import annotations

import ctypes
import json
import os
import secrets
import subprocess
import time
from ctypes import wintypes as wt
from pathlib import Path

from .util import LOGDIR, ROOT

PIDFILE = LOGDIR / "adshield.pid"

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259

_kernel32 = ctypes.windll.kernel32

# 命令行匹配：必须含 "adshield daemon"，且指向本工程（root 路径或 cli.py 标记）
_MARK = "adshield daemon"
_ROOT_NORM = str(ROOT).lower().replace("\\", "/")
_CLI_MARK = "cli.py"


def pid_alive(pid: int) -> bool:
    """OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION) 判定进程是否仍存活。"""
    if not pid or pid <= 0:
        return False
    h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    try:
        exit_code = wt.DWORD()
        if not _kernel32.GetExitCodeProcess(h, ctypes.byref(exit_code)):
            return False
        return exit_code.value == STILL_ACTIVE
    finally:
        _kernel32.CloseHandle(h)


def _psutil():
    try:
        import psutil  # noqa: PLC0415  延迟导入，缺失时降级
        return psutil
    except Exception:
        return None


def _cmdline_match(cmd: str) -> bool:
    low = cmd.lower().replace("\\", "/")
    if _MARK not in low:
        return False
    return (_ROOT_NORM in low) or (_CLI_MARK in low)


def _cmdline_for_pid(pid: int) -> str | None:
    """尽力取 pid 命令行；psutil 缺失/进程消失/拒绝访问返回 None（视为未核验）。"""
    ps = _psutil()
    if ps is None:
        return None
    try:
        p = ps.Process(pid)
        return " ".join(p.cmdline() or [])
    except (ps.NoSuchProcess, ps.AccessDenied, ps.ZombieProcess):
        return None


def _exe_path(p) -> str:
    """尽力取进程可执行路径；取不到回退命令行首项。"""
    try:
        return p.exe() or ""
    except Exception:
        try:
            return (p.info.get("cmdline") or [""])[0]
        except Exception:
            return ""


def _role_of(exe: str) -> str:
    """区分 venv 启动器(shim) 与真实解释器。

    venv Scripts\\pythonw.exe 是壳，会再派生 base 解释器跑脚本；
    单实例判定只认真实解释器，壳父进程不算存量实例。
    """
    norm = (exe or "").lower().replace("\\", "/")
    if "/.venv/scripts/" in norm:
        return "launcher"
    return "interpreter"


def iter_daemon_processes(exclude_pid: int | None = None,
                          interpreter_only: bool = False) -> list[dict]:
    """枚举命令行匹配本工程 adshield daemon 的存活进程。

    interpreter_only=True 时只返回真实解释器（排除 venv 壳父进程）。
    """
    ps = _psutil()
    out: list[dict] = []
    if ps is None:
        return out
    me = exclude_pid if exclude_pid is not None else os.getpid()
    for p in ps.process_iter(["pid", "ppid", "cmdline"]):
        try:
            if p.pid == me:
                continue
            cmd = " ".join(p.info.get("cmdline") or [])
            if not _cmdline_match(cmd):
                continue
            exe = _exe_path(p)
            role = _role_of(exe)
            if interpreter_only and role != "interpreter":
                continue
            if not pid_alive(p.pid):
                continue
            out.append({"pid": p.pid, "ppid": p.info.get("ppid"),
                        "role": role, "exe": exe, "cmdline": cmd})
        except (ps.NoSuchProcess, ps.AccessDenied, ps.ZombieProcess):
            continue
    return out


def _as_int(v) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def read_pidfile() -> dict:
    """读取 pidfile；兼容旧版纯数字。损坏/空文件返回 {}。

    返回字段：pid / launcher / started / last_tick / token（锁口令）。
    """
    if not PIDFILE.exists():
        return {}
    raw = PIDFILE.read_text(encoding="utf-8-sig").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    if isinstance(data, dict):
        return {"pid": _as_int(data.get("pid")), "launcher": _as_int(data.get("launcher")),
                "started": data.get("started"), "last_tick": data.get("last_tick"),
                "token": data.get("token") or ""}
    return {"pid": _as_int(data), "launcher": None, "started": None,
            "last_tick": None, "token": "", "legacy": True}


def write_pidfile(pid: int, launcher: int | None = None,
                  token: str | None = None) -> None:
    """写入 JSON pidfile：解释器 pid + 启动器(父进程) pid + 启动时间 + 锁口令。"""
    payload = {"pid": pid, "launcher": launcher, "started": time.time(),
               "last_tick": time.time(), "token": token or secrets.token_hex(8)}
    PIDFILE.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def remove_pidfile() -> None:
    PIDFILE.unlink(missing_ok=True)


def find_existing(exclude_pid: int | None = None) -> dict | None:
    """返回已存活的守护实例；无则 None（并顺手清掉陈旧 pidfile）。

    判定顺序：pidfile 记录的 pid/launcher 存活校验 → 命令行兜底扫描。
    """
    me = exclude_pid if exclude_pid is not None else os.getpid()
    rec = read_pidfile()
    found: list[dict] = []
    seen: set[int] = set()

    def _add(pid: int | None, source: str, cmdline: str | None = None) -> None:
        if not pid or pid == me or pid in seen:
            return
        if not pid_alive(pid):
            return
        if source == "pidfile":
            # pidfile 来源同样过命令行匹配：PID 复用后无关进程不得被当存量实例
            cmd = cmdline or _cmdline_for_pid(pid)
            if cmd is not None and not _cmdline_match(cmd):
                return
        seen.add(pid)
        found.append({"pid": pid, "source": source, "cmdline": cmdline})

    _add(rec.get("pid"), "pidfile")
    _add(rec.get("launcher"), "pidfile")
    for p in iter_daemon_processes(exclude_pid=me, interpreter_only=True):
        _add(p["pid"], "cmdline", p["cmdline"])

    if not found:
        remove_pidfile()
        return None
    return {"candidates": found, "pid": found[0]["pid"]}


def _terminate(pid: int) -> dict:
    """沿用现有 taskkill 思路：/F 强制；/T 连 venv shim 派生的子进程一起收。"""
    r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                      capture_output=True, text=True, encoding="utf-8", errors="replace")
    return {"pid": pid, "returncode": r.returncode,
            "out": (r.stdout or r.stderr or "").strip()[:160]}


def stop_daemons() -> dict:
    """终止 pidfile 记录 + 命令行扫描到的全部存活守护进程，最后删 pidfile。

    pidfile 来源的 pid 终止前必须命令行匹配本工程；不匹配（PID 复用/无关进程）
    记入 skipped 拒杀，避免 taskkill /T /F 误伤。
    """
    rec = read_pidfile()
    targets: list[int] = []
    for pid in (rec.get("pid"), rec.get("launcher")):
        if pid and pid not in targets:
            targets.append(pid)

    killed: list[int] = []
    already_dead: list[int] = []
    skipped: list[int] = []

    for pid in targets:
        if not pid_alive(pid):
            already_dead.append(pid)
            continue
        cmd = _cmdline_for_pid(pid)
        if cmd is not None and not _cmdline_match(cmd):
            skipped.append(pid)
            continue
        _terminate(pid)
        killed.append(pid)

    # 命令行兜底：清掉 pidfile 没记下的其余存活守护
    for p in iter_daemon_processes(exclude_pid=None):
        if p["pid"] in killed:
            continue
        if pid_alive(p["pid"]):
            _terminate(p["pid"])
            killed.append(p["pid"])

    remove_pidfile()
    return {"stopped": bool(killed), "pids": killed,
            "already_dead": already_dead, "skipped": skipped}

