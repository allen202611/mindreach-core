# -*- coding: utf-8 -*-
"""第 4 条线 · 抬升层：录制事件 → 现有 routines/*.json 剧本（record → lift → replay）。

关键口径（别做成录坐标回放）：
  * 点击 = 控件身份（name / aid / controlType / 层级路径）；归一化 bbox 只作
    兜底元数据留在 meta，不进回放主路径。窗口一动，坐标就废，身份不会。
  * 输入 = 控件 + 文本；敏感控件（密码框 / 名称含 密码·口令·token 等）打码为
    "***"，不落原始键序列。
  * 等待不记睡眠时长：用前后两帧控件树 diff，把 appeared / disappeared /
    text_changed 映射成 wait_elem / wait_gone / expect 后置条件。
  * 输出直接是 dp/routine.py 现有受限动词格式；不新写播放器。回放走现有引擎：
    python -m dp.cli?  →  现有入口 `python dp/cli.py routine run <id> --live`。

定位 / diff 调用 dp/uia_bridge、dp/uistate；不重写 UIA。
待线1 的新 API（resolve_multi / pattern 覆盖 / 回读校验）落地后，录制侧解析
切换入口；本层只消费事件里的身份字段。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import re
import sys
from pathlib import Path

from .util import ROOT, envelope, now_iso, safe_name
from . import i18n
from . import uistate

REC_DIR = ROOT / "data" / "recordings"
ROUTINE_DIR = ROOT / "routines"

# 特殊键（不进文本缓冲，单独成 key 步骤）
SPECIAL_VK = {
    0x0D: "ENTER", 0x1B: "ESC", 0x09: "TAB", 0x08: "BACKSPACE", 0x2E: "DELETE",
    0x26: "UP", 0x28: "DOWN", 0x25: "LEFT", 0x27: "RIGHT", 0x24: "HOME",
    0x23: "END", 0x21: "PAGEUP", 0x22: "PAGEDOWN", 0x14: "CAPSLOCK",
}
for _i in range(12):
    SPECIAL_VK[0x70 + _i] = f"F{_i + 1}"
MOD_VK = {0x10: "SHIFT", 0x11: "CTRL", 0x12: "ALT", 0x5B: "WIN", 0x5C: "WIN",
          0xA0: "SHIFT", 0xA1: "SHIFT", 0xA2: "CTRL", 0xA3: "CTRL",
          0xA4: "ALT", 0xA5: "ALT"}
MOD_ORDER = ["CTRL", "ALT", "SHIFT", "WIN"]

SENSITIVE_WORDS = ("密码", "口令", "token", "password", "secret", "pin", "验证码",
                   "passwd", "credential")

user32 = ctypes.windll.user32


# ------------------------------------------------------------------ 纯函数
def is_sensitive(element: dict | None) -> bool:
    """控件是否敏感：密码框 / 名称·类名·aid 命中敏感词。"""
    if not element:
        return False
    blob = " ".join(str(element.get(k) or "") for k in ("name", "class", "aid", "path")).lower()
    return any(w in blob for w in SENSITIVE_WORDS)


def decode_char(vk: int, shift: bool) -> str:
    """vk → 可打印字符；不可打印返回空串。仅用于离线抬升，不回写原始键序列。"""
    if vk in SPECIAL_VK or vk in MOD_VK:
        return ""
    if vk == 0x20:
        return " "
    ch = user32.MapVirtualKeyW(vk, 2)  # MAPVK_VK_TO_CHAR
    if not ch or ch & 0x8000:
        return ""
    c = chr(ch & 0x7F)
    if not c.isprintable():
        return ""
    if c.isalpha():
        return c.upper() if shift else c.lower()
    return c


def combo_name(mods: list[str], vk: int) -> str:
    """组合键名：CTRL+S / ENTER / ESC ..."""
    vk_name = SPECIAL_VK.get(vk)
    if not vk_name:
        ch = user32.MapVirtualKeyW(vk, 2)
        vk_name = chr(ch & 0x7F).upper() if ch and not (ch & 0x8000) else f"VK_{vk:02X}"
    parts = [m for m in MOD_ORDER if m in (mods or [])]
    parts.append(vk_name)
    return "+".join(parts)


def _target_of(element: dict | None, window: dict | None) -> dict:
    return {"element": element, "window": window}


def _same_elem(a: dict | None, b: dict | None) -> bool:
    """两个元素身份是否相同（aid/name/path 一致）；缺一不可判同。"""
    if not a or not b:
        return False
    return (str(a.get("aid") or "") == str(b.get("aid") or "")
            and str(a.get("name") or "") == str(b.get("name") or "")
            and str(a.get("path") or "") == str(b.get("path") or ""))


def _labels(ev: dict) -> list[str]:
    return list(ev.get("labels") or [])


# ------------------------------------------------------------------ 无名编辑框兜底锚点链（A6）
# 优先级严格：① UIA Name / LabeledBy → ② AutomationId / ClassName 稳定组合
# → ③ 结构化锚点（邻近静态标签 / 前置按钮 / TabIndex / 容器内第 N 个可编辑控件）
# → ④ 仍不唯一：anchor_kind=None，报 AMBIGUOUS_TARGET。
# 铁律：不猜坐标、不用裸坐标兜底；锚点只落身份/结构描述，rect 只留在 meta 审计。
EDIT_TYPES = {"Edit", "ComboBox", "Document", "TextBox", "Input", "RichEdit"}

ANCHOR_NAME = "name"
ANCHOR_LABELED = "labeled_by"
ANCHOR_AID = "aid"
ANCHOR_CLASS_COMBO = "class_combo"
ANCHOR_STRUCTURED = "structured"

AMBIGUOUS_TARGET = "AMBIGUOUS_TARGET"
AMBIGUOUS = AMBIGUOUS_TARGET


def _s(v) -> str:
    return str(v or "").strip()


def is_editable(node: dict | None) -> bool:
    """节点是否可编辑（输入框 / 下拉 / 文档框）。"""
    if not node:
        return False
    return _s(node.get("type")) in EDIT_TYPES or _s(node.get("class")) in EDIT_TYPES


def resolve_anchor(element: dict | None, candidates: list[dict] | None = None,
                   context: dict | None = None) -> dict:
    """四级兜底锚点链纯函数。

    返回::

        {"anchor_kind": str|None, "anchor_value": str|None,
         "anchor_level": 1|2|3|4|None, "unique": bool,
         "code": "OK"|"AMBIGUOUS_TARGET", "detail": str}

    candidates: 同容器内可比对的兄弟节点（判唯一性用）；context["anchor"] 带
    结构化线索（label / preceding_button / tabindex / ordinal / editable_count）。
    """
    el = element or {}
    cands = candidates or []
    ctx = context or {}
    sa = ctx.get("anchor") or {}

    name = _s(el.get("name"))
    labeled = _s(el.get("labeled_by"))
    aid = _s(el.get("aid"))
    ctype = _s(el.get("type"))
    cclass = _s(el.get("class"))

    def _dup(pred) -> int:
        return sum(1 for o in cands if pred(o))

    def _result(kind: str | None, value: str | None, level: int | None,
                unique: bool, detail: str) -> dict:
        return {"anchor_kind": kind, "anchor_value": value,
                "anchor_level": level, "unique": bool(unique),
                "code": "OK" if unique else AMBIGUOUS, "detail": detail}

    # ① Name / LabeledBy
    if name:
        dup = _dup(lambda o: _s(o.get("name")) == name)
        return _result(ANCHOR_NAME, name, 1, dup <= 1,
                       f"UIA Name={name!r}（同容器同名 {dup} 个）")
    if labeled:
        dup = _dup(lambda o: _s(o.get("labeled_by")) == labeled)
        return _result(ANCHOR_LABELED, labeled, 1, dup <= 1,
                       f"LabeledBy={labeled!r}（同容器同标签 {dup} 个）")

    # ② AutomationId / ClassName 稳定组合；本档不唯一则落到 ③ 结构化再判。
    if aid:
        dup = _dup(lambda o: _s(o.get("aid")) == aid)
        if dup <= 1:
            return _result(ANCHOR_AID, aid, 2, True,
                           f"AutomationId={aid!r}（同容器同 aid {dup} 个）")
    if ctype or cclass:
        combo = f"{ctype}#{cclass}"
        dup = _dup(lambda o: f"{_s(o.get('type'))}#{_s(o.get('class'))}" == combo)
        if (not cands) or dup == 1:
            return _result(ANCHOR_CLASS_COMBO, combo, 2, True,
                           f"类型/类名组合={combo!r}（同容器同组合 {dup} 个）")

    # ③ 结构化锚点：邻近静态标签 / 前置按钮 / TabIndex / 容器内第 N 个可编辑控件
    if sa.get("label"):
        val = f"label:{sa['label']}"
        dup = _dup(lambda o: _s(o.get("name")) == _s(sa["label"]))
        return _result(ANCHOR_STRUCTURED, val, 3, (not cands) or dup <= 1,
                       f"邻近静态标签={sa['label']!r}")
    if sa.get("preceding_button"):
        val = f"preceding_button:{sa['preceding_button']}"
        dup = _dup(lambda o: _s(o.get("name")) == _s(sa["preceding_button"]))
        return _result(ANCHOR_STRUCTURED, val, 3, (not cands) or dup <= 1,
                       f"前置按钮={sa['preceding_button']!r}")
    if sa.get("tabindex") is not None:
        val = f"tabindex:{sa['tabindex']}"
        dup = _dup(lambda o: str(o.get("tabindex")) == str(sa["tabindex"]))
        return _result(ANCHOR_STRUCTURED, val, 3, (not cands) or dup <= 1,
                       f"TabIndex={sa['tabindex']}")
    if sa.get("ordinal") is not None:
        total = sa.get("editable_count")
        val = f"ordinal:{sa['ordinal']}" + (f"/{total}" if total else "")
        ord_ok = (not total) or 1 <= int(sa["ordinal"]) <= int(total)
        dup = _dup(lambda o: str(o.get("ordinal")) == str(sa["ordinal"]))
        return _result(ANCHOR_STRUCTURED, val, 3,
                       ord_ok and ((not cands) or dup <= 1),
                       f"容器内第 {sa['ordinal']}/{total} 个可编辑控件")

    # ④ 仍无锚点：不产出可回放目标，报歧义
    return _result(None, None, None, False,
                   "无 Name/LabeledBy/aid/类名组合/结构化线索，无法唯一解析")


def group_events(events: list[dict]) -> list[dict]:
    """把原始事件流归并成动作序列。

    每个动作：{"kind": click|type|key|unsupported, ...anchor 事件字段}。
    纯函数：不碰真实设备，方便单测喂夹具。
    """
    actions: list[dict] = []
    pending_down: dict | None = None
    text_buf: list[str] = []
    text_target: dict | None = None
    text_anchor: dict | None = None
    last_click_target: dict | None = None

    def flush_text(reason: str) -> None:
        nonlocal text_buf, text_target, text_anchor
        if text_buf:
            actions.append({"kind": "type", "text": "".join(text_buf),
                            "target": text_target or last_click_target,
                            "anchor": text_anchor, "reason": reason})
        text_buf, text_target, text_anchor = [], None, None

    for ev in events:
        etype = ev.get("type")
        if etype == "consumer_error":
            continue

        if etype == "mouse_down":
            pending_down = ev
            continue
        if etype == "mouse_up" and pending_down is not None:
            down = pending_down
            pending_down = None
            flush_text("click")
            target = _target_of(ev.get("element") or down.get("element"),
                                ev.get("window") or down.get("window"))
            last_click_target = target
            actions.append({"kind": "click", "anchor": down, "up": ev,
                            "target": target})
            continue
        if etype == "wheel":
            flush_text("wheel")
            actions.append({"kind": "unsupported", "anchor": ev,
                            "reason": "滚轮 / 拖拽暂不生成回放步骤"})
            continue
        if etype in ("key_down", "key_up"):
            vk = int(ev.get("vk") or 0)
            mods = list(ev.get("mods") or [])
            if vk in MOD_VK:
                continue
            if etype == "key_up":
                continue
            shift = "SHIFT" in mods
            if mods and any(m in ("CTRL", "ALT", "WIN") for m in mods):
                flush_text("combo")
                actions.append({"kind": "key", "combo": combo_name(mods, vk),
                                "anchor": ev, "target": _target_of(ev.get("element"),
                                                                  ev.get("window"))})
                continue
            if vk in SPECIAL_VK:
                flush_text("special_key")
                actions.append({"kind": "key", "combo": combo_name(mods, vk),
                                "anchor": ev, "target": _target_of(ev.get("element"),
                                                                  ev.get("window"))})
                continue
            ch = decode_char(vk, shift)
            if ch:
                new_elem = ev.get("element")
                # 焦点切到另一个输入框：先把上一段文本落动作，再开新目标，
                # 避免两个无名框的字串进同一个 type 步骤。
                if text_target is not None and not _same_elem(
                        text_target.get("element"), new_elem):
                    flush_text("target_switch")
                if text_target is None:
                    text_target = _target_of(new_elem, ev.get("window"))
                    text_anchor = ev
                text_buf.append(ch)
            continue
        # move / 其它：不生成动作
        continue

    flush_text("end")
    return actions


def _wait_steps(prev: dict | None, nxt: dict | None) -> list[dict]:
    """两帧之间的 diff → wait_elem / wait_gone / expect 后置条件步骤。"""
    steps: list[dict] = []
    if not prev or not nxt:
        return steps
    na = [{"name": n} for n in _labels(prev.get("anchor") or prev)]
    nb = [{"name": n} for n in _labels(nxt.get("anchor") or nxt)]
    d = uistate.diff(na, nb)
    if d["appeared"]:
        name = d["appeared"][0].get("name") or ""
        if name:
            steps.append({"op": "wait_elem", "name": name, "contains": True,
                          "timeout": 8, "meta": {"kind": "wait", "why": "appeared",
                                                 "evidence": "recorded"}})
    if d["disappeared"]:
        name = d["disappeared"][0].get("name") or ""
        if name:
            steps.append({"op": "wait_gone", "name": name, "contains": True,
                          "timeout": 8, "meta": {"kind": "wait", "why": "disappeared",
                                                 "evidence": "recorded"}})
    if d["text_changed"]:
        name = d["text_changed"][-1].get("after") or ""
        if name:
            steps.append({"op": "expect", "name": name, "contains": True,
                          "timeout": 3, "meta": {"kind": "wait", "why": "text_changed",
                                                 "evidence": "recorded"}})
    return steps


def build_steps(actions: list[dict], redact: bool = True) -> tuple[list[dict], list[str]]:
    """动作序列 → 剧本步骤 + 告警清单。步骤只用 routine.py 受限动词。"""
    steps: list[dict] = []
    warnings: list[str] = []

    for i, act in enumerate(actions, 1):
        anchor = act.get("anchor") or act
        target = act.get("target") or {}
        elem = target.get("element")
        window = target.get("window")
        seq = anchor.get("seq")
        sensitive = is_sensitive(elem)

        # A6：无名编辑框兜底锚点链；候选兄弟节点 / 结构化线索由录制事件带上。
        anchor_res = resolve_anchor(
            elem, candidates=anchor.get("siblings"),
            context=anchor.get("anchor_ctx"))
        anchor_meta = {"anchor_kind": anchor_res["anchor_kind"],
                       "anchor_value": anchor_res["anchor_value"],
                       "anchor_level": anchor_res["anchor_level"]}

        if act["kind"] == "click":
            name = (elem or {}).get("name") or ""
            aid = (elem or {}).get("aid") or ""
            tgt = {k: (elem or {}).get(k) for k in ("name", "aid", "type", "class",
                                                    "path", "rect")}
            if anchor_res["code"] == "OK":
                disp = name or (elem or {}).get("labeled_by") or aid \
                    or anchor_res["anchor_value"]
                steps.append({"op": "click", "name": disp, "contains": True,
                              "settle": 0.4,
                              "meta": {"kind": "click", "target": tgt,
                                       "source_seq": seq, **anchor_meta}})
            else:
                # 锚点链走完仍不唯一：不产出可回放目标，记 focus 占位 + 歧义告警，
                # 严禁猜坐标 / 裸坐标兜底。
                warnings.append(f"#{i} 点击目标歧义（{AMBIGUOUS_TARGET}）：{anchor_res['detail']}")
                steps.append({"op": "focus",
                              "meta": {"kind": "click", "target": tgt,
                                       "source_seq": seq, **anchor_meta,
                                       "unsupported": AMBIGUOUS}})

        elif act["kind"] == "type":
            raw_text = act.get("text") or ""
            typed = "***" if (redact and sensitive) else raw_text
            tgt = {k: (elem or {}).get(k) for k in ("name", "aid", "type", "class",
                                                    "path", "rect")}
            name = (elem or {}).get("name") or ""
            aid = (elem or {}).get("aid") or ""
            step = {"meta": {"kind": "type", "target": tgt, "typed": typed,
                             "sensitive": sensitive, "source_seq": seq,
                             **anchor_meta}}
            if anchor_res["code"] == "OK":
                disp = name or (elem or {}).get("labeled_by") or aid \
                    or anchor_res["anchor_value"]
                # 引擎 type 动词：按控件身份定位聚焦后逐字输入；审计只记长度，不记原文
                step.update({"op": "type", "name": disp, "contains": True,
                             "text": typed})
            else:
                # 无名编辑框锚点链未命中：先 focus 占位，文本以打码形式留在 meta
                # 供审计；不回放原始键序列，也不用坐标兜底。
                step["op"] = "focus"
                warnings.append(f"#{i} 文本输入目标歧义（{AMBIGUOUS_TARGET}）：{anchor_res['detail']}")
            steps.append(step)

        elif act["kind"] == "key":
            steps.append({"op": "key", "keys": act.get("combo") or "",
                          "meta": {"kind": "key", "source_seq": seq}})

        elif act["kind"] == "unsupported":
            warnings.append(f"#{i} 不支持的动作：{act.get('reason')}（seq={seq}）")

        # 后置条件：与下一个动作之间的界面 diff
        if i < len(actions):
            steps.extend(_wait_steps(act, actions[i]))

    return steps, warnings


# 通用空文档标题：绑定规则里排除它们，避免把别人的空白记事本误绑成目标
GENERIC_TITLES = ("无标题", "untitled")

# 行尾常见「分隔符 + 应用名」后缀：归一主名时剥掉，只用文件/文档主名匹配。
_APP_SUFFIXES = {
    "notepad", "记事本", "写字板", "word", "excel", "powerpoint", "ppt",
    "画图", "vs code", "code", "chrome", "firefox", "edge", "explorer",
    "文件资源管理器", "notepad++", "记事本++",
}


def _normalize_title(raw: str) -> dict:
    """标题归一：剥未保存标记 ``*`` 与行尾应用后缀，返回主名 / 备选串 / 弱标记。

    返回 ``{"main", "alts", "weak", "raw"}``。归一后为空则退回原串并标
    ``weak=True``（WARN_WEAK_TITLE），不产出空匹配串。
    """
    t = (raw or "").strip()
    # 剥行首未保存标记 * 及紧随其后的空白 / 分隔符
    stem = re.sub(r"^\*\s*", "", t).strip()
    # 剥行尾「 - 应用名」后缀（rpartition 取最后一段）
    if " - " in stem:
        head, _, tail = stem.rpartition(" - ")
        if tail.strip().lower() in _APP_SUFFIXES:
            stem = head.strip()
    stem = re.sub(r"^[\-\s]+", "", stem).strip()
    if not stem or stem.lower() in _APP_SUFFIXES:
        return {"main": t, "alts": [], "weak": True, "raw": t}
    alts = [stem]
    # 无扩展名时补一个 .txt 备选（记事本默认落 txt）；有扩展名则主名即备选。
    if "." not in stem:
        alts.append(f"{stem}.txt")
    return {"main": stem, "alts": alts, "weak": False, "raw": t}


def _window_spec(events: list[dict], warnings: list[str] | None = None) -> dict:
    """从录制事件推窗口匹配规则：取首个出现的窗口（主程序窗口），

    另存为/弹窗等从属窗口在后段出现，按多数表决会误把弹窗标题当成主窗口规则。
    绑定必须能唯一确定目标窗口：title_contains 取归一后的文档主名，
    title_contains_alts 给多状态/多语言备选串（执行侧任一命中即算命中），
    title_not_contains 排除通用空文档标题，避免绑到别人的空白记事本。
    """
    for ev in events:
        w = ev.get("window") or {}
        title = (w.get("title") or "").strip()
        exe = (w.get("exe") or "").strip()
        if not title:
            continue
        spec: dict[str, object] = {}
        norm = _normalize_title(title)
        spec["title_contains"] = norm["main"]
        if norm["alts"]:
            spec["title_contains_alts"] = norm["alts"]
        if exe:
            spec["exe_contains"] = exe.rsplit("\\", 1)[-1].rsplit(".", 1)[0]
        # 通用空文档排除层：在归一前的原标题上判，别被后缀剥离带掉。
        tl = title.lower()
        excludes = [g for g in GENERIC_TITLES if g not in tl]
        if excludes:
            spec["title_not_contains"] = excludes
        if norm["weak"] and warnings is not None:
            warnings.append("WARN_WEAK_TITLE: 标题归一后为空，退回原标题，匹配可能不稳")
        return spec
    return {}


def load_recording(rec_id: str) -> tuple[list[dict], dict]:
    d = REC_DIR / safe_name(rec_id)
    if not d.exists():
        raise FileNotFoundError(f"录制目录不存在: {d}")
    events = []
    ef = d / "events.jsonl"
    if ef.exists():
        for line in ef.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    events.append(json.loads(line))
                except Exception:
                    continue
    meta = {}
    mf = d / "meta.json"
    if mf.exists():
        meta = json.loads(mf.read_text(encoding="utf-8"))
    return events, meta


def degraded_steps(steps: list[dict]) -> list[int]:
    """锚点未解析（anchor_kind=None）的动作步骤序号（1 起）。

    这些步骤只能试跑（dry-run），不能直接执行；纯函数，便于单测。
    """
    out: list[int] = []
    for i, st in enumerate(steps, 1):
        meta = st.get("meta") or {}
        if meta.get("kind") in ("click", "type") and meta.get("anchor_kind") is None:
            out.append(i)
    return out


def build_routine(rec_id: str, events: list[dict], meta: dict,
                  redact: bool = True) -> dict:
    actions = group_events(events)
    steps, warnings = build_steps(actions, redact=redact)

    # 复用现有引擎的步骤校验：不真跑回放，只验动词 / name / 无坐标
    from .routine import _check_steps
    bad = _check_steps(steps)

    amb = degraded_steps(steps)
    degraded = bool(amb)
    if degraded:
        warnings.append(
            f"{AMBIGUOUS}：第 {amb} 步锚点未解析，剧本降级为只能试跑，不可直接执行")

    # 等待/后置条件取自录制时元素名：打 evidence=recorded 标记并留一句告警，
    # 真机上元素名可能变更，失败能一眼看懂出处。
    if any((st.get("meta") or {}).get("evidence") == "recorded" for st in steps):
        warnings.append("等待条件取自录制时元素名，真机可能变更（evidence=recorded）")

    spec = _window_spec(events, warnings)
    routine = {
        "id": safe_name(rec_id),
        "title": f"录制抬升：{meta.get('title') or rec_id}",
        "desc": "由录制事件语义抬升；按控件名定位，不录坐标回放。",
        # degraded=True：有步骤锚点链未命中，只能 dry-run，拒绝直接执行。
        "degraded": degraded,
        "executable": not degraded,
        "window": spec,
        "source": {"recording": rec_id, "lifted_at": now_iso(),
                   "redacted": redact, "actions": len(actions),
                   "warnings": warnings, "check_bad": bad,
                   "ambiguous_steps": amb},
        "steps": steps,
    }
    return routine


def dry_run(routine: dict) -> dict:
    """只解析、不执行：校验步骤契约 + 回读每步锚点状态，不碰控制层 / 不发键鼠。

    返回 ``{"ok", "executable", "degraded", "steps": [...], "check_bad"}``。
    """
    steps = routine.get("steps") or []
    plan = []
    for st in steps:
        meta = st.get("meta") or {}
        plan.append({"op": st.get("op"), "kind": meta.get("kind"),
                     "anchor_kind": meta.get("anchor_kind"),
                     "anchor_value": meta.get("anchor_value"),
                     "anchor_level": meta.get("anchor_level")})
    from .routine import _check_steps
    bad = _check_steps(steps)
    degraded = bool(routine.get("degraded")) or bool(degraded_steps(steps))
    return {"ok": not bad and not degraded,
            "executable": not degraded, "degraded": degraded,
            "steps": plan, "check_bad": bad}


def lift(rec_id: str, redact: bool = True, out_dir: Path | None = None) -> dict:
    events, meta = load_recording(rec_id)
    if not events:
        return envelope("lift", ok=False, code="EMPTY_RECORDING",
                        msg=f"录制 {rec_id} 没有事件")
    routine = build_routine(rec_id, events, meta, redact=redact)
    bad = routine["source"]["check_bad"]
    # 锚点链未命中（歧义）：不落地剧本文件，只回试跑诊断；严禁坐标兜底。
    if routine["degraded"]:
        return envelope("lift", ok=False, code=AMBIGUOUS_TARGET,
                        msg=i18n.t("err.AMBIGUOUS_TARGET",
                                   default="存在锚点未解析的步骤，剧本降级为只能试跑，未产出可执行剧本"),
                        data={"degraded": True,
                              "ambiguous_steps": routine["source"]["ambiguous_steps"],
                              "warnings": routine["source"]["warnings"]})
    out_dir = out_dir or ROUTINE_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{safe_name(rec_id)}.json"
    out.write_text(json.dumps(routine, ensure_ascii=False, indent=2), encoding="utf-8")
    return envelope("lift", {
        "routine": str(out), "id": routine["id"],
        "steps": len(routine["steps"]), "warnings": routine["source"]["warnings"],
        "check_bad": bad, "ok": not bad,
    }, ok=not bad)


def main(argv: list[str] | None = None) -> dict:
    p = argparse.ArgumentParser(prog="dp.lift")
    p.add_argument("rec_id")
    p.add_argument("--no-redact", action="store_true",
                   help="关闭敏感打码（有泄露风险，仅限本地自测）")
    p.add_argument("--out", default=None)
    args = p.parse_args(argv)
    out_dir = Path(args.out) if args.out else None
    return lift(args.rec_id, redact=not args.no_redact, out_dir=out_dir)


def cli(argv: list[str]) -> dict:
    """统一入口适配：复用 main 的参数解析，返回信封而不是打印。

    argparse 解析失败（SystemExit）或运行期异常都转成 ok=False 信封，不外抛。
    """
    try:
        return main(argv)
    except SystemExit as e:
        return envelope("lift", ok=False, code="ARG_FAIL",
                        msg=f"参数解析退出（code={e.code}）")
    except Exception as e:
        return envelope("lift", ok=False, code="ERROR", msg=str(e))


if __name__ == "__main__":
    out = cli(sys.argv[1:])
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(0)
