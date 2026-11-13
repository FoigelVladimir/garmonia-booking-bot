"""Persistent, revision-bound chat booking; prices are deliberately unknown."""
import json
import re
import secrets
from datetime import date, datetime, timedelta

from garmonia_demo.domain.visit import cottage_min_nights

from garmonia_demo.application.inquiries import FOREIGN_PHONE_HINT, LOCAL_TIME_HINT, parse_local_time


LABELS = {
    'category': 'Что хотите забронировать?',
    'bath_day': 'Введите желаемую дату бани в формате ДД.ММ.ГГГГ. Например: 21.11.2026.',
    'time': 'Во сколько начать баню? ' + LOCAL_TIME_HINT,
    'hours': 'На сколько часов нужна баня? Напишите целое число, минимум 3 часа.',
    'guests': 'Сколько взрослых гостей будет в бане? Напишите число. На сайте рекомендовано до 8 гостей; большую компанию нужно согласовать с администратором.',
    'cottage_day': 'Введите желаемую дату заезда в формате ДД.ММ.ГГГГ. Например: 21.11.2026.',
    'nights': 'На сколько ночей нужен коттедж? От 1 до 30.',
    'party': 'Сколько гостей будет в коттедже? Напишите число. Тариф на сайте рассчитан на 10 гостей с доплатой за дополнительных; вместимость подтвердит администратор.',
}
CATEGORIES = ('Только баня', 'Только коттедж', 'Баня и коттедж')
CONTACT_PROMPT = (
    'При записи без виджета все дополнительные услуги (банный чан, программы парения и детали размещения) '
    'согласовываются напрямую с менеджером.\n\n'
    'Напишите одним сообщением ваше Имя и номер телефона (например: Иван +79991234567), '
    'чтобы мы передали заявку менеджеру для уточнения деталей.\n' + FOREIGN_PHONE_HINT
)


def summary(values):
    lines = ['Проверьте заявку', CATEGORIES[values['mode']]]
    if values['mode'] != 1:
        lines += [f"Баня: {values['bath_day']} в {values['time']} (местное время), {values['hours']} ч",
                  f"Взрослых гостей: {values['guests']}"]
        if values['guests'] > 8:
            lines.append('Компания больше рекомендованных 8 гостей: возможность посещения нужно согласовать.')
    if values['mode']:
        checkout = date.fromisoformat(values['cottage_day']) + timedelta(days=values['nights'])
        lines += [f"Коттедж: заезд {values['cottage_day']}, выезд {checkout.isoformat()}",
                  f"Ночей: {values['nights']}, гостей: {values['party']}"]
    if note := values.get('note'):
        lines.append(f'Пожелания: {note}')
    lines.append('Даты и время желаемые. Стоимость и свободное время подтвердит администратор.')
    return '\n'.join(lines)


