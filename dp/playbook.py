# -*- coding: utf-8 -*-
"""L1 剧本：把「骨架固定、只有参数和分支要临场判断」的任务写成数据。

与 L0 的分工（见 docs/L1-RULES-DESIGN.md）：
  L0 = 做法唯一、可写死、零模型；
  L1 = 骨架给定、模型只在骨架内挑下一步（免费模型，按步计一次调用）；
  L2 = 没有骨架，强模型全自由规划。

本模块只做三件事：载入剧本 → 绑定一次任务 → 给出契约文本与动作白名单。
真正的执行仍在 planner 的行协议循环里，验收复用 l0.evaluate_checks，绝不另造一套。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import l0
from .util import ROOT

DEFAULT_DIR = "rules/l1"
MAX_GOAL = 400
BASE_VERBS = {"open", "focus", "key", "type", "wait", "waitfor",
              "clipboard", "shot", "done"}
UIA_VERBS = {"clickref", "actref"}
BANNED_VERBS = {"click", "dclick", "rclick", "drag", "scroll", "move",
                "ask", "ext", "uia"}
CHECK_KINDS = {"window", "window_gone", "clipboard", "file", "process"}
ON_FAIL = {"escalate_l2", "abort"}
DANGER = ("format", "diskpart", "shutdown", "bcdedit", "vssadmin", "net user",
          "reg delete", "del /", "rd /s", "cipher /w")
ID_RE = re.compile(r"^l1(\.[a-z0-9_]+)+$")


# ---------------------------------------------------------------- 载入
def load(dirpath: str | Path | None = None) -> tuple[list[dict], list[dict]]:
    d = Path(dirpath) if dirpath else (ROOT / DEFAULT_DIR)
    rules: list[dict] = []
    errors: list[dict] = []
    if not d.exists():
        return rules, errors
    for p in sorted(d.glob("*.json")):
        try:
            doc = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception as e:
            errors.append({"file": p.name, "level": "error", "code": "BAD_JSON",
                           "msg": f"{type(e).__name__}: {e}"})
            continue
        ents = doc.get("entries") if isinstance(doc, dict) else doc
        if isinstance(doc, dict) and doc.get("schema") not in (None, "l1", 1, "1"):
            errors.append({"file": p.name, "level": "error", "code": "BAD_SCHEMA",
                           "msg": f"schema={doc.get('schema')!r}，应为 \"l1\""})
        for i, e in enumerate(ents or []):
            if not isinstance(e, dict):
                errors.append({"file": p.name, "level": "error", "code": "BAD_ENTRY",
                               "msg": f"{p.name} 第 {i} 条不是对象"})
                continue
            e = dict(e)
            e["_file"] = p.name
            e["_index"] = i
            errors += validate_rule(e)
            rules.append(e)      # enabled=false 的也载入：只用于索引/统计，match_rule 会跳过
    return rules, errors


def prepare(rules: list[dict]) -> list[dict]:
    """预编译意图正则，按 (priority↓, 约束条数↓, id↑) 排定，保证绑定确定。"""
    out = []
    for r in rules:
        m = r.get("match") or {}
        try:
            r["_intent_re"] = re.compile(str(m.get("intent_regex") or ""))
        except re.error:
            r["_intent_re"] = None
        out.append(r)
    out.sort(key=lambda r: (-int(r.get("priority", 50) or 0),
                            -len(r.get("slots") or {}), str(r.get("id"))))
    return out


# ---------------------------------------------------------------- 匹配
def extract_slots(rule: dict, m: re.Match) -> dict | None:
    """优先用命名组，其次用 slots.<name>.regex 从目标句抽；抽不到/越界即不适用。"""
    goal = m.string
    groups = m.groupdict() or {}
    out: dict[str, str] = {}
    specs = rule.get("slots") or {}
    if not isinstance(specs, dict):
        return {}
    for name, spec in specs.items():
        spec = spec or {}
        val = groups.get(name)
        if val is None and spec.get("regex"):
            try:
                hit = re.search(str(spec["regex"]), goal, re.S)
            except re.error:
                return None
            val = (hit.group(1) if hit and hit.groups() else
                   (hit.group(0) if hit else ""))
        val = (val or "").strip()
        if not val:
            if spec.get("required", True):
                return None
            out[name] = ""
            continue
        if len(val) > int(spec.get("max", 200) or 200):
            return None
        if "\r" in val or "\n" in val:
            return None
        if any(ord(c) < 32 or ord(c) == 127 for c in val):
            return None
        if spec.get("regex"):
            try:
                if not re.fullmatch(str(spec["regex"]), val, re.S):
                    return None
            except re.error:
                return None
        enum = spec.get("enum")
        if enum and val not in enum:
            return None
        out[name] = val
    return out


def match_rule(rule: dict, goal: str, wins: str = "", env=None) -> dict | None:
    """fullmatch 意图 → 前置/窗口不满足算「不适用」→ 抽槽位。"""
    if rule.get("enabled") is False:
        return None
    rx = rule.get("_intent_re")
    if rx is None:
        return None
    goal = (goal or "")[:MAX_GOAL].strip()
    try:
        m = rx.fullmatch(goal)
    except re.error:
        return None
    if not m:
        return None
    for neg in (rule.get("match") or {}).get("negatives") or []:
        try:
            if re.search(str(neg), goal):
                return None
        except re.error:
            return None
    req = rule.get("requires") or {}
    if isinstance(req.get("pre"), list) and req["pre"]:
        if l0.check_preconditions({"preconditions": req["pre"]}):
            return None
    if req.get("window"):
        try:
            if not re.search(str(req["window"]), wins or ""):
                return None
        except re.error:
            return None
    slots = extract_slots(rule, m)
    if slots is None:
        return None
    return {"rule": rule, "slots": slots}


# ---------------------------------------------------------------- 契约与验收
def entry_steps(rule: dict, slots: dict) -> list[str] | None:
    return l0.render_steps({"steps": rule.get("entry_steps") or []}, slots)


def contract_text(rule: dict, slots: dict) -> str:
    """渲染给模型的契约块：目标参数 / 允许动词 / 里程碑 / 停止条件 / 判据 / 预算。"""
    def R(s):
        return l0.render(str(s), slots) or str(s)

    verbs = [str(v) for v in (rule.get("allowed_verbs") or [])]
    budget = rule.get("budget") or {}
    lines = [f"[L1 剧本 {rule.get('id')}] {R(rule.get('title') or '')}"]
    if slots:
        lines.append("参数：" + "；".join(f"{k}={v}" for k, v in slots.items()))
    lines.append("本剧本内只允许这些动作（越界视为无效，会被打回）：" + " / ".join(verbs))
    lines.append("按键一律写成 `key 组合`（例：key ENTER、key CTRL+S、key CTRL+V）；"
                 "`type` 只发送文字，不要在 type 里写 {enter} 这类按键记号。")
    ms = rule.get("milestones") or []
    if ms:
        lines.append("里程碑（按序完成，不要跳步）：")
        for x in ms:
            want = R((x or {}).get("want") or "")
            hint = R((x or {}).get("hint") or "")
            lines.append(f"  - {(x or {}).get('id') or ''} {want}" + (f"（{hint}）" if hint else ""))
    stop = [R(s) for s in (rule.get("stop_if") or [])]
    if stop:
        lines.append("出现这些情况立即停止并如实报告：" + "；".join(stop))
    chk = rule.get("checks") or []
    if chk:
        desc = []
        for c in chk:
            c = c or {}
            if c.get("kind") == "file":
                desc.append(f"文件 {R(c.get('path'))} {'存在' if c.get('must','exists')=='exists' else '不存在'}")
            elif c.get("kind") == "clipboard":
                desc.append("剪贴板内容匹配 " + R(c.get("regex")))
            elif c.get("kind") == "process":
                desc.append(f"进程 {c.get('name')} 在运行")
            elif c.get("kind") == "window_gone":
                desc.append("窗口 " + R(c.get("regex")) + " 已关闭")
            else:
                desc.append("窗口 " + R(c.get("regex")) + " 可见")
        lines.append("完成判据（由系统复验，你的自述不算成功）：" + "；".join(desc))
    lines.append(f"预算：最多 {int(budget.get('max_steps', 12) or 12)} 步 / "
                 f"{int(budget.get('max_seconds', 120) or 120)} 秒。")
    lines.append("最后一步输出 `done <结论>`；不准把「我以为成了」当成功。")
    return "\n".join(lines)


def check_success(rule: dict, slots: dict, env=None, timeout_s: float = 8.0) -> dict:
    return l0.evaluate_checks({"checks": rule.get("checks") or []}, slots,
                              env=env, timeout_s=timeout_s)


# ---------------------------------------------------------------- 绑定态
class Playbook:
    """一次任务绑定一条剧本，负责动作白名单、预算与收尾验收。"""

    def __init__(self, cfg: dict | None = None, trace=None, dirpath=None):
        conf = (cfg or {}).get("ladder") or {}
        self.dir = Path(dirpath or (ROOT / str(conf.get("l1_rules_dir") or DEFAULT_DIR)))
        self.trace = trace
        self.rules: list[dict] = []
        self.bound: dict | None = None
        self.calls = 0
        self.stalls = 0
        self.t0 = 0.0
        self.reload()

    # -- 载入
    def reload(self) -> int:
        rules, errors = load(self.dir)
        self.rules = prepare(rules)
        if errors and self.trace is not None:
            self.trace.event("playbook.load_errors", count=len(errors))
        return len(self.rules)

    # -- 绑定
    def bind(self, goal: str, wins: str = "", env=None) -> dict | None:
        import time
        for r in self.rules:
            hit = match_rule(r, goal, wins, env)
            if hit:
                self.bound = {"rule": hit["rule"], "slots": hit["slots"],
                              "steps": 0, "calls": 0, "stalls": 0,
                              "t0": time.time()}
                self.t0 = self.bound["t0"]
                if self.trace is not None:
                    self.trace.event("playbook.bind", rule=hit["rule"].get("id"))
                return self.bound
        return None

    def unbind(self) -> None:
        self.bound = None

    # -- 契约
    def contract(self) -> str:
        if not self.bound:
            return ""
        return contract_text(self.bound["rule"], self.bound["slots"])

    def entry(self) -> list[str]:
        if not self.bound:
            return []
        return entry_steps(self.bound["rule"], self.bound["slots"]) or []

    # -- 约束
    def allows(self, verb: str) -> bool:
        if not self.bound:
            return True
        allowed = set(self.bound["rule"].get("allowed_verbs") or [])
        if verb in BANNED_VERBS:
            return False
        return verb in allowed

    def note_call(self) -> None:
        if self.bound:
            self.bound["calls"] += 1

    def note_step(self) -> None:
        """记一步（模型每产出一行算一步，含被拒的动作），用于步数预算。"""
        if self.bound:
            self.bound["steps"] += 1

    def stall(self) -> bool:
        """记一次无效轮次；返回 True 表示已达上限，剧本该作废。"""
        if not self.bound:
            return False
        self.bound["stalls"] += 1
        need = int((self.bound["rule"].get("fallback") or {}).get("max_stalls", 2) or 2)
        return self.bound["stalls"] >= need

    def over_budget(self) -> str | None:
        import time
        if not self.bound:
            return None
        b = self.bound["rule"].get("budget") or {}
        if self.bound["steps"] >= int(b.get("max_steps", 12) or 12):
            return "L1_BUDGET_STEPS"
        if time.time() - self.bound["t0"] > float(b.get("max_seconds", 120) or 120):
            return "L1_BUDGET_SECONDS"
        if self.bound["calls"] >= int(b.get("max_model_calls", 12) or 12):
            return "L1_BUDGET_CALLS"
        return None

    # -- 收尾
    def finish(self, env=None) -> dict:
        if not self.bound:
            return {"ok": False, "why": "NOT_BOUND"}
        rule, slots = self.bound["rule"], self.bound["slots"]
        verdict = check_success(rule, slots, env=env)
        fb = rule.get("fallback") or {}
        on_fail = str(fb.get("on_fail") or "escalate_l2")
        if on_fail not in ON_FAIL:
            on_fail = "escalate_l2"
        return {"ok": bool(verdict.get("ok")), "rule": rule.get("id"),
                "checks": verdict.get("checks"), "via": verdict.get("via"),
                "on_fail": on_fail}


# ---------------------------------------------------------------- 校验
def validate_rule(rule: dict) -> list[dict]:
    """一条剧本的静态校验；error 级问题不许进库（口径见 docs/L1-RULES-DESIGN.md §6）。"""
    iss: list[dict] = []

    def err(code, msg):
        iss.append({"id": rule.get("id"), "level": "error", "code": code, "msg": msg})

    def warn(code, msg):
        iss.append({"id": rule.get("id"), "level": "warn", "code": code, "msg": msg})

    rid = str(rule.get("id") or "")
    if not ID_RE.match(rid):
        err("BAD_ID", f"id={rid!r} 不符合 l1.域.对象.动作")
    if not str(rule.get("title") or "").strip():
        err("NO_TITLE", "缺 title")
    m = rule.get("match") or {}
    pat = str(m.get("intent_regex") or "")
    if not pat:
        err("NO_INTENT", "缺 match.intent_regex")
        return iss
    try:
        rx = re.compile(pat)
    except re.error as e:
        err("BAD_REGEX", f"intent_regex 编译失败: {e}")
        return iss
    hits = [str(x) for x in (rule.get("tests") or {}).get("hit") or []]
    miss = [str(x) for x in (rule.get("tests") or {}).get("miss") or []]
    if not hits:
        err("NO_TESTS_HIT", "tests.hit 至少 1 条")
    if not miss:
        err("NO_TESTS_MISS", "tests.miss 至少 1 条")
    for g in hits:
        if not rx.fullmatch(g[:MAX_GOAL].strip()):
            err("TEST_HIT_FAIL", f"hit 样本未命中: {g!r}")
            continue
        mm = rx.fullmatch(g[:MAX_GOAL].strip())
        if extract_slots(rule, mm) is None:
            err("TEST_SLOT_FAIL", f"hit 样本抽槽失败: {g!r}")
    for g in (m.get("negatives") or []):
        try:
            if rx.fullmatch(str(g)[:MAX_GOAL].strip()):
                err("NEG_HIT", f"negatives 里这条被自己的意图命中了: {g!r}")
        except re.error as e:
            err("BAD_NEG", f"negatives 编译失败: {e}")
    for g in miss:
        if rx.fullmatch(g[:MAX_GOAL].strip()):
            err("TEST_MISS_FAIL", f"miss 样本不应命中: {g!r}")

    # 槽位
    for name, spec in (rule.get("slots") or {}).items():
        spec = spec or {}
        if not spec.get("regex"):
            err("SLOT_NO_REGEX", f"槽位 {name} 缺 regex")
        if not re.search(r"\{%s\}" % re.escape(str(name)),
                         json.dumps(rule, ensure_ascii=False)):
            warn("SLOT_UNUSED", f"槽位 {name} 没有被任何字段引用")

    # 开场动作
    for line in (rule.get("entry_steps") or []):
        s = str(line).strip()
        if not s:
            err("EMPTY_STEP", "entry_steps 有空行")
            continue
        verb = s.split(" ", 1)[0].lower()
        if verb in BANNED_VERBS:
            err("BANNED_VERB", f"entry_steps 用了禁用动词: {s!r}")
        elif verb not in l0.VERBS:
            err("UNKNOWN_VERB", f"entry_steps 动词不在白名单: {s!r}")
        for bad in DANGER:
            if bad in s.lower():
                err("DANGER", f"entry_steps 含危险命令: {s!r}")

    # 动作集
    allowed = [str(v) for v in (rule.get("allowed_verbs") or [])]
    if not allowed:
        err("NO_VERBS", "allowed_verbs 不能为空")
    for v in allowed:
        if v in BANNED_VERBS or v not in (BASE_VERBS | UIA_VERBS):
            err("BAD_VERB", f"allowed_verbs 含非法动词: {v!r}")
    need_uia = bool(rule.get("requires_uia"))
    if not need_uia and (set(allowed) & UIA_VERBS):
        err("UIA_VERB_WITHOUT_FLAG", "用了 clickref/actref 却没标 requires_uia")
    if need_uia and rule.get("enabled") is not False:
        err("UIA_NOT_ENABLED", "requires_uia=true 的剧本必须 enabled=false（当前无 UIA 桥）")

    # 里程碑
    ms = rule.get("milestones") or []
    if not ms:
        err("NO_MILESTONE", "milestones 至少 1 条")
    for x in ms:
        if not str((x or {}).get("want") or "").strip():
            err("MILESTONE_NO_WANT", "milestone 缺 want")

    # 验收
    chk = rule.get("checks") or []
    if not chk:
        err("NO_CHECKS", "checks 至少 1 条（没有验收的剧本等于没跑成功也不知道）")
    for c in chk:
        c = c or {}
        if c.get("kind") not in CHECK_KINDS:
            err("BAD_CHECK_KIND", f"checks.kind 非法: {c.get('kind')!r}")
        try:
            for one in ([c.get("regex")] if not isinstance(c.get("regex"), list)
                        else c.get("regex") or []):
                if one is not None:
                    re.compile(str(one))
            if c.get("kind") == "file" and not c.get("path"):
                err("CHECK_NO_PATH", "file 验收缺 path")
        except re.error as e:
            err("BAD_CHECK_REGEX", f"checks.regex 编译失败: {e}")

    # 预算与兜底
    b = rule.get("budget") or {}
    for k, hi in (("max_steps", 30), ("max_seconds", 300), ("max_model_calls", 25)):
        if k not in b:
            err("NO_BUDGET", f"budget 缺 {k}")
            continue
        try:
            v = int(b[k])
        except Exception:
            err("BAD_BUDGET", f"budget.{k} 不是整数")
            continue
        if v <= 0 or v > hi:
            err("BAD_BUDGET", f"budget.{k}={v} 超出 (0,{hi}]")
    fb = rule.get("fallback") or {}
    if fb.get("on_fail") and str(fb["on_fail"]) not in ON_FAIL:
        err("BAD_FALLBACK", f"fallback.on_fail={fb['on_fail']!r} 只能是 escalate_l2 / abort")

    if not str(rule.get("source") or "").strip():
        err("NO_SOURCE", "缺 source（写不出出处的剧本不许进库）")
    return iss


def validate_all(dirpath: str | Path | None = None) -> dict:
    rules, errors = load(dirpath)
    seen: dict[str, str] = {}
    dup: list[dict] = []
    for r in rules:
        rid = str(r.get("id") or "")
        if rid in seen:
            dup.append({"id": rid, "level": "error", "code": "DUP_ID",
                        "msg": f"与 {seen[rid]} 重复"})
        seen[rid] = r.get("_file") or ""
    errs = [e for e in errors if e.get("level") == "error"] + dup
    warns = [e for e in errors if e.get("level") == "warn"]
    return {"ok": not errs, "rules": len(rules), "errors": errs, "warnings": warns}
