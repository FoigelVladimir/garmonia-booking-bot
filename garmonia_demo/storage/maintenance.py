"""Retention, CRM archival and consistent rotating SQLite backups."""

import argparse
import asyncio
import logging
import json
import os
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

from garmonia_demo.storage.repository import Repository, encode
from garmonia_demo.storage.sheets_crm import MOSCOW, MemoryCRM, exporter_from_settings
from garmonia_demo.telegram.transport import local_settings


LOGGER = logging.getLogger(__name__)


DAY = 86400
ANONYMIZED = "Обезличено (152-ФЗ)"


def visit_has_aged(snapshot, cutoff):
    """Protect visits with a future or unparseable scheduled date."""
    def moment(value):
        result = datetime.fromisoformat(value)
        if len(value) == 10:
            result += timedelta(days=1)
        return result.replace(tzinfo=MOSCOW) if result.tzinfo is None else result

    dates = []
    try:
        if visit := snapshot.get("simple_visit"):
            if visit["mode"] != 1:
                dates.append(moment(f"{visit['bath_day']}T{visit['time']}"))
            if visit["mode"]:
                dates.append(moment(visit["cottage_day"]) + timedelta(days=visit["nights"]))
        else:
            if start := snapshot.get("end") or snapshot.get("start"):
                dates.append(moment(start))
            if cottage := snapshot.get("cottage"):
                dates.append(moment(cottage["day"]) + timedelta(days=cottage["nights"]))
            if not dates and snapshot.get("is_fallback") and snapshot.get("note"):
                return False
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    return all(visit < cutoff for visit in dates)


def anonymize(snapshot):
    snapshot.update(client_name=ANONYMIZED, client_phone="", note="", pii_anonymized=True)
    if visit := snapshot.get("simple_visit"):
        for key in ("client_name", "client_phone", "note"):
            visit.pop(key, None)


def scrub_inquiries(db, now, *, timezone=MOSCOW):
    cutoff = datetime.fromtimestamp(now, timezone) - timedelta(days=60)
    rows = db.execute(
        "SELECT i.id,i.quote_id,i.quote_revision,i.snapshot,i.anonymized_at,j.id AS job_id,j.method,j.payload "
        "FROM inquiries i JOIN inquiry_events e ON e.inquiry_id=i.id AND e.version=1 "
        "LEFT JOIN inquiry_cards c ON c.inquiry_id=i.id LEFT JOIN delivery_jobs j ON j.id=c.job_id "
        "WHERE e.created_at<? AND (j.status IS NULL OR j.status NOT IN ('ready','in_flight'))",
        (int(cutoff.timestamp()),),
    ).fetchall()
    count = 0
    for row in rows:
        snapshot = json.loads(row["snapshot"])
        if not visit_has_aged(snapshot, cutoff):
            continue
        before = encode(snapshot)
        anonymize(snapshot)
        after = encode(snapshot)
        if row["anonymized_at"] is not None and before == after:
            continue
        db.execute("UPDATE inquiries SET snapshot=?,anonymized_at=? WHERE id=?", (after, now, row["id"]))
        db.execute("UPDATE bookings SET phone_normalized='',telegram_id=NULL WHERE order_id=?", (row["id"],))
        if row["job_id"] is not None:
            payload = json.loads(row["payload"])
            if row["method"] == "appendSheetRow":
                data = payload["row"]
                data[3:6] = [ANONYMIZED, "", ""]
                data[18] = ""
            elif "text" in payload:
                payload["text"] = ANONYMIZED
            db.execute("UPDATE delivery_jobs SET payload=? WHERE id=?", (encode(payload), row["job_id"]))
        params = row["quote_id"], row["quote_revision"]
        db.execute(
            "UPDATE quote_revisions SET visit_draft=json_remove(json_set(visit_draft,"
            "'$.snapshot.note','','$.snapshot.client_name',?,'$.snapshot.client_phone',''),"
            "'$.snapshot.simple_visit.client_name','$.snapshot.simple_visit.client_phone','$.snapshot.simple_visit.note') "
            "WHERE quote_id=? AND revision=? AND json_type(visit_draft,'$.snapshot')='object'",
            (ANONYMIZED, *params),
        )
        db.execute("UPDATE simple_bookings SET data=json_remove(data,'$.client_name','$.client_phone','$.note') "
                   "WHERE status='submitted' AND json_extract(data,'$.quote_id')=?", (row["quote_id"],))
        count += 1
    return count


def maintain_sqlite(repository, now, *, timezone=MOSCOW):
    with repository.write() as db:
        db.execute("PRAGMA secure_delete=ON")
        prompts = db.execute("DELETE FROM inquiry_prompts WHERE updated_at<?", (now - 7 * DAY,)).rowcount
        quotes = db.execute(
            "DELETE FROM quotes WHERE updated_at<? "
            "AND NOT EXISTS (SELECT 1 FROM inquiries WHERE quote_id=quotes.id) "
            "AND NOT EXISTS (SELECT 1 FROM delivery_jobs WHERE quote_id=quotes.id "
            "AND (status='in_flight' OR (status='ready' AND method IN ('appendSheetRow','updateSheetStatus'))))",
            (now - 7 * DAY,),
        ).rowcount
        jobs = db.execute(
            "DELETE FROM delivery_jobs WHERE status='sent' AND updated_at<? "
            "AND NOT EXISTS (SELECT 1 FROM inquiry_cards WHERE job_id=delivery_jobs.id) "
            "AND NOT EXISTS (SELECT 1 FROM inquiry_prompts WHERE job_id=delivery_jobs.id)",
            (now - 14 * DAY,),
        ).rowcount
        simple = db.execute("DELETE FROM simple_bookings WHERE status IN ('active','paused','cancelled') "
                            "AND updated_at<?", (now - 7 * DAY,)).rowcount
        anonymized = scrub_inquiries(db, now, timezone=timezone)
    return {"drafts_deleted": prompts + quotes + simple, "jobs_deleted": jobs, "inquiries_anonymized": anonymized}


