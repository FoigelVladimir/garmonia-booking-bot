import asyncio
import hashlib
import hmac
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

# The legacy demo can still run its own tests with its original dependencies.
httpx = pytest.importorskip("httpx")
pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
pytest.importorskip("aiogram")
pytest.importorskip("alembic")

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from garmonia_demo.application.inquiries import estimate_date
from garmonia_demo.application.quotes import Quotes
from garmonia_demo.build_widget import WIDGET_ZLIB_BUDGET, render_widget
from garmonia_demo.core.domain import Allocation, Conflict, Draft, cottage_allocation
from garmonia_demo.core.settings import Settings
from garmonia_demo.core.store import Store, documents
from garmonia_demo.core.telegram import new_bot, notify_confirmed
from garmonia_demo.core.web import create_app
from garmonia_demo.core.worker import claim, deliver, webhook_client
from garmonia_demo.domain.pricing import cottage_rate
from garmonia_demo.harmony.import_bookings import import_rows
from garmonia_demo.harmony.pilot import PilotHandlers, PilotInquiries, pilot_summary
from garmonia_demo.harmony.provision import config_from_env
from garmonia_demo.storage.repository import Repository
from garmonia_demo.harmony.legacy_import import BOOKING_LABELS
from garmonia_demo.telegram.widget_adapter import WidgetAdapter


@pytest.fixture(scope="session")
def db_url():
    url = os.environ.get("B2B_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set B2B_TEST_DATABASE_URL to a disposable PostgreSQL database")
    with pytest.MonkeyPatch.context() as ctx:
        ctx.setenv("B2B_DATABASE_URL", url)
        alembic = Config(str(Path(__file__).parents[1] / "core" / "alembic.ini"))
        command.upgrade(alembic, "head")
    return url


@pytest.fixture
def store(db_url):
    store = Store(db_url, "test-" + uuid4().hex)
    with store.connect() as db:
        db.execute("""
            INSERT INTO tenants(id,timezone,legal_name,inn,policy_version,privacy_policy_url,rules_url,
            config_json,webhook_url,webhook_secret,admin_chat_id)
            VALUES (%s,'Europe/Moscow','ООО Тест','0000000000','v1','https://form.test/privacy',
                    'https://form.test/rules',%s,'https://crm.test/hook','test-key',998)
        """, (store.tenant_id, Jsonb(config_from_env({}))))
    yield store
    with store.connect() as db:
        for table in ("booking_notices", "webhook_outbox", "resource_allocations", "bookings", "customers"):
            db.execute(f"DELETE FROM {table} WHERE tenant_id=%s", (store.tenant_id,))
        db.execute("DELETE FROM tenants WHERE id=%s", (store.tenant_id,))


def slot(hour=15, minute=0, days=1, hours=2):
    start = (datetime.now(Quotes().timezone) + timedelta(days=days)).replace(hour=hour, minute=minute,
                                                                            second=0, microsecond=0)
    end = start + timedelta(hours=hours)
    return Draft("bath", start.date(), pilot_summary("bath", start, end, 900000), 900000, 300000,
                 (Allocation("bath", start, end),), start, end)


def data(store, table):
    with store.connect() as db:
        return db.execute(f"SELECT * FROM {table} WHERE tenant_id=%s", (store.tenant_id,)).fetchall()


def settings(store):
    return Settings(store.dsn, store.tenant_id, "https://form.test", "a" * 32, admin_password="test-secret")


def user_form(client, path):
    page = client.get(path)
    assert page.status_code == 200, page.text
    assert page.text.count('type="checkbox"') == 2 and " checked" not in page.text
    return {"name": "Тестовый Клиент", "phone": "8 (999) 123-45-67", "consent_pdn": "true",
            "consent_rules": "true", "csrf": re.search(r'name="csrf" value="([a-f0-9]+)"', page.text)[1]}


def form(store, actor, offered):
    row = store.start(actor, offered)
    token, _ = store.issue_link(actor, row["id"])
    return row, "/confirm/" + token


def test_widget_payload_budgets():
    _, sizes = render_widget()
    assert sizes["html"] <= 32768
    assert sizes["zlib"] <= WIDGET_ZLIB_BUDGET <= 4096
    assert (sizes["chat_data_fixture"], sizes["request_fixture"]) == (1003, 56)


def test_hold_race_condition(store):
    barrier = Barrier(2, timeout=5)

    def compete(actor):
        barrier.wait()
        try:
            return form(store, actor, slot())
        except Conflict:
            return None

    with ThreadPoolExecutor(2) as pool:
        assert sum(bool(item) for item in pool.map(compete, (11, 12))) == 1
    assert len(data(store, "resource_allocations")) == 1


def test_manual_booking_and_buffer_conflict(store):
    store.manual(slot(), None, None)
    with pytest.raises(Conflict):
        form(store, 11, slot(17))
    assert form(store, 12, slot(17, 30))[0]["status"] == "held"


def test_hold_idempotency_and_reschedule(store):
    first, path = form(store, 11, slot())
    second, new_path = form(store, 11, slot())
    assert path != new_path and first["id"] == second["id"] and first["hold_expires_at"] < second["hold_expires_at"]
    third, _ = form(store, 11, slot(16))
    assert third["id"] != first["id"]
    assert [row["status"] for row in data(store, "bookings")].count("expired") == 1
    manual = store.manual(slot(days=2), None, None)
    assert store.move(manual["id"], slot(16, days=2))["start_at"] == slot(16, days=2).start
    blocked = store.manual(slot(19, days=2), None, None)
    with pytest.raises(Conflict):
        store.move(manual["id"], slot(18, days=2))
    assert store.contacts(manual["id"])["start_at"] == slot(16, days=2).start


def test_hold_expiry_and_one_time_token(store):
    row, expired = form(store, 11, slot())
    with store.connect() as db:
        db.execute("UPDATE bookings SET hold_expires_at=now()-interval '1 second' WHERE tenant_id=%s AND id=%s",
                   (store.tenant_id, row["id"]))
    current, path = form(store, 12, slot())
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        payload = user_form(client, path)
        assert client.get(expired).status_code == client.post(expired, data=payload).status_code == 410
        assert client.post(path, data=payload).status_code == 200
        assert client.get(path).status_code == client.post(path, data=payload).status_code == 410
    assert store.contacts(current["id"])["status"] == "pending"


def test_harmony_rules_replacement_and_quota(store):
    actor = 11
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        first, path = form(store, actor, slot())
        assert client.post(path, data=user_form(client, path)).status_code == 200
        store.change_status(first["id"], "confirmed", actor=998, admin=True)
        for day in (2, 3):
            _, other = form(store, actor, slot(days=day))
            assert client.post(other, data=user_form(client, other)).status_code == 200
        with pytest.raises(ValueError, match="три активные"):
            form(store, actor, slot(days=4))
        proposed, path = form(store, actor, slot(16))
        assert store.contacts(first["id"])["status"] == "confirmed"
        assert client.post(path, data=user_form(client, path)).status_code == 200
        assert store.contacts(first["id"])["status"] == "confirmed"
        assert store.change_status(proposed["id"], "confirmed", actor=998, admin=True)["status"] == "confirmed"
        assert store.contacts(first["id"])["status"] == "cancelled"
    assert sum(row["is_active"] for row in data(store, "resource_allocations")) == 3


