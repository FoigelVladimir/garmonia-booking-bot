"""Revoke every admin session for the configured tenant."""
from garmonia_demo.core.settings import Settings
from garmonia_demo.core.store import Store


def main():
    settings = Settings.from_env()
    store = Store(settings.database_url, settings.tenant_id)
    store.get_tenant()
    print(f"Отозвано сессий: {store.revoke_all_admin_sessions()}")


if __name__ == "__main__":
    main()
