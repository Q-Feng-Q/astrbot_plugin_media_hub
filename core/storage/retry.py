"""明确被拒的媒体限时补发。只保留本地文件和引用摘要，不保存聊天原文或外链。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..logger import logger
from .cache_marker import mark_subdir_expires_at, stamp_subdir

_MARK = re.compile(r"〔补发·([0-9a-f]{16})〕")


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()


def _scope(event) -> tuple:
    platform = getattr(event, "get_platform_id", event.get_platform_name)()
    group = str(event.get_group_id() or "")
    target = ("group", group) if group else ("private", str(event.get_sender_id()))
    return str(platform), str(event.get_self_id()), *target


@dataclass(frozen=True)
class RetryFile:
    kind: str
    path: str
    name: str = ""
    size_mb: float = 0.0


@dataclass
class Ticket:
    key: str
    scope: tuple
    owner: str
    deadline: float
    files: list[RetryFile]
    receipts: set[str]
    texts: set[str]
    busy: bool = False
    claimed: list[RetryFile] = field(default_factory=list)

    @property
    def marker(self):
        return f"〔补发·{self.key}〕"


class RetryBook:
    """在事件循环内领取，跨线程只处理文件。过期目录仍由插件的缓存清理回收。"""

    def __init__(self, root: str, config, admin: str):
        self.root = Path(root).resolve() if root else None
        self.config = config
        self.admin = str(admin or "")
        self.tickets: dict[str, Ticket] = {}

    def prune(self):
        now = time.monotonic()
        for key, ticket in list(self.tickets.items()):
            if not ticket.busy and ticket.deadline <= now:
                self.tickets.pop(key, None)

    def _cache(self, key, files):
        folder = self.root / f"retry_{key}"
        folder.mkdir(exist_ok=False)
        stamp_subdir(str(folder))
        kept = []
        try:
            if not mark_subdir_expires_at(str(folder), time.time() + self.config.minutes * 60):
                return []
            for index, item in enumerate(files):
                try:
                    source = Path(item.path).resolve(strict=True)
                    if not source.is_relative_to(self.root) or not source.is_file():
                        continue
                    target = folder / f"media_{index}{source.suffix}"
                    try:
                        os.link(source, target)
                    except OSError:
                        shutil.copyfile(source, target)
                    kept.append(replace(item, path=str(target)))
                except (OSError, ValueError):
                    continue
            return kept
        finally:
            if not kept:
                shutil.rmtree(folder, ignore_errors=True)

    async def offer(self, event, files, receipts, texts) -> str:
        if not self.root or not self.config.minutes:
            return ""
        requested = [item for item in files if self.config.command(item.kind)]
        owner = str(event.get_sender_id() or "")
        if not requested or not owner:
            return ""
        self.prune()
        if len(self.tickets) >= 100:
            return ""
        key = uuid.uuid4().hex[:16]
        try:
            kept = await asyncio.to_thread(self._cache, key, requested)
        except (OSError, ValueError) as exc:
            logger.warning(f"无法保留补发缓存（{type(exc).__name__}）")
            return ""
        if not kept:
            return ""
        ticket = Ticket(key, _scope(event), owner, time.monotonic() + self.config.minutes * 60,
                        kept, set(receipts), set(texts))
        self.tickets[key] = ticket
        commands = "或".join(dict.fromkeys(f"「{self.config.command(f.kind)}」" for f in kept))
        return f"\n{ticket.marker} {self.config.minutes} 分钟内引用本条，发送{commands}。"

    def claim(self, event, reply, kind: str, quoted: str):
        """仅接受同会话、同机器人的引用，且只允许原请求者或管理员使用。"""
        self.prune()
        missing = "没有可补发的媒体，或缓存已过期。需要时请重新解析原链接。"
        author = str(reply.sender_id or "")
        sender = str(event.get_sender_id() or "")
        if not sender or author not in ("", "0", str(event.get_self_id())):
            return None, missing
        scope, message_id = _scope(event), str(reply.id or "")
        marker = _MARK.search(quoted)
        token = marker.group(1) if marker else ""
        digest = fingerprint(quoted) if quoted.strip() else ""
        matches = []
        for ticket in self.tickets.values():
            if scope != ticket.scope or sender not in (ticket.owner, self.admin):
                continue
            if token:
                match = token == ticket.key
            else:
                match = message_id in ticket.receipts or (author == str(event.get_self_id()) and digest in ticket.texts)
            if match:
                matches.append(ticket)
        if len(matches) > 1:
            return None, "匹配到多条结果，请引用带补发编号的失败提示。"
        if not matches:
            return None, missing
        ticket = matches[0]
        if ticket.busy:
            return None, "此结果正在补发，请稍候。"
        selected = [f for f in ticket.files if f.kind == kind]
        if not selected:
            return None, "这类媒体没有待补发的项目。"
        ticket.busy = True
        ticket.claimed = selected
        ticket.files = [f for f in ticket.files if f.kind != kind]
        return ticket, ""

    def finish(self, ticket: Ticket, remaining: list[RetryFile]):
        # 只把再次明确拒绝或尚未提交的项目放回。超时不再提供重试，避免双发。
        ticket.files.extend(remaining)
        ticket.claimed.clear()
        ticket.busy = False
        if not ticket.files or ticket.deadline <= time.monotonic():
            self.tickets.pop(ticket.key, None)

    def extend_delivery(self, ticket: Ticket, grace: int) -> bool:
        """协议端可能在补发返回后再读取，延长文件保留期，不延长用户可领取时间。"""
        remaining = max(0, ticket.deadline - time.monotonic())
        return mark_subdir_expires_at(
            str(self.root / f"retry_{ticket.key}"), time.time() + max(grace, remaining),
        )
