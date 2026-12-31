"""OneBot 私聊及群聊合并转发。模拟看不到 AstrBot 缓存的协议端。"""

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
from astrbot.api.message_components import Image, Nodes, Video
from hub_fixtures import BILI, ROOT, Chat

from astrbot_plugin_media_hub.core.config_manager import AdminConfig, AggregationConfig
from astrbot_plugin_media_hub.core.diagnostics import ParseTrace
from astrbot_plugin_media_hub.core.message_adapter import onebot_video, sender
from astrbot_plugin_media_hub.core.message_adapter.node_builder import build_all_nodes
from astrbot_plugin_media_hub.core.message_adapter.sender import MessageDeliveryError, MessageSender


def refused(detail="操作失败"):
    return ActionFailed({"status": "failed", "retcode": 1200, "message": detail})


class ForwardVideoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "未共享 数字#1.mp4"
        self.content = b"test-video" * 94000
        self.path.write_bytes(self.content)
        self.item = {
            "parser_name": "bilibili", "platform": "bilibili", "url": BILI, "title": "示例视频",
            "video_urls": [["dash:fixture"]], "video_modes": ["local"], "video_sizes": [0.9],
            "video_count": 1, "file_paths": [str(self.path)], "has_valid_media": True, "use_local_files": True,
        }
        self.link, = build_all_nodes([self.item], large_video_threshold_mb=100).link_metadata
        clip, = [part for part in self.link["link_nodes"] if isinstance(part, Video)]
        self.clip = clip
        self.host_uri = clip.file
        self.cover, self.comments = [Image.fromFileSystem(str(ROOT / "logo.png")) for _ in range(2)]
        self.link.update(
            link_nodes=[self.cover, self.comments, clip], metadata_text_node=self.cover, preserve_order=True,
        )
        self.chat = Chat(group="")
        self.chat.bot = SimpleNamespace(call_action=AsyncMock())
        self.trace = ParseTrace(self.chat, AdminConfig())
        self.sender = MessageSender()

    async def send(self, transport="自动"):
        failed = await self.sender.send_results(
            self.chat, [self.link], aggregation=AggregationConfig(mode="全部聚合"),
            onebot_video_transport=transport, trace=self.trace,
        )
        self.trace.delivery_status([self.item], failed)
        return failed

    def assert_inline(self, source):
        self.assertTrue(source.startswith("base64://"))
        self.assertEqual(base64.b64decode(source[9:], validate=True), self.content)

    def check_forward(self, messages):
        self.assertEqual([n["type"] for n in messages], ["node"] * 3)
        parts = [p for n in messages for p in n["data"]["content"]]
        self.assertEqual([p["type"] for p in parts], ["image", "image", "video"])
        self.assertTrue(all(p["data"]["file"].startswith("base64://") for p in parts[:2]))
        self.assertEqual(set(parts[-1]["data"]), {"file"})
        return parts[-1]["data"]["file"]

    async def test_private_three_part_forward_with_real_reverse_websocket(self):
        """用实际 aiocqhttp 反向连接核对发出的消息段，不能只断言组件类型。"""
        bot = self.chat.bot = CQHttp(api_timeout_sec=3)
        client = bot.server_app.test_client()
        headers = {"X-Self-ID": self.chat.bot_id, "X-Client-Role": "API"}

        async def exchange():
            async with client.websocket("/ws/api", headers=headers) as ws:
                while not ws.accepted:
                    await asyncio.sleep(0)
                task = asyncio.create_task(self.send())
                try:
                    call = json.loads(await ws.receive())
                    self.assertEqual(call["action"], "send_private_forward_msg")
                    self.assertEqual(call["params"]["user_id"], int(self.chat.user))
                    source = self.check_forward(call["params"]["messages"])
                    self.assert_inline(source)
                    await ws.send(json.dumps({
                        "echo": call["echo"], "status": "ok", "retcode": 0, "data": {"message_id": 1001},
                    }))
                    self.assertEqual(await task, 0)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        await asyncio.wait_for(exchange(), 10)
        self.assertFalse(self.chat.sent)
        self.assertIn("已发送结果（合并转发）", self.trace.outcome)
        self.assertIn("视频 1/1", str(self.trace.steps))
        self.assertIn("图片 2/2", str(self.trace.steps))
        self.assertNotIn("base64://", str(self.trace.steps))
        self.assertNotIn(str(self.path), str(self.trace.steps))

    async def test_generic_1200_retries_same_group_with_protocol_path_and_binds_originals_once(self):
        self.chat.group = "105"
        self.sender.page_tokens[self.cover.file] = "test-card"
        self.sender._bind_originals = AsyncMock()
        clips = []
        staged = bytearray()

        async def action(action_name, **params):
            if action_name == "send_group_forward_msg":
                self.assertEqual(params["group_id"], 105)
                clips.append(self.check_forward(params["messages"]))
                if len(clips) == 1:
                    raise refused("操作失败 secret-diagnostic")
                return {"message_id": 109}
            self.assertEqual(action_name, "upload_file_stream")
            if params.get("is_complete"):
                return {
                    "status": "file_complete", "file_size": len(staged),
                    "file_path": "/protocol/only/v 1.mp4", "sha256": hashlib.sha256(staged).hexdigest(),
                }
            staged.extend(base64.b64decode(params["chunk_data"], validate=True))
            return {"received_chunks": params["chunk_index"] + 1}

        self.chat.bot.call_action.side_effect = action
        self.assertEqual(await self.send(), 0)
        self.assertEqual(len(clips), 2)
        self.assert_inline(clips[0])
        self.assertEqual(clips[1], "file:///protocol/only/v%201.mp4")
        self.assertEqual(staged, self.content)
        self.assertFalse(self.chat.sent)
        self.sender._bind_originals.assert_awaited_once_with("109", ["test-card"])
        for secret in ("secret-diagnostic", "/protocol/", "base64://"):
            self.assertNotIn(secret, str(self.trace.steps))
        self.assertIn("返回码 1200", str(self.trace.steps))

    async def test_two_cards_stay_merged_when_protocol_rejects_video_nodes_and_file_upload(self):
        events = []

        async def action(action_name, **params):
            events.append(action_name)
            if action_name == "send_private_forward_msg":
                if len(params["messages"]) == 2:
                    self.assertEqual([p["type"] for n in params["messages"] for p in n["data"]["content"]],
                                     ["image", "image"])
                    return {"message_id": 120}
                source = self.check_forward(params["messages"])
                if events.count("send_private_forward_msg") == 1:
                    self.assert_inline(source)
                else:
                    self.assertEqual(source, self.path.as_uri())
            elif action_name == "send_private_msg":
                segment, = params["message"]
                self.assertEqual(segment["type"], "video")
                self.assert_inline(segment["data"]["file"])
                return {"message_id": 121}
            raise refused()

        self.chat.bot.call_action.side_effect = action
        self.assertEqual(await self.send(), 0)
        self.assertEqual(events.count("upload_file_stream"), 1)
        self.assertEqual(events.count("send_private_msg"), 1)
        self.assertFalse(self.chat.sent)
        self.assertEqual(events.count("send_private_forward_msg"), 3)
        self.assertIn("图文合并，视频另发", self.trace.outcome)
        self.assertNotIn("逐条补发", str(self.trace.steps))

    async def test_path_only_backend_still_receives_one_merged_result(self):
        self.chat.bot.call_action.side_effect = [
            refused("不支持 Base64 视频"), refused("unsupported"), {"message_id": 245},
        ]
        self.assertEqual(await self.send(), 0)
        first, stage, second = self.chat.bot.call_action.await_args_list
        self.assert_inline(self.check_forward(first.kwargs["messages"]))
        self.assertEqual(stage.args[0], "upload_file_stream")
        self.assertEqual(self.check_forward(second.kwargs["messages"]), self.path.as_uri())
        self.assertFalse(self.chat.sent)
        self.assertIn("已发送结果（合并转发）", self.trace.outcome)

    async def test_1200_does_not_retry_unchanged_source_when_transfer_cannot_be_staged(self):
        self.chat.bot.call_action.side_effect = [
            refused(), refused("unsupported"), {"message_id": 250}, {"file_id": "ok"},
        ]
        with patch.object(onebot_video, "INLINE_BYTES", 128):
            self.assertEqual(await self.send(), 0)
        first, stage, body, upload = self.chat.bot.call_action.await_args_list
        self.assertEqual(self.check_forward(first.kwargs["messages"]), self.path.as_uri())
        self.assertEqual(stage.args[0], "upload_file_stream")
        self.assertEqual(len(body.kwargs["messages"]), 2)
        self.assertEqual(upload.args[0], "upload_private_file")
        self.assertIn("图文合并，视频另发", self.trace.outcome)

    async def test_ambiguous_receipt_never_replays_forward_or_individual_parts(self):
        for result in (None, {}, NetworkError("WS timeout"), {"status": "async", "retcode": 1},
                       {"status": "failed", "retcode": 1200, "data": {"message": "timeout"}}):
            with self.subTest(result=result):
                self.chat.bot.call_action = AsyncMock(side_effect=[result])
                with self.assertRaisesRegex(MessageDeliveryError, "未确认送达"):
                    await self.send()
                self.chat.bot.call_action.assert_awaited_once()
                self.assertFalse(self.chat.sent)

    async def test_timed_out_second_forward_does_not_split(self):
        self.chat.bot.call_action.side_effect = [
            refused(), {"received_chunks": 1}, {"received_chunks": 2},
            {"status": "file_complete", "file_size": len(self.content), "file_path": "/tmp/c.mp4",
             "sha256": hashlib.sha256(self.content).hexdigest()}, asyncio.TimeoutError(),
        ]
        with self.assertRaisesRegex(MessageDeliveryError, "未确认送达"):
            await self.send()
        self.assertEqual(self.chat.bot.call_action.await_count, 5)
        self.assertFalse(self.chat.sent)

    async def test_only_rejected_body_is_unpacked_and_the_video_is_delivered_once(self):
        self.chat.bot.call_action.side_effect = [
            refused("不支持合并视频"), refused("不支持合并转发"), {"file_id": "ok"},
        ]
        self.assertEqual(await self.send(), 0)
        self.assertEqual([type(p) for p in self.chat.parts], [Image, Image])
        self.assertEqual([c.args[0] for c in self.chat.bot.call_action.await_args_list],
                         ["send_private_forward_msg", "send_private_forward_msg", "upload_private_file"])
        self.assertIn("转发被拒，逐条补发", self.trace.outcome)

    async def test_unconfirmed_cards_are_not_repeated_but_unsent_video_still_goes_out(self):
        self.chat.bot.call_action.side_effect = [
            refused("不支持合并视频"), asyncio.TimeoutError(), {"file_id": "ok"},
        ]
        self.assertEqual(await self.send(), 1)
        self.assertEqual(self.chat.bot.call_action.await_count, 3)
        self.assertFalse(any(isinstance(p, (Image, Nodes, Video)) for p in self.chat.parts))
        self.assertIn("未确认送达", self.trace.outcome)
        self.assertIn("视频 1/1", str(self.trace.steps))

    async def test_cancel_while_staging_does_not_unfold_or_keep_upload_lock(self):
        self.chat.bot.call_action.side_effect = [refused(), asyncio.CancelledError()]
        with self.assertRaises(asyncio.CancelledError):
            await self.send()
        self.assertFalse(self.sender.inline_video_lock.locked())
        self.assertFalse(self.chat.sent)
        self.assertEqual(self.chat.bot.call_action.await_count, 2)

    async def test_forward_budget_counts_pictures_and_keeps_original_video_for_fallback(self):
        self.chat.bot.call_action.return_value = {"message_id": 12}
        with patch.object(sender, "_ONEBOT_IMAGE_BATCH_BYTES", 1024 * 1024):
            self.assertEqual(await self.send(), 0)
        submitted = self.chat.bot.call_action.await_args.kwargs["messages"]
        self.assertEqual(self.check_forward(submitted), self.path.as_uri())
        self.assertEqual(self.clip.file, self.host_uri)

    async def test_chunk_priority_can_fall_back_to_direct_content(self):
        self.chat.bot.call_action.side_effect = [refused("unsupported"), {"message_id": 1234}]
        self.assertEqual(await self.send("分块优先"), 0)
        stage, merged = self.chat.bot.call_action.await_args_list
        self.assertEqual(stage.args[0], "upload_file_stream")
        self.assert_inline(self.check_forward(merged.kwargs["messages"]))
        self.assertFalse(self.chat.sent)

    async def test_legacy_mode_leaves_the_forward_to_astrbot(self):
        self.assertEqual(await self.send("仅 AstrBot"), 0)
        self.chat.bot.call_action.assert_not_awaited()
        original, = self.chat.sent[0]
        self.assertIsInstance(original, Nodes)
        self.assertEqual(original.nodes[-1].content[0].file, self.host_uri)

    def test_remote_paths_use_protocol_os(self):
        self.assertEqual(onebot_video.remote_uri(r"C:\cache\video 1.mp4"), "file:///C:/cache/video%201.mp4")
        self.assertEqual(onebot_video.remote_uri("/cache/video 1.mp4"), "file:///cache/video%201.mp4")
