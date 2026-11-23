from dataclasses import dataclass, field
from urllib.parse import urlsplit

from garmonia_demo.telegram.transport import local_settings


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    tenant_id: str
    public_origin: str
    csrf_secret: str = field(repr=False)
    bot_token: str = field(default="", repr=False)
    tg_proxy_url: str | None = field(default=None, repr=False)
    admin_password: str = field(default="", repr=False)
    webhook_hosts: tuple[str, ...] = ()
    admin_allow_loopback_http: bool = False

    def __post_init__(self):
        url = urlsplit(self.public_origin)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.path or url.query or url.fragment):
            raise ValueError("B2B_PUBLIC_ORIGIN must be an HTTPS origin without a path")
        if len(self.csrf_secret.encode()) < 32:
            raise ValueError("B2B_CSRF_SECRET must contain at least 32 bytes")

    @classmethod
    def from_env(cls):
        env = local_settings()
        return cls(
            database_url=env["B2B_DATABASE_URL"], tenant_id=env["B2B_TENANT_ID"],
            public_origin=env["B2B_PUBLIC_ORIGIN"], csrf_secret=env["B2B_CSRF_SECRET"],
            bot_token=env.get("B2B_BOT_TOKEN", ""), tg_proxy_url=env.get("TG_PROXY_URL") or None,
            admin_password=env.get("B2B_ADMIN_PASSWORD", ""),
            admin_allow_loopback_http=env.get("B2B_ADMIN_ALLOW_LOOPBACK_HTTP") == "1",
            webhook_hosts=tuple(host.strip().lower() for host in env.get("B2B_WEBHOOK_HOSTS", "").split(",")
                                if host.strip()),
        )
