"""面板的只读诊断。与会话共用解析器工厂，不进入消息发送、限频或 AI 流程。"""

from __future__ import annotations

import asyncio
import ipaddress
import math
import shutil
import subprocess
import time
from collections import deque
from urllib.parse import urlsplit

import aiohttp
from yarl import URL

from .diagnostics import Activity, failure_advice
from .downloader.image_format import detect_supported_image_format
from .downloader.utils import check_cache_dir_available, extract_size_from_headers, request_url, strip_media_prefixes
from .logger import logger
from .media_policy import exceeds_limit, expected_video_mode
from .parser import ParserManager
from .parser.utils import is_share_host

PROBE_SECONDS = 45
SAMPLE_SIZE = 8192
MEDIA = (("video", "视频"), ("image", "图片"), ("audio", "音频"))


def _public_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_global and not address.is_multicast and not address.is_reserved


def _http_address(url: URL) -> bool:
    return (url.scheme in ("http", "https") and bool(url.raw_host)
            and url.user is None and url.password is None and url.port in (80, 443))


class _ProbeConnector(aiohttp.TCPConnector):
    """校验实际连接的 DNS 结果，包括短链跳转。仅允许使用已保存的代理。"""

    def __init__(self, proxy: str = ""):
        self._allowed_proxy = None
        if proxy:
            try:
                endpoint = URL(proxy)
                if endpoint.scheme in ("http", "https") and endpoint.raw_host:
                    self._allowed_proxy = (endpoint.raw_host, endpoint.port)
            except ValueError:
                pass
        super().__init__(limit=8)

    async def connect(self, req, *args, **kwargs):
        if not _http_address(req.url) or (req.url.raw_host, req.url.port) == self._allowed_proxy:
            raise aiohttp.ClientConnectionError("不支持该测试地址")
        if req.proxy is not None:
            if (req.proxy.raw_host, req.proxy.port) != self._allowed_proxy:
                raise aiohttp.ClientConnectionError("代理与已保存设置不一致")
            # 代理负责最终解析，先拒绝本机能解析到的内网目的地址。
            await self._resolve_host(req.url.raw_host, req.url.port)
        return await super().connect(req, *args, **kwargs)

    async def _resolve_host(self, host, port, *args, **kwargs):
        addresses = await super()._resolve_host(host, port, *args, **kwargs)
        if (host, port) != self._allowed_proxy and (
            not addresses or not all(_public_ip(row["host"]) for row in addresses)
        ):
            raise aiohttp.ClientConnectionError("仅可测试公网作品")
        return addresses


async def _sample(session, raw: str, kind: str, headers: dict, proxy: str | None, *, info=None) -> str:
    """只读一个媒体前缀。DASH 取视频轨，HLS 只验证清单。"""
    url = request_url(strip_media_prefixes(raw))
    if not _http_address(url):
        return "媒体地址无效"
    request_headers = {k: v for k, v in headers.items()
                       if k.lower() not in {"range", "host", "authorization", "proxy-authorization"}}
    request_headers.update({"Range": f"bytes=0-{SAMPLE_SIZE - 1}", "Accept-Encoding": "identity"})
    async with session.get(
        url, headers=request_headers, proxy=proxy, allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=6), auto_decompress=False,
    ) as response:
        if response.status not in (200, 206):
            return f"HTTP {response.status}"
        data = bytearray()
        while len(data) < SAMPLE_SIZE:
            chunk = await response.content.read(SAMPLE_SIZE - len(data))
            if not chunk:
                break
            data.extend(chunk)
        sample = bytes(data).lstrip()
        if not sample:
            return "返回空内容"
        if sample.startswith(b"#EXTM3U"):
            return ""
        if (sample[:1] in (b"<", b"{", b"[") or response.content_type.startswith("text/")
                or response.content_type in ("application/json", "application/xml")):
            return "平台返回了网页或错误信息"
        if kind == "image" and not detect_supported_image_format(bytes(data)):
            return "图片格式无法识别"
        if (info is not None and hasattr(response, "headers")
                and not raw.startswith(("dash:", "m3u8:")) and ".m3u8" not in raw.lower()):
            info["size_mb"] = extract_size_from_headers(response)
        return ""


