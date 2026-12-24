# -*- coding: utf-8 -*-
"""发布前资源断言：缺运行期文件就让打包失败，不要打出一个残包。

背景：`dp/i18n.py` 在运行时按 `Path(__file__).with_name("locales")` 读语言包，
`dp/l0.py` 运行时要读 `rules/l0/*.json`。这些没有 import 语句，compileall 照样过，
测试也可能因为"缺了就回落中文"而静默通过——打包时漏掉一个目录，要到用户机器上
才发现。所以把"必须有"的东西写成断言，在出包前跑一次。

用法：
  python tools/pack_check.py            # 检查，缺东西退出码 1
  python tools/pack_check.py --text     # 人读格式

退出码：0 齐全；1 有缺失或不合法。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 运行期真的会被读到的资源。加新资源时同步往这里加，别只往包里塞。
REQUIRED_FILES = {
    "dp/locales/en-US.json": "英文语言包（dp/i18n.py 运行时读，缺了英文界面静默回落中文）",
}

REQUIRED_GLOBS = {
    "rules/l0/*.json": ("L0 规则库", 10),
    "examples/routines/*.json": ("示例剧本", 1),
}


def _check_json(path: Path) -> str | None:
    try:
        with path.open(encoding="utf-8") as fh:
            json.load(fh)
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {e}"
    return None


def check() -> list[dict]:
    problems: list[dict] = []

    for rel, why in REQUIRED_FILES.items():
        p = ROOT / rel
        if not p.is_file():
            problems.append({"kind": "missing", "path": rel, "why": why})
            continue
        err = _check_json(p)
        if err:
            problems.append({"kind": "bad_json", "path": rel, "why": err})
            continue
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data:
            problems.append({"kind": "empty", "path": rel, "why": "应是扁平 dict 且非空"})
        elif any(not str(v).strip() for v in data.values()):
            problems.append({"kind": "empty_value", "path": rel, "why": "有空译文"})

    for pattern, (label, minimum) in REQUIRED_GLOBS.items():
        files = sorted(ROOT.glob(pattern))
        if len(files) < minimum:
            problems.append({"kind": "too_few", "path": pattern,
                             "why": f"{label}只有 {len(files)} 个，至少要 {minimum} 个"})
            continue
        for f in files:
            err = _check_json(f)
            if err:
                problems.append({"kind": "bad_json", "path": str(f.relative_to(ROOT)), "why": err})

    return problems


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="pack_check.py", description="发布前资源断言")
    ap.add_argument("--text", action="store_true", help="人读格式（默认输出 JSON）")
    args = ap.parse_args(argv)

    problems = check()
    if args.text:
        if not problems:
            print("资源齐全，可以打包。")
        else:
            print(f"X 有 {len(problems)} 处问题，不要出包：")
            for p in problems:
                print(f"  - [{p['kind']}] {p['path']}  {p['why']}")
    else:
        print(json.dumps({"ok": not problems, "problems": problems}, ensure_ascii=False, indent=1))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
