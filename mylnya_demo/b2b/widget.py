"""Native widget assets and the Telegram size limits."""
import re
import zlib
from functools import lru_cache
from pathlib import Path

from .domain import WINDOW, compact, venue_config


def limited(value, size=1024):
    data = compact(value)
    if len(data.encode()) > size:
        raise ValueError("Telegram widget data exceeds its byte limit")
    return data


@lru_cache(maxsize=1)
def native_html():
    html = Path(__file__).with_name("widget.html").read_text()
    raw = html.encode()
    if len(raw) > 32768 or len(zlib.compress(raw, 9)) > 4096:
        raise ValueError("Telegram widget HTML exceeds its byte limit")
    if re.search(r'fetch\s*\(|XMLHttpRequest|WebSocket|https?://|<(?:link|img)\b|<script\b[^>]+src\s*=', html, re.I):
        raise ValueError("Telegram widget attempts to access network resources")
    return html


def public_data(config):
    resources = [[r["name"], *r["rates"], r.get("daytime", 0), r["format"], r.get("disabled_options", [])]
                 for r in config["resources"]]
    return limited([
        resources, config["options"], config["min_duration"], config["max_duration"], config["max_guests"],
        config.get("option_requires", {}), config["gift_thresholds"], config["birthday_min"],
        config["birthday_percent"], config["accessibility_percent"],
    ])


def browser_preview(day):
    """Inject a sample Telegram bridge for the loopback preview only."""
    config = venue_config()
    masks = {str(index): ["00f0", "0030"] + ["0000"] * (WINDOW - 2)
             for index in range(len(config["resources"]))}
    window = {"v": 1, "tz": "Asia/Omsk", "d0": day.isoformat(), "h0": config["h0"], "hc": config["hc"], "m": masks}
    bridge = f"""<script>
window.TelegramWidget={{
  chatData:{compact(limited(window))},
  publicData:{compact(public_data(config))},
  ready(){{}},
  onEvent(){{}},
  request(payload){{
    const [action,,day]=payload.split("|");
    const response=action==="s"
      ? {{window:{{...JSON.parse(this.chatData),d0:"20"+day.slice(0,2)+"-"+day.slice(2,4)+"-"+day.slice(4)}}}}
      : {{message:"Запрос сформирован. В предпросмотре бронь не создаётся."}};
    return Promise.resolve({{result:JSON.stringify(response)}});
  }}
}};
</script>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  html{{background:#efe5d5}}
  body{{box-sizing:border-box;max-width:460px;margin:24px auto;min-height:360px;border-radius:24px;
    border:1px solid #fff;box-shadow:0 12px 36px #1d3b2b18}}
  .preview-note{{color:#485b4d;margin:0 0 14px}}
  @media(max-width:480px){{body{{margin:0 auto;border-radius:0}}}}
</style>"""
    html = native_html().replace("<script>", bridge + "<script>", 1)
    return html.replace('<div id="app">', '<small class="preview-note">Предпросмотр с тестовыми слотами</small><div id="app">', 1)
