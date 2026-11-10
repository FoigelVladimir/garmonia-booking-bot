"""Detailing quiz MVP, Python 3.11+.

Local demo (no packages/token needed):
    python build_and_verify.py
    python bot_mvp.py --serve
    Open http://127.0.0.1:8765
Checks: python bot_mvp.py --self-test

Telegram:
    python -m pip install -r requirements.txt
    Fill BOT_TOKEN and MANAGER_CHAT_ID in .env beside this file.
    Leave MANAGER_USER_IDS empty to authorize working-group administrators.
    python bot_mvp.py
    Send /start to the bot in a private chat.

Custom TelegramMethod adapters and Update middleware support Bot API 10.4
without depending on native widget models in the installed aiogram release.
References: https://core.telegram.org/bots/api#sendwidget
            https://core.telegram.org/bots/widgets

Constructor: present/template_config.json + present/widget_skeleton.html.
Use --config for an alternative constructor; src/widget.html is generated.
Demo limits: ONE process, volatile in-memory sessions/holds/bookings, one shop,
configurable slots in SHOP_TIMEZONE (Asia/Novosibirsk by default).
Restart loses ALL bookings; this is not a persistent production booking system.
No payments or customer text input. Discount is included in every quoted sum.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from present.constructor import load_config, tariff_from_config, text, validate_config

ROOT = Path(__file__).resolve().parent
CONFIG = load_config()
PRICE_VERSION = CONFIG['price_version']
SCHEMA_VERSION = CONFIG['schema_version']
QUOTE_TTL = 300
HOLD_TTL = 600
TARIFF = tariff_from_config(CONFIG)
PAYLOAD = re.compile(r's([0-9]{1,2})\|v([0-9]{1,9})\|c([0-9]{1,2})\|m([0-9]{1,10})\|l([0-9]{1,2})\|t([0-9]{1,2})\|a([01])', re.ASCII)
log = logging.getLogger('detailing')


def read_bot_settings(environ=None):
    env = os.environ if environ is None else environ
    token = env.get('BOT_TOKEN', '').strip()
    target = env.get('MANAGER_CHAT_ID', '').strip()
    if not token or not target:
        raise ValueError('Заполните BOT_TOKEN и MANAGER_CHAT_ID в .env рядом с bot_mvp.py.')
    if re.fullmatch(r'-?[0-9]+', target) and int(target) != 0:
        target = int(target)
    elif not re.fullmatch(r'@[A-Za-z][A-Za-z0-9_]{4,31}', target):
        raise ValueError('MANAGER_CHAT_ID: укажите @username рабочей группы или ненулевой числовой chat ID.')
    raw_ids = env.get('MANAGER_USER_IDS', '').strip()
    ids = set()
    if raw_ids:
        for value in raw_ids.split(','):
            if not re.fullmatch(r'[0-9]+', value.strip()) or int(value) <= 0:
                raise ValueError('MANAGER_USER_IDS: положительные числовые ID через запятую либо пустое значение.')
            ids.add(int(value))
    return token, target, ids


def manager_has_access(user_id, chat_id, manager_chat, manager_ids, member_status=None):
    if chat_id != manager_chat:
        return False
    if manager_chat > 0:
        return user_id == manager_chat
    if manager_ids:
        return user_id in manager_ids
    return member_status in ('creator', 'administrator')


@dataclass(frozen=True)
class Selection:
    schema: int = SCHEMA_VERSION
    version: int = PRICE_VERSION
    car: int = CONFIG['defaults']['category']
    mask: int = CONFIG['defaults']['addons_mask']
    layers: int = CONFIG['defaults']['tier']
    slot: int = CONFIG['defaults']['slot']
    action: int = 0

    def wire(self, **changes):
        p = dict(self.__dict__, **changes)
        return 's{schema}|v{version}|c{car}|m{mask}|l{layers}|t{slot}|a{action}'.format(**p)


def parse_payload(data: str, config=None) -> Selection:
    config = CONFIG if config is None else config
    if not isinstance(data, str) or not 1 <= len(data.encode('utf-8')) <= 64:
        raise ValueError('Payload must be 1–64 UTF-8 bytes')
    match = PAYLOAD.fullmatch(data)
    if not match:
        raise ValueError('Invalid positional payload')
    q = Selection(*map(int, match.groups()))
    steps = config['steps']
    if (q.schema != config['schema_version'] or q.car not in range(len(steps['base']['items']))
            or not 0 <= q.mask < (1 << len(steps['addons']['items']))):
        raise ValueError('Unsupported schema, car or service mask')
    tiers = steps['addons']['tiers']
    if q.layers not in range(1, (tiers['count'] if tiers['addon_id'] is not None else 1) + 1) or q.slot not in range(len(steps['booking']['slots'])):
        raise ValueError('Invalid layers or slot index')
    return q


def calculate_price(q: Selection, tariff=None) -> int:
    p = TARIFF if tariff is None else tariff
    gross = p['b'][q.car] + sum(
        cost * (q.layers * p['k'] if i == p['i'] else 1)
        for i, cost in enumerate(p['s']) if q.mask & (1 << i)
    )
    return gross * (100 - p['d']) // 100


def encode_response(data) -> str:
    raw = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    if len(raw.encode('utf-8')) > 1024:
        raise ValueError('Response exceeds 1024 bytes')
    return raw


@dataclass
class Slot:
    label: str
    starts_at: int
    version_id: int = 0
    booking_id: str | None = None


@dataclass
class Session:
    user_id: int
    chat_id: int
    message_id: int
    widget: bool = True
    selection: Selection = field(default_factory=Selection)
    expires_at: int = 0
    seen_versions: list[int] = field(default_factory=list)
    booking_id: str | None = None
    revision: int = 0


@dataclass
class Booking:
    id: str
    session_key: tuple[int, int]
    user_id: int
    selection: Selection
    amount: int
    expires_at: int
    version_id: int
    status: str = 'held'
    notified: bool = False
    notifying: bool = False
    manager_message_id: int | None = None
    notice_after: float = 0


class BookingEngine:
    def __init__(self, clock=time.time, config=None, config_path=None):
        self.config = load_config(config_path) if config is None else copy.deepcopy(validate_config(config))
        self.clock = clock
        self.lock = asyncio.Lock()
        self.price_version = self.config['price_version']
        self.tariff = tariff_from_config(self.config)
        self.car_names = tuple(x['label'] for x in self.config['steps']['base']['items'])
        self.service_names = tuple(x['label'] for x in self.config['steps']['addons']['items'])
        self.messages = self.config['texts']['messages']
        try:
            shop_tz = ZoneInfo(os.getenv('SHOP_TIMEZONE', 'Asia/Novosibirsk'))
        except ZoneInfoNotFoundError:
            # Windows without tzdata: correct fixed offset for the default shop.
            if os.getenv('SHOP_TIMEZONE', 'Asia/Novosibirsk') != 'Asia/Novosibirsk':
                raise
            shop_tz = timezone(timedelta(hours=7))
        tomorrow = datetime.fromtimestamp(clock(), shop_tz) + timedelta(days=self.config['steps']['booking']['day_offset'])
        self.slots = []
        for label in self.config['steps']['booking']['slots']:
            hour, minute = map(int, label.split(':'))
            date = tomorrow.replace(hour=hour, minute=minute, second=0, microsecond=0)
            self.slots.append(Slot(date.strftime('%d.%m %H:%M'), int(date.timestamp())))
        self.sessions: dict[tuple[int, int], Session] = {}
        self.bookings: dict[str, Booking] = {}

    def open_session(self, user_id, chat_id, message_id, widget=True):
        d = self.config['defaults']
        selection = Selection(self.config['schema_version'], self.price_version,
                              d['category'], d['addons_mask'], d['tier'], d['slot'])
        s = Session(user_id, chat_id, message_id, widget, selection=selection,
                    expires_at=int(self.clock()) + QUOTE_TTL,
                    seen_versions=[slot.version_id for slot in self.slots])
        self.sessions[chat_id, message_id] = s
        return s

    def sweep(self):
        changed = []
        for b in self.bookings.values():
            if b.status == 'held' and self.clock() >= b.expires_at:
                b.status = 'expired'
                slot = self.slots[b.selection.slot]
                if slot.booking_id == b.id:
                    slot.booking_id = None
                    slot.version_id += 1
                changed.append(b)
        return changed

    def snapshot(self, s: Session, ok=1, code='', msg=''):
        self.sweep()
        b = self.bookings.get(s.booking_id or '')
        active = b is not None and b.status in ('held', 'confirmed')
        q = b.selection if active else s.selection
        status = b.status if b else 'quote'
        s.revision += 1
        data = {'ok': ok, 'v': self.price_version,
                'sum': b.amount if active else calculate_price(q, self.tariff),
                'exp': (self.slots[q.slot].starts_at if b.status == 'confirmed' else b.expires_at) if active else s.expires_at,
                'slots': [x.label for x in self.slots],
                'free': sum(1 << i for i, slot in enumerate(self.slots)
                            if slot.starts_at > self.clock() and (slot.booking_id is None or (active and slot.booking_id == b.id))),
                'p': copy.deepcopy(self.tariff), 'st': status, 'r': s.revision,
                'sel': [q.car, q.mask, q.layers, q.slot], 'msg': msg or self.messages[status]}
        if code:
            data['code'] = code
        if b:
            data['rid'] = b.id
        encode_response(data)
        return data

    async def handle(self, key, user_id, wire):
        q = parse_payload(wire, self.config)
        async with self.lock:
            self.sweep()
            s = self.sessions.get(key)
            if s is None or s.user_id != user_id:
                raise PermissionError('Unknown widget or wrong owner')
            # Recalculate even for refresh, stale prices and repeated actions.
            amount = calculate_price(q, self.tariff)
            b = self.bookings.get(s.booking_id or '')
            if b and b.status in ('held', 'confirmed'):
                return self.snapshot(s), None
            s.selection = q
            if q.version != self.price_version:
                s.expires_at = int(self.clock()) + QUOTE_TTL
                s.seen_versions = [x.version_id for x in self.slots]
                return self.snapshot(s, 0, 'PRICE_CHANGED', self.messages['PRICE_CHANGED']), None
            if q.action == 0:
                s.booking_id = None
                s.expires_at = int(self.clock()) + QUOTE_TTL
                s.seen_versions = [x.version_id for x in self.slots]
                return self.snapshot(s), None
            if self.clock() >= s.expires_at:
                return self.snapshot(s, 0, 'EXPIRED', self.messages['EXPIRED']), None
            # A second widget for the same user cannot create another active hold.
            existing = next((x for x in self.bookings.values()
                             if x.user_id == user_id and x.status in ('held', 'confirmed')), None)
            if existing:
                return self.snapshot(s, 0, 'ALREADY_BOOKED', self.messages['ALREADY_BOOKED']), None
            slot = self.slots[q.slot]
            if slot.booking_id or slot.starts_at <= self.clock() or slot.version_id != s.seen_versions[q.slot]:
                s.seen_versions = [x.version_id for x in self.slots]
                return self.snapshot(s, 0, 'SLOT_CHANGED', self.messages['SLOT_CHANGED']), None
            slot.version_id += 1
            b = Booking(secrets.token_hex(6), key, user_id, q, amount,
                        int(self.clock()) + HOLD_TTL, slot.version_id)
            self.bookings[b.id] = b
            slot.booking_id = s.booking_id = b.id
            return self.snapshot(s), b

    async def decide(self, booking_id, version_id, confirm):
        async with self.lock:
            self.sweep()
            b = self.bookings.get(booking_id)
            if not b or b.version_id != version_id:
                raise ValueError('Unknown or obsolete reservation')
            if b.status != 'held':
                return b, False
            slot = self.slots[b.selection.slot]
            if slot.booking_id != b.id or slot.version_id != version_id:
                raise ValueError('Slot version conflict')
            b.status = 'confirmed' if confirm else 'rejected'
            slot.version_id += 1
            if not confirm:
                slot.booking_id = None
            return b, True


def serve(port, config_path=None):
    """Loopback testbench uses the SAME engine as the Telegram handlers."""
    from build_and_verify import build
    engine = BookingEngine(config_path=config_path)
    build(config=engine.config)
    loop = asyncio.new_event_loop()
    clients = {}
    access = threading.RLock()

    def serialized(handler):
        def run(request):
            with access:
                return handler(request)
        return run

    def get_client(client):
        if client not in ('1', '2'):
            raise ValueError('Unknown demo client')
        if client not in clients:
            clients[client] = engine.open_session(int(client), int(client), 1)
        return clients[client]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, data, mime='application/json; charset=utf-8'):
            body = json.dumps(data, ensure_ascii=False).encode() if isinstance(data, (dict, list)) else data
            self.send_response(code)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        @serialized
        def do_GET(self):
            url = urlsplit(self.path)
            static = {'/': ('sandbox_emulator.html', 'text/html; charset=utf-8'),
                      '/src/widget.html': ('src/widget.html', 'text/html; charset=utf-8'),
                      '/dist/widget.min.html': ('dist/widget.min.html', 'text/html; charset=utf-8')}
            if url.path in static:
                name, mime = static[url.path]
                return self.reply(200, (ROOT / name).read_bytes(), mime)
            if url.path == '/emulator/state':
                try:
                    s = get_client(parse_qs(url.query).get('client', ['1'])[0])
                    data = engine.snapshot(s)
                    bookings = [{'id': b.id, 'user': b.user_id, 'sum': b.amount,
                                 'slot': engine.slots[b.selection.slot].label, 'status': b.status,
                                 'exp': b.expires_at, 'version': b.version_id}
                                for b in engine.bookings.values()]
                    return self.reply(200, {'state': data, 'bookings': bookings})
                except ValueError as error:
                    return self.reply(400, {'error': str(error)})
            return self.reply(404, {'error': 'Not found'})

        @serialized
        def do_POST(self):
            nonlocal engine
            # Loopback-only tool; disallow browser requests from foreign origins.
            if self.headers.get('Origin') not in (None, f'http://127.0.0.1:{port}', f'http://localhost:{port}'):
                return self.reply(403, {'error': 'Foreign origin'})
            try:
                length = int(self.headers.get('Content-Length', 0))
                if not 0 < length <= 2048:
                    raise ValueError('Invalid body size')
                body = json.loads(self.rfile.read(length))
                s = get_client(str(body.get('client', '1')))
                if self.path == '/emulator/query':
                    result, _ = loop.run_until_complete(engine.handle((s.chat_id, s.message_id), s.user_id, body['data']))
                    return self.reply(200, {'result': encode_response(result)})
                if self.path == '/emulator/admin':
                    b, changed = loop.run_until_complete(engine.decide(body['id'], int(body['version']), bool(body['confirm'])))
                    return self.reply(200, {'status': b.status, 'changed': changed})
                if self.path == '/emulator/control':
                    action = body['action']
                    if action == 'price':
                        engine.tariff['b'] = [x + 500 for x in engine.tariff['b']]
                        engine.price_version += 1
                    elif action == 'expire':
                        s.expires_at = int(engine.clock()) - 1
                    elif action == 'reset':
                        engine = BookingEngine(config_path=config_path)
                        clients.clear()
                    else:
                        raise ValueError('Unknown control')
                    return self.reply(200, {'ok': 1})
                return self.reply(404, {'error': 'Not found'})
            except (ValueError, KeyError, TypeError, PermissionError) as error:
                return self.reply(400, {'error': str(error)})

    print(f'Demo: http://127.0.0.1:{port}  (Ctrl+C to stop)', flush=True)
    # Browsers open idle speculative connections: a single-threaded HTTPServer
    # can block on one of them. Serialize engine access, not socket acceptance.
    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        loop.close()


async def run_bot(config_path=None):
    try:
        from dotenv import load_dotenv
    except ImportError as error:
        raise SystemExit('Установите зависимости: python -m pip install -r requirements.txt') from error
    load_dotenv(ROOT / '.env', override=False, encoding='utf-8-sig')
    try:
        token, manager_target, manager_ids = read_bot_settings()
    except ValueError as error:
        raise SystemExit(str(error)) from None
    try:
        from aiogram import BaseMiddleware, Bot, Dispatcher, F
        from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
        from aiogram.filters import CommandStart
        from aiogram.methods.base import TelegramMethod
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message
    except ImportError as error:
        raise SystemExit('Установите зависимости: python -m pip install -r requirements.txt') from error
    from build_and_verify import build
    engine = BookingEngine(config_path=config_path)
    html = build(config=engine.config)
    cfg = engine.config
    label = lambda key: text(cfg, key)
    bot, dp = Bot(token=token), Dispatcher()
    try:
        chat = await bot.get_chat(manager_target, request_timeout=5)
        if chat.type not in ('private', 'group', 'supergroup'):
            raise ValueError('Unsupported manager chat')
        manager_chat = chat.id
        if chat.type != 'private' and not manager_ids:
            me = await bot.get_me(request_timeout=5)
            membership = await bot.get_chat_member(manager_chat, me.id, request_timeout=5)
            if membership.status not in ('creator', 'administrator'):
                raise ValueError('Bot must be a group administrator')
    except (TelegramAPIError, TimeoutError, ValueError):
        await bot.session.close()
        raise SystemExit('Проверьте MANAGER_CHAT_ID и доступ бота к чату. Для режима без списка ID сделайте бота администратором рабочей группы.') from None

    class SendWidget(TelegramMethod[Message]):
        __api_method__: ClassVar[str] = 'sendWidget'
        __returning__: ClassVar[Any] = Message
        chat_id: int
        html: str
        height: int = 520
        allow_queries: bool = True
        chat_data: str
        caption: str = cfg['branding']['caption']
        reply_markup: InlineKeyboardMarkup

    class AnswerWidgetQuery(TelegramMethod[bool]):
        __api_method__: ClassVar[str] = 'answerWidgetQuery'
        __returning__: ClassVar[Any] = bool
        widget_query_id: str
        data: str

    class EditMessageWidgetData(TelegramMethod[bool]):
        __api_method__: ClassVar[str] = 'editMessageWidgetData'
        __returning__: ClassVar[Any] = bool
        chat_id: int
        message_id: int
        chat_data: str

    def keyboard(rows):
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data=data) for text, data in row] for row in rows])

    def fallback_keyboard(s, state):
        q = s.selection
        def action(text, **changes):
            return text, 'q:' + q.wire(version=engine.price_version, action=0, **changes)
        if state['st'] in ('held', 'confirmed'):
            return keyboard([[action(label('status_refresh'))]])
        choices = [action(('✓ ' if q.car == i else '') + name, car=i) for i, name in enumerate(engine.car_names)]
        rows = [choices[i:i + 3] for i in range(0, len(choices), 3)]
        rows += [[action(('✓ ' if q.mask & (1 << i) else '') + name, mask=q.mask ^ (1 << i))]
                 for i, name in enumerate(engine.service_names)]
        tiers = cfg['steps']['addons']['tiers']
        if tiers['addon_id'] is not None:
            choices = [action(f"{i} {tiers['button_suffix']}", layers=i) for i in range(1, tiers['count'] + 1)]
            rows += [choices[i:i + 3] for i in range(0, len(choices), 3)]
        rows += [[action(('✓ ' if q.slot == i else '') + slot.label, slot=i)]
                 for i, slot in enumerate(engine.slots) if state['free'] & (1 << i)]
        rows += [[(label('fallback_cta'), 'q:' + q.wire(version=engine.price_version, action=1))], [action(label('refresh'))]]
        return keyboard(rows)

    def fallback_text(state):
        c, m, layers, slot = state['sel']
        services = ', '.join(name for i, name in enumerate(engine.service_names) if m & (1 << i)) or label('base_only')
        tier_line = f"{cfg['steps']['addons']['tiers']['label']} {layers}\n" if engine.tariff['i'] >= 0 else ''
        return (f"{engine.car_names[c]} · {services}\n{tier_line}"
                f"{state['slots'][slot]}\n{label('total_label')} {state['sum']:,}{label('currency')}\n\n{state['msg']}")

    async def publish(s, state=None):
        state = state or engine.snapshot(s)
        try:
            if s.widget:
                await bot(EditMessageWidgetData(chat_id=s.chat_id, message_id=s.message_id,
                                                chat_data=encode_response(state)), request_timeout=3)
            else:
                await bot.edit_message_text(chat_id=s.chat_id, message_id=s.message_id,
                                            text=fallback_text(state), reply_markup=fallback_keyboard(s, state), request_timeout=3)
        except TelegramBadRequest as error:
            if 'message is not modified' not in error.message:
                log.warning('State edit failed for message %s', s.message_id)
        except (TelegramAPIError, TimeoutError):
            log.warning('State push unavailable; the user can refresh message %s', s.message_id)

    async def notify(b):
        if b.notified or b.notifying or b.status != 'held' or time.time() < b.notice_after:
            return
        b.notifying = True
        try:
            q = b.selection
            msg = await bot.send_message(manager_chat,
                f'Заявка {b.id}\nКлиент ID: {b.user_id}\n{engine.car_names[q.car]}, услуги: {q.mask}, {cfg["steps"]["addons"]["tiers"]["label"]} {q.layers}\n'
                f'{engine.slots[q.slot].label}\n{label("total_label")} {b.amount}{label("currency")}\nРезерв: 10 минут.',
                reply_markup=keyboard([[(text, f'hold:{b.id}:{b.version_id}:{action}')
                                        for text, action in [('Подтвердить', 'yes'), ('Отклонить', 'no')]]]), request_timeout=3)
            b.manager_message_id = msg.message_id
            b.notified = True
        except TelegramRetryAfter as error:
            b.notice_after = time.time() + error.retry_after
        except (TelegramAPIError, TimeoutError):
            b.notice_after = time.time() + 15
            log.warning('Manager notification queued for retry: %s', b.id)
        finally:
            b.notifying = False

    @dp.message(CommandStart())
    async def start(message):
        if message.chat.type != 'private':
            await message.answer('Откройте бота в личном чате.')
            return
        temporary_id = -secrets.randbits(63)
        provisional = engine.open_session(message.from_user.id, message.chat.id, temporary_id)
        state = encode_response(engine.snapshot(provisional))
        try:
            sent = await bot(SendWidget(chat_id=message.chat.id, html=html, chat_data=state,
                reply_markup=keyboard([[(cfg['branding']['fallback_label'], 'fallback')]])))
            engine.sessions.pop((message.chat.id, temporary_id))
            provisional.message_id = sent.message_id
            engine.sessions[message.chat.id, sent.message_id] = provisional
        except TelegramAPIError:
            engine.sessions.pop((message.chat.id, temporary_id), None)
            await message.answer(label('fallback_intro'), reply_markup=keyboard([[(cfg['branding']['fallback_label'], 'fallback')]]))

    class WidgetMiddleware(BaseMiddleware):
        async def __call__(self, handler, event, data):
            query = getattr(event, 'widget_query', None)
            if not query:
                return await handler(event, data)
            raw = query if isinstance(query, dict) else query.model_dump(by_alias=True)
            try:
                key = raw['chat']['id'], raw['message_id']
                uid = raw['from']['id']
                if raw['chat']['type'] != 'private' or uid != key[0]:
                    raise PermissionError('Private widgets only')
                state, created = await engine.handle(key, uid, raw['data'])
            except (ValueError, KeyError, TypeError, PermissionError):
                state, created = {'ok': 0, 'msg': 'Расчёт недоступен. Откройте /start заново.'}, None
            # Always answer BEFORE outbound notifications or persistent state edits.
            await bot(AnswerWidgetQuery(widget_query_id=raw['id'], data=encode_response(state)), request_timeout=3)
            if created:
                await notify(created)
            s = engine.sessions.get(key) if 'key' in locals() else None
            if s and 'r' in state:
                await publish(s, state)

    dp.update.outer_middleware(WidgetMiddleware())

    @dp.callback_query(F.data == 'fallback')
    async def fallback(callback):
        await callback.answer()
        if not callback.message or callback.message.chat.type != 'private' or callback.from_user.id != callback.message.chat.id:
            return
        message = await bot.send_message(callback.from_user.id, 'Готовим расчёт…')
        s = engine.open_session(callback.from_user.id, message.chat.id, message.message_id, widget=False)
        await publish(s)

    @dp.callback_query(F.data.startswith('q:'))
    async def fallback_action(callback):
        if not callback.message:
            return await callback.answer('Откройте /start', show_alert=True)
        key = callback.message.chat.id, callback.message.message_id
        try:
            state, created = await engine.handle(key, callback.from_user.id, callback.data[2:])
        except (ValueError, PermissionError):
            return await callback.answer('Расчёт недоступен. Откройте /start.', show_alert=True)
        await callback.answer()
        if created:
            await notify(created)
        await publish(engine.sessions[key], state)

    @dp.callback_query(F.data.startswith('hold:'))
    async def manager_action(callback):
        if not callback.message or callback.message.chat.id != manager_chat:
            return await callback.answer('Недостаточно прав', show_alert=True)
        status = None
        if manager_chat < 0 and not manager_ids:
            try:
                member = await bot.get_chat_member(manager_chat, callback.from_user.id, request_timeout=3)
                status = member.status
            except (TelegramAPIError, TimeoutError):
                return await callback.answer('Не удалось проверить права. Попробуйте позже.', show_alert=True)
        if not manager_has_access(callback.from_user.id, callback.message.chat.id, manager_chat, manager_ids, status):
            return await callback.answer('Недостаточно прав', show_alert=True)
        try:
            _, rid, version, decision = callback.data.split(':')
            if decision not in ('yes', 'no'):
                raise ValueError('Invalid decision')
            b, changed = await engine.decide(rid, int(version), decision == 'yes')
        except ValueError:
            return await callback.answer('Резерв недоступен', show_alert=True)
        await callback.answer({'confirmed': 'Подтверждено', 'rejected': 'Отклонено', 'expired': 'Резерв истёк'}.get(b.status, b.status))
        if changed:
            await publish(engine.sessions[b.session_key])
            try:
                await bot.send_message(b.user_id, 'Запись подтверждена.' if b.status == 'confirmed' else 'Заявка отклонена. Выберите другое время.')
                await callback.message.edit_reply_markup(reply_markup=None)
            except TelegramAPIError:
                log.warning('Customer notification unavailable for booking %s', b.id)

    async def maintenance():
        while True:
            for b in engine.sweep():
                await publish(engine.sessions[b.session_key])
            for b in list(engine.bookings.values()):
                await notify(b)
            await asyncio.sleep(5)

    task = asyncio.create_task(maintenance())
    try:
        await dp.start_polling(bot, allowed_updates=['message', 'callback_query', 'widget_query'], handle_signals=False)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await bot.session.close()


def self_test():
    """Business invariants, not implementation-mirroring smoke assertions."""
    import unittest

    class SettingsTests(unittest.TestCase):
        def test_public_group_needs_no_personal_ids(self):
            token, target, ids = read_bot_settings({'BOT_TOKEN': 'test-only', 'MANAGER_CHAT_ID': '@detailing_team'})
            self.assertEqual(target, '@detailing_team')
            self.assertEqual(ids, set())

        def test_private_and_group_numeric_targets(self):
            for raw in ('999', '-1001234567890'):
                _, target, ids = read_bot_settings({'BOT_TOKEN': 'test-only', 'MANAGER_CHAT_ID': raw,
                                                   'MANAGER_USER_IDS': '1, 2'})
                self.assertEqual(target, int(raw))
                self.assertEqual(ids, {1, 2})

        def test_invalid_configuration_fails_without_echoing_token(self):
            for fields in ({}, {'MANAGER_CHAT_ID': '0'}, {'MANAGER_CHAT_ID': '@'},
                           {'MANAGER_CHAT_ID': '999', 'MANAGER_USER_IDS': '-1'},
                           {'MANAGER_CHAT_ID': '999', 'MANAGER_USER_IDS': '1,'}):
                with self.subTest(fields=fields), self.assertRaises(ValueError) as caught:
                    read_bot_settings({'BOT_TOKEN': 'secret-test-value', **fields})
                self.assertNotIn('secret-test-value', str(caught.exception))

        def test_group_roles_do_not_grant_customer_management(self):
            for role in ('creator', 'administrator'):
                self.assertTrue(manager_has_access(42, -100, -100, set(), role))
            for role in ('member', 'left', 'kicked', 'restricted', None):
                self.assertFalse(manager_has_access(42, -100, -100, set(), role))
            self.assertFalse(manager_has_access(42, -101, -100, set(), 'creator'))

        def test_explicit_allowlist_and_private_owner(self):
            self.assertTrue(manager_has_access(42, -100, -100, {42}))
            self.assertFalse(manager_has_access(7, -100, -100, {42}, 'administrator'))
            self.assertTrue(manager_has_access(42, 42, 42, set()))
            self.assertFalse(manager_has_access(7, 42, 42, {7}))

    class EngineTests(unittest.IsolatedAsyncioTestCase):
        async def asyncSetUp(self):
            self.now = [1800000000.0]
            self.engine = BookingEngine(clock=lambda: self.now[0])
            self.s1 = self.engine.open_session(1, 1, 10)
            self.s2 = self.engine.open_session(2, 2, 20)

        async def test_strict_transport_validation(self):
            for value in ('s1|v12|c3|m1|l1|t0|a1', 's1|v12|c0|m8|l1|t0|a1',
                          's1|v12|c0|m1|l0|t0|a1', 's2|v12|c0|m1|l1|t0|a1',
                          's1|v12|c0|m1|l1|t5|a1', 's1|v12|c0|m1|l1|t0|a1\n',
                          '{}', 'я' * 33, Selection().wire() + '|sum1', None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    parse_payload(value)
            self.assertEqual(parse_payload(Selection(mask=7, layers=3).wire()).mask, 7)

        async def test_price_and_every_selection_fit_transport(self):
            self.assertEqual(calculate_price(Selection(car=2, mask=5, layers=3)), 16560)
            for car in range(3):
                for mask in range(8):
                    for layers in range(1, 4):
                        q = Selection(car=car, mask=mask, layers=layers)
                        result, _ = await self.engine.handle((1, 10), 1, q.wire())
                        self.assertEqual(result['sum'], calculate_price(q))
                        self.assertLessEqual(len(encode_response(result).encode()), 1024)

        async def test_concurrent_last_slot_and_repeat_are_idempotent(self):
            wire = Selection(action=1).wire()
            results = await asyncio.gather(self.engine.handle((1, 10), 1, wire),
                                           self.engine.handle((2, 20), 2, wire))
            self.assertEqual(sum(created is not None for _, created in results), 1)
            state, _ = results[0]
            repeated, created = await self.engine.handle((1, 10), 1, wire)
            self.assertIsNone(created)
            self.assertEqual(repeated['rid'], state['rid'])
            self.assertEqual(len(self.engine.bookings), 1)

        async def test_new_price_requires_second_confirmation(self):
            self.engine.tariff['b'][0] += 1000
            self.engine.price_version += 1
            state, created = await self.engine.handle((1, 10), 1, Selection(action=1).wire())
            self.assertIsNone(created)
            self.assertEqual(state['code'], 'PRICE_CHANGED')
            self.assertEqual(state['sum'], 7920)
            _, created = await self.engine.handle((1, 10), 1, Selection(version=13, action=1).wire())
            self.assertEqual(created.amount, 7920)

        async def test_server_ttl_cannot_be_bypassed(self):
            self.now[0] += QUOTE_TTL
            state, created = await self.engine.handle((1, 10), 1, Selection(action=1).wire())
            self.assertEqual(state['code'], 'EXPIRED')
            self.assertIsNone(created)
            await self.engine.handle((1, 10), 1, Selection().wire())
            _, created = await self.engine.handle((1, 10), 1, Selection(action=1).wire())
            self.assertIsNotNone(created)

        async def test_expired_manager_button_cannot_claim_new_hold(self):
            _, first = await self.engine.handle((1, 10), 1, Selection(action=1).wire())
            self.now[0] += HOLD_TTL
            await self.engine.handle((2, 20), 2, Selection().wire())
            _, second = await self.engine.handle((2, 20), 2, Selection(action=1).wire())
            b, changed = await self.engine.decide(first.id, first.version_id, True)
            self.assertEqual(b.status, 'expired')
            self.assertFalse(changed)
            self.assertEqual(self.engine.slots[0].booking_id, second.id)

        async def test_reject_releases_and_confirm_keeps_slot(self):
            _, first = await self.engine.handle((1, 10), 1, Selection(action=1).wire())
            await self.engine.decide(first.id, first.version_id, False)
            await self.engine.handle((2, 20), 2, Selection().wire())
            _, second = await self.engine.handle((2, 20), 2, Selection(action=1).wire())
            await self.engine.decide(second.id, second.version_id, True)
            self.now[0] += HOLD_TTL + 1
            self.engine.sweep()
            self.assertEqual(second.status, 'confirmed')
            self.assertEqual(self.engine.slots[0].booking_id, second.id)
            _, changed = await self.engine.decide(second.id, second.version_id, False)
            self.assertFalse(changed)

        async def test_owner_and_slot_version_checks(self):
            with self.assertRaises(PermissionError):
                await self.engine.handle((1, 10), 2, Selection(action=1).wire())
            self.engine.slots[0].version_id += 1
            result, created = await self.engine.handle((1, 10), 1, Selection(action=1).wire())
            self.assertIsNone(created)
            self.assertEqual(result['code'], 'SLOT_CHANGED')

        async def test_one_user_cannot_book_via_second_message(self):
            await self.engine.handle((1, 10), 1, Selection(action=1).wire())
            self.engine.open_session(1, 1, 11)
            state, created = await self.engine.handle((1, 11), 1, Selection(slot=1, action=1).wire())
            self.assertIsNone(created)
            self.assertEqual(state['code'], 'ALREADY_BOOKED')

    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(cls)
                               for cls in (SettingsTests, EngineTests))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--serve', action='store_true', help='Run the local browser testbench')
    group.add_argument('--self-test', action='store_true', help='Run offline business-rule tests')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--config', type=Path, help='Constructor JSON (defaults to present/template_config.json)')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.self_test:
        self_test()
    elif args.serve:
        serve(args.port, args.config)
    else:
        try:
            asyncio.run(run_bot(args.config))
        except KeyboardInterrupt:
            pass
