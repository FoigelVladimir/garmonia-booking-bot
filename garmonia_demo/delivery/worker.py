import asyncio
import logging
import json

from garmonia_demo.application.inquiries import Inquiries, my_requests_markup
from garmonia_demo.storage.sheets_crm import MemoryCRM
from garmonia_demo.telegram.transport import TelegramError
from garmonia_demo.telegram.widget_adapter import queue


LOGGER = logging.getLogger(__name__)


RETRY_DELAYS = (5, 15, 45, 120, 300)


class Worker:
    def __init__(self, repository, call, clock, *, crm=None, sheets_enabled=True,
                 telegram_enabled=True, telegram_admin=True, booking_pilot=None, local_preview=False):
        self.repository = repository
        self.call = call
        self.clock = clock
        self.crm = crm if crm is not None else MemoryCRM()
        self.sheets_enabled = sheets_enabled
        self.telegram_enabled = telegram_enabled
        self.telegram_admin = telegram_admin
        self.booking_pilot = booking_pilot
        self.local_preview = local_preview

    def send_one(self):
        now = int(self.clock())
        with self.repository.write() as db:
            self.recover_expired(db, now)
            job = db.execute(
                "SELECT j.*,c.inquiry_id,c.generation,c.attempts,q.owner_id FROM delivery_jobs j "
                "LEFT JOIN quotes q ON q.id=j.quote_id LEFT JOIN inquiry_cards c ON c.job_id=j.id "
                "WHERE j.status='ready' AND j.released "
                "AND (j.lease_until IS NULL OR j.lease_until<=? OR NOT EXISTS "
                "(SELECT 1 FROM booking_messages m WHERE m.job_id=j.id)) "
                "AND (j.method IN ('appendSheetRow','updateSheetStatus') OR j.quote_id IS NULL OR q.expires_at>?) "
                "AND (c.due_at IS NULL OR c.due_at<=?) "
                "AND (? OR j.method NOT IN ('appendSheetRow','updateSheetStatus')) "
                "AND (? OR j.method IN ('appendSheetRow','updateSheetStatus')) "
                "AND (? OR j.method!='sendMessage' OR (c.inquiry_id IS NULL "
                "AND CAST(json_extract(j.payload,'$.chat_id') AS INTEGER)>0 "
                "AND (q.owner_id IS NULL OR CAST(json_extract(j.payload,'$.chat_id') AS INTEGER)=q.owner_id))) "
                "AND (j.method NOT IN ('appendSheetRow','updateSheetStatus') OR "
                "((j.lease_until IS NULL OR j.lease_until<=?) AND NOT EXISTS ("
                "SELECT 1 FROM inquiry_cards p JOIN delivery_jobs pj ON pj.id=p.job_id "
                "WHERE p.inquiry_id=CASE j.method WHEN 'appendSheetRow' THEN json_extract(j.payload,'$.replaces') "
                "ELSE json_extract(j.payload,'$.inquiry_id') END AND pj.method='appendSheetRow' "
                "AND pj.status IN ('ready','in_flight')))) "
                "ORDER BY j.method IN ('appendSheetRow','updateSheetStatus'), j.id LIMIT 1",
                (now, now, now, self.sheets_enabled, self.telegram_enabled, self.telegram_admin, now),
            ).fetchone()
            if job is None:
                return False
            claimed = db.execute(
                "UPDATE delivery_jobs SET status='in_flight',lease_until=? WHERE id=? AND status='ready'",
                (now + (120 if job["method"] in ("appendSheetRow", "updateSheetStatus") else 30), job["id"]),
            ).rowcount
            if not claimed:
                return False

        if job["method"] in ("appendSheetRow", "updateSheetStatus"):
            self.send_sheet(job)
            return True
        if self.booking_pilot and not self.check_booking_delivery(job, now):
            return True

        retry_after = None
        try:
            sent = self.call(job["method"], json.loads(job["payload"]), timeout=5)
            status = "sent"
        except TelegramError as error:
            LOGGER.warning("%s", error)
            sent = None
            status = "failed" if error.definite else "delivery_uncertain"
            retry_after = error.retry_after
        with self.repository.write() as db:
            retry_at = None
            if job["inquiry_id"]:
                card = db.execute("SELECT generation FROM inquiry_cards WHERE job_id=?", (job["id"],)).fetchone()
                if not card or card["generation"] != job["generation"]:
                    return True
                if retry_after is not None and job["attempts"] < len(RETRY_DELAYS):
                    status = "ready"
                    delay = max(retry_after, RETRY_DELAYS[job["attempts"]])
                    retry_at = int(self.clock()) + delay
            remote_id = sent.get("message_id") if isinstance(sent, dict) else None
            cursor = db.execute(
                "UPDATE delivery_jobs SET status=?,remote_message_id=?,updated_at=? WHERE id=? AND status='in_flight'",
                (status, remote_id, int(self.clock()), job["id"]),
            )
            if cursor.rowcount and retry_at is not None:
                db.execute("UPDATE inquiry_cards SET attempts=attempts+1,due_at=? WHERE job_id=?",
                           (retry_at, job["id"]))
            if cursor.rowcount and remote_id and job["session_token"]:
                db.execute(
                    "UPDATE sessions SET message_id=? WHERE token=? AND message_id IS NULL",
                    (remote_id, job["session_token"]),
                )
            if cursor.rowcount and job["inquiry_id"] and status != "ready":
                self.notify(db, job, status)
            if cursor.rowcount and job["method"] == "sendWidget" and status == "failed":
                self.offer_simple_booking(db, job)
        return True

    async def send_one_async(self):
        now = int(self.clock())
        with self.repository.write() as db:
            self.recover_expired(db, now)
            job = db.execute(
                "SELECT j.*,c.inquiry_id,c.generation,c.attempts,q.owner_id FROM delivery_jobs j "
                "LEFT JOIN quotes q ON q.id=j.quote_id LEFT JOIN inquiry_cards c ON c.job_id=j.id "
                "WHERE j.status='ready' AND j.released "
                "AND (j.lease_until IS NULL OR j.lease_until<=? OR NOT EXISTS "
                "(SELECT 1 FROM booking_messages m WHERE m.job_id=j.id)) "
                "AND (j.method IN ('appendSheetRow','updateSheetStatus') OR j.quote_id IS NULL OR q.expires_at>?) "
                "AND (c.due_at IS NULL OR c.due_at<=?) "
                "AND (? OR j.method NOT IN ('appendSheetRow','updateSheetStatus')) "
                "AND (? OR j.method IN ('appendSheetRow','updateSheetStatus')) "
                "AND (? OR j.method!='sendMessage' OR (c.inquiry_id IS NULL "
                "AND CAST(json_extract(j.payload,'$.chat_id') AS INTEGER)>0 "
                "AND (q.owner_id IS NULL OR CAST(json_extract(j.payload,'$.chat_id') AS INTEGER)=q.owner_id))) "
                "AND (j.method NOT IN ('appendSheetRow','updateSheetStatus') OR "
                "((j.lease_until IS NULL OR j.lease_until<=?) AND NOT EXISTS ("
                "SELECT 1 FROM inquiry_cards p JOIN delivery_jobs pj ON pj.id=p.job_id "
                "WHERE p.inquiry_id=CASE j.method WHEN 'appendSheetRow' THEN json_extract(j.payload,'$.replaces') "
                "ELSE json_extract(j.payload,'$.inquiry_id') END AND pj.method='appendSheetRow' "
                "AND pj.status IN ('ready','in_flight')))) "
                "ORDER BY j.method IN ('appendSheetRow','updateSheetStatus'), j.id LIMIT 1",
                (now, now, now, self.sheets_enabled, self.telegram_enabled, self.telegram_admin, now),
            ).fetchone()
            if job is None:
                return False
            claimed = db.execute(
                "UPDATE delivery_jobs SET status='in_flight',lease_until=? WHERE id=? AND status='ready'",
                (now + (120 if job["method"] in ("appendSheetRow", "updateSheetStatus") else 30), job["id"]),
            ).rowcount
            if not claimed:
                return False

        if job["method"] in ("appendSheetRow", "updateSheetStatus"):
            await asyncio.to_thread(self.send_sheet, job)
            return True
        if self.booking_pilot and not await asyncio.to_thread(self.check_booking_delivery, job, now):
            return True

        retry_after = None
        try:
            sent = await asyncio.to_thread(self.call, job["method"], json.loads(job["payload"]), timeout=5)
            status = "sent"
        except TelegramError as error:
            LOGGER.warning("%s", error)
            sent = None
            status = "failed" if error.definite else "delivery_uncertain"
            retry_after = error.retry_after
        with self.repository.write() as db:
            retry_at = None
            if job["inquiry_id"]:
                card = db.execute("SELECT generation FROM inquiry_cards WHERE job_id=?", (job["id"],)).fetchone()
                if not card or card["generation"] != job["generation"]:
                    return True
                if retry_after is not None and job["attempts"] < len(RETRY_DELAYS):
                    status = "ready"
                    delay = max(retry_after, RETRY_DELAYS[job["attempts"]])
                    retry_at = int(self.clock()) + delay
            remote_id = sent.get("message_id") if isinstance(sent, dict) else None
            cursor = db.execute(
                "UPDATE delivery_jobs SET status=?,remote_message_id=?,updated_at=? WHERE id=? AND status='in_flight'",
                (status, remote_id, int(self.clock()), job["id"]),
            )
            if cursor.rowcount and retry_at is not None:
                db.execute("UPDATE inquiry_cards SET attempts=attempts+1,due_at=? WHERE job_id=?",
                           (retry_at, job["id"]))
            if cursor.rowcount and remote_id and job["session_token"]:
                db.execute(
                    "UPDATE sessions SET message_id=? WHERE token=? AND message_id IS NULL",
                    (remote_id, job["session_token"]),
                )
            if cursor.rowcount and job["inquiry_id"] and status != "ready":
                self.notify(db, job, status)
            if cursor.rowcount and job["method"] == "sendWidget" and status == "failed":
                self.offer_simple_booking(db, job)
        return True

    def check_booking_delivery(self, job, now):
        if job["method"] != "sendMessage" or job["quote_id"] is not None:
            return True
        try:
            allowed = self.booking_pilot.delivery_allowed(job["id"], now)
        except Exception as error:
            LOGGER.warning("Не удалось проверить статус визита (%s)", type(error).__name__)
            allowed = None
        if allowed:
            return True
        with self.repository.write() as db:
            db.execute("UPDATE delivery_jobs SET status=?,lease_until=? WHERE id=? AND status='in_flight'",
                       ("ready" if allowed is None else "failed", now + 60 if allowed is None else None, job["id"]))
        return False

    def offer_simple_booking(self, db, job):
        chat = json.loads(job["payload"])["chat_id"]
        if not isinstance(chat, int) or chat <= 0:
            return
        notice = queue(db, job["epoch"], job["update_id"], "sendMessage", {
            "chat_id": chat,
            "text": "Калькулятор не открылся. Можно оформить заявку в чате.",
            "reply_markup": {"inline_keyboard": [[{
                "text": "Запись без калькулятора", "callback_data": "fallback:start",
            }]]},
        }, None)
        db.execute("UPDATE delivery_jobs SET released=1 WHERE id=?", (notice,))

    def send_sheet(self, job):
        with self.repository.sheet_write():
            self.deliver_sheet_job(job)

    def deliver_sheet_job(self, job):
        payload = json.loads(job["payload"])
        try:
            if job["method"] == "appendSheetRow":
                if self.booking_pilot:
                    index = self.booking_pilot.export(payload, int(self.clock()))
                else:
                    index = self.crm.append(payload["row"], payload.get("replaces"))
            else:
                index = self.crm.set_status(payload["inquiry_id"], payload["status"])
        except Exception as error:
            # Never log customer data, credentials, or Google response bodies.
            LOGGER.warning("Повтор экспорта в Google Таблицы (%s).", type(error).__name__)
            attempt = job["attempts"] or 0
            delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
            with self.repository.write() as db:
                db.execute("UPDATE delivery_jobs SET status='ready',lease_until=? WHERE id=?",
                           (int(self.clock()) + delay, job["id"]))
                if job["inquiry_id"]:
                    db.execute("UPDATE inquiry_cards SET attempts=attempts+1 WHERE job_id=?", (job["id"],))
            return
        with self.repository.write() as db:
            changed = db.execute(
                "UPDATE delivery_jobs SET status='sent',remote_message_id=?,updated_at=? "
                "WHERE id=? AND status='in_flight'",
                (index, int(self.clock()), job["id"]),
            ).rowcount
            if changed and job["method"] == "updateSheetStatus":
                db.execute("UPDATE delivery_jobs SET remote_message_id=? WHERE method='appendSheetRow' "
                           "AND id=(SELECT job_id FROM inquiry_cards WHERE inquiry_id=?)",
                           (index, payload["inquiry_id"]))
            inquiry_id = job["inquiry_id"]
            if changed and inquiry_id:
                delivered = db.execute("UPDATE inquiries SET status='delivered' WHERE id=? AND status='queued'",
                                       (inquiry_id,)).rowcount
                if delivered:
                    phone = payload["row"][4].removeprefix("'")
                    if self.local_preview:
                        text = f"Заявка №{inquiry_id} сохранена в локальной CRM стенда."
                    else:
                        text = (f"✅ Заявка №{inquiry_id} принята! Администратор уже получил ваш расчёт "
                                f"и свяжется с вами по номеру {phone}.")
                    snapshot = json.loads(db.execute("SELECT snapshot FROM inquiries WHERE id=?", (inquiry_id,)).fetchone()[0])
                    if snapshot.get("update_notice"):
                        text += "\n" + snapshot["update_notice"]
                    notice = queue(db, job["epoch"], job["update_id"], "sendMessage",
                                   {"chat_id": job["owner_id"], "text": text,
                                    "reply_markup": my_requests_markup(
                                        Inquiries.active_count(db, job["owner_id"], int(self.clock())),
                                        reentry=True)}, None)
                    db.execute("UPDATE delivery_jobs SET released=1 WHERE id=?", (notice,))

    def recover_expired(self, db, now):
        if self.sheets_enabled:
            db.execute(
                "UPDATE delivery_jobs SET status='ready',lease_until=NULL "
                "WHERE method IN ('appendSheetRow','updateSheetStatus') AND status='in_flight' AND lease_until<=?",
                (now,),
            )
        if not self.telegram_enabled:
            return
        cards = db.execute(
            "SELECT j.epoch,j.update_id,j.quote_id,c.inquiry_id,q.owner_id FROM delivery_jobs j "
            "JOIN inquiry_cards c ON c.job_id=j.id JOIN inquiries i ON i.id=c.inquiry_id "
            "JOIN quotes q ON q.id=j.quote_id WHERE j.method='sendMessage' AND j.status='in_flight' AND j.lease_until<=? "
            "AND q.expires_at>? AND i.status='queued'", (now, now),
        ).fetchall()
        db.execute(
            "UPDATE delivery_jobs SET status='delivery_uncertain' "
            "WHERE method NOT IN ('appendSheetRow','updateSheetStatus') AND status='in_flight' AND lease_until<=?",
            (now,),
        )
        for card in cards if self.telegram_admin else ():
            self.notify(db, card, "delivery_uncertain")

    def notify(self, db, job, status):
        inquiry_id = job["inquiry_id"]
        if status == "sent":
            changed = db.execute(
                "UPDATE inquiries SET status='delivered' WHERE id=? AND status='queued'", (inquiry_id,),
            )
            if not changed.rowcount:
                return
            text = f"Telegram принял карточку запроса №{inquiry_id} для тестового чата."
        else:
            text = f"Запрос №{inquiry_id} сохранён. Доставка карточки пока не подтверждена."
        notice = queue(db, job["epoch"], job["update_id"], "sendMessage",
                       {"chat_id": job["owner_id"], "text": text}, job["quote_id"])
        db.execute("UPDATE delivery_jobs SET released=1 WHERE id=?", (notice,))
