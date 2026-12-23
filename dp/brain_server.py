# -*- coding: utf-8 -*-
"""D 模块：外部大脑通道（本机 HTTP 服务）。

让外部模型/进程通过 HTTP 挂接巧手的手：
  GET  /health   健康检查（不需要 token）
  GET  /tools    工具清单（需 token）
  POST /call     调用登记工具（需 token），body: {"tool": "...", "args": {...}}

约束：
- 只绑回环地址；非回环来源即使连上也 403（allow_remote=true 才放行，默认 false）。
- token 从环境变量取（默认变量名 DP_BRAIN_TOKEN）；环境变量为空时生成随机 token，
  写 logs/brain_token.txt，stdout 一次性提示；token 绝不写进 Trace。
- 仅标准库 http.server / socketserver / urllib / hmac / secrets，不引入 web 框架。
- 工具实现不重复写：每个工具只是把入参翻成 CLI 命令行，统一走 dp.cli 一个入口
  （映射表在 mcp_server.handlers()，MCP 面与 HTTP 面共用）。
- 任何工具异常转 ok=false 信封 + 错误码，不 500 崩；高危动作必须走 safety.Gate。
"""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Callable

from .util import LOGDIR, VERSION, envelope, load_config
from .safety import Gate
from .mcp_server import handlers as _cli_handlers

# ---- 模块内默认值（配置缺字段时使用，不因缺字段报错） ----
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
DEFAULT_TOKEN_ENV = "DP_BRAIN_TOKEN"
DEFAULT_TIMEOUT_S = 15.0
TOKEN_FILE = LOGDIR / "brain_token.txt"

# 本服务对外登记的工具集（与 mcp_server 同一张「argv -> CLI」映射表，全集登记）。
# 2026-12-23：不再各自实现处理器 —— 每个工具都只是把入参翻成 CLI 命令行，
# 走 dp.cli 那一个入口，能力面始终只有一套。
TOOL_HANDLERS: dict[str, Callable[[dict, dict], dict]] = _cli_handlers()

# 允许点击的目标进程白名单（读 rules/adshield.json；读不到则空集）
_RULES_FILE = Path(__file__).resolve().parent.parent / "rules" / "adshield.json"

def _restrict_token_acl(path: Path) -> bool:
    """收窄 token 文件 DACL：当前用户 R/W、SYSTEM F，关闭继承。

    走 icacls（/inheritance:r 去掉继承 ACE，/grant:r 替换显式授权）。
    返回 True=收窄成功；任何失败都 stderr 明确告警并返回 False（不静默）。
    """
    try:
        import win32security
        import win32api
        me_sid = win32security.ConvertSidToStringSid(
            win32security.LookupAccountName(None, win32api.GetUserName())[0])
        sys_sid = win32security.ConvertSidToStringSid(
            win32security.LookupAccountName(None, "SYSTEM")[0])
        cmd = ["icacls", str(path), "/inheritance:r",
               "/grant:r", f"*{me_sid}:RW",
               "/grant:r", f"*{sys_sid}:F"]
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=15)
        out = (r.stdout + r.stderr).strip()
        m = re.search(r"Failed processing (\d+)", out)
        failed = int(m.group(1)) if m else 0
        if r.returncode != 0 or failed > 0:
            raise OSError(f"icacls rc={r.returncode}: {out[:200]}")
        return True
    except Exception as e:
        sys.stderr.write(
            f"[mindreach-brain] token 文件 ACL 收窄失败（未静默）: "
            f"{type(e).__name__}: {e}\n")
        return False


def _load_whitelist() -> set[str]:
    try:
        rules = json.loads(_RULES_FILE.read_text(encoding="utf-8-sig"))
        return {str(x).lower() for x in rules.get("whitelist_process", [])}
    except Exception:
        return set()


def _is_loopback(addr: str) -> bool:
    try:
        return ip_address(addr).is_loopback
    except ValueError:
        return addr in ("127.0.0.1", "::1")


