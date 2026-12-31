"""消息发送封装，统一不同会话场景下的发送行为。"""

import asyncio
import copy
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING, Any, List, Optional

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import File, Nodes, Plain, Image, Node, Record, Reply, Video

from ..logger import logger

from ..constants import Config
from ..media_policy import separate_video
from ..message_text import MAX_MESSAGE_TEXT_LENGTH, split_message_text
from ..storage.original_images import OriginalImages
from ..storage.retry import RetryBook, RetryFile, fingerprint
from ..types import LinkBuildMeta, VideoDelivery
from .node_builder import is_pure_image_gallery, summarize_node_counts
from .shared_images import SharedImageDelivery
from . import onebot_video

if TYPE_CHECKING:
    from ..config_manager import AggregationConfig
    from ..diagnostics import ParseTrace


# NapCat 的 OneBot WebSocket 客户端和服务端接收上限为 50 MiB，预留 JSON 封装空间。
_ONEBOT_IMAGE_BATCH_BYTES = 48 * 1024 * 1024


class MessageDeliveryError(RuntimeError):
    """预期发送的内容全部失败。"""


def _response_text(error: Exception) -> str:
    response = getattr(error, "result", None)
    if isinstance(response, dict):
        fields = ("message", "msg", "wording", "error", "reason")
        info = [str(response.get(k) or "")[:1024] for k in fields]
        data = response.get("data")
        if isinstance(data, dict):
            info.extend(str(data.get(k) or "")[:1024] for k in fields)
        elif isinstance(data, str):
            info.append(data[:1024])
        return " ".join(info).casefold()
    return str(error)[:1024].casefold()


def _code(error: Exception) -> str:
    response = getattr(error, "result", None)
    value = str(response.get("retcode")) if isinstance(response, dict) else ""
    return value if value.isdecimal() and len(value) < 10 else ""


def _rejection_detail(error: Exception) -> str:
    code = _code(error)
    reason = "无法读取路径" if _path_error(error) else "接口拒绝"
    return reason + (f" · 返回码 {code}" if code else "")


def _try_new_source(error: Exception) -> bool:
    """仅在调用方确认拒绝后检查。1200 是通用错误，不能要求必须含有文件路径字样。"""
    if _path_error(error):
        return True
    text = _response_text(error)
    if _code(error) != "1200":
        return False
    if "base64" in text or "file://" in text:
        return True
    return not any(token in text for token in (
        "unsupported", "not supported", "不支持", "权限不足", "无权发送", "禁止发送", "被禁言",
    ))


