import tempfile
import unittest
from pathlib import Path

from garmonia_demo.application.inquiries import Inquiries
from garmonia_demo.application.quotes import Quotes
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.storage.repository import Repository
from garmonia_demo.telegram.entry import setup_profile
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.telegram.polling import Poller
from garmonia_demo.telegram.widget_adapter import WidgetAdapter


class ChatWidgetTests(unittest.TestCase):
    def test_profile_setup_registers_commands_and_description(self):
        requests = []

        def call(method, payload):
            requests.append((method, payload))

        setup_profile(call)
        self.assertEqual([method for method, _ in requests], [
            "setMyCommands", "setChatMenuButton", "setMyDescription", "setMyShortDescription",
        ])
        self.assertEqual(requests[0][1]["commands"], [
            {"command": "start", "description": "🔥 Открыть калькулятор отдыха"},
            {"command": "my", "description": "📋 Мои заявки и статус брони"},
            {"command": "rules", "description": "📜 Правила отдыха"},
        ])
        self.assertEqual(requests[1][1]["menu_button"]["type"], "commands")

    def test_start_and_calculator_button_remove_old_keyboard_before_widget(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Repository(Path(directory) / "demo.sqlite3")
            quotes = Quotes()
            calls = []
            now = lambda: 1794400000

            def call(method, payload, timeout):
                calls.append((method, payload))
                return {"message_id": len(calls)}

            inquiries = Inquiries(quotes)
            widget = WidgetAdapter(quotes, "<html>", inquiries)
            poller = Poller(repo, call, QuoteHandlers(quotes, widget, inquiries, bot_username="GarmoniaBot"), now)
            worker = Worker(repo, call, now)
            for update_id, (text, chat) in enumerate((
                ("/start@GarmoniaBot welcome", {"id": -42, "type": "group"}),
                ("/start@GarmoniaBot welcome", {"id": 42, "type": "private"}),
                ("🔥 Калькулятор", {"id": 42, "type": "private"}),
            ), 1):
                poller.process(0, {"update_id": update_id, "message": {
                    "chat": chat, "from": {"id": 42}, "text": text,
                }})
            while worker.send_one():
                pass
            self.assertEqual([method for method, _ in calls], ["sendMessage", "sendWidget"] * 2)
            for _, welcome in calls[::2]:
                self.assertEqual(welcome["text"], (
                    "🌲 Гармония · баня и коттедж\n"
                    "🧖‍♂️ Баня и 🏡 коттедж. Выберите дату, часы и дополнения в конструкторе ниже, "
                    "чтобы увидеть расчёт стоимости и отправить заявку. ✨"
                ))
                self.assertEqual(welcome["entities"], [
                    {"type": "bold", "offset": 0, "length": len("🌲 Гармония · баня и коттедж".encode("utf-16-le")) // 2},
                ])
                self.assertEqual(welcome["reply_markup"], {"remove_keyboard": True})
