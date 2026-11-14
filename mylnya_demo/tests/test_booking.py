import os
import threading
from datetime import datetime

import pytest
from playwright.sync_api import expect, sync_playwright

from mylnya_demo.booking import Booking
from mylnya_demo.bot import TelegramBooking
from garmonia_demo.telegram.transport import TelegramError
from mylnya_demo.crm import MylnyaSheets
from mylnya_demo.preview_server import PreviewServer, configured_crm
from mylnya_demo.pricing import ZONE, Visit


THURSDAY = datetime(2026, 11, 19, 10, tzinfo=ZONE)


def book(booking, chat, visit):
    booking.widget_query(chat, visit.payload(), THURSDAY.date())
    booking.chat_message(chat, "Иван, будем к 18:00, +79991234567")
    actions = booking.messages(chat)[-1]["reply_markup"]["inline_keyboard"]
    action = actions[0][0]["callback_data"]
    booking.callback(chat, action)
    with pytest.raises(ValueError, match="устарело"):
        booking.callback(chat, action)
    while booking.worker.send_one():
        pass


def test_same_day_replacement_quota_and_omsk_sheet_row(tmp_path):
    booking = Booking(tmp_path / "quotes.sqlite3", clock=THURSDAY.timestamp)
    for offset in (1, 1, 2, 3, 4):
        book(booking, 123, Visit(offset=offset))
    rows = list(reversed(booking.inquiries_table(123)))
    assert [row["status"] for row in rows] == ["superseded", "superseded", "delivered", "delivered", "delivered"]
    assert len(booking.crm.rows) == 5
    snapshot = rows[-1]["snapshot"]
    assert snapshot["start"].endswith("+06:00")
    assert (snapshot["client_name"], snapshot["client_phone"], snapshot["note"]) == (
        "Иван", "+79991234567", "будем к 18:00",
    )
    sheet_row = booking.inquiries.sheet_row(5, THURSDAY.timestamp(), snapshot, None)
    assert sheet_row[1] == "19.11.2026 в 10:00"
    assert sheet_row[7].endswith("18:00")
    assert MylnyaSheets.archive_year(sheet_row, datetime(2026, 12, 1, tzinfo=ZONE)) == 2026
    assert MylnyaSheets.archive_year(sheet_row, datetime.fromisoformat(snapshot["start"])) is None


def test_midnight_uses_selected_business_day(tmp_path):
    booking = Booking(tmp_path / "quotes.sqlite3", clock=THURSDAY.timestamp)
    book(booking, 123, Visit(hour=24, duration=2))
    [row] = booking.inquiries_table(123)
    assert row["snapshot"]["business_day"] == "2026-11-19"
    assert row["snapshot"]["start"].startswith("2026-11-20T00:00")
    assert row["snapshot"]["end"].startswith("2026-11-20T02:00")


