"""Versioned prices for the Garmonia demo."""

import json
from pathlib import Path
from datetime import timedelta


CATALOG_PATH = Path(__file__).resolve().parents[1] / "config" / "catalog.json"


def load_catalog():
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def price_terms(catalog):
    hours = catalog["visit"]["hours"]
    return {
        "base": [hours * item["hourly_amount"] for item in catalog["tariff_profiles"]],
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


def calculate(terms, selection):
    """Return money in kopecks and the approximate share in whole rubles."""
    profile, guests, tub, treatment, recipients = selection
    if any(type(value) is not int for value in selection):
        raise ValueError("Selection requires integer codes")
    if not (
        0 <= profile < len(terms["base"])
        and terms["minGuests"] <= guests <= terms["maxGuests"]
        and 0 <= tub < len(terms["tub"])
        and 0 <= treatment < len(terms["treatment"])
        and 0 <= recipients <= guests
        and (treatment == 0) == (recipients == 0)
    ):
        raise ValueError("Selection is outside the demo catalog")

    lines = [
        terms["base"][profile],
        None if guests > terms["included"] else 0,
        terms["tub"][tub],
        None if recipients > 1 else terms["treatment"][treatment],
    ]
    reasons = [name for line, name in zip(lines, ("", "extra_guests", "", "treatment")) if line is None]
    if reasons:
        return manual_estimate(lines, reasons)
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

def cottage_package(check_in, nights):
    summer = 6 <= check_in.month <= 8
    last_night = check_in + timedelta(days=nights - 1)
    if summer != (6 <= last_night.month <= 8):
        return None
    weekday = check_in.weekday()
    if nights == 2 and weekday in (4, 5):
        package = "weekend"
    elif nights == 2 and summer and weekday <= 2:
        package = "summer_weekday"
    elif nights == 1 and not summer and weekday <= 3:
        package = "winter_weekday"
    else:
        return None
    return package


COTTAGE_PACKAGES = ("winter_weekday", "summer_weekday", "weekend")


def cottage_calendar(today, horizon):
    slots = []
    for offset in range(horizon + 1):
        day = today + timedelta(days=offset)
        package = cottage_package(day, 1) or cottage_package(day, 2)
        slots.append(str(COTTAGE_PACKAGES.index(package) + 1) if package else "0")
    return "".join(slots)


def cottage_rate(terms, check_in, nights, guests):
    package = cottage_package(check_in, nights)
    if not package:
        return None
    base, extra = terms["rates"][package]
    return base + max(guests - 10, 0) * extra * nights


def visit_totals(snapshot):
    prices = snapshot["price"]["lines"]
    cottage = snapshot.get("cottage")
    is_bath = "cottage" not in snapshot["price"]["reasons"]
    known = sum(value or 0 for value in prices) if is_bath else 0
    partial = is_bath and any(value is None for value in prices)
    if cottage:
        known += (cottage.get("rent") or 0) + (cottage["dog_fee"] if cottage["flags"] & 1 else 0)
        partial = partial or cottage.get("rent") is None or bool(cottage["flags"] & 6)
    for discount in snapshot.get("discounts", {}).values():
        if discount["status"] == "confirmed":
            known -= discount.get("amount") or 0
            partial = partial or discount.get("amount") is None
    return known, partial
