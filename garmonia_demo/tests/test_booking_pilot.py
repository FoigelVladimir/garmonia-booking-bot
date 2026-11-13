import json
from datetime import datetime, time, timedelta
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from garmonia_demo.application.booking_pilot import BookingPilot, calc_review_send_time, customer_label, guest_memo, visit_window
from garmonia_demo.application.quotes import Quotes
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.storage.repository import Repository
from garmonia_demo.storage.sheets_crm import (
    BALANCE_FORMULA, MONTHLY_HEADERS, MONTHLY_STATUSES, MonthlySheetsCRM, monthly_title, normalize_phone,
)
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.telegram.polling import Poller


@pytest.fixture
def pilot(tmp_path):
    repo = Repository(tmp_path / "bookings.sqlite3")
    crm = Mock(spec=MonthlySheetsCRM)
    crm.is_monthly.side_effect = MonthlySheetsCRM.is_monthly
    crm.numbered_rows.side_effect = MonthlySheetsCRM.numbered_rows
    quotes = Quotes()
    pilot = BookingPilot(repo, crm, quotes, {"GOOGLE_MAPS_REVIEW_URL": "https://maps.google.com/example"})
    pilot.start = datetime(2026, 12, 1, 18, tzinfo=quotes.timezone)
    pilot.end = pilot.start + timedelta(hours=3)
    created = int((pilot.start - timedelta(days=4)).timestamp())
    with repo.write() as db:
        quote, revision = quotes.open_cottage(db, 123, created)
        db.execute("INSERT INTO inquiries(id,quote_id,quote_revision,kind,attempt_no,status,snapshot) "
                   "VALUES(1,?,?,'manual',1,'delivered','{}')", (quote, revision))
        db.execute(
            "INSERT INTO bookings(order_id,sheet_title,phone_normalized,telegram_id,visit_start_dt,visit_end_dt,"
            "total_amount,status,service,created_at) VALUES(1,?,'79991234567',123,?,?,6000,'confirmed','Только баня',?)",
            (monthly_title(pilot.start.date()), int(pilot.start.timestamp()), int(pilot.end.timestamp()), created),
        )
    return pilot


def test_visit_window_uses_earliest_arrival_and_latest_end():
    zone = ZoneInfo("Europe/Moscow")
    snapshot = {"mode": 2, "start": "2026-12-01T19:00:00+03:00", "hours": 4,
                "cottage": {"day": "2026-11-30", "nights": 2}}
    start, end = visit_window(snapshot, zone, time(16), time(12))
    assert monthly_title(start.date()) == "Заявки Ноябрь 2026"
    assert (start.hour, end.day, end.hour) == (16, 2, 12)
    assert calc_review_send_time(end) == datetime(2026, 12, 3, 10, 30, tzinfo=zone)
    assert calc_review_send_time(end + timedelta(hours=9)) == datetime(2026, 12, 3, 10, 30, tzinfo=zone)
    assert calc_review_send_time(end + timedelta(hours=10)) == datetime(2026, 12, 3, 10, tzinfo=zone)
    assert normalize_phone("+7 (999) 123-45-67") == normalize_phone("89991234567") == "79991234567"
    assert normalize_phone("+375291234567") == "375291234567"
    assert normalize_phone("+81901234567") == "81901234567"


def test_sync_uses_staff_row_and_rechecks_cancel_before_delivery(pilot):
    title = monthly_title(pilot.start.date())
    sheet_row = [1, "", "Подтверждена"] + [""] * 17 + ["Telegram"]
    manual_row = [1, "", "Не пришел", "", "89991234567"]
    pilot.crm.read_booking_rows.return_value = {title: [manual_row, sheet_row]}
    now = int((pilot.start - timedelta(hours=24)).timestamp())
    statuses = pilot.sync_sheet_statuses(now)
    assert statuses == {1: "confirmed"}
    with pilot.repository.write() as db:
        assert db.execute("SELECT status FROM manual_bookings").fetchone()[0] == "no_show"
        assert db.execute("SELECT row_number FROM bookings").fetchone()[0] == 3
        pilot.enqueue_due(db, now, statuses)
        pilot.enqueue_due(db, now, statuses)
    pilot.crm.locate.return_value = (title, 3, [1, "", "Отмена"])
    call = Mock()
    worker = Worker(pilot.repository, call, lambda: now, telegram_admin=False, booking_pilot=pilot)
    assert worker.send_one()
    assert not worker.send_one()
    call.assert_not_called()


