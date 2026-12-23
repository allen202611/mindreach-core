# -*- coding: utf-8 -*-
"""接入方授权：密钥 + 权限等级（替代"一个白名单里塞一个微信号"）。

为什么要换：
  白名单只能回答"是不是主人"，回答不了"这个人能做什么"。一旦要把机器交给
  家人、同事、或者自己的第二台手机用，白名单就只有全给和全不给两种选项，
  而且停用一个人只能删号，删完就查不到他之前干过什么。

现在的模型：
  每个接入方持一把密钥（KY-XXXX-XXXX），密钥本身绑定一组权限等级：
    1 read  只读查询（时间、磁盘、内存、屏幕状态）
    2 ops   常用操作（截图、开/关白名单应用、跑 L0 规则）
    3 sys   系统动作（关屏、锁屏、建计划任务）
    4 high  高危（清单执行删除/卸载——仍要沿用清单二次确认）
  密钥可停用、可轮换、可审计：谁在什么时候用哪把钥匙做了什么，全在 logs/auth.jsonl。

边界：
  - 仓库里只存 PBKDF2 哈希 + 盐，不存明文；创建时明文只回显一次。
  - 没登记过的发送者一律拒绝，且回执是固定话术（不泄露"这台机器是什么"）。
  - 配置文件里的老白名单会在首次运行时自动迁移成一把 4 级密钥，不丢人。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

from . import i18n
from .util import DATA, LOGDIR, load_config

#: 授权状态落新状态根（STATE/data/auth）；旧程序根里的 data/auth 首次运行自动搬入
DATA = DATA / "auth"
STORE = DATA / "keys.json"
AUDIT = LOGDIR / "auth.jsonl"

LEVELS = {"read": 1, "ops": 2, "sys": 3, "high": 4}
LEVEL_ZH = {1: "只读", 2: "常用操作", 3: "系统动作", 4: "高危（需二次确认）"}

# 能力 -> 最低等级。新增能力必须在这里登记，否则默认按 3 级算（宁可严一点）
CAP_MIN = {"query": 1, "screenshot": 2, "rule": 2, "close": 2, "jobs": 2,
           "action": 3, "schedule": 3, "hygiene_scan": 1, "hygiene_apply": 4,
           "digest": 1, "admin": 4}

#: 能力人话名（导出 / 回执用，不随等级回显给陌生人）
CAP_ZH = {"query": "只读查询", "screenshot": "截图", "rule": "规则执行",
          "close": "关闭应用", "jobs": "作业通道", "action": "界面动作",
          "schedule": "定时任务", "hygiene_scan": "清单扫描",
          "hygiene_apply": "清单执行", "digest": "摘要回执", "admin": "管理操作"}

# 陌生的、没密钥的发送者看到的固定话术（不解释、不暴露机器信息 / 版本 / 用户名）
DENY_TEXT = ("这台设备的操作需要授权。请联系机主领取访问密钥"
             "（形如 KY-XXXX-XXXX），把密钥连同指令一起发过来。")
# 等级不足时的固定话术：不回显密钥 ID、不回显当前等级，避免给陌生人递信息
DENY_LEVEL_TEXT = i18n.t("权限不足，该操作需要更高一级授权，没有执行。")

PBKDF2_ROUNDS = 120_000


def _now() -> float:
    return time.time()


def _read() -> dict:
    try:
        return json.loads(STORE.read_text(encoding="utf-8"))
    except Exception:
        return {"version": 1, "keys": []}


def _write(st: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STORE)
    try:            # 只有本用户能读（里面是哈希，但也别给别的账户看）
        os.chmod(STORE, 0o600)
    except Exception:
        pass


def _hash(token: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", token.encode(), bytes.fromhex(salt),
                               PBKDF2_ROUNDS).hex()


def _new_token() -> str:
    raw = secrets.token_hex(4).upper()
    return f"KY-{raw[:4]}-{raw[4:]}"


def audit(row: dict) -> dict:
    """写授权审计；写失败返回 AUDIT_WRITE_FAIL 信封，不再静默吞掉。"""
    try:
        LOGDIR.mkdir(parents=True, exist_ok=True)
        row = {"ts": _now(), "at": time.strftime("%Y-%m-%d %H:%M:%S"), **row}
        with AUDIT.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "code": "AUDIT_WRITE_FAIL",
                "msg": f"{type(e).__name__}: {e}"}


def migrate_legacy(cfg: dict | None = None) -> dict:
    """把 config.json 里的 im.whitelist 迁成 4 级密钥，只迁一次。

    迁移后老白名单继续有效（绑定在密钥上），用户不会某天发现"自己突然没权限了"。
    """
    cfg = cfg if cfg is not None else load_config()
    st = _read()
    names = [k.get("name") for k in st.get("keys") or []]
    wl = ((cfg.get("im") or {}).get("whitelist") or [])
    if not wl or "主人（迁移）" in names:
        return {"migrated": 0}
    token = _new_token()
    salt = secrets.token_hex(16)
    st = {"version": 1, "keys": [{
        "id": "K1", "name": "主人（迁移）", "level": 4, "level_name": "high",
        "enabled": True, "salt": salt, "hash": _hash(token, salt),
        "bind": list(wl), "note": "由 im.whitelist 自动迁移", "created": _now(),
        "last_used": 0, "uses": 0}] + (st.get("keys") or [])}
    _write(st)
    audit({"event": "migrate", "keys": 1, "bind": len(wl)})
    # 明文只在日志里出现一次，方便机主自己去取
    try:
        (DATA / "首次密钥.txt").write_text(
            f"{token}\n（这行只出现一次；请保存后删除本文件。已绑定 {len(wl)} 个发送者）\n",
            encoding="utf-8")
    except Exception:
        pass
    return {"migrated": 1, "token_once": token, "bound": len(wl)}


def create(name: str, level: int = 2, bind: list[str] | None = None,
           note: str = "") -> dict:
    level = max(1, min(4, int(level)))
    st = _read()
    keys = st.get("keys") or []
    kid = f"K{len(keys) + 1}"
    while any(k.get("id") == kid for k in keys):
        kid = f"K{len(keys) + 2}"
    token = _new_token()
    salt = secrets.token_hex(16)
    keys.append({"id": kid, "name": name or kid, "level": level,
                 "level_name": {v: k for k, v in LEVELS.items()}[level],
                 "enabled": True, "salt": salt, "hash": _hash(token, salt),
                 "bind": [b for b in (bind or []) if b], "note": note,
                 "created": _now(), "last_used": 0, "uses": 0})
    st["keys"] = keys
    _write(st)
    audit({"event": "create", "key": kid, "level": level, "bind": len(bind or [])})
    return {"ok": True, "id": kid, "token": token, "level": level,
            "level_zh": LEVEL_ZH[level], "bind": bind or []}


def _find_by_token(token: str) -> dict | None:
    token = (token or "").strip().upper()
    if not token.startswith("KY-"):
        return None
    st = _read()
    for k in st.get("keys") or []:
        if not k.get("enabled", True):
            continue
        try:
            if hmac.compare_digest(_hash(token, k["salt"]), k["hash"]):
                return k
        except Exception:
            continue
    return None


def _find_by_sender(sender: str) -> dict | None:
    if not sender:
        return None
    st = _read()
    for k in st.get("keys") or []:
        if not k.get("enabled", True):
            continue
        if sender in (k.get("bind") or []):
            return k
    return None


def _touch(k: dict) -> None:
    try:
        st = _read()
        for x in st.get("keys") or []:
            if x.get("id") == k.get("id"):
                x["last_used"] = _now()
                x["uses"] = int(x.get("uses") or 0) + 1
        _write(st)
    except Exception:
        pass


def identify(sender: str, text: str = "") -> dict:
    """认出这条消息是谁、几级。返回 {ok, level, key_id, name, how}。"""
    if _read().get("keys") is None:
        migrate_legacy()
    k = _find_by_token((text or "")[:32]) if text else None
    if not k and text:
        # 只有消息开头带密钥才算（避免把正文里的"KY-"误当授权）
        head = (text or "").strip().split()[0] if text.strip() else ""
        k = _find_by_token(head)
        if k:
            return {"ok": True, "level": int(k["level"]), "key_id": k["id"],
                    "name": k["name"], "how": "token", "key": k}
    if k:
        return {"ok": True, "level": int(k["level"]), "key_id": k["id"],
                "name": k["name"], "how": "token", "key": k}
    k = _find_by_sender(sender)
    if k:
        return {"ok": True, "level": int(k["level"]), "key_id": k["id"],
                "name": k["name"], "how": "bound", "key": k}
    migrate_legacy()
    k = _find_by_sender(sender)
    if k:
        return {"ok": True, "level": int(k["level"]), "key_id": k["id"],
                "name": k["name"], "how": "bound", "key": k}
    return {"ok": False, "level": 0, "key_id": "", "name": "", "how": "none"}


def authorize(sender: str, cap: str, text: str = "") -> dict:
    """判断"这个发送者能不能做这个能力"。cap 见 CAP_MIN。

    fail-closed：授权层自身抛异常时一律按未授权拒绝，绝不放行。
    对外回执只用固定话术，不泄露机器信息 / 版本 / 用户名 / 密钥 ID。
    """
    need = int(CAP_MIN.get(cap, 3))
    try:
        who = identify(sender, text)
    except Exception as e:
        ar = audit({"event": "deny", "sender": sender, "cap": cap,
                    "why": "AUTH_ERROR", "err": type(e).__name__})
        return {"ok": False, "code": "AUTH_ERROR", "need": need, "level": 0,
                "msg": DENY_TEXT, "audit_lost": not ar.get("ok")}
    if not who.get("ok"):
        ar = audit({"event": "deny", "sender": sender, "cap": cap, "why": "NO_KEY"})
        return {"ok": False, "code": "NO_KEY", "need": need, "level": 0,
                "msg": DENY_TEXT, "audit_lost": not ar.get("ok")}
    level = int(who.get("level") or 0)
    if level < need:
        ar = audit({"event": "deny", "sender": sender, "cap": cap,
                    "key": who["key_id"], "level": level, "need": need,
                    "why": "LEVEL_TOO_LOW"})
        return {"ok": False, "code": "LEVEL_TOO_LOW", "need": need, "level": level,
                "msg": DENY_LEVEL_TEXT, "audit_lost": not ar.get("ok")}
    _touch(who["key"])
    ar = audit({"event": "allow", "sender": sender, "cap": cap, "key": who["key_id"],
                "name": who.get("name"), "level": level})
    return {"ok": True, "level": level, "key_id": who.get("key_id"),
            "name": who.get("name"), "need": need, "audit_lost": not ar.get("ok")}


def capability_matrix() -> list[dict]:
    """能力 → 最低等级对照（接线 / 审计用；不回显给陌生人）。"""
    return [{"cap": cap, "need": need, "level_zh": LEVEL_ZH[need],
             "cap_zh": CAP_ZH.get(cap, cap)}
            for cap, need in sorted(CAP_MIN.items(), key=lambda kv: kv[1])]


def gate(sender: str, cap: str, text: str = "") -> dict:
    """执行底座统一闸门：返回 ``{ok, code, msg, need, level}``，异常不外抛。"""
    return authorize(sender, cap, text)


def revoke(kid: str) -> dict:
    st = _read()
    for k in st.get("keys") or []:
        if k.get("id") == kid:
            k["enabled"] = False
            k["revoked"] = _now()
            _write(st)
            audit({"event": "revoke", "key": kid})
            return {"ok": True, "id": kid}
    return {"ok": False, "code": "NO_KEY", "msg": f"没有 {kid}"}


def enable(kid: str) -> dict:
    st = _read()
    for k in st.get("keys") or []:
        if k.get("id") == kid:
            k["enabled"] = True
            k.pop("revoked", None)
            _write(st)
            audit({"event": "enable", "key": kid})
            return {"ok": True, "id": kid}
    return {"ok": False, "code": "NO_KEY", "msg": f"没有 {kid}"}


def rotate(kid: str) -> dict:
    """换新密钥（旧密钥立即失效）。用于"手机丢了"这种场景。"""
    st = _read()
    for k in st.get("keys") or []:
        if k.get("id") == kid:
            token = _new_token()
            salt = secrets.token_hex(16)
            k["salt"], k["hash"] = salt, _hash(token, salt)
            k["rotated"] = _now()
            _write(st)
            audit({"event": "rotate", "key": kid})
            return {"ok": True, "id": kid, "token": token}
    return {"ok": False, "code": "NO_KEY", "msg": f"没有 {kid}"}


def listing() -> list[dict]:
    out = []
    for k in _read().get("keys") or []:
        out.append({"id": k.get("id"), "name": k.get("name"), "level": k.get("level"),
                    "level_zh": LEVEL_ZH.get(int(k.get("level") or 0), "?"),
                    "enabled": bool(k.get("enabled", True)),
                    "bind": len(k.get("bind") or []), "uses": k.get("uses") or 0,
                    "last_used": k.get("last_used") or 0,
                    "note": k.get("note") or ""})
    return out


def cli(argv: list[str] | None = None) -> dict:
    from .util import envelope
    argv = list(argv or [])
    sub = (argv[0] if argv else "list").lower()
    rest = argv[1:]

    def opt(name, default=None):
        if name in rest:
            i = rest.index(name)
            if i + 1 < len(rest):
                return rest[i + 1]
        return default

    if sub in ("list", "ls", ""):
        return envelope("auth.list", {"keys": listing(), "store": str(STORE),
                                      "deny_text": DENY_TEXT})
    if sub == "create":
        name = rest[0] if rest and not rest[0].startswith("--") else opt("--name", "新接入方")
        level = int(opt("--level", 2))
        bind = [b for b in str(opt("--bind", "")).split(",") if b]
        return envelope("auth.create", create(str(name), level, bind,
                                              note=str(opt("--note", ""))))
    if sub == "revoke":
        kid = rest[0] if rest else ""
        r = revoke(kid)
        return envelope("auth.revoke", r, ok=bool(r.get("ok")), code=r.get("code"),
                        msg=r.get("msg"))
    if sub == "enable":
        kid = rest[0] if rest else ""
        r = enable(kid)
        return envelope("auth.enable", r, ok=bool(r.get("ok")), code=r.get("code"),
                        msg=r.get("msg"))
    if sub == "rotate":
        kid = rest[0] if rest else ""
        r = rotate(kid)
        return envelope("auth.rotate", r, ok=bool(r.get("ok")), code=r.get("code"),
                        msg=r.get("msg"))
    if sub == "who":
        sender = rest[0] if rest else ""
        return envelope("auth.who", identify(sender))
    if sub == "audit":
        n = int(opt("--tail", 20))
        rows = []
        try:
            for line in AUDIT.read_text(encoding="utf-8").splitlines()[-n:]:
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
        except Exception:
            pass
        return envelope("auth.audit", {"rows": rows})
    if sub == "migrate":
        return envelope("auth.migrate", migrate_legacy())
    return envelope("auth", ok=False, code="BAD_ARG",
                    msg="用法: dp auth list|create <名字> --level 1-4 [--bind id1,id2]"
                        "|revoke <id>|enable <id>|rotate <id>|who <sender>|audit|migrate")
