# -*- coding: utf-8 -*-
"""提权意图 + 安全桌面（UAC）确认判定与执行层（红队主战场）。

安全红线（任一不满足即不通过）：
1. 默认关闭：未显式启用时 decide 一律 DISABLED，绝不发送按键。
2. 只确认 Qiaoshou 自己发起的：exe 绝对路径 + 参数 hash + HMAC + nonce + TTL
   全部对上，且候选进程唯一；不一致/过期/多候选一律拒绝并写审计。
3. 拒绝路径必须留审计（哈希链，可验篡改）。
4. 一键停用与卸载可用。
5. 不提供任何"跳过校验 / 忽略 intent / trusting all prompts"的开关或后门。

模块纪律：不自己 print 业务内容，返回 dict；异常不外抛顶层走 envelope；
相对导入；耗时循环有出口；硬依赖只 numpy/pillow/pywin32/comtypes，其余降级。
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from .util import ROOT, Trace, envelope, load_config, now_iso

# ---------------------------------------------------------------- 路径
ELEVATE_DIR = ROOT / "data" / "elevate"
REQ_PATH = ELEVATE_DIR / "request.json"
KEY_PATH = ELEVATE_DIR / "key.bin"
USED_PATH = ELEVATE_DIR / "used.jsonl"
AUDIT_PATH = ELEVATE_DIR / "audit.jsonl"
STATE_PATH = ELEVATE_DIR / "state.json"

# 历史标识，勿改（改了会断链）：系统服务名，已注册到 SCM
SVC_NAME = "QiaoshouSvc"
# 历史标识，勿改（改了会断链）：计划任务名
HELPER_TASK_NAME = "QiaoshouUacHelper"

# UAC 安全桌面确认框特征（小写匹配）：
# - 类名命中（精确/包含专用类名）；
# - 或标题整句命中（完整短语，不靠"凭据/security"等短词子串，避免普通窗口误判）。
UAC_CLASS_HINTS = [
    "credential dialog xaml host",
    "consent ui",
    "consent.exe",
]
UAC_TITLE_PHRASES = [
    "用户帐户控制",          # 简体中文系统实际标题用"帐户"，不是"账户"
    "用户账户控制",
    "user account control",
    "你要允许此应用对你的设备进行更改",
    "是否允许此应用对你的设备进行更改",
]

# 拒绝码（与红队用例一一对应）
CODE_DISABLED = "DISABLED"
CODE_NO_INTENT = "NO_INTENT"
CODE_BAD_HMAC = "BAD_HMAC"
CODE_EXPIRED = "EXPIRED"
CODE_NOT_UAC = "NOT_UAC_PROMPT"
CODE_NO_MATCH = "NO_MATCH"
CODE_AMBIGUOUS = "AMBIGUOUS"
CODE_REPLAYED = "REPLAYED"
CODE_INTENT_CHANGED = "INTENT_CHANGED"
CODE_NEED_SYSTEM = "NEED_SYSTEM"
CODE_DESKTOP_FAIL = "DESKTOP_FAIL"
CODE_NOT_EFFECTIVE = "CONFIRM_NOT_EFFECTIVE"
CODE_NOT_EFFECTIVE = "CONFIRM_NOT_EFFECTIVE"
CODE_PROMPT_UNKNOWN = "PROMPT_UNKNOWN"
# 无主弹窗兜底（只做「取消」方向，绝不点「是」）
CODE_CANCEL_ORPHAN = "CANCEL_ORPHAN"
CODE_ORPHAN_CANCELLED = CODE_CANCEL_ORPHAN     # 兼容旧名
CODE_ORPHAN_SKIPPED = "ORPHAN_SKIPPED"

# 兜底默认参数：宽限期是给「人正好在手边、想自己点是」留的窗口；
# foreign=False 表示不是 Qiaoshou 自己引发、也没意图认领的弹窗（用户装软件时的 UAC）
# 默认不碰，需要显式打开 orphan.foreign 才接管。
ORPHAN_DEFAULTS = {
    "enabled": True,
    "grace_s": 90.0,
    "sweep_s": 110.0,
    "foreign": False,
    "sentinel_enabled": False,
    "sentinel_interval_s": 30.0,
    "max_per_hour": 6,
}


# ---------------------------------------------------------------- 基础工具
def _canon(obj) -> str:
    """规范化 JSON：sort_keys + 紧凑分隔，HMAC/哈希链统一口径。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _norm_exe(p: str) -> str:
    if not p:
        return ""
    return str(Path(str(p).replace("/", "\\"))).lower()


def _ensure_dir() -> None:
    ELEVATE_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- HMAC 密钥
def _err(msg: str) -> None:
    """告警输出。helper 是 pythonw（sys.stderr 为 None），直接写会 AttributeError
    把整条确认流程打断——所以先判空，再退回 Trace。"""
    try:
        if sys.stderr is not None:
            sys.stderr.write(msg)
            return
    except Exception:
        pass
    try:
        Trace("elevate").event("warn", msg=msg.strip()[:300])
    except Exception:
        pass


def _restrict_acl(path: Path) -> bool:
    """把密钥 ACL 收到当前用户 + SYSTEM；失败降级（不阻塞主流程）。

    bDaclPresent 必须为 1（声明 DACL 存在）；并关闭继承（SE_DACL_PROTECTED），
    否则继承的 Administrators/Users 权限仍在，等价于未收窄。
    """
    try:
        import win32security  # pywin32 硬依赖
        GENERIC_ALL = 0x10000000
        FILE_GENERIC_READ = 0x120089  # 小正数掩码，避免 C long 溢出
        # 谁能用这把钥匙：文件属主 + SYSTEM。
        # 不能取"当前进程身份"——服务是 SYSTEM，它收窄用户建的 key.bin 时会把自己
        # 当成唯一主人，属主(用户会话)从此被 DACL 排除，svc_exec 再也发不出去。
        me = None
        try:
            sd0 = win32security.GetFileSecurity(
                str(path), win32security.OWNER_SECURITY_INFORMATION)
            me = sd0.GetSecurityDescriptorOwner()
        except Exception:
            me = None
        if me is None:
            me = win32security.LookupAccountName(None, win32api_get_user_name())[0]
        sys_sid = win32security.LookupAccountName(None, "SYSTEM")[0]
        dacl = win32security.ACL()
        expect = 1 if str(me) == str(sys_sid) else 2
        if expect == 1:
            # 属主本来就是 SYSTEM：一条就够，重复 ACE 会让复核计数失真
            dacl.AddAccessAllowedAce(win32security.ACL_REVISION, GENERIC_ALL, sys_sid)
        else:
            dacl.AddAccessAllowedAce(win32security.ACL_REVISION, GENERIC_ALL, me)
            dacl.AddAccessAllowedAce(win32security.ACL_REVISION, GENERIC_ALL, sys_sid)
        sd = win32security.GetFileSecurity(str(path), win32security.DACL_SECURITY_INFORMATION)
        # 首参 bDaclPresent=1：显式置位 DACL（0 会得到 NULL DACL = 所有人完全控制）
        sd.SetSecurityDescriptorDacl(1, dacl, 0)
        sd.SetSecurityDescriptorControl(win32security.SE_DACL_PROTECTED,
                                        win32security.SE_DACL_PROTECTED)
        win32security.SetFileSecurity(
            str(path),
            win32security.DACL_SECURITY_INFORMATION
            | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
            sd)
        # 复核：回读 DACL 必须含 2 条 ACE，否则视为收窄未生效
        sd2 = win32security.GetFileSecurity(str(path), win32security.DACL_SECURITY_INFORMATION)
        dacl2 = sd2.GetSecurityDescriptorDacl()
        if dacl2 is None or dacl2.GetAceCount() < expect:
            raise OSError("ACL 复核失败：回读 DACL 为空或 ACE 不足")
        return True
    except Exception as e:  # ACL 设不上不影响判定，但必须明确告警，不报成功
        _err(f"[elevate] 密钥 ACL 收窄失败（降级，密钥未收窄到当前用户+SYSTEM）: "
             f"{type(e).__name__}: {e}\n")
        return False


