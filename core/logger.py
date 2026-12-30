"""仅在本插件的日志出口清理媒体地址和凭据，不改动实际请求或宿主日志。"""

import logging
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

_PLUGIN_TAG = "astrbot_plugin_media_hub"
_URL = re.compile(r"""(?i)(?:https?|socks5h?)://[^\s<>"'，。；]+""")
_SECRET = re.compile(
    r"""(?ix)(?<![a-z0-9_])(?:cookie|set-cookie|authorization|proxy-authorization|x-api-key|api[_-]?key|"""
    r"""access[_-]?token|refresh[_-]?token|xsec_token|token|sign(?:ature)?|password|sessdata|bili_jct)"""
    r"""["']?\s*[:=]\s*[^\r\n]*"""
)
_RELAY = re.compile(r"/api/file/[^\s?#,;'\"<>]+", re.I)


def _origin(match: re.Match) -> str:
    try:
        parsed = urlsplit(match.group())
        host = parsed.hostname
        if host and re.fullmatch(r"[A-Za-z0-9.:\-]+", host):
            return f"{parsed.scheme}://{host}/…"
    except ValueError:
        pass
    return "[媒体地址]"


def redact(message: str) -> str:
    """保留主机、状态码和业务阶段，移除用户信息、签名路径和请求头值。"""
    text = _URL.sub(_origin, message.replace(r"\/", "/"))
    text = _RELAY.sub("/api/file/…", text)
    return _SECRET.sub("[凭据已隐藏]", text)


class PluginLogger(logging.LoggerAdapter):
    """宿主按调用位置分配日志器，避免在其全局 Logger 上反复注册过滤器。"""

    def log(self, level, msg, *args, **kwargs):
        if not self.logger.isEnabledFor(level):
            return
        try:
            message = str(msg) % args if args else str(msg)
        except (ValueError, TypeError):
            message = "日志格式无效"
        # 原始 exc_info 会由宿主再次拼入异常原文（可能包括 URL 和请求头）。
        exc = kwargs.pop("exc_info", None)
        if exc:
            error = exc if isinstance(exc, BaseException) else (
                exc[1] if isinstance(exc, tuple) else sys.exc_info()[1]
            )
            if error is not None:
                frame = error.__traceback__
                while frame and frame.tb_next:
                    frame = frame.tb_next
                location = f" @ {Path(frame.tb_frame.f_code.co_filename).name}:{frame.tb_lineno}" if frame else ""
                message += f"（{type(error).__name__}{location}）"
        kwargs.setdefault("extra", {"plugin_tag": _PLUGIN_TAG})
        kwargs.setdefault("stacklevel", 2)
        self.logger.log(level, redact(message), **kwargs)


try:
    from astrbot.api import logger as _astrbot_logger
except ImportError:
    _astrbot_logger = logging.getLogger(_PLUGIN_TAG)

logger = PluginLogger(_astrbot_logger, {})
