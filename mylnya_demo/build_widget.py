"""Build the Telegram widget and the browser preview presentation."""

import re
import shutil
import subprocess
import zlib
from pathlib import Path

from minify_html import minify

from garmonia_demo.build_widget import compact, pack_widget_copy
from mylnya_demo.pricing import (
    ADVANCE, BIRTHDAY_CONFIRMATION, BIRTHDAY_MIN_HOURS, DAYTIME_RATE, GIFT_THRESHOLDS,
    HALLS, ITEMS, MODES, PREPARATIONS, RATES,
)

HERE = Path(__file__).resolve().parent
WIDGET_COPY = [
    "Мыльня-Купальня", "Визит", "Расчёт", "Зал уточнит администратор",
    "Пар", "Мангал", "Текстиль", "🌿 Травяной чай в подарок", "Подарки для вас",
    "Мои заявки", "Запрос не отправлен. Попробуйте ещё раз.",
    "В честь дня рождения −10%", "Место, в котором можно выдохнуть", "Дневной тариф 1 500 ₽/ч",
    "Предоплата для брони ", " + паспорт именинника",
    "4+1: час в подарок", "На основном тарифе",
    "Баня до 6 гостей, Пн–Чт 11:00–16:00",
    "−15% гостям с инвалидностью", "Уточнит администратор.",
    "Дети до 10 лет бесплатно", "Отмена за 48 часов до визита или раньше",
    "От 3 ч. Без скидки на продление.", "8+2: два часа в подарок",
    "Выбрать", "Выбрано", "Не действует с дневным тарифом.", "Забронировать визит →",
    "Банные опции", "Бесплатная подготовка", "Ваш отдых",
    "Аренда со скидкой", "Аренда", "Беседка (без топки)", "Опции беседки",
    "Дата заезда", "Время начала", "Часов отдыха", "Гостей (до 15)",
    "Вс Пн Вт Ср Чт Пт Сб", "Отправляем…", "День рождения −10%", BIRTHDAY_CONFIRMATION,
    "Опции", "Акции", "Сохранить", "Текст для друзей", "Правила",
    "Любая", "Беседка", "Баня", "Время", "Гостей", "Час в подарок", "2 часа в подарок",
    "🍃︎", "🔥︎", "▤", "✧ ", "✓ ", "−", "₽", "≈ ", " (на ", "Акция ", "🎁 ", "←", "→",
]


def widget_copy():
    return "|".join(pack_widget_copy(WIDGET_COPY[:36]))


def widget_state(state):
    data = {**state, "copy": widget_copy()}
    if len(compact(data).encode()) > 1024:
        raise ValueError("Widget chat_data exceeds 1024 bytes")
    return data


def public_data():
    # Pack the entire catalog so the widget can decode it before parsing.
    data = pack_widget_copy(compact([HALLS, MODES, ITEMS, PREPARATIONS, RATES, DAYTIME_RATE, ADVANCE,
                                    GIFT_THRESHOLDS, BIRTHDAY_MIN_HOURS, "|".join(WIDGET_COPY[36:])]))
    if len(data.encode()) > 1024:
        raise ValueError("Widget public_data exceeds 1024 bytes")
    return data


def compile_widget(*, preview=False):
    template = (HERE / "widget.html").read_text(encoding="utf-8")
    head, script = template.split("<script>", 1)
    script = script.removesuffix("</script>\n")
    if preview:
        before_items, native_items = script.split("/* NATIVE_RECEIPT_ITEMS */", 1)
        _, after_items = native_items.split("/* END_NATIVE_RECEIPT_ITEMS */", 1)
        script = before_items + "renderReceiptItems(ticket, entries);" + after_items
        before_discounts, native_discounts = script.split("/* NATIVE_RECEIPT_DISCOUNTS */", 1)
        _, after_discounts = native_discounts.split("/* END_NATIVE_RECEIPT_DISCOUNTS */", 1)
        script = before_discounts + "renderReceiptDiscounts(gifts, bonuses, state[19] & 4);" + after_discounts
        script = script.replace("/* PREVIEW_RECEIPT_LAYOUT */", "layoutReceipt(footer, cost);", 1)
        script = script.replace("/* PREVIEW_OFFERS_LAYOUT */", "layoutOffers(parent, cost);", 1)
        script = script.replace("/* PREVIEW_POLISH_LAYOUT */", "polishPreviewLayout();", 1)
        script = "\n".join([
            (HERE / "preview-polish.js").read_text(encoding="utf-8"),
            (HERE / "preview-offers.js").read_text(encoding="utf-8"),
            (HERE / "preview-receipt.js").read_text(encoding="utf-8"),
            script,
        ])
    node = shutil.which("node")
    terser = HERE.parent / "node_modules/terser/bin/terser"
    if not node or not terser.is_file():
        raise RuntimeError("Установите Node.js и выполните npm ci.")
    # Keep statements separate for zlib and mangle only the internal calculation result.
    script = subprocess.run(
        [node, str(terser), "--compress", "passes=3,toplevel=true,sequences=false", "--mangle", "toplevel",
         "--mangle-props", "regex=/^(daily|rent|gifts|free|birthday|total)$/", "--format", "ascii_only=true"],
        input=script, encoding="utf-8", capture_output=True, check=True,
    ).stdout.strip()
    return minify(head + "<script>" + script + "</script>", minify_css=True)


def build():
    html = compile_widget()
    raw = html.encode()
    sizes = {"raw": len(raw), "zlib": len(zlib.compress(raw, 9))}
    if re.search(r"innerHTML|outerHTML|insertAdjacentHTML|fetch\b|XMLHttpRequest|WebSocket|https?://|·|\x00", html):
        raise ValueError("Widget uses unsupported DOM or network features")
    if sizes["raw"] > 32768 or sizes["zlib"] > 4096:
        raise ValueError(f"Widget exceeds Telegram limits: {sizes}")
    return html, sizes


if __name__ == "__main__":
    print(build()[1])
