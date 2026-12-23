# -*- coding: utf-8 -*-
"""打包交付：环境报告、依赖一致性比对、启动器校验、交付清单校验。

纪律：
- 只返回 dict，异常走 ``util.envelope``；不自己 print 业务内容。
- 不复制 doctor 逻辑：体检项通过 import 调 ``dp.cli.cmd_doctor``。
- 依赖不一致时只报告、不自动改 ``requirements.txt``（改动需人工确认）。
- 不新增 pip 依赖；pip freeze 走 venv 解释器子进程。
"""
from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from .util import ROOT, VERSION, LOGDIR, envelope, now_iso, load_config
from . import extras

REPORTS_DIR = ROOT / "data" / "reports"

REQUIRED_FILES = [
    "config.json", "CONTRACT.md", "README.md", "USAGE.md", "LICENSE",
    "requirements.txt", "setup.cmd", "Mindreach.cmd", "selftest_all.ps1",
]

# 日志里不允许出现的凭据形态（只扫描，不回显命中片段）。
_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{12,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]+", re.I),
    re.compile(r"(?i)api[_-]?key\s*[:=]\s*\S+"),
)

LAUNCHER_NAME = "Mindreach.cmd"
EXISTING_LAUNCHER = "Mindreach.cmd"


# ------------------------------------------------------------ 依赖比对
def _norm(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def _ver_tuple(v: str) -> tuple[int, ...]:
    """把 '2.5.5' / '306' / '1.2.3rc1' 粗解成可比较的数字元组（够用来判 >= 下限）。"""
    out: list[int] = []
    for part in str(v).strip().split("."):
        digits = ""
        for ch in part:
            if ch.isdigit():
                digits += ch
            else:
                break
        out.append(int(digits) if digits else 0)
    return tuple(out)


def _parse_pkg(line: str) -> tuple[str, str] | None:
    """解析一行 pip freeze / requirements：返回 (规范化包名, 版本约束)。"""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if " #" in line:  # 行内注释
        line = line.split(" #", 1)[0].strip()
    if "==" in line:
        name, ver = line.split("==", 1)
        return _norm(name), "==" + ver.strip()
    if ">=" in line:
        name, ver = line.split(">=", 1)
        return _norm(name), ">=" + ver.strip()
    return _norm(line), ""


def _pip_freeze() -> dict[str, str]:
    """跑 venv 的 ``pip freeze``，返回 包名 -> 版本（==x）。"""
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "freeze"],
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    frozen: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        p = _parse_pkg(line)
        if p:
            frozen[p[0]] = p[1]
    return frozen


def _extra_ignore() -> set[str]:
    """读 requirements-extra-ignore.txt：环境里多出来的、已知原因的包名白名单。"""
    names: set[str] = set()
    f = ROOT / "requirements-extra-ignore.txt"
    if not f.exists():
        return names
    for line in f.read_text(encoding="utf-8-sig").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        p = _parse_pkg(line)
        if p:
            names.add(p[0])
    return names


