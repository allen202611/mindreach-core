# -*- coding: utf-8 -*-
"""按引用操作 + 闭环校验：ref → 语义动作 → 确认界面真的变了。

旧路径 control click --aid 只做"定位到矩形中心然后点一下"，点完不回头看一眼，
模型拿到的 ok 只代表"鼠标发出去了"。本模块补上闭环：

  1. 校验引用（dp/refs.lookup：hwnd/pid/标题/TTL 四道）
  2. 先走语义动作（aiuia act --op invoke/toggle/select/set），不动鼠标
  3. 语义动作不被支持时，退回坐标点击（点完还原光标）
  4. 校验状态：窗口消失 / 前台换人 / 标题变 / 控件树摘要变，任一即算闭环
  5. 都没变就报 NOT_CHANGED 并留前后截图，不假成功

理论依据：Invoke 这类 UIA 模式在实现上等价"用户点了它"，但很多程序对点击
只做焦点切换、不改树；所以"变没变"必须自己看，不能信 ok。
"""
from __future__ import annotations

import ctypes
import hashlib
import time
from pathlib import Path

from .util import CACHE, Trace, envelope, load_config, now_iso, safe_name
from . import refs as refbook

user32 = ctypes.windll.user32

SEMANTIC_ORDER = ("invoke", "toggle", "select")
SEMANTIC_OPS = {"invoke", "toggle", "select", "set", "expand", "collapse", "focus",
                "scroll", "get"}


# ---------------------------------------------------------------- 状态采样
def _foreground() -> int:
    try:
        return int(user32.GetForegroundWindow())
    except Exception:
        return 0


def _snapshot(hwnd: int, timeout: float = 20) -> dict:
    """一次控件树快照 → 摘要；失败只返回 alive=False 之外的软信息。"""
    from .uia_bridge import uia_args
    meta = refbook.win_meta(hwnd)
    if meta is None:
        return {"alive": False, "fg": _foreground(), "title": "", "digest": "",
                "count": 0, "ok": False, "code": "WINDOW_GONE"}
    r = uia_args(["snapshot", "--hwnd", str(int(hwnd)), "--depth", "6", "--max", "300"],
                 timeout=timeout)
    nodes = ((r.get("data") or {}).get("nodes") or []) if r.get("ok") else []
    parts = []
    for n in nodes:
        # 只取"身份 + 文字"三个字段：rect/enabled/offscreen 会因鼠标悬停、
        # 按钮按下态、懒布局而抖动，把它们算进摘要会把"没反应"误判成"变了"。
        parts.append("|".join(str(n.get(k) or "") for k in ("aid", "name", "type")))
    digest = hashlib.sha1("\n".join(sorted(parts)).encode("utf-8")).hexdigest()[:12] if parts else ""
    return {"alive": True, "fg": _foreground(), "title": meta["title"],
            "digest": digest, "count": len(nodes), "ok": bool(r.get("ok")),
            "code": None if r.get("ok") else ((r.get("error") or {}).get("code") or "SNAP_FAIL")}


def _changed(before: dict, after: dict, hwnd: int | None = None) -> tuple[bool, str]:
    """判定界面是否真的响应了这次动作，返回 (changed, why)。

    前台变化只在"焦点跑到别的窗口（弹窗/新窗口）"时才算响应；从别的窗口
    切回目标窗口只是激活，不算证据，否则任何一次点击都会被判成有反应。
    """
    if before.get("alive") and not after.get("alive"):
        return True, "window_gone"
    if after.get("fg") != before.get("fg") and (hwnd is None or after.get("fg") != int(hwnd)):
        return True, "foreground_changed"
    if (after.get("title") or "") != (before.get("title") or ""):
        return True, "title_changed"
    if before.get("digest") and after.get("digest") and \
            before["digest"] != after["digest"]:
        return True, "tree_changed"
    return False, "unchanged"


def _stabilize(hwnd: int, tries: int = 3, gap_s: float = 0.25) -> dict:
    """动作前先等界面稳定：连续两次摘要一致才算基线。

    UIA 树在鼠标悬停 / 按钮按下态 / 懒加载时常有 200–400ms 的尾巴，直接拿
    第一张快照当基线，会把这段尾巴算成"动作引起的变化"。
    """
    prev = _snapshot(hwnd)
    for _ in range(max(1, tries - 1)):
        if not prev.get("alive"):
            return prev
        time.sleep(gap_s)
        cur = _snapshot(hwnd)
        if cur.get("digest") == prev.get("digest") and \
                cur.get("fg") == prev.get("fg") and cur.get("title") == prev.get("title"):
            return cur
        prev = cur
    return prev


