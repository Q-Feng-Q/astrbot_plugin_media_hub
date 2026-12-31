"""一次接收事件的调试记录。只记录阶段和数量，不把用户消息写入标记。"""

import asyncio
import copy
import re
import time
import uuid
from collections import deque

from .logger import logger
from .parser.utils import normalize_share_text


_LINK_HINT = re.compile(
    r"https?://|(?<![a-z0-9_])(?:bv[a-z0-9]{10,}|av\d+)(?![a-z0-9_])|\[CQ:(?:json|xml|share|app),",
    re.I,
)


def failure_advice(error: object, platform: str = "") -> tuple[str, str]:
    """只输出分类和跳转位置，原始异常可能携带请求参数、Cookie 或用户输入。"""
    message = str(error or "").lower()
    if "超时" in message or "timeout" in message:
        return "平台响应超时，请稍后重试或检查代理", "proxy.address"
    if any(key in message for key in ("登录", "cookie", "401", "权限", "登录态")):
        return "作品需要登录或当前账号无权访问", {
            "bilibili": "bilibili_enhanced.use_cookie",
            "wechat": "wechat.yuanbao_cookie", "pixiv": "pixiv.cookie",
        }.get(platform, "platform:" + platform)
    if any(key in message for key in ("风控", "403", "412", "429", "频繁")):
        return "平台限制了请求，请稍后重试或检查登录状态", "platform:" + platform
    if any(key in message for key in ("网络", "连接", "proxy", "dns")):
        return "平台连接失败，请检查网络和代理", "proxy.address"
    if any(key in message for key in ("删除", "不存在", "404", "私密")):
        return "作品已下架、不可见或地址有误", "test"
    if "下载" in message or "媒体处理" in message:
        return "媒体处理失败，请检查下载限制和缓存", "download.max_video_size_mb"
    return "未获取到作品，请核对公开链接和平台设置", "platform:" + platform


class Activity:
    """仅存储固定文案、内部平台名、计数和时间，不保存请求对象。"""

    def __init__(self, source: str):
        self.id = uuid.uuid4().hex[:8]
        self.source = source
        self.start = time.monotonic()
        self.platforms = []
        self.steps = []

    def step(self, phase: str, detail: str = "") -> None:
        self.steps.append({"phase": phase, "detail": detail, "ms": self.elapsed()})

    def elapsed(self) -> int:
        return round((time.monotonic() - self.start) * 1000)

    def finish(self, history: deque, status: str, summary: str, target: str = "") -> dict:
        entry = {
            "id": self.id, "source": self.source, "time": int(time.time() * 1000),
            "ms": self.elapsed(), "platforms": self.platforms, "steps": self.steps,
            "status": status, "summary": summary, "target": target,
        }
        history.appendleft(entry)
        return entry


