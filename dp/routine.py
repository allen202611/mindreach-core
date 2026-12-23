"""固定流程（剧本）引擎 —— 让巧手能重复跑确定的点按流程。

设计口径（为什么不把 click 塞进 L0 规则库）：
  * L0 是"一句话 -> 一行命令"的通用通道，坐标/控件都得靠猜，一放就不可控；
  * 固定流程是"预先写明步骤、只按控件名点、不猜坐标"，可审计、可重放、可回退。
所以这里只提供受限动词：focus / wait_elem / click / click_until / wait_gone /
sleep / key / window / expect / shot / type / handoff。全部通过 UIA 语义定位（uia_bridge.resolve），拒绝裸坐标。

分段（跨软件长链）：
  * 每步可写 "segment": "<段名>"，同段步骤必须连着；段尾那一步必须带 expect_state（段尾验收点）；
  * 段间传数据只走 handoff（文件 logs/handoff/ 或剪贴板），不用拖拽、不用坐标；
  * --from-segment 从那一段开头起跑，--only-segment 只跑这一段；失败只重跑失败那段（rerun-segment）。

安全：
  * 默认 dry-run，只报计划不动手；--live 才真点；
  * 剧本必须声明 window 匹配规则，找不到窗口直接失败，绝不盲点；
  * 每步写审计 logs/routine.jsonl（含失败原因），可复盘；
  * 同时只允许一个发现流程在跑（文件锁 logs/routine.lock）。

无人值守加固（本线）：
  * 状态机：步后按 expect_state 核对"窗口标题 + 关键控件集合"指纹，不符重试一次；
  * 断点续跑：logs/state/<run_id>.json 逐步落盘，失败写断点，--resume / resume-last 接着跑；
  * 证据链：logs/routine-evidence/<run_id>/step-XX.json（+可选 png），replay 只读回放；
  * 自愈：能识别的关闭类弹窗点掉；认不出/带授权语义 → 停手留证，不弹窗不阻塞；
  * 空闲守卫：开跑前与每步前检查用户是否在操作，活跃则等待，超时返回 USER_BUSY，一个动作不发。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import os
import time
from pathlib import Path

from .util import envelope, load_config, now_iso
from . import i18n
from . import runstate
from .runstate import RunState, fp_match, new_run_id, plan_hash_of, idem_key_of
from . import evidence, selfheal
from . import estop
from . import workspace

ROOT = Path(__file__).resolve().parent.parent
RDIR = ROOT / "routines"
LOGS = ROOT / "logs"
AUDIT = LOGS / "routine.jsonl"
LOCK = LOGS / "routine.lock"
LOCK_STALE_S = 1800

OK_OPS = {"focus", "wait_elem", "click", "click_until", "wait_gone", "sleep",
          "key", "window", "expect", "shot", "type", "handoff", "visual"}

# 段间交接只走文件或剪贴板：给出的文件路径必须落在 logs/handoff/ 里
HANDOFF_DIR = LOGS / "handoff"
HANDOFF_PREFIX = ("logs/handoff/", "logs\\handoff\\")

# 空闲守卫默认值（config.routine 可覆盖）
BUSY_IDLE_S = 3.0      # 距上次键鼠输入小于该秒数算"用户活跃"
BUSY_WAIT_S = 20.0     # 活跃时最多等多久，超时返回 USER_BUSY


# ------------------------------------------------------------------ 空闲守卫
class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.wintypes.UINT), ("dwTime", ctypes.wintypes.DWORD)]


def _idle_seconds() -> float | None:
    """距离上一次键鼠输入的秒数；读不到返回 None（按不活跃处理，不阻断）。"""
    try:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        tick = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
        return round(((tick - int(lii.dwTime)) & 0xFFFFFFFF) / 1000.0, 1)
    except Exception:
        return None


def _user_busy(cfg: dict) -> bool:
    """用户正在操作就等待；超时仍活跃返回 True（调用方必须停手，不发动作）。"""
    rcfg = cfg.get("routine") or {}
    threshold = float(rcfg.get("busy_idle_s", BUSY_IDLE_S))
    wait_s = float(rcfg.get("busy_wait_s", BUSY_WAIT_S))
    deadline = time.time() + wait_s
    while True:
        idle = _idle_seconds()
        if idle is None or idle >= threshold:
            return False
        if time.time() >= deadline:
            return True
        time.sleep(1.0)


# ------------------------------------------------------------------ 工具
def _load(rid: str) -> dict:
    p = RDIR / f"{rid}.json"
    if not p.exists():
        raise FileNotFoundError(f"没有这个剧本：{p}")
    return json.loads(p.read_text(encoding="utf-8-sig"))


def _routines() -> list[dict]:
    if not RDIR.exists():
        return []
    out = []
    for p in sorted(RDIR.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8-sig"))
            out.append({"id": d.get("id") or p.stem,
                        "title": d.get("title") or "",
                        "steps": len(d.get("steps") or []),
                        "desc": d.get("desc") or ""})
        except Exception as e:
            out.append({"id": p.stem, "error": f"{type(e).__name__}: {e}"})
    return out


def _audit(rec: dict) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    rec = {"ts": now_iso(), **rec}
    with AUDIT.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _estop_state() -> dict:
    """读急停标志；读不到按未踩停处理（急停不能反过来阻断正常流程）。"""
    try:
        return estop.tripped().get("data") or {}
    except Exception:
        return {"tripped": False}


def _lock(take: bool = True) -> bool:
    LOGS.mkdir(parents=True, exist_ok=True)
    if take:
        if LOCK.exists():
            try:
                age = time.time() - LOCK.stat().st_mtime
            except OSError:
                age = 0
            if age < LOCK_STALE_S:
                return False
        LOCK.write_text(f"{os.getpid()}\n{now_iso()}\n", encoding="utf-8")
        return True
    try:
        LOCK.unlink()
    except OSError:
        pass
    return True


# 工作区配置读不懂 / 缺失 / 枚举不到时的保守退化码：见到即停手，不放行
_WS_UNKNOWN = {workspace.UNKNOWN, workspace.CONFIG_INVALID,
               workspace.EMPTY, workspace.BAD_RECT}


def _bind(c, spec: dict, cfg: dict, overlap_min: float | None = None) -> dict:
    """按剧本规则绑目标窗口，两道闸：屏幕过滤（配置化） + 绑定唯一性。

    返回统一结果 dict：
      {"ok": bool, "code", "msg", "window", "strategy", "screen", "candidates"}
    - 屏幕闸：哪块屏是工作区 / 哪块是保护区，一律来自 ``workspace`` 配置，
      代码不按 x 正负、左右位置或 primary 标志猜。窗口落在工作区才接受；
      落在保护区或工作区外拒绝，码 `WINDOW_OFF_ALLOWED_SCREEN`。
    - 配置不确定（缺失 / 读不懂 / 枚举不到显示器）时，单独回退化码
      （`WORKSPACE_UNKNOWN` / `CONFIG_INVALID` / `WORKSPACE_EMPTY`），不绑任何窗口。
    - 唯一性：候选按 标题精确 > 标题包含 > exe 排序；同优先级并列报
      `AMBIGUOUS_TARGET`，列出候选 hwnd/标题/矩形/分区，dry-run 也暴露。
    """
    title = (spec.get("title_contains") or "").lower()
    alts = [str(a).lower() for a in (spec.get("title_contains_alts") or []) if a]
    exe = (spec.get("exe_contains") or "").lower()
    skipt = [s.lower() for s in (spec.get("title_not_contains") or [])]
    # 候选标题串：主名 + alts 为 OR，任一子串命中即通过；字段缺失保持老剧本行为。
    title_cands = ([title] if title else []) + alts
    if overlap_min is None:
        overlap_min = float(spec.get("screen_overlap_min", 0.5))

    # 先解析一次工作区配置；未显式配置 / 读不懂 / 枚举不到，一律当不确定停手，
    # 不按默认主屏副屏或坐标猜哪块屏能用。
    res = workspace.resolved(cfg)
    unknown_code = res["code"] if res["code"] != "OK" else workspace.UNKNOWN
    if res["code"] != "OK" or res.get("source") != "config":
        _audit({"routine": "bind", "spec": spec, "code": unknown_code,
                "reason": res.get("reason") or "工作区未在配置里显式声明",
                "candidates": 0})
        return {"ok": False, "code": unknown_code,
                "msg": i18n.t("err.WORKSPACE_UNKNOWN",
                              default="我还不清楚哪块屏可以用，请先在设置里确认屏幕分区"),
                "human": i18n.t("err.WORKSPACE_UNKNOWN",
                                 default="我还不清楚哪块屏可以用，请先在设置里确认屏幕分区"),
                "candidates": []}

    candidates: list[dict] = []
    for w in c.window_list():
        t = (w.get("title") or "").lower()
        e = (w.get("exe") or "").lower()
        # 否决层优先：命中 title_not_contains 直接不绑，优先级高于 alts 命中。
        if any(s in t for s in skipt):
            continue
        if exe and exe not in e:
            continue
        if title_cands:
            matched = [c for c in title_cands if c in t]
            if not matched:
                continue
        else:
            matched = []
        rect = w.get("rect")
        ws = workspace.is_workspace_rect(cfg, rect, min_overlap=overlap_min,
                                         rect_format="wh")
        if ws["code"] in _WS_UNKNOWN:
            _audit({"routine": "bind", "spec": spec, "code": ws["code"],
                    "reason": ws.get("reason"), "candidates": len(candidates)})
            return {"ok": False, "code": ws["code"],
                    "msg": i18n.t("err.WORKSPACE_UNKNOWN",
                                  default="我还不清楚哪块屏可以用，请先在设置里确认屏幕分区"),
                    "human": i18n.t("err.WORKSPACE_UNKNOWN",
                                     default="我还不清楚哪块屏可以用，请先在设置里确认屏幕分区"),
                    "candidates": []}
        prot = workspace.is_protected_rect(cfg, rect, rect_format="wh")
        rank = 0 if (matched and t in title_cands) else (1 if matched else 2)
        candidates.append({"w": w, "rank": rank, "inside": bool(ws.get("inside")),
                           "protected": bool(prot.get("inside")), "code": ws["code"]})

    accepted = [x for x in candidates if x["inside"]]
    rejected = [x for x in candidates if not x["inside"]]

    def _brief(x: dict) -> dict:
        return {"hwnd": x["w"].get("hwnd"), "title": x["w"].get("title"),
                "rect": x["w"].get("rect"), "protected": x["protected"],
                "code": x["code"]}

    _audit({"routine": "bind", "spec": spec, "candidates": len(candidates),
            "accepted": len(accepted), "rejected": len(rejected),
            "accepted_list": [_brief(x) for x in accepted]})

    if not accepted:
        if rejected:
            return {"ok": False, "code": "WINDOW_OFF_ALLOWED_SCREEN",
                    "msg": "目标窗口不在允许的屏幕上（工作区），我先不动手",
                    "human": "目标窗口不在允许的屏幕上（工作区），我先不动手",
                    "candidates": [_brief(x) for x in rejected]}
        tried = [c for c in title_cands if c]
        tried_str = ("、".join(f"「{x}」" for x in tried)
                     if tried else "（无标题规则，仅按 exe）")
        exe_str = f"，exe 含「{exe}」" if exe else ""
        return {"ok": False, "code": "WINDOW_NOT_FOUND",
                "msg": i18n.t("err.WINDOW_NOT_FOUND", tried=tried_str, exe=exe_str, spec=spec),
                "human": i18n.t("err.WINDOW_NOT_FOUND",
                                default=f"没找到窗口：试过标题串 {tried_str}{exe_str}",
                                tried=tried_str, exe=exe_str),
                "candidates": []}

    accepted.sort(key=lambda x: x["rank"])
    top_rank = accepted[0]["rank"]
    ties = [x for x in accepted if x["rank"] == top_rank]
    if len(ties) > 1:
        return {"ok": False, "code": "AMBIGUOUS_TARGET",
                "msg": i18n.t("err.AMBIGUOUS_TARGET"),
                "human": i18n.t("err.AMBIGUOUS_TARGET",
                                default="这里有几个一样的窗口，我不敢自己挑，叫家人看一下"),
                "candidates": [_brief(x) for x in ties]}

    hit = ties[0]
    strategy = {0: "title_exact", 1: "title_contains", 2: "exe_only"}[hit["rank"]]
    return {"ok": True, "window": hit["w"], "strategy": strategy,
            "screen": {"protected": hit["protected"], "code": hit["code"]},
            "candidates": []}


def _ensure_onscreen(c, hwnd: int, cfg: dict) -> dict:
    """把目标窗口归位到工作区。

    落点 / 是否允许移动 / 最大化全部由 ``workspace`` 配置判定：保护区拒绝移动，
    已在工作区不动，越界才挪进工作区；routine 侧不再按 primary 标志或坐标猜屏。
    窗口矩形口径为 ``[x, y, w, h]``（wh）。
    """
    try:
        return workspace.ensure_window_onscreen(cfg, hwnd, c, rect_format="wh")
    except Exception as e:
        return {"moved": False, "code": "ENSURE_FAIL", "reason": str(e)}


def _risk_dialog(c) -> dict | None:
    """扫描豆包所有窗口，看有没有"是否要切换账号"这类会切断本机权限的弹窗。

    实测：任务运行中触发切换账号会弹「本地电脑任务进行中，是否要切换账号？」，
    点「切换账号」= 本任务立刻失去本机文件与应用权限（等于自己把手砍了）。
    所以流程里遇到它必须停，交给人在没有任务跑的时候再做。
    """
    for w in c.window_list():
        if (w.get("exe") or "").lower().startswith("doubao"):
            r = _resolve(w["hwnd"], "是否要切换账号", contains=True)
            if r.get("ok"):
                return {"hwnd": w["hwnd"], "title": w.get("title"),
                        "hit": ((r.get("data") or {}).get("hit") or {}).get("name")}
    return None


def _resolve(hwnd: int, name: str | None = None, contains: bool = True,
             aid: str | None = None) -> dict:
    from . import uia_bridge
    return uia_bridge.resolve(hwnd, name=name, aid=aid, contains=contains)


def _fingerprint(c, hwnd: int, title: str) -> dict:
    """当前窗口状态指纹（标题 + 关键控件集合）；节点取自 runstate.snapshot_nodes。"""
    nodes = runstate.snapshot_nodes(hwnd)
    return runstate.snapshot_fingerprint(title, nodes)


# ------------------------------------------------------------------ 单步执行
def segment_plan(steps: list[dict]) -> list[dict]:
    """把步骤切成段，返回 [{id,start,end,expect}]（1-based 闭区间）。

    步骤里全都没写 segment 时，整本剧本算一个隐式段 "main"（老的剧本行为不变）。
    """
    if not steps:
        return []
    has = any(st.get("segment") for st in steps)
    if not has:
        return [{"id": "main", "start": 1, "end": len(steps), "implicit": True,
                 "expect": steps[-1].get("expect_state")}]
    plan: list[dict] = []
    for i, st in enumerate(steps, 1):
        sid = st.get("segment")
        if not plan or plan[-1]["id"] != sid:
            plan.append({"id": sid, "start": i, "end": i, "expect": None})
        else:
            plan[-1]["end"] = i
    for p in plan:
        p["expect"] = steps[p["end"] - 1].get("expect_state")
    return plan


def _check_segments(steps: list[dict]) -> list[str]:
    """分段规矩：要么全写 segment，要么全不写；段必须连续；段尾必须带 expect_state。"""
    if not any(st.get("segment") for st in steps):
        return []
    bad = []
    for i, st in enumerate(steps, 1):
        if not st.get("segment"):
            bad.append(f"#{i} 缺少 segment（要么每步都写，要么都不写）")
    plan = segment_plan(steps)
    # 段 id 必须非空且不重复出现（缺 segment 的步骤在上一条已报，这里跳过）
    ids = [p["id"] for p in plan if p["id"]]
    for sid in sorted(set(ids)):
        if ids.count(sid) > 1:
            bad.append(f"segment「{sid}」被拆成不连续的两截（段必须连着写）")
    for p in plan:
        if not p["id"]:
            continue
        if not p["expect"]:
            bad.append(f"segment「{p['id']}」段尾 #{p['end']} 必须带 expect_state"
                       "（段尾没有验收点，失败就不知道停在哪）")
    return bad


def _seg_of(plan: list[dict], i: int) -> str | None:
    for p in plan:
        if p["start"] <= i <= p["end"]:
            return p["id"]
    return None


def _handoff_path(path: str) -> Path:
    """段间交接文件必须放在 logs/handoff/ 下，别的地方一律不认。"""
    rel = str(path or "").replace("\\", "/")
    if not rel:
        raise ValueError("handoff 缺 path")
    if not rel.startswith("logs/handoff/"):
        raise ValueError("交接文件必须放在 logs/handoff/ 下（只用相对路径）")
    p = (ROOT / rel).resolve()
    try:
        p.relative_to(HANDOFF_DIR.resolve())
    except Exception:
        raise ValueError("交接文件跑出 logs/handoff/ 了，拒绝")
    return p


def _handoff(c, st: dict) -> dict:
    """段间交接：只走文件或剪贴板，绝不用拖拽/坐标搬运数据。

    dir=out 写出（必须给 text），dir=in 读入（可给 expect_text 校验包含）；
    via=file 路径必须落在 logs/handoff/ 下；两种方式都做回读，不一致就报 HANDOFF_MISMATCH。
    """
    via = str(st.get("via") or "file")
    direction = str(st.get("dir") or "out")
    text = st.get("text")
    if via == "clipboard":
        if direction == "out":
            if text is None:
                return {"ok": False, "error": {"code": "NO_PAYLOAD",
                                               "msg": "handoff out 要 text"}}
            w = c.clipboard_set(str(text))
            if not (w or {}).get("ok", True):
                return {"ok": False, "error": (w or {}).get("error")
                        or {"code": "CLIP_FAIL", "msg": "写剪贴板失败"}}
            # 交接窗口的并发校验：内容判据（序号增量会被云剪贴板自己跳，不能当硬判据）
            seq = ((w or {}).get("data") or {}).get("seq")
            got = ((c.clipboard_get() or {}).get("data") or {}).get("text")
            after = c.clipboard_seq() if hasattr(c, "clipboard_seq") else -1
            if got != str(text):
                n = len(got or "")
                return {"ok": False, "via": "clipboard", "dir": "out",
                        "error": {"code": "CLIPBOARD_RACED",
                                  "msg": (f"写下剪贴板后又被改了（现内容 {n} 字，"
                                          "不是我们交接的内容），交接不可信，请重试")}}
            ok = True
            return {"ok": ok, "via": "clipboard", "dir": "out", "len": len(str(text)),
                    "confirmed": ok, "seq": seq, "seq_after": after}
        seq_a = c.clipboard_seq() if hasattr(c, "clipboard_seq") else -1
        got = ((c.clipboard_get() or {}).get("data") or {}).get("text") or ""
        got2 = ((c.clipboard_get() or {}).get("data") or {}).get("text") or ""
        seq_b = c.clipboard_seq() if hasattr(c, "clipboard_seq") else -1
        if got2 != got:  # 连读两次，内容在变 → 有程序在写
            return {"ok": False, "via": "clipboard", "dir": "in",
                    "error": {"code": "CLIPBOARD_RACED",
                              "msg": ("读剪贴板期间内容在变（有程序在写），"
                                      "读到的内容不可信，请重试")}}
        want = st.get("expect_text")
        if want is not None and str(want) not in got:
            return {"ok": False, "via": "clipboard", "dir": "in",
                    "error": {"code": "HANDOFF_MISMATCH",
                              "msg": f"剪贴板里没有「{want}」"}}
        return {"ok": True, "via": "clipboard", "dir": "in", "len": len(got)}
    if via != "file":
        return {"ok": False, "error": {"code": "BAD_HANDOFF",
                                       "msg": f"via 只能是 file / clipboard，收到 {via}"}}
    try:
        p = _handoff_path(st.get("path"))
    except ValueError as e:
        return {"ok": False, "error": {"code": "SAFE_PATH", "msg": str(e)}}
    import hashlib
    if direction == "out":
        if text is None:
            return {"ok": False, "error": {"code": "NO_PAYLOAD", "msg": "handoff out 要 text"}}
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(str(text), encoding="utf-8")
            back = p.read_text(encoding="utf-8")
        except OSError as e:
            return {"ok": False, "error": {"code": "IO_FAIL", "msg": str(e)}}
        ok = back == str(text)
        return {"ok": ok, "via": "file", "dir": "out", "path": str(p),
                "len": len(back), "sha": hashlib.sha256(back.encode("utf-8")).hexdigest()[:16],
                "confirmed": ok,
                **({} if ok else {"error": {"code": "HANDOFF_MISMATCH",
                                            "msg": "文件回读和写出内容不一致"}})}
    try:
        got = p.read_text(encoding="utf-8")
    except OSError as e:
        return {"ok": False, "error": {"code": "IO_FAIL", "msg": f"{p} 读不出来：{e}"}}
    want = st.get("expect_text")
    if want is not None and str(want) not in got:
        return {"ok": False, "error": {"code": "HANDOFF_MISMATCH",
                                       "msg": f"{p.name} 里没有「{want}」"}}
    return {"ok": True, "via": "file", "dir": "in", "path": str(p), "len": len(got),
            "sha": hashlib.sha256(got.encode("utf-8")).hexdigest()[:16]}


def _do(c, hwnd: int, st: dict, ctx: dict) -> dict:
    op = st.get("op")
    t0 = time.perf_counter()
    if op == "focus":
        return c.window_focus(hwnd)
    if op == "sleep":
        time.sleep(float(st.get("sec") or 1))
        return {"ok": True, "slept": st.get("sec")}
    if op == "key":
        return c.key(st.get("keys") or "esc")
    if op == "window":
        w = _bind(c, st, ctx.get("cfg") or {})
        if not w["ok"]:
            return {"ok": False, "error": {"code": w["code"], "msg": w["msg"]},
                    "candidates": w["candidates"]}
        ctx["hwnd"] = w["window"]["hwnd"]
        return {"ok": True, "hwnd": w["window"]["hwnd"], "title": w["window"].get("title")}
    if op == "handoff":
        return _handoff(c, st)
    if op in ("wait_elem", "expect"):
        name = st.get("name") or ""
        timeout = float(st.get("timeout") or (25 if op == "wait_elem" else 3))
        deadline = time.time() + timeout
        last = {}
        while True:
            r = _resolve(hwnd, name, contains=bool(st.get("contains", True)))
            if r.get("ok"):
                hit = ((r.get("data") or {}).get("hit") or {})
                return {"ok": True, "found": hit.get("name"),
                        "rect": hit.get("rect"), "waited": round(time.time() - (deadline - timeout), 2)}
            last = r
            if time.time() >= deadline:
                err = (last.get("error") or {})
                return {"ok": False, "error": {"code": err.get("code") or "TIMEOUT",
                                               "msg": f"{timeout}s 内没等到「{name}」"}}
            time.sleep(0.5)
    if op == "wait_gone":
        name = st.get("name") or ""
        timeout = float(st.get("timeout") or 25)
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = _resolve(hwnd, name, contains=bool(st.get("contains", True)))
            if not r.get("ok"):
                return {"ok": True, "gone": name}
            time.sleep(0.5)
        return {"ok": False, "error": {"code": "STILL_THERE",
                                       "msg": i18n.t("err.STILL_THERE", name=name)}}
    if op == "click_until":
        # 豆包窗口不在前台时，第一次点击往往只把窗口激活，菜单并没弹出来。
        # click_until 就是"点一下、看看目标出现没有，没出现再点"，最多 tries 次。
        name = st.get("name") or ""
        until = st.get("until") or ""
        tries = int(st.get("tries") or 3)
        gap = float(st.get("gap") or 1.5)
        to = float(st.get("timeout") or 5)
        uc = bool(st.get("until_contains", True))
        for k in range(tries):
            _do(c, hwnd, {"op": "click", "name": name,
                          "contains": st.get("contains", True)}, ctx)
            deadline = time.time() + to
            while time.time() < deadline:
                if _resolve(hwnd, until, contains=uc).get("ok"):
                    return {"ok": True, "tries": k + 1, "found": until}
                time.sleep(0.4)
            time.sleep(gap)
        return {"ok": False, "error": {"code": "NOT_FOUND",
                                       "msg": i18n.t("err.NOT_FOUND",
                                                     default=f"点了 {tries} 次「{name}」仍没等到「{until}」",
                                                     tries=tries, name=name, until=until)}}
    if op == "click":
        name = st.get("name") or ""
        # 不走 control.click_by_element：它会先 window_focus(hwnd)，
        # 而豆包的弹出菜单是 Radix 弹层，窗口一被重新激活就自动收起，
        # 于是"菜单开着却点不到里面的项"。这里只定位 + 点中心，不抢焦点。
        r = _resolve(hwnd, name, contains=bool(st.get("contains", True)))
        if not r.get("ok"):
            err = (r.get("error") or {})
            return {"ok": False, "error": {"code": err.get("code") or "NOT_FOUND",
                                           "msg": err.get("msg") or i18n.t("err.NOT_FOUND", name=name)}}
        hit = (r.get("data") or {}).get("hit") or {}
        rect = hit.get("rect")
        if not rect:
            return {"ok": False, "error": {"code": "NO_RECT", "msg": f"「{name}」没有包围矩形"}}
        cx = int(round((rect[0] + rect[2]) / 2))
        cy = int(round((rect[1] + rect[3]) / 2))
        res = c.click(cx, cy, target_hwnd=hwnd)
        body = dict((res or {}).get("data") or {}) if isinstance(res, dict) else {}
        body.update({"ok": bool((res or {}).get("ok", True)),
                     "target": hit.get("name"), "point": {"x": cx, "y": cy}})
        # 点击链路的失败（遮挡/前台/回读未变）必须原样挂到步 error，不能吞成布尔
        if isinstance(res, dict) and res.get("error"):
            body["error"] = res["error"]
        return body
    if op == "type":
        name = st.get("name") or ""
        text = str(st.get("text") or "")
        # 先按控件名定位并聚焦输入框，再逐字符输入；审计只记长度，不记原文
        r = _resolve(hwnd, name, contains=bool(st.get("contains", True)))
        if not r.get("ok"):
            err = (r.get("error") or {})
            return {"ok": False, "error": {"code": err.get("code") or "NOT_FOUND",
                                           "msg": err.get("msg") or i18n.t("err.NOT_FOUND", name=name)}}
        hit = (r.get("data") or {}).get("hit") or {}
        rect = hit.get("rect")
        if rect:
            c.window_focus(hwnd)
            cx = int(round((rect[0] + rect[2]) / 2))
            cy = int(round((rect[1] + rect[3]) / 2))
            c.click(cx, cy, target_hwnd=hwnd)  # 点进输入框置光标
        res = c.type_text(text)
        body = dict((res or {}).get("data") or {}) if isinstance(res, dict) else {}
        body.update({"ok": bool((res or {}).get("ok", True)),
                     "target": hit.get("name"), "len": len(text)})
        if isinstance(res, dict) and res.get("error"):
            body["error"] = res["error"]
        return body
    if op == "visual":
        # 自绘控件（UIA 里压根没有节点的）走视觉：先模板后 OCR 定位，act=True 时点一次并回读画面。
        # 剧本里直接写 {"op":"visual","template":"selfdraw-ok"} 或 {"op":"visual","text":"确定"}
        from . import a11y_visual
        cfg2 = ctx.get("cfg") or {}
        desc = st.get("desc")
        if desc is None:
            desc = {}
            if st.get("template"):
                desc["template"] = st["template"]
            if st.get("text"):
                desc["text"] = st["text"]
        region = st.get("region")
        if isinstance(region, str):
            region = [int(v) for v in region.replace(" ", "").split(",")]
        r = a11y_visual.resolve(hwnd, desc, cfg=cfg2, region=region,
                                theme=st.get("theme"))
        if not r.get("ok"):
            err = (r.get("error") or {})
            return {"ok": False, "error": {"code": err.get("code") or "VISUAL_NOT_FOUND",
                                           "msg": err.get("msg") or "视觉没定位到"}}
        if st.get("act", True):
            cl = a11y_visual.click_visual(hwnd, r, cfg=cfg2)
            if not cl.get("ok"):
                return cl
            d = (cl.get("data") or {})
            return {"ok": True, "op": "visual", "strategy": d.get("strategy"),
                    "rect": d.get("rect"), "confidence": d.get("confidence"),
                    "changed": d.get("changed"), "evidence": d.get("evidence")}
        d = (r.get("data") or {})
        return {"ok": True, "op": "visual", "act": False, "strategy": d.get("strategy"),
                "rect": d.get("rect"), "confidence": d.get("confidence"),
                "evidence": d.get("evidence")}
    if op == "shot":
        # 只记录当前可见控件快照（文本证据），不写图片
        from . import uia_bridge
        r = uia_bridge.uia(f"snapshot --hwnd {hwnd} --depth 4 --max 120", timeout=20)
        return {"ok": bool(r.get("ok")), "snapshot": (r.get("data") or {}).get("nodes")}
    return {"ok": False, "error": {"code": "BAD_OP", "msg": f"未知步骤 {op}"}}


def _norm_error(res: dict | None) -> dict:
    """失败步兜底：必须带 code 与人话 msg；缺什么补什么，禁止 error=null / 空 msg。

    优先透传内层信封的 code/msg；没有就用 found/target，再退到通用码。
    """
    res = res or {}
    err = res.get("error") or {}
    code = err.get("code") or "STEP_FAIL"
    msg = err.get("msg") or res.get("found") or res.get("target") or f"步骤失败：{code}"
    msg = str(msg).strip() or f"步骤失败：{code}"
    return {"code": code, "msg": msg}


def _failed_step_view(results: list[dict]) -> dict | None:
    """第一处非可选失败步的精简详情（i/op/name/code/msg），供顶层信封聚合。"""
    fr = next((r for r in results if not r.get("ok") and not r.get("optional")), None)
    if not fr:
        return None
    fe = fr.get("error") or {}
    return {"i": fr.get("i"), "op": fr.get("op"), "name": fr.get("name"),
            "code": fe.get("code"), "msg": fe.get("msg")}


def _run_envelope(results: list[dict], ok_all: bool, fail_code: str, fail_msg: str,
                  data: dict) -> dict:
    """组装 routine.run 顶层信封：失败时顶层 code 取首失败步内 code，不统一成 ERROR。"""
    failed_step = _failed_step_view(results)
    data = {**data, "failed_step": failed_step}
    if ok_all:
        return envelope("routine.run", data, ok=True)
    # 步内 code 优先；fail_code 仅作无步结果（如开跑前 USER_BUSY）时的兜底
    top_code = (failed_step or {}).get("code") or fail_code or "STEP_FAIL"
    if failed_step and failed_step.get("name"):
        step_msg = failed_step.get("msg") or fail_msg or ""
        top_msg = (f"第 {failed_step['i']} 步 {failed_step['op']} {failed_step['name']} "
                   f"失败：{top_code} {step_msg}").strip()
    else:
        top_msg = fail_msg or "步骤失败"
    return envelope("routine.run", data, ok=False, code=top_code, msg=top_msg)


def _check_steps(steps: list[dict]) -> list[str]:
    bad = []
    for i, st in enumerate(steps, 1):
        op = st.get("op")
        if op not in OK_OPS:
            bad.append(f"#{i} 未知 op={op}")
            continue
        if op in ("click", "wait_elem", "expect", "wait_gone", "type") and not st.get("name"):
            bad.append(f"#{i} {op} 缺 name")
        if op == "type":
            if not str(st.get("text") or "").strip():
                bad.append(f"#{i} type 缺 text（要输入的文本）")
            if st.get("x") is not None or st.get("y") is not None:
                bad.append(f"#{i} 剧本里不许出现坐标（只认控件名）")
        if op == "click" and st.get("x") is not None:
            bad.append(f"#{i} 剧本里不许出现坐标（只认控件名）")
        if op == "visual":
            if not (st.get("template") or st.get("text") or st.get("desc")):
                bad.append(f"#{i} visual 要给 template 或 text（自绘控件靠画面认，没有控件名）")
            if st.get("region") is not None and not isinstance(st.get("region"), (list, str)):
                bad.append(f"#{i} visual 的 region 要么是 [dx,dy,w,h]，要么是 'dx,dy,w,h'")
        if op == "handoff":
            via = st.get("via") or "file"
            direction = st.get("dir") or "out"
            if via not in ("file", "clipboard"):
                bad.append(f"#{i} handoff 的 via 只能是 file / clipboard")
            if direction not in ("out", "in"):
                bad.append(f"#{i} handoff 的 dir 只能是 out / in")
            if via == "file" and not st.get("path"):
                bad.append(f"#{i} handoff 走文件要给 path（logs/handoff/ 下）")
            if direction == "out" and st.get("text") is None:
                bad.append(f"#{i} handoff out 要给 text")
    return bad


# 标题栏系统按钮：自愈任何情况下都不得点绑定窗口自己的这类控件
_HEAL_FORBIDDEN_NAMES = {"关闭", "最小化", "最大化", "×", "minimize", "maximize", "close"}


def _heal_close(c, ctx: dict, decision: dict) -> dict:
    """执行自愈关闭：优先点命中的关闭控件；外来对话框没有按钮就走关闭消息。"""
    t = decision.get("target") or {}
    hwnd = t.get("hwnd") or ctx.get("hwnd")
    name, aid = t.get("name"), t.get("aid")
    # 安全底线：禁止把绑定窗口自己当弹窗关掉，禁止点标题栏系统按钮
    bound = ctx.get("hwnd")
    if bound and hwnd and int(hwnd) == int(bound):
        return {"ok": False, "error": {"code": "HEAL_TARGET_FORBIDDEN",
                "msg": "自愈目标就是绑定窗口本身，已拒绝关闭"}}
    if name and str(name).strip().lower() in _HEAL_FORBIDDEN_NAMES:
        return {"ok": False, "error": {"code": "HEAL_TARGET_FORBIDDEN",
                "msg": f"「{name}」是标题栏系统按钮，已拒绝点击"}}
    if name or aid:
        r = _resolve(hwnd, name=name, aid=aid, contains=True)
        if r.get("ok"):
            hit = (r.get("data") or {}).get("hit") or {}
            rect = hit.get("rect")
            if rect:
                cx = int(round((rect[0] + rect[2]) / 2))
                cy = int(round((rect[1] + rect[3]) / 2))
                res = c.click(cx, cy, target_hwnd=hwnd)
                body = {"ok": bool((res or {}).get("ok", True)), "heal": "close",
                        "target": hit.get("name"), "reason": decision.get("reason")}
                if isinstance(res, dict) and res.get("error"):
                    body["error"] = res["error"]
                return body
    if hwnd:
        res = c.window_close(hwnd)
        return {"ok": bool((res or {}).get("ok", True)), "heal": "close_win",
                "reason": decision.get("reason")}
    return {"ok": False, "error": {"code": "HEAL_NO_TARGET",
                                  "msg": decision.get("reason") or "关闭目标缺失"}}


# ------------------------------------------------------------------ CLI
def _pretty_step(i: int, st: dict) -> str:
    op = st.get("op")
    if op == "click":
        tag = "" if not st.get("optional") else "（可选，缺了跳过）"
        return f"{i:02d} 点「{st.get('name')}」{tag}"
    if op == "wait_elem":
        return f"{i:02d} 等「{st.get('name')}」出现（最多 {st.get('timeout', 25)}s）"
    if op == "expect":
        return f"{i:02d} 确认「{st.get('name')}」在"
    if op == "wait_gone":
        return f"{i:02d} 等「{st.get('name')}」消失"
    if op == "sleep":
        return f"{i:02d} 等 {st.get('sec')} 秒"
    if op == "key":
        return f"{i:02d} 按键 {st.get('keys')}"
    if op == "window":
        return f"{i:02d} 切到窗口 {st.get('title_contains')}"
    if op == "type":
        return f"{i:02d} 在「{st.get('name')}」输入 {len(str(st.get('text') or ''))} 个字"
    if op == "handoff":
        via = "剪贴板" if st.get("via") == "clipboard" else f"文件 {st.get('path')}"
        return (f"{i:02d} 交接({'写出' if (st.get('dir') or 'out') == 'out' else '读入'})"
                f" via {via}")
    if op == "visual":
        what = st.get("template") or st.get("text") or (st.get("desc") if isinstance(st.get("desc"), str) else "")
        act = "点一次" if st.get("act", True) else "只看不点"
        return f"{i:02d} 视觉找「{what}」并{act}"
    if op == "shot":
        return f"{i:02d} 记快照"
    if op == "focus":
        return f"{i:02d} 聚焦窗口"
    return f"{i:02d} {op}"


def run(rid: str, live: bool = False, start: int = 1,
        max_steps: int = 0, quiet: bool = False, resume: bool = False,
        resume_run_id: str | None = None, screenshot: bool = False,
        from_segment: str | None = None, only_segment: str | None = None) -> dict:
    """跑一个剧本（外层门面）。

    live=True 时整段运行期间亮**红光**（巧手自己在动屏幕），结束/失败都释放保持，
    由提示光自己 3 秒后淡出；预演（dry-run）不亮灯。
    """
    glowing = False
    if live:
        try:
            from . import indicator
            indicator.pulse("red", hold=True)
            glowing = True
        except Exception:
            glowing = False
    try:
        return _run_impl(rid, live=live, start=start, max_steps=max_steps, quiet=quiet,
                         resume=resume, resume_run_id=resume_run_id, screenshot=screenshot,
                         from_segment=from_segment, only_segment=only_segment)
    finally:
        if glowing:
            try:
                from . import indicator
                indicator.touch(hold=False)   # 释放保持 → 3 秒后自动灭
            except Exception:
                pass


def _run_impl(rid: str, live: bool = False, start: int = 1,
              max_steps: int = 0, quiet: bool = False, resume: bool = False,
              resume_run_id: str | None = None, screenshot: bool = False,
              from_segment: str | None = None, only_segment: str | None = None) -> dict:
    from .control import Control
    d = _load(rid)
    steps = d.get("steps") or []
    bad = _check_steps(steps)
    if bad:
        return envelope("routine.run", ok=False, code="BAD_ROUTINE", msg="；".join(bad))
    seg_bad = _check_segments(steps)
    if seg_bad:
        return envelope("routine.run", ok=False, code="BAD_ROUTINE", msg="；".join(seg_bad))
    plan = segment_plan(steps)
    seg_map = {p["id"]: p for p in plan if p["id"]}

    # 段范围：only-segment 只跑这一段；from-segment 从这段开头起跑到底
    end = 0
    if only_segment and from_segment:
        return envelope("routine.run", ok=False, code="BAD_ARGS",
                        msg="--from-segment 与 --only-segment 只能给一个")
    if only_segment:
        p = seg_map.get(only_segment)
        if not p:
            return envelope("routine.run", ok=False, code="BAD_SEGMENT",
                            msg=f"没有 segment「{only_segment}」；有这些：{list(seg_map)}")
        start, end = p["start"], p["end"]
    elif from_segment:
        p = seg_map.get(from_segment)
        if not p:
            return envelope("routine.run", ok=False, code="BAD_SEGMENT",
                            msg=f"没有 segment「{from_segment}」；有这些：{list(seg_map)}")
        start = max(start, p["start"])
    cfg = load_config()
    c = Control(cfg)
    spec = d.get("window") or {}
    bind = _bind(c, spec, cfg)
    if not bind["ok"]:
        return envelope("routine.run", ok=False, code=bind["code"],
                        msg=bind["msg"], data={"candidates": bind["candidates"]})
    w = bind["window"]
    ctx = {"hwnd": w["hwnd"], "cfg": cfg}
    fix = _ensure_onscreen(c, w["hwnd"], cfg)
    if not live:
        return envelope("routine.run", {
            "routine": d.get("id") or rid, "title": d.get("title"),
            "live": False, "window": {"hwnd": w["hwnd"], "title": w.get("title")},
            "window_fix": fix,
            "segments": plan,
            "scope": {"start": start, "end": end or len(steps),
                      "only_segment": only_segment, "from_segment": from_segment},
            "plan": [(_pretty_step(i, st) if not st.get("segment")
                      else f"[{st.get('segment')}] {_pretty_step(i, st)}")
                     for i, st in enumerate(steps, 1)
                     if i >= start and (not end or i <= end)],
            "note": "这是预演，没动鼠标。加 --live 才真的点。"})

    # 断点 / 运行状态（线十二：计划指纹 + 幂等键 + 尝试计数）
    plan_h = plan_hash_of(rid, steps)
    idem = idem_key_of(rid, plan_h)
    if resume:
        state = RunState.load(resume_run_id or rid)
        if not state:
            return envelope("routine.run", ok=False, code="NO_BREAKPOINT",
                            msg=f"找不到断点 {resume_run_id or rid}")
        if state.status == "done":
            return envelope("routine.run", ok=False, code="ALREADY_DONE",
                            msg="该 run 已完成，无需续跑")
        drift, drift_why = state.plan_drift(plan_h)
        if drift:
            return envelope("routine.run", ok=False, code="PLAN_DRIFT",
                            msg=f"剧本计划已变更，拒绝按旧断点重放：{drift_why}",
                            data={"run_id": state.run_id})
        state.register_attempt()
        start = max(start, state.step)
    else:
        dup = RunState.find_by_idem_key(idem)
        if dup and dup.status == "done":
            return envelope("routine.run", ok=False, code="ALREADY_DONE",
                            msg="该任务计划已完成，幂等跳过不重复执行",
                            data={"run_id": dup.run_id, "idem_key": idem})
        state = RunState(new_run_id(rid), routine_id=rid, title=d.get("title"))
        state.plan_hash = plan_h
        state.idem_key = idem
        state.save()

    ev = evidence.EvidenceStore(state.run_id, live=live)
    ev.heartbeat(0, "running")

    # 开跑前空闲守卫：用户活跃就不抢
    if _user_busy(cfg):
        try:
            from . import indicator
            indicator.yielding()
        except Exception:
            pass
        ev.finish_heartbeat("busy")
        return envelope("routine.run", ok=False, code="USER_BUSY",
                        msg=i18n.t("err.USER_BUSY"),
                        data={"run_id": state.run_id})
    if not _lock(True):
        ev.finish_heartbeat("busy")
        return envelope("routine.run", ok=False, code="BUSY",
                        msg="另一个流程正在跑（logs/routine.lock）")

    results: list[dict] = []
    ok_all = True
    fail_code = "STEP_FAIL"
    fail_msg = "步骤失败"
    aborted = False
    abort_by = None
    abort_at = None

    def _interrupt(i: int, st: dict, phase: str) -> None:
        """急停收口：先把中断记录落盘（状态/审计/证据/心跳），再清标志。"""
        nonlocal aborted, abort_by, abort_at
        est = _estop_state()
        aborted = True
        abort_by, abort_at = est.get("by"), est.get("at")
        rec = {"i": i, "op": st.get("op") if st else "",
               "name": st.get("name") if st else "", "ok": False, "aborted": True,
               "phase": phase,
               "error": {"code": "ABORTED_BY_USER", "msg": i18n.t("err.ABORTED_BY_USER"),
                         "by": abort_by, "at": abort_at}}
        results.append(rec)
        _audit({"routine": rid, **rec})
        ev.record_step(i, rec, screenshot=screenshot)
        state.mark_aborted(i, abort_by, abort_at)
        ev.finish_heartbeat("aborted")
        # 记录落盘之后才清标志：否则下次进来会被旧标志一直挡住
        estop.clear()

    try:
        if ctx["hwnd"]:
            c.window_focus(ctx["hwnd"])
        for i, st in enumerate(steps, 1):
            if i < start:
                continue
            if end and i > end:
                break
            if max_steps and i - start >= max_steps:
                break
            # 每步前空闲守卫：活跃即停手，一个动作不发（灯转黄：人在用，我让开）
            if _user_busy(cfg):
                try:
                    from . import indicator
                    indicator.yielding()
                except Exception:
                    pass
                fail_code, fail_msg = "USER_BUSY", i18n.t("err.USER_BUSY", default="用户活跃，停手（未发动作）")
                ok_all = False
                break
            # 每步开始前查急停：踩停就不再执行后续步骤
            if _estop_state().get("tripped"):
                _interrupt(i, st, "before_step")
                break
            hwnd = ctx["hwnd"]
            # 窗口可能被换掉（切账号/重开），每步前确认还在
            if not any(x["hwnd"] == hwnd for x in c.window_list()):
                w2 = _bind(c, spec, cfg)
                if not w2["ok"]:
                    results.append({"i": i, "op": st.get("op"), "ok": False,
                                     "error": {"code": w2["code"], "msg": w2["msg"]},
                                     "candidates": w2["candidates"]})
                    ok_all = False
                    fail_code, fail_msg = w2["code"], w2["msg"]
                    break
                ctx["hwnd"] = w2["window"]["hwnd"]
                hwnd = w2["window"]["hwnd"]

            # 自愈：先分类干扰（只认关闭类弹窗；认不出/授权类 → 停手留证）
            wins = c.window_list()
            nodes = runstate.snapshot_nodes(hwnd)
            decision = selfheal.inspect(wins, nodes, hwnd)
            if decision.get("action") == selfheal.STOP:
                rec = {"i": i, "op": st.get("op"), "name": st.get("name"),
                       "ok": False, "error": {"code": "SELF_HEAL_STOP",
                                              "msg": decision.get("reason")},
                       "heal": decision}
                results.append(rec)
                _audit({"routine": rid, **rec})
                ev.record_step(i, rec, screenshot=screenshot)
                ok_all = False
                fail_code, fail_msg = "SELF_HEAL_STOP", decision.get("reason")
                break
            if decision.get("action") == selfheal.CLOSE:
                heal = _heal_close(c, ctx, decision)
                rec = {"i": i, "op": "self_heal", "name": decision.get("kind"),
                       "ok": bool(heal.get("ok")), "ms": 0, "heal": heal,
                       "error": None if heal.get("ok") else _norm_error(heal)}
                results.append(rec)
                _audit({"routine": rid, **rec})
                ev.record_step(i, rec, screenshot=screenshot)
                if not heal.get("ok"):
                    ok_all = False
                    fail_code, fail_msg = "HEAL_FAIL", "自愈关闭失败"
                    break
                continue  # 自愈不占剧本步，回到循环顶部重新核对界面

            t0 = time.perf_counter()
            # 既有切账号风险框（保留原分支）
            if st.get("op") == "click":
                dlg = _risk_dialog(c)
                if dlg and d.get("allow_account_switch"):
                    r2 = _resolve(dlg["hwnd"], "切换账号", contains=True)
                    hit2 = ((r2.get("data") or {}).get("hit") or {})
                    rect2 = hit2.get("rect") or []
                    done = False
                    if r2.get("ok") and len(rect2) == 4:
                        c.click(int(round((rect2[0] + rect2[2]) / 2)),
                                int(round((rect2[1] + rect2[3]) / 2)))
                        done = True
                    rec = {"i": i, "op": "switch_confirm", "name": "切换账号",
                           "ok": done, "error": None if done else
                           {"code": "CONFIRM_NOT_FOUND", "msg": "确认框里没找到「切换账号」"}}
                    results.append(rec)
                    _audit({"routine": rid, **rec})
                    ev.record_step(i, rec, screenshot=screenshot)
                    if not done:
                        ok_all = False
                        fail_code, fail_msg = "CONFIRM_NOT_FOUND", "切换账号确认未命中"
                        break
                    time.sleep(float(d.get("switch_settle") or 8))
                    w2 = _bind(c, spec, cfg) if spec else None
                    if w2 and w2["ok"]:
                        ctx["hwnd"] = w2["window"]["hwnd"]
                        hwnd = w2["window"]["hwnd"]
                    continue
                if dlg:
                    rec = {"i": i, "op": "click", "name": st.get("name"), "ok": False,
                           "error": {"code": "RISK_DIALOG",
                                     "msg": f"出现「是否要切换账号」确认框（{dlg.get('title')}），"
                                            "点它会切断本任务的本地权限，已停手"},
                           "optional": False}
                    results.append(rec)
                    _audit({"routine": rid, **rec})
                    ev.record_step(i, rec, screenshot=screenshot)
                    ok_all = False
                    fail_code, fail_msg = "RISK_DIALOG", "切换账号风险框，已停手"
                    break

            try:
                res = _do(c, ctx["hwnd"], st, ctx)
            except Exception as e:
                res = {"ok": False, "error": {"code": type(e).__name__, "msg": str(e)}}
            ms = round((time.perf_counter() - t0) * 1000)

            # 状态机：expect_state 核对，不符重试一次
            expect = st.get("expect_state")
            fp_post = _fingerprint(c, hwnd, w.get("title"))
            state_ok, state_why = True, "ok"
            if expect:
                state_ok, state_why = fp_match(expect, fp_post)
                if not state_ok:
                    try:
                        res2 = _do(c, ctx["hwnd"], st, ctx)
                    except Exception as e:
                        res2 = {"ok": False, "error": {"code": type(e).__name__, "msg": str(e)}}
                    fp_post = _fingerprint(c, hwnd, w.get("title"))
                    state_ok, state_why = fp_match(expect, fp_post)
                    if state_ok:
                        res = res2
                    else:
                        res = {"ok": False, "error": {"code": "STATE_MISMATCH",
                                                      "msg": state_why}}

            ok = bool((res or {}).get("ok"))
            optional = bool(st.get("optional"))
            seg = _seg_of(plan, i)
            rec = {"i": i, "op": st.get("op"), "name": st.get("name"),
                   "segment": seg,
                   "ok": ok, "ms": ms,
                   "error": None if ok else _norm_error(res),
                   "optional": optional,
                   "len": (res or {}).get("len"),
                   "state": {"expected": expect, "match": state_ok, "why": state_why}}
            results.append(rec)
            _audit({"routine": rid, **rec})
            ev.record_step(i, rec, screenshot=screenshot)
            state.record_step(i, st.get("op"), st.get("name"), ok, ms,
                              conclusion=str(res.get("found") or res.get("target") or ""),
                              error=rec["error"], fingerprint=fp_post, segment=seg)
            ev.heartbeat(i, "running")
            # 每个动作执行完之后再查一次急停：动作途中踩停，收尾即中断
            if _estop_state().get("tripped"):
                _interrupt(i, st, "after_action")
                break
            if not ok and not optional:
                ok_all = False
                err = rec["error"] or {}
                fail_code = err.get("code") or "STEP_FAIL"
                fail_msg = err.get("msg") or "步骤失败"
                break
            time.sleep(float(st.get("settle", 0.4)))

        if aborted:
            return envelope("routine.run", ok=False, code="ABORTED_BY_USER",
                            msg=i18n.t("err.ABORTED_BY_USER"),
                            data={"routine": d.get("id") or rid, "title": d.get("title"),
                                  "run_id": state.run_id, "aborted": True,
                                  "steps": results, "aborted_by": abort_by,
                                  "aborted_at": abort_at,
                                  "human": "已按你的要求停下"})
        if ok_all:
            state.mark_done()
            ev.finish_heartbeat("done")
        else:
            last_i = results[-1]["i"] if results else start
            failed_seg = _seg_of(plan, last_i)
            state.mark_failed(fail_code, fail_msg, last_i, segment=failed_seg)
            ev.finish_heartbeat("failed")
    finally:
        _lock(False)

    failed_i = next((r["i"] for r in results
                     if not r.get("ok") and not r.get("optional")), None)
    return _run_envelope(results, ok_all, fail_code, fail_msg, {
        "routine": d.get("id") or rid, "title": d.get("title"),
        "live": True, "run_id": state.run_id,
        "window": {"hwnd": ctx["hwnd"], "title": w.get("title")},
        "segments": plan,
        "scope": {"start": start, "end": end or len(steps),
                  "only_segment": only_segment, "from_segment": from_segment},
        "ok": ok_all, "steps": results, "window_fix": fix,
        "done": sum(1 for r in results if r.get("ok")),
        "failed_at": failed_i,
        "segment_failed": _seg_of(plan, failed_i) if failed_i else None})


def _bind_selftest() -> dict:
    """窗口标题匹配离线自测：假 client / 假工作区，不起真窗口、不枚举显示器、不写审计。

    四条：
      1) 只有 ``title_contains`` 的老剧本行为不变（主名子串命中即绑）；
      2) ``title_contains_alts`` 第 2 条命中即绑定（主名不命中）；
      3) alts 全不命中仍 ``WINDOW_NOT_FOUND``，msg 列全主名 + 全部 alts；
      4) ``title_not_contains`` 否决优先于 alts 命中（命中否决不绑）。
    """
    class _FakeC:
        def __init__(self, wins: list[dict]):
            self._wins = wins

        def window_list(self):
            return self._wins

    def _fake_resolved(cfg, monitors=None):
        return {"ok": True, "code": "OK", "mode": "single", "source": "config",
                "workspace": [[0, 0, 900, 1440]], "protected": [], "monitors": []}

    def _fake_ws(cfg, rect, min_overlap=None, rect_format="wh"):
        return {"ok": True, "code": "OK", "inside": True}

    def _fake_pr(cfg, rect, rect_format="wh"):
        return {"ok": True, "code": "NOT_PROTECTED", "inside": False}

    _audit_ref = _audit
    _orig = (workspace.resolved, workspace.is_workspace_rect,
             workspace.is_protected_rect, _audit_ref)
    workspace.resolved, workspace.is_workspace_rect = _fake_resolved, _fake_ws
    workspace.is_protected_rect = _fake_pr
    globals()["_audit"] = lambda rec: None
    try:
        wins = [{"hwnd": 1, "title": "demo.txt - Notepad",
                 "exe": "notepad.exe", "rect": [0, 0, 800, 600]}]
        # 1) 老剧本：仅主名，命中即绑
        r1 = _bind(_FakeC(wins), {"title_contains": "demo.txt"}, {})
        # 2) alts 第 2 条命中（主名 miss）
        r2 = _bind(_FakeC(wins),
                   {"title_contains": "旧稿",
                    "title_contains_alts": ["readme.txt", "demo.txt"]}, {})
        # 3) 全不命中，msg 列全候选
        r3 = _bind(_FakeC([{"hwnd": 2, "title": "别的文档 - Notepad",
                            "exe": "notepad.exe", "rect": [0, 0, 800, 600]}]),
                   {"title_contains": "demo",
                    "title_contains_alts": ["demo.txt", "readme.txt"]}, {})
        # 4) 否决优先于 alts
        r4 = _bind(_FakeC([{"hwnd": 3, "title": "demo.txt - 草稿",
                            "exe": "notepad.exe", "rect": [0, 0, 800, 600]}]),
                   {"title_contains": "demo",
                    "title_contains_alts": ["demo.txt"],
                    "title_not_contains": ["- 草稿"]}, {})
        checks = {
            "legacy_title_bind": bool(r1.get("ok"))
            and r1.get("window", {}).get("hwnd") == 1,
            "alt_second_hit_bind": bool(r2.get("ok"))
            and r2.get("window", {}).get("hwnd") == 1,
            "all_miss_not_found": (r3.get("code") == "WINDOW_NOT_FOUND"
                                   and "demo" in r3.get("msg", "")
                                   and "demo.txt" in r3.get("msg", "")
                                   and "readme.txt" in r3.get("msg", "")),
            "veto_beats_alt": r4.get("code") == "WINDOW_NOT_FOUND",
        }
        return {"ok": all(checks.values()), "checks": checks,
                "detail": {"r1": r1, "r2": r2, "r3": r3, "r4": r4}}
    finally:
        (workspace.resolved, workspace.is_workspace_rect,
         workspace.is_protected_rect, globals()["_audit"]) = _orig


def _error_selftest() -> dict:
    """步骤失败透传离线自测：不碰真窗口/审计，只跑归一化与顶层信封组装。

    四条：
      ①点击返回 ``WINDOW_OCCLUDED`` → 步内 error.code 为该码，顶层 code 相同；
      ②返回 ``ELEMENT_NOT_FOUND`` 同理；
      ③expect ``STATE_MISMATCH`` 透传为 ``STATE_MISMATCH``；
      ④成功步骤 error 仍为 null（不破坏既有语义）。
    """
    def _step(i: int, op: str, name: str, res: dict | None) -> dict:
        ok = bool((res or {}).get("ok"))
        return {"i": i, "op": op, "name": name, "ok": ok,
                "error": None if ok else _norm_error(res)}

    r1 = _step(1, "click", "文本编辑器",
               {"ok": False, "error": {"code": "WINDOW_OCCLUDED",
                                       "msg": "被其它窗口遮挡"}})
    env1 = _run_envelope([r1], False, "STEP_FAIL", "", {})
    r2 = _step(2, "click", "确定",
               {"ok": False, "error": {"code": "ELEMENT_NOT_FOUND",
                                       "msg": "控件未命中"}})
    env2 = _run_envelope([r2], False, "STEP_FAIL", "", {})
    r3 = _step(3, "expect", "显示为 42",
               {"ok": False, "error": {"code": "STATE_MISMATCH",
                                       "msg": "names_any 未命中"}})
    env3 = _run_envelope([r3], False, "STEP_FAIL", "", {})
    r4 = _step(4, "click", "保存", {"ok": True, "target": "保存"})

    checks = {
        "occluded_step_code": r1["error"]["code"] == "WINDOW_OCCLUDED",
        "occluded_top_code": env1["error"]["code"] == "WINDOW_OCCLUDED"
        and "第 1 步" in env1["error"]["msg"],
        "element_step_code": r2["error"]["code"] == "ELEMENT_NOT_FOUND",
        "element_top_code": env2["error"]["code"] == "ELEMENT_NOT_FOUND",
        "state_mismatch_pass": r3["error"]["code"] == "STATE_MISMATCH"
        and env3["error"]["code"] == "STATE_MISMATCH",
        "success_error_null": r4["error"] is None,
    }
    return {"ok": all(checks.values()), "checks": checks,
            "detail": {"r1": r1, "env1": env1, "r2": r2, "env2": env2,
                       "r3": r3, "env3": env3, "r4": r4}}


def _selftest_all() -> dict:
    """汇总窗口绑定 + 失败透传两组离线自测。"""
    b = _bind_selftest()
    e = _error_selftest()
    return {"ok": b["ok"] and e["ok"],
            "checks": {**b["checks"], **e["checks"]},
            "bind": b, "error": e}


def cli(argv: list[str]) -> dict:
    argv = list(argv or [])
    op = argv[0] if argv else "list"
    if op in ("list", "ls"):
        return envelope("routine.list", {"dir": str(RDIR), "items": _routines()})
    if op in ("show", "cat"):
        if len(argv) < 2:
            return envelope("routine.show", ok=False, code="NO_ID", msg="要给剧本 id")
        try:
            d = _load(argv[1])
        except FileNotFoundError as e:
            return envelope("routine.show", ok=False, code="NOT_FOUND", msg=str(e))
        return envelope("routine.show", {
            "id": d.get("id") or argv[1], "title": d.get("title"),
            "window": d.get("window"), "plan": [_pretty_step(i, s)
                                               for i, s in enumerate(d.get("steps") or [], 1)]})
    if op == "run":
        if len(argv) < 2:
            return envelope("routine.run", ok=False, code="NO_ID", msg="要给剧本 id")
        rid = argv[1]
        live = "--live" in argv
        resume = "--resume" in argv
        shot = "--shot" in argv
        start, max_steps = 1, 0
        from_segment = only_segment = None
        for j, a in enumerate(argv):
            if a == "--from" and j + 1 < len(argv):
                start = int(argv[j + 1])
            if a == "--max" and j + 1 < len(argv):
                max_steps = int(argv[j + 1])
            if a == "--from-segment" and j + 1 < len(argv):
                from_segment = argv[j + 1]
            if a == "--only-segment" and j + 1 < len(argv):
                only_segment = argv[j + 1]
        res = run(rid, live=live, start=start, max_steps=max_steps,
                  resume=resume, screenshot=shot,
                  from_segment=from_segment, only_segment=only_segment)
        return res
    if op == "segments":
        if len(argv) < 2:
            return envelope("routine.segments", ok=False, code="NO_ID", msg="要给剧本 id")
        try:
            d = _load(argv[1])
        except FileNotFoundError as e:
            return envelope("routine.segments", ok=False, code="NOT_FOUND", msg=str(e))
        steps = d.get("steps") or []
        plan = segment_plan(steps)
        return envelope("routine.segments", {
            "id": d.get("id") or argv[1], "title": d.get("title"),
            "segmented": not plan[0].get("implicit") if plan else False,
            "segments": [{**p, "plan": [_pretty_step(i, st) for i, st in
                                        enumerate(steps, 1)
                                        if p["start"] <= i <= p["end"]]} for p in plan]})
    if op in ("rerun-segment", "rerun"):
        # 段级重跑：只重跑失败那一段，不从头来
        live = "--live" in argv
        shot = "--shot" in argv
        run_id = argv[1] if len(argv) > 1 and not argv[1].startswith("--") else None
        st = RunState.load(run_id) if run_id else RunState.latest()
        if not st:
            return envelope("routine.rerun-segment", ok=False, code="NO_RUN",
                            msg="没有可重跑的 run")
        seg = (st.fail or {}).get("segment") or st.segment
        if not seg:
            return envelope("routine.rerun-segment", ok=False, code="NOT_SEGMENTED",
                            msg="这次失败没有段信息（老剧本没有分段），只能整体 --resume",
                            data={"run_id": st.run_id, "status": st.status})
        res = run(st.routine_id, live=live, only_segment=seg, screenshot=shot)
        if isinstance(res, dict):
            (res.setdefault("data", {}) or {}).__setitem__("rerun_of", st.run_id)
        return res
    if op == "replay":
        if len(argv) < 2:
            return envelope("routine.replay", ok=False, code="NO_ID", msg="要给 run_id")
        step = None
        for j, a in enumerate(argv):
            if a == "--step" and j + 1 < len(argv):
                step = int(argv[j + 1])
        return envelope("routine.replay", evidence.EvidenceStore.replay(argv[1], step))
    if op == "resume-last":
        live = "--live" in argv
        shot = "--shot" in argv
        st = RunState.latest()
        if not st:
            return envelope("routine.resume-last", ok=False, code="NO_RUN",
                            msg="没有可续跑的历史 run")
        return run(st.routine_id, live=live, resume=True,
                   resume_run_id=st.run_id, screenshot=shot)
    if op == "estop-status":
        # 只读：是否被踩停、谁踩的、什么时间；不改 cli.py 命令表
        return envelope("routine.estop-status", estop.status().get("data") or {})
    if op == "selftest":
        return envelope("routine.selftest", _selftest_all())
    if op == "state":
        if len(argv) >= 2:
            st = RunState.load(argv[1])
            if not st:
                return envelope("routine.state", ok=False, code="NOT_FOUND",
                                msg=i18n.t("err.NOT_FOUND", default=f"没有状态 {argv[1]}", run_id=argv[1]))
            return envelope("routine.state", st.to_dict())
        return envelope("routine.state", {"runs": RunState.list_runs()})
    if op == "audit":
        n = int(argv[1]) if len(argv) > 1 else 20
        if not AUDIT.exists():
            return envelope("routine.audit", {"lines": []})
        lines = AUDIT.read_text(encoding="utf-8").splitlines()[-n:]
        return envelope("routine.audit", {"lines": [json.loads(x) for x in lines if x.strip()]})
    return envelope("routine", ok=False, code="BAD_OP",
                    msg="用法：routine list|show <id>|segments <id>|run <id> [--live] [--resume] "
                        "[--from n] [--max n] [--from-segment sid] [--only-segment sid] [--shot]"
                        "|rerun-segment [run_id] [--live]|replay <run_id> [--step n]|resume-last"
                        "|state [run_id]|audit [n]|estop-status|selftest")


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        out = _selftest_all()
        print(json.dumps(out, ensure_ascii=False, indent=2))
        sys.exit(0 if out["ok"] else 1)
    out = cli(sys.argv[1:])
    from .util import emit
    emit(out)
    sys.exit(0 if out.get("ok") else 1)
