"""PostgreSQL source of truth for bookings and resource allocations."""
import hashlib
import re
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
from psycopg.errors import ExclusionViolation
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .domain import Conflict, Gone, format_amount, joint_times, visit_type

QUOTA = 3
RUSSIAN_UPPER = "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ"
RUSSIAN_LOWER = RUSSIAN_UPPER.lower()

CUSTOMER_FIELDS = """
    c.id, c.phone, c.name, c.status, c.admin_note, c.name_locked_by_admin, c.updated_at,
    stats.visits_count, stats.avg_check, stats.last_visit_at
"""
CUSTOMER_STATS = """
    JOIN tenants t ON t.id=c.tenant_id
    CROSS JOIN LATERAL (
        SELECT count(*) AS visits_count, round(avg(b.total_amount))::bigint AS avg_check,
               max(coalesce(b.start_at,b.visit_day::timestamp AT TIME ZONE t.timezone)) AS last_visit_at,
               max(coalesce(b.start_at,b.visit_day::timestamp AT TIME ZONE t.timezone))
                   FILTER (WHERE b.status='confirmed') AS last_confirmed_at
        FROM bookings b WHERE b.tenant_id=c.tenant_id AND b.customer_id=c.id
            AND b.status IN ('confirmed','manual')
    ) stats
"""
BOOKING_CUSTOMER_META = """
    c.status AS customer_status, left(c.admin_note,160) AS customer_note_preview,
    (SELECT count(*) FROM bookings v WHERE v.tenant_id=c.tenant_id AND v.customer_id=c.id
        AND v.status IN ('confirmed','manual')) AS customer_visits_count
"""


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def literal_like(value):
    return "%" + value.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


BOOKING_ORDERS = {
    "visit_asc": "start_at ASC NULLS LAST, pending_at ASC NULLS LAST, public_number DESC",
    "created_desc": "created_at DESC, public_number DESC",
    "price_desc": "total_amount DESC NULLS LAST, public_number DESC",
    "price_asc": "total_amount ASC NULLS LAST, public_number DESC",
}
CUSTOMER_ORDERS = {
    "last_visit_desc": "stats.last_confirmed_at DESC NULLS LAST, c.created_at DESC",
    "visits_desc": "stats.visits_count DESC NULLS LAST, stats.avg_check DESC NULLS LAST",
    "avg_check_desc": "stats.avg_check DESC NULLS LAST, stats.visits_count DESC",
}


def documents(tenant):
    return tuple(tenant[key] for key in ("legal_name", "policy_version", "privacy_policy_url", "rules_url"))


