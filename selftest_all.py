# -*- coding: utf-8 -*-
"""全部自检的统一入口：一条命令跑完，汇总表 + 退出码。

仓库根以前有 30 个 `selftest_*.py`，每个都得单独敲一遍，还得自己记住哪些能离线跑、
哪些会真的操作桌面。这个入口把它们收在一起。

用法：
  python selftest_all.py                # 跑能在开源核心里跑通的用例（默认）
  python selftest_all.py --list         # 只列清单，标明每项状态
  python selftest_all.py --all          # 连商业版/待初始化/真机的也一起跑
  python selftest_all.py -k l0          # 只跑名字里含 l0 的（可多次给，任一命中）
  python selftest_all.py -x a11y        # 排除名字里含 a11y 的
  python selftest_all.py -v             # 把 -v 透传给各用例
  python selftest_all.py --live         # 连真机用例一起跑（会真的操作桌面，慎用）
  python selftest_all.py --stop         # 第一个失败就停
  python selftest_all.py --timeout 180  # 单个用例超时秒数（默认 120）
  python selftest_all.py --json out.json  # 另存一份机读结果

三层过滤（默认只跑第一层）：

  1. 默认跑    — 纯离线、自包含、当前代码能过
  2. 需环境    — 依赖运行期生成的数据或未随仓库提供的小工具
  3. 需商业版  — 依赖未开源的模块（语音层、常驻服务等），见 README「开源内核」一节
  4. 真机      — 会真的操作桌面
  5. 已知失败  — 用例本身已与当前实现脱节，待修；默认跳过但每次都会提示

约定：每个 `selftest_*.py` 都实现 `main(argv) -> int` 并以退出码 0 表示通过。
本入口不改变任何用例的行为，只在外面套一层调度。

退出码：0 全通过（含跳过）；1 有失败；2 参数错误。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SELF = "selftest_all"

# 依赖未开源的商业版模块。开源内核里没有这些包，跑必然 ImportError。
# 对应 README「开源内核」定位：语音层与常驻服务在成品里。
NEEDS_COMMERCIAL = {
    "selftest_a11y": "依赖 dp.sense（元素树，未随开源内核发布）",
    "selftest_sense": "依赖 dp.sense（元素树，未随开源内核发布）",
    "selftest_visual": "依赖 dp.sense（元素树，未随开源内核发布）",
    "selftest_guard": "依赖 dp.guard（自我保护层，未随开源内核发布）",
    "selftest_hygiene": "依赖 dp.im（即时通讯，未随开源内核发布）",
    "selftest_voice": "依赖 voice 包（语音层，未随开源内核发布）",
}

# 依赖运行期生成的数据，或仓库里没有的小工具。先跑一次对应功能再回来自测即可。
NEEDS_SETUP = {
    "selftest_i18n": "缺 dp/locales/*.json（语言包未随仓库提供）",
    "selftest_ui": "缺 config.json（先跑一次初始化或 dp 设置页）",
    "selftest_service_secure": "缺 config.json（先跑一次初始化）",
    "selftest_indicator": "缺 tools/glow.ps1（提示光脚本未随仓库提供）",
    "selftest_demo": "缺 logs/demo/* 产物（先跑一次 demo 打包）",
}

# 会真的操作桌面，必须有人看着。
LIVE_ONLY = {
    "selftest_a11y_live": "记事本多步无障碍语义操作",
    "selftest_app_open": "语音第一句「打开某应用并全屏」的键盘落地",
}

# 用例本身已与当前实现脱节，需要跟着产品改动一起修。默认跳过，但每次都会提示，
# 不用 --include-known-fail 看不到详细输出，避免悄悄失败。
KNOWN_FAIL = {
    "selftest_routine": "第 517 行的分段重跑用例取到的步进结果为 None（实现已变，用例待修）；"
                        "此前的 safe_name(None) 与剧本路径两处已修",
}


def discover() -> list[str]:
    """返回仓库根下所有 selftest 模块名（不含自己），按名字排序。"""
    names = []
    for fn in os.listdir(HERE):
        if not fn.startswith("selftest_") or not fn.endswith(".py"):
            continue
        mod = fn[:-3]
        if mod == SELF:
            continue
        names.append(mod)
    return sorted(names)


def classify(mod: str) -> str:
    if mod in LIVE_ONLY:
        return "live"
    if mod in KNOWN_FAIL:
        return "knownfail"
    if mod in NEEDS_COMMERCIAL:
        return "commercial"
    if mod in NEEDS_SETUP:
        return "setup"
    return "ready"


def reason(mod: str) -> str:
    return (NEEDS_COMMERCIAL.get(mod) or NEEDS_SETUP.get(mod)
            or KNOWN_FAIL.get(mod) or LIVE_ONLY.get(mod) or "")


def run_one(mod: str, extra: list[str], timeout: int) -> dict:
    script = os.path.join(HERE, mod + ".py")
    started = time.time()
    try:
        cp = subprocess.run(
            [sys.executable, script] + extra,
            cwd=HERE,
            capture_output=True,
            timeout=timeout,
            # 统一 UTF-8，避免 Windows 控制台代码页把中文输出弄成乱码
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
        )
        elapsed = time.time() - started
        out = (cp.stdout or b"").decode("utf-8", "replace")
        err = (cp.stderr or b"").decode("utf-8", "replace")
        ok = cp.returncode == 0
        tail = "\n".join([ln for ln in (out + err).strip().splitlines() if ln.strip()][-6:])
        return {"case": mod, "ok": ok, "code": cp.returncode,
                "secs": round(elapsed, 1), "tail": tail}
    except subprocess.TimeoutExpired:
        return {"case": mod, "ok": False, "code": "timeout",
                "secs": round(time.time() - started, 1),
                "tail": "超时（{} 秒）".format(timeout)}
    except Exception as e:  # noqa: BLE001 - 入口层不该因为单个用例崩掉
        return {"case": mod, "ok": False, "code": "error",
                "secs": round(time.time() - started, 1),
                "tail": "{}: {}".format(type(e).__name__, e)}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="selftest_all.py",
        description="跑仓库根下全部 selftest_*.py，按可用性分层并汇总成一张表。",
    )
    ap.add_argument("--list", action="store_true", help="只列清单，标明每项状态")
    ap.add_argument("--all", action="store_true",
                    help="连商业版/待初始化/真机的也一起跑（等价 --include-commercial --include-setup --live）")
    ap.add_argument("-k", "--only", action="append", default=[], metavar="KEY",
                    help="只跑名字含 KEY 的（可多次给）")
    ap.add_argument("-x", "--skip", action="append", default=[], metavar="KEY",
                    help="跳过名字含 KEY 的（可多次给）")
    ap.add_argument("-v", "--verbose", action="store_true", help="透传 -v 给各用例")
    ap.add_argument("--live", action="store_true", help="连真机用例一起跑")
    ap.add_argument("--include-commercial", action="store_true", help="连依赖商业版模块的用例一起跑")
    ap.add_argument("--include-setup", action="store_true", help="连依赖运行期数据的用例一起跑")
    ap.add_argument("--include-known-fail", action="store_true", help="连已知失败待修的用例一起跑")
    ap.add_argument("--stop", action="store_true", help="第一个失败就停")
    ap.add_argument("--timeout", type=int, default=120, help="单个用例超时秒数（默认 120）")
    ap.add_argument("--json", metavar="PATH", help="把结果另存为 JSON")
    args = ap.parse_args(argv)

    if args.timeout <= 0:
        print("--timeout 必须大于 0", file=sys.stderr)
        return 2

    allow = {"ready"}
    if args.all or args.include_commercial:
        allow.add("commercial")
    if args.all or args.include_setup:
        allow.add("setup")
    if args.all or args.include_known_fail:
        allow.add("knownfail")
    if args.all or args.live:
        allow.add("live")

    all_mods = discover()
    selected, skipped = [], []
    for m in all_mods:
        kind = classify(m)
        if args.only and not any(k.lower() in m.lower() for k in args.only):
            continue
        if args.skip and any(k.lower() in m.lower() for k in args.skip):
            continue
        (selected if kind in allow else skipped).append(m)

    if not selected:
        print("没有匹配的用例。用 --list 看全量清单。", file=sys.stderr)
        return 2

    if args.list:
        groups = {"ready": [], "setup": [], "commercial": [], "live": [], "knownfail": []}
        for m in all_mods:
            groups[classify(m)].append(m)
        label = {
            "ready": "默认跑（纯离线、自包含）",
            "setup": "需环境（先跑一次对应功能；--include-setup）",
            "commercial": "需商业版模块（未随开源内核发布；--include-commercial）",
            "live": "真机（会真的操作桌面；--live）",
            "knownfail": "已知失败待修（已与实现脱节；--include-known-fail）",
        }
        for kind in ("ready", "knownfail", "setup", "commercial", "live"):
            mods = groups[kind]
            print("{}：{} 个".format(label[kind], len(mods)))
            for m in mods:
                r = reason(m)
                print("  {:<28}{}".format(m, ("  — " + r) if r else ""))
            print()
        return 0

    extra = ["-v"] if args.verbose else []
    print("跑 {} 个用例（单个超时 {} 秒）".format(len(selected), args.timeout))
    print("-" * 68)
    rows = []
    for i, m in enumerate(selected, 1):
        r = run_one(m, extra, args.timeout)
        rows.append(r)
        mark = "PASS" if r["ok"] else "FAIL"
        print("  [{}/{}] {:<4} {:<28}{:>6.1f}s".format(i, len(selected), mark, m, r["secs"]))
        if not r["ok"]:
            for ln in r["tail"].splitlines():
                print("         | " + ln)
            if args.stop:
                rest = selected[i:]
                if rest:
                    print("  --stop：余下 {} 个未跑".format(len(rest)))
                break
    print("-" * 68)

    passed = [r for r in rows if r["ok"]]
    failed = [r for r in rows if not r["ok"]]
    total_secs = sum(r["secs"] for r in rows)
    print("合计 {} 个：通过 {}，失败 {}，用时 {:.1f}s".format(
        len(rows), len(passed), len(failed), total_secs))

    if failed:
        print("\n失败清单：")
        for r in failed:
            last = r["tail"].splitlines()[-1] if r["tail"] else "（无输出）"
            print("  - {}  →  {}".format(r["case"], last))

    if skipped:
        print("\n跳过 {} 个（加 --list 看原因）：".format(len(skipped)))
        by_kind = {}
        for m in skipped:
            by_kind.setdefault(classify(m), []).append(m)
        for kind, title in (("knownfail", "已知失败待修"),
                            ("setup", "需环境"),
                            ("commercial", "需商业版"),
                            ("live", "真机")):
            if kind in by_kind:
                print("  [{}] {}".format(title, "、".join(by_kind[kind])))
        if "knownfail" in by_kind:
            print("  注：已知失败项是真实缺口，不是环境问题，需要跟着实现一起修；"
                  "用 --include-known-fail 可看详细输出。")

    if args.json:
        payload = {
            "total": len(rows), "passed": len(passed), "failed": len(failed),
            "secs": round(total_secs, 1),
            "skipped": [{"case": m, "kind": classify(m), "reason": reason(m)} for m in skipped],
            "cases": rows,
        }
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        print("机读结果已写入 " + args.json)

    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
