"""Process widget requests and chat confirmations using the shared inquiry outbox."""

import json
import secrets
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from garmonia_demo.application.inquiries import Inquiries, parse_contact
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.storage.repository import Repository, encode
from garmonia_demo.storage.sheets_crm import CANCELLED_BY_CLIENT, MemoryCRM, parse_sheet_status
from garmonia_demo.telegram.entry import NEW_CALCULATION
from garmonia_demo.telegram.widget_adapter import queue

from mylnya_demo.crm import MylnyaBookingPilot, MylnyaSheets, inquiry_row
from mylnya_demo.pricing import (
    ADVANCE, BIRTHDAY_CONFIRMATION, HALL_IDS, HALLS, HORIZON, ITEMS, MODE_IDS, MODES, PREPARATIONS, ZONE, Visit, price,
)

CATALOG_VERSION = 1
SESSION_SECONDS = 900
CHANGE_NOTICE = "Изменить или отменить заявку в чате можно за 48 часов до визита или раньше."
BATH_RULES = (
    "Правила бани\n\n"
    "Комплекс открыт ежедневно с 10:00 до 02:00 по Омску.\n"
    "До 15 взрослых. Дети младше 10 лет посещают бесплатно.\n"
    "Отмена возможна за 48 часов до визита или раньше.\n"
    "Скидка ко дню рождения действует при бронировании от 3 часов. При продлении скидка не действует.\n"
    "Скидка 15% для гостей с инвалидностью. Условия уточнит администратор."
)
NAVIGATION = [[{"text": "Мои заявки", "callback_data": "my_requests"}],
              [{"text": "Новый расчёт", "callback_data": "mylnya:new"}]]


class MylnyaInquiries(Inquiries):
    source_label = "Браузерный стенд"

    def sheet_row(self, inquiry_id, created_at, snapshot, username):
        return inquiry_row(inquiry_id, created_at, snapshot, source=snapshot.get("booking_source", self.source_label))

    def contact_confirmation_text(self, snapshot, text):
        return Booking.summary(snapshot, detailed=True) + "\n\n" + text

    def submission_text(self, inquiry_id):
        if isinstance(self.crm, MemoryCRM):
            return f"Заявка №{inquiry_id} сохранена в стенде. Статус можно посмотреть в разделе «Мои заявки»."
        return f"Заявка №{inquiry_id} сохранена. Передаём её администратору. Статус доступен в разделе «Мои заявки»."

    def replacement_candidate(self, db, chat, now, snapshot):
        if edit := snapshot.get("edit_id"):
            rows = self.active_rows(db, chat, now)
            return next((row for row in rows if row["id"] == edit), None), False
        return super().replacement_candidate(db, chat, now, snapshot)

    @staticmethod
    def replacement_notice(previous, eviction):
        if eviction:
            return Inquiries.replacement_notice(previous, eviction)
        return f"🔄 Этот расчёт заменяет заявку №{previous['id']}."


