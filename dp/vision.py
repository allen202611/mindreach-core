# -*- coding: utf-8 -*-
"""多模态消息组装：把文本 + 截图 data URL 组装成模型消息内容。

只做纯数据组装，不碰网络、不碰密钥；协议能不能带图由适配器声明。
data URL 形如 data:image/png;base64,<...>，由 capture.png_to_data_url 生成。
"""
from __future__ import annotations

# 声明支持 OpenAI 分段数组（image_url）的 provider；其余协议收到图片时降级纯文本。
IMAGE_CAPABLE_PROVIDERS = {"openai", "ollama", "custom", "zhipu"}


def supports_images(provider: str) -> bool:
    """该 provider 的协议是否支持 image_url 分段。"""
    return str(provider or "").lower() in IMAGE_CAPABLE_PROVIDERS


def has_image_url(content) -> bool:
    """payload 里是否已经出现 image_url 段（供自检断言用）。"""
    if not isinstance(content, list):
        return False
    return any(isinstance(seg, dict) and seg.get("type") == "image_url"
               for seg in content)


def build_user_content(text: str, images: list[str] | None,
                       supports: bool) -> tuple[str | list[dict], bool]:
    """组装 user 消息内容。

    返回 (content, degraded)：
      - 支持图片且带图：分段数组 [{type:text},{type:image_url}, ...]
      - 无图 / 协议不支持：纯文本字符串；不支持却给了图时 degraded=True（图被丢弃）
    """
    urls = [u for u in (images or []) if u]
    if urls and supports:
        parts: list[dict] = [{"type": "text", "text": text or ""}]
        for u in urls:
            parts.append({"type": "image_url", "image_url": {"url": u}})
        return parts, False
    degraded = bool(urls) and not supports
    return text or "", degraded


def selftest() -> dict:
    """离线自检：组装三段路径（纯文本 / 带图 / 降级丢图），不联网。"""
    text = "看这张截图"
    urls = ["data:image/png;base64,AAA", "data:image/png;base64,BBB"]

    plain, plain_deg = build_user_content(text, None, supports=True)
    plain_ok = isinstance(plain, str) and plain == text and not plain_deg

    mixed, mixed_deg = build_user_content(text, urls, supports=True)
    mixed_ok = (isinstance(mixed, list) and not mixed_deg
                and mixed[0] == {"type": "text", "text": text}
                and len(mixed) == 3
                and has_image_url(mixed))

    drop, drop_deg = build_user_content(text, urls, supports=False)
    drop_ok = isinstance(drop, str) and drop == text and drop_deg

    cap_ok = supports_images("zhipu") and supports_images("openai") \
        and not supports_images("anthropic")

    ok = plain_ok and mixed_ok and drop_ok and cap_ok
    return {"ok": ok, "result": {
        "plain_text": {"ok": plain_ok},
        "multimodal": {"ok": mixed_ok, "segments": len(mixed)},
        "degraded": {"ok": drop_ok, "dropped_images": len(urls)},
        "provider_caps": {"ok": cap_ok},
    }}

