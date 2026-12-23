# -*- coding: utf-8 -*-
"""全量事件流（不是计数）：一次交互一条结构化事件，落本地 SQLite。

为什么先做表再做分析：
  字段一旦定错，三个月后想算"改口率"时才发现没存"上一句是什么"，只能重来。
  所以这里先把字段字典钉死（见 docs/数据采集与知识库-设计v1.md），
  再谈聚合、报表、场景包。落库是同步的、无网络依赖的，断网不影响主流程。

隐私口径（三档，默认只开 L1）：
  L1 基础统计：骨架 + 标签 + 结果，**不含原话**（默认开）。
  L2 详细语料：允许存脱敏后的说法原文，用于改进理解（单独授权）。
  L3 界面特征：界面哈希 + 应用名，不存截图（单独授权，默认关）。

存储：
  data/telemetry/events.db   events（明细，保留 30 天）/ agg（按日聚合，长期）
  data/telemetry/consent.json 三档开关 + 匿名设备号

分析（全部本地、零 token）：
  long_tail()        长尾未命中榜 → 库的新条目候选
  variants()         说法变体聚类 → 别名表
  fail_clusters()    失败聚类（按应用 / 错误码）
  rephrase_rate()    改口率（理解质量的核心指标）
  scene_candidates() 场景包候选（高频指令序列）
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

from .util import ROOT

BASE = ROOT / "data" / "telemetry"
DB = BASE / "events.db"
CONSENT = BASE / "consent.json"
RETENTION_DAYS = 30

# 场景标签：判断"这件事发生在什么场合"，用于后面做场景包
SCENES = ("办公", "娱乐", "系统", "文件", "通讯", "其它")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  ts        REAL NOT NULL,
  day       TEXT NOT NULL,
  device    TEXT NOT NULL,
  scene     TEXT,
  intent    TEXT,
  confidence REAL,
  kb_hit    INTEGER DEFAULT 0,
  skeleton  TEXT,
  raw_text  TEXT,           -- 仅 L2 授权且有值时写
  obj_type  TEXT,
  action    TEXT,
  result    TEXT,           -- ok / fail / denied / confirm / unknown
  err_code  TEXT,
  tier      TEXT,           -- T0/T1/T2/T3
  need_confirm INTEGER DEFAULT 0,
  rephrased INTEGER DEFAULT 0,
  ms        REAL,
  src       TEXT,           -- rule/query/action/close/schedule/hygiene/compound/unknown
  consent   INTEGER,        -- 记这条时生效的授权档位
  app       TEXT,
  ui_hash   TEXT,
  conv      TEXT            -- 同一段会话键（sender+小时），用于算改口与序列
);
CREATE INDEX IF NOT EXISTS idx_events_day ON events(day);
CREATE INDEX IF NOT EXISTS idx_events_conv ON events(conv, ts);
CREATE TABLE IF NOT EXISTS agg (
  day TEXT, kind TEXT, key TEXT,
  n INTEGER, ok INTEGER, fail INTEGER, denied INTEGER,
  ms_sum REAL, first_ts REAL, last_ts REAL,
  PRIMARY KEY (day, kind, key)
);
"""


def _conn() -> sqlite3.Connection:
    BASE.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(DB), timeout=5)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(_SCHEMA)
    return c


# ---------------------------------------------------------------- 授权三档
def consent() -> dict:
    d = {"l1": True, "l2": False, "l3": False, "device": "", "updated": 0}
    try:
        d.update(json.loads(CONSENT.read_text(encoding="utf-8")))
    except Exception:
        pass
    if not d.get("device"):
        d["device"] = "dev-" + hashlib.sha256(
            (os.environ.get("COMPUTERNAME", "pc") + str(time.time())).encode()
        ).hexdigest()[:12]
        _save(d)
    return d