class ParseTrace(Activity):
    def __init__(self, event, admin, history=None, live=None):
        super().__init__("chat")
        self.event = event
        self.history = history
        self.live = live
        self.group = ""
        self.image_issue = ""
        self.has_delivery = False
        self.skipped_images = 0
        self.enabled = admin.debug_active
        self.chat = self.enabled and admin.debug_chat
        self.interested = False
        self.status = "skip"
        self.target = "parsers"
        self.send_issue = ""
        self.send_mode = ""
        self.send_advice = ""
        self.send_target = "message.packing.mode"
        self.started = False
        self.phase = "接收消息"
        self.outcome = "处理完成"
        if self.enabled:
            self.tag = f"【媒体解析中枢】#{self.id[:6]}"

    def consider(self, text: str, *, force: bool = False) -> None:
        self.interested = force or bool(_LINK_HINT.search(normalize_share_text(text)))

    async def __aenter__(self):
        if self.enabled:
            logger.info(f"{self.tag} 开始 · {self.event.get_platform_name()}")
        return self

    def step(self, phase: str, detail: str = "") -> None:
        self.phase = phase
        self.publish()
        if self.group:
            detail = f"{self.group} · {detail}" if detail else self.group
        if len(self.steps) >= 80:
            # 大批量消息仍保留最初识别信息和最近的排查步骤。
            del self.steps[4]
        super().step(phase, detail)
        if self.enabled:
            logger.info(f"{self.tag} {phase}" + (f" · {detail}" if detail else ""))

    def publish(self) -> None:
        """仅轮到发送的组占用当前进度，避免并发下载覆盖正在发送的步骤。"""
        if self.live is not None and (self.interested or self.platforms):
            self.live[self.id] = {
                "id": self.id, "platforms": self.platforms, "phase": self.phase, "group": self.group,
                "start": self.start, "phase_start": time.monotonic(),
            }

    def batch(self, index: int, total: int, platforms: list[str]) -> "ParseTrace":
        """各组独立记录发送结果，共用一个请求编号、时间线和一对会话标记。"""
        part = copy.copy(self)
        part.live = None
        part.group = f"第 {index}/{total} 组"
        part.platforms = platforms
        return part

    def combine(self, parts: list["ParseTrace"]) -> None:
        parts = [part for part in parts if part.status != "duplicate"]
        if not parts:
            return
        if len(parts) == 1:
            self.status, self.target, self.outcome = parts[0].status, parts[0].target, parts[0].outcome
            return
        issues = [p for p in parts if p.status != "success"]
        if not issues:
            self.status, self.target = "success", ""
            self.outcome = f"已发送全部 {len(parts)} 组结果"
            return
        first = next((p for p in issues if p.status == "error"), issues[0])
        self.status, self.target = first.status, first.target
        self.outcome = f"{len(parts)} 组中 {len(issues)} 组需检查，{first.group} · {first.outcome}"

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
        reused = sum(bool(item.get("_cache_hit")) for item in items)
        if errors == len(items):
            status = [f"解析失败 {errors}/{len(items)}"]
        elif failed_sends:
            state = "部分内容已发送" if self.has_delivery else "仅发送提示"
            status = [f"已解析 {len(items) - errors}/{len(items)}，{state}"]
        elif reused == len(items):
            status = [f"复用已解析结果 {reused}/{len(items)}"]
        else:
            status = [f"解析成功 {len(items) - errors}/{len(items)}"]
            if reused:
                status.append(f"其中复用 {reused} 条")
        if limited:
            status.append(f"媒体受限或不可用 {limited} 条")
        if skipped:
            status.append(f"跳过媒体 {skipped} 项")
        if failed_sends:
            status.extend(value for value in (self.send_issue, self.image_issue) if value)
            if not self.send_issue and not self.image_issue:
                status.append(f"发送失败 {failed_sends} 项")
        else:
            status.append("已发送失败提示" if errors == len(items) else "已发送结果")
            if self.send_mode and errors != len(items):
                status[-1] += f"（{self.send_mode}）"
        self.outcome = "，".join(status)
        self.status = "success"
        self.target = ""
        if errors or limited or skipped or failed_sends:
            self.status = "error" if errors == len(items) or failed_sends else "warning"
            if failed_sends:
                advice, self.target = self.send_advice or "请确认协议端支持当前发送格式", self.send_target
                if self.skipped_images and not self.send_issue:
                    self.status = "warning" if self.has_delivery and errors != len(items) else "error"
                    advice, self.target = "检查缓存是否可读、图片大小和中转设置", "download.cache_dir"
            elif errors:
                item = next(item for item in items if item.get("error"))
                advice, self.target = failure_advice(item["error"], item.get("parser_name", ""))
            elif skipped:
                advice, self.target = "请核对下载大小、时长限制和缓存", "download.max_video_size_mb"
            else:
                advice, self.target = "检查作品可见范围和平台登录状态", "platform:" + self.platforms[0]
            self.step("排查建议", advice)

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
        if self.live is not None:
            self.live.pop(self.id, None)
        cancelled = isinstance(exc, asyncio.CancelledError)
        if cancelled:
            self.outcome = f"{self.phase}时取消"
        elif exc_type:
            self.outcome = f"{self.phase}失败（{exc_type.__name__}）"
            self.status, self.target = "error", "admin.debug"
        if self.history is not None and (self.interested or self.platforms):
            summary = f"{self.phase}失败，请查看调试日志" if exc_type and not cancelled else self.outcome
            self.finish(self.history, self.status, summary, self.target)
        if not self.enabled:
            return
        elapsed = time.monotonic() - self.start
        summary = f"结束 · {self.outcome} · {elapsed:.2f} 秒"
        logger.info(f"{self.tag} {summary}")
        if self.started and not cancelled:
            await self._send_marker(summary)
