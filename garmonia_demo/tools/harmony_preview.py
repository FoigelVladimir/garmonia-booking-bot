"""Loopback Telegram transport emulator for the actual Harmony widget and mini-CRM."""
import argparse
import asyncio
import base64
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import uvicorn
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from psycopg.types.json import Jsonb

from garmonia_demo.application.quotes import Quotes
from garmonia_demo.build_widget import render_widget
from garmonia_demo.core.domain import Allocation, Conflict, Draft, cottage_allocation, joint_times
from garmonia_demo.core.settings import Settings
from garmonia_demo.core.store import Store, documents
from garmonia_demo.core.telegram import notify_confirmed, transport
from garmonia_demo.core.web import create_app
from garmonia_demo.core.worker import send_notices
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.harmony.pilot import PilotHandlers, PilotInquiries, pilot_summary
from garmonia_demo.harmony.provision import config_from_env
from garmonia_demo.storage.repository import Repository
from garmonia_demo.telegram.polling import Poller
from garmonia_demo.telegram.widget_adapter import WidgetAdapter

COOKIE = "harmony_preview"
ADMIN = 998
DEMO_PASSWORD = "garmonia-demo"


def script_value(value):
    return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c")


class Inbox:
    def __init__(self, settings):
        self.settings = settings
        self.messages = defaultdict(list)
        self.widgets = {}
        self.answers = {}
        self.lock = threading.Lock()
        self.counter = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    def record(self, actor, text, markup=None):
        buttons = []
        for row in (markup or {}).get("inline_keyboard", []):
            for button in row:
                link = button.get("url", "")
                if link.startswith(self.settings.public_origin + "/"):
                    buttons.append({"text": button["text"], "path": link.removeprefix(self.settings.public_origin)})
        with self.lock:
            self.counter += 1
            self.messages[actor].append({"text": text, "buttons": buttons})
            return {"message_id": self.counter}

    async def send_message(self, chat_id, text, reply_markup=None):
        return self.record(chat_id, text, reply_markup.model_dump(exclude_none=True) if reply_markup else None)

    async def __call__(self, method, **_):
        payload = method.model_dump(exclude_none=True)
        name = method.__api_method__
        if name == "sendMessage":
            return self.record(payload["chat_id"], payload["text"], payload.get("reply_markup"))
        with self.lock:
            if name == "sendWidget":
                self.counter += 1
                self.widgets[payload["chat_id"]] = {**payload, "message_id": self.counter}
                return {"message_id": self.counter}
            if name == "editMessageWidgetData":
                self.widgets[payload["chat_id"]].update(payload)
            elif name == "answerWidgetQuery":
                self.answers[payload["widget_query_id"]] = payload["data"]
            elif name != "answerCallbackQuery":
                raise ValueError(f"Unexpected demo API method {name}")
        return True


class Preview:
    def __init__(self, settings, directory):
        self.settings = settings
        self.store = Store(settings.database_url, settings.tenant_id)
        self.inbox = Inbox(settings)
        self.repo = Repository(Path(directory) / "widget.sqlite3")
        self.html, self.sizes = render_widget()
        quotes = Quotes()
        inquiries = PilotInquiries(quotes, self.store)
        widget = WidgetAdapter(quotes, self.html, inquiries)
        call = transport(settings, self.store, bot_factory=lambda _: self.inbox)
        self.poller = Poller(self.repo, call, PilotHandlers(quotes, widget, inquiries), time.time)
        self.worker = Worker(self.repo, call, time.time)
        self.sequencer = threading.Lock()
        self.sessions = {}
        self.update_id = 0

    def dispatch(self, **update):
        with self.sequencer:
            self.update_id += 1
            self.poller.process(0, {"update_id": self.update_id, **update})
            while self.worker.send_one():
                pass

    def start(self, session):
        with self.inbox.lock:
            actor = self.sessions.setdefault(session, secrets.randbelow(10**12) + 10**12)
            already_started = actor in self.inbox.widgets
        if not already_started:
            self.dispatch(message={"message_id": 1, "from": {"id": actor}, "chat": self.chat(actor), "text": "/start"})
        return actor

    @staticmethod
    def chat(actor):
        return {"id": actor, "type": "private"}

    def user(self, request):
        with self.inbox.lock:
            actor = self.sessions.get(request.cookies.get(COOKIE))
        if actor is None:
            raise HTTPException(401, "Обновите демо-чат")
        return actor

    def query(self, actor, raw):
        if not isinstance(raw, str) or len(raw.encode()) > 64:
            raise HTTPException(422, "Запрос превышает лимит Telegram")
        with self.inbox.lock:
            message = self.inbox.widgets[actor]["message_id"]
        query_id = secrets.token_hex(12)
        self.dispatch(widget_query={"id": query_id, "from": {"id": actor}, "chat": self.chat(actor),
                                    "message_id": message, "type": {"type": "data"}, "data": raw})
        with self.inbox.lock:
            return {"result": self.inbox.answers.pop(query_id), "chat_data": self.inbox.widgets[actor]["chat_data"]}

    async def notify(self, tenant, booking):
        await notify_confirmed(self.inbox, self.settings.public_origin, tenant, booking)


