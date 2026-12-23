"""作业通道：不弹 UAC，由 Qiaoshou 的 SYSTEM 服务代执行。

为什么需要它
------------
UAC 弹框挂在 Winlogon 安全桌面上，普通进程（包括 agent 自己的窗口自动化）
进不去，只能等人点。Qiaoshou 的意图匹配又要求「弹框出现时目标进程已在进程表里」，
而 Windows 恰恰是**批准之后才创建目标进程**——所以按进程匹配意图在结构上就永远
匹配不上，结局只能是 NO_MATCH → 兜底 ESC。这条路（写意图 + 等人以外的自动放行）
实际上是不通的。

作业通道换了个方向：不让 UAC 出现。调用方把「要跑什么」写成一份带 HMAC 的作业
投进队列，SYSTEM 服务拉起 helper 直接执行，把 stdout/stderr/退出码写回结果文件。
没有弹框、没有安全桌面、没有人在不在的问题。

安全边界（务必看清）
--------------------
* 只有**显式武装**的时间窗内作业才会被执行（`arm --ttl`，默认 10 分钟，最长 1 小时）。
* 作业必须带 HMAC（密钥 ACL 收到「当前用户 + SYSTEM」），伪造不了。
* exe 必须与提交时登记的 sha256 一致（改过的二进制不会被执行）。
* 每次执行都进哈希链审计，可 `verify`。
* 作业以 **SYSTEM** 身份执行：等价于「拿到管理员」。所以这个通道武装期间，
  任何能以当前用户身份读到密钥的程序都能绕过 UAC 提权。它的定位不是"更安全的
  UAC"，而是"有人授权时，把授权点从安全桌面挪到别处（手机签名 / 显式武装）"。
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from .util import ROOT, envelope, load_config
from . import elevate

JOBS_DIR = ROOT / "data" / "jobs"
QUEUE_DIR = JOBS_DIR / "queue"
DONE_DIR = JOBS_DIR / "done"
ARM_PATH = JOBS_DIR / "armed.json"
AUDIT_PATH = JOBS_DIR / "audit.jsonl"

MAX_TTL_S = 3600
DEFAULT_ARM_S = 600
DEFAULT_JOB_TTL_S = 300
RUN_TIMEOUT_S = 300
MAX_OUTPUT = 64 * 1024

# 允许被投进队列的可执行文件（basename，小写）。要加就改这里，不提供"任意命令行"。
# 红队 P1-1：解释器 / 安装器 / 绕过工具一律移出白名单——持钥期内这些东西等价于
# SYSTEM 任意命令。jobs 通道只保留只读诊断类小工具，参数形态由 _check_args 约束。
ALLOW_BASENAMES = {
    "whoami.exe", "hostname.exe", "ipconfig.exe", "systeminfo.exe", "tasklist.exe",
}

# 只读工具可接受的目录前缀（全路径精确到 System32 / SysWOW64，不接受 Program Files 下任意 exe）
_ALLOWED_EXE_PREFIXES = (
    os.path.normcase(r"C:\Windows\System32"),
    os.path.normcase(r"C:\Windows\SysWOW64"),
)

# 拼接 / 转义特征：出现在任一参数里即拒（防 cmd / PowerShell 行内逃逸）
_FORBIDDEN_ARG_CHARS = set('&|>;<>`"\'')
# 解释器逃逸标志位（独立成词即拒）
_INTERPRETER_FLAGS = {"/c", "-c", "/k", "-k", "/r", "-r"}

# 身份留证取不到时的占位（fail-closed：高权动作在调用方身份 UNKNOWN 时拒跑）
UNKNOWN = "UNKNOWN"


def _ensure() -> None:
    for d in (JOBS_DIR, QUEUE_DIR, DONE_DIR):
        d.mkdir(parents=True, exist_ok=True)


def _err(msg: str) -> None:
    try:
        if sys.stderr is not None:
            sys.stderr.write(msg)
    except Exception:
        pass


# ---------------------------------------------------------------- 身份留证
def _capture_identity(channel: str) -> dict:
    """记录调用/执行方身份：pid / SID / 父进程 pid+exe / 自身二进制路径。

    取不到的字段标 UNKNOWN，不抛异常；高权动作（jobs 代跑）在 SID 为 UNKNOWN 时
    fail-closed 拒跑。SID 直接读进程令牌，不解析 whoami 文本，也不读可伪造的
    USERNAME 环境变量。
    """
    import ctypes
    from ctypes import wintypes

    ident: dict = {"channel": str(channel or "local-cli"), "pid": os.getpid(),
                   "sid": UNKNOWN, "ppid": 0, "ppid_exe": UNKNOWN, "exe": UNKNOWN}
    try:
        k32 = ctypes.windll.kernel32
        adv = ctypes.windll.advapi32

        # 自身令牌 SID
        tok = wintypes.HANDLE()
        if adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(tok)):
            try:
                sz = wintypes.DWORD(0)
                adv.GetTokenInformation(tok, 1, None, 0, ctypes.byref(sz))
                buf = (ctypes.c_byte * max(sz.value, 1))()
                if adv.GetTokenInformation(tok, 1, buf, sz.value, ctypes.byref(sz)):
                    class _TU(ctypes.Structure):
                        _fields_ = [("UserSid", ctypes.c_void_p)]
                    tu = ctypes.cast(buf, ctypes.POINTER(_TU)).contents
                    sstr = wintypes.LPWSTR()
                    if adv.ConvertSidToStringSidW(tu.UserSid, ctypes.byref(sstr)):
                        ident["sid"] = sstr.value or UNKNOWN
            finally:
                k32.CloseHandle(tok)

        # 自身二进制路径
        size = wintypes.DWORD(260)
        buf = ctypes.create_unicode_buffer(260)
        if k32.QueryFullProcessImageNameW(k32.GetCurrentProcess(), 0,
                                         buf, ctypes.byref(size)):
            ident["exe"] = buf.value or UNKNOWN

        # 父进程 pid（NtQueryInformationProcess / ProcessBasicInformation）
        class _PBI(ctypes.Structure):
            _fields_ = [("Reserved1", ctypes.c_void_p),
                        ("PebBaseAddress", ctypes.c_void_p),
                        ("Reserved2", ctypes.c_void_p * 2),
                        ("UniqueProcessId", ctypes.c_void_p),
                        ("InheritedFromUniqueProcessId", ctypes.c_void_p)]
        pbi = _PBI()
        ntdll = ctypes.windll.ntdll
        if ntdll.NtQueryInformationProcess(k32.GetCurrentProcess(), 0,
                                           ctypes.byref(pbi), ctypes.sizeof(pbi),
                                           None) == 0:
            ppid = int(pbi.InheritedFromUniqueProcessId or 0)
            ident["ppid"] = ppid
            if ppid:
                ph = k32.OpenProcess(0x1000, False, ppid)
                if ph:
                    try:
                        psize = wintypes.DWORD(260)
                        pbuf = ctypes.create_unicode_buffer(260)
                        if k32.QueryFullProcessImageNameW(ph, 0, pbuf,
                                                          ctypes.byref(psize)):
                            ident["ppid_exe"] = pbuf.value or UNKNOWN
                    finally:
                        k32.CloseHandle(ph)
    except Exception:
        # 取不到保持 UNKNOWN，不抛；由调用方按 fail-closed 处理
        pass
    return ident


def _check_args(args: list[str]) -> str | None:
    """参数形态约束：拒绝拼接特征 / 空串 / 解释器逃逸标志位。返回 None 表示通过。"""
    for a in args or []:
        s = str(a)
        if not s.strip():
            return "EMPTY_ARG"
        if any(ch in _FORBIDDEN_ARG_CHARS for ch in s):
            return "FORBIDDEN_ARG_CHAR"
        if s.strip().lower() in _INTERPRETER_FLAGS:
            return "INTERPRETER_FLAG"
    return None


def _check_exe(exe: str) -> str | None:
    """全路径 + basename 白名单双重约束。返回 None 表示通过。"""
    p = Path(str(exe))
    if p.name.lower() not in ALLOW_BASENAMES:
        return "EXE_NOT_ALLOWED"
    norm = os.path.normcase(str(p))
    if not any(norm.startswith(pre) for pre in _ALLOWED_EXE_PREFIXES):
        return "EXE_PATH_NOT_ALLOWED"
    return None


# ---------------------------------------------------------------- 武装窗口
def arm(ttl_s: int = DEFAULT_ARM_S, by: str = "") -> dict:
    _ensure()
    ttl_s = max(30, min(int(ttl_s), MAX_TTL_S))
    payload = {"until": round(time.time() + ttl_s, 3), "armed_at": round(time.time(), 3),
               "ttl_s": ttl_s, "by": by or os.environ.get("USERNAME", "")}
    tmp = ARM_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, ARM_PATH)
    _audit("arm", "ARMED", {"ttl_s": ttl_s, "until": payload["until"]})
    return {"ok": True, **payload}


def disarm(reason: str = "manual") -> dict:
    _ensure()
    had = ARM_PATH.exists()
    try:
        if had:
            ARM_PATH.unlink()
    except Exception:
        pass
    _audit("disarm", "DISARMED", {"reason": reason, "had": had})
    return {"ok": True, "was_armed": had, "reason": reason}


def armed_state(cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    forced = bool((cfg.get("jobs") or {}).get("enabled") is True)
    until, armed_at = 0.0, 0.0
    if ARM_PATH.exists():
        try:
            d = json.loads(ARM_PATH.read_text(encoding="utf-8-sig"))
            until = float(d.get("until") or 0)
            armed_at = float(d.get("armed_at") or 0)
        except Exception:
            pass
    now = time.time()
    return {"armed": bool(forced or until > now), "forced": forced,
            "until": until, "armed_at": armed_at,
            "left_s": round(max(0.0, until - now), 1)}


# ---------------------------------------------------------------- 审计链
def _last_hash() -> str:
    if not AUDIT_PATH.exists():
        return "0" * 64
    try:
        last = ""
        with AUDIT_PATH.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    last = line
        if not last:
            return "0" * 64
        return str(json.loads(last).get("hash") or "0" * 64)
    except Exception:
        return "0" * 64


def _audit(kind: str, code: str, body: dict) -> dict:
    _ensure()
    rec = {"ts": round(time.time(), 3), "kind": kind, "code": code,
           "prev_hash": _last_hash(), **body}
    rec["hash"] = elevate._sha256_bytes(elevate._canon(rec).encode("utf-8"))
    try:
        with AUDIT_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    except Exception as e:
        _err(f"[jobs] 审计写入失败: {e}\n")
    return rec


def tail_audit(n: int = 10) -> list[dict]:
    if not AUDIT_PATH.exists():
        return []
    try:
        lines = [ln for ln in AUDIT_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except Exception:
        return []
    out = []
    for ln in lines[-max(1, n):]:
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


def verify_audit() -> dict:
    if not AUDIT_PATH.exists():
        return {"ok": True, "count": 0, "msg": "无审计记录"}
    prev = "0" * 64
    count = 0
    try:
        for ln in AUDIT_PATH.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            rec = json.loads(ln)
            h = rec.pop("hash", "")
            if rec.get("prev_hash") != prev:
                return {"ok": False, "count": count, "broken_at": count + 1,
                        "reason": "prev_hash 断链"}
            expect = elevate._sha256_bytes(elevate._canon(rec).encode("utf-8"))
            if not elevate.hmac.compare_digest(expect, str(h)):
                return {"ok": False, "count": count, "broken_at": count + 1,
                        "reason": "hash 不符"}
            prev = h
            count += 1
    except Exception as e:
        return {"ok": False, "count": count, "reason": f"{type(e).__name__}: {e}"}
    return {"ok": True, "count": count}


# ---------------------------------------------------------------- 提交
def submit(exe: str, args: list[str] | None = None, cwd: str | None = None,
           ttl_s: int = DEFAULT_JOB_TTL_S, note: str = "", session: str = "user",
           kick: bool = True) -> dict:
    """把一条作业投进队列。返回 {"ok":True,"job":{...}}；失败给错误码。"""
    try:
        _ensure()
        st = armed_state()
        if not st["armed"]:
            return envelope("jobs.submit", ok=False, code="NOT_ARMED",
                            msg="作业通道未武装：先 `jobs arm --ttl 600`")
        exe_p = Path(str(exe)).resolve()
        if not exe_p.exists():
            return envelope("jobs.submit", ok=False, code="EXE_NOT_FOUND",
                            msg=f"目标不存在: {exe_p}")
        bad_exe = _check_exe(exe_p)
        if bad_exe:
            return envelope("jobs.submit", ok=False, code=bad_exe,
                            msg=f"{exe_p.name} 不在受限白名单（只读诊断小工具，全路径受限）")
        bad_args = _check_args(args)
        if bad_args:
            return envelope("jobs.submit", ok=False, code=bad_args,
                            msg="参数形态非法：含拼接特征 / 解释器标志位 / 空串")
        job_id = secrets.token_hex(8)
        ident = _capture_identity("local-cli")
        payload = {
            "job_id": job_id,
            "nonce": secrets.token_hex(16),
            "ts": round(time.time(), 6),
            "exe": str(exe_p),
            "exe_sha256": elevate._sha256_bytes(exe_p.read_bytes()),
            "args": [str(a) for a in (args or [])],
            "cwd": str(Path(cwd).resolve()) if cwd else "",
            "ttl_s": max(10, min(int(ttl_s), MAX_TTL_S)),
            "actor": os.environ.get("USERNAME", ""),
            "identity": ident,
            "note": str(note)[:200],
            "session": "user" if session == "user" else "service",
        }
        payload["hmac"] = elevate._sign(payload)
        path = QUEUE_DIR / f"{job_id}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        _audit("submit", "QUEUED", {"job_id": job_id, "exe": payload["exe"],
                                    "args": payload["args"], "actor": payload["actor"],
                                    "identity": ident, "note": payload["note"]})
        kicked = False
        if kick:
            kicked = kick_service()
        return {"ok": True, "job": {k: v for k, v in payload.items() if k != "hmac"},
                "kicked": kicked}
    except Exception as e:
        return envelope("jobs.submit", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


def kick_service() -> bool:
    """写一份 mode=jobs 的请求，让服务的 1s 轮询投放一个 helper 来跑队列。

    不改服务本体、不用重启服务：helper 每次都是新起的 pythonw，从磁盘读最新代码。
    """
    try:
        payload = {
            "mode": "jobs",
            "nonce": secrets.token_hex(16),
            "ts": round(time.time(), 6),
            "ttl_s": 120,
            "exe": "(jobs)",   # 兼容字段：主循环要求 exe 存在
            "reason": "drain-job-queue",
        }
        payload["hmac"] = elevate._sign(payload)
        elevate._ensure_dir()
        tmp = elevate.REQ_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, elevate.REQ_PATH)
        return True
    except Exception as e:
        _err(f"[jobs] kick 失败: {e}\n")
        return False


# ---------------------------------------------------------------- 执行（helper 内调用）
def _verify_job(job: dict) -> tuple[bool, str]:
    if not isinstance(job, dict) or not job.get("hmac"):
        return False, "BAD_PAYLOAD"
    body = {k: v for k, v in job.items() if k != "hmac"}
    if not elevate.hmac.compare_digest(elevate._sign(body), str(job["hmac"])):
        return False, "BAD_HMAC"
    now = time.time()
    ts = float(job.get("ts") or 0)
    ttl = float(job.get("ttl_s") or 0)
    # 时效：上界 TTL + 5s 时钟偏差上界（未来时间戳同样拒）
    if now - ts > ttl or ts - now > 5:
        return False, "EXPIRED"
    nonce = str(job.get("nonce") or "")
    # 防重放：TTL 内同一 nonce 第二次投递直接 REPLAYED
    if nonce and elevate._nonce_used(nonce):
        return False, "REPLAYED"
    exe = str(job.get("exe") or "")
    # TOCTOU 复核：执行前重算当前二进制哈希，与提交时登记值比对
    try:
        current = Path(exe).read_bytes()
        if elevate._sha256_bytes(current) != str(job.get("exe_sha256")):
            return False, "EXE_CHANGED"
    except Exception:
        return False, "EXE_MISSING"
    if _check_exe(exe):
        return False, "EXE_NOT_ALLOWED"
    if _check_args(job.get("args") or []):
        return False, "BAD_ARGS"
    st = armed_state()
    if not st["armed"]:
        return False, "NOT_ARMED"
    if st["until"] and ts > st["until"] + 5:
        return False, "SUBMITTED_AFTER_DISARM"
    return True, "OK"


def _run_one(job: dict) -> dict:
    ok, code = _verify_job(job)
    job_id = str(job.get("job_id") or "")
    nonce = str(job.get("nonce") or "")
    if not ok:
        # 拒绝路径也消费 nonce（P1-4）：TTL 内重放直接 REPLAYED，不重复触发
        if nonce:
            try:
                elevate._mark_used(nonce)
            except Exception:
                pass
        res = {"job_id": job_id, "ok": False, "code": code,
               "ts": round(time.time(), 3), "exe": job.get("exe"), "args": job.get("args")}
        _write_result(job_id, res)
        _audit("run", "DENY", {"job_id": job_id, "reason": code, "exe": job.get("exe"),
                                "identity": job.get("identity")})
        return res

    # 高权动作 fail-closed：执行方身份 SID 取不到（UNKNOWN）则拒跑
    observed = _capture_identity("service")
    if observed["sid"] == UNKNOWN:
        if nonce:
            try:
                elevate._mark_used(nonce)
            except Exception:
                pass
        res = {"job_id": job_id, "ok": False, "code": "IDENTITY_UNKNOWN",
               "ts": round(time.time(), 3), "exe": job.get("exe"), "args": job.get("args")}
        _write_result(job_id, res)
        _audit("run", "DENY", {"job_id": job_id, "reason": "IDENTITY_UNKNOWN",
                                "exe": job.get("exe"), "identity": observed})
        return res

    argv = [str(job["exe"])] + [str(a) for a in (job.get("args") or [])]
    cwd = str(job.get("cwd") or "") or str(Path(job["exe"]).parent)
    t0 = time.time()
    try:
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=RUN_TIMEOUT_S,
                              creationflags=0x08000000)  # CREATE_NO_WINDOW
        out = (proc.stdout or b"")[:MAX_OUTPUT].decode("mbcs", errors="replace")
        err = (proc.stderr or b"")[:MAX_OUTPUT].decode("mbcs", errors="replace")
        rc = proc.returncode
        timed_out = False
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"")[:MAX_OUTPUT].decode("mbcs", errors="replace") if e.stdout else ""
        err = (e.stderr or b"")[:MAX_OUTPUT].decode("mbcs", errors="replace") if e.stderr else ""
        rc = -1
        timed_out = True
    except Exception as e:
        out, err, rc, timed_out = "", f"{type(e).__name__}: {e}", -2, False

    whoami_out = ""
    try:
        w = subprocess.run(["whoami", "/groups"], capture_output=True, timeout=15,
                           creationflags=0x08000000)
        whoami_out = (w.stdout or b"").decode("mbcs", errors="replace")
    except Exception:
        pass
    elevated = "S-1-16-16384" in whoami_out or "High Mandatory Level" in whoami_out or \
               "System Mandatory Level" in whoami_out

    res = {"job_id": job_id, "ok": rc == 0, "code": "OK" if rc == 0 else "NONZERO",
           "rc": rc, "timed_out": timed_out, "ts": round(time.time(), 3),
           "elapsed_ms": int((time.time() - t0) * 1000), "exe": job["exe"],
           "args": job.get("args"), "cwd": cwd, "elevated": elevated,
           "identity": observed,
           "stdout": out, "stderr": err, "session": job.get("session")}
    _write_result(job_id, res)
    _audit("run", "EXECUTED" if rc == 0 else "FAILED",
           {"job_id": job_id, "exe": job["exe"], "args": job.get("args"),
            "rc": rc, "elevated": elevated, "elapsed_ms": res["elapsed_ms"],
            "identity": observed, "note": job.get("note")})
    # 成功/失败均消费 nonce：作业不允许重复触发（副作用动作需上层标幂等）
    if nonce:
        try:
            elevate._mark_used(nonce)
        except Exception:
            pass
    return res


def _write_result(job_id: str, res: dict) -> None:
    try:
        _ensure()
        p = DONE_DIR / f"{job_id}.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except Exception as e:
        _err(f"[jobs] 结果写入失败: {e}\n")


def drain(max_jobs: int = 8) -> dict:
    """helper 入口：把队列里能跑的都跑掉。"""
    _ensure()
    st = armed_state()
    if not st["armed"]:
        return {"ok": True, "code": "NOT_ARMED", "ran": 0}
    ran = []
    files = sorted(QUEUE_DIR.glob("*.json"))[:max_jobs]
    for f in files:
        try:
            job = json.loads(f.read_text(encoding="utf-8-sig"))
        except Exception:
            try:
                f.unlink()
            except Exception:
                pass
            continue
        try:
            ran.append(_run_one(job))
        except Exception as e:
            _audit("run", "ERROR", {"job_id": job.get("job_id"),
                                    "err": f"{type(e).__name__}: {e}"})
        finally:
            try:
                f.unlink()
            except Exception:
                pass
    return {"ok": True, "code": "DRAINED", "ran": len(ran),
            "jobs": [{"job_id": r.get("job_id"), "code": r.get("code"),
                      "rc": r.get("rc"), "elevated": r.get("elevated")} for r in ran]}


# ---------------------------------------------------------------- 查询
def result(job_id: str, wait_s: float = 0.0) -> dict | None:
    p = DONE_DIR / f"{job_id}.json"
    end = time.time() + max(0.0, wait_s)
    while True:
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8-sig"))
            except Exception:
                return None
        if time.time() >= end:
            return None
        time.sleep(0.3)


def status() -> dict:
    _ensure()
    q = len(list(QUEUE_DIR.glob("*.json")))
    d = len(list(DONE_DIR.glob("*.json")))
    return {"job": "jobs", "armed": armed_state(), "queued": q, "done": d,
            "allow": sorted(ALLOW_BASENAMES), "audit": verify_audit()}


# ---------------------------------------------------------------- CLI
def cli(argv: list[str]) -> dict:
    import argparse
    p = argparse.ArgumentParser(prog="dp jobs", add_help=True)
    p.add_argument("action", choices=["status", "arm", "disarm", "submit",
                                      "result", "audit", "verify", "drain"])
    p.add_argument("--ttl", type=int, default=None)
    p.add_argument("--exe", default="")
    p.add_argument("--args", nargs="*", default=[])
    p.add_argument("--cwd", default="")
    p.add_argument("--note", default="")
    p.add_argument("--id", default="")
    p.add_argument("--wait", type=float, default=0.0)
    p.add_argument("--n", type=int, default=10)
    try:
        a = p.parse_args(argv)
    except SystemExit:
        return envelope("jobs", ok=False, code="BAD_ARGS")
    if a.action == "status":
        return envelope("jobs.status", status())
    if a.action == "arm":
        return envelope("jobs.arm", arm(a.ttl or DEFAULT_ARM_S, note_actor(a.note)))
    if a.action == "disarm":
        return envelope("jobs.disarm", disarm(a.note or "manual"))
    if a.action == "submit":
        if not a.exe:
            return envelope("jobs.submit", ok=False, code="EXE_REQUIRED")
        r = submit(a.exe, a.args, a.cwd or None, a.ttl or DEFAULT_JOB_TTL_S, a.note)
        if r.get("ok") and a.wait:
            r["result"] = result(r["job"]["job_id"], a.wait)
        return envelope("jobs.submit", r, ok=bool(r.get("ok")))
    if a.action == "result":
        got = result(a.id, a.wait)
        return envelope("jobs.result", got or {"job_id": a.id, "pending": True})
    if a.action == "audit":
        return envelope("jobs.audit", {"records": tail_audit(a.n)})
    if a.action == "verify":
        v = verify_audit()
        return envelope("jobs.verify", v, ok=bool(v.get("ok")))
    if a.action == "drain":
        return envelope("jobs.drain", drain())
    return envelope("jobs", ok=False, code="BAD_OP")


def note_actor(note: str) -> str:
    return (note or os.environ.get("USERNAME", ""))[:60]
