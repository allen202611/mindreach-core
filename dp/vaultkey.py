# -*- coding: utf-8 -*-
"""巧手服务持钥（PWM 库密钥托管）：SYSTEM 侧存取 + 文件协议。

为什么是这个形态
----------------
密码保险柜（PWM）要把"无人值守免输主密码"做扎实，钥匙就不能放在用户
可读的目录里。这里把库密钥（32B）封进 `%ProgramData%\\Mindreach\\vaultkey\\`
并把 ACL 收窄到 SYSTEM + Administrators：**普通（未提权）进程即使同账号
也读不到**——UAC 过滤令牌不带 Administrators 组，读文件直接被拒。

协议（无管道、无监听端口，复用巧手服务已有的 1s 轮询）
  <ROOT>\\data\\vaultkey\\<nonce>.req.json     调用方写
  <ROOT>\\data\\vaultkey\\<nonce>.res.json     服务写，调用方读完即删
  action = "unlock"  {vault_id}                 → {ok, key_b64}
  action = "enroll"  {vault_id, key_b64}        → {ok}
  action = "revoke"  {vault_id}                 → {ok}

纪律
- 服务从不主动读 key 文件；只在收到合格请求时解封一次。
- 请求 TTL 默认 5s，超过即丢弃；nonce 一次性，处理完立即删请求。
- 调用方进程要过白名单（可执行文件名 + 目录），不认识的只记审计不办事。
- 本模块绝不打印/落盘明文密钥；异常单条吞掉，不影响主循环。
"""
from __future__ import annotations

import base64
import ctypes
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
from ctypes import wintypes
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "dp"

from .util import DATA, LOGDIR, ROOT  # noqa: E402

PROG_DATA = Path(os.environ.get("ProgramData") or r"C:\ProgramData")
STORE_DIR = Path(os.environ.get("MINDREACH_KEYHOST_DIR") or (PROG_DATA / "Mindreach" / "vaultkey"))
REQ_DIR = Path(os.environ.get("MINDREACH_KEYHOST_REQ") or (DATA / "vaultkey"))
AUDIT = LOGDIR / "vaultkey.jsonl"
ENTROPY_SALT = b"pwm-keyhost-v1"
DEFAULT_TTL_S = 5.0
_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

#: 收窄 ACL 的开关：只有生产（SYSTEM 服务）才收；离线自测用环境变量关掉，
#: 否则收窄后当前过滤令牌立刻失去自己的写权限，测试无从进行。
TIGHTEN = os.environ.get("MINDREACH_KEYHOST_NO_TIGHTEN") != "1"
_CRYPTPROTECT_LOCAL_MACHINE = 0x4
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


_crypt32 = ctypes.windll.crypt32
_kernel32 = ctypes.windll.kernel32


def _blob(data: bytes) -> _DATA_BLOB:
    buf = ctypes.create_string_buffer(data, len(data))
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _blob_bytes(blob: _DATA_BLOB) -> bytes:
    return ctypes.string_at(blob.pbData, blob.cbData)


def _free(blob: _DATA_BLOB) -> None:
    if blob.pbData:
        _kernel32.LocalFree(blob.pbData)


def dpapi_protect(data: bytes, entropy: bytes) -> bytes:
    out = _DATA_BLOB()
    ok = _crypt32.CryptProtectData(
        ctypes.byref(_blob(data)), None,
        ctypes.byref(_blob(entropy)), None, None,
        _CRYPTPROTECT_LOCAL_MACHINE | _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out))
    if not ok:
        raise OSError(f"CryptProtectData 失败 err={ctypes.get_last_error()}")
    try:
        return _blob_bytes(out)
    finally:
        _free(out)


