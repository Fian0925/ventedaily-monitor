"""Private billing-admin controls for subscription promotions."""
from datetime import datetime, timedelta, timezone
from secrets import token_hex

import requests
from telebot import types

import calculator
import payments

LABELS = {
    "none": "Belum ada promo", "scheduled": "🗓 Terjadwal", "active": "🔥 Aktif",
    "paused": "⏸ Dijeda", "ended": "Selesai", "inactive": "Paket nonaktif",
    "invalid": "⚠️ Periksa harga dan tanggal", "full": "Kuota penuh",
}
ACTIONS = {"promos", "promo", "promoset", "promoall", "promonew", "promoon", "promooff"}


def _button(label, action, code):
    return types.InlineKeyboardButton(label, callback_data=f"adm:{action}:{code}")


def _dates(plan):
    start = payments._as_wib(plan["promo_start"]).date()
    last = payments._as_wib(plan["promo_end"]).date() - timedelta(days=1)
    return start, last


def _summary(plan):
    start, last = _dates(plan)
    target = "Pembelian pertama" if plan["promo_new_only"] else "Semua pengguna"
    quota = plan["promo_quota"] or "Tanpa batas"
    return (
        f"📦 {plan['name']} · {plan['duration_days']} hari\n"
        f"Harga normal {calculator.format_price(plan['price'])}\n"
        f"🔥 Harga promo {calculator.format_price(plan['promo_price'])}\n"
        f"📅 {start:%d/%m/%Y} – {last:%d/%m/%Y} pukul 23.59 WIB\n"
        f"👥 {target} · Sekali per akun\n"
        f"Kuota · {quota}"
    )


def _detail(bot, message, plan):
    code, state = plan["code"], plan["promo_state"]
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    text = f"🏷 Kelola Promo · {LABELS[state]}\n\n"
    if plan["promo_id"]:
        used, paid = plan["promo_used"], plan["promo_paid"]
        text += _summary(plan) + f"\nLunas {paid} · Dipesan {used - paid}"
        if plan["promo_quota"]:
            text += f" · Sisa {max(0, plan['promo_quota'] - used)}"
        if state == "invalid":
            text += "\nPromo harus lebih murah dari harga normal dengan tanggal yang valid."
    else:
        text += f"{plan['name']} · Harga normal {calculator.format_price(plan['price'])}"
    if not plan["is_active"]:
        text += "\nPaket ini nonaktif. Aktifkan lewat Kelola Paket untuk menjualnya."
    if state in {"none", "ended"}:
        keyboard.add(_button("➕ Buat promo", "promoset", code))
    else:
        toggle = _button("⏸ Jeda", "promooff", code) if plan["promo_enabled"] else _button("▶️ Lanjutkan", "promoon", code)
        keyboard.row(_button("✏️ Edit promo", "promoset", code), toggle)
    keyboard.add(_button("💰 Ubah harga normal", "planprice", code), _button("‹ Semua paket", "promos", "0"))
    bot.reply_to(message, text, reply_markup=keyboard)


def _save(bot, message, plan, changes):
    if message.chat.type != "private" or not payments._is_admin_user(message.chat.id):
        return
    version = requests.utils.quote(plan["updated_at"], safe="")
    try:
        rows = payments._patch(
            f"subscription_plans?code=eq.{plan['code']}&updated_at=eq.{version}",
            {**changes, "updated_at": datetime.now(timezone.utc).isoformat()},
        )
    except requests.RequestException:
        bot.reply_to(message, "Gagal menyimpan. Cek kembali di Kelola Promo.")
        return
    if not rows:
        bot.reply_to(message, "Paket sudah berubah. Buka Kelola Promo lagi sebelum mengedit.")
        return
    keyboard = types.InlineKeyboardMarkup().add(_button("Lihat promo", "promo", plan["code"]))
    bot.reply_to(message, "✅ Pengaturan promo disimpan.", reply_markup=keyboard)


def _date(value):
    if value.lower() == "hari ini":
        return datetime.now(payments.WIB).date()
    return datetime.strptime(value, "%d/%m/%Y").date()


