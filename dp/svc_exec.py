# -*- coding: utf-8 -*-
"""服务代跑（svc_exec）：管理员动作统一由 QiaoshouSvc（LocalSystem）代跑。

边界与纪律
----------
* 路由只查 ``ACTION_TABLE``，禁止临时判断：表里标 ``svc`` 的动作必须由服务执行；
  标 ``session`` 的动作必须留在用户会话；未知动作默认 ``session`` 并记
  ``unknown_action`` 审计。
* 客户端只发 RPC（带 HMAC 的请求文件通道），**禁止**在客户端
  ``Start-Process -Verb RunAs`` 提权。
* 服务端校验：HMAC 正确 + ts 在 ttl 内 + 动作在表内且分类为 svc + 携带有效
  ``X-DP-Token``（与 ``logs\\serve_token.txt`` 一致）；任一不符即拒绝并审计
  ``svc_exec`` 拒绝原因。
* 审计：每个代跑动作写 ``logs\\svc_exec.jsonl``（ts/action/args_digest/elapsed_ms/
  rc/result/refused_reason），并向 ``logs\\ladder.jsonl`` 追加兼容行
  （phase="svc_exec"）。

复用现有基础设施：HMAC 密钥/规范化/哈希复用 ``dp.elevate``；请求文件通道复用
``elevate.REQ_PATH``；服务侧由 ``service_host`` 的 helper 分支调用
``run_pending()``，不重启服务、不改动既有 mode。
"""
from __future__ import annotations

import ctypes
import csv
import io
import json
import os
import secrets
import subprocess
import time
from ctypes import wintypes
from pathlib import Path

from .util import ROOT, LOGDIR, envelope, now_iso, load_config
from . import elevate

# ------------------------------------------------------------------ 路径
DATA_DIR = ROOT / "data" / "svc_exec"
RESULT_DIR = DATA_DIR / "results"
AUDIT_PATH = LOGDIR / "svc_exec.jsonl"
LADDER_PATH = LOGDIR / "ladder.jsonl"
TOKEN_PATH = LOGDIR / "serve_token.txt"

RUN_TIMEOUT_S = 60
MAX_OUTPUT = 32 * 1024
CREATE_NO_WINDOW = 0x08000000

# 拒绝码
REF_MISSING_TOKEN = "MISSING_TOKEN"
REF_BAD_TOKEN = "BAD_TOKEN"
REF_BAD_HMAC = "BAD_HMAC"
REF_EXPIRED = "EXPIRED"
REF_UNKNOWN_ACTION = "UNKNOWN_ACTION"
REF_NOT_SVC = "NOT_SVC"
REF_ARGS_DIGEST = "ARGS_DIGEST_MISMATCH"
REF_REPLAYED = "REPLAYED"
REF_BAD_NONCE = "BAD_NONCE"
REF_IDENTITY_UNKNOWN = "IDENTITY_UNKNOWN"

# system_spawn 精确 basename 白名单（只读诊断小工具）。
# 解释器 / 安装器 / 绕过工具一律拒：cmd / powershell / pwsh / reg / regsvr32 /
# rundll32 / mshta / wmic / net / net1 / icacls / takeown / schtasks / msiexec / sc。
_SPAWN_ALLOW_BASENAMES = {
    "whoami.exe", "hostname.exe", "ipconfig.exe", "systeminfo.exe", "tasklist.exe",
}
_SPAWN_DENY_BASENAMES = {
    "cmd.exe", "powershell.exe", "pwsh.exe", "reg.exe", "regsvr32.exe",
    "rundll32.exe", "mshta.exe", "wmic.exe", "net.exe", "net1.exe",
    "icacls.exe", "takeown.exe", "schtasks.exe", "msiexec.exe", "sc.exe",
}
# 命令行拼接 / 转义特征
_FORBIDDEN_ARG_CHARS = set('&|>;<>`"\'')

UNKNOWN = "UNKNOWN"

