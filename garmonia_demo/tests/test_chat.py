import json
import tempfile
import unittest
from datetime import date
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from garmonia_demo.application.inquiries import Inquiries
from garmonia_demo.application.quotes import Quotes
from garmonia_demo.build_widget import render_widget, widget_chat_state
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.storage.repository import Repository
from garmonia_demo.telegram.entry import setup_profile
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.telegram.polling import Poller
from garmonia_demo.telegram.transport import telegram_client
from garmonia_demo.telegram.widget_adapter import WidgetAdapter


class ChatWidgetTests(unittest.TestCase):
    def test_profile_setup_registers_commands_and_description(self):
        requests = []

        def open_url(request, timeout):
            requests.append(request)
            return BytesIO(b'{"ok":true,"result":true}')

        with patch("garmonia_demo.telegram.transport.local_settings", return_value={"BOT_TOKEN": "42:fake"}):
            with patch("urllib.request.urlopen", side_effect=open_url):
                setup_profile(telegram_client())
        self.assertEqual([req.full_url.rsplit("/", 1)[-1] for req in requests], [
            "setMyCommands", "setChatMenuButton", "setMyDescription", "setMyShortDescription",
        ])
        self.assertEqual(json.loads(requests[0].data)["commands"], [
            {"command": "start", "description": "🔥 Открыть калькулятор отдыха"},
            {"command": "my", "description": "📋 Мои заявки и статус брони"},
            {"command": "rules", "description": "📜 Правила отдыха"},
            {"command": "simple", "description": "⚙️ Запись без калькулятора"},
        ])
        self.assertEqual(json.loads(requests[1].data)["menu_button"]["type"], "commands")

    def test_widget_save_replay_and_reopen_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Repository(Path(directory) / "demo.sqlite3")
            quotes = Quotes()
            html, _ = render_widget()
            widget = WidgetAdapter(quotes, html)
            calls = []
            now = lambda: 1794400000

            def call(method, payload, timeout):
                calls.append((method, payload))
                if method in ("sendMessage", "sendWidget"):
                    return {"message_id": len(calls)}
                return True

            worker = Worker(repo, call, now)
            poller = Poller(repo, call, QuoteHandlers(quotes, widget), now)
            chat = {"id": 42, "type": "private"}
            actor = {"id": 42}
            poller.process(0, {"update_id": 100, "message": {
                "chat": chat, "from": actor, "text": "Сколько стоит баня?",
            }})
            self.assertTrue(worker.send_one())
            self.assertTrue(worker.send_one())
            self.assertFalse(worker.send_one())
            self.assertEqual([method for method, _ in calls], ["sendMessage", "sendWidget"])
            query = {"id": "test-widget", "from": actor, "chat": chat, "message_id": 2,
                     "type": {"type": "data"}, "data": "s2|v4|p2|g5|t2|r0|q0|a1|e0|nTest"}
            poller.process(0, {"update_id": 101, "widget_query": query})
            method, payload = calls[-1]
            self.assertEqual(method, "answerWidgetQuery")
            saved = json.loads(payload["data"])
            self.assertEqual((saved["state"]["tot"], saved["state"]["qr"]), (2000000, 1))
            self.assertTrue(worker.send_one())
            self.assertEqual(calls[-1][0], "editMessageWidgetData")
            self.assertEqual(json.loads(calls[-1][1]["chat_data"]), widget_chat_state(saved["state"], quotes.catalog))
            poller.process(0, {"update_id": 102, "widget_query": {**query, "id": "repeat"}})
            self.assertEqual(json.loads(calls[-1][1]["data"]), saved)
            self.assertFalse(worker.send_one())
            repo = Repository(repo.path)
            quotes = Quotes()
            worker = Worker(repo, call, now)
            poller = Poller(repo, call, QuoteHandlers(quotes, WidgetAdapter(quotes, html)), now)
            poller.process(0, {"update_id": 103, "message": {
                "from": actor, "chat": chat, "text": "/buttons",
            }})
            self.assertTrue(worker.send_one())
            self.assertIn("20 000 ₽", calls[-1][1]["text"])
            poller.process(0, {"update_id": 105, "message": {
                "chat": chat, "from": actor, "text": "/start",
            }})
            self.assertTrue(worker.send_one())
            self.assertTrue(worker.send_one())
            method, reopened = calls[-1]
            self.assertEqual(method, "sendWidget")
            self.assertEqual(reopened["height"], 588)
            state = json.loads(reopened["chat_data"])
            for key in ("qr", "d"):
                self.assertEqual(state[key], saved["state"][key])
            poller.process(0, {"update_id": 106, "widget_query": {
                **query, "id": "share-widget", "message_id": len(calls),
                "data": "s2|v4|p2|g5|t2|r0|q0|a6|e0|nSend",
            }})
            self.assertEqual(calls[-1][0], "answerWidgetQuery")
            self.assertTrue(worker.send_one())
            method, shared = calls[-1]
            self.assertEqual(method, "sendMessage")
            self.assertIn("20 000 ₽", shared["text"])
            self.assertIn("≈ 4000 ₽ на человека", shared["text"])
            self.assertEqual(shared["reply_markup"]["inline_keyboard"][0][0]["text"], "Вернуться к виджету")
            self.assertNotIn("protect_content", shared)
            with repo.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM quote_revisions").fetchone()[0], 1)

    def test_start_and_calculator_button_remove_old_keyboard_before_widget(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Repository(Path(directory) / "demo.sqlite3")
            quotes = Quotes()
            calls = []
            now = lambda: 1794400000

            def call(method, payload, timeout):
                calls.append((method, payload))
                return {"message_id": len(calls)}

            poller = Poller(repo, call, QuoteHandlers(quotes, WidgetAdapter(quotes, "<html>"),
                                                      bot_username="GarmoniaBot"), now)
            worker = Worker(repo, call, now)
            for update_id, (text, chat) in enumerate((
                ("/start@GarmoniaBot welcome", {"id": -42, "type": "group"}),
                ("/start@GarmoniaBot welcome", {"id": 42, "type": "private"}),
                ("🔥 Калькулятор", {"id": 42, "type": "private"}),
            ), 1):
                poller.process(0, {"update_id": update_id, "message": {
                    "chat": chat, "from": {"id": 42}, "text": text,
                }})
            while worker.send_one():
                pass
            self.assertEqual([method for method, _ in calls], ["sendMessage", "sendWidget"] * 2)
            for _, welcome in calls[::2]:
                self.assertEqual(welcome["text"], (
                    "🌲 Гармония · баня и коттедж\n"
                    "🧖‍♂️ Баня и 🏡 коттедж. Выберите дату, часы и дополнения в конструкторе ниже, "
                    "чтобы увидеть расчёт стоимости и отправить заявку. ✨"
                ))
                self.assertEqual(welcome["entities"], [
                    {"type": "bold", "offset": 0, "length": len("🌲 Гармония · баня и коттедж".encode("utf-16-le")) // 2},
                ])
                self.assertEqual(welcome["reply_markup"], {"remove_keyboard": True})

    def test_booking_review_and_submission_stay_in_widget(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Repository(Path(directory) / "demo.sqlite3")
            quotes = Quotes()
            widget = WidgetAdapter(quotes, "<html>", Inquiries(quotes, -100, {77}, 123, legacy_telegram=True))
            now = 1794400000
            with repo.connect() as db:
                _, token = quotes.open(db, 42, now)
                source = db.execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone()
                widget.send(db, 0, 1, source, now)
                db.execute("UPDATE sessions SET message_id=1 WHERE token IN (SELECT token FROM widget_sessions)")
                def query(update, data):
                    return json.loads(widget.handle(db, 0, update, {
                        "from": {"id": 42}, "chat": {"id": 42, "type": "private"}, "message_id": 1,
                        "type": {"type": "data"}, "data": data,
                    }, now))

                def day(value):
                    return (date.fromisoformat(value) - date(1970, 1, 1)).days

                sunday, monday = day("2026-11-15"), day("2026-11-16")
                self.assertEqual(query(2, "bRX|0|2026-11-15|1500|0|0|0")["code"], "catalog_changed")
                forged = f"b2SX|0|{sunday}|30|5|0|0|0|0|0|0|0"
                self.assertEqual(query(3, forged)["code"], "invalid")
                forms = (
                    (f"A|0|{sunday}|30|5|0|0|0|0|0|0|0|1|0", "13 500", "Баня"),
                    (f"B|1|0|30|5|0|0|0|{sunday-1}|4|2|1|0|0", "4 чел. · 2 ноч.", "Коттедж"),
                    (f"C|1|{monday}|28|6|3|1|3|{sunday}|4|3|7|2|1", "участников: 3", "участников: 3"),
                )
                def manager_click(data, update):
                    return widget.inquiries.callback(db, (0, update, now), {
                        "from": {"id": 77}, "data": data, "message": {
                            "message_id": update, "chat": {"id": -100}, "from": {"id": 123},
                        },
                    })

                for index, (form, expected, card_text) in enumerate(forms):
                    update = 4 + index * 3
                    nonce, _, fields = form.split("|", 2)
                    expected_revision = db.execute("SELECT state_revision FROM widget_sessions").fetchone()[0]
                    form = f"{nonce}|{expected_revision}|{fields}"
                    preview = query(update, "b3R" + form)
                    self.assertIn(expected, preview["review"])
                    self.assertLessEqual(len(json.dumps(preview, ensure_ascii=False).encode()), 1024)
                    self.assertEqual(db.execute("SELECT count(*) FROM inquiries").fetchone()[0], index)
                    result = query(update + 1, "b3S" + form)
                    self.assertIn("Предварительный расчёт сохранён", result["review"])
                    self.assertEqual(query(update + 2, "b3S" + form), result)
                    self.assertTrue(widget.inquiries.reply(db, (0, update + 1, now), {
                        "chat": {"id": 42, "type": "private"},
                        "from": {"id": 42},
                        "text": f"Иван {index + 1} +7999123456{index + 1}",
                    }))
                    token = db.execute("SELECT token FROM inquiry_prompts WHERE kind='contact_confirm' AND result_id IS NULL").fetchone()[0]
                    widget.inquiries.callback(db, (0, update + 2, now), {
                        "from": {"id": 42},
                        "data": f"i:{token}:confirm_contact",
                        "message": {"message_id": update + 2, "chat": {"id": 42}},
                    })
                    self.assertEqual(db.execute("SELECT count(*) FROM inquiries").fetchone()[0], index + 1)
                    cards = [row for row in db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id").fetchall() if json.loads(row[0])["chat_id"] == -100]
                    payload = json.loads(cards[-1]["payload"])
                    self.assertIn(card_text, payload["text"])
                    if index == 0:
                        manager_click(payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"], 40)
                        row = widget.inquiries.lookup(db, 1, now)
                        rejected = f"adm:1:{row['version']}:bn:{row['action_key']}"
                        self.assertIn("сохранено", manager_click(rejected, 41))
                        self.assertIn("устарела", manager_click(rejected, 42))
                        row = widget.inquiries.lookup(db, 1, now)
                        summary = widget.inquiries.visit_summary(json.loads(row["snapshot"]))
                        self.assertIn("отклонена", summary)
                        self.assertIn("Предварительный итог: 13 500 ₽", summary)
                jobs = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' AND update_id<40").fetchall()
                messages = [json.loads(job["payload"]) for job in jobs if json.loads(job["payload"])["chat_id"] == -100]
                self.assertEqual([message["chat_id"] for message in messages], [-100] * 3)
                self.assertIn("Собака: 1 000 ₽", messages[1]["text"])
                self.assertIn("🏡 Коттедж", messages[2]["text"])
                self.assertIn("15%", messages[2]["text"])
                snapshot = json.loads(db.execute("SELECT snapshot FROM inquiries WHERE id=3").fetchone()[0])
                self.assertEqual(snapshot["cottage"]["day"], "2026-11-15")
                self.assertIsNotNone(snapshot["price"]["tot"])

                manager_click(messages[2]["reply_markup"]["inline_keyboard"][0][0]["callback_data"], 43)
                row = widget.inquiries.lookup(db, 3, now)
                self.assertIn("сохранено", manager_click(f"adm:3:{row['version']}:by:{row['action_key']}", 44))
                row = widget.inquiries.lookup(db, 3, now)
                self.assertIn("сохранено", manager_click(f"adm:3:{row['version']}:cy:{row['action_key']}", 45))
                row = widget.inquiries.lookup(db, 3, now)
                discounts = json.loads(row["snapshot"])["discounts"]
                self.assertEqual(discounts["bath"]["status"], "confirmed")
                self.assertEqual(discounts["cottage"]["status"], "confirmed")
