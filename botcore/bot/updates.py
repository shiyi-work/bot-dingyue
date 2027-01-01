from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any, NotRequired, TypedDict
from uuid import uuid4

from django.db import connection, transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone

from botcore.bot.button_modules import ButtonCallback, module_replies, parse_button_callback
from botcore.bot.button_presets import READING_BUTTONS
from botcore.bot.id_query import is_id_share
from botcore.bot.price_888_quotes import resolve_price_888_reply
from botcore.bot.private_support import (
    SupportCallback,
    parse_support_callback,
    support_callback_replies,
)
from botcore.bot.reminder_input import refresh_reminder_reply
from botcore.bot.reminder_keys import ReminderCallback, parse_reminder_callback
from botcore.bot.reminder_menu import reminder_callback_reply
from botcore.bot.transport import EphemeralReceipt, TelegramReplyRejected, TelegramTransport, is_valid_update_id
from botcore.bot.usdt_price import resolve_price_reply
from botcore.bot.wallet_menu import refresh_recharge_reply
from botcore.db_retry import retry_sqlite_write
from botcore.middleware import MessageContext, plan_message_replies
from botcore.middleware.commands import is_known_command
from botcore.middleware.welcome import confirm_sent_keyboard, welcome_enabled
from botcore.models import (
    TelegramBot,
    TelegramBotButton,
    TelegramBotGroup,
    TelegramBotUser,
    TelegramGroup,
    TelegramGroupMember,
    TelegramUpdateReceipt,
    TelegramUser,
)
from botcore.modules import module_enabled, module_snapshot
from botcore.private_notices.callbacks import NoticeCallback, notice_reply, parse_notice_callback
from botcore.private_notices.incoming import process_business_update
from botcore.reading import READING_COMMANDS
from botcore.reading.callbacks import ReadingCallback, parse_reading_callback
from botcore.reading.menu import PointCallback, parse_point_callback, reading_menu
from botcore.reading.services import (
    reading_callback_replies, record_chosen_inline_result, record_inline_query, refresh_reading_reply,
)
from botcore.reading.temporary import remember_preview, schedule_unlocked_article
from botcore.tron.persistence import reserve_sqlite_write


# Keep the component name used by existing runtime log readers.
logger = logging.getLogger("botcore.services.telegram")
REPLY_LEASE_DURATION = timedelta(minutes=2)
RECEIPT_RETENTION = timedelta(days=2)
EPHEMERAL_WINDOW = timedelta(seconds=15)

MEMBER_MESSAGE_FIELDS = {
    "animation", "audio", "caption", "contact", "dice", "document", "game",
    "location", "photo", "poll", "sticker", "story", "text", "venue", "video",
    "video_note", "voice",
}


class TelegramReplyInProgress(RuntimeError):
    """其他工作单元持有回复发送权时，暂停推进该条更新的轮询 offset。"""


@dataclass(frozen=True)
class UpdateResult:
    """Summary of a persisted update and its confirmed replies."""

    user_id: int | None = None
    group_id: int | None = None
    replies_sent: int = 0
    command: str | None = None


@dataclass(frozen=True)
class MessageUpdate:
    """The message fields used by Bot processing and reply middleware."""

    message: dict[str, Any]
    sender: dict[str, Any]
    chat: dict[str, Any]
    chat_id: int
    text: str
    command: str | None
    command_target: str = ""
    for_other_bot: bool = False

    @property
    def private_user_id(self) -> int | None:
        user_id = self.sender.get("id")
        chat_id = self.chat.get("id")
        if (
            self.chat.get("type") != "private" or type(chat_id) is not int or chat_id != user_id
            or not is_valid_update_id(user_id) or self.sender.get("is_bot") is True
            or self.message.get("sender_chat")
        ):
            return None
        return user_id


class Reply(TypedDict):
    """A pending outgoing Telegram message stored on an update receipt."""

    chat_id: int
    text: str
    reply_markup: dict[str, Any] | None
    entities: NotRequired[list[dict[str, Any]]]
    price_request: NotRequired[dict[str, str]]
    price_888_request: NotRequired[str]
    edit_message_id: NotRequired[int]
    recharge_order_number: NotRequired[str]
    keyboard_parent_id: NotRequired[int]
    reminder_controls: NotRequired[bool]
    reminder_preview: NotRequired[str]
    reminder_detail: NotRequired[list[int]]
    reading_part: NotRequired[dict[str, Any]]
    reading_preview: NotRequired[bool]
    ephemeral_callback_id: NotRequired[str]
    replace_original: NotRequired[bool]
    unlock_preview: NotRequired[list]
    inline_query_id: NotRequired[str]
    inline_results: NotRequired[list[dict[str, Any]]]
    cache_time: NotRequired[int]
    is_personal: NotRequired[bool]


