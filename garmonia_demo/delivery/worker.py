import json

from garmonia_demo.telegram.transport import TelegramError
from garmonia_demo.telegram.widget_adapter import queue


RETRY_DELAYS = (5, 15, 45, 120, 300)


class Worker:
    def __init__(self, repository, call, clock):
        self.repository = repository
        self.call = call
        self.clock = clock

    def send_one(self):
        now = int(self.clock())
        with self.repository.write() as db:
            self.recover_expired(db, now)
            job = db.execute(
                "SELECT j.*,c.inquiry_id,c.generation,c.attempts,q.owner_id FROM delivery_jobs j "
                "LEFT JOIN quotes q ON q.id=j.quote_id LEFT JOIN inquiry_cards c ON c.job_id=j.id "
                "WHERE j.status='ready' AND j.released AND (j.quote_id IS NULL OR q.expires_at>?) "
                "AND (c.due_at IS NULL OR c.due_at<=?) ORDER BY j.id LIMIT 1", (now, now),
            ).fetchone()
            if job is None:
                return False
            db.execute(
                "UPDATE delivery_jobs SET status='in_flight',lease_until=? WHERE id=?",
                (now + 30, job["id"]),
            )

        retry_after = None
        try:
            sent = self.call(job["method"], json.loads(job["payload"]), timeout=5)
            status = "sent"
        except TelegramError as error:
            print(error, flush=True)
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
                "UPDATE delivery_jobs SET status=?,remote_message_id=? WHERE id=? AND status='in_flight'",
                (status, remote_id, job["id"]),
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
                fallback = queue(db, job["epoch"], job["update_id"], "sendMessage", {
                    "chat_id": job["owner_id"], "text": "Продолжите расчёт обычными кнопками.",
                    "reply_markup": {"inline_keyboard": [[{"text": "Запись без виджета", "callback_data": "buttons"}]]},
                }, job["quote_id"])
                db.execute("UPDATE delivery_jobs SET released=1 WHERE id=?", (fallback,))
        return True

    def recover_expired(self, db, now):
        cards = db.execute(
            "SELECT j.epoch,j.update_id,j.quote_id,c.inquiry_id,q.owner_id FROM delivery_jobs j "
            "JOIN inquiry_cards c ON c.job_id=j.id JOIN inquiries i ON i.id=c.inquiry_id "
            "JOIN quotes q ON q.id=j.quote_id WHERE j.status='in_flight' AND j.lease_until<=? "
            "AND q.expires_at>? AND i.status='queued'", (now, now),
        ).fetchall()
        db.execute(
            "UPDATE delivery_jobs SET status='delivery_uncertain' "
            "WHERE status='in_flight' AND lease_until<=?", (now,),
        )
        for card in cards:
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
