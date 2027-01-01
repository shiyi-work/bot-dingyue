"""按文章类型核对读者权益，商城负责已交付订阅的起止时间。"""

from datetime import datetime

from django.db.models import F

from botcore.commerce.services import ShopOwner, list_subscriptions
from botcore.models import (
    ReadingPointAccount, ShopOrder, ShopProduct, ShopSubscription, TelegramBot,
    TelegramReadingAccess, TelegramReadingArticle, TelegramReadingReward, TelegramUser,
)


def paid_product(bot: TelegramBot) -> ShopProduct | None:
    # 下架只阻止新购买。已有付费用户仍可用到期满。
    return ShopProduct.objects.filter(
        reading_settings__bot=bot, bot=bot, subscription_days__gt=0, service__isnull=True,
    ).first()


def paid_subscription(
    bot: TelegramBot, telegram_bot_id: int, user: TelegramUser, now: datetime,
) -> ShopSubscription | None:
    if not telegram_bot_id or bot.telegram_id != telegram_bot_id:
        return None
    owner = ShopOwner(bot.pk, telegram_bot_id, user.telegram_id)
    return list_subscriptions(owner).filter(
        product__reading_settings__bot=bot, product__bot=bot, product__subscription_days__gt=0,
        product__service__isnull=True, service__isnull=True,
        starts_at__lte=now, expires_at__gt=now, latest_order__status=ShopOrder.Status.DELIVERED,
        latest_order__product_id=F("product_id"), latest_order__account_id=F("account_id"),
        latest_order__subscription_days__gt=0, latest_order__subscription_expires_at=F("expires_at"),
    ).first()


def has_article_reward(
    *, bot: TelegramBot, telegram_bot_id: int, article: TelegramReadingArticle, user: TelegramUser, now: datetime,
) -> bool:
    """按同一范围核验单篇有效期，读取和再次分享都承认旧版已发出的单篇奖励。"""
    return TelegramReadingReward.objects.filter(
        bot=bot, telegram_bot_id=telegram_bot_id, channel_id=article.channel_id,
        sharer=user, scope_article_id=article.pk, card__article_id=article.pk,
        article_expires_at__gt=now,
    ).exists()


def has_reading_access(
    *, bot: TelegramBot, article: TelegramReadingArticle, user: TelegramUser, now: datetime,
    telegram_bot_id: int,
) -> bool:
    """仅检查库内权益。免费层由发送阶段单独向 Telegram 核实关注。"""
    if not telegram_bot_id or bot.telegram_id != telegram_bot_id or article.bot_id != bot.pk:
        return False
    if article.tier == TelegramReadingArticle.Tier.PAID:
        return paid_subscription(bot, telegram_bot_id, user, now) is not None
    if article.tier == TelegramReadingArticle.Tier.SHARE:
        return has_article_reward(
            bot=bot, telegram_bot_id=telegram_bot_id, article=article, user=user, now=now,
        ) or paid_subscription(bot, telegram_bot_id, user, now) is not None
    if article.tier != TelegramReadingArticle.Tier.POINTS:
        return False
    return ReadingPointAccount.objects.filter(
        bot=bot, telegram_bot_id=telegram_bot_id, user=user, expires_at__gt=now,
    ).exists() or TelegramReadingAccess.objects.filter(
        bot=bot, telegram_bot_id=telegram_bot_id, channel_id=article.channel_id, user=user, expires_at__gt=now,
    ).exists()
