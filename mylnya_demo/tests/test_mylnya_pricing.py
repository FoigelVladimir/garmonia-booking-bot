from datetime import date

import pytest

from mylnya_demo.build_widget import build, public_data
from mylnya_demo.pricing import ITEMS, Visit, price

THURSDAY = date(2026, 11, 19)
FRIDAY = date(2026, 11, 20)
SATURDAY = date(2026, 11, 21)


@pytest.mark.parametrize(("day", "visit", "rates", "total"), [
    (THURSDAY, Visit(hour=14, duration=2), (1500, 1500), 3000),
    (THURSDAY, Visit(hour=11, duration=3), (1500, 1500, 1500), 4500),
    (THURSDAY, Visit(hour=14, guests=5), (1500, 1500, 3000), 6000),
    (THURSDAY, Visit(hour=15, duration=2), (1500, 3000), 4500),
    (THURSDAY, Visit(hour=10, duration=2), (3000, 1500), 4500),
    (THURSDAY, Visit(hour=14, guests=7), (3000, 3000, 3000), 9000),
    (THURSDAY, Visit(hour=14, duration=2, guests=7), (3500, 3500), 7000),
    (THURSDAY, Visit(hour=10, mode=1, duration=2), (2800, 2800), 5600),
    (THURSDAY, Visit(hour=18, duration=2), (3500, 3500), 7000),
    (FRIDAY, Visit(hour=14), (3000, 3500, 3500), 10000),
    (FRIDAY, Visit(hour=14, mode=1), (2300, 2800, 2800), 7900),
    (FRIDAY, Visit(hour=14, duration=5), (3000, 3500, 3500, 3500, 3500), 13500),
    (SATURDAY, Visit(hour=17, duration=5, birthday=1), (3500,) * 5, 12600),
    (THURSDAY, Visit(hour=11, duration=5, birthday=1), (1500,) * 5, 7500),
    (SATURDAY, Visit(hour=14, duration=12), (3500,) * 12, 35000),
    (THURSDAY, Visit(hour=24, duration=2), (3500, 3500), 7000),
])
def test_rates(day, visit, rates, total):
    cost = price(visit, day)
    assert (cost["rates"], cost["total"]) == (rates, total)


@pytest.mark.parametrize(("duration", "gift_hours", "total"), [
    (4, 0, 14000), (5, 1, 14000), (8, 1, 24500), (9, 1, 28000), (10, 2, 28000),
])
def test_gift_hours_are_part_of_the_selected_duration(duration, gift_hours, total):
    cost = price(Visit(hour=14, duration=duration), SATURDAY)
    assert (cost["gift_hours"], cost["total"]) == (gift_hours, total)


def test_birthday_discount_requires_three_hours():
    assert price(Visit(hour=18, duration=2, birthday=1), SATURDAY)["birthday"] == 0
    assert price(Visit(hour=18, duration=3, birthday=1), SATURDAY)["birthday"] == 1050


def test_halls_use_the_same_rates_and_discount_excludes_extras():
    quantities = (1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0)
    first = price(Visit(duration=5, birthday=1, quantities=quantities, preparation=3), SATURDAY)
    other = price(Visit(hall=1, duration=5, birthday=1, quantities=quantities, preparation=3), SATURDAY)
    assert first == other
    assert (first["rent"], first["free"], first["birthday"], first["total"]) == (17500, 3500, 1400, 13350)


@pytest.mark.parametrize("kwargs", [
    {"hour": 24, "duration": 3}, {"hour": 9}, {"duration": 1}, {"duration": 13},
    {"guests": 16}, {"guests": 0}, {"mode": 2}, {"preparation": 1},
    {"quantities": (1,)}, {"quantities": (11,) + (0,) * 11},
    {"mode": 1, "quantities": (1,) + (0,) * 11},
    {"mode": 1, "quantities": (0,) * 4 + (1,) + (0,) * 7},
])
def test_rejects_invalid_visits(kwargs):
    with pytest.raises(ValueError):
        Visit(**kwargs)


def test_payload_and_build_budgets():
    visit = Visit(1, 0, 30, 14, 12, 15, 1, tuple(item[2] for item in ITEMS), 3, accessibility_discount=True)
    payload = visit.payload()
    assert len(payload.encode()) <= 64
    assert Visit.from_payload(payload) == visit
    for invalid in (payload + "|1", payload.replace("m1", "m2"), "ф" * 64, "a" * 65):
        with pytest.raises(ValueError):
            Visit.from_payload(invalid)
    html, sizes = build()
    assert sizes["raw"] <= 32768 and sizes["zlib"] <= 4096
    assert all(fragment not in html for fragment in ("innerHTML", "·", "fetch("))
    assert len(public_data().encode()) <= 1024