# ------------------------------------------------------------------ 动作分类表
# channel:
#   svc     必须由 LocalSystem 服务执行（HKLM / Program Files / 服务控制 / 防火墙 /
#           计划任务 SYSTEM 级 / 运行库安装）
#   session 必须留在用户会话（窗口自动化 / UIA / 截图 / 剪贴板 / 用户目录 / planner）
# builder: 仅 svc 动作需要；把 args 白名单化成 argv。
ACTION_TABLE: dict[str, dict] = {
    # ---- svc：服务控制（sc）----
    "svc_create":     {"channel": "svc", "desc": "创建 Windows 服务（sc create）", "builder": "_b_svc_create"},
    "svc_delete":     {"channel": "svc", "desc": "删除 Windows 服务（sc delete）", "builder": "_b_svc_delete"},
    "svc_config":     {"channel": "svc", "desc": "修改服务配置（sc config）", "builder": "_b_svc_config"},
    "svc_sdset":      {"channel": "svc", "desc": "设置服务安全描述符（sc sdset）", "builder": "_b_sdset"},
    "svc_start":      {"channel": "svc", "desc": "启动服务（sc start）", "builder": "_b_svc_start"},
    "svc_stop":       {"channel": "svc", "desc": "停止服务（sc stop）", "builder": "_b_svc_stop"},
    # ---- svc：HKLM 注册表写入 ----
    "reg_hklm_write": {"channel": "svc", "desc": "写 HKLM 注册表项（reg add）", "builder": "_b_reg_hklm"},
    "reg_hklm_delete": {"channel": "svc", "desc": "删除 HKLM 注册表值（reg delete，用于原本不存在的还原）", "builder": "_b_reg_delete"},
    "system_spawn":   {"channel": "svc", "desc": "SYSTEM 身份后台启动本机已有的小 exe（Popen，不等待退出）", "builder": None},
    "system_kill":    {"channel": "svc", "desc": "SYSTEM 身份结束指定 PID（仅数字 PID，回收测试 spawn）", "builder": "_b_system_kill"},
    # ---- svc：Program Files 写入 ----
    "pf_write":       {"channel": "svc", "desc": "向 Program Files 写入文件（服务进程内复制，不起 shell）", "builder": None},
    # ---- svc：防火墙规则（SYSTEM 级）----
    "firewall_rule":  {"channel": "svc", "desc": "增删防火墙规则（netsh advfirewall）", "builder": "_b_firewall"},
    # ---- svc：计划任务（SYSTEM 级）----
    "sched_task":     {"channel": "svc", "desc": "创建 SYSTEM 级计划任务（schtasks）", "builder": "_b_sched"},
    # ---- svc：运行库安装 ----
    "runtime_install": {"channel": "svc", "desc": "静默安装运行库（msiexec /i /qn）", "builder": "_b_runtime"},

    # ---- session：必须留在用户会话，禁止走服务代跑 ----
    "window_automation": {"channel": "session", "desc": "窗口自动化（点击/输入/按键）", "builder": None},
    "uia":               {"channel": "session", "desc": "UIA 元素树读取与语义操作", "builder": None},
    "screenshot":        {"channel": "session", "desc": "截图（当前会话桌面）", "builder": None},
    "clipboard":         {"channel": "session", "desc": "剪贴板读写", "builder": None},
    "user_dir_write":    {"channel": "session", "desc": "用户目录写入（%USERPROFILE%）", "builder": None},
    "planner_task":      {"channel": "session", "desc": "planner 规划任务（会话内执行）", "builder": None},
}

SVC_ACTIONS = sorted(a for a, v in ACTION_TABLE.items() if v["channel"] == "svc")
SESSION_ACTIONS = sorted(a for a, v in ACTION_TABLE.items() if v["channel"] == "session")


# ------------------------------------------------------------------ 基础工具
def _ensure() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RESULT_DIR.mkdir(parents=True, exist_ok=True)


def _read_serve_token() -> str:
    try:
        if TOKEN_PATH.exists():
            t = TOKEN_PATH.read_text(encoding="utf-8").strip()
            if len(t) >= 8:
                return t
    except Exception:
        pass
    return ""


def _args_digest(args: dict) -> str:
    return elevate._sha256_bytes(elevate._canon(args or {}).encode("utf-8"))


def _audit_row(rec: dict) -> None:
    """写 logs/svc_exec.jsonl，并向 ladder.jsonl 追加兼容行（phase=svc_exec）。"""
    try:
        AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass
    try:
        row = {
            "ts": now_iso(),
            "tier": "SVC",
            "task_id": str(rec.get("nonce") or ""),
            "step": 1,
            "phase": "svc_exec",
            "rule": str(rec.get("action") or ""),
            "ok": bool(rec.get("ok")),
            "err": rec.get("refused_reason") or "",
            "provider": "svc",
            "model": "",
            "latency_ms": round(float(rec.get("elapsed_ms") or 0), 1),
        }
        with LADDER_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ------------------------------------------------------------------ 路由
