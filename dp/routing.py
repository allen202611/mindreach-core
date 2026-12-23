# -*- coding: utf-8 -*-
"""L2 模型层：多通道自动降级路由。

职责：
  - 按 config.json 顶层键 `llm_routing` 的 order 依次尝试三条通道；
  - 单通道失败（HTTP 401/403/429/5xx、连接错误、超时、响应解析失败）即跳下一路；
  - 每通道内部按 `retries` 做短退避重试（默认 1 次，退避 0.3s），不做长重试；
  - 每次尝试/降级/成功都追加审计：自有事件流 `logs/llm.jsonl`，并向
    `logs/ladder.jsonl` 追加兼容结构行（phase="llm"，可被既有控制台读取）；
  - 通道状态持久化到 `logs/llm_state.json`；`status()` 供控制台读取。

只用标准库（urllib / http.server / json），不引入新依赖。
缺 key 只让该通道 configured=false，不影响进程启动与其它通道。
"""
from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from .util import ROOT, now_iso, load_config
from . import modelgate

LLM_LOG = ROOT / "logs" / "llm.jsonl"
LADDER_LOG = ROOT / "logs" / "ladder.jsonl"
STATE_FILE = ROOT / "logs" / "llm_state.json"

# 配置缺失时的兜底路由表（与 config.json llm_routing 保持一致）
# 0.12.2 起改为 TokenHub 单 key 统管：同一 base_url 下换模型做降级。
TH_BASE = "https://tokenhub.tencentmaas.com/v1"
TH_KEY_ENV = "TOKENHUB_API_KEY"
TH_MODELS = ["hy4-flash", "glm-5.3-flash", "deepseek-v4.1-flash"]

DEFAULT_ROUTING: dict[str, Any] = {
    "provider": "tokenhub",
    "base_url": TH_BASE,
    "api_key_env": TH_KEY_ENV,
    "order": list(TH_MODELS),
    "channels": {
        m: {
            "enabled": True, "provider": "tokenhub",
            "base_url": TH_BASE, "api_key_env": TH_KEY_ENV,
            "model": m, "vision_model": "",
            "max_tokens": 1024, "timeout_s": 40, "retries": 1,
        }
        for m in TH_MODELS
    },
}

FALLBACK_BACKOFF_S = 0.3


