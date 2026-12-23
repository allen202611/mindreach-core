# -*- coding: utf-8 -*-
"""动作层：UIA Pattern 语义动作 + 动作后立刻回读状态校验。

为什么必须回读：
  * 语义动作（Invoke / Toggle / Select…）发出去不等于界面真的变了；
  * 动作后立刻回读目标模式的当前状态，比对前后差值：变了才算成功；
  * 没变在超时后明确报 PATTERN_NO_EFFECT，再降级到键盘可达路径，绝不把「没反应」当成功。

覆盖的模式（Win11 水位）：
  Invoke / SelectionItem / Selection / Toggle / ExpandCollapse / Value / RangeValue /
  Text / Scroll / Window / Transform。其中：
  * 子进程桥已覆盖：invoke / toggle / select / expand / collapse / set /
    range-set / scroll / text（只读）；
  * 进程内直连层补：window-close/min/max/restore、text-replace（TextPattern 选区替换，
    中文 / IME 不掉字）；
  * Scroll 容器 / Transform 仅做只读探针；几何变换与整容器滚动不做自动化主路径，
    降级到 ScrollItem / 方向键 / 滚动条。
"""
from __future__ import annotations

from . import uia_bridge
from .util import envelope, load_config
from . import a11y_human

# ExpandCollapseState 枚举值（UIA 常量， comtypes 生成模块里的整型序）
EC_COLLAPSED, EC_EXPANDED, EC_PARTIAL, EC_LEAF = 0, 1, 2, 3
# WindowVisualState 枚举
WS_NORMAL, WS_MINIMIZED, WS_MAXIMIZED = 0, 1, 2

# dp 动作 -> 桥接 act op（子进程桥路径）
_BRIDGE_OP = {
    "invoke": "invoke", "toggle": "toggle", "select": "select",
    "expand": "expand", "collapse": "collapse", "set": "set",
    "range-set": "range-set", "scroll": "scroll", "text": "text",
}

# 进程内直连层动作（comtypes）；桥不可用时这些走 NO_PATTERN 降级
_DIRECT_OP = {
    "window-close": "window", "window-min": "window", "window-max": "window",
    "window-restore": "window", "text-replace": "text",
}

# 只读 / 有限覆盖模式：探针可见，不提供主动作
_PROBE_ONLY = {"scroll-container", "transform-move", "transform-resize"}

# 这些动作有专属状态可回读；其余（invoke/scroll/text）只做存在性回读，不冒充状态校验
_STATE_OPS = {"toggle", "select", "expand", "collapse", "set", "range-set",
              "window-min", "window-max", "window-restore", "text-replace"}

# 窗口动作期望的回读视觉状态
_WINDOW_STATE = {"window-min": WS_MINIMIZED, "window-max": WS_MAXIMIZED,
                  "window-restore": WS_NORMAL}


def _verify(op: str, before: dict, after: dict, value: str | None):
    """按动作类型比对前后状态；返回 (ok, why, detail)。"""
    st = (after.get("state") or {})
    before_st = (before.get("state") or {})
    if op == "toggle":
        if before_st.get("toggleState") != st.get("toggleState"):
            return True, "toggle_state_changed", st.get("toggleState")
        return False, "toggle_state_same", st.get("toggleState")
    if op == "select":
        return bool(st.get("isSelected")), "isSelected", st.get("isSelected")
    if op == "expand":
        return st.get("expandCollapseState") in (EC_EXPANDED, EC_PARTIAL), \
            "ec_state", st.get("expandCollapseState")
    if op == "collapse":
        return st.get("expandCollapseState") == EC_COLLAPSED, \
            "ec_state", st.get("expandCollapseState")
    if op == "set":
        got = st.get("value")
        return got is not None and str(got).strip() == str(value).strip(), "value", got
    if op == "text-replace":
        got = st.get("value")
        return got is not None and str(got).strip() == str(value).strip(), "value", got
    if op == "range-set":
        got = st.get("rangeValue")
        try:
            return got is not None and abs(float(got) - float(value)) < 1e-6, \
                "rangeValue", got
        except (TypeError, ValueError):
            return False, "rangeValue", got
    if op in _WINDOW_STATE:
        want = _WINDOW_STATE[op]
        return st.get("windowVisualState") == want, "windowVisualState", \
            st.get("windowVisualState")
    return True, "no_state_readback", None


def _ident_args(hit: dict) -> list[str]:
    args = []
    if hit.get("aid"):
        args += ["--aid", str(hit["aid"])]
    elif hit.get("name"):
        args += ["--name", str(hit["name"])]
    if hit.get("path"):
        args += ["--path", str(hit["path"])]
    return args


