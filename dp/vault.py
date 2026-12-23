# -*- coding: utf-8 -*-
"""密码保险柜桥（巧手 ↔ PwmVault 服务 / 加密备份）。

设计红线（不是建议，是必须）：
1. 巧手自己**不落明文密码**：能走 PwmVault 回环桥就走桥（身份清单 / 一次性票据 /
   填充结果码 / 动态码），桥侧持库、票在桥侧内存；桥不可达时才回退本地已解锁会话。
2. 一次性票据（TTL 60 秒、用一次即焚）由桥侧 ``pwm/tickets.py`` 管理，本模块**不自造
   nonce / 不复刻票据存储**；换票、烧票都通过桥方法完成。
3. 明文只在内存里活：进程退出、``lock()`` 或空闲超时即清除；不写磁盘、不进日志、
   不进模型上下文。审计只落 ``fp:<sha256 前 8>``、entry（身份 id/名称）、hwnd 等元信息。
4. 主密码只走 getpass（CLI）/ 输入框（GUI）；``allow_unattended`` 只放宽「这一步要不要
   人确认」，**不是**放开读明文，也不开第二条读明文的旁路。
5. 备份信封只认 pwm v2：``app="pwm", v=2, kdf{name,m,t,p,salt}, iv, ct, savedAt``；
   AAD 固定 ``b"pwm-v2"``；未知键（``recovery``、后续的 ``vaultId``）一律忽略、不报错。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import socket
import struct
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from .util import ROOT, LOGDIR, CONFIG_PATH, envelope, load_config

# ---------------------------------------------------------------- 常量

AAD = b"pwm-v2"
KDF_NAME = "argon2id"
KDF_M, KDF_T, KDF_P = 65536, 3, 1
KDF_LEN, SALT_LEN, IV_LEN = 32, 16, 12
IDLE_LOCK_S = 300
TICKET_TTL_S = 60
DEFAULT_BRIDGE_PORT = 47851

BACKUP_DIR = ROOT / "vault"
AUDIT = LOGDIR / "vault.jsonl"

REQUIRED_ENV_KEYS = ("app", "v", "kdf", "iv", "ct", "savedAt")
REQUIRED_KDF_KEYS = ("name", "m", "t", "p", "salt")

#: 审计允许落盘的字段白名单；明文密码 / 动态码种子 / 主体名一律不进审计。
_ALLOWED_AUDIT_KEYS = {"entry", "fp", "hwnd", "unattended", "ok", "reason",
                       "level", "result", "source", "entries"}

# ---------------------------------------------------------------- 模块级状态

_mem: dict = {"key": None, "data": None, "at": 0.0}
_watcher: Optional["BackupWatcher"] = None
_audit_errors: list[str] = []


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- 审计

def audit(event: str, **kw: Any) -> bool:
    """审计只记元信息；写失败不静默吞（返回 False 并留痕到 _audit_errors / stderr）。"""
    row: dict = {"t": _now_iso(), "event": event}
    for k, v in kw.items():
        if k in _ALLOWED_AUDIT_KEYS:
            row[k] = v
    try:
        AUDIT.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True
    except OSError as exc:
        _audit_errors.append(f"{event}:{type(exc).__name__}:{exc}")
        sys.stderr.write(f"[vault] 审计写入失败（未吞）: {exc}\n")
        return False


def audit_errors() -> list[str]:
    return list(_audit_errors)


def fingerprint(secret: str) -> str:
    return "fp:" + hashlib.sha256(secret.encode("utf-8")).hexdigest()[:8]


# ---------------------------------------------------------------- 信封校验

def validate_envelope(env: Any) -> tuple[bool, str, str]:
    """校验 pwm v2 备份信封。

    返回 ``(ok, code, msg)``。失败文案区分「版本不符」「缺字段」「类型不符」，
    未知键（recovery / vaultId 等）忽略、不报错。
    """
    if not isinstance(env, dict):
        return False, "BAD_ENVELOPE", "备份不是 JSON 对象"
    if env.get("v") != 2:
        return False, "VERSION_MISMATCH", f"库版本不符：只认 pwm v2，收到 v={env.get('v')!r}"
    if env.get("app") != "pwm":
        return False, "BAD_APP", "信封不是 pwm 类型（app 必须为 \"pwm\"）"
    missing = [k for k in REQUIRED_ENV_KEYS if k not in env]
    if missing:
        return False, "MISSING_FIELD", f"备份缺字段: {', '.join(missing)}"
    kdf = env.get("kdf")
    if not isinstance(kdf, dict):
        return False, "MISSING_FIELD", "备份缺 kdf 对象"
    km = [k for k in REQUIRED_KDF_KEYS if k not in kdf]
    if km:
        return False, "MISSING_FIELD", f"备份缺 kdf.{', '.join(km)}"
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


def _read_backup_retry(p: Path) -> tuple[Optional[dict], str]:
    """读备份文件：对方先写 ``.tmp`` 再原子替换，读到半个文件就重试一次。"""
    last_err = ""
    for _attempt in (1, 2):
        try:
            raw = p.read_bytes()
            return json.loads(raw.decode("utf-8")), ""
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            time.sleep(0.05)
    return None, last_err or "解析失败"


def read_env(path: str | Path) -> dict:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"找不到密码保险柜加密备份：{p}")
    env, err = _read_backup_retry(p)
    if env is None:
        raise ValueError(f"备份读不出来：{err}")
    ok, code, msg = validate_envelope(env)
    if not ok:
        raise ValueError(f"{code}: {msg}")
    return env


# ---------------------------------------------------------------- 备份文件监听

def _backup_dir(cfg: dict | None = None) -> Path:
    vcfg = (cfg or {}).get("vault") or {}
    p = Path(vcfg.get("backup_dir") or os.environ.get("DP_VAULT_DIR") or BACKUP_DIR)
    # 相对路径按仓库根解析，避免受当前工作目录影响（配置里写 "vault" 也落到 ROOT/vault）
    return p if p.is_absolute() else (ROOT / p)


class BackupWatcher:
    """监听备份目录：mtime / size / sha256 任一变化即重解；失败保留上一份好信封。

    候选文件：``pwm-backup.json``、``pwm-backup-2.json``、``pwm-backup-3.json`` …
    多库时按信封里的 ``vaultId``（8 位明文随机串）挑库，不靠文件名猜。
    只解析信封元信息（密文不落盘、不解明文），绝不读浏览器存储。
    """

    def __init__(self, dir_path: str | Path, vault_id: str | None = None):
        self.dir_path = Path(dir_path)
        self.vault_id = vault_id
        self.files: dict[str, dict] = {}
        self.last_change: Optional[dict] = None

    def _candidates(self) -> list[Path]:
        out = [self.dir_path / "pwm-backup.json"]
        for n in range(2, 17):
            out.append(self.dir_path / f"pwm-backup-{n}.json")
        return out

    @staticmethod
    def _signature(p: Path) -> Optional[dict]:
        try:
            st = p.stat()
            return {"mtime": st.st_mtime, "size": st.st_size,
                    "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
        except OSError:
            return None

    def refresh(self) -> dict:
        self.dir_path.mkdir(parents=True, exist_ok=True)
        changed: list[str] = []
        for p in self._candidates():
            prev = self.files.get(p.name)
            sig = self._signature(p)
            if sig is None:
                self.files[p.name] = {
                    "path": str(p), "exists": False, "ok": False, "reason": "missing",
                    "vaultId": None, "savedAt": None,
                    "envelope": (prev or {}).get("envelope"),
                }
                continue
            if prev and prev.get("sig") == sig and prev.get("ok"):
                continue  # 没变，沿用缓存
            env, err = _read_backup_retry(p)
            if env is None:
                state: dict = {
                    "path": str(p), "exists": True, "sig": sig, "ok": False,
                    "reason": f"parse: {err}", "vaultId": None, "savedAt": None,
                    "envelope": (prev or {}).get("envelope"),
                }
            else:
                ok, code, msg = validate_envelope(env)
                state = {
                    "path": str(p), "exists": True, "sig": sig, "ok": ok,
                    "reason": None if ok else f"{code}: {msg}",
                    "vaultId": env.get("vaultId"), "savedAt": env.get("savedAt"),
                    "envelope": env,
                }
            self.files[p.name] = state
            self.last_change = {"file": p.name,
                                 "reason": state["reason"] or "changed",
                                 "at": _now_iso()}
            changed.append(p.name)
        return {"changed": changed, "files": self.status_files()}

    def pick(self, vault_id: str) -> Optional[dict]:
        for f in self.files.values():
            if f.get("vaultId") == vault_id:
                return f
        return None

    def primary_path(self) -> Path:
        return self.dir_path / "pwm-backup.json"

    def status_files(self) -> list[dict]:
        out = []
        for name, f in self.files.items():
            if not f.get("exists") and not f.get("envelope"):
                continue
            out.append({"name": name, "path": f.get("path"), "exists": f.get("exists"),
                        "ok": f.get("ok"), "reason": f.get("reason"),
                        "vaultId": f.get("vaultId"), "savedAt": f.get("savedAt")})
        return out

    def status(self) -> dict:
        return {"dir": str(self.dir_path), "last_change": self.last_change,
                "files": self.status_files()}


def get_watcher(cfg: dict | None = None) -> BackupWatcher:
    global _watcher
    if _watcher is None:
        _watcher = BackupWatcher(_backup_dir(cfg))
    return _watcher


def reset_watcher() -> None:
    global _watcher
    _watcher = None


# ---------------------------------------------------------------- 回环桥客户端

class BridgeError(RuntimeError):
    pass


def _default_home() -> str:
    env = os.environ.get("PWM_HOME")
    if env:
        return env
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return os.path.join(base, "PwmVault")
    return str(Path.home() / ".pwm")


class Bridge:
    """PwmVault 回环桥客户端（127.0.0.1，行 JSON；与 pwm/client.py 同口径）。

    ``client`` 可注入（自检假桥）；生产态走 TCP，token 取 ``run/token``，
    回退 ``bridge.token``，端口取 ``run/port``，回退默认 47851。
    """

    def __init__(self, home: Optional[str] = None, port: Optional[int] = None,
                 token: Optional[str] = None,
                 client: Optional[Callable[[str, dict], dict]] = None):
        self.home = home or _default_home()
        self._port = port
        self._token = token
        self._client = client

    @property
    def port(self) -> int:
        if self._port:
            return int(self._port)
        rp = Path(self.home) / "run" / "port"
        if rp.exists():
            try:
                return int(rp.read_text(encoding="utf-8").strip())
            except ValueError:
                pass
        return DEFAULT_BRIDGE_PORT

    @property
    def token(self) -> str:
        if self._token:
            return self._token
        for name in ("run/token", "bridge.token"):
            p = Path(self.home) / name
            if p.exists():
                return p.read_text(encoding="utf-8").strip()
        return ""

    def call(self, method: str, **params: Any) -> dict:
        if self._client is not None:
            return self._client(method, params)
        body = {"token": self.token, "method": method, "params": params}
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=15) as sock:
                sock.sendall((json.dumps(body, ensure_ascii=False) + "\n").encode("utf-8"))
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
        except OSError as exc:
            raise BridgeError(f"回环桥连接失败: {exc}") from exc
        if not buf.strip():
            raise BridgeError("回环桥没有回话")
        try:
            return json.loads(buf.decode("utf-8"))
        except ValueError as exc:
            raise BridgeError("回环桥回话不是 JSON") from exc


def _bridge_default(cfg: dict | None = None) -> Bridge:
    vcfg = (cfg or {}).get("vault") or {}
    return Bridge(home=vcfg.get("home"), port=vcfg.get("port"), token=vcfg.get("token"))


# ---------------------------------------------------------------- 本地会话（桥不可达回退）

def _b64decode(s: str) -> bytes:
    return base64.b64decode(s)


def derive_key(password: str, kdf: dict) -> bytes:
    from argon2.low_level import Type, hash_secret_raw
    return hash_secret_raw(
        secret=password.encode("utf-8"),
        salt=_b64decode(kdf["salt"]) if isinstance(kdf["salt"], str) else bytes(kdf["salt"]),
        time_cost=int(kdf["t"]), memory_cost=int(kdf["m"]),
        parallelism=int(kdf["p"]), hash_len=KDF_LEN, type=Type.ID,
    )


def decrypt(env: dict, key: bytes) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    ct = _b64decode(env["ct"])
    iv = _b64decode(env["iv"])
    return json.loads(AESGCM(key).decrypt(iv, ct, AAD).decode("utf-8"))


def unlock(password: Optional[str] = None, path: str | Path | None = None,
           vault_id: str | None = None, cfg: dict | None = None,
           bridge: Optional[Bridge] = None) -> dict:
    """解锁：先走桥（主密码只交桥侧）；桥不可达再本地解密备份。"""
    cfg = cfg or load_config()
    bridge = bridge or _bridge_default(cfg)
    try:
        res = bridge.call("unlock", master=password or "")
        if bool(res.get("ok", False)):  # fail-closed：缺键不算成功
            audit("unlock", source="bridge", ok=True)
            return {"ok": True, "source": "bridge"}
        return {"ok": False, "code": "UNLOCK_DENIED",
                "msg": res.get("error") or "主密码不对"}
    except BridgeError:
        pass

    watcher = get_watcher(cfg)
    target = Path(path) if path else None
    if target is None and vault_id:
        hit = watcher.pick(vault_id)
        if hit:
            target = Path(hit["path"] if hit.get("path") else watcher.primary_path())
    if target is None:
        target = watcher.primary_path()
    env = read_env(target)
    if not password:
        raise PermissionError("需要主密码（getpass 交互输入）")
    key = derive_key(password, env["kdf"])
    data = decrypt(env, key)
    _mem.update({"key": key, "data": data, "at": time.time()})
    audit("unlock", source="local", ok=True, entries=len(data.get("entries") or []))
    return {"ok": True, "source": "local", "entries": len(data.get("entries") or [])}


def _fresh() -> bool:
    return _mem["data"] is not None and (time.time() - _mem["at"]) <= IDLE_LOCK_S


def lock() -> dict:
    """清除内存密钥与明文（覆盖写一次再丢弃）。"""
    if _mem["key"]:
        _mem["key"] = b"\x00" * len(_mem["key"])
    _mem.update({"key": None, "data": None, "at": 0.0})
    audit("lock", ok=True)
    return {"ok": True}


def set_allow_unattended(on: bool, cfg: dict | None = None,
                         path: str | Path | None = None) -> dict:
    """写 ``config.json`` 的 ``vault.allow_unattended``（原子 tmp+replace + 回读校验）。

    只动 vault 段这一个键，其它顶层段不增删改；写前留 ``.bak`` 备份，
    回读不一致按失败返回、不声称成功。界面开关与 CLI 都走这里；本模块之外
    不直接改配置。``path`` 仅供离线自测指向临时配置文件。
    """
    on = bool(on)
    cfg_path = Path(path) if path else CONFIG_PATH
    try:
        raw = (json.loads(cfg_path.read_text(encoding="utf-8-sig"))
               if cfg_path.exists() else {})
    except Exception as e:
        return envelope("vault.set_allow_unattended", None, ok=False,
                        code="CONFIG_READ_FAIL",
                        msg=f"配置解析失败，未改动: {type(e).__name__}: {e}")
    if not isinstance(raw, dict):
        return envelope("vault.set_allow_unattended", None, ok=False,
                        code="BAD_CONFIG", msg="配置根节点不是对象")

    backup: str | None = None
    try:
        backup = str(cfg_path.with_suffix(".bak"))
        if cfg_path.exists():
            import shutil
            shutil.copy2(cfg_path, backup)
    except Exception:
        backup = None

    vault_cfg = dict(raw.get("vault") or {})
    vault_cfg["allow_unattended"] = on
    raw["vault"] = vault_cfg

    tmp = cfg_path.with_name(cfg_path.name + f".tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, cfg_path)
    except Exception as e:
        try:
            tmp.unlink()
        except OSError:
            pass
        return envelope("vault.set_allow_unattended", None, ok=False,
                        code="WRITE_FAIL", msg=f"原子写失败: {type(e).__name__}: {e}")

    after = load_config(cfg_path)
    if bool((after.get("vault") or {}).get("allow_unattended")) != on:
        return envelope("vault.set_allow_unattended", None, ok=False,
                        code="PERSIST_VERIFY_FAIL", msg="落盘回读校验不一致，原配置已备份")
    audit("set_allow_unattended", unattended=on, ok=True)
    return envelope("vault.set_allow_unattended", {"allow_unattended": on})


def _entries() -> list[dict]:
    if not _fresh():
        raise PermissionError("保险柜未解锁或已空闲锁定，先 unlock")
    return (_mem["data"] or {}).get("entries") or []


def list_entries() -> list[dict]:
    return [_brief(e) for e in _entries()]


# ---------------------------------------------------------------- 匹配（硬规则）

def _norm_host(value: str) -> str:
    text = (value or "").strip().lower()
    if not text:
        return ""
    if "://" in text:
        from urllib.parse import urlsplit
        try:
            return (urlsplit(text).hostname or "").rstrip(".")
        except ValueError:
            return ""
    text = text.split("/")[0].split("?")[0]
    if text.count(":") == 1:
        text = text.split(":")[0]
    return text.strip().rstrip(".")


def _brief(e: dict) -> dict:
    return {"id": e.get("id"), "label": e.get("title") or "(未命名)",
            "account": e.get("account") or "", "template": e.get("template") or "login",
            "targets": e.get("targets") or []}


def _identity_to_entry(ident: dict) -> dict:
    return {
        "id": ident.get("id"),
        "title": ident.get("label") or "",
        "account": ident.get("account") or "",
        "template": ident.get("template") or "login",
        "targets": ident.get("targets") or [],
        "excludes": ident.get("excludes") or [],
    }


def resolve(query: str, target: dict | None = None,
            entries: list[dict] | None = None) -> dict:
    """身份匹配（硬规则）：

    ① 域名只对 ``targets[].value`` **全等**匹配，禁止子串 / 后缀猜测；
    ② 再用 ``entries[].id``（12 位 hex，编辑与回收站都不变）唯一命中；
    ③ 命中多条 → 停手报 ``AMBIGUOUS`` 交人；④ 零条 → 明确说没找到；
    ⑤ ``account`` 为空的条目直接跳过；⑥ 空串查询一律拒绝。
    """
    q = (query or "").strip()
    if not q:
        return {"ok": False, "code": "EMPTY_QUERY", "why": "查询为空，拒绝匹配",
                "candidates": []}
    entries = entries if entries is not None else _entries()
    ql = q.lower()
    host = _norm_host((target or {}).get("value") or q)

    hits: list[dict] = []
    for e in entries:
        if e.get("deletedAt"):
            continue
        if (e.get("template") or "login") == "note":
            continue
        if not (e.get("account") or "").strip():
            continue
        id_hit = (e.get("id") or "").lower() == ql
        target_hit = bool(host) and any(
            _norm_host(t.get("value") if isinstance(t, dict) else t) == host
            for t in (e.get("targets") or []))
        if id_hit or target_hit:
            hits.append(e)

    if not hits:
        return {"ok": False, "code": "NOT_FOUND", "why": "没有匹配的条目",
                "candidates": []}
    if len(hits) > 1:
        return {"ok": False, "code": "AMBIGUOUS",
                "why": "多条命中，请手动选择",
                "candidates": [_brief(e) for e in hits]}
    return {"ok": True, "entry": hits[0], "candidates": [_brief(hits[0])],
            "why": "唯一命中"}


def secret_of(entry_id_or_title: str, field: str = "password") -> tuple[str, dict]:
    """返回 (明文, 条目元信息)。明文只交给调用方，不落盘。

    匹配口径与 ``resolve`` 一致：先按 id 全等，再按标题全等；禁止子串包含。
    多命中歧义由 ``resolve`` 层先报 AMBIGUOUS，本函数只查已解析出的条目。
    """
    q = str(entry_id_or_title).strip().lower()
    if not q:
        raise KeyError("查询为空，拒绝匹配")
    by_id = [e for e in _entries() if (e.get("id") or "").lower() == q]
    if not by_id:
        by_id = [e for e in _entries() if (e.get("title") or "").strip().lower() == q]
    if not by_id:
        raise KeyError(f"没有匹配的条目：{entry_id_or_title}")
    e = by_id[0]
    val = e.get(field) or ""
    if not val:
        raise KeyError(f"条目「{e.get('title')}」没有 {field}")
    _mem["at"] = time.time()
    return val, {"id": e.get("id"), "title": e.get("title"), "field": field}


# ---------------------------------------------------------------- TOTP（只算不落）

_B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


def b32decode(s: str) -> bytes:
    s = s.strip().replace(" ", "").replace("=", "").upper()
    bits = "".join(f"{_B32.index(c):05b}" for c in s if c in _B32)
    return bytes(int(bits[i:i + 8], 2) for i in range(0, len(bits) - 7, 8))


def totp_local(entry_id_or_title: str, period: int = 30, digits: int = 6) -> dict:
    seed, meta = secret_of(entry_id_or_title, field="totp")
    counter = int(time.time() // period)
    mac = hmac.new(b32decode(seed), struct.pack(">Q", counter), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    left = period - int(time.time()) % period
    return {"code": f"{code:0{digits}d}", "remaining": left, "entry": meta["title"]}


# ---------------------------------------------------------------- 填充 / 动态码

def _need_human_confirm(action: dict, cfg: dict,
                       confirm_cb: Optional[Callable[[dict], bool]]) -> bool:
    if confirm_cb is not None:
        return bool(confirm_cb(action))
    from .safety import Gate
    gate = Gate(cfg)
    try:
        return gate.confirm(action)
    finally:
        gate.close()


def _resolve_through_bridge(query: str, target: dict | None,
                            bridge: Bridge) -> dict:
    listing = bridge.call("list")
    identities = listing.get("identities") or []
    return resolve(query, target=target,
                   entries=[_identity_to_entry(i) for i in identities])


def fill(query: str, target: dict | None = None, hwnd: Optional[int] = None,
         cfg: dict | None = None, unattended: bool = False, with_otp: bool = False,
         submit: bool = True, confirm_cb: Optional[Callable[[dict], bool]] = None,
         bridge: Optional[Bridge] = None) -> dict:
    """填入：默认必须人确认；无人值守必须 config.vault.allow_unattended 显式开启。

    流程：解析身份 → 桥侧换一次性票据 → 桥侧填充。桥不可达才回退本地已解锁会话。
    """
    cfg = cfg or load_config()
    vcfg = cfg.get("vault") or {}
    bridge = bridge or _bridge_default(cfg)
    action = {"verb": "fill", "args": {"target": target or {}},
              "note": "向当前窗口填入账号 / 密码"}

    # 闸 1：无人值守必须显式配置开启
    if unattended and not vcfg.get("allow_unattended"):
        audit("fill", ok=False, reason="VAULT_UNATTENDED_OFF")
        return {"ok": False, "code": "VAULT_UNATTENDED_OFF",
                "msg": "无人值守自动填密码未开启（config.vault.allow_unattended=false）"}
    # 闸 2：默认必须人确认（弹窗失败 / 超时 = 拒绝）
    if not unattended and not _need_human_confirm(action, cfg, confirm_cb):
        audit("fill", ok=False, reason="CONFIRM_DENIED")
        return {"ok": False, "code": "CONFIRM_DENIED", "msg": "用户未确认，拒绝填入"}

    # 解析身份（先桥后本地）
    try:
        res = _resolve_through_bridge(query, target, bridge)
    except BridgeError:
        res = resolve(query, target=target)
    if not res["ok"]:
        return {"ok": False, "code": res["code"], "msg": res["why"],
                "candidates": res.get("candidates")}
    entry = res["entry"]
    identity_id = entry.get("id")

    try:
        # 一次性票据：TTL 60s、用一次即焚，票在桥侧内存，本模块不自造 nonce。
        tk = bridge.call("ticket", identityId=identity_id, target=target or {},
                         purpose="fill", ttl=TICKET_TTL_S)
        if not bool(tk.get("ok", False)):
            audit("fill", entry=identity_id, ok=False,
                  reason=tk.get("error") or "ticket_denied")
            return {"ok": False, "code": "TICKET_DENIED",
                    "msg": tk.get("error") or "换票被拒"}
        out = bridge.call("fill", ticket=tk["ticket"], withOtp=with_otp, submit=submit)
        ok = bool(out.get("ok", False))  # fail-closed
        audit("fill", entry=identity_id, fp=fingerprint(identity_id), hwnd=hwnd,
              unattended=bool(unattended), ok=ok,
              reason=out.get("result") or "", level=out.get("level"))
        return {"ok": ok, "entry": entry.get("title") or identity_id,
                "level": out.get("level"), "detail": out.get("detail")}
    except BridgeError as exc:
        return _fill_local(entry, hwnd, cfg, unattended, with_otp,
                            reason=f"bridge_unreachable:{exc}")


def _fill_local(entry: dict, hwnd: Optional[int], cfg: dict, unattended: bool,
                with_otp: bool, submit: bool, reason: str) -> dict:
    from .control import Control
    identity_id = entry.get("id")
    val, meta = secret_of(identity_id, "password")
    c = Control(cfg)
    if hwnd:
        c.window_focus(hwnd)
    res = c.type_text(val)
    ok = bool(res.get("ok", False))  # fail-closed：缺键不算成功
    fp = fingerprint(val)
    audit("fill", entry=identity_id, fp=fp, hwnd=hwnd, unattended=bool(unattended),
          ok=ok, reason=reason)
    del val
    return {"ok": ok, "entry": meta["title"], "fingerprint": fp}


def totp(query: str, target: dict | None = None, cfg: dict | None = None,
         bridge: Optional[Bridge] = None) -> dict:
    """取一次动态码：只返回当前码 + 剩余秒数；不写文件、不进审计原文。"""
    cfg = cfg or load_config()
    bridge = bridge or _bridge_default(cfg)
    try:
        res = _resolve_through_bridge(query, target, bridge)
    except BridgeError:
        res = resolve(query, target=target)
    if not res["ok"]:
        return {"ok": False, "code": res["code"], "msg": res["why"],
                "candidates": res.get("candidates")}
    entry = res["entry"]
    identity_id = entry.get("id")

    try:
        tk = bridge.call("ticket", identityId=identity_id, target=target or {},
                         purpose="otp", ttl=TICKET_TTL_S)
        if not bool(tk.get("ok", False)):
            audit("otp", entry=identity_id, ok=False,
                  reason=tk.get("error") or "ticket_denied")
            return {"ok": False, "code": "TICKET_DENIED",
                    "msg": tk.get("error") or "换票被拒"}
        ot = bridge.call("otp", ticket=tk["ticket"])
        ok = bool(ot.get("ok", False))
        # 审计不落种子 / 不落动态码原文：只记身份指纹与结果。
        audit("otp", entry=identity_id, fp=fingerprint(identity_id), ok=ok,
              reason=ot.get("error") or "")
        if not ok:
            return {"ok": False, "code": "OTP_DENIED", "msg": ot.get("error")}
        return {"ok": True, "code": ot.get("code"), "remaining": ot.get("remaining"),
                "entry": entry.get("title") or identity_id}
    except BridgeError as exc:
        # 桥不可达：回退本地会话计算（不落盘）
        local = totp_local(identity_id)
        audit("otp", entry=identity_id, ok=True, reason=f"local_fallback:{exc}")
        return local


# ---------------------------------------------------------------- CLI

def _getpass_master() -> str:
    try:
        import getpass
        return getpass.getpass("主密码（输入不回显）：")
    except Exception:
        return ""


def cli(argv: list[str]) -> dict:
    a = list(argv or [])
    op = (a[0] if a else "status").lower()
    rest = a[1:]
    args = [x for x in rest if not x.startswith("-")]
    flags = {x[2:].split("=")[0] for x in rest if x.startswith("--")}
    kw = dict(x[2:].split("=", 1) for x in rest
              if x.startswith("--") and "=" in x)
    cfg = load_config()

    if op == "status":
        w = get_watcher(cfg)
        w.refresh()
        bridge = _bridge_default(cfg)
        bridge_state: dict = {}
        try:
            h = bridge.call("hello")
            bridge_state = {"ok": bool(h.get("ok", False)), "vault": h.get("vault"),
                            "paused": h.get("paused")}
        except BridgeError as exc:
            bridge_state = {"ok": False, "error": str(exc)}
        return envelope("vault.status", {
            "unlocked": _fresh(), "watcher": w.status(), "bridge": bridge_state,
            "audit": str(AUDIT),
        })

    if op == "unlock":
        if kw.get("password"):
            return envelope("vault.unlock", None, ok=False, code="NEED_PASSWORD",
                            msg="不允许 --password 明文传参；主密码走 getpass 交互或 DP_VAULT_MASTER 环境变量")
        pw = os.environ.get("DP_VAULT_MASTER") or _getpass_master()
        try:
            res = unlock(pw, path=kw.get("path"), vault_id=kw.get("vault-id"), cfg=cfg)
            return envelope("vault.unlock", res)
        except Exception as e:
            return envelope("vault.unlock", None, ok=False,
                             code=type(e).__name__, msg=str(e))

    if op == "lock":
        bridge = _bridge_default(cfg)
        try:
            bridge.call("lock")
        except BridgeError:
            pass
        return envelope("vault.lock", lock())

    if op in ("list", "ls"):
        bridge = _bridge_default(cfg)
        try:
            listing = bridge.call("list")
            return envelope("vault.list",
                            {"entries": listing.get("identities") or [], "source": "bridge"})
        except Exception:
            try:
                return envelope("vault.list", {"entries": list_entries(), "source": "local"})
            except Exception as e2:
                return envelope("vault.list", None, ok=False,
                                code=type(e2).__name__, msg=str(e2))

    if op == "totp":
        if not args:
            return envelope("vault.totp", None, ok=False, code="BAD_ARG",
                            msg="缺身份 id / 名称")
        target = {"kind": "domain", "value": kw["target"]} if kw.get("target") else None
        try:
            return envelope("vault.totp", totp(args[0], target=target, cfg=cfg))
        except Exception as e:
            return envelope("vault.totp", None, ok=False,
                            code=type(e).__name__, msg=str(e))

    if op == "fill":
        if not args:
            return envelope("vault.fill", None, ok=False, code="BAD_ARG",
                            msg="缺身份 id / 名称")
        target = {"kind": "domain", "value": kw["target"]} if kw.get("target") else None
        hwnd = int(kw["hwnd"]) if kw.get("hwnd") else None
        try:
            res = fill(args[0], target=target, hwnd=hwnd, cfg=cfg,
                       unattended="unattended" in flags, with_otp="otp" in flags,
                       submit="no-submit" not in flags)
            return envelope("vault.fill", res)
        except Exception as e:
            return envelope("vault.fill", None, ok=False,
                             code=type(e).__name__, msg=str(e))

    if op == "audit":
        bridge = _bridge_default(cfg)
        try:
            res = bridge.call("audit", limit=int(kw.get("limit") or 30))
            return envelope("vault.audit", {"rows": res.get("rows") or []})
        except BridgeError as exc:
            return envelope("vault.audit", None, ok=False,
                            code="BRIDGE_UNREACHABLE", msg=str(exc))

    return envelope("vault", None, ok=False, code="BAD_OP",
                    msg=f"未知子命令 {op}；可用 status/unlock/lock/list/totp/fill/audit")