def _persist_user(
    data: dict[str, Any],
    bot: TelegramBot,
    *,
    private: bool = False,
    count_message: bool = True,
) -> tuple[TelegramUser, bool]:
    telegram_id = int(data["id"])
    defaults = {
        "username": data.get("username", ""),
        "first_name": data.get("first_name", ""),
        "last_name": data.get("last_name", ""),
        "language_code": data.get("language_code", ""),
        "is_bot": bool(data.get("is_bot", False)),
        "is_active": True,
    }
    user, _ = TelegramUser.objects.update_or_create(telegram_id=telegram_id, defaults=defaults)
    if count_message:
        TelegramUser.objects.filter(pk=user.pk).update(message_count=F("message_count") + 1)
    user.refresh_from_db()
    bot_user, _ = TelegramBotUser.objects.get_or_create(bot=bot, user=user)
    relation = TelegramBotUser.objects.filter(pk=bot_user.pk)
    relation_updates = {
        "username": user.username,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "language_code": user.language_code,
        "last_seen_at": timezone.now(),
    }
    if count_message:
        relation_updates["message_count"] = F("message_count") + 1
    relation.update(**relation_updates)
    # 首次私聊与计数、待发回复同事务。并发更新中只有成功翻转标记的那条可自动欢迎。
    first_private = (
        private and not bot_user.private_seen
        and relation.filter(private_seen=False).update(private_seen=True) == 1
    )
    return user, first_private


def _persist_group(chat: dict[str, Any], bot: TelegramBot) -> TelegramGroup | None:
    chat_type = chat.get("type")
    if chat_type not in {"group", "supergroup", "channel"}:
        return None
    details = {"title": chat.get("title", ""), "username": chat.get("username", ""), "group_type": chat_type}
    group, _ = TelegramGroup.objects.update_or_create(
        telegram_id=int(chat["id"]), defaults={**details, "is_active": True},
    )
    TelegramGroup.objects.filter(pk=group.pk).update(message_count=F("message_count") + 1)
    group.refresh_from_db()
    TelegramBotGroup.objects.update_or_create(
        bot=bot, group=group,
        defaults={**details, "message_count": F("message_count") + 1, "last_seen_at": timezone.now()},
        create_defaults={**details, "message_count": 1},
    )
    return group


def _persist_group_member(
    message: dict[str, Any],
    bot: TelegramBot,
    group: TelegramGroup | None,
    user: TelegramUser,
    sender: dict[str, Any],
) -> TelegramGroupMember | None:
    if not group or group.group_type not in {TelegramGroup.GroupType.GROUP, TelegramGroup.GroupType.SUPERGROUP}:
        return None
    if message.get("sender_chat") or "new_chat_members" in message or not MEMBER_MESSAGE_FIELDS.intersection(message):
        return None

    member, _ = TelegramGroupMember.objects.update_or_create(
        bot=bot,
        group=group,
        user=user,
        defaults={
            "username": sender.get("username", ""),
            "first_name": sender.get("first_name", ""),
            "last_name": sender.get("last_name", ""),
        },
    )
    TelegramGroupMember.objects.filter(pk=member.pk).update(message_count=F("message_count") + 1)
    member.refresh_from_db()
    return member


def _parse_message(update: dict[str, Any]) -> MessageUpdate | None:
    message = update.get("message") or {}
    sender = message.get("from") or {}
    chat = message.get("chat") or {}
    if not sender.get("id") or not chat.get("id"):
        return None
    text = (message.get("text") or "").strip()
    command = None
    target = ""
    if text.startswith("/") and not (chat.get("type") == "private" and is_id_share(message)):
        # 只有命令词内的 @ 指定机器人，处理器仍从原文读取区分大小写的参数。
        verb, mention, target = text.split(maxsplit=1)[0].lower().partition("@")
        if is_known_command(verb) and (not mention or (target and "@" not in target)):
            command = verb
    return MessageUpdate(message, sender, chat, int(chat["id"]), text, command, command_target=target)


