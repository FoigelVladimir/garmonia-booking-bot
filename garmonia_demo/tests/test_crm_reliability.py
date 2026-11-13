import asyncio
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from garmonia_demo.application.quotes import DEFAULT_SELECTION, Quotes
from garmonia_demo.storage.maintenance import compact_and_backup, run_maintenance_cycle
from garmonia_demo.storage.repository import Repository
from garmonia_demo.storage.sheets_crm import (
    COMPLETED, CONFIRMED, HEADERS, IN_PROGRESS, MOSCOW, NEW, REPLACED, SheetsCRM,
    archive_year, sheet_datetime,
)
from garmonia_demo.tests.test_lifecycle_maintenance import NOW, sheet_row, tab


class HumanDateTests(unittest.TestCase):
    def test_common_manual_formats_and_inherited_year(self):
        for text in ('15 ноября 2026', '15 нояб. 2026 г.', 'Сб, 15 нояб 2026',
                     '15 нояб. 26', '15.11.26', '15.11.2026', '15/11/2026',
                     '15-11-2026', '2026-11-15', '15  ноября  2026'):
            with self.subTest(text=text):
                self.assertEqual(sheet_datetime(text), datetime(2026, 11, 15, tzinfo=MOSCOW))
        self.assertEqual(sheet_datetime('15 ноября', default_year=2026).year, 2026)
        self.assertIsNone(sheet_datetime('15 ноября'))
        self.assertEqual(sheet_datetime('15 ноября 2026 г. 18:30').hour, 18)
        for value in ('31 февраля 2026', 'уточнить у гостя', '', '15.11.2026 25:00'):
            self.assertIsNone(sheet_datetime(value))

    def test_all_russian_month_names_and_native_sheet_serials(self):
        months = [('январь', 'января', 'янв'), ('февраль', 'февраля', 'фев'),
                  ('март', 'марта', 'мар'), ('апрель', 'апреля', 'апр'), ('май', 'мая'),
                  ('июнь', 'июня', 'июн'), ('июль', 'июля', 'июл'), ('август', 'августа', 'авг'),
                  ('сентябрь', 'сентября', 'сент', 'сен'), ('октябрь', 'октября', 'окт'),
                  ('ноябрь', 'ноября', 'нояб', 'ноя'), ('декабрь', 'декабря', 'дек')]
        for month, variants in enumerate(months, 1):
            for variant in variants:
                with self.subTest(variant=variant):
                    self.assertEqual(sheet_datetime(f'15 {variant} 2026').month, month)
        serial = (date(2026, 11, 15) - date(1899, 12, 30)).days
        self.assertEqual(sheet_datetime(serial), datetime(2026, 11, 15, tzinfo=MOSCOW))
        self.assertEqual(sheet_datetime(serial + 0.75), datetime(2026, 11, 15, 18, tzinfo=MOSCOW))

    def test_cottage_human_checkout_and_year_from_creation(self):
        self.assertEqual(sheet_datetime('31 декабря 2026').year, 2026)
        row = sheet_row(10, bath='15 сентября')
        row[6] = 'Баня и коттедж'
        row[12] = 'Заезд 15 сентября 2026, выезд 18 сент. 26, ночей: 3'
        self.assertEqual(archive_year(row, NOW - timedelta(days=35)), 2026)
        row[12] = 'Заезд 15 ноября 2026, ночей: 3'
        self.assertIsNone(archive_year(row, NOW - timedelta(days=35)))