class Store:
    def __init__(self, dsn, tenant_id, *, statement_timeout_ms=None):
        self.dsn = dsn.replace("postgresql+psycopg://", "postgresql://", 1)
        self.tenant_id = tenant_id
        self.options = "-c timezone=UTC"
        if statement_timeout_ms is not None:
            self.options += f" -c statement_timeout={int(statement_timeout_ms)}"

    def connect(self):
        return psycopg.connect(self.dsn, row_factory=dict_row, options=self.options, connect_timeout=5)

    def tenant(self, db):
        row = db.execute("SELECT * FROM tenants WHERE id=%s", (self.tenant_id,)).fetchone()
        if row is None:
            raise LookupError("Unknown tenant")
        return row

    def get_tenant(self):
        with self.connect() as db:
            return self.tenant(db)

    @contextmanager
    def transaction(self):
        try:
            with self.connect() as db:
                # All booking writers use a short, tenant-scoped lock. GiST enforces the invariant independently.
                db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (self.tenant_id,))
                tenant = self.tenant(db)
                self._expire(db)
                yield db, tenant
        except ExclusionViolation as error:
            raise Conflict("Это время занято. Выберите другое окно.") from error

    def expire(self):
        with self.transaction():
            pass

    def _expire(self, db):
        rows = db.execute("""
            UPDATE bookings SET status='expired',confirm_token_hash=NULL,confirm_token_expires_at=NULL
            WHERE tenant_id=%s AND status IN ('held','draft') AND hold_expires_at<=clock_timestamp() RETURNING id
        """, (self.tenant_id,)).fetchall()
        for row in rows:
            self._deactivate(db, row["id"])
            self._audit(db, row["id"], "system", "expired", "Срок резерва истёк")

    def _deactivate(self, db, booking_id):
        db.execute("UPDATE resource_allocations SET is_active=false WHERE tenant_id=%s AND booking_id=%s AND is_active",
                   (self.tenant_id, booking_id))

    def _row(self, db, booking_id):
        return db.execute("SELECT * FROM bookings WHERE tenant_id=%s AND id=%s FOR UPDATE",
                          (self.tenant_id, booking_id)).fetchone()

    def _intervals(self, tenant, allocations):
        resources = tenant["config_json"].get("resources", {})
        result = []
        for a in allocations:
            if not a.start.tzinfo or not a.end.tzinfo or not a.start < a.end:
                raise ValueError("Проверьте интервал визита.")
            buffer = resources.get(a.resource, {}).get("buffer_minutes", 30 if a.resource == "bath" else 0)
            result.append({"resource": a.resource, "start": a.start.isoformat(), "end": a.end.isoformat(),
                           "buffer_end": (a.end + timedelta(minutes=buffer)).isoformat()})
        return result

    @staticmethod
    def _check_visit_resources(draft):
        required = {"bath": {"bath"}, "cottage": {"cottage"}, "both": {"bath", "cottage"}}
        resources = {item.resource for item in draft.allocations}
        if required.get(draft.service) != resources or len(resources) != len(draft.allocations):
            raise ValueError("Укажите интервалы всех ресурсов визита.")

    def _allocate(self, db, booking_id, resources, previous=None):
        conflicts = []
        for resource in resources:
            if db.execute("""
                SELECT 1 FROM resource_allocations
                WHERE tenant_id=%s AND resource_id=%s AND is_active
                  AND (booking_id IS NULL OR (booking_id<>%s AND booking_id IS DISTINCT FROM %s))
                  AND tstzrange(start_at,buffer_end_at,'[)') && tstzrange(%s,%s,'[)')
                LIMIT 1
            """, (self.tenant_id, resource["resource"], booking_id, previous["id"] if previous else None,
                  datetime.fromisoformat(resource["start"]), datetime.fromisoformat(resource["buffer_end"]))).fetchone():
                conflicts.append(resource)
        if conflicts:
            raise self._resource_conflict(conflicts)
        for resource in resources:
            start, end, buffered = (datetime.fromisoformat(resource[key]) for key in ("start", "end", "buffer_end"))
            parts = [(start, buffered)]
            if previous:
                # The previous booking protects its own interval until confirmation.
                for old in previous["resources"]:
                    if old["resource"] != resource["resource"]:
                        continue
                    old_start = datetime.fromisoformat(old["start"])
                    old_end = datetime.fromisoformat(old["buffer_end"])
                    parts = [(left, right) for a, b in parts for left, right in
                             ((a, min(b, old_start)), (max(a, old_end), b)) if left < right]
            for left, right in parts:
                try:
                    db.execute("""
                        INSERT INTO resource_allocations(tenant_id,booking_id,resource_id,start_at,end_at,buffer_end_at)
                        VALUES (%s,%s,%s,%s,%s,%s)
                    """, (self.tenant_id, booking_id, resource["resource"], left,
                          min(end, right) if left < end else right, right))
                except ExclusionViolation as error:
                    raise self._resource_conflict([resource]) from error

    @staticmethod
    def _resource_conflict(resources):
        labels, keys = [], []
        for item in resources:
            if item["resource"] == "cottage":
                keys.append("cottage")
                labels.append("Коттедж занят на выбранные ночи.")
            else:
                keys.append("bathhouse")
                start, end = (datetime.fromisoformat(item[key]) for key in ("start", "end"))
                labels.append(f"Баня занята {start:%d.%m %H:%M} – {end:%d.%m %H:%M} с учётом уборки.")
        return Conflict(" ".join(labels), tuple(keys))

    def _active(self, db, actor):
        return db.execute("""
            SELECT * FROM bookings WHERE tenant_id=%s AND telegram_id=%s AND status IN ('pending','confirmed')
            AND (end_at IS NULL OR end_at>now()) ORDER BY created_at,id
        """, (self.tenant_id, actor)).fetchall()

    @staticmethod
    def _quota_count(active):
        active_ids = {row["id"] for row in active}
        superseding = {row["replaces_booking_id"] for row in active if row["replaces_booking_id"] in active_ids}
        return len(active_ids) - len(superseding)

    def active_count(self, actor):
        with self.connect() as db:
            return self._quota_count(self._active(db, actor))

    def start(self, actor, draft, *, source_key=None):
        self._check_visit_resources(draft)
        with self.transaction() as (db, tenant):
            now = datetime.now(UTC)
            if draft.start is not None and draft.start <= now:
                raise ValueError("Время визита уже прошло. Выберите другое время.")
            current = db.execute("""
                SELECT * FROM bookings WHERE tenant_id=%s AND telegram_id=%s AND status IN ('held','draft')
            """, (self.tenant_id, actor)).fetchone()
            if source_key:
                replay = db.execute("SELECT * FROM bookings WHERE tenant_id=%s AND source_key=%s",
                                    (self.tenant_id, source_key)).fetchone()
                if replay and replay["status"] not in ("held", "draft"):
                    return replay
            active = self._active(db, actor)
            previous = next((row for row in reversed(active) if row["visit_day"] == draft.day
                             and row["service"] == draft.service), None)
            if self._quota_count(active) >= QUOTA and not previous:
                raise ValueError("У вас уже три активные заявки. Сначала отмените одну из них.")
            if previous and (any(row["id"] == previous["replaces_booking_id"] for row in active)
                     or any(row["replaces_booking_id"] == previous["id"] for row in active)):
                raise ValueError("Запрос на изменение уже ждёт подтверждения администратора.")
            resources = self._intervals(tenant, draft.allocations)
            status = "held"
            expires = now + timedelta(minutes=tenant["config_json"].get("hold_ttl_minutes", 10))
            params = (draft.service, draft.day, draft.summary, draft.total, draft.advance, draft.start, draft.end,
                      Jsonb(resources), previous["id"] if previous else None, expires, source_key)
            if current and current["status"] == status and current["resources"] == resources and current["visit_day"] == draft.day:
                return db.execute("""
                    UPDATE bookings SET service=%s,visit_day=%s,summary=%s,total_amount=%s,prepay_amount=%s,
                    start_at=%s,end_at=%s,resources=%s,replaces_booking_id=%s,hold_expires_at=%s,
                    source_key=coalesce(%s,source_key),confirm_token_expires_at=%s,updated_at=clock_timestamp() WHERE tenant_id=%s AND id=%s RETURNING *
                """, (*params, expires, self.tenant_id, current["id"])).fetchone()
            if current:
                self._close(db, current, "expired")
                self._audit(db, current["id"], "system", "expired", "Резерв заменён новым")
            row = db.execute("""
                INSERT INTO bookings(tenant_id,telegram_id,status,service,visit_day,summary,total_amount,prepay_amount,
                   start_at,end_at,resources,replaces_booking_id,hold_expires_at,source_key)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
            """, (self.tenant_id, actor, status, *params)).fetchone()
            self._allocate(db, row["id"], resources, previous)
            return row

    def issue_link(self, actor, booking_id):
        with self.transaction() as (db, _):
            row = self._row(db, booking_id)
            if not row or row["telegram_id"] != actor or row["status"] not in ("held", "draft"):
                return None, row
            raw = secrets.token_urlsafe(24)
            db.execute("UPDATE bookings SET confirm_token_hash=%s,confirm_token_expires_at=hold_expires_at WHERE tenant_id=%s AND id=%s",
                       (token_hash(raw), self.tenant_id, booking_id))
            return raw, row

    def _form_row(self, db, token, lock=False):
        sql = """SELECT * FROM bookings WHERE tenant_id=%s AND confirm_token_hash=%s
                 AND status IN ('held','draft') AND hold_expires_at>clock_timestamp()
                 AND confirm_token_expires_at>clock_timestamp()"""
        row = db.execute(sql + (" FOR UPDATE" if lock else ""), (self.tenant_id, token_hash(token))).fetchone()
        if not row or row["start_at"] and row["start_at"] <= datetime.now(UTC):
            raise Gone
        return row

    def form(self, token):
        with self.connect() as db:
            return self.tenant(db), self._form_row(db, token)

    def confirm(self, token, name, phone, expected_documents):
        with self.transaction() as (db, tenant):
            if documents(tenant) != expected_documents:
                raise Gone
            row = self._form_row(db, token, True)
            customer = self._customer(db, name, phone, row["telegram_id"])
            number = self._number(db)
            if tenant["config_json"].get("same_date_replacement_policy", "on_confirm") == "on_form_submit":
                self._replace(db, tenant, row)
            row = db.execute("""
                UPDATE bookings SET status='pending',revision=1,customer_id=%s,public_number=%s,policy_version=%s,
                policy_url=%s,rules_url=%s,consent_accepted_at=clock_timestamp(),rules_accepted_at=clock_timestamp(),
                pending_at=clock_timestamp(),updated_at=clock_timestamp(),confirm_token_hash=NULL,confirm_token_expires_at=NULL
                WHERE tenant_id=%s AND id=%s RETURNING *
            """, (customer["id"], number, tenant["policy_version"], tenant["privacy_policy_url"], tenant["rules_url"],
                  self.tenant_id, row["id"])).fetchone()
            self._event(db, tenant, row, "booking.created", actor="guest")
            return tenant, row

    def _customer(self, db, name, phone, actor=None):
        return db.execute("""
            INSERT INTO customers(tenant_id,name,phone,telegram_id) VALUES (%s,%s,%s,%s)
            ON CONFLICT(tenant_id,phone) DO UPDATE
            SET name=CASE WHEN customers.name_locked_by_admin THEN customers.name ELSE EXCLUDED.name END,
                telegram_id=coalesce(EXCLUDED.telegram_id,customers.telegram_id), updated_at=now()
            RETURNING id,status
        """, (self.tenant_id, name, phone, actor)).fetchone()

    def _number(self, db):
        return db.execute("""
            UPDATE tenants SET next_public_number=next_public_number+1 WHERE id=%s RETURNING next_public_number-1 AS n
        """, (self.tenant_id,)).fetchone()["n"]

    def _close(self, db, row, status):
        self._deactivate(db, row["id"])
        return db.execute("""
            UPDATE bookings SET status=%s,confirm_token_hash=NULL,confirm_token_expires_at=NULL,revision=revision+1,updated_at=clock_timestamp()
            WHERE tenant_id=%s AND id=%s RETURNING *
        """, (status, self.tenant_id, row["id"])).fetchone()

    def _replace(self, db, tenant, row):
        old = self._row(db, row["replaces_booking_id"]) if row["replaces_booking_id"] else None
        if not old or old["status"] not in ("pending", "confirmed"):
            return
        ended = self._close(db, old, "cancelled")
        self._deactivate(db, row["id"])
        self._allocate(db, row["id"], row["resources"])
        self._event(db, tenant, ended, "booking.cancelled", actor="system")

    def change_status(self, booking_id, status, *, actor=None, admin=False):
        with self.transaction() as (db, tenant):
            row = self._row(db, booking_id)
            if not row or status not in ("confirmed", "rejected", "cancelled"):
                return None
            if not admin and (actor != row["telegram_id"] or row["status"] != "pending"):
                return None
            if status == "confirmed" and (not admin or row["status"] != "pending" or not row["resources"]
                                          or row["start_at"] <= datetime.now(UTC)):
                return None
            if status == "rejected" and (not admin or row["status"] != "pending"):
                return None
            if status == "cancelled" and row["status"] not in ("pending", "confirmed", "manual"):
                return None
            if status == "confirmed":
                self._replace(db, tenant, row)
                row = db.execute("""UPDATE bookings SET status='confirmed',revision=revision+1,updated_at=clock_timestamp()
                    WHERE tenant_id=%s AND id=%s RETURNING *""", (self.tenant_id, booking_id)).fetchone()
            else:
                row = self._close(db, row, status)
                self._protect_dependents(db, row)
            self._event(db, tenant, row, "booking.confirmed" if status == "confirmed" else "booking.cancelled",
                        actor="admin" if admin else "guest")
            return row

    def _protect_dependents(self, db, row):
        for successor in db.execute("""
            SELECT * FROM bookings WHERE tenant_id=%s AND replaces_booking_id=%s AND status IN ('held','pending')
        """, (self.tenant_id, row["id"])).fetchall():
            self._deactivate(db, successor["id"])
            self._allocate(db, successor["id"], successor["resources"])

    def manual(self, draft, name, phone, *, source_key=None, public_number=None, status="manual", actor=None,
               guest_count=None, admin_note=None):
        self._check_visit_resources(draft)
        with self.transaction() as (db, tenant):
            return self._manual(db, tenant, draft, name, phone, source_key, public_number, status, actor,
                                guest_count, admin_note)

    def import_batch(self, entries, *, apply):
        class DryRun(Exception):
            pass

        try:
            with self.transaction() as (db, tenant):
                for entry in entries:
                    try:
                        self._manual(db, tenant, *entry)
                    except Conflict as error:
                        raise Conflict(f"Заявка №{entry[4]}: {error}", error.resources) from None
                if not apply:
                    raise DryRun
        except DryRun:
            return

    def _manual(self, db, tenant, draft, name, phone, source_key, public_number, status, actor,
                guest_count=None, admin_note=None):
        resources = self._intervals(tenant, draft.allocations)
        if source_key and (old := db.execute("SELECT * FROM bookings WHERE tenant_id=%s AND source_key=%s",
                                             (self.tenant_id, source_key)).fetchone()):
            if (old["start_at"], old["end_at"], old["service"]) != (draft.start, draft.end, draft.service):
                raise Conflict(f"Интервал заявки №{old['public_number']} отличается от уже перенесённого.")
            return old
        number = self._number(db) if public_number is None else public_number
        if public_number is not None:
            db.execute("UPDATE tenants SET next_public_number=greatest(next_public_number,%s) WHERE id=%s",
                       (number + 1, self.tenant_id))
        customer = self._customer(db, name, phone, actor)["id"] if name and phone else None
        row = db.execute("""
            INSERT INTO bookings(tenant_id,public_number,customer_id,telegram_id,status,visit_day,service,summary,
            total_amount,prepay_amount,start_at,end_at,resources,source_key,revision,pending_at,guest_count,admin_note)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,CASE WHEN %s='pending' THEN now() END,%s,%s) RETURNING *
        """, (self.tenant_id, number, customer, actor, status, draft.day, draft.service, draft.summary,
              draft.total, draft.advance, draft.start, draft.end, Jsonb(resources), source_key, status, guest_count, admin_note)).fetchone()
        self._allocate(db, row["id"], resources)
        if source_key:
            self._audit(db, row["id"], "system", "created", "Заявка импортирована")
        else:
            self._event(db, tenant, row, "booking.created")
        return row


    def move(self, booking_id, draft):
        with self.transaction() as (db, tenant):
            row = self._row(db, booking_id)
            if not row or row["status"] not in ("pending", "confirmed", "manual") or not row["resources"]:
                raise Gone
            self._check_visit_resources(draft)
            if {item["resource"] for item in row["resources"]} != {item.resource for item in draft.allocations}:
                raise ValueError("При переносе сохраните состав ресурсов заявки.")
            if db.execute("""SELECT 1 FROM bookings WHERE tenant_id=%s AND replaces_booking_id=%s
                             AND status IN ('held','pending')""", (self.tenant_id, booking_id)).fetchone():
                raise Conflict("Сначала обработайте запрос на замену этой брони.")
            resources = self._intervals(tenant, draft.allocations)
            previous = self._row(db, row["replaces_booking_id"]) if row["replaces_booking_id"] else None
            if (previous and previous["status"] in ("pending", "confirmed")
                    and draft.day != row["visit_day"]):
                raise Conflict("Перенесите заявку на замену в пределах исходной даты или обработайте её отдельно.")
            self._deactivate(db, booking_id)
            self._allocate(db, booking_id, resources,
                           previous if previous and previous["status"] in ("pending", "confirmed") else None)
            original, *details = row["summary"].splitlines()
            cottage = next((item for item in draft.allocations if item.resource == "cottage"), None)
            if cottage:
                nights = (cottage.end.date() - cottage.start.date()).days
                for index, line in enumerate(details):
                    if line.startswith("Коттедж: заезд ") and ", гостей: " in line:
                        guests = line.rsplit(", гостей: ", 1)[1]
                        details[index] = f"Коттедж: заезд {cottage.start.date()}, ночей: {nights}, гостей: {guests}"
            if draft.service == "both":
                details = [*joint_times(draft.allocations),
                           *(line for line in details if not line.startswith(("Баня · ", "Коттедж · ")))]
            title = original.partition(" · ")[0]
            new_time = draft.summary.partition(" · ")[2]
            summary = "\n".join((f"{title} · {new_time}", *details))
            row = db.execute("""
                UPDATE bookings SET start_at=%s,end_at=%s,visit_day=%s,resources=%s,summary=%s,
                revision=revision+1,updated_at=clock_timestamp() WHERE tenant_id=%s AND id=%s RETURNING *
            """, (draft.start, draft.end, draft.day, Jsonb(resources), summary, self.tenant_id, booking_id)).fetchone()
            self._event(db, tenant, row, "booking.rescheduled")
            return row

    def alternatives(self, draft):
        if not draft.allocations:
            return []
        chosen = draft.allocations[0]
        with self.transaction() as (db, tenant):
            buffer = self._intervals(tenant, (chosen,))[0]["buffer_end"]
            duration = datetime.fromisoformat(buffer) - chosen.start
            config = tenant["config_json"].get("resources", {}).get(chosen.resource, {})
            first, last = config.get("first_slot", 20), config.get("last_slot", 45)
            local = chosen.start.replace(hour=0, minute=0, second=0, microsecond=0)
            occupied = db.execute("""
                SELECT start_at,buffer_end_at FROM resource_allocations WHERE tenant_id=%s
                AND resource_id=%s AND is_active AND start_at<%s AND buffer_end_at>%s
            """, (self.tenant_id, chosen.resource, local + timedelta(days=1) + duration, local)).fetchall()
        now = datetime.now(UTC)
        starts = (local + timedelta(minutes=slot * 30) for slot in range(first, last + 1))
        free = [start for start in starts if start > now and not any(
            row["start_at"] < start + duration and row["buffer_end_at"] > start for row in occupied)]
        return sorted(free, key=lambda time: (abs(time - chosen.start), time))[:3]

    def schedule_notices(self):
        """Return due notices. Expiry and outbox changes share the same transaction."""
        with self.transaction() as (db, tenant):
            now = datetime.now(UTC)
            config = tenant["config_json"]
            rows = db.execute("""
                SELECT * FROM bookings WHERE tenant_id=%s AND status='pending'
            """, (self.tenant_id,)).fetchall()
            notices = []
            for row in rows:
                age = (now - row["pending_at"]).total_seconds() / 60
                deadline = config.get("pending_expire_minutes", 240)
                if age >= deadline and config.get("pending_expire_action", "escalate") == "auto_expire":
                    row = self._close(db, row, "expired")
                    self._protect_dependents(db, row)
                    self._event(db, tenant, row, "booking.cancelled", actor="system")
                    continue
                if age >= deadline:
                    candidates = ["escalate"] if tenant["admin_chat_id"] else []
                else:
                    elapsed = [v for v in config.get("pending_reminder_minutes", [30, 120]) if age >= v]
                    candidates = [f"pending:{max(elapsed)}"] if elapsed and tenant["admin_chat_id"] else []
                for kind in candidates:
                    inserted = db.execute("""
                        INSERT INTO booking_notices(tenant_id,booking_id,kind) VALUES (%s,%s,%s)
                        ON CONFLICT(tenant_id,booking_id,kind) DO UPDATE SET lease_until=now()+interval '40 seconds'
                        WHERE booking_notices.delivered_at IS NULL AND booking_notices.lease_until<=now() RETURNING kind
                    """, (self.tenant_id, row["id"], kind)).fetchone()
                    if inserted:
                        notices.append((row, kind))
            return tenant, notices

    def delivered_notice(self, booking_id, kind):
        with self.connect() as db:
            db.execute("""UPDATE booking_notices SET delivered_at=now()
                          WHERE tenant_id=%s AND booking_id=%s AND kind=%s""",
                       (self.tenant_id, booking_id, kind))

    def list_bookings(self, actor=None, *, day=None, status=None):
        with self.connect() as db:
            return db.execute("""
                SELECT id,public_number,telegram_id,service,status,visit_day,start_at,end_at,summary,total_amount,prepay_amount
                FROM bookings WHERE tenant_id=%s AND public_number IS NOT NULL AND
                (%s::bigint IS NULL OR telegram_id=%s) AND
                (%s::date IS NULL OR visit_day=%s) AND (%s::text IS NULL OR status=%s)
                ORDER BY updated_at DESC LIMIT 100
            """, (self.tenant_id, actor, actor, day, day, status, status)).fetchall()

    def save_cleaning(self, fields, cleaning_id=None):
        with self.transaction() as (db, tenant):
            previous = None
            if cleaning_id is not None:
                previous = db.execute("""
                    SELECT * FROM resource_allocations
                    WHERE tenant_id=%s AND id=%s AND allocation_kind='cleaning'
                """, (self.tenant_id, cleaning_id)).fetchone()
                if previous is None:
                    raise Gone()
            start, end, note = fields(tenant, previous)
            if previous is None:
                return db.execute("""
                    INSERT INTO resource_allocations
                      (tenant_id, resource_id, allocation_kind, start_at, end_at, buffer_end_at, note)
                    VALUES (%s,'bath','cleaning',%s,%s,%s,%s)
                    RETURNING id
                """, (self.tenant_id, start, end, end, note)).fetchone()
            return db.execute("""
                UPDATE resource_allocations SET start_at=%s,end_at=%s,buffer_end_at=%s,note=%s
                WHERE tenant_id=%s AND id=%s AND allocation_kind='cleaning' RETURNING id
            """, (start, end, end, note, self.tenant_id, cleaning_id)).fetchone()

    def delete_cleaning(self, cleaning_id):
        with self.transaction() as (db, _):
            deleted = db.execute("""
                DELETE FROM resource_allocations
                WHERE tenant_id=%s AND id=%s AND allocation_kind='cleaning'
            """, (self.tenant_id, cleaning_id))
            if not deleted.rowcount:
                raise Gone()

    def admin_day(self, day):
        with self.connect() as db:
            tenant = self.tenant(db)
            zone = ZoneInfo(tenant["timezone"])
            now = datetime.now(zone)
            day = day or now.date()
            start = datetime.combine(day, time.min, zone)
            end = datetime.combine(day + timedelta(days=1), time.min, zone)
            rows = db.execute("""
                SELECT coalesce(a.booking_id,a.id) AS id,a.allocation_kind,a.note,
                       b.public_number,b.status,b.payment_status,a.start_at,a.end_at,a.buffer_end_at,
                       b.hold_expires_at,b.resources,b.total_amount,b.guest_count,b.summary,c.name
                FROM resource_allocations a LEFT JOIN bookings b
                    ON (b.tenant_id,b.id)=(a.tenant_id,a.booking_id)
                LEFT JOIN customers c ON (c.tenant_id,c.id)=(b.tenant_id,b.customer_id)
                WHERE a.tenant_id=%s AND a.resource_id='bath' AND a.is_active
                    AND tstzrange(a.start_at,a.buffer_end_at,'[)') && tstzrange(%s,%s,'[)')
                    AND (a.allocation_kind='cleaning' OR b.status IN ('pending','confirmed','manual') OR
                         (b.status='held' AND b.hold_expires_at>clock_timestamp()))
                ORDER BY a.start_at
            """, (self.tenant_id, start, end)).fetchall()
        return tenant, now, day, start, end, rows

    def admin_cottage(self, month):
        with self.connect() as db:
            tenant = self.tenant(db)
            zone = ZoneInfo(tenant["timezone"])
            today = datetime.now(zone).date()
            first = month or today.replace(day=1)
            last = (first + timedelta(days=32)).replace(day=1)
            start, end = (datetime.combine(day, time.min, zone) for day in (first, last))
            rows = db.execute("""
                SELECT b.id,b.public_number,b.status,b.payment_status,b.service,b.resources,b.hold_expires_at,
                       b.total_amount,b.guest_count,b.summary,c.name
                FROM bookings b LEFT JOIN customers c ON (c.tenant_id,c.id)=(b.tenant_id,b.customer_id)
                WHERE b.tenant_id=%s AND (b.status IN ('pending','confirmed','manual')
                      OR (b.status='held' AND b.hold_expires_at>clock_timestamp()))
                  AND EXISTS (
                    SELECT 1 FROM resource_allocations a WHERE a.tenant_id=b.tenant_id
                      AND a.booking_id=b.id AND a.resource_id='cottage' AND a.is_active
                      AND tstzrange(a.start_at,a.buffer_end_at,'[)') && tstzrange(%s,%s,'[)')
                  )
                ORDER BY CASE b.status WHEN 'held' THEN 2 WHEN 'pending' THEN 1 ELSE 0 END, b.created_at
            """, (self.tenant_id, start, end)).fetchall()
        return tenant, today, first, last, rows

    def admin_week(self, first, days):
        with self.connect() as db:
            zone = ZoneInfo(self.tenant(db)["timezone"])
            first = first or datetime.now(zone).date()
            end = first + timedelta(days=days)
            start_at = datetime.combine(first, time.min, zone)
            end_at = datetime.combine(end, time.min, zone)
            rows = db.execute("""
                SELECT (r.start_at AT TIME ZONE %s)::date AS day,
                    count(*) FILTER (WHERE b.status='pending') AS pending,
                    count(*) FILTER (WHERE b.status IN ('confirmed','manual')) AS confirmed
                FROM bookings b
                CROSS JOIN LATERAL (
                    SELECT (item->>'start')::timestamptz AS start_at
                    FROM jsonb_array_elements(b.resources) AS item WHERE item->>'resource'='bath'
                ) r
                WHERE b.tenant_id=%s AND b.status IN ('pending','confirmed','manual')
                    AND r.start_at >= %s AND r.start_at < %s
                GROUP BY 1
            """, (zone.key, self.tenant_id, start_at, end_at)).fetchall()
        counts = {row["day"]: row for row in rows}
        return [counts.get(day, {"day": day, "pending": 0, "confirmed": 0})
                for day in (first + timedelta(days=offset) for offset in range(days))]

    def admin_bookings(self, scope, offset, *, resource, date_from, date_to, sort, status, query, limit):
        filters = {
            "all": "TRUE",
            "pending": "b.status='pending'",
            "active": "b.status IN ('pending','confirmed','manual') AND coalesce(b.end_at, 'infinity')>now()",
            "closed": "b.status IN ('rejected','cancelled','expired')",
            "past": "(b.status='completed' OR b.end_at<=now()) AND b.status NOT IN ('rejected','cancelled','expired')",
        }
        conditions = ["b.tenant_id=%s", "b.public_number IS NOT NULL", filters[scope]]
        params = [self.tenant_id]
        order = BOOKING_ORDERS[sort]
        if scope == "pending" and sort == "visit_asc":
            order = "(start_at>now()) DESC NULLS LAST, " + order
        if resource != "all":
            conditions.append("b.service=%s")
            params.append({"bathhouse": "bath", "cottage": "cottage", "joint": "both"}[resource])
        if status != "all":
            conditions.append("b.status = ANY(%s)")
            params.append(["cancelled", "rejected", "expired"] if status == "closed" else [status])
        with self.connect() as db:
            timezone = self.tenant(db)["timezone"]
            for bound, comparison in ((date_from, ">="), (date_to, "<=")):
                if bound is not None:
                    conditions.append(f"coalesce((b.start_at AT TIME ZONE %s)::date,b.visit_day) {comparison} %s")
                    params.extend((timezone, bound))
            if query:
                number = query.removeprefix("#").strip()
                digits = re.sub(r"[^0-9]", "", query) if re.fullmatch(r"[+0-9 ()-]+", query) else ""
                if len(digits) == 11 and digits.startswith("8") and not query.startswith("+"):
                    digits = "7" + digits[1:]
                name = ("c.name COLLATE pg_catalog.pg_c_utf8" if db.info.server_version >= 170000
                        else f"translate(c.name,'{RUSSIAN_UPPER}','{RUSSIAN_LOWER}')")
                term = query.translate(str.maketrans(RUSSIAN_UPPER, RUSSIAN_LOWER))
                conditions.append(f"(b.public_number::text=%s OR b.id::text=%s OR {name} ILIKE %s ESCAPE '!'"
                                  " OR (%s<>'' AND c.phone LIKE %s))")
                params.extend((number, number.lower(), literal_like(term), digits, "%" + digits))
            rows = db.execute(f"""
                WITH matches AS (
                    SELECT b.id,b.public_number,b.status,b.payment_status,b.service,b.visit_day,b.start_at,b.end_at,
                           b.total_amount,b.created_at,b.pending_at,c.name,c.phone,b.customer_id,
                           c.status AS customer_status,left(c.admin_note,160) AS customer_note_preview
                    FROM bookings b LEFT JOIN customers c ON (c.tenant_id,c.id)=(b.tenant_id,b.customer_id)
                    WHERE {" AND ".join(conditions)}
                ), summary AS (
                    SELECT count(*) AS count,coalesce(sum(total_amount),0) AS total FROM matches
                ), page AS (
                    SELECT * FROM matches ORDER BY {order} LIMIT %s OFFSET %s
                )
                SELECT page.*,summary.count AS matched_count,summary.total AS matched_total,
                       (SELECT count(*) FROM bookings WHERE tenant_id=%s AND status='pending') AS pending_count,
                       (SELECT count(*) FROM bookings v WHERE v.tenant_id=%s AND v.customer_id=page.customer_id
                           AND v.status IN ('confirmed','manual')) AS customer_visits_count
                FROM summary LEFT JOIN page ON TRUE ORDER BY {order}
            """, (*params, limit + 1, offset, self.tenant_id, self.tenant_id)).fetchall()
            totals = rows[0]
            return timezone, totals["pending_count"], [row for row in rows if row["id"] is not None], {
                "count": totals["matched_count"], "total_amount": totals["matched_total"],
            }

    def claim_status_notices(self):
        with self.connect() as db:
            return db.execute("""
                WITH jobs AS (
                    SELECT tenant_id,booking_id,kind FROM booking_notices
                    WHERE tenant_id=%s AND kind LIKE 'status:%%' AND delivered_at IS NULL AND lease_until<=now()
                    ORDER BY lease_until,booking_id,kind LIMIT 25 FOR UPDATE SKIP LOCKED
                )
                UPDATE booking_notices n SET lease_until=now()+interval '2 minutes'
                FROM jobs j JOIN bookings b ON b.tenant_id=j.tenant_id AND b.id=j.booking_id
                WHERE n.tenant_id=%s AND n.booking_id=j.booking_id AND n.kind=j.kind
                RETURNING n.kind,n.visit,b.id,b.public_number,b.telegram_id,b.service,b.visit_day,
                          b.resources,b.total_amount,b.prepay_amount
            """, (self.tenant_id, self.tenant_id)).fetchall()

    def admin_customers(self, query, status, limit, offset, sort):
        digits = re.sub(r"[^0-9]", "", query) if re.fullmatch(r"[+0-9 ()-]+", query) else ""
        if len(digits) == 11 and digits.startswith("8") and not query.startswith("+"):
            digits = "7" + digits[1:]
        with self.connect() as db:
            if db.info.server_version >= 170000:
                name, note = (f"c.{field} COLLATE pg_catalog.pg_c_utf8" for field in ("name", "admin_note"))
                term = literal_like(query)
            else:
                # Older PostgreSQL builds can use the C locale, where ILIKE folds ASCII only.
                name, note = (f"translate(c.{field},'{RUSSIAN_UPPER}','{RUSSIAN_LOWER}')"
                              for field in ("name", "admin_note"))
                term = literal_like(query.translate(str.maketrans(RUSSIAN_UPPER, RUSSIAN_LOWER)))
            return db.execute(f"""
                SELECT {CUSTOMER_FIELDS} FROM customers c {CUSTOMER_STATS}
                WHERE c.tenant_id=%s AND (%s='all' OR c.status=%s)
                  AND (%s='' OR {name} ILIKE %s ESCAPE '!' OR {note} ILIKE %s ESCAPE '!'
                       OR (%s<>'' AND c.phone LIKE %s))
                ORDER BY {CUSTOMER_ORDERS[sort]},c.id
                LIMIT %s OFFSET %s
            """, (self.tenant_id, status, status, query, term, term, digits, literal_like(digits),
                  limit + 1, offset)).fetchall()

    def admin_customer(self, customer_id):
        with self.connect() as db:
            row = db.execute(f"""
                SELECT {CUSTOMER_FIELDS},t.timezone FROM customers c {CUSTOMER_STATS}
                WHERE c.tenant_id=%s AND c.id=%s
            """, (self.tenant_id, customer_id)).fetchone()
            if row:
                row["history"] = db.execute("""
                    SELECT id,public_number,service,visit_day,start_at,end_at,total_amount,status,payment_status
                    FROM bookings WHERE tenant_id=%s AND customer_id=%s AND public_number IS NOT NULL
                    ORDER BY visit_day DESC,start_at DESC NULLS LAST,id LIMIT 50
                """, (self.tenant_id, customer_id)).fetchall()
            return row

    def admin_customer_by_phone(self, phone):
        with self.connect() as db:
            return db.execute(f"""
                SELECT {CUSTOMER_FIELDS} FROM customers c {CUSTOMER_STATS}
                WHERE c.tenant_id=%s AND c.phone=%s
            """, (self.tenant_id, phone)).fetchone()

    def update_customer(self, customer_id, fields):
        with self.connect() as db:
            return db.execute("""
                UPDATE customers
                SET name_locked_by_admin=name_locked_by_admin OR (coalesce(%s,name) IS DISTINCT FROM name),
                    name=coalesce(%s,name), status=coalesce(%s,status),
                    admin_note=CASE WHEN %s THEN %s ELSE admin_note END, updated_at=now()
                WHERE tenant_id=%s AND id=%s RETURNING id
            """, (fields.get("name"), fields.get("name"), fields.get("status"),
                  "admin_note" in fields, fields.get("admin_note"), self.tenant_id, customer_id)).fetchone()

    def contacts(self, booking_id):
        with self.connect() as db:
            return db.execute(f"""
                SELECT b.*,c.name,c.phone,{BOOKING_CUSTOMER_META} FROM bookings b LEFT JOIN customers c
                ON c.tenant_id=b.tenant_id AND c.id=b.customer_id WHERE b.tenant_id=%s AND b.id=%s
            """, (self.tenant_id, booking_id)).fetchone()

    def _audit(self, db, booking_id, actor, event_type, summary):
        db.execute("""
            INSERT INTO booking_events(tenant_id,booking_id,actor,event_type,summary)
            VALUES (%s,%s,%s,%s,%s)
        """, (self.tenant_id, booking_id, actor, event_type, summary))

    def booking_events(self, booking_id):
        with self.connect() as db:
            return db.execute("""
                SELECT actor,event_type,summary,created_at FROM booking_events
                WHERE tenant_id=%s AND booking_id=%s
                ORDER BY created_at DESC,id DESC LIMIT 15
            """, (self.tenant_id, booking_id)).fetchall()

    def set_payment(self, booking_id, status):
        captions = {"unpaid": "Не оплачено", "deposit": "Аванс", "paid": "Оплачено"}
        with self.connect() as db:
            row = self._row(db, booking_id)
            if not row or row["public_number"] is None:
                return None
            previous = row["payment_status"]
            if previous != status:
                db.execute("UPDATE bookings SET payment_status=%s,updated_at=clock_timestamp() WHERE tenant_id=%s AND id=%s",
                           (status, self.tenant_id, booking_id))
                self._audit(db, booking_id, "admin", "payment_changed",
                            f"Оплата: {captions[previous]} → {captions[status]}")
            return {"id": booking_id, "payment_status": status}

    def update_pricing(self, booking_id, amount, fields):
        with self.connect() as db:
            row = self._row(db, booking_id)
            if not row or row["public_number"] is None:
                return None
            note = fields.get("admin_note", row["admin_note"])
            if (amount, note) != (row["total_amount"], row["admin_note"]):
                db.execute("""
                    UPDATE bookings SET total_amount=%s,admin_note=%s,updated_at=clock_timestamp()
                    WHERE tenant_id=%s AND id=%s
                """, (amount, note, self.tenant_id, booking_id))
                if amount != row["total_amount"]:
                    previous = format_amount(row["total_amount"]) if row["total_amount"] is not None else "уточняется"
                    self._audit(db, booking_id, "admin", "price_updated", f"Сумма: {previous} → {format_amount(amount)}")
                if note != row["admin_note"]:
                    self._audit(db, booking_id, "admin", "note_updated", "Заметка изменена")
            return {"id": booking_id, "total_amount": amount, "admin_note": note}

    def claim_guest_reminders(self):
        with self.transaction() as (db, _):
            return db.execute("""
                WITH due AS (
                    SELECT b.id FROM bookings b
                    CROSS JOIN LATERAL (
                        SELECT min(a.start_at) AS starts FROM resource_allocations a
                        WHERE a.tenant_id=b.tenant_id AND a.booking_id=b.id AND a.is_active
                    ) visit
                    WHERE b.tenant_id=%s AND b.status='confirmed' AND b.telegram_id IS NOT NULL
                    AND b.reminder_24h_sent_at IS NULL AND b.start_at<=now()+interval '24 hours'
                    AND visit.starts>now()+interval '2 hours' AND visit.starts<=now()+interval '24 hours'
                    ORDER BY visit.starts,b.id LIMIT 25 FOR UPDATE OF b SKIP LOCKED
                )
                UPDATE bookings b SET reminder_24h_sent_at=clock_timestamp()
                FROM due WHERE b.tenant_id=%s AND b.id=due.id
                RETURNING b.id,b.public_number,b.telegram_id,b.service,b.visit_day,b.resources,b.total_amount,b.prepay_amount
            """, (self.tenant_id, self.tenant_id)).fetchall()

    def create_admin_session(self, token):
        with self.connect() as db:
            db.execute("DELETE FROM admin_sessions WHERE tenant_id=%s AND expires_at<=now()", (self.tenant_id,))
            db.execute("INSERT INTO admin_sessions VALUES (%s,%s,now()+interval '8 hours')",
                       (self.tenant_id, token_hash(token)))

    def valid_admin_session(self, token):
        with self.connect() as db:
            return db.execute("""
                SELECT 1 FROM admin_sessions WHERE tenant_id=%s AND token_hash=%s AND expires_at>now()
            """, (self.tenant_id, token_hash(token))).fetchone() is not None

    def revoke_admin_session(self, token):
        with self.connect() as db:
            db.execute("DELETE FROM admin_sessions WHERE tenant_id=%s AND token_hash=%s",
                       (self.tenant_id, token_hash(token)))

    def revoke_all_admin_sessions(self):
        with self.connect() as db:
            return db.execute("DELETE FROM admin_sessions WHERE tenant_id=%s", (self.tenant_id,)).rowcount

    def health(self):
        with self.connect() as db:
            db.execute("SELECT 1")
            return db.execute("""
                SELECT count(*) AS stuck FROM webhook_outbox
                WHERE tenant_id=%s AND status<>'sent' AND created_at<now()-interval '15 minutes'
            """, (self.tenant_id,)).fetchone()["stuck"]

    def _event(self, db, tenant, row, event_type, *, actor="admin"):
        kind = event_type.removeprefix("booking.")
        if kind == "cancelled":
            kind = row["status"]
        summary = {"created": "Заявка создана", "confirmed": "Заявка подтверждена",
                   "cancelled": "Заявка отменена", "rejected": "Заявка отклонена",
                   "rescheduled": "Время визита изменено", "expired": "Срок заявки истёк"}[kind]
        self._audit(db, row["id"], actor, kind, summary)
        if row["telegram_id"] and event_type in ("booking.confirmed", "booking.cancelled", "booking.rescheduled"):
            status = "rescheduled" if event_type == "booking.rescheduled" else row["status"]
            visit = {key: row[key] for key in ("service", "resources", "total_amount", "prepay_amount")}
            visit["visit_day"] = row["visit_day"].isoformat()
            db.execute("""
                INSERT INTO booking_notices(tenant_id,booking_id,kind,lease_until,visit)
                VALUES (%s,%s,%s,now(),%s) ON CONFLICT DO NOTHING
            """, (self.tenant_id, row["id"], f'status:{row["revision"]}:{status}', Jsonb(visit)))
        if not tenant["webhook_url"]:
            return
        event_id = uuid4()
        payload = {"schema_version": 1, "event_id": str(event_id), "event_type": event_type,
                   "tenant_id": self.tenant_id, "occurred_at": row["updated_at"].isoformat(),
                   "data": {"booking_id": str(row["id"]), "public_number": row["public_number"],
                            "revision": row["revision"], "service": row["service"],
                            "visit_type": visit_type(row["service"]), "status": row["status"],
                            "resource_ids": [visit_type(item["resource"]) for item in row["resources"]],
                            "visit_day": row["visit_day"].isoformat(), "allocations": row["resources"],
                            "start_at": row["start_at"].isoformat() if row["start_at"] else None,
                            "end_at": row["end_at"].isoformat() if row["end_at"] else None,
                            "total_amount": row["total_amount"], "prepay_amount": row["prepay_amount"],
                            "currency": "RUB", "amount_unit": "kopeck"}}
        db.execute("""INSERT INTO webhook_outbox(id,tenant_id,booking_number,event_type,payload_json)
                      VALUES (%s,%s,%s,%s,%s)""",
                   (event_id, self.tenant_id, row["public_number"], event_type, Jsonb(payload)))
