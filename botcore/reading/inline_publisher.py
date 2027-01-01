"""由已登录的频道管理员发送一张核对过的公开内联卡片。"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from contextlib import suppress

from asgiref.sync import async_to_sync, sync_to_async
from telethon import types, utils

from botcore.bot.transport import TelegramNetworkDisabled, is_valid_update_id
from botcore.models import TelegramLoginAccount, TelegramReadingArticle
from botcore.reading.services import (
    PublicationConflict, PublicationUnknown, article_reply_markup, public_summary,
)
from botcore.services import telegram_accounts


PUBLISH_TIMEOUT_SECONDS = 30
# Telegram 可能自动识别纯文本里的用户名和网址。只允许这些对原文的标记。
PLAIN_TEXT_ENTITIES = (
    types.MessageEntityMention, types.MessageEntityHashtag, types.MessageEntityCashtag,
    types.MessageEntityBotCommand, types.MessageEntityUrl, types.MessageEntityEmail,
    types.MessageEntityPhone, types.MessageEntityBankCard,
)


class InlinePublishError(RuntimeError):
    """尚未尝试发帖，可向操作员显示原因。"""


def _plain_button(button) -> bool:
    # 无样式的按钮可能返回空样式对象。
    style = button.style
    return style is None or not (style.icon or style.bg_primary or style.bg_success or style.bg_danger)


def _matches_card(message, article: TelegramReadingArticle) -> bool:
    # 对内联预览和频道回执执行同一检查。文字相同的隐藏链接、媒体或额外按钮也不能放行。
    if (
        message.message != public_summary(article) or getattr(message, "media", None)
        or any(not isinstance(entity, PLAIN_TEXT_ENTITIES) for entity in message.entities or ())
        or not isinstance(message.reply_markup, types.ReplyInlineMarkup)
        or len(message.reply_markup.rows) != 1
    ):
        return False
    buttons = message.reply_markup.rows[0].buttons
    if len(buttons) != 2:
        return False
    read, share = buttons
    expected_read, expected_share = article_reply_markup(article, inline_original=True)["inline_keyboard"][0]
    return (
        isinstance(read, types.KeyboardButtonCallback) and not read.requires_password and _plain_button(read)
        and read.text == expected_read["text"] and read.data == expected_read["callback_data"].encode()
        and isinstance(share, types.KeyboardButtonSwitchInline) and not share.same_peer and _plain_button(share)
        and share.text == expected_share["text"]
        and share.query == expected_share["switch_inline_query_chosen_chat"]["query"]
        and {type(peer) for peer in share.peer_types or ()} == {
            types.InlineQueryPeerTypeChat, types.InlineQueryPeerTypeMegagroup, types.InlineQueryPeerTypeBroadcast,
        }
    )


def _matches_result(result, article: TelegramReadingArticle, query: str) -> bool:
    return (
        isinstance(result, types.BotInlineResult) and result.type == "article" and result.id == query
        and result.title == article.title and result.description == "限时阅读文章"
        and not (result.url or result.thumb or result.content)
        and isinstance(result.send_message, types.BotInlineMessageText)
        and result.send_message.no_webpage
        and _matches_card(result.send_message, article)
    )


async def _confirm_message(client, message, article, channel, permitted) -> int:
    if not message or not is_valid_update_id(message.id):
        raise PublicationUnknown
    message_id = message.id
    channel_id = article.channel.telegram_id
    if getattr(message, "peer_id", None) and utils.get_peer_id(message.peer_id) != channel_id:
        raise PublicationUnknown
    # 部分回执只有消息编号。只回读同一频道的这一条，不能凭最新消息猜测结果。
    if not isinstance(message, types.Message) or not (
        message.peer_id and message.via_bot_id and message.reply_markup and message.message
    ):
        await permitted()
        message = await client.get_messages(channel, ids=message_id)
    if (
        not isinstance(message, types.Message) or message.id != message_id
        or utils.get_peer_id(message.peer_id) != channel_id
        or message.via_bot_id != article.bot.telegram_id or not _matches_card(message, article)
    ):
        raise PublicationUnknown
    return message_id


async def _publish(client, article, account, query, check_permitted) -> int:
    permitted = sync_to_async(check_permitted)
    sending = False
    try:
        async with asyncio.timeout(PUBLISH_TIMEOUT_SECONDS):
            await permitted()
            await client.connect()
            await permitted()
            me = await client.get_me()
            if not me or me.bot or me.id != account.telegram_id:
                raise PublicationConflict("管理员会话已失效或账号不一致，请重新检查登录状态。")

            await permitted()
            channel = await client.get_entity(article.channel.telegram_id)
            if (
                not isinstance(channel, types.Channel) or not channel.broadcast or channel.megagroup or channel.left
                or utils.get_peer_id(channel) != article.channel.telegram_id
                or not (channel.creator or (channel.admin_rights and channel.admin_rights.post_messages))
            ):
                raise PublicationConflict("目标频道不匹配或该账号没有频道发帖权限。")

            await permitted()
            username = article.bot.username.removeprefix("@")
            bot = await client.get_entity(f"@{username}")
            if (
                not isinstance(bot, types.User) or not bot.bot or bot.id != article.bot.telegram_id
                or (bot.username or "").casefold() != username.casefold()
            ):
                raise PublicationConflict("内联机器人身份不一致，请核对机器人配置。")
            if bot.bot_inline_placeholder is None:
                raise InlinePublishError("机器人未启用内联模式，请先检查机器人配置。")

            # 发送回执可能只有消息编号。先验证能读取目标频道历史，只取总数，不保存历史消息。
            await permitted()
            try:
                await client.get_messages(channel, limit=0)
            except Exception:
                raise InlinePublishError("无法读取目标频道历史，不能核对发布回执，已取消发布。") from None

            await permitted()
            results = await client.inline_query(bot, query, entity=channel)
            if len(results) != 1 or not _matches_result(results[0].result, article, query):
                raise InlinePublishError("未取得唯一且匹配的公开内联卡片，已取消发布。")

            # 查询卡片期间配置或发布资格可能改变。发出请求后，任何异常都不能触发重发。
            await permitted()
            sending = True
            message = await results[0].click(entity=channel)
            return await _confirm_message(client, message, article, channel, permitted)
    except (Exception, asyncio.CancelledError) as error:
        if sending:
            raise PublicationUnknown from None
        if isinstance(error, (PublicationConflict, TelegramNetworkDisabled, InlinePublishError)):
            raise
        raise InlinePublishError("无法核对管理员会话、目标频道或内联卡片，未发帖。") from None
    finally:
        with suppress(Exception):
            await asyncio.wait_for(client.disconnect(), timeout=3)


def send_inline_article(
    article: TelegramReadingArticle, account: TelegramLoginAccount, *,
    query: str, check_permitted: Callable[[], None],
) -> int:
    """只接受本篇的发布专用查询，不能用会触发读者奖励的普通查询代替。"""
    if (
        article.tier != TelegramReadingArticle.Tier.SHARE
        or not re.fullmatch(rf"publish:{article.pk}:[0-9a-f]{{32}}", query)
    ):
        raise PublicationConflict("文章不适用此次内联发布，请刷新后核对。")
    try:
        client = telegram_accounts.prepare_logged_in_client(account, request_retries=0)
    except Exception as error:
        code = error.code if isinstance(error, telegram_accounts.TelegramAccountError) else None
        if code == "network_disabled":
            raise TelegramNetworkDisabled("Telegram 个人账号后台网络未启用。") from None
        if code == "session_invalid":
            raise PublicationConflict("管理员会话已失效，请重新登录。") from None
        raise InlinePublishError("无法初始化 Telegram 管理员会话，请检查账号配置。") from None
    return async_to_sync(_publish)(client, article, account, query, check_permitted)
