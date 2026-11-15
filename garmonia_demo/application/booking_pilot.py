"""Monthly CRM, booking history and customer-only scheduled messages."""

import asyncio
import json
import logging
import re
import time
from datetime import date, datetime, time as wall_time, timedelta
from html import escape
from pathlib import Path

from garmonia_demo.storage.sheets_crm import BOOKING_LABELS, archive_dates, normalize_phone, parse_sheet_status
from garmonia_demo.telegram.widget_adapter import queue


LOGGER = logging.getLogger(__name__)
SYNC_INTERVAL = 600
TERMINAL = {"cancelled", "no_show", "declined", "superseded", "expired"}


def visit_window(snapshot, timezone, check_in, check_out):
    if snapshot.get("is_fallback") and not snapshot.get("simple_visit"):
        return None, None
    simple = snapshot.get("simple_visit")
    cottage = snapshot.get("cottage")
    mode = snapshot.get("mode")
    if simple:
        mode = simple["mode"]
    elif mode is None:
        cottage_only = snapshot.get("product") == "cottage" or "cottage" in snapshot.get("price", {}).get("reasons", ())
        mode = 1 if cottage_only else 2 if cottage else 0
    slots = []
    if mode != 1:
        raw = f"{simple['bath_day']}T{simple['time']}" if simple else snapshot.get("start")
        if raw and len(raw) > 10:
            start = datetime.fromisoformat(raw)
            start = start.astimezone(timezone) if start.tzinfo else start.replace(tzinfo=timezone)
            hours = simple["hours"] if simple else snapshot.get("hours", 3)
            slots.append((start, start + timedelta(hours=hours)))
    if mode and (stay := simple or cottage):
        day = date.fromisoformat(stay["cottage_day" if simple else "day"])
        arrival = wall_time.fromisoformat(stay.get("check_in", check_in.isoformat()))
        departure = wall_time.fromisoformat(stay.get("check_out", check_out.isoformat()))
        slots.append((datetime.combine(day, arrival, timezone),
                      datetime.combine(day + timedelta(days=stay["nights"]), departure, timezone)))
    elif mode == 1 and snapshot.get("start"):
        # Older cottage requests carry an arrival but no agreed checkout.
        start = datetime.fromisoformat(snapshot["start"])
        return (start.astimezone(timezone) if start.tzinfo else start.replace(tzinfo=timezone)), None
    if not slots:
        return None, None
    return min(start for start, _ in slots), max(end for _, end in slots)


def calc_review_send_time(visit_end_dt, delay_hours=12, quiet_start=22, quiet_end=10):
    target = visit_end_dt + timedelta(hours=delay_hours)
    return after_quiet_hours(target, quiet_start, quiet_end)


def after_quiet_hours(target, quiet_start, quiet_end):
    hour = target.hour
    if quiet_start > quiet_end:
        if hour >= quiet_start:
            target += timedelta(days=1)
        elif hour >= quiet_end:
            return target
    elif not quiet_start <= hour < quiet_end:
        return target
    return target.replace(hour=quiet_end, minute=30, second=0, microsecond=0)


def customer_label(db, booking, now, threshold):
    phone, telegram_id = booking["phone_normalized"], booking["telegram_id"]
    history = db.execute(
        "SELECT CASE WHEN i.status IN ('cancelled','superseded') THEN i.status ELSE b.status END, "
        "b.visit_end_dt,b.total_amount FROM bookings b JOIN inquiries i ON i.id=b.order_id "
        "WHERE (b.created_at,b.order_id)<(?,?) AND ((?<>'' AND b.phone_normalized=?) OR b.telegram_id=?) "
        "UNION ALL SELECT status,visit_end_dt,total_amount FROM manual_bookings WHERE ?<>'' AND phone_normalized=?",
        (booking["created_at"], booking["order_id"], phone, phone, telegram_id, phone, phone),
    ).fetchall()
    completed = [row for row in history if row[0] in ("completed", "confirmed")
                 and row["visit_end_dt"] is not None and row["visit_end_dt"] <= now]
    cancelled = sum(row[0] in ("cancelled", "no_show") for row in history)
    if cancelled >= threshold or (cancelled and not completed):
        return f"⚠️ Ненадежный (Отмен/неявок: {cancelled} — брать 100% аванс!)"
    if completed:
        ltv = sum(row["total_amount"] for row in completed)
        suffix = f" | отмен: {cancelled}" if cancelled else ""
        return f"⭐️ Постоянный ({len(completed) + 1}-й визит | LTV: {ltv:,} ₽{suffix})".replace(",", " ")
    return "🆕 Новый клиент"