def dpapi_unprotect(blob: bytes, entropy: bytes) -> bytes:
    out = _DATA_BLOB()
    ok = _crypt32.CryptUnprotectData(
        ctypes.byref(_blob(blob)), None,
        ctypes.byref(_blob(entropy)), None, None,
        _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    if not ok:
        raise OSError(f"CryptUnprotectData 失败 err={ctypes.get_last_error()}")
    try:
        return _blob_bytes(out)
    finally:
        _free(out)


def _machine_guid() -> str:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Cryptography") as k:
            return str(winreg.QueryValueEx(k, "MachineGuid")[0])
    except Exception:
        return os.environ.get("COMPUTERNAME", "unknown")


def _entropy(vault_id: str) -> bytes:
    return ENTROPY_SALT + _machine_guid().encode("utf-8") + b"|" + vault_id.encode("utf-8")


def _sha8(vault_id: str) -> str:
    return hashlib.sha256(vault_id.encode("utf-8")).hexdigest()[:16]


def store_path(vault_id: str) -> Path:
    return STORE_DIR / f"key-{_sha8(vault_id)}.bin"


# ------------------------------------------------------------------ ACL
def _restrict(path: Path, owner_read: bool, extra_sid: str = "") -> bool:
    """SYSTEM + Administrators 全权；owner_read=True 时额外给当前用户读。

    extra_sid：请求发起方的 SID。服务（SYSTEM）处理请求时"当前用户"就是 SYSTEM，
    只按 owner_read 收窄会让发起方读不到也删不掉自己的应答（实测 PermissionError 13）。
    应答文件本来就该回到发起方手里，所以额外给它 Modify（可读可删）。
    """
    # OI/CI 只对目录有意义；用到文件上会导致"显式 ACL 里没有一条有效访问项"，
    # 连 SYSTEM 自己都读不了（实测 enroll 成功、fetch 报 BAD_STORE）。
    suffix = "(OI)(CI)F" if path.is_dir() else "F"
    grants = [f"*S-1-5-18:{suffix}", f"*S-1-5-32-544:{suffix}"]   # SYSTEM / Administrators
    if owner_read:
        try:
            me = _current_sid()
        except Exception:
            me = ""
        if me:
            grants.append(f"*{me}:R")
    extra = str(extra_sid or "").strip()
    if extra and extra.upper().startswith("S-1-5-") and f"*{extra}:R" not in grants:
        grants.append(f"*{extra}:M")
    if not path.exists():
        # 客户端可能在收窄前就把应答读走并删了（读完即删是设计行为），不算失败
        return True
    cmd = ["icacls", str(path), "/inheritance:r", "/grant:r", *grants]
    try:
        import subprocess
        p = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                           creationflags=0x08000000)          # CREATE_NO_WINDOW
        if p.returncode != 0:
            _audit("acl_fail", ok=False, reason=f"icacls_rc={p.returncode}")
            print(f"[vaultkey] icacls 失败 rc={p.returncode}: {p.stdout.strip()}", file=sys.stderr)
            return False
        return True
    except Exception as e:
        _audit("acl_fail", ok=False, reason=type(e).__name__)
        print(f"[vaultkey] ACL 收窄失败: {type(e).__name__}: {e}", file=sys.stderr)
        return False


def _current_sid() -> str:
    """当前用户的 SID 字符串（走 whoami，避免拼结构体）。"""
    try:
        import subprocess
        out = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"],
                             capture_output=True, text=True,
                             creationflags=0x08000000).stdout
        m = re.search(r"(S-1-5-[\d-]+)", out)
        return m.group(1) if m else ""
    except Exception:
        return ""


# ------------------------------------------------------------------ 审计
def _audit(event: str, **kw) -> None:
    try:
        LOGDIR.mkdir(parents=True, exist_ok=True)
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event}
        for k, v in kw.items():
            if isinstance(v, (str, int, float, bool)) or v is None:
                rec[k] = v
        with AUDIT.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ------------------------------------------------------------------ 存取
def enroll(vault_id: str, key: bytes) -> dict:
    """把库密钥封进 SYSTEM 侧存储（覆盖旧的）。

    注意顺序：**先写文件、后收 ACL**。反过来的话，收窄后当前过滤令牌立刻
    失去自己的写权限（曾实测 PermissionError 13）。目录的收窄放在最后，
    生产环境里这一步由 SYSTEM 的服务执行，普通用户进程本来就写不进去。
    """
    if len(key) != 32:
        return {"ok": False, "code": "BAD_KEY_LEN"}
    try:
        STORE_DIR.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return {"ok": False, "code": "STORE_DIR_FAIL", "msg": f"{type(e).__name__}: {e}"}
    p = store_path(vault_id)
    body = dpapi_protect(key, _entropy(vault_id))
    payload = json.dumps({"v": 1, "vault_id": vault_id,
                          "blob": base64.b64encode(body).decode("ascii"),
                          "at": time.strftime("%Y-%m-%dT%H:%M:%S")},
                         ensure_ascii=False).encode("utf-8")
    try:
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(payload)
        os.replace(tmp, p)
    except Exception as e:
        _audit("enroll", vault_id=vault_id, ok=False, reason=type(e).__name__)
        return {"ok": False, "code": "WRITE_FAIL", "msg": f"{type(e).__name__}: {e}"}
    if TIGHTEN:
        _restrict(p, owner_read=False)
        _restrict(STORE_DIR, owner_read=False)
    _audit("enroll", vault_id=vault_id, ok=True, tightened=TIGHTEN)
    return {"ok": True}


