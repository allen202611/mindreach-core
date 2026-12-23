# -*- coding: utf-8 -*-
"""无障碍对外门面（供线 4 录制→抬升→回放等模块 import 复用）。

只做薄封装：定位 / 动作 / 探针 / 回读 / 等待 / 键盘退路，全部返回统一信封，
纯函数式接口，不绑定 CLI；失败码见各底层模块。

对外签名（本文件即契约）：
  resolve_multi(hwnd, specs, timeout=25, depth=25) -> 信封
      specs: list[dict]，每项 {name?, aid?, ctype?, anchor?, anchor_role?, contains?}
      data.results: 逐项 {spec, envelope}；envelope 即 a11y_resolve.resolve 的返回
  act_element(hwnd, hit, op, value=None, readback=True, wait_s=1.2, timeout=25) -> 信封
      op: invoke/toggle/select/expand/collapse/set/range-set/scroll/text
  patterns_of(hwnd, hit, timeout=25) -> 信封
      只读探针：data.element 支持的模式 + 当前状态（ToggleState/EC/IsSelected/Value/...）
  readback(hwnd, hit, timeout=25) -> 信封
      回读目标元素当前状态快照（动作后校验用）；data.state 同 patterns_of.state
  focus_then_keys(hwnd, hit, keys=None, text=None, timeout=20) -> 信封
      键盘可达退路：聚焦目标后发组合键 / 逐字输入
  wait_appear / wait_gone(hwnd, name=..., aid=..., ctype=..., timeout=10.0, ...) -> 信封
  resolve_visual(desc, hwnd=None, cfg=None, region=None, theme=None) -> 信封
      第 6 档视觉兜底：只截目标窗口局部 → 多尺度模板匹配 → 失败再 OCR。
      desc: "保存" | {"text": "保存"} | {"template": "name"} | {"template": ..., "text": ...}
      data: {strategy: visual_template|visual_ocr, rect, confidence, evidence, screen_point}
      置信度 < 0.85 直接 LOW_CONFIDENCE（一个字都不点）。
  act_visual(hwnd, hit, cfg=None) -> 信封
      点视觉命中点并回读：界面没变化 → VISUAL_UNCONFIRMED 并停手；同目标最多重试 1 次。

失败码汇总：
  定位：NOT_FOUND / UIA_FAIL
  动作：BAD_OP / NO_PATTERN / PATTERN_NO_EFFECT / UIA_FAIL / ACT_FAIL
  等待：WAIT_TIMEOUT
  视觉：LOW_CONFIDENCE / VISUAL_UNCONFIRMED / LOW_STRUCTURE / BAD_HWND /
        IN_PROTECTED_AREA / WINDOW_OFF_ALLOWED_SCREEN / NOT_FOUND
  探针/桥：UIA_UNAVAILABLE / TIMEOUT / BAD_JSON / BAD_HWND ...（透传桥错误）
"""
from __future__ import annotations

from . import a11y_resolve, a11y_action, a11y_wait, a11y_hotzone


def resolve_multi(hwnd: int, specs: list[dict], timeout: float = 25,
                  depth: int = 25, cfg: dict | None = None) -> dict:
    """按规格列表逐项定位；不提前短路，结果顺序与 specs 对齐。

    spec 里带 "visual": {...} 时，该项在 UIA 五档落空后会走视觉兜底（需要 cfg）。
    """
    results = []
    for spec in specs:
        env = a11y_resolve.resolve(
            hwnd, name=spec.get("name"), aid=spec.get("aid"),
            ctype=spec.get("ctype"), anchor=spec.get("anchor"),
            anchor_role=spec.get("anchor_role", "sibling_next"),
            contains=bool(spec.get("contains", False)),
            timeout=timeout, depth=depth,
            visual=spec.get("visual"), cfg=cfg)
        results.append({"spec": spec, "envelope": env})
    return {"ok": all(r["envelope"].get("ok") for r in results),
            "data": {"results": results}}


def act_element(hwnd: int, hit: dict, op: str, value: str | None = None,
                readback: bool = True, wait_s: float = 1.2,
                timeout: float = 25, confirmed: bool = False) -> dict:
    """执行一个语义 Pattern 动作并回读校验（见 a11y_action.act）。

    危险动作须 confirmed=True；未确认返回 `BLOCKED_NEED_CONFIRM`。
    """
    return a11y_action.act(hwnd, hit, op, value=value, readback=readback,
                           wait_s=wait_s, timeout=timeout, confirmed=confirmed)


def patterns_of(hwnd: int, hit: dict, timeout: float = 25) -> dict:
    """只读探针：返回元素支持的 UIA 模式与当前状态。"""
    return a11y_action.probe(hwnd, hit, timeout=timeout)


