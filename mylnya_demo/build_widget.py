"""Build the exact widget HTML served by the simulator."""

import re
import shutil
import subprocess
import zlib
from pathlib import Path

from minify_html import minify

from garmonia_demo.build_widget import compact, pack_widget_copy
from mylnya_demo.pricing import (
    ADVANCE, BIRTHDAY_MIN_HOURS, DAYTIME_RATE, GIFT_THRESHOLDS, HALLS, ITEMS, MODES, PREPARATIONS, RATES,
)

HERE = Path(__file__).resolve().parent
WIDGET_COPY = [
    "Мыльня-Купальня", "Правила бани", "Назад", "Визит", "Дополнения", "Расчёт",
    "🔥 Дровяная парная", "🌊 Бассейн +30°", "🍖 Мангал", "Зал уточнит администратор",
    "Пар и веники", "Мангал", "Текстиль", "Лёгкий пар", "Мягкий жар", "Плотный пар", "Крупный лист",
    "Подготовим к приезду", "🌿 Травяной чай включён", "Ваши подарки и экономия",
    "Комплекс открыт ежедневно с 10:00 до 02:00 по Омску.",
    "До 15 взрослых. Дети младше 10 лет посещают бесплатно.",
    "Отмена возможна за 48 часов до визита или раньше.",
    "Скидка ко дню рождения действует при бронировании от 3 часов. При продлении скидка не действует.",
    "Скидка 15% для гостей с инвалидностью. Условия уточнит администратор.",
    "Дневной тариф с акцией не суммируется", "До 6 гостей в дневном окне — 1 500 ₽/ч",
    "Продолжите запись в чате.", "Запрос не отправлен. Попробуйте ещё раз.",
    "Сохранить и отправить заявку",
]


def widget_copy():
    return pack_widget_copy(WIDGET_COPY)


def widget_state(state):
    data = {**state, "copy": widget_copy()}
    if len(compact(data).encode()) > 1024:
        raise ValueError("Widget chat_data exceeds 1024 bytes")
    return data


def public_data():
    data = compact([HALLS, MODES, ITEMS, PREPARATIONS, RATES, DAYTIME_RATE, ADVANCE,
                    GIFT_THRESHOLDS, BIRTHDAY_MIN_HOURS])
    if len(data.encode()) > 1024:
        raise ValueError("Widget public_data exceeds 1024 bytes")
    return data


def build():
    template = (HERE / "widget.html").read_text(encoding="utf-8")
    head, script = template.split("<script>", 1)
    script = script.removesuffix("</script>\n")
    node = shutil.which("node")
    terser = HERE.parent / "node_modules/terser/bin/terser"
    if not node or not terser.is_file():
        raise RuntimeError("Установите Node.js и выполните npm ci.")
    script = subprocess.run(
        [node, str(terser), "--compress", "passes=3,toplevel=true", "--mangle", "toplevel"],
        input=script, encoding="utf-8", capture_output=True, check=True,
    ).stdout.strip()
    html = minify(head + "<script>" + script + "</script>", minify_css=True)
    raw = html.encode()
    sizes = {"raw": len(raw), "zlib": len(zlib.compress(raw, 9))}
    if re.search(r"innerHTML|outerHTML|insertAdjacentHTML|fetch\b|XMLHttpRequest|WebSocket|https?://|·|\x00", html):
        raise ValueError("Widget uses unsupported DOM or network features")
    if sizes["raw"] > 32768 or sizes["zlib"] > 4096:
        raise ValueError(f"Widget exceeds Telegram limits: {sizes}")
    return html, sizes


if __name__ == "__main__":
    print(build()[1])
