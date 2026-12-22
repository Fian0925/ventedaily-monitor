import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from telebot import apihelper
from unittest.mock import Mock, patch

import requests

import calculator
import commands
import database
import payments

with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123:offline-test"}):
    with patch("config.TELEGRAM_BOT_TOKEN", "123:offline-test"):
        import monitor


class MonitorRegressionTests(unittest.TestCase):
    def test_health_endpoint_reports_sanitized_telegram_polling_state(self):
        client = monitor.app.test_client()
        self.assertEqual(client.get("/healthz").get_json()["telegram"]["status"], "not_started")

        fake_thread = Mock()
        fake_thread.is_alive.return_value = True
        bot = monitor.MonitorTelegramBot("123:offline-health-test")
        with patch.object(monitor, "telegram_thread", fake_thread), patch.object(monitor, "bot", bot):
            self.assertEqual(client.get("/healthz").get_json()["telegram"]["status"], "starting")
            with patch.object(apihelper, "get_me", side_effect=requests.ReadTimeout("private request details")):
                with self.assertRaises(requests.ReadTimeout):
                    bot.get_me()
            self.assertEqual(client.get("/healthz").get_json()["telegram"], {
                "status": "error", "reason": "network_error",
                "operation": "get_me", "exception": "ReadTimeout",
            })
            token_error = apihelper.ApiTelegramException("getMe", None, {
                "error_code": 401, "description": "Unauthorized",
            })
            with patch.object(apihelper, "get_me", side_effect=token_error):
                with self.assertRaises(apihelper.ApiTelegramException):
                    bot.get_me()
            self.assertEqual(client.get("/healthz").get_json()["telegram"], {
                "status": "error", "reason": "telegram_http_401",
            })
            error = apihelper.ApiTelegramException("getUpdates", None, {
                "error_code": 409, "description": "Conflict: can't use getUpdates method while webhook is active",
            })
            with patch.object(apihelper, "get_updates", side_effect=error):
                with self.assertRaises(apihelper.ApiTelegramException):
                    bot.get_updates()
            response = client.get("/healthz")
            self.assertEqual(response.get_json()["telegram"], {
                "status": "error", "reason": "webhook_active",
            })
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            with patch.object(apihelper, "get_updates", return_value=[]):
                self.assertEqual(bot.get_updates(), [])
            self.assertEqual(client.get("/healthz").get_json()["telegram"]["status"], "ready")

    def test_stock_api_failure_keeps_reseller_price_but_updates_stock(self):
        product = "(Couple) Produk Blue SIZE L"
        catalog = [{"name": product, "status": "Aman", "selling_price": 150000}]
        previous = {product: {"stock": "Habis", "harga": "Rp 100.000"}}
        with patch.object(monitor, "_fetch_paginated", side_effect=[catalog, None]):
            current = monitor.fetch_all(previous)
        self.assertEqual(current[product], {"stock": "Aman", "harga": "Rp 100.000"})
        _, count, events = monitor.compare_data(previous, current)
        self.assertEqual(count, 1)
        self.assertEqual([event["event_type"] for event in events], ["restock"])

    def test_stock_snapshot_preserves_erp_product_name_and_color(self):
        name = "(Couple) Produk Juni Beryl SIZE L"
        catalog = [{"name": name, "status": "Aman", "selling_price": 150000}]
        stock = [{"product_name": "Produk Juni", "color": "Beryl", "reseller_price": 100000}]
        with patch.object(monitor, "_fetch_paginated", side_effect=[catalog, stock, catalog, None]):
            synced = monitor.fetch_all()
            fallback = monitor.fetch_all(synced)
        self.assertEqual(synced[name]["product_name"], "Produk Juni")
        self.assertEqual(synced[name]["color"], "Beryl")
        self.assertEqual(fallback, synced)

    def test_first_reseller_price_does_not_trigger_a_price_change(self):
        old = {"Produk": {"stock": "Aman", "harga": "Rp 150.000", "catalog_price": True}}
        new = {"Produk": {"stock": "Aman", "harga": "Rp 100.000"}}
        self.assertEqual(monitor.compare_data(old, new), ([], 0, []))

    def test_snapshot_excludes_defect_status_and_defect_price_sources(self):
        name = "(Couple) Produk Blue SIZE L"
        reference = "(Couple) Produk Pink SIZE L"
        catalog = [
            {"name": name, "status": "Ready", "selling_price": 150000},
            {"name": reference, "status": "Aman", "selling_price": 150000},
            {"name": "(Couple) Produk Blue SIZE M", "status": "Defect", "selling_price": 110000},
            {"name": "(Couple) [Defect] Produk Blue SIZE XL", "status": "Ready", "selling_price": 110000},
        ]
        stock = [
            {"product_name": "Produk", "color": "Blue", "reseller_price": 100000},
            {"product_name": "[Defect] Produk", "color": "Blue", "reseller_price": 120000},
            {"product_name": "Produk", "color": "Pink", "reseller_price": 110000, "status": "Defect"},
        ]
        with patch.object(monitor, "_fetch_paginated", side_effect=[catalog, stock]):
            snapshot = monitor.fetch_all()
        self.assertEqual(set(snapshot), {name, reference})
        self.assertEqual(snapshot[name]["harga"], "Rp 100.000")
        self.assertTrue(snapshot[reference]["catalog_price"])
        self.assertEqual(snapshot[reference]["harga"], "Rp 150.000")

    def test_all_events_are_saved_before_broadcast(self):
        old = {f"Produk {i}": {"stock": "Habis", "harga": "Rp 10.000"} for i in range(101)}
        new = {name: dict(item, stock="Aman") for name, item in old.items()}
        with (
            patch.object(database, "read_snapshot", return_value={"data": old, "updated_at": "v1"}),
            patch.object(monitor, "fetch_all", return_value=new),
            patch.object(database, "save_snapshot", return_value=False) as save,
            patch.object(monitor, "broadcast_telegram_message") as broadcast,
        ):
            monitor.job()
        snapshot, version, events = save.call_args.args
        self.assertEqual(snapshot, new)
        self.assertEqual(version, "v1")
        self.assertEqual(len(events), 101)
        broadcast.assert_not_called()

    def test_reminder_writes_only_marker_for_original_expiry(self):
        until = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
        user = {"chat_id": "42", "valid_until": until, "reminder_sent": "1_day"}
        with (
            patch.object(database, "get_all_users", return_value=[user]),
            patch.object(monitor.bot, "send_message"),
            patch.object(database.session, "patch") as write,
        ):
            monitor.check_expirations_job()
        self.assertEqual(write.call_args.kwargs["json"], {"reminder_sent": "1_hour"})
        self.assertEqual(write.call_args.kwargs["params"]["valid_until"], f"eq.{until}")
        self.assertEqual(write.call_args.kwargs["params"]["reminder_sent"], "eq.1_day")

    def test_numeric_backup_can_be_searched_by_product_name(self):
        with patch.object(database, "load_snapshot", return_value=None):
            data = database.load_catalog_snapshot()
            name = next(name for name, row in data.items() if row["stock"] == "Aman")
            self.assertFalse(name.isdigit())
            bot = Mock()
            commands._run_search(bot, 42, name)
            self.assertIn("Hasil Pencarian", bot.send_message.call_args.args[1])
            with monitor.app.test_client() as client:
                self.assertIn(name, client.get("/api/data").get_json())


