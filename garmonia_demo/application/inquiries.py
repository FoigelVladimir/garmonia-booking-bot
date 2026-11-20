"""Calculate, review and save visits for the existing Telegram widget."""

from datetime import date, datetime, time, timedelta

from garmonia_demo.application.quotes import TREATMENTS, TUBS, rubles
from garmonia_demo.domain.pricing import calculate, cottage_rate, manual_estimate, visit_subtotals, visit_totals
from garmonia_demo.domain.visit import cottage_min_nights
from garmonia_demo.telegram.widget_adapter import queue


def estimate_date(quotes, day, slot, selection, now, *, hours):
    hour, half = divmod(slot, 2)
    start = datetime.combine(day, time(hour, half * 30), quotes.timezone)
    if start.utcoffset() != start.replace(fold=1).utcoffset():
        raise ValueError("В этот час меняется местное время. Выберите другое время.")
    if start.timestamp() <= now:
        raise ValueError("Это время уже прошло. Выберите другое.")
    selected = list(selection)
    morning, afternoon, end = (value * 30 for value in quotes.terms["boundaries"])
    minute = start.hour * 60 + start.minute
    if start.weekday() >= 5:
        selected[0] = 2
    else:
        if not morning <= minute < end:
            raise ValueError("Выберите желаемое время с 10:00 до 23:00 в будний день.")
        selected[0] = int(minute >= afternoon)
    price = calculate(quotes.terms, selected, hours=hours)
    return {"start": start.isoformat(), "selection": selected, "price": price,
            "catalog": list(quotes.version)}


def date_label(snapshot):
    start = datetime.fromisoformat(snapshot["start"])
    pattern = "%d.%m.%Y в %H:%M"
    return start.strftime(pattern)


