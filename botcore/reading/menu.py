"""本人私聊的签到、兑换和阅读订阅入口。"""

from dataclasses import dataclass
from datetime import datetime

from django.utils import timezone

from botcore.bot.commerce_menu import subscription_product_key
from botcore.bot.commerce_navigation import MISSING_IDENTITY, menu_reply, product_label
from botcore.bot.transport import is_valid_update_id
from botcore.commerce.services import format_sun
from botcore.middleware.base import MessageContext
from botcore.models import TelegramBot, TelegramUser
from botcore.reading import READING_COMMANDS, points
from botcore.reading.entitlements import paid_product, paid_subscription


@dataclass(frozen=True)
class PointCallback:
    callback_id: str
    sender: dict
    action: str
    token: str = ""

    @property
    def sender_id(self) -> int:
        return self.sender["id"]


def parse_point_callback(update: dict) -> PointCallback | None:
    query = update.get("callback_query")
    if not isinstance(query, dict):
        return None
    data, callback_id = query.get("data"), query.get("id")
    if (
        not isinstance(data, str) or not data.startswith("rp:") or len(data.encode()) > 64
        or not isinstance(callback_id, str) or not callback_id
    ):
        return None
    sender, message = query.get("from"), query.get("message")
    if not isinstance(sender, dict) or sender.get("is_bot") or not isinstance(message, dict):
        return None
    chat = message.get("chat")
    if (
        not isinstance(chat, dict) or chat.get("type") != "private"
        or not is_valid_update_id(sender.get("id")) or not is_valid_update_id(chat.get("id"))
        or chat["id"] != sender["id"]
    ):
        return None
    action, separator, token = data[3:].partition(":")
    if (not separator and f"/{action}" in READING_COMMANDS) or (action == "use" and token):
        return PointCallback(callback_id, sender, action, token)
    return None


def _date(value: datetime) -> str:
    return timezone.localtime(value, points.BEIJING).strftime("%Y-%m-%d %H:%M")


def _key(text: str, action: str) -> dict:
    return {"text": text, "callback_data": f"rp:{action}"}


def reading_menu(bot: TelegramBot, telegram_bot_id: int, user: TelegramUser, action: str, token: str = "") -> dict:
    """只由持有更新回执事务的入口调用，发送消息在事务提交后进行。"""
    chat_id = user.telegram_id
    if (
        not telegram_bot_id or user.is_bot or not user.is_active
        or not TelegramBot.objects.filter(pk=bot.pk, enabled=True, telegram_id=telegram_bot_id).exists()
    ):
        return menu_reply(chat_id, MISSING_IDENTITY)
    account = points.account_for(bot, telegram_bot_id, user)
    now = timezone.now()
    cost, days = points.REDEEM_COST, points.REDEEM_DAYS
    # 日常入口按按钮设置下发。这里仅保留本次确认和查看付费套餐等上下文操作。
    rows = []
    lines = []
    if action == "checkin":
        account, earned, created = points.check_in(account)
        lines.append(f"签到成功，获得 {earned} 积分。" if created else f"本次已签到，已领取 {earned} 积分。")
    elif action == "use":
        account, completed = points.redeem(account, token)
        lines.append(
            f"兑换成功，扣除 {cost} 积分，积分订阅增加 {days} 天。" if completed
            else "确认已过期或余额已变化，本次未扣分。请重新查看积分。"
        )
    elif action == "redeem":
        if account.points < cost:
            lines.append(f"积分不足，还差 {cost - account.points} 积分。")
        else:
            end = points.extended_expiry(account, now)
            return menu_reply(chat_id, (
                f"确认用 {cost} 积分兑换 {days} 天积分订阅？\n"
                f"余额 {account.points} → {account.points - cost} 积分\n"
                f"预计到期（北京时间）{_date(end)}\n"
                "适用于本机器人全部频道的积分文章。确认在 10 分钟内有效。"
            ), [[_key("确认兑换", f"use:{points.confirmation(account, now)}"), _key("返回", "points")]])
    if action == "subscribe":
        lines.extend(["阅读订阅", "免费订阅 · 关注文章的来源频道即可阅读"])
        paid = paid_subscription(bot, telegram_bot_id, user, now)
        lines.append(f"付费订阅 · 至 {_date(paid.expires_at)}" if paid else "付费订阅 · 未开通")
        product = paid_product(bot)
        if product and (button := subscription_product_key(product)):
            lines.append(
                f"{product_label(product.name)} · {format_sun(product.price_sun)} {product.currency}"
                f" / {product.subscription_days} 天"
            )
            rows.append([button])
        else:
            lines.append("当前没有可购买的阅读套餐。")
        lines.append("分享或付费 · 分享指定文章并通过核验，只解锁该篇。有效付费订阅者可直接看。")
        lines.append("积分和付费订阅各自适用于本机器人全部频道的对应文章。其他类型的分享奖励仍适用于原频道的积分文章。")
    expires = account.expires_at
    lines.extend([
        f"积分订阅 · 至 {_date(expires)}" if expires and expires > now else "积分订阅 · 未开通",
        f"当前积分 {account.points} · {cost} 积分兑换 {days} 天",
        "每天签到随机获得 1–5 积分，北京时间 04:00 重置。",
    ])
    return menu_reply(chat_id, "\n".join(lines), rows)


def point_command(context: MessageContext) -> None:
    message = context.message
    if message.private_user_id is None:
        context.replies.append(menu_reply(message.chat_id, "请在机器人私聊中发送 /subscribe 查看阅读订阅。"))
    elif not context.receipt_id or context.user is None:
        context.replies.append(menu_reply(message.chat_id, "暂时无法处理此请求，请重新发送命令。"))
    else:
        context.replies.append(reading_menu(
            context.bot, context.telegram_bot_id, context.user, message.command.removeprefix("/"),
        ))
