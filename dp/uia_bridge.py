# -*- coding: utf-8 -*-
"""aiuia 桥：薄封装，只负责调子进程、解析一行 JSON、超时与错误码。

不重新实现 UIA；底层命令在 tools\\aiuia\\aiuia.cmd。
失败一律返回 {"ok": false, "error": {"code": ..., "msg": ...}}，不抛异常、不假成功。
"""
from __future__ import annotations

import json
import subprocess
import tempfile
import time
from pathlib import Path

from .util import ROOT, envelope


def _find_bridge() -> Path:
    """定位 aiuia.cmd。

    背景：Qiaoshou 迁到 C:\\Apps\\Qiaoshou 后，"与工程同级"的假设不成立
    ——aiuia 仍留在 D:\\Apps\\aiuia，硬编码 ROOT.parent 会直接 UIA_UNAVAILABLE。
    解析顺序：环境变量 QIAOSHOU_AIUIA → 配置 config.uia.bridge_cmd →
    与工程同级 → 旧位置 D:\\Apps\\aiuia → 已知绝对路径。
    找到第一个存在的；都不在就返回"同级"那个（错误信息里给人看）。
    """
    import os

    cands: list[Path] = []
    env = os.environ.get("QIAOSHOU_AIUIA")  # 历史标识，勿改（改了会断链）：环境变量名
    if env:
        cands.append(Path(env))
    try:
        from .util import load_config
        cfg = load_config() or {}
        p = ((cfg.get("uia") or {}).get("bridge_cmd") or "").strip()
        if p:
            cands.append(Path(p))
    except Exception:
        pass
    cands.append(ROOT.parent / "aiuia" / "aiuia.cmd")
    cands.append(ROOT / "tools" / "aiuia" / "aiuia.cmd")
    cands.append(Path(r"D:\Apps\aiuia\aiuia.cmd"))
    for c in cands:
        if c.exists():
            return c
    return cands[0] if cands else ROOT.parent / "aiuia" / "aiuia.cmd"


AIUIA_CMD = _find_bridge()

_TIMEOUT_MS_NOTE = "subprocess 超时"


def _fail(code: str, msg: str, cmd: str = "uia") -> dict:
    return envelope(cmd, ok=False, code=code, msg=msg)


def _parse(stdout: str) -> dict | None:
    """从 stdout 里找最后一行 JSON 信封；解析不出返回 None。"""
    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    if not lines:
        return None
    for ln in reversed(lines):
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return None


def _run(args: list[str], timeout: float) -> dict:
    """起 cmd /c aiuia.cmd <args>，返回解析结果或失败信封。"""
    if not AIUIA_CMD.exists():
        return _fail("UIA_UNAVAILABLE", f"aiuia.cmd 不存在: {AIUIA_CMD}")
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            ["cmd", "/c", str(AIUIA_CMD), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=str(AIUIA_CMD.parent),
            env=None,
        )
    except subprocess.TimeoutExpired:
        return _fail("TIMEOUT", f"aiuia 调用超过 {timeout}s 未返回")
    except OSError as e:
        return _fail("UIA_UNAVAILABLE", f"无法启动 aiuia.cmd: {e}")

    parsed = _parse(proc.stdout)
    if parsed is None:
        err = (proc.stderr or proc.stdout or "").strip()
        return _fail("BAD_JSON", f"无法解析 aiuia 输出 (exit={proc.returncode}): {err[:300]}")
    parsed.setdefault("ms", round((time.perf_counter() - t0) * 1000, 1))
    return parsed


def uia(cmd_line: str, timeout: float = 25) -> dict:
    """调 aiuia.cmd <cmd_line>，返回解析后的 JSON 信封。

    cmd_line 是命令行字符串，如 "info"、"monitors"、"apps --filter 记事本"。
    """
    args = str(cmd_line).split() if cmd_line else []
    return _run(args, timeout)