def _save(d: dict) -> None:
    BASE.mkdir(parents=True, exist_ok=True)
    d["updated"] = time.time()
    CONSENT.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def set_consent(level: str, on: bool) -> dict:
    d = consent()
    key = level.lower()
    if key not in ("l1", "l2", "l3"):
        return {"ok": False, "code": "BAD_LEVEL", "msg": "只有 l1 / l2 / l3 三档"}
    if key == "l1" and not on:
        return {"ok": False, "code": "L1_REQUIRED",
                "msg": "L1 是基础统计（无原话），关掉就等于不上报统计；"
                       "要彻底停用请用 purge。"}
    d[key] = bool(on)
    _save(d)
    return {"ok": True, "consent": {k: d[k] for k in ("l1", "l2", "l3")}}


# ---------------------------------------------------------------- 脱敏与骨架
_APP_HINT = re.compile(r"(打开|关闭|关掉|启动|退出|卸载)\s*[「\"']?([^\s，。,.！!？?]{2,12})[」\"']?")
_PATH = re.compile(r"[A-Za-z]:\\[^\s，。；;]*")
_URL = re.compile(r"https?://\S+")
_NUM = re.compile(r"\d+(?:\.\d+)?")
_QUOTED = re.compile(r"[「\"'『]([^」\"'』]{1,20})[」\"'』]")
# 密钥/令牌形态：KY-XXXX-XXXX、Bearer 令牌、密码赋值、32 位以上十六进制令牌
_TOKEN_KY = re.compile(r"KY-[A-Z0-9]{4}-[A-Z0-9]{4}")
_TOKEN_BEARER = re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]+")
_TOKEN_PWD = re.compile(r"(?i)(password|passwd|pwd|passcode|密码|口令)\s*[:=]\s*\S+")
_TOKEN_HEX = re.compile(r"\b[A-Fa-f0-9]{32,}\b")


def mask_secrets(text: str) -> str:
    """脱敏：密钥 / Bearer 令牌 / 密码赋值 / 长十六进制令牌一律打码。

    入站 IM 原文进审计与事件流之前必须先过这一道；骨架化只压对象，不挡密钥形态。
    """
    t = str(text or "")
    t = _TOKEN_KY.sub("KY-[已脱敏]-[已脱敏]", t)
    t = _TOKEN_BEARER.sub("Bearer [已脱敏]", t)
    t = _TOKEN_PWD.sub(lambda m: f"{m.group(1)}=[已脱敏]", t)
    t = _TOKEN_HEX.sub("[token]", t)
    return t


def skeleton(text: str) -> str:
    """把一句话压成"指令骨架"：具体名字/路径/数字全部换成占位符。

    「把 QQ 关了吧」        → 「把[应用]关了吧」
    「D:\\work 里剩多少」 → 「[路径]里剩多少」
    这一步在**出本机之前**做，也是 L1 能上报的唯一形态。
    """
    t = (text or "").strip()
    if not t:
        return ""
    t = _URL.sub("[链接]", t)
    t = _PATH.sub("[路径]", t)
    t = _QUOTED.sub("[对象]", t)
    t = _APP_HINT.sub(lambda m: f"{m.group(1)}[应用]", t)
    t = _NUM.sub("[数]", t)
    for w in ("帮我", "麻烦", "请", "给我", "巧手", "Qiaoshou", "mindreach"):  # 历史标识，勿改（改了会断链）：唤醒词/指代词归一表
        t = t.replace(w, "")
    return t.strip()[:80] or "[空]"


def scene_of(text: str, intent: str = "") -> str:
    t = (text or "")
    if re.search(r"磁盘|内存|空间|状态|时间|几点|占用", t):
        return "系统"
    if re.search(r"截图|截屏|截个图", t):
        return "办公"
    if re.search(r"卸载|空文件夹|清理|清空", t):
        return "文件"
    if re.search(r"抖音|视频|游戏|音乐|播放", t):
        return "娱乐"
    if re.search(r"微信|QQ|消息|发图|发图片", t):
        return "通讯"
    return "其它"


def conv_key(sender: str) -> str:
    """会话键：同一个人同一小时内算一段会话，用来算改口率和指令序列。"""
    import hashlib as _h
    hour = datetime.now().strftime("%Y%m%d%H")
    return _h.sha1(f"{sender}|{hour}".encode()).hexdigest()[:12]


def _stead(s: str) -> str:
    return hashlib.sha1((s or "").encode("utf-8")).hexdigest()[:16]


