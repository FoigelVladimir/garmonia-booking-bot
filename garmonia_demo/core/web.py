"""HTTPS contact form, tenant-scoped slots and protected contact view."""
import hashlib
import hmac
import logging
import re
import secrets
import unicodedata
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from html import escape
from ipaddress import ip_address
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from .domain import compact
from .settings import Settings
from .store import Gone, Store, documents
from .telegram import new_bot, notify_confirmed

LOGGER = logging.getLogger(__name__)
ADMIN_SESSION = "booking_admin_session"
TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")
GONE = "Время резерва истекло или заявка уже оформлена. Вернитесь в Telegram для выбора времени."
basic = HTTPBasic(auto_error=False)


class RateLimit:
    def __init__(self, count=30, seconds=60):
        self.requests = OrderedDict()
        self.lock = Lock()
        self.count = count
        self.seconds = seconds

    def allow(self, address, *, record=True):
        now = monotonic()
        with self.lock:
            while self.requests and next(iter(self.requests.values()))[0] <= now:
                self.requests.popitem(last=False)
            if address not in self.requests and len(self.requests) >= 4096:
                return False
            expiry, count = self.requests.get(address, (now + self.seconds, 0))
            if count >= self.count:
                return False
            if record:
                self.requests[address] = expiry, count + 1
            return True


def admin_cookie_secure(request):
    return request.url.scheme == "https"


