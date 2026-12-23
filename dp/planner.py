# -*- coding: utf-8 -*-
"""D 模块：模型无关规划器 + 行协议解析 + 执行循环。

行协议（一行一条）：
  click X,Y | dclick X,Y | rclick X,Y | move X,Y
  drag X1,Y1,X2,Y2 | scroll DX,DY
  key CTRL+S | type 文本 | wait 0.5 | shot
  uia <aiuia 命令行> | open <exe或路径> | ask <问题> | done <结论>

模型调用只走 urllib.request；无可用模型时 run() 直接返回 NO_MODEL，
不空转、不假装跑过。执行器经 dp.control.Control 延迟导入，缺失时鸭子类型降级。
"""
from __future__ import annotations

import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from typing import Any

from .util import Trace, envelope, load_config
from . import i18n
from .safety import Gate, json_safe
from .capture import png_to_data_url
from .vision import build_user_content, has_image_url

# 支持行协议的命令表（含参数个数语义，便于自检对照）
PROTOCOL = (
    "click", "dclick", "rclick", "move", "drag", "scroll", "key", "type",
    "wait", "shot", "uia", "open", "ask", "done", "clipboard", "waitfor",
    "clickref", "actref", "ext", "focus",
)


# ---------------------------------------------------------------- 行协议解析
def _pair(text: str) -> tuple[int, int]:
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 2:
        raise ValueError(f"坐标需要 X,Y，收到: {text!r}")
    try:
        return int(parts[0]), int(parts[1])
    except ValueError as e:
        raise ValueError(f"坐标必须是整数（可负），收到: {text!r}") from e


def _quad(text: str) -> tuple[int, int, int, int]:
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 4:
        raise ValueError(f"drag 需要 X1,Y1,X2,Y2，收到: {text!r}")
    try:
        return int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])
    except ValueError as e:
        raise ValueError(f"坐标必须是整数（可负），收到: {text!r}") from e


