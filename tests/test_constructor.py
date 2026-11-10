"""Constructor invariants. Run: python -m unittest discover -s tests -v."""
import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from bot_mvp import BookingEngine, Selection, calculate_price, parse_payload
from build_and_verify import build
from present.constructor import load_config, render_widget, tariff_from_config, validate_config


def alternate_config():
    cfg = load_config()
    cfg['steps']['base']['items'].append({**copy.deepcopy(cfg['steps']['base']['items'][0]),
                                         'id': 'extra', 'label': 'Купе', 'price': 500})
    cfg['steps']['addons']['items'].append({'id': 'wax', 'label': 'Воск', 'price': 700})
    cfg['steps']['addons']['tiers']['count'] = 5
    cfg['steps']['addons']['tiers']['price_multiplier'] = 2
    cfg['steps']['booking']['slots'].append('19:30')
    return cfg


class ConstructorTests(unittest.IsolatedAsyncioTestCase):
    async def test_added_buttons_reach_server_and_change_price(self):
        cfg = alternate_config()
        engine = BookingEngine(clock=lambda: 1800000000, config=cfg)
        s = engine.open_session(1, 1, 1)
        q = Selection(car=3, mask=12, layers=5, slot=5, action=1)
        state, created = await engine.handle((1, 1), 1, q.wire())
        self.assertEqual(state['sum'], (500 + 3000 * 5 * 2 + 700) * 90 // 100)
        self.assertIsNotNone(created)
        self.assertEqual(len(state['slots']), 6)
        html = render_widget(cfg)
        for attr in ('data-car="3"', 'data-service="8"', 'data-layer="5"'):
            self.assertIn(attr, html)
        self.assertEqual(engine.car_names[-1], 'Купе')
        self.assertEqual(engine.service_names[-1], 'Воск')

    async def test_removed_buttons_shrink_validation_bounds(self):
        cfg = load_config()
        cfg['steps']['base']['items'] = cfg['steps']['base']['items'][:1]
        cfg['steps']['addons']['items'] = cfg['steps']['addons']['items'][:1]
        cfg['steps']['addons']['tiers']['addon_id'] = None
        cfg['steps']['booking']['slots'] = ['11:15']
        engine = BookingEngine(config=cfg)
        engine.open_session(1, 1, 1)
        for q in (Selection(car=1), Selection(mask=2), Selection(layers=2), Selection(slot=1)):
            with self.subTest(q=q), self.assertRaises(ValueError):
                await engine.handle((1, 1), 1, q.wire())
        self.assertNotIn('data-layer=', render_widget(cfg))

    async def test_multidigit_indices_and_bitmasks(self):
        cfg = load_config()
        cfg['steps']['base']['items'] = [dict(copy.deepcopy(cfg['steps']['base']['items'][0]), id=f'base{i}', label=str(i)) for i in range(11)]
        cfg['steps']['addons']['items'] = [{'id': f'extra{i}', 'label': str(i), 'price': 1} for i in range(8)]
        cfg['steps']['addons']['tiers']['addon_id'] = 'extra7'
        cfg['steps']['booking']['slots'] = [f'{i:02d}:30' for i in range(11)]
        validate_config(cfg)
        q = Selection(car=10, mask=255, slot=10)
        self.assertEqual(parse_payload(q.wire(), cfg), q)
        self.assertLessEqual(len(q.wire().encode()), 64)

    async def test_tier_target_follows_id_after_reorder(self):
        cfg = load_config()
        items = cfg['steps']['addons']['items']
        cfg['steps']['addons']['items'] = [items[2], items[0], items[1]]
        price = calculate_price(Selection(mask=1, layers=3), tariff_from_config(cfg))
        self.assertEqual(price, (1800 + 3 * 3000) * 90 // 100)

    async def test_empty_addons_and_nondefault_selection(self):
        cfg = load_config()
        cfg['steps']['addons']['items'] = []
        cfg['steps']['addons']['tiers']['addon_id'] = None
        cfg['defaults'].update(category=2, addons_mask=0, slot=3)
        engine = BookingEngine(config=cfg)
        s = engine.open_session(7, 7, 7)
        self.assertEqual((s.selection.car, s.selection.mask, s.selection.slot), (2, 0, 3))
        state, _ = await engine.handle((7, 7), 7, s.selection.wire())
        self.assertEqual(state['sum'], 3060)

    async def test_rejects_unsafe_or_inconsistent_config(self):
        def mutate(cfg, case):
            if case == 'svg': cfg['steps']['base']['items'][0]['icon']['paths'][0] = 'M1.5 2L4 5'
            elif case == 'theme': cfg['theme']['--accent'] = 'url(https://example.com)'
            elif case == 'time': cfg['steps']['booking']['slots'][0] = '25:00'
            elif case == 'duplicate': cfg['steps']['base']['items'][1]['id'] = 'sedan'
            elif case == 'tiers': cfg['steps']['addons']['tiers']['addon_id'] = 'missing'
            elif case == 'payload':
                cfg['steps']['booking']['slots'] = [f'{i:02d}:00' for i in range(24)]
                cfg['texts']['messages']['quote'] = 'Я' * 300
            elif case == 'shift': cfg['steps']['addons']['items'] *= 11
        for case in ('svg', 'theme', 'time', 'duplicate', 'tiers', 'payload', 'shift'):
            cfg = load_config()
            mutate(cfg, case)
            with self.subTest(case=case), self.assertRaises(ValueError):
                validate_config(cfg)

    async def test_custom_build_is_deterministic_and_does_not_change_source_config(self):
        cfg = alternate_config()
        cfg['branding']['title'] = '<Школа & спорт>'
        before = copy.deepcopy(cfg)
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            root = Path(directory)
            config_path = root / 'custom.json'
            config_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding='utf-8')
            first = build(config_path, output_root=root)
            second = build(config_path, output_root=root)
            self.assertEqual(first, second)
            self.assertIn('&lt;Школа &amp; спорт&gt;', first)
            self.assertTrue((root / 'src/widget.html').exists())
            self.assertTrue((root / 'dist/widget.zlib').exists())
            self.assertEqual(load_config(config_path), before)
            self.assertEqual(BookingEngine(config_path=config_path).car_names[-1], 'Купе')

    async def test_schema_revision_rejects_old_layout(self):
        cfg = load_config()
        cfg['schema_version'] = 2
        engine = BookingEngine(config=cfg)
        engine.open_session(1, 1, 1)
        with self.assertRaises(ValueError):
            await engine.handle((1, 1), 1, Selection(schema=1).wire())
        state, _ = await engine.handle((1, 1), 1, Selection(schema=2).wire())
        self.assertEqual(state['ok'], 1)


if __name__ == '__main__':
    unittest.main()