class Booking:
    def __init__(self, db_path, crm=None, clock=time.time, *, transport=None, settings=None):
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.repository = Repository(path)
        self.crm = crm if crm is not None else MemoryCRM()
        self.clock = clock
        self.pilot = (MylnyaBookingPilot(self.repository, self.crm, settings or {})
                      if isinstance(self.crm, MylnyaSheets) else None)
        self.inquiries = MylnyaInquiries(SimpleNamespace(timezone=ZONE), crm=self.crm, booking_pilot=self.pilot)
        if transport:
            self.inquiries.source_label = "Telegram"
        self.worker = Worker(self.repository, transport or preview_send, clock, crm=self.crm, telegram_admin=False,
                             booking_pilot=self.pilot, local_preview=isinstance(self.crm, MemoryCRM))
        with self.repository.write() as db:
            db.execute("INSERT OR IGNORE INTO catalog_versions VALUES(?,?,?)",
                       (CATALOG_VERSION, CATALOG_VERSION, encode({"business": "mylnya", "items": ITEMS})))

    def now(self):
        return datetime.fromtimestamp(self.clock(), ZONE)

    def initial(self):
        now = self.now()
        hour = max(10, now.hour + 1)
        # A three-hour default no longer fits today after 22:00.
        offset = int(hour > 23)
        return {"day": now.date().isoformat(), "min": min(hour, 25), "horizon": HORIZON,
                "visit": [0, 0, offset, 10 if offset else max(18, hour), 3, 6, 0,
                          *([0] * (len(ITEMS) + 1))]}

    @staticmethod
    def context(now):
        return (0, secrets.randbits(61), int(now.timestamp()))

    @contextmanager
    def transaction(self, db, ctx):
        if db is not None:
            yield db
        else:
            with self.repository.write() as connection:
                yield connection
                self.release_chat(connection, ctx)

    def widget_query(self, chat, payload, base_day, edit_id=None, *, db=None, ctx=None, source=None):
        if payload == "my_requests":
            self.manage(chat, payload, db=db, ctx=ctx)
            return {"ok": 1}
        if payload == "rules":
            ctx = ctx or self.context(self.now())
            with self.transaction(db, ctx) as db:
                self.inquiries.message(db, ctx, chat, BATH_RULES)
            return {"ok": 1}
        action = payload[:2] if isinstance(payload, str) else ""
        if action in ("s1", "f1"):
            payload = "m1" + payload[2:]
        now = datetime.fromtimestamp(ctx[2], ZONE) if ctx else self.now()
        if base_day != now.date():
            raise ValueError("В Омске наступил новый день. Обновите страницу и выберите дату.")
        visit = Visit.from_payload(payload)
        start = visit.start(base_day)
        if start <= now:
            raise ValueError("Выберите время в будущем.")
        end = start + timedelta(hours=visit.duration)
        amount = price(visit, base_day)
        snapshot = {
            "start": start.isoformat(), "end": end.isoformat(),
            "business_day": (base_day + timedelta(days=visit.offset)).isoformat(),
            "hall_id": HALL_IDS[visit.hall], "format_id": MODE_IDS[visit.mode],
            "hall": HALLS[visit.hall], "format": MODES[visit.mode], "hours": visit.duration,
            "guests": visit.guests, "price": {"tot": amount["total"] * 100, "reasons": []},
            "total": amount["total"], "advance": ADVANCE, "rent": amount["rent"],
            "birthday": amount["birthday"], "free": amount["free"], "gift_hours": amount["gift_hours"],
            "accessibility_discount": visit.accessibility_discount,
            "extras": [[item[0], quantity, cost] for item, quantity, cost in
                       zip(ITEMS, visit.quantities, amount["extras"], strict=True) if quantity],
            "preparation": [label for index, label in enumerate(PREPARATIONS)
                            if visit.preparation & (1 << index)],
        }
        if source:
            snapshot["booking_source"] = source
        ctx = ctx or self.context(now)
        if action == "f1":
            snapshot.pop("accessibility_discount", None)
            with self.transaction(db, ctx) as db:
                self.inquiries.message(db, ctx, chat, "Мыльня-Купальня\n\n" + self.summary(snapshot, detailed=True))
            return {"ok": 1}
        if edit_id and db is None:
            self.refresh_statuses(chat, ctx[2])
        with self.transaction(db, ctx) as db:
            if edit_id:
                self.editable(db, chat, edit_id, ctx[2], snapshot["business_day"])
                snapshot["edit_id"] = edit_id
            prior = self.current_prompt(db, chat, ctx[2])
            prior_data = json.loads(prior["data"]) if prior else {}
            if (action != "s1" and prior_data.get("payload") == payload and
                    prior_data["snapshot"]["start"] == start.isoformat() and
                    prior_data["snapshot"].get("edit_id") == edit_id and
                    prior_data["snapshot"].get("booking_source") == source):
                return {"ok": 1, "total": amount["total"]}
            if action != "s1":
                db.execute("UPDATE inquiry_prompts SET expires_at=? WHERE chat_id=? AND result_id IS NULL",
                           (ctx[2], chat))
            quote = db.execute(
                "INSERT INTO quotes(owner_id,chat_id,created_at,expires_at) VALUES(?,?,?,?)",
                (chat, chat, ctx[2], max(ctx[2] + SESSION_SECONDS, int(end.timestamp()))),
            ).lastrowid
            db.execute(
                "INSERT INTO quote_revisions(quote_id,revision,schema_version,price_version,selection,"
                "breakdown,created_at,expires_at,visit_start,visit_draft) VALUES(?,1,?,?,?,?,?,?,?,?)",
                (quote, CATALOG_VERSION, CATALOG_VERSION, encode(payload), encode(amount),
                 ctx[2], ctx[2] + SESSION_SECONDS, start.isoformat(),
                 encode({"edit": edit_id}) if action == "s1" else None),
            )
            db.execute("UPDATE quotes SET current_revision=1 WHERE id=?", (quote,))
            if action == "s1":
                self.inquiries.message(db, ctx, chat, "Расчёт сохранён.\n\n" + self.summary(snapshot),
                                      markup={"inline_keyboard": [[{"text": "Открыть расчёт",
                                                                   "callback_data": f"mylnya:saved:{quote}"}]]})
                return {"ok": 1}
            self.inquiries.prompt(
                db, ctx, chat, chat, quote, "mylnya_contact",
                {"revision": 1, "snapshot": snapshot, "payload": payload},
                f"{self.summary(snapshot)}\n\nНапишите имя и номер телефона одним сообщением. "
                "Если нужно, добавьте пожелание.",
            )
        return {"ok": 1, "total": amount["total"]}

    @staticmethod
    def summary(snapshot, *, detailed=False):
        start = datetime.fromisoformat(snapshot["start"])
        end = datetime.fromisoformat(snapshot["end"])
        total = f"{snapshot['total']:,}".replace(",", " ")
        advance = f"{ADVANCE:,}".replace(",", " ")
        lines = [f"{snapshot['hall']} — {snapshot['format']}",
                 f"{start:%d.%m.%Y}, {start:%H:%M}–{end:%H:%M}, гостей: {snapshot['guests']}"]
        if detailed:
            lines.extend(f"{name} × {quantity} — {cost} ₽" for name, quantity, cost in snapshot["extras"])
            lines.extend(snapshot["preparation"])
            if snapshot["free"]:
                lines.append(f"Часы в подарок: {snapshot.get('gift_hours', 1)}")
            if snapshot["birthday"]:
                lines.append(f"Скидка ко дню рождения: {snapshot['birthday']} ₽. {BIRTHDAY_CONFIRMATION}")
            if snapshot.get("accessibility_discount"):
                lines.append("Скидка 15% для гостей с инвалидностью: уточнит администратор.")
        lines.append(f"Итого {total} ₽, предоплата {advance} ₽")
        return "\n".join(lines)

    @staticmethod
    def current_prompt(db, chat, now):
        return db.execute("SELECT * FROM inquiry_prompts WHERE chat_id=? AND result_id IS NULL "
                          "AND expires_at>? ORDER BY rowid DESC LIMIT 1", (chat, now)).fetchone()

    def refresh_statuses(self, chat, now):
        # The cache and Google I/O run outside the submission transaction.
        with self.repository.connect() as db:
            rows = self.inquiries.active_rows(db, chat, now, include_final=True)
        statuses = self.crm.fetch_sheet_statuses([row["id"] for row in rows])
        if not statuses:
            return
        with self.repository.write() as db:
            rows = self.inquiries.active_rows(db, chat, now, include_final=True)
            self.inquiries.apply_sheet_statuses(db, rows, now, statuses)

    def chat_message(self, chat, text, *, db=None, ctx=None):
        if text.casefold() in ("/my", "мои заявки"):
            self.callback(chat, "my_requests", db=db, ctx=ctx)
            return
        ctx = ctx or self.context(self.now())
        contact = parse_contact(text)
        if contact and db is None:
            self.refresh_statuses(chat, ctx[2])
        with self.transaction(db, ctx) as db:
            prompt = self.current_prompt(db, chat, ctx[2])
            if not prompt:
                self.inquiries.message(db, ctx, chat,
                                       "Чтобы оставить заявку, отправьте расчёт из карточки.",
                                       markup={"inline_keyboard": NAVIGATION})
            elif prompt["kind"] == "contact_confirm":
                self.inquiries.message(db, ctx, chat,
                                       "Нажмите «Да, отправить заявку» под карточкой. "
                                       "Чтобы исправить данные, выберите «Изменить имя/телефон».")
            elif not contact:
                self.inquiries.message(db, ctx, chat, "Напишите имя и телефон, например: Иван, +79991234567.",
                                       prompt["quote_id"])
            else:
                data = json.loads(prompt["data"])
                name, phone, note = contact
                data["snapshot"].update(client_name=name, client_phone=phone, note=note)
                self.inquiries.confirm_contacts(db, ctx, prompt, data)

    def callback(self, chat, action, *, db=None, ctx=None):
        if action == NEW_CALCULATION:
            action = "mylnya:new"
        if action == "my_requests" or action.startswith("mylnya:"):
            return self.manage(chat, action, db=db, ctx=ctx)
        ctx = ctx or self.context(self.now())
        if action.endswith(":confirm_contact") and db is None:
            self.refresh_statuses(chat, ctx[2])
        with self.transaction(db, ctx) as db:
            prompt = self.current_prompt(db, chat, ctx[2])
            prefix = f"i:{prompt['token']}:" if prompt else ""
            if not prefix or prompt["kind"] != "contact_confirm" or action not in (
                prefix + "confirm_contact", prefix + "edit_contact"
            ):
                raise ValueError("Это подтверждение устарело. Отправьте расчёт из виджета ещё раз.")
            data = json.loads(prompt["data"])
            if action == prefix + "edit_contact":
                self.inquiries.prompt(db, ctx, chat, chat, prompt["quote_id"], "mylnya_contact",
                                      data, "Напишите имя и телефон ещё раз.")
                db.execute("UPDATE inquiry_prompts SET expires_at=? WHERE token=?", (ctx[2], prompt["token"]))
            elif datetime.fromisoformat(data["snapshot"]["start"]).timestamp() <= ctx[2]:
                self.inquiries.message(db, ctx, chat, "Время визита прошло. Обновите расчёт и отправьте его снова.")
                db.execute("UPDATE inquiry_prompts SET expires_at=? WHERE token=?", (ctx[2], prompt["token"]))
            else:
                snapshot = data["snapshot"]
                if edit := snapshot.get("edit_id"):
                    self.editable(db, chat, edit, ctx[2], snapshot["business_day"])
                self.inquiries.finalize_inquiry(db, ctx, prompt)
                if snapshot.get("booking_source") and db.execute(
                    "SELECT result_id FROM inquiry_prompts WHERE token=?", (prompt["token"],)
                ).fetchone()[0]:
                    db.execute("UPDATE simple_bookings SET status='submitted',version=version+1,updated_at=? "
                               "WHERE chat_id=? AND json_extract(data,'$.quote_id')=?", (ctx[2], chat, prompt["quote_id"]))
        return {}

    def editable(self, db, chat, inquiry_id, now, business_day=None):
        rows = self.inquiries.active_rows(db, chat, now)
        row = next((item for item in rows if item["id"] == inquiry_id), None)
        if row is None:
            raise ValueError("Заявку уже нельзя изменить в чате. Если нужно, свяжитесь с администратором.")
        snapshot = json.loads(row["snapshot"])
        if datetime.fromisoformat(snapshot["start"]).timestamp() - now < 48 * 3600:
            raise ValueError(CHANGE_NOTICE)
        if business_day and any(item["id"] != inquiry_id and item["visit_date_key"] == business_day for item in rows):
            raise ValueError("На эту дату уже есть другая заявка. Выберите другую дату.")
        return row

    def manage(self, chat, action, *, db=None, ctx=None):
        ctx = ctx or self.context(self.now())
        if action == "mylnya:new":
            return {"widget": self.initial()}
        if action.startswith("mylnya:saved:"):
            quote_id = int(action.rsplit(":", 1)[-1])
            with (nullcontext(db) if db is not None else self.repository.connect()) as connection:
                saved = connection.execute(
                    "SELECT r.selection,r.visit_start,r.visit_draft FROM quotes q JOIN quote_revisions r "
                    "ON r.quote_id=q.id AND r.revision=q.current_revision "
                    "WHERE q.id=? AND q.owner_id=? AND q.chat_id=? AND q.expires_at>? AND r.visit_draft IS NOT NULL",
                    (quote_id, chat, chat, ctx[2]),
                ).fetchone()
            if not saved:
                raise ValueError("Сохранённый расчёт недоступен.")
            visit = [int(value) for value in json.loads(saved["selection"]).split("|")[1:]]
            start = datetime.fromisoformat(saved["visit_start"])
            now = self.now()
            day = start.date() - timedelta(days=int(visit[3] == 24))
            offset = (day - now.date()).days
            if not 0 <= offset <= HORIZON or start <= now:
                raise ValueError("Дата сохранённого расчёта прошла. Сделайте новый расчёт.")
            visit[2] = offset
            return {"widget": {**self.initial(), "visit": visit, **json.loads(saved["visit_draft"])}}
        if db is None:
            self.refresh_statuses(chat, ctx[2])
        with self.transaction(db, ctx) as db:
            recent = self.read_inquiries(db, chat)
            if action == "my_requests":
                rows = recent[:5]
                text = "У вас пока нет заявок."
                buttons = NAVIGATION[1:]
                if rows:
                    text = "Последние заявки\n\n" + "\n\n".join(self.status_card(row) for row in rows)
                    buttons = [[{"text": f"Открыть заявку №{row['id']}", "callback_data": f"mylnya:open:{row['id']}"}]
                               for row in rows] + NAVIGATION[1:]
            else:
                _, command, ident = action.split(":")
                inquiry_id = int(ident)
                selected = next((row for row in recent if row["id"] == inquiry_id), None)
                if not selected:
                    raise ValueError("Заявка не найдена. Откройте «Мои заявки».")
                buttons = NAVIGATION
                if command == "open":
                    text = self.status_card(selected)
                    try:
                        self.editable(db, chat, inquiry_id, ctx[2])
                    except ValueError:
                        text += "\n\nПо вопросам записи свяжитесь с комплексом: +7 983 627 45 99."
                    else:
                        buttons = [[{"text": "Изменить визит", "callback_data": f"mylnya:edit:{inquiry_id}"},
                                    {"text": "Отменить заявку", "callback_data": f"mylnya:ask:{inquiry_id}"}],
                                   *NAVIGATION]
                elif command == "edit":
                    row = self.editable(db, chat, inquiry_id, ctx[2])
                    payload = db.execute("SELECT selection FROM quote_revisions WHERE quote_id=? AND revision=?",
                                         (row["quote_id"], row["quote_revision"])).fetchone()[0]
                    visit = [int(value) for value in json.loads(payload).split("|")[1:]]
                    initial = self.initial()
                    offset = (datetime.fromisoformat(row["visit_date_key"]).date() - self.now().date()).days
                    if not 0 <= offset <= HORIZON:
                        raise ValueError("Эта дата вне календаря виджета. Свяжитесь с администратором.")
                    visit[2] = offset
                    return {"widget": {**initial, "visit": visit, "edit": inquiry_id}}
                elif command == "ask":
                    self.editable(db, chat, inquiry_id, ctx[2])
                    text = f"Отменить заявку №{inquiry_id}?"
                    buttons = [[{"text": "Да, отменить", "callback_data": f"mylnya:cancel:{inquiry_id}"},
                                {"text": "Оставить заявку", "callback_data": f"mylnya:open:{inquiry_id}"}]]
                elif command == "cancel":
                    row = self.editable(db, chat, inquiry_id, ctx[2])
                    self.inquiries.transition(db, ctx, row, chat, "cancelled")
                    queue(db, *ctx[:2], "updateSheetStatus", {"inquiry_id": inquiry_id,
                          "status": CANCELLED_BY_CLIENT}, row["quote_id"])
                    text = f"Заявка №{inquiry_id} отменена."
                else:
                    raise ValueError("Действие не найдено.")
            self.inquiries.message(db, ctx, chat, text, markup={"inline_keyboard": buttons})
        return {}

    def status_card(self, row):
        status = parse_sheet_status(row["sheet_status"])
        labels = {"confirmed": "Бронь подтверждена", "completed": "Визит состоялся", "in_review": "В работе",
                  "no_answer": "Администратор не дозвонился", "declined": "Заявка отклонена",
                  "cancelled": "Заявка отменена", "no_show": "Визит не состоялся", "superseded": "Заявка заменена"}
        local = isinstance(self.crm, MemoryCRM)
        default = ("Сохранена в стенде" if local else "У администратора, ожидает подтверждения"
                   ) if row["delivery"] == "sent" else "В очереди на доставку"
        label = labels.get(row["status"], labels.get(status, default))
        return f"Заявка №{row['id']}\n{self.summary(row['snapshot'])}\n{label}"

    @staticmethod
    def release_chat(db, ctx):
        db.execute("UPDATE delivery_jobs SET released=1 WHERE epoch=? AND update_id=?", ctx[:2])

    def messages(self, chat, after=0):
        with self.repository.connect() as db:
            rows = db.execute("SELECT id,payload FROM delivery_jobs WHERE released=1 AND method='sendMessage' "
                              "AND id>? AND json_extract(payload,'$.chat_id')=? ORDER BY id LIMIT 100",
                              (after, chat)).fetchall()
        return [{"id": row["id"], **json.loads(row["payload"])} for row in rows]

    def inquiries_table(self, chat):
        with self.repository.connect() as db:
            return self.read_inquiries(db, chat)

    @staticmethod
    def read_inquiries(db, chat):
        rows = db.execute(
            "SELECT i.id,i.snapshot,i.status,i.sheet_status,j.status AS delivery FROM inquiries i "
            "JOIN quotes q ON q.id=i.quote_id JOIN inquiry_cards c ON c.inquiry_id=i.id "
            "JOIN delivery_jobs j ON j.id=c.job_id WHERE q.owner_id=? AND q.chat_id=? ORDER BY i.id DESC LIMIT 50",
            (chat, chat),
        ).fetchall()
        return [{**dict(row), "snapshot": json.loads(row["snapshot"])} for row in rows]

    def maintenance(self):
        from garmonia_demo.storage.maintenance import run_maintenance_cycle

        # A preview uses the same archive job only when it has its own configured CRM.
        sheets = self.crm if isinstance(self.crm, MylnyaSheets) else None
        return run_maintenance_cycle(self.repository, sheets, now=int(self.clock()), timezone=ZONE,
                                     backup_dir=Path(self.repository.path).parent / "backups")


def preview_send(method, payload, *, timeout):
    """Chat replies are read directly from the outbox by the browser."""
    if method != "sendMessage":
        raise ValueError("Unsupported preview transport method")
    return {"message_id": secrets.randbits(31) + 1}
