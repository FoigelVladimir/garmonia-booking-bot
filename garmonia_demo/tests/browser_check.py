"""Real browser + real isolated backend. Never uses a Telegram token/network.

Run: python -m garmonia_demo.tests.browser_check
Requires playwright and a locally installed Chromium.
"""
import json
import os
import tempfile
from datetime import date, datetime
from pathlib import Path

from playwright.sync_api import sync_playwright, expect

from garmonia_demo.application.inquiries import Inquiries
from garmonia_demo.application.quotes import Quotes
from garmonia_demo.build_widget import WIDGET_ZLIB_BUDGET, render_widget, widget_public_data
from garmonia_demo.storage.repository import Repository
from garmonia_demo.telegram.widget_adapter import WidgetAdapter
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.tests.test_visits import packed_visit
from garmonia_demo.domain.pricing import BATH_RULES_TEXT


class PreviewInquiries(Inquiries):
    def request_contact(self, db, ctx, chat, snapshot, quote_id):
        return {"ok": 1, "review": "Откройте ссылку в чате и заполните форму.", "contact_required": True}


class Harness:
    def __init__(self, directory, draft=None):
        self.repo = Repository(Path(directory) / 'browser.sqlite3')
        self.quotes = Quotes()
        self.now = int(datetime(2026, 11, 11, 11, tzinfo=self.quotes.timezone).timestamp())
        self.widget = WidgetAdapter(self.quotes, '<html>', PreviewInquiries(self.quotes))
        with self.repo.write() as db:
            row = self.quotes.open(db, 42, self.now)
            self.widget.send(db, 0, 1, row, self.now)
            token = db.execute('SELECT token FROM widget_sessions').fetchone()[0]
            db.execute('UPDATE sessions SET message_id=1 WHERE token=?', (token,))
            self.token = token
        self.requests = []
        if draft is not None:
            result = self.query(packed_visit('D', 'Seed', 0, draft))
            assert result['ok'], result

    def state(self):
        with self.repo.connect() as db:
            row = db.execute('SELECT * FROM sessions JOIN widget_sessions USING(token) WHERE token=?', (self.token,)).fetchone()
            state = self.widget.state(db, row['quote_id'], row['observed_revision'],
                                      json.loads(row['selection']), row['state_revision'], self.now)
            return json.loads(self.widget.chat_data(state))

    def query(self, raw):
        self.requests.append(raw)
        if raw.startswith('b5'):
            assert len(raw.encode()) <= 58, raw
        with self.repo.write() as db:
            result = self.widget.handle(db, 0, len(self.requests)+1, {'id': 'test', 'from': {'id': 42},
                'chat': {'id': 42, 'type': 'private'}, 'message_id': 1,
                'type': {'type': 'data'}, 'data': raw}, self.now)
        assert len(result.encode()) <= 1024
        return json.loads(result)

    def messages(self):
        with self.repo.connect() as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT payload FROM delivery_jobs WHERE method='sendMessage' ORDER BY id"
            )]

    def callback(self, data):
        with self.repo.write() as db:
            handler = QuoteHandlers(self.quotes, self.widget, self.widget.inquiries)
            handler(db, 0, {"update_id": 100, "callback_query": {
                "id": "callback", "from": {"id": 42}, "data": data,
                "message": {"message_id": 50, "chat": {"id": 42, "type": "private"}},
            }}, self.now)


