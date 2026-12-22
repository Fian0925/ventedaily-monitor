"""Net changes between consecutive 18:00 WIB catalog closes."""
import csv
import io
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from html import escape

import requests
from telebot import apihelper, types

import database
from commands import (
    SIZE_ORDER, WIB, _is_user_active, is_defect_variant, split_product_color, split_product_size,
)

RANK = {"Habis": 0, "Ready": 1, "Aman": 2}
ICONS = {"Habis": "❌", "Ready": "⚠️", "Aman": "✅"}
GROUPS = {
    "down": "↓ Berkurang", "up": "↑ Bertambah",
    "new": "🆕 Varian baru", "check": "🔎 Perlu dicek",
}
DAY = timedelta(days=1)


def latest_close(now):
    local = now.astimezone(WIB)
    return local.date() if local.hour >= 18 else local.date() - DAY


@dataclass(frozen=True)
class Change:
    group: str
    product: str
    size: str
    before: str
    after: str


def _index(stocks):
    result = {}
    for name, status in stocks.items():
        if is_defect_variant(name, status):
            continue
        if status not in RANK:
            raise ValueError("Unexpected catalog status")
        base, size = split_product_size(" ".join(name.split()))
        key = (base.casefold(), size)
        # Match catalog deduplication for equivalent case/spacing/size labels.
        if key not in result or RANK[status] > RANK[result[key][1]]:
            result[key] = base, status
    return result


def compare(first, last):
    before, after = _index(first), _index(last)
    changes = []
    for key in before.keys() | after.keys():
        old_base, old = before.get(key, ("", ""))
        base, new = after.get(key, ("", ""))
        if old == new:
            continue
        if not old:
            group = "new"
        elif not new:
            group = "check"
        else:
            group = "down" if RANK[new] < RANK[old] else "up"
        changes.append(Change(group, base or old_base, key[1], old, new))

    def order(item):
        size = SIZE_ORDER.index(item.size) if item.size in SIZE_ORDER else len(SIZE_ORDER)
        return tuple(GROUPS).index(item.group), item.product.casefold(), size, item.size

    return sorted(changes, key=order)


def _short_product(product):
    return re.sub(r"^\([^()]+\)\s+(?=\S)", "", product, count=1)


def _product_line(product, sizes, sold_out, ambiguous):
    base = product if _short_product(product).casefold() in ambiguous else _short_product(product)
    model, color = split_product_color(base)
    line = f"<b>{escape(model[:180])}</b>"
    if color:
        line += f" · {escape(color)}"
    if sizes != ["-"]:
        labels = escape(", ".join(size[:40] for size in sizes))
        line += f"  —  <s>{labels}</s>" if sold_out else f"  —  <b>{labels}</b>"
    return line


def _section_title(group, old, new, count):
    if group == "check":
        title = f"{old} → 🔎 Perlu dicek"
    else:
        title = f"{old or 'Baru'} → {ICONS[new]} {new}"
    return f"<b>{title}</b>  ·  {count} varian"


def _pages(changes):
    # One heading per transition. Within it each product/color has one size list.
    sections = defaultdict(lambda: defaultdict(list))
    names = defaultdict(set)
    for row in changes:
        names[_short_product(row.product).casefold()].add(row.product.casefold())
        sections[row.group, row.before, row.after][row.product].append(row.size)
    ambiguous = {name for name, originals in names.items() if len(originals) > 1}

    def order(key):
        group, old, new = key
        return tuple(GROUPS).index(group), RANK.get(new, 3), RANK.get(old, -1)

    pages, blocks, rows_used = [], [], 0
    for key in sorted(sections, key=order):
        products = sections[key]
        title = _section_title(*key, sum(map(len, products.values())))
        lines = []
        for product, sizes in sorted(products.items(), key=lambda item: _short_product(item[0]).casefold()):
            # Bound exceptional lists without splitting Telegram formatting tags.
            for i in range(0, len(sizes), 8):
                line = _product_line(product, sizes[i:i + 8], key[2] == "Habis", ambiguous)
                if lines and (len(lines) >= 13 or sum(map(len, lines)) + len(line) > 3000):
                    blocks.append((title, lines))
                    lines = []
                lines.append(line)
        blocks.append((title, lines))

    page = []
    for heading, lines in blocks:
        block = heading + "\n<blockquote>" + "\n".join(lines) + "</blockquote>"
        if page and (rows_used + len(lines) + 2 > 20 or len("\n\n".join(page)) + len(block) > 3400):
            pages.append("\n\n".join(page))
            page, rows_used = [], 0
        page.append(block)
        rows_used += len(lines) + 2
    return pages + ["\n\n".join(page)]


