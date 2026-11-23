"""The complete editable visit, shared by persistence and widget transport."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta


VISIT_LIMITS = (
    (0, 0, 20, 2, 0, 0, 1, 0, 1, 1, 0, 0, 0, 3),
    (2, 0, 45, 8, 3, 2, 8, 0, 99, 30, 7, 2, 1, 8),
)


def cottage_min_nights(check_in):
    return 2 if 6 <= check_in.month <= 8 else 1


@dataclass(frozen=True)
class VisitDraft:
    mode: int
    bath_day: int
    slot: int
    guests: int
    tub: int
    treatment: int
    participants: int
    cottage_day: int
    party: int
    nights: int
    flags: int
    discount: int
    long_stay: int
    hours: int = 3

    @classmethod
    def sanitize(cls, values, today, horizon):
        if len(values) == 13:
            values = tuple(values) + (3,)
        if len(values) != 14 or any(type(x) is not int for x in values):
            raise ValueError("Неверные параметры визита.")
        minimum, maximum = VISIT_LIMITS
        fields = [max(low, min(high, value)) for value, low, high in zip(values, minimum, maximum)]
        for index in (1, 7):
            day = today + 1 if values[index] < today else values[index]
            fields[index] = min(today + horizon, day)
        fields[9] = max(fields[9], cottage_min_nights(date(1970, 1, 1) + timedelta(days=fields[7])))
        fields[6] = max(1, min(fields[3], fields[6])) if fields[5] else 0
        return cls(*fields)

    @staticmethod
    def day_number(day):
        return (day - date(1970, 1, 1)).days

    def vector(self):
        return list(self.__dict__.values())

    def booking_fields(self):
        return (self.bath_day if self.mode != 1 else 0, self.slot,
                self.guests, self.tub, self.treatment, self.participants,
                self.cottage_day if self.mode else 0,
                self.party if self.mode else 0, self.nights if self.mode else 0,
                self.flags if self.mode else 0, self.discount, self.long_stay, self.hours)

    @classmethod
    def initial(cls, now, zone, selection=(0, 5, 0, 0, 0)):
        tomorrow = datetime.fromtimestamp(now, zone).date() + timedelta(days=1)
        number = cls.day_number(tomorrow)
        summer = 6 <= tomorrow.month <= 8
        nights = 2 if summer or tomorrow.weekday() in (4, 5) else 1
        return cls(0, number, 24, selection[1], selection[2], selection[3], selection[4],
                   number, 2, nights, 0, 0, 0, 3)


def visit_window(snapshot, timezone, check_in, check_out):
    cottage = snapshot.get("cottage")
    mode = snapshot["mode"]
    slots = []
    if mode != 1:
        raw = snapshot.get("start")
        if raw and len(raw) > 10:
            start = datetime.fromisoformat(raw)
            start = start.astimezone(timezone) if start.tzinfo else start.replace(tzinfo=timezone)
            hours = snapshot.get("hours", 3)
            slots.append((start, start + timedelta(hours=hours)))
    if mode and (stay := cottage):
        day = date.fromisoformat(stay["day"])
        arrival = time.fromisoformat(stay.get("check_in", check_in.isoformat()))
        departure = time.fromisoformat(stay.get("check_out", check_out.isoformat()))
        slots.append((datetime.combine(day, arrival, timezone),
                      datetime.combine(day + timedelta(days=stay["nights"]), departure, timezone)))
    elif mode == 1 and snapshot.get("start"):
        # Older cottage requests carry an arrival but no agreed checkout.
        start = datetime.fromisoformat(snapshot["start"])
        return (start.astimezone(timezone) if start.tzinfo else start.replace(tzinfo=timezone)), None
    if not slots:
        return None, None
    return min(start for start, _ in slots), max(end for _, end in slots)
