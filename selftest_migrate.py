# -*- coding: utf-8 -*-
"""line24 · 设置包迁移离线自检：导出/导入/错误三分/剔除/局域网 loopback 端到端。

用法： .venv\\Scripts\\python.exe -X utf8 selftest_migrate.py [--text]

全程离线、不联网、不真机、不写真实 config.json（状态根隔离到临时目录）。
覆盖：
  1. 导出→导入往返，键值一致；
  2. 口令错 → BAD_PASSWORD（msg 恰为「口令不正确」）；
  3. 信封被改一字节 → TAMPERED；
  4. v=1 旧版本 → VERSION_MISMATCH；
  5. 缺字段 → MISSING_FIELD（不是版本不符）；
  6. 空口令 → EMPTY_PASSWORD；
  7. license / 设备槽位 / 密钥被硬剔除；
  8. overwrite 覆盖、fill 补缺失，applied/skipped 计数正确；
  9. 导入写前留 .bak_migrate_* 备份；
 10. qr_available() 返布尔不抛；qr_text 返 str|None；
 11. 私网放行 / 公网拒 BAD_HOST；
 12. 配对码错 → BAD_PAIR_CODE；
 13. 二次请求 → TOKEN_USED；
 14. serve_once + send_to loopback 真 socket 端到端跑通一次。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

# 必须在导入 dp 之前把状态根隔离到临时目录，避免读写真实 config/data。
_TMP = tempfile.mkdtemp(prefix="dp-migrate-selftest-")
os.environ["MINDREACH_STATE"] = _TMP

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp import migrate  # noqa: E402

CASES: list[dict] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    CASES.append({"name": name, "ok": bool(cond), "detail": detail})


def _read_cfg() -> dict:
    p = Path(migrate.CONFIG_PATH) if hasattr(migrate, "CONFIG_PATH") else None
    from dp.util import CONFIG_PATH
    p = Path(CONFIG_PATH)
    if not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8-sig"))


def main() -> int:
    # ---------------------------------------------------------------- 夹具
    cfg_src = {
        "voice": {"engine": "sherpa", "pace": "normal", "max_utt_s": 8.0},
        "ui": {"glow_show": True, "language": "zh-CN"},
        "workspace": {"displays": ["DISPLAY2"], "min_overlap": 0.5},
        "model_gate": {"enabled": True},
    }
    tmpdir = Path(_TMP)
    migrate.where_exported()
    bundle_ok = tmpdir / "roundtrip.mrprofile"

    # 1. 导出→导入往返，键值一致
    exp = migrate.export_bundle(bundle_ok, "pw123456", cfg=cfg_src)
    check("1. 导出成功 ok=True", exp["ok"] and exp["code"] == "EXPORTED",
          f"size={exp['size']} kdf-msg={exp['msg']}")
    imp = migrate.import_bundle(bundle_ok, "pw123456", mode="overwrite")
    check("1b. 导入成功 ok=True", imp["ok"] and imp["code"] == "IMPORTED",
          f"applied={imp['applied']} skipped={imp['skipped']}")
    back = _read_cfg()
    same = (back.get("voice") == cfg_src["voice"]
            and back.get("ui") == cfg_src["ui"]
            and back.get("workspace") == cfg_src["workspace"])
    check("1c. 往返后配置键值一致", same,
          f"voice={back.get('voice')} ui={back.get('ui')} ws={back.get('workspace')}")

    # 2. 口令错 → BAD_PASSWORD，msg 恰为「口令不正确」
    bad_pw = migrate.import_bundle(bundle_ok, "wrong-password")
    check("2. 口令错 → BAD_PASSWORD",
          (not bad_pw["ok"]) and bad_pw["code"] == "BAD_PASSWORD"
          and bad_pw["msg"] == "口令不正确", f"res={bad_pw}")

    # 3. 信封被改一字节 → TAMPERED（改信封里的 sha256 校验串，解密后明文哈希不符）
    tampered = tmpdir / "tampered.mrprofile"
    raw = bundle_ok.read_bytes()
    env = json.loads(raw.decode("utf-8"))
    sha = env["sha256"]
    env["sha256"] = ("0" if sha[0] != "0" else "1") + sha[1:]
    tampered.write_text(json.dumps(env, ensure_ascii=False, indent=2), encoding="utf-8")
    tam = migrate.import_bundle(tampered, "pw123456")
    check("3. 信封被改 → TAMPERED",
          (not tam["ok"]) and tam["code"] == "TAMPERED", f"res={tam}")

    # 4. v=1 旧版本 → VERSION_MISMATCH
    old = tmpdir / "v1.mrprofile"
    old.write_text(json.dumps({"v": 1, "app": "qiaoshou", "kind": "profile"}),
                   encoding="utf-8")
    old_imp = migrate.import_bundle(old, "pw123456")
    check("4. v=1 旧版本 → VERSION_MISMATCH",
          (not old_imp["ok"]) and old_imp["code"] == "VERSION_MISMATCH",
          f"res={old_imp}")

    # 5. 缺字段 → MISSING_FIELD（不是版本不符）
    miss = tmpdir / "miss.mrprofile"
    miss.write_text(json.dumps({"v": 2, "app": "qiaoshou", "kind": "profile"}),
                    encoding="utf-8")
    miss_imp = migrate.import_bundle(miss, "pw123456")
    check("5. 缺字段 → MISSING_FIELD（非版本不符）",
          (not miss_imp["ok"]) and miss_imp["code"] == "MISSING_FIELD",
          f"res={miss_imp}")

    # 6. 空口令 → EMPTY_PASSWORD
    empty_exp = migrate.export_bundle(tmpdir / "empty.mrprofile", "")
    empty_imp = migrate.import_bundle(bundle_ok, "")
    check("6. 空口令 → EMPTY_PASSWORD",
          (not empty_exp["ok"]) and empty_exp["code"] == "EMPTY_PASSWORD"
          and (not empty_imp["ok"]) and empty_imp["code"] == "EMPTY_PASSWORD",
          f"exp={empty_exp['code']} imp={empty_imp['code']}")

    # 7. license / 设备槽位 / 密钥被硬剔除
    dirty_cfg = {
        "voice": {"engine": "sherpa"},
        "license": {"edition": "pro", "license_id": "abcd", "sig": "xx",
                    "features": ["cloud"], "buyer": "x"},
        "device_slots": [{"id": 1}],
        "model_gate": {"enabled": True},
        "vault": {"enabled": True, "port": 47851, "backup_dir": "C:/x",
                  "token": "abc-secret"},
        "api_key": "sk-secret",
    }
    payload = migrate._collect_payload(dirty_cfg)
    settings = payload["settings"]
    stripped = ("license" not in settings and "device_slots" not in settings
                and "api_key" not in settings
                and "port" not in settings.get("vault", {})
                and "backup_dir" not in settings.get("vault", {})
                and "token" not in settings.get("vault", {}))
    check("7. license/槽位/密钥导出前被剔除", stripped,
          f"keys={list(settings.keys())} vault={settings.get('vault')}")

    dirty_exp = migrate.export_bundle(tmpdir / "dirty.mrprofile", "pw123456",
                                      cfg=dirty_cfg)
    dirty_env, _ = migrate._read_envelope(tmpdir / "dirty.mrprofile")
    dirty_plain, _ = migrate._decrypt_env(dirty_env, "pw123456")
    dset = dirty_plain["settings"]
    check("7b. 解开后包内无 license/槽位/密钥字段",
          "license" not in dset and "device_slots" not in dset
          and "api_key" not in dset and "token" not in json.dumps(dset),
          f"keys={list(dset.keys())}")
    insp = migrate.inspect_bundle(tmpdir / "dirty.mrprofile")
    check("7c. inspect 不带 license/设备槽位标记",
          insp["ok"] and insp["carries_license"] is False
          and insp["carries_device_slots"] is False, f"insp={insp}")

    # 8. overwrite 覆盖 / fill 补缺失，计数正确
    b1 = migrate.export_bundle(tmpdir / "b1.mrprofile", "pw123456", cfg={
        "voice": {"engine": "sherpa", "pace": "normal"},
        "ui": {"glow_show": True},
    })
    i1 = migrate.import_bundle(tmpdir / "b1.mrprofile", "pw123456", mode="overwrite")
    check("8a. 首包 overwrite 导入 applied>0", i1["ok"] and i1["applied"] == 3,
          f"applied={i1['applied']} skipped={i1['skipped']}")

    b2 = migrate.export_bundle(tmpdir / "b2.mrprofile", "pw123456", cfg={
        "voice": {"engine": "edge", "pace": "fast", "max_utt_s": 8.0},
        "ui": {"glow_show": False, "language": "zh-CN"},
    })
    i2 = migrate.import_bundle(tmpdir / "b2.mrprofile", "pw123456", mode="overwrite")
    cur = _read_cfg()
    check("8b. overwrite 覆盖已存在键",
          cur["voice"]["engine"] == "edge" and cur["voice"]["pace"] == "fast"
          and cur["ui"]["glow_show"] is False and cur["ui"]["language"] == "zh-CN",
          f"voice={cur['voice']} ui={cur['ui']}")

    b3 = migrate.export_bundle(tmpdir / "b3.mrprofile", "pw123456", cfg={
        "voice": {"engine": "edge", "tts_rate": 1.2},
        "workspace": {"displays": ["DISPLAY2"]},
    })
    i3 = migrate.import_bundle(tmpdir / "b3.mrprofile", "pw123456", mode="fill")
    cur = _read_cfg()
    check("8c. fill 不动已存在键、只补缺失",
          cur["voice"]["engine"] == "edge" and cur["voice"]["tts_rate"] == 1.2
          and cur["workspace"]["displays"] == ["DISPLAY2"],
          f"voice={cur['voice']} ws={cur['workspace']}")
    check("8d. fill 计数：applied=新键数, skipped=已存在键数",
          i3["ok"] and i3["applied"] == 1 and i3["skipped"] == 2,
          f"applied={i3['applied']} skipped={i3['skipped']}")

    # 9. 导入写前留 .bak_migrate_* 备份
    from dp.util import DATA
    backups = list((DATA / "config-backups").glob(".bak_migrate_*"))
    check("9. 写前备份 .bak_migrate_* 存在", len(backups) >= 1,
          f"files={[b.name for b in backups]}")

    # 10. 二维码探测：返布尔不抛；qr_text 返 str|None
    avail = migrate.qr_available()
    check("10. qr_available() 返回布尔且不抛", isinstance(avail, bool),
          f"available={avail}")
    qt = migrate.qr_text({"host": "127.0.0.1", "port": 12345,
                          "code6": "123456", "token": "abc"})
    check("10b. qr_text 返回 str 或 None", qt is None or isinstance(qt, str),
          f"qr_text={qt!r}")

    # 11. 私网放行 / 公网拒 BAD_HOST
    priv = (migrate._is_private_host("127.0.0.1")
            and migrate._is_private_host("10.1.2.3")
            and migrate._is_private_host("192.168.1.8")
            and migrate._is_private_host("172.16.5.4")
            and migrate._is_private_host("localhost"))
    pub = (not migrate._is_private_host("8.8.8.8")
           and not migrate._is_private_host("11.0.0.1"))
    check("11. 私网放行 / 公网拒", priv and pub,
          f"priv={priv} pub={pub}")
    bad_host = migrate.send_to("8.8.8.8", 1, "123456", None, timeout_s=2)
    check("11b. 公网地址 → BAD_HOST",
          (not bad_host["ok"]) and bad_host["code"] == "BAD_HOST", f"res={bad_host}")

    # ------------------------------------------------------------ 局域网端到端
    # 12/13/14 用 loopback 真 socket；服务起在后台线程，on_state 回传 code6/port。
    holder: dict = {}

    def _on_state(st: dict) -> None:
        holder.update(st)

    def _start_server(timeout_s: int = 5) -> threading.Thread:
        holder.clear()
        serve_src = tmpdir / "serve.mrprofile"
        migrate.export_bundle(serve_src, "pw123456", cfg=cfg_src)
        t = threading.Thread(
            target=lambda: migrate._serve_once(serve_src, timeout_s=timeout_s,
                                               on_state=_on_state),
            daemon=True)
        t.start()
        for _ in range(80):
            if holder.get("port"):
                break
            time.sleep(0.05)
        return t

    # 12. 配对码错 → BAD_PAIR_CODE
    t = _start_server()
    wrong = migrate.send_to("127.0.0.1", holder["port"], "000000", None,
                            timeout_s=5)
    check("12. 配对码错 → BAD_PAIR_CODE",
          (not wrong["ok"]) and wrong["code"] == "BAD_PAIR_CODE", f"res={wrong}")
    t.join(timeout=6)

    # 13/14. 起新服务：首次拉取成功（14 端到端），二次请求 → TOKEN_USED（13）
    t = _start_server()
    dest = Path(migrate.where_exported()) / "incoming" / "e2e.mrprofile"
    t0 = time.perf_counter()
    ok_pull = migrate.send_to("127.0.0.1", holder["port"], holder["code6"],
                              dest, password="pw123456", timeout_s=5)
    e2e_ms = (time.perf_counter() - t0) * 1000
    check("14. loopback 端到端拉取成功并导入",
          ok_pull["ok"] and ok_pull["code"] == "RECEIVED"
          and ok_pull.get("imported", {}).get("ok") is True,
          f"received={ok_pull.get('received_path')} "
          f"applied={ok_pull.get('imported', {}).get('applied')} "
          f"skipped={ok_pull.get('imported', {}).get('skipped')} "
          f"elapsed={e2e_ms:.1f}ms")

    second = migrate.send_to("127.0.0.1", holder["port"], holder["code6"],
                             None, timeout_s=5)
    check("13. 二次请求 → TOKEN_USED",
          (not second["ok"]) and second["code"] == "TOKEN_USED", f"res={second}")
    t.join(timeout=6)

    bad = [c for c in CASES if not c["ok"]]
    if "--text" in sys.argv:
        print(f"巧手 Mindreach migrate 自检：{sum(1 for c in CASES if c['ok'])}/{len(CASES)} 通过")
        for c in CASES:
            print(f" {'OK ' if c['ok'] else '!! '} {c['name']}  [{c['detail']}]")
    else:
        print(json.dumps({"ok": not bad, "cases": CASES}, ensure_ascii=False))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
