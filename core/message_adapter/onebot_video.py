"""OneBot 视频消息、文件上传及 NapCat 分块暂存。暂存本身不向会话投递消息。"""

import asyncio
import base64
import hashlib
import inspect
import os
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath

from ..downloader.fileio import run_blocking

CHUNK_BYTES = 512 * 1024
# 24 MiB 编码后为 32 MiB，此外还需计入同一转发包里的图片和文本。
INLINE_BYTES = 24 * 1024 * 1024


class UploadRejected(RuntimeError):
    def __init__(self, response: dict):
        super().__init__("协议端拒绝文件上传")
        self.result = response


def can_send(event) -> bool:
    return (
        event.get_platform_name() == "aiocqhttp"
        and inspect.iscoroutinefunction(getattr(getattr(event, "bot", None), "call_action", None))
        and str(event.get_group_id() or event.get_sender_id() or "").isdigit()
    )


def can_upload(event, attachment) -> bool:
    return bool(getattr(attachment, "file_", "")) and can_send(event)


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


async def send_segments(event, segments: list, *, forward: bool, timeout: float):
    """直接提交视频段，避免宿主把已编码的视频或协议端路径再次注册为本机回调。"""
    group = event.get_group_id()
    target = "group" if group else "private"
    params = {"group_id": int(group)} if group else {"user_id": int(event.get_sender_id())}
    params["messages" if forward else "message"] = segments
    action = f"send_{target}_forward_msg" if forward else f"send_{target}_msg"
    result = await asyncio.wait_for(_call(event, action, **params), timeout or None)
    if hasattr(event, "_has_send_oper"):
        event._has_send_oper = True
    # aiocqhttp 会将 status=async 解包为 None，不把没有回执的请求当成拒绝或成功。
    if not isinstance(result, dict) or not any(result.get(k) for k in ("message_id", "forward_id", "res_id")):
        raise TimeoutError("未取得消息编号")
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


def _encode_small_file(local: str, budget: int) -> str:
    with Path(local).open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if not 0 < size <= min(INLINE_BYTES, budget):
            return ""
        data = stream.read(size + 1)
        if len(data) != size:
            raise OSError("视频文件在传输前发生变化")
    return "base64://" + base64.b64encode(data).decode("ascii")


async def encode_small_file(local: str, budget: int | None = None) -> str:
    try:
        return await run_blocking(_encode_small_file, local, INLINE_BYTES if budget is None else budget)
    except OSError:
        return ""


def remote_uri(remote: str) -> str:
    """协议端与 AstrBot 可以运行在不同系统，禁止在本机解析协议端绝对路径。"""
    path = PureWindowsPath(remote)
    return (path if path.is_absolute() else PurePosixPath(remote)).as_uri()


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
    if not remote or "\x00" in remote or not (
        PurePosixPath(remote).is_absolute() or PureWindowsPath(remote).is_absolute()
    ):
        raise ValueError("协议端未返回有效暂存路径")
    return remote


async def stage_once(event, local: str, report) -> str:
    """同一批的转发、文件和视频消息共用暂存结果，包括分块不可用的情况。"""
    if local not in report.staged:
        report.step("准备分块上传", "传输到协议端临时目录")
        try:
            report.staged[local] = await asyncio.wait_for(
                stage_file(event, local, report.step, report.timeout), report.timeout or None,
            )
        except Exception as exc:
            report.staged[local] = ""
            result = getattr(exc, "result", None)
            code = str(result.get("retcode")) if isinstance(result, dict) else ""
            detail = f"返回码 {code}" if code.isdecimal() and len(code) < 10 else type(exc).__name__
            report.step("分块暂存不可用", detail)
    return report.staged[local]


def forward_budget(messages: list, limit: int) -> int:
    """在已有图片和文字之外可直传的原始视频字节。大小以实际序列化内容为准。"""
    available = limit - 1024
    raw_limit = INLINE_BYTES
    for node in messages:
        available -= 256
        for segment in node["data"]["content"]:
            data = segment["data"]
            available -= 256
            source = data.get("file") or ""
            available -= len(source) + 6 * len(data.get("text") or "")
            # 重试时原包可能已有其他内联视频，预先扣除，避免更换前面的来源后整包超限。
            if segment["type"] == "video" and source.startswith("base64://"):
                raw_limit -= (len(source) - 9) // 4 * 3
    return max(0, min(raw_limit, available // 4 * 3))


async def _forward_source(event, report, part, previous: str, remaining: int, retry: bool) -> str:
    """自动优先使用已配置的中转或内联内容，分块优先时先取得协议端路径。"""
    attachment = report.attachments.get(id(part))
    local = getattr(attachment, "file_", "") or getattr(part, "path", "")
    if not local:
        return previous
    if not retry:
        if report.transport == "分块优先":
            staged = await stage_once(event, local, report)
            if staged:
                return remote_uri(staged)
        if previous.startswith(("https://", "http://")):
            return previous
    if not previous.startswith("base64://") and remaining > 0:
        contents = await encode_small_file(local, remaining)
        if contents:
            return contents
    if retry:
        staged = await stage_once(event, local, report)
        if staged and remote_uri(staged) != previous:
            return remote_uri(staged)
        # 有的协议端可读共享目录，但不支持分块或在合并转发内解析 Base64。
        return part.file or previous
    return previous


async def prepare_forward(event, forward, messages, report, limit: int, *, retry=False) -> bool:
    """原节点保留供回退和引用映射。只改线上视频段，重试必须实际换一种来源。"""
    remaining = forward_budget(messages, limit)
    changed = False
    labels = []
    for node, encoded in zip(forward.nodes, messages, strict=True):
        for part, segment in zip(node.content, encoded["data"]["content"], strict=True):
            if segment["type"] != "video":
                continue
            previous = segment["data"]["file"]
            source = await _forward_source(event, report, part, previous, remaining, retry)
            if source.startswith("base64://"):
                label = "视频内容直传"
                if source != previous:
                    remaining -= (len(source) - 9) // 4 * 3
            elif source.startswith(("http://", "https://")):
                label = "媒体中转"
            elif source == part.file:
                label = "本地路径"
                # AstrBot 4.24 的 file:/// 后直接拼接系统路径。只规范化 OneBot 报文，
                # 保留组件原值，供依赖旧版路径格式的宿主与其他平台使用。
                if part.path and source.startswith("file:"):
                    source = Path(part.path).absolute().as_uri()
            else:
                label = "协议端暂存"
            changed |= source != previous
            segment["data"] = {"file": source}
            if label not in labels:
                labels.append(label)
    if not retry or changed:
        report.step("重试合并转发" if retry else "合并转发", f"{len(messages)} 项 · {'、'.join(labels)}")
    return changed
