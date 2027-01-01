from datetime import UTC, datetime, timedelta
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError

from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from botcore.bot.transport import TelegramBotAPITransport, TelegramReplyRejected
from botcore.bot.updates import handle_update
from botcore.models import (
    ModuleSwitch,
    NetworkSwitch,
    TelegramBot,
    TelegramBotGroup,
    TelegramGroup,
    TelegramReadingAccess,
    TelegramReadingArticle,
    TelegramReadingReward,
    TelegramReadingSettings,
    TelegramReadingShareCard,
    TelegramUpdateReceipt,
    TelegramUser,
)
from botcore.reading.callbacks import parse_reading_callback
from botcore.reading.services import article_reply_markup, inline_results, publish_article
from botcore.tron.telegram_message import TELEGRAM_TEXT_LIMIT, telegram_text_length


class ReadingTransport:
    telegram_bot_id = 7001

    def __init__(self):
        self.inline_answers = []
        self.messages = []
        self.answered_callbacks = []

    def send_message(self, chat_id, text, reply_markup=None, **kwargs):
        self.messages.append((chat_id, text, reply_markup))

    def send_ephemeral_message(self, *, callback_query_id, text, reply_markup=None, replace_original=False):
        self.messages.append((callback_query_id, text, reply_markup))

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None, **kwargs):
        self.messages.append((chat_id, text, reply_markup))

    def answer_callback_query(self, callback_query_id, *, text=""):
        self.answered_callbacks.append(callback_query_id)

    def answer_inline_query(self, inline_query_id, results, *, cache_time=0, is_personal=True):
        self.inline_answers.append((inline_query_id, results, cache_time, is_personal))


