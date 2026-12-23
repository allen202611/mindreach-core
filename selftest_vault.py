# -*- coding: utf-8 -*-
"""线19 自测：密码保险柜桥（离线假桥 / 临时夹具，不碰真机、不联网、不弹窗）。

覆盖：
- 信封校验：版本不符 / 缺字段 / 类型不符 / 未知键忽略
- 匹配：域名全等、禁止子串、id 唯一、多命中 AMBIGUOUS、空账号跳过、空查询拒绝
- fail-closed：响应缺 `ok` 键不算成功
- 票据：一次性消费 + TTL 过期（假桥复刻 pwm/tickets.py 语义）
- 无人值守闸：allow_unattended 关闭时 fill 被拒；未确认被拒
- 备份监听：变更触发重解、解析失败保留上一份、半文件重试一次
- 审计：不落明文 / 不落动态码原文；写失败不静默吞
- TOTP：只返回码 + 剩余秒数，不落盘

跑法：.venv\\Scripts\\python.exe -X utf8 selftest_vault.py
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# 状态根指到临时目录，避免碰真实 config / logs
_TMP = Path(tempfile.mkdtemp(prefix="dp_selftest_vault_"))
os.environ["MINDREACH_STATE"] = str(_TMP)
os.environ["DP_VAULT_DIR"] = str(_TMP / "backup")

from dp import vault  # noqa: E402

STEPS: list[dict] = []


def step(name: str, ok: bool, detail: str = "") -> None:
    STEPS.append({"step": name, "ok": bool(ok), "detail": detail})
    print(("OK  " if ok else "!!  ") + name + (f"  {detail}" if detail else ""))


# ---------------------------------------------------------------- 夹具工具

def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def make_envelope(password: str, entries: list[dict], saved_at: str = "2026-12-22T10:00:00+08:00",
                  vault_id: str | None = None) -> dict:
    from argon2.low_level import Type, hash_secret_raw
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt = secrets.token_bytes(16)
    key = hash_secret_raw(password.encode("utf-8"), salt, time_cost=3,
                          memory_cost=65536, parallelism=1, hash_len=32, type=Type.ID)
    iv = secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(iv, json.dumps({"entries": entries}).encode("utf-8"),
                             vault.AAD)
    env = {"app": "pwm", "v": 2,
           "kdf": {"name": "argon2id", "m": 65536, "t": 3, "p": 1, "salt": _b64(salt)},
           "iv": _b64(iv), "ct": _b64(ct), "savedAt": saved_at}
    if vault_id:
        env["vaultId"] = vault_id
    return env


class FakeBridge:
    """复刻 pwm/service.py + pwm/tickets.py 语义：TTL 60s、用一次即焚。"""

    def __init__(self, entries: list[dict], unlocked: bool = True):
        self.entries = entries
        self.unlocked = unlocked
        self.tickets: dict[str, dict] = {}
        self.calls: list[tuple[str, dict]] = []
        self._seq = 0

    def call(self, method: str, **params: dict) -> dict:
        self.calls.append((method, params))
        if method == "hello":
            return {"ok": True, "vault": "unlocked" if self.unlocked else "locked"}
        if method == "status":
            return {"ok": True, "vault": "unlocked", "count": len(self.entries)}
        if method == "list":
            return {"ok": True, "identities": [vault._brief(e) for e in self.entries]}
        if method == "unlock":
            return {"ok": True} if params.get("master") else {"ok": False, "error": "主密码不对"}
        if method == "ticket":
            iid = params["identityId"]
            if not any(e.get("id") == iid for e in self.entries):
                return {"ok": False, "error": "没有这个身份"}
            self._seq += 1
            tok = f"ticket-{self._seq}"
            self.tickets[tok] = {"identity_id": iid, "exp": time.time() + 60, "used": False}
            return {"ok": True, "ticket": tok,
                    "exp": int(self.tickets[tok]["exp"]), "uses": 1}
        if method == "fill":
            t = self.tickets.get(params["ticket"])
            if not t:
                return {"ok": False, "result": "denied", "error": "票据无效"}
            if t["used"]:
                return {"ok": False, "result": "denied", "error": "票据已用过"}
            if time.time() > t["exp"]:
                return {"ok": False, "result": "denied", "error": "票据已过期"}
            t["used"] = True
            return {"ok": True, "result": "ok", "level": "L1"}
        if method == "otp":
            t = self.tickets.get(params["ticket"])
            if not t or t["used"]:
                return {"ok": False, "result": "denied", "error": "票据无效或已用过"}
            t["used"] = True
            return {"ok": True, "code": "246810", "remaining": 29}
        if method == "lock":
            return {"ok": True}
        if method == "audit":
            return {"ok": True, "rows": []}
        return {"ok": False, "error": f"未知方法 {method}"}


def _entry(eid: str, title: str, account: str, targets: list[str]) -> dict:
    return {"id": eid, "title": title, "account": account,
            "targets": [{"value": t} for t in targets], "template": "login"}


# ---------------------------------------------------------------- 用例

def test_envelope_validation() -> None:
    env = make_envelope("pw", [])
    ok, code, _ = vault.validate_envelope(env)
    step("信封校验：合法 v2 pwm 信封通过", ok, code)

    bad_v = dict(env, v=3)
    _, code, msg = vault.validate_envelope(bad_v)
    step("信封校验：v=3 判 VERSION_MISMATCH（版本不符）", code == "VERSION_MISMATCH", msg)

    bad_app = dict(env, app="chrome")
    _, code, _ = vault.validate_envelope(bad_app)
    step("信封校验：app 非 pwm 判 BAD_APP", code == "BAD_APP")

    missing = {k: v for k, v in env.items() if k != "ct"}
    _, code, msg = vault.validate_envelope(missing)
    step("信封校验：缺 ct 判 MISSING_FIELD（缺字段）", code == "MISSING_FIELD", msg)

    extra = dict(env, recovery={"x": 1}, vaultId="ab12cd34")
    ok, code, _ = vault.validate_envelope(extra)
    step("信封校验：recovery / vaultId 未知键忽略不报错", ok, code)

    step("信封校验：非 JSON 对象判 BAD_ENVELOPE",
         vault.validate_envelope([1, 2])[1] == "BAD_ENVELOPE")


def test_matching_rules() -> None:
    entries = [
        _entry("aaaa1111bbbb", "QQ 邮箱", "a@qq.com", ["mail.qq.com"]),
        _entry("cccc2222dddd", "QQ 小号", "b@qq.com", ["mail.qq.com"]),
        _entry("eeee3333ffff", "空账号", "", ["mail.qq.com"]),
        _entry("111122223333", "他站子域", "x@x.com", ["mail.qq.com.cn"]),
        _entry("555566667777", "裸域", "c@c.com", ["qq.com"]),
    ]
    r = vault.resolve("aaaa1111bbbb", entries=entries)
    step("匹配：id 唯一命中", r["ok"] and r["entry"]["id"] == "aaaa1111bbbb")

    r = vault.resolve("mail.qq.com", target={"kind": "domain", "value": "mail.qq.com"},
                      entries=entries)
    step("匹配：同域名两条不同账号 → AMBIGUOUS",
         r["code"] == "AMBIGUOUS" and len(r["candidates"]) == 2, r["why"])

    r = vault.resolve("mail.qq.com", target={"kind": "domain", "value": "mail.qq.com"},
                      entries=entries)
    ids = [c["id"] for c in r.get("candidates", [])]
    step("匹配：禁止子串/后缀（裸域 qq.com 不命中 mail.qq.com）",
         "555566667777" not in ids, str(ids))

    r = vault.resolve("mail.qq.com.cn", target={"kind": "domain", "value": "mail.qq.com.cn"},
                      entries=entries)
    step("匹配：mail.qq.com.cn 不被 mail.qq.com 抢走（全等）",
         r["ok"] and r["entry"]["id"] == "111122223333")

    r = vault.resolve("anything", target={"kind": "domain", "value": "mail.qq.com"},
                      entries=entries)
    ids = [c["id"] for c in r.get("candidates", [])]
    step("匹配：空账号条目被跳过", "eeee3333ffff" not in ids)

    r = vault.resolve("", entries=entries)
    step("匹配：空串查询拒绝 EMPTY_QUERY", r["code"] == "EMPTY_QUERY")

    r = vault.resolve("no-such-id", entries=entries)
    step("匹配：零命中 NOT_FOUND", r["code"] == "NOT_FOUND")


def test_fail_closed() -> None:
    class _EmptyTicketBridge(FakeBridge):
        def call(self, method: str, **params: dict) -> dict:
            if method == "ticket":
                return {}  # 缺 ok 键：必须按失败算
            return super().call(method, **params)

    fb = _EmptyTicketBridge([_entry("id1", "邮箱", "a@qq.com", ["mail.qq.com"])])
    res = vault.fill("id1", target={"kind": "domain", "value": "mail.qq.com"},
                     cfg={"vault": {"allow_unattended": True}}, unattended=True, bridge=fb)
    step("fail-closed：换票响应缺 ok 键不算成功",
         res["ok"] is False and res["code"] == "TICKET_DENIED")


def test_ticket_one_use_ttl() -> None:
    entries = [_entry("id1", "邮箱", "a@qq.com", ["mail.qq.com"])]
    fb = FakeBridge(entries)
    res = vault.fill("id1", target={"kind": "domain", "value": "mail.qq.com"},
                     cfg={"vault": {"allow_unattended": True}}, unattended=True, bridge=fb)
    step("票据：首次填票消费成功", res["ok"] is True)

    # 同一张票第二次用：假桥应拒（已烧）
    tk = next(iter(fb.tickets))
    res2 = fb.call("fill", ticket=tk)
    step("票据：一次性消费，二次使用被拒", res2["ok"] is False and res2["error"] == "票据已用过")

    # 过期票被拒
    fb.tickets["old"] = {"identity_id": "id1", "exp": time.time() - 1, "used": False}
    res3 = fb.call("fill", ticket="old")
    step("票据：TTL 过期票被拒", res3["ok"] is False and res3["error"] == "票据已过期")

    # 换票与填充各一次：本模块不自造 nonce
    ticket_calls = [m for m, _ in fb.calls if m == "ticket"]
    step("票据：fill 流程恰好换一张票", len(ticket_calls) == 1)


def test_unattended_gate() -> None:
    entries = [_entry("id1", "邮箱", "a@qq.com", ["mail.qq.com"])]
    fb = FakeBridge(entries)

    res = vault.fill("id1", target={"kind": "domain", "value": "mail.qq.com"},
                     cfg={"vault": {"allow_unattended": False}}, unattended=True, bridge=fb)
    step("无人值守：allow_unattended 关闭时 fill 被拒",
         res["ok"] is False and res["code"] == "VAULT_UNATTENDED_OFF")

    res = vault.fill("id1", target={"kind": "domain", "value": "mail.qq.com"},
                     cfg={"vault": {"allow_unattended": False}}, unattended=False,
                     confirm_cb=lambda a: False, bridge=fb)
    step("确认闸：用户未确认 → CONFIRM_DENIED",
         res["ok"] is False and res["code"] == "CONFIRM_DENIED")

    res = vault.fill("id1", target={"kind": "domain", "value": "mail.qq.com"},
                     cfg={"vault": {"allow_unattended": True}}, unattended=True, bridge=fb)
    step("无人值守：显式开启后放行", res["ok"] is True)


def test_backup_watcher_reparse() -> None:
    vault.reset_watcher()
    bdir = Path(os.environ["DP_VAULT_DIR"])
    shutil.rmtree(bdir, ignore_errors=True)
    bdir.mkdir(parents=True, exist_ok=True)
    pw = "backup-pw-123"

    v1 = make_envelope(pw, [{"id": "e1", "title": "旧条目", "account": "a@x.com",
                             "password": "old-secret"}], saved_at="2026-12-22T09:00:00+08:00")
    (bdir / "pwm-backup.json").write_text(json.dumps(v1), encoding="utf-8")
    w = vault.get_watcher({"vault": {"backup_dir": str(bdir)}})
    w.refresh()
    f1 = w.files["pwm-backup.json"]
    step("监听：首份备份解析通过", f1["ok"] is True and f1["savedAt"].startswith("2026-12-22T09"))

    # 备份被改写 → 重解到新信封
    v2 = make_envelope(pw, [{"id": "e2", "title": "新条目", "account": "b@x.com",
                             "password": "new-secret"}], saved_at="2026-12-22T10:30:00+08:00")
    (bdir / "pwm-backup.json").write_text(json.dumps(v2), encoding="utf-8")
    w.refresh()
    f2 = w.files["pwm-backup.json"]
    step("监听：备份变更触发重解（savedAt 更新）",
         f2["ok"] is True and f2["savedAt"].startswith("2026-12-22T10:30"),
         str(w.last_change))

    # 写成半个文件：保留上一份好信封，不立刻判损坏
    (bdir / "pwm-backup.json").write_text('{"app":"pwm","v":2,"kdf":{', encoding="utf-8")
    w.refresh()
    f3 = w.files["pwm-backup.json"]
    step("监听：半文件解析失败保留上一份", f3["ok"] is False and f3["envelope"] == v2)

    # 恢复完整备份后，本地解锁能读到新条目（回退路径）
    (bdir / "pwm-backup.json").write_text(json.dumps(v2), encoding="utf-8")
    vault.lock()
    res = vault.unlock(pw, path=bdir / "pwm-backup.json")
    step("备份重解：本地会话拿到新条目", res["ok"] is True and res["entries"] == 1)
    listing = vault.list_entries()
    step("备份重解：清单为新条目", listing and listing[0]["label"] == "新条目")


def test_secret_of_exact_match() -> None:
    bdir = Path(os.environ["DP_VAULT_DIR"])
    pw = "secret-pw-456"
    entries = [{"id": "abcdef123456", "title": "工作邮箱", "account": "w@x.com",
                "password": "work-secret",
                "targets": [{"value": "mail.work.com"}], "template": "login"}]
    env = make_envelope(pw, entries)
    (bdir / "pwm-backup-secret.json").write_text(json.dumps(env), encoding="utf-8")
    vault.lock()
    res = vault.unlock(pw, path=bdir / "pwm-backup-secret.json")
    step("精确匹配：本地解锁成功", res["ok"] is True)

    val, meta = vault.secret_of("abcdef123456", "password")
    step("精确匹配：按 id 全等取到明文",
         val == "work-secret" and meta["id"] == "abcdef123456")

    val2, _ = vault.secret_of("工作邮箱", "password")
    step("精确匹配：按标题全等取到明文", val2 == "work-secret")

    try:
        vault.secret_of("工作", "password")
        step("精确匹配：标题子串不再命中", False)
    except KeyError:
        step("精确匹配：标题子串不再命中", True)

    try:
        vault.secret_of("abcdef", "password")
        step("精确匹配：id 子串不再命中", False)
    except KeyError:
        step("精确匹配：id 子串不再命中", True)


def test_audit_no_plaintext() -> None:
    audit_file = _TMP / "audit.jsonl"
    old_audit = vault.AUDIT
    vault.AUDIT = audit_file
    try:
        vault.audit("fill", entry="id1", fp="fp:abcd1234", ok=True, reason="ok")
        vault.audit("otp", entry="id1", fp="fp:abcd1234", ok=True)
        text = audit_file.read_text(encoding="utf-8")
        step("审计：不落密码 / 动态码明文",
             "old-secret" not in text and "new-secret" not in text and "246810" not in text)
        step("审计：只落 fp/entry/hwnd 等元信息",
             "fp:abcd1234" in text and "id1" in text)

        # 写失败不静默吞：路径指到一个目录 → 打开抛 OSError
        vault.AUDIT = _TMP  # 目录，不能当文件追加
        ok = vault.audit("fill", entry="id1", ok=False, reason="disk_full")
        step("审计：OSError 不吞，返回 False 并留痕",
             ok is False and len(vault.audit_errors()) >= 1)
    finally:
        vault.AUDIT = old_audit


def test_totp_no_persist() -> None:
    entries = [_entry("id1", "邮箱", "a@qq.com", ["mail.qq.com"])]
    fb = FakeBridge(entries)
    audit_file = _TMP / "audit-otp.jsonl"
    old_audit = vault.AUDIT
    vault.AUDIT = audit_file
    try:
        bdir = Path(os.environ["DP_VAULT_DIR"])
        before = {p.name for p in bdir.glob("*")}
        res = vault.totp("id1", target={"kind": "domain", "value": "mail.qq.com"}, bridge=fb)
        step("TOTP：返回当前码 + 剩余秒数",
             res["ok"] and res["code"] == "246810" and res["remaining"] == 29)
        text = audit_file.read_text(encoding="utf-8") if audit_file.exists() else ""
        step("TOTP：动态码原文不进审计", "246810" not in text)
        after = {p.name for p in bdir.glob("*")}
        step("TOTP：不落盘新文件", after == before)
    finally:
        vault.AUDIT = old_audit


def main() -> int:
    test_envelope_validation()
    test_matching_rules()
    test_fail_closed()
    test_ticket_one_use_ttl()
    test_unattended_gate()
    test_backup_watcher_reparse()
    test_secret_of_exact_match()
    test_audit_no_plaintext()
    test_totp_no_persist()

    failed = [s for s in STEPS if not s["ok"]]
    print(f"\n{len(STEPS) - len(failed)}/{len(STEPS)} 通过")
    if failed:
        for s in failed:
            print("FAIL:", s["step"], s["detail"])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