class SimpleBooking:
    def __init__(self, inquiries):
        self.i = inquiries

    def current(self, db, chat, *, include_paused=False):
        row = db.execute("SELECT * FROM simple_bookings WHERE chat_id=? AND status IN ('active', ?)",
                         (chat, 'paused' if include_paused else 'active')).fetchone()
        return dict(row) if row else None

    def save(self, db, row):
        row['version'] += 1
        db.execute('UPDATE simple_bookings SET version=?,step=?,data=?,status=? WHERE chat_id=?',
                   (row['version'], row['step'], json.dumps(row['values'], ensure_ascii=False), row['status'], row['chat_id']))

    def load(self, row):
        row['values'] = json.loads(row['data'])
        if row['step'] == 'note':
            row['step'] = 'contact'
        return row

    def button(self, row, text, action):
        return {'text': text, 'callback_data': f"simple:{row['token']}:{row['version']}:{action}"}

    def menu(self, db, ctx, row, text, choices):
        buttons = [[self.button(row, label, action)] for label, action in choices]
        if not any(action == 'return_rules' for _, action in choices):
            buttons.append([self.button(row, 'Правила отдыха', 'rules')])
        self.i.message(db, ctx, row['chat_id'], text, markup={'inline_keyboard': buttons})

    def rules(self, db, ctx, row):
        from garmonia_demo.domain.pricing import BATH_RULES_TEXT
        self.menu(db, ctx, row, BATH_RULES_TEXT, [('Вернуться к записи', 'return_rules')])

    def start(self, db, ctx, chat):
        row = self.current(db, chat, include_paused=True)
        if row:
            row = self.load(row)
            self.preserve_contacts(db, ctx, row)
            self.i.abort_contact_input(db, chat, ctx[2])
            row['status'] = 'active'
            self.save(db, row)
            self.menu(db, ctx, row, 'Есть незавершённая запись. Продолжить?',
                      [('Продолжить', 'resume'), ('Начать заново', 'new'), ('Отменить', 'cancel')])
        else:
            self.new(db, ctx, chat)
        return ''

    def new(self, db, ctx, chat):
        self.i.abort_contact_input(db, chat, ctx[2])
        db.execute("INSERT OR REPLACE INTO simple_bookings (chat_id,token,version,step,data,status) "
                   "VALUES(?,?,0,'category','{}','active')",
                   (chat, secrets.token_hex(6)))
        self.render(db, ctx, self.load(self.current(db, chat)))

    def steps(self, values):
        mode = values.get('mode', 0)
        return ['category'] + (['bath_day', 'time', 'hours', 'guests'] if mode != 1 else []) + (
            ['cottage_day', 'nights', 'party'] if mode else []) + ['contact']

    def render(self, db, ctx, row):
        step, v = row['step'], row['values']
        if step == 'contact':
            self.contact(db, ctx, row)
            return
        choices = []
        text = LABELS.get(step, 'Что изменить?')
        if step == 'category':
            choices = [(label, 'mode' + str(n)) for n, label in enumerate(CATEGORIES)]
        elif step in ('bath_day', 'cottage_day'):
            text += '\nЭто желаемая дата, а не подтверждение наличия мест.'
        elif step == 'nights':
            low = cottage_min_nights(date.fromisoformat(v['cottage_day']))
            text = f'На сколько ночей нужен коттедж? От {low} до 30.'
            if low == 2:
                text += '\nС 1 июня по 31 августа коттедж сдаётся минимум на две ночи.'
        elif step == 'party':
            checkout = date.fromisoformat(v['cottage_day']) + timedelta(days=v['nights'])
            text += f'\nЖелаемый выезд: {checkout.isoformat()}. Заезд с 16:00, выезд до 12:00 по местному времени.'
        elif step == 'edit':
            choices = [(LABELS[s].split('?')[0], 'edit' + s) for s in self.steps(v) if s != 'contact']
            choices += [('Вернуться к проверке', 'review')]
        if step != 'category' or v.get('editing'):
            choices += [('Назад', 'back')]
        choices += [('Отменить', 'cancel')]
        if step in v:
            text += f"\nСейчас: {v[step]}"
        self.menu(db, ctx, row, text, choices)

    def contact(self, db, ctx, row):
        from garmonia_demo.domain.pricing import manual_estimate
        from garmonia_demo.application.quotes import DEFAULT_SELECTION
        v = row['values']
        now = datetime.fromtimestamp(ctx[2], self.i.quotes.timezone)
        horizon = self.i.quotes.catalog['proposed_design_defaults']['date_horizon_days']
        for key in ('bath_day', 'cottage_day'):
            if key in self.steps(v) and not now.date() <= date.fromisoformat(v[key]) <= now.date() + timedelta(days=horizon):
                v['repairing'] = True
                row['step'] = key
                self.save(db, row)
                self.i.message(db, ctx, row['chat_id'], 'Желаемая дата устарела. Выберите её снова.')
                self.render(db, ctx, row)
                return
        if v['mode'] and v['nights'] < cottage_min_nights(date.fromisoformat(v['cottage_day'])):
            self.i.abort_contact_input(db, row['chat_id'], ctx[2])
            row['step'] = 'nights'
            self.save(db, row)
            self.render(db, ctx, row)
            return
        if v['mode'] != 1 and datetime.fromisoformat(v['bath_day'] + 'T' + v['time']).replace(tzinfo=now.tzinfo) <= now:
            v['repairing'] = True
            row['step'] = 'time'
            self.save(db, row)
            self.i.message(db, ctx, row['chat_id'], 'Желаемое время уже прошло. Измените дату или время.')
            self.render(db, ctx, row)
            return
        self.preserve_contacts(db, ctx, row)
        v.pop('contact_editing', None)
        v.pop('repairing', None)
        self.i.abort_contact_input(db, row['chat_id'], ctx[2])
        qid = v.get('quote_id')
        if not qid or not db.execute('SELECT 1 FROM quotes WHERE id=? AND owner_id=? AND expires_at>?',
                                    (qid, row['chat_id'], ctx[2])).fetchone():
            qid = self.i.quotes.create(db, row['chat_id'], ctx[2], product='cottage' if v['mode'] == 1 else 'bath')
            v['quote_id'] = qid
        head = db.execute('SELECT current_revision FROM quotes WHERE id=?', (qid,)).fetchone()[0]
        price = manual_estimate([None] * 4, ['fallback'])
        revision = self.i.quotes.save(db, qid, head, DEFAULT_SELECTION, ctx[2], price)
        snapshot = {'mode': v['mode'], 'is_fallback': True, 'simple_visit': {k: val for k, val in v.items() if k != 'note'},
                    'price': price, 'note': v.get('note', '')}
        self.save(db, row)
        token = secrets.token_urlsafe(12)
        text = (summary(v) + f"\nИмя: {v['client_name']}\nТелефон: {v['client_phone']}" if v.get('client_name') and v.get('client_phone')
                else CONTACT_PROMPT)
        job = self.i.message(db, ctx, row['chat_id'], text, qid, self.i.simple_navigation(db, row['chat_id']))
        db.execute("INSERT INTO inquiry_prompts(token,job_id,quote_id,actor_id,chat_id,kind,data,expires_at) VALUES(?,?,?,?,?,?,?,?)",
                   (token, job, qid, row['chat_id'], row['chat_id'], 'contact_details',
                    json.dumps({'revision': revision, 'snapshot': snapshot, 'prior': None}, ensure_ascii=False), ctx[2] + 86400))
        prompt = db.execute('SELECT * FROM inquiry_prompts WHERE quote_id=? AND result_id IS NULL AND expires_at>? ORDER BY rowid DESC LIMIT 1', (qid, ctx[2])).fetchone()
        data = json.loads(prompt['data'])
        if v.get('client_name') and v.get('client_phone'):
            data['snapshot'].update(client_name=v['client_name'], client_phone=v['client_phone'])
            self.i.confirm_contacts(db, ctx, prompt, data, reuse_pending_job=True)

    def preserve_contacts(self, db, ctx, row):
        values = row['values']
        prompt = db.execute(
            "SELECT data FROM inquiry_prompts WHERE actor_id=? AND chat_id=? AND quote_id=? "
            "AND kind IN ('contact_details','contact_confirm') AND result_id IS NULL AND expires_at>? "
            "ORDER BY rowid DESC LIMIT 1",
            (row['chat_id'], row['chat_id'], values.get('quote_id'), ctx[2]),
        ).fetchone()
        if prompt:
            snapshot = json.loads(prompt['data'])['snapshot']
            if snapshot.get('simple_visit'):
                values.update({key: snapshot[key] for key in ('client_name', 'client_phone', 'note') if key in snapshot})

    def widget_guard(self, db, ctx, chat):
        row = self.current(db, chat)
        if not row:
            return False
        row = self.load(row)
        self.save(db, row)
        self.menu(db, ctx, row, 'Запись ещё не завершена. Продолжить её или открыть калькулятор?',
                  [('Продолжить запись', 'resume'), ('Открыть калькулятор', 'widget')])
        return True

    def callback(self, db, ctx, chat, parts):
        row = self.current(db, chat)
        if not row or len(parts) != 3 or parts[:2] != [row['token'], str(row['version'])]:
            return 'Кнопка устарела. Откройте /simple.'
        action = parts[2]
        if row['step'] == 'note' and action == 'skip':
            action = 'resume'
        row = self.load(row)
        if action == 'rules':
            self.rules(db, ctx, row)
            return ''
        if action == 'return_rules':
            if row['step'] == 'contact':
                prompt = db.execute(
                    "SELECT j.payload FROM inquiry_prompts p JOIN delivery_jobs j ON j.id=p.job_id "
                    "JOIN quotes q ON q.id=p.quote_id WHERE p.actor_id=? AND p.chat_id=? "
                    "AND p.quote_id=? AND p.kind IN ('contact_details','contact_confirm') "
                    "AND p.result_id IS NULL AND p.expires_at>? AND q.expires_at>? ORDER BY p.rowid DESC LIMIT 1",
                    (chat, chat, row['values'].get('quote_id'), ctx[2], ctx[2]),
                ).fetchone()
                if prompt:
                    payload = json.loads(prompt['payload'])
                    self.i.message(db, ctx, chat, payload['text'], markup=payload.get('reply_markup'))
                    return ''
            self.render(db, ctx, row)
            return ''
        if action == 'new':
            self.new(db, ctx, chat)
            return ''
        if action in ('cancel', 'widget'):
            if action == 'widget':
                self.preserve_contacts(db, ctx, row)
            self.i.abort_contact_input(db, chat, ctx[2])
            row['status'] = 'cancelled' if action == 'cancel' else 'paused'
            self.save(db, row)
            self.i.message(db, ctx, chat, 'Запись отменена.' if action == 'cancel' else 'Открываем калькулятор.')
            return action
        if action in ('resume', 'edit', 'back'):
            self.preserve_contacts(db, ctx, row)
            self.i.abort_contact_input(db, chat, ctx[2])
        if action == 'edit':
            row['step'] = 'edit'
        elif action.startswith('edit') and action[4:] in self.steps(row['values']):
            row['values']['editing'] = True
            row['step'] = action[4:]
        elif action == 'review':
            row['step'] = 'contact'
        elif action == 'back':
            values = row['values']
            if values.pop('contact_editing', False):
                row['step'] = 'contact'
            elif values.pop('editing', False):
                row['step'] = 'edit'
            elif values.get('repairing') and row['step'] == 'time':
                row['step'] = 'bath_day'
            elif row['step'] == 'category':
                return 'Вы уже на первом шаге.'
            else:
                steps = self.steps(values)
                row['step'] = steps[max(0, steps.index(row['step']) - 1)] if row['step'] in steps else 'contact'
        elif action.startswith('mode') and row['step'] == 'category' and action[-1:] in ('0', '1', '2'):
            row['values']['mode'] = int(action[-1])
            if row['values'].pop('editing', False):
                row['values']['complete_missing'] = True
                row['step'] = next((s for s in self.steps(row['values'])[1:-1] if s not in row['values']), 'contact')
            else:
                row['step'] = self.steps(row['values'])[1]
        elif action != 'resume':
            return 'Действие недоступно.'
        self.save(db, row)
        self.render(db, ctx, row)
        return ''

    def reply(self, db, ctx, message):
        chat = message.get('chat', {})
        if chat.get('type') != 'private' or message.get('from', {}).get('id') != chat.get('id'):
            return False
        row = self.current(db, chat['id'])
        if not row or row['step'] == 'contact':
            return False
        if row['step'] == 'note':
            self.render(db, ctx, self.load(row))
            return True
        row = self.load(row)
        if not message.get('text', '').strip():
            self.i.message(db, ctx, chat['id'], 'Ответьте текстом или используйте кнопки ниже.')
            return True
        self.answer(db, ctx, row, message.get('text', '').strip())
        return True

    def answer(self, db, ctx, row, text):
        from garmonia_demo.application.inquiries import parse_day
        step, v = row['step'], row['values']
        now = datetime.fromtimestamp(ctx[2], self.i.quotes.timezone)
        try:
            if step in ('bath_day', 'cottage_day'):
                if not re.fullmatch(r'[0-9]{2}\.[0-9]{2}\.[0-9]{4}', text):
                    raise ValueError('Введите дату в формате ДД.ММ.ГГГГ, например 21.11.2026.')
                value = parse_day(text.lower(), now.date(), self.i.quotes.catalog['proposed_design_defaults']['date_horizon_days']).isoformat()
            elif step == 'time':
                text = parse_local_time(text)
                if datetime.fromisoformat(v['bath_day'] + 'T' + text).replace(tzinfo=now.tzinfo) <= now:
                    raise ValueError('Желаемое время уже прошло. Вернитесь назад и выберите другую дату.')
                value = text
            elif step in ('hours', 'guests', 'nights', 'party'):
                low, high = {'hours': (3, 999999), 'guests': (1, 999999), 'nights': (1, 30), 'party': (1, 999999)}[step]
                if step == 'nights':
                    low = cottage_min_nights(date.fromisoformat(v['cottage_day']))
                if not re.fullmatch(r'[0-9]{1,6}', text) or not low <= int(text) <= high:
                    if step == 'nights':
                        raise ValueError(f'Введите целое число от {low} до 30.' + (' Летом минимум две ночи.' if low == 2 else ''))
                    raise ValueError(f'Введите целое число от {low}, не более 6 цифр.')
                value = int(text)
            else:
                raise ValueError('Выберите действие кнопкой ниже.')
        except ValueError as error:
            self.i.message(db, ctx, row['chat_id'], str(error))
            return ''
        v[step] = value
        if v.pop('repairing', False) or v.pop('editing', False):
            row['step'] = 'contact'
        elif v.get('complete_missing'):
            row['step'] = next((s for s in self.steps(v)[1:-1] if s not in v), 'contact')
            if row['step'] == 'contact':
                v.pop('complete_missing')
        else:
            steps = self.steps(v)
            row['step'] = steps[steps.index(step) + 1]
        self.save(db, row)
        self.render(db, ctx, row)
        return ''
