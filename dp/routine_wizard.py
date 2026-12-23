# -*- coding: utf-8 -*-
"""剧本编辑向导：纯逻辑层（步骤校验 / dry-run 计划 / 安全写回），UI 只做壳。

口径（与设置页「剧本编辑向导」一致）：
  * 不碰 ``planner / routine / act / control / cli``：只复用 ``planner.parse_line``
    做命令切分；裸坐标判定在本模块内自写，不回改 planner；
  * dry-run 只解析不执行，不发任何鼠标键盘；任何一步不可行就不允许保存；
  * 保存前先写 ``routines/<id>.json.bak_wizard``，原子替换 + 回读校验；
  * 现有结构化步骤里向导表达不了的动作（handoff / visual / click_until 等）
    原样保留，不因本次编辑丢失；
  * 本模块不启 Tk、不联网、不读现役 config。
"""
from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path

from .util import ROOT
from .planner import PROTOCOL, parse_line

RDIR = ROOT / "routines"
BACKUP_SUFFIX = ".bak_wizard"

#: 裸坐标类动词：参数全是纯数字时一律拒绝（点按/拖拽/移动不许用屏幕坐标）。
_COORD_VERBS = {"click", "dclick", "rclick", "move", "drag"}
_NUM_RE = re.compile(r"^-?\d+(?:\.\d+)?$")

#: 提示文案：引导改用窗口/控件语义（UI 与状态行复用）。
HINT_SEMANTIC = ("点按请用窗口/控件语义，如 uia invoke name=<控件名>；"
                 "输入用 uia set_text name=<控件名> value=<文本>。")

#: 行协议里允许写回 routine 结构化步骤的动词；其余动词 dry-run 可行，但保存时拒。
_SAVEABLE_VERBS = {"uia", "key", "type", "wait", "shot", "focus", "waitfor", "done"}


def _quote(token: str) -> str:
    """含空白的参数值加双引号（parse_uia 会剥引号并尊重空格）。"""
    t = str(token)
    if " " in t or "\t" in t:
        return f'"{t}"'
    return t

#: 注释行 / 空行：校验跳过，不进保存步骤。
_COMMENT_PREFIX = "#"


# ---------------------------------------------------------------- 解析与校验
def _split(raw: str) -> tuple[str, str]:
    parts = raw.split(None, 1)
    verb = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    return verb, rest


def _coord_parts(rest: str) -> list[str]:
    return [p.strip() for p in rest.replace(" ", ",").split(",") if p.strip()]


def _is_bare_coords(verb: str, rest: str) -> bool:
    """参数是否为纯数字裸坐标（坐标类动词 + 全部参数为数字）。"""
    if verb not in _COORD_VERBS:
        return False
    parts = _coord_parts(rest)
    if not parts:
        return False
    return all(_NUM_RE.match(p) for p in parts)


def validate_line(line: str) -> dict:
    """校验一行行协议命令。

    返回 ``{"ok", "skipped", "verb", "args", "reason", "line"}``：
      * 空行 / 注释行：``ok=True, skipped=True``；
      * 未知 verb（不在 ``PROTOCOL``）：拒；
      * 裸坐标（纯数字点击/拖拽/移动）：拒，要求改用语义定位；
      * ``parse_line`` 抛 ``ValueError``：拒，原因透传。
    """
    raw = (line or "").strip()
    if not raw or raw.startswith(_COMMENT_PREFIX):
        return {"ok": True, "skipped": True, "verb": "", "args": {},
                "reason": "", "line": raw}

    try:
        parsed = parse_line(raw)
    except ValueError as e:
        return {"ok": False, "skipped": False, "verb": "", "args": {},
                "reason": str(e), "line": raw}

    verb, args = parsed["verb"], parsed["args"]
    if verb not in PROTOCOL:
        return {"ok": False, "skipped": False, "verb": verb, "args": args,
                "reason": f"未知命令：{verb}（支持: {' '.join(PROTOCOL)}）", "line": raw}
    if _is_bare_coords(verb, _split(raw)[1]):
        return {"ok": False, "skipped": False, "verb": verb, "args": args,
                "reason": f"裸坐标已被禁止：{HINT_SEMANTIC}", "line": raw}
    return {"ok": True, "skipped": False, "verb": verb, "args": args,
            "reason": "", "line": raw}


def plan_dry_run(lines: list[str]) -> dict:
    """只解析不执行的演练计划：逐行给出「可行 / 不可行 + 原因」，不碰键鼠。

    返回 ``{"ok", "would_execute", "steps"}``；``steps`` 逐项含
    ``index / feasible / skipped / verb / reason / line``。
    """
    steps: list[dict] = []
    all_ok = True
    for i, raw in enumerate(lines, 1):
        v = validate_line(raw)
        if not v["ok"]:
            all_ok = False
        steps.append({"index": i, "feasible": v["ok"], "skipped": v["skipped"],
                      "verb": v["verb"], "reason": v["reason"], "line": v["line"]})
    return {"ok": all_ok, "would_execute": False, "steps": steps}


