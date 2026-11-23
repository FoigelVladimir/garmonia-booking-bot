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

    def test_quote_expires_at_boundary_and_cascades(self):
        with self.repo.write() as db:
            quote_id = self.quotes.create(db, 42, self.now)
            selection = [0, 5, 0, 0, 0]
            revision = self.quotes.save(db, quote_id, None, selection, self.now)
            self.quotes.create_session(db, 42, quote_id, revision, selection)
        boundary = self.now + self.quotes.retention
        self.repo.purge(boundary)
        with self.repo.connect() as db:
            for table in ("quotes", "quote_revisions", "sessions"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
