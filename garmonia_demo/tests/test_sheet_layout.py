import unittest
from unittest.mock import Mock, patch

from garmonia_demo.storage.sheets_crm import (
    HEADERS, LONG_COLUMN_WIDTHS, MIN_COLUMN_WIDTHS, NEW, SHEETS_LAYOUT_REFRESH_SEC, SheetsCRM,
)
from garmonia_demo.tests.test_lifecycle_maintenance import NOW, sheet_row


class SheetLayoutTests(unittest.TestCase):
    def setUp(self):
        self.crm = SheetsCRM('test', 'unused', 'Заявки')
        self.book = self.crm.spreadsheet = Mock()
        self.sheet = Mock(id=12, title='Заявки', col_count=20, row_count=1000)
        self.sheet.row_values.return_value = HEADERS
        self.book.worksheet.return_value = self.sheet
        self.book.fetch_sheet_metadata.return_value = {'sheets': [{
            'properties': {'sheetId': 12},
            'data': [{'columnMetadata': [{'pixelSize': 200} for _ in HEADERS]}],
        }]}
        self.clock = patch('garmonia_demo.storage.sheets_crm.time.monotonic', return_value=100)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def requests(self):
        return [request for call in self.book.batch_update.call_args_list for request in call.args[0]['requests']]

    def test_initialization_wraps_all_columns_and_resizes_rows_after_final_widths(self):
        self.crm.ensure_sheet_initialized()
        self.crm.ensure_sheet_initialized()
        self.assertEqual(self.book.batch_update.call_count, 3)
        self.assertEqual(self.book.fetch_sheet_metadata.call_count, 2)
        requests = self.requests()
        repeat = next(request['repeatCell'] for request in requests if 'repeatCell' in request)
        self.assertEqual(repeat['range'], {'sheetId': 12, 'startColumnIndex': 0, 'endColumnIndex': 20})
        self.assertEqual(repeat['cell']['userEnteredFormat'], {
            'wrapStrategy': 'WRAP', 'verticalAlignment': 'TOP',
            'padding': {'top': 4, 'bottom': 4, 'left': 8, 'right': 8},
        })
        self.assertNotIn('textFormat', repeat['fields'])
        self.assertNotIn('numberFormat', repeat['fields'])
        self.assertEqual([item['autoResizeDimensions']['dimensions'] for item in requests
                          if 'autoResizeDimensions' in item], [
            {'sheetId': 12, 'dimension': 'COLUMNS', 'startIndex': 0, 'endIndex': 10},
            {'sheetId': 12, 'dimension': 'COLUMNS', 'startIndex': 15, 'endIndex': 18},
            {'sheetId': 12, 'dimension': 'ROWS', 'startIndex': 0},
        ])
        self.assertEqual(requests[-1]['autoResizeDimensions']['dimensions']['dimension'], 'ROWS')
        widths = {request['updateDimensionProperties']['range']['startIndex']:
                  request['updateDimensionProperties']['properties']['pixelSize']
                  for request in requests if 'updateDimensionProperties' in request}
        self.assertEqual(set(widths), set(range(20)))
        for index, width in LONG_COLUMN_WIDTHS.items():
            self.assertEqual(widths[index], width)
            self.assertTrue(320 <= width <= 400)
        for index, minimum in MIN_COLUMN_WIDTHS.items():
            self.assertGreaterEqual(widths[index], minimum)
        self.assertEqual(widths[0], 216)  # Preserve auto-fitted width, plus filter clearance.
        params = self.book.fetch_sheet_metadata.call_args.kwargs['params']
        self.assertNotIn('rowData', params['fields'])  # Geometry reads do not fetch customer data.

    def test_large_auto_fitted_columns_are_capped_and_small_ones_have_minimums(self):
        self.book.fetch_sheet_metadata.return_value['sheets'][0]['data'][0]['columnMetadata'] = [
            {'pixelSize': 2000 if index % 2 else 5} for index in range(20)]
        self.assertTrue(self.crm._ensure_sheet_columns_layout(self.sheet))
        widths = {item['updateDimensionProperties']['range']['startIndex']:
                  item['updateDimensionProperties']['properties']['pixelSize']
                  for item in self.requests() if 'updateDimensionProperties' in item}
        self.assertEqual(widths[1], 320)
        self.assertEqual(widths[4], MIN_COLUMN_WIDTHS[4])
        self.assertEqual(widths[18], 380)

    def test_long_inquiry_is_saved_unchanged_and_layout_is_throttled(self):
        self.crm.ensure_sheet_initialized()
        self.book.batch_update.reset_mock()
        self.book.fetch_sheet_metadata.reset_mock()
        self.sheet.append_row.return_value = {'updates': {'updatedRange': "'Заявки'!A4:S4"}}
        row = sheet_row(10, status=NEW)
        row[10] = 'Состав услуг: ' + 'чан, парение, дополнительные гости; ' * 25
        row[18] = 'Длинный комментарий, который должен переноситься. ' * 30
        expected = list(row)
        with patch.object(self.crm, 'find_row', return_value=None):
            for _ in range(10):
                self.assertEqual(self.crm.append(row), 4)
            self.book.batch_update.assert_not_called()
            with patch('garmonia_demo.storage.sheets_crm.time.monotonic', return_value=100 + SHEETS_LAYOUT_REFRESH_SEC):
                self.crm.append(row)
        self.sheet.append_row.assert_called_with(expected[:19], value_input_option='USER_ENTERED',
                                                 table_range='A1:S1', insert_data_option='INSERT_ROWS')
        self.assertEqual(row, expected)
        self.assertEqual(self.book.batch_update.call_count, 2)
        self.book.fetch_sheet_metadata.assert_called_once()
        with patch('garmonia_demo.storage.sheets_crm.time.monotonic', return_value=1000):
            self.assertFalse(self.crm._ensure_sheet_columns_layout(self.sheet))
        self.assertEqual(self.book.batch_update.call_count, 2)  # Unchanged sheets make no extra requests.

    def test_status_updates_refresh_layout_at_most_once_per_window(self):
        self.crm.ensure_sheet_initialized()
        self.book.batch_update.reset_mock()
        with patch.object(self.crm, 'find_row', return_value=2):
            self.crm.set_status(10, NEW)
            self.book.batch_update.assert_not_called()
            with patch('garmonia_demo.storage.sheets_crm.time.monotonic', return_value=401):
                for _ in range(10):
                    self.crm.set_status(10, NEW)
        self.assertEqual(self.book.batch_update.call_count, 2)

    def test_layout_failure_does_not_fail_or_duplicate_saved_delivery(self):
        self.crm.worksheet = self.sheet
        self.sheet.append_row.return_value = {'updates': {'updatedRange': "'Заявки'!A4:S4"}}
        self.book.batch_update.side_effect = TimeoutError
        with patch.object(self.crm, 'find_row', return_value=None), self.assertLogs(
                'garmonia_demo.storage.sheets_crm', level='WARNING'):
            self.assertEqual(self.crm.append(sheet_row(10)), 4)
        self.assertIn(12, self.crm._layout_dirty)
        self.assertEqual(self.book.batch_update.call_count, 2)  # Status rules and geometry fail independently.
        self.assertFalse(self.crm._ensure_sheet_columns_layout(self.sheet))
        self.book.batch_update.side_effect = None
        with patch('garmonia_demo.storage.sheets_crm.time.monotonic', return_value=401):
            self.assertTrue(self.crm._ensure_sheet_columns_layout(self.sheet))
        self.assertNotIn(12, self.crm._layout_dirty)

    def test_archive_is_formatted_after_copy_and_live_sheet_refreshed(self):
        self.crm.worksheet = self.sheet
        archive = Mock(id=13, title='Архив 2026', col_count=20, row_count=1000)
        archive.row_values.return_value = []
        archive.get.return_value = []
        self.book.worksheet.return_value = archive
        self.book.fetch_sheet_metadata.return_value = {'sheets': []}
        row = sheet_row(10)
        self.sheet.get.side_effect = [[row], [row], []]
        order = []
        archive.append_rows.side_effect = lambda *args, **kwargs: order.append('copy')
        def batch(payload):
            for request in payload['requests']:
                if request.get('repeatCell', {}).get('range', {}).get('sheetId') == 13:
                    order.append('archive-layout')
        self.book.batch_update.side_effect = batch
        self.assertEqual(self.crm.archive_completed_sheet_rows(now=NOW), (1, {}))
        self.assertLess(order.index('copy'), order.index('archive-layout'))
        formatted = {request['repeatCell']['range']['sheetId'] for request in self.requests() if 'repeatCell' in request}
        self.assertEqual(formatted, {12, 13})
        self.assertIn(13, self.crm._layout_initialized)
        self.assertIn(12, self.crm._layout_initialized)
