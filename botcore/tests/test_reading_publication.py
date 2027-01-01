"""阅读后台编辑和发布必须对应操作者核对过的文章版本和当前机器人。"""

import json
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch
from urllib.parse import parse_qs

from django.db import transaction
from django.test import TestCase
from rest_framework.test import APIClient

from botcore.models import ModuleSwitch, TelegramBot, TelegramBotGroup, TelegramGroup, TelegramReadingArticle


class ReadingPublicationTests(TestCase):
    def setUp(self):
        ModuleSwitch.objects.create(key="reading", enabled=True)
        self.bot = TelegramBot.objects.create(
            name="阅读测试", telegram_id=7001, enabled=True, token_env_var="READING_TEST_TOKEN",
        )
        channel = TelegramGroup.objects.create(telegram_id=-1007001, group_type="channel")
        TelegramBotGroup.objects.create(bot=self.bot, group=channel, group_type="channel")
        self.article = TelegramReadingArticle.objects.create(
            bot=self.bot, channel=channel, title="原题", summary="原摘要", body="原正文", tier="free",
        )
        self.client = APIClient()
        self.url = f"/api/reading/articles/{self.article.pk}/"
        self.publish_url = self.url + "publish/"
        self.version = {"expected_updated_at": self.client.get(self.url).data["updated_at"]}
        self.edit = {
            "bot": self.bot.pk, "channel": channel.pk, "title": "改标题", "summary": "原摘要",
            "body": "原正文", "tier": "free", "enabled": True,
        }
        self.enterContext(patch.dict("os.environ", READING_TEST_TOKEN="7001:synthetic-token"))
        self.http = self.enterContext(patch(
            "urllib.request.urlopen", side_effect=lambda *a, **kw: BytesIO(b'{"ok":true,"result":{"message_id":612}}'),
        ))
        self.network = self.enterContext(patch("botcore.network.network_enabled", return_value=True))

    def publish(self, version):
        return self.client.post(self.publish_url, {
            "expected_channel_telegram_id": "-1007001",
            "expected_telegram_bot_id": str(self.bot.telegram_id), **version,
        }, format="json")

    def test_preview_cannot_publish_with_a_new_synchronized_bot(self):
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=9007199254740993)
        with patch.dict("os.environ", READING_TEST_TOKEN="9007199254740993:synthetic"):
            self.assertEqual(self.publish(self.version).status_code, 409)
            self.assert_not_sent()
            no_bot = {**self.version, "expected_channel_telegram_id": "-1007001"}
            self.assertEqual(self.client.post(self.publish_url, no_bot, format="json").status_code, 400)
            self.assert_not_sent()
            actual = {**self.version, "expected_telegram_bot_id": "9007199254740993"}
            self.assertEqual(self.publish(actual).status_code, 200)
            self.http.assert_called_once()

    def assert_not_sent(self, message_id=None):
        self.http.assert_not_called()
        self.article.refresh_from_db()
        self.assertEqual(self.article.channel_message_id, message_id)
        self.assertIsNone(self.article.publication_started_at)
        self.assertIsNone(self.article.published_at)

    def test_edit_and_publish_require_a_version_with_timezone(self):
        for version in ({}, {"expected_updated_at": None}, {"expected_updated_at": "2026-12-01T12:01:02"}):
            for method in (self.client.patch, self.client.put, self.client.post):
                with self.subTest(version=version, method=method.__name__):
                    if method == self.client.post:
                        response = self.publish(version)
                    else:
                        response = method(self.url, {**self.edit, **version}, format="json")
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("expected_updated_at", response.data)
        self.assert_not_sent()
        self.assertEqual(self.article.title, "原题")

    def test_stale_edit_cannot_restore_body_tier_or_enabled(self):
        saved = self.client.patch(self.url, {
            **self.version, "body": "新正文", "tier": "paid", "enabled": False,
        }, format="json")
        self.assertEqual(saved.status_code, 200)
        for method in (self.client.patch, self.client.put):
            rejected = method(self.url, {**self.edit, **self.version}, format="json")
            self.assertEqual(rejected.status_code, 409)
        self.article.refresh_from_db()
        self.assertEqual((self.article.title, self.article.body), ("原题", "新正文"))
        self.assertEqual((self.article.tier, self.article.enabled), ("paid", False))

    def test_stale_confirmation_never_sends_or_edits_an_unseen_summary(self):
        saved = self.client.patch(self.url, {**self.version, "summary": "新摘要"}, format="json")
        self.assertEqual(saved.status_code, 200)
        for message_id in (None, 73):
            TelegramReadingArticle.objects.filter(pk=self.article.pk).update(channel_message_id=message_id)
            self.assertEqual(self.publish(self.version).status_code, 409)
            self.assert_not_sent(message_id)

    def test_success_consumes_version_even_if_the_clock_has_not_advanced(self):
        with patch("django.utils.timezone.now", return_value=self.article.updated_at):
            saved = self.client.patch(self.url, {**self.version, "summary": "新摘要"}, format="json")
            self.assertEqual(saved.status_code, 200)
            version = {"expected_updated_at": saved.data["updated_at"]}
            self.assertNotEqual(version, self.version)
            published = self.publish(version)
            self.assertEqual(published.status_code, 200)
            self.assertEqual(published.data["channel_message_id"], 612)
            self.assertNotEqual(published.data["updated_at"], saved.data["updated_at"])
            self.assertEqual(self.publish(version).status_code, 409)
            edit = self.client.patch(self.url, {**version, "title": "滞后编辑"}, format="json")
            self.assertEqual(edit.status_code, 409)
            self.http.assert_called_once()

    def test_preview_matches_the_actual_post_when_a_long_summary_is_truncated(self):
        TelegramReadingArticle.objects.filter(pk=self.article.pk).update(summary="🌿" * 2200, tier="share")
        preview = self.client.get(self.url).data["public_summary"]
        self.assertTrue(preview.endswith("…"))
        self.assertLessEqual(len(preview.encode("utf-16-le")), 4096 * 2)
        self.assertEqual(self.publish(self.version).status_code, 200)
        sent = parse_qs(self.http.call_args.kwargs["data"].decode())
        self.assertEqual(sent["text"], [preview])
        self.assertEqual(json.loads(sent["reply_markup"][0]), {
            "inline_keyboard": [[
                {"text": "分享解锁", "callback_data": f"ls:{self.article.pk}"},
                {"text": "查看全文", "callback_data": f"lr:{self.article.pk}"},
            ]],
        })

    def test_late_success_cannot_mark_a_newer_draft_published(self):
        def delayed_response(*args, **kwargs):
            started = TelegramReadingArticle.objects.get(pk=self.article.pk).publication_started_at
            with patch("django.utils.timezone.now", return_value=started + timedelta(minutes=6)):
                edit = self.client.patch(self.url, {**self.version, "title": "新草稿"}, format="json")
            self.assertEqual(edit.status_code, 200)
            return BytesIO(b'{"ok":true,"result":{"message_id":612}}')

        self.http.side_effect = delayed_response
        self.assertEqual(self.publish(self.version).status_code, 502)
        self.article.refresh_from_db()
        self.assertEqual(self.article.title, "新草稿")
        self.assertIsNone(self.article.channel_message_id)
        self.assertIsNone(self.article.published_at)
        self.http.assert_called_once()

    def test_disabled_or_rebound_bot_cannot_send_or_edit(self):
        for message_id in (None, 73):
            TelegramReadingArticle.objects.filter(pk=self.article.pk).update(channel_message_id=message_id)
            for enabled, telegram_id in ((False, 7001), (True, 7002)):
                with self.subTest(message_id=message_id, enabled=enabled, telegram_id=telegram_id):
                    TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=enabled, telegram_id=telegram_id)
                    self.assertEqual(self.publish(self.version).status_code, 409)
                    self.assert_not_sent(message_id)

    def test_disable_then_reenable_before_http_revokes_inflight_request(self):
        def restart():
            bots = TelegramBot.objects.filter(pk=self.bot.pk)
            bots.update(enabled=False)
            bots.update(enabled=True)

        with patch("botcore.bot.transport.check_telegram_runtime", side_effect=restart):
            self.assertEqual(self.publish(self.version).status_code, 409)
        self.assert_not_sent()
        self.assertEqual(self.publish(self.version).status_code, 200)
        self.http.assert_called_once()

    def test_preview_binds_the_channel_telegram_id_before_claiming(self):
        intent = {**self.version, "expected_telegram_bot_id": "7001"}
        self.assertEqual(self.client.post(self.publish_url, intent, format="json").status_code, 400)
        self.assertEqual(self.publish({**self.version, "expected_channel_telegram_id": "0"}).status_code, 400)
        TelegramGroup.objects.filter(pk=self.article.channel_id).update(telegram_id=-9007199254740993)
        for message_id in (None, 73):
            TelegramReadingArticle.objects.filter(pk=self.article.pk).update(channel_message_id=message_id)
            self.assertEqual(self.publish(self.version).status_code, 409)
            self.assert_not_sent(message_id)

    def test_first_publish_preserves_the_full_channel_number(self):
        TelegramGroup.objects.filter(pk=self.article.channel_id).update(telegram_id=-9007199254740993)
        preview = self.client.get(self.url).data
        self.assertEqual(preview["channel_telegram_id"], "-9007199254740993")
        self.assertEqual(self.publish({
            **self.version, "expected_channel_telegram_id": preview["channel_telegram_id"],
        }).status_code, 200)
        self.http.assert_called_once()
        sent = parse_qs(self.http.call_args.kwargs["data"].decode())
        self.assertEqual(sent["chat_id"], ["-9007199254740993"])
        self.assertNotIn("message_id", sent)

    def test_removed_channel_prevents_claiming_publication(self):
        TelegramBotGroup.objects.filter(bot=self.bot, group_id=self.article.channel_id).delete()
        with patch("botcore.reading.services._claim_publication") as claim:
            self.assertEqual(self.publish(self.version).status_code, 409)
            claim.assert_not_called()
        self.assert_not_sent()

    def test_channel_changes_before_http_cancel_new_posts_and_edits(self):
        channel_id = self.article.channel_id
        channels = TelegramGroup.objects.filter(pk=channel_id)
        links = TelegramBotGroup.objects.filter(bot=self.bot, group_id=channel_id)
        # 其他有效频道不能替代原频道的关联。
        other = TelegramGroup.objects.create(telegram_id=-1007002, group_type="channel")
        TelegramBotGroup.objects.create(bot=self.bot, group=other, group_type="channel")
        for message_id in (None, 73):
            TelegramReadingArticle.objects.filter(pk=self.article.pk).update(channel_message_id=message_id)
            for change, apply_change in (
                ("解除关联", links.delete),
                ("关联类型变化", lambda: links.update(group_type="group")),
                ("频道类型变化", lambda: channels.update(group_type="supergroup")),
                ("频道编号变化", lambda: channels.update(telegram_id=-1007003)),
            ):
                with self.subTest(message_id=message_id, change=change), transaction.atomic():
                    self.http.reset_mock()
                    with patch("botcore.bot.transport.check_telegram_runtime", side_effect=apply_change):
                        self.assertEqual(self.publish(self.version).status_code, 409)
                    self.assert_not_sent(message_id)
                    transaction.set_rollback(True)

    def test_rotated_credentials_before_http_do_not_edit_existing_message(self):
        TelegramReadingArticle.objects.filter(pk=self.article.pk).update(channel_message_id=73)

        def rotate():
            TelegramBot.objects.filter(pk=self.bot.pk).update(token_env_var="READING_REPLACEMENT_TOKEN")

        with patch.dict("os.environ", READING_REPLACEMENT_TOKEN="7001:replacement"), \
             patch("botcore.bot.transport.check_telegram_runtime", side_effect=rotate):
            self.assertEqual(self.publish(self.version).status_code, 409)
        self.assert_not_sent(73)

    def test_replaced_publication_claim_cannot_send_or_clear_newer_claim(self):
        replacement = self.article.updated_at + timedelta(minutes=6)

        def replace_claim():
            TelegramReadingArticle.objects.filter(pk=self.article.pk).update(publication_started_at=replacement)

        with patch("botcore.bot.transport.check_telegram_runtime", side_effect=replace_claim):
            self.assertEqual(self.publish(self.version).status_code, 409)
        self.http.assert_not_called()
        self.article.refresh_from_db()
        self.assertEqual(self.article.publication_started_at, replacement)
        self.assertIsNone(self.article.channel_message_id)

    def test_network_disabled_still_returns_503_and_releases_claim(self):
        self.network.return_value = False
        self.assertEqual(self.publish(self.version).status_code, 503)
        self.assert_not_sent()
