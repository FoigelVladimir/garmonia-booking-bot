"""Run the persistent chat version of the Garmonia demo."""

import argparse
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
from garmonia_demo.storage.repository import Repository
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.telegram.polling import Poller
from garmonia_demo.telegram.transport import TelegramError, local_settings, telegram_client
from garmonia_demo.telegram.widget_adapter import WidgetAdapter


def run_worker(worker, stop):
    next_purge = 0
    while not stop.is_set():
        try:
            now = int(time.time())
            if now >= next_purge:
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
    options = parser.parse_args()
    settings = local_settings()
    path = Path(settings.get("DEMO_DB_PATH") or Path(__file__).parent / "var" / "quotes.sqlite3")
    path.parent.mkdir(parents=True, exist_ok=True)
    call = telegram_client()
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
    admin_chat = settings.get("DEMO_ADMIN_CHAT_ID", "")
    admin_users = settings.get("DEMO_ADMIN_USER_IDS", "")
    inquiries = None
    if admin_chat or admin_users:
        try:
            admin_ids = {int(value) for value in admin_users.split(",")}
            if not all(value > 0 for value in admin_ids) or int(admin_chat) == 0:
                raise ValueError
            inquiries = Inquiries(quotes, int(admin_chat), admin_ids, me["id"])
        except ValueError:
            raise TelegramError("Set a valid test admin chat and allowlist") from None
    widget = WidgetAdapter(quotes, html, inquiries)
    poller = Poller(repository, call, QuoteHandlers(quotes, widget, inquiries), time.time)
    worker = Worker(repository, call, time.time)
    stop = threading.Event()
    thread = threading.Thread(target=run_worker, args=(worker, stop), daemon=True)
    print("Listening as @" + me["username"], flush=True)
    if inquiries is None:
        print("Quote mode: configure the test admin chat to enable inquiries", flush=True)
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
        thread.join()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (TelegramError, FileNotFoundError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
