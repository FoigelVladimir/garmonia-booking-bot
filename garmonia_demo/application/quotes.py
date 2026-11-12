import json
import re
import secrets
from datetime import datetime
from importlib.resources import files
from zoneinfo import ZoneInfo

from garmonia_demo.domain.pricing import BATH_RULES_TEXT, calculate, load_catalog, manual_estimate, price_terms
from garmonia_demo.storage.repository import encode


PROFILES = ("Будни 10:00–15:00", "Будни 15:00–23:00", "Выходной")
TUBS = ("Без чана", "База", "Гармония", "Бодрость")
TREATMENTS = ("Без процедуры", "Классика", "Детокс")
DEFAULT_SELECTION = (0, 5, 0, 0, 0)


def rubles(kopecks):
    whole, remainder = divmod(max(0, kopecks), 100)
    amount = format(whole, ",").replace(",", " ")
    return f"{amount},{remainder:02d} ₽" if remainder else f"{amount} ₽"


def local_time_label(moment, pattern):
    offset = moment.strftime("%z")
    return f"{moment:{pattern}} (UTC{offset[:3]}:{offset[3:5]})"


def pricing_notes(price, selection):
    notes = []
    if "extra_guests" in price["reasons"]:
        notes.append("Доплату за гостей уточнит менеджер.")
    if selection[3] and price["lines"][3] is None:
        notes.append("Стоимость парения уточнит менеджер.")
    return notes


