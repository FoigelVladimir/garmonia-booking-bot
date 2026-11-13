"""Export booking requests to the reception team's spreadsheet."""

import argparse
import logging
import time
import re
import threading
from collections import Counter, defaultdict
from pathlib import Path
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from garmonia_demo.domain.pricing import visit_totals
from garmonia_demo.telegram.transport import local_settings


APPLICATION_HEADERS = [
    "Номер заявки", "Дата и время обращения", "Статус заявки", "Имя клиента",
    "Номер телефона", "Профиль в Телеграме", "Что бронируют", "Дата и время бани",
    "Длительность бани (часов)", "Гостей в бане", "Банный чан", "Программа парения",
    "Бронь коттеджа", "Дополнения к коттеджу", "Применённые скидки",
    "Предварительная сумма, ₽", "Сумма предоплаты, ₽", "Возвратный залог, ₽",
    "Комментарий или вопрос клиента",
]
HEADERS = [*APPLICATION_HEADERS, "Заметка администратора"]
NEW = "Новая (позвонить клиенту)"
CHECK = "Проверка подключения таблицы"
IN_PROGRESS = "В работе"
CONFIRMED = "Подтверждена (внесена предоплата)"
COMPLETED = "Визит состоялся"
DECLINED = "Отказ / Не дозвонились"
CANCELLED = "Отменена"
CANCELLED_BY_CLIENT = "Отменена клиентом"
REPLACED_LABEL = "Заменена новой заявкой"
REPLACED = REPLACED_LABEL + " №"
STATUSES = [NEW, IN_PROGRESS, CONFIRMED, COMPLETED, DECLINED, CANCELLED_BY_CLIENT, REPLACED_LABEL]
LEGACY_OPEN = ("В работе (связались с клиентом)", "Бронь подтверждена")


def replacement_status(current, replacement):
    original = (current or "").split(" -> ", 1)[0]
    if original in (IN_PROGRESS, CONFIRMED, *LEGACY_OPEN):
        return f"{original} -> {replacement}"
    return replacement


def status_badge(status):
    text = (status or "").casefold()
    if "заменена новой заявкой" in text:
        return "Заявка заменена новой"
    if text.startswith("отменена"):
        return "❌ Заявка отменена"
    if text == COMPLETED.casefold():
        return "✅ Визит состоялся"
    if text == DECLINED.casefold():
        return "Заявка закрыта администратором"
    if text.startswith("в работе") or "связались" in text:
        return "📞 Администратор связался с вами (в обработке)"
    if text.startswith("бронь подтверждена") or "подтвержден" in text:
        return "✅ Бронь подтверждена администратором"
    return "🟢 Доставлена администратору (ожидает звонка)"

MOSCOW = ZoneInfo("Europe/Moscow")
TUBS = ("Без чана", "База", "Гармония", "Бодрость")
TREATMENTS = ("Без парения", "Классика", "Детокс")
BOOKING_LABELS = ("Только баня", "Только коттедж", "Баня и коттедж")
SHEETS_STATUS_CACHE_TTL_SEC = 45.0
LOGGER = logging.getLogger(__name__)
MONTHS = (
    r"январ[ья]|янв", r"феврал[ья]|февр?", r"март[а]?|мар", r"апрел[ья]|апр",
    r"ма[йя]", r"июн[ья]?", r"июл[ья]?", r"август[а]?|авг",
    r"сентябр[ья]|сент?|сен", r"октябр[ья]|окт", r"ноябр[ья]|нояб|ноя", r"декабр[ья]|дек",
)


