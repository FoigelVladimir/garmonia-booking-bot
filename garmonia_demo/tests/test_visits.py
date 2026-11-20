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


def packed_visit(op, nonce, expected, draft):
    mode, *values, options, discount, cottage_discount, hours = draft
    bits = mode | options << 2 | discount << 5 | cottage_discount << 7 | (hours - 3) << 8
    return 'b5' + op + '|'.join(map(str, (nonce, expected, *values, bits)))


class VisitTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Repository(Path(folder.name) / 'demo.sqlite3')
        self.quotes = Quotes()
        self.now = int(datetime(2026, 11, 11, 11, tzinfo=self.quotes.timezone).timestamp())
        self.inquiries = Inquiries(self.quotes)
        self.widget = WidgetAdapter(self.quotes, '<html>', self.inquiries)
        self.day = lambda value: (date.fromisoformat(value) - date(1970, 1, 1)).days
        self.draft = [2, self.day('2026-11-14'), 38, 5, 2, 1, 1,
                      self.day('2026-11-13'), 10, 2, 0, 2, 0, 3]
        self.open(1)

    def open(self, message):
        with self.repo.write() as db:
            source = self.quotes.open(db, 42, self.now)
            self.widget.send(db, 0, message, source, self.now)
            pending = db.execute('SELECT token FROM sessions WHERE message_id IS NULL ORDER BY rowid DESC LIMIT 1').fetchone()[0]
            db.execute('UPDATE sessions SET message_id=? WHERE token=?', (message, pending))

    def request(self, op, draft=None, *, expected=0, nonce='Test', message=1):
        raw = packed_visit(op, nonce, expected, draft or self.draft)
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
                   self.draft[7] - 100, -2, 0, 0, 0, 0, 3]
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
