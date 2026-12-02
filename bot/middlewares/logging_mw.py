from __future__ import annotations

import logging
import time
import zlib
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import Message

from bot.utils.logging_setup import (
    message_preview_chars,
    redacted_message_preview,
    reset_log_context,
    sanitize_log_field,
    set_log_context,
)

log = logging.getLogger(__name__)


class UpdateLogContextMiddleware(BaseMiddleware):
    """Bind numeric identifiers even for updates rejected before routing."""

    async def __call__(self, handler, event, data):
        edit = getattr(event, "edited_message", None)
        message = edit if edit is not None else getattr(event, "message", None)
        if not isinstance(message, Message):
            return await handler(event, data)
        chat_id, message_id = message.chat.id, message.message_id
        tokens = set_log_context(
            req_id=f"{chat_id}:{message_id}",
            flow_id=LoggingMiddleware._build_flow_id(event.update_id, chat_id, message_id),
            update_id=event.update_id, chat_id=chat_id,
            user_id=message.from_user.id if message.from_user else "-",
        )
        try:
            if edit is not None:
                log.info("received edited message")
            return await handler(event, data)
        finally:
            reset_log_context(tokens)


class LoggingMiddleware(BaseMiddleware):
    @staticmethod
    def _build_flow_id(update_id: int, chat_id: int, message_id: int) -> str:
        seed = f"{update_id}:{chat_id}:{message_id}".encode("utf-8")
        return f"{zlib.crc32(seed) & 0xFFFFFFFF:08x}"[:6]

    async def __call__(
        self,
        handler: Callable[[Message, dict[str, Any]], Awaitable[Any]],
        event: Message,
        data: dict[str, Any],
    ) -> Any:
        user = event.from_user
        update = data.get("event_update")
        update_id = getattr(update, "update_id", 0)
        chat_id = event.chat.id if event.chat else 0
        user_id = user.id if user else 0
        req_id = f"{chat_id}:{event.message_id}"
        flow_id = self._build_flow_id(update_id or 0, chat_id or 0, event.message_id or 0)
        tokens = set_log_context(
            req_id=req_id,
            flow_id=flow_id,
            update_id=update_id or "-",
            chat_id=chat_id or "-",
            user_id=user_id or "-",
        )

        # A-17 / P4-1：三个字段都是**用户可控**的（群名、用户名/昵称、消息正文）。
        # 原样写进日志时，\r / \n / \x00 能把一条记录伪造成多条，ESC 能让终端把
        # 日志渲染成别的东西，字段里的 | 能伪造出额外一列。净化只改写「会伪造结构」
        # 的字节，保留原文字符形态。
        name = sanitize_log_field(
            (user.username or user.full_name) if user else "unknown"
        )
        chat = sanitize_log_field(
            (event.chat.title or event.chat.id) if event.chat else "?"
        )
        msg_type = getattr(event, "content_type", "unknown")
        raw_text = (event.text or event.caption or "").replace("\n", "\\n").replace("|", "/").strip()
        # A-16 / P4-2：默认 100 字 = 改之前的硬编码行为（不配 = 日志逐字不变）；
        # 调小只留更短的前缀，0 = 不落盘正文，只留长度 + 内容哈希前缀。
        preview_chars = message_preview_chars()
        if preview_chars > 0:
            preview = sanitize_log_field(raw_text[:preview_chars]) if raw_text else "-"
        else:
            preview = redacted_message_preview(raw_text)

        started = time.perf_counter()
        try:
            log.info(
                "【入口】收到消息 | 聊天=%s | 用户=%s | 类型=%s | 内容=%s",
                chat,
                name,
                msg_type,
                preview,
            )
            result = await handler(event, data)
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            log.info("【出口】处理完成 | 状态=成功 | 耗时=%dms", elapsed_ms)
            return result
        except Exception:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            log.exception("【出口】处理完成 | 状态=失败 | 耗时=%dms", elapsed_ms)
            raise
        finally:
            reset_log_context(tokens)