# ---------------------------------------------------------------- 剧本读取
def classify_source(doc: dict) -> str:
    """来源标记：recorded（录制抬升）/ live（真机调校）/ manual（手工）。"""
    src = doc.get("source")
    if isinstance(src, dict):
        if src.get("recording") or src.get("lifted_at"):
            return "recorded"
        if src.get("live"):
            return "live"
    return "manual"


def list_routines(routines_dir: Path | str | None = None) -> list[dict]:
    """列出 ``routines/*.json``：id / 标题 / 步数 / 来源标记。"""
    d = Path(routines_dir) if routines_dir else RDIR
    out: list[dict] = []
    if not d.exists():
        return out
    for p in sorted(d.glob("*.json")):
        try:
            doc = json.loads(p.read_text(encoding="utf-8-sig"))
            steps = doc.get("steps") or []
            out.append({
                "id": doc.get("id") or p.stem,
                "title": doc.get("title") or "",
                "steps_count": len(steps),
                "source_tag": classify_source(doc),
                "file": str(p),
                "error": "",
            })
        except Exception as e:  # 读不懂的剧本也列出来，标明错误，不抛栈
            out.append({"id": p.stem, "title": "", "steps_count": 0,
                        "source_tag": "manual", "file": str(p),
                        "error": f"{type(e).__name__}: {e}"})
    return out


def _render_step(st: dict) -> tuple[str, str]:
    """结构化步骤 → 行协议文本。返回 ``(kind, line)``；kind 为 line/comment。"""
    op = st.get("op")
    name = str(st.get("name") or "")
    if op == "click" and name:
        return "line", f"uia invoke name={_quote(name)}"
    if op == "type" and name:
        return "line", f"uia set_text name={_quote(name)} value={_quote(st.get('text') or '')}"
    if op == "key":
        return "line", f"key {st.get('keys') or ''}"
    if op == "sleep":
        return "line", f"wait {st.get('sec') or 1}"
    if op == "shot":
        return "line", "shot"
    if op == "focus":
        return "line", "focus"
    if op in ("wait_elem", "expect") and name:
        return "line", f"uia wait_for name={_quote(name)} timeout={st.get('timeout') or 10}"
    if op == "window":
        return "line", "focus"
    # 表达不了的动作保留为注释：保存时原样写回，不丢结构
    desc = f"{op} {name or st.get('keys') or st.get('text') or ''}".strip()
    return "comment", f"{_COMMENT_PREFIX} 原步骤：{desc}"


def load_routine(rid: str, routines_dir: Path | str | None = None) -> dict:
    """载入一个剧本，返回文档副本 + 可编辑条目列表。

    条目：``{"kind": "line"|"comment", "line": str, "step": dict|None,
    "orig_index": int|None}``；comment 条目保存时保留原结构化步骤。
    """
    d = Path(routines_dir) if routines_dir else RDIR
    p = d / f"{rid}.json"
    if not p.exists():
        raise FileNotFoundError(f"没有这个剧本：{p}")
    doc = json.loads(p.read_text(encoding="utf-8-sig"))
    steps = doc.get("steps") or []
    entries: list[dict] = []
    for i, st in enumerate(steps):
        kind, line = _render_step(st)
        entries.append({"kind": kind, "line": line, "step": copy.deepcopy(st),
                        "orig_index": i})
    return {"doc": doc, "entries": entries, "path": p, "id": rid}


# ---------------------------------------------------------------- 写回
def _convert_line(line: str) -> dict | None:
    """行协议 → routine 结构化步骤；不支持的动词抛 ``ValueError``。

    返回 ``None`` 表示该步不落库（如 ``done`` 结论）。
    """
    parsed = parse_line(line)
    verb, args = parsed["verb"], parsed["args"]
    if verb not in _SAVEABLE_VERBS:
        raise ValueError(f"该命令暂不能写回剧本：{verb}")

    if verb == "uia":
        sub = args.get("sub")
        a = args.get("args") or {}
        if sub == "invoke" and a.get("name"):
            return {"op": "click", "name": a["name"], "contains": True, "settle": 0.4}
        if sub == "set_text" and a.get("name"):
            if not str(a.get("value") or "").strip():
                raise ValueError("uia set_text 缺少要写入的文本 value")
            return {"op": "type", "name": a["name"], "contains": True,
                    "text": a["value"]}
        if sub == "focus" and a.get("name"):
            return {"op": "focus"}
        if sub == "wait_for" and a.get("name"):
            return {"op": "wait_elem", "name": a["name"], "contains": True,
                    "timeout": a.get("timeout", 10)}
        raise ValueError(f"uia 子动词暂不支持写回：{sub or '旧命令行'}")
    if verb == "key":
        return {"op": "key", "keys": args["combo"]}
    if verb == "type":
        raise ValueError("type 缺少目标控件，请写成 uia set_text name=<控件名> value=<文本>")
    if verb == "wait":
        return {"op": "sleep", "sec": args["seconds"]}
    if verb == "shot":
        return {"op": "shot"}
    if verb == "focus":
        return {"op": "focus"}
    if verb == "waitfor":
        return {"op": "wait_elem", "name": args["filter"], "contains": True,
                "timeout": args.get("timeout_s", 10)}
    return None  # done：结论不落库


