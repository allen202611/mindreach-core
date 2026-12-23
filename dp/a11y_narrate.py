# -*- coding: utf-8 -*-
"""播报与无障碍通知：UIA NotifyEvent 优先，人话兜底；重复播报去重。

通路（按可用性降级，不假成功）：
  1. 进程内直连 UIA `RaiseNotificationEvent`：讲述人 / NVDA 等读屏器按
     NotificationKind 念出结果；
  2. 直连不可用时，返回可由既有 TTS / 语音层（im.tts / voice）播报的一句人话；
  3. 同一短窗口内重复的相同消息只报一次，避免读屏器把同一句话念两遍。

读屏器差异（写进能力矩阵，供真机走查核对）：
  * 讲述人（Narrator）：对 UIA Notification 事件支持较好，NotificationKind 会影响
    朗读优先级与语气；aria-live  polite 后台念、assertive 打断念。
  * NVDA：对 NotifyEvent 的支持版本相关，更多依赖焦点移动 / Text 变化事件；
    同一条消息在 NVDA 下可能需要焦点回读补一次。
  * 两者都不在线时，话术仍经本地 TTS 退路出去；本模块不假设读屏器一定在跑。
"""
from __future__ import annotations

import time

# UIA NotificationKind 映射（dp 话术类别 → UIA 枚举序）
KIND_MAP = {
    "action_completed": 0,
    "action_aborted": 1,
    "success": 2,
    "warning": 3,
    "error": 4,
    "information": 5,
    "other": 6,
}

# NotificationProcessing 序
_PROCESSING = {"important_all": 0, "most_recent": 1, "all_most_recent": 2,
               "current_then_most_recent": 3}

# 去重窗口（秒）：相同消息在该窗口内不重复通知
_DEDUPE_S = 1.5
_last: dict[str, object] = {"text": "", "ts": 0.0}


def _direct_client():
    from . import uia_bridge
    if not uia_bridge.direct_available():
        return None
    return uia_bridge._client()


def should_suppress(text: str, window_s: float = _DEDUPE_S) -> bool:
    """同文本短窗口内重复 → True（不重复朗读）。"""
    now = time.monotonic()
    if _last["text"] == text and now - float(_last["ts"]) <= window_s:
        return True
    _last["text"] = text
    _last["ts"] = now
    return False


def notify(message: str, kind: str = "information",
           element=None, activity_id: str = "qiaoshou",  # 历史标识，勿改（改了会断链）：UIA activity_id
           processing: str = "most_recent",
           dedupe: bool = True) -> dict:
    """发一条 UIA 无障碍通知；返回 {ok, source, text, kind, suppressed, error}。

    element: 目标 IUIAutomationElement；不给则通知挂到后台（无焦点依赖）。
    直连失败不抛穿：source="fallback_human"，把话术交回上层 TTS / 语音层。
    """
    text = str(message or "").strip()
    if not text:
        return {"ok": False, "source": "none", "text": "", "kind": kind,
                "suppressed": False, "error": "EMPTY_MESSAGE"}
    if dedupe and should_suppress(text):
        return {"ok": True, "source": "suppressed", "text": text, "kind": kind,
                "suppressed": True, "error": None}

    kind_id = KIND_MAP.get(kind, KIND_MAP["information"])
    proc_id = _PROCESSING.get(processing, _PROCESSING["most_recent"])
    cli = _direct_client()
    if cli is not None and element is not None:
        try:
            element.RaiseNotificationEvent(kind_id, proc_id, text, activity_id)
            return {"ok": True, "source": "uia_notification", "text": text,
                    "kind": kind, "suppressed": False, "error": None}
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
    else:
        err = "direct_uia_unavailable" if cli is None else "no_element"

    # 兜底：话术交回上层（既有 im.tts / voice 播报），本模块不直接出声
    return {"ok": False, "source": "fallback_human", "text": text, "kind": kind,
            "suppressed": False, "error": err}


def announce_success(target: str, action: str = "完成") -> dict:
    """成功结果通知：『已经完成 <target>』。"""
    return notify(f"已经{action}，{target}", kind="success")


def announce_failure(target: str, reason: str = "没有生效") -> dict:
    """失败结果通知：『<target> 没有生效，已换方式重试』。"""
    return notify(f"{target} {reason}", kind="warning")


# 读屏器差异说明（文档与矩阵共用，避免各说一套）
READER_NOTES = [
    {"reader": "讲述人 Narrator", "notify": "支持 UIA Notification 事件；Kind 影响语气与优先级",
     "live": "polite 后台念，assertive 打断念", "caveat": "系统级朗读，需讲述人在运行"},
    {"reader": "NVDA", "notify": "NotifyEvent 支持随版本变化；常依赖焦点 / Text 变化补读",
     "live": "按焦点移动与文本变更播报", "caveat": "真机走查需逐条核对是否念出目标名"},
    {"reader": "无读屏器", "notify": "不发系统通知", "live": "—",
     "caveat": "话术走本地 TTS 退路；静音配置下不出声"},
]
