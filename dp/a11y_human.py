# -*- coding: utf-8 -*-
"""人话与复述：把动作/定位/等待结果转成可播报的一句中文。

背景：最终用户是脑梗后遗症、半身不遂、不能用手的老人；语音最终落到「发一次按键」
或「调一次语义动作」。所以每个成功/失败都必须有一句人话可播报，不能只给错误码。

- `narration`：动作执行前的复述——「我准备做什么」。
- `human`：动作执行后的一句结果（成功 / 失败）。
- 危险动作：发送 / 付款 / 转账 / 删除 / 退出 / 关闭未保存文档，必须二次确认才执行；
  未确认时返回 `BLOCKED_NEED_CONFIRM`，不真正执行。

错误码照旧保留在 `error.code`，人话只做播报层，不替代排障明细。
"""
from __future__ import annotations

# 危险动作目标关键词（命中即视为需二次确认）
_DANGER_KEYWORDS = (
    "发送", "付款", "支付", "转账", "汇款", "删除", "卸载",
    "退出", "关闭", "注销", "解绑", "清空", "格式化",
)

# 动作 → 中文动词（用于复述与结果句）
_VERB = {
    "invoke": "打开",
    "toggle": "切换",
    "select": "选中",
    "expand": "展开",
    "collapse": "折叠",
    "set": "填入",
    "range-set": "调到",
    "scroll": "滚动到可见位置",
    "text": "读取",
    "text-replace": "替换",
    "window-close": "关闭窗口",
    "window-min": "最小化窗口",
    "window-max": "最大化窗口",
    "window-restore": "还原窗口",
    "selection-add": "加入选择",
    "selection-remove": "移出选择",
}

# 失败码 → 人话模板（{t} 目标名，{why} 细节）
_FAIL_SENTENCE = {
    "NOT_FOUND": "我没找到『{t}』，窗口可能还在加载，或者名字变了",
    "NO_PATTERN": "『{t}』不支持这种操作，我换键盘方式试试",
    "PATTERN_NO_EFFECT": "我点了『{t}』，但界面没有变化，可能没生效",
    "NO_RECT": "『{t}』没有有效位置，暂时无法落点",
    "WAIT_TIMEOUT": "等了一会儿，『{t}』还是没出现",
    "BAD_OP": "这个动作我还不会做",
    "BAD_ARG": "参数不对，我没法执行",
    "UIA_FAIL": "读取界面失败了，可能是窗口刚弹出来",
    "UIA_UNAVAILABLE": "界面读取服务不可用",
    "TIMEOUT": "操作超时了",
    "BAD_JSON": "界面返回的数据看不懂",
    "DIRECT_UIA_UNAVAILABLE": "进程内界面读取不可用，我换键盘方式试试",
    "DIRECT_UIA_FAIL": "直连界面操作失败了，我换键盘方式试试",
    "VALUE_MISMATCH": "填进去的内容和回读对不上，可能没生效",
    "BLOCKED_NEED_CONFIRM": "这是一个会改动或关闭内容的操作，需要你确认后我再执行",
}


def describe_target(hit: dict | None) -> str:
    """目标元素的口语称呼：优先名称，其次关联标签名，再次类型，再次 aid。"""
    if not hit:
        return "目标"
    name = (hit.get("name") or "").strip()
    if name:
        return name
    lb = str(hit.get("labeled_by") or hit.get("name_from") or "").strip()
    if lb:
        return lb
    help_t = str(hit.get("help") or "").strip()
    if help_t:
        return help_t
    ctype = (hit.get("type") or "").strip()
    if ctype:
        return f"{ctype}控件"
    if hit.get("aid"):
        return f"编号 {hit['aid']} 的控件"
    return "目标"


def is_dangerous(op: str, hit: dict | None) -> tuple[bool, str]:
    """判定是否危险动作；返回 (是否危险, 命中的关键词)。"""
    text = " ".join(str(hit.get(k) or "") for k in ("name", "type", "class", "labeled_by"))
    for kw in _DANGER_KEYWORDS:
        if kw in text:
            return True, kw
    if op in ("delete", "close", "window-close"):
        return True, op
    return False, ""


def narration(op: str, hit: dict | None, value: str | None = None) -> str:
    """动作前复述：我准备做什么。"""
    t = describe_target(hit)
    verb = _VERB.get(op, "操作")
    if op in ("set", "text-replace") and value is not None:
        return f"我准备在『{t}』里填入内容"
    if op == "range-set" and value is not None:
        return f"我准备把『{t}』调到 {value}"
    return f"我准备{verb}『{t}』"


def success_sentence(op: str, hit: dict | None) -> str:
    t = describe_target(hit)
    verb = _VERB.get(op, "操作")
    if op in ("invoke", "expand", "scroll", "text", "window-close",
              "window-min", "window-max", "window-restore"):
        return f"已经{verb}『{t}』"
    return f"已经把『{t}』{verb}"


def failure_sentence(code: str | None, hit: dict | None, why: str = "") -> str:
    t = describe_target(hit)
    tmpl = _FAIL_SENTENCE.get(code or "", "操作没成功，可能是界面还没准备好")
    s = tmpl.format(t=t, why=why)
    if why and code == "PATTERN_NO_EFFECT":
        s += f"（{why}）"
    return s