def guest_memo(config, start):
    if not config.get("enabled"):
        return ""
    info = {key: escape(str(value)) for key, value in config.items()}
    return (
        f"📋 <b>Памятка гостя к вашему визиту ({start:%d.%m.%Y в %H:%M})</b>\n\n"
        f"📍 <b>Адрес:</b> {info['address']}\n"
        f"🚗 <b>Парковка:</b> {info['parking']}\n"
        f"📶 <b>Wi-Fi:</b> сеть <code>{info['wifi_name']}</code> | пароль (нажмите, чтобы скопировать): "
        f"<code>{info['wifi_password']}</code>\n"
        f"🎵 <b>Музыка:</b> Bluetooth <code>{info['bluetooth_name']}</code>\n\n"
        f"🎒 <b>Что внутри и что взять с собой:</b>\n"
        f"• <b>Уже ждёт вас:</b> {info['included_items']}.\n"
        f"• <b>Возьмите с собой:</b> {info['bring_with_you']}.\n\n"
        f"ℹ️ <b>Важные мелочи:</b>\n• {info['rules_and_payment']}\n"
        f"• <b>Телефон администратора на месте:</b> {info['admin_phone']}"
    )


def review_thanks(stars):
    return ("Спасибо за вашу оценку! Мы обязательно учтём это в работе, чтобы стать лучше."
            if stars <= 3 else "Спасибо за высокую оценку! ❤️")


