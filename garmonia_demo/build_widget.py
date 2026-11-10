"""Embed the catalog and calculator and check Telegram payload budgets."""

import json
import zlib
from datetime import date, datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from rjsmin import jsmin

from garmonia_demo.domain.pricing import COTTAGE_PACKAGES, calculate, cottage_calendar, load_catalog, price_terms


HERE = Path(__file__).resolve().parent


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def widget_terms(catalog):
    terms = price_terms(catalog)
    terms["cottage"] = {key: terms["cottage"][key] for key in ("rates", "dog_fee", "dog_deposit", "deposit")}
    terms["cottage"]["rates"] = [terms["cottage"]["rates"][key] for key in COTTAGE_PACKAGES]
    terms["labels"] = ["10:00–15:00", "15:00–23:00", "Выходной"]
    return terms


def widget_public_data():
    return [
        "Именинник предъявляет документ. Проверку согласует менеджер. Скидка только на аренду бани.",
        "Заезд с 16:00. Выезд до 12:00. Ранний заезд и поздний выезд согласует менеджер.",
        "Скидка за проживание снята при удалении коттеджа.",
        "Здравствуйте! Выберите услуги и желаемое время. Менеджер подтвердит стоимость и доступность.",
        "за гостя по прайсу, начисление уточняется",
        "Заезд или выезд вне стандартных часов",
        "Предоплата за коттедж",
        "Скидка от 3 суток снята: нужно не менее трёх ночей.",
        "Известная стоимость", "Предварительный итог", "уточнит менеджер",
        "Предоплата за баню",
    ]


def render_widget(template_name="widget/skeleton.html"):
    catalog = load_catalog()
    terms = price_terms(catalog)
    template = (HERE / template_name).read_text(encoding="utf-8")
    html = template
    html = "\n".join(line.strip() for line in html.splitlines() if line.strip())
    head, script = html.split("<script>", 1)
    script, tail = script.split("</script>", 1)
    html = head + "<script>" + jsmin(script) + "</script>" + tail
    raw = html.encode("utf-8")

    # Largest identifiers and representative payloads for the widget protocol.
    defaults = catalog["proposed_design_defaults"]
    selection = [2, 8, 3, 2, 8]
    state = {
        "s": 99, "v": 999999999, "u": 999999999, "qid": "9223372036854775807",
        "qr": 999999999, "sel": selection, "exp": 9999999999, "status": "saved",
        "terms": widget_terms(catalog), "slots": "3" * (defaults["date_horizon_days"] + 1), "day": 99999, "horizon": defaults["date_horizon_days"],
        "price": "reprice_required", "can_date": False, "offer": 999999999,
        **calculate(terms, selection),
    }
    sizes = {
        "html": len(raw),
        "zlib": len(zlib.compress(raw, 9)),
        "request_fixture": max(len(request.encode()) for request in (
            defaults["maximum_client_request_example"],
            "b2SZZZZZZZZ|999999999|99999|47|8|3|2|8|99999|99|30|7|2|1",
        )),
        "answer_fixture": max(len(compact(reply).encode()) for reply in (
            {"ok": 1, "state": state, "sent": 9223372036854775807},
            {"ok": 0, "code": "conflict", "state": state},
        )),
        "chat_data_fixture": len(compact(state).encode()),
        "public_data": len(compact(widget_public_data()).encode()),
    }
    limits = (32768, 4096, 64, 1024, 1024, 1024)
    for (name, size), limit in zip(sizes.items(), limits, strict=True):
        if size > limit:
            raise ValueError(f"{name} exceeds {limit} bytes: {size}")
    return html, sizes


def main():
    html, sizes = render_widget()
    output = HERE / "var"
    output.mkdir(exist_ok=True)
    (output / "widget.html").write_text(html, encoding="utf-8", newline="\n")
    catalog = load_catalog()
    today = datetime.now(ZoneInfo(catalog["timezone"])).date()
    horizon = catalog["proposed_design_defaults"]["date_horizon_days"]
    data = {"copy": widget_public_data(), "terms": widget_terms(catalog), "horizon": horizon,
            "day": (today - date(1970, 1, 1)).days, "slots": cottage_calendar(today, horizon)}
    (output / "widget-data.json").write_text(compact(data), encoding="utf-8")
    report = json.dumps(sizes, indent=2)
    (output / "widget-sizes.json").write_text(report + "\n", encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
