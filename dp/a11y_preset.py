# -*- coding: utf-8 -*-
"""无障碍预设：老人 / 低视力 / 单手 / 纯键盘 / 高对比 / 大字，一键应用 + 可回滚。

硬边界（写进 ACCESSIBILITY-PROFILE.md，代码与文档一致）：
  * 预设**只作用于巧手自身行为与自身 UI**：字号档位、热区、焦点环、整行高亮、
    播报与去重、确认强度等；
  * **绝不改系统光标、系统 DPI、系统主题、系统缩放、系统鼠标速度**——
    `FORBIDDEN_SYSTEM` 列出的键即使被拼进 flags 也会被剔除；
  * 配置落在 `ui.a11y_preset` 段；本模块只做幂等初始化与补丁计算（plan），
    不直接写 config.json，落盘由总控入口（CLI / 设置窗）统一执行。

预设是中性参数集合，不写死任何特定人的身体情况；每个预设都可被删除 / 改写 / 另存。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

# 禁止触碰的系统级键（出现即剔除，不落到补丁里）
FORBIDDEN_SYSTEM = {
    "system_cursor", "system_dpi", "system_theme", "system_scale",
    "mouse_speed", "system_sound", "system_keyboard", "system_color",
}

# 取值范围自检（越界回落默认值）
_RANGES = {
    "target_scale": (0.8, 1.5),
    "min_target_px": (24, 44),
    "hit_padding": (0, 16),
    "guard_hold_ms": (0, 2000),
    "speak_rate": (0.5, 1.5),
    "speak_volume": (0.0, 1.0),
}
_CHOICES = {
    "confirm_level": ("normal", "strict"),
}

# 六套预置档（flags 全部是应用内行为参数）
PRESETS: dict[str, dict[str, Any]] = {
    "elder": {
        "label": "老人通用",
        "hint": "大字大按钮、热区外扩、单击替代双击、慢语速播报、高危二次确认",
        "flags": {
            "target_scale": 1.25, "min_target_px": 44, "hit_padding": 8,
            "dblclick_to_single": True, "guard_hold_ms": 200,
            "voice": True, "speak_rate": 0.85, "speak_volume": 0.8,
            "confirm_level": "strict", "large_font": True, "high_contrast": False,
            "focus_ring_bold": True, "row_highlight": True,
            "reduce_animation": False, "keyboard_only": False, "one_hand": False,
            "announce_dedupe": True,
        },
    },
    "low_vision": {
        "label": "低视力",
        "hint": "最大字号、高对比、加粗焦点环、整行高亮、关动画",
        "flags": {
            "target_scale": 1.5, "min_target_px": 44, "hit_padding": 12,
            "dblclick_to_single": True, "guard_hold_ms": 150,
            "voice": True, "speak_rate": 0.8, "speak_volume": 0.8,
            "confirm_level": "strict", "large_font": True, "high_contrast": True,
            "focus_ring_bold": True, "row_highlight": True,
            "reduce_animation": True, "keyboard_only": False, "one_hand": False,
            "announce_dedupe": True,
        },
    },
    "one_hand": {
        "label": "单手",
        "hint": "大按钮、热区外扩、单击替代双击、单手布局偏好",
        "flags": {
            "target_scale": 1.15, "min_target_px": 44, "hit_padding": 10,
            "dblclick_to_single": True, "guard_hold_ms": 150,
            "voice": True, "speak_rate": 1.0, "speak_volume": 0.8,
            "confirm_level": "normal", "large_font": False, "high_contrast": False,
            "focus_ring_bold": True, "row_highlight": True,
            "reduce_animation": False, "keyboard_only": False, "one_hand": True,
            "announce_dedupe": True,
        },
    },
    "keyboard_only": {
        "label": "纯键盘",
        "hint": "焦点环加粗、整行高亮、加速键优先、关动画，全程可键盘走完",
        "flags": {
            "target_scale": 1.1, "min_target_px": 24, "hit_padding": 4,
            "dblclick_to_single": False, "guard_hold_ms": 0,
            "voice": True, "speak_rate": 1.0, "speak_volume": 0.8,
            "confirm_level": "normal", "large_font": False, "high_contrast": False,
            "focus_ring_bold": True, "row_highlight": True,
            "reduce_animation": True, "keyboard_only": True, "one_hand": False,
            "announce_dedupe": True,
        },
    },
    "high_contrast": {
        "label": "高对比",
        "hint": "黑白高对比配色、加粗焦点环、整行高亮、关动画",
        "flags": {
            "target_scale": 1.1, "min_target_px": 24, "hit_padding": 4,
            "dblclick_to_single": False, "guard_hold_ms": 0,
            "voice": False, "speak_rate": 1.0, "speak_volume": 0.8,
            "confirm_level": "normal", "large_font": False, "high_contrast": True,
            "focus_ring_bold": True, "row_highlight": True,
            "reduce_animation": True, "keyboard_only": False, "one_hand": False,
            "announce_dedupe": True,
        },
    },
    "large_text": {
        "label": "大字",
        "hint": "放大字号与行高、焦点环加粗、整行高亮",
        "flags": {
            "target_scale": 1.35, "min_target_px": 24, "hit_padding": 6,
            "dblclick_to_single": False, "guard_hold_ms": 0,
            "voice": False, "speak_rate": 1.0, "speak_volume": 0.8,
            "confirm_level": "normal", "large_font": True, "high_contrast": False,
            "focus_ring_bold": True, "row_highlight": True,
            "reduce_animation": False, "keyboard_only": False, "one_hand": False,
            "announce_dedupe": True,
        },
    },
}

# 中性基准（回滚 / 清空时回到这里）
NEUTRAL_FLAGS: dict[str, Any] = {
    "target_scale": 1.0, "min_target_px": 24, "hit_padding": 0,
    "dblclick_to_single": False, "guard_hold_ms": 0,
    "voice": False, "speak_rate": 1.0, "speak_volume": 0.8,
    "confirm_level": "normal", "large_font": False, "high_contrast": False,
    "focus_ring_bold": True, "row_highlight": True,
    "reduce_animation": False, "keyboard_only": False, "one_hand": False,
    "announce_dedupe": True,
}


def normalize_flags(raw: dict[str, Any] | None) -> dict[str, Any]:
    """清洗 flags：剔除系统级禁改键、按范围 / 选择约束校正类型与取值。"""
    out = dict(NEUTRAL_FLAGS)
    for k, v in (raw or {}).items():
        if k in FORBIDDEN_SYSTEM:
            continue  # 硬边界：系统设置不进补丁
        if k not in NEUTRAL_FLAGS:
            continue
        try:
            if k in _RANGES:
                lo, hi = _RANGES[k]
                v = round(max(lo, min(hi, float(v))), 2)
                if k in ("min_target_px", "hit_padding", "guard_hold_ms"):
                    v = int(v)
            elif k in _CHOICES:
                v = v if v in _CHOICES[k] else NEUTRAL_FLAGS[k]
            else:
                v = bool(v) if isinstance(NEUTRAL_FLAGS[k], bool) else v
        except (TypeError, ValueError):
            v = NEUTRAL_FLAGS[k]
        out[k] = v
    return out


def config_init(segment: dict[str, Any] | None = None) -> dict[str, Any]:
    """幂等初始化 `ui.a11y_preset` 段（纯函数，不写 config.json）。

    返回归一化段：{active, previous, history, flags, presets}。
    读不到 / 损坏一律按空段处理，不抛异常。
    """
    seg = segment if isinstance(segment, dict) else {}
    active = seg.get("active") if seg.get("active") in PRESETS else None
    previous = seg.get("previous") if seg.get("previous") in PRESETS else None
    history = seg.get("history") if isinstance(seg.get("history"), list) else []
    flags = normalize_flags(seg.get("flags"))
    return {"active": active, "previous": previous, "history": history[-10:],
            "flags": flags, "presets": {k: {"label": v["label"], "hint": v["hint"]}
                                        for k, v in PRESETS.items()}}


def list_presets() -> list[dict[str, Any]]:
    """预置档清单（供界面 / CLI 展示）。"""
    return [{"name": k, "label": v["label"], "hint": v["hint"],
             "flags": normalize_flags(v["flags"])}
            for k, v in PRESETS.items()]


def plan_apply(name: str, segment: dict[str, Any] | None = None) -> dict[str, Any]:
    """计算应用某预设的补丁（不落盘）。

    返回 {ok, code, patch, preset, previous}；patch 供总控 merge 进 ui.a11y_preset。
    未知档返回 BAD_PRESET；系统级禁改键在 normalize 阶段已剔除。
    """
    seg = config_init(segment)
    if name not in PRESETS:
        return {"ok": False, "code": "BAD_PRESET",
                "msg": f"未知预设档：{name}；可选：{', '.join(PRESETS)}",
                "patch": None, "preset": None, "previous": seg["active"]}
    preset = PRESETS[name]
    flags = normalize_flags(preset["flags"])
    patch = {
        "active": name,
        "previous": seg["active"],
        "flags": flags,
        "applied_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "history": (seg["history"] + [seg["active"]])[-10:],
    }
    return {"ok": True, "code": "OK", "patch": patch,
            "preset": {"name": name, "label": preset["label"], "hint": preset["hint"]},
            "previous": seg["active"]}


def plan_rollback(segment: dict[str, Any] | None = None) -> dict[str, Any]:
    """计算回滚补丁：回到上一档；无上一档则回中性基准。"""
    seg = config_init(segment)
    target = seg["previous"] or "neutral"
    if target == "neutral" or target not in PRESETS:
        patch = {"active": None, "previous": seg["active"],
                 "flags": dict(NEUTRAL_FLAGS), "rolled_back": True}
        return {"ok": True, "code": "OK", "patch": patch, "target": "neutral",
                "preset": None}
    flags = normalize_flags(PRESETS[target]["flags"])
    patch = {"active": target, "previous": seg["active"], "flags": flags,
             "rolled_back": True}
    return {"ok": True, "code": "OK", "patch": patch, "target": target,
            "preset": {"name": target, "label": PRESETS[target]["label"]}}


def forbidden_keys() -> list[str]:
    """暴露禁改系统键清单（自测 / 文档核对用）。"""
    return sorted(FORBIDDEN_SYSTEM)


# ---------------------------------------------------------------------------
# 落盘（commit）：plan 补丁原子合并进 config.json 的 ui.a11y_preset 段。
# 只读路径走 dp.util.load_config / CONFIG_PATH，不另造状态根；备份落在状态根 backups/。
# ---------------------------------------------------------------------------

def _backup_config(cfg_path: Path) -> str | None:
    """写盘前把原 config 原样字节备份到 backups/；原文件缺失则不备份。"""
    if not cfg_path.exists():
        return None
    bdir = cfg_path.parent / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    # Windows strftime 不支持 %f；用纳秒尾数补唯一，避免同秒覆盖备份
    ts = time.strftime("%Y%m%d-%H%M%S") + f"-{time.time_ns() % 1_000_000:06d}"
    bp = bdir / f"config-{ts}.before-a11y-preset.json"
    bp.write_bytes(cfg_path.read_bytes())
    return str(bp)


def commit(name: str | None = None, rollback: bool = False,
           path: str | Path | None = None) -> dict[str, Any]:
    """把预设补丁真正落盘到 `ui.a11y_preset`。

    - `rollback=False`：应用 `name` 指定的预设；`rollback=True`：回滚到上一档。
    - 补丁来自 `plan_apply` / `plan_rollback`，先在段内合并；`FORBIDDEN_SYSTEM`
      八键在 normalize 之外再兜一层剔除，绝不进 config。
    - 写临时文件 → `os.replace` 原子替换 → 回读校验 `active`/`flags` 一致；
      不一致返回 `PERSIST_VERIFY_FAIL`，不声称成功。
    - 失败 / 异常先备份原 config 再报错；残留 tmp 清理掉，不半写。

    `path` 仅供离线自测指向临时状态目录；生产走 `dp.util.CONFIG_PATH`。
    """
    from . import util
    cfg_path = Path(path) if path else util.CONFIG_PATH

    # 1) 读现役配置（坏了按默认值，不抛穿）
    try:
        cfg = util.load_config(cfg_path)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "code": "CONFIG_READ_FAIL",
                "msg": f"读取配置失败: {type(e).__name__}: {e}",
                "patch": None, "backup": None}

    ui = cfg.setdefault("ui", {})
    seg_cur = config_init(ui.get("a11y_preset"))

    # 2) 出 plan（未知档直接返回，不落盘）
    plan = plan_rollback(seg_cur) if rollback else plan_apply(name, seg_cur)
    if not plan.get("ok"):
        return plan
    patch = plan["patch"]

    backup: str | None = None
    tmp: Path | None = None
    try:
        backup = _backup_config(cfg_path)

        seg: dict[str, Any] = dict(seg_cur)
        for k in ("active", "previous", "history", "applied_at", "rolled_back"):
            if k in patch:
                seg[k] = patch[k]
        # flags 再归一化一遍，系统键二次剔除
        seg["flags"] = normalize_flags(patch.get("flags"))
        seg.pop("presets", None)  # 派生字段不落盘
        seg = {k: v for k, v in seg.items() if k not in FORBIDDEN_SYSTEM}
        ui["a11y_preset"] = seg

        # 3) 同目录临时文件 + 原子替换
        tmp = cfg_path.with_name(cfg_path.name + f".tmp-{os.getpid()}")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, cfg_path)
        tmp = None

        # 4) 回读校验
        after = util.load_config(cfg_path)
        after_seg = config_init((after.get("ui") or {}).get("a11y_preset"))
        if after_seg.get("active") != seg.get("active") \
                or after_seg.get("flags") != seg["flags"]:
            return {"ok": False, "code": "PERSIST_VERIFY_FAIL",
                    "msg": "落盘回读校验不一致，原配置已备份",
                    "patch": patch, "segment": after_seg, "backup": backup}

        return {"ok": True, "code": "OK", "patch": patch, "segment": after_seg,
                "backup": backup, "preset": plan.get("preset"),
                "target": plan.get("target")}
    except Exception as e:  # noqa: BLE001
        if tmp is not None:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
        return {"ok": False, "code": "PERSIST_FAIL",
                "msg": f"写入预设失败: {type(e).__name__}: {e}",
                "patch": patch, "backup": backup}
