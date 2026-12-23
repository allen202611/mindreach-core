# -*- coding: utf-8 -*-
"""三级模型分层：L0 规则零成本 / L1 免费模型 / L2 升级重规划。

规格：Qiaoshou-模型分级改造规格-v1；L0 的规则格式与校验见 docs/L0-RULES-DESIGN.md。
本模块只做「路由 + 失败计数 + 配额 + 审计 + L0 计划推进」，不持有任何模型连接；
真正的 HTTP 调用仍由 planner 的 _ModelClient 完成，避免双出口。

L0 的执行语义（0.11.0 起）：
  触发 → 跑完 steps（逐步过安全门）→ checks 验收 → 直接给出结论。
一条规则在一个任务内只触发一次；跑挂了就整条封掉，交给 L1 重新规划。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from .quota import Quota
from .util import ROOT, now_iso

BLOCKED_MODELS = ("glm-4.6", "embedding-3")          # 账户余额 0，调用必报 1113
ALLOWED_L1 = ("glm-4-flash", "glm-4-flash-250414", "glm-4-air", "glm-4-plus")


class Ladder:
    def __init__(self, cfg: dict, trace=None):
        self.cfg = cfg or {}
        self.conf = self.cfg.get("ladder") or {}
        self.enabled = bool(self.conf.get("enabled", False))
        self.trace = trace
        self.rules_dir = ROOT / str(self.conf.get("l0_rules_dir") or "rules/l0")
        self.audit_path = ROOT / str(self.conf.get("audit_log") or "logs/ladder.jsonl")
        l2 = self.conf.get("l2") or {}
        self.quota = Quota(self.conf.get("quota_file") or "%APPDATA%/Qiaoshou/quota.json",  # 历史标识，勿改（改了会断链）：配额文件路径
                           int(l2.get("daily_cap", 50)))
        self.consec_fail = 0
        self.task_id = ""
        # L2/L3 运行态：没 key 只报一次；每个任务最多出一份 L3 交接报告
        self._l2_notready_audited = False
        self.l3_reported = 0
        # L0 运行态：一次任务内的已用/已封规则 + 正在跑的计划
        self.used: set[str] = set()
        self.blocked: dict[str, dict] = {}      # id → {"why":…, "until":…}
        self.na: set[str] = set()               # 前置条件不适用（不算失败）
        self.plan: dict | None = None
        self._l0 = None
        self._router = None
        # L0 规则库/模块加载失败置 True：上层不得进入自由模型循环，按最保守档交人
        self.l0_unavailable = False
        self.rules = self._load_rules()
        self.model_guard = self._check_models()

    # ---------------- L0 规则 ----------------
    def _l0mod(self):
        if self._l0 is None:
            try:
                from . import l0 as _l0
                self._l0 = _l0
            except Exception:
                self._l0 = False
                self.l0_unavailable = True
        return self._l0 or None

    def _load_rules(self) -> list:
        mod = self._l0mod()
        if mod is None:                       # L0 模块缺失：记不可用，不退化空规则继续跑
            self.l0_unavailable = True
            self.audit(tier="L0", ok=False, err="L0_UNAVAILABLE", phase="load")
            return []
        try:
            rules, errors = mod.load(self.rules_dir)
        except Exception as e:
            self.l0_unavailable = True
            self.audit(tier="L0", ok=False, err="L0_UNAVAILABLE", phase="load",
                       exc=f"{type(e).__name__}: {e}")
            return []
        if errors and self.trace is not None:
            self.trace.event("ladder.l0_load_errors", count=len(errors))
        out = []
        for r in rules:
            # 兼容规格 v1 的最简写法：{match, action} 视作单步计划
            if not r.get("steps") and str(r.get("action") or "").strip():
                r = dict(r)
                r["steps"] = [str(r["action"]).strip()]
                r["_legacy"] = True
            if not r.get("steps"):
                continue
            out.append(r)
        try:
            return mod.prepare(out)
        except Exception as e:
            self.l0_unavailable = True
            self.audit(tier="L0", ok=False, err="L0_UNAVAILABLE", phase="prepare",
                       exc=f"{type(e).__name__}: {e}")
            return out

    def reload_rules(self) -> int:
        self.rules = self._load_rules()
        return len(self.rules)

    # ---------------- 任务生命周期 ----------------
    def begin_task(self, task_id: str = "") -> None:
        self.task_id = task_id
        self.consec_fail = 0                  # 任务开始清零（规格 §3）
        self.used.clear()
        self.blocked.clear()
        self.na.clear()
        self.plan = None

    def _block(self, rid: str, why: str, rule: dict | None = None) -> None:
        """封掉一条规则；带冷却时间（跨任务也拦一会儿，避免反复撞同一条坏规则）。"""
        cool = 0
        if rule is not None:
            try:
                cool = int(rule.get("cooldown_after_fail_s", 0) or 0)
            except Exception:
                cool = 0
        self.blocked[rid] = {"why": why, "until": time.time() + cool}

    def abort_plan(self, why: str) -> None:
        """计划中途失败：整条规则封掉，本任务内不再触发，交给 L1。"""
        if not self.plan:
            return
        rule = self.plan["rule"]
        rid = str(rule.get("id") or "")
        self._block(rid, why, rule)
        self.audit(tier="L0", ok=False, rule_hit=rid, err=why)
        self.note_fail(why)
        self.plan = None

    # ---------------- 匹配 ----------------
    def _pick(self, goal: str, wins: str = "", exe: str = "", quiet: bool = False):
        """按优先级取第一条"能接且跑得动"的规则；不适用（前置条件不满足）就顺延。"""
        mod = self._l0mod()
        if mod is None or self.l0_unavailable or not self.rules:
            return None
        now = time.time()
        for r in self.rules:
            rid = str(r.get("id") or "")
            if rid in self.used or rid in self.na:
                continue
            blk = self.blocked.get(rid)
            if blk and (not blk.get("until") or now < blk["until"]):
                continue
            if blk:                                  # 冷却到期：解封再试一次
                self.blocked.pop(rid, None)
            hit = mod.match_one(r, goal, wins or "", exe or "")
            if not hit:
                continue
            unmet = mod.check_preconditions(r)
            if unmet:                                # 这台机器上没有它要的东西 → 不适用
                self.na.add(rid)
                if not quiet:
                    self.audit(tier="L0", rule_hit=rid, err="NOT_APPLICABLE",
                               phase="pick",
                               checks=[{"kind": "precondition", "ok": False,
                                        "via": "caller_check", "why": ",".join(unmet)}])
                continue
            return hit
        return None

    def peek_l0(self, goal: str, wins: str = "", exe: str = ""):
        """只问"有没有规则愿意接这个目标"，不产生副作用（用于判断能否零模型启动）。"""
        if not self.enabled:
            return None
        hit = self._pick(goal, wins, exe, quiet=True)
        if not hit:
            return None
        mod = self._l0mod()
        steps = mod.render_steps(hit["rule"], hit["slots"]) if mod else None
        return {"id": hit["rule"].get("id"), "steps": steps}

    def match_l0(self, goal: str, wins: str = "") -> str | None:
        """兼容旧接口：返回命中规则的第一行动作（不推进计划、不记 used）。

        新代码请用 next_l0()：它会按计划一步步交动作，并在最后做验收。
        """
        hit = self._pick(goal, wins, "")
        if not hit:
            return None
        mod = self._l0mod()
        steps = mod.render_steps(hit["rule"], hit["slots"]) if mod else None
        if not steps:
            return None
        self.audit(tier="L0", rule_hit=str(hit["rule"].get("id") or ""), ok=True)
        return steps[0]

    # ---------------- L0 计划推进 ----------------
    def next_l0(self, goal: str, wins: str = "", exe: str = "", env=None) -> dict | None:
        """推进 L0：返回 {"line":…} 交下一步、{"done":结论} 收尾、None 表示该交给 L1。"""
        if not self.enabled:
            return None
        mod = self._l0mod()
        if mod is None:
            return None

        if self.plan is None:
            hit = self._pick(goal, wins, exe)
            if not hit:
                return None
            rule, slots = hit["rule"], hit["slots"]
            steps = mod.render_steps(rule, slots)
            if not steps:
                rid = str(rule.get("id") or "")
                self._block(rid, "RENDER_FAIL", rule)
                self.audit(tier="L0", ok=False, rule_hit=rid, err="RENDER_FAIL")
                return None
            rid = str(rule.get("id") or "")
            self.used.add(rid)
            self.plan = {"rule": rule, "slots": slots, "steps": steps,
                         "cursor": 0, "t0": time.perf_counter(),
                         "budget": float(rule.get("max_seconds", 60) or 60)}
            self.audit(tier="L0", rule_hit=rid, ok=True, step=0, phase="plan")
            if self.trace is not None:
                self.trace.event("ladder.l0_plan", rule=rid, steps=len(steps))

        plan = self.plan
        rid = str(plan["rule"].get("id") or "")
        if time.perf_counter() - plan["t0"] > plan["budget"]:
            self.abort_plan("L0_BUDGET")
            return None
        if plan["cursor"] < len(plan["steps"]):
            line = plan["steps"][plan["cursor"]]
            # 发键/打字前先确认"还是那个窗口"：焦点被抢时盲发等于误投，且往往不报错
            verb = line.strip().split(" ", 1)[0].lower()
            if verb in ("key", "type") and env is not None:
                why = self._foreground_mismatch(plan["rule"], env)
                if why:
                    self.abort_plan(why)
                    return None
            plan["cursor"] += 1
            return {"line": line, "rule": rid, "step": plan["cursor"]}
        # steps 跑完 → 验收
        verdict = mod.evaluate_checks(plan["rule"], plan["slots"], env=env,
                                      timeout_s=8.0)
        self.plan = None
        if verdict.get("ok"):
            concl = mod.render(str(plan["rule"].get("conclusion") or ""), plan["slots"])
            self.audit(tier="L0", ok=True, rule_hit=rid, step=plan["cursor"],
                       checks=verdict.get("checks"))
            if self.trace is not None:
                self.trace.event("ladder.l0_done", rule=rid)
            return {"done": concl or "已完成", "rule": rid,
                    "checks": verdict.get("checks")}
        self._block(rid, "CHECK_FAIL", plan["rule"])
        self.audit(tier="L0", ok=False, rule_hit=rid, err="CHECK_FAIL",
                   checks=verdict.get("checks"))
        self.note_fail("L0_CHECK_FAIL")
        return None

    @staticmethod
    def _foreground_mismatch(rule: dict, env) -> str | None:
        """前台窗口与规则约束不符就返回失败码；规则没写窗口约束时不做判断。

        fail-closed：前台读不到/标题进程双空/正则异常，都按"不确定"中止计划，
        不盲发 key/type（焦点被抢时盲发等于误投）。
        """
        m = rule.get("match") or {}
        if not (m.get("title_regex") or m.get("exe_regex") or m.get("not_title_regex")):
            return None
        try:
            fg = env.foreground() or {}
        except Exception:
            return "FOREGROUND_UNKNOWN"
        title, exe = str(fg.get("title") or ""), str(fg.get("exe") or "")
        if not title and not exe:
            return "FOREGROUND_UNKNOWN"
        try:
            if m.get("not_title_regex") and re.search(str(m["not_title_regex"]), title,
                                                      re.I):
                return "FOREGROUND_NOT_TARGET"
            if m.get("title_regex") and not re.search(str(m["title_regex"]), title, re.I):
                return "FOREGROUND_NOT_TARGET"
            if m.get("exe_regex") and not re.search(str(m["exe_regex"]), exe, re.I):
                return "FOREGROUND_NOT_TARGET"
        except re.error:
            return "FOREGROUND_REGEX_ERROR"
        return None

    # ---------------- 失败计数 / 升级 ----------------
    def max_tier(self) -> str:
        """客户侧权限档位上限（config.ladder.max_tier；未知/损坏回落最保守的 L0）。"""
        t = str(self.conf.get("max_tier") or "L2").upper()
        return t if t in ("L0", "L1", "L2", "L3") else "L0"

    def tier_allows(self, tier: str) -> bool:
        order = ["L0", "L1", "L2", "L3"]
        if tier not in order:
            return False
        return order.index(tier) <= order.index(self.max_tier())

    def note_fail(self, why: str | None = None) -> None:
        self.consec_fail += 1
        if why:
            self.audit(tier="L1", ok=False, err=str(why)[:200])

    def note_ok(self) -> None:
        self.consec_fail = 0

    def _routing(self):
        """懒加载多通道路由；模块缺失时返回 None（退化到旧单通道判定）。"""
        if self._router is None:
            try:
                from . import routing as _rt
                self._router = _rt.Router(self.cfg)
            except Exception:
                self._router = False
        return self._router or None

    def want_l2(self) -> bool:
        l2 = self.conf.get("l2") or {}
        if not l2:
            return False
        if not self.tier_allows("L2"):
            return False          # 档位上限低于 L2：不升级、不扣配额
        need = int(l2.get("escalate_after_consecutive_failures", 2) or 2)
        if self.consec_fail < need:
            return False
        # 先看路由通道再扣配额：三通道全无 key 时扣配额等于凭空烧掉升级机会
        rt = self._routing()
        ready = bool(rt and rt.status().get("ready"))
        if not ready:
            if not self._l2_notready_audited:
                self._l2_notready_audited = True
                self.audit(tier="L2", err="L2_NOT_READY:NO_LLM_CHANNEL", phase="ready")
            return False
        if not self.quota.take():
            self.audit(tier="L2", ok=False, err="quota_exhausted")
            return False
        return True

    def l2_cfg(self) -> dict | None:
        """兼容旧 _ModelClient 接线：优先显式 ladder.l2 块；无则取第一条已配置路由通道。"""
        l2 = self.conf.get("l2") or {}
        if l2 and l2.get("model"):
            return {
                "provider": "openai",                       # 硅基流动兼容 OpenAI 协议
                "base_url": str(l2.get("base_url") or "https://api.siliconflow.cn/v1"),
                "model": str(l2.get("model")),
                "vision_model": "",
                "api_key_env": str(l2.get("api_key_env") or "SILICONFLOW_API_KEY"),
                "timeout_s": float(l2.get("timeout_sec", 60)),
                "temperature": 0.1,
            }
        rt = self._routing()
        if rt is not None:
            for c in rt.status().get("channels") or []:
                if c.get("configured"):
                    return {
                        "provider": "openai",
                        "base_url": c["base_url"],
                        "model": c["model"],
                        "vision_model": c.get("vision_model") or "",
                        "api_key_env": c["api_key_env"],
                        "timeout_s": float(self.conf.get("l2", {}).get("timeout_sec", 60)),
                        "temperature": 0.1,
                    }
        return None

    # ---------------- L2 就绪 / L3 交接 ----------------
    def l2_ready(self) -> dict:
        """L2 是否「三通道至少一条配了 key + 有配额」。

        判定口径：路由表里任一通道 configured=true（有 key）即 ready；
        三通道均缺 key 时 ready=false 并在 reason 写明原因。
        """
        l2 = self.conf.get("l2") or {}
        rt = self._routing()
        rstat = rt.status() if rt else {"ready": False, "reason": None, "channels": []}
        chans = rstat.get("channels") or []
        first = next((c for c in chans if c.get("configured")), None)
        has_key = bool(rstat.get("ready"))
        key_env = str((first or {}).get("api_key_env") or l2.get("api_key_env") or "")
        return {"configured": has_key,
                "provider": str((first or {}).get("provider") or l2.get("provider") or ""),
                "model": str((first or {}).get("model") or l2.get("model") or ""),
                "key_env": key_env,
                "has_key": has_key,
                "daily_cap": int(l2.get("daily_cap", 0) or 0),
                "quota_left": self.quota.left(),
                "ready": bool(has_key and self.quota.left() > 0),
                "reason": rstat.get("reason"),
                "channels": chans}

    def l2_probe(self, force: bool = False, ttl_s: int = 300) -> dict:
        """L2 深度就绪判定：/v1/models 能通 + 至少一个模型 chat 成功。

        TokenHub 单 key 统管后，光看 key 存在不算就绪，必须真打一次接口。
        结果带 TTL 缓存，避免控制台每次刷新都花钱。
        """
        rt = self._routing()
        if not rt:
            return {"ready": False, "reason": "llm_routing 未配置"}
        probe = rt.probe_ready(force=force, ttl_s=ttl_s)
        fast = self.l2_ready()
        return {"ready": bool(probe.get("ready") and self.quota.left() > 0),
                "probe": probe,
                "configured": fast.get("configured"),
                "quota_left": self.quota.left(),
                "provider": fast.get("provider"),
                "model": probe.get("chat_model") or fast.get("model"),
                "channels": fast.get("channels"),
                "reason": None if probe.get("ready") else (
                    probe.get("models_err") or probe.get("chat_err")
                    or "探测未通过")}

    def l3_cfg(self) -> dict:
        l3 = self.conf.get("l3") or {}
        return {"enabled": bool(l3.get("enabled", True)),
                "l1_fail_threshold": int(l3.get("l1_fail_threshold", 3) or 3),
                "max_reports_per_task": int(l3.get("max_reports_per_task", 1) or 1)}

    def want_l3(self) -> bool:
        """L1 连续失败到阈值，且 L2 这条自动升级通道也用不上（无 key / 配额 0）→ 交人。"""
        c = self.l3_cfg()
        if not self.enabled or not c["enabled"]:
            return False
        if self.l3_reported >= c["max_reports_per_task"]:
            return False
        if self.consec_fail < c["l1_fail_threshold"]:
            return False
        ready = self.l2_ready()
        return (not ready["has_key"]) or ready["quota_left"] <= 0

    def l3_report(self, goal: str = "", reason: str = "L1_FAIL_AND_L2_UNAVAILABLE") -> dict:
        """结构化交接：只读已有审计与计数，不调模型、不发动作（fail-closed）。"""
        st = self.stats()
        r2 = self.l2_ready()
        why = []
        if not r2["has_key"]:
            why.append(f"L2 缺环境变量 {r2['key_env']}")
        if r2["quota_left"] <= 0:
            why.append("L2 日配额已用尽")
        rep = {"goal": goal,
               "reason": reason,
               "consec_fail": self.consec_fail,
               "task_id": self.task_id or "",
               "l2": r2,
               "why_no_l2": "；".join(why) or "L2 调用本身连续失败",
               "l0": {"rules": len(self.rules),
                      "l0_ok": st.get("l0_ok"),
                      "check_fail": st.get("check_fail"),
                      "not_applicable": st.get("not_applicable"),
                      "failed_rules": dict(list((st.get("failed_rules") or {}).items())[:5])},
               "l1_rules_dir": str(self.conf.get("l1_rules_dir") or ""),
               "advice": ("拆小目标重新下发 / 手动完成这一次 / 换 L1 模型 / 补 L2 key 后重试；"
                          "本任务不会再有任何自动动作。"),
               "auto_actions_left": 0}
        self.l3_reported += 1
        self.audit(tier="L3", ok=False, err="L3_NEEDS_HUMAN", phase="handoff")
        if self.trace is not None:
            self.trace.event("ladder.l3_handoff", consec_fail=self.consec_fail)
        return rep

    def status(self) -> dict:
        """一层一张卡：给 `dp ladder status` 用，不产生副作用。"""
        l1 = self.conf.get("l1") or {}
        return {"enabled": self.enabled,
                "task_id": self.task_id or "",
                "l0": {"rules_dir": str(self.rules_dir), "rules": len(self.rules),
                       "model_guard": self.model_guard},
                "l1": {"provider": l1.get("provider"),
                       "model": l1.get("model"),
                       "rules_dir": str(self.conf.get("l1_rules_dir") or "")},
                "l2": self.l2_ready(),
                "l3": {**self.l3_cfg(), "reported": self.l3_reported},
                "audit": str(self.audit_path),
                "consec_fail": self.consec_fail,
                "stats": self.stats()}

    # ---------------- 模型名护栏 ----------------
    def _check_models(self) -> dict:
        """调用前校验模型名：黑名单直接拦，L1 不在白名单也拦（只记警告不外抛）。"""
        llm = self.cfg.get("llm") or {}
        model = str(llm.get("model") or "")
        res = {"model": model, "blocked": False, "reason": None}
        low = model.lower()
        for bad in BLOCKED_MODELS:
            if bad in low:
                res.update(blocked=True, reason=f"BLOCKED_MODEL:{bad}")
                return res
        if model and not any(model.startswith(a) or a in low for a in ALLOWED_L1) \
                and llm.get("provider") == "zhipu":
            res["reason"] = f"NOT_IN_WHITELIST:{model}"
        return res

    # ---------------- 审计 ----------------
    def audit(self, tier: str, provider: str | None = None, model: str | None = None,
              latency_ms: float = 0.0, ok: bool = True, err: str | None = None,
              rule_hit: str | None = None, step: int | None = None,
              checks: list | None = None, phase: str | None = None) -> None:
        # 口径：err 非空一律 ok=False，杜绝「ok=True 且 err=NOT_APPLICABLE/CHECK_FAIL」
        # 这种自相矛盾行；「不适用」用 applicable=False 表达，不借 ok=True。
        applicable = None
        if err:
            ok = False
            if str(err) == "NOT_APPLICABLE":
                applicable = False
        row = {
            "ts": now_iso(),
            "task_id": self.task_id or "",
            "step": step,
            "phase": phase,
            "tier": tier,
            "provider": provider,
            "model": model,
            "latency_ms": round(float(latency_ms), 1),
            "tokens": None,
            "ok": bool(ok),
            "err": err,
            "applicable": applicable,
            "consecutive_fail": self.consec_fail,
            "escalated": tier == "L2",
            "quota_left": self.quota.left(),
            "rule_hit": rule_hit,
        }
        if checks:
            row["checks"] = checks
            row["via"] = sorted({str(c.get("via")) for c in checks
                                 if isinstance(c, dict) and c.get("via")})
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            pass
        return None

    def stats(self) -> dict:
        """统计：口径与 l0.stats 统一（分子只算真跑通且验过的 L0），外挂配额与规则数。"""
        try:
            from . import l0 as _l0
            st = _l0.stats(self.audit_path, self.rules_dir)
        except Exception:
            st = {"audit_lines": 0, "l0_steps": 0, "l0": 0, "l0_ok": 0,
                  "not_applicable": 0, "check_fail": 0, "exec_fail": 0,
                  "plan_rows": 0, "other": 0, "l0_ratio": None,
                  "l0_ratio_loose": None, "rules": 0, "top_rules": [],
                  "failed_rules": {}}
        st.update({"quota_left": self.quota.left(), "quota_used": self.quota.used(),
                   "consec_fail": self.consec_fail,
                   "rules": len(self.rules) or st.get("rules", 0)})
        return st