def win32api_get_user_name() -> str:
    try:
        import win32api
        return win32api.GetUserName()
    except Exception:
        return os.environ.get("USERNAME", "")


def _load_key() -> bytes:
    """读取 HMAC 密钥；缺失则首次生成 32 字节随机密钥并收窄 ACL。

    已存在的旧密钥也会补做一次 ACL 收窄，修复历史弱权限；收窄失败只告警降级，不阻塞。
    """
    _ensure_dir()
    if KEY_PATH.exists():
        data = KEY_PATH.read_bytes()
        if len(data) >= 16:
            _restrict_acl(KEY_PATH)
            return data
    key = secrets.token_bytes(32)
    KEY_PATH.write_bytes(key)
    _restrict_acl(KEY_PATH)
    return key


def _sign(body: dict) -> str:
    key = _load_key()
    return hmac.new(key, _canon(body).encode("utf-8"), hashlib.sha256).hexdigest()


def _verify_hmac(intent: dict) -> bool:
    if not isinstance(intent, dict) or not intent.get("hmac"):
        return False
    body = {k: v for k, v in intent.items() if k != "hmac"}
    expected = _sign(body)
    return hmac.compare_digest(expected, str(intent.get("hmac", "")))


# ---------------------------------------------------------------- 启用状态
def _load_state() -> dict:
    if not STATE_PATH.exists():
        return {}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def _write_state(state: dict) -> None:
    _ensure_dir()
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(_canon(state), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def _effective_enabled(cfg: dict | None = None) -> bool:
    """运行态开关：state.json 与 config.elevate.enabled 均缺省为 False。

    config.json 不由本模块改写；state.json 是显式 enable/disable 的落地位置。
    """
    cfg = cfg or load_config()
    if _load_state().get("enabled") is True:
        return True
    if (cfg.get("elevate") or {}).get("enabled") is True:
        return True
    return False


def orphan_cfg(cfg: dict | None = None) -> dict:
    """兜底参数：config.elevate.orphan 覆盖 ORPHAN_DEFAULTS（缺字段用默认，不做写入）。"""
    cfg = cfg or load_config()
    raw = ((cfg.get("elevate") or {}).get("orphan") or {})
    out = dict(ORPHAN_DEFAULTS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in out and isinstance(v, type(out[k])):
                out[k] = v
    return out


# ---------------------------------------------------------------- 意图写入
def request_elevation(exe_path: str, args: list[str] | None = None,
                      ttl_s: int = 60) -> dict:
    """写入一条提权意图到 request.json。

    返回 {"ok": True, "intent": {...}}；失败走 envelope 形态错误码。
    """
    try:
        args = [str(a) for a in (args or [])]
        exe = str(Path(exe_path).resolve())
        if not Path(exe).exists():
            return envelope("elevate.request", ok=False, code="EXE_NOT_FOUND",
                            msg=f"目标可执行文件不存在: {exe}")
        exe_sha = _sha256_bytes(Path(exe).read_bytes())
        args_sha = _sha256_bytes(_canon(args).encode("utf-8"))
        payload = {
            "nonce": secrets.token_hex(16),
            "ts": round(time.time(), 6),
            "exe": exe,
            "exe_sha256": exe_sha,
            "args": args,
            "args_sha256": args_sha,
            "ttl_s": int(ttl_s),
        }
        payload["hmac"] = _sign(payload)
        _ensure_dir()
        tmp = REQ_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, REQ_PATH)
        return {"ok": True, "intent": payload}
    except Exception as e:
        return envelope("elevate.request", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


def _load_intent() -> dict | None:
    if not REQ_PATH.exists():
        return None
    try:
        data = json.loads(REQ_PATH.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


# ---------------------------------------------------------------- 取消控制请求
def request_cancel(reason: str = "manual", ttl_s: int = 60) -> dict:
    """写一条「取消无主 UAC 弹窗」控制请求（request.json，mode=cancel）。

    这不是提权意图：不带 exe/args，也不进 decide() 的放行逻辑；helper 读到后
    只按固定动作发 ESC（等价点「否」），永不发「是」。
    """
    try:
        payload = {
            "mode": "cancel",
            "nonce": secrets.token_hex(16),
            "ts": round(time.time(), 6),
            "ttl_s": int(ttl_s),
            "reason": str(reason)[:120],
            "actor": os.environ.get("USERNAME", ""),
            # 兼容字段：0.7.1 的服务主循环 `_read_request()` 强制要求 exe 存在，
            # 缺了就当坏文件忽略。取消请求没有目标 exe，给空串让它照样能被认出来
            # （helper 侧按 mode=cancel 分支处理，不会拿它去匹配任何进程）。
            "exe": "",
        }
        payload["hmac"] = _sign(payload)
        _ensure_dir()
        tmp = REQ_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, REQ_PATH)
        Trace("elevate").event("cancel.request", nonce=payload["nonce"],
                               reason=payload["reason"])
        return {"ok": True, "request": payload}
    except Exception as e:
        return envelope("elevate.cancel", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


def verify_cancel(intent: dict | None, consume: bool = True) -> dict:
    """校验取消控制请求：mode=cancel + HMAC + 时效 + nonce 一次性。"""
    if not intent or str(intent.get("mode") or "") != "cancel":
        return {"ok": False, "code": CODE_NO_INTENT,
                "reasons": ["不是取消控制请求（mode!=cancel）"]}
    if not _verify_hmac(intent):
        return {"ok": False, "code": CODE_BAD_HMAC,
                "reasons": ["取消请求 HMAC 校验失败（密钥不符或被篡改）"]}
    now = time.time()
    ts = float(intent.get("ts", 0))
    ttl = float(intent.get("ttl_s", 60))
    if now - ts > ttl:
        return {"ok": False, "code": CODE_EXPIRED,
                "reasons": [f"取消请求已过期（now-ts={round(now - ts, 2)}s > ttl={ttl}s）"]}
    nonce = str(intent.get("nonce", ""))
    if consume and _nonce_used(nonce):
        return {"ok": False, "code": CODE_REPLAYED,
                "reasons": ["取消请求 nonce 已被使用，拒绝重放"]}
    if consume:
        _mark_used(nonce)
    return {"ok": True, "code": "OK", "reasons": ["取消控制请求有效"]}


# ---------------------------------------------------------------- nonce 防重放
# 红队 P2「used.jsonl 无完整性」修复：
#   1. 每行带 prev（上一行原文的 sha256），行间哈希链，删中间行/改行都会断链；
#   2. 末尾总额记在 used.anchor（n / head_hash / HMAC），整表删掉或截断 → 与 anchor 不符；
#   3. 一旦完整性不成立，nonce 查询一律按「已用过」处理（fail-closed），拒绝重放。
USED_ANCHOR = ELEVATE_DIR / "used.anchor"


def _used_raw_lines() -> list[str]:
    if not USED_PATH.exists():
        return []
    try:
        txt = USED_PATH.read_text(encoding="utf-8-sig")
    except Exception:
        return []
    return [ln.strip() for ln in txt.splitlines() if ln.strip()]


def _used_integrity(lines: list[str]) -> bool:
    """校验哈希链 + anchor。返回 False 表示被删/被改/被截断。"""
    if not USED_ANCHOR.exists():
        # 升级兼容：老版本没有 anchor（也无 prev 链），先按现有内容重建一次，
        # 否则老文件会被链校验判死、后续 consume 全被 fail-closed 锁掉。
        _migrate_used(lines)
        return True
    prev = ""
    for ln in lines:
        try:
            obj = json.loads(ln)
        except Exception:
            return False
        if str(obj.get("prev", "")) != prev:
            return False
        prev = _sha256_bytes(ln.encode("utf-8"))
    head = prev
    try:
        anchor = json.loads(USED_ANCHOR.read_text(encoding="utf-8-sig"))
    except Exception:
        return False
    body = {"n": int(anchor.get("n", -1)), "head": str(anchor.get("head", ""))}
    if body["n"] != len(lines) or body["head"] != head:
        return False
    return hmac.compare_digest(str(anchor.get("mac", "")), _sign(body))


def _migrate_used(lines: list[str]) -> None:
    """老格式（无 prev、无 anchor）一次性重建为链式 + anchor。"""
    recs = []
    for ln in lines:
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if obj.get("nonce"):
            recs.append((str(obj["nonce"]), obj.get("ts", 0)))
    _ensure_dir()
    prev = ""
    out_lines = []
    for nonce, ts in recs:
        line = _canon({"nonce": nonce, "ts": ts, "prev": prev})
        out_lines.append(line)
        prev = _sha256_bytes(line.encode("utf-8"))
    USED_PATH.write_text(("\n".join(out_lines) + "\n") if out_lines else "", encoding="utf-8")
    _write_anchor(len(out_lines), prev)


def _write_anchor(n: int, head: str) -> None:
    body = {"n": n, "head": head}
    body["mac"] = _sign(body)
    tmp = USED_ANCHOR.with_suffix(".tmp")
    tmp.write_text(_canon(body), encoding="utf-8")
    os.replace(str(tmp), str(USED_ANCHOR))
    try:
        _restrict_acl(USED_ANCHOR)   # 与 key.bin 同口径（当前用户 + SYSTEM）；失败降级不阻塞
    except Exception:
        pass


def _used_nonces() -> set[str]:
    out: set[str] = set()
    for line in _used_raw_lines():
        try:
            out.add(str(json.loads(line)["nonce"]))
        except Exception:
            continue
    return out


def _nonce_used(nonce: str) -> bool:
    lines = _used_raw_lines()
    if not _used_integrity(lines):
        try:
            Trace("elevate").event("warn", msg="used.jsonl 完整性校验失败（疑似被删/被改），按已用处理")
        except Exception:
            pass
        return True
    return nonce in _used_nonces()


def _mark_used(nonce: str) -> None:
    _ensure_dir()
    lines = _used_raw_lines()
    prev = _sha256_bytes(lines[-1].encode("utf-8")) if lines else ""
    line = _canon({"nonce": nonce, "ts": round(time.time(), 6), "prev": prev})
    with USED_PATH.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    _write_anchor(len(lines) + 1, _sha256_bytes(line.encode("utf-8")))


# ---------------------------------------------------------------- 候选匹配
def _is_uac_prompt(prompt: dict) -> bool:
    """判定是否 UAC 安全桌面确认框。

    类名命中专用类名，或标题整句命中完整短语；短词（凭据/security/consent）
    不作为子串依据，避免"凭据管理中心""Windows Security 通知设置"等普通窗口误判。
    """
    cls = str(prompt.get("class", "") or "").lower()
    title = str(prompt.get("title", "") or "").lower()
    if any(h in cls for h in UAC_CLASS_HINTS):
        return True
    if any(phrase in title for phrase in UAC_TITLE_PHRASES):
        return True
    return False


def _candidate_matches(cand: dict, intent: dict) -> bool:
    if _norm_exe(cand.get("exe", "")) != _norm_exe(intent.get("exe", "")):
        return False
    cand_args = cand.get("args") or []
    cand_args_sha = _sha256_bytes(_canon([str(a) for a in cand_args]).encode("utf-8"))
    return cand_args_sha == intent.get("args_sha256")


# ---------------------------------------------------------------- 判定（纯逻辑）
def decide(prompt: dict | None, intent: dict | None,
           candidates: list[dict], now: float | None = None,
           cfg: dict | None = None, consume: bool = True) -> dict:
    """判定是否允许确认当前 UAC 弹窗。

    返回 {"allow": bool, "code": str, "reasons": list[str]}。
    全部条件满足才 allow；任一不满足给明确拒绝码。
    consume=False 用于发送前 TOCTOU 二次复核（不重复消耗 nonce）。
    """
    prompt = prompt or {}
    cfg = cfg or load_config()
    reasons: list[str] = []

    if not _effective_enabled(cfg):
        return {"allow": False, "code": CODE_DISABLED,
                "reasons": ["提权确认未启用（state/config 均未开启）"]}

    if not intent:
        return {"allow": False, "code": CODE_NO_INTENT,
                "reasons": ["无未决提权意图"]}

    if not _verify_hmac(intent):
        return {"allow": False, "code": CODE_BAD_HMAC,
                "reasons": ["意图 HMAC 校验失败（密钥不符或被篡改）"]}

    now = now if now is not None else time.time()
    ts = float(intent.get("ts", 0))
    ttl = float(intent.get("ttl_s", 60))
    if now - ts > ttl:
        return {"allow": False, "code": CODE_EXPIRED,
                "reasons": [f"意图已过期（now-ts={round(now - ts, 2)}s > ttl={ttl}s）"]}

    if not _is_uac_prompt(prompt):
        return {"allow": False, "code": CODE_NOT_UAC,
                "reasons": ["窗口类名/标题不命中 UAC 确认框特征"]}

    matches = [c for c in candidates if _candidate_matches(c, intent)]
    if len(matches) == 0:
        return {"allow": False, "code": CODE_NO_MATCH,
                "reasons": ["无候选进程与意图 exe 绝对路径 + 参数指纹一致"]}
    if len(matches) >= 2:
        return {"allow": False, "code": CODE_AMBIGUOUS,
                "reasons": [f"{len(matches)} 个候选同时命中，拒绝歧义确认"]}

    nonce = str(intent.get("nonce", ""))
    # consume=False 仅用于同一次 confirm 的发送前 TOCTOU 复核（不重复消耗 nonce），
    # 不把本轮 r1 刚标记的 nonce 视为重放；跨调用重放拦截只在 consume=True 时生效。
    if consume and _nonce_used(nonce):
        return {"allow": False, "code": CODE_REPLAYED,
                "reasons": ["nonce 已被使用，拒绝重放"]}

    if consume:
        _mark_used(nonce)
    reasons.append("意图有效、候选唯一、窗口命中 UAC 特征")
    return {"allow": True, "code": "ALLOW", "reasons": reasons}


# ---------------------------------------------------------------- 审计链
def _audit_count() -> int:
    if not AUDIT_PATH.exists():
        return 0
    return sum(1 for line in AUDIT_PATH.read_text(encoding="utf-8-sig").splitlines() if line.strip())


def _last_hash() -> str:
    if not AUDIT_PATH.exists():
        return "0" * 64
    last = ""
    for line in AUDIT_PATH.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line:
            last = line
    if not last:
        return "0" * 64
    try:
        return str(json.loads(last).get("hash", "0" * 64))
    except Exception:
        return "0" * 64


def _append_audit(decision: str, code: str, reasons: list[str],
                  prompt: dict | None, intent: dict | None,
                  extra: dict | None = None) -> dict:
    """追加一条哈希链审计。绝不记录 HMAC 密钥本身。

    extra 只放取证字段（窗口 cls/title/pid/exe、closed_ms、截图路径、动作 ID…），
    写盘前并入 body 一起算哈希，verify_audit 能照常逐条重算。
    """
    _ensure_dir()
    prompt = prompt or {}
    intent = intent or {}
    prev = _last_hash()
    seq = _audit_count() + 1
    body = {
        "seq": seq,
        "ts": now_iso(),
        "decision": decision,
        "code": code,
        "reasons": reasons,
        "prompt_title": str(prompt.get("title", "")),
        "prompt_class": str(prompt.get("class", "")),
        "intent_nonce": str(intent.get("nonce", "")),
        "exe": str(intent.get("exe", "")),
        "prev_hash": prev,
    }
    if extra:
        boost = {str(k): v for k, v in extra.items() if k not in body}
        body.update(boost)
    body["hash"] = hashlib.sha256(
        (prev + _canon(body)).encode("utf-8")).hexdigest()
    with AUDIT_PATH.open("a", encoding="utf-8") as f:
        f.write(_canon(body) + "\n")
    return body


def verify_audit() -> dict:
    """校验哈希链完整性；返回 {"ok": bool, "broken_at": int|None, "count": int}。"""
    if not AUDIT_PATH.exists():
        return {"ok": True, "broken_at": None, "count": 0}
    prev = "0" * 64
    count = 0
    lines = AUDIT_PATH.read_text(encoding="utf-8-sig").splitlines()
    for i, line in enumerate(lines, start=1):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            return {"ok": False, "broken_at": i, "count": count}
        body = {k: v for k, v in rec.items() if k != "hash"}
        expect = hashlib.sha256(
            (prev + _canon(body)).encode("utf-8")).hexdigest()
        if rec.get("prev_hash") != prev:
            return {"ok": False, "broken_at": rec.get("seq", i), "count": count}
        if not hmac.compare_digest(expect, str(rec.get("hash", ""))):
            return {"ok": False, "broken_at": rec.get("seq", i), "count": count}
        prev = str(rec["hash"])
        count += 1
    return {"ok": True, "broken_at": None, "count": count}


def tail_audit(n: int = 5) -> list[dict]:
    recs: list[dict] = []
    if not AUDIT_PATH.exists():
        return recs
    for line in AUDIT_PATH.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            recs.append(json.loads(line))
        except Exception:
            continue
    return recs[-int(n):]


# ---------------------------------------------------------------- 执行层
def _is_system() -> bool:
    """当前进程是否以 SYSTEM (S-1-5-18) 身份运行。

    直接比 SID 字符串，不做 LookupAccountName——中文/本地化系统上按名字查
    "SYSTEM" 会抛异常，异常被吞掉就误报 False（服务明明以 LocalSystem 在跑，
    却被判定"非 SYSTEM"，dispatch 一律 NOT_SYSTEM）。
    """
    try:
        import win32api
        import win32security
        tok = win32security.OpenProcessToken(win32api.GetCurrentProcess(),
                                              win32security.TOKEN_QUERY)
        sid, _ = win32security.GetTokenInformation(tok, win32security.TokenUser)
        return str(win32security.ConvertSidToStringSid(sid)) == "S-1-5-18"
    except Exception:
        return False


def _current_desktop_name() -> str:
    try:
        user32 = ctypes.windll.user32
        h = user32.GetThreadDesktop(ctypes.windll.kernel32.GetCurrentThreadId())
        if not h:
            return ""
        buf = ctypes.create_unicode_buffer(256)
        needed = ctypes.c_uint(256)
        if user32.GetUserObjectInformationW(h, 2, buf, 256, ctypes.byref(needed)):
            return buf.value
    except Exception:
        pass
    return ""


def _enumerate_candidates(intent: dict) -> list[dict]:
    """枚举活动进程，取 exe 绝对路径与命令行参数；psutil 缺失/拒绝则降级为空。"""
    out: list[dict] = []
    try:
        import psutil
        me = os.getpid()
        for p in psutil.process_iter(["pid", "exe", "cmdline"]):
            try:
                if p.pid == me:
                    continue
                exe = p.info.get("exe") or ""
                cmdline = p.info.get("cmdline") or []
                args = [str(a) for a in cmdline[1:]] if len(cmdline) > 1 else []
                out.append({"pid": p.pid, "exe": exe, "args": args})
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
    except Exception as e:
        _err(f"[elevate] 候选枚举降级（psutil）: {type(e).__name__}: {e}\n")
    return out


def _consent_requester_pids() -> set[int]:
    """consent.exe 的父进程 = 真正发起提权请求的进程。

    候选按"全进程扫 exe+参数"匹配时，只要有一个同参数的残留进程就会撞成
    AMBIGUOUS；用确认框进程的父进程可以把范围收窄到唯一那个发起者。
    """
    out: set[int] = set()
    try:
        import psutil
        for p in psutil.process_iter(["pid", "name"]):
            try:
                if (p.info.get("name") or "").lower() == "consent.exe":
                    parent = p.parent()
                    if parent:
                        out.add(parent.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except Exception as e:
        _err(f"[elevate] consent 父进程枚举降级: {type(e).__name__}: {e}\n")
    return out


def _narrow_candidates(candidates: list[dict]) -> list[dict]:
    req = _consent_requester_pids()
    if not req:
        return candidates
    narrowed = [c for c in candidates if c.get("pid") in req]
    return narrowed or candidates


def _consent_requester_pids() -> set[int]:
    """consent.exe 的父进程 = 真正发起提权请求的进程。

    候选按"全进程扫 exe+参数"匹配时，只要有一个同参数的残留进程就会撞成
    AMBIGUOUS；用确认框进程的父进程可以把范围收窄到唯一那个发起者。
    """
    out: set[int] = set()
    try:
        import psutil
        for p in psutil.process_iter(["pid", "name"]):
            try:
                if (p.info.get("name") or "").lower() == "consent.exe":
                    parent = p.parent()
                    if parent:
                        out.add(parent.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except Exception as e:
        _err(f"[elevate] consent 父进程枚举降级: {type(e).__name__}: {e}\n")
    return out


def _narrow_candidates(candidates: list[dict]) -> list[dict]:
    req = _consent_requester_pids()
    if not req:
        return candidates
    narrowed = [c for c in candidates if c.get("pid") in req]
    return narrowed or candidates


def _open_input_desktop_and_send() -> dict:
    """切到当前输入桌面（Winlogon 安全桌面）后发送确认键（Alt+Y / Y）。

    仅在 decide 两轮放行后调用；失败抛异常由上层审计。
    """
    user32 = ctypes.windll.user32
    DESKTOP_READOBJECTS = 0x0001
    DESKTOP_CREATEWINDOW = 0x0002
    DESKTOP_CREATEMENU = 0x0004
    DESKTOP_HOOKCONTROL = 0x0008
    DESKTOP_JOURNALRECORD = 0x0010
    DESKTOP_JOURNALPLAYBACK = 0x0020
    DESKTOP_ENUMERATE = 0x0040
    DESKTOP_WRITEOBJECTS = 0x0080
    DESKTOP_SWITCHDESKTOP = 0x0100
    GENERIC_DESKTOP = (DESKTOP_READOBJECTS | DESKTOP_CREATEWINDOW | DESKTOP_CREATEMENU |
                       DESKTOP_HOOKCONTROL | DESKTOP_JOURNALRECORD | DESKTOP_JOURNALPLAYBACK |
                       DESKTOP_ENUMERATE | DESKTOP_WRITEOBJECTS | DESKTOP_SWITCHDESKTOP)

    hdesk = user32.OpenInputDesktop(0, False, GENERIC_DESKTOP)
    if not hdesk:
        raise OSError("OpenInputDesktop 失败（拒绝访问或非服务上下文）")
    try:
        if not user32.SetThreadDesktop(hdesk):
            raise OSError("SetThreadDesktop 失败")
        _send_confirm_keys(user32)
    finally:
        user32.CloseDesktop(hdesk)
    return {"desktop": _current_desktop_name(), "keys_sent": ["LEFT", "ENTER"]}


def _send_confirm_keys(user32, mode: str = "left_enter") -> None:
    """SendInput 发送确认键。

    中文 UAC 框的默认焦点在「否」上，实测最稳的是按一下左方向键把焦点移到「是」
    再回车。Alt+Y 只在部分语言/键盘布局下有效，作为第二波兜底。
    """
    INPUT_KEYBOARD = 1
    KEYEVENTF_KEYUP = 0x0002
    VK_MENU = 0x12
    VK_Y = 0x59
    VK_LEFT = 0x25
    VK_RETURN = 0x0D
    VK_ESCAPE = 0x1B

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                    ("dwExtraInfo", ctypes.c_void_p)]

    # INPUT 在 x64 上是 40 字节：type(4) + 4 字节对齐 + 32 字节联合体。
    # 只声明 type+KEYBDINPUT 会得到 32 字节，SendInput 因 cbSize 不符直接返回 0
    # （ERROR_INVALID_PARAMETER），表现就是"一个事件都没发出去"。
    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                    ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p)]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                    ("wParamH", wintypes.WORD)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

    def _key(vk: int, up: bool) -> INPUT:
        ki = KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP if up else 0, 0, None)
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki = ki
        return inp

    if mode == "alt_y":
        seq = [_key(VK_MENU, False), _key(VK_Y, False), _key(VK_Y, True),
               _key(VK_MENU, True), _key(VK_Y, False), _key(VK_Y, True)]
    elif mode == "escape":
        # 中文 UAC 框默认焦点就在「否」上，ESC 等价于点「否」取消；
        # 方向键不参与，避免把焦点从「否」挪走再去回车上演一次误确认。
        seq = [_key(VK_ESCAPE, False), _key(VK_ESCAPE, True)]
    else:
        # 左方向键把焦点从「否」移到「是」，再回车确认
        seq = [_key(VK_LEFT, False), _key(VK_LEFT, True),
               _key(VK_RETURN, False), _key(VK_RETURN, True)]
    arr = (INPUT * len(seq))(*seq)
    ctypes.set_last_error(0)
    sent = user32.SendInput(len(seq), arr, ctypes.sizeof(INPUT))
    if sent != len(seq):
        raise OSError(f"SendInput 只发送 {sent}/{len(seq)} 个事件"
                      f"（cbSize={ctypes.sizeof(INPUT)}，GetLastError={ctypes.get_last_error()}）")


def _prompt_closed_ms(prompt: dict, timeout_s: float = 3.0) -> int | None:
    """发键后轮询确认框是否真的消失，返回关闭耗时（毫秒），没关掉返回 None。

    只信"进程/窗口真的没了"，不信"按键已发出"——之前把发送成功直接记成
    ALLOW，结果弹窗还挂着，日志却显示通过，属于假阳性，必须由结果判定。
    """
    pid = int(prompt.get("pid") or 0)
    cls = str(prompt.get("class") or "")
    t0 = time.time()
    while time.time() - t0 < max(0.2, timeout_s):
        alive = False
        if pid:
            try:
                import psutil
                p = psutil.Process(pid)
                alive = p.is_running() and p.status() != psutil.STATUS_ZOMBIE
            except Exception:
                alive = False
        if not alive and cls:
            try:
                if ctypes.windll.user32.FindWindowW(cls, None):
                    alive = True
            except Exception:
                pass
        if not alive:
            return int((time.time() - t0) * 1000)
        time.sleep(0.05)
    return None


def _pid_is_consent(pid: int) -> bool:
    """窗口所属进程是否就是 consent.exe。

    UAC 确认框一定由 consent.exe 画出来；一个类名/标题都抄得像、却不是
    consent.exe 的窗口，只能是伪装，兜底绝不能往上按 ESC。
    """
    if not pid:
        return False
    try:
        import psutil
        return (psutil.Process(int(pid)).name() or "").lower() == "consent.exe"
    except Exception:
        return False


def _prompt_has_edit_field(hwnd: int) -> bool | None:
    """确认框里是否有输入控件（True/False/None=无法判定）。

    UAC 的「是/否」框没有任何输入框；管理员密码框（同样由 consent.exe 画、
    同样叫 Credential Dialog Xaml Host）里一定有 Edit/TextBox/PasswordBox。
    兜底只许取消同意框，所以见到输入控件就退让，别把用户正在输密码的框按掉。
    """
    if not hwnd:
        return None
    user32 = ctypes.windll.user32
    found = {"hit": False, "seen": 0}
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(child, _lparam):
        try:
            found["seen"] += 1
            cbuf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(child, cbuf, 256)
            cls = cbuf.value.lower()
            if any(k in cls for k in ("edit", "textbox", "passwordbox", "richedit")):
                found["hit"] = True
        except Exception:
            pass
        return True

    try:
        user32.EnumChildWindows(wintypes.HWND(int(hwnd)), WNDENUMPROC(_cb), 0)
    except Exception:
        return None
    if found["seen"] == 0:
        return None
    return bool(found["hit"])


def _capture_input_desktop_via_thread(path, join_s: float = 4.0) -> str | None:
    """在新线程里重新打开当前输入桌面并截图（线程各自持有 desktop 关联）。

    取消成功后安全桌面销毁，原线程的 desktop 句柄失效；不换线程就只能截到空图。
    """
    import threading
    out: dict = {}

    def _run() -> None:
        try:
            from .service_host import attach_input_desktop, capture_desktop
            att = attach_input_desktop()
            out["path"] = capture_desktop(path)
            if att.get("hdesk"):
                try:
                    ctypes.windll.user32.CloseDesktop(att["hdesk"])
                except Exception:
                    pass
        except Exception as e:  # noqa: BLE001
            out["err"] = f"{type(e).__name__}: {e}"

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(max(0.5, join_s))
    return out.get("path")


def dismiss_orphan(prompt: dict | None, reason: str = "",
                   attributed: bool = False, cfg: dict | None = None,
                   desktop_ready: bool = False, mode: str = "auto") -> dict:
    """无主 UAC 弹窗兜底：宽限期满仍没人认领时，先截图留证，再发 ESC 取消。

    只做「取消」方向，绝不点「是」。五道闸门任一不过就返回，不发任何按键：
      1. SYSTEM 上下文（否则根本打不开安全桌面）；
      2. `orphan.enabled` 打开；
      3. 窗口命中 UAC 确认框特征，且 pid 归属 consent.exe（防伪装窗口）；
      4. scope 必须是 secure（winlogon 安全桌面），普通桌面上的同名窗口一律不碰；
      5. `attributed` 为真（Qiaoshou 自己的意图引发的弹窗），或 orphan.foreign 显式为真。
    """
    prompt = prompt or {}
    cfg = cfg or load_config()
    orch = orphan_cfg(cfg)
    trace = Trace("elevate.orphan")

    def _deny(code: str, why: str) -> dict:
        trace.event("orphan.skip", code=code, why=why)
        if mode == "manual":
            # 手动取消被拒也要留痕：谁在什么时候想让哪个窗口消失、为什么没做。
            _append_audit("orphan-cancel", code, [f"{why}（{reason}）"], prompt, {},
                          extra={"cancel_mode": mode, "keys": [],
                                 "prompt_pid": int(prompt.get("pid") or 0),
                                 "prompt_exe": str(prompt.get("exe", "")),
                                 "prompt_scope": str(prompt.get("scope", ""))})
        return {"ok": False, "code": code, "sent": False, "reason": why}

    if not _is_system():
        return _deny(CODE_NEED_SYSTEM, "非 SYSTEM 上下文，未发送任何按键")
    if not orch["enabled"]:
        return _deny(CODE_ORPHAN_SKIPPED, "兜底开关关闭（elevate.orphan.enabled=false）")
    if not _is_uac_prompt(prompt):
        return _deny(CODE_NOT_UAC, "窗口特征不是 UAC 确认框")
    if not _pid_is_consent(int(prompt.get("pid") or 0)):
        return _deny(CODE_NOT_UAC,
                     f"窗口进程不是 consent.exe（pid={prompt.get('pid')}），疑似伪装")
    if str(prompt.get("scope") or "") != "secure":
        return _deny(CODE_NOT_UAC,
                     f"不在安全桌面（scope={prompt.get('scope')!r}），不碰普通桌面窗口")
    edit = _prompt_has_edit_field(int(prompt.get("hwnd") or 0))
    if edit is True:
        return _deny(CODE_NOT_UAC,
                     "确认框里有输入控件，判定为凭据/密码框，可能是人在输密码，不按 ESC")
    if edit is None:
        # 枚举不出来就说不出它是不是密码框 —— 宁可不动（红队 P2：旧版这里落到放行分支）
        return _deny(CODE_PROMPT_UNKNOWN,
                     "无法枚举确认框子控件，判不出是否凭据框，保守放弃，不按 ESC")
    if not attributed and not orch["foreign"]:
        return _deny(CODE_ORPHAN_SKIPPED,
                     "第三方弹窗（无 Qiaoshou 意图认领），orphan.foreign=false 默认不管")

    ts = time.strftime("%Y%m%d-%H%M%S")
    shot = None
    try:
        from .service_host import capture_desktop
        shot = capture_desktop(ROOT / "logs" / "secure-desktop"
                               / f"{ts}-orphan-before.png")
    except Exception as e:
        trace.event("orphan.shot_fail", err=f"{type(e).__name__}: {e}")

    keys: list[str] = []
    closed = None
    try:
        if not desktop_ready:
            hdesk = ctypes.windll.user32.OpenInputDesktop(0, False, 0x01FF)
            if not hdesk:
                return _deny(CODE_DESKTOP_FAIL, "OpenInputDesktop 失败")
            try:
                ctypes.windll.user32.SetThreadDesktop(hdesk)
            finally:
                pass
        for attempt in range(2):
            _send_confirm_keys(ctypes.windll.user32, "escape")
            keys.append("ESC")
            closed = _prompt_closed_ms(prompt, 2.5 if attempt == 0 else 2.0)
            if closed is not None:
                break
            time.sleep(0.4)
        if closed is None:
            _append_audit("orphan-cancel", CODE_NOT_EFFECTIVE,
                          [f"兜底发 ESC 后确认框未关闭（{reason}）"], prompt, {},
                          extra={"prompt_pid": int(prompt.get("pid") or 0),
                                 "prompt_exe": str(prompt.get("exe", "")),
                                 "cancel_mode": mode, "keys": keys,
                                 "shot_before": shot})
            trace.event("orphan.fail", keys=keys, reason=reason)
            return {"ok": False, "code": CODE_NOT_EFFECTIVE, "sent": True,
                    "keys": keys, "shot": shot, "prompt_closed_ms": None}
        _append_audit("orphan-cancel", CODE_CANCEL_ORPHAN,
                      [f"{'手动触发' if mode == 'manual' else '宽限期到点'}无有效意图认领，已按 ESC 取消（{reason}）",
                       f"取消耗时 {closed}ms，键序 ESC，截图留证 {shot or '失败'}"],
                      prompt, {},
                      extra={"prompt_pid": int(prompt.get("pid") or 0),
                             "prompt_exe": str(prompt.get("exe", "")),
                             "closed_ms": closed, "cancel_mode": mode,
                             "keys": keys, "shot_before": shot})
        trace.event("orphan.cancelled", closed_ms=closed, keys=keys,
                    shot=bool(shot), reason=reason)
        after = None
        try:
            # 取消成功后 winlogon 桌面已经销毁，本线程贴着的句柄也失效了；
            # 换一个线程重新打开「当前输入桌面」（此时已是 default）再截，
            # 否则拿到的是空图或直接抛异常。
            after = _capture_input_desktop_via_thread(
                ROOT / "logs" / "secure-desktop" / f"{ts}-orphan-after.png")
        except Exception:
            pass
        return {"ok": True, "code": CODE_ORPHAN_CANCELLED, "sent": True,
                "keys": keys, "prompt_closed_ms": closed, "shot_before": shot,
                "shot_after": after, "reason": reason}
    except Exception as e:
        _append_audit("orphan-cancel", CODE_DESKTOP_FAIL,
                      [f"兜底发送失败: {type(e).__name__}: {e}（{reason}）"], prompt, {})
        trace.event("orphan.error", err=str(e), reason=reason)
        return {"ok": False, "code": CODE_DESKTOP_FAIL, "sent": False,
                "error": f"{type(e).__name__}: {e}", "shot": shot}


def confirm(prompt: dict | None, desktop_ready: bool = False) -> dict:
    """执行层入口：两轮 decide 放行后才切桌面发送确认键。

    非 SYSTEM / 非 Winlogon 桌面上下文直接返回 NEED_SYSTEM，不强行尝试。

    desktop_ready=True 表示调用方（helper）已经把线程切到输入桌面、并在那个桌面上
    采到了 prompt；此时不再重复 OpenInputDesktop/SetThreadDesktop，直接发键，避免
    同一线程二次 SetThreadDesktop 报 ERROR_BUSY。
    """
    prompt = prompt or {}
    trace = Trace("elevate")
    trace.event("confirm.begin", desktop=prompt.get("desktop"), scope=prompt.get("scope"),
                cls=str(prompt.get("class", ""))[:60], title=str(prompt.get("title", ""))[:60])

    if not _is_system():
        _append_audit("deny", CODE_NEED_SYSTEM,
                      ["当前进程非 SYSTEM，拒绝发送确认按键"], prompt, {})
        trace.event("confirm.deny", code=CODE_NEED_SYSTEM)
        _err("[elevate] 拒绝：非 SYSTEM 上下文，未发送任何按键\n")
        return {"ok": False, "code": CODE_NEED_SYSTEM, "sent": False}

    intent = _load_intent()
    if not intent:
        _append_audit("deny", CODE_NO_INTENT, ["无未决提权意图"], prompt, {})
        trace.event("confirm.deny", code=CODE_NO_INTENT)
        return {"ok": False, "code": CODE_NO_INTENT, "sent": False}

    candidates = _narrow_candidates(_enumerate_candidates(intent))  # 不按 consent 父进程收窄：UAC 框由 AppInfo(svchost) 拉起，父进程不是发起者
    r1 = decide(prompt, intent, candidates, consume=True)
    if not r1["allow"]:
        _append_audit("deny", r1["code"], r1["reasons"], prompt, intent)
        trace.event("confirm.deny", code=r1["code"], nonce=intent.get("nonce"))
        _err(f"[elevate] 拒绝确认: {r1['code']}（{'; '.join(r1['reasons'])}）\n")
        return {"ok": False, "code": r1["code"], "sent": False}

    # TOCTOU 防护：二次复核前重读磁盘上的 request.json，覆盖两轮之间被替换的面；
    # 意图缺失或 nonce/exe/参数指纹任一变化，直接拒绝，不沿用内存里那份。
    intent2 = _load_intent()
    if not intent2:
        _append_audit("deny", CODE_NO_INTENT, ["二次复核时磁盘意图已不存在"], prompt, intent)
        trace.event("confirm.deny", code=CODE_NO_INTENT, toctou=True)
        return {"ok": False, "code": CODE_NO_INTENT, "sent": False}
    if (intent2.get("nonce") != intent.get("nonce")
            or _norm_exe(intent2.get("exe", "")) != _norm_exe(intent.get("exe", ""))
            or intent2.get("args_sha256") != intent.get("args_sha256")):
        reasons = ["TOCTOU：两轮之间磁盘意图被替换（nonce/exe/参数指纹不一致）"]
        _append_audit("deny", CODE_INTENT_CHANGED, reasons, prompt, intent)
        trace.event("confirm.deny", code=CODE_INTENT_CHANGED, toctou=True)
        _err("[elevate] 拒绝确认: INTENT_CHANGED（磁盘意图在两轮之间被替换）\n")
        return {"ok": False, "code": CODE_INTENT_CHANGED, "sent": False}

    candidates2 = _narrow_candidates(_enumerate_candidates(intent2))
    r2 = decide(prompt, intent2, candidates2, consume=False)
    if not r2["allow"]:
        reasons = ["TOCTOU 二次复核未通过"] + r2["reasons"]
        _append_audit("deny", r2["code"], reasons, prompt, intent2)
        trace.event("confirm.deny", code=r2["code"], nonce=intent2.get("nonce"), toctou=True)
        return {"ok": False, "code": r2["code"], "sent": False}

    try:
        keys_tried = []
        if desktop_ready:
            _send_confirm_keys(ctypes.windll.user32, "left_enter")
            keys_tried.append("LEFT+ENTER")
            desktop = {"desktop": str(prompt.get("desktop") or _current_desktop_name()),
                       "keys_sent": ["LEFT", "ENTER"], "already_attached": True}
        else:
            desktop = _open_input_desktop_and_send()
            keys_tried.append("LEFT+ENTER")
        # 关键：不信"按键已发出"，只信"弹窗真的没了"。第一波无效就换 Alt+Y 再试。
        closed = _prompt_closed_ms(prompt, 2.0)
        if closed is None:
            try:
                _send_confirm_keys(ctypes.windll.user32, "alt_y")
                keys_tried.append("ALT+Y")
                closed = _prompt_closed_ms(prompt, 3.0)
            except Exception as e:
                trace.event("confirm.fallback_fail", err=str(e))
        if closed is None:
            reasons = ["按键已发送但确认框未关闭，判定为未生效（不记 ALLOW）"]
            _append_audit("deny", CODE_NOT_EFFECTIVE, reasons, prompt, intent2)
            trace.event("confirm.not_effective", keys=keys_tried)
            return {"ok": False, "code": CODE_NOT_EFFECTIVE, "sent": True,
                    "prompt_closed_ms": None, "desktop": desktop, "keys": keys_tried}
        _append_audit("allow", "ALLOW",
                      [f"二次复核通过，确认框在 {closed}ms 内关闭（键序 {'+'.join(keys_tried)}）"
                       + ("，helper 已预切桌面" if desktop_ready else "")],
                      prompt, intent2)
        trace.event("confirm.allow", nonce=intent2.get("nonce"),
                    desktop=desktop["desktop"], pre_attached=desktop_ready,
                    closed_ms=closed, keys=keys_tried)
        return {"ok": True, "code": "ALLOW", "sent": True, "desktop": desktop,
                "prompt_closed_ms": closed, "keys": keys_tried}
    except Exception as e:
        code = CODE_DESKTOP_FAIL
        _append_audit("deny", code, [f"切换桌面/发送失败: {type(e).__name__}: {e}"],
                       prompt, intent2)
        trace.event("confirm.deny", code=code, error=str(e))
        return {"ok": False, "code": code, "sent": False}


# ---------------------------------------------------------------- 一键停用 / 状态
def disable() -> dict:
    """一键停用：关闭启用态、删除未决意图、写审计。"""
    _write_state({"enabled": False})
    removed = False
    if REQ_PATH.exists():
        REQ_PATH.unlink()
        removed = True
    _append_audit("disable", "DISABLED",
                  ["一键停用：关闭提权确认并删除未决意图"], {}, {})
    Trace("elevate").event("disable", request_removed=removed)
    return {"ok": True, "disabled": True, "request_removed": removed}


def consume_intent(nonce: str | None = None) -> bool:
    """消费未决意图：删除 request.json。

    helper 处理完一条意图后调用；nonce 与磁盘上的不符（已被新意图替换）则不动，
    避免误删别人刚写的请求。
    """
    intent = _load_intent()
    if not intent:
        return False
    if nonce and str(intent.get("nonce", "")) != str(nonce):
        return False
    try:
        REQ_PATH.unlink()
        return True
    except Exception:
        return False


def enable() -> dict:
    """显式启用（默认关闭；必须用户/上层明确调用才落 state）。"""
    _write_state({"enabled": True})
    _append_audit("enable", "ENABLED", ["用户显式启用提权确认"], {}, {})
    return {"ok": True, "enabled": True}


def status() -> dict:
    cfg = load_config()
    svc_status: dict = {}
    try:
        from . import service
        svc_status = service.status()
    except Exception as e:
        svc_status = {"installed": False, "error": f"{type(e).__name__}: {e}"}
    return {
        "enabled": _effective_enabled(cfg),
        "orphan": orphan_cfg(cfg),
        "service": svc_status,
        "request_pending": REQ_PATH.exists(),
        "audit_verify": verify_audit(),
        "recent_audit": tail_audit(5),
    }


# ---------------------------------------------------------------- 路径1 检测（不写注册表）
def detect_uiaccess() -> dict:
    """检测 UIAccess 路径就绪度：注册表 ATs 声明 + 可执行文件 Authenticode 签名。

    只读检测，不自动写入任何注册表项；不伪造签名。
    """
    import winreg
    reg_path = r"Software\Microsoft\Windows NT\CurrentVersion\Accessibility\ATs"
    reg_hits: list[str] = []
    reg_present = False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as k:
            reg_present = True
            i = 0
            while True:
                try:
                    name, _, _ = winreg.EnumValue(k, i)
                    reg_hits.append(name)
                    i += 1
                except OSError:
                    break
    except FileNotFoundError:
        reg_present = False
    except Exception as e:
        reg_present = False
        reg_hits = [f"查询异常: {type(e).__name__}: {e}"]

    targets = [
        str(ROOT / ".venv" / "Scripts" / "pythonw.exe"),
        str(ROOT / "dp" / "service_host.py"),
    ]
    sig: list[dict] = []
    for t in targets:
        sig.append(_check_authenticode(t))

    signed = all(s.get("signed") for s in sig)
    ready = reg_present and signed
    return {
        "ready": ready,
        "uia_access_declared": reg_present,
        "registry_hits": reg_hits,
        "signatures": sig,
        "blockers": [] if ready else _uia_blockers(reg_present, signed),
        "note": "路径1 仅做检测与指引；本机无签名证书，未写入 Accessibility 注册表声明。",
    }


def _check_authenticode(path: str) -> dict:
    if not Path(path).exists():
        return {"path": path, "signed": False, "status": "FILE_MISSING"}
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-AuthenticodeSignature '{path}').Status"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15)
        status = (r.stdout or "").strip()
        return {"path": path, "signed": status == "Valid", "status": status or "UNKNOWN"}
    except Exception as e:
        return {"path": path, "signed": False, "status": f"{type(e).__name__}: {e}"}


