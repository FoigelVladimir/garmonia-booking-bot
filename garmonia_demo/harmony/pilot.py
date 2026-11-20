"""Connect the Harmony widget and Telegram callbacks to PostgreSQL bookings."""
import logging
from datetime import UTC, date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg import OperationalError

from garmonia_demo.application.inquiries import Inquiries
from garmonia_demo.application.quotes import TREATMENTS, TUBS, rubles
from garmonia_demo.core.domain import Allocation, Conflict, Draft, cottage_allocation, joint_times
from garmonia_demo.domain.pricing import visit_totals
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.telegram.widget_adapter import queue

LOGGER = logging.getLogger(__name__)
SERVICE_NAMES = {"bath": "Баня", "cottage": "Коттедж", "both": "Баня и коттедж"}
STATUSES = {"pending": "ожидает ответа", "confirmed": "подтверждена", "cancelled": "отменена",
            "rejected": "отклонена", "completed": "завершена"}


def pilot_summary(service, start, end, total, details=()):
    value = rubles(total) if total is not None else "уточнит администратор"
    dates = f"{start:%d.%m.%Y %H:%M} — {end:%d.%m.%Y %H:%M}" if end else f"{start:%d.%m.%Y %H:%M}"
    return "\n".join((f"{SERVICE_NAMES[service]} · {dates}", *details, f"Предварительная сумма: {value}",
                      "Предоплата согласуется с администратором."))


def from_snapshot(quotes, snapshot, tenant):
    service = ("bath", "cottage", "both")[snapshot["mode"]]
    zone = ZoneInfo(tenant["timezone"])
    resources = []
    if service != "cottage":
        raw = snapshot.get("start") or ""
        if len(raw) <= 10:
            raise ValueError("Укажите дату и время бани.")
        bath = datetime.fromisoformat(raw)
        bath = bath.astimezone(zone) if bath.tzinfo else bath.replace(tzinfo=zone)
        if bath.minute not in (0, 30) or bath.second:
            raise ValueError("Выберите время начала бани с шагом 30 минут.")
        end = (bath.astimezone(UTC) + timedelta(hours=snapshot.get("hours", 3))).astimezone(zone)
        resources.append(Allocation("bath", bath, end))
    stay = snapshot.get("cottage")
    if service != "bath":
        if not stay:
            raise ValueError("Укажите дату заезда и число ночей.")
        resources.append(cottage_allocation(tenant, date.fromisoformat(stay["day"]), stay["nights"]))
        # Apply automatic discounts. A birthday discount still requires proof.
        discounts = {key: {**value, "status": "confirmed"} if not value.get("document") else value
                     for key, value in snapshot["discounts"].items()}
        snapshot = {**snapshot, "discounts": discounts}
    start = min(item.start for item in resources)
    end = max(item.end for item in resources)
    total, partial = visit_totals(snapshot)
    total = None if partial else total
    prepay = min(total, quotes.terms["advance"]) if total is not None and service == "bath" else None
    lines = list(joint_times(resources)) if service == "both" else []
    if service != "cottage":
        _, guests, tub, treatment, people = snapshot["selection"]
        lines.append(f"Гостей в бане: {guests}")
        if tub:
            lines.append(f"Чан: {TUBS[tub]}")
        if treatment:
            lines.append(f"Парение: {TREATMENTS[treatment]}, гостей: {people}")
    if stay := snapshot.get("cottage"):
        lines.append(f'Коттедж: заезд {stay["day"]}, ночей: {stay["nights"]}, гостей: {stay["guests"]}')
    summary = pilot_summary(service, start, end, total, lines)
    return Draft(service, start.date(), summary, total, prepay, tuple(resources), start, end)


class PilotInquiries(Inquiries):
    def __init__(self, quotes, store):
        super().__init__(quotes)
        self.store = store

    def open_pilot_form(self, db, ctx, actor, draft, quote_id=None):
        source_key = f"tg:{ctx[0]}:{ctx[1]}:{actor}"
        try:
            booking = self.store.start(actor, draft, source_key=source_key)
        except Conflict as error:
            try:
                choices = self.store.alternatives(draft) if draft.service == "bath" else []
            except OperationalError:
                choices = []
            suffix = (" Ближайшие окна: " + ", ".join(v.strftime("%d.%m %H:%M") for v in choices) + "."
                      if choices else "")
            raise ValueError(str(error) + suffix) from None
        except OperationalError:
            LOGGER.warning("Temporary PostgreSQL booking failure")
            raise ValueError("Расписание временно недоступно. Попробуйте позже.") from None
        if booking["status"] not in ("held", "draft"):
            return "Заявка уже передана администратору."
        queue(db, ctx[0], ctx[1], "sendBookingForm", {"chat_id": actor, "booking_id": str(booking["id"])}, quote_id)
        return "Откройте ссылку в чате и заполните форму."

    def request_contact(self, db, ctx, chat, snapshot, quote_id):
        try:
            draft = from_snapshot(self.quotes, snapshot, self.store.get_tenant())
        except OperationalError:
            raise ValueError("Расписание временно недоступно. Попробуйте позже.") from None
        text = self.open_pilot_form(db, ctx, chat, draft, quote_id)
        return {"ok": 1, "review": text, "contact_required": True}

    def active_count(self, db, chat, now):
        try:
            return self.store.active_count(chat)
        except OperationalError:
            return 0

    @staticmethod
    def request_line(row):
        return (f'№{row["public_number"]} · {SERVICE_NAMES[row["service"]]} · '
                f'{STATUSES.get(row["status"], "обработана")}')

    def customer_list(self, db, ctx, chat, return_to=None):
        try:
            rows = self.store.list_bookings(chat)
        except OperationalError:
            self.message(db, ctx, chat, "Заявки временно недоступны.")
            return
        if not rows:
            self.message(db, ctx, chat, "У вас пока нет заявок.")
            return
        lines = [self.request_line(row) for row in rows[:8]]
        buttons = [[{"text": f'Отменить заявку №{r["public_number"]}', "callback_data": f'pg:cancel:{r["id"]}'}]
                   for r in rows[:8] if r["status"] == "pending"]
        if return_to:
            buttons.append([{"text": "Вернуться к виджету", "callback_data": return_to}])
        self.message(db, ctx, chat, "\n".join(lines), markup={"inline_keyboard": buttons} if buttons else None)


class PilotHandlers(QuoteHandlers):
    def callback(self, db, ctx, actor, data):
        if not data.startswith("pg:"):
            return super().callback(db, ctx, actor, data)
        parts = data.split(":")
        if len(parts) != 3:
            return "Действие недоступно."
        try:
            booking_id = UUID(parts[2])
            store = self.inquiries.store
            with store.connect() as conn:
                tenant = store.tenant(conn)
            admin = actor == tenant["admin_chat_id"]
            action = {"confirm": "confirmed", "reject": "rejected", "cancel": "cancelled"}.get(parts[1])
            row = store.change_status(booking_id, action, actor=actor, admin=admin)
        except (ValueError, OperationalError):
            return "Действие недоступно. Повторите позже."
        if not row:
            return "Заявка уже обработана или действие недоступно."
        return f'Заявка {STATUSES[row["status"]]}.'
