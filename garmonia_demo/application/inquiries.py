import asyncio
import json
import re
import secrets
from datetime import date, datetime, timedelta

from garmonia_demo.application.quotes import DEFAULT_SELECTION, TREATMENTS, TUBS, pricing_notes, rubles
from garmonia_demo.domain.pricing import calculate, cottage_rate, manual_estimate, visit_subtotals, visit_totals
from garmonia_demo.domain.visit import VisitDraft, cottage_min_nights
from garmonia_demo.storage.repository import encode
from garmonia_demo.storage.sheets_crm import BOOKING_LABELS, MemoryCRM, NO_ANSWER_HINT, build_sheet_row, parse_sheet_status, status_badge
from garmonia_demo.telegram.entry import new_calculation_row
from garmonia_demo.telegram.widget_adapter import queue


PHONE = re.compile(r"(?<![\w+])(?:\+|\()?[0-9](?:[ \t().-]*+(?![0-9]+:)[0-9]){9,}+(?!\w)")
CONTACT_CLAUSE = re.compile(r"[,;—()\n]+|\s+-\s+")
CONTACT_PREFIX = re.compile(
    r"^(?:меня зовут|это|контакт|позвоните|наберите|пишите|бронь на|на имя)\s*:?\s+",
    re.IGNORECASE,
)
NOTE_WORD = re.compile(
    r"^(?:будем|буду|приед|опозд|после|до$|обед|вечер|утр|завтр|сегодн|часов|"
    r"звон|писат|напиш|ждите|ватсап|whatsapp|телеграм|тг$|гост|челов|реб[её]н|"
    r"дети|детей|детск|собак|животн|веник|чан|парение|скидк|день$)", re.IGNORECASE,
)
NAME_WORD = re.compile(r"[^\W\d_]{2,}(?:-[^\W\d_]+)*")
CIS_CODES = ("374", "375", "373", "380", "381", "383", "992", "993", "994", "995", "996", "998")


def contact_phone(text):
    for match in PHONE.finditer(text):
        raw = match.group()
        digits = re.sub(r"\D", "", raw)
        if raw.startswith("+"):
            if 10 <= len(digits) <= 15 and digits[0] != "0":
                return match, "+" + digits
        elif len(digits) == 10 and digits.startswith("9"):
            return match, "+7" + digits
        elif len(digits) == 11 and digits[0] in "78":
            return match, "+7" + digits[1:]
        elif 11 <= len(digits) <= 15 and digits.startswith(CIS_CODES):
            return match, "+" + digits
    return None


def parse_contact(text, first_name=""):
    found = contact_phone(text)
    if not found:
        return None
    match, phone = found
    name, notes = [], []
    for side in (text[:match.start()], text[match.end():]):
        for clause in CONTACT_CLAUSE.split(side):
            clause = clause.strip(" \t.:")
            if not clause:
                continue
            if name:
                notes.append(clause)
                continue
            words = CONTACT_PREFIX.sub("", clause).split()
            for index, word in enumerate(words):
                if len(name) == 2 or NOTE_WORD.match(word) or not NAME_WORD.fullmatch(word):
                    notes.append(" ".join(words[index:]))
                    break
                name.append(word)
    fallback = first_name.strip()
    if not name and not any(c.isalpha() for c in fallback):
        return None
    return " ".join(name) or fallback, phone, "; ".join(notes)


EXPIRED_CONTACT = (
    "⏳ Время ожидания контактов по прошлому расчёту истекло (сессия действует 24 часа, "
    "чтобы цены и слоты оставались актуальными)."
)


MAX_ACTIVE_INQUIRIES_PER_USER = 3


ACTIVE = ("queued", "delivered", "in_review", "needs_details", "proposal_ready", "no_answer")
REQUEST_STATUS = {
    "queued": "Запрос сохранён",
    "delivered": "Карточка доставлена",
    "no_answer": NO_ANSWER_HINT,
    "in_review": "Администратор взял запрос в работу",
    "needs_details": "Администратор ждёт уточнения",
    "proposal_ready": "Администратор предложил другое время",
    "declined": "Администратор отклонил запрос",
    "cancelled": "Запрос отменён",
    "superseded": "Запрос заменён",
}
HOURS = ("10:00", "15:00", "19:00")
VISIT_STEPS = (
    "date", "date_text", "time", "time_text", "accept", "submit", "cottage_details", "special_details",
)
DATE = r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?)"
FALLBACK_CATEGORIES = {"bath": "🔥", "cottage": "🏡", "both": "🌲"}
FALLBACK_COMMENT = (
    "Напишите одним сообщением желаемую дату, время, количество гостей и ваши пожелания "
    "(например: Суббота к 18:00 на 4 часа, 6 человек, нужен чан):"
)


def parse_day(text, today, horizon):
    if text == "сегодня":
        return today
    if text == "завтра":
        return today + timedelta(days=1)
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            day = date.fromisoformat(text)
        else:
            parts = re.split(r"[./-]", text)
            day, month = map(int, parts[:2])
            year = int(parts[2]) if len(parts) == 3 else today.year
            if len(parts) == 3 and len(parts[2]) == 2:
                year += 2000
            day = date(year, month, day)
            if len(parts) == 2 and day < today:
                day = day.replace(year=year + 1)
    except (ValueError, IndexError):
        raise ValueError("Не получилось прочитать дату. Пример: 21.11.") from None
    if not today <= day <= today + timedelta(days=horizon):
        raise ValueError(f"Выберите дату в пределах {horizon} дней.")
    return day


LOCAL_TIME_PATTERN = r"(?:[0-9]{1,2}(?:\s*[:.]\s*|[ \t]+)[0-9]{2}|[0-9]{1,4})"
LOCAL_TIME_HINT = "Введите время по местному времени комплекса, например 17:00, 17.00, 17 00, 1700 или 17."
FOREIGN_PHONE_HINT = "Иностранные номера вводите с + и кодом страны, например +375291234567."


def parse_local_time(text):
    text = text.strip()
    if re.fullmatch(LOCAL_TIME_PATTERN, text):
        if text.isdecimal():
            hour, minute = (int(text), 0) if len(text) <= 2 else (int(text[:-2]), int(text[-2:]))
        else:
            hour, minute = map(int, re.split(r"[\s:.]+", text))
        if hour < 24 and minute < 60:
            return f"{hour:02d}:{minute:02d}"
    raise ValueError(LOCAL_TIME_HINT)


def estimate_date(quotes, text, selection, now, *, product="bath", details="", hours=3):
    match = re.fullmatch(rf"({DATE}|сегодня|завтра)\s+({LOCAL_TIME_PATTERN})(?:\s+(.{{1,250}}))?",
                         text.strip(), re.IGNORECASE)
    if not match:
        raise ValueError("Укажите дату и время, например 21.11 15:00 или 21.11 15.00.")
    today = datetime.fromtimestamp(now, quotes.timezone)
    horizon = quotes.catalog["proposed_design_defaults"]["date_horizon_days"]
    day = parse_day(match[1].lower(), today.date(), horizon)
    start = datetime.fromisoformat(f"{day}T{parse_local_time(match[2])}").replace(tzinfo=quotes.timezone)
    if start.utcoffset() != start.replace(fold=1).utcoffset():
        raise ValueError("В этот час меняется местное время. Выберите другое время.")
    if start.timestamp() <= now:
        raise ValueError("Это время уже прошло. Выберите другое.")
    note = "\n".join(filter(None, (details, match[3])))
    if product == "cottage":
        return {"start": start.isoformat(), "note": note, "selection": list(selection),
                "price": manual_estimate([None] * 4, ["cottage"]), "catalog": list(quotes.version)}
    selected = list(selection)
    morning, afternoon, end = (value * 30 for value in quotes.terms["boundaries"])
    minute = start.hour * 60 + start.minute
    if start.weekday() >= 5:
        selected[0] = 2
    else:
        if not morning <= minute < end:
            raise ValueError("Выберите желаемое время с 10:00 до 23:00 в будний день.")
        selected[0] = int(minute >= afternoon)
    price = calculate(quotes.terms, selected, hours=hours)
    if note:
        price = manual_estimate([None, *price["lines"][1:]], ["special_conditions", *price["reasons"]])
    return {"start": start.isoformat(), "note": note, "selection": selected, "price": price,
            "catalog": list(quotes.version)}


def amount(price):
    return rubles(price["tot"]) if price["tot"] is not None else "стоимость уточнит администратор"


def date_label(snapshot):
    start = datetime.fromisoformat(snapshot["start"])
    pattern = "%d.%m.%Y в %H:%M"
    return start.strftime(pattern)


def visit_date_key(snapshot):
    """Venue-local bath date for bath/combo, arrival date for cottage only."""
    if business_day := snapshot.get("business_day"):
        return business_day
    if visit := snapshot.get("simple_visit"):
        return visit["cottage_day" if visit["mode"] == 1 else "bath_day"]
    if snapshot.get("mode") == 1 or snapshot.get("product") == "cottage" or "cottage" in snapshot["price"]["reasons"]:
        if cottage := snapshot.get("cottage"):
            return cottage["day"]
    return datetime.fromisoformat(snapshot["start"]).date().isoformat()


def sheet_is_final(status):
    return parse_sheet_status(status) in ("confirmed", "completed", "declined", "cancelled", "no_show", "superseded", "expired")


def package_label(selection):
    _, guests, tub, treatment, recipients = selection
    options = ["Баня на 3 часа", f"{guests} взрослых"]
    options.append(f"чан «{TUBS[tub]}»" if tub else "без чана")
    options.append(f"{TREATMENTS[treatment]} × {recipients}" if treatment else "без процедуры")
    return " · ".join(options)


def request_status(row):
    if row["status"] == "queued" and row["delivery"] in ("failed", "delivery_uncertain"):
        return "Запрос сохранён. Доставка пока не подтверждена"
    return REQUEST_STATUS[row["status"]]


def my_requests_markup(count, *, reentry=False):
    rows = [[{"text": f"📋 Мои заявки ({count})", "callback_data": "my_requests"}]]
    if reentry:
        rows.append(new_calculation_row())
    return {"inline_keyboard": rows}