def _capture_message(
    message: MessageUpdate, bot: TelegramBot, telegram_bot_id: int,
) -> tuple[UpdateResult, list[dict[str, Any]], TelegramUser]:
    private = message.private_user_id is not None and not message.for_other_bot
    user, first_private = _persist_user(message.sender, bot, private=private)
    group = _persist_group(message.chat, bot)
    _persist_group_member(message.message, bot, group, user, message.sender)

    if private and telegram_bot_id and MEMBER_MESSAGE_FIELDS.intersection(message.message):
        # 私聊证据与更新回执同事务记录，群聊活动和欢迎开关不影响已确认的身份。
        TelegramBotUser.objects.filter(bot=bot, user=user).exclude(
            private_telegram_bot_id=telegram_bot_id,
        ).update(private_telegram_bot_id=telegram_bot_id)

    welcome = welcome_enabled(bot)
    welcome_users = []
    if group and group.group_type in {TelegramGroup.GroupType.GROUP, TelegramGroup.GroupType.SUPERGROUP}:
        # 入群资料属于基础目录，既不依赖欢迎开关，也不构成发言或首次私聊。
        seen = set()
        for member in message.message.get("new_chat_members") or []:
            if not isinstance(member, dict) or member.get("is_bot") or not is_valid_update_id(member.get("id")):
                continue
            member_id = member["id"]
            if member_id in seen:
                continue
            seen.add(member_id)
            if member_id != user.telegram_id:
                _persist_user(member, bot, count_message=False)
            if welcome:
                welcome_users.append(member)
    elif welcome and first_private and not message.text.startswith("/") and message.command not in READING_COMMANDS:
        welcome_users.append(message.sender)

    result = UpdateResult(
        user_id=user.telegram_id,
        group_id=group.telegram_id if group else None,
        command=message.command,
    )
    return result, welcome_users, user


def _plan_replies(
    message: MessageUpdate,
    bot: TelegramBot,
    welcome_users: list[dict[str, Any]],
    telegram_bot_id: int = 0,
    *,
    receipt_id: int | None = None,
    user: TelegramUser | None = None,
) -> list[Reply]:
    if message.for_other_bot:
        return []
    ctx = MessageContext(
        message=message, bot=bot, welcome_users=list(welcome_users), telegram_bot_id=telegram_bot_id,
        receipt_id=receipt_id, user=user,
    )
    plan_message_replies(ctx)
    return ctx.replies


def _get_update_receipt(
    bot: TelegramBot, telegram_bot_id: int, update_id: int,
) -> tuple[TelegramUpdateReceipt, bool]:
    # Telegram 更新最多保留一天，长时间空闲后可能复用更新编号。
    now = timezone.now()
    TelegramUpdateReceipt.objects.filter(bot=bot, created_at__lt=now - RECEIPT_RETENTION).filter(
        Q(send_lease_until__isnull=True) | Q(send_lease_until__lte=now),
    ).delete()
    return TelegramUpdateReceipt.objects.get_or_create(
        bot=bot, telegram_bot_id=telegram_bot_id, update_id=update_id,
    )


@transaction.atomic
def _record_update(
    message: MessageUpdate, bot: TelegramBot, telegram_bot_id: int, update_id: int,
    *, reading_entry: bool = False,
) -> tuple[TelegramUpdateReceipt, UpdateResult]:
    if reading_entry:
        _lock_reading_update(bot)
    elif message.command == "/cdk" and message.private_user_id is not None and connection.features.has_select_for_update:
        # 与调账一致先锁机器人再锁用户。MySQL 插入回执会先持有机器人外键共享锁，
        # 若两次兑换都等到核销阶段才升为排他锁，可能互相等待。
        TelegramBot.objects.select_for_update().only("pk").get(pk=bot.pk)
    receipt, created = _get_update_receipt(bot, telegram_bot_id, update_id)
    if not created:
        if not receipt.pending_replies:
            return receipt, UpdateResult()
        group_id = message.chat_id if message.chat.get("type") in TelegramGroup.GroupType.values else None
        return receipt, UpdateResult(user_id=int(message.sender["id"]), group_id=group_id, command=message.command)

    result, welcome_users, user = _capture_message(message, bot, telegram_bot_id)
    # 私聊用户行已锁定。监听变更、客服任务和待发回复沿用更新回执事务。
    receipt.pending_replies = _plan_replies(
        message, bot, welcome_users, telegram_bot_id, receipt_id=receipt.pk, user=user,
    )
    if receipt.pending_replies:
        receipt.save(update_fields=["pending_replies"])
    return receipt, result