def test_guest_memo_and_rating_are_idempotent(pilot):
    pilot.memo["enabled"] = True
    pilot.memo["wifi_password"] = "a<&"
    assert "<code>a&lt;&amp;</code>" in guest_memo(pilot.memo, pilot.start)
    now = int((pilot.start - timedelta(hours=3)).timestamp())
    with pilot.repository.write() as db:
        pilot.enqueue_due(db, now, {1: "confirmed"})
        memo = json.loads(db.execute("SELECT payload FROM delivery_jobs").fetchone()[0])
        assert "reply_markup" not in memo
        assert "Памятка гостя" in memo["text"]
        db.execute("UPDATE delivery_jobs SET status='sent'")
    now = int(calc_review_send_time(pilot.end).timestamp())
    title = monthly_title(pilot.start.date())
    pilot.crm.locate.return_value = (title, 2, [1, "", "Выполнена"])
    with pilot.repository.write() as db:
        pilot.enqueue_due(db, now, {1: "completed"})
    call = Mock(return_value={"message_id": 72})
    worker = Worker(pilot.repository, call, lambda: now, telegram_admin=False, booking_pilot=pilot)
    assert worker.send_one()
    poller = Poller(pilot.repository, call, QuoteHandlers(Quotes(), booking_pilot=pilot), lambda: now)
    for update_id, actor, message_id, stars in ((1, 456, 72, 5), (2, 123, 73, 5), (3, 123, 72, 2), (4, 123, 72, 4)):
        poller.process(0, {"update_id": update_id, "callback_query": {
            "id": str(update_id), "from": {"id": actor}, "data": f"rate:1:{stars}",
            "message": {"message_id": message_id, "chat": {"type": "private", "id": actor}},
        }})
    assert worker.send_one()
    assert not worker.send_one()
    assert call.call_args.args[0] == "editMessageText"
    assert call.call_args.args[1]["reply_markup"] == {"inline_keyboard": []}
    assert "Спасибо за вашу оценку!" in call.call_args.args[1]["text"]
    pilot.crm.read_booking_rows.return_value = {}
    pilot.crm.write_rating.return_value = True
    pilot.tick(now)
    pilot.tick(now + 30)
    pilot.crm.write_rating.assert_called_once_with(1, 2, title)


def test_history_prefers_repeat_cancellations_over_loyalty(pilot):
    now = int((pilot.end + timedelta(days=1)).timestamp())
    new = {"order_id": 2, "created_at": now, "telegram_id": 123, "phone_normalized": "79991234567"}
    with pilot.repository.write() as db:
        assert "LTV: 6 000 ₽" in customer_label(db, new, now, 2)
        db.execute("INSERT INTO manual_bookings VALUES('test',2,'79991234567',?,0,'no_show')", (now - 1,))
        assert "отмен: 1" in customer_label(db, new, now, 2)
        db.execute("INSERT INTO manual_bookings VALUES('test',3,'79991234567',?,0,'cancelled')", (now - 1,))
        assert "Отмен/неявок: 2" in customer_label(db, new, now, 2)


def test_month_sheet_duplicates_template_and_appends_safely():
    import gspread

    crm = MonthlySheetsCRM("id", "unused", "Заявки")
    crm.spreadsheet = Mock()
    crm._template = Mock(id=11)
    sheet = Mock(id=12, title="Заявки Декабрь 2026")
    crm.spreadsheet.worksheet.side_effect = gspread.WorksheetNotFound
    crm.spreadsheet.duplicate_sheet.return_value = sheet
    sheet.get.return_value = []
    sheet.append_row.return_value = {"updates": {"updatedRange": "'Заявки Декабрь 2026'!A8:V8"}}
    crm._sheet_content_changed = Mock()
    row = [3, "", "Новая", "Анна", "'+79991234567"] + [""] * 14
    day = datetime(2026, 12, 1).date()
    assert crm.append_monthly(row, day, "🆕 Новый клиент") == (sheet.title, 8)
    crm.spreadsheet.duplicate_sheet.assert_called_once_with(11, insert_sheet_index=0, new_sheet_name=sheet.title)
    sheet.show.assert_called_once()
    assert sheet.append_row.call_args.kwargs == {
        "value_input_option": "USER_ENTERED", "insert_data_option": "INSERT_ROWS", "table_range": "A1",
    }
    assert sheet.append_row.call_args.args[0][4] == "'79991234567"
    assert crm.get_or_create_monthly_sheet(day) is sheet


def test_template_initializes_formula_validation_and_layout():
    crm = MonthlySheetsCRM("id", "unused", "Заявки")
    crm.spreadsheet = Mock()
    sheet = Mock(id=7, col_count=20)
    sheet.row_values.return_value = MONTHLY_HEADERS[:20]
    sheet.get.return_value = []
    crm.ensure_tab = Mock(return_value=sheet)
    crm._ensure_sheet_status_rules = Mock(return_value=True)
    crm._ensure_sheet_columns_layout = Mock(return_value=True)
    assert crm._ensure_template() is sheet
    assert crm._ensure_template() is sheet
    sheet.resize.assert_called_once_with(cols=24)
    sheet.hide.assert_called_once()
    sheet.update.assert_called_once_with(range_name="U1:X1", values=[MONTHLY_HEADERS[20:23] + [BALANCE_FORMULA]],
                                         value_input_option="USER_ENTERED")
    assert ";" in BALANCE_FORMULA and "P:P-Q:Q" in BALANCE_FORMULA
    requests = crm.spreadsheet.batch_update.call_args.args[0]["requests"]
    assert requests[0]["setDataValidation"]["range"]["startColumnIndex"] == 20
    crm._ensure_sheet_status_rules.assert_called_once_with(sheet, force=True, statuses=MONTHLY_STATUSES)


def test_monthly_maintenance_does_not_recreate_removed_legacy_tab():
    crm = MonthlySheetsCRM("id", "unused", "Заявки")
    crm.spreadsheet = Mock()
    crm._template = Mock()
    crm.spreadsheet.worksheets.return_value = [Mock(title="Заявки Ноябрь 2026")]
    assert crm.archive_completed_sheet_rows() == (0, {})
    crm.spreadsheet.add_worksheet.assert_not_called()
