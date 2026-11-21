"""Deliver signed webhooks with tenant-scoped claims and bounded retries."""
import asyncio
import hashlib
import hmac
import logging
import signal
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from .domain import compact
from .settings import Settings
from .store import Store
from .telegram import booking_actions, new_bot, public_visit, safe_send

LOGGER = logging.getLogger(__name__)
DELAYS = (10, 30, 120, 600, 1800)


def webhook_client(*, verify=True):
    return httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False, verify=verify)


def headers(row, secret, body):
    signed = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {"Content-Type": "application/json", "X-Event-Id": str(row["id"]),
            "X-Tenant-Id": row["tenant_id"], "X-Signature-256": "sha256=" + signed}


def claim(store):
    lease = uuid4()
    with store.connect() as db:
        tenant = store.tenant(db)
        if not tenant["webhook_url"]:
            return tenant, []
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


async def send_notices(bot, store, origin, *, reminders=True, stop=None):
    tenant, jobs = await asyncio.to_thread(store.schedule_notices)
    if not bot or stop and stop.is_set():
        return
    for row in await asyncio.to_thread(store.claim_status_notices):
        if stop and stop.is_set():
            return
        state = row["kind"].rsplit(":", 1)[1]
        number = row["public_number"]
        visit = row["visit"] or row
        if state == "confirmed":
            text = f"Заявка №{number} подтверждена. Ждём вас!\n{public_visit(tenant, visit)}"
        elif state == "rescheduled":
            text = f"Время вашей заявки №{number} изменено.\n{public_visit(tenant, visit)}"
        else:
            text = (f"Заявка №{number} отменена. Если нужно подобрать другое время, "
                    "напишите нам или откройте расчёт заново.")
        if await safe_send(bot, row["telegram_id"], text, suppress_permanent_retries=True):
            await asyncio.to_thread(store.delivered_notice, row["id"], row["kind"])
    if reminders and not (stop and stop.is_set()):
        async def remind(row):
            text = (f"Напоминаем о визите по заявке №{row['public_number']}. Ждём вас в «Гармонии»!\n"
                    f"{public_visit(tenant, row)}")
            await safe_send(bot, row["telegram_id"], text)
        # The claim marks the entire batch. Start every claimed send before allowing shutdown.
        due = await asyncio.to_thread(store.claim_guest_reminders)
        await asyncio.gather(*(remind(row) for row in due))
    for row, kind in jobs:
        if stop and stop.is_set():
            return
        prefix = "Истёк срок рассмотрения" if kind == "escalate" else "Заявка ждёт ответа"
        if await safe_send(bot, tenant["admin_chat_id"], f'{prefix} №{row["public_number"]}.',
                           reply_markup=booking_actions(origin, row), suppress_permanent_retries=True):
            await asyncio.to_thread(store.delivered_notice, row["id"], kind)


async def send_failed_alerts(bot, store, chat_id, *, stop=None):
    for row in await asyncio.to_thread(failed_alerts, store):
        if stop and stop.is_set():
            return
        message = (f'Не удалось передать заявку №{row["booking_number"]} в CRM. '
                   "Откройте её в защищённой веб-панели.")
        if await safe_send(bot, chat_id, message):
            await asyncio.to_thread(clear_alert, store, row["id"])


async def wait_for_stop(stop, seconds):
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass


async def expire_holds(store, stop):
    while not stop.is_set():
        try:
            await asyncio.to_thread(store.expire)
        except Exception:
            LOGGER.error("Booking hold cleanup failed")
        await wait_for_stop(stop, 60)


async def deliver_events(store, client, bot, allowed_hosts, origin, stop):
    next_reminder = 0
    while not stop.is_set():
        try:
            now = monotonic()
            await send_notices(bot, store, origin, reminders=now >= next_reminder, stop=stop)
            if stop.is_set():
                return
            if now >= next_reminder:
                next_reminder = now + 300
            tenant, rows = await asyncio.to_thread(claim, store)
            await asyncio.gather(*(deliver(client, store, tenant, row, allowed_hosts) for row in rows))
            if bot and tenant["admin_chat_id"] and not stop.is_set():
                await send_failed_alerts(bot, store, tenant["admin_chat_id"], stop=stop)
        except Exception:
            LOGGER.error("Booking worker iteration failed")
        await wait_for_stop(stop, 2)


async def run(store, client, bot, allowed_hosts, origin, stop):
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(expire_holds(store, stop))
        tasks.create_task(deliver_events(store, client, bot, allowed_hosts, origin, stop))


async def main():
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    settings = Settings.from_env()
    store = Store(settings.database_url, settings.tenant_id, statement_timeout_ms=5000)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()

    def request_stop(signum, frame):
        loop.call_soon_threadsafe(stop.set)

    handlers = {}
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            handlers[signum] = signal.signal(signum, request_stop)
        async with webhook_client() as client:
            if settings.bot_token:
                async with new_bot(settings) as bot:
                    await run(store, client, bot, settings.webhook_hosts, settings.public_origin, stop)
            else:
                await run(store, client, None, settings.webhook_hosts, settings.public_origin, stop)
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)


if __name__ == "__main__":
    asyncio.run(main())
