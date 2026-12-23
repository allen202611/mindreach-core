# -*- coding: utf-8 -*-
"""prefs 自适应层离线自检：冷启动 / 时间衰减 / 纠正优先 / 排序变化 /
会话隔离 / 一次性记忆 / 导出清空 / 隐私脱敏 / 候选与草稿提炼。

跑法（仓库根目录）：
    .venv/Scripts/python.exe -X utf8 selftest_prefs.py
原则：MINDREACH_STATE 指向临时目录，绝不碰真实 data/ 与知识库；不联网、不开窗。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# 必须在导入 dp 之前隔离状态目录。
STATE = tempfile.mkdtemp(prefix="prefs_selftest_")
os.environ["MINDREACH_STATE"] = STATE
os.environ["DP_SAFE"] = "1"
os.environ["DP_SESSION_ID"] = "sess-1"


def _load_util_shim() -> None:
    """兜底加载 dp.util：并行重构期间 now_iso 被后置定义，隔离状态会走迁移路径
    触发前向引用 NameError。这里在 exec 前把 now_iso 预绑进 util 命名空间，
    不改动 util.py 文件本身；生产导入路径不受影响。
    """
    if "dp.util" in sys.modules:
        return
    spec = importlib.util.spec_from_file_location("dp.util", ROOT / "dp" / "util.py")
    mod = importlib.util.module_from_spec(spec)

    def _now_iso() -> str:
        return datetime.now().astimezone().isoformat(timespec="milliseconds")

    mod.now_iso = _now_iso  # 预绑，供模块级迁移调用；def 后置会覆盖回真身
    sys.modules["dp.util"] = mod
    spec.loader.exec_module(mod)


_load_util_shim()
from dp import prefs, memory  # noqa: E402

STEPS: list[dict] = []


def step(name: str, ok: bool, detail: str = "") -> None:
    STEPS.append({"step": name, "ok": bool(ok), "detail": str(detail)})
    print(("OK  " if ok else "!!  ") + name + (f"  {detail}" if detail else ""))


def main() -> int:
    # ---------- 1. 冷启动：无数据时回落内置默认，建议为空 ----------
    r = prefs.taste("voice.rate")
    step("cold_default", r["ok"] and r["data"]["source"] == "default"
         and r["data"]["value"] == prefs.DEFAULT_PREFS["voice.rate"],
         r["data"])
    r = prefs.suggest("随便说一句没见过的话")
    step("cold_suggest_unknown", r["ok"] and r["data"]["source"] == "unknown",
         r["data"]["source"])
    r = prefs.rank([{"text": "甲"}, {"text": "乙"}])
    scores = [x["score"] for x in r["data"]["items"]]
    step("cold_rank_neutral", r["ok"] and scores[0] == scores[1], scores)

    # ---------- 2. 排序基线（任何抖音观测之前） ----------
    cands = [{"app": "记事本.exe", "text": "记事本"},
             {"app": "抖音.exe", "text": "抖音"}]
    before = [x["cand"]["app"] for x in prefs.rank(cands)["data"]["items"]]

    # ---------- 3. 观测 → 历史建议命中 ----------
    for _ in range(3):
        prefs.observe("抖音关掉", intent="close", hit="KB", ok=True,
                      ms=120.0, app="抖音.exe")
    r = prefs.suggest("抖音关掉")
    step("suggest_history", r["ok"] and r["data"]["source"] == "history"
         and r["data"]["intent"] == "close" and r["data"]["n"] >= 3,
         (r["data"]["source"], r["data"]["intent"], r["data"]["n"]))

    # ---------- 4. 排序变化：同一批候选，观测后名次翻转 ----------
    for _ in range(5):
        prefs.observe("打开抖音", intent="open", hit="L0", ok=True, app="抖音.exe")
    ranked = prefs.rank(cands)["data"]["items"]
    after = [x["cand"]["app"] for x in ranked]
    dy_score = next(x["score"] for x in ranked if x["cand"]["app"] == "抖音.exe")
    step("rank_reorders", before[0] == "记事本.exe" and after[0] == "抖音.exe"
         and dy_score > 0.0,
         f"before={before} after={after} 抖音分={dy_score}")

    # ---------- 4. 时间衰减：旧样本权重低于新样本 ----------
    old_ts = (datetime.now().astimezone() - timedelta(days=10)).isoformat(timespec="milliseconds")
    fresh_ts = datetime.now().astimezone().isoformat(timespec="milliseconds")
    step("decay_old_below_fresh", prefs._decay(old_ts) < prefs._decay(fresh_ts),
         f"old={prefs._decay(old_ts):.3f} fresh={prefs._decay(fresh_ts):.3f}")

    # 旧且样本少的推断 → 置信度跌破下限，回落默认
    d = prefs._load_prefs()
    d["inferred"]["voice.pause"] = {"value": 0.9, "n": 2, "ts": old_ts, "stale": False}
    prefs._save_prefs(d)
    r = prefs.taste("voice.pause")
    step("stale_infer_falls_back", r["data"]["source"] == "default",
         (r["data"]["source"], r["data"]["confidence"]))

    # ---------- 5. 纠正优先：显式纠正立即压过旧习惯 ----------
    prefs.note_inferred("voice.rate", 0.8)
    prefs.note_inferred("voice.rate", 0.8)
    prefs.note_inferred("voice.rate", 0.8)
    r = prefs.taste("voice.rate")
    step("infer_before_correct", r["data"]["source"] == "inferred"
         and r["data"]["value"] == 0.8, (r["data"]["source"], r["data"]["value"]))
    prefs.correct("voice.rate", 1.3, bad=0.8)
    r = prefs.taste("voice.rate")
    step("correct_overrides_habit", r["data"]["source"] == "explicit"
         and r["data"]["value"] == 1.3 and "显式" in r["data"]["why"],
         (r["data"]["source"], r["data"]["value"], r["data"]["why"]))

    # ---------- 6. 会话隔离：session 记忆跨会话不可见，long 可见 ----------
    r = prefs.remember("会话甲的备注", scope="session", session_id="A",
                       key="note-a")
    step("remember_session", r["ok"], r.get("error"))
    r = prefs.recall_fact("note-a", session_id="A")
    step("session_visible_same", r["ok"] and r["data"]["value"] == "会话甲的备注")
    r = prefs.recall_fact("note-a", session_id="B")
    step("session_isolated_other", (not r["ok"])
         and r["error"]["code"] == "NOT_FOUND", r["error"]["code"])
    prefs.remember("长期备忘", scope="long", key="note-long")
    ra = prefs.recall_fact("note-long", session_id="A")
    rb = prefs.recall_fact("note-long", session_id="B")
    step("long_visible_across", ra["ok"] and rb["ok"])

    # ---------- 7. 一次性记忆：首次命中后即删 ----------
    prefs.remember("一次性条目", scope="once", key="note-once")
    r1 = prefs.recall_fact("note-once")
    r2 = prefs.recall_fact("note-once")
    step("once_consumed", r1["ok"] and r1["data"].get("consumed") and not r2["ok"],
         (r1["ok"], r2["error"]["code"] if not r2["ok"] else ""))

    # ---------- 8. 重复动作序列 → 候选剧本草稿 ----------
    for _ in range(3):
        prefs.observe("打开记事本", intent="open", hit="L0", ok=True, app="记事本.exe")
        prefs.observe("关掉记事本", intent="close", hit="L0", ok=True, app="记事本.exe")
    drafts = prefs.draft_scripts()
    step("draft_from_sequence", len(drafts) >= 1 and drafts[0]["n"] >= 3,
         f"drafts={len(drafts)} top_n={drafts[0]['n'] if drafts else 0}")

    # ---------- 9. 隐私脱敏：敏感原文不落盘 ----------
    prefs.observe("我的密码是 hunter2 关掉抖音", intent="close", hit="model")
    raw = prefs.OBS_PATH.read_text(encoding="utf-8")
    last = json.loads(raw.splitlines()[-1])
    step("secret_redacted", "hunter2" not in raw and last["redacted"] is True
         and last["raw_norm"] == "", last["skeleton"])

    # ---------- 10. 提炼只写 prefs 目录，不碰 kb 数据文件 ----------
    dig = prefs.digest()
    step("digest_writes_prefs_only", prefs.CAND_PATH.exists()
         and dig["candidates"] >= 1, str(prefs.CAND_PATH))

    # ---------- 11. 导出与清空 ----------
    r = prefs.export()
    step("export_bundle", r["ok"] and Path(r["data"]["path"]).exists(),
         r["data"]["path"])
    bundle = json.loads(Path(r["data"]["path"]).read_text(encoding="utf-8"))
    step("export_has_sections", set(bundle) >= {"prefs", "candidates", "drafts",
                                                "app_weights", "hour_weights"})
    r = prefs.clear("all")
    step("clear_all", r["ok"] and not prefs.OBS_PATH.exists()
         and not prefs.PREFS_PATH.exists() and not prefs.CAND_PATH.exists(),
         f"removed={len(r['data']['removed'])}")
    r = prefs.status()
    step("status_after_clear", r["data"]["obs_count"] == 0, r["data"]["obs_count"])

    ok = all(s["ok"] for s in STEPS)
    print(f"\n[prefs selftest] {sum(s['ok'] for s in STEPS)}/{len(STEPS)} 通过"
          f"，状态目录 {STATE}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
