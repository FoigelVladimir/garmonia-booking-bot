import json
import os
import re
import urllib.error
import urllib.request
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


def telegram_client(token=None):
    if token is None:
        token = local_settings().get("BOT_TOKEN", "")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise TelegramError("Invalid BOT_TOKEN")

    def call(method, payload=None, timeout=5):
        clean_payload = {k: v for k, v in (payload or {}).items() if v is not None}
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/{method}",
            data=json.dumps(clean_payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                retry_after = None
                detail = ""
                if error.code == 429 or method == "sendWidget" and error.code == 400:
                    try:
                        body = json.load(error)
                        if error.code == 429:
                            retry_after = int(body.get("parameters", {}).get("retry_after", 0))
                        else:
                            description = body.get("description", "")
                            if isinstance(description, str):
                                # Keep the API diagnostic code without echoing request content.
                                code = re.search(r"\b(?:INPUT_MEDIA_WIDGET|WIDGET)_[A-Z_]+\b", description)
                                if code:
                                    detail = f" ({code[0]})"
                                elif description.casefold() in ("bad request: chat not found", "bad request: method not found"):
                                    detail = f" ({description})"
                    except (AttributeError, ValueError, TypeError, OSError):
                        pass
            raise TelegramError(f"{method}: HTTP {error.code}{detail}", definite=400 <= error.code < 500,
                                retry_after=retry_after) from None
        except (OSError, ValueError):
            raise TelegramError(f"{method}: transport error") from None
        if not result.get("ok"):
            raise TelegramError(f"{method}: API rejected request")
        return result["result"]

    return call
