import itertools
import json
import subprocess
import unittest
from pathlib import Path

from garmonia_demo.build_widget import render_widget, widget_public_data, widget_terms
from garmonia_demo.domain.pricing import calculate, load_catalog, price_terms
from garmonia_demo.tests.test_pricing import INVALID_SELECTIONS


class WidgetTests(unittest.TestCase):
    def test_generated_javascript_matches_all_supported_prices(self):
        html, _ = render_widget()
        terms = price_terms(load_catalog())
        fixtures = []
        for profile, guests, tub in itertools.product(range(3), range(2, 9), range(4)):
            treatments = [(0, 0)] + [(kind, count) for kind in (1, 2) for count in range(1, guests + 1)]
            for treatment, recipients in treatments:
                selection = [profile, guests, tub, treatment, recipients]
                fixtures.append({"selection": selection, "expected": calculate(terms, selection)})
        runner = Path(__file__).with_name("widget_parity.mjs")
        result = subprocess.run(
            ["node", str(runner)],
            input=json.dumps({"html": html, "fixtures": fixtures, "invalid": INVALID_SELECTIONS,
                              "public": widget_public_data(), "terms": widget_terms(load_catalog()),
                              "source": runner.parent.parent.joinpath("widget/skeleton.html").read_text(encoding="utf-8"),
                              "calculator": runner.parent.parent.joinpath("widget/pricing.js").read_text(encoding="utf-8")}),
            capture_output=True, text=True, encoding="utf-8", timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(len(fixtures)))
