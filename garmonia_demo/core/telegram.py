"""Isolated Bot API transport and contact-free booking notifications."""
import asyncio
import logging

from aiogram import Bot, methods
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramConflictError, TelegramForbiddenError, TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from garmonia_demo.telegram.transport import TelegramError

LOGGER = logging.getLogger(__name__)


def new_bot(settings):
    return Bot(settings.bot_token, session=AiohttpSession(proxy=settings.tg_proxy_url))


def markup(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[list(row) for row in rows])


def booking_actions(origin, booking):
    booking_id = booking["id"]
    actions = [InlineKeyboardButton(text="Отклонить", callback_data=f"pg:reject:{booking_id}")]
    if booking["resources"]:
        actions.insert(0, InlineKeyboardButton(text="Подтвердить", callback_data=f"pg:confirm:{booking_id}"))
    return markup(actions, (InlineKeyboardButton(text="Открыть контакты", url=f"{origin}/admin/bookings/{booking_id}"),))


async def safe_send(bot, chat, text, **kwargs):
    try:
        await bot.send_message(chat, text, **kwargs)
        return True
    except (TelegramAPIError, OSError, TimeoutError):
        LOGGER.warning("Telegram delivery failed")
        return False


async def notify_confirmed(bot, origin, tenant, booking):
    number = booking["public_number"]
    text = f"Заявка №{number} получена. Администратор проверит время и подтвердит условия."
    await safe_send(bot, booking["telegram_id"], text)
    if tenant["admin_chat_id"]:
        attention = "\n⚠️ Есть пометка в CRM" if booking.get("crm_attention") else ""
        await safe_send(bot, tenant["admin_chat_id"], f"Новая заявка №{number}{attention}\n{booking['summary']}",
                        reply_markup=booking_actions(origin, booking))


def transport(settings, store, *, bot_factory=None):
    async def send(method, payload, timeout):
        async with (bot_factory or new_bot)(settings) as bot:
            if method == "sendBookingForm":
                actor = payload["chat_id"]
                token, row = await asyncio.to_thread(store.issue_link, actor, payload["booking_id"])
                if not token:
                    return {}
                method = "sendMessage"
                label = "Заполнить форму"
                prefix = ("Время временно зарезервировано." if row["status"] == "held"
                          else "Заявка отправляется на проверку. Время пока не забронировано.")
                payload = {"chat_id": actor, "text": prefix + "\n" + row["summary"],
                           "reply_markup": markup((InlineKeyboardButton(
                               text=label, url=f"{settings.public_origin}/confirm/{token}"),))}
            cls = getattr(methods, method[0].upper() + method[1:])
            value = await bot(cls(**payload), request_timeout=timeout)
            if isinstance(value, list):
                return [item.model_dump(mode="json", by_alias=True, exclude_none=True) for item in value]
            if hasattr(value, "model_dump"):
                return value.model_dump(mode="json", by_alias=True, exclude_none=True)
            return value

    def call(method, payload=None, timeout=5):
        try:
            return asyncio.run(send(method, payload or {}, timeout))
        except TelegramRetryAfter as error:
            raise TelegramError(f"{method}: HTTP 429", definite=True, retry_after=error.retry_after) from None
        except TelegramConflictError:
            raise TelegramError(f"{method}: HTTP 409", definite=True) from None
        except (TelegramBadRequest, TelegramForbiddenError):
            raise TelegramError(f"{method}: Telegram rejected the request", definite=True) from None
        except (TelegramAPIError, OSError, TimeoutError, ValueError):
            raise TelegramError(f"{method}: transport error") from None

    return call
