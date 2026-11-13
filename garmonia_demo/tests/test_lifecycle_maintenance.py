import asyncio
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from garmonia_demo.application.quotes import DEFAULT_SELECTION, Quotes
from garmonia_demo.storage.maintenance import ANONYMIZED, DAY, maintenance_loop, run_maintenance_cycle
from garmonia_demo.storage.repository import Repository, encode
from garmonia_demo.storage.sheets_crm import (
    APPLICATION_HEADERS, CHECK, COMPLETED, CONFIRMED, HEADERS, MOSCOW, NEW, STATUSES, SheetsCRM,
)


NOW = datetime(2026, 11, 12, 12, tzinfo=MOSCOW)


def sheet_row(number, *, status=COMPLETED, bath="01.09.2026 в 18:00", notes="Предупредить о заезде"):
    return [number, "01.09.2026 в 10:00", status, "Анна", "+79990000000", "@guest", "Только баня",
            bath, 3, 4, "", "", "Не выбран", "", "", 9000, 3000, 0, "", notes]


def tab():
    return Mock(id=12, col_count=20, row_count=1000)


class SheetLifecycleTests(unittest.TestCase):
    def test_invalid_archive_dates_are_reported_and_rows_preserved(self):
        crm = SheetsCRM("test", "unused", "Заявки")
        crm.worksheet = sheet = tab()
        crm.spreadsheet = Mock()
        rows = [sheet_row(10, bath="32.11.2026"), sheet_row(11)]
        rows[1][1] = "15 ноября 2026"
        sheet.get.side_effect = [rows, rows, [row[:3] for row in rows]]
        invalid = []
        self.assertEqual(crm.archive_completed_sheet_rows(now=NOW, invalid_dates=invalid),
                         (0, {10: 2, 11: 3}))
        self.assertEqual(invalid, [
            {"inquiry_id": 10, "fields": ["bath_date"]},
            {"inquiry_id": 11, "fields": ["created_at"]},
        ])
        crm.spreadsheet.batch_update.assert_not_called()

    def test_status_cache_expires_filters_ids_and_retries_failed_refresh(self):
        crm = SheetsCRM("test", "unused", "Заявки")
        crm.status_sheet = sheet = Mock()
        sheet.get.return_value = [[10, "", NEW], [11, "", CONFIRMED], [12, "", CHECK]]
        with patch("garmonia_demo.storage.sheets_crm.time.monotonic") as clock:
            clock.return_value = 100
            self.assertEqual(crm.fetch_sheet_statuses([10]), {10: NEW})
            self.assertEqual(crm.fetch_sheet_statuses([11, 12]), {11: CONFIRMED})
            self.assertEqual(sheet.get.call_count, 1)
            clock.return_value = 130
            sheet.get.side_effect = TimeoutError
            with self.assertRaises(TimeoutError):
                crm.fetch_sheet_statuses([10])
            sheet.get.side_effect = None
            sheet.get.return_value = [[10, "", CONFIRMED]]
            self.assertEqual(crm.fetch_sheet_statuses([10]), {10: CONFIRMED})
            self.assertEqual(sheet.get.call_count, 3)
            crm.invalidate_status_cache()
            self.assertEqual(crm.fetch_sheet_statuses([10]), {10: CONFIRMED})
            self.assertEqual(sheet.get.call_count, 4)

    def test_migrate_header_append_only_bot_columns_and_find_id_after_shift(self):
        crm = SheetsCRM("test", "unused", "Заявки")
        crm.spreadsheet = Mock()
        sheet = crm.spreadsheet.worksheet.return_value = tab()
        sheet.row_values.return_value = APPLICATION_HEADERS
        sheet.col_values.side_effect = [[HEADERS[0], "42"], [HEADERS[0], "70", "", " 42 "]]
        sheet.append_row.return_value = {"updates": {"updatedRange": "'Заявки'!A3:S3"}}

        data = sheet_row(70)
        self.assertEqual(crm.append_inquiry_row(data), 3)
        sheet.update.assert_called_once_with(values=[[HEADERS[-1]]], range_name="T1", value_input_option="RAW")
        sheet.freeze.assert_called_once_with(rows=1)
        self.assertEqual(sheet.format.call_args.args[0], "A1:T1")
        self.assertEqual(sheet.add_validation.call_args.args[0], "C2:C1000")
        self.assertEqual(sheet.add_validation.call_args.args[2], STATUSES)
        sheet.append_row.assert_called_once_with(data[:19], value_input_option="USER_ENTERED",
                                                 table_range="A1:S1", insert_data_option="INSERT_ROWS")
        self.assertEqual(crm.update_sheet_status(42, COMPLETED), 4)
        sheet.update_cell.assert_called_once_with(4, 3, COMPLETED)
        self.assertIsNone(crm._statuses)

    def test_archive_preserves_notes_and_future_visits_and_deletes_bottom_up(self):
        crm = SheetsCRM("test", "unused", "Заявки")
        crm.worksheet = live = tab()
        archive = tab()
        archive.row_values.return_value = []
        archive.get.return_value = []
        crm.spreadsheet = book = Mock()
        book.worksheet.return_value = archive
        future = sheet_row(15, status=CONFIRMED, bath="20.11.2026 в 18:00")
        future_checkout = sheet_row(16)
        future_checkout[6:8] = ["Только коттедж", "Не выбрана"]
        future_checkout[12] = "Заезд 2026-10-01, выезд 2026-11-14, ночей: 30, гостей: 4"
        first, last = sheet_row(10), sheet_row(18, status=NEW)
        last[19] = "=формула"
        rows = [first, future, future_checkout, last]
        # Staff reordered the live rows after the copy.
        live.get.side_effect = [rows, [last, future, future_checkout, first],
                                [future[:3], future_checkout[:3]]]

        self.assertEqual(crm.archive_completed_sheet_rows(now=NOW), (2, {15: 2, 16: 3}))
        book.worksheet.assert_called_once_with("Архив 2026")
        archive.update.assert_called_once_with(values=[HEADERS], range_name="A1:T1", value_input_option="RAW")
        archive.freeze.assert_called_once_with(rows=1)
        self.assertEqual([row[19] for row in archive.append_rows.call_args.args[0]],
                         ["'" + first[19], "'=формула"])
        requests = book.batch_update.call_args.args[0]["requests"]
        self.assertEqual([item["deleteDimension"]["range"]["startIndex"] for item in requests[:2]], [4, 1])

    def test_lost_append_reply_is_retryable_and_changed_notes_are_not_deleted(self):
        crm = SheetsCRM("test", "unused", "Заявки")
        crm.worksheet = live = tab()
        archive = tab()
        archive.row_values.return_value = HEADERS
        crm.spreadsheet = book = Mock()
        book.worksheet.return_value = archive
        row = sheet_row(10)
        live.get.return_value = [row]
        archive.get.return_value = []
        archive.append_rows.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            crm.archive_completed_sheet_rows(now=NOW)
        book.batch_update.assert_not_called()

        archive.append_rows.reset_mock()
        archive.get.return_value = [row]  # The timed-out copy had in fact succeeded.
        changed = row[:19] + ["Администратор обновил заметку"]
        live.get.side_effect = [[row], [changed], [changed[:3]]]
        self.assertEqual(crm.archive_completed_sheet_rows(now=NOW), (0, {10: 2}))
        archive.append_rows.assert_not_called()
        book.batch_update.assert_not_called()
        live.get.side_effect = [[row], [row], []]
        self.assertEqual(crm.archive_completed_sheet_rows(now=NOW), (1, {}))
        archive.append_rows.assert_not_called()


    def test_scrub_archive_preserves_recent_future_and_pending_visits(self):
        crm = SheetsCRM("test", "unused", "Заявки")
        crm.spreadsheet = Mock()
        archive = tab()
        archive.title = "Архив 2026"
        archive.row_values.return_value = HEADERS
        other = tab()
        other.title = "Заявки"
        crm.spreadsheet.worksheets.return_value = [archive, other]
        cleaned = sheet_row(14, notes="")
        cleaned[3:6] = ["", "", ""]
        archive.get.return_value = [sheet_row(10), sheet_row(11, bath="01.10.2026 в 18:00"),
                                    sheet_row(12), sheet_row(13, bath="неизвестно"), cleaned]
        crm.scrub_archives(now=NOW, excluded_ids={12})
        archive.batch_clear.assert_called_once_with(["D2:F2", "S2:T2"])
        other.batch_clear.assert_not_called()


class SQLiteLifecycleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = Repository(self.root / "inquiries.db")
        self.now = int(NOW.timestamp())
        self.quotes = Quotes()

    def add_inquiry(self, db, chat, snapshot, *, row_index=5):
        created = self.now - 70 * DAY
        quote = self.quotes.create(db, chat, created)
        rev = self.quotes.save(db, quote, None, DEFAULT_SELECTION, created)
        inquiry = db.execute(
            "INSERT INTO inquiries(quote_id,quote_revision,kind,attempt_no,status,snapshot) "
            "VALUES(?,?,'priced',1,'delivered',?)", (quote, rev, encode(snapshot)),
        ).lastrowid
        db.execute("INSERT INTO inquiry_events VALUES(?,1,'submitted',?,?,?)",
                   (inquiry, chat, created, "{}"))
        job = db.execute(
            "INSERT INTO delivery_jobs(epoch,update_id,quote_id,method,payload,status,updated_at,remote_message_id) "
            "VALUES(0,?,?,'appendSheetRow',?,'sent',?,?)",
            (chat, quote, encode({"row": sheet_row(inquiry)[:19]}), created, row_index),
        ).lastrowid
        db.execute("INSERT INTO inquiry_cards(inquiry_id,job_id) VALUES(?,?)", (inquiry, job))
        return inquiry, job, quote

    def test_expire_only_inactive_simple_drafts(self):
        with self.repo.write() as db:
            db.executemany(
                "INSERT INTO simple_bookings (chat_id,token,version,step,data,status,updated_at) "
                "VALUES(?,'token',0,'category','{}',?,?)",
                [(1, "active", self.now - 8 * DAY), (2, "paused", self.now - 8 * DAY),
                 (3, "cancelled", self.now - 8 * DAY), (4, "submitted", self.now - 8 * DAY),
                 (5, "active", self.now - 2 * DAY)],
            )
        result = run_maintenance_cycle(self.repo, now=self.now, backup_dir=self.root / "backups")
        self.assertEqual(result["drafts_deleted"], 3)
        with self.repo.connect() as db:
            self.assertEqual([row[0] for row in db.execute("SELECT chat_id FROM simple_bookings ORDER BY chat_id")],
                             [4, 5])

    def test_purge_anonymize_keep_financial_fields_and_rotate_hot_backups(self):
        snapshot = {"client_name": "Анна", "client_phone": "+79990000000", "note": "Контакты гостя",
                    "start": "2026-08-01T16:00:00+03:00", "hours": 4, "selection": [0, 4, 0, 0, 0],
                    "cottage": {"day": "2026-08-01", "nights": 2, "guests": 4},
                    "price": {"tot": 1050000}}
        with self.repo.write() as db:
            old, card_job, old_quote = self.add_inquiry(db, 42, snapshot)
            future, _, _ = self.add_inquiry(db, 43, {**snapshot, "cottage": {"day": "2026-11-15", "nights": 2}})
            draft = self.quotes.create(db, 44, self.now - 8 * DAY)
            db.execute("INSERT INTO delivery_jobs(epoch,update_id,method,payload,status,updated_at) "
                       "VALUES(0,2,'sendMessage','{}','sent',?)", (self.now - 15 * DAY,))
            prompt_job = db.execute("INSERT INTO delivery_jobs(epoch,update_id,quote_id,method,payload) "
                                    "VALUES(0,3,?,'sendMessage','{}')", (old_quote,)).lastrowid
            db.execute("INSERT INTO inquiry_prompts(token,job_id,quote_id,actor_id,chat_id,kind,data,expires_at,updated_at) "
                       "VALUES('old',?,?,42,42,'contact_confirm','{}',?,?)",
                       (prompt_job, old_quote, self.now - 7 * DAY, self.now - 8 * DAY))
        self.repo.purge(self.now)  # The hourly expiry path must not cascade through submitted requests.
        backups = self.root / "backups"
        backups.mkdir()
        for age in range(1, 9):
            (backups / f"garmonia_{NOW.date() - timedelta(days=age)}.db").touch()
        result = run_maintenance_cycle(self.repo, now=self.now, backup_dir=backups)
        self.assertEqual((result["drafts_deleted"], result["jobs_deleted"], result["inquiries_anonymized"]),
                         (2, 1, 1))
        self.assertEqual(len(list(backups.glob("*.db"))), 7)
        with closing(sqlite3.connect(result["backup_path"])) as db:
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")
            saved, at = db.execute("SELECT snapshot,anonymized_at FROM inquiries WHERE id=?", (old,)).fetchone()
            self.assertEqual(at, self.now)
            redacted = json.loads(saved)
            self.assertEqual(redacted, {**snapshot, "client_name": ANONYMIZED, "client_phone": "",
                                        "note": "", "pii_anonymized": True})
            self.assertEqual(json.loads(db.execute("SELECT snapshot FROM inquiries WHERE id=?", (future,)).fetchone()[0])
                             ["client_name"], "Анна")
            self.assertIsNone(db.execute("SELECT 1 FROM quotes WHERE id=?", (draft,)).fetchone())
            payload = json.loads(db.execute("SELECT payload FROM delivery_jobs WHERE id=?", (card_job,)).fetchone()[0])
            self.assertEqual(payload["row"][3:6], [ANONYMIZED, "", ""])
        repeated = run_maintenance_cycle(self.repo, now=self.now, backup_dir=backups)
        self.assertEqual(repeated["inquiries_anonymized"], 0)

    def test_cycle_resyncs_card_row_cache_and_excludes_pending_status_updates(self):
        snapshot = {"client_name": "Анна", "client_phone": "+79990000000",
                    "start": "2026-11-16T18:00:00+03:00"}
        with self.repo.write() as db:
            inquiry, job, _ = self.add_inquiry(db, 42, snapshot)
            _, archived_job, _ = self.add_inquiry(db, 43, snapshot)
            db.execute("INSERT INTO delivery_jobs(epoch,update_id,method,payload) VALUES(0,55,'updateSheetStatus',?)",
                       (encode({"inquiry_id": inquiry, "status": CONFIRMED}),))
        crm = Mock()
        crm.archive_completed_sheet_rows.return_value = (1, {inquiry: 2})
        result = run_maintenance_cycle(self.repo, crm, now=self.now, backup_dir=self.root / "backups")
        self.assertEqual(result["sheet_rows_archived"], 1)
        crm.archive_completed_sheet_rows.assert_called_once_with(now=NOW, pending_ids={inquiry}, invalid_dates=[])
        crm.scrub_archives.assert_called_once_with(now=NOW, excluded_ids={inquiry})
        with self.repo.connect() as db:
            indices = db.execute("SELECT remote_message_id FROM delivery_jobs WHERE id IN (?,?) ORDER BY id",
                                 (job, archived_job)).fetchall()
        self.assertEqual([row[0] for row in indices], [2, None])

    def test_scheduler_runs_maintenance_off_the_event_loop_thread(self):
        stop = threading.Event()
        loop_thread = threading.get_ident()
        ran = []

        def cycle(*args):
            ran.append(threading.get_ident())
            stop.set()
            return {}

        with patch("garmonia_demo.storage.maintenance.run_maintenance_cycle", side_effect=cycle):
            asyncio.run(maintenance_loop(self.repo, None, stop))
        self.assertEqual(len(ran), 1)
        self.assertNotEqual(ran[0], loop_thread)
