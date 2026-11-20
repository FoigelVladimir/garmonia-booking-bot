"""HTTPS contact form, tenant-scoped slots and protected contact view."""
import hashlib
import hmac
import logging
import re
import secrets
import unicodedata
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import date, datetime
from html import escape
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from .domain import UTC, compact
from .settings import Settings
from .store import Gone, Store, documents
from .telegram import new_bot, notify_confirmed

LOGGER = logging.getLogger(__name__)
TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")
GONE = "Время резерва истекло или заявка уже оформлена. Вернитесь в Telegram для выбора времени."
basic = HTTPBasic(auto_error=False)


class RateLimit:
    def __init__(self):
        self.requests = OrderedDict()
        self.lock = Lock()

    def allow(self, address):
        now = monotonic()
        with self.lock:
            for key in list(self.requests):
                if self.requests[key][0] <= now:
                    del self.requests[key]
            if address not in self.requests and len(self.requests) >= 4096:
                return False
            expiry, count = self.requests.get(address, (now + 60, 0))
            if count >= 30:
                return False
            self.requests[address] = expiry, count + 1
            return True


STYLE = """
body{margin:0;padding:20px;background:radial-gradient(at top left,#d2dfcb,#efe8dd);color:#1c3226;
font:16px Manrope,system-ui,sans-serif;font-variant-numeric:lining-nums tabular-nums;min-height:100vh}
main{max-width:480px;margin:5vh auto;background:#fffd;border:1px solid white;border-radius:24px;padding:22px}
h1{font:700 36px 'Cormorant Garamond',Georgia,serif;margin:0 0 10px}
fieldset{border:0;padding:0;margin:0}label{display:block;margin:12px 0}a{color:#1d3b2b}
input:not([type=checkbox]),button{display:block;box-sizing:border-box;width:100%;min-height:44px;margin-top:3px;
font:inherit;border:1px solid #b3c2b0;border-radius:12px;padding:8px 12px;background:#fff;color:inherit}
button{background:#1d3b2b;color:#fff;margin-top:16px}strong{white-space:nowrap}li{margin:4px 0}
"""


def page(title, content, status=200):
    return HTMLResponse(f"""<!doctype html><html lang="ru"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="stylesheet" href="/fonts/fonts.css">
    <title>{escape(title)}</title><style>{STYLE}</style><main><h1>{escape(title)}</h1>{content}</main></html>""", status)


def notice(message, status):
    return page("Подтверждение визита", f"<p>{escape(message)}</p>", status)


