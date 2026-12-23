# -*- coding: utf-8 -*-
"""知识库回补闭环自检：候选生成 / 冲突拒绝 / 升档 / 回滚 / 断点续跑 / 限流 / 无模型降级。

用法： .venv\\Scripts\\python.exe -X utf8 selftest_kb.py [--text]

全离线：模型用注入的假 stub（不联网、不启动 brain 服务）；库文件全部指向临时目录，
用完即弃，不碰真实 data/kb。DP_SAFE=1 演练口径。

覆盖：
  A 候选生成：假模型返回高置信决策 → 候选区落 source=llm/model/score/证据，抽检通过升档
  B 冲突拒绝：既有 T0 同义不同意图 → 候选置 conflict，不升档
  C 升档留痕：本地库出现批次条目，backfill.json 记批次号与来源分布
  D 回滚：rollback_backfill 撤下整批，候选置 rolled_back
  E 断点续跑/幂等：已处理说法第二轮不再烧 token（stub 调用数不增）
  F 无模型降级：配置里没有任何通道 → NOT_CONFIGURED，不抛异常、不升档
  G 低置信留候选：score<0.75 → pending，不升档等人工
  H 日配额闸住：cap=1 时第二条跳过并记 QUOTA_EXHAUSTED
  I 待教归一/去重/频次累计：全半角、标点、敬语归一，同义合并计数
  J 总闸关闭：fail-closed 只留清单，不起草不联网
  K gate 开放起草：候选 source=teach、batch=T0001、证据带回 entry_id/count
  L 一致性拒收：未登记规则 id 留样本记 reason，不丢样本
  M 只读 API 结构：teach_list / hit_stats 字段与数值区间
  N resolve 处置：done/ignore 后不再进待教 Top
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

os.environ["DP_SAFE"] = "1"          # 自测永远走演练口径，不碰真机

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import kb, brain_server      # noqa: E402

CHANNEL_CFG = {
    "im": {"brain": {"enabled": True, "url": "http://127.0.0.1:9/v1/chat/completions",
                     "model": "stub-model", "api_key_env": "NO_SUCH_KEY_ENV",
                     "timeout_s": 2}},
    "lad": {},
}
NO_CHANNEL_CFG = {"im": {"brain": {"enabled": False}}, "ladder": {}}


def _install_env(tmp: str) -> dict:
    """把 kb 的库/状态指针全部挪到临时目录，清空内存缓存。"""
    base = Path(tmp)
    kb.BASE = base
    kb.LOCAL = base / "local.jsonl"
    kb.CLOUD = base / "cloud.jsonl"
    kb.META = base / "meta.json"
    kb.CANDIDATES = base / "candidates.jsonl"
    kb.BACKFILL_STATE = base / "backfill.json"
    kb.BACKFILL_QUOTA = base / "quota.json"
    kb.TEACH = base / "teach.jsonl"
    kb.TEACH_QUOTA = base / "teach_quota.json"
    kb._CACHE.update({"mtime": 0.0, "t0": {}, "t1": [], "t2": [], "cloud_ver": ""})
    kb.LOCAL.write_text("", encoding="utf-8")
    return {"base": base}


def _stub(decisions: list[dict], counter: dict):
    def _answer(question, cfg=None, rule_ids=None, channel=None, model=None):
        counter["n"] += 1
        if not decisions:
            return {"ok": False, "code": "NO_MORE", "msg": "stub 无更多决策"}
        return decisions.pop(0)
    return _answer


def _patch_plan(items: list[dict]):
    kb._collect_backlog = lambda since, source, limit: list(items)  # type: ignore[attr-defined]
    kb._known_rule_ids = lambda: {"test.demo"}                      # type: ignore[attr-defined]


def main() -> int:
    res = []

    def check(name, cond, detail=""):
        res.append((name, bool(cond), str(detail)))

    # ---------------- A 候选生成 + 抽检升档 ----------------
    tmp = tempfile.mkdtemp(prefix="dp_kb_a_")
    _install_env(tmp)
    _patch_plan([{"key": "lt:打开记事本", "text": "打开记事本", "source": "longtail",
                  "evidence": {"n": 3, "seen_intent": "", "last": 1}}])
    counter = {"n": 0}
    dec = {"ok": True, "channel": "brain", "model": "stub-model",
           "intent": "rule:test.demo", "confidence": 0.95,
           "alias": ["记事本打开"], "note": "自检样例"}
    r = kb.backfill(cfg=CHANNEL_CFG, _answer=_stub([dec], counter))
    check("A1 高置信候选一轮问完并升档", r["asked"] == 1 and r["promoted"] >= 1,
          f"asked={r['asked']} promoted={r['promoted']} code={r['code']}")
    hit = kb.match("打开记事本")
    check("A2 升档后本地库可命中同一意图",
          bool(hit) and hit.get("intent") == "rule:test.demo", f"hit={hit}")
    cands = kb._read_candidates()
    check("A3 候选行带 source=llm/model/score/证据",
          len(cands) == 1 and cands[0].get("source") == "llm"
          and cands[0].get("model") == "stub-model"
          and abs(float(cands[0].get("score", 0)) - 0.95) < 1e-9
          and cands[0].get("evidence", {}).get("n") == 3
          and cands[0].get("status") == "promoted",
          json.dumps(cands[0], ensure_ascii=False))
    st = json.loads(kb.BACKFILL_STATE.read_text(encoding="utf-8"))
    check("A4 批次留痕：state 记 B0001 与升档数",
          len(st.get("batches", [])) == 1 and st["batches"][0]["batch"] == "B0001"
          and st["batches"][0]["promoted"] >= 1, json.dumps(st.get("batches")))

    # ---------------- B 冲突拒绝 ----------------
    tmp = tempfile.mkdtemp(prefix="dp_kb_b_")
    _install_env(tmp)
    kb.learn("打开设置", "rule.core.settings.open")
    _patch_plan([{"key": "lt:打开设置", "text": "打开设置", "source": "longtail",
                  "evidence": {"n": 2}}])
    counter = {"n": 0}
    dec = {"ok": True, "channel": "brain", "model": "stub-model",
           "intent": "rule:test.demo", "confidence": 0.96, "alias": [], "note": ""}
    r = kb.backfill(cfg=CHANNEL_CFG, _answer=_stub([dec], counter))
    check("B1 与既有 T0 冲突 → 拒收不升档",
          r["promoted"] == 0 and r["conflicts"] == 1,
          f"promoted={r['promoted']} conflicts={r['conflicts']}")
    cands = kb._read_candidates()
    check("B2 候选置 conflict 并记冲突原因",
          cands and cands[0].get("status") == "conflict"
          and cands[0].get("check") == "CONFLICT",
          json.dumps(cands[0] if cands else {}, ensure_ascii=False))

    # ---------------- C 升档条目带批次/分数/层级 ----------------
    tmp = tempfile.mkdtemp(prefix="dp_kb_c_")
    _install_env(tmp)
    _patch_plan([{"key": "lt:调出计算器", "text": "调出计算器", "source": "variants",
                  "evidence": {"intent": "rule:test.demo", "n": 4}}])
    counter = {"n": 0}
    dec = {"ok": True, "channel": "l2", "model": "stub-l2",
           "intent": "rule:test.demo", "confidence": 0.88, "alias": [], "note": ""}
    r = kb.backfill(cfg=CHANNEL_CFG, _answer=_stub([dec], counter))
    rows = kb._read_jsonl(kb.LOCAL)
    row = rows[0] if rows else {}
    check("C1 本地条目带 batch/score/tier/src=llm",
          r["promoted"] == 1 and row.get("batch") == "B0001"
          and row.get("src") == "llm" and row.get("tier") == "T1"
          and abs(float(row.get("score", 0)) - 0.88) < 1e-9,
          json.dumps(row, ensure_ascii=False))

    # ---------------- D 回滚整批 ----------------
    rb = kb.rollback_backfill("B0001")
    rows = kb._read_jsonl(kb.LOCAL)
    cands = kb._read_candidates()
    check("D1 回滚删下整批本地条目", rb["ok"] and rb["removed"] == 1 and not rows,
          f"removed={rb['removed']} rows={len(rows)}")
    check("D2 候选置 rolled_back 并留痕",
          cands and cands[0].get("status") == "rolled_back",
          json.dumps(cands[0] if cands else {}, ensure_ascii=False))
    st = json.loads(kb.BACKFILL_STATE.read_text(encoding="utf-8"))
    check("D3 state 记 rolled_back 批次",
          any(b.get("rolled_back") and b.get("batch") == "B0001"
              for b in st.get("batches", [])), json.dumps(st.get("batches")))

    # ---------------- E 断点续跑 / 幂等 ----------------
    tmp = tempfile.mkdtemp(prefix="dp_kb_e_")
    _install_env(tmp)
    _patch_plan([{"key": "lt:第一项", "text": "第一项说法", "source": "longtail",
                  "evidence": {"n": 1}}])
    counter = {"n": 0}
    dec = {"ok": True, "channel": "brain", "model": "stub-model",
           "intent": "rule:test.demo", "confidence": 0.93, "alias": [], "note": ""}
    kb.backfill(cfg=CHANNEL_CFG, _answer=_stub([dec], counter))
    n_after_first = counter["n"]
    # 第二轮：同一说法已 promoted，必须跳过，不再打模型
    kb.backfill(cfg=CHANNEL_CFG, _answer=_stub([], counter))
    check("E1 已升档说法第二轮幂等跳过、不重复烧 token",
          n_after_first == 1 and counter["n"] == 1,
          f"first={n_after_first} second={counter['n']}")

    # ---------------- F 无模型降级 ----------------
    tmp = tempfile.mkdtemp(prefix="dp_kb_f_")
    _install_env(tmp)
    _patch_plan([{"key": "lt:无通道", "text": "无通道说法", "source": "longtail",
                  "evidence": {"n": 1}}])
    counter = {"n": 0}
    status = brain_server.kb_channel_status(NO_CHANNEL_CFG)
    r = kb.backfill(cfg=NO_CHANNEL_CFG, _answer=_stub([], counter))
    check("F1 无通道时状态判 NOT_CONFIGURED",
          not status["configured"] and status["code"] == "NOT_CONFIGURED",
          json.dumps(status, ensure_ascii=False))
    check("F2 回补不空转：不升档、不写候选、不调 stub",
          r["code"] == "NOT_CONFIGURED" and r["promoted"] == 0
          and counter["n"] == 0 and not kb._read_candidates(),
          json.dumps({k: r[k] for k in ("code", "promoted", "skipped")}, ensure_ascii=False))

    # ---------------- G 低置信留候选 ----------------
    tmp = tempfile.mkdtemp(prefix="dp_kb_g_")
    _install_env(tmp)
    _patch_plan([{"key": "lt:含糊", "text": "含糊说法", "source": "longtail",
                  "evidence": {"n": 1}}])
    counter = {"n": 0}
    dec = {"ok": True, "channel": "brain", "model": "stub-model",
           "intent": "rule:test.demo", "confidence": 0.6, "alias": [], "note": "拿不准"}
    r = kb.backfill(cfg=CHANNEL_CFG, _answer=_stub([dec], counter))
    cands = kb._read_candidates()
    check("G1 低置信留 pending 不升档",
          r["promoted"] == 0 and r["pending"] == 1
          and cands and cands[0].get("status") == "pending"
          and cands[0].get("check") == "LOW_CONF",
          json.dumps(cands[0] if cands else {}, ensure_ascii=False))

    # ---------------- H 日配额闸住 ----------------
    tmp = tempfile.mkdtemp(prefix="dp_kb_h_")
    _install_env(tmp)
    _patch_plan([{"key": "lt:一", "text": "说法一", "source": "longtail", "evidence": {"n": 1}},
                 {"key": "lt:二", "text": "说法二", "source": "longtail", "evidence": {"n": 1}}])
    counter = {"n": 0}
    decs = [{"ok": True, "channel": "brain", "model": "stub-model",
             "intent": "rule:test.demo", "confidence": 0.92, "alias": [], "note": ""},
            {"ok": True, "channel": "brain", "model": "stub-model",
             "intent": "rule:test.demo", "confidence": 0.92, "alias": [], "note": ""}]
    cfg = json.loads(json.dumps(CHANNEL_CFG))
    cfg["kb"] = {"backfill_daily_cap": 1}
    r = kb.backfill(cfg=cfg, _answer=_stub(decs, counter))
    check("H1 配额 cap=1：只问 1 条，第二条跳过并记 QUOTA_EXHAUSTED",
          r["asked"] == 1 and r["skipped"] == 1 and r["code"] == "QUOTA_EXHAUSTED",
          json.dumps({k: r[k] for k in ("asked", "skipped", "code")}, ensure_ascii=False))

    # ---------------- I 待教归一 / 去重 / 频次累计 ----------------
    tmp = tempfile.mkdtemp(prefix="dp_kb_i_")
    _install_env(tmp)
    for raw in ("打开记事本", "打开 记事本！", "帮我打开记事本，", "（打开记事本）"):
        kb.learn({"text": raw, "source": "longtail", "n": 1})
    kb.learn({"text": "计算器调出来", "source": "longtail", "n": 2})
    tl = kb.teach_list(limit=5)
    teach_rows = kb._read_teach()
    top1 = tl["top"][0] if tl["top"] else {}
    check("I1 归一去重：同义说法合并为一条、频次累计 4",
          len(teach_rows) == 2 and top1.get("count") == 4,
          json.dumps(teach_rows, ensure_ascii=False))
    check("I2 频次排序：count=4 排前，count=2 在后",
          tl["top"][0]["count"] == 4 and tl["top"][1]["count"] == 2,
          json.dumps([x["count"] for x in tl["top"]], ensure_ascii=False))
    check("I3 待教行字段齐全（norm/text/count/first_ts/last_ts/source/status）",
          all(k in teach_rows[0] for k in ("norm", "text", "count", "first_ts",
                                           "last_ts", "source", "status", "entry_id")),
          json.dumps(teach_rows[0], ensure_ascii=False))

    # ---------------- J 总闸关闭：不联网、只留清单 ----------------
    tmp = tempfile.mkdtemp(prefix="dp_kb_j_")
    _install_env(tmp)
    kb._mg = None                                     # 软引用缺失 = fail-closed
    kb.learn({"text": "重复说法甲", "source": "longtail", "n": 3})
    kb.learn({"text": "重复说法乙", "source": "longtail", "n": 3})
    counter = {"n": 0}
    r = kb.promote_teach(cfg=CHANNEL_CFG, _answer=_stub([], counter))
    check("J1 gate 关闭 → GATE_CLOSED，不起草不联网",
          r["code"] == "GATE_CLOSED" and r["drafted"] == 0 and counter["n"] == 0,
          json.dumps({k: r[k] for k in ("code", "drafted", "scanned")}, ensure_ascii=False))
    check("J2 关闭态候选区保持为空、清单仍在",
          not kb._read_candidates() and kb.teach_list()["pending"] == 2,
          json.dumps(kb.teach_list(), ensure_ascii=False))

    # ---------------- K gate 开放 + 起草成功 → 候选 source=teach ----------------
    tmp = tempfile.mkdtemp(prefix="dp_kb_k_")
    _install_env(tmp)
    kb.learn({"text": "打开绘图板", "source": "longtail", "n": 3})
    kb._gate_open = lambda site="kb.learn": True      # type: ignore[attr-defined]
    counter = {"n": 0}
    dec = {"ok": True, "channel": "brain", "model": "stub-model",
           "intent": "rule:test.demo", "confidence": 0.94, "alias": [], "note": ""}
    r = kb.promote_teach(cfg=CHANNEL_CFG, _answer=_stub([dec], counter))
    cands = kb._read_candidates()
    check("K1 起草成功：drafted=1、候选批次 T0001",
          r["drafted"] == 1 and r["batch"] == "T0001",
          json.dumps({k: r[k] for k in ("drafted", "batch", "promoted")}, ensure_ascii=False))
    check("K2 候选行 source=teach、证据带回 entry_id/count",
          len(cands) == 1 and cands[0].get("source") == "teach"
          and cands[0].get("batch") == "T0001"
          and cands[0].get("evidence", {}).get("count") == 3
          and cands[0].get("evidence", {}).get("entry_id"),
          json.dumps(cands[0] if cands else {}, ensure_ascii=False))
    row = kb._read_teach()[0]
    check("K3 待教行置 candidate 并挂候选 id",
          row.get("status") == "candidate" and row.get("candidate_id") == cands[0]["id"],
          json.dumps(row, ensure_ascii=False))

    # ---------------- L 一致性拒收：未登记规则 id 留样本不丢 ----------------
    tmp = tempfile.mkdtemp(prefix="dp_kb_l_")
    _install_env(tmp)
    kb.learn({"text": "陌生说法丙", "source": "longtail", "n": 3})
    kb._gate_open = lambda site="kb.learn": True      # type: ignore[attr-defined]
    dec = {"ok": True, "channel": "brain", "model": "stub-model",
           "intent": "rule:no.such.rule", "confidence": 0.97, "alias": [], "note": ""}
    r = kb.promote_teach(cfg=CHANNEL_CFG, _answer=_stub([dec], counter))
    cands = kb._read_candidates()
    row = kb._read_teach()[0]
    check("L1 未登记规则 → 候选 rejected、check=BAD_RULE",
          r["rejected"] == 1 and cands and cands[0].get("status") == "rejected"
          and cands[0].get("check") == "BAD_RULE",
          json.dumps(cands[0] if cands else {}, ensure_ascii=False))
    check("L2 失败样本保留：teach 行仍在并记 reason",
          row.get("status") == "rejected" and row.get("reason"),
          json.dumps(row, ensure_ascii=False))

    # ---------------- M 只读 API 结构断言：teach_list / hit_stats ----------------
    tmp = tempfile.mkdtemp(prefix="dp_kb_m_")
    _install_env(tmp)
    kb.learn({"text": "结构断言说法", "source": "longtail", "n": 3})
    tl = kb.teach_list(limit=3)
    check("M1 teach_list 结构：count/top/promoted/pending",
          all(k in tl for k in ("count", "top", "promoted", "pending"))
          and all(k in tl["top"][0] for k in ("entry_id", "text", "count", "status", "ts", "source")),
          json.dumps(tl, ensure_ascii=False))
    hs = kb.hit_stats(days=7)
    check("M2 hit_stats 结构：总/规则/KB/T0/T1/模型占比与比率",
          all(k in hs for k in ("total", "rule_hits", "kb_hits", "t0", "t1", "model_t3",
                                "rule_rate", "kb_rate", "model_share", "kb_entries")),
          json.dumps(hs, ensure_ascii=False))
    check("M3 比率与计数为数值类型、区间合法",
          isinstance(hs["total"], int) and 0 <= hs["rule_rate"] <= 1
          and 0 <= hs["kb_rate"] <= 1 and 0 <= hs["model_share"] <= 1,
          json.dumps(hs, ensure_ascii=False))

    # ---------------- N resolve 处置后不再进 Top ----------------
    tmp = tempfile.mkdtemp(prefix="dp_kb_n_")
    _install_env(tmp)
    kb.learn({"text": "待教条目甲", "source": "longtail", "n": 3})
    kb.learn({"text": "待教条目乙", "source": "longtail", "n": 2})
    eid = kb._read_teach()[0]["entry_id"]
    rr = kb.resolve_teach(eid, "done", reason="人工已补规则")
    tl = kb.teach_list(limit=5)
    check("N1 resolve 返回 ok 且状态置 done",
          rr["ok"] and rr["status"] == "done", json.dumps(rr, ensure_ascii=False))
    check("N2 已处置条目不再出现在待教 Top",
          all(x["entry_id"] != eid for x in tl["top"]) and tl["pending"] == 1,
          json.dumps(tl["top"], ensure_ascii=False))

    ok = all(x[1] for x in res)
    if "--text" in sys.argv:
        print(f"巧手 Mindreach 知识库回补自检：{sum(1 for x in res if x[1])}/{len(res)} 通过")
        for name, good, detail in res:
            print(f" {'OK ' if good else '!! '} {name}" + (f"  [{detail}]" if detail else ""))
    else:
        print(json.dumps({"ok": ok, "cases": [
            {"name": n, "ok": g, "detail": d} for n, g, d in res]}, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
