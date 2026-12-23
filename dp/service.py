# -*- coding: utf-8 -*-
"""SYSTEM 服务安装/启停/状态管理（QiaoshouSvc）。

约束：
- 默认不安装；install 必须 force=True 或 --yes 才执行（首次启用需显式确认）。
- 非管理员（标准令牌）不做破坏性尝试，直接返回 NEEDS_ELEVATION 并给出确切命令。
- 装成 LocalSystem + 自启（start= auto）+ 失败自动重启（restart/5s,10s,30s，日重置）。
  服务本体只做「读意图文件 → 投放 helper」，不做任何主动动作，故可常驻。
- 一键停用两档：disable（停服务并把启动类型改 disabled，保留安装）与 uninstall（停止 + 删除）。
- 不修改 UAC / EnableLUA / 任何系统安全策略；路径1 注册表声明只做检测，不写入。
"""
from __future__ import annotations

import argparse
import re
import subprocess
import time
import sys
from pathlib import Path

from .util import ROOT, envelope

# 历史标识，勿改（改了会断链）：系统服务名，已注册到 SCM
SVC_NAME = "QiaoshouSvc"
SVC_DESC = "巧手 Mindreach 安全桌面提权确认分发器（LocalSystem 常驻，崩溃自动重启）"
# 历史标识，勿改（改了会断链）：计划任务名
HELPER_TASK_NAME = "QiaoshouUacHelper"
# 失败重启：第一次 5s，第二次 10s，第三次起 30s；计数器每天重置
FAILURE_ACTIONS = "restart/5000/restart/10000/restart/30000"
FAILURE_RESET_S = "86400"

PYTHONW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
SCRIPT = ROOT / "dp" / "service_host.py"
REQUEST_FILE = ROOT / "data" / "elevate" / "request.json"

# sc.exe 状态码：0 成功；1060 服务不存在
SC_ERR_NOT_FOUND = 1060


def _dec(b: bytes) -> str:
    """控制台子进程输出解码：中文 Windows 上 sc.exe/schtasks 用 OEM 代码页(936)，
    直接按 utf-8 解会得到一片 U+FFFD（还会在 GBK 控制台 print 时炸掉）。"""
    if not b:
        return ""
    for enc in ("mbcs", "utf-8", "gbk"):
        try:
            return b.decode(enc)
        except Exception:
            continue
    return b.decode("utf-8", "replace")


def _sc(*args: str) -> dict:
    """包装 sc.exe；返回 {"rc": int, "out": str}，不抛异常。"""
    try:
        r = subprocess.run(["sc.exe", *args], capture_output=True, timeout=20)
        out = (_dec(r.stdout) + _dec(r.stderr)).strip()
        return {"rc": r.returncode, "out": out}
    except Exception as e:
        return {"rc": -1, "out": f"{type(e).__name__}: {e}"}


def _is_admin() -> bool:
    """当前进程是否真的提权（完整管理员令牌）。

    以 shell32.IsUserAnAdmin() 为准（它直接看 TokenElevation）；pywin32 的
    CheckTokenMembership 在部分环境（SID 解析异常/本地化账户名）会误报 False，
    曾导致已提权进程被当成标准令牌、安装恒返回 NEEDS_ELEVATION。保留 TokenElevation
    兜底，最后才回落 deny-only 判断。
    """
    try:
        import ctypes
        if ctypes.windll.shell32.IsUserAnAdmin():
            return True
        return False
    except Exception:
        pass
    try:
        import win32api
        import win32security
        tok = win32security.OpenProcessToken(win32api.GetCurrentProcess(),
                                             win32security.TOKEN_QUERY)
        return bool(win32security.GetTokenInformation(tok, win32security.TokenElevation))
    except Exception:
        return False


def _bin_path() -> str:
    """SCM 启动命令：必须**不带 --run**，而要带 --svc。

    `--run` 是前台自检路径（自己进主循环、不做 SCM 握手）；`--svc` 才走
    servicemanager.StartServiceCtrlDispatcher。若误用 --run，SCM 等不到握手会
    以 1053 超时失败；若干脆不带参数，pywin32 HandleCommandLine 只会打印用法后退出。
    """
    return f'"{PYTHONW}" -X utf8 "{SCRIPT}" --svc'


