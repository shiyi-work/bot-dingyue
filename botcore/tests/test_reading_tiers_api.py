"""验证阅读层级、付费商品归属及只读积分流水。"""

from datetime import date, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from botcore.models import (
    ModuleSwitch,
    ReadingGrantReceipt,
    ReadingPointAccount,
    ReadingPointEntry,
    ShopProduct,
    SubscriptionService,
    TelegramBot,
    TelegramBotGroup,
    TelegramGroup,
    TelegramReadingAccess,
    TelegramReadingArticle,
    TelegramReadingReward,
    TelegramReadingSettings,
    TelegramReadingShareCard,
    TelegramUser,
)


ARTICLES = "/api/reading/articles/"
SETTINGS = "/api/reading/settings/"
POINTS = "/api/reading/points/"


@override_settings(BOT_BACKOFFICE_REQUIRE_AUTH=True)
class ReadingTiersAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("reading-test-admin")
        ModuleSwitch.objects.create(key="reading", enabled=True)
        cls.bot = TelegramBot.objects.create(name="阅读测试", telegram_id=7001, enabled=True)
        cls.other = TelegramBot.objects.create(name="独立机器人", telegram_id=7002, enabled=True)
        cls.channel = TelegramGroup.objects.create(telegram_id=-1007001, title="测试频道", group_type="channel")
        TelegramBotGroup.objects.create(bot=cls.bot, group=cls.channel, group_type="channel")
        cls.reader = TelegramUser.objects.create(telegram_id=9007199254740993)

    def setUp(self):
        self.client = APIClient()
        self.client.force_login(self.admin)

    def product(self, **changes):
        return ShopProduct.objects.create(**{
            "bot": self.bot, "name": "阅读套餐", "price_sun": 1_000_000, "currency": "USDT",
            "subscription_days": 30, **changes,
        })

    def patch_settings(self, **changes):
        return self.client.patch(SETTINGS, {"bot": self.bot.pk, **changes}, format="json")

    def test_article_ownership_is_immutable_for_patch_and_put(self):
        channel = TelegramGroup.objects.create(telegram_id=-1007999, group_type="channel")
        for bot, source in ((self.other, self.channel), (self.bot, channel), (self.other, channel)):
            TelegramBotGroup.objects.create(bot=bot, group=source, group_type="channel")
        article = TelegramReadingArticle.objects.create(
            bot=self.bot, channel=self.channel, channel_message_id=60, tier="paid", title="原始标题",
        )
        url = f"{ARTICLES}{article.pk}/"
        data = {"bot": self.bot.pk, "channel": self.channel.pk, "title": "新版", "summary": "摘要", "body": "全文"}
        data["expected_updated_at"] = article.updated_at.isoformat()
        for method in (self.client.patch, self.client.put):
            with self.subTest(method=method.__name__):
                saved = method(url, data, format="json")
                self.assertEqual(saved.status_code, 200, saved.data)
                self.assertEqual(saved.data["tier"], "paid")
                data["expected_updated_at"] = saved.data["updated_at"]
                for changes in (
                    {"bot": self.other.pk}, {"channel": channel.pk}, {"bot": self.other.pk, "channel": channel.pk},
                ):
                    rejected = method(url, {**data, **changes, "title": "不应保存"}, format="json")
                    self.assertEqual(rejected.status_code, 400)
                    self.assertTrue(changes.keys() & rejected.data.keys())
        article.refresh_from_db()
        self.assertEqual((article.bot_id, article.channel_id), (self.bot.pk, self.channel.pk))
        self.assertEqual((article.title, article.channel_message_id, article.tier), ("新版", 60, "paid"))

    def test_put_requires_ownership_fields_and_patch_preserves_omitted_values(self):
        article = TelegramReadingArticle.objects.create(
            bot=self.bot, channel=self.channel, tier="paid", title="原标题", summary="摘要", body="正文",
        )
        url = f"{ARTICLES}{article.pk}/"
        payload = {
            "expected_updated_at": article.updated_at.isoformat(),
            "bot": self.bot.pk, "channel": self.channel.pk, "title": "新标题",
            "summary": "新摘要", "body": "新正文", "tier": "free", "enabled": False,
        }
        for missing in ("bot", "channel"):
            with self.subTest(missing=missing):
                data = {key: value for key, value in payload.items() if key != missing}
                response = self.client.put(url, data, format="json")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data[missing][0].code, "required")
                article.refresh_from_db()
                self.assertEqual((article.title, article.tier, article.enabled), ("原标题", "paid", True))

        response = self.client.patch(url, {
            "title": "新标题", "expected_updated_at": article.updated_at.isoformat(),
        }, format="json")
        self.assertEqual(response.status_code, 200)
        article.refresh_from_db()
        self.assertEqual((article.bot_id, article.channel_id), (self.bot.pk, self.channel.pk))
        self.assertEqual((article.title, article.tier), ("新标题", "paid"))

    def test_publication_blocks_changes_and_deletion(self):
        article = TelegramReadingArticle.objects.create(
            bot=self.bot, channel=self.channel, title="发布中", publication_started_at=timezone.now(),
        )
        url = f"{ARTICLES}{article.pk}/"
        for method in (self.client.patch, self.client.put, self.client.delete):
            response = method(url, {
                "enabled": False, "expected_updated_at": article.updated_at.isoformat(),
            }, format="json")
            self.assertEqual(response.status_code, 409)
            self.assertIn("正在发布", response.data["detail"])
        article.refresh_from_db()
        self.assertTrue(article.enabled)
        self.assertIsNotNone(article.publication_started_at)
        TelegramReadingArticle.objects.filter(pk=article.pk).update(publication_started_at=None)
        self.assertEqual(self.client.delete(url).status_code, 204)

    def test_article_with_rewards_can_be_disabled_but_cannot_be_deleted(self):
        article = TelegramReadingArticle.objects.create(bot=self.bot, channel=self.channel)
        card = TelegramReadingShareCard.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, article=article,
            inline_message_id="test-rewarded", sharer=self.reader,
            result_id=f"article:{article.pk}:group",
        )
        reward = TelegramReadingReward.objects.create(
            bot=self.bot, telegram_bot_id=self.bot.telegram_id, channel=self.channel,
            sharer=self.reader, clicker=self.reader, card=card,
            target_chat_instance="test-chat", reward_date=date(2026, 12, 1), minutes=60,
        )
        url = f"{ARTICLES}{article.pk}/"
        response = self.client.delete(url)
        self.assertEqual(response.status_code, 409)
        self.assertIn("已有分享奖励", response.data["detail"])
        disabled = self.client.patch(url, {
            "enabled": False, "expected_updated_at": article.updated_at.isoformat(),
        }, format="json")
        self.assertEqual(disabled.status_code, 200)
        article.refresh_from_db()
        self.assertFalse(article.enabled)
        self.assertTrue(TelegramReadingReward.objects.filter(pk=reward.pk, card=card).exists())

    def test_share_lifetime_has_an_inclusive_upper_bound(self):
        for hours in (1, 8760):
            self.assertEqual(self.patch_settings(card_valid_hours=hours).data["card_valid_hours"], hours)
        for hours in (0, 8761, 2**31 - 1):
            response = self.patch_settings(card_valid_hours=hours)
            self.assertEqual(response.status_code, 400)
            self.assertIn("card_valid_hours", response.data)
        self.assertEqual(TelegramReadingSettings.objects.get().card_valid_hours, 8760)

    def test_legacy_creation_default_tier_updates_and_grants(self):
        response = self.client.post(ARTICLES, {
            "bot": self.bot.pk, "channel": self.channel.pk, "title": "测试", "summary": "摘要", "body": "受限正文",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["tier"], "points")
        url = f"{ARTICLES}{response.data['id']}/"
        grant = {
            "request_id": str(uuid4()), "user": self.reader.pk, "duration_minutes": 10,
            "expected_telegram_bot_id": str(self.bot.telegram_id),
        }
        version = response.data["updated_at"]
        for tier in ("free", "share", "paid"):
            with self.subTest(tier=tier):
                changed = self.client.patch(url, {"tier": tier, "expected_updated_at": version}, format="json")
                self.assertEqual(changed.data["tier"], tier)
                updated = self.client.patch(url, {
                    "title": "修改标题", "expected_updated_at": changed.data["updated_at"],
                }, format="json")
                version = updated.data["updated_at"]
                self.assertEqual(updated.data["tier"], tier)
                self.assertEqual(self.client.post(url + "grant/", grant, format="json").status_code, 400)
                self.assertFalse(TelegramReadingAccess.objects.exists())
        invalid = self.client.patch(url, {"tier": "unknown", "expected_updated_at": version}, format="json")
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("tier", invalid.data)
        self.assertEqual(TelegramReadingArticle.objects.get().tier, "paid")
        self.assertEqual(self.client.get(ARTICLES, {"tier": "paid"}).data["count"], 1)
        self.assertEqual(self.client.get(ARTICLES, {"tier": "points"}).data["count"], 0)
        self.client.patch(url, {"tier": "points", "expected_updated_at": version}, format="json")
        self.assertEqual(self.client.post(url + "grant/", grant, format="json").status_code, 200)
        access = TelegramReadingAccess.objects.filter(bot=self.bot, user=self.reader, channel=self.channel)
        self.assertTrue(access.exists())

    def test_share_article_accepts_explicit_creation_and_filter_without_a_product(self):
        TelegramReadingArticle.objects.create(bot=self.bot, channel=self.channel, tier="points")
        created = self.client.post(ARTICLES, {
            "bot": self.bot.pk, "channel": self.channel.pk, "tier": "share",
            "title": "标题", "summary": "公开简介", "body": "仅私聊发送",
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["tier"], "share")
        for key in ("forward_group", "forward_group_title", "forward_group_telegram_id"):
            self.assertIsNone(created.data[key])
        self.assertEqual(created.data["public_summary"], "标题\n\n公开简介")
        listing = self.client.get(ARTICLES, {"bot": self.bot.pk, "tier": "share"})
        self.assertEqual([row["id"] for row in listing.data["results"]], [created.data["id"]])

    def test_share_article_forward_group_is_optional_versioned_and_cleared_on_tier_change(self):
        group = TelegramGroup.objects.create(telegram_id=-9007199254740993, title="分享群", group_type="supergroup")
        TelegramBotGroup.objects.create(bot=self.bot, group=group, group_type="supergroup")
        created = self.client.post(ARTICLES, {
            "bot": self.bot.pk, "channel": self.channel.pk, "tier": "share", "forward_group": group.pk,
            "forward_group_title": "伪造名称", "forward_group_telegram_id": "-11", "published_bot_id": 123,
            "title": "标题", "summary": "公开简介", "body": "仅私聊发送",
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        self.assertNotIn("published_bot_id", created.data)
        self.assertIsNone(TelegramReadingArticle.objects.get().published_bot_id)
        url = f"{ARTICLES}{created.data['id']}/"
        version = created.data["updated_at"]
        retained = self.client.patch(url, {"expected_updated_at": version, "title": "修改标题"}, format="json")
        self.assertEqual(retained.status_code, 200, retained.data)
        for row in (created.data, retained.data, self.client.get(ARTICLES).data["results"][0]):
            self.assertEqual(row["forward_group"], group.pk)
            self.assertEqual(row["forward_group_title"], group.title)
            self.assertEqual(row["forward_group_telegram_id"], str(group.telegram_id))
        stale = self.client.patch(url, {"expected_updated_at": version, "forward_group": None}, format="json")
        self.assertEqual(stale.status_code, 409)
        version = retained.data["updated_at"]
        for change, expected in (
            ({"forward_group": None}, None), ({"forward_group": group.pk}, group.pk), ({"tier": "paid"}, None),
        ):
            saved = self.client.patch(url, {"expected_updated_at": version, **change}, format="json")
            self.assertEqual(saved.status_code, 200, saved.data)
            self.assertEqual(saved.data["forward_group"], expected)
            version = saved.data["updated_at"]
        self.assertIsNone(TelegramReadingArticle.objects.get().forward_group_id)

    def test_forward_group_requires_share_and_matching_bot_group_types(self):
        group = TelegramGroup.objects.create(telegram_id=-8801, group_type="group")
        TelegramBotGroup.objects.create(bot=self.other, group=group, group_type="group")
        payload = {
            "bot": self.bot.pk, "channel": self.channel.pk, "title": "标题", "summary": "摘要", "body": "正文",
        }

        def reject(**changes):
            result = self.client.post(ARTICLES, {**payload, **changes}, format="json")
            self.assertEqual(result.status_code, 400, result.data)
            self.assertIn("forward_group", result.data)

        for invalid in (self.channel.pk, group.pk, False, 0, 2**63):
            reject(tier="share", forward_group=invalid)
        relation = TelegramBotGroup.objects.create(bot=self.bot, group=group, group_type="supergroup")
        reject(tier="share", forward_group=group.pk)
        relation.group_type = "group"
        relation.save(update_fields=["group_type"])
        reject(forward_group=group.pk)
        for tier in ("free", "points", "paid"):
            reject(tier=tier, forward_group=group.pk)
        self.assertFalse(TelegramReadingArticle.objects.exists())
        accepted = self.client.post(ARTICLES, {**payload, "tier": "share", "forward_group": group.pk}, format="json")
        self.assertEqual(accepted.status_code, 201, accepted.data)
        self.assertEqual(accepted.data["forward_group_telegram_id"], "-8801")

    def test_publication_checks_forward_group_identity_before_sending(self):
        group = TelegramGroup.objects.create(telegram_id=-8802, group_type="group")
        TelegramBotGroup.objects.create(bot=self.bot, group=group, group_type="group")
        article = TelegramReadingArticle.objects.create(
            bot=self.bot, channel=self.channel, tier="share", forward_group=group, title="指定群",
        )
        url = f"{ARTICLES}{article.pk}/publish/"
        payload = {
            "expected_updated_at": article.updated_at.isoformat(),
            "expected_telegram_bot_id": str(self.bot.telegram_id),
            "expected_channel_telegram_id": str(self.channel.telegram_id),
        }
        key = "expected_forward_group_telegram_id"
        with patch("botcore.api.reading.publish_article", return_value=article) as send:
            for extra in ({}, {key: None}, {key: 1}):
                rejected = self.client.post(url, {**payload, **extra}, format="json")
                self.assertEqual(rejected.status_code, 400, rejected.data)
                self.assertIn(key, rejected.data)
            payload[key] = str(group.telegram_id)
            TelegramGroup.objects.filter(pk=group.pk).update(telegram_id=-8803)
            self.assertEqual(self.client.post(url, payload, format="json").status_code, 409)
            send.assert_not_called()
            payload[key] = "-8803"
            self.assertEqual(self.client.post(url, payload, format="json").status_code, 200)
            send.assert_called_once()

    def test_grant_replay_returns_original_expiry_and_conflicts_with_changed_intent(self):
        article = TelegramReadingArticle.objects.create(bot=self.bot, channel=self.channel)
        url = f"{ARTICLES}{article.pk}/grant/"
        intent = {"user": self.reader.pk, "duration_minutes": 10, "expected_telegram_bot_id": str(self.bot.telegram_id)}
        for extra in ({}, {"request_id": "invalid"}, {"request_id": 1}):
            response = self.client.post(url, {**intent, **extra}, format="json")
            self.assertEqual(response.status_code, 400)
            self.assertIn("request_id", response.data)
        self.assertFalse(ReadingGrantReceipt.objects.exists())
        self.assertFalse(TelegramReadingAccess.objects.exists())
        data = {**intent, "request_id": str(uuid4())}
        first = self.client.post(url, data, format="json")
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data["request_id"], data["request_id"])
        self.assertFalse(first.data["replayed"])
        expires = TelegramReadingAccess.objects.get().expires_at
        second = self.client.post(url, {**data, "request_id": str(uuid4())}, format="json")
        self.assertEqual(second.status_code, 200)
        self.assertFalse(second.data["replayed"])
        replayed = self.client.post(url, data, format="json")
        self.assertEqual(replayed.status_code, 200)
        self.assertEqual(replayed.json(), {**first.json(), "replayed": True})
        for changes in ({"duration_minutes": 11}, {"user": TelegramUser.objects.create(telegram_id=995).pk}):
            self.assertEqual(self.client.post(url, {**data, **changes}, format="json").status_code, 409)
        other_article = TelegramReadingArticle.objects.create(bot=self.bot, channel=self.channel)
        self.assertEqual(self.client.post(f"{ARTICLES}{other_article.pk}/grant/", data, format="json").status_code, 409)
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=7003)
        self.assertEqual(self.client.post(url, data, format="json").status_code, 409)
        self.assertEqual(TelegramReadingAccess.objects.get().expires_at, expires + timedelta(minutes=10))
        self.assertEqual(ReadingGrantReceipt.objects.count(), 2)

    def test_first_grant_from_an_old_window_cannot_follow_a_rebound_bot(self):
        article = TelegramReadingArticle.objects.create(bot=self.bot, channel=self.channel)
        url = f"{ARTICLES}{article.pk}/grant/"
        intent = {"request_id": str(uuid4()), "user": self.reader.pk, "duration_minutes": 75}
        old = {**intent, "expected_telegram_bot_id": str(self.bot.telegram_id)}
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=9007199254740993)
        self.assertEqual(self.client.post(url, old, format="json").status_code, 409)
        self.assertEqual(self.client.post(url, intent, format="json").status_code, 400)
        self.assertFalse(ReadingGrantReceipt.objects.exists())
        self.assertFalse(TelegramReadingAccess.objects.exists())
        current = {**intent, "expected_telegram_bot_id": "9007199254740993"}
        accepted = self.client.post(url, current, format="json")
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertEqual(accepted.data["request_id"], intent["request_id"])
        self.assertFalse(accepted.data["replayed"])
        receipt = ReadingGrantReceipt.objects.get()
        self.assertEqual(receipt.telegram_bot_id, 9007199254740993)
        self.assertEqual(receipt.duration_minutes, 75)
        # 同一编号只可按成功时的机器人身份重试。
        self.assertEqual(self.client.post(url, old, format="json").status_code, 409)
        repeated = self.client.post(url, current, format="json")
        self.assertEqual(repeated.status_code, 200)
        self.assertTrue(repeated.data["replayed"])
        self.assertEqual(TelegramReadingAccess.objects.get().expires_at, receipt.expires_at)

    def test_grant_requires_a_current_bot_identity_and_existing_reader(self):
        article = TelegramReadingArticle.objects.create(bot=self.bot, channel=self.channel)
        url = f"{ARTICLES}{article.pk}/grant/"
        data = {
            "request_id": str(uuid4()), "user": self.reader.pk, "duration_minutes": 10,
            "expected_telegram_bot_id": str(self.bot.telegram_id),
        }
        self.assertEqual(self.client.post(url, {**data, "user": 999999}, format="json").status_code, 404)
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=None)
        self.assertEqual(self.client.post(url, data, format="json").status_code, 409)
        self.assertFalse(ReadingGrantReceipt.objects.exists())
        self.assertFalse(TelegramReadingAccess.objects.exists())

    def test_only_same_bot_ordinary_subscription_product_can_be_selected(self):
        service = SubscriptionService.objects.create(
            bot=self.bot, telegram_bot_id=7001, name="提醒", key="reminders", kind="reminder",
        )
        valid = self.product()
        response = self.patch_settings(paid_product=valid.pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["paid_product"], valid.pk)
        for product_id in (
            self.product(bot=self.other).pk, self.product(subscription_days=0).pk,
            self.product(enabled=False).pk, self.product(service=service).pk, 0, True, 2**63,
        ):
            with self.subTest(product_id=product_id):
                response = self.patch_settings(paid_product=product_id, reward_minutes=1)
                self.assertEqual(response.status_code, 400)
                self.assertIn("paid_product", response.data)
        settings = TelegramReadingSettings.objects.get()
        self.assertEqual(settings.paid_product_id, valid.pk)
        self.assertEqual(settings.reward_minutes, 360)
        ShopProduct.objects.filter(pk=valid.pk).update(enabled=False)
        self.assertEqual(self.patch_settings(paid_product=valid.pk).data["paid_product"], valid.pk)
        self.assertEqual(self.patch_settings(reward_minutes=10).data["paid_product"], valid.pk)
        self.assertIsNone(self.patch_settings(paid_product=None).data["paid_product"])
        self.assertIsNone(self.client.get(SETTINGS, {"bot": self.bot.pk}).data["paid_product"])

    def test_binding_requires_product_management_and_unambiguous_bot(self):
        valid = self.product()
        mismatched = self.client.patch(
            f"{SETTINGS}?bot={self.other.pk}", {"bot": self.bot.pk, "paid_product": valid.pk}, format="json",
        )
        self.assertEqual(mismatched.status_code, 400)
        self.assertFalse(TelegramReadingSettings.objects.exists())
        user = get_user_model().objects.create_user("reading-limited", is_superuser=True, is_staff=False)
        self.client.force_login(user)
        self.assertEqual(self.patch_settings(reward_minutes=30).status_code, 200)
        for value in (valid.pk, None):
            self.assertEqual(self.patch_settings(paid_product=value).status_code, 403)
        self.assertIsNone(TelegramReadingSettings.objects.get().paid_product_id)

    def test_paginated_points_only_show_current_bot_identity_and_mask_unsafe_integers(self):
        def checkin(bot, telegram_bot_id):
            account = ReadingPointAccount.objects.create(
                bot=bot, user=self.reader, telegram_bot_id=telegram_bot_id, points=100,
            )
            ReadingPointEntry.objects.create(
                account=account, kind="checkin", delta=2, balance_after=100, checkin_date=date(2026, 12, 1),
            )
            return account

        checkin(self.other, self.other.telegram_id)
        checkin(self.bot, 7111)
        account = checkin(self.bot, self.bot.telegram_id)
        entry = ReadingPointEntry.objects.create(
            account=account, kind="redeem", delta=-100, balance_after=0, expires_at=timezone.now() + timedelta(days=10),
        )
        query = {"bot": self.bot.pk, "page_size": 1}
        response = self.client.get(POINTS, query)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response.data["count"], 2)
        self.assertTrue(response.data["next"])
        row = response.data["results"][0]
        self.assertEqual(set(row), {
            "id", "bot", "user", "telegram_user_id", "kind", "delta", "balance_after", "checkin_date",
            "expires_at", "created_at",
        })
        self.assertEqual((row["id"], row["bot"], row["user"]), (entry.pk, self.bot.pk, self.reader.pk))
        self.assertEqual(row["telegram_user_id"], str(self.reader.telegram_id))
        self.assertEqual((row["kind"], row["delta"], row["balance_after"]), ("redeem", -100, 0))
        self.assertIsNone(row["checkin_date"])
        self.assertTrue(row["expires_at"])
        second = self.client.get(POINTS, {**query, "page": 2}).data["results"][0]
        self.assertEqual(second["checkin_date"], "2026-12-01")
        self.assertIsNone(second["expires_at"])
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=None)
        self.assertEqual(self.client.get(POINTS, query).data["count"], 0)

    def test_points_require_bot_permission_and_module_and_do_not_allow_writes(self):
        for query in ({}, {"bot": "x"}, {"bot": [self.bot.pk, self.other.pk]}, {"bot": 2**63}):
            self.assertEqual(self.client.get(POINTS, query).status_code, 400)
        self.assertEqual(self.client.get(POINTS, {"bot": 999999}).status_code, 404)
        for method in (self.client.post, self.client.patch, self.client.delete):
            self.assertEqual(method(POINTS, {"points": 999}, format="json").status_code, 405)
        self.assertFalse(ReadingPointEntry.objects.exists())
        query = {"bot": self.bot.pk}
        self.client.logout()
        self.assertEqual(self.client.get(POINTS, query).status_code, 401)
        self.client.force_login(get_user_model().objects.create_user("no-reading", is_staff=True))
        self.assertEqual(self.client.get(POINTS, query).status_code, 403)
        self.client.force_login(self.admin)
        ModuleSwitch.objects.filter(pk="reading").update(enabled=False)
        self.assertEqual(self.client.get(POINTS, query).status_code, 403)