class TelegramReadingTests(TestCase):
    def setUp(self):
        ModuleSwitch.objects.create(key="reading", enabled=True)
        self.bot = TelegramBot.objects.create(name="阅读机器人", telegram_id=7001, enabled=True)
        self.channel = TelegramGroup.objects.create(
            telegram_id=-1007001, title="公开频道", group_type=TelegramGroup.GroupType.CHANNEL,
        )
        TelegramBotGroup.objects.create(
            bot=self.bot, group=self.channel, title=self.channel.title,
            group_type=TelegramGroup.GroupType.CHANNEL,
        )
        self.article = TelegramReadingArticle.objects.create(
            bot=self.bot,
            channel=self.channel,
            title="第一篇文章",
            summary="这是公开摘要。",
            body="这是受限全文。",
        )
        TelegramReadingSettings.objects.create(bot=self.bot, rewards_enabled=True, reward_minutes=60)
        self.transport = ReadingTransport()
        self.client = APIClient()

    def _share(self, update_id=10, *, sender=101, card="card-1", kind="group"):
        update = {"update_id": update_id, "chosen_inline_result": {
            "result_id": f"article:{self.article.pk}:{kind}", "from": {"id": sender},
            "inline_message_id": card,
        }}
        return handle_update(update, self.transport, bot=self.bot)

    def _click(self, update_id, *, user=101, card="card-1", target="target-a"):
        update = {"update_id": update_id, "callback_query": {
            "id": f"query-{update_id}", "from": {"id": user}, "data": f"lr:{self.article.pk}",
            "inline_message_id": card, "chat_instance": target,
        }}
        return handle_update(update, self.transport, bot=self.bot)

    def test_sharer_can_read_on_first_click_and_each_click_gets_its_own_reply(self):
        self._share()
        self.assertFalse(TelegramReadingReward.objects.exists())
        self.assertEqual(self._click(11).replies_sent, 1)
        self.assertIn(self.article.body, self.transport.messages[-1][1])
        expiry = TelegramReadingAccess.objects.get().expires_at
        for update_id, user in ((12, 202), (13, 303), (14, 101)):
            self.assertEqual(self._click(update_id, user=user).replies_sent, 1)
            recipient, text, _ = self.transport.messages[-1]
            self.assertEqual(recipient, user)
            self.assertEqual(self.article.body in text, user == 101)
        self.assertEqual(self._click(14).replies_sent, 0)
        self.assertEqual(len(self.transport.messages), 4)
        self.assertEqual(TelegramReadingAccess.objects.get().expires_at, expiry)
        reward = TelegramReadingReward.objects.get()
        self.assertEqual(reward.sharer.telegram_id, 101)
        self.assertEqual(reward.card.clicker_id, reward.clicker_id)
        self.assertEqual(reward.card.reward_failure, "")

    def test_another_card_for_same_target_does_not_block_reply_or_stack_time(self):
        self._share()
        self._click(11, user=202)
        expires = TelegramReadingAccess.objects.get().expires_at
        self._share(12, card="card-2")
        self.assertEqual(self._click(13, user=303, card="card-2").replies_sent, 1)
        self.assertEqual(self.transport.messages[-1][0], 303)
        self.assertNotIn(self.article.body, self.transport.messages[-1][1])
        self.assertEqual(TelegramReadingReward.objects.count(), 1)
        self.assertEqual(TelegramReadingAccess.objects.get().expires_at, expires)
        card = TelegramReadingShareCard.objects.get(inline_message_id="card-2")
        self.assertEqual(card.reward_failure, "daily_limit_reached")
        self.assertEqual(self._click(14, card="card-2", target="other").replies_sent, 1)
        self.assertEqual(TelegramReadingReward.objects.count(), 1)

    def test_chosen_requires_current_enabled_bot_and_transport_identity(self):
        for number, identity in enumerate((0, 7002), start=1):
            self.transport.telegram_bot_id = identity
            self._share(number, card=f"unbound-{number}")
        self.transport.telegram_bot_id = 7001
        TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=False)
        self._share(3, card="disabled")
        # 模拟轮询工作进程仍然持有换绑前的机器人和令牌。
        TelegramBot.objects.filter(pk=self.bot.pk).update(enabled=True, telegram_id=7002)
        self._share(4, card="stale")
        self.assertFalse(TelegramReadingShareCard.objects.exists())
        self.assertFalse(TelegramUser.objects.filter(telegram_id=101).exists())
        self.assertFalse(self.transport.messages)

    def test_rebound_bot_cannot_claim_an_old_or_unidentified_share(self):
        self._share(1, card="original")
        self._share(2, card="legacy")
        TelegramReadingShareCard.objects.filter(inline_message_id="legacy").update(telegram_bot_id=0)
        self.bot.telegram_id = self.transport.telegram_bot_id = 7002
        self.bot.save(update_fields=["telegram_id"])
        for number, card in enumerate(("original", "legacy"), start=3):
            self.assertEqual(self._click(number, card=card).replies_sent, 1)
            self.assertNotIn(self.article.body, self.transport.messages[-1][1])
        self.assertFalse(TelegramReadingShareCard.objects.exclude(clicked_at=None).exists())
        self.assertFalse(TelegramReadingReward.objects.exists())
        self.assertFalse(TelegramReadingAccess.objects.exists())

    def test_same_card_and_destination_have_separate_daily_limits_after_rebinding(self):
        now = timezone.now()
        with patch("django.utils.timezone.now", return_value=now):
            for identity in (7001, 7002):
                self.bot.telegram_id = self.transport.telegram_bot_id = identity
                self.bot.save(update_fields=["telegram_id"])
                # 两个真实身份可以复用同一更新编号、内联消息编号和目标会话编号。
                self._share()
                self.assertEqual(self._click(11).replies_sent, 1)
                self.assertIn(self.article.body, self.transport.messages[-1][1])
                self.assertEqual(self._click(11).replies_sent, 0)
                self._share(12, card="repeat")
                self.assertEqual(self._click(13, card="repeat").replies_sent, 1)
        self.assertEqual(TelegramReadingShareCard.objects.count(), 4)
        self.assertCountEqual(
            TelegramReadingReward.objects.values_list("telegram_bot_id", "card__telegram_bot_id"),
            [(7001, 7001), (7002, 7002)],
        )
        self.assertCountEqual(
            TelegramReadingAccess.objects.values_list("telegram_bot_id", "expires_at"),
            [(7001, now + timedelta(hours=1)), (7002, now + timedelta(hours=1))],
        )
        listed = self.client.get("/api/reading/rewards/", {"bot": self.bot.pk})
        self.assertEqual(listed.status_code, 200)
        [current] = listed.json()["results"]
        self.assertEqual(current["id"], TelegramReadingReward.objects.get(telegram_bot_id=7002).pk)

    def test_rebinding_between_click_and_retry_does_not_disclose_or_grant_again(self):
        self._share()
        with patch.object(self.transport, "send_message", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self._click(11)
        TelegramBot.objects.filter(pk=self.bot.pk).update(telegram_id=7002)
        self.assertEqual(self._click(11).replies_sent, 1)
        self.assertNotIn(self.article.body, self.transport.messages[-1][1])
        self.assertEqual(self._click(11).replies_sent, 0)
        self.assertEqual(TelegramReadingReward.objects.get().telegram_bot_id, 7001)
        self.assertEqual(TelegramReadingAccess.objects.get().telegram_bot_id, 7001)

    def test_no_midnight_reset_and_expired_access_requires_a_new_eligible_share(self):
        midnight = datetime(2026, 11, 3, 16, tzinfo=UTC)
        with patch("django.utils.timezone.now", return_value=midnight - timedelta(hours=2)):
            self._share(kind="channel")
            self._click(11)
        with patch("django.utils.timezone.now", return_value=midnight):
            self._share(12, card="again", kind="channel")
            self._click(13, card="again")
            self.assertNotIn(self.article.body, self.transport.messages[-1][1])
            self.assertEqual(TelegramReadingReward.objects.count(), 1)
        with patch("django.utils.timezone.now", return_value=midnight + timedelta(hours=4)):
            self._click(14, card="again")
            self.assertNotIn(self.article.body, self.transport.messages[-1][1])
            self._share(15, card="new", kind="channel")
            self._click(16, card="new")
            self.assertIn(self.article.body, self.transport.messages[-1][1])
            self.assertEqual(TelegramReadingReward.objects.count(), 2)

    def test_missing_invalid_expired_or_paused_shares_do_not_unlock(self):
        self._share(kind="private")
        self._click(11)
        self._share(12, card="expired", kind="supergroup")
        TelegramReadingShareCard.objects.filter(inline_message_id="expired").update(expires_at=timezone.now())
        self._click(13, card="expired")
        TelegramReadingSettings.objects.filter(bot=self.bot).update(rewards_enabled=False)
        self._share(14, card="paused")
        self._click(15, card="paused")
        self.assertEqual(len(self.transport.messages), 3)
        self.assertFalse(TelegramReadingReward.objects.exists())
        self.assertFalse(TelegramReadingAccess.objects.exists())
        self.assertTrue(all(self.article.body not in text for _, text, _ in self.transport.messages))

    def test_chosen_update_can_be_replayed_after_card_creation_failed(self):
        with patch.object(TelegramReadingShareCard, "save", side_effect=RuntimeError("offline")):
            with self.assertRaises(RuntimeError):
                self._share()
        self.assertFalse(self.bot.update_receipts.filter(update_id=10).exists())
        self._share()
        self._share(11, sender=202)
        self._click(12)
        self.assertEqual(TelegramReadingReward.objects.get().sharer.telegram_id, 101)

    def test_long_private_article_resumes_only_unconfirmed_parts(self):
        self.article.body = "🦋" * 4096
        self.article.save(update_fields=["body"])
        self._share()
        send = self.transport.send_message

        def interrupt_second(*args, **kwargs):
            if self.transport.messages:
                raise TimeoutError
            send(*args, **kwargs)

        with patch.object(self.transport, "send_message", side_effect=interrupt_second), self.assertRaises(TimeoutError):
            self._click(11)
        self.assertEqual(self._click(11).replies_sent, 2)
        self.assertEqual(self._click(11).replies_sent, 0)
        parts = [text for recipient, text, _ in self.transport.messages if recipient == 101]
        self.assertTrue(all(telegram_text_length(part) <= TELEGRAM_TEXT_LIMIT for part in parts))
        self.assertEqual("".join(parts), f"{self.article.title}\n\n{self.article.body}")
        self.assertEqual(TelegramReadingReward.objects.count(), 1)

    def test_pending_private_reply_does_not_disclose_expired_content(self):
        self._share()
        with patch.object(self.transport, "send_message", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self._click(11)
        receipt = self.bot.update_receipts.get(update_id=11)
        self.assertNotIn(self.article.body, str(receipt.pending_replies))
        TelegramReadingAccess.objects.update(expires_at=timezone.now())
        self.assertEqual(self._click(11).replies_sent, 1)
        self.assertNotIn(self.article.body, self.transport.messages[-1][1])
        self.assertEqual(TelegramReadingReward.objects.count(), 1)
        self.assertEqual(self._click(11).replies_sent, 0)

    def test_legacy_pending_message_is_rechecked_without_granting_again(self):
        self._share()
        self.bot.update_receipts.create(telegram_bot_id=7001, update_id=11, pending_replies=[{
            "chat_id": 101, "text": self.article.body, "reply_markup": article_reply_markup(self.article),
        }])
        self.assertEqual(self._click(11).replies_sent, 1)
        self.assertNotIn(self.article.body, self.transport.messages[-1][1])
        self.assertFalse(TelegramReadingReward.objects.exists())

    def test_expired_inline_query_is_acknowledged_and_does_not_stall_the_next_click(self):
        NetworkSwitch.objects.create(key="telegram", enabled=True)
        transport = TelegramBotAPITransport("7001:synthetic")
        failed = [
            HTTPError("https://example.invalid/", 400, "expired", {}, BytesIO(b"")),
            BytesIO(b'{"ok":false,"error_code":403}'),
        ]
        with patch("botcore.bot.transport.urllib.request.urlopen", side_effect=failed) as send:
            for number in (1, 2):
                query = {"update_id": number, "inline_query": {
                    "id": str(number), "from": {"id": 101}, "chat_type": "group", "query": str(self.article.pk),
                }}
                self.assertEqual(handle_update(query, transport, self.bot).replies_sent, 0)
                self.assertEqual(handle_update(query, transport, self.bot).replies_sent, 0)
        self.assertEqual(send.call_count, 2)
        self.assertFalse(self.bot.update_receipts.exclude(pending_replies=[]).exists())
        self._share()
        self.assertEqual(self._click(11).replies_sent, 1)

    def test_share_time_controls_the_four_am_boundary_even_when_confirmation_is_later(self):
        # UTC 20:00 为次日北京时间 04:00。
        boundary = datetime(2026, 12, 31, 20, tzinfo=UTC)
        with patch("django.utils.timezone.now", return_value=boundary - timedelta(seconds=1)):
            self._share()
        with patch("django.utils.timezone.now", return_value=boundary):
            self._click(11)
            self._share(12, card="second")
            self._click(13, card="second")
            self._click(14)
        self.assertCountEqual(
            [day.isoformat() for day in TelegramReadingReward.objects.values_list("reward_date", flat=True)],
            ["2026-12-31", "2027-01-01"],
        )
        self.assertEqual(TelegramReadingAccess.objects.get().expires_at, boundary + timedelta(hours=2))

    def test_failure_during_reply_planning_rolls_back_reward_and_receipt_then_replays(self):
        self._share()
        with patch("botcore.reading.services.has_reading_access", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                self._click(11, user=202)
        self.assertFalse(self.bot.update_receipts.filter(update_id=11).exists())
        self.assertFalse(TelegramReadingReward.objects.exists())
        self.assertFalse(TelegramReadingAccess.objects.exists())
        self.assertEqual(self._click(11, user=202).replies_sent, 1)
        self.assertEqual(TelegramReadingReward.objects.count(), 1)

    def test_unrelated_integrity_errors_are_not_daily_conflicts(self):
        self._share()
        with patch.object(TelegramReadingReward, "save", side_effect=IntegrityError("unexpected")):
            with self.assertRaises(IntegrityError):
                self._click(11, user=202)
        self.assertFalse(self.bot.update_receipts.filter(update_id=11).exists())
        self.assertFalse(self.transport.messages)
        self.assertEqual(self._click(11, user=202).replies_sent, 1)

    def test_pending_save_interruption_does_not_consume_click(self):
        self._share()
        original_save = TelegramUpdateReceipt.save

        def interrupt(receipt, *args, **kwargs):
            if receipt.pending_replies:
                raise RuntimeError("interrupted")
            return original_save(receipt, *args, **kwargs)

        with patch.object(TelegramUpdateReceipt, "save", interrupt), self.assertRaises(RuntimeError):
            self._click(11, user=202)
        self.assertFalse(self.bot.update_receipts.filter(update_id=11).exists())
        self.assertFalse(TelegramReadingAccess.objects.exists())
        self.assertFalse(TelegramReadingReward.objects.exists())
        self.assertEqual(self._click(11, user=202).replies_sent, 1)
        self.assertEqual(self._click(11, user=202).replies_sent, 0)

    def test_send_timeout_retries_pending_reply_only_and_rejection_does_not_stall(self):
        self._share()
        with patch.object(self.transport, "send_message", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self._click(11)
        receipt = self.bot.update_receipts.get(update_id=11)
        self.assertTrue(receipt.pending_replies)
        self.assertIsNone(receipt.send_lease_id)
        expiry = TelegramReadingAccess.objects.get().expires_at
        with patch("botcore.bot.updates.reading_callback_replies", side_effect=AssertionError("recalculated")):
            self.assertEqual(self._click(11).replies_sent, 1)
            self.assertEqual(self._click(11).replies_sent, 0)
        self.assertIn(self.article.body, self.transport.messages[0][1])
        with patch.object(self.transport, "send_message", side_effect=TelegramReplyRejected(403)):
            self.assertEqual(self._click(12, user=202).replies_sent, 0)
        self.assertEqual(self._click(12, user=202).replies_sent, 0)
        self.assertEqual(self._click(13, user=202).replies_sent, 1)
        self.assertEqual(TelegramReadingAccess.objects.get().expires_at, expiry)
        self.assertEqual(TelegramReadingReward.objects.count(), 1)

    def test_channel_click_offers_ephemeral_sharing_and_inline_card_keeps_both_actions(self):
        self.article.tier = TelegramReadingArticle.Tier.SHARE
        self.article.save(update_fields=["tier"])
        read = {"text": "查看全文", "callback_data": f"lr:{self.article.pk}"}
        handle_update({"update_id": 1, "callback_query": {
            "id": "channel-click", "from": {"id": 101}, "data": read["callback_data"],
            "chat_instance": "source-channel",
            "message": {"message_id": 88, "chat": {"id": self.channel.telegram_id, "type": "channel"}},
        }}, self.transport, self.bot)
        [(recipient, text, markup)] = self.transport.messages
        self.assertEqual(recipient, "channel-click")
        self.assertIn(self.article.summary, text)
        self.assertNotIn(self.article.body, str(self.transport.messages))
        [share] = [button for row in markup["inline_keyboard"] for button in row if button["text"] == "选择群组或频道"]
        chooser = share["switch_inline_query_chosen_chat"]
        self.assertEqual(chooser, {
            "query": str(self.article.pk), "allow_user_chats": False, "allow_bot_chats": False,
            "allow_group_chats": True, "allow_channel_chats": True,
        })

        update = {
            "update_id": 2,
            "inline_query": {
                "id": "inline-1", "from": {"id": 101, "first_name": "Alice"},
                "query": chooser["query"], "chat_type": "group",
            },
        }
        result = handle_update(update, self.transport, bot=self.bot)
        self.assertEqual(result.user_id, 101)
        self.assertEqual(len(self.transport.inline_answers), 1)
        _, results, cache_time, is_personal = self.transport.inline_answers[0]
        self.assertEqual(cache_time, 0)
        self.assertTrue(is_personal)
        self.assertEqual(results[0]["input_message_content"]["message_text"], "第一篇文章\n\n这是公开摘要。")
        self.assertNotIn("这是受限全文。", str(results[0]))
        self.assertEqual(results[0]["id"], f"article:{self.article.pk}:group")
        self.assertEqual(results[0]["reply_markup"], {"inline_keyboard": [[read, {**share, "text": "分享解锁"}]]})
        self.assertFalse(TelegramReadingReward.objects.exists())

    def test_chosen_card_and_other_account_click_reward_sharer_once(self):
        chosen = {
            "update_id": 2,
            "chosen_inline_result": {
                "result_id": f"article:{self.article.pk}:group",
                "from": {"id": 101, "first_name": "Alice"},
                "inline_message_id": "inline-message-1",
            },
        }
        handle_update(chosen, self.transport, bot=self.bot)
        card = TelegramReadingShareCard.objects.get(inline_message_id="inline-message-1")
        self.assertEqual(card.sharer.telegram_id, 101)

        click = {
            "update_id": 3,
            "callback_query": {
                "id": "callback-1", "from": {"id": 202, "first_name": "Bob"},
                "inline_message_id": "inline-message-1", "chat_instance": "group-instance",
                "data": f"lr:{self.article.pk}",
            },
        }
        result = handle_update(click, self.transport, bot=self.bot)
        self.assertEqual(result.user_id, 202)
        self.assertEqual(self.transport.answered_callbacks, ["callback-1"])
        self.assertEqual(TelegramReadingReward.objects.count(), 1)
        access = TelegramReadingAccess.objects.get(user__telegram_id=101, channel=self.channel)
        self.assertGreaterEqual(access.expires_at, timezone.now() + timedelta(minutes=59))
        self.assertNotIn("这是受限全文。", self.transport.messages[-1][1])

        replay_transport = ReadingTransport()
        self.assertEqual(handle_update(click, replay_transport, bot=self.bot).replies_sent, 0)
        self.assertEqual(TelegramReadingReward.objects.count(), 1)

    def test_inline_card_without_chosen_target_does_not_reward(self):
        click = {
            "update_id": 4,
            "callback_query": {
                "id": "callback-2", "from": {"id": 202},
                "inline_message_id": "missing-card", "chat_instance": "group-instance",
                "data": f"lr:{self.article.pk}",
            },
        }
        handle_update(click, self.transport, bot=self.bot)
        self.assertEqual(TelegramReadingReward.objects.count(), 0)
        self.assertEqual(TelegramReadingAccess.objects.count(), 0)

    def test_authorized_clicker_receives_restricted_body_in_private_reply(self):
        user = TelegramUser.objects.create(telegram_id=303, first_name="Carol")
        TelegramReadingAccess.objects.create(
            bot=self.bot,
            channel=self.channel,
            user=user,
            expires_at=timezone.now() + timedelta(minutes=30),
            source=TelegramReadingAccess.Source.ADMIN,
        )
        click = {
            "update_id": 5,
            "callback_query": {
                "id": "callback-3", "from": {"id": 303, "first_name": "Carol"},
                "message": {
                    "message_id": 10,
                    "chat": {"id": -1007001, "type": "channel", "title": "公开频道"},
                },
                "chat_instance": "channel-instance",
                "data": f"lr:{self.article.pk}",
            },
        }
        handle_update(click, self.transport, bot=self.bot)
        self.assertIn("这是受限全文。", self.transport.messages[-1][1])

    def test_old_card_duration_is_bounded_before_recording_a_share(self):
        TelegramReadingSettings.objects.filter(bot=self.bot).update(card_valid_hours=100_000_000)
        self._share()
        card = TelegramReadingShareCard.objects.get()
        self.assertEqual(card.expires_at - card.selected_at, timedelta(days=365))

    def test_uncertain_publication_blocks_immediate_replay_and_explicit_rejection_allows_retry(self):
        url = f"/api/reading/articles/{self.article.pk}/"
        version = {
            "expected_updated_at": self.article.updated_at.isoformat(),
            "expected_channel_telegram_id": str(self.channel.telegram_id),
            "expected_telegram_bot_id": str(self.bot.telegram_id),
        }
        with patch.object(TelegramBot, "resolve_token", return_value="7001:synthetic-token"), \
             patch("botcore.reading.services.TelegramBotAPITransport") as transport:
            send = transport.return_value.send_message_with_id
            send.side_effect = [TimeoutError(), TelegramReplyRejected(403), 68]
            failed = self.client.post(url + "publish/", version, format="json")
            self.assertEqual(failed.status_code, 502)
            self.assertIn("核对频道", failed.json()["detail"])
            self.assertEqual(self.client.post(url + "publish/", version, format="json").status_code, 409)
            self.assertEqual(self.client.patch(url, {**version, "title": "不能改"}, format="json").status_code, 409)
            self.assertEqual(self.client.delete(url).status_code, 409)
            send.assert_called_once()
            with patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(minutes=6)):
                self.assertEqual(self.client.post(url + "publish/", version, format="json").status_code, 502)
                self.assertEqual(self.client.post(url + "publish/", version, format="json").status_code, 200)
            self.article.refresh_from_db()
            self.assertEqual(self.article.channel_message_id, 68)
            self.assertEqual(self.article.title, "第一篇文章")
            self.assertIsNone(self.article.publication_started_at)

    def test_largest_article_id_fits_both_telegram_limits_and_round_trips(self):
        # 模拟最大 BigAutoField，避免真实插入导致 MySQL 自增序列耗尽。
        self.article.pk = 2**63 - 1
        with patch.object(TelegramReadingArticle.objects, "filter") as articles:
            articles.return_value.order_by.return_value = [self.article]
            [result] = inline_results(self.bot, "", "supergroup")
        self.assertLessEqual(len(result["id"].encode()), 64)
        [[read, share]] = result["reply_markup"]["inline_keyboard"]
        self.assertEqual(share["switch_inline_query_chosen_chat"]["query"], str(self.article.pk))
        data = read["callback_data"]
        self.assertLessEqual(len(data.encode()), 64)
        parsed = parse_reading_callback({"callback_query": {
            "id": "click", "from": {"id": 12}, "data": data, "inline_message_id": "m", "chat_instance": "t",
        }})
        self.assertEqual(parsed.article_id, self.article.pk)
        self.article.pk = 10**64
        with self.assertRaises(ValueError):
            article_reply_markup(self.article)

    def test_publish_reuses_known_channel_message_for_edits(self):
        class PublishTransport:
            def __init__(self, token):
                self.token = token
                self.sent = []
                self.edited = []

            def send_message_with_id(self, chat_id, text, reply_markup=None):
                self.sent.append((chat_id, text, reply_markup))
                return 88

            def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
                self.edited.append((chat_id, message_id, text, reply_markup))

        self.bot.token_env_var = "READING_TEST_TOKEN"
        self.bot.save(update_fields=["token_env_var"])
        transport = PublishTransport("7001:synthetic-token")
        with patch.dict("os.environ", READING_TEST_TOKEN="7001:synthetic-token"), \
             patch("botcore.reading.services.TelegramBotAPITransport", return_value=transport):
            publish_article(self.article)
            self.article.refresh_from_db()
            self.assertEqual(self.article.channel_message_id, 88)
            self.article.summary = "更新后的摘要"
            self.article.save(update_fields=["summary", "updated_at"])
            publish_article(self.article)

        # 频道中的首发和编辑都不能包含私聊使用的内联分享选择器。
        markup = {"inline_keyboard": [[{"text": "查看文章", "callback_data": f"lr:{self.article.pk}"}]]}
        self.assertEqual(transport.sent, [(self.channel.telegram_id, "第一篇文章\n\n这是公开摘要。", markup)])
        self.assertEqual(transport.edited, [(self.channel.telegram_id, 88, "第一篇文章\n\n更新后的摘要", markup)])

    def test_answer_inline_query_transport_serializes_results(self):
        transport = TelegramBotAPITransport("7001:synthetic-token")
        with self.assertRaises(ValueError):
            transport.answer_inline_query("", [])

    def test_backoffice_api_exposes_article_settings_and_enforces_module_switch(self):
        listing = self.client.get("/api/reading/articles/", {"bot": self.bot.pk})
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json()["count"], 1)
        settings = self.client.get("/api/reading/settings/", {"bot": self.bot.pk})
        self.assertEqual(settings.status_code, 200)
        self.assertTrue(settings.json()["rewards_enabled"])
        updated = self.client.patch(
            "/api/reading/settings/", {"bot": self.bot.pk, "rewards_enabled": False}, format="json",
        )
        self.assertEqual(updated.status_code, 200)
        self.assertFalse(updated.json()["rewards_enabled"])
        ModuleSwitch.objects.filter(pk="reading").update(enabled=False)
        disabled = self.client.get("/api/reading/articles/", {"bot": self.bot.pk})
        self.assertEqual(disabled.status_code, 403)
