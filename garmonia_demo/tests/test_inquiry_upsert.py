import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from garmonia_demo.application.inquiries import Inquiries, estimate_date, visit_date_key
from garmonia_demo.application.quotes import Quotes, DEFAULT_SELECTION
from garmonia_demo.storage.repository import Repository
from garmonia_demo.storage.sheets_crm import CONFIRMED, DECLINED


class InquiryUpsertTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Repository(Path(tmp.name) / 'db.sqlite3')
        self.quotes = Quotes()
        self.inquiries = Inquiries(self.quotes)
        self.now = int(datetime(2026, 11, 12, 10, tzinfo=self.quotes.timezone).timestamp())
        self.seq = 0

    def context(self):
        self.seq += 1
        return 0, self.seq, self.now + self.seq

    def prepare(self, day, *, chat=42, quote_id=None):
        ctx = self.context()
        with self.repo.write() as db:
            if quote_id is None:
                quote_id = self.quotes.create(db, chat, ctx[2])
                revision = None
            else:
                revision = db.execute('SELECT current_revision FROM quotes WHERE id=?', (quote_id,)).fetchone()[0]
            snap = estimate_date(self.quotes, f'{day}.11.2026 18:00', DEFAULT_SELECTION, ctx[2])
            snap.update(client_name='Иван', client_phone='+79991234567')
            revision = self.quotes.save(db, quote_id, revision, snap['selection'], ctx[2], snap['price'])
            self.inquiries.prompt(db, ctx, chat, chat, quote_id, 'contact_details',
                                  {'revision': revision, 'snapshot': snap}, 'Введите контакт')
            prompt = db.execute('SELECT * FROM inquiry_prompts ORDER BY rowid DESC LIMIT 1').fetchone()
            self.inquiries.confirm_contacts(db, ctx, prompt, json.loads(prompt['data']))
            return db.execute('SELECT * FROM inquiry_prompts ORDER BY rowid DESC LIMIT 1').fetchone()

    def send(self, prompt):
        with self.repo.write() as db:
            self.inquiries.finalize_inquiry(db, (0, 1000 + self.seq, self.now + self.seq), prompt)

    def submit(self, day, **kwargs):
        prompt = self.prepare(day, **kwargs)
        self.send(prompt)
        return prompt['quote_id']

    def rows(self):
        with self.repo.connect() as db:
            return db.execute('SELECT * FROM inquiries ORDER BY id').fetchall()

    def active(self, chat=42):
        with self.repo.connect() as db:
            return [row['id'] for row in self.inquiries.active_rows(db, chat, self.now)]

    def test_one_draft_across_quotes_and_stale_confirmation_cannot_send(self):
        old = self.prepare(14)
        with self.repo.write() as db:
            qid = self.quotes.create(db, 42, self.now)
            revision = self.quotes.save(db, qid, None, DEFAULT_SELECTION, self.now)
            snapshot = estimate_date(self.quotes, '15.11.2026 18:00', DEFAULT_SELECTION, self.now)
            self.inquiries.request_contact(db, self.context(), 42, qid, revision, snapshot, None)
            drafts = db.execute("SELECT * FROM inquiry_prompts WHERE actor_id=42 AND result_id IS NULL AND expires_at>? "
                                "AND kind IN ('client_comment','contact_details','contact_confirm')", (self.now,)).fetchall()
            self.assertEqual(len(drafts), 1)
            self.assertEqual(drafts[0]['quote_id'], qid)
            self.assertEqual(json.loads(drafts[0]['data'])['snapshot']['start'][:10], '2026-11-15')
            self.assertEqual(db.execute('SELECT count(*) FROM inquiry_prompts').fetchone()[0], 1)
        self.send(old)
        self.assertEqual(self.rows(), [])

    def test_same_date_replaces_across_quotes_with_link_and_notices(self):
        self.submit(14)
        self.submit(14)
        rows = self.rows()
        self.assertEqual([row['status'] for row in rows], ['superseded', 'queued'])
        self.assertEqual(rows[0]['replaced_by_id'], rows[1]['id'])
        self.assertEqual(self.active(), [2])
        with self.repo.connect() as db:
            payload = json.loads(db.execute("SELECT payload FROM delivery_jobs WHERE method='appendSheetRow' ORDER BY id DESC LIMIT 1").fetchone()[0])
            messages = [json.loads(row[0])['text'] for row in db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage'")]
        self.assertEqual(payload['replaces'], 1)
        self.assertIn('Обновление расчёта на 14.11.2026 (замена заявки #1)', payload['row'][18])
        self.assertTrue(any('Обновление расчёта на 14.11.2026' in msg for msg in messages))

    def test_distinct_dates_share_one_quote_without_replacement(self):
        qid = self.submit(14)
        self.submit(15, quote_id=qid)
        self.assertEqual(self.active(), [1, 2])
        self.assertTrue(all(row['replaced_by_id'] is None for row in self.rows()))
        Repository(self.repo.path)  # Restart must not recreate the obsolete unique-per-quote index.
        self.assertEqual(self.active(), [1, 2])

    def test_fourth_date_evicts_oldest_created_not_lowest_visit_date(self):
        for day in (21, 14, 15, 28):
            self.submit(day)
        rows = self.rows()
        self.assertEqual(self.active(), [2, 3, 4])
        self.assertEqual(rows[0]['status'], 'superseded')
        self.assertEqual(rows[0]['replaced_by_id'], 4)
        self.assertIn('самый ранний расчёт на 21.11.2026', json.loads(rows[3]['snapshot'])['update_notice'])

    def test_fifo_uses_creation_time_before_id(self):
        for day in (14, 15, 21):
            self.submit(day)
        with self.repo.write() as db:
            db.execute('UPDATE inquiries SET created_at=? WHERE id=3', (self.now - 10,))
        self.submit(28)
        self.assertEqual(self.active(), [1, 2, 4])
        self.assertEqual(self.rows()[2]['replaced_by_id'], 4)

    def test_same_date_at_full_quota_does_not_evict_another_date(self):
        for day in (14, 15, 21, 21):
            self.submit(day)
        self.assertEqual(self.active(), [1, 2, 4])
        self.assertEqual(self.rows()[2]['replaced_by_id'], 4)

    def test_confirmed_and_declined_sheet_statuses_free_slots(self):
        for status in (CONFIRMED, DECLINED):
            with self.subTest(status=status):
                # A different user for each case avoids interaction between fixtures.
                chat = 100 if status == CONFIRMED else 101
                for day in (14, 15, 21):
                    self.submit(day, chat=chat)
                first = self.active(chat)[0]
                prompt = self.prepare(28, chat=chat)
                with self.repo.write() as db:
                    callback = {'data': 'i:token:confirm_contact', 'from': {'id': chat},
                                'message': {'chat': {'id': chat}}}
                    self.inquiries.refresh_submission_statuses(db, self.context(), callback, {first: status})
                self.send(prompt)
                self.assertEqual(len(self.active(chat)), 3)
                with self.repo.connect() as db:
                    first_row = db.execute('SELECT * FROM inquiries WHERE id=?', (first,)).fetchone()
                self.assertIsNone(first_row['replaced_by_id'])
                self.assertNotEqual(first_row['status'], 'superseded')

    def test_cancelled_slot_and_users_are_independent(self):
        for day in (14, 15, 21):
            self.submit(day)
        self.submit(14, chat=43)
        with self.repo.write() as db:
            db.execute("UPDATE inquiries SET status='cancelled' WHERE id=1")
        self.submit(28)
        self.assertEqual(self.active(), [2, 3, 5])
        self.assertEqual(self.active(43), [4])

    def test_double_confirm_on_separate_connections_is_idempotent(self):
        prompt = self.prepare(14)
        barrier = threading.Barrier(2)
        def submit():
            barrier.wait(timeout=10)
            self.send(prompt)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(submit) for _ in range(2)]
            for future in futures:
                future.result(timeout=20)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.active(), [1])

    def test_concurrent_new_dates_never_exceed_quota(self):
        for day in (14, 15, 21):
            self.submit(day)
        prompts = [self.prepare(day) for day in (27, 28)]
        barrier = threading.Barrier(2)
        def submit(prompt):
            barrier.wait(timeout=10)
            self.send(prompt)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(submit, prompt) for prompt in prompts]
            for future in futures:
                future.result(timeout=20)
        self.assertEqual(len(self.active()), 3)
        self.assertEqual(len(self.rows()), 4)  # Second submission requires renewed consent to a different eviction.

    def test_failed_submission_rolls_back_replacement_and_outbox(self):
        self.submit(14)
        prompt = self.prepare(14)
        with patch.object(self.inquiries, 'record_submission', side_effect=RuntimeError('rollback')):
            with self.assertRaisesRegex(RuntimeError, 'rollback'):
                self.send(prompt)
        self.assertEqual(self.active(), [1])
        self.assertEqual(len(self.rows()), 1)
        self.assertIsNone(self.rows()[0]['replaced_by_id'])
        self.send(prompt)
        self.assertEqual(self.active(), [2])

    def test_upgrade_from_previous_schema_preserves_requests(self):
        self.submit(14)
        with self.repo.write() as db:
            db.execute('DROP INDEX inquiries_created')
            for column in ('visit_date_key', 'replaced_by_id', 'created_at'):
                db.execute(f'ALTER TABLE inquiries DROP COLUMN {column}')
            db.execute("CREATE UNIQUE INDEX one_active_inquiry ON inquiries(quote_id) "
                       "WHERE status IN ('queued','delivered','in_review','needs_details','proposal_ready')")
        Repository(self.repo.path)
        self.assertEqual(self.rows()[0]['visit_date_key'], '2026-11-14')
        self.assertEqual(self.active(), [1])
        self.submit(15, quote_id=self.rows()[0]['quote_id'])
        self.assertEqual(self.active(), [1, 2])

    def test_canonical_dates_and_migration_preserve_existing_rows(self):
        snapshot = {'simple_visit': {'mode': 2, 'bath_day': '2026-11-21', 'cottage_day': '2026-11-20'}}
        self.assertEqual(visit_date_key(snapshot), '2026-11-21')
        snapshot['simple_visit']['mode'] = 1
        self.assertEqual(visit_date_key(snapshot), '2026-11-20')
        self.assertEqual(visit_date_key({'mode': 1, 'cottage': {'day': '2026-11-20'}, 'price': {'reasons': []}}), '2026-11-20')
        self.submit(14)
        with self.repo.write() as db:
            db.execute('UPDATE inquiries SET visit_date_key=NULL,created_at=NULL')
        Repository(self.repo.path)
        row = self.rows()[0]
        self.assertEqual(row['visit_date_key'], '2026-11-14')
        self.assertGreater(row['created_at'], 0)
        with self.repo.connect() as db:
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
