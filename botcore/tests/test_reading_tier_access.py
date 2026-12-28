"""通过真实更新入口校验阅读分层，仅用合成商城余额与假 Telegram 传输。"""

from datetime import UTC, datetime, timedelta
from itertools import count
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase

from botcore.bot.updates import handle_update
from botcore.commerce.models import ShopOrder, ShopProduct, ShopSubscription
from botcore.commerce.quotes import ShopQuote
from botcore.commerce.services import ShopOwner, credit_balance, place_order
from botcore.models import (
    ModuleSwitch,
    ReadingPointAccount,
    TelegramBot,
    TelegramBotButton,
    TelegramBotGroup,
    TelegramGroup,
    TelegramReadingAccess,
    TelegramReadingArticle,
    TelegramReadingSettings,
    TelegramUser,
)
from botcore.tests.test_reading import ReadingTransport
from botcore.tests.test_reading_points import click, command


class ReadingTierAccessTests(TransactionTestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 1, 8, tzinfo=UTC)
        self.clock = self.enterContext(patch("django.utils.timezone.now", return_value=self.now))
        ModuleSwitch.objects.create(key="reading", enabled=True)
        self.bot = TelegramBot.objects.create(name="分层阅读", telegram_id=7001, enabled=True)
        self.user = TelegramUser.objects.create(telegram_id=101)
        self.transport = ReadingTransport()
        self.transport.is_channel_member = Mock(return_value=False)
        self.ids = count(1)
        self.first = self._channel(-1007101)
        self.second = self._channel(-1007102)
        self.product = ShopProduct.objects.create(
            bot=self.bot, name="阅读订阅", currency="USDT", price_sun=100, subscription_days=30,
        )
        self.settings = TelegramReadingSettings.objects.create(bot=self.bot, paid_product=self.product)

    def _channel(self, telegram_id):
        channel = TelegramGroup.objects.create(telegram_id=telegram_id, group_type="channel")
        TelegramBotGroup.objects.create(bot=self.bot, group=channel, group_type="channel")
        return {
            tier: TelegramReadingArticle.objects.create(
                bot=self.bot, channel=channel, title="标题", summary="公开摘要",
                body=f"受限内容-{telegram_id}-{tier}", tier=tier,
            )
            for tier in ("free", "points", "paid")
        }

    def _click(self, article, *, user=101, card=None):
        update_id = next(self.ids)
        query = {
            "id": f"query-{update_id}", "from": {"id": user},
            "chat_instance": "shared-group", "data": f"lr:{article.pk}",
        }
        if card is None:
            query["message"] = {"message_id": 1, "chat": {"id": article.channel.telegram_id, "type": "channel"}}
        else:
            query["inline_message_id"] = card
        return {"update_id": update_id, "callback_query": query}

    def _view(self, article, *, allowed, user=101, update=None):
        self.transport.messages.clear()
        handle_update(update or self._click(article, user=user), self.transport, self.bot)
        self.assertTrue(self.transport.messages)
        self.assertEqual({chat_id for chat_id, _, _ in self.transport.messages}, {user})
        self.assertEqual(article.body in str(self.transport.messages), allowed)

    def _purchase(self, product):
        owner = ShopOwner(self.bot.pk, self.bot.telegram_id, self.user.telegram_id)
        credit_balance(owner, currency=product.currency, amount_sun=product.price_sun, reference=str(uuid4()))
        return place_order(
            owner, product_id=product.pk, quantity=1, expected_product_name=product.name,
            expected_currency=product.currency, expected_price_sun=product.price_sun,
            expected_subscription_days=product.subscription_days, request_id=uuid4(),
        )

    def test_free_membership_is_live_per_channel_and_outside_the_database_transaction(self):
        def membership(channel_id, user_id):
            self.assertFalse(connection.in_atomic_block)
            return channel_id == self.first["free"].channel.telegram_id and user_id == self.user.telegram_id

        self.transport.is_channel_member.side_effect = membership
        self._view(self.first["free"], allowed=True)
        self._view(self.second["free"], allowed=False)
        self._view(self.first["free"], allowed=False, user=202)
        self._view(self.first["points"], allowed=False)
        self._view(self.first["paid"], allowed=False)
        self.transport.is_channel_member.side_effect = TimeoutError("synthetic-private-error")
        self._view(self.first["free"], allowed=False)
        self.assertNotIn("synthetic-private-error", str(self.transport.messages))

    def test_retry_rechecks_membership_after_unfollowing(self):
        article = self.first["free"]
        update = self._click(article)
        self.transport.is_channel_member.return_value = True
        with patch.object(self.transport, "send_message", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            handle_update(update, self.transport, self.bot)
        receipt = self.bot.update_receipts.get(update_id=update["update_id"])
        self.assertTrue(receipt.pending_replies)
        self.assertNotIn(article.body, str(receipt.pending_replies))
        self.transport.is_channel_member.return_value = False
        self._view(article, update=update, allowed=False)
        self.assertGreaterEqual(self.transport.is_channel_member.call_count, 2)

    def test_points_cover_all_channels_but_not_other_tiers_users_or_bot_identities(self):
        ReadingPointAccount.objects.create(
            bot=self.bot, telegram_bot_id=7001, user=self.user, expires_at=self.now + timedelta(days=10),
        )
        for channel in (self.first, self.second):
            self._view(channel["points"], allowed=True)
            self._view(channel["paid"], allowed=False)
            self._view(channel["free"], allowed=False)
        self._view(self.first["points"], allowed=False, user=202)
        self.clock.return_value += timedelta(days=10)
        self._view(self.first["points"], allowed=False)
        self.clock.return_value = self.now
        self._rotate_identity()
        self._view(self.first["points"], allowed=False)

    def _rotate_identity(self):
        self.bot.telegram_id = self.transport.telegram_bot_id = 7002
        self.bot.save(update_fields=["telegram_id"])

    def test_existing_manual_and_share_grants_stay_within_the_source_points_tier(self):
        access = TelegramReadingAccess.objects.create(
            bot=self.bot, channel=self.first["points"].channel, user=self.user,
            source="admin", expires_at=self.now + timedelta(hours=1),
        )
        for source in ("admin", "share_reward"):
            with self.subTest(source=source):
                access.source = source
                access.save(update_fields=["source"])
                self._view(self.first["points"], allowed=True)
                self._view(self.second["points"], allowed=False)
                self._view(self.first["free"], allowed=False)
                self._view(self.first["paid"], allowed=False)
        self._rotate_identity()
        self._view(self.first["points"], allowed=False)

    def _choose(self, label):
        markup = self.transport.messages[-1][2]
        [data] = [
            button["callback_data"] for row in markup["inline_keyboard"] for button in row if button["text"] == label
        ]
        return click(next(self.ids), data)

    def _quote_reading(self):
        TelegramBotButton.objects.create(bot=self.bot, text="商城", module=TelegramBotButton.Module.SHOP)
        owner = ShopOwner(self.bot.pk, self.bot.telegram_id, self.user.telegram_id)
        credit_balance(owner, currency="USDT", amount_sun=self.product.price_sun, reference=str(uuid4()))
        handle_update(command(next(self.ids), "/subscribe"), self.transport, self.bot)
        pick = self._choose("查看付费套餐")
        handle_update(pick, self.transport, self.bot)
        plan = self._choose("1 份")
        handle_update(plan, self.transport, self.bot)
        self.assertIn("付费文章", self.transport.messages[-1][1])
        self.assertFalse(ShopOrder.objects.exists())
        return pick, plan, self._choose("确认下单")

    def test_subscription_menu_opens_existing_shop_and_pays_only_on_confirmation(self):
        _, _, commit = self._quote_reading()
        for _ in range(2):
            handle_update(commit, self.transport, self.bot)
        self.assertEqual(ShopOrder.objects.count(), 1)
        self._view(self.second["paid"], allowed=True)
        self._view(self.first["points"], allowed=False)

    def test_bound_subscription_code_is_visible_from_keyboard_and_redeemed_once(self):
        self.client.force_login(get_user_model().objects.create_superuser("reading-admin"))
        self.product.cdk_enabled = True
        self.product.save(update_fields=["cdk_enabled"])
        request_id = str(uuid4())
        generated = self.client.post("/api/commerce/cdks/generate-product/", {
            "bot": self.bot.pk, "telegram_bot_id": str(self.bot.telegram_id), "product": self.product.pk,
            "count": 1, "request_id": request_id,
        }, content_type="application/json")
        self.assertEqual(generated.status_code, 201)
        [code] = generated.json()["codes"]
        self.bot.buttons.create(text="我的订阅", module="subscribe", placement="keyboard")
        handle_update(command(next(self.ids), "/start"), self.transport, self.bot)
        for _ in range(2):
            handle_update(command(next(self.ids), f"/cdk {code}"), self.transport, self.bot)
        self.assertEqual(ShopOrder.objects.get().payment_channel, ShopOrder.PaymentChannel.CDK)
        self.assertEqual(ShopSubscription.objects.get().expires_at, self.now + timedelta(days=30))
        handle_update(command(next(self.ids), "我的订阅"), self.transport, self.bot)
        self.assertIn("付费订阅 · 至", self.transport.messages[-1][1])
        self._view(self.first["paid"], allowed=True)
        self._view(self.second["paid"], allowed=True)
        self._view(self.first["points"], allowed=False)
        self._view(self.second["paid"], user=202, allowed=False)
        records = self.client.get("/api/commerce/cdks/", {"bot": self.bot.pk, "request_id": request_id})
        self.assertNotIn(code, records.content.decode())
        [record] = records.json()["results"]
        self.assertEqual((record["kind"], record["status"]), ("product", "redeemed"))

    def test_reading_purchase_replays_original_receipt_after_lost_reply_and_unbinding(self):
        # 保留再买一份的余额和库存，不能靠缺钱或售罄阻止重复交易。
        self.product.stock = 2
        self.product.save(update_fields=["stock"])
        owner = ShopOwner(self.bot.pk, self.bot.telegram_id, self.user.telegram_id)
        credit_balance(owner, currency="USDT", amount_sun=self.product.price_sun, reference=str(uuid4()))
        _, _, commit = self._quote_reading()
        with patch.object(self.transport, "send_message", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            handle_update(commit, self.transport, self.bot)
        order = ShopOrder.objects.get()
        self.assertEqual(order.status, ShopOrder.Status.DELIVERED)
        self.settings.paid_product = None
        self.settings.save(update_fields=["paid_product"])
        # 再点原按钮是新的 Telegram 更新，不能依赖上次的更新回执。
        for _ in range(2):
            retry = click(next(self.ids), commit["callback_query"]["data"])
            handle_update(retry, self.transport, self.bot)
            text = self.transport.messages[-1][1]
            self.assertIn(order.public_id.hex, text)
            self.assertIn("未重复扣款", text)
            self.assertIn("套餐已变更", text)
        self.assertEqual(ShopOrder.objects.count(), 1)
        account = self.bot.shop_accounts.get()
        self.assertEqual(account.usdt_balance_sun, self.product.price_sun)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 1)
        self.assertEqual(account.ledger_entries.filter(kind="order").count(), 1)
        self.assertEqual(ShopSubscription.objects.get().expires_at, self.now + timedelta(days=30))
        self._view(self.first["paid"], allowed=False)

    def test_unbound_reading_receipt_requires_original_owner_bot_terms_and_valid_quote(self):
        _, _, commit = self._quote_reading()
        handle_update(commit, self.transport, self.bot)
        order = ShopOrder.objects.get()
        self.settings.paid_product = None
        self.settings.save(update_fields=["paid_product"])

        def reject(user=101):
            self.transport.messages.clear()
            retry = click(next(self.ids), commit["callback_query"]["data"], user=user)
            handle_update(retry, self.transport, self.bot)
            self.assertNotIn(order.public_id.hex, str(self.transport.messages))
            self.assertEqual(ShopOrder.objects.count(), 1)

        reject(user=202)
        ModuleSwitch.objects.filter(key="reading").update(enabled=False)
        reject()
        ModuleSwitch.objects.filter(key="reading").update(enabled=True)
        ShopQuote.objects.filter(pk=order.request_id).update(quantity=2)
        reject()
        ShopQuote.objects.filter(pk=order.request_id).update(quantity=1)
        self.clock.return_value += timedelta(minutes=10)
        reject()
        self.clock.return_value = self.now
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=7002)
        reject()  # 旧轮询仍持有原身份。
        self._rotate_identity()
        reject()

    def test_changing_paid_product_invalidates_old_menu_quantity_and_confirmation(self):
        pending = self._quote_reading()
        self.settings.paid_product = None
        self.settings.save(update_fields=["paid_product"])
        for update in pending:
            handle_update({**update, "update_id": next(self.ids)}, self.transport, self.bot)
            self.assertIn("套餐已变更", self.transport.messages[-1][1])
        self.assertFalse(ShopOrder.objects.exists())
        self.assertEqual(self.bot.shop_accounts.get().usdt_balance_sun, self.product.price_sun)

    def test_sharing_a_card_cannot_replace_membership_or_paid_subscription(self):
        for tier in ("free", "paid"):
            article = self.first[tier]
            handle_update({"update_id": next(self.ids), "chosen_inline_result": {
                "result_id": f"article:{article.pk}:group", "inline_message_id": tier,
                "from": {"id": self.user.telegram_id},
            }}, self.transport, self.bot)
            self._view(article, allowed=False, update=self._click(article, card=tier))

    def test_only_the_bound_paid_product_is_valid_and_renewal_does_not_interrupt_access(self):
        other = ShopProduct.objects.create(
            bot=self.bot, name="其他套餐", currency="USDT", price_sun=50, subscription_days=90,
        )
        self._purchase(other)
        self._view(self.first["paid"], allowed=False)
        order = self._purchase(self.product)
        self.assertEqual(order.status, ShopOrder.Status.DELIVERED)
        self.clock.return_value = self.now - timedelta(seconds=1)
        self._view(self.first["paid"], allowed=False)
        self.clock.return_value = self.now
        renewed = self._purchase(self.product)
        self.assertEqual(renewed.subscription_starts_at, order.subscription_expires_at)
        ShopProduct.objects.filter(pk=self.product.pk).update(enabled=False)
        for channel in (self.first, self.second):
            self._view(channel["paid"], allowed=True)
            self._view(channel["points"], allowed=False)
            self._view(channel["free"], allowed=False)
        self._view(self.first["paid"], allowed=False, user=202)
        self.clock.return_value = renewed.subscription_expires_at
        self._view(self.first["paid"], allowed=False)
        self.clock.return_value = self.now
        self._rotate_identity()
        self._view(self.first["paid"], allowed=False)

    def test_pending_full_text_rechecks_product_binding_before_delivery(self):
        self._purchase(self.product)
        article = self.first["paid"]
        update = self._click(article)
        with patch.object(self.transport, "send_message", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            handle_update(update, self.transport, self.bot)
        self.settings.paid_product = None
        self.settings.save(update_fields=["paid_product"])
        self._view(article, allowed=False, update=update)

    def test_unfulfilled_order_cannot_be_used_as_paid_evidence(self):
        ordinary = ShopProduct.objects.create(bot=self.bot, name="普通商品", currency="USDT", price_sun=20)
        order = self._purchase(ordinary)
        self.assertEqual(order.status, ShopOrder.Status.PAID)
        # 模拟旧数据误将普通待交付订单指为订阅依据。
        ShopSubscription.objects.create(
            account=order.account, product=self.product, latest_order=order,
            starts_at=self.now, expires_at=self.now + timedelta(days=30),
        )
        self._view(self.first["paid"], allowed=False)
