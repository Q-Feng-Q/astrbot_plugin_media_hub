"""试读、下载和发送共用的大小边界。长度未知时不猜测。"""

from typing import Optional


def exceeds_limit(size_mb: Optional[float], limit_mb: float) -> bool:
    """下载上限和整条作品逐条发送的阈值均允许等于边界。"""
    return bool(limit_mb > 0 and size_mb is not None and size_mb > limit_mb)


def separate_video(size_mb: Optional[float], limit_mb: float) -> bool:
    """达到拆分阈值时只把该视频移出合并转发。"""
    return size_mb is not None and 0 < limit_mb <= size_mb


def expected_video_mode(cfg, item: dict, size_mb: Optional[float], cached: bool) -> str:
    """按首个视频和现有作品信息估计 OneBot 发法，不构建任何发送请求。"""
    media, packing = cfg.message.media_display, cfg.message.aggregation
    platform = item.get("parser_name") or item.get("platform", "")
    mode = packing.mode_for(platform)
    split = separate_video(size_mb, media.forward_video_limit_mb)
    images = len(item.get("image_urls") or [])
    clips = int(not split)
    text = bool(item.get("_enable_text_metadata", True))
    extras = int(text) + int(text and bool(item.get("hot_comments")))
    merged = not exceeds_limit(size_mb, cfg.download.large_video_threshold_mb) and (
        packing.should_aggregate_nodes(
            images, clips, images + clips + extras, mode=mode,
        )
    )
    if merged and not split:
        return "预计嵌入合并转发"
    if not cached:
        return "无本地缓存，预计直发视频"
    label = "视频文件" if media.video_send_mode == "文件" else "可播放视频"
    return f"预计单发{label}" + ("，其余内容可合并" if merged and extras + images > 1 else "")
