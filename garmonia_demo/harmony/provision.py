"""Create a tenant and validate the pilot's rollout settings."""
from datetime import time

from psycopg.types.json import Jsonb

from garmonia_demo.application.quotes import Quotes
from garmonia_demo.core.settings import Settings
from garmonia_demo.core.store import Store
from garmonia_demo.core.web import link
from garmonia_demo.telegram.transport import local_settings


def config_from_env(env):
    def number(key, default, minimum=1):
        value = int(env.get(key, default))
        if value < minimum:
            raise ValueError(f"Неверное значение {key}")
        return value

    def choices(key, default, allowed):
        value = env.get(key, default)
        if value not in allowed:
            raise ValueError(f"Неверное значение {key}")
        return value

    def numbers(key, default):
        values = sorted({int(part) for part in env.get(key, default).split(",")})
        if not values or values[0] <= 0:
            raise ValueError(f"Неверное значение {key}")
        return values

    reminders = numbers("PENDING_REMINDER_MINUTES", "30,120")
    deadline = number("PENDING_EXPIRE_MINUTES", 240)
    if deadline <= reminders[-1]:
        raise ValueError("Дедлайн должен быть позже последнего напоминания.")
    arrival = time.fromisoformat(env.get("COTTAGE_CHECK_IN", "16:00"))
    departure = time.fromisoformat(env.get("COTTAGE_CHECK_OUT", "12:00"))
    if any(value.tzinfo or value.second or value.microsecond for value in (arrival, departure)):
        raise ValueError("Укажите местное время заезда и выезда в формате ЧЧ:ММ.")
    return {
        "hold_ttl_minutes": number("HOLD_TTL_MINUTES", 10),
        "pending_reminder_minutes": reminders, "pending_expire_minutes": deadline,
        "pending_expire_action": choices("PENDING_EXPIRE_ACTION", "escalate", ("escalate", "auto_expire")),
        "same_date_replacement_policy": choices("SAME_DATE_REPLACEMENT_POLICY", "on_confirm",
                                               ("on_confirm", "on_form_submit")),
        "guest_reminder_hours": numbers("REMINDER_HOURS_BEFORE", "24,3"),
        "resources": {"bath": {"buffer_minutes": number("BATHHOUSE_BUFFER_MINUTES", 30, 0),
                               "first_slot": 20, "last_slot": 45},
                      "cottage": {"buffer_minutes": number("COTTAGE_BUFFER_MINUTES", 0, 0),
                                  "check_in": arrival.isoformat(timespec="minutes"),
                                  "check_out": departure.isoformat(timespec="minutes")}},
    }


def main():
    env, settings = local_settings(), Settings.from_env()
    store = Store(settings.database_url, settings.tenant_id)
    policy, rules = env["B2B_PRIVACY_POLICY_URL"], env["B2B_RULES_URL"]
    link(policy)
    link(rules)
    webhook = env.get("B2B_WEBHOOK_URL") or None
    if webhook:
        link(webhook)
    with store.connect() as db:
        db.execute("""
            INSERT INTO tenants(id,timezone,legal_name,inn,policy_version,privacy_policy_url,rules_url,
                 config_json,admin_chat_id,webhook_url,webhook_secret)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(id) DO UPDATE SET config_json=EXCLUDED.config_json,legal_name=EXCLUDED.legal_name,
                inn=EXCLUDED.inn,policy_version=EXCLUDED.policy_version,privacy_policy_url=EXCLUDED.privacy_policy_url,
                rules_url=EXCLUDED.rules_url,admin_chat_id=EXCLUDED.admin_chat_id,webhook_url=EXCLUDED.webhook_url,
                webhook_secret=EXCLUDED.webhook_secret
        """, (settings.tenant_id, Quotes().timezone.key, env["B2B_LEGAL_NAME"], env["B2B_INN"],
              env["B2B_POLICY_VERSION"], policy, rules, Jsonb(config_from_env(env)),
              int(env["B2B_ADMIN_CHAT_ID"]) if env.get("B2B_ADMIN_CHAT_ID") else None,
              webhook, env["B2B_WEBHOOK_SECRET"] if webhook else None))


if __name__ == "__main__":
    main()
