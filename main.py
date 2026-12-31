"""插件入口，负责链接解析调度、媒体处理与消息输出。"""

import asyncio
import copy
import tempfile
import uuid
from pathlib import Path
from random import choice
from typing import Any, Dict, Optional

import aiohttp

from .core.logger import logger
from .core.diagnostics import ParseTrace
from .core.panel_tools import PanelTools

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.message_components import Image, Plain, Reply
from astrbot.api.star import Context, Star, register
from astrbot.core.star.filter.event_message_type import EventMessageType

from .core.parser import ParserManager
from .core.parser.batches import delivery_groups, unique_results
from .core.parser.message import has_share_card, message_with_cards
from .core.downloader import DownloadManager
from .core.storage import (
    cleanup_expired_marked_in,
    cleanup_files,
    cleanup_marked_in,
    mark_files_expire_after,
    ParseRecordManager,
    register_file_with_token_service,
    register_files_with_token_service,
)
from .core.storage.original_images import OriginalImages
from .core.storage.retry import RetryBook
from .core.storage.result_cache import ResultCache, content_profile
from .core.constants import Config
from .core.metadata_visibility import text_metadata_field_enabled
from .core.parser.platform.steam import fetch_developer_profile
from .core.message_adapter.body_links import collect_body_links
from .core.message_adapter.rich_card import build_card_content, comment_node_blocks, text_card_blocks
from .core.message_adapter.sender import MessageDeliveryError, MessageSender
from .core.message_adapter.shared_images import SharedImageDelivery
from .core.message_adapter.render_cache import remember_layout, restore_layout
from .core.message_adapter.node_builder import (
    build_all_nodes,
    build_text_node,
    build_translation_nodes_for_all,
    collect_text_metadata,
    strip_text_metadata_nodes,
)
from .core.message_adapter.text_renderer import ensure_render_fonts, render_text_metadata_images
from .core.message_adapter.archive_builder import (
    ArchiveSizeLimitError,
    build_zip_archive,
    cleanup_expired_zip_workspaces,
    cleanup_zip_archive,
)
from .core.translation.content_summary import ContentSummarizer
from .core.translation.video_summary import BilibiliVideoSummarizer
from .core.translation import MetadataTranslator
from .core.translation.repository_summary import RepositorySummarizer
from .core.config_manager import ConfigManager
from .core.interaction.platform.bilibili import BilibiliAdminCookieAssistManager


# 宿主先导入插件，再按新 Schema 清理旧字段。只处理宿主插件目录中的本插件配置。
_plugin_directory = Path(__file__).absolute().parent
if _plugin_directory.parent.name in {"plugins", "reserved_plugins"}:
    from astrbot.core.utils.astrbot_path import get_astrbot_config_path

    ConfigManager.upgrade_config_file(Path(get_astrbot_config_path()) / f"{_plugin_directory.name}_config.json")


