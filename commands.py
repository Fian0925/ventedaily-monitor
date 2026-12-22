import re
import time
from concurrent.futures import ThreadPoolExecutor, wait
from functools import lru_cache
from html import escape
from secrets import token_hex
from threading import Lock
from datetime import datetime, timedelta, timezone
from collections import defaultdict
import requests
from telebot import apihelper, types

import database
import calculator
import promotions
import config

WIB = timezone(timedelta(hours=7))

SIZE_ORDER = [
    'XXS', 'XS', 'S', 'M', 'L', 'XL', 'XXL', 'XXXL',
    'ALL SIZE', 'FREE SIZE', '-'
]

# Label tombol Reply Keyboard bawah layar
BTN_CARI = "🔍 Cari Stok"
BTN_DASHBOARD = "📱 Dashboard"
BTN_CEK_PESANAN = "🧾 Cek Pesanan"
BTN_BARU = "🆕 Produk Baru"
BTN_RESTOCK = "🔄 Restock"
BTN_KATALOG = "📋 Buat Katalog"
BTN_HITUNG = "🧮 Hitung Harga"
BTN_LAPORAN = "📊 Laporan"
BTN_REKAP = "📊 Rekap Harian"
BTN_PROFIL = "👤 Profil & Pengaturan"
BTN_LANGGANAN = "💎 Langganan"
BTN_PAKET = "💎 Paket Langganan"
BTN_TRIAL = "🎁 Coba Gratis 5 Hari"
BTN_TAGIHAN = "📄 Cek Tagihan"
BTN_MENU = "🏠 Menu Utama"
BTN_RIWAYAT = "📦 Riwayat Stok"
BTN_PANTAUAN = "🔔 Pantauan"
BTN_HARIAN = "📅 Perubahan Harian"
BTN_MINGGUAN = "📈 Laporan Mingguan"
BTN_TANGGAL = "🗓 Pilih Tanggal"
BTN_STATUS = "🟢 Status Bot"
BTN_BANTUAN = "❔ Bantuan"
BTN_ADMIN = "🛠 Menu Admin"
BTN_ADMIN_ACCOUNTS = "👥 Pengguna"
BTN_ADMIN_BILLING = "💳 Pembayaran & Paket"
BTN_ADMIN_USERS = "📋 Daftar Pengguna"
BTN_ADMIN_STATS = "📊 Ringkasan"
BTN_ADMIN_PAYMENTS = "💳 Cek Pembayaran"
BTN_ADMIN_PLANS = "📦 Kelola Paket"
BTN_ADMIN_PROMOS = "🏷️ Kelola Promo"
BTN_ADMIN_CHECK = "🔎 Cari ID Telegram"
BTN_ADMIN_ADD = "➕ Aktifkan Pengguna"
BTN_ADMIN_EXTEND = "⏳ Perpanjang"
BTN_ADMIN_SUSPEND = "⛔ Nonaktifkan"
BTN_ADMIN_BROADCAST = "📢 Kirim Pengumuman"
BTN_ADMIN_PLAN_ADD = "➕ Tambah Paket"
BTN_ADMIN_PLAN_EDIT = "✏️ Ubah Paket"
BTN_ADMIN_QRIS = "🧾 Cek QRIS"
ADMIN_BUTTON_ALIASES = {
    "👤 Kelola Akun": BTN_ADMIN_ACCOUNTS,
    "👥 Daftar User": BTN_ADMIN_USERS,
    "📊 Statistik": BTN_ADMIN_STATS,
    "💳 Verifikasi Pembayaran": BTN_ADMIN_PAYMENTS,
    "🔎 Cek User": BTN_ADMIN_CHECK,
    "➕ Aktifkan User": BTN_ADMIN_ADD,
    "⏳ Perpanjang User": BTN_ADMIN_EXTEND,
    "⛔ Nonaktifkan User": BTN_ADMIN_SUSPEND,
    "📢 Siapkan Broadcast": BTN_ADMIN_BROADCAST,
    "🧾 Diagnostik QRIS": BTN_ADMIN_QRIS,
}

ADMIN_ACCOUNT_BUTTONS = {
    BTN_ADMIN_ACCOUNTS, BTN_ADMIN_USERS, BTN_ADMIN_STATS, BTN_ADMIN_CHECK, BTN_ADMIN_ADD,
    BTN_ADMIN_EXTEND, BTN_ADMIN_SUSPEND, BTN_ADMIN_BROADCAST,
}
ADMIN_PAYMENT_BUTTONS = {
    BTN_ADMIN_BILLING, BTN_ADMIN_PAYMENTS, BTN_ADMIN_PLANS, BTN_ADMIN_PROMOS, BTN_ADMIN_PLAN_ADD, BTN_ADMIN_PLAN_EDIT, BTN_ADMIN_QRIS,
}
MENU_BUTTON_TEXTS = {
    BTN_CARI, BTN_DASHBOARD, BTN_CEK_PESANAN, BTN_BARU, BTN_RESTOCK, BTN_KATALOG, BTN_HITUNG,
    BTN_LAPORAN, BTN_REKAP, BTN_PROFIL, BTN_LANGGANAN, BTN_PAKET, BTN_TRIAL, BTN_TAGIHAN,
    BTN_MENU, BTN_RIWAYAT, BTN_PANTAUAN, BTN_HARIAN, BTN_MINGGUAN, BTN_TANGGAL, BTN_STATUS, BTN_BANTUAN,
    BTN_ADMIN,
} | ADMIN_ACCOUNT_BUTTONS | ADMIN_PAYMENT_BUTTONS | ADMIN_BUTTON_ALIASES.keys()


def reply_keyboard(*rows):
    # Hide after a selection while keeping Telegram's keyboard toggle available.
    keyboard = types.ReplyKeyboardMarkup(
        resize_keyboard=True, is_persistent=False, one_time_keyboard=True,
    )
    for row in rows:
        keyboard.row(*(types.KeyboardButton(label) for label in row))
    return keyboard


def get_main_keyboard(is_active=True, *, is_admin=False, can_trial=True):
    if is_active:
        rows = [
            (BTN_DASHBOARD, BTN_CEK_PESANAN),
            (BTN_CARI, BTN_RIWAYAT),
            (BTN_KATALOG, BTN_HITUNG),
            (BTN_REKAP, BTN_LAPORAN),
            (BTN_PROFIL, BTN_LANGGANAN),
            (BTN_BANTUAN,),
        ]
    else:
        rows = [
            (BTN_PAKET, BTN_TAGIHAN),
            (BTN_PROFIL, BTN_STATUS),
            (BTN_TRIAL, BTN_BANTUAN) if can_trial else (BTN_BANTUAN,),
        ]
    if is_admin:
        rows.append((BTN_ADMIN,))
    return reply_keyboard(*rows)


def admin_menu_access(message, settings):
    from payments import _is_admin_user

    private = getattr(message.chat, "type", None) == "private"
    return (
        private and settings.get("role") == "admin",
        private and _is_admin_user(message.chat.id),
    )


def _safe_cb(prefix, value):
    """Buat callback_data yang aman <= 64 byte UTF-8 (batas Telegram)."""
    raw = f"{prefix}:{value}"
    encoded = raw.encode('utf-8')
    if len(encoded) <= 64:
        return raw
    trimmed = encoded[:64].decode('utf-8', errors='ignore')
    return trimmed


def _send_long_message(bot, chat_id, text, reply_to=None, parse_mode="HTML", reply_markup=None):
    """Kirim pesan panjang, pecah jadi beberapa pesan jika > 4000 char.
    reply_markup ditempel pada potongan terakhir agar tombol selalu di paling bawah.
    """
    MAX_LEN = 4000
    if len(text) <= MAX_LEN:
        if reply_to:
            bot.reply_to(reply_to, text, parse_mode=parse_mode, reply_markup=reply_markup)
        else:
            bot.send_message(chat_id, text, parse_mode=parse_mode, reply_markup=reply_markup)
        return

    # Keep each price and its multiline Telegram quotation in one message.
    separator = '\n\n' if '<blockquote>' in text else '\n'
    lines = text.split(separator)
    chunks = []
    chunk = ""
    for line in lines:
        if chunk and len(chunk) + len(line) + len(separator) > MAX_LEN:
            chunks.append(chunk)
            chunk = line
        else:
            chunk = chunk + separator + line if chunk else line
    if chunk.strip():
        chunks.append(chunk)

    for idx, ch in enumerate(chunks):
        is_last = (idx == len(chunks) - 1)
        mk = reply_markup if is_last else None
        if idx == 0 and reply_to:
            bot.reply_to(reply_to, ch, parse_mode=parse_mode, reply_markup=mk)
        else:
            bot.send_message(chat_id, ch, parse_mode=parse_mode, reply_markup=mk)


def split_product_size(name):
    match = re.search(r"\s+SIZE\s+(?:Size\s+)?(.+)$", name, re.IGNORECASE)
    if not match:
        return name.strip(), "-"
    return name[:match.start()].strip(), re.sub(r"\s+", " ", match.group(1).strip().upper())


def _strip_size_suffix(nama):
    """Hapus akhiran 'SIZE ...' (termasuk 'SIZE Size XL' atau 'SIZE All Size')."""
    return re.sub(r'\s+SIZE\s+.*$', '', nama, flags=re.IGNORECASE).strip()


def _clean_product_name(nama):
    """Rapikan nama mentah ERP '(Couple) Abimaya Blue SIZE Size XL' -> '(Couple) Abimaya Blue (XL)'."""
    m = re.search(r'\s+SIZE\s+(?:Size\s+)?(.+)$', nama, flags=re.IGNORECASE)
    if not m:
        return nama.strip()
    base = nama[:m.start()].strip()
    sz_raw = m.group(1).strip()
    sz_up = sz_raw.upper()
    if sz_up == 'ALL SIZE':
        sz_label = 'All Size'
    elif sz_up == 'FREE SIZE':
        sz_label = 'Free Size'
    else:
        sz_label = sz_up
    return f"{base} ({sz_label})"


def _format_size_label(sz):
    """Format label ukuran agar enak dibaca ('ALL SIZE' -> 'All Size')."""
    sz_up = sz.upper()
    if sz_up == 'ALL SIZE':
        return 'All Size'
    if sz_up == 'FREE SIZE':
        return 'Free Size'
    return sz


def _ordered_sizes(sizes_dict):
    """Urutkan key ukuran dari sizes_dict tanpa ada ukuran yang terlewat."""
    ordered = [sz for sz in SIZE_ORDER if sz in sizes_dict]
    extras = sorted(sz for sz in sizes_dict.keys() if sz not in SIZE_ORDER)
    return ordered + extras


PRODUCT_COLORS = sorted((
    'Coffee Latte', 'Light Sage', 'Dusty Pink', 'Baby Pink', 'Baby Blue', 'Cool Mint', 'Deep Red',
    'Dark Grey', 'Light Grey', 'Army Green', 'Soft Pink', 'Hot Pink',
    'Dusty Purple', 'Cream Gold', 'Dark Brown', 'Dark Choco',
    'Idul Fitri', 'Light Brown', 'Broken White', 'Off White', 'Sage Green',
    'Emerald Green', 'Royal Blue', 'Sky Blue', 'Dusty Blue', 'Rose Gold',
    'Choco', 'Purple', 'Maroon', 'Navy', 'Cream', 'White', 'Black',
    'Grey', 'Green', 'Blue', 'Red', 'Pink', 'Brown', 'Orange',
    'Mustard', 'Olive', 'Tosca', 'Sage', 'Lilac', 'Mocca',
    'Charcoal', 'Lavender', 'Burgundy', 'Khaki', 'Peach', 'Coral',
    'Caramel', 'Coffee', 'Denim', 'Plum', 'Hazelnut', 'Espresso',
    'Coksu', 'Mint', 'Milo', 'Teracotta', 'Terracotta', 'Mauve', 'Nude', 'Oat',
    'Taupe', 'Stone', 'Mahogany', 'Creame', 'Latte', 'Rose', 'Peanut', 'Avocado',
    'Rosewood', 'Emerald', 'Bone', 'Vanilla', 'Cappucino', 'Almond', 'Berry',
    'Beige', 'Ocean', 'Millo', 'Army', 'Smoke', 'Matcha', 'Blush', 'Grape',
    'Wood', 'Salem', 'Dove', 'Moccachino', 'Butter', 'Lemon', 'Midnight',
    'Pistacio', 'Orchid', 'Cherry', 'Terracota', 'Frappucino', 'Turqoise',
    'Redwood', 'Gold', 'Walnut', 'Sand', 'Mocha',
), key=len, reverse=True)


def split_product_color(base, colors=PRODUCT_COLORS):
    normalized = base.casefold()
    for color in colors:
        if normalized.endswith(" " + color.casefold()):
            return base[:-len(color)].rstrip(), color
    return base, ""


def _group_products_by_variant(products):
    """
    Kelompokkan produk berdasarkan varian (nama tanpa SIZE) dan warna.
    Input: list of (nama, {stock, harga})
    Output: dict {(base_name, harga): {warna: {size: stock}}}
    """
    groups = defaultdict(lambda: defaultdict(dict))

    for nama, info in products:
        base, size = split_product_size(nama)

        color = info.get("color")
        if color and base.casefold().endswith(" " + color.casefold()):
            variant_base = base[:-len(color)].rstrip()
        else:
            variant_base, color = split_product_color(base)
        groups[variant_base, info['harga']][color or "-"][size] = info['stock']

    return groups


def _common_category_prefix(groups):
    first_name, _ = next(iter(groups))
    category = re.match(r"^\([^)]+\)\s+", first_name)
    if category and all(name.startswith(category[0]) for name, _ in groups):
        return category[0]
    return ""


def is_defect_variant(name, status=""):
    return bool(
        re.search(r"\[\s*defect\s*\]|\(\s*defect\s*\)", name or "", re.IGNORECASE)
        or re.match(r"^[\s(\[]*defect\b", name or "", re.IGNORECASE)
        or re.match(r"^[\s(\[]*defect\b", status or "", re.IGNORECASE)
    )


def _parse_day_bucket(dt_str):
    """Ubah ISO timestamp ke (iso_date_sort_key, label_tanggal, jam_wib)."""
    try:
        dt = datetime.fromisoformat(dt_str.replace('Z', '+00:00')).astimezone(WIB)
        return dt.strftime('%Y-%m-%d'), dt.strftime('%d %b %Y'), dt.strftime('%H:%M')
    except Exception:
        return '0000-00-00', 'Unknown', ''


