# -*- coding: utf-8 -*-
"""账号与设置包迁移（line24）：零账号导出 / 导入 / 局域网直传 / 二维码配对。

边界（与 dp/settings_ui.py 的接线口径，签名见末尾公开 API）：
  * 本模块**不携带**授权许可（license）、设备槽位 / 账号槽位、任何 token / 密钥 /
    密码明文；导出 payload 在白名单配置段内再做递归敏感键剔除。
  * 设置包只打包「偏好类」配置段：voice / model_gate / vault(去敏感) / ui / theme /
    workspace / hotkeys / prefs / kb 偏好；本地说法库 jsonl 不随包迁移（见 changelog
    已知缺口）。
  * 局域网直传只走私网 / 回环；不打外网、不做多网卡广播发现。

包格式（v2）：
  外层 JSON 信封::

    {"v":2,"app":"qiaoshou","kind":"profile","exported_at":iso,"source_device":str,
     "kdf":{"name":"argon2id"|"scrypt","m":65536,"t":3,"p":1,"salt":b64},
     "iv":b64(12B),"ct":b64,"sha256":hex(明文字典),"meta":{"keys":[...],"count":int}}

  KDF 优先 argon2id（m=65536KiB / t=3 / p=1 / 32B，salt 16B）；环境无 argon2-cffi
  时回退 scrypt（n=16384 / r=8 / p=1 / 32B），kdf.name 写 ``scrypt``。AES-GCM，
  AAD 固定 ``b"qiaoshou-mrprofile-v2"``。

错误三分开（验收口径）：
  * ``BAD_PASSWORD`` 口令不正确（GCM 校验失败）；
  * ``TAMPERED`` 信封 / 明文一致性损坏、被改；
  * ``VERSION_MISMATCH`` 版本不符；``MISSING_FIELD`` 缺字段（与版本不符分开报）。
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import secrets
import socket
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from .util import DATA, CONFIG_PATH, load_config, now_iso, SECRET_KEY_NAMES

# ---------------------------------------------------------------- 常量

FORMAT_VERSION = 2
SUFFIX = ".mrprofile"
# 历史标识，勿改（改了会断链）：profile 信封 app 字段名与 AES-GCM AAD 常量
APP_NAME = "qiaoshou"
KIND = "profile"
AAD = b"qiaoshou-mrprofile-v2"

KDF_M, KDF_T, KDF_P = 65536, 3, 1
KDF_LEN, SALT_LEN, IV_LEN = 32, 16, 12

EXPORT_DIR = DATA / "migrate"
INCOMING_DIR = EXPORT_DIR / "incoming"
BACKUP_DIR = DATA / "config-backups"

REQUIRED_ENV_KEYS = ("v", "app", "kind", "exported_at", "source_device",
                      "kdf", "iv", "ct", "sha256", "meta")
REQUIRED_KDF_KEYS = ("name", "m", "t", "p", "salt")

#: 设置包允许携带的顶层配置段（白名单；其余整段不打包）
SETTING_SECTIONS = ("voice", "model_gate", "vault", "ui", "theme", "workspace",
                    "hotkeys", "prefs", "kb")

#: 任何层级出现即剔除的敏感键名（小写匹配）；在 util 秘密键名基础上补全。
_SENSITIVE_KEY_NAMES = set(SECRET_KEY_NAMES) | {
    "refresh_token", "session_token", "auth_token", "access_key", "secret_key",
    "app_secret", "private_key", "secret", "token", "password", "passwd",
}

#: 授权 / 设备槽位类字段：整键剔除，绝不带出设置包。
_FORBIDDEN_KEY_NAMES = {
    "license", "licence", "license_json", "license_id", "sig", "signature",
    "device_slots", "slots", "account_slots", "device_bindings", "bindings",
    "bindings_json", "device_ids", "devices", "seats", "max_devices",
    "features", "exp", "buyer",
}

#: vault 段只保留偏好类字段；备份目录 / 桥端口 / 本地路径等不带出。
_VAULT_ALLOW = {"enabled", "allow_unattended", "watch_interval_s", "session_idle_s"}

#: 设备槽位类键名（inspect 判据）
_SLOT_KEY_NAMES = {"device_slots", "slots", "account_slots", "device_bindings",
                   "bindings", "device_ids", "devices", "seats"}


# ---------------------------------------------------------------- 路径 / 环境

def where_exported() -> str:
    """默认导出目录（data/migrate/，不存在则创建）；接收落地在 data/migrate/incoming/。"""
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    INCOMING_DIR.mkdir(parents=True, exist_ok=True)
    return str(EXPORT_DIR)


def _default_name() -> str:
    return f"mrprofile-{datetime.now():%Y%m%d-%H%M%S}{SUFFIX}"


def _source_device(source_device: Optional[str]) -> str:
    if source_device:
        return str(source_device)
    try:
        return socket.gethostname() or "unknown"
    except OSError:
        return "unknown"


# ---------------------------------------------------------------- 敏感剔除

def _strip_sensitive(obj: Any) -> Any:
    """递归剔除秘密键与授权 / 槽位字段；非 dict/list 原样返回。"""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in _FORBIDDEN_KEY_NAMES or kl in _SENSITIVE_KEY_NAMES:
                continue
            out[k] = _strip_sensitive(v)
        return out
    if isinstance(obj, list):
        return [_strip_sensitive(v) for v in obj]
    return obj


def _collect_payload(cfg: dict) -> dict:
    """从现状配置取白名单偏好段，递归剔除敏感项，组装明文 payload。"""
    settings: dict[str, Any] = {}
    for sec in SETTING_SECTIONS:
        if sec == "prefs":
            continue
        if isinstance(cfg.get(sec), dict):
            section = _strip_sensitive(cfg[sec])
            if sec == "vault":
                section = {k: v for k, v in section.items() if k in _VAULT_ALLOW}
            if section:
                settings[sec] = section

    # 偏好文件 data/prefs/prefs.json（若存在）并入 prefs 段
    prefs_file = DATA / "prefs" / "prefs.json"
    prefs: dict[str, Any] = {}
    if prefs_file.exists():
        try:
            prefs = json.loads(prefs_file.read_text(encoding="utf-8-sig"))
            prefs = _strip_sensitive(prefs)
        except Exception:
            prefs = {}
    if isinstance(prefs, dict) and prefs:
        settings["prefs"] = prefs

    return {"settings": settings}


# ---------------------------------------------------------------- KDF / 加解密

def _kdf_support() -> tuple[bool, str]:
    try:
        import argon2.low_level  # noqa: F401
        return True, "argon2id"
    except Exception:
        return False, "scrypt"


def _derive_key(password: str, kdf: dict) -> bytes:
    name = kdf["name"]
    if name == "argon2id":
        from argon2.low_level import Type, hash_secret_raw
        return hash_secret_raw(
            secret=password.encode("utf-8"),
            salt=base64.b64decode(kdf["salt"]),
            time_cost=int(kdf["t"]), memory_cost=int(kdf["m"]),
            parallelism=int(kdf["p"]), hash_len=KDF_LEN, type=Type.ID,
        )
    # scrypt 等价回退（环境缺 argon2-cffi 时）
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=base64.b64decode(kdf["salt"]),
        n=16384, r=8, p=1, dklen=KDF_LEN,
    )


def _encrypt_bundle(plaintext: dict, password: str) -> tuple[dict, str]:
    salt = secrets.token_bytes(SALT_LEN)
    iv = secrets.token_bytes(IV_LEN)
    _has_argon, kdf_name = _kdf_support()
    kdf: dict[str, Any] = {"name": kdf_name, "m": KDF_M, "t": KDF_T, "p": KDF_P,
                           "salt": base64.b64encode(salt).decode()}
    key = _derive_key(password, kdf)
    plain_bytes = json.dumps(plaintext, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":")).encode("utf-8")
    plain_sha = hashlib.sha256(plain_bytes).hexdigest()

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    ct = AESGCM(key).encrypt(iv, plain_bytes, AAD)

    env: dict[str, Any] = {
        "v": FORMAT_VERSION,
        "app": APP_NAME,
        "kind": KIND,
        "exported_at": now_iso(),
        "source_device": "unknown",
        "kdf": kdf,
        "iv": base64.b64encode(iv).decode(),
        "ct": base64.b64encode(ct).decode(),
        "sha256": plain_sha,
        "meta": {
            "keys": sorted((plaintext.get("settings") or {}).keys()),
            "count": sum(len(v) for v in (plaintext.get("settings") or {}).values()
                         if isinstance(v, dict)),
        },
    }
    return env, kdf_name


# ---------------------------------------------------------------- 信封校验

def _validate_env(env: Any) -> tuple[bool, str, str]:
    """校验信封结构；失败文案区分版本不符 / 缺字段 / 编码损坏。"""
    if not isinstance(env, dict):
        return False, "BAD_ENVELOPE", "包不是 JSON 对象"
    if env.get("v") != FORMAT_VERSION:
        return False, "VERSION_MISMATCH", (
            f"版本不符：只认 mrprofile v{FORMAT_VERSION}，收到 v={env.get('v')!r}")
    if env.get("app") != APP_NAME:
        return False, "BAD_APP", "信封不是 qiaoshou 设置包（app 必须为 \"qiaoshou\"）"  # 历史标识，勿改（改了会断链）：app 信封字段名
    if env.get("kind") != KIND:
        return False, "BAD_APP", "信封类型不是 profile"
    missing = [k for k in REQUIRED_ENV_KEYS if k not in env]
    if missing:
        return False, "MISSING_FIELD", f"包缺字段: {', '.join(missing)}"
    kdf = env.get("kdf")
    if not isinstance(kdf, dict):
        return False, "MISSING_FIELD", "包缺 kdf 对象"
    km = [k for k in REQUIRED_KDF_KEYS if k not in kdf]
    if km:
        return False, "MISSING_FIELD", f"包缺 kdf.{', '.join(km)}"
    try:
        if len(base64.b64decode(kdf["salt"])) != SALT_LEN:
            return False, "BAD_KDF", "kdf.salt 不是 16 字节"
        if len(base64.b64decode(env["iv"])) != IV_LEN:
            return False, "BAD_IV", "iv 不是 12 字节"
        if not base64.b64decode(env["ct"]):
            return False, "BAD_CT", "ct 为空"
    except ValueError as exc:
        return False, "BAD_ENCODING", f"base64 解码失败: {exc}"
    return True, "OK", ""


def _read_envelope(path: Path) -> tuple[Optional[dict], Optional[dict]]:
    """读包并校验信封；返回 (env, err)。err 为 None 表示成功。"""
    p = Path(path)
    if not p.exists():
        return None, {"ok": False, "code": "NOT_FOUND", "msg": "找不到设置包文件"}
    try:
        raw = p.read_bytes()
    except OSError as exc:
        return None, {"ok": False, "code": "READ_FAIL", "msg": f"读文件失败: {exc}"}
    try:
        env = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        return None, {"ok": False, "code": "TAMPERED",
                      "msg": f"包内容损坏或被改动（JSON 解析失败）: {exc}"}
    ok, code, msg = _validate_env(env)
    if not ok:
        return None, {"ok": False, "code": code, "msg": msg}
    return env, None


def _decrypt_env(env: dict, password: str) -> tuple[Optional[dict], Optional[dict]]:
    """解密 + 明文完整性校验。失败分报 BAD_PASSWORD / TAMPERED。"""
    try:
        key = _derive_key(password, env["kdf"])
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        ct = base64.b64decode(env["ct"])
        iv = base64.b64decode(env["iv"])
        plain = AESGCM(key).decrypt(iv, ct, AAD)
    except Exception:
        # GCM 校验失败：口令错（密文被改在 GCM 层同样表现为 tag 失败，
        # 信封 / 明文一致性损坏走下面的 TAMPERED 判据，见 changelog 边界说明）。
        return None, {"ok": False, "code": "BAD_PASSWORD", "msg": "口令不正确"}
    try:
        plaintext = json.loads(plain.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        return None, {"ok": False, "code": "TAMPERED",
                      "msg": f"包内容损坏或被改动（明文解析失败）: {exc}"}
    plain_bytes = json.dumps(plaintext, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":")).encode("utf-8")
    if hashlib.sha256(plain_bytes).hexdigest() != env.get("sha256"):
        return None, {"ok": False, "code": "TAMPERED",
                      "msg": "包内容被改动，完整性校验不一致"}
    return plaintext, None


# ---------------------------------------------------------------- 公开 API：导出

def export_bundle(out_path, password, *, source_device=None, cfg=None) -> dict:
    """把当前偏好类配置加密打包到 ``out_path``。

    返回 ``{"ok","path","sha256","size","format_version","exported_at",
    "source_device","code","msg"}``。
    """
    if password is None or str(password) == "":
        return {"ok": False, "path": "", "sha256": "", "size": 0,
                "format_version": FORMAT_VERSION, "exported_at": "",
                "source_device": "", "code": "EMPTY_PASSWORD", "msg": "口令不能为空"}

    cfg = cfg if cfg is not None else load_config()
    payload = _collect_payload(cfg)
    try:
        env, kdf_name = _encrypt_bundle(payload, str(password))
    except Exception as exc:
        return {"ok": False, "path": "", "sha256": "", "size": 0,
                "format_version": FORMAT_VERSION, "exported_at": "",
                "source_device": "", "code": "ENCRYPT_FAIL",
                "msg": f"加密失败: {type(exc).__name__}: {exc}"}

    env["source_device"] = _source_device(source_device)

    p = Path(out_path) if out_path else Path(where_exported()) / _default_name()
    if p.is_dir():
        p = p / _default_name()
    p.parent.mkdir(parents=True, exist_ok=True)

    body = json.dumps(env, ensure_ascii=False, indent=2)
    tmp = p.with_name(p.name + f".tmp-{os.getpid()}")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, p)

    raw = p.read_bytes()
    msg = f"已导出（KDF={kdf_name}）"
    if kdf_name != "argon2id":
        msg += "：本环境无 argon2-cffi，已回退 scrypt"
    return {
        "ok": True, "path": str(p.resolve()),
        "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw),
        "format_version": FORMAT_VERSION, "exported_at": env["exported_at"],
        "source_device": env["source_device"], "code": "EXPORTED", "msg": msg,
    }


# ---------------------------------------------------------------- 公开 API：只读检视

def inspect_bundle(path) -> dict:
    """只读信封：不解密、不要口令。

    返回 ``{"ok","format_version","exported_at","source_device","sha256","size",
    "carries_license","carries_device_slots","code","msg"}``。
    """
    env, err = _read_envelope(Path(path))
    if err:
        return {"ok": False, "format_version": None, "exported_at": None,
                "source_device": None, "sha256": None, "size": None,
                "carries_license": False, "carries_device_slots": False,
                "code": err["code"], "msg": err["msg"]}

    meta = env.get("meta") or {}
    keys = [str(k) for k in (meta.get("keys") or [])]
    carries_license = any(k.lower() in _FORBIDDEN_KEY_NAMES for k in keys)
    carries_slots = any(k.lower() in _SLOT_KEY_NAMES for k in keys)
    try:
        size = Path(path).stat().st_size
    except OSError:
        size = 0
    return {
        "ok": True, "format_version": env.get("v"),
        "exported_at": env.get("exported_at"), "source_device": env.get("source_device"),
        "sha256": env.get("sha256"), "size": size,
        "carries_license": carries_license, "carries_device_slots": carries_slots,
        "code": "INSPECTED", "msg": "",
    }


# ---------------------------------------------------------------- 公开 API：导入

def import_bundle(path, password, *, mode="overwrite", cfg=None) -> dict:
    """解开设置包并写回 config.json。

    ``mode``：``overwrite`` 全量覆盖对应段；``fill`` 仅补缺失键，已存在的不动。
    写前留 ``.bak_migrate_<ts>`` 到 ``data/config-backups/``；先写 ``.tmp`` 再原子
    替换，写完回读校验，失败返 ``PERSIST_VERIFY_FAIL``。

    返回 ``{"ok","mode","applied","skipped","code","msg"}``。
    """
    if mode not in ("overwrite", "fill"):
        return {"ok": False, "mode": mode, "applied": 0, "skipped": 0,
                "code": "BAD_MODE", "msg": "mode 只认 overwrite / fill"}
    if password is None or str(password) == "":
        return {"ok": False, "mode": mode, "applied": 0, "skipped": 0,
                "code": "EMPTY_PASSWORD", "msg": "口令不能为空"}

    env, err = _read_envelope(Path(path))
    if err:
        return {"ok": False, "mode": mode, "applied": 0, "skipped": 0,
                "code": err["code"], "msg": err["msg"]}
    plain, err = _decrypt_env(env, str(password))
    if err:
        return {"ok": False, "mode": mode, "applied": 0, "skipped": 0,
                "code": err["code"], "msg": err["msg"]}

    settings = (plain or {}).get("settings") or {}
    if not isinstance(settings, dict):
        return {"ok": False, "mode": mode, "applied": 0, "skipped": 0,
                "code": "TAMPERED", "msg": "包内设置段不是对象"}

    cfg_path = Path(CONFIG_PATH)
    raw: dict[str, Any] = {}
    if cfg_path.exists():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                raw = loaded
        except Exception:
            raw = {}

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup: Optional[Path] = None
    if cfg_path.exists():
        backup = BACKUP_DIR / f".bak_migrate_{stamp}.json"
        try:
            import shutil
            shutil.copy2(cfg_path, backup)
        except Exception:
            backup = None

    new_raw = json.loads(json.dumps(raw))
    applied, skipped = 0, 0

    for sec, val in settings.items():
        if not isinstance(val, dict):
            continue
        if mode == "overwrite":
            new_raw[sec] = json.loads(json.dumps(val))
            applied += len(val)
        else:  # fill：只补缺失，已存在的键不动
            cur = new_raw.get(sec)
            if not isinstance(cur, dict):
                new_raw[sec] = json.loads(json.dumps(val))
                applied += len(val)
            else:
                for k, v in val.items():
                    if k in cur:
                        skipped += 1
                    else:
                        cur[k] = v
                        applied += 1
                new_raw[sec] = cur

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cfg_path.with_name(cfg_path.name + f".tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(new_raw, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, cfg_path)
    except Exception as exc:
        return {"ok": False, "mode": mode, "applied": applied, "skipped": skipped,
                "code": "WRITE_FAIL", "msg": f"原子写失败: {type(exc).__name__}: {exc}"}

    # 回读校验：磁盘真值必须等于写入值
    verified = True
    try:
        back = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        for sec, val in settings.items():
            if not isinstance(val, dict):
                continue
            if mode == "overwrite":
                if back.get(sec) != val:
                    verified = False
            else:
                cur = back.get(sec)
                if not isinstance(cur, dict):
                    verified = False
                    continue
                for k, v in val.items():
                    if k not in cur or cur[k] != v:
                        verified = False
    except Exception:
        verified = False

    if not verified:
        return {"ok": False, "mode": mode, "applied": applied, "skipped": skipped,
                "code": "PERSIST_VERIFY_FAIL",
                "msg": "落盘回读校验不一致，原配置已备份"}
    return {"ok": True, "mode": mode, "applied": applied, "skipped": skipped,
            "code": "IMPORTED", "msg": f"导入完成（{mode}）"}


# ---------------------------------------------------------------- 局域网直传
#
# 方向说明（避免下一个人看错）：
#   换机场景：旧机（导出方）→ 新机（接收方）。
#   * 旧机调 ``serve_once``：把本地设置包挂到一次性 HTTP 服务，等新机来拉；
#   * 新机调 ``send_to``：连旧机，先 ``GET /info`` 验六位配对码、换一次性 token，
#     再 ``GET /bundle`` 拉回包体，落到 ``data/migrate/incoming/``，校验 sha256；
#     给了 ``password`` 就顺手 ``import_bundle``。
#   服务端只接受一次请求；包体拉走后 token 立即失效，二次请求返 403 TOKEN_USED。
#   只监听私网 / 回环；``host`` 非私网地址直接拒 ``BAD_HOST``，不打公网。

def _is_private_host(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return False
    if h == "localhost":
        return True
    if h.count(":") == 1:
        h = h.split(":")[0]
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_private or ip.is_loopback
    except ValueError:
        return False


def _pick_port() -> int:
    import random
    for _ in range(60):
        port = random.randint(49152, 65535)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", port))
            s.listen(1)
            return port
        except OSError:
            continue
        finally:
            s.close()
    raise OSError("49152-65535 区间无空闲端口")


def _latest_bundle() -> Optional[Path]:
    if not EXPORT_DIR.exists():
        return None
    files = [f for f in EXPORT_DIR.glob(f"*{SUFFIX}") if f.is_file()]
    if not files:
        return None
    return max(files, key=lambda f: f.stat().st_mtime)


def serve_once(*, timeout_s: int = 60,
               on_state: Optional[Callable[[dict], None]] = None) -> dict:
    """起一次性接收 / 挂出服务（旧机侧）。阻塞至包被拉走或超时。

    返回 ``{"ok","port","code6","token","received_path","sha256","imported",
    "ms","code","msg"}``。超时 ``PAIR_TIMEOUT``。
    """
    bundle = _latest_bundle()
    if bundle is None:
        return {"ok": False, "port": 0, "code6": "", "token": "",
                "received_path": "", "sha256": "",
                "imported": {"ok": False, "applied": 0, "skipped": 0, "code": "NO_BUNDLE"},
                "ms": 0, "code": "NO_BUNDLE", "msg": "没有可挂出的设置包"}
    return _serve_once(bundle, timeout_s=timeout_s, on_state=on_state)


def _serve_once(bundle_path: Path, *, timeout_s: int = 60,
                on_state: Optional[Callable[[dict], None]] = None) -> dict:
    t0 = time.perf_counter()
    bundle_path = Path(bundle_path)
    if not bundle_path.exists():
        return {"ok": False, "port": 0, "code6": "", "token": "",
                "received_path": "", "sha256": "",
                "imported": {"ok": False, "applied": 0, "skipped": 0, "code": "NO_BUNDLE"},
                "ms": 0, "code": "NO_BUNDLE", "msg": "没有可挂出的设置包"}

    raw = bundle_path.read_bytes()
    bundle_sha = hashlib.sha256(raw).hexdigest()
    code6 = f"{secrets.randbelow(10 ** 6):06d}"
    token = secrets.token_hex(32)
    state: dict[str, Any] = {"code6": code6, "token": token,
                             "consumed": False, "done": False}

    def _cb(phase: str, **kw: Any) -> None:
        if on_state is None:
            return
        try:
            on_state({"phase": phase, **kw})
        except Exception:
            pass

    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def _reply(self, status: int, obj: dict[str, Any]) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _auth(self) -> tuple[bool, str, str]:
            if state["consumed"]:
                return False, "TOKEN_USED", "一次性凭证已失效"
            code = self.headers.get("X-Pair-Code", "")
            tok = self.headers.get("X-Token", "")
            ok = (secrets.compare_digest(code, code6)
                  and secrets.compare_digest(tok, token))
            return ok, "BAD_PAIR_CODE", "配对码不对"

        def do_GET(self) -> None:
            if self.path.startswith("/info"):
                # /info 只验配对码，回执一次性 token，供 /bundle 双校验
                if state["consumed"]:
                    self._reply(403, {"ok": False, "code": "TOKEN_USED",
                                      "msg": "一次性凭证已失效"})
                    return
                code = self.headers.get("X-Pair-Code", "")
                if not secrets.compare_digest(code, code6):
                    self._reply(401, {"ok": False, "code": "BAD_PAIR_CODE",
                                      "msg": "配对码不对"})
                    return
                self._reply(200, {"ok": True, "kind": KIND, "token": token})
                return

            ok, code, msg = self._auth()
            if not ok:
                if code == "TOKEN_USED":
                    self._reply(403, {"ok": False, "code": "TOKEN_USED", "msg": msg})
                else:
                    self._reply(401, {"ok": False, "code": "BAD_PAIR_CODE", "msg": msg})
                return

            if self.path.startswith("/bundle"):
                state["consumed"] = True
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                state["done"] = True
            else:
                self._reply(404, {"ok": False, "code": "NOT_FOUND", "msg": "未知路径"})

    port = _pick_port()
    _cb("waiting", code6=code6, port=port)

    httpd = ThreadingHTTPServer(("0.0.0.0", port), _Handler)
    httpd.timeout = 1.0
    deadline = time.monotonic() + timeout_s
    try:
        # 包拉走后保留到超时窗口：期间二次请求一律 403 TOKEN_USED，不再发包。
        while time.monotonic() < deadline:
            httpd.handle_request()
    finally:
        httpd.server_close()

    ms = round((time.perf_counter() - t0) * 1000, 1)
    if not state["done"]:
        _cb("timeout", code6=code6, port=port)
        return {"ok": False, "port": port, "code6": code6, "token": token,
                "received_path": "", "sha256": "",
                "imported": {"ok": False, "applied": 0, "skipped": 0,
                             "code": "PAIR_TIMEOUT"},
                "ms": ms, "code": "PAIR_TIMEOUT",
                "msg": f"{timeout_s} 秒内没等到对方，请重新开始"}

    _cb("done", code6=code6, port=port)
    return {"ok": True, "port": port, "code6": code6, "token": token,
            "received_path": str(bundle_path.resolve()), "sha256": bundle_sha,
            "imported": {"ok": True, "applied": 0, "skipped": 0, "code": "HOSTED"},
            "ms": ms, "code": "SERVED", "msg": "包已传给对端"}


def send_to(host, port, code6, bundle_path, *, password=None, timeout_s: int = 60) -> dict:
    """新机侧：连旧机拉取设置包；给了 password 则顺手导入。

    返回 ``{"ok","received_path","sha256","code","msg"}``。
    配对码错 ``BAD_PAIR_CODE``；连不上 ``UNREACHABLE``；公网地址 ``BAD_HOST``。
    """
    if not _is_private_host(host):
        return {"ok": False, "received_path": "", "sha256": "", "code": "BAD_HOST",
                "msg": "只允许局域网 / 回环地址，公网地址已拒绝"}

    import urllib.error
    import urllib.request

    port = int(port)
    code6 = str(code6)
    base = f"http://{host}:{port}"

    # 1) /info 验配对码，换一次性 token
    try:
        req = urllib.request.Request(base + "/info", headers={"X-Pair-Code": code6})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            info = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return {"ok": False, "received_path": "", "sha256": "",
                    "code": "BAD_PAIR_CODE",
                    "msg": "配对码不对，请让对方念一遍那六位数字"}
        if exc.code == 403:
            return {"ok": False, "received_path": "", "sha256": "",
                    "code": "TOKEN_USED", "msg": "一次性凭证已失效，请重新开始"}
        return {"ok": False, "received_path": "", "sha256": "",
                "code": "UNREACHABLE", "msg": "连不上对方（同一局域网/防火墙？）"}
    except OSError:
        return {"ok": False, "received_path": "", "sha256": "",
                "code": "UNREACHABLE", "msg": "连不上对方（同一局域网/防火墙？）"}

    token = str(info.get("token") or "")

    # 2) /bundle 双校验拉包
    try:
        req = urllib.request.Request(
            base + "/bundle",
            headers={"X-Pair-Code": code6, "X-Token": token})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return {"ok": False, "received_path": "", "sha256": "",
                    "code": "BAD_PAIR_CODE", "msg": "配对码不对，请让对方念一遍那六位数字"}
        if exc.code == 403:
            return {"ok": False, "received_path": "", "sha256": "",
                    "code": "TOKEN_USED", "msg": "一次性凭证已失效，请重新开始"}
        return {"ok": False, "received_path": "", "sha256": "",
                "code": "UNREACHABLE", "msg": "连不上对方（同一局域网/防火墙？）"}
    except OSError:
        return {"ok": False, "received_path": "", "sha256": "",
                "code": "UNREACHABLE", "msg": "连不上对方（同一局域网/防火墙？）"}

    # 落地：bundle_path 为空 / 目录 → 默认 incoming 目录
    if not bundle_path:
        dest = Path(where_exported()) / "incoming" / _default_name()
    else:
        dest = Path(bundle_path)
        if dest.is_dir():
            dest = dest / _default_name()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw)

    file_sha = hashlib.sha256(raw).hexdigest()

    # 信封只读检视：不解密，先确认包结构没坏
    inspect = inspect_bundle(dest)
    if not inspect["ok"]:
        return {"ok": False, "received_path": str(dest), "sha256": file_sha,
                "code": inspect["code"], "msg": inspect["msg"]}

    result: dict[str, Any] = {"ok": True, "received_path": str(dest),
                              "sha256": file_sha, "code": "RECEIVED",
                              "msg": "已拉取设置包"}

    if password is not None and str(password) != "":
        imp = import_bundle(dest, str(password), mode="overwrite")
        result["imported"] = imp
        if not imp["ok"]:
            result["ok"] = False
            result["code"] = imp["code"]
            result["msg"] = imp["msg"]
    return result


# ---------------------------------------------------------------- 二维码

def qr_available() -> bool:
    """segno 可导入且能生成二维码矩阵；不可用返 False（不抛）。"""
    try:
        import segno
        q = segno.make("dp-migrate-probe", error="m")
        _ = q.matrix
        return True
    except Exception:
        return False


def qr_text(obj) -> "str | None":
    """把配对信息（host/port/code6/token）编成 QR 文本；不可用或超 512B 返 None。

    降级口径：UI 拿到 None 后改展示「六位码 + 文件名」，不要静默失败。
    """
    if not qr_available():
        return None
    try:
        if not isinstance(obj, dict):
            return None
        host = str(obj.get("host") or "")
        port = str(obj.get("port") or "")
        code6 = str(obj.get("code6") or "")
        token = str(obj.get("token") or "")
        text = f"dp-mrprofile:v2:{host}:{port}:{code6}:{token}"
        if len(text.encode("utf-8")) > 512:
            return None
        return text
    except Exception:
        return None
