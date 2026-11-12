"""Export booking requests to the reception team's spreadsheet."""

import argparse
import re
import threading
from pathlib import Path
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from garmonia_demo.domain.pricing import visit_totals
from garmonia_demo.telegram.transport import local_settings


HEADERS = [
    "Номер заявки", "Дата и время обращения", "Статус заявки", "Имя клиента",
    "Номер телефона", "Профиль в Телеграме", "Что бронируют", "Дата и время бани",
    "Длительность бани (часов)", "Гостей в бане", "Банный чан", "Программа парения",
    "Бронь коттеджа", "Дополнения к коттеджу", "Применённые скидки",
    "Предварительная сумма, ₽", "Сумма предоплаты, ₽", "Возвратный залог, ₽",
    "Комментарий или вопрос клиента",
]
NEW = "Новая (позвонить клиенту)"
CHECK = "Проверка подключения таблицы"
IN_PROGRESS = "В работе (связались с клиентом)"
CONFIRMED = "Бронь подтверждена"
CANCELLED = "Отменена"
CANCELLED_BY_CLIENT = "Отменена клиентом"
REPLACED = "Заменена новой заявкой №"
STATUSES = [NEW, IN_PROGRESS, CONFIRMED, CANCELLED, CANCELLED_BY_CLIENT]


def replacement_status(current, replacement):
    original = (current or "").split(" -> ", 1)[0]
    if original in (IN_PROGRESS, CONFIRMED):
        return f"{original} -> {replacement}"
    return replacement


def status_badge(status):
    text = (status or "").casefold()
    if "заменена новой заявкой" in text:
        return "Заявка заменена новой"
    if text.startswith("отменена"):
        return "❌ Заявка отменена"
    if text.startswith("в работе") or "связались" in text:
        return "📞 Администратор связался с вами (в обработке)"
    if text.startswith("бронь подтверждена") or "подтвержден" in text:
        return "✅ Бронь подтверждена администратором"
    return "🟢 Доставлена администратору (ожидает звонка)"

MOSCOW = ZoneInfo("Europe/Moscow")
TUBS = ("Без чана", "База", "Гармония", "Бодрость")
TREATMENTS = ("Без парения", "Классика", "Детокс")
BOOKING_LABELS = ("Только баня", "Только коттедж", "Баня и коттедж")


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
        self.status_sheet = None
        self._lock = threading.RLock()

    def ensure_sheet_initialized(self):
        if self.worksheet is not None:
            return self.worksheet
        import gspread

        client = gspread.service_account(filename=self.credentials_file)
        client.set_timeout((5, 10))
        spreadsheet = client.open_by_key(self.spreadsheet_id)
        try:
            sheet = spreadsheet.worksheet(self.worksheet_name)
        except gspread.WorksheetNotFound:
            sheet = spreadsheet.add_worksheet(title=self.worksheet_name, rows=1000, cols=20)
        header = sheet.row_values(1)[:len(HEADERS)]
        if not any(header):
            sheet.freeze(rows=1)
            sheet.format("A1:S1", {"textFormat": {"bold": True},
                                   "backgroundColor": {"red": 0.94, "green": 0.78, "blue": 0.55}})
            sheet.update(values=[HEADERS], range_name="A1:S1", value_input_option="RAW")
        elif header != HEADERS:
            raise ValueError("Заголовки таблицы отличаются от ожидаемых")
        sheet.add_validation("C2:C", gspread.utils.ValidationConditionType.one_of_list,
                             STATUSES, strict=False, showCustomUi=True)
        self.worksheet = sheet
        return sheet

    def find_row(self, inquiry_id):
        with self._lock:
            sheet = self.ensure_sheet_initialized()
            for cell in sheet.findall(re.compile(f"^{int(inquiry_id)}$"), in_column=1):
                if cell.row > 1 and (inquiry_id != 1 or sheet.cell(cell.row, 3).value != CHECK):
                    return cell.row
            return None

    def set_status(self, inquiry_id, status):
        with self._lock:
            index = self.find_row(inquiry_id)
            if index is not None:
                if status.startswith(REPLACED):
                    status = replacement_status(self.worksheet.cell(index, 3).value, status)
                self.worksheet.update_cell(index, 3, status)
            return index

    def fetch_sheet_statuses(self, inquiry_ids):
        with self._lock:
            if not inquiry_ids:
                return {}
            if self.status_sheet is None:
                import gspread

                client = gspread.service_account(filename=self.credentials_file)
                client.set_timeout((1, 2))
                self.status_sheet = client.open_by_key(self.spreadsheet_id).worksheet(self.worksheet_name)
            ids = {str(value) for value in inquiry_ids}
            rows = self.status_sheet.get("A2:C", value_render_option="UNFORMATTED_VALUE")
            return {int(row[0]): row[2] for row in rows
                    if len(row) >= 3 and str(row[0]) in ids and row[2] != CHECK}

    def fetch_sheet_status(self, inquiry_id, row_number=None):
        # Resolve by application number because staff can move or sort rows.
        return self.fetch_sheet_statuses([inquiry_id]).get(inquiry_id)

    def append(self, row, replaces=None, *, diagnostic=False):
        with self._lock:
            sheet = self.ensure_sheet_initialized()
            # A lost append response can leave a row in Sheets. Check its request
            # number before retrying either the append or the replacement update.
            index = None if diagnostic else self.find_row(row[0])
            if index is None:
                result = sheet.append_row(row, value_input_option="USER_ENTERED", table_range="A1:S",
                                          insert_data_option="INSERT_ROWS")
                address = result.get("updates", {}).get("updatedRange", "")
                match = re.search(r"!\$?A\$?(\d+)(?::|$)", address)
                index = int(match[1]) if match else (None if diagnostic else self.find_row(row[0]))
                if index is None:
                    raise RuntimeError("Таблица не вернула номер строки")
            if replaces:
                self.set_status(replaces, f"{REPLACED}{row[0]}")
            return index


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