def archive_sheet(repository, crm, now, *, unparseable_rows=None):
    with repository.sheet_write():
        with repository.connect() as db:
            jobs = db.execute(
                "SELECT method,payload FROM delivery_jobs WHERE status IN ('ready','in_flight') "
                "AND method IN ('appendSheetRow','updateSheetStatus')",
            ).fetchall()
            fallback_rows = {row["id"]: {"created_at": row["created_at"], "snapshot": json.loads(row["snapshot"]),
                                         "visit_date_key": row["visit_date_key"]}
                             for row in db.execute("SELECT i.id,i.snapshot,i.visit_date_key,coalesce(i.created_at,e.created_at) AS created_at "
                                                   "FROM inquiries i JOIN inquiry_events e ON e.inquiry_id=i.id AND e.version=1")}
        pending = set()
        for job in jobs:
            payload = json.loads(job["payload"])
            if job["method"] == "appendSheetRow":
                pending.update((payload["row"][0], payload.get("replaces")))
            else:
                pending.add(payload["inquiry_id"])
        count, indices = crm.archive_completed_sheet_rows(now=datetime.fromtimestamp(now, MOSCOW),
                                                          pending_ids=pending, fallback_rows=fallback_rows,
                                                          unparseable_rows=unparseable_rows)
        with repository.write() as db:
            jobs = db.execute("SELECT c.job_id,c.inquiry_id FROM inquiry_cards c JOIN delivery_jobs j "
                              "ON j.id=c.job_id LEFT JOIN bookings b ON b.order_id=c.inquiry_id "
                              "WHERE j.method='appendSheetRow' AND j.status='sent' "
                              "AND (b.sheet_title IS NULL OR b.sheet_title NOT LIKE 'Заявки %')")
            db.executemany("UPDATE delivery_jobs SET remote_message_id=? WHERE id=?",
                           [(indices.get(row["inquiry_id"]), row["job_id"]) for row in jobs])
        crm.scrub_archives(now=datetime.fromtimestamp(now, MOSCOW), excluded_ids=pending | indices.keys(), fallback_rows=fallback_rows)
        return count


def compact_and_backup(repository, directory, today):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"garmonia_{today.isoformat()}.db"
    with repository.connect() as db:
        mode = db.execute("PRAGMA auto_vacuum").fetchone()[0]
        if mode != 2:
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            if mode == 0:
                # One-time file-format conversion; subsequent maintenance never runs a full VACUUM.
                db.execute("VACUUM")
        db.execute("PRAGMA incremental_vacuum(2000)").fetchall()
        db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
        with NamedTemporaryFile(dir=directory, prefix=".garmonia-", suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
        try:
            backup = sqlite3.connect(temporary)
            try:
                db.backup(backup, pages=200, sleep=0.01)
            finally:
                backup.close()
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    for backup_path in directory.glob("garmonia_????-??-??.db"):
        try:
            day = date.fromisoformat(backup_path.stem.removeprefix("garmonia_"))
        except ValueError:
            continue
        if day <= today - timedelta(days=7):
            backup_path.unlink()
    return str(target)


def run_maintenance_cycle(repository, crm=None, *, now=None, backup_dir="backups", timezone=MOSCOW):
    now = int(time.time()) if now is None else now
    with repository.sidecar_lock("maintenance"):
        summary = maintain_sqlite(repository, now, timezone=timezone)
        summary["sheet_rows_archived"] = 0
        summary["unparseable_rows"] = []
        if crm is not None and not isinstance(crm, MemoryCRM):
            try:
                summary["sheet_rows_archived"] = archive_sheet(repository, crm, now, unparseable_rows=summary["unparseable_rows"])
            except Exception as error:
                summary["sheet_error"] = type(error).__name__
        summary["backup_path"] = compact_and_backup(repository, backup_dir,
                                                   datetime.fromtimestamp(now, timezone).date())
    return summary


async def maintenance_loop(repository, crm, stop):
    while not stop.is_set():
        try:
            result = await asyncio.to_thread(run_maintenance_cycle, repository, crm)
            if rows := result.get("unparseable_rows"):
                LOGGER.warning("Maintenance report: %s", json.dumps({"unparseable_rows": rows}, ensure_ascii=False))
            if error := result.get("sheet_error"):
                LOGGER.warning("Архивация Google Таблиц не завершена (%s).", error)
        except Exception as error:
            LOGGER.error("Обслуживание базы не завершено (%s).", type(error).__name__)
        await asyncio.to_thread(stop.wait, DAY)


def main():
    parser = argparse.ArgumentParser(description="Обслуживание базы и архива заявок «Гармонии»")
    parser.add_argument("--run-now", action="store_true", required=True)
    parser.parse_args()
    settings = local_settings()
    path = Path(settings.get("DEMO_DB_PATH") or Path(__file__).resolve().parents[1] / "var" / "quotes.sqlite3")
    try:
        result = run_maintenance_cycle(Repository(path.resolve(strict=True)), exporter_from_settings(settings))
    except (OSError, sqlite3.Error) as error:
        parser.exit(1, f"Обслуживание базы не завершено ({type(error).__name__}).\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("sheet_error"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
