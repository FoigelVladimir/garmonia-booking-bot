import json
import tempfile
import unittest
from datetime import UTC, datetime
from unittest.mock import patch
from pathlib import Path

from garmonia_demo.application.inquiries import Inquiries, date_label, estimate_date
from garmonia_demo.application.quotes import Quotes
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.storage.repository import Repository
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.telegram.polling import Poller
from garmonia_demo.telegram.transport import TelegramError
from garmonia_demo.telegram.widget_adapter import WidgetAdapter


class InquiryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Repository(Path(directory.name) / "test.sqlite3")
        self.quotes = Quotes()
        self.inquiries = Inquiries(self.quotes, -100, {77}, 123, legacy_telegram=True)
        self.now = int(datetime(2026, 11, 11, 11, tzinfo=self.quotes.timezone).timestamp())
        self.sent = []
        self.card_error = None
        self.update_id = 100
        self.poller = Poller(self.repo, self.call, QuoteHandlers(self.quotes, inquiries=self.inquiries),
                             lambda: self.now)
        self.worker = Worker(self.repo, self.call, lambda: self.now)

    def call(self, method, payload, timeout):
        if method in ("sendMessage", "sendPhoto", "sendWidget"):
            if payload["chat_id"] == -100 and payload["text"].startswith("Запрос №") and self.card_error:
                error, self.card_error = self.card_error, None
                raise error
            self.sent.append(payload)
            return {"message_id": len(self.sent)}
        return True

    def process(self, **update):
        self.update_id += 1
        self.poller.process(0, {"update_id": self.update_id, **update})
        while self.worker.send_one():
            pass

    def click(self, message_id, actor=42, row=0, chat=42, column=0):
        sent = self.sent[message_id - 1]
        data = sent["reply_markup"]["inline_keyboard"][row][column]["callback_data"]
        self.process(callback_query={
            "id": str(self.update_id), "from": {"id": actor}, "data": data,
            "message": {"message_id": message_id, "from": {"id": 123},
                        "chat": {"id": chat, "type": "private" if chat > 0 else "group"}},
        })

    def reply(self, text, message_id=None, chat=42, actor=42):
        message = {"chat": {"id": chat, "type": "private" if chat > 0 else "group"},
                   "from": {"id": actor}, "text": text}
        if message_id:
            message["reply_to_message"] = {"message_id": message_id}
        self.process(message=message)

    def test_repricing_requires_separate_consent_and_admin_can_propose(self):
        self.reply("/start")
        self.click(1, row=2)
        self.click(2, row=4)
        self.reply("14.11.2026 15:00", message_id=3)
        self.assertIn("13 500 ₽", self.sent[-1]["text"])
        self.assertFalse(any(msg["chat_id"] == -100 for msg in self.sent))
        self.click(4)
        self.assertIn("Отправить заявку", self.sent[-1]["text"])
        self.assertFalse(any(msg["chat_id"] == -100 for msg in self.sent))
        self.click(5)
        self.click(5)
        card_id = next(index for index, msg in enumerate(self.sent, 1) if msg["chat_id"] == -100)
        self.assertIn("14.11.2026 в 15:00 (UTC+03:00)", self.sent[card_id - 1]["text"])
        self.assertTrue(any("Telegram принял" in msg["text"] for msg in self.sent))
        self.click(card_id, actor=99, chat=-100)
        self.click(card_id, actor=77, chat=-100)
        self.assertTrue(any("взял запрос" in msg["text"] for msg in self.sent))
        self.click(len(self.sent), actor=77, chat=-100)
        self.reply("16.11.2026 19:00", message_id=len(self.sent), chat=-100, actor=77)
        self.assertIn("10 500 ₽", self.sent[-1]["text"])
        with self.repo.connect() as db:
            rows = db.execute("SELECT * FROM inquiries").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "proposal_ready")
            self.assertEqual(rows[0]["assigned_admin_id"], 77)
            self.assertEqual(json.loads(rows[0]["snapshot"])["price"]["tot"], 1350000)

        self.click(len(self.sent))  # Accept the proposed time.
        self.assertIn("16.11.2026 в 19:00 (UTC+03:00)", self.sent[-1]["text"])
        sent_count = len(self.sent)
        self.reply("/queue", chat=-100, actor=99)
        self.assertEqual(len(self.sent), sent_count)
        self.reply("/queue", chat=-100, actor=77)
        self.click(len(self.sent), actor=77, row=1, chat=-100)
        self.reply("Есть ли дети?", message_id=len(self.sent), chat=-100, actor=77)
        self.reply("Все взрослые", message_id=len(self.sent))
        self.assertIn("Все взрослые", self.sent[-1]["text"])
        self.click(len(self.sent), actor=77, row=0, chat=-100)
        self.assertIn("например 21.11 15:00", self.sent[-1]["text"])

    def test_share_after_send_uses_the_dated_revision_without_private_details(self):
        self.reply("/start")
        self.click(1, row=2)
        self.click(2, row=4)
        self.reply("12.11.2026 10:00", message_id=3)
        self.click(4)
        saved = next(index for index, message in enumerate(self.sent, 1)
                     if "Ожидает доставки" in message["text"])
        self.click(saved)
        self.assertIn("Желаемое время: 12.11.2026 в 10:00 (UTC+03:00)", self.sent[-1]["text"])
        self.assertIn("9 000 ₽", self.sent[-1]["text"])
        self.assertNotIn("Ожидает доставки", self.sent[-1]["text"])
        self.assertNotIn("reply_markup", self.sent[-1])
        with self.repo.connect() as db:
            rows = db.execute("SELECT revision,visit_start FROM quote_revisions ORDER BY revision").fetchall()
            self.assertIsNone(rows[0]["visit_start"])
            self.assertEqual(rows[-1]["visit_start"], "2026-11-12T10:00:00+03:00")

    def test_back_from_time_preserves_quote_and_invalidates_old_buttons(self):
        self.reply("/start")
        self.click(1, row=2)
        self.click(2, row=4)
        self.click(3, column=1)
        self.click(4, row=2)
        self.click(4)
        self.assertEqual(len(self.sent), 5)
        self.click(5, row=1)
        self.reply("13.11", message_id=6)
        self.click(7)
        self.assertIn("13.11.2026 в 10:00 (UTC+03:00)", self.sent[-1]["text"])
        self.assertIn("Баня на 3 часа · 5 взрослых", self.sent[-1]["text"])

    def test_editing_visit_invalidates_the_previous_send_confirmation(self):
        self.reply("/start")
        self.click(1, row=2)
        self.click(2, row=4)
        self.reply("12.11.2026 10:00", message_id=3)
        self.assertIn("Баня на 3 часа · 5 взрослых", self.sent[-1]["text"])
        self.click(4, row=1)
        self.click(4)  # Old send button, after choosing to edit.
        self.assertEqual(len(self.sent), 5)
        self.click(5, column=1)  # Tomorrow
        self.click(6, column=1)  # 15:00
        self.assertIn("10 500 ₽", self.sent[-1]["text"])
        self.click(7)  # Accept the new price.
        self.assertFalse(any(message["chat_id"] == -100 for message in self.sent))
        self.click(8)  # Explicitly send the corrected visit.
        cards = [message["text"] for message in self.sent if message["chat_id"] == -100]
        self.assertEqual(len(cards), 1)
        self.assertIn("12.11.2026 в 15:00 (UTC+03:00)", cards[0])

    def test_configured_venue_timezone_controls_day_boundary_and_display(self):
        with patch("garmonia_demo.application.quotes.load_catalog",
                   return_value={**self.quotes.catalog, "timezone": "Asia/Omsk"}):
            other_venue = Quotes()
        now = int(datetime(2026, 11, 10, 19, 30, tzinfo=UTC).timestamp())
        result = estimate_date(other_venue, "сегодня 10:00", [0, 5, 0, 0, 0], now)
        self.assertEqual(result["start"], "2026-11-11T10:00:00+06:00")
        self.assertEqual(date_label(result), "11.11.2026 в 10:00 (UTC+06:00)")
        with self.assertRaises(ValueError):
            estimate_date(self.quotes, "сегодня 10:00", [0, 5, 0, 0, 0], now)

    def test_moscow_date_boundaries_and_manual_prices(self):
        with self.assertRaises(ValueError):
            estimate_date(self.quotes, "11.11.2026 10:00", [0, 5, 0, 0, 0], self.now)
        self.assertEqual(estimate_date(self.quotes, "09.02.2027 10:00",
                                      [0, 5, 0, 0, 0], self.now)["selection"][0], 0)
        with self.assertRaises(ValueError):
            estimate_date(self.quotes, "10.02.2027 10:00", [0, 5, 0, 0, 0], self.now)
        result = estimate_date(self.quotes, "12.11.2026 14:00", [0, 6, 2, 0, 0], self.now)
        self.assertEqual(result["price"]["lines"], [900000, 50000, 650000, 0])
        self.assertEqual(result["price"]["tot"], 1600000)

    def test_date_and_time_buttons_reach_consent_without_typing(self):
        self.reply("/start")
        self.click(1, row=2)
        self.click(2, row=4)
        self.click(3, column=1)  # Tomorrow
        self.assertIn("12.11.2026", self.sent[-1]["text"])
        self.click(4)  # 10:00
        self.assertIn("12.11.2026 в 10:00 (UTC+03:00)", self.sent[-1]["text"])
        self.assertIn("Отправить заявку", self.sent[-1]["text"])
        self.assertTrue(all(message["chat_id"] == 42 for message in self.sent))

    def test_custom_date_without_year_and_custom_time(self):
        self.reply("/start")
        self.click(1, row=2)
        self.click(2, row=4)
        self.click(3, row=1)  # Another date
        self.reply("12/11", message_id=4)
        self.click(5, row=1)  # Another time
        self.reply("14.30", message_id=6)
        self.assertIn("12.11.2026 в 14:30 (UTC+03:00)", self.sent[-1]["text"])
        self.assertIn("9 000 ₽", self.sent[-1]["text"])

    def test_cottage_request_keeps_details_and_has_no_bath_total(self):
        widget = WidgetAdapter(self.quotes, "<p>Fake widget</p>", self.inquiries)
        self.poller.handler = QuoteHandlers(self.quotes, widget, self.inquiries)
        self.reply("/start")
        self.assertEqual(len(self.sent), 2)
        widget_id = len(self.sent)
        self.process(widget_query={
            "id": "cottage", "from": {"id": 42}, "chat": {"id": 42, "type": "private"},
            "message_id": widget_id, "type": {"type": "data"},
            "data": "s2|v3|p0|g5|t0|r0|q0|a4|e0|nCottage",
        })
        self.assertIn("Коттедж", self.sent[-1]["text"])
        self.reply("4 взрослых, 2 ночи", message_id=widget_id + 1)
        self.click(widget_id + 2, column=1)
        self.assertIn("Заезд с 16:00, выезд до 12:00", self.sent[-1]["text"])
        self.assertEqual(self.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["text"], "16:00")
        self.click(widget_id + 3)
        self.assertIn("4 взрослых, 2 ночи", self.sent[-1]["text"])
        self.assertFalse(any(message["chat_id"] == -100 for message in self.sent))
        self.click(widget_id + 4)
        card = next(message["text"] for message in self.sent if message["chat_id"] == -100)
        self.assertIn("4 взрослых, 2 ночи", card)
        self.assertIn("16:00 (UTC+03:00)", card)
        self.assertNotIn("₽", card)
        self.assertNotIn("Базовое посещение", card)
        self.reply("/start")
        state = json.loads(self.sent[-1]["chat_data"])
        self.assertEqual(state["d"][3:7], [5, 0, 0, 0])
        self.process(widget_query={
            "id": "requests", "from": {"id": 42}, "chat": {"id": 42, "type": "private"},
            "message_id": len(self.sent), "type": {"type": "data"},
            "data": "s2|v3|p0|g5|t0|r0|q0|a5|e0|nRequests",
        })
        self.assertIn("№1 · Коттедж", self.sent[-1]["text"])
        before_history = len(self.sent)
        self.process(widget_query={
            "id": "history", "from": {"id": 42}, "chat": {"id": 42, "type": "private"},
            "message_id": before_history - 1, "type": {"type": "data"},
            "data": "s2|v3|p0|g5|t0|r0|q0|a7|e0|nHistory",
        })
        self.assertEqual(len(self.sent), before_history)
        with self.repo.connect() as db:
            response = db.execute("SELECT answer FROM widget_operations WHERE nonce='History'").fetchone()
            self.assertIn("№1 · Коттедж", json.loads(response["answer"])["history"])
            inquiry = db.execute("SELECT kind,snapshot FROM inquiries").fetchone()
            self.assertEqual(inquiry["kind"], "manual")
            snapshot = json.loads(inquiry["snapshot"])
            self.assertEqual(snapshot["product"], "cottage")
            self.assertEqual(snapshot["price"]["lines"], [None] * 4)
            self.assertIsNone(snapshot["price"]["tot"])

    def test_widget_opens_date_for_the_saved_quote_once_on_retry(self):
        widget = WidgetAdapter(self.quotes, "<p>Fake widget</p>", self.inquiries)
        self.poller.handler = QuoteHandlers(self.quotes, widget, self.inquiries)
        self.reply("/start")
        query = {"id": "save", "from": {"id": 42}, "chat": {"id": 42, "type": "private"},
                 "message_id": len(self.sent), "type": {"type": "data"}}
        self.process(widget_query={**query, "data": "s2|v3|p0|g5|t0|r0|q0|a1|e0|nSave"})
        wrong = "s2|v3|p0|g6|t0|r0|q0|a2|e1|nDirty"
        self.process(widget_query={**query, "id": "dirty", "data": wrong})
        action = "s2|v3|p0|g5|t0|r0|q0|a2|e1|nDate"
        self.process(widget_query={**query, "id": "date", "data": action})
        self.process(widget_query={**query, "id": "retry", "data": action})
        prompts = [message for message in self.sent if "На какую дату" in message.get("text", "")]
        self.assertEqual(len(prompts), 1)
        with self.repo.connect() as db:
            row = db.execute("SELECT answer FROM widget_operations WHERE nonce='Date'").fetchone()
            self.assertEqual(json.loads(row["answer"])["next"], "chat")
            self.assertEqual(db.execute("SELECT count(*) FROM inquiries").fetchone()[0], 0)

    def test_widget_renews_expired_price_and_waits_for_changed_price_consent(self):
        widget = WidgetAdapter(self.quotes, "<p>Fake widget</p>", self.inquiries)
        self.poller.handler = QuoteHandlers(self.quotes, widget, self.inquiries)
        self.reply("/start")

        def query(message_id, version, action, revision, nonce):
            self.process(widget_query={
                "id": nonce, "from": {"id": 42}, "chat": {"id": 42, "type": "private"},
                "message_id": message_id, "type": {"type": "data"},
                "data": f"s{self.quotes.version[0]}|v{version}|p0|g5|t0|r0|q0|a{action}|e{revision}|n{nonce}",
            })

        def reply_state(nonce):
            with self.repo.connect() as db:
                answer = db.execute("SELECT answer FROM widget_operations WHERE nonce=?", (nonce,)).fetchone()
                return json.loads(answer["answer"])["state"]

        widget_id = len(self.sent)
        query(widget_id, 3, 1, 0, "Save")
        self.now += 900
        query(widget_id, 3, 0, 1, "Renew")
        renewed = reply_state("Renew")
        self.assertEqual((renewed["qr"], renewed["tot"], renewed["price"]), (2, 900000, "current"))

        self.quotes.catalog["price_version"] = 4
        self.quotes.catalog["tariff_profiles"][0]["hourly_amount"] = 320000
        self.quotes.version = (2, 4)
        self.quotes.terms["base"][0] = 960000
        self.reply("/start")
        new_widget = len(self.sent)
        query(new_widget, 4, 0, 0, "Offer")
        offer = reply_state("Offer")
        self.assertEqual((offer["qr"], offer["tot"], offer["offer"]), (2, 900000, 960000))
        query(new_widget, 4, 3, 1, "Accept")
        accepted = reply_state("Accept")
        self.assertEqual((accepted["qr"], accepted["tot"]), (3, 960000))
        with self.repo.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM inquiries").fetchone()[0], 0)

    def test_special_condition_at_standard_time_requires_manual_estimate(self):
        self.reply("/start")
        self.click(1, row=2)
        self.click(2, row=5)
        self.reply("Нужна другая длительность", message_id=3)
        self.click(4, column=1)
        self.click(5)
        self.assertIn("стоимость уточнит администратор", self.sent[-1]["text"])
        self.click(6)  # Accept the manual estimate.
        self.assertFalse(any(message["chat_id"] == -100 for message in self.sent))
        self.click(7)
        card = next(message["text"] for message in self.sent if message["chat_id"] == -100)
        self.assertIn("Нужна другая длительность", card)
        self.assertNotIn("Итого", card)

    def test_uncertain_card_can_be_recovered_without_the_original_message(self):
        self.reply("/start")
        self.click(1, row=2)
        self.click(2, row=4)
        self.reply("12.11.2026 10:00", message_id=3)
        self.card_error = TelegramError("simulated lost send response")
        self.click(4)
        self.assertIn("не подтверждена", self.sent[-1]["text"])
        self.reply("/delivery", chat=-100, actor=77)
        self.click(len(self.sent), chat=-100, actor=77)
        self.assertIn("первая карточка", self.sent[-1]["text"])
        self.click(len(self.sent), chat=-100, actor=77)
        with self.repo.connect() as db:
            row = db.execute(
                "SELECT i.id,i.status,c.generation FROM inquiries i JOIN inquiry_cards c ON c.inquiry_id=i.id"
            ).fetchone()
            self.assertEqual(tuple(row), (1, "delivered", 1))
            self.assertEqual(db.execute("SELECT count(*) FROM inquiries").fetchone()[0], 1)

    def test_rate_limit_waits_at_least_telegram_retry_after(self):
        self.reply("/start")
        self.click(1, row=2)
        self.click(2, row=4)
        self.reply("12.11.2026 10:00", message_id=3)
        self.card_error = TelegramError("simulated HTTP 429", definite=True, retry_after=20)
        self.click(4)
        self.now += 19
        self.assertFalse(self.worker.send_one())
        self.now += 1
        self.assertTrue(self.worker.send_one())
        self.assertEqual(self.sent[-1]["chat_id"], -100)

    def test_restart_marks_interrupted_send_uncertain_and_notifies_once(self):
        self.reply("/start")
        self.click(1, row=2)
        self.click(2, row=4)
        self.reply("12.11.2026 10:00", message_id=3)
        self.card_error = RuntimeError("simulated exit during network send")
        with self.assertRaisesRegex(RuntimeError, "simulated exit"):
            self.click(4)

        self.now += 30
        restarted = Repository(self.repo.path)
        restarted.purge(self.now)
        worker = Worker(restarted, self.call, lambda: self.now)
        while worker.send_one():
            pass
        self.assertFalse(any(message["chat_id"] == -100 for message in self.sent))
        notices = [message for message in self.sent if "пока не подтверждена" in message["text"]]
        self.assertEqual(len(notices), 1)
        self.reply("/delivery", chat=-100, actor=77)
        self.click(len(self.sent), chat=-100, actor=77)
        self.assertIn("12.11.2026 в 10:00 (UTC+03:00)", self.sent[-1]["text"])
        self.assertIn("9 000 ₽", self.sent[-1]["text"])

    def test_late_delivery_acknowledgement_cannot_revive_cancelled_inquiry(self):
        self.reply("/start")
        self.click(1, row=2)
        self.click(2, row=4)
        self.reply("12.11.2026 10:00", message_id=3)

        def delayed_call(method, payload, timeout):
            if method == "sendMessage" and payload["chat_id"] == -100:
                with self.repo.write() as db:
                    inquiry = self.inquiries.lookup(db, 1, self.now)
                    self.inquiries.transition(db, (0, self.update_id, self.now), inquiry, 42, "cancelled")
            return self.call(method, payload, timeout)

        self.worker.call = delayed_call
        self.click(4)
        self.assertFalse(any("Telegram принял" in message["text"] for message in self.sent))
        with self.repo.connect() as db:
            row = self.inquiries.lookup(db, 1, self.now)
            self.assertEqual(row["status"], "cancelled")
            self.assertIsNone(row["remote_message_id"])

    def test_admin_card_from_another_run_cannot_claim_a_reused_number(self):
        self.reply("/start")
        self.click(1, row=2)
        self.click(2, row=4)
        self.reply("12.11.2026 10:00", message_id=3)
        self.click(4)
        card = next(index for index, msg in enumerate(self.sent, 1) if msg["chat_id"] == -100)
        self.process(callback_query={
            "id": "old-card", "from": {"id": 77}, "data": "adm:1:1:claim:0000000000000000",
            "message": {"message_id": card + 100, "from": {"id": 123},
                        "chat": {"id": -100, "type": "group"}},
        })
        with self.repo.connect() as db:
            self.assertIsNone(self.inquiries.lookup(db, 1, self.now)["assigned_admin_id"])
        self.click(card, actor=77, chat=-100)
        with self.repo.connect() as db:
            self.assertEqual(self.inquiries.lookup(db, 1, self.now)["assigned_admin_id"], 77)

    def test_two_authorized_admins_click_the_same_card_only_one_claims(self):
        self.inquiries.admin_ids.add(78)
        self.reply("/start")
        self.click(1, row=2)
        self.click(2, row=4)
        self.reply("12.11.2026 10:00", message_id=3)
        self.click(4)
        card = next(index for index, msg in enumerate(self.sent, 1) if msg["chat_id"] == -100)
        self.click(card, actor=78, chat=-100)
        self.click(card, actor=77, chat=-100)
        with self.repo.connect() as db:
            inquiry = self.inquiries.lookup(db, 1, self.now)
            self.assertEqual((inquiry["assigned_admin_id"], inquiry["version"]), (78, 2))
            claims = db.execute(
                "SELECT actor_id FROM inquiry_events WHERE inquiry_id=1 AND action='in_review'"
            ).fetchall()
            self.assertEqual([row["actor_id"] for row in claims], [78])
        notices = [message for message in self.sent if "Администратор взял запрос" in message["text"]]
        self.assertEqual(len(notices), 1)

    def test_owner_can_reopen_and_cancel_claimed_request(self):
        self.reply("/start")
        self.click(1, row=2)
        self.click(2, row=4)
        self.reply("12.11.2026 10:00", message_id=3)
        self.click(4)
        card = next(index for index, msg in enumerate(self.sent, 1) if msg["chat_id"] == -100)
        self.click(card, actor=77, chat=-100)

        self.reply("/requests", chat=99, actor=99)
        self.assertIn("пока нет запросов", self.sent[-1]["text"])
        self.reply("/requests")
        self.assertIn("Администратор взял запрос в работу", self.sent[-1]["text"])
        self.click(len(self.sent))
        cancel = len(self.sent)
        self.click(cancel)
        self.click(cancel)
        self.click(card, actor=77, chat=-100)
        self.reply("/requests")
        self.assertIn("Запрос отменён", self.sent[-1]["text"])
        with self.repo.connect() as db:
            events = [row[0] for row in db.execute("SELECT action FROM inquiry_events ORDER BY version")]
            self.assertEqual(events, ["submitted", "in_review", "cancelled"])
        notices = [message for message in self.sent if "Клиент отменил" in message["text"]]
        self.assertEqual(len(notices), 1)
