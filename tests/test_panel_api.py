"""用两代 AstrBot 原生请求上下文验证面板接口，无需启动 Web 服务。"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hub_fixtures import BILI

from astrbot_plugin_media_hub.core.constants import Config
from astrbot_plugin_media_hub.main import VideoParserPlugin

try:
    from astrbot.api.web import bind_request_context
except ImportError:
    from quart import Quart
    bind_request_context = None


class Settings(dict):
    writes = 0
    writable = True

    def save_config(self):
        self.writes += 1
        return self.writable


class Panel:
    def __init__(self):
        self.api = {}
        self.reload_star = AsyncMock(return_value=False)
        if not bind_request_context:
            self.app = Quart(__name__)

    def register_web_api(self, path, handler, methods, desc):
        self.api[path] = handler, methods

    async def call(self, endpoint="", payload=None):
        path = "/" + Config.PLUGIN_NAME + "/settings" + endpoint
        handler, methods = self.api[path]
        if bind_request_context:
            async def read(default=None):
                return payload
            with bind_request_context(SimpleNamespace(json=read)):
                result = await handler()
            return result.status_code, json.loads(result.body)
        async with self.app.test_request_context(path, method=methods[0], json=payload):
            result = await self.app.make_response(await handler())
            return result.status_code, await result.get_json()


class PanelApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.panel = Panel()
        self.cfg = Settings()
        self.plugin = VideoParserPlugin(self.panel, self.cfg)
        self.addAsyncCleanup(self.plugin.terminate)
        self.original = (await self.panel.call())[1]["revision"]

    async def save(self, changes):
        return await self.panel.call("/save", {"config": changes, "revision": self.original})

    async def test_saved_not_active_until_reload_after_reopen(self):
        code, saved = await self.save({"parsers": {"disabled_platforms": ["bilibili"]}})
        self.assertEqual(code, 200)
        self.assertFalse(saved["reloaded"])
        reopened = (await self.panel.call())[1]
        self.assertTrue(reopened["reload_required"])
        self.assertEqual(reopened["config"]["parsers"]["disabled_platforms"], ["bilibili"])
        self.assertTrue(self.plugin.config_manager.parser_output.controller_has_any_output("bilibili"))
        self.assertTrue((await self.panel.call("/activity"))[1]["reload_required"])
        rev = reopened["revision"]
        self.assertNotEqual(rev, self.original)
        self.assertEqual((await self.panel.call("/test", {"text": BILI, "revision": rev, "download": False}))[0], 409)
        self.assertEqual((await self.panel.call("/check", {}))[0], 409)
        self.assertEqual((await self.save({}))[0], 409)
        self.panel.reload_star.return_value = (True, None)
        payload = {"config": {}, "revision": rev, "reload_only": True}
        self.assertEqual((await self.panel.call("/save", dict(payload, config={"admin": {"debug": True}})))[0], 400)
        code, data = await self.panel.call("/save", payload)
        self.assertEqual(code, 200)
        self.assertTrue(data["reloaded"])
        self.assertEqual(self.cfg.writes, 1)
        self.assertFalse((await self.panel.call())[1]["reload_required"])

    async def test_write_failure_does_not_flag_pending_or_change_revision(self):
        self.cfg.writable = False
        self.assertEqual((await self.save({"admin": {"debug": True}}))[0], 500)
        fresh = (await self.panel.call())[1]
        self.assertFalse(fresh["reload_required"])
        self.assertEqual(fresh["revision"], self.original)
        self.panel.reload_star.assert_not_awaited()

    async def test_retry_command_validation(self):
        for retry in ({"minutes": 31}, {"image": " 补发视频 "}, {"video": "原图"}):
            with self.subTest(retry=retry):
                self.assertEqual((await self.save({"message": {"retry": retry}}))[0], 400)
        self.assertEqual(self.cfg.writes, 0)
        disabled = {"message": {"retry": {"minutes": 0, "video": "原图"}}}
        self.assertEqual((await self.save(disabled))[0], 200)