def _guide(bot, message, plan, new_only, prompt, confirm):
    editing = plan["promo_state"] not in {"none", "ended"}
    defaults = {}
    if editing:
        start, end = _dates(plan)
        defaults = dict(price=str(plan["promo_price"]), start=f"{start:%d/%m/%Y}",
                        end=f"{end:%d/%m/%Y}", quota=str(plan["promo_quota"] or 0))
    fields = [
        ("price", f"Harga promo untuk {plan['name']}? Harus di bawah {calculator.format_price(plan['price'])}."),
        ("start", "Mulai kapan? Ketik hari ini atau DD/MM/YYYY."),
        ("end", "Tanggal terakhir? Ketik DD/MM/YYYY. Berlaku sampai pukul 23.59 WIB."),
        ("quota", "Berapa kuota pembeli? Ketik 0 untuk tanpa batas."),
    ]
    values = {}

    def valid(key, raw):
        if len(raw) > 24:
            return False
        if key == "price":
            return calculator.is_nominal_amount(raw) and 0 < calculator.parse_price(raw) < plan["price"]
        if key == "quota":
            return raw.isascii() and raw.isdigit() and int(raw) <= 2147483647
        try:
            day = _date(raw)
        except ValueError:
            return False
        if not 2000 <= day.year <= 9998:
            return False
        return key == "start" or day >= max(values["start"], datetime.now(payments.WIB).date())

    def ask(origin, index):
        if index == len(fields):
            changes = {
                "promo_id": plan["promo_id"] if editing else token_hex(6),
                "promo_enabled": plan["promo_enabled"] if editing else True,
                "promo_new_only": new_only,
                "promo_price": calculator.parse_price(values["price"]),
                "promo_start": f"{values['start']}T00:00:00+07:00",
                "promo_end": f"{values['end'] + timedelta(days=1)}T00:00:00+07:00",
                "promo_quota": int(values["quota"]) or None,
            }
            note = "Kuota terpakai tetap dihitung." if editing else "Kuota baru dimulai dari nol."
            if not changes["promo_enabled"]:
                note += " Promo tetap dijeda."
            confirm(origin, "billing", _summary({**plan, **changes}) + "\n\n" + note +
                    " Tagihan yang sudah terbit tetap berlaku sesuai batas waktu masing-masing.",
                    lambda reply: _save(bot, reply, plan, changes))
            return
        key, question = fields[index]
        if editing:
            question += f"\nKetik - untuk tetap memakai {defaults[key]}."
        if key == "end":
            question += f"\nMinimal {max(values['start'], datetime.now(payments.WIB).date()):%d/%m/%Y}."

        def resolve(raw):
            return defaults[key] if editing and raw == "-" else raw

        def capture(reply, raw):
            value = resolve(raw)
            values[key] = _date(value) if key in {"start", "end"} else value
            ask(reply, index + 1)

        prompt(origin, f"{index + 1}/4 · {question}", capture, validate=lambda raw: valid(key, resolve(raw)))

    ask(message, 0)


def manage(bot, message, action, code, prompt, confirm):
    if message.chat.type != "private" or not payments._is_admin_user(message.chat.id):
        return
    try:
        plans = payments.plan_offers()
    except requests.RequestException:
        bot.reply_to(message, "Data promo belum bisa dibuka. Coba lagi sebentar.")
        return
    keyboard = types.InlineKeyboardMarkup(row_width=1)
    if action == "promos":
        for plan in plans:
            label = f"{plan['name'][:30]} · {LABELS[plan['promo_state']]}"
            keyboard.add(_button(label, "promo", plan["code"]))
        if not plans:
            keyboard.add(_button("➕ Buat paket", "newplan", "0"))
        bot.reply_to(message, "🏷 Kelola Promo\nPilih paket untuk melihat harga, jadwal, dan sisa kuota.",
                     reply_markup=keyboard)
        return
    plan = next((item for item in plans if item["code"] == code), None)
    if not plan:
        bot.reply_to(message, "Paket sudah tidak tersedia.")
    elif action == "promoset" and plan["price"] <= 1:
        bot.reply_to(message, "Naikkan harga normal di atas Rp1 agar ada ruang untuk diskon.")
    elif action == "promoset":
        keyboard.add(_button("👥 Semua pengguna", "promoall", code),
                     _button("🆕 Pembelian pertama", "promonew", code),
                     _button("‹ Kembali", "promo", code))
        bot.reply_to(message, f"Siapa yang dapat promo {plan['name']}?\n\nPembelian pertama berlaku untuk akun "
                     "yang belum pernah melunasi tagihan bot, termasuk pengguna trial.", reply_markup=keyboard)
    elif action in {"promoall", "promonew"}:
        _guide(bot, message, plan, action == "promonew", prompt, confirm)
    elif action in {"promoon", "promooff"} and plan["promo_state"] not in {"none", "ended"}:
        enable = action == "promoon"
        verb = "Lanjutkan" if enable else "Jeda"
        confirm(message, "billing", f"{verb} promo?\n\n{_summary(plan)}\n\nTagihan yang sudah terbit tetap berlaku.",
                lambda reply: _save(bot, reply, plan, {"promo_enabled": enable}))
    else:
        _detail(bot, message, plan)
