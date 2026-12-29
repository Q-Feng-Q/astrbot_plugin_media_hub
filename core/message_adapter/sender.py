"""消息发送封装，统一不同会话场景下的发送行为。"""

import asyncio
from collections.abc import AsyncIterator
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING, Any, List, Optional

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import File, Nodes, Plain, Image, Node, Record, Reply

from ..logger import logger

from ..constants import Config
from ..message_text import MAX_MESSAGE_TEXT_LENGTH, split_message_text
from ..storage.original_images import OriginalImages
from ..types import LinkBuildMeta
from .node_builder import is_pure_image_gallery, summarize_node_counts
from .shared_images import SharedImageDelivery

if TYPE_CHECKING:
    from ..config_manager import AggregationConfig


# NapCat 的 OneBot WebSocket 客户端和服务端接收上限为 50 MiB，预留 JSON 封装空间。
_ONEBOT_IMAGE_BATCH_BYTES = 48 * 1024 * 1024


class MessageDeliveryError(RuntimeError):
    """预期发送的内容全部失败。"""


class MessageSender:
    """消息发送器，封装统一的私聊/群聊发送接口。"""

    def __init__(self, originals: Optional[OriginalImages] = None,
                 shared_images: Optional[SharedImageDelivery] = None) -> None:
        self.shared_images = shared_images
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
        return [Node(name=sender_name, uin=str(sender_id), content=content)]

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
    ) -> AsyncIterator[tuple[list, list[str]]]:
        """在实际 OneBot 请求边界分批，保留每个转发节点的作者和图文顺序。"""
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
                        segment, size, token = Plain("一张图片读取失败，已跳过。"), 0, None
                    else:
                        segment, size = prepared
                        if size + 256 > _ONEBOT_IMAGE_BATCH_BYTES:
                            segment, size, token = Plain("单张图片编码后超过消息大小上限，已跳过。"), 0, None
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
        if isinstance(error, (TimeoutError, ConnectionError)):
            return False
        response = getattr(error, "result", None)
        reason = str(response or error).lower()
        if any(word in reason for word in ("timeout", "timed out", "超时", "未取得消息编号")):
            return False
        if isinstance(response, dict):
            if response.get("status") == "async" or response.get("retcode") in (1, "1"):
                return False
            return response.get("status") == "failed" or response.get("retcode") not in (None, 0, "0")
        return isinstance(error, NotImplementedError) or type(error).__name__ == "ActionFailed"

    async def _send_rejected_packet(
        self, event: AstrMessageEvent, forward: Nodes, prepared_tokens: Optional[dict[int, str]] = None,
    ) -> Optional[Exception]:
        """只补发被明确拒绝的那一批，保留图集分组，不重复之前成功的批次。"""
        logger.warning("协议端拒绝合并转发，本批改为逐条发送")
        errors = []
        for node in forward.nodes:
            tokens = [prepared_tokens[id(part)] for part in node.content if prepared_tokens and id(part) in prepared_tokens]
            if tokens:
                # 这里的图片已完成分批和编码，无需重新读取。按逐条回执登记原图。
                try:
                    await self._send_indexed(event, node.content, list(dict.fromkeys(tokens)))
                except Exception as exc:
                    errors.append(exc)
                continue
            error = await self._try_send_content(event, node.content)
            if error is not None:
                errors.append(error)
        if errors and len(errors) == len(forward.nodes):
            return errors[0]
        if errors:
            await self._finish_best_effort_delivery(
                event, label="逐条补发", expected=len(forward.nodes),
                succeeded=len(forward.nodes) - len(errors), errors=errors,
            )
        return None

    async def _try_send_content(
        self,
        event: AstrMessageEvent,
        content: List[Any],
        *,
        quote_message_id: str = "",
    ) -> Optional[Exception]:
        """按批发送，引用只附在首批，已送达的批次不重试。"""
        async def send(packet: list, tokens: list[str]) -> None:
            if tokens:
                await self._send_indexed(event, packet, tokens)
            else:
                await event.send(event.chain_result(packet))

        if self.shared_images is not None and event.get_platform_name() == "aiocqhttp":
            receipt, = await asyncio.gather(
                self.shared_images.send(event, content, quote_message_id), return_exceptions=True,
            )
            if isinstance(receipt, asyncio.CancelledError):
                raise receipt
            if isinstance(receipt, Exception):
                if isinstance(content[0], Nodes) and self._explicitly_rejected(receipt):
                    return await self._send_rejected_packet(event, content[0])
                return receipt
            if receipt is not None:
                tokens = self._tokens_in(content) if self.page_tokens else []
                if tokens:
                    await self._bind_originals(receipt, tokens)
                return None

        errors = []
        succeeded = 0
        prepared_tokens = {} if self.page_tokens and isinstance(content[0], Nodes) else None
        async for packet, tokens in self._delivery_batches(event, content, prepared_tokens=prepared_tokens):
            if quote_message_id:
                packet = [Reply(id=quote_message_id), *packet]
                quote_message_id = ""
            result, = await asyncio.gather(send(packet, tokens), return_exceptions=True)
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, Exception) and isinstance(packet[0], Nodes) and self._explicitly_rejected(result):
                result = await self._send_rejected_packet(event, packet[0], prepared_tokens)
            if isinstance(result, Exception):
                errors.append(result)
            else:
                succeeded += 1
        if errors and not succeeded:
            return errors[0]
        if errors:
            await self._finish_best_effort_delivery(
                event, label="图片分批", expected=succeeded + len(errors), succeeded=succeeded, errors=errors,
            )
        return None

    async def _finish_best_effort_delivery(
        self,
        event: AstrMessageEvent,
        *,
        label: str,
        expected: int,
        succeeded: int,
        errors: list[Exception],
    ) -> None:
        if expected <= 0 or not errors:
            return
        if succeeded <= 0:
            raise MessageDeliveryError(
                f"{label}全部发送失败（{len(errors)}项）"
            ) from errors[0]
        result = await self._try_send_content(
            event, [Plain(f"{label}有 {len(errors)} 项发送失败，其余内容已发送。")]
        )
        if result is not None:
            logger.warning(f"发送部分失败提示失败: {result}")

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
        image_send_mode: str = Config.IMAGE_SEND_MODE_ORIGINAL,
        quote_message_id: str = "",
    ) -> int:
        """按相邻链接的有效策略分组，保持消息顺序，译文紧跟对应的原文。"""
        onebot = event.get_platform_name() == "aiocqhttp"
        errors: list[Exception] = []
        succeeded = 0

        def policy(link: LinkBuildMeta) -> Optional[str]:
            if not onebot or link["is_large_media"]:
                return None
            return aggregation.mode_for(link["platform"])

        async def deliver(content: list, quote: str = "", attachment: Optional[File] = None) -> None:
            nonlocal succeeded
            if attachment is not None:
                error = await self._try_send_content(event, [attachment])
                if error is not None and self._explicitly_rejected(error):
                    logger.warning("协议端拒绝视频文件，改为发送可播放视频")
                    error = await self._try_send_content(event, content)
            else:
                error = await self._try_send_content(event, content, quote_message_id=quote)
            if error is None:
                succeeded += 1
            else:
                errors.append(error)
                logger.warning(f"解析结果发送失败：{type(error).__name__}")

        for mode, run in groupby(links, key=policy):
            group = list(run)
            counts = summarize_node_counts(
                [nodes for link in group for nodes in (link["link_nodes"], link["translations"])]
            )
            merge = mode is not None and aggregation.should_aggregate_nodes(mode=mode, **counts)
            logger.debug(f"发送 {len(group)} 条解析结果，合并={merge}，节点={counts}")
            forward_nodes = []
            standalone = []
            if merge:
                name, sender_id = self.get_sender_info(event)
            for link in group:
                contents = self._message_contents(
                    link["link_nodes"], link["preserve_order"], image_send_mode, link["separate_gallery_ids"],
                )
                contents.extend(self._message_contents(link["translations"], True, image_send_mode))
                for content in contents:
                    if not merge:
                        quote = quote_message_id if any(node is link["metadata_text_node"] for node in content) else ""
                        attachment = (
                            link.get("video_attachments", {}).get(id(content[0]))
                            if video_send_mode == "文件" else None
                        )
                        await deliver(content, quote, attachment)
                    elif isinstance(content[0], (Record, File)):
                        # 音频、文件在 OneBot 合并转发内不可靠。
                        standalone.append(content)
                    else:
                        forward_nodes.extend(self._build_forward_nodes(
                            content, name, sender_id, aggregation.forward_text_length,
                        ))
            if forward_nodes:
                await deliver([Nodes(forward_nodes)])
            for content in standalone:
                await deliver(content)

        await self._finish_best_effort_delivery(
            event, label="解析结果", expected=succeeded + len(errors), succeeded=succeeded, errors=errors,
        )
        return len(errors)

    async def send_original_images(
        self, event: AstrMessageEvent, images: list[Image], image_send_mode: str,
    ) -> None:
        """取回原图时只使用图片分组设置，不套用平台解析策略。"""
        contents = self._message_contents(images, False, image_send_mode)
        errors = []
        for content in contents:
            error = await self._try_send_content(event, content)
            if error is not None:
                errors.append(error)
        await self._finish_best_effort_delivery(
            event, label="原图", expected=len(contents), succeeded=len(contents) - len(errors), errors=errors,
        )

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
