# -*- coding: utf-8 -*-
"""L0 规则库自检：规则合格性 + 引擎行为（离线，不联网、不动桌面）。

用法： .venv\\Scripts\\python.exe -X utf8 selftest_l0.py [--text]

覆盖：
  A 规则库本身：schema 校验、每条 test.hit/miss、id 唯一、来源齐全
  B 引擎：排序确定性、槽位抽取/渲染、一次性消费、失败隔离、
          计划完成给结论、checks 失败判失败、审计落 tier=L0
  C 防呆：坐标动作/危险命令/未锚定正则/槽位注入/灾难性回溯 必须被拦下
  D 边界：规则目录为空不崩、L0 命中不出网
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import l0                                  # noqa: E402
from dp.ladder import Ladder                       # noqa: E402
from dp.util import load_config                    # noqa: E402


class FakeEnv:
    """假现场：窗口标题固定、剪贴板可控，用来验 checks 判定。"""

    def __init__(self, titles=None, clip=""):
        self.titles = list(titles or [])
        self.clip = clip

    def windows(self):
        return [{"title": t, "exe": "", "hwnd": 1} for t in self.titles]

    def clipboard(self):
        return self.clip

    def processes(self):
        return {"explorer.exe"}

    def foreground(self):
        return {"title": self.titles[0] if self.titles else "", "exe": ""}


def _rule(**over) -> dict:
    r = {
        "id": "test.demo.rule",
        "title": "自检样例",
        "match": {"goal_regex": "^跑一下样例$"},
        "steps": ["wait 0.01"],
        "checks": [{"kind": "window", "regex": "自检窗口", "timeout_s": 0}],
        "conclusion": "样例完成",
        "risk": "low",
        "priority": 50,
        "source": "selftest",
        "tags": ["selftest"],
        "tests": {"hit": ["跑一下样例", "请跑一下样例"],
                  "miss": ["跑一下样例然后关掉", "不要跑一下样例"]},
    }
    r.update(over)
    return r


def main() -> int:
    res = []

    def check(name, cond, detail=""):
        res.append((name, bool(cond), str(detail)))

    # ---------------- A 规则库本身 ----------------
    rep = l0.validate_all()
    check("A1 规则库 schema 校验无错误", rep["ok"],
          f"rules={rep['rules']} errors={len(rep['errors'])} "
          f"warns={len(rep['warnings'])}"
          + ("" if rep["ok"] else " 首个错误: " + json.dumps(
              rep["errors"][0], ensure_ascii=False)))
    if rep["rules"]:
        rules, _ = l0.load()
        prep = l0.prepare(rules)
        bad = []
        for r in prep:
            for g in ((r.get("tests") or {}).get("hit") or []):
                if l0.match_one(r, str(g), "", "", skip_ctx=True) is None:
                    bad.append(f"{r.get('id')}:hit:{g}")
            for g in ((r.get("tests") or {}).get("miss") or []):
                if l0.match_one(r, str(g), "", "", skip_ctx=True) is not None:
                    bad.append(f"{r.get('id')}:miss:{g}")
        check("A2 每条规则的 hit/miss 样本全部符合预期", not bad,
              f"不符 {len(bad)} 条" + (f"，例: {bad[0]}" if bad else ""))
        no_src = [r.get("id") for r in rules if not str(r.get("source") or "").strip()]
        check("A3 每条规则都有 source", not no_src, f"缺来源 {len(no_src)}")
        no_chk = [r.get("id") for r in rules if not r.get("checks")]
        check("A4 每条规则都有 checks", not no_chk, f"缺验收 {len(no_chk)}")
        coord = [r.get("id") for r in rules
                 if any(str(s).strip().lower().startswith(("click ", "dclick ", "drag "))
                        for s in (r.get("steps") or []))]
        check("A5 规则里没有屏幕坐标动作", not coord, f"含坐标 {len(coord)}")
    else:
        check("A2 每条规则的 hit/miss 样本全部符合预期", True, "规则库为空，跳过")
        check("A3 每条规则都有 source", True, "规则库为空，跳过")
        check("A4 每条规则都有 checks", True, "规则库为空，跳过")
        check("A5 规则里没有屏幕坐标动作", True, "规则库为空，跳过")

    # ---------------- B 引擎 ----------------
    r_hi = _rule(id="test.b.hi", priority=80)
    r_lo = _rule(id="test.b.lo", priority=50)
    order = [r["id"] for r in l0.prepare([dict(r_lo), dict(r_hi)])]
    check("B1 匹配按 priority 降序", order[0] == "test.b.hi", order)

    r_slot = _rule(id="test.b.slot", priority=70,
                   match={"goal_regex": "^在样例里输入[:：]?(.{1,40})$"},
                   slots={"text": {"regex": "在样例里输入[:：]?(.{1,40})"}},
                   steps=["type {text}"],
                   checks=[{"kind": "clipboard", "regex": "^{text}$"}],
                   conclusion="已输入 {text}",
                   tests={"hit": ["在样例里输入 你好", "在样例里输入：abc"],
                          "miss": ["输入", "在样例里输入"]})
    prep = l0.prepare([dict(r_slot)])
    hit = l0.match_one(prep[0], "在样例里输入 你好", "", "")
    ok_slot = bool(hit) and hit["slots"].get("text") == "你好"
    lines = l0.render_steps(prep[0], hit["slots"]) if hit else None
    check("B2 槽位抽取与渲染", ok_slot and lines == ["type 你好"], f"slots={hit and hit['slots']} lines={lines}")

    # 一次性消费 + 计划完成
    tmp = Path(tempfile.mkdtemp(prefix="dp_l0_"))
    (tmp / "10_test.json").write_text(json.dumps({"schema": 1, "entries": [
        _rule(id="test.c.once", steps=["wait 0.01", "wait 0.01"],
              checks=[{"kind": "window", "regex": "自检窗口"}],
              conclusion="一次就好")]}, ensure_ascii=False), encoding="utf-8")
    cfg = load_config()
    cfg["ladder"] = dict(cfg.get("ladder") or {})
    cfg["ladder"].update({"enabled": True, "l0_rules_dir": str(tmp),
                          "audit_log": str(tmp / "ladder.jsonl"),
                          "quota_file": str(tmp / "quota.json")})
    lad = Ladder(cfg)
    lad.begin_task("t-once")
    env = FakeEnv(["自检窗口"])
    seq = []
    for _ in range(6):
        nxt = lad.next_l0("跑一下样例", "", "", env=env)
        if not nxt:
            break
        seq.append(nxt.get("line") or f"done:{nxt.get('done')}")
    check("B3 计划按序跑完并给出结论", seq[-1] == "done:一次就好" and len(seq) == 3, seq)
    check("B4 同一任务内同一条规则只触发一次",
          lad.next_l0("跑一下样例", "", "", env=env) is None, "第二次仍返回动作")

    # checks 失败 → 判失败、封规则、连续失败 +1
    (tmp / "10_test.json").write_text(json.dumps({"schema": 1, "entries": [
        _rule(id="test.c.badchk", steps=["wait 0.01"],
              checks=[{"kind": "window", "regex": "根本不存在的窗口"}]),
    ]}, ensure_ascii=False), encoding="utf-8")
    lad = Ladder(cfg)
    lad.begin_task("t-bad")
    lad.next_l0("跑一下样例", "", "", env=FakeEnv([]))
    nxt = lad.next_l0("跑一下样例", "", "", env=FakeEnv([]))
    check("B5 checks 不通过判失败并封规则",
          nxt is None and "test.c.badchk" in lad.blocked and lad.consec_fail == 1,
          f"blocked={lad.blocked} consec={lad.consec_fail}")

    # 执行失败（abort_plan）后不再触发
    lad = Ladder(cfg)
    lad.begin_task("t-abort")
    lad.next_l0("跑一下样例", "", "", env=FakeEnv(["自检窗口"]))
    lad.abort_plan("EXEC_FAIL")
    check("B6 中途失败后整条规则封掉",
          lad.next_l0("跑一下样例", "", "", env=FakeEnv(["自检窗口"])) is None
          and "test.c.badchk" in lad.blocked,
          f"blocked={lad.blocked}")

    # 审计落 tier=L0
    rows = []
    ap = Path(str(cfg["ladder"]["audit_log"]))
    if ap.exists():
        rows = [json.loads(x) for x in ap.read_text(encoding="utf-8").splitlines() if x.strip()]
    check("B7 审计里有 tier=L0 且带 rule_hit",
          any(r.get("tier") == "L0" and r.get("rule_hit") for r in rows),
          f"审计行 {len(rows)}")

    # ---------------- C 防呆 ----------------
    def errs_of(rule):
        return [i for i in l0.validate_rule(rule) if i["level"] == "error"]

    cases = [
        ("C1 坐标动作被拦", errs_of(_rule(steps=["click 100,200"])), "BANNED_VERB"),
        ("C2 危险命令被拦", errs_of(_rule(steps=["open cmd /c format c:"])), "DANGER_CMD"),
        ("C3 未锚定正则被拦", errs_of(_rule(match={"goal_regex": "样例"})), "NOT_ANCHORED"),
        ("C4 灾难性回溯被拦",
         errs_of(_rule(match={"goal_regex": "^(a+)+$"})), "CATA_BACKTRACK"),
        ("C5 无 checks 被拦", errs_of(_rule(checks=[])), "NO_CHECKS"),
        ("C6 样本不足被拦",
         errs_of(_rule(tests={"hit": ["跑一下样例"], "miss": ["x"]})), "WEAK_TESTS"),
        ("C7 没来源被拦", errs_of(_rule(source="")), "MISSING"),
        ("C8 槽位喂进 shell 被拦",
         errs_of(_rule(match={"goal_regex": "^执行[:：]?(.{1,20})$"},
                       slots={"text": {"regex": "执行[:：]?(.{1,20})"}},
                       steps=["open cmd", "type {text}"],
                       checks=[{"kind": "window", "regex": "命令提示符"}])),
         "SLOT_INTO_SHELL"),
        ("C9 open 槽位无白名单被拦",
         errs_of(_rule(match={"goal_regex": "^打开[:：]?(.{1,20})$"},
                       slots={"text": {"regex": "打开[:：]?(.{1,20})"}},
                       steps=["open {text}"])), "OPEN_SLOT_NO_ENUM"),
        ("C10 未定义槽位被拦",
         errs_of(_rule(steps=["type {nope}"])), "UNDEFINED_SLOT"),
    ]
    for name, errs, code in cases:
        check(name, any(e["code"] == code for e in errs),
              [e["code"] for e in errs] or "没报错")

    # ---------------- D 边界 ----------------
    empty = Path(tempfile.mkdtemp(prefix="dp_l0_empty_"))
    cfg2 = json.loads(json.dumps(cfg))
    cfg2["ladder"]["l0_rules_dir"] = str(empty)
    lad = Ladder(cfg2)
    lad.begin_task("t-empty")
    check("D1 规则目录为空时不崩且不匹配",
          lad.next_l0("随便", "", "", env=FakeEnv()) is None and lad.rules == [],
          f"rules={len(lad.rules)}")

    lad = Ladder(cfg)
    lad.begin_task("t-net")
    real = socket.socket
    calls = {"n": 0}

    def _nonet(*a, **k):
        calls["n"] += 1
        raise AssertionError("L0 不应出网")

    socket.socket = _nonet
    try:
        lad.next_l0("跑一下样例", "", "", env=FakeEnv(["自检窗口"]))
    finally:
        socket.socket = real
    check("D2 L0 匹配与推进过程不出网", calls["n"] == 0, f"socket 调用 {calls['n']}")

    # ---------------- E 高级语义（v0.11.0 新增） ----------------
    # E1 前置条件不满足：视为"不适用"，顺延给次优规则，不计失败
    (tmp / "10_test.json").write_text(json.dumps({"schema": 1, "entries": [
        _rule(id="test.e.needs", priority=90,
              preconditions=[{"kind": "exe_present", "name": "definitely_not_here.exe"}],
              checks=[{"kind": "window", "regex": "自检窗口"}], conclusion="不该是我"),
        _rule(id="test.e.fallback", priority=50,
              checks=[{"kind": "window", "regex": "自检窗口"}], conclusion="轮到我了")]},
        ensure_ascii=False), encoding="utf-8")
    lad = Ladder(cfg)
    lad.begin_task("t-pre")
    nxt = lad.next_l0("跑一下样例", "", "", env=FakeEnv(["自检窗口"]))
    check("E1 前置不满足判定为不适用并顺延次优规则",
          (nxt or {}).get("rule") == "test.e.fallback" and lad.consec_fail == 0
          and "test.e.needs" in lad.na,
          f"nxt={nxt} na={sorted(lad.na)} consec={lad.consec_fail}")

    # E2 弃用规则永不匹配（留着可查）
    dep = _rule(id="test.e.dep", deprecated=True)
    dep_p = l0.prepare([dict(dep)])
    check("E2 deprecated 规则不参与匹配",
          l0.match_one(dep_p[0], "跑一下样例", "", "") is None, "仍然命中了")

    # E3 离线验收夹具：对的夹具放过、错的夹具被 doctor 拦下
    fx_ok = _rule(id="test.e.fx", match={"goal_regex": "^请?跑一下样例$"},
                  checks=[{"kind": "window", "regex": "记事本"}],
                  tests={"hit": ["跑一下样例", "请跑一下样例"],
                         "miss": ["跑一下样例然后关掉", "不要跑一下样例"],
                         "checks": [{"env": {"windows": ["无标题 - 记事本"]}, "expect": "pass"},
                                    {"env": {"windows": ["计算器"]}, "expect": "fail"}]})
    errs_ok = [i for i in l0.validate_rule(fx_ok) if i["level"] == "error"]
    fx_bad = json.loads(json.dumps(fx_ok))
    fx_bad["tests"]["checks"] = [{"env": {"windows": ["计算器"]}, "expect": "pass"}]
    errs_bad = [i["code"] for i in l0.validate_rule(fx_bad) if i["level"] == "error"]
    check("E3 验收夹具能离线跑通并拦住错期望",
          not errs_ok and "FIXTURE_FAIL" in errs_bad,
          f"good={[e['code'] for e in errs_ok]} bad={errs_bad}")

    # E4 checks 支持多正则 + conj=or
    or_rule = dict(fx_ok)
    or_rule["checks"] = [{"kind": "window", "regex": ["记事本", "计算器"], "conj": "or"}]
    or_ok = l0.evaluate_checks(or_rule, {}, env=l0.FakeEnv({"windows": ["计算器"]}))
    and_rule = dict(fx_ok)
    and_rule["checks"] = [{"kind": "window", "regex": ["记事本", "计算器"]}]
    and_bad = l0.evaluate_checks(and_rule, {}, env=l0.FakeEnv({"windows": ["计算器"]}))
    check("E4 checks 多正则按 conj 组合", or_ok["ok"] and not and_bad["ok"],
          f"or={or_ok['ok']} and={and_bad['ok']}")

    # E5 非法验收通道被拦
    via_bad = _rule(checks=[{"kind": "window", "regex": "x", "via": "telepathy"}])
    check("E5 非法 via 被拦",
          "BAD_VIA" in [i["code"] for i in l0.validate_rule(via_bad) if i["level"] == "error"],
          "没报错")

    # E6 槽位值带控制字符 → 判不适用
    ctl = _rule(id="test.e.ctl",
                match={"goal_regex": "^在样例里输入[:：]?(.{1,40})$"},
                slots={"text": {"regex": "在样例里输入[:：]?(.{1,40})"}},
                steps=["type {text}"],
                checks=[{"kind": "clipboard", "regex": "^{text}$"}],
                tests={"hit": ["在样例里输入 你好", "在样例里输入：abc"],
                       "miss": ["输入", "在样例里输入"]})
    ctl_p = l0.prepare([dict(ctl)])
    check("E6 槽位里的控制字符被拒收",
          l0.match_one(ctl_p[0], "在样例里输入 a\x07b", "", "") is None,
          "带 BEL 的目标句仍被接受")

    # E7 前台不是目标窗口时，发键前中止（不向错误窗口补发）
    (tmp / "10_test.json").write_text(json.dumps({"schema": 1, "entries": [
        _rule(id="test.e.fg", match={"goal_regex": "^跑一下样例$", "title_regex": "记事本"},
              steps=["key ctrl+a"], checks=[{"kind": "window", "regex": "记事本"}])]},
        ensure_ascii=False), encoding="utf-8")
    lad = Ladder(cfg)
    lad.begin_task("t-fg")
    nxt = lad.next_l0("跑一下样例", "无标题 - 记事本", "", env=FakeEnv(["文件资源管理器"]))
    check("E7 前台不符时中止计划且不算命中成功",
          nxt is None and "test.e.fg" in lad.blocked
          and lad.blocked["test.e.fg"]["why"] == "FOREGROUND_NOT_TARGET",
          f"nxt={nxt} blocked={lad.blocked}")

    # E8 失败冷却时间被记录（跨任务拦一会儿）
    (tmp / "10_test.json").write_text(json.dumps({"schema": 1, "entries": [
        _rule(id="test.e.cool", cooldown_after_fail_s=30,
              checks=[{"kind": "window", "regex": "根本不存在的窗口"}])]},
        ensure_ascii=False), encoding="utf-8")
    lad = Ladder(cfg)
    lad.begin_task("t-cool")
    lad.next_l0("跑一下样例", "", "", env=FakeEnv([]))
    lad.next_l0("跑一下样例", "", "", env=FakeEnv([]))
    until = (lad.blocked.get("test.e.cool") or {}).get("until", 0)
    check("E8 失败后按 cooldown_after_fail_s 记冷却",
          until > time.time() + 20, f"until={until}")

    # E9 前置条件写错被拦
    pre_bad = _rule(preconditions=[{"kind": "telepathy"}])
    check("E9 非法前置条件被拦",
          "BAD_PRE" in [i["code"] for i in l0.validate_rule(pre_bad) if i["level"] == "error"],
          "没报错")

    # E10 审计带验收明细与 via（回答"这条是怎么验成功的"）
    rows = []
    ap = Path(str(cfg["ladder"]["audit_log"]))
    if ap.exists():
        rows = [json.loads(x) for x in ap.read_text(encoding="utf-8").splitlines() if x.strip()]
    check("E10 审计行带 checks 明细与 via",
          any(r.get("checks") and r.get("via") for r in rows),
          f"审计行 {len(rows)}")

    ok = all(r[1] for r in res)
    if "--text" in sys.argv:
        print(f"巧手 Mindreach L0 自检：{sum(1 for r in res if r[1])}/{len(res)} 通过")
        for name, good, detail in res:
            print(f" {'OK ' if good else '!! '} {name}" + (f"  [{detail}]" if detail else ""))
    else:
        print(json.dumps({"ok": ok, "cases": [
            {"name": n, "ok": g, "detail": d} for n, g, d in res]}, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
