import csv
import io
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