def route(action: str) -> str:
    """只查表：svc / session；未知动作默认 session，并记 unknown_action 审计。"""
    entry = ACTION_TABLE.get(str(action or ""))
    if entry is None:
        _audit_row({"ts": now_iso(), "action": str(action or ""),
                    "args_digest": "", "elapsed_ms": 0, "rc": None,
                    "result": None, "refused_reason": "unknown_action",
                    "ok": False, "channel": "session", "nonce": ""})
        return "session"
    return entry["channel"]


# ------------------------------------------------------------------ argv 白名单构造
def _safe_svc_name(name: str) -> str:
    n = str(name or "")
    if not n or any(ch in n for ch in '\\/:*?"<>| ') or len(n) > 128:
        raise ValueError(f"非法服务名: {n!r}")
    return n


def _b_svc_create(a: dict) -> list[str]:
    svc = _safe_svc_name(a.get("service"))
    binpath = _safe_text(a.get("binpath"), "binpath")
    if len(binpath) > 512:
        raise ValueError("binpath 过长")
    return ["sc.exe", "create", svc, "binPath=", binpath, "start=", "auto"]


def _b_svc_delete(a: dict) -> list[str]:
    return ["sc.exe", "delete", _safe_svc_name(a.get("service"))]


def _b_svc_config(a: dict) -> list[str]:
    svc = _safe_svc_name(a.get("service"))
    out = ["sc.exe", "config", svc]
    start = str(a.get("start") or "").strip()
    if start:
        out += ["start=", start]
    return out


def _b_sdset(a: dict) -> list[str]:
    svc = _safe_svc_name(a.get("service"))
    sddl = str(a.get("sddl") or "").strip()
    if not sddl or not sddl.startswith("D:"):
        raise ValueError("sddl 必须以 D: 开头")
    return ["sc.exe", "sdset", svc, sddl]


def _b_svc_start(a: dict) -> list[str]:
    return ["sc.exe", "start", _safe_svc_name(a.get("service"))]


def _b_svc_stop(a: dict) -> list[str]:
    return ["sc.exe", "stop", _safe_svc_name(a.get("service"))]


def _b_reg_hklm(a: dict) -> list[str]:
    key = _safe_text(a.get("key"), "key")
    if not key.upper().startswith("HKLM\\"):
        raise ValueError("只允许写 HKLM 注册表项")
    value = _safe_text(a.get("value"), "value")
    data = str(a.get("data") or "")
    vtype = str(a.get("vtype") or "REG_SZ")
    if vtype not in ("REG_SZ", "REG_DWORD", "REG_QWORD", "REG_EXPAND_SZ"):
        raise ValueError(f"不支持的注册表类型: {vtype}")
    return ["reg.exe", "add", key, "/v", value, "/t", vtype, "/d", data, "/f"]


def _b_reg_delete(a: dict) -> list[str]:
    key = _safe_text(a.get("key"), "key")
    if not key.upper().startswith("HKLM\\"):
        raise ValueError("只允许删 HKLM 注册表值")
    value = _safe_text(a.get("value"), "value")
    return ["reg.exe", "delete", key, "/v", value, "/f"]


def _b_system_kill(a: dict) -> list[str]:
    pid = str(a.get("pid") or "").strip()
    if not pid.isdigit():
        raise ValueError("pid 必须是数字")
    return ["taskkill.exe", "/PID", pid, "/F"]


def _safe_text(value: str, field: str) -> str:
    """自由文本护栏：拒绝拼接/转义特征与空串，防止 argv 注入。"""
    s = str(value or "").strip()
    if not s:
        raise ValueError(f"{field} 缺失")
    if any(ch in _FORBIDDEN_ARG_CHARS for ch in s):
        raise ValueError(f"{field} 含非法拼接字符")
    return s


