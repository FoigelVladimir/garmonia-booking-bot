import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from garmonia_demo.application.inquiries import Inquiries
from garmonia_demo.application.quotes import Quotes
from garmonia_demo.domain.pricing import visit_totals
from garmonia_demo.storage.repository import Repository
from garmonia_demo.telegram.widget_adapter import WidgetAdapter
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.telegram.transport import TelegramError


class VisitTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Repository(Path(folder.name) / 'demo.sqlite3')
        self.quotes = Quotes()
        self.now = int(datetime(2026, 11, 11, 11, tzinfo=self.quotes.timezone).timestamp())
        self.inquiries = Inquiries(self.quotes, -100, {77}, 123, legacy_telegram=True)
        self.widget = WidgetAdapter(self.quotes, '<html>', self.inquiries)
        self.day = lambda value: (date.fromisoformat(value) - date(1970, 1, 1)).days
        self.draft = [2, self.day('2026-11-14'), 38, 5, 2, 1, 1,
                      self.day('2026-11-13'), 10, 2, 0, 2, 0, 3]
        self.open(1)

    def open(self, message):
        with self.repo.write() as db:
            _, token = self.quotes.open(db, 42, self.now)
            source = db.execute('SELECT * FROM sessions WHERE token=?', (token,)).fetchone()
            self.widget.send(db, 0, message, source, self.now)
            db.execute('DELETE FROM sessions WHERE token=?', (token,))
            pending = db.execute('SELECT token FROM sessions WHERE message_id IS NULL ORDER BY rowid DESC LIMIT 1').fetchone()[0]
            db.execute('UPDATE sessions SET message_id=? WHERE token=?', (message, pending))

    def request(self, op, draft=None, *, expected=0, nonce='Test', message=1):
        raw = 'b4' + op + '|'.join(map(str, [nonce, expected, *(draft or self.draft)]))
        with self.repo.write() as db:
            result = self.widget.handle(db, 0, 1, {'id': nonce, 'from': {'id': 42},
                'chat': {'id': 42, 'type': 'private'}, 'message_id': message,
                'type': {'type': 'data'}, 'data': raw}, self.now)
        return json.loads(result)

    def test_initial_state_has_clean_noon_and_small_transport(self):
        with self.repo.connect() as db:
            qid = db.execute('SELECT quote_id FROM sessions WHERE message_id=1').fetchone()[0]
            state = self.widget.state(db, qid, None, [0, 5, 0, 0, 0], 0, self.now)
        self.assertEqual(state['d'][2], 24)
        self.assertEqual(state['tot'], 900000)
        self.assertNotIn('terms', state)
        self.assertLessEqual(len(json.dumps(state).encode()), 600)

    def test_full_visit_save_reopen_and_share(self):
        saved = self.request('D')
        self.assertEqual(saved['state']['d'], self.draft)
        self.assertTrue(saved['state']['full'])
        self.open(2)
        with self.repo.connect() as db:
            qid = db.execute('SELECT quote_id FROM sessions WHERE message_id=2').fetchone()[0]
            selection = json.loads(db.execute('SELECT selection FROM sessions WHERE message_id=2').fetchone()[0])
            state = self.widget.state(db, qid, 1, selection, 0, self.now)
            text = self.quotes.share(db, qid, 1)
            self.assertEqual(db.execute('SELECT count(*) FROM inquiries').fetchone()[0], 0)
        self.assertEqual(state['d'], self.draft)
        self.assertIn('14.11.2026', text)
        self.assertIn('13.11.2026', text)
        self.assertIn('78 500', text)

    def test_save_replay_does_not_create_revision(self):
        first = self.request('D')
        self.assertEqual(first, self.request('D'))
        with self.repo.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM quote_revisions').fetchone()[0], 1)

    def test_share_rejects_unsaved_date_change(self):
        self.request('D')
        changed = self.draft.copy()
        changed[1] += 1
        result = self.request('C', changed, expected=1)
        self.assertEqual(result['code'], 'unsaved')
        self.assertTrue(self.request('C', expected=1)['ok'])

    def test_other_message_does_not_overwrite_fresh_visit(self):
        self.open(2)
        self.request('D')
        changed = self.draft.copy()
        changed[4] = 3
        stale = self.request('D', changed, message=2)
        self.assertEqual(stale['code'], 'stale')
        self.assertEqual(stale['state']['d'], self.draft)

    def test_discount_dates_are_inclusive_and_mismatched_month_rejected(self):
        mismatch = self.draft.copy()
        mismatch[7] = self.day('2026-12-11')
        self.assertIn('даты проживания', self.request('R', mismatch)['message'])
        for offset in (0, 2):
            draft = self.draft.copy()
            draft[1] = draft[7] + offset
            self.assertTrue(self.request('R', draft, nonce='Day'+str(offset))['ok'])

    def test_pending_discount_never_reduces_main_total(self):
        self.request('D')
        with self.repo.connect() as db:
            snapshot = json.loads(db.execute('SELECT visit_draft FROM quote_revisions').fetchone()[0])['snapshot']
        self.assertEqual(visit_totals(snapshot)[0], 7850000)
        snapshot['discounts']['bath']['status'] = 'confirmed'
        self.assertEqual(visit_totals(snapshot)[0], 7647500)
        snapshot['discounts']['bath']['status'] = 'declined'
        self.assertEqual(visit_totals(snapshot)[0], 7850000)

    def test_sent_state_survives_reopening(self):
        self.request('R')
        result = self.request('S')
        self.assertIn('Предварительный расчёт сохранён', result['review'])
        with self.repo.write() as db:
            self.inquiries.reply(db, (0, 100, self.now), {
                'chat': {'id': 42, 'type': 'private'},
                'from': {'id': 42},
                'text': 'Иван +79991234567',
            })
        self.open(2)
        with self.repo.connect() as db:
            qid = db.execute('SELECT quote_id FROM sessions WHERE message_id=2').fetchone()[0]
            row = db.execute('SELECT current_revision FROM quotes WHERE id=?', (qid,)).fetchone()
            selection = json.loads(db.execute('SELECT selection FROM sessions WHERE message_id=2').fetchone()[0])
            self.assertEqual(self.widget.state(db, qid, row[0], selection, 0, self.now)['sent'], 1)

    def test_cottage_only_has_correct_product_and_complete_snapshot(self):
        draft = self.draft.copy()
        draft[0], draft[11] = 1, 0
        self.assertTrue(self.request('D', draft)['ok'])
        self.assertTrue(self.request('R', draft, expected=1, nonce='Only')['ok'])
        res = self.request('S', draft, expected=1, nonce='Only')
        self.assertIn('Предварительный расчёт сохранён', res['review'])
        with self.repo.write() as db:
            self.inquiries.reply(db, (0, 100, self.now), {
                'chat': {'id': 42, 'type': 'private'},
                'from': {'id': 42},
                'text': 'Иван +79991234567',
            })
        with self.repo.connect() as db:
            snapshot = json.loads(db.execute('SELECT snapshot FROM inquiries').fetchone()[0])
            self.assertEqual(snapshot['product'], 'cottage')
            row = db.execute('SELECT visit_draft FROM quote_revisions ORDER BY revision DESC LIMIT 1').fetchone()
            self.assertEqual(json.loads(row[0])['d'], draft)

    def test_new_calculation_does_not_erase_previous_inquiry(self):
        self.request('R')
        sent = self.request('S')
        with self.repo.write() as db:
            self.inquiries.reply(db, (0, 100, self.now), {
                'chat': {'id': 42, 'type': 'private'},
                'from': {'id': 42},
                'text': 'Иван +79991234567',
            })
        fresh = self.request('N', expected=2, nonce='New')
        self.assertIsNone(fresh['state']['sent'])
        self.assertIsNone(fresh['state']['qr'])
        self.assertNotEqual(fresh['state']['qid'], sent['state']['qid'])
        self.assertEqual(fresh['state']['d'][2], 24)
        self.assertEqual(self.request('S')['code'], 'stale')
        with self.repo.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inquiries').fetchone()[0], 1)

    def test_fallback_does_not_reduce_full_visit_to_basic_bath(self):
        draft = self.draft.copy()
        draft[0], draft[11] = 1, 0
        self.request('D', draft)
        with self.repo.write() as db:
            screen, token = self.quotes.open(db, 42, self.now)
            db.execute('UPDATE sessions SET message_id=3 WHERE token=?', (token,))
            self.assertIn('Коттедж', screen['text'])
            labels = [b['text'] for row in screen['reply_markup']['inline_keyboard'] for b in row]
            self.assertNotIn('Тариф', labels)
            self.assertIn('Новый расчёт на кнопках', labels)
            _, outbound = self.quotes.action(db, 42, 3, token, 'new_buttons', self.now)
            self.assertIn('Баня на 3 часа', outbound[0]['text'])
            replay, repeated = self.quotes.action(db, 42, 3, token, 'new_buttons', self.now)
            self.assertIsNone(repeated)
            self.assertIn('уже открыт', replay)

    def test_widget_rejection_keeps_a_real_fallback_button(self):
        calls = []
        def call(method, payload, timeout):
            calls.append((method, payload))
            if method == 'sendWidget':
                raise TelegramError('unsupported', definite=True)
            return {'message_id': 99}
        with self.repo.write() as db:
            db.execute('UPDATE delivery_jobs SET released=1')
        worker = Worker(self.repo, call, lambda: self.now)
        self.assertTrue(worker.send_one())
        self.assertTrue(worker.send_one())
        self.assertEqual(calls[-1][1]['reply_markup']['inline_keyboard'][0][0]['text'], 'Запись без виджета')
        with self.repo.write() as db:
            QuoteHandlers(self.quotes, self.widget, self.inquiries)(db, 0, {'update_id': 3,
                'callback_query': {'id': 'fallback', 'from': {'id': 42}, 'data': 'buttons',
                'message': {'message_id': 99, 'chat': {'id': 42, 'type': 'private'}}}}, self.now)
            self.assertTrue(db.execute("SELECT count(*) FROM delivery_jobs WHERE method='sendMessage'").fetchone()[0])

    def test_bath_rules_header_button_and_relocation(self):
        # Opening rules must preserve a draft without saving a quote revision.
        res = self.request('P')
        self.assertTrue(res['ok'])
        with self.repo.connect() as db:
            job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()
            payload = json.loads(job[0])
            self.assertIn("Правила банного комплекса «Гармония»", payload["text"])
            self.assertEqual(payload["reply_markup"]["inline_keyboard"][0][0]["text"], "Вернуться к виджету")
            callback = payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            self.assertEqual(db.execute("SELECT count(*) FROM quote_revisions").fetchone()[0], 0)

        # 2. Clicking "Вернуться к виджету" deletes previous widget message and sends fresh widget
        with self.repo.write() as db:
            handler = QuoteHandlers(self.quotes, self.widget, self.inquiries)
            handler(db, 0, {
                'update_id': 999,
                'callback_query': {
                    'id': 'cb1',
                    'from': {'id': 42},
                    'data': callback,
                    'message': {'message_id': 100, 'chat': {'id': 42, 'type': 'private'}}
                }
            }, self.now)
            deleted = db.execute("SELECT * FROM delivery_jobs WHERE method='deleteMessage'").fetchone()
            self.assertIsNotNone(deleted)
            relocated = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendWidget' ORDER BY id DESC LIMIT 1").fetchone()
            restored = json.loads(json.loads(relocated[0])["chat_data"])
            self.assertEqual(restored["d"], self.draft)
            self.assertFalse(restored["full"])

    def test_start_opens_widget_while_comment_or_contact_is_pending(self):
        self.assertTrue(self.request("R")["ok"])
        self.assertTrue(self.request("S")["ok"])
        handler = QuoteHandlers(self.quotes, self.widget, self.inquiries)
        with self.repo.write() as db:
            for index, kind in enumerate(("client_comment", "contact_details"), 1):
                prompt = db.execute("SELECT * FROM inquiry_prompts WHERE kind=?", (kind,)).fetchone()
                update_id = 100 + index
                handler(db, 0, {"update_id": update_id, "message": {
                    "message_id": update_id, "chat": {"id": 42, "type": "private"},
                    "from": {"id": 42}, "text": "/start",
                }}, self.now)
                methods = [row[0] for row in db.execute(
                    "SELECT method FROM delivery_jobs WHERE update_id=? ORDER BY id", (update_id,)
                )]
                self.assertEqual(methods, ["sendMessage", "sendWidget"])
                saved = db.execute("SELECT kind,data FROM inquiry_prompts WHERE token=?",
                                   (prompt["token"],)).fetchone()
                self.assertEqual((saved["kind"], saved["data"]), (kind, prompt["data"]))
                if kind == "client_comment":
                    self.inquiries.prompt_contact_details(db, (0, 200, self.now), prompt,
                                                          json.loads(prompt["data"])["snapshot"])

    def test_post_widget_comment_skip_and_contact_details(self):
        self.request('R')
        result = self.request('S')
        self.assertIn('Предварительный расчёт сохранён! Ответьте на вопросы бота ниже для завершения заявки 💬', result['review'])

        with self.repo.write() as db:
            job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()
            payload = json.loads(job[0])
            self.assertIn("Оставьте комментарий или задайте вопрос к заявке", payload["text"])
            self.assertEqual(payload["reply_markup"]["inline_keyboard"][0][0]["text"], "Пропустить")
            cb_data = payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

            # Click "Пропустить"
            handler = QuoteHandlers(self.quotes, self.widget, self.inquiries)
            handler(db, 0, {
                'update_id': 200,
                'callback_query': {
                    'id': 'cb_skip',
                    'from': {'id': 42},
                    'data': cb_data,
                    'message': {'message_id': 50, 'chat': {'id': 42, 'type': 'private'}}
                }
            }, self.now)

            # Check prompt for contact details was sent
            next_job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIn("Укажите одним сообщением ваше Имя и номер телефона", json.loads(next_job[0])["text"])

            # Send Name and Phone
            handler(db, 0, {
                'update_id': 201,
                'message': {
                    'message_id': 51,
                    'chat': {'id': 42, 'type': 'private'},
                    'from': {'id': 42},
                    'text': 'Иван +79991234567'
                }
            }, self.now)

            # Verify inquiry created
            inquiry = db.execute("SELECT * FROM inquiries ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIsNotNone(inquiry)
            snapshot = json.loads(inquiry["snapshot"])
            self.assertEqual(snapshot["client_name"], "Иван")
            self.assertEqual(snapshot["client_phone"], "+79991234567")
            self.assertEqual(snapshot.get("note", ""), "")

            # Verify admin card has no comment field
            admin_msg = [json.loads(r[0]) for r in db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage'").fetchall() if json.loads(r[0])["chat_id"] == -100][-1]
            self.assertNotIn("Комментарий:", admin_msg["text"])
            self.assertIn("Клиент: Иван (+79991234567)", admin_msg["text"])
            self.assertIn("Расчёт является предварительным", admin_msg["text"])

    def test_post_widget_comment_text_and_contact_details(self):
        self.request('R', nonce='Com')
        result = self.request('S', nonce='Com')
        self.assertIn('Предварительный расчёт сохранён', result['review'])

        with self.repo.write() as db:
            handler = QuoteHandlers(self.quotes, self.widget, self.inquiries)
            # Send comment text
            handler(db, 0, {
                'update_id': 300,
                'message': {
                    'message_id': 60,
                    'chat': {'id': 42, 'type': 'private'},
                    'from': {'id': 42},
                    'text': 'Хотим пихту в чан'
                }
            }, self.now)

            # Check prompt for contact details was sent
            next_job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIn("Укажите одним сообщением ваше Имя и номер телефона", json.loads(next_job[0])["text"])

            # Send Name and Phone
            handler(db, 0, {
                'update_id': 301,
                'message': {
                    'message_id': 61,
                    'chat': {'id': 42, 'type': 'private'},
                    'from': {'id': 42},
                    'text': 'Ольга 89111234567'
                }
            }, self.now)

            # Verify inquiry created
            inquiry = db.execute("SELECT * FROM inquiries ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIsNotNone(inquiry)
            snapshot = json.loads(inquiry["snapshot"])
            self.assertEqual(snapshot["client_name"], "Ольга")
            self.assertEqual(snapshot["client_phone"], "+79111234567")
            self.assertEqual(snapshot["note"], "Хотим пихту в чан")

            # Verify admin card has comment field
            admin_msg = [json.loads(r[0]) for r in db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage'").fetchall() if json.loads(r[0])["chat_id"] == -100][-1]
            self.assertIn("Комментарий: Хотим пихту в чан", admin_msg["text"])
            self.assertIn("Клиент: Ольга (+79111234567)", admin_msg["text"])
            self.assertIn("Расчёт является предварительным", admin_msg["text"])


if __name__ == '__main__':
    unittest.main()
