import asyncio
import json
import os
import re
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from aiogram.types import WidgetQuery
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from mylnya_demo.b2b.domain import UTC, Occupied, Request, Stale, quote, venue_config
from mylnya_demo.b2b.settings import Settings
from mylnya_demo.b2b.store import Store
from mylnya_demo.b2b.telegram import handle_widget, new_bot, notify_confirmed
from mylnya_demo.b2b.web import create_app
from mylnya_demo.b2b.widget import limited, native_html, public_data
from mylnya_demo.b2b.worker import claim, deliver, headers, webhook_client


@pytest.fixture(scope="session")
def test_dsn():
    dsn = os.environ.get("B2B_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set B2B_TEST_DATABASE_URL to a disposable PostgreSQL database")
    with pytest.MonkeyPatch.context() as environ:
        environ.setenv("B2B_DATABASE_URL", dsn)
        command.upgrade(Config(str(Path(__file__).parents[1] / "alembic.ini")), "head")
    return dsn


@pytest.fixture
def store(test_dsn):
    store = Store(test_dsn, "test-" + uuid4().hex)
    config = venue_config()
    config["resources"][0]["buffer_minutes"] = 30
    with store.connect() as db:
        db.execute("""
            INSERT INTO tenants (id,timezone,legal_name,inn,privacy_policy_url,rules_url,policy_version,
            config_json,webhook_url,webhook_secret,admin_chat_id) VALUES
            (%s,'Asia/Omsk','ООО Баня','0000000000','https://form.test/policy','https://form.test/rules',
            '2026-11',%s,'https://crm.test/incoming','integration-secret',998)
        """, (store.tenant_id, Jsonb(config)))
    yield store
    with store.connect() as db:
        for table in ("webhook_outbox", "bookings", "customers"):
            db.execute(f"DELETE FROM {table} WHERE tenant_id=%s", (store.tenant_id,))
        db.execute("DELETE FROM tenants WHERE id=%s", (store.tenant_id,))


@pytest.fixture
def selection():
    tomorrow = datetime.now(ZoneInfo("Asia/Omsk")).date() + timedelta(days=1)
    return Request(1, tomorrow, resource=0, hour=18, duration=3, guests=6, options=((0, 2),), promo=1)


def records(store, table):
    with store.connect() as db:
        return db.execute(f"SELECT * FROM {table} WHERE tenant_id=%s", (store.tenant_id,)).fetchall()


def web_settings(store):
    return Settings(store.dsn, store.tenant_id, "https://form.test", "test-secret-" * 4,
                    admin_password="local-admin-secret")


def widget_query(data):
    return WidgetQuery.model_validate({
        "id": "123", "from": {"id": 88, "is_bot": False, "first_name": "Private name"},
        "chat_instance": "123", "type": {"type": "data"}, "data": data,
        "chat": {"id": 88, "type": "private"}, "message_id": 1,
    })


def test_widget_sandbox_limits():
    html = native_html()
    assert len(html.encode()) <= 32768
    assert len(zlib.compress(html.encode(), 9)) <= 4096
    for forbidden in ("fetch(", "XMLHttpRequest", "WebSocket", "fonts.googleapis.com", "http://", "https://"):
        assert forbidden not in html
    config = venue_config()
    assert len(public_data(config).encode()) <= 1024
    assert len(limited({"v": 1, "tz": "Europe/Moscow", "d0": "2026-11-20", "h0": 9, "hc": 15,
                        "m": {i: ["0000"] * 14 for i in range(3)}}).encode()) <= 1024


def test_widget_payload_and_stale_rejection(store, selection):
    payload = "b|v1|0|261121|18|10|15|0:10,1:10,2:10,3:10,4:1,5:5,6:3,7:4,8:1|1"
    assert len(payload.encode()) == 64
    assert len(Request.parse(payload).options) == 9
    with pytest.raises(ValueError):
        Request.parse(payload + "0")
    with pytest.raises(Stale):
        store.hold(88, replace(selection, day=selection.day - timedelta(days=2)))
    bot = AsyncMock()
    data = f"b|v2|0|{selection.day:%y%m%d}|18|3|6|-|-"
    asyncio.run(handle_widget(bot, store, "https://form.test", widget_query(data)))
    assert json.loads(bot.answer_widget_query.await_args.kwargs["data"])["stale"]
    assert bot.send_widget.await_args.kwargs["chat_id"] == 88
    assert records(store, "bookings") == []


def test_hold_race_condition(store, selection):
    gate = Barrier(2, timeout=5)

    def contend(actor):
        gate.wait()
        try:
            return store.hold(actor, selection)
        except Occupied:
            return None

    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(contend, (100, 101)))
    assert sum(value is not None for value in outcomes) == 1
    assert len(records(store, "bookings")) == 1

    with pytest.raises(Occupied):
        store.hold(102, replace(selection, resource=2, hour=21, duration=2, options=()))
    with TestClient(create_app(web_settings(store)), base_url="https://form.test") as client:
        response = client.get("/api/v1/slots", params={"tenant_id": store.tenant_id, "date": str(selection.day)})
        assert response.status_code == 200
        assert [row["type"] for row in response.json()["busy"]] == ["hold", "cleaning"]
    _, window = store.widget_data(Request(1, selection.day))
    assert int(window["m"]["0"][0], 16) == 0xF00
    assert window["m"]["0"] == window["m"]["2"]


