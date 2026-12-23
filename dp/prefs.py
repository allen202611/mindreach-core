# -*- coding: utf-8 -*-
"""习惯 / 偏好 / 记忆 自适应层（line11）。

四层结构，全部本地离线，不联网、不写知识库数据文件：

1. 观测层 ``observe()``：每次任务/命令收尾记一条观测，落
   ``data/prefs/obs.jsonl``（滚动窗口）。只存说法骨架、意图、命中层级、
   成败、耗时、时段、应用、是否改口；不落明文密码/文件名正文。
2. 提炼层：常用说法 → 进知识库的**候选建议**（只导出到
   ``data/prefs/kb_candidates.json``，绝不直接写 ``data/kb/*.jsonl``）；
   常用应用 / 时段 → 排序权重；重复动作序列（同序 ≥3 次）→ 候选剧本草稿
   ``data/prefs/drafts/``；默认参数（语速档 / 停顿强度 / 窗口尺寸）→ 偏好。
3. 偏好层：三级优先「显式设置 > 习惯推断 > 内置默认」，带置信度
   （样本数 × 时间衰减，半衰期 7 天）；显式纠正立即压过旧习惯；
   每条结论都带人能看懂的 ``why`` 解释。
4. 记忆层：复用 ``dp.memory`` 的分层（session / long / once）+ TTL +
   会话隔离。对外接口：``rank / suggest / taste / remember``。

命令行：``dp prefs status|observe|suggest|taste|set|correct|candidates|
digest|drafts|export|clear``，统一信封。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from . import memory
from .i18n import t
from .util import DATA, envelope, now_iso, Trace

PREFS_DIR = DATA / "prefs"
OBS_PATH = PREFS_DIR / "obs.jsonl"
PREFS_PATH = PREFS_DIR / "prefs.json"
CAND_PATH = PREFS_DIR / "kb_candidates.json"
DRAFTS_DIR = PREFS_DIR / "drafts"

MAX_OBS = 2000                # 滚动窗口上限（条）
HALF_LIFE_DAYS = 7.0         # 习惯权重半衰期
MIN_N_INFER = 2               # 进入推断偏好的最小样本数
CONF_FLOOR = 0.25            # 推断偏好生效的置信度下限
SEQ_MIN_REPEAT = 3           # 重复动作序列成稿最少次数
SEQ_LEN = 2                  # 动作序列窗口长度

HIT_LEVELS = ("L0", "KB", "model")

DEFAULT_PREFS = {
    "voice.rate": 1.0,        # 语音语速档（倍数）
    "voice.pause": 0.2,       # 停顿强度（秒）
    "ui.window_size": "workspace",  # 常用窗口尺寸
}

_WAKE = ("麻烦你", "麻烦", "帮我", "帮忙", "请你", "请", "给我", "替我",
         "巧手", "巧守", "巧受", "巧首", "敲手", "qiaoshou", "mindreach",  # 历史标识，勿改（改了会断链）：唤醒词归一表
         "谢谢", "一下", "啊", "呀", "呢", "吧")
_PUNCT = re.compile(r"[\s，。,.！!？?、~～：:；;（）()【】\[\]\"'“”]+")
_LATIN = re.compile(r"[a-z0-9_.\-]{2,}")

_SECRET_SHAPES = (
    re.compile(r"sk-[A-Za-z0-9_\-]{4,}"),
    re.compile(r"bearer\s+\S+", re.I),
    re.compile(r"(?i)(api[_-]?key|token|secret|password|passwd)\s*[:=]\s*\S+"),
)
_SECRET_WORDS = ("password", "passwd", "secret", "token", "apikey",
                 "口令", "密钥", "密码")

_TRACE = Trace("prefs")


# ------------------------------------------------------------------ 基础工具
def _session_id() -> str:
    return os.environ.get("DP_SESSION_ID", "")


def _age_days(ts: str | None) -> float:
    if not ts:
        return 0.0
    try:
        dt = datetime.fromisoformat(ts)
        return max(0.0, (datetime.now().astimezone() - dt).total_seconds() / 86400.0)
    except Exception:
        return 0.0


def _decay(ts: str | None) -> float:
    """时间衰减：半衰期 7 天，越旧权重越低。"""
    return 0.5 ** (_age_days(ts) / HALF_LIFE_DAYS)


def _bucket(hour: int) -> str:
    if 0 <= hour <= 5:
        return "深夜"
    if 6 <= hour <= 11:
        return "上午"
    if 12 <= hour <= 17:
        return "下午"
    return "晚上"


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str),
                   encoding="utf-8")
    os.replace(tmp, path)


def _norm_text(text: str) -> str:
    t = (text or "").lower()
    t = _PUNCT.sub("", t)
    for w in _WAKE:
        t = t.replace(w, "")
    return t.strip()


def skeletonize(text: str) -> str:
    """说法骨架化：去唤醒词/标点，拉丁与数字串替换为 ``<slot>``，中文词干保留。"""
    t = _norm_text(text)
    t = _LATIN.sub("<slot>", t)
    return t or "<empty>"


def _guess_intent(text: str) -> str:
    t = _norm_text(text)
    if any(k in t for k in ("打开", "启动", "开一下", "点开")):
        return "open"
    if any(k in t for k in ("关闭", "关掉", "关了", "退出", "结束")):
        return "close"
    if any(k in t for k in ("停止", "停一下", "暂停")):
        return "stop"
    if any(k in t for k in ("删除", "删掉", "清理")):
        return "delete"
    if any(k in t for k in ("查询", "查一下", "看看", "搜索", "找一下")):
        return "query"
    return "other"


def _raw_safe(text: str) -> bool:
    low = (text or "").lower()
    if any(w in low for w in _SECRET_WORDS):
        return False
    if any(rx.search(text or "") for rx in _SECRET_SHAPES):
        return False
    return True


# ------------------------------------------------------------------ 观测层
def observe(text: str = "", intent: str = "", hit: str = "model",
            ok: bool = True, ms: float = 0.0, app: str = "",
            corrected: bool = False, session_id: str | None = None,
            ts: str | None = None) -> dict:
    """记一条观测（收尾调用）。敏感原文不落盘，只留骨架。"""
    t0 = time.perf_counter()
    try:
        hit = hit if hit in HIT_LEVELS else "model"
        sid = str(session_id or _session_id())
        ts = ts or now_iso()
        try:
            hour = datetime.fromisoformat(ts).astimezone().hour
        except Exception:
            hour = datetime.now().astimezone().hour
        safe = _raw_safe(text)
        rec = {
            "ts": ts,
            "session": sid,
            "skeleton": skeletonize(text),
            "raw_norm": _norm_text(text) if safe else "",
            "redacted": not safe,
            "intent": intent or _guess_intent(text),
            "hit": hit,
            "ok": bool(ok),
            "ms": round(float(ms or 0.0), 1),
            "hour": hour,
            "bucket": _bucket(hour),
            "app": (app or "").strip(),
            "corrected": bool(corrected),
        }
        PREFS_DIR.mkdir(parents=True, exist_ok=True)
        with OBS_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        _prune_obs()
        _TRACE.event("observe.ok", skeleton=rec["skeleton"], intent=rec["intent"],
                     hit=hit, ok=rec["ok"], corrected=rec["corrected"])
        return envelope("prefs.observe", {"obs": rec},
                        ms=(time.perf_counter() - t0) * 1000)
    except Exception as e:
        return envelope("prefs.observe", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


def _read_obs() -> list[dict]:
    if not OBS_PATH.exists():
        return []
    rows: list[dict] = []
    try:
        for line in OBS_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    except Exception:
        return []
    return rows[-MAX_OBS:]


def _prune_obs() -> None:
    rows = _read_obs()
    if len(rows) <= MAX_OBS:
        return
    keep = rows[-MAX_OBS:]
    OBS_PATH.write_text(
        "".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in keep),
        encoding="utf-8")


# ------------------------------------------------------------------ 提炼层
def _aggregate(rows: list[dict], keyfn) -> dict:
    out: dict[str, dict] = {}
    for r in rows:
        k = keyfn(r)
        if not k:
            continue
        slot = out.setdefault(k, {"n": 0, "ok": 0, "w": 0.0, "last": "",
                                  "intent": r.get("intent", "other")})
        slot["n"] += 1
        slot["ok"] += 1 if r.get("ok") else 0
        slot["w"] += _decay(r.get("ts")) * (1.0 if r.get("ok") else 0.2)
        slot["last"] = max(slot["last"], r.get("ts") or "")
        if r.get("ok"):
            slot["intent"] = r.get("intent", slot["intent"])
    return out


def kb_candidates(min_n: int = 3) -> list[dict]:
    """常用说法 → 进知识库的候选建议（只导出建议，不写 kb 数据文件）。"""
    rows = _read_obs()
    agg = _aggregate(rows, lambda r: r.get("skeleton") or "")
    items = []
    for sk, s in agg.items():
        if sk in ("", "<empty>") or s["n"] < min_n or s["ok"] < 1:
            continue
        conf = round(min(1.0, s["w"] / 5.0), 2)
        items.append({
            "skeleton": sk,
            "intent": s["intent"],
            "n": s["n"],
            "ok": s["ok"],
            "confidence": conf,
            "weight": round(s["w"], 3),
            "last": s["last"],
            "status": "suggested",
            "note": "候选建议：人工确认后再由 dp kb learn 入库",
        })
    items.sort(key=lambda x: -x["weight"])
    return items


def app_weights() -> list[dict]:
    agg = _aggregate(_read_obs(), lambda r: r.get("app") or "")
    return [{"app": k, "n": s["n"], "ok": s["ok"],
             "weight": round(s["w"], 3)} for k, s in
            sorted(agg.items(), key=lambda kv: -kv[1]["w"])]


def hour_weights() -> list[dict]:
    agg = _aggregate(_read_obs(), lambda r: r.get("bucket") or "")
    order = ["深夜", "上午", "下午", "晚上"]
    items = [{"bucket": k, "n": s["n"], "ok": s["ok"],
              "weight": round(s["w"], 3)} for k, s in agg.items()]
    items.sort(key=lambda x: order.index(x["bucket"]) if x["bucket"] in order else 9)
    return items


def _sequences(rows: list[dict]) -> dict[tuple, dict]:
    """同一会话内连续动作序列；跨会话统计同序重复次数。"""
    by_session: dict[str, list[dict]] = {}
    for r in rows:
        by_session.setdefault(r.get("session") or "", []).append(r)
    seqs: dict[tuple, dict] = {}
    for sess, rs in by_session.items():
        rs.sort(key=lambda x: x.get("ts") or "")
        for i in range(len(rs) - SEQ_LEN + 1):
            window = rs[i:i + SEQ_LEN]
            key = tuple((x.get("intent") or "other", x.get("skeleton") or "")
                        for x in window)
            slot = seqs.setdefault(key, {"n": 0, "steps": [
                {"intent": x.get("intent"), "skeleton": x.get("skeleton"),
                 "app": x.get("app", "")} for x in window],
                "last": ""})
            slot["n"] += 1
            slot["last"] = max(slot["last"], window[-1].get("ts") or "")
    return seqs


def draft_scripts(force: bool = False) -> list[dict]:
    """重复动作序列（同序 ≥3 次）→ 候选剧本草稿，落 data/prefs/drafts/。"""
    seqs = _sequences(_read_obs())
    drafts: list[dict] = []
    DRAFTS_DIR.mkdir(parents=True, exist_ok=True)
    for key, s in seqs.items():
        if s["n"] < SEQ_MIN_REPEAT:
            continue
        digest = hashlib.sha1("|".join(f"{a}:{b}" for a, b in key).encode("utf-8")).hexdigest()[:10]
        path = DRAFTS_DIR / f"draft-{digest}.json"
        item = {"id": digest, "n": s["n"], "last": s["last"],
                "status": "draft", "steps": s["steps"],
                "note": "候选剧本草稿：人工确认后再抬升到 routines"}
        if force or not path.exists():
            _write_json(path, item)
        drafts.append({**item, "path": str(path)})
    drafts.sort(key=lambda x: -x["n"])
    return drafts


def digest(export_candidates: bool = True) -> dict:
    """跑一遍提炼：候选清单 + 剧本草稿，落盘（不碰 kb / routines 数据文件）。"""
    cands = kb_candidates()
    drafts = draft_scripts()
    if export_candidates:
        _write_json(CAND_PATH, {"items": cands,
                                "note": "仅候选建议，未写入 data/kb"})
    return {"candidates": len(cands), "drafts": len(drafts),
            "cand_path": str(CAND_PATH), "drafts_dir": str(DRAFTS_DIR)}


# ------------------------------------------------------------------ 偏好层
def _load_prefs() -> dict:
    d = {"explicit": {}, "inferred": {}}
    if PREFS_PATH.exists():
        try:
            raw = json.loads(PREFS_PATH.read_text(encoding="utf-8"))
            d["explicit"] = raw.get("explicit") or {}
            d["inferred"] = raw.get("inferred") or {}
        except Exception:
            pass
    return d


def _save_prefs(d: dict) -> None:
    _write_json(PREFS_PATH, d)


def set_explicit(key: str, value, source: str = "set") -> dict:
    """显式设置：立即压过旧习惯（推断项作废），三级优先里最高档。"""
    key = str(key).strip()
    if not key:
        return envelope("prefs.set", ok=False, code="BAD_KEY", msg="key 不能为空")
    d = _load_prefs()
    d["explicit"][key] = {"value": value, "ts": now_iso(), "source": source}
    d["inferred"].pop(key, None)
    _save_prefs(d)
    _TRACE.event("prefs.explicit", key=key, source=source)
    return envelope("prefs.set", {"key": key, "value": value, "source": source})


def correct(key: str, good, bad=None) -> dict:
    """显式纠正（「不是这个」）：新值进显式档，旧习惯推断立即作废。"""
    env = set_explicit(key, good, source="correct")
    if env.get("ok") and bad is not None:
        _TRACE.event("prefs.correct", key=key, bad=str(bad)[:40], good=str(good)[:40])
    return env


def note_inferred(key: str, value) -> dict:
    """记录一次习惯样本（内部用）：累计样本数与最近时间，供推断档计算。"""
    key = str(key).strip()
    if not key:
        return envelope("prefs.infer", ok=False, code="BAD_KEY", msg="key 不能为空")
    d = _load_prefs()
    prev = d["inferred"].get(key) or {}
    n = int(prev.get("n") or 0) + 1
    d["inferred"][key] = {"value": value, "n": n, "ts": now_iso(), "stale": False}
    _save_prefs(d)
    return envelope("prefs.infer", {"key": key, "value": value, "n": n})


def taste(key: str) -> dict:
    """解析一个偏好：显式 > 习惯推断 > 内置默认，附人能看懂的 why。"""
    key = str(key).strip()
    d = _load_prefs()
    exp = d["explicit"].get(key)
    inf = d["inferred"].get(key)
    default = DEFAULT_PREFS.get(key)
    age = lambda ts: f"{_age_days(ts):.1f} 天" if ts else "?"

    if exp:
        return envelope("prefs.taste", {
            "key": key, "value": exp["value"], "source": "explicit",
            "confidence": 1.0, "n": None, "default": default,
            "why": t(f"显式设置（{exp.get('source', 'set')}，{age(exp.get('ts'))}前）优先于习惯推断与内置默认"),
        })
    if inf and not inf.get("stale") and int(inf.get("n") or 0) >= MIN_N_INFER:
        conf = round(min(1.0, int(inf["n"]) / 10.0) * _decay(inf.get("ts")), 2)
        if conf >= CONF_FLOOR:
            return envelope("prefs.taste", {
                "key": key, "value": inf["value"], "source": "inferred",
                "confidence": conf, "n": inf["n"], "default": default,
                "why": t(f"习惯推断（样本 {inf['n']}，置信度 {conf:.2f}，{age(inf.get('ts'))}前）高于内置默认"),
            })
    return envelope("prefs.taste", {
        "key": key, "value": default, "source": "default",
        "confidence": 0.0, "n": 0, "default": default,
        "why": t("冷启动或样本不足，使用内置默认值"),
    })


# ------------------------------------------------------------------ 对外只读 API
def rank(cands: list) -> dict:
    """给候选列表排序：习惯应用 / 时段 / 历史命中 / 显式偏好加权。

    候选可为 dict（识别 ``app/text/intent/key`` 字段）或纯字符串。
    返回 ``[{cand, score, reason}]``，分数高在前。
    """
    app_w = {x["app"]: x["weight"] for x in app_weights()}
    hour_w = {x["bucket"]: x["weight"] for x in hour_weights()}
    cur_bucket = _bucket(datetime.now().astimezone().hour)
    history = _aggregate(_read_obs(), lambda r: r.get("skeleton") or "")
    explicit = _load_prefs()["explicit"]

    norm = []
    for c in cands:
        if isinstance(c, str):
            norm.append({"text": c})
        else:
            norm.append(dict(c or {}))

    scored = []
    for cand in norm:
        score = 0.0
        reasons: list[str] = []
        app = cand.get("app") or ""
        if app and app in app_w:
            score += app_w[app]
            reasons.append(t(f"常用应用 {app}"))
        if hour_w.get(cur_bucket):
            score += 0.1 * hour_w[cur_bucket]
            reasons.append(t(f"时段吻合（{cur_bucket}）"))
        sk = skeletonize(cand.get("text") or "")
        if sk in history:
            h = history[sk]
            score += h["w"]
            reasons.append(t(f"历史命中 {h['n']} 次，成功 {h['ok']} 次"))
        if cand.get("key") and cand["key"] in explicit:
            score += 0.2
            reasons.append(t("命中显式偏好"))
        scored.append({"cand": cand, "score": round(score, 3),
                       "reason": reasons or [t("无历史权重，按默认顺序")]})
    scored.sort(key=lambda x: -x["score"])
    return envelope("prefs.rank", {"items": scored})


def suggest(text: str) -> dict:
    """按说法骨架找历史意图/候选建议；冷启动返回 unknown。"""
    sk = skeletonize(text)
    intent = _guess_intent(text)
    rows = [r for r in _read_obs() if r.get("skeleton") == sk]
    if rows:
        agg = _aggregate(rows, lambda r: r.get("intent") or "other")
        top = max(agg.items(), key=lambda kv: kv[1]["w"])
        n, w = top[1]["n"], top[1]["w"]
        return envelope("prefs.suggest", {
            "skeleton": sk, "intent": top[0], "n": n,
            "confidence": round(min(1.0, w / 5.0), 2),
            "source": "history",
            "why": t(f"过去 {n} 次同类说法均走 {top[0]}"),
        })
    for c in kb_candidates():
        if c["skeleton"] == sk:
            return envelope("prefs.suggest", {
                "skeleton": sk, "intent": c["intent"], "n": c["n"],
                "confidence": c["confidence"], "source": "candidate",
                "why": t("来自知识库候选建议，尚未入库"),
            })
    return envelope("prefs.suggest", {
        "skeleton": sk, "intent": intent, "n": 0, "confidence": 0.0,
        "source": "unknown", "why": t("无历史记录，冷启动兜底"),
    })


def remember(fact, scope: str = "long", ttl=None, session_id: str | None = None,
             key: str | None = None) -> dict:
    """记忆层写入口（复用 dp.memory 的分层 / TTL / 会话隔离）。

    fact 为字符串或 dict；scope: long / session / once。
    """
    if key is None:
        body = fact if isinstance(fact, str) else json.dumps(fact, ensure_ascii=False)
        key = hashlib.sha1(body.encode("utf-8")).hexdigest()[:12]
    return memory.remember("fact", str(key), fact, scope=scope, ttl=ttl,
                           session_id=session_id)


def recall_fact(key: str, session_id: str | None = None) -> dict:
    return memory.recall("fact", str(key), session_id=session_id)


# ------------------------------------------------------------------ 导出 / 清空
def export() -> dict:
    """打包导出：偏好 + 候选 + 草稿索引 + 观测窗口统计，落 data/prefs/。"""
    dig = digest()
    bundle = {
        "exported_at": now_iso(),
        "session": _session_id(),
        "prefs": _load_prefs(),
        "defaults": DEFAULT_PREFS,
        "candidates": kb_candidates(),
        "drafts": draft_scripts(),
        "app_weights": app_weights(),
        "hour_weights": hour_weights(),
        "obs": {"count": len(_read_obs()), "window": MAX_OBS},
    }
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = PREFS_DIR / f"export-{stamp}.json"
    _write_json(out, bundle)
    _TRACE.event("prefs.export", path=str(out), obs=bundle["obs"]["count"])
    return envelope("prefs.export", {"path": str(out), **dig,
                                     "obs_count": bundle["obs"]["count"]})


def clear(scope: str = "all") -> dict:
    """清空本地偏好数据。scope: all（观测+偏好+候选+草稿）| obs | prefs。"""
    removed: list[str] = []
    targets = {
        "obs": [OBS_PATH],
        "prefs": [PREFS_PATH, CAND_PATH],
        "all": [OBS_PATH, PREFS_PATH, CAND_PATH],
    }.get(scope, [])
    if not targets:
        return envelope("prefs.clear", ok=False, code="BAD_SCOPE",
                        msg=t("scope 必须是 all / obs / prefs"))
    for p in targets:
        if p.exists():
            p.unlink()
            removed.append(str(p))
    if scope == "all" and DRAFTS_DIR.exists():
        for p in DRAFTS_DIR.glob("*.json"):
            p.unlink()
            removed.append(str(p))
    _TRACE.event("prefs.clear", scope=scope, n=len(removed))
    return envelope("prefs.clear", {"scope": scope, "removed": removed})


def status() -> dict:
    rows = _read_obs()
    return envelope("prefs.status", {
        "obs_count": len(rows),
        "window": MAX_OBS,
        "sessions": len({r.get("session") for r in rows if r.get("session")}),
        "apps": app_weights()[:10],
        "hours": hour_weights(),
        "candidates": len(kb_candidates()),
        "drafts": len(draft_scripts()),
        "explicit": list(_load_prefs()["explicit"].keys()),
        "dir": str(PREFS_DIR),
    })


# ------------------------------------------------------------------ CLI
def _coerce(value: str):
    try:
        if re.fullmatch(r"-?\d+", value):
            return int(value)
        if re.fullmatch(r"-?\d*\.\d+", value):
            return float(value)
    except Exception:
        pass
    return value


def cli(argv: list[str] | None = None) -> dict:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        return envelope("prefs", ok=False, code="NO_CMD",
                        msg="用法: prefs status|observe|suggest|taste|set|correct|"
                            "candidates|digest|drafts|export|clear ...")
    cmd, rest = argv[0], argv[1:]
    try:
        if cmd == "status":
            return status()
        if cmd == "observe":
            opts = _parse_opts(rest)
            return observe(text=opts.get("--text", ""), intent=opts.get("--intent", ""),
                            hit=opts.get("--hit", "model"),
                            ok=opts.get("--ok", "true") not in ("0", "false", "False"),
                            ms=float(opts.get("--ms", 0) or 0),
                            app=opts.get("--app", ""),
                            corrected=opts.get("--corrected") in ("1", "true", "True"))
        if cmd == "suggest":
            if not rest:
                return envelope("prefs.suggest", ok=False, code="BAD_ARGS",
                                msg="suggest 需要一段说法")
            return suggest(" ".join(rest))
        if cmd == "taste":
            if len(rest) < 1:
                return envelope("prefs.taste", ok=False, code="BAD_ARGS",
                                msg="taste 需要 key")
            return taste(rest[0])
        if cmd == "set":
            if len(rest) < 2:
                return envelope("prefs.set", ok=False, code="BAD_ARGS",
                                msg="set 需要 key value")
            return set_explicit(rest[0], _coerce(rest[1]))
        if cmd == "correct":
            if len(rest) < 2:
                return envelope("prefs.correct", ok=False, code="BAD_ARGS",
                                msg="correct 需要 key good-value [bad-value]")
            bad = rest[2] if len(rest) > 2 else None
            return correct(rest[0], _coerce(rest[1]), bad=bad)
        if cmd == "candidates":
            return envelope("prefs.candidates", {"items": kb_candidates()})
        if cmd == "digest":
            return envelope("prefs.digest", digest())
        if cmd == "drafts":
            return envelope("prefs.drafts", {"items": draft_scripts()})
        if cmd == "export":
            return export()
        if cmd == "clear":
            scope = rest[0] if rest else "all"
            return clear(scope)
        return envelope("prefs", ok=False, code="BAD_CMD", msg=f"未知命令 {cmd}")
    except Exception as e:
        return envelope("prefs", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


def _parse_opts(rest: list[str]) -> dict:
    opts: dict[str, str] = {}
    i = 0
    while i < len(rest):
        a = rest[i]
        if a.startswith("--") and i + 1 < len(rest):
            opts[a] = rest[i + 1]
            i += 2
        else:
            i += 1
    return opts


if __name__ == "__main__":
    from .util import emit
    emit(status())
