# -*- coding: utf-8 -*-
"""MCP 薄壳：把巧手的「看」和「手」六个动作，借 CLI 同一份实现暴露给外部大脑。

定位（2026-12-23 定稿）
--------------------
巧手的能力面**只有一套**：`python -m dp.cli <命令>`（同一份代码、同一个权限闸）。
本文件不实现任何业务逻辑，只做三件事：

1. 把 MCP 工具入参翻译成 CLI 命令行（`_ARGV` 表）；
2. 调 CLI 入口，取回它那一个 JSON 信封（`run_cli`）；
3. 动作类工具先过安全门（`_gate_check`），出站前统一脱敏（`_mask_deep`）。

所以 MCP 面永远追得上 CLI：CLI 改了什么，这里不用跟第二份实现。反过来，
MCP 面上少了什么能力，去 CLI 里找，那里是全集。

MCP 面只公布六个工具（够驱动一台电脑，也不制造第二套 API）：

    peek       看屏幕（紧凑字符视图，先看再动）
    shot       整屏截图（给有视觉能力的模型读图）
    click      点（语义优先：name/aid/ref，坐标垫底）
    type       输入文字（中文走 Unicode SendInput）
    press_key  按组合键（CTRL+S / ALT+TAB / CTRL+C）——单手用户的关键一项
    scroll     滚动

映射表里另有 12 条（ocr/find/elements/move/key/windows/uia/focus/routines/
routine_dryrun/audit/status），只给 HTTP 侧的 brain 面用（`handlers()`），
MCP 面不公布——能力全集始终是 CLI，不是这里。

传输层是 MCP 的 stdio 约定：一行一条 JSON-RPC 2.0，UTF-8，stdout 只走协议，
调试信息一律 stderr。

启动：
    python -m dp.mcp_server
环境变量：
    QS_MCP_SUBPROC=1   改走子进程调 CLI（默认同进程直调，省掉每次约 0.4s 的解释器启动）
"""
from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dp.util import VERSION, load_config, dpi_aware  # noqa: E402
from dp.telemetry import mask_secrets  # noqa: E402

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "qiaoshou"  # 历史标识，勿改（改了会断链）：MCP 服务名


def _log(msg: str) -> None:
    print(f"[qiaoshou-mcp] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- CLI 调用层
def _parse_envelope(text: str) -> dict:
    """CLI 的 stdout 末尾一行就是信封；拿不到就明确报错，不猜。"""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    for ln in reversed(lines):
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            env = json.loads(ln)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(env, dict) and "ok" in env:
            return env
    raise RuntimeError("CLI 没有输出 JSON 信封（stdout 末尾没有合法信封行）")


def _run_inprocess(argv: list[str]) -> dict:
    """同进程调 CLI 入口：把 stdout 临时截走，只留它自己的信封。

    截走的只有 CLI 自己的输出，`serve()` 手里握着的 stdout 引用不受影响，
    所以协议行的写入始终干净。
    """
    from dp import cli  # 迟导入：MCP 握手不需要拖进整条 CLI 依赖链

    buf = io.StringIO()
    old = sys.stdout
    sys.stdout = buf
    try:
        cli.main(list(argv))
    finally:
        sys.stdout = old
    env = _parse_envelope(buf.getvalue())
    env.setdefault("cmd", argv[0] if argv else "")
    return env


def _run_subprocess(argv: list[str]) -> dict:
    """子进程调 CLI：隔离更硬（CLI 崩了不带走 MCP 服务），代价是每次多约 0.4s 启动。"""
    cmd = [sys.executable, "-X", "utf8", "-m", "dp.cli", *argv]
    p = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=180)
    return _parse_envelope(p.stdout)


def run_cli(argv: list[str]) -> dict:
    """唯一的门：MCP 的所有能力都从这里进 CLI。"""
    if os.environ.get("QS_MCP_SUBPROC", "").strip() in ("1", "true", "yes"):
        return _run_subprocess(argv)
    return _run_inprocess(argv)


