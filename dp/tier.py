# -*- coding: utf-8 -*-
"""权限档位（L0–L3）与能力开关。

设计依据：docs/部署与配置界面-设计v1.md §4。

规则（不是建议，代码里强制）：
- 档位是**上限**：L0 只跑规则库，L1 加单模型，L2 允许升级到 L2，L3 才允许提权/UIAccess。
- 降档立即生效（下一次任务即生效），升到 L3 必须「已提权 + UIAccess 探针通过」双过，否则拒绝并给原因。
- 每次切换写 logs/ladder.jsonl 的 `tier_change` / `switch_change` 行。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from . import doctor_env as denv
from .util import ROOT, load_config, CONFIG_PATH, now_iso

TIERS = ["L0", "L1", "L2", "L3"]
TIER_DESC = {
    "L0": "只做固定操作：只跑规则库，零模型调用、不出网",
    "L1": "加一点智能：L0 + 单模型（glm-4-flash）多步剧本",
    "L2": "允许更强模型：L1 失败后升级到 L2（要 key 且配额内，会产生外部调用与费用）",
    "L3": "高权限：允许 UIAccess 与提权窗口操作（需提权 + 签名 + Program Files，风险最高）",
}

# 能力开关：键 -> (默认值, 说明)
SWITCHES = {
    "rules_l0": (True, "L0 规则库（零成本确定性操作）"),
    "playbook_l1": (True, "L1 剧本（单模型多步）"),
    "escalate_l2": (True, "L2 升级（更强模型，按档位与配额）"),
    "handoff_l3": (True, "L3 停手交人（连续失败后生成人工交接报告）"),
    "screenshot": (True, "截图/视觉（L1 多步剧本需要）"),
    "clipboard": (True, "剪贴板读写"),
    "files": (True, "文件操作类剧本（打开/保存/另存）"),
    "browser": (True, "浏览器键位剧本"),
    "memory": (True, "持久记忆库"),
    "adshield": (True, "广告盾（只记录，不主动关别人窗口）"),
    "autostart": (True, "开机自启"),
    "remote_help": (False, "远程协助（默认关）"),
}


def _load() -> dict:
    cfg = load_config()
    if "capabilities" not in cfg or not isinstance(cfg.get("capabilities"), dict):
        cfg["capabilities"] = {}
    return cfg


def _write(cfg: dict) -> dict:
    """只改 ladder.max_tier / capabilities 两块，保留其余配置原样。

    配置读失败（损坏/非法 JSON）直接返回 BAD_CONFIG，不写盘，避免清空其余配置段；
    写盘前先留 .bak 备份，原子 tmp+replace 落盘。
    """
    p = CONFIG_PATH
    raw: dict = {}
    if p.exists():
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception as e:
            return {"ok": False, "code": "BAD_CONFIG",
                    "msg": f"配置解析失败，未写盘: {e}"}
    if not isinstance(raw, dict):
        return {"ok": False, "code": "BAD_CONFIG", "msg": "配置根节点不是对象"}
    if p.exists():
        try:
            shutil.copy2(p, p.with_suffix(".bak"))
        except Exception:
            pass
    raw.setdefault("ladder", {})["max_tier"] = cfg["ladder"]["max_tier"]
    raw["capabilities"] = cfg["capabilities"]
    tmp = p.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except Exception as e:
        return {"ok": False, "code": "WRITE_FAIL", "msg": str(e)}
    return {"ok": True}


def switches_of(cfg: dict | None = None) -> dict:
    cfg = cfg or _load()
    cur = cfg.get("capabilities") or {}
    return {k: {"on": bool(cur.get(k, d)), "desc": desc} for k, (d, desc) in SWITCHES.items()}


def get_switch(key: str, cfg: dict | None = None) -> bool:
    cfg = cfg or _load()
    d = SWITCHES.get(key, (True, ""))[0]
    return bool((cfg.get("capabilities") or {}).get(key, d))


def set_switch(key: str, on: bool) -> dict:
    cfg = _load()
    if key not in SWITCHES:
        return {"ok": False, "code": "BAD_SWITCH", "msg": f"未知能力开关 {key}"}
    caps = dict(cfg.get("capabilities") or {})
    caps[key] = bool(on)
    cfg["capabilities"] = caps
    w = _write(cfg)
    if not w["ok"]:
        return {"ok": False, "code": w.get("code"), "msg": w.get("msg")}
    _audit({"tier": "SWITCH", "ok": True, "phase": "switch_change", "switch": key, "on": bool(on)})
    return {"ok": True, "key": key, "on": bool(on), "switches": switches_of(cfg)}


def max_tier(cfg: dict | None = None) -> str:
    cfg = cfg or _load()
    t = str((cfg.get("ladder") or {}).get("max_tier") or "L3").upper()
    # 未知/损坏档位回落最保守的 L0，不上浮到 L2
    return t if t in TIERS else "L0"


def _licensed(tier: str) -> bool:
    """商业闸门：免费版只到 L0；L1/L2 要 Pro 的 cloud_model；L3 要专业版/机构版的 elevate。"""
    if tier == "L0":
        return True
    try:
        from . import license as lic  # noqa: PLC0415

        return bool(lic.has("cloud_model" if tier in ("L1", "L2") else "elevate"))
    except Exception as e:
        # 许可闸门异常 = 不放行（fail-closed），错误码进审计，不默认已授权
        _audit({"tier": tier, "ok": False, "err": "LICENSE_CHECK_FAIL",
                "phase": "license", "exc": f"{type(e).__name__}: {e}"})
        return False


def allows(tier: str, cfg: dict | None = None) -> bool:
    """档位是否允许使用某一层。"""
    cur = max_tier(cfg)
    if tier not in TIERS:
        return False
    if not _licensed(tier):
        return False
    return TIERS.index(tier) <= TIERS.index(cur)


def _audit(rec: dict) -> None:
    path = ROOT / "logs" / "ladder.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": now_iso(), **rec}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def l3_checks() -> dict:
    """升 L3 的双过条件：提权 + UIAccess 探针。"""
    elevated, in_group = denv._is_admin()
    uia = denv._uia_access_token()
    inst = str(ROOT)
    under_pf = inst.lower().startswith(("c:\\program files", "c:\\program files (x86)"))
    # 三项任一不过即拒升 L3：提权 + UIAccess 探针 + Program Files 安装目录
    passed = bool(elevated and uia and under_pf)
    reasons = []
    if not elevated:
        reasons.append("当前进程未提权（管理员）")
    if not uia:
        reasons.append("UIAccess 探针未通过（需签名并在 Program Files 下安装）")
    if not under_pf:
        reasons.append("安装目录不在 Program Files（UIAccess 通常要求受保护目录）")
    return {"elevated": elevated, "in_administrators": in_group, "uia_access": uia,
            "install_dir": inst, "under_program_files": under_pf,
            "passed": passed, "reasons": reasons}


def set_tier(tier: str) -> dict:
    tier = str(tier).upper()
    if tier not in TIERS:
        return {"ok": False, "code": "BAD_TIER", "msg": f"未知档位 {tier}；可用 {TIERS}"}
    if not _licensed(tier):
        try:
            from . import license as lic  # noqa: PLC0415

            g = lic.gate("cloud_model" if tier in ("L1", "L2") else "elevate")
            return {"ok": False, "code": g.get("code", "LICENSE_REQUIRED"),
                    "msg": g.get("msg", "该档位需要 Pro 授权"), "buy": g.get("buy"),
                    "edition": g.get("edition")}
        except Exception:
            return {"ok": False, "code": "LICENSE_REQUIRED", "msg": f"{tier} 需要授权"}
    cfg = _load()
    cur = max_tier(cfg)
    if tier == cur:
        return {"ok": True, "max_tier": tier, "from": cur, "direction": "same", "checks": l3_checks() if tier == "L3" else None,
                "desc": TIER_DESC[tier], "msg": f"当前已是 {tier}，未做改动"}
    chk = None
    if tier == "L3":
        chk = l3_checks()
        if not chk["passed"]:
            _audit({"tier": "L3", "ok": False, "err": "L3_GATE_FAILED", "phase": "tier_change",
                    "from": cur, "to": tier, "checks": chk})
            return {"ok": False, "code": "L3_GATE_FAILED",
                    "msg": "升 L3 被拒：" + "；".join(chk["reasons"]), "checks": chk,
                    "max_tier": cur}
    cfg.setdefault("ladder", {})["max_tier"] = tier
    w = _write(cfg)
    if not w["ok"]:
        _audit({"tier": tier, "ok": False, "err": w.get("code"), "phase": "tier_change",
                "from": cur, "to": tier})
        return {"ok": False, "code": w.get("code"), "msg": w.get("msg"), "max_tier": cur}
    direction = "up" if TIERS.index(tier) > TIERS.index(cur) else ("down" if TIERS.index(tier) < TIERS.index(cur) else "same")
    _audit({"tier": tier, "ok": True, "phase": "tier_change", "from": cur, "to": tier,
            "direction": direction, "checks": chk})
    return {"ok": True, "max_tier": tier, "from": cur, "direction": direction, "checks": chk,
            "desc": TIER_DESC[tier], "applies": "下一个任务生效（正在跑的任务不中途改档）"}


def status() -> dict:
    cfg = _load()
    cur = max_tier(cfg)
    return {"max_tier": cur, "desc": TIER_DESC[cur], "tiers": [
        {"tier": t, "desc": TIER_DESC[t], "allowed": allows(t, cfg), "current": t == cur} for t in TIERS],
        "switches": switches_of(cfg), "l3_checks": l3_checks()}


# ------------------------------------------------------------------ CLI
USAGE = "status | set L0|L1|L2|L3 | cap [list|on <key>|off <key>]"


def cli(argv: list[str]) -> dict:
    from .util import envelope
    sub = (argv[0] if argv else "status").lower()
    if sub in ("status", ""):
        return envelope("tier.status", status())
    if sub == "set":
        if len(argv) < 2:
            return envelope("tier.set", {"usage": USAGE}, ok=False, code="BAD_ARG", msg="缺档位参数")
        r = set_tier(argv[1])
        return envelope("tier.set", r, ok=r["ok"], code=None if r["ok"] else r["code"], msg=r.get("msg"))
    if sub == "cap":
        a = argv[1].lower() if len(argv) > 1 else "list"
        if a == "list":
            return envelope("tier.cap", {"switches": switches_of()})
        if a in ("on", "off") and len(argv) > 2:
            r = set_switch(argv[2], a == "on")
            return envelope("tier.cap", r, ok=r["ok"], code=None if r["ok"] else r["code"], msg=r.get("msg"))
        return envelope("tier.cap", {"usage": USAGE}, ok=False, code="BAD_ARG", msg=f"未知参数 {a}")
    return envelope("tier", {"usage": USAGE}, ok=False, code="BAD_ARG", msg=f"未知子命令 {sub}")

