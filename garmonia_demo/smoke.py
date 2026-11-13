"""Temporary private-chat check of the Telegram widget transport."""

import sys
import time

from garmonia_demo.build_widget import render_widget
from garmonia_demo.telegram.transport import TelegramError, telegram_client

UPDATES = ["message", "callback_query", "widget_query"]


def widget_html():
    html, sizes = render_widget("smoke_widget.html")
    print(f"HTML: {sizes['html']} raw bytes, {sizes['zlib']} compressed bytes", flush=True)
    return html


def handle(call, html, update, widgets):
    if query := update.get("widget_query"):
        chat = query.get("chat") or {}
        key = chat.get("id"), query.get("message_id")
        allowed = (chat.get("type") == "private" and key in widgets
                   and query["from"]["id"] == key[0] and query.get("data") == "check")
        started = time.monotonic()
        call("answerWidgetQuery", {
            "widget_query_id": query["id"], "data": "ok" if allowed else "expired",
        }, timeout=3)
        if allowed:
            print(f"Widget answer: {time.monotonic() - started:.2f} s after receipt", flush=True)
            call("editMessageWidgetData", {
                "chat_id": key[0], "message_id": key[1], "chat_data": "checked",
            })
            print("Widget state edit: accepted by Telegram", flush=True)
        return

    if callback := update.get("callback_query"):
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        if (callback.get("data") == "smoke_fallback" and chat.get("type") == "private"
                and callback["from"]["id"] == chat["id"]):
            call("answerCallbackQuery", {"callback_query_id": callback["id"]})
            call("sendMessage", {"chat_id": chat["id"], "text": "Обычная кнопка работает ✅"})
            print("Ordinary button: OK", flush=True)
        return

    message = update.get("message") or {}
    chat = message.get("chat") or {}
    command = (message.get("text") or "").split(maxsplit=1)
    if chat.get("type") != "private" or command != ["/start"]:
        return
    call("sendMessage", {
        "chat_id": chat["id"], "text": "Пар по плану · тест виджета",
        "reply_markup": {"inline_keyboard": [[{
            "text": "Проверить обычную кнопку", "callback_data": "smoke_fallback",
        }]]},
    })
    sent = call("sendWidget", {
        "chat_id": chat["id"], "html": html, "height": 250, "allow_queries": True,
        "chat_data": "waiting",
    })
    widgets.add((chat["id"], sent["message_id"]))
    print("Widget send: accepted by Telegram", flush=True)


def main():
    html = widget_html()
    if "--build-only" in sys.argv:
        return
    call = telegram_client()
    if call("getWebhookInfo").get("url"):
        raise TelegramError("Disable the existing webhook before running smoke")
    print("Listening as @" + call("getMe")["username"], flush=True)
    widgets = set()
    offset = None
    while True:
        payload = {"timeout": 10, "limit": 1, "allowed_updates": UPDATES}
        if offset is not None:
            payload["offset"] = offset
        try:
            updates = call("getUpdates", payload, timeout=15)
        except TelegramError as error:
            if str(error).endswith("HTTP 409"):
                raise
            print(error, flush=True)
            time.sleep(2)
            continue
        for update in updates:
            try:
                handle(call, html, update, widgets)
            except TelegramError as error:
                print(error, flush=True)
            offset = update["update_id"] + 1


if __name__ == "__main__":
    try:
        main()
    except (TelegramError, FileNotFoundError, ValueError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        pass