@transaction.atomic
def _record_button_callback(
    callback: ButtonCallback | SupportCallback | NoticeCallback | ReminderCallback,
    bot: TelegramBot, telegram_bot_id: int, update_id: int,
) -> TelegramUpdateReceipt:
    # 模块操作和待发回复一并提交，发送失败时只重试回复。
    if isinstance(callback, ButtonCallback) and callback.module in READING_BUTTONS:
        _lock_reading_update(bot)
    elif (
        isinstance(callback, ButtonCallback) and callback.shop_action
        and callback.shop_action.action == "commit" and connection.features.has_select_for_update
    ):
        # 订单也会锁机器人。写入带外键的回执前先取排他锁，避免两个买家同时升级共享锁。
        TelegramBot.objects.select_for_update().only("pk").get(pk=bot.pk)
    receipt, created = _get_update_receipt(bot, telegram_bot_id, update_id)
    if created:
        if isinstance(callback, NoticeCallback):
            receipt.pending_replies = [notice_reply(callback, bot, telegram_bot_id)]
        elif isinstance(callback, ReminderCallback):
            receipt.pending_replies = [reminder_callback_reply(callback, bot, telegram_bot_id)]
        elif isinstance(callback, SupportCallback):
            receipt.pending_replies = support_callback_replies(callback, bot, telegram_bot_id)
        else:
            receipt.pending_replies = module_replies(callback, bot, telegram_bot_id)
        if receipt.pending_replies:
            receipt.save(update_fields=["pending_replies"])
    return receipt


def _lock_reading_update(bot: TelegramBot) -> None:
    # MySQL 在写入有外键的回执前锁定机器人，统一同一机器人的卡片和用户更新顺序。
    if connection.features.has_select_for_update:
        TelegramBot.objects.select_for_update().only("pk").get(pk=bot.pk)
    else:
        reserve_sqlite_write(TelegramUpdateReceipt.objects.filter(pk__isnull=True), "update_id")


@retry_sqlite_write
@transaction.atomic
def _record_reading_update(
    update: dict[str, Any], callback: ReadingCallback | PointCallback | None, bot: TelegramBot,
    telegram_bot_id: int, update_id: int, transport: TelegramTransport,
) -> tuple[TelegramUpdateReceipt, int | None]:
    """把回执、分享证据、奖励和待发回复一起提交。重放仅续发未确认的部分。"""
    _lock_reading_update(bot)
    receipt, created = _get_update_receipt(bot, telegram_bot_id, update_id)
    if isinstance(callback, PointCallback):
        user_id = callback.sender_id
        if created:
            user = TelegramUser.objects.filter(telegram_id=user_id).first()
            if user is not None:
                receipt.pending_replies = [reading_menu(bot, telegram_bot_id, user, callback.action, callback.token)]
            else:
                receipt.pending_replies = [{"chat_id": user_id, "text": "请先发送 /subscribe。", "reply_markup": None}]
    elif callback is not None:
        user_id = callback.sender_id
        if created:
            receipt.pending_replies = reading_callback_replies(callback, bot, telegram_bot_id)
        elif receipt.pending_replies:
            # 旧版单篇阅读曾向私聊投递。升级后只为原读者重建临时回复，不重做奖励。
            first = receipt.pending_replies[0]
            part = first.get("reading_part")
            if "ephemeral_callback_id" in first or first.get("chat_id") != user_id:
                return receipt, user_id
            if part is None:
                # 旧摘要没有文章类型，旧回执还可能包含完整正文，按当前权限重新生成。
                receipt.pending_replies = reading_callback_replies(callback, bot, telegram_bot_id, allow_reward=False)
                receipt.save(update_fields=["pending_replies"])
            elif part.get("tier") == "share":
                # 保留原来的版本和页码，重试时仍然要重新鉴权。后续页由读者点击领取。
                receipt.pending_replies = [{**first, "ephemeral_callback_id": callback.callback_id}]
                receipt.save(update_fields=["pending_replies"])
    else:
        inline = "inline_query" in update
        event = update["inline_query" if inline else "chosen_inline_result"]
        sender = event.get("from") if isinstance(event, dict) else None
        user_id = sender.get("id") if isinstance(sender, dict) and is_valid_update_id(sender.get("id")) else None
        if created and inline:
            user_id, results = record_inline_query(update, bot)
            receipt.pending_replies = [{
                "inline_query_id": event["id"], "inline_results": results, "cache_time": 0, "is_personal": True,
            }]
        elif created:
            record_chosen_inline_result(
                update, bot, telegram_bot_id, on_award=lambda card: schedule_unlocked_article(card, transport),
            )
    if created and receipt.pending_replies:
        receipt.save(update_fields=["pending_replies"])
    return receipt, user_id


