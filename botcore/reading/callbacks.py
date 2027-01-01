"""解析限时阅读按钮回调，兼容普通消息和内联消息两种形态。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from botcore.bot.transport import MAX_TELEGRAM_IDENTIFIER, is_valid_update_id


READING_CALLBACK_PATTERN = re.compile(r"(lr|ls|lo):([1-9][0-9]{0,18})")
PAGE_CALLBACK_PATTERN = re.compile(r"lp:([1-9][0-9]{0,18}):([1-9][0-9]?):([0-9a-f]{32})")


@dataclass(frozen=True)
class ReadingCallback:
    callback_id: str
    sender: dict[str, Any]
    article_id: int
    chat: dict[str, Any] | None
    chat_instance: str
    inline_message_id: str | None
    share: bool = False
    page: int = 0
    page_signature: str = ""
    inline_original: bool = False

    @property
    def sender_id(self) -> int:
        return int(self.sender["id"])


def parse_reading_callback(update: dict[str, Any]) -> ReadingCallback | None:
    """只接受机器人生成的阅读按钮，并保留目标会话的公开类型证据。"""
    query = update.get("callback_query")
    if not isinstance(query, dict):
        return None
    callback_id = query.get("id")
    sender = query.get("from")
    data = query.get("data")
    chat_instance = query.get("chat_instance")
    message = query.get("message")
    inline_message_id = query.get("inline_message_id")
    if (
        not isinstance(callback_id, str) or not callback_id
        or not isinstance(sender, dict) or not is_valid_update_id(sender.get("id"))
        or sender.get("is_bot") is True or not isinstance(data, str)
        or not isinstance(chat_instance, str) or not 0 < len(chat_instance) <= 256
        or (inline_message_id is not None and (
            not isinstance(inline_message_id, str) or not 0 < len(inline_message_id) <= 256
        ))
    ):
        return None
    match = READING_CALLBACK_PATTERN.fullmatch(data)
    page = PAGE_CALLBACK_PATTERN.fullmatch(data)
    if match is None and page is None:
        return None
    if message is not None:
        if not isinstance(message, dict):
            return None
        chat = message.get("chat")
        if not isinstance(chat, dict) or chat.get("type") not in {"private", "group", "supergroup", "channel"}:
            return None
        chat_id = chat.get("id")
        if type(chat_id) is not int or not 0 < abs(chat_id) <= MAX_TELEGRAM_IDENTIFIER:
            return None
    else:
        chat = None
        if not isinstance(inline_message_id, str) or not inline_message_id:
            return None
    article_id = int(page.group(1) if page else match.group(2))
    if not is_valid_update_id(article_id):
        return None
    return ReadingCallback(
        callback_id=callback_id,
        sender=sender,
        article_id=article_id,
        chat=chat,
        chat_instance=chat_instance,
        inline_message_id=inline_message_id if isinstance(inline_message_id, str) else None,
        share=bool(match and match.group(1) == "ls"),
        page=int(page.group(2)) if page else 0,
        page_signature=page.group(3) if page else "",
        inline_original=bool(match and match.group(1) == "lo"),
    )
