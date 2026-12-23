# -*- coding: utf-8 -*-
"""部署前环境体检（E01–E17，只读）。

设计依据：docs/部署与配置界面-设计v1.md §2。
单一事实源：本文件里的 CHECKS 表同时被 `dp env scan`（体检）与 `dp env fix`（修复）使用，
修复只能修表里 `fixable=True` 的项，且每个修复动作都写 logs/install_actions.jsonl 审计。

只读原则：scan 不写系统任何位置（除自身 logs 目录）；真正的写探针在 `dp env verify`。
"""
from __future__ import annotations

import ctypes
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOGDIR = ROOT / "logs"
LOGDIR.mkdir(parents=True, exist_ok=True)
REPORT_PATH = LOGDIR / "env_report.json"
HISTORY_PATH = LOGDIR / "env_scan_history.jsonl"
ACTIONS_PATH = LOGDIR / "install_actions.jsonl"

# 判定口径（改这里就同时改体检与修复的口径）
MIN_BUILD = 17763          # Win10 1809
DISK_MIN_SYSTEM_GB = 3.0   # 系统盘
DISK_MIN_INSTALL_GB = 2.0  # 安装盘
SERVE_PORT = 8731          # 控制台本地 API 端口（被占则 +1）
NET_HOSTS = [("api.siliconflow.cn", 443), ("open.bigmodel.cn", 443)]

AV_PROCS = {
    "HipsMain": "火绒", "HipsTray": "火绒", "HipsDaemon": "火绒", "usysdiag": "火绒",
    "360tray": "360安全卫士", "ZhuDongFangYu": "360安全卫士", "360sd": "360杀毒",
    "QMDLWatcher": "腾讯电脑管家", "QQPCrtp": "腾讯电脑管家",
    "MsMpEng": "Microsoft Defender",
}

NETFX_NAMES = [
    (528040, "4.8"), (528372, "4.8"), (533320, "4.8.1"), (533325, "4.8.1"),
]


# ------------------------------------------------------------------ 基础工具
def _dec(b: bytes) -> str:
    """Windows 控制台程序（sc/tasklist/schtasks）走 OEM 码页，直接 text=True 会让读线程崩掉。"""
    for enc in ("mbcs", "cp936", "utf-8"):
        try:
            return b.decode(enc)
        except Exception:
            continue
    return b.decode("utf-8", errors="replace")


def _ps(cmd: str, timeout: int = 20) -> str:
    """跑一条 PowerShell 只读查询，失败返回空串（体检不能被单点拖死）。"""
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                           capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return _dec(p.stdout or b"").strip()
    except Exception:
        return ""


def _reg(path: str, name: str = "", hive=0x80000002):
    """读注册表（默认 HKLM）；返回字符串值，缺失返回 None。"""
    try:
        import winreg
        root = {0x80000001: winreg.HKEY_CURRENT_USER, 0x80000002: winreg.HKEY_LOCAL_MACHINE}[hive]
        with winreg.OpenKey(root, path) as k:
            if not name:
                return True
            v, _ = winreg.QueryValueEx(k, name)
            return v
    except Exception:
        return None


def _osv() -> dict:
    v = {}
    try:
        v["product"] = _reg(r"SOFTWARE\Microsoft\Windows NT\CurrentVersion", "ProductName")
        v["display"] = _reg(r"SOFTWARE\Microsoft\Windows NT\CurrentVersion", "DisplayVersion")
        v["build"] = int(_reg(r"SOFTWARE\Microsoft\Windows NT\CurrentVersion", "CurrentBuildNumber") or 0)
        v["ubr"] = _reg(r"SOFTWARE\Microsoft\Windows NT\CurrentVersion", "UBR")
    except Exception:
        pass
    v["arch"] = platform.machine()
    v["version"] = platform.version()
    return v