def _resolve_quote(reply: Reply) -> Reply:
    # 发送超时留下的查价请求重放时也必须复核，不能从回执绕过外部访问开关。
    if ("price_888_request" in reply and not module_enabled("price_888")) or (
        "price_request" in reply and not module_enabled("usdt_price")
    ):
        return {"chat_id": reply["chat_id"], "text": "行情查询已停用。", "reply_markup": None}
    if "price_888_request" in reply:
        return resolve_price_888_reply(reply)
    if "price_request" in reply:
        return resolve_price_reply(reply)
    return reply


def _send_reply(transport: TelegramTransport, reply: Reply) -> EphemeralReceipt | None:
    """菜单位置仅用于确认回执，不能作为 Bot API 的参数发送。"""
    if "ephemeral_callback_id" in reply:
        return transport.send_ephemeral_message(
            callback_query_id=reply["ephemeral_callback_id"], text=reply["text"], reply_markup=reply["reply_markup"],
            replace_original=reply.get("replace_original", False),
        )
    outgoing = reply.copy()
    inline_query_id = outgoing.pop("inline_query_id", None)
    if inline_query_id is not None:
        results = outgoing.pop("inline_results", [])
        cache_time = outgoing.pop("cache_time", 0)
        is_personal = outgoing.pop("is_personal", True)
        transport.answer_inline_query(
            inline_query_id, results, cache_time=cache_time, is_personal=is_personal,
        )
        return
    outgoing.pop("keyboard_parent_id", None)
    outgoing.pop("reading_preview", None)
    if "edit_message_id" in outgoing:
        message_id = outgoing.pop("edit_message_id")
        transport.edit_message_text(message_id=message_id, **outgoing)
    else:
        transport.send_message(**outgoing)


@retry_sqlite_write
@transaction.atomic
def _claim_replies(receipt_id: int) -> tuple[QuerySet[TelegramUpdateReceipt], list[Reply]]:
    """先领取租约，再读取当前待发列表。遇到锁冲突时整笔回滚，绝不重试网络发送。"""
    lease_id = uuid4()
    now = timezone.now()
    claimed = TelegramUpdateReceipt.objects.filter(pk=receipt_id).filter(
        Q(send_lease_until__isnull=True) | Q(send_lease_until__lte=now),
    ).update(send_lease_id=lease_id, send_lease_until=now + REPLY_LEASE_DURATION)
    if not claimed:
        raise TelegramReplyInProgress("Another worker is sending replies for this update")
    owned = TelegramUpdateReceipt.objects.filter(pk=receipt_id, send_lease_id=lease_id)
    return owned, owned.values_list("pending_replies", flat=True).get()


@retry_sqlite_write
@transaction.atomic
def _confirm_reply(
    owned: QuerySet[TelegramUpdateReceipt], receipt: TelegramUpdateReceipt,
    remaining: list[Reply], sent: Reply | None,
) -> None:
    if not owned.update(pending_replies=remaining, send_lease_until=timezone.now() + REPLY_LEASE_DURATION):
        raise TelegramReplyInProgress("Reply lease expired before the outcome could be recorded")
    if sent is not None and "chat_id" in sent:
        confirm_sent_keyboard(receipt.bot_id, receipt.telegram_bot_id, sent)


