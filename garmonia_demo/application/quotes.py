import json
import re
import secrets
from importlib.resources import files
from zoneinfo import ZoneInfo

from garmonia_demo.domain.pricing import calculate, load_catalog, price_terms
from garmonia_demo.storage.repository import encode


TUBS = ("Без чана", "База", "Гармония", "Бодрость")
TREATMENTS = ("Без процедуры", "Классика", "Детокс")
DEFAULT_SELECTION = (0, 5, 0, 0, 0)


def rubles(kopecks):
    whole, remainder = divmod(max(0, kopecks), 100)
    amount = format(whole, ",").replace(",", " ")
    return f"{amount},{remainder:02d} ₽" if remainder else f"{amount} ₽"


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
            "SELECT * FROM quotes WHERE owner_id=? AND chat_id=? AND expires_at>? "
            "ORDER BY current_revision IS NULL, id DESC LIMIT 1", (chat, chat, now),
        ).fetchone()
        if quote is None:
            return {"chat_id": chat, "quote_id": self.create(db, chat, now), "observed_revision": None,
                    "selection": encode(DEFAULT_SELECTION)}
        return self.source(db, quote)

    @staticmethod
    def source(db, quote):
        revision = quote["current_revision"]
        selection = db.execute("SELECT selection FROM quote_revisions WHERE quote_id=? AND revision=?",
                               (quote["id"], revision)).fetchone() if revision is not None else None
        return {"chat_id": quote["chat_id"], "quote_id": quote["id"], "observed_revision": revision,
                "selection": selection["selection"] if selection else encode(DEFAULT_SELECTION)}

    def create(self, db, chat, now):
        return db.execute(
            "INSERT INTO quotes(owner_id,chat_id,created_at,updated_at,expires_at) VALUES(?,?,?,?,?)",
            (chat, chat, now, now, now + self.retention),
        ).lastrowid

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

    def share(self, db, quote_id, revision):
        from garmonia_demo.application.inquiries import Inquiries

        row = db.execute("SELECT visit_draft FROM quote_revisions WHERE quote_id=? AND revision=?",
                         (quote_id, revision)).fetchone()
        snapshot = json.loads(row["visit_draft"])["snapshot"]
        return (f"🌿 Гармония · расчёт №{quote_id}, версия {revision}\n"
                + Inquiries.visit_summary(snapshot) + Inquiries.share_guest_cost(snapshot)
                + f"\n{self.catalog['label']}")
