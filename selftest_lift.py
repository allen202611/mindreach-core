# -*- coding: utf-8 -*-
"""红队 E 线 A6 · 抬升无名编辑框兜底锚点链离线自检。

用法： .venv\\Scripts\\python.exe -X utf8 selftest_lift.py [--text]

覆盖：
  1. 锚点链各级唯一解析：① Name/LabeledBy → ② aid / 类型·类名组合
     → ③ 结构化（邻近标签 / 前置按钮 / TabIndex / 容器内第 N 个可编辑控件）；
  2. 链走完仍不唯一 → AMBIGUOUS_TARGET，anchor_kind=None，不产可回放目标；
  3. 香烟盒式重叠容器：分容器标签 / 序号区分两个无名输入框；
  4. 录制 → 剧本 → dry-run 三步走：歧义剧本标 degraded、executable=False，
     dry-run 只解析不执行；干净剧本可执行；
  5. 产物步骤不含裸坐标（坐标只留在录制原始数据）。

全程离线：状态根隔离临时目录，不碰真机 GUI、不发键鼠、不联网。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="dp-lift-selftest-")
os.environ["MINDREACH_STATE"] = _TMP

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import lift  # noqa: E402

CASES: list[dict] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    CASES.append({"name": name, "ok": bool(cond), "detail": detail})


def _ev(seq: int, etype: str, element=None, siblings=None, ctx=None, **kw) -> dict:
    ev = {"seq": seq, "type": etype, "ts": "2026-12-22T00:00:00+08:00",
          "window": {"hwnd": 100, "title": "教程窗口", "exe": "demo.exe",
                     "rect": [-900, 0, -400, 800]},
          "element": element, "siblings": siblings, "anchor_ctx": ctx,
          "labels": [], "fp": "x", "thumb": None}
    ev.update(kw)
    return ev


def main() -> int:
    # ---- 1. 锚点链各级唯一解析 ----
    # ① Name
    e_name = {"name": "搜索", "aid": "", "type": "Edit", "class": "Edit"}
    cands = [e_name, {"name": "", "aid": "", "type": "Edit", "class": "Edit"}]
    r = lift.resolve_anchor(e_name, candidates=cands)
    check("1a. ① UIA Name 命中且唯一",
          r["code"] == "OK" and r["anchor_kind"] == "name"
          and r["anchor_level"] == 1 and r["unique"] is True, f"r={r}")

    # ① LabeledBy
    e_lab = {"name": "", "aid": "", "type": "Edit", "class": "Edit",
             "labeled_by": "收件人"}
    r = lift.resolve_anchor(e_lab, candidates=[e_lab])
    check("1b. ① LabeledBy 命中且唯一",
          r["code"] == "OK" and r["anchor_kind"] == "labeled_by"
          and r["anchor_value"] == "收件人", f"r={r}")

    # ② AutomationId
    e_aid = {"name": "", "aid": "ChatInput", "type": "Edit", "class": "Edit"}
    cands = [e_aid, {"name": "", "aid": "Other", "type": "Edit", "class": "Edit"}]
    r = lift.resolve_anchor(e_aid, candidates=cands)
    check("1c. ② AutomationId 命中且唯一",
          r["code"] == "OK" and r["anchor_kind"] == "aid"
          and r["anchor_level"] == 2, f"r={r}")

    # ② 类型/类名组合（无 aid 时）
    e_combo = {"name": "", "aid": "", "type": "Edit", "class": "TextBox"}
    cands = [e_combo, {"name": "", "aid": "", "type": "Button", "class": "Button"}]
    r = lift.resolve_anchor(e_combo, candidates=cands)
    check("1d. ② 类型/类名组合命中且唯一",
          r["code"] == "OK" and r["anchor_kind"] == "class_combo"
          and r["anchor_value"] == "Edit#TextBox", f"r={r}")

    # ③ 结构化：邻近静态标签（② 类名组合在两个同类框上不唯一，落到 ③）
    e_struct = {"name": "", "aid": "", "type": "Edit", "class": "Edit"}
    twin = {"name": "", "aid": "", "type": "Edit", "class": "Edit"}
    ctx = {"anchor": {"label": "备注", "preceding_button": None,
                       "tabindex": None, "ordinal": None, "editable_count": None}}
    r = lift.resolve_anchor(e_struct, candidates=[e_struct, twin], context=ctx)
    check("1e. ③ 邻近静态标签结构化锚点命中",
          r["code"] == "OK" and r["anchor_kind"] == "structured"
          and r["anchor_level"] == 3 and r["anchor_value"] == "label:备注", f"r={r}")

    # ③ 结构化：前置按钮
    ctx = {"anchor": {"label": None, "preceding_button": "取消",
                       "tabindex": None, "ordinal": None, "editable_count": None}}
    r = lift.resolve_anchor(e_struct, candidates=[e_struct, twin], context=ctx)
    check("1f. ③ 前置按钮结构化锚点命中",
          r["code"] == "OK" and r["anchor_value"] == "preceding_button:取消", f"r={r}")

    # ③ 结构化：容器内第 N 个可编辑控件
    ctx = {"anchor": {"label": None, "preceding_button": None, "tabindex": None,
                       "ordinal": 2, "editable_count": 3}}
    r = lift.resolve_anchor(e_struct, candidates=[e_struct, twin], context=ctx)
    check("1g. ③ 容器内第 N 个可编辑控件锚点命中",
          r["code"] == "OK" and r["anchor_value"] == "ordinal:2/3", f"r={r}")

    # ---- 2. 仍不唯一 → AMBIGUOUS_TARGET ----
    e_amb = {"name": "", "aid": "", "type": "Edit", "class": "Edit"}
    dup = [e_amb, {"name": "", "aid": "", "type": "Edit", "class": "Edit"}]
    r = lift.resolve_anchor(e_amb, candidates=dup)
    check("2a. 两个无名同类框 → AMBIGUOUS_TARGET",
          r["code"] == "AMBIGUOUS_TARGET" and r["anchor_kind"] is None
          and r["unique"] is False, f"r={r}")

    e_none = {"name": "", "aid": "", "type": "", "class": ""}
    r = lift.resolve_anchor(e_none, candidates=[])
    check("2b. 无任何线索 → AMBIGUOUS_TARGET",
          r["code"] == "AMBIGUOUS_TARGET" and r["anchor_kind"] is None, f"r={r}")

    # ---- 3. 香烟盒式重叠容器：分容器标签区分 ----
    panel_a = {"name": "", "aid": "", "type": "Edit", "class": "Edit",
               "path": "/PaneA/Edit[1]"}
    panel_b = {"name": "", "aid": "", "type": "Edit", "class": "Edit",
               "path": "/PaneB/Edit[1]"}
    ctx_a = {"anchor": {"label": "A面板输入", "preceding_button": None,
                          "tabindex": None, "ordinal": 1, "editable_count": 1}}
    ctx_b = {"anchor": {"label": "B面板输入", "preceding_button": None,
                          "tabindex": None, "ordinal": 1, "editable_count": 1}}
    ra = lift.resolve_anchor(panel_a, candidates=[panel_a, panel_b], context=ctx_a)
    rb = lift.resolve_anchor(panel_b, candidates=[panel_a, panel_b], context=ctx_b)
    check("3a. 重叠容器 A 框由结构化标签唯一解析",
          ra["code"] == "OK" and ra["anchor_value"] == "label:A面板输入", f"r={ra}")
    check("3b. 重叠容器 B 框由结构化标签唯一解析",
          rb["code"] == "OK" and rb["anchor_value"] == "label:B面板输入", f"r={rb}")

    # ---- 4. 录制 → 剧本 → dry-run 三步走 ----
    btn = {"name": "发送(S)", "aid": "Send", "type": "Button", "class": "Button",
           "path": "/Pane/Button[1]"}
    chat = {"name": "", "aid": "ChatInput", "type": "Edit", "class": "Edit",
            "path": "/Pane/Edit[1]"}
    amb = {"name": "", "aid": "", "type": "Edit", "class": "Edit",
           "path": "/Pane/Edit[2]"}
    siblings = [chat, amb]
    events = [
        _ev(1, "mouse_down", element=btn, siblings=[btn],
            labels=["发送(S)"], x=-300, y=120, button="left"),
        _ev(2, "mouse_up", element=btn, siblings=[btn],
            labels=["发送(S)"], x=-300, y=120, button="left"),
        _ev(3, "key_down", element=chat, siblings=siblings,
            ctx={"anchor": {"label": None, "preceding_button": None,
                              "tabindex": None, "ordinal": 1, "editable_count": 2}},
            vk=0x48, scan=0x23, mods=[]),
        _ev(4, "key_down", element=chat, siblings=siblings,
            ctx={"anchor": {"label": None, "preceding_button": None,
                              "tabindex": None, "ordinal": 1, "editable_count": 2}},
            vk=0x49, scan=0x24, mods=[]),
        _ev(5, "key_down", element=amb, siblings=siblings, ctx=None,
            vk=0x58, scan=0x17, mods=[]),
    ]
    routine = lift.build_routine("selftest-lift", events, {"title": "三步走夹具"},
                                 redact=True)
    amb_steps = routine["source"]["ambiguous_steps"]
    check("4a. 含歧义步骤的剧本标 degraded / 不可直接执行",
          routine["degraded"] is True and routine["executable"] is False
          and len(amb_steps) == 1, f"amb={amb_steps}")

    plan = lift.dry_run(routine)
    check("4b. dry-run 只解析不执行：歧义剧本 ok=False、executable=False",
          plan["ok"] is False and plan["executable"] is False
          and plan["degraded"] is True and len(plan["steps"]) == len(routine["steps"]),
          f"plan={plan}")
    amb_step = next(s for s in plan["steps"]
                    if s["kind"] in ("click", "type") and s["anchor_kind"] is None)
    check("4c. 歧义步锚点 kind/value 留空供回读",
          amb_step["anchor_kind"] is None and amb_step["anchor_value"] is None)

    # 干净剧本：全部锚点命中 → 可执行
    clean_events = [
        _ev(1, "mouse_down", element=btn, siblings=[btn], labels=["发送(S)"],
            x=-300, y=120, button="left"),
        _ev(2, "mouse_up", element=btn, siblings=[btn], labels=["发送(S)"],
            x=-300, y=120, button="left"),
        _ev(3, "key_down", element=chat, siblings=[chat],
            ctx={"anchor": {"label": None, "preceding_button": None,
                              "tabindex": None, "ordinal": 1, "editable_count": 1}},
            vk=0x48, scan=0x23, mods=[]),
    ]
    clean = lift.build_routine("selftest-lift-clean", clean_events,
                               {"title": "干净夹具"}, redact=True)
    check("4d. 干净剧本 degraded=False / executable=True",
          clean["degraded"] is False and clean["executable"] is True,
          f"degraded={clean['degraded']}")
    clean_plan = lift.dry_run(clean)
    check("4e. 干净剧本 dry-run 通过", clean_plan["ok"] is True
          and clean_plan["executable"] is True)

    # lift() 落盘分支：歧义剧本不产出文件（临时目录隔离）
    tmp_rec = Path(_TMP) / "recordings"
    tmp_rec.mkdir(parents=True, exist_ok=True)
    (tmp_rec / "amb-demo").mkdir(exist_ok=True)
    (tmp_rec / "amb-demo" / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in events), encoding="utf-8")
    (tmp_rec / "amb-demo" / "meta.json").write_text(
        json.dumps({"title": "歧义夹具"}, ensure_ascii=False), encoding="utf-8")
    old_rec, old_out = lift.REC_DIR, lift.ROUTINE_DIR
    lift.REC_DIR = tmp_rec
    lift.ROUTINE_DIR = Path(_TMP) / "routines"
    try:
        out_env = lift.lift("amb-demo")
        produced = (lift.ROUTINE_DIR / "amb-demo.json").exists()
        check("4f. lift 歧义剧本拒落地，返 AMBIGUOUS_TARGET",
              out_env["ok"] is False
              and (out_env.get("error") or {}).get("code") == "AMBIGUOUS_TARGET"
              and not produced, f"env={out_env}")
    finally:
        lift.REC_DIR, lift.ROUTINE_DIR = old_rec, old_out

    # ---- 5. 产物无裸坐标 ----
    coord_steps = [s for s in routine["steps"]
                   if any(k in s for k in ("x", "y", "point", "rect"))]
    check("5. 回放步骤不含坐标字段（坐标只留录制原始数据）",
          not coord_steps, f"coord_steps={coord_steps}")

    # ---- 6. 窗口标题归一（真机 notepad-demo 缺陷复盘） ----
    def _win_event(title: str, exe: str = "Notepad") -> dict:
        return {"seq": 1, "type": "mouse_down", "ts": "x",
                "window": {"hwnd": 1, "title": title, "exe": f"{exe}.exe",
                           "rect": [-900, 0, -400, 800]},
                "element": None, "siblings": [], "anchor_ctx": None,
                "labels": [], "fp": "x", "thumb": None}

    # 真机夹具：录制时标题带未保存标记 *，应用后缀 - Notepad
    raw_en = "*mindreach 演示 2 - Notepad"
    main_en = "mindreach 演示 2"
    warn_en: list[str] = []
    spec_en = lift._window_spec([_win_event(raw_en)], warn_en)
    check("6a. 行首 * 与行尾 - Notepad 被剥离，主名保留",
          spec_en["title_contains"] == main_en
          and not spec_en["title_contains"].startswith("*")
          and "Notepad" not in spec_en["title_contains"],
          f"spec={spec_en}")
    check("6b. title_contains_alts 给主名 + .txt 备选串",
          spec_en.get("title_contains_alts") == [main_en, f"{main_en}.txt"],
          f"alts={spec_en.get('title_contains_alts')}")
    check("6c. title_not_contains 通用空文档排除层未被剥掉",
          spec_en.get("title_not_contains") == ["无标题", "untitled"],
          f"excludes={spec_en.get('title_not_contains')}")

    # 中文版后缀
    raw_cn = "我的旅行日记 - 记事本"
    spec_cn = lift._window_spec([_win_event(raw_cn, "记事本")])
    check("6d. 中文版 - 记事本 后缀剥离，主名保留",
          spec_cn["title_contains"] == "我的旅行日记"
          and spec_cn.get("title_contains_alts") == ["我的旅行日记", "我的旅行日记.txt"],
          f"spec={spec_cn}")

    # 归一后为空 → 退回原串 + WARN_WEAK_TITLE
    warn_weak: list[str] = []
    spec_weak = lift._window_spec([_win_event("* - Notepad")], warn_weak)
    check("6e. 空标题退化：退回原串并标 WARN_WEAK_TITLE",
          spec_weak["title_contains"] == "* - Notepad"
          and any("WARN_WEAK_TITLE" in w for w in warn_weak),
          f"spec={spec_weak} warns={warn_weak}")

    # 等待条件取自录制元素名：evidence=recorded + 一句告警
    wait_steps = [s for s in routine["steps"]
                  if (s.get("meta") or {}).get("kind") == "wait"]
    check("6f. 等待步骤打 evidence=recorded 标记",
          wait_steps and all((s["meta"].get("evidence") == "recorded")
                             for s in wait_steps),
          f"wait={[s['op'] for s in wait_steps]}")
    check("6g. source.warnings 注明等待条件取自录制元素名",
          any("等待条件取自录制时元素名" in w for w in routine["source"]["warnings"]),
          f"warnings={routine['source']['warnings']}")

    bad = [c for c in CASES if not c["ok"]]
    if "--text" in sys.argv:
        print(f"巧手 Mindreach lift 锚点自检：{sum(1 for c in CASES if c['ok'])}/{len(CASES)} 通过")
        for c in CASES:
            print(f" {'OK ' if c['ok'] else '!! '} {c['name']}  [{c['detail']}]")
    else:
        print(json.dumps({"ok": not bad, "cases": CASES}, ensure_ascii=False))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