class BrainServer:
    """本机 HTTP 服务：鉴权 + 来源校验 + 护栏 + 工具转发。"""

    def __init__(self, cfg: dict | None = None, host: str | None = None,
                 port: int | None = None, token: str | None = None,
                 trace: Any = None, confirm_auto: str | None = None):
        self.cfg = cfg or load_config()
        brain = self.cfg.get("brain", {}) or {}
        self.host = host or str(brain.get("host") or DEFAULT_HOST)
        self.port = port if port is not None else int(brain.get("port") or DEFAULT_PORT)
        self.token_env = str(brain.get("token_env") or DEFAULT_TOKEN_ENV)
        self.allow_remote = bool(brain.get("allow_remote", False))
        self.enabled = bool(brain.get("enabled", True))
        self.timeout_s = float(brain.get("timeout_s", DEFAULT_TIMEOUT_S))
        self.trace = trace
        self._gate = Gate(self.cfg, trace=self.trace, confirm_auto=confirm_auto)
        self.token = self._resolve_token(token)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._whitelist = _load_whitelist()

    # ------------------------------------------------------------ token
    def _resolve_token(self, explicit: str | None) -> str:
        if explicit:
            return explicit
        env_token = os.environ.get(self.token_env) or ""
        if env_token:
            return env_token
        # 环境变量为空：复用已落盘 token；没有则生成随机 token 写文件
        if TOKEN_FILE.exists():
            try:
                existing = TOKEN_FILE.read_text(encoding="utf-8").strip()
                if existing:
                    _restrict_token_acl(TOKEN_FILE)  # 旧文件也复核收窄
                    return existing
            except OSError:
                existing = ""
        new_token = secrets.token_urlsafe(32)
        try:
            TOKEN_FILE.write_text(new_token, encoding="utf-8")
            _restrict_token_acl(TOKEN_FILE)
            sys.stdout.write(
                f"[mindreach-brain] token 已生成并写入 {TOKEN_FILE} "
                f"（变量名 {self.token_env}）\n")
            sys.stdout.flush()
        except OSError as e:
            sys.stderr.write(f"[mindreach-brain] token 落盘失败: {e}\n")
        return new_token

    # ------------------------------------------------------------ 生命周期
    def start(self) -> None:
        if not self.enabled:
            self.trace_event("brain.start", enabled=False)
            return
        handler = self._make_handler()
        self._server = ThreadingHTTPServer((self.host, self.port), handler)
        self._server.timeout = self.timeout_s
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="dp-brain", daemon=True)
        self._thread.start()
        self.port = self._server.server_address[1]
        self.trace_event("brain.start", host=self.host, port=self.port,
                         tools=len(TOOL_HANDLERS))

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        self._gate.close()
        self.trace_event("brain.stop", host=self.host, port=self.port)

    def trace_event(self, name: str, **fields: Any) -> None:
        # Trace 只记 host/port/工具数，不记 token
        if self.trace is not None:
            self.trace.event(name, **fields)

    # ------------------------------------------------------------ 来源/鉴权
    def source_allowed(self, client_addr: str) -> bool:
        """来源校验：非回环只有 allow_remote=true 才放行。"""
        if self.allow_remote:
            return True
        return _is_loopback(client_addr)

    def token_ok(self, header: str | None) -> bool:
        if not header:
            return False
        if not header.startswith("Bearer "):
            return False
        presented = header[len("Bearer "):].strip()
        return hmac.compare_digest(presented, self.token)

    # ------------------------------------------------------------ 护栏
    def _click_target_exe(self, ctl: Any, args: dict) -> str:
        """取点击目标窗口的 exe；取不到返回空串。"""
        hwnd = args.get("hwnd")
        if not hwnd:
            import ctypes
            hwnd = int(ctypes.windll.user32.GetForegroundWindow())
        try:
            for w in ctl.window_list():
                if int(w.get("hwnd", 0)) == int(hwnd):
                    return str(w.get("exe") or "").lower()
        except Exception:
            pass
        return ""

    def guard(self, tool: str, args: dict) -> dict:
        """安全门判定。返回 {"allow","need_confirm","reason"}。"""
        action = {"verb": tool, "args": args, "risk": "medium",
                  "note": f"brain call {tool}"}
        chk = self._gate.check(action)
        if not chk["allow"]:
            return {"allow": False, "need_confirm": False,
                    "reason": chk.get("reason") or "安全门拒绝"}
        need_confirm = bool(chk["need_confirm"])
        # click 窗口白名单判定（fail-closed）：白名单不可读、目标进程取不到、
        # 进程名不在白名单，一律按非白名单处理，走二次确认，绝不短路放行。
        if tool == "click":
            if not self._whitelist:
                need_confirm = True
            else:
                try:
                    from .control import Control
                    ctl = Control(self.cfg)
                    exe = self._click_target_exe(ctl, args)
                except Exception:
                    exe = ""  # 枚举/查询失败按取不到归属进程处理
                if not exe or exe not in self._whitelist:
                    need_confirm = True
        return {"allow": True, "need_confirm": need_confirm, "reason": chk.get("reason")}

    # ------------------------------------------------------------ 处理器
    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        brain = self

        class _Handler(BaseHTTPRequestHandler):
            server_version = "MindreachBrain/0.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                sys.stderr.write("[mindreach-brain] " + fmt % args + "\n")

            # ---- 响应工具 ----
            def _send(self, code: int, obj: dict) -> None:
                body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _reject_source(self) -> bool:
                if not brain.source_allowed(self.client_address[0]):
                    self._send(403, envelope("brain", ok=False, code="FORBIDDEN",
                                             msg="非回环来源被拒绝"))
                    return True
                return False

            def _require_token(self) -> bool:
                if not brain.token_ok(self.headers.get("Authorization")):
                    self._send(401, envelope("brain", ok=False, code="UNAUTHORIZED",
                                             msg="缺少或无效的 Bearer token"))
                    return False
                return True

            # ---- 路由 ----
            def do_GET(self) -> None:  # noqa: N802
                if self._reject_source():
                    return
                if self.path == "/health":
                    self._send(200, {"ok": True, "v": VERSION,
                                     "tools": len(TOOL_HANDLERS)})
                    return
                if self.path == "/tools":
                    if not self._require_token():
                        return
                    self._send(200, envelope("tools", {"tools": _public_tools()}))
                    return
                self._send(404, envelope("brain", ok=False, code="NOT_FOUND",
                                         msg=f"未知路径 {self.path}"))

            def do_POST(self) -> None:  # noqa: N802
                if self._reject_source():
                    return
                if self.path != "/call":
                    self._send(404, envelope("brain", ok=False, code="NOT_FOUND",
                                            msg=f"未知路径 {self.path}"))
                    return
                if not self._require_token():
                    return
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                    if not isinstance(body, dict):
                        raise ValueError("body 必须是 JSON 对象")
                    tool = str(body.get("tool") or "")
                    args = body.get("args") or {}
                    if not isinstance(args, dict):
                        raise ValueError("args 必须是 JSON 对象")
                except Exception as e:
                    self._send(400, envelope("call", ok=False, code="BAD_REQUEST",
                                             msg=str(e)))
                    return

                # 护栏先于工具登记：高危/非白名单窗口必须二次确认，拒绝即不执行
                guard = brain.guard(tool, args)
                if not guard["allow"]:
                    self._send(200, envelope("call", ok=False, code="GATE_DENIED",
                                             msg=guard["reason"]))
                    return
                if guard["need_confirm"]:
                    action = {"verb": tool, "args": args, "note": "brain call"}
                    if not brain._gate.confirm(action):
                        self._send(200, envelope("call", ok=False, code="CONFIRM_DENIED",
                                                msg="高危动作未获确认（无人值守超时拒绝）"))
                        return

                handler = TOOL_HANDLERS.get(tool)
                if handler is None:
                    self._send(400, envelope("call", ok=False, code="UNKNOWN_TOOL",
                                             msg=f"未登记工具: {tool}"))
                    return

                t0 = time.perf_counter()
                try:
                    data = handler(brain.cfg, args)
                except Exception as e:  # 工具异常不外抛，转错误信封
                    self._send(200, envelope("call", ok=False,
                                             code=type(e).__name__, msg=str(e),
                                             ms=(time.perf_counter() - t0) * 1000))
                    return
                ms = (time.perf_counter() - t0) * 1000
                # 处理器回的是统一返回体（ok / tool / cmd / data，失败带 code+msg）：
                # 外层信封必须跟它一起成败——失败被包成 ok=true 就是"外壳骗人"。
                if isinstance(data, dict) and "ok" in data:
                    ok = bool(data.get("ok"))
                    self._send(200, envelope(
                        "call", data, ok=ok,
                        code=None if ok else str(data.get("code") or "ERROR"),
                        msg=None if ok else str(data.get("msg") or ""), ms=ms))
                else:
                    self._send(200, envelope(
                        "call", data if isinstance(data, dict) else {}, ms=ms))

        return _Handler


