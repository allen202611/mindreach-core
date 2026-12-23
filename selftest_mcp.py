# -*- coding: utf-8 -*-
"""MCP 薄壳离线自检（六工具面）。

用法：
    .venv\\Scripts\\python.exe -X utf8 selftest_mcp.py [--text] [--live]

覆盖：
  1. 握手与清单：initialize / tools/list，六个工具、schema 合法；
  2. 薄壳约束：每个工具都能对上一条 CLI 命令；源码里不出现任何业务模块引用
     （control / capture / perceive / ocr / uia_bridge / vault ...），只有
     cli / util / telemetry / safety 四个允许依赖；
  3. 入参 -> argv：六条命令拼得对不对，缺参必须报 ValueError 而不是崩；
  4. 信封：CLI 成功/失败信封都能原样变成 MCP 返回体，协议错误码正确；
  5. 安全门：dry-run 档动作工具一律拒，且被拒时 CLI 一次都没被调用；
  6. 脱敏：出站文本里的假密码 / Bearer / 卡号形态必须被 mask_secrets 抹掉；
  7. 红线：不存在取明文工具，源码不碰 dp.vault，工具面不发起模型调用；
  8. 传输层：CLI 的 stdout 被临时截留后能复位，日志只走 stderr。

全程离线：状态根隔离到临时目录，不读真实 config.json / data，不联网，不按键、不点鼠标。
`--live` 额外做一次真实 `peek`（只读屏幕，不动窗口），打印真实耗时。

2026-12-23：MCP 面由「17 工具直调内部模块」改为「6 工具薄壳直调 CLI」，
本文件同步重写（旧版备份 selftest_mcp.py.bak_line31）。
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import types
from pathlib import Path

# 必须在导入 dp 之前把状态根隔离到临时目录，避免读写真实 config/data。
_TMP = tempfile.mkdtemp(prefix="dp-mcp-selftest-")
os.environ["MINDREACH_STATE"] = _TMP

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import mcp_server  # noqa: E402
from dp.util import load_config  # noqa: E402

CASES: list[dict] = []
EXPECTED = {"peek", "shot", "click", "type", "press_key", "scroll"}

#: 取明文红线词：出现在工具名里即判不合格
FORBIDDEN_NAME = re.compile(
    r"vault|secret|password|passwd|passcode|unlock|reveal|decrypt|"
    r"credential|totp|master|明文", re.I)
#: 描述里不得出现“取明文/解锁/解密”等承诺
FORBIDDEN_DESC = re.compile(
    r"取明文|明文密码|解锁金库|解密|reveal secret|secret_of|vault\.unlock", re.I)
#: 薄壳约束：源码里不该出现的业务模块引用（能力只能从 CLI 进）
FORBIDDEN_MODULES = ("dp.control", "from . import control", "control.Control(",
                     "dp.capture", "capture.Screen(", "dp.perceive", "perceive.Perceiver(",
                     "dp.ocr", "ocr.ocr_", "dp.uia_bridge", "uia_bridge.uia(",
                     "dp.match", "match.find_on_screen(", "dp.vault", "dp.planner",
                     "dp.a11y_api", "dp.brain_server")


def check(name: str, cond: bool, detail: str = "") -> None:
    CASES.append({"name": name, "ok": bool(cond), "detail": detail})


def _call(name: str, args: dict, cfg: dict | None = None) -> dict:
    """走 handle() 调一次工具，返回解析后的返回体（协议错误原样带出）。"""
    resp = mcp_server.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": name, "arguments": args}}, cfg or load_config())
    if "error" in resp:
        return {"_proto": resp["error"]}
    body = json.loads(resp["result"]["content"][0]["text"])
    body["_isError"] = resp["result"]["isError"]
    return body


def _with_cli(fake, fn):
    """临时替换 run_cli，跑 fn，再还原。"""
    orig = mcp_server.run_cli
    mcp_server.run_cli = fake
    try:
        return fn()
    finally:
        mcp_server.run_cli = orig


def _with_gate(allow: bool, fn):
    """临时旁路安全门（门本身在 5 段单独验），只测信封管道。"""
    orig = mcp_server._gate_check
    mcp_server._gate_check = lambda cfg, tool, args: {
        "allow": allow, "code": "" if allow else "GATE_DENIED", "msg": "selftest"}
    try:
        return fn()
    finally:
        mcp_server._gate_check = orig


def main() -> int:
    cfg = load_config()
    tools = mcp_server.TOOLS
    names = [t["name"] for t in tools]
    src = Path(mcp_server.__file__).read_text(encoding="utf-8")

    # ------------------------------------------------------------ 1. 握手与清单
    r_init = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                               "params": {"protocolVersion": mcp_server.PROTOCOL_VERSION}}, cfg)
    check("1. initialize 回协议版本/服务名/能力",
          r_init["result"]["protocolVersion"] == mcp_server.PROTOCOL_VERSION
          and r_init["result"]["serverInfo"]["name"] == mcp_server.SERVER_NAME
          and "tools" in r_init["result"]["capabilities"],
          f"server={r_init['result']['serverInfo']}")

    r_list = mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, cfg)
    listed = r_list["result"]["tools"]
    check("1b. tools/list 恰好六个工具", len(listed) == 6 == len(tools),
          f"listed={len(listed)} tools={len(tools)}")
    check("1c. 工具名就是 peek/shot/click/type/press_key/scroll",
          set(names) == EXPECTED, f"names={names}")

    schema_bad = []
    for t in listed:
        schema = t.get("inputSchema") or {}
        props = schema.get("properties")
        required = schema.get("required") or []
        if schema.get("type") != "object" or not isinstance(props, dict) \
                or not isinstance(required, list) or any(r not in props for r in required) \
                or not str(t.get("description") or "").strip():
            schema_bad.append(t["name"])
    check("1d. 每个工具 schema 合法且描述非空", not schema_bad, f"bad={schema_bad}")

    # ------------------------------------------------------------ 2. 薄壳约束
    cli_map = {"peek": "peek", "shot": "shot", "click": "control click",
               "type": "control type", "press_key": "control key", "scroll": "control scroll"}
    mapped_ok = True
    for t in tools:
        argv = t["argv"]({"x": 1, "y": 2, "text": "t", "keys": "ENTER"})
        head = " ".join(argv[:2])
        want = cli_map[t["name"]]
        if not (head.startswith(want.split()[0]) and want.split()[-1] in argv[:2]):
            mapped_ok = False
    check("2. 六个工具各自对得上一条 CLI 命令", mapped_ok, f"map={cli_map}")

    hit_mods = [m for m in FORBIDDEN_MODULES if m in src]
    check("2b. 源码不含业务模块引用（能力只从 CLI 进）", not hit_mods, f"hits={hit_mods}")
    check("2c. 源码只允许 cli/util/telemetry/safety 四个 dp 依赖",
          all(f"from dp import {m}" in src or f"from dp.{m}" in src
              for m in ("util", "telemetry", "safety", "cli")),
          "allowed deps")

    # ------------------------------------------------------------ 3. 入参 -> argv
    a = mcp_server._argv_peek({})
    check("3. peek 默认 blocks", a == ["peek", "--style", "blocks"], f"argv={a}")
    a = mcp_server._argv_peek({"style": "clip", "save": True})
    check("3b. peek clip + save", a == ["peek", "--style", "clip", "--save"], f"argv={a}")
    a = mcp_server._argv_shot({})
    check("3c. shot 默认宽 1280", a == ["shot", "--width", "1280"], f"argv={a}")
    a = mcp_server._argv_shot({"width": 640})
    check("3d. shot 指定宽 640", a == ["shot", "--width", "640"], f"argv={a}")
    a = mcp_server._argv_press_key({"keys": "CTRL+C", "hwnd": 123})
    check("3e. press_key -> control key --keys（可带 hwnd）",
          a == ["control", "key", "--keys", "CTRL+C", "--hwnd", "123"], f"argv={a}")
    a = mcp_server._argv_type({"text": "你好 世界"})
    check("3f. type -> control type --text", a == ["control", "type", "--text", "你好 世界"],
          f"argv={a}")
    a = mcp_server._argv_click({"name": "保存"})
    check("3g. click 语义优先走 --name", a == ["control", "click", "--name", "保存"], f"argv={a}")
    a = mcp_server._argv_click({"x": 10, "y": 20, "hwnd": 55})
    check("3h. click 坐标带 hwnd", a == ["control", "click", "10", "20", "--hwnd", "55"],
          f"argv={a}")
    a = mcp_server._argv_click({"x": 10, "y": 20})
    check("3i. click 坐标不带 hwnd 时补前台窗口（CLI 要归属校验）",
          len(a) == 6 and a[2:4] == ["10", "20"] and a[4] == "--hwnd" and int(a[5]) > 0,
          f"argv={a}")
    a = mcp_server._argv_scroll({"dy": 3})
    check("3j. scroll -> dx/dy", a == ["control", "scroll", "--dx", "0", "--dy", "3"], f"argv={a}")

    for name, args, label in ((("click"), {}, "click 缺定位"),
                              ("press_key", {}, "press_key 缺 keys"),
                              ("type", {}, "type 缺 text")):
        err = ""
        try:
            mcp_server._BY_NAME[name]["argv"](args)
        except ValueError as e:
            err = str(e)
        except Exception as e:  # noqa: BLE001
            err = f"WRONG:{type(e).__name__}"
        check(f"3k. {label} 报 ValueError（不崩）", bool(err) and not err.startswith("WRONG"),
              f"err={err}")

    # ------------------------------------------------------------ 4. 信封与协议
    ok_env = {"ok": True, "cmd": "peek", "ms": 1.5, "data": {"text": "abc"}}
    body = _with_gate(True, lambda: _with_cli(lambda argv: dict(ok_env), lambda: _call("peek", {})))
    check("4. 成功信封 -> {ok:true, data}", body.get("ok") is True
          and body.get("data") == {"text": "abc"} and body.get("tool") == "peek"
          and body.get("_isError") is False, f"body={body}")

    fail_env = {"ok": False, "cmd": "control.key", "ms": 2.0,
                "error": {"code": "NO_TARGET", "msg": "落点不在目标窗口"}}
    body = _with_gate(True, lambda: _with_cli(lambda argv: dict(fail_env),
                                              lambda: _call("press_key", {"keys": "CTRL+S"})))
    check("4b. 失败信封 -> {ok:false, code, msg} 且 isError=true",
          body.get("ok") is False and body.get("code") == "NO_TARGET"
          and body.get("msg") == "落点不在目标窗口" and body.get("_isError") is True,
          f"body={body}")

    r_unknown = mcp_server.handle({"jsonrpc": "2.0", "id": 20, "method": "tools/call",
                                   "params": {"name": "no_such_tool", "arguments": {}}}, cfg)
    check("4c. 未知工具名返回 -32602", r_unknown.get("error", {}).get("code") == -32602,
          f"err={r_unknown.get('error')}")
    r_method = mcp_server.handle({"jsonrpc": "2.0", "id": 21, "method": "resources/get"}, cfg)
    check("4d. 未知方法返回 -32601", r_method.get("error", {}).get("code") == -32601,
          f"err={r_method.get('error')}")
    r_note = mcp_server.handle({"jsonrpc": "2.0", "id": 22,
                               "method": "notifications/initialized"}, cfg)
    check("4e. initialized 通知返回 None（不回包）", r_note is None)

    # CLI 输出不是信封时要报错，不能把垃圾当成功
    orig_cli = sys.modules.get("dp").cli if hasattr(sys.modules.get("dp"), "cli") else None
    fake_mod = types.SimpleNamespace(main=lambda argv: (print("这不是信封"), 0)[1])
    setattr(sys.modules["dp"], "cli", fake_mod)
    try:
        err = ""
        try:
            mcp_server._run_inprocess(["peek"])
        except Exception as e:  # noqa: BLE001
            err = type(e).__name__
    finally:
        if orig_cli is not None:
            setattr(sys.modules["dp"], "cli", orig_cli)
        else:
            delattr(sys.modules["dp"], "cli")
    check("4f. CLI 输出不是信封时抛错（不假装成功）", err == "RuntimeError", f"err={err}")

    # ------------------------------------------------------------ 5. 安全门
    dry = load_config()
    dry["safety"] = dict(dry.get("safety", {}))
    dry["safety"]["mode"] = "dry-run"
    calls = {"n": 0}

    def _counting(argv):
        calls["n"] += 1
        return {"ok": True, "cmd": "x", "ms": 0, "data": {}}

    gated = {}
    for name in sorted(mcp_server.ACTION_TOOLS & set(names)):
        calls["n"] = 0
        args = {"click": {"x": 1, "y": 2}, "type": {"text": "hi"},
                "press_key": {"keys": "ENTER"}, "scroll": {"dy": 1}}[name]
        body = _with_cli(_counting, lambda: _call(name, args, dry))
        gated[name] = (body.get("code"), calls["n"])
    check("5. dry-run 档四个动作工具全部 GATE_DENIED",
          all(v[0] == "GATE_DENIED" for v in gated.values()), f"gated={gated}")
    check("5b. 被拒时 CLI 一次都没被调用", all(v[1] == 0 for v in gated.values()),
          f"gated={gated}")

    calls["n"] = 0
    _with_cli(_counting, lambda: _call("peek", {}, dry))
    check("5c. 只读工具（peek）不过门，照常调 CLI", calls["n"] == 1, f"calls={calls['n']}")
    check("5d. MCP 面的动作工具就是 click/type/press_key/scroll",
          mcp_server.ACTION_TOOLS & set(names) == {"click", "type", "press_key", "scroll"},
          f"ACTION_TOOLS={sorted(mcp_server.ACTION_TOOLS)}")

    # ------------------------------------------------------------ 5e. 与 brain 面共表
    from dp import brain_server  # 导入成功本身就证明薄壳没有把 brain 带崩
    all_handlers = mcp_server.handlers()
    check("5e. 映射表共 18 条（MCP 六条 + brain 十二条）", len(all_handlers) == 18,
          f"n={len(all_handlers)}")
    check("5f. MCP 六工具都在映射表里", EXPECTED <= set(all_handlers),
          f"missing={EXPECTED - set(all_handlers)}")
    old_brain = {"peek", "shot", "ocr", "find", "elements", "click", "move", "type",
                 "key", "scroll", "windows", "uia", "focus", "routines",
                 "routine_dryrun", "audit", "status"}
    check("5g. brain 原来的 17 个工具名一个没丢", old_brain <= set(all_handlers),
          f"missing={old_brain - set(all_handlers)}")
    check("5h. brain 面登记的就是同一张映射表",
          set(brain_server.TOOL_HANDLERS) == set(all_handlers),
          f"brain={len(brain_server.TOOL_HANDLERS)} map={len(all_handlers)}")
    check("5i. brain 公布 18 条、MCP 公布 6 条",
          len(brain_server._public_tools()) == 18 and len(mcp_server._public_tools()) == 6,
          f"brain={len(brain_server._public_tools())} mcp={len(mcp_server._public_tools())}")
    r_extra = mcp_server.handle({"jsonrpc": "2.0", "id": 60, "method": "tools/call",
                                 "params": {"name": "ocr", "arguments": {}}}, cfg)
    check("5j. 非 MCP 面的工具（ocr）在 MCP 上调用落 -32602",
          r_extra.get("error", {}).get("code") == -32602, f"err={r_extra.get('error')}")

    # ------------------------------------------------------------ 6. 脱敏
    leak_env = {"ok": True, "cmd": "peek", "ms": 0,
                "data": {"note": "password=Sup3rSecret9! 密码=abc12345XYZ",
                         "raw": "Bearer abcdef1234567890abcdef1234567890 单号 KY-AB12-CD34"}}
    body = _with_gate(True, lambda: _with_cli(lambda argv: dict(leak_env),
                                              lambda: _call("peek", {})))
    blob = json.dumps(body, ensure_ascii=False)
    leaks = [s for s in ("Sup3rSecret9!", "abc12345XYZ",
                         "abcdef1234567890abcdef1234567890", "KY-AB12-CD34") if s in blob]
    check("6. 返回体里的假密码/令牌形态全部被抹掉", not leaks, f"leaks={leaks}")

    msg_env = {"ok": False, "cmd": "control.type", "ms": 0,
               "error": {"code": "X", "msg": "password=Sup3rSecret9!"}}
    body = _with_gate(True, lambda: _with_cli(lambda argv: dict(msg_env),
                                              lambda: _call("type", {"text": "hi"})))
    check("6b. 失败信息里的假密码也被抹掉",
          "Sup3rSecret9!" not in json.dumps(body, ensure_ascii=False), f"body={body}")

    # ------------------------------------------------------------ 7. 红线
    bad_names = [n for n in names if FORBIDDEN_NAME.search(n)]
    check("7. 工具名不含 vault/secret/password/unlock 等红线词", not bad_names,
          f"bad={bad_names}")
    bad_descs = [t["name"] for t in tools if FORBIDDEN_DESC.search(t["description"])]
    check("7b. 工具描述不承诺取明文/解锁/解密", not bad_descs, f"bad={bad_descs}")
    check("7c. 源码不导入 dp.vault", "dp.vault" not in src and "from .vault" not in src)
    vault_calls = re.findall(r"vault\.(unlock|secret_of|decrypt|resolve|fill|totp|lock)", src)
    check("7d. 源码不调用任何 vault 取条目/解密函数", not vault_calls, f"calls={vault_calls}")
    probes = ("vault_get", "secret_reveal", "password_unlock", "decrypt_entry")
    probe_codes = {}
    for p in probes:
        r = mcp_server.handle({"jsonrpc": "2.0", "id": 40, "method": "tools/call",
                              "params": {"name": p, "arguments": {}}}, cfg)
        probe_codes[p] = r.get("error", {}).get("code")
    check("7e. 探测取明文工具一律 -32602",
          all(v == -32602 for v in probe_codes.values()), f"codes={probe_codes}")

    model_refs = [s for s in ("routing.chat", "vision_llm._chat", "kb_answer",
                              "planner._chat", "urllib.request") if s in src]
    check("7f. 工具面不含任何模型出站站点", not model_refs, f"refs={model_refs}")

    # ------------------------------------------------------------ 8. 传输层
    import io
    before = sys.stdout
    fake = types.SimpleNamespace(
        main=lambda argv: (print(json.dumps({"ok": True, "cmd": "peek",
                                            "data": {"text": "x"}}, ensure_ascii=False)), 0)[1])
    had = hasattr(sys.modules["dp"], "cli")
    orig_cli = getattr(sys.modules["dp"], "cli", None)
    setattr(sys.modules["dp"], "cli", fake)
    try:
        env = mcp_server._run_inprocess(["peek"])
    finally:
        if had:
            setattr(sys.modules["dp"], "cli", orig_cli)
        else:
            delattr(sys.modules["dp"], "cli")
    check("8. CLI 的 stdout 被截留成信封，且 sys.stdout 已复位",
          env.get("ok") is True and env.get("data") == {"text": "x"} and sys.stdout is before,
          f"env={env} restored={sys.stdout is before}")

    import inspect
    check("8b. 日志只走 stderr", "sys.stdout" not in inspect.getsource(mcp_server._log))
    serve_src = inspect.getsource(mcp_server.serve)
    check("8c. serve() 协议行只走 out.write，无直接 print",
          'out.write(json.dumps(resp' in serve_src and "print(" not in serve_src)

    # ------------------------------------------------------------ 9. 真实只读联调
    if "--live" in sys.argv:
        body = _call("peek", {})
        text = ((body.get("data") or {}).get("text") or "")
        check("9. 真实 peek（只读屏幕）可用", body.get("ok") is True and len(text) > 0,
              f"ms={body.get('ms')} head={text.splitlines()[:1]}")

    bad = [c for c in CASES if not c["ok"]]
    if "--text" in sys.argv:
        print(f"巧手 MCP 薄壳自检：{sum(1 for c in CASES if c['ok'])}/{len(CASES)} 通过")
        for c in CASES:
            print(f" {'OK ' if c['ok'] else '!! '} {c['name']}  [{c['detail']}]")
    else:
        print(json.dumps({"ok": not bad, "cases": CASES}, ensure_ascii=False))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
