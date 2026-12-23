"""极简多语言：以「中文原文」为 key，缺译自动回落中文。

用法：
    from .i18n import t, set_language, available
    tk.Label(..., text=t("开始"))          # 或 L("开始")
    set_language("en-US")                  # 写 config.json -> ui.language

语言包：dp/locales/en-US.json（扁平 dict：{"中文原文": "English"}）。
没翻的条目直接显示中文，不会崩、不会出现 key 外泄。
优先级：环境变量 DP_LANG / MINDREACH_LANG > config.json ui.language > zh-CN

错误码文案走 ``err.<CODE>`` 命名空间：
    zh 默认串内联在本模块 :data:`ERR_ZH`（保证中文行为不变），
    英文译文登记在 ``dp/locales/en-US.json`` 同名下。
    占位符用 ``{name}`` 形式；缺参 / 格式失败时回退未格式化原文，不抛异常。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

_LOCALES_DIR = Path(__file__).with_name("locales")
_DEFAULT = "zh-CN"
_current = None
_pack: dict[str, str] = {}

#: err.* 错误码内联中文默认串（zh-CN 兜底，英文见 en-US.json 同 key）。
#: 码值（code 字段）不在此表，本表只管文案。
#: 标记「待接线」的码：对应落点尚未落地（dp/migrate.py 等），先只登记 key。
ERR_ZH: dict[str, str] = {
    # ---- 已接线 ----
    "err.NO_MODEL": "模型总闸关闭：未感知、未规划、未调用模型（确定性任务请走 l0 入口）",
    "err.TIER_BLOCKED": "当前权限档位 L0：只跑规则库，本任务没有匹配规则，已停手（未调用模型）",
    "err.L0_UNAVAILABLE": "规则库/降级梯不可用，已停手交人（未调用模型）",
    "err.AMBIGUOUS_TARGET": "匹配到多个同名窗口，需要人或策略层拍板",
    "err.PROTECTED_REJECT": "落点压到受保护的屏幕区域，按纪律不点",
    "err.WINDOW_OCCLUDED": "点击目标被其他窗口遮挡，未执行点击",
    "err.NEED_CONFIRM": "该动作命中高危确认词，请确认是否允许执行。",
    "err.NOT_WORKSPACE": "落点不在允许操作的工作区屏幕上，不点",
    "err.WORKSPACE_UNKNOWN": "工作区状态不确定（{reason}），保守不点",
    "err.CONFIG_INVALID": "工作区状态不确定（{reason}），保守不点",
    "err.WORKSPACE_EMPTY": "工作区状态不确定（{reason}），保守不点",
    "err.BAD_RECT": "落点矩形面积为零，不敢点",
    "err.WINDOW_NOT_FOUND": "没找到窗口：试过标题串 {tried}{exe}；{spec}",
    "err.STATE_MISMATCH": "界面状态与预期不符",
    "err.STILL_THERE": "「{name}」还在，没消失",
    "err.NOT_FOUND": "没找到「{name}」",
    "err.USER_BUSY": "检测到用户正在操作，等待超时未恢复，未发出任何动作",
    "err.ABORTED_BY_USER": "已按你的要求停下",
    "err.TIME_BUDGET": "超出总时长上限 {budget_s:g}s，已停手交人",
    "err.L1_STALL": "同一动作连续重复，已熔断交人",
    "err.GATE_CLOSED": "模型总闸关闭，只保留待教清单，不起草、不联网",
    # 其它线已在调用的 err 键（control.py / act.py），zh 兜底一并在此登记
    "err.NO_TARGET": "没有可点击的目标",
    "err.DRAG_ABORTED": "拖拽中途放弃，落点未确认",
    # ---- 待接线：落点尚未落地，先只登记 key，不接线 ----
    "err.BAD_PASSWORD": "密码不正确（待接线）",
    "err.VERSION_MISMATCH": "库版本不符：只认 pwm v2，收到 v={v!r}（待接线）",
    "err.TAMPERED": "数据校验失败，内容可能被篡改（待接线）",
}


def available() -> list[str]:
    names = [_DEFAULT]
    if _LOCALES_DIR.exists():
        for p in sorted(_LOCALES_DIR.glob("*.json")):
            if p.stem not in names:
                names.append(p.stem)
    return names


def _load(lang: str) -> dict[str, str]:
    if lang in ("zh-CN", "zh", ""):
        return {}
    p = _LOCALES_DIR / f"{lang}.json"
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return {str(k): str(v) for k, v in raw.items() if isinstance(v, str)}


def current() -> str:
    global _current, _pack
    if _current is None:
        lang = (os.environ.get("DP_LANG") or os.environ.get("MINDREACH_LANG") or "").strip()
        if not lang:
            try:
                from .util import load_config
                lang = str((load_config().get("ui") or {}).get("language") or "").strip()
            except Exception:
                lang = ""
        _current = lang or _DEFAULT
        _pack = _load(_current)
    return _current


def set_language(lang: str) -> None:
    """切语言：落盘到 config.json，并刷新内存包（调用方负责重建界面）。"""
    global _current, _pack
    from .util import load_config, CONFIG_PATH

    cfg = load_config()
    ui = dict(cfg.get("ui") or {})
    ui["language"] = lang
    cfg["ui"] = ui
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    _current = lang
    _pack = _load(lang)


def _format(template: str, ctx: dict) -> str:
    """安全占位符格式化：缺参 / 类型不符回退未格式化原文，绝不抛异常。"""
    if not ctx or not template:
        return template
    try:
        return template.format(**ctx)
    except (KeyError, IndexError, ValueError, TypeError, AttributeError,
            UnicodeDecodeError):
        return template


def t(s: str | None, default: str | None = None, **ctx) -> str:
    """翻译一段文案。

    * ``s`` 为 ``err.<CODE>`` 时：英文取语言包同 key，中文取 :data:`ERR_ZH`
      （或显式 ``default``）；缺译回落中文，不会外泄 key 名。
    * 其余情况按旧口径：中文原文查语言包，未登记原样返回。
    """
    if not s:
        return s or ""
    current()
    if s.startswith("err."):
        zh = default if default is not None else ERR_ZH.get(s)
        if zh is None:
            # 未知码兜底：回落通用中文，绝不外泄 err.* key 名
            zh = "出错了，请重试"
        en = _pack.get(s)
        out = en if (current() != _DEFAULT and en) else zh
        return _format(out, ctx)
    return _format(_pack.get(s, s), ctx)


L = t


def err_keys() -> list[str]:
    """已登记的 err.* 错误码 key（供自检做中英对称校验）。"""
    return sorted(ERR_ZH.keys())


def localize_tree(root) -> int:
    """就地翻译整个 Tk 窗口树：按控件当前文字查包，命中则替换。

    返回替换条数。优点是不用改任何 call-site，f-string 拼出来的文字只要
    在包里登记了完整结果也能翻；查不到的保持原文，符合"缺译回落中文"。
    """
    n = 0

    def _walk(w):
        nonlocal n
        try:
            cur = w.cget("text")
        except Exception:
            cur = None
        if isinstance(cur, str) and cur:
            hit = _pack.get(cur)
            if hit and hit != cur:
                try:
                    w.configure(text=hit)
                    n += 1
                except Exception:
                    pass
        for c in w.winfo_children():
            _walk(c)

    try:
        title = root.title()
        if title:
            root.title(_pack.get(title, title))
    except Exception:
        pass
    _walk(root)
    return n