class Router:
    """多通道降级路由器。"""

    def __init__(self, cfg: dict | None = None, route_cfg: dict | None = None,
                 llm_log: Path | None = None, ladder_log: Path | None = None,
                 state_file: Path | None = None):
        self.cfg = cfg if cfg is not None else load_config()
        # 只采用配置里显式声明的 llm_routing；配置缺失时通道为空，
        # 不用内置默认表去探测进程环境里可能存在的真实 key（避免测试误触真实接口）。
        self.route = route_cfg or self.cfg.get("llm_routing") or {"order": [], "channels": {}}
        self.llm_log = Path(llm_log) if llm_log else LLM_LOG
        self.ladder_log = Path(ladder_log) if ladder_log else LADDER_LOG
        self.state_file = Path(state_file) if state_file else STATE_FILE
        self._state: dict[str, dict] = {}
        self._load_state()

    # ---------------------------------------------------------------- 配置解析
    def _channels(self) -> list[dict]:
        order = self.route.get("order") or []
        chans = self.route.get("channels") or {}
        # 顶层默认值（provider/base_url/api_key_env/超时/重试）可被单通道覆盖，
        # 这样 TokenHub 这类「同源多模型」只写一次 base_url 与 key。
        shared = {k: self.route.get(k) for k in
                  ("provider", "base_url", "api_key_env",
                   "max_tokens", "timeout_s", "retries")}
        out: list[dict] = []
        for name in order:
            ch = dict(chans.get(name) or {})
            for k, v in shared.items():
                if v not in (None, "") and ch.get(k) in (None, ""):
                    ch[k] = v
            ch["name"] = name
            out.append(ch)
        return out

    @staticmethod
    def _key_env(ch: dict) -> str:
        return str(ch.get("api_key_env") or "").strip()

    def _configured(self, ch: dict) -> bool:
        if not bool(ch.get("enabled", True)):
            return False
        key_env = self._key_env(ch)
        if not key_env or not os.environ.get(key_env):
            return False
        if not str(ch.get("model") or "").strip():
            return False
        return True

    def _model_for(self, ch: dict, vision: bool) -> str:
        if vision and str(ch.get("vision_model") or "").strip():
            return str(ch["vision_model"]).strip()
        return str(ch.get("model") or "").strip()

    # ---------------------------------------------------------------- 状态持久化
    def _load_state(self) -> None:
        try:
            self._state = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            self._state = {}

    def _save_state(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(
                json.dumps(self._state, ensure_ascii=False, indent=2),
                encoding="utf-8")
        except Exception:
            pass

    def _note_ok(self, ch: dict, model: str) -> None:
        name = ch["name"]
        prev = self._state.get(name) or {}
        self._state[name] = {
            "configured": True,
            "model": model,
            "last_ok_ts": now_iso(),
            "last_error": prev.get("last_error"),
            "last_error_ts": prev.get("last_error_ts"),
        }
        self._save_state()

    def _note_fail(self, ch: dict, model: str, err: str) -> None:
        name = ch["name"]
        prev = self._state.get(name) or {}
        self._state[name] = {
            "configured": self._configured(ch),
            "model": model,
            "last_ok_ts": prev.get("last_ok_ts"),
            "last_error": err,
            "last_error_ts": now_iso(),
        }
        self._save_state()

    # ---------------------------------------------------------------- 审计
    def _append(self, path: Path, row: dict) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _audit_row(self, ch: dict, model: str, ok: bool, err: str | None,
                   latency_ms: float, vision: bool, reason: str | None = None,
                   to_provider: str | None = None, event: str = "attempt",
                   used_reasoning: bool | None = None) -> dict:
        return {
            "ts": now_iso(),
            "tier": "L2",
            "task_id": "",
            "step": None,
            "phase": "llm",
            "rule": "",
            "event": event,
            "provider": ch["name"],
            "model": model,
            "ok": bool(ok),
            "err": err,
            "latency_ms": round(float(latency_ms), 1),
            "vision": bool(vision),
            "configured": self._configured(ch),
            "reason": reason,
            "from_provider": ch["name"],
            "to_provider": to_provider,
            "used_reasoning": used_reasoning,
        }

    def _record_attempt(self, ch: dict, model: str, ok: bool, err: str | None,
                        latency_ms: float, vision: bool,
                        reason: str | None = None, to_provider: str | None = None,
                        event: str = "attempt",
                        used_reasoning: bool | None = None) -> None:
        row = self._audit_row(ch, model, ok, err, latency_ms, vision, reason,
                              to_provider, event, used_reasoning)
        # 自有事件流
        self._append(self.llm_log, row)
        # 兼容既有 ladder.jsonl 结构（列不缺，允许追加额外键）
        self._append(self.ladder_log, row)

    # ---------------------------------------------------------------- HTTP 调用
    @staticmethod
    def _parse(body: Any) -> tuple[str, str, str]:
        """返回 (content, reasoning_content, finish_reason)。

        TokenHub 上的推理类模型会把内容放在 message.reasoning_content，
        小 max_tokens 时 message.content 可能是空串；两者都要读。
        """
        try:
            choice = body["choices"][0]
            msg = choice.get("message") or {}
        except (KeyError, IndexError, TypeError) as e:
            raise ValueError(f"响应结构无法解析: {e}") from e
        content = msg.get("content")
        content = "" if content is None else str(content).strip()
        reasoning = msg.get("reasoning_content")
        reasoning = "" if reasoning is None else str(reasoning).strip()
        return content, reasoning, str(choice.get("finish_reason") or "")

    def _post_channel(self, ch: dict, messages: list[dict], vision: bool,
                      temperature: float | None, max_tokens: int | None) -> dict:
        # 出站前第二道闸：即便入口被绕过，urlopen 之前再拦一次（fail-closed）。
        gate = modelgate.require("routing.outbound", command="post_channel",
                                 cfg=self.cfg)
        if not gate["ok"]:
            return {"ok": False, "code": "NO_MODEL", "site": "routing.outbound",
                    "gate": gate, "model": ch.get("model", "")}
        base = str(ch.get("base_url") or "").rstrip("/")
        if base.endswith(("/v1", "/v2", "/v3", "/v4")):
            url = base + "/chat/completions"
        else:
            url = base + "/v1/chat/completions"
        key_env = self._key_env(ch)
        key = os.environ.get(key_env) or ""
        headers = {"Accept": "application/json",
                    "Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        model = self._model_for(ch, vision)
        mt = max_tokens if max_tokens is not None else ch.get("max_tokens")
        timeout_s = float(ch.get("timeout_s", 30))

        def _once(mt_value) -> dict:
            payload: dict[str, Any] = {"model": model, "messages": messages,
                                       "stream": False}
            payload["temperature"] = (float(temperature)
                                      if temperature is not None else 0.1)
            if mt_value:
                payload["max_tokens"] = int(mt_value)
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers=headers,
                                         method="POST")
            t0 = time.perf_counter()
            try:
                with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                latency_ms = (time.perf_counter() - t0) * 1000
                content, reasoning, finish = self._parse(body)
                return {"ok": True, "text": content, "reasoning": reasoning,
                        "finish": finish, "model": model,
                        "latency_ms": latency_ms}
            except urllib.error.HTTPError as e:
                latency_ms = (time.perf_counter() - t0) * 1000
                code = {401: "AUTH_401", 403: "AUTH_403", 429: "RATE_429"}.get(
                    e.code, f"SERVER_{e.code}" if 500 <= e.code < 600 else f"HTTP_{e.code}")
                return {"ok": False, "code": code,
                        "err": f"HTTP {e.code}: {e.reason}",
                        "model": model, "latency_ms": latency_ms}
            except (socket.timeout, TimeoutError) as e:
                latency_ms = (time.perf_counter() - t0) * 1000
                return {"ok": False, "code": "TIMEOUT", "err": f"请求超时: {e}",
                        "model": model, "latency_ms": latency_ms}
            except urllib.error.URLError as e:
                latency_ms = (time.perf_counter() - t0) * 1000
                reason = e.reason
                if isinstance(reason, (socket.timeout, TimeoutError)):
                    return {"ok": False, "code": "TIMEOUT",
                            "err": f"请求超时: {reason}", "model": model,
                            "latency_ms": latency_ms}
                return {"ok": False, "code": "NET",
                        "err": f"网络不可达: {reason}", "model": model,
                        "latency_ms": latency_ms}
            except (ValueError, json.JSONDecodeError) as e:
                latency_ms = (time.perf_counter() - t0) * 1000
                return {"ok": False, "code": "BAD_RESPONSE",
                        "err": f"响应解析失败: {e}", "model": model,
                        "latency_ms": latency_ms}
            except Exception as e:  # 兜底：不让单通道异常炸掉整轮
                latency_ms = (time.perf_counter() - t0) * 1000
                return {"ok": False, "code": "EXC",
                        "err": f"{type(e).__name__}: {e}", "model": model,
                        "latency_ms": latency_ms}

        res = _once(mt)
        if not res.get("ok"):
            return res
        if res["text"]:
            res["used_reasoning"] = False
            return res
        # content 为空：先尝试加长 max_tokens 重来一次（推理模型常见），
        # 仍为空但有 reasoning 时直接取 reasoning，别把空串当成功结果。
        base_mt = int(mt or 0) or 512
        if res.get("reasoning"):
            res2 = _once(min(max(base_mt * 2, 1024), 4096))
            if res2.get("ok") and res2.get("text"):
                res2["used_reasoning"] = False
                res2["latency_ms"] = res["latency_ms"] + res2["latency_ms"]
                return res2
            res["text"] = res["reasoning"]
            res["used_reasoning"] = True
            res["err"] = "EMPTY_CONTENT_USED_REASONING"
            return res
        return {"ok": False, "code": "EMPTY_CONTENT",
                "err": f"响应 content 与 reasoning_content 均为空 (finish={res.get('finish')})",
                "model": model, "latency_ms": res["latency_ms"]}

    # ---------------------------------------------------------------- 对外 API
    @staticmethod
    def _normalize(messages: list[Any] | None, system: str | None) -> list[dict]:
        msgs: list[dict] = []
        if system and str(system).strip():
            msgs.append({"role": "system", "content": str(system)})
        for m in (messages or []):
            if isinstance(m, str):
                msgs.append({"role": "user", "content": m})
            elif isinstance(m, dict):
                msgs.append({"role": str(m.get("role") or "user"),
                             "content": m.get("content") or ""})
        return msgs

    def chat(self, messages: list[Any] | None = None, vision: bool = False,
             system: str | None = None, temperature: float | None = None,
             max_tokens: int | None = None) -> dict:
        """按 order 依次尝试；全部失败返回 LLM_ALL_CHANNELS_FAILED 与每通道原因。

        成功返回 {"ok": True, "provider", "model", "text", "latency_ms", "fallbacks"}。
        无任何已配置通道返回 {"ok": False, "code": "LLM_NO_CHANNEL", ...}。
        总闸关闭时在出站之前返 NO_MODEL，不发任何请求。
        """
        gate = modelgate.require("routing.chat", command="router.chat", cfg=self.cfg)
        if not gate["ok"]:
            self._record_attempt({"name": "router"}, "", False, "NO_MODEL", 0.0,
                                 vision, event="gate_blocked")
            return {"ok": False, "code": "NO_MODEL", "site": "routing.chat",
                    "gate": gate}
        msgs = self._normalize(messages, system)
        all_chans = self._channels()
        ready = [c for c in all_chans if self._configured(c)]
        skipped = [c["name"] for c in all_chans if not self._configured(c)]
        if not ready:
            self._record_attempt(
                {"name": "router"}, "", False,
                "no_llm_channel_configured（三通道均缺 key）", 0.0, vision,
                event="no_channel")
            return {"ok": False, "code": "LLM_NO_CHANNEL",
                    "errors": {k: "configured=false" for k in skipped},
                    "channels": skipped}

        errors: dict[str, str] = {}
        prev_ch: dict | None = None
        prev_model = ""
        prev_err: str | None = None
        prev_lat = 0.0
        fallbacks = 0
        for idx, ch in enumerate(ready):
            model = self._model_for(ch, vision)
            retries_raw = ch.get("retries", 1)
            attempts = 1 + max(0, int(retries_raw if retries_raw is not None else 1))
            res: dict[str, Any] = {}
            for attempt in range(attempts):
                res = self._post_channel(ch, msgs, vision, temperature, max_tokens)
                if res["ok"] or attempt >= attempts - 1:
                    break
                time.sleep(FALLBACK_BACKOFF_S)
            if res["ok"]:
                self._note_ok(ch, model)
                if prev_ch is not None:
                    # 降级成功：记一条 provider_fallback 审计（原因、耗时、切换后通道）
                    self._record_attempt(
                        prev_ch, prev_model, False, prev_err, prev_lat,
                        vision, reason=prev_err, to_provider=ch["name"],
                        event="provider_fallback")
                self._record_attempt(ch, model, True,
                                     res.get("err") if res.get("used_reasoning") else None,
                                     res["latency_ms"], vision, event="channel_ok",
                                     used_reasoning=res.get("used_reasoning"))
                return {"ok": True, "provider": ch["name"], "model": model,
                        "text": res["text"], "latency_ms": res["latency_ms"],
                        "fallbacks": fallbacks,
                        "used_reasoning": bool(res.get("used_reasoning"))}
            errors[ch["name"]] = f"{res['code']}: {res['err']}"
            self._note_fail(ch, model, errors[ch["name"]])
            self._record_attempt(ch, model, False, errors[ch["name"]],
                                 res["latency_ms"], vision, event="channel_fail")
            prev_ch, prev_model, prev_err, prev_lat = ch, model, errors[ch["name"]], res["latency_ms"]
            fallbacks += 1

        self._record_attempt(
            {"name": "router"}, "", False, "LLM_ALL_CHANNELS_FAILED", 0.0, vision,
            event="all_failed")
        return {"ok": False, "code": "LLM_ALL_CHANNELS_FAILED", "errors": errors}

    # ---------------------------------------------------------------- 就绪探测
    def _base_url(self) -> str:
        base = str(self.route.get("base_url") or "").rstrip("/")
        if not base:
            chans = self._channels()
            base = str((chans[0].get("base_url") if chans else "") or "").rstrip("/")
        return base

    def models(self, timeout_s: float = 15.0) -> dict:
        """GET /v1/models：能通说明 base_url + key 都对。"""
        gate = modelgate.require("routing.models", command="router.models",
                                 cfg=self.cfg)
        if not gate["ok"]:
            return {"ok": False, "code": "NO_MODEL", "site": "routing.models",
                    "gate": gate}
        base = self._base_url()
        key_env = str(self.route.get("api_key_env") or (self._key_env(
            (self._channels() or [{}])[0]) if self._channels() else ""))
        key = os.environ.get(key_env or "") or ""
        if not base:
            return {"ok": False, "code": "NO_BASE_URL", "err": "未配置 base_url"}
        if not key:
            return {"ok": False, "code": "NO_KEY",
                    "err": f"环境变量 {key_env} 未设置"}
        url = base + "/models"
        req = urllib.request.Request(
            url, headers={"Accept": "application/json",
                          "Authorization": f"Bearer {key}"}, method="GET")
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=float(timeout_s)) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            latency_ms = (time.perf_counter() - t0) * 1000
            items = body.get("data") if isinstance(body, dict) else None
            ids = [str(x.get("id")) for x in (items or []) if isinstance(x, dict)]
            return {"ok": True, "count": len(ids), "models": ids[:12],
                    "latency_ms": latency_ms, "url": url, "key_env": key_env}
        except urllib.error.HTTPError as e:
            return {"ok": False, "code": f"HTTP_{e.code}",
                    "err": f"HTTP {e.code}: {e.reason}", "url": url,
                    "key_env": key_env}
        except Exception as e:
            return {"ok": False, "code": "NET",
                    "err": f"{type(e).__name__}: {e}", "url": url,
                    "key_env": key_env}

    def probe_ready(self, force: bool = False, ttl_s: int = 300) -> dict:
        """就绪判定：/v1/models 能通 + 至少一个模型 chat 成功。结果带 TTL 缓存。"""
        gate = modelgate.require("routing.probe", command="router.probe",
                                 cfg=self.cfg)
        if not gate["ok"]:
            return {"ok": False, "code": "NO_MODEL", "site": "routing.probe",
                    "gate": gate, "ready": False}
        cache_file = ROOT / "logs" / "llm_probe.json"
        if not force:
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                age = time.time() - float(cached.get("epoch") or 0)
                if age <= ttl_s:
                    out = dict(cached)
                    out["cached"] = True
                    out["age_s"] = round(age, 1)
                    return out
            except Exception:
                pass
        m = self.models()
        out: dict[str, Any] = {
            "ts": now_iso(), "epoch": time.time(),
            "models_ok": bool(m.get("ok")),
            "models_count": m.get("count"),
            "models_err": None if m.get("ok") else f"{m.get('code')}: {m.get('err')}",
            "base_url": self._base_url(),
            "chat_ok": False, "chat_model": None, "chat_err": None,
            "used_reasoning": None, "ready": False, "cached": False,
        }
        if m.get("ok"):
            for ch in self._channels():
                if not self._configured(ch):
                    continue
                model = self._model_for(ch, False)
                res = self._post_channel(ch, [{"role": "user", "content": "ping"}],
                                         False, 0.0, 32)
                if res.get("ok"):
                    out.update({"chat_ok": True, "chat_model": model,
                                "chat_ms": round(float(res["latency_ms"]), 1),
                                "used_reasoning": bool(res.get("used_reasoning"))})
                    break
                out["chat_err"] = f"{res.get('code')}: {res.get('err')}"
        out["ready"] = bool(out["models_ok"] and out["chat_ok"])
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(out, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
        except Exception:
            pass
        return out

    def status(self) -> dict:
        """通道状态供控制台读取；未配置显示 configured=false，不是错误。"""
        chans: list[dict] = []
        ready = False
        for ch in self._channels():
            cfg_flag = self._configured(ch)
            ready = ready or cfg_flag
            st = self._state.get(ch["name"]) or {}
            chans.append({
                "name": ch["name"],
                "provider": str(ch.get("provider") or ""),
                "model": self._model_for(ch, False),
                "vision_model": str(ch.get("vision_model") or ""),
                "api_key_env": self._key_env(ch),
                "base_url": str(ch.get("base_url") or ""),
                "configured": cfg_flag,
                "last_ok_ts": st.get("last_ok_ts"),
                "last_error": st.get("last_error"),
                "last_error_ts": st.get("last_error_ts"),
            })
        reason = None if ready else "no_llm_channel_configured（三通道均缺 key）"
        probe: dict = {}
        try:
            probe = json.loads((ROOT / "logs" / "llm_probe.json").read_text(
                encoding="utf-8"))
        except Exception:
            probe = {}
        return {"ready": ready, "reason": reason,
                "provider": str(self.route.get("provider") or ""),
                "base_url": self._base_url(),
                "key_env": str(self.route.get("api_key_env") or ""),
                "probe": {k: probe.get(k) for k in
                          ("ts", "models_ok", "models_count", "chat_ok",
                           "chat_model", "ready", "models_err", "chat_err")},
                "channels": chans}


# ---------------------------------------------------------------- 模块级便捷函数
_DEFAULT_ROUTER: Router | None = None


def _router(cfg: dict | None = None) -> Router:
    global _DEFAULT_ROUTER
    if _DEFAULT_ROUTER is None or cfg is not None:
        _DEFAULT_ROUTER = Router(cfg)
    return _DEFAULT_ROUTER


def chat(messages: list[Any] | None = None, vision: bool = False,
         system: str | None = None, temperature: float | None = None,
         max_tokens: int | None = None, cfg: dict | None = None) -> dict:
    return _router(cfg).chat(messages, vision=vision, system=system,
                             temperature=temperature, max_tokens=max_tokens)


def status(cfg: dict | None = None) -> dict:
    return _router(cfg).status()