def _sc_query() -> dict:
    r = _sc("query", SVC_NAME)
    out = r["out"]
    if r["rc"] != 0 or "FAILED" in out:
        return {"installed": False, "state": "NOT_INSTALLED",
                "state_code": None,
                # 别把 SC 的英文原文直接丢给人看：这里给一句人话，
                # 原始输出留在 raw 里给排障用（服务名是内部标识，对外只说"巧手后台服务"）。
                "detail": "巧手后台服务未安装（不影响值守；装了才能开机就自动值班）",
                "service_name": SVC_NAME, "raw": out[:300]}
    state = "UNKNOWN"
    state_code = None
    for line in out.splitlines():
        if "STATE" in line:
            parts = line.split()
            if len(parts) >= 4:
                try:
                    state_code = int(parts[-2].strip(": "))
                except ValueError:
                    state_code = None
                state = parts[-1]
    return {"installed": True, "state": state, "state_code": state_code,
            "detail": out[:300]}


def _sc_qc() -> dict:
    """解析 sc qc：启动类型/运行账户/二进制路径。"""
    r = _sc("qc", SVC_NAME)
    out = r["out"]
    info: dict = {"raw": out[:600]}
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("START_TYPE"):
            tail = s.split(":", 1)[1].split()
            info["start_type"] = tail[-1] if tail else ""
        elif s.startswith("SERVICE_START_NAME"):
            info["account"] = s.split(":", 1)[1].strip()
        elif s.startswith("BINARY_PATH_NAME"):
            info["bin_path"] = s.split(":", 1)[1].strip()
    return info


def _sc_qfailure() -> dict:
    """解析 sc qfailure：失败恢复动作（用于自证崩溃重启已配置）。

    sc.exe 的枚举名会被系统语言本地化，中文 Windows 输出
    `重启动 -- 延迟 = 5000 微秒。`，所以这里同时匹配英文与中文单位，
    否则 CONFIG 明明生效也会被解析成"没配重启"。
    """
    r = _sc("qfailure", SVC_NAME)
    out = r["out"]
    info: dict = {"raw": out[:600],
                  "restarts": [int(m) for m in
                               re.findall(r"=\s*(\d+)\s*(?:millisecond|毫秒|微秒|秒)", out)
                               if m.isdigit()]}
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("RESET_PERIOD"):
            info["reset_period"] = s.split(":", 1)[1].strip()
    if info["restarts"]:
        info["restart"] = "; ".join(f"{ms}ms" for ms in info["restarts"])
    return info


def plan_install() -> dict:
    """只读规划：服务名、binPath、sc 命令、依赖与路径1 就绪度；不改系统。"""
    uia: dict = {}
    try:
        from . import elevate
        uia = elevate.detect_uiaccess()
    except Exception as e:
        uia = {"error": f"{type(e).__name__}: {e}"}

    sc_create = (f'sc.exe create {SVC_NAME} binPath= {_bin_path()} '
                 f'start= auto obj= LocalSystem')
    sc_desc = (f'sc.exe description {SVC_NAME} "{SVC_DESC}"')
    sc_failure = (f'sc.exe failure {SVC_NAME} reset= {FAILURE_RESET_S} '
                  f'actions= {FAILURE_ACTIONS}')
    return {
        "service": SVC_NAME,
        "display_name": SVC_DESC,
        "pythonw": str(PYTHONW),
        "script": str(SCRIPT),
        "bin_path": _bin_path(),
        "start_type": "auto",
        "account": "LocalSystem",
        "auto_restart": True,
        "failure_actions": FAILURE_ACTIONS,
        "commands": {"create": sc_create, "description": sc_desc,
                     "failure": sc_failure,
                     "disable": f"sc.exe config {SVC_NAME} start= disabled & sc.exe stop {SVC_NAME}",
                     "uninstall": f"sc.exe stop {SVC_NAME} & sc.exe delete {SVC_NAME}"},
        "requirements": [
            "管理员（提权）终端执行安装",
            "pywin32 已安装（win32serviceutil / win32service / win32event）",
            "服务以 LocalSystem 运行，session 0 隔离，按需把 helper 投放到活动 console session",
        ],
        "uia_access": uia,
    }