def requirements_check() -> dict:
    """用 ``pip freeze`` 与 ``requirements.txt`` 做集合比对。

    口径（0.13.5 起）：``requirements.txt`` 是**基线允许清单**——
      * missing（基线有、环境没装）与 version_mismatch = 真错误，ok=False；
      * extra（环境多装了、基线没记）= warning，**不再判失败**（构建工具/实验依赖
        常驻 venv，若按"多一个就红"判，自检永远红）；
      * ``requirements-extra-ignore.txt`` 里列出的 extra 再摘出来，计 ``ignored_extra``。
    不一致时不改任何文件。
    """
    try:
        expected: dict[str, str] = {}
        req_file = ROOT / "requirements.txt"
        if req_file.exists():
            for line in req_file.read_text(encoding="utf-8-sig").splitlines():
                p = _parse_pkg(line)
                if p:
                    expected[p[0]] = p[1]
        frozen = _pip_freeze()

        allowed = _extra_ignore()
        missing = sorted(set(expected) - set(frozen))
        extra_all = sorted(set(frozen) - set(expected))
        ignored = sorted(n for n in extra_all if n in allowed)
        extra = sorted(n for n in extra_all if n not in allowed)
        mismatch: list[dict] = []
        for n in sorted(set(expected) & set(frozen)):
            ev, fv = expected[n], frozen[n]
            if ev.startswith("==") and ev != fv:
                mismatch.append({"package": n, "required": ev, "installed": fv})
            elif ev.startswith(">=") and fv.startswith("=="):
                # 装得比要求的下限还低才算问题（不要因为"比下限高"就报红）
                if _ver_tuple(fv[2:]) < _ver_tuple(ev[2:]):
                    mismatch.append({"package": n, "required": ev, "installed": fv})

        ok = not missing and not mismatch
        warnings = [f"环境里多装了 {len(extra)} 个包（不影响运行，只在报告里记一笔）："
                    f"{', '.join(extra)}"] if extra else []
        summary = {
            "expected": len(expected),
            "installed": len(frozen),
            "missing": len(missing),
            "extra": len(extra),
            "ignored_extra": len(ignored),
            "version_mismatch": len(mismatch),
        }
        return envelope("pack.requirements_check", {
            "missing": missing,
            "extra": extra,
            "ignored_extra": ignored,
            "version_mismatch": mismatch,
            "summary": summary,
            "warnings": warnings,
            "note": ("缺包/版本不符才算错；多包只记 warning（可写进 "
                     "requirements-extra-ignore.txt 说明原因）；不一致时不自动改 requirements.txt"),
        }, ok=ok)
    except Exception as e:
        return envelope("pack.requirements_check", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


# ------------------------------------------------------------ 环境报告
def _doctor_checks(cfg: dict) -> dict:
    """复用 ``dp.cli.cmd_doctor`` 的 checks，不复制体检逻辑。"""
    try:
        from . import cli
        env = cli.cmd_doctor(SimpleNamespace(), cfg)
        data = env.get("data") or {"checks": []}
        data["ok"] = bool(env.get("ok"))
        return data
    except Exception as e:
        return {"ok": False, "checks": [], "error": f"{type(e).__name__}: {e}"}


def _monitors(cfg: dict) -> list[dict]:
    try:
        from . import capture
        return capture.Screen(cfg["capture"]).monitors()
    except Exception as e:
        return [{"error": f"{type(e).__name__}: {e}"}]


def _report_md(report: dict) -> str:
    lines = [
        f"# 巧手 Mindreach 环境报告",
        "",
        f"- 生成时间：{report['timestamp']}",
        f"- 版本：{report['version']}",
        f"- Python：{report['python']['version']}（{report['python']['exe']}）",
        f"- 平台：{report['platform']['system']} {report['platform']['release']} {report['platform']['machine']}",
        "",
        "## 显示器",
    ]
    for m in report.get("monitors", []):
        lines.append(f"- {m}")
    req = report.get("requirements", {})
    lines += ["", "## 依赖一致性", f"- 结论：{'一致' if req.get('ok') else '不一致'}",
              f"- 快照 {req.get('summary', {}).get('expected')} / 环境 {req.get('summary', {}).get('installed')}；"
              f"missing {req.get('summary', {}).get('missing')}，extra {req.get('summary', {}).get('extra')}，"
              f"版本不符 {req.get('summary', {}).get('version_mismatch')}"]
    doc = report.get("doctor", {})
    lines += ["", "## 体检（doctor）", f"- 总体：{'通过' if doc.get('ok') else '未全通过'}"]
    for c in doc.get("checks", []):
        mark = "OK" if c.get("ok") else "!!"
        lines.append(f"- [{mark}] {c.get('item')}: {c.get('detail')}")
    ex = report.get("extras", {})
    lines += ["", "## 可选增强层",
              f"- 已装：{', '.join(ex.get('have', [])) or '无'}",
              f"- 缺失：{', '.join(ex.get('missing', [])) or '无'}"]
    return "\n".join(lines) + "\n"


def env_report(out_path: str | os.PathLike | None = None) -> dict:
    """导出环境自检报告：JSON + 可读 MD 两份，落 ``data/reports/``。"""
    try:
        cfg = load_config()
        probe = extras.probe()
        doctor = _doctor_checks(cfg)
        req = requirements_check()

        venv_dir = ROOT / ".venv"
        report = {
            "timestamp": now_iso(),
            "version": VERSION,
            "python": {
                "version": sys.version.split()[0],
                "exe": sys.executable,
                "venv": str(venv_dir),
                "is_venv": str(sys.prefix).replace("\\", "/").startswith(
                    str(venv_dir).replace("\\", "/")),
            },
            "platform": {
                "system": platform.system(),
                "release": platform.release(),
                "machine": platform.machine(),
                "node": platform.node(),
            },
            "monitors": _monitors(cfg),
            "extras": probe,
            "doctor": doctor,
            "requirements": {
                "ok": req.get("ok"),
                "summary": (req.get("data") or {}).get("summary"),
                "groups": {k: (req.get("data") or {}).get(k)
                           for k in ("missing", "extra", "version_mismatch")},
            },
        }

        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        if out_path:
            json_path = Path(out_path)
            json_path.parent.mkdir(parents=True, exist_ok=True)
        else:
            json_path = REPORTS_DIR / f"env-report-{time.strftime('%Y%m%d-%H%M%S')}.json"
        md_path = json_path.with_suffix(".md")
        json_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        md_path.write_text(_report_md(report), encoding="utf-8")

        return envelope("pack.env_report", {
            "json": str(json_path),
            "md": str(md_path),
            "requirements_ok": bool(req.get("ok")),
            "doctor_ok": bool(doctor.get("ok")),
        })
    except Exception as e:
        return envelope("pack.env_report", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


# ------------------------------------------------------------ 启动器
def _launcher_text() -> str:
    return (
        "@echo off\r\n"
        "rem Mindreach launcher: Mindreach.cmd <command> [args]\r\n"
        "setlocal\r\n"
        'set "DP_HOME=%~dp0"\r\n'
        'set "PY=%DP_HOME%.venv\\Scripts\\python.exe"\r\n'
        'if not exist "%PY%" (\r\n'
        "  echo [Mindreach] 未找到虚拟环境 .venv，当前目录: %DP_HOME%\r\n"
        "  echo [Mindreach] 请先运行 setup.cmd 完成环境安装，步骤见 INSTALL.md\r\n"
        '  echo [Mindreach] setup.cmd 路径: %DP_HOME%setup.cmd\r\n'
        "  exit /b 1\r\n"
        ")\r\n"
        '"%PY%" -X utf8 "%DP_HOME%dp\\cli.py" %*\r\n'
        "exit /b %ERRORLEVEL%\r\n"
    )


def make_launcher(force: bool = False) -> dict:
    """生成/校验免手配启动器。

    Windows 文件系统大小写不敏感，启动器文件名按 ``Mindreach.cmd`` 登记；
    现有同名启动器已承担角色时只做校验，不新建重复文件。

    启动器三要素：定位自身目录（``%~dp0``）、venv python（``.venv\\Scripts\\python.exe``）、
    透传参数（``%*``）。venv 缺失时打印安装指引与 ``setup.cmd`` 路径，不静默失败。

    已存在但要素不齐：默认只报告不覆盖（``force=True`` 才重写）。
    """
    try:
        target = ROOT / LAUNCHER_NAME
        existing = ROOT / EXISTING_LAUNCHER
        expected = _launcher_text()
        path = existing if existing.exists() else target

        if path.exists():
            cur = path.read_text(encoding="utf-8-sig")
            elements = {
                "self_dir": "%~dp0" in cur,
                "venv_py": ".venv\\Scripts\\python.exe" in cur,
                "passthrough": "%*" in cur,
            }
            has_guidance = "setup.cmd" in cur
            ok = all(elements.values())
            if ok and not force:
                note = ("现有 Mindreach.cmd 已承担启动器角色，未新建重复文件"
                        if has_guidance else
                        "现有启动器要素齐备；venv 缺失提示未带 setup.cmd 路径，force=True 可重写")
                return envelope("pack.make_launcher", {
                    "path": str(path), "action": "validated_existing",
                    "created": False, "elements": elements,
                    "setup_hint_in_msg": has_guidance, "note": note,
                })
            if not ok and not force:
                return envelope("pack.make_launcher", ok=False,
                                 code="DIFF_NOT_OVERWRITTEN",
                                 msg="现有启动器缺少要素，未覆盖（force=True 才重写）",
                                 data={"path": str(path), "elements": elements})
            path.write_text(expected, encoding="utf-8")
            return envelope("pack.make_launcher", {
                "path": str(path), "action": "rewritten", "overwritten": True,
            })

        target.write_text(expected, encoding="utf-8")
        return envelope("pack.make_launcher", {
            "path": str(target), "action": "created", "created": True,
        })
    except Exception as e:
        return envelope("pack.make_launcher", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


# ------------------------------------------------------------ 交付清单
def _vcs_status() -> dict:
    """检查 data/ 是否被版本库跟踪。无 .git 时按未入库处理并提示补忽略。"""
    git_dir = ROOT / ".git"
    gitignore = ROOT / ".gitignore"
    if not git_dir.exists():
        ignored = False
        if gitignore.exists():
            gi = gitignore.read_text(encoding="utf-8-sig")
            ignored = any(s.strip() in ("data/", "data", "/data/") for s in gi.splitlines())
        detail = "未检测到 .git 版本库；data/ 当前未被任何清单跟踪"
        detail += "（.gitignore 已排除 data/）" if ignored else "（建议在 .gitignore 加入 data/）"
        return {"ok": True, "detail": detail}
    try:
        proc = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "data/"],
            capture_output=True, text=True, timeout=30,
        )
        tracked = [l for l in proc.stdout.splitlines() if l.strip()]
        if tracked:
            return {"ok": False, "detail": f"data/ 被跟踪文件 {len(tracked)} 个: {tracked[:5]}"}
        return {"ok": True, "detail": "data/ 未被 git 跟踪"}
    except Exception as e:
        return {"ok": False, "detail": f"git 检查失败: {type(e).__name__}: {e}"}


def _scan_log_secrets() -> list[dict]:
    """扫 logs/*.jsonl 是否含凭据形态；命中只记文件/行号/形态，不回显片段。"""
    hits: list[dict] = []
    logdir = LOGDIR
    if not logdir.exists():
        return hits
    for lf in logdir.glob("*.jsonl"):
        try:
            lines = lf.read_text(encoding="utf-8-sig").splitlines()
        except Exception:
            continue
        for ln, line in enumerate(lines, 1):
            for rx in _SECRET_PATTERNS:
                if rx.search(line):
                    hits.append({"file": lf.name, "line": ln, "shape": rx.pattern})
                    break
    return hits


def check_delivery() -> dict:
    """交付清单校验：必需文件、data/ 不入库、日志无密钥形态。"""
    try:
        items: list[dict] = []

        for rel in REQUIRED_FILES:
            p = ROOT / rel
            items.append({"item": f"file:{rel}", "ok": p.exists(), "detail": str(p)})

        dp_dir = ROOT / "dp"
        py_files = sorted(p.name for p in dp_dir.glob("*.py")) if dp_dir.exists() else []
        items.append({
            "item": "dir:dp/*.py", "ok": len(py_files) > 0,
            "detail": f"{len(py_files)} 个模块: {', '.join(py_files)}",
        })

        vcs = _vcs_status()
        items.append({"item": "vcs:data_dir_excluded", "ok": vcs["ok"], "detail": vcs["detail"]})

        secret_hits = _scan_log_secrets()
        items.append({
            "item": "logs:no_secret", "ok": not secret_hits,
            "detail": "未发现 sk-/Bearer/api_key= 形态" if not secret_hits
                      else f"{len(secret_hits)} 处命中（见 secret_hits）",
        })

        ok = all(i["ok"] for i in items)
        return envelope("pack.check_delivery", {
            "ok": ok, "items": items, "secret_hits": secret_hits,
        })
    except Exception as e:
        return envelope("pack.check_delivery", ok=False, code="EXC",
                        msg=f"{type(e).__name__}: {e}")


def cli(argv: list[str]) -> dict:
    """CLI 入口（由 dp.cli 的扩展桥接调用）：pack <action> [--force] [--out PATH]。"""
    acts = {
        "env-report": lambda: env_report(_opt(argv, "--out")),
        "requirements-check": requirements_check,
        "make-launcher": lambda: make_launcher(force="--force" in argv),
        "check-delivery": check_delivery,
    }
    act = (argv[0] if argv else "") or "check-delivery"
    fn = acts.get(act)
    if fn is None:
        return envelope("pack", ok=False, code="BAD_OP",
                        msg=f"未知动作 {act}；可用: {', '.join(acts)}")
    return fn()


def _opt(argv: list[str], flag: str) -> str | None:
    if flag in argv:
        i = argv.index(flag)
        if i + 1 < len(argv):
            return argv[i + 1]
    return None


if __name__ == "__main__":
    from .util import emit
    emit(check_delivery())

