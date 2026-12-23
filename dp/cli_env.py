# -*- coding: utf-8 -*-
"""`dp env`：部署前环境体检、修复、写探针、白名单指引。

用法：
    python dp/cli.py env scan [--json]         # E01–E17 只读体检（默认写 logs/env_report.json）
    python dp/cli.py env report                # 读最近一次体检结果
    python dp/cli.py env fix [--items E04,E10] [--apply]   # 不给 --apply 只出计划（干跑）
    python dp/cli.py env verify                # 写探针：确认杀软是否拦截 / 目录可写 / 模块可导入
    python dp/cli.py env guide                 # 生成杀软信任区图文指引（只教不改）

修复动作一律写 logs/install_actions.jsonl：时间、项、来源、命令、退出码、耗时、是否需要重启。
来源优先级（设计 §3.1）：包内离线 > winget > 联网兜底。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import doctor_env as denv
from .util import ROOT, LOGDIR, envelope, load_config

OFFLINE_DIRS = [ROOT / "redist", ROOT.parent / "redist", ROOT / "_installer" / "redist"]
DL_DIR = ROOT / "_cache" / "redist"
GUIDE_PATH = LOGDIR / "whitelist_guide.md"

# 每项的修复配方：优先离线，其次 winget，最后联网兜底
RECIPES = {
    "E04": {
        "title": "VC++ 2015–2022 x64 运行库",
        "offline_globs": ["VC_redist.x64.exe", "vc_redist.x64.exe"],
        "winget_id": "Microsoft.VCRedist.2015+.x64",
        "url": "https://aka.ms/vs/17/release/vc_redist.x64.exe",
        "args": ["/install", "/quiet", "/norestart"],
        "needs_admin": True,
        "reboot": "可能",
    },
    "E05": {
        "title": "WebView2 Evergreen 运行时",
        "offline_globs": ["MicrosoftEdgeWebview2Setup.exe"],
        "winget_id": "Microsoft.EdgeWebView2Runtime",
        "url": "https://go.microsoft.com/fwlink/p/?LinkId=2124703",
        "args": ["/silent", "/install"],
        "needs_admin": False,
        "reboot": "否",
    },
}


def _ok_console() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run(cmd: list[str] | str, timeout: int = 600) -> tuple[int, str]:
    try:
        if isinstance(cmd, str):
            p = subprocess.run(cmd, shell=True, capture_output=True,
                               timeout=timeout, creationflags=_ok_console())
        else:
            p = subprocess.run(cmd, capture_output=True, timeout=timeout,
                               creationflags=_ok_console())
        return p.returncode, denv._dec((p.stdout or b"") + (p.stderr or b""))
    except Exception as e:
        return 1, f"{type(e).__name__}: {e}"


def _elevated() -> bool:
    return bool(denv._is_admin()[0])


def _find_local(names: list[str]) -> Path | None:
    for d in OFFLINE_DIRS:
        if not d.exists():
            continue
        for n in names:
            p = d / n
            if p.exists():
                return p
    return None


def _plan_item(item: str, report: dict) -> dict:
    """返回该修复项的计划：source/command/needs_admin/why。"""
    chk = next((c for c in report["checks"] if c["id"] == item), None)
    if chk is None:
        return {"id": item, "skip": True, "why": "未知检查项"}
    if not chk.get("fixable"):
        return {"id": item, "skip": True, "why": f"{chk['name']} 不可自动修复：{chk.get('hint') or ''}".strip()}
    if chk["status"] == "ok" and item in ("E04", "E05"):
        return {"id": item, "skip": True, "why": "当前检测已满足，无需修复"}
    rec = RECIPES.get(item)
    if rec:
        local = _find_local(rec["offline_globs"])
        if local:
            return {"id": item, "name": rec["title"], "source": "offline",
                    "file": str(local), "command": [str(local)] + rec["args"],
                    "needs_admin": rec["needs_admin"], "reboot": rec["reboot"]}
        has_winget = bool(shutil.which("winget"))
        if has_winget:
            return {"id": item, "name": rec["title"], "source": "winget",
                    "command": ["winget", "install", "--id", rec["winget_id"], "--silent",
                                "--accept-package-agreements", "--accept-source-agreements",
                                "--disable-interactivity"],
                    "needs_admin": rec["needs_admin"], "reboot": rec["reboot"]}
        return {"id": item, "name": rec["title"], "source": "download",
                "url": rec["url"], "args": rec["args"],
                "command": ["<下载后执行>", rec["url"]], "needs_admin": rec["needs_admin"],
                "reboot": rec["reboot"], "why": "包内无离线包且 winget 不可用 → 联网兜底"}
    if item == "E10":
        return {"id": item, "name": "QiaoshouSvc 服务", "source": "local",  # 历史标识，勿改（改了会断链）：服务名
                "command": ["python", "dp/cli.py", "svc", "install"], "needs_admin": True, "reboot": "否"}
    if item == "E13":
        return {"id": item, "name": "开机自启", "source": "local",
                "command": ["python", "dp/cli.py", "env", "_autostart"], "needs_admin": False, "reboot": "否"}
    if item == "E12":
        return {"id": item, "name": "杀软拦截", "source": "guide-only",
                "command": ["python", "dp/cli.py", "env", "guide"], "needs_admin": False, "reboot": "否",
                "why": "杀软只教不改：只生成信任区指引，不自动修改杀软设置"}
    return {"id": item, "skip": True, "why": "没有该项目的修复配方（需人工）"}


def _apply_item(item: str, report: dict) -> dict:
    plan = _plan_item(item, report)
    if plan.get("skip"):
        return {**plan, "applied": False}
    t0 = time.time()
    needs_admin = plan.get("needs_admin")
    if needs_admin and not _elevated():
        rec = {"item": item, "name": plan.get("name"), "source": plan.get("source"),
               "result": "needs_admin", "rc": None, "ms": 0,
               "detail": "当前进程未提权，拒绝静默提权；请在提权会话里重跑或由向导完成"}
        denv.append_action(rec)
        plan.update({"applied": False, "result": "needs_admin", "why": rec["detail"]})
        return plan

    if plan["source"] == "download":
        DL_DIR.mkdir(parents=True, exist_ok=True)
        name = plan["url"].rsplit("=", 1)[-1] if "=" in plan["url"] else "vc_redist.x64.exe"
        if item == "E04":
            name = "vc_redist.x64.exe"
        elif item == "E05":
            name = "MicrosoftEdgeWebview2Setup.exe"
        target = DL_DIR / name
        rc, out = _run(["powershell", "-NoProfile", "-Command",
                        f"Invoke-WebRequest -Uri '{plan['url']}' -OutFile '{target}' -UseBasicParsing"])
        denv.append_action({"item": item, "name": plan.get("name"), "source": "download",
                            "command": f"download {plan['url']}", "rc": rc, "ms": round((time.time() - t0) * 1000),
                            "detail": out[-300:], "result": "ok" if rc == 0 else "download_failed"})
        if rc != 0:
            plan.update({"applied": False, "result": "download_failed"})
            return plan
        cmd = [str(target)] + list(plan.get("args") or [])
    elif plan["source"] == "local" and plan["command"][:1] == ["python"]:
        cmd = [sys.executable] + plan["command"][1:]
    else:
        cmd = plan["command"]

    if item == "E13":
        return _apply_autostart(plan)

    rc, out = _run(cmd)
    ms = round((time.time() - t0) * 1000)
    res = "ok" if rc in (0, 3010) else "failed"   # 3010 = 成功但需重启
    denv.append_action({"item": item, "name": plan.get("name"), "source": plan.get("source"),
                        "command": " ".join(cmd), "rc": rc, "ms": ms,
                        "detail": out[-500:], "result": res, "reboot": plan.get("reboot")})
    plan.update({"applied": True, "result": res, "rc": rc, "ms": ms,
                 "reboot_needed": rc == 3010, "detail": out[-300:]})
    return plan


def _apply_autostart(plan: dict) -> dict:
    """写 HKCU Run（不需提权）：指向安装目录的 qiaoshou.cmd。"""
    import winreg
    target = None
    # 历史标识，勿改（改了会断链）：安装目录探测路径与启动器磁盘文件名
    for base in (Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Qiaoshou",
                 ROOT, Path(r"D:\Apps\Qiaoshou")):
        c = base / "qiaoshou.cmd"
        if c.exists():
            target = str(c)
            break
    t0 = time.time()
    if not target:
        denv.append_action({"item": "E13", "source": "local", "result": "failed", "rc": None,
                            "detail": "找不到 qiaoshou.cmd"})
        plan.update({"applied": False, "result": "failed", "why": "找不到 qiaoshou.cmd"})
        return plan
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
        winreg.SetValueEx(key, "Qiaoshou", 0, winreg.REG_SZ, f'"{target}"')  # 历史标识，勿改（改了会断链）：HKCU Run 值名
        winreg.CloseKey(key)
        res, rc, detail = "ok", 0, target
    except Exception as e:
        res, rc, detail = "failed", None, f"{type(e).__name__}: {e}"
    ms = round((time.time() - t0) * 1000)
    denv.append_action({"item": "E13", "name": "开机自启", "source": "local",
                        "command": f'HKCU Run Qiaoshou = "{target}"', "rc": rc, "ms": ms,
                        "detail": detail, "result": res})
    plan.update({"applied": res == "ok", "result": res, "detail": detail})
    return plan


# ------------------------------------------------------------------ verify
def verify_probe() -> dict:
    """写探针：真的写文件、真的执行、真的删掉，用来判断杀软是否拦我们。"""
    out = {"steps": [], "ok": True}
    tmp = ROOT / "_cache" / "probe"
    tmp.mkdir(parents=True, exist_ok=True)
    py = tmp / "probe_write.py"
    rc = None
    try:
        py.write_text("print('DP_PROBE_OK')\n", encoding="utf-8")
        out["steps"].append({"step": "write_py", "ok": True, "path": str(py)})
    except Exception as e:
        out["steps"].append({"step": "write_py", "ok": False, "detail": str(e)})
        out["ok"] = False
    if py.exists():
        rc, txt = _run([sys.executable, "-X", "utf8", str(py)], timeout=30)
        ok = rc == 0 and "DP_PROBE_OK" in txt
        out["steps"].append({"step": "exec_py", "ok": ok, "rc": rc, "detail": txt[-200:]})
        out["ok"] = out["ok"] and ok
    pyc = tmp / "probe_bytecode.pyc"
    try:
        import py_compile
        py_compile.compile(str(py), cfile=str(pyc), doraise=True)
        out["steps"].append({"step": "compile_pyc", "ok": True, "size": pyc.stat().st_size})
    except Exception as e:
        out["steps"].append({"step": "compile_pyc", "ok": False, "detail": str(e)})
        out["ok"] = False
    audit = LOGDIR / "ladder.jsonl"
    try:
        with audit.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": denv.time.strftime("%Y-%m-%dT%H:%M:%S%z") if hasattr(denv, "time")
                                else "", "tier": "PROBE", "ok": True, "phase": "verify"},
                               ensure_ascii=False) + "\n")
        out["steps"].append({"step": "append_audit", "ok": True, "path": str(audit)})
    except Exception as e:
        out["steps"].append({"step": "append_audit", "ok": False, "detail": str(e)})
        out["ok"] = False
    for f in (py, pyc):
        try:
            if f.exists():
                f.unlink()
        except Exception:
            pass
    out["steps"].append({"step": "cleanup", "ok": not py.exists() and not pyc.exists()})
    out["ok"] = out["ok"] and out["steps"][-1]["ok"]
    out["verdict"] = "pass" if out["ok"] else "blocked"
    out["av"] = next((c["detail"] for c in denv.scan(write=False)["checks"] if c["id"] == "E12"), "")
    return out


# ------------------------------------------------------------------ 杀软指引
GUIDE_TMPL = """# 巧手 Mindreach 杀软信任区指引（只教不改）

