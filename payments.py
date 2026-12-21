"""QRIS subscription + dynamic plan management for Ventedaily Monitor.

No payment gateway is used. A merchant static QRIS payload is transformed locally
into an amount-bearing QR. Payment confirmation is manual: the user submits a
claim and only the configured admin can approve it.

Secrets stay in environment variables. Subscription plans live in Supabase and
can be changed from Telegram without redeploying the bot.
"""
from __future__ import annotations

import io
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Dict, List, Optional, Tuple

import qrcode
import requests
from telebot import types

import config
import database

SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "fianfi").lstrip("@")
ADMIN_CHAT_ID = str(os.getenv("PAYMENT_ADMIN_CHAT_ID", config.TELEGRAM_CHAT_ID))
QRIS_STATIC_PAYLOAD = os.getenv("QRIS_STATIC_PAYLOAD", "").strip()

SUPABASE_URL = f"{config.SUPABASE_URL.rstrip('/')}/rest/v1"
PAYMENT_DB_KEY = config.SUPABASE_SERVER_KEY
if PAYMENT_DB_KEY == "GANTI_DENGAN_KUNCI_SUPABASE":
    PAYMENT_DB_KEY = None

_session = requests.Session()
if PAYMENT_DB_KEY:
    _session.headers.update(
        {
            "apikey": PAYMENT_DB_KEY,
            "Content-Type": "application/json",
        }
    )
    if not PAYMENT_DB_KEY.startswith(("sb_secret_", "sb_publishable_")):
        _session.headers["Authorization"] = f"Bearer {PAYMENT_DB_KEY}"


# -----------------------------------------------------------------------------
# QRIS / EMV helpers
# -----------------------------------------------------------------------------
def _crc16_ccitt_false(text: str) -> str:
    crc = 0xFFFF
    for byte in text.encode("utf-8"):
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return f"{crc:04X}"


def _parse_tlv(payload: str) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    pos = 0
    while pos < len(payload):
        if pos + 4 > len(payload):
            raise ValueError("Payload QRIS terpotong.")
        tag = payload[pos : pos + 2]
        length_text = payload[pos + 2 : pos + 4]
        if not length_text.isdigit():
            raise ValueError("Format panjang TLV QRIS tidak valid.")
        length = int(length_text)
        end = pos + 4 + length
        if end > len(payload):
            raise ValueError("Panjang field QRIS tidak sesuai payload.")
        out.append((tag, payload[pos + 4 : end]))
        pos = end
    return out


def _clean_qris_payload(payload: str) -> str:
    return payload.strip().replace("\r", "").replace("\n", "")


def validate_static_qris(payload: str) -> Dict[str, str]:
    payload = _clean_qris_payload(payload)
    items = _parse_tlv(payload)
    values = dict(items)
    if values.get("00") != "01":
        raise ValueError("Payload bukan EMV/QRIS merchant-presented yang didukung.")
    if "63" not in values or len(values["63"]) != 4:
        raise ValueError("CRC QRIS tidak ditemukan.")
    if payload[-8:-4] != "6304":
        raise ValueError("Field CRC QRIS harus berada di akhir payload.")
    expected = _crc16_ccitt_false(payload[:-4])
    if expected.upper() != values["63"].upper():
        raise ValueError("CRC QRIS statis tidak valid.")
    return values


def build_amount_qris(static_payload: str, amount: int) -> str:
    if amount <= 0:
        raise ValueError("Nominal harus lebih dari Rp0.")
    if amount > 10_000_000:
        raise ValueError("Nominal melebihi batas generator aplikasi.")

    static_payload = _clean_qris_payload(static_payload)
    validate_static_qris(static_payload)
    items = _parse_tlv(static_payload)

    rebuilt: List[Tuple[str, str]] = []
    inserted_amount = False
    for tag, value in items:
        if tag == "63":
            continue
        if tag == "01":
            value = "12"
        if tag == "54":
            continue
        if not inserted_amount and tag in {"58", "59", "60", "61", "62"}:
            rebuilt.append(("54", str(int(amount))))
            inserted_amount = True
        rebuilt.append((tag, value))

    if not inserted_amount:
        rebuilt.append(("54", str(int(amount))))

    body = "".join(f"{tag}{len(value):02d}{value}" for tag, value in rebuilt)
    body_with_crc = body + "6304"
    return body_with_crc + _crc16_ccitt_false(body_with_crc)


def qris_png(payload: str) -> io.BytesIO:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=9,
        border=4,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")
    out = io.BytesIO()
    image.save(out, format="PNG")
    out.seek(0)
    out.name = "qris.png"
    return out


# -----------------------------------------------------------------------------
# Supabase REST helpers
# -----------------------------------------------------------------------------
def _require_db() -> None:
    if not PAYMENT_DB_KEY:
        raise RuntimeError(
            "SUPABASE_SECRET_KEY / SUPABASE_SERVICE_ROLE_KEY belum diatur."
        )


def _get(path: str) -> List[dict]:
    _require_db()
    res = _session.get(f"{SUPABASE_URL}/{path}", timeout=15)
    res.raise_for_status()
    return res.json()


def _post(table: str, payload: dict, prefer: str = "return=representation") -> List[dict]:
    _require_db()
    res = _session.post(
        f"{SUPABASE_URL}/{table}",
        json=payload,
        headers={"Prefer": prefer},
        timeout=15,
    )
    res.raise_for_status()
    try:
        return res.json()
    except Exception:
        return []


def _patch(path: str, payload: dict) -> List[dict]:
    _require_db()
    res = _session.patch(
        f"{SUPABASE_URL}/{path}",
        json=payload,
        headers={"Prefer": "return=representation"},
        timeout=15,
    )
    res.raise_for_status()
    return res.json()


# -----------------------------------------------------------------------------
# Plan management
# -----------------------------------------------------------------------------
def _normalize_code(value: str) -> str:
    code = re.sub(r"[^a-z0-9_-]", "", value.strip().lower())
    if not code or len(code) > 24:
        raise ValueError("Kode paket harus 1-24 karakter: huruf kecil/angka/_/-.")
    return code


def plan_offers(chat_id=None) -> List[dict]:
    """A null customer requests the admin view with usage and inactive plans."""
    return database.call_rpc("monitor_plan_offers", {
        "p_chat_id": str(chat_id) if chat_id is not None else None,
    })


def get_active_plans(chat_id) -> List[dict]:
    plans = plan_offers(chat_id)
    for plan in plans:
        if plan["promo_state"] == "active":
            plan["normal_price"] = plan["price"]
            plan["price"] = plan["promo_price"]
            plan["offer_id"] = plan["promo_id"]
    return plans


