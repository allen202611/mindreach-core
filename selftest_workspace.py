# -*- coding: utf-8 -*-
"""线6 自测：workspace 配置化的单屏 / 多屏 / 缺失配置三分支 + 几何判定。

跑法：.venv\\Scripts\\python.exe -X utf8 selftest_workspace.py
原则：全部用注入的显示器夹具，不枚举真机、不发任何真实窗口动作。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import workspace  # noqa: E402

STEPS: list[dict] = []


def step(name: str, ok: bool, detail: str = "") -> None:
    STEPS.append({"step": name, "ok": bool(ok), "detail": detail})
    print(("OK  " if ok else "!!  ") + name + (f"  {detail}" if detail else ""))


MONO = [{"index": 0, "device": "DISPLAY1", "rect": [0, 0, 1920, 1080],
         "primary": True, "portrait": False, "dpi": 96}]

DUAL = [
    {"index": 0, "device": "DISPLAY2", "rect": [-900, -60, 900, 1440],
     "primary": False, "portrait": True, "dpi": 96},
    {"index": 1, "device": "DISPLAY1", "rect": [0, 0, 1920, 1080],
     "primary": True, "portrait": False, "dpi": 96},
]


def main() -> int:
    # 1. 单屏默认：整屏工作区，无保护区
    res = workspace.resolved({}, monitors=MONO)
    step("单屏默认 source=default", res["source"] == "default" and res["code"] == "OK",
         str(res["code"]))
    step("单屏工作区=整屏", res["workspace"] == [[0, 0, 1920, 1080]], str(res["workspace"]))
    step("单屏保护区为空", res["protected"] == [], str(res["protected"]))

    # 2. 多屏默认：主屏保护区，其余工作区（不按 x 正负猜）
    res = workspace.resolved({}, monitors=DUAL)
    step("多屏默认 code=OK", res["code"] == "OK", str(res["code"]))
    step("多屏主屏=保护区", res["protected"] == [[0, 0, 1920, 1080]], str(res["protected"]))
    step("多屏副屏=工作区", res["workspace"] == [[-900, -60, 900, 1440]], str(res["workspace"]))

    # 3. 显式配置：按 device 选择
    cfg = {"workspace": {"displays": ["DISPLAY2"], "min_overlap": 0.5},
           "protected": {"displays": ["DISPLAY1"]}}
    res = workspace.resolved(cfg, monitors=DUAL)
    step("显式配置 source=config", res["source"] == "config" and res["code"] == "OK")
    step("显式配置工作区/保护区正确",
         res["workspace"] == [[-900, -60, 900, 1440]] and res["protected"] == [[0, 0, 1920, 1080]])

    # 4. 配置指向不存在的显示器 → CONFIG_INVALID，保守退化
    bad = {"workspace": {"displays": ["DISPLAY9"]}}
    res = workspace.resolved(bad, monitors=DUAL)
    step("悬空显示器选择器 → CONFIG_INVALID", res["code"] == workspace.CONFIG_INVALID, str(res["code"]))

    # 5. 配置段类型错误 → CONFIG_INVALID
    bad2 = {"workspace": {"displays": "DISPLAY2"}}
    res = workspace.resolved(bad2, monitors=DUAL)
    step("displays 非数组 → CONFIG_INVALID", res["code"] == workspace.CONFIG_INVALID, str(res["code"]))

    # 6. 零显示器 → WORKSPACE_UNKNOWN
    res = workspace.resolved({}, monitors=[])
    step("零显示器 → WORKSPACE_UNKNOWN", res["code"] == workspace.UNKNOWN, str(res["code"]))

    # 7. 判定：竖屏点在工作区，主屏点不在
    ws_pt = workspace.is_workspace_rect(cfg, [-450, 700, 100, 100])
    step("竖屏矩形判为工作区", ws_pt["inside"] and ws_pt["code"] == "OK", str(ws_pt))
    pr_pt = workspace.is_protected_rect(cfg, [960, 540, 100, 100])
    step("主屏矩形判为保护区", pr_pt["inside"] and pr_pt["code"] == "OK", str(pr_pt))
    ws_pr = workspace.is_workspace_rect(cfg, [960, 540, 100, 100])
    step("主屏矩形不在工作区", not ws_pr["inside"] and ws_pr["code"] == "NOT_WORKSPACE")

    # 8. 不确定配置：缺失且枚举不到时必须保守，不放行
    res = workspace.is_workspace_rect({}, [0, 0, 100, 100], monitors=None) if False else None
    # 直接构造：monitors=[] 触发 unknown
    unknown_res = workspace.resolved({}, monitors=[])
    step("不确定时工作区矩形为空", unknown_res["workspace"] == [])

    # 9. filter_windows 筛分
    wins = [
        {"hwnd": 1, "title": "竖屏窗口", "rect": [-450, 700, 400, 600]},
        {"hwnd": 2, "title": "主屏窗口", "rect": [100, 100, 600, 400]},
        {"hwnd": 3, "title": "无矩形", "rect": None},
    ]
    flt = workspace.filter_windows(cfg, wins)
    step("filter 保留竖屏窗口", [w["hwnd"] for w in flt["kept"]] == [1], str(flt["kept"]))
    step("filter 剔除主屏/无矩形",
         [d["window"]["hwnd"] for d in flt["dropped"]] == [2, 3], str(flt["dropped"]))

    # 10. 归位：保护区窗口拒绝移动；无控制对象保守返回
    class FakeCtrl:
        def window_list(self):
            return [{"hwnd": 9, "rect": [100, 100, 600, 400], "title": "主屏"}]

    r = workspace.ensure_window_onscreen(cfg, 9, FakeCtrl())
    step("保护区窗口拒绝归位", r["code"] == "PROTECTED_REJECT" and not r["moved"], str(r))
    r = workspace.ensure_window_onscreen(cfg, 9, None)
    step("无控制对象 → UNKNOWN", r["code"] == workspace.UNKNOWN, str(r))

    # 11. 源码级约束：代码（去掉模块 docstring 与注释）不得出现 x<0 这类坐标启发式
    src_lines = []
    in_doc = False
    for line in (ROOT / "dp" / "workspace.py").read_text(encoding="utf-8").splitlines():
        if '"""' in line:
            in_doc = not in_doc
            continue
        if in_doc:
            continue
        if line.lstrip().startswith("#"):
            continue
        src_lines.append(line)
    code = "\n".join(src_lines)
    step("源码无 x<0 硬编码判定", ("x < 0" not in code) and ("x<0" not in code)
         and ("[0] < 0" not in code))

    bad = [s for s in STEPS if not s["ok"]]
    print(json.dumps({"ok": not bad, "total": len(STEPS), "failed": bad},
                     ensure_ascii=False, indent=2))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
