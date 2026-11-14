"""Spreadsheet columns and archive rules for the Omsk venue."""

from datetime import datetime, timedelta

from garmonia_demo.storage.sheets_crm import NEW, SheetsCRM, parse_sheet_status, safe_text

from mylnya_demo.pricing import ZONE

HEADERS = [
    "Номер заявки", "Дата и время обращения", "Статус заявки", "Имя клиента",
    "Номер телефона", "Источник", "Зал и формат", "Дата и время визита",
    "Длительность, ч", "Гостей", "Дополнения", "Подготовка",
    "Окончание визита", "Зал", "Акции и скидки",
    "Итого, ₽", "Предоплата, ₽", "К доплате, ₽", "Пожелание клиента", "Заметка администратора",
]
STAMP = "%d.%m.%Y в %H:%M"


def inquiry_row(inquiry_id, created_at, snapshot):
    start = datetime.fromisoformat(snapshot["start"]).astimezone(ZONE)
    end = datetime.fromisoformat(snapshot["end"]).astimezone(ZONE)
    extras = ", ".join(f"{name} × {quantity} ({cost} ₽)" for name, quantity, cost in snapshot["extras"])
    discounts = ", ".join(f"{label}: −{snapshot[key]} ₽" for label, key in
                          ((("8+2" if snapshot.get("gift_hours") == 2 else "4+1"), "free"),
                           ("День рождения", "birthday")) if snapshot[key])
    return [inquiry_id, datetime.fromtimestamp(created_at, ZONE).strftime(STAMP), NEW,
            safe_text(snapshot["client_name"]), "'" + snapshot["client_phone"], "Браузерный стенд",
            f"{snapshot['hall']} / {snapshot['format']}", start.strftime(STAMP),
            snapshot["hours"], snapshot["guests"], extras, ", ".join(snapshot["preparation"]),
            end.strftime(STAMP), snapshot["hall"], discounts,
            snapshot["total"], snapshot["advance"], max(0, snapshot["total"] - snapshot["advance"]),
            safe_text(snapshot["note"])]


class MylnyaSheets(SheetsCRM):
    headers = HEADERS
    timezone = ZONE

    @staticmethod
    def archive_year(row, cutoff, *, fallback=None, unparseable_rows=None, row_number=None, worksheet=None):
        if parse_sheet_status(row[2]) not in (
            "new", "no_answer", "in_review", "confirmed", "completed",
            "declined", "cancelled", "no_show", "superseded",
        ):
            return None
        dates = []
        for index, key in ((1, "created_at"), (12, "end")):
            value = row[index]
            try:
                moment = (datetime(1899, 12, 30, tzinfo=ZONE) + timedelta(days=value)
                          if type(value) in (int, float) else datetime.strptime(value, STAMP).replace(tzinfo=ZONE))
            except (TypeError, ValueError, OverflowError):
                if not fallback:
                    if unparseable_rows is not None:
                        unparseable_rows.append({"worksheet": worksheet, "row": row_number,
                                                 "cells": [{"column": "B" if index == 1 else "M"}]})
                    return None
                moment = (datetime.fromtimestamp(fallback[key], ZONE) if index == 1 else
                          datetime.fromisoformat(fallback["snapshot"][key]).astimezone(ZONE))
            dates.append(moment)
        return dates[0].year if max(dates) < cutoff else None