def get_all_plans() -> List[dict]:
    return _get("subscription_plans?order=sort_order.asc,duration_days.asc")


def get_plan(code: str, active_only: bool = False) -> Optional[dict]:
    code = requests.utils.quote(_normalize_code(code), safe="")
    suffix = "&is_active=eq.true" if active_only else ""
    rows = _get(f"subscription_plans?code=eq.{code}{suffix}&limit=1")
    return rows[0] if rows else None


def add_plan(code: str, name: str, days: int, price: int, plan_type: str = "pro", sort_order: int = 100) -> dict:
    code = _normalize_code(code)
    name = name.strip()
    if not name:
        raise ValueError("Nama paket tidak boleh kosong.")
    if int(days) <= 0 or int(days) > 3650:
        raise ValueError("Durasi paket harus 1-3650 hari.")
    if int(price) <= 0 or int(price) > 10_000_000:
        raise ValueError("Harga paket harus Rp1 - Rp10.000.000.")
    rows = _post(
        "subscription_plans",
        {
            "code": code,
            "name": name,
            "plan_type": plan_type.strip() or "pro",
            "duration_days": int(days),
            "price": int(price),
            "is_active": True,
            "sort_order": int(sort_order),
        },
    )
    return rows[0]


def replace_plan(code: str, name: str, days: int, price: int, plan_type: str = "pro", sort_order: int = 100) -> Optional[dict]:
    code = _normalize_code(code)
    rows = _patch(
        "subscription_plans?code=eq." + requests.utils.quote(code, safe=""),
        {
            "name": name.strip(),
            "plan_type": plan_type.strip() or "pro",
            "duration_days": int(days),
            "price": int(price),
            "sort_order": int(sort_order),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    return rows[0] if rows else None


def set_plan_active(code: str, active: bool) -> Optional[dict]:
    code = _normalize_code(code)
    rows = _patch(
        "subscription_plans?code=eq." + requests.utils.quote(code, safe=""),
        {
            "is_active": bool(active),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    return rows[0] if rows else None


# -----------------------------------------------------------------------------
# Payment storage
# -----------------------------------------------------------------------------
def _invoice() -> str:
    date = datetime.now(timezone.utc).strftime("%y%m%d")
    return f"VD{date}-{secrets.token_hex(3).upper()}"


WIB = timezone(timedelta(hours=7))


def _as_wib(timestamp):
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(WIB)


def _payment_status(row):
    # Supabase keeps the original pending record for the audit trail.
    if (row["status"] == "pending" and row.get("promo_expires_at")
            and _as_wib(row["promo_expires_at"]) <= datetime.now(WIB)):
        return {**row, "status": "expired"}
    return row


def get_payment(invoice: str) -> Optional[dict]:
    rows = _get(
        "payment_requests?invoice=eq."
        + requests.utils.quote(invoice, safe="")
        + "&limit=1"
    )
    return _payment_status(rows[0]) if rows else None


def latest_open_payment(chat_id) -> Optional[dict]:
    cid = requests.utils.quote(str(chat_id), safe="")
    rows = _get(
        "payment_requests?chat_id=eq."
        + cid
        + "&status=in.(pending,waiting_verification,processing)"
        + "&order=created_at.desc&limit=1"
    )
    payment = _payment_status(rows[0]) if rows else None
    return None if payment and payment["status"] == "expired" else payment


def latest_payment(chat_id) -> Optional[dict]:
    cid = requests.utils.quote(str(chat_id), safe="")
    rows = _get(
        "payment_requests?chat_id=eq."
        + cid
        + "&order=created_at.desc&limit=1"
    )
    return _payment_status(rows[0]) if rows else None


def create_payment(chat_id, username, code, amount, days, promo_id):
    return database.call_rpc("create_monitor_invoice", {
        "p_chat_id": str(chat_id), "p_username": username or "", "p_invoice": _invoice(),
        "p_code": code, "p_amount": amount, "p_days": days, "p_promo_id": promo_id,
    })


def submit_payment(invoice: str, current: dict) -> Optional[dict]:
    if current.get("promo_id"):
        return database.call_rpc("submit_monitor_promo", {
            "p_invoice": invoice, "p_chat_id": str(current["chat_id"]),
        }) or get_payment(invoice)
    rows = _patch(
        "payment_requests?invoice=eq."
        + requests.utils.quote(invoice, safe="")
        + "&status=eq.pending",
        {
            "status": "waiting_verification",
            "submitted_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    return rows[0] if rows else get_payment(invoice)


def approve_payment(invoice, admin_id):
    return database.call_rpc("approve_monitor_payment", {
        "p_invoice": invoice,
        "p_admin_id": str(admin_id),
        "p_bonus_days": config.REFERRAL_BONUS_DAYS,
    })


def reject_payment(invoice: str, admin_id: str) -> Optional[dict]:
    rows = _patch(
        "payment_requests?invoice=eq."
        + requests.utils.quote(invoice, safe="")
        + "&status=in.(pending,waiting_verification)",
        {
            "status": "rejected",
            "rejected_at": datetime.now(timezone.utc).isoformat(),
            "verified_by": str(admin_id),
        },
    )
    return rows[0] if rows else get_payment(invoice)


def cancel_payment(invoice: str, chat_id: int) -> Optional[dict]:
    rows = _patch(
        "payment_requests?invoice=eq."
        + requests.utils.quote(invoice, safe="")
        + "&chat_id=eq."
        + requests.utils.quote(str(chat_id), safe="")
        + "&status=eq.pending",
        {"status": "cancelled"},
    )
    return rows[0] if rows else get_payment(invoice)


def waiting_payments(limit: int = 10) -> List[dict]:
    return _get(
        f"payment_requests?status=eq.waiting_verification&order=submitted_at.asc&limit={int(limit)}"
    )


# -----------------------------------------------------------------------------
# Subscription / referral helpers
# -----------------------------------------------------------------------------
def _format_rupiah(value: int) -> str:
    return "Rp{:,.0f}".format(value).replace(",", ".")


def _subscription_info(chat_id) -> Tuple[dict, datetime, bool]:
    settings = database.get_user_settings(chat_id)
    raw = settings.get("valid_until", "2000-01-01T00:00:00Z")
    try:
        until = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        until = datetime(2000, 1, 1, tzinfo=timezone.utc)
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return settings, until, until > datetime.now(timezone.utc)


def _status_label(status: str) -> str:
    return {
        "expired": "⌛ Promo kedaluwarsa. Jangan bayar. Jika sudah transfer, hubungi admin.",
        "pending": "🟡 Menunggu pembayaran",
        "waiting_verification": "🕒 Menunggu verifikasi admin",
        "processing": "🔎 Sedang diverifikasi",
        "paid": "✅ Lunas",
        "rejected": "❌ Ditolak",
        "cancelled": "⚪ Dibatalkan",
    }.get(status, status)


def _support_button() -> types.InlineKeyboardButton:
    return types.InlineKeyboardButton("💬 Bantuan Admin", url=f"https://t.me/{SUPPORT_USERNAME}")


def _plan_label(plan: dict) -> str:
    return f"{plan['name']} — {_format_rupiah(int(plan['price']))}"


def _plans_markup(plans: List[dict]) -> types.InlineKeyboardMarkup:
    markup = types.InlineKeyboardMarkup(row_width=1)
    for plan in plans:
        markup.add(
            types.InlineKeyboardButton(
                ("🔥 Ambil promo · " if plan.get("offer_id") else "💳 ") + _plan_label(plan),
                callback_data=f"plan:{plan['code']}:{plan['price']}:{plan['duration_days']}:{plan.get('offer_id', '-')}",
            )
        )
    markup.row(
        types.InlineKeyboardButton("📄 Cek Tagihan", callback_data="pay_latest"),
        _support_button(),
    )
    return markup


def _send_plans_menu(bot, chat_id: int, reply_to=None) -> None:
    settings, until, active = _subscription_info(chat_id)
    if settings.get("role") == "admin":
        text = "👑 Akun admin tidak membutuhkan langganan.\nGunakan /paketadmin untuk mengelola paket."
        if reply_to:
            bot.reply_to(reply_to, text)
        else:
            bot.send_message(chat_id, text)
        return
    plans = get_active_plans(chat_id)
    if not plans:
        text = "⚠️ Belum ada paket langganan aktif. Hubungi admin."
        markup = types.InlineKeyboardMarkup().add(_support_button())
    else:
        until_text = until.astimezone(timezone(timedelta(hours=7))).strftime("%d-%m-%Y %H:%M WIB") if active else "-"
        lines = [
            "💎 <b>LANGGANAN VENTEDAILY</b>",
            "━━━━━━━━━━━━━━━━━━━━━",
            f"Status: {'🟢 Aktif' if active else '🔴 Belum aktif / expired'}",
            f"Aktif sampai: <b>{until_text}</b>",
            "",
            "Pilih paket:",
        ]
        for plan in plans:
            title = f"<b>{escape(plan['name'])}</b> · {plan['duration_days']} hari"
            price = _format_rupiah(plan["price"])
            if not plan.get("offer_id"):
                lines.append(f"• {title} — <b>{price}</b>")
                continue
            last = _as_wib(plan["promo_end"]) - timedelta(seconds=1)
            lines.extend([
                f"🔥 {title}",
                f"<s>{_format_rupiah(plan['normal_price'])}</s> → <b>{price}</b> · Hemat {_format_rupiah(plan['normal_price'] - plan['price'])}",
                f"Hingga {last:%d/%m/%Y %H:%M} WIB" + (" · Kuota terbatas" if plan.get("promo_quota") else ""),
                ("Khusus pembelian pertama" if plan["promo_new_only"] else "Sekali per akun") + " · Konfirmasi dalam 30 menit",
                "",
            ])
        lines += [
            "",
            "Nominal QRIS akan terisi otomatis. Setelah membayar, tekan <b>Saya Sudah Bayar</b> dan tunggu verifikasi admin.",
        ]
        text = "\n".join(lines)
        markup = _plans_markup(plans)
    if reply_to:
        bot.reply_to(reply_to, text, parse_mode="HTML", reply_markup=markup)
    else:
        bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


def _promo_receipt(payment):
    if not payment.get("promo_id"):
        return ""
    text = f"🏷 Promo · Harga normal <s>{_format_rupiah(payment['normal_price'])}</s>\n"
    if payment["status"] == "pending":
        deadline = _as_wib(payment["promo_expires_at"])
        text += f"⏰ Bayar dan konfirmasi sebelum <b>{deadline:%d/%m/%Y %H:%M:%S} WIB</b>. Setelah itu jangan transfer.\n"
    return text


def _show_qris(bot, chat_id: int, payment: dict) -> None:
    if _payment_status(payment)["status"] == "expired":
        bot.send_message(chat_id, _status_label("expired"))
        return
    if not QRIS_STATIC_PAYLOAD:
        bot.send_message(
            chat_id,
            "⚠️ QRIS belum dikonfigurasi. Hubungi admin.",
            reply_markup=types.InlineKeyboardMarkup().add(_support_button()),
        )
        return
    try:
        payload = build_amount_qris(QRIS_STATIC_PAYLOAD, int(payment["amount"]))
        image = qris_png(payload)
    except Exception as exc:
        bot.send_message(chat_id, f"⚠️ Gagal membuat QRIS: {exc}")
        return

    invoice = payment["invoice"]
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(types.InlineKeyboardButton("✅ Saya Sudah Bayar", callback_data=f"pay_submit:{invoice}"))
    markup.row(
        types.InlineKeyboardButton("🔄 Cek Status", callback_data=f"pay_status:{invoice}"),
        types.InlineKeyboardButton("❌ Batalkan", callback_data=f"pay_cancel:{invoice}"),
    )
    markup.add(_support_button())

    caption = (
        "💳 <b>PEMBAYARAN LANGGANAN</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        f"📄 Invoice: <code>{invoice}</code>\n"
        f"📦 Paket: <b>{escape(payment.get('plan_name') or payment.get('plan_code') or 'Pro')}</b>\n"
        f"⏳ Durasi: {payment['duration_days']} hari\n"
        f"{_promo_receipt(payment)}"
        f"💰 Total: <b>{_format_rupiah(int(payment['amount']))}</b>\n\n"
        "Scan QR menggunakan DANA, GoPay, atau aplikasi bank yang mendukung QRIS. Nominal sudah terisi otomatis.\n\n"
        "Setelah pembayaran sukses, tekan <b>✅ Saya Sudah Bayar</b>. Akun baru aktif setelah admin mengecek dana masuk."
    )
    bot.send_photo(chat_id, image, caption=caption, parse_mode="HTML", reply_markup=markup)


def _payment_review(payment, *, from_queue=False):
    username = payment.get("username") or "-"
    if username != "-" and not username.startswith("@"):
        username = "@" + username
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton("✅ Dana masuk", callback_data=f"pay_approve:{payment['invoice']}"),
        types.InlineKeyboardButton("❌ Tolak", callback_data=f"pay_reject:{payment['invoice']}"),
    )
    if from_queue:
        markup.row(types.InlineKeyboardButton("‹ Daftar pembayaran", callback_data="pay_queue"))
    text = (
        "🔔 <b>PEMBAYARAN MENUNGGU VERIFIKASI</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        f"📄 Invoice: <code>{payment['invoice']}</code>\n"
        f"👤 Pengguna: {escape(username)}\n"
        f"🆔 Telegram ID: <code>{payment['chat_id']}</code>\n"
        f"📦 Paket: <b>{escape(payment.get('plan_name') or payment.get('plan_code') or '-')}</b>\n"
        f"⏳ Durasi: {payment['duration_days']} hari\n"
        f"{_promo_receipt(payment)}"
        f"💰 Nominal: <b>{_format_rupiah(int(payment['amount']))}</b>\n\n"
        "Cocokkan nominal dengan mutasi atau notifikasi QRIS merchant sebelum memilih Dana masuk."
    )
    return text, markup


def _notify_admin(bot, payment: dict) -> None:
    text, markup = _payment_review(payment)
    bot.send_message(ADMIN_CHAT_ID, text, parse_mode="HTML", reply_markup=markup)


def _notify_admin_once(bot, invoice):
    now = datetime.now(timezone.utc)
    expired_claim = requests.utils.quote((now - timedelta(minutes=2)).isoformat(), safe="")
    claimed_at = now.isoformat()
    invoice_path = "payment_requests?invoice=eq." + requests.utils.quote(invoice, safe="")
    rows = _patch(
        invoice_path + "&status=eq.waiting_verification&admin_notified_at=is.null"
        + "&or=(admin_notify_claimed_at.is.null,admin_notify_claimed_at.lt." + expired_claim + ")",
        {"admin_notify_claimed_at": claimed_at},
    )
    if not rows:
        return

    claim_path = invoice_path + "&admin_notify_claimed_at=eq." + requests.utils.quote(claimed_at, safe="")
    try:
        _notify_admin(bot, rows[0])
    except Exception:
        _patch(claim_path, {"admin_notify_claimed_at": None})
        raise
    _patch(claim_path, {
        "admin_notified_at": datetime.now(timezone.utc).isoformat(),
        "admin_notify_claimed_at": None,
    })


def retry_admin_notifications(bot):
    if not PAYMENT_DB_KEY:
        return
    try:
        payments = _get(
            "payment_requests?status=eq.waiting_verification"
            "&admin_notified_at=is.null&order=submitted_at.asc&limit=20"
        )
    except (requests.RequestException, ValueError) as exc:
        print(f"Error reading pending admin notifications: {exc}")
        return
    for payment in payments:
        try:
            _notify_admin_once(bot, payment["invoice"])
        except Exception as exc:
            print(f"Error notifying admin for {payment['invoice']}: {exc}")


def _set_command_menu(bot) -> None:
    commands = [
        types.BotCommand("start", "Mulai / buka menu"),
        types.BotCommand("menu", "Tampilkan tombol menu utama"),
        types.BotCommand("cari", "Cari stok produk"),
        types.BotCommand("baru", "Produk baru"),
        types.BotCommand("restock", "Produk restock"),
        types.BotCommand("hitung", "Kalkulator harga jual"),
        types.BotCommand("katalog", "Buat katalog"),
        types.BotCommand("rekap", "Rekap stok 18.00–18.00 WIB"),
        types.BotCommand("perubahan", "Riwayat perubahan stok"),
        types.BotCommand("laporan", "Laporan mingguan"),
        types.BotCommand("trial", "Coba gratis 5 hari"),
        types.BotCommand("profil", "Status akun & masa aktif"),
        types.BotCommand("langganan", "Pilih / perpanjang paket"),
        types.BotCommand("tagihan", "Cek status pembayaran"),
        types.BotCommand("pengaturan", "Pengaturan akun"),
        types.BotCommand("status", "Status server"),
        types.BotCommand("help", "Bantuan"),
    ]
    if config.MINI_APP_URL:
        commands[2:2] = [
            types.BotCommand("dashboard", "Buka Dashboard stok"),
            types.BotCommand("cekpesanan", "Cek pesanan di Mini App"),
            types.BotCommand("pantauan", "Buka pantauan stok"),
        ]
    try:
        bot.set_my_commands(commands)
    except Exception as exc:
        print(f"Warning set_my_commands: {exc}")


def _is_admin_user(user_id) -> bool:
    return str(user_id) == ADMIN_CHAT_ID


def _admin_plan_text(plans: List[dict]) -> str:
    if not plans:
        return "📦 Belum ada paket."
    lines = ["🛠 <b>KELOLA PAKET LANGGANAN</b>", "━━━━━━━━━━━━━━━━━━━━━"]
    for p in plans:
        state = "🟢" if p.get("is_active") else "⚫"
        lines.append(
            f"{state} <code>{p['code']}</code> — <b>{escape(p['name'])}</b>\n"
            f"   {p['duration_days']} hari | {_format_rupiah(int(p['price']))} | type={p.get('plan_type','pro')}"
        )
    lines += [
        "",
        "Tambah:",
        "<code>/paketadd kode|Nama Paket|hari|harga</code>",
        "Contoh: <code>/paketadd pro90|Pro 90 Hari|90|65000</code>",
        "",
        "Ubah:",
        "<code>/paketedit kode|Nama Paket|hari|harga</code>",
        "",
        "Aktif/nonaktif:",
        "<code>/paketon kode</code> / <code>/paketoff kode</code>",
        "",
        "Paket nonaktif tidak tampil ke user, tetapi histori invoice lama tetap aman.",
    ]
    return "\n".join(lines)


def send_invoice_info(bot, chat_id: int, reply_to=None) -> None:
    try:
        payment = latest_payment(chat_id)
    except Exception as exc:
        msg = f"⚠️ Gagal membaca tagihan: {exc}"
        if reply_to:
            bot.reply_to(reply_to, msg)
        else:
            bot.send_message(chat_id, msg)
        return
    if not payment:
        msg = "📭 Belum ada tagihan."
        if reply_to:
            bot.reply_to(reply_to, msg)
        else:
            bot.send_message(chat_id, msg)
        return
    markup = types.InlineKeyboardMarkup()
    if payment["status"] == "pending":
        markup.add(types.InlineKeyboardButton("💳 Tampilkan QRIS", callback_data=f"pay_qr:{payment['invoice']}"))
        markup.add(types.InlineKeyboardButton("❌ Batalkan tagihan", callback_data=f"pay_cancel:{payment['invoice']}"))
    markup.add(_support_button())
    markup.add(types.InlineKeyboardButton("🔄 Cek Status", callback_data=f"pay_status:{payment['invoice']}"))
    text = (
        f"📄 <code>{payment['invoice']}</code>\n"
        f"Paket: <b>{escape(payment.get('plan_name') or payment.get('plan_code') or '-')}</b>\n"
        f"{_promo_receipt(payment)}"
        f"Total: <b>{_format_rupiah(int(payment['amount']))}</b>\n"
        f"Status: {_status_label(payment['status'])}"
    )
    if reply_to:
        bot.reply_to(reply_to, text, parse_mode="HTML", reply_markup=markup)
    else:
        bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


def show_admin_payments(bot, message, *, edit=False):
    if not _is_admin_user(message.chat.id):
        return
    try:
        rows = waiting_payments(15)
    except Exception as exc:
        bot.reply_to(message, f"⚠️ Gagal membaca pembayaran: {exc}")
        return
    text = "✅ Tidak ada pembayaran yang menunggu verifikasi."
    markup = None
    if rows:
        text = f"💳 <b>Menunggu verifikasi</b>\nPilih tagihan untuk mengecek nominal dan data pembeli.\n\n{len(rows)} tagihan ditampilkan."
        markup = types.InlineKeyboardMarkup(row_width=1)
        for payment in rows:
            invoice = payment["invoice"]
            username = payment.get("username") or str(payment["chat_id"])
            label = f"{_format_rupiah(int(payment['amount']))} · {username[:22]} · {invoice}"
            markup.add(types.InlineKeyboardButton(label, callback_data=f"pay_review:{invoice}"))
    if edit:
        bot.edit_message_text(text, message.chat.id, message.message_id, parse_mode="HTML", reply_markup=markup)
    else:
        bot.reply_to(message, text, parse_mode="HTML", reply_markup=markup)


def show_admin_plans(bot, message, *, guided=False):
    if not _is_admin_user(message.chat.id):
        return
    try:
        plans = get_all_plans()
        markup = types.InlineKeyboardMarkup(row_width=2)
        if guided:
            markup.row(types.InlineKeyboardButton("➕ Tambah paket", callback_data="adm:newplan:0"))
            lines = ["📦 <b>Kelola Paket</b>", "Ketuk nama paket untuk melihat detail dan mengubah isinya."]
            for plan in plans:
                code = plan["code"]
                name = plan["name"]
                active = plan.get("is_active")
                status, action, mode = ("Aktif", "Nonaktifkan", "planoff") if active else ("Nonaktif", "Aktifkan", "planon")
                lines.append(
                    f"\n<b>{escape(name)}</b> · {status}\n{plan['duration_days']} hari · {_format_rupiah(int(plan['price']))}"
                )
                markup.row(
                    types.InlineKeyboardButton(f"🔎 {name[:30]}", callback_data=f"adm:plan:{code}"),
                    types.InlineKeyboardButton(action, callback_data=f"adm:{mode}:{code}"),
                )
            bot.reply_to(message, "\n".join(lines), parse_mode="HTML", reply_markup=markup)
            return
        for p in plans:
            target = 0 if p.get("is_active") else 1
            label = "⛔ Nonaktifkan" if p.get("is_active") else "✅ Aktifkan"
            markup.add(types.InlineKeyboardButton(f"{label} {p['code']}", callback_data=f"plan_toggle:{p['code']}:{target}"))
        bot.reply_to(message, _admin_plan_text(plans), parse_mode="HTML", reply_markup=markup)
    except Exception as exc:
        bot.reply_to(message, f"⚠️ Gagal membaca paket: {exc}")


def show_admin_plan_details(bot, message, plan, *, updated=False):
    if not _is_admin_user(message.chat.id):
        return
    code = plan["code"]
    status = "Aktif" if plan["is_active"] else "Nonaktif"
    markup = types.InlineKeyboardMarkup()
    markup.row(
        types.InlineKeyboardButton("💰 Ubah Harga", callback_data=f"adm:planprice:{code}"),
        types.InlineKeyboardButton("✏️ Ubah Nama", callback_data=f"adm:planname:{code}"),
    )
    markup.row(
        types.InlineKeyboardButton("📅 Ubah Durasi", callback_data=f"adm:plandays:{code}"),
        types.InlineKeyboardButton("‹ Kelola Paket", callback_data="adm:plans:0"),
    )
    markup.add(types.InlineKeyboardButton("🏷️ Kelola Promo", callback_data=f"adm:promo:{code}"))
    heading = "✅ Perubahan disimpan.\n\n" if updated else ""
    text = (
        f"{heading}<b>{escape(plan['name'])}</b>\n"
        f"Harga normal <b>{_format_rupiah(int(plan['price']))}</b>\n"
        f"Durasi {plan['duration_days']} hari · {status}\n"
        f"Kode <code>{escape(code)}</code>"
    )
    bot.reply_to(message, text, parse_mode="HTML", reply_markup=markup)


def edit_admin_plan_field(bot, message, plan, field, value):
    if not _is_admin_user(message.chat.id) or field not in {"name", "price", "duration_days"}:
        return
    try:
        code = requests.utils.quote(_normalize_code(plan["code"]), safe="")
        version = requests.utils.quote(plan["updated_at"], safe="")
        rows = _patch(
            f"subscription_plans?code=eq.{code}&updated_at=eq.{version}",
            {field: value, "updated_at": datetime.now(timezone.utc).isoformat()},
        )
    except (requests.RequestException, ValueError, KeyError) as exc:
        print(f"Failed to edit subscription plan field: {exc}")
        bot.reply_to(message, "Perubahan gagal disimpan. Buka detail paket dan coba lagi.")
        return
    if not rows:
        bot.reply_to(message, "Paket sudah berubah sejak dibuka. Buka detail paket lagi untuk melihat nilainya.")
        return
    show_admin_plan_details(bot, message, rows[0], updated=True)


def change_admin_plan_status(bot, message, code, active):
    if not _is_admin_user(message.chat.id):
        return
    try:
        plan = set_plan_active(code, active)
        if not plan:
            bot.reply_to(message, "Paket tidak ditemukan.")
            return
        status = "aktif" if active else "nonaktif"
        bot.reply_to(message, f"Paket {plan['name']} sekarang {status}.")
    except Exception as exc:
        bot.reply_to(message, f"Gagal mengubah status paket. {exc}")


def add_admin_plan(bot, message, raw):
    if not _is_admin_user(message.chat.id):
        return
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) != 4:
        bot.reply_to(message, "Format: /paketadd kode|Nama Paket|hari|harga\nContoh: /paketadd pro90|Pro 90 Hari|90|65000")
        return
    try:
        plan = add_plan(parts[0], parts[1], int(parts[2]), int(parts[3]))
        bot.reply_to(message, f"✅ Paket <b>{escape(plan['name'])}</b> ditambahkan. {plan['duration_days']} hari · {_format_rupiah(int(plan['price']))}", parse_mode="HTML")
    except Exception as exc:
        bot.reply_to(message, f"❌ Gagal tambah paket: {exc}")


def edit_admin_plan(bot, message, raw):
    if not _is_admin_user(message.chat.id):
        return
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) != 4:
        bot.reply_to(message, "Format: /paketedit kode|Nama Paket|hari|harga\nContoh: /paketedit pro30|Pro Bulanan|30|30000")
        return
    try:
        old = get_plan(parts[0])
        if not old:
            bot.reply_to(message, "❌ Kode paket tidak ditemukan.")
            return
        plan = replace_plan(parts[0], parts[1], int(parts[2]), int(parts[3]), old.get("plan_type") or "pro", int(old.get("sort_order") or 100))
        bot.reply_to(message, f"✅ Paket <b>{escape(plan['name'])}</b> diperbarui. {plan['duration_days']} hari · {_format_rupiah(int(plan['price']))}", parse_mode="HTML")
    except Exception as exc:
        bot.reply_to(message, f"❌ Gagal edit paket: {exc}")


def show_qris_diagnostics(bot, message, *, guided=False):
    if not _is_admin_user(message.chat.id):
        return

    raw = QRIS_STATIC_PAYLOAD or ""
    clean = _clean_qris_payload(raw)
    length = len(clean)

    if length == 0:
        bot.reply_to(message, "QRIS belum diatur di server." if guided else "⚠️ QRIS_STATIC_PAYLOAD kosong!")
        return

    first_12 = clean[:12]
    last_12 = clean[-12:]
    starts_000201 = "Ya" if clean.startswith("000201") else "Tidak"

    try:
        validate_static_qris(clean)
        val_result = "VALID"
    except Exception as e:
        val_result = f"ERROR: {e}"

    if guided:
        status = "✅ Format QRIS valid." if val_result == "VALID" else "⚠️ Format QRIS perlu diperiksa."
        markup = types.InlineKeyboardMarkup().add(
            types.InlineKeyboardButton("Lihat detail teknis", callback_data="pay_qris_details"),
        )
        bot.reply_to(message, status, reply_markup=markup)
        return

    reply = (
        "🛠️ <b>QRIS DEBUG INFO</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        f"Panjang Payload (setelah dibersihkan): {length} (Target: 196)\n"
        f"Awalan 000201: {starts_000201}\n"
        f"12 Karakter Pertama: <code>{first_12}</code>\n"
        f"12 Karakter Terakhir: <code>{last_12}</code>\n\n"
        f"Validasi Format: <b>{val_result}</b>"
    )
    bot.reply_to(message, reply, parse_mode="HTML")


def show_subscription(bot, message):
    try:
        _send_plans_menu(bot, message.chat.id, reply_to=message)
    except Exception as exc:
        bot.reply_to(message, f"⚠️ Gagal membuka paket: {exc}")


def register_handlers(bot) -> None:
    _set_command_menu(bot)

    @bot.message_handler(commands=["langganan", "subscribe", "bayar"])
    def handle_subscription(message):
        show_subscription(bot, message)

    @bot.message_handler(commands=["tagihan"])
    def handle_invoice(message):
        send_invoice_info(bot, message.chat.id, reply_to=message)

    @bot.message_handler(commands=["payments"])
    def handle_admin_payments(message):
        show_admin_payments(bot, message)

    # ---------------- Admin dynamic plan management ----------------
    @bot.message_handler(commands=["paketadmin", "paketlist"])
    def handle_plan_admin(message):
        show_admin_plans(bot, message)

    @bot.message_handler(commands=["paketadd"])
    def handle_plan_add(message):
        add_admin_plan(bot, message, message.text.partition(" ")[2].strip())

    @bot.message_handler(commands=["paketedit"])
    def handle_plan_edit(message):
        edit_admin_plan(bot, message, message.text.partition(" ")[2].strip())

    @bot.message_handler(commands=["paketon", "paketoff"])
    def handle_plan_switch(message):
        if not _is_admin_user(message.chat.id):
            return
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            bot.reply_to(message, "Format: /paketon kode atau /paketoff kode")
            return
        active = message.text.split()[0].lower().startswith("/paketon")
        try:
            plan = set_plan_active(parts[1].strip(), active)
            if not plan:
                bot.reply_to(message, "❌ Paket tidak ditemukan.")
                return
            bot.reply_to(message, f"{'✅ Aktif' if active else '⛔ Nonaktif'}: {plan['name']}")
        except Exception as exc:
            bot.reply_to(message, f"❌ Gagal mengubah paket: {exc}")

    @bot.message_handler(commands=["qrisdebug"])
    def handle_qris_debug(message):
        show_qris_diagnostics(bot, message)

    @bot.callback_query_handler(func=lambda call: call.data and (
        call.data in {"pay_queue", "pay_qris_details"} or call.data.startswith("pay_review:")
    ))
    def callback_payment_review(call):
        message = call.message
        if (not message or message.chat.type != "private" or message.chat.id != call.from_user.id
                or not _is_admin_user(call.from_user.id)):
            bot.answer_callback_query(call.id, "Akses admin ditolak.", show_alert=True)
            return
        try:
            if call.data == "pay_qris_details":
                bot.answer_callback_query(call.id)
                show_qris_diagnostics(bot, message)
                return
            if call.data == "pay_queue":
                bot.answer_callback_query(call.id)
                show_admin_payments(bot, message, edit=True)
                return
            invoice = call.data.split(":", 1)[1]
            payment = get_payment(invoice)
            if not payment or payment["status"] != "waiting_verification":
                bot.answer_callback_query(call.id, "Tagihan ini sudah tidak menunggu verifikasi.", show_alert=True)
                return
            text, markup = _payment_review(payment, from_queue=True)
            bot.answer_callback_query(call.id)
            bot.edit_message_text(text, message.chat.id, message.message_id, parse_mode="HTML", reply_markup=markup)
        except Exception as exc:
            print(f"Admin payment review failed: {exc}")
            bot.send_message(message.chat.id, "Daftar pembayaran belum bisa dibuka. Coba lagi.")

    @bot.callback_query_handler(func=lambda call: call.data.startswith("plan_toggle:"))
    def callback_plan_toggle(call):
        if not _is_admin_user(call.from_user.id):
            bot.answer_callback_query(call.id, "Akses admin ditolak.", show_alert=True)
            return
        try:
            _, code, target = call.data.split(":", 2)
            plan = set_plan_active(code, target == "1")
            bot.answer_callback_query(call.id, "Paket diperbarui." if plan else "Paket tidak ditemukan.", show_alert=True)
        except Exception as exc:
            bot.answer_callback_query(call.id, f"Error: {exc}", show_alert=True)

    # ---------------- User payment callbacks ----------------
    @bot.callback_query_handler(func=lambda call: call.data == "open_plans")
    def callback_open_plans(call):
        bot.answer_callback_query(call.id)
        try:
            _send_plans_menu(bot, call.message.chat.id)
        except Exception as exc:
            bot.send_message(call.message.chat.id, f"⚠️ Gagal membuka paket: {exc}")

    @bot.callback_query_handler(func=lambda call: call.data.startswith("plan:"))
    def callback_plan(call):
        bot.answer_callback_query(call.id)
        customer = call.from_user.id
        try:
            quote = re.fullmatch(r"plan:([a-z0-9_-]{1,24}):(\d{1,8}):(\d{1,4}):([a-f0-9]{12}|-)", call.data)
            if not quote:
                bot.send_message(customer, "Pilih lagi dari daftar harga terbaru berikut.")
                return _send_plans_menu(bot, customer)
            code, amount, days, promo_id = quote.groups()
            payment = create_payment(customer, getattr(call.from_user, "username", None), code,
                                     int(amount), int(days), None if promo_id == "-" else promo_id)
            if payment.get("error") == "changed":
                bot.send_message(customer, "Harga, kuota, atau paket sudah berubah. Pilih lagi untuk melanjutkan.")
                return _send_plans_menu(bot, customer)
            if payment.get("error") == "pending":
                bot.send_message(customer, "Kamu masih punya tagihan lain. Jika belum dibayar, batalkan dulu lalu pilih paket lagi.")
                return send_invoice_info(bot, customer)
            # Existing invoice may be awaiting verification for a different plan.
            if payment["status"] in {"waiting_verification", "processing"}:
                bot.send_message(
                    call.from_user.id,
                    f"🕒 Kamu masih punya tagihan <code>{payment['invoice']}</code> yang menunggu verifikasi admin. Selesaikan tagihan tersebut dulu.",
                    parse_mode="HTML",
                )
                return
            _show_qris(bot, call.from_user.id, payment)
        except Exception as exc:
            bot.send_message(call.from_user.id, f"⚠️ Gagal membuat tagihan: {exc}")

    @bot.callback_query_handler(func=lambda call: call.data == "pay_latest")
    def callback_latest(call):
        bot.answer_callback_query(call.id)
        send_invoice_info(bot, call.from_user.id)

    @bot.callback_query_handler(func=lambda call: call.data.startswith("pay_qr:"))
    def callback_qr(call):
        bot.answer_callback_query(call.id)
        invoice = call.data.split(":", 1)[1]
        try:
            payment = get_payment(invoice)
        except Exception as exc:
            bot.send_message(call.from_user.id, f"⚠️ Gagal membaca tagihan: {exc}")
            return
        if not payment or str(payment["chat_id"]) != str(call.from_user.id):
            bot.send_message(call.from_user.id, "❌ Tagihan tidak ditemukan.")
            return
        if payment["status"] != "pending":
            bot.send_message(call.from_user.id, f"Status tagihan: {_status_label(payment['status'])}")
            return
        _show_qris(bot, call.from_user.id, payment)

    @bot.callback_query_handler(func=lambda call: call.data.startswith("pay_status:"))
    def callback_status(call):
        invoice = call.data.split(":", 1)[1]
        try:
            payment = get_payment(invoice)
        except Exception as exc:
            bot.answer_callback_query(call.id, f"Error: {exc}", show_alert=True)
            return
        if not payment or str(payment["chat_id"]) != str(call.from_user.id):
            bot.answer_callback_query(call.id, "Tagihan tidak ditemukan.", show_alert=True)
            return
        bot.answer_callback_query(call.id, _status_label(payment["status"]), show_alert=True)

    @bot.callback_query_handler(func=lambda call: call.data.startswith("pay_cancel:"))
    def callback_cancel(call):
        invoice = call.data.split(":", 1)[1]
        try:
            payment = cancel_payment(invoice, call.from_user.id)
        except Exception as exc:
            bot.answer_callback_query(call.id, f"Error: {exc}", show_alert=True)
            return
        if payment and payment["status"] == "cancelled":
            bot.answer_callback_query(call.id, "Tagihan dibatalkan.", show_alert=True)
        else:
            bot.answer_callback_query(call.id, "Tagihan tidak bisa dibatalkan pada status ini.", show_alert=True)

    @bot.callback_query_handler(func=lambda call: call.data.startswith("pay_submit:"))
    def callback_submit(call):
        invoice = call.data.split(":", 1)[1]
        try:
            current = get_payment(invoice)
            if not current or str(current["chat_id"]) != str(call.from_user.id):
                bot.answer_callback_query(call.id, "Tagihan tidak ditemukan.", show_alert=True)
                return
            if current["status"] not in {"pending", "waiting_verification"}:
                bot.answer_callback_query(call.id, _status_label(current["status"]), show_alert=True)
                return
            payment = submit_payment(invoice, current) if current["status"] == "pending" else current
            if not payment or payment["status"] != "waiting_verification":
                status = _status_label(payment["status"]) if payment else "Tagihan tidak ditemukan."
                bot.answer_callback_query(call.id, status, show_alert=True)
                return
            try:
                _notify_admin_once(bot, invoice)
            except Exception as exc:
                print(f"Error notifying admin for {invoice}: {exc}")

            bot.answer_callback_query(call.id, "Pembayaran tercatat dan menunggu verifikasi.", show_alert=True)
            if current["status"] == "pending":
                bot.send_message(
                    call.from_user.id,
                    "🕒 <b>Menunggu Verifikasi</b>\n\nAdmin sedang mengecek dana masuk. Akun akan aktif setelah pembayaran disetujui.",
                    parse_mode="HTML",
                    reply_markup=types.InlineKeyboardMarkup().add(_support_button()),
                )
        except Exception as exc:
            bot.answer_callback_query(call.id, f"Error: {exc}", show_alert=True)

    @bot.callback_query_handler(func=lambda call: call.data.startswith("pay_approve:"))
    def callback_approve(call):
        if not _is_admin_user(call.from_user.id):
            bot.answer_callback_query(call.id, "Akses admin ditolak.", show_alert=True)
            return
        invoice = call.data.split(":", 1)[1]
        try:
            approved = approve_payment(invoice, call.from_user.id)
            if not approved:
                existing = get_payment(invoice)
                status = _status_label(existing["status"]) if existing else "tidak ditemukan"
                bot.answer_callback_query(call.id, f"Status sekarang: {status}", show_alert=True)
                return
            new_until = datetime.fromisoformat(approved["valid_until"].replace("Z", "+00:00"))
            until_wib = new_until.astimezone(timezone(timedelta(hours=7))).strftime("%d-%m-%Y %H:%M WIB")
            bot.answer_callback_query(call.id, "Pembayaran disetujui ✅")
            try:
                bot.edit_message_text(
                    "✅ <b>PEMBAYARAN DISETUJUI</b>\n"
                    f"Invoice: <code>{invoice}</code>\n"
                    f"User ID: <code>{approved['chat_id']}</code>\n"
                    f"Paket: <b>{escape(approved.get('plan_name') or '-')}</b>\n"
                    f"Aktif sampai: <b>{until_wib}</b>",
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    parse_mode="HTML",
                    reply_markup=types.InlineKeyboardMarkup().add(
                        types.InlineKeyboardButton("‹ Daftar pembayaran", callback_data="pay_queue"),
                    ),
                )
            except Exception:
                pass
            kb_active = None
            try:
                import commands as _cmds
                kb_active = _cmds.get_main_keyboard(True)
            except Exception:
                pass
            bot.send_message(
                approved["chat_id"],
                "🎉 <b>PEMBAYARAN BERHASIL!</b>\n\n"
                f"📦 Paket: <b>{escape(approved.get('plan_name') or approved.get('plan_code') or 'Pro')}</b>\n"
                f"⏳ Tambahan: <b>{approved['duration_days']} hari</b>\n"
                f"📅 Aktif sampai: <b>{until_wib}</b>\n\n"
                "Akses penuh sudah aktif! Kamu bisa langsung ketik <b>nama produk</b> di bawah untuk mencari stok.",
                parse_mode="HTML",
                reply_markup=kb_active,
            )
        except Exception as exc:
            print(f"Approval or Telegram reply failed for {invoice}: {exc}")
            bot.answer_callback_query(call.id, "Gagal menampilkan hasil. Cek status invoice lalu coba lagi.", show_alert=True)

    @bot.callback_query_handler(func=lambda call: call.data.startswith("pay_reject:"))
    def callback_reject(call):
        if not _is_admin_user(call.from_user.id):
            bot.answer_callback_query(call.id, "Akses admin ditolak.", show_alert=True)
            return
        invoice = call.data.split(":", 1)[1]
        try:
            payment = reject_payment(invoice, str(call.from_user.id))
            if not payment:
                bot.answer_callback_query(call.id, "Tagihan tidak ditemukan.", show_alert=True)
                return
            bot.answer_callback_query(call.id, "Pembayaran ditolak.")
            try:
                bot.edit_message_text(
                    "❌ <b>PEMBAYARAN DITOLAK</b>\n"
                    f"Invoice: <code>{invoice}</code>\n"
                    f"User ID: <code>{payment['chat_id']}</code>",
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    parse_mode="HTML",
                    reply_markup=types.InlineKeyboardMarkup().add(
                        types.InlineKeyboardButton("‹ Daftar pembayaran", callback_data="pay_queue"),
                    ),
                )
            except Exception:
                pass
            bot.send_message(
                payment["chat_id"],
                "❌ <b>Pembayaran belum dapat diverifikasi.</b>\n\n"
                f"Invoice: <code>{invoice}</code>\n"
                "Jika dana sebenarnya sudah terpotong, jangan membayar ulang. Hubungi admin dan kirim bukti pembayaran.",
                parse_mode="HTML",
                reply_markup=types.InlineKeyboardMarkup().add(_support_button()),
            )
        except Exception as exc:
            bot.answer_callback_query(call.id, f"Error: {exc}", show_alert=True)


def _reminder_already_sent(chat_id: str, valid_until: str, key: str) -> bool:
    rows = _get(
        "subscription_reminders?chat_id=eq."
        + requests.utils.quote(str(chat_id), safe="")
        + "&valid_until=eq."
        + requests.utils.quote(valid_until, safe="")
        + "&reminder_key=eq."
        + requests.utils.quote(key, safe="")
        + "&limit=1"
    )
    return bool(rows)


def _mark_reminder_sent(chat_id: str, valid_until: str, key: str) -> None:
    _post(
        "subscription_reminders",
        {"chat_id": str(chat_id), "valid_until": valid_until, "reminder_key": key},
    )


def send_h3_expiration_reminders(bot) -> None:
    if not PAYMENT_DB_KEY:
        return
    now = datetime.now(timezone.utc)
    try:
        users = database.get_all_users()
    except Exception:
        return
    for user in users:
        if user.get("role") == "admin":
            continue
        raw = user.get("valid_until", "")
        try:
            until = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception:
            continue
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        time_left = until - now
        if not (timedelta(days=2) < time_left <= timedelta(days=3)):
            continue
        try:
            if _reminder_already_sent(str(user["chat_id"]), raw, "h3"):
                continue
            kb_rem = types.InlineKeyboardMarkup()
            kb_rem.add(types.InlineKeyboardButton("💎 Perpanjang Sekarang (QRIS)", callback_data="open_plans"))
            bot.send_message(
                user["chat_id"],
                "⏰ <b>PENGINGAT H-3</b>\n\nMasa aktif Ventedaily Monitor akan habis sekitar 3 hari lagi. Klik tombol di bawah atau ketik /langganan untuk perpanjangan.",
                parse_mode="HTML",
                reply_markup=kb_rem,
            )
            _mark_reminder_sent(str(user["chat_id"]), raw, "h3")
        except Exception as exc:
            print(f"H-3 reminder error for {user.get('chat_id')}: {exc}")
