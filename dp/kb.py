# -*- coding: utf-8 -*-
"""本地知识库：常见说法零 token、毫秒级命中；命中不了才去问模型。

为什么要有库，而不是一直问模型：
  模型调用 0.5~2 秒、要 token、断网就废；而"把抖音关了"这种话一天能说十几次，
  每次都问模型是浪费。库里存的是"说法 → 意图"的映射，命中就是一次正则匹配。

两层结构（本地优先，云端只做补充）：
  data/kb/local.jsonl  本地库：用户自己的说法、应用别名、习惯用语。**永远优先**。
  data/kb/cloud.jsonl  云端场景包：从大量用户用法里长出来的说法变体。
                       只做补充：同一个说法本地已有，就不被云端覆盖。

分级（把握程度，回执里会带上）：
  T0  精确/别名命中（库里有这句原话）      confidence 0.98
  T1  模板/正则命中（"打开[应用]"）         confidence 0.9
  T2  云端库/学习条目                      confidence 0.75
  T3  模型兜底                             由模型给分
  T4  库+模型都没中                        unknown

增量维护：
  learn(text, intent) 写本地条目并合并同义；命令行 `dp kb learn "把抖音关了" close:抖音`。
  云端包只通过 import_pack() 整包/增量导入，带版本号，坏版本可 rollback()。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .util import ROOT, DATA, load_config

BASE = DATA / "kb"
LOCAL = BASE / "local.jsonl"
CLOUD = BASE / "cloud.jsonl"
META = BASE / "meta.json"

_CACHE: dict = {"mtime": 0.0, "t0": {}, "t1": [], "t2": [], "cloud_ver": ""}


def _norm(s: str) -> str:
    t = re.sub(r"[\s，。,.！!？?、~]+", "", s or "")
    for p in ("麻烦你", "麻烦", "帮我", "帮忙", "请", "给我", "替我", "巧手", "巧守",
              "巧受", "巧首", "敲手", "qiaoshou", "mindreach"):  # 历史标识，勿改（改了会断链）：唤醒词归一表
        t = t.replace(p, "")
    return t.strip()


def _read_jsonl(p: Path) -> list[dict]:
    out = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    except Exception:
        pass
    return out


def _append(p: Path, row: dict) -> None:
    BASE.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _load(force: bool = False) -> dict:
    try:
        mt = LOCAL.stat().st_mtime if LOCAL.exists() else 0.0
    except OSError:
        mt = 0.0
    if not force and _CACHE["mtime"] == mt and _CACHE["t0"]:
        return _CACHE
    t0: dict[str, dict] = {}
    t1: list[dict] = []
    t2: list[dict] = []
    for row in _read_jsonl(LOCAL):         # 本地库：优先级最高
        if not row.get("enabled", True):
            continue
        row["_src"] = "local"
        mt2 = row.get("match") or "exact"
        if mt2 == "exact":
            t0[_norm(row.get("text") or "")] = row
        elif mt2 == "template":
            try:
                t1.append({**row, "_re": re.compile(row.get("re") or "")})
            except re.error:
                continue
    for row in _read_jsonl(CLOUD):         # 云端包：只补充
        if not row.get("enabled", True):
            continue
        row["_src"] = "cloud"
        key = _norm(row.get("text") or "")
        if key and key in t0:
            continue                        # 本地已有，云端不覆盖
        if key:
            t0.setdefault(key, row)
        elif row.get("re"):
            try:
                t1.append({**row, "_re": re.compile(row["re"])})
            except re.error:
                continue
    try:
        meta = json.loads(META.read_text(encoding="utf-8"))
    except Exception:
        meta = {}
    _CACHE.update({"mtime": mt, "t0": t0, "t1": t1, "t2": t2,
                   "cloud_ver": meta.get("cloud_version", "")})
    return _CACHE


def match(text: str) -> dict | None:
    """查库。返回 {intent, text, tier, confidence, src, slots} 或 None。"""
    t = _norm(text)
    if not t:
        return None
    db = _load()
    hit = db["t0"].get(t)
    if hit:
        tier = "T2" if hit.get("_src") == "cloud" else "T0"
        return {"intent": hit.get("intent"), "text": hit.get("text"),
                "tier": tier, "confidence": 0.98 if tier == "T0" else 0.75,
                "src": hit.get("_src"), "slots": hit.get("slots") or {},
                "entry_src": hit.get("src"), "batch": hit.get("batch") or ""}
    for row in db["t1"]:
        try:
            m = row["_re"].fullmatch(t) or row["_re"].search(t)
        except Exception:
            continue
        if not m:
            continue
        slots = {}
        try:
            slots = {k: v for k, v in (m.groupdict() or {}).items() if v}
        except Exception:
            pass
        slots.update(row.get("slots") or {})
        return {"intent": row.get("intent"), "text": row.get("text") or row.get("re"),
                "tier": "T1" if row.get("_src") == "local" else "T2",
                "confidence": 0.9 if row.get("_src") == "local" else 0.75,
                "src": row.get("_src"), "slots": slots,
                "entry_src": row.get("src"), "batch": row.get("batch") or ""}
    return None


def learn(record, intent: str | None = None, match: str = "exact",
          slots: dict | None = None, note: str = "") -> dict:
    """把一条"说法→意图"写进本地库。重复的说法直接跳过（不堆垃圾）。

    兼容两种入口：
      learn(text, intent, ...)  旧入口：直接写本地库；
      learn(record: dict)      待教回流入口：长尾未命中 / 失败聚类，归一去重累计频次，
                                落 teach.jsonl（见 _teach_record），不直接写本地库。
    """
    if isinstance(record, dict):
        return _teach_record(record)
    text = str(record or "")
    key = _norm(text)
    if not key or not intent:
        return {"ok": False, "code": "BAD_ARG", "msg": "需要说法和意图"}
    for row in _read_jsonl(LOCAL):
        if _norm(row.get("text") or "") == key and row.get("intent") == intent:
            return {"ok": True, "skipped": "已存在", "text": text, "intent": intent}
    row = {"text": text.strip(), "intent": intent, "match": match,
           "re": "" if match != "template" else re.escape(key).replace("\\ ", ".?"),
           "slots": slots or {}, "note": note, "created": time.time(),
           "src": "user", "enabled": True, "hits": 0}
    _append(LOCAL, row)
    _load(force=True)
    return {"ok": True, "text": row["text"], "intent": intent, "match": match}


def stats() -> dict:
    local = _read_jsonl(LOCAL)
    cloud = _read_jsonl(CLOUD)
    db = _load()
    return {"local": len(local), "cloud": len(cloud),
            "t0": len(db["t0"]), "t1": len(db["t1"]),
            "cloud_version": db.get("cloud_ver") or "",
            "files": {"local": str(LOCAL), "cloud": str(CLOUD)}}


# ---------------------------------------------------------------- 云端包（接口先行）
def import_pack(path: str | Path, version: str = "", replace: bool = False) -> dict:
    """导入云端场景包（增量）。本地已有的说法不会被覆盖。

    包格式（JSON）：{"version":"2026.12.1","entries":[{text,intent,match,re,slots}]}
    这个接口本轮只跑通"本地文件导入"，真正的下发通道留空位（见 docs 设计文档）。
    """
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        return {"ok": False, "code": "BAD_PACK", "msg": f"{type(e).__name__}: {e}"}
    entries = data.get("entries") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return {"ok": False, "code": "BAD_PACK", "msg": "entries 不是数组"}
    ver = version or str((data or {}).get("version") or "")
    if replace:
        CLOUD.write_text("", encoding="utf-8")
    local_keys = {_norm(r.get("text") or "") for r in _read_jsonl(LOCAL)}
    n, skipped = 0, 0
    for e in entries:
        if not isinstance(e, dict):
            continue
        k = _norm(e.get("text") or "")
        if k and k in local_keys:
            skipped += 1
            continue
        _append(CLOUD, {**e, "src": "cloud", "version": ver, "enabled": True})
        n += 1
    BASE.mkdir(parents=True, exist_ok=True)
    META.write_text(json.dumps({"cloud_version": ver, "imported": n,
                                "at": time.time()}, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    _load(force=True)
    return {"ok": True, "imported": n, "skipped_local_wins": skipped, "version": ver}


def rollback(version: str | None = None, out: str | Path | None = None) -> dict:
    """回滚：把云端条目按版本过滤，或整包导出成可还原文件。

    version 同时兼容回补批次号（B####）：本地库里 `batch/version` 等于该号的
    backfill 条目一并撤下（云端包条目语义不变）。
    """
    rows = _read_jsonl(CLOUD)
    if out:
        Path(out).write_text(json.dumps({"version": "snapshot", "entries": rows},
                                       ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "path": str(out), "rows": len(rows)}
    keep = [r for r in rows if (r.get("version") or "") != (version or "")]
    CLOUD.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in keep),
                     encoding="utf-8")
    removed_local = 0
    if version:
        local_rows = _read_jsonl(LOCAL)
        lkeep = [r for r in local_rows
                 if str(r.get("batch") or "") != version
                 and str(r.get("version") or "") != version]
        removed_local = len(local_rows) - len(lkeep)
        if removed_local:
            LOCAL.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                                     for r in lkeep), encoding="utf-8")
    META.write_text(json.dumps({"cloud_version": "", "rolled_back": version,
                                "at": time.time()}, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    _load(force=True)
    return {"ok": True, "removed": len(rows) - len(keep), "version": version,
            "removed_local": removed_local}


# ---------------------------------------------------------------- 回补闭环（backfill）
#  once 客户接入大模型，库里「之前积累但没解决」的说法自动被捞出来问模型：
#  事件流长尾 / 失败聚类 / 说法变体 / 本地停用遗留 → 模型判意图 → 一致性自检
#  → 候选区 candidates.jsonl → 离线抽检通过才升 T0/T1；冲突与低置信留候选等人工。
#  游标 backfill.json 断点续跑；backfill_quota.json 日配额；同一说法不重复烧 token。
import hashlib  # noqa: E402
import os as _os  # noqa: E402

CANDIDATES = BASE / "candidates.jsonl"
BACKFILL_STATE = BASE / "backfill.json"
BACKFILL_QUOTA = BASE / "backfill_quota.json"
TEACH = BASE / "teach.jsonl"
TEACH_QUOTA = BASE / "teach_quota.json"

_BF_STATE_DEFAULTS = {"batch_seq": 0, "teach_batch_seq": 0, "last_run": 0.0,
                      "processed": {}, "blacklist": [], "batches": []}

# 候选状态：pending 待人工 / promoted 已升档 / conflict 与既有冲突 /
# rejected 拒收（坏意图或未登记规则）/ rolled_back 已撤回 / failed 模型侧失败
_PROMOTABLE = {"promoted"}


def _(zh: str) -> str:
    """新文案走 i18n；缺译回落中文（见 dp.i18n.t）。"""
    try:
        from . import i18n
        return i18n.t(zh)
    except Exception:
        return zh


# modelgate 总闸由另一条线并行新建；这里一律软引用：模块缺失或状态读不出来，
# 都按「总闸关闭」fail-closed 处理——只保留待教清单、不起草、不联网。
try:  # pragma: no cover - 取决于并行线交付时序
    from . import modelgate as _mg
except Exception:
    _mg = None


def _gate_open(site: str = "kb.learn") -> bool:
    if _mg is None:
        return False
    try:
        return bool(_mg.is_open())
    except Exception:
        return False


def _bf_load() -> dict:
    try:
        d = json.loads(BACKFILL_STATE.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return {**_BF_STATE_DEFAULTS, **d}
    except Exception:
        pass
    return dict(_BF_STATE_DEFAULTS)


def _bf_save(d: dict) -> None:
    BASE.mkdir(parents=True, exist_ok=True)
    tmp = BACKFILL_STATE.with_name(BACKFILL_STATE.name + ".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    for _ in range(6):
        try:
            _os.replace(tmp, BACKFILL_STATE)
            return
        except PermissionError:
            time.sleep(0.05)
    tmp.unlink(missing_ok=True)


def _read_candidates() -> list[dict]:
    return _read_jsonl(CANDIDATES)


def _append_candidate(row: dict) -> None:
    _append(CANDIDATES, row)


def _update_candidate(cid: str, patch: dict) -> None:
    rows = _read_candidates()
    changed = False
    for r in rows:
        if r.get("id") == cid:
            r.update(patch)
            changed = True
    if changed:
        CANDIDATES.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
            encoding="utf-8")


def _known_rule_ids() -> set[str]:
    try:
        from . import l0 as l0_mod
        rules, _ = l0_mod.load()
        return {str(r.get("id")) for r in rules if r.get("id")}
    except Exception:
        return set()


# ---------------------------------------------------------------- 待教清单（teach）
#  telemetry.longtail 长尾未命中 + 失败聚类 → 归一（全/半角、标点、空白、敬语）→
#  去重累计频次 → teach.jsonl（pending）。频次达标（默认 ≥3）才过总闸起草，
#  起草结果走既有一致性自检，通过进 candidates.jsonl（source=teach, batch=T####）；
#  失败留 reason 不丢样本。清单只读 API：teach_list / hit_stats。
_TEACH_MIN_COUNT_DEFAULT = 3
_TEACH_FW = {ord("，"): ",", ord("。"): ".", ord("！"): "!", ord("？"): "?",
             ord("："): ":", ord("；"): ";", ord("（"): "(", ord("）"): ")"}


def _teach_norm(s: str) -> str:
    t = str(s or "").translate(_TEACH_FW)
    t = re.sub(r"[\s，。,.！!？?、~…·:；;()（）]+", "", t)
    for p in ("麻烦你", "麻烦", "帮我", "帮忙", "请", "给我", "替我", "巧手", "巧守",
              "巧受", "巧首", "敲手", "qiaoshou", "mindreach"):  # 历史标识，勿改（改了会断链）：唤醒词归一表
        t = t.replace(p, "")
    return t.strip()


def _read_teach() -> list[dict]:
    return _read_jsonl(TEACH)


def _write_teach(rows: list[dict]) -> None:
    BASE.mkdir(parents=True, exist_ok=True)
    tmp = TEACH.with_name(TEACH.name + ".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                           for r in rows), encoding="utf-8")
    for _ in range(6):
        try:
            _os.replace(tmp, TEACH)
            return
        except PermissionError:
            time.sleep(0.05)
    tmp.unlink(missing_ok=True)


def _teach_entry_id(norm: str) -> str:
    return "t-" + hashlib.sha1(norm.encode("utf-8")).hexdigest()[:10]


def _teach_text_and_source(record: dict) -> tuple[str, str, dict]:
    """把两类回流记录统一成 (原话, 来源, 证据)。"""
    src = str(record.get("source") or "longtail")
    evidence = {"n": int(record.get("n") or record.get("count") or 1)}
    if src == "fails":
        text = (f"{record.get('app') or ''} {record.get('action') or '操作'}失败"
                f"（{record.get('err_code') or '未知错误'}）").strip()
        evidence.update({"app": record.get("app"), "err_code": record.get("err_code"),
                         "action": record.get("action")})
    else:
        # 优先吃用户原话（telemetry.long_tail 的 raw，仅 L2 授权时才有），
        # 拿不到再回落脱敏骨架——待教清单要的是「他怎么说的」。
        text = str(record.get("text") or record.get("raw") or record.get("skeleton") or "").strip()
        evidence.update({"seen_intent": record.get("seen_intent", ""),
                         "last": record.get("last", 0)})
    return text, src, evidence


def _teach_record(record: dict) -> dict:
    """归一并累计一条回流记录；同归一说法合并频次，不重复堆样本。"""
    text, src, evidence = _teach_text_and_source(record)
    norm = _teach_norm(text)
    if not norm:
        return {"ok": False, "code": "BAD_ARG", "msg": _("待教说法为空")}
    weight = int(evidence.get("n") or 1)
    now = time.time()
    rows = _read_teach()
    eid = _teach_entry_id(norm)
    for row in rows:
        if row.get("entry_id") != eid:
            continue
        if str(row.get("status")) in ("done", "ignore"):
            return {"ok": True, "skipped": "已处置", "entry_id": eid,
                    "status": row.get("status")}
        row["count"] = int(row.get("count") or 0) + weight
        row["last_ts"] = now
        row["evidence"] = evidence
        hist = row.get("history") or []
        if text and text not in hist:
            hist.append(text)
        row["history"] = hist[-8:]
        _write_teach(rows)
        return {"ok": True, "merged": True, "entry_id": eid,
                "count": row["count"], "status": row.get("status")}
    row = {"entry_id": eid, "norm": norm, "text": text, "count": weight,
           "first_ts": now, "last_ts": now, "source": src, "status": "pending",
           "evidence": evidence, "history": [text] if text else []}
    rows.append(row)
    _write_teach(rows)
    return {"ok": True, "added": True, "entry_id": eid, "count": weight,
            "status": "pending"}


def resolve_teach(entry_id: str, status: str, reason: str = "") -> dict:
    """人工处置待教项：done（已学会/忽略场景另议）/ ignore（放弃这条）。"""
    status = str(status or "").lower()
    if status not in ("done", "ignore"):
        return {"ok": False, "code": "BAD_ARG",
                "msg": _("状态仅支持 done / ignore")}
    rows = _read_teach()
    for row in rows:
        if row.get("entry_id") == entry_id:
            row["status"] = status
            row["resolved_ts"] = time.time()
            row["resolve_reason"] = reason or ""
            _write_teach(rows)
            return {"ok": True, "entry_id": entry_id, "status": status}
    return {"ok": False, "code": "NOT_FOUND", "msg": _("待教条目不存在")}


def teach_list(limit: int = 5) -> dict:
    """只读清单（给设置页直接调）：待教 Top + 已起草/待教计数，不写盘。"""
    rows = _read_teach()
    pending = [r for r in rows if r.get("status") == "pending"]
    promoted = [r for r in rows if r.get("status") == "candidate"]
    pending.sort(key=lambda r: (-int(r.get("count") or 0), -float(r.get("last_ts") or 0)))
    top = [{"entry_id": r.get("entry_id"), "text": r.get("text"),
            "count": int(r.get("count") or 0), "status": r.get("status"),
            "ts": r.get("last_ts"), "source": r.get("source")} for r in pending[:limit]]
    return {"ok": True, "count": len(pending), "top": top,
            "promoted": len(promoted), "pending": len(pending)}


def hit_stats(days: int = 7) -> dict:
    """只读命中率统计：规则命中率 / KB 命中率 / T0·T1 命中 / 模型兜底占比。

    数据从既有事件流（telemetry.events）与 KB 统计读，不新造采集；事件库不可读
    时各项返回 0，不抛异常。
    """
    out = {"days": days, "total": 0, "rule_hits": 0, "kb_hits": 0,
           "t0": 0, "t1": 0, "model_t3": 0, "rule_rate": 0.0, "kb_rate": 0.0,
           "model_share": 0.0, "kb_entries": {"t0": 0, "t1": 0, "llm_promoted": 0}}
    try:
        import sqlite3
        from . import telemetry as tel
        conn = sqlite3.connect(f"file:{tel.DB}?mode=ro", uri=True)
        try:
            since = time.time() - int(days) * 86400
            row = conn.execute(
                """SELECT COUNT(*), SUM(kb_hit),
                          SUM(CASE WHEN src='rule' THEN 1 ELSE 0 END),
                          SUM(CASE WHEN tier='T0' THEN 1 ELSE 0 END),
                          SUM(CASE WHEN tier='T1' THEN 1 ELSE 0 END),
                          SUM(CASE WHEN tier='T3' THEN 1 ELSE 0 END)
                   FROM events WHERE ts >= ?""", (since,)).fetchone()
            if row and row[0]:
                total = int(row[0])
                out.update({"total": total, "kb_hits": int(row[1] or 0),
                            "rule_hits": int(row[2] or 0), "t0": int(row[3] or 0),
                            "t1": int(row[4] or 0), "model_t3": int(row[5] or 0),
                            "rule_rate": round(int(row[2] or 0) / total, 3),
                            "kb_rate": round(int(row[1] or 0) / total, 3),
                            "model_share": round(int(row[5] or 0) / total, 3)})
        finally:
            conn.close()
    except Exception:
        pass
    db = _load()
    llm_rows = [r for r in _read_jsonl(LOCAL) if r.get("src") == "llm"]
    out["kb_entries"] = {"t0": len(db["t0"]), "t1": len(db["t1"]),
                         "llm_promoted": len(llm_rows)}
    return out


def promote_teach(limit: int = 10, cfg: dict | None = None, min_count: int | None = None,
                   _answer=None) -> dict:
    """把频次达标的待教项交模型起草 → 自检 → 候选区（source=teach, batch=T####）。

    总闸关闭（modelgate 模块缺失/读异常）或通道未配置：直接返回，只保留清单、
    不联网、不起草。失败样本保留在 teach.jsonl 并记 reason。
    """
    from . import brain_server as bsrv
    from .quota import Quota

    cfg = cfg or load_config()
    kb_cfg = cfg.get("kb") or {}
    threshold = int(min_count or kb_cfg.get("teach_min_count")
                    or _TEACH_MIN_COUNT_DEFAULT)
    state = _bf_load()
    quota = Quota(TEACH_QUOTA, int(kb_cfg.get("teach_daily_cap") or 10))
    known = _known_rule_ids()

    pending = [r for r in _read_teach() if r.get("status") == "pending"
               and int(r.get("count") or 0) >= threshold]
    pending.sort(key=lambda r: (-int(r.get("count") or 0), -float(r.get("last_ts") or 0)))
    pending = pending[:limit]

    summary: dict = {"ok": True, "code": "", "scanned": len(pending),
                     "drafted": 0, "promoted": 0, "rejected": 0, "conflicts": 0,
                     "pending": 0, "skipped": 0, "threshold": threshold,
                     "quota_left": quota.left(), "by_source": {}, "batch": ""}

    if not pending:
        return summary

    if not _gate_open("kb.learn"):
        summary.update({"ok": False, "code": "GATE_CLOSED",
                        "msg": _("模型总闸关闭，只保留待教清单，不起草、不联网")})
        return summary

    status = bsrv.kb_channel_status(cfg)
    if not status["configured"]:
        summary.update({"ok": False, "code": "NOT_CONFIGURED",
                        "msg": status.get("msg") or _("未配置模型通道")})
        return summary

    now = time.time()
    seq = int(state.get("teach_batch_seq", 0)) + 1
    batch = f"T{seq:04d}"

    for row in pending:
        eid = row.get("entry_id")
        text = str(row.get("text") or "").strip()
        src = str(row.get("source") or "longtail")
        summary["by_source"][src] = summary["by_source"].get(src, 0) + 1
        if not quota.take():
            summary["skipped"] += 1
            summary["code"] = "QUOTA_EXHAUSTED"
            break

        ans = (_answer or bsrv.kb_answer)(
            text, cfg=cfg, rule_ids=sorted(known))
        if not ans.get("ok"):
            row["status"] = "rejected"
            row["reason"] = f"model:{ans.get('code')}"
            row["last_promote_ts"] = now
            _write_teach([r if r.get("entry_id") != eid else row
                          for r in _read_teach()])
            summary["rejected"] += 1
            continue

        intent = str(ans.get("intent") or "").strip()
        score = float(ans.get("confidence") or 0.0)
        check = _self_check(text, intent, score, known)
        cid = "cand-" + hashlib.sha1(eid.encode("utf-8")).hexdigest()[:12]
        cand = {"id": cid, "key": row.get("norm"), "text": text, "intent": intent,
                "match": "exact", "slots": {}, "note": ans.get("note") or "",
                "source": "teach", "channel": ans.get("channel"),
                "model": ans.get("model"), "ts": now, "score": round(score, 3),
                "evidence": {"entry_id": eid, "count": row.get("count"),
                             "source": src, **(row.get("evidence") or {})},
                "status": "pending", "batch": batch,
                "alias": ans.get("alias") or [], "check": check.get("code"),
                "reason": check.get("reason", "")}
        _append_candidate(cand)

        if not check["ok"]:
            st = {"CONFLICT": "conflict", "BAD_RULE": "rejected",
                  "BAD_INTENT": "rejected", "NO_INTENT": "rejected",
                  "LOW_CONF": "pending"}.get(check["code"], "rejected")
            _update_candidate(cid, {"status": st, "check": check["code"],
                                    "reason": check["reason"]})
            row["status"] = "candidate" if st == "pending" else "rejected"
            row["reason"] = check["reason"]
            row["candidate_id"] = cid
            row["last_promote_ts"] = now
            _write_teach([r if r.get("entry_id") != eid else row
                          for r in _read_teach()])
            summary["rejected"] += 1
            if st == "conflict":
                summary["conflicts"] += 1
            elif st == "pending":
                summary["pending"] += 1
            continue

        row["status"] = "candidate"
        row["candidate_id"] = cid
        row["last_promote_ts"] = now
        _write_teach([r if r.get("entry_id") != eid else row
                      for r in _read_teach()])
        summary["drafted"] += 1

    # 抽检通过的候选才在 backfill 主流程升档；teach 候选先留候选区等人工/抽检
    spot = _spot_check([{"text": c["text"], "intent": c["intent"]}
                         for c in _read_candidates() if c.get("batch") == batch])
    if summary["drafted"]:
        if spot["ok"]:
            state["teach_batch_seq"] = seq
            state.setdefault("batches", []).append(
                {"batch": batch, "ts": now, "kind": "teach",
                 "drafted": summary["drafted"], "by_source": summary["by_source"]})
            summary["promoted"] = summary["drafted"]
            summary["batch"] = batch
        else:
            summary["code"] = summary["code"] or "SPOT_CHECK_FAIL"
        state["last_run"] = now
        _bf_save(state)
    summary["quota_left"] = quota.left()
    return summary


def _collect_backlog(since_days: int, source: str, limit: int) -> list[dict]:
    """捞「历史未解决」集合。telemetry 接口只读调用，不改 telemetry.py。"""
    from . import telemetry as tel
    out: list[dict] = []
    want = source or "all"

    def add(key: str, text: str, src: str, evidence: dict) -> None:
        if not text or not str(text).strip():
            return
        if any(x["key"] == key for x in out):
            return
        out.append({"key": key, "text": str(text).strip(), "source": src,
                    "evidence": evidence})

    try:
        if want in ("all", "longtail"):
            for r in tel.long_tail(days=since_days, limit=limit):
                add("lt:" + str(r.get("skeleton") or ""), r.get("skeleton"), "longtail",
                    {"n": r.get("n"), "seen_intent": r.get("seen_intent"),
                     "last": r.get("last")})
        if want in ("all", "fails"):
            for r in tel.fail_clusters(days=since_days, limit=limit):
                txt = (f"{r.get('app') or ''} {r.get('action') or '操作'}失败"
                       f"（{r.get('err_code') or '未知错误'}）").strip()
                add("fl:" + str(r.get("app")) + ":" + str(r.get("err_code")) + ":"
                    + str(r.get("action")), txt, "fails",
                    {"n": r.get("n"), "app": r.get("app"),
                     "err_code": r.get("err_code"), "action": r.get("action")})
        if want in ("all", "variants"):
            for g in tel.variants(days=max(since_days, 30), limit=limit):
                intent = g.get("intent") or ""
                for v in (g.get("variants") or [])[:6]:
                    sk = v.get("skeleton")
                    add("vr:" + intent + ":" + str(sk), sk, "variants",
                        {"intent": intent, "n": v.get("n")})
    except Exception:
        pass
    if want in ("all", "local"):
        for r in _read_jsonl(LOCAL):
            if r.get("enabled") is False:
                add("lc:" + _norm(r.get("text") or ""), r.get("text"), "local",
                    {"note": r.get("note"), "intent": r.get("intent")})
    return out[:limit]


def _self_check(text: str, intent: str, score: float,
                known: set[str]) -> dict:
    """一致性自检：T0 冲突 / 意图 scheme 校验 / 置信分档。"""
    key = _norm(text)
    db = _load()
    t0 = db["t0"]
    if key in t0 and str(t0[key].get("intent") or "") != intent:
        return {"ok": False, "code": "CONFLICT",
                "reason": _("与既有 T0 条目意图冲突"), "tier": ""}
    if intent.startswith("rule:"):
        rid = intent.split(":", 1)[1]
        if rid not in known:
            return {"ok": False, "code": "BAD_RULE",
                    "reason": f"规则 id 未登记: {rid}", "tier": ""}
    elif intent.startswith(("query.", "action.", "close:")):
        pass
    elif not intent:
        return {"ok": False, "code": "NO_INTENT",
                "reason": _("模型未给出意图"), "tier": ""}
    else:
        return {"ok": False, "code": "BAD_INTENT",
                "reason": f"{_('意图 scheme 不识别')}: {intent}", "tier": ""}
    tier = "T0" if score >= 0.90 else ("T1" if score >= 0.75 else "")
    if not tier:
        return {"ok": False, "code": "LOW_CONF",
                "reason": f"{_('置信低于阈值，留候选人工')} {score:.2f} < 0.75",
                "tier": ""}
    return {"ok": True, "code": "OK", "reason": "", "tier": tier}


def _learn_backfill(text: str, intent: str, batch: str, score: float,
                    tier: str, note: str = "", slots: dict | None = None) -> dict:
    """回补条目入本地库（带批次/分数/层级留痕，便于整批撤回）。"""
    key = _norm(text)
    if not key or not intent:
        return {"ok": False, "code": "BAD_ARG"}
    for row in _read_jsonl(LOCAL):
        if _norm(row.get("text") or "") == key:
            if str(row.get("intent") or "") == intent:
                return {"ok": True, "skipped": "已存在"}
            return {"ok": False, "code": "CONFLICT"}
    row = {"text": text.strip(), "intent": intent, "match": "exact", "re": "",
           "slots": slots or {}, "note": note or f"backfill {batch}",
           "created": time.time(), "src": "llm", "enabled": True, "hits": 0,
           "batch": batch, "version": batch, "score": round(score, 3), "tier": tier}
    _append(LOCAL, row)
    _load(force=True)
    return {"ok": True, "row": row}


def _spot_check(entries: list[dict]) -> dict:
    """离线抽检（写入前）：条目可归一、意图非空、不顶既有 T0。

    复用 regress 的用例口径见 `dp regress run`（并行安全网）；这里只做 KB 级离线
    抽检，不触发 map_instruction，不会顺带打模型通道。写入后由调用方回读 match 复核。
    """
    problems = []
    db = _load()
    t0 = db["t0"]
    for e in entries:
        key = _norm(e.get("text") or "")
        if not key:
            problems.append(f"empty:{e.get('text')}")
        if not str(e.get("intent") or ""):
            problems.append(f"nointent:{e.get('text')}")
        if key in t0 and str(t0[key].get("intent") or "") != str(e.get("intent") or ""):
            problems.append(f"shadow:{e.get('text')}")
    return {"ok": not problems, "problems": problems[:10]}


def rollback_backfill(batch: str) -> dict:
    """撤回某个回补批次：删本地条目 + 候选置 rolled_back，批次留痕进 state。"""
    if not batch:
        return {"ok": False, "code": "BAD_ARG",
                "msg": _("需要批次号，如 B0001")}
    rows = _read_jsonl(LOCAL)
    keep, removed = [], []
    for r in rows:
        if str(r.get("batch") or "") == batch or str(r.get("version") or "") == batch:
            removed.append(r)
        else:
            keep.append(r)
    if removed:
        LOCAL.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                                 for r in keep), encoding="utf-8")
        _load(force=True)
    for c in _read_candidates():
        if str(c.get("batch") or "") == batch:
            _update_candidate(c["id"], {"status": "rolled_back",
                                        "rolled_back": time.time()})
    state = _bf_load()
    state.setdefault("batches", []).append(
        {"batch": batch, "ts": time.time(), "rolled_back": True,
         "removed": len(removed)})
    _bf_save(state)
    return {"ok": True, "batch": batch, "removed": len(removed)}


def backfill(dry_run: bool = False, limit: int = 20, since: int = 7,
             source: str = "all", max_calls: int = 0, cfg: dict | None = None,
             channel: str | None = None, model: str | None = None,
             _answer=None) -> dict:
    """跑一轮回补：捞历史未解决 → 问模型 → 自检 → 候选区 → 抽检升档。

    参数：
      dry_run   只列计划，不打模型、不写库；
      limit     本轮最多捞多少条候选；
      since     事件流回看天数；
      source    longtail / fails / variants / local / all；
      max_calls 本轮模型调用上限（0 不限，受日配额闸住）；
      _answer   测试注入的假模型函数（签名同 brain_server.kb_answer）。
    """
    from . import brain_server as bsrv
    from .quota import Quota

    cfg = cfg or load_config()
    known = _known_rule_ids()
    state = _bf_load()
    quota_cap = int(((cfg.get("kb") or {}).get("backfill_daily_cap")) or 20)
    quota = Quota(BACKFILL_QUOTA, quota_cap)

    plan = _collect_backlog(since, source, limit)
    processed = state.get("processed") or {}
    blacklist = {b.get("key"): b for b in (state.get("blacklist") or [])}
    summary: dict = {"ok": True, "dry_run": dry_run, "scanned": len(plan),
                     "asked": 0, "promoted": 0, "pending": 0, "conflicts": 0,
                     "rejected": 0, "skipped": 0, "quota_left": quota.left(),
                     "by_source": {}, "batches": [], "code": ""}

    # 通道就绪预检：未配置直接返回 NOT_CONFIGURED，不空转、不逐条试错
    status = bsrv.kb_channel_status(cfg)
    if not status["configured"]:
        summary.update({"ok": False, "code": "NOT_CONFIGURED",
                        "msg": status.get("msg") or "未配置模型通道"})
        return summary

    try:
        from . import telemetry as tel
        summary["rephrase"] = tel.rephrase_rate(since)
    except Exception:
        summary["rephrase"] = {"n": 0, "rephrased": 0, "rate": 0.0}

    pending_promote: list[dict] = []
    calls = 0
    now = time.time()
    for item in plan:
        key = item["key"]
        bl = blacklist.get(key)
        if bl and bl.get("until", 0) > now:
            summary["skipped"] += 1
            continue
        prev = processed.get(key)
        if prev and prev.get("status") in ("promoted", "conflict", "rejected"):
            summary["skipped"] += 1            # 幂等：不重复烧 token
            continue
        if prev and int(prev.get("tries", 0)) >= 2:
            summary["skipped"] += 1
            continue
        if max_calls and calls >= max_calls:
            summary["skipped"] += 1
            continue

        summary["by_source"][item["source"]] = \
            summary["by_source"].get(item["source"], 0) + 1

        if dry_run:
            summary["asked"] += 1
            continue

        if not quota.take():
            summary["skipped"] += 1
            summary["code"] = "QUOTA_EXHAUSTED"
            break

        calls += 1
        ans = (_answer or bsrv.kb_answer)(
            item["text"], cfg=cfg, rule_ids=sorted(known),
            channel=channel, model=model)

        if not ans.get("ok"):
            processed[key] = {"ts": now, "status": "failed",
                              "tries": int((prev or {}).get("tries", 0)) + 1,
                              "code": ans.get("code")}
            summary["rejected"] += 1
            continue

        intent = str(ans.get("intent") or "").strip()
        score = float(ans.get("confidence") or 0.0)
        check = _self_check(item["text"], intent, score, known)
        cid = "cand-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
        row = {"id": cid, "key": key, "text": item["text"], "intent": intent,
               "match": "exact", "slots": {}, "note": ans.get("note") or "",
               "source": "llm", "channel": ans.get("channel"),
               "model": ans.get("model"), "ts": now, "score": round(score, 3),
               "evidence": item["evidence"], "status": "pending", "batch": "",
               "alias": ans.get("alias") or [], "check": check.get("code"),
               "reason": check.get("reason", "")}
        _append_candidate(row)

        if not check["ok"]:
            st = {"CONFLICT": "conflict", "BAD_RULE": "rejected",
                  "BAD_INTENT": "rejected", "NO_INTENT": "rejected",
                  "LOW_CONF": "pending"}.get(check["code"], "rejected")
            _update_candidate(cid, {"status": st, "check": check["code"],
                                    "reason": check["reason"]})
            processed[key] = {"ts": now, "status": st,
                              "tries": int((prev or {}).get("tries", 0)) + 1,
                              "code": check["code"]}
            if st == "conflict":
                summary["conflicts"] += 1
            elif st == "pending":
                summary["pending"] += 1
            else:
                summary["rejected"] += 1
            continue

        pending_promote.append({"key": key, "cid": cid, "text": item["text"],
                                "intent": intent, "score": score,
                                "tier": check["tier"], "alias": ans.get("alias") or [],
                                "evidence": item["evidence"]})
        summary["asked"] += 1

    # 离线抽检通过才升 T0/T1；未通过与冲突留在候选区等人工
    if pending_promote and not dry_run:
        spot = _spot_check([{"text": p["text"], "intent": p["intent"]}
                            for p in pending_promote])
        if spot["ok"]:
            state["batch_seq"] = int(state.get("batch_seq", 0)) + 1
            batch = f"B{state['batch_seq']:04d}"
            promoted = 0
            for p in pending_promote:
                r = _learn_backfill(p["text"], p["intent"], batch, p["score"],
                                    p["tier"], note=f"backfill {batch}")
                if r.get("ok"):
                    _update_candidate(p["cid"], {"status": "promoted",
                                                 "batch": batch,
                                                 "promoted": now})
                    processed[p["key"]] = {"ts": now, "status": "promoted",
                                           "tries": 1, "batch": batch}
                    promoted += 1
                else:
                    _update_candidate(p["cid"], {"status": "conflict",
                                                 "reason": r.get("code")})
                    processed[p["key"]] = {"ts": now, "status": "conflict",
                                           "tries": 1, "code": r.get("code")}
            for p in pending_promote:           # 高置信别名一并入库（同意图）
                for a in p.get("alias") or []:
                    ar = _learn_backfill(a, p["intent"], batch, p["score"],
                                         p["tier"], note=f"backfill {batch} alias")
                    if ar.get("ok"):
                        promoted += 1
            state.setdefault("batches", []).append(
                {"batch": batch, "ts": now, "promoted": promoted,
                 "pending": summary["pending"], "conflicts": summary["conflicts"],
                 "rejected": summary["rejected"]})
            summary["promoted"] = promoted
            summary["batches"] = [batch]
        else:
            for p in pending_promote:
                _update_candidate(p["cid"], {"status": "pending",
                                             "reason": "spot_check:" + ",".join(
                                                 spot["problems"])})
            summary["pending"] += len(pending_promote)
            summary["code"] = "SPOT_CHECK_FAIL"

    state["last_run"] = now
    state["processed"] = processed
    _bf_save(state)
    summary["quota_left"] = quota.left()
    return summary


def candidates_list(status: str = "") -> dict:
    """候选区只读清单（审计 / 人工过目用）。"""
    rows = _read_candidates()
    if status:
        rows = [r for r in rows if r.get("status") == status]
    return {"ok": True, "n": len(rows), "rows": rows[:200]}


def cli(argv: list[str] | None = None) -> dict:
    from .util import envelope
    argv = list(argv or [])
    sub = (argv[0] if argv else "stats").lower()
    rest = argv[1:]

    def opt(name, default=None):
        if name in rest:
            i = rest.index(name)
            if i + 1 < len(rest):
                return rest[i + 1]
        return default

    if sub in ("stats", ""):
        st = stats()
        days = int(opt("--days", 7) or 7)
        st["hit_stats"] = hit_stats(days)
        return envelope("kb.stats", st)
    if sub == "teach":
        if "--resolve" in rest:
            eid = opt("--resolve", "")
            status = opt("--status", "")
            r = resolve_teach(eid, status)
            return envelope("kb.teach.resolve", r, ok=bool(r.get("ok")),
                            code=r.get("code"), msg=r.get("msg"))
        if "--promote" in rest:
            r = promote_teach(limit=int(opt("--limit", 10)))
            return envelope("kb.teach.promote", r, ok=bool(r.get("ok")),
                            code=r.get("code"), msg=r.get("msg"))
        r = teach_list(limit=int(opt("--limit", 5)))
        return envelope("kb.teach", r)
    if sub == "match":
        if not rest:
            return envelope("kb.match", ok=False, code="BAD_ARG", msg="用法: dp kb match <说法>")
        return envelope("kb.match", {"text": " ".join(rest), "hit": match(" ".join(rest))})
    if sub == "learn":
        if len(rest) < 2:
            return envelope("kb.learn", ok=False, code="BAD_ARG",
                            msg="用法: dp kb learn <说法> <意图> [--template]")
        mt = "template" if "--template" in rest else "exact"
        args = [a for a in rest if a != "--template"]
        r = learn(args[0], args[1], match=mt)
        return envelope("kb.learn", r, ok=bool(r.get("ok")))
    if sub == "import":
        if not rest:
            return envelope("kb.import", ok=False, code="BAD_ARG",
                            msg="用法: dp kb import <pack.json> [--replace]")
        r = import_pack(rest[0], replace="--replace" in rest)
        return envelope("kb.import", r, ok=bool(r.get("ok")), code=r.get("code"),
                        msg=r.get("msg"))
    if sub == "rollback":
        r = rollback(rest[0] if rest else None)
        return envelope("kb.rollback", r)
    if sub == "backfill":
        r = backfill(
            dry_run="--dry-run" in rest,
            limit=int(opt("--limit", 20)),
            since=int(opt("--since", 7)),
            source=opt("--source", "all"),
            max_calls=int(opt("--max-calls", 0) or 0),
            channel=opt("--channel"), model=opt("--model"))
        return envelope("kb.backfill", r, ok=bool(r.get("ok")),
                        code=r.get("code"), msg=r.get("msg"))
    if sub in ("backfill-rollback", "rollback-backfill"):
        if not rest:
            return envelope("kb.backfill_rollback", ok=False, code="BAD_ARG",
                            msg="用法: dp kb backfill-rollback <批次号 B####>")
        r = rollback_backfill(rest[0])
        return envelope("kb.backfill_rollback", r, ok=bool(r.get("ok")),
                        code=r.get("code"), msg=r.get("msg"))
    if sub == "candidates":
        r = candidates_list(status=opt("--status", ""))
        return envelope("kb.candidates", r)
    return envelope("kb", ok=False, code="BAD_ARG",
                    msg="用法: dp kb stats [--days N]|match <说法>|learn <说法> <意图>"
                        "|import <包>|rollback [版本]|teach [--promote] [--limit N]"
                        "|teach --resolve <id> --status done|ignore"
                        "|backfill [--dry-run] [--limit N] [--since N]"
                        " [--source S] [--max-calls N]|backfill-rollback <批次>"
                        "|candidates [--status 状态]")
