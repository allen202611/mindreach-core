# -*- coding: utf-8 -*-
"""定位层：多策略回退定位，每次命中都带 strategy（哪一档命中的）。

为什么要分档：
  * 自动化 ID 最硬（同版本不会变）；名称全等次之；名称包含最软，重名概率高；
  * 同名重名时再靠「控件类型 + 层级路径」区分；最后才用相对锚点（邻近标签/兄弟）。
  * 命中结果必须标出用的是哪一档，排错时一眼能看出是硬命中还是猜的。

名称来源（Win11 水位，按硬度取值）：
  UIA Name → LabeledBy 关联标签名 → NameFrom（提供者从关联标签/取值派生的名）
  → HelpText 描述。控件自身 Name 为空时，读屏器往往念的是标签名，所以定位必须把
  LabeledBy / 关系 / 描述一并纳入名称计算，不能只盯 node.name。

策略档（从硬到软）：
  1. aid             自动化 ID 精确匹配
  2. name_exact     控件 Name 全等
  3. labeledby_exact LabeledBy / NameFrom 全等
  4. name_contains   控件 Name 包含
  5. labeledby_contains 标签名 / 描述包含
  6. ctype_path      控件类型 + 层级路径后缀匹配
  7. anchor          相对锚点：邻近标签 / 前/后兄弟节点
  8. visual          视觉兜底（模板 / OCR，需调用方显式给 visual=，默认不启用）

未命中返回 NOT_FOUND；命中 data 带 hit / strategy / chain。
第 8 档失败时直接透出视觉层的错误码（LOW_CONFIDENCE / VISUAL_UNCONFIRMED /
LOW_STRUCTURE / BAD_HWND / IN_PROTECTED_AREA 等），不混成 NOT_FOUND。
"""
from __future__ import annotations

from . import uia_bridge
from .util import envelope
from . import a11y_human


def _parent(path: str) -> str:
    return ".".join((path or "").split(".")[:-1])


def _idx(path: str) -> int:
    return int((path or "0").split(".")[-1])


def _sibling(nodes: list[dict], node: dict, offset: int) -> dict | None:
    """返回同父节点下索引 +offset 的兄弟节点；越界返回 None。"""
    pid, i = _parent(node["path"]), _idx(node["path"])
    for n in nodes:
        if _parent(n["path"]) == pid and _idx(n["path"]) == i + offset:
            return n
    return None


def name_candidates(node: dict) -> list[str]:
    """一个元素可被称呼的全部候选名（按硬度排序，去空去重）。

    覆盖：Name / LabeledBy / NameFrom / HelpText；关系标签由 anchor 档另算。
    """
    out: list[str] = []
    for k in ("name", "labeled_by", "name_from", "help"):
        v = str(node.get(k) or "").strip()
        if v and v not in out:
            out.append(v)
    return out


def _match(node: dict, name: str | None, aid: str | None, ctype: str | None,
           contains: bool) -> str | None:
    """按单档规则判断，命中返回策略名，否则 None。"""
    if aid and (node.get("aid") or "") == aid:
        return "aid"
    if name:
        n = (node.get("name") or "").strip()
        if n == name:
            return "name_exact"
        lb = str(node.get("labeled_by") or node.get("name_from") or "").strip()
        if lb and lb == name:
            return "labeledby_exact"
        if contains and name.lower() in n.lower():
            return "name_contains"
        if contains and lb and name.lower() in lb.lower():
            return "labeledby_contains"
        help_t = str(node.get("help") or "").strip()
        if contains and help_t and name.lower() in help_t.lower():
            return "labeledby_contains"
    if ctype and (node.get("type") or "").lower() == ctype.lower():
        return "ctype_path"
    return None


_RANK = {"aid": 0, "name_exact": 1, "labeledby_exact": 2, "name_contains": 3,
         "labeledby_contains": 4, "ctype_path": 5}


