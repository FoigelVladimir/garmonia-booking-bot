"""Run the persistent chat version of the Garmonia demo."""

import argparse
import asyncio
import logging
import signal
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import mkdtemp

from garmonia_demo.application.quotes import Quotes
from garmonia_demo.application.booking_pilot import BookingPilot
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


LOGGER = logging.getLogger(__name__)


class ISO8601Formatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")


def configure_logging(stream=None):
    if stream is None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    handler = logging.StreamHandler(sys.stdout if stream is None else stream)
    handler.setFormatter(ISO8601Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    # StreamHandler.emit flushes every record, including redirected stdout log files.
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


@contextmanager
def shutdown_signals(stop):
    previous = {}
    def handle(signum, frame):
        stop.set()
        LOGGER.info("Received %s, initiating graceful shutdown...", signal.Signals(signum).name)
    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, handle)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def run_service(poller, threads, stop, *, asynchronous=False):
    started = []
    with shutdown_signals(stop):
        try:
            for thread in threads:
                thread.start()
                started.append(thread)
            if asynchronous:
                asyncio.run(poll_service(poller, stop))
            else:
                delay = 1
                while not stop.is_set():
                    try:
                        poller.recover()
                        if stop.is_set():
                            break
                        poller.poll()
                        delay = 1
                    except (TelegramError, sqlite3.OperationalError) as error:
                        log_poll_error(error)
                        stop.wait(delay)
                        delay = min(5, delay * 2)
        finally:
            stop.set()
            LOGGER.info("Waiting for active worker operations to finish")
            for thread in started:
                thread.join()
            LOGGER.info("Graceful shutdown complete")


async def poll_service(poller, stop):
    delay = 1
    while not stop.is_set():
        try:
            await asyncio.to_thread(poller.recover)
            if not stop.is_set():
                await poller.poll_async()
            delay = 1
        except (TelegramError, sqlite3.OperationalError) as error:
            log_poll_error(error)
            await asyncio.to_thread(stop.wait, delay)
            delay = min(5, delay * 2)


def log_poll_error(error):
    if isinstance(error, TelegramError) and str(error).endswith("HTTP 409"):
        raise error
    LOGGER.warning("%s", error if isinstance(error, TelegramError) else "Storage temporarily unavailable")


async def run_delivery_worker(worker, stop, *, purge=False):
    next_purge = 0
    while not stop.is_set():
        try:
            now = int(time.time())
            if purge and now >= next_purge:
                await asyncio.to_thread(worker.repository.purge, now)
                next_purge = now + 3600
            if await worker.send_one_async():
                continue
        except sqlite3.OperationalError:
            LOGGER.warning("Outbound storage temporarily unavailable")
        await asyncio.to_thread(stop.wait, 0.25)


def run_worker(worker, stop, *, purge=True):
    asyncio.run(run_delivery_worker(worker, stop, purge=purge))


def main():
    configure_logging()
    parser = argparse.ArgumentParser(description="Run the Garmonia demo")
    parser.add_argument("--fresh-demo", action="store_true",
                        help="Start with an isolated empty database and keep previous runs")
    parser.add_argument("--setup-profile", action="store_true",
                        help="Set Telegram commands and description, then exit")
    options = parser.parse_args()
    call = telegram_client()
    if options.setup_profile:
        setup_profile(call)
        LOGGER.info("Меню и описание бота обновлены.")
        return
    settings = local_settings()
    path = Path(settings.get("DEMO_DB_PATH") or Path(__file__).parent / "var" / "quotes.sqlite3")
    path.parent.mkdir(parents=True, exist_ok=True)
    if call("getWebhookInfo").get("url"):
        raise TelegramError("Disable the existing webhook before running the demo")
    if options.fresh_demo:
        path = Path(mkdtemp(prefix="demo-", dir=path.parent)) / "quotes.sqlite3"
        LOGGER.info("New demo database: %s", path)
    repository = Repository(path)
    quotes = Quotes()
    html, sizes = render_widget()
    LOGGER.info("Widget HTML: %s / 4096 compressed bytes", sizes['zlib'])
    me = call("getMe")
    try:
        register_menu(call)
    except TelegramError as error:
        LOGGER.warning("Не удалось обновить меню Telegram: %s", error)
    crm = exporter_from_settings(settings)
    sheets_enabled = not isinstance(crm, MemoryCRM)
    pilot = BookingPilot(repository, crm, quotes, settings) if sheets_enabled and not options.fresh_demo else None
    inquiries = Inquiries(quotes, bot_id=me["id"], crm=crm, booking_pilot=pilot)
    widget = WidgetAdapter(quotes, html, inquiries)
    handlers = QuoteHandlers(quotes, widget, inquiries, bot_username=me["username"], booking_pilot=pilot)
    poller = Poller(repository, call, handlers, time.time)
    telegram_worker = Worker(repository, call, time.time, sheets_enabled=False, telegram_admin=False, booking_pilot=pilot)
    stop = threading.Event()
    threads = [threading.Thread(target=run_worker, args=(telegram_worker, stop), daemon=True)]
    if sheets_enabled:
        sheets_worker = Worker(repository, call, time.time, crm=crm,
                               telegram_enabled=False, telegram_admin=False, booking_pilot=pilot)
        threads.append(threading.Thread(target=run_worker, args=(sheets_worker, stop),
                                        kwargs={"purge": False}, daemon=True))
    if pilot:
        threads.append(threading.Thread(target=lambda: asyncio.run(pilot.run(stop)), daemon=True))
    if not options.fresh_demo:
        threads.append(threading.Thread(target=lambda: asyncio.run(maintenance_loop(repository, crm, stop)),
                                        name="garmonia-maintenance", daemon=True))
    LOGGER.info("Listening as @%s", me["username"])
    if not sheets_enabled:
        LOGGER.warning("Google Таблицы не настроены. Заявки сохраняются в очереди.")
    run_service(poller, threads, stop, asynchronous=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        LOGGER.info("Interrupted during startup")
    except (TelegramError, FileNotFoundError) as error:
        LOGGER.error("%s", error)
        sys.exit(1)
    except Exception:
        LOGGER.exception("Bot stopped unexpectedly")
        sys.exit(1)