def _pf_write_copy(a: dict) -> dict:
    """服务进程内复制到 Program Files（不起 cmd / copy，不经过 shell）。"""
    src = Path(str(a.get("src") or "").strip())
    dst = Path(_safe_text(a.get("dst"), "dst"))
    low = str(dst).lower()
    if not low.startswith("c:\\program files"):
        raise ValueError("目标必须在 Program Files 下")
    if not src.exists() or not src.is_file():
        raise ValueError(f"src 不存在: {src}")
    data = src.read_bytes()
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)
    return {"bytes": len(data), "dst": str(dst)}


def _b_firewall(a: dict) -> list[str]:
    name = _safe_text(a.get("name"), "规则名")
    program = _safe_text(a.get("program"), "program")
    direction = str(a.get("direction") or "in")
    action = str(a.get("action") or "allow")
    if direction not in ("in", "out") or action not in ("allow", "block"):
        raise ValueError("direction/action 取值非法")
    return ["netsh.exe", "advfirewall", "firewall", "add", "rule",
            f"name={name}", f"dir={direction}", f"action={action}",
            f"program={program}"]


def _b_sched(a: dict) -> list[str]:
    tn = _safe_text(a.get("task_name"), "task_name")
    run = _safe_text(a.get("run"), "run")
    return ["schtasks.exe", "/create", "/tn", tn, "/tr", run,
            "/sc", "onlogon", "/ru", "SYSTEM", "/f"]


def _b_runtime(a: dict) -> list[str]:
    pkg = _safe_text(a.get("pkg"), "pkg")
    if not pkg.lower().endswith(".msi"):
        raise ValueError("只允许静默安装 .msi 运行库")
    if not Path(pkg).is_absolute():
        raise ValueError("pkg 必须是绝对路径，不接受相对路径/UNC")
    return ["msiexec.exe", "/i", pkg, "/qn", "/norestart"]


_BUILDERS = {k: v["builder"] for k, v in ACTION_TABLE.items()}


def _build_argv(action: str, args: dict) -> list[str]:
    builder = globals().get(_BUILDERS[action])
    if builder is None:
        raise ValueError(f"动作 {action} 没有执行构造器")
    return builder(args or {})


# ------------------------------------------------------------------ 服务端校验
def verify(req: dict) -> tuple[bool, str, str, dict, str]:
    """校验请求。返回 (ok, refused_reason, action, args, args_digest)。"""
    if not isinstance(req, dict):
        return False, "BAD_PAYLOAD", "", {}, ""
    if str(req.get("kind") or "") != "svc_exec":
        return False, "BAD_KIND", str(req.get("action") or ""), {}, ""
    action = str(req.get("action") or "")
    args = req.get("args") or {}
    args = args if isinstance(args, dict) else {}
    digest = str(req.get("args_digest") or "")

    # 1) HMAC
    body = {k: v for k, v in req.items() if k != "hmac"}
    if not elevate.hmac.compare_digest(elevate._sign(body), str(req.get("hmac", ""))):
        return False, REF_BAD_HMAC, action, args, digest

    # 2) 时效（容忍 5s 时钟偏差）
    now = time.time()
    ts = float(req.get("ts") or 0)
    ttl = float(req.get("ttl_s") or 0)
    if now - ts > ttl or ts - now > 5:
        return False, REF_EXPIRED, action, args, digest

    # 3) 动作在表内
    entry = ACTION_TABLE.get(action)
    if entry is None:
        return False, REF_UNKNOWN_ACTION, action, args, digest

    # 4) 分类必须是 svc
    if entry["channel"] != "svc":
        return False, REF_NOT_SVC, action, args, digest

    # 5) token 有效（与 logs/serve_token.txt 一致）
    token = str(req.get("token") or "")
    if not token:
        return False, REF_MISSING_TOKEN, action, args, digest
    if not elevate.hmac.compare_digest(token, _read_serve_token()):
        return False, REF_BAD_TOKEN, action, args, digest

    # 6) 参数摘要防篡改
    if digest != _args_digest(args):
        return False, REF_ARGS_DIGEST, action, args, digest

    # 7) nonce 格式 + 防重放
    nonce = str(req.get("nonce") or "")
    if not _nonce_format(nonce):
        return False, REF_BAD_NONCE, action, args, digest
    if elevate._nonce_used(nonce):
        return False, REF_REPLAYED, action, args, digest

    return True, "OK", action, args, digest


