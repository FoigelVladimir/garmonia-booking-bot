"""Export booking requests to the reception team's spreadsheet."""

import argparse
import re
import threading
import time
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
SHEET_DATE = r"(?:\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4})"


def sheet_datetime(value):
    text = str(value).strip().replace(" в ", " ")
    for pattern in ("%d.%m.%Y %H:%M", "%Y-%m-%d %H:%M", "%d.%m.%Y", "%Y-%m-%d"):
        try:
            result = datetime.strptime(text, pattern).replace(tzinfo=MOSCOW)
        except ValueError:
            continue
        return result if "%H" in pattern else result + timedelta(days=1)
    return None


def archive_year(row, cutoff, *, invalid_dates=None):
    status = str(row[2]).strip()
    closed = (status in (COMPLETED, DECLINED, CANCELLED, CANCELLED_BY_CLIENT)
              or REPLACED_LABEL in status)
    if not closed and status not in (NEW, IN_PROGRESS, CONFIRMED, *LEGACY_OPEN):
        return None
    created = sheet_datetime(row[1])
    if created is None:
        if invalid_dates is not None:
            invalid_dates.append({"inquiry_id": int(row[0]), "fields": ["created_at"]})
        return None
    if created >= cutoff:
        return None
    category = row[6]
    bath = sheet_datetime(row[7])
    cottage = str(row[12])
    checkout = re.search(rf"выезд\s+({SHEET_DATE})", cottage, re.I)
    arrival = re.search(rf"заезд\s+({SHEET_DATE})", cottage, re.I)
    nights = re.search(r"(?:суток|ночей):\s*(\d+)", cottage, re.I)
    leave = sheet_datetime(checkout[1]) if checkout else None
    if not checkout and arrival and nights:
        start = sheet_datetime(arrival[1])
        count = int(nights[1])
        if start and 1 <= count <= 30:
            leave = start + timedelta(days=count)
    if category not in BOOKING_LABELS:
        return None
    missing_dates = []
    if category != BOOKING_LABELS[1] and bath is None:
        missing_dates.append("bath_date")
    if category != BOOKING_LABELS[0] and leave is None:
        missing_dates.append("checkout_date")
    if missing_dates:
        if invalid_dates is not None:
            invalid_dates.append({"inquiry_id": int(row[0]), "fields": missing_dates})
        return None
    visits = [date for date in (bath, leave) if date is not None]
    if any(date >= cutoff for date in visits) or (not closed and not visits):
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
        self._statuses = None
        self._statuses_until = 0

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
                try:
                    self.worksheet.update_cell(index, 3, status)
                finally:
                    self.invalidate_status_cache()
            return index

    set_status = update_sheet_status

    def invalidate_status_cache(self):
        with self._status_lock:
            self._statuses = None
            self._statuses_until = 0

    def fetch_sheet_statuses(self, inquiry_ids):
        ids = set(inquiry_ids)
        if not ids:
            return {}
        with self._status_lock:
            if self._statuses is None or time.monotonic() >= self._statuses_until:
                if self.status_sheet is None:
                    import gspread

                    client = gspread.service_account(filename=self.credentials_file)
                    client.set_timeout((1, 2))
                    self.status_sheet = client.open_by_key(self.spreadsheet_id).worksheet(self.worksheet_name)
                rows = self.status_sheet.get("A2:C", value_render_option="UNFORMATTED_VALUE")
                statuses = {int(str(row[0]).strip()): row[2] for row in rows
                            if len(row) >= 3 and re.fullmatch(r"[1-9][0-9]*", str(row[0]).strip())
                            and row[2] != CHECK}
                self._statuses = statuses
                self._statuses_until = time.monotonic() + 30
            return {inquiry: status for inquiry, status in self._statuses.items() if inquiry in ids}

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
                try:
                    result = sheet.append_row(row[:19], value_input_option="USER_ENTERED", table_range="A1:S1",
                                              insert_data_option="INSERT_ROWS")
                finally:
                    self.invalidate_status_cache()
                address = result.get("updates", {}).get("updatedRange", "")
                match = re.search(r"!\$?A\$?(\d+)(?::|$)", address)
                index = int(match[1]) if match else (None if diagnostic else self.find_row(row[0]))
                if index is None:
                    raise RuntimeError("Таблица не вернула номер строки")
            if replaces:
                self.set_status(replaces, f"{REPLACED}{row[0]}")
            return index

    append = append_inquiry_row

    def archive_completed_sheet_rows(self, retention_days=35, *, now=None, pending_ids=(), invalid_dates=None):
        if retention_days < 1:
            raise ValueError("Срок архивации должен быть положительным")
        cutoff = (now or datetime.now(MOSCOW)).astimezone(MOSCOW) - timedelta(days=retention_days)
        with self._lock:
            sheet = self.ensure_sheet_initialized()
            candidates = defaultdict(dict)
            for inquiry, (_, row) in indexed_rows(sheet.get("A2:T", value_render_option="UNFORMATTED_VALUE")).items():
                if inquiry not in pending_ids and (year := archive_year(row, cutoff, invalid_dates=invalid_dates)) is not None:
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
                try:
                    self.spreadsheet.batch_update({"requests": requests})
                finally:
                    self.invalidate_status_cache()
            remaining = indexed_rows(sheet.get("A2:C", value_render_option="UNFORMATTED_VALUE"))
            return len(deleted), {inquiry: index for inquiry, (index, _) in remaining.items()}


    def scrub_archives(self, *, now, excluded_ids=()):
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
                    if inquiry in excluded_ids or archive_year(row, cutoff) is None:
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
