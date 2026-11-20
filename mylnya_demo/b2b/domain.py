"""Compact widget requests and venue-local server pricing."""
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from mylnya_demo.pricing import ADVANCE, DAYTIME_RATE, GIFT_THRESHOLDS, HALL_IDS, HALLS, ITEMS, MODES, PREPARATIONS, RATES

UTC = timezone.utc
WINDOW = 14


class Stale(ValueError):
    pass


class Occupied(ValueError):
    pass


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def venue_config():
    return {
        "resources": [
            {"id": HALL_IDS[i], "name": HALLS[i], "format": MODES[mode], "rates": RATES[mode],
             "daytime": 0 if mode else DAYTIME_RATE, "buffer_minutes": 0,
             "disabled_options": [0, 1, 2, 3, 4, 12] if mode else []}
            for mode in range(2) for i in range(2)
        ],
        "options": ITEMS + tuple((name, 0, 1) for name in PREPARATIONS),
        "option_requires": {"12": (0, 1, 2, 3), "13": (5,)},
        "h0": 10, "hc": 16, "max_guests": 15, "max_duration": 12,
        "min_duration": 2, "prepay": ADVANCE, "gift_thresholds": GIFT_THRESHOLDS,
        "birthday_min": 3, "birthday_percent": 10, "accessibility_percent": 15,
    }


@dataclass(frozen=True)
class Request:
    version: int
    day: date
    resource: int | None = None
    hour: int = 0
    duration: int = 0
    guests: int = 0
    options: tuple = ()
    promo: int = 0

    @classmethod
    def parse(cls, payload):
        if not isinstance(payload, str) or not payload.isascii() or not 0 < len(payload) <= 64:
            raise ValueError("Некорректный запрос виджета.")
        if match := re.fullmatch(r"s\|v([1-9][0-9]{0,8})\|([0-9]{6})", payload):
            version, day = match.groups()
            return cls(int(version), short_day(day))
        match = re.fullmatch(
            r"b\|v([1-9][0-9]{0,8})\|([0-9]{1,2})\|([0-9]{6})\|([0-9]{1,2})\|"
            r"([0-9]{1,2})\|([0-9]{1,2})\|(-|[0-9]{1,2}:[0-9]{1,2}(?:,[0-9]{1,2}:[0-9]{1,2})*)\|(-|[12])",
            payload,
        )
        if not match:
            raise ValueError("Некорректный запрос виджета.")
        version, resource, day, hour, duration, guests, packed, promo = match.groups()
        options = () if packed == "-" else tuple(tuple(map(int, p.split(":"))) for p in packed.split(","))
        if len({index for index, _ in options}) != len(options):
            raise ValueError("Проверьте выбранные опции.")
        return cls(int(version), short_day(day), int(resource), int(hour), int(duration),
                   int(guests), options, 0 if promo == "-" else int(promo))


def short_day(value):
    return date(2000 + int(value[:2]), int(value[2:4]), int(value[4:]))


def local_hour(day, hour, zone):
    return datetime.combine(day, time(), zone) + timedelta(hours=hour)


def quote(tenant, request, now):
    zone = ZoneInfo(tenant["timezone"])
    config = tenant["config_json"]
    if request.version != tenant["config_version"] or request.day < now.astimezone(zone).date():
        raise Stale
    h0, hc = config["h0"], config["hc"]
    if not (request.resource is not None and 0 <= request.resource < len(config["resources"])
            and h0 <= request.hour < h0 + hc
            and config["min_duration"] <= request.duration <= config["max_duration"]
            and request.hour + request.duration <= h0 + hc
            and 1 <= request.guests <= config["max_guests"]):
        raise ValueError("Проверьте зал, время и число гостей.")
    start = local_hour(request.day, request.hour, zone)
    if start.astimezone(UTC) <= now:
        raise Stale
    end = local_hour(request.day, request.hour + request.duration, zone)
    resource = config["resources"][request.resource]
    weekday = request.day.weekday()
    hours = range(request.hour, request.hour + request.duration)
    daily = bool(resource.get("daytime") and weekday < 4 and request.guests <= 6
                 and any(11 <= h < 16 for h in hours))
    rates = [resource["daytime"] if daily and 11 <= h < 16 else resource["rates"][
        int((request.duration == 2 and not daily) or weekday >= 5 or weekday == 4 and h >= 15)]
        for h in hours]
    promos = []
    if daily:
        promos.append({"code": "daytime"})
    else:
        gifts = [i for i in config["gift_thresholds"] if i <= request.duration]
        if gifts:
            promos.append({"code": "8+2" if len(gifts) == 2 else "4+1", "amount": sum(rates[i - 1] for i in gifts)})
    rent = sum(rates) - sum(p.get("amount", 0) for p in promos)
    if request.promo == 1 and not daily and request.duration >= config["birthday_min"]:
        discount = rent * config["birthday_percent"] // 100
        rent -= discount
        promos.append({"code": "birthday", "amount": discount})
    if request.promo == 2:
        promos.append({"code": "accessibility", "requires_confirmation": True})
    options = []
    selected = dict(request.options)
    for index, quantity in request.options:
        required = config.get("option_requires", {}).get(str(index))
        if (index >= len(config["options"]) or not 1 <= quantity <= config["options"][index][2]
                or index in resource.get("disabled_options", []) or required and not any(selected.get(i) for i in required)):
            raise ValueError("Проверьте количество дополнений.")
        name, price, _ = config["options"][index]
        options.append({"index": index, "name": name, "quantity": quantity, "amount": price * quantity})
    total = rent + sum(item["amount"] for item in options)
    return {"resource": resource, "start": start.astimezone(UTC), "end": end.astimezone(UTC),
            "buffer_end": end.astimezone(UTC) + timedelta(minutes=resource["buffer_minutes"]),
            "options": options, "promos": promos, "total": total, "prepay": min(config["prepay"], total)}