def probe(hwnd: int, hit: dict, timeout: float = 25) -> dict:
    """探针：返回元素支持的模式与当前状态（只读）。

    先取子进程桥结果；进程内直连层可用时，把关系属性 / 直连状态合并进去，
    直连读取失败不影响桥结果。
    """
    env = uia_bridge.probe(hwnd, aid=hit.get("aid"), name=hit.get("name"),
                           path=hit.get("path"), timeout=timeout)
    if uia_bridge.direct_available():
        try:
            direct = uia_bridge.direct_probe(hwnd, hit)
            if direct and env.get("ok"):
                data = env.setdefault("data", {})
                elem = data.setdefault("element", {})
                node = direct.get("node") or {}
                for k in ("labeled_by", "help", "access_key", "focusable"):
                    if node.get(k):
                        elem[k] = node[k]
                st = data.setdefault("state", {})
                for k, v in (direct.get("state") or {}).items():
                    st.setdefault(k, v)
        except Exception:  # noqa: BLE001
            pass
    return env


def _text_input(hwnd: int, hit: dict, value: str, timeout: float) -> dict:
    """文本赋值三级路径：TextPattern 选区替换 → ValuePattern.SetValue → 键盘退路。

    每级后回读；返回 {method, ok, value, error, readback}。
    """
    # 一级：进程内 TextPattern 选区替换（中文 / IME 不掉字）
    if uia_bridge.direct_available():
        r = uia_bridge.direct_text_replace(hwnd, hit, value)
        if r.get("ok"):
            rb = probe(hwnd, hit, timeout=timeout).get("data") or {}
            got = (rb.get("state") or {}).get("value")
            if got is not None and str(got).strip() == str(value).strip():
                return {"method": "text_range_replace", "ok": True,
                        "value": value, "error": None, "readback": got}
        # 一级失败留痕，继续二级

    # 二级：子进程桥 ValuePattern.SetValue
    args = ["act", "--hwnd", str(int(hwnd)), *_ident_args(hit),
            "--op", "set", "--value", str(value)]
    call = uia_bridge.uia_args(args, timeout=timeout)
    if call.get("ok"):
        rb = probe(hwnd, hit, timeout=timeout).get("data") or {}
        got = (rb.get("state") or {}).get("value")
        if got is not None and str(got).strip() == str(value).strip():
            return {"method": "value_set", "ok": True,
                    "value": value, "error": None, "readback": got}
        return {"method": "value_set", "ok": False, "value": value,
                "error": "VALUE_MISMATCH", "readback": got}
    e = call.get("error") or {}
    return {"method": "bridge_value", "ok": False, "value": value,
            "error": e.get("code") or "ACT_FAIL", "readback": None}


