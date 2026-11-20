"""Deliver signed webhooks with tenant-scoped claims and bounded retries."""
import asyncio
import hashlib
import hmac
import logging
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from .domain import compact
from .settings import Settings
from .store import Store
from .telegram import new_bot, safe_send

LOGGER = logging.getLogger(__name__)
DELAYS = (10, 30, 120, 600, 1800)


def webhook_client():
    return httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False)


def headers(row, secret, body):
    signed = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {"Content-Type": "application/json", "X-Event-Id": str(row["id"]),
            "X-Tenant-Id": row["tenant_id"], "X-Signature-256": "sha256=" + signed}


def claim(store):
    lease = uuid4()
    with store.connect() as db:
        tenant = store.tenant(db)
        rows = db.execute("""
            WITH due AS (
                SELECT id FROM webhook_outbox WHERE tenant_id=%s AND status='pending' AND next_retry_at<=now()
                AND (lease_until IS NULL OR lease_until<=now())
                ORDER BY created_at,id LIMIT 10 FOR UPDATE SKIP LOCKED
            )
            UPDATE webhook_outbox w SET lease_id=%s,lease_until=now()+interval '120 seconds'
            FROM due WHERE w.tenant_id=%s AND w.id=due.id RETURNING w.*
        """, (store.tenant_id, lease, store.tenant_id)).fetchall()
    return tenant, rows


def finish(store, row, error, permanent=False):
    attempts = row["attempts"] + 1
    failed = error is not None and (permanent or attempts > len(DELAYS))
    status = "sent" if error is None else "failed" if failed else "pending"
    delay = DELAYS[attempts - 1] if status == "pending" else 0
    with store.connect() as db:
        db.execute("""
            UPDATE webhook_outbox SET status=%s,attempts=%s,last_error=%s,alert_pending=%s,
            next_retry_at=now()+make_interval(secs=>%s),lease_id=NULL,lease_until=NULL
            WHERE tenant_id=%s AND id=%s AND lease_id=%s
        """, (status, attempts, error, failed, delay, store.tenant_id, row["id"], row["lease_id"]))


async def deliver(client, store, tenant, row, allowed_hosts):
    url = tenant["webhook_url"] or ""
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname not in allowed_hosts or parsed.username is not None
            or parsed.fragment or not tenant["webhook_secret"]):
        await asyncio.to_thread(finish, store, row, "destination_not_allowed", True)
        return
    # Sign the exact bytes sent to the receiver.
    body = compact(row["payload_json"]).encode()
    error = None
    permanent = False
    try:
        async with asyncio.timeout(8), client.stream(
            "POST", url, content=body, headers=headers(row, tenant["webhook_secret"], body),
        ) as response:
            status = response.status_code
            if not 200 <= status < 300:
                error = f"http_{status}"
                permanent = status not in (408, 425, 429) and status < 500
    except (httpx.HTTPError, TimeoutError, ValueError):
        error = "transport_error"
    await asyncio.to_thread(finish, store, row, error, permanent)


def failed_alerts(store):
    with store.connect() as db:
        return db.execute("""
            SELECT id,booking_number FROM webhook_outbox
            WHERE tenant_id=%s AND status='failed' AND alert_pending ORDER BY created_at LIMIT 10
        """, (store.tenant_id,)).fetchall()


def clear_alert(store, event_id):
    with store.connect() as db:
        db.execute("UPDATE webhook_outbox SET alert_pending=false WHERE tenant_id=%s AND id=%s",
                   (store.tenant_id, event_id))


async def run(store, client, bot, allowed_hosts):
    while True:
        try:
            await asyncio.to_thread(store.expire)
            tenant, rows = await asyncio.to_thread(claim, store)
            await asyncio.gather(*(deliver(client, store, tenant, row, allowed_hosts) for row in rows))
            if bot and tenant["admin_chat_id"]:
                for row in await asyncio.to_thread(failed_alerts, store):
                    message = (f'Не удалось передать заявку #{row["booking_number"]} во внешнюю CRM. '
                               "Проверьте её в резервной веб-панели.")
                    if await safe_send(bot, tenant["admin_chat_id"], message):
                        await asyncio.to_thread(clear_alert, store, row["id"])
        except Exception:
            LOGGER.error("Booking worker iteration failed")
        await asyncio.sleep(2)


async def main():
    settings = Settings.from_env()
    store = Store(settings.database_url, settings.tenant_id)
    async with webhook_client() as client:
        if settings.bot_token:
            async with new_bot(settings) as bot:
                await run(store, client, bot, settings.webhook_hosts)
        else:
            await run(store, client, None, settings.webhook_hosts)


if __name__ == "__main__":
    asyncio.run(main())