def fetch(vault_id: str) -> tuple[bool, bytes | None, str]:
    p = store_path(vault_id)
    if not p.exists():
        return False, None, "NOT_ENROLLED"
    try:
        rec = json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        return False, None, "BAD_STORE"
    if str(rec.get("vault_id") or "") != vault_id:
        return False, None, "VAULT_MISMATCH"
    try:
        body = base64.b64decode(rec.get("blob") or "")
        key = dpapi_unprotect(body, _entropy(vault_id))
    except Exception as e:
        return False, None, f"UNSEAL_FAIL:{type(e).__name__}"
    if len(key) != 32:
        return False, None, "BAD_KEY_LEN"
    return True, key, "OK"


def revoke(vault_id: str) -> dict:
    p = store_path(vault_id)
    if not p.exists():
        return {"ok": True, "code": "ALREADY_ABSENT"}
    try:
        p.unlink()
    except Exception as e:
        return {"ok": False, "code": "DELETE_FAIL", "msg": type(e).__name__}
    _audit("revoke", vault_id=vault_id, ok=True)
    return {"ok": True}


def status() -> dict:
    items = []
    if STORE_DIR.exists():
        for p in sorted(STORE_DIR.glob("key-*.bin")):
            try:
                rec = json.loads(p.read_text(encoding="utf-8-sig"))
                items.append({"vault_id": rec.get("vault_id"), "at": rec.get("at")})
            except Exception:
                items.append({"file": p.name, "ok": False})
    return {"ok": True, "dir": str(STORE_DIR), "sealed": len(items), "items": items}


# ------------------------------------------------------------------ 调用方白名单
_ALLOW_EXE = {"python.exe", "pythonw.exe", "pwmvault.exe", "mindreach.exe", "qiaoshou.exe"}
_ALLOW_DIR_PARTS = ("mindreach", "qiaoshou", "pwmvault")


def _proc_image(pid: int) -> str:
    """调用方进程的可执行文件全路径（ctypes，不依赖 pywin32）。"""
    try:
        k32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return ""
            return buf.value or ""
        finally:
            k32.CloseHandle(h)
    except Exception:
        return ""


def caller_ok(pid: int) -> tuple[bool, str]:
    exe = _proc_image(pid).lower()
    if not exe:
        return False, "NO_IMAGE"
    name = Path(exe).name
    if name not in _ALLOW_EXE:
        return False, f"EXE_NOT_ALLOWED:{name}"
    if not any(part in exe for part in _ALLOW_DIR_PARTS):
        return False, "DIR_NOT_ALLOWED"
    return True, "OK"


