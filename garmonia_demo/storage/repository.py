import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


MIGRATION = Path(__file__).parent / "migrations" / "001_initial.sql"


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Repository:
    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(MIGRATION.read_text(encoding="utf-8"))
            db.execute("CREATE TABLE IF NOT EXISTS simple_bookings (chat_id INTEGER PRIMARY KEY, "
                       "token TEXT NOT NULL, version INTEGER NOT NULL, step TEXT NOT NULL, "
                       "data TEXT NOT NULL, status TEXT NOT NULL)")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(delivery_jobs)")}
            if "remote_message_id" not in columns:
                db.execute("ALTER TABLE delivery_jobs ADD COLUMN remote_message_id INTEGER")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(quotes)")}
            if "product" not in columns:
                db.execute("ALTER TABLE quotes ADD COLUMN product TEXT NOT NULL DEFAULT 'bath' "
                           "CHECK(product IN ('bath','cottage'))")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(quote_revisions)")}
            if "visit_start" not in columns:
                db.execute("ALTER TABLE quote_revisions ADD COLUMN visit_start TEXT")
            if "visit_draft" not in columns:
                db.execute("ALTER TABLE quote_revisions ADD COLUMN visit_draft TEXT")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(inquiries)")}
            if "sheet_status" not in columns:
                db.execute("ALTER TABLE inquiries ADD COLUMN sheet_status TEXT")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(inquiry_cards)")}
            if "action_key" not in columns:
                db.execute("ALTER TABLE inquiry_cards ADD COLUMN action_key TEXT")
            db.execute("UPDATE inquiry_cards SET action_key=lower(hex(randomblob(8))) WHERE action_key IS NULL")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15.0, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA busy_timeout=15000")
            db.execute("PRAGMA foreign_keys=ON")
            yield db
        finally:
            db.close()

    @contextmanager
    def write(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def purge(self, now):
        with self.write() as db:
            db.execute(
                "DELETE FROM quotes WHERE expires_at <= ? AND NOT EXISTS ("
                "SELECT 1 FROM delivery_jobs WHERE quote_id=quotes.id "
                "AND ((status='in_flight' AND lease_until>?) OR "
                "(method IN ('appendSheetRow','updateSheetStatus') AND status IN ('ready','in_flight'))))",
                (now, now),
            )
            db.execute(
                "DELETE FROM delivery_jobs WHERE status!='in_flight' AND quote_id IS NULL "
                "AND EXISTS (SELECT 1 FROM processed_updates p WHERE p.epoch=delivery_jobs.epoch "
                "AND p.update_id=delivery_jobs.update_id AND p.checkpointed AND p.received_at<=?)",
                (now - 86400,),
            )
            db.execute(
                "DELETE FROM processed_updates WHERE checkpointed AND received_at<=?", (now - 86400,),
            )