def test_manage_request_edit_cancel_and_cutoff(tmp_path):
    booking = Booking(tmp_path / "quotes.sqlite3", clock=THURSDAY.timestamp)
    booking.callback(123, "my_requests")
    assert booking.messages(123)[-1]["text"] == "У вас пока нет заявок."
    book(booking, 123, Visit(offset=3))
    with pytest.raises(ValueError, match="не найдена"):
        booking.callback(456, "mylnya:open:1")
    state = booking.callback(123, "mylnya:edit:1")["widget"]
    assert state["edit"] == 1 and state["visit"][:7] == [0, 0, 3, 18, 3, 6, 0]
    booking.widget_query(123, Visit(offset=4, hall=1).payload(), THURSDAY.date(), edit_id=1)
    booking.chat_message(123, "Иван, +79991234567")
    card = booking.messages(123)[-1]
    assert "Мироновна" in card["text"] and "заменяет заявку №1" in card["text"]
    booking.callback(123, card["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
    booking.callback(123, "mylnya:ask:2")
    assert booking.messages(123)[-1]["text"] == "Отменить заявку №2?"
    booking.callback(123, "mylnya:cancel:2")
    while booking.worker.send_one():
        pass
    assert [row["status"] for row in booking.inquiries_table(123)] == ["cancelled", "superseded"]
    assert booking.crm.rows[-1][2] == "Отменена клиентом"
    book(booking, 123, Visit(offset=1))
    with pytest.raises(ValueError, match="48 часов"):
        booking.callback(123, "mylnya:cancel:3")


def test_legacy_crm_settings_are_ignored(monkeypatch):
    monkeypatch.setenv("MYLNYA_GOOGLE_SHEETS_ID", "")
    monkeypatch.setenv("MYLNYA_GOOGLE_CREDENTIALS_FILE", "")
    monkeypatch.setenv("GOOGLE_SHEETS_ID", "legacy")
    monkeypatch.setenv("GOOGLE_CREDENTIALS_FILE", "legacy.json")
    assert configured_crm() is None


def test_telegram_widget_and_simple_use_same_booking_flow(tmp_path):
    calls = []

    def call(method, payload):
        calls.append((method, payload))
        if method == "sendWidget":
            return {"message_id": 42}

    booking = Booking(tmp_path / "telegram.sqlite3", clock=THURSDAY.timestamp)
    telegram = TelegramBooking(call, booking)
    chat = {"id": 123, "type": "private"}
    telegram.process({"message": {"chat": chat, "text": "/start"}})
    assert calls[-1][0] == "sendWidget"
    assert len(calls[-1][1]["chat_data"].encode()) <= 1024
    telegram.process({"widget_query": {"id": "w", "chat": chat, "from": {"id": 123}, "message_id": 42,
                                       "data": Visit(hall=2, offset=1).payload()}})
    assert calls[-1][0] == "answerWidgetQuery" and '"ok":1' in calls[-1][1]["data"]
    assert "Любая свободная" in booking.messages(123)[-1]["text"]
    telegram.process({"message": {"chat": chat, "text": "/simple 2026-11-21 18 3 6 любая баня"}})
    assert "21.11.2026" in booking.messages(123)[-1]["text"]
    telegram.process({"message": {"chat": chat, "text": "Иван, +79991234567"}})
    action = booking.messages(123)[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    telegram.process({"callback_query": {"id": "b", "message": {"chat": chat},
                                         "from": {"id": 123}, "data": action}})
    assert booking.inquiries_table(123)[0]["snapshot"]["hall_id"] == "any"

    def unavailable(method, payload):
        if method == "sendWidget":
            raise TelegramError("sendWidget: unavailable", definite=True)
        call(method, payload)

    telegram.call = unavailable
    telegram.process({"message": {"chat": chat, "text": "/start"}})
    assert calls[-1][0] == "sendMessage" and "/simple" in calls[-1][1]["text"]


def test_browser_full_booking(tmp_path):
    with PreviewServer(0, Booking(tmp_path / "preview.sqlite3", clock=THURSDAY.timestamp)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel=os.getenv("MYLNYA_TEST_BROWSER"))
                page = browser.new_page(viewport={"width": 980, "height": 900})
                page.goto(server.origin)
                frame = page.frame_locator("#widget")
                expect(page.locator("#zlib")).to_contain_text("PASS")
                expect(frame.get_by_text("Пятый час бесплатно", exact=False)).to_be_visible()
                expect(frame.get_by_text("Скидка 15%", exact=False)).to_be_visible()
                frame.get_by_role("button", name="Правила бани").click()
                expect(frame.get_by_text("за 48 часов", exact=False)).to_be_visible()
                frame.get_by_role("button", name="Назад").click()
                frame.get_by_role("button", name="Выбрать 5 ч").click()
                expect(frame.get_by_text("Учтены часы в подарок: 1")).to_be_visible()
                page.get_by_role("button", name="Пятница 14:00–17:00").click()
                frame.get_by_role("button", name="Выбрать 5 ч").click()
                frame.get_by_role("button", name="Выбрать 10 ч").click()
                expect(frame.get_by_text("Учтены часы в подарок: 2")).to_be_visible()
                frame.get_by_role("button", name="03 Расчёт").click()
                expect(frame.get_by_text("Акция 8+2", exact=False)).to_be_visible()
                expect(frame.get_by_text("27 500 ₽", exact=True)).to_be_visible()
                page.get_by_role("button", name="Дневной 14:00–17:00").click()
                expect(frame.get_by_text("6 000 ₽", exact=True)).to_be_visible()
                frame.get_by_role("button", name="Любая свободная").click()
                expect(frame.get_by_text("Зал уточнит администратор")).to_be_visible()
                expect(frame.locator(".line button")).to_have_count(16)
                frame.get_by_role("button", name="13:00", exact=True).click()
                expect(frame.get_by_text("4 500 ₽", exact=True)).to_be_visible()
                frame.get_by_role("button", name="14:00", exact=True).click()
                expect(frame.get_by_text("Пятый час бесплатно", exact=False)).to_be_visible()
                expect(frame.get_by_text("Дневной тариф с акцией не суммируется")).to_be_visible()
                expect(frame.get_by_role("button", name="Выбрать 5 ч")).to_have_count(0)
                frame.get_by_role("button", name="Мироновна").click()
                expect(frame.get_by_text("6 000 ₽", exact=True)).to_be_visible()
                frame.get_by_role("button", name="02 Дополнения").click()
                frame.locator(".item", has_text="Веник Берёза").get_by_role("button", name="+").click()
                frame.get_by_role("button", name="Запарить веники", exact=False).click()
                frame.get_by_role("button", name="03 Расчёт").click()
                expect(frame.get_by_text("6 400 ₽", exact=True)).to_be_visible()
                bounds = page.locator("#widget").bounding_box()
                assert bounds["width"] == 375
                assert bounds["height"] <= 600
                frame.get_by_role("button", name="Сохранить и отправить заявку").click()
                expect(page.locator("#payload")).to_contain_text("m1|")
                assert len(page.locator("#payload").inner_text().encode()) <= 64
                expect(page.get_by_text("Напишите имя и номер телефона", exact=False)).to_be_visible()
                page.get_by_role("textbox", name="Сообщение боту").fill("Иван, будем к 18:00, +79991234567")
                page.get_by_role("button", name="Отправить сообщение").click()
                expect(page.get_by_text("Пожелание: будем к 18:00", exact=False)).to_be_visible()
                page.get_by_role("button", name="Да, отправить заявку").click()
                expect(page.get_by_text("Заявка №1 сохранена", exact=False)).to_be_visible()
                page.get_by_role("button", name="Заявки в SQLite").click()
                expect(page.locator("#rows")).to_contain_text("6400 ₽")
                while server.booking.worker.send_one():
                    pass
                assert len(server.booking.crm.rows) == 1
                page.locator("#my-requests").click()
                page.get_by_role("button", name="Открыть заявку №1").click()
                expect(page.get_by_text("Сохранена в стенде", exact=False).last).to_be_visible()
                browser.close()
        finally:
            server.shutdown()
            thread.join()
