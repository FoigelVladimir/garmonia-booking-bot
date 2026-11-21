"""Protected browser UI and read models for the existing booking service."""
import hmac
import json
import re
import secrets
from datetime import UTC, date as LocalDate, datetime, timedelta
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from .domain import Allocation, Conflict, Draft, Gone, cottage_allocation, cottage_times, joint_times, visit_type
from .store import BOOKING_ORDERS, CUSTOMER_ORDERS
from .web import ADMIN_SESSION, TOKEN, admin_cookie_secure, body_bytes, posted_form, signature

HERE = Path(__file__).parent
COOKIE = "booking_admin_csrf"
SCOPES = ("all", "pending", "active", "closed", "past")
LIST_FIELDS = ("id", "public_number", "status", "payment_status", "service", "visit_day",
               "start_at", "end_at", "total_amount", "name")
PAYMENT_STATUSES = ("unpaid", "deposit", "paid")
CARD_FIELDS = (*LIST_FIELDS, "phone", "guest_count", "admin_note", "prepay_amount",
               "consent_accepted_at", "policy_version", "rules_accepted_at")
PHONE = re.compile(r"\+7\d{10}", re.ASCII)
CUSTOMER_STATUSES = ("regular", "vip", "blacklisted")


def failure(message, status, field=None, **extra):
    return JSONResponse({"message": message, "field": field, **extra}, status_code=status)


class InvalidInput(ValueError):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


def bath_allocation(zone, data):
    try:
        start = datetime.fromisoformat(data.get("start", ""))
    except ValueError:
        raise InvalidInput("start", "Укажите дату и время начала.") from None
    if start.tzinfo or start.minute not in (0, 30) or start.second or start.microsecond:
        raise InvalidInput("start", "Укажите время начала с шагом 30 минут.")
    start = start.replace(tzinfo=zone)
    if start.utcoffset() != start.replace(fold=1).utcoffset() or start <= datetime.now(UTC):
        raise InvalidInput("start", "Выберите будущее время вне перехода часового пояса.")
    hours = data.get("hours", "")
    if not re.fullmatch(r"[0-9]{1,2}(?:\.[05])?", hours) or not 0.5 <= float(hours) <= 24:
        raise InvalidInput("hours", "Укажите длительность от 0,5 до 24 часов с шагом 30 минут.")
    end = (start.astimezone(UTC) + timedelta(hours=float(hours))).astimezone(zone)
    return Allocation("bath", start, end)


