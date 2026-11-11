import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from garmonia_demo.application.inquiries import Inquiries
from garmonia_demo.application.quotes import Quotes
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.storage.repository import Repository
from garmonia_demo.storage.sheets_crm import (
    CHECK, HEADERS, MOSCOW, NEW, MemoryCRM, SheetsCRM, build_sheet_row,
)
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.telegram.polling import Poller
from garmonia_demo.telegram.widget_adapter import WidgetAdapter


class SheetsCRMTests(unittest.TestCase):
    def test_russian_row_and_untrusted_text_are_safe_for_user_entered(self):
        now = datetime(2026, 11, 11, 11, 0, tzinfo=MOSCOW)
        snapshot = {
            "product": "combo", "client_name": "=Анна", "client_phone": "+79991234567",
            "start": "2026-11-14T15:00:00+03:00", "hours": 3, "selection": [2, 5, 2, 1, 2],
            "price": {"lines": [1350000, 0, 650000, 700000], "reasons": []},
            "cottage": {"day": "2026-11-13", "nights": 2, "guests": 4, "flags": 3,
                        "rent": 5500000, "dog_fee": 100000, "dog_deposit": 300000},
            "discounts": {"bath": {"status": "pending", "document": True}},
            "note": "  +FORMULA()",
        }
        row = build_sheet_row(6, now.timestamp(), snapshot, "anna")
        self.assertEqual(len(row), len(HEADERS))
        self.assertEqual(row[:8], [6, "11.11.2026 в 11:00", NEW, "'=Анна", "'+79991234567",
                                  "'@anna", "Баня и коттедж", "14.11.2026 в 15:00"])
        self.assertEqual(row[8:15], [3, 5, "Гармония (6 500 ₽)", "Классика (участников: 2)",
                                    "Заезд 13.11.2026, суток: 2, гостей: 4",
                                    "С собакой, Ранний заезд", "Именинник (−15%)"])
        self.assertEqual(row[15:18], [83000, 19500, 23000])
        self.assertTrue(all(type(value) is int for value in row[15:18]))
        self.assertEqual(row[18], "'  +FORMULA()")

    @patch("gspread.service_account")
    def test_initializes_sheet_and_reuses_the_real_row_on_retry(self, service_account):
        import gspread

        client = service_account.return_value
        spreadsheet = client.open_by_key.return_value
        spreadsheet.worksheet.side_effect = gspread.WorksheetNotFound("Заявки")
        sheet = spreadsheet.add_worksheet.return_value
        sheet.row_values.return_value = []
        exporter = SheetsCRM("example", "service_account.json", "Заявки")
        diagnostic = SimpleNamespace(row=2)
        earlier = SimpleNamespace(row=3)
        new = SimpleNamespace(row=4)
        sheet.findall.side_effect = [[diagnostic], [new], [diagnostic, earlier]]
        sheet.cell.side_effect = [SimpleNamespace(value=CHECK), SimpleNamespace(value=CHECK),
                                  SimpleNamespace(value=NEW)]
        sheet.append_row.return_value = {"updates": {"updatedRange": "'Заявки'!A4:S4"}}
        row = [1, "", NEW] + [""] * 16
        self.assertEqual(exporter.append(row), 4)
        row[0] = 2
        self.assertEqual(exporter.append(row, replaces=1), 4)
        service_account.assert_called_once_with(filename="service_account.json")
        spreadsheet.add_worksheet.assert_called_once_with(title="Заявки", rows=1000, cols=20)
        sheet.update.assert_called_once_with(values=[HEADERS], range_name="A1:S1", value_input_option="RAW")
        sheet.freeze.assert_called_once_with(rows=1)
        self.assertTrue(sheet.format.call_args.args[1]["textFormat"]["bold"])
        sheet.append_row.assert_called_once()
        self.assertEqual(sheet.append_row.call_args.kwargs["value_input_option"], "USER_ENTERED")
        sheet.update_cell.assert_called_once_with(3, 3, "Заменена новой заявкой №2")

    def test_contact_exports_through_sqlite_and_retries_without_admin_telegram(self):
        class FlakyCRM(MemoryCRM):
            def __init__(self):
                super().__init__()
                self.interrupt = True

            def append(self, row, replaces=None):
                index = super().append(row, replaces)
                if self.interrupt:
                    self.interrupt = False
                    raise TimeoutError()
                return index

        with tempfile.TemporaryDirectory() as folder:
            repo = Repository(Path(folder) / "crm.sqlite3")
            quotes = Quotes()
            inquiries = Inquiries(quotes, admin_chat=-100, admin_ids={77}, bot_id=123)
            widget = WidgetAdapter(quotes, "<html>", inquiries)
            clock = [int(datetime(2026, 11, 11, 11, 0, tzinfo=MOSCOW).timestamp())]
            crm = FlakyCRM()
            telegram = []

            def call(method, payload, timeout):
                telegram.append((method, payload))
                return {"message_id": len(telegram) + 100}

            worker = Worker(repo, call, lambda: clock[0], crm=crm, telegram_admin=False)
            poller = Poller(repo, call, QuoteHandlers(quotes, widget, inquiries), lambda: clock[0])
            chat, actor = {"id": 42, "type": "private"}, {"id": 42, "username": "anna"}
            poller.process(0, {"update_id": 1, "message": {"chat": chat, "from": actor, "text": "/start"}})
            while worker.send_one():
                pass
            message_id = next(i + 101 for i, (method, _) in enumerate(telegram) if method == "sendWidget")
            state = next(json.loads(payload["chat_data"]) for method, payload in telegram if method == "sendWidget")
            for index in range(2):
                with repo.connect() as db:
                    revision = db.execute("SELECT state_revision FROM widget_sessions").fetchone()[0]
                draft = state["d"].copy()
                draft[4] = index
                bits = draft[0] | draft[10] << 2 | draft[11] << 5 | draft[12] << 7 | (draft[13] - 3) << 8
                tail = "|".join(map(str, [f"New{index}", revision, *draft[1:10], bits]))
                for step, op in enumerate("RS"):
                    poller.process(0, {"update_id": 10 + index * 10 + step, "widget_query": {
                        "id": f"{op}{index}", "chat": chat, "from": actor, "message_id": message_id,
                        "type": {"type": "data"}, "data": "b5" + op + tail,
                    }})
                    answer = json.loads(telegram[-1][1]["data"])
                    self.assertTrue(answer["ok"], answer)
                while worker.send_one():
                    pass
                comment = next(payload for method, payload in reversed(telegram)
                               if method == "sendMessage" and "Пропустить" in payload["text"])
                skip = comment["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
                poller.process(0, {"update_id": 12 + index * 10, "callback_query": {
                    "id": f"skip{index}", "from": actor, "data": skip,
                    "message": {"message_id": 200, "chat": chat},
                }})
                while worker.send_one():
                    pass
                self.assertIn("Имя и номер телефона", telegram[-1][1]["text"])
                poller.process(0, {"update_id": 13 + index * 10, "message": {
                    "chat": chat, "from": actor, "text": "Анна +79991234567",
                }})
                while worker.send_one():
                    pass
                confirm_token = next(
                    b["callback_data"] for method, payload in reversed(telegram)
                    if method == "sendMessage" and payload.get("reply_markup")
                    for row in payload["reply_markup"].get("inline_keyboard", [])
                    for b in row if "confirm_contact" in b.get("callback_data", "")
                )
                poller.process(0, {"update_id": 14 + index * 10, "callback_query": {
                    "id": f"confirm{index}", "from": actor, "data": confirm_token,
                    "message": {"message_id": 201, "chat": chat},
                }})
                while worker.send_one():
                    pass
                if index == 0:
                    self.assertEqual(len(crm.rows), 1)
                    self.assertFalse(any("уже получил" in payload.get("text", "") for _, payload in telegram))
                    with repo.connect() as db:
                        self.assertEqual(db.execute("SELECT status FROM delivery_jobs WHERE method='appendSheetRow'").fetchone()[0], "ready")
                    clock[0] += 5
                    worker = Worker(repo, call, lambda: clock[0], crm=crm, telegram_admin=False)
                    while worker.send_one():
                        pass
            self.assertEqual([row[0] for row in crm.rows], [1, 2])
            self.assertEqual(crm.rows[0][2], "Заменена новой заявкой №2")
            self.assertEqual(crm.rows[1][2], NEW)
            self.assertEqual(crm.rows[0][18], "Нет комментария")
            self.assertTrue(all(payload.get("chat_id", 42) == 42 for _, payload in telegram))
            with repo.connect() as db:
                self.assertEqual([tuple(row) for row in db.execute(
                    "SELECT status,remote_message_id FROM delivery_jobs WHERE method='appendSheetRow' ORDER BY id"
                )], [("sent", 2), ("sent", 3)])
            self.assertEqual(sum("уже получил" in payload.get("text", "") for _, payload in telegram), 2)
