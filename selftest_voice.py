# -*- coding: utf-8 -*-
"""语音层离线自测（不依赖麦克风 / 不依赖识别模型 / 不动界面）。

用法：
  .venv\\Scripts\\python.exe selftest_voice.py            # 全部纯函数用例
  .venv\\Scripts\\python.exe selftest_voice.py -v         # 逐条打印
  .venv\\Scripts\\python.exe selftest_voice.py --regress  # 顺带查 L0 规则是否齐（缺了只提醒不判失败）
"""
from __future__ import annotations

import sys

from dp.voice.selftest import run_all


def main(argv: list[str]) -> int:
    verbose = "-v" in argv or "--verbose" in argv
    r = run_all(verbose=True)
    print(f"\n语音层自测：{r['total'] - r['failed']}/{r['total']} 通过")
    if "--regress" in argv:
        from dp.voice import dispatch, registry
        missing = []
        for c in registry.COMMANDS:
            if not registry.enabled(c) or c["action"] != "l0" or not c.get("rule"):
                continue
            if not dispatch.has_rule(c["rule"]):
                missing.append(f"{c['id']}:{c['rule']}")
        print("L0 规则缺失：" + ("、".join(missing) if missing else "无"))
    if not r["ok"]:
        for row in r["rows"]:
            if not row["ok"]:
                print("  FAIL", row["case"], "->", row.get("why"))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
