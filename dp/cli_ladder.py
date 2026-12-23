# -*- coding: utf-8 -*-
"""`dp ladder`：分层总览、L2 通路探针、L3 交接报告（全部只读或显式一次调用）。

用法：
    python dp/cli.py ladder status              # 一层一张卡：L0/L1/L2/L3 + 配额 + 统计
    python dp/cli.py ladder l2-probe [prompt]   # 真实调一次 L2（要 key 与配额；失败给错误码）
    python dp/cli.py ladder l3-report [goal]    # 生成一份 L3 人工交接报告（不调模型）
"""
from __future__ import annotations

import time

from .ladder import Ladder
from .util import envelope, load_config

USAGE = "status | l2-probe [prompt] | l3-report [goal]"


def cli(argv: list[str]) -> dict:
    cfg = load_config()
    lad = Ladder(cfg)
    sub = (argv[0] if argv else "status").lower()

    if sub in ("status", ""):
        return envelope("ladder.status", lad.status())

    if sub in ("l2-probe", "l2probe"):
        from . import routing
        deep = lad.l2_probe(force=True)
        if not deep.get("ready"):
            return envelope("ladder.l2probe", {"ready": deep}, ok=False,
                            code="L2_NOT_READY",
                            msg=f"L2 未就绪：{deep.get('reason') or '探测未通过'}")
        if not lad.quota.take():
            lad.audit(tier="L2", ok=False, err="quota_exhausted", phase="probe")
            return envelope("ladder.l2probe", {"ready": deep}, ok=False,
                            code="quota_exhausted", msg="L2 日配额已用尽")
        prompt = " ".join(argv[1:]).strip() or "只回复两个字：在线"
        t0 = time.perf_counter()
        res = routing.chat([{"role": "user", "content": prompt}],
                           system="只回复两个字：在线", max_tokens=128)
        ms = (time.perf_counter() - t0) * 1000
        if not res.get("ok"):
            lad.audit(tier="L2", provider=str(res.get("provider") or ""),
                      model=str(res.get("model") or ""), latency_ms=ms,
                      ok=False, err=str(res.get("code")), phase="probe")
            return envelope("ladder.l2probe",
                            {"ready": deep, "providers": res.get("errors")},
                            ok=False, code=str(res.get("code")),
                            msg=str(res.get("errors"))[:200], ms=ms)
        lad.audit(tier="L2", provider=str(res.get("provider") or ""),
                  model=str(res.get("model") or ""), latency_ms=ms,
                  ok=True, phase="probe")
        return envelope("ladder.l2probe",
                        {"ready": deep, "provider": res.get("provider"),
                         "model": res.get("model"),
                         "used_reasoning": res.get("used_reasoning"),
                         "fallbacks": res.get("fallbacks"),
                         "reply": str(res.get("text") or "")[:120]},
                        ms=ms)

    if sub in ("l3-report", "l3", "report"):
        goal = " ".join(argv[1:]).strip()
        rep = lad.l3_report(goal, reason="MANUAL_REPORT")
        return envelope("ladder.l3", rep, ok=False, code="L3_NEEDS_HUMAN",
                        msg=str(rep.get("advice") or "")[:200])

    return envelope("ladder", {"usage": USAGE}, ok=False, code="BAD_ARG",
                    msg=f"未知子命令 {sub!r}；可用：{USAGE}")
