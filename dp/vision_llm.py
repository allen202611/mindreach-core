# -*- coding: utf-8 -*-
"""本地视觉兜底：把第 6 档（模板/OCR）"看不清"的那一小段，交给本机 llama-server 上的视觉模型复核。

口径（用户 2026-12-20 定；2026-12-22 红队 B1/C4 收紧）：

* **只在中间地带调它**：模板匹配分 >0.85 直接用；0.60–0.85 才复核；<0.60 直接不点。
* **VLM 置信度三档**：<0.85 只提示不点；0.85–0.95 放行但点击后必须回读；≥0.95 才允许连续动作。
* 预处理：截图 → 只裁目标区域 → 长边缩到 ≤640 → JPEG q75（参数可配）；模型坐标在缩放图
  空间，返回前必须经 `restore_rect` 除回原图坐标（红队 B2）。
* 提示词固定要求"只返回 JSON"：窗口名/标题/目标控件文字/大致矩形 x,y,w,h/置信度 0–1。
  **解析失败一律算 LOW_CONFIDENCE，不动作**（宁可不动，不许瞎点）。
* 限流：单动作最多 1 次；单任务上限 N（默认 6）；同图同问命中 LRU 缓存不重复调；
  超时 30s 视同失败，直接降级到原有逻辑（模板/OCR），不许卡住。
* 生命周期：按需懒加载；闲置 `idle_minutes`（默认 15）整批卸载预算/缓存；结果缓存与复核记录
  封顶（LRU / 环形）；`status` 暴露预算数、缓存条数与内存口径（红队 C4）。
* 后端可切：默认 `http://127.0.0.1:8899`，配置 `vision_llm.base_url/model` 可改成任何
  OpenAI 兼容地址（客户有显卡就换大模型，改一行地址）。**不接云端、不烧额度。**
* 服务没起：先跑 `C:\\Apps\\llama\\start-vision.ps1`，`/health` 10 秒内不为 ok →
  判定"本地视觉不可用"，走原有降级，立即返回，不阻塞。

实测（本机，Qwen2.5-VL-3B Q4_K_M）：
- 900×1440 原图：53.9 s；640 长边 + JPEG q75（≈19 KB）：11.3 s，能正确读出窗口标题；
- 常驻内存约 5.1 GB。
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import i18n

DEFAULT_BASE_URL = "http://127.0.0.1:8899"
DEFAULT_MODEL = "qwen2.5-vl-3b"
START_SCRIPT = Path(r"C:\Apps\llama\start-vision.ps1")
# 请求痕迹：每次真正发请求前触碰一次，供 vision-host.py 判定"是否有人在用"（2026-12-23）
ACTIVITY_FILE = Path(r"D:\Models\vision\guard.request")

# 合并打分门槛（与 a11y_visual.CONF_MIN 对齐；2026-12-22 红队 B1 收紧）
CONF_MIN = 0.85        # 放行下限：低于它只提示、不点
CONF_RECHECK = 0.85    # 回读下限：[0.85, 0.95) 档位点击后必须回读复核
CONF_GO = 0.95         # 连续动作下限：≥0.95 才允许不回读连续动作
TEMPLATE_ASK_FLOOR = 0.60  # 模板分低于它连 VLM 都不问（直接不点）；不随放行门槛下调
# 兼容旧名（a11y_visual 仍 import SCORE_GO / SCORE_MID）
SCORE_GO = CONF_MIN
SCORE_MID = CONF_MIN
DEFAULT_TIMEOUT = 30.0
DEFAULT_LONG_SIDE = 640
DEFAULT_JPEG_Q = 75
DEFAULT_MAX_PER_TASK = 6
DEFAULT_IDLE_MIN = 15.0      # 闲置超过 N 分钟 → 整批卸载预算/缓存，释放常驻内存
DEFAULT_CACHE_MAX = 32       # 单任务结果缓存 LRU 上限（条）
DEFAULT_RECORDS_MAX = 20     # 单任务复核记录环形上限（条）
DEFAULT_RESIDENT_MB = 5100   # 本地 VLM 常驻估值（Qwen2.5-VL-3B Q4_K_M，实测约 5.1GB）
HEALTH_WAIT = 10.0

PROMPT = (
    "你是屏幕控件的定位助手。只允许输出一个 JSON 对象，不要任何解释、不要代码块、不要多余文字。\n"
    "JSON 字段固定为：\n"
    '  "window": 窗口名（字符串，认不出填空串），\n'
    '  "title": 窗口标题（字符串，认不出填空串），\n'
    '  "target": 目标控件的文字或名称（字符串），\n'
    '  "rect": 控件在图中的像素矩形 [x, y, w, h]（整数；认不出填 []），\n'
    '  "found": 是否真的看到了该控件（true/false），\n'
    '  "confidence": 你对自己给的矩形的把握，0 到 1 的小数。\n'
    "看不清就 found=false、rect=[]、confidence<=0.3。\n"
    "要找的控件描述：{hint}\n"
)


def _cfg(cfg: dict | None) -> dict:
    """接受两种入参：原始 config（含 ``vision_llm`` 段）或已展开的配置（含 base_url/start_script）。"""
    if isinstance(cfg, dict) and "vision_llm" not in cfg and "base_url" in cfg \
            and "start_script" in cfg:
        return cfg                      # 已经是展开后的配置，别二次包了（否则会退回默认地址）
    d = {
        "base_url": DEFAULT_BASE_URL,
        "model": DEFAULT_MODEL,
        "timeout_s": DEFAULT_TIMEOUT,
        "long_side": DEFAULT_LONG_SIDE,
        "jpeg_quality": DEFAULT_JPEG_Q,
        "max_per_task": DEFAULT_MAX_PER_TASK,
        "idle_minutes": DEFAULT_IDLE_MIN,
        "cache_max": DEFAULT_CACHE_MAX,
        "records_max": DEFAULT_RECORDS_MAX,
        "auto_start": True,
        "start_script": str(START_SCRIPT),
        "enabled": True,
    }
    raw = ((cfg or {}).get("vision_llm") or {}) if isinstance(cfg, dict) else {}
    d.update({k: v for k, v in raw.items() if v is not None})
    return d


# ---------------------------------------------------------------- 预处理

def prep_jpeg(img_bytes: bytes | None = None, image=None, rect=None,
              long_side: int = DEFAULT_LONG_SIDE, quality: int = DEFAULT_JPEG_Q) -> dict:
    """截图 → 裁目标区域 → 长边 ≤long_side → JPEG q{quality}。

    入参可以是 PNG/JPEG 字节，或 PIL.Image（内存态，便于脱机自测）。
    返回 ``{"bytes","w","h","crop","scale","orig_w","orig_h","ms"}``；
    ``scale = 缩放图宽高 / 裁剪后原图宽高``，模型坐标在缩放图空间，
    必须经 :func:`restore_rect` 除回原图坐标后再叠加窗口偏移（红队 B2）。
    """
    from PIL import Image

    t0 = time.perf_counter()
    im = image or Image.open(io.BytesIO(img_bytes))
    im = im.convert("RGB")
    full_w, full_h = im.size
    crop = None
    if rect and len(rect) == 4:
        x, y, w, h = (int(v) for v in rect)
        if w > 0 and h > 0:
            x = max(0, x)
            y = max(0, y)
            im = im.crop((x, y, min(im.width, x + w), min(im.height, y + h)))
            crop = [x, y, im.width, im.height]
    w0, h0 = im.size
    scale = min(1.0, float(long_side) / max(1, max(w0, h0)))
    if scale < 1.0:
        im = im.resize((max(1, round(w0 * scale)), max(1, round(h0 * scale))),
                       Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=int(quality), optimize=True)
    return {"bytes": buf.getvalue(), "w": im.width, "h": im.height, "crop": crop,
            "scale": scale, "orig_w": full_w, "orig_h": full_h,
            "crop_w": w0, "crop_h": h0,
            "ms": round((time.perf_counter() - t0) * 1000, 1)}


def restore_rect(prep: dict, model_rect) -> list[int]:
    """模型在缩放图空间给的矩形 → 原图（裁剪后）空间整数矩形（红队 B2）。

    步骤：除缩放比 → 加裁剪偏移 → 夹回原图边界。往返误差 ≤1px（离线断言覆盖）。
    解析不出矩形返回空列表，调用方按未命中处理。
    """
    if not model_rect or len(model_rect) != 4:
        return []
    try:
        mx, my, mw, mh = (float(v) for v in model_rect)
    except (TypeError, ValueError):
        return []
    scale = float(prep.get("scale") or 1.0)
    if scale <= 0:
        scale = 1.0
    crop = prep.get("crop") or None
    cx, cy = (crop[0], crop[1]) if crop else (0, 0)
    ow, oh = int(prep.get("orig_w") or 0), int(prep.get("orig_h") or 0)
    x = cx + mx / scale
    y = cy + my / scale
    w = mw / scale
    h = mh / scale
    if ow > 0:
        x = max(0.0, min(x, float(ow) - 1.0))
        w = max(1.0, min(w, float(ow) - x))
    if oh > 0:
        y = max(0.0, min(y, float(oh) - 1.0))
        h = max(1.0, min(h, float(oh) - y))
    return [int(round(x)), int(round(y)), int(round(w)), int(round(h))]


# ---------------------------------------------------------------- 服务

def health(base_url: str = DEFAULT_BASE_URL, timeout: float = 1.5) -> dict:
    url = base_url.rstrip("/") + "/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read(2048).decode("utf-8", "replace")
            ok = r.status == 200 and "\"ok\"" in body
            return {"ok": bool(ok), "status": r.status, "body": body[:200]}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _find_shell() -> str | None:
    """找可用的 PowerShell 解释器：优先 pwsh，退 Windows PowerShell（都用绝对路径，别靠 PATH）。"""
    import shutil
    for cand in ("pwsh", "powershell"):
        p = shutil.which(cand)
        if p:
            return p
    for p in (r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",):
        if Path(p).exists():
            return p
    return None


def ensure_service(cfg: dict | None = None, wait_s: float = HEALTH_WAIT) -> dict:
    """确保本地视觉服务可用：健康就直接用；不在就拉起 start-vision.ps1，最多等 wait_s 秒。"""
    c = _cfg(cfg)
    base = str(c["base_url"])
    h = health(base)
    if h.get("ok"):
        return {"ok": True, "started": False, "base_url": base}
    if not c.get("auto_start"):
        return {"ok": False, "why": "服务未起且 auto_start=false", "base_url": base}
    try:
        import subprocess
        sh = _find_shell()
        if not sh:
            return {"ok": False, "why": "找不到 pwsh / powershell.exe，无法拉起", "base_url": base}
        subprocess.Popen([sh, "-NoProfile", "-ExecutionPolicy", "Bypass",
                          "-File", str(c["start_script"])],
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        return {"ok": False, "why": f"拉起失败: {type(e).__name__}: {e}", "base_url": base}
    deadline = time.time() + float(wait_s)
    while time.time() < deadline:
        time.sleep(0.6)
        if health(base).get("ok"):
            return {"ok": True, "started": True, "base_url": base}
    return {"ok": False, "why": f"{wait_s:.0f}s 内 /health 不为 ok", "base_url": base}


# ---------------------------------------------------------------- 解析

_JSON_BLOB = re.compile(r"\{.*\}", re.S)


def parse_reply(text: str) -> dict:
    """模型回复 → 规范化学典。解析失败返回 ``{"ok": False, "code": "LOW_CONFIDENCE"}``。"""
    raw = (text or "").strip()
    if not raw:
        return {"ok": False, "code": "LOW_CONFIDENCE", "why": "空回复"}
    # 兼容模型偶尔套 ```json ```，以及前后带解释的情况
    body = raw
    m = _JSON_BLOB.search(raw)
    if m:
        body = m.group(0)
    try:
        obj = json.loads(body)
    except Exception as e:
        return {"ok": False, "code": "LOW_CONFIDENCE", "why": f"不是 JSON: {e}", "raw": raw[:120]}
    if not isinstance(obj, dict):
        return {"ok": False, "code": "LOW_CONFIDENCE", "why": "顶层不是对象", "raw": raw[:120]}
    rect = obj.get("rect") or []
    if not (isinstance(rect, (list, tuple)) and len(rect) == 4):
        rect = []
    try:
        rect = [int(v) for v in rect]
    except Exception:
        rect = []
    try:
        conf = float(obj.get("confidence", 0))
    except Exception:
        conf = 0.0
    conf = max(0.0, min(1.0, conf))
    found = bool(obj.get("found")) and bool(rect) and conf > 0
    return {
        "ok": True,
        "found": found,
        "window": str(obj.get("window") or ""),
        "title": str(obj.get("title") or ""),
        "target": str(obj.get("target") or ""),
        "rect": rect,
        "confidence": round(conf, 3),
        "raw": raw[:200],
    }


def _chat(cfg: dict, jpeg: bytes, hint: str) -> dict:
    """POST /v1/chat/completions；失败/超时统一返回 {ok: False}，绝不抛。"""
    c = _cfg(cfg)
    # 出站前第二道闸：即使上层漏判，这里也绝不发请求（零出站硬保证）
    from . import modelgate
    g2 = modelgate.require("vision_llm._chat", command="vision._chat", cfg=cfg)
    if not g2.get("ok"):
        return {"ok": False, "code": "NO_MODEL", "gate": g2,
                "msg": i18n.t("err.NO_MODEL")}
    b64 = base64.b64encode(jpeg).decode("ascii")
    payload = {
        "model": c["model"],
        "temperature": 0.0,
        "max_tokens": 220,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": PROMPT.replace("{hint}", str(hint or "目标控件"))},
                {"type": "image_url",
                 "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ],
        }],
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(str(c["base_url"]).rstrip("/") + "/v1/chat/completions",
                                 data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    try:  # 触碰请求痕迹：宿主据此判断闲置，别让服务在我们还在用它时就退出
        ACTIVITY_FILE.parent.mkdir(parents=True, exist_ok=True)
        ACTIVITY_FILE.touch()
    except Exception:
        pass
    try:
        with urllib.request.urlopen(req, timeout=float(c["timeout_s"])) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        return {"ok": False, "code": "VISION_UNAVAILABLE" if isinstance(e, urllib.error.URLError)
                else "VISION_TIMEOUT",
                "why": f"{type(e).__name__}: {e}",
                "ms": round((time.perf_counter() - t0) * 1000, 1)}
    try:
        text = body["choices"][0]["message"]["content"]
    except Exception:
        return {"ok": False, "code": "VISION_BAD_BODY", "why": "响应里没有 choices[0].message.content",
                "ms": round((time.perf_counter() - t0) * 1000, 1)}
    out = parse_reply(text if isinstance(text, str) else json.dumps(text))
    out["ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return out


# ---------------------------------------------------------------- 限流 / 缓存

class Budget:
    """单任务预算：LRU 结果缓存 + 每动作 1 次 + 全任务 N 次 + 环形复核记录。"""

    def __init__(self, max_per_task: int = DEFAULT_MAX_PER_TASK,
                 cache_max: int = DEFAULT_CACHE_MAX,
                 records_max: int = DEFAULT_RECORDS_MAX):
        self.max_per_task = int(max_per_task)
        self.cache_max = int(cache_max)
        self.records_max = int(records_max)
        self.calls = 0
        self.cache: dict[str, dict] = {}
        self._cache_order: list[str] = []
        self._action_seen: dict[str, bool] = {}
        self.records: list[dict] = []
        self.last_active = time.time()

    def key_of(self, jpeg: bytes, hint: str) -> str:
        h = hashlib.sha1()
        h.update(str(hint or "").encode("utf-8"))
        h.update(jpeg or b"")
        return h.hexdigest()[:16]

    def try_call(self, action_id: str, jpeg: bytes, hint: str) -> dict:
        """返回 ``{"allowed":bool,"cached":dict|None,"why":str}``。"""
        k = self.key_of(jpeg, hint)
        if k in self.cache:
            self._touch(k)
            return {"allowed": False, "cached": self.cache[k], "why": "cache"}
        if self._action_seen.get(action_id):
            return {"allowed": False, "cached": None, "why": "同一动作已问过一次"}
        if self.calls >= self.max_per_task:
            return {"allowed": False, "cached": None,
                    "why": f"本任务已用满 {self.max_per_task} 次"}
        self._action_seen[action_id] = True
        self.calls += 1
        self.last_active = time.time()
        return {"allowed": True, "key": k, "why": "ok"}

    def _touch(self, key: str) -> None:
        if key in self._cache_order:
            self._cache_order.remove(key)
        self._cache_order.append(key)

    def remember(self, key: str, result: dict) -> None:
        """LRU 写入：超上限逐出最久未用条目（红队 C4：缓存无界）。"""
        if not key:
            return
        self.cache[key] = result
        self._touch(key)
        while len(self._cache_order) > self.cache_max:
            old = self._cache_order.pop(0)
            self.cache.pop(old, None)

    def note_record(self, record: dict) -> None:
        """环形复核记录：超上限丢最旧一条（红队 C4：records 无界）。"""
        self.last_active = time.time()
        self.records.append(record)
        while len(self.records) > self.records_max:
            self.records.pop(0)


_BUDGETS: dict[str, Budget] = {}


def budget_for(task_id: str, max_per_task: int = DEFAULT_MAX_PER_TASK,
               cache_max: int = DEFAULT_CACHE_MAX,
               records_max: int = DEFAULT_RECORDS_MAX) -> Budget:
    b = _BUDGETS.get(task_id)
    if b is None or b.max_per_task != int(max_per_task) \
            or b.cache_max != int(cache_max) or b.records_max != int(records_max):
        b = Budget(max_per_task, cache_max, records_max)
        _BUDGETS[task_id] = b
    return b


def reset_budget(task_id: str | None = None) -> None:
    if task_id is None:
        _BUDGETS.clear()
    else:
        _BUDGETS.pop(task_id, None)


def idle_prune(idle_minutes: float | None = None, now: float | None = None) -> dict:
    """闲置超期的预算整批卸载（含 LRU 缓存与复核记录），释放常驻内存（红队 C4）。

    返回 ``{"dropped": [task_id...], "remaining": N}``；无任务超期时 dropped 为空。
    """
    idle_min = float(idle_minutes if idle_minutes is not None else DEFAULT_IDLE_MIN)
    t0 = now if now is not None else time.time()
    cutoff = t0 - idle_min * 60.0
    dropped: list[str] = []
    for tid, b in list(_BUDGETS.items()):
        if b.last_active < cutoff:
            _BUDGETS.pop(tid, None)
            dropped.append(tid)
    return {"dropped": dropped, "remaining": len(_BUDGETS)}


def cache_stats() -> dict:
    """当前常驻的预算 / 缓存条目 / 复核记录条数（供 status 与压测断言）。"""
    return {"budgets": len(_BUDGETS),
            "cache_entries": sum(len(b.cache) for b in _BUDGETS.values()),
            "records": sum(len(b.records) for b in _BUDGETS.values())}


# ---------------------------------------------------------------- 合并打分

def decide(template_score: float | None, vision: dict | None) -> dict:
    """合并模板分与视觉复核结果，给出最终是否动手。纯函数，便于单测。

    档位（红队 B1，阈值写死为常量）：
      * 模板 ≥0.85 → 直走模板；
      * 视觉 confidence <0.85 → 只提示不点；
      * 0.85–0.95 → 放行，但 ``requires_recheck=True``（点击后必须回读复核）；
      * ≥0.95 → ``continuous_ok=True``（才允许不回读连续动作）。
    """
    ts = float(template_score or 0.0)
    if ts >= SCORE_GO:
        return {"use": True, "path": "template", "score": round(ts, 3), "rect": None,
                "requires_recheck": False, "continuous_ok": False}
    if ts < TEMPLATE_ASK_FLOOR:
        return {"use": False, "path": "none", "score": round(ts, 3),
                "why": f"模板只有 {ts:.2f}（<{TEMPLATE_ASK_FLOOR}），不点",
                "requires_recheck": False, "continuous_ok": False}
    v = vision or {}
    conf = float(v.get("confidence") or 0.0)
    if not (v.get("ok") and v.get("found") and v.get("rect")):
        return {"use": False, "path": "none", "score": round(conf or ts, 3),
                "why": (v.get("why") or ("视觉说没看到" if v else "没有视觉复核结果")),
                "requires_recheck": False, "continuous_ok": False}
    if conf < CONF_MIN:
        return {"use": False, "path": "none", "score": round(conf, 3),
                "why": f"视觉把握 {conf:.2f} < {CONF_MIN}，只提示不点",
                "requires_recheck": False, "continuous_ok": False}
    requires_recheck = conf < CONF_GO
    return {"use": True, "path": "vision", "score": round(conf, 3),
            "rect": list(v["rect"]), "target": v.get("target") or "",
            "requires_recheck": requires_recheck,
            "continuous_ok": not requires_recheck}


def recheck(hwnd: int, hint: str, rect, cfg: dict, template_score: float,
            action_id: str = "default", task_id: str = "default",
            frame=None, frame_bytes: bytes | None = None) -> dict:
    """中间地带复核入口：截目标区域 → 问视觉 → 合并打分。

    返回 ``{"use":bool,"path":"template|vision|none","rect":[...]|None,"why":str,"meta":{...}}``
    任何失败（服务不可用/超时/解析失败/超预算）都返回 ``use=False`` 且带 why，调用方走原降级。
    """
    c = _cfg(cfg)
    # 模型总闸（红队 E2）：关闭态不调视觉模型，直接降级走模板/原生路径
    from . import modelgate
    gate = modelgate.require("vision_llm.recheck", command="vision.recheck", cfg=cfg)
    if not gate.get("ok"):
        return {"use": False, "path": "none",
                "why": i18n.t("err.NO_MODEL", default="NO_MODEL：模型总闸关闭，未调视觉模型"),
                "meta": {"gate": gate}}
    t0 = time.perf_counter()
    meta: dict = {"template_score": round(float(template_score or 0), 3)}
    if not c.get("enabled"):
        return {"use": False, "path": "none", "why": "vision_llm.enabled=false", "meta": meta}

    ts = float(template_score or 0.0)
    if ts >= SCORE_GO:
        return {"use": True, "path": "template", "rect": None, "why": "模板已足够", "meta": meta}
    if ts < TEMPLATE_ASK_FLOOR:
        return {"use": False, "path": "none", "rect": None,
                "why": f"模板只有 {ts:.2f}（<{TEMPLATE_ASK_FLOOR}），不点", "meta": meta}

    svc = ensure_service(c)
    meta["service"] = svc
    if not svc.get("ok"):
        return {"use": False, "path": "none", "rect": None, "why": f"本地视觉不可用：{svc.get('why')}",
                "meta": meta}

    prep = prep_jpeg(frame_bytes, image=frame, rect=rect,
                     long_side=int(c["long_side"]), quality=int(c["jpeg_quality"]))
    meta["image"] = {"w": prep["w"], "h": prep["h"], "crop": prep["crop"], "ms": prep["ms"],
                     "kb": round(len(prep["bytes"]) / 1024, 1),
                     "scale": prep["scale"], "orig": [prep["orig_w"], prep["orig_h"]]}

    b = budget_for(task_id, int(c["max_per_task"]),
                    cache_max=int(c["cache_max"]), records_max=int(c["records_max"]))
    slot = b.try_call(action_id, prep["bytes"], hint)
    meta["budget"] = {"allowed": slot["allowed"], "why": slot["why"], "calls": b.calls,
                      "max": b.max_per_task, "cache_entries": len(b.cache)}
    if not slot["allowed"]:
        cached = slot.get("cached")
        if cached:
            meta["cached"] = True
            d = decide(ts, cached)
            d["meta"] = meta
            return d
        return {"use": False, "path": "none", "rect": None, "why": f"视觉限流：{slot['why']}",
                "meta": meta}

    v = _chat(c, prep["bytes"], hint)
    # B2：模型坐标在缩放图空间，先除回原图坐标再交给上层映射屏幕
    if v.get("rect"):
        v["rect"] = restore_rect(prep, v["rect"])
    meta["vision"] = {k: v.get(k) for k in ("ok", "found", "confidence", "rect", "target",
                                           "ms", "code", "why")}
    if slot.get("key"):
        b.remember(slot["key"], v)
    b.note_record({"action": action_id,
                   **{k: v.get(k) for k in ("ok", "found", "code", "ms")}})
    d = decide(ts, v)
    d["meta"] = meta
    d["meta"]["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return d


def _resident_mb() -> float | None:
    """本进程常驻 RSS（MB）；无 psutil 时返回 None，不抛。模型服务在独立进程，
    这里只给本侧预算/缓存占用，模型侧常驻估值见 ``model_resident_mb_estimate``。"""
    try:
        import psutil  # type: ignore
        return round(psutil.Process().memory_info().rss / 1024 / 1024, 1)
    except Exception:  # noqa: BLE001
        return None


def status(cfg: dict | None = None) -> dict:
    c = _cfg(cfg)
    h = health(str(c["base_url"]))
    st = cache_stats()
    return {"ok": True, "base_url": c["base_url"], "model": c["model"],
            "timeout_s": c["timeout_s"], "long_side": c["long_side"],
            "jpeg_quality": c["jpeg_quality"], "max_per_task": c["max_per_task"],
            "idle_minutes": float(c["idle_minutes"]),
            "cache_max": int(c["cache_max"]), "records_max": int(c["records_max"]),
            "budgets": st["budgets"], "cache_entries": st["cache_entries"],
            "records": st["records"],
            "resident_mb": _resident_mb(),
            "model_resident_mb_estimate": DEFAULT_RESIDENT_MB,
            "health": h}
