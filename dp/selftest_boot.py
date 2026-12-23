# -*- coding: utf-8 -*-
"""line31 自启 / 僵死拉起闭环离线自测（无头、不联网、不写现役计划任务/注册表）。

覆盖：
  1) 心跳超期（假心跳 mtime 过期）→ stale=true，verdict=stale；
  2) 心跳新鲜 → stale=false，verdict=alive；
  3) ``pull_up`` 幂等：已有实例时第二次调用零启动，返回 ALREADY_RUNNING；
  4) 拉起失败路径：启动器返回非 0 → ok=false + code 明确 + 不写"成功"；
     （另覆盖进程扫不到 PROCESS_NOT_FOUND、心跳超时 HEARTBEAT_TIMEOUT 两条失败支路）
  5) ``status()`` 三组字段（alive / heartbeat_age_s / stale）齐全且类型正确；
  6) 计划任务"被禁用"能用假任务 XML 检出（不碰真任务）；缺失任务如实报 missing。

所有进程扫描 / 计划任务查询都用桩替换；心跳文件落到临时目录，不污染 logs。
"""
from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

from . import boot

_CASES: list[tuple[str, callable]] = []


def case(name: str):
    def deco(fn):
        _CASES.append((name, fn))
        return fn
    return deco


def _tmp_heartbeat() -> tuple[Path, str]:
    d = tempfile.mkdtemp(prefix="dp_boot_selftest_")
    hb = Path(d) / "poller-heartbeat.json"
    return hb, d


def _fresh_heartbeat(hb: Path) -> None:
    hb.write_text('{"ts": %f}' % time.time(), encoding="utf-8")


def _stale_heartbeat(hb: Path, grace_s: float) -> None:
    hb.write_text('{"ts": 1}', encoding="utf-8")
    old = time.time() - (grace_s + 60)
    os.utime(hb, (old, old))


# ---------------------------------------------------------------- 心跳判据
@case("心跳超期（假心跳 mtime 过期）→ stale=true，verdict=stale")
def _t_stale_heartbeat() -> None:
    hb, _ = _tmp_heartbeat()
    _stale_heartbeat(hb, boot.HEARTBEAT_GRACE_S)
    boot.HEARTBEAT_FILE = hb
    boot._poller_instances = lambda: [{"pid": 999, "cmdline": "x pythonw im run"}]
    probe = boot.probe_stale()
    assert probe["alive"] is True, probe
    assert probe["heartbeat_present"] is True, probe
    assert probe["stale"] is True, probe
    assert probe["verdict"] == "stale", probe
    assert probe["heartbeat_age_s"] is not None and probe["heartbeat_age_s"] > boot.HEARTBEAT_GRACE_S, probe


@case("心跳新鲜 → stale=false，verdict=alive，age_s 为非负数值")
def _t_fresh_heartbeat() -> None:
    hb, _ = _tmp_heartbeat()
    _fresh_heartbeat(hb)
    boot.HEARTBEAT_FILE = hb
    boot._poller_instances = lambda: [{"pid": 1001, "cmdline": "x pythonw im run"}]
    probe = boot.probe_stale()
    assert probe["alive"] is True, probe
    assert probe["heartbeat_present"] is True, probe
    assert probe["stale"] is False, probe
    assert probe["verdict"] == "alive", probe
    assert isinstance(probe["heartbeat_age_s"], float), probe
    assert probe["heartbeat_age_s"] >= 0, probe


# ---------------------------------------------------------------- 幂等拉起
@case("pull_up 幂等：已有实例时零启动，返回 ALREADY_RUNNING")
def _t_idempotent_already_running() -> None:
    hb, _ = _tmp_heartbeat()
    _fresh_heartbeat(hb)
    boot.HEARTBEAT_FILE = hb
    boot._poller_instances = lambda: [{"pid": 2002, "cmdline": "x pythonw im run"}]
    calls = {"n": 0}

    def starter() -> dict:
        calls["n"] += 1
        return {"ok": True, "how": "wscript"}

    r = boot.pull_up(reason="selftest", starter=starter, sleep_fn=lambda _: None)
    assert r["ok"] is True, r
    assert r["code"] == "ALREADY_RUNNING", r
    assert r["started"] is False, r
    assert calls["n"] == 0, "已有实例不得再调用启动器"
    assert r["pids"] == [2002], r


@case("pull_up 失败：启动器返回非 0 → ok=false + code=LAUNCH_FAILED，不写成功")
def _t_launch_failed() -> None:
    hb, _ = _tmp_heartbeat()
    _fresh_heartbeat(hb)
    boot.HEARTBEAT_FILE = hb
    boot._poller_instances = lambda: []

    def starter() -> dict:
        return {"ok": False, "code": "ENOENT", "msg": "wscript 缺失：启动器抛错"}

    r = boot.pull_up(reason="selftest", starter=starter, sleep_fn=lambda _: None)
    assert r["ok"] is False, r
    assert r["code"] == "LAUNCH_FAILED", r
    assert r["started"] is False, r
    assert "wscript 缺失" in r["detail"], r
    assert r["pids"] == [], r


