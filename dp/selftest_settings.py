# -*- coding: utf-8 -*-
"""设置页离线自测（无头、不联网、不写现役 config）。

覆盖：
  1) NAV 段数 11，migrate 位于 a11y 之后、vault 之前；
  2) ``vault.set_allow_unattended`` 临时配置开/关往返，回读一致；
  3) ``safety.Gate`` 拒绝时保持关闭（演练域 confirm_auto=deny）；
  4) ``hit_stats / teach_list`` 空库形态渲染不抛；
  5) 有数据形态渲染不抛，树行计数与样本提示正确；
  6) 界面源码不含自写配置调用（json.dump( / save_config / persist()）；
  7) ``_cache/ui_keys_final.json`` pairs 数与源码 ``i18n_t(`` 调用次数一致；
  8) 缺 ``dp.migrate`` 时「账号与迁移」卡片降级不崩；
  9) 注入桩模块后整卡构建不抛，导出/导入/发送/接收/详情按钮齐备；
 10) 导出/导入先走 ``safety.Gate.confirm``，deny 通道被拦、不落配置。
"""
from __future__ import annotations

import ast
import importlib
import json
import os
import re
import sys
import tempfile
import types
from pathlib import Path

from . import kb, safety, vault, settings_ui
from .settings_ui import NAV, SettingsApp
from .util import ROOT

_CASES: list[tuple[str, callable]] = []


def case(name: str):
    def deco(fn):
        _CASES.append((name, fn))
        return fn
    return deco


# ---------------------------------------------------------------- NAV
@case("NAV 段数 12，wizard 在 records 之后、profiles 之前，about 收尾")
def _t_nav() -> None:
    keys = [k for k, _ in NAV]
    assert len(keys) == 12, keys
    assert keys.index("records") + 1 == keys.index("wizard"), keys
    assert keys.index("wizard") + 1 == keys.index("profiles"), keys
    assert keys.index("a11y") + 1 == keys.index("migrate"), keys
    assert keys.index("migrate") + 1 == keys.index("vault"), keys
    assert keys.index("learn") == keys.index("vault") + 1
    assert keys.index("about") == len(keys) - 1
    for must in ("migrate", "vault", "learn", "wizard"):
        assert must in keys, keys


# ---------------------------------------------------------------- 开关往返
def _tmp_config() -> Path:
    fd, p = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    Path(p).write_text("{}", encoding="utf-8")
    return Path(p)


@case("allow_unattended 临时配置开/关往返，回读一致")
def _t_switch_roundtrip() -> None:
    p = _tmp_config()
    try:
        r1 = vault.set_allow_unattended(True, path=str(p))
        assert r1.get("ok"), r1
        from .util import load_config
        assert bool((load_config(p).get("vault") or {}).get("allow_unattended")) is True

        r2 = vault.set_allow_unattended(False, path=str(p))
        assert r2.get("ok"), r2
        assert bool((load_config(p).get("vault") or {}).get("allow_unattended")) is False
    finally:
        try:
            p.unlink()
        except OSError:
            pass


@case("Gate 拒绝（演练 deny）时保持关闭")
def _t_gate_deny() -> None:
    from .util import load_config
    cfg = load_config()
    gate = safety.Gate(cfg, confirm_auto="deny")
    try:
        approved = gate.confirm({"verb": "vault.fill", "note": "允许无人值守填充"})
    finally:
        gate.close()
    assert approved is False, "deny 通道必须判拒绝"


# ---------------------------------------------------------------- 渲染
def _make_app() -> SettingsApp:
    app = SettingsApp(shot_path=None)
    app.root.withdraw()
    app.root.update_idletasks()
    return app


@case("命中率/待教：空库形态渲染不抛")
def _t_learn_empty() -> None:
    app = _make_app()
    try:
        app.on_learn_refresh()
        assert app.l_tree.get_children() == ()
        assert "暂无待教说法" in app.l_empty.winfo_children()[1].cget("text")
    finally:
        app.root.destroy()