def test_webhook_outbox_retry_and_admin_reject(store):
    row, path = form(store, 11, slot())
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        assert client.post(path, data=user_form(client, path)).status_code == 200
    tenant, [job] = claim(store)
    seen = []

    def callback(request):
        assert request.headers["X-Event-Id"] == str(job["id"])
        expected = hmac.new(b"test-key", request.content, hashlib.sha256).hexdigest()
        assert request.headers["X-Signature-256"] == "sha256=" + expected
        assert b"+79991234567" not in request.content
        seen.append(request.content)
        return httpx.Response(503 if len(seen) == 1 else 200)

    async def run_once(job):
        async with httpx.AsyncClient(transport=httpx.MockTransport(callback), trust_env=False) as client:
            await deliver(client, store, tenant, job, ("crm.test",))

    asyncio.run(run_once(job))
    pending, = data(store, "webhook_outbox")
    assert pending["status"] == "pending" and pending["attempts"] == 1
    with store.connect() as db:
        db.execute("UPDATE webhook_outbox SET next_retry_at=now()-interval '1 second' WHERE tenant_id=%s",
                   (store.tenant_id,))
    asyncio.run(run_once(claim(store)[1][0]))
    assert seen[0] == seen[1] and data(store, "webhook_outbox")[0]["status"] == "sent"
    assert store.change_status(row["id"], "rejected", actor=998, admin=True)["status"] == "rejected"
    assert form(store, 22, slot())[0]["status"] == "held"


