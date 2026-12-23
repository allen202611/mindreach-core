# -*- coding: utf-8 -*-
"""工作台快照：把本机真实状态导成一份静态 JSON，供 Qiaoshou 运维台首页内嵌。

设计取舍（为什么不是接口）：
- 豆包工作台 Takeover 页面的 CSP 不允许外链 http，页面里直接 fetch 127.0.0.1 会被拦；
- 所以走"构建期取数 + 打进包里"的快照模式：`dp snapshot --out snapshot.json`，
  打包时读这份文件，页面只做只读展示。

约束：只读。不写任何业务文件，不改 config，不动运行中的进程。
用法：
  dp snapshot                     # 打印快照（标准信封）
  dp snapshot --out path.json     # 顺手写出纯快照 JSON（无信封）
  dp snapshot --audit 10          # 审计条数，默认 5
"""
from __future__ import annotations

import json
import io
import os
import re
import socket
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_IM = ROOT / "data" / "im"
LOG_IM = ROOT / "logs" / "im.jsonl"
RULES = ROOT / "rules"

L0_MODULES = {"00_core": "核心", "10_system": "系统", "20_settings": "设置",
              "30_tools": "工具", "40_files": "文件", "50_edit": "编辑",
              "60_browser": "浏览器", "70_apps": "应用"}
L1_MODULES = {"10_system": "系统", "20_tools": "工具", "30_apps": "应用",
              "40_files": "文件", "50_web": "网页", "60_misc": "杂项"}


def _env(name: str, data: dict) -> dict:
    from .util import envelope
    return envelope(name, data)


def _count_entries(p: Path) -> int:
    try:
        d = json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        return 0
    if isinstance(d, list):
        return len(d)
    for k in ("entries", "rules", "items"):
        v = d.get(k)
        if isinstance(v, list):
            return len(v)
    return 0


def _rules() -> tuple[list[dict], int]:
    """按 L0/L1 分模块统计条目数，返回 (rows, 知识库条数)。"""
    rows: list[dict] = []
    for tier, table in (("L0", L0_MODULES), ("L1", L1_MODULES)):
        folder = RULES / tier.lower()
        if not folder.is_dir():
            continue
        for f in sorted(folder.glob("*.json")):
            mod = table.get(f.stem)
            if not mod:
                continue
            rows.append({"tier": tier, "module": mod, "n": _count_entries(f)})
    kb = 0
    try:
        from . import policy
        kb = len(policy.load_kb().get("entries") or [])
    except Exception:
        pass
    return rows, kb


def _service(name: str = "QiaoshouSvc") -> str:  # 历史标识，勿改（改了会断链）：服务名
    try:
        out = subprocess.run(["sc", "query", name], capture_output=True,
                             text=True, timeout=8, encoding="mbcs", errors="replace")
    except Exception:
        return "Unknown"
    m = re.search(r"STATE\s*:\s*\d+\s+(\w+)", out.stdout or "")
    if not m:
        return "Unknown"
    s = m.group(1).upper()
    return {"RUNNING": "Running", "STOPPED": "Stopped",
            "START_PENDING": "Starting", "STOP_PENDING": "Stopping"}.get(s, s.title())


def _poller_alive() -> int:
    """数一下有几个 `dp cli im run` 轮询进程（>1 说明有重复 watcher）。"""
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
          "Where-Object { $_.CommandLine -like '*im run*' } | "
          "Measure-Object | Select-Object -ExpandProperty Count")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             capture_output=True, text=True, timeout=20,
                             encoding="utf-8", errors="replace")
        return int((out.stdout or "0").strip() or 0)
    except Exception:
        return -1


def _ilink() -> dict:
    p = DATA_IM / "ilink.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _whitelist() -> list[str]:
    try:
        from .util import load_config
        im = (load_config() or {}).get("im") or {}
        return [str(x) for x in (im.get("whitelist") or [])]
    except Exception:
        return []


def _audit(limit: int, wl: list[str]) -> tuple[list[dict], dict]:
    """从 logs/im.jsonl 取最近的 IM 消息，并统计今天各结果的条数。"""
    if not LOG_IM.exists():
        return [], {"executed": 0, "denied": 0, "unknown": 0, "failed": 0}
    today = datetime.now().strftime("%Y-%m-%d")
    counts = {"executed": 0, "denied": 0, "unknown": 0, "failed": 0}
    rows: list[dict] = []
    try:
        lines = LOG_IM.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return [], counts
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("event") != "im_msg":
            continue
        executed = bool(rec.get("executed"))
        allowed = bool(rec.get("allowed"))
        if executed:
            result = "executed"
        elif not allowed:
            result = "denied"
        else:
            result = "unknown"
        if str(rec.get("ts", "")).startswith(today):
            counts[result] += 1
        rows.append({
            "ts": str(rec.get("ts", ""))[11:19] or "—",
            "from": "本人" if (rec.get("sender") in wl) else (rec.get("sender") or "—"),
            "text": (rec.get("text") or "")[:60],
            "result": result,
            "reason": rec.get("allow_reason") or ("已执行" if executed else "—"),
        })
    return rows[-limit:][::-1], counts


def _tasks() -> list[dict]:
    p = ROOT / "data" / "workbench" / "tasks.json"
    if not p.exists():
        return []
    try:
        d = json.loads(p.read_text(encoding="utf-8-sig"))
        return d if isinstance(d, list) else d.get("tasks", [])
    except Exception:
        return []


def build_snapshot(audit_limit: int = 5) -> dict:
    from .util import VERSION
    rules, kb = _rules()
    l0 = sum(r["n"] for r in rules if r["tier"] == "L0")
    l1 = sum(r["n"] for r in rules if r["tier"] == "L1")
    il = _ilink()
    wl = _whitelist()
    audit, today = _audit(audit_limit, wl)
    pollers = _poller_alive()
    connected = bool(il.get("ilink_bot_id")) and pollers != 0
    return {
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "host": socket.gethostname().upper(),
        "app": {"version": VERSION, "service": _service(), "l0": l0, "l1": l1, "kb": kb},
        "channel": {
            "type": "iLink / 微信 ClawBot",
            "account": il.get("ilink_bot_id") or "—",
            "loggedAt": (il.get("logged_at") or "—").replace("T", " ")[:19],
            "whitelist": len(wl),
            "connected": connected,
            "pollers": pollers,
            "cursor": (il.get("get_updates_buf") or "")[:24],
        },
        "today": today,
        "rules": rules,
        "tasks": _tasks(),
        "audit": audit,
    }


def cli(argv: list[str]) -> dict:
    out = None
    limit = 5
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--out", "-o") and i + 1 < len(argv):
            out = argv[i + 1]
            i += 2
            continue
        if a == "--audit" and i + 1 < len(argv):
            try:
                limit = max(1, min(50, int(argv[i + 1])))
            except ValueError:
                pass
            i += 2
            continue
        i += 1
    snap = build_snapshot(limit)
    if out:
        p = Path(out)
        if not p.is_absolute():
            p = Path.cwd() / p
        p.parent.mkdir(parents=True, exist_ok=True)
        io.open(p, "w", encoding="utf-8", newline="\n").write(
            json.dumps(snap, ensure_ascii=False, indent=2) + "\n")
        snap["out"] = str(p)
    return _env("snapshot", snap)