def _is_user_active(settings):
    if settings.get('role') == 'admin':
        return True, datetime(2099, 12, 31, tzinfo=timezone.utc)
    valid_until_str = settings.get('valid_until', '2000-01-01T00:00:00Z')
    try:
        valid_until = datetime.fromisoformat(valid_until_str.replace('Z', '+00:00'))
        if valid_until.tzinfo is None:
            valid_until = valid_until.replace(tzinfo=timezone.utc)
    except Exception:
        valid_until = datetime(2000, 1, 1, tzinfo=timezone.utc)
    return datetime.now(timezone.utc) <= valid_until, valid_until


def _can_use_trial(settings):
    """Cek apakah user benar-benar baru dan belum pernah memakai trial/langganan/suspend."""
    if settings.get('role') == 'admin':
        return False
    trial_origin = datetime(2000, 1, 1, tzinfo=timezone.utc)
    raw_until = settings.get("valid_until")
    try:
        valid_until = datetime.fromisoformat(raw_until.replace("Z", "+00:00")) if raw_until else trial_origin
    except ValueError:
        return False
    if valid_until.tzinfo is None:
        valid_until = valid_until.replace(tzinfo=timezone.utc)
    plan_type = (settings.get("plan_type") or "none").strip().lower()
    return valid_until == trial_origin and plan_type in ("", "none")


def _check_subscription(bot, message):
    settings = database.get_user_settings(message.chat.id)
    is_active, _ = _is_user_active(settings)
    if is_active:
        return True

    kb = types.InlineKeyboardMarkup(row_width=1)
    if _can_use_trial(settings):
        kb.add(types.InlineKeyboardButton("🎁 Aktifkan Free Trial 5 Hari", callback_data="act_trial"))
    kb.add(types.InlineKeyboardButton("💎 Pilih Paket / Perpanjang (QRIS)", callback_data="open_plans"))
    kb.add(types.InlineKeyboardButton("💬 Hubungi Admin", url="https://t.me/fianfi"))

    trial_hint = (
        "\n🎁 <b>Belum pernah coba?</b> Klik tombol <b>Free Trial 5 Hari</b> di bawah!\n"
        if _can_use_trial(settings) else ""
    )

    bot.reply_to(
        message,
        "⚠️ <b>Masa Aktif Habis / Belum Aktif</b>\n\n"
        "Aktifkan langganan untuk menikmati:\n"
        "✅ Notifikasi otomatis Restock & Produk Baru 24/7\n"
        "✅ Pencarian stok instan & buat Katalog WA 1-klik\n"
        "✅ Kalkulator harga jual otomatis semua Marketplace\n"
        f"{trial_hint}\n"
        "👇 Klik tombol di bawah untuk mulai:",
        parse_mode="HTML",
        reply_markup=kb
    )
    return False


def _check_admin(bot, message):
    settings = database.get_user_settings(message.chat.id)
    if settings.get('role') != 'admin':
        bot.reply_to(message, "❌ Akses ditolak. Perintah ini hanya untuk Admin.")
        return False
    return True


def _activate_trial_for_user(bot, chat_id, reply_to=None):
    settings = database.get_user_settings(chat_id)
    if settings.get('role') == 'admin':
        msg = "👑 Akun Admin sudah memiliki akses penuh tanpa batas."
        if reply_to:
            bot.reply_to(reply_to, msg)
        else:
            bot.send_message(chat_id, msg)
        return

    if not _can_use_trial(settings):
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("💎 Pilih Paket Langganan (QRIS)", callback_data="open_plans"))
        msg = (
            "❌ <b>Free Trial Tidak Tersedia</b>\n\n"
            "Kamu sudah pernah menggunakan Free Trial atau sudah pernah berlangganan sebelumnya.\n"
            "Silakan pilih paket langganan di bawah untuk mengaktifkan kembali akses bot:"
        )
        if reply_to:
            bot.reply_to(reply_to, msg, parse_mode="HTML", reply_markup=kb)
        else:
            bot.send_message(chat_id, msg, parse_mode="HTML", reply_markup=kb)
        return

    try:
        activated_until = database.activate_trial(chat_id)
        if activated_until:
            new_valid = datetime.fromisoformat(activated_until.replace("Z", "+00:00"))
            msg = None
        else:
            msg = "⚠️ Trial tidak dapat diaktifkan. Cek status akun lewat /profil."
    except (requests.RequestException, ValueError) as exc:
        print(f"Error activating trial: {exc}")
        msg = "⚠️ Aktivasi trial gagal. Silakan coba lagi."
    if msg:
        if reply_to:
            bot.reply_to(reply_to, msg)
        else:
            bot.send_message(chat_id, msg)
        return
    until_wib = new_valid.astimezone(WIB).strftime('%d %b %Y, %H:%M WIB')

    welcome_trial = (
        "🎉 <b>FREE TRIAL 5 HARI AKTIF!</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        f"📅 Berlaku s/d: <b>{until_wib}</b>\n\n"
        "✨ <b>Cara pakai paling gampang:</b>\n"
        "• Langsung ketik <b>nama produk</b> di chat (contoh: <code>sasmita</code>) untuk cek stok!\n"
        "• Atau gunakan <b>tombol menu</b> di bagian bawah layar.\n"
        "• Kamu juga akan otomatis menerima notifikasi saat ada produk Baru / Restock."
    )
    if reply_to:
        bot.reply_to(reply_to, welcome_trial, parse_mode="HTML", reply_markup=get_main_keyboard(True))
    else:
        bot.send_message(chat_id, welcome_trial, parse_mode="HTML", reply_markup=get_main_keyboard(True))


def _stock_query(query):
    words = re.findall(r"[^\W_]+", query.casefold())
    available_only = any(word in {"ready", "tersedia"} for word in words)
    ignored = {"warna", "warnanya", "ukuran", "ukurannya", "apa", "saja", "aja", "yang", "yg"}
    if available_only:
        ignored.update({"ready", "tersedia", "masih", "ada", "stok", "stoknya", "dong", "ya", "kak"})
    terms = [word for word in words if word not in ignored]
    if len(terms) > 1 and terms[0] == "produk":
        terms = terms[1:]
    return " ".join(terms), available_only


def _in_stock(item):
    return item.get("stock", "").strip().casefold() in ("aman", "ready")


def _matching_products(data, query):
    """Match each word independently, but never match size L against XL."""
    terms = re.findall(r"[^\W_]+", query.casefold())
    if not terms:
        return []
    sizes = {size.casefold() for size in SIZE_ORDER}
    matches = []
    for name, item in data.items():
        if is_defect_variant(name, item.get("stock")):
            continue
        _, size = split_product_size(name)
        text = f"{name} {item.get('color') or ''}".casefold()
        if all((term == size.casefold() if term in sizes else term in text) for term in terms):
            matches.append((name, item))
    return matches


def _color_hint(data, query):
    # Retain the product, model and size when suggesting other colors.
    colors = set(PRODUCT_COLORS)
    colors.update(item["color"] for item in data.values() if item.get("color"))
    for color in sorted(colors, key=len, reverse=True):
        pattern = rf"\b{re.escape(color.casefold())}\b"
        other_terms = re.sub(pattern, " ", query, count=1)
        if other_terms == query or not other_terms.strip():
            continue
        candidates = _matching_products(data, other_terms)
        available = _group_products_by_variant((k, v) for k, v in candidates if _in_stock(v))
        choices = sorted({c for row in available.values() for c in row if c != "-"})
        if choices:
            label = escape(" ".join(other_terms.split()))
            return f"\nWarna yang tersedia untuk <b>{label}</b>\n{escape(' · '.join(choices))}"
    return ""


def _stock_sizes(sizes):
    """Keep the size order stable regardless of availability."""
    parts = []
    for size in _ordered_sizes(sizes):
        label = escape(_format_size_label(size)) if size != "-" else "Stok"
        status = sizes[size].strip().casefold()
        if status == "aman":
            parts.append(f"{label}✅")
        elif status == "ready":
            parts.append(f"{label}⚠️")
        elif status in ("habis", "sold"):
            parts.append(f"<s>{label}</s>❌")
        else:
            parts.append(f"{label} ({escape(sizes[size]) or '—'})")
    return " ".join(parts)


def _run_search(bot, chat_id, query, reply_to=None):
    """Tampilkan semua ukuran yang cocok dan pintasan hitung harga jual."""
    query, available_only = _stock_query(query)
    if not query:
        msg = "🔍 Ketik nama produk dan warna, misalnya <code>nirmala latte</code>.\nUntuk stok tersedia saja, ketik <code>nirmala latte yang ready apa saja</code>."
        if reply_to:
            bot.reply_to(reply_to, msg, parse_mode="HTML")
        else:
            bot.send_message(chat_id, msg, parse_mode="HTML")
        return

    data = database.load_catalog_snapshot(with_identity=True)
    if data is None:
        msg = "⚠️ Data produk sedang dimuat dari server, coba beberapa saat lagi."
        if reply_to:
            bot.reply_to(reply_to, msg)
        else:
            bot.send_message(chat_id, msg)
        return

    matches = _matching_products(data, query)
    results = [(k, v) for k, v in matches if _in_stock(v)] if available_only else matches
    if not results:
        if matches:
            msg = f"❌ Semua varian <b>“{escape(query)}”</b> sedang habis."
        else:
            msg = f"🔍 <b>“{escape(query)}”</b> tidak ditemukan di katalog."
        msg += _color_hint(data, query) or "\nCoba kurangi kata kunci, warna, atau ukuran."
        if reply_to:
            bot.reply_to(reply_to, msg, parse_mode="HTML")
        else:
            bot.send_message(chat_id, msg, parse_mode="HTML")
        return

    groups = _group_products_by_variant(results)
    available = sum(_in_stock(item) for _, item in results)
    prefix = _common_category_prefix(groups)
    summary = f"{available}/{len(matches)} varian tersedia"
    if prefix:
        summary = f"{prefix.strip()[1:-1]} · {summary}"
    lines = [
        f'🔍 <b>Hasil Pencarian “{escape(query)}”</b>',
        escape(summary),
        '✅ Aman   ⚠️ Ready (maks. 1)' + ('' if available_only else '   ❌ Habis'),
        '━━━━━━━━━━━━━━━━━━━━━',
    ]
    for variant_base, harga in sorted(groups):
        lines.append(f"<b>{escape(variant_base.removeprefix(prefix))}</b>  ·  {escape(harga)}")
        colors = groups[variant_base, harga]
        width = max(map(len, colors))
        for color, sizes in sorted(colors.items()):
            # Telegram supports strikethrough outside monospace spans only.
            label = f"<code>{escape(color.ljust(width))} :</code> " if color != "-" else ""
            lines.append(label + _stock_sizes(sizes))
        lines.append("")
    reply = "\n".join(lines).rstrip()
    kb = types.InlineKeyboardMarkup()
    price_query = f"ready {query}" if available_only else query
    kb.add(types.InlineKeyboardButton("🧮 Hitung Harga Jual", callback_data=_safe_cb("qhitung", price_query)))

    _send_long_message(bot, chat_id, reply, reply_to=reply_to, reply_markup=kb)


def _run_katalog(bot, chat_id, query, reply_to=None):
    """Generate katalog bersih khusus pembeli WA (tanpa menyebut supplier Ventedaily)."""
    query = " ".join(query.casefold().split())
    if not query:
        msg = "⚠️ Ketik nama produk/koleksi yang ingin dibuatkan katalog.\nContoh: <code>/katalog sasmita</code>"
        if reply_to:
            bot.reply_to(reply_to, msg, parse_mode="HTML")
        else:
            bot.send_message(chat_id, msg, parse_mode="HTML")
        return

    data = database.load_catalog_snapshot(with_identity=True)
    if data is None:
        bot.send_message(chat_id, "⚠️ Data produk belum tersedia.")
        return

    query, _ = _stock_query(query)
    results = _matching_products(data, query)
    ready = [(k, v) for k, v in results if _in_stock(v)]

    if not ready:
        msg = f"📭 Tidak ada produk <b>\"{escape(query)}\"</b> yang ready saat ini."
        if reply_to:
            bot.reply_to(reply_to, msg, parse_mode="HTML")
        else:
            bot.send_message(chat_id, msg, parse_mode="HTML")
        return

    settings = database.get_user_settings(chat_id)
    markup_type = settings.get('markup_type', 'percent')
    markup_value = float(settings.get('markup_value', 0))
    admin_fee = float(settings.get('admin_fee', 6.5))
    has_markup = markup_value > 0

    reply = "🛍️ <b>KATALOG PRODUK READY</b>\n"
    reply += f"📅 Update: {datetime.now(WIB).strftime('%d %b %Y | %H:%M WIB')}\n"
    reply += "━━━━━━━━━━━━━━━━━━━━━\n\n"

    groups = _group_products_by_variant(ready)

    for variant_base, harga_str in sorted(groups):
        colors = groups[variant_base, harga_str]

        if has_markup:
            calc = calculator.calculate_price(harga_str, markup_value, markup_type, admin_fee, config.BIAYA_TAMBAHAN)
            price_label = calculator.format_price(calc['harga_jual']) if calc else harga_str
        else:
            # Jika belum set markup, minimal tambahkan biaya tambahan tapi nanti beri peringatan terpisah
            modal_plus = calculator.parse_price(harga_str) + config.BIAYA_TAMBAHAN
            price_label = calculator.format_price(modal_plus) if modal_plus > 0 else harga_str

        reply += f"✨ <b>{escape(variant_base)}</b> — {price_label}\n"
        for warna in sorted(colors.keys()):
            sizes = colors[warna]
            size_display = []
            for sz in _ordered_sizes(sizes):
                stock = sizes[sz].lower()
                icon = "✅" if stock == "aman" else "⚡"
                sz_lbl = _format_size_label(sz)
                if sz_lbl != "-":
                    size_display.append(f"{sz_lbl}{icon}")
                else:
                    size_display.append(f"Ready{icon}")

            if size_display:
                if warna != "-":
                    reply += f"  • {escape(warna)}: {' '.join(size_display)}\n"
                else:
                    reply += f"  • {' '.join(size_display)}\n"
        reply += "\n"

    reply += "━━━━━━━━━━━━━━━━━━━━━\n"
    reply += "<i>Ket: ✅ Tersedia | ⚡ Stok Terbatas</i>\n"
    reply += "📱 <b>Minat? Silakan chat untuk order sebelum kehabisan ya!</b>"

    _send_long_message(bot, chat_id, reply, reply_to=reply_to)

    # Jika reseller belum mengatur profit, kirim catatan pengaman di bubble terpisah agar tidak salah forward harga modal!
    if not has_markup:
        kb_warn = types.InlineKeyboardMarkup()
        kb_warn.add(types.InlineKeyboardButton("💰 Atur Target Profit Default", callback_data="set_profit"))
        bot.send_message(
            chat_id,
            "⚠️ <b>Catatan Reseller (Jangan ikut di-forward):</b>\n"
            "Kamu belum mengatur Target Profit (masih <b>0%</b>), sehingga harga pada katalog di atas masih memakai <b>Harga Modal</b>.\n\n"
            "Klik tombol di bawah agar setiap buat katalog otomatis memakai harga jualmu!",
            parse_mode="HTML",
            reply_markup=kb_warn
        )