def uia_args(args: list[str], timeout: float = 25) -> dict:
    """按参数列表调用 aiuia（不经过 split）。

    uia() 走的是 "命令 参数" 字符串切分，值里带空格会被拆散；act --value、
    带空格的文件名必须走这个入口。
    """
    return _run([str(a) for a in (args or [])], timeout)


def uia_batch(ops: list[dict], timeout: float = 30) -> dict:
    """多条操作塞进一个进程：ops 写成临时 JSON 文件，走 aiuia batch --file。"""
    if not isinstance(ops, list):
        return _fail("BAD_ARGS", "uia_batch 入参必须是 list[dict]", "uia_batch")
    if not AIUIA_CMD.exists():
        return _fail("UIA_UNAVAILABLE", f"aiuia.cmd 不存在: {AIUIA_CMD}", "uia_batch")

    payload = {"ops": ops}
    tmp = Path(tempfile.gettempdir()) / "qiaoshou_uia_ops.json"  # 历史标识，勿改（改了会断链）：临时交换文件名
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return _run(["batch", "--file", str(tmp)], timeout)
    except OSError as e:
        return _fail("UIA_UNAVAILABLE", f"写临时 ops 文件失败: {e}", "uia_batch")
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def probe(hwnd: int, name: str | None = None, aid: str | None = None,
          path: str | None = None, ctype: str | None = None,
          depth: int = 25, timeout: float = 25) -> dict:
    """探针：定位目标元素，返回支持的 UIA 模式与当前状态（只读，不动作）。"""
    args = ["probe", "--hwnd", str(int(hwnd))]
    if path:
        args += ["--path", str(path)]
    if name:
        args += ["--name", str(name)]
    if aid:
        args += ["--aid", str(aid)]
    if ctype:
        args += ["--control-type", str(ctype)]
    return uia_args(args, timeout=timeout)


def focus_info(timeout: float = 10) -> dict:
    """返回当前键盘焦点控件身份（只读，不动作）。"""
    return uia_args(["focusinfo"], timeout=timeout)


def snapshot_nodes(hwnd: int, depth: int = 25, max_nodes: int = 4000,
                   timeout: float = 25) -> tuple[list[dict] | None, dict]:
    """快照控件树节点；返回 (nodes, raw_response)。桥失败时 nodes 为 None。"""
    r = uia_args(["snapshot", "--hwnd", str(int(hwnd)), "--depth", str(depth),
                  "--max", str(max_nodes)], timeout=timeout)
    if not r.get("ok"):
        return None, r
    return (r.get("data") or {}).get("nodes") or [], r


def _rect_of(hit: dict) -> list[int] | None:
    """校验元素包围矩形；缺失/退化（r<=l 或 b<=t）返回 None。"""
    rect = hit.get("rect")
    if not rect:
        return None
    try:
        l, t, r, b = (int(v) for v in rect)
    except (TypeError, ValueError):
        return None
    if r <= l or b <= t:
        return None
    return [l, t, r, b]


def _find_hits(hwnd: int, name: str | None = None, aid: str | None = None,
               ctype: str | None = None, contains: bool = False,
               timeout: float = 25, limit: int = 1) -> tuple[list[dict], dict | None]:
    """单次 UIA find，返回 (hits, fail_envelope)；桥失败时 hits 为 None。"""
    args = ["find", "--hwnd", str(int(hwnd)), "--limit", str(max(1, int(limit)))]
    if name:
        args += ["--name", str(name)]
    if aid:
        args += ["--aid", str(aid)]
    if ctype:
        args += ["--control-type", str(ctype)]
    if contains:
        args += ["--contains"]
    r = _run(args, timeout)
    if not r.get("ok"):
        return None, r
    hits = (r.get("data") or {}).get("hits") or []
    return hits, None


# 新窗口刚激活时 UIA 偶发 ElementFromHandle 不可用（BAD_HWND/0x80040201），
# 属瞬时attach抖动，短退避后重试一次；仍失败再按桥失败透传。
_TRANSIENT_CODES = {"BAD_HWND"}