# ------------------------------------------------------------------ 令牌身份
class _TOKEN_USER(ctypes.Structure):
    _fields_ = [("UserSid", ctypes.c_void_p)]


def _current_token_sid() -> str:
    """直接读当前进程令牌用户 SID（不解析 whoami 文本）。"""
    adv = ctypes.windll.advapi32
    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.CloseHandle.restype = wintypes.BOOL
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                      ctypes.POINTER(wintypes.HANDLE)]
    adv.GetTokenInformation.restype = wintypes.BOOL
    adv.ConvertSidToStringSidW.restype = wintypes.BOOL
    adv.ConvertSidToStringSidW.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
    tok = wintypes.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(tok)):
        return ""
    try:
        sz = wintypes.DWORD(0)
        adv.GetTokenInformation(tok, 1, None, 0, ctypes.byref(sz))  # 探测大小（预期 FALSE）
        buf = (ctypes.c_byte * max(sz.value, 1))()
        if not adv.GetTokenInformation(tok, 1, buf, sz.value, ctypes.byref(sz)):
            return ""
        tu = ctypes.cast(buf, ctypes.POINTER(_TOKEN_USER)).contents
        strsid = wintypes.LPWSTR()
        if not adv.ConvertSidToStringSidW(tu.UserSid, ctypes.byref(strsid)):
            return ""
        return strsid.value
    except Exception:
        return ""
    finally:
        k32.CloseHandle(tok)


def _capture_identity(channel: str) -> dict:
    """留证：执行方 pid / SID / 父进程 pid+exe / 自身二进制路径。

    取不到的字段标 UNKNOWN；高权 svc 动作在 SID 为 UNKNOWN 时 fail-closed 拒跑。
    不读可伪造的 USERNAME 环境变量，SID 直接取自进程令牌。
    """
    ident: dict = {"channel": str(channel or "svc"), "pid": os.getpid(),
                   "sid": UNKNOWN, "ppid": 0, "ppid_exe": UNKNOWN, "exe": UNKNOWN}
    try:
        ident["sid"] = _current_token_sid() or UNKNOWN
        k32 = ctypes.windll.kernel32
        size = wintypes.DWORD(260)
        buf = ctypes.create_unicode_buffer(260)
        if k32.QueryFullProcessImageNameW(k32.GetCurrentProcess(), 0, buf,
                                          ctypes.byref(size)):
            ident["exe"] = buf.value or UNKNOWN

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
        pass
    return ident


def _nonce_format(nonce: str) -> bool:
    """nonce 字符集白名单 + 长度上限：^[A-Za-z0-9-]{8,64}$。"""
    n = str(nonce or "")
    if len(n) < 8 or len(n) > 64:
        return False
    return all(c.isalnum() or c == "-" for c in n)


# ------------------------------------------------------------------ SYSTEM 启动
def _spawn_system(args: dict) -> dict:
    """SYSTEM 身份后台启动本机已有的只读诊断小 exe（不等待退出），回包 pid 与身份判定。

    白名单口径：basename 精确命中 _SPAWN_ALLOW_BASENAMES；解释器/安装器/绕过工具
    （_SPAWN_DENY_BASENAMES）一律拒；登记了 exe_sha256 则执行前复核（TOCTOU）。
    """
    exe = str(args.get("exe") or "").strip()
    if not exe:
        raise ValueError("缺少 exe 路径")
    exe_p = Path(exe)
    if not exe_p.exists():
        raise ValueError(f"exe 不存在: {exe}")
    base = exe_p.name.lower()
    if base in _SPAWN_DENY_BASENAMES:
        raise ValueError(f"拒绝启动解释器/绕过工具: {base}")
    if base not in _SPAWN_ALLOW_BASENAMES:
        raise ValueError(f"{base} 不在 system_spawn 精确白名单")
    want_hash = str(args.get("exe_sha256") or "")
    if want_hash:
        if elevate._sha256_bytes(exe_p.read_bytes()) != want_hash:
            raise ValueError("exe 哈希与登记不符（二进制可能被替换）")
    extra = [str(a) for a in (args.get("args") or [])]
    for a in extra:
        if any(ch in _FORBIDDEN_ARG_CHARS for ch in a):
            raise ValueError("参数含非法拼接字符")
    argv = [str(exe_p)] + extra
    t0 = time.perf_counter()
    proc = subprocess.Popen(argv, cwd=str(exe_p.parent),
                            creationflags=CREATE_NO_WINDOW | 0x00000200)  # DETACHED_PROCESS
    who = ""
    try:
        w = subprocess.run(["whoami", "/groups"], capture_output=True, timeout=15,
                           creationflags=CREATE_NO_WINDOW)
        who = (w.stdout or b"").decode("mbcs", errors="replace")
    except Exception:
        pass
    ident = _capture_identity("system-spawn")
    system = ident["sid"] == "S-1-5-18"
    return {"ok": True, "code": "SPAWNED", "pid": proc.pid, "argv": argv,
            "system": system, "token_sid": ident["sid"], "identity": ident,
            "whoami_groups": who[:400],
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}


