# -*- coding: utf-8 -*-
"""剧本运行状态机 + 断点持久化（无人值守可靠性，routine 线独占）。

职责：
  * 每个 run 一份状态文件 ``logs/state/<run_id>.json``：剧本 id、当前步、状态指纹、
    已完成步的结论、失败码与断点；
  * 由 UIA 快照（窗口标题 + 控件名/aid/类型集合）算「状态指纹」，步骤可声明
    ``expect_state``，步后核对，不符就当步失败；
  * 失败落断点，``--resume`` / ``resume-last`` 从断点下一步接着跑，不从头再来。

线十二（接续与看门狗）增补：
  * ``idem_key`` 幂等键：同一剧本同一计划只跑一遍；已有 done 同键 run 不再重复执行；
  * ``plan_hash`` 计划指纹：剧本在中断后被改过，续跑时拒绝重放（PLAN_DRIFT）；
  * ``attempts / max_attempts``：最大重试与放弃条件，用尽转 ``abandoned``，不再自动接手；
  * ``recoveries``：跨重启恢复次数；``events``：续跑/恢复/放弃事件流水（只读复盘）。

纯标准库，不碰桌面、不出网；快照节点由调用方注入，离线可测。
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from .util import ROOT, now_iso, safe_name

STATE_DIR = ROOT / "logs" / "state"

RUNNING = "running"
FAILED = "failed"
DONE = "done"
PAUSED = "paused"
ABORTED = "aborted_by_user"
ABANDONED = "abandoned"

_VALID_STATUS = {RUNNING, FAILED, DONE, PAUSED, ABORTED, ABANDONED}

#: 默认最大执行尝试次数（1 次首跑 + 2 次续跑）；用尽即放弃，不无限重试
DEFAULT_MAX_ATTEMPTS = 3


# ---------------------------------------------------------------- 指纹
def snapshot_nodes(hwnd: int, depth: int = 30) -> list[dict]:
    """取 UIA 节点快照。优先线 4 的 ``uistate.snapshot_nodes``；未落地时薄封装退回
    uia_bridge 的 snapshot，不在本模块另造结构指纹/diff 实现。
    """
    try:
        from . import uistate  # 线 4 模块，并行开发中
        return list(uistate.snapshot_nodes(hwnd, depth=depth) or [])
    except Exception:
        pass
    try:
        from . import uia_bridge
        r = uia_bridge.uia(f"snapshot --hwnd {int(hwnd)} --depth {depth} --max 200",
                           timeout=10)
        if r.get("ok"):
            return list((r.get("data") or {}).get("nodes") or [])
    except Exception:
        pass
    return []


def snapshot_fingerprint(title: str, nodes: list[dict]) -> dict:
    """把一张 UIA 快照压成可比对的指纹：标题 + 控件名/aid/类型排序集合 + 短哈希。

    nodes 元素形如 {"aid":..., "name":..., "type":..., "rect":...}；
    拿不到快照时调用方传空列表，指纹只反映标题。
    """
    nodes = nodes or []
    names = sorted({str(n.get("name") or "").strip()
                    for n in nodes if str(n.get("name") or "").strip()})
    aids = sorted({str(n.get("aid") or "").strip()
                   for n in nodes if str(n.get("aid") or "").strip()})
    types = sorted({str(n.get("type") or n.get("control_type") or "").strip()
                    for n in nodes if str(n.get("type") or n.get("control_type") or "").strip()})
    payload = {"title": str(title or "").strip(), "names": names,
               "aids": aids, "types": types}
    h = hashlib.sha1(json.dumps(payload, ensure_ascii=False,
                                sort_keys=True).encode("utf-8")).hexdigest()[:12]
    return {**payload, "hash": h}


def fp_match(expected: dict | None, actual: dict | None) -> tuple[bool, str]:
    """核对实际指纹是否满足步骤声明的 expect_state。

    expected 支持：
      * title_contains: 标题包含串（大小写不敏感）
      * names_any:      控件名命中任一个即可
      * names_all:      控件名必须全部在场
      * aids_any:       aid 命中任一个即可
    空声明视为通过。返回 (是否通过, 原因)。
    """
    if not expected:
        return True, "no_expect"
    actual = actual or {}
    title = str(actual.get("title") or "").lower()

    v = expected.get("title_contains")
    if v and str(v).lower() not in title:
        return False, f"标题不含 {v!r}"

    names = [str(n).lower() for n in (actual.get("names") or [])]
    any_want = [str(x).lower() for x in (expected.get("names_any") or [])]
    if any_want and not any(any(w in n for n in names) for w in any_want):
        return False, f"names_any 未命中 {expected.get('names_any')}"
    for vv in expected.get("names_all") or []:
        if not any(str(vv).lower() in n for n in names):
            return False, f"names_all 缺 {vv!r}"

    aids = {str(a) for a in (actual.get("aids") or [])}
    any_aid = [str(x) for x in (expected.get("aids_any") or [])]
    if any_aid and not any(a in aids for a in any_aid):
        return False, f"aids_any 未命中 {expected.get('aids_any')}"
    return True, "ok"


def plan_hash_of(routine_id: str, steps: list[dict]) -> str:
    """计划指纹：剧本 id + 规范化后的步骤序列。中断后剧本被改过，哈希就对不上。"""
    canon = json.dumps(
        {"r": str(routine_id or ""),
         "s": [{"op": s.get("op"), "name": s.get("name"),
                "target": s.get("target") or s.get("name"),
                "wait": s.get("wait"), "expect": s.get("expect_state")}
               for s in (steps or [])]},
        ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(canon.encode("utf-8")).hexdigest()[:16]


def idem_key_of(routine_id: str, plan_hash: str) -> str:
    """幂等键：同一剧本同一计划内容只对应一个可续跑单元。"""
    h = hashlib.sha1(f"{routine_id}|{plan_hash}".encode("utf-8")).hexdigest()[:12]
    return f"{safe_name(routine_id or 'routine', 24)}-{h}"


# ---------------------------------------------------------------- 运行状态
class RunState:
    """一次 routine 运行的持久化状态。"""

    def __init__(self, run_id: str, routine_id: str = "", title: str = ""):
        self.run_id = run_id
        self.routine_id = routine_id
        self.title = title
        self.status = RUNNING
        self.step = 0                      # 下一步应执行的 1-based 步号
        self.fingerprint: dict | None = None
        self.steps_done: list[dict] = []
        self.fail: dict | None = None
        self.aborted = False               # 是否被用户急停（字段名统一 aborted）
        self.segment: str | None = None    # 当前/失败所在的 segment（分段剧本用）
        self.started_ts = now_iso()
        self.updated_ts = now_iso()
        # 线十二增补（旧文件缺省兜底）
        self.idem_key = ""
        self.plan_hash = ""
        self.attempts = 1
        self.max_attempts = DEFAULT_MAX_ATTEMPTS
        self.recoveries = 0
        self.events: list[dict] = []

    @property
    def path(self) -> Path:
        return STATE_DIR / f"{safe_name(self.run_id, 60)}.json"

    # -- 序列化 --
    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "routine_id": self.routine_id,
            "title": self.title,
            "status": self.status,
            "step": self.step,
            "fingerprint": self.fingerprint,
            "steps_done": self.steps_done,
            "fail": self.fail,
            "aborted": self.aborted,
            "segment": self.segment,
            "started_ts": self.started_ts,
            "updated_ts": self.updated_ts,
            "idem_key": self.idem_key,
            "plan_hash": self.plan_hash,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "recoveries": self.recoveries,
            "events": self.events,
        }

    def save(self) -> Path:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.updated_ts = now_iso()
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(self.path)
        return self.path

    @classmethod
    def from_dict(cls, d: dict) -> "RunState":
        st = cls(str(d.get("run_id") or ""), str(d.get("routine_id") or ""),
                 str(d.get("title") or ""))
        st.status = d.get("status") if d.get("status") in _VALID_STATUS else RUNNING
        st.step = int(d.get("step") or 0)
        st.fingerprint = d.get("fingerprint")
        st.steps_done = list(d.get("steps_done") or [])
        st.fail = d.get("fail")
        st.aborted = bool(d.get("aborted"))
        st.segment = d.get("segment")
        st.started_ts = d.get("started_ts") or now_iso()
        st.updated_ts = d.get("updated_ts") or now_iso()
        st.idem_key = str(d.get("idem_key") or "")
        st.plan_hash = str(d.get("plan_hash") or "")
        st.attempts = max(1, int(d.get("attempts") or 1))
        st.max_attempts = max(1, int(d.get("max_attempts") or DEFAULT_MAX_ATTEMPTS))
        st.recoveries = int(d.get("recoveries") or 0)
        st.events = list(d.get("events") or [])
        return st

    @classmethod
    def load(cls, run_id: str) -> "RunState | None":
        p = STATE_DIR / f"{safe_name(run_id, 60)}.json"
        if not p.exists():
            return None
        try:
            return cls.from_dict(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            return None

    @classmethod
    def exists(cls, run_id: str) -> bool:
        return (STATE_DIR / f"{safe_name(run_id, 60)}.json").exists()

    # -- 线十二：事件 / 重试 / 放弃 --
    def record_event(self, ev: str, **detail) -> None:
        """记一条续跑/恢复/放弃事件（只追加，便于离线复盘）。"""
        rec = {"ts": now_iso(), "ev": ev}
        rec.update({k: v for k, v in detail.items() if v is not None})
        self.events.append(rec)
        if len(self.events) > 50:
            self.events = self.events[-50:]

    def register_attempt(self) -> int:
        """登记一次执行尝试；用尽 max_attempts 即转 abandoned。返回当前 attempts。"""
        self.attempts = int(self.attempts or 1) + 1
        self.record_event("attempt", attempts=self.attempts)
        if self.attempts >= self.max_attempts:
            self.mark_abandoned("ATTEMPTS_EXHAUSTED",
                                f"已达最大尝试次数 {self.max_attempts}", self.step)
        else:
            self.save()
        return self.attempts

    def note_recovery(self, how: str) -> None:
        """记一次跨进程/跨重启恢复；recoveries +1 并落盘。"""
        self.recoveries = int(self.recoveries or 0) + 1
        self.record_event("recover", how=how)
        self.save()

    def mark_abandoned(self, code: str, msg: str, step_i: int) -> None:
        """重试用尽：放弃，不再自动接手；留失败码与断点。"""
        self.status = ABANDONED
        self.step = step_i
        self.fail = {"code": code, "msg": msg, "at": now_iso(), "step": step_i}
        self.record_event("abandon", code=code, msg=msg)
        self.save()

    def plan_drift(self, current_hash: str) -> tuple[bool, str]:
        """续跑前核对计划指纹：剧本被改过就拒绝重放。

        老 run 没有 plan_hash 时不拦（向后兼容），只记事件。
        """
        if not self.plan_hash:
            self.record_event("plan_hash_missing", current=current_hash)
            self.save()
            return False, "legacy-no-hash"
        if self.plan_hash != str(current_hash or ""):
            return True, f"plan_hash 不一致: {self.plan_hash} != {current_hash}"
        return False, "ok"

    # -- 状态变更 --
    def record_step(self, i: int, op: str, name: str = "", ok: bool = True,
                    ms: float = 0, conclusion: str = "", error: dict | None = None,
                    fingerprint: dict | None = None, segment: str | None = None) -> None:
        rec = {"i": i, "op": op, "name": name, "ok": bool(ok),
               "ms": round(float(ms), 1), "conclusion": conclusion or "",
               "error": error, "fingerprint": fingerprint, "ts": now_iso()}
        if segment is not None:
            rec["segment"] = segment
        self.steps_done = [x for x in self.steps_done if int(x.get("i") or 0) != i]
        self.steps_done.append(rec)
        self.steps_done.sort(key=lambda x: int(x.get("i") or 0))
        self.step = i + 1
        self.fingerprint = fingerprint or self.fingerprint
        if segment is not None:
            self.segment = segment
        self.save()

    def mark_failed(self, code: str, msg: str, step_i: int,
                    segment: str | None = None) -> None:
        self.status = FAILED
        self.step = step_i                  # 断点：续跑从这一步重来
        self.fail = {"code": code, "msg": msg, "at": now_iso(), "step": step_i}
        if segment is not None:
            self.fail["segment"] = segment
            self.segment = segment
        self.record_event("fail", code=code, msg=msg)
        self.save()

    def mark_aborted(self, step_i: int, by: str | None = None,
                     at: str | None = None) -> None:
        """用户急停中断：区别于流程失败，标记 aborted_by_user，不自动续跑。"""
        self.status = ABORTED
        self.aborted = True
        self.step = step_i
        self.fail = {"code": "ABORTED_BY_USER", "msg": "已按你的要求停下",
                     "at": at or now_iso(), "step": step_i, "by": by}
        self.record_event("abort", by=by)
        self.save()

    def mark_done(self) -> None:
        self.status = DONE
        self.fail = None
        self.record_event("done")
        self.save()

    # -- 检索 --
    @classmethod
    def list_runs(cls) -> list[dict]:
        if not STATE_DIR.exists():
            return []
        out = []
        for p in sorted(STATE_DIR.glob("*.json")):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                out.append({"run_id": d.get("run_id"), "routine_id": d.get("routine_id"),
                            "title": d.get("title"), "status": d.get("status"),
                            "step": d.get("step"), "fail": d.get("fail"),
                            "idem_key": d.get("idem_key"),
                            "attempts": d.get("attempts"),
                            "recoveries": d.get("recoveries"),
                            "updated_ts": d.get("updated_ts"), "file": str(p)})
            except Exception:
                continue
        out.sort(key=lambda x: str(x.get("updated_ts") or ""), reverse=True)
        return out

    @classmethod
    def latest(cls, statuses: tuple[str, ...] = (RUNNING, FAILED)) -> "RunState | None":
        """取最近一次处于指定状态的 run；默认找可续跑的 running/failed。"""
        for d in cls.list_runs():
            if d.get("status") in statuses:
                return cls.load(str(d["run_id"]))
        return None

    @classmethod
    def pending_runs(cls) -> list["RunState"]:
        """可自动续跑的 run：running/failed、非用户急停、未用尽尝试次数。

        跨重启/跨进程恢复入口：看门狗与 boot 自检从这里取待续跑单元。
        """
        out: list[RunState] = []
        for d in cls.list_runs():
            if d.get("status") not in (RUNNING, FAILED):
                continue
            st = cls.load(str(d["run_id"]))
            if not st or st.aborted or st.status == ABANDONED:
                continue
            if int(st.attempts or 1) >= int(st.max_attempts or DEFAULT_MAX_ATTEMPTS):
                continue
            out.append(st)
        return out

    @classmethod
    def find_by_idem_key(cls, key: str) -> "RunState | None":
        """按幂等键找已有 run（重复入队/重复起跑去重）。"""
        if not key:
            return None
        for d in cls.list_runs():
            if d.get("idem_key") == key:
                return cls.load(str(d["run_id"]))
        return None


def new_run_id(routine_id: str) -> str:
    """生成带时间戳的 run id：<routine>-YYYYmmdd-HHMMSS。"""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return f"{safe_name(routine_id or 'routine', 30)}-{stamp}"


# -- 模块级便捷函数（供 boot / resume_watch / 看门狗跨模块调用） --
def pending_runs() -> list["RunState"]:
    return RunState.pending_runs()


def find_by_idem_key(key: str) -> "RunState | None":
    return RunState.find_by_idem_key(key)