def sample_slot(days, hour):
    now = datetime.now(Quotes().timezone)
    start = (now + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=3)
    text = pilot_summary("bath", start, end, 1350000, ("Гостей в бане: 5",))
    return Draft("bath", start.date(), text, 1350000, 300000, (Allocation("bath", start, end),), start, end)


def seed(store):
    tenant = store.get_tenant()
    for number, (status, hour) in enumerate((("pending", 10), ("confirmed", 14), ("rejected", 18)), 1):
        actor = 100 + number
        draft = sample_slot(2, hour)
        booking = store.start(actor, draft)
        token, _ = store.issue_link(actor, booking["id"])
        _, confirmed = store.confirm(token, f"Тестовый гость {number}", f"+7999000000{number}", documents(tenant))
        if number == 1:
            store.update_customer(confirmed["customer_id"], {
                "status": "blacklisted", "admin_note": "Уточнить условия визита перед подтверждением.",
            })
        elif number == 2:
            store.update_customer(confirmed["customer_id"], {
                "status": "vip", "admin_note": "Предпочитает пихтовый чан.",
            })
        if status != "pending":
            store.change_status(booking["id"], status, admin=True)
    store.manual(sample_slot(3, 16), "Тестовая ручная запись", "+79990000004",
                 guest_count=4, admin_note="Демонстрационная запись по телефону.")
    store.start(105, sample_slot(2, 18))
    bath = sample_slot(6, 14)
    first = cottage_allocation(tenant, sample_slot(2, 10).day, 2)
    store.manual(Draft("cottage", first.start.date(), pilot_summary("cottage", first.start, first.end, 4950000),
                       4950000, None, (first,), first.start, first.end),
                 "Тестовый гость коттеджа", "+79990000006", guest_count=2)
    second = cottage_allocation(tenant, bath.day, 2)
    resources = (*bath.allocations, second)
    joint = Draft("both", bath.day, pilot_summary("both", bath.start, second.end, 6097500, joint_times(resources)),
                  6097500, None, resources, bath.start, second.end)
    booking = store.start(106, joint)
    token, _ = store.issue_link(106, booking["id"])
    store.confirm(token, "Тестовый гость совместного визита", "+79990000007", documents(tenant))