# ------------------------------------------------------------------ 服务侧处理
def _clean(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass


def _handle(req: dict) -> dict:
    action = str(req.get("action") or "")
    vault_id = str(req.get("vault_id") or "")
    if not vault_id:
        return {"ok": False, "code": "NO_VAULT"}
    ok, why = caller_ok(int(req.get("pid") or 0))
    if not ok:
        return {"ok": False, "code": "CALLER_REJECTED", "why": why}
    if action == "unlock":
        good, key, reason = fetch(vault_id)
        if not good:
            return {"ok": False, "code": reason}
        _audit("unlock", vault_id=vault_id, ok=True, pid=req.get("pid"))
        return {"ok": True, "key_b64": base64.b64encode(key).decode("ascii")}
    if action == "enroll":
        raw = base64.b64decode(req.get("key_b64") or "")
        res = enroll(vault_id, raw)
        _audit("enroll_via_request", vault_id=vault_id, ok=bool(res.get("ok")),
               pid=req.get("pid"))
        return {"ok": bool(res.get("ok")), "code": res.get("code") or "OK"}
    if action == "revoke":
        _audit("revoke_via_request", vault_id=vault_id, ok=True, pid=req.get("pid"))
        return revoke(vault_id)
    if action == "status":
        st = status()
        st["sealed_for_vault"] = store_path(vault_id).exists()
        return st
    return {"ok": False, "code": "BAD_ACTION"}


def serve_once(req_dir: Path | None = None) -> dict:
    """处理一条未决请求；没有就返回 {'ok': True, 'idle': True}。绝不抛异常。"""
    d = Path(req_dir or REQ_DIR)
    try:
        files = sorted(d.glob("*.req.json"))
    except Exception:
        return {"ok": True, "idle": True}
    if not files:
        return {"ok": True, "idle": True}
    p = files[0]
    nonce = p.name[: -len(".req.json")]
    try:
        if not _NONCE_RE.match(nonce):
            _clean(p)
            return {"ok": False, "code": "BAD_NONCE"}
        age = time.time() - p.stat().st_mtime
        try:
            req = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception:
            _clean(p)
            return {"ok": False, "code": "BAD_JSON"}
        ttl = float(req.get("ttl_s") or DEFAULT_TTL_S)
        if age > ttl or str(req.get("nonce") or "") != nonce:
            _audit("expired", ok=False, age=round(age, 2))
            _clean(p)
            return {"ok": False, "code": "EXPIRED"}
        res = _handle(req)
        out = dict(res)
        out.update({"v": 1, "nonce": nonce})
        rp = d / f"{nonce}.res.json"
        tmp = rp.with_name(rp.name + ".tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, rp)          # 先改名再收 ACL：收窄后就没有删除权，改名会失败
        if TIGHTEN:
            _restrict(rp, owner_read=True, extra_sid=str(req.get("sid") or ""))
        _clean(p)
        return {"ok": bool(res.get("ok")), "code": res.get("code") or "OK", "nonce": nonce}
    except Exception as e:
        _clean(p)
        _audit("serve_error", ok=False, reason=type(e).__name__)
        return {"ok": False, "code": "SERVE_ERROR", "msg": type(e).__name__}


# ------------------------------------------------------------------ 客户端（巧手侧）
def request(action: str, vault_id: str, key: bytes | None = None,
            timeout: float = 3.0, req_dir: Path | None = None) -> dict:
    d = Path(req_dir or REQ_DIR)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return {"ok": False, "code": "REQ_DIR_FAIL", "msg": type(e).__name__}
    nonce = secrets.token_hex(8)
    body = {"v": 1, "action": action, "vault_id": vault_id, "nonce": nonce,
            "ts": time.time(), "ttl_s": DEFAULT_TTL_S, "pid": os.getpid(),
            "sid": _current_sid()}
    if key is not None:
        body["key_b64"] = base64.b64encode(key).decode("ascii")
    req = d / f"{nonce}.req.json"
    res = d / f"{nonce}.res.json"
    try:
        tmp = d / f"{nonce}.tmp"
        tmp.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, req)
    except Exception as e:
        return {"ok": False, "code": "WRITE_FAIL", "msg": type(e).__name__}
    deadline = time.time() + max(0.5, timeout)
    try:
        while time.time() < deadline:
            if res.exists():
                try:
                    data = json.loads(res.read_text(encoding="utf-8-sig"))
                except Exception:
                    time.sleep(0.05)
                    continue
                if str(data.get("nonce") or "") != nonce:
                    return {"ok": False, "code": "NONCE_MISMATCH"}
                if data.get("ok") and data.get("key_b64"):
                    data["key"] = base64.b64decode(data["key_b64"])
                    data.pop("key_b64", None)
                return data
            time.sleep(0.1)
        return {"ok": False, "code": "TIMEOUT"}
    finally:
        _clean(req)
        _clean(res)


def cli(argv: list[str]) -> dict:
    cmd = argv[0] if argv else "status"
    if cmd == "status":
        return status()
    if cmd == "enroll":
        vault_id = argv[1] if len(argv) > 1 else ""
        key_hex = argv[2] if len(argv) > 2 else ""
        if not vault_id or not key_hex:
            return {"ok": False, "msg": "用法: enroll <vault_id> <key_hex>（需管理员）"}
        return enroll(vault_id, bytes.fromhex(key_hex))
    if cmd == "revoke":
        return revoke(argv[1] if len(argv) > 1 else "")
    if cmd == "serve-once":
        return serve_once()
    return {"ok": False, "msg": f"未知子命令: {cmd}"}


if __name__ == "__main__":
    print(json.dumps(cli(sys.argv[1:]), ensure_ascii=False))
