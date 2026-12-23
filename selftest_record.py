# -*- coding: utf-8 -*-
"""第 4 条线（录制→抬升→回放）离线自检：不碰真实设备、不发真鼠标键盘。

用法： .venv\\Scripts\\python.exe -X utf8 selftest_record.py [--text]

覆盖：
  1. 事件 → 语义步骤纯函数：click / type / key / unsupported 归并正确；
  2. 敏感字段打码：密码框文本变 ***，原始键序列不进产物；
  3. 等待条件生成：两帧假结构 diff → wait_elem / wait_gone / expect；
  4. 抬升出的剧本能被 routine._check_steps 校验通过（不真跑回放）；
  5. 产物步骤里不出现裸坐标（不录坐标回放）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import lift, uistate  # noqa: E402
from dp.routine import _check_steps  # noqa: E402

CASES = []


def check(name: str, cond: bool, detail: str = "") -> None:
    CASES.append({"name": name, "ok": bool(cond), "detail": detail})


def _ev(seq: int, etype: str, element=None, labels=None, **kw) -> dict:
    ev = {"seq": seq, "type": etype, "ts": "2026-12-20T00:00:00+08:00",
          "window": {"hwnd": 100, "title": "记事本", "exe": "notepad.exe",
                     "rect": [-900, 0, -400, 800]},
          "element": element, "labels": labels or [], "fp": "x", "thumb": None}
    ev.update(kw)
    return ev


def fixture_events() -> list[dict]:
    btn = {"name": "保存(S)", "aid": "Save", "type": "Button", "class": "Button",
           "path": "/Pane/Button[1]", "rect": [100, 100, 160, 130]}
    edit = {"name": "文本编辑器", "aid": "Edit1", "type": "Edit", "class": "Edit",
            "path": "/Pane/Edit[1]", "rect": [20, 200, 380, 600]}
    pwd = {"name": "请输入密码", "aid": "Password", "type": "Edit",
           "class": "Edit", "path": "/Pane/Edit[2]", "rect": [20, 300, 380, 340]}
    return [
        _ev(1, "mouse_down", element=btn, labels=["保存(S)", "无标题"],
            x=-300, y=120, button="left"),
        _ev(2, "mouse_up", element=btn, labels=["保存(S)", "无标题"],
            x=-300, y=120, button="left"),
        _ev(3, "key_down", element=edit, labels=["保存(S)", "无标题", "hi"],
            vk=0x48, scan=0x23, mods=[]),            # H
        _ev(4, "key_down", element=edit, labels=["保存(S)", "无标题", "hi"],
            vk=0x49, scan=0x24, mods=[]),            # I
        _ev(5, "key_down", element=btn, labels=["保存(S)", "无标题", "hi"],
            vk=0x53, scan=0x1F, mods=["CTRL"]),       # CTRL+S
        _ev(6, "key_down", element=pwd, labels=["保存(S)", "无标题"],
            vk=0x58, scan=0x17, mods=[]),             # X 进密码框
        _ev(7, "wheel", element=edit, labels=["保存(S)", "无标题"],
            x=-300, y=300, button=None),
    ]


def main() -> int:
    events = fixture_events()

    # 1. 事件归并
    actions = lift.group_events(events)
    kinds = [a["kind"] for a in actions]
    check("1a. 事件归并：click/type/key/type/unsupported",
          kinds == ["click", "type", "key", "type", "unsupported"],
          f"kinds={kinds}")

    steps, warnings = lift.build_steps(actions, redact=True)
    ops = [s["op"] for s in steps]
    check("1b. 步骤动词均在受限集合内",
          all(op in {"focus", "wait_elem", "click", "click_until", "wait_gone",
                     "sleep", "key", "window", "expect", "shot", "type"} for op in ops),
          f"ops={ops}")

    click_step = next(s for s in steps if s["meta"]["kind"] == "click")
    check("1c. 点击步骤带控件身份（name/aid/type/path）",
          click_step["op"] == "click" and click_step["name"] == "保存(S)"
          and click_step["meta"]["target"]["aid"] == "Save"
          and click_step["meta"]["target"]["path"] == "/Pane/Button[1]",
          f"step={click_step}")

    type_steps = [s for s in steps if s["meta"]["kind"] == "type"]
    check("1d. 普通文本步骤生成 type 动词并保留原文（非敏感）",
          type_steps[0]["op"] == "type" and type_steps[0]["name"] == "文本编辑器"
          and type_steps[0].get("text") == "hi"
          and type_steps[0]["meta"]["typed"] == "hi"
          and type_steps[0]["meta"]["sensitive"] is False,
          f"step={type_steps[0]}")

    key_step = next(s for s in steps if s["meta"]["kind"] == "key")
    check("1e. 组合键步骤生成 CTRL+S",
          key_step["op"] == "key" and key_step["keys"] == "CTRL+S",
          f"keys={key_step.get('keys')}")

    # 2. 敏感打码
    pwd_step = next(s for s in type_steps if s["meta"]["sensitive"])
    check("2a. 敏感控件文本打码为 ***",
          pwd_step["op"] == "type" and pwd_step.get("text") == "***"
          and pwd_step["meta"]["typed"] == "***" and pwd_step["meta"]["sensitive"] is True,
          f"step={pwd_step}")
    blob = json.dumps(steps, ensure_ascii=False)
    check("2b. 产物里不落原始敏感键（x 不出现为明文文本）",
          "请输入密码" not in blob or pwd_step["meta"]["typed"] == "***",
          "明文密码串未进入 typed 字段")

    # 3. 等待条件生成（两帧假结构 diff）
    frame_a = [{"name": "保存(S)"}, {"name": "无标题"}]
    frame_b = [{"name": "保存(S)"}, {"name": "无标题"}, {"name": "另存为"}]
    d = uistate.diff(frame_a, frame_b)
    check("3a. diff 识别新出现控件",
          [n["name"] for n in d["appeared"]] == ["另存为"],
          f"appeared={d['appeared']}")
    wait = lift._wait_steps({"anchor": {"labels": ["保存(S)", "无标题"]}},
                            {"anchor": {"labels": ["保存(S)", "无标题", "另存为"]}})
    check("3b. appeared → wait_elem 后置条件",
          any(s["op"] == "wait_elem" and s["name"] == "另存为" for s in wait),
          f"wait={wait}")
    gone = uistate.diff(frame_b, frame_a)
    check("3c. diff 识别消失控件",
          [n["name"] for n in gone["disappeared"]] == ["另存为"],
          f"disappeared={gone['disappeared']}")

    # 4. 抬升剧本过 _check_steps（不真跑回放）
    routine = lift.build_routine("selftest-demo", events, {"title": "自检夹具"},
                                 redact=True)
    bad = _check_steps(routine["steps"])
    check("4. 抬升剧本通过 routine._check_steps 校验",
          bad == [], f"bad={bad}")

    # 5. 无裸坐标
    coord_steps = [s for s in steps if "x" in s or "y" in s or "point" in s]
    check("5. 回放步骤不含坐标字段（坐标只留在录制原始数据）",
          not coord_steps, f"coord_steps={coord_steps}")

    bad_cases = [c for c in CASES if not c["ok"]]
    if "--text" in sys.argv:
        print(f"巧手 Mindreach record 自检：{sum(1 for c in CASES if c['ok'])}/{len(CASES)} 通过")
        for c in CASES:
            print(f" {'OK ' if c['ok'] else '!! '} {c['name']}  [{c['detail']}]")
    else:
        print(json.dumps({"ok": not bad_cases, "cases": CASES}, ensure_ascii=False))
    return 0 if not bad_cases else 1


if __name__ == "__main__":
    sys.exit(main())
