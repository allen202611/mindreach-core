# -*- coding: utf-8 -*-
"""品牌单一事实来源：对外叫「巧手 / Mindreach」，工程内部代号同样是 Qiaoshou。

为什么要单独一个文件：
  改名这件事最容易烂尾——界面改了一半、安装包还是旧名字、文档各写一套。
  把中英名、宣传语、语音别名、显示名全部收在这里，任何界面只调 brand.*，
  以后要再改名只动这一个文件。历史代号已整体清除，只在 ALIASES 里留了一份
  兼容别名（老脚本里写错成别的叫法也还能认）。

语音别名（重要）：
  微信语音识别对"巧手"极不稳定，实测会被听成"巧守/巧受/巧首/巧叔/敲手"。
  这些同音词在文本里等于噪音，指令会匹配不上，所以统一归一到"巧手"。
"""
from __future__ import annotations

import re

NAME_ZH = "巧手"
NAME_EN = "Mindreach"
TAGLINE_ZH = "念之所至，手之所及"
TAGLINE_EN = "Mindreach — where thought becomes touch."

# 内部代号：与对外名一致（历史代号已清除）
CODENAME = "Qiaoshou"

# 语音/听写里常见的同音、近音错写 -> 统一说法
ALIASES = ("巧手", "巧守", "巧受", "巧首", "巧叔", "敲手", "巧寿", "巧收",
           "qiaoshou", "desk pilot", "mindreach", "mind reach")


def display(with_version: str | None = None) -> str:
    """界面标题用：「巧手 Mindreach v0.12.15」"""
    v = f" v{with_version}" if with_version else ""
    return f"{NAME_ZH} {NAME_EN}{v}"


def short() -> str:
    return f"{NAME_ZH}"


def tagline() -> str:
    return f"{TAGLINE_ZH} / {TAGLINE_EN}"


_ALIAS_RE = re.compile("|".join(re.escape(a) for a in
                                sorted(ALIASES, key=len, reverse=True)), re.I)


def normalize_alias(text: str) -> str:
    """把口语里的各种"巧手"写法统一成规范名，其余内容原样保留。

    「巧守帮我看下磁盘」→「巧手帮我看下磁盘」
    「qiaoshou 截图」→「巧手 截图」
    """
    return _ALIAS_RE.sub(NAME_ZH, text or "")


def strip_wake(text: str) -> tuple[str, bool]:
    """去掉句首唤醒词。返回 (正文, 是否喊过名字)。

    没有唤醒词也照常执行（单聊场景本来就只对主人说话），
    但调用方可以用第二个返回值决定回执语气。
    """
    t = (text or "").strip()
    m = re.match(r"^[\s,，:：]*(" + "|".join(re.escape(a) for a in
                                            sorted(ALIASES, key=len, reverse=True)) + r")"
                 r"[\s,，:：!！~]*(.*)$", t, re.I | re.S)
    if not m:
        return t, False
    body = m.group(2).strip()
    return (body or t), True


def mentions(text: str) -> bool:
    return bool(_ALIAS_RE.search(text or ""))


if __name__ == "__main__":
    import json
    print(json.dumps({"display": display("0.0.0"),
                      "normalize": normalize_alias("巧守帮我截图"),
                      "strip": strip_wake("敲手，磁盘还剩多少")},
                     ensure_ascii=False, indent=2))
