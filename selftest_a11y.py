# -*- coding: utf-8 -*-
"""无障碍链路离线自检：定位分档、状态回读、等待匹配、预设、播报去重、矩阵计数。

用法：.venv\\Scripts\\python.exe -X utf8 selftest_a11y.py [--text]
不碰真实窗口、不联网、不发鼠标键盘；真机探针见 selftest_a11y_live.py（待总控串行真机）。

离线纪律：开头即关闭进程内事件层（QIAOSHOU_UIA_EVENTS=0），等待走纯轮询退路，
不启动 COM 后台线程；所有桥调用用假节点替换，不起子进程。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

os.environ["QIAOSHOU_UIA_EVENTS"] = "0"
os.environ["DP_SAFE"] = "1"

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import a11y_resolve, a11y_action, a11y_wait, a11y_matrix  # noqa: E402
from dp import a11y_human, a11y_preset, a11y_narrate, a11y_hotzone  # noqa: E402
from dp import a11y_events, uia_bridge, estop, util, vision_llm  # noqa: E402
from dp.sense import guard  # noqa: E402


FAKE_NODES = [
    {"name": "保存", "aid": "", "type": "Button", "path": "0.0.1",
     "rect": [1, 2, 3, 4], "labeled_by": "", "help": "", "access_key": "S"},
    {"name": "另存为(副本)", "aid": "saveAs", "type": "MenuItem", "path": "0.1.0",
     "rect": [1, 2, 3, 4], "labeled_by": "另存为", "help": "把文件存成新副本"},
    {"name": "取消", "aid": "", "type": "Button", "path": "0.0.2",
     "rect": [1, 2, 3, 4], "labeled_by": "", "help": ""},
    {"name": "地址", "aid": "", "type": "Edit", "path": "0.2.0",
     "rect": [1, 2, 3, 4], "labeled_by": "目的地", "help": ""},
]


def _patch_snapshot(nodes):
    uia_bridge.snapshot_nodes = lambda hwnd, depth=25, max_nodes=4000, timeout=25: (nodes, {"ok": True})


def check(name: str, cond: bool, bag: dict) -> None:
    bag[name] = bool(cond)


def main() -> int:
    bag: dict[str, bool] = {}

    # 1) 定位层：策略分档（含 LabeledBy / NameFrom / 描述纳入名称计算）
    _patch_snapshot(FAKE_NODES)
    r = a11y_resolve.resolve(1, aid="saveAs")
    check("resolve_aid", r["ok"] and r["data"]["strategy"] == "aid", bag)

    r = a11y_resolve.resolve(1, name="保存")
    check("resolve_name_exact", r["ok"] and r["data"]["strategy"] == "name_exact", bag)

    r = a11y_resolve.resolve(1, name="另存为")
    check("resolve_labeledby_exact", r["ok"] and r["data"]["strategy"] == "labeledby_exact", bag)

    r = a11y_resolve.resolve(1, name="保存", contains=True)
    check("resolve_exact_beats_contains", r["ok"] and r["data"]["strategy"] == "name_exact", bag)

    r = a11y_resolve.resolve(1, name="存为", contains=True)
    check("resolve_contains", r["ok"] and r["data"]["strategy"] == "name_contains", bag)

    r = a11y_resolve.resolve(1, name="新副本", contains=True)
    check("resolve_help_contains", r["ok"] and r["data"]["strategy"] == "labeledby_contains", bag)

    r = a11y_resolve.resolve(1, ctype="Edit")
    check("resolve_ctype", r["ok"] and r["data"]["strategy"] == "ctype_path", bag)

    r = a11y_resolve.resolve(1, anchor="取消", anchor_role="sibling_prev")
    check("resolve_anchor_prev", r["ok"] and r["data"]["strategy"] == "anchor"
          and r["data"]["hit"]["name"] == "保存", bag)

    r = a11y_resolve.resolve(1, anchor="目的地", anchor_role="label_for")
    check("resolve_label_for", r["ok"] and r["data"]["strategy"] == "anchor"
          and r["data"]["hit"]["type"] == "Edit", bag)

    r = a11y_resolve.resolve(1, name="不存在")
    check("resolve_not_found", (not r["ok"]) and r["error"]["code"] == "NOT_FOUND", bag)

    # 2) 动作层：状态回读判定（新增窗口 / 选区替换 / 范围值）
    before = {"state": {"toggleState": 0}}
    after_on = {"state": {"toggleState": 1}}
    ok, why, _ = a11y_action._verify("toggle", before, after_on, None)
    check("verify_toggle_changed", ok and why == "toggle_state_changed", bag)
    same = {"state": {"toggleState": 0}}
    ok, why, _ = a11y_action._verify("toggle", before, same, None)
    check("verify_toggle_same_no_effect", not ok and why == "toggle_state_same", bag)

    sel = {"state": {"isSelected": True}}
    ok, _, _ = a11y_action._verify("select", {"state": {}}, sel, None)
    check("verify_select_selected", ok, bag)

    exp = {"state": {"expandCollapseState": 1}}
    ok, _, _ = a11y_action._verify("expand", {"state": {"expandCollapseState": 0}}, exp, None)
    check("verify_expand", ok, bag)

    val = {"state": {"value": "hello"}}
    ok, _, _ = a11y_action._verify("set", {"state": {"value": ""}}, val, "hello")
    check("verify_set_value", ok, bag)

    rep = {"state": {"value": "中文内容IME"}}
    ok, _, _ = a11y_action._verify("text-replace", {"state": {"value": ""}}, rep, "中文内容IME")
    check("verify_text_replace", ok, bag)

    rv = {"state": {"rangeValue": 0.5}}
    ok, _, _ = a11y_action._verify("range-set", {"state": {"rangeValue": 0.0}}, rv, "0.5")
    check("verify_range_set", ok, bag)

    wmin = {"state": {"windowVisualState": 1}}
    ok, why, _ = a11y_action._verify("window-min", {"state": {"windowVisualState": 0}}, wmin, None)
    check("verify_window_min", ok and why == "windowVisualState", bag)
    wmax = {"state": {"windowVisualState": 2}}
    ok, _, _ = a11y_action._verify("window-max", {"state": {"windowVisualState": 1}}, wmax, None)
    check("verify_window_max", ok, bag)
    wnorm = {"state": {"windowVisualState": 0}}
    ok, _, _ = a11y_action._verify("window-restore", {"state": {"windowVisualState": 2}}, wnorm, None)
    check("verify_window_restore", ok, bag)

    # 3) 等待层：匹配判定（事件层已关闭，走纯轮询退路）
    check("wait_present_name", a11y_wait._present(FAKE_NODES, "取消", None, None), bag)
    check("wait_present_ctype", a11y_wait._present(FAKE_NODES, None, None, "MenuItem"), bag)
    check("wait_absent", not a11y_wait._present(FAKE_NODES, "关闭", None, None), bag)
    ev_status = a11y_events.status()
    check("events_disabled_offline", ev_status["available"] is False and ev_status["ready"] is False, bag)

    # 3b) 人话 / 复述 / 危险动作二次确认（不调桥）
    danger_hit = {"name": "关闭未保存文档", "type": "Button", "aid": "1"}
    check("human_danger_detect", a11y_human.is_dangerous("invoke", danger_hit)[0], bag)
    check("human_narration", "关闭" in a11y_human.narration("invoke", danger_hit), bag)
    check("human_failure", "没找到" in a11y_human.failure_sentence("NOT_FOUND", {"name": "保存"}), bag)
    check("human_labeled_name", "目的地" in a11y_human.describe_target({"labeled_by": "目的地"}), bag)
    check("human_direct_fail", "键盘" in a11y_human.failure_sentence("DIRECT_UIA_FAIL", {"name": "x"}), bag)
    blocked = a11y_action.act(1, danger_hit, "invoke", confirmed=False)
    check("confirm_blocked", (not blocked["ok"])
          and blocked["error"]["code"] == "BLOCKED_NEED_CONFIRM"
          and "human" in blocked, bag)

    # 3c) 急停：标志落盘 / 清除 / 监听在跑
    estop.clear()
    check("estop_clear_not_tripped", estop.tripped()["data"]["tripped"] is False, bag)
    arm = estop.arm(hold_s=1.5)
    check("estop_arm_listening", arm["ok"] and estop.status()["data"]["listening"], bag)
    estop.clear()
    check("estop_clear_again", estop.tripped()["data"]["tripped"] is False, bag)

    # 4) 无障碍预设：清单 / 应用 plan / 禁改系统键剔除 / 回滚
    presets = a11y_preset.list_presets()
    check("preset_six", len(presets) == 6, bag)
    names = [p["name"] for p in presets]
    check("preset_names", names == ["elder", "low_vision", "one_hand",
                                    "keyboard_only", "high_contrast", "large_text"], bag)

    plan = a11y_preset.plan_apply("low_vision", {"active": None})
    check("preset_apply_ok", plan["ok"] and plan["patch"]["active"] == "low_vision", bag)
    check("preset_forbidden_dropped",
          "system_dpi" not in plan["patch"]["flags"] and "system_cursor" not in plan["patch"]["flags"],
          bag)
    bad = a11y_preset.plan_apply("not_a_preset")
    check("preset_bad_name", (not bad["ok"]) and bad["code"] == "BAD_PRESET", bag)

    cleaned = a11y_preset.normalize_flags({"system_theme": "dark", "target_scale": 9.9,
                                           "voice": "yes"})
    check("preset_normalize_drop_system", "system_theme" not in cleaned, bag)
    check("preset_normalize_clamp", cleaned["target_scale"] == 1.5, bag)
    check("preset_normalize_bool", cleaned["voice"] is True, bag)

    rb = a11y_preset.plan_rollback({"active": "low_vision", "previous": "elder"})
    check("preset_rollback_previous", rb["ok"] and rb["target"] == "elder", bag)
    rb0 = a11y_preset.plan_rollback({"active": "large_text"})
    check("preset_rollback_neutral", rb0["ok"] and rb0["target"] == "neutral", bag)

    # 4b) 落盘 commit：临时状态目录 → 回读一致；回滚回到上一档（不碰真实 config）
    td = Path(tempfile.mkdtemp(prefix="a11y-preset-"))
    cfg_path = td / "config.json"
    cfg_path.write_text("{}", encoding="utf-8")
    r_lv = a11y_preset.commit(name="low_vision", path=cfg_path)
    r_el = a11y_preset.commit(name="elder", path=cfg_path)
    check("preset_commit_apply_ok", r_lv["ok"] and r_el["ok"]
          and r_el["segment"]["active"] == "elder", bag)
    after = util.load_config(cfg_path)
    seg = a11y_preset.config_init((after.get("ui") or {}).get("a11y_preset"))
    check("preset_commit_readback", seg["active"] == "elder"
          and seg["flags"] == a11y_preset.normalize_flags(
              a11y_preset.PRESETS["elder"]["flags"]), bag)
    check("preset_commit_no_system_key", "system_dpi" not in seg["flags"]
          and "system_cursor" not in seg["flags"], bag)
    r_rb = a11y_preset.commit(rollback=True, path=cfg_path)
    check("preset_commit_rollback_previous", r_rb["ok"]
          and r_rb["segment"]["active"] == "low_vision", bag)
    backups = list((td / "backups").glob("*.before-a11y-preset.json"))
    check("preset_commit_backup_written", len(backups) >= 2, bag)

    # 5) 播报通知：去重 + 兜底话术（不发真实通知）
    a11y_narrate._last = {"text": "", "ts": 0.0}
    first = a11y_narrate.notify("保存成功", kind="success")
    second = a11y_narrate.notify("保存成功", kind="success")
    check("narrate_dedupe", first["suppressed"] is False and second["suppressed"] is True, bag)
    fb = a11y_narrate.notify("只读兜底", element=None)
    check("narrate_fallback_human", fb["source"] == "fallback_human", bag)
    check("narrate_readers", len(a11y_narrate.READER_NOTES) == 3, bag)

    # 6) 热区 / 焦点语义
    hz = a11y_hotzone.expand_rect([10, 10, 30, 30], pad=8, bounds=[0, 0, 100, 100])
    check("hotzone_expand", hz["valid"] and hz["rect"] == [2, 2, 38, 38], bag)
    hz_edge = a11y_hotzone.expand_rect([2, 2, 20, 20], pad=8, bounds=[0, 0, 100, 100])
    check("hotzone_clamp", hz_edge["clamped"] is True, bag)
    note = a11y_hotzone.focus_note({"name": "保存", "access_key": "S"},
                                    {"focus_ring_bold": True, "row_highlight": True})
    check("hotzone_access_key", note["access_key"] == "S", bag)
    check("hotzone_ring_policy", note["focus_ring"]["bold"] and note["focus_ring"]["row_highlight"], bag)

    # 7) 矩阵计数
    m = a11y_matrix.summary()
    check("matrix_rows", len(m["rows"]) == 15, bag)
    check("matrix_counts", m["counts"]["supported"] == 12 and m["counts"]["partial"] == 1
          and m["counts"]["probe"] == 2 and m["counts"]["uncovered"] == 0, bag)
    check("matrix_hand_ok", m["counts"]["hand_ok"] == 14, bag)
    check("matrix_fragile", m["counts"]["fragile"] == 4 and len(m["fragile"]) == 4, bag)
    check("matrix_presets", len(m["presets"]) == 6, bag)
    check("matrix_win11", len(m["win11"]) == 7, bag)
    check("matrix_events_offline", m["events"]["ready"] is False, bag)

    # 8) 视觉门槛三档（红队 B1）：0.62/0.80 不点；0.88 放行须回读；0.96 可连续动作
    # 模板分落在中间地带 [0.60,0.85) 才进视觉复核；这里给 0.70 让 VLM 档被判定。
    def _decide(conf, ts=0.70):
        return vision_llm.decide(ts, {"ok": True, "found": True,
                                      "rect": [0, 0, 4, 4], "confidence": conf})
    d62, d80, d88, d96 = _decide(0.62), _decide(0.80), _decide(0.88), _decide(0.96)
    check("visual_gate_below_min", (not d62["use"]) and (not d80["use"]), bag)
    check("visual_gate_recheck_band", d88["use"] and d88["requires_recheck"]
          and not d88["continuous_ok"], bag)
    check("visual_gate_go_band", d96["use"] and not d96["requires_recheck"]
          and d96["continuous_ok"], bag)
    check("visual_gate_constants", vision_llm.CONF_MIN == 0.85
          and vision_llm.CONF_GO == 0.95, bag)

    # 8b) 点击前工作区复查（红队 D2）：主屏保护区落点拒绝；不确定保守拒
    monitors = [{"rect": [0, 0, 1920, 1080], "primary": True},
                {"rect": [-900, 0, 900, 1440], "primary": False}]
    g_main = guard.check_click_rect({}, [100, 100, 200, 200], monitors=monitors)
    check("guard_reject_main", (not g_main["ok"]) and g_main["code"] == "PROTECTED_REJECT", bag)
    g_ws = guard.check_click_rect({}, [-800, 100, 200, 200], monitors=monitors)
    check("guard_accept_workspace", g_ws["ok"] and g_ws["code"] == "OK", bag)
    g_bad = guard.check_click_rect({}, None, monitors=monitors)
    check("guard_reject_bad_rect", (not g_bad["ok"]) and g_bad["code"] == "BAD_RECT", bag)

    # 8c) 语音三行：听写 / 确认本机无麦，只能探针/未覆盖；播报覆盖
    check("voice_rows", len(m["voice"]) == 3, bag)
    probe = [v["capability"] for v in m["voice"] if v["status"] != "覆盖"]
    check("voice_dictation_probe", probe == ["听写指令", "语音确认"], bag)

    ok_all = all(bag.values())
    if "--text" in sys.argv:
        print(json.dumps({"ok": ok_all, "result": bag}, ensure_ascii=False, indent=2))
    else:
        print(json.dumps({"ok": ok_all, "result": bag}, ensure_ascii=False))
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
