# -*- coding: utf-8 -*-
"""routine 无人值守加固离线自检（不联网、不碰真桌面、不发真鼠标）。

用法： .venv\\Scripts\\python.exe -X utf8 selftest_routine.py [--text]

覆盖：
  1. 老剧本向后兼容：doubao-multi-signin dry-run 计划照常列出；
  2. 夹具级端到端：中途失败 → 落断点 → --resume 从断点继续 → 完成；
  3. 自愈分类：可关闭弹窗 / 认不出弹窗 / 权限框 / 无干扰；
  4. USER_BUSY：用户活跃时停手，零动作发出；
  5. 失败路径不阻塞：人为失败快速退出并带证据路径；
  6. 状态指纹 expect_state 匹配；
  7. 证据链 replay 索引可读。
"""
from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import routine, runstate, selfheal, evidence, estop  # noqa: E402
from dp.util import now_iso, load_config  # noqa: E402
import dp.control  # noqa: E402

# 产品安装包里剧本在 routines/，开源内核把示例放在 examples/routines/。
# 这里做一次回退，让自检在克隆出来的仓库里也能读到剧本。
_EXAMPLE_RDIR = ROOT / "examples" / "routines"
if not routine.RDIR.exists() and _EXAMPLE_RDIR.exists():
    routine.RDIR = _EXAMPLE_RDIR


CASES = []
ORIG_LOAD = routine._load        # 真实剧本加载器，dry-run 用例要还原
ORIG_CONTROL = dp.control.Control  # 真实执行器，dry-run 用例要还原


def _real_plan_len() -> int:
    """读真实 doubao-multi-signin 剧本步数，避免把计划长度写死成旧版本数字。"""
    try:
        return len((ORIG_LOAD("doubao-multi-signin") or {}).get("steps") or [])
    except Exception:
        return 18


def check(name: str, cond: bool, detail: str = "") -> None:
    CASES.append({"name": name, "ok": bool(cond), "detail": detail})


# ---------------------------------------------------------------- 夹具
class FakeCtl:
    """假执行器：记录动作，不碰桌面。接口对齐真 control.Control 信封。"""

    def __init__(self, cfg=None, windows=None, nodes=None, clicks=None, monitors=None):
        self.windows = windows or []
        self.nodes = nodes or []
        self.clicks = clicks if clicks is not None else []
        self.types = []
        self.monitors = monitors or [{"rect": [-900, 0, 0, 1440], "primary": False}]

    def _monitors(self):
        return self.monitors

    def type_text(self, text, **kw):
        self.types.append(text)
        return {"ok": True, "data": {"chars": len(text)}, "error": None}

    # 剪贴板：假实现，够 handoff 回读用
    def clipboard_set(self, text):
        self._clip = str(text)
        return {"ok": True, "data": {"len": len(text)}}

    def clipboard_get(self):
        return {"ok": True, "data": {"text": getattr(self, "_clip", "")}}

    def window_list(self):
        return self.windows

    def window_focus(self, hwnd, **kw):
        return {"ok": True, "data": {"hwnd": hwnd}, "error": None}

    # 点击族：一律吃 **kw（含 target_hwnd），返回与真 control.click 一致的信封
    def click(self, x, y, **kw):
        self.clicks.append(("click", int(x), int(y)))
        return {"ok": True, "data": {}, "error": None}

    def double_click(self, x, y, **kw):
        self.clicks.append(("double_click", int(x), int(y)))
        return {"ok": True, "data": {}, "error": None}

    def right_click(self, x, y, **kw):
        self.clicks.append(("right_click", int(x), int(y)))
        return {"ok": True, "data": {}, "error": None}

    def click_by_element(self, *args, **kw):
        return {"ok": True, "data": {}, "error": None}

    def key(self, combo, **kw):
        self.clicks.append(("key", combo))
        return {"ok": True, "data": {}, "error": None}

    def window_close(self, hwnd):
        self.clicks.append(("close", hwnd))
        return {"ok": True, "data": {}, "error": None}


FAKE_WINDOWS = [{"hwnd": 100, "title": "记事本 - a.txt", "exe": "notepad.exe",
                 "rect": [-700, 100, 400, 600]}]
