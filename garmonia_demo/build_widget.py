"""Embed the catalog and calculator and check Telegram payload budgets."""

import json
import zlib
import shutil
import subprocess
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from minify_html import minify

from garmonia_demo.domain.pricing import COTTAGE_PACKAGES, calculate, cottage_calendar, load_catalog, price_terms
from garmonia_demo.domain.visit import VISIT_LIMITS, VisitDraft


HERE = Path(__file__).resolve().parent
# Pack lowercase Cyrillic into one JSON byte per letter, escaping literal
# ASCII characters in the same range. The widget decodes only public copy.
COPY_ASCII_OFFSET = ord("а") - ord("@")
COPY_TRANSLATION = {
    **{code: chr(code - COPY_ASCII_OFFSET) for code in range(ord("а"), ord("я") + 1)},
    **{code: "~" + chr(code) for code in range(ord("@"), ord("_") + 1)},
    ord("~"): "~~",
}


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def pack_widget_copy(value):
    if isinstance(value, str):
        return value.translate(COPY_TRANSLATION)
    if isinstance(value, (list, tuple)):
        return [pack_widget_copy(item) for item in value]
    return value


def widget_terms(catalog):
    terms = price_terms(catalog)
    terms["cottage"] = {key: terms["cottage"][key] for key in ("rates", "dog_fee", "dog_deposit", "deposit")}
    terms["cottage"]["rates"] = [terms["cottage"]["rates"][key] for key in COTTAGE_PACKAGES]
    terms["labels"] = ["10:00–15:00", "15:00–23:00", "Выходной"]
    return terms


def widget_public_data(catalog=None):
    catalog = load_catalog() if catalog is None else catalog
    p = widget_terms(catalog)
    # Positional, versioned immutable data: no verbose keys or repeated prose.
    cottage = p["cottage"]
    # Schema 2 tuple: base, included, tubs, treatments, cottage, boundaries, discounts.
    # Cottage tuple: seasonal rates, dog fee, dog deposit, refundable deposit.
    packed = [p[k] for k in ("base", "included", "tub", "treatment")]
    packed += [[cottage[k] for k in ("rates", "dog_fee", "dog_deposit", "deposit")], p["boundaries"], p["discounts"]]
    copy = catalog["widget_copy"]
    labels = list(copy["x"])
    labels[2] = VISIT_LIMITS
    return {"p": packed, **{key: pack_widget_copy(value) for key, value in {**copy, "x": labels}.items()}}


def widget_chat_state(state, catalog):
    # The answer may carry richer pricing details. Chat state only needs
    # the fields used when the widget boots or receives a push.
    keys = ("u", "qr", "d", "full", "day",
            "horizon", "slots", "sent", "can_date")
    result = {key: state[key] for key in keys}
    result["ac"] = state.get("ac", 0)
    if "p" in state and state["p"] is not None:
        result["p"] = state["p"]
    return {**result, "l": "|".join(catalog["widget_labels"])}


