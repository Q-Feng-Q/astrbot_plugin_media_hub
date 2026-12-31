"""模拟真实 OneBot 群聊、私聊、跨容器读路径失败以及回执丢失。"""

import asyncio
import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiocqhttp import CQHttp
from aiocqhttp.exceptions import ActionFailed, NetworkError
from astrbot.api.message_components import File, Video
from hub_fixtures import BILI, Chat

from astrbot_plugin_media_hub.core.config_manager import AdminConfig, AggregationConfig
from astrbot_plugin_media_hub.core.diagnostics import ParseTrace
from astrbot_plugin_media_hub.core.message_adapter import onebot_video
from astrbot_plugin_media_hub.core.message_adapter.node_builder import build_all_nodes
from astrbot_plugin_media_hub.core.message_adapter.sender import MessageSender


def refused(message="unsupported"):
    return ActionFailed({"retcode": 1200, "status": "failed", "message": message})


class OneBotFileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "video_0.mp4"
        self.path.write_bytes(b"local-test-video" * 7)
        self.item = {
            "parser_name": "bilibili", "platform": "bilibili", "url": BILI, "title": "分 P 视频",
            "video_urls": [["dash:fixture"]], "video_count": 1, "video_modes": ["local"],
            "file_paths": [str(self.path)], "use_local_files": True, "has_valid_media": True,
        }
        self.chat = Chat()
        self.chat._has_send_oper = False
        self.chat.bot = SimpleNamespace(call_action=AsyncMock(return_value={"file_id": "test"}))
        self.trace = ParseTrace(self.chat, AdminConfig())

    async def deliver(self, transport="自动", mode="文件"):
        build = build_all_nodes([self.item], large_video_threshold_mb=100)
        return await MessageSender().send_results(
            self.chat, build.link_metadata, aggregation=AggregationConfig(), trace=self.trace,
            onebot_video_transport=transport, video_send_mode=mode,
        )

    async def test_group_file_not_file_segment(self):
        self.assertEqual(await self.deliver(), 0)
        self.chat.bot.call_action.assert_awaited_once_with(
            "upload_group_file", self_id=self.chat.bot_id, group_id=int(self.chat.group),
            name="分 P 视频.mp4", file=str(self.path),
        )
        self.assertTrue(self.chat._has_send_oper)
        self.assertEqual(len(self.chat.sent), 1)

    async def test_private_file_and_custom_relay(self):
        self.chat.group = ""
        self.item.update(use_file_token_service=True, file_token_urls=["https://example.org/api/file/test-token"])
        self.assertEqual(await self.deliver(), 0)
        self.chat.bot.call_action.assert_awaited_once_with(
            "upload_private_file", self_id=self.chat.bot_id, user_id=int(self.chat.user),
            name="分 P 视频.mp4", file=self.item["file_token_urls"][0],
        )
        self.assertNotIn("test-token", str(self.trace.steps))

    async def test_path_rejection_transfers_exact_chunks_and_submits_once(self):
        remote_path = "/napcat/temp/video-1.mp4"
        staged = bytearray()
        uploads = []
        async def action(name_, **body):
            if name_ == "upload_group_file":
                if body["file"] == str(self.path):
                    raise refused("ENOENT: file not found")
                uploads.append(body["file"])
                return {"file_id": "test"}
            self.assertEqual(name_, "upload_file_stream")
            if body.get("is_complete"):
                return {"status": "file_complete", "file_size": len(staged),
                        "sha256": hashlib.sha256(staged).hexdigest(), "file_path": remote_path}
            block = base64.b64decode(body["chunk_data"], validate=True)
            self.assertLessEqual(len(block), 27)
            self.assertEqual(body["expected_sha256"], hashlib.sha256(self.path.read_bytes()).hexdigest())
            staged.extend(block)
            return {"received_chunks": body["chunk_index"] + 1}
        self.chat.bot.call_action.side_effect = action
        with patch.object(onebot_video, "CHUNK_BYTES", 27):
            self.assertEqual(await self.deliver(), 0)
        self.assertEqual(staged, self.path.read_bytes())
        self.assertEqual(uploads, [remote_path])
        self.assertEqual(len(self.chat.sent), 1)
        self.assertNotIn(remote_path, str(self.trace.steps))
        self.assertIn("1200", str(self.trace.steps))

    async def test_stream_corrupt_or_unsupported_falls_back_before_submission(self):
        self.chat.bot.call_action.side_effect = [
            {"received_chunks": 1},
            {"status": "file_complete", "file_path": "/tmp/wrong.mp4", "file_size": 4, "sha256": "invalid"},
            {"file_id": "local"},
        ]
        self.assertEqual(await self.deliver("分块优先"), 0)
        self.assertEqual(self.chat.bot.call_action.await_args.kwargs["file"], str(self.path))

    async def test_reverse_websocket_retries_unreadable_file_with_verified_stream(self):
        """用 aiocqhttp 的反向 WS 实际收发 JSON 帧，在进程内模拟无共享目录的协议端。"""
        bot = self.chat.bot = CQHttp(api_timeout_sec=3)
        client = bot.server_app.test_client()
        headers = {"X-Self-ID": self.chat.bot_id, "X-Client-Role": "API"}
        movie = b"sample" * 100000
        self.path.write_bytes(movie)
        uploaded = bytearray()
        final = "/napcat/cache/restored.mp4"
        async def exchange():
            async with client.websocket("/ws/api", headers=headers) as ws:
                while not ws.accepted:
                    await asyncio.sleep(0)
                task = asyncio.create_task(self.deliver())
                try:
                    for i in range(5):
                        call = json.loads(await ws.receive())
                        params = call["params"]
                        response = {"echo": call["echo"], "status": "ok", "retcode": 0}
                        if i in (0, 4):
                            self.assertEqual(call["action"], "upload_group_file")
                            self.assertEqual(params["name"], "分 P 视频.mp4")
                            self.assertEqual(params["group_id"], int(self.chat.group))
                            self.assertEqual(params["file"], str(self.path) if not i else final)
                            if not i:
                                response.update(status="failed", retcode=1200, wording="文件或目录不存在")
                            else:
                                response["data"] = {"file_id": "success"}
                        else:
                            self.assertEqual(call["action"], "upload_file_stream")
                            if i < 3:
                                self.assertEqual(params["chunk_index"], i - 1)
                                self.assertEqual(params["total_chunks"], 2)
                                uploaded.extend(base64.b64decode(params["chunk_data"], validate=True))
                                response["data"] = {"status": "chunk_received", "received_chunks": i}
                            else:
                                self.assertTrue(params["is_complete"])
                                self.assertEqual(uploaded, movie)
                                response["data"] = {
                                    "status": "file_complete", "file_size": len(uploaded), "file_path": final,
                                    "sha256": hashlib.sha256(uploaded).hexdigest(),
                                }
                        await ws.send(json.dumps(response))
                    self.assertEqual(await task, 0)
                    self.assertFalse(any(isinstance(p, File) for p in self.chat.parts))
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        await asyncio.wait_for(exchange(), timeout=8)

    async def test_small_private_video_can_cross_containers_without_stream_support(self):
        self.chat.group = ""
        self.chat.bot.call_action.side_effect = [refused("ENOENT"), refused(), {"file_id": "ok"}]
        self.assertEqual(await self.deliver(), 0)
        direct, stream, inline = self.chat.bot.call_action.await_args_list
        self.assertEqual(direct.args, ("upload_private_file",))
        self.assertEqual(stream.args, ("upload_file_stream",))
        self.assertEqual(inline.args, ("upload_private_file",))
        self.assertEqual(inline.kwargs["name"], "分 P 视频.mp4")
        encoded = inline.kwargs["file"]
        self.assertTrue(encoded.startswith("base64://"))
        self.assertEqual(base64.b64decode(encoded[9:], validate=True), self.path.read_bytes())
        self.assertNotIn(encoded, str(self.trace.steps))

    async def test_generic_private_1200_without_path_wording_tries_portable_sources(self):
        self.chat.group = ""
        self.chat.bot.call_action.side_effect = [
            {"status": "failed", "retcode": "1200", "wording": "上传失败"},
            refused("unsupported"), {"file_id": "uploaded"},
        ]
        self.assertEqual(await self.deliver(), 0)
        attempts = self.chat.bot.call_action.await_args_list
        self.assertEqual([item.args[0] for item in attempts],
                         ["upload_private_file", "upload_file_stream", "upload_private_file"])
        encoded = attempts[-1].kwargs["file"]
        self.assertTrue(encoded.startswith("base64://"))
        self.assertEqual(base64.b64decode(encoded[9:], validate=True), self.path.read_bytes())
        self.assertFalse(any(isinstance(p, (File, Video)) for p in self.chat.parts))
        self.assertIn("返回码 1200", str(self.trace.steps))

    async def test_inline_video_timeout_does_not_fall_through_to_original_path(self):
        self.chat.bot.call_action.side_effect = [
            refused("操作失败"), refused("unsupported"), refused("上传失败"), NetworkError("timeout"),
        ]
        self.assertEqual(await self.deliver(), 1)
        self.assertEqual(self.chat.bot.call_action.await_count, 4)
        self.assertEqual(self.chat.bot.call_action.await_args.args[0], "send_group_msg")
        self.assertFalse(any(isinstance(p, (File, Video)) for p in self.chat.parts))
        self.assertIn("未确认送达", self.trace.send_issue)

    async def test_large_file_skips_inline_and_ambiguous_inline_never_resubmits(self):
        self.chat.bot.call_action.side_effect = [refused("ENOENT"), refused()]
        with patch.object(onebot_video, "INLINE_BYTES", self.path.stat().st_size - 1):
            self.assertEqual(await self.deliver(), 0)
        self.assertEqual(self.chat.bot.call_action.await_count, 2)
        self.assertIsInstance(self.chat.parts[-1], File)
        self.chat.sent.clear()
        self.chat.bot.call_action.reset_mock()
        self.chat.bot.call_action.side_effect = [refused("ENOENT"), refused(), asyncio.TimeoutError()]
        self.assertEqual(await self.deliver(), 1)
        self.assertEqual(self.chat.bot.call_action.await_count, 3)
        self.assertFalse(any(isinstance(p, (File, Video)) for p in self.chat.parts))
        self.assertIn("未确认送达", self.trace.send_issue)

    async def test_video_path_denied_uses_attachment_before_remote_url(self):
        self.item.update(platform="xiaohongshu", video_urls=[["https://sns-video.example.xhscdn.com/video.mp4"]])
        def reject_video(packet):
            if isinstance(packet[0], Video):
                raise refused("无法读取")
        self.chat.fail = reject_video
        self.assertEqual(await self.deliver(mode="视频"), 0)
        self.assertEqual(self.chat.bot.call_action.await_args.args, ("upload_group_file",))

    async def test_legacy_path_failure_points_to_transport_setting(self):
        def reject_media(packet):
            if isinstance(packet[0], (Video, File)):
                raise refused("file does not exist")
        self.chat.fail = reject_media
        self.assertEqual(await self.deliver("仅 AstrBot"), 1)
        self.assertEqual(self.trace.send_target, "message.media_display.onebot_video_transport")
        self.assertIn("分块优先", self.chat.texts[-1])

    async def test_rejection_uses_astrbot_and_user_can_force_legacy(self):
        self.chat.bot.call_action.side_effect = refused()
        self.assertEqual(await self.deliver(), 0)
        self.assertIsInstance(self.chat.parts[-1], File)
        self.chat.bot.call_action.reset_mock()
        self.assertEqual(await self.deliver("仅 AstrBot"), 0)
        self.chat.bot.call_action.assert_not_awaited()

    async def test_acknowledgement_timeout_never_duplicates(self):
        for err in (asyncio.TimeoutError(), NetworkError("WebSocket API call timeout"),
                    {"status": "async", "retcode": 1}):
            with self.subTest(err=type(err).__name__):
                self.chat.bot.call_action = AsyncMock(side_effect=[err])
                self.assertEqual(await self.deliver(), 1)
                self.assertEqual(self.chat.bot.call_action.await_count, 1)
                self.assertFalse(any(isinstance(node, File) for node in self.chat.parts))
                self.assertIn("未确认送达", self.trace.send_issue)
