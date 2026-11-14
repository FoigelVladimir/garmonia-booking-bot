"""Telegram entry point for the Mylnya booking flow."""

import argparse
import logging
import re
import time
from datetime import date
from pathlib import Path

from garmonia_demo.storage.repository import encode
from garmonia_demo.telegram.transport import TelegramError, local_settings as garmonia_settings, telegram_client

from mylnya_demo.booking import Booking, NAVIGATION
from mylnya_demo.build_widget import build, public_data, widget_state
from mylnya_demo.preview_server import HERE, configured_crm, local_settings
from mylnya_demo.pricing import HORIZON, Visit

LOGGER = logging.getLogger(__name__)
FALLBACK = ("Для записи без виджета отправьте: /simple дата час длительность гости зал формат\n"
            "Пример: /simple 2026-12-05 18 5 6 любая баня\n"
            "Зал: никитична, мироновна или любая. Формат: баня или беседка.")


class TelegramBooking:
    def __init__(self, call, booking):
        self.call = call
        self.booking = booking
        self.html = build()[0]
        self.public = public_data()
        with booking.repository.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS mylnya_widgets (chat INTEGER, message INTEGER, "
                       "day TEXT NOT NULL, edit INTEGER, PRIMARY KEY(chat,message)) STRICT")

    def say(self, chat, text):
        self.call("sendMessage", {"chat_id": chat, "text": text, "reply_markup": {"inline_keyboard": NAVIGATION}})

    def widget(self, chat, state):
        try:
            sent = self.call("sendWidget", {
                "chat_id": chat, "html": self.html, "public_data": self.public,
                "chat_data": encode(widget_state(state)), "allow_queries": True,
                "caption": "Калькулятор визита. Запись без виджета: /simple",
            })
        except TelegramError as error:
            if not error.definite or error.retry_after:
                raise
            LOGGER.info("%s", error)
            self.say(chat, "Виджет сейчас недоступен.\n\n" + FALLBACK)
            return
        with self.booking.repository.write() as db:
            db.execute("INSERT OR REPLACE INTO mylnya_widgets VALUES(?,?,?,?)",
                       (chat, sent["message_id"], state["day"], state.get("edit")))

    def simple(self, chat, text):
        args = text.split()[1:]
        if not args:
            self.say(chat, FALLBACK)
            return
        if len(args) != 6:
            raise ValueError("Проверьте параметры записи. Команда /simple покажет пример.")
        day, hour, duration, guests, hall, mode = args
        today = self.booking.now().date()
        offset = (date.fromisoformat(day) - today).days
        if not 0 <= offset <= HORIZON:
            raise ValueError("Выберите дату в ближайшие 30 дней.")
        halls = {"никитична": 0, "мироновна": 1, "любая": 2}
        modes = {"баня": 0, "беседка": 1}
        if hall.casefold() not in halls or mode.casefold() not in modes:
            raise ValueError("Проверьте название зала и формат. Команда /simple покажет пример.")
        visit = Visit(hall=halls[hall.casefold()], mode=modes[mode.casefold()], offset=offset,
                      hour=int(hour), duration=int(duration), guests=int(guests))
        self.booking.widget_query(chat, visit.payload(), today)

    def process(self, update):
        if query := update.get("widget_query"):
            chat = query.get("chat", {})
            actor = query.get("from", {}).get("id")
            answer = {"error": "Откройте новый калькулятор через /start."}
            if chat.get("type") == "private" and actor == chat.get("id"):
                with self.booking.repository.connect() as db:
                    widget = db.execute("SELECT day,edit FROM mylnya_widgets WHERE chat=? AND message=?",
                                        (actor, query.get("message_id"))).fetchone()
                if widget:
                    try:
                        answer = self.booking.widget_query(actor, query.get("data"),
                                                           date.fromisoformat(widget["day"]), widget["edit"])
                    except ValueError as error:
                        answer = {"error": str(error)}
            self.call("answerWidgetQuery", {"widget_query_id": query["id"], "data": encode(answer)})
        elif callback := update.get("callback_query"):
            chat = callback.get("message", {}).get("chat", {})
            if chat.get("type") != "private" or chat.get("id") != callback.get("from", {}).get("id"):
                return
            actor = chat["id"]
            try:
                result = self.booking.callback(actor, callback.get("data", "")) or {}
            except ValueError as error:
                self.call("answerCallbackQuery", {"callback_query_id": callback["id"],
                                                   "text": str(error)[:200], "show_alert": True})
            else:
                self.call("answerCallbackQuery", {"callback_query_id": callback["id"]})
                if "widget" in result:
                    self.widget(actor, result["widget"])
        elif message := update.get("message"):
            chat = message.get("chat", {})
            text = message.get("text", "").strip()
            if chat.get("type") != "private" or not text:
                return
            actor = chat["id"]
            command = text.split(maxsplit=1)[0].split("@")[0].casefold()
            if command == "/start":
                self.widget(actor, self.booking.initial())
            elif command == "/simple":
                try:
                    self.simple(actor, text)
                except ValueError as error:
                    self.say(actor, str(error) if str(error).endswith(".") else "Проверьте дату и числа. " + FALLBACK)
            elif len(text) <= 500:
                self.booking.chat_message(actor, text)
            else:
                self.say(actor, "Введите сообщение до 500 символов.")

    def run(self):
        repo = self.booking.repository
        with repo.connect() as db:
            offset = db.execute("SELECT next_offset FROM poll_checkpoint WHERE id=1").fetchone()[0]
        checked = None
        while True:
            try:
                for _ in range(20):
                    if not self.booking.worker.send_one():
                        break
                now = self.booking.now()
                if now.hour >= 2 and checked != now.date():
                    try:
                        self.booking.maintenance()
                    except Exception as error:
                        LOGGER.warning("Maintenance: %s", type(error).__name__)
                    checked = now.date()
                updates = self.call("getUpdates", {"offset": offset, "timeout": 3, "limit": 1,
                                    "allowed_updates": ["message", "callback_query", "widget_query"]}, timeout=8)
                for update in updates:
                    try:
                        self.process(update)
                    except TelegramError as error:
                        if not error.definite or error.retry_after:
                            raise
                        LOGGER.info("%s", error)
                    offset = update["update_id"] + 1
                    with repo.write() as db:
                        db.execute("UPDATE poll_checkpoint SET next_offset=?,last_received=? WHERE id=1",
                                   (offset, int(now.timestamp())))
            except TelegramError as error:
                LOGGER.warning("%s", error)
                time.sleep(max(error.retry_after or 3, 1))


def main():
    parser = argparse.ArgumentParser(description="Telegram-бот «Мыльня-Купальня»")
    parser.add_argument("--check", action="store_true", help="Проверить токен без запуска и отправки сообщений")
    parser.add_argument("--db", type=Path, default=HERE / "var" / "telegram.sqlite3")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    token = local_settings().get("MYLNYA_BOT_TOKEN", "")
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
    bot = TelegramBooking(call, Booking(args.db, crm, transport=call))
    with bot.booking.repository.sidecar_lock("telegram"):
        try:
            bot.run()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