@case("命中率/待教：有数据形态渲染不抛，行计数与样本提示正确")
def _t_learn_populated() -> None:
    app = _make_app()
    try:
        orig_stats, orig_teach = kb.hit_stats, kb.teach_list
        kb.hit_stats = lambda days=7: {
            "total": 24, "rule_hits": 10, "kb_hits": 6, "t0": 10, "t1": 6,
            "model_t3": 8, "rule_rate": 10 / 24, "kb_rate": 6 / 24,
            "model_share": 8 / 24,
        }
        kb.teach_list = lambda limit=5: {
            "count": 3, "promoted": 1, "pending": 3,
            "top": [
                {"entry_id": "e1", "text": "把抖音打开", "count": 5,
                 "status": "pending", "ts": "2026-12-22"},
                {"entry_id": "e2", "text": "微信发一下", "count": 3,
                 "status": "pending", "ts": "2026-12-22"},
                {"entry_id": "e3", "text": "Word 存个档", "count": 2,
                 "status": "pending", "ts": "2026-12-22"},
            ],
        }
        try:
            app.on_learn_refresh()
            rows = app.l_tree.get_children()
            assert len(rows) == 3, rows
            assert "41.7%" in app.l_rule.cget("text"), app.l_rule.cget("text")
            assert "25.0%" in app.l_kb.cget("text"), app.l_kb.cget("text")
            assert "33.3%" in app.l_model.cget("text"), app.l_model.cget("text")
            assert app.l_sample.cget("text") == "", "样本 ≥10 不应提示太少"
        finally:
            kb.hit_stats, kb.teach_list = orig_stats, orig_teach
    finally:
        app.root.destroy()


# ---------------------------------------------------------------- 源码红线
@case("界面源码不含自写配置调用")
def _t_no_self_write() -> None:
    here = Path(__file__).resolve().parent / "settings_ui.py"
    src = here.read_text(encoding="utf-8")
    for bad in ("json.dump(", "save_config", "persist("):
        assert bad not in src, f"界面出现自写配置调用: {bad}"
    # 新段落盘只允许走 vault.set_allow_unattended
    assert "vault.set_allow_unattended" in src


