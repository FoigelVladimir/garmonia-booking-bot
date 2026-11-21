import asyncio
import signal
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi.testclient import TestClient

from garmonia_demo.core.domain import Allocation, Draft
from garmonia_demo.core.store import Store
from garmonia_demo.core.web import ADMIN_SESSION, create_app
from garmonia_demo.core.worker import send_notices
from garmonia_demo.tests.test_bath_pilot_stage_one import admin_csrf, db_url, form, settings, slot, store, user_form


ORIGIN = "https://form.test"
AUTH = ("admin", "test-secret")


def test_guest_telegram_notifications_and_no_pii(store, caplog):
    row, path = form(store, 88, slot(days=2))
    card = f'/admin/bookings/{row["id"]}'
    bot = AsyncMock()
    with TestClient(create_app(settings(store)), base_url=ORIGIN) as client:
        assert client.post(path, data=user_form(client, path)).status_code == 200
        csrf = admin_csrf(client, AUTH)
        bot.send_message.side_effect = OSError("private transport content")
        response = client.post(card + "/status", auth=AUTH, headers={"accept": "application/json"},
                               data={"csrf": csrf, "status": "confirmed"})
        assert response.status_code == 200
        asyncio.run(send_notices(bot, store, ORIGIN))
        assert store.contacts(row["id"])["status"] == "confirmed"
        assert "Telegram delivery failed" in caplog.text and "private transport content" not in caplog.text
        bot.send_message.side_effect = None
        moved = slot(17, days=2)
        assert client.post(card, auth=AUTH, headers={"accept": "application/json"},
                           data={"start": moved.start.strftime("%Y-%m-%dT%H:%M"), "hours": "2",
                                 "csrf": csrf}).status_code == 200
        assert client.post(card + "/status", auth=AUTH, headers={"accept": "application/json"},
                           data={"csrf": csrf, "status": "cancelled"}).status_code == 200
    asyncio.run(send_notices(bot, store, ORIGIN))
    texts = [call.args[1] for call in bot.send_message.await_args_list]
    assert all(call.args[0] == 88 for call in bot.send_message.await_args_list)
    assert "подтверждена" in texts[0] and "15:00" in texts[0]
    assert any("изменено" in text and "17:00" in text for text in texts)
    assert any("отменена" in text for text in texts)
    assert all(secret not in text for text in texts for secret in ("Тестовый Клиент", "+79991234567"))


def test_reminder_24h_idempotency(store):
    start = datetime.now(UTC) + timedelta(hours=23)
    end = start + timedelta(hours=2)
    draft = Draft("bath", start.date(), "Внутренние данные", 950000, 300000,
                  (Allocation("bath", start, end),), start, end)
    row, path = form(store, 88, draft)
    with TestClient(create_app(settings(store)), base_url=ORIGIN) as client:
        assert client.post(path, data=user_form(client, path)).status_code == 200
    assert store.change_status(row["id"], "confirmed", admin=True)
    bot = AsyncMock()

    async def concurrent_checks():
        await asyncio.gather(*(send_notices(bot, store, ORIGIN) for _ in range(2)))

    asyncio.run(concurrent_checks())
    first = store.contacts(row["id"])["reminder_24h_sent_at"]
    asyncio.run(send_notices(bot, store, ORIGIN))
    reminders = [c.args[1] for c in bot.send_message.await_args_list if "Напоминаем" in c.args[1]]
    assert len(reminders) == 1 and "Внутренние данные" not in reminders[0]
    assert first and store.contacts(row["id"])["reminder_24h_sent_at"] == first


def test_booking_price_edit_and_metrics(store):
    booking = store.manual(slot(), "Тестовый Клиент", "+79991234567")
    card = f'/admin/api/bookings/{booking["id"]}'
    with TestClient(create_app(settings(store)), base_url=ORIGIN) as client:
        assert client.patch(card + "/pricing", json={"total_price": 1234500}).status_code == 401
        assert client.patch(card + "/pricing", auth=AUTH, json={"total_price": 1234500}).status_code == 403
        headers = {"X-CSRF-Token": admin_csrf(client, AUTH)}
        for invalid in (-1, True, 0.5, 100000001):
            assert client.patch(card + "/pricing", auth=AUTH, headers=headers,
                                json={"total_price": invalid}).status_code == 422
        response = client.patch(card + "/pricing", auth=AUTH, headers=headers,
                                json={"total_price": 1234500, "admin_note": "<img src=x>"})
        assert response.status_code == 200 and response.json()["total_amount"] == 1234500
        assert client.get(card, auth=AUTH).json()["admin_note"] == "<img src=x>"
        assert client.get("/admin/api/bookings", auth=AUTH).json()["summary"]["total_amount"] == 1234500
        customer = client.get(f'/admin/api/customers/{booking["customer_id"]}', auth=AUTH).json()
        assert customer["avg_check"] == 1234500
        assert Store(store.dsn, "different-tenant").booking_events(booking["id"]) == []


def test_booking_audit_log_events(store):
    booking, path = form(store, 88, slot())
    card = f'/admin/api/bookings/{booking["id"]}'
    with TestClient(create_app(settings(store)), base_url=ORIGIN) as client:
        assert client.post(path, data=user_form(client, path)).status_code == 200
        csrf = admin_csrf(client, AUTH)
        headers = {"X-CSRF-Token": csrf}
        assert client.patch(card + "/payment", auth=AUTH, headers=headers,
                            json={"payment_status": "deposit"}).status_code == 200
        assert client.patch(card + "/pricing", auth=AUTH, headers=headers,
                            json={"total_price": 1500000, "admin_note": "Скрытая заметка"}).status_code == 200
        assert client.post(card.replace("/api", "") + "/status", auth=AUTH, headers={"accept": "application/json"},
                           data={"status": "confirmed", "csrf": csrf}).status_code == 200
        history = client.get(card, auth=AUTH).json()["events"]
    assert [e["event_type"] for e in history] == ["confirmed", "note_updated", "price_updated", "payment_changed", "created"]
    assert [e["actor"] for e in history] == ["admin"] * 4 + ["guest"]
    assert "15 000 ₽" in history[2]["summary"]
    assert all(secret not in str(history) for secret in ("Тестовый Клиент", "+79991234567", "Скрытая заметка", path))


