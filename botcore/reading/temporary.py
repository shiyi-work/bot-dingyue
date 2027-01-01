"""已提交的单篇奖励可以更新分享者刚打开的临时摘要。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import partial

from django.core.cache.backends.locmem import LocMemCache
from django.db import transaction

from botcore.bot.transport import EphemeralReceipt, TelegramTransport, temporary_delivery_budget
from botcore.models import TelegramReadingShareCard
from botcore.modules import module_revision
from botcore.reading.services import _article_parts, _current_article


logger = logging.getLogger(__name__)
# 仅用于改善当前客户端的显示。进程重启、淘汰、过期均不影响数据库中的阅读权。
_previews = LocMemCache("reading-private-previews", {"TIMEOUT": 180, "OPTIONS": {"MAX_ENTRIES": 1024}})
# Telegram 对内联回调隐藏真实频道。仅识别 TDLib 正式环境的两个专用临时消息会话。
# https://github.com/tdlib/td/blob/master/td/telegram/MessagesManager.cpp#L21871-L21881
_TELEGRAM_EPHEMERAL_CHATS = frozenset({-1003937063115, -1004412713723})


def _key(bot_id: int, telegram_bot_id: int, reader: int, article: int, version: str, channel: int) -> str:
    return f"{bot_id}:{telegram_bot_id}:{reader}:{article}:{version}:{channel}"


def remember_preview(bot_id: int, telegram_bot_id: int, reply: dict, receipt: EphemeralReceipt | None) -> None:
    # 内联回调可能使用 Telegram 返回的临时会话编号。只把原样返回的回执用于同一读者的专用编辑接口。
    preview = reply.get("unlock_preview")
    if (
        not preview or len(preview) != 4 or not isinstance(receipt, EphemeralReceipt)
        or receipt.receiver_user_id != reply["chat_id"]
    ):
        return
    article, version, channel, inline = preview
    if receipt.chat_id != channel and not (inline is True and receipt.chat_id in _TELEGRAM_EPHEMERAL_CHATS):
        return
    _previews.set(_key(bot_id, telegram_bot_id, receipt.receiver_user_id, article, version, channel), receipt)


@dataclass(frozen=True)
class _Delivery:
    bot_id: int
    telegram_bot_id: int
    reader: int
    channel: int
    message: int
    part: dict

    def current_parts(self) -> list[str]:
        if module_revision("reading") is None:
            return []
        article = _current_article(
            {"reading_part": self.part, "chat_id": self.reader}, self.bot_id, self.telegram_bot_id,
        )
        if (
            article is None or not article.published_at or article.channel.telegram_id != self.channel
            or article.channel_message_id != self.message
        ):
            return []
        return _article_parts(article)

    def send(self, transport: TelegramTransport) -> None:
        # 失败时不重新处理分享回执，用户可以再次点查看全文。没有任何普通消息或私聊降级路径。
        try:
            with temporary_delivery_budget():
                self._send_parts(transport)
        except Exception as exc:
            # 不能向外抛出异常导致数据库重试重放网络请求，亦不记录正文或服务商响应。
            logger.info("reading.ephemeral_unavailable bot_id=%d error_type=%s", self.bot_id, type(exc).__name__)

    def _send_parts(self, transport: TelegramTransport) -> None:
        key = _key(
            self.bot_id, self.telegram_bot_id, self.reader, self.part["article"], self.part["version"], self.channel,
        )
        preview = _previews.get(key)
        _previews.delete(key)
        count = len(self.current_parts())
        if not count or transport.is_channel_member(self.channel, self.reader) is not True:
            return
        for index in range(count):
            parts = self.current_parts()
            if index >= len(parts):
                return
            if index == 0 and preview is not None:
                if preview.receiver_user_id != self.reader or (
                    preview.chat_id != self.channel and preview.chat_id not in _TELEGRAM_EPHEMERAL_CHATS
                ):
                    return
                chat_id, ephemeral_id = preview.chat_id, preview.ephemeral_message_id
            else:
                # 主动投递可能被广播频道拒绝。必须先验证无正文的占位消息，再重新核对文章与读者。
                chat_id = self.channel
                ephemeral_id = transport.send_ephemeral_placeholder(chat_id, self.reader, self.message)
                parts = self.current_parts()
                if index >= len(parts):
                    return
            transport.edit_ephemeral_text(chat_id, self.reader, ephemeral_id, parts[index])


def schedule_unlocked_article(card: TelegramReadingShareCard, transport: TelegramTransport) -> None:
    article = card.article
    if not article.channel_message_id or not article.published_at:
        return
    delivery = _Delivery(
        card.bot_id, card.telegram_bot_id, card.sharer.telegram_id, article.channel.telegram_id,
        article.channel_message_id, {
            "article": article.pk, "channel": article.channel_id, "tier": article.tier,
            "version": article.updated_at.isoformat(),
        },
    )
    transaction.on_commit(partial(delivery.send, transport))
