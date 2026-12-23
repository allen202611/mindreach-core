# -*- coding: utf-8 -*-
"""无人值守的"活着"能力：自启链路、看门狗、开机自检、每日摘要、网络唤醒。

一条主线：
  开机 → 登录项（HKCU Run / 启动文件夹）拉起自检进程 → 自检回一句"我回来了"
        → 每 5 分钟看门狗确认还活着（进程在 + 心跳新鲜；死了/僵死才拉起）
        → 拉起前先查实例（命令行指纹），已有不重复堆叠；拉起后回读心跳证明才算成功
        → 每天固定时间发一条健康摘要（不看电脑也知道它活着）
        → 睡眠/断电后靠 WOL 或 RTC 定时唤醒回来

为什么用计划任务而不是常驻父进程：
  常驻父进程自己也会死，而且用户重启就没了。计划任务由系统托管，
  重启后还在，也不占内存。代价是最小间隔 1 分钟，对"5 分钟一次"完全够。

本轮闭环（line31）三组判据，status() 分字段说清：
  alive             : 是否有命令行匹配本工程的轮询进程；
  heartbeat_age_s   : 心跳文件距今秒数（缺失/不可读为 None）；
  stale             : 判为需要处置（进程死 / 心跳缺失 / 心跳超期）。

安全与边界：
  - 睡眠/重启一律不在这里直接做（会切断自己的通道），只做"定时唤醒兜底"；
  - 不碰 BIOS。AC 断电恢复是 BIOS 的开关，软件侧只做"回来之后自检 + 报告"；
  - 计划任务/注册表本轮**只读校验 + 生成命令**，真注册留给带管理员的收尾脚本；
  - 所有动作写 logs/boot.jsonl，回执里带时间戳。
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET

from .util import LOGDIR, ROOT, envelope
from .i18n import t

PY = str(ROOT / ".venv" / "Scripts" / "python.exe")
PYW = str(ROOT / ".venv" / "Scripts" / "pythonw.exe")
START_VBS = str(ROOT / "tools" / "start_poller.vbs")
LOG = LOGDIR / "boot.jsonl"
EXPIRY_FLAG = ROOT / "data" / "im" / "session_expired.json"

TASK_BOOT = "巧手-开机自启"
TASK_CHECK = "巧手-开机自检"
TASK_WATCH = "巧手-看门狗"
TASK_DIGEST = "巧手-每日摘要"
TASK_WAKE = "巧手-定时唤醒"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "巧手"
BOOT_VBS = str(ROOT / "tools" / "boot_start.vbs")

#: 轮询进程心跳文件（JSON，只留最新）。mtime 超 HEARTBEAT_GRACE_S 未刷新即判僵死。
HEARTBEAT_FILE = LOGDIR / "poller-heartbeat.json"
#: 心跳宽限秒数：看门狗 5 分钟一轮，这里留 1 倍冗余；心跳在窗口内刷新才算新鲜。
HEARTBEAT_GRACE_S = 300.0
#: 拉起后回读心跳的等待上限 / 轮询间隔（秒）。
PULL_UP_CONFIRM_TIMEOUT_S = 12.0
PULL_UP_POLL_INTERVAL_S = 1.0

#: 本轮纳入只读核验的计划任务名。
TASK_ALL = (TASK_BOOT, TASK_CHECK, TASK_WATCH, TASK_DIGEST, TASK_WAKE)


def log(row: dict) -> None:
    try:
        LOGDIR.mkdir(parents=True, exist_ok=True)
        row = {"ts": time.time(), "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **row}
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _ps(cmd: str, timeout: float = 25.0) -> tuple[int, str]:
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                           capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = (p.stdout or b"").decode("utf-8", "replace") + (p.stderr or b"").decode("utf-8", "replace")
        return p.returncode, out.strip()
    except Exception as e:
        return 1, f"{type(e).__name__}: {e}"


def _poller_instances() -> list[dict]:
    """枚举命令行匹配本工程轮询进程的存活实例：``[{pid, cmdline}]``。

    只看 python / pythonw，避免查询用的 powershell 进程因为命令行里带着
    这段正则文本而被自己误判成 poller（历史 bug：通道已死仍报"在线"）。
    命令行指纹同时用于拉起幂等判定：避免重复堆叠第二个 watcher。
    """
    cmd = (
        "Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='pythonw.exe'\" | "
        "Where-Object { $_.CommandLine -match 'cli.*im run' } | "
        "Where-Object { $_.ProcessId -ne $PID } | "
        "ForEach-Object { \"$($_.ProcessId)|$($_.CommandLine)\" }")
    rc, out = _ps(cmd)
    out_list: list[dict] = []
    if rc != 0:
        return out_list
    for line in (out or "").splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        pid_s, _, cli = line.partition("|")
        try:
            out_list.append({"pid": int(pid_s), "cmdline": cli})
        except ValueError:
            continue
    return out_list


def _poller_pids() -> list[int]:
    """兼容旧调用：匹配到的轮询进程 pid 列表。"""
    return [x["pid"] for x in _poller_instances()]


# ---------------------------------------------------------------- 心跳
def tick_heartbeat(pid: int | None = None, role: str = "poller") -> dict:
    """轮询进程每个循环刷新心跳；只写状态目录，失败不抛、不拖死主循环。

    心跳 JSON 只留最新：``{ts, at, pid, role}``；判僵死以 mtime 为准。
    """
    try:
        HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {"ts": time.time(),
                   "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                   "pid": pid or os.getpid(), "role": role}
        HEARTBEAT_FILE.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return {"ok": True, "heartbeat": str(HEARTBEAT_FILE), **payload}
    except Exception as e:
        return {"ok": False, "code": "HEARTBEAT_WRITE_FAIL",
                "detail": f"{type(e).__name__}: {e}"}


def heartbeat_age_s() -> float | None:
    """心跳距今秒数；文件缺失/不可读返回 None（无法证明存活）。"""
    try:
        if not HEARTBEAT_FILE.exists():
            return None
        return time.time() - HEARTBEAT_FILE.stat().st_mtime
    except OSError:
        return None


def _start_poller() -> dict:
    """用 wscript 隐藏启动（pythonw 不弹黑窗）。不用 shell=True，避免拼接注入。"""
    if Path(START_VBS).exists():
        try:
            subprocess.Popen(["wscript.exe", START_VBS],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return {"ok": True, "how": "wscript"}
        except Exception as e:
            return {"ok": False, "msg": f"{type(e).__name__}: {e}"}
    try:
        subprocess.Popen([PYW, "-m", "dp.cli", "im", "run"],
                         cwd=str(ROOT),
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return {"ok": True, "how": "pythonw"}
    except Exception as e:
        return {"ok": False, "msg": f"{type(e).__name__}: {e}"}


def session_expired() -> dict | None:
    try:
        return json.loads(EXPIRY_FLAG.read_text(encoding="utf-8"))
    except Exception:
        return None


def mark_session_expired(reason: str = "ret=-14") -> dict:
    """会话过期要留痕：微信侧已经发不出去，只能本地留证据 + 本地播报。"""
    EXPIRY_FLAG.parent.mkdir(parents=True, exist_ok=True)
    row = {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "ts": time.time(),
           "reason": reason, "need": "重新扫码：dp im login"}
    EXPIRY_FLAG.write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
    log({"event": "session_expired", **row})
    try:
        from .im import tts as tts_mod
        tts_mod.speak_local("微信连接过期了，需要重新扫码登录。", rate=2)
    except Exception:
        pass
    return row


def clear_session_expired() -> None:
    try:
        EXPIRY_FLAG.unlink()
    except Exception:
        pass


# ---------------------------------------------------------------- 计划任务
def _schtasks_create(name: str, cmd: str, sched: list[str]) -> dict:
    args = ["schtasks", "/Create", "/TN", name, "/TR", cmd, "/F", *sched]
    try:
        p = subprocess.run(args, capture_output=True, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = ((p.stdout or b"") + (p.stderr or b"")).decode("utf-8", "replace").strip()
        return {"ok": p.returncode == 0, "name": name, "code": p.returncode,
                **({} if p.returncode == 0 else {"msg": out[:300]})}
    except Exception as e:
        return {"ok": False, "name": name, "msg": f"{type(e).__name__}: {e}"}


def _parse_task_xml(xml_text: str) -> dict:
    """从计划任务 XML 只读解析启用态/动作/失败重启/最迟启动（纯函数，可离线测）。

    不创建、不修改、不删除任务；解析失败返回 ``state=unreadable``，不猜"已启用"。
    """
    info: dict = {"exists": bool(xml_text), "enabled": None, "state": None,
                  "action_command": None, "action_args": None,
                  "restart_count": None, "restart_interval": None,
                  "start_when_available": None}
    if not xml_text:
        return info
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return {**info, "state": "unreadable"}
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    settings = root.find("t:Settings", ns)
    if settings is not None:
        en = settings.find("t:Enabled", ns)
        if en is not None and en.text is not None:
            info["enabled"] = en.text.strip().lower() != "false"
        st = settings.find("t:State", ns)
        if st is not None and st.text:
            info["state"] = st.text.strip()
        swa = settings.find("t:StartWhenAvailable", ns)
        if swa is not None and swa.text is not None:
            info["start_when_available"] = swa.text.strip().lower() != "false"
        rf = settings.find("t:RestartOnFailure", ns)
        if rf is not None:
            cnt = rf.find("t:Count", ns)
            iv = rf.find("t:Interval", ns)
            if cnt is not None and cnt.text:
                info["restart_count"] = cnt.text.strip()
            if iv is not None and iv.text:
                info["restart_interval"] = iv.text.strip()
    action = root.find(".//t:Actions/t:Exec", ns)
    if action is not None:
        c = action.find("t:Command", ns)
        a = action.find("t:Arguments", ns)
        info["action_command"] = c.text.strip() if c is not None and c.text else None
        info["action_args"] = a.text.strip() if a is not None and a.text else None
    return info


def _task_status(name: str) -> dict:
    """只读核验一条计划任务：存在 / 被禁用 / 动作 / 失败重启配置。

    不创建、不修改、不删除；被禁用、被删除都如实上报，绝不假报"已启用"。
    """
    rc_list, out_list = _ps(f"schtasks /Query /TN \"{name}\"")
    exists = rc_list == 0
    if not exists:
        return {"name": name, "exists": False, "enabled": False, "state": "missing",
                "action_command": None, "action_args": None,
                "restart_count": None, "restart_interval": None,
                "start_when_available": None, "detail": (out_list or "")[:200]}
    rc_xml, out_xml = _ps(f"schtasks /Query /TN \"{name}\" /XML")
    info = _parse_task_xml(out_xml if rc_xml == 0 else "")
    disabled = "disabled" in (out_list or "").lower()
    if info["enabled"] is None:
        info["enabled"] = not disabled
    elif disabled:
        info["enabled"] = False
    if info["state"] is None:
        info["state"] = "disabled" if disabled else "ready"
    return {"name": name, "exists": True, **info, "detail": (out_list or "")[:200]}


def _install_run_key() -> dict:
    """HKCU Run 自启：指向 boot_start.vbs（先自检、再拉起轮询），不需要管理员。"""
    try:
        import winreg
        val = f'wscript.exe "{BOOT_VBS}"'
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, val)
        return {"ok": True, "name": f"HKCU Run:{RUN_NAME}", "value": val}
    except Exception as e:
        return {"ok": False, "name": "HKCU Run", "msg": f"{type(e).__name__}: {e}"}


def _remove_run_key() -> dict:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, RUN_NAME)
        return {"ok": True, "name": f"HKCU Run:{RUN_NAME}"}
    except FileNotFoundError:
        return {"ok": True, "name": f"HKCU Run:{RUN_NAME}", "note": "本来就没有"}
    except Exception as e:
        return {"ok": False, "name": "HKCU Run", "msg": f"{type(e).__name__}: {e}"}


def install() -> dict:
    """装四条计划任务：开机自启、开机自检、看门狗、每日摘要。"""
    py = PY
    cli = f'"{py}" -X utf8 "{ROOT / "dp" / "cli.py"}"'
    rs: list[dict] = []
    # 登录自启走 HKCU Run（不需要管理员，双击即生效）；ONLOGON 计划任务在非提权下会被拒
    rs.append(_install_run_key())
    rs.append(_schtasks_create(TASK_WATCH, f'{cli} boot watch', ["/SC", "MINUTE", "/MO", "5"]))
    rs.append(_schtasks_create(TASK_DIGEST, f'{cli} boot digest', ["/SC", "DAILY", "/ST", "09:00"]))
    ok = all(r.get("ok") for r in rs)
    log({"event": "install_tasks", "ok": ok, "tasks": rs})
    return {"ok": ok, "tasks": rs}


def uninstall() -> dict:
    out = [_remove_run_key()]
    for n in (TASK_BOOT, TASK_CHECK, TASK_WATCH, TASK_DIGEST, TASK_WAKE):
        p = subprocess.run(["schtasks", "/Delete", "/TN", n, "/F"],
                           capture_output=True, timeout=20,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out.append({"name": n, "ok": p.returncode == 0})
    log({"event": "uninstall_tasks", "tasks": out})
    return {"ok": True, "tasks": out}


# ---------------------------------------------------------------- 注册草案（只读，不落地）
def _task_xml_snippet(restart_count: int = 3, restart_interval: str = "PT1M") -> str:
    """生成失败重启 + 最迟启动策略的 Settings XML 片段（仅草案，不写系统）。"""
    return (
        "<Settings>\n"
        "  <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "  <StartWhenAvailable>true</StartWhenAvailable>\n"
        "  <RestartOnFailure>\n"
        f"    <Interval>{restart_interval}</Interval>\n"
        f"    <Count>{restart_count}</Count>\n"
        "  </RestartOnFailure>\n"
        "</Settings>"
    )


def task_registration_plan() -> dict:
    """生成带失败重启 / 最迟启动策略的计划任务注册命令与 XML 草案（**只生成，不执行**）。

    边界：本轮不创建/修改/删除任何计划任务或注册表项；真注册留给带管理员的收尾脚本。
    返回：每条任务的 schtasks 参数、Settings XML 片段、触发方式。
    """
    py = PY
    cli = f'"{py}" -X utf8 "{ROOT / "dp" / "cli.py"}"'
    watch = {
        "name": TASK_WATCH,
        "purpose": "每 5 分钟看门狗：判活 + 僵死拉起",
        "trigger": {"type": "time", "interval": "PT5M"},
        "action": {"command": f'"{py}"',
                   "arguments": f'-X utf8 "{ROOT / "dp" / "cli.py"}" boot watch'},
        "schtasks_args": ["schtasks", "/Create", "/TN", TASK_WATCH,
                          "/TR", f'{cli} boot watch', "/SC", "MINUTE", "/MO", "5", "/F"],
        "settings_xml": _task_xml_snippet(),
    }
    digest = {
        "name": TASK_DIGEST,
        "purpose": "每日 09:00 健康摘要",
        "trigger": {"type": "daily", "at": "09:00"},
        "action": {"command": f'"{py}"',
                   "arguments": f'-X utf8 "{ROOT / "dp" / "cli.py"}" boot digest'},
        "schtasks_args": ["schtasks", "/Create", "/TN", TASK_DIGEST,
                          "/TR", f'{cli} boot digest', "/SC", "DAILY", "/ST", "09:00", "/F"],
        "settings_xml": _task_xml_snippet(),
    }
    return {"ok": True,
            "note": "仅命令/XML 草案；真注册由带管理员的收尾脚本执行，本轮不落地。",
            "tasks": [watch, digest]}


# ---------------------------------------------------------------- 状态 / 自检
def status() -> dict:
    from .util import load_config
    cfg = load_config()
    rc, runkey = _ps('(Get-ItemProperty "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run" '
                     '-ErrorAction SilentlyContinue).PSObject.Properties | '
                     'Where-Object { $_.Name -match "Qiaoshou|巧手|Mindreach" } | '  # 历史标识，勿改（改了会断链）：自启项探测正则
                     'ForEach-Object { "$($_.Name)=$($_.Value)" }')
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as k:
            v = winreg.QueryValueEx(k, RUN_NAME)[0]
            if v:
                runkey = (runkey or "") + "\n" + f"{RUN_NAME}={v}"
    except Exception:
        pass
    startup = []
    try:
        sd = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        startup = [p.name for p in sd.glob("*") if p.is_file()]
    except Exception:
        pass
    probe = probe_stale()
    return {
        # 旧字段保留兼容：poller_alive 等价于 alive
        "poller_alive": probe["alive"],
        "alive": probe["alive"],
        "heartbeat_age_s": probe["heartbeat_age_s"],
        "stale": probe["stale"],
        "heartbeat_present": probe["heartbeat_present"],
        "verdict": probe["verdict"],
        "grace_s": probe["grace_s"],
        "poller_pids": probe["pids"],
        "run_key": [x for x in (runkey or "").splitlines() if x.strip()],
        "startup_folder": startup,
        "tasks": {n: _task_status(n) for n in TASK_ALL},
        "session_expired": session_expired(),
        "im_enabled": bool((cfg.get("im") or {}).get("enabled")),
        "root": str(ROOT),
    }


# ---------------------------------------------------------------- 僵死判定 / 幂等拉起
def probe_stale(grace_s: float | None = None) -> dict:
    """只判定不动手：进程在不在、心跳多新、是否僵死。

    返回字段：
      alive              : 是否有命令行匹配的轮询进程；
      heartbeat_age_s   : 心跳距今年数（缺失/不可读为 None）；
      stale              : 判为需要处置（死 / 心跳缺失 / 心跳超期）；
      heartbeat_present  : 心跳文件是否存在；
      verdict            : dead | alive | no_heartbeat | stale；
      pids               : 匹配到的进程 pid 列表。
    """
    grace = HEARTBEAT_GRACE_S if grace_s is None else float(grace_s)
    instances = _poller_instances()
    alive = bool(instances)
    age = heartbeat_age_s()
    present = age is not None
    if not alive:
        verdict, stale = "dead", True
    elif not present:
        verdict, stale = "no_heartbeat", True
    elif age > grace:
        verdict, stale = "stale", True
    else:
        verdict, stale = "alive", False
    return {"alive": alive, "heartbeat_age_s": round(age, 2) if present else None,
            "stale": stale, "heartbeat_present": present, "verdict": verdict,
            "pids": [x["pid"] for x in instances], "grace_s": grace}


def pull_up(reason: str = "watch", *, starter=None,
            confirm_timeout_s: float = PULL_UP_CONFIRM_TIMEOUT_S,
            poll_interval_s: float = PULL_UP_POLL_INTERVAL_S,
            sleep_fn=None) -> dict:
    """幂等拉起轮询进程：已有实例不重复启动；拉起后回读心跳证明才算成功。

    - ``starter``：可注入启动器（签名 ``() -> {"ok": bool, "how": str, "msg"?: str}``）；
      默认走 ``_start_poller``（wscript/vbs → pythonw）。
    - 成功判据：新进程出现 **且** 心跳在超时窗口内刷新（age ≤ grace）。
    - 失败返回明确 code，绝不起了进程就报 ok：
      ``ALREADY_RUNNING`` / ``STALE_EXISTS`` / ``LAUNCH_FAILED`` /
      ``PROCESS_NOT_FOUND`` / ``HEARTBEAT_TIMEOUT``。
    - 已有但心跳缺失/超期的实例：本轮不重复堆叠，交看门狗/人工处置（见遗留）。
    """
    do_sleep = sleep_fn or time.sleep
    starter = starter or _start_poller
    # 用户手动退出过（data/lifecycle/quit.flag）→ 看门狗/开机项一律不许拉起，
    # 只有用户主动点「唤醒巧手」清掉标记后才恢复正常。
    try:
        from .lifecycle import is_quit
        if is_quit() and reason in ("watch", "tray", "logon", "boot", "auto"):
            return {"ok": False, "code": "USER_QUIT", "started": False, "reason": reason,
                    "detail": "用户手动退出过巧手，看门狗不拉起（点「唤醒巧手」后再用）"}
    except Exception:
        pass
    before = _poller_instances()
    if before:
        age = heartbeat_age_s()
        stale = (age is None) or (age > HEARTBEAT_GRACE_S)
        if stale:
            return {"ok": False, "code": "STALE_EXISTS", "started": False,
                    "reason": reason, "pids": [x["pid"] for x in before],
                    "heartbeat_age_s": round(age, 2) if age is not None else None,
                    "detail": "已有实例但心跳缺失/超期；本轮不重复堆叠，交看门狗/人工处置。"}
        return {"ok": True, "code": "ALREADY_RUNNING", "started": False,
                "reason": reason, "pids": [x["pid"] for x in before],
                "heartbeat_age_s": round(age, 2) if age is not None else None,
                "how": "idempotent"}

    launched = starter()
    if not launched.get("ok"):
        return {"ok": False, "code": "LAUNCH_FAILED", "started": False,
                "reason": reason, "pids": [],
                "detail": launched.get("msg") or "启动器返回失败",
                "launcher": launched}

    deadline = time.monotonic() + confirm_timeout_s
    last_instances: list[dict] = []
    confirmed = False
    age: float | None = None
    while time.monotonic() < deadline:
        do_sleep(poll_interval_s)
        last_instances = _poller_instances()
        if not last_instances:
            continue
        age = heartbeat_age_s()
        if age is not None and age <= HEARTBEAT_GRACE_S:
            confirmed = True
            break
    pids = [x["pid"] for x in last_instances]
    if not last_instances:
        return {"ok": False, "code": "PROCESS_NOT_FOUND", "started": True,
                "reason": reason, "pids": [],
                "detail": "启动器已返回，但超时窗口内未扫到匹配进程。", "launcher": launched}
    if not confirmed:
        return {"ok": False, "code": "HEARTBEAT_TIMEOUT", "started": True,
                "reason": reason, "pids": pids,
                "heartbeat_age_s": round(age, 2) if age is not None else None,
                "detail": "进程已出现但心跳未在超时窗口内刷新，不能判为成功。",
                "launcher": launched}
    return {"ok": True, "code": "STARTED_CONFIRMED", "started": True, "reason": reason,
            "pids": pids, "heartbeat_age_s": round(age, 2),
            "how": launched.get("how") or "starter", "launcher": launched}


def verify(auto: bool = False) -> dict:
    """开机自检：确认"我回来了"，该拉起的拉起，并落一条可查的日志。

    --auto 由计划任务在登录时调用（无人值守）；手动跑会返回更详细的诊断。
    拉起走 ``pull_up``：幂等 + 回读心跳证明，不起了进程就报成功。
    """
    st = status()
    acts = []
    if st["stale"]:
        r = pull_up(reason="verify")
        acts.append({"pull_up": r})
        st = status()
    exp = st.get("session_expired")
    pending = resume_after_boot()["pending"]
    row = {"event": "boot_verify", "auto": auto, "alive": st["alive"],
           "verdict": st["verdict"], "heartbeat_age_s": st["heartbeat_age_s"],
           "tasks": st["tasks"], "session_expired": bool(exp), "actions": acts,
           "pending": pending,
           "boot_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    log(row)
    # 回来了就说一声（能发才发；发不出去也不报错，日志里有）
    if st["alive"] and not exp:
        try:
            _notify("我回来了：电脑已启动，指令通道正常。")
        except Exception:
            pass
    return {"ok": st["alive"], **st, "actions": acts,
            "log": str(LOG)}


# ---------------------------------------------------------------- 线十二：重启后续跑
def resume_after_boot(apply: bool = False) -> dict:
    """开机/崩溃拉起后清点待续跑单元，写续跑证据 JSON（默认只清点，不拉起）。

    判据：
      * runstate：running/failed、非用户急停、未用尽最大尝试次数；
      * resume 检查点：auto_resume、attempts 未超 max_attempts。
    apply=True 时才把在途检查点交给 resume_watch 武装拉起；离线自测一律 apply=False。
    证据落 ``data/resume/evidence/``，设置页只读展示。
    """
    from . import resume
    from .runstate import pending_runs

    runs: list[dict] = []
    for st in pending_runs():
        rec = {"run_id": st.run_id, "routine_id": st.routine_id, "step": st.step,
               "status": st.status, "attempts": st.attempts,
               "max_attempts": st.max_attempts, "recoveries": st.recoveries,
               "idem_key": st.idem_key}
        resume.write_evidence(st.run_id, "boot-pending", rec)
        st.note_recovery("boot")
        runs.append(rec)

    checkpoints = resume.pending_for_boot()
    for cp in checkpoints:
        resume.write_evidence(cp["task"], "boot-pending-checkpoint", cp)

    armed: list[dict] = []
    if apply:
        # 真机拉起由 resume_watch.tick() 统一处理；这里只做清点，不在此函数内 spawn。
        armed = checkpoints

    return {"ok": True, "pending": {"runs": runs, "checkpoints": checkpoints},
            "armed": armed, "apply": bool(apply)}


def _notify(text: str) -> dict:
    """给机主发一条消息（走已登录的微信通道）。失败只记账，不抛。"""
    try:
        from .im import ilink
        from .im.base import ImReply
        ad = ilink.IlinkAdapter()
        if not ad.ready().get("ok"):
            return {"ok": False, "code": "NOT_LOGGED_IN"}
        to = (ad.state or {}).get("ilink_user_id") or ""
        r = ad.send(ImReply(msg_id="", text=text, ts=time.time(), chat_id=to, status="notify"))
        log({"event": "notify", "ok": bool(r.get("ok")), "text": text[:60]})
        return r
    except Exception as e:
        log({"event": "notify_fail", "err": f"{type(e).__name__}: {e}"})
        return {"ok": False, "msg": f"{type(e).__name__}: {e}"}


def watch() -> dict:
    """看门狗：每 5 分钟一次。进程死了/僵死才拉起；会话过期就提醒重扫。

    拉起走 ``pull_up``：先查实例避免堆叠，回读心跳证明才算成功。
    """
    st = status()
    acts = []
    if st["stale"]:
        acts.append({"pull_up": pull_up(reason="watch")})
    exp = st.get("session_expired")
    if exp:
        # 微信发不出去，只能本地播报 + 日志；摘要里也会带上
        acts.append({"session_expired": exp})
        try:
            from .im import tts as tts_mod
            tts_mod.speak_local("微信连接过期了，请重新扫码。", rate=2)
        except Exception:
            pass
    after = probe_stale()
    row = {"event": "watch", "alive_before": st["alive"],
           "verdict_before": st["verdict"], "heartbeat_age_s": st["heartbeat_age_s"],
           "alive_after": after["alive"], "verdict_after": after["verdict"],
           "actions": acts}
    log(row)
    return {"ok": True, **row}


def digest() -> dict:
    """每日健康摘要：存活、今日执行数/失败数、待确认清单、会话状态。"""
    from . import hygiene, telemetry
    st = status()
    today = datetime.now().strftime("%Y-%m-%d")
    n = ok = fail = 0
    try:
        with telemetry._conn() as c:
            row = c.execute("SELECT SUM(n),SUM(ok),SUM(fail) FROM agg WHERE day=?",
                            (today,)).fetchone()
            n, ok, fail = (int(row[0] or 0), int(row[1] or 0), int(row[2] or 0))
    except Exception:
        pass
    pend = hygiene.pending_plans()
    parts = [f"巧手日报 {datetime.now():%m-%d}",
             "通道：" + ("在线" if st["poller_alive"]
                        else ("关闭（配置未开启）" if not st.get("im_enabled") else "离线")),
             f"今日指令 {n} 条，成功 {ok}，失败 {fail}",
             f"待确认清单 {len(pend)} 份",
             ("会话过期，需要重新扫码" if st.get("session_expired") else "会话正常")]
    text = "；".join(parts) + "。"
    r = _notify(text)
    log({"event": "digest", "text": text, "sent": bool(r.get("ok"))})
    return {"ok": True, "text": text, "sent": bool(r.get("ok")), **st}


# ---------------------------------------------------------------- 唤醒
def wol_status() -> dict:
    rc, out = _ps('$a = Get-NetAdapter -Physical | Where-Object Status -eq "Up"; '
                  'foreach ($n in $a) { $p = Get-NetAdapterAdvancedProperty -Name $n.Name '
                  '-ErrorAction SilentlyContinue | Where-Object { $_.DisplayName -match '
                  '"Wake|唤醒" } | ForEach-Object { "$($_.DisplayName)=$($_.DisplayValue)" }; '
                  '"NIC=$($n.Name)|MAC=$($n.MacAddress)|" + ($p -join ";") }')
    rc2, armed = _ps("powercfg /devicequery wake_armed")
    rc3, timers = _ps("powercfg /waketimers")
    return {"ok": rc == 0, "nics": [x for x in (out or "").splitlines() if x.strip()],
            "wake_armed": [x for x in (armed or "").splitlines() if x.strip()],
            "wake_timers": [x for x in (timers or "").splitlines() if x.strip()],
            "hint": ("BIOS 里的这一项要你自己开（例如 Power On by PCI-E / Wake on LAN），"
                     "软件侧只能改网卡和系统定时器。")}


def wol_enable() -> dict:
    """开网卡魔术包唤醒（需要管理员；失败就如实报，不假装成功）。"""
    rc, out = _ps('$n=(Get-NetAdapter -Physical | Where-Object Status -eq "Up" | '
                  'Select-Object -First 1).Name; '
                  'try { Set-NetAdapterAdvancedProperty -Name $n -DisplayName "Wake on Magic Packet" '
                  '-DisplayValue "Enabled" -ErrorAction Stop; "OK $n" } catch { "FAIL " + $_.Exception.Message }',
                  timeout=30)
    log({"event": "wol_enable", "rc": rc, "out": out[:300]})
    return {"ok": (out or "").startswith("OK"), "detail": out[:400],
            "admin": _is_admin()}


def _is_admin() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def rtc_arm(at: str = "") -> dict:
    """RTC 定时唤醒兜底：建一个 WakeToRun 的计划任务，到点把机器叫醒。

    at 为空时默认"明早 06:30"。注意：这是**兜底**，不是睡眠动作本身；
    真正睡眠前必须确认这条已经种下（见 tools/night.ps1）。
    """
    when = at or (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT06:30:00")
    ps = (
        "$a=New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c echo wake>>\"%TEMP%\\dp_wake.log\"';"
        f"$t=New-ScheduledTaskTrigger -Once -At ([datetime]'{when}');"
        "$s=New-ScheduledTaskSettingsSet -WakeToRun -AllowStartIfOnBatteries "
        "-DontStopIfGoingOnBatteries;"
        f"Register-ScheduledTask -TaskName '{TASK_WAKE}' -Action $a -Trigger $t -Settings $s -Force | Out-Null;"
        "'OK'"
    )
    rc, out = _ps(ps, timeout=40)
    timers = _ps("powercfg /waketimers")[1]
    log({"event": "rtc_arm", "at": when, "ok": out.strip().endswith("OK")})
    return {"ok": out.strip().endswith("OK"), "at": when, "waketimers": timers[:600],
            "detail": out[:300]}


def cli(argv: list[str] | None = None) -> dict:
    argv = list(argv or [])
    sub = (argv[0] if argv else "status").lower()
    rest = argv[1:]
    if sub in ("status", ""):
        return envelope("boot.status", status())
    if sub == "install":
        r = install()
        return envelope("boot.install", r, ok=bool(r.get("ok")))
    if sub == "uninstall":
        return envelope("boot.uninstall", uninstall())
    if sub == "verify":
        r = verify(auto="--auto" in rest)
        return envelope("boot.verify", r, ok=bool(r.get("ok")))
    if sub == "watch":
        return envelope("boot.watch", watch())
    if sub == "probe":
        return envelope("boot.probe", probe_stale())
    if sub == "pull-up":
        r = pull_up(reason=rest[0] if rest else "manual")
        return envelope("boot.pull_up", r, ok=bool(r.get("ok")))
    if sub == "digest":
        return envelope("boot.digest", digest())
    if sub == "wol":
        if rest and rest[0] == "enable":
            r = wol_enable()
            return envelope("boot.wol.enable", r, ok=bool(r.get("ok")))
        return envelope("boot.wol", wol_status())
    if sub == "rtc":
        at = rest[0] if rest else ""
        r = rtc_arm(at)
        return envelope("boot.rtc", r, ok=bool(r.get("ok")))
    if sub == "resume":
        r = resume_after_boot(apply="--apply" in rest)
        return envelope("boot.resume", r, ok=bool(r.get("ok")))
    if sub == "notify":
        return envelope("boot.notify", _notify(" ".join(rest) or "测试消息"))
    return envelope("boot", ok=False, code="BAD_ARG",
                    msg=t("用法: dp boot status|probe|pull-up|install|uninstall|verify|watch"
                          "|digest|resume [--apply]|wol [enable]|rtc [时间]|notify <文本>"))
