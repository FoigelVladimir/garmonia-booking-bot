import os
from pathlib import Path


class TelegramError(Exception):
    def __init__(self, message, *, definite=False, retry_after=None):
        super().__init__(message)
        self.definite = definite
        self.retry_after = retry_after


def local_settings():
    path = Path(__file__).resolve().parents[1] / ".env"
    config = path.read_text(encoding="utf-8-sig") if path.is_file() else ""
    values = dict(line.split("=", 1) for line in config.splitlines()
                  if "=" in line and not line.lstrip().startswith("#"))
    return {**{key.strip(): value.strip().strip("'\"") for key, value in values.items()}, **os.environ}
