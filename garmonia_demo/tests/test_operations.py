import io
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from garmonia_demo import app, smoke
from garmonia_demo.build_widget import render_widget
from garmonia_demo.delivery.worker import Worker
from garmonia_demo.storage.repository import Repository
from garmonia_demo.telegram.transport import TelegramError
from garmonia_demo.telegram.widget_adapter import queue


ROOT = Path(app.__file__).resolve().parent.parent


class SmokeBuildTests(unittest.TestCase):
    def test_smoke_template_builds_and_runs_its_calculator_and_button(self):
        html, sizes = render_widget('smoke_widget.html')
        self.assertLessEqual(sizes['zlib'], 4032)
        runner = r'''
const {runInNewContext}=require('node:vm');
const elements=new Map();
const document={getElementById(id){if(!elements.has(id))elements.set(id,{});return elements.get(id)}};
let ready=false;
const window={TelegramWidget:{chatData:'waiting',onEvent(){},ready(){ready=true},request(){return Promise.resolve({result:'ok'})}}};
const html=JSON.parse(require('fs').readFileSync(0,'utf8'));
runInNewContext(html.match(/<script>([\s\S]*?)<\/script>/)[1],{document,window});
if(!ready || !/^\d+ ₽$/.test(elements.get('total').textContent))throw Error('Smoke calculator did not render');
elements.get('check').onclick();
Promise.resolve().then(()=>{
if(elements.get('answer').textContent!=='Ответ получен ✅' || elements.get('check').disabled)throw Error('Smoke request failed');
process.stdout.write('ready, calculation, request: OK');
});
'''
        result = subprocess.run(['node', '-e', runner], input=json.dumps(html), capture_output=True,
                                text=True, encoding='utf-8', timeout=15, cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('calculation, request: OK', result.stdout)

    def test_template_without_style_still_builds(self):
        with tempfile.TemporaryDirectory() as folder:
            template = Path(folder) / 'unstyled.html'
            template.write_text('<html><head></head><body><p id="p"></p><script>document.getElementById("p").textContent="ok";</script></body></html>', encoding='utf-8')
            html, sizes = render_widget(str(template))
        self.assertIn('ok', html)
        self.assertLessEqual(sizes['zlib'], 4032)

    def test_build_only_cli_does_not_need_a_token(self):
        result = subprocess.run([sys.executable, '-m', 'garmonia_demo.smoke', '--build-only'],
                                env={**os.environ, 'BOT_TOKEN': ''}, capture_output=True,
                                text=True, encoding='utf-8', timeout=20, cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('compressed bytes', result.stdout)

    def test_build_only_does_not_create_transport(self):
        with patch.object(sys, 'argv', ['smoke', '--build-only']), patch.object(smoke, 'widget_html'), patch.object(smoke, 'telegram_client') as client:
            smoke.main()
        client.assert_not_called()


class LoggingTests(unittest.TestCase):
    def test_stdout_records_have_iso_timestamp_level_and_flush(self):
        class Stream(io.StringIO):
            flush_count = 0
            def flush(self):
                self.flush_count += 1
                super().flush()
        stream = Stream()
        with patch.object(logging, 'basicConfig') as config, patch.object(sys, 'stdout', stream):
            app.configure_logging()
        handler = config.call_args.kwargs['handlers'][0]
        self.assertIs(handler.stream, stream)
        logger = logging.Logger('operations.test')
        logger.addHandler(handler)
        for level in (logging.INFO, logging.WARNING, logging.ERROR):
            logger.log(level, 'Проверка')
        lines = stream.getvalue().splitlines()
        self.assertEqual(len(lines), 3)
        for line, level in zip(lines, ('INFO', 'WARNING', 'ERROR')):
            timestamp, rest = line.split(' ', 1)
            parsed = datetime.fromisoformat(timestamp)
            self.assertIsNotNone(parsed.utcoffset())
            self.assertEqual(parsed.utcoffset().total_seconds(), 0)
            self.assertIn(f'[{level}] operations.test: Проверка', rest)
        self.assertGreaterEqual(stream.flush_count, 3)


class GracefulShutdownTests(unittest.TestCase):
    def test_real_signal_handlers_set_stop_and_restore_previous_handlers(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                stop = threading.Event()
                previous = {item: signal.getsignal(item) for item in (signal.SIGTERM, signal.SIGINT)}
                with self.assertLogs(app.LOGGER, level='INFO') as logs, app.shutdown_signals(stop):
                    self.assertTrue(callable(signal.getsignal(signum)))
                    signal.raise_signal(signum)
                    self.assertTrue(stop.is_set())
                self.assertTrue(any(signal.Signals(signum).name in message for message in logs.output))
                self.assertEqual({item: signal.getsignal(item) for item in previous}, previous)

    def test_sigterm_waits_for_active_delivery_without_orphaned_in_flight_job(self):
        for uncertain in (False, True):
            with self.subTest(uncertain=uncertain), tempfile.TemporaryDirectory() as folder:
                repo = Repository(Path(folder) / 'db.sqlite3')
                with repo.write() as db:
                    job_id = queue(db, 0, 1, 'sendMessage', {'chat_id': 42, 'text': 'test'}, None)
                    db.execute('UPDATE delivery_jobs SET released=1 WHERE id=?', (job_id,))
                entered, finish, stop = threading.Event(), threading.Event(), threading.Event()
                def call(*args, **kwargs):
                    entered.set()
                    if not finish.wait(5):
                        raise RuntimeError('Test did not release delivery')
                    if uncertain:
                        raise TelegramError('sendMessage: transport error')
                    return {'message_id': 123}
                worker = Worker(repo, call, lambda: 1794500000)
                thread = threading.Thread(target=app.run_worker, args=(worker, stop), kwargs={'purge': False})
                poller = Mock()
                def poll():
                    try:
                        self.assertTrue(entered.wait(5))
                        signal.raise_signal(signal.SIGTERM)
                        self.assertTrue(stop.is_set())
                    finally:
                        finish.set()
                poller.poll.side_effect = poll
                with self.assertLogs(app.LOGGER, level='INFO') as logs:
                    app.run_service(poller, [thread], stop)
                self.assertFalse(thread.is_alive())
                self.assertTrue(any('Graceful shutdown complete' in line for line in logs.output))
                poller.poll.assert_called_once()
                with repo.connect() as db:
                    status = db.execute('SELECT status FROM delivery_jobs WHERE id=?', (job_id,)).fetchone()[0]
                    self.assertEqual(status, 'delivery_uncertain' if uncertain else 'sent')
                    self.assertEqual(db.execute("SELECT count(*) FROM delivery_jobs WHERE status='in_flight'").fetchone()[0], 0)

    def test_sigint_during_recovery_prevents_new_poll(self):
        stop = threading.Event()
        poller = Mock()
        poller.recover.side_effect = lambda: signal.raise_signal(signal.SIGINT)
        thread = threading.Thread(target=stop.wait)
        app.run_service(poller, [thread], stop)
        self.assertTrue(stop.is_set())
        self.assertFalse(thread.is_alive())
        poller.poll.assert_not_called()

    def test_retry_wait_is_interruptible(self):
        stop = threading.Event()
        poller = Mock()
        poller.poll.side_effect = TelegramError('getUpdates: transport error')
        def wait(timeout):
            stop.set()
            return True
        with patch.object(stop, 'wait', side_effect=wait) as waiting:
            app.run_service(poller, [], stop)
        waiting.assert_called_once_with(1)
        poller.poll.assert_called_once()

    def test_partial_thread_start_failure_still_joins_started_worker(self):
        stop = threading.Event()
        first, failed = Mock(), Mock()
        failed.start.side_effect = RuntimeError('start failed')
        before = signal.getsignal(signal.SIGTERM)
        with self.assertRaisesRegex(RuntimeError, 'start failed'):
            app.run_service(Mock(), [first, failed], stop)
        self.assertTrue(stop.is_set())
        first.join.assert_called_once()
        failed.join.assert_not_called()
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)