巧手 Mindreach 会做键鼠操作、读取屏幕、写日志与审计，这几类行为在安全软件看来和"远控/脚本"很像，
被拦是**正常现象**。本工具**不会**自动修改杀软设置、不会关杀软；请按下面步骤手动放行。

安装目录（把下面目录加入信任区/白名单）：
- `{install_dir}`
- 以及 `{install_dir}\\logs`（审计日志实时写入，部分杀软会拦高频写）

## 火绒
1. 打开 火绒安全 → 防护中心 → 右上角「信任区」→ 添加目录 → 选上面目录；
2. 若已被隔离：日志 → 隔离区 → 找到被拦项 → 恢复并加入信任；
3. 高级防护里若开了「程序执行控制」，把 `{launcher}` 加白。

## 360 安全卫士
1. 木马查杀 → 信任区 → 添加目录；
2. 若文件被删：恢复区 → 恢复文件 → 加入信任区。

## 腾讯电脑管家
1. 设置 → 病毒查杀 → 信任列表 → 添加目录。

## Microsoft Defender
1. Windows 安全中心 → 病毒和威胁防护 → 管理设置 → 排除项 → 添加或删除排除项 → 添加文件夹；
2. 若已被隔离：保护历史记录 → 允许。

## 装完自检
放行后跑一次：`python dp/cli.py env verify` —— 看 `exec_py/compile_pyc/append_audit` 三步是否都 ok。
任一步失败，说明还拦着，回到上面再加一次白名单。