def sheet_datetime(value, *, default_year=None, end_of_day=False):
    # UNFORMATTED_VALUE returns native Sheets dates as days since 1899-12-30.
    if type(value) in (int, float):
        try:
            result = datetime(1899, 12, 30, tzinfo=MOSCOW) + timedelta(days=value)
            return result + timedelta(days=1) if end_of_day and value == int(value) else result
        except (ValueError, OverflowError):
            return None
    text = str(value).strip().casefold().replace(" в ", " ")
    text = re.sub(r"^(?:пн|вт|ср|чт|пт|сб|вс),?\s+", "", text)
    text = re.sub(r"\s+г(?:од[ау]?)?\.?(?=\s|$)", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    for month, pattern in enumerate(MONTHS, 1):
        text = re.sub(rf"(?<![а-яё])(?:{pattern})\.?(?![а-яё])", f"{month:02}", text)
    match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[ t](\d{1,2}):(\d{2}))?", text)
    if match:
        year, month, day, hour, minute = match.groups()
    else:
        match = re.fullmatch(r"(\d{1,2})[./ \-](\d{1,2})(?:[./ \-](\d{2}|\d{4}))?(?:\s+(\d{1,2}):(\d{2}))?", text)
        if not match:
            return None
        day, month, year, hour, minute = match.groups()
        if year is None:
            if default_year is None:
                return None
            year = str(default_year)
    try:
        year = int(year) + (2000 if len(year) == 2 else 0)
        result = datetime(year, int(month), int(day), int(hour or 0), int(minute or 0), tzinfo=MOSCOW)
        # Date-only cells protect the whole scheduled day, including checkout.
        return result + timedelta(days=1) if end_of_day and hour is None else result
    except (ValueError, OverflowError):
        return None


def canonical_archive_dates(record):
    if not record:
        return {}
    snapshot = record["snapshot"]
    created = datetime.fromtimestamp(record["created_at"], MOSCOW)
    def moment(value):
        if not value:
            return None
        try:
            result = datetime.fromisoformat(value)
            if result.tzinfo is None:
                result = result.replace(tzinfo=MOSCOW)
            return result + timedelta(days=1) if len(value) == 10 else result
        except (ValueError, TypeError):
            return None
    visit = (snapshot.get("simple_visit") or {})
    mode = visit.get("mode", snapshot.get("mode"))
    cottage = (snapshot.get("cottage") or {})
    category = BOOKING_LABELS[mode] if mode in (0, 1, 2) else (
        BOOKING_LABELS[1] if snapshot.get("product") == "cottage" else BOOKING_LABELS[2] if cottage else BOOKING_LABELS[0])
    bath_day = visit.get("bath_day")
    bath = moment(f"{bath_day}T{visit.get('time', '00:00')}" if bath_day else None) or moment(snapshot.get("start"))
    arrival = moment(visit.get("cottage_day") or cottage.get("day"))
    nights = visit.get("nights", cottage.get("nights", 0))
    leave = arrival + timedelta(days=nights) if arrival and isinstance(nights, int) and 0 <= nights <= 30 else None
    fallback = moment(record.get("visit_date_key")) or created
    return {"created": created, "bath": bath or fallback, "leave": leave or fallback, "category": category}


def archive_dates(row, fallback=None):
    canonical = canonical_archive_dates(fallback)
    created = sheet_datetime(row[1]) or canonical.get("created")
    year = created.year if created else None
    category = row[6] if row[6] in BOOKING_LABELS else canonical.get("category")
    bath = sheet_datetime(row[7], default_year=year, end_of_day=True) or canonical.get("bath")
    cottage = str(row[12])
    checkout = re.search(r"выезд\s+(.+?)(?=,|;|$)", cottage, re.I)
    arrival = re.search(r"заезд\s+(.+?)(?=,|;|\s+выезд|$)", cottage, re.I)
    nights = re.search(r"(?:суток|ночей):?\s*([0-9]{1,2})(?![0-9])", cottage, re.I)
    leave = sheet_datetime(checkout[1], default_year=year, end_of_day=True) if checkout else None
    if not checkout and arrival and nights:
        start = sheet_datetime(arrival[1], default_year=year, end_of_day=True)
        count = int(nights[1])
        if start and 1 <= count <= 30:
            leave = start + timedelta(days=count)
    leave = leave or canonical.get("leave")
    missing = []
    if created is None:
        missing.append({"column": "B", "value": row[1]})
    if category != BOOKING_LABELS[1] and bath is None:
        missing.append({"column": "H", "value": row[7]})
    if category != BOOKING_LABELS[0] and leave is None:
        missing.append({"column": "M", "value": row[12]})
    return created, category, bath, leave, missing