# ---------------------------------------------------------------- i18n 对照表
@case("ui_keys_final.json pairs 数与源码 i18n_t( 调用次数一致")
def _t_keys_json_consistency() -> None:
    here = Path(__file__).resolve().parent / "settings_ui.py"
    src = here.read_text(encoding="utf-8")
    keys = json.loads((ROOT / "_cache" / "ui_keys_final.json").read_text(encoding="utf-8"))
    pairs = keys["pairs"]
    calls = re.findall(r"i18n_t\(", src)
    assert len(pairs) == len(calls), f"pairs={len(pairs)} calls={len(calls)}"
    assert keys["counts"]["settings_ui"] + keys["counts"]["vault"] == len(pairs)
    # AST 取源码所有 i18n_t("字面量") 的中文 key，与对照表逐条对齐（兼容 \n / \\ 转义）。
    tree = ast.parse(src)
    src_zh = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "i18n_t":
            if (node.args and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                src_zh.append(node.args[0].value)
    assert sorted(src_zh) == sorted(p["zh"] for p in pairs), \
        "对照表条目与源码落地 key 不一致"
    for p in pairs:
        assert p["en"].strip(), f"缺英文译文: {p['zh']!r}"


# ---------------------------------------------------------------- 迁移降级/桩
def _walk_texts(widget, acc: set) -> None:
    try:
        txt = widget.cget("text")
        if isinstance(txt, str) and txt:
            acc.add(txt)
    except Exception:
        pass
    for c in widget.winfo_children():
        _walk_texts(c, acc)


@case("缺 dp.migrate 时迁移卡片降级提示、不崩、无操作按钮")
def _t_migrate_degraded() -> None:
    # None 占位 + 摘掉包属性，让 `from . import migrate` 抛 ImportError，模拟模块尚未落盘。
    import dp as _dp
    sys.modules["dp.migrate"] = None
    if hasattr(_dp, "migrate"):
        del _dp.migrate
    importlib.reload(settings_ui)
    assert settings_ui._migrate is None
    app = _make_app()
    try:
        texts: set[str] = set()
        _walk_texts(app.frames["migrate"], texts)
        assert any("迁移模块未就绪" in t for t in texts), texts
        for must in ("导出配置包", "开始发送", "接收", "了解详情"):
            assert not any(must in t for t in texts), f"降级态不应有按钮: {must}"
    finally:
        app.root.destroy()
        sys.modules.pop("dp.migrate", None)
        importlib.reload(settings_ui)


@case("注入桩 migrate 后整卡构建不抛，五类动作按钮齐备")
def _t_migrate_stub_card() -> None:
    stub = types.ModuleType("dp.migrate")
    stub.export_bundle = lambda out_path, password, **k: {"ok": True, "path": out_path}
    stub.import_bundle = lambda path, password, *, mode="overwrite", **k: {"applied": 3, "skipped": 1}

    def fake_serve(*, timeout_s=60, on_state=None):
        if on_state:
            on_state({"phase": "waiting", "code6": "123456",
                      "port": 47851, "token": "tok"})
        return {"ok": True, "code6": "123456", "port": 47851}

    stub.serve_once = fake_serve
    stub.qr_available = lambda: False
    stub.qr_text = lambda obj: None
    stub.send_to = lambda host, port, code6, bundle_path, *, password=None, **k: {
        "ok": True, "received_path": "bundle.mrprofile"}
    sys.modules["dp.migrate"] = stub
    import dp as _dp
    _dp.migrate = stub
    try:
        importlib.reload(settings_ui)
        app = _make_app()
        try:
            texts: set[str] = set()
            _walk_texts(app.frames["migrate"], texts)
            for must in ("导出配置包", "导入", "开始发送", "接收", "了解详情"):
                assert any(must in t for t in texts), f"缺按钮: {must}; 现有: {sorted(texts)}"
            # 直接在主线程触发一次发送态回调，六位码大字渲染不抛
            app._mig_on_send_state({"phase": "waiting", "code6": "123456",
                                    "port": 47851, "token": "tok"})
            app.root.update()
            assert app.mig_code_lbl.cget("text") == "123456"
            if app._mig_send_timer is not None:
                app.root.after_cancel(app._mig_send_timer)
        finally:
            app.root.destroy()
    finally:
        sys.modules.pop("dp.migrate", None)
        importlib.reload(settings_ui)


@case("导出/导入经 Gate 确认，deny 通道被拦且不触达迁移模块")
def _t_migrate_gate_deny() -> None:
    stub = types.ModuleType("dp.migrate")
    called = {"export": 0, "import": 0}

    def fake_export(out_path, password, **k):
        called["export"] += 1
        return {"ok": True}

    def fake_import(path, password, *, mode="overwrite", **k):
        called["import"] += 1
        return {"applied": 0, "skipped": 0}

    stub.export_bundle = fake_export
    stub.import_bundle = fake_import
    stub.serve_once = lambda on_state=None: None
    stub.qr_available = lambda: False
    stub.qr_text = lambda: None
    stub.send_to = lambda *a, **k: {"ok": False, "code": "UNREACHABLE"}
    sys.modules["dp.migrate"] = stub
    import dp as _dp
    _dp.migrate = stub
    try:
        importlib.reload(settings_ui)
        app = _make_app()
        try:
            # 演练 deny：门被拒，不应触达迁移模块
            app._mig_gate = lambda verb, note: False
            app.on_migrate_export()
            assert "导出被取消" in app.mig_export_status.cget("text")
            app.mig_import_path.set("bundle.mrprofile")
            app.on_migrate_import()
            assert "导入被取消" in app.mig_import_status.cget("text")
            assert app.mig_import_pw.get() == "", "口令用完必须清空"
            assert called == {"export": 0, "import": 0}, "deny 不得触达迁移模块"
        finally:
            app.root.destroy()
    finally:
        sys.modules.pop("dp.migrate", None)
        importlib.reload(settings_ui)


# ---------------------------------------------------------------- 剧本编辑向导
def _tmp_routines_dir() -> Path:
    return Path(tempfile.mkdtemp(prefix="wiz_routines_"))


@case("向导：裸坐标步骤被拒（click/drag 纯坐标），语义步骤可行")
def _t_wizard_bare_coords() -> None:
    from . import routine_wizard as w
    plan = w.plan_dry_run(["click 100,200", "drag 1,2,3,4",
                            "uia invoke name=确定"])
    assert plan["ok"] is False
    by = {s["index"]: s for s in plan["steps"]}
    assert by[1]["feasible"] is False and "裸坐标" in by[1]["reason"]
    assert by[2]["feasible"] is False and "裸坐标" in by[2]["reason"]
    assert by[3]["feasible"] is True, by[3]


@case("向导：语义步骤可保存，写回留 .bak_wizard 且回读一致")
def _t_wizard_save_roundtrip() -> None:
    from . import routine_wizard as w
    d = _tmp_routines_dir()
    rid = "wiz-selftest"
    (d / f"{rid}.json").write_text(json.dumps({
        "id": rid, "title": "自测", "steps": [
            {"op": "click", "name": "保存(S)", "contains": True},
            {"op": "key", "keys": "CTRL+S"}],
    }, ensure_ascii=False), encoding="utf-8")

    loaded = w.load_routine(rid, routines_dir=d)
    loaded["entries"].append({"kind": "line",
                             "line": 'uia set_text name="记事本" value=demoline',
                             "step": None, "orig_index": None})
    res = w.save_routine(rid, loaded["entries"], routines_dir=d)
    assert res["ok"] is True, res
    assert res["written"] is True
    assert res["readback_consistent"] is True
    bak = d / f"{rid}.json.bak_wizard"
    assert bak.exists(), "备份文件未留下"

    chk = json.loads((d / f"{rid}.json").read_text(encoding="utf-8-sig"))
    assert chk["steps"][0]["op"] == "click"          # 原结构化步骤保留
    assert chk["steps"][1] == {"op": "key", "keys": "CTRL+S"}
    assert chk["steps"][-1] == {"op": "type", "name": "记事本",
                                "contains": True, "text": "demoline"}
    # 回读校验：再存一次结果一致
    res2 = w.save_routine(rid, loaded["entries"], routines_dir=d)
    assert res2["ok"] is True and res2["readback_consistent"] is True


@case("向导：dry-run 不可行步骤给出明确原因，且不写盘、不改原文件")
def _t_wizard_no_write_on_bad() -> None:
    from . import routine_wizard as w
    d = _tmp_routines_dir()
    rid = "wiz-bad"
    (d / f"{rid}.json").write_text(json.dumps({
        "id": rid, "title": "坏", "steps": []}, ensure_ascii=False), encoding="utf-8")

    loaded = w.load_routine(rid, routines_dir=d)
    loaded["entries"].append({"kind": "line", "line": "click 100,200",
                              "step": None, "orig_index": None})
    res = w.save_routine(rid, loaded["entries"], routines_dir=d)
    assert res["ok"] is False
    assert res["written"] is False
    assert "裸坐标" in res["reason"]
    assert not (d / f"{rid}.json.bak_wizard").exists(), "不可行时不应留备份"
    raw = json.loads((d / f"{rid}.json").read_text(encoding="utf-8-sig"))
    assert raw["steps"] == []


@case("向导：设置页离屏构造不抛，列表载入真剧本只读不写")
def _t_wizard_ui_build() -> None:
    app = _make_app()
    try:
        app.show("wizard")
        app.root.update_idletasks()
        rows = app.wiz_tree.get_children()
        assert len(rows) >= 1, "剧本列表应为非空"
        app.wiz_tree.selection_set(rows[0])
        app._wiz_on_select()
        app.root.update_idletasks()
        assert app.wiz_selected_id == rows[0]
    finally:
        app.root.destroy()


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
    print(f"\n设置页自测：{r['total'] - r['failed']}/{r['total']} 通过")
    raise SystemExit(0 if r["ok"] else 1)