async def _test_media(plugin, session, item, record: Activity) -> tuple[str, str, str]:
    cfg = plugin.config_manager
    if not item["_enable_rich_media"]:
        record.step("跳过试下载", "当前平台只发送文本")
        return "success", "解析成功，按设置仅输出文本", ""
    failures = 0
    tested = 0
    warnings = []
    uncertain = False
    video_plan = ""
    for kind, label in MEDIA:
        groups = item.get(f"{kind}_urls") or []
        if kind == "video" and cfg.message.media_display.video_cover_only and groups:
            groups = item.get("video_cover_urls") or []
            if not any(groups):
                record.step("跳过视频", "仅发封面且无独立封面，不执行截帧")
                continue
            kind, label = "image", "视频封面"
        elif kind == "video" and groups and plugin.download_manager.get_video_duration_skip_reason(item):
            record.step("跳过视频", "超出已保存的时长限制")
            warnings.append(("视频超过时长上限", "download.max_video_duration_seconds"))
            continue
        candidates = next((urls for urls in groups if urls), [])
        if not candidates:
            continue
        tested += 1
        error = ""
        proxy = plugin.download_manager._proxy_for(item, kind, cfg.proxy.address)
        limit = getattr(cfg.download, f"max_{kind}_size_mb", 0) if kind in ("video", "audio") else 0
        too_large = None
        size = None
        for url in candidates[:2]:
            info = {}
            try:
                error = await _sample(session, url, kind, item.get(f"{kind}_headers") or {}, proxy, info=info)
            except (asyncio.TimeoutError, TimeoutError):
                error = "试下载超时"
            except (aiohttp.ClientError, OSError, ValueError):
                error = "无法访问媒体地址"
            if not error:
                size = info.get("size_mb")
                if exceeds_limit(size, limit):
                    too_large = size
                    continue
                too_large = None
                break
        if too_large is not None:
            detail = f"{label} {too_large:.1f} MB 超过 {limit:g} MB 上限，预计跳过"
            warnings.append((detail, f"download.max_{kind}_size_mb"))
            record.step(label + "试下载", detail)
            continue
        if error:
            failures += 1
            record.step(label + "试下载", error)
            continue
        cached = plugin.download_manager.cache_dir_available
        if not cached and (kind in ("audio", "image") or plugin.download_manager._video_requires_local(
            candidates, bool(item.get("video_force_download") or item.get("video_decryption_keys"))
        )):
            detail = f"{label}可读取，当前缓存不可用，可能跳过"
            warnings.append((detail, "download.cache_dir"))
            record.step(label + "试下载", detail)
            continue
        if size is None and kind in ("video", "audio"):
            uncertain = True
            detail = "可读取，完整大小未知，下载后再判断限制和发送方式"
        else:
            detail = f"可读取 · {size:.1f} MB" if size is not None else "已读取首项数据"
            if kind == "video":
                video_plan = expected_video_mode(cfg, item, size, cached)
                detail += " · " + video_plan
        record.step(label + "试下载", detail)
    if item.get("readme_url"):
        record.step("跳过 README 截图", "测试不会启动浏览器")
    if warnings:
        return "warning", "。".join(msg for msg, _ in warnings), warnings[0][1]
    if not tested:
        return "skip", "解析成功，无可试下载的媒体", ""
    if failures:
        return "warning", f"作品已解析，{failures}/{tested} 类媒体试下载失败", "proxy.address"
    note = "，完整大小未知" if uncertain else ("，" + video_plan if video_plan else "")
    return "success", f"解析成功，{tested} 类媒体可读取{note}", ""