def _period(day, samples):
    if samples[0].date() == day:
        return f"{day:%d/%m/%Y}  ·  {samples[0]:%H:%M} – 18.00 WIB"
    start = day - DAY
    months = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des")
    left = str(start.day)
    if start.month != day.month:
        left += f" {months[start.month - 1]}"
    if start.year != day.year:
        left += f" {start.year}"
    return f"{left}–{day.day} {months[day.month - 1]} {day.year}  ·  18.00 WIB"


def _opening_label(day, samples):
    if samples and samples[0].date() == day:
        return f"{samples[0]:%d/%m/%Y %H:%M:%S}"
    return f"{day - DAY:%d/%m/%Y} 18.00"


def render(day, changes, samples, mode="all", page=0):
    counts = Counter(item.group for item in changes)
    title = "Rekap pertama" if samples[0].date() == day else "Rekap Harian"
    header = [f"📊 <b>{title}</b>  ·  {len(changes)} varian", _period(day, samples)]
    footer = f"<i>Data pukul {samples[0]:%H:%M} dan {samples[1]:%H:%M} WIB</i>"
    if not changes:
        return "\n".join(header + ["", "Tidak ada perbedaan stok pada kedua waktu tersebut.", "", footer]), None
    header.append(f"↓ <b>{counts['down']}</b> Berkurang     ↑ <b>{counts['up']}</b> Bertambah")
    if counts["new"] or counts["check"]:
        header.append(f"🆕 Varian baru {counts['new']}   🔎 Perlu dicek {counts['check']}")
    if counts["check"]:
        footer = "<i>Hilang dari katalog belum tentu habis.</i>\n" + footer
    pages = _pages([item for item in changes if mode in ("all", item.group)])
    page = min(page, len(pages) - 1)
    if len(pages) > 1:
        header.append(f"Halaman {page + 1} dari {len(pages)}")
    keyboard = types.InlineKeyboardMarkup(row_width=2)

    def button(label, action, index=0):
        return types.InlineKeyboardButton(label, callback_data=f"rekap:{day}:{action}:{index}")

    nav = []
    if page:
        nav.append(button("‹ Sebelumnya", mode, page - 1))
    if page + 1 < len(pages):
        nav.append(button("Lanjut ›", mode, page + 1))
    if nav:
        keyboard.row(*nav)
    if len(counts) > 1:
        filters = [button(label, key) for key, label in GROUPS.items() if counts[key] and key != mode]
        if mode != "all":
            filters.insert(0, button("Semua", "all"))
        keyboard.add(*filters)
    keyboard.row(button("📥 Unduh semua (CSV)", "csv"))
    return "\n".join(header) + "\n\n" + pages[page] + "\n\n" + footer, keyboard


def export_csv(day, changes, samples=None):
    def safe(value):
        return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) and value != "-" else value

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Perubahan", "Produk dan warna", "Ukuran", f"{_opening_label(day, samples)} WIB", f"{day:%d/%m/%Y} 18.00 WIB"])
    for item in changes:
        writer.writerow([GROUPS[item.group].split(" ", 1)[1], safe(item.product), safe(item.size),
                         item.before or "Belum di katalog", item.after or "Tidak di katalog"])
    file = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    file.name = f"rekap-vente-{day}.csv"
    return file


class MissingCloses(Exception):
    """Dates without a fresh sample. Do not cache incomplete reports."""


def _initial_sample(day):
    # Only use an explicitly saved opening sample for that exact date.
    row = database.read_snapshot(f"rekap-start-{day}")
    if not row or not row.get("data"):
        return None
    timestamp = datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00")).astimezone(WIB)
    if timestamp.date() != day or timestamp.hour >= 18:
        return None
    return {"sampled_at": row["updated_at"], "stocks": {k: v["stock"] for k, v in row["data"].items()}}


@lru_cache(maxsize=4)
def _closed_period(day):
    # Closed dates are immutable. Filters, pages and CSV reuse the same comparison.
    closes = database.daily_stock_closes(day - DAY, day)
    end = closes.get(day.isoformat())
    start = closes.get((day - DAY).isoformat())
    if end and not start:
        start = _initial_sample(day)
    if not start or not end:
        raise MissingCloses(*(d for d, row in ((day - DAY, start), (day, end)) if not row))
    pair = [start, end]
    samples = [datetime.fromisoformat(row["sampled_at"].replace("Z", "+00:00")).astimezone(WIB)
               for row in pair]
    return compare(pair[0]["stocks"], pair[1]["stocks"]), samples


