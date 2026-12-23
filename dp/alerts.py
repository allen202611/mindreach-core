# -*- coding: utf-8 -*-
"""告警通道：任务被 UAC 挡住/转人工时，向配置的 webhook 发一条客户能看懂的报文。

纪律：
* 只做通知，不阻塞任务——webhook 超时/失败只记日志，任务状态不变；
* 报文必须写清：卡在哪个窗口、发生了什么、需要做什么、怎么恢复（控制台按钮 + API 形式）；
* 同一事件有最小间隔（config.alerts.min_interval_s），避免刷屏；
* urllib 直连，超时 3s；不引入额外依赖。
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from pathlib import Path

from .util import ROOT, DATA, LOGDIR, now_iso, load_config

STATE_DIR = DATA / "alerts"
LAST_PATH = STATE_DIR / "last_sent.json"
ALERT_LOG = LOGDIR / "alerts.jsonl"

TIMEOUT_S = 3.0


def _read_last() -> dict:
    try:
        if LAST_PATH.exists():
            return json.loads(LAST_PATH.read_text(encoding="utf-8-sig"))
    except Exception:
        pass
    return {}


def _write_last(d: dict) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        LAST_PATH.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _log(rec: dict) -> None:
    try:
        ALERT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with ALERT_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


def _recovery_text(task: dict) -> dict:
    tid = task.get("id") or ""
    return {
        "console": f"打开巧手 Mindreach 控制台 → 任务列表 → 找到任务 {tid} → 点「续跑」按钮。",
        "api": {
            "method": "POST",
            "url": "/api/tasks/resume",
            "headers": {"X-DP-Token": "<serve_token>"},
            "body": {"id": tid, "confirm": True},
        },
        "cancel_api": {
            "method": "POST",
            "url": "/api/tasks/cancel",
            "headers": {"X-DP-Token": "<serve_token>"},
            "body": {"id": tid, "confirm": True},
        },
    }


def send(stage: str, task: dict, window: str = "", hint: str = "",
         url: str | None = None) -> dict:
    """发一条告警。stage ∈ blocked | remind | human。

    返回 {"sent": bool, "reason": str, "status": int|None}；失败不外抛。
    """
    cfg = load_config()
    alerts = cfg.get("alerts") or {}
    if not alerts.get("enabled"):
        return {"sent": False, "reason": "disabled", "stage": stage}

    url = str(url or alerts.get("webhook_url") or "").strip()
    if not url:
        return {"sent": False, "reason": "no_webhook_url", "stage": stage}

    min_interval = float(alerts.get("min_interval_s") or 60)
    last = _read_last()
    key = f"{stage}:{task.get('id') or ''}"
    if min_interval > 0 and time.time() - float(last.get(key, 0)) < min_interval:
        return {"sent": False, "reason": "min_interval_suppressed", "stage": stage}

    recovery = _recovery_text(task)
    what = {
        "blocked": "任务在自动执行时被 UAC（用户帐户控制）安全桌面挡住，已暂停保留现场，未计入失败次数。",
        "remind": "任务仍停留在 UAC 阻塞状态，距首次告警已超过提醒间隔，请尽快处理。",
        "human": "任务阻塞超过人工接管阈值，已转为「等待人工」状态；系统不会自动放弃，可随时远程续跑。",
    }.get(stage, hint or "任务需要关注。")

    body = {
        "event": f"qiaoshou.task.{stage}",  # 历史标识，勿改（改了会断链）：审计事件名前缀
        "ts": now_iso(),
        "task": {"id": task.get("id"), "text": task.get("text"),
                 "kind": task.get("kind"), "attempts": task.get("attempts")},
        "blocked_window": window,
        "what_happened": what,
        "hint": hint,
        "next_steps": [
            "确认安全桌面/UAC 弹窗的来源是否可信；",
            "如允许继续，按控制台提示点「续跑」，或调用恢复 API；",
            "如不允许继续，调用取消 API 结束该任务。",
        ],
        "recovery": recovery,
    }

    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            status = getattr(resp, "status", None)
            _write_last({**last, key: time.time()})
            _log({"ts": now_iso(), "stage": stage, "task_id": task.get("id"),
                  "sent": True, "status": status, "url": url})
            return {"sent": True, "reason": "ok", "status": status, "stage": stage}
    except Exception as e:
        # 失败只记日志，不阻塞任务；不更新 last 时间，下一轮仍可重试。
        _log({"ts": now_iso(), "stage": stage, "task_id": task.get("id"),
              "sent": False, "error": f"{type(e).__name__}: {e}", "url": url})
        return {"sent": False, "reason": f"{type(e).__name__}: {e}", "stage": stage}
