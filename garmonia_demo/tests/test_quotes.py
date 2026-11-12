import tempfile
import unittest
from pathlib import Path

from garmonia_demo.application.quotes import Quotes
from garmonia_demo.storage.repository import Repository


class QuoteTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "quotes.sqlite3"
        self.repo = Repository(self.path)
        self.quotes = Quotes()
        self.now = 1794400000

    def bind(self, db, token, message):
        db.execute("UPDATE sessions SET message_id=? WHERE token=?", (message, token))

    def test_restart_reopens_snapshot_and_shares_stored_price(self):
        with self.repo.write() as db:
            _, token = self.quotes.open(db, 42, self.now)
            self.bind(db, token, 1)
            _, (_, changed) = self.quotes.action(db, 42, 1, token, "more", self.now)
            self.bind(db, changed, 2)
            self.quotes.action(db, 42, 2, changed, "save", self.now)

        reopened = Repository(self.path)
        with reopened.write() as db:
            screen, token = self.quotes.open(db, 42, self.now + 1000)
            self.assertIn("Взрослых: 6", screen["text"])
            self.bind(db, token, 4)
            _, (share, _) = self.quotes.action(db, 42, 4, token, "share", self.now + 1000)
            self.assertTrue(share["text"].startswith("🌿 Гармония · расчёт №"))
            self.assertIn("9 000 ₽", share["text"])

    def test_auth_replay_and_stale_cross_message_save(self):
        with self.repo.write() as db:
            _, first = self.quotes.open(db, 42, self.now)
            _, second = self.quotes.open(db, 42, self.now)
            self.bind(db, first, 1)
            self.bind(db, second, 2)
            bad_owner, _ = self.quotes.action(db, 43, 1, first, "save", self.now)
            bad_message, _ = self.quotes.action(db, 42, 2, first, "save", self.now)
            self.assertIn("недоступен", bad_owner)
            self.assertEqual(bad_owner, bad_message)
            saved, _ = self.quotes.action(db, 42, 1, first, "save", self.now)
            replayed, outbound = self.quotes.action(db, 42, 1, first, "save", self.now)
            self.assertEqual(replayed, saved)
            self.assertIsNone(outbound)
            stale, _ = self.quotes.action(db, 42, 2, second, "save", self.now)
            self.assertIn("изменился", stale)
            self.assertEqual(db.execute("SELECT count(*) FROM quote_revisions").fetchone()[0], 1)

    def test_quote_expires_at_boundary_and_cascades(self):
        with self.repo.write() as db:
            _, token = self.quotes.open(db, 42, self.now)
            self.bind(db, token, 1)
            self.quotes.action(db, 42, 1, token, "save", self.now)
        boundary = self.now + self.quotes.retention
        with self.repo.write() as db:
            expired, _ = self.quotes.action(db, 42, 1, token, "share", boundary)
            self.assertIn("недоступен", expired)
        self.repo.purge(boundary)
        with self.repo.connect() as db:
            for table in ("quotes", "quote_revisions", "sessions", "operations"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
