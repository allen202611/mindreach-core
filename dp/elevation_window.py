# -*- coding: utf-8 -*-
"""二级：任务期静默提权窗口（主路径）。

纪律
----
* 只在任务期开窗：任务开始前把
  ``HKLM\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Policies\\System`` 的
  ``ConsentPromptBehaviorAdmin``、``PromptOnSecureDesktop`` 置 0；``EnableLUA`` 保持 1，
  不整体关闭 UAC。
* 任务结束（成功/失败/超时/进程被杀）一律还原原始值；原始值先落盘，区分
  「值不存在 / 存在为 0 / 存在为 5」三种情形；异常退出后下次启动自检还原。
* 写 HKLM 必须由服务代跑（svc_exec RPC），本模块不直接 winreg 写 HKLM。
* 窗口按任务开，不按机器常开；三档：silent / self_only / system_default。
* 当前账户不是管理员时返回 NEEDS_ADMIN，不静默失败。

审计：``logs/elevation.jsonl``（open/close/heal/fixture），兼容行写
``logs/ladder.jsonl``（phase="elevation_window"）。
"""
from __future__ import annotations

import ctypes
import json
import time
import winreg
from pathlib import Path

from .util import ROOT, LOGDIR, now_iso, load_config, envelope
from . import svc_exec

POLICY_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System"
WINDOW_VALUES = ["ConsentPromptBehaviorAdmin", "PromptOnSecureDesktop"]
LOCK_VALUE = "EnableLUA"  # 保持 1，任何模式都不改

DATA_DIR = ROOT / "data" / "elevation"
STATE_FILE = DATA_DIR / "state.json"
BASELINE_FILE = DATA_DIR / "baseline.json"
AUDIT_PATH = LOGDIR / "elevation.jsonl"
LADDER_PATH = LOGDIR / "ladder.jsonl"

MODES = ("silent", "self_only", "system_default")
MODE_DESC = {
    "silent": "静默提权（无人值守推荐，需管理员账户）：开窗期间本机提权不询问",
    "self_only": "仅巧手自身动作静默：窗口只围绕巧手发起的动作开启",
    "system_default": "保持系统默认：不开静默窗口，UAC 让路状态机作为兜底",
}


# ------------------------------------------------------------------ 基础
def _ensure() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _read_policy() -> dict:
    """读当前策略值（只读，本会话可直接读 HKLM）。区分 present / value。"""
    out: dict[str, dict] = {}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, POLICY_KEY, 0, winreg.KEY_READ) as k:
            for name in WINDOW_VALUES + [LOCK_VALUE]:
                try:
                    v, _t = winreg.QueryValueEx(k, name)
                    out[name] = {"present": True, "value": int(v)}
                except FileNotFoundError:
                    out[name] = {"present": False, "value": None}
    except Exception as e:
        out["_error"] = {"present": False, "value": None, "error": f"{type(e).__name__}: {e}"}
    return out


def _read_json(p: Path) -> dict:
    try:
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        pass
    return {}