def main():
    html, sizes = render_widget()
    assert sizes['zlib'] <= WIDGET_ZLIB_BUDGET
    assert sizes['public_data'] <= 1024 and sizes['chat_data_fixture'] <= 1024
    day = lambda s: (date.fromisoformat(s) - date(1970, 1, 1)).days
    maximum = [2, day('2026-11-14'), 45, 8, 3, 2, 8, day('2026-11-13'), 99, 30, 7, 1, 1, 8]
    errors = []
    request_bytes = {}
    heights = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("GARMONIA_CHROMIUM"))

        def page_for(harness, width=320, theme='light', height=600, broken_events=False, active_requests=None, bottom_inset=None):
            page = browser.new_page(viewport={'width': width, 'height': height}, color_scheme=theme)
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.expose_function('testBridge', harness.query)
            bridge = '''window.TelegramWidget={publicData:PUBLIC,chatData:STATE,
              onEvent(n,f){SUBSCRIBE},ready(){this.drawn=!!document.querySelector('#p .j')},
              async request(raw){return {result:JSON.stringify(await window.testBridge(raw))}}};'''
            bridge = bridge.replace('SUBSCRIBE', 'throw Error("events unavailable")' if broken_events else 'this.changed=f')
            bridge = bridge.replace('PUBLIC', json.dumps(json.dumps(widget_public_data(), ensure_ascii=False)))
            state = harness.state()
            if active_requests is not None:
                state['ac'] = active_requests
            bridge = bridge.replace('STATE', json.dumps(json.dumps(state, ensure_ascii=False)))
            document = html.replace('<script>', '<script>'+bridge+'</script><script>', 1)
            if bottom_inset is not None:
                document = document.replace('env(safe-area-inset-bottom)', f'{bottom_inset}px')
            page.set_content(document)
            return page

        def click(page, action):
            page.locator('[data-a="'+action+'"]').first.click()

        def fits(page, bottom=8):
            card = page.locator('main').bounding_box()
            height = page.evaluate('document.body.scrollHeight')
            assert card and card['height'] == height == 588, f"Unexpected widget bounds: {card}, body={height}"
            heights.append(height)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            box = page.locator('#apply').bounding_box()
            assert box and box['height'] == 46 and box['y'] - card['y'] == 588 - bottom - 46, box
            panel = page.locator('#p')
            assert panel.evaluate('el => el.scrollWidth <= el.clientWidth')
            assert panel.evaluate('el => el.scrollHeight <= el.clientHeight')

        def labels_fit(page):
            clipped = page.locator('nav button, .a button').evaluate_all("""buttons =>
                buttons.filter(button => {
                    const range = document.createRange();
                    range.selectNodeContents(button);
                    const text = range.getBoundingClientRect();
                    const box = button.getBoundingClientRect();
                    const tops = [...range.getClientRects()].map(rect => rect.top);
                    return Math.max(...tops) - Math.min(...tops) > 1 ||
                        text.left < box.left || text.right > box.right;
                }).map(button => button.textContent)
            """)
            assert not clipped, clipped

        for width in (300, 320, 360, 430, 600):
            with tempfile.TemporaryDirectory() as td:
                page = page_for(Harness(td, maximum), width)
                page.add_style_tag(content="""nav button, .a button {
                    font-size: calc(14px * 1.1);
                }
                #s button {font-size: 13.2px}
                #p .a button {font-size: calc(clamp(12px, 3.4vw, 14px) * 1.1)}
                """)
                labels_fit(page)
                expect(page.locator('#n')).to_be_empty()
                assert page.locator('#t').evaluate("""element => {
                    const text = document.createRange();
                    text.selectNodeContents(element);
                    const amount = text.getBoundingClientRect();
                    const badge = element.nextElementSibling.getBoundingClientRect();
                    return text.getClientRects().length === 1 &&
                        (amount.right <= badge.left || amount.bottom <= badge.top);
                }""")
                click(page, 'p1')
                labels_fit(page)
                expect(page.locator('#n')).to_be_empty()
                click(page, 'k1')
                labels_fit(page)
                click(page, 'p2')
                labels_fit(page)
                page.close()

        for mode, fields in ((0, (1, 2, 3, 13)), (1, (7, 8, 9))):
            for upper in (False, True):
                with tempfile.TemporaryDirectory() as td:
                    draft = [mode, day('2026-11-11'), 20, 2, 0, 0, 0, day('2026-11-11'), 1, 1, 0, 0, 0, 3]
                    if upper:
                        draft = [99999] * 14
                        draft[0] = mode
                    harness = Harness(td)
                    boundary_state = harness.state()
                    boundary_state['d'] = draft
                    harness.state = lambda: boundary_state
                    page = page_for(harness)
                    for field in fields:
                        action = f'v{field}:{1 if upper else -1}'
                        control = page.locator(f'[data-a="{action}"]')
                        expect(control).to_be_disabled()
                        expect(control).to_have_css('opacity', '0.55')
                        # Programmatic clicks on a disabled button must leave the displayed value intact.
                        before = control.locator('..').inner_text()
                        control.evaluate('el => el.click()')
                        assert control.locator('..').inner_text() == before
                    page.close()

        with tempfile.TemporaryDirectory() as td:
            harness = Harness(td)
            summer_state = harness.state()
            summer_state['day'] = day('2026-05-01')
            summer_state['horizon'] = 180
            summer_state['d'] = [1, day('2026-05-31'), 24, 5, 0, 0, 0, day('2026-05-31'), 2, 1, 0, 0, 0, 3]
            harness.state = lambda: summer_state
            page = page_for(harness)
            minus = page.locator('[data-a="v9:-1"]')
            expect(minus).to_be_disabled()
            click(page, 'v7:1')  # May 31 -> June 1 raises one night to two.
            expect(minus.locator('..').locator('b')).to_have_text('2')
            expect(minus).to_be_disabled()
            expect(minus).to_have_css('opacity', '0.55')
            click(page, 'v7:-1')  # May permits reducing the stay back to one night.
            expect(minus).to_be_enabled()
            click(page, 'v9:-1')
            expect(minus.locator('..').locator('b')).to_have_text('1')
            page.close()

        def addon_choice(page, group, selected):
            options = page.locator(f'#p button[data-a^={group}]')
            expect(options).to_have_count(4 if group == 't' else 3)
            expect(page.locator(f'#p button.h[data-a^={group}]')).to_have_count(1)
            for index, option in enumerate(options.all()):
                expect(option).to_have_css('background-color',
                    'rgba(31, 77, 58, 0.05)' if index == selected else 'rgba(255, 255, 255, 0.667)')
            expect(options.nth(selected)).to_have_class('h')
            expect(options.nth(selected)).to_have_css('border-top-color', 'rgba(31, 77, 58, 0.42)')

        def service_tabs(page, mode, active):
            tabs = page.locator('.q')
            if mode != 2:
                expect(tabs).to_have_count(0)
                return
            expect(tabs).to_be_visible()
            expect(tabs).to_have_css('margin-bottom', '8px')
            expect(tabs).to_have_css('background-color', 'rgba(0, 0, 0, 0)')
            expect(tabs).to_have_css('border-top-width', '0px')
            expect(tabs.locator('span')).to_have_text('Параметры')
            for index in (0, 1):
                tab = tabs.locator(f'[data-a=c{index}]')
                expect(tab).to_have_text(('Баня', 'Коттедж')[index])
                expect(tab).to_be_enabled()
                assert tab.evaluate('el => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight')
                if index == active:
                    expect(tab).to_have_class('h')
                    expect(tab).to_have_css('background-color', 'rgba(255, 255, 255, 0.933)')
                    expect(tab).to_have_css('border-top-left-radius', '999px')
                    assert tab.evaluate("el => getComputedStyle(el).boxShadow !== 'none'")
                else:
                    expect(tab).to_have_css('background-color', 'rgba(0, 0, 0, 0)')

        for width, viewport_height in ((320, 780), (375, 700), (430, 480), (800, 700)):
            for theme in ('light', 'dark'):
                for mode in (0, 1, 2):
                    with tempfile.TemporaryDirectory() as td:
                        draft = maximum.copy()
                        draft[0] = mode
                        draft[11] = 0 if mode == 1 else 1
                        draft[12] = 0 if mode == 0 else 1
                        h = Harness(td, draft)
                        page = page_for(h, width, theme, viewport_height)
                        expect(page.locator('#s button')).to_have_text(['Визит', 'Дополнения', 'Расчёт'])
                        total = page.locator('#t').bounding_box()
                        badge = page.locator('#i')
                        badge_box = badge.bounding_box()
                        assert (badge_box['x'] >= total['x'] + total['width']
                                or badge_box['y'] >= total['y'] + total['height'])
                        assert badge.bounding_box()['height'] <= page.locator('#h').bounding_box()['height']
                        assert page.locator('#t').evaluate("""element => {
                            const text = document.createRange();
                            text.selectNodeContents(element);
                            return text.getClientRects().length === 1 && element.scrollWidth <= element.clientWidth;
                        }"""), 'Total must fit on a single line'
                        if mode == 2:
                            expect(badge).to_contain_text('баня (на 8)')
                            expect(badge).to_contain_text('коттедж (на 99)')
                        else:
                            expect(badge).to_contain_text('(на 99)' if mode == 1 else '(на 8)')
                        for step in (0, 1, 2):
                            click(page, 'p'+str(step)); fits(page)
                            if step < 2:
                                service_tabs(page, mode, int(mode == 1))
                            else:
                                expect(page.locator('.q')).to_have_count(0)
                            if step == 0:
                                controls = page.locator('.j .b').evaluate_all("""rows => rows.map(row =>
                                    [...row.children].slice(1).map(element => {
                                        const {x, width} = element.getBoundingClientRect();
                                        return x + width / 2;
                                    }))""")
                                assert all(abs(a - b) < .1 for row in controls
                                           for a, b in zip(row, controls[0])), controls
                                if mode != 1:
                                    expect(page.locator('[data-a=z1] .a')).to_have_text('−15%✓ Выбрано')
                            if step == 1 and mode != 1:
                                click(page, 'k1')
                                expect(page.locator('.pl')).to_contain_text('Прогрев и парение с мёдом (20 мин)')
                                fits(page); click(page, 'k0'); fits(page)
                            if mode == 2 and step < 2:
                                click(page, 'c1'); service_tabs(page, mode, 1); fits(page)
                                click(page, 'c0'); service_tabs(page, mode, 0); fits(page)
                        click(page, 'p2')
                        page.locator('#rulesBtn').click()
                        expect(page.locator('#rulesBtn')).to_be_enabled()
                        rule = h.messages()[-1]
                        assert rule['text'] == BATH_RULES_TEXT
                        assert rule['reply_markup']['inline_keyboard'][0][0]['text'] == 'Вернуться к виджету'
                        assert h.requests[-1].startswith('b5P')
                        expect(page.locator('#apply')).to_be_enabled()
                        fits(page)
                        click(page, 'save')
                        expect(page.locator('[data-a=share]')).to_be_enabled()
                        click(page, 'p0'); click(page, 'v7:1' if mode == 1 else 'v1:1'); click(page, 'p2')
                        expect(page.locator('[data-a=share]')).to_be_disabled()
                        click(page, 'p0'); click(page, 'v7:-1' if mode == 1 else 'v1:-1'); click(page, 'p2')
                        page.locator('#apply').click()
                        expect(page.locator('[data-a=back]')).to_be_visible()
                        assert h.requests[-1].startswith('b5R')
                        reviewed = h.requests[-1]
                        expect(page.locator('#p')).to_contain_text('Предварительно:')
                        expect(page.locator('#h')).to_be_hidden()
                        fits(page)
                        if width == 320 and theme == 'light' and mode == 2:
                            screenshot = Path(__file__).resolve().parents[1] / 'var' / 'ux-review.png'
                            screenshot.parent.mkdir(exist_ok=True)
                            page.screenshot(path=str(screenshot))
                        click(page, 'p0'); click(page, 'p2')
                        expect(page.locator('[data-a=back]')).to_be_visible()
                        page.locator('#apply').click()
                        expect(page.locator('#p')).to_contain_text('Откройте ссылку в чате')
                        assert h.requests[-1] == 'b5S' + reviewed[3:]
                        for raw in h.requests:
                            if raw.startswith('b5'):
                                request_bytes[raw[:3]] = max(request_bytes.get(raw[:3], 0), len(raw.encode()))
                        click(page, 'p0'); click(page, 'p2')
                        expect(page.locator('#p')).to_contain_text('Откройте ссылку в чате')
                        fits(page)
                        page.close()
                    print(f'PASS: {width}x{viewport_height} {theme}: mode {mode}, fixed height, review, contact prompt')
                with tempfile.TemporaryDirectory() as td:
                    page = page_for(Harness(td), width, theme, viewport_height)
                    for action, mode, active in (('m1', 2, 0), ('c1', 2, 1), ('m0', 1, 1),
                                                 ('m0', 2, 1), ('m1', 0, 0)):
                        click(page, action)
                        service_tabs(page, mode, active)
                        fits(page)
                    page.close()
        with tempfile.TemporaryDirectory() as td:
            desktop = page_for(Harness(td), 800, broken_events=True)
            assert desktop.evaluate('TelegramWidget.drawn')
            expect(desktop.locator('#apply')).to_have_text('Далее →')
            desktop.locator('#apply').click()
            expect(desktop.locator('#apply')).to_have_text('К расчёту →')
            fits(desktop)
            desktop.close()
        fallback = browser.new_page(viewport={'width': 800, 'height': 700})
        fallback.on('pageerror', lambda error: errors.append(str(error)))
        fallback.set_content(html)
        expect(fallback.locator('#n')).to_have_text('/start')
        expect(fallback.locator('#apply')).to_be_disabled()
        fits(fallback)
        fallback.close()
        with tempfile.TemporaryDirectory() as td:
            page = page_for(Harness(td, maximum), active_requests=1)
            expect(page.locator('#y')).to_have_text('Мои заявки (1)')
            click(page, 'p2')
            fits(page)
            page.close()
        with tempfile.TemporaryDirectory() as td:
            h = Harness(td)
            page = page_for(h)
            for selector, property_name, expected in (
                ('body', 'background-image', 'linear-gradient(rgb(228, 238, 229), rgb(245, 241, 232))'),
                ('#rulesBtn', 'background-color', 'rgba(255, 255, 255, 0.45)'),
                ('#p .j', 'background-color', 'rgba(255, 255, 255, 0.933)'),
                ('#m', 'background-color', 'rgba(0, 0, 0, 0)'),
                ('#m', 'border-top-width', '0px'),
                ('#m .h', 'background-color', 'rgba(255, 255, 255, 0.92)'),
                ('#m .h', 'border-top-color', 'rgba(31, 77, 58, 0.38)'),
                ('#m button:not(.h)', 'background-color', 'rgba(255, 255, 255, 0.52)'),
                ('#s', 'border-bottom-width', '1px'),
                ('#s', 'border-bottom-color', 'rgba(28, 58, 45, 0.1)'),
                ('#s .h', 'background-color', 'rgba(0, 0, 0, 0)'),
                ('#s .h', 'box-shadow', 'none'),
                ('#s .h', 'border-bottom-width', '2px'),
                ('#s .h', 'border-bottom-color', 'rgb(31, 77, 58)'),
                ('#s button:not(.h)', 'border-bottom-color', 'rgba(0, 0, 0, 0)'),
                ('#apply', 'background-image', 'linear-gradient(rgb(39, 94, 71), rgb(28, 70, 53))'),
                ('#t', 'font-size', '27px'),
                ('#t', 'letter-spacing', '-0.54px'),
                ('#i', 'background-color', 'rgba(31, 77, 58, 0.08)'),
                ('.b button:first-of-type', 'background-color', 'rgba(255, 255, 255, 0.667)'),
                ('.b b', 'background-color', 'rgba(0, 0, 0, 0)'),
            ):
                expect(page.locator(selector).first).to_have_css(property_name, expected)
            for selector, radius in (('#m button', '12px'), ('#s .h', '0px')):
                expect(page.locator(selector).first).to_have_css('border-top-left-radius', radius)
            for selector, radius in (('.b button', '50%'), ('#apply', '14px')):
                control = page.locator(selector).first
                expect(control).to_have_css('border-top-left-radius', radius)
                assert control.evaluate("el => getComputedStyle(el).boxShadow !== 'none'")
            for selector in ('body', '#apply'):
                assert page.locator(selector).evaluate('el => getComputedStyle(el).fontFamily.startsWith("ui-rounded")')
            expect(page.locator('#t')).to_have_text('9 000 ₽')
            assert '1800' in ''.join(page.locator('#i').inner_text().split())
            fits(page)
            birthday = page.locator('[data-a=z1]')
            expect(birthday.locator('.a')).to_have_text('−15%Выбрать')
            assert birthday.evaluate('e => e.offsetTop - (e.previousElementSibling.offsetTop + e.previousElementSibling.offsetHeight)') == 10
            birthday.click()
            expect(birthday.locator('.a')).to_have_text('−15%✓ Выбрано')
            expect(birthday).to_have_css('border-top-color', 'rgb(31, 77, 58)')
            birthday.click()
            expect(birthday.locator('.a')).to_have_text('−15%Выбрать')
            for action, mode in (('m1', 2), ('m0', 1), ('m0', 2), ('m1', 0)):
                click(page, action)
                service_tabs(page, mode, int(action == 'm0'))
                fits(page)
            click(page, 'p1')
            track = page.locator('[data-a=k0]').locator('..')
            expect(track).to_have_css('background-color', 'rgba(28, 58, 45, 0.06)')
            expect(track).to_have_css('border-top-width', '0px')
            expect(track).to_have_css('border-top-left-radius', '12px')
            expect(track.locator('.h')).to_have_css('border-top-left-radius', '9px')
            addon_choice(page, 't', 0)
            click(page, 'k1')
            addon_choice(page, 'r', 0)
            expect(page.locator('.pl')).to_contain_text('Самостоятельное парение без пармейстера')
            click(page, 'r1')
            for prop, value in (('font-size', '14.5px'), ('margin-top', '8px'), ('margin-bottom', '8px')):
                expect(page.locator('.pl')).to_have_css(prop, value)
            expect(page.locator('.pl')).to_contain_text('Прогрев дубовыми вениками (15 мин)')
            fits(page)
            click(page, 'k0'); click(page, 't2')
            expect(page.locator('[data-a=t2]')).to_have_css('background-color', 'rgba(31, 77, 58, 0.05)')
            click(page, 'k1')
            expect(page.locator('[data-a=r1]')).to_have_class('h')
            expect(page.locator('[data-a=k1]')).to_have_css('background-color', 'rgba(255, 255, 255, 0.933)')
            expect(page.locator('[data-a=k0]')).to_have_css('background-color', 'rgba(0, 0, 0, 0)')
            click(page, 'k0')
            expect(page.locator('[data-a=t2]')).to_have_class('h')
            expect(page.locator('[data-a=k0]')).to_have_css('background-color', 'rgba(255, 255, 255, 0.933)')
            addon_choice(page, 't', 2)
            click(page, 'k1')
            addon_choice(page, 'r', 1)
            click(page, 'v6:1')
            count = page.locator('#p .b b').inner_text()
            assert count == '2'
            total = page.locator('#t').inner_text()
            click(page, 'k0')
            addon_choice(page, 't', 2)
            expect(page.locator('#t')).to_have_text(total)
            click(page, 'k1')
            addon_choice(page, 'r', 1)
            expect(page.locator('#p .b b')).to_have_text(count)
            expect(page.locator('#t')).to_have_text(total)
            click(page, 'r0')
            addon_choice(page, 'r', 0)
            click(page, 'k0')
            click(page, 't0')
            addon_choice(page, 't', 0)
            expect(page.locator('#t')).to_have_text('9 000 \u20bd')
            click(page, 't2')
            # A server push of a different draft must not destroy the local tub choice.
            push = h.state(); push['u'] += 1
            page.evaluate('(n)=>{TelegramWidget.chatData=JSON.stringify(n);TelegramWidget.changed()}', push)
            expect(page.locator('[data-a=t2]')).to_have_class('h')
            expect(page.locator('[data-a=keep]')).to_be_visible()
            click(page, 'keep'); click(page, 'p2')
            expect(page.locator('#p [data-a=p0], #p [data-a=p1]')).to_have_count(0)
            expect(page.locator('#s [data-a=p0], #s [data-a=p1]')).to_have_count(2)
            expect(page.locator('.e').first).to_have_css('padding-top', '6px')
            expect(page.locator('.e').last).to_have_css('font-size', '17px')
            expect(page.locator('.av')).to_have_css('text-align', 'center')
            expect(page.locator('.av')).to_have_css('background-color', 'rgba(31, 77, 58, 0.08)')
            expect(page.locator('#p > small')).to_have_css('margin-top', '6px')
            fits(page)
            page.close()
        with tempfile.TemporaryDirectory() as td:
            draft = maximum.copy()
            draft[11] = 2
            h = Harness(td, draft)
            page = page_for(h)
            click(page, 'c1')
            for _ in range(5):
                click(page, 'v7:1')
            click(page, 'p2')
            page.locator('#apply').click()
            expect(page.locator('#n')).to_contain_text('даты проживания')
            page.locator('#rulesBtn').click()
            expect(page.locator('#rulesBtn')).to_be_enabled()
            assert h.messages()[-1]['text'] == BATH_RULES_TEXT
            expect(page.locator('#apply')).to_be_enabled()
            fits(page)
            page.close()
        # Simulate the native timestamp band, which ordinary browsers do not populate.
        for width in (200, 240, 320):
            with tempfile.TemporaryDirectory() as td:
                page = page_for(Harness(td, maximum), width, bottom_inset=24)
                expect(page.locator('main')).to_have_css('padding-bottom', '24px')
                for action in ('p0', 'p1', 'p2'):
                    click(page, action)
                    fits(page, bottom=24)
                page.locator('#rulesBtn').click()
                expect(page.locator('#rulesBtn')).to_be_enabled()
                fits(page, bottom=24)
                page.close()
        print('PASS: mismatched stay dates rejected visibly, without clipping checkout')
        assert not errors, errors
        browser.close()
    print('PASS: clean noon default and unsaved draft protected from push; no browser JS errors')
    print('Maximum rendered widget height:', max(heights))
    print('Largest real browser requests:', request_bytes)


if __name__ == '__main__':
    main()
