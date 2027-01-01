"""限时阅读的文章、权限、内联卡片和奖励服务。"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from django.db import DatabaseError, transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from botcore.bot.identity import enabled_binding
from botcore.bot.transport import (
    MAX_TELEGRAM_IDENTIFIER, TelegramBotAPITransport, TelegramCredentialsRejected,
    TelegramNetworkDisabled, TelegramReplyRejected, TelegramTransport, is_valid_update_id,
    telegram_bot_id_from_token,
)
from botcore.db_retry import retry_sqlite_write
from botcore.models import (
    TelegramBot,
    TelegramGroup,
    TelegramLoginAccount,
    TelegramReadingAccess,
    TelegramReadingArticle,
    TelegramReadingReward,
    TelegramReadingSettings,
    TelegramReadingShareCard,
    TelegramUser,
)
from botcore.modules import module_revision
from botcore.network import network_snapshot
from botcore.reading.callbacks import ReadingCallback
from botcore.reading.entitlements import has_article_reward, has_reading_access
from botcore.reading.points import reading_day
from botcore.tron.persistence import reserve_sqlite_write
from botcore.tron.telegram_message import TELEGRAM_TEXT_LIMIT, telegram_text_length


INLINE_RESULT_PREFIX = "article:"
SHARE_CHAT_TYPES = {"group", "supergroup", "channel"}
MAX_CARD_HOURS = 8760
PUBLICATION_WINDOW = timedelta(minutes=5)


def reading_settings(bot: TelegramBot) -> TelegramReadingSettings:
    settings, _ = TelegramReadingSettings.objects.get_or_create(bot=bot)
    return settings


def _telegram_user(data: dict[str, Any]) -> TelegramUser:
    """只保存 Telegram 更新中的公开身份字段，避免写入正文或凭据。"""
    telegram_id = data.get("id")
    if not isinstance(telegram_id, int) or not 0 < telegram_id <= MAX_TELEGRAM_IDENTIFIER:
        raise ValueError("无效的 Telegram 用户编号")
    user, _ = TelegramUser.objects.update_or_create(
        telegram_id=telegram_id,
        defaults={
            "username": data.get("username", "") if isinstance(data.get("username", ""), str) else "",
            "first_name": data.get("first_name", "") if isinstance(data.get("first_name", ""), str) else "",
            "last_name": data.get("last_name", "") if isinstance(data.get("last_name", ""), str) else "",
            "language_code": data.get("language_code", "") if isinstance(data.get("language_code", ""), str) else "",
            "is_bot": bool(data.get("is_bot", False)),
            "is_active": True,
        },
    )
    return user


def _available_articles(bot: TelegramBot | int) -> QuerySet[TelegramReadingArticle]:
    """预览、接收发送回执和阅读时都只接受当前仍与机器人关联的来源频道。"""
    return TelegramReadingArticle.objects.filter(
        bot=bot, bot__enabled=True, enabled=True, channel__group_type=TelegramGroup.GroupType.CHANNEL,
        channel__bots__bot=bot, channel__bots__group_type=TelegramGroup.GroupType.CHANNEL,
    )


def _article(article_id: int, bot: TelegramBot | int) -> TelegramReadingArticle | None:
    return _available_articles(bot).select_related("channel", "bot").filter(pk=article_id).first()


def _bound_article(article_id: int, bot: TelegramBot, telegram_bot_id: int) -> TelegramReadingArticle | None:
    """轮询进程可能还持有换绑前的对象，传输身份必须同时匹配当前数据库记录。"""
    if not is_valid_update_id(telegram_bot_id) or bot.telegram_id != telegram_bot_id:
        return None
    # 与轮询入口使用相同的锁顺序。即使单独调用回执服务，也在查询奖励前锁住同一机器人，
    # 直到新卡和奖励一起提交。SQLite 通过空更新先预留写事务，不修改机器人配置。
    reserve_sqlite_write(TelegramBot.objects.filter(pk__isnull=True), "enabled")
    locked = TelegramBot.objects.select_for_update().only("pk").filter(
        pk=bot.pk, enabled=True, telegram_id=telegram_bot_id,
    ).first()
    if locked is None:
        return None
    article = _article(article_id, bot)
    if not article or not article.bot.enabled or article.bot.telegram_id != telegram_bot_id:
        return None
    return article


def _article_key(article: TelegramReadingArticle) -> str:
    # 有符号 64 位主键最多 19 个 ASCII 字节。lr: 回调最多 22 字节，最长结果 ID 为 38 字节。
    if not is_valid_update_id(article.pk):
        raise ValueError("文章编号不在有效范围内。")
    return str(article.pk)


def _share_button(article: TelegramReadingArticle, label: str) -> dict[str, Any]:
    return {
        "text": label,
        "switch_inline_query_chosen_chat": {
            "query": _article_key(article),
            "allow_user_chats": False, "allow_bot_chats": False,
            "allow_group_chats": True, "allow_channel_chats": True,
        },
    }


def article_reply_markup(
    article: TelegramReadingArticle, *, channel_post: bool = False, inline_original: bool = False,
) -> dict[str, Any]:
    """频道原帖只放回调。内联卡和临时回复可以直接打开目标选择器。"""
    key = _article_key(article)
    single = article.tier == TelegramReadingArticle.Tier.SHARE
    action = "lo" if inline_original else "lr"
    read = {"text": "查看全文" if single else "查看文章", "callback_data": f"{action}:{key}"}
    if channel_post:
        buttons = [{"text": "分享解锁", "callback_data": f"ls:{key}"}, read] if single else [read]
    else:
        buttons = [read, _share_button(article, "分享解锁" if single else "分享文章")]
    return {"inline_keyboard": [buttons]}


def public_summary(article: TelegramReadingArticle, suffix: str = "") -> str:
    text = f"{article.title}\n\n{article.summary}"
    limit = TELEGRAM_TEXT_LIMIT - telegram_text_length(suffix)
    if telegram_text_length(text) > limit:
        text = text.encode("utf-16-le")[:2 * (limit - 1)].decode("utf-16-le", errors="ignore") + "…"
    return text + suffix


def _inline_result(article: TelegramReadingArticle, result_id: str) -> dict[str, Any]:
    return {
        "type": "article", "id": result_id, "title": article.title, "description": "限时阅读文章",
        "input_message_content": {
            "message_text": public_summary(article), "link_preview_options": {"is_disabled": True},
        },
        "reply_markup": article_reply_markup(article, inline_original=result_id.startswith("publish:")),
    }


def _publication_query(article: TelegramReadingArticle, publisher_id: int, started: datetime) -> str:
    # 发布和读者分享使用不同的结果编号。发布资格只对指定账号和这一次尚未完成的发布生效。
    binding = f"{article.pk}:{article.bot.telegram_id}:{article.channel.telegram_id}:{publisher_id}"
    value = f"{binding}:{article.updated_at.isoformat()}:{started.isoformat()}"
    signature = salted_hmac("reading.inline.publish", value, algorithm="sha256").hexdigest()[:32]
    return f"publish:{_article_key(article)}:{signature}"


def _publication_results(bot: TelegramBot, query: str, sender_id: int, chat_type: str) -> list[dict[str, Any]]:
    match = re.fullmatch(r"publish:([1-9][0-9]{0,18}):[0-9a-f]{32}", query)
    if not match or chat_type != "channel" or not is_valid_update_id(int(match.group(1))):
        return []
    article = _article(int(match.group(1)), bot)
    if (
        article is None or article.bot.telegram_id != bot.telegram_id or not publication_busy(article)
        or article.tier != TelegramReadingArticle.Tier.SHARE or article.channel_message_id is not None
        or article.published_at is not None or article.publication_via_inline
        or not constant_time_compare(query, _publication_query(article, sender_id, article.publication_started_at))
    ):
        return []
    return [_inline_result(article, query)]


def inline_results(bot: TelegramBot, query: str, chat_type: str = "") -> list[dict[str, Any]]:
    """返回只含摘要的内联结果，正文永远留在后台。"""
    value = query.strip()
    articles = _available_articles(bot).order_by("-updated_at", "-id")
    if value:
        if value.isascii() and value.isdecimal():
            articles = articles.filter(pk=int(value))
        elif value.startswith(INLINE_RESULT_PREFIX):
            suffix = value.removeprefix(INLINE_RESULT_PREFIX)
            articles = articles.filter(pk=int(suffix)) if suffix.isascii() and suffix.isdecimal() else articles.none()
        else:
            articles = articles.filter(title__icontains=value)
    target_type = chat_type if chat_type in SHARE_CHAT_TYPES else "unknown"
    return [
        _inline_result(article, f"{INLINE_RESULT_PREFIX}{_article_key(article)}:{target_type}")
        for article in articles[:20]
    ]


def record_inline_query(update: dict[str, Any], bot: TelegramBot) -> tuple[int | None, list[dict[str, Any]]]:
    """读取内联查询者和查询词，只返回摘要结果。"""
    query = update.get("inline_query")
    if not isinstance(query, dict):
        return None, []
    sender = query.get("from")
    query_text = query.get("query", "")
    chat_type = query.get("chat_type", "")
    if (
        not isinstance(sender, dict) or not is_valid_update_id(sender.get("id")) or sender.get("is_bot")
        or not isinstance(query_text, str) or not isinstance(chat_type, str)
    ):
        return None, []
    user = _telegram_user(sender)
    if chat_type not in SHARE_CHAT_TYPES:
        return user.telegram_id, []
    if query_text.strip().startswith("publish:"):
        return user.telegram_id, _publication_results(bot, query_text, user.telegram_id, chat_type)
    return user.telegram_id, inline_results(bot, query_text, chat_type)


@retry_sqlite_write
@transaction.atomic
def record_chosen_inline_result(
    update: dict[str, Any], bot: TelegramBot, telegram_bot_id: int,
    *, on_award: Callable[[TelegramReadingShareCard], None] | None = None,
) -> TelegramReadingShareCard | None:
    """发送回执固定分享人和时间，单篇在同一事务中发奖。重复通知只返回原卡。"""
    chosen = update.get("chosen_inline_result")
    if not isinstance(chosen, dict):
        return None
    result_id = chosen.get("result_id")
    inline_message_id = chosen.get("inline_message_id")
    sender = chosen.get("from")
    if (
        not isinstance(result_id, str) or not result_id.startswith(INLINE_RESULT_PREFIX) or len(result_id) > 64
        or not isinstance(inline_message_id, str) or not 0 < len(inline_message_id) <= 256
        or not isinstance(sender, dict) or not is_valid_update_id(sender.get("id")) or sender.get("is_bot")
    ):
        return None
    suffix = result_id.removeprefix(INLINE_RESULT_PREFIX)
    article_part, separator, target_type = suffix.partition(":")
    if (
        not separator or not article_part.isascii() or not article_part.isdecimal()
        or not is_valid_update_id(int(article_part)) or target_type not in SHARE_CHAT_TYPES
    ):
        return None
    article = _bound_article(int(article_part), bot, telegram_bot_id)
    if article is None:
        return None
    card = TelegramReadingShareCard.objects.filter(
        bot=bot, telegram_bot_id=telegram_bot_id, inline_message_id=inline_message_id,
    ).first()
    if card is not None:
        return card
    sharer = _telegram_user(sender)
    now = timezone.now()
    settings = reading_settings(bot)
    card = TelegramReadingShareCard.objects.create(
        bot=bot,
        telegram_bot_id=telegram_bot_id,
        article=article,
        result_id=result_id,
        inline_message_id=inline_message_id,
        sharer=sharer,
        selected_at=now,
        # 旧后台曾允许录入超长有效期，历史异常配置不能阻断后续更新。
        expires_at=now + timedelta(hours=min(settings.card_valid_hours, MAX_CARD_HOURS)),
        target_chat_type=target_type,
    )
    if article.tier == TelegramReadingArticle.Tier.SHARE:
        _award_article_on_send(card, settings)
        if card.rewarded_at and on_award:
            on_award(card)
    return card


def _award_article_on_send(card: TelegramReadingShareCard, settings: TelegramReadingSettings) -> None:
    """仅在新建卡片时调用，事务仍持有 _bound_article 取得的机器人写锁。"""
    article = card.article
    now = card.selected_at
    if not settings.rewards_enabled:
        card.reward_failure = "rewards_disabled"
    elif has_article_reward(
        bot=card.bot, telegram_bot_id=card.telegram_bot_id, article=article, user=card.sharer, now=now,
    ):
        card.reward_failure = "article_already_unlocked"
    else:
        minutes = _article_reward_minutes(settings)
        # 发送回执不含点击者或目标会话编号。按卡片唯一性去重，不套用旧版按目标计次的限制。
        TelegramReadingReward.objects.create(
            bot=card.bot, telegram_bot_id=card.telegram_bot_id, channel=article.channel, card=card,
            sharer=card.sharer, scope_article_id=article.pk, reward_date=reading_day(now),
            minutes=minutes, article_expires_at=now + timedelta(minutes=minutes),
        )
        card.rewarded_at = now
    card.save(update_fields=["rewarded_at", "reward_failure"])


def _grant_access_locked(
    *, bot: TelegramBot, telegram_bot_id: int, article: TelegramReadingArticle, user: TelegramUser,
    duration: timedelta, source: str, now: datetime,
) -> TelegramReadingAccess:
    # 传入已核实的身份，绝不使用换绑后的新身份兜底，也不接续其他身份的到期时间。
    if not is_valid_update_id(telegram_bot_id) or bot.telegram_id != telegram_bot_id or bot.pk != article.bot_id:
        raise ValueError("机器人身份与授权请求不一致。")
    access, _ = TelegramReadingAccess.objects.select_for_update().get_or_create(
        bot=bot, telegram_bot_id=telegram_bot_id, channel=article.channel, user=user,
        defaults={"expires_at": now, "source": source},
    )
    start = max(now, access.expires_at)
    try:
        end = start + duration
    except OverflowError:
        end = datetime.max.replace(tzinfo=now.tzinfo)
    settings = reading_settings(bot)
    if settings.cumulative_access_limit_minutes is not None:
        # 降低上限后，新的奖励不能缩短先前已经授予的时长。
        end = max(start, min(end, now + timedelta(minutes=settings.cumulative_access_limit_minutes)))
    access.expires_at = end
    access.source = source
    access.save(update_fields=["expires_at", "source", "updated_at"])
    return access


@transaction.atomic
def grant_reading_access(
    *, bot: TelegramBot, telegram_bot_id: int, article: TelegramReadingArticle, user: TelegramUser,
    duration: timedelta, source: str = TelegramReadingAccess.Source.ADMIN,
    now: datetime | None = None,
) -> TelegramReadingAccess:
    now = now or timezone.now()
    return _grant_access_locked(
        bot=bot, telegram_bot_id=telegram_bot_id, article=article, user=user, duration=duration, source=source, now=now,
    )


def _article_reward_minutes(settings: TelegramReadingSettings) -> int:
    limit = settings.cumulative_access_limit_minutes
    return min(limit, settings.reward_minutes) if limit is not None else settings.reward_minutes


def _try_reward(
    *, callback: ReadingCallback, article: TelegramReadingArticle, telegram_bot_id: int,
    clicker: TelegramUser, now: datetime,
) -> str | None:
    """仅旧频道奖励使用点击回执。任何单篇卡片的点击都不会新建奖励。"""
    if article.tier == TelegramReadingArticle.Tier.SHARE:
        return None
    if not callback.inline_message_id:
        return "missing_inline_message"
    bot = article.bot
    if not is_valid_update_id(telegram_bot_id) or bot.telegram_id != telegram_bot_id:
        return "share_card_missing"
    card = TelegramReadingShareCard.objects.select_for_update().filter(
        bot=bot, telegram_bot_id=telegram_bot_id, article=article, inline_message_id=callback.inline_message_id,
    ).first()
    if card is None or card.sharer_id is None or card.selected_at is None:
        return "share_card_missing"
    # 单篇卡若发出时已处理过，文章后来改层也不能通过点击补领频道奖励。
    if card.reward_failure in {"rewards_disabled", "article_already_unlocked"}:
        return None
    if card.rewarded_at is not None or TelegramReadingReward.objects.filter(card=card).exists():
        return None
    if card.expires_at is None or card.expires_at <= now:
        return "share_card_expired"
    if card.target_chat_instance and card.target_chat_instance != callback.chat_instance:
        return "target_chat_mismatch"
    if card.target_chat_type not in SHARE_CHAT_TYPES:
        return "target_chat_type_unknown"
    if callback.chat is not None and callback.chat["type"] not in SHARE_CHAT_TYPES:
        return "target_chat_type_unknown"
    settings = reading_settings(bot)
    if not settings.rewards_enabled:
        return "rewards_disabled"

    # 同一目标会话的当日额度由所有频道积分奖励共用。
    reward, created = TelegramReadingReward.objects.get_or_create(
        bot=bot, telegram_bot_id=telegram_bot_id, sharer_id=card.sharer_id,
        scope_article_id=0, target_chat_instance=callback.chat_instance, reward_date=reading_day(card.selected_at),
        defaults={"channel": article.channel, "clicker": clicker, "card": card, "minutes": settings.reward_minutes},
    )
    if created:
        _grant_access_locked(
            bot=bot, telegram_bot_id=telegram_bot_id, article=article, user=card.sharer,
            duration=timedelta(minutes=reward.minutes), source=TelegramReadingAccess.Source.SHARE_REWARD, now=now,
        )
        card.rewarded_at = now
    card.target_chat_instance = callback.chat_instance
    card.target_chat_id = callback.chat["id"] if callback.chat else None
    card.clicker = clicker
    card.clicked_at = now
    card.reward_failure = "" if created else "daily_limit_reached"
    card.save(update_fields=[
        "target_chat_instance", "target_chat_id", "clicker", "clicked_at", "rewarded_at", "reward_failure",
    ])
    return card.reward_failure if card.sharer_id == clicker.pk else None


def _article_parts(article: TelegramReadingArticle) -> list[str]:
    """标题和全文合计可能超过单条消息上限，按完整字符分段。"""
    remaining = f"{article.title}\n\n{article.body}".encode("utf-16-le")
    parts = []
    while remaining:
        chunk = remaining[:2 * TELEGRAM_TEXT_LIMIT].decode("utf-16-le", errors="ignore")
        parts.append(chunk)
        remaining = remaining[2 * telegram_text_length(chunk):]
    return parts


@retry_sqlite_write
def _current_article(reply: dict, bot_id: int, telegram_bot_id: int) -> TelegramReadingArticle | None:
    reference = reply["reading_part"]
    article = _article(reference["article"], bot_id)
    if (
        not article or article.channel_id != reference["channel"]
        or article.updated_at.isoformat() != reference["version"] or not article.bot.enabled
        or not telegram_bot_id or article.bot.telegram_id != telegram_bot_id
        or reference.get("tier", TelegramReadingArticle.Tier.POINTS) != article.tier
    ):
        return None
    reader = TelegramUser.objects.filter(telegram_id=reply["chat_id"], is_active=True, is_bot=False).first()
    if reader is None or (
        article.tier != TelegramReadingArticle.Tier.FREE and not has_reading_access(
            bot=article.bot, telegram_bot_id=telegram_bot_id, article=article, user=reader, now=timezone.now(),
        )
    ):
        return None
    return article


def _preview(article: TelegramReadingArticle, chat_id: int, hint: str) -> dict:
    markup = article_reply_markup(article)
    if article.tier == TelegramReadingArticle.Tier.FREE:
        username = article.channel.username
        if re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
            markup["inline_keyboard"].insert(0, [{"text": "关注来源频道", "url": f"https://t.me/{username}"}])
    else:
        markup["inline_keyboard"].append([{"text": "阅读订阅", "callback_data": "rp:subscribe"}])
    return {
        "chat_id": chat_id, "text": public_summary(article, f"\n\n{hint}"),
        "reply_markup": markup, "reading_preview": True,
    }


def refresh_reading_reply(
    reply: dict, bot_id: int, telegram_bot_id: int, transport: TelegramTransport,
    followed: set[tuple[int, int]],
) -> tuple[dict | None, bool]:
    """每次领取发送租约重新鉴权。关注只在本次分段发送内复用，网络请求放在数据库重试之外。"""
    article = _current_article(reply, bot_id, telegram_bot_id)
    if article is None:
        return None, True
    reader = reply["chat_id"]
    binding = article.channel.telegram_id, reader
    if article.tier == TelegramReadingArticle.Tier.FREE and binding not in followed:
        try:
            member = transport.is_channel_member(*binding)
        except (TelegramNetworkDisabled, TelegramCredentialsRejected):
            raise
        except (OSError, RuntimeError, ValueError):
            return _preview(article, reader, "暂时无法核验关注状态，请稍后再点「查看文章」。"), True
        if member is not True:
            return _preview(article, reader, "请先关注来源频道，再点「查看文章」免费阅读。"), True
        followed.add(binding)
        # 网络等待期间文章可能已下线、改层或移至其他频道。
        article = _current_article(reply, bot_id, telegram_bot_id)
        if article is None or article.channel.telegram_id != binding[0]:
            return None, True
    parts = _article_parts(article)
    index = reply["reading_part"]["index"]
    if article.tier == TelegramReadingArticle.Tier.SHARE:
        # 一次回调只发一页。后续页携带文章版本，重新核对点击人的权益。
        if not reply.get("ephemeral_callback_id") or not 0 <= index < len(parts):
            return None, True
        markup = None
        if index + 1 < len(parts):
            signature = _page_signature(article, telegram_bot_id, reader, index + 1)
            page = f"lp:{_article_key(article)}:{index + 1}:{signature}"
            markup = {"inline_keyboard": [[{"text": "下一页", "callback_data": page}]]}
        return {
            "chat_id": reader, "text": parts[index], "reply_markup": markup,
            "replace_original": index == 0 and markup is None,
        }, True
    return {
        "chat_id": reader, "text": parts[index],
        "reply_markup": article_reply_markup(article) if index == len(parts) - 1 else None,
    }, False


def _share_hint(settings: TelegramReadingSettings, failure: str | None, *, share_or_paid: bool) -> str:
    if not settings.rewards_enabled or failure == "rewards_disabled":
        return "分享奖励已暂停。"
    if failure == "daily_limit_reached":
        return "这个群或频道的本次额度已用完。请换个目标分享，或等北京时间 04:00 重置后再分享。"
    if failure == "share_card_expired":
        return "分享卡片已过期，请重新分享。"
    if not share_or_paid:
        return "分享后点目标群组或频道中的卡片，可解锁本频道积分文章。"
    minutes = _article_reward_minutes(settings)
    duration = f"{minutes // 60} 小时" if minutes % 60 == 0 else f"{minutes} 分钟"
    return (
        "点「选择群组或频道」，或用内联原帖的「分享解锁」发出卡片。"
        f"仅解锁本篇 {duration}。返回原频道，如未自动显示，请点「查看全文」。"
    )


def _page_signature(article: TelegramReadingArticle, telegram_bot_id: int, reader_id: int, page: int) -> str:
    # 只在上一页生成后续按钮。128 位签名使最长的回调仍只有 58 字节，权限另行逐页核验。
    binding = f"{telegram_bot_id}:{article.pk}:{article.updated_at.isoformat()}:{reader_id}:{page}"
    return salted_hmac("botcore.reading.page", binding, algorithm="sha256").hexdigest()[:32]


def _single_article_reply(
    callback: ReadingCallback, article: TelegramReadingArticle, reader: TelegramUser,
    telegram_bot_id: int, now: datetime,
) -> dict[str, Any]:
    if callback.page:
        expected = _page_signature(article, telegram_bot_id, callback.sender_id, callback.page)
        if not constant_time_compare(callback.page_signature, expected) or callback.page >= len(_article_parts(article)):
            return {"text": "文章已变更或翻页按钮已失效，请从原帖重新查看。", "reply_markup": None}
    if not callback.share and has_reading_access(
        bot=article.bot, telegram_bot_id=telegram_bot_id, article=article, user=reader, now=now,
    ):
        return {
            "text": "", "reply_markup": None,
            "reading_part": {
                "article": article.pk, "channel": article.channel_id, "tier": article.tier,
                "version": article.updated_at.isoformat(), "index": callback.page,
            },
        }
    settings = reading_settings(article.bot)
    hint = _share_hint(settings, None, share_or_paid=True)
    if settings.paid_product_id:
        hint += "\n有效付费订阅者可直接查看全文。"
    markup = None
    if settings.rewards_enabled:
        markup = {"inline_keyboard": [[_share_button(article, "选择群组或频道")]]}
    reply = {"text": public_summary(article, f"\n\n{hint}"), "reply_markup": markup}
    # 普通帖能直接验证频道。内联回调没有 chat，仅对管理员发布专用的原帖按钮记住临时摘要。
    original = (
        callback.inline_original and not callback.chat and article.publication_via_inline and callback.inline_message_id
    ) or (callback.chat and callback.chat.get("id") == article.channel.telegram_id)
    if original and article.channel_message_id and article.published_at and settings.rewards_enabled:
        reply["unlock_preview"] = [
            article.pk, article.updated_at.isoformat(), article.channel.telegram_id, callback.inline_original,
        ]
    return reply


@transaction.atomic
def reading_callback_replies(
    callback: ReadingCallback, bot: TelegramBot, telegram_bot_id: int, *, allow_reward: bool = True,
) -> list[dict[str, Any]]:
    article = _bound_article(callback.article_id, bot, telegram_bot_id)
    if article is None or (
        (callback.share or callback.page) and article.tier != TelegramReadingArticle.Tier.SHARE
    ) or (
        callback.inline_original and (not article.publication_via_inline or not callback.inline_message_id or callback.chat)
    ):
        return [{
            "chat_id": callback.sender_id, "text": "这篇文章已下线或已变更。", "reply_markup": None,
            "ephemeral_callback_id": callback.callback_id, "reading_preview": True,
        }]
    clicker = _telegram_user(callback.sender)
    now = timezone.now()
    if article.tier == TelegramReadingArticle.Tier.SHARE:
        reply = _single_article_reply(callback, article, clicker, telegram_bot_id, now)
        return [{
            "chat_id": callback.sender_id, "ephemeral_callback_id": callback.callback_id,
            "reading_preview": "reading_part" not in reply, **reply,
        }]
    failure = None
    if allow_reward:
        failure = _try_reward(
            callback=callback, article=article, telegram_bot_id=telegram_bot_id, clicker=clicker, now=now,
        )
    if article.tier == TelegramReadingArticle.Tier.FREE or has_reading_access(
        bot=bot, telegram_bot_id=telegram_bot_id, article=article, user=clicker, now=now,
    ):
        return [{
            "chat_id": callback.sender_id, "text": "", "reply_markup": None,
            "reading_part": {
                "article": article.pk, "channel": article.channel_id, "tier": article.tier,
                "version": article.updated_at.isoformat(), "index": index,
            },
        } for index in range(len(_article_parts(article)))]
    if article.tier == TelegramReadingArticle.Tier.PAID:
        return [_preview(article, callback.sender_id, "本篇需要付费订阅，请发送 /subscribe 查看套餐。")]
    settings = reading_settings(bot)
    hint = _share_hint(settings, failure, share_or_paid=False)
    return [_preview(article, callback.sender_id, f"本篇需要积分订阅。发送 /redeem 用 100 积分兑换 10 天。\n{hint}")]


class PublicationConflict(Exception):
    """其他请求已开始发布，或当前页面中的文章版本已过期。"""


class PublicationUnknown(Exception):
    """发帖结果无法确认，必须先核对目标频道。"""


def next_article_version(article: TelegramReadingArticle, now: datetime | None = None) -> datetime:
    # 即使时钟回拨或同一微秒内连续写入，已确认过的版本也不能再用。
    return max(now or timezone.now(), article.updated_at + timedelta(microseconds=1))


def publication_busy(article: TelegramReadingArticle) -> bool:
    started = article.publication_started_at
    return started is not None and started > timezone.now() - PUBLICATION_WINDOW


@retry_sqlite_write
def _claim_publication(article: TelegramReadingArticle, started: datetime) -> bool:
    # 单条条件写入取得发布资格。编辑、删除和再次发布不能覆盖正在处理的快照。
    return bool(TelegramReadingArticle.objects.filter(
        Q(publication_started_at__isnull=True) | Q(publication_started_at__lte=started - PUBLICATION_WINDOW),
        pk=article.pk, bot_id=article.bot_id, channel_id=article.channel_id, enabled=True,
        channel_message_id=article.channel_message_id, updated_at=article.updated_at,
    ).update(publication_started_at=started))


@retry_sqlite_write
def _finish_publication(article: TelegramReadingArticle, started: datetime, **result) -> bool:
    # 超时后允许重新编辑。迟到的回执只能写回原草稿和原发布占位。
    return bool(TelegramReadingArticle.objects.filter(
        pk=article.pk, updated_at=article.updated_at, publication_started_at=started,
    ).update(publication_started_at=None, **result))


def _publication_permitted(article: TelegramReadingArticle, token: str, started: datetime | None = None) -> bool:
    # 领取前与实际发出 HTTP 请求前复核，快速停启或换绑也会撤销旧请求。
    bot = article.bot
    # 频道资料和机器人关联可以在文章版本不变时更新，两次核对都要检查原目标。
    bindings = enabled_binding(bot).filter(
        telegram_id=bot.telegram_id,
        groups__group_id=article.channel_id, groups__group_type=TelegramGroup.GroupType.CHANNEL,
        groups__group__telegram_id=article.channel.telegram_id,
        groups__group__group_type=TelegramGroup.GroupType.CHANNEL,
    )
    if started is not None:
        # 进程挂起超过五分钟后，文章可能已被编辑或由另一请求重新领取。
        if started <= timezone.now() - PUBLICATION_WINDOW:
            raise PublicationConflict("发布已超时，请核对频道并刷新。")
        bindings = bindings.filter(
            reading_articles__pk=article.pk, reading_articles__enabled=True,
            reading_articles__updated_at=article.updated_at, reading_articles__publication_started_at=started,
            reading_articles__channel_id=article.channel_id,
            reading_articles__channel_message_id=article.channel_message_id,
        )
    try:
        current = bindings.first()
    except DatabaseError:
        raise TelegramNetworkDisabled("暂时无法核对机器人状态，已暂停发布。") from None
    if current is None or current.resolve_token() != token:
        raise PublicationConflict("发布状态、机器人配置或目标频道已变更，请刷新后重新核对。")
    return True


def _publisher_state(account: TelegramLoginAccount) -> tuple:
    try:
        networks = network_snapshot()
        modules = module_revision("reading", "accounts")
        switches = networks["telegram"], networks["telegram_account"]
        if modules is None or not all(enabled for enabled, _ in switches):
            raise TelegramNetworkDisabled("请检查阅读、账号模块及两项 Telegram 网络许可。")
        current_session = TelegramLoginAccount.objects.filter(
            pk=account.pk, status=TelegramLoginAccount.Status.LOGGED_IN, telegram_id=account.telegram_id,
            updated_at=account.updated_at,
        ).values_list("session_string", flat=True).first()
    except DatabaseError:
        raise TelegramNetworkDisabled("暂时无法核对管理员账号，已暂停发布。") from None
    if not is_valid_update_id(account.telegram_id) or not current_session or current_session != account.session_string:
        raise PublicationConflict("发布账号已变更或已退出，请刷新后重新核对。")
    return modules, switches


def publish_article(
    article: TelegramReadingArticle, *, publisher: TelegramLoginAccount | None = None,
) -> TelegramReadingArticle:
    """普通帖由机器人发布或更新，管理员会话仅用于分享文章首次内联发布。两者只发送公开摘要。"""
    from botcore.reading.inline_publisher import InlinePublishError, send_inline_article

    bot = article.bot
    if article.publication_via_inline or (publisher is not None and (
        article.tier != TelegramReadingArticle.Tier.SHARE or article.channel_message_id is not None
        or article.published_at is not None
    )):
        raise PublicationConflict("仅未发布的分享文章支持管理员内联发布，已发布的内联卡片不能重发。")
    if not bot.enabled:
        raise PublicationConflict("机器人已停用，请刷新后重新核对。")
    token = bot.resolve_token()
    if not token:
        raise ValueError("机器人没有可用令牌。")
    if not is_valid_update_id(bot.telegram_id) or telegram_bot_id_from_token(token) != bot.telegram_id:
        raise PublicationConflict("机器人身份与令牌不一致，请核对机器人配置。")

    _publication_permitted(article, token)
    publisher_state = _publisher_state(publisher) if publisher is not None else None
    transport = TelegramBotAPITransport(token)
    text = public_summary(article)
    markup = article_reply_markup(article, channel_post=True)
    started = timezone.now()
    if not _claim_publication(article, started):
        raise PublicationConflict("文章已变更、已停用或正在发布，请先核对频道并刷新。")
    # 网络请求在自动提交的条件写入之后，数据库重试绝不能重放外发。
    transport.polling_permitted = lambda: _publication_permitted(article, token, started)
    message_id = article.channel_message_id
    try:
        if publisher is not None:
            def check_permitted() -> None:
                _publication_permitted(article, token, started)
                if _publisher_state(publisher) != publisher_state:
                    raise TelegramNetworkDisabled("模块或网络许可已变更，请重新核对后发布。")

            message_id = send_inline_article(
                article, publisher, query=_publication_query(article, publisher.telegram_id, started),
                check_permitted=check_permitted,
            )
        elif message_id:
            transport.edit_message_text(article.channel.telegram_id, message_id, text, markup)
        else:
            message_id = transport.send_message_with_id(article.channel.telegram_id, text, markup)
    except (PublicationConflict, InlinePublishError, TelegramCredentialsRejected, TelegramNetworkDisabled,
            TelegramReplyRejected):
        _finish_publication(article, started)
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        # 超时可能已经发帖，保留五分钟的发布占位，禁止立即重发。
        raise PublicationUnknown from exc
    now = timezone.now()
    version = next_article_version(article, now)
    try:
        if not _finish_publication(
            article, started, channel_message_id=message_id, published_at=now, updated_at=version,
            publication_via_inline=publisher is not None,
        ):
            raise PublicationUnknown
    except DatabaseError as exc:
        raise PublicationUnknown from exc
    article.channel_message_id = message_id
    article.publication_via_inline = publisher is not None
    article.updated_at = version
    article.published_at = now
    article.publication_started_at = None
    return article