def _public_tools() -> list[dict]:
    """对外工具清单（名称/描述/入参 schema），与 mcp_server 同一张映射表（全集）。"""
    from .mcp_server import _public_tools as _mp_public
    return _mp_public(full=True)


def cli(argv: list[str]) -> dict:
    """CLI 入口（由 dp.cli 扩展桥接调用）：brain <serve|status|tools>。"""
    from .util import envelope
    act = (argv[0] if argv else "") or "status"
    if act == "serve":
        srv = BrainServer()
        if not srv.enabled:
            return envelope("brain.serve", ok=False, code="DISABLED",
                            msg="brain.enabled=false，未启动服务；"
                                "需要时把 config.json 的 brain.enabled 置 true 再起")
        srv.start()
        return envelope("brain.serve", {
            "started": True, "host": srv.host, "port": srv.port,
            "tools": len(TOOL_HANDLERS), "token_file": str(TOKEN_FILE),
            "note": "前台 serve 会阻塞；本命令只做启动探测，长期运行用 python -m dp.brain_server",
        })
    if act == "status":
        srv = BrainServer()
        return envelope("brain.status", {
            "enabled": srv.enabled, "host": srv.host, "port": srv.port,
            "allow_remote": bool(getattr(srv, "allow_remote", False)),
            "token_env": srv.token_env,
            "token_file_exists": TOKEN_FILE.exists(),
            "tools": len(TOOL_HANDLERS),
        })
    if act == "tools":
        return envelope("brain.tools", {"tools": _public_tools(),
                                        "names": sorted(TOOL_HANDLERS)})
    return envelope("brain", ok=False, code="BAD_OP",
                    msg=f"未知动作 {act}；可用: serve, status, tools")