> 另外：SmartScreen 首启提示时选「更多信息 → 仍要运行」，这是 Windows 对未签名新 EXE 的常规提示，
> 与本工具是否可信无关。
"""


def write_guide() -> dict:
    inst = ROOT
    try:
        from .util import ROOT as _R
        # 历史标识，勿改（改了会断链）：安装目录探测路径与启动器磁盘文件名
        for base in (Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Qiaoshou", _R):
            if (base / "qiaoshou.cmd").exists():
                inst = base
                break
    except Exception:
        pass
    text = GUIDE_TMPL.format(install_dir=inst, launcher=str(inst / "qiaoshou.cmd"))
    GUIDE_PATH.write_text(text, encoding="utf-8")
    return {"path": str(GUIDE_PATH), "install_dir": str(inst), "chars": len(text)}


# ------------------------------------------------------------------ CLI
USAGE = "scan | report | fix [--items E04,E05,E10,E13,E12] [--apply] | verify | guide"


def cli(argv: list[str]) -> dict:
    cfg = load_config()
    sub = (argv[0] if argv else "scan").lower()
    flags = [a for a in argv[1:] if a.startswith("--")]
    pos = [a for a in argv[1:] if not a.startswith("--")]

    if sub in ("scan", ""):
        rep = denv.scan(write=True)
        ok = rep["verdict"] != "blocked"
        return envelope("env.scan", rep, ok=ok,
                        code=None if ok else "ENV_BLOCKED",
                        msg=None if ok else f"体检未通过：{rep['summary']['fail']} 项 fail")

    if sub == "report":
        return envelope("env.report", denv.report_json())

    if sub == "verify":
        v = verify_probe()
        return envelope("env.verify", v, ok=v["ok"], code=None if v["ok"] else "PROBE_BLOCKED",
                        msg=None if v["ok"] else "写探针被拦：按 env guide 加信任区后重试")

    if sub == "guide":
        return envelope("env.guide", write_guide())

    if sub == "fix":
        reps = denv.scan(write=False)
        items = None
        for f in flags:
            if f.startswith("--items"):
                items = f.split("=", 1)[1] if "=" in f else None
        if items is None and pos:
            items = pos[0]
        # --items E04,E10 形式（空格分隔）也支持
        if items is None and "--items" in flags:
            idx = argv.index("--items")
            if idx + 1 < len(argv):
                items = argv[idx + 1]
        items = [x.strip().upper() for x in (items or "E04,E05,E10,E13,E12").split(",") if x.strip()]
        apply_ = "--apply" in flags or "-a" in flags
        plans = []
        for it in items:
            if apply_:
                plans.append(_apply_item(it, reps))
            else:
                plans.append(_plan_item(it, reps))
        data = {"apply": apply_, "items": items, "plans": plans,
                "note": "干跑：只出计划不执行；加 --apply 才真的装（每步写 logs/install_actions.jsonl）"}
        if apply_:
            after = denv.scan(write=True)
            data["after"] = {"verdict": after["verdict"], "summary": after["summary"]}
        return envelope("env.fix", data)

    if sub == "_autostart":
        return envelope("env.autostart", _apply_autostart({"id": "E13"}))

    return envelope("env", {"usage": USAGE}, ok=False, code="BAD_ARG", msg=f"未知子命令 {sub!r}；可用：{USAGE}")