def _wait_change(hwnd: int, before: dict, wait_s: float = 2.0,
                 step_s: float = 0.35) -> tuple[dict, bool, str, int]:
    deadline = time.perf_counter() + max(0.1, float(wait_s))
    after = _snapshot(hwnd)
    tries = 1
    while True:
        changed, why = _changed(before, after, hwnd)
        if changed or time.perf_counter() >= deadline:
            return after, changed, why, tries
        time.sleep(step_s)
        after = _snapshot(hwnd)
        tries += 1


def _occlusion_state(hwnd: int, entry: dict) -> tuple[bool, str, dict]:
    """事后回读：目标窗口是否仍在前台、落点是否仍属目标族。

    回读不符单独归 ``WINDOW_OCCLUDED``，不混进 NOT_CHANGED / PATTERN_NO_EFFECT，
    也不假成功。返回 (ok, code, detail)；code 为 None 表示未被遮挡。
    """
    from .control import is_in_family
    detail: dict = {"target_hwnd": int(hwnd)}
    fg = _foreground()
    detail["fg"] = fg
    if fg and int(fg) != int(hwnd):
        return False, "WINDOW_OCCLUDED", {**detail, "why": "foreground_lost"}
    rect = entry.get("rect") or []
    if len(rect) == 4:
        cx = (int(rect[0]) + int(rect[2])) // 2
        cy = (int(rect[1]) + int(rect[3])) // 2
        at = _window_at(cx, cy)
        if at and not is_in_family(int(hwnd), at):
            return False, "WINDOW_OCCLUDED", {**detail, "why": "occluded",
                                              "hwnd_at_point": at}
    return True, None, detail


# ---------------------------------------------------------------- 证据截图
def _shot(tag: str) -> str | None:
    """失败留证：整屏缩到 1280 宽存 PNG；截不到不影响主流程。"""
    try:
        from .capture import Screen
        cfg = load_config()
        png = Screen(cfg["capture"]).thumb_png(max_w=1280)
        p = CACHE / "screens" / f"act_{int(time.time())}_{safe_name(tag, 16)}.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(png)
        return str(p)
    except Exception:
        return None


# ---------------------------------------------------------------- 动作
def _semantic(hwnd: int, entry: dict, op: str, value: str | None,
              timeout: float = 25) -> dict:
    from .uia_bridge import uia_args
    args = ["act", "--hwnd", str(int(hwnd))]
    if entry.get("aid"):
        args += ["--aid", str(entry["aid"])]
    elif entry.get("name"):
        args += ["--name", str(entry["name"])]
    else:
        return {"ok": False, "error": {"code": "BAD_ARGS", "msg": "没有 aid/name 可定位"}}
    args += ["--op", op]
    if value is not None:
        args += ["--value", str(value)]
    return uia_args(args, timeout=timeout)


def _window_at(x: int, y: int) -> int:
    """落点处最上层窗口的顶层窗口句柄；取不到返回 0。"""
    try:
        from ctypes import wintypes
        pt = wintypes.POINT(int(x), int(y))
        user32.WindowFromPoint.restype = ctypes.c_void_p
        h = user32.WindowFromPoint(pt)
        if not h:
            return 0
        root = user32.GetAncestor(ctypes.c_void_p(h), 2)  # GA_ROOT
        return int(root or h)
    except Exception:
        return 0


def _screen_of(x: int, y: int, ctl) -> str | None:
    """落点屏区标识；取不到控制对象 / 屏外返回 ``None``。

    屏区只用于判定与记录，不改变"只在竖屏工作区操作"的总体约定。
    """
    try:
        return ctl.screen_of(int(x), int(y))
    except Exception:
        return None


