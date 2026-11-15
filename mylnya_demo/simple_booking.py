"""Persistent chat booking for guests who cannot open the calculator."""

import json
import re
import secrets
from datetime import date, datetime, timedelta

from garmonia_demo.application.inquiries import parse_day, parse_local_time
from garmonia_demo.storage.repository import encode

from mylnya_demo.booking import BATH_RULES
from mylnya_demo.pricing import HALLS, HORIZON, MODES, ZONE, Visit, price

STEPS = ("mode", "hall", "day", "hour", "duration", "guests", "review")
FIELDS = ("Формат", "Зал", "Дата", "Время", "Длительность", "Количество гостей")
SOURCE = "Telegram · Simple"


class SimpleBooking:
    def __init__(self, booking):
        self.booking = booking

    @staticmethod
    def current(db, chat):
        row = db.execute("SELECT * FROM simple_bookings WHERE chat_id=? AND status IN ('active','paused')",
                         (chat,)).fetchone()
        if row:
            return {**dict(row), "values": json.loads(row["data"])}

    def save(self, db, ctx, row):
        row["version"] += 1
        db.execute("UPDATE simple_bookings SET version=?,step=?,data=?,status=?,updated_at=? WHERE chat_id=?",
                   (row["version"], row["step"], encode(row["values"]), row["status"], ctx[2], row["chat_id"]))

    def say(self, db, ctx, row, text, choices=()):
        prefix = f"simple:{row['token']}:{row['version']}:"
        buttons = [[{"text": label, "callback_data": prefix + action}] for label, action in choices]
        self.booking.inquiries.message(db, ctx, row["chat_id"], text,
                                       markup={"inline_keyboard": buttons} if buttons else None)

    def start(self, db, ctx, chat):
        if row := self.current(db, chat):
            self.save(db, ctx, row)
            self.say(db, ctx, row, "Есть незавершённая запись. Продолжить?",
                     (("Продолжить", "resume"), ("Начать заново", "new"), ("Отменить", "cancel")))
        else:
            self.new(db, ctx, chat)

    def new(self, db, ctx, chat):
        db.execute("UPDATE inquiry_prompts SET expires_at=? WHERE chat_id=? AND result_id IS NULL AND expires_at>?",
                   (ctx[2], chat, ctx[2]))
        db.execute("INSERT OR REPLACE INTO simple_bookings(chat_id,token,version,step,data,status,updated_at) "
                   "VALUES(?,?,0,'mode','{}','active',?)", (chat, secrets.token_hex(6), ctx[2]))
        self.render(db, ctx, self.current(db, chat))

    def pause(self, db, ctx, chat):
        row = self.current(db, chat)
        if row and row["status"] == "active":
            row["status"] = "paused"
            self.save(db, ctx, row)

    @staticmethod
    def visit(values, now):
        day = date.fromisoformat(values["day"])
        offset = (day - now.date()).days
        if not 0 <= offset <= HORIZON:
            raise ValueError("Выберите дату в ближайшие 30 дней.")
        selection = Visit(mode=values["mode"], hall=values["hall"], offset=offset, hour=values["hour"],
                          duration=values["duration"], guests=values["guests"])
        if selection.start(now.date()) <= now:
            raise ValueError("Желаемое время уже прошло. Вернитесь к выбору даты.")
        return selection

    def submit(self, db, ctx, chat, values):
        now = datetime.fromtimestamp(ctx[2], ZONE)
        selection = self.visit(values, now)
        self.booking.widget_query(chat, selection.payload(), now.date(), db=db, ctx=ctx, source=SOURCE)

    def render(self, db, ctx, row):
        step, v = row["step"], row["values"]
        choices = []
        prompts = {
            "mode": "Что хотите забронировать?",
            "hall": "Какой зал вам удобнее? Зал при варианте «Любая свободная» уточнит администратор.",
            "day": "Введите желаемую дату, например 21.11.2026. Можно написать «сегодня» или «завтра».",
            "hour": "Во сколько начать? Укажите целый час по Омску, например 18:00. Для полуночи напишите 00:00.",
            "duration": f"На сколько часов? Введите целое число от 2 до {min(12, 26 - v.get('hour', 10))}.",
            "guests": "Сколько гостей будет? Введите число от 1 до 15. Дети младше 10 лет посещают бесплатно.",
        }
        if step == "contact":
            current = self.booking.current_prompt(db, row["chat_id"], ctx[2])
            if current and current["quote_id"] == v["quote_id"]:
                job = db.execute("SELECT payload FROM delivery_jobs WHERE id=?", (current["job_id"],)).fetchone()
                if job:
                    payload = json.loads(job["payload"])
                    self.booking.inquiries.message(db, ctx, row["chat_id"], payload["text"],
                                                   current["quote_id"], payload.get("reply_markup"))
                    return
            row["step"] = step = "review"
            self.save(db, ctx, row)
        if step == "review":
            now = datetime.fromtimestamp(ctx[2], ZONE)
            try:
                selection = self.visit(v, now)
            except ValueError as error:
                row["step"] = "day"
                self.save(db, ctx, row)
                self.say(db, ctx, row, str(error))
                self.render(db, ctx, row)
                return
            start = selection.start(now.date())
            end = start + timedelta(hours=selection.duration)
            total = f"{price(selection, now.date())['total']:,}".replace(",", " ")
            text = (f"Проверьте запись\n\n{MODES[v['mode']]} · {HALLS[v['hall']]}\n"
                    f"{start:%d.%m.%Y}, {start:%H:%M}–{end:%H:%M} по Омску · гостей: {v['guests']}\n"
                    f"Стоимость по текущему тарифу: {total} ₽. Время подтвердит администратор. "
                    "Дополнительные услуги можно указать в пожеланиях.")
            choices.extend((("Продолжить к контактам", "submit"), ("Изменить параметры", "edit")))
        elif step == "edit":
            text = "Что изменить?"
            choices.extend((label, "edit_" + field) for label, field in zip(FIELDS, STEPS[:-1], strict=True))
            choices.append(("Вернуться к проверке", "review"))
        else:
            text = prompts[step]
        if step in ("mode", "hall"):
            labels = MODES if step == "mode" else HALLS
            choices.extend((label, f"choose{index}") for index, label in enumerate(labels))
        if v.get("editing") or step in STEPS[1:]:
            choices.append(("Назад", "back"))
        choices.extend((("Правила бани", "rules"), ("Отменить", "cancel")))
        self.say(db, ctx, row, text, choices)

    def callback(self, db, ctx, chat, action):
        row = self.current(db, chat)
        parts = action.split(":")
        if not row or len(parts) != 4 or parts[1:3] != [row["token"], str(row["version"])]:
            return "Кнопка устарела. Откройте /simple."
        step, values, action = row["step"], row["values"], parts[3]
        if action == "new":
            self.new(db, ctx, chat)
            return ""
        if action == "cancel":
            row["status"] = "cancelled"
            self.save(db, ctx, row)
            db.execute("UPDATE inquiry_prompts SET expires_at=? WHERE chat_id=? AND quote_id=? AND result_id IS NULL",
                       (ctx[2], chat, values.get("quote_id")))
            self.say(db, ctx, row, "Черновик отменён. Чтобы начать новую запись, отправьте /simple.")
            return ""
        if action == "rules":
            self.say(db, ctx, row, BATH_RULES, (("Вернуться к записи", "resume"),))
            return ""
        if action == "resume":
            row["status"] = "active"
        elif action == "edit" and step == "review":
            row["step"] = "edit"
        elif action == "review" and step == "edit":
            row["step"] = "review"
        elif step == "edit" and action.startswith("edit_") and action[5:] in STEPS[:-1]:
            row["step"] = action[5:]
            values["editing"] = True
        elif action == "back" and values.pop("editing", False):
            row["step"] = "edit"
        elif action == "back" and step in STEPS[1:]:
            row["step"] = STEPS[STEPS.index(step) - 1]
        elif action == "submit" and step == "review":
            self.submit(db, ctx, chat, values)
            prompt = self.booking.current_prompt(db, chat, ctx[2])
            values["quote_id"] = prompt["quote_id"]
            row["step"] = "contact"
            self.save(db, ctx, row)
            return ""
        elif step in ("mode", "hall") and action in ("choose0", "choose1", "choose2"):
            choice = int(action[-1])
            if step == "mode" and choice >= len(MODES):
                return "Выберите формат записи."
            values[step] = choice
            self.advance(row)
        else:
            return "Действие недоступно."
        self.save(db, ctx, row)
        self.render(db, ctx, row)
        return ""

    def reply(self, db, ctx, chat, text):
        row = self.current(db, chat)
        if not row or row["status"] != "active" or row["step"] == "contact":
            return False
        v, step = row["values"], row["step"]
        now = datetime.fromtimestamp(ctx[2], ZONE)
        try:
            if step == "day":
                value = parse_day(text.casefold(), now.date(), HORIZON).isoformat()
            elif step == "hour":
                value = self.parse_hour(text)
                offset = (date.fromisoformat(v["day"]) - now.date()).days
                if Visit(offset=offset, hour=value, duration=2).start(now.date()) <= now:
                    raise ValueError("Это время уже прошло. Выберите другой час или вернитесь к дате.")
            elif step == "duration":
                value = self.number(text, 2, min(12, 26 - v["hour"]))
            elif step == "guests":
                value = self.number(text, 1, 15)
            else:
                raise ValueError("Выберите действие кнопкой под предыдущим сообщением.")
        except ValueError as error:
            self.say(db, ctx, row, str(error))
            return True
        v[step] = value
        self.advance(row)
        self.save(db, ctx, row)
        self.render(db, ctx, row)
        return True

    @staticmethod
    def advance(row):
        step, values = row["step"], row["values"]
        if values.pop("editing", False):
            row["step"] = "duration" if step == "hour" and values["hour"] + values["duration"] > 26 else "review"
            if row["step"] == "duration":
                values["editing"] = True
        else:
            row["step"] = STEPS[STEPS.index(step) + 1]

    @staticmethod
    def parse_hour(text):
        if text in ("24", "24:00"):
            return 24
        hour, minute = map(int, parse_local_time(text).split(":"))
        if minute or 0 < hour < 10:
            raise ValueError("Выберите целый час с 10:00 до 00:00 по Омску.")
        return hour or 24

    @staticmethod
    def number(text, low, high):
        if re.fullmatch(r"[0-9]{1,2}", text) and low <= int(text) <= high:
            return int(text)
        raise ValueError(f"Введите целое число от {low} до {high}.")

    def shortcut(self, db, ctx, chat, args):
        halls = {"никитична": 0, "мироновна": 1, "любая": 2}
        modes = {"баня": 0, "беседка": 1}
        if len(args) != 6 or args[4].casefold() not in halls or args[5].casefold() not in modes:
            raise ValueError("Для пошаговой записи отправьте /simple без параметров.")
        day, hour, duration, guests, hall, mode = args
        try:
            day = date.fromisoformat(day).isoformat()
        except ValueError:
            raise ValueError("Введите дату в формате ГГГГ-ММ-ДД или отправьте /simple без параметров.") from None
        values = {"day": day, "hour": self.parse_hour(hour), "duration": self.number(duration, 2, 12),
                  "guests": self.number(guests, 1, 15), "hall": halls[hall.casefold()], "mode": modes[mode.casefold()]}
        self.submit(db, ctx, chat, values)
        self.pause(db, ctx, chat)
