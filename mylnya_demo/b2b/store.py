"""Tenant-scoped PostgreSQL operations."""
import hashlib
import secrets
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
from psycopg.errors import ExclusionViolation
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .domain import UTC, WINDOW, Occupied, Stale, compact, local_hour, quote

HOLD = timedelta(minutes=10)
ACTIVE = """status IN ('held','pending','confirmed','prepaid','blocked')
            AND (status <> 'held' OR hold_expires_at > now())"""


class Gone(Exception):
    pass


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Store:
    def __init__(self, dsn, tenant_id):
        self.dsn = dsn.replace("postgresql+psycopg://", "postgresql://", 1)
        self.tenant_id = tenant_id

    def connect(self):
        return psycopg.connect(self.dsn, row_factory=dict_row, options="-c timezone=UTC", connect_timeout=5)

    def tenant(self, db):
        row = db.execute("SELECT * FROM tenants WHERE id=%s", (self.tenant_id,)).fetchone()
        if row is None:
            raise LookupError("Unknown tenant")
        return row

    def _expire(self, db, resource=None):
        db.execute("""UPDATE bookings SET status='expired',confirm_token_hash=NULL,updated_at=clock_timestamp()
                      WHERE tenant_id=%s AND status='held' AND hold_expires_at<=clock_timestamp()"""
                   + (" AND resource_id=%s" if resource is not None else ""),
                   (self.tenant_id, resource) if resource is not None else (self.tenant_id,))

    def expire(self):
        with self.connect() as db:
            self._expire(db)

    def hold(self, actor, request):
        raw = secrets.token_urlsafe(24)
        try:
            with self.connect() as db:
                tenant = self.tenant(db)
                visit = quote(tenant, request, datetime.now(UTC))
                resource = visit["resource"]["id"]
                # Concurrent GiST checks can deadlock. Serialize writers for one resource;
                # the exclusion constraint still protects every caller and write path.
                db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                           (compact([self.tenant_id, resource]),))
                now = datetime.now(UTC)
                if visit["start"] <= now:
                    raise Stale
                self._expire(db, resource)
                existing = db.execute("""
                    SELECT id FROM bookings WHERE tenant_id=%s AND telegram_id=%s AND resource_id=%s
                    AND start_at=%s AND end_at=%s AND status='held' FOR UPDATE
                """, (self.tenant_id, actor, resource, visit["start"], visit["end"])).fetchone()
                expiry = now + HOLD
                details = (visit["resource"]["name"], visit["resource"]["format"],
                           visit["buffer_end"], request.guests, Jsonb(visit["options"]), Jsonb(visit["promos"]),
                           visit["total"], visit["prepay"], expiry, token_hash(raw), expiry)
                if existing:
                    db.execute("""
                        UPDATE bookings SET resource_name=%s,format_name=%s,buffer_end_at=%s,
                        guests_count=%s,options_json=%s,applied_promos_json=%s,
                        total_amount=%s,prepay_amount=%s,hold_expires_at=%s,confirm_token_hash=%s,
                        confirm_token_expires_at=%s,updated_at=clock_timestamp() WHERE tenant_id=%s AND id=%s
                    """, (*details, self.tenant_id, existing["id"]))
                else:
                    db.execute("""
                        INSERT INTO bookings (tenant_id,telegram_id,resource_id,start_at,end_at,status,
                        resource_name,format_name,buffer_end_at,guests_count,options_json,applied_promos_json,total_amount,prepay_amount,
                        hold_expires_at,confirm_token_hash,confirm_token_expires_at)
                        VALUES (%s,%s,%s,%s,%s,'held',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    """, (self.tenant_id, actor, resource, visit["start"], visit["end"], *details))
        except ExclusionViolation as exc:
            raise Occupied from exc
        return raw

    def _form_row(self, db, token, *, lock=False):
        query = """SELECT * FROM bookings WHERE tenant_id=%s AND confirm_token_hash=%s"""
        row = db.execute(query + (" FOR UPDATE" if lock else ""), (self.tenant_id, token_hash(token))).fetchone()
        now = datetime.now(UTC)
        if row is None or row["status"] != "held" or min(row["hold_expires_at"], row["confirm_token_expires_at"]) <= now:
            raise Gone
        return row

    def form(self, token):
        with self.connect() as db:
            return self.tenant(db), self._form_row(db, token)

    def confirm(self, token, name, phone, expected_documents):
        with self.connect() as db:
            tenant = db.execute("SELECT * FROM tenants WHERE id=%s FOR NO KEY UPDATE", (self.tenant_id,)).fetchone()
            if tenant is None or documents(tenant) != expected_documents:
                raise Gone
            row = self._form_row(db, token, lock=True)
            if row["start_at"] <= datetime.now(UTC):
                raise Gone
            customer_id = db.execute("""
                INSERT INTO customers (tenant_id,phone,name,telegram_id) VALUES (%s,%s,%s,%s)
                ON CONFLICT (tenant_id,phone) DO UPDATE SET name=EXCLUDED.name,telegram_id=EXCLUDED.telegram_id
                RETURNING id
            """, (self.tenant_id, phone, name, row["telegram_id"])).fetchone()["id"]
            number = db.execute("""
                UPDATE tenants SET next_public_number=next_public_number+1 WHERE id=%s RETURNING next_public_number-1 AS number
            """, (self.tenant_id,)).fetchone()["number"]
            row = db.execute("""
                UPDATE bookings SET status='pending',revision=1,customer_id=%s,public_number=%s,
                consent_accepted_at=clock_timestamp(),rules_accepted_at=clock_timestamp(),policy_version=%s,
                policy_url=%s,rules_url=%s,confirm_token_hash=NULL,confirm_token_expires_at=NULL,
                hold_expires_at=NULL,updated_at=clock_timestamp() WHERE tenant_id=%s AND id=%s RETURNING *
            """, (customer_id, number, tenant["policy_version"], tenant["privacy_policy_url"],
                  tenant["rules_url"], self.tenant_id, row["id"])).fetchone()
            self._event(db, tenant, row, "booking.created")
        return tenant, row

    def change_status(self, actor, booking_id, status):
        if status not in ("confirmed", "cancelled"):
            raise ValueError("Unsupported booking action")
        with self.connect() as db:
            tenant = self.tenant(db)
            if actor != tenant["admin_chat_id"]:
                return None
            row = db.execute("""
                UPDATE bookings SET status=%s,revision=revision+1,updated_at=clock_timestamp()
                WHERE tenant_id=%s AND id=%s AND (status='pending' OR (status='confirmed' AND %s='cancelled'))
                RETURNING *
            """, (status, self.tenant_id, booking_id, status)).fetchone()
            if row:
                self._event(db, tenant, row, "booking.cancelled" if status == "cancelled" else "booking.status_changed")
            return row

    def _event(self, db, tenant, row, event_type):
        if not tenant["webhook_url"]:
            return
        event_id = uuid4()
        data = {"booking_id": str(row["id"]), "public_number": row["public_number"], "revision": row["revision"],
                "resource_id": row["resource_id"], "format": row["format_name"], "start_at": row["start_at"].isoformat(),
                "end_at": row["end_at"].isoformat(), "status": row["status"],
                "guests_count": row["guests_count"], "total_amount": row["total_amount"],
                "prepay_amount": row["prepay_amount"], "currency": "RUB",
                "options": row["options_json"], "promos": row["applied_promos_json"]}
        payload = {"schema_version": 1, "event_id": str(event_id), "event_type": event_type,
                   "tenant_id": self.tenant_id, "occurred_at": row["updated_at"].isoformat(), "data": data}
        db.execute("""
            INSERT INTO webhook_outbox (id,tenant_id,booking_number,event_type,payload_json) VALUES (%s,%s,%s,%s,%s)
        """, (event_id, self.tenant_id, row["public_number"], event_type, Jsonb(payload)))

    def contacts(self, booking_id):
        with self.connect() as db:
            return db.execute("""
                SELECT b.public_number,c.name,c.phone FROM bookings b JOIN customers c
                ON c.tenant_id=b.tenant_id AND c.id=b.customer_id WHERE b.tenant_id=%s AND b.id=%s
            """, (self.tenant_id, booking_id)).fetchone()

    def busy(self, db, start, end):
        return db.execute(f"""
            SELECT resource_id,start_at,end_at,buffer_end_at,status,hold_expires_at FROM bookings
            WHERE tenant_id=%s AND start_at<%s AND buffer_end_at>%s AND {ACTIVE}
            ORDER BY resource_id,start_at
        """, (self.tenant_id, end, start)).fetchall()

    def widget_data(self, request=None):
        with self.connect() as db:
            tenant = self.tenant(db)
            zone = ZoneInfo(tenant["timezone"])
            today = datetime.now(zone).date()
            if request and (request.day < today or request.version != tenant["config_version"]):
                raise Stale
            day = request.day if request else today
            config = tenant["config_json"]
            h0, hc = config["h0"], config["hc"]
            rows = self.busy(db, local_hour(day, h0, zone),
                             local_hour(day + timedelta(days=WINDOW - 1), h0 + hc, zone))
        masks = {str(index): [] for index in range(len(config["resources"]))}
        now = datetime.now(UTC)
        for offset in range(WINDOW):
            date = day + timedelta(days=offset)
            for index, resource in enumerate(config["resources"]):
                mask = 0
                for bit in range(hc):
                    start = local_hour(date, h0 + bit, zone).astimezone(UTC)
                    end = local_hour(date, h0 + bit + 1, zone).astimezone(UTC)
                    if start <= now or any(
                        row["resource_id"] == resource["id"] and row["start_at"] < end and start < row["buffer_end_at"]
                        for row in rows
                    ):
                        mask |= 1 << bit
                masks[str(index)].append(f"{mask:04x}")
        return tenant, {"v": tenant["config_version"], "tz": tenant["timezone"], "d0": day.isoformat(),
                        "h0": h0, "hc": hc, "m": masks}

    def slots(self, day):
        with self.connect() as db:
            tenant = self.tenant(db)
            config, zone = tenant["config_json"], ZoneInfo(tenant["timezone"])
            start = local_hour(day, config["h0"], zone)
            end = local_hour(day, config["h0"] + config["hc"], zone)
            rows = self.busy(db, start, end)

        def time(value):
            return value.astimezone(zone).isoformat()

        busy = []
        for row in rows:
            def add(first, last, kind):
                if first < last:
                    item = {"resource_id": row["resource_id"], "start": time(first), "end": time(last), "type": kind}
                    if row["status"] == "held":
                        item["expires_at"] = time(row["hold_expires_at"])
                    busy.append(item)

            kind = {"held": "hold", "blocked": "cleaning"}.get(row["status"], "booked")
            add(max(start, row["start_at"]), min(end, row["end_at"]), kind)
            add(max(start, row["end_at"]), min(end, row["buffer_end_at"]), "cleaning")
        return {"timezone": tenant["timezone"], "work_hours": {"start": time(start), "end": time(end)}, "busy": busy}


def documents(tenant):
    return tuple(tenant[key] for key in ("legal_name", "policy_version", "privacy_policy_url", "rules_url"))
