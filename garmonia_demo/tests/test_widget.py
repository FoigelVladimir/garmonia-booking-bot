import itertools
import json
import subprocess
import unittest
from pathlib import Path

from garmonia_demo.build_widget import pack_widget_copy, render_widget, widget_public_data, widget_terms
from garmonia_demo.domain.pricing import calculate, load_catalog, price_terms
from garmonia_demo.tests.test_pricing import INVALID_SELECTIONS


class WidgetTests(unittest.TestCase):
    def test_generated_javascript_matches_all_supported_prices(self):
        html, _ = render_widget()
        catalog = load_catalog()
        terms = price_terms(catalog)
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
                              "public": widget_public_data(catalog), "labels": catalog["widget_labels"],
                              "terms": widget_terms(catalog), "copy_probe": pack_widget_copy(r"Мёд @AZ[\]^_~ Яя"),
                              "source": runner.parent.parent.joinpath("widget/skeleton.html").read_text(encoding="utf-8"),
                              "calculator": runner.parent.parent.joinpath("widget/pricing.js").read_text(encoding="utf-8")}),
            capture_output=True, text=True, encoding="utf-8", timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(len(fixtures)))

    def test_widget_state_and_formatting(self):
        source = Path(__file__).resolve().parent.parent.joinpath("widget/skeleton.html").read_text(encoding="utf-8")
        self.assertIn('id=rulesBtn', source)
        self.assertIn("grid-template-columns:minmax(0,1fr) 30px min(96px,24vw) 30px", source)
        node_script = """
        const fs = require('fs');
        const vm = require('vm');
        const html = fs.readFileSync('garmonia_demo/widget/skeleton.html', 'utf8');
        const script = html.match(/<script>([\\s\\S]*?)<\\/script>/)[1];
        const elements = new Map();
        const element = () => ({append() {}, replaceChildren() {}, dataset: {}});
        const document = {
          createElement: element,
          getElementById(id) {
            if (!elements.has(id)) elements.set(id, element());
            return elements.get(id);
          },
          querySelectorAll() { return []; }
        };
        const widgetData = JSON.parse(fs.readFileSync('garmonia_demo/var/widget-data.json', 'utf8'));
        const window = {
          TelegramWidget: {
            publicData: JSON.stringify(widgetData.copy),
            chatData: JSON.stringify({
              s: widgetData.s, v: widgetData.v, u: 0, full: true,
              d: widgetData.d, day: widgetData.day, horizon: widgetData.horizon,
              slots: widgetData.slots, l: widgetData.l.join("|"), can_date: true
            }),
            onEvent() {},
            ready() {}
          }
        };
        const ctx = vm.createContext({document, window, console, setTimeout, clearTimeout});
        vm.runInContext(script, ctx);
        if (elements.get('rulesBtn').textContent !== 'Правила отдыха')
          throw new Error('Incorrect rules button label');

        // Test 1: Money formatting
        const m1 = vm.runInContext('money(2965000.2)', ctx);
        if (m1.includes(',')) throw new Error('Fractional comma detected in money: ' + m1);
        const m2 = vm.runInContext('money(0.6)', ctx);
        if (m2 !== '0 \\u20bd') throw new Error('Expected 0 \\u20bd for 0.6, got: ' + m2);

        // Test 2: part persistence
        vm.runInContext("d[0] = 2; part = 1; run('v9:1');", ctx);
        const part1 = vm.runInContext('part', ctx);
        if (part1 !== 1) throw new Error('part reset to 0 after editing nights!');
        vm.runInContext("run('f0');", ctx);
        const part2 = vm.runInContext('part', ctx);
        if (part2 !== 1) throw new Error('part reset to 0 after toggling addon!');

        // Test 3: addonTab persistence
        vm.runInContext("part = 0; run('k1');", ctx);
        const tab1 = vm.runInContext('addonTab', ctx);
        if (tab1 !== 1) throw new Error('addonTab not 1');
        vm.runInContext("run('r1');", ctx);
        const tab2 = vm.runInContext('addonTab', ctx);
        if (tab2 !== 1) throw new Error('addonTab reset after steam selection!');
        """
        res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(res.returncode, 0, res.stderr)
