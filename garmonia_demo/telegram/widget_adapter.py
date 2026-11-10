import json
import re
from datetime import date, datetime

from garmonia_demo.build_widget import widget_public_data, widget_terms
from garmonia_demo.domain.pricing import calculate, cottage_calendar
from garmonia_demo.storage.repository import encode


REQUEST = re.compile(
    r"s([1-9][0-9]?)\|v(0|[1-9][0-9]{0,8})\|p([0-2])\|g([2-8])"
    r"\|t([0-3])\|r([0-2])\|q([0-8])\|a([0-7])\|e(0|[1-9][0-9]{0,8})"
    r"\|n([A-Za-z0-9]{1,8})", re.ASCII,
)


BOOKING = re.compile(
    r"b[23]([RS])([A-Za-z0-9]{1,8})\|([0-9]{1,9})\|"
    r"([0-9]{1,5})\|([0-9]{1,2})\|([2-8])\|([0-3])\|([0-2])\|([0-8])\|"
    r"([0-9]{1,5})\|([0-9]{1,2})\|([0-9]{1,2})\|([0-7])(?:\|([0-2])\|([01]))?", re.ASCII,
)


def queue(db, epoch, update_id, method, payload, quote_id, token=None):
    return db.execute(
        "INSERT INTO delivery_jobs(epoch,update_id,quote_id,session_token,method,payload) "
        "VALUES(?,?,?,?,?,?)",
        (epoch, update_id, quote_id, token, method, encode(payload)),
    ).lastrowid


