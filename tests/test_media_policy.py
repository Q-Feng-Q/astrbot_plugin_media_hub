"""同一媒体响应交给面板试读与实际下载预检。"""

import asyncio
import io
import logging
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from hub_fixtures import NOTE

from astrbot_plugin_media_hub.core.config_manager import ConfigManager
from astrbot_plugin_media_hub.core.diagnostics import Activity
from astrbot_plugin_media_hub.core.downloader import validator
from astrbot_plugin_media_hub.core.downloader.manager import DownloadManager
from astrbot_plugin_media_hub.core.logger import PluginLogger
from astrbot_plugin_media_hub.core.media_policy import exceeds_limit, separate_video
from astrbot_plugin_media_hub.core.panel_tools import _test_media


class Sample:
    def __init__(self, head, size_mb):
        self.status = 200 if head else 206
        self.content_type = "video/mp4"
        total = int(size_mb * 1024**2) if size_mb is not None else None
        self.headers = {"Content-Type": self.content_type}
        self.content_length = total if head else 8192
        if self.content_length:
            self.headers["Content-Length"] = str(self.content_length)
        if not head and total:
            self.headers["Content-Range"] = f"bytes 0-8191/{total}"
        self.data = io.BytesIO(b"\x00\x00\x00\x18ftypmp42" + b"x" * 10000)
        self.content = self

    async def read(self, n=-1):
        return self.data.read(n)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


class Session:
    def __init__(self, size_mb):
        self.size = size_mb

    async def head(self, url, **kw):
        return Sample(True, self.size)

    def get(self, url, **kw):
        self.last = Sample(False, self.size)
        return self.last


class MediaPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = ConfigManager({"message": {"packing": {"mode": "全部聚合"}}})
        self.dm = DownloadManager(max_video_size_mb=10, cache_dir=folder.name)
        self.plugin = SimpleNamespace(config_manager=self.cfg, download_manager=self.dm)
        self.item = dict(
            platform="xiaohongshu", parser_name="xiaohongshu", url=NOTE, title="测试",
            _enable_rich_media=True, _enable_text_metadata=True, video_urls=[["https://media.example/a.mp4"]],
            image_urls=[], audio_urls=[], hot_comments=[{"message": "评论"}],
        )

    def test_different_threshold_boundaries(self):
        self.assertFalse(exceeds_limit(50, 50))
        self.assertTrue(separate_video(50, 50))
        for check in (exceeds_limit, separate_video):
            self.assertFalse(check(None, 1))
            self.assertFalse(check(1000, 0))

    async def test_sample_respects_real_limit_and_caps_read(self):
        self.cfg.download.max_video_size_mb = 10
        session = Session(55.2)
        status, text, key = await _test_media(self.plugin, session, self.item, Activity("test"))
        self.assertEqual((status, key), ("warning", "download.max_video_size_mb"))
        self.assertIn("55.2 MB", text)
        self.assertIn("跳过", text)
        self.assertEqual(session.last.data.tell(), 8192)
        actual = await self.dm.process_metadata(session, dict(self.item))
        self.assertEqual(actual["video_modes"], ["skip"])
        self.assertIn("55.2", actual["video_skip_reasons"][0])

    async def test_sample_estimates_split_or_inline(self):
        for size, mode in ((55.2, "单发视频文件"), (20, "嵌入合并转发")):
            status, text, _ = await _test_media(self.plugin, Session(size), self.item, Activity("test"))
            self.assertEqual(status, "success")
            self.assertIn(mode, text)

    async def test_partial_without_content_range_does_not_assume_sample_size(self):
        status, text, _ = await _test_media(self.plugin, Session(None), self.item, Activity("test"))
        self.assertEqual(status, "success")
        self.assertIn("完整大小未知", text)

    async def test_credentials_and_signature_removed_from_log_only(self):
        output = io.StringIO()
        base = logging.Logger("isolated", logging.DEBUG)
        base.addHandler(logging.StreamHandler(output))
        safe = PluginLogger(base, {})
        url = "https://example.org/private-test/video.mp4?sign=test-signature"
        with patch.object(validator, "logger", safe):
            await validator.validate_media_response(SimpleNamespace(status=403), url, is_video=True)
            safe.warning("检查 %s %s", url, {"Cookie": "test-cookie", "Authorization": "Bearer test-auth"})
            safe.error("/api/file/private-token?token=test-alias")
            safe.warning("获取%s失败", url)
            safe.warning("无法读取Cookie=test-cookie")
            try:
                raise asyncio.TimeoutError(url)
            except asyncio.TimeoutError:
                safe.exception("请求超时")
        logs = output.getvalue()
        for secret in ("private-test", "test-signature", "test-cookie", "test-auth", "private-token", "test-alias"):
            self.assertNotIn(secret, logs)
        self.assertIn("example.org", logs)
        self.assertIn("403", logs)
        self.assertIn("TimeoutError", logs)
        self.assertIn("test-signature", url)