class Inquiries:
    def __init__(self, quotes, admin_chat=None, admin_ids=(), bot_id=0, *, legacy_telegram=False, crm=None,
                 booking_pilot=None):
        self.quotes = quotes
        self.booking_pilot = booking_pilot
        self.legacy_telegram = legacy_telegram
        self.crm = crm if crm is not None else MemoryCRM()
        self.admin_chat = admin_chat if legacy_telegram else None
        self.admin_ids = admin_ids
        self.bot_id = bot_id

    def message(self, db, ctx, chat, text, quote_id=None, markup=None):
        payload = {"chat_id": chat, "text": text}
        if markup:
            payload["reply_markup"] = markup
        return queue(db, ctx[0], ctx[1], "sendMessage", payload, quote_id)

    def prompt(self, db, ctx, chat, actor, quote_id, kind, data, text, label=None, choices=None):
        if kind in VISIT_STEPS:
            db.execute(
                "UPDATE inquiry_prompts SET expires_at=? WHERE quote_id=? AND chat_id=? AND actor_id=? "
                "AND result_id IS NULL AND expires_at>? AND kind IN "
                "('date','date_text','time','time_text','accept','submit','cottage_details','special_details')",
                (ctx[2], quote_id, chat, actor, ctx[2]),
            )
        token = secrets.token_urlsafe(12)
        markup = {"force_reply": True}
        if label:
            markup = {"inline_keyboard": [[{"text": label, "callback_data": f"i:{token}"}]]}
        if choices:
            markup = {"inline_keyboard": [[{"text": title, "callback_data":
                                            f"i:{token}:{key}" if key else f"i:{token}"}
                                           for title, key in row] for row in choices]}
        job = self.message(db, ctx, chat, text, quote_id, markup)
        db.execute(
            "INSERT INTO inquiry_prompts(token,job_id,quote_id,actor_id,chat_id,kind,data,expires_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (token, job, quote_id, actor, chat, kind, encode(data), ctx[2] + 900),
        )

    def begin(self, db, ctx, chat, message_id, token, *, special=False):
        row = db.execute(
            "SELECT s.quote_id,s.observed_revision FROM sessions s JOIN quotes q ON q.id=s.quote_id "
            "WHERE s.token=? AND s.chat_id=? AND s.message_id=? AND q.owner_id=? "
            "AND q.expires_at>? AND s.observed_revision=q.current_revision",
            (token, chat, message_id, chat, ctx[2]),
        ).fetchone()
        if row is None:
            return "Откройте актуальный расчёт через /start."
        data = {"revision": row["observed_revision"]}
        if special:
            self.prompt(db, ctx, chat, chat, row["quote_id"], "special_details", data,
                        "Что нужно уточнить? Например, другое время, особый состав гостей "
                        "или условия посещения. Ответьте на это сообщение.")
        else:
            self.date_choices(db, ctx, chat, row["quote_id"], data)
        return ""

    def cottage(self, db, ctx, chat, message_id, token):
        existing = db.execute(
            "SELECT s.token FROM sessions s JOIN quotes q ON q.id=s.quote_id "
            "WHERE s.token=? AND s.chat_id=? AND s.message_id=? AND q.owner_id=? AND q.expires_at>?",
            (token, chat, message_id, chat, ctx[2]),
        ).fetchone()
        if existing is None:
            return "Откройте /start, чтобы выбрать коттедж."
        replay = db.execute(
            "SELECT result FROM operations WHERE token=? AND action='cottage'", (token,),
        ).fetchone()
        if replay:
            return "Карточка коттеджа уже в чате. Для нового запроса открой /start."
        quote_id, revision = self.quotes.open_cottage(db, chat, ctx[2])
        self.prompt(db, ctx, chat, chat, quote_id, "cottage_details", {"revision": revision},
                    "Коттедж в «Гармонии»\n"
                    "Стоимость, условия проживания и доступность уточнит администратор.\n\n"
                    "Сколько гостей и на сколько ночей планируете приехать? "
                    "Ответьте на это сообщение и добавьте пожелания, если они есть.")
        db.execute("INSERT INTO operations VALUES(?,?,?)", (token, "cottage", encode(quote_id)))
        return ""

    def date_choices(self, db, ctx, chat, quote_id, data):
        local = datetime.fromtimestamp(ctx[2], self.quotes.timezone)
        choices = [[("Завтра", "tomorrow")], [("Другая дата", "other")]]
        if local.hour < 19:
            choices[0].insert(0, ("Сегодня", "today"))
        self.prompt(db, ctx, chat, chat, quote_id, "date",
                    {**data, "today": local.date().isoformat()},
                    "На какую дату планируете визит?", choices=choices)

    def time_choices(self, db, ctx, row, day):
        data = json.loads(row["data"])
        now = datetime.fromtimestamp(ctx[2], self.quotes.timezone)
        product = db.execute("SELECT product FROM quotes WHERE id=?", (row["quote_id"],)).fetchone()["product"]
        cottage = self.quotes.catalog["cottage"]
        hours = ((cottage["check_in_from"],) if product == "cottage"
                 else self.quotes.catalog["visit"]["weekday_boundaries"][:2] if day.weekday() < 5
                 else ())
        choices = [(hour, str(index)) for index, hour in enumerate(hours)
                   if datetime.fromisoformat(f"{day.isoformat()}T{hour}").replace(
                       tzinfo=self.quotes.timezone) > now]
        rows = [choices] if choices else []
        rows.append([("Другое время", "other")])
        rows.append([("Изменить дату", "back")])
        self.prompt(db, ctx, row["chat_id"], row["actor_id"], row["quote_id"], "time",
                    {**data, "day": day.isoformat(), "hours": hours},
                    (f"{day:%d.%m.%Y}. Заезд с {cottage['check_in_from']}, выезд до {cottage['check_out_by']}. "
                     "Выберите желаемое время заезда по местному времени комплекса."
                     if product == "cottage" else
                     f"{day:%d.%m.%Y}. Выберите желаемое время по местному времени комплекса."), choices=rows)

    def date_or_time_choice(self, db, ctx, row, choice):
        data = json.loads(row["data"])
        if row["kind"] == "date":
            if choice == "other":
                self.prompt(db, ctx, row["chat_id"], row["actor_id"], row["quote_id"], "date_text",
                            data, "Ответьте датой визита, например 21.11.")
            elif choice in ("today", "tomorrow"):
                day = date.fromisoformat(data["today"]) + timedelta(days=int(choice == "tomorrow"))
                today = datetime.fromtimestamp(ctx[2], self.quotes.timezone).date()
                if day < today:
                    return "Эта дата уже прошла. Выберите другую."
                self.time_choices(db, ctx, row, day)
            else:
                return "Выберите дату."
            return ""
        if row["kind"] == "time":
            if choice == "back":
                self.date_choices(db, ctx, row["chat_id"], row["quote_id"], data)
            elif choice == "other":
                self.prompt(db, ctx, row["chat_id"], row["actor_id"], row["quote_id"], "time_text",
                            data, "Ответьте желаемым временем комплекса, например 14:30. "
                            "После времени можно добавить пожелание.")
            else:
                hours = data.get("hours", HOURS)
                if choice in {str(index) for index in range(len(hours))}:
                    return self.apply_date(db, ctx, row, f"{data['day']} {hours[int(choice)]}")
            return ""
        return "Действие устарело."

    def bound(self, db, ctx, chat, actor, message_id, token=None):
        return db.execute(
            "SELECT p.* FROM inquiry_prompts p JOIN delivery_jobs j ON j.id=p.job_id "
            "JOIN quotes q ON q.id=p.quote_id WHERE p.chat_id=? AND p.actor_id=? "
            "AND j.remote_message_id=? AND p.expires_at>? AND q.expires_at>? "
            "AND (? IS NULL OR p.token=?)",
            (chat, actor, message_id, ctx[2], ctx[2], token, token),
        ).fetchone()

    def prompt_contact_details(self, db, ctx, prompt, snapshot):
        chat = prompt["chat_id"]
        quote_id = prompt["quote_id"]
        data = json.loads(prompt["data"])
        data["snapshot"] = snapshot
        prompt_text = (
            "📞 Укажите одним сообщением ваше Имя и номер телефона "
            f"(например: Иван +79991234567). {FOREIGN_PHONE_HINT}"
        )
        job_id = queue(db, ctx[0], ctx[1], "sendMessage", {
            "chat_id": chat,
            "text": prompt_text,
            **({'reply_markup': self.simple_navigation(db, chat)} if snapshot.get('simple_visit') else {}),
        }, quote_id)
        db.execute(
            "UPDATE inquiry_prompts SET kind='contact_details', job_id=?, data=? WHERE token=?",
            (job_id, encode(data), prompt["token"]),
        )

    def simple_navigation(self, db, chat):
        from garmonia_demo.application.simple_booking import SimpleBooking
        dialog = SimpleBooking(self)
        row = dialog.current(db, chat)
        return {'inline_keyboard': [[dialog.button(row, 'Назад', 'back'), dialog.button(row, 'Правила отдыха', 'rules')]]} if row else None

    @staticmethod
    def abort_contact_input(db, chat, now):
        db.execute(
            "UPDATE inquiry_prompts SET expires_at=? WHERE actor_id=? AND chat_id=? "
            "AND kind IN ('client_comment', 'contact_details', 'contact_confirm') "
            "AND result_id IS NULL AND expires_at>?",
            (now, chat, chat, now),
        )

    def fallback(self, db, ctx, chat, action):
        from garmonia_demo.application.simple_booking import SimpleBooking
        if action != ["start"]:
            return "Кнопка устарела. Откройте /simple."
        return SimpleBooking(self).start(db, ctx, chat)

    def expired_contact(self, db, ctx, message):
        chat = message.get("chat", {})
        actor = message.get("from", {}).get("id")
        if chat.get("type") != "private" or actor is None or chat.get("id") != actor:
            return None
        if not message.get("contact") and not contact_phone(message.get("text") or ""):
            return None
        reply = (message.get("reply_to_message") or {}).get("message_id")
        prompt = db.execute(
            "SELECT p.kind, p.quote_id, r.visit_draft FROM inquiry_prompts p "
            "JOIN quotes q ON q.id=p.quote_id JOIN delivery_jobs j ON j.id=p.job_id "
            "LEFT JOIN quote_revisions r ON r.quote_id=q.id AND r.revision=json_extract(p.data,'$.revision') "
            "WHERE p.chat_id=? AND p.actor_id=? AND q.owner_id=? "
            "AND p.kind IN ('client_comment','contact_details','contact_confirm','contact_expired') "
            "AND p.result_id IS NULL AND (? IS NULL OR j.remote_message_id=?) "
            "AND (p.expires_at<=? OR q.expires_at<=?) ORDER BY p.rowid DESC LIMIT 1",
            (actor, actor, actor, reply, reply, ctx[2], ctx[2]),
        ).fetchone()
        if not prompt or prompt["kind"] == "contact_expired":
            return None
        db.execute(
            "UPDATE inquiry_prompts SET kind='contact_expired' WHERE actor_id=? AND chat_id=? "
            "AND quote_id=? AND result_id IS NULL AND kind IN ('client_comment','contact_details','contact_confirm') "
            "AND (expires_at<=? OR EXISTS (SELECT 1 FROM quotes q WHERE q.id=inquiry_prompts.quote_id AND q.expires_at<=?))",
            (actor, actor, prompt["quote_id"], ctx[2], ctx[2]),
        )
        return json.loads(prompt["visit_draft"])["d"] if prompt["visit_draft"] else []

    def reply(self, db, ctx, message):
        from garmonia_demo.application.simple_booking import SimpleBooking
        if SimpleBooking(self).reply(db, ctx, message):
            return True
        chat = message.get("chat", {}).get("id")
        actor = message.get("from", {}).get("id")
        text = message.get("text", "")
        reply = message.get("reply_to_message", {}).get("message_id")
        if self.legacy_telegram and chat == self.admin_chat and actor in self.admin_ids and text == "/delivery":
            self.recovery_list(db, ctx, actor)
            return True
        if self.legacy_telegram and chat == self.admin_chat and actor in self.admin_ids and text == "/queue":
            self.admin_queue(db, ctx, actor)
            return True
        profile_name = message.get("from", {}).get("first_name", "")
        shared = message.get("contact") or {}
        if not text and shared.get("user_id") == actor and shared.get("phone_number"):
            profile_name = shared.get("first_name") or profile_name
            text = "+" + shared["phone_number"].lstrip("+")
        if not text:
            return False
        row = self.bound(db, ctx, chat, actor, reply) if reply else None
        if not row and chat == actor and message.get("chat", {}).get("type") == "private":
            row = db.execute(
                "SELECT p.* FROM inquiry_prompts p JOIN quotes q ON q.id=p.quote_id "
                "WHERE p.chat_id=? AND p.actor_id=? AND p.kind IN ('client_comment', 'contact_details', 'contact_confirm') "
                "AND p.result_id IS NULL AND p.expires_at>? AND q.expires_at>? "
                "ORDER BY p.rowid DESC LIMIT 1",
                (chat, actor, ctx[2], ctx[2]),
            ).fetchone()
        if not row:
            return False
        if row["kind"] == "client_comment" and chat == actor:
            data = json.loads(row["data"])
            snapshot = data["snapshot"]
            if snapshot.get("is_fallback"):
                if not text.strip():
                    self.message(db, ctx, chat, FALLBACK_COMMENT, row["quote_id"])
                    return True
                snapshot["note"] = text.strip()
                self.prompt_contact_details(db, ctx, row, snapshot)
                return True
            contact = parse_contact(text, profile_name)
            if not contact:
                snapshot["note"] = text.strip()[:250]
                self.prompt_contact_details(db, ctx, row, snapshot)
                return True
            db.execute("UPDATE inquiry_prompts SET kind='contact_details', data=? WHERE token=?",
                       (encode(data), row["token"]))
            row = dict(row)
            row["kind"] = "contact_details"
            row["data"] = encode(data)
        if row["kind"] in ("contact_details", "contact_confirm") and chat == actor:
            data = json.loads(row["data"])
            snapshot = data["snapshot"]
            quote_id = row["quote_id"]
            contact = parse_contact(text, profile_name)
            if not contact:
                hint = ("Пожалуйста, укажите имя и корректный номер телефона одним сообщением, "
                        f"например Анна +79991234567. {FOREIGN_PHONE_HINT}")
                self.message(db, ctx, chat, hint, quote_id, self.simple_navigation(db, chat))
                return True
            name, clean_phone, note = contact

            if snapshot.get('simple_visit') and len(name) > 100:
                self.message(db, ctx, chat, 'Имя слишком длинное. Укажите имя до 100 символов и телефон.', quote_id,
                             self.simple_navigation(db, chat))
                return True

            data["snapshot"]["client_name"] = name
            data["snapshot"]["client_phone"] = clean_phone
            if note:
                existing = snapshot.get("note") or ""
                if note not in existing.split("; "):
                    snapshot["note"] = "; ".join(filter(None, (existing, note)))[:250]
            if username := message.get("from", {}).get("username"):
                data["username"] = username

            self.confirm_contacts(db, ctx, row, data)
            return True
        if row["kind"].startswith("admin_") and self.legacy_telegram:
            self.admin_reply(db, ctx, row, text)
            return True
        if self.legacy_telegram and row["kind"] == "customer_details" and chat == actor:
            data = json.loads(row["data"])
            inquiry = self.lookup(db, data["id"], ctx[2])
            if inquiry and inquiry["owner_id"] == actor and inquiry["version"] == data["version"]:
                version = self.transition(db, ctx, inquiry, actor, "in_review", {"reply": text[:250]})
                self.admin_actions(db, ctx, inquiry, version,
                                   f"Ответ по запросу №{inquiry['id']}: {text[:250]}")
            return True
        if (row["kind"] in ("cottage_details", "special_details") and chat == actor
                and message["chat"]["type"] == "private"):
            details = text.strip()
            if not 1 <= len(details) <= 250:
                self.message(db, ctx, chat, "Ответьте на исходный вопрос, до 250 символов.", row["quote_id"])
            else:
                data = json.loads(row["data"])
                self.date_choices(db, ctx, chat, row["quote_id"], {**data, "details": details})
            return True
        if (row["kind"] not in ("date", "date_text", "time_text") or chat != actor
                or message["chat"]["type"] != "private"):
            return False
        data = json.loads(row["data"])
        if row["kind"] == "time_text":
            feedback = self.apply_date(db, ctx, row, f"{data['day']} {text.strip()}")
            if feedback:
                self.message(db, ctx, chat, feedback, row["quote_id"])
            return True
        if re.fullmatch(rf"{DATE}|сегодня|завтра", text.strip(), re.IGNORECASE):
            today = datetime.fromtimestamp(ctx[2], self.quotes.timezone).date()
            horizon = self.quotes.catalog["proposed_design_defaults"]["date_horizon_days"]
            try:
                day = parse_day(text.strip().lower(), today, horizon)
            except ValueError as error:
                self.message(db, ctx, chat, str(error) + " Ответьте на исходный вопрос.", row["quote_id"])
            else:
                self.time_choices(db, ctx, row, day)
            return True
        feedback = self.apply_date(db, ctx, row, text)
        if feedback:
            self.message(db, ctx, chat, feedback, row["quote_id"])
        return True

    def confirm_contacts(self, db, ctx, prompt, data, *, reuse_pending_job=False):
        chat = prompt["chat_id"]
        active = self.active_rows(db, chat, ctx[2])
        previous, eviction = self.replacement_candidate(db, chat, ctx[2], data["snapshot"])
        # This preview does not change any submitted request.
        data["replace_id"] = previous["id"] if previous else None
        snapshot = data["snapshot"]
        text = ("Проверьте, пожалуйста, всё ли верно указано:\n"
                f"Имя: {snapshot['client_name']}\nТелефон: {snapshot['client_phone']}\n\n"
                "Вы уверены, что правильно ввели данные?")
        if snapshot.get('simple_visit'):
            from garmonia_demo.application.simple_booking import summary
            text = summary(snapshot['simple_visit']) + f"\nИмя: {snapshot['client_name']}\nТелефон: {snapshot['client_phone']}"
        text = self.contact_confirmation_text(snapshot, text)
        if snapshot.get("note"):
            text += f"\nПожелание: {snapshot['note']}"
        if previous:
            text += "\n\n" + self.replacement_notice(previous, eviction).replace("был заменён", "будет заменён")
        token = secrets.token_urlsafe(12)
        buttons = [
            [{"text": "✅ Да, отправить заявку", "callback_data": f"i:{token}:confirm_contact"}],
            [{"text": "✏️ Изменить имя/телефон", "callback_data": f"i:{token}:edit_contact"}],
        ]
        if snapshot.get('simple_visit'):
            from garmonia_demo.application.simple_booking import SimpleBooking
            dialog = SimpleBooking(self)
            row = dialog.current(db, chat)
            if row:
                if json.loads(row['data']).get('quote_id') == prompt['quote_id']:
                    row = dialog.load(row)
                    row['values'].update({key: snapshot[key] for key in ('client_name', 'client_phone', 'note')})
                    row['values'].pop('contact_editing', None)
                    dialog.save(db, row)
                buttons += [[dialog.button(row, 'Изменить визит', 'edit')],
                            [dialog.button(row, 'Назад', 'back'), dialog.button(row, 'Отменить', 'cancel')],
                            [dialog.button(row, 'Правила отдыха', 'rules')]]
        if active:
            buttons.extend(my_requests_markup(len(active))["inline_keyboard"])
        if reuse_pending_job:
            job_id = prompt['job_id']
            db.execute("UPDATE delivery_jobs SET payload=? WHERE id=? AND status='ready' AND released=0",
                       (encode({'chat_id': chat, 'text': text, 'reply_markup': {'inline_keyboard': buttons}}), job_id))
        else:
            job_id = self.message(db, ctx, chat, text, prompt["quote_id"], {"inline_keyboard": buttons})
        db.execute("UPDATE inquiry_prompts SET token=?,kind='contact_confirm',job_id=?,data=? WHERE token=?",
                   (token, job_id, encode(data), prompt["token"]))

    def contact_confirmation_text(self, snapshot, text):
        return text

    def finalize_inquiry(self, db, ctx, prompt, *, username=None):
        """Finalize within Repository.write(): selection, replacement and outbox commit together."""
        if not db.in_transaction:
            raise RuntimeError("Inquiry submission requires a write transaction")
        fresh = db.execute(
            "SELECT data FROM inquiry_prompts WHERE token=? AND kind='contact_confirm' "
            "AND result_id IS NULL AND expires_at>?", (prompt["token"], ctx[2]),
        ).fetchone()
        if not fresh:
            return True
        data = json.loads(fresh["data"])
        revision = data["revision"]
        snapshot = data["snapshot"]
        quote_id = prompt["quote_id"]
        prior = data.get("prior")
        chat = prompt["chat_id"]
        actor = prompt["actor_id"]
        name = snapshot["client_name"]
        clean_phone = snapshot["client_phone"]
        username = username or data.get("username")

        if visit := snapshot.get('simple_visit'):
            now = datetime.fromtimestamp(ctx[2], self.quotes.timezone)
            horizon = self.quotes.catalog['proposed_design_defaults']['date_horizon_days']
            invalid_day = any(not now.date() <= date.fromisoformat(visit[key]) <= now.date() + timedelta(days=horizon)
                              for key in ('bath_day', 'cottage_day') if key in visit and (key != 'bath_day' or visit['mode'] != 1) and (key != 'cottage_day' or visit['mode']))
            invalid_time = visit['mode'] != 1 and datetime.fromisoformat(visit['bath_day'] + 'T' + visit['time']).replace(tzinfo=now.tzinfo) <= now
            invalid_nights = visit['mode'] != 0 and visit['nights'] < cottage_min_nights(date.fromisoformat(visit['cottage_day']))
            if invalid_day or invalid_time or invalid_nights:
                from garmonia_demo.application.simple_booking import SimpleBooking
                dialog = SimpleBooking(self)
                row = dialog.current(db, chat)
                if row:
                    self.abort_contact_input(db, chat, ctx[2])
                    dialog.contact(db, ctx, dialog.load(row))
                return True

        kind = "manual" if snapshot["price"]["tot"] is None else "priced"
        product = {0: "bath", 1: "cottage", 2: "combo"}.get(
            snapshot.get("mode"), "cottage" if "cottage" in snapshot["price"]["reasons"] else "bath",
        )
        snapshot["product"] = product

        replaces = None
        previous, eviction = self.replacement_candidate(db, chat, ctx[2], snapshot)
        current_id = previous["id"] if previous else None
        expected_id = data.get("replace_id", prior[0] if prior and prior[2] else None)
        if current_id != expected_id and previous:
            self.confirm_contacts(db, ctx, prompt, data)
            return True
        if previous:
            replaces = current_id
            snapshot["update_notice"] = self.replacement_notice(previous, eviction)
            self.transition(db, ctx, previous, actor, "superseded")

        attempt = db.execute(
            "SELECT coalesce(max(attempt_no),0)+1 FROM inquiries WHERE quote_id=? "
            "AND quote_revision=? AND kind=?", (quote_id, revision, kind),
        ).fetchone()[0]
        inquiry_id = db.execute(
            "INSERT INTO inquiries(quote_id,quote_revision,kind,attempt_no,status,snapshot)"
            " VALUES(?,?,?,?,'queued',?)",
            (quote_id, revision, kind, attempt, encode(snapshot)),
        ).lastrowid
        self.record_submission(db, ctx, inquiry_id, snapshot, previous)
        db.execute("INSERT INTO inquiry_events VALUES(?,1,'submitted',?,?,?)",
                   (inquiry_id, chat, ctx[2], "{}"))
        db.execute("UPDATE inquiry_prompts SET result_id=? WHERE token=?", (inquiry_id, prompt["token"]))
        if snapshot.get('simple_visit'):
            db.execute("UPDATE simple_bookings SET status='submitted',version=version+1 WHERE chat_id=?", (chat,))

        if self.legacy_telegram:
            summary = self.visit_summary(snapshot)
            comment_line = f"\nКомментарий: {snapshot['note']}" if snapshot.get("note") else ""
            notice = "\n\nРасчёт является предварительным. После отправки заявка будет дополнительно уточняться у менеджера."
            card_text = (
                f"Запрос №{inquiry_id}\n"
                f"Клиент: {name} ({clean_phone})\n"
                f"{summary}"
                f"{comment_line}"
                f"{notice}"
            )
            action_key = secrets.token_hex(8)
            actions = self.claim_markup(inquiry_id, 1, action_key)
            job = self.message(db, ctx, self.admin_chat, card_text, quote_id, {"inline_keyboard": actions})
            db.execute("INSERT INTO inquiry_cards(inquiry_id,job_id,action_key) VALUES(?,?,?)",
                       (inquiry_id, job, action_key))

            client_text = (
                f"✅ Заявка №{inquiry_id} принята! Администратор уже получил ваш расчёт "
                f"и свяжется с вами по номеру {clean_phone}."
            )
            if snapshot.get("update_notice"):
                client_text += "\n" + snapshot["update_notice"]
            self.message(db, ctx, chat, client_text, quote_id)

        else:
            row_data = self.sheet_row(inquiry_id, ctx[2], snapshot, username)
            if snapshot.get("update_notice"):
                row_data[18] += "\n" + snapshot["update_notice"]
            if self.booking_pilot:
                self.booking_pilot.record(db, {"id": inquiry_id, "owner_id": chat, "status": "queued",
                                               "sheet_status": None}, snapshot, ctx[2], row_data)
            job = queue(db, ctx[0], ctx[1], "appendSheetRow",
                        {"row": row_data, "replaces": replaces}, quote_id)
            db.execute("INSERT INTO inquiry_cards(inquiry_id,job_id) VALUES(?,?)", (inquiry_id, job))
            self.message(db, ctx, chat, self.submission_text(inquiry_id)
                         + ("\n" + snapshot["update_notice"] if snapshot.get("update_notice") else ""),
                         quote_id, my_requests_markup(self.active_count(db, chat, ctx[2]), reentry=True))

        adapter = getattr(self, "widget_adapter", None)
        if adapter:
            widget_session = db.execute(
                "SELECT s.token, s.message_id, s.selection, w.state_revision "
                "FROM sessions s JOIN widget_sessions w USING(token) "
                "WHERE s.quote_id=? AND s.chat_id=? ORDER BY s.rowid DESC LIMIT 1",
                (quote_id, chat),
            ).fetchone()
            if widget_session and widget_session["message_id"]:
                w_token = widget_session["token"]
                w_num = widget_session["state_revision"] + 1
                w_sel = json.loads(widget_session["selection"])
                adapter.advance(db, w_token, revision, w_sel, w_num)
                state = adapter.state(db, quote_id, revision, w_sel, w_num, ctx[2])
                state["sent"] = inquiry_id
                queue(db, ctx[0], ctx[1], "editMessageWidgetData", {
                    "chat_id": chat, "message_id": widget_session["message_id"],
                    "chat_data": adapter.chat_data(state),
                }, quote_id)
        return True

    def submission_text(self, inquiry_id):
        return f"Заявка №{inquiry_id} сохранена. Передаём её администратору."

    def sheet_row(self, inquiry_id, created_at, snapshot, username):
        return build_sheet_row(inquiry_id, created_at, snapshot, username,
                               bath_advance=self.quotes.terms["advance"])

    def apply_date(self, db, ctx, row, text):
        chat = row["chat_id"]
        data = json.loads(row["data"])
        revision = data["revision"]
        source = self.source(db, row["quote_id"], revision)
        if source is None:
            return "Расчёт изменился. Откройте /start."
        try:
            snapshot = estimate_date(self.quotes, text, json.loads(source["selection"]), ctx[2],
                                     product=source["product"], details=data.get("details", ""))
        except ValueError as error:
            self.message(db, ctx, chat, str(error) + " Ответьте на исходный вопрос.", row["quote_id"])
            return ""
        self.prepare(db, ctx, row["quote_id"], chat, source, snapshot)
        return ""

    @staticmethod
    def source(db, quote_id, revision):
        return db.execute(
            "SELECT r.*,q.product FROM quote_revisions r JOIN quotes q ON q.id=r.quote_id "
            "WHERE r.quote_id=? AND r.revision=? AND q.current_revision=r.revision",
            (quote_id, revision),
        ).fetchone()

    def prepare(self, db, ctx, quote_id, chat, source, snapshot):
        revision = source["revision"]
        price = json.loads(source["breakdown"])
        data = {"revision": revision, "snapshot": snapshot}
        if (snapshot["price"] != price or snapshot["selection"] != json.loads(source["selection"])
                or snapshot["catalog"] != [source["schema_version"], source["price_version"]]):
            self.prompt(db, ctx, chat, chat, quote_id, "accept", data,
                        f"{date_label(snapshot)}. Условия расчёта изменились. "
                        f"Было {amount(price)}, теперь {amount(snapshot['price'])}. "
                        "Примите новый расчёт, чтобы перейти к подтверждению отправки.",
                        choices=self.confirmation_choices("Принять новый расчёт"))
            return
        if source["expires_at"] <= ctx[2]:
            data["revision"] = self.quotes.save(
                db, quote_id, revision, snapshot["selection"], ctx[2], snapshot["price"],
                visit_start=source["visit_start"],
            )
        previous, eviction = self.replacement_candidate(db, chat, ctx[2], snapshot)
        label = "Отправить администратору"
        suffix = ""
        if previous:
            data["previous"] = [previous["id"], previous["version"], previous["status"] in ACTIVE]
            if previous["status"] in ACTIVE:
                label = "Заменить активный запрос"
                suffix = "\n" + self.replacement_notice(previous, eviction)
            else:
                label = "Отправить новый запрос"
        if source["product"] == "cottage":
            text = (f"Коттедж · {date_label(snapshot)}\nПожелание: {snapshot['note']}\n"
                    "Отправить заявку администратору?" + suffix)
        else:
            note = f"\nПожелание: {snapshot['note']}" if snapshot["note"] else ""
            conditions = "".join(f"\n{line}" for line in pricing_notes(snapshot["price"], snapshot["selection"]))
            text = (f"{date_label(snapshot)}\n{package_label(snapshot['selection'])}\n"
                    f"{amount(snapshot['price'])}{conditions}{note}\n\n"
                    "Отправить заявку с выбранными услугами и желаемым временем?" + suffix)
        self.prompt(db, ctx, chat, chat, quote_id, "submit", data, text,
                    choices=self.confirmation_choices(label))

    @staticmethod
    def confirmation_choices(label):
        return [[(label, "")], [("Изменить дату или время", "edit")]]

    def edit_visit(self, db, ctx, prompt):
        if prompt["result_id"]:
            return "Запрос уже отправлен. Откройте «Мои запросы»."
        data = json.loads(prompt["data"])
        quote_id, chat = prompt["quote_id"], prompt["chat_id"]
        if self.source(db, quote_id, data["revision"]) is None:
            return "Расчёт изменился. Откройте актуальный расчёт через /start."
        self.date_choices(db, ctx, chat, quote_id,
                          {"revision": data["revision"], "details": data["snapshot"]["note"]})
        return ""

    def widget_visit(self, db, ctx, chat, quote_id, revision, fields, review=None, *, draft=None, save_only=False):
        now = ctx[2]
        today = datetime.fromtimestamp(now, self.quotes.timezone).date()
        horizon = self.quotes.catalog["proposed_design_defaults"]["date_horizon_days"]
        if len(fields) == 12:
            (bath_day, slot, guests, tub, treatment, recipients, cottage_day, party, nights,
             flags, bath_discount, cottage_discount) = fields
            hours = 3
        else:
            (bath_day, slot, guests, tub, treatment, recipients, cottage_day, party, nights,
             flags, bath_discount, cottage_discount, hours) = fields
        if bath_discount is None:
            bath_discount = 2 if bath_day and cottage_day else 0
        if draft is None and (bath_day or cottage_day):
            mode = (2 if bath_day else 1) if cottage_day else 0
            visit = VisitDraft.sanitize(
                (mode, bath_day, slot, guests, tub, treatment, recipients, cottage_day, party, nights,
                 flags, bath_discount, cottage_discount, hours), VisitDraft.day_number(today), horizon,
            )
            (bath_day, slot, guests, tub, treatment, recipients, cottage_day, party, nights,
             flags, bath_discount, cottage_discount, hours) = visit.booking_fields()
        if (bath_discount and not bath_day) or (bath_discount == 2 and not cottage_day):
            raise ValueError("Выбранная скидка требует соответствующих услуг.")
        if cottage_discount and (not cottage_day or nights < 3):
            raise ValueError("Скидка на коттедж доступна от трёх суток.")
        selection = [0, guests, tub, treatment, recipients]
        cottage = None

        def requested_day(number):
            day = date(1970, 1, 1) + timedelta(days=number)
            return parse_day(day.isoformat(), today, horizon)

        if cottage_day:
            day = requested_day(cottage_day)
            if not 1 <= party <= 99 or not 1 <= nights <= 30:
                raise ValueError("Проверьте число гостей и ночей.")
            if nights < cottage_min_nights(day):
                raise ValueError("Летом коттедж сдаётся от двух ночей.")
            terms = self.quotes.catalog["cottage"]
            cottage = {"day": day.isoformat(), "guests": party, "nights": nights,
                       "flags": flags, "check_in": terms["check_in_from"],
                       "check_out": terms["check_out_by"], "dog_fee": terms["dog_fee"],
                       "dog_deposit": terms["dog_deposit"], "deposit": terms["deposit"],
                       "advance_percent": terms["advance_percent"],
                       "rent": cottage_rate(terms, day, nights, party)}
            if bath_discount == 2 and not day <= requested_day(bath_day) <= day + timedelta(days=nights):
                raise ValueError("Скидка на баню действует только в даты проживания в коттедже.")
        elif party or nights or flags:
            raise ValueError("Добавьте дату заезда в коттедж.")
        if bath_day:
            day = requested_day(bath_day)
            if not 0 <= slot <= 47:
                raise ValueError("Выберите желаемое время бани.")
            clock = f"{slot // 2:02d}:{slot % 2 * 30:02d}"
            snapshot = estimate_date(self.quotes, f"{day} {clock}", selection, now, hours=hours)
        elif cottage:
            check_in = datetime.fromisoformat(f"{cottage['day']}T{cottage['check_in']}")
            snapshot = {"start": check_in.replace(tzinfo=self.quotes.timezone).isoformat(), "note": "",
                        "selection": selection, "price": manual_estimate([None] * 4, ["cottage"]),
                        "catalog": list(self.quotes.version)}
        else:
            raise ValueError("Выберите баню или коттедж.")
        if cottage:
            snapshot["cottage"] = cottage
        if draft is not None:
            snapshot["mode"] = draft[0]
        snapshot["hours"] = hours
        snapshot["discounts"] = {}
        base = snapshot["price"]["lines"][0] if bath_day else 0

        combo_applies = False
        if bath_day and cottage:
            cottage_start = requested_day(cottage_day)
            bath_date = requested_day(bath_day)
            if cottage_start <= bath_date <= cottage_start + timedelta(days=nights):
                combo_applies = True

        if bath_discount == 1:
            snapshot["discounts"]["bath"] = {
                "label": "День рождения",
                "percent": 15,
                "amount": None if base is None else base * 15 // 100,
                "status": "pending",
                "document": True,
            }
            if combo_applies and base:
                snapshot["discounts"]["combo"] = {
                    "label": "Коттедж + баня",
                    "percent": 15,
                    "amount": base * 15 // 100,
                    "status": "pending",
                }
        elif combo_applies or bath_discount == 2:
            snapshot["discounts"]["bath"] = {
                "label": "Коттедж + баня",
                "percent": 15,
                "amount": None if base is None else base * 15 // 100,
                "status": "pending",
                "document": False,
            }

        if bath_day and hours >= 5 and base:
            snapshot["discounts"]["multi_hour"] = {
                "label": "Скидка от 5 часов",
                "percent": 10,
                "amount": base * 10 // 100,
                "status": "pending",
            }

        if cottage and (cottage_discount or nights >= 3):
            rent = cottage.get("rent")
            snapshot["discounts"]["cottage"] = {
                "label": "Коттедж от 3 суток",
                "percent": 10,
                "amount": None if rent is None else rent * 10 // 100,
                "status": "pending",
            }
        if save_only:
            revision = self.quotes.save(db, quote_id, revision, snapshot["selection"], now,
                                        snapshot["price"], visit_start=snapshot["start"],
                                        visit_draft=draft, visit_snapshot=snapshot)
            return {"ok": 1, "saved": revision}
        previous, eviction = self.replacement_candidate(db, chat, now, snapshot)
        prior = [previous["id"], previous["version"], previous["status"] in ACTIVE] if previous else None
        if review is None:
            summary = self.review_summary(snapshot) if draft is not None else self.visit_summary(snapshot, compact=True)
            if prior and prior[2]:
                summary += f"\nЗаменит заявку №{prior[0]}."
            return {"ok": 1, "review": summary, "prior": prior}
        summary = self.review_summary(snapshot) if draft is not None else self.visit_summary(snapshot, compact=True)
        if review.get("review") != (summary
                                    + (f"\nЗаменит заявку №{prior[0]}." if prior and prior[2] else "")):
            raise ValueError("Расчёт обновился. Проверьте заявку ещё раз.")
        if review["prior"] != prior:
            raise ValueError("Статус заявки изменился. Проверьте её снова.")
        if previous and prior[2]:
            existing = json.loads(previous["snapshot"])
            existing.pop("update_notice", None)
            existing.pop("product", None)
            existing.pop("client_name", None)
            existing.pop("client_phone", None)
            snap_cmp = dict(snapshot)
            snap_cmp.pop("product", None)
            snap_cmp.pop("client_name", None)
            snap_cmp.pop("client_phone", None)
            if existing == snap_cmp:
                return {"ok": 1, "sent": previous["id"]}
        if not bath_day and draft is None:
            quote_id, revision = self.quotes.open_cottage(db, chat, now)
        revision = self.quotes.save(db, quote_id, revision, snapshot["selection"], now,
                                    snapshot["price"], visit_start=snapshot["start"],
                                    visit_draft=draft, visit_snapshot=snapshot)

        return self.request_contact(db, ctx, chat, quote_id, revision, snapshot, prior)

    def request_contact(self, db, ctx, chat, quote_id, revision, snapshot, prior):
        now = ctx[2]
        prompt_row = db.execute(
            "SELECT * FROM inquiry_prompts WHERE chat_id=? AND actor_id=? "
            "AND kind IN ('client_comment','contact_details','contact_confirm') "
            "AND result_id IS NULL AND expires_at>? ORDER BY rowid DESC LIMIT 1", (chat, chat, now),
        ).fetchone()
        prompt_data = encode({"revision": revision, "snapshot": snapshot, "prior": prior})
        if prompt_row:
            db.execute("UPDATE inquiry_prompts SET expires_at=? WHERE chat_id=? AND actor_id=? "
                       "AND token<>? AND kind IN ('client_comment','contact_details','contact_confirm') "
                       "AND result_id IS NULL AND expires_at>?", (now, chat, chat, prompt_row["token"], now))
            if prompt_row["quote_id"] == quote_id and json.loads(prompt_row["data"])["revision"] == revision:
                return {"ok": 1, "review": "Ответьте на вопросы бота ниже для завершения заявки 💬", "contact_required": True}
        token = secrets.token_urlsafe(12)
        prompt_text = "💬 Оставьте комментарий или пожелание к заявке (или нажмите «Пропустить»):"
        markup = {"inline_keyboard": [[{"text": "Пропустить", "callback_data": f"i:{token}:skip_comment"}]]}
        if snapshot.get("is_fallback"):
            prompt_text, markup = FALLBACK_COMMENT, None
        job_id = self.message(db, ctx, chat, prompt_text, quote_id, markup)
        if prompt_row:
            db.execute("UPDATE inquiry_prompts SET token=?,job_id=?,quote_id=?,kind='client_comment',data=?,expires_at=? "
                       "WHERE token=?", (token, job_id, quote_id, prompt_data, now + 86400, prompt_row["token"]))
        else:
            db.execute(
                "INSERT INTO inquiry_prompts(token,job_id,quote_id,actor_id,chat_id,kind,data,expires_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (token, job_id, quote_id, chat, chat, "client_comment", prompt_data, now + 86400),
            )

        status_msg = "Предварительный расчёт сохранён! Ответьте на вопросы бота ниже для завершения заявки 💬"
        return {"ok": 1, "review": status_msg, "contact_required": True}

    @staticmethod
    def review_summary(snapshot):
        """A bounded replacement screen, not a second full editable invoice."""
        lines = []
        if "cottage" not in snapshot["price"]["reasons"]:
            start = datetime.fromisoformat(snapshot["start"])
            _, guests, tub, treatment, recipients = snapshot["selection"]
            hours = snapshot.get("hours", 3)
            lines.append(f"Баня {start:%d.%m %H:%M} · {hours} ч · {guests} чел.")
            if tub or treatment:
                lines.append(f"{TUBS[tub]} · {TREATMENTS[treatment]} × {recipients}" if treatment else f"Чан: {TUBS[tub]}")
        if cottage := snapshot.get("cottage"):
            day = date.fromisoformat(cottage["day"])
            lines.append(f"Коттедж {day:%d.%m} · {cottage['guests']} чел. · {cottage['nights']} ноч.")
            if cottage["flags"]:
                lines.append("Опции: " + ", ".join(label for flag, label in ((1, "собака"), (2, "ранний заезд"), (4, "поздний выезд")) if cottage["flags"] & flag))
        known, _ = visit_totals(snapshot)
        lines.append("Предварительно: " + rubles(known))
        if snapshot.get("discounts"):
            for discount in snapshot.get("discounts", {}).values():
                value = discount.get("amount")
                percent = f" {discount['percent']}%" if "percent" in discount else ""
                amount_text = f" (−{rubles(value)})" if value else ""
                lines.append(f"{discount['label']}{percent}{amount_text}")
        lines.append("Расчёт является предварительным. После отправки заявка будет дополнительно уточняться у менеджера.")
        return "\n".join(lines)

    @staticmethod
    def share_guest_cost(snapshot):
        bath, cottage, partial = visit_subtotals(snapshot, include_pending=True)
        if partial:
            return ""
        has_bath = "cottage" not in snapshot["price"]["reasons"]
        stay = snapshot.get("cottage")
        bath_guests = max(1, snapshot["selection"][1])
        stay_guests = max(1, stay["guests"]) if stay else bath_guests

        def share(amount, guests):
            return ((amount + 50 * guests) // (100 * guests)) * 100

        if has_bath and stay and bath_guests != stay_guests:
            bath_share = share(bath, bath_guests)
            stay_share = share(cottage, stay_guests)
            text = (f"≈ {rubles(bath_share)} баня (на {bath_guests}) + "
                    f"{rubles(stay_share)} дом (на {stay_guests})\n"
                    f"Кто идёт в баню и остаётся на ночь: ≈ {rubles(bath_share + stay_share)} с человека.")
        else:
            guests = bath_guests if has_bath else stay_guests
            text = f"≈ {rubles(share(bath + cottage, guests))} с гостя"
        if bath + cottage != visit_totals(snapshot)[0]:
            text = f"При применении запрошенных скидок: {rubles(bath + cottage)}\n{text}"
        return "\n" + text

    @staticmethod
    def visit_summary(snapshot, *, compact=False):
        if snapshot.get('simple_visit'):
            from garmonia_demo.application.simple_booking import summary
            return summary(snapshot['simple_visit']) + ("\n" + snapshot["update_notice"] if snapshot.get("update_notice") else "")
        if snapshot.get("is_fallback"):
            note = snapshot["note"]
            if len(note) > 500:
                note = note[:500] + "…"
            return f"{BOOKING_LABELS[snapshot['mode']]}\nПожелания: {note}"
        cottage = snapshot.get("cottage")
        price = snapshot["price"]
        lines = []

        def icon(value):
            return "" if compact else value + " "
        if "cottage" not in price["reasons"]:
            _, guests, tub, treatment, recipients = snapshot["selection"]
            base, extra, tub_price, steam_price = price["lines"]
            hours = snapshot.get("hours", 3)
            lines.append(f"{icon('🧖‍♂️')}Баня · {date_label(snapshot)} · {guests} чел. · {hours} ч")
            if base is not None:
                lines.append(f"Аренда: {rubles(base)}")
            if extra:
                lines.append(f"Доплата за {guests - 5} гост.: {rubles(extra)}")
            if tub and tub_price is not None:
                lines.append(f"{icon('🔥')}Банный чан: «{TUBS[tub]}» · {hours} ч: {rubles(tub_price)}")
            if treatment:
                steam_cost = rubles(steam_price) if steam_price is not None else ""
                cost_suffix = f" · {steam_cost}" if steam_cost else ""
                lines.append(f"{icon('🌿')}Парение: «{TREATMENTS[treatment]}» · участников: {recipients}{cost_suffix}")
        if cottage:
            day = date.fromisoformat(cottage["day"])
            lines.append(f"{icon('🏡')}Коттедж · {day:%d.%m.%Y} · {cottage['guests']} чел. · {cottage['nights']} ноч.")
            rent = cottage.get("rent")
            if rent is not None:
                lines.append(f"Проживание: {rubles(rent)}")
            if cottage["flags"] & 1:
                lines.append(f"Собака: {rubles(cottage['dog_fee'])}")
            if cottage["flags"] & 2:
                lines.append("Ранний заезд: да")
            if cottage["flags"] & 4:
                lines.append("Поздний выезд: да")
        states = {"pending": "на проверке", "confirmed": "подтверждена", "declined": "отклонена"}
        for discount in snapshot.get("discounts", {}).values():
            value = discount.get("amount")
            percent = f" {discount['percent']}%" if "percent" in discount else ""
            amount_text = "" if value is None or discount.get("status") == "declined" else f" (−{rubles(value)})"
            status_text = f" · {states[discount['status']]}" if "status" in discount and discount["status"] != "pending" else ""
            lines.append(f"{icon('🎁')}{discount['label']}{percent}{amount_text}{status_text}")
            if discount.get("document") and not compact:
                lines.append("Предъявление документа согласует менеджер.")
        if discount := snapshot.get("discount_percent"):
            lines.append(f"{icon('🎁')}Скидка на баню {discount}% при проживании.")
        known, _ = visit_totals(snapshot)
        lines.append(f"{icon('💰')}Предварительный итог: {rubles(known)}")
        if not compact:
            if "cottage" not in price["reasons"]:
                lines.append("💳 Предоплата за баню: 3 000 ₽")
            if cottage:
                deposits = cottage.get("deposit", 2000000) + (cottage["dog_deposit"] if cottage["flags"] & 1 else 0)
                lines.append("💳 Предоплата за коттедж: 30%"
                             f"\n🛡 Возвратный залог: {rubles(deposits)}")
        lines.append("Расчёт является предварительным. После отправки заявка будет дополнительно уточняться у менеджера.")
        if snapshot.get("update_notice"):
            lines.append(snapshot["update_notice"])
        return "\n".join(lines)

    def customer_action(self, db, ctx, prompt, *, widget=False):
        data = json.loads(prompt["data"])
        quote_id, chat = prompt["quote_id"], prompt["chat_id"]
        if prompt["result_id"]:
            return f"Запрос №{prompt['result_id']} уже сохранён."
        source = self.source(db, quote_id, data["revision"])
        if source is None:
            return "Расчёт изменился. Откройте /start."
        snapshot = data["snapshot"]
        start = datetime.fromisoformat(snapshot["start"])
        date_only = widget and (source["product"] == "cottage" or snapshot.get("mode") == 1)
        local_day = datetime.fromtimestamp(ctx[2], self.quotes.timezone).date()
        if start.date() < local_day or (not date_only and start.timestamp() <= ctx[2]):
            return "Желаемое время уже прошло. Выберите другую дату."
        if snapshot["catalog"] != list(self.quotes.version):
            return "Тариф обновился. Откройте расчёт и укажите дату снова."
        if prompt["kind"] == "accept":
            revision = self.quotes.save(db, quote_id, source["revision"], snapshot["selection"],
                                        ctx[2], snapshot["price"])
            self.prepare(db, ctx, quote_id, chat, self.source(db, quote_id, revision), snapshot)
            return "Новый расчёт принят."
        if source["expires_at"] <= ctx[2]:
            self.prepare(db, ctx, quote_id, chat, source, snapshot)
            return "Расчёт обновлён. Проверьте новое подтверждение."
        previous, eviction = self.replacement_candidate(db, chat, ctx[2], snapshot)
        actual = [previous["id"], previous["version"], previous["status"] in ACTIVE] if previous else None
        if actual != data.get("previous"):
            return "Статус запроса изменился. Откройте актуальный расчёт."
        if not self.legacy_telegram:
            self.request_contact(db, ctx, chat, quote_id, source["revision"], snapshot, actual)
            return "Ответьте на вопросы бота, чтобы завершить заявку."
        if actual and actual[2]:
            previous_snapshot = json.loads(previous["snapshot"])
            previous_snapshot.pop("product", None)
            previous_snapshot.pop("update_notice", None)
            if (previous["quote_revision"] == source["revision"]
                    and previous_snapshot == snapshot):
                return f"Запрос №{previous['id']} уже сохранён."
        if previous:
            snapshot = {**snapshot, "update_notice": self.replacement_notice(previous, eviction)}
            self.transition(db, ctx, previous, chat, "superseded")
        kind = "manual" if snapshot["price"]["tot"] is None else "priced"
        product = {0: "bath", 1: "cottage", 2: "combo"}.get(snapshot.get("mode"), source["product"])
        snapshot = {**snapshot, "product": product}
        revision = source["revision"]
        if source["visit_start"] != snapshot["start"]:
            revision = self.quotes.save(db, quote_id, revision, snapshot["selection"], ctx[2],
                                        snapshot["price"], visit_start=snapshot["start"])
        attempt = db.execute(
            "SELECT coalesce(max(attempt_no),0)+1 FROM inquiries WHERE quote_id=? "
            "AND quote_revision=? AND kind=?", (quote_id, revision, kind),
        ).fetchone()[0]
        inquiry_id = db.execute(
            "INSERT INTO inquiries(quote_id,quote_revision,kind,attempt_no,status,snapshot)"
            " VALUES(?,?,?,?,'queued',?)",
            (quote_id, revision, kind, attempt, encode(snapshot)),
        ).lastrowid
        self.record_submission(db, ctx, inquiry_id, snapshot, previous)
        db.execute("INSERT INTO inquiry_events VALUES(?,1,'submitted',?,?,?)",
                   (inquiry_id, chat, ctx[2], "{}"))
        db.execute("UPDATE inquiry_prompts SET result_id=? WHERE token=?", (inquiry_id, prompt["token"]))
        summary = self.visit_summary(snapshot) if widget else self.quotes.share(db, quote_id, revision)
        comment_line = f"\nКомментарий: {snapshot['note']}" if snapshot.get("note") else ""
        notice = "\n\nРасчёт является предварительным. После отправки заявка будет дополнительно уточняться у менеджера."
        text = f"Запрос №{inquiry_id}\n{summary}{comment_line}{notice}"
        action_key = secrets.token_hex(8)
        actions = self.claim_markup(inquiry_id, 1, action_key)
        job = self.message(db, ctx, self.admin_chat, text, quote_id, {"inline_keyboard": actions})
        db.execute("INSERT INTO inquiry_cards(inquiry_id,job_id,action_key) VALUES(?,?,?)",
                   (inquiry_id, job, action_key))
        if widget:
            return {"ok": 1, "sent": inquiry_id}
        self.prompt(db, ctx, chat, chat, quote_id, "cancel", {"id": inquiry_id, "version": 1},
                    f"Запрос №{inquiry_id} сохранён. Ожидает доставки.",
                    choices=[[("Текст для друзей", "share")], [("Отменить запрос", "")]])
        return "Запрос сохранён."

    def refresh_submission_statuses(self, db, ctx, callback, statuses=None):
        if self.legacy_telegram or not (callback.get("data") or "").endswith(":confirm_contact"):
            return
        chat = (callback.get("message", {}).get("chat") or {}).get("id")
        if chat != callback.get("from", {}).get("id"):
            return
        rows = self.active_rows(db, chat, ctx[2], include_final=True)
        self.sync_inquiry_sheet_status(db, rows, ctx[2], statuses=statuses)

    def replacement_candidate(self, db, chat, now, snapshot):
        rows = self.active_rows(db, chat, now)
        key = visit_date_key(snapshot)
        same = next((row for row in rows if (row["visit_date_key"] or visit_date_key(json.loads(row["snapshot"]))) == key), None)
        if same:
            return same, False
        return (rows[0], True) if len(rows) >= MAX_ACTIVE_INQUIRIES_PER_USER else (None, False)

    @staticmethod
    def replacement_notice(previous, eviction):
        key = previous["visit_date_key"] or visit_date_key(json.loads(previous["snapshot"]))
        label = date.fromisoformat(key).strftime("%d.%m.%Y")
        if eviction:
            return (f"ℹ️ Одновременно в обработке может быть до {MAX_ACTIVE_INQUIRIES_PER_USER} заявок на разные даты — "
                    f"ваш самый ранний расчёт на {label} (заявка #{previous['id']}) был заменён новым.")
        return f"🔄 Обновление расчёта на {label} (замена заявки #{previous['id']})"

    @staticmethod
    def record_submission(db, ctx, inquiry_id, snapshot, previous):
        db.execute("UPDATE inquiries SET visit_date_key=?,created_at=? WHERE id=?",
                   (visit_date_key(snapshot), ctx[2], inquiry_id))
        if previous:
            db.execute("UPDATE inquiries SET replaced_by_id=? WHERE id=?", (inquiry_id, previous["id"]))

    def transition(self, db, ctx, row, actor, status, details=None, assigned=None):
        version = row["version"] + 1
        db.execute(
            "UPDATE inquiries SET status=?,version=?,assigned_admin_id=coalesce(?,assigned_admin_id) "
            "WHERE id=? AND version=?", (status, version, assigned, row["id"], row["version"]),
        )
        db.execute("INSERT INTO inquiry_events VALUES(?,?,?,?,?,?)",
                   (row["id"], version, status, actor, ctx[2], encode(details or {})))
        if status not in ACTIVE:
            db.execute(
                "UPDATE delivery_jobs SET status='failed' WHERE id=(SELECT job_id FROM inquiry_cards "
                "WHERE inquiry_id=?) AND method='sendMessage' AND status IN ('ready','in_flight','delivery_uncertain')", (row["id"],),
            )
        return version

    def lookup(self, db, inquiry_id, now):
        return db.execute(
            "SELECT i.*,q.owner_id,c.job_id,c.generation,c.action_key,j.remote_message_id,j.status AS delivery,j.method "
            "FROM inquiries i JOIN quotes q ON q.id=i.quote_id JOIN inquiry_cards c ON c.inquiry_id=i.id "
            "JOIN delivery_jobs j ON j.id=c.job_id WHERE i.id=? AND q.expires_at>?",
            (inquiry_id, now),
        ).fetchone()

    @staticmethod
    def active_rows(db, chat, now, *, include_final=False):
        rows = db.execute(
            "SELECT i.*, q.owner_id, j.method, j.status AS delivery, j.remote_message_id, "
            "(SELECT created_at FROM inquiry_events WHERE inquiry_id=i.id AND version=1) AS created "
            "FROM inquiries i JOIN quotes q ON q.id=i.quote_id "
            "JOIN inquiry_cards c ON c.inquiry_id=i.id JOIN delivery_jobs j ON j.id=c.job_id "
            "WHERE q.owner_id=? AND q.chat_id=? AND q.expires_at>? "
            "AND i.status IN ('queued','delivered','in_review','needs_details','proposal_ready','no_answer') "
            "ORDER BY i.created_at ASC,i.id ASC", (chat, chat, now),
        ).fetchall()

        return rows if include_final else [row for row in rows if not sheet_is_final(row["sheet_status"])]

    @staticmethod
    def active_count(db, chat, now):
        return len(Inquiries.active_rows(db, chat, now))

    def fetch_statuses_for_rows(self, rows):
        ids = [row["id"] for row in rows if row["delivery"] == "sent"
               and row["method"] == "appendSheetRow" and row["status"] in ACTIVE]
        try:
            return self.crm.fetch_sheet_statuses(ids) if ids else {}
        except Exception:
            return {}

    def sync_inquiry_sheet_status(self, db, rows, now, statuses=None):
        return self.apply_sheet_statuses(db, rows, now, statuses or {})

    def apply_sheet_statuses(self, db, rows, now, statuses):
        result = []
        for row in rows:
            current = dict(row)
            if status := statuses.get(row["id"]):
                db.execute("UPDATE inquiries SET sheet_status=? WHERE id=?", (status, row["id"]))
                current["sheet_status"] = status
                parsed = parse_sheet_status(status)
                target = parsed if parsed in ("no_answer", "declined", "cancelled", "superseded") else None
                if target is None and row["status"] == "no_answer" and parsed:
                    target = "delivered" if row["delivery"] == "sent" else "queued"
                if target and target != row["status"]:
                    current["version"] = self.transition(db, (0, 0, now), row, 0, target, {"source": "sheet"})
                    current["status"] = target
            result.append(current)
        return result

    @staticmethod
    def sheet_request_status(row):
        if row["status"] == "cancelled":
            return "❌ Заявка отменена"
        if row["status"] == "superseded":
            return "Заявка заменена новой"
        if row["delivery"] != "sent":
            return "⏳ Передаётся администратору..."
        return status_badge(row["sheet_status"])

    def customer_requests(self, db, chat, now, statuses=None):
        if not self.legacy_telegram:
            return self.sync_inquiry_sheet_status(db, self.active_rows(db, chat, now, include_final=True), now, statuses=statuses)
        return db.execute(
            "SELECT i.id,i.quote_id,i.snapshot,i.status,j.status AS delivery "
            "FROM inquiries i JOIN quotes q ON q.id=i.quote_id "
            "JOIN inquiry_cards c ON c.inquiry_id=i.id JOIN delivery_jobs j ON j.id=c.job_id "
            "WHERE q.owner_id=? AND q.chat_id=? AND q.expires_at>? ORDER BY i.id DESC LIMIT 5",
            (chat, chat, now),
        ).fetchall()

    @staticmethod
    def request_line(row):
        snapshot = json.loads(row["snapshot"])
        product = ("Коттедж" if snapshot.get("product") == "cottage" else
                   "Баня и коттедж" if snapshot.get("cottage") else "Баня")
        status = Inquiries.sheet_request_status(row) if "sheet_status" in row.keys() else request_status(row)
        return f"№{row['id']} · {product} · {date_label(snapshot)}\n{status}"

    def customer_list(self, db, ctx, chat, return_to=None, statuses=None):
        rows = self.customer_requests(db, chat, ctx[2], statuses=statuses)
        if not self.legacy_telegram:
            self.active_list_in_chat(db, ctx, chat, rows, return_to)
            return
        if not rows:
            self.message(db, ctx, chat, "У вас пока нет запросов. Запланируйте визит через /start.")
            return
        lines = ["Мои запросы · последние пять"]
        buttons = []
        for row in rows:
            lines.append(self.request_line(row))
            buttons.append([(f"Запрос №{row['id']}", str(row["id"]))])
        self.prompt(db, ctx, chat, chat, rows[0]["quote_id"], "request_list",
                    {"ids": [row["id"] for row in rows]}, "\n\n".join(lines), choices=buttons)

    async def async_sync_inquiry_sheet_status(self, db, rows, now):
        statuses = await asyncio.to_thread(self.fetch_statuses_for_rows, rows)
        return self.apply_sheet_statuses(db, rows, now, statuses)

    async def async_customer_requests(self, db, chat, now):
        if not self.legacy_telegram:
            return await self.async_sync_inquiry_sheet_status(db, self.active_rows(db, chat, now, include_final=True), now)
        return db.execute(
            "SELECT i.id,i.quote_id,i.snapshot,i.status,j.status AS delivery "
            "FROM inquiries i JOIN quotes q ON q.id=i.quote_id "
            "JOIN inquiry_cards c ON c.inquiry_id=i.id JOIN delivery_jobs j ON j.id=c.job_id "
            "WHERE q.owner_id=? AND q.chat_id=? AND q.expires_at>? ORDER BY i.id DESC LIMIT 5",
            (chat, chat, now),
        ).fetchall()

    def active_list_in_chat(self, db, ctx, chat, rows, return_to):
        if return_to is None:
            recent = db.execute(
                "SELECT s.token FROM sessions s JOIN widget_sessions w USING(token) "
                "JOIN quotes q ON q.id=s.quote_id WHERE s.chat_id=? AND q.owner_id=? AND q.expires_at>? "
                "AND s.message_id IS NOT NULL ORDER BY s.rowid DESC LIMIT 1", (chat, chat, ctx[2]),
            ).fetchone()
            return_to = f"q:{recent['token']}:return_widget" if recent else "start_widget"
        navigation = [[{"text": "🔙 Вернуться к расчёту", "callback_data": return_to}], new_calculation_row()]
        if not rows:
            self.message(db, ctx, chat, "У вас пока нет активных заявок.", markup={"inline_keyboard": navigation})
            return
        for row in rows:
            snapshot = json.loads(row["snapshot"])
            created = datetime.fromtimestamp(row["created"], self.quotes.timezone)
            summary = self.visit_summary(snapshot)
            phone = snapshot.get("client_phone", "не указан")
            text = (f"Заявка №{row['id']} (от {created:%d.%m.%Y в %H:%M})\n"
                    f"{self.sheet_request_status(row)}\n\n{summary}\nТелефон: {phone}")
            buttons = navigation
            if row["status"] in ACTIVE:
                token = secrets.token_urlsafe(12)
                buttons = [[{"text": f"❌ Отменить заявку №{row['id']}",
                             "callback_data": f"i:{token}:"}], *navigation]
                job_id = self.message(db, ctx, chat, text, row["quote_id"], {"inline_keyboard": buttons})
                db.execute(
                    "INSERT INTO inquiry_prompts(token,job_id,quote_id,actor_id,chat_id,kind,data,expires_at) "
                    "VALUES(?,?,?,?,?,'cancel',?,?)",
                    (token, job_id, row["quote_id"], chat, chat,
                     encode({"id": row["id"], "version": row["version"]}), ctx[2] + 86400),
                )
            else:
                self.message(db, ctx, chat, text, row["quote_id"], {"inline_keyboard": buttons})

    def customer_request(self, db, ctx, prompt, choice, *, statuses=None):
        allowed = json.loads(prompt["data"])["ids"]
        if choice not in {str(inquiry_id) for inquiry_id in allowed}:
            return "Откройте «Мои запросы» ещё раз."
        row = self.lookup(db, int(choice), ctx[2])
        chat = prompt["actor_id"]
        if not row or row["owner_id"] != chat:
            return "Этот запрос больше недоступен."
        self.show_request(db, ctx, row, chat, statuses=statuses)
        return ""

    def show_request(self, db, ctx, row, chat, *, statuses=None):
        if not self.legacy_telegram:
            rows = self.sync_inquiry_sheet_status(db, [row], ctx[2], statuses=statuses)
            for item in rows:
                item["created"] = db.execute(
                    "SELECT created_at FROM inquiry_events WHERE inquiry_id=? AND version=1", (item["id"],),
                ).fetchone()[0]
            self.active_list_in_chat(db, ctx, chat, rows, None)
            return
        snapshot = json.loads(row["snapshot"])
        product = ("Коттедж" if snapshot.get("product") == "cottage" else
                   "Баня и коттедж" if snapshot.get("cottage") else "Баня")
        summary = (self.visit_summary(snapshot) if snapshot.get("cottage") else
                   f"{product}\n{date_label(snapshot)}\n{amount(snapshot['price'])}")
        text = f"Запрос №{row['id']}\n{summary}\n\n{request_status(row)}."
        if row["status"] in ("proposal_ready", "in_review"):
            event = db.execute(
                "SELECT details FROM inquiry_events WHERE inquiry_id=? AND version=?",
                (row["id"], row["version"]),
            ).fetchone()
            if event:
                details = json.loads(event["details"])
                if row["status"] == "proposal_ready":
                    text += f"\nПредложение: {date_label(details)} · {amount(details['price'])}."
                elif details.get("proposal_accepted") and details.get("start"):
                    text += f"\nПодходящее время: {date_label(details)}."
        choices = [[("Текст для друзей", "share")]]
        if row["status"] in ACTIVE:
            choices.insert(0, [("Отменить запрос", "")])
        self.prompt(db, ctx, chat, chat, row["quote_id"], "cancel",
                    {"id": row["id"], "version": row["version"]}, text, choices=choices)

    def callback(self, db, ctx, callback, *, statuses=None):
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        chat_id, actor = chat.get("id"), callback["from"]["id"]
        message_id = message.get("message_id")
        data = callback["data"]
        if data.startswith("i:"):
            token, _, choice = data[2:].partition(":")
            prompt = self.bound(db, ctx, chat_id, actor, message_id, token)
            if prompt is None and token:
                prompt = db.execute(
                    "SELECT p.* FROM inquiry_prompts p JOIN quotes q ON q.id=p.quote_id "
                    "WHERE p.token=? AND p.chat_id=? AND p.actor_id=? AND p.expires_at>? AND q.expires_at>?",
                    (token, chat_id, actor, ctx[2], ctx[2]),
                ).fetchone()
            if prompt is None:
                return "Подтверждение устарело."
            if prompt["kind"] == "client_comment" and choice == "skip_comment":
                data = json.loads(prompt["data"])
                snapshot = data["snapshot"]
                if snapshot.get("is_fallback"):
                    return "Укажите желаемые дату, время и число гостей."
                snapshot["note"] = ""
                self.prompt_contact_details(db, ctx, prompt, snapshot)
                return ""
            if prompt["kind"] == "contact_confirm" and prompt["result_id"] is None:
                if choice == "confirm_contact":
                    username = callback.get("from", {}).get("username")
                    self.finalize_inquiry(db, ctx, prompt, username=username)
                    return ""
                if choice == "edit_contact":
                    prompt_text = ("Напишите одним сообщением ваше имя и номер телефона, "
                                   f"например Иван +79991234567. {FOREIGN_PHONE_HINT}")
                    snapshot = json.loads(prompt['data'])['snapshot']
                    markup = None
                    if snapshot.get('simple_visit'):
                        from garmonia_demo.application.simple_booking import CONTACT_PROMPT, SimpleBooking
                        dialog = SimpleBooking(self)
                        row = dialog.current(db, chat_id)
                        if row and json.loads(row['data']).get('quote_id') == prompt['quote_id']:
                            row = dialog.load(row)
                            dialog.preserve_contacts(db, ctx, row)
                            row['values']['contact_editing'] = True
                            dialog.save(db, row)
                        prompt_text = CONTACT_PROMPT
                        markup = self.simple_navigation(db, chat_id)
                    job_id = self.message(db, ctx, chat_id, prompt_text, prompt["quote_id"], markup)
                    db.execute("UPDATE inquiry_prompts SET kind='contact_details', job_id=? WHERE token=?",
                               (job_id, prompt["token"]))
                    return ""
            if prompt["kind"] == "resend" and self.legacy_telegram:
                return self.resend(db, ctx, prompt)
            if chat.get("type") != "private" or chat_id != actor:
                return "Действие недоступно."
            if prompt["kind"] in ("date", "time"):
                return self.date_or_time_choice(db, ctx, prompt, choice)
            if prompt["kind"] == "request_list":
                return self.customer_request(db, ctx, prompt, choice, statuses=statuses)
            if prompt["kind"] in ("accept", "submit"):
                if choice == "edit":
                    return self.edit_visit(db, ctx, prompt)
                if not choice:
                    return self.customer_action(db, ctx, prompt)
                return "Действие устарело."
            if self.legacy_telegram and prompt["kind"] == "customer_proposal":
                return self.customer_proposal(db, ctx, prompt)
            if prompt["kind"] == "cancel":
                payload = json.loads(prompt["data"])
                row = self.lookup(db, payload["id"], ctx[2])
                if not row or row["owner_id"] != actor:
                    return "Этот запрос больше недоступен."
                if choice == "share":
                    snapshot = json.loads(row["snapshot"])
                    summary = (self.visit_summary(snapshot) if snapshot.get("is_fallback") else
                               self.quotes.share(db, row["quote_id"], row["quote_revision"],
                                                 visit_start=snapshot["start"]))
                    self.message(db, ctx, actor, summary, row["quote_id"])
                    return ""
                if choice:
                    return "Действие устарело."
                if row["status"] == "cancelled":
                    return "Запрос уже отменён."
                if row["version"] == payload["version"] and row["status"] in ACTIVE:
                    self.transition(db, ctx, row, actor, "cancelled")
                    if not self.legacy_telegram:
                        queue(db, ctx[0], ctx[1], "updateSheetStatus",
                              {"inquiry_id": row["id"], "status": "Отменена клиентом"}, row["quote_id"])
                        self.message(db, ctx, actor, f"Запрос №{row['id']} отменён.", row["quote_id"],
                                     my_requests_markup(self.active_count(db, actor, ctx[2]), reentry=True))
                        return "Запрос отменён."
                    if row["delivery"] in ("sent", "in_flight", "delivery_uncertain"):
                        self.message(db, ctx, self.admin_chat,
                                     f"Клиент отменил запрос №{row['id']}.", row["quote_id"])
                    if actor != self.admin_chat or row["delivery"] not in ("sent", "in_flight", "delivery_uncertain"):
                        self.message(db, ctx, actor, f"Запрос №{row['id']} отменён.", row["quote_id"])
                    return "Запрос отменён."
                self.show_request(db, ctx, row, actor, statuses=statuses)
                return "Статус изменился. Откройте новое сообщение."
            return "Действие устарело."
        match = re.fullmatch(
            r"adm:([0-9]{1,18}):([0-9]{1,9}):(claim|propose|details|decline|recover|[bc][yn])(?::([0-9a-f]{16}))?",
            data,
        )
        if not self.legacy_telegram or not match or chat_id != self.admin_chat or actor not in self.admin_ids:
            return "Действие недоступно."
        inquiry_id, version, action = int(match[1]), int(match[2]), match[3]
        row = self.lookup(db, inquiry_id, ctx[2])
        if not row or row["status"] not in ACTIVE or row["version"] != version:
            return "Карточка устарела."
        legacy_claim = (not match[4] and action == "claim"
                        and row["remote_message_id"] is not None and row["remote_message_id"] == message_id)
        if match[4] != row["action_key"] and not legacy_claim:
            return "Карточка устарела. Для заявок в работе открой /queue."
        if action == "recover":
            if (message.get("from") or {}).get("id") != self.bot_id or row["delivery"] not in ("failed", "delivery_uncertain"):
                return "Повторная доставка недоступна."
            snapshot = json.loads(row["snapshot"])
            product = "Коттедж" if snapshot.get("product") == "cottage" else package_label(snapshot["selection"])
            note = f"\nПожелание: {snapshot['note']}" if snapshot["note"] else ""
            summary = (self.visit_summary(snapshot) if snapshot.get("cottage") else
                       f"{date_label(snapshot)}\n{product}\n{amount(snapshot['price'])}{note}")
            self.prompt(db, ctx, chat_id, actor, row["quote_id"], "resend",
                        {"id": inquiry_id, "version": version, "generation": row["generation"]},
                        f"Запрос №{inquiry_id}\n{summary}\n\n"
                        "Повторить отправку? В чате может быть первая карточка.",
                        "Подтвердить повтор")
            return ""
        if action == "claim":
            if (message.get("from") or {}).get("id") != self.bot_id:
                return "Карточка не привязана к этому запросу."
            if row["assigned_admin_id"] is not None:
                return "Запрос уже в работе."
            db.execute(
                "UPDATE delivery_jobs SET status='sent',remote_message_id=?,updated_at=? WHERE id=?",
                (message_id, ctx[2], row["job_id"]),
            )
            version = self.transition(db, ctx, row, actor, "in_review", assigned=actor)
            self.message(db, ctx, row["owner_id"], f"Администратор взял запрос №{inquiry_id} в работу.",
                         row["quote_id"])
            snapshot = json.loads(row["snapshot"])
            text = f"Запрос №{inquiry_id} в работе."
            if snapshot.get("discounts"):
                text += "\n\n" + self.visit_summary(snapshot)
            self.admin_actions(db, ctx, row, version, text, snapshot)
            return "Запрос взят в работу."
        if row["assigned_admin_id"] != actor:
            return "Запрос назначен другому администратору."
        if (message.get("from") or {}).get("id") != self.bot_id:
            return "Карточка не привязана к этому запросу."
        if action in ("by", "bn", "cy", "cn"):
            return self.decide_discount(db, ctx, row, actor, action)
        hints = {"propose": "Ответьте датой и местным временем комплекса, например 21.11 15:00 или 21.11 15.00.",
                 "details": "Ответьте текстом вопроса для клиента.", "decline": "Ответьте причиной отказа."}
        self.prompt(db, ctx, chat_id, actor, row["quote_id"], "admin_" + action,
                    {"id": inquiry_id, "version": version}, hints[action])
        return ""

    def admin_reply(self, db, ctx, prompt, text):
        actor = prompt["actor_id"]
        if actor not in self.admin_ids or prompt["chat_id"] != self.admin_chat:
            return
        data = json.loads(prompt["data"])
        row = self.lookup(db, data["id"], ctx[2])
        if not row or row["version"] != data["version"] or row["assigned_admin_id"] != actor:
            return
        action = prompt["kind"][6:]
        quote_id, owner = row["quote_id"], row["owner_id"]
        text = text.strip()[:250]
        if action == "propose":
            current = json.loads(row["snapshot"])
            try:
                proposal = estimate_date(self.quotes, text, current["selection"], ctx[2],
                                         product=current.get("product", "bath"),
                                         details=current["note"])
            except ValueError as error:
                self.message(db, ctx, self.admin_chat, str(error), quote_id)
                return
            version = self.transition(db, ctx, row, actor, "proposal_ready", proposal)
            note = ""
            if proposal["price"] != current["price"]:
                note = f" Было {amount(current['price'])}, новый расчёт — {amount(proposal['price'])}."
            self.prompt(db, ctx, owner, owner, quote_id, "customer_proposal",
                        {"id": row["id"], "version": version, "start": proposal["start"]},
                        f"Администратор предложил {date_label(proposal)}.{note} "
                        "Подтвердите, если время подходит. Бронирование согласуется отдельно.",
                        "Время подходит")
        else:
            status = "declined" if action == "decline" else "needs_details"
            version = self.transition(db, ctx, row, actor, status, {"text": text})
            if action == "details":
                self.prompt(db, ctx, owner, owner, quote_id, "customer_details",
                            {"id": row["id"], "version": version},
                            "Администратор уточняет: " + text + "\nОтветьте на это сообщение.")
            else:
                self.message(db, ctx, owner, "Администратор отклонил запрос. " + text, quote_id)

    def customer_proposal(self, db, ctx, prompt):
        payload = json.loads(prompt["data"])
        row = self.lookup(db, payload["id"], ctx[2])
        if (not row or row["version"] != payload["version"] or row["status"] != "proposal_ready"
                or datetime.fromisoformat(payload["start"]).timestamp() <= ctx[2]):
            return "Предложение устарело."
        details = {"proposal_accepted": True, "start": payload["start"]}
        version = self.transition(db, ctx, row, prompt["actor_id"], "in_review", details)
        self.admin_actions(db, ctx, row, version,
                           f"Клиенту подходит {date_label(details)} по запросу №{row['id']}.")
        return "Ответ передан администратору."

    def decide_discount(self, db, ctx, row, actor, action):
        snapshot = json.loads(row["snapshot"])
        service = "bath" if action[0] == "b" else "cottage"
        discount = snapshot.get("discounts", {}).get(service)
        if not discount or discount["status"] != "pending":
            return "Решение по скидке уже принято."
        discount["status"] = "confirmed" if action[1] == "y" else "declined"
        db.execute("UPDATE inquiries SET snapshot=? WHERE id=?", (encode(snapshot), row["id"]))
        version = self.transition(db, ctx, row, actor, row["status"],
                                  {"discount": service, "decision": discount["status"]})
        text = f"Заявка №{row['id']}\n{self.visit_summary(snapshot)}"
        self.message(db, ctx, row["owner_id"], text, row["quote_id"])
        self.admin_actions(db, ctx, row, version, text, snapshot)
        return "Решение по скидке сохранено."

    def admin_actions(self, db, ctx, row, version, text, snapshot=None):
        buttons = [[{"text": label, "callback_data": f"adm:{row['id']}:{version}:{key}:{row['action_key']}"}]
                   for label, key in (("Предложить время", "propose"),
                                      ("Запросить уточнение", "details"), ("Отказать", "decline"))]
        if snapshot is None:
            snapshot = json.loads(row["snapshot"])
        for service, label in (("bath", "баня"), ("cottage", "коттедж")):
            if snapshot.get("discounts", {}).get(service, {}).get("status") == "pending":
                buttons.append([{"text": f"{verb} скидку · {label}",
                                 "callback_data": f"adm:{row['id']}:{version}:{service[0]}{decision}:{row['action_key']}"}
                                for verb, decision in (("Подтвердить", "y"), ("Отклонить", "n"))])
        self.message(db, ctx, self.admin_chat, text, row["quote_id"], {"inline_keyboard": buttons})

    def admin_queue(self, db, ctx, actor):
        rows = db.execute(
            "SELECT i.*,c.action_key FROM inquiries i JOIN quotes q ON q.id=i.quote_id "
            "JOIN inquiry_cards c ON c.inquiry_id=i.id "
            "WHERE i.assigned_admin_id=? AND q.expires_at>? "
            "AND i.status IN ('in_review','needs_details','proposal_ready','no_answer') ORDER BY i.id DESC LIMIT 5",
            (actor, ctx[2]),
        ).fetchall()
        if not rows:
            self.message(db, ctx, self.admin_chat, "У вас пока нет активных запросов в работе.")
        for row in rows:
            self.admin_actions(db, ctx, row, row["version"],
                               f"Запрос №{row['id']}\n{REQUEST_STATUS[row['status']]}.")

    def recovery_list(self, db, ctx, actor):
        rows = db.execute(
            "SELECT i.id,i.version,c.action_key FROM inquiry_cards c JOIN inquiries i ON i.id=c.inquiry_id "
            "JOIN delivery_jobs j ON j.id=c.job_id JOIN quotes q ON q.id=i.quote_id "
            "WHERE j.status IN ('failed','delivery_uncertain') AND i.status IN "
            "('queued','delivered','in_review','needs_details','proposal_ready','no_answer') AND q.expires_at>? "
            "ORDER BY i.id DESC LIMIT 10", (ctx[2],),
        ).fetchall()
        buttons = [[{"text": f"Открыть запрос №{r['id']}",
                     "callback_data": f"adm:{r['id']}:{r['version']}:recover:{r['action_key']}"}] for r in rows]
        self.message(db, ctx, self.admin_chat, "Карточки с неподтверждённой доставкой." if rows
                     else "Карточек для восстановления нет.",
                     markup={"inline_keyboard": buttons} if rows else None)

    def resend(self, db, ctx, prompt):
        data = json.loads(prompt["data"])
        row = self.lookup(db, data["id"], ctx[2])
        if (prompt["chat_id"] != self.admin_chat or prompt["actor_id"] not in self.admin_ids
                or not row or row["version"] != data["version"] or row["generation"] != data["generation"]
                or row["status"] not in ACTIVE or row["delivery"] not in ("failed", "delivery_uncertain")):
            return "Повторная доставка недоступна."
        db.execute("UPDATE inquiry_cards SET generation=generation+1,attempts=0,due_at=0 WHERE job_id=?",
                   (row["job_id"],))
        payload = json.loads(db.execute(
            "SELECT payload FROM delivery_jobs WHERE id=?", (row["job_id"],),
        ).fetchone()["payload"])
        payload["reply_markup"] = {"inline_keyboard": self.claim_markup(
            row["id"], row["version"], row["action_key"],
        )}
        db.execute("UPDATE delivery_jobs SET status='ready',epoch=?,update_id=?,released=0,payload=? WHERE id=?",
                   (ctx[0], ctx[1], encode(payload), row["job_id"]))
        return "Карточка поставлена в очередь."

    @staticmethod
    def claim_markup(inquiry_id, version, action_key):
        return [[{"text": "Взять в работу", "callback_data": f"adm:{inquiry_id}:{version}:claim:{action_key}"}]]