def act(hwnd: int, hit: dict, op: str, value: str | None = None,
        readback: bool = True, wait_s: float = 1.2, timeout: float = 25,
        cfg: dict | None = None, confirmed: bool = False) -> dict:
    """对目标元素执行一个语义 Pattern 动作并回读校验。

    confirmed：危险动作（发送/付款/删除/关闭…）必须显式置 True 才执行；
      未确认时返回 `BLOCKED_NEED_CONFIRM`，不真正执行。
    返回信封 data：{method, op, target, before, after, verify, changed, readback,
      narration, human}；信封顶层 `human` 为可播报的一句结果。
    失败码：BAD_OP / NO_PATTERN / PATTERN_NO_EFFECT / UIA_FAIL / ACT_FAIL /
      BLOCKED_NEED_CONFIRM / DIRECT_UIA_FAIL
    """
    cfg = cfg or load_config()
    narration = a11y_human.narration(op, hit, value)
    if op not in _BRIDGE_OP and op not in _DIRECT_OP and op not in _PROBE_ONLY:
        env = envelope("a11y.action", ok=False, code="BAD_OP",
                       msg=f"不支持的动作 {op}")
        env["human"] = a11y_human.failure_sentence("BAD_OP", hit)
        return env

    if op in _PROBE_ONLY:
        env = envelope("a11y.action", ok=False, code="NO_PATTERN",
                       msg=f"『{a11y_human.describe_target(hit)}』的 {op} 仅作探针，"
                           "不做主动作；降级到滚动条 / 方向键 / ScrollItem",
                       data={"target": hit, "op": op, "narration": narration})
        env["human"] = a11y_human.failure_sentence("NO_PATTERN", hit)
        return env

    dangerous, kw = a11y_human.is_dangerous(op, hit)
    if dangerous and not confirmed:
        env = envelope("a11y.action", ok=False, code="BLOCKED_NEED_CONFIRM",
                        msg=f"危险动作（{kw}）需二次确认后再执行",
                        data={"target": hit, "op": op, "narration": narration,
                              "dangerous_keyword": kw})
        env["human"] = "这是一个会改动或关闭内容的操作，需要你确认后我再执行"
        return env

    before = probe(hwnd, hit, timeout=timeout).get("data") or {}
    method = ""
    call: dict = {}

    # 文本赋值走三级路径（选区替换 → ValueSet → 由调用方走键盘退路）
    if op in ("set", "text-replace"):
        ti = _text_input(hwnd, hit, value if value is not None else "", timeout)
        method = ti["method"]
        if not ti["ok"] and op == "text-replace":
            env = envelope("a11y.action", ok=False,
                           code=ti["error"] or "DIRECT_UIA_FAIL",
                           msg=f"文本替换未回读一致：{ti['error']}",
                           data={"target": hit, "op": op, "narration": narration,
                                 "readback": ti.get("readback")})
            env["human"] = a11y_human.failure_sentence(
                ti["error"] or "DIRECT_UIA_FAIL", hit)
            return env
        call = {"ok": ti["ok"], "data": {"target": hit},
                "error": None if ti["ok"] else {"code": ti["error"]}}
    elif op in _DIRECT_OP:
        if not uia_bridge.direct_available():
            env = envelope("a11y.action", ok=False, code="NO_PATTERN",
                           msg="进程内 UIA 不可用，直连动作无法执行；降级键盘路径",
                           data={"target": hit, "op": op, "narration": narration})
            env["human"] = a11y_human.failure_sentence("NO_PATTERN", hit)
            return env
        if op.startswith("window-"):
            call = uia_bridge.direct_window_op(hwnd, hit, op)
            call = {"ok": call["ok"], "data": {"target": hit},
                    "error": None if call["ok"] else {"code": "DIRECT_UIA_FAIL",
                                                      "msg": call.get("error")}}
        method = f"direct:{op}"
    else:
        args = ["act", "--hwnd", str(int(hwnd)), *_ident_args(hit),
                "--op", _BRIDGE_OP[op]]
        if value is not None:
            args += ["--value", str(value)]
        call = uia_bridge.uia_args(args, timeout=timeout)
        method = f"pattern:{_BRIDGE_OP[op]}"

    if not call.get("ok"):
        e = call.get("error") or {}
        code = e.get("code") or "ACT_FAIL"
        env = envelope("a11y.action", ok=False, code=code,
                        msg=e.get("msg") or "动作调用失败",
                        data={"target": hit, "op": op, "narration": narration})
        env["human"] = a11y_human.failure_sentence(code, hit)
        return env

    # text 是只读动作：直接把读到的文本回给调用方
    if op == "text":
        tgt = (call.get("data") or {}).get("target") or {}
        focus_env = uia_bridge.focus_info(timeout=timeout)
        env = envelope("a11y.action", {
            "method": "pattern:text", "op": op, "target": tgt,
            "text": (call.get("data") or {}).get("text"),
            "before": before, "after": before,
            "focus": (focus_env.get("data") or {}).get("focus"),
            "verify": {"why": "read_only"},
            "changed": None, "readback": "text", "narration": narration,
            "human": a11y_human.success_sentence(op, tgt)})
        return env

    after = probe(hwnd, hit, timeout=timeout).get("data") or {}
    focus_env = uia_bridge.focus_info(timeout=timeout)
    focus = (focus_env.get("data") or {}).get("focus")
    ok, why, detail = _verify(op, before, after, value)

    body = {
        "method": method, "op": op,
        "target": after.get("element") or before.get("element") or hit,
        "before": before, "after": after,
        "focus": focus,
        "verify": {"ok": ok, "why": why, "detail": detail},
        "changed": bool(ok) if op in _STATE_OPS else None,
        "readback": "state" if op in _STATE_OPS else "existence",
        "narration": narration,
    }

    if readback and op in _STATE_OPS and not ok:
        # 动作发出去了但状态没变：明确判无效，不假成功
        env = envelope("a11y.action", ok=False, code="PATTERN_NO_EFFECT",
                        msg=f"动作 {op} 后状态未变化（{why}={detail}），已降级等待键盘路径",
                        data=body)
        env["human"] = a11y_human.failure_sentence("PATTERN_NO_EFFECT", body["target"], why)
        return env

    body["human"] = a11y_human.success_sentence(op, body["target"])
    env = envelope("a11y.action", body)
    env["human"] = body["human"]
    return env


def focus_then_keys(hwnd: int, hit: dict, keys: str | None = None,
                    text: str | None = None, cfg: dict | None = None,
                    timeout: float = 20) -> dict:
    """键盘可达退路：先把焦点交给目标元素，再发组合键 / 逐字输入。

    语义模式做不到的（菜单默认动作、快捷键触发），走「聚焦 + 键盘」
    （Enter / Space / Tab / 方向键 / 加速键），全程不碰坐标。
    """
    from .control import Control
    cfg = cfg or load_config()
    c = Control(cfg)
    focus = uia_bridge.uia_args(
        ["act", "--hwnd", str(int(hwnd)), *_ident_args(hit), "--op", "focus"],
        timeout=timeout)
    focus_ok = bool(focus.get("ok"))
    sent_keys = keys
    typed = 0
    if keys:
        c.key(keys)
    if text:
        c.type_text(text)
        typed = len(text or "")
    return envelope("a11y.keyboard", {
        "method": "keyboard:focus+keys", "focus_ok": focus_ok,
        "keys": sent_keys, "typed": typed, "target": hit})
