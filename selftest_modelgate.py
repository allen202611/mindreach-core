# -*- coding: utf-8 -*-
"""红队 E 线 A2 · 模型总闸离线自检：开关双态 + 关闭态零出站证据。

用法： .venv\\Scripts\\python.exe -X utf8 selftest_modelgate.py [--text]

覆盖：
  1. 缺省（无环境变量、无配置）= 开放；
  2. ``DP_NO_MODEL=1`` 强制关闭：require 返 NO_MODEL 带 site，拦截流水落盘；
  3. 环境变量只能关不能开：配置 enabled=true + 环境变量=1 仍关闭；
  4. 配置 enabled=false（无环境变量）= 关闭；
  5. set_enabled 合并写 + 备份 + 回读校验闭环；
  6. routing.chat 关闭态返 NO_MODEL，出站 urlopen 打点 0 次；开放态无通道时
     不走出站（LLM_NO_CHANNEL），同样 0 次打点。

全程离线：状态根隔离到临时目录，不读真实 config.json / data，不联网。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

# 必须在导入 dp 之前把状态根隔离到临时目录，避免读写真实 config/data。
_TMP = tempfile.mkdtemp(prefix="dp-modelgate-selftest-")
os.environ["MINDREACH_STATE"] = _TMP
os.environ.pop("DP_NO_MODEL", None)

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import modelgate, routing  # noqa: E402

CASES: list[dict] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    CASES.append({"name": name, "ok": bool(cond), "detail": detail})


def _urlopen_spy():
    """包一层 urlopen 打点：返回 (计数器, 还原函数)。"""
    calls = {"n": 0}
    orig = urllib.request.urlopen

    def spy(*args, **kwargs):
        calls["n"] += 1
        return orig(*args, **kwargs)

    urllib.request.urlopen = spy
    return calls, lambda: setattr(urllib.request, "urlopen", orig)


def main() -> int:
    # 1. 缺省开放
    check("1. 缺省（无 env/配置）总闸开放", modelgate.is_open() is True,
          f"open={modelgate.is_open()}")
    ok = modelgate.require("selftest.probe")
    check("1b. 开放态 require 返回 GATE_OPEN",
          ok["ok"] and ok["code"] == "GATE_OPEN" and ok["site"] == "selftest.probe",
          f"gate={ok}")

    # 2. 环境变量强制关闭
    os.environ["DP_NO_MODEL"] = "1"
    check("2. DP_NO_MODEL=1 强制关闭", modelgate.is_open() is False)
    blocked = modelgate.require("routing.chat", command="router.chat")
    check("2b. 关闭态 require 返 NO_MODEL 带 site",
          (not blocked["ok"]) and blocked["code"] == "NO_MODEL"
          and blocked["site"] == "routing.chat", f"gate={blocked}")
    st = modelgate.status()
    check("2c. status 记录被拦计数 ≥1 且有最近拦截",
          st["blocked_count"] >= 1 and st["last_block"] is not None
          and st["last_block"]["site"] == "routing.chat", f"status={st}")
    # 流水只记 site/时间/命令，不记内容
    rows = [json.loads(x) for x in Path(modelgate.AUDIT_FILE).read_text(
        encoding="utf-8").splitlines() if x.strip()]
    row = rows[-1]
    check("2d. 拦截流水无提示词/响应内容字段",
          set(row.keys()) >= {"ts", "event", "site", "command"}
          and "content" not in row and "prompt" not in row and "text" not in row,
          f"row={row}")

    # 3. 环境变量只能关不能开
    tmp_cfg = Path(_TMP) / "config.json"
    tmp_cfg.write_text(json.dumps({"model_gate": {"enabled": True}},
                                  ensure_ascii=False), encoding="utf-8")
    cfg = json.loads(tmp_cfg.read_text(encoding="utf-8"))
    check("3. env=1 时配置 enabled=true 仍关闭",
          modelgate.is_open(cfg) is False)
    res = modelgate.set_enabled(True, cfg_path=tmp_cfg)
    check("3b. env=1 下 set_enabled(True) 被拒（ENV_FORCES_CLOSED）",
          (not res["ok"]) and res["code"] == "ENV_FORCES_CLOSED", f"res={res}")

    # 4. 配置显式 false（无 env）= 关闭
    os.environ.pop("DP_NO_MODEL", None)
    cfg_off = {"model_gate": {"enabled": False}}
    check("4. 配置 enabled=false（无 env）= 关闭",
          modelgate.is_open(cfg_off) is False)
    cfg_on = {"model_gate": {"enabled": True}}
    check("4b. 配置 enabled=true（无 env）= 开放",
          modelgate.is_open(cfg_on) is True)

    # 5. set_enabled 闭环：备份 + 回读校验
    r1 = modelgate.set_enabled(False, cfg_path=tmp_cfg)
    check("5a. set_enabled(False) 写盘并回读校验通过",
          r1["ok"] and r1["verified"] and r1["enabled"] is False
          and Path(r1["backup"]).exists(), f"res={r1}")
    r2 = modelgate.set_enabled(True, cfg_path=tmp_cfg)
    check("5b. set_enabled(True) 回读校验通过、备份存在",
          r2["ok"] and r2["verified"] and r2["enabled"] is True
          and Path(r2["backup"]).exists(), f"res={r2}")

    # 6. 出站打点：关闭态 routing.chat → NO_MODEL 且 urlopen 0 次
    os.environ["DP_NO_MODEL"] = "1"
    calls, restore = _urlopen_spy()
    try:
        router = routing.Router(cfg={})
        out = router.chat([{"role": "user", "content": "hi"}], vision=False)
    finally:
        restore()
    check("6. 关闭态 routing.chat 返 NO_MODEL",
          (not out["ok"]) and out["code"] == "NO_MODEL"
          and out["site"] == "routing.chat", f"out={out}")
    check("6b. 关闭态出站 urlopen 打点 = 0（零出站）",
          calls["n"] == 0, f"urlopen_calls={calls['n']}")

    # 开放态：无任何已配置通道 → LLM_NO_CHANNEL，同样不发起出站
    os.environ.pop("DP_NO_MODEL", None)
    calls2, restore2 = _urlopen_spy()
    try:
        router2 = routing.Router(cfg={})
        out2 = router2.chat([{"role": "user", "content": "hi"}], vision=False)
    finally:
        restore2()
    check("7. 开放态无通道返 LLM_NO_CHANNEL（不烧 token）",
          (not out2["ok"]) and out2["code"] == "LLM_NO_CHANNEL", f"out={out2}")
    check("7b. 开放态无通道出站 urlopen 打点 = 0",
          calls2["n"] == 0, f"urlopen_calls={calls2['n']}")

    bad = [c for c in CASES if not c["ok"]]
    if "--text" in sys.argv:
        print(f"巧手 Mindreach modelgate 自检：{sum(1 for c in CASES if c['ok'])}/{len(CASES)} 通过")
        for c in CASES:
            print(f" {'OK ' if c['ok'] else '!! '} {c['name']}  [{c['detail']}]")
    else:
        print(json.dumps({"ok": not bad, "cases": CASES}, ensure_ascii=False))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
