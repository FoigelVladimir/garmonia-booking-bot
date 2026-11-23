"""Parsers for offline legacy exports; this module opens no network connections."""

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")
BOOKING_LABELS = ("Только баня", "Только коттедж", "Баня и коттедж")
NO_ANSWER_ALIASES = ("не дозвонились", "недозвон", "не берет трубку", "не взял", "перезвонить", "no_answer")
MONTHS = (
    r"январ[ья]|янв", r"феврал[ья]|февр?", r"март[а]?|мар", r"апрел[ья]|апр",
    r"ма[йя]", r"июн[ья]?", r"июл[ья]?", r"август[а]?|авг",
    r"сентябр[ья]|сент?|сен", r"октябр[ья]|окт", r"ноябр[ья]|нояб|ноя", r"декабр[ья]|дек",
)


def parse_sheet_status(status):
    text = " ".join(str(status or "").casefold().replace("ё", "е").split())
    if "заменена" in text or text in ("superseded", "replaced"):
        return "superseded"
    if text.startswith("отмен") or text == "cancelled":
        return "cancelled"
    if text in ("не пришел", "неявка", "no_show"):
        return "no_show"
    # The historical mixed label was terminal; do not guess which old lead was a genuine refusal.
    if text.startswith("отказ") or text in ("declined", "rejected"):
        return "declined"
    if text in NO_ANSWER_ALIASES:
        return "no_answer"
    if text in ("визит состоялся", "выполнена", "завершена", "completed"):
        return "completed"
    if text.startswith(("подтверждена", "бронь подтверждена", "аванс внесен")) or text == "confirmed":
        return "confirmed"
    if text.startswith(("в работе", "ждем аванс", "ожидание оплаты")) or text == "in_review":
        return "in_review"
    if text.startswith(("новая", "ожидает звонка", "отправлена")) or text == "new":
        return "new"
    if text in ("expired", "истек", "истекла"):
        return "expired"
    return None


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


def normalize_phone(value):
    text = str(value or "").strip().removeprefix("'")
    digits = re.sub(r"[^0-9]", "", text)
    if len(digits) == 10 and not text.startswith("+"):
        return "7" + digits
    if len(digits) == 11 and digits.startswith("8") and not text.startswith("+"):
        return "7" + digits[1:]
    return digits if 8 <= len(digits) <= 15 else ""