class PanelTools:
    def __init__(self, plugin):
        self.plugin = plugin
        self.history = deque(maxlen=30)
        self.live = {}
        self.task = None
        self.running = None
        self.check_lock = asyncio.Lock()

    def debug_status(self):
        admin = self.plugin.config_manager.admin
        return {
            "active": admin.debug_active, "permanent": admin.debug_mode,
            "remaining": max(0, math.ceil(admin.debug_until - time.monotonic())),
            "chat": admin.debug_chat,
        }

    def set_temporary_debug(self, enabled: bool):
        admin = self.plugin.config_manager.admin
        if admin.debug_mode:
            raise ValueError("常驻调试已开启，请先关闭并保存")
        admin.debug_until = time.monotonic() + 600 if enabled else 0
        return self.debug_status()

    def snapshot(self):
        running = self.running
        now = time.monotonic()
        return {
            "debug": self.debug_status(), "history": list(self.history),
            "chats": [
                {"id": row["id"], "platforms": row["platforms"], "phase": row["phase"],
                 "group": row["group"], "ms": round((now - row["start"]) * 1000),
                 "phase_ms": round((now - row["phase_start"]) * 1000)}
                for row in list(self.live.values())[-30:]
            ],
            "running": None if not running else {
                "id": running.id, "platforms": running.platforms,
                "phase": running.steps[-1]["phase"] if running.steps else "识别链接",
                "ms": running.elapsed(),
            },
        }

    def start(self, text: str, download: bool) -> str:
        if self.running:
            raise RuntimeError("已有测试正在运行，请等待本次测试结束")
        entry = Activity("test")
        self.running = entry
        self.task = asyncio.create_task(self._run(entry, text, download))
        return entry.id

    async def close(self):
        self.live.clear()
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.running = None

    async def _run(self, record, text, download):
        try:
            result = await asyncio.wait_for(self._parse(record, text, download), PROBE_SECONDS)
        except (asyncio.TimeoutError, TimeoutError):
            result = "error", "测试超时，请检查网络或代理后重试", "proxy.address"
        except Exception as exc:
            logger.warning(f"面板解析测试失败（{type(exc).__name__}）")
            result = "error", *failure_advice(exc, next(iter(record.platforms), ""))
        finally:
            self.running = None
        record.finish(self.history, *result)

    async def _parse(self, record: Activity, text: str, download: bool):
        cfg = self.plugin.config_manager
        manager = ParserManager(cfg.create_parsers(for_test=True))
        links = manager.extract_all_links(text)
        if not links:
            return "error", "没有识别到支持的链接，请粘贴公开作品的分享地址", "parsers"
        if len(links) != 1:
            return "error", "一次只能测试一条链接，请删去多余地址", "test"
        link, parser = links[0]
        key = parser.name
        record.platforms = [key]
        record.step("识别链接", "已匹配平台")
        target = "platform:" + key
        if not cfg.parser_output.controller_has_any_output(key):
            return "skip", "该平台已关闭或未选择输出内容", target
        url = URL(link)
        if not _http_address(url) or not is_share_host(url.raw_host):
            return "error", "请使用该平台的公开作品地址", "test"
        record.step("解析作品", "使用已保存的配置")
        media = cfg.parser_output.output_for_controller(key)[1]
        async with aiohttp.ClientSession(
            connector=_ProbeConnector(cfg.proxy.address), timeout=aiohttp.ClientTimeout(total=20),
            requote_redirect_url=False, trust_env=False,
        ) as session:
            results = await manager.parse_text(
                text, session, links_with_parser=links, text_only_platforms=None if media else {key},
            )
            if not results:
                return "skip", "没有返回作品，直播或已失效的链接可能会被跳过", target
            item = results[0]
            if item.get("error"):
                return "error", *failure_advice(item["error"], key)
            self.plugin._apply_output_flags(results)
            stats = [f"{label} {len(item.get(kind + '_urls') or [])}" for kind, label in MEDIA]
            stats.append(f"评论 {len(item.get('hot_comments') or [])}")
            record.step("解析完成", " · ".join(stats))
            if item.get("access_status") in {"unavailable", "restricted", "preview_only"}:
                return "warning", "作品受限或只有预览，请检查登录状态", target
            if not self.plugin._metadata_has_output_candidate(item):
                return "warning", "解析成功，但当前设置下没有可发送的内容", target
            if not download:
                record.step("跳过试下载", "未选择试下载")
                return "success", "作品解析成功", ""
            record.step("试下载", "每类媒体仅检查首项")
            return await _test_media(self.plugin, session, item, record)

    async def check_environment(self):
        """仅探测当前生效的设置，拒绝从请求接收路径、主机或命令。"""
        async with self.check_lock:
            cfg = self.plugin.config_manager
            ffmpeg, cache, proxy, login = await asyncio.gather(
                asyncio.to_thread(_check_ffmpeg),
                asyncio.to_thread(check_cache_dir_available, cfg.download.cache_dir),
                _check_proxy(cfg.proxy.address),
                _check_login(self.plugin),
            )
            checks = [
                _check("FFmpeg", "success" if ffmpeg else "warning",
                       "可执行" if ffmpeg else "未找到可用程序，合并音视频和截帧可能失败。请在宿主环境安装 FFmpeg。",
                       "" if ffmpeg else "download"),
                _check("缓存目录", "success" if cache else "error",
                       "可写入临时文件" if cache else "无法写入，请检查目录和权限", "download.cache_dir"),
                proxy, login,
            ]
            for name, value, target in (
                ("微信 · 元宝", cfg.wechat.yuanbao_cookie, "wechat.yuanbao_cookie"),
                ("Pixiv", cfg.pixiv.cookie, "pixiv.cookie"),
            ):
                detail = "已配置 Cookie，未联网验证" if value else "未配置 Cookie，部分内容可能受限"
                checks.append(_check(name, "info", detail, target))
            return checks


