"""核对 Telegram 原生转发，只为指定群内确实转发了本篇的个人读者发奖。"""

from datetime import UTC, datetime, timedelta

from django.utils import timezone

from botcore.bot.transport import MAX_TELEGRAM_IDENTIFIER, is_valid_update_id
from botcore.models import (
    TelegramBot, TelegramGroup, TelegramReadingArticle, TelegramReadingReward, TelegramReadingShareCard, TelegramUser,
)
from botcore.reading.services import article_reward_minutes, forward_reward_key, reading_settings


def is_group_forward(message: dict) -> bool:
    chat = message.get("chat", {})
    origin = message.get("forward_origin")
    return (
        isinstance(origin, dict) and origin.get("type") == "channel"
        and chat.get("type") in (TelegramGroup.GroupType.GROUP, TelegramGroup.GroupType.SUPERGROUP)
    )


def _chat_id(value: object) -> bool:
    return type(value) is int and -MAX_TELEGRAM_IDENTIFIER <= value < 0


def record_group_forward(message: dict, bot: TelegramBot, telegram_bot_id: int, user: TelegramUser) -> bool:
    """在已持有机器人写锁的更新事务内处理。匹配的原帖不再作为群命令执行。"""
    if not is_group_forward(message):
        return False
    sender, target, origin = message["from"], message["chat"], message["forward_origin"]
    source = origin.get("chat")
    if (
        not is_valid_update_id(telegram_bot_id) or bot.telegram_id != telegram_bot_id
        or message.get("sender_chat") or message.get("is_automatic_forward") or message.get("via_bot")
        or sender.get("is_bot") is not False or not is_valid_update_id(sender.get("id"))
        or user.telegram_id != sender["id"] or user.is_bot or not user.is_active
        or not isinstance(source, dict) or source.get("type") != "channel"
        or not _chat_id(source.get("id")) or not _chat_id(target.get("id"))
        or not is_valid_update_id(origin.get("message_id")) or not is_valid_update_id(message.get("message_id"))
        or not is_valid_update_id(message.get("date"))
    ):
        return False
    article = TelegramReadingArticle.objects.filter(
        bot=bot, bot__enabled=True, bot__telegram_id=telegram_bot_id, published_bot_id=telegram_bot_id,
        enabled=True, tier=TelegramReadingArticle.Tier.SHARE, published_at__isnull=False,
        channel_message_id=origin["message_id"], channel__telegram_id=source["id"], channel__group_type="channel",
        channel__bots__bot=bot, channel__bots__group_type="channel",
        forward_group__telegram_id=target["id"], forward_group__group_type=target["type"],
        forward_group__bots__bot=bot, forward_group__bots__group_type=target["type"],
    ).first()
    if article is None:
        return False

    now = timezone.now()
    settings = reading_settings(bot)
    # Telegram 消息时间精确到秒。延迟投递、跨日重放都不能从接收时重新计算六小时。
    # 来源已精确匹配频道和消息编号。发布回执可能晚于转发，编辑原帖也会更新 published_at。
    if not settings.rewards_enabled or message["date"] > int(now.timestamp()) + 30:
        return True
    sent = datetime.fromtimestamp(message["date"], UTC)
    minutes = article_reward_minutes(settings)
    expires = sent + timedelta(minutes=minutes)
    if expires <= now:
        return True
    key = forward_reward_key(article, user, sent)

    def make_card() -> TelegramReadingShareCard:
        return TelegramReadingShareCard.objects.create(
            bot=bot, telegram_bot_id=telegram_bot_id, article=article, sharer=user,
            result_id=f"forward:{message['message_id']}", target_chat_instance=key["target_chat_instance"],
            target_chat_id=target["id"], target_chat_type=target["type"], selected_at=sent,
            rewarded_at=now, expires_at=expires,
        )

    # 先按业务日查重。仅在 get_or_create 的创建事务中建卡，唯一冲突会同时回滚卡片。
    # 已到期仍占用当天名额，下一奖励日使用新的键，原记录及到期时间不变。
    TelegramReadingReward.objects.get_or_create(
        **key,
        defaults={
            "channel_id": article.channel_id, "card": make_card, "clicker": user,
            "minutes": minutes, "article_expires_at": expires,
        },
    )
    return True
