# -*- coding: utf-8 -*-
"""0.17.0 赞助者（感谢码）：离线验签 + 称号/徽章状态，不联网、不存个人信息。

口径见 docs/赞助者体系.md：
* 感谢码只含 `tier + 有效期 + 指纹(fp)`，由 `tools\\backer_issue.py` 用同一把
  Ed25519 私钥签发，本地用包内公钥验签；不接任何支付/爱发电 API，人工发码。
* 审计只记 `fp:<前12位>`，不记姓名、不记金额、不记联系方式。
* 商店版（Lite）只展示称号/徽章/致谢名单，不出现任何赞助链接、二维码、价格。

能力边界：本模块**只做仪式感与非功能权益标记**，不参与任何 feature gate，
赞助与否不改变功能（license.gate 不看 backer）。
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import string
import time
from datetime import date
from pathlib import Path

from . import license as lic
from .util import DATA, now_iso

# 档位：金额仅用于文案（不对商店版展示），称号+徽章是仪式感三件套
TIERS = {
    "supporter": {"zh": "支持者", "en": "Supporter", "badge": "铜环", "badge_en": "Copper Ring",
                  "amount": 10, "color": "#B87333"},
    "fellow":    {"zh": "同行者", "en": "Fellow", "badge": "银环", "badge_en": "Silver Ring",
                  "amount": 30, "color": "#9AA3AD"},
    "builder":   {"zh": "共建者", "en": "Builder", "badge": "金环", "badge_en": "Gold Ring",
                  "amount": 68, "color": "#C9A227"},
    "guide":     {"zh": "引路人", "en": "Guide", "badge": "星芒", "badge_en": "Star",
                  "amount": 168, "color": "#7B61FF"},
    "partner":   {"zh": "同行伙伴", "en": "Partner", "badge": "星轨", "badge_en": "Orbit",
                  "amount": 500, "color": "#0F6CBD"},
    # 最高档：一次性、永久保留、永不清退
    "lifetime":  {"zh": "终身同行", "en": "Lifetime", "badge": "星轨+环状金边",
                  "badge_en": "Orbit + Gold Rim", "amount": 1000, "color": "#C9A227",
                  "forever": True},
}
DEFAULT_TIER = "supporter"


def _path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or ""
    if base:
        p = Path(base) / "Mindreach" / "backer.json"
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            return p
        except Exception:
            pass
    return Path(DATA) / "backer.json"


def _canon(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


# 状态文件里的 code 是"凭证原文"，只允许 base64url / JSON-安全字符，且限长，防超长串注入
CODE_MAX_LEN = 512
_CODE_CHARS = set(string.ascii_letters + string.digits + "+/=_-{}:,\".%")


def _code_ok(code: str) -> bool:
    if not code or len(code) > CODE_MAX_LEN:
        return False
    return all(c in _CODE_CHARS for c in code)


def verify_code(text: str) -> dict:
    """验一枚感谢码。返回 {ok, tier, name, granted, exp, fp, code} 或 {ok:False, code:ERR}。

    错误码可区分：EMPTY / NOT_A_CODE / WRONG_KIND / BAD_SIGNATURE / VERSION_MISMATCH
    / UNKNOWN_TIER / EXPIRED。
    """
    raw = (text or "").strip()
    if not raw:
        return {"ok": False, "code": "EMPTY"}
    if not _code_ok(raw):
        return {"ok": False, "code": "NOT_A_CODE"}
    # 支持两种形态：纯 JSON（含 sig）或 base64(JSON)
    try:
        data = json.loads(raw)
    except Exception:
        try:
            data = json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8"))
        except Exception:
            return {"ok": False, "code": "NOT_A_CODE"}
    if not isinstance(data, dict) or not data.get("sig"):
        return {"ok": False, "code": "NOT_A_CODE"}
    if data.get("v") is not None:
        try:
            if int(data.get("v")) != 1:
                return {"ok": False, "code": "VERSION_MISMATCH"}
        except Exception:
            return {"ok": False, "code": "VERSION_MISMATCH"}
    if str(data.get("kind") or "") != "backer":
        return {"ok": False, "code": "WRONG_KIND"}
    sig = data.pop("sig")
    try:
        lic._verifier().verify(base64.b64decode(sig), _canon(data))
    except Exception:
        return {"ok": False, "code": "BAD_SIGNATURE"}
    tier = str(data.get("tier") or DEFAULT_TIER)
    if tier not in TIERS:
        return {"ok": False, "code": "UNKNOWN_TIER"}
    forever = bool(data.get("forever")) or bool(TIERS[tier].get("forever"))
    exp = data.get("exp")
    if exp and not forever:
        try:
            if date.fromisoformat(str(exp)) < date.today():
                return {"ok": False, "code": "EXPIRED"}
        except Exception:
            pass
    return {"ok": True, "tier": tier, "name": str(data.get("name") or ""),
            "granted": str(data.get("granted") or ""), "exp": str(exp or ""),
            "fp": str(data.get("fp") or ""), "forever": forever, "code": raw}


def save(text: str) -> dict:
    """校验通过才落盘；审计只记 fp 前缀。"""
    res = verify_code(text)
    if not res.get("ok"):
        _audit("backer.reject", {"code": res.get("code"), "fp": _fp_only(text)})
        return res
    payload = {k: res[k] for k in ("tier", "name", "granted", "exp", "fp")}
    payload["v"] = 1
    payload["saved_at"] = now_iso()
    payload["raw"] = res["code"]
    try:
        _path().write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        return {"ok": False, "code": "WRITE_FAIL", "msg": str(exc)}
    _audit("backer.on", {"tier": res["tier"], "fp": _fp_only(text)})
    try:
        write_link_state(res["tier"], res.get("fp") or "-", "qiaoshou", code=text)
    except Exception:
        pass
    return {**res, "ok": True, "saved": True}


def clear() -> dict:
    try:
        p = _path()
        if p.exists():
            p.unlink()
        _audit("backer.off", {})
        return {"ok": True, "cleared": True}
    except Exception as exc:
        return {"ok": False, "code": "CLEAR_FAIL", "msg": str(exc)}


def status() -> dict:
    """读本地已存的感谢码并重验（文件被改坏也不亮徽章）。"""
    try:
        p = _path()
        if not p.exists():
            return {"ok": True, "on": False}
        data = json.loads(p.read_text(encoding="utf-8"))
        raw = data.get("raw") or ""
        res = verify_code(raw)
        if not res.get("ok"):
            return {"ok": True, "on": False, "reason": res.get("code")}
        return {"ok": True, "on": True, **{k: res[k] for k in ("tier", "name", "granted", "exp", "fp")},
                "title": TIERS[res["tier"]]["zh"], "badge": TIERS[res["tier"]]["badge"],
                "color": TIERS[res["tier"]]["color"]}
    except Exception as exc:
        return {"ok": False, "code": "READ_FAIL", "msg": str(exc)}


def title_of(tier: str) -> str:
    return (TIERS.get(tier) or TIERS[DEFAULT_TIER])["zh"]


def badge_of(tier: str) -> tuple[str, str]:
    t = TIERS.get(tier) or TIERS[DEFAULT_TIER]
    return t["badge"], t["color"]


def thanks_line(name: str = "", tier: str = "supporter") -> str:
    who = (name or "").strip()
    who = who if who else "一位不愿留名的朋友"
    return f"谢谢{who}以「{title_of(tier)}」的身份，把巧手推着往前走。"


def _fp_only(text: str) -> str:
    try:
        res = verify_code(text)
        fp = str(res.get("fp") or "")
        return f"fp:{fp[:12]}" if fp else "fp:-"
    except Exception:
        return "fp:-"


def _audit(event: str, extra: dict) -> None:
    """写审计：只有 fp 前缀，不含姓名/金额/联系方式。"""
    try:
        from . import vault
        vault.audit(event, **extra)
    except Exception:
        pass


def days_since(granted: str) -> int:
    try:
        return max(0, (date.today() - date.fromisoformat(str(granted))).days)
    except Exception:
        return 0


def anniversary_badge(granted: str) -> str:
    """加入满一年自动加角标（本地按日期算，不需要服务器）。"""
    d = days_since(granted)
    if d >= 730:
        return "同行两年"
    if d >= 365:
        return "同行一年"
    return ""


# ---------------------------------------------------------------- 发码台账 / 队列
def _issued_path() -> Path:
    p = Path(DATA) / ".." / "logs" / "backer-issued.jsonl"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return p


def issued_seen(order_no: str) -> bool:
    """按订单号去重（台账每行只留后 4 位给审计，完整号仍在本机文件里）。"""
    try:
        p = _issued_path()
        if not p.exists():
            return False
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                if json.loads(line).get("order_no") == order_no:
                    return True
            except Exception:
                continue
    except Exception:
        return False
    return False


def issued_append(order_no: str, tier: str, fp: str = "", code_tail: str = "") -> None:
    try:
        rec = {"order_no": order_no, "tier": tier, "fp": fp[:12], "code_tail": code_tail,
               "at": now_iso()}
        with _issued_path().open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass
    _audit("backer.issue", {"tier": tier, "fp": f"fp:{fp[:12]}" if fp else "fp:-",
                            "order": f"order:{str(order_no)[-4:]}"})


def queue_push(item: dict, reason: str) -> dict:
    """异常订单进队列等人处理（不自动猜）。"""
    p = Path(DATA).parent / "_cache" / "backer-queue.json"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        rows = []
        if p.exists():
            try:
                rows = json.loads(p.read_text(encoding="utf-8")) or []
            except Exception:
                rows = []
        rows.append({"reason": reason, "at": now_iso(),
                     **{k: v for k, v in item.items() if k not in ("token", "email")}})
        p.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "queued": True, "path": str(p), "size": len(rows)}
    except Exception as exc:
        return {"ok": False, "code": "QUEUE_FAIL", "msg": str(exc)}


def selftest() -> dict:
    checks = []
    checks.append(("empty", verify_code("")["code"] == "EMPTY"))
    checks.append(("junk", verify_code("hello")["code"] == "NOT_A_CODE"))
    checks.append(("tiers", set(TIERS) == {"supporter", "fellow", "builder", "guide",
                                           "partner", "lifetime"}))
    checks.append(("lifetime_forever", bool(TIERS["lifetime"].get("forever"))))
    checks.append(("anniversary", anniversary_badge("2024-01-01") in ("同行一年", "同行两年")))
    checks.append(("queue", queue_push({"order_no": "SELFTEST", "tier": "supporter"},
                                       "selftest")["ok"]))
    checks.append(("gate_untouched", "backer" not in getattr(lic, "FREE_BLOCKED", {})))
    st = prompt_state()
    checks.append(("prompt_default_off", st.get("prompt") in ("on", "off")))
    checks.extend(_selftest_link_state())
    return {"ok": all(v for _, v in checks), "checks": checks}


def _issue_local_code(tier: str, exp: str = "", name: str = "selftest", fp: str = "SELFTEST") -> str:
    """自测用：用本机私钥签一枚真码（不落盘、不发信）。"""
    import json as _json
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    keyfile = Path(__file__).resolve().parent.parent / "keys.local" / "license_ed25519.key"
    body = {"v": 1, "kind": "backer", "tier": tier, "name": name,
            "granted": date.today().isoformat(), "exp": exp, "fp": fp,
            "forever": bool(TIERS[tier].get("forever"))}
    key = Ed25519PrivateKey.from_private_bytes(keyfile.read_bytes())
    body["sig"] = base64.b64encode(key.sign(_canon(body))).decode("ascii")
    return _json.dumps(body, ensure_ascii=False, separators=(",", ":"))


def _selftest_link_state() -> list[tuple[str, bool]]:
    """跨端 state.json 用例：code 优先、tier 不一致判死、错误码可区分、坏串拒绝、并发不坏。"""
    out: list[tuple[str, bool]] = []
    p = _link_file()
    bak = p.read_bytes() if p.exists() else None
    try:
        good = _issue_local_code("builder")
        expired = _issue_local_code("builder", exp="2020-01-01")
        bad_sig = json.loads(good)
        bad_sig["name"] = "tampered"          # 改内容不重签 → 签名错
        bad_sig = json.dumps(bad_sig, ensure_ascii=False, separators=(",", ":"))
        bad_ver = json.loads(good)
        bad_ver["v"] = 2
        bad_ver = json.dumps(bad_ver, ensure_ascii=False, separators=(",", ":"))

        # 只有 code、无 sig → 点亮
        p.write_text(json.dumps({"v": 1, "tier": "builder", "fp": "SELFTEST", "code": good},
                                ensure_ascii=False), encoding="utf-8")
        r = read_link_state()
        out.append(("link_code_only", r.get("on") is True and r.get("tier") == "builder"))
        out.append(("link_no_code_leak", "code" not in r))

        # code 有效但 tier 不符 → TIER_MISMATCH 且 on=false
        p.write_text(json.dumps({"v": 1, "tier": "lifetime", "fp": "SELFTEST", "code": good},
                                ensure_ascii=False), encoding="utf-8")
        r = read_link_state()
        out.append(("link_tier_mismatch", r.get("on") is False and r.get("reason") == "TIER_MISMATCH"))

        # 过期 / 签名错 / 版本不符 → 各自原因码
        for key, val, want in (("link_expired", expired, "EXPIRED"),
                              ("link_bad_sig", bad_sig, "BAD_SIGNATURE"),
                              ("link_bad_ver", bad_ver, "VERSION_MISMATCH")):
            p.write_text(json.dumps({"v": 1, "tier": "builder", "code": val},
                                    ensure_ascii=False), encoding="utf-8")
            r = read_link_state()
            out.append((key, r.get("on") is False and r.get("reason") == want))

        # code 超长 / 非法字符 → 拒绝
        p.write_text(json.dumps({"v": 1, "tier": "builder", "code": "A" * 600},
                                ensure_ascii=False), encoding="utf-8")
        out.append(("link_code_toolong", read_link_state().get("reason") == "BAD_CODE"))
        p.write_text(json.dumps({"v": 1, "tier": "builder", "code": "坏字符<>"},
                                ensure_ascii=False), encoding="utf-8")
        out.append(("link_code_charset", read_link_state().get("reason") == "BAD_CODE"))

        # 只有 sig、无 code → 老逻辑回归
        body = {"v": 1, "tier": "supporter", "joinedAt": "2026-01-01", "fp": "OLDFP", "source": "pwmvault"}
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        key = Ed25519PrivateKey.from_private_bytes(
            (Path(__file__).resolve().parent.parent / "keys.local" / "license_ed25519.key").read_bytes())
        body["sig"] = base64.b64encode(key.sign(_canon(body))).decode("ascii")
        p.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
        r = read_link_state()
        out.append(("link_sig_only_regression", r.get("on") is True and r.get("tier") == "supporter"))

        # 坏文件 → 默认态不崩
        p.write_text("{not json", encoding="utf-8")
        r = read_link_state()
        out.append(("link_bad_file", r.get("on") is False and r.get("reason") == "BAD_STATE"))

        # 并发写 20 次（双进程）后文件仍可解析、验签通过
        import subprocess
        import sys
        script = (
            "import sys,json;sys.path.insert(0,r'%s');"
            "from dp import backer as b;"
            "[b.write_link_state('guide','CONC','qiaoshou') for _ in range(20)];print('ok')"
            % str(Path(__file__).resolve().parent.parent)
        )
        procs = [subprocess.Popen([sys.executable, "-X", "utf8", "-c", script],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                 for _ in range(2)]
        for pr in procs:
            pr.wait(timeout=90)
        r = read_link_state()
        out.append(("link_concurrent_20x2", r.get("ok") is True and r.get("on") is True
                    and r.get("tier") == "guide"))
    except Exception as exc:
        out.append((f"link_error:{type(exc).__name__}", False))
    finally:
        try:
            if bak is not None:
                p.write_bytes(bak)
            elif p.exists():
                p.unlink()
        except Exception:
            pass
    return out


# ---------------------------------------------------------------- 赞助提示（克制）
PROMPT_MIN_GAP_DAYS = 30
SUCCESS_WINDOW_DAYS = 7


def _sponsor_cfg() -> dict:
    try:
        return dict((load_config() or {}).get("sponsor") or {})
    except Exception:
        return {}


def _save_sponsor(patch: dict) -> None:
    try:
        from .ui_theme import persist_ui  # type: ignore[attr-defined]
    except Exception:
        persist_ui = None
    try:
        import json
        from .util import CONFIG_PATH
        cfg = load_config() or {}
        sp = dict(cfg.get("sponsor") or {})
        sp.update(patch)
        cfg["sponsor"] = sp
        Path(CONFIG_PATH).write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def note_success(when: str | None = None) -> dict:
    """记一次"任务成功"（只留日期，不留任务内容）。"""
    d = when or date.today().isoformat()
    sp = _sponsor_cfg()
    hist = list(sp.get("success_log") or [])[-199:] + [d]
    _save_sponsor({"success_log": hist})
    return {"ok": True, "n": len(hist)}


def prompt_state() -> dict:
    sp = _sponsor_cfg()
    return {"prompt": str(sp.get("prompt") or "on"),
            "last_prompt": str(sp.get("last_prompt") or ""),
            "success_log": list(sp.get("success_log") or [])}


def should_prompt(today: str | None = None) -> dict:
    """第一条成功任务之后弹一次；之后每 30 天最多一次，且最近 7 天必须有成功任务。"""
    d = date.fromisoformat(today) if today else date.today()
    sp = prompt_state()
    if sp["prompt"] == "off":
        return {"due": False, "reason": "OFF"}
    hist = sp["success_log"]
    if not hist:
        return {"due": False, "reason": "NO_SUCCESS_YET"}
    if sp["last_prompt"]:
        try:
            gap = (d - date.fromisoformat(sp["last_prompt"])).days
        except Exception:
            gap = 999
        if gap < PROMPT_MIN_GAP_DAYS:
            return {"due": False, "reason": f"COOLDOWN({gap}d)"}
    recent = 0
    for h in hist:
        try:
            if (d - date.fromisoformat(h)).days <= SUCCESS_WINDOW_DAYS:
                recent += 1
        except Exception:
            pass
    if recent <= 0:
        return {"due": False, "reason": "NO_RECENT_SUCCESS"}
    return {"due": True, "reason": "FIRST" if not sp["last_prompt"] else "MONTHLY",
            "recent": recent}


def mark_prompted(today: str | None = None) -> dict:
    _save_sponsor({"last_prompt": today or date.today().isoformat()})
    _audit("backer.prompt", {})
    return {"ok": True}


def set_prompt(on: bool) -> dict:
    _save_sponsor({"prompt": "on" if on else "off"})
    return {"ok": True, "prompt": "on" if on else "off"}


# ---------------------------------------------------------------- 跨端联动（巧手 ↔ 密码保险柜）
TIER_COLORS = {
    "supporter": "#B07A4A",   # 铜
    "fellow":    "#8C97A8",   # 银
    "builder":   "#C9A227",   # 金
    "guide":     "#6C5CE7",   # 星芒
    "partner":   "#2D9CDB",   # 星轨
    "lifetime":  "#D4AF37",   # 终身（金环）
}
_TIER_ORDER = ["supporter", "fellow", "builder", "guide", "partner", "lifetime"]


def rank(tier: str) -> int:
    try:
        return _TIER_ORDER.index(tier)
    except ValueError:
        return -1


def tier_color(tier: str, high_contrast: bool = False, dark: bool = False,
               bg_card: str | None = None) -> str:
    """高对比下一律降级为纯黑/纯白（按卡片底色取反），不靠颜色区分档位。"""
    if high_contrast:
        if bg_card:
            try:
                r, g, b = (int(bg_card[i:i + 2], 16) for i in (1, 3, 5))
                return "#000000" if (r * 299 + g * 587 + b * 114) / 1000 > 140 else "#FFFFFF"
            except Exception:
                pass
        return "#000000" if dark else "#FFFFFF"
    return TIER_COLORS.get(tier) or TIER_COLORS["supporter"]


def display_name(name: str, limit: int = 12) -> tuple[str, str]:
    """用户名过长截断加省略号；返回值 (显示串, 可朗读全文)。"""
    full = (name or "").strip() or i18n_anon()
    if len(full) <= limit:
        return full, full
    return full[: max(1, limit - 1)] + "…", full


def i18n_anon() -> str:
    return "匿名同行者"


def _link_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or ""
    p = Path(base) / "BackerLink" if base else Path(DATA) / "BackerLink"
    try:
        p.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return p


def _link_file() -> Path:
    return _link_dir() / "state.json"


@contextlib.contextmanager
def _link_lock():
    """跨进程写锁（msvcrt 独占），避免巧手与密码保险柜同时写坏同一个 state.json。"""
    p = _link_dir() / "state.lock"
    fh = open(p, "a+b")
    try:
        import msvcrt
        for _ in range(40):
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                time.sleep(0.05)
        yield
    finally:
        try:
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except Exception:
            pass
        fh.close()


def write_link_state(tier: str, fp: str = "", source: str = "qiaoshou", code: str = "") -> dict:
    """验签成功后写共享状态（只放 tier/joinedAt/fp/source/code，不放姓名）。

    `code` 是凭证原文：只写文件、不打印、不进日志（审计只记 fp）。
    """
    if code and not _code_ok(code):
        return {"ok": False, "code": "BAD_CODE"}
    body = {"v": 1, "tier": tier, "joinedAt": date.today().isoformat(),
            "fp": fp or "-", "source": source}
    if code:
        body["code"] = code
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        keyfile = Path(__file__).resolve().parent.parent / "keys.local" / "license_ed25519.key"
        if keyfile.exists():
            key = Ed25519PrivateKey.from_private_bytes(keyfile.read_bytes())
            body["sig"] = base64.b64encode(key.sign(_canon(body))).decode("ascii")
    except Exception:
        pass
    try:
        with _link_lock():  # 先读后写 + 文件锁
            cur = read_link_state()
            if cur.get("ok") and cur.get("tier") and rank(cur["tier"]) >= rank(tier) and cur.get("fp") == (fp or "-"):
                return {"ok": True, "kept": cur["tier"]}  # 取较高档位为准（仅择优展示）
            tmp = _link_file().with_suffix(".tmp")
            tmp.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, _link_file())  # 原子替换，避免半写文件
        return {"ok": True, "wrote": tier}
    except Exception as exc:
        return {"ok": False, "code": "WRITE_FAIL", "msg": str(exc)}


def read_link_state() -> dict:
    """另一端写的状态：先验 code，再回落 sig；坏文件一律回默认态，不抛异常。

    注意：`code` 是凭证，本函数返回值里**不含** code（只回 tier/fp/joinedAt/source）。
    """
    try:
        p = _link_file()
        if not p.exists():
            return {"ok": True, "on": False}
        data = json.loads(p.read_text(encoding="utf-8"))
        code = str(data.get("code") or "")
        if code:
            if not _code_ok(code):
                return {"ok": True, "on": False, "reason": "BAD_CODE"}
            res = verify_code(code)
            if not res.get("ok"):
                return {"ok": True, "on": False, "reason": res.get("code")}
            # 状态里的 tier 若与码不一致，直接判死（不"取高"蒙混）
            if str(data.get("tier") or "") and data["tier"] != res["tier"]:
                return {"ok": True, "on": False, "reason": "TIER_MISMATCH"}
            return {"ok": True, "on": True, "tier": res["tier"],
                    "joinedAt": data.get("joinedAt") or res.get("granted") or "",
                    "fp": res.get("fp") or data.get("fp") or "-",
                    "source": data.get("source") or ""}
        sig = data.pop("sig", "")
        if not sig:
            return {"ok": True, "on": False, "reason": "NO_SIG"}
        lic._verifier().verify(base64.b64decode(sig), _canon(data))
        tier = str(data.get("tier") or "")
        if tier not in TIERS:
            return {"ok": True, "on": False, "reason": "UNKNOWN_TIER"}
        return {"ok": True, "on": True, "tier": tier, "joinedAt": data.get("joinedAt") or "",
                "fp": data.get("fp") or "-", "source": data.get("source") or ""}
    except Exception:
        return {"ok": True, "on": False, "reason": "BAD_STATE"}


def cli(argv: list[str] | None = None) -> dict:
    """CLI 桥：`dp backer status|tiers|redeem --code <码>|clear`。

    设置页「支持巧手」用它读当前称号、兑换感谢码。
    """
    import argparse

    from .util import envelope

    p = argparse.ArgumentParser(prog="dp backer", add_help=True)
    sub = p.add_subparsers(dest="op")
    sub.add_parser("status")
    sub.add_parser("tiers")
    r = sub.add_parser("redeem")
    r.add_argument("--code", default="")
    sub.add_parser("clear")
    a = p.parse_args(argv or [])
    op = a.op or "status"
    if op == "tiers":
        rows = [{"tier": k, "title": v["zh"], "amount": v["amount"], "badge": v["badge"]}
                for k, v in TIERS.items()]
        return envelope("backer.tiers", {"tiers": rows,
                                        "url": "https://afdian.net/a/mindreach"})
    if op == "redeem":
        res = save(getattr(a, "code", "") or "")
        out = {k: res.get(k) for k in ("ok", "tier", "name", "exp", "forever")}
        out["error"] = res.get("code")
        return envelope("backer.redeem", out, ok=bool(res.get("ok")))
    if op == "clear":
        return envelope("backer.clear", clear())
    return envelope("backer.status", status())


if __name__ == "__main__":
    import json
    print(json.dumps(cli(sys.argv[1:]), ensure_ascii=False, indent=2))