# ------------------------------------------------------------------ 结果读写
def _result_path(nonce: str) -> Path:
    return RESULT_DIR / f"{nonce}.json"


def _write_result(nonce: str, res: dict) -> None:
    _ensure()
    p = _result_path(nonce)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def result(nonce: str, wait_s: float = 0.0) -> dict | None:
    p = _result_path(nonce)
    end = time.time() + max(0.0, wait_s)
    while True:
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8-sig"))
            except Exception:
                return None
        if time.time() >= end:
            return None
        time.sleep(0.2)


# ------------------------------------------------------------------ 服务侧执行（helper 内调用）
def run_pending() -> dict:
    """helper 入口：读取并处理一条未决 svc_exec 请求，处理完消费请求文件。"""
    _ensure()
    req = elevate._load_intent()
    if not req or str(req.get("kind") or "") != "svc_exec":
        return {"ok": False, "code": "NO_REQUEST", "msg": "没有未决的 svc_exec 请求"}

    nonce = str(req.get("nonce") or "")
    ok, reason, action, args, digest = verify(req)

    def _refuse(res: dict, refuse_reason: str) -> dict:
        # 拒绝路径也消费 nonce（P1-4）：TTL 内重放直接 REPLAYED，不重复触发
        if nonce:
            try:
                elevate._mark_used(nonce)
            except Exception:
                pass
        _write_result(nonce, res)
        _audit_row({"ts": now_iso(), "action": action, "args_digest": digest,
                    "elapsed_ms": 0, "rc": None, "result": res.get("result"),
                    "refused_reason": refuse_reason, "ok": False, "nonce": nonce})
        try:
            elevate.consume_intent(nonce)
        except Exception:
            pass
        return res

    if not ok:
        res = {"nonce": nonce, "ok": False, "code": reason, "action": action,
               "args_digest": digest, "elapsed_ms": 0, "rc": None, "result": None,
               "refused_reason": reason, "ts": now_iso()}
        return _refuse(res, reason)

    # 高权动作 fail-closed：执行方身份 SID 取不到（UNKNOWN）则拒跑
    ident = _capture_identity("service")
    if ident["sid"] == UNKNOWN:
        res = {"nonce": nonce, "ok": False, "code": REF_IDENTITY_UNKNOWN,
               "action": action, "args_digest": digest, "elapsed_ms": 0, "rc": None,
               "result": {"msg": "执行方身份不可核对（SID UNKNOWN）"},
               "refused_reason": REF_IDENTITY_UNKNOWN, "identity": ident,
               "ts": now_iso()}
        return _refuse(res, REF_IDENTITY_UNKNOWN)

    if action == "system_spawn":
        try:
            res = _spawn_system(args)
        except ValueError as e:
            res = {"nonce": nonce, "ok": False, "code": "SPAWN_REJECTED",
                   "action": action, "args_digest": digest, "elapsed_ms": 0, "rc": None,
                   "result": {"msg": str(e)[:300]}, "refused_reason": "SPAWN_REJECTED",
                   "ts": now_iso()}
            return _refuse(res, "SPAWN_REJECTED")
        res.update({"nonce": nonce, "action": action, "args_digest": digest,
                    "refused_reason": None, "identity": ident, "ts": now_iso()})
        _write_result(nonce, res)
        _audit_row({"ts": now_iso(), "action": action, "args_digest": digest,
                    "elapsed_ms": res.get("elapsed_ms", 0), "rc": 0,
                    "result": {"pid": res.get("pid")}, "refused_reason": None,
                    "ok": True, "nonce": nonce, "identity": ident})
        try:
            elevate._mark_used(nonce)
            elevate.consume_intent(nonce)
        except Exception:
            pass
        return res

    if action == "pf_write":
        try:
            res_body = _pf_write_copy(args)
        except ValueError as e:
            res = {"nonce": nonce, "ok": False, "code": "BAD_ARGS", "action": action,
                   "args_digest": digest, "elapsed_ms": 0, "rc": None,
                   "result": {"msg": str(e)[:300]}, "refused_reason": "BAD_ARGS",
                   "ts": now_iso()}
            return _refuse(res, "BAD_ARGS")
        res = {"nonce": nonce, "ok": True, "code": "OK", "action": action,
               "args_digest": digest, "elapsed_ms": 0, "rc": 0, "result": res_body,
               "refused_reason": None, "identity": ident, "ts": now_iso()}
        _write_result(nonce, res)
        _audit_row({"ts": now_iso(), "action": action, "args_digest": digest,
                    "elapsed_ms": 0, "rc": 0, "result": res_body,
                    "refused_reason": None, "ok": True, "nonce": nonce,
                    "identity": ident})
        try:
            elevate._mark_used(nonce)
            elevate.consume_intent(nonce)
        except Exception:
            pass
        return res

    try:
        argv = _build_argv(action, args)
    except ValueError as e:
        res = {"nonce": nonce, "ok": False, "code": "BAD_ARGS", "action": action,
               "args_digest": digest, "elapsed_ms": 0, "rc": None,
               "result": {"msg": str(e)[:300]}, "refused_reason": "BAD_ARGS",
               "ts": now_iso()}
        return _refuse(res, "BAD_ARGS")

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=RUN_TIMEOUT_S,
                               creationflags=CREATE_NO_WINDOW)
        out = (proc.stdout or b"")[:MAX_OUTPUT].decode("mbcs", errors="replace")
        err = (proc.stderr or b"")[:MAX_OUTPUT].decode("mbcs", errors="replace")
        rc = proc.returncode
        timed_out = False
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"")[:MAX_OUTPUT].decode("mbcs", errors="replace") if e.stdout else ""
        err = (e.stderr or b"")[:MAX_OUTPUT].decode("mbcs", errors="replace") if e.stderr else ""
        rc, timed_out = -1, True
    except Exception as e:
        out, err, rc, timed_out = "", f"{type(e).__name__}: {e}", -2, False

    elapsed = (time.perf_counter() - t0) * 1000
    res = {"nonce": nonce, "ok": rc == 0, "code": "OK" if rc == 0 else "NONZERO",
           "action": action, "args_digest": digest, "elapsed_ms": round(elapsed, 1),
           "rc": rc, "timed_out": timed_out, "argv": argv,
           "result": {"stdout": out, "stderr": err},
           "identity": ident,
           "refused_reason": None, "ts": now_iso()}
    _write_result(nonce, res)
    _audit_row({"ts": now_iso(), "action": action, "args_digest": digest,
                "elapsed_ms": round(elapsed, 1), "rc": rc,
                "result": {"stdout": out[:200], "stderr": err[:200]},
                "refused_reason": None, "ok": rc == 0, "nonce": nonce,
                "identity": ident})
    try:
        elevate._mark_used(nonce)
        elevate.consume_intent(nonce)
    except Exception:
        pass
    return res


