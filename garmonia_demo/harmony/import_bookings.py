"""Idempotent bath-only import from a read-only legacy snapshot or exported CSV."""
import argparse
import csv
import json
import re
from hashlib import sha256
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from garmonia_demo.core.domain import Allocation, Conflict, Draft
from garmonia_demo.core.settings import Settings
from garmonia_demo.core.store import Store
from garmonia_demo.harmony.pilot import pilot_summary
from garmonia_demo.harmony.legacy_import import BOOKING_LABELS, normalize_phone, parse_sheet_status, sheet_datetime

ACTIVE = {"confirmed": "confirmed", "new": "pending", "queued": "pending", "delivered": "pending",
          "in_review": "pending", "needs_details": "pending", "proposal_ready": "pending", "no_answer": "pending"}


def sqlite_rows(path, zone):
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        for row in db.execute("""
            SELECT b.order_id,b.telegram_id,b.visit_start_dt,b.visit_end_dt,b.total_amount,b.status,b.service,
                i.status AS inquiry_status,i.snapshot FROM bookings b JOIN inquiries i ON i.id=b.order_id
        """):
            snap = json.loads(row["snapshot"])
            status = row["inquiry_status"] if row["inquiry_status"] in ("cancelled", "superseded", "declined") else row["status"]
            start, end = row["visit_start_dt"], row["visit_end_dt"]
            if row["service"] == BOOKING_LABELS[2] and status in ACTIVE:
                simple = snap.get("simple_visit") or {}
                raw = f"{simple['bath_day']}T{simple['time']}" if simple.get("bath_day") else snap.get("start")
                if not raw or len(raw) <= 10:
                    start = end = None
                else:
                    localized = datetime.fromisoformat(raw)
                    if not localized.tzinfo:
                        localized = localized.replace(tzinfo=zone)
                    start = localized.timestamp()
                    end = (localized + timedelta(hours=simple.get("hours", snap.get("hours", 3)))).timestamp()
            yield (row["order_id"], status, row["service"], start, end,
                   row["total_amount"] * 100, snap.get("client_name"), snap.get("client_phone"), row["telegram_id"])


def sheets_rows(path, zone):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.reader(stream)
        header = next(rows, [])
        if len(header) < 17 or header[0] != "Номер заявки" or header[7] != "Дата и время бани":
            raise ValueError("Нужна CSV-выгрузка листа заявок с исходными заголовками.")
        for index, row in enumerate(rows, 2):
            if not row or not any(row):
                continue
            row += [""] * max(0, 17 - len(row))
            status = parse_sheet_status(row[2])
            if status not in ACTIVE or row[6] not in (BOOKING_LABELS[0], BOOKING_LABELS[2]):
                continue
            created = sheet_datetime(row[1])
            start = sheet_datetime(row[7], default_year=created.year if created else None)
            if not start or not re.search(r"[0-9]{1,2}:[0-9]{2}", row[7]) or not row[8].strip().isdigit():
                raise ValueError(f"Строка {index}: нужны дата, время и длительность.")
            if row[0].strip() and not row[0].strip().isdigit():
                raise ValueError(f"Строка {index}: некорректный публичный номер.")
            start = start.replace(tzinfo=zone)
            hours = int(row[8])
            total = row[15].strip().replace("\u00a0", "").replace(" ", "")
            yield (int(row[0]) if row[0].strip() else None, status, row[6], start.timestamp(), (start + timedelta(hours=hours)).timestamp(),
                   int(total) * 100 if total.isdigit() else None, row[3], row[4], None)


def import_rows(store, rows, zone, *, apply=False):
    today = datetime.now(zone).date()
    entries = []
    skipped = 0
    for number, status, service, start, end, total, name, phone, actor in rows:
        if service not in (BOOKING_LABELS[0], BOOKING_LABELS[2]) or status not in ACTIVE:
            skipped += 1
            continue
        if not start or not end or start >= end:
            raise ValueError(f"Заявка №{number}: нет полного интервала бани.")
        start, end = datetime.fromtimestamp(start, zone), datetime.fromtimestamp(end, zone)
        if start.date() < today:
            skipped += 1
            continue
        normalized = normalize_phone(phone)
        # The historical joint visit already occupies the bath. Its cottage segment stays outside this pilot.
        kind = "both" if service == BOOKING_LABELS[2] else "bath"
        draft = Draft(kind, start.date(), pilot_summary(kind, start, end, total), total, None,
                      (Allocation("bath", start, end),), start, end)
        interval = f"{start.isoformat()}/{end.isoformat()}"
        source = f"legacy:{number}" if number is not None else f"legacy:manual:{sha256(interval.encode()).hexdigest()}"
        entries.append((draft, name, "+" + normalized if normalized else None, source, number, ACTIVE[status], actor))
    try:
        store.import_batch(entries, apply=apply)
    except Conflict as error:
        raise ValueError(str(error)) from None
    return len(entries), skipped


def main():
    parser = argparse.ArgumentParser()
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--sqlite", type=Path)
    source.add_argument("--sheets-csv", type=Path)
    parser.add_argument("--apply", action="store_true", help="Записать заявки в PostgreSQL")
    args = parser.parse_args()
    settings = Settings.from_env()
    store = Store(settings.database_url, settings.tenant_id)
    with store.connect() as db:
        zone = ZoneInfo(store.tenant(db)["timezone"])
    rows = list(sqlite_rows(args.sqlite, zone) if args.sqlite else sheets_rows(args.sheets_csv, zone))
    allowed, skipped = import_rows(store, rows, zone, apply=args.apply)
    print(f'{"Проверено/импортировано" if args.apply else "К переносу"}: {allowed}. Пропущено: {skipped}.')


if __name__ == "__main__":
    main()