def _is_admin() -> tuple[bool, bool]:
    """(是否已在提权上下文, 是否属于 Administrators 组)。"""
    elevated = False
    try:
        adv = ctypes.windll.advapi32
        k32 = ctypes.windll.kernel32
        h = ctypes.c_void_p()
        if adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(h)):
            val = ctypes.c_int(0)
            n = ctypes.c_ulong(0)
            # TokenElevation = 20
            if adv.GetTokenInformation(h, 20, ctypes.byref(val), ctypes.sizeof(val), ctypes.byref(n)):
                elevated = bool(val.value)
            k32.CloseHandle(h)
    except Exception:
        pass
    in_group = False
    try:
        out = _ps("whoami /groups /fo csv")
        in_group = "S-1-5-32-544" in out
    except Exception:
        pass
    return elevated, in_group


def _uia_access_token() -> bool:
    """当前进程 token 是否带 UIAccess 标记（TokenUIAccess=26）。"""
    try:
        adv, k32 = ctypes.windll.advapi32, ctypes.windll.kernel32
        h = ctypes.c_void_p()
        if adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(h)):
            val = ctypes.c_int(0)
            n = ctypes.c_ulong(0)
            ok = adv.GetTokenInformation(h, 26, ctypes.byref(val), ctypes.sizeof(val), ctypes.byref(n))
            k32.CloseHandle(h)
            return bool(ok and val.value)
    except Exception:
        pass
    return False


def _exe_version(p: str) -> str | None:
    try:
        out = _ps(f"(Get-Item -LiteralPath '{p}' -EA SilentlyContinue).VersionInfo.ProductVersion")
        return out or None
    except Exception:
        return None


def _proc_names() -> set[str]:
    try:
        out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True,
                             timeout=20,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        txt = _dec(out or b"")
        return {ln.split(",")[0].strip('"').rsplit(".", 1)[0] for ln in txt.splitlines() if ln.strip()}
    except Exception:
        return set()


def _disk(p: str) -> tuple[float, float]:
    try:
        u = shutil.disk_usage(p)
        return u.free / (1024 ** 3), u.total / (1024 ** 3)
    except Exception:
        return (-1.0, -1.0)


