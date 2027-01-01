"""离线核验频道按钮临时回复的接收范围和失败语义。"""

import json
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs

from django.test import SimpleTestCase

from botcore.bot.transport import (
    EphemeralReceipt, TelegramBotAPITransport, TelegramNetworkDisabled, TelegramRateLimited, TelegramReplyRejected,
    temporary_delivery_budget,
)


class EphemeralTransportTests(SimpleTestCase):
    def setUp(self):
        self.network = self.enterContext(patch("botcore.network.network_enabled", return_value=True))
        self.enterContext(patch("botcore.bot.transport.check_telegram_runtime"))
        self.open = self.enterContext(patch("botcore.bot.transport.urllib.request.urlopen"))
        self.transport = TelegramBotAPITransport("synthetic-ephemeral-token", send_timeout=8)

    def test_only_callback_identifies_receiver_with_or_without_buttons(self):
        markup = {"inline_keyboard": [[{"text": "查看全文", "callback_data": "lr:1"}]]}
        for keyboard in (None, markup):
            with self.subTest(keyboard=keyboard):
                self.open.reset_mock()
                self.open.return_value = BytesIO(b'{"ok":true,"result":{"ephemeral_message_id":17}}')
                receipt = self.transport.send_ephemeral_message(
                    callback_query_id="9123456789012345678", text="仅当前读者可见", reply_markup=keyboard,
                )
                self.assertIsNone(receipt)
                self.open.assert_called_once()
                request = self.open.call_args
                self.assertEqual(request.args, (f"{self.transport.base_url}/sendMessage",))
                self.assertEqual(request.kwargs["timeout"], 8)
                form = parse_qs(request.kwargs["data"].decode(), keep_blank_values=True)
                self.assertEqual(form["text"], ["仅当前读者可见"])
                self.assertEqual(form["protect_content"], ["true"])
                self.assertEqual(json.loads(form["link_preview_options"][0]), {"is_disabled": True})
                self.assertNotIn("chat_id", form)
                self.assertEqual(json.loads(form["ephemeral_message_parameters"][0]), {
                    "callback_query_id": "9123456789012345678",
                })
                if keyboard:
                    self.assertEqual(json.loads(form["reply_markup"][0]), keyboard)
                else:
                    self.assertNotIn("reply_markup", form)

    def test_replacement_is_an_opt_in_callback_reply_without_a_public_target(self):
        self.open.return_value = self._placeholder_response(text="正文")
        receipt = self.transport.send_ephemeral_message(callback_query_id="17", text="正文", replace_original=True)
        self.assertEqual(receipt, EphemeralReceipt(-100101, 42, 17))
        form = parse_qs(self.open.call_args.kwargs["data"].decode())
        self.assertNotIn("chat_id", form)
        self.assertEqual(json.loads(form["ephemeral_message_parameters"][0]), {
            "callback_query_id": "17", "replace_callback_query_message": True,
        })

    @staticmethod
    def _placeholder_response(**changes):
        return BytesIO(json.dumps({"ok": True, "result": {
            "message_id": 0, "chat": {"id": -100101, "type": "channel"},
            "receiver_user": {"id": 42, "is_bot": False}, "ephemeral_message_id": 17, **changes,
        }}).encode())

    def test_callback_without_verifiable_channel_receipt_still_succeeds(self):
        for changes in (
            {"message_id": 3}, {"message_id": False}, {"chat": {"id": -100101, "type": "group"}},
            {"chat": {"id": 42, "type": "channel"}}, {"chat": {"id": "-100101", "type": "channel"}},
            {"receiver_user": None}, {"receiver_user": {"id": 42, "is_bot": True}},
            {"receiver_user": {"id": True, "is_bot": False}}, {"receiver_user": {"id": 0, "is_bot": False}},
            {"ephemeral_message_id": True}, {"ephemeral_message_id": 0}, {"ephemeral_message_id": 2**31},
        ):
            with self.subTest(changes=changes):
                self.open.return_value = self._placeholder_response(**changes)
                self.assertIsNone(self.transport.send_ephemeral_message(callback_query_id="17", text="正文"))

    def test_delivery_deadline_spans_requests_and_resets_for_next_update(self):
        self.open.side_effect = [self._placeholder_response(), self._placeholder_response()]
        with patch("botcore.bot.transport.monotonic", side_effect=[10, 17, 21]), temporary_delivery_budget():
            self.transport.send_ephemeral_placeholder(-100101, 42, 5)
            self.assertEqual(self.open.call_args.kwargs["timeout"], 3)
            with self.assertRaises(TimeoutError):
                self.transport.edit_ephemeral_text(-100101, 42, 17, "正文")
        self.open.assert_called_once()
        self.transport.send_ephemeral_message(callback_query_id="99", text="下一条回复")
        self.assertEqual(self.open.call_args.kwargs["timeout"], 8)

    def test_automatic_body_is_only_sent_to_the_ephemeral_edit_endpoint(self):
        self.open.side_effect = [self._placeholder_response(), BytesIO(b'{"ok":true,"result":true}')]
        transport = TelegramBotAPITransport("synthetic", send_timeout=60)
        ephemeral_id = transport.send_ephemeral_placeholder(-100101, 42, 5)
        self.assertEqual(ephemeral_id, 17)
        transport.edit_ephemeral_text(-100101, 42, ephemeral_id, "仅本人可见")
        send, edit = self.open.call_args_list
        self.assertEqual(send.args, (f"{transport.base_url}/sendMessage",))
        self.assertEqual(send.kwargs["timeout"], 8)
        form = parse_qs(send.kwargs["data"].decode())
        self.assertNotIn("仅本人可见", form["text"][0])
        self.assertEqual(form["chat_id"], ["-100101"])
        self.assertEqual(form["protect_content"], ["true"])
        self.assertEqual(json.loads(form["ephemeral_message_parameters"][0]), {"receiver_user_id": 42})
        self.assertEqual(json.loads(form["reply_parameters"][0]), {
            "message_id": 5, "allow_sending_without_reply": False,
        })
        self.assertEqual(edit.args, (f"{transport.base_url}/editEphemeralMessageText",))
        self.assertEqual(edit.kwargs["timeout"], 8)
        form = parse_qs(edit.kwargs["data"].decode())
        self.assertEqual(json.loads(form.pop("link_preview_options")[0]), {"is_disabled": True})
        self.assertEqual(form, {
            "chat_id": ["-100101"], "receiver_user_id": ["42"],
            "ephemeral_message_id": ["17"], "text": ["仅本人可见"],
        })

    def test_missing_ordinary_and_mismatched_receipts_are_rejected(self):
        for changes in (
            {"chat": None}, {"chat": {"id": -100102, "type": "channel"}},
            {"receiver_user": None}, {"receiver_user": {"id": 41, "is_bot": False}},
            {"receiver_user": {"id": 42, "is_bot": True}},
            {"message_id": 10}, {"message_id": False}, {"ephemeral_message_id": None},
            {"ephemeral_message_id": True}, {"ephemeral_message_id": "17"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.open.return_value = self._placeholder_response(**changes)
                self.transport.send_ephemeral_placeholder(-100101, 42, 5)

    def test_invalid_target_or_disabled_network_is_rejected_before_delivery(self):
        for chat, user, message in ((10, 42, 5), (-10, True, 5), (-10, 0, 5), (-10, 42, False)):
            with self.subTest(chat=chat, user=user, message=message):
                with self.assertRaises(ValueError):
                    self.transport.send_ephemeral_placeholder(chat, user, message)
                with self.assertRaises(ValueError):
                    self.transport.edit_ephemeral_text(chat, user, message, "正文")
        self.network.return_value = False
        with self.assertRaises(TelegramNetworkDisabled):
            self.transport.send_ephemeral_placeholder(-100101, 42, 5)
        with self.assertRaises(TelegramNetworkDisabled):
            self.transport.edit_ephemeral_text(-100101, 42, 17, "正文")
        self.open.assert_not_called()

    def test_edit_failure_never_retries_or_uses_a_regular_message(self):
        for response, expected in (
            (BytesIO(b'{"ok":true,"result":1}'), ValueError),
            (BytesIO(b'{"ok":false,"error_code":400,"description":"private"}'), TelegramReplyRejected),
            (HTTPError(self.transport.base_url, 403, "private", None, BytesIO()), TelegramReplyRejected),
            (HTTPError(self.transport.base_url, 429, "private", None, BytesIO()), TelegramRateLimited),
            (HTTPError(self.transport.base_url, 502, "private", None, BytesIO()), HTTPError),
            (TimeoutError(), TimeoutError),
        ):
            with self.subTest(expected=expected):
                self.open.reset_mock()
                self.open.side_effect = [response]
                with self.assertRaises(expected) as error:
                    self.transport.edit_ephemeral_text(-100101, 42, 17, "正文")
                self.assertNotIn("private", str(error.exception))
                self.assertNotIn("synthetic", str(error.exception))
                self.assertNotIn("synthetic", getattr(error.exception, "url", ""))
                self.open.assert_called_once()
                self.assertTrue(self.open.call_args.args[0].endswith("/editEphemeralMessageText"))

    def test_ephemeral_timeout_preserves_shorter_limits_and_normal_message_timeout(self):
        for limit in (60, 3):
            transport = TelegramBotAPITransport("synthetic", send_timeout=limit)
            self.open.side_effect = [BytesIO(b'{"ok":true}'), BytesIO(b'{"ok":true}')]
            transport.send_ephemeral_message(callback_query_id="17", text="临时回复")
            self.assertEqual(self.open.call_args.kwargs["timeout"], min(limit, 8))
            transport.send_message(101, "普通消息")
            self.assertEqual(self.open.call_args.kwargs["timeout"], limit)

    def test_missing_callback_or_disallowed_network_never_sends(self):
        for invalid in (None, 10, "", "  "):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.transport.send_ephemeral_message(callback_query_id=invalid, text="受限正文")
        self.network.return_value = False
        with self.assertRaises(TelegramNetworkDisabled):
            self.transport.send_ephemeral_message(callback_query_id="17", text="受限正文")
        self.open.assert_not_called()

    def test_failure_never_falls_back_to_ordinary_delivery(self):
        for failure, error in (
            (HTTPError("", 400, "expired", None, BytesIO()), TelegramReplyRejected),
            (HTTPError("", 403, "forbidden", None, BytesIO()), TelegramReplyRejected),
            (HTTPError("", 429, "limited", None, BytesIO()), TelegramRateLimited),
            (TimeoutError(), TimeoutError),
        ):
            with self.subTest(error=error):
                self.open.reset_mock()
                self.open.side_effect = failure
                with self.assertRaises(error):
                    self.transport.send_ephemeral_message(callback_query_id="17", text="受限正文")
                self.open.assert_called_once()
                self.assertNotIn("chat_id", parse_qs(self.open.call_args.kwargs["data"].decode()))
