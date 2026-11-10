"""Shared, standard-library-only constructor contract for build and backend."""
import json
import re
from html import escape
from pathlib import Path

DEFAULT_CONFIG = Path(__file__).with_name('template_config.json')
SKELETON = Path(__file__).with_name('widget_skeleton.html')


def load_config(path=None):
    config = json.loads(Path(path or DEFAULT_CONFIG).read_text(encoding='utf-8-sig'))
    validate_config(config)
    return config


def tariff_from_config(config):
    steps = config['steps']
    addons = steps['addons']
    tier = addons['tiers']
    ids = [item['id'] for item in addons['items']]
    return {'b': [item['price'] for item in steps['base']['items']],
            's': [item['price'] for item in addons['items']],
            'd': config['pricing']['discount_percent'],
            'i': ids.index(tier['addon_id']) if tier['addon_id'] is not None else -1,
            'k': tier['price_multiplier']}


def text(config, key):
    return config['texts'][key].replace('{discount}', str(config['pricing']['discount_percent']))


def validate_config(config):
    def integer(value, low, high, name):
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f'{name}: expected an integer in {low}..{high}')

    def strings(obj, name):
        for key, value in obj.items():
            if isinstance(value, dict):
                strings(value, name + '.' + key)
            elif not isinstance(value, str) or '\0' in value or len(value) > 300:
                raise ValueError(f'{name}.{key}: expected text of at most 300 characters')

    integer(config['schema_version'], 1, 99, 'schema_version')
    integer(config['price_version'], 0, 999999999, 'price_version')
    integer(config['pricing']['discount_percent'], 0, 100, 'discount_percent')
    strings(config['branding'], 'branding')
    strings(config['texts'], 'texts')
    for key in ('title', 'subtitle', 'badge', 'caption', 'fallback_label'):
        if key not in config['branding']:
            raise ValueError(f'Missing branding.{key}')
    required = ('footer currency refresh next cta fallback_cta fallback_intro status_refresh base_only total_label '
                'expired notice busy confirmed held data_error no_response request_error offline').split()
    if any(key not in config['texts'] for key in required):
        raise ValueError('Missing required texts')
    if any(key not in config['texts']['messages'] for key in
           ('quote', 'held', 'confirmed', 'rejected', 'expired', 'PRICE_CHANGED', 'EXPIRED', 'ALREADY_BOOKED', 'SLOT_CHANGED')):
        raise ValueError('Missing required status messages')
    for step_name in ('base', 'addons', 'booking'):
        step = config['steps'][step_name]
        strings({key: step[key] for key in ('nav', 'kicker', 'title', 'description', 'helper')}, step_name)
    for name in ('base', 'addons'):
        items = config['steps'][name]['items']
        if not isinstance(items, list) or not (1 if name == 'base' else 0) <= len(items) <= 30:
            raise ValueError(f'{name}.items: expected {"1" if name == "base" else "0"}..30 items')
        ids = []
        for item in items:
            if not re.fullmatch(r'[a-z][a-z0-9_]{0,31}', item['id']):
                raise ValueError(f'{name}: invalid item id')
            ids.append(item['id'])
            strings({'label': item['label']}, name)
            integer(item['price'], 0, 10000000, name + '.price')
            if name == 'base':
                icon = item['icon']
                if not re.fullmatch(r'-?\d+ -?\d+ [1-9]\d* [1-9]\d*', icon['viewBox']):
                    raise ValueError('SVG viewBox must have integer coordinates')
                if not icon['paths'] and not icon['circles']:
                    raise ValueError('An icon must have a path or circle')
                for path in icon['paths']:
                    if not path or not re.fullmatch(r'[MmZzLlHhVvCcSsQqTtAa0-9, +\-]+', path):
                        raise ValueError('SVG paths must contain only commands and integer coordinates')
                for circle in icon['circles']:
                    for key in ('cx', 'cy', 'r'):
                        integer(circle[key], 0 if key == 'r' else -10000, 10000, 'SVG circle.' + key)
        if len(set(ids)) != len(ids):
            raise ValueError(f'{name}: duplicate item id')
    tiers = config['steps']['addons']['tiers']
    integer(tiers['count'], 1, 9, 'tiers.count')
    integer(tiers['price_multiplier'], 1, 100, 'tiers.price_multiplier')
    strings({k: tiers[k] for k in ('label', 'aria_label', 'button_suffix', 'price_suffix')}, 'tiers')
    if tiers['addon_id'] is not None and tiers['addon_id'] not in [x['id'] for x in config['steps']['addons']['items']]:
        raise ValueError('tiers.addon_id must reference an existing addon or be null')
    slots = config['steps']['booking']['slots']
    if not isinstance(slots, list) or not 1 <= len(slots) <= 30 or len(set(slots)) != len(slots):
        raise ValueError('booking.slots: expected 1..30 unique times')
    if any(not isinstance(s, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', s) for s in slots):
        raise ValueError('Slots must use HH:MM')
    integer(config['steps']['booking']['day_offset'], 1, 365, 'booking.day_offset')
    defaults = config['defaults']
    integer(defaults['category'], 0, len(config['steps']['base']['items']) - 1, 'defaults.category')
    integer(defaults['addons_mask'], 0, (1 << len(config['steps']['addons']['items'])) - 1, 'defaults.addons_mask')
    integer(defaults['tier'], 1, tiers['count'] if tiers['addon_id'] is not None else 1, 'defaults.tier')
    integer(defaults['slot'], 0, len(slots) - 1, 'defaults.slot')
    theme = config['theme']
    theme_keys = ('--bg-main', '--bg-card', '--accent', '--accent-text', '--button-text', '--border',
                  '--footer-border', '--text-main', '--text-muted', '--radius')
    if set(theme) != set(theme_keys):
        raise ValueError('theme must contain exactly the documented CSS variables')
    for key in theme_keys:
        value = theme[key]
        if len(value) > 300 or not re.fullmatch(r'[A-Za-z0-9_#(),.%+ /\-]+', value) or re.search(r'url|expression|import', value, re.I):
            raise ValueError(f'{key}: unsafe CSS value')
    # Fail before publishing a template whose worst normal state cannot fit.
    sample = {'ok': 0, 'v': 999999999, 'sum': 999999999999,
              'exp': 9999999999, 'slots': ['31.12 ' + s for s in slots], 'free': (1 << len(slots)) - 1,
              'p': tariff_from_config(config), 'st': 'confirmed', 'r': 9999999999,
              'sel': [29, (1 << len(config['steps']['addons']['items'])) - 1, 9, 29],
              'rid': '0123456789ab', 'code': 'ALREADY_BOOKED',
              'msg': max(config['texts']['messages'].values(), key=lambda x: len(x.encode('utf-8')))}
    if len(json.dumps(sample, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) > 1024:
        raise ValueError('Configured prices, slots and messages exceed the 1024-byte state budget')
    return config


def render_widget(config, skeleton_path=None):
    validate_config(config)
    steps = config['steps']
    esc = lambda value: escape(value, quote=True)
    multiline = lambda value: esc(value).replace('\n', '<br>')
    def intro(step):
        return '<div><small>' + esc(step['kicker']) + '</small><h2>' + esc(step['title']) + '</h2>' + (
            '<p>' + multiline(step['description']) + '</p>' if step['description'] else '') + '</div>'
    def helper(step):
        return '<p><small>' + multiline(step['helper']) + '</small></p>' if step['helper'] else ''
    categories = []
    for i, item in enumerate(steps['base']['items']):
        icon = item['icon']
        svg = '<svg viewBox="' + esc(icon['viewBox']) + '">'
        svg += ''.join('<path d="' + esc(p) + '"/>' for p in icon['paths'])
        svg += ''.join('<circle cx="{cx}" cy="{cy}" r="{r}"/>'.format(**c) for c in icon['circles']) + '</svg>'
        categories.append(f'<button data-car="{i}">' + svg + esc(item['label']) + '</button>')
    addons = ''.join(f'<button class="service" data-service="{1 << i}">' + esc(item['label']) +
                     ' <span></span></button>' for i, item in enumerate(steps['addons']['items']))
    tiers = steps['addons']['tiers']
    tier_html = ''
    if tiers['addon_id'] is not None:
        tier_html = '<small>' + esc(tiers['label']) + ' <b id="layerCount">1</b></small><div class="layers" aria-label="' + esc(tiers['aria_label']) + '">'
        tier_html += ''.join(f'<button data-layer="{i}">{i}</button>' for i in range(1, tiers['count'] + 1)) + '</div>'
    d = config['defaults']
    client = {'s': config['schema_version'], 'v': config['price_version'], 'p': tariff_from_config(config),
              'sel': [d['category'], d['addons_mask'], d['tier'], d['slot']],
              'x': {key: text(config, key) for key in ('currency', 'cta', 'expired', 'notice', 'busy', 'confirmed', 'held',
                                                     'data_error', 'no_response', 'request_error', 'offline')},
              'suffix': tiers['price_suffix']}
    slots = {
        'THEME': ':root{' + ';'.join(k + ':' + v for k, v in config['theme'].items()) + '}',
        'TITLE': esc(config['branding']['title']),
        'SUBTITLE': '<small>' + esc(config['branding']['subtitle']) + '</small>' if config['branding']['subtitle'] else '',
        'BADGE': esc(config['branding']['badge'].replace('{discount}', str(config['pricing']['discount_percent']))),
        'NAV': ''.join(f'<button data-step="{i}">' + esc(steps[name]['nav']) + '</button>' for i, name in enumerate(('base', 'addons', 'booking'))),
        'BASE_INTRO': intro(steps['base']), 'CATEGORIES': ''.join(categories), 'BASE_HELPER': helper(steps['base']),
        'ADDONS_INTRO': intro(steps['addons']), 'ADDONS': addons, 'TIERS': tier_html, 'ADDONS_HELPER': helper(steps['addons']),
        'BOOKING_INTRO': intro(steps['booking']), 'BOOKING_HELPER': helper(steps['booking']),
        'FOOTER': esc(text(config, 'footer')), 'REFRESH': esc(text(config, 'refresh')), 'NEXT': esc(text(config, 'next')),
        'CTA': esc(text(config, 'cta')), 'CLIENT_CONFIG': json.dumps(client, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c'),
    }
    skeleton = Path(skeleton_path or SKELETON).read_text(encoding='utf-8')
    placeholders = re.findall(r'\{\{([A-Z_]+)\}\}', skeleton)
    if set(placeholders) != set(slots):
        raise ValueError('Skeleton placeholders do not match the constructor contract')
    return re.sub(r'\{\{([A-Z_]+)\}\}', lambda m: slots[m[1]], skeleton)
