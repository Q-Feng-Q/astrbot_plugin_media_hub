"""一次解析、并发提示、缓存命中、过期更新和失效修复的端到端用例。"""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from astrbot.api.message_components import File, Image, Nodes, Reply
from hub_fixtures import NOTE, Chat

from astrbot_plugin_media_hub.core.storage import result_cache
from astrbot_plugin_media_hub.core.storage.cache_marker import cleanup_expired_marked_in
from astrbot_plugin_media_hub.core.storage.result_cache import ResultCache, work_key
from astrbot_plugin_media_hub.main import VideoParserPlugin

CLIP = "https://www.bilibili.com/video/BV1TG41117Ch"


class ResultReuseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.clock = result_cache.time.time()
        frozen = patch.object(result_cache, "time", SimpleNamespace(time=lambda: self.clock))
        frozen.start()
        self.addCleanup(frozen.stop)
        self.config = {
            "parsers": {"text_platforms": ["bilibili", "xiaohongshu"], "media_platforms": ["bilibili", "xiaohongshu"]},
            "message": {"opening": {"enable": False}, "packing": {"mode": "不聚合"}},
            "parse_rate_limit": {"same_link": {"max_count": 1, "window_seconds": 3600}},
        }
        self.fetch = AsyncMock(side_effect=self.parse)
        self.media = AsyncMock(side_effect=self.download)
        self.start()

    def start(self):
        self.plugin = VideoParserPlugin(SimpleNamespace(), self.config)
        self.addAsyncCleanup(self.plugin.terminate)
        original = self.plugin.results
        self.plugin.results = ResultCache(str(self.root), original.seconds, original.profile, original.grace)
        self.plugin.config_manager.download.cache_dir = str(self.root)
        self.plugin.download_manager.cache_dir = str(self.root)
        self.plugin.download_manager.process_metadata = self.media
        for parser in self.plugin.parser_manager.parsers:
            parser.parse = self.fetch

    @staticmethod
    async def parse(session, url):
        if "xhs" in url or "xiaohongshu" in url:
            return {"title": "图文作品", "url": NOTE, "resolved_url": NOTE}
        return {"url": url, "title": "测试视频", "desc": "正文", "hot_comments": [{"message": "精彩评论"}],
                "video_urls": [["https://media.example/video.mp4?sign=signed-test"]],
                "video_headers": {"Cookie": "private-test"}}

    async def download(self, session, item, **kwargs):
        if item.get("video_urls"):
            path = self.root / f"clip_{self.media.await_count}.mp4"
            path.write_bytes(b"movie")
            item.update(video_count=1, video_modes=["local"], video_sizes=[2.5], file_paths=[str(path)],
                        has_valid_media=True, use_local_files=True)
        return item

    async def deliver(self, url=CLIP, **options):
        chat = Chat(url, **options)
        await asyncio.wait_for(self.plugin.auto_parse(chat), 5)
        return chat

    def check_clip(self, chat):
        self.assertTrue(any("正文" in t for t in chat.texts), chat.texts)
        self.assertTrue(any("精彩评论" in t for t in chat.texts))
        clip, = [p for p in chat.parts if isinstance(p, File)]
        self.assertEqual(Path(clip.file_).read_bytes(), b"movie")
        self.assertEqual(clip.name, "测试视频.mp4")
        return Path(clip.file_)

    async def test_one_hour_repeat_sends_original_bundle_after_source_cleanup_and_reload(self):
        self.assertEqual(self.plugin.results.seconds, 3600)
        first = await self.deliver()
        self.check_clip(first).unlink()
        self.clock += 300
        second = await self.deliver(CLIP + "?vd_source=user-two&share_source=copy", user="200")
        self.check_clip(second)
        self.assertIn("复用已解析结果", str(self.plugin.panel.history[0]["steps"]))
        cache_file, = list(self.root.glob("result_*/result.json"))
        raw = cache_file.read_text("utf-8")
        for secret in ("signed-test", "private-test", "video_headers", "user-two", str(self.root)):
            self.assertNotIn(secret, raw)
        await self.plugin.terminate()
        self.start()
        self.clock += 3299
        self.check_clip(await self.deliver())
        self.assertEqual((self.fetch.await_count, self.media.await_count), (1, 1))
        self.clock += 2
        self.check_clip(await self.deliver())
        self.assertEqual((self.fetch.await_count, self.media.await_count), (2, 2))

    async def test_pending_has_one_notice_and_no_second_fetch(self):
        blocked = asyncio.Event()
        release = asyncio.Event()

        async def waiting(session, url):
            blocked.set()
            await release.wait()
            return await self.parse(session, url)

        self.fetch.side_effect = waiting
        first = asyncio.create_task(self.deliver())
        try:
            await asyncio.wait_for(blocked.wait(), 2)
            duplicate = await self.deliver(CLIP + "?p=1")
            self.assertEqual(duplicate.texts, ["已在解析，请稍后。"])
            self.assertEqual(self.fetch.await_count, 1)
        finally:
            release.set()
            self.check_clip(await first)
        self.check_clip(await self.deliver())
        self.assertEqual((self.fetch.await_count, self.media.await_count), (1, 1))
        self.assertFalse(self.plugin.results.pending)

    async def test_broken_cache_repaired_then_reused(self):
        await self.deliver()
        replay = self.check_clip(await self.deliver())
        replay.write_bytes(b"corrupt-size")
        self.check_clip(await self.deliver())
        self.check_clip(await self.deliver())
        self.assertEqual((self.fetch.await_count, self.media.await_count), (2, 2))

    async def test_replaced_video_and_invalid_manifest_are_not_replayed(self):
        self.check_clip(await self.deliver())
        path = self.check_clip(await self.deliver())
        modified = path.stat().st_mtime
        path.write_bytes(b"other")
        os.utime(path, (modified + 10, modified + 10))
        self.clock += 1
        self.check_clip(await self.deliver())
        repaired = self.check_clip(await self.deliver())
        self.assertNotEqual(path, repaired)
        manifest = repaired.parent / "result.json"
        data = json.loads(manifest.read_text("utf-8"))
        data["files"] = [-1]
        manifest.write_text(json.dumps(data), encoding="utf-8")
        self.check_clip(await self.deliver())
        self.assertEqual(self.fetch.await_count, 3)

    async def test_parser_failure_is_never_cached_or_locked_out(self):
        self.fetch.side_effect = asyncio.TimeoutError
        fail = await self.deliver()
        self.assertIn("超时", str(fail.texts))
        self.fetch.side_effect = self.parse
        self.check_clip(await self.deliver())
        self.assertEqual(self.fetch.await_count, 2)
        self.assertEqual(self.media.await_count, 1)

    async def test_unavailable_placeholder_does_not_pin_missing_video(self):
        self.fetch.side_effect = [{"title": "只有正文", "url": CLIP, "access_status": "unavailable",
                                   "access_message": "暂时无法播放", "video_urls": []}]
        await self.deliver()
        self.fetch.side_effect = self.parse
        self.check_clip(await self.deliver())
        self.assertEqual(self.fetch.await_count, 2)

    async def test_cancel_allows_immediate_new_request(self):
        waiting = asyncio.Event()

        async def hang(*args):
            waiting.set()
            await asyncio.Event().wait()

        self.fetch.side_effect = hang
        first = asyncio.create_task(self.deliver())
        await asyncio.wait_for(waiting.wait(), 3)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertFalse(self.plugin.results.pending)
        self.fetch.side_effect = self.parse
        self.check_clip(await self.deliver())

    async def test_merged_mixed_fresh_and_ready_preserves_input_order(self):
        await self.deliver()
        self.plugin.config_manager.message.aggregation.mode = "全部聚合"
        chat = await self.deliver(f"{NOTE} {CLIP}")
        self.assertIsInstance(chat.sent[0][0], Nodes)
        self.assertIn("图文作品", chat.texts[0])
        self.assertIn("正文", chat.texts[1])
        self.assertEqual((self.fetch.await_count, self.media.await_count), (2, 2))

    async def test_ready_first_link_replays_while_next_one_is_pending(self):
        release = asyncio.Event()
        async def wait_for_note(session, url):
            if "xiaohongshu" in url:
                await release.wait()
            return await self.parse(session, url)

        self.fetch.side_effect = wait_for_note
        original = Chat(f"{CLIP} {NOTE}")
        run = asyncio.create_task(self.plugin.auto_parse(original))
        try:
            async def first_done():
                while len(self.plugin.results.pending) != 1 or not original.sent:
                    await asyncio.sleep(0.01)
            await asyncio.wait_for(first_done(), 3)
            self.assertFalse(run.done())
            self.check_clip(await self.deliver())
            self.assertEqual((await self.deliver(NOTE)).texts, ["已在解析，请稍后。"])
            self.assertEqual(self.fetch.await_count, 2)
        finally:
            release.set()
            await asyncio.wait_for(run, 3)

    async def test_resolved_short_link_and_new_tracking_parameters_reuse_note(self):
        first = await self.deliver("https://xhslink.com/a/xy123ABC")
        self.assertIn("图文作品", first.texts[0])
        self.assertEqual(first.texts, (await self.deliver(NOTE + "?xsec_token=temporary")).texts)
        self.assertEqual(first.texts, (await self.deliver("https://xhslink.com/a/xy123ABC")).texts)
        self.assertEqual(self.fetch.await_count, 1)

    async def test_text_quote_is_rebuilt_for_current_request(self):
        await self.deliver()
        self.plugin.config_manager.message.text_metadata.quote_user_message = True
        chat = Chat(CLIP)
        chat.message_obj.message_id = 700
        await self.plugin.auto_parse(chat)
        self.assertIsInstance(chat.sent[0][0], Reply)
        self.assertEqual(str(chat.sent[0][0].id), "700")
        self.assertEqual(self.fetch.await_count, 1)

    async def test_expiry_uses_configured_duration_even_with_count_zero(self):
        self.config["parse_rate_limit"]["same_link"] = {"max_count": 0, "window_seconds": 45}
        self.start()
        await self.deliver()
        self.clock += 44
        self.check_clip(await self.deliver())
        self.assertEqual(self.fetch.await_count, 1)
        self.clock += 1
        await self.deliver()
        self.assertEqual(self.fetch.await_count, 2)
        cleanup_expired_marked_in(str(self.root), now=self.clock + 600)
        self.assertFalse(list(self.root.glob("result_*")))

    async def test_zero_seconds_disables_completed_reuse(self):
        self.config["parse_rate_limit"]["same_link"]["window_seconds"] = 0
        self.start()
        await self.deliver()
        await self.deliver()
        self.assertEqual(self.fetch.await_count, 2)

    async def test_unavailable_cache_does_not_reenable_old_link_block(self):
        with patch("astrbot_plugin_media_hub.core.config_manager.check_cache_dir_available", return_value=False):
            self.start()
        self.assertFalse(self.plugin.parse_record_manager.same_link.enabled)
        self.plugin.results = ResultCache("", 3600, "")
        self.plugin.parse_record_manager.record_file = str(self.root / "records.json")
        self.check_clip(await self.deliver())
        self.check_clip(await self.deliver())
        self.assertIn("结果复用不可用", str(self.plugin.panel.history[0]["steps"]))
        self.assertEqual(self.fetch.await_count, 2)

    async def test_user_limit_blocks_new_works_but_allows_cached_results(self):
        self.config["parse_rate_limit"]["same_user"] = {"max_count": 1, "window_seconds": 3600}
        self.start()
        self.plugin.parse_record_manager.record_file = str(self.root / "records.json")
        self.check_clip(await self.deliver())
        denied = await self.deliver(CLIP + "?p=2")
        self.assertIn("过于频繁", str(denied.texts))
        self.check_clip(await self.deliver())
        self.assertEqual(self.fetch.await_count, 1)
        self.assertEqual(self.media.await_count, 1)

    async def change_window(self, seconds):
        await self.plugin.terminate()
        self.config["parse_rate_limit"]["same_link"]["window_seconds"] = seconds
        self.start()
        await self.plugin.results.restore()

    async def test_longer_window_protects_existing_media_until_original_start_plus_new_duration(self):
        self.check_clip(await self.deliver())
        self.clock += 600
        await self.change_window(7200)
        self.clock += 6599
        cleanup_expired_marked_in(str(self.root), now=self.clock)
        self.check_clip(await self.deliver())
        self.assertEqual(self.fetch.await_count, 1)
        self.clock += 1
        self.check_clip(await self.deliver())
        self.assertEqual(self.fetch.await_count, 2)

    async def test_shortening_window_expires_original_and_does_not_revive_it(self):
        self.check_clip(await self.deliver())
        self.clock += 601
        await self.change_window(600)
        self.assertFalse(self.plugin.results.index)
        await self.change_window(7200)
        self.check_clip(await self.deliver())
        self.assertEqual(self.fetch.await_count, 2)

    async def test_expired_result_is_not_revived_when_file_is_still_protected(self):
        self.check_clip(await self.deliver())
        self.clock += 3599
        file = self.check_clip(await self.deliver())
        self.clock += 2
        cleanup_expired_marked_in(str(self.root), now=self.clock)
        self.assertTrue(file.exists())
        await self.change_window(7200)
        self.check_clip(await self.deliver())
        self.assertEqual(self.fetch.await_count, 2)

    async def test_other_parts_and_unauthorized_users(self):
        self.assertNotEqual(work_key(CLIP + "?p=2", "bilibili"), work_key(CLIP, "bilibili"))
        await self.deliver()
        await self.deliver(CLIP + "?p=2")
        self.assertEqual(self.fetch.await_count, 2)
        with patch.object(self.plugin.config_manager.permission, "check", return_value=False):
            self.assertFalse((await self.deliver()).sent)
        self.assertEqual(self.fetch.await_count, 2)

    async def test_reuses_rendered_card_pages_without_rebuilding_them(self):
        settings = self.plugin.config_manager.message.text_metadata
        settings.render_to_image = True
        settings.render_layout = "分享卡"
        settings.share_cover = False
        settings.render_separate_sections = False
        pages = []

        async def render(text, cfg, **layout):
            for i in range(2):
                page = self.root / f"page{i}.png"
                page.write_bytes(b"page" + bytes([i]))
                pages.append(str(page))
            return pages

        draw = AsyncMock(side_effect=render)
        self.plugin._render_text_to_images = draw
        first = await self.deliver()
        self.assertEqual([type(part) for part in first.parts], [Image, Image, File])
        for path in pages:
            # 视频与同组临时文件默认还有协议端读取保护期，这里模拟保护期结束。
            Path(path).unlink(missing_ok=True)
        second = await self.deliver()
        self.assertEqual([type(part) for part in second.parts], [Image, Image, File])
        self.assertEqual(draw.await_count, 1)
        self.assertEqual(self.fetch.await_count, 1)
        self.assertEqual(len(list(self.root.glob("result_*/asset_*.png"))), 2)

    async def test_retry_on_new_share_after_file_send_failed_does_not_redownload(self):
        from aiocqhttp.exceptions import ActionFailed
        from astrbot.api.message_components import Video

        chat = Chat(CLIP)
        def fail_media(parts):
            if isinstance(parts[0], (File, Video)):
                raise ActionFailed({"status": "failed", "retcode": 1200, "message": "denied"})
        chat.fail = fail_media
        await self.plugin.auto_parse(chat)
        self.assertIn("发送失败", str(chat.texts))
        self.check_clip(await self.deliver())
        self.assertEqual((self.fetch.await_count, self.media.await_count), (1, 1))

    async def test_manual_cache_clean_allows_immediate_reparse(self):
        await self.deliver()
        admin = Chat(group="")
        await self.plugin._handle_clean_cache(admin)
        self.assertFalse(self.plugin.results.index)
        self.assertFalse(list(self.root.glob("result_*")))
        self.check_clip(await self.deliver())
        self.assertEqual(self.fetch.await_count, 2)

    async def test_only_first_parse_triggers_translation_and_opening(self):
        cfg = self.plugin.config_manager
        cfg.message.opening.enabled = True
        cfg.message.opening.content = "开始工作"
        cfg.translation.enabled = True

        async def translate(items, **kwargs):
            for item in items:
                item["_translated_fields"] = {"title": "Test film", "description": "Content"}
                item["translation_target_language"] = "English"

        self.plugin.metadata_translator.translate_metadata_list = AsyncMock(side_effect=translate)
        first = await self.deliver()
        second = await self.deliver()
        self.assertIn("开始工作", first.texts)
        self.assertNotIn("开始工作", second.texts)
        self.assertEqual(first.texts[1:], second.texts)
        self.plugin.metadata_translator.translate_metadata_list.assert_awaited_once()
        self.assertEqual(self.fetch.await_count, 1)
        await self.deliver(group="202")
        self.assertEqual(self.fetch.await_count, 2)

    async def test_real_default_and_custom_window(self):
        for settings, expected in (({}, 3600), ({"window_seconds": 90}, 90), ({"reuse_results": False}, 0)):
            with self.subTest(settings=settings):
                self.config["parse_rate_limit"] = {"same_link": settings}
                self.start()
                self.assertEqual(self.plugin.results.seconds, expected)
