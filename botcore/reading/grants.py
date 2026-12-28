"""手工授权按原请求返回首次结果，不在重试时重复延长阅读期限。"""

from datetime import timedelta
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from botcore.db_retry import retry_sqlite_write
from botcore.models import ReadingGrantReceipt, TelegramBot, TelegramReadingArticle, TelegramUser
from botcore.reading.services import grant_reading_access
from botcore.tron.persistence import reserve_sqlite_write


class GrantConflict(Exception):
    """请求编号已用于不同授权，或授权目标已变更。"""


@retry_sqlite_write
@transaction.atomic
def grant_article_access(
    article: TelegramReadingArticle, *, request_id: UUID, user: int, duration_minutes: int,
    expected_telegram_bot_id: int,
) -> tuple[ReadingGrantReceipt, bool]:
    # 与机器人更新和商品绑定共用先锁机器人、再锁业务对象的顺序。
    reserve_sqlite_write(TelegramBot.objects.filter(pk__isnull=True), "enabled")
    bot = TelegramBot.objects.select_for_update().only("telegram_id").get(pk=article.bot_id)
    current = TelegramReadingArticle.objects.select_for_update().get(pk=article.pk)
    if (
        not bot.telegram_id or bot.telegram_id < 1 or bot.telegram_id != article.bot.telegram_id
        or bot.telegram_id != expected_telegram_bot_id
        or current.bot_id != bot.pk or current.channel_id != article.channel_id
    ):
        raise GrantConflict("机器人身份或文章来源已变更，请刷新后重新确认。")

    target = {
        "bot_id": bot.pk, "telegram_bot_id": bot.telegram_id, "article_id": current.pk,
        "channel_id": current.channel_id, "user_id": user, "duration_minutes": duration_minutes,
    }
    # 先占用全局请求编号，再修改权益。首次截止时间和回执在同一事务完成，任一步失败都可原号重试。
    receipt, created = ReadingGrantReceipt.objects.get_or_create(
        request_id=request_id, defaults={**target, "expires_at": timezone.now()},
    )
    if not created:
        if any(getattr(receipt, key) != value for key, value in target.items()):
            raise GrantConflict("请求编号已用于其他授权，请核对授权对象和时长。")
        return receipt, True
    if current.tier != TelegramReadingArticle.Tier.POINTS:
        raise ValidationError("仅积分层文章支持手工授权，授权只在来源频道生效。")

    reader = TelegramUser.objects.select_for_update().get(pk=user)
    access = grant_reading_access(
        bot=bot, telegram_bot_id=receipt.telegram_bot_id, article=current, user=reader,
        duration=timedelta(minutes=duration_minutes),
    )
    receipt.expires_at = access.expires_at
    receipt.save(update_fields=["expires_at"])
    return receipt, False
