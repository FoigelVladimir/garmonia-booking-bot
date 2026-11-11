from garmonia_demo.storage.repository import encode
from garmonia_demo.telegram.widget_adapter import queue


WELCOME_MESSAGE = (
    "Привет! Это бот-конструктор для создания заявки в банный комплекс «Гармония». "
    "Здесь вы можете собрать свой визит (баня, чан, парение или коттедж), "
    "сразу увидеть предварительную стоимость и отправить заявку менеджеру."
)


class QuoteHandlers:
    def __init__(self, quotes, widget=None, inquiries=None):
        self.quotes = quotes
        self.widget = widget
        self.inquiries = inquiries

    def __call__(self, db, epoch, update, now):
        callback_id = None
        answer = ""
        outbound = None
        ctx = epoch, update["update_id"], now
        if query := update.get("widget_query"):
            if self.widget:
                answer = self.widget.handle(db, epoch, update["update_id"], query, now)
                return "widget:" + query["id"], answer
            return None, ""
        if callback := update.get("callback_query"):
            callback_id = callback["id"]
            message = callback.get("message") or {}
            chat = message.get("chat") or {}
            parts = (callback.get("data") or "").split(":")
            if self.inquiries and parts[0] in ("i", "adm"):
                return callback_id, self.inquiries.callback(db, ctx, callback)
            if (parts == ["buttons"] and chat.get("type") == "private"
                    and callback["from"]["id"] == chat["id"]):
                outbound = self.quotes.open(db, chat["id"], now)
            elif (len(parts) == 3 and parts[0] == "q" and chat.get("type") == "private"
                    and callback["from"]["id"] == chat["id"]):
                if parts[2] == "return_widget":
                    token = parts[1]
                    session = db.execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone()
                    if session:
                        quote_id = session["quote_id"]
                        old_msg = session["message_id"]
                        if old_msg:
                            queue(db, epoch, update["update_id"], "deleteMessage", {
                                "chat_id": chat["id"],
                                "message_id": old_msg,
                            }, quote_id)
                        if self.widget:
                            self.widget.send(db, epoch, update["update_id"], session, now)
                    return callback_id, ""
                if self.inquiries and parts[2] in ("date", "special"):
                    return callback_id, self.inquiries.begin(
                        db, ctx, chat["id"], message["message_id"], parts[1], special=parts[2] == "special",
                    )
                if self.inquiries and parts[2] == "cottage":
                    return callback_id, self.inquiries.cottage(
                        db, ctx, chat["id"], message["message_id"], parts[1],
                    )
                if self.inquiries and parts[2] == "requests":
                    self.inquiries.customer_list(db, ctx, chat["id"])
                    return callback_id, ""
                answer, outbound = self.quotes.action(
                    db, chat["id"], message["message_id"], *parts[1:], now,
                )
            else:
                answer = "Откройте /start для расчёта."
        elif message := update.get("message"):
            if self.inquiries and self.inquiries.reply(db, ctx, message):
                return None, ""
            chat = message.get("chat") or {}
            command = message.get("text")
            actor = (message.get("from") or {}).get("id")
            if (self.inquiries and command == "/requests" and chat.get("type") == "private"
                    and actor == chat["id"]):
                self.inquiries.customer_list(db, ctx, actor)
                return None, ""
            if command in ("/demo_ids", "/demo_ids@ParPlanBot") and actor and chat.get("id"):
                queue(db, epoch, update["update_id"], "sendMessage", {
                    "chat_id": chat["id"],
                    "text": f"DEMO_ADMIN_CHAT_ID={chat['id']}\nDEMO_ADMIN_USER_IDS={actor}",
                }, None)
                return None, ""
            if (chat.get("type") == "private" and (message.get("from") or {}).get("id") == chat["id"]
                    and command in ("/start", "/new", "/buttons")):
                if self.widget and command == "/start":
                    queue(db, epoch, update["update_id"], "sendMessage", {
                        "chat_id": chat["id"],
                        "text": WELCOME_MESSAGE,
                    }, None)
                outbound = self.quotes.open(db, chat["id"], now, new=command == "/new")
                if self.widget and command != "/buttons":
                    _, token = outbound
                    source = db.execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone()
                    self.widget.send(db, epoch, update["update_id"], source, now)
                    db.execute("DELETE FROM sessions WHERE token=?", (token,))
                    outbound = None
        if outbound:
            payload, token = outbound
            quote_id = None
            if token:
                session = db.execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone()
                quote_id = session["quote_id"]
                if (self.inquiries and session["observed_revision"] is not None
                        and not self.quotes.has_full_visit(db, session["quote_id"], session["observed_revision"])
                        and payload.get("reply_markup")):
                    payload["reply_markup"]["inline_keyboard"].append([{
                        "text": "Уточнить дату и время", "callback_data": f"q:{token}:date",
                    }])
                    payload["reply_markup"]["inline_keyboard"].append([{
                        "text": "Особые условия", "callback_data": f"q:{token}:special",
                    }])
            elif callback:
                quote_id = db.execute(
                    "SELECT quote_id FROM sessions WHERE token=?", (parts[1],),
                ).fetchone()["quote_id"]
            db.execute(
                "INSERT INTO delivery_jobs(epoch,update_id,quote_id,session_token,method,payload) "
                "VALUES(?,?,?,?,?,?)",
                (epoch, update["update_id"], quote_id, token, "sendMessage", encode(payload)),
            )
        return callback_id, answer
