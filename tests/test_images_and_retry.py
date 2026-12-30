"""覆盖逐条、合并和限时补发。所有文件均在测试目录创建。"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiocqhttp.exceptions import ActionFailed
from astrbot.api.message_components import File, Image, Reply, Video
from hub_fixtures import Chat, NOTE

from astrbot_plugin_media_hub.core.config_manager import AdminConfig, AggregationConfig, RetryConfig
from astrbot_plugin_media_hub.core.diagnostics import ParseTrace
from astrbot_plugin_media_hub.core.message_adapter import sender
from astrbot_plugin_media_hub.core.message_adapter.node_builder import build_all_nodes
from astrbot_plugin_media_hub.core.message_adapter.sender import MessageDeliveryError, MessageSender
from astrbot_plugin_media_hub.core.storage.retry import RetryBook, RetryFile
from astrbot_plugin_media_hub.main import VideoParserPlugin


def reject_media(items):
    if any(isinstance(node, (Image, Video, File)) for node in items):
        raise ActionFailed({"status": "failed", "retcode": 1200, "message": "unsupported"})


class ImageDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def media(self, images=0, *, with_text=True, with_video=False):
        files = []
        if with_video:
            clip = self.root / "a.mp4"
            clip.write_bytes(b"test clip")
            files.append(str(clip))
        for index in range(images):
            path = self.root / f"photo{index}.png"
            path.write_bytes(b"image" + bytes([index]))
            files.append(str(path))
        item = dict(
            platform="xiaohongshu", parser_name="xiaohongshu", title="测试作品", url=NOTE,
            has_valid_media=True, use_local_files=True, _enable_text_metadata=with_text,
            image_urls=[["https://media.example/image.png"]] * images, image_modes=["local"] * images,
            image_count=images, file_paths=files,
        )
        if with_video:
            item.update(video_urls=[["https://media.example/a.mp4"]], video_modes=["local"],
                        video_count=1, video_sizes=[55.2])
        links = build_all_nodes([item], large_video_threshold_mb=100).link_metadata
        return item, links

    async def send(self, chat, content, mode="不聚合", book=None):
        item, links = content
        trace = ParseTrace(chat, AdminConfig())
        trace.platforms = ["xiaohongshu"]
        failed = await MessageSender().send_results(
            chat, links, aggregation=AggregationConfig(mode=mode), trace=trace,
            image_send_mode="逐张发送", retry_book=book,
        )
        trace.delivery_status([item], failed)
        return trace

    async def test_disappearing_image_counts_once_in_both_modes(self):
        for mode in ("不聚合", "全部聚合"):
            with self.subTest(mode=mode):
                chat = Chat()
                content = self.media(2)
                (self.root / "photo0.png").unlink()
                trace = await self.send(chat, content, mode)
                self.assertEqual((trace.status, trace.has_delivery), ("warning", True))
                self.assertIn("图片 1/2，跳过 1 张", trace.outcome)
                self.assertEqual(sum("跳过" in s for s in chat.texts), 1)
                self.assertEqual(sum(isinstance(p, Image) for p in chat.parts), 1)

    async def test_only_image_lost_does_not_count_notice_as_delivery(self):
        for mode in ("不聚合", "全部聚合"):
            chat = Chat()
            content = self.media(1, with_text=False)
            (self.root / "photo0.png").unlink()
            trace = await self.send(chat, content, mode)
            self.assertEqual((trace.status, trace.has_delivery), ("error", False))
            self.assertIn("仅发送提示", trace.outcome)
            self.assertEqual(len(chat.texts), 1)

    async def test_encoded_image_limit(self):
        chat = Chat()
        with patch.object(sender, "_ONEBOT_IMAGE_BATCH_BYTES", 256):
            trace = await self.send(chat, self.media(1))
        self.assertEqual(trace.skipped_images, 1)
        self.assertIn("图片 0/1", trace.outcome)
        self.assertEqual(sum("编码后" in s for s in chat.texts), 1)

    async def test_explicit_rejection_preserves_only_rejected_image(self):
        chat = Chat()
        book = RetryBook(str(self.root), RetryConfig(), "999")
        content = self.media(2)
        def fail_first(parts):
            if any(isinstance(p, Image) for p in parts) and not any(isinstance(p, Image) for p in chat.parts):
                chat.fail = None
                reject_media(parts)
        chat.fail = fail_first
        trace = await self.send(chat, content, book=book)
        self.assertIn("图片 1/2", trace.outcome)
        self.assertIn("补发图片", chat.texts[-1])
        self.assertNotIn("补发视频", chat.texts[-1])
        self.assertNotIn("〔补发·", trace.outcome)
        ticket, = book.tickets.values()
        self.assertEqual(len(ticket.files), 1)
        self.assertEqual(Path(ticket.files[0].path).read_bytes(), b"image\x00")

    async def test_ambiguous_video_receipt_never_offers_retry(self):
        chat = Chat()
        book = RetryBook(str(self.root), RetryConfig(), "")
        def timeout(parts):
            if isinstance(parts[0], (Video, File)):
                raise asyncio.TimeoutError
        chat.fail = timeout
        trace = await self.send(chat, self.media(with_video=True), book=book)
        self.assertIn("未确认送达", trace.outcome)
        self.assertEqual(len(book.tickets), 0)
        self.assertFalse(any("〔补发·" in text for text in chat.texts))
        self.assertEqual(sum(isinstance(p[0], (File, Video)) for p in chat.attempts), 1)

    async def test_all_failed_keeps_offer_without_false_success(self):
        chat = Chat()
        chat.fail = reject_media
        book = RetryBook(str(self.root), RetryConfig(), "")
        with self.assertRaisesRegex(MessageDeliveryError, "补发视频"):
            await self.send(chat, self.media(with_text=False, with_video=True), book=book)
        self.assertEqual(len(book.tickets), 1)

    async def test_quote_same_chat_recovers_missing_files_once(self):
        plugin = VideoParserPlugin(SimpleNamespace(), {})
        self.addAsyncCleanup(plugin.terminate)
        plugin.retries = RetryBook(str(self.root), plugin.config_manager.message.retry, "999")
        original = Chat()
        original.fail = reject_media
        content = self.media(1, with_video=True)
        await self.send(original, content, book=plugin.retries)
        reply = original.quote()
        self.assertIn("补发视频", reply.message_str)
        self.assertIn("补发图片", reply.message_str)
        for path in content[0]["file_paths"]:
            Path(path).unlink()
        other = Chat("补发视频", reply=reply, user="200")
        await plugin.auto_parse(other)
        self.assertFalse(any(isinstance(node, File) for node in other.parts))
        video = Chat("补发视频", reply=reply)
        await plugin.auto_parse(video)
        self.assertEqual(sum(isinstance(n, File) for n in video.parts), 1)
        self.assertFalse(any(isinstance(n, Image) for n in video.parts))
        self.assertIn("补发成功 1/1", video.texts[-1])
        repeat = Chat("补发视频", reply=reply)
        await plugin.auto_parse(repeat)
        self.assertFalse(any(isinstance(node, File) for node in repeat.parts))
        image = Chat("补发图片", reply=original.quote(0), user="999")
        await plugin.auto_parse(image)
        self.assertEqual(sum(isinstance(n, Image) for n in image.parts), 1)
        self.assertFalse(plugin.retries.tickets)
        self.assertEqual(plugin._active_media_flows, 0)
        self.assertNotIn("〔补发·", str(plugin.panel.snapshot()))

    async def test_quote_unknown_receipt_consumes_claim(self):
        plugin = VideoParserPlugin(SimpleNamespace(), {})
        self.addAsyncCleanup(plugin.terminate)
        plugin.retries = RetryBook(str(self.root), RetryConfig(), "")
        original = Chat()
        original.fail = reject_media
        await self.send(original, self.media(1), book=plugin.retries)
        retry = Chat("补发图片", reply=original.quote())
        def timeout(items):
            if isinstance(items[0], Image):
                raise asyncio.TimeoutError
        retry.fail = timeout
        await plugin.auto_parse(retry)
        self.assertIn("未确认送达", retry.texts[-1])
        self.assertFalse(plugin.retries.tickets)

    async def test_ownership_busy_expiry_and_disabled(self):
        chat = Chat()
        book = RetryBook(str(self.root), RetryConfig(), "999")
        path = self.root / "image.png"
        path.write_bytes(b"sample")
        item = RetryFile("image", str(path))
        offer = await book.offer(chat, [item], {"300"}, set())
        reply = Reply(id=400, sender_id=chat.bot_id, message_str=offer)
        for other in (Chat(group="200"), Chat(user="300"), Chat(bot="333"), Chat(group=""), Chat(platform="other")):
            self.assertIsNone(book.claim(other, reply, "image", offer)[0])
        self.assertIsNone(book.claim(chat, Reply(id=400, sender_id="500"), "image", offer)[0])
        ticket, _ = book.claim(chat, reply, "image", offer)
        self.assertTrue(ticket.busy)
        self.assertIsNone(book.claim(chat, reply, "image", offer)[0])
        book.finish(ticket, list(ticket.claimed))
        ticket.deadline = 0
        self.assertIsNone(book.claim(chat, reply, "image", offer)[0])
        self.assertFalse(book.tickets)
        book.config.minutes = 0
        self.assertEqual(await book.offer(chat, [item], set(), set()), "")

    async def test_refuses_files_outside_plugin_cache(self):
        root = self.root / "cache"
        root.mkdir()
        outside = self.root / "outside.png"
        outside.write_bytes(b"not cached")
        book = RetryBook(str(root), RetryConfig(), "")
        result = await book.offer(Chat(), [RetryFile("image", str(outside))], set(), set())
        self.assertEqual(result, "")
        self.assertEqual(list(root.iterdir()), [])