SHARED_NODES = [{"name": "保存", "aid": "a1", "type": "Button",
                 "rect": [10, 10, 50, 30]}]


def fake_resolve(hwnd, name, contains=True):
    for n in SHARED_NODES:
        hit = (name in n["name"]) if contains else (name == n["name"])
        if hit:
            return {"ok": True, "data": {"hit": dict(n)}}
    return {"ok": False, "error": {"code": "NOT_FOUND", "msg": f"没找到 {name}"}}


def fixture_steps():
    return [
        {"op": "click", "name": "保存"},
        {"op": "expect", "name": "a.txt"},
    ]


def install_fakes(windows, nodes, clicks):
    """把假执行器/假定位/假快照装进 routine 链路。"""
    ctl = FakeCtl(windows=windows, nodes=nodes, clicks=clicks)
    # 离线夹具不复用幂等完成态：每次都当新任务，避免上一条 done 夹具挡后续用例
    routine.RunState.find_by_idem_key = staticmethod(lambda key: None)
    dp.control.Control = lambda cfg: ctl
    routine._load = lambda rid: {"id": rid, "title": "离线夹具剧本",
                                  "window": {"title_contains": "记事本"},
                                  "steps": fixture_steps()}
    routine._resolve = fake_resolve
    runstate.snapshot_nodes = lambda hwnd, depth=30: list(SHARED_NODES)
    return ctl


# 夹具剧本 id 前缀（状态/证据目录按此清理）；真实剧本（doubao-*/notepad-*/segmented-*）不动
FIXTURE_PREFIXES = ("fixture-routine", "分段夹具")
FIXTURE_HANDOFF_FILES = ("selftest.txt", "secret.txt")


def cleanup_fixtures() -> None:
    """开跑前清掉上一轮夹具残留：状态断点 / 证据目录 / 交接文件 / 急停标志。

    不清理真实剧本产物；保证同一夹具目录可重复运行两次都绿。
    """
    estop.clear()
    state_dir = runstate.STATE_DIR
    if state_dir.exists():
        for p in state_dir.glob("*.json"):
            if p.stem.startswith(FIXTURE_PREFIXES):
                p.unlink(missing_ok=True)
    evid_dir = evidence.EVID_DIR
    if evid_dir.exists():
        for d in evid_dir.iterdir():
            if d.is_dir() and d.name.startswith(FIXTURE_PREFIXES):
                shutil.rmtree(d, ignore_errors=True)
    handoff = routine.HANDOFF_DIR
    if handoff.exists():
        for name in FIXTURE_HANDOFF_FILES:
            (handoff / name).unlink(missing_ok=True)


