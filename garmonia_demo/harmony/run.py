"""Run the existing Telegram widget and dialogue against the bath pilot."""
import threading
import time
from pathlib import Path

from garmonia_demo.app import configure_logging, run_service, run_worker
from garmonia_demo.application.quotes import Quotes
from garmonia_demo.build_widget import render_widget
from garmonia_demo.core.settings import Settings
from garmonia_demo.core.store import Store
from garmonia_demo.core.telegram import transport
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.harmony.pilot import PilotHandlers, PilotInquiries
from garmonia_demo.storage.repository import Repository
from garmonia_demo.telegram.entry import register_menu, setup_profile
from garmonia_demo.telegram.polling import Poller
from garmonia_demo.telegram.transport import TelegramError, local_settings
from garmonia_demo.telegram.widget_adapter import WidgetAdapter


def main(*, profile_only=False):
    configure_logging()
    env = local_settings()
    settings = Settings.from_env()
    if not settings.bot_token:
        raise RuntimeError("Укажите B2B_BOT_TOKEN для бота пилота.")
    store = Store(settings.database_url, settings.tenant_id)
    call = transport(settings, store)
    if profile_only:
        setup_profile(call)
        return
    path = Path(env.get("B2B_WIDGET_DB_PATH") or Path(__file__).resolve().parents[1] / "var" / "pilot-widget.sqlite3")
    path.parent.mkdir(parents=True, exist_ok=True)
    repository = Repository(path)
    with repository.write() as db:
        db.execute("CREATE TABLE IF NOT EXISTS pilot_identity (tenant_id TEXT PRIMARY KEY)")
        owner = db.execute("SELECT tenant_id FROM pilot_identity").fetchone()
        if owner is None:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            booking_tables = ("quotes", "inquiries", "inquiry_prompts", "bookings", "delivery_jobs", "processed_updates")
            occupied = any(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                           for table in booking_tables if table in tables)
            if occupied:
                raise RuntimeError("Укажите новую SQLite для пилота и импортируйте текущие брони отдельно.")
            db.execute("INSERT INTO pilot_identity(tenant_id) VALUES (?)", (settings.tenant_id,))
        elif owner["tenant_id"] != settings.tenant_id:
            raise RuntimeError("SQLite пилота уже принадлежит другому тенанту.")
    store.get_tenant()
    if call("getWebhookInfo").get("url"):
        raise TelegramError("Disable the existing webhook before running the pilot")
    me = call("getMe")
    register_menu(call)
    quotes = Quotes()
    html, _ = render_widget()
    inquiries = PilotInquiries(quotes, store)
    widget = WidgetAdapter(quotes, html, inquiries)
    handlers = PilotHandlers(quotes, widget, inquiries, bot_username=me.get("username"))
    poller = Poller(repository, call, handlers, time.time)
    worker = Worker(repository, call, time.time)
    stop = threading.Event()
    threads = [threading.Thread(target=run_worker, args=(worker, stop), daemon=True)]
    run_service(poller, threads, stop, asynchronous=True)


if __name__ == "__main__":
    main()
