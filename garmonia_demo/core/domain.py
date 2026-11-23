"""Booking inputs shared by adapters."""
import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Gone(Exception):
    pass


class Conflict(ValueError):
    def __init__(self, message, resources=()):
        super().__init__(message)
        self.resources = resources


@dataclass(frozen=True)
class Allocation:
    resource: str
    start: datetime
    end: datetime


def cottage_times(tenant):
    config = tenant["config_json"].get("resources", {}).get("cottage", {})
    return time.fromisoformat(config.get("check_in", "16:00")), time.fromisoformat(config.get("check_out", "12:00"))


def cottage_allocation(tenant, day, nights):
    if nights < 1:
        raise ValueError("Укажите хотя бы одну ночь.")
    zone = ZoneInfo(tenant["timezone"])
    check_in, check_out = cottage_times(tenant)
    return Allocation("cottage", datetime.combine(day, check_in, zone),
                      datetime.combine(day + timedelta(days=nights), check_out, zone))


def visit_type(service):
    return {"bath": "bathhouse", "cottage": "cottage", "both": "joint"}[service]


def joint_times(allocations):
    return tuple(f'{"Баня" if item.resource == "bath" else "Коттедж"} · '
                 f"{item.start:%d.%m.%Y %H:%M} — {item.end:%d.%m.%Y %H:%M}"
                 for item in allocations)


@dataclass(frozen=True)
class Draft:
    service: str
    day: date
    summary: str
    total: int | None
    advance: int | None
    allocations: tuple[Allocation, ...] = ()
    start: datetime | None = None
    end: datetime | None = None


def format_amount(amount):
    rubles, kopecks = divmod(amount, 100)
    fraction = f",{kopecks:02d}" if kopecks else ""
    return f"{rubles:,}".replace(",", " ") + fraction + " ₽"