def _find_with_retry(hwnd: int, name: str | None = None, aid: str | None = None,
                     ctype: str | None = None, contains: bool = False,
                     timeout: float = 25, retries: int = 2,
                     limit: int = 1) -> tuple[list[dict], dict | None]:
    last_fail: dict | None = None
    for attempt in range(retries + 1):
        hits, fail = _find_hits(hwnd, name=name, aid=aid, ctype=ctype,
                                contains=contains, timeout=timeout, limit=limit)
        if fail is None:
            return hits, None
        last_fail = fail
        if (fail.get("error") or {}).get("code") in _TRANSIENT_CODES and attempt < retries:
            time.sleep(0.4)
            continue
        return None, fail
    return None, last_fail


def resolve(hwnd: int, name: str | None = None, aid: str | None = None,
            ctype: str | None = None, contains: bool = False,
            timeout: float = 25, relocate: bool = True,
            limit: int = 1) -> dict:
    """定位单个元素，返回命中元素信息信封。

    定位链：
      1. 按 aid 精确查找；未命中时重新快照重定位一次（元素失效/重绘）；
      2. aid 仍失效则按 name 包含匹配兜底；
      3. 再不行给出明确兜底出口（错误码 + 建议），桥内不做 OCR。

    成功：{"ok": True, "data": {"hit": {...}, "chain": [str]}}
    失败错误码：
      NOT_FOUND        元素在树里不存在（name 也未命中）
      STALE_ELEMENT    aid 已失效：元素被重建/关闭，重定位未命中
      NO_RECT          命中但没有有效包围矩形
      其余             桥失败原样透传（UIA_UNAVAILABLE / TIMEOUT / BAD_JSON / BAD_HWND ...）

    约定：定位不到时绝不返回坐标；调用方拿不到 hit 就不许点击。
    """
    hwnd = int(hwnd)
    aid = (aid or "").strip() or None
    name = (name or "").strip() or None
    if not aid and not name:
        return _fail("BAD_ARGS", "resolve 需要 aid 或 name", "uia.resolve")

    chain: list[str] = []

    if aid:
        hits, fail = _find_with_retry(hwnd, aid=aid, ctype=ctype, timeout=timeout, limit=limit)
        if fail is not None:
            return fail
        hit = hits[0] if hits else None

        # 元素失效/重绘：重新快照重定位一次
        if hit is None and relocate:
            snap = _run(["snapshot", "--hwnd", str(hwnd),
                         "--depth", "8", "--max", "600"], timeout)
            if not snap.get("ok") and (snap.get("error") or {}).get("code") in _TRANSIENT_CODES:
                time.sleep(0.3)
                snap = _run(["snapshot", "--hwnd", str(hwnd),
                             "--depth", "8", "--max", "600"], timeout)
            if not snap.get("ok"):
                return snap
            nodes = (snap.get("data") or {}).get("nodes") or []
            for n in nodes:
                if (n.get("aid") or "") == aid:
                    hit = n
                    chain.append("relocate_snapshot")
                    break

        if hit is None:
            # aid 失效：按 name 包含匹配兜底
            if name:
                hits2, fail2 = _find_with_retry(hwnd, name=name, ctype=ctype, limit=limit,
                                                contains=True, timeout=timeout)
                if fail2 is not None:
                    return fail2
                if hits2:
                    hit = hits2[0]
                    chain.append("fallback_name")
                else:
                    return _fail(
                        "NOT_FOUND",
                        f"aid={aid} 已失效，且按 name「{name}」包含匹配未命中；"
                        "建议重新枚举 elements 取新 aid，或改用更宽的 name",
                        "uia.resolve")
            else:
                return _fail(
                    "STALE_ELEMENT",
                    f"aid={aid} 已失效：元素被重建/关闭，重定位未命中；"
                    "建议重新枚举 elements 取新 aid，或补 name 走兜底",
                    "uia.resolve")

        rect = _rect_of(hit)
        if rect is None:
            return _fail("NO_RECT",
                         f"命中元素「{hit.get('name') or aid}」没有有效包围矩形",
                         "uia.resolve")
        hit["rect"] = rect
        return envelope("uia.resolve", {"hit": hit, "hits": hits[:max(1, limit)],
                                       "n": len(hits), "chain": chain})

    # 仅按 name：先精确，未中再包含兜底
    hits, fail = _find_with_retry(hwnd, name=name, ctype=ctype,
                                  contains=contains, timeout=timeout, limit=limit)
    if fail is not None:
        return fail
    if not hits and not contains:
        hits, fail = _find_with_retry(hwnd, name=name, ctype=ctype,
                                      contains=True, timeout=timeout, limit=limit)
        if fail is not None:
            return fail
        chain.append("fallback_contains")
    if not hits:
        return _fail("NOT_FOUND",
                     f"按 name「{name}」未匹配到 UIA 元素", "uia.resolve")

    hit = hits[0]
    rect = _rect_of(hit)
    if rect is None:
        return _fail("NO_RECT",
                     f"命中元素「{hit.get('name') or name}」没有有效包围矩形",
                     "uia.resolve")
    hit["rect"] = rect
    return envelope("uia.resolve", {"hit": hit, "hits": hits[:max(1, limit)],
                                   "n": len(hits), "chain": chain})


