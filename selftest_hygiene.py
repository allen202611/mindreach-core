# -*- coding: utf-8 -*-
"""清单模式 / 复合指令 / 品牌别名 的自测（不联网、不卸载真软件）。

跑法：.venv\\Scripts\\python.exe -X utf8 selftest_hygiene.py
原则：所有会落地的东西都在 _cache/selftest_hygiene/ 里，用完删干净；
      绝不在真实目录上试删除，也不调用任何真实卸载器。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import brand, hygiene                      # noqa: E402
from dp.im import plan as plan_mod                 # noqa: E402
from dp.im.base import ImMessage, Dedupe, handle   # noqa: E402

WORK = ROOT / "_cache" / "selftest_hygiene"
os.environ["DP_SAFE"] = "1"        # 自测永远不真的卸载任何软件
STEPS: list[dict] = []


def step(name: str, ok: bool, detail="") -> None:
    STEPS.append({"step": name, "ok": bool(ok), "detail": detail})
    print(("OK  " if ok else "!!  ") + name + (f"  {detail}" if detail else ""))


def main() -> int:
    shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(parents=True, exist_ok=True)
    # 自测用独立清单目录：绝不在真实 data/hygiene/plans 里生成可被"1"执行的单子
    hygiene.PLANS = WORK / "plans"
    hygiene.PLANS.mkdir(parents=True, exist_ok=True)

    # ---------- 1. 品牌别名
    step("别名归一 巧守→巧手", brand.normalize_alias("巧守帮我看下磁盘") == "巧手帮我看下磁盘")
    body, woke = brand.strip_wake("敲手，磁盘还剩多少")
    step("去掉唤醒词", woke and body == "磁盘还剩多少", body)
    step("显示名", brand.display("0.0") == "巧手 Mindreach v0.0", brand.display("0.0"))

    # ---------- 2. 空文件夹扫描（临时目录里造一个空的和一个非空的）
    empty = WORK / "downloads" / "空目录A"
    nested = WORK / "downloads" / "有东西B"
    empty.mkdir(parents=True)
    nested.mkdir(parents=True)
    (nested / "readme.txt").write_text("x", encoding="utf-8")
    keepdir = WORK / "downloads" / "别动我"
    keepdir.mkdir(parents=True)
    (keepdir / ".keep").write_text("", encoding="utf-8")
    scanned = [x["path"] for x in hygiene.scan_empty_dirs(
        limit=20, roots=[WORK / "downloads"])]
    step("扫到空目录", any("空目录A" in p for p in scanned), str(scanned))
    step("非空目录不在清单", not any("有东西B" in p for p in scanned))
    step(".keep 标记被尊重", not any("别动我" in p for p in scanned))

    # ---------- 3. 手工造一份清单 → 确认执行 → 撤销
    pid = "CTEST-" + str(int(time.time()))
    plan = {"id": pid, "created": time.time(), "expires": time.time() + 600,
            "kinds": ["dirs"], "state": "pending",
            "items": [{"id": "D1", "kind": "dir", "path": str(empty), "mb": 0.0,
                       "modified": "2026-12-20", "root": "downloads"}],
            "total_mb": 0.0}
    hygiene.PLANS.mkdir(parents=True, exist_ok=True)
    (hygiene.PLANS / f"{pid}.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    text = hygiene.describe(plan)
    step("清单正文含编号与确认提示", "D1" in text and "回「1」" in text)
    g = hygiene.apply(pid, which="all")
    step("无主清单拒绝微信确认", not g.get("ok") and g.get("code") == "NO_OWNER", str(g.get("code")))

    r = hygiene.apply(pid, which="all", allow_manual=True)
    step("确认后执行成功", r.get("ok") and r.get("done"), str(r.get("done")))
    step("原位置已清空", not empty.exists())
    moved = list((hygiene.TRASH / pid).rglob("*")) if (hygiene.TRASH / pid).exists() else []
    step("进了巧手回收站（没永久删）", bool(moved), str([str(x) for x in moved]))

    u = hygiene.undo()
    step("撤销还原成功", u.get("ok") and empty.exists(), str(u.get("restored")))
    step("还原后目录回到原位", empty.is_dir())

    # ---------- 4. 确认话术识别（不能把"可以吗"当授权）
    step("确认语识别", hygiene.resolve_confirm_text("1") == "yes"
         and hygiene.resolve_confirm_text("确认执行") == "yes")
    step("取消语识别", hygiene.resolve_confirm_text("2") == "no")
    step("闲话不算确认", hygiene.resolve_confirm_text("这个可以吗") == "")

    # ---------- 5. 复合指令
    sentence = "查磁盘空间，再把不用的软件清一下，顺便删掉空文件夹"
    step("识别为复合指令", plan_mod.is_compound(sentence), sentence)
    step("带时间的单件不算复合", not plan_mod.is_compound("十分钟后关屏"))
    segs = plan_mod.split(sentence)
    step("拆成三段", len(segs) == 3, str(segs))
    res = plan_mod.run("磁盘剩多少，内存占用多少", execute=False)
    kinds = [x["kind"] for x in res["segments"]]
    step("纯查询复合直接出答案", kinds == ["query", "query"], str(kinds))

    # ---------- 6. 端到端（handle，不执行真动作）
    dedupe = Dedupe(ttl_h=1)
    msg = ImMessage(msg_id="selftest-%d" % int(time.time() * 1000),
                    sender=(__import__("dp.util", fromlist=["load_config"])
                            .load_config().get("im", {}).get("whitelist") or ["self"])[0],
                    text="巧守，磁盘还剩多少？顺便看看内存", ts=time.time(),
                    channel="selftest", chat_id="selftest")
    reply, rec = handle(msg, dedupe=dedupe, execute=False)
    step("端到端：别名归一+复合回执", reply.status == "ok"
         and ("磁盘" in reply.text or "GB" in reply.text), reply.text[:80])

    # 没有待确认清单时回"1"要给提示，而不是删东西
    msg2 = ImMessage(msg_id="selftest2-%d" % int(time.time() * 1000),
                     sender=msg.sender, text="1", ts=time.time(),
                     channel="selftest", chat_id="selftest")
    reply2, _ = handle(msg2, dedupe=dedupe, execute=False)
    step("没有清单时回 1 不误删", "没有等你确认的清单" in reply2.text, reply2.text[:60])

    # ---------- 收尾
    shutil.rmtree(WORK, ignore_errors=True)
    bad = [s for s in STEPS if not s["ok"]]
    print(json.dumps({"ok": not bad, "total": len(STEPS), "failed": bad},
                     ensure_ascii=False, indent=2))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