def _foreground_hwnd() -> int:
    import ctypes
    return int(ctypes.windll.user32.GetForegroundWindow())


def _split_cmdline(raw: str) -> list[str]:
    """把一条命令行拆成 argv；Windows 路径的反斜杠不能被当转义吃掉。"""
    parts = shlex.split(str(raw or ""), posix=False)
    return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"') else p
            for p in parts]


# ---------------------------------------------------------------- 入参 -> CLI 命令行
#: 六个工具各自的 argv 构造器。只做参数搬运，不做判断、不碰业务。
def _argv_peek(a: dict) -> list[str]:
    argv = ["peek", "--style", str(a.get("style") or "blocks")]
    if a.get("save"):
        argv.append("--save")
    return argv


def _argv_shot(a: dict) -> list[str]:
    return ["shot", "--width", str(int(a.get("width") or 1280))]


def _argv_click(a: dict) -> list[str]:
    name, aid, ref = a.get("name"), a.get("aid"), a.get("ref")
    x, y = a.get("x"), a.get("y")
    if not any((name, aid, ref)) and (x is None or y is None):
        raise ValueError("需要 name/aid/ref 之一，或同时给 x 和 y")
    argv = ["control", "click"]
    if name or aid or ref:
        for k, v in (("name", name), ("aid", aid), ("ref", ref)):
            if v:
                argv += [f"--{k}", str(v)]
    else:
        argv += [str(int(x)), str(int(y))]
    # 坐标点击必须带目标窗口：CLI 要校验落点归属（不给 hwnd 一律 NO_TARGET）。
    hwnd = a.get("hwnd")
    if hwnd is None and not (name or aid or ref):
        hwnd = _foreground_hwnd()
    if hwnd:
        argv += ["--hwnd", str(int(hwnd))]
    if a.get("contains"):
        argv.append("--contains")
    if a.get("button"):
        argv += ["--button", str(a["button"])]
    if a.get("wait") is not None:
        argv += ["--wait", str(float(a["wait"]))]
    if a.get("dry_run"):
        argv.append("--dry-run")
    return argv


def _argv_type(a: dict) -> list[str]:
    text = a.get("text")
    if text is None:
        raise ValueError("缺少 text")
    argv = ["control", "type", "--text", str(text)]
    if a.get("hwnd"):
        argv += ["--hwnd", str(int(a["hwnd"]))]
    return argv


def _argv_press_key(a: dict) -> list[str]:
    keys = str(a.get("keys") or "").strip()
    if not keys:
        raise ValueError("缺少 keys（如 CTRL+S、ALT+TAB）")
    argv = ["control", "key", "--keys", keys]
    if a.get("hwnd"):
        argv += ["--hwnd", str(int(a["hwnd"]))]
    return argv


def _argv_scroll(a: dict) -> list[str]:
    return ["control", "scroll",
            "--dx", str(int(a.get("dx") or 0)),
            "--dy", str(int(a.get("dy") or 0))]


# --- 以下 12 条不进 MCP 面，只给 brain HTTP 面（handlers()）复用同一套映射 ---
def _rect_arg(a: dict) -> list[str]:
    rect = a.get("rect")
    if not rect:
        return []
    return ["--rect", ",".join(str(int(v)) for v in rect)]


def _argv_ocr(a: dict) -> list[str]:
    argv = ["ocr"] + _rect_arg(a)
    if a.get("image"):
        argv += ["--image", str(a["image"])]
    if a.get("lang"):
        argv += ["--lang", str(a["lang"])]
    if a.get("grep"):
        argv += ["--grep", str(a["grep"])]
    if a.get("scale") is not None:
        argv += ["--scale", str(float(a["scale"]))]
    if a.get("max_width") is not None:
        argv += ["--max-width", str(int(a["max_width"]))]
    return argv


def _argv_find(a: dict) -> list[str]:
    if not a.get("template"):
        raise ValueError("缺少 template（模板 PNG 绝对路径）")
    argv = ["find", "--template", str(a["template"])] + _rect_arg(a)
    if a.get("threshold") is not None:
        argv += ["--threshold", str(float(a["threshold"]))]
    if a.get("max") is not None:
        argv += ["--max", str(int(a["max"]))]
    return argv