def render_widget(template_name="widget/skeleton.html"):
    catalog = load_catalog()
    terms = price_terms(catalog)
    template = (HERE / template_name).read_text(encoding="utf-8")
    html = template
    if "/* CALCULATOR */" in html:
        html = html.replace("/* CALCULATOR */", (HERE / "widget/pricing.js").read_text(encoding="utf-8"))
    html = html.replace("/* PRICES */ null", compact(terms))
    html = "\n".join(line.strip() for line in html.splitlines() if line.strip())
    head, script = html.split("<script>", 1)
    script, tail = script.split("</script>", 1)
    node = shutil.which("node")
    minifier = HERE.parent / "node_modules/terser/bin/terser"
    if not node or not minifier.exists():
        raise RuntimeError("Build needs Node.js 24 and npm ci in the repository root")
    compiled = subprocess.run([node, str(minifier), "--compress", "passes=5,toplevel=true", "--mangle", "toplevel", "--format", "ascii_only=true"],
                              input=script, capture_output=True, text=True, encoding="utf-8", check=True).stdout.strip()
    style = re.search(r"(<style\b[^>]*>)([\s\S]*?)(</style>)", head, re.IGNORECASE)
    if style:
        css = re.sub(r"\s*([:{};,])\s*", r"\1", style[2]).replace(";}", "}")
        head = head[:style.start(2)] + css + head[style.end(2):]
    html = minify(head + "<script>" + compiled + "</script>" + tail, minify_css=True)
    raw = html.encode("utf-8")
    if re.search(r'\b(?:fetch|XMLHttpRequest|WebSocket|EventSource)\b|https?://|<(?:input|textarea|select|iframe)\b', html, re.I):
        raise ValueError("Widget contains a network resource or unsupported control")
    if '\0' in html:
        raise ValueError("Widget contains NUL")

    # Largest identifiers and representative payloads for the widget protocol.
    defaults = catalog["proposed_design_defaults"]
    selection = [2, 8, 3, 2, 8]
    state = {
        "s": 99, "v": 999999999, "u": 999999999, "qid": "9223372036854775807",
        "qr": 999999999, "ac": 999999999, "p": 14, "sel": selection, "exp": 9999999999, "status": "saved",
        "d": [2,99999,47,8,3,2,8,99999,99,30,7,2,1,8], "full": True, "sent": 9223372036854775807,
        "slots": "3" * (defaults["date_horizon_days"] + 1), "day": 99999, "horizon": defaults["date_horizon_days"],
        "price": "reprice_required", "can_date": False, "offer": 999999999,
        **calculate(terms, selection),
    }
    requests = {
        f"b5{operation}": len(f"b5{operation}ZZZZZZZZ|999999999|99999|47|8|3|2|8|99999|99|30|30174".encode())
        for operation in "RSDCHNP"
    }
    requests.update({
        f"b3{operation}": len(f"b3{operation}ZZZZZZZZ|999999999|99999|47|8|3|2|8|99999|99|30|7|2|1".encode())
        for operation in "RS"
    })
    sizes = {
        "html": len(raw),
        "zlib": len(zlib.compress(raw, 9)),
        "request_fixture": max(requests.values()),
        "answer_fixture": max(len(compact(reply).encode()) for reply in (
            {"ok": 1, "state": state, "sent": 9223372036854775807},
            {"ok": 0, "code": "conflict", "state": state},
        )),
        "chat_data_fixture": len(compact(widget_chat_state(state, catalog)).encode()),
        "public_data": len(compact(widget_public_data(catalog)).encode()),
    }
    limits = (32768, 4032, 58, 1024, 1024, 1024)
    for (name, size), limit in zip(sizes.items(), limits, strict=True):
        if size > limit:
            raise ValueError(f"{name} exceeds {limit} bytes: {size}")
    return html, {**sizes, "request_bytes": requests}


def main():
    html, sizes = render_widget()
    output = HERE / "var"
    output.mkdir(exist_ok=True)
    (output / "widget.html").write_text(html, encoding="utf-8", newline="\n")
    catalog = load_catalog()
    zone = ZoneInfo(catalog["timezone"])
    now = datetime.now(zone)
    today = now.date()
    horizon = catalog["proposed_design_defaults"]["date_horizon_days"]
    data = {"copy": widget_public_data(catalog), "terms": widget_terms(catalog), "horizon": horizon,
            "s": catalog["schema_version"], "v": catalog["price_version"], "l": catalog["widget_labels"],
            "d": VisitDraft.initial(now.timestamp(), zone).vector(),
            "day": (today - date(1970, 1, 1)).days, "slots": cottage_calendar(today, horizon)}
    (output / "widget-data.json").write_text(compact(data), encoding="utf-8")
    report = json.dumps(sizes, indent=2)
    (output / "widget-sizes.json").write_text(report + "\n", encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
