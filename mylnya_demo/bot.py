"""Telegram entry point for the Mylnya booking flow."""

import argparse
import asyncio
import json
import logging
import re
import threading
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from garmonia_demo.app import run_service, run_worker
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.storage.repository import encode
from garmonia_demo.telegram.polling import Poller
from garmonia_demo.telegram.transport import local_settings as garmonia_settings, telegram_client
from garmonia_demo.telegram.widget_adapter import queue

from mylnya_demo.booking import BATH_RULES, Booking, NAVIGATION
from mylnya_demo.build_widget import build, public_data, widget_state
from mylnya_demo.preview_server import HERE, configured_crm, local_settings
from mylnya_demo.simple_booking import SimpleBooking

LOGGER = logging.getLogger(__name__)


def private_actor(event, chat):
    actor = event.get("from", {}).get("id")
    if chat.get("type") == "private" and type(actor) is int and actor > 0 and actor == chat.get("id"):
        return actor


@contextmanager
def action_transaction(db):
    # Keep a business validation error from committing a partially handled action.
    db.execute("SAVEPOINT mylnya_action")
    try:
        yield
    except ValueError:
        db.execute("ROLLBACK TO mylnya_action")
        raise
    finally:
        db.execute("RELEASE mylnya_action")


class TelegramBooking:
    def __init__(self, call, booking):
        self.call = call
        self.booking = booking
        self.simple = SimpleBooking(booking)
        self.html = build()[0]
        self.public = public_data()
        self.poller = Poller(booking.repository, call, self, booking.clock)
        with booking.repository.write() as db:
            # Retain queries from widgets that were delivered before the outbox.
            db.execute("CREATE TABLE IF NOT EXISTS mylnya_widgets (chat INTEGER, message INTEGER, "
                       "day TEXT NOT NULL, edit INTEGER, PRIMARY KEY(chat,message)) STRICT")

    def say(self, db, ctx, chat, text):
        buttons = [*NAVIGATION, [{"text": "Запись без калькулятора", "callback_data": "fallback:start"}]]
        self.booking.inquiries.message(db, ctx, chat, text, markup={"inline_keyboard": buttons})

    def widget(self, db, ctx, chat, state):
        queue(db, *ctx[:2], "sendWidget", {
            "chat_id": chat, "html": self.html, "public_data": self.public,
            "chat_data": encode(widget_state(state)), "allow_queries": True,
            "caption": "Калькулятор визита. Запись без виджета: /simple",
        }, None)

    @staticmethod
    def widget_origin(db, chat, message_id):
        job = db.execute(
            "SELECT json_extract(payload,'$.chat_data') FROM delivery_jobs "
            "WHERE method='sendWidget' AND status='sent' AND remote_message_id=? "
            "AND json_extract(payload,'$.chat_id')=? ORDER BY id DESC LIMIT 1", (message_id, chat),
        ).fetchone()
        if job:
            state = json.loads(job[0])
            return state["day"], state.get("edit")
        return db.execute("SELECT day,edit FROM mylnya_widgets WHERE chat=? AND message=?",
                          (chat, message_id)).fetchone()

    def prefetch_statuses(self, db, update, now):
        actor = None
        if query := update.get("widget_query"):
            candidate = private_actor(query, query.get("chat", {}))
            if candidate:
                origin = self.widget_origin(db, candidate, query.get("message_id"))
                if origin and (query.get("data") == "my_requests" or origin[1]):
                    actor = candidate
        elif callback := update.get("callback_query"):
            action = callback.get("data", "")
            if action == "my_requests" or action.startswith(("mylnya:open:", "mylnya:edit:", "mylnya:ask:",
                                                             "mylnya:cancel:", "rate:")) or action.endswith(":confirm_contact"):
                actor = private_actor(callback, (callback.get("message") or {}).get("chat", {}))
        elif message := update.get("message"):
            if (message.get("text") or "").strip().casefold() in ("/my", "мои заявки"):
                actor = private_actor(message, message.get("chat", {}))
        if actor is None:
            return {}
        rows = self.booking.inquiries.active_rows(db, actor, now, include_final=True)
        return {actor: self.booking.crm.fetch_sheet_statuses([row["id"] for row in rows])}

    def __call__(self, db, epoch, update, now, *, statuses=None):
        ctx = (epoch, update["update_id"], now)
        for actor, results in (statuses or {}).items():
            rows = self.booking.inquiries.active_rows(db, actor, now, include_final=True)
            self.booking.inquiries.apply_sheet_statuses(db, rows, now, results)
        if query := update.get("widget_query"):
            actor = private_actor(query, query.get("chat", {}))
            answer = {"error": "Откройте новый калькулятор через /start."}
            if actor and (origin := self.widget_origin(db, actor, query.get("message_id"))):
                data = query.get("data")
                try:
                    with action_transaction(db):
                        answer = self.booking.widget_query(actor, data, date.fromisoformat(origin[0]), origin[1],
                                                           db=db, ctx=ctx)
                        if isinstance(data, str) and data.startswith("m1|"):
                            self.simple.pause(db, ctx, actor)
                except ValueError as error:
                    answer = {"error": str(error)}
            return f"widget:{query['id']}", encode(answer)
        if callback := update.get("callback_query"):
            actor = private_actor(callback, (callback.get("message") or {}).get("chat", {}))
            if not actor:
                return callback["id"], "Откройте бота в личном чате."
            try:
                with action_transaction(db):
                    text = self.callback(db, ctx, actor, callback)
            except ValueError as error:
                text = str(error)
            return callback["id"], (text or "")[:200]
        if message := update.get("message"):
            actor = private_actor(message, message.get("chat", {}))
            text = (message.get("text") or "").strip()
            if actor and text:
                try:
                    with action_transaction(db):
                        self.message(db, ctx, actor, text)
                except ValueError as error:
                    self.say(db, ctx, actor, str(error))
        return None, ""

    def callback(self, db, ctx, actor, callback):
        action = callback.get("data", "")
        if action == "fallback:start":
            return self.simple.start(db, ctx, actor)
        if action.startswith("simple:"):
            return self.simple.callback(db, ctx, actor, action)
        if action.startswith("rate:") and self.booking.pilot:
            return self.booking.pilot.callback(db, ctx, callback, action.split(":"))
        result = self.booking.callback(actor, action, db=db, ctx=ctx) or {}
        if "widget" in result:
            self.simple.pause(db, ctx, actor)
            self.widget(db, ctx, actor, result["widget"])
        return ""

    def message(self, db, ctx, actor, text):
        command, *args = text.split()
        command = command.split("@")[0].casefold()
        if len(text) > 500:
            self.say(db, ctx, actor, "Введите сообщение до 500 символов.")
        elif command == "/start":
            self.simple.pause(db, ctx, actor)
            self.widget(db, ctx, actor, self.booking.initial())
        elif command == "/simple":
            if args:
                self.simple.shortcut(db, ctx, actor, args)
            else:
                self.simple.start(db, ctx, actor)
        elif command == "/rules":
            self.say(db, ctx, actor, BATH_RULES)
        elif command == "/my" or text.casefold() == "мои заявки":
            self.booking.chat_message(actor, "/my", db=db, ctx=ctx)
        elif not self.simple.reply(db, ctx, actor, text):
            self.booking.chat_message(actor, text, db=db, ctx=ctx)

    def maintain(self, stop):
        while not stop.is_set():
            try:
                result = self.booking.maintenance()
                if error := result.get("sheet_error"):
                    LOGGER.warning("Архивация Google Таблиц не завершена (%s).", error)
                if rows := result.get("unparseable_rows"):
                    LOGGER.warning("Строки с нераспознанными датами: %s", rows)
            except Exception as error:
                LOGGER.warning("Обслуживание базы не завершено (%s).", type(error).__name__)
            stop.wait(86400)

    def run(self):
        booking = self.booking
        stop = threading.Event()
        telegram = Worker(booking.repository, self.call, booking.clock, sheets_enabled=False, telegram_admin=False,
                          booking_pilot=booking.pilot)
        sheets = Worker(booking.repository, self.call, booking.clock, crm=booking.crm, telegram_enabled=False,
                        telegram_admin=False, booking_pilot=booking.pilot)
        threads = [
            threading.Thread(target=run_worker, args=(telegram, stop), name="mylnya-telegram"),
            threading.Thread(target=run_worker, args=(sheets, stop), kwargs={"purge": False}, name="mylnya-sheets"),
            threading.Thread(target=self.maintain, args=(stop,), name="mylnya-maintenance"),
        ]
        if booking.pilot:
            threads.append(threading.Thread(target=lambda: asyncio.run(booking.pilot.run(stop)), name="mylnya-crm"))
        run_service(self.poller, threads, stop, asynchronous=True)