def _check(label: str, status: str, detail: str, target: str = "") -> dict:
    return {"label": label, "status": status, "detail": detail, "target": target}


def _check_ffmpeg() -> bool:
    executable = shutil.which("ffmpeg")
    if not executable:
        return False
    try:
        process = subprocess.run(
            [executable, "-version"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=4, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return process.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


async def _check_proxy(address: str) -> dict:
    if not address:
        return _check("网络代理", "info", "未设置代理，使用直连", "proxy.address")
    try:
        parsed = urlsplit(address)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        _, writer = await asyncio.wait_for(asyncio.open_connection(parsed.hostname, port), timeout=3)
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), timeout=1)
    except (asyncio.TimeoutError, OSError, ValueError):
        return _check("网络代理", "error", "无法连接，请检查代理地址和端口", "proxy.address")
    return _check("网络代理", "success", "代理端口可达，未验证转发或认证", "proxy.address")


async def _check_login(plugin) -> dict:
    cfg = plugin.config_manager
    target = "bilibili_enhanced.use_cookie"
    if not plugin.bilibili_auth_runtime:
        return _check("B站登录", "info", "平台已关闭", "platform:bilibili")
    if not cfg.bilibili.use_cookie:
        return _check("B站登录", "info", "正在使用访客模式", target)
    if not cfg.bilibili.cookie_runtime_enabled:
        return _check("B站登录", "warning", "登录缓存不可用，请检查目录权限", "download.cache_dir")
    try:
        async with aiohttp.ClientSession(connector=_ProbeConnector(), trust_env=False) as session:
            status = await asyncio.wait_for(plugin.bilibili_auth_runtime.check_login(session), timeout=6)
    except (asyncio.TimeoutError, aiohttp.ClientError, OSError, ValueError):
        status = "unknown"
    state, detail = {
        "missing": ("warning", "缺少登录凭据，请填写 Cookie 或扫码登录"),
        "valid": ("success", "已验证登录有效"),
        "invalid": ("error", "登录失效，请更新 Cookie 或重新扫码"),
        "unknown": ("warning", "平台暂时无法验证，请稍后重试"),
    }[status]
    return _check("B站登录", state, detail, "bilibili_enhanced.cookie")
