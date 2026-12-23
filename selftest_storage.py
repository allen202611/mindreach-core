# -*- coding: utf-8 -*-
"""线6 自测：storage 配额 LRU、分层保留、保护清单、降质判定（全部走临时夹具）。

跑法：.venv\\Scripts\\python.exe -X utf8 selftest_storage.py
原则：所有落地都在 _cache/selftest_storage/ 里，用完删干净；绝不碰真实 data/logs。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import storage  # noqa: E402

WORK = ROOT / "_cache" / "selftest_storage"
STEPS: list[dict] = []

OLD = time.time() - 10 * 86400
OLD_TRACE = time.time() - 30 * 86400
NOW = time.time()


def make_png(p: Path, w: int = 600, h: int = 200) -> None:
    from PIL import Image
    p.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (w, h), (120, 120, 120)).save(p, format="PNG")
    os.utime(p, (OLD, OLD))


def step(name: str, ok: bool, detail: str = "") -> None:
    STEPS.append({"step": name, "ok": bool(ok), "detail": detail})
    print(("OK  " if ok else "!!  ") + name + (f"  {detail}" if detail else ""))


def touch(p: Path, mtime: float, content: str = "{}") -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    os.utime(p, (mtime, mtime))


def build_fixture() -> None:
    shutil.rmtree(WORK, ignore_errors=True)
    # 证据：36 个旧 run（超 30 保留）+ 5 个新 run
    for i in range(36):
        d = WORK / "logs" / "routine-evidence" / f"run-old-{i:02d}"
        touch(d / "step-01.json", OLD, '{"step": 1}')
        touch(d / "step-01.png", OLD, "\x89PNG-fake")
    for i in range(5):
        d = WORK / "logs" / "routine-evidence" / f"run-new-{i:02d}"
        touch(d / "step-01.json", NOW, '{"step": 1}')
        touch(d / "step-01.png", NOW, "\x89PNG-fake")

    # 录制：旧 / 新各一
    touch(WORK / "data" / "recordings" / "rec-old" / "events.jsonl", OLD, "{}")
    touch(WORK / "data" / "recordings" / "rec-old" / "thumbs" / "0001.png", OLD, "\x89PNG-fake")
    touch(WORK / "data" / "recordings" / "rec-new" / "events.jsonl", NOW, "{}")
    # 保护清单里的演示录制：故意做成"最旧的一份"，若无保护必然被 LRU 首个删掉
    touch(WORK / "data" / "recordings" / "notepad-demo" / "events.jsonl", OLD, "{}")
    touch(WORK / "data" / "recordings" / "notepad-demo" / "frames" / "0001.png", OLD, "\x89PNG-fake")

    # 断点：56 个（超 50 保留）
    for i in range(56):
        mtime = OLD if i < 6 else NOW
        touch(WORK / "logs" / "state" / f"state-{i:02d}.json", mtime, "{}")

    # 截图缓存（真实 PNG，宽 600 > 480，应进降质清单）
    make_png(WORK / "_cache" / "screens" / "old.png")
    make_png(WORK / "_cache" / "screens" / "new.png")
    os.utime(WORK / "_cache" / "screens" / "new.png", (NOW, NOW))

    # 审计保护清单 + 追踪日志
    for name in ("routine.jsonl", "ladder.jsonl", "auth.jsonl"):
        touch(WORK / "logs" / name, OLD, "{}")
    touch(WORK / "logs" / "trace-old.jsonl", OLD_TRACE, "{}")
    touch(WORK / "logs" / "trace-new.jsonl", NOW, "{}")


def cfg() -> dict:
    return {
        "storage": {"quota_mb": 1, "evidence_keep_runs": 30, "state_keep": 50,
                    "audit_protected": ["routine.jsonl", "ladder.jsonl", "auth.jsonl"],
                    # 保护清单（默认单里也有 notepad-demo，这里显式写一遍，验证"配置可覆盖/追加"）
                    "protected_paths": ["data/recordings/notepad-demo"]},
        "trace": {"keep_days": 14},
    }


def main() -> int:
    build_fixture()
    st = storage.Storage(cfg(), root=WORK)

    # 1. 保护清单不进候选
    plan = st.plan_prune()
    cand_paths = {c["path"] for c in plan["candidates"]}
    protected_ok = all(not any(p.endswith(n) for p in cand_paths)
                       for n in ("routine.jsonl", "ladder.jsonl", "auth.jsonl"))
    step("审计保护日志不进清理清单", protected_ok, str(sorted(cand_paths)[:3]))

    # 1b. 保护清单：演示录制最旧也不进候选，dry-run 报"受保护 N 项"
    prot_ok = not any("notepad-demo" in p for p in cand_paths)
    step("保护清单(notepad-demo)不进清理候选", prot_ok,
         f"候选里有 notepad-demo={any('notepad-demo' in p for p in cand_paths)}")
    cnt = plan.get("protected_count", -1)
    step("dry-run 显示受保护项数", cnt >= 1, f"protected_count={cnt} {plan.get('summary')}")
    step("受保护清单含 notepad-demo",
         any("notepad-demo" in (x.get("path") or "") for x in plan.get("protected", [])))
    st.prune(apply=False)
    step("dry-run 后演示录制仍在", (WORK / "data" / "recordings" / "notepad-demo" / "events.jsonl").exists())

    # 1c. 缺配置时：默认保护清单仍然生效（配置漏写 protected_paths，演示录制也不能被动）
    cfg_bare = {"storage": {"quota_mb": 1, "evidence_keep_runs": 30, "state_keep": 50,
                            "audit_protected": ["routine.jsonl", "ladder.jsonl", "auth.jsonl"]},
                "trace": {"keep_days": 14}}
    st_bare = storage.Storage(cfg_bare, root=WORK)
    plan_bare = st_bare.plan_prune()
    bare_prot = [x.get("path") or "" for x in plan_bare.get("protected", [])]
    step("缺配置时默认保护清单生效",
         any("notepad-demo" in p for p in bare_prot)
         and not any("notepad-demo" in c["path"] for c in plan_bare["candidates"])
         and int(plan_bare.get("protected_count") or 0) >= 1,
         f"protected={bare_prot} count={plan_bare.get('protected_count')}")

    # 2. 旧证据 run = 删图保 JSON；新 run 不进清单
    ev = [c for c in plan["candidates"] if c["kind"] == "evidence"]
    step("超保留期证据目录列为 prune_images",
         len(ev) == 11 and all(c["action"] == "prune_images" for c in ev), f"{len(ev)} 个")
    step("证据目录保留 JSON", all(any(k.endswith(".json") for k in c["keep"]) for c in ev))

    # 3. 断点超量进清单
    stt = [c for c in plan["candidates"] if c["kind"] == "state"]
    step("超量断点列为删除", len(stt) == 6, f"{len(stt)} 个")

    # 4. dry-run 不动文件
    before = {p: p.stat().st_size for p in WORK.rglob("*") if p.is_file()}
    st.prune(apply=False)
    after = {p: p.stat().st_size for p in WORK.rglob("*") if p.is_file()}
    step("dry-run 不删任何文件", before == after)

    # 4b. 图片降质清单（dry-run，须在 prune 删缓存之前看）
    opt = st.plan_optimize()
    step("截图/证据图进入降质清单", len(opt["candidates"]) >= 1, f"{len(opt['candidates'])} 张")
    png_intact = (WORK / "_cache" / "screens" / "new.png").exists()
    step("降质 dry-run 不改图", png_intact)

    # 5. apply 真清理：旧证据 PNG 删、JSON 留；旧断点删；保护日志完好
    res = st.prune(apply=True)
    step("apply 返回 ok", res["ok"], str(res.get("error")))
    old_ev = WORK / "logs" / "routine-evidence" / "run-old-00"
    step("旧证据 PNG 已删", not (old_ev / "step-01.png").exists())
    step("旧证据 JSON 保留", (old_ev / "step-01.json").exists())
    new_ev = WORK / "logs" / "routine-evidence" / "run-new-00"
    step("新证据图片保留", (new_ev / "step-01.png").exists())
    step("旧断点已删", not (WORK / "logs" / "state" / "state-00.json").exists())
    step("新断点保留", (WORK / "logs" / "state" / "state-55.json").exists())
    step("审计保护日志完好", all((WORK / "logs" / n).exists()
                               for n in ("routine.jsonl", "ladder.jsonl", "auth.jsonl")))
    # 5b. 真清理跑完，受保护的演示录制必须一个字节都没动
    demo = WORK / "data" / "recordings" / "notepad-demo"
    step("apply 后演示录制仍完整",
         (demo / "events.jsonl").exists() and (demo / "frames" / "0001.png").exists(),
         f"exists={demo.exists()}")
    step("apply 的 items 里没有 notepad-demo",
         not any("notepad-demo" in (i.get("path") or "") for i in res["data"]["items"]))
    step("超期追踪日志已删", not (WORK / "logs" / "trace-old.jsonl").exists())
    step("新追踪日志保留", (WORK / "logs" / "trace-new.jsonl").exists())

    # 6. 有锁（流程在跑）时拒绝 apply
    (WORK / "logs" / "routine.lock").write_text("{}", encoding="utf-8")
    busy = st.prune(apply=True)
    step("routine.lock 存在时 apply 拒绝(BUSY)", not busy["ok"] and busy["error"]["code"] == "BUSY",
         str(busy.get("error")))
    (WORK / "logs" / "routine.lock").unlink(missing_ok=True)

    # 7. 真删分支：在**系统临时目录**里造样件（不在真实 data/logs，也不在用户目录）
    #    验证 delete_dir / delete_file 真的落地、审计记录 dry_run=false、
    #    以及"受保护目录就算被 LRU 排到第一，真删那一步也会抛 PROTECTED 且文件还在"。
    tmp_root = Path(tempfile.mkdtemp(prefix="dp_storage_del_"))
    try:
        tmp_rec_old = tmp_root / "data" / "recordings" / "gone-old"
        touch(tmp_rec_old / "events.jsonl", OLD, "{}")
        touch(tmp_rec_old / "thumbs" / "0001.png", OLD, "\x89PNG-fake")
        tmp_rec_prot = tmp_root / "data" / "recordings" / "keep-me"
        touch(tmp_rec_prot / "events.jsonl", OLD, "{}")
        touch(tmp_root / "logs" / "state" / "state-old.json", OLD, "{}")
        cfg_del = {"storage": {"quota_mb": 1, "evidence_keep_runs": 30, "state_keep": 0,
                                "audit_protected": [], "protected_paths": ["data/recordings/keep-me"]},
                   "trace": {"keep_days": 14}}
        st_del = storage.Storage(cfg_del, root=tmp_root)
        plan_del = st_del.plan_prune()
        step("[真删] 受保护目录不进候选",
             not any("keep-me" in c["path"] for c in plan_del["candidates"]),
             f"protected_count={plan_del.get('protected_count')}")
        del_res = st_del.prune(apply=True)
        step("[真删] apply 返回 ok 且回收字节>0",
             del_res["ok"] and del_res["data"]["freed_bytes"] > 0,
             f"freed={del_res['data']['freed_bytes']}")
        step("[真删] 无保护的旧录制目录已被真删", not tmp_rec_old.exists())
        step("[真删] 旧断点文件已被真删",
             not (tmp_root / "logs" / "state" / "state-old.json").exists())
        step("[真删] 受保护目录一个文件都没动",
             (tmp_rec_prot / "events.jsonl").exists())
        audit_lines = []
        ap = tmp_root / "logs" / "storage-audit.jsonl"
        if ap.exists():
            audit_lines = [json.loads(x) for x in ap.read_text(encoding="utf-8").splitlines()
                           if x.strip()]
        step("[真删] 审计流水记录 dry_run=false",
             any(r.get("dry_run") is False and str(r.get("action")) == "prune"
                 for r in audit_lines),
             f"{len(audit_lines)} 条")
        # 兜底那道闸：绕过候选生成，直接对着受保护路径调私有删除函数
        c = storage.Candidate(tmp_rec_prot, "recording", 123, OLD, action="delete_dir")
        raised = ""
        try:
            st_del._apply_candidate(c)
        except OSError as e:
            raised = str(e)
        step("[真删] 命中保护清单时 _apply_candidate 抛 PROTECTED",
             raised.startswith("PROTECTED") and (tmp_rec_prot / "events.jsonl").exists(),
             raised[:80])
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    # 8. 抓图判定：move/wheel 不抓，语义事件抓，未列名保守不抓
    step("mouse_move 不抓图", not st.should_thumb("mouse_move"))
    step("wheel 不抓图", not st.should_thumb("wheel"))
    step("mouse_down 抓图", st.should_thumb("mouse_down"))
    step("key_up 抓图", st.should_thumb("key_up"))
    step("未列名事件保守不抓", not st.should_thumb("some_unknown_event"))

    # 9. status 信封
    status = st.status()
    step("status 返回占用与可回收", status["ok"] and "usage" in status["data"])

    shutil.rmtree(WORK, ignore_errors=True)
    bad = [s for s in STEPS if not s["ok"]]
    print(json.dumps({"ok": not bad, "total": len(STEPS), "failed": bad},
                     ensure_ascii=False, indent=2))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