SHELL = """<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Гармония · демонстрация записи</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#efeee7;color:#1c3028;font:15px system-ui,sans-serif}
main{max-width:1040px;margin:auto;padding:28px 18px}h1,h2,p{margin:0}h1{font:600 34px Georgia,serif}
h2{font-size:17px}p{line-height:1.52;margin-top:9px}.layout{display:grid;grid-template-columns:minmax(280px,436px) 1fr;gap:20px;margin-top:20px}
.panel{align-self:start;border:1px solid #d4d9cf;border-radius:17px;background:#fbfbf6;padding:15px}
.chat{padding:12px;background:#dee8df}.heading{padding:3px 4px 12px}.heading small{display:block;margin-top:4px;color:#4a685a}
iframe{display:block;width:100%;height:588px;border:0;border-radius:14px;background:#f7f6ee}
#messages{display:grid;gap:8px;margin-top:10px}.bubble{background:white;border-radius:12px;padding:10px;white-space:pre-wrap;line-height:1.45}
a{color:#235b42}.button{display:inline-block;border:0;font:inherit;cursor:pointer;margin:9px 0 0;padding:9px 12px;border-radius:9px;background:#21533d;color:#fff;text-decoration:none}
dl{display:grid;grid-template-columns:1fr auto;gap:8px;margin:15px 0}dt,dd{margin:0}dd{font-variant-numeric:tabular-nums}
code{font-size:13px}ol{line-height:1.52;padding-left:20px}.note{color:#4a5f53}.links{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
@media(max-width:730px){main{padding:18px 10px}.layout{grid-template-columns:1fr}.panel{width:100%}}
</style>
<main><h1>Гармония — запись на баню</h1><p>Локальная демонстрация. Чат заменяет доставку Telegram, виджет и серверное бронирование настоящие.</p>
<div class="layout">
<section class="panel chat"><header class="heading"><h2>Чат гостя</h2><small>Сообщения этого тестового визита</small></header>
<iframe id="widget" src="/demo/widget" title="Виджет «Гармония»"></iframe><div id="messages" aria-live="polite"></div></section>
<section class="panel"><h2>Как пройти запись</h2>
<ol><li>На вкладке «Визит» нажмите «Далее». Пройдите дополнения и расчёт.</li>
<li>На расчёте проверьте заявку, затем нажмите «Сохранить и отправить».</li>
<li>Откройте кнопку «Заполнить форму» в чате ниже виджета. Используйте только тестовые имя и телефон.</li>
<li>В мини-CRM откройте появившуюся заявку. Подтвердите её или отклоните и вернитесь в чат.</li></ol>
<div class="links"><a class="button" href="/admin?date={{demo_day}}" target="_blank">Открыть мини-CRM</a><a href="/demo/reset">Начать от другого гостя</a></div>
<form method="post" action="/demo/sample-form" target="_blank"><button class="button" type="submit">Показать форму гостя</button></form>
<p class="note">В мини-CRM есть сгенерированные заявки. Откройте ожидающую заявку №1 и попробуйте изменить её статус.</p>
<p>Вход в тестовую мини-CRM: <code>admin</code> / <code>garmonia-demo</code></p>
<dl><dt>HTML виджета</dt><dd>{{raw}} Б</dd><dt>zlib level 9</dt><dd>{{packed}} / 4 096 Б</dd>
<dt>Текущий chat_data</dt><dd id="state-size">—</dd><dt>Последний запрос</dt><dd id="request-size">—</dd></dl>
<p class="note">Для проверки конфликта откройте демо в приватном окне и выберите то же время. Тестовые заявки не передаются наружу.</p>
</section></div></main>
<script>
const messages=document.getElementById('messages'),widget=document.getElementById('widget');
let count=0;
function append(item){
  const element=document.createElement('div'); element.className='bubble'; element.textContent=item.text;
  item.buttons.forEach(button=>{
    const link=document.createElement('a'); link.className='button'; link.href=button.path;
    link.target='_blank'; link.textContent=button.text; element.append(document.createElement('br'),link);
  });
  messages.append(element);
}
async function refresh(){
  const response=await fetch('/demo/messages');
  if(!response.ok)return;
  const items=await response.json();
  items.slice(count).forEach(append);
  count=items.length;
}
window.addEventListener('message',event=>{
  if(event.origin!==location.origin||event.source!==widget.contentWindow||event.data.type!=='harmony-widget')return;
  const display=(id,size,max)=>{if(size!=null)document.getElementById(id).textContent=size+' / '+max+' Б'};
  display('state-size',event.data.state,1024);display('request-size',event.data.request,64);refresh().catch(()=>{});
});
refresh().catch(()=>{});setInterval(()=>refresh().catch(()=>{}),1500);
</script></html>"""


