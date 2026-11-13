import asyncio
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from garmonia_demo.application.inquiries import Inquiries, parse_contact, parse_local_time
from garmonia_demo.application.quotes import Quotes
from garmonia_demo.application.simple_booking import SimpleBooking
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.storage.repository import Repository
from garmonia_demo.storage.sheets_crm import MemoryCRM, CONFIRMED
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.telegram.widget_adapter import WidgetAdapter


class SimpleBookingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'db.sqlite3'
        self.repo = Repository(self.path)
        self.q = Quotes()
        self.now = int(datetime(2026, 11, 12, 10, tzinfo=self.q.timezone).timestamp())
        self.crm = MemoryCRM()
        self.i = Inquiries(self.q, crm=self.crm)
        self.handlers = QuoteHandlers(self.q, WidgetAdapter(self.q, '<html>', self.i), self.i)
        self.dialog = SimpleBooking(self.i)
        self.seq = 0

    def update(self, text=None, data=None, actor=42, asynchronous=False):
        self.seq += 1
        sender = {'id': actor, 'username': 'anna'}
        message = {'message_id': self.seq, 'chat': {'id': 42, 'type': 'private'}, 'from': sender}
        update = {'update_id': self.seq}
        if data is not None:
            update['callback_query'] = {'id': str(self.seq), 'from': sender, 'message': message, 'data': data}
        else:
            message['text'] = text
            update['message'] = message
        with self.repo.connect() as db:
            statuses = self.handlers.prefetch_statuses(db, update, self.now)
        with self.repo.write() as db:
            if asynchronous:
                result = asyncio.run(self.handlers.handle_async(db, 0, update, self.now, statuses=statuses))
            else:
                result = self.handlers(db, 0, update, self.now, statuses=statuses)
            db.execute('UPDATE delivery_jobs SET released=1 WHERE epoch=0 AND update_id=?', (self.seq,))
            return result

    def row(self):
        with self.repo.connect() as db:
            return self.dialog.current(db, 42)

    def click(self, action, **kwargs):
        row = self.row()
        return self.update(data=self.dialog.button(row, '', action)['callback_data'], **kwargs)

    def messages(self):
        with self.repo.connect() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id")]

    def test_summer_nights_minimum_and_editing_date(self):
        self.now = int(datetime(2026, 5, 1, 10, tzinfo=self.q.timezone).timestamp())
        self.update('/simple')
        self.click('mode1')
        self.update('01.06.2026')
        self.assertIn('От 2 до 30', self.messages()[-1]['text'])
        self.update('1')
        self.assertEqual(self.row()['step'], 'nights')
        self.assertIn('Летом минимум две ночи', self.messages()[-1]['text'])
        self.update('2')
        self.assertEqual(self.row()['step'], 'party')
        self.update('6')
        self.update('Анна +79991234567')
        self.assertIn('Ночей: 2', self.messages()[-1]['text'])

    def test_editing_winter_one_night_to_summer_returns_to_nights(self):
        self.now = int(datetime(2026, 5, 1, 10, tzinfo=self.q.timezone).timestamp())
        self.update('/simple')
        self.click('mode1')
        for text in ('31.05.2026', '1', '6', 'Анна +79991234567'):
            self.update(text)
        self.click('edit')
        self.click('editcottage_day')
        self.update('01.06.2026')
        self.assertEqual(self.row()['step'], 'nights')
        self.assertIn('От 2 до 30', self.messages()[-1]['text'])
        self.update('1')
        self.assertEqual(self.row()['step'], 'nights')
        self.update('2')
        self.assertEqual(self.row()['step'], 'party')

    def test_saved_summer_one_night_cannot_be_confirmed(self):
        self.now = int(datetime(2026, 5, 1, 10, tzinfo=self.q.timezone).timestamp())
        self.update('/simple')
        self.click('mode1')
        for text in ('01.06.2026', '2', '6', 'Анна +79991234567'):
            self.update(text)
        button = self.confirm_button()
        with self.repo.write() as db:
            prompt = db.execute("SELECT token,data FROM inquiry_prompts WHERE kind='contact_confirm' AND result_id IS NULL").fetchone()
            data = json.loads(prompt['data'])
            data['snapshot']['simple_visit']['nights'] = 1
            db.execute('UPDATE inquiry_prompts SET data=? WHERE token=?', (json.dumps(data), prompt['token']))
            row = self.dialog.load(self.dialog.current(db, 42))
            row['values']['nights'] = 1
            self.dialog.save(db, row)
        self.update(data=button)
        self.assertEqual(self.row()['step'], 'nights')
        self.assertIn('От 2 до 30', self.messages()[-1]['text'])
        with self.repo.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inquiries').fetchone()[0], 0)

    def test_local_time_formats(self):
        for value in ('17:00', '17.00', '17 00', '1700', '17'):
            with self.subTest(value=value):
                self.assertEqual(parse_local_time(value), '17:00')
        for value in ('24:00', '17.60', '1760', '17.5'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_local_time(value)

    def test_contact_parser_separates_notes_and_normalizes_numbers(self):
        cases = [
            ("Иван, будем к 18:00, +79991234567", "", ("Иван", "+79991234567", "будем к 18:00")),
            ("Позвоните Марине 89161234567 после обеда", "", ("Марине", "+79161234567", "после обеда")),
            ("+375 (29) 123-45-67 Алексей", "", ("Алексей", "+375291234567", "")),
            ("8 (926) 555-44-33 ждите к 20:00 с собакой", "Дмитрий",
             ("Дмитрий", "+79265554433", "ждите к 20:00 с собакой")),
            ("Иван 375291234567", "", ("Иван", "+375291234567", "")),
            ("Иван +12025550123", "", ("Иван", "+12025550123", "")),
        ]
        for text, first_name, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(parse_contact(text, first_name), expected)
        self.assertIsNone(parse_contact("Иван +3752912345678901"))
        self.assertIsNone(parse_contact("Иван 123456789"))

    def test_rules_return_to_current_time_and_confirmation(self):
        self.update('/simple')
        self.click('mode0')
        self.update('21.11.2026')
        self.assertIn('по местному времени', self.messages()[-1]['text'])
        self.click('rules')
        self.assertEqual(self.row()['step'], 'time')
        self.click('return_rules')
        self.assertIn('по местному времени', self.messages()[-1]['text'])
        for text in ('18.00', '4', '6', 'Анна, будем к 18:00, +375291234567'):
            self.update(text)
        confirmation = self.messages()[-1]
        self.assertIn('Пожелание: будем к 18:00', confirmation['text'])
        self.update('/rules', asynchronous=True)
        self.click('return_rules')
        self.assertEqual(self.messages()[-1], confirmation)

    def test_expired_contact_resumes_simple_booking_once(self):
        for asynchronous in (False, True):
            with self.subTest(asynchronous=asynchronous):
                self.now = int(datetime(2026, 11, 12, 10, tzinfo=self.q.timezone).timestamp())
                self.fill(mode=0)
                self.now += 86401
                self.update('Анна +79991234567', asynchronous=asynchronous)
                self.assertIn('истекло', self.messages()[-2]['text'])
                self.assertEqual(self.row()['step'], 'contact')
                self.click('resume')
                self.update('Анна +79991234567', asynchronous=asynchronous)
                self.assertIn('Имя: Анна', self.messages()[-1]['text'])
                self.click('cancel')

    def test_expired_widget_contact_restores_draft_without_welcome(self):
        draft = [0, 20778, 36, 6, 0, 0, 0, 20778, 2, 1, 0, 0, 0, 3]
        with self.repo.write() as db:
            quote_id = self.q.create(db, 42, self.now)
            revision = self.q.save(db, quote_id, None, [0, 6, 0, 0, 0], self.now, visit_draft=draft)
            self.i.request_contact(db, (0, 0, self.now), 42, quote_id, revision, {}, None)
        self.now += 86401
        self.update('Анна +79991234567', asynchronous=True)
        self.assertEqual(len(self.messages()), 2)
        self.assertIn('истекло', self.messages()[-1]['text'])
        with self.repo.connect() as db:
            self.assertEqual(db.execute("SELECT kind FROM inquiry_prompts").fetchone()[0], 'contact_expired')
            payload = json.loads(db.execute("SELECT payload FROM delivery_jobs WHERE method='sendWidget'").fetchone()[0])
        self.assertEqual(json.loads(payload['chat_data'])['d'], draft)

    def confirm_button(self):
        return self.messages()[-1]['reply_markup']['inline_keyboard'][0][0]['callback_data']

    def fill(self, mode=2):
        self.update('/simple')
        self.click('mode' + str(mode))
        if mode != 1:
            for text in ('21.11.2026', '18:00', '4', '6'):
                self.update(text)
        if mode:
            for text in ('20.11.2026', '3', '8'):
                self.update(text)
        self.assertEqual(self.row()['step'], 'contact')
        prompt = self.messages()[-1]
        self.assertEqual(prompt['text'], (
            'При записи без виджета все дополнительные услуги (банный чан, программы парения и детали размещения) '
            'согласовываются напрямую с менеджером.\n\n'
            'Напишите одним сообщением ваше Имя и номер телефона (например: Иван +79991234567), '
            'чтобы мы передали заявку менеджеру для уточнения деталей.\n'
            'Иностранные номера вводите с + и кодом страны, например +375291234567.'
        ))
        self.assertEqual([[button['text'] for button in row] for row in prompt['reply_markup']['inline_keyboard']],
                         [['Назад', 'Правила отдыха']])
        with self.repo.connect() as db:
            draft = db.execute("SELECT kind,data FROM inquiry_prompts WHERE result_id IS NULL "
                               "AND expires_at>? ORDER BY rowid DESC LIMIT 1", (self.now,)).fetchone()
        self.assertEqual(draft['kind'], 'contact_details')
        self.assertEqual(json.loads(draft['data'])['snapshot']['note'], '')
        self.update('Анна +79991234567')

    def test_all_modes_confirm_once_structured_crm_and_status(self):
        for mode in (0, 1, 2):
            with self.subTest(mode=mode):
                self.fill(mode)
                before = len(self.crm.rows)
                button = self.confirm_button()
                with self.repo.connect() as db:
                    count = db.execute('SELECT count(*) FROM inquiries').fetchone()[0]
                self.assertEqual(count, mode)
                card = self.messages()[-1]['text']
                self.assertIn('Проверьте заявку', card)
                self.assertIn('Анна', card)
                if mode != 1:
                    self.assertIn('18:00', card)
                if mode:
                    self.assertIn('2026-11-23', card)
                self.update(data=button)
                self.update(data=button)
                with self.repo.connect() as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM inquiries').fetchone()[0], mode + 1)
                self.assertEqual(len(self.crm.rows), before)
                worker = Worker(self.repo, lambda *args, **kwargs: {'message_id': 55}, lambda: self.now,
                                crm=self.crm, telegram_admin=False)
                while worker.send_one():
                    pass
                self.assertEqual(len(self.crm.rows), before + 1)
                if before:
                    self.assertEqual(self.crm.rows[before - 1][2], CONFIRMED)
                row = self.crm.rows[-1]
                self.assertEqual(len(row), 19)
                self.assertEqual(row[15:18], ['Уточняет администратор'] * 3)
                self.assertEqual(row[18], 'Нет комментария')
                self.assertEqual([row[10], row[11], row[13]], ['Согласовать с менеджером'] * 3)
                if mode != 1:
                    self.assertEqual(row[8:10], [4, 6])
                self.crm.rows[-1][2] = CONFIRMED
                self.update('/my')
                self.assertIn('Бронь подтверждена', self.messages()[-1]['text'])

    def test_validation_back_restart_and_stale_buttons(self):
        self.update('/simple')
        old = self.dialog.button(self.row(), '', 'mode0')['callback_data']
        self.update(data=old, actor=7)
        self.assertEqual(self.row()['step'], 'category')
        self.update(data=old)
        self.update(data=old)
        self.assertEqual(self.row()['step'], 'bath_day')
        for invalid in ('31.02.2026', '01.01.2020'):
            self.update(invalid)
            self.assertEqual(self.row()['step'], 'bath_day')
        self.update('13.11.2026')
        self.update('28:99')
        self.assertEqual(self.row()['step'], 'time')
        self.update('18:00')
        self.update('2')
        self.assertEqual(self.row()['step'], 'hours')
        self.update('4')
        self.click('back')
        self.assertEqual(json.loads(self.row()['data'])['hours'], 4)
        self.repo = Repository(self.path)
        self.update('/simple')
        self.click('resume')
        self.assertEqual(self.row()['step'], 'hours')
        self.update('5'); self.update('6')
        self.assertEqual(self.row()['step'], 'contact')
        self.click('back')
        self.assertEqual(self.row()['step'], 'guests')
        self.update('6')
        self.update('Без номера')
        self.assertNotIn('Подтвердите', self.messages()[-1]['text'])
        self.update('Анна +79991234567')
        self.assertIn('Телефон:', self.messages()[-1]['text'])

    def test_legacy_wishes_step_resumes_at_contact(self):
        for old_button in (True, False):
            with self.subTest(old_button=old_button):
                self.update('/simple')
                if self.row()['step'] != 'category':
                    self.click('new')
                self.click('mode0')
                for text in ('21.11.2026', '18:00', '4'):
                    self.update(text)
                values = json.loads(self.row()['data'])
                values.update(guests=6, note='Старый черновик')
                with self.repo.write() as db:
                    db.execute("UPDATE simple_bookings SET step='note',data=? WHERE chat_id=42", (json.dumps(values),))
                if old_button:
                    self.click('skip')
                else:
                    self.update('Пожелания из старого приглашения')
                self.assertEqual(self.row()['step'], 'contact')
                self.assertIn('Напишите одним сообщением ваше Имя и номер телефона', self.messages()[-1]['text'])
                self.assertEqual(json.loads(self.row()['data'])['note'], 'Старый черновик')

    def test_edit_preserves_contacts_and_invalidates_confirmation(self):
        self.fill()
        old = self.confirm_button()
        self.click('edit')
        self.click('edithours')
        self.update('5')
        self.assertIn('5 ч', self.messages()[-1]['text'])
        self.assertIn('Анна', self.messages()[-1]['text'])
        self.update(data=old)
        with self.repo.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inquiries').fetchone()[0], 0)
        new = self.confirm_button()
        self.update(data=new)
        with self.repo.connect() as db:
            snapshot = json.loads(db.execute('SELECT snapshot FROM inquiries').fetchone()[0])
        self.assertEqual(snapshot['simple_visit']['hours'], 5)
        self.assertEqual(snapshot['simple_visit']['party'], 8)

    def test_back_from_field_and_service_edit_preserves_the_review(self):
        self.fill()
        old_confirmation = self.confirm_button()
        self.click('edit')
        self.click('edithours')
        self.click('back')
        self.assertEqual(self.row()['step'], 'edit')
        self.click('editcategory')
        self.click('back')
        self.assertEqual(self.row()['step'], 'edit')
        self.click('review')
        self.assertIn('4 ч', self.messages()[-1]['text'])
        self.assertIn('Анна', self.messages()[-1]['text'])
        self.update(data=old_confirmation)
        with self.repo.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inquiries').fetchone()[0], 0)

    def test_contact_review_survives_resume_widget_and_abandoned_correction(self):
        self.fill(0)
        self.update('/simple')
        self.click('resume')
        self.assertIn('Анна', self.messages()[-1]['text'])
        self.update('/start')
        self.click('widget')
        self.update('/simple')
        self.click('resume')
        self.assertIn('Анна', self.messages()[-1]['text'])
        self.update(data=self.confirm_button().replace(':confirm_contact', ':edit_contact'))
        self.click('back')
        self.assertIn('Анна', self.messages()[-1]['text'])
        self.assertIn('+79991234567', self.messages()[-1]['text'])
        self.assertTrue(self.confirm_button())

    def test_repairing_expired_time_keeps_completed_fields(self):
        self.update('/simple')
        self.click('mode0')
        for text in ('12.11.2026', '11:00', '4', '6', 'Анна +79991234567'):
            self.update(text)
        self.now += 2 * 3600
        self.click('edit')
        self.click('edithours')
        self.update('5')
        self.assertEqual(self.row()['step'], 'time')
        self.update('13:00')
        self.assertEqual(self.row()['step'], 'contact')
        for expected in ('13:00', '5 ч', '6', 'Анна'):
            self.assertIn(expected, self.messages()[-1]['text'])
        self.assertTrue(self.confirm_button())

    def test_widget_guard_cancel_and_async_routing(self):
        self.update('/simple', asynchronous=True)
        self.click('mode1', asynchronous=True)
        self.update('/start', asynchronous=True)
        self.assertIn('Запись ещё не завершена', self.messages()[-1]['text'])
        self.click('resume', asynchronous=True)
        self.assertEqual(self.row()['step'], 'cottage_day')
        self.click('cancel', asynchronous=True)
        self.assertIsNone(self.row())
        self.update('/simple')
        self.update('/start')
        self.click('widget')
        self.assertIsNone(self.row())
        with self.repo.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_jobs WHERE method='sendWidget'").fetchone()[0], 1)
        self.update('/simple'); self.click('resume')
        self.assertEqual(self.row()['step'], 'category')

    def test_delivery_failure_retries_without_false_success(self):
        self.fill(0)
        self.update(data=self.confirm_button())
        telegram = []
        worker = Worker(self.repo, lambda method, payload, **kwargs: telegram.append(payload) or {'message_id': 1},
                        lambda: self.now, crm=self.crm, telegram_admin=False)
        with patch.object(self.crm, 'append', side_effect=TimeoutError):
            while worker.send_one():
                pass
        self.assertFalse(any('Доставлена' in p.get('text', '') for p in telegram))
        self.assertFalse(any('уже получил' in p.get('text', '') for p in telegram))
        self.now += 100
        while worker.send_one():
            pass
        self.assertEqual(len(self.crm.rows), 1)

    def test_category_edit_collects_only_missing_fields(self):
        self.fill(0)
        self.click('edit'); self.click('editcategory'); self.click('mode2')
        self.assertEqual(self.row()['step'], 'cottage_day')
        for text in ('20.11.2026', '2', '9'):
            self.update(text)
        self.assertIn('2026-11-22', self.messages()[-1]['text'])
        values = json.loads(self.row()['data'])
        self.assertEqual((values['guests'], values['party']), (6, 9))
        self.assertIn('Анна', self.messages()[-1]['text'])

    def test_expired_time_cannot_be_submitted(self):
        self.update('/simple'); self.click('mode0'); self.update('12.11.2026')
        for text in ('11:00', '3', '4', 'Анна +79991234567'):
            self.update(text)
        button = self.confirm_button()
        self.now += 2 * 3600
        self.update(data=button)
        self.assertEqual(self.row()['step'], 'time')
        with self.repo.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inquiries').fetchone()[0], 0)

    def test_maximum_values_and_cancelled_confirmation(self):
        self.update('/simple'); self.click('mode2'); self.update('13.11.2026')
        for text in ('23:59', '8', '8', '20.11.2026', '30', '99', 'Анна +79991234567'):
            self.update(text)
        card = self.messages()[-1]['text']
        self.assertNotIn('Пожелания', card)
        button = self.confirm_button()
        self.click('cancel')
        self.update(data=button)
        with self.repo.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inquiries').fetchone()[0], 0)

    def test_new_dialog_revokes_previous_confirmation(self):
        self.fill(0)
        old = self.confirm_button()
        self.update('/simple'); self.click('new')
        self.update(data=old)
        self.assertEqual(self.row()['step'], 'category')
        with self.repo.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inquiries').fetchone()[0], 0)

    def test_resume_never_reuses_another_owners_quote(self):
        self.fill(0)
        quote_id = json.loads(self.row()['data'])['quote_id']
        with self.repo.write() as db:
            db.execute('UPDATE quotes SET owner_id=7 WHERE id=?', (quote_id,))
            revision = db.execute('SELECT current_revision FROM quotes WHERE id=?', (quote_id,)).fetchone()[0]
        self.update('/simple'); self.click('resume')
        new_quote = json.loads(self.row()['data'])['quote_id']
        self.assertNotEqual(new_quote, quote_id)
        with self.repo.connect() as db:
            self.assertEqual(db.execute('SELECT current_revision FROM quotes WHERE id=?', (quote_id,)).fetchone()[0], revision)

    def test_first_screen_and_dates_have_no_redundant_buttons(self):
        self.update('/simple')
        buttons = self.messages()[-1]['reply_markup']['inline_keyboard']
        self.assertEqual(len(buttons), 5)
        before = len(self.messages())
        self.click('back')
        self.assertEqual(len(self.messages()), before)
        self.click('mode0')
        buttons = self.messages()[-1]['reply_markup']['inline_keyboard']
        self.assertEqual(len(buttons), 3)
        for invalid in ('завтра', '21.11', '2026-11-21', '31.02.2026', '01.01.2020'):
            before = len(self.messages())
            self.update(invalid)
            self.assertEqual(self.row()['step'], 'bath_day')
            self.assertEqual(len(self.messages()), before + 1)
        self.update('21.11.2026')
        self.assertEqual(self.row()['step'], 'time')

    def test_typed_hours_and_guests_above_old_demo_limits(self):
        self.update('/simple'); self.click('mode2')
        for value in ('21.11.2026', '18:00', '12', '15', '20.11.2026', '2', '120', 'Анна +79991234567'):
            self.update(value)
        self.assertIn('12 ч', self.messages()[-1]['text'])
        self.assertIn('больше рекомендованных 8', self.messages()[-1]['text'])
        self.assertIn('гостей: 120', self.messages()[-1]['text'])
        self.click('edit'); self.click('edithours')
        before = len(self.messages())
        self.update('10')
        added = self.messages()[before:]
        self.assertEqual(len(added), 1)
        self.assertIn('Проверьте заявку', added[0]['text'])
        self.assertTrue(added[0].get('reply_markup'))
        self.assertFalse(any('Проверяем заявку' in m['text'] for m in self.messages()))


if __name__ == '__main__':
    unittest.main()
