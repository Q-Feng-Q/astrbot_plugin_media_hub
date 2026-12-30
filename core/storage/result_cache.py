"""按作品复用已准备的消息。磁盘仅保存可展示数据和本地文件，不持久化请求上下文。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..downloader.fileio import run_blocking
from ..logger import logger
from ..metadata_visibility import display_url
from ..types import MediaMetadata
from .cache_marker import has_marker, mark_subdir_expires_at, stamp_subdir
from .parse_record import ParseRecordManager


_FOLDER = re.compile(r"result_[a-f0-9]{32}")
_KEY = re.compile(r"[a-f0-9]{64}")
_BV = re.compile(r"/video/(BV[0-9A-Za-z]{10}|av[0-9]+)/?", re.I)
_SECRET = re.compile(r"auth|token|sign|cookie|password|credential|api[_-]?key|session|xsec|w_rid|wts", re.I)
_EXCLUDE = {
    "source_url", "resolved_url", "url", "proxy_url", "file_paths", "original_image_paths",
    "video_decryption_keys", "file_token_urls", "use_file_token_service", "repository_snapshot",
    "readme_url", "readme_selector", "video_cover_urls", "author_avatar_url",
    "image_headers", "video_headers", "audio_headers", "video_urls", "image_urls", "audio_urls",
}
_FIELDS = set(MediaMetadata.__annotations__) - _EXCLUDE
_KINDS = ("video", "image", "audio")


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _public_url(url: str) -> str:
    """保留作品地址和功能参数，过滤账号信息和常见临时凭据。"""
    parsed = urlsplit(url)
    if not parsed.netloc:
        return url
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if not _SECRET.search(k)]
    return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, urlencode(params), ""))


def work_key(url: str, parser: str) -> str:
    """与限频共用规范化，B 站视频的分享来源、起播秒数等不影响作品身份。"""
    if parser == "bilibili":
        parsed = urlsplit(url)
        match = _BV.fullmatch(parsed.path)
        if match and (parsed.hostname == "bilibili.com" or (parsed.hostname or "").endswith(".bilibili.com")):
            page = dict(parse_qsl(parsed.query)).get("p") or "1"
            return f"bilibili:{match.group(1)}:{page}"
    return ParseRecordManager.build_link_key(url, parser)


def content_profile(config: dict) -> str:
    """解析内容、权限凭据或渲染变化时失效，切换发送方式不需要重下媒体。"""
    def group(value):
        return value if isinstance(value, dict) else {}
    config = group(config)
    message = group(config.get("message"))
    media = group(message.get("media_display"))
    download = group(config.get("download"))
    parsers = group(config.get("parsers"))
    profile = {
        k: config.get(k) for k in ("bilibili_enhanced", "pixiv", "wechat", "steam", "translation")
    }
    profile.update({
        "parsers": {k: v for k, v in parsers.items() if k != "favorites"},
        "message": {k: message.get(k) for k in ("text_metadata", "hot_comments")},
        "media": {k: media.get(k) for k in ("video_cover_only", "send_douyin_music", "interleave_images")},
        "download": {k: v for k, v in download.items() if k.startswith("max_") or k == "video_duration_limit_reply"},
    })
    return _hash(json.dumps(profile, sort_keys=True, ensure_ascii=False, default=str))


def _visible(item: dict) -> dict:
    data = {k: item[k] for k in _FIELDS if k in item}
    data["url"] = _public_url(display_url(item))
    if item.get("resolved_url"):
        data["resolved_url"] = _public_url(item["resolved_url"])
    # 本地节点按照位置与 file_paths 对齐。下载地址和请求头不再用于缓存命中。
    for kind in _KINDS:
        data[kind + "_urls"] = [["cached:" + kind] for _ in item.get(kind + "_urls") or ()]
    return data


def _incomplete(item: dict) -> bool:
    """仅缓存完整作品，平台临时不可用、仅试看或登录失效的提示不阻挡后续重试。"""
    return bool(item.get("error") or item.get("has_access_denied") or item.get("is_preview_only")
                or item.get("access_status") in ("unavailable", "restricted", "preview_only")
                or any(item.get(f"failed_{kind}_count") for kind in _KINDS))


@dataclass
class ResultBatch:
    cache: ResultCache
    namespace: str
    links: list = field(default_factory=list)
    hits: dict = field(default_factory=dict)
    owned: set = field(default_factory=set)
    aliases: dict = field(default_factory=dict)
    busy: int = 0
    notified: bool = False

    def key(self, url, parser):
        return _hash(self.namespace + ":" + work_key(url, parser))

    def release(self):
        self.cache.pending.difference_update(self.owned)
        self.owned.clear()

    def finish_group(self, group):
        """先完成的作品可以马上复用，后续慢链接不再占用它的进行中状态。"""
        keys = {self.key(url, parser.name) for url, parser in group}
        for key in tuple(keys):
            entry = self.cache.index.get(key)
            if entry:
                keys.update(entry.keys)
        released = self.owned.intersection(keys)
        self.cache.pending.difference_update(released)
        self.owned.difference_update(released)

    async def resolve(self, items):
        """短链解析后再检查正式地址。不同短链同时到达时只有一份会进入下载。"""
        if not self.cache.enabled:
            return items
        kept = []
        for item in items:
            if item.get("error") or item.get("_cache_hit"):
                kept.append(item)
                continue
            source = item.get("source_url") or item.get("url")
            parser = item["parser_name"]
            final = item.get("resolved_url") or item.get("url") or source
            primary = self.key(source, parser)
            alias = self.key(final, parser)
            if alias not in self.owned:
                if alias in self.cache.pending:
                    self.busy += 1
                    continue
                self.cache.pending.add(alias)
                self.owned.add(alias)
                found = await self.cache.read(alias)
                if found:
                    await self.cache.add_alias(alias, primary)
                    found["source_url"] = source
                    kept.append(found)
                    continue
            self.aliases.setdefault(alias, set()).update((primary, alias))
            kept.append(item)
        return kept


@dataclass
class Entry:
    path: Path
    created: float
    expires: float
    keys: set[str]


class ResultCache:
    def __init__(self, root: str, seconds: int, profile: str, grace: int = 0):
        self.root = Path(root).resolve() if root else None
        self.seconds = max(0, seconds)
        self.profile = profile
        self.grace = max(0, grace)
        self.pending: set[str] = set()
        self.index: dict[str, Entry] = {}
        self._loaded = False
        self._lock = asyncio.Lock()

    @property
    def enabled(self):
        return bool(self.seconds and self.root)

    def clear(self):
        self.index.clear()
        self._loaded = False

    def owns(self, path):
        return bool(path and self.root and _FOLDER.fullmatch(Path(path).parent.name)
                    and Path(path).parent.parent == self.root)

    async def begin(self, links, namespace="") -> ResultBatch:
        """同一事件循环中先占位再读取文件，并发请求不会同时启动同一作品。"""
        batch = ResultBatch(self, self.profile + namespace)
        try:
            for url, parser in links:
                key = batch.key(url, parser.name)
                if key in batch.owned:
                    continue
                if key in self.pending:
                    batch.busy += 1
                    continue
                batch.owned.add(key)
                self.pending.add(key)
                batch.links.append((url, parser))
            for url, parser in batch.links:
                found = await self.read(batch.key(url, parser.name))
                if found:
                    found["source_url"] = url
                    batch.hits[url] = found
            return batch
        except BaseException:
            batch.release()
            raise

    def _load_index(self):
        if self._loaded:
            return
        now = time.time()
        for path in self.root.glob("result_*"):
            if not _FOLDER.fullmatch(path.name) or path.is_symlink() or not has_marker(str(path)):
                continue
            try:
                index = path / "index.json"
                if index.is_symlink():
                    continue
                data = json.loads(index.read_text("utf-8"))
                if data["v"] != 1:
                    continue
                created = float(data["created"])
                old = float(data["expires"])
                if not 0 < created <= now < old or not math.isfinite(old):
                    continue
                keys = data["keys"]
                if not isinstance(keys, list) or not keys or not all(_KEY.fullmatch(k) for k in keys):
                    continue
                entry = Entry(path, created, created + self.seconds, set(keys))
                if old != entry.expires:
                    # 时间窗从首次生成时算起。修改设置可以调整还未过期的作品，
                    # 但不能复活已过期的结果，也不能打断上一次尚未读完的文件。
                    if not mark_subdir_expires_at(str(path), max(entry.expires, now + self.grace)):
                        continue
                    self._save_index(entry)
                if entry.expires <= now:
                    continue
                for key in entry.keys:
                    if key not in self.index or self.index[key].created < created:
                        self.index[key] = entry
            except (OSError, ValueError, TypeError, KeyError, OverflowError):
                continue
        self._loaded = True

    async def restore(self):
        """重载设置后，在第一次清理过期目录之前同步时间窗。"""
        if self.enabled and not self._loaded:
            async with self._lock:
                try:
                    await run_blocking(self._load_index)
                except OSError:
                    logger.warning("暂时无法恢复结果缓存，将在收到链接后重试")

    @staticmethod
    def _save_index(entry: Entry):
        data = {"v": 1, "created": entry.created, "expires": entry.expires, "keys": sorted(entry.keys)}
        temp = entry.path / (uuid.uuid4().hex + ".tmp")
        temp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temp, entry.path / "index.json")

    async def add_alias(self, key, alias):
        async with self._lock:
            entry = self.index.get(key)
            if entry and alias not in entry.keys and len(entry.keys) < 128:
                entry.keys.add(alias)
                self.index[alias] = entry
                try:
                    await run_blocking(self._save_index, entry)
                except OSError:
                    logger.debug("短链别名未能写入，下次将重新确认")

    def prune(self):
        now = time.time()
        self.index = {k: row for k, row in self.index.items() if row.expires > now}

    def _read(self, key):
        self._load_index()
        entry = self.index.get(key)
        if not entry:
            return None
        now = time.time()
        try:
            if not entry.created <= now < entry.expires:
                return None
            folder = entry.path
            if folder.is_symlink() or not has_marker(str(folder)):
                return None
            record = folder / "result.json"
            if record.is_symlink():
                return None
            payload = json.loads(record.read_text("utf-8"))
            files = []
            for name, length, modified in payload["assets"]:
                if not re.fullmatch(r"asset_[0-9]+(?:\.[A-Za-z0-9]+)?", name):
                    return None
                path = folder / name
                if path.is_symlink() or not path.is_file():
                    return None
                stat = path.stat()
                if stat.st_size != length or stat.st_mtime_ns != modified or not length:
                    return None
                files.append(str(path))
            item = payload["item"]
            if (not isinstance(item, dict) or not item.get("parser_name")
                    or not isinstance(item.get("url"), str) or _incomplete(item)):
                return None
            def asset(i):
                if type(i) is not int or i < 0:
                    raise ValueError("本地文件索引无效")
                return files[i]

            item["file_paths"] = [asset(i) if i is not None else None for i in payload["files"]]
            item["original_image_paths"] = {asset(i): asset(j) for i, j in payload["originals"]}
            item["_cache_hit"] = True
            item["_cache_translation"] = payload.get("translation")
            card = payload.get("card")
            if card:
                card["pages"] = [asset(i) for i in card["pages"]]
                card["originals"] = [asset(i) for i in card.get("originals", [])]
                item["_cache_card"] = card
            # 文件在到期前一刻被协议端领取时只延长物理保护期，逻辑到期时间不变。
            if files and now + self.grace > entry.expires:
                mark_subdir_expires_at(str(folder), now + self.grace)
            return item
        except (OSError, KeyError, TypeError, ValueError, IndexError):
            return None

    async def read(self, key):
        if not self.enabled:
            return None
        async with self._lock:
            try:
                return await run_blocking(self._read, key)
            except OSError:
                logger.warning("结果缓存读取失败，重新解析作品")
                return None

    def _write(self, item, translated, keys):
        folder = self.root / ("result_" + uuid.uuid4().hex)
        folder.mkdir(mode=0o700)
        stamp_subdir(str(folder))
        saved = False
        try:
            assets = []
            positions = {}

            def keep(value):
                if not value:
                    return None
                source = Path(value).resolve(strict=True)
                if source in positions:
                    return positions[source]
                if not source.is_relative_to(self.root) or not source.is_file():
                    raise ValueError("文件位于缓存目录之外")
                suffix = source.suffix if re.fullmatch(r"\.[A-Za-z0-9]+", source.suffix) else ""
                pos = len(assets)
                target = folder / f"asset_{pos}{suffix}"
                try:
                    os.link(source, target)
                except OSError:
                    shutil.copyfile(source, target)
                stat = target.stat()
                if not stat.st_size:
                    raise ValueError("不能复用空文件")
                assets.append((target.name, stat.st_size, stat.st_mtime_ns))
                positions[source] = pos
                return pos

            payload = {
                "item": _visible(item), "translation": _visible(translated) if translated else None,
                "assets": assets, "files": [keep(p) for p in item.get("file_paths") or []],
                "originals": [(keep(k), keep(v)) for k, v in (item.get("original_image_paths") or {}).items()],
            }
            card = item.get("_cache_card")
            if card:
                payload["card"] = {
                    **card, "pages": [keep(p) for p in card["pages"]],
                    "originals": [keep(p) for p in card.get("originals", [])],
                }
            (folder / "result.json").write_text(
                json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")), encoding="utf-8",
            )
            now = time.time()
            entry = Entry(folder, now, now + self.seconds, set(keys))
            if not mark_subdir_expires_at(str(folder), entry.expires):
                raise OSError("无法设置缓存到期时间")
            self._save_index(entry)
            saved = True
            return entry
        finally:
            if not saved:
                shutil.rmtree(folder, ignore_errors=True)

    async def store(self, batch, item, translated=None):
        if not self.enabled or item.get("_cache_hit") or _incomplete(item):
            return False
        if item.get("_enable_rich_media", True):
            offset = 0
            paths = item.get("file_paths") or []
            for kind in _KINDS:
                count = len(item.get(kind + "_urls") or [])
                modes = item.get(kind + "_modes") or []
                # 不用丢失的文件、失败提示或可能过期的远程直链替代完整作品。
                for position in range(count):
                    if (position >= len(modes) or modes[position] != "local"
                            or offset + position >= len(paths) or not paths[offset + position]):
                        return False
                offset += count
        final = item.get("resolved_url") or item.get("url") or item.get("source_url")
        key = batch.key(final, item["parser_name"])
        keys = batch.aliases.get(key, {key})
        async with self._lock:
            try:
                entry = await run_blocking(self._write, item, translated, keys)
            except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
                logger.warning(f"保存解析结果失败，继续本次发送（{type(exc).__name__}）")
                return False
            for value in keys:
                self.index[value] = entry
        return True