# ---------------------------------------------------------------------------
# 进程内直连 UIA（可选加速 / 覆盖层）
#
# 既有「一次性子进程 aiuia.cmd」路径保持不变。本层用 comtypes 在本进程内直连
# CUIAutomation，补桥不覆盖的部分：LabeledBy / HelpText / AccessKey 等关系属性读取、
# TextPattern 选区替换（中文 / IME 不掉字）、Window / Transform / Scroll 模式。
# 纪律：任一 COM 导入 / 调用失败都返回 None 或失败信封，绝不抛穿；调用方据此降级。
# ---------------------------------------------------------------------------

# UIA 模式 ID（comtypes 生成模块未加载时用常量兜底）
_PATTERN_IDS = {
    "invoke": 10000, "selection": 10001, "value": 10002, "rangevalue": 10003,
    "toggle": 10004, "expandcollapse": 10005, "scroll": 10006,
    "selectionitem": 10007, "window": 10012, "text": 10013,
    "scrollitem": 10014, "transform": 10015,
}
_PROP_IDS = {
    "name": 30005, "aid": 30002, "type": 30004, "help": 30006,
    "access_key": 30007, "focusable": 30008, "enabled": 30010,
    "labeled_by": 30018, "value": 30023, "toggle": 30015,
    "ec_state": 30016, "selected": 30012, "range_value": 30019,
}

_DIRECT: dict[str, object] = {"client": None, "probe": None, "gen": None}


def direct_available() -> bool:
    """离线探测 comtypes 可导入；真正 COM 对象在首次调用时惰性创建。"""
    if _DIRECT["probe"] is None:
        try:
            import comtypes.client  # noqa: F401
            _DIRECT["probe"] = True
        except Exception:  # noqa: BLE001
            _DIRECT["probe"] = False
    return bool(_DIRECT["probe"])


def _gen():
    """惰性加载 comtypes UIA 生成模块；失败返回 None。"""
    if not direct_available():
        return None
    if _DIRECT["gen"] is None:
        try:
            import comtypes.client
            comtypes.client.GetModule("UIAutomationCore.dll")
            from comtypes.gen import UIAutomationClient as UIA  # type: ignore
            _DIRECT["gen"] = UIA
        except Exception:  # noqa: BLE001
            _DIRECT["gen"] = False
    return _DIRECT["gen"] or None


