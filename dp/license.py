# -*- coding: utf-8 -*-
"""商业授权层（Free / Pro / 机构版），离线 Ed25519 验签，不联网。

分工：
- `edition()`：当前生效版本，来源顺序 =
    1) 本机有合法 license.json（edition 字段）→ 用它
    2) config.json 里 commercial.legacy_dev = true（开发自用，不打折功能）→ "pro"
    3) 其余 → "free"
- `gate(feature)`：功能闸门，Free 版只挡机构形态与高成本项（批量、审计导出、云端模型）。
- `consume_task()`：Free 版每天 200 次、累计 10000 次；Pro 不限。
- `activate(code)` / `auto_import()` / `bind_device()`：设备绑定 ≤ max_devices（默认 1，机构可按名单给多台），超了返回 DEVICE_LIMIT。

授权文件格式（license.json）：
    {"v":1,"edition":"pro","max_devices":3,"features":["cloud_model","unattended",...],
     "exp":null,"buyer":"","note":"","license_id":"<8hex>","sig":"<base64>"}
签名对象 = 除 sig 外的规范化 JSON（sort_keys, 无空格）。私钥只在 tools\\license_issue.py 手里，不进包。
"""
from __future__ import annotations

import base64
import json
import os
from datetime import date, datetime, timezone
from pathlib import Path

from . import machine
from .util import DATA, LOGDIR, ROOT, is_packaged, load_config, now_iso, strip_secrets

# 由 tools\license_issue.py --init 生成后粘贴（公钥进包，私钥绝不进）
PUBLIC_KEY_B64 = os.environ.get("DP_LICENSE_PUBKEY") or "wTm5O0PxxThb0RPb9e7W3akEKKpBqJKeS5mSRU6AI68="

LICENSE_PATHS = [
    Path(os.environ.get("LOCALAPPDATA", "")) / "Mindreach" / "license.json",
    DATA / "license.json",
    ROOT / "license.json",
]

# Free 版只挡“机构形态”和“高成本调用”；单机个人自用（含无人值守、断点续跑、
# 微信远程、提权代点、录制抬升、完整语音）全部放开，不靠阉割功能影响扩散。
FREE_BLOCKED = {
    "cloud_model": "云端模型（L1/L2 多步剧本）",
    "batch": "批量编排/多账号切换",
    "audit_export": "审计与回放导出",
}

FREE_DAILY_TASKS = 200
FREE_LIFETIME_TASKS = 10000