def _argv_elements(a: dict) -> list[str]:
    argv = ["elements"]
    if a.get("hwnd"):
        argv += ["--hwnd", str(int(a["hwnd"]))]
    if a.get("filter"):
        argv += ["--filter", str(a["filter"])]
    if a.get("depth") is not None:
        argv += ["--depth", str(int(a["depth"]))]
    if a.get("limit") is not None:
        argv += ["--limit", str(int(a["limit"]))]
    return argv


def _argv_move(a: dict) -> list[str]:
    if a.get("x") is None or a.get("y") is None:
        raise ValueError("需要 x 和 y")
    return ["control", "move", str(int(a["x"])), str(int(a["y"]))]


def _argv_windows(a: dict) -> list[str]:
    argv = ["control", "windows"]
    if a.get("filter"):
        argv += ["--filter", str(a["filter"])]
    return argv


def _argv_uia(a: dict) -> list[str]:
    raw = str(a.get("cmdline") or "").strip()
    if not raw:
        raise ValueError("缺少 cmdline")
    argv = ["uia"]
    if a.get("timeout") is not None:
        argv += ["--timeout", str(float(a["timeout"]))]
    return argv + _split_cmdline(raw)


def _argv_focus(a: dict) -> list[str]:
    if not a.get("hwnd"):
        raise ValueError("需要 hwnd（先用 windows 或 elements 拿到句柄）")
    return ["control", "focus", "--hwnd", str(int(a["hwnd"]))]


def _argv_routines(a: dict) -> list[str]:
    return ["routine", "list"]


def _argv_routine_show(a: dict) -> list[str]:
    rid = str(a.get("id") or "").strip()
    if not rid:
        raise ValueError("缺少 id（剧本标识）")
    return ["routine", "show", rid]


def _argv_audit(a: dict) -> list[str]:
    kind = str(a.get("kind") or "report").lower()
    if kind in ("longtail", "long_tail"):
        kind = "longtail"
    if kind not in ("report", "fails", "longtail", "variants"):
        raise ValueError(f"未知审计类别 {kind}；可选 report/fails/longtail/variants")
    return ["telemetry", kind, "--days", str(int(a.get("days") or 7)),
            "--limit", str(int(a.get("limit") or 30))]


def _argv_status(a: dict) -> list[str]:
    return ["snapshot"]


# ---------------------------------------------------------------- 工具清单
def _handler(name: str, builder):
    """处理器只做两件事：拼 argv、套信封。返回 data 已是 CLI 的 data。"""

    def _h(cfg: dict, args: dict) -> dict:
        env = run_cli(builder(args))
        # 脱敏放在这里：MCP 面与 brain 面都经过同一个处理器，一处生效两处安全。
        return _mask_deep(_payload(name, env))

    _h.__tool__ = name
    return _h


def _payload(tool: str, env: dict) -> dict:
    """CLI 信封 -> MCP 返回体。形状固定：成功给 data，失败给 code/msg。"""
    out = {"ok": bool(env.get("ok")), "tool": tool,
           "cmd": env.get("cmd") or "", "ms": env.get("ms")}
    if out["ok"]:
        out["data"] = env.get("data")
        return out
    err = env.get("error") or {}
    out["code"] = str(err.get("code") or "CLI_FAILED")
    out["msg"] = str(err.get("msg") or err.get("message") or "")
    return out


