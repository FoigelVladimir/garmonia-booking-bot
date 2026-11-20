import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


MIGRATIONS = Path(__file__).parent / "migrations"
MIGRATION = MIGRATIONS / "001_initial.sql"


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Repository:
    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.executescript(MIGRATION.read_text(encoding="utf-8"))
        with self.write() as db:
            for table, fields in {
                "quotes": {"updated_at": "INTEGER NOT NULL DEFAULT 0"},
                "quote_revisions": {"visit_start": "TEXT", "visit_draft": "TEXT"},
                "delivery_jobs": {"remote_message_id": "INTEGER", "updated_at": "INTEGER NOT NULL DEFAULT 0"},
            }.items():
                columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for name, definition in fields.items():
                    if name not in columns:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            # Set the file format before WAL creates the first database page.
            if db.execute("PRAGMA page_count").fetchone()[0] == 0:
                db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA busy_timeout=5000")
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
                "DELETE FROM quotes WHERE expires_at<=? AND updated_at<=? AND NOT EXISTS ("
                "SELECT 1 FROM delivery_jobs WHERE quote_id=quotes.id "
                "AND status='in_flight' AND lease_until>?)",
                (now, now - 7 * 86400, now),
            )
            db.execute(
                "DELETE FROM delivery_jobs WHERE quote_id IS NULL AND released "
                "AND status IN ('sent','failed','delivery_uncertain') AND updated_at<=?",
                (now - 14 * 86400,),
            )
            db.execute("DELETE FROM processed_updates WHERE checkpointed AND received_at<=?", (now - 86400,))
