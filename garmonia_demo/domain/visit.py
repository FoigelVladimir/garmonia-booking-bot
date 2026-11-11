"""The complete editable visit, shared by persistence and widget transport."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta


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
    def parse(cls, values):
        if len(values) == 13:
            values = tuple(values) + (3,)
        if len(values) != 14 or any(type(x) is not int for x in values):
            raise ValueError("Неверные параметры визита.")
        result = cls(*values)
        if (not 0 <= result.mode <= 2 or not 0 <= result.slot <= 47
                or not 2 <= result.guests <= 8 or not 0 <= result.tub <= 3
                or not 0 <= result.treatment <= 2
                or not 0 <= result.participants <= result.guests
                or (result.treatment == 0) != (result.participants == 0)
                or not 1 <= result.party <= 99 or not 1 <= result.nights <= 30
                or not 0 <= result.flags <= 7 or not 0 <= result.discount <= 2
                or result.long_stay not in (0, 1)
                or not 3 <= result.hours <= 8):
            raise ValueError("Параметры визита вне допустимых границ.")
        return result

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
        number = (tomorrow - date(1970, 1, 1)).days
        summer = 6 <= tomorrow.month <= 8
        nights = 2 if summer or tomorrow.weekday() in (4, 5) else 1
        return cls(0, number, 24, selection[1], selection[2], selection[3], selection[4],
                   number, 2, nights, 0, 0, 0, 3)