def _write_json(p: Path, obj: dict) -> None:
    _ensure()
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def _audit(ev: str, task_id: str, **fields) -> None:
    row = {"ts": now_iso(), "ev": ev, "task_id": task_id, **fields}
    try:
        AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass
    try:
        ladder = {"ts": now_iso(), "tier": "SVC", "task_id": task_id, "step": 1,
                  "phase": "elevation_window", "rule": ev, "ok": bool(fields.get("ok", True)),
                  "err": fields.get("err") or "", "provider": "svc", "model": "",
                  "latency_ms": fields.get("elapsed_ms", 0)}
        with LADDER_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(ladder, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


def config_mode() -> str:
    cfg = load_config()
    m = (cfg.get("elevation") or {}).get("mode") or "system_default"
    return m if m in MODES else "system_default"


# ------------------------------------------------------------------ HKLM 写（走服务代跑）
def _reg_write(name: str, value: int) -> dict:
    return svc_exec.submit("reg_hklm_write",
                            {"key": "HKLM\\" + POLICY_KEY, "value": name,
                             "vtype": "REG_DWORD", "data": str(value)},
                            ttl_s=60, wait_s=10.0)


def _reg_delete(name: str) -> dict:
    return svc_exec.submit("reg_hklm_delete",
                           {"key": "HKLM\\" + POLICY_KEY, "value": name},
                           ttl_s=60, wait_s=10.0)


# ------------------------------------------------------------------ 开窗 / 还原
def open_window(task_id: str, mode: str | None = None,
                actor: str = "operator") -> dict:
    """任务开始前开窗：基线落盘 → 0/0。

    actor="service" 时跳过本地管理员判定（写 HKLM 本身由服务 SYSTEM 代跑）；
    actor="operator" 且当前非管理员 → NEEDS_ADMIN，不静默开窗。
    """
    mode = mode or config_mode()
    if mode not in MODES:
        return envelope("elevation.open", ok=False, code="BAD_MODE",
                        msg=f"mode 只能是 {MODES}，收到 {mode}")
    if mode == "system_default":
        return {"opened": False, "mode": mode, "reason": "system_default",
                "task_id": task_id}

    if actor != "service" and not is_admin():
        return envelope("elevation.open", ok=False, code="NEEDS_ADMIN",
                        msg="当前账户不是管理员：请提为管理员，或改由巧手服务（QiaoshouSvc）代跑；未静默开窗")

    state = _read_json(STATE_FILE)
    if state.get("open"):
        return envelope("elevation.open", ok=False, code="BUSY",
                        msg=f"已有开窗任务 {state.get('task_id')}，先还原再开新窗口")

    baseline = _read_policy()
    _write_json(BASELINE_FILE, {"task_id": task_id, "saved_at": now_iso(),
                                "baseline": baseline})

    writes = {}
    ok_all = True
    for name in WINDOW_VALUES:
        r = _reg_write(name, 0)
        writes[name] = {"ok": bool(r.get("ok")), "code": r.get("error", {}).get("code")}
        ok_all = ok_all and bool(r.get("ok"))

    if not ok_all:
        _audit("elevation_window_open", task_id, mode=mode, baseline=baseline,
               new={n: 0 for n in WINDOW_VALUES}, ok=False, writes=writes,
               err="REG_WRITE_FAIL")
        return envelope("elevation.open", ok=False, code="REG_WRITE_FAIL",
                        msg="开窗写 HKLM 失败，见 writes", writes=writes)

    _write_json(STATE_FILE, {"open": True, "task_id": task_id, "mode": mode,
                             "actor": actor, "opened_at": time.time(),
                             "opened_at_iso": now_iso(), "baseline_file": str(BASELINE_FILE)})
    _audit("elevation_window_open", task_id, mode=mode, actor=actor,
           baseline={k: v.get("value") for k, v in baseline.items()},
           new={n: 0 for n in WINDOW_VALUES}, ok=True, writes=writes)
    return {"opened": True, "mode": mode, "task_id": task_id,
            "baseline": baseline, "writes": writes}


def close_window(task_id: str | None = None) -> dict:
    """任务结束还原：按基线写回（原本存在→写原值；原本不存在→删除）。"""
    state = _read_json(STATE_FILE)
    if not state.get("open"):
        return {"closed": False, "reason": "no_open_window", "task_id": task_id}
    if task_id and state.get("task_id") != task_id:
        return envelope("elevation.close", ok=False, code="TASK_MISMATCH",
                        msg=f"开窗任务为 {state.get('task_id')}，与 {task_id} 不符")

    bl = _read_json(BASELINE_FILE).get("baseline") or _read_policy()
    restores: dict[str, dict] = {}
    ok_all = True
    for name in WINDOW_VALUES:
        entry = bl.get(name) or {"present": False, "value": None}
        if entry.get("present"):
            r = _reg_write(name, int(entry["value"]))
            restores[name] = {"action": "write", "value": entry["value"],
                              "ok": bool(r.get("ok")), "code": r.get("error", {}).get("code")}
        else:
            r = _reg_delete(name)
            restores[name] = {"action": "delete", "value": None,
                              "ok": bool(r.get("ok")), "code": r.get("error", {}).get("code")}
        ok_all = ok_all and bool(restores[name]["ok"])

    opened_at = float(state.get("opened_at") or 0)
    duration_ms = round((time.time() - opened_at) * 1000, 1) if opened_at else 0.0
    _audit("elevation_window_close", state.get("task_id"), mode=state.get("mode"),
           restores=restores, restore_ok=ok_all, elapsed_ms=duration_ms)
    STATE_FILE.unlink(missing_ok=True)
    return {"closed": True, "restore_ok": ok_all, "restores": restores,
            "duration_ms": duration_ms, "task_id": state.get("task_id")}


def self_heal() -> dict:
    """启动自检：若存在未还原的开窗状态，按基线还原。异常退出后下次启动生效。"""
    state = _read_json(STATE_FILE)
    if not state.get("open"):
        return {"healed": False, "reason": "no_pending_state"}
    bl = _read_json(BASELINE_FILE).get("baseline")
    current = _read_policy()
    drift = False
    restores: dict[str, dict] = {}
    ok_all = True
    if bl:
        for name in WINDOW_VALUES:
            entry = bl.get(name) or {"present": False, "value": None}
            cur = current.get(name) or {"present": False, "value": None}
            if entry.get("present") != cur.get("present") or entry.get("value") != cur.get("value"):
                drift = True
            if entry.get("present"):
                r = _reg_write(name, int(entry["value"]))
                restores[name] = {"action": "write", "value": entry["value"],
                                  "ok": bool(r.get("ok"))}
            else:
                r = _reg_delete(name)
                restores[name] = {"action": "delete", "value": None, "ok": bool(r.get("ok"))}
            ok_all = ok_all and bool(restores[name]["ok"])
    _audit("elevation_self_heal", state.get("task_id"), drift=drift,
           restores=restores, restore_ok=ok_all, ok=ok_all)
    STATE_FILE.unlink(missing_ok=True)
    return {"healed": True, "drift": drift, "restore_ok": ok_all, "restores": restores}


def apply_fixture(values: dict, task_id: str = "fixture") -> dict:
    """测试夹具：把策略临时改成指定值（如 Windows 默认档 5/1），审计标注 fixture。

    仅验收脚本使用；产品流程不调用。
    """
    writes = {}
    ok_all = True
    for name, value in values.items():
        r = _reg_write(name, int(value))
        writes[name] = {"ok": bool(r.get("ok")), "code": r.get("error", {}).get("code")}
        ok_all = ok_all and bool(r.get("ok"))
    _audit("fixture_apply", task_id, values=values, writes=writes, ok=ok_all)
    return {"fixture": True, "values": values, "writes": writes, "ok": ok_all}


# ------------------------------------------------------------------ 统计
def stats() -> dict:
    """累计开窗时长、还原成功率。数据来自 elevation.jsonl。"""
    opens: dict[str, float] = {}
    durations: list[float] = []
    closes = 0
    restore_ok = 0
    try:
        for line in AUDIT_PATH.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            ev = row.get("ev")
            tid = row.get("task_id")
            if ev == "elevation_window_open":
                opens[tid] = row.get("ts")
            elif ev == "elevation_window_close":
                closes += 1
                if row.get("restore_ok"):
                    restore_ok += 1
                if isinstance(row.get("elapsed_ms"), (int, float)):
                    durations.append(float(row["elapsed_ms"]))
    except Exception:
        pass
    return {"window_open_count": len(opens), "window_close_count": closes,
            "cumulative_open_ms": round(sum(durations), 1),
            "avg_open_ms": round(sum(durations) / len(durations), 1) if durations else 0.0,
            "restore_success_rate": round(restore_ok / closes * 100, 1) if closes else 100.0,
            "restore_ok": restore_ok, "restore_fail": closes - restore_ok}


def status() -> dict:
    state = _read_json(STATE_FILE)
    return {"mode": config_mode(), "admin": is_admin(),
            "open": bool(state.get("open")), "task_id": state.get("task_id"),
            "policy": _read_policy(), "stats": stats(),
            "mode_desc": MODE_DESC}


# ---------------------------------------------------------------- CLI
def cli(argv: list[str]) -> dict:
    import argparse
    p = argparse.ArgumentParser(prog="dp elevation")
    p.add_argument("action", nargs="?", choices=["status", "open", "close", "heal", "fixture"])
    p.add_argument("--task", default="cli")
    p.add_argument("--mode", default="")
    p.add_argument("--values", default="{}")
    a = p.parse_args(argv)
    if a.action == "status":
        return envelope("elevation.status", status())
    if a.action == "open":
        return envelope("elevation.open", open_window(a.task, a.mode or None, actor="operator"))
    if a.action == "close":
        return envelope("elevation.close", close_window(a.task))
    if a.action == "heal":
        return envelope("elevation.heal", self_heal())
    if a.action == "fixture":
        return envelope("elevation.fixture", apply_fixture(json.loads(a.values), a.task))
    return envelope("elevation", status(), ok=False, code="BAD_ARG")
