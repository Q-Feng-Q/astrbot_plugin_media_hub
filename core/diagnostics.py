"""一次接收事件的调试记录。只记录阶段和数量，不把用户消息写入标记。"""

import asyncio
import re
import time
import uuid

from .logger import logger
from .parser.utils import normalize_share_text


_LINK_HINT = re.compile(
    r"https?://|(?<![a-z0-9_])(?:bv[a-z0-9]{10,}|av\d+)(?![a-z0-9_])|\[CQ:(?:json|xml|share|app),",
    re.I,
)


class ParseTrace:
    def __init__(self, event, admin):
        self.event = event
        self.enabled = admin.debug_mode
        self.chat = self.enabled and admin.debug_chat
        self.started = False
        self.phase = "接收消息"
        self.outcome = "处理完成"
        if self.enabled:
            self.tag = f"【媒体解析中枢】#{uuid.uuid4().hex[:6]}"
            self.start = time.monotonic()

    async def __aenter__(self):
        if self.enabled:
            logger.info(f"{self.tag} 开始 · {self.event.get_platform_name()}")
        return self

    def step(self, phase: str, detail: str = "") -> None:
        self.phase = phase
        if self.enabled:
            logger.info(f"{self.tag} {phase}" + (f" · {detail}" if detail else ""))

    def media_status(self, items: list) -> None:
        stats = []
        for kind, label in (("video", "视频"), ("image", "图片"), ("audio", "音频")):
            modes = [mode for row in items for mode in (row.get(f"{kind}_modes") or [])]
            if modes:
                stats.append(f"{label}可发 {len(modes) - modes.count('skip')}/{len(modes)}")
        comments = sum(len(row.get("hot_comments") or []) for row in items)
        self.step("内容检查", "，".join([*stats, f"评论 {comments} 条"]))

    def delivery_status(self, items: list, failed_sends: int) -> None:
        errors = sum(bool(item.get("error")) for item in items)
        limited = sum(
            item.get("access_status") in ("unavailable", "restricted", "preview_only")
            for item in items
        )
        skipped = sum(
            (item.get(f"{kind}_modes") or []).count("skip")
            for item in items for kind in ("video", "image", "audio")
        )
        if errors == len(items):
            status = [f"解析失败 {errors}/{len(items)}"]
        else:
            status = [f"解析成功 {len(items) - errors}/{len(items)}"]
        if limited:
            status.append(f"媒体受限或不可用 {limited} 条")
        if skipped:
            status.append(f"跳过媒体 {skipped} 项")
        if failed_sends:
            status.append(f"发送失败 {failed_sends} 项")
        else:
            status.append("已发送失败提示" if errors == len(items) else "已发送结果")
        self.outcome = "，".join(status)

    async def _send_marker(self, text: str) -> bool:
        try:
            await asyncio.wait_for(
                self.event.send(self.event.plain_result(f"{self.tag} {text}")), timeout=5,
            )
            return True
        except Exception as exc:
            logger.warning(f"{self.tag} 调试标记发送失败（{type(exc).__name__}）")
            return False

    async def begin_output(self, text: str = "", *, force: bool = False) -> None:
        """仅向有权限的链接、分享卡片或显式解析请求发送一对标记。"""
        if not self.chat or self.started:
            return
        if force or _LINK_HINT.search(normalize_share_text(text)):
            self.started = True
            await self._send_marker("开始")

    async def __aexit__(self, exc_type, exc, tb):
        if not self.enabled:
            return
        cancelled = isinstance(exc, asyncio.CancelledError)
        if cancelled:
            self.outcome = f"{self.phase}时取消"
        elif exc_type:
            self.outcome = f"{self.phase}失败（{exc_type.__name__}）"
        elapsed = time.monotonic() - self.start
        summary = f"结束 · {self.outcome} · {elapsed:.2f} 秒"
        logger.info(f"{self.tag} {summary}")
        if self.started and not cancelled:
            await self._send_marker(summary)