def resolve(hwnd: int, name: str | None = None, aid: str | None = None,
            ctype: str | None = None, anchor: str | None = None,
            anchor_role: str = "sibling_next", contains: bool = False,
            timeout: float = 25, depth: int = 25,
            visual=None, cfg: dict | None = None) -> dict:
    """多策略定位一个元素；返回信封，data = {hit, strategy, chain}。

    anchor：给一个邻近标签/兄弟的名称，按 anchor_role 取相对节点：
      sibling_next 后一个兄弟（默认）/ sibling_prev 前一个兄弟 /
      label_for 反向 LabeledBy 关联（标签名命中 → 其标注的输入控件）。
    visual：档 8 视觉兜底。给了才启用（自绘控件没有 UIA 节点，前七档必然落空）：
      "保存" | {"text": "保存"} | {"template": "name"} | {"template": ..., "text": ...}
      需要 cfg 用来判工作区；不给 cfg 就用空配置（会拒在非工作区动手）。
    """
    nodes, resp = uia_bridge.snapshot_nodes(hwnd, depth=depth, timeout=timeout)
    if nodes is None:
        e = (resp or {}).get("error") or {"code": "UIA_FAIL", "msg": "快照失败"}
        env = envelope("a11y.resolve", ok=False, code=e.get("code"), msg=e.get("msg"))
        env["human"] = a11y_human.failure_sentence(e.get("code"), None)
        return env

    chain: list[str] = []
    hit: dict | None = None
    strategy = ""

    # 档 1–5：aid / name_exact / labeledby_exact / name_contains / labeledby_contains / ctype_path
    for node in nodes:
        s = _match(node, name, aid, ctype, contains)
        if s and (hit is None or _RANK[s] < _RANK.get(strategy, 99)):
            hit, strategy = node, s
    if hit is not None:
        chain.append(strategy)
        env = envelope("a11y.resolve", {"hit": hit, "strategy": strategy, "chain": chain})
        env["human"] = f"已经找到『{a11y_human.describe_target(hit)}』"
        return env

    # 档 7：相对锚点（邻近标签 / 兄弟节点 / 反向 LabeledBy）
    if anchor:
        rel = None
        anchor_node = None
        if anchor_role == "label_for":
            # 标签名未必是节点 Name：直接按 LabeledBy 反向关联找被标注控件
            rel = next((n for n in nodes
                        if str(n.get("labeled_by") or "") == anchor), None)
        else:
            anchor_node = next((n for n in nodes
                                if (n.get("name") or "") == anchor
                                or anchor.lower() in (n.get("name") or "").lower()), None)
            if anchor_node is not None:
                offset = 1 if anchor_role == "sibling_next" else -1
                rel = _sibling(nodes, anchor_node, offset)
        if rel is not None:
            chain.append("anchor")
            env = envelope("a11y.resolve", {"hit": rel, "strategy": "anchor",
                                              "chain": chain,
                                              "anchor": anchor_node})
            env["human"] = f"已经找到『{a11y_human.describe_target(rel)}』"
            return env

    # 档 8：视觉兜底（只截目标窗口局部；置信度不够就停，不靠坐标碰运气）
    if visual:
        from . import a11y_visual
        vr = a11y_visual.resolve(hwnd, visual, cfg or {})
        if vr.get("ok"):
            d = vr.get("data") or {}
            label = visual if isinstance(visual, str) else (
                (visual or {}).get("text") or (visual or {}).get("template") or "")
            hit = {"name": label, "type": "visual", "path": "",
                   "rect": d.get("rect"), "confidence": d.get("confidence"),
                   "strategy": d.get("strategy"), "screen_point": d.get("screen_point"),
                   "visual": True}
            chain.append(d.get("strategy") or "visual")
            env = envelope("a11y.resolve", {"hit": hit, "strategy": d.get("strategy"),
                                            "chain": chain, "visual": d})
            env["human"] = (f"UIA 里没有它，靠画面找到了『{label}』"
                            f"（把握 {float(d.get('confidence') or 0):.2f}）")
            return env
        err = vr.get("error") or {}
        code = err.get("code") or "VISUAL_FAIL"
        env = envelope("a11y.resolve", ok=False, code=code, msg=err.get("msg"))
        env["data"] = {"chain": chain, "visual": vr.get("data") or {}}
        env["human"] = vr.get("human") or a11y_human.failure_sentence(code, None)
        return env

    env = envelope("a11y.resolve", ok=False, code="NOT_FOUND",
                    msg=f"按 name={name} aid={aid} ctype={ctype} anchor={anchor} 未匹配到元素")
    env["human"] = a11y_human.failure_sentence("NOT_FOUND", None)
    return env