def build_steps(entries: list[dict]) -> list[dict]:
    """把编辑后的条目列表转成结构化步骤；comment 条目保留原步骤。"""
    steps: list[dict] = []
    for e in entries:
        if e["kind"] == "comment":
            if e.get("step"):
                steps.append(e["step"])
            continue
        line = (e.get("line") or "").strip()
        if not line:
            continue
        step = _convert_line(line)
        if step is not None:
            steps.append(step)
    return steps


def _atomic_write_json(path: Path, doc: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp_wizard")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)


def save_routine(rid: str, entries: list[dict],
                 routines_dir: Path | str | None = None) -> dict:
    """校验 → 备份 → 原子写回 → 回读校验。任何一步不可行都不写盘。

    返回 ``{"ok", "written", "reason", "path", "backup", "readback_consistent",
    "dry"}``；写盘失败如实说明，不假成功。
    """
    d = Path(routines_dir) if routines_dir else RDIR
    d.mkdir(parents=True, exist_ok=True)
    target = d / f"{rid}.json"
    backup = d / f"{rid}.json{BACKUP_SUFFIX}"

    # 1) dry-run：任何一步不可行就拒写
    line_entries = [e for e in entries if e["kind"] == "line"]
    dry = plan_dry_run([e["line"] for e in line_entries])
    if not dry["ok"]:
        bad = next((s for s in dry["steps"] if not s["feasible"]), None)
        first_reason = bad["reason"] if bad else "dry-run 存在不可行步骤"
        return {"ok": False, "written": False,
                "reason": f"dry-run 存在不可行步骤，未写盘：{first_reason}",
                "path": str(target), "backup": str(backup),
                "readback_consistent": False, "dry": dry}

    # 2) 转结构化步骤（不支持的动词在此报错）
    try:
        new_steps = build_steps(entries)
    except ValueError as e:
        return {"ok": False, "written": False, "reason": str(e),
                "path": str(target), "backup": str(backup),
                "readback_consistent": False, "dry": dry}

    # 3) 保留原文档元数据（窗口/档位/说明等），只替换 steps
    if target.exists():
        try:
            doc = json.loads(target.read_text(encoding="utf-8-sig"))
        except Exception as e:
            return {"ok": False, "written": False,
                    "reason": f"原剧本读不懂，未写盘：{type(e).__name__}: {e}",
                    "path": str(target), "backup": str(backup),
                    "readback_consistent": False, "dry": dry}
    else:
        doc = {"id": rid}
    doc["id"] = rid
    doc["steps"] = new_steps

    # 4) 先备份旧文件（旧文件不存在则不建空备份），再原子替换
    try:
        if target.exists():
            backup.write_bytes(target.read_bytes())
        _atomic_write_json(target, doc)
    except OSError as e:
        return {"ok": False, "written": False,
                "reason": f"写盘失败：{type(e).__name__}: {e}",
                "path": str(target), "backup": str(backup),
                "readback_consistent": False, "dry": dry}

    # 5) 回读校验：步骤与 id 一致才算成功
    try:
        chk = json.loads(target.read_text(encoding="utf-8-sig"))
        consistent = (chk.get("id") == rid and chk.get("steps") == new_steps)
    except Exception as e:
        return {"ok": False, "written": True,
                "reason": f"回读校验失败：{type(e).__name__}: {e}",
                "path": str(target), "backup": str(backup),
                "readback_consistent": False, "dry": dry}

    if not consistent:
        return {"ok": False, "written": True, "reason": "回读内容与写入不一致",
                "path": str(target), "backup": str(backup),
                "readback_consistent": False, "dry": dry}

    return {"ok": True, "written": True, "reason": "",
            "path": str(target), "backup": str(backup),
            "readback_consistent": True, "dry": dry}