def test_hold_idempotency_double_click(store, selection):
    gate = Barrier(2, timeout=5)

    def click(_):
        gate.wait()
        return store.hold(88, selection)

    with ThreadPoolExecutor(2) as pool:
        tokens = list(pool.map(click, range(2)))
    assert len(set(tokens)) == 2
    before, = records(store, "bookings")
    latest = store.hold(88, replace(selection, options=()))
    after, = records(store, "bookings")
    assert before["id"] == after["id"] and before["hold_expires_at"] < after["hold_expires_at"]
    assert after["confirm_token_expires_at"] == after["hold_expires_at"]
    assert before["total_amount"] - after["total_amount"] == 800
    with TestClient(create_app(web_settings(store)), base_url="https://form.test") as client:
        assert all(client.get("/confirm/" + old).status_code == 410 for old in tokens)
        assert client.get("/confirm/" + latest).status_code == 200


def valid_form(client, path):
    html = client.get(path)
    assert html.status_code == 200, html.text
    assert html.text.count('type="checkbox"') == 2
    assert " checked" not in html.text
    return {"name": "<b>Клиент Тестовый</b>", "phone": "8 (999) 123-45-67",
            "consent_pdn": "true", "consent_rules": "true",
            "csrf": re.search(r'name="csrf" value="([0-9a-f]+)"', html.text)[1]}


def test_confirm_form_152fz_and_idor(store, selection):
    token = store.hold(88, selection)
    path = "/confirm/" + token
    app = create_app(web_settings(store))
    with TestClient(app, base_url="https://form.test") as client:
        data = valid_form(client, path)
        for flag in ("consent_pdn", "consent_rules"):
            assert client.post(path, data={k: v for k, v in data.items() if k != flag}).status_code == 422
        assert client.post(path, data={**data, "csrf": "a" * 64}).status_code == 403
        assert client.post(path, data={**data, "phone": "+1 (999) 123-4567"}).status_code == 422
        assert client.post(path, data=data).status_code == 200
        assert client.get(path).status_code == client.post(path, data=data).status_code == 410
        booking, = records(store, "bookings")
        customer, = records(store, "customers")
        event, = records(store, "webhook_outbox")
        assert booking["status"] == "pending"
        assert booking["consent_accepted_at"] and booking["rules_accepted_at"]
        assert booking["policy_version"] == "2026-11" and booking["confirm_token_hash"] is None
        assert customer["phone"] == "+79991234567" and customer["name"] == "Клиент Тестовый"
        assert event["event_type"] == "booking.created"
        assert event["payload_json"]["data"]["booking_id"] == str(booking["id"])
        admin = f'/admin/bookings/{booking["id"]}'
        assert client.get(admin).status_code == 401
        assert customer["phone"] in client.get(admin, auth=("admin", "local-admin-secret")).text
        assert client.get("/fonts/manrope-cyrillic.woff2").content.startswith(b"wOF2")
        assert store.change_status(100, booking["id"], "cancelled") is None
        assert store.change_status(998, booking["id"], "cancelled")["status"] == "cancelled"
        assert {event["event_type"] for event in records(store, "webhook_outbox")} == {
            "booking.created", "booking.cancelled",
        }
        assert client.get("/api/v1/slots", params={"tenant_id": "another", "date": str(selection.day)}).status_code == 404

        expired = store.hold(100, selection)
        with store.connect() as db:
            db.execute("""UPDATE bookings SET hold_expires_at=now()-interval '1 second'
                          WHERE tenant_id=%s AND status='held'""", (store.tenant_id,))
        assert client.get("/confirm/" + expired).status_code == client.post("/confirm/" + expired, data=data).status_code == 410
        assert client.get("/confirm/" + "A" * 32).status_code == 410
        assert store.hold(101, selection)
        assert any(row["status"] == "expired" for row in records(store, "bookings"))


def test_telegram_messages_contain_no_pii(store, selection):
    bot = AsyncMock()
    data = f"b|v1|0|{selection.day:%y%m%d}|18|3|6|0:2|1"
    asyncio.run(handle_widget(bot, store, "https://form.test", widget_query(data)))
    path = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url.removeprefix("https://form.test")

    async def notifier(tenant, booking):
        await notify_confirmed(bot, "https://form.test", tenant, booking)

    with TestClient(create_app(web_settings(store), notifier=notifier), base_url="https://form.test") as client:
        assert client.post(path, data=valid_form(client, path)).status_code == 200
    messages = bot.send_message.await_args_list
    assert len(messages) == 3
    assert {args.args[0] for args in messages} == {88, 998}
    for call in messages:
        text = call.args[1]
        assert "Клиент Тестовый" not in text and "+79991234567" not in text
        assert "Private name" not in text and "123-45-67" not in text
    assert any("Предварительная сумма" in call.args[1] for call in messages)