def _send_pending_replies(receipt: TelegramUpdateReceipt, transport: TelegramTransport) -> int:
    if not receipt.pending_replies:
        return 0

    owned, pending = _claim_replies(receipt.pk)
    replies_sent = 0
    followed: set[tuple[int, int]] = set()
    try:
        for index, reply in enumerate(pending, start=1):
            # 回调没有点击时间。首次入库满 15 秒时必已过期，不能让旧回复阻塞后续更新。
            if "ephemeral_callback_id" in reply and timezone.now() >= receipt.created_at + EPHEMERAL_WINDOW:
                _confirm_reply(owned, receipt, pending[index:], None)
                continue
            # 取得发送租约后再查价，发送前固定报价和时间，超时重试保持相同内容。
            resolved = _resolve_quote(reply)
            if resolved is not reply:
                reply = resolved
                if not owned.update(
                    pending_replies=[reply, *pending[index:]], send_lease_until=timezone.now() + REPLY_LEASE_DURATION,
                ):
                    raise TelegramReplyInProgress("报价发送租约已失效")
            reading_part = "reading_part" in reply
            final_part = False
            if reading_part:
                ephemeral = reply.get("ephemeral_callback_id")
                rendered, final_part = refresh_reading_reply(
                    reply, receipt.bot_id, receipt.telegram_bot_id, transport, followed,
                )
                if rendered is None:
                    # 阅读回执只含同一篇文章的分段。失效时只提示一次，丢弃其余失效段落。
                    final_part = True
                    reply = {
                        "chat_id": reply["chat_id"], "text": "文章或阅读权限已变更，请重新查看。",
                        "reply_markup": None,
                    }
                else:
                    reply = rendered
                if ephemeral is not None:
                    reply["ephemeral_callback_id"] = ephemeral
            elif "inline_query_id" not in reply and "ephemeral_callback_id" not in reply:
                reply = refresh_recharge_reply(reply, receipt.bot_id, receipt.telegram_bot_id)
                reply = refresh_reminder_reply(reply, receipt.bot_id, receipt.telegram_bot_id)
            rejected_status = None
            try:
                result = _send_reply(transport, reply)
                if "unlock_preview" in reply:
                    remember_preview(receipt.bot_id, receipt.telegram_bot_id, reply, result)
            except TelegramReplyRejected as exc:
                rejected_status = exc.status_code
                # 私聊已被拒绝时，不继续发送同一篇文章的剩余分段。
                final_part = reading_part
            else:
                replies_sent += 1
            # Telegram 接收消息与本次写入之间若中断，只重发已保存的回复，业务操作由更新回执去重。
            _confirm_reply(
                owned, receipt, [] if final_part else pending[index:], reply if rejected_status is None else None,
            )
            if rejected_status is not None:
                logger.error(
                    "bot.reply_rejected bot_id=%d http_status=%d Telegram 拒绝了这条回复。",
                    receipt.bot_id, rejected_status,
                )
            if final_part:
                break
    finally:
        retry_sqlite_write(owned.update)(send_lease_id=None, send_lease_until=None)
    return replies_sent