# ---------------------------------------------------------------- 基础
def _canon(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _verifier():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey  # noqa: PLC0415
    raw = base64.b64decode(PUBLIC_KEY_B64)
    return Ed25519PublicKey.from_public_bytes(raw)


def _license_file() -> Path | None:
    for p in LICENSE_PATHS:
        try:
            if p and p.exists():
                return p
        except Exception:
            continue
    return None


def load_license() -> dict | None:
    """返回已验签通过的授权字典；验签失败/过期/缺文件 → None。"""
    p = _license_file()
    if not p:
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("sig"):
        return None
    sig = data.pop("sig")
    try:
        _verifier().verify(base64.b64decode(sig), _canon(data))
    except Exception:
        data["sig"] = sig
        return {"_invalid": "SIGNATURE"}
    exp = data.get("exp")
    if exp:
        try:
            if date.fromisoformat(str(exp)) < date.today():
                data["sig"] = sig
                return {"_invalid": "EXPIRED"}
        except Exception:
            pass
    data["sig"] = sig
    return data


def device_whitelist(lic: dict | None = None) -> list[str]:
    """授权里写死的设备名单（机构多机用）。没写 = 老授权，按本机 bindings 计数。"""
    lic = load_license() if lic is None else lic
    if not lic:
        return []
    d = lic.get("devices")
    return [str(x) for x in d] if isinstance(d, list) else []


def device_permitted(lic: dict | None = None) -> bool:
    """带白名单的授权：本机指纹必须在名单内；不带的授权一律放行（向后兼容）。"""
    lic = load_license() if lic is None else lic
    if not lic or lic.get("_invalid"):
        return False
    wl = device_whitelist(lic)
    return (not wl) or machine.device_id() in wl


def _legacy_dev() -> bool:
    """开发自用豁免；商店 / MSIX 打包版一律关闭，不允许配置里的后门条款放行。"""
    if is_packaged():
        return False
    try:
        cfg = load_config() or {}
        return bool(((cfg.get("commercial") or {}).get("legacy_dev")))
    except Exception:
        return False


def packaged_config(cfg: dict | None = None) -> dict:
    """打包版配置：剥离明文密钥字段（配置里不携带 api_key/secret/token/password）。"""
    base = cfg if cfg is not None else load_config()
    return strip_secrets(base) if is_packaged() else dict(base)


def edition() -> str:
    lic = load_license()
    if lic and not lic.get("_invalid"):
        if device_permitted(lic):
            return str(lic.get("edition") or "pro").lower()
        # 授权是真的，但白名单里没有本机：按免费版跑，不静默给 Pro
        return "free"
    if _legacy_dev():
        return "pro"
    return "free"


def is_pro() -> bool:
    return edition() in ("pro", "org", "team", "enterprise")


def features() -> set[str]:
    lic = load_license()
    if not lic or lic.get("_invalid"):
        return set() if edition() == "free" else set(FREE_BLOCKED)
    if is_pro():
        return set(lic.get("features") or FREE_BLOCKED.keys()) | set(FREE_BLOCKED)
    return set(lic.get("features") or [])


def has(feature: str) -> bool:
    if is_pro():
        return True
    # 免费版默认放行，只有明确列在 FREE_BLOCKED 里的“机构形态/高成本项”才挡
    return feature not in FREE_BLOCKED


def gate(feature: str) -> dict:
    """给调用方用的统一闸门：{"ok":bool,"code":...,"msg":...}"""
    if has(feature):
        return {"ok": True, "feature": feature, "edition": edition()}
    why = FREE_BLOCKED.get(feature, feature)
    return {"ok": False, "code": "LICENSE_REQUIRED", "feature": feature, "edition": edition(),
            "msg": f"免费版不含「{why}」；个人自用与无障碍永久免费，机构按台授权。",
            "buy": "https://afdian.net/a/mindreach"}


# ---------------------------------------------------------------- 设备绑定
def _bindings_path() -> Path:
    return DATA / "bindings.json"


def bindings() -> dict:
    p = _bindings_path()
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            return d
    except Exception:
        pass
    return {"license_id": "", "devices": []}


def bind_device() -> dict:
    """把本机登记进授权名单；超出 max_devices 返回 DEVICE_LIMIT，不写盘。"""
    lic = load_license()
    if not lic or lic.get("_invalid"):
        return {"ok": False, "code": "NO_LICENSE", "msg": "没有有效授权，按免费版运行"}
    lid = str(lic.get("license_id") or "0")
    dev = machine.device_id()
    if not device_permitted(lic):
        return {"ok": False, "code": "DEVICE_NOT_ALLOWED", "device": dev,
                "msg": "这份授权的设备名单里没有本机；机构多机请把本机指纹（dev-…）报给签发方重发授权",
                "devices": device_whitelist(lic)}
    b = bindings()
    if b.get("license_id") != lid:
        b = {"license_id": lid, "devices": []}
    if dev in b["devices"]:
        return {"ok": True, "device": dev, "already": True, "max_devices": lic.get("max_devices", 3)}
    maxd = int(lic.get("max_devices") or 3)
    if len(b["devices"]) >= maxd:
        return {"ok": False, "code": "DEVICE_LIMIT",
                "msg": f"该授权已绑定 {len(b['devices'])}/{maxd} 台设备；机构使用请购买多机授权",
                "devices_bound": len(b["devices"]), "max_devices": maxd}
    b["devices"].append(dev)
    b["updated"] = now_iso()
    p = _bindings_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(b, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "device": dev, "bound": len(b["devices"]), "max_devices": maxd}


# ---------------------------------------------------------------- 免费版用量
def _ledger() -> Path:
    return LOGDIR / "commercial.jsonl"


def _read_events() -> list[dict]:
    p = _ledger()
    if not p.exists():
        return []
    out = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
                if isinstance(d, dict):
                    out.append(d)
            except Exception:
                continue
    except Exception:
        return out
    return out


def usage() -> dict:
    evs = [e for e in _read_events() if e.get("evt") == "task"]
    today = date.today().isoformat()
    daily = sum(1 for e in evs if str(e.get("ts", "")).startswith(today))
    return {"today": daily, "lifetime": len(evs),
            "daily_cap": FREE_DAILY_TASKS, "lifetime_cap": FREE_LIFETIME_TASKS,
            "edition": edition()}


def consume_task(n: int = 1) -> dict:
    """记一次任务。Free 版超限返回 LIMIT_REACHED（不写盘、不放行）。"""
    if is_pro():
        _append({"evt": "task", "n": n, "edition": "pro"})
        return {"ok": True, "edition": edition()}
    u = usage()
    if u["today"] + n > FREE_DAILY_TASKS:
        return {"ok": False, "code": "DAILY_LIMIT", "usage": u,
                "msg": f"免费版每天 {FREE_DAILY_TASKS} 次已用完；明天再来，或解锁 Pro。"}
    if u["lifetime"] + n > FREE_LIFETIME_TASKS:
        return {"ok": False, "code": "LIFETIME_LIMIT", "usage": u,
                "msg": f"免费额度已用完（累计 {FREE_LIFETIME_TASKS} 次）；解锁 Pro 后不限次。"}
    _append({"evt": "task", "n": n, "edition": "free"})
    return {"ok": True, "usage": usage()}


def _append(rec: dict) -> None:
    p = _ledger()
    p.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": now_iso(), **rec}
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- 激活
def _install_object(raw: dict) -> dict:
    """验签通过就把 license 字典落到 LICENSE_PATHS[0]，并立即绑本机。"""
    if not isinstance(raw, dict) or "sig" not in raw:
        return {"ok": False, "code": "BAD_CODE", "msg": "激活码缺少签名"}
    payload = dict(raw)
    sig = payload.pop("sig")
    try:
        _verifier().verify(base64.b64decode(sig), _canon(payload))
    except Exception:
        return {"ok": False, "code": "BAD_SIGNATURE", "msg": "激活码签名校验失败"}
    dst = LICENSE_PATHS[0]
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "edition": str(payload.get("edition")), "bound": bind_device(),
            "path": str(dst)}


