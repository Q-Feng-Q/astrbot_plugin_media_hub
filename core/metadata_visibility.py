"""文本元数据字段可见性的统一读取。"""
from typing import Any, Dict, Mapping


TEXT_METADATA_FIELD_DEFAULTS = {
    "title": True,
    "author": True,
    "timestamp": True,
    "original_link": True,
    "description": True,
    "summary": True,
}


def display_url(metadata: Mapping[str, Any]) -> str:
    """展示小红书笔记地址时去掉分享凭据，内部下载和去重保留原有字段。"""
    url = str(metadata.get("url") or metadata.get("source_url") or "").strip()
    if "xiaohongshu" in (metadata.get("parser_name"), metadata.get("platform")):
        url = str(metadata.get("resolved_url") or url).split("?", 1)[0].split("#", 1)[0]
    return url


def text_metadata_field_enabled(
    metadata: Dict[str, Any],
    field_name: str,
) -> bool:
    """读取 metadata 中的字段开关，缺省时保持历史展示行为。"""
    fields = metadata.get("_text_metadata_fields")
    if not isinstance(fields, dict):
        return TEXT_METADATA_FIELD_DEFAULTS.get(field_name, True)
    return bool(
        fields.get(
            field_name,
            TEXT_METADATA_FIELD_DEFAULTS.get(field_name, True),
        )
    )
