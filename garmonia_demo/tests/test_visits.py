import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from garmonia_demo.application.inquiries import Inquiries
from garmonia_demo.application.quotes import Quotes
from garmonia_demo.domain.pricing import visit_totals
from garmonia_demo.domain.visit import VisitDraft, cottage_min_nights
from garmonia_demo.storage.repository import Repository
from garmonia_demo.telegram.widget_adapter import WidgetAdapter
from garmonia_demo.telegram.handlers import QuoteHandlers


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

    def test_summer_minimum_nights_at_season_boundaries(self):
        for day, minimum in (('2026-05-31', 1), ('2026-06-01', 2),
                             ('2026-08-31', 2), ('2026-09-01', 1)):
            with self.subTest(day=day):
                self.assertEqual(cottage_min_nights(date.fromisoformat(day)), minimum)
                for mode in (1, 2):
                    draft = list(self.draft)
                    draft[0], draft[7], draft[9] = mode, self.day(day), 1
                    clean = VisitDraft.sanitize(draft, self.day('2026-05-01'), 180)
                    self.assertEqual(clean.nights, minimum)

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
        self.assertNotIn('(UTC', text)
        self.assertIn('13.11.2026', text)
        self.assertIn('78 500', text)
        self.assertIn('≈ 4 295 ₽ баня (на 5) + 5 500 ₽ дом (на 10)', text)
        self.assertIn('≈ 9 795 ₽ с человека', text)

    def test_save_replay_does_not_create_revision(self):
        first = self.request('D')
        self.assertEqual(first, self.request('D'))
        with self.repo.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM quote_revisions').fetchone()[0], 1)

    def test_widget_clamps_query_and_restored_draft(self):
        invalid = [2, self.draft[1] - 100, -1, -2, -1, -1, -1,
                   self.draft[7] - 100, -2, 0, -1, 0, 0, -3]
        tomorrow = self.day('2026-11-12')
        expected = [2, tomorrow, 20, 2, 0, 0, 0, tomorrow, 1, 1, 0, 0, 0, 3]
        saved = self.request('D', invalid)
        self.assertEqual(saved['state']['d'], expected)
        self.assertGreater(saved['state']['tot'], 0)
        with self.repo.write() as db:
            row = db.execute('SELECT quote_id, selection, visit_draft, breakdown FROM quote_revisions').fetchone()
            draft = json.loads(row['visit_draft'])
            draft['d'] = invalid
            price = json.loads(row['breakdown'])
            price.update(lines=[-100, -10, 0, 0], tot=-110, pp=-1, rem=-100)
            db.execute('UPDATE quote_revisions SET visit_draft=?, breakdown=?',
                       (json.dumps(draft), json.dumps(price)))
            state = self.widget.state(db, row['quote_id'], 1, json.loads(row['selection']), 0, self.now)
        self.assertEqual(state['d'], expected)
        self.assertFalse(state['full'])
        self.assertEqual([state[key] for key in ('tot', 'pp', 'rem')], [0, 0, 0])
        self.assertEqual(state['lines'], [0, 0, 0, 0])

    def test_share_splits_bath_and_cottage_per_guest(self):
        self.request('D')
        with self.repo.connect() as db:
            snapshot = json.loads(db.execute('SELECT visit_draft FROM quote_revisions').fetchone()[0])['snapshot']
        snapshot['selection'][1] = 10
        snapshot['price']['lines'] = [2470000, 0, 0, 0]
        snapshot['cottage'].update(guests=6, rent=5330000)
        snapshot['discounts'] = {}
        text = self.inquiries.share_guest_cost(snapshot)
        self.assertIn('≈ 2 470 ₽ баня (на 10) + 8 883 ₽ дом (на 6)', text)
        self.assertIn('≈ 11 353 ₽ с человека', text)
        snapshot['selection'][1] = snapshot['cottage']['guests'] = 8
        self.assertIn('≈ 9 750 ₽ с гостя', self.inquiries.share_guest_cost(snapshot))
        snapshot['discounts']['bath'] = {'status': 'confirmed', 'amount': 10000000}
        self.assertEqual(visit_totals(snapshot)[0], 5330000)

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
            token = db.execute("SELECT token FROM inquiry_prompts WHERE kind='contact_confirm' AND result_id IS NULL").fetchone()[0]
            self.inquiries.callback(db, (0, 101, self.now), {
                'from': {'id': 42},
                'data': f'i:{token}:confirm_contact',
                'message': {'message_id': 100, 'chat': {'id': 42, 'type': 'private'}},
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
            token = db.execute("SELECT token FROM inquiry_prompts WHERE kind='contact_confirm' AND result_id IS NULL").fetchone()[0]
            self.inquiries.callback(db, (0, 101, self.now), {
                'from': {'id': 42},
                'data': f'i:{token}:confirm_contact',
                'message': {'message_id': 100, 'chat': {'id': 42, 'type': 'private'}},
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
            token = db.execute("SELECT token FROM inquiry_prompts WHERE kind='contact_confirm' AND result_id IS NULL").fetchone()[0]
            self.inquiries.callback(db, (0, 101, self.now), {
                'from': {'id': 42},
                'data': f'i:{token}:confirm_contact',
                'message': {'message_id': 100, 'chat': {'id': 42, 'type': 'private'}},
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

    def test_old_inline_buttons_entry_still_works(self):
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
            self.assertTrue(payload["text"].startswith("📋 Правила отдыха «Гармония»\n\n"))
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

    def test_navigation_aborts_unfinished_input_without_saving_an_inquiry(self):
        self.assertTrue(self.request("R")["ok"])
        self.assertTrue(self.request("S")["ok"])
        handler = QuoteHandlers(self.quotes, self.widget, self.inquiries)
        with self.repo.write() as db:
            prompt = db.execute("SELECT * FROM inquiry_prompts WHERE kind='client_comment'").fetchone()
            cases = (
                ("client_comment", "/start", ["sendMessage", "sendWidget"]),
                ("contact_details", "🔥 Калькулятор", ["sendMessage", "sendWidget"]),
                ("contact_confirm", "📋 Мои заявки", ["sendMessage"]),
            )
            for index, (kind, command, expected) in enumerate(cases, 1):
                db.execute("UPDATE inquiry_prompts SET kind=?,expires_at=? WHERE token=?",
                           (kind, prompt["expires_at"], prompt["token"]))
                update_id = 100 + index
                handler(db, 0, {"update_id": update_id, "message": {
                    "message_id": update_id, "chat": {"id": 42, "type": "private"},
                    "from": {"id": 42}, "text": command,
                }}, self.now)
                methods = [row[0] for row in db.execute(
                    "SELECT method FROM delivery_jobs WHERE update_id=? ORDER BY id", (update_id,)
                )]
                self.assertEqual(methods, expected)
                saved = db.execute("SELECT kind,data,expires_at FROM inquiry_prompts WHERE token=?",
                                   (prompt["token"],)).fetchone()
                self.assertEqual(tuple(saved), (kind, prompt["data"], self.now))
            _, answer = handler(db, 0, {"update_id": 104, "callback_query": {
                "id": "stale", "data": f"i:{prompt['token']}:confirm_contact", "from": {"id": 42},
                "message": {"message_id": 103, "chat": {"id": 42, "type": "private"}},
            }}, self.now)
            self.assertEqual(answer, "Подтверждение устарело.")
            self.assertEqual(db.execute("SELECT count(*) FROM inquiries").fetchone()[0], 0)

    def test_post_widget_comment_skip_and_contact_details(self):
        self.request('R')
        result = self.request('S')
        self.assertIn('Предварительный расчёт сохранён! Ответьте на вопросы бота ниже для завершения заявки 💬', result['review'])

        with self.repo.write() as db:
            job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()
            payload = json.loads(job[0])
            self.assertIn("💬 Оставьте комментарий или пожелание к заявке", payload["text"])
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

            # Check confirmation prompt
            confirm_job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIn("Проверьте, пожалуйста, всё ли верно указано", json.loads(confirm_job[0])["text"])
            token = db.execute("SELECT token FROM inquiry_prompts WHERE kind='contact_confirm' AND result_id IS NULL").fetchone()[0]

            # Before confirmation, inquiry is not yet created
            self.assertIsNone(db.execute("SELECT * FROM inquiries").fetchone())

            # Confirm
            handler(db, 0, {
                'update_id': 202,
                'callback_query': {
                    'id': 'cb_confirm',
                    'from': {'id': 42},
                    'data': f'i:{token}:confirm_contact',
                    'message': {'message_id': 52, 'chat': {'id': 42, 'type': 'private'}}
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

            # Check confirmation prompt
            confirm_job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIn("Проверьте, пожалуйста, всё ли верно указано", json.loads(confirm_job[0])["text"])
            token = db.execute("SELECT token FROM inquiry_prompts WHERE kind='contact_confirm' AND result_id IS NULL").fetchone()[0]

            # Before confirmation, inquiry is not yet created
            self.assertIsNone(db.execute("SELECT * FROM inquiries").fetchone())

            # Confirm
            handler(db, 0, {
                'update_id': 202,
                'callback_query': {
                    'id': 'cb_confirm',
                    'from': {'id': 42},
                    'data': f'i:{token}:confirm_contact',
                    'message': {'message_id': 52, 'chat': {'id': 42, 'type': 'private'}}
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

    def test_contact_confirmation_happy_path(self):
        """Happy Path: Comment/Skip -> Name + Phone -> Bot asks confirmation -> Click [✅ Да, отправить заявку] -> inquiry created & job queued."""
        self.request('R', nonce='Hp')
        self.request('S', nonce='Hp')
        with self.repo.write() as db:
            handler = QuoteHandlers(self.quotes, self.widget, self.inquiries)
            # Skip comment
            token = db.execute("SELECT token FROM inquiry_prompts WHERE kind='client_comment'").fetchone()[0]
            handler(db, 0, {
                'update_id': 500,
                'callback_query': {
                    'id': 'cb_skip_hp', 'from': {'id': 42},
                    'data': f'i:{token}:skip_comment',
                    'message': {'message_id': 150, 'chat': {'id': 42, 'type': 'private'}}
                }
            }, self.now)

            # Send Name and Phone
            handler(db, 0, {
                'update_id': 501,
                'message': {
                    'message_id': 151, 'chat': {'id': 42, 'type': 'private'},
                    'from': {'id': 42}, 'text': 'Дмитрий +79123456789'
                }
            }, self.now)

            # Bot asks confirmation
            confirm_job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()
            payload = json.loads(confirm_job[0])
            self.assertIn("Проверьте, пожалуйста, всё ли верно указано:\nИмя: Дмитрий\nТелефон: +79123456789", payload["text"])
            self.assertEqual(payload["reply_markup"]["inline_keyboard"][0][0]["text"], "✅ Да, отправить заявку")
            self.assertEqual(payload["reply_markup"]["inline_keyboard"][1][0]["text"], "✏️ Изменить имя/телефон")

            # Prior to clicking confirmation, NO inquiry exists
            self.assertEqual(db.execute("SELECT count(*) FROM inquiries").fetchone()[0], 0)

            # Click [✅ Да, отправить заявку]
            cb_data = payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            handler(db, 0, {
                'update_id': 502,
                'callback_query': {
                    'id': 'cb_ok_hp', 'from': {'id': 42},
                    'data': cb_data,
                    'message': {'message_id': 152, 'chat': {'id': 42, 'type': 'private'}}
                }
            }, self.now)

            # Inquiry is finalized and card / appendSheetRow queued
            inquiry = db.execute("SELECT * FROM inquiries ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIsNotNone(inquiry)
            snapshot = json.loads(inquiry["snapshot"])
            self.assertEqual(snapshot["client_name"], "Дмитрий")
            self.assertEqual(snapshot["client_phone"], "+79123456789")

    def test_contact_confirmation_edit_path(self):
        """Edit Path: Name + Phone (wrong) -> [✏️ Изменить имя/телефон] -> corrected Name + Phone -> text override -> [✅ Да, отправить заявку]."""
        self.request('R', nonce='Ed')
        self.request('S', nonce='Ed')
        with self.repo.write() as db:
            handler = QuoteHandlers(self.quotes, self.widget, self.inquiries)
            # Skip comment
            token = db.execute("SELECT token FROM inquiry_prompts WHERE kind='client_comment'").fetchone()[0]
            handler(db, 0, {
                'update_id': 600,
                'callback_query': {
                    'id': 'cb_skip_ed', 'from': {'id': 42},
                    'data': f'i:{token}:skip_comment',
                    'message': {'message_id': 160, 'chat': {'id': 42, 'type': 'private'}}
                }
            }, self.now)

            # Send wrong phone
            handler(db, 0, {
                'update_id': 601,
                'message': {
                    'message_id': 161, 'chat': {'id': 42, 'type': 'private'},
                    'from': {'id': 42}, 'text': 'Алексей +79000000000'
                }
            }, self.now)

            confirm_job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()
            payload = json.loads(confirm_job[0])
            self.assertIn("+79000000000", payload["text"])

            # Click [✏️ Изменить имя/телефон]
            edit_cb = payload["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
            handler(db, 0, {
                'update_id': 602,
                'callback_query': {
                    'id': 'cb_edit', 'from': {'id': 42},
                    'data': edit_cb,
                    'message': {'message_id': 162, 'chat': {'id': 42, 'type': 'private'}}
                }
            }, self.now)

            # Check prompt to re-enter
            reprompt = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIn("Напишите одним сообщением ваше имя и номер телефона", json.loads(reprompt[0])["text"])

            # Send corrected phone
            handler(db, 0, {
                'update_id': 603,
                'message': {
                    'message_id': 163, 'chat': {'id': 42, 'type': 'private'},
                    'from': {'id': 42}, 'text': 'Алексей +79112223344'
                }
            }, self.now)

            updated_job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()
            updated_payload = json.loads(updated_job[0])
            self.assertIn("+79112223344", updated_payload["text"])

            # Test direct text override without clicking edit button
            handler(db, 0, {
                'update_id': 604,
                'message': {
                    'message_id': 164, 'chat': {'id': 42, 'type': 'private'},
                    'from': {'id': 42}, 'text': 'Алексей Николаевич +79998887766'
                }
            }, self.now)

            override_job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()
            override_payload = json.loads(override_job[0])
            self.assertIn("Имя: Алексей Николаевич\nТелефон: +79998887766", override_payload["text"])

            # No inquiry created yet
            self.assertEqual(db.execute("SELECT count(*) FROM inquiries").fetchone()[0], 0)

            old_button = updated_payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            _, expired = handler(db, 0, {"update_id": 608, "callback_query": {
                "id": "old-confirm", "from": {"id": 42}, "data": old_button,
                "message": {"message_id": 163, "chat": {"id": 42, "type": "private"}},
            }}, self.now)
            self.assertIn("устарело", expired)
            self.assertEqual(db.execute("SELECT count(*) FROM inquiries").fetchone()[0], 0)
            # Confirm with the overridden phone
            confirm_cb = override_payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            handler(db, 0, {
                'update_id': 605,
                'callback_query': {
                    'id': 'cb_ok_ed', 'from': {'id': 42},
                    'data': confirm_cb,
                    'message': {'message_id': 165, 'chat': {'id': 42, 'type': 'private'}}
                }
            }, self.now)

            inquiry = db.execute("SELECT * FROM inquiries ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIsNotNone(inquiry)
            snapshot = json.loads(inquiry["snapshot"])
            self.assertEqual(snapshot["client_name"], "Алексей Николаевич")
            self.assertEqual(snapshot["client_phone"], "+79998887766")

    def test_screen_restoration_share_and_rules(self):
        """Screen restoration: caller screen (page 1 and page 2) is restored upon returning from Share and Rules."""
        handler = QuoteHandlers(self.quotes, self.widget, self.inquiries)

        # 1. Test "Правила отдыха" from Screen 1 (Add-ons, page=1)
        draft = self.draft.copy()
        draft[4] = 2  # custom tub
        draft[5] = 1  # classic steaming
        draft[6] = 2  # participants
        bits_p1 = draft[0] | draft[10] << 2 | draft[11] << 5 | draft[12] << 7 | (draft[13] - 3) << 8 | (9 << 11)
        tail_p1 = f"RulesP1|0|{draft[1]}|{draft[2]}|{draft[3]}|{draft[4]}|{draft[5]}|{draft[6]}|{draft[7]}|{draft[8]}|{draft[9]}|{bits_p1}"

        with self.repo.write() as db:
            result = json.loads(self.widget.handle(db, 0, 700, {
                'id': 'qr_rules', 'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'},
                'message_id': 1, 'type': {'type': 'data'}, 'data': 'b5P' + tail_p1
            }, self.now))
            self.assertEqual(result["ok"], 1)

            # Check that return button in the rules message has nonce
            rules_msg = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()
            payload = json.loads(rules_msg[0])
            self.assertEqual(payload["reply_markup"]["inline_keyboard"][0][0]["text"], "Вернуться к виджету")
            cb_data = payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            self.assertIn("return_widget:RulesP1", cb_data)

            # Click "Вернуться к виджету"
            handler(db, 0, {
                'update_id': 701,
                'callback_query': {
                    'id': 'cb_ret_rules', 'from': {'id': 42},
                    'data': cb_data,
                    'message': {'message_id': 1, 'chat': {'id': 42, 'type': 'private'}}
                }
            }, self.now)

            # Assert returned widget has page=1 and options are intact
            widget_job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendWidget' ORDER BY id DESC LIMIT 1").fetchone()
            widget_payload = json.loads(widget_job[0])
            chat_data = json.loads(widget_payload["chat_data"])
            self.assertEqual(chat_data.get("p"), 9)
            self.assertEqual(chat_data["d"][4], 2)
            self.assertEqual(chat_data["d"][5], 1)
            self.assertEqual(chat_data["d"][6], 2)

        # 2. Test "Расчёт друзьям" from Screen 2 (Review, page=2)
        # First save draft so operation 'C' succeeds
        self.request('D', draft)
        with self.repo.connect() as db:
            rev = db.execute("SELECT state_revision FROM widget_sessions").fetchone()[0]
        bits_p2 = draft[0] | draft[10] << 2 | draft[11] << 5 | draft[12] << 7 | (draft[13] - 3) << 8 | (2 << 11)
        tail_p2 = f"ShareP2|{rev}|{draft[1]}|{draft[2]}|{draft[3]}|{draft[4]}|{draft[5]}|{draft[6]}|{draft[7]}|{draft[8]}|{draft[9]}|{bits_p2}"

        with self.repo.write() as db:
            result = json.loads(self.widget.handle(db, 0, 800, {
                'id': 'qr_share', 'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'},
                'message_id': 1, 'type': {'type': 'data'}, 'data': 'b5C' + tail_p2
            }, self.now))
            self.assertEqual(result["ok"], 1)
            # Response state immediately carries caller page 2
            self.assertEqual(result["state"].get("p"), 2)

            share_msg = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()
            payload = json.loads(share_msg[0])
            self.assertEqual(payload["reply_markup"]["inline_keyboard"][0][0]["text"], "Вернуться к виджету")
            cb_data = payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            self.assertIn("return_widget:ShareP2", cb_data)

            # Click "Вернуться к виджету"
            handler(db, 0, {
                'update_id': 801,
                'callback_query': {
                    'id': 'cb_ret_share', 'from': {'id': 42},
                    'data': cb_data,
                    'message': {'message_id': 1, 'chat': {'id': 42, 'type': 'private'}}
                }
            }, self.now)

            # Assert returned widget has page=2 and options are intact
            widget_job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendWidget' ORDER BY id DESC LIMIT 1").fetchone()
            widget_payload = json.loads(widget_job[0])
            chat_data = json.loads(widget_payload["chat_data"])
            self.assertEqual(chat_data.get("p"), 2)
            self.assertEqual(chat_data["d"][4], 2)
            self.assertEqual(chat_data["d"][5], 1)
            self.assertEqual(chat_data["d"][6], 2)


if __name__ == '__main__':
    unittest.main()
