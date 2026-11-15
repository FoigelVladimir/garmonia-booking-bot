"""Venue-local booking rules and the versioned widget_query contract."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Asia/Omsk")
HALLS = ("Никитична", "Мироновна", "Любая свободная")
HALL_IDS = ("nikitichna", "mironovna", "any")
MODES = ("Баня с парной", "Беседка Комфорт")
MODE_IDS = ("banya", "besedka")
ADVANCE = 1500
HORIZON = 30
# Name, rubles, max quantity. Category boundaries match the widget.
ITEMS = (
    ("Веник Берёза", 400, 10),
    ("Веник Липа", 600, 10),
    ("Веник Дуб", 650, 10),
    ("Веник Дуб Канадский", 700, 10),
    ("Аренда веера для парной", 500, 1),
    ("Уголь для мангала", 350, 5),
    ("Жидкость для розжига", 200, 3),
    ("Набор посуды (на 6 персон)", 200, 4),
    ("Простыня (аренда)", 150, 15),
    ("Полотенце (аренда)", 150, 15),
    ("Тапочки одноразовые", 100, 15),
    ("Банная шапка", 300, 15),
)
PREPARATIONS = ("Запарить веники к приезду", "Разжечь угли к приезду")
RATES = ((3000, 3500), (2300, 2800))
DAYTIME_RATE = 1500
GIFT_THRESHOLDS = (5, 10)
BIRTHDAY_MIN_HOURS = 3
BIRTHDAY_CONFIRMATION = "Скидку подтвердит администратор."


@dataclass(frozen=True)
class Visit:
    hall: int = 0
    mode: int = 0
    offset: int = 0
    hour: int = 18
    duration: int = 3
    guests: int = 6
    birthday: int = 0
    quantities: tuple[int, ...] = (0,) * len(ITEMS)
    preparation: int = 0
    accessibility_discount: bool = False

    def __post_init__(self):
        fields = (self.hall, self.mode, self.offset, self.hour, self.duration, self.guests, self.birthday)
        limits = ((0, len(HALLS) - 1), (0, 1), (0, HORIZON), (10, 24), (2, 12), (1, 15), (0, 1))
        if any(type(value) is not int or not low <= value <= high
               for value, (low, high) in zip(fields, limits, strict=True)):
            raise ValueError("Проверьте зал, формат, дату, время и число гостей.")
        if self.hour + self.duration > 26:
            raise ValueError("Визит должен закончиться до 02:00.")
        if len(self.quantities) != len(ITEMS) or any(
            type(quantity) is not int or not 0 <= quantity <= item[2]
            for quantity, item in zip(self.quantities, ITEMS, strict=True)
        ):
            raise ValueError("Проверьте количество дополнений.")
        if self.mode and any(self.quantities[:5]):
            raise ValueError("Веники и веер доступны только для бани с парной.")
        allowed = int(not self.mode and any(self.quantities[:4])) + 2 * int(bool(self.quantities[5]))
        if type(self.preparation) is not int or not 0 <= self.preparation <= 3 or self.preparation & ~allowed:
            raise ValueError("Подготовка доступна при выборе веников или угля.")

    def start(self, base_day):
        return datetime.combine(base_day + timedelta(days=self.offset), time(), ZONE) + timedelta(hours=self.hour)

    def payload(self):
        fields = (self.hall, self.mode, self.offset, self.hour, self.duration, self.guests,
                  self.birthday, *self.quantities, self.preparation | (4 * self.accessibility_discount))
        return "m1|" + "|".join(map(str, fields))

    @classmethod
    def from_payload(cls, payload):
        if not isinstance(payload, str) or not payload.isascii() or len(payload) > 64:
            raise ValueError("Некорректный запрос виджета.")
        version, *fields = payload.split("|")
        if version != "m1" or len(fields) != 20 or any(
            not field.isdecimal() or len(field) > 2 or (len(field) == 2 and field[0] == "0")
            for field in fields
        ):
            raise ValueError("Некорректный запрос виджета.")
        values = tuple(map(int, fields))
        flags = values[-1]
        if flags > 7:
            raise ValueError("Некорректный запрос виджета.")
        return cls(*values[:7], quantities=values[7:-1], preparation=flags & 3,
                   accessibility_discount=bool(flags & 4))


def price(visit, base_day):
    weekday = (base_day + timedelta(days=visit.offset)).weekday()
    hours = range(visit.hour, visit.hour + visit.duration)
    daily = visit.mode == 0 and weekday < 4 and visit.guests <= 6 and any(11 <= hour < 16 for hour in hours)
    weekday_rate, weekend_rate = RATES[visit.mode]
    rates = tuple(
        DAYTIME_RATE if daily and 11 <= hour < 16 else
        weekend_rate if (visit.duration == 2 and not daily) or weekday >= 5 or (weekday == 4 and hour >= 15)
        else weekday_rate
        for hour in hours
    )
    rent = sum(rates)
    gift_hours = 0 if daily else sum(visit.duration >= threshold for threshold in GIFT_THRESHOLDS)
    free = sum(rates[threshold - 1] for threshold in GIFT_THRESHOLDS[:gift_hours])
    birthday = (rent - free) // 10 if visit.birthday and not daily and visit.duration >= BIRTHDAY_MIN_HOURS else 0
    extras = [quantity * item[1] for quantity, item in zip(visit.quantities, ITEMS, strict=True)]
    total = rent - free - birthday + sum(extras)
    return {"rates": rates, "rent": rent, "daily": daily, "free": free, "gift_hours": gift_hours, "birthday": birthday,
            "extras": extras, "total": total, "per_guest": (total * 2 + visit.guests) // (2 * visit.guests)}
