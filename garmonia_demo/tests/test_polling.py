import json
import tempfile
import unittest
from pathlib import Path

from garmonia_demo.application.inquiries import Inquiries

from garmonia_demo.application.quotes import Quotes
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.storage.repository import Repository
from garmonia_demo.telegram.handlers import QuoteHandlers
from garmonia_demo.telegram.polling import Poller
from garmonia_demo.telegram.transport import TelegramError
from garmonia_demo.telegram.widget_adapter import WidgetAdapter


CHAT = {"id": 42, "type": "private"}
START = {"update_id": 100, "message": {"text": "/start", "chat": CHAT, "from": {"id": 42}}}


class PollingTests(unittest.TestCase):
    def test_rejected_widget_offers_reopen_once(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Repository(Path(directory) / "demo.sqlite3")
            quotes = Quotes()
            inquiries = Inquiries(quotes)
            handlers = QuoteHandlers(quotes, WidgetAdapter(quotes, "<html>", inquiries), inquiries)
            sent = []
            def call(method, payload, timeout):
                if method == "sendWidget":
                    raise TelegramError("sendWidget: HTTP 400", definite=True)
                sent.append(payload)
                return {"message_id": len(sent)}

            Poller(repo, call, handlers, lambda: 1794400000).process(0, START)
            worker = Worker(repo, call, lambda: 1794400000)
            while worker.send_one():
                pass
            self.assertEqual(len(sent), 2)
            button = sent[-1]["reply_markup"]["inline_keyboard"][0][0]
            self.assertEqual(button["callback_data"], "start_widget")

    def test_committed_update_releases_once_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "demo.sqlite3"
            repo = Repository(path)
            requests = []
            now = lambda: 1794400000

            def call(method, payload, timeout):
                requests.append((method, payload))
                if method == "sendMessage":
                    return {"message_id": len(requests)}
                if method == "getUpdates":
                    return []
                return True

            quotes = Quotes()
            inquiries = Inquiries(quotes)
            handler = QuoteHandlers(quotes, WidgetAdapter(quotes, "<html>", inquiries), inquiries)
            poller = Poller(repo, call, handler, now)

            def crash_after_commit(_):
                raise RuntimeError("simulated process exit before checkpoint")

            poller.finish = crash_after_commit
            with self.assertRaisesRegex(RuntimeError, "before checkpoint"):
                poller.process(0, START)
            self.assertFalse(Worker(repo, call, now).send_one())
            self.assertEqual(requests, [])

            repo = Repository(path)
            poller = Poller(repo, call, handler, now)
            worker = Worker(repo, call, now)
            poller.recover()
            poller.process(0, START)
            self.assertTrue(worker.send_one())
            self.assertTrue(worker.send_one())
            self.assertFalse(worker.send_one())
            self.assertEqual([method for method, _ in requests], ["sendMessage", "sendWidget"])
            poller.poll()
            self.assertEqual(requests[-1][1]["offset"], 101)
