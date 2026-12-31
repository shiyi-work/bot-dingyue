"""用假 Telegram 传输核对分享者、点击者和付费读者的实际私聊回执。"""

from datetime import timedelta
from itertools import count
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase

from botcore.commerce.services import ShopOwner, credit_balance, place_order
from botcore.models import (
    ShopProduct,
    TelegramBotGroup,
    TelegramGroup,
    TelegramReadingAccess,
    TelegramReadingArticle,
    TelegramReadingReward,
    TelegramReadingSettings,
)
from botcore.reading.services import grant_reading_access
from botcore.tests.test_reading import ReadingTransport
from botcore.tests.test_reading_points import PointsFixture, click


class ReadingShareAccessTests(PointsFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.ids = count(1)
        self.settings = TelegramReadingSettings.objects.create(bot=self.bot)
        self.article = self._article(self._channel(-1007101))

    def _channel(self, channel_id):
        channel = TelegramGroup.objects.create(telegram_id=channel_id, group_type="channel")
        TelegramBotGroup.objects.create(bot=self.bot, group=channel, group_type="channel")
        return channel

    def _article(self, channel, tier="share"):
        return TelegramReadingArticle.objects.create(
            bot=self.bot, channel=channel, tier=tier, title="标题", summary="公开摘要",
            body=f"受限正文-{uuid4()}",
        )

    def _share(self, article, card="first"):
        self.assertEqual(self.submit({"update_id": next(self.ids), "chosen_inline_result": {
            "result_id": f"article:{article.pk}:group", "inline_message_id": card, "from": {"id": 101},
        }}), [])

    def _click(self, article, *, reader=101, card=None, target="group-a"):
        number = next(self.ids)
        query = {
            "id": f"query-{number}", "from": {"id": reader}, "data": f"lr:{article.pk}",
            "chat_instance": target,
        }
        if card:
            query["inline_message_id"] = card
        else:
            query["message"] = {"message_id": 1, "chat": {"id": article.channel.telegram_id, "type": "channel"}}
        return {"update_id": number, "callback_query": query}

    def _view(self, article, *, allowed, reader=101, hints=(), **kwargs):
        update = self._click(article, reader=reader, **kwargs)
        [(recipient, text, markup)] = self.submit(update)
        self.assertEqual(recipient, reader)
        self.assertNotIn("受限正文", str(markup))
        if allowed:
            self.assertIn(article.body, text)
        else:
            self.assertNotIn("受限正文", text)
            self.assertIn(article.summary, text)
            if article.tier == "share":
                self.assertNotIn("/redeem", text)
            for hint in hints:
                self.assertIn(hint, text)
        return update

    def test_first_click_by_someone_else_unlocks_only_the_sharer_and_shared_article(self):
        second = self._article(self.article.channel)
        self._share(self.article)
        self._view(self.article, allowed=False, hints=("分享文章", "6 小时"))
        self._view(second, card="first", allowed=False)
        self._view(self.article, reader=202, card="first", allowed=False)
        self._view(self.article, reader=202, allowed=False)
        self._view(self.article, allowed=True)
        self._view(second, allowed=False)
        self._view(self._article(self.article.channel, tier="points"), allowed=False)
        self._view(self._article(self._channel(-1007102)), allowed=False)
        self.assertFalse(TelegramReadingAccess.objects.exists())
        self.bot.telegram_id = 7002
        self.bot.save(update_fields=["telegram_id"])
        self._view(self.article, allowed=False)

    def test_unconfirmed_or_paused_sharing_does_not_unlock_followers(self):
        with patch.object(ReadingTransport, "is_channel_member", return_value=True, create=True):
            self._view(self.article, card="unknown", allowed=False)
            self._share(self.article)
            self.settings.rewards_enabled = False
            self.settings.save(update_fields=["rewards_enabled"])
            [(_, text, _)] = self.submit(self._click(self.article, card="first"))
            self.assertIn("分享奖励已暂停", text)
            self.assertNotIn("分享文章", text)
            self.assertNotIn(self.article.body, text)
            self.clock.return_value += timedelta(hours=self.settings.card_valid_hours)
            self._view(self.article, card="first", allowed=False, hints=("分享奖励已暂停",))
        self.assertFalse(TelegramReadingReward.objects.exists())
        self.assertFalse(TelegramReadingAccess.objects.exists())

    def test_shorter_cap_limits_the_preview_and_first_grant(self):
        self.settings.cumulative_access_limit_minutes = 30
        self.settings.save(update_fields=["cumulative_access_limit_minutes"])
        self._view(self.article, allowed=False, hints=("30 分钟",))
        self._share(self.article)
        self._view(self.article, card="first", allowed=True)
        self.assertEqual(TelegramReadingReward.objects.get().article_expires_at, self.now + timedelta(minutes=30))
        self.clock.return_value += timedelta(minutes=30)
        self._view(self.article, allowed=False)

    def test_points_and_manual_time_never_start_or_extend_the_six_hour_window(self):
        account = self.seed(100)
        token = self.preview(next(self.ids))
        self.submit(click(next(self.ids), token))
        points = self._article(self.article.channel, tier="points")
        self._view(points, allowed=True)
        self._view(self.article, allowed=False)

        def grant():
            grant_reading_access(
                bot=self.bot, telegram_bot_id=self.bot.telegram_id, user=account.user,
                article=points, duration=timedelta(days=1),
            )

        grant()
        self._view(self.article, allowed=False)
        self._share(self.article)
        self._view(self.article, card="first", allowed=True)
        expiry = self.now + timedelta(hours=6)
        grant()
        self.assertEqual(TelegramReadingReward.objects.get().article_expires_at, expiry)
        self.clock.return_value = expiry - timedelta(seconds=1)
        self._view(self.article, allowed=True)
        self.clock.return_value = expiry
        self._view(self.article, allowed=False)
        self._view(points, allowed=True)

    def test_two_articles_and_legacy_points_have_independent_quotas_in_one_group(self):
        points = self._article(self.article.channel, tier="points")
        second = self._article(self.article.channel)
        self._share(points, card="points")
        self._view(points, card="points", allowed=True)
        legacy = TelegramReadingAccess.objects.get()
        self.assertIsNone(TelegramReadingReward.objects.get().article_expires_at)

        for article, card in ((self.article, "first"), (second, "second")):
            self._view(article, allowed=False)
            self._share(article, card=card)
            self._view(article, card=card, allowed=True)
            reward = TelegramReadingReward.objects.get(card__inline_message_id=card)
            self.assertEqual(reward.scope_article_id, article.pk)
            self.assertEqual(reward.article_expires_at, self.now + timedelta(hours=6))
        self.assertEqual(TelegramReadingReward.objects.count(), 3)
        self.assertEqual(TelegramReadingAccess.objects.get().expires_at, legacy.expires_at)

    def test_replay_does_not_extend_access_and_each_new_target_starts_at_first_click(self):
        self._share(self.article)
        update = self._view(self.article, card="first", allowed=True)
        self.clock.return_value += timedelta(minutes=30)
        self.assertEqual(self.submit(update), [])
        self._view(self.article, card="first", allowed=True)
        self._share(self.article, card="duplicate")
        self._view(self.article, card="duplicate", allowed=True)
        self.assertEqual(TelegramReadingReward.objects.get().article_expires_at, self.now + timedelta(hours=6))

        self._share(self.article, card="second")
        self.clock.return_value += timedelta(minutes=30)
        self._view(self.article, card="second", target="group-b", allowed=True)
        self.assertCountEqual(
            TelegramReadingReward.objects.values_list("article_expires_at", flat=True),
            [self.now + timedelta(hours=6), self.now + timedelta(hours=7)],
        )
        self.clock.return_value = self.now + timedelta(hours=6)
        self._view(self.article, allowed=True)
        self.clock.return_value += timedelta(hours=1)
        self._view(self.article, allowed=False)

    def test_shorter_configured_duration_applies_even_with_a_higher_cap(self):
        self.settings.reward_minutes = 45
        self.settings.cumulative_access_limit_minutes = 60
        self.settings.save()
        self._view(self.article, allowed=False, hints=("45 分钟",))
        self._share(self.article)
        self._view(self.article, card="first", allowed=True)
        self.assertEqual(TelegramReadingReward.objects.get().article_expires_at, self.now + timedelta(minutes=45))

    def test_retry_rechecks_share_expiry_before_sending_and_never_regrants(self):
        self._share(self.article)
        update = self._click(self.article, card="first")
        with patch.object(ReadingTransport, "send_message", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.submit(update)
        receipt = self.bot.update_receipts.get(update_id=update["update_id"])
        self.assertIn("reading_part", receipt.pending_replies[0])
        self.assertNotIn(self.article.body, str(receipt.pending_replies))
        self.clock.return_value += timedelta(hours=6)
        [(recipient, text, _)] = self.submit(update)
        self.assertEqual(recipient, 101)
        self.assertNotIn(self.article.body, text)
        self.assertEqual(TelegramReadingReward.objects.count(), 1)
        self._view(self.article, card="first", allowed=False)

    def test_active_bound_purchase_reads_without_sharing_until_expiry(self):
        self._view(self.article, allowed=False)
        product = ShopProduct.objects.create(
            bot=self.bot, name="阅读订阅", currency="USDT", price_sun=100, subscription_days=30,
        )
        owner = ShopOwner(self.bot.pk, self.bot.telegram_id, 101)
        credit_balance(owner, currency=product.currency, amount_sun=product.price_sun, reference=str(uuid4()))
        order = place_order(
            owner, product_id=product.pk, quantity=1, expected_product_name=product.name,
            expected_currency=product.currency, expected_price_sun=product.price_sun,
            expected_subscription_days=product.subscription_days, request_id=uuid4(),
        )
        self._view(self.article, allowed=False)
        self.settings.paid_product = product
        self.settings.save(update_fields=["paid_product"])
        self._view(self.article, allowed=True)
        self._view(self._article(self._channel(-1007102)), allowed=True)
        self._view(self.article, reader=202, allowed=False, hints=("付费订阅",))
        self.assertFalse(TelegramReadingAccess.objects.exists())
        self.assertFalse(TelegramReadingReward.objects.exists())
        self.clock.return_value = order.subscription_expires_at
        self._view(self.article, allowed=False)