@pytest.mark.parametrize("zone, utc_hour", [("Asia/Yekaterinburg", 6), ("Europe/Moscow", 8)])
def test_server_price_and_timezone(zone, utc_hour):
    tenant = {"timezone": zone, "config_json": venue_config(), "config_version": 1}
    day = date(2026, 11, 23)
    now = datetime(2026, 11, 22, tzinfo=UTC)
    base = Request(1, day, 0, 11, 3, 6)
    daily = quote(tenant, base, now)
    assert daily["start"].hour == utc_hour and daily["total"] == 4500
    five = quote(tenant, replace(base, hour=16, duration=5), now)
    assert five["total"] == 12000 and five["promos"][0]["code"] == "4+1"
    ten = quote(tenant, replace(base, hour=16, duration=10), now)
    assert ten["total"] == 24000 and ten["promos"][0]["code"] == "8+2"


def test_proxy_isolation(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    settings = Settings("postgresql://localhost/test", "test", "https://form.test", "a" * 32,
                        bot_token="123456:test-token", tg_proxy_url="socks5://127.0.0.1:10808")

    async def check():
        async with new_bot(settings) as bot, webhook_client() as client:
            assert bot.session.proxy == settings.tg_proxy_url
            assert not client.trust_env

    asyncio.run(check())


def test_webhook_signature_and_retry(store, selection):
    token = store.hold(88, selection)
    with TestClient(create_app(web_settings(store)), base_url="https://form.test") as client:
        assert client.post("/confirm/" + token, data=valid_form(client, "/confirm/" + token)).status_code == 200
    tenant, [job] = claim(store)
    assert claim(store)[1] == []

    def send(request):
        assert request.headers["X-Event-Id"] == str(job["id"])
        assert request.headers["X-Signature-256"] == headers(job, tenant["webhook_secret"], request.content)["X-Signature-256"]
        assert b"+79991234567" not in request.content
        return httpx.Response(503)

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(send), trust_env=False) as client:
            await deliver(client, store, tenant, job, ("crm.test",))

    asyncio.run(check())
    retry, = records(store, "webhook_outbox")
    assert retry["attempts"] == 1 and retry["status"] == "pending"
    assert retry["next_retry_at"] > datetime.now(UTC)


def test_widget_tap_flow_at_mobile_width(store, selection):
    from playwright.sync_api import sync_playwright

    tenant, window = store.widget_data(Request(1, selection.day))
    # Simulate a reserved first hour to check that the widget filters it before submitting.
    window["m"]["0"][0] = "0001"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.getenv("MYLNYA_TEST_BROWSER"))
        page = browser.new_page(viewport={"width": 320, "height": 660})
        page.goto("about:blank")
        page.evaluate("""([publicData, chatData]) => {
            window.TelegramWidget = {
                publicData, chatData, ready() {}, onEvent(_, handler) { window.changed = handler; },
                request(payload) {
                    window.sent = payload;
                    return Promise.resolve({result: JSON.stringify({message: 'Ссылка на подтверждение в чате.'})});
                },
            };
        }""", [public_data(tenant["config_json"]), limited(window)])
        page.set_content(native_html())
        assert page.get_by_text("11:00", exact=True).is_visible()
        page.get_by_role("button", name="Время начала +").click()
        page.get_by_role("button", name="Опции", exact=True).click()
        page.get_by_role("button", name="Веник Берёза / 400 ₽ +", exact=True).click()
        assert page.get_by_text("Запарить веники", exact=False).is_visible()
        page.get_by_role("button", name="Расчёт", exact=True).click()
        assert page.get_by_text("Предварительная сумма:", exact=False).is_visible()
        page.get_by_role("button", name="Забронировать визит", exact=True).click()
        page.get_by_text("Ссылка на подтверждение в чате.").wait_for()
        request = Request.parse(page.evaluate("sent"))
        assert request.day == selection.day and request.hour == 12 and request.options == ((0, 1),)
        assert page.evaluate("document.body.scrollWidth <= innerWidth && document.body.offsetHeight < 600")
        browser.close()


def test_browser_preview_without_telegram():
    from playwright.sync_api import sync_playwright

    from mylnya_demo.b2b.widget import browser_preview

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.getenv("MYLNYA_TEST_BROWSER"))
        page = browser.new_page(viewport={"width": 320, "height": 660})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_content(native_html())
        assert page.get_by_text("Виджету нужны данные Telegram.", exact=False).is_visible()
        page.set_content(browser_preview(date(2026, 11, 20)))
        assert page.get_by_text("Предпросмотр с тестовыми слотами", exact=True).is_visible()
        page.get_by_role("button", name="Следующие 14 дней").click()
        assert page.get_by_text("04.12", exact=True).is_visible()
        for name in ("Опции", "Акции", "Расчёт"):
            page.get_by_role("button", name=name, exact=True).click()
            assert page.evaluate("document.body.scrollWidth <= innerWidth")
        page.get_by_role("button", name="Забронировать визит").click()
        page.get_by_text("Запрос сформирован. В предпросмотре бронь не создаётся.", exact=True).wait_for()
        assert not errors
        browser.close()
