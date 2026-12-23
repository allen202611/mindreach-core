# -*- coding: utf-8 -*-
"""界面结构指纹与 diff（第 4 条线：录制→抬升→回放）。

对外契约（线2「无人值守可靠性」会复用本模块，模块名 / 函数名不要改）：
  * fingerprint(hwnd) -> str
  * snapshot_nodes(hwnd, depth=30) -> list[dict]
  * diff(a, b) -> {"appeared": [...], "disappeared": [...], "text_changed": [...]}
  * wait_change(hwnd, since, timeout_s) -> dict

设计口径：
  * 指纹只取「身份 + 文字」（aid / type / class / name），不把 rect、enabled、
    offscreen 算进去——悬停、按下态、懒布局都会抖动，算进去会把"没反应"误判成"变了"
    （与 dp/act.py 的摘要口径一致）。
  * 定位与 UIA 查询一律调用 dp/uia_bridge，本模块不重写 UIA。
    待线1 的新 API（resolve_multi / pattern 覆盖 / 回读校验）落地后，
    snapshot_nodes 内部切换到新入口；对外四个函数签名保持不变。
"""
from __future__ import annotations

import hashlib
import time
from typing import Any

from . import uia_bridge

_NODE_KEY_FIELDS = ("aid", "type", "class", "name")


def snapshot_nodes(hwnd: int, depth: int = 30) -> list[dict]:
    """快照控件树；桥失败 / 无节点时返回空列表（不抛异常）。"""
    try:
        nodes, _raw = uia_bridge.snapshot_nodes(int(hwnd), depth=int(depth))
    except Exception:
        return []
    return [dict(n) for n in (nodes or [])]


def _identity_key(n: dict[str, Any]) -> str:
    """节点稳定身份键：优先 automationId；缺失时用 类型+类名+名字 兜底。"""
    aid = str(n.get("aid") or "").strip()
    if aid:
        return f"aid:{aid}"
    return "t:{}|c:{}|n:{}".format(
        str(n.get("type") or "").strip(),
        str(n.get("class") or "").strip(),
        str(n.get("name") or "").strip(),
    )


def digest(nodes: list[dict]) -> str:
    """节点列表 → 12 位摘要（fingerprint 的纯函数版，离线 / 单测可直接用）。"""
    parts = sorted(
        f"{_identity_key(n)}={(n.get('name') or '').strip()}" for n in (nodes or [])
    )
    if not parts:
        return ""
    return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()[:12]


def fingerprint(hwnd: int, depth: int = 30) -> str:
    """窗口当前控件树 → 结构指纹摘要。拿不到窗口时返回空串。"""
    return digest(snapshot_nodes(hwnd, depth=depth))


def _public(n: dict[str, Any]) -> dict[str, Any]:
    """diff 结果里只带审计需要的身份字段，不带整棵树。"""
    return {k: n.get(k) for k in ("name", "aid", "type", "class", "path", "rect")}


def _as_nodes(arg: Any) -> list[dict]:
    """diff 入参兼容：节点列表直接用；指纹串 / 其它类型按空帧处理。

    说明：diff 需要逐节点比对名字，只有指纹串时只能判"变没变"，给不出
    appeared/disappeared 明细；调用方应传节点列表。
    """
    return arg if isinstance(arg, list) else []


def diff(a: Any, b: Any) -> dict[str, list[dict]]:
    """两帧控件树比对。

    a / b 均可传节点列表（推荐）或指纹串。返回：
      appeared      b 有而 a 没有的节点（新出现的控件）
      disappeared   a 有而 b 没有的节点（消失的控件，如弹窗关闭）
      text_changed  两边都有但名字 / 文字变了的节点
    """
    na, nb = _as_nodes(a), _as_nodes(b)
    ma = {_identity_key(n): n for n in na}
    mb = {_identity_key(n): n for n in nb}
    ka, kb = set(ma), set(mb)

    appeared = [_public(mb[k]) for k in sorted(kb - ka)]
    disappeared = [_public(ma[k]) for k in sorted(ka - kb)]
    text_changed = []
    for k in sorted(ka & kb):
        before = str(ma[k].get("name") or "").strip()
        after = str(mb[k].get("name") or "").strip()
        if before != after:
            text_changed.append({"key": k, "before": before, "after": after})
    return {"appeared": appeared, "disappeared": disappeared,
            "text_changed": text_changed}


def wait_change(hwnd: int, since: str, timeout_s: float = 5.0,
                depth: int = 30, poll_s: float = 0.3) -> dict:
    """轮询窗口指纹，直到与 since 不同或超时。

    返回 {"ok": bool, "before": since, "after": 指纹, "waited_s": 秒}；
    超时 ok=False，error=TIMEOUT。
    """
    deadline = time.time() + max(0.0, float(timeout_s))
    last = since
    while time.time() < deadline:
        fp = fingerprint(hwnd, depth=depth)
        last = fp
        if fp and fp != since:
            waited = round(time.time() - (deadline - float(timeout_s)), 2)
            return {"ok": True, "before": since, "after": fp, "waited_s": waited}
        time.sleep(max(0.05, float(poll_s)))
    return {"ok": False, "before": since, "after": last,
            "waited_s": round(float(timeout_s), 2), "error": "TIMEOUT"}