def _save_profit_setting(bot, message, value):
    try:
        profit_type, profit = calculator.parse_profit(value)
    except ValueError:
        bot.reply_to(message, "❌ Format salah. Contoh: 20% atau 30.000.")
        return

    if not database.set_user_markup(message.chat.id, profit_type, profit):
        bot.reply_to(message, "⚠️ Target profit gagal disimpan. Silakan coba lagi.")
        return

    label = f"{profit:g}%" if profit_type == "percent" else calculator.format_price(profit)
    bot.reply_to(message, f"✅ Target profit default disimpan: <b>{label}</b>", parse_mode="HTML")


def _run_hitung(bot, chat_id, raw_args_text, reply_to=None):
    """Jalankan kalkulator harga jual marketplace."""
    tokens = raw_args_text.strip().split()
    if not tokens:
        msg = (
            "🧮 <b>KALKULATOR HARGA JUAL</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "Ketik nama produk diikuti target profit (opsional):\n\n"
            "• <code>/hitung sasmita 20%</code> (profit 20%)\n"
            "• <code>/hitung ziva 30000</code> (profit Rp 30.000)\n"
            "• <code>/hitung sasmita</code> (pakai profit default)\n\n"
            f"💡 Biaya packing/tambahan: {calculator.format_price(config.BIAYA_TAMBAHAN)}/pcs"
        )
        if reply_to:
            bot.reply_to(reply_to, msg, parse_mode="HTML")
        else:
            bot.send_message(chat_id, msg, parse_mode="HTML")
        return

    data = database.load_catalog_snapshot(with_identity=True)
    if data is None:
        bot.send_message(chat_id, "⚠️ Data produk belum tersedia.")
        return

    profit_str = None
    profit_val = 0
    profit_type = 'percent'
    query = " ".join(tokens).lower()

    last_arg = tokens[-1]
    if len(tokens) >= 2 and (last_arg.endswith("%") or calculator.is_nominal_amount(last_arg)):
        try:
            profit_type, profit_val = calculator.parse_profit(last_arg)
        except ValueError:
            bot.send_message(chat_id, "❌ Target profit tidak valid. Contoh: 20% atau 30.000.")
            return
        if profit_type == "percent" or profit_val >= 100:
            profit_str = last_arg
            query = " ".join(tokens[:-1]).lower()

    query, available_only = _stock_query(query)
    if not query:
        bot.send_message(chat_id, "⚠️ Masukkan nama produk. Contoh: <code>/hitung sasmita 20%</code>", parse_mode="HTML")
        return

    results = _matching_products(data, query)
    if available_only:
        results = [(k, v) for k, v in results if _in_stock(v)]
    if not results:
        msg = (f"❌ Tidak ada stok tersedia untuk <b>“{escape(query)}”</b>." if available_only
               else f"❌ Produk <b>“{escape(query)}”</b> tidak ditemukan.")
        if reply_to:
            bot.reply_to(reply_to, msg, parse_mode="HTML")
        else:
            bot.send_message(chat_id, msg, parse_mode="HTML")
        return

    settings = database.get_user_settings(chat_id)
    used_simulation = False

    if profit_str is None:
        profit_type = settings.get('markup_type', 'percent')
        profit_val = float(settings.get('markup_value', 0))
        if profit_val <= 0:
            # Berikan simulasi 20% otomatis agar user langsung mendapat gambaran tanpa buntu
            profit_type = 'percent'
            profit_val = 20.0
            used_simulation = True

    profit_label = f"{profit_val:g}%" if profit_type == 'percent' else f"Rp {int(profit_val):,}".replace(",", ".")
    default_mp = settings.get('marketplace', 'shopee')
    user_fee = float(settings.get('admin_fee', 6.5))
    mp_name = calculator.MARKETPLACES.get(default_mp, calculator.MARKETPLACES['shopee'])['name']
    biaya = config.BIAYA_TAMBAHAN

    groups = _group_products_by_variant(results)
    prefix = _common_category_prefix(groups)
    model_prices = defaultdict(dict)
    for (model, cost), colors in groups.items():
        model_prices[model][cost] = colors

    reply = (
        f"🧮 <b>“{escape(query)}”</b> · {len(model_prices)} model{' · Stok tersedia' if available_only else ''}\n"
        f"🏪 {mp_name} · Admin {user_fee:g}%\n"
        f"🎯 Target Profit: <b>{profit_label}</b>{' <i>(Simulasi)</i>' if used_simulation else ''}\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
    )

    for model, prices in sorted(model_prices.items()):
        reply += f"<b>{escape(model.removeprefix(prefix))}</b>\n"
        for cost in sorted(prices, key=calculator.parse_price):
            colors = prices[cost]
            if len(prices) > 1:
                variants = []
                for color, sizes in sorted(colors.items()):
                    labels = ", ".join(_format_size_label(s) for s in _ordered_sizes(sizes) if s != "-")
                    variants.append(f"{color if color != '-' else ''} {labels}".strip())
                reply += escape(" · ".join(variants)) + "\n"
            sold_out = all(
                stock.strip().casefold() in ("habis", "sold")
                for sizes in colors.values() for stock in sizes.values()
            )
            calc = calculator.calculate_price(cost, profit_val, profit_type, user_fee, biaya)
            if not calc:
                reply += "Harga modal belum tersedia\n\n"
                continue
            reply += (
                f"🏷️ <b>HARGA JUAL  {calculator.format_price(calc['harga_jual'])}</b>{' · ❌ Habis' if sold_out else ''}\n"
                "<blockquote><i>Rincian per item</i>\n"
                f"Harga produk  {calculator.format_price(calc['modal_vente'])}\n"
                f"Biaya tambahan  {calculator.format_price(biaya)}\n"
                f"Total modal  {calculator.format_price(calc['modal'])}\n"
                f"Potongan {mp_name}  {calculator.format_price(calc['admin_fee'])}\n"
                f"Laba bersih  {calculator.format_price(calc['actual_profit'])}</blockquote>\n\n"
            )

    costs = {cost for _, cost in groups}
    harga_str = next(iter(costs)) if len(costs) == 1 else ""
    if calculator.parse_price(harga_str):
        reply += "━━━━━━━━━━━━━━━━━━━━━\n🏪 <b>Perbandingan marketplace</b>\n"
        for mp_key in ['shopee', 'tokopedia', 'tiktok', 'lazada']:
            mp_info = calculator.MARKETPLACES[mp_key]
            fee = user_fee if mp_key == default_mp else mp_info['fee']
            comp = calculator.calculate_price(harga_str, profit_val, profit_type, fee, biaya)
            if not comp:
                continue
            marker = " ⬅️" if mp_key == default_mp else ""
            icon = '🟠' if mp_key == 'shopee' else '🟢' if mp_key == 'tokopedia' else '⚫' if mp_key == 'tiktok' else '🔵'
            reply += (
                f"{icon} {mp_info['name']} ({fee}%){marker}\n"
                f"   Jual {calculator.format_price(comp['harga_jual'])} · Laba {calculator.format_price(comp['actual_profit'])}\n"
            )

    if used_simulation:
        reply += "\n<i>ℹ️ Menampilkan simulasi profit 20%. Klik tombol di bawah untuk menyimpan profit default kamu.</i>"

    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("💰 Ubah Target Profit", callback_data="set_profit"),
        types.InlineKeyboardButton("🛒 Ubah Marketplace", callback_data="set_mp"),
    )

    _send_long_message(bot, chat_id, reply, reply_to=reply_to, reply_markup=kb)


def _generate_report(bot, chat_id, reply_to=None):
    """Generate laporan mingguan produk baru & restock (7 hari terakhir)."""
    new_events = database.get_events('new', 7)
    restock_events = database.get_events('restock', 7)

    data = database.load_catalog_snapshot()
    total_produk = len(data) if data else 0

    if data:
        aman_count = sum(1 for v in data.values() if v.get('stock', '').lower() == 'aman')
        ready_count = sum(1 for v in data.values() if v.get('stock', '').lower() == 'ready')
        habis_count = sum(1 for v in data.values() if v.get('stock', '').lower() == 'habis')
    else:
        aman_count = ready_count = habis_count = 0

    reply = (
        f"📊 <b>LAPORAN MINGGUAN (7 HARI)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📅 {datetime.now(WIB).strftime('%d %b %Y | %H:%M WIB')}\n\n"
        f"📦 <b>Total Varian Dipantau:</b> {total_produk}\n"
        f"   ✅ Aman: <b>{aman_count}</b>\n"
        f"   ⚠️ Ready (Terbatas): <b>{ready_count}</b>\n"
        f"   ❌ Habis: <b>{habis_count}</b>\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"🆕 <b>Produk Baru (7 hari):</b> {len(new_events)}\n"
    )

    if new_events:
        for ev in new_events[:10]:
            reply += f"  • {_clean_product_name(ev['nama'])} — {ev.get('harga', '-')}\n"
        if len(new_events) > 10:
            reply += f"  <i>... dan {len(new_events) - 10} lainnya</i>\n"

    reply += f"\n🔄 <b>Produk Restock (7 hari):</b> {len(restock_events)}\n"

    if restock_events:
        restock_count = defaultdict(int)
        for ev in restock_events:
            base_name = _strip_size_suffix(ev['nama'])
            restock_count[base_name] += 1

        for ev in restock_events[:10]:
            reply += f"  • {_clean_product_name(ev['nama'])} — {ev.get('harga', '-')}\n"
        if len(restock_events) > 10:
            reply += f"  <i>... dan {len(restock_events) - 10} lainnya</i>\n"

        top_restock = sorted(restock_count.items(), key=lambda x: x[1], reverse=True)[:5]
        if top_restock:
            reply += "\n🔥 <b>Paling Sering Restock (Laris):</b>\n"
            for name, cnt in top_restock:
                reply += f"  🏆 {name} ({cnt}x varian restock)\n"

    reply += "\n━━━━━━━━━━━━━━━━━━━━━\n💡 <i>Laporan otomatis dikirim setiap Senin 08:00 WIB</i>"

    _send_long_message(bot, chat_id, reply, reply_to=reply_to)


def send_weekly_report(bot, chat_id):
    """Dipanggil oleh scheduler di monitor.py setiap Senin jam 08:00 WIB."""
    _generate_report(bot, chat_id)


def _render_events_list(bot, chat_id, event_type, days, title_emoji, title_text, empty_label, reply_to=None):
    """Helper rapi untuk /baru dan /restock dengan urutan tanggal kronologis."""
    events = database.get_events(event_type, days)
    kb = types.InlineKeyboardMarkup(row_width=3)
    prefix = "ev_baru" if event_type == 'new' else "ev_restock"
    kb.add(
        types.InlineKeyboardButton("📅 Hari Ini", callback_data=f"{prefix}:1"),
        types.InlineKeyboardButton("📅 3 Hari", callback_data=f"{prefix}:3"),
        types.InlineKeyboardButton("📅 7 Hari", callback_data=f"{prefix}:7"),
    )

    if not events:
        msg = f"📭 Belum ada {empty_label} dalam <b>{days} hari</b> terakhir."
        if reply_to:
            bot.reply_to(reply_to, msg, parse_mode="HTML", reply_markup=kb)
        else:
            bot.send_message(chat_id, msg, parse_mode="HTML", reply_markup=kb)
        return

    reply = f"{title_emoji} <b>{title_text} ({days} HARI TERAKHIR)</b>\n━━━━━━━━━━━━━━━━━━━━━\n\n"

    by_day = defaultdict(list)
    day_labels = {}
    for ev in events:
        sort_key, day_lbl, time_str = _parse_day_bucket(ev.get('detected_at', ''))
        by_day[sort_key].append((ev, time_str))
        day_labels[sort_key] = day_lbl

    count = 0
    for sort_key in sorted(by_day.keys(), reverse=True):
        items = by_day[sort_key]
        reply += f"📅 <b>{day_labels[sort_key]}</b>\n"
        for ev, time_str in items:
            count += 1
            if count > 30:
                reply += f"  <i>... dan {len(events) - 30} varian lainnya.</i>\n"
                break
            time_label = f" <i>({time_str})</i>" if time_str else ""
            clean_nm = _clean_product_name(ev['nama'])
            if event_type == 'restock':
                reply += f"  {count}. ✅ <b>{clean_nm}</b>{time_label}\n     Habis ➡️ {ev.get('stock','-')} | {ev.get('harga','-')}\n"
            else:
                reply += f"  {count}. 🆕 <b>{clean_nm}</b>{time_label}\n     Stok: {ev.get('stock','-')} | {ev.get('harga','-')}\n"
        reply += "\n"
        if count > 30:
            break

    reply += f"📊 Total: <b>{len(events)} varian</b>\n<i>💡 Ketik nama produk untuk cek stok lengkapnya.</i>"
    _send_long_message(bot, chat_id, reply, reply_to=reply_to, reply_markup=kb)


