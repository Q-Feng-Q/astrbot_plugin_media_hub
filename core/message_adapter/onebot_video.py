"""OneBot 文件上传及 NapCat 分块暂存。暂存本身不向会话投递消息。"""

import base64
import hashlib
import inspect
import os
import uuid
from pathlib import Path, PureWindowsPath

from ..downloader.fileio import run_blocking

CHUNK_BYTES = 512 * 1024
# 24 MiB 编码后为 32 MiB。只为不支持分块、又无法读取共享路径的协议端使用。
INLINE_BYTES = 24 * 1024 * 1024


class UploadRejected(RuntimeError):
    def __init__(self, response: dict):
        super().__init__("协议端拒绝文件上传")
        self.result = response


def can_upload(event, attachment) -> bool:
    return (
        event.get_platform_name() == "aiocqhttp"
        and bool(getattr(attachment, "file_", ""))
        and inspect.iscoroutinefunction(getattr(getattr(event, "bot", None), "call_action", None))
        and str(event.get_group_id() or event.get_sender_id() or "").isdigit()
    )


async def _call(event, action, **params):
    result = await event.bot.call_action(action, self_id=event.get_self_id(), **params)
    # aiocqhttp 通常已解包 data，兼容保留完整回执的适配器。
    if isinstance(result, dict) and ("retcode" in result or result.get("status") in ("async", "failed", "ok")):
        if result.get("status") == "async" or result.get("retcode") in (1, "1"):
            raise TimeoutError("未取得消息编号")
        if result.get("status") == "failed" or result.get("retcode") not in (0, "0", None):
            raise UploadRejected(result)
        return result.get("data", result)
    if result is False:
        raise UploadRejected({"status": "failed"})
    return result


async def upload_file(event, source: str, name: str):
    """使用协议端专用群文件或私聊文件接口，避免把本地路径重新包装为回调 URL。"""
    group = event.get_group_id()
    if group:
        result = await _call(event, "upload_group_file", file=source, name=name, group_id=int(group))
    else:
        result = await _call(event, "upload_private_file", file=source, name=name, user_id=int(event.get_sender_id()))
    if hasattr(event, "_has_send_oper"):
        event._has_send_oper = True
    return result


def _digest(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_BYTES):
            digest.update(chunk)
            size += len(chunk)
    if not size:
        raise ValueError("视频文件为空")
    return size, digest.hexdigest()


def _encode_small_file(local: str) -> str:
    with Path(local).open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if not 0 < size <= INLINE_BYTES:
            return ""
        data = stream.read(size + 1)
        if len(data) != size:
            raise OSError("视频文件在传输前发生变化")
    return "base64://" + base64.b64encode(data).decode("ascii")


async def encode_small_file(local: str) -> str:
    return await run_blocking(_encode_small_file, local)


async def stage_file(event, local: str, step, timeout: float) -> str:
    """分块把文件放入协议端临时目录。只有校验完成的绝对路径可用于后续投递。"""
    path = Path(local).resolve(strict=True)
    size, digest = await run_blocking(_digest, path)
    count = (size + CHUNK_BYTES - 1) // CHUNK_BYTES
    stream_id = str(uuid.uuid4())
    # 接口字段与 NapCat 的 test_upload_stream.py 一致。逐块等待确认，内存与文件大小无关。
    with path.open("rb") as source:
        for index in range(count):
            chunk = await run_blocking(source.read, CHUNK_BYTES)
            if not chunk:
                raise OSError("分块读取中断")
            received = await _call(
                event, "upload_file_stream", stream_id=stream_id, chunk_index=index,
                total_chunks=count, file_size=size, filename=path.name,
                expected_sha256=digest, file_retention=max(300, int(timeout) + 60) * 1000,
                chunk_data=base64.b64encode(chunk).decode("ascii"),
            )
            if not isinstance(received, dict) or int(received.get("received_chunks", 0)) != index + 1:
                raise ValueError("协议端未确认分块")
            if (index + 1) % max(1, count // 4) == 0 or index + 1 == count:
                step("传输视频分块", f"{index + 1}/{count}")
    result = await _call(event, "upload_file_stream", stream_id=stream_id, is_complete=True)
    if not isinstance(result, dict) or result.get("status") != "file_complete":
        raise ValueError("协议端未完成文件合并")
    if int(result.get("file_size", -1)) != size or str(result.get("sha256", "")).casefold() != digest:
        raise ValueError("分块合并校验失败")
    remote = str(result.get("file_path") or "")
    if not remote or "\x00" in remote or not (os.path.isabs(remote) or PureWindowsPath(remote).is_absolute()):
        raise ValueError("协议端未返回有效暂存路径")
    return remote
