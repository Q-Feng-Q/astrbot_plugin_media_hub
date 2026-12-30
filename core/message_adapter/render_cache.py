"""记录卡片在本作品中的排列。保留本地分页，不缓存引用、账号或中转地址。"""

from astrbot.api.message_components import Image


def remember_layout(link, before: list, metadata, sender):
    """以相对位置记录渲染结果，消息组件的实例 ID 只用于本次匹配。"""
    slots = {id(part): i for i, part in enumerate(before)}
    pages, indexed = [], []
    for part in [*link["link_nodes"], *link["translations"]]:
        if id(part) in slots:
            continue
        path = link.get("image_files", {}).get(id(part))
        if not isinstance(part, Image) or not path:
            return
        slots[id(part)] = len(before) + len(pages)
        if sender and part.file in sender.page_tokens:
            indexed.append(len(pages))
        pages.append(path)
    if not pages:
        return
    metadata["_cache_card"] = {
        "pages": pages, "before": len(before), "indexed": indexed,
        "originals": metadata.pop("_card_originals", []),
        "body_links": metadata.pop("_card_links", []),
        "message": [slots[id(p)] for p in link["link_nodes"]],
        "translations": [slots[id(p)] for p in link["translations"]],
        "quote": slots.get(id(link.get("metadata_text_node"))),
        "gallery": [slots[i] for i in link["separate_gallery_ids"] if i in slots],
        "preserve_order": link["preserve_order"],
    }


def restore_layout(link, before, card, pages):
    """新建引用和中转链接之后才恢复顺序，视频及附件均来自本次重新构建的组件。"""
    if len(before) != card["before"]:
        raise ValueError("卡片与当前输出不一致")
    parts = [*before, *pages]
    message = [parts[pos] for pos in card["message"]]
    translations = [parts[pos] for pos in card["translations"]]
    quote = parts[card["quote"]] if card["quote"] is not None else None
    gallery = {id(parts[i]) for i in card["gallery"]}
    link["link_nodes"][:] = message
    link["translations"][:] = translations
    link["metadata_text_node"] = quote
    link["preserve_order"] = card["preserve_order"]
    link["separate_gallery_ids"] = gallery
    link["image_files"].update({id(node): path for node, path in zip(pages, card["pages"])})
