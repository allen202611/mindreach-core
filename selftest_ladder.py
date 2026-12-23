# -*- coding: utf-8 -*-
"""三级模型分层自检（规格 v1 §6 五条验收）。

用法： .venv\\Scripts\\python.exe -X utf8 selftest_ladder.py [--text]
不联网，不调用任何真实模型。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp.ladder import Ladder                # noqa: E402
from dp.quota import Quota                  # noqa: E402


def _cfg(tmp_quota: str, cap: int = 50, l0_dir: str = "rules/l0",
         audit_log: str | None = None, key_env: str = "SILICONFLOW_API_KEY") -> dict:
    """完整夹具配置。

    0.13.5 起 ``want_l2`` 先看"有没有可用 LLM 通道"（dp.routing.Router）再扣配额，
    而这个 Router **只认配置里显式声明的 llm_routing**（不探测进程环境里的真实 key）。
    所以夹具必须把通道写全，否则 ready 恒 False，2b/3 会假红——这是夹具缺配置，不是被测逻辑错。
    """
    return {
        "llm": {"provider": "zhipu", "model": "glm-4-flash",
                "api_key_env": "ZHIPU_API_KEY",
                "base_url": "https://open.bigmodel.cn/api/paas/v4"},
        "ladder": {
            "enabled": True,
            "l0_rules_dir": l0_dir,
            "l1": {"provider": "zhipu", "model": "glm-4-flash"},
            "l2": {"provider": "siliconflow", "model": "Qwen/Qwen3-8B",
                   "api_key_env": key_env,
                   "base_url": "https://api.siliconflow.cn/v1",
                   "daily_cap": cap,
                   "escalate_after_consecutive_failures": 2},
            "quota_file": tmp_quota,
            "audit_log": audit_log or "logs/ladder_selftest.jsonl",
        },
        # 与 ladder.l2 同一条通道，保证 Router.status().ready=True（自检不联网，只看配置+env）
        "llm_routing": {
            "order": ["siliconflow"],
            "channels": {"siliconflow": {
                "provider": "siliconflow", "model": "Qwen/Qwen3-8B",
                "api_key_env": key_env,
                "base_url": "https://api.siliconflow.cn/v1", "enabled": True}},
        },
    }


def main() -> int:
    results = []
    # want_l2 现在先看 key 再扣配额；自检只需要"环境里有 key"这个事实（不联网）
    os.environ["SILICONFLOW_API_KEY"] = os.environ.get("SILICONFLOW_API_KEY") \
        or "selftest-dummy-key"

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, bool(cond), detail))

    # 用例隔离（0.13.5）：每个用例一个独立目录（配额文件 + 审计日志都放里面，跑完整个删掉），
    # 互不共享、也不碰真实 logs/ladder.jsonl 与真实配额——以前共用 qpath + 真实审计文件，
    # 上一个用例扣掉的额度会污染下一个用例，2b/3 因此假红。
    case_root = ROOT / "_cache" / "selftest_ladder"
    import shutil
    shutil.rmtree(case_root, ignore_errors=True)

    def case(name: str) -> tuple[Path, str, str]:
        """返回 (目录, quota 文件绝对路径, audit_log 的相对路径)。"""
        d = case_root / name
        d.mkdir(parents=True, exist_ok=True)
        rel_audit = str((d / "audit.jsonl").relative_to(ROOT)).replace("\\", "/")
        return d, str(d / "quota.json"), rel_audit

    # ---- 1. L0 命中不出网 ----
    d1, q1, a1 = case("l0")
    qpath, audit = q1, ROOT / a1
    # 用临时规则目录，避免和真实规则库抢命（真库里也有"打开记事本"这类规则）
    l0_dir = d1 / "l0rules"
    l0_dir.mkdir(parents=True, exist_ok=True)
    probe = l0_dir / "_selftest_l0.json"
    probe.write_text(json.dumps({
        "entries": [{"id": "selftest-open-notepad",
                     "match": {"goal_regex": "^打开记事本$"},
                     "action": "open notepad"}]
    }, ensure_ascii=False), encoding="utf-8")
    try:
        lad = Ladder(_cfg(qpath, l0_dir=str(l0_dir), audit_log=a1))
        real_socket = socket.socket
        calls = {"n": 0}

        def _no_net(*a, **k):
            calls["n"] += 1
            raise AssertionError("L0 命中时不应出网")

        socket.socket = _no_net
        try:
            hit = lad.match_l0("打开记事本", "")
            hit2 = lad.match_l0("随便别的目标", "")
        finally:
            socket.socket = real_socket
        check("1. L0 命中不出网且返回动作",
              hit == "open notepad" and hit2 is None and calls["n"] == 0,
              f"hit={hit!r} miss={hit2!r} net_calls={calls['n']}")
        check("1b. L0 命中留下审计(tier=L0)",
              audit.exists() and any(json.loads(x).get("tier") == "L0"
                                     for x in audit.read_text(encoding="utf-8").splitlines() if x.strip()))
    finally:
        probe.unlink(missing_ok=True)

    # ---- 2. 连续 2 次失败后恰好 1 次 L2 ----
    d2, q2, a2 = case("escalate")
    qpath, audit = q2, ROOT / a2
    Quota(qpath, 50).reset()
    lad = Ladder(_cfg(qpath, audit_log=a2))
    check("2a. 失败 1 次不升级", (lad.note_fail(), lad.want_l2())[1] is False)
    lad.note_fail()
    allowed = lad.want_l2()
    check("2b. 连续 2 次失败后允许且只扣 1 次额度",
          allowed is True and Quota(qpath, 50).used() == 1,
          f"allowed={allowed} used={Quota(qpath, 50).used()}")
    check("2c. 成功一次后计数清零", (lad.note_ok(), lad.consec_fail == 0)[1])

    # ---- 2d. 没 key 时不升级、不扣配额、只写一条 L2_NOT_READY ----
    d2d, q2d, a2d = case("no-key")
    qpath, audit = q2d, ROOT / a2d
    saved_key = os.environ.pop("SILICONFLOW_API_KEY", "")
    Quota(qpath, 50).reset()
    lad = Ladder(_cfg(qpath, audit_log=a2d))
    lad.consec_fail = 2
    no_key = lad.want_l2()
    tail2 = audit.read_text(encoding="utf-8").splitlines()[-1] if audit.exists() else "{}"
    check("2d. 无 key 不升级且不扣配额",
          no_key is False and Quota(qpath, 50).used() == 0
          and "L2_NOT_READY" in tail2,
          f"allowed={no_key} used={Quota(qpath, 50).used()} last={tail2[:100]}")
    os.environ["SILICONFLOW_API_KEY"] = saved_key or "selftest-dummy-key"

    # ---- 3. 第 51 次 L2 被拒并写 quota_exhausted ----
    d3, q3, a3 = case("quota-cap")
    qpath, audit = q3, ROOT / a3
    q = Quota(qpath, 50)
    q.reset()
    for _ in range(50):
        q.take()
    lad = Ladder(_cfg(qpath, 50, audit_log=a3))
    lad.consec_fail = 2
    denied = lad.want_l2()
    tail = audit.read_text(encoding="utf-8").splitlines()[-1] if audit.exists() else "{}"
    check("3. 第 51 次 L2 被拒且写 quota_exhausted",
          denied is False and "quota_exhausted" in tail,
          f"denied={denied} last={tail[:120]}")

    # ---- 4. 黑名单模型本地拦截 ----
    d4, q4, a4 = case("blacklist")
    cfg_bad = _cfg(q4, audit_log=a4)
    cfg_bad["llm"]["model"] = "glm-4.6"
    g1 = Ladder(cfg_bad).model_guard
    cfg_bad["llm"]["model"] = "embedding-3"
    g2 = Ladder(cfg_bad).model_guard
    check("4. 黑名单模型被本地拦截",
          g1.get("blocked") is True and g2.get("blocked") is True,
          f"glm-4.6={g1.get('reason')} embed={g2.get('reason')}")

    # ---- 5. 跨日重置 ----
    d5, q5, a5 = case("rollover")
    p = Path(q5)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"date": "2000-01-01", "l2_used": 30}), encoding="utf-8")
    left = Quota(q5, 50).left()
    check("5. 跨日自动重置", left == 50, f"left={left}")

    # ---- 汇总（顺手清干净所有用例目录，不把状态留给下一轮）----
    shutil.rmtree(case_root, ignore_errors=True)
    ok = all(r[1] for r in results)
    if "--text" in sys.argv:
        print(f"巧手 Mindreach ladder selftest：{sum(1 for r in results if r[1])}/{len(results)} 通过")
        for name, good, detail in results:
            print(f" {'OK ' if good else '!! '} {name}" + (f"  [{detail}]" if detail else ""))
    else:
        print(json.dumps({"ok": ok,
                          "cases": [{"name": n, "ok": g, "detail": d} for n, g, d in results]},
                         ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
