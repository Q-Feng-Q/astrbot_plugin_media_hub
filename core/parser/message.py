"""从当前消息或一条被引用的消息中提取正文与分享目标。"""

import re
from collections.abc import Mapping
from html import unescape

from astrbot.api.message_components import Plain

from .utils import extract_urls_from_card_data


_CQ_COMPONENT = re.compile(r"\[CQ:([a-z0-9_]+)(?:,([^\]]*))?\]", re.IGNORECASE)
_CQ_SHARE = re.compile(r"\[CQ:(?:json|xml|share|app),", re.IGNORECASE)
_XML_TARGET = re.compile(r"""<msg\b[^>]*?\surl\s*=\s*(['"])(.*?)\1""", re.IGNORECASE)
_SHARE_KINDS = {"json", "xml", "share", "app"}


def _kind(component) -> str:
    value = component.get("type") if isinstance(component, Mapping) else getattr(component, "type", "")
    return str(getattr(value, "value", value) or "").lower()


def has_share_card(components, raw) -> bool:
    """即使卡片缺失可解析的地址，调试时也能反馈原因。"""
    if any(_kind(item) in _SHARE_KINDS for item in components):
        return True
    raw = raw if isinstance(raw, Mapping) else getattr(raw, "raw_data", None)
    if not isinstance(raw, Mapping):
        return False
    message = raw.get("message")
    if isinstance(message, (list, tuple)):
        if any(_kind(item) in _SHARE_KINDS for item in message):
            return True
    if raw.get("ark_data"):
        return True
    value = message if isinstance(message, str) else raw.get("raw_message")
    return isinstance(value, str) and bool(_CQ_SHARE.search(value))


def _card_targets(kind, data) -> list[str]:
    if kind == "xml":
        xml = data.get("data") if isinstance(data, dict) else data
        if not isinstance(xml, str) or len(xml) > 512_000:
            return []
        target = _XML_TARGET.search(xml)
        return extract_urls_from_card_data({"url": unescape(target[2])}) if target else []
    return extract_urls_from_card_data(data)


def _plain_text(text: str) -> str:
    if "[cq:" not in text.lower():
        return text

    def replace(match):
        # OneBot 字符串消息中逗号、方括号和 & 使用实体编码。
        kind = match[1].lower()
        if kind not in _SHARE_KINDS or not match[2]:
            return " "
        params = match[2]
        fields = dict(part.split("=", 1) for part in params.split(",") if "=" in part)
        if kind == "share":
            payload = {"url": unescape(fields.get("url", ""))}
        else:
            # 标准 CQ 码转义逗号，部分实现则直接放入整个 JSON 字符串。
            inline = params.startswith("data=") and params.rstrip().endswith(("}", ">"))
            payload = unescape(params[5:] if inline else fields.get("data", ""))
        return "\n" + "\n".join(_card_targets(kind, payload)) + "\n"

    return _CQ_COMPONENT.sub(replace, text).strip()


def _parts(components) -> tuple[list[str], bool]:
    parts = []
    has_card = False
    for component in components or ():
        if isinstance(component, Plain):
            if component.text:
                parts.append(_plain_text(component.text))
            continue
        kind = _kind(component)
        if isinstance(component, Mapping):
            data = component.get("data")
            if kind in ("text", "plain", "markdown") and isinstance(data, dict):
                value = data.get("text") or data.get("content") or data.get("markdown")
                if isinstance(value, str) and value:
                    parts.append(_plain_text(value))
                continue
            # 不展开引用、转发记录或附件中的任意 URL。
            if kind not in _SHARE_KINDS:
                continue
        else:
            if kind and kind not in _SHARE_KINDS:
                continue
            data = getattr(component, "data", None)
            if kind == "share" and getattr(component, "url", None):
                data = {"url": component.url}
            if data is None:
                continue
        urls = _card_targets(kind, data)
        if urls:
            has_card = True
            parts.extend(urls)
    return parts, has_card


def message_with_cards(components, text: str, raw=None) -> str:
    """优先使用 AstrBot 消息链，适配器未保留卡片时再从原始事件补充。"""
    parts, has_card = _parts(components)
    text = _plain_text(text or "")
    raw = raw if isinstance(raw, Mapping) else getattr(raw, "raw_data", None)
    if isinstance(raw, Mapping):
        message = raw.get("message")
        if isinstance(message, (list, tuple)) and not has_card:
            raw_parts, raw_card = _parts(message)
            if raw_card or (raw_parts and not parts):
                parts = raw_parts + [part for part in parts if part not in raw_parts]
                has_card = raw_card
        if not has_card:
            for url in extract_urls_from_card_data({"ark_data": raw.get("ark_data")}):
                parts.append(url)
                has_card = True
        if not has_card:
            value = message if isinstance(message, str) else raw.get("raw_message")
            if isinstance(value, str) and value != text and (not parts or _CQ_SHARE.search(value)):
                extra = _plain_text(value)
                if extra and extra not in parts:
                    parts.append(extra)
    if not has_card and text and (not parts or "".join(parts) in text):
        return text
    if text and text not in "".join(parts):
        parts.append(text)
    return "\n".join(parts)