def record(*, text: str = "", intent: str = "", confidence: float | None = None,
           kb_hit: bool = False, obj_type: str = "", action: str = "",
           result: str = "", err_code: str = "", tier: str = "",
           need_confirm: bool = False, ms: float | None = None,
           src: str = "", app: str = "", ui_hash: str = "",
           conv: str = "", scene: str = "") -> dict:
    """落一条事件。未开 L1 时不写（但返回原因，调用方可以记账但不必在意）。"""
    # 赞助提示的“成功任务”计数：只记日期，不记任务内容；任何异常都不许影响主链路
    try:
        if str(result or "").lower() in ("ok", "done", "success", "1", "true"):
            from . import backer as _bk
            _bk.note_success()
    except Exception:
        pass
    d = consent()
    if not d.get("l1", True):
        return {"ok": False, "code": "CONSENT_OFF"}
    now = time.time()
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    level = 2 if d.get("l2") else 1
    if d.get("l3"):
        level = 3
    # 原文与骨架都先过密钥脱敏；L2 才保留原文（已打码），L1 只留骨架
    masked = mask_secrets(text)
    sk = skeleton(masked)
    row = (now, day, d.get("device") or "", scene or scene_of(text, intent), intent or "",
           float(confidence) if confidence is not None else None, 1 if kb_hit else 0,
           sk, (masked if d.get("l2") else None), obj_type or "", action or "",
           result or "", err_code or "", tier or "", 1 if need_confirm else 0, 0,
           float(ms) if ms is not None else None, src or "", level,
           app or "", ui_hash or "", conv or "")
    try:
        with _conn() as c:
            # 改口判定：同一会话 90 秒内、上一条是"没做成/不认识"，这条算改口重说
            prev = c.execute(
                "SELECT id,result FROM events WHERE conv=? AND ts>? ORDER BY ts DESC LIMIT 1",
                (conv, now - 90)).fetchone() if conv else None
            rephrased = 1 if (prev and prev[1] in ("unknown", "fail", "denied")) else 0
            row = row[:16] + (rephrased,) + row[17:]
            c.execute("""INSERT INTO events(ts,day,device,scene,intent,confidence,kb_hit,
                         skeleton,raw_text,obj_type,action,result,err_code,tier,
                         need_confirm,rephrased,ms,src,consent,app,ui_hash,conv)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", row)
            if rephrased and prev:
                c.execute("UPDATE events SET rephrased=1 WHERE id=?", (prev[0],))
            c.execute("""INSERT INTO agg(day,kind,key,n,ok,fail,denied,ms_sum,first_ts,last_ts)
                         VALUES(?,?,?,1,?,?,?,?,?,?)
                         ON CONFLICT(day,kind,key) DO UPDATE SET
                           n=n+1,
                           ok=ok+excluded.ok,
                           fail=fail+excluded.fail,
                           denied=denied+excluded.denied,
                           ms_sum=ms_sum+excluded.ms_sum,
                           last_ts=excluded.last_ts""",
                      (day, "intent", intent or "unknown",
                       1 if result == "ok" else 0, 1 if result in ("fail", "unknown") else 0,
                       1 if result == "denied" else 0, float(ms or 0), now, now))
        purge_old()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "code": "DB", "msg": f"{type(e).__name__}: {e}"}


def record_resource(kind: str, key: str, value: float, unit: str = "") -> dict:
    """资源指标入账（resmon 持续采样用）：写 agg，不落 events 明细；失败不外抛。"""
    now = time.time()
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    try:
        with _conn() as c:
            c.execute("""INSERT INTO agg(day,kind,key,n,ok,fail,denied,ms_sum,first_ts,last_ts)
                          VALUES(?,?,?,1,0,0,0,?,?,?)
                          ON CONFLICT(day,kind,key) DO UPDATE SET
                            n=n+1, ms_sum=ms_sum+excluded.ms_sum, last_ts=excluded.last_ts""",
                       (day, f"resource:{kind}", key, float(value), now, now))
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "code": "DB", "msg": f"{type(e).__name__}: {e}"}


def purge_old(days: int = RETENTION_DAYS) -> int:
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    try:
        with _conn() as c:
            cur = c.execute("DELETE FROM events WHERE day < ?", (cutoff,))
            return cur.rowcount
    except Exception:
        return 0


# ---------------------------------------------------------------- 分析
def report(days: int = 7) -> dict:
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    with _conn() as c:
        rows = c.execute("""SELECT day, SUM(n), SUM(ok), SUM(fail), SUM(denied),
                                   SUM(ms_sum)/MAX(SUM(n),1)
                            FROM agg WHERE day >= ? GROUP BY day ORDER BY day""",
                         (since,)).fetchall()
        total = c.execute("""SELECT SUM(n), SUM(ok), SUM(fail), SUM(denied)
                             FROM agg WHERE day >= ?""", (since,)).fetchone()
    n = int(total[0] or 0)
    return {"days": days, "total": n,
            "ok_rate": round((total[1] or 0) / n, 3) if n else 0,
            "fail_rate": round((total[2] or 0) / n, 3) if n else 0,
            "denied_rate": round((total[3] or 0) / n, 3) if n else 0,
            "by_day": [{"day": r[0], "n": r[1], "ok": r[2], "fail": r[3],
                        "denied": r[4], "avg_ms": round(r[5] or 0, 1)} for r in rows]}


def _since(days: int) -> str:
    return (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")


def long_tail(days: int = 7, limit: int = 30) -> list[dict]:
    """长尾未命中榜：本地库和模型都没认出来的说法，按频次排。"""
    with _conn() as c:
        rows = c.execute("""SELECT skeleton, COUNT(*) n, MAX(intent), MAX(ts),
                                   MAX(raw_text)
                            FROM events WHERE day>=? AND result IN ('unknown','fail')
                            GROUP BY skeleton ORDER BY n DESC LIMIT ?""",
                         (_since(days), limit)).fetchall()
    # raw 是用户原话（仅 L2 授权时写入；未授权为空 → 回落骨架）。
    # 待教清单（kb.learn）优先吃原话，吃不到才用脱敏骨架。
    return [{"skeleton": r[0], "n": r[1], "seen_intent": r[2],
             "last": r[3], "raw": (r[4] or "")} for r in rows]


def variants(days: int = 30, limit: int = 30) -> list[dict]:
    """说法变体聚类：同一意图下不同骨架 = 别名表候选。"""
    with _conn() as c:
        rows = c.execute("""SELECT intent, skeleton, COUNT(*) n
                            FROM events WHERE day>=? AND result='ok' AND intent<>''
                            GROUP BY intent, skeleton HAVING n>=2
                            ORDER BY intent, n DESC""",
                         (_since(days),)).fetchall()
    by: dict[str, list] = {}
    for intent, sk, n in rows:
        by.setdefault(intent, []).append({"skeleton": sk, "n": n})
    out = [{"intent": k, "variants": v[:12], "count": len(v)} for k, v in by.items()
           if len(v) >= 2]
    out.sort(key=lambda x: -x["count"])
    return out[:limit]


def fail_clusters(days: int = 7, limit: int = 20) -> list[dict]:
    """失败聚类：按应用+错误码找系统性失败。"""
    with _conn() as c:
        rows = c.execute("""SELECT app, err_code, action, COUNT(*) n
                            FROM events WHERE day>=? AND result IN ('fail','denied')
                            GROUP BY app, err_code, action ORDER BY n DESC LIMIT ?""",
                         (_since(days), limit)).fetchall()
    return [{"app": r[0] or "", "err_code": r[1] or "", "action": r[2] or "",
             "n": r[3]} for r in rows]


def rephrase_rate(days: int = 7) -> dict:
    """改口率：说完又重说的比例。理解质量的核心指标。"""
    with _conn() as c:
        a = c.execute("SELECT COUNT(*), SUM(rephrased) FROM events WHERE day>=?",
                      (_since(days),)).fetchone()
    n, r = int(a[0] or 0), int(a[1] or 0)
    return {"n": n, "rephrased": r, "rate": round(r / n, 3) if n else 0.0}


def scene_candidates(days: int = 30, window_s: int = 600, limit: int = 10) -> list[dict]:
    """场景包候选：同一会话里 10 分钟内反复出现的意图序列。"""
    with _conn() as c:
        rows = c.execute("""SELECT conv, ts, intent FROM events
                            WHERE day>=? AND intent<>'' ORDER BY conv, ts""",
                         (_since(days),)).fetchall()
    seqs: dict[tuple, int] = {}
    last_conv, buf, last_ts = None, [], 0.0
    for conv, ts, intent in rows + [(None, 0, None)]:
        if conv != last_conv or (intent is None) or (ts - last_ts > window_s):
            if len(buf) >= 3:
                seqs[tuple(buf)] = seqs.get(tuple(buf), 0) + 1
            buf, last_conv = [], conv
        if intent:
            buf.append(intent)
            last_ts = ts
    out = [{"seq": list(k), "n": v} for k, v in sorted(seqs.items(), key=lambda kv: -kv[1])]
    return out[:limit]


# ---------------------------------------------------------------- 导出 / 清空
def export(path: str | Path, days: int = 30, include_text: bool = False) -> dict:
    """导出给人看：默认只导骨架（不含原话），除非用户显式要。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with _conn() as c:
        cols = ("ts,day,scene,intent,confidence,kb_hit,skeleton,obj_type,action,"
                "result,err_code,tier,need_confirm,rephrased,ms,src,consent,app,ui_hash")
        if include_text:
            cols += ",raw_text"
        rows = c.execute(f"SELECT {cols} FROM events WHERE day>=? ORDER BY ts",
                         (_since(days),)).fetchall()
    with p.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(dict(zip(cols.split(","), r)), ensure_ascii=False) + "\n")
    return {"ok": True, "path": str(p), "rows": len(rows)}


