# -*- coding: utf-8 -*-
"""UIA 结构化子动词层（planner 侧纯逻辑：解析 → 定位 → 执行 → 回读 → 结果 dict）。

行协议扩展（顶层 verb 仍是 ``uia``，不动既有协议表）：

  uia invoke        name=<按钮> [aid=...] [ctype=...]
  uia set_text     name=<编辑框> value=<整段文本> [aid=...]
  uia select       name=<列表项> option=<选项名> [aid=...]
  uia toggle       name=<开关/复选框>
  uia expand       name=<可展开节点>
  uia collapse     name=<可折叠节点>
  uia scroll_into  name=<元素>
  uia read         name=<元素>
  uia focus        name=<元素>
  uia wait_for     name=<元素> [timeout=5]
  uia exists       name=<元素>

口径（与 dp/act.py 的既有纪律一致）：
  * 定位不到控件 → ``NOT_FOUND``，零动作，绝不猜坐标点一下；
  * 只读动词 ``read`` / ``exists`` 不改状态；
  * ``set_text`` / ``select`` 属改数据域，先过确认门，被拒时零动作；
  * 动作后必须有回读证据：值变化 / 选中态 / 开关态 / 展开态 / 文本内容；
  * 本层不直接碰鼠标/坐标，所有语义动作走 UIA 模式（Invoke / Value /
    SelectionItem / Toggle / ExpandCollapse / ScrollItem / Focus）。
"""
from __future__ import annotations

import ctypes
import time
from typing import Any, Callable

from .util import envelope, load_config
from . import safety

# ---------------------------------------------------------------- 异常类型
class ProtocolError(ValueError):
    """行协议解析错误，带可读错误码（BAD_STEP / BAD_ARGS）。"""

    def __init__(self, code: str, msg: str):
        super().__init__(f"{code}: {msg}")
        self.code = code


# ---------------------------------------------------------------- 参数登记表
_LOCATE_PARAMS: list[dict[str, Any]] = [
    {"name": "name", "required": False, "type": "str", "default": None,
     "help": "控件名（精确/包含匹配，桥内兜底）"},
    {"name": "aid", "required": False, "type": "str", "default": None,
     "help": "AutomationId，优先于 name"},
    {"name": "ctype", "required": False, "type": "str", "default": None,
     "help": "控件类型，如 Button/ComboBox/MenuItem"},
]

SUB_VERBS: dict[str, dict[str, Any]] = {
    "invoke": {
        "title": "点按/执行默认动作（InvokePattern）",
        "write": True, "risk": "medium", "needs_confirm": False,
        "params": _LOCATE_PARAMS,
        "success": "Invoke 调用成功；回读焦点/窗口状态",
    },
    "set_text": {
        "title": "先聚焦再整段替换文本（Value/Text 模式，不逐字敲）",
        "write": True, "risk": "medium", "needs_confirm": True,
        "params": _LOCATE_PARAMS + [
            {"name": "value", "required": True, "type": "str", "default": None,
             "help": "整段替换写入的文本"},
        ],
        "success": "回读值与目标值去首尾空白后一致",
    },
    "select": {
        "title": "在下拉/列表中按名字选中项（SelectionItemPattern）",
        "write": True, "risk": "medium", "needs_confirm": True,
        "params": _LOCATE_PARAMS + [
            {"name": "option", "required": True, "type": "str", "default": None,
             "help": "要选中的选项名（列表项文本）"},
        ],
        "success": "回读 IsSelected == True",
    },
    "toggle": {
        "title": "复选/开关切换（TogglePattern），带回读当前态",
        "write": True, "risk": "medium", "needs_confirm": False,
        "params": _LOCATE_PARAMS,
        "success": "ToggleState 前后发生翻转",
    },
    "expand": {
        "title": "展开节点/下拉（ExpandCollapsePattern.Expand）",
        "write": True, "risk": "low", "needs_confirm": False,
        "params": _LOCATE_PARAMS,
        "success": "回读 ExpandCollapseState == 1（展开）",
    },
    "collapse": {
        "title": "折叠节点（ExpandCollapsePattern.Collapse）",
        "write": True, "risk": "low", "needs_confirm": False,
        "params": _LOCATE_PARAMS,
        "success": "回读 ExpandCollapseState == 0（折叠）",
    },
    "scroll_into": {
        "title": "滚动到可见（ScrollItemPattern.ScrollIntoView）",
        "write": False, "risk": "low", "needs_confirm": False,
        "params": _LOCATE_PARAMS,
        "success": "ScrollIntoView 调用成功；回读 offscreen/矩形",
    },
    "read": {
        "title": "读控件值/文本/状态（只读，不改状态）",
        "write": False, "risk": "low", "needs_confirm": False,
        "params": _LOCATE_PARAMS,
        "success": "返回 name/value/text/选中态/开关态",
    },
    "focus": {
        "title": "把键盘焦点交给目标控件（SetFocus）",
        "write": False, "risk": "low", "needs_confirm": False,
        "params": _LOCATE_PARAMS,
        "success": "SetFocus 调用成功；回读焦点控件身份",
    },
    "wait_for": {
        "title": "等控件出现（轮询定位，带超时）",
        "write": False, "risk": "low", "needs_confirm": False,
        "params": _LOCATE_PARAMS + [
            {"name": "timeout", "required": False, "type": "float", "default": 5.0,
             "help": "超时秒数，默认 5.0"},
        ],
        "success": "超时前定位到控件；否则 NOT_FOUND / WAIT_TIMEOUT",
    },
    "exists": {
        "title": "存在性查询（返回布尔，找不到不算报错）",
        "write": False, "risk": "low", "needs_confirm": False,
        "params": _LOCATE_PARAMS,
        "success": "data.exists 为 True/False；NOT_FOUND 不报错",
    },
}

