"""Compile present/ into src/ and dist/, then verify the widget (Python 3.11+).

Standard library only. Use --config for an alternative constructor JSON.
Minification preserves quoted strings and keeps token-separating spaces;
source JS uses explicit semicolons.
"""
import argparse
import re
import zlib
import json
from pathlib import Path
from present.constructor import load_config, render_widget

ROOT = Path(__file__).resolve().parent
TOKEN = re.compile(r'''("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|(/\*[\s\S]*?\*/|//[^\n]*)|(\s+)''')


def minify_code(code, css=False):
    # CSS has no // comments; quoted strings are never altered.
    pattern = TOKEN if not css else re.compile(
        r'''("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(/\*[\s\S]*?\*/)|(\s+)'''
    )
    return pattern.sub(lambda m: m[1] if m[1] else ' ' if m[3] or m[2] else '', code).strip()


def check(html, label, icon_count=None):
    rules = {
        'network APIs': r'\b(?:fetch|XMLHttpRequest|WebSocket|EventSource|sendBeacon|importScripts)\b',
        'external URLs': r'https?://|(?:src|href)\s*=\s*[\"\x27]?\s*//',
        'external CSS': r'@import|@font-face|<link\b',
        'unsupported elements': r'<(?:input|textarea|select|option|form|iframe|object|embed|audio|video|template)\b',
        'external script': r'<script\b[^>]*\bsrc\s*=',
        'keyboard input': r'\bcontenteditable\b',
    }
    for name, pattern in rules.items():
        assert not re.search(pattern, html, re.I), f'{label}: forbidden {name}'
    assert '\0' not in html, f'{label}: NUL character'
    assert re.search(r'overflow\s*:\s*hidden', html), f'{label}: missing clipping'
    frame = re.search(r'main\s*\{\s*height\s*:\s*([0-9]+)px\s*;\s*max-width\s*:\s*([0-9]+)px', html)
    assert frame and all(1 <= int(value) <= 600 for value in frame.groups()), f'{label}: frame must fit 600x600'
    assert 'TelegramWidget' in html and 'W.request(data)' in html, f'{label}: missing bridge'
    if icon_count is not None:
        assert len(re.findall(r'<button\b[^>]*\bdata-car="[0-9]+"[^>]*>\s*<svg\b', html)) == icon_count, f'{label}: wrong number of category icons'
    for attrs in re.findall(r'<(?:path|circle|svg)\b([^>]*)>', html):
        assert not re.search(r'(?:\d+\.\d*|\.\d+)', attrs), f'{label}: noninteger SVG coordinates'
    for value in re.findall(r'(?:src|href)\s*=\s*["\x27]([^"\x27]*)', html, re.I):
        assert value.startswith(('data:', '#')), f'{label}: external resource'


def build(config_path=None, *, config=None, output_root=None):
    config = load_config(config_path) if config is None else config
    target = Path(output_root or ROOT)
    source = render_widget(config)
    icon_count = len(config['steps']['base']['items'])
    check(source, 'source', icon_count)
    source_size = len(source.encode('utf-8'))
    source_zlib_size = len(zlib.compress(source.encode('utf-8'), level=9))
    assert source_size <= 32768, f'Source too large: {source_size}'
    assert source_zlib_size <= 4096, f'Source zlib too large: {source_zlib_size}'
    html = re.sub(r'<!--[\s\S]*?-->', '', source)
    html = re.sub(r'<(style|script)>([\s\S]*?)</\1>',
                  lambda m: f'<{m[1]}>{minify_code(m[2], m[1] == "style")}</{m[1]}>', html)
    html = re.sub(r'>\s+<', '><', html).strip()
    check(html, 'minified', icon_count)
    raw = html.encode('utf-8')
    packed = zlib.compress(raw, level=9)
    assert len(raw) <= 32768, f'Raw HTML too large: {len(raw)}'
    assert len(packed) <= 4096, f'zlib payload too large: {len(packed)}'
    assert zlib.decompress(packed) == raw, 'Compression round trip failed'
    dist = target / 'dist'
    dist.mkdir(parents=True, exist_ok=True)
    (target / 'src').mkdir(parents=True, exist_ok=True)
    (target / 'src/widget.html').write_bytes(source.encode('utf-8'))
    (dist / 'widget.min.html').write_bytes(raw)
    (dist / 'widget.zlib').write_bytes(packed)
    print(json.dumps({
        'status': 'PASS', 'source_utf8_bytes': source_size,
        'source_zlib_level_9_bytes': source_zlib_size,
        'minified_utf8_bytes': len(raw), 'raw_limit': 32768,
        'zlib_level_9_bytes': len(packed), 'compressed_limit': 4096,
        'compressed_headroom_bytes': 4096 - len(packed),
        'network_and_input_checks': 'PASS', 'svg_integer_coordinates': 'PASS',
        'compression_round_trip': 'PASS', 'warnings': 0,
        'outputs': ['src/widget.html', 'dist/widget.min.html', 'dist/widget.zlib'],
        'constructor': str(config_path or 'present/template_config.json'),
    }, indent=2))
    return html


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, help='Constructor JSON (defaults to present/template_config.json)')
    build(parser.parse_args().config)
