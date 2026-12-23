# -*- coding: utf-8 -*-
"""QiaoshouSvc 服务本体：session 0 SYSTEM 常驻，按需把 helper 投放到活动 console session。

路径（主实现 = 路径2 服务化）：
WTSGetActiveConsoleSessionId → WTSQueryUserToken → DuplicateTokenEx(TokenPrimary)
→ CreateProcessAsUserW 以 SYSTEM 身份在用户 session 起 helper（本文件 --helper 模式）。

纪律：
- 主循环只在"收到请求"时投放，绝不自行点任何东西。
- 非 SYSTEM 上下文拒绝投放，返回 NOT_SYSTEM。
- 服务未安装时 `--run` 可前台跑（自检），同样做 SYSTEM 校验。
- 异常不外抛顶层；投放失败逐级返回错误码。
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

# 服务由 SCM 直接以脚本方式拉起（cwd=C:\Windows\System32），此刻 __package__ 为空，
# 相对导入会失败。补 sys.path 并显式声明包名，`from . import elevate` 也就成立了。
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "dp"

from .util import ROOT, Trace, envelope, emit, load_config  # noqa: E402

# 历史标识，勿改（改了会断链）：系统服务名，已注册到 SCM
SVC_NAME = "QiaoshouSvc"
SVC_DESC = "巧手 Mindreach 安全桌面提权确认分发器（LocalSystem 常驻，崩溃自动重启）"

REQUEST_FILE = ROOT / "data" / "elevate" / "request.json"
PYTHONW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
HELPER_SCRIPT = ROOT / "dp" / "service_host.py"


def _helper_launch() -> tuple[str, str]:
    """helper 的（解释器路径, 参数前缀）。

    开发树：.venv\\Scripts\\pythonw.exe + 明文 dp\\service_host.py。
    安装包：没有 .venv，dp\\ 是 pyc-only（脚本文件根本不存在），只能用
    runtime\\pythonw.exe 以 `-m dp.service_host` 起。少了这个回退，装到
    别人机器上服务本体能起、helper 永远拉不起来（CREATE_FAIL）。
    """
    if PYTHONW.exists() and HELPER_SCRIPT.exists():
        return str(PYTHONW), f'"{HELPER_SCRIPT}"'
    rt = ROOT / "runtime" / "pythonw.exe"
    if rt.exists():
        return str(rt), "-m dp.service_host"
    return str(PYTHONW), f'"{HELPER_SCRIPT}"'

MAXIMUM_ALLOWED = 0x20000000
TokenPrimary = 1
# SECURITY_IMPERSONATION_LEVEL：0=Anonymous 1=Identification 2=Impersonation 3=Delegation
SecurityIdentification = 1
SecurityImpersonation = 2

_kernel32 = ctypes.windll.kernel32
_advapi32 = ctypes.windll.advapi32
_wtsapi32 = ctypes.windll.wtsapi32


class _WTS_SESSION_INFO(ctypes.Structure):
    _fields_ = [("SessionId", wintypes.DWORD),
                ("pWinStationName", wintypes.LPWSTR),
                ("State", wintypes.DWORD)]


_wtsapi32.WTSQueryUserToken.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
_wtsapi32.WTSQueryUserToken.restype = wintypes.BOOL
_wtsapi32.WTSEnumerateSessionsW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
    ctypes.POINTER(ctypes.POINTER(_WTS_SESSION_INFO)), ctypes.POINTER(wintypes.DWORD)]
_wtsapi32.WTSEnumerateSessionsW.restype = wintypes.BOOL
_wtsapi32.WTSFreeMemory.argtypes = [ctypes.c_void_p]
_kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
_kernel32.ProcessIdToSessionId.restype = wintypes.BOOL

_advapi32.DuplicateTokenEx.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
_advapi32.DuplicateTokenEx.restype = wintypes.BOOL
_advapi32.CreateProcessAsUserW.argtypes = [
    wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p,
    ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p,
    wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p]
_advapi32.CreateProcessAsUserW.restype = wintypes.BOOL


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.POINTER(ctypes.c_ubyte)),
                ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
                ("hStdError", wintypes.HANDLE)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


# 显式声明 argtypes/restype：不声明的 ctypes 调用会把 HANDLE 结构体按指针传，
# 句柄实际被弄坏（CreateProcessAsUserW 恒失败），这类"签名猜错"极难排。
_advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                       ctypes.POINTER(wintypes.HANDLE)]
_advapi32.OpenProcessToken.restype = wintypes.BOOL
_advapi32.DuplicateTokenEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
                                       ctypes.c_int, ctypes.c_int,
                                       ctypes.POINTER(wintypes.HANDLE)]
_advapi32.DuplicateTokenEx.restype = wintypes.BOOL
_advapi32.SetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                          ctypes.c_void_p, wintypes.DWORD]
_advapi32.SetTokenInformation.restype = wintypes.BOOL
_advapi32.CreateProcessAsUserW.argtypes = [
    wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p,
    ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p,
    wintypes.LPCWSTR, ctypes.POINTER(_STARTUPINFOW), ctypes.POINTER(_PROCESS_INFORMATION)]
_advapi32.CreateProcessAsUserW.restype = wintypes.BOOL

TOKEN_ALL_ACCESS = 0xF01FF
TOKEN_SESSION_ID = 12          # TokenSessionId
CREATE_NO_WINDOW = 0x08000000


# ---------------------------------------------------------------- 系统判定
def _is_system() -> bool:
    try:
        from . import elevate
        return elevate._is_system()
    except Exception:
        return False


# nonce 字符集白名单 + 长度上限：进入命令行前必须命中；含空格/引号/flag 即拒
_NONCE_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def _verify_request(req: dict) -> tuple[bool, str]:
    """投放前校验：HMAC 签名 + TTL（含 5s 时钟偏差上界）+ nonce 格式。

    任一不过即拒绝；主循环不投放 helper、不拼命令行。
    """
    from . import elevate
    if not isinstance(req, dict):
        return False, "BAD_PAYLOAD"
    if not elevate._verify_hmac(req):
        return False, "BAD_HMAC"
    try:
        ts = float(req.get("ts") or 0)
    except (TypeError, ValueError):
        return False, "BAD_TS"
    now = time.time()
    ttl = float(req.get("ttl_s") or 60)
    if now - ts > ttl or ts - now > 5:
        return False, "EXPIRED"
    nonce = str(req.get("nonce") or "")
    if not _NONCE_RE.match(nonce):
        return False, "BAD_NONCE"
    return True, "OK"


# ---------------------------------------------------------------- 请求读写
def _read_request() -> dict | None:
    """读取未决意图；缺失/损坏/验签失败返回 None。

    投放前先过 `_verify_request`：HMAC / TTL / nonce 格式不合格的请求直接拒绝并
    消费（不循环重试投放），绝不把脏 nonce 拼进 helper 命令行。
    """
    if not REQUEST_FILE.exists():
        return None
    try:
        data = json.loads(REQUEST_FILE.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    ok, reason = _verify_request(data)
    if not ok:
        _note_dispatch({"ok": False, "code": "REFUSED", "reason": reason,
                        "mode": data.get("mode"), "action": data.get("action"),
                        "nonce": str(data.get("nonce") or "")[:64]})
        _consume_request()
        return None

    mode = str(data.get("mode") or "")
    if mode in ("cancel", "jobs", "svc_exec"):
        # 取消/作业/代跑请求没有目标 exe，三件套已由 _verify_request 校验
        return data
    if not all(k in data for k in ("exe",)):
        return None
    return data


def _consume_request() -> None:
    try:
        if REQUEST_FILE.exists():
            REQUEST_FILE.unlink()
    except Exception:
        pass


# ---------------------------------------------------------------- 投放
def _console_session_id() -> int:
    """解析活动 console session id；本机 WTSGetActiveConsoleSessionId 未导出，分层兜底。

    1) 若导出存在则直接调；2) WTSEnumerateSessionsW 取 WTSActive；
    3) explorer.exe 所在会话兜底。找不到返回 0xFFFFFFFF。
    """
    try:
        fn = getattr(_wtsapi32, "WTSGetActiveConsoleSessionId")
        sid = fn()
        if sid not in (0xFFFFFFFF, 0):
            return sid
    except AttributeError:
        pass

    try:
        info_ptr = ctypes.POINTER(_WTS_SESSION_INFO)()
        count = wintypes.DWORD()
        if _wtsapi32.WTSEnumerateSessionsW(None, 0, 1,
                                            ctypes.byref(info_ptr), ctypes.byref(count)):
            for i in range(count.value):
                if info_ptr[i].State == 0:  # WTSActive
                    return info_ptr[i].SessionId
            _wtsapi32.WTSFreeMemory(info_ptr)
    except Exception:
        pass

    try:
        import psutil
        for p in psutil.process_iter(["name", "pid"]):
            if (p.info.get("name") or "").lower() == "explorer.exe":
                sid = wintypes.DWORD()
                if _kernel32.ProcessIdToSessionId(p.pid, ctypes.byref(sid)):
                    return sid.value
    except Exception:
        pass
    return 0xFFFFFFFF


def _enable_privileges(names=("SeAssignPrimaryTokenPrivilege",
                             "SeIncreaseQuotaPrivilege",
                             "SeTcbPrivilege")) -> dict:
    """在服务自身令牌上打开创建用户进程所需的特权（LocalSystem 持有但默认禁用）。

    不开这两个特权，CreateProcessAsUserW 会以 1314(缺少必要特权) 失败——
    这就是上一版 dispatch 一直 CREATE_FAIL 的原因之一。
    """
    out: dict = {}
    try:
        import win32api
        import win32security
        access = win32security.TOKEN_ADJUST_PRIVILEGES | win32security.TOKEN_QUERY
        tok = win32security.OpenProcessToken(win32api.GetCurrentProcess(), access)
        for n in names:
            try:
                luid = win32security.LookupPrivilegeValue(None, n)
                win32security.AdjustTokenPrivileges(
                    tok, False, [(luid, win32security.SE_PRIVILEGE_ENABLED)])
                # AdjustTokenPrivileges 不抛异常也可能"部分失败"，要看 GetLastError
                out[n] = "ok" if win32api.GetLastError() == 0 else "not_assigned"
            except Exception as e:
                out[n] = f"{type(e).__name__}: {e}"
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def _note_dispatch(res: dict) -> dict:
    """投放失败时把完整原因追加到 logs\\service-dispatch.jsonl。

    服务以 pythonw 跑，stderr 无处可去；只写 trace 的话失败原因（win32 错误码）
    会丢，排障只能靠猜。
    """
    try:
        path = ROOT / "logs" / "service-dispatch.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **res}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass
    return res


def dispatch(req: dict) -> dict:
    """把 helper 投放到活动 console session。

    返回 {"ok": bool, "code": str, ...}；错误码：
    NOT_SYSTEM / NO_SESSION / NO_TOKEN / DUPLICATE_FAIL / CREATE_FAIL。

    req["mode"] == "sentinel" 时投放哨兵（长时间盯桌面找无主弹窗），
    其余按普通 helper 投放。
    """
    if not _is_system():
        return {"ok": False, "code": "NOT_SYSTEM", "pid": None,
                "msg": "当前进程非 SYSTEM，拒绝投放 helper"}

    # 命令行拼接前二次校验 nonce 格式：非法则不碰 CreateProcess，避免 argv 注入
    nonce = str(req.get("nonce", ""))
    if not _NONCE_RE.match(nonce):
        return _note_dispatch({"ok": False, "code": "BAD_NONCE",
                               "msg": "nonce 字符集/长度非法，拒绝投放",
                               "mode": req.get("mode"), "nonce": nonce[:64]})

    privs = _enable_privileges()

    session_id = _console_session_id()
    if session_id == 0xFFFFFFFF or session_id == 0:
        return {"ok": False, "code": "NO_SESSION", "session": session_id,
                "msg": "无活动 console session"}

    exe, prefix = _helper_launch()
    if str(req.get("mode") or "") == "sentinel":
        lifetime = int(req.get("lifetime_s") or 60)
        cmdline = f'"{exe}" -X utf8 {prefix} --sentinel --lifetime {lifetime}'
    else:
        cmdline = f'"{exe}" -X utf8 {prefix} --helper --nonce {nonce}'

    # 关键设计：helper 必须是「SYSTEM 令牌 + 用户会话」。
    #  - 只有落在用户会话里，才能看到/切到那个会话的 Winlogon 安全桌面（输入桌面是按会话的，
    #    session 0 的服务本体永远摸不到用户会话的 UAC 弹窗）；
    #  - 又必须是 SYSTEM，才能通过 elevate.confirm() 的 _is_system() 校验，
    #    并拿到打开 Winlogon 桌面所需的高权限。
    # 做法：复制自己的 SYSTEM 主令牌 → 把 TokenSessionId 改成目标会话（需 SeTcbPrivilege）。
    tok = wintypes.HANDLE()
    if not _advapi32.OpenProcessToken(_kernel32.GetCurrentProcess(),
                                      TOKEN_ALL_ACCESS, ctypes.byref(tok)):
        return _note_dispatch({"ok": False, "code": "OPEN_TOKEN_FAIL",
                               "win32_error": _kernel32.GetLastError(), "privs": privs})
    dup = wintypes.HANDLE()
    if not _advapi32.DuplicateTokenEx(tok, TOKEN_ALL_ACCESS, None,
                                      SecurityImpersonation, TokenPrimary,
                                      ctypes.byref(dup)):
        err = _kernel32.GetLastError()
        _kernel32.CloseHandle(tok)
        return _note_dispatch({"ok": False, "code": "DUPLICATE_FAIL",
                               "win32_error": err, "privs": privs})
    sid_buf = wintypes.DWORD(int(session_id))
    if not _advapi32.SetTokenInformation(dup, TOKEN_SESSION_ID,
                                         ctypes.byref(sid_buf), ctypes.sizeof(sid_buf)):
        err = _kernel32.GetLastError()
        _kernel32.CloseHandle(tok)
        _kernel32.CloseHandle(dup)
        return _note_dispatch({"ok": False, "code": "TOKEN_FOR_SESSION_FAIL",
                               "win32_error": err, "privs": privs,
                               "session": session_id})

    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(_STARTUPINFOW)
    # 必须显式指定用户桌：服务在 session 0 的非交互窗口站里，不指定 lpDesktop
    # 子进程会落在服务窗口站，helper 看不到（也切不到）用户的输入桌面。
    si.lpDesktop = "winsta0\\default"
    pi = _PROCESS_INFORMATION()

    ok = _advapi32.CreateProcessAsUserW(
        dup, None, cmdline, None, None, False, CREATE_NO_WINDOW,
        None, str(ROOT), ctypes.byref(si), ctypes.byref(pi))
    err = 0 if ok else _kernel32.GetLastError()

    _kernel32.CloseHandle(tok)
    _kernel32.CloseHandle(dup)
    if not ok:
        return _note_dispatch({"ok": False, "code": "CREATE_FAIL", "win32_error": err,
                               "msg": "CreateProcessAsUserW 失败", "privs": privs,
                               "cmdline": cmdline, "session": session_id})

    pid = pi.dwProcessId
    _kernel32.CloseHandle(pi.hProcess)
    _kernel32.CloseHandle(pi.hThread)
    return {"ok": True, "code": "DISPATCHED", "session": session_id, "pid": pid,
            "cmdline": cmdline}


# ---------------------------------------------------------------- 服务主循环
def _service_loop(stop_event: threading.Event, poll_s: float = 1.0) -> None:
    """轮询未决意图并投放 helper。

    注意：**投放成功不立即删意图**。helper 是独立进程（pythonw 冷启动 0.5~1.5s），
    它要自己去读 request.json 做 decide；如果主循环一投放就把文件删掉，helper 会
    拿到 NO_INTENT。改由 helper 处理完自己消费（见 _run_helper 的 finally），
    主循环只对同一 nonce 做去重，避免 1s 一轮的重复投放。
    """
    trace = Trace("service_host")
    inflight: dict[str, float] = {}
    last_sentinel = 0.0
    while not stop_event.is_set():
        # 保险柜持钥请求：每轮顺手看一眼（空目录时只是一次 glob，不额外占资源）
        try:
            from . import vaultkey
            vaultkey.serve_once()
        except Exception:
            pass
        req = _read_request()
        if req:
            nonce = str(req.get("nonce", ""))
            now = time.time()
            # helper 现在会多做一段「兜底扫场」（宽限 90s + 扫场 110s），
            # 去重窗口必须比 helper 最长寿命长，否则同一个弹窗会被两个 helper 抢。
            for k in [k for k, v in inflight.items() if now - v > 300]:
                inflight.pop(k, None)
            if now - float(inflight.get(nonce, 0.0)) >= 150:
                if str(req.get("kind") or "") == "svc_exec" and req.get("action") == "system_spawn":
                    # SYSTEM 主进程直接后台启动外部 exe（不经会话 helper，保 SYSTEM 身份）
                    from . import svc_exec
                    res = svc_exec.run_pending()
                    inflight[nonce] = now
                    trace.event("dispatch.svc_direct", code=res.get("code"),
                                pid=res.get("pid"), action=res.get("action"))
                else:
                    res = dispatch(req)
                    inflight[nonce] = now
                    trace.event("dispatch", code=res.get("code"), pid=res.get("pid"),
                                session=res.get("session"))
        else:
            # 兜底哨兵（默认关闭）：没有意图时也周期性投一个短命 helper 盯桌面，
            # 清掉「根本没意图认领」的无主弹窗。没人把 orphan.sentinel_enabled
            # 打开就一步都不走，避免擅自取消用户自己的 UAC。
            try:
                orch = _orphan_cfg()
            except Exception:
                orch = {}
            if orch.get("enabled") and orch.get("sentinel_enabled") is True:
                now = time.time()
                interval = float(orch.get("sentinel_interval_s") or 30.0)
                if now - last_sentinel >= interval:
                    last_sentinel = now
                    res = dispatch({"nonce": f"sentinel-{int(now)}", "mode": "sentinel",
                                    "lifetime_s": int(max(15, interval))})
                    trace.event("dispatch.sentinel", code=res.get("code"),
                                pid=res.get("pid"), session=res.get("session"))
        stop_event.wait(poll_s)


def _orphan_cfg() -> dict:
    from . import elevate
    return elevate.orphan_cfg(load_config())


def _build_service_class():
    import win32service  # pywin32 硬依赖
    import win32serviceutil
    import win32event

    class _QiaoshouService(win32serviceutil.ServiceFramework):  # 历史标识，勿改（改了会断链）：类名被本文件工厂引用
        _svc_name_ = SVC_NAME
        _svc_display_name_ = "巧手 Mindreach UAC Helper"
        _svc_description_ = SVC_DESC

        def __init__(self, args):
            super().__init__(args)
            self.stop_event = threading.Event()
            self._h_wait = win32event.CreateEvent(None, 1, 0, None)
            self.ReportServiceStatus(win32service.SERVICE_START_PENDING)

        def SvcStop(self):
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
            self.stop_event.set()
            win32event.SetEvent(self._h_wait)
            # 真正的 SERVICE_STOPPED 由 SvcDoRun 的 finally 上报；这里提前报 STOPPED
            # 会让那个句柄失效，随后再次上报会抛 InvalidHandle。

        def SvcDoRun(self):
            self.ReportServiceStatus(win32service.SERVICE_RUNNING)
            try:
                _service_loop(self.stop_event)
            finally:
                try:
                    self.ReportServiceStatus(win32service.SERVICE_STOPPED)
                except Exception:
                    pass

    return _QiaoshouService


# ---------------------------------------------------------------- helper 模式
def _prompt_present(cls: str, pid: int = 0) -> bool:
    """当前桌面上是否还存在确认框（有则说明没被关掉）。

    优先看 consent.exe 的进程是否还活着：窗口类名 FindWindow 在安全桌面上
    会漏检（实测立刻返回 0，导致"刚发键就判定已关闭"的假阳性），进程存活
    才是最可靠的判据。
    """
    if pid:
        try:
            import psutil
            p = psutil.Process(pid)
            if p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                return True
        except Exception:
            return False
    if not cls:
        return False
    try:
        return bool(ctypes.windll.user32.FindWindowW(cls, None))
    except Exception:
        return False


def _enum_desktop_windows() -> list[dict]:
    """枚举当前线程所在桌面上的可见顶层窗口（含所属进程可执行文件名）。"""
    user32 = ctypes.windll.user32
    out: list[dict] = []

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            tbuf = ctypes.create_unicode_buffer(512)
            cbuf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, tbuf, 512)
            user32.GetClassNameW(hwnd, cbuf, 256)
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            exe = ""
            h = _kernel32.OpenProcess(0x1000, False, pid.value) if pid.value else 0
            if h:
                buf = ctypes.create_unicode_buffer(260)
                sz = wintypes.DWORD(260)
                if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                    exe = buf.value
                _kernel32.CloseHandle(h)
            out.append({"hwnd": hwnd, "pid": pid.value,
                        "title": tbuf.value, "class": cbuf.value, "exe": exe})
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(WNDENUMPROC(_cb), 0)
    except Exception:
        pass
    return out


def _foreground_prompt() -> dict:
    """取当前桌面上的 UAC 确认框。

    不能只读 GetForegroundWindow：切到安全桌面后，前台常常是
    `$$$Secure UAP Background Window` 这个桌面背景窗口，真正的确认框是
    另一个窗口，只看前台会直接把弹窗判成"不是 UAC"。所以枚举整个桌面，
    优先取 consent.exe 的窗口，其次按类名/标题特征匹配，最后才退回前台窗口。
    """
    user32 = ctypes.windll.user32
    wins = _enum_desktop_windows()

    def _is_consent(w: dict) -> bool:
        return str(w.get("exe", "")).lower().endswith("consent.exe")

    def _is_backdrop(w: dict) -> bool:
        # `$$$Secure UAP Background Window` 属于 consent.exe，但不是确认框本身，
        # 曾经因为"优先取 consent 窗口"把它挑出来，导致真弹窗被判成不是 UAC。
        return str(w.get("class", "")).startswith("$$$") or str(w.get("title", "")).startswith("$$$")

    try:
        from . import elevate as _el
        uac_hit = [w for w in wins if _el._is_uac_prompt(w)]
    except Exception:
        uac_hit = []

    # 排序优先级：标题/类名确认是 UAC 框 > 其他 consent 窗口 > 前台兜底。
    # 背景窗口一律排除，避免抢走真正的确认框。
    real = [w for w in uac_hit if not _is_backdrop(w)]
    consent = [w for w in wins if _is_consent(w) and not _is_backdrop(w)]
    pick = None
    for group in (real, consent):
        if group:
            pick = group[0]
            break
    if pick is None:
        hwnd = user32.GetForegroundWindow()
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pick = next((w for w in wins if w.get("hwnd") == hwnd), None)
        if pick is None:
            tbuf = ctypes.create_unicode_buffer(512)
            cbuf = ctypes.create_unicode_buffer(256)
            if hwnd:
                user32.GetWindowTextW(hwnd, tbuf, 512)
                user32.GetClassNameW(hwnd, cbuf, 256)
            pick = {"hwnd": hwnd, "pid": pid.value,
                    "title": tbuf.value, "class": cbuf.value, "exe": ""}
    return pick


# ---------------------------------------------------------------- 输入桌面（安全桌面）
_GENERIC_DESKTOP = 0x01FF  # READOBJECTS|CREATEWINDOW|CREATEMENU|HOOKCONTROL|
#                            JOURNALRECORD|JOURNALPLAYBACK|ENUMERATE|WRITEOBJECTS|SWITCHDESKTOP


def _desktop_name(hdesk: int) -> str:
    try:
        buf = ctypes.create_unicode_buffer(256)
        need = wintypes.DWORD(256)
        if ctypes.windll.user32.GetUserObjectInformationW(
                hdesk, 2, buf, 256, ctypes.byref(need)):
            return buf.value
    except Exception:
        pass
    return ""


def attach_input_desktop() -> dict:
    """打开「当前输入桌面」并把本线程切过去。

    UAC 弹窗出现在 Winlogon 安全桌面时，只有切到该桌面才能枚举到它、
    也才能把按键送进去（SendInput 只作用于调用线程所在桌面）。
    返回 {"ok", "name", "secure", "hdesk"}；hdesk 由调用方负责 CloseDesktop。
    """
    user32 = ctypes.windll.user32
    hdesk = user32.OpenInputDesktop(0, False, _GENERIC_DESKTOP)
    if not hdesk:
        return {"ok": False, "name": "", "secure": False, "hdesk": 0,
                "error": "OpenInputDesktop 失败"}
    name = _desktop_name(hdesk)
    switched = bool(user32.SetThreadDesktop(hdesk))
    return {"ok": switched, "name": name, "secure": name.lower() == "winlogon",
            "hdesk": hdesk,
            "error": "" if switched else "SetThreadDesktop 失败"}


def capture_desktop(path) -> str | None:
    """抓当前线程所在桌面的整屏 PNG（安全桌面上就是 UAC 弹窗本身），用于留证。"""
    try:
        import win32gui, win32ui, win32con
        from PIL import Image
        hdesk = win32gui.GetDesktopWindow()
        hdc = win32gui.GetWindowDC(hdesk)
        src = win32ui.CreateDCFromHandle(hdc)
        w = src.GetDeviceCaps(win32con.HORZRES)
        h = src.GetDeviceCaps(win32con.VERTRES)
        mem = src.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(src, w, h)
        mem.SelectObject(bmp)
        mem.BitBlt((0, 0), (w, h), src, (0, 0), win32con.SRCCOPY)
        info = bmp.GetInfo()
        bits = bmp.GetBitmapBits(True)
        img = Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]),
                               bits, "raw", "BGRX", 0, 1)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        img.save(str(path))
        win32gui.DeleteObject(bmp.GetHandle())
        mem.DeleteDC()
        src.DeleteDC()
        win32gui.ReleaseDC(hdesk, hdc)
        return str(path)
    except Exception as e:
        # helper 是 pythonw + SYSTEM，sys.stderr 可能是 None，直接 write 会再抛一次
        # AttributeError 把真正的错误盖掉，所以这里必须兜住。
        try:
            stream = sys.stderr
            if stream is not None:
                stream.write(f"[service_host] 安全桌面截图失败: {type(e).__name__}: {e}\n")
            else:
                with (ROOT / "logs" / "service-helper-error.log").open("a", encoding="utf-8") as f:
                    f.write(f"\n[screenshot] {time.strftime('%Y-%m-%d %H:%M:%S')} "
                            f"{type(e).__name__}: {e}\n")
        except Exception:
            pass
        return None


def _wait_for_secure_desktop(deadline_s: float = 25.0) -> dict:
    """等到输入桌面切成 winlogon（= UAC 确认框真的弹出来了）再切线程过去。

    意图写入与确认框出现之间有几百毫秒的天然间隔（主循环最多 1s 一轮就投放），
    如果 helper 一到就开始判定，会撞上"还没弹"的窗口，白丢一次意图。
    这里先只读地把 OpenInputDesktop 的名字看一眼（不切线程），确认是 winlogon
    之后才真正 attach——同一线程只 SetThreadDesktop 一次，避免 ERROR_BUSY。
    """
    user32 = ctypes.windll.user32
    end = time.time() + max(1.0, deadline_s)
    while time.time() < end:
        h = user32.OpenInputDesktop(0, False, _GENERIC_DESKTOP)
        if h:
            try:
                if _desktop_name(h).lower() == "winlogon":
                    break
            finally:
                user32.CloseDesktop(h)
        time.sleep(0.3)
    return attach_input_desktop()


def _helper_crash(e: BaseException) -> None:
    """helper 跑到一半抛异常时把 traceback 落盘。

    helper 是 pythonw + SYSTEM，stderr 无处可去：不打这个日志，失败就只剩
    "意图被消费掉但审计里什么都没有"，排障只能靠猜。
    """
    try:
        import traceback
        path = ROOT / "logs" / "service-helper-error.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} =====\n")
            f.write("".join(traceback.format_exception(type(e), e, e.__traceback__)))
    except Exception:
        pass


def _intent_claims_prompt(prompt: dict) -> bool:
    """是否有一条「本可以放行」的有效意图认领当前弹窗。

    认领了就说明正常确认链路正在处理（或马上处理），兜底必须让路，
    不能把用户/上层正想点的那个框抢先取消掉。
    """
    from . import elevate
    try:
        intent = elevate._load_intent()
        if not intent:
            return False
        cands = elevate._enumerate_candidates(intent)
        return bool(elevate.decide(prompt, intent, cands, consume=False).get("allow"))
    except Exception:
        return False


def _orphan_sweep(att: dict, attributed: bool, reason: str,
                  cfg: dict | None = None) -> dict | None:
    """宽限期盯桌面：确认框还在、又没人认领 → 截图留证后按 ESC 取消。

    调用时线程已贴在安全桌面（_wait_for_secure_desktop 里 SetThreadDesktop），
    直接枚举当前桌面即可；用户自己把弹窗点掉后这里会立刻读不到 UAC 特征并退出。
    返回 dismiss_orphan 的结果；没弹窗/被认领/超预算都返回 None。
    """
    from . import elevate
    cfg = cfg or load_config()
    orch = elevate.orphan_cfg(cfg)
    if not orch.get("enabled"):
        return None
    grace = float(orch.get("grace_s") or 12.0)
    budget = float(orch.get("sweep_s") or 20.0)
    trace = Trace("service_host")
    t0 = time.time()
    while time.time() - t0 < max(1.0, budget):
        prompt = _foreground_prompt()
        if not elevate._is_uac_prompt(prompt):
            trace.event("orphan.sweep", result="prompt_gone",
                        waited_s=round(time.time() - t0, 2))
            return None
        if _intent_claims_prompt(prompt):
            trace.event("orphan.sweep", result="claimed_by_intent")
            return None
        if time.time() - t0 >= grace:
            prompt["scope"] = "secure" if att.get("secure") else "default"
            prompt["desktop"] = att.get("name") or ""
            res = elevate.dismiss_orphan(prompt, reason=reason, attributed=attributed,
                                         cfg=cfg, desktop_ready=True)
            trace.event("orphan.sweep", result=res.get("code"),
                        dismissed=bool(res.get("ok")),
                        closed_ms=res.get("prompt_closed_ms"))
            return res
        time.sleep(0.4)
    trace.event("orphan.sweep", result="budget_out")
    return None


def _run_sentinel(lifetime_s: float) -> dict:
    """兜底哨兵（默认关闭，需 elevate.orphan.sentinel_enabled=true）。

    短命驻留（寿命由主循环给定）：只读地看输入桌面名，切到 winlogon 才 attach，
    attach 成功后交给 _orphan_sweep。没有有效意图认领的 UAC 框会被取消；
    第三方弹窗仍受 orphan.foreign 管辖，默认不碰。
    """
    from . import elevate
    trace = Trace("service_host")
    cfg = load_config()
    orch = elevate.orphan_cfg(cfg)
    if not orch.get("enabled") or orch.get("sentinel_enabled") is not True:
        return {"ok": False, "code": "SENTINEL_OFF", "sent": False}
    end = time.time() + max(5.0, float(lifetime_s))
    sweeps = 0
    while time.time() < end:
        h = ctypes.windll.user32.OpenInputDesktop(0, False, 0x01FF)
        secure = False
        if h:
            try:
                secure = _desktop_name(h).lower() == "winlogon"
            finally:
                ctypes.windll.user32.CloseDesktop(h)
        if secure:
            att = attach_input_desktop()
            sweeps += 1
            if not (att.get("ok") and att.get("secure")):
                trace.event("sentinel.attach_fail", err=att.get("error"))
                return {"ok": False, "code": "ATTACH_FAIL", "sweeps": sweeps}
            res = _orphan_sweep(att, False, reason="sentinel", cfg=cfg)
            if att.get("hdesk"):
                try:
                    ctypes.windll.user32.CloseDesktop(att["hdesk"])
                except Exception:
                    pass
            if res:
                return {"ok": bool(res.get("ok")), "code": res.get("code"),
                        "sweeps": sweeps, "result": res}
            # 线程已经贴在 winlogon 桌面上，继续轮询只会读到同一个桌面，退出等下一轮投放
            return {"ok": True, "code": "SENTINEL_NO_ACTION", "sweeps": sweeps}
        time.sleep(0.5)
    return {"ok": True, "code": "SENTINEL_IDLE", "sweeps": sweeps}


def _intent_claims_prompt(prompt: dict) -> bool:
    """是否有一条「本可以放行」的有效意图认领当前弹窗。

    认领了就说明正常确认链路正在处理（或马上处理），兜底必须让路，
    不能把用户/上层正想点的那个框抢先取消掉。
    """
    from . import elevate
    try:
        intent = elevate._load_intent()
        if not intent:
            return False
        cands = elevate._enumerate_candidates(intent)
        return bool(elevate.decide(prompt, intent, cands, consume=False).get("allow"))
    except Exception:
        return False


def _orphan_sweep(att: dict, attributed: bool, reason: str,
                  cfg: dict | None = None) -> dict | None:
    """宽限期盯桌面：确认框还在、又没人认领 → 截图留证后按 ESC 取消。

    调用时线程已贴在安全桌面（_wait_for_secure_desktop 里 SetThreadDesktop），
    直接枚举当前桌面即可；用户自己把弹窗点掉后这里会立刻读不到 UAC 特征并退出。
    返回 dismiss_orphan 的结果；没弹窗/被认领/超预算都返回 None。
    """
    from . import elevate
    cfg = cfg or load_config()
    orch = elevate.orphan_cfg(cfg)
    if not orch.get("enabled"):
        return None
    grace = float(orch.get("grace_s") or 12.0)
    budget = float(orch.get("sweep_s") or 20.0)
    trace = Trace("service_host")
    t0 = time.time()
    while time.time() - t0 < max(1.0, budget):
        prompt = _foreground_prompt()
        if not elevate._is_uac_prompt(prompt):
            trace.event("orphan.sweep", result="prompt_gone",
                        waited_s=round(time.time() - t0, 2))
            return None
        if _intent_claims_prompt(prompt):
            trace.event("orphan.sweep", result="claimed_by_intent")
            return None
        if time.time() - t0 >= grace:
            prompt["scope"] = "secure" if att.get("secure") else "default"
            prompt["desktop"] = att.get("name") or ""
            res = elevate.dismiss_orphan(prompt, reason=reason, attributed=attributed,
                                         cfg=cfg, desktop_ready=True)
            trace.event("orphan.sweep", result=res.get("code"),
                        dismissed=bool(res.get("ok")),
                        closed_ms=res.get("prompt_closed_ms"))
            return res
        time.sleep(0.4)
    trace.event("orphan.sweep", result="budget_out")
    return None


def _run_sentinel(lifetime_s: float) -> dict:
    """兜底哨兵（默认关闭，需 elevate.orphan.sentinel_enabled=true）。

    短命驻留（寿命由主循环给定）：只读地看输入桌面名，切到 winlogon 才 attach，
    attach 成功后交给 _orphan_sweep。没有有效意图认领的 UAC 框会被取消；
    第三方弹窗仍受 orphan.foreign 管辖，默认不碰。
    """
    from . import elevate
    trace = Trace("service_host")
    cfg = load_config()
    orch = elevate.orphan_cfg(cfg)
    if not orch.get("enabled") or orch.get("sentinel_enabled") is not True:
        return {"ok": False, "code": "SENTINEL_OFF", "sent": False}
    end = time.time() + max(5.0, float(lifetime_s))
    sweeps = 0
    while time.time() < end:
        h = ctypes.windll.user32.OpenInputDesktop(0, False, 0x01FF)
        secure = False
        if h:
            try:
                secure = _desktop_name(h).lower() == "winlogon"
            finally:
                ctypes.windll.user32.CloseDesktop(h)
        if secure:
            att = attach_input_desktop()
            sweeps += 1
            if not (att.get("ok") and att.get("secure")):
                trace.event("sentinel.attach_fail", err=att.get("error"))
                return {"ok": False, "code": "ATTACH_FAIL", "sweeps": sweeps}
            res = _orphan_sweep(att, False, reason="sentinel", cfg=cfg)
            if att.get("hdesk"):
                try:
                    ctypes.windll.user32.CloseDesktop(att["hdesk"])
                except Exception:
                    pass
            if res:
                return {"ok": bool(res.get("ok")), "code": res.get("code"),
                        "sweeps": sweeps, "result": res}
            # 线程已经贴在 winlogon 桌面上，继续轮询只会读到同一个桌面，退出等下一轮投放
            return {"ok": True, "code": "SENTINEL_NO_ACTION", "sweeps": sweeps}
        time.sleep(0.5)
    return {"ok": True, "code": "SENTINEL_IDLE", "sweeps": sweeps}


def _run_cancel(nonce: str | None, intent: dict) -> dict:
    """取消控制请求：切到安全桌面，截图，发 ESC（等价点「否」），再截一张。

    只做取消方向。HMAC/时效/nonce 校验不过就一条审计都不发键。
    """
    from . import elevate
    trace = Trace("service_host")
    v = elevate.verify_cancel(intent, consume=True)
    if not v.get("ok"):
        try:
            elevate._append_audit("orphan-cancel", str(v.get("code")),
                                  list(v.get("reasons") or []), {}, intent,
                                  extra={"cancel_mode": "manual"})
        except Exception:
            pass
        trace.event("cancel.deny", code=v.get("code"))
        # 过期/重放的请求也要吃掉，否则主循环会一直按 10s 周期重复投放
        try:
            elevate.consume_intent(intent.get("nonce"))
        except Exception:
            pass
        return {"ok": False, "code": v.get("code"), "sent": False,
                "reasons": v.get("reasons")}
    # nonce 一次性校验通过就立刻认领（删 request.json）：主循环每 10s 会重新投放
    # 同一个请求，不认领就会出现「第一个 helper 在等安全桌面、第二/三个 helper
    # 把同一个请求判成 REPLAYED」的重复动作。
    try:
        elevate.consume_intent(intent.get("nonce"))
    except Exception:
        pass
    if not _is_system():
        return {"ok": False, "code": "NOT_SYSTEM", "sent": False}

    att = _wait_for_secure_desktop()
    prompt = _foreground_prompt()
    prompt["scope"] = "secure" if att.get("secure") else "default"
    prompt["desktop"] = att.get("name") or ""
    trace.event("cancel.prompt", desktop=prompt["desktop"], scope=prompt["scope"],
                cls=str(prompt.get("class", ""))[:60], title=str(prompt.get("title", ""))[:60],
                pid=prompt.get("pid"), exe=str(prompt.get("exe", ""))[-40:])
    try:
        res = elevate.dismiss_orphan(prompt,
                                     reason=f"manual:{intent.get('reason', '')}",
                                     attributed=True,
                                     desktop_ready=bool(att.get("ok")),
                                     mode="manual")
    except BaseException as e:
        _helper_crash(e)
        return {"ok": False, "code": "CANCEL_CRASH", "sent": False,
                "error": f"{type(e).__name__}: {e}"}
    finally:
        if att.get("hdesk"):
            try:
                ctypes.windll.user32.CloseDesktop(att["hdesk"])
            except Exception:
                pass
    res["prompt"] = {k: prompt.get(k) for k in ("class", "title", "pid", "exe")}
    res["desktop"] = prompt["desktop"]
    res["scope"] = prompt["scope"]
    try:
        elevate.consume_intent(nonce)   # 控制请求用完即删，避免主循环重复投放
    except Exception:
        pass
    trace.event("cancel.done", ok=res.get("ok"), code=res.get("code"),
                closed_ms=res.get("prompt_closed_ms"))
    return res


def _run_helper(nonce: str | None) -> dict:
    from . import elevate
    trace = Trace("service_host")
    _intent0 = elevate._load_intent()
    if str((_intent0 or {}).get("mode") or "") == "cancel":
        # 取消控制请求走独立动作：不判定、不确认，只截图+ESC。
        return _run_cancel(nonce, _intent0)
    if str((_intent0 or {}).get("kind") or "") == "svc_exec":
        # 服务代跑通道：SYSTEM 身份执行表内 svc 动作，校验/审计/结果落盘由 svc_exec 负责。
        from . import svc_exec
        res = svc_exec.run_pending()
        trace.event("helper.svc_exec", code=res.get("code"), rc=res.get("rc"),
                    action=res.get("action"))
        return res
    if str((_intent0 or {}).get("mode") or "") == "jobs":
        # 作业通道：不碰安全桌面、不发任何按键，直接把队列里的作业跑掉。
        from . import jobs
        try:
            elevate.consume_intent(nonce)
        except Exception:
            pass
        res = jobs.drain()
        trace.event("helper.jobs", code=res.get("code"), ran=res.get("ran"))
        return res
    if str((_intent0 or {}).get("mode") or "") == "svc_exec":
        # 服务代跑通道：SYSTEM 身份执行表内 svc 动作，校验/审计/结果落盘由 svc_exec 负责。
        from . import svc_exec
        res = svc_exec.run_pending()
        trace.event("helper.svc_exec", code=res.get("code"), rc=res.get("rc"),
                    action=res.get("action"))
        return res
    att = _wait_for_secure_desktop()
    ts = time.strftime("%Y%m%d-%H%M%S")
    shot_dir = ROOT / "logs" / "secure-desktop"
    shot_before = None
    try:
        prompt = _foreground_prompt()
        prompt["nonce"] = nonce or ""
        prompt["desktop"] = att.get("name") or ""
        prompt["scope"] = "secure" if att.get("secure") else "default"
        trace.event("helper.prompt", desktop=prompt["desktop"], scope=prompt["scope"],
                    cls=prompt["class"][:60], title=prompt["title"][:60],
                    pid=prompt["pid"], exe=prompt["exe"][-40:])
        if att.get("secure"):
            shot_before = capture_desktop(shot_dir / f"{ts}-secure-before.png")
        res = elevate.confirm(prompt, desktop_ready=bool(att.get("ok")))
        res["desktop"] = att.get("name") or ""
        res["scope"] = prompt["scope"]
        res["prompt"] = {k: prompt.get(k) for k in ("class", "title", "pid", "exe")}
        # 先消费意图：马上要进兜底扫场（最长 30s+），留着 request.json 主循环会再投放
        # 一个 helper 抢同一个弹窗。intent 已被本轮判定过，删掉不影响结论。
        try:
            elevate.consume_intent(nonce)
        except Exception:
            pass
        if not res.get("ok") and att.get("secure"):
            # 判定拒绝（NO_MATCH / AMBIGUOUS / EXPIRED …）或者按键没生效时，
            # 弹窗还挂在安全桌面上没人管——这就是「一个弹窗挂几分钟」的根因。
            # 兜底：宽限 grace_s 后仍是同一个框、且没有有效意图认领，就截图 + ESC 取消。
            swept = _orphan_sweep(att, True, reason=f"confirm:{res.get('code')}")
            if swept:
                res["orphan"] = swept
        if res.get("ok") and res.get("sent"):
            # elevate.confirm() 内部已按"弹窗是否真的消失"判定过；这里只取结果留痕。
            closed_ms = res.get("prompt_closed_ms")
            res["prompt_closed_ms"] = closed_ms
            trace.event("confirm.sent", closed_after_ms=closed_ms,
                        keys=res.get("keys"), cls=prompt.get("class", "")[:60])
        if shot_before:
            res["shot_before"] = shot_before
            res["shot_after"] = capture_desktop(shot_dir / f"{ts}-secure-after.png")
        trace.event("helper.done", ok=res.get("ok"), code=res.get("code"),
                    desktop=res.get("desktop"), scope=res.get("scope"))
        return res
    except BaseException as e:  # noqa: BLE001 —— 兜住一切，先保证有证据
        _helper_crash(e)
        try:
            trace.event("helper.crash", err=f"{type(e).__name__}: {e}")
        except Exception:
            pass
        return {"ok": False, "code": "HELPER_CRASH", "sent": False,
                "error": f"{type(e).__name__}: {e}", "nonce": nonce}
    finally:
        # helper 负责消费意图：处理完（无论成功/拒绝）就删掉 request.json，
        # 避免主循环对同一 nonce 反复投放；nonce 已被换成新意图时不动。
        try:
            elevate.consume_intent(nonce)
        except Exception:
            pass
        if att.get("hdesk"):
            try:
                ctypes.windll.user32.CloseDesktop(att["hdesk"])
            except Exception:
                pass


# ---------------------------------------------------------------- 前台/入口
def _run_foreground() -> int:
    if not _is_system():
        env = envelope("service_host.run", {"system": False}, ok=False,
                       code="NOT_SYSTEM", msg="前台运行非 SYSTEM，拒绝投放 helper")
        emit(env)
        return 1
    stop_event = threading.Event()
    try:
        _service_loop(stop_event)
    except KeyboardInterrupt:
        stop_event.set()
    emit(envelope("service_host.run", {"system": True, "stopped": True}))
    return 0


def _arg_value(argv: list[str], flag: str) -> str | None:
    try:
        i = argv.index(flag)
        if i + 1 < len(argv):
            return argv[i + 1]
    except ValueError:
        pass
    return None


def cli(argv: list[str]) -> dict:
    """模块统一入口（供 cli.py 转发）。"""
    try:
        if "--run" in argv:
            code = _run_foreground()
            return envelope("service_host", {"exit": code}, ok=code == 0,
                            code=None if code == 0 else "NOT_SYSTEM")
        if "--helper" in argv:
            res = _run_helper(_arg_value(argv, "--nonce"))
            return envelope("service_host.helper", res, ok=bool(res.get("ok")),
                            code=None if res.get("ok") else res.get("code"))
        if "--sentinel" in argv:
            res = _run_sentinel(float(_arg_value(argv, "--lifetime") or 60))
            return envelope("service_host.sentinel", res, ok=bool(res.get("ok")),
                            code=None if res.get("ok") else res.get("code"))
        if "--sentinel" in argv:
            res = _run_sentinel(float(_arg_value(argv, "--lifetime") or 60))
            return envelope("service_host.sentinel", res, ok=bool(res.get("ok")),
                            code=None if res.get("ok") else res.get("code"))
        return envelope("service_host", {"service": SVC_NAME, "mode": "info"})
    except Exception as e:
        return envelope("service_host", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


def _run_as_service() -> int:
    """SCM 模式：真正向 SCM 报到并进入 SvcDoRun 主循环。

    直接调 servicemanager 而不是 win32serviceutil.HandleCommandLine——
    后者在 argv 只有脚本名时会打印用法就退出，SCM 那边只会看到 1053 超时。
    """
    import servicemanager
    servicemanager.Initialize()
    servicemanager.PrepareToHostSingle(_build_service_class())
    servicemanager.StartServiceCtrlDispatcher()
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--svc" in argv:
        try:
            return _run_as_service()
        except Exception as e:
            # 1063 = 不在服务控制管理器上下文（手工双击、终端里直接跑）
            emit(envelope("service_host", {"mode": "scm"}, ok=False, code="NOT_FROM_SCM",
                          msg=f"未由服务控制管理器启动（winerror={getattr(e, 'winerror', '')}）：{e}"))
            return 1
    if "--run" in argv:
        return _run_foreground()
    if "--helper" in argv:
        res = _run_helper(_arg_value(argv, "--nonce"))
        env = envelope("service_host.helper", res, ok=bool(res.get("ok")),
                       code=None if res.get("ok") else res.get("code"))
        emit(env)
        return 0 if res.get("ok") else 1
    if "--sentinel" in argv:
        res = _run_sentinel(float(_arg_value(argv, "--lifetime") or 60))
        emit(envelope("service_host.sentinel", res, ok=bool(res.get("ok")),
                      code=None if res.get("ok") else res.get("code")))
        return 0 if res.get("ok") else 1
    if "--sentinel" in argv:
        res = _run_sentinel(float(_arg_value(argv, "--lifetime") or 60))
        emit(envelope("service_host.sentinel", res, ok=bool(res.get("ok")),
                      code=None if res.get("ok") else res.get("code")))
        return 0 if res.get("ok") else 1
    # 其它参数（install/update/remove/debug 等）交给 pywin32 的标准命令处理
    import win32serviceutil
    try:
        win32serviceutil.HandleCommandLine(_build_service_class())
    except SystemExit as e:
        return int(e.code or 0)
    except Exception as e:
        emit(envelope("service_host", {"mode": "cli"}, ok=False, code="EXC",
                      msg=f"{type(e).__name__}: {e}"))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

