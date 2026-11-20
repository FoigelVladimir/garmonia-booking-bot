"""Create a new tenant using values supplied by the operator."""
import os
from pathlib import Path
import json
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from .domain import venue_config
from .settings import Settings
from .store import Store
from .web import link
from .widget import public_data


def main():
    settings = Settings.from_env()
    zone = os.environ["B2B_TIMEZONE"]
    ZoneInfo(zone)
    policy = os.environ["B2B_PRIVACY_POLICY_URL"]
    rules = os.environ["B2B_RULES_URL"]
    link(policy)
    link(rules)
    config_path = os.environ.get("B2B_CONFIG")
    config = json.loads(Path(config_path).read_text(encoding="utf-8")) if config_path else venue_config()
    if not 1 <= config["hc"] <= 16:
        raise ValueError("Hourly widget masks support up to 16 working hours")
    public_data(config)
    admin_chat_id = os.environ.get("B2B_ADMIN_CHAT_ID")
    webhook_url = os.environ.get("B2B_WEBHOOK_URL") or None
    if webhook_url:
        link(webhook_url)
    store = Store(settings.database_url, settings.tenant_id)
    with store.connect() as db:
        db.execute("""
            INSERT INTO tenants (id,timezone,legal_name,inn,privacy_policy_url,rules_url,
            policy_version,config_json,webhook_url,webhook_secret,admin_chat_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING
        """, (settings.tenant_id, zone, os.environ["B2B_LEGAL_NAME"], os.environ["B2B_INN"], policy, rules,
              os.environ["B2B_POLICY_VERSION"], Jsonb(config), webhook_url,
              os.environ.get("B2B_WEBHOOK_SECRET") if webhook_url else None,
              int(admin_chat_id) if admin_chat_id else None))


if __name__ == "__main__":
    main()