def main() -> int:
    cleanup_fixtures()
    # 1. 老剧本 dry-run 向后兼容（真实 routines 目录，不写动作）
    real_plan_len = _real_plan_len()
    try:
        old = routine.run("doubao-multi-signin", live=False)
        plan = (old.get("data") or {}).get("plan") or []
        check("1. 老剧本 dry-run 计划照常列出",
              old.get("ok") is True and len(plan) == real_plan_len,
              f"ok={old.get('ok')} steps={len(plan)} expect={real_plan_len}")
    except FileNotFoundError as e:
        check("1. 老剧本 dry-run 计划照常列出", False, f"缺剧本: {e}")

    # 2. 端到端：失败 → 断点 → 续跑 → 完成
    clicks: list = []
    routine._user_busy = lambda cfg: False  # 用例要确定性：别随"用户此刻在不在键盘前"红一片
    SHARED_NODES[:] = [{"name": "保存", "aid": "a1", "type": "Button",
                        "rect": [10, 10, 50, 30]}]
    ctl = install_fakes(FAKE_WINDOWS, SHARED_NODES, clicks)

    t0 = time.perf_counter()
    first = routine.run("fixture-routine", live=True)
    first_ms = (time.perf_counter() - t0) * 1000
    fdata = first.get("data") or {}
    check("2a. 首轮中途失败并标记失败",
          first.get("ok") is False and fdata.get("failed_at") == 2,
          f"code={first.get('error', {}).get('code')} failed_at={fdata.get('failed_at')}")

    st = runstate.RunState.load(fdata.get("run_id"))
    check("2b. 断点已落盘：status=failed, step=2",
          st is not None and st.status == "failed" and st.step == 2,
          f"status={st.status if st else None} step={st.step if st else None}")

    # 续跑前补第二个控件，模拟界面已就绪
    SHARED_NODES.append({"name": "a.txt", "aid": "a2", "type": "Text",
                         "rect": [60, 10, 100, 30]})
    second = routine.run("fixture-routine", live=True, resume=True,
                         resume_run_id=fdata.get("run_id"))
    sdata = second.get("data") or {}
    ssteps = sdata.get("steps") or []
    check("2c. --resume 从断点下一步继续（只跑第 2 步）",
          second.get("ok") is True and [r["i"] for r in ssteps] == [2],
          f"steps={[r['i'] for r in ssteps]}")
    st2 = runstate.RunState.load(fdata.get("run_id"))
    check("2d. 续跑完成后状态 done",
          st2 is not None and st2.status == "done", f"status={st2.status if st2 else None}")

    # 证据链 replay
    rep = evidence.EvidenceStore.replay(fdata.get("run_id"))
    check("2e. 证据链 replay 可读（两步 JSON 齐全）",
          rep.get("ok") is True and len(rep.get("steps") or []) == 2,
          f"steps={len(rep.get('steps') or [])}")

    # 3. 自愈分类（纯离线）
    close_dec = selfheal.inspect(
        [{"hwnd": 9, "title": "提示", "exe": "app.exe"}],
        [{"name": "知道了", "rect": [1, 1, 40, 20]}], target_hwnd=100)
    check("3a. 可关闭弹窗 → close",
          close_dec["action"] == selfheal.CLOSE and close_dec["target"]["name"] == "知道了",
          f"action={close_dec['action']}")

    unknown_dec = selfheal.inspect(
        [{"hwnd": 9, "title": "奇怪弹窗", "exe": "app.exe"}], [], target_hwnd=100)
    check("3b. 认不出弹窗 → stop",
          unknown_dec["action"] == selfheal.STOP and unknown_dec["kind"] == "unknown_dialog",
          f"action={unknown_dec['action']} kind={unknown_dec['kind']}")

    perm_dec = selfheal.inspect(
        [{"hwnd": 9, "title": "用户账户控制", "exe": "consent.exe"}], [], target_hwnd=100)
    check("3c. 权限/UAC → stop", perm_dec["action"] == selfheal.STOP,
          f"kind={perm_dec['kind']}")

    none_dec = selfheal.inspect(FAKE_WINDOWS, SHARED_NODES, target_hwnd=100)
    check("3d. 无外来干扰 → none", none_dec["action"] == selfheal.NONE,
          f"kind={none_dec['kind']}")

    # 3e. 普通记事本（自身带「关闭/取消」）+ 普通外来应用窗口 → 不触发任何 heal
    normal_dec = selfheal.inspect(
        [{"hwnd": 100, "title": "记事本 - a.txt", "exe": "notepad.exe"},
         {"hwnd": 200, "title": "微信", "exe": "wechat.exe"}],
        [{"name": "关闭", "hwnd": 100, "rect": [1440, 53, 1487, 83]},
         {"name": "取消", "hwnd": 100}], target_hwnd=100)
    check("3e. 普通应用窗口自身控件不当弹窗 → none",
          normal_dec["action"] == selfheal.NONE,
          f"kind={normal_dec['kind']} reason={normal_dec['reason']}")

    # 3f. 真独立小对话框（class #32770 / 提示）→ 仍可 close
    dlg_dec = selfheal.inspect(
        [{"hwnd": 200, "title": "提示", "exe": "app.exe", "class": "#32770"}],
        [{"name": "知道了", "hwnd": 200, "rect": [1, 1, 40, 20]}], target_hwnd=100)
    check("3f. 独立对话框命中关闭钮 → close",
          dlg_dec["action"] == selfheal.CLOSE and dlg_dec["target"]["hwnd"] == 200
          and dlg_dec["target"]["name"] == "知道了",
          f"action={dlg_dec['action']} target={dlg_dec.get('target')}")

    # 3g. 认不出的独立对话框（#32770 但无关闭钮）→ stop 留证
    ghost_dec = selfheal.inspect(
        [{"hwnd": 200, "title": "数据同步中", "exe": "app.exe", "class": "#32770"}],
        [], target_hwnd=100)
    check("3g. 认不出的独立对话框 → stop",
          ghost_dec["action"] == selfheal.STOP and ghost_dec["kind"] == "unknown_dialog",
          f"action={ghost_dec['action']} kind={ghost_dec['kind']}")

    # 4. USER_BUSY：活跃即停手，零动作
    busy_calls = []
    routine._user_busy = lambda cfg: True
    clicks.clear()
    busy = routine.run("fixture-routine", live=True)
    check("4. 用户活跃返回 USER_BUSY 且未发动作",
          busy.get("ok") is False and busy.get("error", {}).get("code") == "USER_BUSY"
          and len(clicks) == 0,
          f"code={busy.get('error', {}).get('code')} clicks={len(clicks)}")
    routine._user_busy = lambda cfg: False  # 还原

    # 5. 失败路径不阻塞：人为失败要在短时间内退出，且带证据/run_id
    clicks.clear()
    SHARED_NODES[:] = [{"name": "保存", "aid": "a1", "type": "Button",
                        "rect": [10, 10, 50, 30]}]  # 第二个控件仍缺失 → expect 失败
    t0 = time.perf_counter()
    fail = routine.run("fixture-routine", live=True)
    fail_ms = (time.perf_counter() - t0) * 1000
    fdata2 = fail.get("data") or {}
    check("5. 失败快速退出（<10s）并带 run_id 证据",
          fail.get("ok") is False and fail_ms < 10000 and bool(fdata2.get("run_id")),
          f"ms={round(fail_ms, 1)} run_id={fdata2.get('run_id')}")

    # 6. 状态指纹 expect_state 核对
    fp = runstate.snapshot_fingerprint("记事本 - a.txt", SHARED_NODES)
    ok1, _ = runstate.fp_match({"names_all": ["保存"]}, fp)
    ok2, why2 = runstate.fp_match({"names_all": ["不存在的按钮"]}, fp)
    check("6. expect_state 指纹比对（命中/缺失）",
          ok1 is True and ok2 is False, f"match={ok1},{ok2} why={why2}")

    # 7. type 动词：校验规则 + 执行只记长度不记原文
    bad_no_text = routine._check_steps([{"op": "type", "name": "搜索框"}])
    bad_coord = routine._check_steps([{"op": "type", "name": "搜索框", "text": "x", "x": 1}])
    bad_ok = routine._check_steps([{"op": "type", "name": "搜索框", "text": "你好"}])
    check("7a. type 缺 text / 带坐标被拦，合法步骤通过",
          any("text" in x for x in bad_no_text)
          and any("坐标" in x for x in bad_coord) and bad_ok == [],
          f"no_text={bad_no_text} coord={bad_coord} ok={bad_ok}")

    ctl = FakeCtl(windows=FAKE_WINDOWS, nodes=SHARED_NODES)
    res = routine._do(ctl, 100, {"op": "type", "name": "保存", "text": "你好"}, {})
    check("7b. type 执行成功并记 len，原文不进结果",
          res.get("ok") is True and res.get("len") == 2 and res.get("target") == "保存"
          and "你好" not in json.dumps(res, ensure_ascii=False),
          f"res={res} typed={ctl.types}")

    # 8. 绑定两道闸：主屏窗口拒绝；同名多窗报 AMBIGUOUS_TARGET
    CFG_REAL = load_config()
    c_primary = FakeCtl(
        windows=[{"hwnd": 1, "title": "记事本", "exe": "notepad.exe",
                  "rect": [100, 100, 400, 600]}])
    b_primary = routine._bind(c_primary, {"title_contains": "记事本"}, CFG_REAL)
    check("8a. 落在保护区（主屏）的窗口被屏闸拒绝",
          b_primary.get("ok") is False
          and b_primary.get("code") == "WINDOW_OFF_ALLOWED_SCREEN"
          and len(b_primary.get("candidates") or []) == 1,
          f"code={b_primary.get('code')} msg={b_primary.get('msg')}")

    c_ambig = FakeCtl(
        windows=[{"hwnd": 2, "title": "记事本", "exe": "notepad.exe",
                  "rect": [-700, 100, 400, 600]},
                 {"hwnd": 3, "title": "记事本", "exe": "notepad.exe",
                  "rect": [-600, 700, 400, 600]}])
    b_ambig = routine._bind(c_ambig, {"title_contains": "记事本"}, CFG_REAL)
    check("8b. 两个同名窗口报 AMBIGUOUS_TARGET 并列候选",
          b_ambig.get("ok") is False and b_ambig.get("code") == "AMBIGUOUS_TARGET"
          and len(b_ambig.get("candidates") or []) == 2,
          f"code={b_ambig.get('code')} n={len(b_ambig.get('candidates') or [])}")

    # 10. 工作区配置化：显式声明工作区/保护区 → 竖屏接受、主屏拒绝；未配置 → 不确定停手
    CFG_WS = {"workspace": {"displays": ["DISPLAY2"], "min_overlap": 0.5},
              "protected": {"displays": ["DISPLAY1"]}}
    c_ws_ok = FakeCtl(
        windows=[{"hwnd": 10, "title": "豆包", "exe": "Doubao.exe",
                  "rect": [-700, 100, 400, 600]}])
    b_ws_ok = routine._bind(c_ws_ok, {"title_contains": "豆包"}, CFG_WS)
    c_ws_bad = FakeCtl(
        windows=[{"hwnd": 11, "title": "豆包", "exe": "Doubao.exe",
                  "rect": [100, 100, 400, 600]}])
    b_ws_bad = routine._bind(c_ws_bad, {"title_contains": "豆包"}, CFG_WS)
    check("10a. 显式配置：工作区（竖屏）窗口接受，保护区（主屏）窗口拒绝",
          b_ws_ok.get("ok") is True and b_ws_bad.get("ok") is False
          and b_ws_bad.get("code") == "WINDOW_OFF_ALLOWED_SCREEN",
          f"ok={b_ws_ok.get('ok')} bad={b_ws_bad.get('code')}")

    CFG_NONE = {}  # 工作区/保护区都未声明
    c_none = FakeCtl(
        windows=[{"hwnd": 12, "title": "豆包", "exe": "Doubao.exe",
                  "rect": [-700, 100, 400, 600]}])
    b_none = routine._bind(c_none, {"title_contains": "豆包"}, CFG_NONE)
    check("10b. 配置缺失 → WORKSPACE_UNKNOWN，不绑任何窗口",
          b_none.get("ok") is False and b_none.get("code") == "WORKSPACE_UNKNOWN"
          and not b_none.get("candidates"),
          f"code={b_none.get('code')} candidates={len(b_none.get('candidates') or [])}")

    # 9. 急停接线：动作后踩停 → 循环中断、落 aborted_by_user、标志被清；dry-run 不受影响
    estop.clear()
    SHARED_NODES[:] = [{"name": "保存", "aid": "a1", "type": "Button",
                        "rect": [10, 10, 50, 30]},
                       {"name": "a.txt", "aid": "a2", "type": "Text",
                        "rect": [60, 10, 100, 30]}]
    clicks.clear()
    steps3 = [{"op": "click", "name": "保存"},
              {"op": "expect", "name": "a.txt"},
              {"op": "click", "name": "保存"}]
    routine._load = lambda rid: {"id": rid, "title": "离线夹具剧本",
                                 "window": {"title_contains": "记事本"},
                                 "steps": steps3}
    ctl9 = FakeCtl(windows=FAKE_WINDOWS, nodes=SHARED_NODES, clicks=clicks)

    def hooked_click(x, y, **kw):
        ctl9.clicks.append(("click", int(x), int(y)))
        # 第一步动作打完后注入急停，模拟运行途中踩停
        estop._write({"tripped": True, "at": now_iso(), "by": "test_inject"})
        return {"ok": True, "data": {}, "error": None}
    ctl9.click = hooked_click
    dp.control.Control = lambda cfg: ctl9

    aborted_run = routine.run("fixture-routine", live=True)
    adata = aborted_run.get("data") or {}
    asteps = adata.get("steps") or []
    check("9a. 动作后踩停：循环在第 1 步中断并落 aborted_by_user，标志被清",
          aborted_run.get("ok") is False
          and aborted_run.get("error", {}).get("code") == "ABORTED_BY_USER"
          and adata.get("aborted") is True and len(asteps) == 2
          and asteps[-1].get("aborted") is True,
          f"code={aborted_run.get('error', {}).get('code')} steps={len(asteps)}")
    st9 = runstate.RunState.load(adata.get("run_id"))
    check("9a. 断点文件状态为 aborted_by_user 且 aborted=True",
          st9 is not None and st9.status == "aborted_by_user" and st9.aborted is True,
          f"status={st9.status if st9 else None} aborted={st9.aborted if st9 else None}")
    check("9a. 中断记录落盘后急停标志已自动 clear",
          estop.tripped().get("data", {}).get("tripped") is False,
          f"tripped={estop.tripped().get('data')}")

    # dry-run 不查急停、也不清标志：预演不该被拦
    routine._load = ORIG_LOAD
    dp.control.Control = ORIG_CONTROL
    estop._write({"tripped": True, "at": now_iso(), "by": "test_inject"})
    dry = routine.run("doubao-multi-signin", live=False)
    dry_plan = (dry.get("data") or {}).get("plan") or []
    check("9b. dry-run 不受急停影响（计划步数照旧，标志原样保留）",
          dry.get("ok") is True and len(dry_plan) == real_plan_len
          and estop.tripped().get("data", {}).get("tripped") is True,
          f"ok={dry.get('ok')} plan={len(dry_plan)} expect={real_plan_len} "
          f"tripped={estop.tripped().get('data')}")
    estop.clear()

    # 11) 分段：schema / 段范围 / handoff / 段级重跑
    def _seg_steps():
        return [
            {"op": "click", "name": "保存", "segment": "s1"},
            {"op": "handoff", "via": "file", "dir": "out",
             "path": "logs/handoff/selftest.txt", "text": "selftest-payload",
             "segment": "s1"},
            {"op": "expect", "name": "a.txt", "segment": "s1",
             "expect_state": {"names_all": ["保存"]}},
            {"op": "handoff", "via": "clipboard", "dir": "out", "text": "px",
             "segment": "s2"},
            {"op": "expect", "name": "a.txt", "segment": "s2",
             "expect_state": {"names_all": ["保存"]}},
        ]

    plan = routine.segment_plan(_seg_steps())
    check("11a. segment_plan 切出两段且区间对",
          len(plan) == 2 and plan[0]["id"] == "s1" and plan[0]["start"] == 1
          and plan[0]["end"] == 3 and plan[1]["id"] == "s2" and plan[1]["end"] == 5,
          f"{[(p['id'], p['start'], p['end']) for p in plan]}")

    bad_no_expect = _seg_steps()
    bad_no_expect[2].pop("expect_state")
    check("11b. 段尾缺 expect_state 被拒",
          any("expect_state" in x for x in routine._check_segments(bad_no_expect)),
          str(routine._check_segments(bad_no_expect))[:90])

    split = _seg_steps()
    split[1]["segment"] = "s2"
    check("11c. 段被拆成不连续两截被拒",
          any("不连续" in x for x in routine._check_segments(split)),
          str(routine._check_segments(split))[:90])

    mixed = _seg_steps()
    mixed[3]["segment"] = None
    check("11d. 混写（有步骤缺 segment）被拒",
          any("缺少 segment" in x for x in routine._check_segments(mixed)),
          str(routine._check_segments(mixed))[:90])

    routine._load = lambda rid: {"id": rid, "title": "分段夹具",
                                 "window": {"title_contains": "记事本"},
                                 "steps": _seg_steps()}
    install_fakes(FAKE_WINDOWS, SHARED_NODES, [])
    routine._load = lambda rid: {"id": rid, "title": "分段夹具",
                                 "window": {"title_contains": "记事本"},
                                 "steps": _seg_steps()}
    dry_only = routine.run("fixture-routine", live=False, only_segment="s2")
    dplan = (dry_only.get("data") or {}).get("plan") or []
    check("11e. dry-run --only-segment 只列该段步骤",
          dry_only.get("ok") is True and len(dplan) == 2
          and all(x.startswith("[s2]") for x in dplan), f"{dry_only.get('error')} {dplan}")

    cl2: list = []
    install_fakes(FAKE_WINDOWS, SHARED_NODES, cl2)
    routine._load = lambda rid: {"id": rid, "title": "分段夹具",
                                 "window": {"title_contains": "记事本"},
                                 "steps": _seg_steps()}
    only = routine.run("fixture-routine", live=True, only_segment="s1")
    ostep = ((only.get("data") or {}).get("steps") or [])
    check("11f. live --only-segment 只跑该段（1 次点击 + 1 次文件交接）",
          only.get("ok") is True and len(ostep) == 3
          and sum(1 for x in cl2 if x[0] == "click") == 1
          and (routine.HANDOFF_DIR / "selftest.txt").read_text(encoding="utf-8")
          == "selftest-payload",
          f"steps={len(ostep)} clicks={sum(1 for x in cl2 if x[0] == 'click')}")

    handoff_bad = routine._handoff(dp.control.Control(load_config()), {"op": "handoff", "via": "file",
                                          "dir": "out", "path": "secret.txt",
                                          "text": "x"})
    check("11g. 交接文件越出 logs/handoff/ 被拒",
          handoff_bad.get("ok") is False
          and (handoff_bad.get("error") or {}).get("code") == "SAFE_PATH",
          str(handoff_bad.get("error")))

    # 让 s2 段失败（夹具里没有「不存在的按钮」），验证只重跑 s2
    routine._load = lambda rid: {"id": rid, "title": "分段夹具",
                                  "window": {"title_contains": "记事本"},
                                  "steps": _seg_steps()[:4] + [
                                      {"op": "click", "name": "不存在的按钮",
                                       "segment": "s2",
                                       "expect_state": {"names_all": ["保存"]}}]}
    run1 = routine.run("fixture-routine", live=True)
    st1 = runstate.RunState.load((run1.get("data") or {}).get("run_id"))
    check("11h. 失败落盘带 segment 名",
          run1.get("ok") is False and st1 is not None
          and (st1.fail or {}).get("segment") == "s2",
          f"fail={(st1.fail if st1 else None)}")

    cl3: list = []
    install_fakes(FAKE_WINDOWS, SHARED_NODES, cl3)
    routine._load = lambda rid: {"id": rid, "title": "分段夹具",
                                 "window": {"title_contains": "记事本"},
                                 "steps": _seg_steps()}
    rerun = routine.cli(["rerun-segment", st1.run_id, "--live"])
    rsteps = (rerun.get("data") or {}).get("steps") or []
    check("11i. rerun-segment 只重跑失败那一段（不从头来）",
          rerun.get("ok") is True
          and ((rerun.get("data") or {}).get("scope") or {}).get("only_segment") == "s2"
          and [x["i"] for x in rsteps] == [4, 5],
          f"ok={rerun.get('ok')} steps={[x['i'] for x in rsteps]}")

    # 12) 老剧本（没分段）不能因为分段校验被拒
    routine._load = ORIG_LOAD
    dp.control.Control = ORIG_CONTROL
    old_again = routine.run("doubao-multi-signin", live=False)
    oplan = (old_again.get("data") or {}).get("plan") or []
    check("12. 没分段的剧本仍然照常预演（隐式段 main）",
          old_again.get("ok") is True and len(oplan) == real_plan_len
          and (old_again.get("data") or {}).get("segments", [{}])[0].get("id") == "main",
          f"ok={old_again.get('ok')} plan={len(oplan)} expect={real_plan_len}")

    # 13. 剧本层 visual 动词：自绘控件段能直接写在剧本里，校验也拦得住写错的
    ok_vis = routine._check_steps([{"op": "visual", "template": "selfdraw-ok"}])
    missing = routine._check_steps([{"op": "visual"}])
    bad_reg = routine._check_steps([{"op": "visual", "template": "t", "region": 5}])
    check("13a. visual 步骤通过剧本校验", ok_vis == [], f"bad={ok_vis}")
    check("13b. visual 既没 template 也没 text 被拦",
          any("template 或 text" in b for b in missing), f"bad={missing}")
    check("13c. visual region 类型写错被拦",
          any("region" in b for b in bad_reg), f"bad={bad_reg}")
    plan_vis = routine._pretty_step(1, {"op": "visual", "template": "selfdraw-ok"})
    check("13d. visual 在预演计划里可读",
          plan_vis == "01 视觉找「selfdraw-ok」并点一次", f"plan={plan_vis}")

    # 13e/13f. 派发到 a11y_visual（打桩，不碰真桌面）
    import dp.a11y_visual as av
    seen = {}

    def fake_resolve(hwnd, desc, cfg=None, region=None, theme=None):
        seen["desc"] = desc
        return {"ok": True, "data": {"strategy": "template", "rect": [-800, 100, 60, 30],
                                     "confidence": 0.93, "screen_point": [-770, 115]}}

    def fake_click(hwnd, hit, cfg=None, retry=None):
        seen["clicked"] = True
        return {"ok": True, "data": {"strategy": "template", "rect": hit["data"]["rect"],
                                     "confidence": 0.93, "changed": True, "evidence": "logs/x.json"}}

    orig_resolve, orig_click = av.resolve, av.click_visual
    av.resolve, av.click_visual = fake_resolve, fake_click
    try:
        ctx = {"cfg": {}}
        vis_body = routine._do(object(), 100, {"op": "visual", "template": "selfdraw-ok"}, ctx)
        check("13e. visual 走到视觉定位与点击回读",
              vis_body.get("ok") is True and seen.get("clicked") is True
              and seen.get("desc") == {"template": "selfdraw-ok"},
              f"body={vis_body} desc={seen.get('desc')}")
        seen.pop("clicked", None)
        vis_dry = routine._do(object(), 100, {"op": "visual", "text": "确定", "act": False}, ctx)
        check("13f. visual act=False 只看不点",
              vis_dry.get("ok") is True and "clicked" not in seen
              and vis_dry.get("act") is False,
              f"body={vis_dry}")
    finally:
        av.resolve, av.click_visual = orig_resolve, orig_click

    # 14. 剪贴板交接的并发校验：被别人插队要报错，不静默
    class RaceCtl(FakeCtl):
        """写下去之后又"被别的程序"改成 INTRUDER。"""

        def __init__(self, race: bool):
            super().__init__()
            self.race = race

        def clipboard_seq(self):
            return getattr(self, "_seq", 7)

        def clipboard_set(self, text):
            self._clip = str(text)
            if self.race:
                self._clip = "INTRUDER"
            return {"ok": True, "data": {"chars": len(text), "seq": 7}}

        def clipboard_get(self):
            return {"ok": True, "data": {"text": getattr(self, "_clip", "")}}

    h_ok = routine._handoff(RaceCtl(False), {"via": "clipboard", "dir": "out", "text": "载荷-1"})
    h_race = routine._handoff(RaceCtl(True), {"via": "clipboard", "dir": "out", "text": "载荷-1"})
    check("14a. 剪贴板交接正常：回读一致 confirmed",
          h_ok.get("ok") is True and h_ok.get("confirmed") is True, f"r={h_ok}")
    check("14b. 交接期间被别人改剪贴板 → CLIPBOARD_RACED（不静默）",
          h_race.get("ok") is False
          and (h_race.get("error") or {}).get("code") == "CLIPBOARD_RACED",
          f"r={h_race}")
    h_mismatch = routine._handoff(RaceCtl(False), {"via": "clipboard", "dir": "in",
                                                   "expect_text": "没有这段"})
    check("14c. 读入方向 expect_text 对不上 → HANDOFF_MISMATCH",
          h_mismatch.get("ok") is False
          and (h_mismatch.get("error") or {}).get("code") == "HANDOFF_MISMATCH",
          f"r={h_mismatch}")

    bad = [c for c in CASES if not c["ok"]]
    if "--text" in sys.argv:
        print(f"巧手 Mindreach routine 自检：{sum(1 for c in CASES if c['ok'])}/{len(CASES)} 通过")
        for c in CASES:
            print(f" {'OK ' if c['ok'] else '!! '} {c['name']}  [{c['detail']}]")
    else:
        print(json.dumps({"ok": not bad, "cases": CASES}, ensure_ascii=False))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