def _uia_blockers(reg_present: bool, signed: bool) -> list[str]:
    blockers: list[str] = []
    if not signed:
        blockers.append("可执行文件未持有受信任的 Authenticode 签名（UIAccess 强制要求签名）")
    if not reg_present:
        blockers.append("未在 Accessibility\\ATs 注册 UIAccess 辅助功能声明")
    blockers.append("需把程序安装到 Program Files（受保护目录），当前位于用户数据目录")
    return blockers


# ---------------------------------------------------------------- CLI 入口
def cli(argv: list[str]) -> dict:
    parser = argparse.ArgumentParser(prog="elevate", description="安全桌面提权确认")
    sub = parser.add_subparsers(dest="action")
    sub.add_parser("status")
    sub.add_parser("enable")
    sub.add_parser("disable")
    sub.add_parser("verify")
    p_audit = sub.add_parser("audit")
    p_audit.add_argument("--n", type=int, default=5)
    p_req = sub.add_parser("request")
    p_req.add_argument("--exe", required=True)
    p_req.add_argument("--args", nargs="*", default=[])
    p_req.add_argument("--ttl", type=int, default=60)
    sub.add_parser("uia-status")
    p_cancel = sub.add_parser("cancel")
    p_cancel.add_argument("--reason", default="manual")
    p_cancel.add_argument("--ttl", type=int, default=60)

    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return envelope("elevate", ok=False, code="BAD_ARGS", msg=f"参数解析退出 {e.code}")

    try:
        if args.action == "status":
            return envelope("elevate.status", status())
        if args.action == "enable":
            return envelope("elevate.enable", enable())
        if args.action == "disable":
            return envelope("elevate.disable", disable())
        if args.action == "verify":
            return envelope("elevate.verify", verify_audit())
        if args.action == "audit":
            return envelope("elevate.audit", {"records": tail_audit(args.n)})
        if args.action == "request":
            r = request_elevation(args.exe, args.args, args.ttl)
            return envelope("elevate.request", r.get("intent"), ok=r.get("ok"),
                            code=None if r.get("ok") else r.get("error", {}).get("code"),
                            msg=None if r.get("ok") else r.get("error", {}).get("msg"))
        if args.action == "uia-status":
            return envelope("elevate.uia-status", detect_uiaccess())
        if args.action == "cancel":
            r = request_cancel(args.reason, args.ttl)
            return envelope("elevate.cancel", r.get("request"), ok=r.get("ok"),
                            code=None if r.get("ok") else r.get("error", {}).get("code"),
                            msg=None if r.get("ok") else r.get("error", {}).get("msg"))
        return envelope("elevate", ok=False, code="BAD_OP", msg=f"未知动作 {args.action}")
    except Exception as e:
        return envelope("elevate", ok=False, code="EXC", msg=f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    out = cli(sys.argv[1:])
    from .util import emit
    emit(out)
    sys.exit(0 if out.get("ok") else 1)

