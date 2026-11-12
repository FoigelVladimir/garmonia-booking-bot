import asyncio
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
    CHECK, CONFIRMED, HEADERS, IN_PROGRESS, MOSCOW, NEW, MemoryCRM, SheetsCRM, build_sheet_row,
)
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.telegram.polling import Poller
from garmonia_demo.telegram.transport import TelegramError
from garmonia_demo.telegram.widget_adapter import WidgetAdapter


class SheetsCRMTests(unittest.TestCase):
    def test_legacy_client_submits_each_visit_mode_through_contact_confirmation(self):
        now = 1794400000
        cases = (
            ("bath", "Только баня", True, False, False),
            ("cottage", "Только коттедж", False, True, False),
            ("both", "Баня и коттедж", True, True, True),
        )
        for mode, booking, bath, cottage, reject_widget in cases:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                repo = Repository(Path(directory) / "demo.sqlite3")
                quotes = Quotes()
                crm = MemoryCRM()
                inquiries = Inquiries(quotes, crm=crm)
                widget = WidgetAdapter(quotes, "<html>", inquiries)
                messages = []
                user = {"id": 42, "username": "anna"}
                chat = {"id": 42, "type": "private"}
                update_id = 0

                def call(method, payload, timeout):
                    if method == "sendWidget" and reject_widget:
                        raise TelegramError("unsupported", definite=True)
                    if method in ("sendMessage", "sendPhoto", "sendWidget"):
                        messages.append((method, payload))
                    return {"message_id": len(messages)}

                poller = Poller(repo, call, QuoteHandlers(quotes, widget, inquiries), lambda: now)
                worker = Worker(repo, call, lambda: now, sheets_enabled=False, telegram_admin=False)

                def process(**update):
                    nonlocal update_id
                    update_id += 1
                    incoming = {"update_id": update_id, **update}
                    if reject_widget:
                        asyncio.run(poller.process_async(0, incoming))
                    else:
                        poller.process(0, incoming)
                    while worker.send_one():
                        pass

                def click(button, *, actor=user):
                    process(callback_query={
                        "id": str(update_id + 1), "data": button, "from": actor,
                        "message": {"message_id": len(messages), "chat": chat},
                    })

                def send(text):
                    process(message={"chat": chat, "from": user, "text": text})

                send("/start")
                expected_methods = ["sendMessage"] if reject_widget else ["sendMessage", "sendWidget"]
                self.assertEqual([method for method, _ in messages], expected_methods)
                click("fallback:start", actor={"id": 99})
                self.assertEqual(len(messages), len(expected_methods))
                if mode == "cottage":
                    click("fallback:start")
                    callback_prompt = messages[-1][1]
                    send("/fallback")
                    self.assertEqual(messages[-1][1], callback_prompt)
                elif mode == "bath":
                    send("⚙️ Не открылся калькулятор? Оформить в 2 клика")
                else:
                    send("/simple")
                categories = [row[0]["callback_data"] for row in messages[-1][1]["reply_markup"]["inline_keyboard"]]
                self.assertEqual(categories, ["fallback:cat:bath", "fallback:cat:cottage", "fallback:cat:both"])
                click(f"fallback:cat:{mode}")
                self.assertIn("желаемую дату", messages[-1][1]["text"])
                self.assertNotIn("reply_markup", messages[-1][1])
                note = "Суббота к 18:00 на 4 часа, 6 человек, нужен чан"
                if mode == "both":
                    note += ". Номер для домофона +79997654321"
                send(note)
                self.assertIn("Имя и номер телефона", messages[-1][1]["text"])
                self.assertNotIn("reply_markup", messages[-1][1])
                send("Анна +79991234567")
                confirmation = messages[-1][1]["reply_markup"]["inline_keyboard"][0][0]
                self.assertEqual(confirmation["text"], "✅ Да, отправить заявку")
                with repo.connect() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM inquiries").fetchone()[0], 0)
                if mode == "both":
                    send("/simple")
                    menu = messages[-1][1]["reply_markup"]["inline_keyboard"]
                    self.assertEqual(menu[2][0]["callback_data"], "fallback:cat:both")
                    click(confirmation["callback_data"])
                    with repo.connect() as db:
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM inquiries").fetchone()[0], 0)
                    click("fallback:cat:both")
                    send(note)
                    send("Анна +79991234567")
                    confirmation = messages[-1][1]["reply_markup"]["inline_keyboard"][0][0]
                click(confirmation["callback_data"])
                click(confirmation["callback_data"])

                with repo.connect() as db:
                    jobs = db.execute(
                        "SELECT status,payload FROM delivery_jobs WHERE method='appendSheetRow'",
                    ).fetchall()
                    self.assertEqual(len(jobs), 1)
                    self.assertEqual(jobs[0]["status"], "ready")
                    row = json.loads(jobs[0]["payload"])["row"]
                    inquiry = db.execute("SELECT id,snapshot FROM inquiries").fetchone()
                snapshot = json.loads(inquiry["snapshot"])
                self.assertIs(snapshot["is_fallback"], True)
                self.assertEqual(row, build_sheet_row(inquiry["id"], now, snapshot, "anna"))
                self.assertEqual(len(row), 19)
                self.assertEqual((row[4], row[6], row[18]), ("'+79991234567", booking, note))
                self.assertEqual(row[15:18], [0, 0, 0])
                self.assertTrue(all(type(value) is int for value in row[15:18]))
                reference = "Указано в комментарии (старая версия ТГ)"
                self.assertEqual(row[7], reference if bath else "Не выбрана")
                self.assertEqual(row[12], reference if cottage else "Не выбран")

                exporter = Worker(repo, call, lambda: now, crm=crm, telegram_enabled=False)
                self.assertTrue(exporter.send_one())
                self.assertEqual(crm.rows, [row])
                send("/my")
                self.assertIn(note, messages[-1][1]["text"])
                send("/start")
                if not reject_widget:
                    state = json.loads(messages[-1][1]["chat_data"])
                    self.assertIsNone(state["qr"])

    def test_russian_row_and_untrusted_text_are_safe_for_user_entered(self):
        now = datetime(2026, 11, 11, 11, 0, tzinfo=MOSCOW)
        snapshot = {
            "product": "combo", "client_name": "=Анна", "client_phone": " +79991234567 ",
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
                                  SimpleNamespace(value=NEW), SimpleNamespace(value=IN_PROGRESS)]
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
        sheet.add_validation.assert_called_once()
        self.assertIn(CONFIRMED, sheet.add_validation.call_args.args[2])
        sheet.update_cell.assert_called_once_with(3, 3, IN_PROGRESS + " -> Заменена новой заявкой №2")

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
            crm = FlakyCRM()
            inquiries = Inquiries(quotes, admin_chat=-100, admin_ids={77}, bot_id=123, crm=crm)
            widget = WidgetAdapter(quotes, "<html>", inquiries)
            clock = [int(datetime(2026, 11, 11, 11, 0, tzinfo=MOSCOW).timestamp())]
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
                    revision = db.execute("SELECT state_revision FROM widget_sessions JOIN sessions USING(token) WHERE message_id=?", (message_id,)).fetchone()[0]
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
                prompt = telegram[-1][1]
                self.assertIn("Вы уверены", prompt["text"])
                with repo.connect() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM inquiries").fetchone()[0], index)
                    self.assertEqual(db.execute("SELECT count(*) FROM delivery_jobs WHERE method='appendSheetRow'").fetchone()[0], index)
                if index:
                    self.assertIn("активная заявка №1", prompt["text"])
                    self.assertEqual(prompt["reply_markup"]["inline_keyboard"][2][0]["text"], "📋 Мои заявки (1)")
                confirm_token = prompt["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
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
                    def view_requests(update_id):
                        poller.process(0, {"update_id": update_id, "callback_query": {
                            "id": str(update_id), "data": "my_requests", "from": actor,
                            "message": {"message_id": 201, "chat": chat},
                        }})
                        while worker.send_one():
                            pass
                        return telegram[-1][1]

                    for update_id, status, badge in (
                        (100, NEW, "Доставлена администратору"),
                        (101, IN_PROGRESS, "Администратор связался с вами"),
                        (102, CONFIRMED, "Бронь подтверждена администратором"),
                    ):
                        crm.rows[0][2] = status
                        current = view_requests(update_id)
                        self.assertIn(badge, current["text"])
                        self.assertIn("+79991234567", current["text"])
                    with patch.object(crm, "fetch_sheet_statuses", side_effect=TimeoutError):
                        self.assertIn("Бронь подтверждена", view_requests(103)["text"])

                    # Open the same tracker from a non-initial widget tab and restore the complete draft.
                    with repo.connect() as db:
                        rev = db.execute("SELECT state_revision FROM widget_sessions").fetchone()[0]
                    screen = 9
                    query = "b5H" + "|".join(map(str, ["List", rev, *draft[1:10], bits | screen << 11]))
                    poller.process(0, {"update_id": 104, "widget_query": {
                        "id": "history", "chat": chat, "from": actor, "message_id": message_id,
                        "type": {"type": "data"}, "data": query,
                    }})
                    while worker.send_one():
                        pass
                    buttons = telegram[-1][1]["reply_markup"]["inline_keyboard"]
                    self.assertEqual(buttons[-1][0]["callback_data"], "new_calculation")
                    back = buttons[-2][0]["callback_data"]
                    poller.process(0, {"update_id": 105, "callback_query": {
                        "id": "back", "data": back, "from": actor, "message": {"message_id": 202, "chat": chat},
                    }})
                    while worker.send_one():
                        pass
                    message_id, restored = next(
                        (i + 101, json.loads(payload["chat_data"]))
                        for i, (method, payload) in reversed(list(enumerate(telegram))) if method == "sendWidget"
                    )
                    self.assertEqual((restored["p"], restored["ac"], restored["d"]), (screen, 1, draft))
                    poller.process(0, {"update_id": 107, "callback_query": {
                        "id": "reentry", "data": buttons[-1][0]["callback_data"], "from": actor,
                        "message": {"message_id": 202, "chat": chat},
                    }})
                    while worker.send_one():
                        pass
                    message_id, state = next(
                        (i + 101, json.loads(payload["chat_data"]))
                        for i, (method, payload) in reversed(list(enumerate(telegram))) if method == "sendWidget"
                    )
                    self.assertEqual(state["ac"], 1)
                    self.assertIsNone(state["qr"])
            self.assertEqual([row[0] for row in crm.rows], [1, 2])
            self.assertEqual(crm.rows[0][2], CONFIRMED + " -> Заменена новой заявкой №2")
            self.assertEqual(crm.rows[1][2], NEW)
            self.assertEqual(crm.rows[0][18], "Нет комментария")
            self.assertTrue(all(payload.get("chat_id", 42) == 42 for _, payload in telegram))
            with repo.connect() as db:
                self.assertEqual([tuple(row) for row in db.execute(
                    "SELECT status,remote_message_id FROM delivery_jobs WHERE method='appendSheetRow' ORDER BY id"
                )], [("sent", 2), ("sent", 3)])
            finals = [payload for _, payload in telegram if "уже получил" in payload.get("text", "")]
            self.assertEqual(len(finals), 2)
            self.assertIn("Мои заявки (1)", finals[-1]["reply_markup"]["inline_keyboard"][0][0]["text"])
            self.assertEqual(finals[-1]["reply_markup"]["inline_keyboard"][1][0]["callback_data"], "new_calculation")
            crm.rows[1][2] = "Отменена"
            self.assertIn("Заявка отменена", view_requests(106)["text"])
            with repo.connect() as db:
                self.assertEqual(inquiries.active_count(db, 42, clock[0]), 0)
                self.assertEqual(db.execute("SELECT status FROM inquiries WHERE id=2").fetchone()[0], "cancelled")