def readback(hwnd: int, hit: dict, timeout: float = 25) -> dict:
    """回读目标元素当前状态快照（动作后校验用）。"""
    return a11y_action.probe(hwnd, hit, timeout=timeout)


def focus_then_keys(hwnd: int, hit: dict, keys: str | None = None,
                    text: str | None = None, timeout: float = 20) -> dict:
    """键盘可达退路：聚焦目标后发组合键 / 逐字输入，全程不发坐标。"""
    return a11y_action.focus_then_keys(hwnd, hit, keys=keys, text=text, timeout=timeout)


def wait_appear(hwnd: int, name: str | None = None, aid: str | None = None,
                ctype: str | None = None, timeout: float = 10.0,
                label: str = "") -> dict:
    return a11y_wait.wait_appear(hwnd, name=name, aid=aid, ctype=ctype,
                                  timeout=timeout, label=label)


def wait_gone(hwnd: int, name: str | None = None, aid: str | None = None,
              ctype: str | None = None, timeout: float = 10.0,
              label: str = "") -> dict:
    return a11y_wait.wait_gone(hwnd, name=name, aid=aid, ctype=ctype,
                                timeout=timeout, label=label)


def expand_hotzone(rect: list[int] | None, pad: int = 8,
                    bounds: list[int] | None = None) -> dict:
    """热区外扩 pad（默认 8px）并夹回窗口；返回 {rect, expanded, clamped, valid}。"""
    return a11y_hotzone.expand_rect(rect, pad=pad, bounds=bounds)


def focus_note(hit: dict | None) -> dict:
    """目标元素焦点语义说明（只读）：是否可聚焦 / 焦点退路。"""
    return a11y_hotzone.focus_note(hit)


def resolve_visual(desc, hwnd: int | None = None, cfg: dict | None = None,
                   region: list[int] | None = None,
                   theme: str | None = None) -> dict:
    """第 6 档：视觉兜底定位（自绘控件没有 UIA 节点时用）。

    desc: "文字" / {"text": ...} / {"template": "名字"} / {"template": ..., "text": ...}
    只截目标窗口局部；置信度不到 0.85 直接 LOW_CONFIDENCE，不点。
    hwnd 缺省取前台窗口；cfg 用于判定目标窗口是否在工作区里。
    """
    from . import a11y_visual
    if not hwnd:
        hwnd = a11y_visual.focused_hwnd()
    if not hwnd:
        return a11y_visual._fail("BAD_HWND", "没有前台窗口可截")
    return a11y_visual.resolve(hwnd, desc, cfg or {}, region=region, theme=theme)


def act_visual(hwnd: int, hit: dict, cfg: dict | None = None,
               retry: int = 1) -> dict:
    """点视觉命中点并回读；没变化报 VISUAL_UNCONFIRMED 并停手（最多重试 1 次）。"""
    from . import a11y_visual
    return a11y_visual.click_visual(hwnd, hit, cfg or {}, retry=retry)


# ---- Win11 适配 / 播报通知 / 预设（薄封装，契约同底层） --------------------

def win11_state() -> dict:
    """只读汇总 Win11 无障碍系统状态（高对比 / DPI / 减少动画）。"""
    from . import a11y
    return a11y.win11_state()


def events_status() -> dict:
    """事件订阅层健康状态（只读）。"""
    from . import a11y_events
    return a11y_events.status()


def notify(message: str, kind: str = "information", element=None,
           activity_id: str = "qiaoshou", dedupe: bool = True) -> dict:  # 历史标识，勿改（改了会断链）：UIA activity_id
    """发 UIA 无障碍通知；直连失败回落人话兜底，短窗口同文本去重。"""
    from . import a11y_narrate
    return a11y_narrate.notify(message, kind=kind, element=element,
                               activity_id=activity_id, dedupe=dedupe)


def list_presets() -> dict:
    """六套无障碍预设清单（只读）。"""
    from . import a11y_preset
    return {"presets": a11y_preset.list_presets()}


def plan_apply_preset(name: str) -> dict:
    """计算应用预设补丁（不落盘；落盘由总控入口执行）。"""
    from . import a11y
    return a11y.preset_plan_apply(name)


def plan_rollback_preset() -> dict:
    """计算回滚补丁（不落盘）。"""
    from . import a11y
    return a11y.preset_plan_rollback()


def commit_preset(name: str) -> dict:
    """应用预设并原子落盘到 `ui.a11y_preset`（含回读校验 + 失败备份）。"""
    from . import a11y_preset
    return a11y_preset.commit(name=name)


def commit_rollback_preset() -> dict:
    """回滚到上一档并原子落盘。"""
    from . import a11y_preset
    return a11y_preset.commit(rollback=True)