class Inquiries:
    def __init__(self, quotes):
        self.quotes = quotes

    def request_contact(self, db, ctx, chat, snapshot, quote_id):
        raise ValueError("Бронирование временно недоступно.")

    @staticmethod
    def active_count(db, chat, now):
        return 0

    def customer_list(self, db, ctx, chat, return_to=None):
        self.message(db, ctx, chat, "У вас пока нет заявок.")

    def message(self, db, ctx, chat, text, quote_id=None, markup=None):
        payload = {"chat_id": chat, "text": text}
        if markup:
            payload["reply_markup"] = markup
        return queue(db, ctx[0], ctx[1], "sendMessage", payload, quote_id)

    @staticmethod
    def source(db, quote_id, revision):
        return db.execute(
            "SELECT r.* FROM quote_revisions r JOIN quotes q ON q.id=r.quote_id "
            "WHERE r.quote_id=? AND r.revision=? AND q.current_revision=r.revision",
            (quote_id, revision),
        ).fetchone()

    def widget_visit(self, db, ctx, chat, quote_id, revision, fields, review=None, *, draft, save_only=False):
        now = ctx[2]
        today = datetime.fromtimestamp(now, self.quotes.timezone).date()
        horizon = self.quotes.catalog["proposed_design_defaults"]["date_horizon_days"]
        (bath_day, slot, guests, tub, treatment, recipients, cottage_day, party, nights,
         flags, bath_discount, cottage_discount, hours) = fields
        if (bath_discount and not bath_day) or (bath_discount == 2 and not cottage_day):
            raise ValueError("Выбранная скидка требует соответствующих услуг.")
        if cottage_discount and (not cottage_day or nights < 3):
            raise ValueError("Скидка на коттедж доступна от трёх суток.")
        selection = [0, guests, tub, treatment, recipients]
        cottage = None

        def requested_day(number):
            day = date(1970, 1, 1) + timedelta(days=number)
            if not today <= day <= today + timedelta(days=horizon):
                raise ValueError(f"Выберите дату в пределах {horizon} дней.")
            return day

        if cottage_day:
            day = requested_day(cottage_day)
            if not 1 <= party <= 99 or not 1 <= nights <= 30:
                raise ValueError("Проверьте число гостей и ночей.")
            if nights < cottage_min_nights(day):
                raise ValueError("Летом коттедж сдаётся от двух ночей.")
            terms = self.quotes.catalog["cottage"]
            cottage = {"day": day.isoformat(), "guests": party, "nights": nights,
                       "flags": flags, "check_in": terms["check_in_from"],
                       "check_out": terms["check_out_by"], "dog_fee": terms["dog_fee"],
                       "dog_deposit": terms["dog_deposit"], "deposit": terms["deposit"],
                       "advance_percent": terms["advance_percent"],
                       "rent": cottage_rate(terms, day, nights, party)}
            if bath_discount == 2 and not day <= requested_day(bath_day) <= day + timedelta(days=nights):
                raise ValueError("Скидка на баню действует только в даты проживания в коттедже.")
        elif party or nights or flags:
            raise ValueError("Добавьте дату заезда в коттедж.")
        if bath_day:
            day = requested_day(bath_day)
            if not 0 <= slot <= 47:
                raise ValueError("Выберите желаемое время бани.")
            snapshot = estimate_date(self.quotes, day, slot, selection, now, hours=hours)
        elif cottage:
            check_in = datetime.fromisoformat(f"{cottage['day']}T{cottage['check_in']}")
            snapshot = {"start": check_in.replace(tzinfo=self.quotes.timezone).isoformat(), "note": "",
                        "selection": selection, "price": manual_estimate([None] * 4, ["cottage"]),
                        "catalog": list(self.quotes.version)}
        else:
            raise ValueError("Выберите баню или коттедж.")
        if cottage:
            snapshot["cottage"] = cottage
        snapshot["mode"] = draft[0]
        snapshot["hours"] = hours
        snapshot["discounts"] = {}
        base = snapshot["price"]["lines"][0] if bath_day else 0

        combo_applies = False
        if bath_day and cottage:
            cottage_start = requested_day(cottage_day)
            bath_date = requested_day(bath_day)
            if cottage_start <= bath_date <= cottage_start + timedelta(days=nights):
                combo_applies = True

        if bath_discount == 1:
            snapshot["discounts"]["bath"] = {
                "label": "День рождения",
                "percent": 15,
                "amount": None if base is None else base * 15 // 100,
                "status": "pending",
                "document": True,
            }
            if combo_applies and base:
                snapshot["discounts"]["combo"] = {
                    "label": "Коттедж + баня",
                    "percent": 15,
                    "amount": base * 15 // 100,
                    "status": "pending",
                }
        elif combo_applies or bath_discount == 2:
            snapshot["discounts"]["bath"] = {
                "label": "Коттедж + баня",
                "percent": 15,
                "amount": None if base is None else base * 15 // 100,
                "status": "pending",
                "document": False,
            }

        if bath_day and hours >= 5 and base:
            snapshot["discounts"]["multi_hour"] = {
                "label": "Скидка от 5 часов",
                "percent": 10,
                "amount": base * 10 // 100,
                "status": "pending",
            }

        if cottage and (cottage_discount or nights >= 3):
            rent = cottage.get("rent")
            snapshot["discounts"]["cottage"] = {
                "label": "Коттедж от 3 суток",
                "percent": 10,
                "amount": None if rent is None else rent * 10 // 100,
                "status": "pending",
            }
        if save_only:
            revision = self.quotes.save(db, quote_id, revision, snapshot["selection"], now,
                                        snapshot["price"], visit_start=snapshot["start"],
                                        visit_draft=draft, visit_snapshot=snapshot)
            return {"ok": 1, "saved": revision}
        summary = self.review_summary(snapshot)
        if review is None:
            return {"ok": 1, "review": summary}
        if review.get("review") != summary:
            raise ValueError("Расчёт обновился. Проверьте заявку ещё раз.")
        response = self.request_contact(db, ctx, chat, snapshot, quote_id)
        self.quotes.save(db, quote_id, revision, snapshot["selection"], now, snapshot["price"],
                         visit_start=snapshot["start"], visit_draft=draft, visit_snapshot=snapshot)
        return response

    @staticmethod
    def review_summary(snapshot):
        """A bounded replacement screen, not a second full editable invoice."""
        lines = []
        if "cottage" not in snapshot["price"]["reasons"]:
            start = datetime.fromisoformat(snapshot["start"])
            _, guests, tub, treatment, recipients = snapshot["selection"]
            hours = snapshot.get("hours", 3)
            lines.append(f"Баня {start:%d.%m %H:%M} · {hours} ч · {guests} чел.")
            if tub or treatment:
                lines.append(f"{TUBS[tub]} · {TREATMENTS[treatment]} × {recipients}" if treatment else f"Чан: {TUBS[tub]}")
        if cottage := snapshot.get("cottage"):
            day = date.fromisoformat(cottage["day"])
            lines.append(f"Коттедж {day:%d.%m} · {cottage['guests']} чел. · {cottage['nights']} ноч.")
            if cottage["flags"]:
                lines.append("Опции: " + ", ".join(label for flag, label in ((1, "собака"), (2, "ранний заезд"), (4, "поздний выезд")) if cottage["flags"] & flag))
        known, _ = visit_totals(snapshot)
        lines.append("Предварительно: " + rubles(known))
        if snapshot.get("discounts"):
            for discount in snapshot.get("discounts", {}).values():
                value = discount.get("amount")
                percent = f" {discount['percent']}%" if "percent" in discount else ""
                amount_text = f" (−{rubles(value)})" if value else ""
                lines.append(f"{discount['label']}{percent}{amount_text}")
        lines.append("Расчёт является предварительным. После отправки заявка будет дополнительно уточняться у менеджера.")
        return "\n".join(lines)

    @staticmethod
    def share_guest_cost(snapshot):
        bath, cottage, partial = visit_subtotals(snapshot, include_pending=True)
        if partial:
            return ""
        has_bath = "cottage" not in snapshot["price"]["reasons"]
        stay = snapshot.get("cottage")
        bath_guests = max(1, snapshot["selection"][1])
        stay_guests = max(1, stay["guests"]) if stay else bath_guests

        def share(amount, guests):
            return ((amount + 50 * guests) // (100 * guests)) * 100

        if has_bath and stay and bath_guests != stay_guests:
            bath_share = share(bath, bath_guests)
            stay_share = share(cottage, stay_guests)
            text = (f"≈ {rubles(bath_share)} баня (на {bath_guests}) + "
                    f"{rubles(stay_share)} дом (на {stay_guests})\n"
                    f"Кто идёт в баню и остаётся на ночь: ≈ {rubles(bath_share + stay_share)} с человека.")
        else:
            guests = bath_guests if has_bath else stay_guests
            text = f"≈ {rubles(share(bath + cottage, guests))} с гостя"
        if bath + cottage != visit_totals(snapshot)[0]:
            text = f"При применении запрошенных скидок: {rubles(bath + cottage)}\n{text}"
        return "\n" + text

    @staticmethod
    def visit_summary(snapshot, *, compact=False):
        cottage = snapshot.get("cottage")
        price = snapshot["price"]
        lines = []

        def icon(value):
            return "" if compact else value + " "
        if "cottage" not in price["reasons"]:
            _, guests, tub, treatment, recipients = snapshot["selection"]
            base, extra, tub_price, steam_price = price["lines"]
            hours = snapshot.get("hours", 3)
            lines.append(f"{icon('🧖‍♂️')}Баня · {date_label(snapshot)} · {guests} чел. · {hours} ч")
            if base is not None:
                lines.append(f"Аренда: {rubles(base)}")
            if extra:
                lines.append(f"Доплата за {guests - 5} гост.: {rubles(extra)}")
            if tub and tub_price is not None:
                lines.append(f"{icon('🔥')}Банный чан: «{TUBS[tub]}» · {hours} ч: {rubles(tub_price)}")
            if treatment:
                steam_cost = rubles(steam_price) if steam_price is not None else ""
                cost_suffix = f" · {steam_cost}" if steam_cost else ""
                lines.append(f"{icon('🌿')}Парение: «{TREATMENTS[treatment]}» · участников: {recipients}{cost_suffix}")
        if cottage:
            day = date.fromisoformat(cottage["day"])
            lines.append(f"{icon('🏡')}Коттедж · {day:%d.%m.%Y} · {cottage['guests']} чел. · {cottage['nights']} ноч.")
            rent = cottage.get("rent")
            if rent is not None:
                lines.append(f"Проживание: {rubles(rent)}")
            if cottage["flags"] & 1:
                lines.append(f"Собака: {rubles(cottage['dog_fee'])}")
            if cottage["flags"] & 2:
                lines.append("Ранний заезд: да")
            if cottage["flags"] & 4:
                lines.append("Поздний выезд: да")
        states = {"pending": "на проверке", "confirmed": "подтверждена", "declined": "отклонена"}
        for discount in snapshot.get("discounts", {}).values():
            value = discount.get("amount")
            percent = f" {discount['percent']}%" if "percent" in discount else ""
            amount_text = "" if value is None or discount.get("status") == "declined" else f" (−{rubles(value)})"
            status_text = f" · {states[discount['status']]}" if "status" in discount and discount["status"] != "pending" else ""
            lines.append(f"{icon('🎁')}{discount['label']}{percent}{amount_text}{status_text}")
            if discount.get("document") and not compact:
                lines.append("Предъявление документа согласует менеджер.")
        if discount := snapshot.get("discount_percent"):
            lines.append(f"{icon('🎁')}Скидка на баню {discount}% при проживании.")
        known, _ = visit_totals(snapshot)
        lines.append(f"{icon('💰')}Предварительный итог: {rubles(known)}")
        if not compact:
            if "cottage" not in price["reasons"]:
                lines.append("💳 Предоплата за баню: 3 000 ₽")
            if cottage:
                deposits = cottage.get("deposit", 2000000) + (cottage["dog_deposit"] if cottage["flags"] & 1 else 0)
                lines.append("💳 Предоплата за коттедж: 30%"
                             f"\n🛡 Возвратный залог: {rubles(deposits)}")
        lines.append("Расчёт является предварительным. После отправки заявка будет дополнительно уточняться у менеджера.")
        return "\n".join(lines)
