# -*- coding: utf-8 -*-
"""服务模式安全约束自检（0.7.1）。

断言项：
  1  服务已装：RUNNING / AUTO_START / LocalSystem / 失败重启 5000-10000-30000 / RESET=86400
  2  提权确认默认关闭（config + state 双关）
  3  关闭时 decide 拒绝 DISABLED
  4  开启但无意图 -> NO_INTENT
  5  HMAC 被篡改 -> BAD_HMAC
  6  意图过期 -> EXPIRED
  7  非 UAC 弹窗 -> NOT_UAC
  8  候选进程不匹配 -> NO_MATCH
  9  nonce 重放 -> REPLAYED
 10  审计哈希链自洽（verify_audit.ok）
 11  一键停用：删除未决意图 + 落 DISABLED 审计行
 12  服务一键停用/恢复：START_TYPE 在 DEMAND_START 与 AUTO_START 之间往返，最终仍 RUNNING
 13  白名单 fail-closed：rules/adshield.json 不可读时 brain 侧不得放行（只读判定，不点鼠标）

用法（必须管理员）：
  .venv\\Scripts\\python.exe selftest_service_secure.py
退出码 0 = 全过。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import elevate, service  # noqa: E402

TS = time.strftime("%Y%m%d-%H%M%S")
OUT = ROOT / "logs" / f"service-securecheck-{TS}.json"
UAC_PROMPT = {"class": "Credential Dialog Xaml Host", "title": "用户帐户控制",
              "pid": 0, "exe": r"C:\Windows\System32\consent.exe"}
NOT_UAC_PROMPT = {"class": "Notepad", "title": "无标题 - 记事本", "pid": 0, "exe": "notepad.exe"}

results: list[dict] = []
lines: list[str] = []


def svc_of(payload: dict) -> dict:
    """status() 把字段平铺在顶层；兼容带 service 包装的形态。"""
    inner = payload.get("service")
    return inner if isinstance(inner, dict) else payload


def rec(name: str, ok: bool, detail, expect=None) -> None:
    results.append({"name": name, "ok": bool(ok), "detail": detail, "expect": expect})
    tag = "PASS" if ok else "FAIL"
    text = f"{tag} {name}: {detail}"
    if expect is not None and not ok:
        text += f" (expect={expect})"
    lines.append(text)
    print(text, flush=True)
    try:
        (ROOT / "logs" / f"service-securecheck-{TS}.log").write_text(
            "\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        pass


def main() -> int:
    # ---------- 1 服务已装 ----------
    st = service.status()
    svc = st.get("service", st)
    state = svc.get("state")
    rec("1.1 服务在跑", state == "RUNNING", f"state={state}")
    rec("1.2 自启", svc.get("start_type") == "AUTO_START", f"start_type={svc.get('start_type')}")
    rec("1.3 账户 LocalSystem", svc.get("account") == "LocalSystem", f"account={svc.get('account')}")
    rec("1.4 失败重启策略", svc.get("restarts") == [5000, 10000, 30000],
        f"restarts={svc.get('restarts')}")
    rec("1.5 重置周期", str(svc.get("reset_period")) == "86400", f"reset={svc.get('reset_period')}")
    plan = service.plan_install()
    cmds = plan.get("commands", {})
    rec("1.6 一键停用/卸载命令已备",
        bool(cmds.get("disable") or cmds.get("stop")) and bool(cmds.get("uninstall")),
        f"keys={sorted(cmds)}")

    # ---------- 2 默认关闭 ----------
    st0 = elevate.status()
    rec("2.1 提权确认默认关闭", st0.get("enabled") is False, f"enabled={st0.get('enabled')}")
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    rec("2.2 config 里默认 false", cfg.get("elevate", {}).get("enabled") is False,
        f"config.enabled={cfg.get('elevate', {}).get('enabled')}")

    # ---------- 3 关闭时拒绝 ----------
    d = elevate.decide(UAC_PROMPT, None, [], consume=False)
    rec("3 关闭时拒绝", d["code"] == "DISABLED", f"code={d['code']}", "DISABLED")

    # ---------- 4~9 打开后逐条拒绝 ----------
    elevate.disable()
    elevate.enable()
    d = elevate.decide(UAC_PROMPT, None, [], consume=False)
    rec("4 无意图拒绝", d["code"] == "NO_INTENT", f"code={d['code']}", "NO_INTENT")

    args = [str(Path(__file__).resolve())]
    req = elevate.request_elevation(sys.executable, args, ttl_s=120)
    if not req.get("ok"):
        rec("4.0 写意图成功", False, f"{req}")
        intent = None
    else:
        intent = req["intent"]
        rec("4.0 写意图成功", True, f"nonce={intent['nonce']}")

    cand_ok = [{"pid": 4242, "exe": sys.executable, "args": args}]
    cand_bad = [{"pid": 4243, "exe": sys.executable, "args": args + ["--other"]}]

    if intent:
        bad = dict(intent)
        bad["exe"] = r"C:\Windows\System32\cmd.exe"
        d = elevate.decide(UAC_PROMPT, bad, cand_ok, consume=False)
        rec("5 篡改意图拒绝", d["code"] == "BAD_HMAC", f"code={d['code']}", "BAD_HMAC")

        old = {k: v for k, v in intent.items() if k != "hmac"}
        old["ts"] = round(time.time() - 3600, 6)
        old["ttl_s"] = 60
        old["hmac"] = elevate._sign(old)  # 签名合法但已过期
        d = elevate.decide(UAC_PROMPT, old, cand_ok, consume=False)
        rec("6 过期意图拒绝", d["code"] == "EXPIRED", f"code={d['code']}", "EXPIRED")

        d = elevate.decide(NOT_UAC_PROMPT, intent, cand_ok, consume=False)
        rec("7 非 UAC 窗口拒绝", d["code"] == "NOT_UAC_PROMPT", f"code={d['code']}", "NOT_UAC_PROMPT")

        d = elevate.decide(UAC_PROMPT, intent, cand_bad, consume=False)
        rec("8 候选不匹配拒绝", d["code"] == "NO_MATCH", f"code={d['code']}", "NO_MATCH")

        d1 = elevate.decide(UAC_PROMPT, intent, cand_ok, consume=True)
        d2 = elevate.decide(UAC_PROMPT, intent, cand_ok, consume=True)
        rec("9 放行一次 + 重放拒绝",
            d1["allow"] and d2["code"] == "REPLAYED",
            f"first={d1['code']} second={d2['code']}", "ALLOW/REPLAYED")

    # ---------- 10 审计链 ----------
    v = elevate.verify_audit()
    rec("10 审计哈希链自洽", v.get("ok") is True, f"count={v.get('count')} broken_at={v.get('broken_at')}")

    # ---------- 11 一键停用 ----------
    before = (ROOT / "data" / "elevate" / "request.json").exists()
    cnt0 = len(elevate.tail_audit(500))
    elevate.disable()
    gone = not (ROOT / "data" / "elevate" / "request.json").exists()
    tail = elevate.tail_audit(3)
    has_disable_row = any(r.get("decision") == "disable" for r in tail)
    rec("11 一键停用", gone and has_disable_row,
        f"request存在(前)={before} request存在(后)={not gone} 审计行={has_disable_row} 行数{cnt0}->{len(elevate.tail_audit(500))}")

    # ---------- 12 服务停用/恢复往返 ----------
    if service._is_admin():
        d1r = service.disable()
        st1 = service.status().get("service", {})
        e1 = service.enable(start=True)
        for _ in range(20):
            time.sleep(1)
            if service.status().get("service", {}).get("state") == "RUNNING":
                break
        st2 = service.status().get("service", {})
        rec("12 服务停用/恢复往返",
            st1.get("start_type") == "DISABLED" and st2.get("start_type") == "AUTO_START",
            f"disable={d1r.get('ok')} 停用后={st1.get('start_type')}/{st1.get('state')} "
            f"恢复={e1.get('ok')} 恢复后={st2.get('start_type')}/{st2.get('state')}")
        rec("12.1 恢复后仍在跑", st2.get("state") == "RUNNING", f"state={st2.get('state')}")
    else:
        rec("12 服务停用/恢复往返", False, "非管理员，跳过（本脚本应以管理员运行）")

    # ---------- 13 白名单 fail-closed（只读判定，不点鼠标） ----------
    try:
        from types import SimpleNamespace

        from dp import brain_server

        class _Gate:
            @staticmethod
            def check(action):
                return {"allow": True, "need_confirm": False, "reason": "stub"}

        stub = SimpleNamespace(_gate=_Gate(), _whitelist=set(), cfg={})
        g = brain_server.BrainServer.guard(stub, "click", {"x": 1, "y": 1})
        rec("13 白名单空时 click 必须二次确认", g.get("allow") is True and g.get("need_confirm") is True,
            f"guard={g}")
    except Exception as e:  # noqa: BLE001
        rec("13 白名单 fail-closed", False, f"{type(e).__name__}: {e}")

    # ---------- 收尾：恢复默认关闭 ----------
    elevate.disable()

    fails = [r for r in results if not r["ok"]]
    payload = {"ts": TS, "admin": service._is_admin(), "total": len(results),
               "fail": len(fails), "results": results, "service_status": svc}
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nresult: total={len(results)} fail={len(fails)}")
    print(f"evidence: {OUT}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
