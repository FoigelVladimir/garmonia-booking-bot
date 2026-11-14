"""Process widget requests and chat confirmations using the shared inquiry outbox."""

import json
import secrets
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from garmonia_demo.application.inquiries import Inquiries, parse_contact
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.storage.repository import Repository, encode
from garmonia_demo.storage.sheets_crm import MemoryCRM

from mylnya_demo.crm import MylnyaSheets, inquiry_row
from mylnya_demo.pricing import (
    ADVANCE, HALL_IDS, HALLS, HORIZON, ITEMS, MODE_IDS, MODES, PREPARATIONS, ZONE, Visit, price,
)

CATALOG_VERSION = 1
SESSION_SECONDS = 900


class MylnyaInquiries(Inquiries):
    def sheet_row(self, inquiry_id, created_at, snapshot, username):
        return inquiry_row(inquiry_id, created_at, snapshot)


class Booking:
    def __init__(self, db_path, crm=None, clock=time.time):
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.repository = Repository(path)
        self.crm = crm if crm is not None else MemoryCRM()
        self.clock = clock
        self.inquiries = MylnyaInquiries(SimpleNamespace(timezone=ZONE), crm=self.crm)
        self.worker = Worker(self.repository, preview_send, clock, crm=self.crm, telegram_admin=False,
                             local_preview=isinstance(self.crm, MemoryCRM))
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

    def widget_query(self, chat, payload, base_day):
        now = self.now()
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
            "extras": [[item[0], quantity, cost] for item, quantity, cost in
                       zip(ITEMS, visit.quantities, amount["extras"], strict=True) if quantity],
            "preparation": [label for index, label in enumerate(PREPARATIONS)
                            if visit.preparation & (1 << index)],
        }
        ctx = self.context(now)
        with self.repository.write() as db:
            prior = self.current_prompt(db, chat, ctx[2])
            prior_data = json.loads(prior["data"]) if prior else {}
            if (prior_data.get("payload") == payload and
                    prior_data["snapshot"]["start"] == start.isoformat()):
                return {"ok": 1, "total": amount["total"]}
            db.execute("UPDATE inquiry_prompts SET expires_at=? WHERE chat_id=? AND result_id IS NULL",
                       (ctx[2], chat))
            quote = db.execute(
                "INSERT INTO quotes(owner_id,chat_id,created_at,expires_at) VALUES(?,?,?,?)",
                (chat, chat, ctx[2], max(ctx[2] + SESSION_SECONDS, int(end.timestamp()))),
            ).lastrowid
            db.execute(
                "INSERT INTO quote_revisions(quote_id,revision,schema_version,price_version,selection,"
                "breakdown,created_at,expires_at,visit_start) VALUES(?,1,?,?,?,?,?,?,?)",
                (quote, CATALOG_VERSION, CATALOG_VERSION, encode(payload), encode(amount),
                 ctx[2], ctx[2] + SESSION_SECONDS, start.isoformat()),
            )
            db.execute("UPDATE quotes SET current_revision=1 WHERE id=?", (quote,))
            self.inquiries.prompt(
                db, ctx, chat, chat, quote, "mylnya_contact",
                {"revision": 1, "snapshot": snapshot, "payload": payload},
                f"{self.summary(snapshot)}\n\nНапишите имя и номер телефона одним сообщением. "
                "Если нужно, добавьте пожелание.",
            )
            self.release_chat(db, ctx)
        return {"ok": 1, "total": amount["total"]}

    @staticmethod
    def summary(snapshot):
        start = datetime.fromisoformat(snapshot["start"])
        end = datetime.fromisoformat(snapshot["end"])
        total = f"{snapshot['total']:,}".replace(",", " ")
        advance = f"{ADVANCE:,}".replace(",", " ")
        return (f"{snapshot['hall']} — {snapshot['format']}\n"
                f"{start:%d.%m.%Y}, {start:%H:%M}–{end:%H:%M}, гостей: {snapshot['guests']}\n"
                f"Итого {total} ₽, предоплата {advance} ₽")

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

    def chat_message(self, chat, text):
        ctx = self.context(self.now())
        contact = parse_contact(text)
        if contact:
            self.refresh_statuses(chat, ctx[2])
        with self.repository.write() as db:
            prompt = self.current_prompt(db, chat, ctx[2])
            if not prompt or prompt["kind"] != "mylnya_contact":
                self.inquiries.message(db, ctx, chat,
                                       "Сначала отправьте расчёт из карточки или подтвердите контакты.")
            elif not contact:
                self.inquiries.message(db, ctx, chat, "Напишите имя и телефон, например: Иван, +79991234567.",
                                       prompt["quote_id"])
            else:
                data = json.loads(prompt["data"])
                name, phone, note = contact
                data["snapshot"].update(client_name=name, client_phone=phone, note=note)
                self.inquiries.confirm_contacts(db, ctx, prompt, data)
            self.release_chat(db, ctx)

    def callback(self, chat, action):
        ctx = self.context(self.now())
        if action.endswith(":confirm_contact"):
            self.refresh_statuses(chat, ctx[2])
        with self.repository.write() as db:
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
                self.inquiries.finalize_inquiry(db, ctx, prompt)
            self.release_chat(db, ctx)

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
            rows = db.execute(
                "SELECT i.id,i.snapshot,i.status,i.sheet_status,j.status AS delivery FROM inquiries i "
                "JOIN quotes q ON q.id=i.quote_id JOIN inquiry_cards c ON c.inquiry_id=i.id "
                "JOIN delivery_jobs j ON j.id=c.job_id WHERE q.owner_id=? ORDER BY i.id DESC LIMIT 50", (chat,),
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
