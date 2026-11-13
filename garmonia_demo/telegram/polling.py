import asyncio
import logging

from garmonia_demo.telegram.transport import TelegramError


LOGGER = logging.getLogger(__name__)


class Poller:
    def __init__(self, repository, call, handler, clock):
        self.repository = repository
        self.call = call
        self.handler = handler
        self.clock = clock

    def recover(self):
        with self.repository.connect() as db:
            update = db.execute(
                "SELECT * FROM processed_updates WHERE NOT checkpointed ORDER BY update_id LIMIT 1"
            ).fetchone()
        if update:
            self.finish(update)

    def read_updates(self):
        now = int(self.clock())
        with self.repository.write() as db:
            checkpoint = db.execute("SELECT * FROM poll_checkpoint WHERE id=1").fetchone()
            offset = checkpoint["next_offset"]
            epoch = checkpoint["epoch"]
            if offset is not None and now - checkpoint["last_received"] >= 86400:
                offset = None
                epoch += 1
                db.execute("UPDATE poll_checkpoint SET epoch=?,next_offset=NULL WHERE id=1", (epoch,))
        payload = {"timeout": 10, "limit": 1,
                   "allowed_updates": ["message", "callback_query", "widget_query"]}
        if offset is not None:
            payload["offset"] = offset
        return epoch, self.call("getUpdates", payload, timeout=15)

    def poll(self):
        epoch, updates = self.read_updates()
        for update in updates:
            self.process(epoch, update)

    async def poll_async(self):
        epoch, updates = await asyncio.to_thread(self.read_updates)
        for update in updates:
            await self.process_async(epoch, update)

    def prepare_update(self, epoch, update, now):
        with self.repository.connect() as db:
            row = db.execute(
                "SELECT * FROM processed_updates WHERE epoch=? AND update_id=?", (epoch, update["update_id"]),
            ).fetchone()
            prepare = getattr(self.handler, "prefetch_statuses", None)
            return row, prepare(db, update, now) if row is None and prepare else None

    def commit_update(self, epoch, update, now, statuses):
        key = epoch, update["update_id"]
        with self.repository.write() as db:
            row = db.execute(
                "SELECT * FROM processed_updates WHERE epoch=? AND update_id=?", key,
            ).fetchone()
            if row is None:
                if statuses is None:
                    callback_id, callback_text = self.handler(db, epoch, update, now)
                else:
                    callback_id, callback_text = self.handler(db, epoch, update, now, statuses=statuses)
                db.execute(
                    "INSERT INTO processed_updates(epoch,update_id,received_at,callback_id,callback_text)"
                    " VALUES(?,?,?,?,?)", (*key, now, callback_id, callback_text),
                )
                row = db.execute(
                    "SELECT * FROM processed_updates WHERE epoch=? AND update_id=?", key,
                ).fetchone()
        return row

    def process(self, epoch, update):
        now = int(self.clock())
        row, statuses = self.prepare_update(epoch, update, now)
        if row is None:
            row = self.commit_update(epoch, update, now, statuses)
        if not row["checkpointed"]:
            self.finish(row)

    async def process_async(self, epoch, update):
        now = int(self.clock())
        row, statuses = await asyncio.to_thread(self.prepare_update, epoch, update, now)
        if row is None:
            row = self.commit_update(epoch, update, now, statuses)
        if not row["checkpointed"]:
            await asyncio.to_thread(self.finish, row)

    def finish(self, row):
        if row["callback_id"]:
            try:
                widget, separator, identifier = row["callback_id"].partition(":")
                if widget == "widget" and separator:
                    self.call("answerWidgetQuery", {
                        "widget_query_id": identifier, "data": row["callback_text"],
                    }, timeout=3)
                else:
                    self.call("answerCallbackQuery", {
                        "callback_query_id": row["callback_id"], "text": row["callback_text"],
                    }, timeout=3)
            except TelegramError as error:
                LOGGER.warning("%s", error)
        key = row["epoch"], row["update_id"]
        with self.repository.write() as db:
            db.execute(
                "UPDATE poll_checkpoint SET next_offset=?,last_received=? WHERE id=1 AND epoch=?",
                (row["update_id"] + 1, row["received_at"], row["epoch"]),
            )
            db.execute(
                "UPDATE processed_updates SET checkpointed=1 WHERE epoch=? AND update_id=?", key,
            )
            db.execute(
                "UPDATE delivery_jobs SET released=1 WHERE epoch=? AND update_id=?", key,
            )
