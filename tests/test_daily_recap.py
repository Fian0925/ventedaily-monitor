import csv
import io
import re
from datetime import date, datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import Mock, patch

from telebot import TeleBot

import commands
import daily_recap as recap
import database
from test_mini_app import telegram_callback, telegram_message


END = date(2026, 12, 21)
START = END - timedelta(days=1)
SAMPLES = [datetime(day.year, day.month, day.day, 17, 57, tzinfo=commands.WIB) for day in (START, END)]


def closes(first, last):
    return {stamp.date().isoformat(): {"sampled_at": stamp.astimezone(timezone.utc).isoformat(), "stocks": data}
            for stamp, data in zip(SAMPLES, (first, last)) if data}


class RecapTests(TestCase):
    def setUp(self):
        self.addCleanup(recap._closed_period.cache_clear)
        self.opening = self.enterContext(patch.object(database, "read_snapshot", return_value=None))

    def test_forward_back_and_partial_reversal(self):
        # A and B return to their starting point. C and D reverse only partially.
        opening = {"A": "Habis", "B": "Aman", "C": "Habis", "D": "Aman"}
        middle = {"A": "Aman", "B": "Habis", "C": "Aman", "D": "Habis"}
        closing = {**opening, "C": "Ready", "D": "Ready"}
        self.assertEqual(len(recap.compare(opening, middle)), 4)
        self.assertEqual(recap.compare(opening, closing), [
            recap.Change("down", "D", "-", "Aman", "Ready"),
            recap.Change("up", "C", "-", "Habis", "Ready"),
        ])
        self.assertEqual(recap.compare(opening, opening), [])

    def test_every_status_pair(self):
        for i, old in enumerate(["Habis", "Ready", "Aman"]):
            for j, new in enumerate(["Habis", "Ready", "Aman"]):
                actual = recap.compare({"X": old}, {"X": new})
                self.assertEqual([item.group for item in actual], [] if i == j else ["down" if i > j else "up"])

    def test_model_color_size_normalization_and_missing(self):
        before = {"Nirmala Bro Latte SIZE Size M": "Aman", "Nirmala Bro Latte SIZE L": "Ready",
                  "Nirmala Dad Latte SIZE M": "Ready", "Nirmala Bro Denim SIZE M": "Aman",
                  "Jaket Lama": "Aman", "(Defect) Top": "Ready"}
        after = {"nirmala  BRO Latte SIZE M": "Ready", "Nirmala Bro Latte SIZE  Size M": "Ready",
                 "Nirmala Bro Latte SIZE L": "Habis", "Nirmala Dad Latte SIZE M": "Aman",
                 "Nirmala Bro Denim SIZE M": "Aman", "Jaket Baru": "Habis", "[Defect] Top": "Habis"}
        result = recap.compare(before, after)
        self.assertEqual([(x.group, x.size) for x in result],
                         [("down", "M"), ("down", "L"), ("up", "M"), ("new", "-"), ("check", "-")])
        self.assertEqual(result[-1].after, "")

    def test_close_at_18_wib_even_on_year_boundary(self):
        cutoff = datetime(2027, 1, 1, 11, 0, tzinfo=timezone.utc)
        self.assertEqual(recap.latest_close(cutoff), date(2027, 1, 1))
        self.assertEqual(recap.latest_close(cutoff - timedelta(microseconds=1)), date(2026, 12, 31))
        self.assertEqual(recap.latest_close(cutoff + timedelta(hours=17)), date(2027, 1, 1))

    def test_pages_and_csv_include_each_variant_once(self):
        after = {f"Vente <B> & {i:04} SIZE XL": "Ready" for i in range(200)}
        after["=BAD() SIZE S"] = "Aman"
        changes = recap.compare({}, after)
        pages = recap._pages(changes)
        self.assertGreater(len(pages), 1)
        self.assertEqual(sum(t.count("Vente &lt;B&gt; &amp;") for t in pages), 200)
        for index in range(len(pages)):
            text, kb = recap.render(END, changes, SAMPLES, page=index)
            self.assertLess(len(text), 4096)
            self.assertTrue(all(len(btn.callback_data.encode()) <= 64 for row in kb.keyboard for btn in row))
        file = recap.export_csv(END, changes)
        output = list(csv.reader(io.StringIO(file.getvalue().decode("utf-8-sig"))))
        self.assertEqual(len(output), 202)
        self.assertIn("'=BAD()", [row[1] for row in output])
        self.assertEqual(len({tuple(row) for row in output}), len(output))

    def test_menu_filters_csv_and_subscription_gate(self):
        bot = TeleBot("123:offline-test", threaded=False)
        commands.register_handlers(bot)
        bot.reply_to, bot.answer_callback_query, bot.edit_message_text, bot.send_document = (Mock() for _ in range(4))
        with (
            patch.object(database, "get_user_settings", return_value={"role": "user"}) as settings,
            patch.object(recap, "latest_close", return_value=END),
            patch.object(database, "daily_stock_closes", return_value=closes(
                {"Sasmita": "Ready", "Nirmala": "Habis"}, {"Sasmita": "Habis", "Nirmala": "Ready"})) as read,
        ):
            bot.process_new_messages([telegram_message("/rekap")])
            bot.process_new_callback_query([telegram_callback(f"rekap:{END}:csv:0")])
            bot.send_document.assert_not_called()
            read.assert_not_called()
            settings.return_value = {"role": "admin"}
            bot.process_new_messages([telegram_message("/menu")])
            self.assertIn("Rekap Harian", bot.reply_to.call_args.kwargs["reply_markup"].to_json())
            bot.process_new_messages([telegram_message(commands.BTN_REKAP)])
            read.assert_called_once_with(START, END)
            self.assertIn("Sasmita", bot.reply_to.call_args.args[1])
            self.assertIn("Nirmala", bot.reply_to.call_args.args[1])
            self.assertIn("17:57", bot.reply_to.call_args.args[1])
            bot.process_new_callback_query([telegram_callback(f"rekap:{END}:down:0")])
            self.assertIn("Sasmita", bot.edit_message_text.call_args.args[0])
            self.assertNotIn("Nirmala", bot.edit_message_text.call_args.args[0])
            bot.process_new_callback_query([telegram_callback(f"rekap:{END}:csv:0")])
            bot.send_document.assert_called_once()
            bot.process_new_callback_query([telegram_callback("rekap:2026-12-22:csv:0")])
            bot.send_document.assert_called_once()
            read.assert_called_once_with(START, END)

    def test_missing_snapshot_is_not_an_empty_catalog(self):
        bot = Mock()
        with patch.object(recap, "latest_close", return_value=END), patch.object(
            database, "daily_stock_closes", return_value=closes(None, {"A": "Ready"})):
            recap.show(bot, telegram_message("/rekap"))
        text = bot.reply_to.call_args.args[1]
        self.assertIn("dua hari berturut-turut", text)
        self.assertIn("22/12/2026", text)
        self.assertNotIn("Bertambah", text)

    def test_first_evening_uses_real_sample_time_and_csv(self):
        self.opening.return_value = {"updated_at": "2026-12-21T05:08:59Z",
                                     "data": {"A SIZE M": {"stock": "Aman"}, "B": {"stock": "Ready"}}}
        with patch.object(database, "daily_stock_closes", return_value=closes(None, {"A SIZE M": "Habis", "B": "Ready"})):
            changes, samples = recap._closed_period(END)
        self.opening.assert_called_once_with("rekap-start-2026-12-21")
        self.assertEqual(changes, [recap.Change("down", "A", "M", "Aman", "Habis")])
        text, _ = recap.render(END, changes, samples)
        self.assertIn("21/12/2026  ·  12:08 – 18.00 WIB", text)
        csv_data = recap.export_csv(END, changes, samples).getvalue().decode("utf-8-sig")
        self.assertIn("21/12/2026 12:08:59", csv_data)
        self.assertNotIn("20/12/2026", csv_data)

    def test_opening_does_not_leak_to_other_days(self):
        self.opening.return_value = {"updated_at": "2026-12-20T07:00:00Z", "data": {"A": {"stock": "Aman"}}}
        with patch.object(database, "daily_stock_closes", return_value=closes(None, {"A": "Ready"})):
            with self.assertRaises(recap.MissingCloses):
                recap._closed_period(END)
        with patch.object(database, "daily_stock_closes", return_value=closes({"A": "Habis"}, {"A": "Ready"})):
            changes, samples = recap._closed_period(END)
        self.assertEqual(changes[0].before, "Habis")
        self.assertIn("20–21 Des 2026  ·  18.00 WIB", recap.render(END, changes, samples)[0])
        self.opening.assert_called_once()

    def test_initial_menu_before_six(self):
        bot = Mock()
        self.opening.return_value = {"updated_at": "2026-12-21T05:08:59Z", "data": {"A": {"stock": "Aman"}}}
        with (patch.object(database, "daily_stock_closes", return_value={}),
              patch.object(recap, "datetime", wraps=datetime) as clock):
            clock.now.return_value = datetime(2026, 12, 21, 15, tzinfo=commands.WIB)
            recap.show(bot, telegram_message("/rekap"))
        text = bot.reply_to.call_args.args[1]
        self.assertIn("12:08:59", text)
        self.assertIn("otomatis hari ini pukul 18.00 WIB", text)

    def test_evening_delivery_reuses_report_and_handles_restart(self):
        bot = Mock()
        accounts = [{"chat_id": "42", "role": "admin"},
                    {"chat_id": "43", "valid_until": "2099-01-01T00:00:00Z"},
                    {"chat_id": "44", "valid_until": "2099-01-01T00:00:00Z", "plan_type": "suspended"},
                    {"chat_id": "45", "valid_until": "2000-01-01T00:00:00Z"}]
        with (
            patch.object(database, "daily_stock_closes", return_value=closes({"A": "Habis"}, {"A": "Ready"})),
            patch.object(database, "recap_accounts", return_value=accounts),
            patch.object(database, "claim_daily_recap", side_effect=[True, True, False, False]) as claim,
            patch.object(recap.time, "sleep"),
        ):
            recap.deliver_evening(bot, END)
            recap.deliver_evening(bot, END)
        self.assertEqual([c.args[0] for c in bot.send_message.call_args_list], ["42", "43"])
        self.assertIn("Bertambah", bot.send_message.call_args.args[1])
        self.assertIn("CSV", bot.send_message.call_args.kwargs["reply_markup"].to_json())
        claim.assert_called_with("43", END)

    def test_reminder_unique_key_ignores_account_renewals(self):
        with patch.object(database.session, "post") as post:
            post.return_value.json.side_effect = [[{"chat_id": "42"}], [], [{"chat_id": "42"}]]
            self.assertTrue(database.claim_daily_recap("42", END))
            self.assertFalse(database.claim_daily_recap("42", END))
            self.assertEqual(post.call_args.kwargs["json"], {
                "chat_id": "42", "valid_until": "2026-12-22T18:00:00+07:00", "reminder_key": "daily_recap"})
            self.assertIn("ignore-duplicates", post.call_args.kwargs["headers"]["Prefer"])
            self.assertTrue(database.claim_daily_recap("42", END + timedelta(days=1)))
            self.assertEqual(post.call_args.kwargs["json"]["valid_until"], "2026-12-23T18:00:00+07:00")

    def test_retry_only_definite_rate_limit_and_deliver_no_change(self):
        bot = Mock()
        rejected = recap.apihelper.ApiTelegramException("sendMessage", None, {
            "error_code": 429, "description": "too many requests", "parameters": {"retry_after": 7}})
        bot.send_message.side_effect = [rejected, None, TimeoutError()]
        with (
            patch.object(database, "daily_stock_closes", return_value=closes({"A": "Ready"}, {"A": "Ready"})),
            patch.object(database, "recap_accounts", return_value=[{"chat_id": i, "role": "admin"} for i in (42, 43)]),
            patch.object(database, "claim_daily_recap", return_value=True),
            patch.object(recap.time, "sleep") as sleep,
        ):
            recap.deliver_evening(bot, END)
        self.assertEqual([c.args[0] for c in bot.send_message.call_args_list], [42, 42, 43])
        sleep.assert_any_call(7)
        self.assertIn("Tidak ada perbedaan", bot.send_message.call_args.args[1])

    def test_accounts_are_paginated(self):
        with patch.object(database.session, "get") as get:
            get.return_value.json.side_effect = [[{"chat_id": str(i)} for i in range(500)], [{"chat_id": "501"}]]
            self.assertEqual(len(list(database.recap_accounts())), 501)
            self.assertEqual(get.call_args.kwargs["params"]["chat_id"], "gt.499")

    def test_evening_worker_wakes_at_six_and_then_tomorrow(self):
        bot = Mock()
        start = datetime(2026, 12, 21, 17, 59, 58, tzinfo=commands.WIB)
        due = start + timedelta(seconds=4)
        with (
            patch.object(recap, "datetime", wraps=datetime) as clock,
            patch.object(recap, "deliver_evening") as deliver,
            patch.object(recap.time, "sleep", side_effect=[None, StopIteration]) as sleep,
        ):
            clock.now.side_effect = [start, start, due, due]
            with self.assertRaises(StopIteration):
                recap.run_evening_worker(bot)
        deliver.assert_called_once_with(bot, END)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [4, 86400])

    def test_mobile_layout_groups_same_transition_and_preserves_distinct_sizes(self):
        base = "(Family) Sasmita Dad Pendek Cool Mint SIZE Size "
        old = {base + "M": "Ready", base + "XL": "Ready", base + "L": "Aman"}
        new = {base + "M": "Habis", base + "XL": "Habis", base + "L": "Ready"}
        changes = recap.compare(old, new)
        text, markup = recap.render(END, changes, SAMPLES)
        self.assertNotIn("(Family)", text)
        self.assertEqual(text.count("Ready → ❌ Habis"), 1)
        self.assertIn("<b>Sasmita Dad Pendek</b> · Cool Mint  —  <s>M, XL</s>", text)
        self.assertIn("Aman → ⚠️ Ready", text)
        self.assertIn("Cool Mint  —  <b>L</b>", text)
        self.assertEqual(text.count("<blockquote>"), 2)
        self.assertNotIn("Halaman", text)
        self.assertIn("CSV", markup.to_json())
        self.assertEqual(len(recap.export_csv(END, changes).getvalue().splitlines()), 4)

    def test_different_categories_with_same_name_stay_distinguishable(self):
        rows = [recap.Change("up", f"({category}) A & B", "M", "Habis", "Ready")
                for category in ("Family", "Couple")]
        text, _ = recap.render(END, rows, SAMPLES)
        for category in ("Family", "Couple"):
            self.assertIn(f"({category}) A &amp; B", text)

    def test_long_groups_keep_balanced_html_and_no_duplicate_sizes(self):
        changes = [recap.Change("down", "Example", str(i), "Aman", "Habis") for i in range(300)]
        pages = recap._pages(changes)
        self.assertGreater(len(pages), 1)
        for page in pages:
            self.assertEqual(page.count("<blockquote>"), page.count("</blockquote>"))
            self.assertEqual(page.count("<s>"), page.count("</s>"))
            self.assertIn("Aman → ❌ Habis", page)
        sizes = [size for page in pages for labels in re.findall(r"<s>(.*?)</s>", page)
                 for size in labels.split(", ")]
        self.assertEqual(sizes, [str(i) for i in range(300)])
