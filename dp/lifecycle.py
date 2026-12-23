# -*- coding: utf-8 -*-
"""生命周期开关：用户手动退出巧手后，不许任何看门狗/开机项把它偷偷拉起来。

机制只有一件事：一个落盘标志 `data/lifecycle/quit.flag`。
  * `mark_quit(by)` —— 用户在托盘里点「退出巧手」时写；
  * `clear_quit()` —— 用户主动点「唤醒巧手」时清；
  * `is_quit()`     —— 看门狗、拉起器、开机项在动手前先问这一句。

为什么不用"进程在不在"判断：进程被杀和用户主动退出在系统看来一样，
分不清就会变成"我关掉它，它又自己回来"，正是这次要治的毛病。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .util import ROOT, envelope

FLAG = ROOT / "data" / "lifecycle" / "quit.flag"


def is_quit() -> bool:
    try:
        return FLAG.exists()
    except Exception:
        # 读不了就按"用户没退"处理？不行——宁可不动，交人工。返回 True 更安全。
        return True


def state() -> dict:
    try:
        if not FLAG.exists():
            return {"quit": False, "by": None, "at": None}
        d = json.loads(FLAG.read_text(encoding="utf-8") or "{}")
        return {"quit": True, "by": d.get("by"), "at": d.get("at")}
    except Exception:
        return {"quit": True, "by": "unknown", "at": None}


def mark_quit(by: str = "user") -> dict:
    try:
        FLAG.parent.mkdir(parents=True, exist_ok=True)
        FLAG.write_text(json.dumps({"by": str(by or "user"),
                                    "at": time.strftime("%Y-%m-%d %H:%M:%S")},
                                   ensure_ascii=False), encoding="utf-8")
        return envelope("lifecycle.quit", {"quit": True, "by": by})
    except Exception as e:
        return envelope("lifecycle.quit", ok=False, code="QUIT_FLAG_FAIL",
                        msg=f"{type(e).__name__}: {e}")


def clear_quit() -> dict:
    try:
        if FLAG.exists():
            FLAG.unlink()
        return envelope("lifecycle.wake", {"quit": False})
    except Exception as e:
        return envelope("lifecycle.wake", ok=False, code="WAKE_FAIL",
                        msg=f"{type(e).__name__}: {e}")