class WidgetAdapter:
    def __init__(self, quotes, html, inquiries=None):
        self.quotes = quotes
        self.html = html
        self.inquiries = inquiries

    def state(self, db, quote_id, revision, selection, number, now):
        expiry = None
        breakdown = calculate(self.quotes.terms, selection)
        freshness = "current"
        if revision is not None:
            saved = db.execute(
                "SELECT expires_at,breakdown,schema_version,price_version FROM quote_revisions "
                "WHERE quote_id=? AND revision=?",
                (quote_id, revision),
            ).fetchone()
            expiry = saved["expires_at"]
            breakdown = json.loads(saved["breakdown"])
            if (saved["schema_version"], saved["price_version"]) != self.quotes.version:
                freshness = "reprice_required"
            elif breakdown["tot"] is None:
                freshness = "not_priced"
            elif expiry <= now:
                freshness = "expired"
        schema, version = self.quotes.version
        today = datetime.fromtimestamp(now, self.quotes.timezone).date()
        horizon = self.quotes.catalog["proposed_design_defaults"]["date_horizon_days"]
        return {
            "s": schema, "v": version, "u": number, "qid": str(quote_id), "qr": revision,
            "sel": selection, "exp": expiry, "status": "saved" if revision else "draft",
            "day": (today - date(1970, 1, 1)).days, "horizon": horizon, "slots": cottage_calendar(today, horizon),
            "terms": widget_terms(self.quotes.catalog), "price": freshness, "can_date": self.inquiries is not None, **breakdown,
        }

    def send(self, db, epoch, update_id, source, now):
        chat, quote_id, revision = source["chat_id"], source["quote_id"], source["observed_revision"]
        selection = json.loads(source["selection"])
        token = self.quotes.create_session(db, chat, quote_id, revision, selection)
        db.execute(
            "INSERT INTO widget_sessions(token,schema_version,price_version) VALUES(?,?,?)",
            (token, *self.quotes.version),
        )
        state = self.state(db, quote_id, revision, selection, 0, now)
        queue(db, epoch, update_id, "sendWidget", {
            "chat_id": chat, "html": self.html, "height": 0, "allow_queries": True,
            "chat_data": encode(state), "public_data": encode(widget_public_data()), "caption": "Спланируйте визит в «Гармонию»",
        }, quote_id, token)

    def handle(self, db, epoch, update_id, query, now):
        chat = query.get("chat") or {}
        actor = (query.get("from") or {}).get("id")
        if chat.get("type") != "private" or chat.get("id") != actor:
            return self.error("forbidden")
        row = db.execute(
            "SELECT s.*,w.state_revision,w.schema_version,w.price_version,"
            "q.current_revision,q.expires_at FROM sessions s JOIN widget_sessions w USING(token) "
            "JOIN quotes q ON q.id=s.quote_id WHERE s.chat_id=? AND s.message_id=? AND q.owner_id=?",
            (actor, query.get("message_id"), actor),
        ).fetchone()
        if row is None or row["expires_at"] <= now:
            return self.error("expired")
        raw = query.get("data")
        if not isinstance(raw, str) or len(raw.encode()) > 64 or (query.get("type") or {}).get("type") != "data":
            return self.error("invalid")
        booking = BOOKING.fullmatch(raw)
        if booking and (raw[1] == "2") == (booking.groups()[-1] is None):
            return self.booking(db, (epoch, update_id, now), row, actor, raw, booking)
        if raw.startswith(("bR", "bS")):
            return self.error("catalog_changed")
        match = REQUEST.fullmatch(raw)
        if not match:
            return self.error("invalid")
        schema, version, *values = match.groups()
        profile, guests, tub, treatment, recipients, action, expected = map(int, values[:-1])
        nonce = values[-1]
        selection = [profile, guests, tub, treatment, recipients]
        token, quote_id = row["token"], row["quote_id"]
        current = row["current_revision"]
        number = row["state_revision"]
        existing = db.execute(
            "SELECT request,answer FROM widget_operations WHERE token=? AND nonce=?", (token, nonce),
        ).fetchone()
        if existing and existing["request"] == raw:
            return existing["answer"]
        if action == 7:
            if not self.inquiries or existing:
                return self.error("unavailable" if not self.inquiries else "conflict")
            rows = self.inquiries.customer_requests(db, actor, now)
            history = "\n\n".join(self.inquiries.request_line(item) for item in rows[:3])
            answer = encode({"ok": 1, "history": history})
            if len(answer.encode()) > 1024:
                return self.error("unavailable")
            self.remember(db, token, nonce, raw, answer)
            return answer
        if ((int(schema), int(version)) != self.quotes.version
                or (row["schema_version"], row["price_version"]) != self.quotes.version):
            if not existing:
                quote = db.execute("SELECT * FROM quotes WHERE id=?", (quote_id,)).fetchone()
                _, replacement = self.quotes.current_screen(db, quote, now)
                source = db.execute("SELECT * FROM sessions WHERE token=?", (replacement,)).fetchone()
                self.send(db, epoch, update_id, source, now)
                db.execute("DELETE FROM sessions WHERE token=?", (replacement,))
                self.remember(db, token, nonce, raw, self.error("catalog_changed"))
            return self.error("catalog_changed")
        if existing or expected != number or row["observed_revision"] != current:
            if row["observed_revision"] != current:
                saved = db.execute(
                    "SELECT selection FROM quote_revisions WHERE quote_id=? AND revision=?",
                    (quote_id, current),
                ).fetchone()
                selection = json.loads(saved["selection"])
                number += 1
                self.advance(db, token, current, selection, number)
            else:
                selection = json.loads(row["selection"])
            state = self.state(db, quote_id, current, selection, number, now)
            return self.error("conflict" if existing else "stale", state)
        try:
            breakdown = calculate(self.quotes.terms, selection)
        except ValueError:
            return self.error("invalid")
        accepted_selection = json.loads(row["selection"])
        saved = self.state(db, quote_id, current, accepted_selection, number, now)
        next_step = "none"
        save = action == 1
        offer = None
        if action >= 4:
            if not self.inquiries and action != 6:
                return self.error("unavailable")
            if action == 4:
                result = self.inquiries.cottage(db, (epoch, update_id, now), actor, query["message_id"], token)
                if result:
                    return self.error("unavailable")
            if action == 5:
                self.inquiries.customer_list(db, (epoch, update_id, now), actor)
            if action == 6:
                if current is None or selection != accepted_selection:
                    return self.error("unavailable")
                queue(db, epoch, update_id, "sendMessage", {
                    "chat_id": actor, "text": self.quotes.share(db, quote_id, current),
                }, quote_id)
            answer = encode({"ok": 1, "state": saved, "next": "chat"})
            self.remember(db, token, nonce, raw, answer)
            return answer
        elif action == 2:
            if not self.inquiries or current is None or selection != accepted_selection:
                return self.error("unavailable")
            result = self.inquiries.begin(db, (epoch, update_id, now), actor, query["message_id"], token)
            if result:
                return self.error("unavailable")
            next_step = "chat"
        elif action == 3:
            proposal = db.execute(
                "SELECT * FROM widget_price_offers WHERE token=? AND state_revision=? "
                "AND quote_revision=?",
                (token, number, current),
            ).fetchone()
            if (not proposal or selection != accepted_selection
                    or json.loads(proposal["breakdown"]) != breakdown):
                return self.error("stale", saved)
            if proposal["expires_at"] <= now:
                offer = breakdown
            else:
                save = True
        elif action == 0:
            selection = accepted_selection
            breakdown = calculate(self.quotes.terms, selection)
            if saved["price"] == "reprice_required":
                if saved["lines"] != breakdown["lines"] or saved["tot"] != breakdown["tot"]:
                    offer = breakdown
                else:
                    save = True
            elif saved["price"] == "expired":
                save = True

        if save:
            visit_start = None
            if current is not None and selection == accepted_selection:
                visit_start = db.execute(
                    "SELECT visit_start FROM quote_revisions WHERE quote_id=? AND revision=?",
                    (quote_id, current),
                ).fetchone()["visit_start"]
            current = self.quotes.save(db, quote_id, current, selection, now, visit_start=visit_start)
        number += 1
        db.execute("DELETE FROM widget_price_offers WHERE token=?", (token,))
        if offer is not None:
            db.execute(
                "INSERT INTO widget_price_offers VALUES(?,?,?,?,?)",
                (token, number, current, now + 900, encode(offer)),
            )
        self.advance(db, token, current, selection, number)
        state = self.state(db, quote_id, current, selection, number, now)
        if offer is not None:
            state["offer"] = offer["tot"]
        answer = encode({"ok": 1, "state": state, "next": next_step})
        self.remember(db, token, nonce, raw, answer)
        queue(db, epoch, update_id, "editMessageWidgetData", {
            "chat_id": actor, "message_id": query["message_id"], "chat_data": encode(state),
        }, quote_id)
        return answer

    def booking(self, db, ctx, row, actor, raw, match):
        operation, nonce, expected, *fields = match.groups()
        token, revision = row["token"], row["current_revision"]
        key = operation + ":" + nonce
        existing = db.execute(
            "SELECT request,answer FROM widget_operations WHERE token=? AND nonce=?", (token, key),
        ).fetchone()
        if existing:
            if existing["request"] != raw:
                return self.error("conflict")
            if operation == "R":
                return encode(self.public_review(json.loads(existing["answer"])))
            return existing["answer"]
        if not self.inquiries:
            return self.error("unavailable")
        if (int(expected) != row["state_revision"] or revision != row["observed_revision"]
                or (row["schema_version"], row["price_version"]) != self.quotes.version):
            return self.error("stale")
        review = None
        if operation == "S":
            prepared = db.execute(
                "SELECT request,answer FROM widget_operations WHERE token=? AND nonce=?",
                (token, "R:" + nonce),
            ).fetchone()
            if not prepared or prepared["request"] != raw[:2] + "R" + raw[3:]:
                return self.error("invalid")
            review = json.loads(prepared["answer"])
        fields = tuple(int(value) if value is not None else None for value in fields)
        try:
            result = self.inquiries.widget_visit(
                db, ctx, actor, row["quote_id"], revision, fields, review,
            )
        except ValueError as error:
            return encode({"ok": 0, "message": str(error)})
        if isinstance(result, str):
            return encode({"ok": 0, "message": result})
        if operation == "S" and fields[0]:
            quote_id = row["quote_id"]
            head = db.execute("SELECT current_revision FROM quotes WHERE id=?", (quote_id,)).fetchone()[0]
            source = self.inquiries.source(db, quote_id, head)
            selection = json.loads(source["selection"])
            number = row["state_revision"] + 1
            self.advance(db, token, head, selection, number)
            state = self.state(db, quote_id, head, selection, number, ctx[2])
            result["state"] = state
            queue(db, ctx[0], ctx[1], "editMessageWidgetData", {
                "chat_id": actor, "message_id": row["message_id"], "chat_data": encode(state),
            }, quote_id)
        public = encode(self.public_review(result)) if operation == "R" else encode(result)
        if len(public.encode()) > 1024:
            return self.error("unavailable")
        self.remember(db, token, key, raw, encode(result))
        return public

    @staticmethod
    def public_review(result):
        return {key: result[key] for key in ("ok", "review")}

    @staticmethod
    def remember(db, token, nonce, raw, answer):
        db.execute("INSERT INTO widget_operations VALUES(?,?,?,?)", (token, nonce, raw, answer))

    @staticmethod
    def advance(db, token, revision, selection, number):
        db.execute(
            "UPDATE sessions SET observed_revision=?,selection=? WHERE token=?",
            (revision, encode(selection), token),
        )
        db.execute("UPDATE widget_sessions SET state_revision=? WHERE token=?", (number, token))

    @staticmethod
    def error(code, state=None):
        return encode({"ok": 0, "code": code, "state": state})