def main():
    parser = argparse.ArgumentParser(description="Telegram-бот «Мыльня-Купальня»")
    parser.add_argument("--check", action="store_true", help="Проверить токен без запуска и отправки сообщений")
    parser.add_argument("--db", type=Path, default=HERE / "var" / "telegram.sqlite3")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    settings = local_settings()
    token = settings.get("MYLNYA_BOT_TOKEN", "")
    old_token = garmonia_settings().get("BOT_TOKEN", "")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        parser.error("Укажите MYLNYA_BOT_TOKEN в mylnya_demo/.env")
    if old_token and token.split(":")[0] == old_token.split(":")[0]:
        parser.error("Укажите отдельного Telegram-бота для «Мыльни-Купальни».")
    call = telegram_client(token)
    identity = call("getMe")
    if identity.get("username", "").casefold() == "parplanbot":
        parser.error("Укажите отдельного Telegram-бота для «Мыльни-Купальни».")
    print(f"Telegram: @{identity['username']}", flush=True)
    if args.check:
        return
    crm = configured_crm()
    if crm is None:
        parser.error("Для рабочего запуска настройте отдельную Google Таблицу «Мыльни-Купальни».")
    if call("getWebhookInfo").get("url"):
        parser.error("Отключите webhook для запуска режима getUpdates.")
    booking = Booking(args.db, crm, transport=call, settings=settings)
    with booking.repository.sidecar_lock("telegram"):
        TelegramBooking(call, booking).run()


if __name__ == "__main__":
    main()
