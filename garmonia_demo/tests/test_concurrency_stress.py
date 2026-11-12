import asyncio
import gc
import json
import re
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

from garmonia_demo.application.inquiries import Inquiries
from garmonia_demo.application.quotes import Quotes
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.storage.repository import Repository
from garmonia_demo.storage.sheets_crm import (
    HEADERS, IN_PROGRESS, MOSCOW, NEW, REPLACED, MemoryCRM, replacement_status,
)
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.telegram.polling import Poller
from garmonia_demo.telegram.widget_adapter import WidgetAdapter


class SlowGSpreadMock(MemoryCRM):
    """Thread-safe and async-safe mock of gspread with realistic network latency."""

    def __init__(self, append_delay=0.0, fetch_delay=0.0):
        super().__init__()
        self.append_delay = append_delay
        self.fetch_delay = fetch_delay

    def append(self, row, replaces=None, *, diagnostic=False):
        if self.append_delay > 0:
            time.sleep(self.append_delay)
        return super().append(row, replaces, diagnostic=diagnostic)

    def set_status(self, inquiry_id, status):
        if self.append_delay > 0:
            time.sleep(self.append_delay)
        return super().set_status(inquiry_id, status)

    def fetch_sheet_statuses(self, inquiry_ids):
        if self.fetch_delay > 0:
            time.sleep(self.fetch_delay)
        return super().fetch_sheet_statuses(inquiry_ids)


class FlakyTimeoutCRM(SlowGSpreadMock):
    """Simulates transient timeout after row was appended to worksheet on attempt #1."""

    def __init__(self, append_delay=0.0):
        super().__init__(append_delay=append_delay)
        self.failed_once = False

    def append(self, row, replaces=None, *, diagnostic=False):
        index = super().append(row, replaces, diagnostic=diagnostic)
        if not self.failed_once:
            self.failed_once = True
            raise TimeoutError("Simulated network timeout from Google Sheets API after append")
        return index


class ConcurrencyStressTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = Path(self.directory.name) / "stress.sqlite3"
        self.repo = Repository(self.db_path)
        self.quotes = Quotes()
        self.clock_val = int(datetime(2026, 11, 11, 11, 0, tzinfo=MOSCOW).timestamp())
        self._update_counter = 5000
        self._lock = threading.Lock()
        self.telegram_calls = []

    def tearDown(self):
        gc.collect()
        self.directory.cleanup()

    def next_update_id(self):
        with self._lock:
            self._update_counter += 1
            return self._update_counter

    def call_mock(self, method, payload, **kwargs):
        with self._lock:
            self._update_counter += 1
            msg_id = self._update_counter
            self.telegram_calls.append((method, payload, msg_id))
            return {"message_id": msg_id}

    async def _setup_user_widget(self, poller, worker, user_id):
        uid = self.next_update_id()
        chat = {"id": user_id, "type": "private"}
        actor = {"id": user_id, "username": f"user_{user_id}"}
        await poller.process_async(0, {
            "update_id": uid,
            "message": {"chat": chat, "from": actor, "text": "/start"},
        })
        while await worker.send_one_async():
            pass

        for _ in range(100):
            with self.repo.connect() as db:
                ws = db.execute(
                    "SELECT s.token, s.message_id, w.state_revision, s.selection "
                    "FROM sessions s JOIN widget_sessions w USING(token) "
                    "WHERE s.chat_id=? AND s.message_id IS NOT NULL ORDER BY s.rowid DESC LIMIT 1",
                    (user_id,),
                ).fetchone()
            if ws:
                return ws
            await asyncio.sleep(0.01)
        raise RuntimeError(f"sendWidget never finished for user {user_id}")

    async def _submit_user_funnel(self, poller, worker, user_id, phone_override=None, new_widget=True):
        if new_widget:
            ws = await self._setup_user_widget(poller, worker, user_id)
        else:
            with self.repo.connect() as db:
                ws = db.execute(
                    "SELECT s.token, s.message_id, w.state_revision, s.selection "
                    "FROM sessions s JOIN widget_sessions w USING(token) "
                    "WHERE s.chat_id=? AND s.message_id IS NOT NULL ORDER BY s.rowid DESC LIMIT 1",
                    (user_id,),
                ).fetchone()

        revision = ws["state_revision"]
        message_id = ws["message_id"]

        with self._lock:
            send_widget = next(p for m, p, _ in reversed(self.telegram_calls)
                               if m == "sendWidget" and p["chat_id"] == user_id)
        state = json.loads(send_widget["chat_data"])
        draft = state["d"].copy()
        draft[4] = user_id % 4
        bits = draft[0] | draft[10] << 2 | draft[11] << 5 | draft[12] << 7 | (draft[13] - 3) << 8
        nonce = f"N{self.next_update_id()}"
        tail = "|".join(map(str, [nonce, revision, *draft[1:10], bits]))

        # Step 1: Widget configuration and submit ('R' then 'S')
        await poller.process_async(0, {
            "update_id": self.next_update_id(),
            "widget_query": {
                "id": f"R_{user_id}_{self.next_update_id()}",
                "chat": {"id": user_id, "type": "private"},
                "from": {"id": user_id, "username": f"user_{user_id}"},
                "message_id": message_id,
                "type": {"type": "data"},
                "data": "b5R" + tail,
            },
        })
        await poller.process_async(0, {
            "update_id": self.next_update_id(),
            "widget_query": {
                "id": f"S_{user_id}_{self.next_update_id()}",
                "chat": {"id": user_id, "type": "private"},
                "from": {"id": user_id, "username": f"user_{user_id}"},
                "message_id": message_id,
                "type": {"type": "data"},
                "data": "b5S" + tail,
            },
        })

        # Step 2: Comment Skip
        for _ in range(100):
            with self.repo.connect() as db:
                prompt = db.execute(
                    "SELECT token FROM inquiry_prompts WHERE actor_id=? AND kind='client_comment' ORDER BY rowid DESC LIMIT 1",
                    (user_id,),
                ).fetchone()
            if prompt:
                break
            await asyncio.sleep(0.01)

        self.assertIsNotNone(prompt, f"Comment prompt missing for user {user_id}")
        await poller.process_async(0, {
            "update_id": self.next_update_id(),
            "callback_query": {
                "id": f"skip_{user_id}_{self.next_update_id()}",
                "from": {"id": user_id},
                "data": f"i:{prompt['token']}:skip_comment",
                "message": {"message_id": message_id, "chat": {"id": user_id, "type": "private"}},
            },
        })

        # Step 3: Single-message Name + Phone input
        phone = phone_override or f"+7999{user_id % 10000000:07d}"
        await poller.process_async(0, {
            "update_id": self.next_update_id(),
            "message": {
                "chat": {"id": user_id, "type": "private"},
                "from": {"id": user_id, "username": f"user_{user_id}"},
                "text": f"Иван {phone}",
            },
        })

        # Step 4: Click [✅ Да, отправить заявку]
        for _ in range(100):
            with self.repo.connect() as db:
                confirm_prompt = db.execute(
                    "SELECT token FROM inquiry_prompts WHERE actor_id=? AND kind='contact_confirm' ORDER BY rowid DESC LIMIT 1",
                    (user_id,),
                ).fetchone()
            if confirm_prompt:
                break
            await asyncio.sleep(0.01)

        self.assertIsNotNone(confirm_prompt, f"Confirm prompt missing for user {user_id}")
        await poller.process_async(0, {
            "update_id": self.next_update_id(),
            "callback_query": {
                "id": f"conf_{user_id}_{self.next_update_id()}",
                "from": {"id": user_id, "username": f"user_{user_id}"},
                "data": f"i:{confirm_prompt['token']}:confirm_contact",
                "message": {"message_id": message_id, "chat": {"id": user_id, "type": "private"}},
            },
        })

    async def test_scenario_1_burst_20_concurrent_submissions(self):
        """Scenario 1: Burst of 20 concurrent full-funnel submissions without database locks."""
        crm = SlowGSpreadMock(append_delay=0.05)
        inquiries = Inquiries(self.quotes, bot_id=123, crm=crm)
        widget = WidgetAdapter(self.quotes, "<html>", inquiries)
        handlers = QuoteHandlers(self.quotes, widget, inquiries)
        poller = Poller(self.repo, self.call_mock, handlers, lambda: self.clock_val)
        worker = Worker(self.repo, self.call_mock, lambda: self.clock_val, crm=crm, telegram_admin=False)

        worker_active = True

        async def worker_background():
            while worker_active:
                worked = await worker.send_one_async()
                if not worked:
                    await asyncio.sleep(0.005)

        worker_task = asyncio.create_task(worker_background())

        # 20 distinct users 10001..10020 executing full funnel concurrently
        user_ids = list(range(10001, 10021))
        await asyncio.gather(*[self._submit_user_funnel(poller, worker, uid) for uid in user_ids])

        # Let worker complete all queued jobs
        worker_active = False
        await worker_task
        while await worker.send_one_async():
            pass

        # Assertions
        with self.repo.connect() as db:
            inquiry_count = db.execute("SELECT count(*) FROM inquiries").fetchone()[0]
            self.assertEqual(inquiry_count, 20, "Must create exactly 20 inquiries in SQLite")

            jobs = db.execute(
                "SELECT id, status, method, remote_message_id FROM delivery_jobs WHERE method='appendSheetRow'"
            ).fetchall()
            self.assertEqual(len(jobs), 20, "Must have exactly 20 appendSheetRow delivery_jobs")
            for job in jobs:
                self.assertEqual(job["status"], "sent", f"Job {job['id']} must be in 'sent' status")
                self.assertIsNotNone(job["remote_message_id"], f"Job {job['id']} must record remote row number")

        self.assertEqual(len(crm.rows), 20, "Mock sheet must contain exactly 20 data rows")
        inquiry_ids = [row[0] for row in crm.rows]
        self.assertEqual(len(set(inquiry_ids)), 20, "All inquiry_ids in Column A must be unique")

        for row in crm.rows:
            # Column E: phone escaped with leading single-quote
            phone_val = str(row[4])
            self.assertTrue(phone_val.startswith("'+7"),
                            f"Phone {phone_val} in Column E must be escaped with leading quote")
            # Money columns P, Q, R (indexes 15, 16, 17) must be integers
            self.assertIsInstance(row[15], int, f"Total amount {row[15]} must be integer")
            self.assertIsInstance(row[16], int, f"Advance {row[16]} must be integer")
            self.assertIsInstance(row[17], int, f"Deposit {row[17]} must be integer")

    async def test_scenario_2_event_loop_responsiveness_under_slow_api(self):
        """Scenario 2: Event-loop responsiveness under slow Google API latency (average latency < 0.15s)."""
        crm = SlowGSpreadMock(fetch_delay=0.4)
        inquiries = Inquiries(self.quotes, bot_id=123, crm=crm)
        widget = WidgetAdapter(self.quotes, "<html>", inquiries)
        handlers = QuoteHandlers(self.quotes, widget, inquiries)
        poller = Poller(self.repo, self.call_mock, handlers, lambda: self.clock_val)
        worker = Worker(self.repo, self.call_mock, lambda: self.clock_val, crm=crm, telegram_admin=False)

        # Pre-populate 5 inquiries for users 1..5 in sheet and db
        for uid in range(1, 6):
            await self._submit_user_funnel(poller, worker, uid)
            while await worker.send_one_async():
                pass
        self.assertEqual(len(crm.rows), 5, "5 pre-populated inquiries must exist in sheet")

        # Prepare 10 users 11..20 with initialized sessions
        for uid in range(11, 21):
            await self._setup_user_widget(poller, worker, uid)

        # 5 slow tasks: clicking "Мои заявки" (each triggers fetch_sheet_statuses with 0.4s delay)
        async def slow_requests_task(user_id):
            await poller.process_async(0, {
                "update_id": self.next_update_id(),
                "callback_query": {
                    "id": f"my_req_{user_id}_{self.next_update_id()}",
                    "from": {"id": user_id},
                    "data": "my_requests",
                    "message": {"message_id": 100, "chat": {"id": user_id, "type": "private"}},
                },
            })

        # 10 fast tasks: widget button / message actions
        latencies = []

        async def fast_widget_task(user_id):
            start = time.perf_counter()
            await poller.process_async(0, {
                "update_id": self.next_update_id(),
                "message": {
                    "chat": {"id": user_id, "type": "private"},
                    "from": {"id": user_id, "username": f"user_{user_id}"},
                    "text": "Тестовое сообщение клиента",
                },
            })
            duration = time.perf_counter() - start
            latencies.append(duration)

        slow_tasks = [slow_requests_task(uid) for uid in range(1, 6)]
        fast_tasks = [fast_widget_task(uid) for uid in range(11, 21)]

        # Run all 15 tasks simultaneously
        await asyncio.gather(*slow_tasks, *fast_tasks)

        self.assertEqual(len(latencies), 10, "Must record latency for all 10 fast interactions")
        avg_latency = sum(latencies) / len(latencies)
        self.assertLess(avg_latency, 0.15,
                        f"Average latency of fast interactions ({avg_latency:.4f}s) must be < 0.15s")

    async def test_scenario_3_per_user_race_condition_and_superseding(self):
        """Scenario 3: Rapid 5x double-click idempotency and superseding manual admin status protection."""
        crm = SlowGSpreadMock()
        inquiries = Inquiries(self.quotes, bot_id=123, crm=crm)
        widget = WidgetAdapter(self.quotes, "<html>", inquiries)
        handlers = QuoteHandlers(self.quotes, widget, inquiries)
        poller = Poller(self.repo, self.call_mock, handlers, lambda: self.clock_val)
        worker = Worker(self.repo, self.call_mock, lambda: self.clock_val, crm=crm, telegram_admin=False)

        user_id = 42001
        ws = await self._setup_user_widget(poller, worker, user_id)
        revision = ws["state_revision"]
        message_id = ws["message_id"]

        with self._lock:
            send_widget = next(p for m, p, _ in reversed(self.telegram_calls)
                               if m == "sendWidget" and p["chat_id"] == user_id)
        state = json.loads(send_widget["chat_data"])
        draft = state["d"].copy()
        bits = draft[0] | draft[10] << 2 | draft[11] << 5 | draft[12] << 7 | (draft[13] - 3) << 8
        nonce = f"N{self.next_update_id()}"
        tail = "|".join(map(str, [nonce, revision, *draft[1:10], bits]))

        # Submit widget and comment skip
        await poller.process_async(0, {
            "update_id": self.next_update_id(),
            "widget_query": {
                "id": f"R_{user_id}", "chat": {"id": user_id, "type": "private"},
                "from": {"id": user_id}, "message_id": message_id,
                "type": {"type": "data"}, "data": "b5R" + tail,
            },
        })
        await poller.process_async(0, {
            "update_id": self.next_update_id(),
            "widget_query": {
                "id": f"S_{user_id}", "chat": {"id": user_id, "type": "private"},
                "from": {"id": user_id}, "message_id": message_id,
                "type": {"type": "data"}, "data": "b5S" + tail,
            },
        })

        with self.repo.connect() as db:
            comment_prompt = db.execute(
                "SELECT token FROM inquiry_prompts WHERE actor_id=? AND kind='client_comment' ORDER BY rowid DESC LIMIT 1",
                (user_id,),
            ).fetchone()
        await poller.process_async(0, {
            "update_id": self.next_update_id(),
            "callback_query": {
                "id": f"skip_{user_id}", "from": {"id": user_id},
                "data": f"i:{comment_prompt['token']}:skip_comment",
                "message": {"message_id": message_id, "chat": {"id": user_id, "type": "private"}},
            },
        })

        # Send Name + Phone
        await poller.process_async(0, {
            "update_id": self.next_update_id(),
            "message": {
                "chat": {"id": user_id, "type": "private"},
                "from": {"id": user_id, "username": f"user_{user_id}"},
                "text": "Иван +79991234567",
            },
        })

        with self.repo.connect() as db:
            confirm_prompt = db.execute(
                "SELECT token FROM inquiry_prompts WHERE actor_id=? AND kind='contact_confirm' ORDER BY rowid DESC LIMIT 1",
                (user_id,),
            ).fetchone()
        confirm_token = confirm_prompt["token"]

        # 5 simultaneous rapid clicks on [✅ Да, отправить заявку] within milliseconds
        async def click_confirm(click_idx):
            await poller.process_async(0, {
                "update_id": self.next_update_id(),
                "callback_query": {
                    "id": f"rapid_conf_{click_idx}",
                    "from": {"id": user_id, "username": f"user_{user_id}"},
                    "data": f"i:{confirm_token}:confirm_contact",
                    "message": {"message_id": message_id, "chat": {"id": user_id, "type": "private"}},
                },
            })

        await asyncio.gather(*[click_confirm(i) for i in range(5)])

        # Assert: exactly 1 inquiry created and exactly 1 appendSheetRow job enqueued
        with self.repo.connect() as db:
            inquiry_count = db.execute("SELECT count(*) FROM inquiries i JOIN quotes q ON q.id=i.quote_id WHERE q.owner_id=?", (user_id,)).fetchone()[0]
            self.assertEqual(inquiry_count, 1, "5 simultaneous clicks must create ONLY 1 inquiry")
            jobs_count = db.execute("SELECT count(*) FROM delivery_jobs j JOIN quotes q ON q.id=j.quote_id WHERE q.owner_id=? AND j.method='appendSheetRow'", (user_id,)).fetchone()[0]
            self.assertEqual(jobs_count, 1, "5 simultaneous clicks must enqueue ONLY 1 appendSheetRow job")

        # Export inquiry 1 to sheet
        while await worker.send_one_async():
            pass
        self.assertEqual(len(crm.rows), 1, "Sheet must have exactly 1 row")
        first_inquiry_id = crm.rows[0][0]

        # Administrator updates Column C of first inquiry to "В работе (связались с клиентом)"
        crm.rows[0][2] = IN_PROGRESS

        # User submits a second inquiry to supersede the first one
        await self._submit_user_funnel(poller, worker, user_id, phone_override="+79997654321", new_widget=False)
        while await worker.send_one_async():
            pass

        self.assertEqual(len(crm.rows), 2, "Sheet must now contain exactly 2 rows")
        second_inquiry_id = crm.rows[1][0]

        # Assert: Column C of first inquiry preserves admin status "В работе... -> Заменена новой заявкой №..."
        first_row_status = crm.rows[0][2]
        expected_status = f"{IN_PROGRESS} -> {REPLACED}{second_inquiry_id}"
        self.assertEqual(first_row_status, expected_status,
                         f"Superseded status must preserve admin manual status, expected '{expected_status}' but got '{first_row_status}'")

    async def test_scenario_4_worker_retry_and_crash_recovery_idempotency(self):
        """Scenario 4: Worker retry & crash recovery idempotency on transient timeout."""
        crm = FlakyTimeoutCRM()
        inquiries = Inquiries(self.quotes, bot_id=123, crm=crm)
        widget = WidgetAdapter(self.quotes, "<html>", inquiries)
        handlers = QuoteHandlers(self.quotes, widget, inquiries)
        poller = Poller(self.repo, self.call_mock, handlers, lambda: self.clock_val)
        worker = Worker(self.repo, self.call_mock, lambda: self.clock_val, crm=crm, telegram_admin=False)

        user_id = 55001
        await self._submit_user_funnel(poller, worker, user_id)

        # Drain non-appendSheetRow delivery jobs (e.g. confirmation prompts) so appendSheetRow is next
        while True:
            with self.repo.connect() as db:
                j = db.execute(
                    "SELECT id, method FROM delivery_jobs WHERE status='ready' AND released "
                    "ORDER BY method IN ('appendSheetRow','updateSheetStatus'), id LIMIT 1"
                ).fetchone()
            if not j or j["method"] == "appendSheetRow":
                break
            await worker.send_one_async()

        with self.repo.connect() as db:
            job = db.execute("SELECT id, status FROM delivery_jobs WHERE method='appendSheetRow'").fetchone()
            self.assertEqual(job["status"], "ready")

        # Worker attempt #1: appends to sheet, but transient network timeout occurs
        # Worker handles TimeoutError gracefully and marks job 'ready' with retry delay
        worked = await worker.send_one_async()
        self.assertTrue(worked)

        self.assertEqual(len(crm.rows), 1, "Row was appended to sheet before timeout")
        inquiry_id = crm.rows[0][0]

        with self.repo.connect() as db:
            job_after_fail = db.execute("SELECT id, status, lease_until FROM delivery_jobs WHERE method='appendSheetRow'").fetchone()
            self.assertEqual(job_after_fail["status"], "ready", "Failed job must be rescheduled as 'ready'")

        # Advance clock to bypass retry delay
        self.clock_val += 60

        # Worker attempt #2: retries appendSheetRow
        # sheets_crm must detect inquiry_id already in Column A and NOT append a duplicate row
        worked2 = await worker.send_one_async()
        self.assertTrue(worked2)

        with self.repo.connect() as db:
            job_after_retry = db.execute("SELECT id, status, remote_message_id FROM delivery_jobs WHERE method='appendSheetRow'").fetchone()
            self.assertEqual(job_after_retry["status"], "sent", "Job must succeed and be marked 'sent'")
            self.assertEqual(job_after_retry["remote_message_id"], 2, "Row index must be 2")

        # Sheet must still have exactly 1 row for that inquiry_id
        self.assertEqual(len(crm.rows), 1, "Worker retry must NOT create a duplicate row in sheet")
        self.assertEqual(crm.rows[0][0], inquiry_id)


if __name__ == "__main__":
    unittest.main()
