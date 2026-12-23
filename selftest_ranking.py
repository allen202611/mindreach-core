# -*- coding: utf-8 -*-
"""支持者排行榜离线自测：档位对齐、旧别名兼容、匿名口径、离线回落、band_of 边界。

用法： .venv\\Scripts\\python.exe -X utf8 selftest_ranking.py
全程离线：``dp.ranking._fetch`` 被打桩，禁止任何真实网络请求；缓存读写也落到内存夹具，
不碰本机 LOCALAPPDATA 下的真实榜单状态。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import dp.ranking as ranking  # noqa: E402


def main() -> int:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, bool(cond), detail))

    # ---- 0. 打桩：禁止联网，缓存读写走内存夹具，不写本机真实状态 ----
    cache_box: dict[str, dict] = {}
    fetch_calls = {"n": 0}

    def fake_read_cache() -> dict:
        return dict(cache_box.get("payload", {}))

    def fake_write_cache(payload: dict) -> None:
        cache_box["payload"] = dict(payload)

    def offline_fetch(*_args, **_kwargs):
        fetch_calls["n"] += 1
        raise OSError("offline: 自测全程禁止真实网络请求")

    ranking._read_cache = fake_read_cache
    ranking._write_cache = fake_write_cache
    ranking._fetch = offline_fetch

    # ---- 1. 六档排序：档位高的在前，月数/金额只做同档内次序 ----
    six = [
        {"name": "支持者甲", "tier": "supporter", "months": 1, "total": 10},
        {"name": "同行者乙", "tier": "fellow", "months": 1, "total": 30},
        {"name": "共建者丙", "tier": "builder", "months": 1, "total": 68},
        {"name": "引路人丁", "tier": "guide", "months": 1, "total": 168},
        {"name": "同行伙伴戊", "tier": "partner", "months": 1, "total": 500},
        {"name": "终身己", "tier": "lifetime", "months": 1, "total": 1000},
    ]
    rows = ranking._normalize(six)
    order = [r["tier"] for r in rows]
    check("1. 六档按真值顺序排序（lifetime 最高）",
          order == ["lifetime", "partner", "guide", "builder", "fellow", "supporter"],
          f"order={order}")

    # ---- 2. 旧别名兼容：companion→fellow，lifelong→lifetime，不被静默降级 ----
    alias_rows = ranking._normalize([
        {"name": "旧同行者", "tier": "companion", "months": 1, "total": 30},
        {"name": "旧终身", "tier": "lifelong", "months": 1, "total": 1000},
        {"name": "未知档位", "tier": "meteor", "months": 1, "total": 1},
    ])
    by_name = {r["name"]: r for r in alias_rows}
    check("2a. 旧别名 companion 归位到 fellow",
          by_name["旧同行者"]["tier"] == "fellow",
          f"tier={by_name['旧同行者']['tier']}")
    check("2b. 旧别名 lifelong 归位到最高档 lifetime（而非 supporter）",
          by_name["旧终身"]["tier"] == "lifetime",
          f"tier={by_name['旧终身']['tier']}")
    check("2c. 真正未知的档位才兜底回 supporter",
          by_name["未知档位"]["tier"] == "supporter",
          f"tier={by_name['未知档位']['tier']}")
    alias_order = [r["tier"] for r in ranking._normalize([
        {"name": "伙伴", "tier": "partner", "months": 1, "total": 500},
        {"name": "旧终身", "tier": "lifelong", "months": 1, "total": 1000},
    ])]
    check("2d. 别名 lifelong 识别后仍排在 partner 之前",
          "lifetime" in alias_order and "partner" in alias_order
          and alias_order.index("lifetime") < alias_order.index("partner"),
          f"order={alias_order}")

    # ---- 3. 匿名不露名：anonymous 与空昵称都不输出名字 ----
    rows3 = ranking._normalize([
        {"name": "张三", "tier": "partner", "anonymous": True, "months": 3, "total": 150},
        {"name": "", "tier": "supporter", "months": 1, "total": 5},
        {"name": "李四", "tier": "fellow", "months": 2, "total": 30},
    ])
    partner_row = next(r for r in rows3 if r["tier"] == "partner")
    fellow_row = next(r for r in rows3 if r["tier"] == "fellow")
    supp_row = next(r for r in rows3 if r["tier"] == "supporter")
    check("3a. 主动匿名条目不显示名字",
          partner_row["anonymous"] is True and partner_row["name"] == "",
          f"name={partner_row['name']!r}")
    check("3b. 空昵称按匿名处理，不泄露名字",
          supp_row["anonymous"] is True and supp_row["name"] == "",
          f"name={supp_row['name']!r}")
    check("3c. 非匿名条目正常显示昵称",
          fellow_row["name"] == "李四" and fellow_row["anonymous"] is False,
          f"name={fellow_row['name']!r}")

    # ---- 4. 远端不可达：有缓存回落缓存，无缓存回落空榜单，均不抛异常 ----
    cache_box["payload"] = {"updated": "2026-12-22", "backers": [
        {"name": "缓存老友", "tier": "builder", "months": 5, "total": 68},
    ]}
    stale = ranking.get_ranking(force=True)
    check("4a. 远端失败时回落本地缓存榜单",
          stale["source"] == "cache-stale" and len(stale["rows"]) == 1
          and stale["rows"][0]["tier"] == "builder",
          f"source={stale['source']} rows={[r['tier'] for r in stale['rows']]}")

    cache_box["payload"] = {}
    empty = ranking.get_ranking(force=True)
    check("4b. 远端失败且无缓存时返回空榜单，不抛异常",
          empty["source"] == "none" and empty["rows"] == [],
          f"source={empty['source']} rows={empty['rows']}")
    check("4c. 自测全程只走打桩后的 _fetch，未发真实请求",
          fetch_calls["n"] >= 1, f"stub_fetch_calls={fetch_calls['n']}")

    # ---- 5. band_of 边界：只按月数分档，不展示具体金额 ----
    band_cases = [
        (0, "一次性支持"),
        (1, "首月同行"),
        (3, "季度同行"),
        (6, "半年同行"),
        (12, "一年同行"),
        (24, "两年同行"),
    ]
    band_bad = [(m, ranking.band_of(m), want) for m, want in band_cases
                if ranking.band_of(m) != want]
    check("5. band_of 边界（0/1/3/6/12/24 月）", not band_bad,
          f"mismatch={band_bad} expect={band_cases}")

    # ---- 6. 模块内置 selftest 一并通过 ----
    inner = ranking.selftest()
    check("6. ranking.selftest() 内部断言通过", inner["ok"] is True,
          f"order={inner['order']}")

    # ---- 汇总：裸 print，失败返回非 0 退出码 ----
    ok = all(g for _, g, _ in results)
    for name, good, detail in results:
        print(f"{'OK ' if good else '!! '} {name}" + (f"  [{detail}]" if detail else ""))
    print(f"ranking selftest：{sum(1 for _, g, _ in results if g)}/{len(results)} 通过")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
