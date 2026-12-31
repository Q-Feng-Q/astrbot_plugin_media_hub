"""实际加载面板源码，通过离线桥接测试预览、重载和记录筛选。"""

import json
import os
import unittest

from hub_fixtures import ROOT

from astrbot_plugin_media_hub.core.webui import _copy_visible_config, _load_schema

BRIDGE = """
window.requests = [];
window.polls = 0;
window.activity = {
  chats: [{id:"ab123400",platforms:["bilibili"],ms:3500,phase_ms:500,phase:"下载媒体"}],
  history: [{id:"11110000",platforms:["xiaohongshu"],time:1,ms:112,status:"error",
    source:"chat",summary:"发送失败",steps:[{phase:"发送视频",detail:"未确认",ms:100}]}]
};
window.AstrBotPluginView = {
  ready: async () => ({}),
  apiGet: async path => {
    if (path==="settings") return structuredClone(window.settings);
    if (path!=="settings/activity") throw Error(path);
    window.polls++;
    return {...structuredClone(window.activity),reload_required:settings.reload_required,revision:settings.revision};
  },
  apiPost: async (path, body) => {
    if (path!=="settings/save") throw Error(path);
    requests.push(body);
    if (body.reload_only) {
      settings.reload_required=false;
      return {ok:true,reloaded:true,revision:settings.revision};
    }
    settings.config.message.quote_user_message=body.config.message.quote_user_message;
    settings.reload_required=true;
    settings.revision="second";
    return {ok:true,reloaded:false,revision:settings.revision};
  }
};
"""


