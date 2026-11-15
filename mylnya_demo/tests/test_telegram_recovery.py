from datetime import datetime, timedelta
from unittest.mock import Mock

import gspread

from garmonia_demo.application.booking_pilot import calc_review_send_time
from garmonia_demo.storage.sheets_crm import BALANCE_FORMULA, monthly_title
from mylnya_demo.booking import Booking
from mylnya_demo.bot import TelegramBooking
from mylnya_demo.crm import HEADERS, MylnyaSheets
from mylnya_demo.pricing import ZONE


CHAT = {"type": "private", "id": 123}
ACTOR = {"id": 123}


def test_simple_recovery_and_crm_lifecycle(tmp_path):
    now = datetime(2026, 11, 28, 10, tzinfo=ZONE)
    start = datetime(2026, 12, 1, 0, tzinfo=ZONE)
    calls = []

    def call(method, payload, *, timeout):
        calls.append((method, payload))
        return {"message_id": len(calls)}

    crm = MylnyaSheets("unused", "unused", "Ранние заявки")
    crm.spreadsheet = Mock()
    crm._ensure_sheet_status_rules = Mock(return_value=True)
    crm._ensure_sheet_columns_layout = Mock(return_value=True)
    template = Mock(title=crm.template_title, id=9, col_count=24, row_count=1000)
    template.get.return_value = []
    template.row_values.return_value = HEADERS
    tabs = {template.title: template}
    rows = {}

    def worksheet(title):
        if title not in tabs:
            raise gspread.WorksheetNotFound(title)
        return tabs[title]

    def duplicate(sheet_id, *, insert_sheet_index, new_sheet_name):
        assert sheet_id == template.id
        title = new_sheet_name
        sheet = tabs[title] = Mock(title=title, id=len(tabs) + 10)
        rows[title] = []
        sheet.get.side_effect = lambda *args, **kwargs: rows[title]

        def append(row, **kwargs):
            rows[title].append(row)
            # Lose the response after Sheets has accepted the row.
            raise ConnectionError()

        sheet.append_row.side_effect = append
        return sheet

    crm.spreadsheet.worksheet.side_effect = worksheet
    crm.spreadsheet.duplicate_sheet.side_effect = duplicate
    crm.spreadsheet.worksheets.side_effect = lambda: list(tabs.values())
    crm.spreadsheet.values_batch_get.side_effect = lambda ranges, **kwargs: {
        "valueRanges": [{"values": rows[address.split("'!")[0][1:]]} for address in ranges],
    }

    path = tmp_path / "telegram.sqlite3"
    clock = lambda: now.timestamp()
    booking = Booking(path, crm, clock, transport=call)
    bot = TelegramBooking(call, booking)
    update_id = 0

    def update(event, *, commit_only=False):
        nonlocal update_id
        update_id += 1
        envelope = {"update_id": update_id, **event}
        if commit_only:
            _, statuses = bot.poller.prepare_update(0, envelope, int(clock()))
            bot.poller.commit_update(0, envelope, int(clock()), statuses)
        else:
            bot.poller.process(0, envelope)
        return envelope

    def message(text):
        return update({"message": {"chat": CHAT, "from": ACTOR, "text": text}})

    def click(label, *, commit_only=False):
        keyboard = booking.messages(123)[-1]["reply_markup"]["inline_keyboard"]
        button = next(button for row in keyboard for button in row if button["text"].startswith(label))
        return update({"callback_query": {"id": str(update_id + 1), "from": ACTOR, "message": {"chat": CHAT},
                                         "data": button["callback_data"]}}, commit_only=commit_only)

    def drain():
        while booking.worker.send_one():
            pass

    message("/simple")
    stale = click("Беседка")
    update({"callback_query": stale["callback_query"]})
    assert "устарела" in calls[-1][1]["text"]
    click("Мироновна")
    message("30.11.2026")

    # A restart in the middle preserves the selected venue and visit date.
    booking = Booking(path, crm, clock, transport=call)
    bot = TelegramBooking(call, booking)
    message("/simple")
    click("Продолжить")
    click("Правила бани")
    assert "48 часов" in booking.messages(123)[-1]["text"]
    click("Вернуться к записи")
    message("00:00")
    message("3")
    assert "от 2 до 2" in booking.messages(123)[-1]["text"]
    message("2")
    message("4")
    click("Изменить параметры")
    click("Количество гостей")
    message("6")
    assert "гостей: 6" in booking.messages(123)[-1]["text"]
    click("Продолжить к контактам")
    message("Анна, +79991234567")
    confirmation = click("✅ Да, отправить заявку", commit_only=True)
    with booking.repository.connect() as db:
        assert db.execute("SELECT checkpointed FROM processed_updates WHERE update_id=?",
                          (update_id,)).fetchone()[0] == 0
        assert db.execute("SELECT released FROM delivery_jobs WHERE method='appendSheetRow'").fetchone()[0] == 0

    # Recover after committing the confirmation and before advancing the offset.
    booking = Booking(path, crm, clock, transport=call)
    bot = TelegramBooking(call, booking)
    bot.poller.recover()
    bot.poller.process(0, confirmation)
    assert len(booking.inquiries_table(123)) == 1
    assert booking.inquiries_table(123)[0]["snapshot"]["business_day"] == "2026-11-30"
    with booking.repository.connect() as db:
        assert db.execute("SELECT next_offset FROM poll_checkpoint").fetchone()[0] == update_id + 1
        assert db.execute("SELECT status FROM simple_bookings").fetchone()[0] == "submitted"

    drain()
    title = monthly_title(start.date())
    assert len(rows[title]) == 1
    row = rows[title][0]
    assert row[5:10] == ["Telegram · Simple", "Мироновна / Беседка Комфорт", "01.12.2026 в 00:00", 2, 6]
    assert row[20:] == ["Telegram", "🆕 Новый клиент"]
    assert template.update.call_args.kwargs["values"] == [crm.monthly_headers[20:23] + [BALANCE_FORMULA]]
    assert booking.inquiries_table(123)[0]["status"] == "queued"
    now += timedelta(seconds=60)
    drain()
    tabs[title].append_row.assert_called_once()
    assert booking.inquiries_table(123)[0]["status"] == "delivered"

    row[2] = "Подтверждена"
    for hours in (24, 3):
        now = start - timedelta(hours=hours)
        booking.pilot.tick(int(clock()))
        drain()
        text = calls[-1][1]["text"]
        assert "01.12.2026 в 00:00" in text
        assert ("Памятка гостя" in text) == (hours == 3)
        if hours == 3:
            assert "травяной чай в подарок" in text
        sent = len(calls)
        booking.pilot.tick(int(clock()))
        drain()
        assert len(calls) == sent

    row[2] = "Выполнена"
    now = calc_review_send_time(start + timedelta(hours=2))
    booking.pilot.tick(int(clock()))
    drain()
    assert "от 1 до 5" in calls[-1][1]["text"]
    review_id = len(calls)
    rate = calls[-1][1]["reply_markup"]["inline_keyboard"][0][-1]["callback_data"]
    update({"callback_query": {"id": "rating", "from": ACTOR,
                               "message": {"chat": CHAT, "message_id": review_id}, "data": rate}})
    drain()
    assert calls[-1][0] == "editMessageText"
    booking.pilot.tick(int(clock()))
    tabs[title].update_cell.assert_called_once_with(2, 23, "5 ⭐️")


def test_legacy_order_keeps_its_row_and_can_receive_rating():
    crm = MylnyaSheets("unused", "unused", "Ранние заявки")
    legacy = Mock(title=crm.worksheet_name, col_count=20)
    legacy.row_values.return_value = HEADERS
    legacy.col_values.return_value = []
    monthly = Mock(title="Заявки Декабрь 2026")
    original = [23, "", "Выполнена"]
    crm._template = Mock()
    crm._sheet_content_changed = Mock()
    crm.get_or_create_monthly_sheet = Mock(return_value=monthly)
    crm.spreadsheet = Mock()
    crm.spreadsheet.worksheet.return_value = legacy
    legacy.get.return_value = [original]
    crm.read_booking_rows = Mock(return_value={legacy.title: [original], monthly.title: []})

    assert crm.append_monthly(original, datetime(2026, 12, 1).date(), "Постоянный клиент") == (legacy.title, 2)
    monthly.append_row.assert_not_called()
    assert crm.write_rating(23, 4, legacy.title)
    legacy.resize.assert_called_once_with(cols=23)
    assert [call.args for call in legacy.update_cell.call_args_list] == [
        (1, 23, "Оценка клиента"), (2, 23, "4 ⭐️"),
    ]