def _tcp_ok(host: str, port: int, timeout: float = 2.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _port_free(port: int) -> bool:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _uninstalls() -> list[dict]:
    """三处卸载项（HKLM 64 / HKLM 32 / HKCU）里搜 Qiaoshou。"""
    try:
        import winreg
    except Exception:
        return []
    found = []
    targets = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, path in targets:
        try:
            with winreg.OpenKey(hive, path) as k:
                for i in range(winreg.QueryInfoKey(k)[0]):
                    try:
                        sub = winreg.EnumKey(k, i)
                        with winreg.OpenKey(hive, path + "\\" + sub) as sk:
                            name = winreg.QueryValueEx(sk, "DisplayName")[0]
                            if "qiaoshou" in str(name).lower():  # 历史标识，勿改（改了会断链）：卸载项探测匹配串
                                ver = None
                                try:
                                    ver = winreg.QueryValueEx(sk, "DisplayVersion")[0]
                                except Exception:
                                    pass
                                found.append({"hive": "HKLM" if hive == winreg.HKEY_LOCAL_MACHINE else "HKCU",
                                              "key": sub, "name": name, "version": ver,
                                              "where": "WOW6432Node" if "WOW6432Node" in path else "native"})
                    except Exception:
                        continue
        except Exception:
            continue
    return found


# ------------------------------------------------------------------ 单项检查
def chk_os() -> dict:
    v = _osv()
    b = v.get("build") or 0
    ok = b >= MIN_BUILD and v.get("arch") in ("AMD64", "x86_64", "ARM64")
    return {
        "status": "ok" if ok else "fail",
        "detail": f"{v.get('product') or '?'} build {b}.{v.get('ubr') or '?'} {v.get('arch')} （{v.get('display') or '?'}）",
        "evidence": v,
        "hint": "" if ok else f"需要 Windows 10 1809(build {MIN_BUILD})+ x64；当前 build {b}",
        "fixable": False,
    }


def chk_admin() -> dict:
    elevated, in_group = _is_admin()
    if elevated:
        st, msg = "ok", "当前进程已提权（管理员）"
    elif in_group:
        st, msg = "warn", "属于 Administrators 组但当前未提权：装服务/写 HKLM 时需要提权"
    else:
        st, msg = "warn", "标准用户（不在 Administrators 组）：可装到当前用户目录，服务与 L3 不可用"
    return {"status": st, "detail": msg, "evidence": {"elevated": elevated, "in_administrators": in_group},
            "hint": "向导第 4 步会一次性请求 UAC；不点也能装（装到当前用户，功能受限）", "fixable": False}


def chk_python() -> dict:
    ver = platform.python_version()
    exe = sys.executable
    path_py = shutil.which("python")
    # 安装态：安装目录旁的 runtime\python.exe（内嵌运行时）
    cands = [ROOT.parent / "runtime" / "python.exe", ROOT / "runtime" / "python.exe",
             Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Qiaoshou" / "runtime" / "python.exe"]  # 历史标识，勿改（改了会断链）：安装目录路径
    embedded = next((str(p) for p in cands if p.exists()), None)
    ok = ver.startswith("3.12") or ver.startswith("3.1")
    return {"status": "ok" if ok else "warn",
            "detail": f"当前解释器 {ver} @ {exe}" + (f"；内嵌 runtime: {embedded}" if embedded else "；未发现内嵌 runtime（开发态正常）"),
            "evidence": {"version": ver, "exe": exe, "path_python": path_py, "embedded_runtime": embedded,
                         "venv": sys.prefix},
            "hint": "目标机不需要预装 Python：安装包自带内嵌 runtime", "fixable": False}


def chk_vcredist() -> dict:
    x64 = {"installed": _reg(r"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64", "Installed"),
           "version": _reg(r"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64", "Version")}
    x86 = {"installed": _reg(r"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x86", "Installed"),
           "version": _reg(r"SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x86", "Version")}
    dlls = {}
    for name in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll"):
        p = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / name
        dlls[name] = p.exists()
    # 只读判定：注册表有 或 关键 DLL 在 → 视为满足（DLL 常常由其它软件带入，注册表却可能是空的）
    present = bool(x64.get("installed")) or all(dlls.values()) or bool(dlls.get("vcruntime140.dll"))
    return {"status": "ok" if present else "warn",
            "detail": (f"x64 注册表 Installed={x64.get('installed')} Version={x64.get('version')}；"
                       f"System32 DLL: " + ", ".join(f"{k}={'有' if v else '缺'}" for k, v in dlls.items())),
            "evidence": {"x64": x64, "x86": x86, "dlls": dlls, "verdict_by": "registry_or_dll"},
            "hint": "" if present else "缺 VC++ 2015–2022 x64：dp env fix 会静默安装（包内离线优先，其次 winget）",
            "fixable": True}


def chk_webview2() -> dict:
    keys = {
        "HKLM64": _reg(r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}", "pv"),
        "HKLM32": _reg(r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}", "pv"),
        "HKCU": _reg(r"Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}", "pv",
                     hive=0x80000001),
    }
    exe = None
    base = Path(r"C:\Program Files (x86)\Microsoft\EdgeWebView\Application")
    if base.exists():
        for d in sorted(base.iterdir(), reverse=True):
            e = d / "msedgewebview2.exe"
            if e.exists():
                exe = str(e)
                break
    present = bool(exe or any(keys.values()))
    return {"status": "ok" if present else "warn",
            "detail": f"WebView2 " + (f"已装（{exe}）" if exe else "注册表: " + json.dumps(keys, ensure_ascii=False)),
            "evidence": {"registry": keys, "exe": exe},
            "hint": "控制台 v1 不依赖 WebView2（WinForms on .NET Framework 4.8）；缺失时 fix 会装 Evergreen 运行时（离线>winget>联网）",
            "fixable": True}


def chk_edge() -> dict:
    p = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    ver = _exe_version(p) if Path(p).exists() else None
    progid = _reg(r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice", "ProgId",
                  hive=0x80000001)
    return {"status": "ok" if ver else "warn",
            "detail": f"Edge {'v' + ver if ver else '未装'}；默认浏览器 ProgId={progid or '?'}",
            "evidence": {"edge_version": ver, "default_progid": progid},
            "hint": "浏览器类 L1 剧本依赖较新键位；版本过低会提示但不自动升级", "fixable": False}


def chk_disk() -> dict:
    sysdrive = os.environ.get("SystemDrive", "C:") + "\\"
    instdrive = str(ROOT.drive) + "\\" if ROOT.drive else sysdrive
    f1, t1 = _disk(sysdrive)
    f2, t2 = _disk(instdrive) if instdrive.lower() != sysdrive.lower() else (f1, t1)
    ok = f1 >= DISK_MIN_SYSTEM_GB and f2 >= DISK_MIN_INSTALL_GB
    return {"status": "ok" if ok else "fail",
            "detail": f"系统盘 {sysdrive} 剩 {f1:.1f}GB/{t1:.1f}GB；安装盘 {instdrive} 剩 {f2:.1f}GB/{t2:.1f}GB"
                      f"（阈值 {DISK_MIN_SYSTEM_GB}/{DISK_MIN_INSTALL_GB}GB）",
            "evidence": {"system": {"free_gb": round(f1, 1), "total_gb": round(t1, 1)},
                         "install": {"free_gb": round(f2, 1), "total_gb": round(t2, 1)}},
            "hint": "" if ok else "磁盘不足：请清理或换安装位置（本工具不删任何文件）", "fixable": False}


def chk_dotnet() -> dict:
    rel = _reg(r"SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full", "Release")
    try:
        rel = int(rel) if rel else 0
    except Exception:
        rel = 0
    name = "未知"
    for num, n in NETFX_NAMES:
        if rel >= num:
            name = n
    runtimes = _ps("dotnet --list-runtimes") if shutil.which("dotnet") else ""
    fx_ok = rel >= 528040       # 4.8
    return {"status": "ok" if fx_ok else "warn",
            "detail": f".NET Framework {name}（Release={rel}）" +
                      (f"；独立运行时: {len(runtimes.splitlines())} 项" if runtimes else "；无 dotnet CLI（不影响）"),
            "evidence": {"netfx_release": rel, "netfx_name": name, "dotnet_runtimes": runtimes.splitlines()},
            "hint": "控制台用 .NET Framework 4.8 + csc，Win10/11 内建，无需额外安装；.NET 8 只在可选皮肤时需要",
            "fixable": False}


def chk_installed() -> dict:
    found = _uninstalls()
    dirs = {}
    # 历史标识，勿改（改了会断链）：安装目录探测路径
    for label, p in (("user", Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Qiaoshou"),
                     ("dev-root", ROOT),
                     ("d-apps", Path(r"D:\Apps\Qiaoshou"))):
        if p.exists():
            vp = p / "dp" / "util.py"
            ver = None
            if vp.exists():
                try:
                    for line in vp.read_text(encoding="utf-8-sig").splitlines():
                        if line.startswith("VERSION ="):
                            ver = line.split("=", 1)[1].strip().strip('"')
                            break
                except Exception:
                    pass
            dirs[label] = {"path": str(p), "version": ver}
    svc = _ps("sc.exe qc QiaoshouSvc")  # 历史标识，勿改（改了会断链）：服务名
    img = ""
    for line in svc.splitlines():
        if "BINARY_PATH_NAME" in line.upper():
            img = line.split(":", 1)[-1].strip()
    dev_mode = bool(img) and ("\\_cache\\" not in img) and ("d:\\apps\\qiaoshou" in img.lower() or  # 历史标识，勿改（改了会断链）：开发目录探测串
                                                           (".venv" in img.lower()))
    if not found and (dirs or img):
        st = "warn"
        hint = ("已装但无卸载项：本机服务指向开发目录"
                f"（{img or '?'}），属开发态注册；用安装器实装会写 HKCU 卸载项") if dev_mode else \
               "已装但无卸载项：卸载入口缺失，建议重跑安装器修装"
    else:
        st = "ok"
        hint = "同版本→修装；低版本→升级并备份 config/logs；高版本→拒绝降级"
    return {"status": st,
            "detail": (f"卸载项 {len(found)} 条" + (f"（{found[0]['name']} {found[0]['version']}）" if found else "")
                       + f"；目录 {', '.join(k + '=' + (v.get('version') or '?') for k, v in dirs.items()) if dirs else '无'}"
                       + ("；服务指向开发目录（开发态）" if dev_mode else "")),
            "evidence": {"uninstall_entries": found, "dirs": dirs, "service_image": img, "dev_mode": dev_mode},
            "hint": hint, "fixable": False}


def chk_service() -> dict:
    q = _ps("sc.exe query QiaoshouSvc")  # 历史标识，勿改（改了会断链）：服务名
    qc = _ps("sc.exe qc QiaoshouSvc")  # 历史标识，勿改（改了会断链）：服务名
    if "1060" in q or "FAILED" in q.upper() and "1060" in q:
        return {"status": "warn", "detail": "后台服务未安装（巧手后台服务 QiaoshouSvc 不存在）",  # 服务名是内部标识，勿改：改了会断链
                "evidence": {"query": q[:400]}, "hint": "dp env fix 可注册服务（需提权）；不提权则回落仅当前用户启动",
                "fixable": True}
    running = "RUNNING" in q.upper()
    start = ""
    for line in qc.splitlines():
        if "START_TYPE" in line.upper():
            start = line.split(":", 1)[-1].strip()
    return {"status": "ok" if running else "warn",
            "detail": f"巧手后台服务（QiaoshouSvc）{'运行中' if running else '未运行'}；启动类型={start or '?'}",  # 服务名是内部标识，勿改
            "evidence": {"query": q[:400], "qc_start": start},
            "hint": "" if running else "可 dp env fix --apply 启动服务，或控制台 P7 手动重启",
            "fixable": True}


def chk_uia() -> dict:
    elevated, _ = _is_admin()
    uia = _uia_access_token()
    loc = str(ROOT)
    under_pf = loc.lower().startswith(("c:\\program files", "c:\\program files (x86)"))
    policy = _reg(r"SOFTWARE\Policies\Microsoft\Windows\UIAccess") if False else None  # 占位，键名随系统版本变
    st = "ok" if uia else ("warn" if elevated else "warn")
    reasons = []
    if not uia:
        reasons.append("当前进程无 UIAccess 标记")
    if not elevated:
        reasons.append("未提权（L3 需要提权）")
    if not under_pf:
        reasons.append("安装目录不在 Program Files（UIAccess 要求签名+受保护目录）")
    return {"status": st,
            "detail": ("UIAccess 可用" if uia else "UIAccess 不可用：") + ("；".join(reasons) if reasons else ""),
            "evidence": {"uia_token": uia, "elevated": elevated, "install_dir": loc, "under_program_files": under_pf},
            "hint": "L3 需要「签名 + 装在 Program Files + 提权」三件齐；不齐则拒绝升 L3，只提示不自动改组策略",
            "fixable": False}


def chk_av() -> dict:
    procs = _proc_names()
    hit = sorted({AV_PROCS[p] for p in procs if p in AV_PROCS})
    defender_rtp = None
    if "MsMpEng" in procs:
        out = _ps("(Get-MpComputerStatus).RealTimeProtectionEnabled")
        defender_rtp = out.strip().lower().startswith("true")
    sc2 = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall") as _:
            pass
    except Exception:
        pass
    # SecurityCenter2 注册的杀软（只读）
    try:
        out = _ps("Get-CimInstance -Namespace root/SecurityCenter2 -ClassName AntiVirusProduct | "
                  "Select-Object -Expand displayName")
        sc2 = [x for x in out.splitlines() if x.strip()]
    except Exception:
        pass
    return {"status": "warn" if hit else "ok",
            "detail": f"检测到杀软: {', '.join(hit) if hit else '无'}" +
                      (f"；Defender 实时保护={defender_rtp}" if defender_rtp is not None else "") +
                      (f"；SecurityCenter2: {', '.join(sc2)}" if sc2 else ""),
            "evidence": {"processes_hit": hit, "defender_rtp": defender_rtp, "security_center": sc2,
                         "probe": "skipped（写探针在 dp env verify 里做，scan 保持只读）"},
            "hint": "杀软只教不改：dp env fix 会生成白名单指引文件，绝不会自动改杀软设置",
            "fixable": True}


def chk_autostart() -> dict:
    run = _reg(r"Software\Microsoft\Windows\CurrentVersion\Run", "Qiaoshou", hive=0x80000001)  # 历史标识，勿改（改了会断链）：注册表 Run 值名
    tasks = _ps("schtasks /query /fo csv /nh 2>$null | findstr /i qiaoshou")  # 历史标识，勿改（改了会断链）：计划任务探测串
    policy = _reg(r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\Explorer", "NoRun")
    return {"status": "ok" if (run or tasks) else "warn",
            "detail": f"Run 键={'已写' if run else '未写'}；计划任务={'命中' if tasks else '无'}；NoRun 策略={policy or '未设'}",
            "evidence": {"run_value": run, "schtasks": tasks[:300], "no_run_policy": policy},
            "hint": "未配置开机自启：dp env fix 会写 HKCU Run（不需提权）", "fixable": True}


def chk_network() -> dict:
    res = {f"{h}:{p}": _tcp_ok(h, p) for h, p in NET_HOSTS}
    prox = {"enable": _reg(r"Software\Microsoft\Windows\CurrentVersion\Internet Settings", "ProxyEnable",
                           hive=0x80000001),
            "server": _reg(r"Software\Microsoft\Windows\CurrentVersion\Internet Settings", "ProxyServer",
                           hive=0x80000001)}
    reach = any(res.values())
    return {"status": "ok" if reach else "warn",
            "detail": "连通性: " + ", ".join(f"{k}={'通' if v else '不通'}" for k, v in res.items()) +
                      f"；系统代理={'开' if prox.get('enable') else '关'}" +
                      (f"（{prox.get('server')}）" if prox.get("server") else ""),
            "evidence": {"tcp": res, "proxy": prox},
            "hint": "不通只能跑 L0（纯规则、零出网）；不自动改代理", "fixable": False}


def chk_encoding() -> dict:
    acp = _reg(r"SYSTEM\CurrentControlSet\Control\Nls\CodePage", "ACP")
    utf8beta = _reg(r"SYSTEM\CurrentControlSet\Control\Nls\CodePage", "utf8")
    return {"status": "ok",
            "detail": f"系统 ACP={acp or '?'}（936=简体中文 GBK）；UTF-8 beta(ACP 层)={utf8beta or '未设'}",
            "evidence": {"acp": acp, "utf8_beta": utf8beta},
            "hint": "程序内部统一 -X utf8，中文路径不受 ACP 影响", "fixable": False}


def chk_port() -> dict:
    base = SERVE_PORT
    port = None
    for i in range(0, 12):
        if _port_free(base + i):
            port = base + i
            break
    return {"status": "ok" if port else "fail",
            "detail": f"控制台 API 建议端口 {port if port else '无空端口'}（基准 {base}）",
            "evidence": {"chosen": port, "base": base},
            "hint": "" if port else "8731–8742 都被占用：控制台会提示换端口", "fixable": False}


def chk_session() -> dict:
    rdp = False
    try:
        rdp = bool(ctypes.windll.user32.GetSystemMetrics(0x1000))  # SM_REMOTESESSION
    except Exception:
        pass
    sess = os.environ.get("SESSIONNAME", "")
    return {"status": "ok",
            "detail": f"会话={sess or '?'}；RDP={'是' if rdp else '否'}",
            "evidence": {"rdp": rdp, "sessionname": sess},
            "hint": "RDP 下截图/输入行为不同，L1 视觉剧本需知会", "fixable": False}


CHECKS = [
    ("E01", "Windows 版本/位数", chk_os),
    ("E02", "管理员权限", chk_admin),
    ("E03", "Python 版本与路径", chk_python),
    ("E04", "VC++ 运行库", chk_vcredist),
    ("E05", "WebView2", chk_webview2),
    ("E06", "Edge/浏览器版本", chk_edge),
    ("E07", "磁盘剩余", chk_disk),
    ("E08", ".NET 版本", chk_dotnet),
    ("E09", "是否已装巧手 Mindreach", chk_installed),
    ("E10", "服务状态", chk_service),
    ("E11", "UIAccess 探针", chk_uia),
    ("E12", "杀软拦截判定", chk_av),
    ("E13", "自启/计划任务", chk_autostart),
    ("E14", "网络与代理", chk_network),
    ("E15", "编码与语言", chk_encoding),
    ("E16", "端口占用", chk_port),
    ("E17", "会话类型", chk_session),
]


# ------------------------------------------------------------------ 对外接口
def scan(write: bool = True) -> dict:
    t0 = time.time()
    checks = []
    for cid, name, fn in CHECKS:
        try:
            r = fn()
        except Exception as e:
            r = {"status": "warn", "detail": f"检查异常: {type(e).__name__}: {e}", "evidence": {},
                 "hint": "该项检测失败，不影响其它项", "fixable": False}
        c = {"id": cid, "name": name, **r}
        checks.append(c)
    summary = {
        "ok": sum(1 for c in checks if c["status"] == "ok"),
        "warn": sum(1 for c in checks if c["status"] == "warn"),
        "fail": sum(1 for c in checks if c["status"] == "fail"),
        "total": len(checks),
    }
    verdict = "blocked" if summary["fail"] else ("ready_with_warnings" if summary["warn"] else "ready")
    report = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "host": platform.node(),
              "user": os.environ.get("USERNAME"), "root": str(ROOT),
              "thresholds": {"min_build": MIN_BUILD, "disk_min_gb": [DISK_MIN_SYSTEM_GB, DISK_MIN_INSTALL_GB]},
              "summary": summary, "verdict": verdict, "checks": checks,
              "ms": round((time.time() - t0) * 1000)}
    if write:
        REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        with HISTORY_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": report["ts"], "verdict": verdict, "summary": summary},
                               ensure_ascii=False) + "\n")
    return report


def report_json() -> dict:
    try:
        return json.loads(REPORT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return scan(write=True)


def append_action(rec: dict) -> None:
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **rec}
    with ACTIONS_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def human(report: dict) -> str:
    icon = {"ok": "OK ", "warn": "WARN", "fail": "FAIL"}
    lines = [f"巧手 Mindreach 环境体检 {report['ts']}  {report['host']}",
             f"结论: {report['verdict']}  (ok={report['summary']['ok']} warn={report['summary']['warn']} "
             f"fail={report['summary']['fail']} / {report['summary']['total']})"]
    for c in report["checks"]:
        lines.append(f" {icon[c['status']]} {c['id']} {c['name']}: {c['detail']}")
        if c["status"] != "ok" and c.get("hint"):
            lines.append(f"       → {c['hint']}")
    return "\n".join(lines)