def serve() -> int:
    """独立入口：起服务并阻塞。"""
    dpi = None
    try:
        from .util import dpi_aware
        dpi = dpi_aware()
    except Exception:
        pass
    srv = BrainServer()
    if not srv.enabled:
        sys.stderr.write("[mindreach-brain] brain.enabled=false，未启动（这是默认值）；"
                         "需要时把 config.json 的 brain.enabled 置 true\n")
        return 2
    srv.start()
    sys.stderr.write(f"[mindreach-brain] ready v{VERSION} dpi={dpi} "
                     f"{srv.host}:{srv.port} tools={len(TOOL_HANDLERS)}\n")
    try:
        if srv._thread is not None:
            srv._thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
    return 0


if __name__ == "__main__":
    sys.exit(serve())


# ---------------------------------------------------------------- 知识库回补：模型问答通道（纯客户端，不启动本服务）
# 这一段是给 dp/kb.py 的 backfill 闭环用的只读适配：复用既有配置块
# （im.brain 大脑通道 / ladder.l2 与 llm_routing 路由通道），把"历史未解决说法"
# 交给模型判一个意图；不启动 BrainServer，不写配置，不碰审计以外的文件。
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

KB_PROMPT = (
    "你是巧手知识库回补助手。下面是用户说过、但本地知识库没认出来的说法。"
    "请把它映射到已登记意图之一：\n"
    "  - rule:<规则id>：对应白名单规则（候选 id 见清单）\n"
    "  - query.<名称>：只读查询（如 query.clock）\n"
    "  - action.<名称>：受控系统动作\n"
    "  - close:<应用名>：关闭应用\n"
    "如果都对不上，intent 必须为空字符串。"
    "只输出 JSON：{\"intent\": \"\", \"alias\": [\"别名\"], \"confidence\": 0.0, \"note\": \"\"}"
)


def _i18n(zh: str) -> str:
    try:
        from . import i18n
        return i18n.t(zh)
    except Exception:
        return zh


def _kb_channel_list(cfg: dict | None = None) -> list[dict]:
    """按优先级排好的模型通道配置：im.brain → ladder.l2 → llm_routing 各通道。"""
    cfg = cfg if cfg is not None else load_config()
    out: list[dict] = []
    ib = (cfg.get("im") or {}).get("brain") or {}
    if ib.get("url") and ib.get("model"):
        out.append({"channel": "brain", "url": str(ib["url"]),
                    "model": str(ib.get("model") or ""),
                    "api_key_env": str(ib.get("api_key_env") or "DP_BRAIN_KEY"),
                    "timeout_s": float(ib.get("timeout_s") or 8),
                    "enabled": bool(ib.get("enabled", True))})
    lad = (cfg.get("ladder") or {}).get("l2") or {}
    if lad.get("base_url") and lad.get("model"):
        out.append({"channel": "l2",
                    "url": str(lad["base_url"]).rstrip("/") + "/chat/completions",
                    "model": str(lad["model"]),
                    "api_key_env": str(lad.get("api_key_env") or ""),
                    "timeout_s": float(lad.get("timeout_sec") or 30), "enabled": True})
    for name, ch in ((cfg.get("llm_routing") or {}).get("channels") or {}).items():
        if not isinstance(ch, dict):
            continue
        if ch.get("enabled") and ch.get("base_url") and ch.get("model"):
            out.append({"channel": "l2",
                        "url": str(ch["base_url"]).rstrip("/") + "/chat/completions",
                        "model": str(ch["model"]),
                        "api_key_env": str(ch.get("api_key_env") or ""),
                        "timeout_s": float(ch.get("timeout_s") or 30),
                        "enabled": True})
    return out


