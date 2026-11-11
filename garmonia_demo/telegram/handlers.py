import json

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
            if (parts in (["my_requests"], ["start_widget"]) and chat.get("type") == "private"
                    and callback["from"]["id"] == chat["id"]):
                if parts == ["my_requests"] and self.inquiries:
                    self.inquiries.customer_list(db, ctx, chat["id"])
                elif parts == ["start_widget"] and self.widget:
                    _, token = self.quotes.open(db, chat["id"], now)
                    source = db.execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone()
                    self.widget.send(db, epoch, update["update_id"], source, now)
                    db.execute("DELETE FROM sessions WHERE token=?", (token,))
                return callback_id, ""
            if (parts == ["buttons"] and chat.get("type") == "private"
                    and callback["from"]["id"] == chat["id"]):
                outbound = self.quotes.open(db, chat["id"], now)
            elif ((len(parts) == 3 or len(parts) == 4 and parts[2] == "return_widget")
                    and parts[0] == "q" and chat.get("type") == "private"
                    and callback["from"]["id"] == chat["id"]):
                if parts[2] == "return_widget":
                    token = parts[1]
                    session = db.execute(
                        "SELECT s.* FROM sessions s JOIN quotes q ON q.id=s.quote_id "
                        "WHERE s.token=? AND s.chat_id=? AND q.owner_id=? AND q.expires_at>?",
                        (token, chat["id"], chat["id"], now),
                    ).fetchone()
                    if session and self.widget:
                        quote_id = session["quote_id"]
                        draft = None
                        page = None
                        if len(parts) == 4:
                            saved = db.execute(
                                "SELECT answer FROM widget_operations WHERE token=? AND nonce IN (?,?,?) ORDER BY rowid DESC",
                                (token, "P:" + parts[3], "C:" + parts[3], "H:" + parts[3]),
                            ).fetchone()
                            if not saved:
                                return callback_id, "Откройте /start."
                            saved_answer = json.loads(saved["answer"])
                            draft = saved_answer.get("draft")
                            page = saved_answer.get("page")
                        else:
                            saved = db.execute(
                                "SELECT answer FROM widget_operations WHERE token=? AND (nonce LIKE 'P:%' OR nonce LIKE 'C:%' OR nonce LIKE 'H:%') "
                                "ORDER BY rowid DESC LIMIT 1",
                                (token,),
                            ).fetchone()
                            if saved:
                                saved_answer = json.loads(saved["answer"])
                                draft = saved_answer.get("draft")
                                page = saved_answer.get("page")
                        quote = db.execute("SELECT * FROM quotes WHERE id=?", (quote_id,)).fetchone()
                        _, fresh_token = self.quotes.current_screen(db, quote, now)
                        source = db.execute("SELECT * FROM sessions WHERE token=?", (fresh_token,)).fetchone()
                        self.widget.send(db, epoch, update["update_id"], source, now, draft=draft, page=page)
                        db.execute("DELETE FROM sessions WHERE token=?", (fresh_token,))
                        if session["message_id"]:
                            queue(db, epoch, update["update_id"], "deleteMessage", {
                                "chat_id": chat["id"], "message_id": session["message_id"],
                            }, quote_id)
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
            chat = message.get("chat") or {}
            command = message.get("text")
            actor = (message.get("from") or {}).get("id")
            navigation = command in ("/start", "/new", "/buttons", "/requests", "/demo_ids", "/demo_ids@ParPlanBot")
            if not navigation and self.inquiries and self.inquiries.reply(db, ctx, message):
                return None, ""
            if (self.inquiries and command == "/requests" and chat.get("type") == "private"
                    and actor == chat["id"]):
                self.inquiries.customer_list(db, ctx, actor)
                return None, ""
            if (self.inquiries and self.inquiries.legacy_telegram
                    and command in ("/demo_ids", "/demo_ids@ParPlanBot") and actor and chat.get("id")):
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