class StatusCacheTests(unittest.TestCase):
    def setUp(self):
        self.crm = SheetsCRM('test', 'unused', 'Заявки')
        self.sheet = self.crm.status_sheet = Mock()
        self.sheet.get.return_value = [[10, '', NEW], [20, '', IN_PROGRESS]]
        self.clock = patch('garmonia_demo.storage.sheets_crm.time.monotonic', return_value=100)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def test_shared_all_users_cache_ttl_and_defensive_return_value(self):
        for index in range(10):
            inquiry = 10 if index % 2 else 20
            self.assertIn(inquiry, self.crm.fetch_sheet_statuses([inquiry]))
        self.sheet.get.assert_called_once_with('A2:C', value_render_option='UNFORMATTED_VALUE')
        result = self.crm.fetch_sheet_statuses([10])
        result[10] = 'mutated'
        self.assertEqual(self.crm.fetch_sheet_statuses([10]), {10: NEW})
        with patch('garmonia_demo.storage.sheets_crm.time.monotonic', return_value=146):
            self.sheet.get.return_value = [[10, '', CONFIRMED]]
            self.assertEqual(self.crm.fetch_sheet_statuses([10]), {10: CONFIRMED})
        self.assertEqual(self.sheet.get.call_count, 2)

    def test_single_flight_for_concurrent_async_callers(self):
        entered, release = threading.Event(), threading.Event()
        def read(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError('test did not release API')
            return [[10, '', NEW], [20, '', IN_PROGRESS]]
        self.sheet.get.side_effect = read
        async def concurrent():
            tasks = [asyncio.create_task(asyncio.to_thread(self.crm.fetch_sheet_statuses, [10 if index % 2 else 20]))
                     for index in range(10)]
            await asyncio.to_thread(entered.wait, 5)
            release.set()
            return await asyncio.gather(*tasks)
        self.assertEqual(len(asyncio.run(concurrent())), 10)
        self.assertEqual(self.sheet.get.call_count, 1)

    def test_stale_on_error_and_backoff_including_cold_start(self):
        self.crm.fetch_sheet_statuses([10])
        self.sheet.get.side_effect = TimeoutError('429')
        with patch('garmonia_demo.storage.sheets_crm.time.monotonic', return_value=146):
            with self.assertLogs('garmonia_demo.storage.sheets_crm', level='WARNING'):
                self.assertEqual(self.crm.fetch_sheet_statuses([10]), {10: NEW})
            for _ in range(10):
                self.assertEqual(self.crm.fetch_sheet_statuses([10]), {10: NEW})
        self.assertEqual(self.sheet.get.call_count, 2)
        self.crm._status_cache = {}
        self.crm.invalidate_statuses()
        with self.assertLogs('garmonia_demo.storage.sheets_crm', level='WARNING'):
            self.assertEqual(self.crm.fetch_sheet_statuses([10]), {})

    def test_write_through_status_new_row_and_replacement(self):
        self.crm.fetch_sheet_statuses([10])
        live = self.crm.worksheet = Mock()
        live.cell.return_value.value = NEW
        live.append_row.return_value = {'updates': {'updatedRange': "'Заявки'!A4:S4"}}
        with patch.object(self.crm, 'find_row', return_value=2):
            self.crm.set_status(10, CONFIRMED)
        self.assertEqual(self.crm.fetch_sheet_statuses([10]), {10: CONFIRMED})
        row = sheet_row(30, status=NEW)
        with patch.object(self.crm, 'find_row', side_effect=[None, 2]):
            self.crm.append(row, replaces=10)
        self.assertEqual(self.crm.fetch_sheet_statuses([10, 30]), {10: REPLACED + '30', 30: NEW})
        self.assertEqual(self.sheet.get.call_count, 1)

    def test_write_through_wins_over_an_in_flight_old_read(self):
        entered, release, written = threading.Event(), threading.Event(), threading.Event()
        def read(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError('test did not release API')
            return [[10, '', NEW]]
        self.sheet.get.side_effect = read
        self.crm.worksheet = Mock()
        self.crm.worksheet.update_cell.side_effect = lambda *args: written.set()
        with patch.object(self.crm, 'find_row', return_value=2), ThreadPoolExecutor(max_workers=2) as pool:
            read_result = pool.submit(self.crm.fetch_sheet_statuses, [10])
            self.assertTrue(entered.wait(5))
            write_result = pool.submit(self.crm.set_status, 10, CONFIRMED)
            try:
                self.assertTrue(written.wait(5))
            finally:
                release.set()
            read_result.result(timeout=5)
            write_result.result(timeout=5)
        self.assertEqual(self.crm.fetch_sheet_statuses([10]), {10: CONFIRMED})

    def test_duplicate_ids_never_return_someone_elses_status(self):
        self.sheet.get.return_value = [[10, '', NEW], [10, '', CONFIRMED], [20, '', IN_PROGRESS]]
        self.assertEqual(self.crm.fetch_sheet_statuses([10, 20]), {20: IN_PROGRESS})


class ReliableMaintenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.repo = Repository(self.folder / 'db.sqlite3')

    def test_incremental_migration_runs_full_vacuum_once_and_backup_is_restorable(self):
        old_path = self.folder / 'old.sqlite3'
        with closing(sqlite3.connect(old_path)) as db:
            db.execute('PRAGMA auto_vacuum=NONE')
            db.execute('CREATE TABLE marker (value TEXT)')
            db.execute("INSERT INTO marker VALUES ('keep')")
            db.commit()
        repo = Repository(old_path)
        statements = []
        connect = repo.connect
        @contextmanager
        def tracked():
            with connect() as db:
                db.set_trace_callback(statements.append)
                yield db
        with patch.object(repo, 'connect', tracked):
            first = compact_and_backup(repo, self.folder / 'backups', NOW.date())
            compact_and_backup(repo, self.folder / 'backups', NOW.date() + timedelta(days=1))
        self.assertEqual([query.strip().upper() for query in statements].count('VACUUM'), 1)
        self.assertEqual(sum('incremental_vacuum(2000)' in query for query in statements), 2)
        self.assertFalse(any('TRUNCATE' in query for query in statements))
        with repo.connect() as db:
            self.assertEqual(db.execute('PRAGMA auto_vacuum').fetchone()[0], 2)
            self.assertEqual(db.execute('PRAGMA busy_timeout').fetchone()[0], 5000)
        with closing(sqlite3.connect(first)) as db:
            self.assertEqual(db.execute('SELECT value FROM marker').fetchone()[0], 'keep')
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_online_backup_and_checkpoint_do_not_wait_for_open_reader(self):
        with self.repo.write() as db:
            db.execute('CREATE TABLE marker (value TEXT)')
            db.execute("INSERT INTO marker VALUES ('first')")
        with self.repo.connect() as reader:
            self.assertEqual(reader.execute('PRAGMA auto_vacuum').fetchone()[0], 2)
            reader.execute('BEGIN')
            reader.execute('SELECT * FROM marker').fetchall()
            with self.repo.write() as writer:
                writer.execute("INSERT INTO marker VALUES ('second')")
            with ThreadPoolExecutor(max_workers=1) as pool:
                backup = pool.submit(compact_and_backup, self.repo, self.folder / 'backups', NOW.date()).result(timeout=5)
            self.assertEqual(len(reader.execute('SELECT * FROM marker').fetchall()), 1)
        with closing(sqlite3.connect(backup)) as restored:
            self.assertEqual(restored.execute('SELECT count(*) FROM marker').fetchone()[0], 2)

    def test_archive_falls_back_to_database_and_reports_only_unmatched_bad_rows(self):
        q = Quotes()
        created = int(datetime(2026, 9, 1, 10, tzinfo=MOSCOW).timestamp())
        with self.repo.write() as db:
            qid = q.create(db, 42, created)
            revision = q.save(db, qid, None, DEFAULT_SELECTION, created)
            snap = {'mode': 0, 'start': '2026-09-01T18:00:00+03:00'}
            inquiry = db.execute("INSERT INTO inquiries(quote_id,quote_revision,kind,attempt_no,status,snapshot) "
                                 "VALUES(?,?,'priced',1,'delivered',?)", (qid, revision, json.dumps(snap))).lastrowid
            db.execute("INSERT INTO inquiry_events VALUES(?,1,'submitted',42,?,'{}')", (inquiry, created))
        crm = SheetsCRM('test', 'unused', 'Заявки')
        crm.worksheet = live = tab()
        crm.spreadsheet = Mock()
        crm.spreadsheet.worksheets.return_value = []
        archive = tab()
        archive.get.return_value = []
        matched = sheet_row(inquiry, bath='уточнить у гостя')
        matched[1] = ''  # Creation time is also restored from SQLite.
        unmatched = sheet_row('', bath='неизвестно')
        live.get.side_effect = [[matched, unmatched], [matched, unmatched], [unmatched[:3]]]
        with patch.object(crm, 'ensure_tab', return_value=archive):
            summary = run_maintenance_cycle(self.repo, crm, now=int(NOW.timestamp()), backup_dir=self.folder / 'backups')
        self.assertEqual(summary['sheet_rows_archived'], 1)
        self.assertEqual(len(summary['unparseable_rows']), 1)
        issue = summary['unparseable_rows'][0]
        self.assertEqual(issue['row'], 3)
        self.assertIn({'column': 'H', 'value': 'неизвестно'}, issue['cells'])
        archive.append_rows.assert_called_once()
        self.assertEqual(archive.append_rows.call_args.args[0][0][7], "'уточнить у гостя")

    def test_database_fallback_protects_future_checkout(self):
        row = sheet_row(10, bath='уточнить у гостя')
        row[6], row[12] = 'Баня и коттедж', ''
        fallback = {'created_at': datetime(2026, 9, 1, tzinfo=MOSCOW).timestamp(),
                    'snapshot': {'mode': 2, 'start': '2026-09-01T18:00:00+03:00',
                                 'cottage': {'day': '2026-11-20', 'nights': 3}}}
        report = []
        self.assertIsNone(archive_year(row, NOW-timedelta(days=35), fallback=fallback, unparseable_rows=report))
        self.assertEqual(report, [])
