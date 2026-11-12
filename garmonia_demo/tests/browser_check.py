"""Real browser + real isolated backend. Never uses a Telegram token/network.

Run: python -m garmonia_demo.tests.browser_check
Requires playwright and a locally installed Chromium.
"""
import json
import os
import tempfile
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, expect

from garmonia_demo.application.inquiries import Inquiries
from garmonia_demo.application.quotes import Quotes
from garmonia_demo.build_widget import render_widget, widget_public_data
from garmonia_demo.storage.repository import Repository
from garmonia_demo.telegram.widget_adapter import WidgetAdapter
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.domain.pricing import BATH_RULES_TEXT


class Harness:
    def __init__(self, directory, draft=None):
        self.repo = Repository(Path(directory) / 'browser.sqlite3')
        self.quotes = Quotes()
        self.now = int(datetime(2026, 11, 11, 11, tzinfo=self.quotes.timezone).timestamp())
        self.widget = WidgetAdapter(self.quotes, '<html>', Inquiries(self.quotes, -100, {77}, 123))
        with self.repo.write() as db:
            _, token = self.quotes.open(db, 42, self.now)
            row = db.execute('SELECT * FROM sessions WHERE token=?', (token,)).fetchone()
            self.widget.send(db, 0, 1, row, self.now)
            db.execute('DELETE FROM sessions WHERE token=?', (token,))
            token = db.execute('SELECT token FROM widget_sessions').fetchone()[0]
            db.execute('UPDATE sessions SET message_id=1 WHERE token=?', (token,))
            self.token = token
        self.requests = []
        if draft is not None:
            result = self.query('b4DSeed|0|' + '|'.join(map(str, draft)))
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
            assert len(raw.encode()) <= 64, raw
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
    assert sizes['zlib'] <= 4032 and sizes['public_data'] <= 1024 and sizes['chat_data_fixture'] <= 1024
    day = lambda s: (date.fromisoformat(s) - date(1970, 1, 1)).days
    maximum = [2, day('2026-11-14'), 45, 8, 3, 2, 8, day('2026-11-13'), 99, 30, 7, 1, 1, 8]
    errors = []
    request_bytes = {}
    heights = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("GARMONIA_CHROMIUM"))

        def page_for(harness, width=320, theme='light', height=600):
            page = browser.new_page(viewport={'width': width, 'height': height}, color_scheme=theme)
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.expose_function('testBridge', harness.query)
            bridge = '''window.TelegramWidget={publicData:PUBLIC,chatData:STATE,
              onEvent(n,f){this.changed=f},ready(){},
              async request(raw){return {result:JSON.stringify(await window.testBridge(raw))}}};'''
            bridge = bridge.replace('PUBLIC', json.dumps(json.dumps(widget_public_data(), ensure_ascii=False)))
            bridge = bridge.replace('STATE', json.dumps(json.dumps(harness.state(), ensure_ascii=False)))
            page.set_content(html.replace('<script>', '<script>'+bridge+'</script><script>', 1))
            return page

        def click(page, action):
            page.locator('[data-a="'+action+'"]').first.click()

        def fits(page):
            card = page.locator('main').bounding_box()
            assert card and 0 < card['height'] <= 595, f"Unexpected widget bounds: {card}"
            heights.append(card['height'])
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            box = page.locator('#apply').bounding_box()
            assert box and box['y'] + box['height'] <= card['y'] + card['height'], box
            assert box['height'] == 46, box
            spacing = page.locator('#apply').evaluate("""button => {
                let previous = button.previousElementSibling;
                while (!previous.getClientRects().length) previous = previous.previousElementSibling;
                const content = previous.id === 'p' ? previous.lastElementChild : previous;
                return button.getBoundingClientRect().top - content.getBoundingClientRect().bottom;
            }""")
            assert spacing == 10, f'Action spacing {spacing}px'
            # Footer position alone must not hide overflow inside the content area.
            overflow = page.locator('#p').evaluate('(e)=>e.scrollHeight-e.clientHeight')
            if overflow > 1:
                print('CLIPPED CONTENT:', page.locator('#p').inner_text())
            assert overflow <= 1, f'Panel clipped by {overflow}px'

        for width, viewport_height in ((320, 780), (430, 480)):
            for theme in ('light', 'dark'):
                for mode in (0, 1, 2):
                    with tempfile.TemporaryDirectory() as td:
                        draft = maximum.copy()
                        draft[0] = mode
                        draft[11] = 0 if mode == 1 else 1
                        draft[12] = 0 if mode == 0 else 1
                        h = Harness(td, draft)
                        page = page_for(h, width, theme, viewport_height)
                        expect(page.locator('#s button')).to_have_text(['1. Визит', '2. Дополнения', '3. Расчёт'])
                        total = page.locator('#t').bounding_box()
                        badge = page.locator('#i')
                        assert badge.bounding_box()['x'] >= total['x'] + total['width']
                        assert page.locator('#t').evaluate("""element => {
                            const text = document.createRange();
                            text.selectNodeContents(element);
                            return text.getClientRects().length === 1 && element.scrollWidth <= element.clientWidth;
                        }"""), 'Total must fit on a single line'
                        if mode == 2:
                            expect(badge).to_contain_text('баня (на 8)')
                            expect(badge).to_contain_text('дом (на 99)')
                        else:
                            expect(badge).to_contain_text('с гостя')
                        for step in (0, 1, 2):
                            click(page, 'p'+str(step)); fits(page)
                            if step == 0:
                                controls = page.locator('.j .b').evaluate_all("""rows => rows.map(row =>
                                    [...row.children].slice(1).map(element => {
                                        const {x, width} = element.getBoundingClientRect();
                                        return x + width / 2;
                                    }))""")
                                assert all(abs(a - b) < .1 for row in controls
                                           for a, b in zip(row, controls[0])), controls
                                if mode != 1:
                                    expect(page.locator('[data-a=z1] b')).to_have_text('✓ Применено · −15%')
                            if step == 1 and mode != 1:
                                click(page, 'k1')
                                expect(page.locator('.pl')).to_have_text('Прогрев и парение с мёдом (20 мин) · 5 000 ₽ за гостя')
                                fits(page); click(page, 'k0'); fits(page)
                            if mode == 2 and step < 2:
                                click(page, 'c1'); fits(page); click(page, 'c0'); fits(page)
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
                        expect(page.locator('#p')).to_contain_text('Ответьте на вопросы')
                        assert h.requests[-1] == 'b5S' + reviewed[3:]
                        for raw in h.requests:
                            if raw.startswith('b5'):
                                request_bytes[raw[:3]] = max(request_bytes.get(raw[:3], 0), len(raw.encode()))
                        comment = h.messages()[-1]
                        assert 'Оставьте комментарий' in comment['text']
                        skip = comment['reply_markup']['inline_keyboard'][0][0]
                        assert skip['text'] == 'Пропустить'
                        h.callback(skip['callback_data'])
                        assert 'Имя и номер телефона' in h.messages()[-1]['text']
                        click(page, 'p0'); click(page, 'p2')
                        expect(page.locator('#p')).to_contain_text('Ответьте на вопросы')
                        fits(page)
                        page.close()
                    print(f'PASS: {width}x{viewport_height} {theme}: mode {mode}, action spacing, review, contact prompt')
        with tempfile.TemporaryDirectory() as td:
            h = Harness(td)
            page = page_for(h)
            expect(page.locator('#t')).to_have_text('9 000 ₽')
            assert '1800' in ''.join(page.locator('#i').inner_text().split())
            fits(page)
            birthday = page.locator('[data-a=z1]')
            expect(birthday.locator('b')).to_have_text('Выбрать · −15%')
            assert birthday.evaluate('e => e.offsetTop - (e.previousElementSibling.offsetTop + e.previousElementSibling.offsetHeight)') == 10
            birthday.click()
            expect(birthday.locator('b')).to_have_text('✓ Применено · −15%')
            expect(birthday).to_have_css('border-top-color', 'rgb(230, 190, 138)')
            birthday.click()
            expect(birthday.locator('b')).to_have_text('Выбрать · −15%')
            for action, combined in (('m1', True), ('m0', False), ('m0', True), ('m1', False)):
                click(page, action)
                assert page.locator('[data-a=c1]').count() == int(combined)
                fits(page)
            click(page, 'p1'); click(page, 'k1')
            expect(page.locator('.pl')).to_have_text('Самостоятельное парение без пармейстера · 0 ₽')
            click(page, 'r1')
            expect(page.locator('.pl')).to_have_text('Прогрев дубовыми вениками (15 мин) · 3 500 ₽ за гостя')
            fits(page)
            click(page, 'k0'); click(page, 't2')
            # A server push of a different draft must not destroy the local tub choice.
            push = h.state(); push['u'] += 1
            page.evaluate('(n)=>{TelegramWidget.chatData=JSON.stringify(n);TelegramWidget.changed()}', push)
            expect(page.locator('[data-a=t2]')).to_have_class('h')
            expect(page.locator('[data-a=keep]')).to_be_visible()
            click(page, 'keep'); click(page, 'p2')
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
        print('PASS: mismatched stay dates rejected visibly, without clipping checkout')
        # The shipped static emulator must boot too; intercept all URLs locally.
        root = Path(__file__).resolve().parents[1]
        page = browser.new_page(viewport={'width': 800, 'height': 700})
        page.on('pageerror', lambda error: errors.append(str(error)))
        def serve_local(route):
            path = root / urlsplit(route.request.url).path.lstrip('/')
            if path.is_file():
                route.fulfill(path=str(path))
            else:
                route.fulfill(status=404, body='not found')
        page.route('**/*', serve_local)
        page.goto('http://audit.local/widget/emulator.html')
        frame = page.frame_locator('#widget')
        expect(frame.locator('#m')).to_contain_text('Баня')
        frame.locator('[data-a=p2]').click()
        frame.locator('#apply').click()
        expect(frame.locator('[data-a=back]')).to_be_visible()
        frame.locator('#apply').click()
        expect(frame.locator('#p')).to_contain_text('Заявка №')
        page.close()
        print('PASS: shipped static emulator, review and send transitions')
        assert not errors, errors
        browser.close()
    print('PASS: clean noon default and unsaved draft protected from push; no browser JS errors')
    print('Maximum rendered widget height:', max(heights))
    print('Largest real browser requests:', request_bytes)


if __name__ == '__main__':
    main()
