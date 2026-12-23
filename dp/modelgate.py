# -*- coding: utf-8 -*-
"""模型总闸（红队 E 线 A2）：一个本地硬切断开关，关掉全部模型调用。

口径（与 rt-E A2 对齐，守住「不烧 token」红线②）：
  * 关闭态下任何模型调用点在**出站之前**被拦：直接返 ``NO_MODEL``，
    不联网、不起后台推理、不烧 token；本地确定性规则（L0）/ 本地离线
    语音（Piper / SAPI / sherpa-onnx）不属于模型调用，不受本闸影响。
  * 判定优先级：环境变量 ``DP_NO_MODEL=1`` 只能强制关、不能强制开；
    未设环境变量时读 ``config.model_gate.enabled``（缺省视为开，不改变现有行为）。
  * 拦截流水落 ``data/modelgate.jsonl``：只记 site / 时间 / 命令名，**不记提示词、
    不记响应内容**。
  * 写配置走 ``set_enabled``：先备份再合并写 `model_gate.enabled`，写完回读校验。

只用标准库；不引入新依赖。
"""
from __future__ import annotations

import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from .util import CONFIG_PATH, DATA, load_config, now_iso
from . import i18n

GATE_ENV = "DP_NO_MODEL"
AUDIT_FILE = DATA / "modelgate.jsonl"
BACKUP_DIR = DATA / "config-backups"

#: 站点名登记表（供日志/自检对照，调用方按调用点自取）
KNOWN_SITES = (
    "routing.chat", "routing.models", "routing.probe", "routing.outbound",
    "planner.run", "planner._chat",
    "vision_llm.recheck", "vision_llm._chat",
    "brain_server.kb_answer",
    "voice.tts.edge", "voice.tts.azure", "voice.asr.online",
    "llm.chat",
)


class ModelGateClosedError(Exception):
    """总闸关闭时抛；携带 site 与命令名，便于上层转成 NO_MODEL 信封。"""

    def __init__(self, site: str, command: str | None = None):
        self.site = site
        self.command = command
        super().__init__(f"model gate closed: site={site}")


def _env_forced_closed() -> bool:
    """环境变量是否强制关闭；只能关，不能开。"""
    return os.environ.get(GATE_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def _cfg_enabled(cfg: dict | None) -> bool:
    cfg = cfg if cfg is not None else load_config()
    mg = cfg.get("model_gate") or {}
    # 缺省视为开：不改变现有行为；只有显式 false 才关。
    return bool(mg.get("enabled", True))


def is_open(cfg: dict | None = None) -> bool:
    """总闸当前是否开放（允许模型调用）。

    环境变量 ``DP_NO_MODEL=1`` 强制关；其余情况由配置 `model_gate.enabled` 决定。
    """
    if _env_forced_closed():
        return False
    return _cfg_enabled(cfg)


def _audit_blocked(site: str, command: str | None) -> None:
    """记一条拦截流水：只记 site / 时间 / 命令，不记内容。"""
    row = {"ts": now_iso(), "event": "blocked", "site": site,
           "command": command or ""}
    try:
        AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        # 流水写失败不阻断拦截本身：闸必须 fail-closed。
        pass


def require(site: str, command: str | None = None,
            cfg: dict | None = None, raise_exc: bool = False) -> dict:
    """调用点出站前的统一判定。

    开放时返回 ``{"ok": True, "code": "GATE_OPEN", "site": site}``；
    关闭时记拦截流水并返回 ``{"ok": False, "code": "NO_MODEL", "site": ...,
    "command": ..., "ts": ...}``。``raise_exc=True`` 改为抛
    :class:`ModelGateClosedError`。
    """
    if is_open(cfg):
        return {"ok": True, "code": "GATE_OPEN", "site": site}
    _audit_blocked(site, command)
    if raise_exc:
        raise ModelGateClosedError(site, command)
    return {"ok": False, "code": "NO_MODEL", "site": site,
            "command": command or "", "msg": i18n.t("err.NO_MODEL"),
            "ts": now_iso()}


def _read_audit() -> list[dict]:
    rows: list[dict] = []
    try:
        for line in AUDIT_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    except Exception:
        pass
    return rows


def status(cfg: dict | None = None) -> dict:
    """当前态 + 被拦计数 + 最近一次拦截时间/site（只读，不联网）。"""
    rows = _read_audit()
    blocked = [r for r in rows if r.get("event") == "blocked"]
    last = blocked[-1] if blocked else None
    return {
        "open": is_open(cfg),
        "env_forced_closed": _env_forced_closed(),
        "config_enabled": _cfg_enabled(cfg),
        "blocked_count": len(blocked),
        "last_block": ({"ts": last.get("ts"), "site": last.get("site")}
                       if last else None),
        "audit_file": str(AUDIT_FILE),
    }


def set_enabled(enabled: bool, cfg_path: Path | None = None) -> dict:
    """合并写 `model_gate.enabled`：先备份 → 合并写 → 回读校验。

    环境变量强制关闭时不允许经配置打开（环境变量只能关不能开）。
    回读不一致返回 ``ok=False``，不抛穿。
    """
    enabled = bool(enabled)
    if enabled and _env_forced_closed():
        return {"ok": False, "code": "ENV_FORCES_CLOSED",
                "msg": f"{GATE_ENV}=1 强制关闭；环境变量只能关不能开"}

    path = Path(cfg_path or CONFIG_PATH)
    raw: dict[str, Any] = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            raw = {}

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = BACKUP_DIR / f"config-{stamp}.json"
    if path.exists():
        try:
            shutil.copy2(path, backup)
        except Exception:
            backup = None
    else:
        backup = None

    raw.setdefault("model_gate", {})
    raw["model_gate"]["enabled"] = enabled
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2),
                    encoding="utf-8")

    # 回读校验：磁盘上的真值必须等于写入值
    verified = False
    try:
        back = json.loads(path.read_text(encoding="utf-8-sig"))
        verified = bool((back.get("model_gate") or {}).get("enabled")) == enabled
    except Exception:
        verified = False

    return {"ok": verified, "enabled": enabled, "config": str(path),
            "backup": str(backup) if backup else None, "verified": verified}