@register(
    "astrbot_plugin_media_hub",
    "Q-Feng-Q",
    "聚合解析平台分享内容，发送视频、音频、图片与文本",
    "1.22.1",
)
class VideoParserPlugin(Star):
    def __init__(self, context: Context, config: dict):
        super().__init__(context)
        self.logger = logger
        self.config = config

        self.config_manager = ConfigManager(config)
        cfg = self.config_manager

        parsers = cfg.create_parsers()
        self.parser_manager = ParserManager(parsers)
        self.bilibili_parser = cfg.bilibili_parser
        self._bilibili_search_session: Optional[aiohttp.ClientSession] = None
        self.metadata_translator = MetadataTranslator(
            cfg.translation,
            self.context,
        )
        self.content_summarizer = ContentSummarizer(self.metadata_translator)
        self.video_summarizer = BilibiliVideoSummarizer(self.metadata_translator)
        self.repository_summarizer = RepositorySummarizer(self.metadata_translator)
        self.bilibili_auth_runtime = (
            self.bilibili_parser.get_auth_runtime() if self.bilibili_parser else None
        )

        self.download_manager = DownloadManager(
            max_video_size_mb=cfg.download.max_video_size_mb,
            max_video_duration_seconds=cfg.download.max_video_duration_seconds,
            video_duration_limit_reply=cfg.download.video_duration_limit_reply,
            max_audio_size_mb=cfg.download.max_audio_size_mb,
            large_video_threshold_mb=cfg.download.large_video_threshold_mb,
            cache_dir=cfg.download.cache_dir,
            cache_dir_available=cfg.download.cache_dir_available,
            max_concurrent_downloads=cfg.download.max_concurrent_downloads,
            video_cover_only=cfg.message.media_display.video_cover_only,
            readme_paginate=cfg.message.text_metadata.render_paginate,
        )

        shared_dir = cfg.download.shared_image_dir
        self.message_sender = MessageSender(shared_images=SharedImageDelivery(shared_dir) if shared_dir else None)
        self.retries = RetryBook(cfg.download.cache_dir, cfg.message.retry, cfg.permission.admin_id)
        self._cleanup_tasks: set[asyncio.Task] = set()
        self._reaction_tasks: set[asyncio.Task] = set()
        self._expired_cleanup_task: Optional[asyncio.Task] = None
        self._active_media_flows = 0
        self._cache_cleanup_lock = asyncio.Lock()
        rate_limit = cfg.parse_rate_limit
        self.results = ResultCache(
            cfg.download.cache_dir if cfg.download.cache_dir_available else "",
            rate_limit.same_link.window_seconds if rate_limit.reuse_results else 0,
            content_profile(config),
            max(Config.FILE_SEND_GRACE_SECONDS, cfg.relay.file_token_ttl if cfg.relay.enabled else 0),
        )
        self.parse_record_manager = ParseRecordManager(
            record_file=rate_limit.record_file,
            # 复用开启时，旧次数记录不应拦住缓存修复或临时不可写时的重试。
            same_link_max_count=0 if rate_limit.reuse_results else rate_limit.same_link.max_count,
            same_link_window_seconds=rate_limit.same_link.window_seconds,
            same_user_max_count=rate_limit.same_user.max_count,
            same_user_window_seconds=rate_limit.same_user.window_seconds,
        )
        self.admin_cookie_assist = BilibiliAdminCookieAssistManager(
            context=self.context,
            admin_id=cfg.permission.admin_id,
            enabled=(
                cfg.bilibili.cookie_runtime_enabled and cfg.bilibili.enable_admin_assist
            ),
            reply_timeout_minutes=cfg.bilibili.admin_reply_timeout_minutes,
            request_cooldown_minutes=cfg.bilibili.admin_request_cooldown_minutes,
            command=cfg.bilibili.admin_cookie_update_command,
        )
        self._start_expired_cache_cleanup()
        from .core.webui import register_webui

        self.panel = PanelTools(self)
        register_webui(self)

    async def initialize(self) -> None:
        """仅启用文本图片时准备本地字体，必要时补全默认资源。"""
        text_metadata = self.config_manager.message.text_metadata
        if not text_metadata.render_to_image:
            return
        try:
            await ensure_render_fonts(
                text_metadata.render_font_family,
                self.config_manager.proxy.font_proxy_url(),
            )
        except asyncio.CancelledError:
            raise
        except RuntimeError as exc:
            self.logger.warning(
                f"字体资源补全失败，插件将继续加载，文本图片渲染会回退原文本: {exc}"
            )

    async def terminate(self) -> None:
        self.retries.tickets.clear()
        await self.panel.close()
        reaction_tasks = list(self._reaction_tasks)
        for task in reaction_tasks:
            task.cancel()
        if reaction_tasks:
            await asyncio.gather(*reaction_tasks, return_exceptions=True)
        self._reaction_tasks.clear()
        if self._bilibili_search_session is not None:
            await self._bilibili_search_session.close()
            self._bilibili_search_session = None
        await self._shutdown_expired_cache_cleanup()
        await self._shutdown_delayed_cleanups()
        await self.admin_cookie_assist.shutdown()
        await self.download_manager.shutdown()

    # ── 内部辅助 ────────────────────────────────────────

    def _trigger_bilibili_cookie_assist_if_needed(self):
        if not self.bilibili_parser:
            return
        reason = self.bilibili_parser.consume_assist_request()
        if not reason:
            return
        self.admin_cookie_assist.trigger_assist_request(reason)

    async def _delayed_cleanup(self, files, delay: int):
        try:
            await asyncio.sleep(delay)
            async with self._cache_cleanup_lock:
                await self._run_blocking_to_completion(cleanup_files, files)
            logger.debug(f"延迟清理完成: {len(files)} 个文件")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"延迟清理文件失败: {e}")

    def _schedule_delayed_cleanup(self, files, delay: int):
        files = list(files)
        marked = mark_files_expire_after(files, delay)
        if marked and self.config_manager.admin.debug_active:
            logger.debug(f"已写入 {marked} 个媒体缓存子目录的过期标记")
        task = asyncio.create_task(self._delayed_cleanup(files, delay))
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    @staticmethod
    async def _wait_for_task_completion(task: asyncio.Task):
        """即使调用方被取消，也观察并等待不可取消的线程任务真实结束。"""
        cancellation = None
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                if cancellation is None:
                    cancellation = exc
            except BaseException:
                break

        try:
            result = task.result()
        except BaseException as exc:
            if cancellation is not None:
                raise cancellation from exc
            raise
        return result, cancellation

    @classmethod
    async def _run_blocking_to_completion(cls, func, /, *args, **kwargs):
        task = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
        result, cancellation = await cls._wait_for_task_completion(task)
        if cancellation is not None:
            raise cancellation
        return result

    def _cleanup_expired_cache_once(self) -> None:
        cache_dir = self.download_manager.cache_dir
        try:
            if cache_dir:
                subdirs_cleaned, files_cleaned, failed_subdirs = (
                    cleanup_expired_marked_in(
                        cache_dir,
                        ttl_seconds=Config.FILE_SEND_GRACE_SECONDS,
                    )
                )
                if subdirs_cleaned:
                    logger.info(
                        f"已清理过期媒体缓存: {subdirs_cleaned} 个子目录, "
                        f"{files_cleaned} 个文件"
                    )
                if failed_subdirs:
                    logger.warning(f"有 {failed_subdirs} 个过期媒体缓存子目录清理失败")
            zip_cleaned, zip_failed = cleanup_expired_zip_workspaces()
            if zip_cleaned:
                logger.info(f"已清理 {zip_cleaned} 个过期ZIP工作目录")
            if zip_failed:
                logger.warning(f"有 {zip_failed} 个过期ZIP工作目录清理失败")
        except Exception as e:
            logger.warning(f"清理过期媒体缓存失败: {e}")

    def _expired_cleanup_interval(self) -> int:
        relay = self.config_manager.relay
        ttl = relay.file_token_ttl if relay.enabled else Config.FILE_SEND_GRACE_SECONDS
        try:
            ttl = int(ttl)
        except (TypeError, ValueError):
            ttl = 300
        return max(30, min(ttl, 300))

    async def _expired_cache_cleanup_loop(self) -> None:
        try:
            while True:
                self.retries.prune()
                async with self._cache_cleanup_lock:
                    if self._active_media_flows == 0 and not self.results.pending:
                        await self.results.restore()
                        self.results.prune()
                        await self._run_blocking_to_completion(
                            self._cleanup_expired_cache_once
                        )
                await asyncio.sleep(self._expired_cleanup_interval())
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"过期媒体缓存清理任务异常退出: {e}")

    def _start_expired_cache_cleanup(self) -> None:
        if self._expired_cleanup_task and not self._expired_cleanup_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._expired_cleanup_task = loop.create_task(
            self._expired_cache_cleanup_loop()
        )

    async def _shutdown_expired_cache_cleanup(self):
        task = self._expired_cleanup_task
        self._expired_cleanup_task = None
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _shutdown_delayed_cleanups(self):
        tasks = list(self._cleanup_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._cleanup_tasks.clear()

    _message_with_cards = staticmethod(message_with_cards)

    async def _try_extract_qqofficial_bilibili_links(
        self, event: AstrMessageEvent
    ) -> list:
        """从无链接的 QQ 官方 B 站卡片中按标题搜索视频。

        Args:
            event: 已通过入口权限检查且未提取到链接的消息事件。

        Returns:
            唯一同名视频对应的链接与解析器列表，无法匹配时为空列表。
        """
        cfg = self.config_manager
        if (
            event.get_platform_name() not in {"qq_official", "qq_official_webhook"}
            or self.bilibili_parser is None
            or not cfg.parser_output.controller_has_any_output("bilibili")
            or not cfg.trigger.should_parse(event.message_str or "")
        ):
            return []
        message = event.message_obj.raw_message
        raw_data = (
            message if isinstance(message, dict) else getattr(message, "raw_data", None)
        )
        if not isinstance(raw_data, dict):
            return []
        ark_data = raw_data.get("ark_data")
        if not isinstance(ark_data, dict):
            return []
        fields = ark_data.get("fields")
        if not isinstance(fields, dict) or fields.get("source") != "哔哩哔哩":
            return []
        title = fields.get("title")
        if not isinstance(title, str) or not title.strip():
            return []

        user_key = ParseRecordManager.build_user_key(
            event.get_platform_name(), event.get_sender_id()
        )
        if not await asyncio.to_thread(
            self.parse_record_manager.try_acquire_user_attempt, user_key
        ):
            return []

        # Cookie 由搜索器显式管理，避免并发响应污染其他账号的请求。
        if (
            self._bilibili_search_session is None
            or self._bilibili_search_session.closed
        ):
            self._bilibili_search_session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15),
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        url = await self.bilibili_parser.search_video_by_title(
            title.strip(), self._bilibili_search_session
        )
        if not url:
            return []
        self.logger.debug(f"QQ官方B站卡片按标题搜索匹配: {title} -> {url}")
        return self._filter_links_by_output(self.parser_manager.extract_all_links(url))

    def _try_extract_reply_links(self, event: AstrMessageEvent):
        messages = event.get_messages()
        if not messages:
            return [], ""

        reply_comp = None
        for comp in messages:
            if isinstance(comp, Reply):
                reply_comp = comp
                break
        if reply_comp is None:
            return [], ""

        reply_message_id = str(getattr(reply_comp, "id", "") or "").strip()
        source = self._message_with_cards(
            reply_comp.chain, reply_comp.message_str or getattr(reply_comp, "text", "") or "",
        )
        links = self.parser_manager.extract_all_links(source)
        if links:
            return links, reply_message_id

        return [], ""

    @staticmethod
    def _has_text_metadata(metadata: Dict[str, Any]) -> bool:
        """判断解析结果是否包含可发送的文本元数据。"""
        fields = metadata.get("_text_metadata_fields")
        if not isinstance(fields, dict):
            fields = {}
        candidates = (
            ("title", "title"),
            ("author", "author"),
            ("description", "desc"),
            ("timestamp", "timestamp"),
            ("original_link", "url"),
        )
        return any(
            bool(fields.get(field_name, True))
            and bool(str(metadata.get(metadata_key) or "").strip())
            for field_name, metadata_key in candidates
        )

    def _filter_links_by_output(self, links_with_parser):
        """过滤掉当前配置下不会产生任何输出的控制器链接。"""
        cfg = self.config_manager
        filtered = []
        for link, parser in links_with_parser:
            parser_name = getattr(parser, "name", "")
            if cfg.parser_output.controller_has_any_output(parser_name):
                filtered.append((link, parser))
            elif cfg.admin.debug_active:
                self.logger.debug(
                    f"控制器 {parser_name} 的文本元数据和富媒体均关闭，跳过链接"
                )
        return filtered

    def _apply_output_flags(self, metadata_list) -> None:
        """将每条解析结果的有效输出开关写入 metadata。"""
        for metadata in metadata_list:
            text_enabled, rich_enabled = (
                self.config_manager.parser_output.output_for_metadata(metadata)
            )
            metadata["_enable_text_metadata"] = text_enabled
            metadata["_enable_rich_media"] = rich_enabled
            metadata["_text_metadata_fields"] = (
                self.config_manager.message.text_metadata.visibility()
            )

    @staticmethod
    def _event_context(event: AstrMessageEvent) -> Dict[str, Any]:
        """提取 AstrBot 会话上下文，供内置大模型路由使用。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        return {"_astrbot_unified_msg_origin": umo} if umo else {}

    def _start_translation_task(
        self,
        metadata_list,
        event: AstrMessageEvent,
    ):
        """后台启动翻译并与下载并行，使用副本隔离解析元数据。"""
        if not self.config_manager.translation.enabled:
            return None, []
        translation_metadata_list = [
            item.get("_cache_translation") or {} if item.get("_cache_hit") else copy.deepcopy(item)
            for item in metadata_list
        ]
        fresh = [rendered for source, rendered in zip(metadata_list, translation_metadata_list)
                 if not source.get("_cache_hit")]
        if not fresh:
            return None, translation_metadata_list
        task = asyncio.create_task(
            self.metadata_translator.translate_metadata_list(
                fresh,
                event_context=self._event_context(event),
            )
        )
        return task, translation_metadata_list

    async def _cancel_background_task(
        self, task: Optional[asyncio.Task], label: str
    ) -> None:
        """结束并观察后台任务，避免解析结束后遗留发送或未处理异常。"""
        if task is None:
            return
        if not task.done():
            task.cancel()
        result, = await asyncio.gather(task, return_exceptions=True)
        if isinstance(result, Exception):
            self.logger.warning(f"{label}任务失败: {result}")

    async def _build_translation_nodes_after_task(
        self,
        task,
        translation_metadata_list,
    ):
        if task is None:
            return build_translation_nodes_for_all(translation_metadata_list) if translation_metadata_list else []
        try:
            await task
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.logger.warning(f"等待翻译任务失败，跳过翻译节点: {e}")
            return []
        return build_translation_nodes_for_all(translation_metadata_list)

    async def _render_text_to_images(self, text: str, cfg, **layout) -> list[str]:
        """按当前渲染配置将文本绘制为图片，返回按页排列的本地路径。"""
        cache_root = str(cfg.download.cache_dir or "").strip()
        if cache_root:
            image_dir = Path(cache_root).resolve() / "rendered_text"
        else:
            image_dir = Path(tempfile.gettempdir()).resolve() / "astrbot_media_parser"
        image_path = image_dir / f"metadata_{uuid.uuid4().hex}.png"
        proxy = getattr(cfg, "proxy", None)
        return await render_text_metadata_images(
            text,
            str(image_path),
            style=cfg.message.text_metadata.render_style,
            font_family=cfg.message.text_metadata.render_font_family,
            font_size=getattr(
                cfg.message.text_metadata,
                "render_font_size",
                24,
            ),
            line_spacing=getattr(cfg.message.text_metadata, "render_line_spacing", 1.55),
            paragraph_spacing=getattr(
                cfg.message.text_metadata,
                "render_paragraph_spacing",
                0.5,
            ),
            paginate=getattr(cfg.message.text_metadata, "render_paginate", False),
            font_proxy_url=proxy.font_proxy_url() if proxy else "",
            **layout,
        )

    @staticmethod
    async def _rendered_image_references(paths, cfg, prefer_local_images=False) -> tuple[list[str], bool]:
        """为渲染图片登记文件 Token，登记失败时沿用本地路径。"""
        references: list[str] = []
        registered = False
        for path in paths:
            token_url = None
            if cfg.relay.enabled and not prefer_local_images:
                token_url = await register_file_with_token_service(
                    path,
                    cfg.relay.callback_api_base,
                    cfg.relay.file_token_ttl,
                )
            references.append(token_url or path)
            registered = registered or bool(token_url)
        return references, registered

    async def _render_text_groups(self, groups, cfg, comments) -> list[str]:
        """合图和分区共用节点顺序，保留真实评论字段与普通文本回退。"""
        if comments and any(id(node) in comments for group in groups for node in group):
            blocks = text_card_blocks(groups, comments)
            return await self._render_text_to_images("", cfg, blocks=tuple(blocks)) if blocks else []
        text = collect_text_metadata(groups)
        return await self._render_text_to_images(text, cfg) if text else []

    async def _render_nodes_in_place(
        self,
        link_nodes: list,
        build_result,
        cfg,
        section_starts=(),
        link_meta=None,
        prefer_local_images=False,
        comments=None,
    ) -> bool:
        """将节点列表中的连续文本节点在原位置渲染为图片。

        连续文本遇到分区起点时另起一段；任一段渲染失败时整组保留原文本，
        避免图文混杂两种展示方式。

        Returns:
            是否为渲染图片登记了文件 Token。
        """
        section_start_ids = {id(node) for node in section_starts}
        runs: list[tuple[int, int]] = []
        start = None
        for index, node in enumerate([*link_nodes, None]):
            if start is not None and (
                not isinstance(node, Plain) or id(node) in section_start_ids
            ):
                runs.append((start, index))
                start = None
            if isinstance(node, Plain) and start is None:
                start = index

        rendered_runs: list[list[str]] = []
        rendered_paths: list[str] = []
        try:
            for run_start, run_end in runs:
                nodes = link_nodes[run_start:run_end]
                paths = await self._render_text_groups([nodes], cfg, comments)
                rendered_paths.extend(paths)
                rendered_runs.append(paths)
        except asyncio.CancelledError:
            await self._run_blocking_to_completion(cleanup_files, rendered_paths)
            raise
        except (
            ImportError,
            OSError,
            RuntimeError,
            ValueError,
            asyncio.TimeoutError,
        ) as exc:
            await self._run_blocking_to_completion(cleanup_files, rendered_paths)
            self.logger.warning(f"文本分段渲染失败，保留原文本节点: {exc}")
            return False

        build_result.temp_files.extend(rendered_paths)
        references, registered = await self._rendered_image_references(
            rendered_paths, cfg, prefer_local_images
        )
        reference_iter = iter(references)
        text_node = link_meta.get("metadata_text_node") if link_meta else None
        rebuilt: list[Any] = []
        cursor = 0
        for (run_start, run_end), paths in zip(runs, rendered_runs):
            rebuilt.extend(link_nodes[cursor:run_start])
            run_nodes = link_nodes[run_start:run_end]
            if not paths:
                rebuilt.extend(run_nodes)
            else:
                images = []
                for path in paths:
                    reference = next(reference_iter)
                    images.append(
                        Image.fromURL(reference)
                        if reference.lower().startswith(("http://", "https://"))
                        else Image.fromFileSystem(reference)
                    )
                    if link_meta is not None:
                        link_meta.setdefault("image_files", {})[id(images[-1])] = path
                if link_meta and any(node is text_node for node in run_nodes):
                    link_meta["metadata_text_node"] = images[0]
                rebuilt.extend(images)
            cursor = run_end
        rebuilt.extend(link_nodes[cursor:])
        link_nodes[:] = rebuilt
        return registered

    async def _render_link_card(
        self, link, metadata, translations, session, build_result, cfg, sender, prefer_local_images=False,
    ) -> bool:
        """整条结果成功绘制后再替换其节点，并让每一页关联相同的原图集合。"""
        settings = cfg.message.text_metadata
        appid = metadata.get("steam_developer_appid")
        source_metadata = metadata
        if (appid and settings.render_layout == "分享卡" and not metadata.get("author_avatar_url")
                and text_metadata_field_enabled(metadata, "author")):
            name, avatar = await fetch_developer_profile(
                session, appid, cfg.proxy.address if cfg.proxy.steam_use_parse_proxy else None,
            )
            byline = metadata.get("author_name") or metadata.get("author") or ""
            if avatar and (not byline or byline.strip().casefold() == name.casefold()):
                metadata = dict(metadata, author_name=name, author_avatar_url=avatar)
        originals = dict(metadata.get("original_image_paths") or {})

        async def fetch_picture(candidates):
            path, original = await self.download_manager.download_card_picture(
                session, candidates, metadata, cfg.proxy.address,
            )
            if path:
                build_result.temp_files.append(path)
            if original:
                originals[path] = original
                build_result.temp_files.append(original)
            return path

        content = await build_card_content(
            metadata, link, settings, cfg.download.max_video_size_mb, translations, fetch_picture,
        )
        if not content.blocks and content.header and not (content.header.author or content.header.timestamp):
            return False
        embedded = []
        links = []
        if (content.header and sender and sender.originals and settings.link_keyword
                and text_metadata_field_enabled(metadata, "description")):
            body = metadata.get("desc") or ""
            if link["inline_images"]:
                body = "\n".join(str(block.get("text") or "")
                                 for block in metadata.get("content_blocks") or []
                                 if isinstance(block, dict) and block.get("type") == "text")
            links = collect_body_links(body)
        paths = await self._render_text_to_images(
            "", cfg, blocks=tuple(content.blocks), share=content.header, embedded=embedded,
            original_keyword=settings.original_keyword if content.header and sender and sender.originals else "",
            link_keyword=settings.link_keyword if links else "",
        )
        build_result.temp_files.extend(paths)
        refs, registered = await self._rendered_image_references(paths, cfg, prefer_local_images)
        pages = [MessageSender._image_from_reference(ref) for ref in refs]
        if not pages:
            raise ValueError("未生成可发送的卡片")
        link.setdefault("image_files", {}).update({id(node): path for node, path in zip(pages, paths)})
        if sender and sender.originals and ((embedded and settings.original_keyword) or links):
            source_files = [originals.get(path, path) for path in embedded] if settings.original_keyword else []
            token = await self._run_blocking_to_completion(sender.originals.save, source_files, links)
            source_metadata["_card_originals"] = source_files
            source_metadata["_card_links"] = links
            for page in pages:
                sender.page_tokens[page.file] = token

        remaining = [node for node in link["link_nodes"] if id(node) not in content.consumed]
        if content.header and not link["inline_images"]:
            # 单独输出的原图与卡片分页分别分组，保持各自的阅读顺序。
            link["separate_gallery_ids"] = {
                id(node) for node in link["image_nodes"].values() if id(node) not in content.consumed
            }
        link["link_nodes"][:] = [*pages, *remaining]
        link["metadata_text_node"] = pages[0]
        link["preserve_order"] = True
        if not settings.render_separate_sections:
            translations.clear()
        return registered

    async def _render_text_metadata_output(
        self, build_result, cfg, metadata_list, session, sender, prefer_local_images=False,
    ) -> bool:
        """逐链接排版，避免不同平台的正文或译文被合成同一张卡片。"""
        settings = cfg.message.text_metadata
        if not settings.render_to_image:
            return False

        separate = settings.render_separate_sections
        relay_registered = False
        for link in build_result.link_metadata:
            metadata = metadata_list[link["metadata_index"]]
            nodes = link["link_nodes"]
            translations = link["translations"]
            before = [*nodes, *translations]
            card = metadata.get("_cache_card") if metadata.get("_cache_hit") else None
            if card:
                try:
                    refs, registered = await self._rendered_image_references(card["pages"], cfg, prefer_local_images)
                    pages = [MessageSender._image_from_reference(ref) for ref in refs]
                    if sender and sender.originals and card["indexed"]:
                        token = await self._run_blocking_to_completion(
                            sender.originals.save, card["originals"], card["body_links"],
                        )
                        for index in card["indexed"]:
                            sender.page_tokens[pages[index].file] = token
                    restore_layout(link, before, card, pages)
                    relay_registered |= registered
                    continue
                except (OSError, IndexError, KeyError, ValueError, TypeError) as exc:
                    logger.warning(f"复用卡片失败，重新排版（{type(exc).__name__}）")
            comments = comment_node_blocks(link, metadata)
            if (not metadata.get("error") and metadata.get("_enable_text_metadata", True)
                    and (settings.render_layout == "分享卡" or link["inline_images"])):
                try:
                    registered = await self._render_link_card(
                        link, metadata, translations, session, build_result, cfg, sender, prefer_local_images,
                    )
                    relay_registered |= registered
                    if not separate:
                        remember_layout(link, before, metadata, sender)
                        continue
                except (ImportError, OSError, RuntimeError, ValueError, asyncio.TimeoutError) as exc:
                    self.logger.warning(f"图文渲染失败，保留配图并使用文字版式：{exc}")

            if separate or link["preserve_order"]:
                relay_registered |= await self._render_nodes_in_place(
                    nodes, build_result, cfg, link["section_starts"] if separate else (),
                    link, prefer_local_images, comments,
                )
                if translations:
                    relay_registered |= await self._render_nodes_in_place(
                        translations, build_result, cfg, link_meta=link, prefer_local_images=prefer_local_images,
                    )
                remember_layout(link, before, metadata, sender)
                continue

            try:
                paths = await self._render_text_groups([nodes, translations], cfg, comments)
                build_result.temp_files.extend(paths)
                if not paths:
                    continue
                refs, registered = await self._rendered_image_references(paths, cfg, prefer_local_images)
                relay_registered |= registered
                pages = [MessageSender._image_from_reference(ref) for ref in refs]
            except (ImportError, OSError, RuntimeError, ValueError, asyncio.TimeoutError) as exc:
                self.logger.warning(f"文字卡渲染失败，保留原文：{exc}")
                continue
            if pages:
                # 渲染成功后再去掉原文。独立图集和文字卡分页分别分组。
                link.setdefault("image_files", {}).update({id(node): path for node, path in zip(pages, paths)})
                strip_text_metadata_nodes([nodes], [translations])
                link["separate_gallery_ids"] = {id(node) for node in nodes if isinstance(node, Image)}
                nodes[:0] = pages
                link["metadata_text_node"] = pages[0]
                link["preserve_order"] = True
                remember_layout(link, before, metadata, sender)
        return relay_registered

    def _metadata_has_output_candidate(self, metadata: Dict[str, Any]) -> bool:
        """判断 metadata 在当前输出策略下是否可能构建出节点。"""
        if metadata.get("error"):
            return True

        text_enabled = bool(metadata.get("_enable_text_metadata", True))
        rich_enabled = bool(metadata.get("_enable_rich_media", True))
        has_media = any(
            metadata.get(key)
            for key in ("video_urls", "image_urls", "audio_urls", "readme_url")
        )
        has_text = (
            self._has_text_metadata(metadata)
            or bool(metadata.get("access_message"))
            or bool(metadata.get("hot_comments"))
        )
        if (rich_enabled and has_media) or (text_enabled and has_text):
            return True
        if not text_enabled:
            # 仅富媒体且没有媒体地址时，仍可能有需要发送的访问或失败提示。
            return rich_enabled and build_text_node(metadata, enable_text_metadata=False) is not None
        if metadata.get("repository_snapshot") and self.config_manager.message.text_metadata.show_summary:
            return True
        return (self.content_summarizer.selected_type(metadata) is not None
                or self.video_summarizer.selected(metadata))

    @staticmethod
    def _collect_metadata_files(metadata_list) -> list[str]:
        files: list[str] = []
        seen = set()
        for metadata in metadata_list:
            paths = [*(metadata.get("file_paths") or []), *(metadata.get("original_image_paths") or {}).values()]
            for path in paths:
                path_text = str(path or "").strip()
                if path_text and path_text not in seen:
                    seen.add(path_text)
                    files.append(path_text)
        return files

    @staticmethod
    def _unique_files(*groups) -> list[str]:
        files: list[str] = []
        seen = set()
        for group in groups:
            for path in group or []:
                path_text = str(path or "").strip()
                if path_text and path_text not in seen:
                    seen.add(path_text)
                    files.append(path_text)
        return files

    # 表情回应参考 Acacia 的 astrbot_plugin_link_resolver，并适配本项目配置与 OneBot 接口。
    # 来源：https://github.com/vacacia/astrbot_plugin_link_resolver（AGPL-3.0）。
    @staticmethod
    def _extract_reaction_message_id(event: AstrMessageEvent) -> Optional[int]:
        """优先从原始事件读取协议消息 ID，兼容卡片消息。"""
        raw = getattr(event.message_obj, "raw_message", None)
        raw_id = (
            raw.get("message_id")
            if isinstance(raw, dict)
            else getattr(raw, "message_id", None)
        )
        for value in (raw_id, getattr(event.message_obj, "message_id", None)):
            if value is None or isinstance(value, bool):
                continue
            try:
                message_id = int(value)
            except (OverflowError, TypeError, ValueError):
                continue
            if message_id != 0:
                return message_id
        return None

    async def _send_reaction_emoji(self, event: AstrMessageEvent) -> None:
        """对开始处理的 OneBot 群消息添加表情，失败时继续解析。"""
        reaction = self.config_manager.message.reaction
        if (
            not reaction.enabled
            or not reaction.emoji_ids
            or event.get_platform_name() != "aiocqhttp"
            or not event.get_group_id()
        ):
            return
        bot = getattr(event, "bot", None)
        if bot is None or not callable(getattr(bot, "call_action", None)):
            return
        message_id = self._extract_reaction_message_id(event)
        if message_id is None:
            self.logger.debug("表情回应跳过：无法获取协议消息 ID")
            return

        self_id = str(event.get_self_id() or "").strip()
        if not self_id:
            self.logger.debug("表情回应跳过：无法获取机器人 ID")
            return

        from aiocqhttp.exceptions import Error as OneBotError

        emoji_ids = (
            list(reaction.emoji_ids)
            if reaction.strategy == "依次回应"
            else [choice(reaction.emoji_ids)]
        )
        for index, emoji_id in enumerate(emoji_ids):
            if index:
                await asyncio.sleep(0.5)
            try:
                await asyncio.wait_for(
                    bot.call_action(
                        "set_msg_emoji_like",
                        message_id=message_id,
                        self_id=self_id,
                        emoji_id=str(emoji_id),
                        set=True,
                    ),
                    timeout=5.0,
                )
            except asyncio.CancelledError:
                raise
            except (
                OneBotError, asyncio.TimeoutError, OSError, RuntimeError, TypeError, ValueError
            ) as exc:
                self.logger.warning(
                    f"表情回应失败：表情 ID={emoji_id}，{type(exc).__name__}: {exc}"
                )
                return

    async def _send_opening_message(
        self,
        event: AstrMessageEvent,
        content: str,
        link: str,
    ) -> bool:
        """每次通过过滤的解析请求只发送一次开场语。"""
        if not self.config_manager.message.opening.enabled:
            if self.config_manager.admin.debug_active:
                self.logger.debug(f"开场语未发送，配置已关闭: {link}")
            return False
        msg_text = str(content or "").strip()
        if not msg_text:
            if self.config_manager.admin.debug_active:
                self.logger.debug(f"开场语未发送，内容为空: {link}")
            return False
        try:
            await event.send(event.plain_result(msg_text))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.logger.warning(f"发送开场语失败: {link}（{type(exc).__name__}）")
            return False
        if self.config_manager.admin.debug_active:
            self.logger.debug(f"已为解析链接发送开场语: {link}")
        return True

    async def _process_and_send_metadata(
        self,
        *,
        event: AstrMessageEvent,
        session: aiohttp.ClientSession,
        metadata_list,
        cfg,
        quote_source_message_id: str,
        zip_requested: bool,
        translation_task,
        translation_metadata_list,
        trace: ParseTrace,
        turn: Optional[asyncio.Event] = None,
        batch=None,
        card_title_matched: bool = False,
    ) -> None:
        """下载、构建和发送结果，并统一管理任务及文件生命周期。"""
        async with self._cache_cleanup_lock:
            self._active_media_flows += 1
        opening_sent = False
        archive_path = ""
        archive_sent = False
        build_result = None
        processed_metadata_list = metadata_list
        relay_registered = False
        sender = self.message_sender
        prefer_local_images = bool(cfg.download.shared_image_dir and event.get_platform_name() == "aiocqhttp")
        settings = cfg.message.text_metadata
        if (not zip_requested and getattr(settings, "render_to_image", False)
                and (getattr(settings, "original_keyword", "") or
                     (settings.render_layout == "分享卡" and settings.link_keyword)) and cfg.download.cache_dir):
            sender = MessageSender(
                OriginalImages(cfg.download.cache_dir, self._original_scope(event)),
                shared_images=self.message_sender.shared_images,
                inline_video_lock=self.message_sender.inline_video_lock,
            )

        try:
            opening_lock = asyncio.Lock()
            opening_text = (
                cfg.message.opening.archive_content
                if zip_requested
                else cfg.message.opening.content
            )

            async def send_opening_once() -> None:
                nonlocal opening_sent
                if not cfg.message.opening.enabled:
                    return
                async with opening_lock:
                    if opening_sent:
                        return
                    opening_sent = await self._send_opening_message(
                        event,
                        opening_text,
                        "ZIP归档",
                    )

            should_process_rich_media = any(
                bool(metadata.get("_enable_rich_media", True)) and not metadata.get("_cache_hit")
                for metadata in metadata_list
            )
            if should_process_rich_media:
                trace.step("下载媒体")

                async def process_single(metadata: Dict[str, Any]):
                    if metadata.get("_cache_hit") or metadata.get("error") or not metadata.get(
                        "_enable_rich_media", True
                    ):
                        return metadata
                    try:
                        return await self.download_manager.process_metadata(
                            session,
                            metadata,
                            proxy_addr=cfg.proxy.address,
                            on_sendable_media=(
                                send_opening_once if zip_requested else None
                            ),
                            video_cover_only=(False if zip_requested else None),
                            keep_original_images=bool(
                                sender.originals and settings.original_keyword and metadata.get("_enable_text_metadata", True) and (
                                    settings.render_layout == "分享卡" or metadata.get("content_blocks")
                                )
                            ),
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self.logger.exception(f"[{metadata.get('platform', '')}] 处理媒体失败")
                        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
                            metadata["error"] = "下载媒体超时，请稍后重试。"
                        else:
                            metadata["error"] = f"媒体处理失败（{type(exc).__name__}）。"
                        return metadata

                processed_metadata_list = await asyncio.gather(
                    *(process_single(metadata) for metadata in metadata_list)
                )
            elif not any(row.get("_cache_hit") for row in metadata_list):
                trace.step("仅文本输出，跳过下载")

            if turn is not None:
                await turn.wait()
            trace.media_status(processed_metadata_list)

            fresh = [item for item in processed_metadata_list if not item.get("_cache_hit")]
            if fresh and cfg.translation.summary_categories - {"repository"}:
                await self.content_summarizer.apply(fresh, self._event_context(event))
            if fresh and cfg.translation.video_summary_enabled:
                await self.video_summarizer.apply(fresh, self._event_context(event))

            async def cache_results(indices):
                if not batch or not self.results.enabled:
                    return
                saved = 0
                for idx in indices:
                    item = processed_metadata_list[idx]
                    translated = translation_metadata_list[idx] if idx < len(translation_metadata_list) else None
                    saved += await self.results.store(batch, item, translated)
                if saved:
                    trace.step("已保存解析结果", f"{saved} 条，保留 {self.results.seconds} 秒")

            if zip_requested:
                trace.step("生成归档")
                await send_opening_once()
                await self._build_translation_nodes_after_task(
                    translation_task,
                    translation_metadata_list,
                )
                await cache_results(range(len(processed_metadata_list)))
                archive_task = asyncio.create_task(
                    asyncio.to_thread(
                        build_zip_archive,
                        processed_metadata_list,
                        translated_metadata_list=translation_metadata_list,
                        output_dir=cfg.download.cache_dir,
                        max_total_bytes=int(
                            cfg.message.archive.max_total_size_mb * 1024 * 1024
                        ),
                    )
                )
                (
                    archive_path,
                    archive_cancellation,
                ) = await self._wait_for_task_completion(archive_task)
                if archive_cancellation is not None:
                    await self._run_blocking_to_completion(
                        cleanup_zip_archive,
                        archive_path,
                    )
                    archive_path = ""
                    raise archive_cancellation
                trace.step("发送归档")
                await self.message_sender.send_zip_result(event, archive_path)
                archive_sent = True
                trace.status, trace.target = "success", ""
                trace.outcome = "归档已发送"
                if cfg.admin.debug_active:
                    self.logger.debug("ZIP归档发送完成")
                return

            trace.step("构建消息")
            if cfg.relay.enabled:
                for metadata in processed_metadata_list:
                    if not metadata.get("_enable_rich_media", True):
                        continue
                    await register_files_with_token_service(
                        metadata,
                        cfg.relay.callback_api_base,
                        cfg.relay.file_token_ttl,
                        prefer_local_images=prefer_local_images,
                    )
                relay_registered = any(
                    bool(metadata.get("use_file_token_service"))
                    for metadata in processed_metadata_list
                )

            translation_nodes = await self._build_translation_nodes_after_task(
                translation_task, translation_metadata_list,
            )
            build_result = build_all_nodes(
                processed_metadata_list,
                cfg.download.large_video_threshold_mb,
                cfg.download.max_video_size_mb,
                True,
                True,
                audio_send_mode=cfg.message.media_display.audio_send_mode,
                interleave_images=(cfg.message.media_display.interleave_images or settings.render_to_image),
                translation_nodes=translation_nodes,
            )

            if not build_result.link_metadata:
                trace.status, trace.target = "warning", "message"
                trace.outcome = "没有可发送的内容，请检查下载状态和输出设置"
                await event.send(
                    event.plain_result(
                        "解析完成，但没有可发送的内容，可能是下载失败或媒体不可访问。"
                    )
                )
                return

            if card_title_matched:
                # 与可发送结果共用节点队列，提示失败不阻断其他节点的发送。
                for meta in build_result.link_metadata:
                    if meta["link_nodes"]:
                        notice = Plain("按卡片标题搜索匹配：")
                        meta["link_nodes"].insert(0, notice)
                        section_starts = meta.get("section_starts", [])
                        text_node = meta.get("metadata_text_node")
                        if section_starts and section_starts[0] is text_node:
                            section_starts[0] = notice
                        meta["metadata_text_node"] = notice
                        break

            relay_registered |= await self._render_text_metadata_output(
                build_result, cfg, processed_metadata_list, session, sender, prefer_local_images,
            )
            await cache_results(link["metadata_index"] for link in build_result.link_metadata)
            trace.step("发送结果", f"{len(build_result.link_metadata)} 条解析结果")
            failed_sends = await sender.send_results(
                event,
                build_result.link_metadata,
                aggregation=cfg.message.aggregation,
                video_send_mode=cfg.message.media_display.video_send_mode,
                onebot_video_transport=cfg.message.media_display.onebot_video_transport,
                image_send_mode=cfg.message.media_display.image_send_mode,
                quote_message_id=quote_source_message_id if settings.quote_user_message else "",
                forward_video_limit_mb=cfg.message.media_display.forward_video_limit_mb,
                onebot_video_timeout_seconds=cfg.download.onebot_video_timeout_seconds,
                trace=trace,
                retry_book=self.retries if cfg.message.retry.minutes else None,
            )
            trace.delivery_status(processed_metadata_list, failed_sends)
        except MessageDeliveryError as exc:
            trace.status, trace.target = "error", trace.send_target
            trace.outcome = str(exc).partition("\n")[0]
            try:
                detail = str(exc).rstrip("。")
                await asyncio.wait_for(event.send(event.plain_result(f"未能确认解析结果送达。{detail}。")), 10)
            except Exception as notify_error:
                self.logger.warning(f"发送失败提示失败（{type(notify_error).__name__}）")
        except ArchiveSizeLimitError as exc:
            trace.status, trace.target = "error", "message.archive.max_total_size_mb"
            trace.outcome = "归档大小超限"
            self.logger.warning(f"拒绝创建超出预算的ZIP归档: {exc}")
            try:
                await event.send(event.plain_result(f"无法创建ZIP：{exc}"))
            except Exception as notify_error:
                self.logger.warning(f"发送归档超限提示失败: {notify_error}")
        except Exception as exc:
            if turn is not None:
                await turn.wait()
            self.logger.exception(f"处理或发送解析结果失败: {exc}")
            try:
                await event.send(
                    event.plain_result("解析结果处理或发送失败，请稍后重试。")
                )
            except Exception as notify_error:
                self.logger.warning(f"发送失败提示失败: {notify_error}")
            raise
        finally:
            try:
                if archive_path:
                    if archive_sent:
                        # AstrBot 的 File 组件可能在 send 返回后才通过 Token
                        # 拉取本地文件，因此在发送后保留文件。
                        self._schedule_delayed_cleanup(
                            [archive_path],
                            Config.FILE_SEND_GRACE_SECONDS,
                        )
                    else:
                        await self._run_blocking_to_completion(
                            cleanup_zip_archive,
                            archive_path,
                        )

                build_temp_files = build_result.temp_files if build_result else []
                build_video_files = build_result.video_files if build_result else []
                all_files = self._unique_files(
                    self._collect_metadata_files(processed_metadata_list),
                    build_temp_files,
                    build_video_files,
                )
                all_files = [path for path in all_files if not self.results.owns(path)]
                if all_files:
                    has_audio_files = bool(
                        not zip_requested and build_result is not None
                        and cfg.message.media_display.audio_send_mode == "文件"
                        and any(
                            any((metadata.get("file_paths") or [])[
                                len(metadata.get("video_urls") or [])
                                + len(metadata.get("image_urls") or []):
                            ])
                            for metadata in processed_metadata_list
                        )
                    )
                    # 协议端可能在 send 返回后才打开视频或音频。按同一目录最长有效期回收。
                    needs_grace = has_audio_files or bool(build_video_files)
                    if not zip_requested and (relay_registered or needs_grace):
                        delay = max(
                            Config.FILE_SEND_GRACE_SECONDS if needs_grace else 0,
                            cfg.relay.file_token_ttl if relay_registered else 0,
                        )
                        self._schedule_delayed_cleanup(all_files, delay)
                    else:
                        await self._run_blocking_to_completion(
                            cleanup_files,
                            all_files,
                        )
            finally:
                self._active_media_flows = max(
                    0,
                    self._active_media_flows - 1,
                )

    @staticmethod
    def _original_scope(event: AstrMessageEvent) -> str:
        """用实际群聊或私聊标识隔离原图，不受群内按成员分隔模型会话的影响。"""
        group = event.get_group_id()
        target = f"群:{group}" if group else event.unified_msg_origin
        platform = getattr(event, "get_platform_id", event.get_platform_name)()
        return f"{platform}:{event.get_self_id()}:{target}"

    async def _send_quoted_originals(self, event: AstrMessageEvent, reply: Reply, cfg, *, links: bool = False) -> bool:
        """查找当前会话中被引用结果的原图或正文链接。"""
        if not cfg.download.cache_dir:
            return False
        store = OriginalImages(cfg.download.cache_dir, self._original_scope(event))
        author = str(reply.sender_id or "")
        own_id = str(event.get_self_id())
        quoted_text = ""
        if author in ("", "0", own_id):
            quoted_text = "\n".join([reply.message_str or "", *(
                node.text for node in reply.chain or [] if isinstance(node, Plain)
            )])
        async with self._cache_cleanup_lock:
            self._active_media_flows += 1
        try:
            message_id = str(reply.id or "")
            if links:
                entries = await asyncio.to_thread(store.find_links, message_id, quoted_text)
                if entries:
                    await self.message_sender.send_body_links(event, entries)
                    return True
                files = []
            else:
                files = await asyncio.to_thread(
                    store.find, message_id, quoted_text,
                    max(Config.FILE_SEND_GRACE_SECONDS, cfg.relay.file_token_ttl if cfg.relay.enabled else 0),
                )
            if not files:
                if not cfg.message.text_metadata.render_to_image or author not in ("", "0", own_id):
                    return False
                if (cfg.trigger.reply_trigger and cfg.trigger.has_keyword(event.message_str or "")
                        and author in ("", "0") and self._try_extract_reply_links(event)[0]):
                    return False
                kind = "正文链接" if links else "原图"
                await event.send(event.plain_result(f"这条引用没有可取回的{kind}，或{kind}缓存已过期。"))
                return True
            prefer_local_images = bool(cfg.download.shared_image_dir and event.get_platform_name() == "aiocqhttp")
            references, _ = await self._rendered_image_references(files, cfg, prefer_local_images)
            images = [MessageSender._image_from_reference(ref) for ref in references]
            await self.message_sender.send_original_images(
                event, images, image_send_mode=cfg.message.media_display.image_send_mode,
            )
            return True
        finally:
            self._active_media_flows -= 1

    async def _retry_quoted_media(self, event, reply, kind: str, trace: ParseTrace) -> None:
        """领取属于原会话的明确拒绝项，不再解析分享链接。"""
        trace.consider("", force=True)
        await trace.begin_output(force=True)
        label = "视频" if kind == "video" else "图片"
        trace.step("检查补发记录", label)
        cfg = self.config_manager
        quoted = reply.message_str or getattr(reply, "text", "") or "\n".join(
            node.text for node in reply.chain or [] if isinstance(node, Plain)
        )
        async with self._cache_cleanup_lock:
            ticket, message = self.retries.claim(event, reply, kind, quoted)
            if ticket:
                self._active_media_flows += 1
        if not ticket:
            trace.target, trace.outcome = "message.retry", message
            await event.send(event.plain_result(message))
            return
        total = len(ticket.claimed)
        pending = list(ticket.claimed)
        rejected = []
        sent = missing = unknown = 0
        try:
            grace = max(Config.FILE_SEND_GRACE_SECONDS, cfg.relay.file_token_ttl if cfg.relay.enabled else 0)
            await asyncio.to_thread(self.retries.extend_delivery, ticket, grace)
            while pending:
                item = pending[0]
                trace.step(f"补发{label}", f"{total - len(pending) + 1}/{total}")
                if not Path(item.path).is_file():
                    missing += 1
                    pending.pop(0)
                    continue
                url = ""
                if cfg.relay.enabled and not (kind == "image" and cfg.download.shared_image_dir
                                               and event.get_platform_name() == "aiocqhttp"):
                    url = await register_file_with_token_service(
                        item.path, cfg.relay.callback_api_base, cfg.relay.file_token_ttl,
                    ) or ""
                pending.pop(0)
                try:
                    result = await self.message_sender.retry_file(event, item, url, cfg, trace)
                except Exception as exc:
                    logger.warning(f"补发回执不明（{type(exc).__name__}）")
                    result = "unknown"
                if result == "sent":
                    sent += 1
                elif result == "rejected":
                    rejected.append(item)
                elif result == "skipped":
                    missing += 1
                else:
                    unknown += 1
        finally:
            self.retries.finish(ticket, [*rejected, *pending])
            self._active_media_flows -= 1
        parts = [f"{label}补发成功 {sent}/{total}"]
        if rejected:
            parts.append(f"协议端拒绝 {len(rejected)} 项")
        if missing:
            parts.append(f"缓存已失效或不可发送 {missing} 项，请重新解析")
        if unknown:
            parts.append(f"未确认送达 {unknown} 项，请先核对聊天记录")
        trace.outcome = "，".join(parts)
        trace.status = "success" if sent == total else "error"
        trace.target = "" if sent == total else "message.retry"
        if not trace.chat or sent != total:
            await event.send(event.plain_result(trace.outcome))

    async def _handle_clean_cache(self, event: AstrMessageEvent):
        cache_dir = self.download_manager.cache_dir
        if not cache_dir:
            await event.send(event.plain_result("未配置媒体文件缓存目录"))
            return

        busy = False
        cleanup_result = None
        cleanup_error = None
        async with self._cache_cleanup_lock:
            if self._active_media_flows or self.results.pending:
                busy = True
            else:
                try:
                    cleanup_result = await self._run_blocking_to_completion(
                        cleanup_marked_in,
                        cache_dir,
                    )
                    self.retries.tickets.clear()
                    self.results.clear()
                except Exception as exc:
                    cleanup_error = exc
                    logger.warning(f"管理员清理缓存失败: {exc}")

        if busy:
            await event.send(
                event.plain_result("当前仍有媒体正在处理，请稍后再清理缓存。")
            )
            return
        if cleanup_error is not None:
            await event.send(event.plain_result(f"清理失败: {cleanup_error}"))
            return

        subdirs_cleaned, files_cleaned, failed_subdirs = cleanup_result
        if failed_subdirs:
            msg = (
                "缓存清理部分完成: "
                f"已清理 {subdirs_cleaned} 个媒体子目录、{files_cleaned} 个文件，"
                f"{failed_subdirs} 个子目录失败；请检查日志和文件权限。"
            )
        else:
            msg = (
                f"缓存清理完成: {subdirs_cleaned} 个媒体子目录, {files_cleaned} 个文件"
            )
        await event.send(event.plain_result(msg))
        sender_id = str(event.get_sender_id() or "").strip()
        logger.info(
            f"管理员 {sender_id} 主动清理缓存: "
            f"{cache_dir}, {subdirs_cleaned} 个子目录, "
            f"{files_cleaned} 个文件, {failed_subdirs} 个失败"
        )

    # ── 主事件处理 ──────────────────────────────────────

    @filter.event_message_type(EventMessageType.ALL)
    async def auto_parse(self, event: AstrMessageEvent):
        async with ParseTrace(event, self.config_manager.admin, self.panel.history, self.panel.live) as trace:
            await self._handle_message(event, trace)

    async def _handle_message(self, event: AstrMessageEvent, trace: ParseTrace) -> None:
        self._start_expired_cache_cleanup()
        cfg = self.config_manager
        self.admin_cookie_assist.try_update_admin_origin(event)

        is_private = event.is_private_chat()
        sender_id = event.get_sender_id()
        group_id = None if is_private else event.get_group_id()

        self_id = str(event.get_self_id() or "").strip()
        if self_id and str(sender_id or "").strip() == self_id:
            trace.outcome = "忽略机器人自己的消息"
            return

        if not cfg.permission.check(is_private, sender_id, group_id):
            trace.consider(event.message_str or "")
            trace.target = "permissions"
            trace.outcome = "权限检查未通过，请检查用户和群组名单"
            return

        original_message_text = event.message_str or getattr(event.message_obj, "message_str", "") or ""
        quote_source_message_id = str(
            getattr(event.message_obj, "message_id", "") or ""
        ).strip()

        clean_kw = cfg.admin.clean_cache_keyword
        if clean_kw and original_message_text.strip() == clean_kw:
            if (
                is_private
                and cfg.permission.admin_id
                and str(sender_id or "").strip() == cfg.permission.admin_id
            ):
                await self._handle_clean_cache(event)
            return

        if await self.admin_cookie_assist.handle_admin_command(
            event, self.bilibili_auth_runtime
        ):
            return

        original_kw = cfg.message.text_metadata.original_keyword
        link_kw = cfg.message.text_metadata.link_keyword
        command = original_message_text.strip()
        retry = cfg.message.retry
        if command and retry.minutes and command in (retry.video, retry.image):
            reply = next((node for node in event.get_messages() or [] if isinstance(node, Reply)), None)
            if reply is not None:
                kind = "video" if command == retry.video else "image"
                await self._retry_quoted_media(event, reply, kind, trace)
            else:
                await event.send(event.plain_result("请引用机器人发出的补发提示，再发送补发关键词。"))
            return
        if command and command in (original_kw, link_kw):
            reply = next((node for node in event.get_messages() if isinstance(node, Reply)), None)
            if reply is not None and await self._send_quoted_originals(event, reply, cfg, links=command == link_kw):
                return

        zip_command = cfg.message.archive.command
        zip_requested = bool(
            zip_command and original_message_text.strip() == zip_command
        )
        components = event.get_messages() or []
        raw = getattr(event.message_obj, "raw_message", None)
        parse_text = self._message_with_cards(components, original_message_text, raw)
        trace.step("检查触发条件", f"消息段 {len(components)} 个，已启用 {len(self.parser_manager.parsers)} 个解析器")
        explicit = command in cfg.trigger.keywords or (
            cfg.trigger.has_keyword(command) and any(isinstance(comp, Reply) for comp in components)
        )
        trace.consider(parse_text, force=zip_requested or explicit or has_share_card(components, raw))
        if trace.chat and trace.interested:
            await trace.begin_output(force=True)
        if not cfg.parser_output.has_any_output():
            trace.outcome = "所有平台均已关闭"
            return

        card_title_matched = False
        if zip_requested:
            trace.step("识别归档引用")
            links_with_parser, reply_message_id = self._try_extract_reply_links(event)
            if reply_message_id:
                quote_source_message_id = reply_message_id
            links_with_parser = self._filter_links_by_output(links_with_parser)
            if not links_with_parser:
                trace.outcome = "引用消息中没有可解析链接"
                await event.send(
                    event.plain_result("请引用包含可解析链接的消息后再发送归档命令。")
                )
                return
        else:
            if not cfg.trigger.should_parse(original_message_text or parse_text):
                trace.target = "trigger.auto_parse"
                trace.outcome = "自动解析已关闭且未命中触发关键词"
                await self.admin_cookie_assist.handle_admin_reply(event, self.bilibili_auth_runtime)
                return
            trace.step("识别链接")
            links_with_parser = self.parser_manager.extract_all_links(parse_text)
            found_direct_links = bool(links_with_parser)
            if found_direct_links:
                links_with_parser = self._filter_links_by_output(links_with_parser)
                if not links_with_parser:
                    trace.outcome = "对应平台没有开启输出内容"
                    return

            if not links_with_parser:
                links_with_parser = await self._try_extract_qqofficial_bilibili_links(event)
                card_title_matched = bool(links_with_parser)

            if not links_with_parser:
                if cfg.trigger.reply_trigger and cfg.trigger.has_keyword(
                    original_message_text
                ):
                    links_with_parser, reply_message_id = self._try_extract_reply_links(
                        event
                    )
                    if reply_message_id:
                        quote_source_message_id = reply_message_id
                    links_with_parser = self._filter_links_by_output(links_with_parser)
                    if links_with_parser and cfg.admin.debug_active:
                        self.logger.debug(
                            f"通过回复触发解析，提取到 {len(links_with_parser)} 个链接"
                        )
                if not links_with_parser:
                    trace.outcome = (
                        "未匹配到已开启平台的链接，请检查链接格式和平台开关"
                        if parse_text or trace.started else "没有可识别的正文或分享卡片"
                    )
                    await self.admin_cookie_assist.handle_admin_reply(
                        event, self.bilibili_auth_runtime
                    )
                    return

        await trace.begin_output(force=True)
        trace.platforms = list(dict.fromkeys(parser.name for _, parser in links_with_parser))
        trace.step("识别完成", f"{len(links_with_parser)} 条链接")
        # 先检查触发条件、权限和平台开关，再领取作品。模型输出按会话隔离。
        namespace = ":zip" if zip_requested else ":chat"
        if cfg.translation.enabled or cfg.translation.summary_categories or cfg.translation.video_summary_enabled:
            namespace += ":" + self._original_scope(event)
        async with self._cache_cleanup_lock:
            batch = await self.results.begin(links_with_parser, namespace)
        try:
            if batch.busy:
                await self._notify_processing(event, trace, batch)
            if not batch.links:
                return
            await self._handle_batch(
                event, trace, batch, cfg, parse_text, quote_source_message_id, zip_requested, card_title_matched,
            )
        finally:
            batch.release()

    @staticmethod
    async def _notify_processing(event, trace, batch):
        trace.target, trace.outcome = "", "已在解析，请稍后。"
        if not batch.notified:
            batch.notified = True
            await event.send(event.plain_result(trace.outcome))

    async def _handle_batch(
        self, event, trace, batch, cfg, parse_text, quote_source_message_id, zip_requested, card_title_matched,
    ):
        links_with_parser = batch.links
        if self.results.seconds and not self.results.enabled:
            trace.step("结果复用不可用", "请检查媒体缓存目录的读写权限，本次将重新解析")
        rate_limit_user_key = ParseRecordManager.build_user_key(
            event.get_platform_name(),
            event.get_sender_id(),
        )
        if self.parse_record_manager.enabled:
            fresh = [(url, parser) for url, parser in links_with_parser if url not in batch.hits]
            allowed, blocked_links = await asyncio.to_thread(
                self.parse_record_manager.filter_links,
                fresh,
                user_key=rate_limit_user_key,
                user_attempt_recorded=card_title_matched,
            )
            ready = set(batch.hits) | {url for url, _ in allowed}
            links_with_parser = [(url, parser) for url, parser in links_with_parser if url in ready]
        else:
            blocked_links = []
        if blocked_links and cfg.admin.debug_active:
            for blocked in blocked_links:
                self.logger.debug(
                    "解析频率限制跳过链接，"
                    f"解析器={blocked.parser_name}, 原因={blocked.reason}"
                )
        if not links_with_parser:
            trace.target = "parse_rate_limit"
            trace.outcome = ("你的解析请求过于频繁，请稍后再试。" if any(
                block.scope == "user" for block in blocked_links
            ) else "同一链接已达到解析次数限制，请稍后再试。")
            await event.send(event.plain_result(trace.outcome))
            return

        reaction_task = None
        needs_parse = any(url not in batch.hits for url, _ in links_with_parser)
        if needs_parse and cfg.message.reaction.enabled and cfg.message.reaction.emoji_ids:
            reaction_task = asyncio.create_task(self._send_reaction_emoji(event))
            self._reaction_tasks.add(reaction_task)
            reaction_task.add_done_callback(self._reaction_tasks.discard)
        try:
            if needs_parse and not zip_requested:
                await self._send_opening_message(
                    event, cfg.message.opening.content, links_with_parser[0][1].name,
                )

            if cfg.admin.debug_active:
                self.logger.debug(f"提取到 {len(links_with_parser)} 个可解析链接")

            trace.step("解析作品" if needs_parse else "读取已解析结果",
                       f"通过检查 {len(links_with_parser)} 条，限频 {len(blocked_links)} 条")
            timeout = aiohttp.ClientTimeout(total=Config.DEFAULT_TIMEOUT)
            # 保留媒体重定向地址中的签名编码，由 aiohttp 继续处理跳转及跨域认证。
            async with aiohttp.ClientSession(
                timeout=timeout, requote_redirect_url=False
            ) as session:
                await self._parse_and_deliver_groups(
                    event, session, trace, links_with_parser, parse_text, cfg,
                    quote_source_message_id, zip_requested, card_title_matched, batch,
                )
        finally:
            await self._cancel_background_task(reaction_task, "表情回应")

    async def _parse_and_deliver_groups(
        self, event, session, trace, links, text, cfg, quote_id, archive, card_title_matched, batch,
    ) -> None:
        """并发解析，按原文顺序判重，最多提前两组下载。仅当前组可发送。"""
        groups = delivery_groups(
            links, cfg.message.aggregation,
            onebot=event.get_platform_name() == "aiocqhttp", archive=archive,
        )
        total = len(groups)
        records = self.parse_record_manager
        reserved = {
            records.build_link_key(url, parser.name) for url, parser in links
        } if records.same_link.enabled else set()
        text_only = None if archive else {
            parser.name for _, parser in links
            if not cfg.parser_output.output_for_controller(parser.name)[1]
        }
        seen = set()
        prepared = [asyncio.Event() for _ in groups]
        turns = [asyncio.Event() for _ in groups]
        parts = [
            trace if total == 1 else trace.batch(i + 1, total, list(dict.fromkeys(p.name for _, p in group)))
            for i, group in enumerate(groups)
        ]

        async def process(index, group, part):
            try:
                # 解析器内部已有并发上限。此处的顺序屏障只约束判重与发送。
                fresh = [(url, parser) for url, parser in group if url not in batch.hits]
                items = await self.parser_manager.parse_text(
                    text, session, links_with_parser=fresh, text_only_platforms=text_only,
                ) if fresh else []
                if len(fresh) != len(group):
                    order = {url: n for n, (url, _) in enumerate(group)}
                    items.extend(batch.hits[url] for url, _ in group if url in batch.hits)
                    items.sort(key=lambda row: order.get(row.get("source_url") or row.get("url"), len(order)))
                if index:
                    await prepared[index - 1].wait()
                if index >= 3:
                    await turns[index - 2].wait()
                before = batch.busy
                resolved = await batch.resolve(items)
                if batch.busy > before:
                    await self._notify_processing(event, part, batch)
                    if not resolved:
                        return
                distinct = unique_results(resolved, seen)
                hits = sum(bool(item.get("_cache_hit")) for item in distinct)
                if hits:
                    part.step("复用已解析结果", f"{hits} 条，跳过解析、下载和模型调用")
                if items and not distinct:
                    part.status = "duplicate"
                    part.step("跳过重复作品")
                    return
                if records.same_link.enabled and distinct:
                    blocked = await asyncio.to_thread(
                        records.record_metadata_links, distinct, reserved=reserved,
                    )
                    if blocked:
                        distinct = [item for n, item in enumerate(distinct) if n not in blocked]
                        part.step("短链限频", f"已跳过 {len(blocked)} 条")
                        if not distinct:
                            part.status, part.target = "skip", "parse_rate_limit"
                            part.outcome = "短链对应的作品已触发频率限制"
                            if archive:
                                await event.send(event.plain_result("引用的作品已触发解析频率限制，请稍后再试。"))
                            return
                prepared[index].set()
                await self._deliver_group(
                    event, session, part, distinct, cfg, quote_id, archive, card_title_matched, turns[index], batch,
                )
            except Exception as exc:
                if total == 1:
                    raise
                self.logger.exception(f"第 {index + 1} 组处理失败（{type(exc).__name__}）")
                part.status, part.target = "error", "admin.debug"
                part.outcome = f"{part.phase}失败，请检查调试日志"
                part.step("单组处理失败", type(exc).__name__)
            finally:
                prepared[index].set()
                batch.finish_group(group)

        tasks = [asyncio.create_task(process(i, group, parts[i])) for i, group in enumerate(groups)]
        try:
            for part, turn, task in zip(parts, turns, tasks):
                if total > 1:
                    part.live = trace.live
                    part.publish()
                turn.set()
                await task
            if total > 1:
                trace.combine(parts)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _deliver_group(
        self, event, session, trace, metadata_list, cfg, quote_source_message_id,
        zip_requested, card_title_matched, turn, batch,
    ) -> None:
        self._trigger_bilibili_cookie_assist_if_needed()
        if not metadata_list:
            trace.status, trace.target = "warning", "platform:" + trace.platforms[0]
            trace.outcome = "解析器未返回作品，可能已跳过或暂不可用"
            if cfg.admin.debug_active:
                self.logger.debug("解析后未获得任何元数据")
            if zip_requested:
                await event.send(
                    event.plain_result("引用消息中的链接未获得可归档解析结果。")
                )
            return
        self._apply_output_flags(metadata_list)
        failures = sum(bool(item.get("error")) for item in metadata_list)
        trace.step("解析完成", f"结果 {len(metadata_list)} 条，失败 {failures} 条")
        if zip_requested:
            # 归档是独立导出能力，不继承聊天展示的仅文本/仅媒体开关。
            for metadata in metadata_list:
                metadata["_enable_text_metadata"] = True
                metadata["_enable_rich_media"] = True
                metadata["_text_metadata_fields"] = {
                    "title": True,
                    "author": True,
                    "timestamp": True,
                    "original_link": True,
                    "description": True,
                    "summary": cfg.message.text_metadata.show_summary,
                }

        has_valid_metadata = any(
            self._metadata_has_output_candidate(metadata)
            for metadata in metadata_list
        )

        if not has_valid_metadata:
            trace.target = "platform:" + trace.platforms[0]
            trace.outcome = "当前输出设置下没有可发送的内容"
            if cfg.admin.debug_active:
                self.logger.debug(
                    "解析后未获得任何有效元数据（可能是直播链接或解析失败）"
                )
            if zip_requested:
                await event.send(
                    event.plain_result("引用消息中的链接没有可归档内容。")
                )
            return

        fresh = [item for item in metadata_list if not item.get("_cache_hit")]
        if fresh and cfg.translation.repository_summary:
            await self.repository_summarizer.apply(fresh, self._event_context(event))
        translation_task, translation_metadata_list = self._start_translation_task(
            metadata_list, event
        )

        try:
            await self._process_and_send_metadata(
                event=event,
                session=session,
                metadata_list=metadata_list,
                cfg=cfg,
                quote_source_message_id=quote_source_message_id,
                zip_requested=zip_requested,
                translation_task=translation_task,
                translation_metadata_list=translation_metadata_list,
                trace=trace,
                turn=turn,
                batch=batch,
                card_title_matched=card_title_matched,
            )
        finally:
            await self._cancel_background_task(translation_task, "后台翻译")