def activate(code: str) -> dict:
    """把用户输入的激活串（base64 或 license.json 原文）写成 license.json，并立刻绑本机。"""
    txt = (code or "").strip()
    if txt.startswith("{"):
        try:
            return _install_object(json.loads(txt))
        except Exception:
            return {"ok": False, "code": "BAD_CODE", "msg": "激活码格式不对（JSON 解析失败）"}
    try:
        raw = json.loads(base64.b64decode(txt).decode("utf-8"))
    except Exception:
        return {"ok": False, "code": "BAD_CODE", "msg": "激活码格式不对（应为一整段文本）"}
    return _install_object(raw)


def auto_import(extra_dirs: list[str] | None = None, use_clipboard: bool = True) -> dict:
    """零输入激活：自动在「收件目录」和剪贴板里找授权，找到就直接落位。

    收件目录顺序：`DATA\\license_inbox\\`（发码方让客户放这里）→ `%USERPROFILE%\\Downloads`。
    只看 .json/.txt，单文件 ≤64KB，按修改时间倒序；内容既可以是 license.json 原文，
    也可以是设置页那种一整段激活码。命中后走同一个 `activate()` 通道（仍要验签）。
    """
    tried: list[str] = []
    dirs = [DATA / "license_inbox", Path(os.environ.get("USERPROFILE", "")) / "Downloads"]
    for d in list(extra_dirs or []):
        dirs.append(Path(d))
    files: list[Path] = []
    for d in dirs:
        try:
            if not d.exists():
                continue
            for p in d.glob("*"):
                if p.is_file() and p.suffix.lower() in (".json", ".txt") and p.stat().st_size <= 64 * 1024:
                    files.append(p)
        except Exception:
            continue
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for p in files:
        try:
            text = p.read_text(encoding="utf-8-sig").strip()
        except Exception:
            continue
        if "sig" not in text and len(text) < 32:
            continue
        tried.append(str(p))
        r = activate(text)
        if r.get("ok"):
            return {"ok": True, "via": "file", "path": str(p), "result": r}
        if r.get("code") in ("BAD_SIGNATURE",):
            continue
    if use_clipboard:
        try:
            import ctypes  # noqa: PLC0415

            u = ctypes.windll.user32
            k = ctypes.windll.kernel32
            u.OpenClipboard(None)
            try:
                h = u.GetClipboardData(13)  # CF_UNICODETEXT
                if h:
                    k.GlobalLock.restype = ctypes.c_void_p
                    ptr = k.GlobalLock(ctypes.c_void_p(h))
                    if ptr:
                        try:
                            txt = ctypes.wstring_at(ptr).strip()
                        finally:
                            k.GlobalUnlock(ctypes.c_void_p(h))
                        if txt and "sig" in txt:
                            tried.append("clipboard")
                            r = activate(txt)
                            if r.get("ok"):
                                return {"ok": True, "via": "clipboard", "result": r}
            finally:
                u.CloseClipboard()
        except Exception:
            pass
    return {"ok": False, "code": "NOTHING_FOUND", "tried": tried[-6:],
            "msg": "没在收件目录/下载目录/剪贴板里找到可用授权"}


def status() -> dict:
    lic = load_license()
    return {"edition": edition(), "device": machine.device_id(),
            "license": {k: lic.get(k) for k in ("edition", "license_id", "max_devices", "exp", "buyer")} if lic else None,
            "license_invalid": (lic or {}).get("_invalid") if lic else None,
            "bindings": bindings(), "usage": usage(),
            "blocked_in_free": FREE_BLOCKED,
            "features": sorted(features())}


# ---------------------------------------------------------------- CLI
USAGE = "status | gate <feature> | usage | activate <code> | autoimport | bind"


def cli(argv: list[str]) -> dict:
    from .util import envelope
    sub = (argv[0] if argv else "status").lower()
    if sub in ("status", ""):
        return envelope("license.status", status())
    if sub == "gate" and len(argv) > 1:
        return envelope("license.gate", gate(argv[1]))
    if sub == "usage":
        return envelope("license.usage", usage())
    if sub == "activate" and len(argv) > 1:
        r = activate(argv[1])
        return envelope("license.activate", r, ok=r["ok"], code=None if r["ok"] else r["code"], msg=r.get("msg"))
    if sub in ("autoimport", "auto"):
        r = auto_import()
        return envelope("license.autoimport", r, ok=r["ok"], code=None if r["ok"] else r["code"], msg=r.get("msg"))
    if sub == "bind":
        r = bind_device()
        return envelope("license.bind", r, ok=r["ok"], code=None if r["ok"] else r["code"], msg=r.get("msg"))
    return envelope("license", {"usage": USAGE}, ok=False, code="BAD_ARG", msg=f"未知子命令 {sub}")