def build_app(preview, *, public=False):
    app = create_app(replace(preview.settings, admin_allow_loopback_http=not public), notifier=preview.notify)
    browser_origin = (preview.settings.public_origin if public
                      else preview.settings.public_origin.replace("https:", "http:", 1))
    auth = "Basic " + base64.b64encode(f"admin:{preview.settings.admin_password}".encode()).decode()

    @app.middleware("http")
    async def local_demo(request, call_next):
        if request.headers.get("host") != preview.settings.public_origin.removeprefix("https://"):
            return HTMLResponse("Недопустимый адрес стенда", status_code=403)
        if public and not hmac.compare_digest(request.headers.get("authorization", "").encode(), auth.encode()):
            return HTMLResponse("Требуется доступ к тестовому стенду.", status_code=401, headers={
                "WWW-Authenticate": 'Basic realm="Harmony preview"', "Cache-Control": "no-store",
            })
        # Keep the guest confirmation flow on its HTTPS model. Local CRM login uses loopback HTTP.
        path = request.scope["path"]
        if public or not (path == "/admin" or path.startswith(("/admin/", "/fonts/"))):
            request.scope["scheme"] = "https"
        response = await call_next(request)
        if request.url.path == "/":
            response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'"
        elif request.url.path == "/demo/widget":
            response.headers["Content-Security-Policy"] = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                                           "connect-src 'self'; frame-ancestors 'self'")
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
        elif request.url.path.startswith("/confirm/") and request.method == "GET" and response.status_code == 200:
            # The two synthetic documents are served on the same demo listener.
            content = b"".join([chunk async for chunk in response.body_iterator])
            content = content.replace((preview.settings.public_origin + "/demo/").encode(), b"/demo/")
            headers = dict(response.headers)
            headers.pop("content-length", None)
            response = HTMLResponse(content, headers=headers)
        return response

    @app.get("/")
    def home(request: Request):
        token = request.cookies.get(COOKIE, "")
        if not re.fullmatch(r"[a-f0-9]{32}", token):
            token = secrets.token_hex(16)
        preview.start(token)
        shell = SHELL
        if public:
            shell = shell.replace("Локальная демонстрация.", "Тестовый стенд.")
            shell = shell.replace("<p>Вход в тестовую мини-CRM: <code>admin</code> / <code>garmonia-demo</code></p>", "")
        response = HTMLResponse(shell.replace("{{raw}}", str(preview.sizes["html"]))
                                .replace("{{packed}}", str(preview.sizes["zlib"]))
                                .replace("{{demo_day}}", sample_slot(2, 10).day.isoformat()))
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=public)
        return response

    @app.post("/demo/sample-form")
    def sample_form(request: Request):
        if request.headers.get("sec-fetch-site") != "same-origin":
            raise HTTPException(403, "Недопустимый источник")
        actor = preview.user(request) + 10**12
        for day in range(4, 14):
            try:
                booking = preview.store.start(actor, sample_slot(day, 16))
            except Conflict:
                continue
            token, _ = preview.store.issue_link(actor, booking["id"])
            return RedirectResponse("/confirm/" + token, status_code=303)
        raise HTTPException(409, "Нет свободного демонстрационного окна")

    @app.get("/demo/reset")
    def reset():
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie(COOKIE)
        return response

    @app.get("/demo/widget")
    def show_widget(request: Request):
        actor = preview.user(request)
        with preview.inbox.lock:
            message = preview.inbox.widgets[actor].copy()
        bridge = f"""<meta name="viewport" content="width=device-width, initial-scale=1"><script>
const bytes=s=>new TextEncoder().encode(s).length;
const sendStats=(state,request)=>parent.postMessage({{type:'harmony-widget',state,request}},location.origin);
let changed;
window.TelegramWidget={{
  chatData:{script_value(message["chat_data"])},publicData:{script_value(message["public_data"])},
  ready(){{sendStats(bytes(this.chatData))}},onEvent(n,f){{if(n==='chatDataChanged')changed=f}},
  async request(raw){{
    sendStats(bytes(this.chatData),bytes(raw));
    const response=await fetch('/demo/query',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{raw}})}});
    if(!response.ok)throw Error('Демонстрация недоступна');
    const result=await response.json();
    if(result.chat_data!==this.chatData){{this.chatData=result.chat_data;if(changed)changed()}}
    sendStats(bytes(this.chatData),bytes(raw));
    return {{result:result.result}};
  }}
}};
</script>"""
        content = message["html"].replace("<script>", bridge + "<script>", 1)
        return HTMLResponse(content)

    @app.post("/demo/query")
    def query(request: Request, payload: dict):
        if request.headers.get("origin") != browser_origin:
            raise HTTPException(403, "Недопустимый источник")
        return preview.query(preview.user(request), payload.get("raw"))

    @app.get("/demo/messages")
    async def messages(request: Request):
        actor = preview.user(request)
        await send_notices(preview.inbox, preview.store, preview.settings.public_origin)
        with preview.inbox.lock:
            return preview.inbox.messages[actor].copy()

    @app.get("/demo/privacy")
    @app.get("/demo/rules")
    def demo_documents():
        return HTMLResponse("<h1>Демонстрационные правила</h1><p>Используйте только тестовые имя и телефон.</p>")

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", required=True, help="Separate local PostgreSQL with the booking migration")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--public-origin", help="HTTPS origin of the Cloudflare tunnel")
    args = parser.parse_args()
    origin = args.public_origin or f"https://127.0.0.1:{args.port}"
    password = os.environ.get("HARMONY_PREVIEW_PASSWORD", "") if args.public_origin else DEMO_PASSWORD
    if args.public_origin and len(password) < 16:
        parser.error("Set HARMONY_PREVIEW_PASSWORD to a password of at least 16 characters")
    settings = Settings(args.database_url, "demo-" + secrets.token_hex(8), origin, secrets.token_urlsafe(32),
                        admin_password=password)
    with tempfile.TemporaryDirectory(prefix="harmony-preview-") as directory:
        preview = Preview(settings, directory)
        with preview.store.connect() as db:
            db.execute("""
                INSERT INTO tenants(id,timezone,legal_name,inn,policy_version,privacy_policy_url,rules_url,
                                     config_json,admin_chat_id)
                VALUES (%s,%s,'Гармония, демонстрационный стенд','0000000000','demo',%s,%s,%s,%s)
            """, (settings.tenant_id, Quotes().timezone.key, origin + "/demo/privacy", origin + "/demo/rules",
                  Jsonb(config_from_env({})), ADMIN))
        seed(preview.store)
        uvicorn.run(build_app(preview, public=bool(args.public_origin)), host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
