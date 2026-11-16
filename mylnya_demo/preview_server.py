"""Local Telegram-style preview backed by the normal booking service."""

import argparse
import json
import logging
import os
import secrets
import threading
from datetime import date, time
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from garmonia_demo.storage.repository import encode
from garmonia_demo.telegram.transport import local_settings as garmonia_settings

from mylnya_demo.booking import Booking
from mylnya_demo.build_widget import build, compile_widget, public_data, widget_state
from mylnya_demo.crm import MylnyaSheets

HERE = Path(__file__).resolve().parent
LOGGER = logging.getLogger(__name__)
COOKIE = "mylnya_preview"
STATIC = {"/": ("preview.html", "text/html"), "/preview.js": ("preview.js", "text/javascript")}


def local_settings():
    path = HERE / ".env"
    config = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip().startswith("MYLNYA_"):
                config[key.strip()] = value.strip().strip("'\"")
    return {**config, **os.environ}


def configured_crm():
    settings = local_settings()
    sheet = settings.get("MYLNYA_GOOGLE_SHEETS_ID")
    key = settings.get("MYLNYA_GOOGLE_CREDENTIALS_FILE")
    if not sheet and not key:
        return None
    if not sheet or not key:
        raise ValueError("Укажите оба параметра MYLNYA_GOOGLE_SHEETS_ID и MYLNYA_GOOGLE_CREDENTIALS_FILE.")
    if sheet.strip() == garmonia_settings().get("GOOGLE_SHEETS_ID", "").strip():
        raise ValueError("Укажите отдельную Google Таблицу для «Мыльни-Купальни».")
    credential = Path(key).expanduser()
    if not credential.is_absolute():
        credential = HERE / credential
    if not credential.is_file():
        raise ValueError("Файл ключа CRM «Мыльни-Купальни» не найден.")
    return MylnyaSheets(sheet, str(credential), settings.get("MYLNYA_GOOGLE_WORKSHEET_NAME") or
                        "Заявки Мыльня-Купальня")


class PreviewServer(ThreadingHTTPServer):
    def __init__(self, port, booking):
        self.booking = booking
        _, self.sizes = build()
        glass_css = (HERE / "preview-glass.css").read_text(encoding="utf-8")
        self.widget = compile_widget(preview=True).replace("</style>", glass_css + "</style>", 1)
        self.public_data = public_data()
        super().__init__(("127.0.0.1", port), PreviewHandler)
        self.origin = f"http://127.0.0.1:{self.server_port}"

    def run_worker(self, stop):
        checked_day = self.booking.now().date()
        while not stop.is_set():
            try:
                while not stop.is_set() and self.booking.worker.send_one():
                    pass
                local = self.booking.now()
                if local.date() != checked_day and local.time() >= time(2):
                    self.booking.maintenance()
                    checked_day = local.date()
            except Exception as error:
                LOGGER.warning("Фоновая задача CRM: %s", type(error).__name__)
            stop.wait(0.5)


class PreviewHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, data, code=HTTPStatus.OK, kind="application/json", cookie=None):
        raw = data.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        if cookie:
            self.send_header("Set-Cookie", f"{COOKIE}={cookie}; Path=/; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(raw)

    def json(self, data, code=HTTPStatus.OK):
        self.send(encode(data), code)

    def chat(self):
        cookies = SimpleCookie()
        cookies.load(self.headers.get("Cookie", ""))
        value = cookies[COOKIE].value if COOKIE in cookies else ""
        if len(value) == 18 and value.isascii() and value.isdecimal() and value[0] != "0":
            return int(value)
        return None

    def allowed_host(self):
        return self.headers.get("Host") == self.server.origin.removeprefix("http://")

    def do_GET(self):
        if not self.allowed_host():
            return self.json({"error": "Откройте адрес, напечатанный в терминале."}, HTTPStatus.FORBIDDEN)
        if self.path in STATIC:
            name, kind = STATIC[self.path]
            cookie = secrets.randbelow(9 * 10**17) + 10**17 if self.path == "/" and not self.chat() else None
            return self.send((HERE / name).read_text(encoding="utf-8"), kind=kind, cookie=cookie)
        if not self.chat():
            return self.json({"error": "Обновите страницу стенда."}, HTTPStatus.UNAUTHORIZED)
        booking = self.server.booking
        if self.path == "/api/widget":
            return self.json({"html": self.server.widget, "sizes": self.server.sizes,
                              "state": widget_state(booking.initial()),
                              "public": self.server.public_data, "sheets": isinstance(booking.crm, MylnyaSheets)})
        if self.path.startswith("/api/messages?after="):
            cursor = self.path.partition("=")[2]
            if cursor.isascii() and cursor.isdecimal() and len(cursor) < 19:
                return self.json(booking.messages(self.chat(), int(cursor)))
        if self.path == "/api/inquiries":
            return self.json(booking.inquiries_table(self.chat()))
        return self.json({"error": "Страница не найдена."}, HTTPStatus.NOT_FOUND)

    def do_POST(self):
        if (not self.allowed_host() or self.headers.get("Origin") != self.server.origin or
                self.headers.get_content_type() != "application/json" or not (chat := self.chat())):
            return self.json({"error": "Обновите страницу стенда."}, HTTPStatus.FORBIDDEN)
        booking = self.server.booking
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 8192:
                raise ValueError("Сообщение слишком длинное.")
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("Некорректный запрос.")
            if self.path == "/api/widget-query":
                day = date.fromisoformat(body.get("day") or "")
                edit = body.get("edit")
                if edit is not None and (type(edit) is not int or edit < 1):
                    raise ValueError("Некорректный номер заявки.")
                return self.json(booking.widget_query(chat, body.get("payload"), day, edit))
            if self.path == "/api/message" and isinstance(body.get("text"), str):
                content = body["text"].strip()
                if not 0 < len(content) <= 500:
                    raise ValueError("Введите сообщение до 500 символов.")
                booking.chat_message(chat, content)
                return self.json({"ok": 1})
            if self.path == "/api/callback" and isinstance(body.get("action"), str):
                result = booking.callback(chat, body["action"]) or {}
                if "widget" in result:
                    result["widget"] = widget_state(result["widget"])
                return self.json({"ok": 1, **result})
            return self.json({"error": "Действие не найдено."}, HTTPStatus.NOT_FOUND)
        except (ValueError, TypeError) as error:
            message = str(error) if type(error) is ValueError and str(error).endswith(".") else "Некорректный запрос."
            return self.json({"error": message}, HTTPStatus.BAD_REQUEST)


def main():
    parser = argparse.ArgumentParser(description="Браузерный стенд «Мыльня-Купальня»")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--db", type=Path, default=HERE / "var" / "preview.sqlite3")
    parser.add_argument("--sheets", action="store_true", help="Подключить Google Sheets вместо локальной CRM")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    crm = configured_crm() if args.sheets else None
    if args.sheets and crm is None:
        parser.error("Настройте Google Sheets в mylnya_demo/.env.")
    booking = Booking(args.db, crm)
    with PreviewServer(args.port, booking) as server:
        stop = threading.Event()
        worker = threading.Thread(target=server.run_worker, args=(stop,), daemon=True)
        worker.start()
        print(f"Мыльня-Купальня: {server.origin}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            worker.join()


if __name__ == "__main__":
    main()