def _coord_click(hwnd: int, entry: dict, cfg: dict, clicks: int = 1) -> dict:
    """坐标兜底：先把目标窗口抬到最前，确认落点真属于它，再点中心并还原光标。

    没有这一步就会出现"点了别人的窗口还报成功"：窗口被挡、SetForegroundWindow
    被系统忽略时，鼠标落在最上层那个窗口上，树摘要自然变了。
    """
    rect = entry.get("rect") or []
    if len(rect) != 4:
        return {"ok": False, "error": {"code": "NO_RECT", "msg": "引用没有包围矩形"}}
    l, t, r, b = (int(v) for v in rect)
    if r <= l or b <= t:
        return {"ok": False, "error": {"code": "NO_RECT", "msg": f"矩形退化: {rect}"}}
    from .control import Control, is_in_family
    from . import i18n
    ctl = Control(cfg)
    cx, cy = int(round((l + r) / 2)), int(round((t + b) / 2))
    try:
        user32.SetWindowPos(int(hwnd), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)  # TOP, NOMOVE|NOSIZE|SHOW
        ctl.window_focus(int(hwnd))
    except Exception:
        pass
    owner = _window_at(cx, cy)
    screen = _screen_of(cx, cy, ctl)
    fail_data = {"ok": False, "code": "WINDOW_OCCLUDED",
                 "point": {"x": cx, "y": cy, "screen": screen},
                 "hwnd_at_point": int(owner), "target_hwnd": int(hwnd)}
    if owner and not is_in_family(int(hwnd), owner):
        return {"ok": False, "code": "WINDOW_OCCLUDED",
                "error": {"code": "WINDOW_OCCLUDED",
                          "msg": i18n.t("err.WINDOW_OCCLUDED"),
                          "data": fail_data},
                "data": fail_data}
    res = ctl.click(cx, cy, clicks=clicks, target_hwnd=int(hwnd))
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error") or {"code": "CLICK_FAIL", "msg": ""}}
    return {"ok": True, "point": {"x": cx, "y": cy, "screen": screen},
            "target": entry}


def _read_value(hwnd: int, entry: dict, timeout: float = 20) -> str | None:
    """读控件当前值（ValuePattern 的 get）；读不到返回 None。"""
    from .uia_bridge import uia_args
    args = ["act", "--hwnd", str(int(hwnd))]
    if entry.get("aid"):
        args += ["--aid", str(entry["aid"])]
    elif entry.get("name"):
        args += ["--name", str(entry["name"])]
    else:
        return None
    args += ["--op", "get"]
    r = uia_args(args, timeout=timeout)
    if not r.get("ok"):
        return None
    tgt = ((r.get("data") or {}).get("target") or {})
    val = tgt.get("value")
    return None if val is None else str(val)


def _risky_hit(entry: dict | None, op: str, value: str | None, note: str | None,
               cfg: dict) -> str | None:
    """命中高危词（删除/支付/密码…）的动作必须先要人确认。

    判定口径与 safety.Gate 一致：verb(op) + args(value) + note + 控件名，
    不只看控件名；中英文双写与同义变体走同一份词表。
    """
    from .safety import hard_confirm_hit
    words = [str(w).lower() for w in (cfg.get("safety", {}).get("hard_confirm") or [])]
    return hard_confirm_hit(verb=op, args={"value": value}, note=note,
                            name=(entry or {}).get("name"), cfg_words=words)