@unittest.skipUnless(os.getenv("MEDIA_HUB_UI_TEST") == "1", "设置 MEDIA_HUB_UI_TEST=1 运行离线 Chromium 检查")
class PanelUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        engine = sync_playwright().start()
        cls.addClassCleanup(engine.stop)
        cls.browser = engine.chromium.launch(headless=True)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.errors = []
        self.page = self.browser.new_page(viewport={"width": 1440, "height": 900}, offline=True)
        self.addCleanup(self.page.close)
        self.page.set_default_timeout(4500)
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        schema = _load_schema()
        self.settings = dict(schema=schema, config=_copy_visible_config(schema, {}), revision="first")
        root = ROOT / "pages" / "settings"
        def read(name):
            return (root / name).read_text("utf-8")
        html = read("index.html").replace('<link rel="stylesheet" href="./style.css">', "")
        html = html.replace('<script src="/api/plugin/page/bridge-sdk.js"></script>', "")
        for name in ("icons.js", "app.js"):
            html = html.replace(f'<script defer src="./{name}"></script>', "")
        self.page.set_content(html)
        self.page.add_style_tag(content=read("style.css"))
        self.page.add_script_tag(content="window.settings=" + json.dumps(self.settings) + ";" + BRIDGE)
        for name in ("icons.js", "app.js"):
            self.page.add_script_tag(content=read(name))
        self.find = self.page.locator
        self.find("#defaultMode").wait_for()

    def tearDown(self):
        self.assertFalse(self.errors)

    def nav(self, section):
        self.find(f'[data-nav="{section}"]').click()

    def test_preview_respects_limits_and_body_quote(self):
        self.find("#defaultMode").select_option("全部聚合")
        self.find("[data-example]").select_option("xiaohongshu")
        self.find("[data-scene]").select_option("large")
        self.nav("message")
        quote = self.find('[data-key="message.quote_user_message"]')
        if not quote.is_checked():
            quote.click()
        self.assertEqual(self.find("#preview .forward").count(), 1)
        self.assertNotIn("引用原消息", self.find("#preview").inner_text())
        self.assertIn("55.2 MB", self.find("#preview .attachment").inner_text())
        self.nav("system")
        self.find('[data-group="download"] > summary').click()
        self.find('[data-key="download.max_video_size_mb"]').fill("10")
        self.nav("parsers")
        self.assertEqual(self.find("#preview .attachment").count(), 0)
        self.assertIn("跳过视频，保留正文及可用热评", self.find("#preview").inner_text())
        self.find("#defaultMode").select_option("不聚合")
        self.assertIn("引用原消息", self.find("#preview").inner_text())

    def test_bilibili_merged_preview_keeps_cards_and_video_together(self):
        self.find("#defaultMode").select_option("全部聚合")
        self.find("[data-example]").select_option("bilibili")
        self.find("[data-scene]").select_option("video")
        self.nav("message")
        self.find('[data-key="message.text_metadata.render_to_image"]').check()
        self.assertEqual(self.find("#preview .forward .render-card").count(), 1)
        self.assertIn("热评", self.find("#preview .forward .render-card").inner_text())
        self.find('[data-key="message.text_metadata.show_render_details"]').check()
        self.find('[data-key="message.text_metadata.render_separate_sections"]').check()
        self.assertEqual(self.find("#preview .forward").count(), 1)
        self.assertEqual(self.find("#preview .forward .render-card").count(), 2)
        self.assertEqual(self.find("#preview .forward .sample-video").count(), 1)
        self.assertIn("合并转发 · 含视频", self.find("#preview").inner_text())
        self.assertEqual(self.find("#preview .conversation > .attachment").count(), 0)

    def test_failed_reload_survives_refresh_and_successful_retry(self):
        self.nav("message")
        self.find('[data-key="message.quote_user_message"]').click()
        self.find("#save").click()
        self.find("#reloadNeeded").wait_for()
        self.find("#reload").click()
        self.nav("test")
        self.assertIn("待重载", self.find("#status").inner_text())
        self.assertTrue(self.find("#runTest").is_disabled())
        self.assertTrue(self.find("#runCheck").is_disabled())
        self.find("#applyReload").click()
        self.find("#reloadNeeded").wait_for(state="hidden")
        self.assertTrue(self.find("#runTest").is_enabled())
        self.assertEqual(self.page.evaluate("requests[1]"), {"config": {}, "revision": "second", "reload_only": True})

    def test_reuse_timing_and_file_transport(self):
        self.nav("trigger")
        self.find('[data-group="parse_rate_limit"] > summary').click()
        limit = self.find('[data-key="parse_rate_limit.same_link.max_count"]')
        self.assertFalse(limit.is_visible())
        self.assertIn("1 小时", self.find("#reuseExample").inner_text())
        self.find('[data-retention="1800"]').click()
        self.assertEqual(self.find('[data-key="parse_rate_limit.same_link.window_seconds"]').input_value(), "1800")
        self.assertIn("30 分钟", self.find("#reuseExample").inner_text())
        self.find('[data-key="parse_rate_limit.same_link.reuse_results"]').click()
        self.assertTrue(limit.is_visible())
        self.nav("message")
        transfer = self.find('[data-key="message.media_display.onebot_video_transport"]')
        self.assertEqual(transfer.input_value(), "自动")
        transfer.select_option("分块优先")
        self.assertEqual(transfer.input_value(), "分块优先")

    def test_live_filters_expansion_and_hidden_tab(self):
        self.nav("test")
        self.find(".chat-active").wait_for()
        self.find("#records summary").click()
        self.find("#recordQuery").fill("#ab1234")
        self.assertEqual(self.find("#records details").count(), 0)
        self.find("#recordQuery").fill("")
        self.find("#recordState").select_option("error")
        self.assertEqual(self.find(".chat-active").count(), 0)
        self.assertEqual(self.find("#records details[open]").count(), 1)
        self.find("#recordState").select_option("")
        self.page.evaluate("activity.chats=[]")
        self.find("#liveChats .chat-active").wait_for(state="detached")
        self.assertEqual(self.find("#records details[open]").count(), 1)
        self.page.evaluate("""() => {
          Object.defineProperty(document,"hidden",{value:true,configurable:true});
          document.dispatchEvent(new Event("visibilitychange"));
        }""")
        before = self.page.evaluate("polls")
        self.find("#refreshLog").click()
        self.assertEqual(self.page.evaluate("polls"), before)
        self.page.evaluate("""() => {
          delete document.hidden;
          document.dispatchEvent(new Event("visibilitychange"));
        }""")
        self.page.wait_for_function("n => polls > n", arg=before)
        for width in (320, 390, 768, 1280):
            self.page.set_viewport_size({"width": width, "height": 900})
            self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width)