class BookingPilot:
    def __init__(self, repository, crm, quotes, settings):
        self.repository = repository
        self.crm = crm
        self.quotes = quotes
        self.timezone = quotes.timezone
        self.reminders = sorted({int(hour) for hour in settings.get("REMINDER_HOURS_BEFORE", "24,3").split(",")}, reverse=True)
        self.review_delay = int(settings.get("REVIEW_DELAY_HOURS", "12"))
        self.quiet_start = int(settings.get("QUIET_HOURS_START", "22"))
        self.quiet_end = int(settings.get("QUIET_HOURS_END", "10"))
        self.cancel_threshold = int(settings.get("CANCEL_THRESHOLD", "2"))
        if (min(self.reminders) <= 0 or self.review_delay < 0 or self.cancel_threshold <= 0
                or not 0 <= self.quiet_start <= 23 or not 0 <= self.quiet_end <= 23):
            raise ValueError("Недопустимые настройки расписания или порога отмен")
        path = Path(settings.get("GUEST_MEMO_PATH") or "guest_memo.json")
        if not path.is_absolute() and not path.is_file():
            path = Path(__file__).resolve().parents[1] / path
        self.memo = json.loads(path.read_text(encoding="utf-8-sig"))
        if self.memo.get("enabled"):
            guest_memo(self.memo, datetime.now(self.timezone))
        self.last_sync = None

    def local_datetime(self, timestamp):
        return datetime.fromtimestamp(timestamp, self.timezone)

    def booking_window(self, snapshot):
        cottage = self.quotes.catalog["cottage"]
        return visit_window(snapshot, self.timezone, wall_time.fromisoformat(cottage["check_in_from"]),
                            wall_time.fromisoformat(cottage["check_out_by"]))

    def record(self, db, order, snapshot, created_at, row):
        start, end = self.booking_window(snapshot)
        total = row[15] if isinstance(row[15], int) else 0
        db.execute(
            "INSERT OR IGNORE INTO bookings(order_id,phone_normalized,telegram_id,visit_start_dt,visit_end_dt,"
            "total_amount,status,service,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (order["id"], normalize_phone(snapshot.get("client_phone")), order["owner_id"],
             int(start.timestamp()) if start else None, int(end.timestamp()) if end else None, total,
             parse_sheet_status(order["sheet_status"]) or order["status"], row[6], created_at),
        )

    def backfill(self):
        with self.repository.write() as db:
            rows = db.execute(
                "SELECT i.id,i.snapshot,i.status,i.sheet_status,"
                "CASE WHEN i.anonymized_at IS NULL THEN q.owner_id END AS owner_id,j.payload,"
                "coalesce(i.created_at,e.created_at) AS opened FROM inquiries i "
                "JOIN quotes q ON q.id=i.quote_id JOIN inquiry_cards c ON c.inquiry_id=i.id "
                "JOIN delivery_jobs j ON j.id=c.job_id AND j.method='appendSheetRow' "
                "JOIN inquiry_events e ON e.inquiry_id=i.id AND e.version=1 "
                "WHERE NOT EXISTS (SELECT 1 FROM bookings b WHERE b.order_id=i.id)"
            ).fetchall()
            for order in rows:
                self.record(db, order, json.loads(order["snapshot"]), order["opened"],
                            json.loads(order["payload"])["row"])

    @staticmethod
    def manual_activity(row):
        padded = list(row[:20]) + [""] * max(0, 20 - len(row))
        created, category, bath, leave, _ = archive_dates(padded)
        if category == BOOKING_LABELS[1]:
            bath = None
        if category == BOOKING_LABELS[0]:
            leave = None
        if bath:
            hours = row[8] if len(row) > 8 and isinstance(row[8], (int, float)) else 3
            bath += timedelta(hours=hours)
        return created, max((value for value in (bath, leave) if value), default=None)

    def sync_sheet_statuses(self, now):
        data = self.crm.read_booking_rows(include_archives=True)
        self.crm.cache_booking_statuses({title: rows for title, rows in data.items()
                                         if not title.startswith("Архив ")})
        with self.repository.write() as db:
            orders = {row["order_id"]: row for row in db.execute("SELECT * FROM bookings")}
            matches = {}
            ambiguous = set()
            db.execute("DELETE FROM manual_bookings")
            for title, rows in data.items():
                monthly = self.crm.is_monthly(title)
                numbered = self.crm.numbered_rows(rows, monthly=monthly)
                for order_id, (index, row) in numbered.items():
                    if order_id not in orders:
                        continue
                    if order_id in matches:
                        ambiguous.add(order_id)
                    matches[order_id] = (title, index, row[2])
                for index, row in enumerate(rows, 2):
                    if len(row) < 5 or (monthly and len(row) > 20 and row[20] == "Telegram"):
                        continue
                    if not monthly and str(row[0]).strip().isdigit() and int(row[0]) in orders:
                        continue
                    phone = normalize_phone(row[4])
                    status = parse_sheet_status(row[2])
                    if not phone or status is None:
                        continue
                    created, leave = self.manual_activity(row)
                    end = int(leave.timestamp()) if leave else None
                    last_activity = end if end is not None else int(created.timestamp()) if created else None
                    if last_activity is not None and last_activity < now - 60 * 86400:
                        continue
                    total = row[15] if len(row) > 15 and isinstance(row[15], (int, float)) else 0
                    db.execute("INSERT INTO manual_bookings VALUES(?,?,?,?,?,?)",
                               (title, index, phone, end, int(total), status))
            for order_id, (title, index, label) in matches.items():
                if order_id in ambiguous:
                    continue
                status = parse_sheet_status(label)
                db.execute("UPDATE bookings SET sheet_title=?,row_number=?,status=? WHERE order_id=?",
                           (title, index, status or "unknown", order_id))
        self.last_sync = now
        return {order: parse_sheet_status(entry[2]) for order, entry in matches.items() if order not in ambiguous}

    def export(self, payload, now):
        row = payload["row"]
        self.backfill()
        # A failed read postpones classification, so a Sheets outage cannot label an existing client as new.
        self.sync_sheet_statuses(now)
        with self.repository.connect() as db:
            booking = db.execute("SELECT * FROM bookings WHERE order_id=?", (row[0],)).fetchone()
            label = customer_label(db, booking, now, self.cancel_threshold)
        day = self.local_datetime(booking["visit_start_dt"] or booking["created_at"]).date()
        title, index = self.crm.append_monthly(row, day, label, payload.get("replaces"))
        with self.repository.write() as db:
            db.execute("UPDATE bookings SET sheet_title=?,row_number=? WHERE order_id=?", (title, index, row[0]))
        return index

    def callback(self, db, ctx, callback, parts):
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        if (len(parts) != 3 or not re.fullmatch(r"[1-9][0-9]{0,17}", parts[1])
                or parts[2] not in "12345" or len(parts[2]) != 1
                or chat.get("type") != "private" or chat.get("id") != callback["from"]["id"]):
            return "Оценка недоступна"
        order, stars = map(int, parts[1:])
        row = db.execute(
            "SELECT b.rating,b.status,j.remote_message_id FROM bookings b JOIN booking_messages m USING(order_id) "
            "JOIN delivery_jobs j ON j.id=m.job_id JOIN inquiries i ON i.id=b.order_id "
            "WHERE b.order_id=? AND b.telegram_id=? AND m.kind='review' "
            "AND i.status NOT IN ('cancelled','declined','superseded')",
            (order, chat["id"]),
        ).fetchone()
        if (row is None or row["status"] in TERMINAL or row["remote_message_id"] is None
                or row["remote_message_id"] != message.get("message_id")):
            return "Оценка недоступна"
        if row["rating"] is not None:
            return "Оценка уже сохранена"
        db.execute("UPDATE bookings SET rating=? WHERE order_id=?", (stars, order))
        queue(db, ctx[0], ctx[1], "editMessageText", {
            "chat_id": chat["id"], "message_id": message["message_id"], "text": review_thanks(stars),
            "reply_markup": {"inline_keyboard": []},
        }, None)
        return "Оценка сохранена"

    def candidate_bookings(self, db, now):
        return db.execute(
            "SELECT b.* FROM bookings b JOIN inquiries i ON i.id=b.order_id "
            "WHERE b.telegram_id IS NOT NULL AND b.visit_start_dt IS NOT NULL "
            "AND b.visit_start_dt<=? AND coalesce(b.visit_end_dt,b.visit_start_dt)>=? "
            "AND i.status NOT IN ('cancelled','declined','superseded')",
            (now + max(self.reminders) * 3600, now - (self.review_delay + 48) * 3600),
        ).fetchall()

    def due_message(self, booking, now):
        start = self.local_datetime(booking["visit_start_dt"])
        current = self.local_datetime(now)
        if current < start:
            due = [hour for hour in self.reminders if current >= start - timedelta(hours=hour)]
            return f"reminder:{min(due)}" if due else None
        if booking["visit_end_dt"] is None:
            return None
        end = self.local_datetime(booking["visit_end_dt"])
        target = calc_review_send_time(end, self.review_delay, self.quiet_start, self.quiet_end)
        if current >= target and after_quiet_hours(current, self.quiet_start, self.quiet_end) == current:
            return "review"
        return None

    def pending_messages(self, db, now):
        sent = {(row["order_id"], row["kind"]) for row in db.execute("SELECT order_id,kind FROM booking_messages")}
        return [(booking, kind) for booking in self.candidate_bookings(db, now)
                if (kind := self.due_message(booking, now)) and (booking["order_id"], kind) not in sent
                and self.notification_sheet(booking["sheet_title"] or "")]

    def notification_sheet(self, title):
        return self.crm.is_monthly(title)

    def enqueue_due(self, db, now, statuses):
        for booking, kind in self.pending_messages(db, now):
            order = booking["order_id"]
            status = statuses.get(order)
            if status in TERMINAL:
                db.execute("INSERT OR IGNORE INTO booking_messages(order_id,kind) VALUES(?,?)", (order, kind))
                continue
            if status != "confirmed" and (status != "completed" or kind != "review"):
                continue
            reserved = db.execute("INSERT OR IGNORE INTO booking_messages(order_id,kind) VALUES(?,?)",
                                  (order, kind)).rowcount
            if reserved:
                job = queue(db, 0, 0, "sendMessage", self.message_payload(booking, kind), None)
                db.execute("UPDATE booking_messages SET job_id=? WHERE order_id=? AND kind=?", (job, order, kind))
                db.execute("UPDATE delivery_jobs SET released=1 WHERE id=?", (job,))

    def message_payload(self, booking, kind):
        order = booking["order_id"]
        payload = {"chat_id": booking["telegram_id"]}
        if kind == "review":
            payload.update(text="Спасибо, что выбрали нас! Пожалуйста, оцените, насколько вам всё понравилось, от 1 до 5 звёзд:",
                           reply_markup={"inline_keyboard": [[
                               {"text": f"{stars} ⭐️", "callback_data": f"rate:{order}:{stars}"}
                               for stars in range(1, 6)
                           ]]})
        else:
            start = self.local_datetime(booking["visit_start_dt"])
            text = f"Напоминаем о записи №{order} на {start:%d.%m.%Y в %H:%M} по местному времени. {booking['service']}."
            short_notice = booking["created_at"] > booking["visit_start_dt"] - max(self.reminders) * 3600
            memo = guest_memo(self.memo, start) if short_notice or kind == f"reminder:{min(self.reminders)}" else ""
            payload.update(text=escape(text) + ("\n\n" + memo if memo else ""), parse_mode="HTML")
        return payload

    def tick(self, now):
        self.backfill()
        with self.repository.sheet_write():
            self.crm.get_or_create_monthly_sheet(self.local_datetime(now).date())
            with self.repository.connect() as db:
                pending = db.execute("SELECT order_id,rating,sheet_title FROM bookings "
                                     "WHERE rating IS NOT NULL AND NOT rating_synced").fetchall()
                due = self.pending_messages(db, now)
            for row in pending:
                if self.crm.write_rating(row["order_id"], row["rating"], row["sheet_title"]):
                    with self.repository.write() as db:
                        db.execute("UPDATE bookings SET rating_synced=1 WHERE order_id=?", (row["order_id"],))
            interval = 120 if due else SYNC_INTERVAL
            if self.last_sync is not None and now - self.last_sync < interval:
                return
            statuses = self.sync_sheet_statuses(now)
            with self.repository.write() as db:
                self.enqueue_due(db, now, statuses)

    def delivery_allowed(self, job_id, now):
        with self.repository.connect() as db:
            booking = db.execute(
                "SELECT b.*,m.kind,i.status AS local_status FROM booking_messages m "
                "JOIN bookings b USING(order_id) JOIN inquiries i ON i.id=b.order_id WHERE m.job_id=?",
                (job_id,),
            ).fetchone()
        if booking is None:
            return True
        if booking["local_status"] in TERMINAL:
            return False
        if booking["kind"] != "review" and self.due_message(booking, now) != booking["kind"]:
            return False
        if booking["kind"] == "review":
            current = self.local_datetime(now)
            if now > booking["visit_end_dt"] + (self.review_delay + 48) * 3600:
                return False
            if after_quiet_hours(current, self.quiet_start, self.quiet_end) != current:
                return None
        entry = self.crm.locate(booking["order_id"], booking["sheet_title"])
        status = parse_sheet_status(entry[2][2]) if entry else None
        return status == "confirmed" or booking["kind"] == "review" and status == "completed"

    async def run(self, stop):
        delay = 30
        while not stop.is_set():
            try:
                await asyncio.to_thread(self.tick, int(time.time()))
                delay = 30
            except Exception as error:
                LOGGER.warning("Повтор синхронизации бронирований (%s)", type(error).__name__)
                delay = min(delay * 2, 300)
            await asyncio.to_thread(stop.wait, delay)