def install(force: bool = False, yes: bool = False) -> dict:
    """安装服务。标准令牌 → NEEDS_ELEVATION；未显式确认 → NEEDS_CONFIRM。"""
    plan = plan_install()
    if not _is_admin():
        env = envelope("service.install", ok=False, code="NEEDS_ELEVATION",
                       msg="当前为标准令牌（未提权），无法安装服务；请在管理员终端执行 commands.create")
        env["data"] = plan
        return env
    if not (force or yes):
        env = envelope("service.install", ok=False, code="NEEDS_CONFIRM",
                       msg="安装服务需显式确认（force=True 或 --yes）；未做任何改动")
        env["data"] = plan
        return env

    q = _sc_query()
    if q["installed"] and not force:
        return envelope("service.install", q, ok=False, code="ALREADY_INSTALLED",
                        msg="服务已存在；force=True 才覆盖安装")
    if q["installed"] and force:
        # 覆盖安装：先停再删；delete 后 SCM 有短暂"标记删除"窗口，重试 create 直到可用
        _sc("stop", SVC_NAME)
        for _ in range(20):
            if _sc_query()["installed"] is False:
                break
            _sc("delete", SVC_NAME)
            time.sleep(0.4)
        time.sleep(0.6)

    r1 = _sc("create", SVC_NAME, "binPath=", _bin_path(),
             "start=", "auto", "obj=", "LocalSystem")
    if r1["rc"] != 0:
        return envelope("service.install", {"sc_out": r1["out"]}, ok=False,
                        code="CREATE_FAIL", msg="sc.exe create 失败（未改动服务）")
    _sc("description", SVC_NAME, f'"{SVC_DESC}"')
    # 常驻：自启 + 崩溃重启（5s/10s/30s，日重置）。服务本体空闲时每 1s 只读一次意图文件。
    _sc("config", SVC_NAME, "start=", "auto")
    rf = _sc("failure", SVC_NAME, "reset=", FAILURE_RESET_S,
             "actions=", FAILURE_ACTIONS)
    return envelope("service.install", {
        "installed": True,
        "bin_path": _bin_path(),
        "start_type": "auto",
        "account": "LocalSystem",
        "auto_restart": True,
        "failure_rc": rf["rc"],
        "failure_out": rf["out"][:300],
        "sc_create": plan["commands"]["create"],
    })


def start() -> dict:
    if not _is_admin():
        return envelope("service.start", plan_install(), ok=False, code="NEEDS_ELEVATION",
                        msg="标准令牌无法启动服务；请在管理员终端执行 sc.exe start " + SVC_NAME)
    q = _sc_query()
    if not q["installed"]:
        return envelope("service.start", q, ok=False, code="NOT_INSTALLED",
                        msg="服务未安装，先执行 install")
    r = _sc("start", SVC_NAME)
    if r["rc"] != 0:
        return envelope("service.start", {"sc_out": r["out"]}, ok=False,
                        code="START_FAIL", msg="sc.exe start 失败")
    return envelope("service.start", {"started": True, "state": _sc_query()["state"]})


def stop() -> dict:
    q = _sc_query()
    if not q["installed"]:
        return envelope("service.stop", {"installed": False, "noop": True})
    if not _is_admin():
        return envelope("service.stop", q, ok=False, code="NEEDS_ELEVATION",
                        msg="标准令牌无法停止服务；请在管理员终端执行 sc.exe stop " + SVC_NAME)
    r = _sc("stop", SVC_NAME)
    if r["rc"] != 0:
        return envelope("service.stop", {"sc_out": r["out"]}, ok=False,
                        code="STOP_FAIL", msg="sc.exe stop 失败")
    return envelope("service.stop", {"stopped": True, "state": _sc_query()["state"]})


def _cleanup_intent_files() -> dict:
    """删除未决提权意图文件；密钥/审计/used 保留（审计链可追溯）。"""
    removed = False
    p = Path(REQUEST_FILE)
    if p.exists():
        try:
            p.unlink()
            removed = True
        except Exception:
            removed = False
    return {"request_removed": removed}


def _cleanup_helper_task() -> dict:
    """删除路径3 兜底 helper 计划任务（若有）；不存在视为幂等成功。"""
    q = subprocess.run(["schtasks", "/query", "/tn", HELPER_TASK_NAME],
                       capture_output=True, timeout=15)
    existed = q.returncode == 0
    if not existed:
        return {"existed": False, "removed": False}
    d = subprocess.run(["schtasks", "/delete", "/tn", HELPER_TASK_NAME, "/f"],
                       capture_output=True, timeout=15)
    return {"existed": True, "removed": d.returncode == 0, "out": _dec(d.stdout or d.stderr).strip()[:200]}


