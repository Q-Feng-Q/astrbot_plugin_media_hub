"""媒体解析中枢配置面板。只通过 AstrBot 已认证的插件接口读写设置。"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import math
import uuid
from pathlib import Path
from typing import Any

from .constants import Config
from .logger import logger

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "_conf_schema.json"


def _load_schema() -> dict[str, Any]:
    with SCHEMA_PATH.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _copy_visible_config(schema: dict, config: dict) -> dict:
    """只返回面板可编辑的字段。密钥的占位符永远不含原值。"""
    visible = {}
    for key, field in schema.items():
        if field.get("invisible"):
            continue
        value = config.get(key, field.get("default"))
        if field["type"] == "object":
            visible[key] = _copy_visible_config(field["items"], value if isinstance(value, dict) else {})
        elif field.get("secret"):
            visible[key] = {"configured": bool(value)}
        else:
            visible[key] = copy.deepcopy(value)
    return visible


def _validate_value(field: dict, value: Any) -> Any:
    kind = field["type"]
    label = field["description"]
    options = field.get("options", [])
    if kind == "bool":
        if type(value) is not bool:
            raise ValueError(f"{label}需要选择开启或关闭")
    elif kind in ("int", "float"):
        if type(value) not in (int, float) or (kind == "int" and type(value) is not int):
            raise ValueError(f"{label}需要填写{'整数' if kind == 'int' else '数字'}")
        if abs(value) > 2**53 - 1 or not math.isfinite(value):
            raise ValueError(f"{label}超出有效范围")
        bounds = field.get("slider", field)
        if "min" in bounds and value < bounds["min"]:
            raise ValueError(f"{label}不能小于 {bounds['min']}")
        if "max" in bounds and value > bounds["max"]:
            raise ValueError(f"{label}不能大于 {bounds['max']}")
        if kind == "float":
            return float(value)
    elif kind == "string":
        if not isinstance(value, str) or (options and value not in options):
            raise ValueError(f"{label}的值无效")
    elif kind == "list":
        if not isinstance(value, list):
            raise ValueError(f"{label}需要填写列表")
        if field.get("items", {}).get("type") == "int":
            if any(type(item) is not int or not 0 < item <= 2**53 - 1 for item in value):
                raise ValueError(f"{label}只能填写正整数")
        elif any(not isinstance(item, str) or (options and item not in options) for item in value):
            raise ValueError(f"{label}包含无效选项")
        value = list(dict.fromkeys(value))
        if "maxItems" in field and len(value) > field["maxItems"]:
            raise ValueError(f"{label}最多填写 {field['maxItems']} 项")
    else:
        raise ValueError(f"{label}的配置类型不支持编辑")
    return value


def _merge_submitted(schema: dict, submitted: Any, current: dict) -> dict:
    """按 schema 合并增量，不触碰隐藏配置、旧版字段和未编辑的凭据。"""
    if not isinstance(submitted, dict):
        raise ValueError("配置格式无效")
    merged = copy.deepcopy(current)
    for key, raw in submitted.items():
        field = schema.get(key)
        if not field or field.get("invisible"):
            raise ValueError("存在未知或不可编辑的配置项，请刷新面板")
        if field["type"] == "object":
            old = current.get(key)
            merged[key] = _merge_submitted(field["items"], raw, old if isinstance(old, dict) else {})
            continue
        if field.get("secret"):
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                continue
            if isinstance(raw, dict) and len(raw) == 1 and raw.get("clear") is True:
                merged[key] = ""
                continue
        merged[key] = _validate_value(field, raw)
    return merged


def _validate_retry_commands(config: dict) -> None:
    """避免补发指令覆盖已有操作。留空和关闭的指令不占用关键词。"""
    message = config["message"]
    retry, meta = message["retry"], message["text_metadata"]
    if not retry["minutes"]:
        return
    reserved = {
        config["admin"]["clean_cache_keyword"].strip() or "清理媒体",
        message["archive"]["command"].strip(), meta["original_keyword"].strip(),
        meta["link_keyword"].strip(), *(s.strip() for s in config["trigger"]["keywords"]),
    }
    bili = config["bilibili_enhanced"]
    assist = bili["admin_assist"]
    login = assist["command"].strip().casefold() if bili["use_cookie"] and assist["enable"] else ""
    for name in ("video", "image"):
        value = retry[name].strip()
        if not value:
            continue
        if value in reserved or value.casefold() == login:
            raise ValueError("补发关键词与其他指令重复，请更换或留空关闭")
        reserved.add(value)


def _provider_ids(context) -> list[str]:
    ids = []
    try:
        providers = getattr(context, "get_all_providers", lambda: [])()
        for provider in providers:
            try:
                name = provider.meta().id
                if isinstance(name, str) and name:
                    ids.append(name)
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
    except Exception as exc:
        logger.warning(f"无法列出模型提供商，仍可手动输入 ID（{type(exc).__name__}）")
    return list(dict.fromkeys(ids))


async def _save(config, merged: dict) -> None:
    saver = getattr(config, "save_config_async", None) or getattr(config, "save_config", None)
    if not callable(saver):
        raise RuntimeError("当前配置对象不支持持久化")
    previous = dict(config)
    config.update(merged)
    try:
        result = saver()
        if inspect.isawaitable(result):
            result = await result
        if result is False:
            raise RuntimeError("配置快照已被其他写入替代")
    except (Exception, asyncio.CancelledError):
        if dict(config) == merged:
            config.clear()
            config.update(previous)
        raise


async def _reload_plugin(context) -> bool:
    """新版本使用公开 API。旧版找不到指定插件时可能重载全部，先核对注册表。"""
    reload_one = getattr(context, "reload_star", None)
    if not callable(reload_one):
        lookup = getattr(context, "get_registered_star", None)
        star = lookup(Config.PLUGIN_NAME) if callable(lookup) else None
        if not getattr(star, "module_path", None) or getattr(star, "name", None) != Config.PLUGIN_NAME:
            return False
        manager = getattr(context, "_star_manager", None)
        reload_one = getattr(manager, "reload", None)
        lock = getattr(manager, "_pm_lock", None)
        if not callable(reload_one) or (lock is not None and lock.locked()):
            return False
    result = await reload_one(Config.PLUGIN_NAME)
    return bool(result[0]) if isinstance(result, tuple) else result is True


def register_webui(plugin) -> None:
    """注册配置读取与保存接口，兼容 AstrBot 插件视图与旧版插件页面。"""
    register_api = getattr(plugin.context, "register_web_api", None)
    if not callable(register_api):
        logger.info("当前 AstrBot 版本不支持插件 Web API")
        return

    try:
        from astrbot.api.web import error_response, json_response, request

        async def read_json():
            return await request.json(default=None)
    except ImportError:
        # 4.24 系列的插件页面由 Quart 托管。
        try:
            from quart import jsonify, request
        except ImportError:
            logger.warning("当前 AstrBot 环境缺少插件 Web API")
            return

        async def read_json():
            return await request.get_json(silent=True)

        def json_response(data):
            return jsonify(data)

        def error_response(message, *, status_code):
            return jsonify({"status": "error", "message": message}), status_code

    lock = asyncio.Lock()
    revision = uuid.uuid4().hex
    active_revision = revision
    schema = _load_schema()

    def pending_reload():
        return error_response("新配置已保存，重载成功后才能使用新设置进行测试或检查", status_code=409)

    async def get_settings():
        async with lock:
            return json_response({
                "schema": schema,
                "config": _copy_visible_config(schema, plugin.config),
                "providers": _provider_ids(plugin.context),
                "revision": revision,
                "reload_required": revision != active_revision,
                "debug": plugin.panel.debug_status(),
            })

    async def save_settings():
        nonlocal revision, active_revision
        payload = await read_json()
        if not isinstance(payload, dict) or not isinstance(payload.get("config"), dict):
            return error_response("请求格式无效", status_code=400)
        async with lock:
            if payload.get("revision") != revision:
                return error_response("配置已变更，请重新读取后再保存", status_code=409)
            reload_only = payload.get("reload_only", False)
            if type(reload_only) is not bool or (reload_only and payload["config"]):
                return error_response("重载时不接受配置改动", status_code=400)
            try:
                merged = _merge_submitted(schema, payload["config"], dict(plugin.config))
                if any(k in payload["config"] for k in ("message", "trigger", "admin", "bilibili_enhanced")):
                    _validate_retry_commands(_copy_visible_config(schema, merged))
            except ValueError as exc:
                return error_response(str(exc), status_code=400)
            if merged == dict(plugin.config) and revision == active_revision:
                return json_response({"ok": True, "unchanged": True})
            if merged != dict(plugin.config):
                try:
                    await _save(plugin.config, merged)
                except Exception as exc:
                    logger.error(f"面板配置写入失败（{type(exc).__name__}）")
                    return error_response("配置写入失败，请检查 AstrBot 日志", status_code=500)
                revision = uuid.uuid4().hex
            try:
                reloaded = await _reload_plugin(plugin.context)
            except Exception as exc:
                logger.warning(f"已保存配置，重载媒体解析中枢失败（{type(exc).__name__}）")
                reloaded = False
            if reloaded:
                active_revision = revision
            return json_response({"ok": True, "reloaded": reloaded, "revision": revision})

    async def activity():
        return json_response({
            **plugin.panel.snapshot(), "revision": revision, "reload_required": revision != active_revision,
        })

    async def test_link():
        payload = await read_json()
        if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
            return error_response("请粘贴一条作品链接", status_code=400)
        text = payload["text"].strip()
        download = payload.get("download", False)
        if not text or len(text) > 4096 or type(download) is not bool:
            return error_response("请提供 1 至 4096 字的分享内容和有效的试下载选项", status_code=400)
        if payload.get("revision") != revision:
            return error_response("配置已变更，请重新读取后再测试", status_code=409)
        if revision != active_revision or lock.locked():
            return pending_reload()
        try:
            job = plugin.panel.start(text, download)
        except RuntimeError as exc:
            return error_response(str(exc), status_code=409)
        return json_response({"id": job})

    async def debug_timer():
        payload = await read_json()
        if not isinstance(payload, dict) or type(payload.get("enabled")) is not bool:
            return error_response("请选择开启或关闭", status_code=400)
        try:
            return json_response(plugin.panel.set_temporary_debug(payload["enabled"]))
        except ValueError as exc:
            return error_response(str(exc), status_code=409)

    async def check_environment():
        if revision != active_revision or lock.locked():
            return pending_reload()
        if plugin.panel.check_lock.locked():
            return error_response("已有环境检查正在进行", status_code=409)
        try:
            checks = await asyncio.wait_for(plugin.panel.check_environment(), timeout=9)
        except (asyncio.TimeoutError, TimeoutError):
            return error_response("检查超时，请检查缓存目录和网络后重试", status_code=504)
        return json_response({"checks": checks})

    prefix = f"/{Config.PLUGIN_NAME}/settings"
    register_api(prefix, get_settings, ["GET"], "读取媒体解析中枢配置")
    register_api(f"{prefix}/save", save_settings, ["POST"], "保存媒体解析中枢配置")
    register_api(f"{prefix}/activity", activity, ["GET"], "读取媒体解析中枢近期记录")
    register_api(f"{prefix}/test", test_link, ["POST"], "测试单条作品链接")
    register_api(f"{prefix}/debug", debug_timer, ["POST"], "开关十分钟临时调试")
    register_api(f"{prefix}/check", check_environment, ["POST"], "检查媒体解析环境")
