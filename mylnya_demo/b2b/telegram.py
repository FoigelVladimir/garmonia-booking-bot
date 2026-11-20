"""The Telegram adapter uses only the allowlisted operational fields of a booking."""
import asyncio
import logging
from uuid import UUID
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .domain import Occupied, Request, Stale
from .settings import Settings
from .store import Store
from .widget import limited, native_html, public_data

LOGGER = logging.getLogger(__name__)


def new_bot(settings):
    return Bot(settings.bot_token, session=AiohttpSession(proxy=settings.tg_proxy_url))


def markup(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[list(row) for row in rows])


def booking_messages(tenant, booking):
    zone = ZoneInfo(tenant["timezone"])
    start, end = booking["start_at"].astimezone(zone), booking["end_at"].astimezone(zone)
    resource = booking["resource_name"]
    number = booking["public_number"]
    total = booking["total_amount"]
    hours = int((booking["end_at"] - booking["start_at"]).total_seconds() // 3600)
    options = ", ".join(f'{item["name"]} × {item["quantity"]}' for item in booking["options_json"]) or "—"
    admin = (f'Новая заявка #{number}\nЗал: {resource} ({booking["format_name"]})\n'
             f'Дата и время: {start:%d.%m.%Y}, {start:%H:%M}–{end:%H:%M} ({hours} ч)\n'
             f'Гостей: {booking["guests_count"]}\nОпции: {options}\n'
             f'Предварительная сумма: {total} ₽\n'
             f'Предоплата {booking["prepay_amount"]} ₽ согласуется с администратором.')
    guest = (f'Заявка #{number} принята. Визит ещё ожидает подтверждения.\n'
             f'{start:%d.%m.%Y} к {start:%H:%M}, зал «{resource}», {hours} ч, {booking["guests_count"]} гостей.\n'
             f'Предварительная сумма: {total} ₽. Администратор свяжется с вами для подтверждения деталей.')
    return admin, guest


async def safe_send(bot, chat, text, **kwargs):
    try:
        await bot.send_message(chat, text, **kwargs)
        return True
    except (TelegramAPIError, OSError, TimeoutError):
        LOGGER.warning("Telegram message delivery failed")
        return False


async def notify_confirmed(bot, origin, tenant, booking):
    admin, guest = booking_messages(tenant, booking)
    booking_id = booking["id"]
    jobs = [safe_send(bot, booking["telegram_id"], guest)]
    if tenant["admin_chat_id"]:
        buttons = markup(
            (InlineKeyboardButton(text="Подтвердить", callback_data=f"adm:confirm:{booking_id}"),
             InlineKeyboardButton(text="Отклонить", callback_data=f"adm:cancel:{booking_id}")),
            (InlineKeyboardButton(text="Открыть контакты в CRM", url=f"{origin}/admin/bookings/{booking_id}"),),
        )
        jobs.append(safe_send(bot, tenant["admin_chat_id"], admin, reply_markup=buttons))
    await asyncio.gather(*jobs)


async def send_widget(bot, chat_id, tenant, window):
    await bot.send_widget(chat_id=chat_id, html=native_html(), allow_queries=True,
                          public_data=public_data(tenant["config_json"]), chat_data=limited(window),
                          caption="Калькулятор визита")


async def handle_widget(bot, store, origin, query):
    chat = query.chat
    if (not chat or chat.type != "private" or chat.id != query.from_user.id
            or not query.message_id or query.type.type != "data"):
        await bot.answer_widget_query(query.id, data=limited({"message": "Откройте калькулятор в чате с ботом."}))
        return
    chat_id = chat.id
    try:
        request = Request.parse(query.data)
        if request.resource is not None:
            token = await asyncio.to_thread(store.hold, chat_id, request)
            await bot.answer_widget_query(query.id, data=limited({"message": "Ссылка на подтверждение в чате."}))
            await safe_send(bot, chat_id, "Время зарезервировано на 10 минут. Укажите контакты на сайте.",
                            reply_markup=markup((InlineKeyboardButton(
                                text="Подтвердить и указать контакты", url=f"{origin}/confirm/{token}"),)))
            return
        tenant, window = await asyncio.to_thread(store.widget_data, request)
        if request.version != tenant["config_version"]:
            raise Stale
        # The answer lets this renderer display the snapshot immediately.
        await bot.answer_widget_query(query.id, data=limited({"window": window}))
        await bot.edit_message_widget_data(chat_id=chat_id, message_id=query.message_id, chat_data=limited(window))
    except Stale:
        message = "Расписание или цены обновились, отправляю актуальную форму."
        await bot.answer_widget_query(query.id, data=limited({"message": message, "stale": True}))
        tenant, window = await asyncio.to_thread(store.widget_data)
        await send_widget(bot, chat_id, tenant, window)
    except Occupied:
        try:
            _, window = await asyncio.to_thread(store.widget_data, request)
        except Stale:
            await bot.answer_widget_query(query.id, data=limited({"message": "Расписание обновилось.", "stale": True}))
            tenant, window = await asyncio.to_thread(store.widget_data)
            await send_widget(bot, chat_id, tenant, window)
            return
        await bot.answer_widget_query(query.id, data=limited({"message": "Это время только что заняли.", "window": window}))
        await bot.edit_message_widget_data(chat_id=chat_id, message_id=query.message_id, chat_data=limited(window))
    except ValueError:
        await bot.answer_widget_query(query.id, data=limited({"message": "Проверьте параметры бронирования."}))


def router_for(store, origin):
    router = Router()
    widget_locks = [asyncio.Lock() for _ in range(128)]

    @router.message(CommandStart())
    async def start(message, bot):
        if message.chat.type == "private":
            tenant, window = await asyncio.to_thread(store.widget_data)
            await send_widget(bot, message.chat.id, tenant, window)

    @router.widget_query()
    async def widget(query, bot):
        async with widget_locks[query.from_user.id % len(widget_locks)]:
            await handle_widget(bot, store, origin, query)

    @router.callback_query(lambda query: (query.data or "").startswith("adm:"))
    async def admin(query, bot):
        data = query.data.split(":")
        if len(data) != 3 or data[1] not in ("confirm", "cancel") or not query.message:
            await query.answer("Действие недоступно.")
            return
        try:
            booking_id = UUID(data[2])
        except ValueError:
            await query.answer("Действие недоступно.")
            return
        if query.message.chat.type != "private" or query.message.chat.id != query.from_user.id:
            await query.answer("Действие доступно в личном чате администратора.")
            return
        status = "confirmed" if data[1] == "confirm" else "cancelled"
        row = await asyncio.to_thread(store.change_status, query.from_user.id, booking_id, status)
        if not row:
            await query.answer("Действие недоступно или заявка уже обработана.")
            return
        outcome = "подтверждена" if status == "confirmed" else "отменена"
        await query.answer(f"Заявка {outcome}.")
        await safe_send(bot, row["telegram_id"], f'Заявка #{row["public_number"]} {outcome}.')

    return router


async def main():
    settings = Settings.from_env()
    store = Store(settings.database_url, settings.tenant_id)
    dispatcher = Dispatcher()
    dispatcher.include_router(router_for(store, settings.public_origin))
    async with new_bot(settings) as bot:
        await dispatcher.start_polling(bot, close_bot_session=False)


if __name__ == "__main__":
    asyncio.run(main())
