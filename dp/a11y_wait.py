# -*- coding: utf-8 -*-
"""等待层：等控件出现 / 消失（事件优先，指纹轮询退避兜底）。

通路现状（如实标注）：
  * 加速层 `dp/a11y_events.py` 在进程内订阅 UIA Structure / Property / Focus 等事件，
    事件到了提前唤醒；最终出现/消失判定仍由快照回读给出，事件 alone 不算成功。
  * 事件层不可用（comtypes 缺失 / COM 初始化失败 / 环境开关关闭）时，
    回退旧路径：结构指纹轮询 + 指数退避——间隔从 base 起步逐次翻倍，封顶 cap。
    这是轮询兜底，不是真事件；能力矩阵按 `strategy` 字段如实区分。
"""
from __future__ import annotations

import hashlib
import time

from . import uia_bridge, a11y_events
from .util import envelope
from . import a11y_human


def _digest(nodes: list[dict]) -> str:
    parts = ["|".join(str(n.get(k) or "") for k in ("aid", "name", "type"))
             for n in nodes]
    return hashlib.sha1("\n".join(sorted(parts)).encode("utf-8")).hexdigest()[:12]


def _match(node: dict, name: str | None, aid: str | None, ctype: str | None) -> bool:
    if aid and (node.get("aid") or "") != aid:
        return False
    if name and name.lower() not in (node.get("name") or "").lower():
        return False
    if ctype and (node.get("type") or "").lower() != ctype.lower():
        return False
    return True


def _present(nodes: list[dict], name: str | None, aid: str | None,
             ctype: str | None) -> bool:
    return any(_match(n, name, aid, ctype) for n in nodes)


def _wait(hwnd: int, want_present: bool, name: str | None, aid: str | None,
          ctype: str | None, timeout: float, base: float, cap: float,
          label: str, depth: int = 25) -> dict:
    """纯轮询等待元素出现/消失；指数退避，封顶 cap 秒。事件层的兜底路径。"""
    t0 = time.monotonic()
    deadline = t0 + max(0.1, float(timeout))
    interval = base
    polls = 0
    last_digest = ""
    while True:
        nodes, resp = uia_bridge.snapshot_nodes(hwnd, depth=depth)
        if nodes is not None:
            last_digest = _digest(nodes)
            found = _present(nodes, name, aid, ctype)
            if found == want_present:
                tgt = label or name or aid or ctype or "目标"
                state = "出现" if found else "消失"
                env = envelope("a11y.wait", {
                    "ok": True, "state": "present" if found else "gone",
                    "waited_s": round(time.monotonic() - t0, 2), "polls": polls,
                    "strategy": "poll_fingerprint", "event": False,
                    "digest": last_digest, "label": label})
                env["human"] = f"已经等到『{tgt}』{state}"
                return env
        polls += 1
        if time.monotonic() >= deadline:
            tgt = label or name or aid or ctype or "目标"
            env = envelope("a11y.wait", ok=False, code="WAIT_TIMEOUT",
                            msg=f"等待 {tgt} {'出现' if want_present else '消失'} 超时",
                            data={"waited_s": round(time.monotonic() - t0, 2),
                                  "polls": polls, "strategy": "poll_fingerprint",
                                  "event": False, "digest": last_digest, "label": label})
            env["human"] = a11y_human.failure_sentence("WAIT_TIMEOUT", {"name": tgt})
            return env
        time.sleep(interval)
        interval = min(interval * 2, cap)


def wait_appear(hwnd: int, name: str | None = None, aid: str | None = None,
                ctype: str | None = None, timeout: float = 10.0,
                base: float = 0.15, cap: float = 0.8, label: str = "") -> dict:
    """等匹配元素出现：结构事件优先，超时回退指纹轮询。"""
    def fallback(remaining: float) -> dict:
        return _wait(hwnd, True, name, aid, ctype, remaining, base, cap, label)
    return a11y_events.wait_appear(hwnd, name, aid, ctype, timeout, label, fallback)


def wait_gone(hwnd: int, name: str | None = None, aid: str | None = None,
              ctype: str | None = None, timeout: float = 10.0,
              base: float = 0.15, cap: float = 0.8, label: str = "") -> dict:
    """等匹配元素消失：结构事件优先，超时回退指纹轮询。"""
    def fallback(remaining: float) -> dict:
        return _wait(hwnd, False, name, aid, ctype, remaining, base, cap, label)
    return a11y_events.wait_gone(hwnd, name, aid, ctype, timeout, label, fallback)
