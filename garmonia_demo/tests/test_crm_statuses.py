import asyncio
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from garmonia_demo.application.inquiries import Inquiries, estimate_date, sheet_is_final
from garmonia_demo.application.quotes import DEFAULT_SELECTION, Quotes
from garmonia_demo.storage.repository import MIGRATION, Repository
from garmonia_demo.storage.sheets_crm import (
    CANCELLED_BY_CLIENT, CONFIRMED, DECLINED, IN_PROGRESS, MOSCOW, NEW, NO_ANSWER, NO_ANSWER_HINT,
    HEADERS, MONTHLY_HEADERS, REPLACED_LABEL, STATUSES, STATUS_COLOR_GROUP, STATUS_RULE_PATTERNS,
    MemoryCRM, SheetsCRM, archive_year, build_sheet_row, parse_sheet_status, status_badge,
    status_color_format, status_rule_requests,
)
from garmonia_demo.telegram.widget_adapter import queue


class StatusPaletteTests(unittest.TestCase):
    def test_aliases_are_no_answer_and_old_labels_still_parse(self):
        for value in ('Не дозвонились', 'НЕДОЗВОН', 'не берет трубку', 'Не берёт трубку', 'не взял',
                      'перезвонить', '  не  дозвонились  ', 'no_answer'):
            with self.subTest(value=value):
                self.assertEqual(parse_sheet_status(value), 'no_answer')
                self.assertFalse(sheet_is_final(value))
                self.assertEqual(status_badge(value), NO_ANSWER_HINT)
        for value, state in (('Отказ', 'declined'), ('Отказ / Не дозвонились', 'declined'),
                             ('Новая (позвонить клиенту)', 'new'),
                             ('Подтверждена (внесена предоплата)', 'confirmed'),
                             ('В работе -> Заменена новой заявкой №42', 'superseded')):
            self.assertEqual(parse_sheet_status(value), state)
        self.assertTrue(sheet_is_final(DECLINED))

    def test_five_colors_and_identical_closed_presets(self):
        closed = status_color_format('closed')
        for state in ('declined', 'cancelled', 'superseded'):
            self.assertEqual(status_color_format(STATUS_COLOR_GROUP[state]), closed)
        for text in (DECLINED, CANCELLED_BY_CLIENT, REPLACED_LABEL,
                     'Подтверждена -> Заменена новой №12'):
            matches = [group for group, pattern in STATUS_RULE_PATTERNS
                       if re.search(pattern, text.casefold().replace('ё', 'е'))]
            self.assertTrue(matches)
            self.assertEqual(matches[0], 'closed')

    def test_validation_and_conditional_payload_preserve_other_rules(self):
        status_range = {'sheetId': 12, 'startColumnIndex': 2, 'endColumnIndex': 3}
        other = {'ranges': [status_range], 'booleanRule': {'condition': {'type': 'TEXT_EQ'}}}
        old_pattern = dict(STATUS_RULE_PATTERNS)['new']
        legacy = {'ranges': [status_range], 'booleanRule': {'condition': {
            'type': 'CUSTOM_FORMULA',
            'values': [{'userEnteredValue': f'=REGEXMATCH(LOWER(SUBSTITUTE(TRIM($C2);"ё";"е"));"{old_pattern}")'}],
        }}}
        mixed = {**legacy, 'ranges': [status_range, {'sheetId': 12, 'startColumnIndex': 12, 'endColumnIndex': 13}]}
        existing = [other, legacy, mixed, legacy]
        requests = status_rule_requests(12, existing)
        deletes = [request['deleteConditionalFormatRule']['index'] for request in requests
                   if 'deleteConditionalFormatRule' in request]
        self.assertEqual(deletes, [3, 1])
        validation = next(request['setDataValidation'] for request in requests if 'setDataValidation' in request)
        self.assertEqual([item['userEnteredValue'] for item in validation['rule']['condition']['values']],
                         ['Новая', 'Не дозвонились', 'В работе', 'Подтверждена', 'Отказ', 'Отменена клиентом', 'Заменена новой'])
        self.assertTrue(validation['rule']['showCustomUi'])
        additions = [request['addConditionalFormatRule'] for request in requests if 'addConditionalFormatRule' in request]
        palette = [
            ('#FAD2CF', '#A50E0E', True), ('#FDE293', '#B05000', True),
            ('#E8F0FE', '#1967D2', False), ('#E6F4EA', '#137333', False),
            ('#F1F3F4', '#70757A', False),
        ]
        self.assertEqual(len(additions), 6)
        def hex_color(value):
            return '#' + ''.join(f'{round(value[channel] * 255):02X}' for channel in ('red', 'green', 'blue'))
        for index, addition in enumerate(additions):
            self.assertEqual(addition['index'], index)
            rule = addition['rule']['booleanRule']
            self.assertEqual(rule['condition']['type'], 'CUSTOM_FORMULA')
            self.assertIn('$C2', rule['condition']['values'][0]['userEnteredValue'])
            cell_format = rule['format']
            if index < 5:
                self.assertEqual(addition['rule']['ranges'], [dict(status_range, startRowIndex=1)])
                self.assertEqual((hex_color(cell_format['backgroundColor']),
                                  hex_color(cell_format['textFormat']['foregroundColor']),
                                  cell_format['textFormat']['bold']), palette[index])
            else:
                self.assertEqual(addition['rule']['ranges'],
                                 [dict(status_range, startRowIndex=1, startColumnIndex=0, endColumnIndex=len(HEADERS))])
                self.assertEqual(hex_color(cell_format['backgroundColor']), '#FFF5F5')
                self.assertEqual(rule['condition'], additions[0]['rule']['booleanRule']['condition'])
                self.assertIn('NOT(REGEXMATCH', rule['condition']['values'][0]['userEnteredValue'])
        monthly = status_rule_requests(12, [], column_count=len(MONTHLY_HEADERS))
        self.assertEqual(monthly[-1]['addConditionalFormatRule']['rule']['ranges'][0]['endColumnIndex'],
                         len(MONTHLY_HEADERS))

    def test_rules_are_idempotent_across_restarts_and_skip_per_inquiry_refresh(self):
        crm = SheetsCRM('test', 'unused', 'Заявки')
        crm.spreadsheet = book = Mock()
        sheet = Mock(id=12)
        state = []
        book.fetch_sheet_metadata.side_effect = lambda **kwargs: {
            'sheets': [{'properties': {'sheetId': 12}, 'conditionalFormats': list(state)}]}
        def apply(payload):
            for request in payload['requests']:
                if 'deleteConditionalFormatRule' in request:
                    state.pop(request['deleteConditionalFormatRule']['index'])
                if 'addConditionalFormatRule' in request:
                    item = request['addConditionalFormatRule']
                    state.insert(item['index'], item['rule'])
        book.batch_update.side_effect = apply
        self.assertTrue(crm._ensure_sheet_status_rules(sheet, force=True))
        self.assertEqual(len(state), 6)
        self.assertTrue(crm._ensure_sheet_status_rules(sheet, force=True))
        self.assertEqual(len(state), 6)
        for _ in range(10):
            crm._ensure_sheet_status_rules(sheet)
        self.assertEqual(book.batch_update.call_count, 2)

    def test_russian_locale_and_fallback_separator(self):
        crm = SheetsCRM('test', 'unused', 'Заявки')
        crm.spreadsheet = book = Mock()
        sheet = Mock(id=12)
        book.fetch_sheet_metadata.return_value = {'properties': {'locale': 'ru_RU'}, 'sheets': []}
        self.assertTrue(crm._ensure_sheet_status_rules(sheet, force=True))
        formula = next(request['addConditionalFormatRule']['rule']['booleanRule']['condition']['values'][0]['userEnteredValue']
                       for request in book.batch_update.call_args.args[0]['requests'] if 'addConditionalFormatRule' in request)
        self.assertIn('TRIM($C2);', formula)
        class FormulaSyntaxError(Exception):
            response = Mock(status_code=400)
        crm._status_formula_separator = None
        book.fetch_sheet_metadata.return_value['properties']['locale'] = 'fr_FR'
        book.batch_update.reset_mock()
        book.batch_update.side_effect = [FormulaSyntaxError('CUSTOM_FORMULA syntax'), {}]
        self.assertTrue(crm._ensure_sheet_status_rules(sheet, force=True))
        self.assertEqual(book.batch_update.call_count, 2)
        self.assertEqual(crm._status_formula_separator, ';')


class NoAnswerLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.repo = Repository(self.folder / 'db.sqlite3')
        self.q = Quotes()
        self.now = int(datetime(2026, 11, 13, 10, tzinfo=MOSCOW).timestamp())
        self.crm = MemoryCRM()
        self.i = Inquiries(self.q, crm=self.crm)
        self.counter = 0

    def add(self, day=21):
        self.counter += 1
        with self.repo.write() as db:
            qid = self.q.create(db, 42, self.now)
            snapshot = estimate_date(self.q, f'{day}.11.2026 18:00', DEFAULT_SELECTION, self.now)
            snapshot.update(mode=0, client_name='Тест', client_phone='+79990000000')
            revision = self.q.save(db, qid, None, snapshot['selection'], self.now, snapshot['price'])
            inquiry = db.execute("INSERT INTO inquiries(quote_id,quote_revision,kind,attempt_no,status,snapshot,created_at,visit_date_key) "
                                 "VALUES(?,?,'priced',1,'delivered',?,?,?)",
                                 (qid, revision, json.dumps(snapshot), self.now+self.counter, f'2026-11-{day:02}')).lastrowid
            db.execute("INSERT INTO inquiry_events VALUES(?,1,'submitted',42,?,'{}')", (inquiry, self.now))
            row = build_sheet_row(inquiry, self.now, snapshot)
            job = queue(db, 0, self.counter, 'appendSheetRow', {'row': row, 'replaces': None}, qid)
            db.execute("UPDATE delivery_jobs SET status='sent',released=1 WHERE id=?", (job,))
            db.execute('INSERT INTO inquiry_cards(inquiry_id,job_id) VALUES(?,?)', (inquiry, job))
            self.crm.rows.append(row)
        return inquiry

    def sync(self, inquiry, label):
        with self.repo.write() as db:
            rows = self.i.active_rows(db, 42, self.now, include_final=True)
            return self.i.sync_inquiry_sheet_status(db, rows, self.now, statuses={inquiry: label})

    def test_no_answer_persists_in_domain_quota_and_my_hint(self):
        inquiry = self.add()
        rows = self.sync(inquiry, NO_ANSWER)
        self.assertEqual(rows[0]['status'], 'no_answer')
        with self.repo.write() as db:
            self.assertEqual(self.i.active_count(db, 42, self.now), 1)
            self.i.customer_list(db, (0, 100, self.now), 42, statuses={inquiry: 'Недозвон'})
            row = db.execute('SELECT status,version FROM inquiries WHERE id=?', (inquiry,)).fetchone()
            self.assertEqual(tuple(row), ('no_answer', 2))  # Repeated synonyms do not create repeated transitions.
            message = json.loads(db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id DESC LIMIT 1").fetchone()[0])
            self.assertIn(NO_ANSWER_HINT, message['text'])
            self.assertEqual(db.execute('SELECT count(*) FROM inquiry_events WHERE inquiry_id=?', (inquiry,)).fetchone()[0], 2)

    def test_async_sync_and_return_to_work_then_refusal(self):
        inquiry = self.add()
        self.crm.rows[0][2] = 'не берёт трубку'
        with self.repo.write() as db:
            rows = asyncio.run(self.i.async_customer_requests(db, 42, self.now))
        self.assertEqual(rows[0]['status'], 'no_answer')
        self.assertEqual(self.sync(inquiry, IN_PROGRESS)[0]['status'], 'delivered')
        self.sync(inquiry, NO_ANSWER)
        self.assertEqual(self.sync(inquiry, DECLINED)[0]['status'], 'declined')
        with self.repo.connect() as db:
            self.assertEqual(self.i.active_count(db, 42, self.now), 0)

    def test_no_answer_counts_toward_three_active_inquiries(self):
        first = self.add(21)
        self.add(22)
        self.add(23)
        self.sync(first, 'перезвонить')
        with self.repo.write() as db:
            snapshot = estimate_date(self.q, '28.11.2026 18:00', DEFAULT_SELECTION, self.now)
            candidate, eviction = self.i.replacement_candidate(db, 42, self.now, snapshot)
            self.assertEqual(candidate['id'], first)
            self.assertTrue(eviction)
        self.sync(first, DECLINED)
        with self.repo.write() as db:
            self.assertEqual(self.i.replacement_candidate(db, 42, self.now, snapshot), (None, False))

    def test_future_no_answer_visit_is_not_archived(self):
        row = [1, '01.09.2026 10:00', NO_ANSWER, '', '', '', 'Только баня', '21 ноября 2026 18:00'] + ['']*12
        self.assertIsNone(archive_year(row, datetime(2026, 11, 13, tzinfo=MOSCOW)-timedelta(days=35)))

    def test_upgrade_old_check_preserves_ids_links_events_and_sequence(self):
        old_sql = self.folder / 'old.sql'
        old_sql.write_text(MIGRATION.read_text(encoding='utf-8').replace("'no_answer',", ''), encoding='utf-8')
        with patch('garmonia_demo.storage.repository.MIGRATION', old_sql), patch.object(
                Repository, 'initialize_inquiry_statuses', staticmethod(lambda db: None)):
            self.repo = Repository(self.folder / 'old.sqlite3')
        first, second, removed = self.add(21), self.add(22), self.add(23)
        with self.repo.write() as db:
            db.execute("UPDATE inquiries SET status='superseded',replaced_by_id=? WHERE id=?", (second, first))
            db.execute('DELETE FROM inquiries WHERE id=?', (removed,))
            events = [tuple(row) for row in db.execute('SELECT * FROM inquiry_events ORDER BY inquiry_id,version')]
        self.repo = Repository(self.repo.path)
        with self.repo.write() as db:
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual(db.execute('SELECT replaced_by_id FROM inquiries WHERE id=?', (first,)).fetchone()[0], second)
            self.assertEqual([tuple(row) for row in db.execute('SELECT * FROM inquiry_events ORDER BY inquiry_id,version')], events)
            db.execute("UPDATE inquiries SET status='no_answer' WHERE id=?", (second,))
            self.assertTrue(db.execute("SELECT 1 FROM sqlite_schema WHERE type='index' AND name='inquiries_created'").fetchone())
        self.assertGreater(self.add(24), removed)
        Repository(self.repo.path)  # Repeated startup does not rebuild or lose records again.