def archive_year(row, cutoff, *, fallback=None, unparseable_rows=None, row_number=None, worksheet=None):
    status = str(row[2]).strip()
    closed = (status in (COMPLETED, DECLINED, CANCELLED, CANCELLED_BY_CLIENT)
              or REPLACED_LABEL in status)
    if not closed and status not in (NEW, IN_PROGRESS, CONFIRMED, *LEGACY_OPEN):
        return None
    created, category, bath, leave, missing = archive_dates(row, fallback)
    if missing:
        if unparseable_rows is not None:
            unparseable_rows.append({"worksheet": worksheet, "row": row_number, "cells": missing})
        return None
    if created >= cutoff or category not in BOOKING_LABELS:
        return None
    visits = ([bath] if category != BOOKING_LABELS[1] else []) + ([leave] if category != BOOKING_LABELS[0] else [])
    if any(moment >= cutoff for moment in visits):
        return None
    return created.year


def indexed_rows(rows):
    indexed = []
    for index, row in enumerate(rows, 2):
        if not row or len(row) < 3 or row[2] == CHECK:
            continue
        value = str(row[0]).strip()
        if re.fullmatch(r"[1-9][0-9]*", value):
            indexed.append((int(value), index, list(row[:20]) + [""] * max(0, 20 - len(row))))
    counts = Counter(inquiry for inquiry, _, _ in indexed)
    return {inquiry: (index, row) for inquiry, index, row in indexed if counts[inquiry] == 1}


def safe_text(value):
    value = str(value or "")
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@", "'")) else value


