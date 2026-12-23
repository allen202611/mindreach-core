# -*- coding: utf-8 -*-
"""回归测试集 + 知识库冷启动（改动必跑的安全网）。

为什么要它：
  这个项目的核心是"把一句人话对到白名单动作上"。改一个正则、加一条别名，
  很容易顺手弄坏别的东西，而人工点一遍几十条指令是不现实的。
  这里把规则库里自带的例子（rules 的 tests.hit）和真实聊天记录变成用例，
  每次改动跑一遍，三个指标说话：库命中率、意图正确率、平均耗时。

用例来源：
  1. 规则库自带的正例（ground truth = 该规则 id），零成本、覆盖全；
  2. 真实指令 logs/im.jsonl（只保留没有争议的部分：单件、非语音、非否认）。

冷启动：
  把每个规则的测试例句 + 由标题生成的口语变体写进本地库（intent=rule:<id>），
  让常见指令走"零 token 命中"，模型只处理库外的话。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .util import ROOT, LOGDIR

RULES_DIR = ROOT / "rules"
IM_LOG = LOGDIR / "im.jsonl"


def _iter_rule_files() -> list[Path]:
    out = []
    for sub in ("l0", "l1"):
        d = RULES_DIR / sub
        if d.is_dir():
            out.extend(sorted(d.glob("*.json")))
    return out


def load_cases(limit: int = 600, include_logs: bool = True) -> list[dict]:
    """从规则库的 tests.hit 里取用例；可选再并入真实聊天记录。"""
    cases: list[dict] = []
    for f in _iter_rule_files():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        for e in data.get("entries") or []:
            if not e.get("enabled", True):
                continue
            for text in ((e.get("tests") or {}).get("hit") or [])[:4]:
                if not isinstance(text, str) or not text.strip():
                    continue
                cases.append({"text": text.strip(), "expect": e.get("id"),
                              "src": f"rule:{f.name}"})
            if len(cases) >= limit:
                break
        if len(cases) >= limit:
            break
    if include_logs and len(cases) < limit:
        seen = set()
        try:
            for line in IM_LOG.read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                t = ((r.get("im_msg") or {}).get("text") or "").strip()
                tc = r.get("tier_change") or ""
                if not t or len(t) < 2 or t in seen:
                    continue
                if tc in ("NO_ACTION", "AUTH_DENIED", "DEDUPE_SKIP", "MEDIA_ONLY"):
                    continue
                mid = ((r.get("mapped") or {}).get("rule_id") or "")
                if not mid:
                    continue
                seen.add(t)
                cases.append({"text": t, "expect": mid, "src": "log"})
                if len(cases) >= limit:
                    break
        except Exception:
            pass
    return cases


def seed_kb(limit_per_rule: int = 6, dry_run: bool = False) -> dict:
    """知识库冷启动：规则例句 + 标题生成的口语变体 → 本地库（intent=rule:<id>）。

    只写"确定能对上"的说法：规则自带的测试例句是作者手写的，可信；
    标题派生的变体只做最保守的几种说法（"打开X""把X打开""X开一下"），
    宁少不多——库里塞进错条目比没有更糟。
    """
    from . import kb
    added, skipped, per_rule = 0, 0, {}
    for f in _iter_rule_files():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        for e in data.get("entries") or []:
            rid = e.get("id")
            if not rid or not e.get("enabled", True):
                continue
            title = str(e.get("title") or "").strip()
            texts = list(((e.get("tests") or {}).get("hit") or []))[:limit_per_rule]
            if title and len(texts) < limit_per_rule:
                core = re.sub(r"[（(].*?[)）]", "", title).strip()
                for tpl in ("打开{core}", "启动{core}", "把{core}打开"):
                    if "打开" in core or "启动" in core:
                        continue
                    texts.append(tpl.format(core=core))
            for t in texts:
                if not isinstance(t, str) or not t.strip():
                    continue
                if len(t) > 24:            # 太长的例句不适合做别名
                    continue
                if dry_run:
                    added += 1
                    continue
                r = kb.learn(t.strip(), f"rule:{rid}", note=f"冷启动 {f.name}")
                if r.get("ok") and not r.get("skipped"):
                    added += 1
                    per_rule[rid] = per_rule.get(rid, 0) + 1
                else:
                    skipped += 1
    return {"ok": True, "dry_run": dry_run, "added": added, "skipped": skipped,
            "rules_covered": len(per_rule)}


def run(limit: int = 400, use_kb: bool = True) -> dict:
    """跑一遍回归：库命中率 / 意图正确率 / 平均耗时。"""
    from .im.base import map_instruction
    from .util import load_config
    cfg = load_config()
    cases = load_cases(limit=limit)
    rows, ms_total = [], 0.0
    ok_n = kb_n = 0
    for c in cases:
        t0 = time.perf_counter()
        m = map_instruction(c["text"], cfg)
        ms = (time.perf_counter() - t0) * 1000
        ms_total += ms
        got = (m.get("rule_id") or m.get("query") or m.get("action")
               or m.get("kind") or "")
        good = (m.get("rule_id") == c["expect"]) if str(c["expect"]).count(".") >= 1 else \
            (str(got) == str(c["expect"]))
        ok_n += 1 if good else 0
        kb_n += 1 if m.get("source") == "kb" else 0
        if len(rows) < 200:
            rows.append({"text": c["text"], "expect": c["expect"], "got": got,
                         "src": m.get("source"), "ok": good, "ms": round(ms, 1)})
    n = len(cases)
    return {"ok": True, "n": n,
            "kb_hit_rate": round(kb_n / n, 3) if n else 0,
            "intent_ok_rate": round(ok_n / n, 3) if n else 0,
            "avg_ms": round(ms_total / n, 1) if n else 0,
            "fail_samples": [r for r in rows if not r["ok"]][:12],
            "kb_used": use_kb}


def cli(argv: list[str] | None = None) -> dict:
    from .util import envelope
    argv = list(argv or [])
    sub = (argv[0] if argv else "run").lower()
    rest = argv[1:]

    def opt(name, default=None):
        if name in rest:
            i = rest.index(name)
            if i + 1 < len(rest):
                return rest[i + 1]
        return default

    if sub in ("run", ""):
        r = run(limit=int(opt("--limit", 400)))
        return envelope("regress.run", r, ok=bool(r.get("ok")))
    if sub == "cases":
        cs = load_cases(limit=int(opt("--limit", 400)))
        return envelope("regress.cases", {"n": len(cs), "rows": cs[:50]})
    if sub == "limb":
        from .limb import run as limb_run
        r = limb_run(clicks=int(opt("--clicks", 5)), keep="--keep" in rest)
        return envelope("regress.limb", r, ok=bool(r.get("ok")))
    if sub == "seed":
        r = seed_kb(dry_run="--dry-run" in rest)
        return envelope("regress.seed", r)
    return envelope("regress", ok=False, code="BAD_ARG",
                    msg="用法: dp regress run|seed [--dry-run]|cases|limb [--clicks N] [--keep]")