def _client():
    UIA = _gen()
    if UIA is None:
        return None
    if _DIRECT["client"] is None:
        import comtypes.client
        try:
            _DIRECT["client"] = comtypes.client.CreateObject("CUIAutomation.CUIAutomation")
        except Exception:  # noqa: BLE001
            try:
                from comtypes import GUID
                clsid = GUID("{FF48DBA4-60EF-4201-AA87-54103EEF594E}")
                _DIRECT["client"] = comtypes.client.CreateObject(clsid)
            except Exception:  # noqa: BLE001
                _DIRECT["client"] = False  # 缓存失败：下次直接降级，不反复试 COM
    return _DIRECT["client"] or None


def _prop(elm, key: str):
    try:
        v = elm.GetCurrentPropertyValue(_PROP_IDS[key])
        return "" if v is None else v
    except Exception:  # noqa: BLE001
        return None


def _node_plain(elm) -> dict:
    """把 COM 元素摘成纯 dict（关系 / 描述 / 加速键一并带出，供名称计算用）。"""
    rect = None
    try:
        r = elm.CurrentBoundingRectangle
        rect = [int(r.left), int(r.top), int(r.right), int(r.bottom)]
    except Exception:  # noqa: BLE001
        pass
    labeled = _prop(elm, "labeled_by")
    labeled_name = ""
    try:
        if labeled is not None:
            labeled_name = labeled.CurrentName or ""
    except Exception:  # noqa: BLE001
        labeled_name = ""
    return {
        "name": str(_prop(elm, "name") or ""),
        "aid": str(_prop(elm, "aid") or ""),
        "type": str(_prop(elm, "type") or ""),
        "help": str(_prop(elm, "help") or ""),
        "access_key": str(_prop(elm, "access_key") or ""),
        "labeled_by": labeled_name,
        "focusable": _prop(elm, "focusable"),
        "enabled": _prop(elm, "enabled"),
        "rect": rect,
        "_elm": elm,
    }


def _walk(elm, depth: int, out: list[dict], max_nodes: int = 1500) -> None:
    if elm is None or depth <= 0 or len(out) >= max_nodes:
        return
    try:
        out.append(_node_plain(elm))
        children = elm.FindAll(1, 0xFFFFFFFF)  # TreeScope_Children, RawView
        for i in range(children.Length):
            _walk(children.GetElement(i), depth - 1, out, max_nodes)
    except Exception:  # noqa: BLE001
        return


def direct_resolve(hwnd: int, aid: str | None = None, name: str | None = None,
                   ctype: str | None = None, depth: int = 25) -> dict | None:
    """进程内按 aid / name / ctype 定位；命中返回 {node, elm}，未命中/失败 None。"""
    cli = _client()
    if cli is None:
        return None
    try:
        root = cli.ElementFromHandle(__import__("comtypes").wintypes.HWND(int(hwnd)))
        nodes: list[dict] = []
        _walk(root, depth, nodes)
        for n in nodes:
            if aid and n["aid"] != aid:
                continue
            if name and name.lower() not in n["name"].lower():
                continue
            if ctype and n["type"].lower() != ctype.lower():
                continue
            return {"node": n, "elm": n["_elm"]}
    except Exception:  # noqa: BLE001
        return None
    return None


def _pattern(elm, key: str):
    try:
        return elm.GetCurrentPattern(_PATTERN_IDS[key])
    except Exception:  # noqa: BLE001
        return None


