"""Versioned prices for the Garmonia demo."""

import json
from pathlib import Path
from datetime import timedelta


CATALOG_PATH = Path(__file__).resolve().parents[1] / "config" / "catalog.json"

BATH_RULES_TEXT = (
    "📋 Правила отдыха «Гармония»\n\n"
    "⏰ Аренда бани: минимальное время бронирования — от 3 часов; в базовый тариф включено "
    "до 5 взрослых гостей (доплата с 6-го гостя — 500 ₽/чел., максимум до 8 гостей).\n\n"
    "⏰ Коттедж: заезд с 16:00, выезд до 12:00 по местному времени (ранний заезд и поздний выезд — по согласованию "
    "с менеджером; летом бронь от 2 суток).\n🐾 С собакой: +1 000 ₽ к проживанию и +3 000 ₽ к возвратному залогу.\n\n"
    "💳 Бронирование и залог: предоплата за баню — 3 000 ₽; за коттедж — 30% от стоимости "
    "проживания + возвратный залог 20 000 ₽ при заезде.\n\n"
    "🍃 Скидки: именинникам −15% на аренду бани (по документу); при бронировании бани и коттеджа "
    "вместе — скидка 15% на баню; от 3 суток проживания — скидка на коттедж.\n\n"
    "🚫 Порядок посещения: в парной и чане запрещено использовать мёд, кофейную гущу, скрабы, "
    "масла и красящие составы; курение внутри помещений запрещено."
)


def load_catalog():
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def price_terms(catalog):
    hours = catalog["visit"]["hours"]
    return {
        "base": [hours * item["hourly_amount"] for item in catalog["tariff_profiles"]],
        "hourly": [item["hourly_amount"] for item in catalog["tariff_profiles"]],
        "included": catalog["guest_pricing"]["included_paying_guests"],
        "extra": catalog["guest_pricing"]["extra_guest_amount"],
        "tub": [item["amount"] for item in catalog["tubs"]],
        "treatment": [0] + [item["amount"] for item in catalog["treatments"]["items"]],
        "advance": catalog["advance"]["amount"],
        "minGuests": catalog["visit"]["min_adult_guests"],
        "maxGuests": catalog["visit"]["max_adult_guests"],
        "discounts": [0, catalog["birthday_bath_discount_percent"], catalog["cottage_bath_discount_percent"]],
        "cottage": catalog["cottage"],
        "hours": hours,
        "minutes": [0] + [item["minutes_per_recipient"] for item in catalog["treatments"]["items"]],
        "boundaries": [int(value[:2]) * 2 for value in catalog["visit"]["weekday_boundaries"]],
    }


def calculate(terms, selection, hours=3):
    """Return money in kopecks and the approximate share in whole rubles."""
    profile, guests, tub, treatment, recipients = selection
    if any(type(value) is not int for value in selection) or not isinstance(hours, int):
        raise ValueError("Selection requires integer codes")
    if not (
        0 <= profile < len(terms["base"])
        and terms["minGuests"] <= guests <= terms["maxGuests"]
        and 0 <= tub < len(terms["tub"])
        and 0 <= treatment < len(terms["treatment"])
        and 0 <= recipients <= guests
        and (treatment == 0) == (recipients == 0)
        and 3 <= hours <= 8
    ):
        raise ValueError("Selection is outside the demo catalog")

    extra_fee = max(0, guests - terms["included"]) * terms["extra"]
    treatment_fee = recipients * terms["treatment"][treatment]
    hourly = terms["base"][profile] // 3
    base = hourly * hours
    lines = [
        base,
        extra_fee,
        terms["tub"][tub],
        treatment_fee,
    ]
    total = sum(lines)
    divisor = 100 * guests
    return {
        "lines": lines, "tot": total, "pp": (total + divisor - 1) // divisor,
        "rem": total - terms["advance"], "reasons": [],
    }


def manual_estimate(lines, reasons):
    """Keep known rows and leave the full amount and derived figures unset."""
    if len(lines) != 4 or any(
        line is not None and (type(line) is not int or line < 0) for line in lines
    ):
        raise ValueError("Expected four known or unknown price rows")
    if not reasons:
        raise ValueError("Manual estimates require a reason")
    return {"lines": list(lines), "tot": None, "pp": None, "rem": None,
            "reasons": list(reasons)}

def cottage_tier(check_in):
    weekday = check_in.weekday()
    if weekday in (4, 5):
        return "weekend"
    if 6 <= check_in.month <= 8:
        return "summer_weekday"
    return "winter_weekday"


def cottage_package(check_in, nights=1):
    return cottage_tier(check_in)


COTTAGE_PACKAGES = ("winter_weekday", "summer_weekday", "weekend")


def cottage_calendar(today, horizon):
    slots = []
    for offset in range(horizon + 1):
        day = today + timedelta(days=offset)
        tier = cottage_tier(day)
        slots.append(str(COTTAGE_PACKAGES.index(tier) + 1))
    return "".join(slots)


def cottage_rate(terms, check_in, nights, guests):
    total = 0
    extra_guests = max(guests - 10, 0)
    for offset in range(nights):
        package = cottage_tier(check_in + timedelta(days=offset))
        base, extra = terms["rates"][package]
        if package != "winter_weekday":
            base //= 2
        total += base + extra_guests * extra
    return total


def visit_subtotals(snapshot, *, include_pending=False):
    prices = snapshot["price"]["lines"]
    cottage = snapshot.get("cottage")
    is_bath = "cottage" not in snapshot["price"]["reasons"]
    bath = sum(max(0, value or 0) for value in prices) if is_bath else 0
    stay = 0
    partial = is_bath and any(value is None for value in prices)
    if cottage:
        stay = max(0, cottage.get("rent") or 0)
        if cottage["flags"] & 1:
            stay += max(0, cottage["dog_fee"])
        partial = partial or cottage.get("rent") is None
    for key, discount in snapshot.get("discounts", {}).items():
        status = discount["status"]
        if status == "confirmed" or (include_pending and status == "pending"):
            amount = discount.get("amount")
            partial = partial or amount is None
            if key == "cottage":
                stay -= max(0, amount or 0)
            else:
                bath -= max(0, amount or 0)
    return max(0, bath), max(0, stay), partial


def visit_totals(snapshot):
    bath, stay, partial = visit_subtotals(snapshot)
    return bath + stay, partial