def purge(all_data: bool = False) -> dict:
    with _conn() as c:
        c.execute("DELETE FROM events")
        c.execute("DELETE FROM agg")
    return {"ok": True, "purged": True}


# ---------------------------------------------------------------- CLI
def cli(argv: list[str] | None = None) -> dict:
    from .util import envelope
    argv = list(argv or [])
    sub = (argv[0] if argv else "report").lower()
    rest = argv[1:]

    def opt(name, default=None):
        if name in rest:
            i = rest.index(name)
            if i + 1 < len(rest):
                return rest[i + 1]
        return default

    days = int(opt("--days", 7))
    if sub in ("report", ""):
        return envelope("telemetry.report", {**report(days), "consent": consent()})
    if sub == "longtail":
        return envelope("telemetry.longtail", {"rows": long_tail(days, int(opt("--limit", 30)))})
    if sub == "variants":
        return envelope("telemetry.variants", {"rows": variants(days)})
    if sub == "fails":
        return envelope("telemetry.fails", {"rows": fail_clusters(days)})
    if sub == "rephrase":
        return envelope("telemetry.rephrase", rephrase_rate(days))
    if sub == "scenes":
        return envelope("telemetry.scenes", {"rows": scene_candidates(days)})
    if sub == "consent":
        lv = rest[0] if rest else ""
        if lv in ("on", "off", "l1", "l2", "l3") and len(rest) >= 1:
            pass
        if len(rest) >= 2 and rest[0] in ("l1", "l2", "l3"):
            r = set_consent(rest[0], rest[1].lower() in ("on", "1", "true", "开"))
            return envelope("telemetry.consent", r, ok=bool(r.get("ok")),
                            code=r.get("code"), msg=r.get("msg"))
        return envelope("telemetry.consent", consent())
    if sub == "export":
        path = opt("--out", str(BASE / f"export-{datetime.now():%Y%m%d-%H%M}.jsonl"))
        r = export(path, days, include_text="--with-text" in rest)
        return envelope("telemetry.export", r)
    if sub == "purge":
        if "--yes" not in rest:
            return envelope("telemetry.purge", ok=False, code="NEED_YES",
                            msg="清空所有采集数据需要加 --yes")
        return envelope("telemetry.purge", purge())
    return envelope("telemetry", ok=False, code="BAD_ARG",
                    msg="用法: dp telemetry report|longtail|variants|fails|rephrase|scenes"
                        "|consent [l1|l2|l3 on|off]|export [--with-text]|purge --yes")