TOOLS = [
    {"name": "peek", "argv": _argv_peek, "action": False,
     "description": "看一眼屏幕，返回紧凑字符视图。先看再动，成本最低。",
     "inputSchema": {"type": "object", "properties": {
         "style": {"type": "string", "enum": ["blocks", "clip"],
                   "description": "blocks=12x8 粗看，clip=32x18 细看"},
         "save": {"type": "boolean", "description": "顺带存一张缩略图并返回路径"}}}},
    {"name": "shot", "argv": _argv_shot, "action": False,
     "description": "抓一张整屏 PNG 并返回本地路径，供有视觉能力的模型读图。",
     "inputSchema": {"type": "object", "properties": {
         "width": {"type": "integer", "description": "目标宽度，默认 1280"}}}},
    {"name": "click", "argv": _argv_click, "action": True,
     "description": "点击。语义优先：先给 name/aid/ref（无障碍树），坐标 x/y 垫底且必须带 hwnd。",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "控件名（精确或包含）"},
         "aid": {"type": "string", "description": "控件标识"},
         "ref": {"type": "string", "description": "elements 给出的引用号，如 e01"},
         "x": {"type": "integer"}, "y": {"type": "integer"},
         "hwnd": {"type": "integer", "description": "目标窗口；坐标点击不填则用前台窗口"},
         "contains": {"type": "boolean", "description": "名称用包含匹配"},
         "button": {"type": "string", "enum": ["left", "right"]},
         "wait": {"type": "number", "description": "回读等待秒数，默认 2"},
         "dry_run": {"type": "boolean", "description": "只报告会点哪里，不动手"}}}},
    {"name": "type", "argv": _argv_type, "action": True,
     "description": "输入文本（支持中文，走 Unicode SendInput）。",
     "inputSchema": {"type": "object", "required": ["text"], "properties": {
         "text": {"type": "string"},
         "hwnd": {"type": "integer", "description": "先聚焦该窗口再输入"}}}},
    {"name": "press_key", "argv": _argv_press_key, "action": True,
     "description": "按组合键，如 CTRL+C、CTRL+V、CTRL+S、ALT+TAB、ENTER。单手替代就靠这个。",
     "inputSchema": {"type": "object", "required": ["keys"], "properties": {
         "keys": {"type": "string", "description": "组合键，用 + 连接"},
         "hwnd": {"type": "integer", "description": "先聚焦该窗口再按键"}}}},
    {"name": "scroll", "argv": _argv_scroll, "action": True,
     "description": "滚轮，dy>0 向上。",
     "inputSchema": {"type": "object", "properties": {
         "dx": {"type": "integer"}, "dy": {"type": "integer"}}}},
]

#: MCP 面公布的就是上面这六个工具（薄壳的正脸）
MCP_TOOLS = TOOLS
for _t in MCP_TOOLS:
    _t["mcp"] = True