def loopback_admin(request, settings):
    if not settings.admin_allow_loopback_http or not request.client:
        return False
    try:
        return ip_address(request.client.host).is_loopback and ip_address(request.url.hostname).is_loopback
    except ValueError:
        return False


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
    minutes = max(0, int((booking["hold_expires_at"] - datetime.now(UTC)).total_seconds() + 59) // 60)
    csrf = signature(settings.csrf_secret, token, cookie, documents(tenant))
    label = "Резерв" if booking["status"] == "held" else "Ссылка"
    return page("Подтвердите визит", f"""
      <p>{escape(booking["summary"]).replace(chr(10), "<br>")}</p>
      <p>{label} действует ещё примерно {minutes} мин.</p>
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
            or not re.fullmatch(r"[1-9][0-9]{7,14}", digits)):
        raise ValueError("Проверьте имя и номер телефона.")
    if not all(form.get(key) == "true" for key in ("consent_pdn", "consent_rules")):
        raise ValueError("Отметьте согласие и ознакомление с правилами.")
    return name, "+" + digits


async def body_bytes(request):
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 4096:
            raise ValueError("Форма слишком длинная.")
    return body


async def posted_form(request, *, max_fields=8):
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        raise ValueError("Не удалось прочитать форму.")
    body = await body_bytes(request)
    fields = parse_qs(body.decode(), keep_blank_values=True, max_num_fields=max_fields, errors="strict")
    if any(len(values) != 1 for values in fields.values()):
        raise ValueError("Не удалось прочитать форму.")
    return {key: values[0] for key, values in fields.items()}


def create_app(settings=None, *, notifier=None):
    from .admin import register_admin

    settings = settings or Settings.from_env()
    store = Store(settings.database_url, settings.tenant_id)
    limits = RateLimit()
    login_limits = RateLimit(count=5, seconds=900)
    # Request URLs may carry confirmation tokens or admin search terms.
    logging.getLogger("uvicorn.access").disabled = True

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
            path = request.url.path
            admin = path == "/admin" or path.startswith("/admin/")
            address = client_address(request)
            local_asset = path.startswith("/fonts/") and loopback_admin(request, settings)
            if path != "/healthz" and request.url.scheme != "https" and not (
                    local_asset or admin and loopback_admin(request, settings)):
                response = notice("Для доступа требуется HTTPS.", 400)
            elif path.startswith("/confirm/") and not limits.allow(("guest", address)):
                response = notice("Слишком много запросов. Повторите через минуту.", 429)
            elif admin and path != "/admin/login" and not await authorized(request):
                if request.headers.get("authorization") and not request.headers.get("sec-fetch-mode") and not login_limits.allow(address):
                    response = throttled(request)
                elif request.method == "GET" and (path == "/admin" or path.startswith("/admin/bookings/")):
                    response = login_page(path + ("?" + request.url.query if request.url.query else ""), status=401)
                else:
                    response = JSONResponse({"message": "Войдите в мини-CRM."}, status_code=401)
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
        if (request.url.path == "/admin" or request.url.path.startswith("/admin/")) and (
                request.url.path != "/admin/login" and not (
                    response.status_code == 401 and response.headers.get("content-type", "").startswith("text/html"))):
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
                "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
            )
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
        detail = ("Администратор проверит доступность. Время пока не забронировано." if not booking["resources"]
                  else "Администратор подтвердит детали визита.")
        return page("Заявка принята", f'<p>Заявка №{booking["public_number"]}. {detail}</p>')

    def client_address(request):
        # The ASGI server may supply the address after applying its trusted-proxy policy.
        return request.client.host if request.client else "unknown"

    def credentials_match(username, password):
        return bool(settings.admin_password) and hmac.compare_digest(username.encode(), b"admin") and (
            hmac.compare_digest(password.encode(), settings.admin_password.encode())
        )

    async def authorized(request):
        if not settings.admin_password:
            return False
        token = request.cookies.get(ADMIN_SESSION, "")
        if TOKEN.fullmatch(token) and await run_in_threadpool(store.valid_admin_session, token):
            return True
        # Keep explicit Basic Auth for existing API clients. Browser navigation uses revocable sessions.
        if request.headers.get("sec-fetch-mode") or not login_limits.allow(client_address(request), record=False):
            return False
        try:
            credentials = await basic(request)
        except Exception:
            return False
        return bool(credentials and credentials_match(credentials.username, credentials.password))

    def target_path(value):
        try:
            target = urlsplit(value)
        except ValueError:
            return "/admin"
        if (not target.scheme and not target.netloc and not target.fragment and "\\" not in value
                and (target.path == "/admin" or re.fullmatch(r"/admin/bookings/[a-fA-F0-9-]{36}", target.path))):
            return target.path + ("?" + target.query if target.query else "")
        return "/admin"

    def login_page(target="/admin", error="", status=200):
        feedback = f'<p role="alert">{escape(error)}</p>' if error else ""
        return page("Вход в мини-CRM", feedback + f"""
            <form method="post" action="/admin/login">
              <input type="hidden" name="next" value="{escape(target_path(target), quote=True)}">
              <label>Логин<input name="username" autocomplete="username" maxlength="64" required></label>
              <label>Пароль<input type="password" name="password" autocomplete="current-password" maxlength="512" required></label>
              <button type="submit">Войти</button>
            </form>""", status)

    def throttled(request, target="/admin"):
        message = "Слишком много попыток входа. Повторите через 15 минут."
        response = (login_page(target, message, 429) if request.url.path == "/admin/login" else
                    JSONResponse({"message": message}, status_code=429))
        response.headers["Retry-After"] = "900"
        return response

    @app.get("/admin/login")
    def login_form(next: str = "/admin"):
        return login_page(next)

    @app.post("/admin/login")
    async def login(request: Request):
        origin = request.headers.get("origin")
        if origin and origin not in (settings.public_origin, str(request.base_url).rstrip("/")):
            return login_page(error="Откройте страницу входа заново.", status=403)
        address = client_address(request)
        if not login_limits.allow(address, record=False):
            return throttled(request)
        try:
            fields = await posted_form(request)
        except ValueError:
            fields = {}
        target = target_path(fields.get("next", ""))
        if not credentials_match(fields.get("username", ""), fields.get("password", "")):
            if not login_limits.allow(address) or not login_limits.allow(address, record=False):
                return throttled(request, target)
            return login_page(target, "Неверный логин или пароль.", 401)
        previous = request.cookies.get(ADMIN_SESSION, "")
        if TOKEN.fullmatch(previous):
            await run_in_threadpool(store.revoke_admin_session, previous)
        token = secrets.token_urlsafe(24)
        await run_in_threadpool(store.create_admin_session, token)
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(ADMIN_SESSION, token, max_age=28800, path="/admin", httponly=True,
                            secure=admin_cookie_secure(request), samesite="lax")
        return response

    @app.get("/healthz")
    def health():
        try:
            stuck = store.health()
        except Exception:
            return JSONResponse({"status": "unavailable", "db": "unavailable", "outbox_stuck": None},
                                status_code=503)
        return {"status": "degraded" if stuck else "ok", "db": "ok", "outbox_stuck": stuck}

    register_admin(app, settings, store)
    return app
