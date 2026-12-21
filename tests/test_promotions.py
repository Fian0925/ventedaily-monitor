from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import Mock, patch

from telebot import TeleBot

import commands
import database
import payments
from test_mini_app import telegram_callback, telegram_message


class PromotionTests(TestCase):
    def setUp(self):
        self.plan = dict(code="pro30", name="Pro 30", duration_days=30, price=25000, is_active=True,
                         promo_id=None, promo_state="none", updated_at="2026-01-01T00:00:00+00:00")
        self.bot = TeleBot("123:offline-test", threaded=False)
        with patch.object(payments, "_set_command_menu"):
            payments.register_handlers(self.bot)
        commands.register_handlers(self.bot)
        self.bot.reply_to = Mock(side_effect=lambda message, *args, **kwargs: message)
        self.bot.answer_callback_query = Mock()
        self.bot.edit_message_reply_markup = Mock()
        self.bot.send_message = Mock()
        self.bot.send_photo = Mock()
        self.enterContext(patch.object(payments, "ADMIN_CHAT_ID", "42"))
        self.enterContext(patch.object(database, "get_user_settings", return_value={"role": "user"}))
        self.offers = self.enterContext(patch.object(payments, "plan_offers", side_effect=lambda *a: [self.plan.copy()]))
        self.write = self.enterContext(patch.object(payments, "_patch", return_value=[self.plan]))

    def click(self, data, user=42):
        self.bot.process_new_callback_query([telegram_callback(data, user_id=user)])

    def send(self, value):
        self.bot.process_new_messages([telegram_message(value)])

    def first_button(self):
        return self.bot.reply_to.call_args.kwargs["reply_markup"].keyboard[0][0].callback_data

    def test_admin_create_validate_confirm_once(self):
        self.send(commands.BTN_ADMIN)
        self.assertIn("Kelola Promo", self.bot.reply_to.call_args.kwargs["reply_markup"].to_json())
        self.send(commands.BTN_ADMIN_PROMOS)
        self.click(self.first_button())
        self.click(self.first_button())
        self.click("adm:promonew:pro30")
        self.send("25.000")
        self.assertIn("1/4", self.bot.reply_to.call_args.args[1])
        self.send("15,000")
        self.send("30/12/2099")
        self.send("29/12/2099")
        self.assertIn("3/4", self.bot.reply_to.call_args.args[1])
        self.send("31/12/2099")
        self.send("4")
        confirm = self.first_button()
        self.click(confirm, user=99)
        self.write.assert_not_called()
        self.click(confirm)
        self.click(confirm)
        self.write.assert_called_once()
        path, changes = self.write.call_args.args
        self.assertIn("updated_at=eq.", path)
        self.assertTrue(changes["promo_new_only"])
        self.assertTrue(changes["promo_enabled"])
        self.assertEqual(changes["promo_end"], "2100-01-01T00:00:00+07:00")
        self.assertEqual(changes["promo_price"], 15000)
        self.assertEqual(changes["promo_quota"], 4)
        self.assertNotIn("price", changes)

    def active(self):
        self.plan.update(promo_id="012345abcdef", promo_price=15000, promo_quota=5, promo_used=2,
                         promo_paid=1, promo_enabled=True, promo_new_only=False, promo_state="active",
                         promo_start="2099-01-01T00:00:00+07:00", promo_end="2099-02-01T00:00:00+07:00")

    def test_edit_preserves_counter_and_pause_preserves_price(self):
        self.active()
        self.click("adm:promoall:pro30")
        for value in ("Rp 17.000", "-", "-", "0"):
            self.send(value)
        self.click(self.first_button())
        payload = self.write.call_args.args[1]
        self.assertEqual(payload["promo_id"], self.plan["promo_id"])
        self.assertIsNone(payload["promo_quota"])
        self.assertEqual(payload["promo_price"], 17000)
        self.click("adm:promooff:pro30")
        self.click(self.first_button())
        payload = self.write.call_args.args[1]
        self.assertFalse(payload["promo_enabled"])
        self.assertNotIn("promo_price", payload)

    def test_private_billing_only(self):
        with patch.object(payments, "ADMIN_CHAT_ID", "99"):
            self.click("adm:promos:0")
            self.send(commands.BTN_ADMIN_PROMOS)
        self.bot.process_new_messages([telegram_message(commands.BTN_ADMIN_PROMOS, "group")])
        self.offers.assert_not_called()
        self.write.assert_not_called()

    def test_menu_and_stale_quote(self):
        self.active()
        payments._send_plans_menu(self.bot, 42)
        sent = self.bot.send_message.call_args
        self.assertIn("<s>Rp25.000</s>", sent.args[1])
        self.assertIn("Hemat Rp10.000", sent.args[1])
        self.assertIn("31/01/2099 23:59 WIB", sent.args[1])
        quote = sent.kwargs["reply_markup"].keyboard[0][0].callback_data
        self.assertEqual(quote, "plan:pro30:15000:30:012345abcdef")
        self.plan["promo_state"] = "full"
        with patch.object(database, "call_rpc", return_value={"error": "changed"}) as rpc:
            self.click(quote)
            self.assertEqual(rpc.call_args.args[1]["p_amount"], 15000)
        self.bot.send_photo.assert_not_called()
        self.assertNotIn("Rp15.000", self.bot.send_message.call_args.args[1])
        self.assertIn("Rp25.000", self.bot.send_message.call_args.args[1])

    def test_qris_uses_saved_price_and_expiry_only_before_submission(self):
        tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
        bill = dict(invoice="VD123", chat_id="42", plan_name="Pro", duration_days=30,
                    status="pending", promo_id="012345abcdef", normal_price=25000, amount=15000,
                    promo_expires_at=tomorrow.isoformat())
        with patch.object(payments, "QRIS_STATIC_PAYLOAD", "fixture"), patch.object(
            payments, "build_amount_qris", return_value="test") as qr:
            payments._show_qris(self.bot, 42, bill)
            qr.assert_called_once_with("fixture", 15000)
        self.assertIn("konfirmasi sebelum", self.bot.send_photo.call_args.kwargs["caption"])
        bill["promo_expires_at"] = (tomorrow - timedelta(days=2)).isoformat()
        with patch.object(payments, "_get", return_value=[bill]):
            self.click("pay_submit:VD123")
            self.write.assert_not_called()
            self.assertIsNone(payments.latest_open_payment(42))
            self.assertEqual(payments.get_payment("VD123")["status"], "expired")
            bill["status"] = "waiting_verification"
            self.assertEqual(payments.get_payment("VD123")["status"], "waiting_verification")

    def test_normal_checkout_and_legacy_button_refresh(self):
        with patch.object(database, "call_rpc", return_value={"status": "pending"}) as rpc, \
                patch.object(payments, "_show_qris") as show:
            self.click("plan:pro30")
            rpc.assert_not_called()
            quote = self.bot.send_message.call_args.kwargs["reply_markup"].keyboard[0][0].callback_data
            self.click(quote)
            self.assertEqual(rpc.call_args.args[1]["p_amount"], 25000)
            self.assertIsNone(rpc.call_args.args[1]["p_promo_id"])
            show.assert_called_once()

    def test_confirmation_after_edit_conflict(self):
        self.active()
        self.write.return_value = []
        self.click("adm:promooff:pro30")
        self.click(self.first_button())
        self.assertIn("sudah berubah", self.bot.reply_to.call_args.args[1])