def kb_channel_status(cfg: dict | None = None) -> dict:
    """回补通道就绪情况（只读，不联网）：哪些通道配了地址/模型/密钥。"""
    rows = []
    for c in _kb_channel_list(cfg):
        key_env = c.get("api_key_env") or ""
        has_key = bool(key_env and os.environ.get(key_env))
        rows.append({"channel": c["channel"], "model": c["model"],
                     "enabled": c["enabled"], "has_key": has_key, "url": c["url"]})
    ready = any(r["enabled"] for r in rows)
    return {"ok": ready, "configured": ready, "channels": rows,
            "code": "" if ready else "NOT_CONFIGURED"}


def _parse_kb_decision(raw: str) -> dict | None:
    if not raw:
        return None
    s = raw.strip()
    if s.startswith("```"):
        s = s.strip("`")
        s = s.split("\n", 1)[-1] if "\n" in s else s
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        d = json.loads(s[i:j + 1])
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    intent = str(d.get("intent") or "").strip()
    alias = d.get("alias")
    if not isinstance(alias, list):
        alias = []
    try:
        conf = float(d.get("confidence") or 0.0)
    except Exception:
        conf = 0.0
    return {"intent": intent, "alias": [str(a) for a in alias if str(a).strip()],
            "confidence": max(0.0, min(1.0, conf)),
            "note": str(d.get("note") or "")[:120]}


def kb_answer(question: str, cfg: dict | None = None,
              rule_ids: list[str] | None = None, channel: str | None = None,
              system: str | None = None, model: str | None = None) -> dict:
    """向模型问一条历史未解决说法。

    返回 {ok, channel, model, intent, alias, confidence, note, raw}；
    未配置任何通道 → {ok:False, code:"NOT_CONFIGURED"}；网络/解析失败 → 对应错误码。
    本函数最多重试一次，不写库，配额由调用方（kb.backfill）闸住。
    """
    cfg = cfg if cfg is not None else load_config()
    # 模型总闸（红队 E2）：kb_backfill / kb.learn 的外部模型出口也一并受闸，关闭态零出站
    from . import modelgate
    g = modelgate.require("brain_server.kb_answer", command="kb_answer", cfg=cfg)
    if not g.get("ok"):
        return {"ok": False, "code": "NO_MODEL", "gate": g}
    chans = [c for c in _kb_channel_list(cfg) if c["enabled"]]
    if channel:
        chans = [c for c in chans if c["channel"] == channel]
    if not chans:
        return {"ok": False, "code": "NOT_CONFIGURED",
                "msg": _i18n("未配置可用模型通道（im.brain / ladder.l2 / llm_routing）")}
    rules_menu = ""
    if rule_ids:
        rules_menu = "已登记规则 id：" + ", ".join(sorted(rule_ids)[:120])
    sys_prompt = (system or KB_PROMPT) + ("\n" + rules_menu if rules_menu else "")
    body = {"model": "", "messages": [{"role": "system", "content": sys_prompt},
                                      {"role": "user", "content": str(question)}],
            "temperature": 0, "response_format": {"type": "json_object"},
            "max_tokens": 256}
    last_err = ""
    for ch in chans:
        body["model"] = model or ch["model"]
        key = os.environ.get(ch.get("api_key_env") or "", "")
        req = urllib.request.Request(
            ch["url"], data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"Bearer {key}"} if key else {})},
            method="POST")
        payload = None
        for attempt in range(2):
            try:
                with urllib.request.urlopen(req, timeout=ch["timeout_s"]) as resp:
                    payload = json.loads(resp.read().decode("utf-8", "replace"))
                break
            except urllib.error.HTTPError as e:
                last_err = f"HTTP_{e.code}"
                if e.code == 429 and attempt == 0:
                    time.sleep(0.8)
                    continue
                break
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
                if attempt == 0:
                    time.sleep(0.3)
                    continue
                break
        if payload is None:
            continue
        try:
            content = payload["choices"][0]["message"]["content"]
        except Exception as e:
            last_err = f"BAD_SHAPE: {type(e).__name__}"
            continue
        dec = _parse_kb_decision(str(content))
        if not dec:
            last_err = "PARSE"
            continue
        return {"ok": True, "channel": ch["channel"], "model": body["model"],
                "intent": dec["intent"], "alias": dec["alias"],
                "confidence": dec["confidence"], "note": dec["note"],
                "raw": str(content)[:300]}
    return {"ok": False, "code": "MODEL_FAIL", "msg": last_err or "模型无有效返回"}

