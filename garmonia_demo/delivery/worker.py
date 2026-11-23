import asyncio
import json
import logging

from garmonia_demo.telegram.transport import TelegramError
from garmonia_demo.telegram.widget_adapter import queue


LOGGER = logging.getLogger(__name__)


class Worker:
    def __init__(self, repository, call, clock):
        self.repository = repository
        self.call = call
        self.clock = clock

    def send_one(self):
        now = int(self.clock())
        with self.repository.write() as db:
            db.execute(
                "UPDATE delivery_jobs SET status='delivery_uncertain',updated_at=? "
                "WHERE status='in_flight' AND lease_until<=?", (now, now),
            )
            job = db.execute(
                "SELECT j.* FROM delivery_jobs j LEFT JOIN quotes q ON q.id=j.quote_id "
                "WHERE j.status='ready' AND j.released AND (j.lease_until IS NULL OR j.lease_until<=?) "
                "AND j.method IN ('sendMessage','sendWidget','editMessageWidgetData','sendBookingForm') "
                "AND (j.quote_id IS NULL OR q.expires_at>?) "
                "AND CAST(json_extract(j.payload,'$.chat_id') AS INTEGER)>0 "
                "AND (q.owner_id IS NULL OR CAST(json_extract(j.payload,'$.chat_id') AS INTEGER)=q.owner_id) "
                "ORDER BY j.id LIMIT 1", (now, now),
            ).fetchone()
            if job is None:
                return False
            db.execute("UPDATE delivery_jobs SET status='in_flight',lease_until=? WHERE id=?",
                       (now + 30, job["id"]))

        sent = None
        try:
            sent = self.call(job["method"], json.loads(job["payload"]), timeout=5)
            status = "sent"
        except TelegramError as error:
            LOGGER.warning("%s", error)
            status = "failed" if error.definite else "delivery_uncertain"
        remote_id = sent.get("message_id") if isinstance(sent, dict) else None
        with self.repository.write() as db:
            changed = db.execute(
                "UPDATE delivery_jobs SET status=?,remote_message_id=?,updated_at=? "
                "WHERE id=? AND status='in_flight'",
                (status, remote_id, int(self.clock()), job["id"]),
            ).rowcount
            if changed and remote_id and job["session_token"]:
                db.execute("UPDATE sessions SET message_id=? WHERE token=? AND message_id IS NULL",
                           (remote_id, job["session_token"]))
            if changed and job["method"] == "sendWidget" and status == "failed":
                self.offer_reopen_widget(db, job)
        return True

    async def send_one_async(self):
        return await asyncio.to_thread(self.send_one)

    def offer_reopen_widget(self, db, job):
        chat = json.loads(job["payload"])["chat_id"]
        if not isinstance(chat, int) or chat <= 0:
            return
        notice = queue(db, job["epoch"], job["update_id"], "sendMessage", {
            "chat_id": chat,
            "text": "Калькулятор не открылся. Попробуйте открыть его ещё раз.",
            "reply_markup": {"inline_keyboard": [[{
                "text": "Открыть калькулятор", "callback_data": "start_widget",
            }]]},
        }, None)
        db.execute("UPDATE delivery_jobs SET released=1 WHERE id=?", (notice,))
