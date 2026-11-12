"""Run the persistent chat version of the Garmonia demo."""

import argparse
import asyncio
import sqlite3
import sys
import threading
import time
from pathlib import Path
from tempfile import mkdtemp

from garmonia_demo.application.quotes import Quotes
from garmonia_demo.application.inquiries import Inquiries
from garmonia_demo.build_widget import render_widget
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.storage.maintenance import maintenance_loop
from garmonia_demo.storage.repository import Repository
from garmonia_demo.storage.sheets_crm import MemoryCRM, exporter_from_settings
from garmonia_demo.telegram.entry import register_menu, setup_profile
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.telegram.polling import Poller
from garmonia_demo.telegram.transport import TelegramError, local_settings, telegram_client
from garmonia_demo.telegram.widget_adapter import WidgetAdapter


def run_worker(worker, stop, *, purge=True):
    next_purge = 0
    while not stop.is_set():
        try:
            now = int(time.time())
            if purge and now >= next_purge:
                worker.repository.purge(now)
                next_purge = now + 3600
            if worker.send_one():
                continue
        except sqlite3.OperationalError:
            print("Outbound storage temporarily unavailable", flush=True)
        stop.wait(0.25)


def main():
    parser = argparse.ArgumentParser(description="Run the Garmonia demo")
    parser.add_argument("--fresh-demo", action="store_true",
                        help="Start with an isolated empty database and keep previous runs")
    parser.add_argument("--setup-profile", action="store_true",
                        help="Set Telegram commands and description, then exit")
    options = parser.parse_args()
    call = telegram_client()
    if options.setup_profile:
        setup_profile(call)
        print("Меню и описание бота обновлены.", flush=True)
        return
    settings = local_settings()
    path = Path(settings.get("DEMO_DB_PATH") or Path(__file__).parent / "var" / "quotes.sqlite3")
    path.parent.mkdir(parents=True, exist_ok=True)
    if call("getWebhookInfo").get("url"):
        raise TelegramError("Disable the existing webhook before running the demo")
    if options.fresh_demo:
        path = Path(mkdtemp(prefix="demo-", dir=path.parent)) / "quotes.sqlite3"
        print(f"New demo database: {path}", flush=True)
    repository = Repository(path)
    quotes = Quotes()
    html, sizes = render_widget()
    print(f"Widget HTML: {sizes['zlib']} / 4096 compressed bytes", flush=True)
    me = call("getMe")
    try:
        register_menu(call)
    except TelegramError as error:
        print(f"Не удалось обновить меню Telegram: {error}", file=sys.stderr, flush=True)
    crm = exporter_from_settings(settings)
    sheets_enabled = not isinstance(crm, MemoryCRM)
    inquiries = Inquiries(quotes, bot_id=me["id"], crm=crm)
    widget = WidgetAdapter(quotes, html, inquiries)
    poller = Poller(repository, call, QuoteHandlers(quotes, widget, inquiries, bot_username=me["username"]), time.time)
    telegram_worker = Worker(repository, call, time.time, sheets_enabled=False, telegram_admin=False)
    stop = threading.Event()
    threads = [threading.Thread(target=run_worker, args=(telegram_worker, stop), daemon=True)]
    if sheets_enabled:
        sheets_worker = Worker(repository, call, time.time, crm=crm,
                               telegram_enabled=False, telegram_admin=False)
        threads.append(threading.Thread(target=run_worker, args=(sheets_worker, stop),
                                        kwargs={"purge": False}, daemon=True))
    if not options.fresh_demo:
        threads.append(threading.Thread(target=lambda: asyncio.run(maintenance_loop(repository, crm, stop)),
                                        name="garmonia-maintenance", daemon=True))
    print("Listening as @" + me["username"], flush=True)
    if not sheets_enabled:
        print("Google Таблицы не настроены. Заявки сохраняются в очереди.", flush=True)
    for thread in threads:
        thread.start()
    try:
        delay = 1
        while True:
            try:
                poller.recover()
                poller.poll()
                delay = 1
            except (TelegramError, sqlite3.OperationalError) as error:
                if isinstance(error, TelegramError) and str(error).endswith("HTTP 409"):
                    raise
                print(error if isinstance(error, TelegramError) else "Storage temporarily unavailable",
                      flush=True)
                time.sleep(delay)
                delay = min(5, delay * 2)
    finally:
        stop.set()
        for thread in threads:
            thread.join()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (TelegramError, FileNotFoundError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