def uninstall() -> dict:
    """停服务 → 删服务 → 删意图文件 → 删 helper 计划任务；幂等。"""
    q = _sc_query()
    stopped = False
    deleted = False
    if q["installed"]:
        if not _is_admin():
            return envelope("service.uninstall", q, ok=False, code="NEEDS_ELEVATION",
                            msg="标准令牌无法删除服务；请在管理员终端执行 sc.exe delete " + SVC_NAME)
        rs = _sc("stop", SVC_NAME)
        stopped = True
        rd = _sc("delete", SVC_NAME)
        deleted = rd["rc"] == 0
    intent = _cleanup_intent_files()
    task = _cleanup_helper_task()
    return envelope("service.uninstall", {
        "installed": False,
        "was_installed": q["installed"],
        "stopped": stopped,
        "deleted": deleted,
        "intent": intent,
        "helper_task": task,
        "noop": not q["installed"] and not intent["request_removed"] and not task["existed"],
    })


def disable() -> dict:
    """一键停用（保留安装）：把启动类型改 disabled 并停服务，同时清未决意图。

    恢复只需 `svc enable`；彻底移除用 uninstall。两个动作都要管理员。
    """
    q = _sc_query()
    if not q["installed"]:
        return envelope("service.disable", {"installed": False, "noop": True})
    if not _is_admin():
        return envelope("service.disable", q, ok=False, code="NEEDS_ELEVATION",
                        msg=("标准令牌无法停用服务；请在管理员终端执行 "
                             f"sc.exe config {SVC_NAME} start= disabled 后 sc.exe stop {SVC_NAME}"))
    rc_cfg = _sc("config", SVC_NAME, "start=", "disabled")
    rc_stop = _sc("stop", SVC_NAME)
    intent = _cleanup_intent_files()
    return envelope("service.disable", {
        "start_type": "disabled",
        "config_rc": rc_cfg["rc"], "stop_rc": rc_stop["rc"],
        "state": _sc_query().get("state"), "intent": intent,
    }, msg="已停用：服务不再随开机启动，未决意图已清除；svc enable 可恢复")


def enable(start: bool = True) -> dict:
    """恢复启用：启动类型改回 auto（可选立即启动）。"""
    q = _sc_query()
    if not q["installed"]:
        return envelope("service.enable", {"installed": False}, ok=False,
                        code="NOT_INSTALLED", msg="服务未安装，先执行 install")
    if not _is_admin():
        return envelope("service.enable", q, ok=False, code="NEEDS_ELEVATION",
                        msg=(f"标准令牌无法改启动类型；请在管理员终端执行 "
                             f"sc.exe config {SVC_NAME} start= auto"))
    rc_cfg = _sc("config", SVC_NAME, "start=", "auto")
    rc_start = _sc("start", SVC_NAME) if start else {"rc": 0, "out": "skipped"}
    return envelope("service.enable", {
        "start_type": "auto", "config_rc": rc_cfg["rc"],
        "start_rc": rc_start["rc"], "state": _sc_query().get("state"),
    })


def status() -> dict:
    """服务状态（含启动类型/运行账户/失败恢复），任何异常都返回结构，不崩。"""
    try:
        q = _sc_query()
        if not q.get("installed"):
            return q
        q.update(_sc_qc())
        q.update(_sc_qfailure())
        return q
    except Exception as e:
        return {"installed": False, "state": "ERROR",
                "error": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------- CLI 入口
def cli(argv: list[str]) -> dict:
    parser = argparse.ArgumentParser(prog="svc", description="巧手 Mindreach SYSTEM 服务管理")
    sub = parser.add_subparsers(dest="action")
    sub.add_parser("plan")
    p_install = sub.add_parser("install")
    p_install.add_argument("--yes", action="store_true")
    p_install.add_argument("--force", action="store_true")
    sub.add_parser("start")
    sub.add_parser("stop")
    sub.add_parser("disable")
    p_enable = sub.add_parser("enable")
    p_enable.add_argument("--no-start", action="store_true")
    sub.add_parser("uninstall")
    sub.add_parser("status")

    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return envelope("service", ok=False, code="BAD_ARGS", msg=f"参数解析退出 {e.code}")

    try:
        if args.action == "plan":
            return envelope("service.plan", plan_install())
        if args.action == "install":
            return install(force=args.force, yes=args.yes)
        if args.action == "start":
            return start()
        if args.action == "stop":
            return stop()
        if args.action == "disable":
            return disable()
        if args.action == "enable":
            return enable(start=not getattr(args, "no_start", False))
        if args.action == "uninstall":
            return uninstall()
        if args.action == "status":
            return envelope("service.status", status())
        return envelope("service", ok=False, code="BAD_OP", msg=f"未知动作 {args.action}")
    except Exception as e:
        return envelope("service", ok=False, code="EXC", msg=f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    out = cli(sys.argv[1:])
    from .util import emit
    emit(out)
    sys.exit(0 if out.get("ok") else 1)