def link(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
        raise ValueError("Tenant document links must use HTTPS")
    return escape(url, quote=True)


def signature(secret, token, cookie, docs):
    return hmac.new(secret.encode(), compact([token, cookie, docs]).encode(), hashlib.sha256).hexdigest()


def form_page(settings, token, tenant, booking, cookie):
    zone = ZoneInfo(tenant["timezone"])
    start, end = booking["start_at"].astimezone(zone), booking["end_at"].astimezone(zone)
    options = "".join(f'<li>{escape(o["name"])} × {o["quantity"]}</li>' for o in booking["options_json"])
    minutes = max(0, int((booking["hold_expires_at"] - datetime.now(UTC)).total_seconds() + 59) // 60)
    csrf = signature(settings.csrf_secret, token, cookie, documents(tenant))
    total = format(booking["total_amount"], ",").replace(",", "\u00a0")
    return page("Подтвердите визит", f"""
      <p>{escape(booking["resource_name"])} / {escape(booking["format_name"])}<br>{start:%d.%m.%Y, %H:%M} — {end:%H:%M}</p>
      <p>Гостей: {booking["guests_count"]}. Резерв ещё примерно {minutes} мин.</p>
      {f"<ul>{options}</ul>" if options else ""}
      <p>Предварительная сумма: <strong>{total} ₽</strong><br>
      Предоплата согласуется с администратором</p>
      <form method="post">
        <input type="hidden" name="csrf" value="{csrf}">
        <label>Имя<input name="name" required minlength="2" maxlength="60" autocomplete="given-name"></label>
        <label>Телефон<input name="phone" type="tel" required maxlength="40" autocomplete="tel"></label>
        <fieldset>
          <label><input type="checkbox" name="consent_pdn" value="true" required>
            Даю согласие {escape(tenant["legal_name"])} (ИНН {escape(tenant["inn"])})
            <a href="{link(tenant["privacy_policy_url"])}" rel="noreferrer">на обработку персональных данных</a></label>
          <label><input type="checkbox" name="consent_rules" value="true" required>
            Ознакомлен с <a href="{link(tenant["rules_url"])}" rel="noreferrer">правилами посещения и условиями отмены брони</a></label>
        </fieldset>
        <button>Отправить заявку</button>
      </form>""")


def contacts(form):
    name = re.sub(r"<[^>]*>", "", form.get("name", ""))
    name = "".join(c for c in name if not unicodedata.category(c).startswith("C")).strip()
    raw = form.get("phone", "").strip()
    digits = re.sub(r"[ ()+\-]", "", raw)
    if re.fullmatch(r"[0-9]{10}", digits) and not raw.startswith("+"):
        digits = "7" + digits
    if re.fullmatch(r"8[0-9]{10}", digits) and not raw.startswith("+"):
        digits = "7" + digits[1:]
    if (not 2 <= len(name) <= 60 or not re.fullmatch(r"\+?[0-9 ()\-]+", raw)
            or not re.fullmatch(r"7[0-9]{10}", digits)):
        raise ValueError("Проверьте имя и российский номер телефона.")
    if not all(form.get(key) == "true" for key in ("consent_pdn", "consent_rules")):
        raise ValueError("Отметьте согласие и ознакомление с правилами.")
    return name, "+" + digits


async def posted_form(request):
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        raise ValueError("Не удалось прочитать форму.")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 4096:
            raise ValueError("Форма слишком длинная.")
    fields = parse_qs(body.decode(), keep_blank_values=True, max_num_fields=8, errors="strict")
    if any(len(values) != 1 for values in fields.values()):
        raise ValueError("Не удалось прочитать форму.")
    return {key: values[0] for key, values in fields.items()}


def create_app(settings=None, *, notifier=None):
    settings = settings or Settings.from_env()
    store = Store(settings.database_url, settings.tenant_id)
    limits = RateLimit()

    @asynccontextmanager
    async def lifespan(app):
        if notifier is not None or not settings.bot_token:
            app.state.notifier = notifier
            yield
        else:
            async with new_bot(settings) as bot:
                async def notify(tenant, booking):
                    await notify_confirmed(bot, settings.public_origin, tenant, booking)

                app.state.notifier = notify
                yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/fonts", StaticFiles(directory=Path(__file__).with_name("fonts")), name="fonts")

    @app.middleware("http")
    async def private_responses(request, call_next):
        try:
            if request.url.scheme != "https":
                response = notice("Для доступа требуется HTTPS.", 400)
            elif request.url.path.startswith(("/confirm/", "/admin/")) and not limits.allow(
                request.client.host if request.client else "unknown"
            ):
                response = notice("Слишком много запросов. Повторите через минуту.", 429)
            else:
                response = await call_next(request)
        except Exception:
            LOGGER.error("Booking web request failed")
            response = notice("Сервис временно недоступен. Повторите позже.", 503)
        response.headers.update({
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline' 'self';"
                                       " font-src 'self'; frame-ancestors 'none';"
                                       " base-uri 'none'; form-action 'self'",
        })
        return response

    @app.get("/confirm/{token}")
    def show(request: Request, token: str):
        if not TOKEN.fullmatch(token):
            return notice(GONE, 410)
        try:
            tenant, booking = store.form(token)
        except Gone:
            return notice(GONE, 410)
        cookie = request.cookies.get("booking_csrf", "")
        if not TOKEN.fullmatch(cookie):
            cookie = secrets.token_urlsafe(24)
        result = form_page(settings, token, tenant, booking, cookie)
        result.set_cookie("booking_csrf", cookie, max_age=1200, secure=True, httponly=True,
                          samesite="strict", path="/confirm/")
        return result

    @app.post("/confirm/{token}")
    async def submit(request: Request, token: str, tasks: BackgroundTasks):
        if not TOKEN.fullmatch(token):
            return notice(GONE, 410)
        try:
            tenant, _ = await run_in_threadpool(store.form, token)
            docs = documents(tenant)
            try:
                fields = await posted_form(request)
                name, phone = contacts(fields)
            except ValueError:
                return notice("Проверьте имя, телефон и отметьте оба поля согласия.", 422)
            cookie = request.cookies.get("booking_csrf", "")
            proof = fields.get("csrf", "")
            if (not TOKEN.fullmatch(cookie) or not re.fullmatch(r"[0-9a-f]{64}", proof)
                    or not hmac.compare_digest(signature(settings.csrf_secret, token, cookie, docs), proof)):
                return notice("Обновите страницу формы и отправьте заявку снова.", 403)
            tenant, booking = await run_in_threadpool(store.confirm, token, name, phone, docs)
        except Gone:
            return notice(GONE, 410)
        if request.app.state.notifier:
            tasks.add_task(request.app.state.notifier, tenant, booking)
        return page("Заявка принята", f'<p>Заявка #{booking["public_number"]}. Администратор подтвердит детали визита.</p>')

    @app.get("/api/v1/slots")
    def slots(tenant_id: str, day: date = Query(alias="date")):
        if tenant_id != settings.tenant_id:
            return JSONResponse({"error": "Unknown tenant"}, 404)
        return store.slots(day)

    @app.get("/admin/bookings/{booking_id}")
    async def admin(request: Request, booking_id: UUID):
        try:
            credentials = await basic(request)
        except Exception:
            credentials = None
        if (not settings.admin_password or not credentials
                or not hmac.compare_digest(credentials.username.encode(), b"admin")
                or not hmac.compare_digest(credentials.password.encode(), settings.admin_password.encode())):
            return HTMLResponse("Требуется доступ администратора.", 401,
                                headers={"WWW-Authenticate": 'Basic realm="Booking admin"'})
        record = await run_in_threadpool(store.contacts, booking_id)
        if record is None:
            return notice("Заявка не найдена.", 404)
        return page(f'Заявка #{record["public_number"]}',
                    f'<p>{escape(record["name"])}</p><p>{escape(record["phone"])}</p>')

    return app
