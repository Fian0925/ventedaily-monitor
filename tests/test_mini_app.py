import hashlib
import hmac
import json
import os
import runpy
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlencode

import requests
from flask import Flask
from telebot import TeleBot, apihelper, types

import config
import database
import mini_app
import payments


def init_data(user_id=42, auth_date=None):
    fields = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "user": json.dumps({"id": user_id, "first_name": "Ayu"}),
    }
    message = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    signing_key = hmac.digest(b"WebAppData", config.TELEGRAM_BOT_TOKEN.encode(), "sha256")
    fields["hash"] = hmac.new(signing_key, message.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def telegram_message(text, chat_type="private"):
    return types.Message.de_json({
        "message_id": 1,
        "date": int(time.time()),
        "chat": {"id": 42, "type": chat_type},
        "from": {"id": 42, "first_name": "Ayu", "is_bot": False},
        "text": text,
    })


def telegram_callback(data, *, user_id=42):
    return SimpleNamespace(
        id="fixture", data=data, from_user=SimpleNamespace(id=user_id),
        message=telegram_message("Menu"),
    )


class MiniAppTests(unittest.TestCase):
    def setUp(self):
        app = Flask(mini_app.__name__)
        app.register_blueprint(mini_app.mini_app)
        self.client = app.test_client()
        self.headers = {"Authorization": f"tma {init_data()}"}
        self.snapshot = {
            "updated_at": "2026-11-19T14:00:00Z",
            "data": {
                "Produk Navy SIZE Size L": {"stock": "Aman", "harga": "Rp 100.000"},
                "Produk Navy SIZE XL": {"stock": "Habis", "harga": "Rp 100.000"},
            },
        }

    def test_demo_shell_loads_without_a_telegram_session(self):
        page = self.client.get("/mini/")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Pantauan", page.data)
        self.assertIn(b"dashboard.js", page.data)
        self.assertIn(b'aria-label="Produk"', page.data)
        self.assertIn(b'id="category"', page.data)

    def test_require_signed_recent_telegram_data(self):
        old = init_data(auth_date=int(time.time()) - 7200)
        current = init_data()
        tampered = current.replace("Ayu", "Rani")
        duplicates = current + "&auth_date=" + str(int(time.time()))
        with patch.object(database, "get_user_settings") as settings:
            for value in ("", old, tampered, duplicates):
                with self.subTest(value=value):
                    result = self.client.get("/mini/api/dashboard", headers={"Authorization": f"tma {value}"})
                    self.assertEqual(result.status_code, 401)
            settings.assert_not_called()

    def test_expired_subscription_does_not_load_stock(self):
        with (
            patch.object(database, "get_user_settings", return_value={}),
            patch.object(database, "read_snapshot") as snapshot,
        ):
            result = self.client.get("/mini/api/dashboard", headers=self.headers)
        self.assertEqual(result.status_code, 403)
        snapshot.assert_not_called()

    def test_dashboard_lists_snapshot_and_current_users_watchlist(self):
        watch = {"product_name": "Produk Navy SIZE Size L", "last_restock": "2026-11-19T12:00:00Z"}
        with (
            patch.object(database, "get_user_settings", return_value={"role": "admin"}),
            patch.object(database, "read_snapshot", return_value=self.snapshot),
            patch.object(database, "call_rpc", return_value=[watch]) as rpc,
        ):
            response = self.client.get("/mini/api/dashboard", headers=self.headers)
        data = response.get_json()
        product = data["watchlist"][0]["product"]
        self.assertEqual((product["name"], product["color"], product["size"]), ("Produk", "Navy", "L"))
        self.assertEqual(data["products"][1]["stock"], "Habis")
        self.assertIn("no-store", response.headers["Cache-Control"])
        rpc.assert_called_once_with("get_mini_watchlist", {"p_chat_id": "42"})

    def test_product_details_group_legacy_colors_and_prefer_erp_metadata(self):
        legacy = mini_app.product_details("(Glamloc) Arfina Set Rok Taupe ALL SIZE", {})
        self.assertEqual(
            (legacy["name"], legacy["color"], legacy["size"], legacy["category"]),
            ("Arfina Set Rok", "Taupe", "ALL SIZE", "Glamloc"),
        )
        self.assertEqual(mini_app.product_details("(Tunik Brukat) Ayu Navy SIZE M", {})["category"], "Tunik Brukat")
        self.assertEqual(mini_app.product_details("Ayu Navy SIZE M", {})["category"], "")
        synced = mini_app.product_details("Produk Juni Beryl SIZE L", {
            "product_name": "Produk Juni",
            "color": "Beryl",
        })
        self.assertEqual((synced["name"], synced["color"], synced["size"]), ("Produk Juni", "Beryl", "L"))

    def test_watchlist_mutations_use_the_signed_chat_id(self):
        product = "Produk Navy SIZE Size L"
        with (
            patch.object(database, "get_user_settings", return_value={"role": "admin"}),
            patch.object(database, "read_snapshot", return_value=self.snapshot),
            patch.object(database, "call_rpc", return_value=None) as rpc,
        ):
            added = self.client.post("/mini/api/watchlist", headers=self.headers, json={
                "product": product, "chat_id": "999",
            })
            self.assertEqual(added.get_json(), {"last_restock": None})
            rpc.assert_called_once_with("set_mini_watch", {
                "p_chat_id": "42", "p_product_name": product, "p_enabled": True,
            })
            rpc.reset_mock()
            removed = self.client.delete("/mini/api/watchlist", headers=self.headers, json={"product": product})
            self.assertEqual(removed.status_code, 204)
            rpc.assert_called_once_with("set_mini_watch", {
                "p_chat_id": "42", "p_product_name": product, "p_enabled": False,
            })

    def test_catalog_uses_saved_markup_and_checks_live_availability(self):
        settings = {"role": "admin", "markup_type": "nominal", "markup_value": 30000, "admin_fee": 0}
        with (
            patch.object(database, "get_user_settings", return_value=settings),
            patch.object(database, "read_snapshot", return_value=self.snapshot),
        ):
            ready = self.client.post("/mini/api/catalog", headers=self.headers, json={"products": ["Produk Navy SIZE Size L"]})
            sold_out = self.client.post("/mini/api/catalog", headers=self.headers, json={"products": ["Produk Navy SIZE XL"]})
        self.assertEqual(ready.status_code, 200)
        self.assertIn("Rp 131.300", ready.get_json()["text"])
        self.assertFalse(ready.get_json()["zero_profit"])
        self.assertEqual(sold_out.status_code, 409)

    def test_product_prices_use_each_accounts_settings_and_match_catalog(self):
        product = "Produk Navy SIZE Size L"
        reference = "Produk Beige SIZE M"
        self.snapshot["data"][reference] = {"stock": "Ready", "harga": "Rp 170.000", "catalog_price": True}
        accounts = {
            "42": {"role": "admin", "markup_type": "nominal", "markup_value": 30000, "admin_fee": 0},
            "99": {"role": "admin", "marketplace": "tokopedia", "markup_type": "nominal",
                   "markup_value": 15000, "admin_fee": 5},
        }
        with (
            patch.object(database, "get_user_settings", side_effect=accounts.__getitem__),
            patch.object(database, "read_snapshot", return_value=self.snapshot),
            patch.object(database, "call_rpc", return_value=[]),
        ):
            for user_id, price, fee, profit in ((42, 131300, 0, 30050), (99, 122400, 6120, 15030)):
                with self.subTest(user=user_id):
                    headers = {"Authorization": f"tma {init_data(user_id=user_id)}"}
                    dashboard = self.client.get("/mini/api/dashboard", headers=headers).get_json()
                    variants = {item["id"]: item for item in dashboard["products"]}
                    self.assertEqual(variants[product]["selling_price"], price)
                    self.assertEqual(variants[product]["price_source"], "reseller")
                    self.assertEqual(variants[reference]["price_source"], "catalog")
                    self.assertIsNone(variants[reference]["selling_price"])
                    self.assertEqual(set(dashboard["price_quotes"]), {"Rp 100.000"})
                    quote = dashboard["price_quotes"]["Rp 100.000"]
                    self.assertEqual((quote["harga_jual"], quote["admin_fee"], quote["actual_profit"]), (price, fee, profit))
                    self.assertEqual((quote["modal_vente"], quote["biaya_tambahan"]), (100000, config.BIAYA_TAMBAHAN))
                    catalog = self.client.post("/mini/api/catalog", headers=headers, json={
                        "products": [product, reference],
                    }).get_json()
                    self.assertIn(f"Rp {price:,}".replace(",", "."), catalog["text"])
                    self.assertIn("Tanya harga", catalog["text"])
                    self.assertNotIn("Rp 170.000", catalog["text"])

    def test_defect_variants_are_hidden_and_cannot_be_added(self):
        removed = {
            "[DEFECT] Produk Lime SIZE L": {"stock": "Aman", "harga": "Rp 75.000"},
            "Produk Lime SIZE XL": {"stock": " dEfEcT ", "harga": "Rp 75.000"},
            "Produk Pink SIZE M": {"stock": "Ready", "product_name": "(Defect) Produk", "harga": "Rp 75.000"},
        }
        self.snapshot["data"].update(removed)
        with (
            patch.object(database, "get_user_settings", return_value={"role": "admin"}),
            patch.object(database, "read_snapshot", return_value=self.snapshot),
            patch.object(database, "call_rpc", return_value=[{"product_name": name} for name in removed]),
        ):
            response = self.client.get("/mini/api/dashboard", headers=self.headers).get_json()
            self.assertEqual({item["stock"] for item in response["products"]}, {"Aman", "Habis"})
            self.assertEqual(response["watchlist"], [])
            for name in removed:
                with self.subTest(variant=name):
                    watch = self.client.post("/mini/api/watchlist", headers=self.headers, json={"product": name})
                    catalog = self.client.post("/mini/api/catalog", headers=self.headers, json={"products": [name]})
                    self.assertEqual(watch.status_code, 404)
                    self.assertEqual(catalog.status_code, 409)

    def test_pricing_settings_use_the_signed_user_and_keep_accounts_separate(self):
        accounts = {
            "42": {"role": "admin", "marketplace": "shopee", "markup_type": "nominal", "markup_value": 30000.0},
            "99": {"role": "admin", "marketplace": "lazada", "markup_value": 20, "admin_fee": 0},
        }
        path = "/mini/api/pricing/settings"
        other_headers = {"Authorization": f"tma {init_data(user_id=99)}"}

        def update(chat_id, pricing):
            accounts[chat_id].update(pricing)
            return accounts[chat_id]

        with (
            patch.object(database, "get_user_settings", side_effect=accounts.__getitem__),
            patch.object(database, "update_user_pricing", side_effect=update) as save,
        ):
            original = self.client.get(path, headers=self.headers)
            self.assertEqual(original.get_json()["settings"]["markup_value"], "30000")
            self.assertIn("no-store", original.headers["Cache-Control"])
            payload = {
                "marketplace": "tokopedia", "admin_fee": "5,25",
                "markup_type": "nominal", "markup_value": "40.000",
            }
            result = self.client.put(path, headers=self.headers, json={**payload, "chat_id": "99", "role": "user"})
            self.assertEqual(result.status_code, 200)
            saved = {**payload, "admin_fee": "5.25", "markup_value": "40000"}
            save.assert_called_once_with("42", saved)
            self.assertEqual(self.client.get(path, headers=self.headers).get_json()["settings"], saved)
            other = self.client.get(path, headers=other_headers).get_json()["settings"]
            self.assertEqual((other["marketplace"], other["markup_value"], other["admin_fee"]), ("lazada", "20", "0"))
            self.assertEqual(self.client.put(path, json=payload).status_code, 401)

    def test_pricing_preview_accepts_rupiah_formats_and_rounds_up(self):
        path = "/mini/api/pricing/calculate"
        payload = {"marketplace": "shopee", "admin_fee": "0,01", "markup_type": "nominal", "markup_value": "29.950"}
        with (
            patch.object(database, "get_user_settings", return_value={"role": "admin"}),
            patch.object(database, "update_user_pricing") as save,
        ):
            for cost in ("30000", "30,000", "30.000"):
                with self.subTest(cost=cost):
                    result = self.client.post(path, headers=self.headers, json={**payload, "cost": cost})
                    self.assertEqual(result.status_code, 200)
                    data = result.get_json()
                    self.assertEqual(data["harga_jual"], 61300)
                    self.assertGreaterEqual(data["actual_profit"], 29950)
            for invalid in ({"cost": "30,00"}, {"admin_fee": "100"}, {"markup_value": "NaN"}):
                result = self.client.post(path, headers=self.headers, json={**payload, "cost": "30000", **invalid})
                self.assertEqual(result.status_code, 400)
            save.assert_not_called()

    def test_pricing_update_requires_supabase_to_return_the_updated_account(self):
        values = {"marketplace": "tokopedia", "admin_fee": "0", "markup_type": "percent", "markup_value": "20"}
        with (
            patch.object(database, "get_user_settings", return_value={"role": "admin"}),
            patch.object(database.session, "patch") as update,
        ):
            update.return_value.json.return_value = []
            response = self.client.put("/mini/api/pricing/settings", headers=self.headers, json=values)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(update.call_args.kwargs["params"], {"chat_id": "eq.42"})
            self.assertEqual(update.call_args.kwargs["json"], values)

    def test_render_url_is_used_when_no_override_is_set(self):
        with patch.dict(os.environ, {"MINI_APP_URL": "", "RENDER_EXTERNAL_URL": "https://bot.onrender.com/"}):
            settings = runpy.run_path(config.__file__)
            self.assertEqual(settings["MINI_APP_URL"], "https://bot.onrender.com/mini/")
        with patch.dict(os.environ, {
            "MINI_APP_URL": "https://dashboard.example/mini/",
            "RENDER_EXTERNAL_URL": "https://bot.onrender.com",
        }):
            self.assertEqual(runpy.run_path(config.__file__)["MINI_APP_URL"], "https://dashboard.example/mini/")

    def test_dashboard_waits_for_schema_before_showing_web_app_button(self):
        bot = Mock()
        handlers = []

        def register(**_):
            def decorate(handler):
                handlers.append(handler)
                return handler
            return decorate

        bot.message_handler.side_effect = register
        with (
            patch.object(config, "MINI_APP_URL", "https://example.com/mini/"),
            patch.object(mini_app.commands, "_check_subscription", return_value=True),
            patch.object(database, "call_rpc", side_effect=[requests.HTTPError(), []]) as check,
        ):
            mini_app.register_handlers(bot)
            message = SimpleNamespace(chat=SimpleNamespace(id=42, type="private"))
            handlers[0](message)
            self.assertIn("Dashboard belum siap", bot.reply_to.call_args.args[1])
            self.assertNotIn("reply_markup", bot.reply_to.call_args.kwargs)
            check.assert_called_once_with("get_mini_watchlist", {"p_chat_id": "42"})

            handlers[0](message)
            keyboard = bot.reply_to.call_args.kwargs["reply_markup"]
            self.assertEqual(
                keyboard.to_dict()["inline_keyboard"][0][0]["web_app"]["url"],
                "https://example.com/mini/",
            )

    def test_dashboard_quick_button_opens_the_private_mini_app(self):
        bot = TeleBot("123:offline-test", threaded=False)
        mini_app.register_handlers(bot)
        mini_app.commands.register_handlers(bot)

        shortcut = mini_app.commands.BTN_DASHBOARD
        order_shortcut = mini_app.commands.BTN_CEK_PESANAN
        with (
            patch.object(config, "MINI_APP_URL", "https://example.com/mini/"),
            patch.object(database, "get_user_settings", return_value={"role": "admin"}),
            patch.object(database, "call_rpc", return_value=[]) as rpc,
            patch.object(bot, "reply_to") as reply,
        ):
            bot.process_new_messages([telegram_message("/start")])
            keyboard = json.loads(reply.call_args.kwargs["reply_markup"].to_json())["keyboard"]
            self.assertEqual(keyboard[0][0]["text"], shortcut)
            self.assertEqual(keyboard[0][1]["text"], order_shortcut)

            bot.process_new_messages([telegram_message(shortcut)])
            button = reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"][0][0]
            self.assertEqual(button, {"text": "Buka Dashboard", "web_app": {"url": "https://example.com/mini/"}})
            rpc.assert_called_once_with("get_mini_watchlist", {"p_chat_id": "42"})

            bot.process_new_messages([telegram_message(shortcut, "group")])
            self.assertIn("chat pribadi", reply.call_args.args[1])
            rpc.assert_called_once()

            with patch.object(config, "MINI_APP_URL", "https://example.com/mini/?source=bot"):
                bot.process_new_messages([telegram_message(order_shortcut)])
            button = reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"][0][0]
            self.assertEqual(button, {
                "text": "Buka Cek Pesanan",
                "web_app": {"url": "https://example.com/mini/?source=bot&view=cek-pesanan"},
            })

    def test_reply_menus_hide_after_use_and_remain_reopenable(self):
        bot = TeleBot("123:offline-test", threaded=False)
        commands = mini_app.commands
        commands.register_handlers(bot)
        with (
            patch.object(database, "get_user_settings", return_value={"role": "admin"}),
            patch.object(bot, "reply_to") as reply,
        ):
            for button in ("/menu", commands.BTN_ADMIN, commands.BTN_ADMIN_ACCOUNTS,
                           commands.BTN_MENU, commands.BTN_RIWAYAT, commands.BTN_LANGGANAN):
                with self.subTest(button=button):
                    reply.reset_mock()
                    bot.process_new_messages([telegram_message(button)])
                    markup = json.loads(reply.call_args.kwargs["reply_markup"].to_json())
                    self.assertTrue(markup["keyboard"])
                    self.assertFalse(markup["is_persistent"])
                    self.assertTrue(markup["one_time_keyboard"])
                    self.assertNotIn("remove_keyboard", markup)
            inactive = json.loads(commands.get_main_keyboard(False).to_json())
            self.assertTrue(inactive["one_time_keyboard"])
            self.assertFalse(inactive["is_persistent"])

    def test_bot_buttons_open_submenus_apply_dates_and_return_to_main(self):
        bot = TeleBot("123:offline-test", threaded=False)
        commands = mini_app.commands
        mini_app.register_handlers(bot)
        commands.register_handlers(bot)
        account = {"role": "user", "valid_until": "2099-01-01T00:00:00+00:00", "plan_type": "pro"}

        with (
            patch.object(config, "MINI_APP_URL", "https://example.com/mini/"),
            patch.object(database, "get_user_settings", return_value=account),
            patch.object(database, "call_rpc", return_value=[]),
            patch.object(commands, "_render_perubahan") as daily,
            patch.object(commands, "_generate_report") as weekly,
            patch.object(payments, "show_subscription") as plans,
            patch.object(bot, "reply_to", side_effect=lambda message, *_args, **_kwargs: message) as reply,
        ):
            bot.process_new_messages([telegram_message(commands.BTN_RIWAYAT)])
            keyboard = json.loads(reply.call_args.kwargs["reply_markup"].to_json())["keyboard"]
            self.assertEqual(keyboard[1], [{"text": commands.BTN_PANTAUAN}, {"text": commands.BTN_MENU}])
            bot.process_new_messages([telegram_message(commands.BTN_PANTAUAN)])
            button = reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"][0][0]
            self.assertEqual(button["web_app"]["url"], "https://example.com/mini/?view=pantauan")

            bot.process_new_messages([telegram_message(commands.BTN_LAPORAN)])
            keyboard = json.loads(reply.call_args.kwargs["reply_markup"].to_json())["keyboard"]
            self.assertEqual(keyboard[0], [{"text": commands.BTN_HARIAN}, {"text": commands.BTN_MINGGUAN}])
            bot.process_new_messages([telegram_message(commands.BTN_TANGGAL)])
            bot.process_new_messages([telegram_message("01/12/2026")])
            self.assertEqual(daily.call_args.kwargs["specific_date"], "2026-12-01")
            bot.process_new_messages([telegram_message(commands.BTN_TANGGAL)])
            bot.process_new_messages([telegram_message(commands.BTN_MENU)])
            keyboard = json.loads(reply.call_args.kwargs["reply_markup"].to_json())["keyboard"]
            self.assertEqual(keyboard[0][0]["text"], commands.BTN_DASHBOARD)
            bot.process_new_messages([telegram_message(commands.BTN_MINGGUAN)])
            weekly.assert_called_once()
            daily.assert_called_once()

            bot.process_new_messages([telegram_message(commands.BTN_LANGGANAN)])
            keyboard = json.loads(reply.call_args.kwargs["reply_markup"].to_json())["keyboard"]
            self.assertEqual(keyboard[0], [{"text": commands.BTN_PAKET}, {"text": commands.BTN_TAGIHAN}])
            bot.process_new_messages([telegram_message(commands.BTN_PAKET)])
            plans.assert_called_once()

    def test_admin_buttons_only_show_and_run_for_authorized_private_users(self):
        bot = TeleBot("123:offline-test", threaded=False)
        commands = mini_app.commands
        commands.register_handlers(bot)
        account = {"role": "user", "valid_until": "2099-01-01T00:00:00+00:00"}
        with (
            patch.object(database, "get_user_settings", return_value=account),
            patch.object(payments, "ADMIN_CHAT_ID", "99"),
            patch.object(payments, "show_admin_payments") as payments_view,
            patch.object(payments, "add_admin_plan") as add_plan,
            patch.object(bot, "reply_to", side_effect=lambda message, *_args, **_kwargs: message) as reply,
            patch.object(bot, "answer_callback_query"),
            patch.object(bot, "edit_message_reply_markup"),
        ):
            bot.process_new_messages([telegram_message("/menu")])
            keyboard = json.loads(reply.call_args.kwargs["reply_markup"].to_json())["keyboard"]
            self.assertNotIn({"text": commands.BTN_ADMIN}, [button for row in keyboard for button in row])
            bot.process_new_messages([telegram_message(commands.BTN_ADMIN_PAYMENTS)])
            payments_view.assert_not_called()
            account["role"] = "admin"
            bot.process_new_messages([telegram_message(commands.BTN_ADMIN)])
            keyboard = json.loads(reply.call_args.kwargs["reply_markup"].to_json())["keyboard"]
            self.assertIn({"text": commands.BTN_ADMIN_ACCOUNTS}, [button for row in keyboard for button in row])
            self.assertNotIn({"text": commands.BTN_ADMIN_BILLING}, [button for row in keyboard for button in row])

            with patch.object(payments, "ADMIN_CHAT_ID", "42"):
                bot.process_new_messages([telegram_message(commands.BTN_ADMIN_PAYMENTS, "group")])
                payments_view.assert_not_called()
                bot.process_new_messages([telegram_message(commands.BTN_ADMIN_PAYMENTS)])
                payments_view.assert_called_once()
                bot.process_new_messages([telegram_message(commands.BTN_ADMIN_PLAN_ADD)])
                for value in ("Pro Bulanan", "30", "Rp 30.000", "pro30"):
                    bot.process_new_messages([telegram_message(value)])
                add_plan.assert_not_called()
                self.assertIn("30 hari · Rp 30.000", reply.call_args.args[1])
                confirm = reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"][0][0]["callback_data"]
                bot.process_new_callback_query([telegram_callback(confirm, user_id=99)])
                add_plan.assert_not_called()
                bot.process_new_callback_query([telegram_callback(confirm)])
                self.assertEqual(add_plan.call_args.args[2], "pro30|Pro Bulanan|30|30000")
                bot.process_new_callback_query([telegram_callback(confirm)])
                add_plan.assert_called_once()

    def test_plan_details_edit_each_field_independently_and_check_version(self):
        bot = TeleBot("123:offline-test", threaded=False)
        commands = mini_app.commands
        commands.register_handlers(bot)
        plan = {
            "code": "pro30", "name": "Paket Bulanan", "duration_days": 30, "price": 30000,
            "is_active": True, "updated_at": "2026-12-01T00:00:00+00:00",
        }

        def store(_path, payload):
            plan.update(payload)
            return [plan.copy()]

        with (
            patch.object(database, "get_user_settings", return_value={"role": "admin"}),
            patch.object(payments, "ADMIN_CHAT_ID", "42"),
            patch.object(payments, "get_all_plans", side_effect=lambda: [plan.copy()]),
            patch.object(payments, "get_plan", side_effect=lambda _code: plan.copy()),
            patch.object(payments, "_patch", side_effect=store) as update,
            patch.object(bot, "reply_to", side_effect=lambda message, *_args, **_kwargs: message) as reply,
            patch.object(bot, "answer_callback_query"),
            patch.object(bot, "edit_message_reply_markup"),
        ):
            bot.process_new_messages([telegram_message(commands.BTN_ADMIN_PLANS)])
            bot.process_new_callback_query([telegram_callback("adm:plan:pro30")])
            detail = reply.call_args.args[1]
            self.assertIn("Paket Bulanan", detail)
            self.assertIn("30.000", detail)
            for action, field, text, value in (
                ("planprice", "price", "Rp 45.000", 45000),
                ("planname", "name", "Paket Aktif & Hemat", "Paket Aktif & Hemat"),
            ):
                bot.process_new_callback_query([telegram_callback(f"adm:{action}:pro30")])
                bot.process_new_messages([telegram_message(text)])
                keyboard = reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"]
                self.assertIn(" → ", reply.call_args.args[1])
                version = plan["updated_at"]
                confirmation = keyboard[0][0]["callback_data"]
                bot.process_new_callback_query([telegram_callback(confirmation)])
                path, mutation = update.call_args.args
                self.assertIn("updated_at=eq." + payments.requests.utils.quote(version, safe=""), path)
                self.assertEqual(set(mutation), {field, "updated_at"})
                self.assertEqual(mutation[field], value)
                self.assertIn("Perubahan disimpan", reply.call_args.args[1])
            self.assertEqual(plan["price"], 45000)
            self.assertEqual(plan["duration_days"], 30)
            self.assertIn("Paket Aktif &amp; Hemat", reply.call_args.args[1])

            update.side_effect = None
            update.return_value = []
            bot.process_new_callback_query([telegram_callback("adm:planprice:pro30")])
            bot.process_new_messages([telegram_message("40000")])
            confirmation = reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"][0][0]["callback_data"]
            bot.process_new_callback_query([telegram_callback(confirmation)])
            self.assertIn("Paket sudah berubah", reply.call_args.args[1])
            self.assertEqual(plan["price"], 45000)

    def test_admin_search_by_name_username_and_filtered_pages(self):
        bot = TeleBot("123:offline-test", threaded=False)
        commands = mini_app.commands
        commands.register_handlers(bot)
        users = [{"chat_id": str(uid)} for uid in range(500, 511)]

        def get_chat(uid):
            if uid == 510:
                raise requests.ReadTimeout()
            return types.Chat.de_json({
                "id": uid, "type": "private", "first_name": "Ayu" if uid != 500 else "Tari",
                "last_name": "Widya", "username": "Toko_Merah" if uid == 509 else None,
            })

        with (
            patch.object(database, "get_all_users", return_value=users),
            patch.object(database, "get_user_settings", return_value={"role": "admin"}) as settings,
            patch.object(bot, "get_chat", side_effect=get_chat) as lookup,
            patch.object(bot, "reply_to", side_effect=lambda m, *args, **kwargs: m) as reply,
            patch.object(bot, "answer_callback_query"),
        ):
            def buttons():
                return [b for row in reply.call_args.kwargs["reply_markup"].keyboard for b in row]

            bot.process_new_messages([telegram_message(commands.BTN_ADMIN_USERS)])
            find = next(b for b in buttons() if "Cari Pengguna" in b.text)
            bot.process_new_callback_query([telegram_callback(find.callback_data)])
            bot.process_new_messages([telegram_message("  wIDy  AYU ")])
            self.assertIn("9 pengguna ditemukan", reply.call_args.args[1])
            self.assertIn("1 profil tidak dapat diperiksa", reply.call_args.args[1])
            self.assertNotIn("adm:user:500", [b.callback_data for b in buttons()])
            more = next(b.callback_data for b in buttons() if "Berikutnya" in b.text)
            bot.process_new_callback_query([telegram_callback(more)])
            self.assertIn("Halaman 2/2", reply.call_args.args[1])
            self.assertIn("@Toko_Merah", buttons()[0].text)
            self.assertEqual(buttons()[0].callback_data, "adm:user:509")
            for query in ("@TOKO_mer", "merah"):
                bot.process_new_messages([telegram_message("/users " + query)])
                self.assertIn("1 pengguna ditemukan", reply.call_args.args[1])
                self.assertEqual(buttons()[0].callback_data, "adm:user:509")
            bot.process_new_messages([telegram_message("/users @ayu")])
            self.assertIn("0 pengguna ditemukan", reply.call_args.args[1])
            self.assertIn("adm:users:0", [b.callback_data for b in buttons()])
            bot.process_new_callback_query([telegram_callback(more)])
            self.assertIn("kedaluwarsa", reply.call_args.args[1])
            bot.process_new_callback_query([telegram_callback(find.callback_data)])
            lookup.reset_mock()
            settings.return_value = {"role": "user"}
            bot.process_new_messages([telegram_message("Ayu"), telegram_message("/users @toko")])
            bot.process_new_callback_query([telegram_callback(find.callback_data)])
            lookup.assert_not_called()

    def test_large_admin_search_reaches_last_batch_in_background(self):
        bot = TeleBot("123:offline-test", threaded=False)
        mini_app.commands.register_handlers(bot)
        users = [{"chat_id": str(uid)} for uid in range(500, 525)]
        finished = threading.Event()

        def reply(message, text, **kwargs):
            if "pengguna ditemukan" in text:
                finished.set()
            return message

        def get_chat(uid):
            return types.Chat.de_json({"id": uid, "type": "private", "first_name": f"Member {uid}"})

        with (
            patch.object(database, "get_all_users", return_value=users),
            patch.object(database, "get_user_settings", return_value={"role": "admin"}),
            patch.object(bot, "get_chat", side_effect=get_chat),
            patch.object(bot, "reply_to", side_effect=reply) as sent,
        ):
            bot.process_new_messages([telegram_message("/users Member 524")])
            self.assertTrue(finished.wait(6))
            self.assertIn("1 pengguna ditemukan", sent.call_args.args[1])
            self.assertEqual(sent.call_args.kwargs["reply_markup"].keyboard[0][0].callback_data, "adm:user:524")

    def test_price_button_returns_each_model_even_with_shared_costs_and_sold_out_stock(self):
        bot = TeleBot("123:offline-test", threaded=False)
        commands = mini_app.commands
        commands.register_handlers(bot)
        data = {
            f"(Family) Nirmala {model} {color} SIZE Size {size}": {
                "harga": cost, "stock": "Habis" if model == "Sis" else "Aman", "color": color,
            }
            for model, cost in (("Bro", "Rp 95.000"), ("Dad", "Rp 120.000"),
                                ("Sis", "Rp 95.000"), ("Mom", "Rp 160.000"))
            for color in ("Black", "Warm Latte") for size in ("M", "L")
        }
        account = {"role": "admin", "marketplace": "tokopedia", "admin_fee": 5,
                   "markup_type": "nominal", "markup_value": 10000}
        with (
            patch.object(database, "load_snapshot", return_value=data),
            patch.object(database, "get_user_settings", return_value=account),
            patch.object(config, "BIAYA_TAMBAHAN", 0),
            patch.object(bot, "reply_to") as reply,
            patch.object(bot, "send_message") as send,
            patch.object(bot, "answer_callback_query"),
        ):
            bot.process_new_messages([telegram_message("nirmala")])
            text = reply.call_args.args[1]
            self.assertIn("❌ Habis\n━━━━━━━━━━━━━━━━━━━━━\n<b>Nirmala Bro</b>", text)
            button = reply.call_args.kwargs["reply_markup"].keyboard[0][0]
            bot.process_new_callback_query([telegram_callback(button.callback_data)])
            result = send.call_args.args[1]
            self.assertIn("4 model", result)
            self.assertIn("Tokopedia", result)
            for name, price in (("Bro", "110.600"), ("Dad", "136.900"), ("Mom", "179.000"), ("Sis", "110.600")):
                self.assertEqual(result.count(f"<b>Nirmala {name}</b>\n🏷️ <b>HARGA JUAL  Rp {price}</b>"), 1)
            self.assertEqual(result.count("<blockquote><i>Rincian per item</i>"), 4)
            self.assertIn("Harga produk  Rp 95.000\nBiaya tambahan  Rp 0\nTotal modal  Rp 95.000", result)
            self.assertIn("Potongan Tokopedia  Rp 5.530\nLaba bersih  Rp 10.070</blockquote>", result)
            self.assertIn("Rp 110.600</b> · ❌ Habis", result)
            self.assertNotIn("Warm Latte", result)
            self.assertNotIn("Black", result)

    def test_ready_question_and_price_button_use_same_product_color_and_availability(self):
        bot = TeleBot("123:offline-test", threaded=False)
        mini_app.commands.register_handlers(bot)
        data = {
            "(Family) Nirmala Bro Latte SIZE Size S": {"stock": "Aman", "harga": "Rp 95.000"},
            "(Family) Nirmala Bro Latte SIZE Size M": {"stock": "Habis", "harga": "Rp 95.000"},
            "(Family) Nirmala Dad Latte SIZE Size L": {"stock": "Ready", "harga": "Rp 120.000"},
            "(Family) Nirmala Mom Latte SIZE Size L": {"stock": "Habis", "harga": "Rp 160.000"},
            "(Family) Nirmala Sis Black SIZE Size XL": {"stock": "Aman", "harga": "Rp 135.000"},
            "(Family) Viora Bro Latte SIZE Size S": {"stock": "Ready", "harga": "Rp 150.000"},
        }
        with (
            patch.object(database, "load_snapshot", return_value=data),
            patch.object(database, "get_user_settings", return_value={"role": "admin"}),
            patch.object(bot, "reply_to") as reply,
            patch.object(bot, "send_message") as send,
            patch.object(bot, "answer_callback_query"),
        ):
            bot.process_new_messages([telegram_message("Produk NIRMALA warna latte yang ready apa saja?")])
            result = reply.call_args.args[1]
            self.assertIn("2/4 varian tersedia", result)
            self.assertIn("S✅", result)
            self.assertIn("L⚠️", result)
            self.assertNotIn("❌", result)
            button = reply.call_args.kwargs["reply_markup"].keyboard[0][0]
            bot.process_new_callback_query([telegram_callback(button.callback_data)])
            prices = send.call_args.args[1]
            self.assertIn("2 model", prices)
            for text in (result, prices):
                self.assertIn("Nirmala Bro", text)
                self.assertIn("Nirmala Dad", text)
                for excluded in ("Nirmala Mom", "Nirmala Sis", "Viora"):
                    self.assertNotIn(excluded, text)

    def test_search_only_offers_calculator_and_old_filter_callbacks_still_work(self):
        bot = TeleBot("123:offline-test", threaded=False)
        commands = mini_app.commands
        commands.register_handlers(bot)
        data = {f"(Family) Nirmala {model} {color} SIZE Size M": {"stock": "Aman", "harga": "Rp 120.000"}
                for model in ("Bro", "Dad") for color in ("Black", "Latte")}
        with (
            patch.object(database, "load_snapshot", return_value=data) as load,
            patch.object(database, "get_user_settings", return_value={"role": "admin"}) as settings,
            patch.object(bot, "reply_to") as reply,
            patch.object(bot, "send_message") as send,
            patch.object(bot, "answer_callback_query"),
        ):
            bot.process_new_messages([telegram_message("Nirmala")])
            buttons = [b for row in reply.call_args.kwargs["reply_markup"].keyboard for b in row]
            self.assertEqual([b.callback_data for b in buttons], ["qhitung:nirmala"])
            self.assertEqual(buttons[0].text, "🧮 Hitung Harga Jual")
            bot.process_new_callback_query([telegram_callback("qstock:nirmala dad")])
            self.assertIn("Nirmala Dad", send.call_args.args[1])
            self.assertNotIn("Bro", send.call_args.args[1])
            buttons = [b for row in send.call_args.kwargs["reply_markup"].keyboard for b in row]
            self.assertEqual([b.callback_data for b in buttons], ["qhitung:nirmala dad"])
            bot.process_new_callback_query([telegram_callback("qstock:nirmala dad latte")])
            self.assertIn("Latte", send.call_args.args[1])
            self.assertNotIn("Black", send.call_args.args[1])
            buttons = [b for row in send.call_args.kwargs["reply_markup"].keyboard for b in row]
            self.assertEqual([b.callback_data for b in buttons], ["qhitung:nirmala dad latte"])
            with patch.object(commands, "_run_hitung") as calculate:
                bot.process_new_callback_query([telegram_callback(buttons[0].callback_data)])
                calculate.assert_called_once_with(bot, 42, "nirmala dad latte")
            settings.return_value = {"role": "user", "plan_type": "suspended"}
            load.reset_mock()
            bot.process_new_callback_query([telegram_callback("qstock:nirmala dad latte")])
            load.assert_not_called()

    def test_admin_profiles_are_private_paginated_and_handle_missing_usernames(self):
        bot = TeleBot("123:offline-test", threaded=False)
        commands = mini_app.commands
        commands.register_handlers(bot)
        users = [{"chat_id": str(i)} for i in range(500, 509)]

        def get_chat(uid):
            if uid == 501:
                raise requests.ReadTimeout()
            return types.Chat.de_json({
                "id": uid, "type": "private", "first_name": "Dini", "last_name": "Ayu",
                "has_private_forwards": uid == 502,
            })

        with (
            patch.object(database, "get_all_users", return_value=users) as get_users,
            patch.object(database, "get_user_settings", return_value={"role": "user"}) as settings,
            patch.object(bot, "get_chat", side_effect=get_chat) as lookup,
            patch.object(bot, "reply_to") as reply,
            patch.object(bot, "answer_callback_query"),
        ):
            bot.process_new_messages([telegram_message("/users"), telegram_message("/check 500")])
            bot.process_new_callback_query([telegram_callback("adm:user:500")])
            settings.return_value = {"role": "admin"}
            bot.process_new_messages([telegram_message("/users", "group"), telegram_message("/check 500", "group")])
            get_users.assert_not_called()
            lookup.assert_not_called()

            bot.process_new_messages([telegram_message("/users")])
            rows = reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"]
            self.assertIn("Dini Ayu", rows[0][0]["text"])
            self.assertIn("501", rows[1][0]["text"])
            self.assertEqual({call.args[0] for call in lookup.call_args_list}, set(range(500, 508)))
            bot.process_new_callback_query([telegram_callback(rows[-1][0]["callback_data"])])
            self.assertIn("Halaman 2/2", reply.call_args.args[1])
            self.assertEqual(lookup.call_args.args[0], 508)
            bot.process_new_messages([telegram_message("/check 500")])
            self.assertEqual(reply.call_args.kwargs["reply_markup"].keyboard[0][0].url, "tg://user?id=500")
            for uid in (501, 502):
                bot.process_new_callback_query([telegram_callback(f"adm:user:{uid}")])
                rows = reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"]
                self.assertIn("Profil Telegram tidak tersedia", reply.call_args.args[1])
                self.assertFalse(any("url" in button for row in rows for button in row))
                self.assertEqual(rows[0][0]["callback_data"], f"adm:add:{uid}")

            rejected = apihelper.ApiTelegramException("sendMessage", None, {
                "error_code": 400, "description": "Bad Request: BUTTON_USER_PRIVACY_RESTRICTED",
            })
            reply.side_effect = [rejected, None]
            bot.process_new_callback_query([telegram_callback("adm:user:500")])
            self.assertIn("Profil Telegram tidak tersedia", reply.call_args.args[1])
            self.assertEqual(reply.call_args.kwargs["reply_markup"].keyboard[0][0].callback_data, "adm:add:500")

    def test_user_list_opens_guided_actions_and_cancels_old_confirmations(self):
        bot = TeleBot("123:offline-test", threaded=False)
        commands = mini_app.commands
        commands.register_handlers(bot)
        customer = {"chat_id": "500", "role": "user", "valid_until": "2099-01-01T00:00:00Z", "plan_type": "pro"}

        with (
            patch.object(database, "get_all_users", return_value=[customer]),
            patch.object(bot, "get_chat", return_value=types.Chat.de_json({
                "id": 500, "type": "private", "first_name": "<Ayu>", "last_name": "& Ani", "username": "ayu_store",
            })) as lookup,
            patch.object(database, "get_user_settings", side_effect=lambda user_id: {"role": "admin"} if str(user_id) == "42" else customer),
            patch.object(database, "update_subscription", return_value=True) as update,
            patch.object(bot, "reply_to", side_effect=lambda message, *_args, **_kwargs: message) as reply,
            patch.object(bot, "answer_callback_query"),
            patch.object(bot, "edit_message_reply_markup"),
            patch.object(bot, "send_message"),
        ):
            bot.process_new_messages([telegram_message(commands.BTN_ADMIN_USERS)])
            user = reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"][0][0]
            self.assertIn("@ayu_store", user["text"])
            self.assertEqual(user["callback_data"], "adm:user:500")
            bot.process_new_callback_query([telegram_callback(user["callback_data"])])
            lookup.assert_called_once_with(500)
            self.assertIn("&lt;Ayu&gt; &amp; Ani", reply.call_args.args[1])
            self.assertIn("@ayu_store", reply.call_args.args[1])
            rows = reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"]
            self.assertEqual(rows[0][0]["url"], "https://t.me/ayu_store?profile")
            self.assertIn("Buka Profil", rows[0][0]["text"])
            buttons = [button.get("callback_data") for row in rows for button in row]
            self.assertIn("adm:extend:500", buttons)
            bot.process_new_callback_query([telegram_callback("adm:extend:500")])
            bot.process_new_messages([telegram_message("30")])
            confirm = reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"][0][0]["callback_data"]
            self.assertIn("500 selama 30 hari", reply.call_args.args[1])
            update.assert_not_called()
            bot.process_new_messages([telegram_message("/menu")])
            bot.process_new_callback_query([telegram_callback(confirm)])
            update.assert_not_called()

            bot.process_new_callback_query([telegram_callback("adm:suspend:500")])
            confirm, cancel = [button["callback_data"] for button in reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"][0]]
            bot.process_new_callback_query([telegram_callback(cancel)])
            bot.process_new_callback_query([telegram_callback(confirm)])
            update.assert_not_called()
            bot.process_new_callback_query([telegram_callback("adm:suspend:500")])
            confirm = reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"][0][0]["callback_data"]
            bot.process_new_callback_query([telegram_callback(confirm)])
            update.assert_called_once_with("500", "suspended", "2000-01-01T00:00:00Z", "")

    def test_payment_queue_opens_details_before_approval_actions(self):
        bot = TeleBot("123:offline-test", threaded=False)
        with patch.object(bot, "set_my_commands"):
            payments.register_handlers(bot)
        invoice = {
            "invoice": "VD01-TEST", "chat_id": "500", "username": "reseller", "plan_name": "Pro",
            "status": "waiting_verification", "amount": 30123, "duration_days": 30,
        }
        with (
            patch.object(payments, "ADMIN_CHAT_ID", "42"),
            patch.object(payments, "waiting_payments", return_value=[invoice]),
            patch.object(payments, "get_payment", return_value=invoice) as get,
            patch.object(payments, "approve_payment") as approve,
            patch.object(bot, "reply_to") as reply,
            patch.object(bot, "answer_callback_query"),
            patch.object(bot, "edit_message_text") as edit,
        ):
            bot.process_new_messages([telegram_message("/payments")])
            queue = reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"]
            review = queue[0][0]["callback_data"]
            self.assertEqual(review, "pay_review:VD01-TEST")
            bot.process_new_callback_query([telegram_callback(review, user_id=99)])
            get.assert_not_called()
            bot.process_new_callback_query([telegram_callback(review)])
            self.assertIn("Rp30.123", edit.call_args.args[0].replace("Rp ", "Rp"))
            controls = [button["callback_data"] for row in edit.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"] for button in row]
            self.assertEqual(controls, ["pay_approve:VD01-TEST", "pay_reject:VD01-TEST", "pay_queue"])
            approve.assert_not_called()

    def test_an_old_broadcast_preview_cannot_send_the_current_draft(self):
        bot = TeleBot("123:offline-test", threaded=False)
        commands = mini_app.commands
        commands.register_handlers(bot)
        recipients = [{"chat_id": "500"}]
        with (
            patch.object(database, "get_user_settings", return_value={"role": "admin"}),
            patch.object(database, "get_active_users", return_value=recipients),
            patch.object(database, "get_expired_users", return_value=[]),
            patch.object(database, "get_all_users", return_value=recipients),
            patch.object(bot, "answer_callback_query"),
            patch.object(bot, "edit_message_reply_markup"),
            patch.object(bot, "send_message") as send,
            patch.object(bot, "reply_to", side_effect=lambda message, *_args, **_kwargs: message) as reply,
        ):
            drafts = []
            for text in ("Versi sebelumnya", "Promo modal < Rp 100.000"):
                bot.process_new_messages([telegram_message(commands.BTN_ADMIN_BROADCAST)])
                bot.process_new_messages([telegram_message(text)])
                drafts.append(reply.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"][0][0]["callback_data"])
            bot.process_new_callback_query([telegram_callback(drafts[0])])
            send.assert_not_called()
            bot.process_new_callback_query([telegram_callback(drafts[1])])
            bot.process_new_callback_query([telegram_callback(drafts[1])])
            broadcasts = [call for call in send.call_args_list if call.args[0] == "500"]
            self.assertEqual(len(broadcasts), 1)
            self.assertIn("Promo modal &lt; Rp 100.000", broadcasts[0].args[1])

    def test_due_alerts_are_acknowledged_after_sending(self):
        pending = {"chat_id": "42", "event_id": 7, "product_name": "Produk Navy SIZE L"}
        bot = Mock()
        with (
            patch.object(database, "call_rpc", return_value=[pending]),
            patch.object(database.session, "delete") as delete,
            patch.object(mini_app.time, "sleep"),
        ):
            mini_app.send_restock_alerts(bot)
        self.assertIn(pending["product_name"], bot.send_message.call_args.args[1])
        self.assertEqual(delete.call_args.kwargs["params"], {"chat_id": "eq.42", "event_id": "eq.7"})