class CommandRegressionTests(unittest.TestCase):
    def test_stock_search_handles_nonadjacent_terms_and_exact_size_across_tools(self):
        stock = {
            "(Family) Nirmala Dad Latte SIZE Size L": {"stock": "Ready", "harga": "Rp 120.000"},
            "(Family) Nirmala Dad Latte SIZE Size XL": {"stock": "Aman", "harga": "Rp 140.000"},
            "(Family) Nirmala Dad Black SIZE Size L": {"stock": "Aman", "harga": "Rp 120.000"},
            "(Family) Nirmala Bro Latte SIZE Size L": {"stock": "Aman", "harga": "Rp 95.000"},
            "(Family) Nirmala Sis Latte SIZE Size L": {"stock": "Habis", "harga": "Rp 95.000"},
            "(Defect) Nirmala Dad Latte SIZE Size L": {"stock": "Ready", "harga": "Rp 75.000"},
        }
        with (
            patch.object(database, "load_snapshot", return_value=stock),
            patch.object(database, "get_user_settings", return_value={"markup_value": 20}),
        ):
            bot = Mock()
            commands._run_search(bot, 42, "nirmala Latte")
            text = bot.send_message.call_args.args[1]
            self.assertIn("Nirmala Dad</b>", text)
            self.assertIn("Nirmala Bro</b>", text)
            self.assertNotIn("Black", text)
            self.assertIn("Nirmala Sis", text)
            self.assertNotIn("Defect", text)
            self.assertIn("3/4 varian tersedia", text)
            self.assertIn("<code>Latte :</code> L⚠️", text)
            self.assertIn("<code>Latte :</code> <s>L</s>❌", text)
            for command in (commands._run_search, commands._run_katalog, commands._run_hitung):
                with self.subTest(command=command.__name__):
                    bot = Mock()
                    command(bot, 42, "L  Latte, NIRMALA dad")
                    text = bot.send_message.call_args.args[1]
                    self.assertIn("Nirmala Dad", text)
                    for other in ("Bro", "Sis", "Black", "XL", "140.000", "Defect"):
                        self.assertNotIn(other, text)

    def test_dynamic_color_keeps_its_whole_label_and_public_snapshot_format(self):
        name = "(Family) Nirmala Dad Warm Latte SIZE Size L"
        item = {"stock": "Ready", "harga": "Rp 120.000", "color": "Warm Latte"}
        with patch.object(database, "load_snapshot", return_value={name: item}):
            self.assertNotIn("color", database.load_catalog_snapshot()[name])
            bot = Mock()
            commands._run_search(bot, 42, "nirmala latte")
            self.assertIn("<code>Warm Latte :</code> L⚠️", bot.send_message.call_args.args[1])

    def test_stock_search_aligns_colors_and_orders_mixed_sizes_even_when_sold_out(self):
        stock = {
            f"(Family) Nirmala Dad {color} SIZE Size {size}": {"stock": status, "harga": "Rp 120.000"}
            for color, sizes in {
                "Black": {"XL": "Aman", "M": "Ready", "L": "Habis"},
                "Espresso": {"L": "Ready", "XL": "Habis", "M": "Aman"},
                "Latte": {"L": "Habis", "M": "Habis", "XL": "Habis"},
            }.items() for size, status in sizes.items()
        }
        stock["(Defect Sale) Nirmala Dad Red SIZE Size S"] = {"stock": "Habis", "harga": "Rp 30.000"}
        with patch.object(database, "load_snapshot", return_value=stock):
            bot = Mock()
            commands._run_search(bot, 42, "nirmala dad")
            text = bot.send_message.call_args.args[1]
            self.assertIn("4/9 varian tersedia", text)
            self.assertNotIn("Defect", text)
            self.assertIn("<code>Black    :</code> M⚠️ <s>L</s>❌ XL✅", text)
            self.assertIn("<code>Espresso :</code> M✅ L⚠️ <s>XL</s>❌", text)
            self.assertIn("<code>Latte    :</code> <s>M</s>❌ <s>L</s>❌ <s>XL</s>❌", text)
            commands._run_search(bot, 42, "nirmala latte")
            text = bot.send_message.call_args.args[1]
            self.assertIn("0/3 varian tersedia", text)
            self.assertIn("<s>M</s>❌ <s>L</s>❌ <s>XL</s>❌", text)
            self.assertEqual(bot.send_message.call_args.kwargs["parse_mode"], "HTML")
            self.assertEqual(bot.send_message.call_args.kwargs["reply_markup"].keyboard[0][0].callback_data,
                             "qhitung:nirmala latte")

    def test_search_and_catalog_keep_each_variants_price(self):
        stock = {
            "Produk Blue SIZE L": {"stock": "Aman", "harga": "Rp 100.000"},
            "Produk Red SIZE L": {"stock": "Aman", "harga": "Rp 150.000"},
        }
        with (
            patch.object(database, "load_catalog_snapshot", return_value=stock),
            patch.object(database, "get_user_settings", return_value={}),
            patch.object(commands.config, "BIAYA_TAMBAHAN", 0),
        ):
            for command in (commands._run_search, commands._run_katalog):
                with self.subTest(command=command.__name__):
                    bot = Mock()
                    command(bot, 42, "produk")
                    text = bot.send_message.call_args_list[0].args[1]
                    self.assertLess(text.index("100.000"), text.index("Blue"))
                    self.assertLess(text.index("Blue"), text.index("150.000"))
                    self.assertLess(text.index("150.000"), text.index("Red"))

    def test_trial_parses_equivalent_timestamps_and_reports_write_failure(self):
        settings = {"plan_type": "none", "valid_until": "2000-01-01T00:00:00+00:00"}
        self.assertTrue(commands._can_use_trial(settings))
        self.assertFalse(commands._can_use_trial(dict(settings, plan_type="suspended")))
        bot = Mock()
        with (
            patch.object(database, "get_user_settings", return_value=settings),
            patch.object(database, "activate_trial", side_effect=requests.Timeout),
        ):
            commands._activate_trial_for_user(bot, 42)
        self.assertIn("gagal", bot.send_message.call_args.args[1])

    def test_rupiah_profit_accepts_dot_and_comma_grouping(self):
        message = SimpleNamespace(chat=SimpleNamespace(id=42))
        for value in ("30000", "30,000", "30.000"):
            with self.subTest(value=value):
                self.assertEqual(calculator.parse_profit(value), ("nominal", 30000))
                with patch.object(database, "set_user_markup", return_value=True) as save:
                    commands._save_profit_setting(Mock(), message, value)
                save.assert_called_once_with(42, "nominal", 30000)

        self.assertEqual(calculator.parse_profit("Rp 30.000"), ("nominal", 30000))
        self.assertEqual(calculator.parse_profit("1,234,567"), ("nominal", 1234567))
        self.assertEqual(calculator.parse_profit("12,5%"), ("percent", 12.5))
        for invalid in ("30,00", "1,234.567", "nan%"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                calculator.parse_profit(invalid)

    def test_hitung_keeps_each_size_price_under_one_model(self):
        stock = {
            "(Family) Nirmala Dad Latte SIZE Size M": {"stock": "Aman", "harga": "Rp 100.000"},
            "(Family) Nirmala Dad Latte SIZE Size XL": {"stock": "Ready", "harga": "Rp 120.000"},
            "(Family) Nirmala Bro Latte SIZE Size XL": {"stock": "Ready", "harga": "Rp 90.000"},
        }
        with (
            patch.object(database, "load_snapshot", return_value=stock),
            patch.object(database, "get_user_settings", return_value={"admin_fee": 0}),
            patch.object(commands.config, "BIAYA_TAMBAHAN", 0),
        ):
            bot = Mock()
            commands._run_hitung(bot, 42, "nirmala dad 10%")
            result = bot.send_message.call_args.args[1]
            self.assertEqual(result.count("<b>Nirmala Dad</b>"), 1)
            self.assertIn("Latte M\n🏷️ <b>HARGA JUAL  Rp 110.000</b>", result)
            self.assertIn("Latte XL\n🏷️ <b>HARGA JUAL  Rp 132.000</b>", result)
            self.assertNotIn("Nirmala Bro", result)
            self.assertNotIn("Perbandingan marketplace", result)
            commands._run_hitung(bot, 42, "nirmala dad XL 10%")
            self.assertIn("Perbandingan marketplace", bot.send_message.call_args.args[1])

    def test_color_suggestions_distinguish_missing_from_sold_out(self):
        stock = {
            "(Family) Sasmita Bro Baby Blue SIZE Size L": {"stock": "Ready", "harga": "Rp 100.000"},
            "(Family) Sasmita Bro Cool Mint SIZE Size L": {"stock": "Habis", "harga": "Rp 100.000"},
            "(Family) Sasmita Dad Purple SIZE Size M": {"stock": "Aman", "harga": "Rp 120.000"},
            "(Family) Sasmita Mom Denim SIZE Size L": {"stock": "Habis", "harga": "Rp 110.000"},
            "(Family) Nirmala Dad Latte SIZE Size L": {"stock": "Ready", "harga": "Rp 120.000"},
        }
        with patch.object(database, "load_snapshot", return_value=stock):
            bot = Mock()
            commands._run_search(bot, 42, "sasmita latte yang ready apa saja")
            text = bot.send_message.call_args.args[1]
            self.assertIn("tidak ditemukan di katalog", text)
            self.assertIn("Baby Blue · Purple", text)
            self.assertNotIn("Denim", text)
            commands._run_search(bot, 42, "Sasmita Bro Cool Mint yg masih tersedia?")
            text = bot.send_message.call_args.args[1]
            self.assertIn("sedang habis", text)
            self.assertIn("Baby Blue", text)
            self.assertNotIn("Purple", text)
            commands._run_search(bot, 42, "baby blue sasmita l ready")
            self.assertIn("Baby Blue :</code> L⚠️", bot.send_message.call_args.args[1])

    def test_long_prices_keep_each_detail_quote_whole(self):
        stock = {f"(Family) Koleksi Model{i} Latte SIZE M": {"harga": "Rp 95.000", "stock": "Aman"}
                 for i in range(40)}
        with (
            patch.object(database, "load_snapshot", return_value=stock),
            patch.object(database, "get_user_settings", return_value={}),
        ):
            bot = Mock()
            commands._run_hitung(bot, 42, "koleksi")
            messages = [call.args[1] for call in bot.send_message.call_args_list]
            self.assertGreater(len(messages), 1)
            self.assertEqual(sum(m.count("🏷️") for m in messages), 40)
            for msg in messages:
                self.assertLessEqual(len(msg), 4000)
                self.assertEqual(msg.count("<blockquote>"), msg.count("</blockquote>"))
                self.assertEqual(msg.count("🏷️"), msg.count("</blockquote>"))

    def test_hitung_accepts_each_rupiah_format(self):
        stock = {"Produk SIZE L": {"stock": "Aman", "harga": "Rp 100.000"}}
        with (
            patch.object(database, "load_catalog_snapshot", return_value=stock),
            patch.object(database, "get_user_settings", return_value={}),
        ):
            for value in ("30000", "30,000", "30.000"):
                with self.subTest(value=value):
                    bot = Mock()
                    commands._run_hitung(bot, 42, f"produk {value}")
                    self.assertIn("Target Profit: <b>Rp 30.000</b>", bot.send_message.call_args.args[1])

    def test_history_reads_all_pages(self):
        pages = []
        for items in ([{"id": 3}, {"id": 2}], [{"id": 1}], []):
            response = Mock()
            response.json.return_value = items
            pages.append(response)
        with patch.object(database.session, "get", side_effect=pages) as query:
            self.assertEqual([event["id"] for event in database.get_events("restock")], [3, 2, 1])
        self.assertEqual([call.kwargs["params"][-1] for call in query.call_args_list],
                         [("offset", 0), ("offset", 2), ("offset", 3)])


class PaymentRegressionTests(unittest.TestCase):
    def test_payment_approval_uses_single_transaction(self):
        with patch.object(database, "call_rpc", return_value={"status": "paid"}) as rpc:
            self.assertEqual(payments.approve_payment("TEST", 42), {"status": "paid"})
        rpc.assert_called_once_with("approve_monitor_payment", {
            "p_invoice": "TEST", "p_admin_id": "42", "p_bonus_days": payments.config.REFERRAL_BONUS_DAYS,
        })

    def test_admin_notification_can_retry_after_telegram_failure(self):
        row = {"invoice": "TEST"}
        with patch.object(payments, "_patch", side_effect=[[row], [], [row], [], []]) as write:
            with patch.object(payments, "_notify_admin", side_effect=[TimeoutError, None]) as notify:
                bot = Mock()
                with self.assertRaises(TimeoutError):
                    payments._notify_admin_once(bot, "TEST")
                payments._notify_admin_once(bot, "TEST")
                payments._notify_admin_once(bot, "TEST")
        self.assertEqual(notify.call_count, 2)
        self.assertEqual(write.call_args_list[1].args[1], {"admin_notify_claimed_at": None})
        self.assertIn("admin_notified_at", write.call_args_list[3].args[1])


class StockTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(monitor, "_last_stock_warning", None))
        self.sleep = self.enterContext(patch.object(database.time, "sleep"))
        self.admin = self.enterContext(patch.object(monitor, "send_admin_message"))
        self.broadcast = self.enterContext(patch.object(monitor, "broadcast_telegram_message"))
        self.old = {"Test SIZE M": {"stock": "Aman", "harga": "Rp 10.000"}}
        self.new = {"Test SIZE M": {"stock": "Habis", "harga": "Rp 10.000"}}
        self.enterContext(patch.object(monitor, "fetch_all", return_value=self.new))
        self.read = self.enterContext(patch.object(database.session, "get"))
        self.read.return_value.json.return_value = [{"data": self.old, "updated_at": "v1"}]
        self.write = self.enterContext(patch.object(database.session, "post"))

    def test_retry_with_original_version_only_broadcasts_on_confirmed_save(self):
        success = Mock()
        success.json.return_value = True
        self.write.side_effect = [requests.ReadTimeout("secret host"), success]
        monitor.job()
        self.assertEqual(self.write.call_count, 2)
        self.assertEqual(self.write.call_args_list[0], self.write.call_args_list[1])
        self.assertEqual(self.write.call_args.kwargs["json"]["p_expected_updated_at"], "v1")
        self.broadcast.assert_called_once()
        self.assertNotIn("secret host", str(self.admin.call_args_list))

    def test_response_lost_after_commit_cannot_duplicate_alerts(self):
        stale = Mock()
        stale.json.return_value = False
        self.write.side_effect = [requests.ReadTimeout(), stale]
        monitor.job()
        self.assertEqual(self.write.call_count, 2)
        self.broadcast.assert_not_called()
        self.admin.assert_not_called()

    def test_outage_alert_is_sanitized_throttled_and_resets_on_success(self):
        self.read.side_effect = requests.ReadTimeout("HTTPSConnectionPool secret host")
        monitor.job()
        monitor.job()
        self.assertEqual(self.read.call_count, 4)
        self.admin.assert_called_once()
        text = self.admin.call_args.args[0]
        self.assertIn("/status", text)
        self.assertNotIn("secret host", text)
        self.write.assert_not_called()
        self.read.side_effect = None
        self.write.return_value.json.return_value = False
        monitor.job()
        self.write.side_effect = requests.ReadTimeout("secret host")
        monitor.job()
        self.assertEqual(self.admin.call_count, 2)
        self.broadcast.assert_not_called()

    def test_payments_and_non_transient_rejections_are_not_replayed(self):
        self.write.side_effect = requests.ReadTimeout("secret host")
        with self.assertRaises(requests.ConnectionError) as caught:
            database.call_rpc("approve_monitor_payment", {})
        self.assertNotIn("secret host", str(caught.exception))
        self.write.assert_called_once()
        forbidden = requests.Response()
        forbidden.status_code = 403
        self.read.return_value = forbidden
        with self.assertRaises(requests.HTTPError):
            database.read_snapshot()
        self.read.assert_called_once()


if __name__ == "__main__":
    unittest.main()