def _unconfirmed(error: Exception) -> bool:
    if isinstance(error, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return True
    response = getattr(error, "result", None)
    if isinstance(response, dict) and (
        response.get("status") == "async" or response.get("retcode") in (1, "1")
    ):
        return True
    text = _response_text(error)
    return type(error).__name__ == "NetworkError" or any(
        word in text for word in ("timeout", "timed out", "超时", "未取得消息编号", "connection reset", "连接断开")
    )


def _path_error(error: Exception) -> bool:
    text = _response_text(error)
    return any(word in text for word in (
        "enoent", "eacces", "enotdir", "no such file", "file not found", "failed to read file",
        "file does not exist", "failed to open file", "invalid file path", "cannot find the file",
        "文件不存在", "文件路径不存在", "路径不存在", "无法读取", "无权读取", "找不到文件",
        "文件或目录不存在", "获取本地文件失败", "无法获取文件", "找不到指定的文件", "本地文件不可用",
        "读取文件失败", "文件读取失败", "文件路径无效", "获取文件失败", "文件下载失败", "下载文件失败",
    ))


@dataclass
class _Delivery:
    """一次发送共享同一份结果。只有最终尝试计数，补发按实际子项计数。"""

    trace: Optional["ParseTrace"] = None
    timeout: float = 0
    prefer_file: bool = True
    transport: str = "自动"
    attachments: dict[int, File] = field(default_factory=dict)
    videos: dict[int, VideoDelivery] = field(default_factory=dict)
    staged: dict[str, str] = field(default_factory=dict)
    direct_rejected: set[str] = field(default_factory=set)
    forwarded: bool = False
    split_video: bool = False
    unpacked: bool = False
    succeeded: int = 0
    errors: list[tuple[str, Exception]] = field(default_factory=list)
    skipped: dict[int, Plain] = field(default_factory=dict)
    sent_images: int = 0
    sent_videos: int = 0
    failed_images: int = 0
    retry: Optional[RetryBook] = None
    rejected: list[RetryFile] = field(default_factory=list)
    image_files: dict[int, str] = field(default_factory=dict)
    receipts: set[str] = field(default_factory=set)
    texts: set[str] = field(default_factory=set)

    def skip_image(self, text: str) -> Plain:
        marker = Plain(text)
        self.skipped[id(marker)] = marker
        self.step("跳过图片", text)
        return marker

    @staticmethod
    def parts(content):
        for node in content:
            if isinstance(node, Nodes):
                for forward in node.nodes:
                    yield from forward.content
            elif not isinstance(node, Reply):
                yield node

    def confirm(self, content, receipt=None) -> None:
        actual = [p for p in self.parts(content) if id(p) not in self.skipped]
        if not actual:
            return
        self.succeeded += 1
        self.sent_images += sum(isinstance(part, Image) for part in actual)
        self.sent_videos += sum(isinstance(part, Video) for part in actual)
        if self.retry:
            if isinstance(receipt, dict):
                receipt = receipt.get("message_id")
            if isinstance(receipt, (str, int)) and receipt:
                self.receipts.add(str(receipt))
            self.texts.update(fingerprint(p.text) for p in actual if isinstance(p, Plain) and p.text.strip())

    def fail_packet(self, kind: str, exc: Exception, content) -> None:
        for part in self.parts(content):
            if isinstance(part, Image):
                self.failed_images += 1
                path = self.image_files.get(id(part)) or getattr(part, "path", "")
                if self.retry and path and MessageSender._explicitly_rejected(exc):
                    self.rejected.append(RetryFile("image", str(path)))
        self.fail(kind, exc)

    def step(self, phase: str, detail: str) -> None:
        if self.trace is not None:
            self.trace.step(phase, detail)

    def delivery_mode(self) -> str:
        if self.unpacked:
            return "部分转发被拒，逐条补发" if self.forwarded else "转发被拒，逐条补发"
        if self.forwarded:
            return "图文合并，视频另发" if self.split_video else "合并转发"
        return ""

    def fail(self, kind: str, error: Exception) -> None:
        self.errors.append((kind, error))
        reason = "未确认送达" if _unconfirmed(error) else "发送失败"
        code = _code(error)
        detail = kind + (f" · 协议返回码 {code}" if code else "")
        self.step(reason, detail)
        logger.warning(f"{detail} · {reason}（{type(error).__name__}）")

    def describe_errors(self) -> tuple[str, str]:
        """调试结束标记只显示数量，建议留在普通提示和面板的排查步骤。"""
        unknown = sum(_unconfirmed(error) for _, error in self.errors)
        failed = len(self.errors) - unknown
        types = "、".join(dict.fromkeys(kind for kind, _ in self.errors))
        counts = []
        if failed:
            counts.append(f"发送失败 {failed} 项")
        if unknown:
            counts.append(f"未确认送达 {unknown} 项")
        advice = []
        if unknown:
            advice.append("未收到确定回执，为避免重复未重发")
        if self.transport == "仅 AstrBot" and any(
            "视频" in kind and _path_error(error) for kind, error in self.errors
        ):
            advice.append("协议端无法读取视频，请将 OneBot 视频文件传输改为自动或分块优先")
        elif any(_path_error(error) for _, error in self.errors):
            advice.append("请检查协议端能否读取共享目录或媒体中转地址")
        elif failed and "视频" in types:
            advice.append("请检查文件大小、发送权限和媒体中转设置")
        return f"{types}：" + "，".join(counts), "。".join(advice)


class MessageSender:
    """消息发送器，封装统一的私聊/群聊发送接口。"""

    def __init__(self, originals: Optional[OriginalImages] = None,
                 shared_images: Optional[SharedImageDelivery] = None,
                 inline_video_lock: Optional[asyncio.Lock] = None) -> None:
        self.shared_images = shared_images
        self.inline_video_lock = inline_video_lock or asyncio.Lock()
        self.originals = originals
        self.page_tokens: dict[str, str] = {}

    def _tokens_in(self, content: List[Any]) -> list[str]:
        tokens = []
        for node in content:
            if isinstance(node, Nodes):
                for forward in node.nodes:
                    tokens.extend(self._tokens_in(forward.content))
            elif isinstance(node, Image):
                token = self.page_tokens.get(node.file)
                if token:
                    tokens.append(token)
        return list(dict.fromkeys(tokens))

    async def _bind_originals(self, message_id: str, tokens: list[str]) -> None:
        """登记实际发送回执，索引写入失败时保留已成功送达的状态。"""
        try:
            await asyncio.to_thread(self.originals.bind, message_id, tokens)
        except OSError as exc:
            logger.warning(f"解析结果已送达，登记原图引用失败：{exc}")

    async def _send_indexed(self, event: AstrMessageEvent, content: list, tokens: list[str]) -> None:
        """取得真实发送回执；仅提供引用正文的适配器使用同消息内的结果编号。"""
        platform = event.get_platform_name()
        if platform == "aiocqhttp":
            group = event.get_group_id()
            params = {"group_id": int(group)} if group else {"user_id": int(event.get_sender_id())}
            params["self_id"] = event.get_self_id()
            target = "group" if group else "private"
            if isinstance(content[0], Nodes):
                params.update(await content[0].to_dict())
                action = f"send_{target}_forward_msg"
            else:
                # 使用框架的节点序列化，沿用本地文件、Token 图片和引用的编码。
                serialized = await Node(content=content).to_dict()
                params["message"] = serialized["data"]["content"]
                action = f"send_{target}_msg"
            receipt = await event.bot.call_action(action, **params)
            message_id = (receipt or {}).get("message_id")
        elif platform == "telegram":
            if isinstance(content[0], Nodes):
                # Telegram 没有 OneBot 合并转发组件，依次发送其内真实消息。
                for forward in content[0].nodes:
                    child_tokens = self._tokens_in(forward.content)
                    if child_tokens:
                        await self._send_indexed(event, forward.content, child_tokens)
                    else:
                        await event.send(event.chain_result(forward.content))
                return
            chat, _, thread = str(event.get_group_id() or event.get_sender_id()).partition("#")
            options = {"message_thread_id": int(thread)} if thread else {}
            for node in content:
                if isinstance(node, Reply):
                    options["reply_to_message_id"] = int(node.id)
                elif isinstance(node, Image):
                    token = self.page_tokens.get(node.file)
                    if not token:
                        await event.send(event.chain_result([node]))
                        continue
                    path = await node.convert_to_file_path()
                    with open(path, "rb") as stream:
                        receipt = await event.client.send_photo(chat_id=chat, photo=stream, **options)
                    await self._bind_originals(str(receipt.message_id), [token])
            return
        else:
            marker = Plain(" ".join(f"〔分享·{token}〕" for token in tokens))
            if isinstance(content[0], Nodes):
                content[0].nodes[0].content.append(marker)
            else:
                content = [*content, marker]
            receipt = await event.send(event.chain_result(content))
            message_id = (receipt.get("message_id") if isinstance(receipt, dict)
                          else getattr(receipt, "message_id", None))
        if message_id:
            await self._bind_originals(str(message_id), tokens)

    @staticmethod
    def _message_contents(
        nodes: List[Any], preserve_order: bool, image_send_mode: str, gallery_ids: Optional[set[int]] = None,
    ) -> List[List[Any]]:
        """按图片发送方式分组，正文穿插时不跨文字合并图片。"""
        ordered = [node for node in nodes if node is not None]
        is_gallery = not preserve_order and is_pure_image_gallery(ordered)
        if is_gallery:
            ordered = [node for node in ordered if isinstance(node, Plain)] + [
                node for node in ordered if isinstance(node, Image)
            ]
        group_images = image_send_mode == Config.IMAGE_SEND_MODE_GROUP or (
            image_send_mode == Config.IMAGE_SEND_MODE_ORIGINAL and is_gallery
        )
        contents: List[List[Any]] = []
        for node in ordered:
            in_gallery = bool(gallery_ids and id(node) in gallery_ids)
            if (
                (group_images or (in_gallery and image_send_mode == Config.IMAGE_SEND_MODE_ORIGINAL))
                and isinstance(node, Image)
                and contents
                and isinstance(contents[-1][0], Image)
                and (not gallery_ids or (id(contents[-1][0]) in gallery_ids) == in_gallery)
            ):
                contents[-1].append(node)
            else:
                contents.append([node])
        return contents

    @staticmethod
    def _build_forward_nodes(
        content: List[Any],
        sender_name: str,
        sender_id: Any,
        max_length: int = MAX_MESSAGE_TEXT_LENGTH,
    ) -> List[Node]:
        """长文拆为多个转发节点，保留全文、换行和同一合并卡片。"""
        if len(content) == 1 and isinstance(content[0], Plain):
            return [
                Node(name=sender_name, uin=str(sender_id), content=[Plain(chunk)])
                for chunk in split_message_text(
                    content[0].text, max_length=max_length
                )
            ]
        # Node 构造时会浅拷贝组件，导致协议端拒绝后无法按视频身份找到对应文件。
        # 与分批组装转发时一致，保留原组件（同一路径也可能对应不同作品名）。
        node = Node(name=sender_name, uin=str(sender_id), content=[])
        node.content.extend(content)
        return [node]

    @staticmethod
    def _image_from_reference(reference: str) -> Image:
        """根据本地路径或 Token URL 构建图片节点。"""
        text = str(reference or "").strip()
        if text.lower().startswith(("http://", "https://")):
            scheme, _, remainder = text.partition(":")
            return Image.fromURL(f"{scheme.lower()}:{remainder}")
        return Image.fromFileSystem(text)

    @staticmethod
    async def _onebot_image(image: Image) -> tuple[Image, int]:
        """按实际图片字节计算 Base64 长度，直链只读取一次。"""
        source = getattr(image, "url", None) or image.file
        if source.startswith("base64://"):
            return image, len(source) - len("base64://")
        if source.startswith(("http://", "https://", "data:")):
            encoded = await image.convert_to_base64()
            return Image.fromBase64(encoded), len(encoded)
        path = Path(await image.convert_to_file_path()) if source.startswith("file:") else Path(source)
        size = (await asyncio.to_thread(path.stat)).st_size
        return image, 4 * ((size + 2) // 3)

    async def _delivery_batches(
        self, event: AstrMessageEvent, content: list, *, prepared_tokens: Optional[dict[int, str]] = None,
        report: Optional[_Delivery] = None,
    ) -> AsyncIterator[tuple[list, list[str]]]:
        """在实际 OneBot 请求边界分批，保留每个转发节点的作者和图文顺序。"""
        if report is None:
            report = _Delivery()
        forward = bool(content) and isinstance(content[0], Nodes)
        parts = (part for node in content[0].nodes for part in node.content) if forward else content
        if (getattr(event, "get_platform_name", lambda: "")() != "aiocqhttp"
                or not any(isinstance(part, Image) for part in parts)):
            yield content, self._tokens_in(content) if self.page_tokens else []
            return
        groups = ((node, node.content) for node in content[0].nodes) if forward else [(None, content)]
        batch, tokens = [], []
        used = 0
        for node, segments in groups:
            current_node = None
            for segment in segments:
                token = None
                if isinstance(segment, Image):
                    token = self.page_tokens.get(segment.file)
                    prepared, = await asyncio.gather(self._onebot_image(segment), return_exceptions=True)
                    if isinstance(prepared, asyncio.CancelledError):
                        raise prepared
                    if isinstance(prepared, Exception):
                        logger.warning(f"发送前读取图片失败：{type(prepared).__name__}")
                        segment, size, token = report.skip_image("一张图片读取失败，已跳过。"), 0, None
                    else:
                        original = segment
                        segment, size = prepared
                        if segment is not original and report.retry:
                            report.image_files[id(segment)] = (
                                report.image_files.get(id(original)) or getattr(original, "path", "")
                            )
                        if size + 256 > _ONEBOT_IMAGE_BATCH_BYTES:
                            segment, size, token = report.skip_image("单张图片编码后超过消息大小上限，已跳过。"), 0, None
                else:
                    # JSON 转义最多占六个字节，长文本也计入转发包。
                    size = 6 * len(segment.text) if isinstance(segment, Plain) else 0
                size += 256
                if batch and used + size > _ONEBOT_IMAGE_BATCH_BYTES:
                    yield ([Nodes(batch)] if forward else batch), tokens
                    if prepared_tokens is not None:
                        prepared_tokens.clear()
                    batch, tokens, used, current_node = [], [], 0, None
                if forward:
                    if current_node is None:
                        current_node = Node(name=node.name, uin=node.uin, content=[])
                        batch.append(current_node)
                    current_node.content.append(segment)
                else:
                    batch.append(segment)
                used += size
                if token and token not in tokens:
                    tokens.append(token)
                if token and prepared_tokens is not None:
                    # 转成 Base64 后 file 已变化。只保留当前批的节点标识，避免长时间占用图片内存。
                    prepared_tokens[id(segment)] = token
        if batch:
            yield ([Nodes(batch)] if forward else batch), tokens

    @staticmethod
    def _explicitly_rejected(error: Exception) -> bool:
        """只有明确拒绝才补发。网络超时或回执丢失时，消息可能已经送达。"""
        if _unconfirmed(error):
            return False
        response = getattr(error, "result", None)
        if isinstance(response, dict):
            return response.get("status") == "failed" or response.get("retcode") not in (None, 0, "0")
        return isinstance(error, NotImplementedError) or type(error).__name__ == "ActionFailed"

    async def _post(self, event, packet: list, tokens: list[str], timeout: float = 0):
        if tokens:
            request = self._send_indexed(event, packet, tokens)
        else:
            request = event.send(event.chain_result(packet))
        if timeout:
            return await asyncio.wait_for(request, timeout)
        return await request

    async def _send_attachment(self, event, part: File, report: _Delivery):
        """区分文件暂存与实际会话投递，只有未投递或被明确拒绝时可以换路径。"""
        if report.transport == "仅 AstrBot" or not onebot_video.can_upload(event, part):
            return await self._post(event, [part], [], report.timeout)

        async def upload(source, label):
            report.step("上传群文件" if event.get_group_id() else "上传私聊文件", label)
            return await asyncio.wait_for(
                onebot_video.upload_file(event, source, part.name), report.timeout or None,
            )

        sources = []
        remote = report.staged.get(part.file_, "")
        change_source = False
        if report.transport == "分块优先":
            remote = await onebot_video.stage_once(event, part.file_, report)
        if remote:
            sources.append((remote, "协议端暂存"))
        if part.url:
            sources.append((part.url, "媒体中转"))
        sources.append((str(Path(part.file_).resolve()), "本地路径"))
        while sources:
            source, label = sources.pop(0)
            try:
                return await upload(source, label)
            except Exception as exc:
                if not self._explicitly_rejected(exc):
                    raise
                report.step("文件上传被拒", _rejection_detail(exc))
                if label == "本地路径" and _try_new_source(exc):
                    change_source = True
                    if not remote and report.transport == "自动":
                        remote = await onebot_video.stage_once(event, part.file_, report)
                        if remote:
                            sources.append((remote, "协议端暂存"))
        if change_source:
            # 一次只让一个小视频占用整包编码内存。大文件仍由分块、共享目录或中转处理。
            async with self.inline_video_lock:
                encoded = await onebot_video.encode_small_file(part.file_)
                if encoded:
                    try:
                        return await upload(encoded, "文件内容直传")
                    except Exception as exc:
                        if not self._explicitly_rejected(exc):
                            raise
                        report.step("文件内容直传被拒", _rejection_detail(exc))
                    # 两种文件来源都被拒时，直接使用可播放的视频段，避免再次提交无效路径。
                    try:
                        return await self._video_segment(event, encoded, report)
                    except Exception as exc:
                        if not self._explicitly_rejected(exc):
                            raise
                        report.step("视频内容直传被拒", _rejection_detail(exc))
                        report.direct_rejected.add(part.file_)
                    finally:
                        del encoded
        report.step("切换发送方式", "专用上传被拒，改用 AstrBot 文件组件")
        return await self._post(event, [part], [], report.timeout)

    @staticmethod
    async def _video_segment(event, source: str, report: _Delivery):
        report.step("发送视频", "视频内容直传" if source.startswith("base64://") else "协议端暂存")
        return await onebot_video.send_segments(
            event, [{"type": "video", "data": {"file": source}}], forward=False, timeout=report.timeout,
        )

    async def _portable_video(self, event, attachment: File, report: _Delivery):
        """文件接口与宿主视频组件都明确失败后，直接向 OneBot 提交独立可播放视频。"""
        local = attachment.file_
        if local not in report.direct_rejected:
            async with self.inline_video_lock:
                source = await onebot_video.encode_small_file(local)
                if source:
                    return await self._video_segment(event, source, report)
        remote = await onebot_video.stage_once(event, local, report)
        if remote:
            return await self._video_segment(event, onebot_video.remote_uri(remote), report)
        return None

    async def _send_video(self, event, video: Video, report: _Delivery) -> None:
        """单发与被拒后的补发共用策略。没有明确拒绝时绝不切换格式重试。"""
        attachment = report.attachments.get(id(video))
        info = report.videos.get(id(video), VideoDelivery())
        attempts = [("视频", video)]
        if attachment is not None:
            if report.prefer_file:
                attempts.insert(0, ("视频文件", attachment))
            elif event.get_platform_name() == "aiocqhttp":
                attempts.append(("视频文件", attachment))
        # 仅在本地路径被明确拒绝时使用公开 CDN，避免两种组件反复提交同一路径。
        backup = info.backup_url if event.get_platform_name() == "aiocqhttp" else ""
        while attempts:
            kind, part = attempts.pop(0)
            report.step("发送视频", f"{kind} · {info.size_mb:.1f} MB" if info.size_mb else kind)
            try:
                if isinstance(part, File):
                    receipt = await self._send_attachment(event, part, report)
                else:
                    receipt = await self._post(event, [part], [], report.timeout)
            except Exception as exc:
                if self._explicitly_rejected(exc):
                    if backup and _path_error(exc) and not (
                        attempts and isinstance(attempts[0][1], File) and report.transport != "仅 AstrBot"
                        and onebot_video.can_upload(event, attempts[0][1])
                    ):
                        attempts = [("视频直连", Video.fromURL(backup))]
                        backup = ""
                    if attempts:
                        report.step("切换发送方式", f"{kind}被明确拒绝，改发{attempts[0][0]}")
                        logger.info(f"协议端拒绝{kind}，改发{attempts[0][0]}")
                        continue
                    if report.transport != "仅 AstrBot" and onebot_video.can_upload(event, attachment):
                        try:
                            receipt = await self._portable_video(event, attachment, report)
                        except Exception as direct_error:
                            if not self._explicitly_rejected(direct_error):
                                report.fail("视频", direct_error)
                                return
                            exc = direct_error
                        else:
                            if receipt is not None:
                                report.confirm([video], receipt)
                                return
                    if report.retry and attachment is not None:
                        path = getattr(attachment, "file_", "") or getattr(video, "path", "")
                        if path:
                            report.rejected.append(RetryFile("video", str(path), attachment.name, info.size_mb))
                report.fail(kind, exc)
                return
            report.confirm([video], receipt)
            return

    async def _post_video_forward(self, event, forward: Nodes, report: _Delivery, tokens):
        """优先保留整条合并转发。只有明确未送达且能更换视频来源时，才再提交一次。"""
        messages = (await forward.to_dict())["messages"]
        async with self.inline_video_lock:
            await onebot_video.prepare_forward(event, forward, messages, report, _ONEBOT_IMAGE_BATCH_BYTES)
            try:
                receipt = await onebot_video.send_segments(event, messages, forward=True, timeout=report.timeout)
            except Exception as exc:
                if not self._explicitly_rejected(exc) or not _try_new_source(exc):
                    raise
                report.step("合并转发被拒", _rejection_detail(exc))
                messages = copy.deepcopy(messages)
                changed = await onebot_video.prepare_forward(
                    event, forward, messages, report, _ONEBOT_IMAGE_BATCH_BYTES, retry=True,
                )
                if not changed:
                    raise
                receipt = await onebot_video.send_segments(event, messages, forward=True, timeout=report.timeout)
        if tokens and receipt.get("message_id"):
            await self._bind_originals(str(receipt["message_id"]), tokens)
        return receipt

    async def _send_rejected_packet(
        self, event: AstrMessageEvent, forward: Nodes, report: _Delivery,
        prepared_tokens: Optional[dict[int, str]] = None,
    ) -> None:
        """只补发被明确拒绝的一批，原图索引、附件和失败计数延续到子项。"""
        videos = [p for node in forward.nodes for p in node.content if isinstance(p, Video)]
        if videos:
            body = []
            for node in forward.nodes:
                other = [p for p in node.content if not isinstance(p, Video)]
                if other:
                    clean = Node(name=node.name, uin=node.uin, content=[])
                    clean.content.extend(other)
                    body.append(clean)
            if len(body) >= 2:
                report.split_video = True
                report.step("保留图文合并", f"图文 {len(body)} 项，视频 {len(videos)} 项另发")
                combined = Nodes(body)
                tokens = list(dict.fromkeys((prepared_tokens or {}).values()))
                try:
                    if report.transport != "仅 AstrBot" and onebot_video.can_send(event):
                        payload = await combined.to_dict()
                        receipt = await onebot_video.send_segments(
                            event, payload["messages"], forward=True, timeout=report.timeout,
                        )
                        if tokens and receipt.get("message_id"):
                            await self._bind_originals(str(receipt["message_id"]), tokens)
                    else:
                        receipt = await self._post(event, [combined], tokens, report.timeout)
                except Exception as exc:
                    if self._explicitly_rejected(exc):
                        report.step("图文合并被拒", _rejection_detail(exc))
                        await self._send_rejected_packet(event, combined, report, prepared_tokens)
                    else:
                        report.fail_packet("图文合并转发", exc, [combined])
                else:
                    report.confirm([combined], receipt)
                    report.forwarded = True
                    report.step("图文合并已发送", f"{len(body)} 项")
                for video in videos:
                    await self._send_video(event, video, report)
                return
        report.unpacked = True
        logger.warning("协议端拒绝合并转发，本批改为逐条发送")
        report.step("逐条补发", f"协议端拒绝转发，本批 {len(forward.nodes)} 项")
        for node in forward.nodes:
            tokens = [prepared_tokens[id(part)] for part in node.content if prepared_tokens and id(part) in prepared_tokens]
            if tokens:
                try:
                    await self._send_indexed(event, node.content, list(dict.fromkeys(tokens)))
                except Exception as exc:
                    report.fail_packet("图片", exc, node.content)
                else:
                    report.confirm(node.content)
                continue
            await self._deliver(event, node.content, report)

    async def _deliver(
        self, event: AstrMessageEvent, content: list, report: _Delivery, quote_message_id: str = "",
    ) -> None:
        if len(content) == 1 and isinstance(content[0], Video):
            await self._send_video(event, content[0], report)
            return
        forward = isinstance(content[0], Nodes)
        if self.shared_images is not None and event.get_platform_name() == "aiocqhttp":
            try:
                receipt = await self.shared_images.send(event, content, quote_message_id)
            except Exception as exc:
                if forward and self._explicitly_rejected(exc):
                    await self._send_rejected_packet(event, content[0], report)
                else:
                    report.fail_packet("合并转发" if forward else "图片", exc, content)
                return
            if receipt is not None:
                tokens = self._tokens_in(content) if self.page_tokens else []
                if tokens:
                    await self._bind_originals(receipt, tokens)
                report.confirm(content, receipt)
                if forward:
                    report.forwarded = True
                    report.step("合并转发已发送", f"{len(content[0].nodes)} 项")
                return

        prepared = {} if self.page_tokens and forward else None
        async for packet, tokens in self._delivery_batches(event, content, prepared_tokens=prepared, report=report):
            if quote_message_id and not forward:
                packet = [Reply(id=quote_message_id), *packet]
                quote_message_id = ""
            has_video = forward and any(isinstance(c, Video) for n in packet[0].nodes for c in n.content)
            try:
                if has_video and report.transport != "仅 AstrBot" and onebot_video.can_send(event):
                    receipt = await self._post_video_forward(event, packet[0], report, tokens)
                else:
                    receipt = await self._post(event, packet, tokens, report.timeout if has_video else 0)
            except Exception as exc:
                if forward and self._explicitly_rejected(exc):
                    report.step("转发未送达", _rejection_detail(exc))
                    await self._send_rejected_packet(event, packet[0], report, prepared)
                else:
                    kind = "含视频的合并转发" if has_video else "合并转发" if forward else {
                        Image: "图片", File: "文件", Record: "音频", Plain: "文本",
                    }.get(type(content[0]), "消息")
                    report.fail_packet(kind, exc, packet)
            else:
                report.confirm(packet, receipt)
                if forward:
                    report.forwarded = True
                    report.step("合并转发已发送", f"{len(packet[0].nodes)} 项")

    async def _try_send_content(
        self, event: AstrMessageEvent, content: List[Any], *, quote_message_id: str = "",
    ) -> Optional[Exception]:
        """发送单条辅助消息，将分批或补发中的错误传回调用方。"""
        report = _Delivery()
        await self._deliver(event, content, report, quote_message_id)
        return report.errors[0][1] if report.errors else None

    async def _finish_delivery(self, event: AstrMessageEvent, report: _Delivery) -> None:
        if report.trace:
            report.trace.has_delivery = report.succeeded > 0
            report.trace.send_mode = report.delivery_mode()
            if report.videos:
                report.step("视频送达", f"视频 {report.sent_videos}/{len(report.videos)}")
            skipped = len(report.skipped)
            total = report.sent_images + report.failed_images + skipped
            if total:
                counts = f"图片 {report.sent_images}/{total}"
                if skipped:
                    counts += f"，跳过 {skipped} 张"
                if skipped or report.failed_images:
                    report.trace.image_issue = counts
                    report.trace.skipped_images = skipped
                report.step("图片送达", counts)
        if not report.errors:
            return
        issue, advice = report.describe_errors()
        summary = issue + (f"。{advice}" if advice else "")
        if report.trace is not None:
            report.trace.send_issue = issue
            report.trace.send_advice = advice
            if report.transport == "仅 AstrBot" and any(
                "视频" in kind and _path_error(error) for kind, error in report.errors
            ):
                report.trace.send_target = "message.media_display.onebot_video_transport"
            elif any(_path_error(error) for _, error in report.errors):
                report.trace.send_target = "media_relay.enable"
            elif event.get_platform_name() == "aiocqhttp" and any(
                _unconfirmed(error) and "视频" in kind for kind, error in report.errors
            ):
                report.trace.send_target = "download.onebot_video_timeout_seconds"
        if report.retry and report.rejected:
            try:
                notice = await report.retry.offer(event, report.rejected, report.receipts, report.texts)
                if notice:
                    summary = summary.rstrip("。") + "。" + notice.rstrip("。")
            except Exception as exc:
                logger.warning(f"无法创建补发记录（{type(exc).__name__}）")
        if not report.succeeded:
            raise MessageDeliveryError(summary) from report.errors[0][1]
        # 补发失败只提示一次，提示本身不计作作品发送成功。
        try:
            await self._post(event, [Plain(f"部分内容已发送。{summary}。")], [], timeout=10)
        except Exception as exc:
            logger.warning(f"部分发送失败的提示未送达（{type(exc).__name__}）")

    def get_sender_info(self, event: AstrMessageEvent) -> tuple:
        """获取发送者信息

        Args:
            event: 消息事件对象

        Returns:
            包含发送者名称和ID的元组 (sender_name, sender_id)
        """
        sender_name = "媒体解析中枢"
        platform = event.get_platform_name()
        sender_id = event.get_self_id()
        if platform not in ("wechatpadpro", "webchat", "gewechat"):
            try:
                sender_id = int(sender_id)
            except (ValueError, TypeError):
                sender_id = 10000
        return sender_name, sender_id

    async def send_body_links(self, event: AstrMessageEvent, links: list[tuple[str, str]]) -> None:
        """在 OneBot 转发中逐条展示说明和网址，其他适配器按段合并正文。"""
        if event.get_platform_name() == "aiocqhttp":
            name, sender_id = self.get_sender_info(event)
            for start in range(0, len(links), 50):
                nodes = [Node(name=name, uin=str(sender_id), content=[Plain(value)])
                         for entry in links[start:start + 50] for value in entry]
                await event.send(event.chain_result([Nodes(nodes)]))
            return
        batch = ""
        for label, url in links:
            entry = f"{label}\n{url}"
            if batch and len(batch) + len(entry) + 2 > MAX_MESSAGE_TEXT_LENGTH:
                await event.send(event.plain_result(batch))
                batch = ""
            batch = f"{batch}\n\n{entry}" if batch else entry
        if batch:
            await event.send(event.plain_result(batch))

    async def send_results(
        self,
        event: AstrMessageEvent,
        links: list[LinkBuildMeta],
        *,
        aggregation: "AggregationConfig",
        video_send_mode: str = "文件",
        onebot_video_transport: str = "自动",
        image_send_mode: str = Config.IMAGE_SEND_MODE_ORIGINAL,
        quote_message_id: str = "",
        forward_video_limit_mb: float = Config.FORWARD_VIDEO_LIMIT_MB,
        onebot_video_timeout_seconds: float = Config.ONEBOT_VIDEO_TIMEOUT_SECONDS,
        trace: Optional["ParseTrace"] = None,
        retry_book: Optional[RetryBook] = None,
    ) -> int:
        """按相邻链接的有效策略分组，补发的子项与正常单发共用回执统计。"""
        onebot = event.get_platform_name() == "aiocqhttp"
        report = _Delivery(
            trace=trace, timeout=onebot_video_timeout_seconds if onebot else 0,
            prefer_file=video_send_mode == "文件", retry=retry_book,
            transport=onebot_video_transport if onebot else "自动",
        )
        for link in links:
            report.attachments.update(link.get("video_attachments", {}))
            report.videos.update(link.get("video_delivery", {}))
            report.image_files.update(link.get("image_files", {}))
        separate_videos = {
            key for key, info in report.videos.items()
            if separate_video(info.size_mb, forward_video_limit_mb)
        }

        def policy(link: LinkBuildMeta) -> Optional[str]:
            if not onebot or link["is_large_media"]:
                return None
            return aggregation.mode_for(link["platform"])

        for mode, run in groupby(links, key=policy):
            group = list(run)
            counts = summarize_node_counts([
                [part for part in nodes if id(part) not in separate_videos]
                for link in group for nodes in (link["link_nodes"], link["translations"])
            ])
            merge = mode is not None and aggregation.should_aggregate_nodes(mode=mode, **counts)
            logger.debug(f"发送 {len(group)} 条解析结果，合并={merge}，节点={counts}")
            forward_nodes = []
            standalone = []
            split_video = False
            body_quote = ""
            if merge:
                name, sender_id = self.get_sender_info(event)
            for link in group:
                contents = self._message_contents(
                    link["link_nodes"], link["preserve_order"], image_send_mode, link["separate_gallery_ids"],
                )
                contents.extend(self._message_contents(link["translations"], True, image_send_mode))
                for content in contents:
                    part = content[0]
                    if not merge:
                        quote = quote_message_id if any(node is link["metadata_text_node"] for node in content) else ""
                        await self._deliver(event, content, report, quote)
                        continue
                    if isinstance(part, (Record, File)):
                        standalone.append(content)
                    elif isinstance(part, Video) and id(part) in separate_videos:
                        split_video = True
                        report.split_video = True
                        size = report.videos[id(part)].size_mb
                        report.step("视频单发", f"{size:.1f} MB 达到转发拆分阈值")
                        standalone.append(content)
                    else:
                        if part is link["metadata_text_node"]:
                            body_quote = quote_message_id
                        forward_nodes.extend(self._build_forward_nodes(
                            content, name, sender_id, aggregation.forward_text_length,
                        ))
            if (split_video and len(forward_nodes) == 1 and len(forward_nodes[0].content) == 1
                    and isinstance(forward_nodes[0].content[0], Plain)):
                # 拆出大视频后只剩一段文字时直接发送，避免再次构造单节点转发。
                await self._deliver(event, forward_nodes[0].content, report, body_quote)
            elif forward_nodes:
                await self._deliver(event, [Nodes(forward_nodes)], report)
            for content in standalone:
                await self._deliver(event, content, report)

        await self._finish_delivery(event, report)
        return len(report.errors) + len(report.skipped)

    async def retry_file(self, event, item: RetryFile, url: str, cfg, trace) -> str:
        """依次重发领取的文件，只对明确拒绝的项保留再次领取资格。"""
        report = _Delivery(
            trace=trace, prefer_file=cfg.message.media_display.video_send_mode == "文件",
            transport=cfg.message.media_display.onebot_video_transport,
            timeout=cfg.download.onebot_video_timeout_seconds if event.get_platform_name() == "aiocqhttp" else 0,
        )
        if item.kind == "video":
            part = Video.fromURL(url) if url else Video.fromFileSystem(item.path)
            report.attachments[id(part)] = File(name=item.name, file=item.path, url=url)
            report.videos[id(part)] = VideoDelivery(item.size_mb)
        else:
            part = self._image_from_reference(url or item.path)
        await self._deliver(event, [part], report)
        if report.skipped:
            return "skipped"
        if not report.errors:
            return "sent"
        return "rejected" if self._explicitly_rejected(report.errors[0][1]) else "unknown"

    async def send_original_images(
        self, event: AstrMessageEvent, images: list[Image], image_send_mode: str,
    ) -> None:
        """取回原图时只使用图片分组设置，不套用平台解析策略。"""
        report = _Delivery()
        for content in self._message_contents(images, False, image_send_mode):
            await self._deliver(event, content, report)
        await self._finish_delivery(event, report)

    async def send_zip_result(
        self,
        event: AstrMessageEvent,
        archive_path: str,
    ) -> None:
        """发送本地 ZIP 文件。

        Args:
            event: 消息事件对象。
            archive_path: 已生成的 ZIP 文件路径。
        """
        try:
            from astrbot.api.message_components import File
        except ImportError as exc:
            raise RuntimeError("当前 AstrBot 版本不支持文件消息组件") from exc

        file_component = File(
            name=Path(archive_path).name,
            file=archive_path,
        )
        await event.send(event.chain_result([file_component]))