def test_admin_login_rate_limit_and_logout(store):
    app = create_app(settings(store))
    credentials = {"username": "admin", "password": "test-secret"}
    with TestClient(app, base_url=ORIGIN) as client:
        denied = client.get("/admin")
        assert denied.status_code == 401 and 'action="/admin/login"' in denied.text
        result = client.post("/admin/login", data=credentials, follow_redirects=False)
        assert result.status_code == 303
        cookie = result.headers["set-cookie"].lower()
        assert all(value in cookie for value in ("httponly", "secure", "samesite=lax"))
        token = client.cookies.get(ADMIN_SESSION)
        assert client.get("/admin").status_code == 200
        assert client.post("/admin/logout").status_code == 403
        csrf = client.get("/admin/api/session").json()["csrf"]
        assert client.post("/admin/logout", headers={"X-CSRF-Token": csrf}).json()["path"] == "/admin/login"
        assert client.get("/admin", headers={"Cookie": f"{ADMIN_SESSION}={token}"}).status_code == 401
        for _ in range(4):
            assert client.post("/admin/login", data={**credentials, "password": "bad"}).status_code == 401
        blocked = client.post("/admin/login", data={**credentials, "password": "bad"})
        assert blocked.status_code == 429 and blocked.headers["Retry-After"] == "900"
        assert client.post("/admin/login", data=credentials).status_code == 429

    local = create_app(replace(settings(store), admin_allow_loopback_http=True))
    with TestClient(local, base_url="http://127.0.0.1", client=("127.0.0.1", 5001)) as client:
        result = client.post("/admin/login", data=credentials, follow_redirects=False)
        assert result.status_code == 303 and "secure" not in result.headers["set-cookie"].lower()
        assert client.get("/admin").status_code == 200


def test_healthz_and_stale_hold_cleanup(store, monkeypatch):
    draft = slot()
    row, _ = form(store, 88, draft)
    with store.connect() as db:
        db.execute("UPDATE bookings SET hold_expires_at=now()-interval '1 minute' WHERE id=%s", (row["id"],))
    with TestClient(create_app(settings(store)), base_url="http://form.test") as client:
        first = client.get("/healthz")
        assert first.status_code == 200 and first.json() == {"status": "ok", "db": "ok", "outbox_stuck": 0}
        asyncio.run(send_notices(None, store, ORIGIN))
        assert store.contacts(row["id"])["status"] == "expired"
        with store.connect() as db:
            assert not db.execute("SELECT 1 FROM resource_allocations WHERE booking_id=%s AND is_active",
                                  (row["id"],)).fetchone()
        assert store.booking_events(row["id"])[0]["event_type"] == "expired"
        assert form(store, 99, draft)[0]["status"] == "held"

        def unavailable(self):
            raise OSError("private database connection details")

        monkeypatch.setattr(Store, "health", unavailable)
        response = client.get("/healthz")
        assert response.status_code == 503 and "private" not in response.text


def test_revoke_all_admin_sessions_is_tenant_scoped(store):
    other = Store(store.dsn, "test-" + uuid4().hex)
    with store.connect() as db:
        db.execute("""
            INSERT INTO tenants(id,timezone,legal_name,inn,policy_version,privacy_policy_url,rules_url)
            SELECT %s,timezone,legal_name,inn,policy_version,privacy_policy_url,rules_url
            FROM tenants WHERE id=%s
        """, (other.tenant_id, store.tenant_id))
    try:
        store.create_admin_session("first")
        store.create_admin_session("second")
        other.create_admin_session("first")
        assert store.valid_admin_session("first")
        assert store.valid_admin_session("second")
        assert store.revoke_all_admin_sessions() == 2
        assert not store.valid_admin_session("first")
        assert not store.valid_admin_session("second")
        assert store.revoke_all_admin_sessions() == 0
        assert other.valid_admin_session("first")
    finally:
        with store.connect() as db:
            db.execute("DELETE FROM tenants WHERE id=%s", (other.tenant_id,))


def test_worker_sigterm_finishes_inflight_delivery(monkeypatch):
    from garmonia_demo.core import worker
    from garmonia_demo.core.settings import Settings

    class FakeStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def expire(self):
            pass

        def schedule_notices(self):
            return {}, []

    claims = []
    delivered = []

    def claim(_store):
        claims.append(True)
        return {"admin_chat_id": None}, [{"id": 1}]

    async def deliver(_client, _store, _tenant, row, _hosts):
        signal.raise_signal(signal.SIGTERM)
        await asyncio.sleep(0)
        delivered.append(row["id"])

    previous = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(worker, "Store", FakeStore)
    monkeypatch.setattr(worker, "claim", claim)
    monkeypatch.setattr(worker, "deliver", deliver)
    monkeypatch.setattr(Settings, "from_env", lambda: Settings("", "tenant", ORIGIN, "a" * 32))
    asyncio.run(asyncio.wait_for(worker.main(), timeout=5))
    assert signal.getsignal(signal.SIGTERM) == previous
    assert delivered == [1] and len(claims) == 1