@case("pull_up 失败支路：进程扫不到 → PROCESS_NOT_FOUND；心跳不刷新 → HEARTBEAT_TIMEOUT")
def _t_failure_branches() -> None:
    hb, _ = _tmp_heartbeat()
    boot.HEARTBEAT_FILE = hb
    # 支路 A：启动器成功但始终扫不到进程
    boot._poller_instances = lambda: []
    r1 = boot.pull_up(reason="selftest", starter=lambda: {"ok": True, "how": "pythonw"},
                      sleep_fn=lambda _: None, confirm_timeout_s=0.01, poll_interval_s=0.01)
    assert r1["ok"] is False and r1["code"] == "PROCESS_NOT_FOUND", r1
    assert r1["started"] is True, r1

    # 支路 B：进程出现了，但心跳一直缺失（不刷新）
    instances: dict = {"list": []}
    boot._poller_instances = lambda: instances["list"]

    def starter2() -> dict:
        instances["list"] = [{"pid": 3003, "cmdline": "x pythonw im run"}]
        return {"ok": True, "how": "pythonw"}

    r2 = boot.pull_up(reason="selftest", starter=starter2,
                      sleep_fn=lambda _: None, confirm_timeout_s=0.01, poll_interval_s=0.01)
    assert r2["ok"] is False and r2["code"] == "HEARTBEAT_TIMEOUT", r2
    assert r2["started"] is True and r2["pids"] == [3003], r2


# ---------------------------------------------------------------- status 字段
@case("status() 三组字段齐全且类型正确：alive/heartbeat_age_s/stale + 任务只读状态")
def _t_status_fields() -> None:
    hb, _ = _tmp_heartbeat()
    _fresh_heartbeat(hb)
    boot.HEARTBEAT_FILE = hb
    boot._poller_instances = lambda: [{"pid": 4004, "cmdline": "x pythonw im run"}]
    st = boot.status()
    # 三组核心字段
    assert isinstance(st["alive"], bool), st
    assert isinstance(st["stale"], bool), st
    assert st["heartbeat_age_s"] is None or isinstance(st["heartbeat_age_s"], float), st
    # 附带说明字段
    assert isinstance(st["heartbeat_present"], bool), st
    assert isinstance(st["verdict"], str) and st["verdict"], st
    assert isinstance(st["grace_s"], float), st
    # 旧字段兼容
    assert st["poller_alive"] == st["alive"], st
    # 任务表：每条都有 exists/enabled/state，不假报已启用
    assert isinstance(st["tasks"], dict), st
    for name, t in st["tasks"].items():
        assert isinstance(t["exists"], bool), (name, t)
        assert isinstance(t["enabled"], bool), (name, t)
        assert isinstance(t["state"], str) and t["state"], (name, t)


# ---------------------------------------------------------------- 计划任务禁用检出
@case("假任务 XML：被禁用任务能检出 enabled=false；缺失任务如实报 missing（不碰真任务）")
def _t_task_disabled_detect() -> None:
    disabled_xml = (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <Settings>\n"
        "    <Enabled>false</Enabled><State>Disabled</State>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>\n"
        "  </Settings>\n"
        '  <Actions Context="Author"><Exec>'
        '<Command>"C:\\Apps\\Qiaoshou\\.venv\\Scripts\\python.exe"</Command>'
        '<Arguments>-X utf8 "C:\\Apps\\Qiaoshou\\dp\\cli.py" boot watch</Arguments>'
        "</Exec></Actions>\n</Task>"
    )
    info = boot._parse_task_xml(disabled_xml)
    assert info["exists"] is True, info
    assert info["enabled"] is False, info
    assert info["state"] == "Disabled", info
    assert info["restart_count"] == "3", info
    assert info["restart_interval"] == "PT1M", info
    assert info["start_when_available"] is True, info
    assert "boot watch" in (info["action_args"] or ""), info

    ready_xml = (
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
        "<Settings><Enabled>true</Enabled></Settings></Task>"
    )
    info2 = boot._parse_task_xml(ready_xml)
    assert info2["enabled"] is True, info2

    # 缺失任务：桩掉 _ps，返回非 0 → state=missing，enabled=False，不假报启用
    orig_ps = boot._ps
    boot._ps = lambda cmd, timeout=25.0: (1, "ERROR: 系统找不到指定的文件。")
    try:
        miss = boot._task_status("巧手-不存在的任务-自测")
    finally:
        boot._ps = orig_ps
    assert miss["exists"] is False, miss
    assert miss["enabled"] is False, miss
    assert miss["state"] == "missing", miss


def run_all(verbose: bool = False) -> dict:
    rows, failed = [], 0
    for name, fn in _CASES:
        try:
            fn()
            rows.append({"case": name, "ok": True})
        except AssertionError as e:
            failed += 1
            rows.append({"case": name, "ok": False, "why": f"断言失败: {e}"})
        except Exception as e:
            failed += 1
            rows.append({"case": name, "ok": False,
                          "why": f"{type(e).__name__}: {e}"})
        if verbose:
            r = rows[-1]
            print(("PASS " if r["ok"] else "FAIL ") + name +
                  ("" if r["ok"] else " -> " + r.get("why", "")))
    return {"ok": failed == 0, "total": len(rows), "failed": failed, "rows": rows}


if __name__ == "__main__":
    r = run_all(verbose=True)
    print(f"\nboot 闭环自测：{r['total'] - r['failed']}/{r['total']} 通过")
    raise SystemExit(0 if r["ok"] else 1)