def direct_probe(hwnd: int, hit: dict, depth: int = 25) -> dict | None:
    """进程内探针：返回 {patterns, state, node}；不可用返回 None。

    state 带 Value / ToggleState / IsSelected / ExpandCollapseState / RangeValue /
    WindowVisualState 等可读位；关系属性进 node。
    """
    res = direct_resolve(hwnd, aid=hit.get("aid"), name=hit.get("name"),
                         ctype=hit.get("type"), depth=depth)
    if res is None:
        return None
    elm = res["elm"]
    node = {k: v for k, v in res["node"].items() if k != "_elm"}
    pats: dict[str, bool] = {}
    state: dict[str, object] = {}
    UIA = _gen()
    for key, pid in _PATTERN_IDS.items():
        p = _pattern(elm, key)
        pats[key] = p is not None
        if p is None:
            continue
        try:
            if key == "value":
                vp = UIA.IUIAutomationValuePattern(p)
                state["value"] = vp.CurrentValue
            elif key == "toggle":
                tp = UIA.IUIAutomationTogglePattern(p)
                state["toggleState"] = int(tp.CurrentToggleState)
            elif key == "selectionitem":
                sp = UIA.IUIAutomationSelectionItemPattern(p)
                state["isSelected"] = bool(sp.CurrentIsSelected)
            elif key == "expandcollapse":
                ec = UIA.IUIAutomationExpandCollapsePattern(p)
                state["expandCollapseState"] = int(ec.CurrentExpandCollapseState)
            elif key == "rangevalue":
                rv = UIA.IUIAutomationRangeValuePattern(p)
                state["rangeValue"] = float(rv.CurrentValue)
            elif key == "window":
                wp = UIA.IUIAutomationWindowPattern(p)
                state["windowVisualState"] = int(wp.CurrentWindowVisualState)
        except Exception:  # noqa: BLE001
            continue
    return {"patterns": pats, "state": state, "node": node}


def direct_text_replace(hwnd: int, hit: dict, text: str) -> dict:
    """TextPattern 选区整段替换优先；失败退 ValuePattern.SetValue。

    返回 {ok, method, value, error}。中文 / IME 场景下不逐字敲，避免掉字。
    """
    res = direct_resolve(hwnd, aid=hit.get("aid"), name=hit.get("name"),
                         ctype=hit.get("type"))
    if res is None:
        return {"ok": False, "method": "unavailable", "value": None,
                "error": "DIRECT_UIA_UNAVAILABLE"}
    elm = res["elm"]
    UIA = _gen()
    try:
        tp = _pattern(elm, "text")
        if tp is not None:
            tpi = UIA.IUIAutomationTextPattern(tp)
            rng = tpi.DocumentRange()
            rng.SetValue(str(text))
            return {"ok": True, "method": "text_range_replace",
                    "value": str(text), "error": None}
    except Exception as e:  # noqa: BLE001
        text_err = f"{type(e).__name__}: {e}"
    try:
        vp = _pattern(elm, "value")
        if vp is not None:
            vpi = UIA.IUIAutomationValuePattern(vp)
            vpi.SetValue(str(text))
            return {"ok": True, "method": "value_set",
                    "value": str(text), "error": None}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "method": "value_set", "value": None,
                "error": f"DIRECT_UIA_FAIL: {type(e).__name__}: {e}"}
    return {"ok": False, "method": "none", "value": None,
            "error": "NO_PATTERN: text/value 均不可用"}


def direct_window_op(hwnd: int, hit: dict, op: str) -> dict:
    """WindowPattern 操作：close / minimize / maximize / restore。"""
    res = direct_resolve(hwnd, aid=hit.get("aid"), name=hit.get("name"),
                         ctype=hit.get("type"))
    if res is None:
        return {"ok": False, "error": "DIRECT_UIA_UNAVAILABLE"}
    elm = res["elm"]
    UIA = _gen()
    wp = _pattern(elm, "window")
    if wp is None:
        return {"ok": False, "error": "NO_PATTERN: WindowPattern 不支持"}
    try:
        wpi = UIA.IUIAutomationWindowPattern(wp)
        if op == "window-close":
            wpi.Close()
        elif op == "window-min":
            wpi.SetWindowVisualState(1)  # WindowVisualState_Minimized
        elif op == "window-max":
            wpi.SetWindowVisualState(2)  # Maximized
        elif op == "window-restore":
            wpi.SetWindowVisualState(0)  # Normal
        else:
            return {"ok": False, "error": "BAD_OP"}
        return {"ok": True, "error": None}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"DIRECT_UIA_FAIL: {type(e).__name__}: {e}"}


def direct_status() -> dict:
    return {"available": direct_available(),
            "module": "comtypes" if direct_available() else "unavailable"}