def _is_number(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def parse_line(line: str) -> dict:
    """解析一条行协议命令。

    返回 {"verb": str, "args": dict}；非法行抛 ValueError。
    """
    if line is None:
        raise ValueError("空命令行")
    s = line.strip()
    if not s:
        raise ValueError("空命令行")

    parts = s.split(None, 1)
    verb = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    if verb in ("click", "dclick", "rclick", "move"):
        x, y = _pair(rest)
        return {"verb": verb, "args": {"x": x, "y": y}}
    if verb == "drag":
        x1, y1, x2, y2 = _quad(rest)
        return {"verb": verb, "args": {"x1": x1, "y1": y1, "x2": x2, "y2": y2}}
    if verb == "scroll":
        dx, dy = _pair(rest)
        return {"verb": verb, "args": {"dx": dx, "dy": dy}}
    if verb == "key":
        if not rest:
            raise ValueError("key 缺少组合键，如 CTRL+S")
        return {"verb": verb, "args": {"combo": rest}}
    if verb == "type":
        if rest == "":
            raise ValueError("type 缺少文本")
        return {"verb": verb, "args": {"text": rest}}
    if verb == "wait":
        try:
            secs = float(rest)
        except ValueError as e:
            raise ValueError("wait 缺少秒数，如 wait 0.5") from e
        if secs < 0:
            raise ValueError("wait 秒数不能为负")
        return {"verb": verb, "args": {"seconds": secs}}
    if verb == "shot":
        if rest:
            raise ValueError("shot 无参数")
        return {"verb": verb, "args": {}}
    if verb == "uia":
        if not rest:
            raise ValueError("uia 缺少 aiuia 命令行")
        from .uia_verbs import parse_uia
        try:
            parsed = parse_uia(rest)
        except Exception as e:
            raise ValueError(str(e))
        if parsed["sub"] is None:
            return {"verb": verb, "args": {"cmdline": parsed["cmdline"]}}
        return {"verb": verb, "args": {"sub": parsed["sub"], "args": parsed["args"]}}
    if verb == "open":
        if not rest:
            raise ValueError("open 缺少 exe 或路径")
        return {"verb": verb, "args": {"target": rest}}
    if verb == "ask":
        if not rest:
            raise ValueError("ask 缺少问题")
        return {"verb": verb, "args": {"question": rest}}
    if verb == "clipboard":
        if not rest:
            raise ValueError("clipboard 缺动作: get 或 set <文本>")
        parts = rest.split(None, 1)
        action = parts[0].lower()
        if action not in ("get", "set"):
            raise ValueError(f"clipboard 动作只支持 get/set，收到: {action!r}")
        args: dict = {"action": action}
        if action == "set":
            if len(parts) < 2 or not parts[1]:
                raise ValueError("clipboard set 缺少文本")
            args["text"] = parts[1]
        return {"verb": verb, "args": args}
    if verb in ("clickref", "actref"):
        if not rest:
            raise ValueError(f"{verb} 缺少引用号，如 {verb} e03")
        seg = rest.split(None, 1)
        ref = seg[0].strip()
        op = "click" if verb == "clickref" else "invoke"
        value = None
        if len(seg) > 1 and seg[1].strip():
            sub = seg[1].split(None, 1)
            op = sub[0].strip().lower()
            if op == "set":
                if len(sub) < 2:
                    raise ValueError("actref set 缺少赋值内容")
                value = sub[1]
        return {"verb": verb, "args": {"ref": ref, "op": op, "value": value}}
    if verb == "waitfor":
        if not rest:
            raise ValueError("waitfor 缺标题/进程过滤词")
        seg = rest.rsplit(None, 1)
        timeout = 10.0
        filt = rest
        if len(seg) == 2 and _is_number(seg[1]):
            timeout = float(seg[1])
            filt = seg[0]
        return {"verb": verb, "args": {"filter": filt, "timeout_s": timeout}}
    if verb == "focus":
        if not rest:
            raise ValueError("focus 缺标题/进程过滤词")
        return {"verb": verb, "args": {"filter": rest}}
    if verb == "ext":
        if not rest:
            raise ValueError("ext 缺少工具名与 JSON 参数，如 ext peek {\"style\":\"blocks\"}")
        seg = rest.split(None, 1)
        tool = seg[0].strip()
        if not tool:
            raise ValueError("ext 缺少工具名")
        raw_args = seg[1].strip() if len(seg) > 1 else "{}"
        try:
            payload = json.loads(raw_args)
        except json.JSONDecodeError as e:
            raise ValueError(f"ext 参数 JSON 解析失败: {e}") from e
        if not isinstance(payload, dict):
            raise ValueError("ext 参数必须是 JSON 对象")
        return {"verb": verb, "args": {"tool": tool, "args": payload}}
    if verb == "done":
        return {"verb": verb, "args": {"conclusion": rest}}
    raise ValueError(f"未知命令: {verb!r}（支持: {' '.join(PROTOCOL)}）")


# ---------------------------------------------------------------- 模型客户端
class ModelError(Exception):
    """模型调用失败，带可读错误码。"""

    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code
        self.msg = msg


# ---- 供应商适配器：新增一种后端只需在这里加一个适配器并登记 ----
class _BaseAdapter:
    """适配器约定：build() 出请求三元组，parse() 从响应里取文本。"""

    needs_key: bool = False
    # 该协议是否支持 image_url 分段；不支持时客户端收到图片自动降级纯文本
    images: bool = False

    def build(self, client: "_ModelClient") -> tuple[str, dict, dict]:  # pragma: no cover
        raise NotImplementedError

    def parse(self, body: dict) -> str:  # pragma: no cover
        raise NotImplementedError


class _OpenAICompatAdapter(_BaseAdapter):
    """OpenAI 兼容协议：openai / ollama / deepseek / 通义 / 智谱等走这套。"""

    needs_key = True
    images = True

    def build(self, client: "_ModelClient") -> tuple[str, dict, dict]:
        base = client.base_url.rstrip("/")
        # 有的供应商版本段不是 v1（智谱是 /api/paas/v4），别硬拼 /v1
        if base.endswith(("/v1", "/v2", "/v3", "/v4")):
            url = base + "/chat/completions"
        else:
            url = base + "/v1/chat/completions"
        headers = {"Accept": "application/json",
                    "Content-Type": "application/json"}
        key = os.environ.get(client.api_key_env)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        content, degraded = build_user_content(client._user, client._images,
                                               self.images)
        if degraded:
            client._degraded = {"dropped_images": len(client._images),
                                 "reason": "adapter_no_image"}
        payload = {
            "model": client._model_for_mode(),
            "messages": [{"role": "system", "content": client._system},
                         {"role": "user", "content": content}],
            "temperature": client.temperature,
            "stream": False,
        }
        return url, headers, payload

    def parse(self, body: dict) -> str:
        try:
            return str(body["choices"][0]["message"]["content"]).strip()
        except (KeyError, IndexError, TypeError) as e:
            raise ModelError("BAD_RESPONSE", f"响应结构无法解析: {e}") from e


class _AnthropicAdapter(_BaseAdapter):
    """Anthropic Messages 协议。不带 OpenAI image_url 分段，收到图片降级纯文本。"""

    needs_key = True
    images = False

    def build(self, client: "_ModelClient") -> tuple[str, dict, dict]:
        url = client.base_url + "/v1/messages"
        headers = {"Accept": "application/json",
                    "Content-Type": "application/json",
                    "x-api-key": os.environ.get(client.api_key_env, ""),
                    "anthropic-version": "2023-06-01"}
        content, degraded = build_user_content(client._user, client._images,
                                               self.images)
        if degraded:
            client._degraded = {"dropped_images": len(client._images),
                                 "reason": "adapter_no_image"}
        payload = {"model": client._model_for_mode(), "max_tokens": 512,
                   "system": client._system, "messages": [{"role": "user", "content": content}]}
        return url, headers, payload

    def parse(self, body: dict) -> str:
        try:
            parts = body["content"]
            return "".join(p.get("text", "") for p in parts).strip()
        except (KeyError, TypeError) as e:
            raise ModelError("BAD_RESPONSE", f"响应结构无法解析: {e}") from e


# provider 名 -> 适配器；ollama 本地不强制密钥
_REGISTRY: dict[str, type[_BaseAdapter]] = {
    "ollama": _OpenAICompatAdapter,
    "openai": _OpenAICompatAdapter,
    "custom": _OpenAICompatAdapter,
    "zhipu": _OpenAICompatAdapter,
    "anthropic": _AnthropicAdapter,
}

# 供 setup 引导与 doctor 展示的供应商目录
PROVIDER_CATALOG: list[dict] = [
    {"provider": "ollama", "label": "本地 Ollama", "protocol": "openai-compatible",
     "needs_key": False, "default_base_url": "http://127.0.0.1:11434/v1",
     "example_model": "qwen2.5vl:7b"},
    {"provider": "openai", "label": "OpenAI 及兼容网关（DeepSeek/通义/智谱等）",
     "protocol": "openai-compatible", "needs_key": True,
     "default_base_url": "https://api.openai.com/v1", "example_model": "gpt-4o-mini"},
    {"provider": "zhipu", "label": "智谱 GLM（bigmodel.cn，版本段是 /api/paas/v4）",
     "protocol": "openai-compatible", "needs_key": True,
     "default_base_url": "https://open.bigmodel.cn/api/paas/v4",
     "example_model": "glm-4-flash-250414"},
    {"provider": "anthropic", "label": "Anthropic Claude", "protocol": "anthropic",
     "needs_key": True, "default_base_url": "", "example_model": "claude-3-5-sonnet-latest"},
    {"provider": "custom", "label": "自定义 OpenAI 兼容端点", "protocol": "openai-compatible",
     "needs_key": True, "default_base_url": "", "example_model": ""},
]


class _ModelClient:
    """provider 无关的 HTTP 客户端，全部 urllib.request；具体协议走适配器。"""

    def __init__(self, llm: dict):
        self.llm = llm or {}
        self.provider = str(self.llm.get("provider") or "ollama").lower()
        self.base_url = str(self.llm.get("base_url") or "").rstrip("/")
        self.text_model = str(self.llm.get("model") or "").strip()
        self.vision_model = str(self.llm.get("vision_model")
                                or self.text_model).strip()
        self.timeout_s = float(self.llm.get("timeout_s", 60))
        self.api_key_env = str(self.llm.get("api_key_env") or "QIAOSHOU_API_KEY")  # 历史标识，勿改（改了会断链）：环境变量名
        self.temperature = float(self.llm.get("temperature", 0.1))
        # chat 时由调用方填入，适配器 build() 读取
        self._system = ""
        self._user = ""
        self._images: list[str] = []
        self._mode: str = "text"
        self._degraded: dict | None = None

    @property
    def model(self) -> str:
        """当前模式选用的模型名（兼容旧引用）。"""
        return self._model_for_mode()

    def _model_for_mode(self) -> str:
        if self._mode == "vision" and self.vision_model:
            return self.vision_model
        return self.text_model

    def check(self, vision: bool = False) -> tuple[bool, str]:
        """不联网做可用性预检。返回 (ok, code)；vision=True 校验视觉模型。"""
        if self.provider not in _REGISTRY:
            return False, "BAD_PROVIDER"
        model = self.vision_model if vision else self.text_model
        if not model:
            return False, "NO_MODEL"
        adapter = _REGISTRY[self.provider]()
        if adapter.needs_key and not os.environ.get(self.api_key_env):
            return False, "NO_KEY"
        return True, "OK"

    def chat(self, system: str, user: str, images: list[str] | None = None,
             mode: str = "text") -> str:
        """发一轮对话。

        mode: "text" 走 llm.model；"vision" 走 llm.vision_model（调用方显式指定）。
        images: data URL 列表；协议不支持时适配器自动降级纯文本并在 _degraded 留标记。
        """
        self._mode = mode if mode in ("text", "vision") else "text"
        self._images = [u for u in (images or []) if u]
        self._degraded = None
        ok, reason = self.check(vision=self._mode == "vision")
        if not ok:
            raise ModelError(reason, f"模型不可用: {reason}")
        self._system, self._user = system, user
        try:
            adapter = _REGISTRY[self.provider]()
            url, headers, payload = adapter.build(self)
            body = self._post(url, payload, headers)
            return adapter.parse(body)
        except ModelError:
            raise
        except (socket.timeout, TimeoutError) as e:
            raise ModelError("TIMEOUT", f"模型请求超时: {e}") from e
        except urllib.error.HTTPError as e:
            raise ModelError(f"HTTP_{e.code}", f"HTTP {e.code}: {e.reason}") from e
        except urllib.error.URLError as e:
            raise ModelError("NET", f"网络不可达: {e.reason}") from e
        except Exception as e:
            raise ModelError("EXC", f"{type(e).__name__}: {e}") from e

    def _post(self, url: str, payload: dict, headers: dict) -> dict:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))


def _brief_result(res: Any, limit: int = 80) -> str:
    """把动作结果压成一行，回灌给模型当反馈（否则它会重复同一个动作）。"""
    if not isinstance(res, dict):
        return str(res)[:limit]
    if res.get("ok") is False:
        return f"失败 {res.get('code') or res.get('error')} {str(res.get('msg') or '')[:limit]}"
    for key in ("path", "found", "count", "text", "elements", "value"):
        if key in res:
            return f"成功 {key}={str(res[key])[:limit]}"
    return "成功"


