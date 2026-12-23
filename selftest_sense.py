# -*- coding: utf-8 -*-
"""P1 统一元素树自检（合约 §1.5，≥6 例；离线、可重复、不依赖真实窗口）。

用法：
    & 'D:\\Apps\\Qiaoshou\\.venv\\Scripts\\python.exe' -X utf8 selftest_sense.py --text
    & 'D:\\Apps\\Qiaoshou\\.venv\\Scripts\\python.exe' -X utf8 selftest_sense.py

离线口径：stub provider 提供合成窗口；真实机只做只读 providers() 探测，
写操作全部落在 tempfile 沙箱（审计日志也走临时文件，不污染 logs/sense.jsonl）。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dp.sense import SenseLayer, refs  # noqa: E402
from dp.sense.schema import ELEMENT_KEYS  # noqa: E402


# ---------------------------------------------------------------- 合成素材
def make_nodes() -> list[dict]:
    return [
        {"name": "测试记事本", "type": "窗口", "aid": "Notepad",
         "class": "Notepad", "rect": [100, 100, 900, 600],
         "enabled": True, "offscreen": False, "path": "0",
         "actions": ["activate"]},
        {"name": "文件(F)", "type": "菜单项", "aid": "mi_file",
         "class": "MenuItem", "rect": [110, 100, 180, 128],
         "enabled": True, "offscreen": False, "path": "0.0"},
        {"name": "正文", "type": "编辑框", "aid": "edit1",
         "class": "RICHEDIT", "rect": [100, 128, 900, 600],
         "enabled": True, "offscreen": False, "path": "0.1"},
        {"name": "确定", "type": "按钮", "aid": "btn_ok_1",
         "class": "Button", "rect": [300, 560, 380, 590],
         "enabled": True, "offscreen": False, "path": "0.2"},
        {"name": "确定", "type": "按钮", "aid": "btn_ok_2",
         "class": "Button", "rect": [400, 560, 480, 590],
         "enabled": True, "offscreen": False, "path": "0.3"},
    ]


def _layer(tmp_audit: Path) -> SenseLayer:
    return SenseLayer({"provider": "stub", "audit_log": str(tmp_audit)})


def _audit_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if ln:
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                pass
    return out


def main() -> int:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, bool(cond), detail))

    tmpdir = Path(tempfile.mkdtemp(prefix="dp_sense_"))
    audit = tmpdir / "sense.jsonl"

    # ---- 1. stub 两次快照：eid 一致、count 一致、generation 递增 ----
    layer = _layer(audit)
    stub = layer.use_stub()
    hwnd = stub.register("测试记事本", make_nodes())
    s1 = layer.snapshot(hwnd)
    t1 = s1["data"]["tree"]
    s2 = layer.snapshot(hwnd)
    t2 = s2["data"]["tree"]

    def _eids(tree: dict) -> set[str]:
        out: set[str] = set()

        def walk(node: dict):
            if not node:
                return
            out.add(node["eid"])
            for c in node.get("children") or []:
                walk(c)

        walk(tree["root"])
        return out

    e1, e2 = _eids(t1), _eids(t2)
    check("1. 两次快照 eid 集合一致", e1 == e2, f"n1={len(e1)} n2={len(e2)}")
    check("1b. 两次快照 count 一致", t1["count"] == t2["count"] == 5,
          f"count={t1['count']}/{t2['count']}")
    check("1c. generation 递增", t1["generation"] == 1 and t2["generation"] == 2,
          f"gen={t1['generation']}->{t2['generation']}")

    # ---- 2. check 四态：valid / moved / stale / gone ----
    tree1, _ = layer._snapshot(hwnd)
    target = tree1.find(aid="edit1")[0]
    ref = refs.from_element(target, tree1)

    cv = layer.check(ref)
    check("2a. 原样复查 → valid", cv["data"]["state"] == "valid",
          f"state={cv['data']['state']} detail={cv['data']['detail']}")

    # moved：矩形整体右移 60px（>8px 容忍度），身份不变
    for n in stub.windows[hwnd]["nodes"]:
        if n["path"] == "0.1":
            n["rect"] = [160, 128, 960, 600]
    cm = layer.check(ref)
    check("2b. 平移 >8px → moved", cm["data"]["state"] == "moved",
          f"state={cm['data']['state']} detail={cm['data']['detail']}")

    # stale：同路径换成另一个控件（aid/name/type 全变），窗口还在
    for n in stub.windows[hwnd]["nodes"]:
        if n["path"] == "0.1":
            n.update({"name": "替换按钮", "type": "按钮", "aid": "btn_new",
                      "class": "Button", "rect": [100, 128, 900, 600]})
    cs = layer.check(ref)
    check("2c. 控件重建/换页 → stale", cs["data"]["state"] == "stale",
          f"state={cs['data']['state']} detail={cs['data']['detail']}")

    # gone：关窗
    stub.close(hwnd)
    cg = layer.check(ref)
    check("2d. 关窗 → gone", cg["data"]["state"] == "gone",
          f"state={cg['data']['state']} detail={cg['data']['detail']}")

    # ---- 3. 降级链：uia 失败 → 兜底档成功（degraded + degrade 审计）；全失败 → P1_UNAVAILABLE ----
    audit2 = tmpdir / "sense2.jsonl"
    layer2 = SenseLayer({"chain": ["uia", "stub"], "audit_log": str(audit2)})
    stub2 = layer2._providers["stub"]
    hwnd2 = stub2.register("降级测试", make_nodes())

    # 把 uia provider 打成必败（模拟 aiuia 缺失/超时/非零退出），不碰真实子进程
    def _uia_fail(_target, _depth, _max):
        return {"ok": False, "provider": "uia", "hwnd": 0, "pid": 0, "title": "",
                "nodes": [], "degraded": False, "partial": False,
                "error": {"code": "UIA_UNAVAILABLE", "msg": "模拟：aiuia.cmd 不可用"},
                "ms": 0.0}

    layer2._providers["uia"].snapshot = _uia_fail  # type: ignore[method-assign]
    ds = layer2.snapshot(hwnd2)
    dtree = ds["data"]["tree"]
    degrade_recs = [r for r in _audit_records(audit2) if r.get("ev") == "degrade"]
    check("3a. uia 失败后落兜底档", ds["ok"] and dtree["provider"] == "stub",
          f"provider={dtree['provider']} degraded={dtree['degraded']}")
    check("3b. 降级标记 degraded=true", dtree["degraded"] is True)
    check("3c. 审计留下 degrade 事件",
          any(r.get("from") == "uia" and r.get("to") == "stub" for r in degrade_recs),
          f"degrade={json.dumps(degrade_recs, ensure_ascii=False)[:160]}")

    # 全失败：两档都必败 → P1_UNAVAILABLE 信封，不抛异常、不假成功
    audit3 = tmpdir / "sense3.jsonl"
    layer3 = SenseLayer({"chain": ["uia", "win32"], "audit_log": str(audit3)})
    layer3._providers["uia"].snapshot = _uia_fail  # type: ignore[method-assign]

    def _win32_fail(_target, _depth, _max):
        return {"ok": False, "provider": "win32", "hwnd": 0, "pid": 0, "title": "",
                "nodes": [], "degraded": False, "partial": False,
                "error": {"code": "NOT_FOUND", "msg": "模拟：win32 也拿不到窗口"},
                "ms": 0.0}

    layer3._providers["win32"].snapshot = _win32_fail  # type: ignore[method-assign]
    allfail = layer3.snapshot(999999)
    check("3d. 全部 P1 失败 → P1_UNAVAILABLE 错误信封",
          (not allfail["ok"]) and allfail["error"]["code"] == "P1_UNAVAILABLE",
          f"code={allfail.get('error', {}).get('code')} attempts="
          f"{len((allfail.get('data') or {}).get('attempts') or [])}")

    # ---- 4. find：命中 + limit 截断 ----
    layer4 = _layer(tmpdir / "sense4.jsonl")
    stub4 = layer4.use_stub()
    hwnd4 = stub4.register("查找测试", make_nodes())
    tree4, _ = layer4._snapshot(hwnd4)
    hit_name = tree4.find(name="文件(F)")
    hit_aid = tree4.find(aid="edit1")
    two = tree4.find(name="确定", limit=10)
    one = tree4.find(name="确定", limit=1)
    check("4a. 按 name 命中", len(hit_name) == 1 and hit_name[0].aid == "mi_file",
          f"hits={[h.name for h in hit_name]}")
    check("4b. 按 aid 命中", len(hit_aid) == 1 and hit_aid[0].name == "正文",
          f"hits={[h.name for h in hit_aid]}")
    check("4c. limit 截断", len(two) == 2 and len(one) == 1,
          f"all={len(two)} limit1={len(one)}")

    # ---- 5. to_dict schema 必备字段齐全、无 None 污染 ----
    schema_keys = {"schema", "provider", "hwnd", "pid", "title", "generation",
                   "tree_id", "count", "degraded", "partial", "root"}
    td = tree4.to_dict()
    missing = schema_keys - set(td.keys())

    none_leak: list[str] = []

    def _walk(node: dict, path: str) -> None:
        for k, v in node.items():
            if v is None:
                none_leak.append(f"{path}.{k}")
            if k == "children" and isinstance(v, list):
                for i, c in enumerate(v):
                    _walk(c, f"{path}[{i}]")

    _walk(td["root"], "root")
    el_keys_ok = set(ELEMENT_KEYS) <= set(td["root"].keys())
    check("5a. 顶层必备字段齐全", not missing, f"missing={sorted(missing)}")
    check("5b. 元素字段齐全", el_keys_ok, f"keys={sorted(td['root'].keys())}")
    check("5c. 无 None 污染", not none_leak, f"none_leak={none_leak[:5]}")

    # ---- 6. 真机只读探测：providers() 不抛异常，给出 uia/win32 两条结论 ----
    try:
        real = SenseLayer().providers()
        names = [p["name"] for p in real["data"]["providers"]]
        check("6. 真机 providers() 不抛异常且含 uia/win32",
              real["ok"] and "uia" in names and "win32" in names,
              f"providers={[(p['name'], p['available']) for p in real['data']['providers']]}")
    except Exception as e:  # 真机探测异常也记为失败，不外抛给调用方
        check("6. 真机 providers() 不抛异常且含 uia/win32", False,
              f"异常: {type(e).__name__}: {e}")

    # ---- 汇总 ----
    ok = all(r[1] for r in results)
    if "--text" in sys.argv:
        print(f"巧手 Mindreach sense selftest：{sum(1 for r in results if r[1])}/"
              f"{len(results)} 通过")
        for name, good, detail in results:
            print(f" {'OK ' if good else '!! '} {name}" + (f"  [{detail}]" if detail else ""))
    else:
        print(json.dumps({"ok": ok,
                          "cases": [{"name": n, "ok": g, "detail": d}
                                    for n, g, d in results]},
                         ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
