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
from mylnya_demo.pricing import ITEMS, ZONE, Visit, price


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
        book(booking, 123, Visit(offset=offset, birthday=1))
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
    assert "День рождения:" in sheet_row[14] and "Скидку подтвердит администратор." in sheet_row[14]
    assert any("Скидку подтвердит администратор." in message["text"] for message in booking.messages(123))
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

    def call(method, payload, *, timeout):
        calls.append((method, payload))
        if method == "sendWidget":
            return {"message_id": 42}

    transport = call

    def dispatch(method, payload, *, timeout):
        return transport(method, payload, timeout=timeout)

    booking = Booking(tmp_path / "telegram.sqlite3", clock=THURSDAY.timestamp, transport=dispatch)
    telegram = TelegramBooking(dispatch, booking)
    chat = {"id": 123, "type": "private"}
    update_id = 0

    def process(update, *, deliver_widget=False):
        nonlocal update_id
        update_id += 1
        if "message" in update:
            update["message"]["from"] = {"id": 123}
        telegram.poller.process(0, {"update_id": update_id, **update})
        if deliver_widget:
            while booking.worker.send_one():
                pass

    process({"message": {"chat": chat, "text": "/start"}}, deliver_widget=True)
    assert calls[-1][0] == "sendWidget"
    assert len(calls[-1][1]["chat_data"].encode()) <= 1024
    process({"widget_query": {"id": "w", "chat": chat, "from": {"id": 123}, "message_id": 42,
                                       "data": Visit(hall=2, offset=1).payload()}})
    assert calls[-1][0] == "answerWidgetQuery" and '"ok":1' in calls[-1][1]["data"]
    assert "Любая свободная" in booking.messages(123)[-1]["text"]
    for payload, reply in (("rules", "Правила бани"), ("my_requests", "У вас пока нет заявок.")):
        process({"widget_query": {"id": payload, "chat": chat, "from": {"id": 123},
                                           "message_id": 42, "data": payload}})
        assert calls[-1][0] == "answerWidgetQuery" and '"ok":1' in calls[-1][1]["data"]
        assert reply in booking.messages(123)[-1]["text"]
    process({"message": {"chat": chat, "text": "/simple 2026-11-21 18 3 6 любая баня"}})
    assert "21.11.2026" in booking.messages(123)[-1]["text"]
    process({"message": {"chat": chat, "text": "Иван, +79991234567"}})
    action = booking.messages(123)[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    process({"callback_query": {"id": "b", "message": {"chat": chat},
                                         "from": {"id": 123}, "data": action}})
    assert booking.inquiries_table(123)[0]["snapshot"]["hall_id"] == "any"

    def unavailable(method, payload, *, timeout):
        if method == "sendWidget":
            raise TelegramError("sendWidget: unavailable", definite=True)
        return call(method, payload, timeout=timeout)

    transport = unavailable
    process({"message": {"chat": chat, "text": "/start"}}, deliver_widget=True)
    notice = next(payload for method, payload in reversed(calls)
                  if method == "sendMessage" and "Калькулятор не открылся" in payload["text"])
    action = notice["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    process({"callback_query": {"id": "fallback", "message": {"chat": chat}, "from": {"id": 123}, "data": action}})
    assert "Что хотите забронировать?" in booking.messages(123)[-1]["text"]


def test_mylnya_crm_rejects_harmony_spreadsheet(monkeypatch):
    monkeypatch.setenv("GOOGLE_SHEETS_ID", "harmony")
    monkeypatch.setenv("MYLNYA_GOOGLE_SHEETS_ID", "harmony")
    monkeypatch.setenv("MYLNYA_GOOGLE_CREDENTIALS_FILE", "unused.json")
    with pytest.raises(ValueError, match="отдельную Google Таблицу"):
        configured_crm()


@pytest.mark.parametrize("width", [320, 390])
def test_browser_full_booking(tmp_path, width):
    with PreviewServer(0, Booking(tmp_path / "preview.sqlite3", clock=THURSDAY.timestamp)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel=os.getenv("MYLNYA_TEST_BROWSER"))
                page = browser.new_page(viewport={"width": 980, "height": 900})
                page.goto(server.origin)
                page.add_style_tag(content=f".phone{{width:{width + 26}px}}#widget{{max-width:none}}")
                frame = page.frame_locator("#widget")
                steps = ["Визит", "Опции", "Акции", "Расчёт"]
                expect(frame.locator("nav button")).to_have_text(steps)
                for step in steps:
                    frame.get_by_role("button", name=step, exact=True).click()
                    assert frame.locator("body").evaluate(
                        """body => body.scrollWidth === innerWidth && body.offsetHeight <= 600 &&
                            [...body.querySelectorAll('button')].every(b => b.scrollWidth <= b.clientWidth + 1)"""
                    ), (width, step)
                primary = frame.locator(".receipt-finance .receipt-book")
                expect(frame.locator(".receipt-visit .receipt-description strong")).to_have_text("Зал «Никитична»")
                expect(frame.locator(".receipt-gift .receipt-description strong")).to_have_text("Травяной чай в подарок")
                expect(frame.locator(".receipt-gift svg")).to_have_count(1)
                expect(frame.locator(".receipt-gift .receipt-amount")).to_have_text("0 ₽")
                discounts = frame.locator(".receipt-discounts")
                breakdown = frame.locator(".receipt-breakdown")
                expect(discounts).to_have_count(0)
                expect(breakdown).to_have_count(0)
                assert primary.bounding_box()["height"] == 48
                assert primary.evaluate("button => getComputedStyle(button).fontFamily.includes('Source Sans 3')")
                frame.get_by_role("button", name="Визит", exact=True).click()
                expect(frame.get_by_text("Место, в котором можно выдохнуть")).to_be_visible()
                expect(frame.get_by_text("Предварительный расчёт")).to_have_count(0)
                expect(frame.get_by_text("Дети до 10 лет бесплатно")).to_be_visible()
                expect(frame.get_by_text("Отмена за 48 часов до визита или раньше")).to_have_count(0)
                frame.get_by_role("button", name="Акции").click()
                coupons = frame.locator(".promo-card")
                automatic = frame.locator(".promo-automatic")
                expect(automatic.locator(".promo-benefit")).to_have_text(["+1 час", "+2 часа", "1 500 ₽/ч"])
                expect(automatic.locator(".promo-note")).to_have_text(
                    "✦ Привилегии применяются к вашему расчёту автоматически"
                )
                expect(automatic.locator("button")).to_have_count(0)
                expect(coupons).to_have_count(2)
                expect(frame.locator(".segment")).to_be_hidden()
                accessibility_card = coupons.filter(has_text="Гостям с инвалидностью")
                accessibility = accessibility_card.locator(".promo-card-action")
                expect(accessibility).to_have_text("Выбрать")
                accessibility.click()
                expect(accessibility).to_have_text("✓ Выбрано")
                assert not server.booking.messages(123)
                frame.get_by_role("button", name="Расчёт").click()
                expect(discounts.locator(".receipt-discount-label")).to_have_text(["Гостям с инвалидностью"])
                expect(discounts.locator(".receipt-discount-value")).to_have_text(["−15%"])
                expect(discounts.locator("small")).to_have_text("Уточнит администратор.")
                expect(breakdown).to_have_count(0)
                frame.get_by_role("button", name="Акции").click()
                accessibility.click()
                birthday_card = coupons.filter(has_text="В честь дня рождения")
                expect(birthday_card).to_contain_text("От 3 часов")
                frame.get_by_role("button", name="Визит", exact=True).click()
                day = frame.locator(".item", has_text="Дата заезда")
                previous = day.locator(".count").inner_text()
                assert previous == "Чт, 19 нояб"
                expect(frame.locator("main .field svg")).to_have_count(4)
                expect(frame.locator(".visit-price")).to_contain_text("Дети до 10 лет бесплатно")
                day.get_by_role("button", name="+").click()
                expect(day.locator(".count")).to_have_text("Пт, 20 нояб")
                day.get_by_role("button", name="−").click()
                expect(day.locator(".count")).to_have_text(previous)
                expect(frame.get_by_role("button", name="Дата заезда")).to_have_count(0)
                expect(frame.get_by_role("button", name="След. выходные")).to_have_count(0)
                expect(page.locator("#zlib")).to_contain_text("PASS")
                frame.get_by_role("button", name="Правила").click()
                rules_heading = page.locator(".bubble-heading", has_text="Правила бани")
                expect(rules_heading).to_be_visible()
                assert rules_heading.evaluate("h => getComputedStyle(h).fontFamily.includes('Cormorant Garamond')")
                expect(page.get_by_text("Скидка 15%", exact=False)).to_be_visible()
                expect(page.get_by_text("за 48 часов", exact=False)).to_be_visible()
                expect(frame.get_by_text("Дата заезда", exact=True)).to_be_visible()
                page.get_by_role("button", name="Пятница 14:00–17:00").click()
                frame.get_by_role("button", name="Акции").click()
                frame.get_by_role("button", name="Визит", exact=True).click()
                hours = frame.locator(".item", has_text="Часов отдыха").get_by_role("button", name="+")
                for _ in range(2):
                    hours.click()
                frame.get_by_role("button", name="Акции").click()
                birthday = birthday_card.locator(".promo-card-action")
                expect(birthday_card).to_contain_text(
                    "Подтвердит администратор"
                )
                birthday.click()
                expect(birthday).to_have_text("✓ Выбрано")
                frame.get_by_role("button", name="Расчёт").click()
                expect(frame.locator(".money")).to_have_text("12 150 ₽")
                expect(discounts.locator(".receipt-discount-label")).to_have_text(["Акция 4+1", "День рождения (−10%)"])
                expect(discounts.locator(".receipt-discount-value")).to_have_text(["−3 500 ₽", "−1 350 ₽"])
                expect(breakdown.locator("dd")).to_have_text(["17 000 ₽", "−4 850 ₽"])
                frame.get_by_role("button", name="Акции").click()
                birthday.click()
                frame.get_by_role("button", name="Визит", exact=True).click()
                expect(frame.locator(".estimate")).to_contain_text("Час в подарок")
                expect(frame.locator(".estimate")).to_contain_text("13 500 ₽")
                frame.get_by_role("button", name="Расчёт").click()
                expect(frame.locator(".receipt-visit .receipt-amount strong")).to_have_text("13 500 ₽")
                expect(discounts.locator(".receipt-discount-value")).to_have_text(["−3 500 ₽"])
                expect(breakdown.locator("dd")).to_have_text(["17 000 ₽", "−3 500 ₽"])
                expect(frame.locator(".receipt-visit .receipt-amount small")).to_have_text("за 5 ч")
                expect(frame.locator(".receipt-share")).to_have_text("≈ 2 700 ₽ / чел")
                expect(frame.locator(".receipt-split > div").first).to_have_text("Предоплата для брони1 500 ₽")
                expect(frame.locator(".receipt-split > div").last).to_have_text("Остаток на месте12 000 ₽")
                expect(frame.locator(".receipt-progress")).to_have_attribute("value", "1500")
                expect(frame.locator(".receipt-progress")).to_have_attribute("max", "13500")
                expect(frame.locator(".receipt-visit .receipt-description small")).to_have_attribute("title", "Пт, 20.11.2026")
                expect(frame.locator(".receipt-cancellation")).to_have_text("Отмена за 48 часов до визита или раньше")
                expect(frame.locator(".ticket")).not_to_contain_text("экономия", ignore_case=True)
                frame.get_by_role("button", name="Визит", exact=True).click()
                for _ in range(5):
                    hours.click()
                frame.get_by_role("button", name="Расчёт").click()
                expect(frame.locator(".receipt-finance")).to_be_visible()
                expect(frame.get_by_text("Акция 8+2", exact=False)).to_be_visible()
                expect(frame.locator(".money")).to_have_text("27 500 ₽")
                page.get_by_role("button", name="Дневной 14:00–17:00").click()
                expect(frame.get_by_text("6 000 ₽", exact=True)).to_be_visible()
                position = frame.locator("main").evaluate("node => node.offsetTop")
                height = frame.locator("body").evaluate("node => node.offsetHeight")
                expect(frame.locator(".hall-note")).to_be_hidden()
                frame.get_by_role("button", name="Любая").click()
                expect(frame.get_by_text("Зал уточнит администратор")).to_be_visible()
                assert frame.locator("main").evaluate("node => node.offsetTop") == position
                assert frame.locator("body").evaluate("node => node.offsetHeight") > height
                expect(frame.get_by_text("Дата заезда", exact=True)).to_be_visible()
                frame.locator(".item", has_text="Время начала").get_by_role("button", name="−").click()
                expect(frame.get_by_text("4 500 ₽", exact=True)).to_be_visible()
                frame.locator(".item", has_text="Время начала").get_by_role("button", name="+").click()
                frame.get_by_role("button", name="Акции").click()
                expect(birthday).to_be_disabled()
                expect(frame.get_by_text("Не действует с дневным тарифом.", exact=False)).to_be_visible()
                accessibility.click()
                frame.get_by_role("button", name="Визит", exact=True).click()
                frame.get_by_role("button", name="Мироновна").click()
                expect(frame.get_by_text("6 000 ₽", exact=True)).to_be_visible()
                frame.get_by_role("button", name="Опции").click()
                expect(frame.locator(".chips svg")).to_have_count(3)
                expect(frame.locator(".money")).to_have_count(0)
                expect(frame.locator(".options .item")).to_have_count(5)
                for category, count in (("Мангал", 3), ("Текстиль", 4), ("Пар", 5)):
                    frame.get_by_role("button", name=f"{category} (0)").click()
                    expect(frame.locator(".options .item")).to_have_count(count)
                    assert frame.locator(".options").evaluate(
                        """list => [...list.querySelectorAll('.item')].every(row =>
                            row.scrollWidth <= row.clientWidth + 1 &&
                            [...row.querySelectorAll('.label > *')].every(label => label.getClientRects().length === 1))"""
                    )
                frame.locator(".item", has_text="Веник Дуб Канадский").get_by_role("button", name="+").click()
                assert frame.locator("body").evaluate("b => b.offsetHeight <= 600 && b.scrollWidth === innerWidth")
                frame.locator(".item", has_text="Веник Дуб Канадский").get_by_role("button", name="−").click()
                frame.locator(".item", has_text="Веник Берёза").get_by_role("button", name="+").click()
                frame.get_by_role("button", name="Запарить веники", exact=False).click()
                frame.get_by_role("button", name="Беседка (без топки)").click()
                expect(frame.get_by_text("Опции беседки")).to_be_visible()
                expect(frame.get_by_role("button", name="Пар (0)")).to_be_disabled()
                expect(frame.get_by_text("Запарить веники", exact=False)).to_have_count(0)
                expect(frame.get_by_text("Уголь для мангала")).to_be_visible()
                frame.get_by_role("button", name="Расчёт").click()
                expect(frame.locator(".receipt-visit .receipt-description small")).to_contain_text("без топки")
                expect(frame.locator(".ticket")).not_to_contain_text("Веник")
                expect(frame.locator(".segment")).to_be_hidden()
                frame.get_by_role("button", name="Опции").click()
                frame.get_by_role("button", name="Баня с парной").click()
                frame.get_by_role("button", name="Пар (0)").click()
                frame.locator(".item", has_text="Веник Берёза").get_by_role("button", name="+").click()
                frame.get_by_role("button", name="Запарить веники", exact=False).click()
                frame.get_by_role("button", name="Расчёт").click()
                expect(frame.locator(".money")).to_have_text("6 400 ₽")
                expect(discounts.locator(".receipt-discount-value")).to_have_text(["−15%"])
                bounds = page.locator("#widget").bounding_box()
                assert bounds["width"] == width
                expect(page.locator("#widget")).to_have_attribute("data-receipt", "")
                assert frame.locator(".receipt-secondary").evaluate(
                    "actions => actions.getBoundingClientRect().bottom <= innerHeight"
                )
                frame.get_by_role("button", name="Текст для друзей").click()
                share = page.locator("#messages .bubble").filter(has_text="Мыльня-Купальня").last
                expect(share).to_contain_text("6 400 ₽")
                expect(share).not_to_contain_text("инвалидностью")
                frame.get_by_role("button", name="Сохранить", exact=True).click()
                expect(page.get_by_text("Расчёт сохранён.", exact=False)).to_be_visible()
                page.get_by_role("button", name="Открыть расчёт").click()
                frame.get_by_role("button", name="Расчёт", exact=True).click()
                expect(frame.locator(".money")).to_have_text("6 400 ₽")
                expect(discounts.locator(".receipt-discount-value")).to_have_text(["−15%"])
                frame.get_by_role("button", name="Забронировать визит").click()
                expect(page.locator("#payload")).to_contain_text("m1|")
                assert len(page.locator("#payload").inner_text().encode()) <= 64
                expect(page.get_by_text("Напишите имя и номер телефона", exact=False)).to_be_visible()
                page.get_by_role("textbox", name="Сообщение боту").fill("Иван, будем к 18:00, +79991234567")
                page.get_by_role("button", name="Отправить сообщение").click()
                expect(page.get_by_text("Пожелание: будем к 18:00", exact=False)).to_be_visible()
                expect(page.get_by_text("Скидка 15% для гостей с инвалидностью: уточнит администратор.", exact=False)).to_be_visible()
                page.get_by_role("button", name="Да, отправить заявку").click()
                expect(page.get_by_text("Заявка №1 сохранена", exact=False)).to_be_visible()
                page.get_by_role("button", name="Заявки в SQLite").click()
                expect(page.locator("#rows")).to_contain_text("6400 ₽")
                while server.booking.worker.send_one():
                    pass
                assert len(server.booking.crm.rows) == 1
                assert "Скидка 15%" in server.booking.crm.rows[0][14]
                page.locator("#chat").evaluate("chat => { chat.scrollTop = 0; }")
                frame.get_by_role("button", name="Мои заявки").click()
                expect(page.locator(".bubble-heading", has_text="Последние заявки")).to_be_visible()
                page.get_by_role("button", name="Открыть заявку №1").click()
                expect(page.get_by_text("Сохранена в стенде", exact=False).last).to_be_visible()
                browser.close()
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("visit, count", [
    (Visit(quantities=(1, 1, 0, 1, 1, 4, 0, 0, 0, 0, 0, 0), preparation=1), 6),
    (Visit(quantities=tuple(item[2] for item in ITEMS), preparation=3, birthday=1), 14),
])
def test_compact_receipt_lists_all_add_ons(tmp_path, monkeypatch, visit, count):
    booking = Booking(tmp_path / "preview.sqlite3", clock=THURSDAY.timestamp)
    widget_state = {**booking.initial(), "visit": list(map(int, visit.payload().split("|")[1:]))}
    monkeypatch.setattr(booking, "initial", lambda: widget_state)
    with PreviewServer(0, booking) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel=os.getenv("MYLNYA_TEST_BROWSER"))
                page = browser.new_page(viewport={"width": 980, "height": 900})
                page.goto(server.origin)
                page.add_style_tag(content=".phone{width:346px}#widget{max-width:none}")
                frame = page.frame_locator("#widget")
                frame.get_by_role("button", name="Расчёт", exact=True).click()
                expect(page.locator("#widget")).to_have_attribute("data-receipt", "")
                expect(frame.get_by_role("heading", name="Ваш отдых")).to_be_hidden()
                expect(frame.locator(".ticket button")).to_have_count(0)
                items = frame.locator(".receipt-items")
                expect(items.locator("li")).to_have_count(count)
                assert items.evaluate("el => el.scrollHeight > el.clientHeight") == (count > 6)
                assert frame.locator(".ticket").evaluate("el => el.scrollHeight === el.clientHeight")
                assert frame.locator(".receipt-secondary").evaluate("el => el.getBoundingClientRect().bottom <= innerHeight")
                quote = price(visit, THURSDAY.date())
                expect(frame.locator(".receipt-progress")).to_have_attribute("max", str(quote["total"]))
                savings = quote["free"] + quote["birthday"]
                breakdown = frame.locator(".receipt-breakdown")
                if savings:
                    gross = quote["rent"] + sum(quote["extras"])
                    expect(breakdown.locator("dd")).to_have_text([
                        f"{gross:,} ₽".replace(",", " "),
                        f"−{savings:,} ₽".replace(",", " "),
                    ])
                else:
                    expect(breakdown).to_have_count(0)
                browser.close()
        finally:
            server.shutdown()
            thread.join()