def _render_perubahan(bot, chat_id, filter_type=None, days=1, show_all=False, specific_date=None, reply_to=None):
    """Render laporan /perubahan dengan urutan tanggal kronologis dan tombol filter cepat."""
    events = database.get_events(filter_type, days, specific_date)

    period = specific_date or 1
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("✅ Restock", callback_data=f"perub:restock:{period}"),
        types.InlineKeyboardButton("❌ Habis", callback_data=f"perub:habis:{period}"),
        types.InlineKeyboardButton("🆕 Baru", callback_data=f"perub:new:{period}"),
        types.InlineKeyboardButton("💰 Harga", callback_data=f"perub:price_change:{period}"),
    )
    kb.row(
        types.InlineKeyboardButton("📋 Semua Perubahan" if specific_date else "📋 Semua Hari Ini", callback_data=f"perub:all:{period}"),
        types.InlineKeyboardButton("📊 Laporan 7 Hari", callback_data="perub:mingguan:7"),
    )

    if not events:
        filter_name = {
            'habis': 'produk HABIS',
            'restock': 'produk RESTOCK',
            'price_change': 'perubahan HARGA',
            'new': 'PRODUK BARU'
        }.get(filter_type, 'perubahan stok')
        rentang = f"tanggal {specific_date}" if specific_date else f"{days} hari terakhir"
        msg = f"📭 Belum ada data {filter_name} pada {rentang}."
        if reply_to:
            bot.reply_to(reply_to, msg, parse_mode="HTML", reply_markup=kb)
        else:
            bot.send_message(chat_id, msg, parse_mode="HTML", reply_markup=kb)
        return

    by_day = defaultdict(lambda: defaultdict(list))
    day_labels = {}
    total_events = defaultdict(int)

    for ev in events:
        sort_key, day_lbl, time_str = _parse_day_bucket(ev.get('detected_at', ''))
        ev_type = ev.get('event_type')
        if ev_type == 'baru':
            ev_type = 'new'
        by_day[sort_key][ev_type].append((ev, time_str))
        day_labels[sort_key] = day_lbl
        total_events[ev_type] += 1

    is_specific = filter_type is not None
    title_map = {
        'restock': ('✅', 'RESTOCK'),
        'new': ('🆕', 'PRODUK BARU'),
        'habis': ('❌', 'JADI HABIS'),
        'price_change': ('💰', 'PERUBAHAN HARGA'),
    }

    if specific_date:
        try:
            date_str = datetime.strptime(specific_date, "%Y-%m-%d").strftime("%d %b %Y")
        except Exception:
            date_str = specific_date
        reply = f"📋 <b>LAPORAN PERUBAHAN ({date_str})</b>\n"
    else:
        reply = f"📋 <b>LAPORAN PERUBAHAN ({days} HARI)</b>\n"

    reply += "━━━━━━━━━━━━━━━━━━━━━\n\n"

    for sort_key in sorted(by_day.keys(), reverse=True):
        day = day_labels[sort_key]
        day_data = by_day[sort_key]

        if is_specific:
            items = day_data.get(filter_type, [])
            if not items:
                continue
            icon, label_title = title_map.get(filter_type, ('📌', filter_type.upper()))
            reply += f"📅 <b>{day} — {icon} {label_title} ({len(items)})</b>\n"

            for idx, (ev, time_str) in enumerate(items):
                if not show_all and idx >= 30:
                    reply += f"  <i>... dan {len(items) - 30} lainnya.</i>\n"
                    break
                time_label = f" ({time_str})" if time_str else ""
                clean_nm = _clean_product_name(ev['nama'])
                if filter_type == 'habis':
                    reply += f"  {idx+1}. {clean_nm}{time_label}\n     {ev.get('stock','-')} ➡️ Habis | {ev.get('harga','-')}\n"
                elif filter_type == 'restock':
                    reply += f"  {count_or_idx(idx)}. {clean_nm}{time_label}\n     Habis ➡️ {ev.get('stock','-')} | {ev.get('harga','-')}\n"
                elif filter_type == 'price_change':
                    reply += f"  {idx+1}. {clean_nm}{time_label}\n     {ev.get('stock','-')} ➡️ {ev.get('harga','-')}\n"
                elif filter_type == 'new':
                    reply += f"  {idx+1}. {clean_nm}{time_label}\n     Stok: {ev.get('stock','-')} | {ev.get('harga','-')}\n"
            reply += "\n"
        else:
            reply += f"📅 <b>{day}</b>\n"
            day_summary = []
            for ev_t, (icon, _) in title_map.items():
                cnt = len(day_data.get(ev_t, []))
                lbl = {'restock': 'restock', 'new': 'baru', 'habis': 'habis', 'price_change': 'harga'}[ev_t]
                day_summary.append(f"{icon} {cnt} {lbl}")
            reply += "  " + " | ".join(day_summary) + "\n\n"

            if days == 1 or specific_date:
                for ev_t, (icon, title) in title_map.items():
                    items = day_data.get(ev_t, [])
                    if not items:
                        continue
                    reply += f"{icon} <b>{title} ({len(items)}):</b>\n"
                    for idx, (ev, time_str) in enumerate(items):
                        if not show_all and idx >= 10:
                            reply += f"  <i>... dan {len(items) - 10} lainnya.</i>\n"
                            break
                        time_label = f" ({time_str})" if time_str else ""
                        clean_nm = _clean_product_name(ev['nama'])
                        if ev_t == 'habis':
                            reply += f"  {idx+1}. {clean_nm}{time_label} — {ev.get('harga','-')}\n"
                        elif ev_t == 'restock':
                            reply += f"  {idx+1}. {clean_nm}{time_label} ➡️ {ev.get('stock','-')} ({ev.get('harga','-')})\n"
                        elif ev_t == 'price_change':
                            reply += f"  {idx+1}. {clean_nm}{time_label}: {ev.get('stock','-')} ➡️ {ev.get('harga','-')}\n"
                        elif ev_t == 'new':
                            reply += f"  {idx+1}. {clean_nm}{time_label} — {ev.get('stock','-')} ({ev.get('harga','-')})\n"
                    reply += "\n"

    reply += "━━━━━━━━━━━━━━━━━━━━━\n"
    if is_specific:
        reply += f"📊 Total: <b>{len(events)} varian</b>\n"
    else:
        total_summary = []
        if total_events['restock']: total_summary.append(f"+{total_events['restock']} restock")
        if total_events['new']: total_summary.append(f"+{total_events['new']} baru")
        if total_events['habis']: total_summary.append(f"-{total_events['habis']} habis")
        if total_events['price_change']: total_summary.append(f"{total_events['price_change']} harga")
        reply += f"📊 Ringkasan: " + (", ".join(total_summary) if total_summary else "0 perubahan")

    _send_long_message(bot, chat_id, reply, reply_to=reply_to, reply_markup=kb)


def count_or_idx(idx):
    return idx + 1


