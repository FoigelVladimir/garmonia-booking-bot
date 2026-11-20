import json
import re
from datetime import date, datetime

from garmonia_demo.build_widget import widget_chat_state, widget_public_data, widget_terms
from garmonia_demo.domain.pricing import BATH_RULES_TEXT, calculate, cottage_calendar
from garmonia_demo.domain.visit import VisitDraft
from garmonia_demo.storage.repository import encode


VISIT_PREFIX = r"([A-Za-z0-9]{1,8})\|([0-9]{1,9})"
COUNTER = r"\|(-?[0-9]{1,2})"
DAY = r"\|(-?[0-9]{1,5})"
VISIT_FIELDS = DAY + COUNTER * 5 + DAY + COUNTER * 2
PACKED_VISIT = re.compile(r"b5([RSDCHNP])" + VISIT_PREFIX + VISIT_FIELDS + r"\|([0-9]{1,5})", re.ASCII)


def unpack_visit(fields):
    # Bit layout, from least significant: mode (2), options (3),
    # discount (2), long stay (1), hours minus three (3).
    *values, bits = fields
    return (bits & 3, *values, (bits >> 2) & 7, (bits >> 5) & 3,
            (bits >> 7) & 1, ((bits >> 8) & 7) + 3)


def queue(db, epoch, update_id, method, payload, quote_id, token=None):
    return db.execute(
        "INSERT INTO delivery_jobs(epoch,update_id,quote_id,session_token,method,payload) "
        "VALUES(?,?,?,?,?,?)",
        (epoch, update_id, quote_id, token, method, encode(payload)),
    ).lastrowid


