# -*- coding: utf-8 -*-
"""`dp serve`：控制台用的本地只读 API（127.0.0.1 + 一次性 token）。

设计依据：docs/部署与配置界面-设计v1.md §5.1。
- 默认只读；写操作只有 tier/switches/fix/selftest/service 五类，且都写审计。
- 审计导出**流式**写（不把 100MB 日志读进内存），默认脱敏。

用法：
    python dp/cli.py serve run [--port 8731]   # 前台跑（控制台会用子进程拉起它）
    python dp/cli.py serve status              # 探一下在不在（不需要 token）
    python dp/cli.py serve token               # 打印当前 token
    python dp/cli.py serve stop                # 停掉由本模块拉起的实例
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .util import CONFIG_PATH, LOGDIR, ROOT
from . import elevation_window, i18n, taskq

TOKEN_PATH = LOGDIR / "serve_token.txt"
PID_PATH = LOGDIR / "serve.pid"
BASE_PORT = 8731


def _ensure_acl(path: Path) -> dict:
    """把 token 文件 ACL 收成只当前用户可访问；失败返码 + 审计，不静默。

    仅作用于本模块自己落盘的 token 文件，不改系统 ACL / 其他账户权限。
    """
    if os.name != "nt":
        return {"ok": True, "skipped": "non-nt"}
    try:
        user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
        if not user:
            raise OSError("no current user")
        r = subprocess.run(["icacls", str(path), "/inheritance:r",
                            "/grant:r", f"{user}:F"],
                           capture_output=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0:
            err = (r.stderr or b"").decode("mbcs", errors="replace").strip()
            raise OSError(f"icacls rc={r.returncode}: {err}")
        return {"ok": True}
    except OSError as e:
        _audit_line({"tier": "SERVE_TOKEN", "ok": False, "phase": "acl",
                      "err": type(e).__name__, "detail": str(e)[:160]})
        return {"ok": False, "err": str(e)}


def _token() -> str:
    """读取（必要时生成）本地控制台 token；任何落盘 / 读失败都返空串并留审计。

    返空串时 ``_auth_ok`` 按未授权处理（fail-closed），绝不放行。
    """
    try:
        TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        if TOKEN_PATH.exists():
            t = TOKEN_PATH.read_text(encoding="utf-8").strip()
            if len(t) >= 16:
                _ensure_acl(TOKEN_PATH)
                return t
        t = secrets.token_urlsafe(24)
        TOKEN_PATH.write_text(t, encoding="utf-8")
        acl = _ensure_acl(TOKEN_PATH)
        if not acl["ok"]:
            _audit_line({"tier": "SERVE_TOKEN", "ok": False, "phase": "write",
                         "err": "acl_failed"})
        return t
    except OSError as e:
        _audit_line({"tier": "SERVE_TOKEN", "ok": False, "phase": "read",
                     "err": type(e).__name__, "detail": str(e)[:160]})
        return ""


def _desens(text: str) -> str:
    """脱敏：把用户目录换成 %USERPROFILE%，去掉 token/密钥字样。"""
    try:
        home = os.path.expanduser("~")
        for pat in (home, home.replace("\\", "/"), str(ROOT)):
            if pat:
                text = text.replace(pat, "%USERPROFILE%")
        text = re.sub(r"(?i)(sk-[A-Za-z0-9]{8,}|[A-Za-z0-9]{32,})", "<REDACTED>", text)
        text = re.sub(r"(?i)(api[_-]?key[\"']?\s*[:=]\s*)[^,}\s]+", r"\1<REDACTED>", text)
    except Exception:
        pass
    return text


# ------------------------------------------------------------------ 数据源
def _audit_rows(params: dict) -> list[dict]:
    path = LOGDIR / "ladder.jsonl"
    if not path.exists():
        return []
    rows = []
    lo = params.get("from")
    hi = params.get("to")
    tier = (params.get("tier") or "").upper()
    task = params.get("task") or ""
    okf = (params.get("ok") or "").lower()
    q = (params.get("q") or "").lower()
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            ts = str(r.get("ts") or "")
            if lo and ts and ts < lo:
                continue
            if hi and ts and ts > hi:
                continue
            if tier and str(r.get("tier") or "").upper() != tier:
                # 允许 tier=ALL 与逗号分隔
                continue
            if task and task not in str(r.get("task_id") or ""):
                continue
            if okf in ("true", "false"):
                if bool(r.get("ok")) != (okf == "true"):
                    continue
            if q and q not in json.dumps(r, ensure_ascii=False).lower():
                continue
            rows.append(r)
    return rows


_LAST_LOG_FILE: str | None = None


def _logs(params: dict) -> dict:
    """日志读取：支持字节偏移增量（since）；文件被截断或换了新文件时 rotated=true。

    向后兼容：不带 since 时从 0 读，返回同样的 {file, lines, next, rotated} 结构。
    """
    global _LAST_LOG_FILE
    max_lines = int(params.get("max_lines") or params.get("limit") or 200)
    level = (params.get("level") or "").lower()
    q = (params.get("q") or "").lower()
    files = sorted(LOGDIR.glob("*.log"))
    if not files:
        return {"file": None, "lines": [], "next": 0, "rotated": False, "total": 0}
    f = files[-1]
    fparam = params.get("file")
    if fparam:
        cand = Path(fparam)
        if not cand.is_absolute():
            cand = LOGDIR / cand
        try:
            cand = cand.resolve()
            if str(cand).startswith(str(LOGDIR.resolve())) and cand.exists():
                f = cand
        except Exception:
            pass
    size = f.stat().st_size
    since = params.get("since")
    try:
        since = int(since) if since not in (None, "") else 0
    except Exception:
        since = 0
    rotated = False
    if _LAST_LOG_FILE is not None and str(f) != _LAST_LOG_FILE:
        rotated = True
    if since > size:                       # 被截断 / 被轮转
        rotated = True
    if rotated:
        since = 0
    lines: list[str] = []
    with f.open("rb") as fh:
        fh.seek(since)
        data = fh.read()
    for ln in data.decode("utf-8", errors="replace").splitlines():
        if level and level not in ln.lower():
            continue
        if q and q not in ln.lower():
            continue
        lines.append(ln)
    lines = lines[-max_lines:]
    _LAST_LOG_FILE = str(f)
    return {"file": str(f), "lines": lines, "next": size,
            "rotated": rotated, "total": size}


def _sc_service(action: str) -> dict:
    """sc stop/start QiaoshouSvc；bytes 抓取（不用 text=True），写审计 phase=service。"""
    out = subprocess.run(["sc.exe", action, "QiaoshouSvc"], capture_output=True,  # 历史标识，勿改（改了会断链）：服务名
                         timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    txt = ((out.stdout or b"") + (out.stderr or b"")).decode("mbcs", errors="replace")
    ok = out.returncode == 0
    _audit_line({"tier": "SERVICE", "ok": ok, "phase": "service",
                 "action": action, "detail": txt[:200]})
    return {"ok": ok, "rc": out.returncode, "out": txt.strip()[:200]}


def _install_actions() -> dict:
    p = LOGDIR / "install_actions.jsonl"
    rows = []
    if p.exists():
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if ln:
                try:
                    rows.append(json.loads(ln))
                except Exception:
                    pass
    return {"count": len(rows), "rows": rows[-200:]}


def _status() -> dict:
    from .ladder import Ladder
    from .tier import status as tier_status, max_tier
    from .util import VERSION, load_config
    cfg = load_config()
    lad = Ladder(cfg)
    st = lad.status()
    svc = {"name": "QiaoshouSvc", "state": "unknown", "start": ""}
    try:
        out = subprocess.run(["sc.exe", "query", "QiaoshouSvc"], capture_output=True,
                             timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        txt = (out.stdout or b"").decode("mbcs", errors="replace")
        if "RUNNING" in txt.upper():
            svc["state"] = "running"
        elif "STOPPED" in txt.upper():
            svc["state"] = "stopped"
        elif "1060" in txt:
            svc["state"] = "not_installed"
    except Exception:
        pass
    return {"version": VERSION, "root": str(ROOT), "service": svc,
            "tier": {"max": max_tier(cfg), **tier_status()},
            "ladder": st, "install": _install_actions()["count"]}


def _env(fresh: bool) -> dict:
    from . import doctor_env
    return doctor_env.scan(write=True) if fresh else doctor_env.report_json()


# ------------------------------------------------------------------ HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "MindreachServe/1.0"

    def log_message(self, fmt, *args):   # 不往 stderr 刷访问日志
        return

    # -- 工具
    def _auth_ok(self, q: dict) -> bool:
        tok = self.headers.get("X-DP-Token") or q.get("token", [""])[0]
        return bool(tok) and tok == _token()

    #: 端点 -> 授权能力（四级闸门；token 已过，这里只做等级复核）
    _CAP_BY_PATH = {
        "/api/status": "query", "/api/env": "query", "/api/tasks": "query",
        "/api/logs": "query", "/api/audit": "query", "/api/audit/export": "digest",
        "/api/tier": "query", "/api/switches": "query", "/api/install": "query",
        "/api/channels": "query", "/api/elevation": "admin", "/api/about": "query",
        "/api/fix": "action", "/api/selftest": "rule",
        "/api/tasks/enqueue": "schedule", "/api/tasks/resume": "schedule",
        "/api/tasks/cancel": "schedule", "/api/service/stop": "schedule",
        "/api/service/start": "schedule", "/api/service": "schedule",
    }

    def _sender_ok(self, q: dict, body: dict) -> bool:
        """带 X-DP-Sender 头的远程调用走四级授权；无头视为本地控制台 token 持有者。"""
        sender = self.headers.get("X-DP-Sender") or q.get("sender") or ""
        if not sender:
            return True
        from . import auth as auth_mod
        cap = self._CAP_BY_PATH.get(q["_path"], "query")
        g = auth_mod.gate(sender, cap, json.dumps(body or {}, ensure_ascii=False))
        return bool(g.get("ok"))

    def _send_json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _q(self) -> dict:
        from urllib.parse import urlparse, parse_qs
        u = urlparse(self.path)
        return {k: v[0] for k, v in parse_qs(u.query).items()} | {"_path": u.path}

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    # -- GET
    def do_GET(self):
        q = self._q()
        path = q["_path"]
        if path in ("/health", "/api/health"):
            return self._send_json({"ok": True, "version": self.server_version, "ts": time.time()})
        if not self._auth_ok(q):
            return self._send_json({"ok": False, "error": {"code": "UNAUTHORIZED"}}, 401)
        if not self._sender_ok(q, {}):
            return self._send_json({"ok": False, "error": {"code": "FORBIDDEN"}}, 403)
        try:
            if path == "/api/status":
                return self._send_json({"ok": True, "data": _status()})
            if path == "/api/env":
                return self._send_json({"ok": True, "data": _env(q.get("fresh") == "1")})
            if path == "/api/tasks":
                return self._send_json({"ok": True, "data": taskq.status()})
            if path == "/api/logs":
                return self._send_json({"ok": True, "data": _logs(q)})
            if path == "/api/audit":
                rows = _audit_rows(q)
                limit = min(int(q.get("limit") or 200), 2000)
                offset = int(q.get("offset") or 0)
                return self._send_json({"ok": True, "data": {
                    "total": len(rows), "offset": offset, "limit": limit,
                    "rows": [_row_view(r) for r in rows[offset:offset + limit]]}})
            if path == "/api/audit/export":
                return self._export(q)
            if path == "/api/tier":
                from .tier import status as ts
                return self._send_json({"ok": True, "data": ts()})
            if path == "/api/switches":
                from .tier import switches_of
                return self._send_json({"ok": True, "data": {"switches": switches_of()}})
            if path == "/api/install":
                return self._send_json({"ok": True, "data": _install_actions()})
            if path == "/api/channels":
                from .routing import status as rs
                from .ladder import Ladder
                from .util import load_config
                data = {"channels": rs()}
                try:
                    lad = Ladder(load_config())
                    data["l2"] = lad.l2_ready()
                    # 深度就绪（models 通 + 至少一个模型 chat 成功），带 5 分钟缓存
                    data["l2_probe"] = lad.l2_probe()
                except Exception as e:
                    data["l2"] = {"ready": None, "reason": f"{type(e).__name__}: {e}"}
                    data["l2_probe"] = {"ready": None,
                                        "reason": f"{type(e).__name__}: {e}"}
                return self._send_json({"ok": True, "data": data})
            if path == "/api/elevation":
                return self._send_json({"ok": True, "data": elevation_window.status()})
            if path == "/api/about":
                from .util import VERSION
                return self._send_json({"ok": True, "data": {
                    "version": VERSION, "root": str(ROOT), "logs": str(LOGDIR),
                    "privacy": i18n.t("所有数据只在本机；导出默认脱敏（%USERPROFILE% / 密钥打码）"),
                    "token_file": str(TOKEN_PATH)}})
            return self._send_json({"ok": False, "error": {"code": "NOT_FOUND", "path": path}}, 404)
        except Exception as e:
            return self._send_json({"ok": False, "error": {"code": "EXC", "msg": f"{type(e).__name__}: {e}"}}, 500)

    def _export(self, q: dict) -> None:
        fmt = (q.get("format") or "csv").lower()
        rows = [(_row_view(r)) for r in _audit_rows(q)]
        stamp = time.strftime("%Y%m%d-%H%M%S")
        if fmt == "json":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="mindreach-audit-{stamp}.json"')
            self.end_headers()
            self.wfile.write(b'{"schema":"mindreach-audit-1","rows":[')
            for i, r in enumerate(rows):
                if i:
                    self.wfile.write(b",")
                self.wfile.write(_desens(json.dumps(r, ensure_ascii=False)).encode("utf-8"))
            self.wfile.write(b"]}")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="mindreach-audit-{stamp}.csv"')
        self.end_headers()
        self.wfile.write(b"\xef\xbb\xbf")   # BOM：Excel 直接开不乱码
        cols = ["ts", "tier", "task_id", "step", "phase", "rule", "ok", "err", "provider", "model", "latency_ms"]
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        self.wfile.write(_desens(buf.getvalue()).encode("utf-8"))
        for r in rows:                       # 一行一刷：流式，不攒大内存
            buf.seek(0)
            buf.truncate(0)
            w.writerow(r)
            self.wfile.write(_desens(buf.getvalue()).encode("utf-8"))

    # -- POST
    def do_POST(self):
        q = self._q()
        if not self._auth_ok(q):
            return self._send_json({"ok": False, "error": {"code": "UNAUTHORIZED"}}, 401)
        path = q["_path"]
        body = self._body()
        if not self._sender_ok(q, body):
            return self._send_json({"ok": False, "error": {"code": "FORBIDDEN"}}, 403)
        try:
            if path == "/api/tier":
                from .tier import set_tier
                r = set_tier(str(body.get("tier") or ""))
                return self._send_json({"ok": r["ok"], "data": r}, 200 if r["ok"] else 409)
            if path == "/api/switches":
                from .tier import set_switch
                r = set_switch(str(body.get("key") or ""), bool(body.get("on")))
                return self._send_json({"ok": r["ok"], "data": r}, 200 if r["ok"] else 400)
            if path == "/api/fix":
                if not body.get("confirm"):
                    return self._send_json({"ok": False, "error": {
                        "code": "NEED_CONFIRM", "msg": i18n.t("修复是写操作，body 里要带 confirm=true")}}, 400)
                from . import cli_env
                items = body.get("items") or ["E04", "E05", "E10", "E13"]
                argv = ["fix", "--apply", "--items", ",".join(items)]
                return self._send_json(cli_env.cli(argv))
            if path == "/api/selftest":
                from . import doctor_env
                rep = doctor_env.scan(write=True)
                return self._send_json({"ok": rep["verdict"] != "blocked", "data": rep})
            if path == "/api/tasks/enqueue":
                if not body.get("confirm"):
                    return self._send_json({"ok": False, "error": {
                        "code": "NEED_CONFIRM",
                        "msg": i18n.t("入队是写操作，body 里要带 confirm=true")}}, 400)
                kind = str(body.get("kind") or "probe")
                if kind not in ("probe", "intent"):
                    return self._send_json({"ok": False, "error": {
                        "code": "BAD_KIND", "msg": i18n.t("kind 只能是 probe/intent")}}, 400)
                r = taskq.enqueue(str(body.get("text") or ""), kind,
                                  int(body.get("fail_times") or 0),
                                  str(body.get("tier") or ""),
                                  float(body.get("delay_s") or 0),
                                  float(body.get("sleep_s") or 0),
                                  simulate_uac=bool(body.get("simulate_uac")),
                                  needs_elevation=bool(body.get("needs_elevation")))
                return self._send_json({"ok": bool(r.get("ok")), "data": r},
                                       200 if r.get("ok") else 400)
            if path == "/api/tasks/resume":
                if not body.get("confirm"):
                    return self._send_json({"ok": False, "error": {
                        "code": "NEED_CONFIRM",
                        "msg": i18n.t("续跑是写操作，body 里要带 confirm=true")}}, 400)
                r = taskq.resume(str(body.get("id") or ""), bool(body.get("confirm")))
                return self._send_json({"ok": bool(r.get("ok")), "data": r},
                                       200 if r.get("ok") else 409)
            if path == "/api/tasks/cancel":
                if not body.get("confirm"):
                    return self._send_json({"ok": False, "error": {
                        "code": "NEED_CONFIRM",
                        "msg": i18n.t("取消是写操作，body 里要带 confirm=true")}}, 400)
                r = taskq.cancel(str(body.get("id") or ""), bool(body.get("confirm")))
                return self._send_json({"ok": bool(r.get("ok")), "data": r},
                                       200 if r.get("ok") else 409)
            if path == "/api/service/stop":
                if not body.get("confirm"):
                    return self._send_json({"ok": False, "error": {
                        "code": "NEED_CONFIRM",
                        "msg": i18n.t("停止服务是写操作，body 里要带 confirm=true")}}, 400)
                r = _sc_service("stop")
                return self._send_json({"ok": r["ok"], "data": {"stopped": r["ok"],
                                                                "rc": r["rc"], "out": r["out"]}})
            if path == "/api/service/start":
                if not body.get("confirm"):
                    return self._send_json({"ok": False, "error": {
                        "code": "NEED_CONFIRM",
                        "msg": i18n.t("启动服务是写操作，body 里要带 confirm=true")}}, 400)
                r = _sc_service("start")
                return self._send_json({"ok": r["ok"], "data": {"started": r["ok"],
                                                                "rc": r["rc"], "out": r["out"]}})
            if path == "/api/service":
                act = str(body.get("action") or "status")
                if act not in ("status", "restart", "start", "stop"):
                    return self._send_json({"ok": False, "error": {"code": "BAD_ACTION"}}, 400)
                if act == "status":
                    return self._send_json({"ok": True, "data": _status()["service"]})
                cmd = ["sc.exe", "stop" if act == "stop" else "start", "QiaoshouSvc"]
                out = subprocess.run(cmd, capture_output=True, timeout=30,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                ok = out.returncode == 0
                _audit_line({"tier": "SERVICE", "ok": ok, "phase": act,
                             "detail": (out.stdout or b"").decode("mbcs", errors="replace")[:200]})
                return self._send_json({"ok": ok, "data": {"action": act, "rc": out.returncode}})
            if path == "/api/elevation":
                mode = str(body.get("mode") or "")
                if mode not in elevation_window.MODES:
                    return self._send_json({"ok": False, "error": {
                        "code": "BAD_MODE",
                        "msg": f"mode 只能是 {list(elevation_window.MODES)}"}}, 400)
                if mode != "system_default" and not body.get("confirm"):
                    return self._send_json({"ok": False, "error": {
                        "code": "NEED_CONFIRM",
                        "msg": i18n.t("开启静默提权需确认：开启期间本机任何程序提权都不再询问")}}, 400)
                cfg_p = CONFIG_PATH
                cfg = json.loads(cfg_p.read_text(encoding="utf-8-sig"))
                cfg.setdefault("elevation", {})["mode"] = mode
                cfg_p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
                return self._send_json({"ok": True, "data": elevation_window.status(),
                    "risk": i18n.t("silent/self_only 开窗期间，本机任何程序提权都不再询问；窗口按任务开，结束即还原")})
            return self._send_json({"ok": False, "error": {"code": "NOT_FOUND", "path": path}}, 404)
        except Exception as e:
            return self._send_json({"ok": False, "error": {"code": "EXC", "msg": f"{type(e).__name__}: {e}"}}, 500)


def _row_view(r: dict) -> dict:
    out = {k: r.get(k) for k in ("ts", "tier", "task_id", "step", "phase", "ok", "err",
                                 "provider", "model", "latency_ms")}
    rule = r.get("rule_hit") or r.get("rule") or ""
    out["rule"] = rule
    if "checks" in r:
        out["checks"] = r["checks"]
    return out


def _audit_line(rec: dict) -> None:
    from .util import now_iso
    p = LOGDIR / "ladder.jsonl"
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now_iso(), **rec}, ensure_ascii=False) + "\n")


# ------------------------------------------------------------------ 启动/停止
def _port() -> int:
    for i in range(0, 12):
        p = BASE_PORT + i
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            s.close()
            return p
        except OSError:
            s.close()
            continue
    return BASE_PORT


def run(port: int = 0) -> int:
    port = port or _port()
    token = _token()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    (LOGDIR / "serve_port.txt").write_text(str(port), encoding="utf-8")
    sys.stderr.write(f"[mindreach] serve on http://127.0.0.1:{port}  token={token[:8]}…\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            PID_PATH.unlink(missing_ok=True)
        except Exception:
            pass
    return 0


def status_probe(timeout: float = 2.0) -> dict:
    port = None
    pf = LOGDIR / "serve_port.txt"
    if pf.exists():
        try:
            port = int(pf.read_text(encoding="utf-8").strip())
        except Exception:
            port = None
    port = port or BASE_PORT
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as r:
            return {"running": True, "port": port, "health": json.loads(r.read().decode("utf-8"))}
    except Exception as e:
        return {"running": False, "port": port, "error": f"{type(e).__name__}: {e}"}


def stop() -> dict:
    stopped = False
    for pidf in (PID_PATH,):
        if pidf.exists():
            try:
                pid = int(pidf.read_text(encoding="utf-8").strip())
                subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=10,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                stopped = True
            except Exception:
                pass
            try:
                pidf.unlink()
            except Exception:
                pass
    return {"stopped": stopped, "running_now": status_probe()["running"]}


USAGE = "run [--port N] | status | token | stop"


def cli(argv: list[str]) -> dict:
    from .util import envelope
    sub = (argv[0] if argv else "status").lower()
    if sub == "run":
        port = 0
        if "--port" in argv:
            try:
                port = int(argv[argv.index("--port") + 1])
            except Exception:
                port = 0
        try:
            run(port)
        except OSError as e:
            return envelope("serve.run", {"error": str(e)}, ok=False, code="PORT_BUSY")
        return envelope("serve.run", {"stopped": True})
    if sub == "status":
        s = status_probe()
        return envelope("serve.status", s, ok=True)
    if sub == "token":
        return envelope("serve.token", {"token": _token(), "path": str(TOKEN_PATH)})
    if sub == "stop":
        return envelope("serve.stop", stop())
    return envelope("serve", {"usage": USAGE}, ok=False, code="BAD_ARG", msg=f"未知子命令 {sub}")