@module_snapshot()
def handle_update(
    update: dict[str, Any],
    transport: TelegramTransport,
    bot: TelegramBot | None = None,
) -> UpdateResult:
    """记录消息或按钮的处理结果，并续发尚未确认的回复。"""
    if not module_enabled("telegram"):
        return UpdateResult()
    reading_callback = parse_reading_callback(update) or parse_point_callback(update)
    reading_event = reading_callback is not None or "inline_query" in update or "chosen_inline_result" in update
    if (reading_event or "channel_post" in update) and not module_enabled("reading"):
        return UpdateResult()
    if "business_connection" in update or "business_message" in update:
        update_id = update.get("update_id")
        if not is_valid_update_id(update_id):
            raise ValueError("无效的 Telegram 更新编号")
        bot = bot or TelegramBot.load_default()
        telegram_bot_id = _public_bot_id(transport)
        with transaction.atomic():
            _, created = _get_update_receipt(bot, telegram_bot_id, update_id)
            if created:
                process_business_update(bot, telegram_bot_id, update)
        return UpdateResult()

    if reading_event:
        update_id = update.get("update_id")
        if not is_valid_update_id(update_id):
            raise ValueError("无效的 Telegram 更新编号")
        if "inline_query" in update:
            query = update["inline_query"]
            if not isinstance(query, dict) or not isinstance(query.get("id"), str) or not query["id"]:
                return UpdateResult()
        bot = bot or TelegramBot.load_default()
        receipt, user_id = _record_reading_update(
            update, reading_callback, bot, _public_bot_id(transport), update_id, transport,
        )
        if reading_callback is not None:
            # 临时回复只有 15 秒投递窗口。先发送，再关闭按钮加载提示。
            ephemeral = receipt.pending_replies and "ephemeral_callback_id" in receipt.pending_replies[0]
            sent = 0
            try:
                if ephemeral:
                    sent = _send_pending_replies(receipt, transport)
                    return UpdateResult(user_id=user_id, replies_sent=sent)
            finally:
                try:
                    notice = "如未显示临时消息，请回到原帖重新点击。" if ephemeral and not sent else ""
                    transport.answer_callback_query(reading_callback.callback_id, text=notice)
                except (OSError, RuntimeError, ValueError) as exc:
                    logger.debug("bot.callback_answer_failed bot_id=%d error_type=%s", bot.pk, type(exc).__name__)
        return UpdateResult(user_id=user_id, replies_sent=_send_pending_replies(receipt, transport))

    if "channel_post" in update:
        update_id = update.get("update_id")
        if not is_valid_update_id(update_id):
            raise ValueError("无效的 Telegram 更新编号")
        bot = bot or TelegramBot.load_default()
        chat = None
        with transaction.atomic():
            receipt, created = _get_update_receipt(bot, _public_bot_id(transport), update_id)
            if created:
                message = update.get("channel_post")
                chat = message.get("chat") if isinstance(message, dict) else None
                if isinstance(chat, dict):
                    _persist_group(chat, bot)
        return UpdateResult(group_id=chat.get("id") if isinstance(chat, dict) else None)

    callback = (
        parse_button_callback(update) or parse_support_callback(update)
        or parse_notice_callback(update) or parse_reminder_callback(update)
    )
    if callback is not None:
        update_id = update.get("update_id")
        if not is_valid_update_id(update_id):
            raise ValueError("Invalid Telegram update identifier")
        bot = bot or TelegramBot.load_default()
        record_button = _record_button_callback
        if isinstance(callback, ButtonCallback) and callback.module in READING_BUTTONS:
            record_button = retry_sqlite_write(record_button)
        receipt = record_button(callback, bot, _public_bot_id(transport), update_id)
        try:
            transport.answer_callback_query(callback.callback_id)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.debug("bot.callback_answer_failed bot_id=%d error_type=%s", bot.pk, type(exc).__name__)
        user_id = callback.admin_chat_id if isinstance(callback, SupportCallback) else callback.sender["id"]
        return UpdateResult(
            user_id=user_id,
            replies_sent=_send_pending_replies(receipt, transport),
        )

    message = _parse_message(update)
    if message is None:
        return UpdateResult()

    bot = bot or TelegramBot.load_default()
    reading_entry = message.command in READING_COMMANDS
    if (
        message.command is None and message.private_user_id is not None and message.text
        and len(message.text) <= 64 and not is_id_share(message.message) and module_enabled("reading")
    ):
        # 预查只决定加锁策略和旧关键词优先级。执行时再次按当前布局、上级和启停状态匹配。
        matching = bot.buttons.filter(
            placement=TelegramBotButton.Placement.KEYBOARD, text=message.message["text"],
        )
        if message.text == "签到" and not matching.exists():
            message = replace(message, command="/checkin")
            reading_entry = True
        else:
            reading_entry = matching.filter(enabled=True, module__in=READING_BUTTONS).exists()
    username = bot.username.strip().removeprefix("@").lower()
    if message.command_target and username and message.command_target != username:
        # 保留公开的用户和群组发言记录，跳过本机器人的命令、欢迎及草稿处理。
        message = replace(message, command=None, for_other_bot=True)
    update_id = update.get("update_id")
    if update_id is None:
        # 本地调用方无需完整的更新封装，也能单独执行消息处理。
        with transaction.atomic():
            result, welcome_users, _ = _capture_message(message, bot, _public_bot_id(transport))
            replies = _plan_replies(message, bot, welcome_users)
        for reply in replies:
            reply = _resolve_quote(reply)
            telegram_bot_id = _public_bot_id(transport)
            reply = refresh_recharge_reply(reply, bot.pk, telegram_bot_id)
            _send_reply(transport, reply)
            confirm_sent_keyboard(bot.pk, telegram_bot_id, reply)
        return replace(result, replies_sent=len(replies))
    if not is_valid_update_id(update_id):
        raise ValueError("Invalid Telegram update identifier")

    record = retry_sqlite_write(_record_update) if reading_entry else _record_update
    receipt, result = record(message, bot, _public_bot_id(transport), update_id, reading_entry=reading_entry)
    return replace(result, replies_sent=_send_pending_replies(receipt, transport))


def _public_bot_id(transport: TelegramTransport) -> int:
    bot_id = getattr(transport, "telegram_bot_id", 0)
    return bot_id if is_valid_update_id(bot_id) else 0
