"""按原文顺序并行准备，只有可独立发送的作品能提前发出。"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from astrbot.api.message_components import Nodes
from hub_fixtures import BILI, DOUYIN, NOTE, Chat

from astrbot_plugin_media_hub.core.config_manager import AggregationConfig
from astrbot_plugin_media_hub.core.parser.batches import delivery_groups
from astrbot_plugin_media_hub.core.storage.parse_record import ParseRecordManager
from astrbot_plugin_media_hub.main import VideoParserPlugin


class GroupFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.plugin = VideoParserPlugin(SimpleNamespace(), {
            "parse_rate_limit": {"same_link": {"reuse_results": False}},
            "parsers": {"text_platforms": ["bilibili", "xiaohongshu", "douyin"], "media_platforms": []},
            "message": {"packing": {"mode": "不聚合"}, "opening": {"enable": False}},
        })
        self.addAsyncCleanup(self.plugin.terminate)
        self.parsers = {p.name: p for p in self.plugin.parser_manager.parsers}
        self.gate = asyncio.Event()
        self.waiting = asyncio.Event()
        self.arrived = asyncio.Event()

        async def fast(session, url):
            self.arrived.set()
            return {"title": "第一条", "url": url}

        async def slow(session, url):
            self.waiting.set()
            await self.gate.wait()
            return {"title": "第二条", "url": url}

        self.parsers["bilibili"].parse_text_only = fast
        self.parsers["xiaohongshu"].parse_text_only = slow

    def run_chat(self, chat):
        task = asyncio.create_task(self.plugin.auto_parse(chat))
        async def stop():
            self.gate.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.addAsyncCleanup(stop)
        return task

    async def test_first_ready_sent_before_slow_and_live_trace_clean(self):
        chat = Chat(f"{BILI} {NOTE}?xsec_token=test-hidden")
        run = self.run_chat(chat)
        await asyncio.wait_for(self.waiting.wait(), 3)
        await asyncio.wait_for(chat.delivered.wait(), 3)
        self.assertEqual(len(chat.sent), 1)
        self.assertIn("第一条", chat.texts[0])
        self.assertFalse(run.done())
        snap = self.plugin.panel.snapshot()
        self.assertEqual(len(snap["chats"]), 1)
        row = snap["chats"][0]
        self.assertEqual(set(row), {"id", "group", "phase", "ms", "phase_ms", "platforms"})
        self.assertNotIn("https", str(snap))
        self.assertNotIn("test-hidden", str(snap))
        self.assertFalse(snap["history"])
        self.gate.set()
        await asyncio.wait_for(run, 3)
        self.assertEqual(len(chat.sent), 2)
        self.assertIn("第二条", chat.texts[-1])
        snap = self.plugin.panel.snapshot()
        self.assertEqual(snap["chats"], [])
        self.assertEqual([e["id"] for e in snap["history"]], [row["id"]])
        self.assertEqual(snap["history"][0]["status"], "success")

    async def test_later_fast_item_waits_its_turn(self):
        chat = Chat(f"{NOTE} {BILI}")
        run = self.run_chat(chat)
        await asyncio.wait_for(self.arrived.wait(), 3)
        self.assertFalse(chat.sent)
        self.gate.set()
        await asyncio.wait_for(run, 3)
        self.assertIn("第二条", chat.texts[0])
        self.assertIn("第一条", chat.texts[1])

    async def test_merged_waits_for_both(self):
        self.plugin.config_manager.message.aggregation.mode = "全部聚合"
        chat = Chat(f"{BILI} {NOTE}")
        run = self.run_chat(chat)
        await asyncio.wait_for(self.waiting.wait(), 3)
        self.assertFalse(chat.sent)
        self.gate.set()
        await asyncio.wait_for(run, 3)
        self.assertEqual(len(chat.sent), 1)
        self.assertIsInstance(chat.sent[0][0], Nodes)
        self.assertEqual(len(chat.sent[0][0].nodes), 2)

    async def test_mixed_timeout_does_not_drop_following_links_or_mark_success(self):
        self.parsers["xiaohongshu"].parse_text_only = AsyncMock(side_effect=asyncio.TimeoutError())
        self.parsers["douyin"].parse_text_only = AsyncMock(return_value={"title": "最后一条", "url": DOUYIN})
        self.plugin.config_manager.admin.debug_mode = True
        chat = Chat(f"{BILI} {NOTE} {DOUYIN} {BILI}")
        await asyncio.wait_for(self.plugin.auto_parse(chat), 3)
        self.assertEqual(sum(t.startswith("【媒体解析中枢】") for t in chat.texts), 2)
        self.assertIn("第一条", chat.texts[1])
        self.assertIn("超时", chat.texts[2])
        self.assertIn("最后一条", chat.texts[-2])
        self.assertEqual(self.plugin.panel.history[0]["status"], "error")
        self.assertEqual(len(self.plugin.panel.history), 1)

    async def test_cancellation_releases_children_and_progress(self):
        chat = Chat(f"{NOTE} {BILI}")
        run = self.run_chat(chat)
        await asyncio.wait_for(self.arrived.wait(), 3)
        run.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await run
        self.assertFalse(self.plugin.panel.live)
        self.assertEqual(self.plugin._active_media_flows, 0)
        self.assertFalse(chat.sent)

    async def test_alias_blocked_after_resolution(self):
        self.plugin.parse_record_manager = ParseRecordManager(
            record_file="", same_link_max_count=1, same_link_window_seconds=60,
        )
        xhs = self.parsers["xiaohongshu"]
        xhs.parse_text_only = AsyncMock(side_effect=lambda *_: {
            "title": "同一笔记", "url": NOTE, "resolved_url": NOTE,
        })
        first = Chat(NOTE)
        second = Chat("https://xhslink.com/a/xy123ABC")
        await self.plugin.auto_parse(first)
        await self.plugin.auto_parse(second)
        self.assertEqual(len(first.sent), 1)
        self.assertEqual(xhs.parse_text_only.await_count, 2)
        self.assertFalse(second.sent)
        self.assertEqual(self.plugin.panel.history[0]["target"], "parse_rate_limit")

    def test_archive_conditional_and_platform_boundaries(self):
        cfg = AggregationConfig(mode="按条件聚合", platform_modes={"douyin": "逐条发送"})
        links = [(BILI, self.parsers["bilibili"]), (NOTE, self.parsers["xiaohongshu"]),
                 (DOUYIN, self.parsers["douyin"]), (BILI, self.parsers["bilibili"])]
        def sizes(onebot, archive):
            return [len(g) for g in delivery_groups(links, cfg, onebot=onebot, archive=archive)]
        self.assertEqual(sizes(True, True), [3])
        self.assertEqual(sizes(True, False), [2, 1])
        self.assertEqual(sizes(False, False), [1, 1, 1])


class ParseRecordTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "records.json"
        self.parser = SimpleNamespace(name="xiaohongshu")
        self.records = ParseRecordManager(record_file=str(self.path), same_link_max_count=1, same_link_window_seconds=60)

    def acquire(self, address, now=120):
        return self.records.filter_links([(address, self.parser)], user_key="test", now=now)[0]

    def test_same_note_different_query_and_domain(self):
        self.assertTrue(self.acquire(NOTE + "?share_id=1&xsec_token=test-private"))
        alias = NOTE.replace("/explore/", "/discovery/item/").replace("xiaohongshu", "rednote")
        self.assertFalse(self.acquire(alias + "?app_time=88", 121))
        self.assertTrue(self.acquire(NOTE, 181))
        self.assertNotIn("test-private", self.path.read_text("utf-8"))

    def test_short_first_counts_note_once(self):
        short = "https://xhslink.com/a/ShortId"
        self.assertTrue(self.acquire(short))
        meta = {"parser_name": "xiaohongshu", "source_url": short, "resolved_url": NOTE}
        self.assertFalse(self.records.record_metadata_links([meta], now=121))
        self.assertFalse(self.acquire(NOTE, 123))
        self.assertNotEqual(self.records.build_link_key(short, self.parser.name),
                            self.records.build_link_key(short.lower(), self.parser.name))

    def test_legacy_rate_key_migrates_and_bili_parts_stay_distinct(self):
        previous = "xiaohongshu:" + NOTE + "?xsec_token=previous"
        self.path.write_text(json.dumps({"links": {previous: [103]}}), encoding="utf-8")
        self.assertFalse(self.acquire(NOTE))
        self.assertNotIn("previous", self.path.read_text("utf-8"))
        self.assertNotEqual(self.records.build_link_key(BILI + "?p=1", "bilibili"),
                            self.records.build_link_key(BILI + "?p=2", "bilibili"))
