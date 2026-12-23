# -*- coding: utf-8 -*-
"""D 模块：JSONL 全链路回放与统计。

- summary(path) -> dict：步数 / 动作分布 / 起止耗时
- replay(path, upto=None, with_shots=False) -> list[str]：时间线文本
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from .util import read_trace, envelope


def _parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except Exception:
        return None


def summary(path: str | Path) -> dict:
    """统计事件总数、动作步数、动作分布、首末事件耗时（秒）。"""
    recs = read_trace(Path(path))
    if not recs:
        return {"events": 0, "steps": 0, "actions": {}, "duration_s": 0.0,
                "first": None, "last": None}

    step_evs = {"step.exec", "step.skip", "step.deny"}
    steps = [r for r in recs if r.get("ev") in step_evs or r.get("verb")]
    dist: dict[str, int] = {}
    for r in steps:
        v = r.get("verb") or r.get("ev") or "?"
        dist[v] = dist.get(v, 0) + 1

    first_ts = _parse_ts(recs[0].get("ts"))
    last_ts = _parse_ts(recs[-1].get("ts"))
    duration = 0.0
    if first_ts and last_ts:
        duration = round((last_ts - first_ts).total_seconds(), 3)

    return {"events": len(recs), "steps": len(steps), "actions": dist,
            "duration_s": duration, "first": recs[0].get("ts"),
            "last": recs[-1].get("ts")}


def _fmt_detail(rec: dict, with_shots: bool) -> str:
    parts: list[str] = []
    if rec.get("line"):
        parts.append(f"line={rec['line']}")
    if rec.get("verb"):
        args = rec.get("args") or {}
        parts.append(f"{rec['verb']} {args}".strip())
    if rec.get("note"):
        parts.append(f"note={rec['note']}")
    if "ok" in rec:
        parts.append(f"ok={rec['ok']}")
    if rec.get("reason"):
        parts.append(f"reason={rec['reason']}")
    if rec.get("conclusion"):
        parts.append(f"结论={rec['conclusion']}")
    if with_shots and rec.get("path"):
        parts.append(f"shot={rec['path']}")
    return " | ".join(parts)


def replay(path: str | Path, upto: int | None = None,
           with_shots: bool = False) -> list[str]:
    """打印时间线，同时返回文本行列表（cli 包信封用）。"""
    recs = read_trace(Path(path))
    if upto is not None:
        recs = recs[:upto]
    lines: list[str] = []
    for rec in recs:
        ts = rec.get("ts", "")
        short_ts = ts.split("T")[-1] if "T" in ts else ts
        seq = rec.get("seq", "?")
        kind = rec.get("kind", "?")
        ev = rec.get("ev", "?")
        detail = _fmt_detail(rec, with_shots)
        line = f"[{seq}] {short_ts} {kind}/{ev}"
        if detail:
            line += f"  {detail}"
        lines.append(line)
    # 契约 D：replay 打印时间线
    for line in lines:
        print(line)
    return lines


# ---------------------------------------------------------------- 自检
def selftest() -> dict:
    import json
    import tempfile

    # 自造 5 条 JSONL 事件
    events = [
        {"ts": "2026-12-17T10:00:00.000+08:00", "seq": 1, "kind": "planner",
         "ev": "model.line", "line": "click 100,200"},
        {"ts": "2026-12-17T10:00:01.200+08:00", "seq": 2, "kind": "planner",
         "ev": "step.exec", "verb": "click", "args": {"x": 100, "y": 200}, "ok": True},
        {"ts": "2026-12-17T10:00:02.400+08:00", "seq": 3, "kind": "planner",
         "ev": "step.skip", "verb": "move", "args": {"x": -900, "y": -87},
         "reason": "dry-run 只标注不执行"},
        {"ts": "2026-12-17T10:00:03.600+08:00", "seq": 4, "kind": "planner",
         "ev": "step.exec", "verb": "type", "args": {"text": "你好"}, "ok": True},
        {"ts": "2026-12-17T10:00:05.000+08:00", "seq": 5, "kind": "planner",
         "ev": "done", "verb": "done", "args": {"conclusion": "任务完成"}},
    ]
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False,
                                     encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        tmp = Path(f.name)

    try:
        summ = summary(tmp)
        lines = replay(tmp)
        upto_lines = replay(tmp, upto=2)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass

    summary_ok = (summ["events"] == 5 and summ["steps"] == 4
                  and summ["actions"].get("click") == 1
                  and summ["actions"].get("type") == 1
                  and summ["actions"].get("move") == 1
                  and abs(summ["duration_s"] - 5.0) < 0.01)
    replay_ok = len(lines) == 5 and len(upto_lines) == 2
    first_ok = lines[0].startswith("[1]") and "click 100,200" in lines[0]

    result = {"summary": summ, "replay_lines": lines,
              "upto2_lines": upto_lines,
              "summary_ok": summary_ok, "replay_ok": replay_ok,
              "first_line_ok": first_ok}
    return {"ok": summary_ok and replay_ok and first_ok, "result": result}


if __name__ == "__main__":
    r = selftest()
    print(envelope("selftest_trace_view", r, ok=r["ok"]))
    sys.exit(0 if r["ok"] else 1)