def cleaning_fields(tenant, previous, data):
    if not isinstance(data, dict) or data.get("resource_code", "bathhouse") != "bathhouse":
        raise InvalidInput("resource_code", "Ручная уборка доступна для бани.")
    zone = ZoneInfo(tenant["timezone"])
    if previous:
        start = previous["start_at"].astimezone(zone)
        minutes = int((previous["end_at"] - previous["start_at"]).total_seconds() // 60)
        note = previous["note"]
    else:
        start, minutes, note = None, None, None
    if start is None or {"date", "start_time", "duration_minutes"} & data.keys():
        day = data.get("date", start.date().isoformat() if start else "")
        clock = data.get("start_time", start.strftime("%H:%M") if start else "")
        minutes = data.get("duration_minutes", minutes)
        if type(minutes) is not int or minutes not in range(30, 1441, 30):
            raise InvalidInput("duration_minutes", "Укажите длительность с шагом 30 минут, до 24 часов.")
        if not isinstance(day, str) or not isinstance(clock, str) or not re.fullmatch(r"\d{2}:\d{2}", clock):
            raise InvalidInput("start_time", "Укажите дату и время начала.")
        allocation = bath_allocation(zone, {"start": day + "T" + clock, "hours": str(minutes / 60)})
        start, end = allocation.start, allocation.end
    else:
        end = previous["end_at"]
    note = data.get("note", note)
    if note is not None and (not isinstance(note, str) or len(note) > 200 or "\0" in note):
        raise InvalidInput("note", "Введите заметку длиной до 200 символов.")
    return start, end, note.strip() or None if note is not None else None


def visit_draft(tenant, data):
    kind = data.get("visit_type", "bathhouse")
    if kind not in ("bathhouse", "cottage", "joint"):
        raise InvalidInput("visit_type", "Выберите тип визита.")
    zone = ZoneInfo(tenant["timezone"])
    allocations = []
    if kind != "cottage":
        allocations.append(bath_allocation(zone, data))
    if kind != "bathhouse":
        try:
            arrival = LocalDate.fromisoformat(data.get("check_in_date", ""))
            if not 2 <= arrival.year <= 9998:
                raise ValueError
        except ValueError:
            raise InvalidInput("check_in_date", "Укажите дату заезда.") from None
        nights = data.get("nights", "")
        if not re.fullmatch(r"[0-9]{1,7}", nights) or int(nights) < 1:
            raise InvalidInput("nights", "Укажите положительное число ночей.")
        try:
            cottage = cottage_allocation(tenant, arrival, int(nights))
        except OverflowError:
            raise InvalidInput("nights", "Дата выезда выходит за пределы календаря.") from None
        if cottage.start <= datetime.now(UTC):
            raise InvalidInput("check_in_date", "Выберите будущую дату заезда.")
        allocations.append(cottage)
    start = min(item.start for item in allocations)
    end = max(item.end for item in allocations)
    service, label = {"bathhouse": ("bath", "Баня"), "cottage": ("cottage", "Коттедж"),
                      "joint": ("both", "Баня и коттедж")}[kind]
    times = f"{start:%d.%m.%Y %H:%M} – {end:%d.%m.%Y %H:%M}"
    summary = "\n".join((f"{label} · {times}", *joint_times(allocations))) if kind == "joint" else f"{label} · {times}"
    return Draft(service, start.date(), summary, None, None, tuple(allocations), start, end)


def russian_phone(value):
    if not re.fullmatch(r"\+?[0-9 ()\-]+", value):
        return None
    digits = re.sub(r"[^0-9]", "", value)
    if not value.startswith("+"):
        if len(digits) == 10:
            digits = "7" + digits
        elif len(digits) == 11 and digits.startswith("8"):
            digits = "7" + digits[1:]
    phone = "+" + digits
    return phone if PHONE.fullmatch(phone) else None


def customer_name(value):
    if not isinstance(value, str) or not 2 <= len(value.strip()) <= 60 or any(ord(c) < 32 for c in value):
        raise InvalidInput("name", "Введите имя от 2 до 60 символов.")
    return value.strip()


def customer_fields(data):
    if not isinstance(data, dict) or not data or set(data) - {"name", "status", "admin_note"}:
        raise ValueError("Проверьте данные клиента.")
    if "name" in data:
        data["name"] = customer_name(data["name"])
    if "status" in data and data["status"] not in CUSTOMER_STATUSES:
        raise InvalidInput("status", "Выберите статус клиента.")
    note = data.get("admin_note")
    if note is not None and (not isinstance(note, str) or len(note) > 500 or "\x00" in note):
        raise InvalidInput("admin_note", "Пометка должна быть текстом до 500 символов.")
    if "admin_note" in data:
        data["admin_note"] = (note.strip() or None) if note else None
    return data


def customer_meta(row):
    if row["customer_id"] is None:
        return None
    return {"id": row["customer_id"], "status": row["customer_status"],
            "visits_count": row["customer_visits_count"], "admin_note_preview": row["customer_note_preview"]}


def customer_card(row):
    zone = ZoneInfo(row.pop("timezone"))
    row["last_visit_at"] = row["last_visit_at"].astimezone(zone) if row["last_visit_at"] else None
    row["history"] = [{**localized(item, ("id", "public_number", "visit_day", "start_at", "end_at", "status",
                                          "payment_status"), zone),
                       "visit_type": visit_type(item["service"]), "total_price": item["total_amount"]}
                      for item in row["history"]]
    return row


def manual_fields(data):
    name, phone = (data.get(key, "").strip() for key in ("name", "phone"))
    guests, note = (data.get(key, "").strip() for key in ("guest_count", "admin_note"))
    if name or phone:
        name = customer_name(name)
        phone = russian_phone(phone)
        if phone is None:
            raise InvalidInput("phone", "Введите телефон в формате +7 999 123-45-67.")
    if guests and not re.fullmatch(r"[1-9][0-9]?", guests):
        raise InvalidInput("guest_count", "Укажите число гостей от 1 до 99.")
    if len(note) > 500:
        raise InvalidInput("admin_note", "Сократите заметку до 500 символов.")
    return name or None, phone or None, int(guests) if guests else None, note or None


def localized(row, fields, zone):
    return {key: value.astimezone(zone) if isinstance(value, datetime) else value
            for key in fields if (value := row[key]) is not None}


def guest_count(row):
    match = re.search(r"^Гостей в бане: ([0-9]+)$", row["summary"], re.MULTILINE)
    return row["guest_count"] or (int(match[1]) if match else None)


def cottage_guests(row):
    match = re.search(r"^Коттедж: заезд .*?, гостей: ([0-9]+)$", row["summary"], re.MULTILINE)
    return row["guest_count"] or (int(match[1]) if match else None)


def resource_times(row, zone):
    return {("bathhouse" if item["resource"] == "bath" else item["resource"]):
            {key: datetime.fromisoformat(item[key]).astimezone(zone) for key in ("start", "end", "buffer_end")}
            for item in row["resources"]}


def cottage_calendar(store, month):
    tenant, today, first, last, rows = store.admin_cottage(month)
    zone = ZoneInfo(tenant["timezone"])
    arrival, departure = cottage_times(tenant)
    items = []
    for row in rows:
        dates = resource_times(row, zone)["cottage"]
        check_in, check_out = dates["start"].date(), dates["end"].date()
        items.append({"booking_id": row["id"], "public_number": row["public_number"], "status": row["status"],
                      "payment_status": row["payment_status"],
                      "visit_type": visit_type(row["service"]), "check_in_date": check_in, "check_out_date": check_out,
                      "nights": (check_out - check_in).days, "guest_name": row["name"],
                      "guests_count": cottage_guests(row), "total_price": row["total_amount"],
                      "hold_expires_at": row["hold_expires_at"].astimezone(zone)
                      if row["status"] == "held" and row["hold_expires_at"] else None})
    return {"month": first.strftime("%Y-%m"), "first": first, "end": last, "today": today,
            "check_in": arrival.isoformat(timespec="minutes"), "check_out": departure.isoformat(timespec="minutes"),
            "items": items}


def day_payload(store, day):
    tenant, now, day, start, end, rows = store.admin_day(day)
    zone = start.tzinfo
    intervals = []
    for row in rows:
        if row["allocation_kind"] == "cleaning":
            item = localized(row, ("id", "start_at", "end_at", "buffer_end_at", "note"), zone)
            item.update(type="manual_cleaning", start_time=item["start_at"], end_time=item["end_at"])
            intervals.append(item)
            continue
        allocation = next(item for item in row["resources"] if item["resource"] == "bath")
        # Replacement allocations can contain a buffer-only fragment.
        real_end = datetime.fromisoformat(allocation["end"])
        item = localized(row, ("id", "public_number", "status", "payment_status", "start_at", "buffer_end_at",
                               "hold_expires_at"), zone)
        item["end_at"] = max(row["start_at"], min(row["end_at"], real_end)).astimezone(zone)
        if row["status"] == "held":
            item.pop("id")
        else:
            item.update(name=row["name"], guest_count=guest_count(row), total_amount=row["total_amount"])
        intervals.append(item)
    config = tenant["config_json"].get("resources", {}).get("bath", {})
    first, last = config.get("first_slot", 20), config.get("last_slot", 45)
    cursor = start.astimezone(UTC)
    closing = min(end, start + timedelta(minutes=(last + 1) * 30))
    occupied_until = max((row["buffer_end_at"] for row in rows), default=closing)
    stop = min(end, max(closing, occupied_until)).astimezone(UTC)
    if rows:
        earliest = rows[0]["start_at"].astimezone(zone)
        if earliest.date() < day:
            first = 0
        else:
            first = min(first, earliest.hour * 2 + earliest.minute // 30)
    slots = []
    while cursor < stop:
        local = cursor.astimezone(zone)
        index = local.hour * 2 + local.minute // 30
        next_slot = cursor + timedelta(minutes=30)
        if index >= first:
            slots.append({"start": local, "end": next_slot.astimezone(zone),
                          "available": index <= last and cursor > now.astimezone(UTC)
                          and local.utcoffset() == local.replace(fold=1 - local.fold).utcoffset()})
        cursor = next_slot
    check_in, check_out = cottage_times(tenant)
    return {"day": day, "today": now.date(), "now": now, "closing_at": closing,
            "check_in": check_in.isoformat(timespec="minutes"), "check_out": check_out.isoformat(timespec="minutes"),
            "timezone": zone.key, "slots": slots, "intervals": intervals}


def register_admin(app, settings, store):
    app.mount("/admin/assets", StaticFiles(directory=HERE / "admin_assets"), name="admin_assets")

    def cookie_for(request):
        value = request.cookies.get(COOKIE, "")
        return value if TOKEN.fullmatch(value) else secrets.token_urlsafe(24)

    def csrf(cookie):
        return signature(settings.csrf_secret, "admin", cookie, ())

    def finish(request, response, cookie):
        response.set_cookie(COOKIE, cookie, max_age=1200, secure=admin_cookie_secure(request), httponly=True, samesite="lax", path="/admin")
        return response

    def verify_csrf(request, proof):
        cookie = request.cookies.get(COOKIE, "")
        if (not isinstance(proof, str) or not TOKEN.fullmatch(cookie)
                or not hmac.compare_digest(csrf(cookie).encode(), proof.encode())):
            raise PermissionError

    async def verified_form(request):
        data = await posted_form(request, max_fields=10)
        verify_csrf(request, data.get("csrf"))
        return data

    def shell():
        return FileResponse(HERE / "templates" / "admin.html", media_type="text/html")

    @app.get("/admin")
    def overview():
        return shell()

    @app.get("/admin/bookings/{booking_id}")
    def booking_page(booking_id: UUID):
        return shell()

    @app.get("/admin/api/day")
    def day(date: LocalDate | None = None):
        if date and not 2 <= date.year <= 9998:
            return failure("Выберите корректную дату.", 422)
        return day_payload(store, date)

    @app.get("/admin/api/schedule/summary")
    def schedule_summary(start: LocalDate | None = Query(None, alias="from"),
                         days: int = Query(7, ge=1, le=31)):
        if start and not 2 <= start.year <= 9998:
            return failure("Выберите корректную дату.", 422)
        return {"days": store.admin_week(start, days)}

    @app.get("/admin/api/cottage/calendar")
    def calendar(month: str | None = None):
        first = None
        if month is not None:
            try:
                if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
                    raise ValueError
                first = LocalDate.fromisoformat(month + "-01")
                if not 2 <= first.year <= 9998:
                    raise ValueError
            except ValueError:
                return failure("Выберите корректный месяц.", 422)
        return cottage_calendar(store, first)

    @app.get("/admin/api/bookings")
    def bookings(scope: str = "all", offset: int = Query(0, ge=0, le=50000000),
                 limit: int = Query(50, ge=1, le=100), visit_type: str | None = None,
                 resource: str | None = None, date_from: LocalDate | None = None, date_to: LocalDate | None = None,
                 sort: str = "visit_asc", status: str = "all", q: str = Query("", max_length=160)):
        resource = resource or visit_type or "all"
        if (scope not in SCOPES or resource not in ("all", "bathhouse", "cottage", "joint")
                or sort not in BOOKING_ORDERS or status not in (
                    "all", "pending", "confirmed", "manual", "closed", "cancelled", "rejected", "expired", "completed"
                ) or "\x00" in q or date_from and date_to and date_from > date_to):
            return failure("Проверьте фильтр списка.", 422)
        timezone, count, rows, summary = store.admin_bookings(
            scope, offset, resource=resource, date_from=date_from, date_to=date_to, sort=sort,
            status=status, query=q.strip(), limit=limit,
        )
        zone = ZoneInfo(timezone)
        fields = (*LIST_FIELDS, "phone") if scope == "pending" else LIST_FIELDS
        return {"timezone": timezone, "today": datetime.now(zone).date(), "pending_count": count, "summary": summary,
                "has_more": len(rows) > limit,
                "items": [{**localized(row, fields, zone), "customer_meta": customer_meta(row)} for row in rows[:limit]]}

    @app.get("/admin/api/bookings/{booking_id}")
    def booking(booking_id: UUID):
        row = store.contacts(booking_id)
        if not row or row["public_number"] is None and (
                row["status"] != "held" or not row["hold_expires_at"] or row["hold_expires_at"] <= datetime.now(UTC)):
            return failure("Заявка не найдена.", 404)
        zone = ZoneInfo(store.get_tenant()["timezone"])
        details = localized(row, CARD_FIELDS, zone)
        details["customer_meta"] = customer_meta(row)
        allocation = next((item for item in row["resources"] if item["resource"] == "bath"), None)
        if allocation:
            end, buffer_end = (datetime.fromisoformat(allocation[key]) for key in ("end", "buffer_end"))
            details["buffer_minutes"] = int((buffer_end.astimezone(UTC) - end.astimezone(UTC)).total_seconds() / 60)
        options = [line for line in row["summary"].splitlines()[1:] if not line.startswith(
            ("Баня · ", "Коттедж · ", "Коттедж: заезд ", "Гостей в бане:", "Предварительная сумма:",
             "Предоплата согласуется"))]
        details.update(timezone=zone.key, visit_type=visit_type(row["service"]), bath_reserved=bool(allocation),
                       intervals=resource_times(row, zone), options=options, guest_count=guest_count(row),
                       cottage_guests=cottage_guests(row), hold_expires_at=row["hold_expires_at"].astimezone(zone)
                       if row["status"] == "held" else None)
        details["events"] = [
            {**event, "created_at": event["created_at"].astimezone(zone)}
            for event in store.booking_events(booking_id)
        ]
        return details

    @app.patch("/admin/api/bookings/{booking_id}/pricing")
    async def pricing(request: Request, booking_id: UUID):
        try:
            verify_csrf(request, request.headers.get("X-CSRF-Token"))
            fields = json.loads(await body_bytes(request))
        except PermissionError:
            return failure("Обновите страницу и повторите действие.", 403)
        except ValueError:
            return failure("Проверьте сумму заявки.", 422, "total_price")
        amount = fields.get("total_price") if isinstance(fields, dict) else None
        if type(amount) is not int or not 0 <= amount <= 100_000_000:
            return failure("Укажите сумму от 0 до 1 000 000 ₽.", 422, "total_price")
        if "admin_note" in fields:
            note = fields["admin_note"]
            if not isinstance(note, str) or len(note) > 500 or "\x00" in note:
                return failure("Заметка должна содержать до 500 символов.", 422, "admin_note")
            fields["admin_note"] = note.strip() or None
        row = await run_in_threadpool(store.update_pricing, booking_id, amount, fields)
        return row if row else failure("Заявка не найдена.", 404)

    @app.patch("/admin/api/bookings/{booking_id}/payment")
    async def patch_payment(request: Request, booking_id: UUID):
        try:
            verify_csrf(request, request.headers.get("X-CSRF-Token"))
            fields = json.loads(await body_bytes(request))
        except PermissionError:
            return failure("Обновите страницу и повторите действие.", 403)
        except ValueError:
            return failure("Укажите статус оплаты.", 422, "payment_status")
        if not isinstance(fields, dict) or fields.get("payment_status") not in PAYMENT_STATUSES:
            return failure("Укажите статус оплаты.", 422, "payment_status")
        row = await run_in_threadpool(store.set_payment, booking_id, fields["payment_status"])
        return row if row else failure("Заявка не найдена.", 404)

    @app.get("/admin/api/customers")
    def customers(q: str = Query("", max_length=160), status: str = "all",
                  limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0, le=50000000),
                  sort: str = "last_visit_desc"):
        if status not in ("all", *CUSTOMER_STATUSES) or "\x00" in q or sort not in CUSTOMER_ORDERS:
            return failure("Проверьте параметры поиска.", 422)
        q = q.strip()
        rows = store.admin_customers(q, status, limit, offset, sort)
        return {"items": rows[:limit], "has_more": len(rows) > limit}

    @app.get("/admin/api/customers/lookup")
    def lookup_customer(phone: str = Query(max_length=40)):
        phone = phone.strip()
        number = russian_phone(phone)
        if number is None and re.fullmatch(r"\+[0-9 ()\-]+", phone):
            international = "+" + re.sub(r"[^0-9]", "", phone)
            if re.fullmatch(r"\+[1-9][0-9]{7,14}", international):
                number = international
        if number is None:
            return None
        return store.admin_customer_by_phone(number)

    @app.get("/admin/api/customers/{customer_id}")
    def get_customer(customer_id: UUID):
        row = store.admin_customer(customer_id)
        return customer_card(row) if row else failure("Клиент не найден.", 404)

    @app.patch("/admin/api/customers/{customer_id}")
    async def patch_customer(request: Request, customer_id: UUID):
        try:
            if request.headers.get("content-type", "").split(";")[0] == "application/json":
                verify_csrf(request, request.headers.get("X-CSRF-Token"))
                fields = json.loads(await body_bytes(request))
            else:
                fields = await verified_form(request)
                fields.pop("csrf", None)
            fields = customer_fields(fields)
        except PermissionError:
            return failure("Обновите страницу и повторите действие.", 403)
        except InvalidInput as error:
            return failure(str(error), 422, error.field)
        except ValueError:
            return failure("Проверьте данные клиента.", 422)
        if not await run_in_threadpool(store.update_customer, customer_id, fields):
            return failure("Клиент не найден.", 404)
        return await run_in_threadpool(get_customer, customer_id)

    @app.get("/admin/api/session")
    def session(request: Request):
        cookie = cookie_for(request)
        return finish(request, JSONResponse({"csrf": csrf(cookie)}), cookie)

    @app.post("/admin/logout")
    async def logout(request: Request):
        try:
            verify_csrf(request, request.headers.get("X-CSRF-Token"))
        except PermissionError:
            return failure("Обновите страницу и повторите действие.", 403)
        token = request.cookies.get(ADMIN_SESSION, "")
        if TOKEN.fullmatch(token):
            await run_in_threadpool(store.revoke_admin_session, token)
        response = JSONResponse({"path": "/admin/login"})
        for name in (ADMIN_SESSION, COOKIE):
            response.delete_cookie(name, path="/admin", secure=admin_cookie_secure(request), httponly=True, samesite="lax")
        return response

    async def cleaning_write(request, cleaning_id=None):
        try:
            verify_csrf(request, request.headers.get("X-CSRF-Token"))
            if request.method == "DELETE":
                await run_in_threadpool(store.delete_cleaning, cleaning_id)
                return JSONResponse({"id": str(cleaning_id)})
            data = json.loads(await body_bytes(request))
            row = await run_in_threadpool(
                store.save_cleaning, lambda tenant, old: cleaning_fields(tenant, old, data), cleaning_id,
            )
            return JSONResponse({"id": str(row["id"])}, status_code=201 if cleaning_id is None else 200)
        except PermissionError:
            return failure("Обновите страницу и повторите действие.", 403)
        except Gone:
            return failure("Уборка не найдена.", 404)
        except Conflict:
            return failure("В это время уже есть бронь, резерв или уборка. Выберите другой интервал.", 409)
        except InvalidInput as error:
            return failure(str(error), 422, error.field)
        except (ValueError, OverflowError):
            return failure("Проверьте данные уборки.", 422)

    @app.post("/admin/api/cleanings")
    async def create_cleaning(request: Request):
        return await cleaning_write(request)

    @app.api_route("/admin/api/cleanings/{cleaning_id}", methods=["PATCH", "DELETE"])
    async def change_cleaning(request: Request, cleaning_id: UUID):
        return await cleaning_write(request, cleaning_id)

    async def write(request, action):
        try:
            data = await verified_form(request)
            row = await run_in_threadpool(action, data)
        except PermissionError:
            return failure("Обновите страницу и повторите действие.", 403)
        except InvalidInput as error:
            return failure(str(error), 422, error.field)
        except Conflict as error:
            return failure(str(error), 409, resources=error.resources)
        except Gone:
            return failure("Заявка не найдена или действие недоступно.", 404)
        except (ValueError, OverflowError):
            return failure("Проверьте данные формы.", 422)
        if row is None:
            return failure("Заявка уже обработана или действие недоступно.", 409)
        path = f'/admin/bookings/{row["id"]}'
        if request.headers.get("accept") == "application/json":
            return JSONResponse({"path": path})
        return RedirectResponse(path, status_code=303)

    @app.post("/admin/manual")
    async def manual(request: Request):
        def create(data):
            draft = visit_draft(store.get_tenant(), data)
            name, phone, guests, note = manual_fields(data)
            return store.manual(draft, name, phone, guest_count=guests, admin_note=note)
        return await write(request, create)

    @app.post("/admin/bookings/{booking_id}/status")
    async def change_status(request: Request, booking_id: UUID):
        def change(data):
            status = data.get("status")
            if status not in ("confirmed", "rejected", "cancelled"):
                raise InvalidInput("status", "Выберите доступное действие.")
            return store.change_status(booking_id, status, admin=True)
        return await write(request, change)

    @app.post("/admin/bookings/{booking_id}")
    async def move(request: Request, booking_id: UUID):
        return await write(request, lambda data: store.move(booking_id, visit_draft(store.get_tenant(), data)))
