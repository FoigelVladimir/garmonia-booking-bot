"""Spreadsheet columns and archive rules for the Omsk venue."""

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from garmonia_demo.application.booking_pilot import BookingPilot
from garmonia_demo.storage.sheets_crm import NEW, MonthlySheetsCRM, parse_sheet_status, safe_text

from mylnya_demo.pricing import BIRTHDAY_CONFIRMATION, ZONE

HEADERS = [
    "Номер заявки", "Дата и время обращения", "Статус заявки", "Имя клиента",
    "Номер телефона", "Источник", "Зал и формат", "Дата и время визита",
    "Длительность, ч", "Гостей", "Дополнения", "Подготовка",
    "Окончание визита", "Зал", "Акции и скидки",
    "Итого, ₽", "Предоплата, ₽", "К доплате, ₽", "Пожелание клиента", "Заметка администратора",
]
STAMP = "%d.%m.%Y в %H:%M"


def local_stamp(value):
    if type(value) in (int, float):
        return datetime(1899, 12, 30, tzinfo=ZONE) + timedelta(days=value)
    return datetime.strptime(value, STAMP).replace(tzinfo=ZONE)


def optional_stamp(value):
    try:
        return local_stamp(value)
    except (TypeError, ValueError, OverflowError):
        return None


def inquiry_row(inquiry_id, created_at, snapshot, *, source):
    start = datetime.fromisoformat(snapshot["start"]).astimezone(ZONE)
    end = datetime.fromisoformat(snapshot["end"]).astimezone(ZONE)
    extras = ", ".join(f"{name} × {quantity} ({cost} ₽)" for name, quantity, cost in snapshot["extras"])
    discounts = []
    if snapshot["free"]:
        gift = "8+2" if snapshot.get("gift_hours") == 2 else "4+1"
        discounts.append(f"{gift}: −{snapshot['free']} ₽")
    if snapshot["birthday"]:
        discounts.append(f"День рождения: −{snapshot['birthday']} ₽. {BIRTHDAY_CONFIRMATION}")
    if snapshot.get("accessibility_discount"):
        discounts.append("Скидка 15% для гостей с инвалидностью: уточнит администратор")
    return [inquiry_id, datetime.fromtimestamp(created_at, ZONE).strftime(STAMP), NEW,
            safe_text(snapshot["client_name"]), "'" + snapshot["client_phone"], source,
            f"{snapshot['hall']} / {snapshot['format']}", start.strftime(STAMP),
            snapshot["hours"], snapshot["guests"], extras, ", ".join(snapshot["preparation"]),
            end.strftime(STAMP), snapshot["hall"], ", ".join(discounts),
            snapshot["total"], snapshot["advance"], max(0, snapshot["total"] - snapshot["advance"]),
            safe_text(snapshot["note"])]


class MylnyaSheets(MonthlySheetsCRM):
    headers = HEADERS
    timezone = ZONE
    template_title = "_ШАБЛОН_МЫЛЬНЯ"
    monthly_headers = [*HEADERS, "Канал заявки", "Тип и надежность клиента", "Оценка клиента", "К доплате, ₽"]

    def existing_order(self, inquiry_id, title):
        # An interrupted delivery may already have written to the old flat tab.
        return self.locate(inquiry_id)

    def write_rating(self, inquiry_id, stars, title):
        if title != self.worksheet_name:
            return super().write_rating(inquiry_id, stars, title)
        with self._lock:
            entry = self.locate(inquiry_id, title)
            if entry is None:
                return False
            sheet = self.spreadsheet.worksheet(title)
            header = self.monthly_headers[22]
            if sheet.col_count < 23:
                sheet.resize(cols=23)
            values = sheet.row_values(1)
            if len(values) >= 23 and values[22] not in ("", header):
                raise ValueError("Столбец W старой вкладки занят")
            if len(values) < 23 or not values[22]:
                if sheet.col_values(23):
                    raise ValueError("Столбец W старой вкладки занят")
                sheet.update_cell(1, 23, header)
            sheet.update_cell(entry[1], 23, f"{stars} ⭐️")
            return True

    @staticmethod
    def archive_year(row, cutoff, *, fallback=None, unparseable_rows=None, row_number=None, worksheet=None):
        if parse_sheet_status(row[2]) not in (
            "new", "no_answer", "in_review", "confirmed", "completed",
            "declined", "cancelled", "no_show", "superseded",
        ):
            return None
        dates = []
        for index, key in ((1, "created_at"), (12, "end")):
            moment = optional_stamp(row[index])
            if moment is None:
                if not fallback:
                    if unparseable_rows is not None:
                        unparseable_rows.append({"worksheet": worksheet, "row": row_number,
                                                 "cells": [{"column": "B" if index == 1 else "M"}]})
                    return None
                moment = (datetime.fromtimestamp(fallback[key], ZONE) if index == 1 else
                          datetime.fromisoformat(fallback["snapshot"][key]).astimezone(ZONE))
            dates.append(moment)
        return dates[0].year if max(dates) < cutoff else None


class MylnyaBookingPilot(BookingPilot):
    def __init__(self, repository, crm, settings):
        quotes = SimpleNamespace(timezone=ZONE)
        config = {key.removeprefix("MYLNYA_"): value for key, value in settings.items()
                  if key.startswith("MYLNYA_")}
        config["GUEST_MEMO_PATH"] = Path(__file__).parent / (config.get("GUEST_MEMO_PATH") or "guest_memo.json")
        super().__init__(repository, crm, quotes, config)

    def booking_window(self, snapshot):
        return tuple(datetime.fromisoformat(snapshot[key]).astimezone(ZONE) for key in ("start", "end"))

    def notification_sheet(self, title):
        return title == self.crm.worksheet_name or super().notification_sheet(title)

    @staticmethod
    def manual_activity(row):
        created = optional_stamp(row[1])
        end = optional_stamp(row[12]) if len(row) > 12 else None
        if end is None and len(row) > 8 and type(row[8]) in (int, float):
            if start := optional_stamp(row[7]):
                end = start + timedelta(hours=row[8])
        return created, end
