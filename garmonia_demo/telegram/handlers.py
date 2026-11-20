"""Telegram entry points for the native widget."""

import json

from garmonia_demo.domain.pricing import BATH_RULES_TEXT
from garmonia_demo.telegram.entry import CALCULATE_BUTTON, REQUESTS_BUTTON, WELCOME_MESSAGE, WELCOME_TITLE
from garmonia_demo.telegram.widget_adapter import queue


class QuoteHandlers:
    def __init__(self, quotes, widget, inquiries, *, bot_username=None):
        self.quotes = quotes
        self.widget = widget
        self.inquiries = inquiries
        self.bot_username = bot_username

    def calculator(self, db, ctx, chat, *, new=False):
        quote = self.quotes.open(db, chat, ctx[2], new=new)
        queue(db, *ctx[:2], "sendMessage", {
            "chat_id": chat, "text": WELCOME_MESSAGE, "reply_markup": {"remove_keyboard": True},
            "entities": [{"type": "bold", "offset": 0, "length": len(WELCOME_TITLE.encode("utf-16-le")) // 2}],
        }, None)
        self.widget.send(db, ctx[0], ctx[1], quote, ctx[2])

    def message_action(self, text):
        if text == CALCULATE_BUTTON:
            return "/new"
        if text == REQUESTS_BUTTON:
            return "/my"
        name, separator, target = text.split(maxsplit=1)[0].partition("@")
        if separator and (not self.bot_username or target.lower() != self.bot_username.lower()):
            return None
        return name

    @staticmethod
    def private_actor(message, actor):
        chat = message.get("chat") or {}
        return actor is not None and chat.get("type") == "private" and chat.get("id") == actor

    def __call__(self, db, epoch, update, now):
        ctx = epoch, update["update_id"], now
        if query := update.get("widget_query"):
            return "widget:" + query["id"], self.widget.handle(db, *ctx[:2], query, now)
        if callback := update.get("callback_query"):
            actor = callback.get("from", {}).get("id")
            if not self.private_actor(callback.get("message") or {}, actor):
                return callback["id"], "Действие недоступно."
            return callback["id"], self.callback(db, ctx, actor, callback.get("data") or "")
        if message := update.get("message"):
            actor = message.get("from", {}).get("id")
            text = (message.get("text") or "").strip()
            if text and self.private_actor(message, actor):
                action = self.message_action(text)
                if action in ("/start", "/new") or not text.startswith("/"):
                    if action == "/my":
                        self.inquiries.customer_list(db, ctx, actor)
                    else:
                        self.calculator(db, ctx, actor, new=action == "/new")
                elif action in ("/my", "/requests"):
                    self.inquiries.customer_list(db, ctx, actor)
                elif action == "/rules":
                    self.inquiries.message(db, ctx, actor, BATH_RULES_TEXT)
        return None, ""

    def callback(self, db, ctx, actor, data):
        if data == "start_widget":
            self.calculator(db, ctx, actor)
            return ""
        if data == "my_requests":
            self.inquiries.customer_list(db, ctx, actor)
            return ""
        parts = data.split(":")
        if len(parts) != 4 or parts[0] != "q" or parts[2] != "return_widget":
            return "Откройте /start."
        _, token, _, nonce = parts
        source = db.execute("""
            SELECT s.* FROM sessions s JOIN quotes q ON q.id=s.quote_id
            WHERE s.token=? AND s.chat_id=? AND q.owner_id=? AND q.expires_at>?
        """, (token, actor, actor, ctx[2])).fetchone()
        saved = db.execute("""
            SELECT answer FROM widget_operations WHERE token=? AND nonce IN (?,?,?)
            ORDER BY rowid DESC LIMIT 1
        """, (token, "P:" + nonce, "C:" + nonce, "H:" + nonce)).fetchone()
        if not source or not saved:
            return "Расчёт недоступен. Откройте /start."
        state = json.loads(saved["answer"])
        self.widget.send(db, ctx[0], ctx[1], source, ctx[2], draft=state.get("draft"), page=state.get("page"))
        return ""