class WidgetAdapter:
    def __init__(self, quotes, html, inquiries):
        self.quotes = quotes
        self.html = html
        self.inquiries = inquiries

    def state(self, db, quote_id, revision, selection, number, now):
        expiry = None
        breakdown = calculate(self.quotes.terms, selection)
        freshness = "current"
        draft = VisitDraft.initial(now, self.quotes.timezone, selection).vector()
        full = False
        if revision is not None:
            saved = db.execute(
                "SELECT expires_at,breakdown,schema_version,price_version,visit_draft,visit_start FROM quote_revisions "
                "WHERE quote_id=? AND revision=?",
                (quote_id, revision),
            ).fetchone()
            expiry = saved["expires_at"]
            breakdown = json.loads(saved["breakdown"])
            if saved["visit_draft"]:
                draft = json.loads(saved["visit_draft"])["d"]
                full = True
            elif saved["visit_start"]:
                start = datetime.fromisoformat(saved["visit_start"])
                draft[1] = (start.date() - date(1970, 1, 1)).days
                draft[2] = start.hour * 2 + start.minute // 30
            if (saved["schema_version"], saved["price_version"]) != self.quotes.version:
                freshness = "reprice_required"
            elif breakdown["tot"] is None:
                freshness = "not_priced"
            elif expiry <= now:
                freshness = "expired"
        schema, version = self.quotes.version
        today = datetime.fromtimestamp(now, self.quotes.timezone).date()
        horizon = self.quotes.catalog["proposed_design_defaults"]["date_horizon_days"]
        day = VisitDraft.day_number(today)
        sanitized = VisitDraft.sanitize(draft, day, horizon).vector()
        changed = sanitized != [*draft, 3][:14]
        breakdown = {**breakdown, "lines": [None if value is None else max(0, value) for value in breakdown["lines"]]}
        for key in ("tot", "pp", "rem"):
            if breakdown[key] is not None:
                breakdown[key] = max(0, breakdown[key])
        owner = db.execute("SELECT owner_id FROM quotes WHERE id=?", (quote_id,)).fetchone()[0]
        return {
            "s": schema, "v": version, "u": number, "qid": str(quote_id), "qr": revision,
            "sel": selection, "exp": expiry, "status": "saved" if revision else "draft",
            "day": day, "horizon": horizon, "slots": cottage_calendar(today, horizon),
            "d": sanitized, "full": full and not changed, "sent": None,
            "ac": self.inquiries.active_count(db, int(owner), now),
            "price": freshness, "can_date": True, **breakdown,
        }

    def chat_data(self, state):
        return encode(widget_chat_state(state, self.quotes.catalog))

    def send(self, db, epoch, update_id, source, now, *, draft=None, page=None):
        chat, quote_id, revision = source["chat_id"], source["quote_id"], source["observed_revision"]
        selection = json.loads(source["selection"])
        token = self.quotes.create_session(db, chat, quote_id, revision, selection)
        db.execute(
            "INSERT INTO widget_sessions(token,schema_version,price_version) VALUES(?,?,?)",
            (token, *self.quotes.version),
        )
        state = self.state(db, quote_id, revision, selection, 0, now)
        if draft is not None:
            draft = VisitDraft.sanitize(draft, state["day"], state["horizon"]).vector()
            if state["d"] != draft:
                state.update(d=draft, full=False)
        if page is not None:
            state["p"] = page
        queue(db, epoch, update_id, "sendWidget", {
            "chat_id": chat, "html": self.html, "height": 588, "allow_queries": True,
            "chat_data": self.chat_data(state), "public_data": encode(widget_public_data(self.quotes.catalog)),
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
        visit = PACKED_VISIT.fullmatch(raw)
        if not visit:
            return self.error("invalid")
        return self.booking(db, (epoch, update_id, now), row, actor, raw, visit)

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
            if operation in ("R", "P", "C", "H"):
                saved = json.loads(existing["answer"])
                if operation == "R" and "review" in saved:
                    return encode(self.public_review(saved))
                if operation in ("P", "C", "H") and "draft" in saved:
                    return encode({key: saved[key] for key in ("ok", "ac") if key in saved})
            return existing["answer"]
        if (row["schema_version"], row["price_version"]) != self.quotes.version:
            quote = db.execute("SELECT * FROM quotes WHERE id=?", (row["quote_id"],)).fetchone()
            self.send(db, ctx[0], ctx[1], self.quotes.source(db, quote), ctx[2])
            answer = self.error("catalog_changed")
            self.remember(db, token, key, raw, answer)
            return answer
        if operation not in ("P", "H") and (int(expected) != row["state_revision"] or revision != row["observed_revision"]):
            source = db.execute("SELECT selection FROM quote_revisions WHERE quote_id=? AND revision=?", (row["quote_id"], revision)).fetchone()
            selection = json.loads(source["selection"]) if source else [0, 5, 0, 0, 0]
            number = row["state_revision"] + 1
            self.advance(db, token, revision, selection, number)
            return self.error("stale", self.state(db, row["quote_id"], revision, selection, number, ctx[2]))
        review = None
        if operation == "S":
            prepared = db.execute(
                "SELECT request,answer FROM widget_operations WHERE token=? AND nonce=?",
                (token, "R:" + nonce),
            ).fetchone()
            if not prepared or prepared["request"] != raw[:2] + "R" + raw[3:]:
                return self.error("invalid")
            review = json.loads(prepared["answer"])
        fields = tuple(map(int, fields))
        bits = fields[-1]
        caller_page = (bits >> 11) & 15
        if bits > 32767 or (caller_page & 3) == 3:
            return self.error("invalid")
        try:
            today = datetime.fromtimestamp(ctx[2], self.quotes.timezone).date()
            horizon = self.quotes.catalog["proposed_design_defaults"]["date_horizon_days"]
            visit = VisitDraft.sanitize(unpack_visit(fields), VisitDraft.day_number(today), horizon)
            draft = visit.vector()
            if operation == "P":
                queue(db, ctx[0], ctx[1], "sendMessage", {
                    "chat_id": actor, "text": BATH_RULES_TEXT,
                    "reply_markup": {"inline_keyboard": [[{"text": "Вернуться к виджету",
                        "callback_data": f"q:{token}:return_widget:{nonce}"}]]},
                }, row["quote_id"])
                self.remember(db, token, key, raw, encode({"ok": 1, "draft": draft, "page": caller_page}))
                return encode({"ok": 1})
            if operation in ("C", "H", "N"):
                quote_id = row["quote_id"]
                number = row["state_revision"]
                if operation == "C":
                    saved = db.execute("SELECT visit_draft FROM quote_revisions WHERE quote_id=? AND revision=?", (quote_id, revision)).fetchone()
                    if not saved or not saved[0] or [*json.loads(saved[0])["d"], 3][:14] != draft:
                        return self.error("unsaved")
                    queue(db, ctx[0], ctx[1], "sendMessage", {
                        "chat_id": actor, "text": self.quotes.share(db, quote_id, revision),
                        "reply_markup": {"inline_keyboard": [[{"text": "Вернуться к виджету", "callback_data": f"q:{token}:return_widget:{nonce}"}]]},
                    }, quote_id)
                    selection = json.loads(row["selection"]) if revision else [0, 5, 0, 0, 0]
                    state = self.state(db, quote_id, revision, selection, number, ctx[2])
                    state["p"] = caller_page
                    answer = encode({"ok": 1, "state": state})
                    self.remember(db, token, key, raw, encode({"ok": 1, "draft": draft, "page": caller_page}))
                    return answer
                if operation == "H":
                    back = f"q:{token}:return_widget:{nonce}"
                    self.inquiries.customer_list(db, ctx, actor, return_to=back)
                    count = self.inquiries.active_count(db, actor, ctx[2])
                    self.remember(db, token, key, raw, encode({
                        "ok": 1, "draft": draft, "page": caller_page, "ac": count,
                    }))
                    return encode({"ok": 1, "ac": count})
                if operation == "N":
                    quote_id = self.quotes.create(db, actor, ctx[2])
                    revision = None
                    db.execute("DELETE FROM widget_operations WHERE token=?", (token,))
                    db.execute("UPDATE sessions SET quote_id=?,observed_revision=NULL WHERE token=?", (quote_id, token))
                    number += 1
                    self.advance(db, token, None, [0, 5, 0, 0, 0], number)
                selection = json.loads(row["selection"]) if revision else [0, 5, 0, 0, 0]
                answer = encode({"ok": 1, "state": self.state(db, quote_id, revision, selection, number, ctx[2])})
                self.remember(db, token, key, raw, answer)
                if operation == "N":
                    queue(db, ctx[0], ctx[1], "editMessageWidgetData", {"chat_id": actor,"message_id": row["message_id"],"chat_data": self.chat_data(json.loads(answer)["state"])}, quote_id)
                return answer
            fields = visit.booking_fields()
            result = self.inquiries.widget_visit(
                db, ctx, actor, row["quote_id"], revision, fields, review,
                draft=draft, save_only=operation == "D",
            )
        except ValueError as error:
            return encode({"ok": 0, "message": str(error)})
        if isinstance(result, str):
            return encode({"ok": 0, "message": result})
        if operation in ("D", "S"):
            quote_id = row["quote_id"]
            head = db.execute("SELECT current_revision FROM quotes WHERE id=?", (quote_id,)).fetchone()[0]
            source = self.inquiries.source(db, quote_id, head)
            selection = json.loads(source["selection"])
            number = row["state_revision"] + 1
            self.advance(db, token, head, selection, number)
            state = self.state(db, quote_id, head, selection, number, ctx[2])
            result["state"] = state
            queue(db, ctx[0], ctx[1], "editMessageWidgetData", {
                "chat_id": actor, "message_id": row["message_id"], "chat_data": self.chat_data(state),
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