# 既有 aiuia 命令行直通保留；首词命中这些命令名时走旧 cmdline 路径。
LEGACY_CMDS = {
    "info", "monitors", "apps", "snapshot", "find", "probe", "focusinfo",
    "keys", "type", "batch", "act",
}

SUB_VERB_NAMES = tuple(SUB_VERBS.keys())


# ---------------------------------------------------------------- 解析
def _tokenize(text: str) -> list[str]:
    """空白分词，尊重单/双引号包裹的空格；去掉外层引号。"""
    out: list[str] = []
    buf = ""
    quote: str | None = None
    for ch in text:
        if ch in ("'", '"'):
            if quote == ch:
                quote = None
            elif quote is None:
                quote = ch
            else:
                buf += ch
            continue
        if ch.isspace() and quote is None:
            if buf:
                out.append(buf)
                buf = ""
            continue
        buf += ch
    if buf:
        out.append(buf)
    return out


def _strip_quotes(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        return v[1:-1]
    return v


def parse_uia(rest: str) -> dict[str, Any]:
    """解析 ``uia`` 行尾部。

    返回：
      * 结构化：``{"sub": <子动词>, "args": {...}}``
      * 旧命令行直通：``{"sub": None, "cmdline": <原文>}``

    非法行抛 :class:`ProtocolError`（code=BAD_STEP / BAD_ARGS）。
    """
    rest = (rest or "").strip()
    if not rest:
        raise ProtocolError("BAD_ARGS", "uia 缺少子动词或命令行")

    head, _, tail = rest.partition(" ")
    head = head.strip().lower()
    if head in LEGACY_CMDS:
        return {"sub": None, "cmdline": rest}
    if head not in SUB_VERBS:
        raise ProtocolError(
            "BAD_STEP",
            f"未知 uia 子动词 {head!r}（支持: {' '.join(SUB_VERB_NAMES)}）")

    spec = SUB_VERBS[head]
    args: dict[str, Any] = {}
    last_key: str | None = None
    for tok in _tokenize(tail):
        if "=" in tok:
            k, v = tok.split("=", 1)
            k = k.strip().lower()
            v = _strip_quotes(v.strip())
            args[k] = v
            last_key = k
        elif last_key is not None:
            # 裸 token 拼到上一个值（值内空格）
            args[last_key] = f"{args[last_key]} {_strip_quotes(tok)}"
        else:
            raise ProtocolError("BAD_ARGS", f"uia {head} 无法解析参数 {tok!r}")

    for p in spec["params"]:
        name = p["name"]
        if p["required"] and not str(args.get(name) or ""):
            raise ProtocolError("BAD_ARGS", f"uia {head} 缺少必填参数 {name}")
        if name in args and p["type"] == "float":
            try:
                args[name] = float(args[name])
            except (TypeError, ValueError) as e:
                raise ProtocolError("BAD_ARGS", f"参数 {name} 必须是数字") from e

    # 定位参数：name / aid 至少一个
    if not (args.get("name") or args.get("aid")):
        raise ProtocolError("BAD_ARGS", f"uia {head} 需要 name 或 aid 定位")

    # select 的 option 落到定位名（列表项文本），避免双通道匹配
    if head == "select" and not args.get("name") and args.get("option"):
        args["name"] = args["option"]
    return {"sub": head, "args": args}


# ---------------------------------------------------------------- 桥接抽象
def _foreground_hwnd() -> int:
    try:
        return int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


class RealBridge:
    """真实桥接：委托 dp.uia_bridge；测试可注入桩实现。"""

    def resolve(self, hwnd: int, name: str | None, aid: str | None,
                ctype: str | None, timeout: float) -> dict[str, Any]:
        from . import uia_bridge
        return uia_bridge.resolve(hwnd, name=name, aid=aid, ctype=ctype,
                                  timeout=timeout)

    def act(self, hwnd: int, entry: dict[str, Any], op: str,
            value: str | None, timeout: float) -> dict[str, Any]:
        from . import uia_bridge
        args = ["act", "--hwnd", str(int(hwnd))]
        if entry.get("aid"):
            args += ["--aid", str(entry["aid"])]
        elif entry.get("name"):
            args += ["--name", str(entry["name"])]
        if entry.get("type"):
            args += ["--control-type", str(entry["type"])]
        args += ["--op", op]
        if value is not None:
            args += ["--value", str(value)]
        return uia_bridge.uia_args(args, timeout=timeout)

    def probe(self, hwnd: int, entry: dict[str, Any],
              timeout: float) -> dict[str, Any]:
        from . import uia_bridge
        return uia_bridge.probe(hwnd, name=entry.get("name"), aid=entry.get("aid"),
                                ctype=entry.get("type"), timeout=timeout)


# ---------------------------------------------------------------- 内部工具
def _resolve(bridge: Any, hwnd: int | None, a: dict[str, Any],
             timeout: float) -> dict[str, Any]:
    if hwnd is None:
        hwnd = _foreground_hwnd()
    return bridge.resolve(hwnd, name=a.get("name"), aid=a.get("aid"),
                           ctype=a.get("ctype"), timeout=timeout)


def _state(probe: dict[str, Any]) -> dict[str, Any]:
    st = (probe.get("data") or {}).get("state") or {}
    return {
        "value": st.get("value"),
        "toggleState": st.get("toggleState"),
        "isSelected": st.get("isSelected"),
        "ecState": st.get("expandCollapseState"),
        "text": st.get("text"),
    }


def _risky_hit(sub: str, a: dict[str, Any], entry_name: str | None,
                cfg: dict[str, Any]) -> str | None:
    words = (cfg.get("safety") or {}).get("hard_confirm") or []
    return safety.hard_confirm_hit(
        verb=sub,
        args={"value": a.get("value"), "option": a.get("option")},
        note=None, name=entry_name, cfg_words=words)


def _op_for(sub: str) -> str:
    if sub == "invoke":
        return "invoke"
    if sub == "set_text":
        return "set"
    if sub == "select":
        return "select"
    if sub == "toggle":
        return "toggle"
    if sub == "expand":
        return "expand"
    if sub == "collapse":
        return "collapse"
    if sub == "scroll_into":
        return "scroll"
    if sub == "focus":
        return "focus"
    raise ProtocolError("BAD_OP", f"子动词 {sub} 无对应桥接 op")


def _verify(sub: str, before: dict[str, Any], after: dict[str, Any],
            a: dict[str, Any]) -> tuple[bool, str | None, dict[str, Any]]:
    """动作后回读判据；返回 (ok, 失败码, readback)。"""
    rb: dict[str, Any] = {}
    if sub == "set_text":
        rb["value"] = after.get("value")
        target = str(a.get("value") or "").strip()
        got = str(after.get("value") or "").strip()
        return got == target, "VALUE_MISMATCH", rb
    if sub == "select":
        rb["isSelected"] = after.get("isSelected")
        return bool(after.get("isSelected")), "NOT_SELECTED", rb
    if sub == "toggle":
        rb["toggleState"] = after.get("toggleState")
        return (before.get("toggleState") != after.get("toggleState")), \
            "TOGGLE_NO_EFFECT", rb
    if sub == "expand":
        rb["ecState"] = after.get("ecState")
        return after.get("ecState") == 1, "EXPAND_NO_EFFECT", rb
    if sub == "collapse":
        rb["ecState"] = after.get("ecState")
        return after.get("ecState") == 0, "COLLAPSE_NO_EFFECT", rb
    # invoke / focus / scroll_into：模式调用成功即视为闭环，回读状态随附
    return True, None, rb


# ---------------------------------------------------------------- 主入口
def run(parsed: dict[str, Any], *, hwnd: int | None = None,
        confirm: bool = False, gate: Any = None, bridge: Any = None,
        cfg: dict[str, Any] | None = None, timeout: float = 25.0,
        sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """执行一个结构化 UIA 子动词，返回统一信封。

    参数：
      parsed: ``{"sub": <子动词>, "args": {...}}``（parse_uia 结构化结果）
      hwnd: 目标窗口句柄；None 取前台窗口
      confirm: 已有人工确认；未确认的高危/改数据动作返回 NEED_CONFIRM
      gate: 可选安全门对象（带 .check(action)）；拒绝返回 GATE_DENY
      bridge: 可注入桩桥接（自测用）
      cfg: 配置；缺省读 config
    """
    sub = parsed["sub"]
    a = parsed["args"]
    if sub not in SUB_VERBS:
        return envelope("uia.verbs", ok=False, code="BAD_STEP",
                        msg=f"未知 uia 子动词 {sub!r}")
    spec = SUB_VERBS[sub]
    bridge = bridge or RealBridge()
    cfg = cfg or load_config()
    t0 = time.perf_counter()

    def _done(env: dict[str, Any]) -> dict[str, Any]:
        env["ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return env

    # 1) 确认门：改数据域 + 高危词
    if spec["needs_confirm"]:
        hit = _risky_hit(sub, a, a.get("name"), cfg)
        if hit and not confirm:
            return _done(envelope(
                "uia.verbs", ok=False, code="NEED_CONFIRM",
                msg=f"目标「{a.get('name')}」命中高危词「{hit}」，需确认后执行"))
    if gate is not None:
        g = gate.check({"verb": "uia", "args": a, "risk": spec["risk"],
                        "note": f"uia {sub}"})
        if not g.get("allow", True):
            return _done(envelope(
                "uia.verbs", ok=False,
                code=g.get("code") or "GATE_DENY",
                msg=g.get("reason") or g.get("msg") or "安全门拒绝执行"))
        if g.get("need_confirm") and not confirm:
            return _done(envelope(
                "uia.verbs", ok=False, code="NEED_CONFIRM",
                msg="该动作需人工确认后执行"))

    # 2) 存在性查询（只读，找不到不算报错）
    if sub == "exists":
        r = _resolve(bridge, hwnd, a, timeout)
        if r.get("ok"):
            return _done(envelope(
                "uia.verbs", {"exists": True, "hit": r["data"]["hit"]}, ok=True))
        code = (r.get("error") or {}).get("code") or "NOT_FOUND"
        if code == "NOT_FOUND":
            return _done(envelope("uia.verbs", {"exists": False}, ok=True))
        return _done(envelope("uia.verbs", ok=False, code=code,
                              msg=(r.get("error") or {}).get("msg") or "定位失败"))

    # 3) 等待出现（轮询）
    if sub == "wait_for":
        return _done(_wait_for(bridge, hwnd, a, timeout, sleep))

    # 4) 定位：找不到控件 → NOT_FOUND，零动作
    r = _resolve(bridge, hwnd, a, timeout)
    if not r.get("ok"):
        return _done(envelope(
            "uia.verbs", ok=False,
            code=(r.get("error") or {}).get("code") or "NOT_FOUND",
            msg=(r.get("error") or {}).get("msg") or "定位不到控件"))
    entry = r["data"]["hit"]

    # 5) 只读：回读控件身份 + 模式状态，不改状态
    if sub == "read":
        pr = bridge.probe(hwnd, entry, timeout)
        return _done(envelope(
            "uia.verbs", {"target": entry, "probe": pr.get("data") or {}}, ok=True))

    # 6) 动作前状态（供前后对比）
    before = _state(bridge.probe(hwnd, entry, timeout))
    act_op = _op_for(sub)
    value = a.get("value") if sub == "set_text" else None
    call = bridge.act(hwnd, entry, act_op, value, timeout)
    if not call.get("ok"):
        return _done(envelope(
            "uia.verbs", ok=False,
            code=(call.get("error") or {}).get("code") or "ACT_FAIL",
            msg=(call.get("error") or {}).get("msg") or "语义动作执行失败"))

    after = _state(bridge.probe(hwnd, entry, timeout))
    ok, fail_code, rb = _verify(sub, before, after, a)
    if not ok:
        return _done(envelope(
            "uia.verbs", {"entry": entry, "before": before, "after": after,
                           "readback": rb},
            ok=False, code=fail_code,
            msg=f"动作后回读不符（{fail_code}），未作成功处理"))

    evidence = ["pattern_dispatched"]
    if sub in ("set_text", "select", "toggle", "expand", "collapse"):
        evidence.append("state_readback")
    return _done(envelope(
        "uia.verbs", {"sub": sub, "method": act_op, "entry": entry,
                      "before": before, "after": after, "readback": rb,
                      "evidence": evidence}, ok=True))


def _wait_for(bridge: Any, hwnd: int | None, a: dict[str, Any],
              timeout: float, sleep: Callable[[float], None]) -> dict[str, Any]:
    deadline = time.perf_counter() + max(0.1, float(a.get("timeout", 5.0)))
    last: dict[str, Any] = {}
    while True:
        r = _resolve(bridge, hwnd, a, timeout)
        if r.get("ok"):
            return envelope("uia.verbs", {"hit": r["data"]["hit"]}, ok=True)
        last = r
        if time.perf_counter() >= deadline:
            break
        sleep(0.3)
    code = (last.get("error") or {}).get("code") or "WAIT_TIMEOUT"
    return envelope("uia.verbs", ok=False, code=code,
                    msg="等待控件出现超时")
