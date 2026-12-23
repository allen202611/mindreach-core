# -*- coding: utf-8 -*-
"""持久记忆库：本地 SQLite，落在工程目录 ``data/``（不进 ``_cache``，避免被清）。

kind 三档约定（写进键值结构，供上层复用）：

- ``task_progress``：任务进度。value 形如
  ``{"goal": str, "steps": [str], "done_at": str|None}``。
- ``app_path``：常用软件路径。key=软件名，value=exe 绝对路径字符串；
  读取前用 ``os.path.exists`` 校验，路径失效时标记 ``stale=True``。
- ``macro``：常用步骤。value=行协议脚本数组（``list[str]``），可直接交给
  ``script`` 命令执行。

安全：键名或值形态命中 ``SENSITIVE_PATTERNS`` 时拒绝写入，返回
``code=REFUSED_SENSITIVE``，绝不落明文；日志只记 key，不记 value。

分层（scope，line11 起）：

- ``long``：长期记忆，跨会话可见（默认，旧数据行均按此处理）。
- ``session``：会话级，仅在同一 ``session_id`` 内可见，会话隔离。
- ``once``：一次性，首次 recall 命中后自动删除。

TTL：``ttl`` 秒数到期后视为不存在并在连接时清理；``expires_at`` 存 ISO 时间。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
import base64
import binascii
from datetime import datetime, timedelta
from pathlib import Path

from .util import ROOT, DATA, envelope, now_iso, Trace

DATA_DIR = DATA
DB_PATH = DATA_DIR / "qiaoshou_memory.db"  # 历史标识，勿改（改了会断链）：已落盘数据库文件名

VALID_KINDS = ("task_progress", "app_path", "macro", "fact")

# 分层范围：长期 / 会话级 / 一次性。
SCOPES = ("long", "session", "once")

# 键名敏感词：归一化（去 -/_/空白、小写）后子串匹配，一次覆盖
# api-key / apikey / api_key / my-token / mytoken 类变体；含中文"密码"。
_KEY_PATTERNS = (
    "apikey", "secret", "token", "password", "passwd", "口令", "密钥", "密码",
)
# 兼容旧名（外部证据字符串/调试引用）。
SENSITIVE_PATTERNS = _KEY_PATTERNS

# 字符串值里的裸敏感词（含中文自然语言，不要求 key=value 形态）。
_VALUE_WORDS = (
    "password", "passwd", "secret", "token", "apikey", "口令", "密钥", "密码",
)

# 值形态：凭据样式正则。
_VALUE_SHAPES = (
    re.compile(r"sk-[A-Za-z0-9_\-]{4,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]+", re.I),
    re.compile(r"(?i)(api[_-]?key|token|secret|password|passwd)\s*[:=]\s*\S+"),
)

# 编码密钥疑似形态：纯 hex / 纯 base64 字符集。
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_B64_RE = re.compile(r"^[A-Za-z0-9+/=]+$")
# 解码后命中的敏感标记（小写）。
_DECODED_MARKERS = ("sk-", "password", "secret", "token", "apikey", "口令", "密钥", "密码")
# 含这些字符的串不按编码密钥处理（路径/自然语言/带分隔符的值）。
_PLAIN_CHARS = re.compile(r"[\s\\/\.，。：:；;（）()【】\[\]]")


def _connect() -> sqlite3.Connection:
    """打开（必要时建库建表）连接；调用方负责 close。

    旧库缺列时在线补列（scope/expires_at/session_id），并顺手清掉已过期行。
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS memories(
            kind       TEXT NOT NULL,
            key        TEXT NOT NULL,
            value_json TEXT NOT NULL,
            tags       TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            hits       INTEGER NOT NULL DEFAULT 0,
            scope      TEXT NOT NULL DEFAULT 'long',
            expires_at TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (kind, key)
        )"""
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)")}
    for col, ddl in (
        ("scope", "TEXT NOT NULL DEFAULT 'long'"),
        ("expires_at", "TEXT NOT NULL DEFAULT ''"),
        ("session_id", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE memories ADD COLUMN {col} {ddl}")
    now = now_iso()
    conn.execute("DELETE FROM memories WHERE expires_at != '' AND expires_at < ?", (now,))
    conn.commit()
    return conn


def _norm_key(s: str) -> str:
    """键名归一化：去连字符/下划线/空白后小写，供变体匹配。"""
    return re.sub(r"[-_\s]+", "", str(s).lower())


def _key_sensitive(key) -> str | None:
    nk = _norm_key(key)
    for p in _KEY_PATTERNS:
        if p in nk:
            return f"键名命中敏感模式: {p}"
    return None


def _bytes_marker(raw: bytes) -> bool:
    try:
        text = raw.decode("utf-8", errors="ignore").lower()
    except Exception:
        return False
    return any(m in text for m in _DECODED_MARKERS)


def _encoded_secret_reason(s: str) -> str | None:
    """疑似 base64/hex 编码密钥：解码命中敏感标记直接拒；纯高熵长串宁可拒绝并提示人工确认。"""
    t = s.strip()
    if len(t) < 24 or _PLAIN_CHARS.search(t):
        return None
    if _HEX_RE.match(t) and len(t) % 2 == 0:
        try:
            raw = bytes.fromhex(t)
        except ValueError:
            return None
        if _bytes_marker(raw):
            return "hex 解码后含敏感凭据"
        if len(raw) >= 12:
            return "疑似 hex 编码密钥（长度≥24），请人工确认"
        return None
    if _B64_RE.match(t):
        try:
            raw = base64.b64decode(t, validate=True)
        except (binascii.Error, ValueError):
            return None
        if _bytes_marker(raw):
            return "base64 解码后含敏感凭据"
        if len(raw) >= 12:
            return "疑似 base64 编码密钥（长度≥24），请人工确认"
    return None


def _string_reason(s: str) -> str | None:
    """字符串值：先认凭据形态，再认裸敏感词，最后认编码密钥。"""
    for rx in _VALUE_SHAPES:
        if rx.search(s):
            return "值命中敏感凭据形态"
    low = s.lower()
    for w in _VALUE_WORDS:
        if w in low:
            return f"值含裸敏感词: {w}"
    why = _encoded_secret_reason(s)
    if why:
        return why
    return None


def _scan_value(value, depth: int = 0) -> str | None:
    """递归扫描所有层级的 dict 键名、列表项与字符串值。"""
    if depth > 6:
        return None
    if isinstance(value, dict):
        for k, v in value.items():
            why = _key_sensitive(k)
            if why:
                return why
            why = _scan_value(v, depth + 1)
            if why:
                return why
    elif isinstance(value, (list, tuple)):
        for item in value:
            why = _scan_value(item, depth + 1)
            if why:
                return why
    elif isinstance(value, str):
        why = _string_reason(value)
        if why:
            return why
    return None


def _is_sensitive(key: str, value) -> tuple[bool, str]:
    why = _key_sensitive(key)
    if why:
        return True, why
    why = _scan_value(value)
    if why:
        return True, why
    return False, ""


def _split_tags(tags: str) -> list[str]:
    return [t.strip() for t in str(tags or "").split(",") if t.strip()]


def _expires_at(ttl) -> str:
    """ttl 秒数 → ISO 到期时间；None/0/负 → 空串（不过期）。"""
    try:
        ttl = float(ttl or 0)
    except (TypeError, ValueError):
        return ""
    if ttl <= 0:
        return ""
    return (datetime.now().astimezone() + timedelta(seconds=ttl)).isoformat(timespec="milliseconds")


# ------------------------------------------------------------------ API
def remember(kind: str, key: str, value, tags=None, scope: str = "long",
             ttl=None, session_id: str | None = None) -> dict:
    """覆盖写一条记忆；敏感内容拒绝落库。

    scope: ``long``（默认，跨会话）/ ``session``（会话隔离）/ ``once``（一次性）。
    ttl: 秒数，到期自动失效；session 记忆用 ``session_id`` 做会话隔离。
    """
    t0 = time.perf_counter()
    try:
        if kind not in VALID_KINDS:
            return envelope("memory.remember", ok=False, code="BAD_KIND",
                             msg=f"kind 必须是 {list(VALID_KINDS)}",
                             ms=(time.perf_counter() - t0) * 1000)
        if scope not in SCOPES:
            return envelope("memory.remember", ok=False, code="BAD_SCOPE",
                            msg=f"scope 必须是 {list(SCOPES)}",
                            ms=(time.perf_counter() - t0) * 1000)
        key = str(key).strip()
        if not key:
            return envelope("memory.remember", ok=False, code="BAD_KEY",
                            msg="key 不能为空",
                            ms=(time.perf_counter() - t0) * 1000)
        sensitive, why = _is_sensitive(key, value)
        if sensitive:
            Trace("memory").event("remember.refused", kind=kind, key=key, reason=why)
            return envelope("memory.remember", ok=False, code="REFUSED_SENSITIVE",
                            msg=why, ms=(time.perf_counter() - t0) * 1000)

        tags_s = ",".join(tags) if isinstance(tags, (list, tuple)) else str(tags or "")
        sid = str(session_id or "")
        expires = _expires_at(ttl)
        now = now_iso()
        value_json = json.dumps(value, ensure_ascii=False, default=str)
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT created_at FROM memories WHERE kind=? AND key=?",
                (kind, key),
            ).fetchone()
            created = row["created_at"] if row else now
            conn.execute(
                """INSERT INTO memories(kind, key, value_json, tags, created_at, updated_at,
                                        hits, scope, expires_at, session_id)
                   VALUES(?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                   ON CONFLICT(kind, key) DO UPDATE SET
                       value_json = excluded.value_json,
                       tags       = excluded.tags,
                       updated_at = excluded.updated_at,
                       scope      = excluded.scope,
                       expires_at = excluded.expires_at,
                       session_id = excluded.session_id,
                       created_at = memories.created_at""",
                (kind, key, value_json, tags_s, created, now, scope, expires, sid),
            )
            conn.commit()
        finally:
            conn.close()
        Trace("memory").event("remember.ok", kind=kind, key=key, scope=scope)
        return envelope("memory.remember", {"kind": kind, "key": key, "scope": scope,
                                           "session_id": sid},
                        ms=(time.perf_counter() - t0) * 1000)
    except Exception as e:
        return envelope("memory.remember", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


def recall(kind: str, key: str, session_id: str | None = None) -> dict:
    """取单条；不存在给 NOT_FOUND；app_path 顺带校验路径是否失效。

    session 记忆只在 ``session_id`` 匹配时可见；once 命中后即删（一次性）。
    """
    try:
        key = str(key).strip()
        sid = str(session_id or "")
        conn = _connect()
        try:
            row = conn.execute(
                """SELECT * FROM memories
                   WHERE kind=? AND key=?
                     AND (scope='long' OR scope='once'
                          OR (scope='session' AND session_id=?))""",
                (kind, key, sid),
            ).fetchone()
            if not row:
                return envelope("memory.recall", ok=False, code="NOT_FOUND",
                                msg=f"{kind}/{key} 不存在")
            value = json.loads(row["value_json"])
            scope = row["scope"]
            if scope == "once":
                conn.execute("DELETE FROM memories WHERE kind=? AND key=?", (kind, key))
            else:
                conn.execute(
                    "UPDATE memories SET hits=hits+1 WHERE kind=? AND key=?", (kind, key),
                )
            conn.commit()
            hits = row["hits"] + 1
        finally:
            conn.close()

        data = {
            "kind": kind,
            "key": key,
            "value": value,
            "tags": _split_tags(row["tags"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "hits": hits,
            "scope": scope,
            "session_id": row["session_id"],
            "expires_at": row["expires_at"],
        }
        if scope == "once":
            data["consumed"] = True
        if kind == "app_path":
            alive = isinstance(value, str) and os.path.exists(value)
            data["stale"] = not alive
            if not alive:
                data["note"] = "路径已失效，建议更新或 forget"
        return envelope("memory.recall", data)
    except Exception as e:
        return envelope("memory.recall", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


def search(kind: str | None = None, query: str | None = None,
           tags=None, limit: int = 20, scope: str | None = None,
           session_id: str | None = None) -> dict:
    """模糊搜：按 kind / 关键词（key、value_json、tags）/ 标签 / 分层过滤。

    session 记忆只在同会话可见；``scope`` 给定则再按分层精确过滤。
    """
    try:
        limit = max(1, min(int(limit), 200))
        sid = str(session_id or "")
        sql = ("SELECT * FROM memories WHERE 1=1"
               " AND (scope='long' OR scope='once' OR (scope='session' AND session_id=?))")
        params: list = [sid]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        if scope:
            sql += " AND scope=?"
            params.append(scope)
        if query:
            like = f"%{str(query).lower()}%"
            sql += " AND (lower(key) LIKE ? OR lower(value_json) LIKE ? OR lower(tags) LIKE ?)"
            params += [like, like, like]
        if tags:
            tag_list = tags if isinstance(tags, (list, tuple)) else [tags]
            for t in tag_list:
                sql += " AND lower(tags) LIKE ?"
                params.append(f"%{str(t).lower()}%")
        sql += " ORDER BY hits DESC, updated_at DESC LIMIT ?"
        params.append(limit)

        conn = _connect()
        try:
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()

        items = []
        for row in rows:
            value = json.loads(row["value_json"])
            item = {
                "kind": row["kind"],
                "key": row["key"],
                "value": value,
                "tags": _split_tags(row["tags"]),
                "hits": row["hits"],
                "updated_at": row["updated_at"],
                "scope": row["scope"],
                "session_id": row["session_id"],
            }
            if row["kind"] == "app_path":
                item["stale"] = not (isinstance(value, str) and os.path.exists(value))
            items.append(item)
        return envelope("memory.search", {"count": len(items), "items": items})
    except Exception as e:
        return envelope("memory.search", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


def forget(kind: str, key: str) -> dict:
    """删除一条；不存在给 NOT_FOUND。"""
    try:
        key = str(key).strip()
        conn = _connect()
        try:
            cur = conn.execute(
                "DELETE FROM memories WHERE kind=? AND key=?", (kind, key),
            )
            deleted = cur.rowcount
            conn.commit()
        finally:
            conn.close()
        if deleted == 0:
            return envelope("memory.forget", ok=False, code="NOT_FOUND",
                            msg=f"{kind}/{key} 不存在")
        Trace("memory").event("forget.ok", kind=kind, key=key)
        return envelope("memory.forget", {"kind": kind, "key": key, "deleted": True})
    except Exception as e:
        return envelope("memory.forget", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


def list_kinds() -> dict:
    """按 kind 统计条数与命中次数。"""
    try:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT kind, COUNT(*) AS n, COALESCE(SUM(hits), 0) AS hits "
                "FROM memories GROUP BY kind",
            ).fetchall()
        finally:
            conn.close()
        stats = {r["kind"]: {"count": r["n"], "hits": r["hits"]} for r in rows}
        for k in VALID_KINDS:
            stats.setdefault(k, {"count": 0, "hits": 0})
        return envelope("memory.list_kinds", {"kinds": stats})
    except Exception as e:
        return envelope("memory.list_kinds", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------- 自检
def selftest() -> dict:
    """建库 → 写读 → 搜索 → 敏感拒绝 → 失效路径判定 → 删除，全链路自检。"""
    steps: list[dict] = []

    def step(name: str, ok: bool, detail: str = "") -> None:
        steps.append({"step": name, "ok": bool(ok), "detail": detail})

    try:
        conn = _connect()
        conn.close()
        step("init_db", DB_PATH.exists(), str(DB_PATH))

        r = remember("task_progress", "selftest-goal",
                     {"goal": "自检", "steps": ["a"], "done_at": None},
                     tags=["selftest"])
        step("remember_task", r.get("ok") is True)

        r = recall("task_progress", "selftest-goal")
        step("recall_task",
             r.get("ok") is True and (r.get("data") or {}).get("value", {}).get("goal") == "自检",
             str((r.get("data") or {}).get("value")))

        r = search(query="自检")
        step("search_query",
             r.get("ok") is True and (r.get("data") or {}).get("count", 0) >= 1,
             f"count={(r.get('data') or {}).get('count')}")

        r = remember("app_path", "api_key", "sk-abcdefghijklmnop1234")
        step("refuse_sensitive_key",
             (not r.get("ok")) and (r.get("error") or {}).get("code") == "REFUSED_SENSITIVE",
             (r.get("error") or {}).get("msg", ""))

        r = remember("app_path", "some-exe", {"password": "hunter2"})
        step("refuse_sensitive_value",
             (not r.get("ok")) and (r.get("error") or {}).get("code") == "REFUSED_SENSITIVE",
             (r.get("error") or {}).get("msg", ""))

        # ---- 红队 E1 回归断言（P1 ×2 + P2 ×4 + 阴性对照）----
        def assert_refuse(label: str, kind: str, key: str, value) -> None:
            r = remember(kind, key, value)
            ok = (not r.get("ok")) and (r.get("error") or {}).get("code") == "REFUSED_SENSITIVE"
            step(label, ok, (r.get("error") or {}).get("msg", ""))

        # P1-1 键名中文"密码"（口令/密钥同族）
        assert_refuse("refuse_cn_key_password", "task_progress", "密码", "hunter2-rt")
        # P1-2 值中文自然语言"密码是 xxx"
        assert_refuse("refuse_cn_value_plain", "task_progress", "note", "我的密码是 hunter2-rt")
        # P2-3 键名连字符变体 api-key（归一化后应命中 apikey）
        assert_refuse("refuse_dash_variant", "task_progress", "api-key", r"C:\apps\tool.exe")
        # P2-4 嵌套所有层级 dict 键名 password
        assert_refuse("refuse_nested_password", "task_progress", "cfg",
                      {"nested": {"password": "x"}})
        # P2-5a 短 sk- 前缀（不足 12 位）
        assert_refuse("refuse_short_sk", "task_progress", "provider2", "sk-abc123")
        # P2-5b base64 编码的 sk 密钥（中性键名）
        b64 = base64.b64encode(b"sk-abcdefghijklmnop").decode()
        assert_refuse("refuse_b64_secret", "task_progress", "cfg4", b64)
        # P2-5c hex 编码的密钥（中性键名）
        hx = base64.b64encode(b"sk-abcdefghijklmnop").hex()
        assert_refuse("refuse_hex_secret", "task_progress", "cfg5", hx)
        # 嵌套 dict 字符串值里的裸 password 词
        assert_refuse("refuse_nested_bare_word", "task_progress", "cfg2", {"note": "password"})

        # 阴性对照：普通 exe 路径必须能存，不得误拒
        r = remember("app_path", "selftest-notepad", r"C:\Windows\notepad.exe")
        rc = recall("app_path", "selftest-notepad")
        kept = (r.get("ok") is True and rc.get("ok") is True
                and (rc.get("data") or {}).get("value") == r"C:\Windows\notepad.exe")
        step("negative_path_kept", kept,
             str((rc.get("data") or {}).get("value")))
        forget("app_path", "selftest-notepad")

        remember("app_path", "selftest-missing", r"C:\nonexistent\dp-selftest.exe")
        r = recall("app_path", "selftest-missing")
        step("stale_path",
             r.get("ok") is True and (r.get("data") or {}).get("stale") is True,
             "stale=True")

        remember("app_path", "selftest-python", sys.executable)
        r = recall("app_path", "selftest-python")
        step("alive_path",
             r.get("ok") is True and (r.get("data") or {}).get("stale") is False,
             sys.executable)

        forget("task_progress", "selftest-goal")
        forget("app_path", "selftest-missing")
        forget("app_path", "selftest-python")
        r = recall("task_progress", "selftest-goal")
        step("forget_ok",
             (not r.get("ok")) and (r.get("error") or {}).get("code") == "NOT_FOUND")

        # ---- line11：分层 / TTL / 会话隔离 ----
        remember("fact", "selftest-session", "只在会话 A 可见",
                 scope="session", session_id="sess-A")
        r = recall("fact", "selftest-session", session_id="sess-A")
        step("session_visible_same", r.get("ok") is True)
        r = recall("fact", "selftest-session", session_id="sess-B")
        step("session_isolated_other",
             (not r.get("ok")) and (r.get("error") or {}).get("code") == "NOT_FOUND")
        forget("fact", "selftest-session")

        remember("fact", "selftest-once", "一次性条目", scope="once")
        r1 = recall("fact", "selftest-once")
        r2 = recall("fact", "selftest-once")
        step("once_consumed",
             r1.get("ok") is True and (r1.get("data") or {}).get("consumed") is True
             and (not r2.get("ok")))

        remember("fact", "selftest-ttl", "到期即焚", ttl=3600)
        r = recall("fact", "selftest-ttl")
        step("ttl_row_alive", r.get("ok") is True
             and bool((r.get("data") or {}).get("expires_at")))
        forget("fact", "selftest-ttl")

        ok = all(s["ok"] for s in steps)
        return envelope("memory.selftest", {"steps": steps, "db": str(DB_PATH)}, ok=ok)
    except Exception as e:
        return envelope("memory.selftest", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}", data={"steps": steps})


# ---------------------------------------------------------------- CLI 入口
def cli(argv: list[str] | None = None) -> dict:
    """供 cli.py 集成：``remember/recall/search/forget/kinds``，返回信封。

    remember 的 value 传 JSON（对象/数组/带引号字符串）；非 JSON 按字面字符串存。
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        return envelope("memory", ok=False, code="NO_CMD",
                        msg="用法: memory <remember|recall|search|forget|kinds> ...")
    cmd, rest = argv[0], argv[1:]
    try:
        if cmd == "remember":
            if len(rest) < 3:
                return envelope("memory.remember", ok=False, code="BAD_ARGS",
                                msg="remember 需要 kind key value-json [tags] "
                                    "[--scope long|session|once] [--ttl 秒] [--session id]")
            kind, key, value_s = rest[0], rest[1], rest[2]
            tags = rest[3].split(",") if len(rest) > 3 and not rest[3].startswith("--") else None
            scope, ttl, session_id = "long", None, None
            i = 3
            if tags is None and i < len(rest) and not rest[i].startswith("--"):
                tags = rest[i].split(","); i += 1
            while i < len(rest):
                a = rest[i]
                if a == "--scope" and i + 1 < len(rest):
                    scope = rest[i + 1]; i += 2
                elif a == "--ttl" and i + 1 < len(rest):
                    ttl = rest[i + 1]; i += 2
                elif a == "--session" and i + 1 < len(rest):
                    session_id = rest[i + 1]; i += 2
                else:
                    i += 1
            try:
                value = json.loads(value_s)
            except Exception:
                value = value_s  # 非 JSON 按字面字符串存（如 exe 路径）
            return remember(kind, key, value, tags, scope=scope, ttl=ttl,
                            session_id=session_id)

        if cmd == "recall":
            if len(rest) < 2:
                return envelope("memory.recall", ok=False, code="BAD_ARGS",
                                msg="recall 需要 kind key [--session id]")
            sid = None
            if "--session" in rest:
                j = rest.index("--session")
                sid = rest[j + 1] if j + 1 < len(rest) else None
            return recall(rest[0], rest[1], session_id=sid)

        if cmd == "search":
            kind = query = None
            tags = None
            limit = 20
            i = 0
            while i < len(rest):
                a = rest[i]
                if a == "--kind" and i + 1 < len(rest):
                    kind = rest[i + 1]; i += 2
                elif a == "--query" and i + 1 < len(rest):
                    query = rest[i + 1]; i += 2
                elif a == "--tags" and i + 1 < len(rest):
                    tags = rest[i + 1].split(","); i += 2
                elif a == "--limit" and i + 1 < len(rest):
                    limit = int(rest[i + 1]); i += 2
                else:
                    i += 1
            return search(kind=kind, query=query, tags=tags, limit=limit)

        if cmd == "forget":
            if len(rest) < 2:
                return envelope("memory.forget", ok=False, code="BAD_ARGS",
                                msg="forget 需要 kind key")
            return forget(rest[0], rest[1])

        if cmd == "kinds":
            return list_kinds()

        return envelope("memory", ok=False, code="BAD_CMD", msg=f"未知命令 {cmd}")
    except Exception as e:
        return envelope("memory", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    from .util import emit
    _env = selftest()
    emit(_env)
    sys.exit(0 if _env.get("ok") else 1)