def rubles(kopecks):
    return max(0, int((kopecks or 0) // 100))


def build_sheet_row(inquiry_id, created_at, snapshot, username=None, *, bath_advance=300000):
    """Format a snapshot for USER_ENTERED without interpreting customer text as formulas."""
    valid_username = username if username and re.fullmatch(r"[A-Za-z0-9_]+", username) else None
    phone = snapshot["client_phone"].strip()
    identity = [
        int(inquiry_id), datetime.fromtimestamp(created_at, MOSCOW).strftime("%d.%m.%Y в %H:%M"),
        NEW, safe_text(snapshot.get("client_name")), f"'{phone}",
        safe_text("@" + valid_username) if valid_username else "Скрыт (связь по телефону)",
    ]
    note = safe_text(snapshot.get("note") or "Нет комментария")
    if visit := snapshot.get('simple_visit'):
        mode = visit['mode']
        extras = 'Уточнить по пожеланиям' if snapshot.get('note') else 'Согласовать с менеджером'
        stay = 'Не выбран'
        if mode:
            checkout = date.fromisoformat(visit['cottage_day']) + timedelta(days=visit['nights'])
            stay = f"Заезд {visit['cottage_day']}, выезд {checkout}, ночей: {visit['nights']}, гостей: {visit['party']}"
        return [*identity, BOOKING_LABELS[mode],
                f"{visit['bath_day']} в {visit['time']}" if mode != 1 else 'Не выбрана',
                visit['hours'] if mode != 1 else '', visit['guests'] if mode != 1 else '',
                extras, extras, stay, extras,
                'Уточняет администратор', *(['Уточняет администратор'] * 3), note]
    if snapshot.get("is_fallback"):
        mode = snapshot["mode"]
        comment = "Указано в комментарии (старая версия ТГ)"
        return [
            *identity, BOOKING_LABELS[mode], comment if mode != 1 else "Не выбрана",
            "", "", "—", "—", comment if mode != 0 else "Не выбран", "—", "—", 0, 0, 0, note,
        ]

    cottage = snapshot.get("cottage")
    bath = snapshot.get("product") != "cottage" and "cottage" not in snapshot["price"]["reasons"]
    _, guests, tub, treatment, participants = snapshot["selection"]
    options = []
    stay = "Не выбран"
    advance, deposit = (bath_advance if bath else 0), 0
    if cottage:
        day = date.fromisoformat(cottage["day"])
        stay = f"Заезд {day:%d.%m.%Y}, суток: {cottage['nights']}, гостей: {cottage['guests']}"
        flags = cottage["flags"]
        options = [label for flag, label in ((1, "С собакой"), (2, "Ранний заезд"), (4, "Поздний выезд"))
                   if flags & flag]
        advance += (cottage.get("rent") or 0) * cottage.get("advance_percent", 30) // 100
        deposit = cottage.get("deposit", 2000000) + (cottage.get("dog_deposit", 0) if flags & 1 else 0)
    elif not bath:
        stay = "Заезд " + datetime.fromisoformat(snapshot["start"]).astimezone(MOSCOW).strftime("%d.%m.%Y")
    discounts = []
    for key, discount in snapshot.get("discounts", {}).items():
        if discount.get("status") == "declined":
            continue
        if key == "cottage":
            discounts.append("От 3 суток")
        elif key == "multi_hour":
            discounts.append("За долгую бронь бани")
        elif discount.get("document") or discount.get("label") == "День рождения":
            discounts.append("Именинник (−15%)")
        elif key in ("bath", "combo"):
            discounts.append("Баня + коттедж (−15%)")
    known, _ = visit_totals(snapshot)
    if bath:
        start = datetime.fromisoformat(snapshot["start"]).astimezone(MOSCOW)
        tub_cost = rubles(snapshot["price"]["lines"][2])
        tub_label = f"{TUBS[tub]} ({tub_cost:,} ₽)".replace(",", " ") if tub else TUBS[0]
        treatment_label = f"{TREATMENTS[treatment]} (участников: {participants})" if treatment else TREATMENTS[0]
    return [
        *identity,
        ("Баня и коттедж" if cottage else "Только баня") if bath else "Только коттедж",
        start.strftime("%d.%m.%Y в %H:%M") if bath else "Не выбрана",
        int(snapshot.get("hours", 3)) if bath else "", int(guests) if bath else "",
        tub_label if bath else "—", treatment_label if bath else "—",
        stay, ", ".join(options) or "Нет", ", ".join(dict.fromkeys(discounts)) or "Без скидок",
        rubles(known), rubles(advance), rubles(deposit), note,
    ]


class SheetsCRM:
    def __init__(self, spreadsheet_id, credentials_file, worksheet_name):
        self.spreadsheet_id = spreadsheet_id
        self.credentials_file = credentials_file
        self.worksheet_name = worksheet_name
        self.worksheet = None
        self.spreadsheet = None
        self.status_sheet = None
        self._lock = threading.RLock()
        self._status_lock = threading.Lock()
        self._status_cache = {}
        self._status_expires = 0.0

    def ensure_sheet_initialized(self):
        with self._lock:
            if self.worksheet is None:
                self.worksheet = self.ensure_tab(self.worksheet_name, validate=True)
            return self.worksheet

    def ensure_tab(self, title, *, validate=False):
        import gspread

        if self.spreadsheet is None:
            client = gspread.service_account(filename=self.credentials_file)
            client.set_timeout((5, 10))
            self.spreadsheet = client.open_by_key(self.spreadsheet_id)
        try:
            sheet = self.spreadsheet.worksheet(title)
        except gspread.WorksheetNotFound:
            sheet = self.spreadsheet.add_worksheet(title=title, rows=1000, cols=20)
        if sheet.col_count < 20 or (validate and sheet.row_count < 1000):
            sheet.resize(rows=max(sheet.row_count, 1000) if validate else sheet.row_count,
                         cols=max(sheet.col_count, 20))
        header = sheet.row_values(1)[:20]
        if not any(header):
            sheet.update(values=[HEADERS], range_name="A1:T1", value_input_option="RAW")
        elif header[:19] == APPLICATION_HEADERS and not any(header[19:]):
            sheet.update(values=[[HEADERS[-1]]], range_name="T1", value_input_option="RAW")
        elif header != HEADERS:
            raise ValueError("Заголовки таблицы отличаются от ожидаемых")
        sheet.freeze(rows=1)
        sheet.format("A1:T1", {"textFormat": {"bold": True},
                               "backgroundColor": {"red": 0.94, "green": 0.78, "blue": 0.55}})
        if validate:
            sheet.add_validation("C2:C1000", gspread.utils.ValidationConditionType.one_of_list,
                                 STATUSES, strict=False, showCustomUi=True)
        return sheet

    def find_row(self, inquiry_id):
        with self._lock:
            sheet = self.ensure_sheet_initialized()
            inquiry_id = int(inquiry_id)
            found = [index for index, value in enumerate(sheet.col_values(1), 1)
                     if index > 1 and str(value).strip() == str(inquiry_id)
                     and (inquiry_id != 1 or sheet.cell(index, 3).value != CHECK)]
            if len(found) > 1:
                raise ValueError("В таблице несколько строк с одним номером заявки")
            return found[0] if found else None

    def update_sheet_status(self, inquiry_id, status):
        with self._lock:
            index = self.find_row(inquiry_id)
            if index is not None:
                if status.startswith(REPLACED):
                    status = replacement_status(self.worksheet.cell(index, 3).value, status)
                self.worksheet.update_cell(index, 3, status)
                self.cache_status(inquiry_id, status)
            return index

    set_status = update_sheet_status

    def cache_status(self, inquiry_id, status):
        with self._status_lock:
            self._status_cache[int(inquiry_id)] = status

    def invalidate_statuses(self):
        with self._status_lock:
            self._status_expires = 0.0

    def fetch_sheet_statuses(self, inquiry_ids):
        if not inquiry_ids:
            return {}
        # A threading lock also provides single-flight to asyncio.to_thread callers
        # across different event loops, without blocking an event loop on I/O.
        with self._status_lock:
            now = time.monotonic()
            if now >= self._status_expires:
                try:
                    if self.status_sheet is None:
                        import gspread

                        client = gspread.service_account(filename=self.credentials_file)
                        client.set_timeout((1, 2))
                        self.status_sheet = client.open_by_key(self.spreadsheet_id).worksheet(self.worksheet_name)
                    rows = self.status_sheet.get("A2:C", value_render_option="UNFORMATTED_VALUE")
                    self._status_cache = {inquiry: row[2] for inquiry, (_, row) in indexed_rows(rows).items()}
                except Exception as error:
                    LOGGER.warning("Google Sheets status refresh failed (%s); using cached/local statuses", type(error).__name__)
                # Back off after failed reads too, so concurrent callers cannot flood a failing API.
                self._status_expires = time.monotonic() + SHEETS_STATUS_CACHE_TTL_SEC
            return {inquiry: self._status_cache[inquiry] for inquiry in map(int, inquiry_ids)
                    if inquiry in self._status_cache}

    def fetch_sheet_status(self, inquiry_id, row_number=None):
        # Resolve by application number because staff can move or sort rows.
        return self.fetch_sheet_statuses([inquiry_id]).get(inquiry_id)

    def append_inquiry_row(self, row, replaces=None, *, diagnostic=False):
        if len(row) < 19:
            raise ValueError("В заявке должно быть 19 полей")
        with self._lock:
            sheet = self.ensure_sheet_initialized()
            # A lost append response can leave a row in Sheets. Check its request
            # number before retrying either the append or the replacement update.
            index = None if diagnostic else self.find_row(row[0])
            if index is None:
                result = sheet.append_row(row[:19], value_input_option="USER_ENTERED", table_range="A1:S1",
                                          insert_data_option="INSERT_ROWS")
                address = result.get("updates", {}).get("updatedRange", "")
                match = re.search(r"!\$?A\$?(\d+)(?::|$)", address)
                index = int(match[1]) if match else (None if diagnostic else self.find_row(row[0]))
                if index is None:
                    raise RuntimeError("Таблица не вернула номер строки")
                if not diagnostic:
                    self.cache_status(row[0], row[2])
            if replaces:
                self.set_status(replaces, f"{REPLACED}{row[0]}")
            return index

    append = append_inquiry_row

    def archive_completed_sheet_rows(self, retention_days=35, *, now=None, pending_ids=(), fallback_rows=None, unparseable_rows=None):
        if retention_days < 1:
            raise ValueError("Срок архивации должен быть положительным")
        cutoff = (now or datetime.now(MOSCOW)).astimezone(MOSCOW) - timedelta(days=retention_days)
        with self._lock:
            sheet = self.ensure_sheet_initialized()
            candidates = defaultdict(dict)
            fallback_rows = fallback_rows or {}
            raw_rows = sheet.get("A2:T", value_render_option="UNFORMATTED_VALUE")
            valid = indexed_rows(raw_rows)
            for index, raw in enumerate(raw_rows, 2):
                if not raw or not any(raw) or len(raw) < 3 or raw[2] == CHECK:
                    continue
                row = list(raw[:20]) + [""] * max(0, 20-len(raw))
                value = str(row[0]).strip()
                inquiry = int(value) if re.fullmatch(r"[1-9][0-9]*", value) else None
                if inquiry in pending_ids:
                    continue
                year = archive_year(row, cutoff, fallback=fallback_rows.get(inquiry),
                                    unparseable_rows=unparseable_rows, row_number=index, worksheet=self.worksheet_name)
                # Never move ambiguous/duplicate or manually unnumbered rows automatically.
                if inquiry in valid and valid[inquiry][0] == index and year is not None:
                    candidates[year][inquiry] = row

            copied = {}
            for year, rows in sorted(candidates.items()):
                archive = self.ensure_tab(f"Архив {year}")
                saved_rows = archive.get("A2:T", value_render_option="UNFORMATTED_VALUE")
                existing = indexed_rows(saved_rows)
                present = {str(row[0]).strip() for row in saved_rows if row}
                new = {inquiry: row for inquiry, row in rows.items() if str(inquiry) not in present}
                if new:
                    archive.append_rows([["'" + cell if isinstance(cell, str) and cell else cell for cell in row]
                                         for row in new.values()], value_input_option="USER_ENTERED",
                                        table_range="A1:T1", insert_data_option="INSERT_ROWS")
                    copied.update(new)
                copied.update({inquiry: row for inquiry, row in rows.items()
                               if inquiry in existing and existing[inquiry][1] == row})

            # Re-resolve by ID and keep rows edited by staff since the copy.
            current = indexed_rows(sheet.get("A2:T", value_render_option="UNFORMATTED_VALUE"))
            deleted = sorted(((index, inquiry) for inquiry, (index, row) in current.items()
                              if copied.get(inquiry) == row), reverse=True)
            if deleted:
                requests = [{"deleteDimension": {"range": {"sheetId": sheet.id, "dimension": "ROWS",
                             "startIndex": index - 1, "endIndex": index}}} for index, _ in deleted]
                requests += [
                    {"appendDimension": {"sheetId": sheet.id, "dimension": "ROWS", "length": len(deleted)}},
                    {"setDataValidation": {
                        "range": {"sheetId": sheet.id, "startRowIndex": 1, "endRowIndex": 1000,
                                  "startColumnIndex": 2, "endColumnIndex": 3},
                        "rule": {"condition": {"type": "ONE_OF_LIST",
                                               "values": [{"userEnteredValue": s} for s in STATUSES]},
                                 "strict": False, "showCustomUi": True},
                    }},
                ]
                self.spreadsheet.batch_update({"requests": requests})
            remaining = indexed_rows(sheet.get("A2:C", value_render_option="UNFORMATTED_VALUE"))
            self.invalidate_statuses()
            return len(deleted), {inquiry: index for inquiry, (index, _) in remaining.items()}


    def scrub_archives(self, *, now, excluded_ids=(), fallback_rows=None):
        cutoff = now.astimezone(MOSCOW) - timedelta(days=60)
        with self._lock:
            for sheet in self.spreadsheet.worksheets():
                if not re.fullmatch(r"Архив [0-9]{4}", sheet.title):
                    continue
                if sheet.row_values(1)[:20] != HEADERS:
                    continue
                rows = indexed_rows(sheet.get("A2:T", value_render_option="UNFORMATTED_VALUE"))
                ranges = []
                for inquiry, (index, row) in rows.items():
                    if inquiry in excluded_ids or archive_year(row, cutoff, fallback=(fallback_rows or {}).get(inquiry)) is None:
                        continue
                    if any(row[3:6]):
                        ranges.append(f"D{index}:F{index}")
                    if any(row[18:20]):
                        ranges.append(f"S{index}:T{index}")
                if ranges:
                    sheet.batch_clear(ranges)


class MemoryCRM:
    """Offline recorder with the same append and replacement behavior."""

    def __init__(self):
        self.rows = []
        self._lock = threading.RLock()

    def set_status(self, inquiry_id, status):
        with self._lock:
            for index, row in enumerate(self.rows, 2):
                if row[0] == inquiry_id:
                    row[2] = replacement_status(row[2], status) if status.startswith(REPLACED) else status
                    return index
            return None

    def fetch_sheet_statuses(self, inquiry_ids):
        with self._lock:
            return {row[0]: row[2] for row in self.rows if row[0] in inquiry_ids}

    def fetch_sheet_status(self, inquiry_id, row_number=None):
        return self.fetch_sheet_statuses([inquiry_id]).get(inquiry_id)

    def append(self, row, replaces=None, *, diagnostic=False):
        with self._lock:
            index = next((i for i, existing in enumerate(self.rows, 2) if existing[0] == row[0]), None)
            if index is None:
                self.rows.append(list(row))
                index = len(self.rows) + 1
            if replaces:
                self.set_status(replaces, f"{REPLACED}{row[0]}")
            return index


def exporter_from_settings(settings):
    spreadsheet_id = settings.get("GOOGLE_SHEETS_ID")
    if not spreadsheet_id:
        return MemoryCRM()
    cred = settings.get("GOOGLE_CREDENTIALS_FILE") or "service_account.json"
    p = Path(cred)
    if not p.is_file():
        for candidate in (Path(__file__).resolve().parents[1] / cred, Path(__file__).resolve().parents[2] / cred):
            if candidate.is_file():
                cred = str(candidate)
                break
    return SheetsCRM(spreadsheet_id, cred,
                     settings.get("GOOGLE_WORKSHEET_NAME") or "Заявки")


def main():
    parser = argparse.ArgumentParser(description="Проверка экспорта заявок")
    parser.add_argument("--check", action="store_true", required=True)
    parser.parse_args()
    exporter = exporter_from_settings(local_settings())
    if isinstance(exporter, MemoryCRM):
        parser.exit(1, "Укажите GOOGLE_SHEETS_ID для проверки подключения.\n")
    now = datetime.now(MOSCOW)
    sample = {
        "client_name": "Анна (пример)", "client_phone": "+79990000000", "product": "bath",
        "start": now.isoformat(), "hours": 3, "selection": [0, 4, 2, 1, 1],
        "price": {"lines": [900000, 0, 650000, 350000], "reasons": []},
        "note": "Пример заявки для проверки подключения.",
    }
    row = build_sheet_row(1, now.timestamp(), sample)
    row[2] = CHECK
    try:
        index = exporter.append(row, diagnostic=True)
    except Exception as error:
        parser.exit(1, f"Подключение не подтверждено ({type(error).__name__}). Проверьте настройки и доступ к таблице.\n")
    print(f"Подключение подтверждено. Пример заявки записан в строку {index}.")


if __name__ == "__main__":
    main()
