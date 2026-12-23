# -*- coding: utf-8 -*-
"""步骤证据链 + 看门狗心跳（routine 线独占）。

证据落盘：
  * 每步一份 ``logs/routine-evidence/<run_id>/step-XX.json``：动作、命中控件
    （name/aid/strategy/chain）、包围矩形、耗时、成败、错误；
  * 需要截图时同目录 ``step-XX.png``，**只截目标窗口 rect**，不抓整屏；
    截图后端不可用就只落 JSON，并在记录里写明 screenshot=false，不抛异常。
  * 心跳文件 ``logs/routine-heartbeat.json``：pid / run_id / 当前步 / 状态，
    供看门狗判断进程是否还活着；跑完清成 stopped。

``replay`` 是只读回放：按步列出 JSON 与 PNG 路径，不重新执行动作。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .util import LOGDIR, now_iso

EVID_DIR = LOGDIR / "routine-evidence"
HEARTBEAT_FILE = LOGDIR / "routine-heartbeat.json"


def _rect_name(i: int, suffix: str) -> str:
    return f"step-{i:02d}.{suffix}"


class EvidenceStore:
    """一次 run 的证据收集器；离线/无后端时降级为纯 JSON。"""

    def __init__(self, run_id: str, live: bool = True):
        self.run_id = str(run_id)
        self.live = bool(live)
        self.dir = EVID_DIR / self.run_id
        self.dir.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- 步骤证据
    def record_step(self, i: int, rec: dict, hit: dict | None = None,
                    rect: list[int] | None = None,
                    screenshot: bool = False) -> dict:
        """写一步证据 JSON；按需写 PNG。返回落盘后的索引记录。"""
        rec = dict(rec or {})
        hit = hit or {}
        entry = {
            "ts": now_iso(),
            "run_id": self.run_id,
            "step": int(i),
            "op": rec.get("op"),
            "name": rec.get("name") or hit.get("name") or "",
            "ok": bool(rec.get("ok")),
            "ms": rec.get("ms"),
            "error": rec.get("error"),
            "hit": {
                "name": hit.get("name"),
                "aid": hit.get("aid"),
                "strategy": hit.get("strategy") or hit.get("chain"),
                "rect": hit.get("rect") or rect,
            },
            "rect": rect,
            "screenshot": False,
            "files": {},
        }
        png_name = None
        if screenshot and rect:
            png_name = self._capture_png(i, rect)
        if png_name:
            entry["screenshot"] = True
            entry["files"]["png"] = png_name
        json_name = _rect_name(i, "json")
        (self.dir / json_name).write_text(
            json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8")
        entry["files"]["json"] = json_name
        return entry

    def _capture_png(self, i: int, rect: list[int]) -> str | None:
        """只截目标窗口 rect；后端/图像库不可用时返回 None（降级纯 JSON）。"""
        try:
            from .capture import Screen  # 延迟导入：离线环境未必带图像后端
            sc = Screen()
            png = sc.region_png([int(v) for v in rect], max_w=960)
            if not png:
                return None
            name = _rect_name(i, "png")
            (self.dir / name).write_bytes(png)
            return name
        except Exception as e:  # 证据链不许反过来打断主流程
            (self.dir / _rect_name(i, "png.err")).write_text(
                f"{type(e).__name__}: {e}", encoding="utf-8")
            return None

    # ---------------------------------------------------------------- 心跳
    def heartbeat(self, step: int, status: str = "running", pid: int | None = None) -> None:
        HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {"ts": now_iso(), "pid": pid or os.getpid(),
                   "run_id": self.run_id, "step": int(step), "status": status}
        HEARTBEAT_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                  encoding="utf-8")

    def finish_heartbeat(self, status: str = "done") -> None:
        if HEARTBEAT_FILE.exists():
            try:
                payload = json.loads(HEARTBEAT_FILE.read_text(encoding="utf-8"))
            except Exception:
                payload = {}
            payload.update({"ts": now_iso(), "status": status})
            HEARTBEAT_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                      encoding="utf-8")

    # ---------------------------------------------------------------- 回放
    @classmethod
    def replay(cls, run_id: str, step: int | None = None) -> dict:
        """只读回放索引：列出每步 JSON/PNG 路径与成败，不重新执行。"""
        d = EVID_DIR / str(run_id)
        if not d.exists():
            return {"ok": False, "code": "NO_EVIDENCE",
                    "msg": f"没有 run {run_id} 的证据目录：{d}"}
        steps = []
        for p in sorted(d.glob("step-*.json")):
            try:
                entry = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            i = int(entry.get("step") or 0)
            if step is not None and i != int(step):
                continue
            png = entry.get("files", {}).get("png")
            steps.append({"step": i, "op": entry.get("op"), "name": entry.get("name"),
                           "ok": entry.get("ok"), "ms": entry.get("ms"),
                           "error": entry.get("error"),
                           "json": str(p),
                           "png": str(d / png) if png else None})
        return {"ok": True, "run_id": run_id, "dir": str(d), "steps": steps}

    @classmethod
    def list_runs(cls) -> list[dict]:
        if not EVID_DIR.exists():
            return []
        out = []
        for d in sorted(EVID_DIR.iterdir()):
            if not d.is_dir():
                continue
            js = sorted(d.glob("step-*.json"))
            out.append({"run_id": d.name, "steps": len(js), "dir": str(d)})
        return out


def export_index(run_id: str | None = None) -> list[dict]:
    """审计导出用的证据索引（只读，不重放动作）；不传 run_id 则列全部。"""
    rows: list[dict] = []
    if run_id:
        runs = [{"run_id": run_id, "dir": str(EVID_DIR / run_id)}]
    else:
        runs = EvidenceStore.list_runs()
    for r in runs:
        d = Path(r["dir"])
        if not d.exists():
            continue
        for p in sorted(d.glob("step-*.json")):
            try:
                entry = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            rows.append({"run_id": r["run_id"], "step": entry.get("step"),
                         "op": entry.get("op"), "name": entry.get("name"),
                         "ok": bool(entry.get("ok")), "ms": entry.get("ms"),
                         "ts": entry.get("ts"), "json": str(p)})
    return rows
