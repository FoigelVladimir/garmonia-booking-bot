import json

from garmonia_demo.domain.pricing import BATH_RULES_TEXT
from garmonia_demo.storage.repository import encode
from garmonia_demo.telegram.entry import (
    CALCULATE_BUTTON, FALLBACK_BUTTON, NEW_CALCULATION, REQUESTS_BUTTON, WELCOME_MESSAGE, WELCOME_TITLE,
)
from garmonia_demo.telegram.widget_adapter import queue


class QuoteHandlers:
    def __init__(self, quotes, widget=None, inquiries=None, *, bot_username=None):
        self.quotes = quotes
        self.widget = widget
        self.inquiries = inquiries
        self.bot_username = bot_username

    def calculator(self, db, ctx, chat, *, new=False, notice=None, draft=None):
        if self.inquiries and not notice:
            from garmonia_demo.application.simple_booking import SimpleBooking
            if SimpleBooking(self.inquiries).widget_guard(db, ctx, chat):
                return None
        outbound = self.quotes.open(db, chat, ctx[2], new=new)
        if not self.widget:
            return outbound
        queue(db, ctx[0], ctx[1], "sendMessage", {
            "chat_id": chat, "text": notice or WELCOME_MESSAGE, "reply_markup": {"remove_keyboard": True},
            **({"entities": [{"type": "bold", "offset": 0, "length": len(WELCOME_TITLE.encode("utf-16-le")) // 2}]}
               if not notice else {}),
        }, None)
        _, token = outbound
        source = db.execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone()
        self.widget.send(db, ctx[0], ctx[1], source, ctx[2], draft=draft)
        db.execute("DELETE FROM sessions WHERE token=?", (token,))
        return None

    def show_rules(self, db, ctx, actor):
        if self.inquiries:
            from garmonia_demo.application.simple_booking import SimpleBooking
            dialog = SimpleBooking(self.inquiries)
            if row := dialog.current(db, actor):
                dialog.rules(db, ctx, row)
                return
        queue(db, ctx[0], ctx[1], "sendMessage", {"chat_id": actor, "text": BATH_RULES_TEXT}, None)

    def recover_expired_contact(self, db, ctx, message, actor):
        from garmonia_demo.application.inquiries import EXPIRED_CONTACT
        from garmonia_demo.application.simple_booking import SimpleBooking
        draft = self.inquiries.expired_contact(db, ctx, message)
        if draft is None:
            return False
        dialog = SimpleBooking(self.inquiries)
        if dialog.current(db, actor):
            self.inquiries.message(db, ctx, actor, EXPIRED_CONTACT + " Продолжите запись ниже.")
            dialog.start(db, ctx, actor)
        elif self.widget:
            self.calculator(db, ctx, actor, new=bool(draft), draft=draft or None, notice=(
                EXPIRED_CONTACT + " Проверьте параметры в калькуляторе и нажмите «Сохранить и отправить» ещё раз."
            ))
        else:
            self.inquiries.message(db, ctx, actor, EXPIRED_CONTACT + " Откройте /start для нового расчёта.")
        return True

    def message_action(self, text):
        if text in (CALCULATE_BUTTON, "🔥 Рассчитать стоимость визита"):
            return "/new"
        if text == REQUESTS_BUTTON:
            return "/my"
        if text == FALLBACK_BUTTON:
            return "/simple"
        command = text.split(maxsplit=1)[0]
        name, separator, target = command.partition("@")
        if separator and (not self.bot_username or target.lower() != self.bot_username.lower()):
            return None
        return name

    def fallback_action(self, db, ctx, chat, actor, action):
        if (self.inquiries and not self.inquiries.legacy_telegram and chat.get("type") == "private"
                and actor == chat.get("id")):
            return self.inquiries.fallback(db, ctx, actor, action)
        return "Действие недоступно."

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
            if self.inquiries:
                self.inquiries.refresh_submission_statuses(db, ctx, callback)
            callback_id = callback["id"]
            message = callback.get("message") or {}
            chat = message.get("chat") or {}
            parts = (callback.get("data") or "").split(":")
            if parts[0] == "simple" and self.inquiries:
                if chat.get("type") != "private" or callback["from"]["id"] != chat.get("id"):
                    return callback_id, "Forbidden"
                from garmonia_demo.application.simple_booking import SimpleBooking
                answer = SimpleBooking(self.inquiries).callback(db, ctx, chat["id"], parts[1:])
                if answer == "widget":
                    self.calculator(db, ctx, chat["id"])
                    answer = ""
                return callback_id, answer
            if self.inquiries and parts[0] in ("i", "adm"):
                return callback_id, self.inquiries.callback(db, ctx, callback)
            if parts[0] == "fallback":
                return callback_id, self.fallback_action(db, ctx, chat, callback["from"]["id"], parts[1:])
            if (parts in (["my_requests"], ["start_widget"], [NEW_CALCULATION]) and chat.get("type") == "private"
                    and callback["from"]["id"] == chat["id"]):
                if parts == ["my_requests"] and self.inquiries:
                    self.inquiries.customer_list(db, ctx, chat["id"])
                elif parts in (["start_widget"], [NEW_CALCULATION]) and self.widget:
                    fresh = parts == [NEW_CALCULATION]
                    if fresh and self.inquiries:
                        from garmonia_demo.application.simple_booking import SimpleBooking
                        if not SimpleBooking(self.inquiries).current(db, chat["id"]):
                            self.inquiries.abort_contact_input(db, chat["id"], now)
                    self.calculator(db, ctx, chat["id"], new=fresh)
                return callback_id, ""
            if (parts == ["buttons"] and chat.get("type") == "private"
                    and callback["from"]["id"] == chat["id"]):
                outbound = self.quotes.open(db, chat["id"], now)
            elif ((len(parts) == 3 or len(parts) == 4 and parts[2] == "return_widget")
                    and parts[0] == "q" and chat.get("type") == "private"
                    and callback["from"]["id"] == chat["id"]):
                if parts[2] == "return_widget":
                    if self.inquiries:
                        from garmonia_demo.application.simple_booking import SimpleBooking
                        if SimpleBooking(self.inquiries).widget_guard(db, ctx, chat["id"]):
                            return callback_id, ""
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
            message_text = (message.get("text") or "").strip()
            actor = (message.get("from") or {}).get("id")
            private = chat.get("type") == "private" and actor == chat.get("id") and actor is not None
            action = self.message_action(message_text) if private and message_text else None
            if (self.inquiries and self.inquiries.legacy_telegram
                    and message_text in ("/demo_ids", "/demo_ids@ParPlanBot") and actor and chat.get("id")):
                queue(db, epoch, update["update_id"], "sendMessage", {
                    "chat_id": chat["id"],
                    "text": f"DEMO_ADMIN_CHAT_ID={chat['id']}\nDEMO_ADMIN_USER_IDS={actor}",
                }, None)
                return None, ""
            if action in ("/simple", "/fallback"):
                self.fallback_action(db, ctx, chat, actor, ["start"])
            elif action in ("/start", "/new", "/buttons", "/my", "/requests", "/rules"):
                if self.inquiries:
                    from garmonia_demo.application.simple_booking import SimpleBooking
                    if not SimpleBooking(self.inquiries).current(db, actor):
                        self.inquiries.abort_contact_input(db, actor, now)
                if action in ("/my", "/requests"):
                    if self.inquiries:
                        self.inquiries.customer_list(db, ctx, actor)
                elif action == "/rules":
                    self.show_rules(db, ctx, actor)
                elif action == "/buttons":
                    outbound = self.quotes.open(db, actor, now)
                else:
                    outbound = self.calculator(db, ctx, actor, new=action == "/new")
            elif self.inquiries and self.inquiries.reply(db, ctx, message):
                return None, ""
            elif self.inquiries and self.recover_expired_contact(db, ctx, message, actor):
                return None, ""
            elif private and message_text and self.widget:
                self.calculator(db, ctx, actor)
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

    async def handle_async(self, db, epoch, update, now, *, statuses=None):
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
            if self.inquiries and (callback.get("data") or "").endswith(":confirm_contact"):
                if statuses is None:
                    chat_id = (callback.get("message", {}).get("chat") or {}).get("id")
                    statuses = await self.inquiries.prefetch_sheet_statuses(db, chat_id, now)
                self.inquiries.refresh_submission_statuses(db, ctx, callback, statuses=statuses)
            callback_id = callback["id"]
            message = callback.get("message") or {}
            chat = message.get("chat") or {}
            parts = (callback.get("data") or "").split(":")
            if parts[0] == "simple" and self.inquiries:
                if chat.get("type") != "private" or callback["from"]["id"] != chat.get("id"):
                    return callback_id, "Forbidden"
                from garmonia_demo.application.simple_booking import SimpleBooking
                answer = SimpleBooking(self.inquiries).callback(db, ctx, chat["id"], parts[1:])
                if answer == "widget":
                    self.calculator(db, ctx, chat["id"])
                    answer = ""
                return callback_id, answer
            if self.inquiries and parts[0] in ("i", "adm"):
                return callback_id, self.inquiries.callback(db, ctx, callback)
            if parts[0] == "fallback":
                return callback_id, self.fallback_action(db, ctx, chat, callback["from"]["id"], parts[1:])
            if (parts in (["my_requests"], ["start_widget"], [NEW_CALCULATION]) and chat.get("type") == "private"
                    and callback["from"]["id"] == chat["id"]):
                if parts == ["my_requests"] and self.inquiries:
                    if statuses is not None:
                        self.inquiries.customer_list(db, ctx, chat["id"], statuses=statuses)
                    else:
                        await self.inquiries.async_customer_list(db, ctx, chat["id"])
                elif parts in (["start_widget"], [NEW_CALCULATION]) and self.widget:
                    fresh = parts == [NEW_CALCULATION]
                    if fresh and self.inquiries:
                        from garmonia_demo.application.simple_booking import SimpleBooking
                        if not SimpleBooking(self.inquiries).current(db, chat["id"]):
                            self.inquiries.abort_contact_input(db, chat["id"], now)
                    self.calculator(db, ctx, chat["id"], new=fresh)
                return callback_id, ""
            if (parts == ["buttons"] and chat.get("type") == "private"
                    and callback["from"]["id"] == chat["id"]):
                outbound = self.quotes.open(db, chat["id"], now)
            elif ((len(parts) == 3 or len(parts) == 4 and parts[2] == "return_widget")
                    and parts[0] == "q" and chat.get("type") == "private"
                    and callback["from"]["id"] == chat["id"]):
                if parts[2] == "return_widget":
                    if self.inquiries:
                        from garmonia_demo.application.simple_booking import SimpleBooking
                        if SimpleBooking(self.inquiries).widget_guard(db, ctx, chat["id"]):
                            return callback_id, ""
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
                    if statuses is not None:
                        self.inquiries.customer_list(db, ctx, chat["id"], statuses=statuses)
                    else:
                        await self.inquiries.async_customer_list(db, ctx, chat["id"])
                    return callback_id, ""
                answer, outbound = self.quotes.action(
                    db, chat["id"], message["message_id"], *parts[1:], now,
                )
            else:
                answer = "Откройте /start для расчёта."
        elif message := update.get("message"):
            chat = message.get("chat") or {}
            message_text = (message.get("text") or "").strip()
            actor = (message.get("from") or {}).get("id")
            private = chat.get("type") == "private" and actor == chat.get("id") and actor is not None
            action = self.message_action(message_text) if private and message_text else None
            if (self.inquiries and self.inquiries.legacy_telegram
                    and message_text in ("/demo_ids", "/demo_ids@ParPlanBot") and actor and chat.get("id")):
                queue(db, epoch, update["update_id"], "sendMessage", {
                    "chat_id": chat["id"],
                    "text": f"DEMO_ADMIN_CHAT_ID={chat['id']}\nDEMO_ADMIN_USER_IDS={actor}",
                }, None)
                return None, ""
            if action in ("/simple", "/fallback"):
                self.fallback_action(db, ctx, chat, actor, ["start"])
            elif action in ("/start", "/new", "/buttons", "/my", "/requests", "/rules"):
                if self.inquiries:
                    from garmonia_demo.application.simple_booking import SimpleBooking
                    if not SimpleBooking(self.inquiries).current(db, actor):
                        self.inquiries.abort_contact_input(db, actor, now)
                if action in ("/my", "/requests"):
                    if self.inquiries:
                        if statuses is not None:
                            self.inquiries.customer_list(db, ctx, actor, statuses=statuses)
                        else:
                            await self.inquiries.async_customer_list(db, ctx, actor)
                elif action == "/rules":
                    self.show_rules(db, ctx, actor)
                elif action == "/buttons":
                    outbound = self.quotes.open(db, actor, now)
                else:
                    outbound = self.calculator(db, ctx, actor, new=action == "/new")
            elif self.inquiries and self.inquiries.reply(db, ctx, message):
                return None, ""
            elif self.inquiries and self.recover_expired_contact(db, ctx, message, actor):
                return None, ""
            elif private and message_text and self.widget:
                self.calculator(db, ctx, actor)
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