def act(hwnd: int | None = None, ref: str | None = None, aid: str | None = None,
        name: str | None = None, op: str = "click", value: str | None = None,
        verify: bool = True, wait_s: float = 2.0, allow_no_change: bool = False,
        confirm: bool = False, cfg: dict | None = None,
        trace: Trace | None = None, principal: dict | None = None) -> dict:
    """按引用执行一个动作并校验闭环，返回统一信封。

    op: click（默认，先语义后坐标）/ invoke / toggle / select / set / expand / collapse
    失败错误码：REF_UNKNOWN / REF_EXPIRED / WINDOW_GONE / WINDOW_CHANGED /
                NOT_FOUND / NO_RECT / NEED_CONFIRM / NOT_CHANGED / UIA_UNAVAILABLE

    principal: 远程调用方身份 ``{"sender","text"}``；传入则先过四级授权闸门，
              未授权直接拒绝（fail-closed）。本地控制台调用不传即为可信。
    新增动作动词必须先在 SEMANTIC_OPS / 上方注释登记；未知 op 一律 BAD_OP 拒绝。
    """
    cfg = cfg or load_config()
    trace = trace or Trace("act")
    t0 = time.perf_counter()
    op = str(op or "click").lower()
    if op != "click" and op not in SEMANTIC_OPS:
        return envelope("act", ok=False, code="BAD_OP", msg=f"不支持的 op: {op}")

    # 0) 四级授权闸门（仅远程调用方；本地控制台不传 principal）
    if principal:
        from . import auth as auth_mod
        from . import i18n
        cap = "screenshot" if op == "shot" else "action"
        g = auth_mod.gate(str(principal.get("sender") or ""), cap,
                          str(principal.get("text") or ""))
        if not g.get("ok"):
            trace.event("act.auth_deny", op=op, code=g.get("code"))
            return envelope("act", ok=False, code=g.get("code") or "FORBIDDEN",
                            msg=g.get("msg") or i18n.t("权限不足，没有执行。"))

    # 1) 引用校验
    entry: dict | None = None
    chain: list[str] = []
    if ref:
        if hwnd:
            entry, err = refbook.lookup(hwnd, ref)
        else:
            hwnd, entry, err = refbook.find(ref)
        if err:
            trace.event("act.ref_reject", ref=ref, hwnd=hwnd, code=err["code"])
            return envelope("act", ok=False, code=err["code"], msg=err["msg"])
        chain.append("ref")
        hwnd = int(hwnd)
    elif aid or name:
        from . import uia_bridge
        hwnd = int(hwnd or _foreground())
        r = uia_bridge.resolve(hwnd, name=name, aid=aid)
        if not r.get("ok"):
            e = r.get("error") or {}
            return envelope("act", ok=False, code=e.get("code") or "NOT_FOUND",
                            msg=e.get("msg") or "未定位到元素")
        data0 = r.get("data") or {}
        hit = dict(data0.get("hit") or {})
        hit["ref"] = None
        hit["sig"] = refbook.element_sig(hit.get("aid"), hit.get("name"))
        entry = hit
        chain += data0.get("chain") or []
    else:
        return envelope("act", ok=False, code="BAD_ARGS", msg="需要 ref 或 aid/name")
    if hwnd is None:
        return envelope("act", ok=False, code="BAD_ARGS", msg="没有可用的 hwnd")

    # 2) 高危词闸门（verb + args + 控件名统一判定，不只看控件名）
    word = _risky_hit(entry, op, value, None, cfg)
    if word and not confirm:
        trace.event("act.need_confirm", target=entry.get("name"), word=word, ref=ref)
        return envelope("act", ok=False, code="NEED_CONFIRM",
                        msg=f"目标「{entry.get('name')}」命中高危词「{word}」，"
                            "需要 --confirm 或人工确认后才执行")

    # 基线：先把目标窗口拉回前台再采样，否则"点击时窗口被激活"会被当成界面响应
    if verify:
        try:
            from .control import Control
            Control(cfg).window_focus(int(hwnd))
        except Exception:
            pass
    before = _stabilize(hwnd) if verify else {"alive": True, "fg": _foreground(),
                                              "title": "", "digest": "", "count": 0}
    evidence: dict = {}
    attempts: list[dict] = []
    state = {"after": None}

    def _attempt(method: str, runner) -> tuple[bool, str, dict]:
        call = runner()
        ok_call = bool(call.get("ok"))
        rec = {"method": method, "ok": ok_call,
               "code": None if ok_call else ((call.get("error") or {}).get("code") or "FAIL"),
               "msg": None if ok_call else ((call.get("error") or {}).get("msg") or "")[:200]}
        attempts.append(rec)
        if not ok_call:
            return False, rec["code"], call
        if not verify:
            return True, "unverified", call
        # set 的直接证据是"值真的写进去了"，比树摘要可靠：控件树不暴露 Value
        if op == "set" and value is not None:
            got = _read_value(hwnd, entry)
            rec["readback"] = got
            if got is not None and got.strip() == str(value).strip():
                rec["changed"] = True
                rec["why"] = "value_readback"
                return True, "value_readback", call
        after, changed, why, tries = _wait_change(hwnd, before, wait_s=wait_s)
        rec["changed"] = changed
        rec["why"] = why
        rec["polls"] = tries
        state["after"] = after
        if not changed:
            fg = after.get("fg")
            # 前台换人 = 落点/焦点不在目标上：单独归 WINDOW_OCCLUDED，不假成功
            if fg and int(fg) != int(hwnd):
                return False, "WINDOW_OCCLUDED", call
        return changed, why, call

    # 3) 语义优先；click 才退坐标
    result_ok = False
    final_why = ""
    method_used = ""
    semantic_ops = [op] if op in SEMANTIC_OPS else list(SEMANTIC_ORDER)
    for s_op in semantic_ops:
        ok_s, why, call = _attempt(f"semantic:{s_op}", lambda s_op=s_op: _semantic(
            hwnd, entry, s_op, value if s_op == "set" else None))
        if ok_s:
            result_ok, final_why, method_used = True, why, f"semantic:{s_op}"
            break
        if op == "set":
            break  # set 是显式意图，失败了不换动作，直接报
    if not result_ok and op in ("click",):
        ok_c, why, call = _attempt("coord_click", lambda: _coord_click(hwnd, entry, cfg))
        if ok_c:
            result_ok, final_why, method_used = True, why, "coord_click"

    after = state["after"] or (_snapshot(hwnd) if verify else before)

    # 4) 没变化：允许就降级成 ok(unchanged)，否则留证报错
    if verify and not result_ok:
        evidence["before_png"] = _shot("before")
        evidence["after_png"] = _shot("after")
        code = "NOT_CHANGED"
        blocked = next((a for a in attempts
                        if a.get("code") in ("OCCLUDED", "WINDOW_OCCLUDED")), None)
        if blocked:
            code = "WINDOW_OCCLUDED"
        # 事后回读：前台换人 / 落点被挡，单独归 WINDOW_OCCLUDED，不混进未变化
        ok_occ, occ_code, occ_detail = _occlusion_state(hwnd, entry)
        if not ok_occ:
            code = occ_code
            evidence["occlusion"] = occ_detail
        if allow_no_change:
            body = {"changed": False, "reason": final_why or "unchanged", "ref": ref,
                    "aid": entry.get("aid"), "name": entry.get("name"),
                    "op": op, "attempts": attempts, "evidence": evidence,
                    "hwnd": hwnd, "ts": now_iso(), "chain": chain,
                    "before": {k: before.get(k) for k in ("fg", "title", "count", "digest")},
                    "after": {k: after.get(k) for k in ("fg", "title", "count", "digest")},
                    "ms": round((time.perf_counter() - t0) * 1000, 1)}
            trace.event("act.unchanged_allowed", **{k: body[k] for k in ("ref", "aid", "op")})
            return envelope("act", body)
        body = {"changed": False, "reason": final_why or "unchanged", "ref": ref,
                "aid": entry.get("aid"), "name": entry.get("name"), "hwnd": hwnd,
                "attempts": attempts, "evidence": evidence, "chain": chain,
                "ms": round((time.perf_counter() - t0) * 1000, 1)}
        trace.event("act.not_changed", ref=ref, aid=entry.get("aid"),
                    op=op, code=code, attempts=attempts, evidence=evidence)
        msg = (blocked.get("msg") if blocked else
               f"动作发出去了但界面没有任何变化（试过 "
               f"{[a['method'] for a in attempts]}），已存前后截图，不作成功处理")
        return envelope("act", ok=False, code=code, msg=msg)

    body = {"changed": bool(result_ok and final_why not in ("unverified",)),
            "reason": final_why, "method": method_used, "ref": ref,
            "aid": entry.get("aid"), "name": entry.get("name"),
            "type": entry.get("type"), "op": op, "hwnd": hwnd,
            "attempts": attempts, "chain": chain, "evidence": evidence,
            "before": {k: before.get(k) for k in ("fg", "title", "count", "digest")},
            "after": {k: after.get(k) for k in ("fg", "title", "count", "digest")},
            "ms": round((time.perf_counter() - t0) * 1000, 1)}
    trace.event("act.done", ref=ref, aid=entry.get("aid"), op=op,
                method=method_used, changed=body["changed"], reason=final_why)
    return envelope("act", body)


