# -*- coding: utf-8 -*-
"""uia_verbs 离线自检：桩 UI 树，不碰真实窗口、不联网、不动鼠标。

覆盖：
  ① 每个子动词的成功桩（假 UI 树/桩控件）；
  ② 每个子动词的 NOT_FOUND 负例（零动作、返回码正确、不抛异常）；
  ③ 参数缺失/类型错 → 明确错误码；
  ④ read/exists 不改状态；
  ⑤ set_text/select 走确认门（拒绝时零动作）；
  ⑥ parse_line 对全部新子动词可解析，未知子动词报 BAD_STEP 不崩。

跑法：
  .venv\\Scripts\\python.exe -X utf8 selftest_uia_verbs.py
退出码：0 全过；1 有失败。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import planner, uia_verbs  # noqa: E402
from dp.uia_verbs import SUB_VERBS, ProtocolError, parse_uia, run  # noqa: E402

# ---------------------------------------------------------------- 桩实现
MUTATING_OPS = {"invoke", "set", "select", "toggle", "expand", "collapse"}


class FakeBridge:
    """假 UIA 树：store 按名字索引；actions 记录已执行动作。"""

    def __init__(self, store: dict | None = None):
        self.store = store or {}
        self.actions: list[tuple] = []
        # resolve 脚本：先抛 NOT_FOUND 几次再命中（供 wait_for 用）
        self.resolve_queue: list[str] = []

    def _match(self, name: str | None, aid: str | None):
        for key, el in self.store.items():
            if aid and el.get("aid") == aid:
                return key, el
            if name and name in key:
                return key, el
        return None, None

    def resolve(self, hwnd, name, aid, ctype, timeout):
        if self.resolve_queue:
            nxt = self.resolve_queue.pop(0)
            if nxt == "miss":
                return {"ok": False, "error": {"code": "NOT_FOUND", "msg": "no element"}}
        key, el = self._match(name, aid)
        if el is None:
            return {"ok": False, "error": {"code": "NOT_FOUND", "msg": "no element"}}
        return {"ok": True, "data": {"hit": {"name": key, **el}}}

    def act(self, hwnd, entry, op, value, timeout):
        name = entry.get("name")
        self.actions.append(("act", op, name, value))
        el = self.store.get(name)
        if el is None:
            return {"ok": False, "error": {"code": "NOT_FOUND", "msg": "no element"}}
        if op == "invoke":
            el["invoked"] = True
        elif op == "set":
            el["value"] = value
        elif op == "select":
            el["selected"] = True
        elif op == "toggle":
            el["toggle"] = 1 if el.get("toggle", 0) == 0 else 0
        elif op == "expand":
            el["ec"] = 1
        elif op == "collapse":
            el["ec"] = 0
        elif op in ("scroll", "focus"):
            el[op] = True
        return {"ok": True, "data": {"op": op, "target": entry}}

    def probe(self, hwnd, entry, timeout):
        el = self.store.get(entry.get("name"))
        if el is None:
            return {"ok": False, "error": {"code": "NOT_FOUND", "msg": "no element"}}
        return {"ok": True, "data": {"state": {
            "value": el.get("value", ""),
            "toggleState": el.get("toggle", 0),
            "isSelected": el.get("selected", False),
            "expandCollapseState": el.get("ec", 0),
            "text": el.get("text", ""),
        }}}


def _store_default() -> dict:
    return {
        "确定": {"aid": None, "type": "Button", "value": "", "selected": False,
                 "toggle": 0, "ec": 0, "text": ""},
        "搜索框": {"aid": "Edit1", "type": "Edit", "value": "", "selected": False,
                  "toggle": 0, "ec": 0, "text": ""},
        "简体中文": {"aid": None, "type": "ListItem", "value": "", "selected": False,
                     "toggle": 0, "ec": 0, "text": ""},
        "通知横幅": {"aid": None, "type": "CheckBox", "value": "", "selected": False,
                    "toggle": 0, "ec": 0, "text": ""},
        "文件菜单": {"aid": None, "type": "MenuItem", "value": "", "selected": False,
                   "toggle": 0, "ec": 0, "text": ""},
        "此电脑": {"aid": None, "type": "TreeItem", "value": "", "selected": False,
                 "toggle": 0, "ec": 1, "text": ""},
    }


def _parsed(sub: str, **kw) -> dict:
    return {"sub": sub, "args": kw}


def main() -> int:
    checks: dict[str, bool] = {}
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = ""):
        checks[name] = ok
        if not ok:
            failures.append(f"{name}: {detail}")

    # ① 成功桩
    bridge = FakeBridge(_store_default())
    r = run(_parsed("invoke", name="确定"), bridge=bridge, cfg={})
    check("invoke.ok", r["ok"], str(r))
    check("invoke.action", ("act", "invoke", "确定", None) in bridge.actions)

    bridge = FakeBridge(_store_default())
    r = run(_parsed("set_text", name="搜索框", value="你好世界"), bridge=bridge, cfg={})
    check("set_text.ok", r["ok"], str(r))
    check("set_text.readback", r.get("data", {}).get("after", {}).get("value") == "你好世界",
          str(r))

    bridge = FakeBridge(_store_default())
    r = run(_parsed("select", name="简体中文", option="简体中文"), bridge=bridge, cfg={})
    check("select.ok", r["ok"], str(r))
    check("select.selected", r.get("data", {}).get("after", {}).get("isSelected") is True)

    bridge = FakeBridge(_store_default())
    r = run(_parsed("toggle", name="通知横幅"), bridge=bridge, cfg={})
    check("toggle.ok", r["ok"], str(r))
    check("toggle.flip", r.get("data", {}).get("after", {}).get("toggleState") == 1)

    bridge = FakeBridge(_store_default())
    r = run(_parsed("expand", name="文件菜单"), bridge=bridge, cfg={})
    check("expand.ok", r["ok"], str(r))
    check("expand.state", r.get("data", {}).get("after", {}).get("ecState") == 1)

    bridge = FakeBridge(_store_default())
    r = run(_parsed("collapse", name="此电脑"), bridge=bridge, cfg={})
    check("collapse.ok", r["ok"], str(r))
    check("collapse.state", r.get("data", {}).get("after", {}).get("ecState") == 0)

    bridge = FakeBridge(_store_default())
    r = run(_parsed("scroll_into", name="文件菜单"), bridge=bridge, cfg={})
    check("scroll_into.ok", r["ok"], str(r))

    bridge = FakeBridge(_store_default())
    r = run(_parsed("read", name="搜索框"), bridge=bridge, cfg={})
    check("read.ok", r["ok"], str(r))
    check("read.no_mutation",
          all(a[1] not in MUTATING_OPS for a in bridge.actions), str(bridge.actions))

    bridge = FakeBridge(_store_default())
    r = run(_parsed("focus", name="确定"), bridge=bridge, cfg={})
    check("focus.ok", r["ok"], str(r))

    # wait_for：先 miss 两次再命中
    bridge = FakeBridge(_store_default())
    bridge.resolve_queue = ["miss", "miss"]
    r = run(_parsed("wait_for", name="确定", timeout=2.0), bridge=bridge,
            cfg={}, sleep=lambda _: None)
    check("wait_for.ok", r["ok"], str(r))

    bridge = FakeBridge(_store_default())
    r = run(_parsed("exists", name="确定"), bridge=bridge, cfg={})
    check("exists.present", r["ok"] and r["data"].get("exists") is True, str(r))
    bridge = FakeBridge(_store_default())
    r = run(_parsed("exists", name="不存在的控件"), bridge=bridge, cfg={})
    check("exists.absent", r["ok"] and r["data"].get("exists") is False, str(r))

    # ② NOT_FOUND 负例：零动作、错误码、不抛异常
    not_found_verbs = ["invoke", "set_text", "select", "toggle", "expand", "collapse",
                       "scroll_into", "read", "focus", "wait_for"]
    for v in not_found_verbs:
        bridge = FakeBridge({})  # 空树 → resolve 必 NOT_FOUND
        try:
            r = run(_parsed(v, name="幽灵控件", value="x", option="x", timeout=1.0),
                    bridge=bridge, cfg={}, sleep=lambda _: None)
            code = (r.get("error") or {}).get("code") or (r.get("data") or {}).get("code")
            check(f"nf.{v}.ok_false", not r["ok"], str(r))
            check(f"nf.{v}.code", code in ("NOT_FOUND", "WAIT_TIMEOUT", "NOT_FOUND"),
                  f"code={code}")
            check(f"nf.{v}.zero_action", len(bridge.actions) == 0, str(bridge.actions))
        except Exception as e:  # noqa: BLE001
            check(f"nf.{v}.no_raise", False, f"{type(e).__name__}: {e}")

    # ③ 参数缺失 / 类型错（planner.parse_line 把 ProtocolError 包成 ValueError，
    #    错误码保留在消息前缀里）
    def _code_of(e: Exception) -> str:
        return str(e).split(":", 1)[0]

    def _expect_code(line: str, code: str):
        try:
            parse_line(line)
            check(f"args.{code}", False, "未抛错")
        except ValueError as e:
            check(f"args.{code}", _code_of(e) == code, f"{_code_of(e)} != {code}")

    def parse_line(line: str):
        return planner.parse_line(line)

    _expect_code("uia set_text name=搜索框", "BAD_ARGS")          # 缺 value
    _expect_code("uia select name=简中", "BAD_ARGS")              # 缺 option
    _expect_code("uia wait_for 确定 timeout=abc", "BAD_ARGS")    # 类型错/裸 token
    _expect_code("uia invoke", "BAD_ARGS")                         # 缺定位
    # 未知子动词 → BAD_STEP
    try:
        parse_line("uia frobnicate name=x")
        check("args.BAD_STEP", False, "未抛错")
    except ValueError as e:
        check("args.BAD_STEP", _code_of(e) == "BAD_STEP", _code_of(e))

    # ④ read/exists 不改状态（在桩上已覆盖；再断言 store 未被写）
    bridge = FakeBridge(_store_default())
    before = {k: dict(v) for k, v in bridge.store.items()}
    run(_parsed("read", name="搜索框"), bridge=bridge, cfg={})
    run(_parsed("exists", name="确定"), bridge=bridge, cfg={})
    check("readonly.store_unchanged", bridge.store == before, str(bridge.store))

    # ⑤ 确认门：拒绝时零动作
    bridge = FakeBridge(_store_default())
    # 高危词（删除）→ 未确认 NEED_CONFIRM，零动作
    r = run(_parsed("set_text", name="删除文件", value="x"), bridge=bridge, cfg={})
    check("gate.need_confirm", not r["ok"] and r["error"]["code"] == "NEED_CONFIRM", str(r))
    check("gate.zero_action", len(bridge.actions) == 0, str(bridge.actions))

    class DenyGate:
        def check(self, action):
            return {"allow": False, "reason": "测试门拒绝"}

    bridge = FakeBridge(_store_default())
    r = run(_parsed("select", name="简体中文", option="简体中文"), bridge=bridge,
            gate=DenyGate(), cfg={})
    check("gate.deny", not r["ok"] and r["error"]["code"] == "GATE_DENY", str(r))
    check("gate.deny.zero_action", len(bridge.actions) == 0, str(bridge.actions))

    class ConfirmGate:
        def check(self, action):
            return {"allow": True, "need_confirm": True}

    bridge = FakeBridge(_store_default())
    r = run(_parsed("set_text", name="搜索框", value="你好"), bridge=bridge,
            gate=ConfirmGate(), cfg={})
    check("gate.need_confirm2", not r["ok"] and r["error"]["code"] == "NEED_CONFIRM", str(r))
    check("gate.need_confirm2.zero", len(bridge.actions) == 0, str(bridge.actions))

    # ⑥ parse_line：全部子动词可解析；旧命令行直通
    for sub in SUB_VERBS:
        line = f"uia {sub} name=测试控件"
        if sub == "set_text":
            line = f"uia {sub} name=测试控件 value=abc"
        elif sub == "select":
            line = f"uia {sub} name=测试控件 option=abc"
        elif sub == "wait_for":
            line = f"uia {sub} name=测试控件 timeout=3"
        got = planner.parse_line(line)
        check(f"parse.{sub}", got["verb"] == "uia" and got["args"]["sub"] == sub,
              f"{line} -> {got}")

    legacy = planner.parse_line("uia find name=确定")
    check("parse.legacy", legacy["args"].get("cmdline") == "find name=确定", str(legacy))

    # 汇总
    total = len(checks)
    passed = sum(1 for v in checks.values() if v)
    print(f"自测通过 {passed}/{total}")
    if failures:
        print("FAIL:")
        for f in failures:
            print(" -", f)
        return 1
    print("selftest_uia_verbs passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