#: 只给 HTTP brain 面用的 12 条：同一套「argv -> CLI」，不另写实现。
#: 名字沿用 brain 原有口径（key 与 MCP 的 press_key 同一条 CLI 命令）。
_EXTRA_TOOLS = [
    {"name": "ocr", "argv": _argv_ocr, "action": False, "mcp": False,
     "description": "识别屏幕（或指定图片）上的文字，返回文本与每行矩形。",
     "inputSchema": {"type": "object", "properties": {
         "rect": {"type": "array", "items": {"type": "integer"}},
         "image": {"type": "string"}, "lang": {"type": "string"},
         "grep": {"type": "string"}, "scale": {"type": "number"},
         "max_width": {"type": "integer"}}}},
    {"name": "find", "argv": _argv_find, "action": False, "mcp": False,
     "description": "模板匹配：按一张模板 PNG 在屏幕上找相同图形。",
     "inputSchema": {"type": "object", "required": ["template"], "properties": {
         "template": {"type": "string"}, "rect": {"type": "array", "items": {"type": "integer"}},
         "threshold": {"type": "number"}, "max": {"type": "integer"}}}},
    {"name": "elements", "argv": _argv_elements, "action": False, "mcp": False,
     "description": "枚举窗口的 UIA 元素树，拿 name/aid/rect。",
     "inputSchema": {"type": "object", "properties": {
         "hwnd": {"type": "integer"}, "filter": {"type": "string"},
         "depth": {"type": "integer"}, "limit": {"type": "integer"}}}},
    {"name": "move", "argv": _argv_move, "action": True, "mcp": False,
     "description": "把鼠标移到绝对坐标（虚拟桌面物理像素）。",
     "inputSchema": {"type": "object", "required": ["x", "y"], "properties": {
         "x": {"type": "integer"}, "y": {"type": "integer"}}}},
    {"name": "key", "argv": _argv_press_key, "action": True, "mcp": False,
     "description": "按组合键（brain 面沿用旧名；等价 MCP 的 press_key）。",
     "inputSchema": {"type": "object", "required": ["keys"], "properties": {
         "keys": {"type": "string"}, "hwnd": {"type": "integer"}}}},
    {"name": "windows", "argv": _argv_windows, "action": False, "mcp": False,
     "description": "列出窗口（hwnd/pid/exe/title/rect）。",
     "inputSchema": {"type": "object", "properties": {
         "filter": {"type": "string"}}}},
    {"name": "uia", "argv": _argv_uia, "action": False, "mcp": False,
     "description": "透传 aiuia 命令行（snapshot/find/act/batch/info/monitors/apps）。",
     "inputSchema": {"type": "object", "required": ["cmdline"], "properties": {
         "cmdline": {"type": "string"}, "timeout": {"type": "number"}}}},
    {"name": "focus", "argv": _argv_focus, "action": True, "mcp": False,
     "description": "按句柄聚焦窗口（动作类，需过安全门）。",
     "inputSchema": {"type": "object", "required": ["hwnd"], "properties": {
         "hwnd": {"type": "integer"}}}},
    {"name": "routines", "argv": _argv_routines, "action": False, "mcp": False,
     "description": "列出本机剧本（只读）。",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "routine_dryrun", "argv": _argv_routine_show, "action": False, "mcp": False,
     "description": "剧本计划预览（routine show，只读，绝不执行）。",
     "inputSchema": {"type": "object", "required": ["id"], "properties": {
         "id": {"type": "string"}}}},
    {"name": "audit", "argv": _argv_audit, "action": False, "mcp": False,
     "description": "审计查询（只读、脱敏）：报告/失败聚类/长尾/说法变体。",
     "inputSchema": {"type": "object", "properties": {
         "kind": {"type": "string", "enum": ["report", "fails", "longtail", "variants"]},
         "days": {"type": "integer"}, "limit": {"type": "integer"}}}},
    {"name": "status", "argv": _argv_status, "action": False, "mcp": False,
     "description": "运维台快照（只读）：版本、审计、通道、任务、今日统计。",
     "inputSchema": {"type": "object", "properties": {}}},
]

ALL_TOOLS = MCP_TOOLS + _EXTRA_TOOLS
for _t in ALL_TOOLS:
    _t["handler"] = _handler(_t["name"], _t["argv"])

_BY_NAME = {t["name"]: t for t in ALL_TOOLS}
#: MCP 面允许调用的名字（其余名字只在 brain 面可用）
MCP_NAMES = {t["name"] for t in MCP_TOOLS}
#: 动作类工具：执行前必须过 Gate.check；plan-only 档直接拒，高危走二次确认。
ACTION_TOOLS = {t["name"] for t in ALL_TOOLS if t["action"]}


def handlers() -> dict:
    """给 brain HTTP 面用：名字 -> (cfg, args) -> 返回体，全部走同一条 CLI。"""
    return {t["name"]: t["handler"] for t in ALL_TOOLS}


def _public_tools(full: bool = False) -> list[dict]:
    src = ALL_TOOLS if full else MCP_TOOLS
    return [{"name": t["name"], "description": t["description"],
             "inputSchema": t["inputSchema"]} for t in src]