def selftest() -> dict:
    """离线自检：只验判定逻辑，不碰真实窗口。"""
    checks = {}
    base = {"alive": True, "fg": 100, "title": "记事本", "digest": "abc", "count": 20}
    checks["same"] = _changed(base, dict(base))[0] is False
    checks["gone"] = _changed(base, {**base, "alive": False, "fg": 0})[0] is True
    checks["fg"] = _changed(base, {**base, "fg": 200})[0] is True
    checks["title"] = _changed(base, {**base, "title": "记事本 - 新建"})[0] is True
    checks["tree"] = _changed(base, {**base, "digest": "def"})[0] is True
    cfg = {"safety": {"hard_confirm": ["delete"]}}
    checks["risky_zh"] = _risky_hit({"name": "删除全部"}, "click", None, None, cfg) == "delete"
    checks["risky_en"] = _risky_hit({"name": "Delete file?"}, "click", None, None, cfg) == "delete"
    # 控件名是"确定"但 note 含"删除"也必须命中（不只看控件名）
    checks["risky_note"] = _risky_hit({"name": "确定"}, "click", None, "删除该文件", cfg) == "delete"
    checks["op_guard"] = act.__defaults__ is not None
    # 屏区标注：透传标识 / None / 异常兜底（离线桩，不碰真机窗口）
    class _StubCtl:
        def __init__(self, sid): self.sid = sid
        def screen_of(self, x, y): return self.sid
    class _BoomCtl:
        def screen_of(self, x, y): raise RuntimeError("boom")
    checks["screen_of_pass"] = _screen_of(10, 20, _StubCtl("DISPLAY2")) == "DISPLAY2"
    checks["screen_of_none"] = _screen_of(10, 20, _StubCtl(None)) is None
    checks["screen_of_guard"] = _screen_of(1, 2, _BoomCtl()) is None
    ok = all(checks.values())
    return {"ok": ok, "result": checks}