def test_proxy_isolation(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    cfg = Settings("postgresql://localhost/test", "test", "https://form.test", "s" * 32,
                   bot_token="123456:test-token", tg_proxy_url="socks5://127.0.0.1:10808")

    async def run():
        async with new_bot(cfg) as bot, webhook_client() as client:
            assert bot.session.proxy == cfg.tg_proxy_url
            assert not client.trust_env

    asyncio.run(run())


class Harness:
    def __init__(self, store, path):
        self.store = store
        self.time = int(datetime.now(UTC).timestamp())
        self.repo = Repository(path)
        self.quotes = Quotes()
        self.inquiries = PilotInquiries(self.quotes, store)
        self.widget = WidgetAdapter(self.quotes, render_widget()[0], self.inquiries)
        self.handlers = PilotHandlers(self.quotes, self.widget, self.inquiries)
        self.seq = 0

    def event(self, **event):
        self.seq += 1
        with self.repo.write() as db:
            return self.handlers(db, 0, {"update_id": self.seq, **event}, self.time)

    def message(self, actor, text):
        self.event(message={"from": {"id": actor, "username": "never_echo"}, "chat": {"id": actor, "type": "private"},
                            "message_id": self.seq + 1, "text": text})

    def command(self, actor, data):
        return self.event(callback_query={"from": {"id": actor}, "message": {"chat": {"id": actor, "type": "private"}},
                                          "id": "callback", "data": data})

    def start_widget(self, actor):
        self.message(actor, "/start")
        with self.repo.write() as db:
            db.execute("UPDATE sessions SET message_id=51 WHERE chat_id=?", (actor,))
        with self.repo.connect() as db:
            job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendWidget' ORDER BY id DESC").fetchone()
        return json.loads(json.loads(job[0])["chat_data"])

    def widget_submit(self, actor, select=None):
        state = self.start_widget(actor)
        values = state["d"]
        if select:
            select(state, values)
        bits = values[0] | values[10] << 2 | values[11] << 5 | values[12] << 7 | (values[13] - 3) << 8
        tail = "|".join(map(str, ("N10", state["u"], *values[1:10], bits)))
        for op in ("R", "S"):
            payload = f"b5{op}{tail}"
            assert len(payload.encode()) <= 64
            _, result = self.event(widget_query={"chat": {"id": actor, "type": "private"}, "from": {"id": actor},
                                                 "message_id": 51, "id": op, "data": payload, "type": {"type": "data"}})
            assert json.loads(result)["ok"], result

    def deliver_form(self, actor, monkeypatch):
        from garmonia_demo.core import telegram

        with self.repo.connect() as db:
            job = db.execute("SELECT payload FROM delivery_jobs WHERE method='sendBookingForm' AND "
                             "json_extract(payload,'$.chat_id')=?", (actor,)).fetchone()
        assert job is not None
        payload = json.loads(job[0])
        assert set(payload) == {"chat_id", "booking_id"}
        mock_bot = AsyncMock()
        mock_bot.__aenter__.return_value = mock_bot
        mock_bot.return_value = True
        monkeypatch.setattr(telegram, "new_bot", lambda _: mock_bot)
        sender = telegram.transport(settings(self.store), self.store)
        sender("sendBookingForm", payload)
        method = mock_bot.await_args.args[0]
        path = method.reply_markup.inline_keyboard[0][0].url.removeprefix("https://form.test")
        return path, method.text

    def telegram_texts(self):
        with self.repo.connect() as db:
            return [json.loads(row[0])["text"] for row in
                    db.execute("SELECT payload FROM delivery_jobs WHERE method='sendMessage'")]


def test_152fz_form_and_anonymized_telegram(store, tmp_path, monkeypatch):
    harness = Harness(store, tmp_path / "widget.sqlite")
    harness.widget_submit(88)
    path, text = harness.deliver_form(88, monkeypatch)
    notification_bot = AsyncMock()

    async def notifier(tenant, row):
        await notify_confirmed(notification_bot, "https://form.test", tenant, row)

    with TestClient(create_app(settings(store), notifier=notifier), base_url="https://form.test") as client:
        form_data = user_form(client, path)
        for required in ("consent_pdn", "consent_rules"):
            assert client.post(path, data={k: v for k, v in form_data.items() if k != required}).status_code == 422
        assert client.post(path, data=form_data).status_code == 200
        row, = data(store, "bookings")
        assert row["policy_version"] == "v1" and row["consent_accepted_at"] and row["rules_accepted_at"]
        assert row["confirm_token_hash"] is None
        assert "подтверждена" in harness.command(998, f'pg:confirm:{row["id"]}')[1]
        assert client.get(f'/admin/bookings/{row["id"]}').status_code == 401
        assert client.get(
            f'/admin/api/bookings/{row["id"]}', auth=("admin", "test-secret")).json()["name"] == "Тестовый Клиент"
    texts = harness.telegram_texts() + [text] + [call.args[1] for call in notification_bot.send_message.await_args_list]
    assert all(not any(value in sent for value in ("Тестовый Клиент", "+79991234567", "never_echo")) for sent in texts)
    assert {event["event_type"] for event in data(store, "webhook_outbox")} == {"booking.created", "booking.confirmed"}


def test_import_idempotent(store):
    offer = slot()
    rows = [(1042, "confirmed", BOOKING_LABELS[0], offer.start.timestamp(), offer.end.timestamp(),
             900000, "Тестовый Клиент", "+79991234567", 81)]
    assert import_rows(store, rows, Quotes().timezone) == (1, 0)
    assert data(store, "bookings") == []
    for _ in range(2):
        assert import_rows(store, rows, Quotes().timezone, apply=True) == (1, 0)
    row, = data(store, "bookings")
    assert row["public_number"] == 1042 and row["status"] == "confirmed"
    assert len(data(store, "resource_allocations")) == 1
    assert store.manual(slot(days=2), None, None)["public_number"] == 1043


def test_manual_admin_and_scheduled_notifications_are_private(store):
    from garmonia_demo.core.worker import send_failed_alerts, send_notices

    auth = ("admin", "test-secret")
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        dashboard = client.get("/admin", auth=auth)
        assert dashboard.status_code == 200
        csrf = admin_csrf(client, auth)
        manual = slot(days=3)
        request = {"csrf": csrf, "start": manual.start.strftime("%Y-%m-%dT%H:%M"), "hours": "2",
                   "name": "Тестовый Клиент", "phone": "+79991234567"}
        assert client.post("/admin/manual", data=request, follow_redirects=False).status_code == 401
        assert client.post("/admin/manual", data=request, auth=auth, follow_redirects=False).status_code == 303
        with pytest.raises(Conflict):
            store.start(12, manual)
        offered = slot().start
        wait_start = offered.replace(hour=18, minute=0)
        wait_end = wait_start + timedelta(hours=3)
        wait = Draft("bath", wait_start.date(), pilot_summary("bath", wait_start, wait_end, 900000), 900000, 300000,
                     (Allocation("bath", wait_start, wait_end),), wait_start, wait_end)
        row, path = form(store, 88, wait)
        assert client.post(path, data=user_form(client, path)).status_code == 200
    with store.connect() as db:
        db.execute("UPDATE bookings SET pending_at=now()-interval '35 minutes' WHERE tenant_id=%s AND id=%s",
                   (store.tenant_id, row["id"]))
        db.execute("UPDATE webhook_outbox SET status='failed',alert_pending=true WHERE tenant_id=%s AND event_type='booking.created'",
                   (store.tenant_id,))
    bot = AsyncMock()
    origin = "https://form.test"
    asyncio.run(send_notices(bot, store, origin))
    asyncio.run(send_failed_alerts(bot, store, 998))
    texts = [args.args[1] for args in bot.send_message.await_args_list]
    assert any("Заявка ждёт ответа" in text for text in texts)
    assert any("Не удалось передать заявку" in text for text in texts)
    assert all(not any(secret in text for secret in ("Тестовый Клиент", "+79991234567")) for text in texts)


def test_simple_removed(store, tmp_path):
    from garmonia_demo.telegram.entry import register_menu

    calls = []
    register_menu(lambda method, body: calls.append((method, body)))
    assert [command["command"] for command in calls[0][1]["commands"]] == ["start", "my", "rules"]
    harness = Harness(store, tmp_path / "only-widget.sqlite")
    harness.message(11, "/simple")
    harness.command(11, "fallback:start")
    harness.command(11, "simple:token:1:mode0")
    with harness.repo.connect() as db:
        assert db.execute("SELECT count(*) FROM delivery_jobs").fetchone()[0] == 0
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='simple_bookings'").fetchone() is None
    harness.message(11, "/start")
    with harness.repo.connect() as db:
        assert db.execute("SELECT count(*) FROM delivery_jobs WHERE method='sendWidget'").fetchone()[0] == 1


def admin_csrf(client, auth):
    response = client.get("/admin/api/session", auth=auth)
    assert response.status_code == 200
    return response.json()["csrf"]


def cleaning_request(draft, **fields):
    return {"date": draft.day.isoformat(), "start_time": draft.start.strftime("%H:%M"),
            "duration_minutes": 60, "note": "<img src=x onerror=alert(1)>", **fields}


def test_manual_cleaning_crud_and_auth(store):
    auth = ("admin", "test-secret")
    base = "/admin/api/cleanings"
    draft = slot()
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        assert client.post(base, json=cleaning_request(draft)).status_code == 401
        assert client.post(base, auth=auth, json=cleaning_request(draft)).status_code == 403
        headers = {"X-CSRF-Token": admin_csrf(client, auth)}
        created = client.post(base, auth=auth, headers=headers, json=cleaning_request(draft))
        assert created.status_code == 201, created.text
        identifier = created.json()["id"]
        path = base + "/" + identifier
        assert client.patch(path, json={"note": "Уборка"}).status_code == 401
        assert client.delete(path, auth=auth).status_code == 403
        response = client.patch(path, auth=auth, headers=headers,
                                json={"start_time": "16:00", "duration_minutes": 90})
        assert response.status_code == 200, response.text
        interval, = client.get("/admin/api/day", auth=auth, params={"date": draft.day}).json()["intervals"]
        assert interval["type"] == "manual_cleaning" and interval["id"] == identifier
        assert "T16:00" in interval["start_time"] and "T17:30" in interval["end_time"]
        assert interval["note"] == cleaning_request(draft)["note"]
        other = Store(store.dsn, "other-" + uuid4().hex)
        with store.connect() as db:
            db.execute("""
                INSERT INTO tenants(id,timezone,legal_name,inn,policy_version,privacy_policy_url,rules_url,config_json)
                SELECT %s,timezone,legal_name,inn,policy_version,privacy_policy_url,rules_url,config_json
                FROM tenants WHERE id=%s
            """, (other.tenant_id, store.tenant_id))
        try:
            with TestClient(create_app(settings(other)), base_url="https://form.test") as stranger:
                proof = {"X-CSRF-Token": admin_csrf(stranger, auth)}
                assert stranger.patch(path, auth=auth, headers=proof, json={"note": "Чужая"}).status_code == 404
                assert stranger.delete(path, auth=auth, headers=proof).status_code == 404
                assert not stranger.get("/admin/api/day", auth=auth, params={"date": draft.day}).json()["intervals"]
        finally:
            with store.connect() as db:
                db.execute("DELETE FROM tenants WHERE id=%s", (other.tenant_id,))
        assert client.delete(path, auth=auth, headers=headers).status_code == 200
        assert not client.get("/admin/api/day", auth=auth, params={"date": draft.day}).json()["intervals"]


def test_manual_cleaning_blocks_bookings_and_holds(store):
    auth = ("admin", "test-secret")
    base = "/admin/api/cleanings"
    draft = slot()
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        csrf = admin_csrf(client, auth)
        headers = {"X-CSRF-Token": csrf}
        identifier = client.post(base, auth=auth, headers=headers, json=cleaning_request(draft)).json()["id"]
        assert client.post(base, auth=auth, headers=headers, json=cleaning_request(draft)).status_code == 409
        booking = {"csrf": csrf, "start": draft.start.strftime("%Y-%m-%dT%H:%M"), "hours": "2",
                   "name": "Гость", "phone": "+79990000010"}
        assert client.post("/admin/manual", auth=auth, data=booking).status_code == 409
        with pytest.raises(Conflict):
            store.start(42, draft)
        assert client.delete(base + "/" + identifier, auth=auth, headers=headers).status_code == 200
        store.start(42, draft)
        for time in ("16:30", "17:00"):
            # The second interval starts at checkout and intersects the automatic buffer.
            assert client.post(base, auth=auth, headers=headers, json=cleaning_request(draft, start_time=time)).status_code == 409


def test_manual_cleaning_excluded_from_crm_metrics_and_webhooks(store):
    auth = ("admin", "test-secret")
    booking = store.manual(slot(hour=10), "Тестовый клиент", "+79990000011")
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        paths = ["/admin/api/bookings?scope=pending", "/admin/api/bookings?scope=all", "/admin/api/customers",
                 f"/admin/api/customers/{booking['customer_id']}"]
        before = [client.get(path, auth=auth).json() for path in paths]
        outbox = data(store, "webhook_outbox")
        response = client.post("/admin/api/cleanings", auth=auth, json=cleaning_request(slot()),
                               headers={"X-CSRF-Token": admin_csrf(client, auth)})
        assert response.status_code == 201, response.text
        assert [client.get(path, auth=auth).json() for path in paths] == before
        assert data(store, "webhook_outbox") == outbox


def test_booking_payment_status_patch_and_auth(store):
    auth = ("admin", "test-secret")
    draft = slot(days=5)
    booking = store.manual(cottage_stay(store, draft.day, bath=draft), "Гость оплаты", "+79990000123")
    path = f"/admin/api/bookings/{booking['id']}"
    outbox = data(store, "webhook_outbox")
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        payment = path + "/payment"
        assert client.patch(payment, json={"payment_status": "paid"}).status_code == 401
        assert client.patch(payment, auth=auth, json={"payment_status": "paid"}).status_code == 403
        assert client.get(path, auth=auth).json()["payment_status"] == "unpaid"
        headers = {"X-CSRF-Token": admin_csrf(client, auth)}
        for status in ("deposit", "paid"):
            response = client.patch(payment, auth=auth, headers=headers, json={"payment_status": status})
            assert response.status_code == 200 and response.json()["payment_status"] == status
        assert client.patch(payment, auth=auth, headers=headers, json={"payment_status": "bad"}).status_code == 422
        for endpoint, params, key in [
            ("/admin/api/day", {"date": draft.day}, "intervals"),
            ("/admin/api/cottage/calendar", {"month": draft.day.strftime("%Y-%m")}, "items"),
            ("/admin/api/bookings", {}, "items"),
            (f"/admin/api/customers/{booking['customer_id']}", {}, "history"),
        ]:
            assert client.get(endpoint, auth=auth, params=params).json()[key][0]["payment_status"] == "paid"
    other = replace(settings(store), tenant_id=store.tenant_id + "-outside")
    with TestClient(create_app(other), base_url="https://form.test") as client:
        headers = {"X-CSRF-Token": admin_csrf(client, auth)}
        assert client.patch(path + "/payment", auth=auth, headers=headers,
                            json={"payment_status": "unpaid"}).status_code == 404
    assert data(store, "webhook_outbox") == outbox


def test_bookings_filters_sorting_and_summary(store):
    bath = slot(days=3)
    cottage = cottage_stay(store, bath.day + timedelta(days=2))
    joint_bath = slot(days=9)
    joint = cottage_stay(store, joint_bath.day, bath=joint_bath)
    drafts = [replace(bath, total=620000), replace(cottage, total=1550000), replace(joint, total=940000)]
    rows = [store.manual(draft, f"Гость поиска {index}", f"+7999000060{index}")
            for index, draft in enumerate(drafts)]
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        auth = ("admin", "test-secret")

        def get(**params):
            response = client.get("/admin/api/bookings", auth=auth, params=params)
            assert response.status_code == 200, response.text
            return response.json()

        for resource, row in zip(("bathhouse", "cottage", "joint"), rows, strict=True):
            assert [item["id"] for item in get(visit_type=resource)["items"]] == [str(row["id"])]
        assert get(q="#2")["summary"]["count"] == 1
        assert get(q="гость ПОИСКА")["summary"]["count"] == 3
        assert get(q="0602", status="manual")["items"][0]["id"] == str(rows[2]["id"])
        assert get(date_from=cottage.day, date_to=joint.day)["summary"] == {"count": 2, "total_amount": 2490000}
        for sort, expected in [("price_desc", [1, 2, 0]), ("price_asc", [0, 2, 1]), ("created_desc", [2, 1, 0])]:
            result = get(sort=sort)
            assert [row["id"] for row in result["items"]] == [str(rows[i]["id"]) for i in expected]
        page = get(limit=1, offset=1)
        assert len(page["items"]) == 1 and page["has_more"]
        assert page["summary"] == get(offset=80)["summary"] == {"count": 3, "total_amount": 3110000}


def test_customers_sorting(store):
    ids = {}
    for number, name, days, amount in [
        (1, "Частый", 2, 400000), (1, "Частый", 3, 500000),
        (2, "Дорогой", 4, 1200000), (3, "Новый 1", 5, 800000),
    ]:
        draft = replace(slot(days=days), total=amount)
        booking = store.start(700 + number, draft)
        token, _ = store.issue_link(700 + number, booking["id"])
        _, row = store.confirm(token, name, f"+7999000010{number}", documents(store.get_tenant()))
        ids[number] = str(row["customer_id"])
        if number != 3:
            store.change_status(booking["id"], "confirmed", admin=True)
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        for sort, expected in [("last_visit_desc", (2, 1, 3)), ("visits_desc", (1, 2, 3)), ("avg_check_desc", (2, 1, 3))]:
            data = client.get("/admin/api/customers", auth=("admin", "test-secret"), params={"sort": sort}).json()
            assert [row["id"] for row in data["items"]] == [ids[i] for i in expected]
        found = client.get("/admin/api/customers", auth=("admin", "test-secret"), params={"q": "Новый 1"}).json()
        assert [row["id"] for row in found["items"]] == [ids[3]]


def test_admin_crm_auth_and_contacts(store):
    from garmonia_demo.core.worker import send_notices

    booking, path = form(store, 88, slot())
    card = f'/admin/bookings/{booking["id"]}'
    auth = ("admin", "test-secret")
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        assert client.post(path, data=user_form(client, path)).status_code == 200
        for method, route in (("GET", "/admin"), ("GET", card), ("GET", "/admin/bookings/invalid"),
                              ("POST", card), ("POST", "/admin/manual"), ("POST", card + "/status")):
            denied = client.request(method, route)
            assert denied.status_code in (401, 403)
            assert "Тестовый Клиент" not in denied.text
        details = client.get("/admin/api/bookings/" + str(booking["id"]), auth=auth).json()
        assert details["name"] == "Тестовый Клиент" and details["phone"] == "+79991234567"
        assert details["policy_version"] == "v1" and details["rules_accepted_at"]
        assert details["timezone"] == "Europe/Moscow" and details["status"] == "pending"
        selection = client.get("/admin/api/bookings?scope=pending", auth=auth).json()
        assert selection["pending_count"] == 1 and selection["items"][0]["id"] == str(booking["id"])
        csrf = admin_csrf(client, auth)
        action = card + "/status"
        assert client.post(action, auth=auth, data={"status": "confirmed"}).status_code == 403
        assert client.post(action, auth=auth, data={"status": "confirmed", "csrf": csrf},
                           follow_redirects=False).status_code == 303
        assert store.contacts(booking["id"])["status"] == "confirmed"
        assert client.post(action, auth=auth, data={"status": "confirmed", "csrf": csrf}).status_code == 409
        assert client.post(action, auth=auth, data={"status": "cancelled", "csrf": csrf},
                           follow_redirects=False).status_code == 303
    assert form(store, 99, slot())[0]["status"] == "held"
    bot = AsyncMock()
    asyncio.run(send_notices(bot, store, "https://form.test"))
    asyncio.run(send_notices(bot, store, "https://form.test"))
    texts = [call.args[1] for call in bot.send_message.await_args_list]
    assert len(texts) == 2
    assert any("подтверждена" in text for text in texts) and any("отменена" in text for text in texts)
    assert all(not any(value in text for value in ("Тестовый Клиент", "+79991234567")) for text in texts)


def test_admin_ui_auth_protection(store):
    booking = store.manual(slot(), "Гость Тест", "+79991234567")
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        for path in ("/admin/api/day", "/admin/api/bookings", "/admin/api/session",
                     f'/admin/api/bookings/{booking["id"]}', "/admin/assets/admin.js"):
            response = client.get(path)
            assert response.status_code == 401
            assert "Гость Тест" not in response.text and "+79991234567" not in response.text
        auth = ("admin", "test-secret")
        assert client.get(f"/admin/api/bookings/{uuid4()}", auth=auth).status_code == 404
        assert "no-store" in client.get("/admin/api/bookings", auth=auth).headers["Cache-Control"]


def test_admin_day_schedule_endpoint(store):
    offers = [slot(hour, hours=1) for hour in (10, 12, 14, 16)]
    tenant = store.get_tenant()
    for index, offer in enumerate(offers, 1):
        booking = store.start(index, offer)
        if index <= 2:
            token, _ = store.issue_link(index, booking["id"])
            store.confirm(token, f"Гость {index}", f"+7999123456{index}", documents(tenant))
        if index == 1:
            store.change_status(booking["id"], "confirmed", admin=True)
    with store.connect() as db:
        db.execute("UPDATE bookings SET hold_expires_at=now()-interval '1 second' WHERE tenant_id=%s AND telegram_id=4",
                   (store.tenant_id,))
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        response = client.get("/admin/api/day", params={"date": str(offers[0].day)}, auth=("admin", "test-secret"))
        assert response.status_code == 200, response.text
        day = response.json()
        assert day["timezone"] == "Europe/Moscow"
        assert [row["status"] for row in day["intervals"]] == ["confirmed", "pending", "held"]
        assert [row["buffer_end_at"][11:] for row in day["intervals"]] == [
            "11:30:00+03:00", "13:30:00+03:00", "15:30:00+03:00"]
        assert "id" not in day["intervals"][-1] and day["intervals"][-1]["hold_expires_at"]
        assert day["slots"][0]["start"][11:] == "10:00:00+03:00"


def test_admin_manual_booking_and_reschedule_conflicts(store):
    occupied = store.manual(slot(10, hours=2), None, None)
    booking = store.start(82, slot(16, hours=1))
    token, _ = store.issue_link(82, booking["id"])
    store.confirm(token, "Гость Тест", "+79991234567", documents(store.get_tenant()))
    auth = ("admin", "test-secret")
    card = f'/admin/bookings/{booking["id"]}'
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        headers = {"Accept": "application/json"}
        csrf = admin_csrf(client, auth)
        def send(path, hour, minute=0, **fields):
            start = slot(hour, minute).start.strftime("%Y-%m-%dT%H:%M")
            return client.post(path, auth=auth, headers=headers,
                               data={"start": start, "hours": "1.5", "csrf": csrf, **fields})

        assert send("/admin/manual", 12).status_code == 409
        made = send("/admin/manual", 12, 30, guest_count="4", admin_note="Служебная заметка")
        assert made.status_code == 200, made.text
        details = client.get("/admin/api" + made.json()["path"].removeprefix("/admin"), auth=auth).json()
        assert details["guest_count"] == 4 and details["admin_note"] == "Служебная заметка"
        assert send("/admin/manual", 14).status_code == 409
        assert send(card, 10, 30).status_code == 409
        assert store.contacts(booking["id"])["start_at"] == slot(16).start
        with pytest.raises(Conflict):
            store.start(33, slot(16))
        moved = send(card, 18)
        assert moved.status_code == 200, moved.text
        assert store.contacts(booking["id"])["status"] == "pending"
        assert store.contacts(booking["id"])["start_at"] == slot(18).start
        assert store.contacts(occupied["id"])["start_at"] == slot(10).start
        assert send("/admin/manual", 20, name="Демо Гость", phone="bogus").json()["field"] == "phone"
    event = next(e for e in data(store, "webhook_outbox") if e["event_type"] == "booking.rescheduled")
    assert "Служебная заметка" not in str(event["payload_json"])


def test_admin_xss_safety(store):
    hostile = "<img src=x onerror=alert(1)>"
    auth = ("admin", "test-secret")
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        response = client.post("/admin/manual", auth=auth, headers={"Accept": "application/json"},
                               data={"csrf": admin_csrf(client, auth), "hours": "2", "name": hostile,
                                     "phone": "8 (999) 123-45-67", "admin_note": hostile,
                                     "start": slot().start.strftime("%Y-%m-%dT%H:%M")})
        assert response.status_code == 200, response.text
        path = response.json()["path"]
        html = client.get(path, auth=auth)
        assert hostile not in html.text and "script-src 'self'" in html.headers["Content-Security-Policy"]
        record = client.get(path.replace("/admin/", "/admin/api/", 1), auth=auth)
        assert record.json()["name"] == record.json()["admin_note"] == hostile
        assert record.json()["phone"] == "+79991234567"


def test_real_webhook_receiver_e2e(store, tmp_path):
    import ssl
    import subprocess
    from threading import Thread

    from garmonia_demo.tools.webhook_receiver import make_server
    from garmonia_demo.core.domain import compact
    from garmonia_demo.core.worker import headers

    cert, key, conf = (tmp_path / item for item in ("cert.pem", "key.pem", "tls.cnf"))
    conf.write_text("[req]\ndistinguished_name=dn\nx509_extensions=extensions\nprompt=no\n"
                    "[dn]\nCN=127.0.0.1\n[extensions]\nsubjectAltName=IP:127.0.0.1\n"
                    "basicConstraints=critical,CA:TRUE\n")
    subprocess.run(["openssl", "req", "-new", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-config", str(conf), "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True)
    server, inbox = make_server(0, "test-key", cert=cert, key=key)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"https://127.0.0.1:{server.server_port}/webhooks"
    verify = ssl.create_default_context(cafile=str(cert))
    try:
        with store.connect() as db:
            db.execute("UPDATE tenants SET webhook_url=%s WHERE id=%s", (url, store.tenant_id))

        async def flush():
            tenant, jobs = claim(store)
            async with webhook_client(verify=verify) as client:
                for job in jobs:
                    await deliver(client, store, tenant, job, ("127.0.0.1",))
            return jobs

        def replay(job):
            with store.connect() as db:
                db.execute("""
                    UPDATE webhook_outbox SET status='pending',next_retry_at=now()
                    WHERE tenant_id=%s AND id=%s
                """, (store.tenant_id, job["id"]))
            assert len(asyncio.run(flush())) == 1

        def lookup(booking):
            return next(row for row in inbox.bookings() if row["booking_id"] == str(booking["id"]))

        with TestClient(create_app(settings(store)), base_url="https://form.test") as app:
            booking, path = form(store, 88, slot())
            assert app.post(path, data=user_form(app, path)).status_code == 200
            created, = asyncio.run(flush())
            raw = compact(created["payload_json"]).encode()
            assert b"+79991234567" not in raw and "Тестовый Клиент".encode() not in raw
            assert {"name", "phone", "email", "username", "comment"}.isdisjoint(created["payload_json"]["data"])
            assert lookup(booking)["status"] == "pending" and len(inbox.bookings()) == 1
            with httpx.Client(verify=verify, trust_env=False) as http:
                assert http.post(url, content=raw, headers=headers(created, "wrong-key", raw)).status_code == 401
                malicious = {**created["payload_json"],
                             "data": {**created["payload_json"]["data"], "phone": "+79991234567"}}
                body = compact(malicious).encode()
                assert http.post(url, content=body, headers=headers(created, "test-key", body)).status_code == 422
            replay(created)
            assert len(inbox.bookings()) == 1

            auth = ("admin", "test-secret")
            card = f'/admin/bookings/{booking["id"]}'
            csrf = admin_csrf(app, auth)
            assert app.post(card + "/status", auth=auth, data={"status": "confirmed", "csrf": csrf},
                            follow_redirects=False).status_code == 303
            confirmation, = asyncio.run(flush())
            assert lookup(booking)["status"] == "confirmed" and len(inbox.bookings()) == 1
            replay(confirmation)
            replay(created)
            assert lookup(booking)["status"] == "confirmed" and len(inbox.bookings()) == 1
            # A genuinely unseen lower revision must also leave the latest status intact.
            older_id = uuid4()
            older = {**created["payload_json"], "event_id": str(older_id)}
            body = compact(older).encode()
            with httpx.Client(verify=verify, trust_env=False) as http:
                assert http.post(url, content=body, headers=headers({**created, "id": older_id}, "test-key", body)).status_code == 200
            assert lookup(booking)["status"] == "confirmed" and len(inbox.bookings()) == 1

            rejected, path = form(store, 99, slot(18))
            assert app.post(path, data=user_form(app, path)).status_code == 200
            asyncio.run(flush())
            assert lookup(rejected)["status"] == "pending" and len(inbox.bookings()) == 2
            harness = Harness(store, tmp_path / "rejection.sqlite")
            assert "отклонена" in harness.command(998, f'pg:reject:{rejected["id"]}')[1]
            rejection, = asyncio.run(flush())
            replay(rejection)
            assert lookup(rejected)["status"] == "rejected" and len(inbox.bookings()) == 2
            assert form(store, 101, slot(18))[0]["status"] == "held"
        assert all(row["status"] == "sent" for row in data(store, "webhook_outbox"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_admin_schedule_week_summary(store):
    auth = ("admin", "test-secret")
    zone = Quotes().timezone
    day = (datetime.now(zone) + timedelta(days=3)).date()
    earlier = datetime.fromisoformat(f"{day}T22:30:00+03:00") - timedelta(days=1)
    later = datetime.fromisoformat(f"{day}T00:30:00+03:00")

    def offer(start):
        end = start + timedelta(minutes=30)
        return Draft("bath", start.date(), "Баня", 900000, 300000,
                     (Allocation("bath", start, end),), start, end)

    def pending(actor, start):
        booking = store.start(actor, offer(start))
        token, _ = store.issue_link(actor, booking["id"])
        store.confirm(token, f"Демо гость {actor}", f"+79990000{actor:03d}", documents(store.get_tenant()))
        return booking["id"]

    store.change_status(pending(41, earlier), "confirmed", admin=True)
    pending(42, later)
    store.manual(offer(later + timedelta(hours=2)), None, None)
    cancelled = pending(43, later + timedelta(hours=4))
    store.change_status(cancelled, "cancelled", admin=True)
    expired = store.start(44, offer(later + timedelta(hours=6)))
    store.start(45, offer(later + timedelta(hours=8)))
    foreign = Store(store.dsn, store.tenant_id + "-other")
    try:
        with store.connect() as db:
            db.execute("UPDATE bookings SET hold_expires_at=now()-interval '1 second' WHERE tenant_id=%s AND id=%s",
                       (store.tenant_id, expired["id"]))
            db.execute("""
                INSERT INTO tenants(id,timezone,legal_name,inn,policy_version,privacy_policy_url,rules_url,config_json)
                SELECT %s,timezone,legal_name,inn,policy_version,privacy_policy_url,rules_url,config_json
                FROM tenants WHERE id=%s
            """, (foreign.tenant_id, store.tenant_id))
        foreign.manual(offer(later), None, None)
        summary = "/admin/api/schedule/summary"
        params = {"from": earlier.date().isoformat(), "days": 7}
        with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
            assert client.get(summary, params=params).status_code == 401
            response = client.get(summary, auth=auth, params=params)
            assert response.status_code == 200
            rows = response.json()["days"]
            assert len(rows) == 7
            assert rows[:2] == [{"day": earlier.date().isoformat(), "pending": 0, "confirmed": 1},
                                {"day": day.isoformat(), "pending": 1, "confirmed": 1}]
            assert all(row["pending"] == row["confirmed"] == 0 for row in rows[2:])
            assert client.get(summary, auth=auth, params={"days": 32}).status_code == 422
            assert "Демо гость" not in response.text
    finally:
        with store.connect() as db:
            for table in ("resource_allocations", "bookings"):
                db.execute(f"DELETE FROM {table} WHERE tenant_id=%s", (foreign.tenant_id,))
            db.execute("DELETE FROM tenants WHERE id=%s", (foreign.tenant_id,))


def cottage_stay(store, arrival, nights=2, *, bath=None):
    cottage = cottage_allocation(store.get_tenant(), arrival, nights)
    allocations = (cottage,) if bath is None else (*bath.allocations, cottage)
    start = min(item.start for item in allocations)
    end = max(item.end for item in allocations)
    kind = "cottage" if bath is None else "both"
    return Draft(kind, start.date(), pilot_summary(kind, start, end, 6000000), 6000000, None,
                 allocations, start, end)


def test_cottage_multinight_overlap_and_same_day_turnaround(store):
    today = datetime.now(Quotes().timezone).date()
    arrival = date(today.year, 11, 20)
    if arrival <= today:
        arrival = date(today.year + 1, 11, 20)
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        auth = ("admin", "test-secret")
        csrf = admin_csrf(client, auth)

        def reserve(offset):
            return client.post("/admin/manual", auth=auth, headers={"Accept": "application/json"},
                               data={"csrf": csrf, "visit_type": "cottage", "nights": "2",
                                     "check_in_date": str(arrival + timedelta(days=offset))})

        assert reserve(0).status_code == 200
        overlap = reserve(1)
        assert overlap.status_code == 409 and overlap.json()["resources"] == ["cottage"]
        assert reserve(2).status_code == 200
    rows = sorted(data(store, "resource_allocations"), key=lambda row: row["start_at"])
    zone = Quotes().timezone
    assert len(rows) == 2
    assert rows[0]["end_at"] == rows[0]["buffer_end_at"]
    assert rows[0]["end_at"].astimezone(zone).strftime("%d.%m %H:%M") == "22.11 12:00"
    assert rows[1]["start_at"].astimezone(zone).strftime("%d.%m %H:%M") == "22.11 16:00"


@pytest.mark.parametrize("blocked", [("cottage",), ("bathhouse",), ("bathhouse", "cottage")])
def test_joint_visit_atomicity(store, blocked):
    bath = slot()
    cottage = cottage_stay(store, bath.day)
    joint = cottage_stay(store, bath.day, bath=bath)
    if "cottage" in blocked:
        store.manual(cottage, None, None)
    if "bathhouse" in blocked:
        store.manual(bath, None, None)
    before = {row["id"] for row in data(store, "bookings")}
    active = {row["id"] for row in data(store, "resource_allocations")}
    with pytest.raises(Conflict) as refused:
        store.start(172, joint)
    assert refused.value.resources == blocked
    auth = ("admin", "test-secret")
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        response = client.post("/admin/manual", auth=auth, data={
            "csrf": admin_csrf(client, auth), "visit_type": "joint", "nights": "2",
            "check_in_date": str(bath.day), "start": bath.start.strftime("%Y-%m-%dT%H:%M"), "hours": "2",
            "name": "Демо Проверка", "phone": "+79990000020", "guest_count": "5", "admin_note": "Не сохранять",
        })
        assert response.status_code == 409 and tuple(response.json()["resources"]) == blocked
    assert {row["id"] for row in data(store, "bookings")} == before
    assert {row["id"] for row in data(store, "resource_allocations")} == active


@pytest.mark.parametrize("close_status", ["cancelled", "rejected", "expired"])
def test_joint_visit_cancel_and_reschedule(store, close_status):
    bath = slot()
    joint = cottage_stay(store, bath.day, bath=bath)
    row = store.start(173, joint)
    booking_id = row["id"]

    def active_slots():
        return {a["resource_id"]: a for a in data(store, "resource_allocations")
                if a["booking_id"] == booking_id and a["is_active"]}

    assert set(active_slots()) == {"bath", "cottage"}
    if close_status != "expired":
        token, _ = store.issue_link(173, booking_id)
        store.confirm(token, "Гость Тест", "+79990000012", documents(store.get_tenant()))
    if close_status == "cancelled":
        store.change_status(booking_id, "confirmed", admin=True)
        before = active_slots()
        later = slot(days=5)
        moved = cottage_stay(store, later.day, bath=later)
        blocking = cottage_stay(store, later.day)
        blocker = store.manual(blocking, None, None)
        with pytest.raises(Conflict) as refused:
            store.move(booking_id, moved)
        assert refused.value.resources == ("cottage",) and active_slots() == before
        store.change_status(blocker["id"], "cancelled", admin=True)
        bath_blocker = store.manual(later, None, None)
        with pytest.raises(Conflict) as refused:
            store.move(booking_id, moved)
        assert refused.value.resources == ("bathhouse",) and active_slots() == before
        store.change_status(bath_blocker["id"], "cancelled", admin=True)
        store.move(booking_id, moved)
        after = active_slots()
        assert all(after[alloc.resource]["start_at"] == alloc.start for alloc in moved.allocations)
        joint = moved
    if close_status == "expired":
        with store.connect() as db:
            db.execute("UPDATE bookings SET hold_expires_at=now() WHERE tenant_id=%s AND id=%s",
                       (store.tenant_id, booking_id))
        store.expire()
    else:
        store.change_status(booking_id, close_status, admin=True)
    assert not active_slots()
    assert store.contacts(booking_id)["status"] == close_status
    assert store.start(174, joint)["status"] == "held"


@pytest.mark.parametrize(("mode", "kind", "resources"), [
    (1, "cottage", {"cottage"}), (2, "joint", {"bath", "cottage"}),
])
def test_widget_online_hold_cottage_and_joint(store, tmp_path, monkeypatch, mode, kind, resources):
    harness = Harness(store, tmp_path / "widget.sqlite")

    def select(state, values):
        day = state["day"] + 2
        values[:] = [mode, day, 28, 5, 0, 0, 0, day, 2, 2, 0, 0, 0, 3]

    harness.widget_submit(88, select)
    booking, = data(store, "bookings")
    assert booking["status"] == "held"
    assert {a["resource_id"] for a in data(store, "resource_allocations") if a["is_active"]} == resources
    quotes = Quotes()
    rent = cottage_rate(quotes.catalog["cottage"], booking["visit_day"], 2, 2)
    expected_total = rent
    if mode == 2:
        bath = next(a for a in booking["resources"] if a["resource"] == "bath")
        assert bath["start"][11:16] == "14:00"
        lines = estimate_date(quotes, booking["visit_day"], 28, [0, 5, 0, 0, 0], harness.time, hours=3)["price"]["lines"]
        expected_total += sum(lines) - lines[0] * 15 // 100
    assert booking["total_amount"] == expected_total
    path, guest_message = harness.deliver_form(88, monkeypatch)
    assert "Время временно зарезервировано" in guest_message
    notifier = AsyncMock()
    with TestClient(create_app(settings(store), notifier=notifier), base_url="https://form.test") as client:
        fields = user_form(client, path)
        assert client.post(path, data=fields).status_code == 200
    assert store.contacts(booking["id"])["status"] == "pending"
    event, = data(store, "webhook_outbox")
    payload = event["payload_json"]
    assert payload["data"]["visit_type"] == kind
    assert set(payload["data"]["resource_ids"]) == ({"bathhouse", "cottage"} if mode == 2 else {"cottage"})
    assert {a["resource"] for a in payload["data"]["allocations"]} == resources
    assert "Тестовый Клиент" not in str(payload) and "+79991234567" not in str(payload)
    notification_bot = AsyncMock()
    asyncio.run(notify_confirmed(notification_bot, "https://form.test", *notifier.await_args.args))
    for call in notification_bot.send_message.await_args_list:
        assert "Тестовый Клиент" not in call.args[1] and "+79991234567" not in call.args[1]


def test_admin_cottage_calendar_api(store):
    bath = slot()
    joint = cottage_stay(store, bath.day, bath=bath)
    book = store.manual(joint, "Демо Гость", "+79990000011", guest_count=5)
    held = store.start(200, cottage_stay(store, bath.day + timedelta(days=2)))
    expired = store.start(201, cottage_stay(store, bath.day + timedelta(days=4)))
    other = Store(store.dsn, "other-" + uuid4().hex)
    with store.connect() as db:
        db.execute("""
            INSERT INTO tenants(id,timezone,legal_name,inn,policy_version,privacy_policy_url,rules_url)
            SELECT %s,timezone,legal_name,inn,policy_version,privacy_policy_url,rules_url FROM tenants WHERE id=%s
        """, (other.tenant_id, store.tenant_id))
        db.execute("UPDATE bookings SET hold_expires_at=now() WHERE tenant_id=%s AND id=%s",
                   (store.tenant_id, expired["id"]))
    try:
        foreign = other.manual(joint, "Чужой Гость", "+79990000022")
        with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
            path = "/admin/api/cottage/calendar"
            auth = ("admin", "test-secret")
            assert client.get(path).status_code in (401, 403)
            assert client.get(path, params={"month": "2026-13"}, auth=auth).status_code == 422
            res = client.get(path, params={"month": bath.day.strftime("%Y-%m"), "tenant_id": other.tenant_id}, auth=auth)
            assert res.status_code == 200, res.text
            records = {item["booking_id"]: item for item in res.json()["items"]}
            item = records[str(book["id"])]
            assert item["visit_type"] == "joint" and item["guest_name"] == "Демо Гость"
            assert item["nights"] == 2 and item["guests_count"] == 5 and item["total_price"] == 6000000
            assert item["check_out_date"] == str(bath.day + timedelta(days=2))
            assert str(expired["id"]) not in records and str(foreign["id"]) not in records
            assert "Чужой Гость" not in res.text
            hold_month = (bath.day + timedelta(days=2)).strftime("%Y-%m")
            hold_data = client.get(path, params={"month": hold_month}, auth=auth).json()["items"]
            assert any(item["booking_id"] == str(held["id"]) and item["hold_expires_at"] for item in hold_data)
            get_card = lambda row: client.get(f'/admin/api/bookings/{row["id"]}', auth=auth)
            assert get_card(held).status_code == 200 and get_card(expired).status_code == 404
            assert get_card(foreign).status_code == 404
    finally:
        with other.connect() as db:
            for table in ("resource_allocations", "bookings", "customers", "tenants"):
                column = "id" if table == "tenants" else "tenant_id"
                db.execute(f"DELETE FROM {table} WHERE {column}=%s", (other.tenant_id,))


CUSTOMERS_API = "/admin/api/customers"
CUSTOMER_AUTH = ("admin", "test-secret")


def seed_customer(store, phone="+79991234567", name="Тестовый Клиент", *, day=1, amount=900000):
    booking = store.manual(replace(slot(days=day), total=amount), name, phone)
    return str(booking["customer_id"])


def patch_profile(client, customer, **fields):
    return client.patch(f"{CUSTOMERS_API}/{customer}", auth=CUSTOMER_AUTH, json=fields,
                        headers={"X-CSRF-Token": admin_csrf(client, CUSTOMER_AUTH)})


def test_customers_api_auth_and_tenant_isolation(store):
    customer = seed_customer(store)
    other = Store(store.dsn, "other-" + uuid4().hex)
    with store.connect() as db:
        db.execute("""
            INSERT INTO tenants(id,timezone,legal_name,inn,policy_version,privacy_policy_url,rules_url)
            SELECT %s,timezone,legal_name,inn,policy_version,privacy_policy_url,rules_url FROM tenants WHERE id=%s
        """, (other.tenant_id, store.tenant_id))
    try:
        disjoint = seed_customer(other, "+79990001834", "Другой Тенант")
        # The same normalized phone is a separate profile in the second tenant.
        assert seed_customer(other, day=2) != customer
        with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
            endpoints = [("GET", CUSTOMERS_API), ("GET", CUSTOMERS_API + "/lookup?phone=79991234567"),
                         ("GET", f"{CUSTOMERS_API}/{customer}"), ("PATCH", f"{CUSTOMERS_API}/{customer}")]
            for method, path in endpoints:
                assert client.request(method, path).status_code in (401, 403)
            assert client.patch(f"{CUSTOMERS_API}/{customer}", auth=CUSTOMER_AUTH,
                                json={"name": "Новое Имя"}).status_code == 403
            assert client.get(f"{CUSTOMERS_API}/{disjoint}", auth=CUSTOMER_AUTH).status_code == 404
            assert patch_profile(client, disjoint, status="vip").status_code == 404
            records = client.get(CUSTOMERS_API, auth=CUSTOMER_AUTH, params={"q": "Другой"}).json()
            assert not records["items"]
            assert client.get(CUSTOMERS_API + "/lookup", auth=CUSTOMER_AUTH,
                              params={"phone": "+79990001834"}).json() is None
    finally:
        with other.connect() as db:
            for table in ("resource_allocations", "bookings", "customers", "tenants"):
                column = "id" if table == "tenants" else "tenant_id"
                db.execute(f"DELETE FROM {table} WHERE {column}=%s", (other.tenant_id,))


def test_customers_search_by_phone_tail_and_filters(store):
    vip = seed_customer(store, "+79990012345", "Мила Тест")
    excluded = seed_customer(store, "+79990018765", "Фёдор Тест", day=2)
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        assert patch_profile(client, vip, status="vip", admin_note="Любит пихтовый чан").status_code == 200
        assert patch_profile(client, excluded, status="blacklisted").status_code == 200

        def ids(**params):
            res = client.get(CUSTOMERS_API, auth=CUSTOMER_AUTH, params=params)
            assert res.status_code == 200, res.text
            return [customer["id"] for customer in res.json()["items"]]

        assert ids(q="2345") == ids(q="8 (999) 001-23-45") == ids(q="миЛА") == ids(q="пихтовый") == [vip]
        assert ids(status="vip") == [vip] and ids(status="blacklisted") == [excluded]
        assert not ids(status="regular") and not ids(q="_")
        assert ids(limit=1, offset=1) == [vip]
        lookup = client.get(CUSTOMERS_API + "/lookup", auth=CUSTOMER_AUTH, params={"phone": "8 (999) 001-23-45"})
        assert lookup.json()["id"] == vip and lookup.json()["admin_note"] == "Любит пихтовый чан"


def test_customer_metrics_confirmed_only(store):
    customer = seed_customer(store)
    docs = documents(store.get_tenant())
    for offset, status in enumerate(("confirmed", "pending", "cancelled", "rejected", "held"), 2):
        row = store.start(180 + offset, replace(slot(days=offset), total=2700000))
        if status == "held":
            # Make exclusion observable even with a linked held record.
            with store.connect() as db:
                db.execute("UPDATE bookings SET customer_id=%s WHERE tenant_id=%s AND id=%s",
                           (customer, store.tenant_id, row["id"]))
            continue
        token, _ = store.issue_link(180 + offset, row["id"])
        store.confirm(token, "Тестовый Клиент", "+79991234567", docs)
        if status != "pending":
            store.change_status(row["id"], status, admin=True)
    no_visits = store.start(190, slot(days=8))
    token, _ = store.issue_link(190, no_visits["id"])
    _, record = store.confirm(token, "Новый гость", "+79990002468", docs)
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        card = client.get(f"{CUSTOMERS_API}/{customer}", auth=CUSTOMER_AUTH).json()
        assert (card["visits_count"], card["avg_check"]) == (2, 1800000)
        assert datetime.fromisoformat(card["last_visit_at"]) == slot(days=2).start
        assert [item["status"] for item in card["history"]] == ["rejected", "cancelled", "pending", "confirmed", "manual"]
        first = client.get(f'{CUSTOMERS_API}/{record["customer_id"]}', auth=CUSTOMER_AUTH).json()
        assert first["visits_count"] == 0 and first["avg_check"] is None and first["last_visit_at"] is None


def test_customer_admin_name_lock(store):
    customer = seed_customer(store)
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        unchanged = patch_profile(client, customer, status="vip").json()
        assert not unchanged["name_locked_by_admin"]
        saved = patch_profile(client, customer, name="Имя из карточки").json()
        assert saved["name_locked_by_admin"]
        row, path = form(store, 207, slot(days=2))
        fields = user_form(client, path)
        assert client.post(path, data={**fields, "name": "Имя из формы"}).status_code == 200
        card = client.get(f"{CUSTOMERS_API}/{customer}", auth=CUSTOMER_AUTH).json()
        assert card["name"] == "Имя из карточки"
        assert str(store.contacts(row["id"])["customer_id"]) == customer


def test_soft_blacklist_flow_and_152fz(store):
    customer = seed_customer(store)
    private_note = "Внутренняя тестовая пометка"
    bot = AsyncMock()

    async def notifier(tenant, booking):
        await notify_confirmed(bot, "https://form.test", tenant, booking)

    row, path = form(store, 210, slot(days=2))
    with TestClient(create_app(settings(store), notifier=notifier), base_url="https://form.test") as client:
        assert patch_profile(client, customer, status="blacklisted", admin_note=private_note).status_code == 200
        fields = user_form(client, path)
        assert client.post(path, data={**fields, "consent_pdn": ""}).status_code == 422
        assert client.post(path, data=fields).status_code == 200
        record = client.get(f'/admin/api/bookings/{row["id"]}', auth=CUSTOMER_AUTH).json()
        assert record["status"] == "pending" and record["consent_accepted_at"] and record["rules_accepted_at"]
        assert record["customer_meta"] == {"id": customer, "status": "blacklisted", "visits_count": 1,
                                           "admin_note_preview": private_note}
        for scope in ("pending", "all"):
            items = client.get("/admin/api/bookings", auth=CUSTOMER_AUTH, params={"scope": scope}).json()["items"]
            assert next(b for b in items if b["id"] == str(row["id"]))["customer_meta"] == record["customer_meta"]
    guest, admin = [call.args for call in bot.send_message.await_args_list]
    assert guest[0] == 210 and "⚠️ Есть пометка в CRM" not in guest[1]
    assert admin[0] == 998 and "⚠️ Есть пометка в CRM" not in admin[1]
    secrets = ("Тестовый Клиент", "+79991234567", private_note, "blacklisted", customer)
    bodies = [guest[1], admin[1], *(str(event["payload_json"]) for event in data(store, "webhook_outbox"))]
    assert all(secret not in body for secret in secrets for body in bodies)


def test_customer_xss_safety(store):
    customer = seed_customer(store)
    hostile = "<script>alert(1)</script>"
    with TestClient(create_app(settings(store)), base_url="https://form.test") as client:
        response = patch_profile(client, customer, name=hostile, admin_note=hostile)
        assert response.status_code == 200, response.text
        card = client.get(f"{CUSTOMERS_API}/{customer}", auth=CUSTOMER_AUTH).json()
        assert card["name"] == card["admin_note"] == hostile
        html = client.get("/admin?tab=customers&customer=" + customer, auth=CUSTOMER_AUTH)
        assert hostile not in html.text and "script-src 'self'" in html.headers["Content-Security-Policy"]
        js = client.get("/admin/assets/admin.js", auth=CUSTOMER_AUTH).text
        assert "innerHTML" not in js and "textContent" in js
