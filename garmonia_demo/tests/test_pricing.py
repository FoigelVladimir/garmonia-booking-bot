import unittest
from datetime import date

from garmonia_demo.domain.pricing import calculate, cottage_rate, load_catalog, manual_estimate, price_terms


INVALID_SELECTIONS = [
    [0, 1, 0, 0, 0], [0, 9, 0, 0, 0], [-1, 5, 0, 0, 0],
    [0, 5, 4, 0, 0], [0, 5, 0, 3, 1], [0, 5, 0, 0, 1],
    [0, 5, 0, 1, 0], [0, 5, 0, 1, 6], [False, 5, 0, 0, 0],
]


class PricingTests(unittest.TestCase):
    def test_catalog_examples(self):
        catalog = load_catalog()
        index = catalog["widget_index_catalog"]
        terms = price_terms(catalog)
        for example in catalog["examples"]:
            with self.subTest(example=example["id"]):
                selection = [
                    index["profiles"].index(example["tariff_id"]), example["adult_guests"],
                    index["tubs"].index(example["tub_id"]),
                    index["treatments"].index(example["treatment_id"]), example["recipients"],
                ]
                quote = calculate(terms, selection)
                self.assertEqual(quote["tot"], example["expected_total"])
                self.assertEqual(quote["pp"], example["expected_split_rubles"])
                self.assertEqual(quote["rem"], example["expected_remaining_service_payment"])

    def test_extra_guests_are_calculated_numerically(self):
        terms = price_terms(load_catalog())
        self.assertEqual(calculate(terms, [0, 5, 0, 0, 0])["lines"][1], 0)
        self.assertEqual(calculate(terms, [0, 6, 0, 0, 0])["lines"][1], 50000)
        self.assertEqual(calculate(terms, [0, 6, 0, 0, 0])["reasons"], [])

    def test_invalid_selections_are_rejected(self):
        terms = price_terms(load_catalog())
        for selection in INVALID_SELECTIONS:
            with self.subTest(selection=selection), self.assertRaises(ValueError):
                calculate(terms, selection)

    def test_manual_estimate_retains_known_rows_without_full_total(self):
        self.assertEqual(
            manual_estimate([None, None, 650000, 0], ["special_conditions"]),
            {"lines": [None, None, 650000, 0], "tot": None, "pp": None,
             "rem": None, "reasons": ["special_conditions"]},
        )

    def test_cottage_uses_exact_seasonal_packages(self):
        terms = load_catalog()["cottage"]
        cases = (
            ("2026-07-06", 2, 11, 4300000),
            ("2026-11-12", 1, 12, 2400000),
            ("2026-11-13", 2, 10, 5500000),
            ("2026-11-14", 2, 10, 4950000),
            ("2026-11-13", 3, 10, 7700000),
            ("2026-08-31", 2, 11, 4450000),
            ("2026-05-31", 2, 11, 4450000),
            ("2026-11-12", 3, 11, 8100000),
        )
        for day, nights, guests, expected in cases:
            with self.subTest(day=day, nights=nights):
                self.assertEqual(cottage_rate(terms, date.fromisoformat(day), nights, guests), expected)
