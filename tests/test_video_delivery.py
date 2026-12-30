"""在装有 AstrBot 的插件目录运行 python -m unittest discover -s tests。"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from aiocqhttp.exceptions import ActionFailed, NetworkError
from astrbot.api.message_components import File, Nodes, Plain, Video

from core.config_manager import AdminConfig, AggregationConfig
from core.diagnostics import ParseTrace
from core.message_adapter.archive_builder import _build_archive_details, format_archive_metadata
from core.message_adapter.node_builder import build_all_nodes
from core.message_adapter.sender import MessageDeliveryError, MessageSender


def rejected(message="unsupported"):
    return ActionFailed({"status": "failed", "retcode": 1200, "message": message})


class VideoDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "sample.mp4"
        path.touch()
        self.item = {
            "platform": "xiaohongshu", "parser_name": "xiaohongshu",
            "title": "海边的晚霞", "desc": "示例正文",
            "url": "https://www.xiaohongshu.com/explore/abcdef1234?xsec_token=example",
            "video_urls": [["https://sns-video.example.xhscdn.com/a.mp4"]],
            "video_count": 1, "video_modes": ["local"], "video_sizes": [55.2],
            "file_paths": [str(path)], "use_local_files": True, "has_valid_media": True,
        }
        self.event = Mock()
        self.event.get_self_id.return_value = "100"
        self.event.get_platform_name.return_value = "aiocqhttp"
        self.event.chain_result.side_effect = lambda parts: parts
        self.event.send = AsyncMock()
        self.trace = ParseTrace(self.event, AdminConfig())

    @property
    def attempts(self):
        return [call.args[0][0] for call in self.event.send.await_args_list]

    async def deliver(self, *responses, **kwargs):
        if responses:
            self.event.send.side_effect = responses
        links = build_all_nodes([self.item], large_video_threshold_mb=100).link_metadata
        failures = await MessageSender().send_results(
            self.event, links, aggregation=AggregationConfig(mode="全部聚合"), trace=self.trace, **kwargs,
        )
        self.trace.delivery_status([self.item], failures)
        return failures

    async def test_large_video_and_single_body(self):
        self.assertEqual(await self.deliver(), 0)
        body, attachment = self.attempts
        self.assertIsInstance(body, Plain)
        self.assertIn("示例正文", body.text)
        self.assertNotIn("xsec_token", body.text)
        self.assertIsInstance(attachment, File)
        self.assertEqual(attachment.name, "海边的晚霞.mp4")

    async def test_large_video_and_comments(self):
        self.item["hot_comments"] = [{"message": "好看"}]
        self.assertEqual(await self.deliver(video_send_mode="视频"), 0)
        forward, video = self.attempts
        self.assertIsInstance(forward, Nodes)
        self.assertEqual([type(n.content[0]) for n in forward.nodes], [Plain, Plain])
        self.assertIsInstance(video, Video)

    async def test_split_threshold_is_inclusive_and_can_be_disabled(self):
        self.item["video_sizes"] = [50]
        self.assertEqual(await self.deliver(), 0)
        self.assertEqual(list(map(type, self.attempts)), [Plain, File])
        self.event.send.reset_mock()
        self.assertEqual(await self.deliver(forward_video_limit_mb=0), 0)
        self.assertEqual(list(map(type, self.attempts)), [Nodes])
        self.assertIsInstance(self.attempts[0].nodes[-1].content[0], Video)

    async def test_split_clip_does_not_trigger_conditional_merge(self):
        self.item["hot_comments"] = [{"message": "好看"}]
        links = build_all_nodes([self.item], large_video_threshold_mb=100).link_metadata
        config = AggregationConfig(mode="按条件聚合", video_threshold=1, node_threshold=0)
        self.assertEqual(await MessageSender().send_results(self.event, links, aggregation=config), 0)
        self.assertEqual(list(map(type, self.attempts)), [Plain, Plain, File])

    async def test_mixed_sizes_retain_their_own_attachment_names(self):
        self.item.update(video_count=2, video_sizes=[12, 55.2], video_modes=["local", "local"])
        self.item["video_urls"] *= 2
        self.item["file_paths"] *= 2
        self.assertEqual(await self.deliver(rejected(), None, None, None), 0)
        self.assertEqual(list(map(type, self.attempts)), [Nodes, Plain, File, File])
        self.assertEqual([f.name for f in self.attempts[2:]], ["海边的晚霞_1.mp4", "海边的晚霞_2.mp4"])

    async def test_rejected_forward_prefers_named_file(self):
        self.item["video_sizes"] = [12]
        self.assertEqual(await self.deliver(rejected(), None, None), 0)
        self.assertEqual(list(map(type, self.attempts)), [Nodes, Plain, File])

    async def test_rejected_file_can_use_video(self):
        self.assertEqual(await self.deliver(None, rejected(), None), 0)
        self.assertEqual(list(map(type, self.attempts)), [Plain, File, Video])

    async def test_explicit_path_failure_can_use_public_source(self):
        self.assertEqual(await self.deliver(None, rejected("ENOENT"), None), 0)
        self.assertEqual(self.attempts[-1].file, self.item["video_urls"][0][0])

    async def test_private_and_unrelated_sources_are_never_passed_to_onebot(self):
        original = self.item["video_urls"][0][0]
        for url, headers in [
            (original, {"Cookie": "private"}),
            (original, {"Authorization": "private"}),
            (original + "?xsec_token=private", {}),
            ("https://cdn.xhscdn.com.example.org/file.mp4", {}),
            ("https://user:pass@cdn.xhscdn.com/file.mp4", {}),
        ]:
            with self.subTest(url=url):
                self.item.update(video_urls=[[url]], video_headers=headers)
                self.event.send.reset_mock()
                self.assertEqual(await self.deliver(None, rejected("ENOENT"), None), 0)
                self.assertTrue(self.attempts[-1].file.startswith("file:"))

    def test_archive_does_not_expose_share_parameters(self):
        self.item["source_url"] = self.item["url"] + "&share_id=private"
        for value in (format_archive_metadata(self.item), str(_build_archive_details(self.item, None, []))):
            self.assertIn("/explore/abcdef1234", value)
            self.assertNotIn("xsec_token", value)
            self.assertNotIn("share_id", value)

    async def test_partial_failure_counted_once(self):
        self.assertEqual(await self.deliver(
            rejected(), None, rejected(), rejected("sensitive detail"), None, forward_video_limit_mb=0,
        ), 1)
        self.assertEqual(list(map(type, self.attempts)), [Nodes, Plain, File, Video, Plain])
        self.assertIn("发送失败 1 项", self.attempts[-1].text)
        self.assertNotIn("sensitive detail", self.attempts[-1].text)
        self.assertNotIn("已发送结果", self.trace.outcome)
        self.assertEqual(self.trace.status, "error")

    async def test_timeout_after_forward_rejection_never_retries(self):
        self.assertEqual(await self.deliver(
            rejected(), None, NetworkError("WebSocket API call timeout"), None, forward_video_limit_mb=0,
        ), 1)
        self.assertEqual(list(map(type, self.attempts)), [Nodes, Plain, File, Plain])
        self.assertIn("视频文件", self.trace.outcome)
        self.assertIn("未确认送达 1 项", self.trace.outcome)
        self.assertNotIn("已发送结果", self.trace.outcome)
        self.assertEqual(self.trace.target, "download.onebot_video_timeout_seconds")

    async def test_whole_forward_timeout_is_not_replayed(self):
        async def delayed(_):
            await asyncio.sleep(2)
        self.event.send.side_effect = delayed
        with self.assertRaisesRegex(MessageDeliveryError, "未确认送达"):
            await self.deliver(forward_video_limit_mb=0, onebot_video_timeout_seconds=0.05)
        self.assertEqual(list(map(type, self.attempts)), [Nodes])

    async def test_single_upload_timeout_is_not_replayed(self):
        async def delayed_file(parts):
            if isinstance(parts[0], File):
                await asyncio.sleep(2)
        self.event.send.side_effect = delayed_file
        self.assertEqual(await self.deliver(onebot_video_timeout_seconds=0.05), 1)
        self.assertIn("未确认送达", self.trace.outcome)
        self.assertEqual(list(map(type, self.attempts)), [Plain, File, Plain])

    async def test_cancel_stops_delivery(self):
        with self.assertRaises(asyncio.CancelledError):
            await self.deliver(None, asyncio.CancelledError())
        self.assertEqual(list(map(type, self.attempts)), [Plain, File])
