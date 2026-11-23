"""Run the persistent chat version of the Garmonia demo."""

import argparse
import asyncio
import logging
import signal
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime

from garmonia_demo.telegram.transport import TelegramError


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
    from garmonia_demo.harmony.run import main as run_pilot

    parser = argparse.ArgumentParser(description="Run the Garmonia booking bot")
    parser.add_argument("--bath-pilot", action="store_true", help="Start the current bath booking flow")
    parser.add_argument("--setup-profile", action="store_true", help="Set the Telegram menu and description")
    options = parser.parse_args()
    run_pilot(profile_only=options.setup_profile)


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
