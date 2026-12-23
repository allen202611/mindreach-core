# -*- coding: utf-8 -*-
"""L2 日配额：按自然日滚动计数，原子写，防并发写坏。

规格：Qiaoshou-模型分级改造规格-v1 §4。quota.json 结构 {"date":"YYYY-MM-DD","l2_used":N}，
跨日自动重置；超限后调用方降级回 L1，不再调 L2，并写 quota_exhausted 审计。
"""
from __future__ import annotations

import json
import os
import time
from datetime import date
from pathlib import Path


def _today() -> str:
    return date.today().isoformat()


class Quota:
    """单文件计数配额。take() 成功即已扣减，返回 False 表示今天已用满。"""

    def __init__(self, path, daily_cap: int = 50):
        self.path = Path(os.path.expandvars(str(path)))
        self.cap = max(0, int(daily_cap))

    # ---------------- 内部 ----------------
    def _load(self) -> dict:
        d = None
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            d = None
        if not isinstance(d, dict):
            d = {"date": _today(), "l2_used": 0}
        if d.get("date") != _today():
            d = {"date": _today(), "l2_used": 0}
        try:
            d["l2_used"] = max(0, int(d.get("l2_used", 0)))
        except Exception:
            d["l2_used"] = 0
        return d

    def _save(self, d: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            for _ in range(6):
                try:
                    os.replace(tmp, self.path)      # Windows 上 replace 是原子的
                    return
                except PermissionError:
                    time.sleep(0.05)                # 被杀软/另一端短暂占用时退避
            tmp.unlink(missing_ok=True)
        except Exception:
            pass

    # ---------------- 对外 ----------------
    def left(self) -> int:
        return max(0, self.cap - int(self._load().get("l2_used", 0)))

    def used(self) -> int:
        return int(self._load().get("l2_used", 0))

    def take(self) -> bool:
        """扣一次额度；返回 False 表示已到上限（不写文件）。"""
        d = self._load()
        if d["l2_used"] >= self.cap:
            return False
        d["l2_used"] += 1
        self._save(d)
        return True

    def reset(self) -> None:
        self._save({"date": _today(), "l2_used": 0})