# ------------------------------------------------------------------ 客户端提交
def submit(action: str, args: dict | None = None, ttl_s: int = 60,
           token: str | None = None, wait_s: float = 10.0) -> dict:
    """客户端只发 RPC：构造带 HMAC 的请求文件，等服务侧结果。

    路由不在此临时判断：动作属于 session 时直接返回 ROUTED_SESSION，由调用方
    留在用户会话执行；未知动作同样落 session。
    """
    try:
        args = args or {}
        ch = route(action)
        if ch != "svc":
            return envelope("svc_exec.submit", ok=False, code="ROUTED_SESSION",
                            msg=f"动作 {action!r} 分类为 session（或未知），必须留在用户会话执行，"
                                f"禁止走服务代跑；如需提权动作请改用表内 svc 动作")
        token = token or _read_serve_token()
        if not token:
            return envelope("svc_exec.submit", ok=False, code=REF_BAD_TOKEN,
                            msg="logs/serve_token.txt 缺失或过短，无法生成有效 X-DP-Token")

        nonce = secrets.token_hex(16)
        # 传输层复用已被服务主循环放行的 jobs 请求通道；kind=svc_exec 标识本载荷，
        # helper（新磁盘代码）据此进入代跑分支，不触碰 jobs 武装策略。
        payload = {
            "mode": "jobs",
            "kind": "svc_exec",
            "nonce": nonce,
            "ts": round(time.time(), 6),
            "ttl_s": max(10, min(int(ttl_s), 600)),
            "action": str(action),
            "args": args,
            "token": token,
            "args_digest": _args_digest(args),
        }
        payload["hmac"] = elevate._sign(payload)
        elevate._ensure_dir()
        tmp = elevate.REQ_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, elevate.REQ_PATH)

        res = result(nonce, wait_s=wait_s) if wait_s > 0 else None
        if res is None:
            return envelope("svc_exec.submit", {"nonce": nonce}, ok=False,
                            code="PENDING", msg="服务侧未在等待窗口内返回结果")
        return envelope("svc_exec.submit", res, ok=bool(res.get("ok")),
                        code=None if res.get("ok") else res.get("code"),
                        msg=res.get("refused_reason") or "")
    except Exception as e:
        return envelope("svc_exec.submit", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


# ------------------------------------------------------------------ 查询 / 导出
def _load_results() -> list[dict]:
    _ensure()
    rows = []
    for f in sorted(RESULT_DIR.glob("*.json")):
        try:
            rows.append(json.loads(f.read_text(encoding="utf-8-sig")))
        except Exception:
            continue
    rows.sort(key=lambda r: str(r.get("ts") or ""))
    return rows


def list_results(limit: int = 50) -> dict:
    rows = _load_results()[-limit:]
    return {"count": len(rows), "svc_actions": SVC_ACTIONS,
            "session_actions": SESSION_ACTIONS, "rows": rows}


def tail(n: int = 10) -> dict:
    rows = _load_results()[-n:]
    return {"count": len(rows), "rows": rows}


def export(fmt: str = "json") -> dict:
    rows = _load_results()
    if fmt == "json":
        return {"format": "json", "rows": rows}
    buf = io.StringIO()
    cols = ["ts", "action", "rc", "ok", "elapsed_ms", "args_digest", "refused_reason", "nonce"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return {"format": "csv", "csv": buf.getvalue(), "rows": rows}


# ------------------------------------------------------------------ CLI
def cli(argv: list[str]) -> dict:
    import argparse
    p = argparse.ArgumentParser(prog="dp svcexec", add_help=True)
    p.add_argument("action", nargs="?",
                   choices=["run", "list", "tail", "export", "table"])
    p.add_argument("--action", default="", help="run: 表内 svc 动作名")
    p.add_argument("--args-json", default="{}", help="run: 参数 JSON 字符串")
    p.add_argument("--ttl", type=int, default=60)
    p.add_argument("--wait", type=float, default=10.0)
    p.add_argument("--n", type=int, default=10)
    p.add_argument("--format", default="json", choices=["csv", "json"])
    try:
        a = p.parse_args(argv)
    except SystemExit:
        return envelope("svcexec", ok=False, code="BAD_ARGS")

    action = a.action or "status"
    if action == "table":
        return envelope("svcexec.table", {
            "svc": SVC_ACTIONS, "session": SESSION_ACTIONS,
            "detail": ACTION_TABLE})
    if action == "list":
        return envelope("svcexec.list", list_results())
    if action == "tail":
        return envelope("svcexec.tail", tail(a.n))
    if action == "export":
        return envelope("svcexec.export", export(a.format))
    if action == "run":
        if not a.action:
            return envelope("svcexec.run", ok=False, code="NO_ACTION",
                            msg="run 需要 --action 表内 svc 动作")
        try:
            args = json.loads(a.args_json) if a.args_json else {}
        except Exception as e:
            return envelope("svcexec.run", ok=False, code="BAD_ARGS_JSON",
                            msg=f"--args-json 解析失败: {e}")
        return submit(a.action, args, ttl_s=a.ttl, wait_s=a.wait)
    return envelope("svcexec", {"usage": "run|list|tail|export|table"},
                    ok=False, code="BAD_ARG", msg=f"未知子命令 {action}")
