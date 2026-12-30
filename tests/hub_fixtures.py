"""测试用本地消息接收端，不连接任何机器人、平台或账号。"""

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

from astrbot.api.message_components import Nodes, Plain, Reply

# 解压包目录名可能带分支或版本后缀，按包载入以测试真实相对导入。
ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "astrbot_plugin_media_hub"
if PACKAGE not in sys.modules:
    spec = importlib.util.spec_from_file_location(PACKAGE, ROOT / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE] = module
    spec.loader.exec_module(module)

NOTE = "https://www.xiaohongshu.com/explore/abcdef1234"
BILI = "https://www.bilibili.com/video/BV1oH4y1c7Kk"
DOUYIN = "https://www.douyin.com/video/7122345678912345678"


def flatten(parts):
    for part in parts:
        if isinstance(part, Nodes):
            for child in part.nodes:
                yield from flatten(child.content)
        else:
            yield part


class Chat:
    def __init__(self, text="", *, user="100", group="101", bot="102", platform="aiocqhttp", reply=None):
        self.message_str = text
        self.message_obj = SimpleNamespace(message_id=123, raw_message={})
        self.user, self.group, self.bot_id, self.platform = user, group, bot, platform
        self.unified_msg_origin = f"{platform}:GroupMessage:{group}"
        self.reply = reply
        self.attempts = []
        self.sent = []
        self.delivered = asyncio.Event()
        self.fail = None

    def get_platform_name(self):
        return self.platform

    def get_platform_id(self):
        return self.platform + "-local"

    def get_self_id(self):
        return self.bot_id

    def get_group_id(self):
        return self.group

    def get_sender_id(self):
        return self.user

    def is_private_chat(self):
        return not self.group

    def get_messages(self):
        return ([self.reply] if self.reply else []) + [Plain(self.message_str)]

    def chain_result(self, items):
        return items

    def plain_result(self, text):
        return [Plain(text)]

    async def send(self, items):
        self.attempts.append(items)
        if self.fail:
            self.fail(items)
        self.sent.append(items)
        self.delivered.set()
        return {"message_id": 200 + len(self.sent)}

    def quote(self, index=-1):
        text = "\n".join(p.text for p in flatten(self.sent[index]) if isinstance(p, Plain))
        return Reply(id=201 + index % len(self.sent), sender_id=self.bot_id, message_str=text)

    @property
    def parts(self):
        return list(flatten(part for packet in self.sent for part in packet))

    @property
    def texts(self):
        return [part.text for part in self.parts if isinstance(part, Plain)]
