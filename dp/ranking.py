"""支持者排行榜：把爱发电那边的支持者数据聚成一份 ranking.json，客户端只读不改。

数据来源（按优先级）：
1. 远端 `RANKING_URL`（GitHub Pages 上由 backer_worker 周期汇总生成）
2. 本地缓存 `data/ranking.json`（联网失败时用，保证离线也能显示上次的榜单）

隐私口径：
- 只公布昵称（用户自己在爱发电填的），不公布订单号、金额明细、邮箱、单号；
- `anonymous: true` 的条目一律显示为「匿名同行者」，不显示金额与名次以外的任何信息；
- 金额仅用于排序，展示时按「累计支持」档位化（见 `band_of`），避免把赞助做成价格表。
"""
from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path
from typing import Any

RANKING_URL = "https://allen202611.github.io/mindreach/ranking.json"
CACHE_TTL_S = 6 * 3600  # 6 小时刷新一次，避免每次开设置页都发请求

# 六档真值定义与 dp/backer.py 的 TIERS、docs/赞助者体系.md 对齐：
# 支持者 ¥10 / 同行者 ¥30 / 共建者 ¥68 / 引路人 ¥168 / 同行伙伴 ¥500 / 终身同行 ¥1000 起。
# 秩越大档位越高，lifetime 为最高档（一次性、永久保留、永不清退）。
_TIER_ORDER = {
    "supporter": 1,     # 支持者 ¥10
    "fellow": 2,        # 同行者 ¥30
    "builder": 3,       # 共建者 ¥68
    "guide": 4,         # 引路人 ¥168
    "partner": 5,       # 同行伙伴 ¥500
    "lifetime": 6,      # 终身同行 ≥¥1000
}

# 旧键名别名：早期榜单/历史缓存里可能出现过 companion（同行者旧称）、lifelong（终身同行旧称）。
# 这里保留别名映射，是为了让历史数据按正确档位归位、参与排序；否则旧缓存会被兜底降级成
# supporter，终身同行者会被排到榜尾并错显为「支持者」。只有真正无法识别的档位才回退 supporter。
_TIER_ALIASES = {
    "companion": "fellow",
    "lifelong": "lifetime",
}


def _cache_path() -> Path:
    from .util import DATA  # 延迟导入，避免循环

    return Path(DATA) / "ranking.json"


def _read_cache() -> dict:
    p = _cache_path()
    try:
        return json.loads(p.read_text("utf-8"))
    except Exception:
        return {}


def _write_cache(payload: dict) -> None:
    p = _cache_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    except Exception:
        pass


def _fetch(url: str = RANKING_URL, timeout: float = 8.0) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "Mindreach-ranking/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("ranking.json 顶层不是对象")
    return data


def _normalize(items: Any) -> list[dict]:
    out: list[dict] = []
    if not isinstance(items, list):
        return out
    for it in items:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        tier = str(it.get("tier") or "supporter")
        tier = _TIER_ALIASES.get(tier, tier)  # 旧键名先归位到真值档位，不做静默降级
        if tier not in _TIER_ORDER:
            tier = "supporter"
        anon = bool(it.get("anonymous")) or not name
        try:
            total = float(it.get("total") or 0)
        except Exception:
            total = 0.0
        try:
            months = int(it.get("months") or 0)
        except Exception:
            months = 0
        out.append({
            "name": "" if anon else name,
            "anonymous": anon,
            "tier": tier,
            "total": total,
            "months": months,
            "since": str(it.get("since") or ""),
        })
    # 排序：先按档位（终身 > 星芒 > …），再按连续月数，再按累计金额，最后按昵称稳定排序
    out.sort(key=lambda x: (-_TIER_ORDER.get(x["tier"], 0), -x["months"], -x["total"], x["name"]))
    for i, row in enumerate(out, 1):
        row["rank"] = i
    return out


def get_ranking(force: bool = False) -> dict:
    """返回 {ok, source, updated, rows}；rows 已排序并带 rank。"""
    cache = _read_cache()
    fresh_enough = (time.time() - float(cache.get("_fetched", 0) or 0)) < CACHE_TTL_S
    if cache and fresh_enough and not force:
        rows = _normalize(cache.get("backers"))
        return {"ok": True, "source": "cache", "updated": cache.get("updated", ""), "rows": rows}
    try:
        data = _fetch()
        data["_fetched"] = time.time()
        _write_cache(data)
        return {"ok": True, "source": "remote", "updated": data.get("updated", ""),
                "rows": _normalize(data.get("backers"))}
    except Exception:
        rows = _normalize(cache.get("backers")) if cache else []
        return {"ok": bool(rows), "source": "cache-stale" if rows else "none",
                "updated": cache.get("updated", ""), "rows": rows}


def band_of(months: int) -> str:
    """连续支持月数的档位文案（榜单右侧显示，不显示具体金额）。"""
    if months >= 24:
        return "两年同行"
    if months >= 12:
        return "一年同行"
    if months >= 6:
        return "半年同行"
    if months >= 3:
        return "季度同行"
    if months >= 1:
        return "首月同行"
    return "一次性支持"


def selftest() -> dict:
    sample = {"updated": "2026-12-22", "backers": [
        {"name": "小太阳", "tier": "lifetime", "months": 14, "total": 1400},
        {"name": "", "tier": "partner", "months": 3, "total": 150},
        {"name": "夜行人", "tier": "supporter", "months": 1, "total": 5},
        # 旧键名别名：历史缓存里的 lifelong 必须归位到最高档 lifetime，而不是被降级成 supporter
        {"name": "旧称终身", "tier": "lifelong", "months": 2, "total": 1000},
    ]}
    rows = _normalize(sample["backers"])
    order = [r["tier"] for r in rows]
    rank_of = {t: i for i, t in enumerate(order)}
    lifetime_before_partner = rank_of["lifetime"] < rank_of["partner"]
    alias_row = next(r for r in rows if r["name"] == "旧称终身")
    alias_is_lifetime = alias_row["tier"] == "lifetime"
    return {"ok": all(r["rank"] == i for i, r in enumerate(rows, 1))
            and lifetime_before_partner and alias_is_lifetime,
            "order": order,
            "anonymous": [r["name"] for r in rows],
            "lifetime_before_partner": lifetime_before_partner,
            "alias_lifelong_is_lifetime": alias_is_lifetime}