# ---------------------------------------------------------------- 安全门
def _gate_check(cfg: dict, tool: str, args: dict) -> dict:
    """统一安全门判定。返回 {"allow","code","msg"}。

    绝不绕过确认门：need_confirm 时必须 gate.confirm() 通过；拒绝/超时/弹窗失败
    一律按拒绝留 GATE_DENIED / CONFIRM_DENIED，不回退到直接执行。
    """
    from dp.safety import Gate
    gate = Gate(cfg)
    try:
        chk = gate.check({"verb": tool, "args": args, "risk": "medium",
                          "note": "mcp call"})
        if not chk["allow"]:
            return {"allow": False, "code": "GATE_DENIED",
                    "msg": chk.get("reason") or "安全门拒绝"}
        if chk["need_confirm"]:
            if not gate.confirm({"verb": tool, "args": args, "note": "mcp call"}):
                return {"allow": False, "code": "CONFIRM_DENIED",
                        "msg": "高危动作未获确认（无人值守超时拒绝）"}
        return {"allow": True, "code": "", "msg": chk.get("reason")}
    finally:
        gate.close()


def _mask_deep(obj):
    """递归把字符串叶子过 mask_secrets；dict/list 原样保留结构。"""
    if isinstance(obj, str):
        return mask_secrets(obj)
    if isinstance(obj, dict):
        return {k: _mask_deep(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_deep(v) for v in obj]
    return obj


# ---------------------------------------------------------------- 协议
def handle(msg: dict, cfg: dict) -> dict | None:
    mid = msg.get("id")
    method = msg.get("method") or ""
    params = msg.get("params") or {}

    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": VERSION}}}
    if method in ("notifications/initialized", "initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": _public_tools()}}
    if method == "tools/call":
        name = params.get("name") or ""
        args = params.get("arguments") or {}
        spec = _BY_NAME.get(name)
        if not spec or name not in MCP_NAMES:
            return {"jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32602, "message": f"未知工具 {name}"}}
        # 动作类工具先过安全门；被拒直接返回错误信封，绝不绕过确认门。
        if name in ACTION_TOOLS:
            decision = _gate_check(cfg, name, args)
            if not decision["allow"]:
                payload = {"ok": False, "tool": name, "code": decision["code"],
                           "msg": decision["msg"]}
            else:
                payload = _safe_call(spec, cfg, args, name)
        else:
            payload = _safe_call(spec, cfg, args, name)
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": not payload["ok"]}}
    if method in ("resources/list", "prompts/list"):
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": f"不支持的方法 {method}"}}


def _safe_call(spec: dict, cfg: dict, args: dict, name: str) -> dict:
    try:
        return spec["handler"](cfg, args)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "tool": name, "code": type(e).__name__, "msg": str(e)}


def serve() -> int:
    dpi_aware()
    cfg = load_config()
    _log(f"ready v{VERSION}, {len(TOOLS)} tools, "
         f"backend={'subprocess' if os.environ.get('QS_MCP_SUBPROC') else 'in-process'}")
    out = sys.stdout
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception as e:  # noqa: BLE001
            resp = {"jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": f"解析失败: {e}"}}
        else:
            try:
                resp = handle(msg, cfg)
            except Exception as e:  # noqa: BLE001
                resp = {"jsonrpc": "2.0", "id": msg.get("id"),
                        "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"}}
        if resp is None:
            continue
        out.write(json.dumps(resp, ensure_ascii=False) + "\n")
        out.flush()
    return 0


def selftest() -> dict:
    """自检：握手、工具清单、一次真实 peek（只读屏幕），全部走 handle() 不碰管道。"""
    cfg = load_config()
    r1 = handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": PROTOCOL_VERSION}}, cfg)
    r2 = handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, cfg)
    t0 = time.time()
    r3 = handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "peek", "arguments": {}}}, cfg)
    peek_ms = round((time.time() - t0) * 1000, 1)
    body = json.loads(r3["result"]["content"][0]["text"])
    text = ((body.get("data") or {}).get("text") or "")
    return {"server": r1["result"]["serverInfo"], "tools": len(r2["result"]["tools"]),
            "tool_names": [t["name"] for t in r2["result"]["tools"]],
            "peek_ok": body.get("ok"), "peek_ms": peek_ms,
            "peek_head": text.splitlines()[:2]}


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        print(json.dumps(selftest(), ensure_ascii=False, indent=2))
        sys.exit(0)
    sys.exit(serve())
