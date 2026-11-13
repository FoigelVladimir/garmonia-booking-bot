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
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(MIGRATION.read_text(encoding="utf-8"))
            self.initialize_inquiry_statuses(db)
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
            self.initialize_inquiry_upsert(db)
            self.initialize_lifecycle(db)
            db.executescript((MIGRATIONS / "002_bookings.sql").read_text(encoding="utf-8"))

    @staticmethod
    def initialize_inquiry_statuses(db):
        """Extend the existing CHECK constraint without losing IDs, relations or audit history."""
        schema = db.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name='inquiries'").fetchone()[0]
        if "'no_answer'" in schema:
            return
        indexes = [row[0] for row in db.execute("SELECT sql FROM sqlite_schema WHERE tbl_name='inquiries' "
                                               "AND type IN ('index','trigger') AND sql IS NOT NULL")]
        sequence = db.execute("SELECT seq FROM sqlite_sequence WHERE name='inquiries'").fetchone()
        columns = ','.join('"' + row['name'].replace('"', '""') + '"' for row in db.execute('PRAGMA table_info(inquiries)'))
        upgraded = schema.replace('inquiries', 'inquiries_status_upgrade', 1).replace(
            "'proposal_ready'", "'proposal_ready','no_answer'", 1)
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute(upgraded)
            db.execute(f"INSERT INTO inquiries_status_upgrade({columns}) SELECT {columns} FROM inquiries")
            db.execute("DROP TABLE inquiries")
            db.execute("ALTER TABLE inquiries_status_upgrade RENAME TO inquiries")
            if sequence:
                db.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='inquiries'", (sequence[0],))
            for sql in indexes:
                db.execute(sql)
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("Inquiry status migration would break a reference")
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.execute("PRAGMA foreign_keys=ON")

    @staticmethod
    def initialize_inquiry_upsert(db):
        db.execute("BEGIN IMMEDIATE")
        try:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(inquiries)")}
            for column, declaration in (("visit_date_key", "TEXT"), ("replaced_by_id", "INTEGER REFERENCES inquiries(id) ON DELETE SET NULL"),
                                        ("created_at", "INTEGER")):
                if column not in columns:
                    db.execute(f"ALTER TABLE inquiries ADD COLUMN {column} {declaration}")
            db.execute("UPDATE inquiries SET created_at=coalesce((SELECT created_at FROM inquiry_events "
                       "WHERE inquiry_id=inquiries.id AND version=1),0) WHERE created_at IS NULL")
            db.execute("UPDATE inquiries SET visit_date_key=coalesce("
                       "CASE WHEN json_extract(snapshot,'$.simple_visit.mode')=1 "
                       "THEN json_extract(snapshot,'$.simple_visit.cottage_day') "
                       "ELSE json_extract(snapshot,'$.simple_visit.bath_day') END,"
                       "CASE WHEN json_extract(snapshot,'$.mode')=1 OR json_extract(snapshot,'$.product')='cottage' "
                       "OR json_extract(snapshot,'$.price.reasons[0]')='cottage' "
                       "THEN json_extract(snapshot,'$.cottage.day') END,substr(json_extract(snapshot,'$.start'),1,10)) "
                       "WHERE visit_date_key IS NULL")
            # Multiple visit dates may share one calculator/quote.
            db.execute("DROP INDEX IF EXISTS one_active_inquiry")
            db.execute("CREATE INDEX IF NOT EXISTS inquiries_created ON inquiries(created_at,id)")
            db.commit()
        except BaseException:
            db.rollback()
            raise

    @staticmethod
    def initialize_lifecycle(db):
        db.execute("BEGIN IMMEDIATE")
        try:
            for table in ("quotes", "delivery_jobs", "inquiry_prompts", "inquiries", "simple_bookings"):
                column = "anonymized_at" if table == "inquiries" else "updated_at"
                if column not in {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} INTEGER")
            db.execute("UPDATE quotes SET updated_at=coalesce((SELECT max(created_at) FROM quote_revisions "
                       "WHERE quote_id=quotes.id),created_at) WHERE updated_at IS NULL")
            db.execute("UPDATE delivery_jobs SET updated_at=coalesce(CASE WHEN status='sent' THEN lease_until END,"
                       "(SELECT received_at FROM processed_updates WHERE epoch=delivery_jobs.epoch "
                       "AND update_id=delivery_jobs.update_id),unixepoch()) "
                       "WHERE updated_at IS NULL")
            db.execute("UPDATE inquiry_prompts SET updated_at=min(coalesce((SELECT updated_at FROM delivery_jobs "
                       "WHERE id=inquiry_prompts.job_id),expires_at),expires_at) WHERE updated_at IS NULL")
            db.execute("UPDATE simple_bookings SET updated_at=unixepoch() WHERE updated_at IS NULL")
            for table, fields, timestamp in (
                ("quotes", "current_revision", "NEW.created_at"),
                ("delivery_jobs", "status", "unixepoch()"),
                ("inquiry_prompts", "kind,data,job_id,token,expires_at", "unixepoch()"),
                ("simple_bookings", "version", "unixepoch()"),
            ):
                triggers = [("INSERT", "created", "NEW.updated_at IS NULL", timestamp)]
                if table in ("inquiry_prompts", "simple_bookings"):
                    triggers.append((f"UPDATE OF {fields}", "touched", "NEW.updated_at IS OLD.updated_at", "unixepoch()"))
                for event, suffix, condition, stamp in triggers:
                    db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_{suffix} AFTER {event} ON {table} "
                               f"WHEN {condition} BEGIN UPDATE {table} SET updated_at={stamp} "
                               "WHERE rowid=NEW.rowid; END")
            db.commit()
        except BaseException:
            db.rollback()
            raise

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

    def sheet_write(self):
        return self.sidecar_lock("sheet")

    @contextmanager
    def sidecar_lock(self, name):
        # Serialize bot/CLI operations without holding a lock on the live DB across HTTP.
        db = sqlite3.connect(str(Path(self.path).resolve()) + f".{name}-lock.sqlite3", timeout=15, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield
        finally:
            db.close()

    def purge(self, now):
        with self.write() as db:
            db.execute(
                "DELETE FROM quotes WHERE expires_at <= ? AND updated_at<=? AND NOT EXISTS ("
                "SELECT 1 FROM inquiries WHERE quote_id=quotes.id) AND NOT EXISTS ("
                "SELECT 1 FROM delivery_jobs WHERE quote_id=quotes.id "
                "AND ((status='in_flight' AND lease_until>?) OR "
                "(method IN ('appendSheetRow','updateSheetStatus') AND status IN ('ready','in_flight'))))",
                (now, now - 7 * 86400, now),
            )
            db.execute(
                "DELETE FROM delivery_jobs WHERE status='sent' AND quote_id IS NULL AND updated_at<=? "
                "AND NOT EXISTS (SELECT 1 FROM inquiry_cards WHERE job_id=delivery_jobs.id) "
                "AND NOT EXISTS (SELECT 1 FROM inquiry_prompts WHERE job_id=delivery_jobs.id) "
                "AND EXISTS (SELECT 1 FROM processed_updates p WHERE p.epoch=delivery_jobs.epoch "
                "AND p.update_id=delivery_jobs.update_id AND p.checkpointed AND p.received_at<=?)",
                (now - 14 * 86400, now - 14 * 86400),
            )
            db.execute(
                "DELETE FROM processed_updates WHERE checkpointed AND received_at<=?", (now - 86400,),
            )
