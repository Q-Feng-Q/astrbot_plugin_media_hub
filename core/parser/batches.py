"""按来源顺序准备可独立发送的作品，保留合并转发和归档所需的完整分组。"""

from ..config_manager import AGGREGATION_MODE_NONE
from ..storage.parse_record import ParseRecordManager


def delivery_groups(links, aggregation, *, onebot: bool, archive: bool):
    unique = {}
    for url, parser in links:
        unique.setdefault(url, parser)
    if archive:
        return [list(unique.items())] if unique else []
    groups = []
    previous = None
    for url, parser in unique.items():
        mode = aggregation.mode_for(parser.name) if onebot else AGGREGATION_MODE_NONE
        if mode == AGGREGATION_MODE_NONE or mode != previous:
            groups.append([])
        groups[-1].append((url, parser))
        previous = mode
    return groups


def unique_results(items, seen: set):
    """在下载前跨组去重。保留失败提示和 B 站分 P，只对小红书使用笔记 ID。"""
    kept = []
    for item in items:
        platform = item.get("parser_name", "")
        url = item.get("resolved_url") or item.get("url")
        if url and not item.get("error"):
            key = (platform, ParseRecordManager.build_link_key(url, platform)
                   if platform == "xiaohongshu" else url)
            if key in seen:
                continue
            seen.add(key)
        kept.append(item)
    return kept