def available(llm: dict) -> dict:
    """供 cli.doctor 调用：返回 {"ok": bool, "code": str, "msg": str}。"""
    try:
        ok, reason = _ModelClient(llm).check()
        return {"ok": ok, "code": reason, "msg": "" if ok else f"模型不可用: {reason}"}
    except Exception as e:
        return {"ok": False, "code": "EXC", "msg": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------- 规划器
_SYSTEM_PROMPT = (
    "你是桌面操作规划器。每次只输出一行命令，从下列协议里选一条：\n"
    "click X,Y | dclick X,Y | rclick X,Y | move X,Y | drag X1,Y1,X2,Y2 | "
    "scroll DX,DY | key 组合键 | type 文本 | wait 秒数 | shot | "
    "uia 命令行 | open 路径 | ask 问题 | clickref 引用号 [动作] | "
    "actref 引用号 动作 [值] | done 结论。\n"
    "点击优先用引用号：先用 uia snapshot/find 或 elements 拿到 aid，"
    "clickref 会先校验引用是否还指向同一个元素，再走语义动作并确认界面变化；"
    "坐标只在没有控件树时才用。不要输出解释、不要输出多行。"
)

_RISK_VERBS = {
    "move": "low", "scroll": "low", "key": "low", "type": "low",
    "wait": "low", "shot": "low", "clipboard": "low", "waitfor": "low",
    "focus": "low",
    "click": "medium", "dclick": "medium", "rclick": "medium",
    "drag": "medium", "open": "medium", "uia": "medium", "ext": "medium",
    "clickref": "medium", "actref": "medium",
}


class Planner:
    def __init__(self, cfg: dict, gate: Gate | None = None, control: Any = None,
                 perceiver: Any = None, trace: Trace | None = None,
                 model_client: _ModelClient | None = None,
                 confirm_auto: str | None = None):
        self.cfg = cfg or {}
        self.trace = trace or Trace("planner")
        self.gate = gate or Gate(self.cfg, trace=self.trace, confirm_auto=confirm_auto)
        self.perceiver = perceiver
        self._control = control
        self._ctl_import_failed = False
        self.model = model_client or _ModelClient(self.cfg.get("llm", {}))
        # 显式注入的模型客户端（自检/测试桩）不走路由，直接用注入客户端
        self._injected_client = model_client is not None
        # 模型输出一行解析失败时，允许把错误回灌后重出一行的次数
        self._parse_retries = int(self.cfg.get("llm", {}).get("parse_retries", 2))
        # 三级模型分层（规格 v1）：L0 规则 / L1 免费 / L2 升级；
        # 导入/加载失败置不可用标记，run() 拒绝进入自由模型循环（fail-closed）。
        self._ladder_unavailable = False
        try:
            from .ladder import Ladder
            self.ladder = Ladder(self.cfg, trace=self.trace)
        except Exception as e:
            self.ladder = None
            self._ladder_unavailable = True
            self.trace.event("ladder.unavailable", err=str(e)[:200])
        # L1 剧本（0.12.0）：骨架与动作白名单来自 rules/l1，模块缺失时退化
        self._playbook_unavailable = False
        try:
            from .playbook import Playbook
            self.playbook = Playbook(self.cfg, trace=self.trace)
        except Exception as e:
            self.playbook = None
            self._playbook_unavailable = True
            self.trace.event("playbook.unavailable", err=str(e)[:200])
        self._pb = None
        self._pb_contract = ""
        self._pb_entry_done = False
        self._l2_client = None
        self._router = None
        # 同动作连续重复抑制：相邻 N 轮相同 verb+args 即熔断交人
        self._last_sig: tuple | None = None
        self._repeat = 0

    @property
    def control(self):
        """延迟导入执行器；control.py 缺失时返回 None，_execute 里降级处理。"""
        if self._control is None and not self._ctl_import_failed:
            try:
                from .control import Control
                self._control = Control(self.cfg, trace=self.trace)
            except Exception as e:
                self._ctl_import_failed = True
                sys.stderr.write(
                    f"[mindreach] control.py 暂不可用，执行将降级: {e}\n")
        return self._control

    def run(self, goal: str, max_steps: int | None = None) -> dict:
        """规划执行循环。返回统一信封形态 dict。"""
        t0 = time.perf_counter()
        # 模型总闸（红队 E2）：关闭态在最前面就返，不感知、不规划、不调模型。
        # 注：确定性规则库有自己的入口（dp l0 run / --as），不受此闸影响。
        from . import modelgate
        gate = modelgate.require("planner.run", command="planner.run", cfg=self.cfg)
        if not gate.get("ok"):
            return envelope("run", ok=False, code="NO_MODEL",
                            msg=i18n.t("err.NO_MODEL"),
                            data={"gate": gate},
                            ms=(time.perf_counter() - t0) * 1000)
        limit = max_steps or int(self.cfg.get("llm", {}).get("max_steps", 40))
        ladder = self.ladder if (self.ladder is not None and self.ladder.enabled) else None
        if ladder is not None:
            ladder.begin_task(f"run-{int(time.time())}")
        # 先问一句 L0 接不接：接得住就允许"零模型"启动（没配 key 也能跑确定性任务）
        l0_ready = bool(ladder is not None and ladder.peek_l0(goal, self._windows_brief()))
        # 权限档位门禁（设计 §4）：上限 L0 时只允许规则库，绝不调模型；无规则可接就停手
        if ladder is not None and not ladder.tier_allows("L1") and not l0_ready:
            if ladder is not None:
                ladder.audit(tier="L1", ok=False, err="TIER_BLOCKED", phase="gate")
            return envelope("run", ok=False, code="TIER_BLOCKED",
                            msg=i18n.t("err.TIER_BLOCKED"),
                            ms=(time.perf_counter() - t0) * 1000)
        ok, reason = self.model.check()
        if not ok and not l0_ready:
            return envelope("run", ok=False, code=reason,
                            msg="没有可用模型，且 L0 无匹配规则，未进入执行循环",
                            ms=(time.perf_counter() - t0) * 1000)

        # 规则库/降级梯加载失败：不进自由模型循环，停手交人（L0_UNAVAILABLE）
        ladder_broken = self._ladder_unavailable or (
            ladder is not None and getattr(ladder, "l0_unavailable", False))
        if ladder_broken:
            return envelope("run", ok=False, code="L0_UNAVAILABLE",
                            msg=i18n.t("err.L0_UNAVAILABLE"),
                            ms=(time.perf_counter() - t0) * 1000)

        # 全局墙钟：各子等待虽有界，总时长必须有熔断（默认 600s 量级）
        max_wall_s = float(self.cfg.get("llm", {}).get("max_wall_s", 600))
        deadline = t0 + max_wall_s

        steps: list[dict] = []
        history: list[str] = []

        # L1 剧本：先绑定（只读、无副作用）；真正要调模型之前才跑开场步骤
        self._pb = None
        self._pb_contract = ""
        self._pb_entry_done = False
        if self.playbook is not None and getattr(self.playbook, "rules", None):
            try:
                self._pb = self.playbook.bind(goal, self._windows_brief())
                if self._pb:
                    self._pb_contract = self.playbook.contract()
                    self.trace.event("playbook.contract", rule=self._pb["rule"].get("id"))
            except Exception as e:
                self.trace.event("playbook.bind_error", err=str(e)[:200])
                self._pb = None
                self._pb_contract = ""
        conclusion: str | None = None

        for i in range(limit):
            if self.gate.stopped():
                return envelope("run", data={"steps": steps}, ok=False,
                                code="STOPPED", msg="急停触发（双 Esc）",
                                ms=(time.perf_counter() - t0) * 1000)
            if time.perf_counter() >= deadline:
                return envelope("run", data={"steps": steps}, ok=False,
                                code="TIME_BUDGET",
                                msg=i18n.t("err.TIME_BUDGET", budget_s=max_wall_s),
                                ms=(time.perf_counter() - t0) * 1000)

            # L1 剧本预算：步数 / 秒数 / 模型调用数任一超额即中止，不硬撑
            if self._pb is not None and self._pb_entry_done:
                why = self.playbook.over_budget()
                if why:
                    rid = str((self._pb.get("rule") or {}).get("id") or "")
                    self.playbook.unbind()
                    self._pb = None
                    self._pb_contract = ""
                    if self.ladder is not None:
                        self.ladder.note_fail(why)
                    return envelope("run", data={"steps": steps, "rule": rid}, ok=False,
                                    code=why, msg=f"L1 剧本 {rid} 预算用尽",
                                    ms=(time.perf_counter() - t0) * 1000)

            if self.perceiver is not None:
                try:
                    self.perceiver.snapshot()   # 每轮先刷新一帧，否则 describe 一直是空
                except Exception:
                    pass
            view = self.perceiver.describe() if self.perceiver is not None else ""
            wins = self._windows_brief()
            shot_path = self._latest_thumb()
            images = self._latest_thumb_data_url()
            mode = "vision" if images else "text"
            # 剧本 need_see=false → 强制纯文本模式：契约已经写清了要做什么，
            # 再把截图塞给视觉模型只会让它忽略契约（0.11.0 真机抽跑实测）。
            if self._pb is not None and not bool((self._pb.get("rule") or {}).get("need_see")):
                images, mode = [], "text"
            parsed = None
            prior_err: str | None = None
            raw = ""
            line = ""
            tier = "L1"
            # L3 门禁：L1 连续失败到阈值且 L2 也帮不上（无 key/配额 0）→ 停手交人，
            # 本步之后不再有任何自动动作，也不再调模型。
            if ladder is not None and ladder.want_l3():
                rep = ladder.l3_report(goal, reason="L1_CONSEC_FAIL_AND_L2_UNAVAILABLE")
                msg = str(rep.get("advice") or "")[:200]
                steps.append({"step": i + 1, "verb": "stop",
                              "args": {"reason": "L3_NEEDS_HUMAN"}, "allowed": False,
                              "result": "l3_handoff", "report": rep, "shot": shot_path})
                return envelope("run", {"conclusion": None, "steps": steps,
                                        "tier": "L3", "report": rep},
                                ok=False, code="L3_NEEDS_HUMAN", msg=msg,
                                ms=(time.perf_counter() - t0) * 1000)
            # L0：按规则计划一步步推进，命中即零成本（不出网、不调模型）
            if ladder is not None:
                try:
                    nxt = ladder.next_l0(goal, wins, self._foreground_exe(),
                                         env=self._l0_env())
                except Exception as e:                    # 规则引擎自身故障不能拖死主流程
                    self.trace.event("ladder.l0_error", step=i + 1, err=str(e)[:200])
                    ladder.abort_plan("L0_ENGINE_ERROR")
                    nxt = None
                if nxt and nxt.get("done"):
                    concl = str(nxt.get("done") or "已完成")
                    steps.append({"step": i + 1, "verb": "done",
                                  "args": {"conclusion": concl}, "allowed": True,
                                  "result": "l0_done", "rule": nxt.get("rule"),
                                  "shot": shot_path})
                    self.trace.event("step.l0_done", step=i + 1, rule=nxt.get("rule"))
                    return envelope("run", {"conclusion": concl, "steps": steps,
                                            "tier": "L0"},
                                    ms=(time.perf_counter() - t0) * 1000)
                if nxt and nxt.get("line"):
                    try:
                        parsed = parse_line(nxt["line"])
                        line = nxt["line"]
                        tier = "L0"
                        self.trace.event("ladder.l0", step=i + 1, rule=nxt.get("rule"),
                                         line=line)
                    except ValueError as e:
                        prior_err = str(e)
                        ladder.abort_plan("BAD_L0_LINE")

            # 剧本开场：确定性步骤先跑完再让模型开口；开场失败即作废整条剧本
            if parsed is None and self._pb is not None and not self._pb_entry_done:
                self._pb_entry_done = True
                if not self._playbook_entry(steps, history):
                    rid = str((self._pb.get("rule") or {}).get("id") or "")
                    self.trace.event("playbook.entry_fail", rule=rid)
                    if self.ladder is not None:
                        self.ladder.note_fail("L1_ENTRY_FAIL")
                    self.playbook.unbind()
                    self._pb = None
                    self._pb_contract = ""

            # 剧本声明了 entry_finish（「打开/确认可见」这类，开场不动手就该成立）时：
            # 开场步骤做完就直接按 checks 收尾，不再问模型。判据由 l0.evaluate_checks
            # 真跑（窗口/文件/剪贴板），不是模型自述；没声明该字段的剧本行为不变。
            rule_now = (self._pb or {}).get("rule") or {}
            if (parsed is None and self._pb is not None and self._pb_entry_done
                    and bool(rule_now.get("entry_finish"))):
                fin = self.playbook.finish(env=self._l0_env())
                rid = str(fin.get("rule") or "")
                if fin.get("ok"):
                    concl = str((self._pb.get("rule") or {}).get("title") or "已完成")
                    self.playbook.unbind()
                    self._pb = None
                    self._pb_contract = ""
                    if self.ladder is not None:
                        self.ladder.note_ok()
                        self.ladder.audit(tier="L1", rule_hit=rid, ok=True,
                                          checks=fin.get("checks"), phase="entry_done")
                    steps.append({"step": len(steps) + 1, "verb": "done",
                                  "args": {"conclusion": concl}, "allowed": True,
                                  "result": "l1_entry_done", "rule": rid,
                                  "checks": fin.get("checks")})
                    return envelope("run", {"conclusion": concl, "steps": steps,
                                            "tier": "L1", "rule": rid,
                                            "checks": fin.get("checks")},
                                    ms=(time.perf_counter() - t0) * 1000)

            for attempt in range(self._parse_retries + 1):
                if parsed is not None:
                    break
                try:
                    raw = self._chat(goal, view, prior_err, wins, history, images, mode)
                except ModelError as e:
                    return envelope("run", data={"steps": steps}, ok=False,
                                    code=e.code, msg=e.msg,
                                    ms=(time.perf_counter() - t0) * 1000)

                self.trace.event("model.chat", step=i + 1, mode=mode,
                                 images=len(images),
                                 degraded=bool(getattr(self.model, "_degraded", None)))

                line = ""
                if raw and raw.strip():
                    line = raw.strip().splitlines()[0].strip()
                self.trace.event("model.line", step=i + 1, line=line,
                                 attempt=attempt + 1, shot=shot_path)
                try:
                    parsed = parse_line(line)
                    break
                except ValueError as e:
                    prior_err = str(e)
                    self.trace.event("parse.bad", step=i + 1, line=line,
                                     err=prior_err, attempt=attempt + 1)
                    if attempt >= self._parse_retries:
                        if self.ladder is not None and self.ladder.enabled:
                            self.ladder.note_fail("BAD_LINE")
                        return envelope("run", data={"steps": steps}, ok=False,
                                        code="BAD_LINE",
                                        msg=f"第 {i + 1} 行协议解析失败（已重试 {self._parse_retries} 次）: {prior_err}",
                                        ms=(time.perf_counter() - t0) * 1000)

            verb = parsed["verb"]
            args = parsed["args"]
            if self._pb is not None and tier != "L0":
                self.playbook.note_step()

            # 模型常把按键写成 `type {enter}` / `type {ctrl+s}`：type 只发文字，
            # 这种「伪按键」会把字面 {enter} 打进目标窗口（0.11.0 真机抽跑实测）。
            # 按无效动作回灌，让模型改用 key，而不是照原样执行。
            if verb == "type" and re.fullmatch(
                    r"\{[\w+ \-]{1,24}\}", str(args.get("text") or "").strip()):
                history.append(f"{i + 1}. {line} -> 无效动作：type 不发按键，按键请用 key（如 key ENTER）")
                self.trace.event("step.pseudo_key", step=i + 1, line=line)
                steps.append({"step": i + 1, **parsed, "allowed": False,
                              "reason": "PSEUDO_KEY", "shot": shot_path})
                continue

            # 同动作连续重复抑制：相邻 repeat_limit 轮相同 verb+args 直接熔断交人
            sig = (verb, json_safe(args))
            if sig == self._last_sig:
                self._repeat += 1
            else:
                self._last_sig = sig
                self._repeat = 1
            repeat_limit = int(self.cfg.get("llm", {}).get("repeat_limit", 3))
            if self._repeat >= repeat_limit:
                if ladder is not None:
                    ladder.note_fail("L1_STALL")
                steps.append({"step": i + 1, **parsed, "allowed": False,
                              "reason": "L1_STALL", "shot": shot_path})
                self.trace.event("step.stall", step=i + 1, verb=verb, repeats=self._repeat)
                return envelope("run", {"conclusion": None, "steps": steps, "tier": "L3"},
                                ok=False, code="L1_STALL",
                                msg=i18n.t("err.L1_STALL"),
                                ms=(time.perf_counter() - t0) * 1000)

            # 剧本动作白名单：越界动作一律不执行，把原因回灌让模型重出一行
            if self._pb is not None and tier != "L0" and not self.playbook.allows(verb):
                allowed = " / ".join(str(v) for v in
                                     ((self._pb.get("rule") or {}).get("allowed_verbs") or []))
                history.append(f"{i + 1}. {line} -> 被剧本拒绝（只允许 {allowed}）")
                self.trace.event("playbook.reject_verb", step=i + 1, verb=verb)
                if self.playbook.stall():
                    rid = str((self._pb.get("rule") or {}).get("id") or "")
                    self.trace.event("playbook.stall", rule=rid)
                    if self.ladder is not None:
                        self.ladder.note_fail("L1_STALL")
                    self.playbook.unbind()
                    self._pb = None
                    self._pb_contract = ""
                continue

            action = {"verb": verb, "args": args,
                      "risk": _RISK_VERBS.get(verb, "low"), "note": line}
            chk = self.gate.check(action)

            if verb == "done":
                conclusion = args.get("conclusion", "")
                if self._pb is not None:
                    fin = self.playbook.finish(env=self._l0_env())
                    rid = str(fin.get("rule") or "")
                    steps.append({"step": i + 1, **parsed, "allowed": True,
                                  "result": "done", "shot": shot_path,
                                  "checks": fin.get("checks")})
                    if not fin.get("ok"):
                        self.trace.event("playbook.check_fail", rule=rid)
                        if self.ladder is not None:
                            self.ladder.note_fail("L1_CHECK_FAIL")
                        self.playbook.unbind()
                        self._pb = None
                        self._pb_contract = ""
                        return envelope("run", data={"steps": steps, "rule": rid},
                                        ok=False, code="L1_CHECK_FAIL",
                                        msg=f"L1 剧本 {rid} 收尾验收没过（模型自述不算成功）",
                                        ms=(time.perf_counter() - t0) * 1000)
                    self.playbook.unbind()
                    self._pb = None
                    self._pb_contract = ""
                    if self.ladder is not None:
                        self.ladder.note_ok()
                        self.ladder.audit(tier="L1", rule_hit=rid, ok=True,
                                          checks=fin.get("checks"))
                    return envelope("run", {"conclusion": conclusion, "steps": steps,
                                            "tier": "L1", "rule": rid,
                                            "checks": fin.get("checks")},
                                    ms=(time.perf_counter() - t0) * 1000)
                steps.append({"step": i + 1, **parsed, "allowed": True,
                              "result": "done", "shot": shot_path})
                return envelope("run", {"conclusion": conclusion, "steps": steps},
                                ms=(time.perf_counter() - t0) * 1000)

            if not chk["allow"]:
                steps.append({"step": i + 1, **parsed, "allowed": False,
                              "reason": chk["reason"], "shot": shot_path})
                history.append(f"{i + 1}. {line} -> 未执行({chk['reason']})")
                self.trace.event("step.skip", step=i + 1, verb=verb,
                                 reason=chk["reason"])
                continue

            if chk["need_confirm"] and not self.gate.confirm(action):
                steps.append({"step": i + 1, **parsed, "allowed": False,
                              "reason": "用户拒绝高危确认", "shot": shot_path})
                history.append(f"{i + 1}. {line} -> 用户拒绝执行")
                self.trace.event("step.deny", step=i + 1, verb=verb)
                continue

            res = self._execute(parsed)
            failed = isinstance(res, dict) and res.get("ok") is False
            if ladder is not None:
                if failed and tier == "L0":
                    ladder.abort_plan("EXEC_FAIL")   # L0 计划作废，本任务内不再触发该规则
                elif failed:
                    ladder.note_fail("EXEC_FAIL")
                else:
                    ladder.note_ok()
            steps.append({"step": i + 1, **parsed, "allowed": True,
                          "result": res, "shot": shot_path})
            history.append(f"{i + 1}. {line} -> {_brief_result(res)}")
            self.trace.event("step.exec", step=i + 1, verb=verb,
                             ok=bool(res.get("ok")) if isinstance(res, dict) else None)

        return envelope("run", {"conclusion": conclusion, "steps": steps,
                                "truncated": True},
                        ms=(time.perf_counter() - t0) * 1000)

    def run_script(self, lines: list[str], max_steps: int | None = None) -> dict:
        """不依赖模型的确定性执行：按给定行协议顺序跑，安全门与日志全程一致。

        用于两种场合：① 验证/回归（先 dry-run 看它会做什么，再 background 真跑）；
        ② 人已经想清楚步骤时，直接把步骤排成队列交给它执行。
        """
        t0 = time.perf_counter()
        limit = max_steps or len(lines)
        steps: list[dict] = []
        conclusion: str | None = None
        for i, raw in enumerate(lines[:limit]):
            if self.gate.stopped():
                return envelope("script", data={"steps": steps}, ok=False, code="STOPPED",
                                msg="急停触发（双 Esc）",
                                ms=(time.perf_counter() - t0) * 1000)
            line = (raw or "").strip()
            if not line or line.startswith("#"):
                continue
            try:
                parsed = parse_line(line)
            except ValueError as e:
                return envelope("script", data={"steps": steps}, ok=False, code="BAD_LINE",
                                msg=f"第 {i + 1} 行协议解析失败: {e}",
                                ms=(time.perf_counter() - t0) * 1000)
            verb, args = parsed["verb"], parsed["args"]
            action = {"verb": verb, "args": args,
                      "risk": _RISK_VERBS.get(verb, "low"), "note": line}
            chk = self.gate.check(action)
            if verb == "done":
                conclusion = args.get("conclusion", "")
                steps.append({"step": i + 1, **parsed, "allowed": True, "result": "done"})
                return envelope("script", {"conclusion": conclusion, "steps": steps},
                                ms=(time.perf_counter() - t0) * 1000)
            if not chk["allow"]:
                steps.append({"step": i + 1, **parsed, "allowed": False,
                              "reason": chk["reason"], "would_do": line})
                self.trace.event("step.skip", step=i + 1, verb=verb, reason=chk["reason"])
                continue
            if chk["need_confirm"] and not self.gate.confirm(action):
                steps.append({"step": i + 1, **parsed, "allowed": False,
                              "reason": "用户拒绝高危确认"})
                continue
            res = self._execute(parsed)
            steps.append({"step": i + 1, **parsed, "allowed": True, "result": res})
            self.trace.event("step.exec", step=i + 1, verb=verb, line=line,
                             ok=bool(res.get("ok")) if isinstance(res, dict) else None)
        return envelope("script", {"conclusion": conclusion, "steps": steps,
                                   "truncated": len(lines) > limit},
                        ms=(time.perf_counter() - t0) * 1000)

    def _playbook_entry(self, steps: list[dict], history: list[str]) -> bool:
        """L1 剧本开场：确定性步骤先跑，逐步过安全门；任一步失败即作废整条剧本。"""
        if self.playbook is None or self._pb is None:
            return True
        try:
            lines = self.playbook.entry()
        except Exception:
            lines = []
        for line in lines:
            try:
                parsed = parse_line(line)
            except ValueError as e:
                self.trace.event("playbook.entry_bad", line=line, err=str(e)[:120])
                return False
            action = {"verb": parsed["verb"], "args": parsed["args"],
                      "risk": _RISK_VERBS.get(parsed["verb"], "low"),
                      "note": f"[L1开场] {line}"}
            chk = self.gate.check(action)
            if not chk["allow"]:
                return False
            if chk["need_confirm"] and not self.gate.confirm(action):
                return False
            res = self._execute(parsed)
            steps.append({"step": len(steps) + 1, **parsed, "allowed": True,
                          "result": res, "tier": "L1-entry"})
            history.append(f"{len(steps)}. {line} -> {_brief_result(res)}")
            self.trace.event("playbook.entry_step", verb=parsed["verb"],
                             ok=bool(res.get("ok")) if isinstance(res, dict) else None)
            if isinstance(res, dict) and res.get("ok") is False:
                return False
        return True

    def _windows_brief(self, limit: int = 6) -> str:
        """把可见窗口标题压成一行，给纯文本模型补足语义（字符画看不出标题）。"""
        ctl = self.control
        if ctl is None or not hasattr(ctl, "window_list"):
            return ""
        try:
            rows = [w for w in ctl.window_list() if (w.get("title") or "").strip()]
        except Exception:
            return ""
        parts = [f"{w['title'].strip()[:40]}[{w.get('rect', [0, 0, 0, 0])[0]},"
                 f"{w.get('rect', [0, 0, 0, 0])[1]}]" for w in rows[:limit]]
        return " | ".join(parts)

    def _foreground_exe(self) -> str:
        """前台窗口的进程名，给 L0 的 exe_regex 用；取不到返回空串。"""
        ctl = self.control
        if ctl is None or not hasattr(ctl, "_exe_name"):
            return ""
        try:
            import ctypes
            import win32process
            hwnd = int(ctypes.windll.user32.GetForegroundWindow())
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            return ctl._exe_name(int(pid)) or ""
        except Exception:
            return ""

    def _l0_env(self):
        """L0 验收用的现场读取器（窗口/剪贴板/进程），按实例缓存。"""
        env = getattr(self, "_l0_env_obj", None)
        if env is None:
            try:
                from .l0 import LocalEnv
                env = LocalEnv()
            except Exception:
                env = None
            self._l0_env_obj = env
        return env

    def _chat(self, goal: str, view: str, prior_err: str | None,
              wins: str = "", history: list[str] | None = None,
              images: list[str] | None = None, mode: str = "text") -> str:
        """走三级分层的单轮对话：L2 达标时先试升级模型，否则走 L1 主模型。"""
        user = self._user_prompt(goal, view, prior_err, wins=wins, history=history)
        # 绑定剧本时把「骨架契约」追加到系统提示词：模型只能在给定动作集与里程碑里走
        sys_prompt = _SYSTEM_PROMPT
        if self._pb_contract:
            sys_prompt = _SYSTEM_PROMPT + "\n\n" + self._pb_contract
        if self.playbook is not None and self._pb is not None:
            try:
                self.playbook.note_call()
            except Exception:
                pass
        ladder = self.ladder if (self.ladder is not None and self.ladder.enabled) else None
        rid = (((self._pb or {}).get("rule") or {}).get("id")) if self._pb else None

        # 1) 默认走多通道路由：按 llm_routing.order 依次尝试，401/403/429/超时/5xx
        #    自动降级；通道切换与成败都由 routing 写审计。路由全挂/模块不可用时，
        #    退化到下面的旧单通道兼容分支再试一次。显式注入的桩客户端跳过路由。
        if not getattr(self, "_injected_client", False):
            try:
                from . import routing as _rt
                router = getattr(self, "_router", None)
                if router is None:
                    router = _rt.Router(self.cfg)
                    self._router = router
                rres = router.chat(
                    [{"role": "system", "content": sys_prompt},
                     {"role": "user", "content": user}],
                    vision=(mode == "vision"))
                if rres.get("ok"):
                    if ladder is not None:
                        ladder.note_ok()
                        ladder.audit(tier="L1", provider=rres["provider"],
                                     model=rres["model"], rule_hit=rid,
                                     latency_ms=rres["latency_ms"], ok=True)
                    return rres["text"]
            except Exception:
                # routing 自身异常：退化到旧兼容分支
                pass

        # ---- 兼容旧分支：L2 达标先试升级模型，否则走 L1 主模型（原有逻辑保留） ----
        # 剧本绑定期间不走 L2：全自由重规划会直接踩穿剧本的动作白名单
        if ladder is not None and self._pb is None and ladder.want_l2():
            l2 = self._l2_client_or_none()
            if l2 is not None:
                t0 = time.perf_counter()
                try:
                    raw = l2.chat(_SYSTEM_PROMPT, user, images=images, mode="text")
                    ladder.note_ok()
                    ladder.audit(tier="L2", provider="siliconflow", model=l2.text_model,
                                 latency_ms=(time.perf_counter() - t0) * 1000, ok=True)
                    self.trace.event("ladder.l2", ok=True)
                    return raw
                except ModelError as e:
                    ladder.audit(tier="L2", provider="siliconflow", model=l2.text_model,
                                 latency_ms=(time.perf_counter() - t0) * 1000,
                                 ok=False, err=e.code)
        t0 = time.perf_counter()
        raw = self.model.chat(sys_prompt, user, images=images, mode=mode)
        if ladder is not None:
            ladder.audit(tier="L1", provider=str(getattr(self.model, "provider", "stub")),
                         model=str(getattr(self.model, "model", "")), rule_hit=rid,
                         latency_ms=(time.perf_counter() - t0) * 1000, ok=True)
        return raw

    def _l2_client_or_none(self):
        """L2 客户端懒加载；没配 key 就返回 None（不阻断 L1）。"""
        if self._l2_client is not None:
            return self._l2_client
        if self.ladder is None:
            return None
        cfg = self.ladder.l2_cfg()
        if not cfg or not os.environ.get(cfg.get("api_key_env", "")):
            return None
        try:
            self._l2_client = _ModelClient(cfg)
        except Exception:
            return None
        return self._l2_client

    def _user_prompt(self, goal: str, view: str, prior_err: str | None = None,
                     wins: str = "", history: list[str] | None = None) -> str:
        base = f"目标: {goal}\n"
        if wins:
            base += f"可见窗口(标题[左上角x,y]): {wins}\n"
        if history:
            base += "已执行步骤:\n" + "\n".join(history[-8:]) + "\n"
        if view:
            base += f"当前屏幕视图(灰度字符画):\n{view}\n"
        base += "输出下一行命令:"
        if prior_err:
            base += f"\n上一条不符合行协议: {prior_err}。请只重新输出一行有效命令。"
        return base

    def _latest_thumb(self) -> str | None:
        """落一张当前帧缩略图并返回路径；感知层缺失或失败都返回 None。"""
        if self.perceiver is None or not hasattr(self.perceiver, "save_thumb"):
            return None
        try:
            return self.perceiver.save_thumb()
        except Exception:
            return None

    def _latest_thumb_data_url(self) -> list[str]:
        """取当前帧 PNG 字节并转 data URL；感知层缺失/失败返回空列表。"""
        if self.perceiver is None or not hasattr(self.perceiver, "screen"):
            return []
        try:
            png = self.perceiver.screen.thumb_png()
            url = png_to_data_url(png)
            return [url] if url else []
        except Exception:
            return []

    def _call_brain(self, tool: str, args: dict) -> dict:
        """经 HTTP 调本机登记的 brain 工具；信封原样回灌，失败给明确错误码。"""
        brain_cfg = self.cfg.get("brain", {}) or {}
        host = str(brain_cfg.get("host") or "127.0.0.1")
        port = brain_cfg.get("port") or 8787
        token_env = str(brain_cfg.get("token_env") or "DP_BRAIN_TOKEN")
        token = os.environ.get(token_env) or ""
        timeout = float(brain_cfg.get("timeout_s", 15))
        url = f"http://{host}:{port}/call"
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        payload = json.dumps({"tool": tool, "args": args or {}},
                             ensure_ascii=False).encode("utf-8")
        try:
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            if not isinstance(body, dict):
                return {"ok": False, "code": "BAD_RESPONSE", "msg": "brain 返回非 JSON 对象"}
            return body
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return {"ok": False, "code": "BRAIN_AUTH", "msg": "brain token 鉴权失败 (401)"}
            if e.code == 403:
                return {"ok": False, "code": "BRAIN_FORBIDDEN", "msg": "brain 来源被拒绝 (403)"}
            return {"ok": False, "code": "BRAIN_HTTP", "msg": f"HTTP {e.code}: {e.reason}"}
        except urllib.error.URLError as e:
            if isinstance(e.reason, (socket.timeout, TimeoutError)):
                return {"ok": False, "code": "BRAIN_TIMEOUT", "msg": f"brain 请求超时: {e.reason}"}
            return {"ok": False, "code": "BRAIN_OFFLINE", "msg": f"brain 不可达: {e.reason}"}
        except Exception as e:
            return {"ok": False, "code": "BRAIN_EXC", "msg": f"{type(e).__name__}: {e}"}

    def _execute(self, parsed: dict) -> dict:
        verb = parsed["verb"]
        a = parsed["args"]
        ctl = self.control

        if verb == "wait":
            time.sleep(min(a["seconds"], 10.0))
            return {"ok": True, "how": "sleep"}
        if verb == "shot":
            if self.perceiver is not None and hasattr(self.perceiver, "save_thumb"):
                return {"ok": True, "path": self.perceiver.save_thumb()}
            return {"ok": False, "code": "NO_PERCEIVER", "msg": "无感知层可存缩略图"}
        if verb == "uia":
            if "sub" in a:
                from .uia_verbs import run as uia_run
                return uia_run(a, hwnd=None, gate=self.gate, cfg=self.cfg,
                               timeout=25.0)
            try:
                from .uia_bridge import uia
                return uia(a["cmdline"])
            except Exception as e:
                return {"ok": False, "code": "UIA_UNAVAILABLE", "msg": str(e)}
        if verb == "focus":
            # 把按键送到目标窗口：按标题/进程名取第一个可见窗口并前置。
            # 发按键之前必须先 focus，否则 Ctrl+W 这类组合会落到别人的窗口上。
            if ctl is None:
                return {"ok": False, "code": "NO_CONTROL", "msg": "control.py 不可用"}
            try:
                rows = [w for w in ctl.window_list(a["filter"])
                        if (w.get("title") or "").strip()]
            except Exception as e:
                return {"ok": False, "code": "FOCUS_FAIL", "msg": str(e)}
            if not rows:
                return {"ok": False, "code": "NO_WINDOW",
                        "msg": f"没有标题/进程匹配 {a['filter']!r} 的可见窗口"}
            target = rows[0]
            res = ctl.window_focus(int(target["hwnd"]))
            if isinstance(res, dict) and res.get("ok"):
                body = dict(res.get("data") or {})
                body.update({"title": target.get("title"), "exe": target.get("exe"),
                             "candidates": len(rows)})
                return {"ok": True, **body}
            return res if isinstance(res, dict) else {"ok": False, "code": "FOCUS_FAIL"}
        if verb == "ext":
            return self._call_brain(a["tool"], a["args"])
        if verb == "ask":
            return {"ok": False, "code": "NONINTERACTIVE",
                    "msg": f"非交互环境，无法向用户提问: {a['question']}"}
        if verb == "open":
            if ctl is not None and hasattr(ctl, "open"):
                return ctl.open(a["target"])
            try:
                os.startfile(a["target"])  # type: ignore[attr-defined]
                return {"ok": True, "how": "startfile"}
            except Exception as e:
                return {"ok": False, "code": "OPEN_FAIL", "msg": str(e)}

        if verb == "clipboard":
            if ctl is None:
                return {"ok": False, "code": "NO_CONTROL", "msg": "control.py 不可用"}
            if a["action"] == "get":
                return ctl.clipboard_get()
            return ctl.clipboard_set(a.get("text", ""))
        if verb == "waitfor":
            if ctl is None:
                return {"ok": False, "code": "NO_CONTROL", "msg": "control.py 不可用"}
            return ctl.waitfor(a["filter"], a.get("timeout_s", 10.0))

        if verb in ("clickref", "actref"):
            try:
                from .act import act as _act
            except Exception as e:
                return {"ok": False, "code": "ACT_UNAVAILABLE", "msg": str(e)}
            return _act(ref=a["ref"], op=a.get("op") or "click",
                        value=a.get("value"), cfg=self.cfg, trace=self.trace)

        if ctl is None:
            return {"ok": False, "code": "NO_CONTROL",
                    "msg": "control.py 不可用，未执行该动作"}

        if verb == "click":
            return ctl.click(a["x"], a["y"])
        if verb == "dclick":
            return ctl.double_click(a["x"], a["y"])
        if verb == "rclick":
            return ctl.right_click(a["x"], a["y"])
        if verb == "move":
            return ctl.move(a["x"], a["y"])
        if verb == "drag":
            return ctl.drag(a["x1"], a["y1"], a["x2"], a["y2"])
        if verb == "scroll":
            return ctl.scroll(a["dx"], a["dy"])
        if verb == "key":
            return ctl.key(a["combo"])
        if verb == "type":
            return ctl.type_text(a["text"])
        return {"ok": False, "code": "BAD_VERB", "msg": verb}


# ---------------------------------------------------------------- 自检
def selftest(cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    cases: list[dict] = [
        {"line": "click 100,200", "verb": "click",
         "args": {"x": 100, "y": 200}},
        {"line": "dclick -50,300", "verb": "dclick",
         "args": {"x": -50, "y": 300}},
        {"line": "rclick 1920,1080", "verb": "rclick",
         "args": {"x": 1920, "y": 1080}},
        {"line": "move -900,-87", "verb": "move",
         "args": {"x": -900, "y": -87}},
        {"line": "drag 0,0,100,200", "verb": "drag",
         "args": {"x1": 0, "y1": 0, "x2": 100, "y2": 200}},
        {"line": "scroll -12,8", "verb": "scroll",
         "args": {"dx": -12, "dy": 8}},
        {"line": "key CTRL+SHIFT+S", "verb": "key",
         "args": {"combo": "CTRL+SHIFT+S"}},
        {"line": "type 你好，世界", "verb": "type",
         "args": {"text": "你好，世界"}},
        {"line": "wait 0.5", "verb": "wait", "args": {"seconds": 0.5}},
        {"line": "shot", "verb": "shot", "args": {}},
        {"line": "uia find name=确定", "verb": "uia",
         "args": {"cmdline": "find name=确定"}},
        {"line": "open notepad.exe", "verb": "open",
         "args": {"target": "notepad.exe"}},
        {"line": "ask 下一步点哪里？", "verb": "ask",
         "args": {"question": "下一步点哪里？"}},
        {"line": "clipboard get", "verb": "clipboard",
         "args": {"action": "get"}},
        {"line": "clipboard set 你好，世界", "verb": "clipboard",
         "args": {"action": "set", "text": "你好，世界"}},
        {"line": "waitfor 记事本 5", "verb": "waitfor",
         "args": {"filter": "记事本", "timeout_s": 5.0}},
        {"line": "waitfor Edge", "verb": "waitfor",
         "args": {"filter": "Edge", "timeout_s": 10.0}},
        {"line": "done 任务完成", "verb": "done",
         "args": {"conclusion": "任务完成"}},
        {"line": "ext peek {\"style\":\"blocks\"}", "verb": "ext",
         "args": {"tool": "peek", "args": {"style": "blocks"}}},
        {"line": "ext windows {}", "verb": "ext",
         "args": {"tool": "windows", "args": {}}},
    ]
    parsed_cases: list[dict] = []
    parse_ok = True
    for c in cases:
        try:
            got = parse_line(c["line"])
            match = got["verb"] == c["verb"] and got["args"] == c["args"]
            parsed_cases.append({"line": c["line"], "verb": got["verb"],
                                 "args": got["args"], "match": match})
            parse_ok = parse_ok and match
        except ValueError as e:
            parsed_cases.append({"line": c["line"], "error": str(e), "match": False})
            parse_ok = False

    bad_lines = ["", "click abc,1", "fly 1,2", "drag 1,2", "wait -1", "type",
                 "clipboard", "clipboard jump", "waitfor",
                 "ext peek {not-json}", "ext peek [1,2]"]
    bad_results: list[dict] = []
    bad_ok = True
    for bl in bad_lines:
        try:
            parse_line(bl)
            bad_results.append({"line": bl, "raised": False})
            bad_ok = False
        except ValueError as e:
            bad_results.append({"line": bl, "raised": True, "err": str(e)})

    # ---- 无模型主路径：桩客户端 check() 直接 NO_MODEL，离线成立、耗时 <5s，不空转 ----
    class _NoModelStub:
        def check(self, vision: bool = False) -> tuple[bool, str]:
            return False, "NO_MODEL"

        def chat(self, *a: Any, **k: Any) -> str:
            raise ModelError("NO_MODEL", "模型不可用: NO_MODEL")

    t0 = time.perf_counter()
    res = Planner(cfg, model_client=_NoModelStub(),
                  confirm_auto="deny").run("自检目标", max_steps=3)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    no_model_ok = (not res["ok"]
                   and (res.get("error") or {}).get("code") == "NO_MODEL"
                   and elapsed_ms < 5000)

    # 空模型配置离线预检也必须报 NO_MODEL（不删环境变量、不联网）
    empty = _ModelClient({"provider": "openai", "model": "", "vision_model": "",
                          "api_key_env": "QIAOSHOU_API_KEY", "base_url": ""})  # 历史标识，勿改（改了会断链）：环境变量名
    empty_ok, empty_code = empty.check()
    empty_model_ok = (not empty_ok and empty_code == "NO_MODEL")

    # ---- 多模态 payload 离线断言（桩适配器，不联网） ----
    offline_llm = {
        "provider": "openai",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "text-model",
        "vision_model": "vision-model",
        "api_key_env": "QIAOSHOU_API_KEY",  # 历史标识，勿改（改了会断链）：环境变量名
        "timeout_s": 5,
        "temperature": 0.1,
    }

    # 纯文本请求：user content 为字符串，不含 image_url 段，模型走 text-model
    c_text = _ModelClient(offline_llm)
    c_text._system, c_text._user = "sys", "下一步点哪里"
    _, _, payload_t = _REGISTRY["openai"]().build(c_text)
    user_t = payload_t["messages"][1]["content"]
    text_payload_ok = (isinstance(user_t, str) and not has_image_url(user_t)
                       and payload_t["model"] == "text-model")

    # 视觉请求：文本段 + image_url 段，模型走 vision-model
    c_vis = _ModelClient(offline_llm)
    c_vis._system, c_vis._user = "sys", "看这张截图"
    c_vis._images = ["data:image/png;base64,AAA"]
    c_vis._mode = "vision"
    _, _, payload_v = _REGISTRY["openai"]().build(c_vis)
    user_v = payload_v["messages"][1]["content"]
    vis_payload_ok = (isinstance(user_v, list)
                      and any(s.get("type") == "text" for s in user_v)
                      and has_image_url(user_v)
                      and payload_v["model"] == "vision-model")

    # 不支持图片的适配器（anthropic）：降级纯文本、不报错、留降级标记
    c_deg = _ModelClient({**offline_llm, "provider": "anthropic"})
    c_deg._system, c_deg._user = "sys", "看这张截图"
    c_deg._images = ["data:image/png;base64,AAA"]
    c_deg._mode = "vision"
    try:
        _, _, payload_d = _REGISTRY["anthropic"]().build(c_deg)
        user_d = payload_d["messages"][0]["content"]
        deg_payload_ok = (isinstance(user_d, str) and not has_image_url(user_d)
                          and c_deg._degraded is not None
                          and c_deg._degraded.get("dropped_images") == 1)
    except Exception:
        deg_payload_ok = False

    # ---- 桩模型闭环：带截图帧时，图片已附进发出的消息 ----
    class _CaptureStub:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        def check(self, vision: bool = False) -> tuple[bool, str]:
            return True, "OK"

        def chat(self, system: str, user: str, images: list[str] | None = None,
                 mode: str = "text") -> str:
            self.calls.append({"system": system, "user": user,
                               "images": list(images or []), "mode": mode})
            return "done 闭环完成"

    class _FakeScreen:
        def thumb_png(self, *a: Any, **k: Any) -> bytes:
            return b"\x89PNG\r\n\x1a\n" + b"0" * 32

    class _FakePerceiver:
        screen = _FakeScreen()

        def describe(self, frame: Any = None, style: str = "blocks") -> str:
            return "字符画视图"

        def save_thumb(self) -> str:
            return "C:/fake/shot.png"

    stub = _CaptureStub()
    pl = Planner(cfg, model_client=stub, perceiver=_FakePerceiver(),
                 confirm_auto="deny")
    loop_res = pl.run("闭环目标", max_steps=1)
    call = stub.calls[0] if stub.calls else {}
    loop_ok = (bool(loop_res["ok"]) and call.get("mode") == "vision"
               and len(call.get("images", [])) == 1
               and str(call["images"][0]).startswith("data:image/png;base64,"))

    # 重试次数从配置读取，默认 2
    retry_cfg = int(cfg.get("llm", {}).get("parse_retries", 2))
    retry_ok = Planner(cfg, confirm_auto="deny")._parse_retries == retry_cfg

    result = {
        "protocol_cases": parsed_cases,
        "protocol_count": len(cases),
        "parse_ok": parse_ok,
        "bad_lines": bad_results,
        "bad_lines_all_rejected": bad_ok,
        "parse_retries": retry_cfg,
        "no_model": {"ok": no_model_ok, "code": (res.get("error") or {}).get("code"),
                     "msg": (res.get("error") or {}).get("msg"), "ms": round(elapsed_ms, 1)},
        "empty_model": {"ok": empty_model_ok, "code": empty_code},
        "vision_payload": {
            "text_no_image": text_payload_ok,
            "vision_with_image": vis_payload_ok,
            "adapter_degrade": deg_payload_ok,
        },
        "stub_loop": {"ok": loop_ok, "calls": len(stub.calls),
                      "mode": call.get("mode"), "images": len(call.get("images", []))},
    }
    ok = (parse_ok and bad_ok and no_model_ok and retry_ok and empty_model_ok
          and text_payload_ok and vis_payload_ok and deg_payload_ok and loop_ok)
    return {"ok": ok, "result": result}


if __name__ == "__main__":
    r = selftest()
    print(envelope("selftest_planner", r, ok=r["ok"]))
    sys.exit(0 if r["ok"] else 1)