def register_handlers(bot):
    import daily_recap

    _broadcast_pending = {}
    admin_drafts = {}
    admin_lock = Lock()
    profile_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="admin-profile")
    search_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="admin-search")
    user_searches = {}

    @lru_cache(maxsize=512)
    def lookup_profile(chat_id, time_bucket):
        # Only cache the public fields needed for the admin menu.
        chat = bot.get_chat(int(chat_id))
        name = " ".join(f"{chat.first_name or ''} {chat.last_name or ''}".split())
        return chat.username or "", name, bool(chat.has_private_forwards)

    def admin_profiles(chat_ids):
        # Limit the wait for the whole page, even if Telegram is slow.
        bucket = int(time.monotonic() // 300)
        pending = {key: profile_pool.submit(lookup_profile, key, bucket) for key in chat_ids}
        done, unfinished = wait(pending.values(), timeout=4)
        for task in unfinished:
            task.cancel()
        profiles = {}
        for key, task in pending.items():
            if task in done:
                try:
                    profiles[key] = task.result()
                except (apihelper.ApiException, requests.RequestException, ValueError):
                    continue
        return profiles

    # =====================
    # /start dan /help
    # =====================
    @bot.message_handler(commands=['start', 'menu', 'help'])
    def send_welcome(message):
        chat_id = message.chat.id
        clear_admin_draft(chat_id)
        cmd = message.text.split()[0].split("@", 1)[0].lower()

        args = message.text.split()
        ref_id = None
        if cmd == '/start' and len(args) > 1 and args[1].startswith('ref_'):
            ref_id = args[1].replace('ref_', '')

        settings = database.get_user_settings(chat_id)

        if ref_id and str(ref_id) != str(chat_id) and not settings.get('referred_by'):
            database.set_referred_by(chat_id, ref_id)
            settings['referred_by'] = ref_id

        is_active, valid_until = _is_user_active(settings)

        has_admin_menu = any(admin_menu_access(message, settings))
        if is_active:
            sisa_info = (
                "Unlimited (Admin)"
                if settings.get('role') == 'admin'
                else f"{max(0, (valid_until - datetime.now(timezone.utc)).days)} hari lagi"
            )
            help_text = (
                "🤖 <b>VENTEDAILY STOCK MONITOR</b>\n"
                f"🟢 Status Akun: <b>Aktif ({sisa_info})</b>\n"
                "\nKetuk ikon keyboard di kolom pesan untuk membuka atau menutup tombol. "
                "Ketik /menu untuk kembali ke menu utama.\n"
                "Untuk cek stok cepat, ketik nama produk seperti <code>sasmita</code>.\n\n"
                "• <b>Dashboard</b> dan <b>Cek Pesanan</b> membuka Mini App.\n"
                "• <b>Riwayat Stok</b> memuat produk baru, restock, dan pantauan.\n"
                "• <b>Rekap Harian</b> dikirim otomatis pukul 18.00 WIB. Ketik /rekap untuk membukanya lagi.\n"
                "• <b>Laporan</b> memuat perubahan harian, laporan mingguan, dan pilihan tanggal.\n"
                "• <b>Langganan</b> memuat pilihan paket dan cek tagihan."
            )
            bot.reply_to(message, help_text, parse_mode="HTML", reply_markup=get_main_keyboard(True, is_admin=has_admin_menu))
        else:
            # Ambil harga paket termurah secara dinamis jika tersedia
            promo_line = "Lihat harga terbaru di menu Langganan."
            try:
                import payments as _pay
                plans = _pay.get_active_plans(chat_id)
                if plans:
                    cheapest = min(plans, key=lambda p: int(p.get('price', 9999999)))
                    promo_line = (
                        f"Paket mulai <b>{_pay._format_rupiah(int(cheapest['price']))}</b> "
                        f"({cheapest['duration_days']} hari)"
                    )
            except Exception:
                pass

            can_trial = _can_use_trial(settings)
            kb = types.InlineKeyboardMarkup(row_width=1)
            if can_trial:
                kb.add(types.InlineKeyboardButton("🎁 Aktifkan Free Trial 5 Hari (Gratis!)", callback_data="act_trial"))
            kb.add(types.InlineKeyboardButton("💎 Lihat Paket Langganan (QRIS)", callback_data="open_plans"))
            kb.add(types.InlineKeyboardButton("💬 Tanya Admin (@fianfi)", url="https://t.me/fianfi"))

            trial_section = (
                "\n🎁 <b>COBA GRATIS 5 HARI!</b>\n"
                "Klik tombol <b>Aktifkan Free Trial</b> di bawah untuk langsung mencoba semua fitur secara gratis.\n"
                if can_trial else ""
            )

            welcome_msg = (
                "👋 <b>Selamat datang di Ventedaily Monitor Bot!</b>\n\n"
                "Asisten otomatis andalan reseller Ventedaily:\n"
                "✅ <b>Cek Stok Super Cepat:</b> Tinggal ketik nama produk, stok per warna & ukuran langsung tampil rapi.\n"
                "✅ <b>Katalog WA 1-Klik:</b> Buat teks katalog bersih siap kirim ke pembeli otomatis dengan harga jualmu.\n"
                "✅ <b>Notifikasi Real-Time 24/7:</b> Info instan begitu ada Restock & Produk Baru.\n"
                "✅ <b>Kalkulator Marketplace:</b> Hitung otomatis harga jual + potongan admin Shopee, TikTok, Tokopedia, Lazada.\n\n"
                f"💳 {promo_line}\n"
                f"{trial_section}\n"
                f"🆔 ID Telegram kamu: <code>{chat_id}</code>"
            )
            bot.reply_to(message, welcome_msg, parse_mode="HTML", reply_markup=kb)
            if cmd in ('/start', '/menu'):
                bot.send_message(
                    chat_id,
                    "Pilih tombol untuk mengelola akun atau langganan. Ketuk ikon keyboard di kolom pesan "
                    "untuk membuka atau menutup tombol.",
                    reply_markup=get_main_keyboard(False, is_admin=has_admin_menu, can_trial=can_trial)
                )

    # =====================
    # /trial
    # =====================
    @bot.message_handler(commands=['trial'])
    def handle_trial(message):
        _activate_trial_for_user(bot, message.chat.id, reply_to=message)

    # =====================
    # /status
    # =====================
    @bot.message_handler(commands=['status', 'cek'])
    def handle_status(message):
        data = database.load_catalog_snapshot()
        if data:
            total_items = len(data)
            aman_c = sum(1 for v in data.values() if v.get('stock', '').lower() == 'aman')
            ready_c = sum(1 for v in data.values() if v.get('stock', '').lower() == 'ready')
            habis_c = sum(1 for v in data.values() if v.get('stock', '').lower() == 'habis')

            upd_str = database.get_snapshot_updated_at()
            if upd_str:
                try:
                    updated = datetime.fromisoformat(upd_str.replace('Z', '+00:00')).astimezone(WIB)
                    last_check = updated.strftime('%d %b %Y, %H:%M:%S WIB')
                except Exception:
                    last_check = "baru saja"
            else:
                last_check = "tidak diketahui"

            reply = (
                f"🟢 <b>Server Berjalan Normal!</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"📦 Total Varian Dipantau: <b>{total_items}</b>\n"
                f"   • ✅ Aman: <b>{aman_c}</b>\n"
                f"   • ⚠️ Ready: <b>{ready_c}</b>\n"
                f"   • ❌ Habis: <b>{habis_c}</b>\n\n"
                f"⏱️ Update Terakhir: <b>{last_check}</b>\n"
                f"🔄 Interval Cek: Setiap <b>{config.CHECK_INTERVAL} menit</b>"
            )
        else:
            reply = "🟡 Server berjalan, sedang mengambil data produk pertama kali..."
        bot.reply_to(message, reply, parse_mode="HTML")

    # =====================
    # /cari [nama]
    # =====================
    @bot.message_handler(commands=['cari'])
    def handle_cari(message):
        if not _check_subscription(bot, message):
            return
        query = re.sub(r'^/cari(@\S+)?', '', message.text, flags=re.IGNORECASE).strip()
        _run_search(bot, message.chat.id, query, reply_to=message)

    # =====================
    # /baru [hari]
    # =====================
    @bot.message_handler(commands=['baru'])
    def handle_baru(message):
        if not _check_subscription(bot, message):
            return
        args = message.text.split()
        days = int(args[1]) if len(args) > 1 and args[1].isdigit() else 1
        _render_events_list(bot, message.chat.id, 'new', days, "🆕", "PRODUK BARU", "produk baru", reply_to=message)

    # =====================
    # /restock [hari]
    # =====================
    @bot.message_handler(commands=['restock'])
    def handle_restock(message):
        if not _check_subscription(bot, message):
            return
        args = message.text.split()
        days = int(args[1]) if len(args) > 1 and args[1].isdigit() else 1
        _render_events_list(bot, message.chat.id, 'restock', days, "🔄", "PRODUK RESTOCK", "produk restock", reply_to=message)

    # =====================
    # /setmp [marketplace] [fee%]
    # =====================
    @bot.message_handler(commands=['setmp'])
    def handle_setmp(message):
        if not _check_subscription(bot, message):
            return
        chat_id = message.chat.id
        args = message.text.split()
        if len(args) < 2:
            current = database.get_user_settings(chat_id)
            mp = current.get('marketplace', 'shopee')
            fee = current.get('admin_fee', 6.5)
            mp_info = calculator.MARKETPLACES.get(mp, calculator.MARKETPLACES['shopee'])
            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.add(
                types.InlineKeyboardButton("🟠 Shopee", callback_data="mp_shopee"),
                types.InlineKeyboardButton("🟢 Tokopedia", callback_data="mp_tokopedia"),
                types.InlineKeyboardButton("⚫ TikTok Shop", callback_data="mp_tiktok"),
                types.InlineKeyboardButton("🔵 Lazada", callback_data="mp_lazada"),
            )
            reply = (
                f"🏪 <b>SETTING MARKETPLACE</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"Marketplace aktif: <b>{mp_info['name']}</b>\n"
                f"Potongan Admin: <b>{fee}%</b>\n\n"
                f"👇 Klik tombol di bawah untuk mengubah:"
            )
            bot.reply_to(message, reply, parse_mode="HTML", reply_markup=kb)
            return

        mp_key = args[1].lower()
        if mp_key in calculator.MARKETPLACES:
            default_fee = calculator.MARKETPLACES[mp_key]['fee']
            if len(args) >= 3:
                try:
                    fee = float(args[2].replace('%', '').replace(',', '.'))
                except ValueError:
                    fee = default_fee
            else:
                fee = default_fee

            database.set_user_marketplace(chat_id, mp_key, fee)
            mp_name = calculator.MARKETPLACES[mp_key]['name']
            bot.reply_to(message, f"✅ Marketplace diubah ke <b>{mp_name}</b> (Admin fee: <b>{fee}%</b>)", parse_mode="HTML")
        else:
            bot.reply_to(message, "❌ Marketplace tidak dikenal. Pilihan: shopee, tokopedia, tiktok, lazada")

    # =====================
    # /setmarkup [nilai]
    # =====================
    @bot.message_handler(commands=['setmarkup'])
    def handle_setmarkup(message):
        if not _check_subscription(bot, message):
            return
        chat_id = message.chat.id
        args = message.text.split()
        if len(args) < 2:
            current = database.get_user_settings(chat_id)
            mt = current.get('markup_type', 'percent')
            mv = current.get('markup_value', 0)
            label = f"{mv:g}%" if mt == 'percent' else f"Rp {int(mv):,}".replace(",", ".")
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("💰 Ubah Target Profit", callback_data="set_profit"))
            reply = (
                f"💰 <b>SETTING TARGET PROFIT</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"Target Profit saat ini: <b>{label}</b>\n\n"
                f"Klik tombol di bawah atau ketik:\n"
                f"• <code>/setmarkup 20%</code> (untung 20%)\n"
                f"• <code>/setmarkup 30000</code> (untung Rp 30.000)"
            )
            bot.reply_to(message, reply, parse_mode="HTML", reply_markup=kb)
            return

        _save_profit_setting(bot, message, " ".join(args[1:]))

    # =====================
    # /hitung [nama] [profit]
    # =====================
    @bot.message_handler(commands=['hitung'])
    def handle_hitung(message):
        if not _check_subscription(bot, message):
            return
        raw_args = re.sub(r'^/hitung(@\S+)?', '', message.text, flags=re.IGNORECASE).strip()
        _run_hitung(bot, message.chat.id, raw_args, reply_to=message)

    # =====================
    # /katalog [nama]
    # =====================
    @bot.message_handler(commands=['katalog'])
    def handle_katalog(message):
        if not _check_subscription(bot, message):
            return
        query = re.sub(r'^/katalog(@\S+)?', '', message.text, flags=re.IGNORECASE).strip()
        _run_katalog(bot, message.chat.id, query, reply_to=message)

    # =====================
    # /perubahan [filter] [hari] [semua]
    # =====================
    @bot.message_handler(commands=['perubahan'])
    def handle_perubahan(message, arguments=None):
        if not _check_subscription(bot, message):
            return
        args = message.text.lower().split()[1:] if arguments is None else arguments.lower().split()

        filter_type = None
        days = 1
        show_all = False
        specific_date = None

        for arg in args:
            if arg in ['habis', 'restock', 'harga', 'baru', 'new']:
                filter_type = {'harga': 'price_change', 'baru': 'new'}.get(arg, arg)
            elif arg.isdigit():
                days = int(arg)
            elif arg == 'semua':
                show_all = True
            elif '-' in arg or '/' in arg:
                try:
                    clean_arg = arg.replace('/', '-')
                    parts = clean_arg.split('-')
                    if len(parts) == 3:
                        if len(parts[0]) == 4:
                            specific_date = clean_arg
                        else:
                            specific_date = f"{parts[2]}-{parts[1].zfill(2)}-{parts[0].zfill(2)}"
                except Exception:
                    pass

        if specific_date:
            try:
                specific_date = datetime.strptime(specific_date, "%Y-%m-%d").date().isoformat()
            except ValueError:
                bot.reply_to(message, "❌ Tanggal tidak valid. Contoh: /perubahan 19-11-2026.")
                return
        _render_perubahan(
            bot, message.chat.id,
            filter_type=filter_type, days=days,
            show_all=show_all, specific_date=specific_date,
            reply_to=message
        )

    @bot.message_handler(commands=["rekap", "rekapharian"])
    def handle_rekap(message):
        if _check_subscription(bot, message):
            daily_recap.show(bot, message)

    @bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("rekap:"))
    def callback_rekap(call):
        bot.answer_callback_query(call.id)
        if call.message and _check_subscription(bot, call.message):
            daily_recap.show(bot, call.message, call.data)

    # =====================
    # /laporan — Laporan mingguan
    # =====================
    @bot.message_handler(commands=['laporan'])
    def handle_laporan(message):
        if not _check_subscription(bot, message):
            return
        _generate_report(bot, message.chat.id, reply_to=message)

    # =====================
    # /profil & /pengaturan
    # =====================
    @bot.message_handler(commands=['profil', 'pengaturan'])
    def handle_profil(message):
        chat_id = message.chat.id
        settings = database.get_user_settings(chat_id)
        is_active, valid_until = _is_user_active(settings)

        if is_active:
            status = "🟢 <b>Aktif</b>"
            if settings.get('role') == 'admin':
                sisa = "Unlimited (Admin)"
            else:
                rem = valid_until - datetime.now(timezone.utc)
                until_lbl = valid_until.astimezone(WIB).strftime('%d %b %Y')
                sisa = f"{max(0, rem.days)} Hari (s/d {until_lbl})"
        else:
            status = "🔴 <b>Expired / Belum Aktif</b>"
            sisa = "0 Hari"

        mv = float(settings.get('markup_value') or 0)
        if settings.get('markup_type') == 'percent':
            markup = f"{mv:g}%" if mv > 0 else "Belum diatur (0%)"
        else:
            markup = f"Rp {int(mv):,}".replace(",", ".") if mv > 0 else "Belum diatur (Rp 0)"

        mp_key = settings.get('marketplace', 'shopee')
        mp_name = calculator.MARKETPLACES.get(mp_key, {'name': mp_key.capitalize()})['name']
        admin_fee = settings.get('admin_fee', 6.5)

        try:
            bot_info = bot.get_me()
            ref_link = f"https://t.me/{bot_info.username}?start=ref_{chat_id}"
        except Exception:
            ref_link = f"ref_{chat_id}"

        share_url = f"https://t.me/share/url?url={ref_link}&text=Yuk%20pakai%20Ventedaily%20Stock%20Monitor%20biar%20nggak%20ketinggalan%20restock!"

        reply = (
            f"👤 <b>PROFIL & PENGATURAN</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"🆔 ID Telegram: <code>{chat_id}</code>\n"
            f"📊 Status: {status}\n"
            f"⏳ Masa Aktif: <b>{sisa}</b>\n\n"
            f"⚙️ <b>PENGATURAN KALKULATOR & KATALOG:</b>\n"
            f"🛒 Marketplace: <b>{mp_name}</b> (Admin {admin_fee}%)\n"
            f"💰 Target Profit: <b>{markup}</b>\n\n"
            f"🤝 <b>PROGRAM REFERRAL (+{config.REFERRAL_BONUS_DAYS} HARI GRATIS):</b>\n"
            f"Ajak teman reseller pakai link di bawah. Begitu mereka langganan, masa aktifmu otomatis <b>+{config.REFERRAL_BONUS_DAYS} Hari!</b>\n"
            f"🔗 <code>{ref_link}</code>\n"
            f"👥 Teman Bergabung: <b>{settings.get('referral_count') or 0} orang</b>"
        )

        markup_kb = types.InlineKeyboardMarkup(row_width=2)
        markup_kb.add(
            types.InlineKeyboardButton("🛒 Ubah Marketplace", callback_data="set_mp"),
            types.InlineKeyboardButton("💰 Ubah Target Profit", callback_data="set_profit"),
        )
        markup_kb.row(
            types.InlineKeyboardButton("📤 Bagikan Link Referral", url=share_url),
        )
        if settings.get('role') != 'admin':
            markup_kb.row(
                types.InlineKeyboardButton("💎 Perpanjang / Pilih Paket", callback_data="open_plans"),
            )

        bot.reply_to(message, reply, parse_mode="HTML", reply_markup=markup_kb)

    # =====================
    # ADMIN COMMANDS
    # =====================
    @bot.message_handler(commands=['adduser'])
    def handle_adduser(message, arguments=None):
        if not _check_admin(bot, message):
            return
        args = message.text.split()[1:] if arguments is None else arguments.split()
        if len(args) < 2:
            bot.reply_to(message, "⚠️ Format: /adduser [chat_id] [hari]\nContoh: /adduser 12345 30")
            return
        target_id = args[0]
        try:
            days = int(args[1])
            valid_until = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
            if database.update_subscription(target_id, 'pro', valid_until, ""):
                bot.reply_to(message, f"✅ User {target_id} berhasil diaktifkan selama {days} hari.")
                try:
                    bot.send_message(
                        target_id,
                        f"🎉 <b>Langganan Aktif!</b>\n\n"
                        f"Masa aktif kamu telah ditambahkan selama <b>{days} hari</b>.\n"
                        f"Langsung ketik nama produk di bawah untuk mulai mencari stok!",
                        parse_mode="HTML",
                        reply_markup=get_main_keyboard(True)
                    )
                except Exception:
                    pass

                try:
                    inviter = database.grant_referral(target_id)
                    if inviter:
                        bot.send_message(
                            inviter,
                            f"🎁 <b>BONUS REFERRAL!</b>\n\nTeman yang kamu undang telah berlangganan. "
                            f"Kamu mendapat bonus <b>+{config.REFERRAL_BONUS_DAYS} hari</b>.",
                            parse_mode="HTML",
                        )
                except Exception as exc:
                    print(f"Referral error for {target_id}: {exc}")
            else:
                bot.reply_to(message, "❌ Gagal update database.")
        except Exception as e:
            bot.reply_to(message, f"❌ Error: {e}")

    @bot.message_handler(commands=['extend'])
    def handle_extend(message, arguments=None):
        if not _check_admin(bot, message):
            return
        args = message.text.split()[1:] if arguments is None else arguments.split()
        if len(args) < 2:
            bot.reply_to(message, "⚠️ Format: /extend [chat_id] [hari]")
            return
        target_id = args[0]
        try:
            days = int(args[1])
            settings = database.get_user_settings(target_id)
            _, current_valid = _is_user_active(settings)
            if current_valid < datetime.now(timezone.utc):
                current_valid = datetime.now(timezone.utc)

            new_valid = (current_valid + timedelta(days=days)).isoformat()
            plan = settings.get('plan_type') if settings.get('plan_type') not in ('', 'none', 'suspended') else 'pro'
            if database.update_subscription(target_id, plan, new_valid, ""):
                bot.reply_to(message, f"✅ Masa aktif user {target_id} diperpanjang {days} hari.")
                try:
                    bot.send_message(
                        target_id,
                        f"🎉 <b>Perpanjangan Berhasil!</b>\n\nMasa aktif kamu telah ditambah <b>{days} hari</b>.",
                        parse_mode="HTML",
                        reply_markup=get_main_keyboard(True)
                    )
                except Exception:
                    pass
            else:
                bot.reply_to(message, "❌ Gagal update database.")
        except Exception as e:
            bot.reply_to(message, f"❌ Error: {e}")

    @bot.message_handler(commands=['suspend'])
    def handle_suspend(message, arguments=None):
        if not _check_admin(bot, message):
            return
        args = message.text.split()[1:] if arguments is None else arguments.split()
        if not args:
            bot.reply_to(message, "⚠️ Format: /suspend [chat_id]")
            return
        target_id = args[0]
        # Gunakan plan_type 'suspended' agar tidak bisa mengklaim ulang /trial
        if database.update_subscription(target_id, 'suspended', '2000-01-01T00:00:00Z', ""):
            bot.reply_to(message, f"✅ User {target_id} berhasil di-suspend.")
            try:
                bot.send_message(
                    target_id,
                    "⚠️ Masa aktif akun kamu telah dinonaktifkan oleh Admin.",
                    reply_markup=get_main_keyboard(False, can_trial=False)
                )
            except Exception:
                pass
        else:
            bot.reply_to(message, "❌ Gagal update database.")

    @bot.message_handler(commands=['check'])
    def handle_check(message, arguments=None, *, show_actions=False):
        if message.chat.type != "private" or not _check_admin(bot, message):
            return
        args = message.text.split()[1:] if arguments is None else arguments.split()
        if not args or not re.fullmatch(r"[1-9][0-9]{0,19}", args[0]):
            bot.reply_to(message, "⚠️ Format: /check [chat_id]")
            return
        target_id = args[0]
        settings = database.get_user_settings(target_id)
        profile = admin_profiles([target_id]).get(target_id)
        username, name, restrict_id_link = profile or ("", "", True)
        profile_url = None
        if username:
            profile_url = f"https://t.me/{username}?profile"
        elif not restrict_id_link:
            profile_url = f"tg://user?id={target_id}"
        is_active, valid_until = _is_user_active(settings)
        if is_active:
            sisa = "Unlimited" if settings.get('role') == 'admin' else f"{(valid_until - datetime.now(timezone.utc)).days} hari"
            status = "🟢 Aktif"
        else:
            sisa = "0 hari (Expired)"
            status = "🔴 Expired"
        valid_until_str = settings.get('valid_until') or "—"
        mp = settings.get('marketplace', 'shopee').capitalize()
        fee = settings.get('admin_fee', '-')
        ref_count = settings.get('referral_count') or 0
        markup = types.InlineKeyboardMarkup(row_width=2)
        if profile_url:
            markup.row(types.InlineKeyboardButton("👤 Buka Profil", url=profile_url))
        if show_actions:
            markup.add(
                types.InlineKeyboardButton("➕ Aktifkan", callback_data=f"adm:add:{target_id}"),
                types.InlineKeyboardButton("⏳ Perpanjang", callback_data=f"adm:extend:{target_id}"),
                types.InlineKeyboardButton("⛔ Nonaktifkan", callback_data=f"adm:suspend:{target_id}"),
                types.InlineKeyboardButton("‹ Daftar pengguna", callback_data="adm:users:0"),
            )
        info = (
            f"🔍 <b>Info User</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 Nama: {escape(name) or '—'}\n"
            f"📲 Username: {escape('@' + username) if username else '—'}\n"
            f"🆔 Chat ID: <code>{target_id}</code>\n"
            f"📋 Plan: {settings.get('plan_type', '-')}\n"
            f"📊 Status: {status}\n"
            f"⏳ Sisa: <b>{sisa}</b>\n"
            f"📅 Berlaku s/d: {valid_until_str[:10]}\n"
            f"🛒 Marketplace: {mp} ({fee}%)\n"
            f"👥 Referral: {ref_count} orang\n"
            f"🔗 Diajak oleh: {settings.get('referred_by') or '-'}"
        )
        if not profile_url:
            info += "\nProfil Telegram tidak tersedia."
        try:
            bot.reply_to(message, info, parse_mode="HTML", reply_markup=markup if markup.keyboard else None)
        except apihelper.ApiTelegramException as exc:
            # Telegram can reject ID links when the user's privacy settings change.
            if not profile_url or exc.error_code != 400 or "BUTTON" not in exc.description.upper():
                raise
            markup.keyboard.pop(0)
            bot.reply_to(message, info + "\nProfil Telegram tidak tersedia.", parse_mode="HTML",
                         reply_markup=markup if markup.keyboard else None)

    @bot.message_handler(commands=['users'])
    def handle_users(message):
        parts = message.text.split(maxsplit=1)
        if len(parts) == 2:
            search_admin_users(message, parts[1])
        elif message.chat.type == "private" and _check_admin(bot, message):
            show_admin_users(message)

    @bot.message_handler(commands=['statistik'])
    def handle_statistik(message):
        if not _check_admin(bot, message):
            return
        now_wib = datetime.now(WIB).strftime('%d %B %Y, %H:%M WIB')

        stats = database.get_user_stats()
        if not stats:
            bot.reply_to(message, "❌ Gagal mengambil data statistik.")
            return

        events_today = database.get_events(days=1)
        restock_today = sum(1 for e in events_today if e.get('event_type') == 'restock')
        habis_today = sum(1 for e in events_today if e.get('event_type') == 'habis')
        baru_today = sum(1 for e in events_today if e.get('event_type') in ('new', 'baru'))
        harga_today = sum(1 for e in events_today if e.get('event_type') == 'price_change')

        events_week = database.get_events(days=7)

        reply = (
            f"📊 <b>STATISTIK BOT</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"🕐 {now_wib}\n\n"
            f"👥 <b>Pengguna</b>\n"
            f"• Total terdaftar: <b>{stats['total']}</b>\n"
            f"• Aktif berbayar: <b>{stats['aktif']}</b>\n"
            f"• Trial aktif: <b>{stats['trial']}</b>\n"
            f"• Expired / belum aktif: <b>{stats['expired']}</b>\n\n"
            f"📦 <b>Aktivitas Stok (24 jam)</b>\n"
            f"• Restock: <b>{restock_today}</b> varian\n"
            f"• Produk baru: <b>{baru_today}</b> varian\n"
            f"• Jadi habis: <b>{habis_today}</b> varian\n"
            f"• Perubahan harga: <b>{harga_today}</b> varian\n"
            f"• Total perubahan hari ini: <b>{len(events_today)}</b>\n\n"
            f"📈 <b>7 Hari Terakhir</b>\n"
            f"• Total perubahan: <b>{len(events_week)}</b>\n"
        )
        bot.reply_to(message, reply, parse_mode="HTML")

    # =====================
    # /broadcast (Aktif / Expired Promo / Semua)
    # =====================
    @bot.message_handler(commands=['broadcast'])
    def handle_broadcast(message, arguments=None):
        if not _check_admin(bot, message):
            return

        args = message.text.split(None, 1)
        pesan = " ".join(args[1:]).strip() if arguments is None else arguments.strip()
        if not pesan:
            bot.reply_to(
                message,
                "📢 <b>BROADCAST PENGUMUMAN / PROMO</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━\n"
                "Format:\n"
                "<code>/broadcast [isi pesan]</code>\n\n"
                "Setelah itu kamu bisa memilih target penerima:\n"
                "• 🟢 User Aktif saja\n"
                "• 🔴 User Expired / Bekas Trial (cocok untuk info diskon perpanjangan!)\n"
                "• 👥 Semua User",
                parse_mode="HTML"
            )
            return

        if arguments is not None:
            if len(pesan.encode("utf-16-le")) // 2 > 3700:
                prompt_menu_input(message, "Pesannya terlalu panjang untuk Telegram. Kirim sampai 3.700 karakter.", handle_broadcast)
                return
            pesan = escape(pesan)
        active_users = database.get_active_users()
        expired_users = database.get_expired_users()
        all_users = database.get_all_users()

        token = token_hex(8)
        with admin_lock:
            _broadcast_pending[message.chat.id] = (token, pesan)

        kb = types.InlineKeyboardMarkup(row_width=1)
        kb.add(
            types.InlineKeyboardButton(f"🟢 Kirim ke pengguna aktif ({len(active_users)})", callback_data=f"bcast:active:{token}"),
            types.InlineKeyboardButton(f"🔴 Kirim ke pengguna nonaktif ({len(expired_users)})", callback_data=f"bcast:expired:{token}"),
            types.InlineKeyboardButton(f"👥 Kirim ke semua pengguna ({len(all_users)})", callback_data=f"bcast:all:{token}"),
            types.InlineKeyboardButton("Batal", callback_data=f"bcast:cancel:{token}"),
        )

        bot.reply_to(
            message,
            f"📢 <b>Pratinjau pengumuman</b>\n\n"
            f"{pesan}\n\n"
            f"Pilih siapa yang akan menerima pesan ini.",
            parse_mode="HTML",
            reply_markup=kb
        )

    def _execute_broadcast(chat_id, target_mode, pesan):
        if target_mode == 'active':
            targets = database.get_active_users()
            label = "User Aktif"
            header = "📢 <b>INFO DARI ADMIN</b>"
            extra_kb = None
        elif target_mode == 'expired':
            targets = database.get_expired_users()
            label = "User Expired/Nonaktif"
            header = "🎁 <b>INFO SPESIAL VENTEDAILY MONITOR</b>"
            extra_kb = types.InlineKeyboardMarkup()
            extra_kb.add(types.InlineKeyboardButton("💎 Lihat Paket Langganan", callback_data="open_plans"))
        else:
            targets = database.get_all_users()
            label = "Semua User"
            header = "📢 <b>PENGUMUMAN ADMIN</b>"
            extra_kb = None

        if not targets:
            bot.send_message(chat_id, f"⚠️ Tidak ada user pada kategori <b>{label}</b>.", parse_mode="HTML")
            return

        bot.send_message(chat_id, f"📤 Mengirim pesan ke <b>{len(targets)} {label}</b>...", parse_mode="HTML")
        berhasil = 0
        gagal = 0
        for u in targets:
            try:
                bot.send_message(
                    u['chat_id'],
                    f"{header}\n\n{pesan}",
                    parse_mode="HTML",
                    reply_markup=extra_kb
                )
                berhasil += 1
                time.sleep(0.05)
            except Exception as e:
                gagal += 1
                print(f"Broadcast gagal ke {u.get('chat_id')}: {e}")

        bot.send_message(
            chat_id,
            f"✅ <b>Broadcast Selesai ({label})</b>\n"
            f"• Berhasil: <b>{berhasil}</b>\n"
            f"• Gagal/Blokir: <b>{gagal}</b>",
            parse_mode="HTML"
        )

    @bot.message_handler(commands=['konfirmbroadcast'])
    def handle_konfirm_broadcast(message):
        if not _check_admin(bot, message):
            return
        with admin_lock:
            pending = _broadcast_pending.pop(message.chat.id, None)
        if not pending:
            bot.reply_to(message, "⚠️ Tidak ada broadcast yang pending. Gunakan /broadcast [pesan] dulu.")
            return
        _execute_broadcast(message.chat.id, 'active', pending[1])

    # =====================
    # INLINE CALLBACK HANDLERS
    # =====================
    @bot.callback_query_handler(func=lambda call: call.data == 'act_trial')
    def callback_act_trial(call):
        bot.answer_callback_query(call.id)
        _activate_trial_for_user(bot, call.message.chat.id)

    @bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("qstock:"))
    def callback_quick_stock(call):
        bot.answer_callback_query(call.id)
        if call.message and _check_subscription(bot, call.message):
            _run_search(bot, call.message.chat.id, call.data.split(":", 1)[1])

    @bot.callback_query_handler(func=lambda call: call.data.startswith('qkatalog:'))
    def callback_quick_katalog(call):
        bot.answer_callback_query(call.id, "Membuat katalog...")
        settings = database.get_user_settings(call.message.chat.id)
        ok, _ = _is_user_active(settings)
        if not ok:
            bot.send_message(call.message.chat.id, "⚠️ Masa aktif langganan sudah habis. Ketik /langganan.")
            return
        query = call.data.split(':', 1)[1]
        _run_katalog(bot, call.message.chat.id, query)

    @bot.callback_query_handler(func=lambda call: call.data.startswith('qhitung:'))
    def callback_quick_hitung(call):
        bot.answer_callback_query(call.id, "Menghitung harga jual...")
        settings = database.get_user_settings(call.message.chat.id)
        ok, _ = _is_user_active(settings)
        if not ok:
            bot.send_message(call.message.chat.id, "⚠️ Masa aktif langganan sudah habis. Ketik /langganan.")
            return
        query = call.data.split(':', 1)[1]
        _run_hitung(bot, call.message.chat.id, query)

    @bot.callback_query_handler(func=lambda call: call.data.startswith('ev_baru:') or call.data.startswith('ev_restock:'))
    def callback_events_range(call):
        bot.answer_callback_query(call.id)
        settings = database.get_user_settings(call.message.chat.id)
        ok, _ = _is_user_active(settings)
        if not ok:
            return
        kind, days_s = call.data.split(':', 1)
        days = int(days_s) if days_s.isdigit() else 1
        if kind == 'ev_baru':
            _render_events_list(bot, call.message.chat.id, 'new', days, "🆕", "PRODUK BARU", "produk baru")
        else:
            _render_events_list(bot, call.message.chat.id, 'restock', days, "🔄", "PRODUK RESTOCK", "produk restock")

    @bot.callback_query_handler(func=lambda call: call.data.startswith('perub:'))
    def callback_perubahan_filter(call):
        bot.answer_callback_query(call.id)
        settings = database.get_user_settings(call.message.chat.id)
        ok, _ = _is_user_active(settings)
        if not ok:
            return
        _, mode, period = call.data.split(':', 2)
        days = int(period) if period.isdigit() else 1
        specific_date = period if re.fullmatch(r"\d{4}-\d{2}-\d{2}", period) else None
        if mode == 'mingguan':
            _generate_report(bot, call.message.chat.id)
        else:
            _render_perubahan(
                bot, call.message.chat.id, filter_type=None if mode == 'all' else mode,
                days=days, specific_date=specific_date,
            )

    @bot.callback_query_handler(func=lambda call: call.data.startswith('bcast:'))
    def callback_broadcast_action(call):
        settings = database.get_user_settings(call.from_user.id)
        if settings.get('role') != 'admin':
            bot.answer_callback_query(call.id, "Akses ditolak.", show_alert=True)
            return
        parts = call.data.split(':', 2)
        mode = parts[1]
        chat_id = call.message.chat.id
        with admin_lock:
            pending = _broadcast_pending.get(chat_id)
            if pending and len(parts) == 3 and parts[2] == pending[0] and mode in {"active", "expired", "all", "cancel"}:
                _broadcast_pending.pop(chat_id)
            else:
                pending = None
        if pending is None:
            bot.answer_callback_query(call.id, "Pengumuman ini sudah ditutup atau diproses.", show_alert=True)
            return
        if mode == 'cancel':
            bot.answer_callback_query(call.id, "Pengumuman dibatalkan.")
            try:
                bot.edit_message_text("❌ Broadcast dibatalkan.", call.message.chat.id, call.message.message_id)
            except Exception:
                pass
            return
        bot.answer_callback_query(call.id, "Mengirim broadcast...")
        try:
            bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
        except Exception:
            pass
        _execute_broadcast(chat_id, mode, pending[1])

    @bot.callback_query_handler(func=lambda call: call.data in ['set_mp', 'set_profit'])
    def handle_settings_callback(call):
        chat_id = call.message.chat.id
        bot.answer_callback_query(call.id)

        if call.data == 'set_mp':
            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.add(
                types.InlineKeyboardButton("🟠 Shopee", callback_data="mp_shopee"),
                types.InlineKeyboardButton("🟢 Tokopedia", callback_data="mp_tokopedia"),
                types.InlineKeyboardButton("⚫ TikTok Shop", callback_data="mp_tiktok"),
                types.InlineKeyboardButton("🔵 Lazada", callback_data="mp_lazada"),
            )
            bot.send_message(chat_id, "🏪 Pilih <b>Marketplace Default</b> toko kamu:", parse_mode="HTML", reply_markup=kb)

        elif call.data == 'set_profit':
            msg = bot.send_message(
                chat_id,
                "💰 Ketik nilai <b>Target Profit</b> baru kamu:\n"
                "• Pakai persen, contoh: <code>20%</code>\n"
                "• Atau pakai rupiah, contoh: <code>30000</code>\n\n"
                "<i>(Ketik 'batal' untuk membatalkan)</i>",
                parse_mode="HTML"
            )
            bot.register_next_step_handler(msg, process_profit_step)

    @bot.callback_query_handler(func=lambda call: call.data.startswith('mp_'))
    def handle_mp_selection(call):
        chat_id = call.message.chat.id
        mp = call.data.split('_', 1)[1]
        default_fee = calculator.MARKETPLACES.get(mp, {'fee': 6.5})['fee']
        mp_name = calculator.MARKETPLACES.get(mp, {'name': mp.capitalize()})['name']
        bot.answer_callback_query(call.id)

        msg = bot.send_message(
            chat_id,
            f"🏪 Berapa % potongan Admin Fee di toko <b>{mp_name}</b> kamu?\n"
            f"• Ketik angka persen, contoh: <code>{default_fee}</code> atau <code>8.5</code>\n"
            f"• Atau ketik <code>default</code> untuk memakai standar ({default_fee}%)\n\n"
            f"<i>(Ketik 'batal' untuk membatalkan)</i>",
            parse_mode="HTML"
        )
        bot.register_next_step_handler(msg, process_mp_fee_step, mp)

    # =====================
    # STEP HANDLERS (Aman jika user klik tombol menu lain di tengah jalan)
    # =====================
    def _intercept_menu_or_cancel(message):
        if not message.text:
            bot.reply_to(message, "✅ Aksi dibatalkan.")
            return True
        txt = message.text.strip()
        if txt.lower() in ['batal', 'cancel', '❌ batal']:
            bot.reply_to(message, "✅ Aksi dibatalkan.")
            return True
        if txt in MENU_BUTTON_TEXTS or txt.startswith('/'):
            # Jika user malah menekan tombol menu atau command lain, batalkan step dan jalankan tombolnya
            if txt in MENU_BUTTON_TEXTS:
                handle_menu_buttons(message)
            elif txt.split()[0].split("@", 1)[0].lower() in ("/menu", "/start", "/help"):
                send_welcome(message)
            else:
                bot.reply_to(message, "ℹ️ Input sebelumnya dibatalkan. Silakan ulangi perintah yang kamu inginkan.")
            return True
        return False

    def process_mp_fee_step(message, mp):
        if _intercept_menu_or_cancel(message):
            return
        chat_id = message.chat.id
        text = message.text.strip().lower().replace(',', '.')
        default_fee = calculator.MARKETPLACES.get(mp, {'fee': 6.5})['fee']
        mp_name = calculator.MARKETPLACES.get(mp, {'name': mp.capitalize()})['name']

        if text == 'default':
            fee = default_fee
        else:
            try:
                fee = float(text.replace('%', ''))
            except Exception:
                bot.reply_to(message, f"❌ Format salah. Ketik angka saja, contoh: <code>{default_fee}</code>", parse_mode="HTML")
                return

        database.set_user_marketplace(chat_id, mp, fee)
        bot.reply_to(message, f"✅ Marketplace diubah ke <b>{mp_name}</b> dengan Admin Fee <b>{fee}%</b>.", parse_mode="HTML")

    def process_profit_step(message):
        if not _intercept_menu_or_cancel(message):
            _save_profit_setting(bot, message, message.text)

    def process_katalog_step(message):
        if _intercept_menu_or_cancel(message):
            return
        _run_katalog(bot, message.chat.id, message.text.strip(), reply_to=message)

    def process_hitung_step(message):
        if _intercept_menu_or_cancel(message):
            return
        _run_hitung(bot, message.chat.id, message.text.strip(), reply_to=message)

    def prompt_menu_input(message, instructions, handler, pattern=None, *, validate=None):
        def process_input(reply):
            if _intercept_menu_or_cancel(reply):
                return
            arguments = reply.text.strip()
            if (pattern and not re.fullmatch(pattern, arguments)) or (validate and not validate(arguments)):
                sent = bot.reply_to(reply, instructions)
                bot.register_next_step_handler(sent, process_input)
                return
            handler(reply, arguments)

        sent = bot.reply_to(message, f"{instructions}\n\nKetik batal atau pilih tombol menu untuk membatalkan.")
        bot.register_next_step_handler(sent, process_input)

    def clear_admin_draft(chat_id):
        with admin_lock:
            admin_drafts.pop(chat_id, None)
            _broadcast_pending.pop(chat_id, None)

    def confirm_admin_change(message, scope, summary, action):
        token = token_hex(8)
        with admin_lock:
            admin_drafts[message.chat.id] = (token, scope, time.monotonic() + 900, action)
        markup = types.InlineKeyboardMarkup().row(
            types.InlineKeyboardButton("✅ Konfirmasi", callback_data=f"adm:save:{token}"),
            types.InlineKeyboardButton("Batal", callback_data=f"adm:cancel:{token}"),
        )
        bot.reply_to(message, f"{summary}\n\nPeriksa dulu, lalu pilih Konfirmasi atau Batal.", reply_markup=markup)

    def admin_user_rows():
        return [user for user in database.get_all_users()
                if re.fullmatch(r"[1-9][0-9]{0,19}", str(user.get("chat_id", "")))]

    def search_admin_users(message, query):
        # The prompt can be answered after the admin's permissions have changed.
        if message.chat.type != "private" or not _check_admin(bot, message):
            return
        query = " ".join(query.split())
        terms = query.lstrip("@").casefold().split()
        if not terms or len(query) > 100:
            bot.reply_to(message, "Ketik nama atau username hingga 100 karakter. Contoh /users @ayu_store")
            return
        users = admin_user_rows()
        ids = [str(u["chat_id"]) for u in users]
        if not ids:
            bot.reply_to(message, "Daftar pengguna belum tersedia.")
            return
        admin_id = message.chat.id
        token = token_hex(6)
        with admin_lock:
            user_searches[admin_id] = (token, None)

        def scan():
            matches = set()
            unavailable = 0
            for start in range(0, len(ids), 8):
                with admin_lock:
                    if user_searches.get(admin_id) != (token, None):
                        return
                batch = ids[start:start + 8]
                profiles = admin_profiles(batch)
                unavailable += len(batch) - len(profiles)
                for uid, (username, name, _) in profiles.items():
                    fields = username if query.startswith("@") else f"{username} {name}"
                    if all(term in fields.casefold() for term in terms):
                        matches.add(uid)
                if start + 8 < len(ids) and len(ids) > 16:
                    time.sleep(0.5)
            if not _check_admin(bot, message):
                return
            with admin_lock:
                if user_searches.get(admin_id) != (token, None):
                    return
                user_searches[admin_id] = (token, (query, matches, unavailable, time.monotonic() + 300))
            show_admin_users(message, search=token, users=users)

        if len(ids) > 16:
            bot.reply_to(message, "🔎 Mencari di seluruh halaman pengguna…")
            search_pool.submit(scan)
        else:
            scan()

    def show_admin_users(message, page=0, search=None, users=None):
        if users is None:
            users = admin_user_rows()
        if not users:
            bot.reply_to(message, "Belum ada pengguna yang bisa ditampilkan.")
            return
        users.sort(key=lambda user: int(user["chat_id"]))
        heading = f"👥 Daftar Pengguna · {len(users)} total"
        prefix = "adm:users:"
        if search:
            with admin_lock:
                token, result = user_searches.get(message.chat.id, (None, None))
            if token != search or not result or time.monotonic() >= result[3]:
                bot.reply_to(message, "Hasil pencarian sudah kedaluwarsa. Buka /users untuk mencari lagi.")
                return
            query, matches, unavailable, _ = result
            users = [u for u in users if str(u["chat_id"]) in matches]
            heading = f"🔎 “{query}” · {len(users)} pengguna ditemukan"
            if unavailable:
                heading += f"\n{unavailable} profil tidak dapat diperiksa."
            prefix = f"adm:found:{search}_"
        page_size = 8
        last = max(0, (len(users) - 1) // page_size)
        page = min(page, last)
        visible = users[page * page_size:(page + 1) * page_size]
        profiles = admin_profiles(str(user["chat_id"]) for user in visible)
        active_count = sum(_is_user_active(user)[0] for user in users)
        markup = types.InlineKeyboardMarkup(row_width=1)
        for user in visible:
            active, until = _is_user_active(user)
            status = "Admin" if user.get("role") == "admin" else "Aktif" if active else "Nonaktif"
            chat_id = str(user["chat_id"])
            username, name, _ = profiles.get(chat_id, ("", "", True))
            label = f"@{username}" if username else name or chat_id
            if search and username and name:
                label += f" · {name}"
            if len(label) > 33:
                label = label[:32] + "…"
            if active and user.get("role") != "admin":
                days = (until - datetime.now(timezone.utc)).days
                plan = user.get("plan_type")
                if plan and plan != "none":
                    status += f" · {plan}"
                status += f" · {days} hari" if days > 0 else " · <1 hari"
            markup.row(types.InlineKeyboardButton(f"{label} · {status}", callback_data=f"adm:user:{chat_id}"))
        controls = [types.InlineKeyboardButton("🔎 Cari Pengguna", callback_data="adm:find:0")]
        if search:
            controls.append(types.InlineKeyboardButton("Semua pengguna", callback_data="adm:users:0"))
        markup.row(*controls)
        navigation = []
        if page:
            navigation.append(types.InlineKeyboardButton("‹ Sebelumnya", callback_data=f"{prefix}{page - 1}"))
        if page < last:
            navigation.append(types.InlineKeyboardButton("Berikutnya ›", callback_data=f"{prefix}{page + 1}"))
        if navigation:
            markup.row(*navigation)
        if users:
            heading += (f"\nAktif {active_count} · Nonaktif {len(users) - active_count}\n\n"
                        f"Pilih pengguna untuk membuka profil atau mengelola langganan.\nHalaman {page + 1}/{last + 1}")
        else:
            heading += "\nCoba sebagian nama atau username."
        bot.reply_to(message, heading, reply_markup=markup)

    def guide_admin_user(message, mode, target=None):
        if target is None:
            prompt_menu_input(
                message, "Masukkan ID Telegram pengguna.",
                lambda reply, value: guide_admin_user(reply, mode, value), r"[1-9]\d{0,19}",
            )
        elif mode == "user":
            handle_check(message, target, show_actions=True)
        elif mode == "suspend":
            confirm_admin_change(
                message, "accounts", f"Nonaktifkan langganan pengguna {target}?",
                lambda reply: handle_suspend(reply, target),
            )
        else:
            action = handle_adduser if mode == "add" else handle_extend
            label = "Aktifkan" if mode == "add" else "Perpanjang"

            def confirm_days(reply, days):
                confirm_admin_change(
                    reply, "accounts", f"{label} langganan pengguna {target} selama {days} hari?",
                    lambda origin: action(origin, f"{target} {days}"),
                )

            prompt_menu_input(message, "Berapa hari masa aktif yang ingin diberikan?", confirm_days, r"[1-9]\d{0,5}")

    def guide_admin_plan(message, code=None, *, field=None):
        import payments

        try:
            current = payments.get_plan(code) if code else None
        except requests.RequestException:
            bot.reply_to(message, "Paket belum bisa dibaca. Coba lagi.")
            return
        if code and not current:
            bot.reply_to(message, "Paket ini sudah tidak tersedia. Buka Kelola Paket lagi.")
            return
        if current and field is None:
            payments.show_admin_plan_details(bot, message, current)
            return

        def valid_days(value):
            return value.isascii() and value.isdigit() and len(value) <= 4 and 1 <= int(value) <= 3650

        def valid_price(value):
            return (
                len(value) <= 24 and calculator.is_nominal_amount(value)
                and 1 <= calculator.parse_price(value) <= 10_000_000
            )

        fields = [
            ("name", "Apa nama paketnya?", lambda value: bool(re.fullmatch(r"[^|\r\n]{1,80}", value))),
            ("duration_days", "Berapa hari durasi paket? Masukkan angka 1–3650.", valid_days),
            ("price", "Berapa harga paket? Contoh Rp 30.000.", valid_price),
        ]
        if current:
            _, question, validate = next(entry for entry in fields if entry[0] == field)
            label, format_value, parse_value = {
                "name": ("Nama", str, str),
                "duration_days": ("Durasi", lambda value: f"{value} hari", int),
                "price": ("Harga", calculator.format_price, calculator.parse_price),
            }[field]
            previous = format_value(current[field])

            def confirm_field(reply, text):
                value = parse_value(text)
                summary = f"{current['name']}\n{label} {previous} → {format_value(value)}"
                if field == "price" and current.get("promo_enabled") and value <= current["promo_price"]:
                    summary += "\n⚠️ Harga promo tidak akan berlaku selama harga normal sama atau lebih murah."
                confirm_admin_change(
                    reply, "billing", summary,
                    lambda origin: payments.edit_admin_plan_field(bot, origin, current, field, value),
                )

            prompt_menu_input(message, f"{question}\nSaat ini {previous}.", confirm_field, validate=validate)
            return

        fields.append((
            "code", "Kirim - untuk kode paket otomatis, atau ketik kode sendiri seperti pro30.",
            lambda value: value == "-" or bool(re.fullmatch(r"[a-z0-9_-]{1,24}", value)),
        ))
        values = {}

        def ask(reply, index):
            if index == len(fields):
                name = values["name"]
                days = int(values["duration_days"])
                price = calculator.parse_price(str(values["price"]))
                plan_code = values["code"] if values["code"] != "-" else f"pro{days}-{token_hex(4)}"
                summary = f"Buat paket {name} ({plan_code})\n{days} hari · {calculator.format_price(price)}"
                confirm_admin_change(
                    reply, "billing", summary,
                    lambda origin: payments.add_admin_plan(bot, origin, f"{plan_code}|{name}|{days}|{price}"),
                )
                return
            key, question, validate = fields[index]

            def capture(origin, value):
                values[key] = value
                ask(origin, index + 1)

            prompt_menu_input(
                reply, question, capture,
                validate=validate,
            )

        ask(message, 0)

    @bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("adm:"))
    def callback_admin_controls(call):
        message = call.message
        if not message or message.chat.type != "private" or message.chat.id != call.from_user.id:
            bot.answer_callback_query(call.id, "Buka menu admin di chat pribadi.", show_alert=True)
            return
        if call.data.count(":") != 2:
            bot.answer_callback_query(call.id, "Tombol ini sudah tidak tersedia.", show_alert=True)
            return
        chat_id = message.chat.id
        accounts, billing = admin_menu_access(message, database.get_user_settings(chat_id))
        _, mode, value = call.data.split(":", 2)
        if mode in {"save", "cancel"}:
            with admin_lock:
                draft = admin_drafts.get(chat_id)
                allowed = draft and (accounts if draft[1] == "accounts" else billing)
                if not allowed or draft[0] != value or draft[2] < time.monotonic():
                    draft = None
                else:
                    admin_drafts.pop(chat_id)
            if draft is None:
                bot.answer_callback_query(call.id, "Konfirmasi sudah ditutup atau kedaluwarsa. Buka menu admin lagi.", show_alert=True)
                return
            bot.answer_callback_query(call.id, "Dibatalkan." if mode == "cancel" else "Memproses…")
            try:
                bot.edit_message_reply_markup(chat_id, message.message_id, reply_markup=None)
            except Exception:
                pass
            if mode == "save":
                draft[3](message)
            else:
                bot.reply_to(message, "Perubahan dibatalkan.")
            return
        user_action = mode in {"user", "add", "extend", "suspend"} and re.fullmatch(r"[1-9]\d{0,19}", value)
        user_list = mode == "users" and re.fullmatch(r"\d{1,6}", value)
        find_user = mode == "find" and value == "0"
        found_page = mode == "found" and re.fullmatch(r"([0-9a-f]{12})_(\d{1,6})", value)
        plan_fields = {"planprice": "price", "planname": "name", "plandays": "duration_days"}
        plan_action = (
            mode in {"plan", "planon", "planoff", "newplan", "plans", *plan_fields, *promotions.ACTIONS}
            and re.fullmatch(r"[a-z0-9_-]{1,24}", value)
        )
        if not ((accounts and (user_action or user_list or find_user or found_page)) or (billing and plan_action)):
            bot.answer_callback_query(call.id, "Menu admin ini tidak tersedia.", show_alert=True)
            return
        clear_admin_draft(chat_id)
        bot.clear_step_handler_by_chat_id(chat_id)
        bot.answer_callback_query(call.id)
        if find_user:
            prompt_menu_input(message, "Ketik nama atau username pengguna. Contoh Ayu atau @ayu_store.",
                              search_admin_users)
        elif found_page:
            show_admin_users(message, int(found_page[2]), search=found_page[1])
        elif user_list:
            show_admin_users(message, int(value))
        elif user_action:
            guide_admin_user(message, mode, value)
        elif mode in promotions.ACTIONS:
            promotions.manage(bot, message, mode, value, prompt_menu_input, confirm_admin_change)
        elif mode == "plan" or mode in plan_fields:
            guide_admin_plan(message, value, field=plan_fields.get(mode))
        elif mode == "newplan":
            guide_admin_plan(message)
        elif mode == "plans":
            import payments
            payments.show_admin_plans(bot, message, guided=True)
        else:
            import payments
            active = mode == "planon"
            verb = "Aktifkan" if active else "Nonaktifkan"
            confirm_admin_change(
                message, "billing", f"{verb} paket {value}?",
                lambda reply: payments.change_admin_plan_status(bot, reply, value, active),
            )

    def handle_admin_menu(message, button):
        import payments

        accounts, billing = admin_menu_access(message, database.get_user_settings(message.chat.id))
        if button == BTN_ADMIN and (accounts or billing):
            rows = []
            if billing:
                rows.append((BTN_ADMIN_PAYMENTS, BTN_ADMIN_PLANS))
                rows.append((BTN_ADMIN_PROMOS, BTN_ADMIN_QRIS))
            if accounts:
                rows.append((BTN_ADMIN_ACCOUNTS, BTN_ADMIN_BROADCAST))
                rows.append((BTN_ADMIN_STATS,))
            rows.append((BTN_MENU,))
            bot.reply_to(message, "🛠 Menu Admin\nPilih tugas yang ingin kamu kerjakan.", reply_markup=reply_keyboard(*rows))
        elif accounts and button in ADMIN_ACCOUNT_BUTTONS:
            if button == BTN_ADMIN_ACCOUNTS:
                keyboard = reply_keyboard(
                    (BTN_ADMIN_USERS, BTN_ADMIN_CHECK), (BTN_ADMIN_ADD, BTN_ADMIN_EXTEND),
                    (BTN_ADMIN_SUSPEND,), (BTN_ADMIN, BTN_MENU),
                )
                bot.reply_to(message, "Pilih pengguna dari daftar, atau cari dengan ID Telegram.", reply_markup=keyboard)
            elif button == BTN_ADMIN_STATS:
                handle_statistik(message)
            elif button == BTN_ADMIN_USERS:
                show_admin_users(message)
            elif button == BTN_ADMIN_BROADCAST:
                prompt_menu_input(message, "Tulis pengumumannya. Bot akan menampilkan pratinjau dan pilihan penerima.", handle_broadcast)
            else:
                modes = {
                    BTN_ADMIN_CHECK: "user",
                    BTN_ADMIN_ADD: "add",
                    BTN_ADMIN_EXTEND: "extend",
                    BTN_ADMIN_SUSPEND: "suspend",
                }
                guide_admin_user(message, modes[button])
        elif billing and button in ADMIN_PAYMENT_BUTTONS:
            if button == BTN_ADMIN_BILLING:
                keyboard = reply_keyboard(
                    (BTN_ADMIN_PAYMENTS, BTN_ADMIN_PLANS),
                    (BTN_ADMIN_PLAN_ADD, BTN_ADMIN_PLAN_EDIT),
                    (BTN_ADMIN_PROMOS, BTN_ADMIN_QRIS), (BTN_ADMIN, BTN_MENU),
                )
                bot.reply_to(message, "Pilih alat pembayaran atau pengaturan paket.", reply_markup=keyboard)
            elif button == BTN_ADMIN_PAYMENTS:
                payments.show_admin_payments(bot, message)
            elif button == BTN_ADMIN_PLANS:
                payments.show_admin_plans(bot, message, guided=True)
            elif button == BTN_ADMIN_PROMOS:
                promotions.manage(bot, message, "promos", "0", prompt_menu_input, confirm_admin_change)
            elif button == BTN_ADMIN_QRIS:
                payments.show_qris_diagnostics(bot, message, guided=True)
            elif button == BTN_ADMIN_PLAN_ADD:
                guide_admin_plan(message)
            else:
                payments.show_admin_plans(bot, message, guided=True)
        else:
            bot.reply_to(message, "Akses menu ini tersedia untuk admin yang berwenang di chat pribadi.")

    # =====================
    # REPLY KEYBOARD BUTTON HANDLER
    # =====================
    @bot.message_handler(func=lambda m: m.text in MENU_BUTTON_TEXTS, content_types=['text'])
    def handle_menu_buttons(message):
        txt = ADMIN_BUTTON_ALIASES.get(message.text, message.text)
        chat_id = message.chat.id
        clear_admin_draft(chat_id)

        if txt == BTN_MENU:
            settings = database.get_user_settings(chat_id)
            active, _ = _is_user_active(settings)
            keyboard = get_main_keyboard(
                active, is_admin=any(admin_menu_access(message, settings)), can_trial=_can_use_trial(settings),
            )
            bot.reply_to(message, "Menu utama Ventedaily.", reply_markup=keyboard)
            return

        if txt == BTN_BANTUAN:
            keyboard = reply_keyboard((BTN_STATUS,), (BTN_MENU,))
            bot.reply_to(
                message, "Ketuk Menu Utama untuk membuka semua alat Ventedaily.\n"
                "Untuk cek stok cepat, ketik nama produk seperti sasmita.\n"
                "Pilih Status Bot untuk melihat waktu pembaruan stok terakhir.",
                reply_markup=keyboard,
            )
            return

        if txt == BTN_STATUS:
            handle_status(message)
            return

        if txt == BTN_ADMIN or txt in ADMIN_ACCOUNT_BUTTONS or txt in ADMIN_PAYMENT_BUTTONS:
            handle_admin_menu(message, txt)
            return

        if txt == BTN_TRIAL:
            _activate_trial_for_user(bot, chat_id, reply_to=message)
            return

        if txt == BTN_LANGGANAN:
            settings = database.get_user_settings(chat_id)
            rows = [(BTN_PAKET, BTN_TAGIHAN), (BTN_PROFIL,)]
            if _can_use_trial(settings):
                rows.append((BTN_TRIAL,))
            rows.append((BTN_MENU,))
            bot.reply_to(message, "Pilih menu langganan atau cek tagihan.", reply_markup=reply_keyboard(*rows))
            return

        if txt == BTN_PAKET:
            import payments as _pay
            _pay.show_subscription(bot, message)
            return

        if txt == BTN_TAGIHAN:
            import payments as _pay
            _pay.send_invoice_info(bot, chat_id, reply_to=message)
            return

        if txt == BTN_PROFIL:
            handle_profil(message)
            return

        if txt in (BTN_DASHBOARD, BTN_CEK_PESANAN, BTN_PANTAUAN):
            from mini_app import open_dashboard
            view = {BTN_CEK_PESANAN: "cek-pesanan", BTN_PANTAUAN: "pantauan"}.get(txt)
            open_dashboard(bot, message, view=view)
            return

        # Tombol fitur utama membutuhkan langganan aktif
        if not _check_subscription(bot, message):
            return

        if txt == BTN_CARI:
            bot.reply_to(
                message,
                "🔍 <b>Pencarian Cepat</b>\n\n"
                "Langsung ketik <b>nama produk</b> yang ingin kamu cari di bawah (tidak perlu ketik /cari).\n"
                "Contoh <code>nirmala latte</code> atau <code>nirmala dad latte XL</code>.\n"
                "Ketik <code>nirmala latte yang ready apa saja</code> untuk melihat stok Aman dan Ready saja.",
                parse_mode="HTML"
            )
        elif txt == BTN_BARU:
            _render_events_list(bot, chat_id, 'new', 1, "🆕", "PRODUK BARU", "produk baru", reply_to=message)
        elif txt == BTN_RESTOCK:
            _render_events_list(bot, chat_id, 'restock', 1, "🔄", "PRODUK RESTOCK", "produk restock", reply_to=message)
        elif txt == BTN_RIWAYAT:
            keyboard = reply_keyboard((BTN_BARU, BTN_RESTOCK), (BTN_PANTAUAN, BTN_MENU))
            bot.reply_to(message, "Pilih produk baru, restock, atau pantauan.", reply_markup=keyboard)
        elif txt == BTN_KATALOG:
            msg = bot.reply_to(
                message,
                "📋 Ketik <b>nama produk / koleksi</b> yang ingin dibuatkan teks Katalog WA:\n"
                "Contoh: <code>sasmita</code>\n\n"
                "<i>(Ketik 'batal' untuk membatalkan)</i>",
                parse_mode="HTML"
            )
            bot.register_next_step_handler(msg, process_katalog_step)
        elif txt == BTN_HITUNG:
            msg = bot.reply_to(
                message,
                "🧮 Ketik <b>nama produk</b> (boleh diikuti profit):\n"
                "Contoh: <code>sasmita 20%</code> atau <code>sasmita</code>\n\n"
                "<i>(Ketik 'batal' untuk membatalkan)</i>",
                parse_mode="HTML"
            )
            bot.register_next_step_handler(msg, process_hitung_step)
        elif txt == BTN_REKAP:
            daily_recap.show(bot, message)
        elif txt == BTN_LAPORAN:
            keyboard = reply_keyboard((BTN_HARIAN, BTN_MINGGUAN), (BTN_REKAP, BTN_TANGGAL), (BTN_MENU,))
            bot.reply_to(message, "Pilih jenis laporan stok.", reply_markup=keyboard)
        elif txt == BTN_HARIAN:
            _render_perubahan(bot, chat_id, filter_type=None, days=1, reply_to=message)
        elif txt == BTN_MINGGUAN:
            _generate_report(bot, chat_id, reply_to=message)
        elif txt == BTN_TANGGAL:
            example = datetime.now(WIB).strftime("%d-%m-%Y")
            prompt_menu_input(
                message, f"Ketik tanggal laporan, misalnya {example}.", handle_perubahan,
                r"\d{1,2}[-/]\d{1,2}[-/]\d{4}|\d{4}-\d{2}-\d{2}",
            )

    # =====================
    # HANDLER FOTO BUKTI PEMBAYARAN (Bantu user yang kirim screenshot transfer)
    # =====================
    @bot.message_handler(content_types=['photo'])
    def handle_photo_upload(message):
        chat_id = message.chat.id
        try:
            import payments as _pay
            open_pay = _pay.latest_open_payment(chat_id)
            if open_pay:
                inv = open_pay['invoice']
                if open_pay['status'] == 'pending':
                    kb = types.InlineKeyboardMarkup(row_width=1)
                    kb.add(
                        types.InlineKeyboardButton("✅ Klik Di Sini: Saya Sudah Bayar", callback_data=f"pay_submit:{inv}"),
                        types.InlineKeyboardButton("💬 Bantuan Admin", url="https://t.me/fianfi"),
                    )
                    bot.reply_to(
                        message,
                        f"📸 <b>Foto diterima!</b>\n\n"
                        f"Untuk menyelesaikan konfirmasi tagihan <code>{inv}</code>, silakan klik tombol <b>✅ Saya Sudah Bayar</b> di bawah agar Admin segera mengaktifkan akunmu:",
                        parse_mode="HTML",
                        reply_markup=kb
                    )
                    # Teruskan bukti foto ke admin agar admin mudah mengecek
                    try:
                        bot.forward_message(_pay.ADMIN_CHAT_ID, chat_id, message.message_id)
                    except Exception:
                        pass
                    return
                elif open_pay['status'] in ('waiting_verification', 'processing'):
                    try:
                        bot.forward_message(_pay.ADMIN_CHAT_ID, chat_id, message.message_id)
                        bot.send_message(
                            _pay.ADMIN_CHAT_ID,
                            f"📎 Foto bukti tambahan dari ID <code>{chat_id}</code> untuk invoice <code>{inv}</code>",
                            parse_mode="HTML"
                        )
                    except Exception:
                        pass
                    bot.reply_to(
                        message,
                        f"✅ Bukti foto untuk tagihan <code>{inv}</code> sudah diteruskan ke Admin. Mohon tunggu verifikasi ya!",
                        parse_mode="HTML"
                    )
                    return
        except Exception as e:
            print(f"Photo handler check error: {e}")

        bot.reply_to(
            message,
            "ℹ️ Ketik langsung <b>nama produk</b> berupa teks untuk mencari stok, atau ketik /langganan untuk info paket.",
            parse_mode="HTML"
        )

    # =====================
    # PENCARIAN LANGSUNG TANPA /CARI & FALLBACK HANDLER
    # =====================
    @bot.message_handler(func=lambda message: True, content_types=['text', 'audio', 'document', 'sticker', 'video', 'video_note', 'voice', 'location', 'contact'])
    def handle_direct_search_or_unknown(message):
        if message.content_type != 'text' or not message.text:
            return

        txt = message.text.strip()

        # Jika diawali '/' berarti salah ketik perintah
        if txt.startswith('/'):
            bot.reply_to(
                message,
                "❓ Perintah tidak ditemukan.\n"
                "Ketik /help untuk melihat daftar perintah, atau langsung ketik <b>nama produk</b> tanpa garis miring untuk mencari stok.",
                parse_mode="HTML"
            )
            return

        # Cek langganan sebelum pencarian langsung
        if not _check_subscription(bot, message):
            return

        if len(txt) < 2 or len(txt) > 80:
            bot.reply_to(
                message,
                "🔍 Ketik minimal 2 huruf nama produk untuk mencari stok (contoh: <code>sasmita</code>), atau gunakan tombol menu di bawah.",
                parse_mode="HTML"
            )
            return

        # Jalankan pencarian stok langsung!
        _run_search(bot, message.chat.id, txt, reply_to=message)
