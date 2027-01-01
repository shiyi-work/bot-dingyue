"""用假 Telegram 传输核对分享者、点击者和付费读者的实际投递目标。"""

from datetime import timedelta
from itertools import count
from unittest.mock import patch
from uuid import uuid4

from django.db import IntegrityError, transaction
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
    TelegramReadingShareCard,
    TelegramUser,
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
        self.assertEqual(recipient, update["callback_query"]["id"] if article.tier == "share" else reader)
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

    def test_sending_immediately_unlocks_only_the_sharer_and_shared_article(self):
        second = self._article(self.article.channel)
        self._view(self.article, allowed=False, hints=("选择群组或频道", "6 小时"))
        self._share(self.article)
        reward = TelegramReadingReward.objects.get()
        self.assertEqual(reward.sharer.telegram_id, 101)
        self.assertEqual(reward.card.rewarded_at, self.now)
        self.assertEqual(reward.article_expires_at, self.now + timedelta(hours=6))
        self.assertIsNone(reward.clicker_id)
        self.assertIsNone(reward.target_chat_instance)
        self.assertIsNone(reward.card.clicked_at)
        self.assertIsNone(reward.card.clicker_id)
        self._view(self.article, allowed=True)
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
            self.settings.rewards_enabled = False
            self.settings.save(update_fields=["rewards_enabled"])
            self._share(self.article)
            [(_, text, _)] = self.submit(self._click(self.article, card="first"))
            self.assertIn("分享奖励已暂停", text)
            self.assertNotIn("选择群组或频道", text)
            self.assertNotIn(self.article.body, text)
            self.settings.rewards_enabled = True
            self.settings.save(update_fields=["rewards_enabled"])
            self._share(self.article)
            self._view(self.article, card="first", allowed=False)
        self.assertFalse(TelegramReadingReward.objects.exists())
        self.assertFalse(TelegramReadingAccess.objects.exists())

    def test_historical_unclaimed_card_does_not_grant_access_on_click_or_replay(self):
        TelegramReadingShareCard.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, sharer=TelegramUser.objects.create(telegram_id=101),
            article=self.article, result_id=f"article:{self.article.pk}:group", inline_message_id="first",
            target_chat_type="group", selected_at=self.now, expires_at=self.now + timedelta(days=2),
        )
        self._share(self.article)
        self._view(self.article, card="first", allowed=False)
        self.assertFalse(TelegramReadingReward.objects.exists())

    def test_live_legacy_reward_survives_and_api_distinguishes_clicks_from_new_sends(self):
        sharer = TelegramUser.objects.create(telegram_id=101)
        other = TelegramUser.objects.create(telegram_id=202)
        card = TelegramReadingShareCard.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, sharer=sharer, article=self.article,
            result_id=f"article:{self.article.pk}:group", inline_message_id="historical",
            target_chat_type="group", selected_at=self.now, rewarded_at=self.now,
            clicked_at=self.now, clicker=other, target_chat_instance="old-group",
        )
        legacy = TelegramReadingReward.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, channel=self.article.channel,
            sharer=sharer, clicker=other, card=card, target_chat_instance="old-group",
            scope_article_id=self.article.pk, reward_date=self.now.date(), minutes=30,
            article_expires_at=self.now + timedelta(minutes=30),
        )
        self._view(self.article, allowed=True)
        self._view(self.article, reader=202, allowed=False)
        self._share(self.article)
        self.assertEqual(TelegramReadingReward.objects.get().pk, legacy.pk)
        self.clock.return_value = legacy.article_expires_at
        self._view(self.article, allowed=False)
        self._share(self.article, card="fresh")
        self._view(self.article, allowed=True)
        response = self.client.get("/api/reading/rewards/", {"bot": self.bot.pk})
        self.assertEqual(response.status_code, 200)
        rows = response.json()["results"]
        self.assertCountEqual(
            [(row["clicker_present"], row["target_chat_instance"]) for row in rows],
            [(True, "old-group"), (False, "")],
        )
        for row in rows:
            self.assertNotIn("clicker", row)
            self.assertNotIn("clicker_id", row)

    def test_direct_share_cards_never_grant_channel_time_after_tier_change(self):
        self._share(self.article)
        original = TelegramReadingReward.objects.get()
        self._share(self.article, card="repeat")
        self.settings.rewards_enabled = False
        self.settings.save(update_fields=["rewards_enabled"])
        self._share(self.article, card="paused")
        self.settings.rewards_enabled = True
        self.settings.save(update_fields=["rewards_enabled"])
        self.article.tier = "points"
        self.article.save(update_fields=["tier"])
        self.clock.return_value += timedelta(minutes=1)
        for card in ("first", "repeat", "paused"):
            self._view(self.article, card=card, allowed=False)
        current = TelegramReadingReward.objects.get()
        self.assertEqual((current.pk, current.scope_article_id), (original.pk, self.article.pk))
        self.assertEqual(current.card.rewarded_at, self.now)
        self.assertFalse(TelegramReadingAccess.objects.exists())

    def test_zero_duration_and_zero_cap_are_rejected_before_sharing(self):
        for field in ("reward_minutes", "cumulative_access_limit_minutes"):
            with self.subTest(field=field):
                response = self.client.patch(
                    "/api/reading/settings/", {"bot": self.bot.pk, field: 0}, content_type="application/json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.json())
                with self.assertRaises(IntegrityError), transaction.atomic():
                    TelegramReadingSettings.objects.filter(bot=self.bot).update(**{field: 0})
        self._share(self.article)
        self.assertEqual(TelegramReadingReward.objects.get().article_expires_at, self.now + timedelta(hours=6))

    def test_failed_reward_rolls_back_receipt_and_card_then_retries_once(self):
        update = {"update_id": next(self.ids), "chosen_inline_result": {
            "result_id": f"article:{self.article.pk}:channel", "inline_message_id": "first", "from": {"id": 101},
        }}
        with patch.object(TelegramReadingReward, "save", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.submit(update)
        self.assertFalse(self.bot.update_receipts.exists())
        self.assertFalse(TelegramReadingShareCard.objects.exists())
        self.assertFalse(TelegramReadingReward.objects.exists())
        self.submit(update)
        self.submit(update)
        self.assertEqual(TelegramReadingReward.objects.get().card.target_chat_type, "channel")

    def test_incomplete_chosen_or_ineligible_destination_does_not_grant(self):
        valid = {
            "result_id": f"article:{self.article.pk}:supergroup", "inline_message_id": "card", "from": {"id": 101},
        }
        for changes in (
            {"result_id": f"article:{self.article.pk}:private"}, {"inline_message_id": None},
            {"inline_message_id": ""}, {"from": {"id": 101, "is_bot": True}}, {"from": {"id": True}},
        ):
            self.submit({"update_id": next(self.ids), "chosen_inline_result": valid | changes})
        self.assertFalse(TelegramReadingShareCard.objects.exists())
        self.assertFalse(TelegramReadingReward.objects.exists())
        self.submit({"update_id": next(self.ids), "chosen_inline_result": valid})
        self.assertEqual(TelegramReadingReward.objects.get().card.target_chat_type, "supergroup")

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

    def test_replay_and_new_shares_never_extend_live_access_but_a_fresh_send_after_expiry_unlocks(self):
        # 把两次有效分享安排在同一个北京时间 04:00 起算的奖励日内。
        self.now = self.clock.return_value = self.now.replace(hour=1)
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
        self.assertEqual(TelegramReadingReward.objects.get().article_expires_at, self.now + timedelta(hours=6))
        self.clock.return_value = self.now + timedelta(hours=6)
        self._share(self.article, card="second")
        self._share(self.article)
        self._view(self.article, allowed=False)
        self._share(self.article, card="fresh")
        self._view(self.article, allowed=True)
        self.assertEqual(TelegramReadingReward.objects.order_by().values("reward_date").distinct().count(), 1)
        self.assertCountEqual(
            TelegramReadingReward.objects.values_list("article_expires_at", flat=True),
            [self.now + timedelta(hours=6), self.now + timedelta(hours=12)],
        )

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
        self.clock.return_value += timedelta(hours=6) - timedelta(seconds=5)
        update = self._click(self.article, card="first")
        with patch.object(ReadingTransport, "send_ephemeral_message", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.submit(update)
        receipt = self.bot.update_receipts.get(update_id=update["update_id"])
        self.assertIn("reading_part", receipt.pending_replies[0])
        self.assertNotIn(self.article.body, str(receipt.pending_replies))
        self.clock.return_value += timedelta(seconds=5)
        [(recipient, text, _)] = self.submit(update)
        self.assertEqual(recipient, update["callback_query"]["id"])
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
