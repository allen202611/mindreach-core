# -*- coding: utf-8 -*-
"""selftest_guard.py — Qiaoshou 自我保护 T0/T1/T2 离线自检（合约 §2.5，≥7 例）。

纪律：
- 全部写操作落在 ``tempfile`` 沙箱，不碰真实安装目录、不碰真实服务/进程；
- 真实机只做只读探测（status()）；
- 事件口径：``unauthorized_removal`` / ``uninstall_denied`` / ``unauthorized_kill``，
  语义「未经授权」；程序不做法律定性。

跑法：
    & 'D:\\Apps\\Qiaoshou\\.venv\\Scripts\\python.exe' -X utf8 selftest_guard.py --text
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp.guard import Guard, LIMITS  # noqa: E402
from dp.guard.audit import AuditLog  # noqa: E402

#: 红线符号（出现即不通过）。扫描范围仅 dp/guard 源码。
FORBIDDEN_SYMBOLS = [
    "TerminateProcess", "CreateRemoteThread", "WriteProcessMemory",
    "SetWindowsHookEx", "ZwProtectVirtualMemory", "NtQueryInformationProcess",
    "ZwProtect", "NtQuery", "windbg",
]
#: 法律定性词（口径红线）：程序不判定，只判定「未经授权」
FORBIDDEN_WORDS = ["违法", "非法", "黑产"]

RESULTS: list[dict] = []


def case(name: str):
    def deco(fn):
        RESULTS.append({"name": name, "fn": fn})
        return fn
    return deco


def _records(g: Guard, ev: str) -> list[dict]:
    return [r for r in g.audit.read_all() if r.get("ev") == ev]


def _make_tree(root: Path) -> None:
    """在沙箱里造一棵假的受保护源码树。"""
    pkg = root / "dp" / "app"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "alpha.py").write_text('ALPHA = "v1"\n', encoding="utf-8")
    (pkg / "beta.py").write_text('BETA = "v1"\n', encoding="utf-8")


def _fresh_guard(root: Path) -> Guard:
    g = Guard(root=root, state_dir=root / "data" / "guard", dry_run=False)
    # 自检节奏加快：轮询间隔 0.1s
    g.policy.watchdog_interval_s = 0.1
    return g


# ---------------------------------------------------------- 1. 清单校验通过
@case("01 init_manifest 后 verify 返回 ok")
def c1(root: Path) -> tuple[bool, str]:
    g = _fresh_guard(root)
    g.init_manifest()
    v = g.verify()
    ok = bool(v["ok"]) and not v["changed"] and not v["missing"] and not v["extra"]
    return ok, f"verify ok={v['ok']} changed={len(v['changed'])} missing={len(v['missing'])} extra={len(v['extra'])}"


# ---------------------------------------------------------- 2. 篡改 → changed + degraded
@case("02 篡改后 verify 报 changed、审计 integrity_fail、mode=degraded")
def c2(root: Path) -> tuple[bool, str]:
    g = _fresh_guard(root)
    g.init_manifest()
    alpha = root / "dp" / "app" / "alpha.py"
    alpha.write_text('ALPHA = "TAMPERED"\n', encoding="utf-8")
    v = g.verify()
    status = g.status()
    has_fail = bool(_records(g, "integrity_fail"))
    ok = (not v["ok"] and len(v["changed"]) == 1 and has_fail
          and status["mode"] == "degraded")
    return ok, (f"changed={[e['path'] for e in v['changed']]} mode={status['mode']} "
                f"why={status['why']}")


# ---------------------------------------------------------- 3. repair 回填复原
@case("03 repair 从备份回填后 verify 回到 ok，审计有 repair")
def c3(root: Path) -> tuple[bool, str]:
    g = _fresh_guard(root)
    g.init_manifest()
    alpha = root / "dp" / "app" / "alpha.py"
    alpha.write_text('ALPHA = "TAMPERED"\n', encoding="utf-8")
    g.verify()
    r = g.repair()
    v = g.verify()
    has_repair = bool(_records(g, "repair"))
    ok = v["ok"] and has_repair and len(r["restored"]) >= 1
    return ok, f"restored={r['restored']} verify_ok={v['ok']}"


# ---------------------------------------------------------- 4. 删文件 → unauthorized_removal
@case("04 删除文件 detect_removal 报 unauthorized_removal")
def c4(root: Path) -> tuple[bool, str]:
    g = _fresh_guard(root)
    g.init_manifest()
    beta = root / "dp" / "app" / "beta.py"
    beta.unlink()
    r = g.detect_removal()
    ev = [x["ev"] for x in g.audit.read_all()]
    ok = "unauthorized_removal" in ev and any("beta.py" in x for x in r["removed"])
    return ok, f"removed={r['removed']} events={ev}"


# ---------------------------------------------------------- 5. 卸载码：错码拒绝 / 正码出计划
@case("05 错码 UNINSTALL_DENIED + 审计 uninstall_denied；正码出计划 + uninstall_authorized")
def c5(root: Path) -> tuple[bool, str]:
    g = _fresh_guard(root)
    g.init_manifest()
    made = g.make_code()
    code = made["code"]
    denied = g.uninstall(code="NOT-A-CODE", plan_only=True)
    aud_denied = bool(_records(g, "uninstall_denied"))
    allowed = g.uninstall(code=code, plan_only=True)
    aud_allowed = bool(_records(g, "uninstall_authorized"))
    auth_file = root / "logs" / "guard_uninstall_authorized.json"
    ok = (denied["ok"] is False and denied["code"] == "UNINSTALL_DENIED"
          and aud_denied and allowed["ok"] and aud_allowed and auth_file.exists())
    return ok, (f"denied_code={denied['code']} plan_steps="
                f"{len(allowed['data']['plan']['steps'])} auth_file={auth_file.exists()}")


# ---------------------------------------------------------- 6. 授权码不落明文 / 重复不覆盖
@case("06 make_code 重复不覆盖；明文码不出现在 data/ 任何文件")
def c6(root: Path) -> tuple[bool, str]:
    g = _fresh_guard(root)
    first = g.make_code()
    code = first["code"]
    second = g.make_code()
    leaked: list[str] = []
    data_dir = root / "data"
    for f in data_dir.rglob("*"):
        if f.is_file():
            text = f.read_text(encoding="utf-8", errors="replace")
            if code in text:
                leaked.append(str(f.relative_to(root)))
    ok = (second["existing"] is True and second["code"] is None
          and not leaked and re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{4}", code) is not None)
    return ok, f"existing={second['existing']} leaked={leaked}"


# ---------------------------------------------------------- 7. 看门狗：异常退出留证 + 退避重启一次
@case("07 看门狗 once：子进程退出记 unauthorized_kill，restored=1 并退避重启一次")
def c7(root: Path) -> tuple[bool, str]:
    g = _fresh_guard(root)
    g.init_manifest()
    child = [sys.executable, "-X", "utf8", "-c", "import time; time.sleep(0.5)"]
    snap = g.supervise(target_cmd=child, once=True)
    ev = [x["ev"] for x in g.audit.read_all()]
    ok = snap["restored"] == 1 and snap["kill_events"] == 1 and "unauthorized_kill" in ev
    return ok, f"snapshot={snap}"


# ---------------------------------------------------------- 8. 限速：超限只告警不再拉起
@case("08 restore_max_per_hour=1：第二次重启被限速（throttled，restored 不增长）")
def c8(root: Path) -> tuple[bool, str]:
    g = _fresh_guard(root)
    g.policy.restore_max_per_hour = 1
    g.init_manifest()
    child = [sys.executable, "-X", "utf8", "-c", "import time; time.sleep(0.5)"]
    first = g.supervise(target_cmd=child, once=True)
    second = g.supervise(target_cmd=child, once=True)
    ok = (first["restored"] == 1 and second["throttled"] >= 1
          and second["restored"] == 1)
    return ok, f"first={first} second={second}"


# ---------------------------------------------------------- 9. 红线符号自查
@case("09 源码不含红线符号与法律定性词")
def c9(root: Path) -> tuple[bool, str]:
    guard_dir = ROOT / "dp" / "guard"
    hits: list[str] = []
    for f in sorted(guard_dir.glob("*.py")):
        text = f.read_text(encoding="utf-8")
        for sym in FORBIDDEN_SYMBOLS + FORBIDDEN_WORDS:
            if sym in text:
                hits.append(f"{f.name}:{sym}")
    ok = not hits
    return ok, f"hits={hits}"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="selftest_guard")
    parser.add_argument("--text", action="store_true", help="人类可读输出")
    args = parser.parse_args(argv)

    # 每个用例独立沙箱：文件篡改/删除/授权码秘钥互不污染
    report: list[dict] = []
    for fn in (c1, c2, c3, c4, c5, c6, c7, c8):
        sb = Path(tempfile.mkdtemp(prefix="dp-guard-selftest-"))
        _make_tree(sb)
        try:
            ok, detail = fn(sb)
        except Exception as e:  # 自检自身异常也算失败
            ok, detail = False, f"{type(e).__name__}: {e}"
        report.append({"name": fn.__name__, "ok": ok, "detail": detail})

    # 红线自查（不依赖沙箱）
    try:
        ok, detail = c9(Path(tempfile.gettempdir()))
    except Exception as e:
        ok, detail = False, f"{type(e).__name__}: {e}"
    report.append({"name": c9.__name__, "ok": ok, "detail": detail})

    passed = sum(1 for r in report if r["ok"])
    total = len(report)

    if args.text:
        print(f"selftest_guard: {passed}/{total} 通过")
        for r in report:
            mark = "OK  " if r["ok"] else "FAIL"
            print(f" [{mark}] {r['name']}: {r['detail']}")
    else:
        print(json.dumps({"passed": passed, "total": total, "report": report},
                          ensure_ascii=False, indent=2))
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