class Quotes:
    def __init__(self):
        self.catalog = load_catalog()
        zone_name = self.catalog["timezone"]
        if not isinstance(zone_name, str) or not re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", zone_name):
            raise ValueError("The venue catalog requires an IANA time zone")
        try:
            with files("tzdata.zoneinfo").joinpath(*zone_name.split("/")).open("rb") as zone:
                self.timezone = ZoneInfo.from_file(zone, key=zone_name)
        except (FileNotFoundError, IsADirectoryError):
            raise ValueError(f"Unknown venue time zone: {zone_name}") from None
        self.terms = price_terms(self.catalog)
        self.version = self.catalog["schema_version"], self.catalog["price_version"]
        self.retention = self.catalog["proposed_design_defaults"]["retention_days"] * 86400

    def open(self, db, chat, now, new=False):
        quote = None if new else db.execute(
            "SELECT * FROM quotes WHERE owner_id=? AND chat_id=? AND expires_at>? AND product='bath' "
            "AND NOT EXISTS (SELECT 1 FROM quote_revisions r WHERE r.quote_id=quotes.id "
            "AND r.revision=quotes.current_revision AND json_extract(r.breakdown,'$.reasons[0]')='fallback') "
            "ORDER BY current_revision IS NULL, id DESC LIMIT 1", (chat, chat, now),
        ).fetchone()
        if quote is None:
            return self.screen(db, chat, self.create(db, chat, now), None, DEFAULT_SELECTION, now)
        return self.current_screen(db, quote, now)

    def create(self, db, chat, now, product="bath"):
        return db.execute(
            "INSERT INTO quotes(owner_id,chat_id,created_at,expires_at,product) VALUES(?,?,?,?,?)",
            (chat, chat, now, now + self.retention, product),
        ).lastrowid

    def open_cottage(self, db, chat, now):
        quote_id = self.create(db, chat, now, "cottage")
        price = manual_estimate([None] * 4, ["cottage"])
        revision = self.save(db, quote_id, None, DEFAULT_SELECTION, now, price)
        return quote_id, revision

    def current_screen(self, db, quote, now):
        revision = quote["current_revision"]
        selection = DEFAULT_SELECTION
        if revision is not None:
            row = db.execute(
                "SELECT selection FROM quote_revisions WHERE quote_id=? AND revision=?",
                (quote["id"], revision),
            ).fetchone()
            selection = json.loads(row["selection"])
        return self.screen(db, quote["chat_id"], quote["id"], revision, selection, now)

    def screen(self, db, chat, quote_id, revision, selection, now):
        token = self.create_session(db, chat, quote_id, revision, selection)
        profile, guests, tub, treatment, recipients = selection
        preview = calculate(self.terms, selection)
        if revision is not None:
            saved = db.execute(
                "SELECT selection,breakdown FROM quote_revisions WHERE quote_id=? AND revision=?",
                (quote_id, revision),
            ).fetchone()
            if json.loads(saved["selection"]) == selection:
                saved_price = json.loads(saved["breakdown"])
                if saved_price["tot"] is None:
                    preview = saved_price
        if preview["tot"] is None:
            total_text = "\nПолную стоимость уточнит администратор."
        else:
            total_text = (f"\n💰 Предварительный итог: {rubles(preview['tot'])} за компанию"
                          f" · ≈ {preview['pp']} ₽ на человека")
        text = (
            f"🧖‍♂️ Баня на 3 часа · {PROFILES[profile]}\nВзрослых: {guests}\n"
            f"🔥 Банный чан: {TUBS[tub]}\n🌿 Парение: {TREATMENTS[treatment]}"
            + (f" × {recipients}" if treatment else "")
            + total_text + f"\n\n{self.catalog['label']}"
        )
        rows = [
            [("Тариф", "profile"), ("Гостей −", "less"), ("Гостей +", "more")],
            [("Чан", "tub"), ("Процедура", "treatment")],
            [("Сохранить расчёт", "save")],
        ]
        if revision is not None:
            text = f"🌿 Гармония · расчёт №{quote_id}, версия {revision}\n{text}"
            rows.append([("Текст для друзей", "share")])
            if self.has_full_visit(db, quote_id, revision):
                text = self.share(db, quote_id, revision)
                rows = [[("Текст для друзей", "share")], [("Новый расчёт на кнопках", "new_buttons")]]
        keyboard = [[{"text": label, "callback_data": f"q:{token}:{action}"}
                     for label, action in row] for row in rows]
        return {"chat_id": chat, "text": text, "reply_markup": {"inline_keyboard": keyboard}}, token

    @staticmethod
    def has_full_visit(db, quote_id, revision):
        if revision is None:
            return False
        row = db.execute("SELECT visit_draft FROM quote_revisions WHERE quote_id=? AND revision=?", (quote_id, revision)).fetchone()
        return bool(row and row[0])

    def create_session(self, db, chat, quote_id, revision, selection):
        token = secrets.token_urlsafe(12)
        db.execute(
            "INSERT INTO sessions(token,quote_id,chat_id,observed_revision,selection) VALUES(?,?,?,?,?)",
            (token, quote_id, chat, revision, encode(selection)),
        )
        return token

    def save(self, db, quote_id, revision, selection, now, breakdown=None, *, visit_start=None, visit_draft=None, visit_snapshot=None):
        next_revision = (revision or 0) + 1
        db.execute(
            "INSERT OR IGNORE INTO catalog_versions VALUES(?,?,?)",
            (*self.version, encode(self.catalog)),
        )
        db.execute(
            "INSERT INTO quote_revisions(quote_id,revision,schema_version,price_version,"
            "selection,breakdown,created_at,expires_at,visit_start,visit_draft) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (quote_id, next_revision, *self.version, encode(selection),
             encode(breakdown if breakdown is not None else calculate(self.terms, selection)), now,
             now + self.catalog["price_confirmation"]["quote_ttl_seconds"], visit_start,
             encode({"d": visit_draft, "snapshot": visit_snapshot}) if visit_draft is not None else None),
        )
        changed = db.execute(
            "UPDATE quotes SET current_revision=?,updated_at=? WHERE id=? AND current_revision IS ?",
            (next_revision, now, quote_id, revision),
        )
        if changed.rowcount != 1:
            raise RuntimeError("Quote head changed inside write transaction")
        return next_revision

    def action(self, db, chat, message, token, action, now):
        session = db.execute(
            "SELECT s.*, q.current_revision FROM sessions s JOIN quotes q ON q.id=s.quote_id "
            "WHERE s.token=? AND s.chat_id=? AND s.message_id=? AND q.owner_id=? AND q.expires_at>?",
            (token, chat, message, chat, now),
        ).fetchone()
        if session is None:
            return "Расчёт недоступен. Откройте /start.", None
        replay = db.execute(
            "SELECT result FROM operations WHERE token=? AND action=?", (token, action),
        ).fetchone()
        if replay:
            return json.loads(replay["result"]), None
        selection = json.loads(session["selection"])
        revision = session["observed_revision"]
        quote_id = session["quote_id"]
        if action == "open":
            quote = db.execute("SELECT * FROM quotes WHERE id=?", (quote_id,)).fetchone()
            return "", self.current_screen(db, quote, now)
        if action == "new_buttons":
            outbound = self.open(db, chat, now, new=True)
            db.execute("INSERT INTO operations VALUES(?,?,?)", (token, action, encode("Новый расчёт уже открыт.")))
            return "", outbound
        if action == "share" and revision is not None:
            return "", ({"chat_id": chat, "text": self.share(db, quote_id, revision),
                         "reply_markup": {"inline_keyboard": [[{"text": "Вернуться к виджету", "callback_data": f"q:{token}:return_widget"}]]}}, None)
        if action == "rules":
            return "", ({"chat_id": chat, "text": BATH_RULES_TEXT,
                         "reply_markup": {"inline_keyboard": [[{"text": "Вернуться к виджету", "callback_data": f"q:{token}:return_widget"}]]}}, None)
        if revision != session["current_revision"]:
            return "Расчёт уже изменился. Откройте /start.", None
        if action == "save":
            next_revision = self.save(db, quote_id, revision, selection, now)
            result = "✅ Расчёт сохранён."
            db.execute("INSERT INTO operations VALUES(?,?,?)", (token, action, encode(result)))
            return result, self.screen(db, chat, quote_id, next_revision, selection, now)

        if action == "profile":
            selection[0] = (selection[0] + 1) % len(PROFILES)
        elif action == "less":
            selection[1] = max(self.terms["minGuests"], selection[1] - 1)
            selection[4] = min(selection[4], selection[1])
        elif action == "more":
            selection[1] = min(self.terms["maxGuests"], selection[1] + 1)
        elif action == "tub":
            selection[2] = (selection[2] + 1) % len(TUBS)
        elif action == "treatment":
            options = [(0, 0)] + [(kind, count) for kind in (1, 2) for count in range(1, selection[1] + 1)]
            selection[3:] = options[(options.index(tuple(selection[3:])) + 1) % len(options)]
        else:
            return "Действие недоступно.", None
        return "", self.screen(db, chat, quote_id, revision, selection, now)

    def share(self, db, quote_id, revision, *, visit_start=None):
        row = db.execute(
            "SELECT * FROM quote_revisions WHERE quote_id=? AND revision=?", (quote_id, revision),
        ).fetchone()
        profile, guests, tub, treatment, recipients = json.loads(row["selection"])
        if row["visit_draft"]:
            from garmonia_demo.application.inquiries import Inquiries
            saved = json.loads(row["visit_draft"])
            snapshot = saved["snapshot"]
            return (f"🌿 Гармония · расчёт №{quote_id}, версия {revision}\n"
                    + Inquiries.visit_summary(snapshot)
                    + Inquiries.share_guest_cost(snapshot)
                    + f"\n{self.catalog['label']}")
        price = json.loads(row["breakdown"])
        timestamp = datetime.fromtimestamp(row["created_at"], self.timezone)
        created_label = local_time_label(timestamp, "%d.%m.%Y %H:%M")
        visit = "Без даты"
        visit_start = row["visit_start"] or visit_start
        if visit_start:
            start = datetime.fromisoformat(visit_start)
            visit = f"Желаемое время: {local_time_label(start, '%d.%m.%Y в %H:%M')}"
        if "cottage" in price["reasons"]:
            return (f"🌿 Гармония · расчёт №{quote_id}\n🏡 Коттедж · "
                    f"{created_label}\n{visit}\n"
                    "Стоимость и доступность уточнит администратор.")
        lines = [
            f"🌿 Гармония · расчёт №{quote_id}",
            f"🧖‍♂️ Баня · {visit}\n{PROFILES[profile]} · 3 часа · {guests} взрослых",
        ]
        if price["lines"][0] is not None:
            lines.append(f"Базовое посещение: {rubles(price['lines'][0])}")
        if price["lines"][1]:
            lines.append(f"Дополнительные гости: {rubles(price['lines'][1])}")
        if tub and price["lines"][2] is not None:
            lines.append(f"🔥 Банный чан: «{TUBS[tub]}»: {rubles(price['lines'][2])}")
        if treatment:
            lines.append(f"🌿 Парение: «{TREATMENTS[treatment]}», участников: {recipients}")
        lines.extend([
            (f"💰 Предварительный итог: {rubles(price['tot'])} · ≈ {price['pp']} ₽ на человека"
             if price["tot"] is not None else "Полную стоимость уточнит администратор."),
            self.catalog["label"],
        ])
        lines.extend(pricing_notes(price, [profile, guests, tub, treatment, recipients]))
        return "\n".join(lines)