def show(bot, message, callback=None):
    now = datetime.now(WIB)
    today = latest_close(now)
    day, mode, page = today, "all", 0
    if callback:
        match = re.fullmatch(r"rekap:(\d{4}-\d\d-\d\d):(all|down|up|new|check|csv):(\d{1,5})", callback)
        try:
            if not match:
                raise ValueError
            day, mode, page = date.fromisoformat(match[1]), match[2], int(match[3])
            if day > today or day < today - 34 * DAY:
                raise ValueError
        except ValueError:
            return bot.reply_to(message, "Buka /rekap untuk melihat periode terbaru.")
    try:
        changes, samples = _closed_period(day)
    except MissingCloses as exc:
        if not callback and day < now.date():
            try:
                opening = _initial_sample(now.date())
                if opening:
                    stamp = datetime.fromisoformat(opening["sampled_at"].replace("Z", "+00:00")).astimezone(WIB)
                    return bot.reply_to(message, f"📊 Rekap pertama\n\nStok awal tercatat pada {stamp:%d/%m/%Y pukul %H:%M:%S} WIB. "
                                        "Rekap akan dikirim otomatis hari ini pukul 18.00 WIB.")
            except (requests.RequestException, ValueError, KeyError, TypeError):
                return bot.reply_to(message, "Data awal belum bisa dibaca. Coba /rekap lagi sebentar.")
        dates = " dan ".join(d.strftime("%d/%m/%Y") for d in exc.args)
        earliest = day + (2 if day in exc.args else 1) * DAY
        hint = (f"Jika pemantauan lancar, cek lagi pada {earliest:%d/%m/%Y} pukul 18.00 WIB."
                if day == today else "Buka /rekap untuk melihat periode terbaru.")
        return bot.reply_to(message, f"📊 Rekap Harian\n\nCatatan stok pukul 18.00 WIB untuk {dates} belum tersedia. "
                            "Rekap perlu dua hari berturut-turut.\n\n" + hint)
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return bot.reply_to(message, "Data rekap belum bisa dibaca. Coba /rekap lagi sebentar.")
    if mode == "csv":
        return bot.send_document(message.chat.id, export_csv(day, changes, samples), caption=f"Rekap {day:%d/%m/%Y} · {len(changes)} varian")
    text, markup = render(day, changes, samples, mode, page)
    if callback:
        return bot.edit_message_text(text, message.chat.id, message.message_id, parse_mode="HTML", reply_markup=markup)
    return bot.reply_to(message, text, parse_mode="HTML", reply_markup=markup)


def deliver_evening(bot, day):
    """Send the interactive report once to each active account, including on quiet days."""
    changes, samples = _closed_period(day)
    text, markup = render(day, changes, samples)
    for account in database.recap_accounts():
        if account.get("role") != "admin" and account.get("plan_type") == "suspended":
            continue
        if not _is_user_active(account)[0]:
            continue
        chat_id = account["chat_id"]
        if not database.claim_daily_recap(chat_id, day):
            continue
        for attempt in range(3):
            try:
                bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)
                break
            except apihelper.ApiTelegramException as exc:
                if exc.error_code != 429 or attempt == 2:
                    print(f"[Rekap] Telegram rejected report: {exc.error_code}")
                    break
                delay = exc.result_json.get("parameters", {}).get("retry_after", 30)
                time.sleep(max(1, int(delay)))
            except Exception as exc:
                # Telegram may have accepted the message even if its response was lost.
                print(f"[Rekap] Telegram delivery uncertain: {type(exc).__name__}")
                break
        time.sleep(0.05)


def run_evening_worker(bot):
    # Independent of the catalog fetch loop. A restart after 18:00 catches
    # unclaimed recipients for this evening without repeating earlier sends.
    while True:
        now = datetime.now(WIB)
        target = now.replace(hour=18, minute=0, second=2, microsecond=0)
        if now >= target:
            try:
                deliver_evening(bot, now.date())
            except MissingCloses:
                print(f"[Rekap] Missing stock close for {now.date()}")
                if now < target + timedelta(minutes=15):
                    time.sleep(60)
                    continue
            except Exception as exc:
                print(f"[Rekap] Retry after {type(exc).__name__}")
                time.sleep(60)
                continue
            target += DAY
        time.sleep(max(1, (target - datetime.now(WIB)).total_seconds()))
