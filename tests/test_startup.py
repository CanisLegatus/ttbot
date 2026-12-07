import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
SECRET = "probe_secret_not_a_real_max_secret"


class StartupTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = directory / "test.db"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.env = dict(os.environ, MAX_BOT_TOKEN="not-a-live-token", ADMIN_IDS="1234",
                        MAX_WEBHOOK_SECRET=SECRET, GIVEAWAY_DB_PATH=str(self.db),
                        GIVEAWAY_TIMEZONE="Europe/Moscow", MAX_CHANNEL_IDS="",
                        MAX_COMMENTS_ENABLED="0", WEBHOOK_PORT=str(self.port),
                        PYTHONUTF8="1", DEV_TUNNEL="0")

    def start(self, *args):
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "bot.py"), *args], cwd=self.db.parent,
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace",
        )
        self.addCleanup(self.cleanup_process, process)
        return process

    @staticmethod
    def cleanup_process(process):
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)

    def post(self, secret):
        req = Request(f"http://127.0.0.1:{self.port}/webhook",
                      data=b'{"update_type":"bot_started"}',
                      headers={"X-Max-Bot-Api-Secret": secret})
        try:
            with urlopen(req, timeout=1) as response:
                return response.status
        except HTTPError as error:
            with error:
                return error.code

    def wait_for_http(self, process):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if process.poll() is not None:
                self.fail(process.communicate()[0])
            try:
                return self.post("incorrect")
            except (URLError, TimeoutError):
                time.sleep(0.1)
        self.fail("The webhook did not start")

    def test_one_command_serves_webhook_and_processes_event(self):
        process = self.start()
        self.assertEqual(self.wait_for_http(process), 403)
        self.assertEqual(self.post(SECRET), 200)
        self.assertEqual(self.post(SECRET), 200)
        deadline = time.monotonic() + 8
        rows = []
        while time.monotonic() < deadline:
            with closing(sqlite3.connect(self.db)) as conn:
                rows = conn.execute("SELECT status FROM inbox").fetchall()
            if rows == [("done",)]:
                break
            time.sleep(0.1)
        self.assertEqual(rows, [("done",)])

        # Old service command must still share the same lock as combined startup.
        second = self.start("worker")
        output, _ = second.communicate(timeout=8)
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("уже работает обработчик", output)

        # Windows terminate is a hard stop; test that even then it releases the lock.
        if os.name == "nt":
            process.terminate()
        else:
            process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=10)
        if os.name != "nt":
            self.assertEqual(process.returncode, 0, output)
        restarted = self.start()
        self.assertEqual(self.wait_for_http(restarted), 403)

    def test_legacy_migrate_and_status(self):
        migrate = self.start("migrate")
        output, _ = migrate.communicate(timeout=8)
        self.assertEqual(migrate.returncode, 0, output)
        status = self.start("status")
        output, _ = status.communicate(timeout=8)
        self.assertEqual(status.returncode, 0, output)
        self.assertIn('"inbox"', output)

    def test_invalid_port_fails_without_leaving_worker(self):
        self.env["WEBHOOK_PORT"] = "0"
        invalid = self.start()
        output, _ = invalid.communicate(timeout=8)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("WEBHOOK_PORT", output)
        self.env["WEBHOOK_PORT"] = str(self.port)
        self.assertEqual(self.wait_for_http(self.start()), 403)

    def test_tunnel_uses_separate_token_and_database(self):
        env = dict(self.env, DEV_TUNNEL="1", MAX_DEV_BOT_TOKEN="different-test-token",
                   GIVEAWAY_DEV_DB_PATH=str(self.db.with_name("dev.db")))
        checked = subprocess.run(
            [sys.executable, "-c",
             "from config import MAX_BOT_TOKEN, DB_PATH, validate_worker; "
             "validate_worker(); assert MAX_BOT_TOKEN == 'different-test-token'; "
             "assert DB_PATH.name == 'dev.db'"],
            cwd=ROOT, env=env, capture_output=True, timeout=8,
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)

        env["MAX_DEV_BOT_TOKEN"] = env["MAX_BOT_TOKEN"]
        refused = subprocess.run(
            [sys.executable, str(ROOT / "bot.py")],
            cwd=ROOT, env=env, capture_output=True, timeout=8,
        )
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(b"MAX_DEV_BOT_TOKEN", refused.stderr)
        self.assertFalse(self.db.with_name("dev.db").exists())

    def test_tunnel_mode_starts_local_receiver_before_registration(self):
        dev_db = self.db.with_name("dev.db")
        env = dict(self.env, DEV_TUNNEL="", MAX_WEBHOOK_URL="", MAX_DEV_BOT_TOKEN="different-test-token",
                   GIVEAWAY_DEV_DB_PATH=str(dev_db))
        script = """
import runpy
from contextlib import contextmanager
from urllib.error import HTTPError
from urllib.request import urlopen
from unittest.mock import Mock, patch

@contextmanager
def mock_tunnel(port, lock_path, stop):
    try:
        urlopen(f'http://127.0.0.1:{port}/webhook', timeout=2).close()
    except HTTPError as error:
        with error:
            assert error.code == 405, error
    else:
        raise AssertionError('Expected actual webhook receiver')
    yield Mock(poll=lambda: None)

with patch('dev_tunnel.dev_tunnel', mock_tunnel):
    runpy.run_path('bot.py', run_name='__main__')
"""
        process = subprocess.Popen(
            [sys.executable, "-c", script], cwd=ROOT, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
        )
        self.addCleanup(self.cleanup_process, process)
        self.assertEqual(self.wait_for_http(process), 403)
        self.assertEqual(self.post(SECRET), 200)
        deadline = time.monotonic() + 8
        rows = []
        while time.monotonic() < deadline:
            with closing(sqlite3.connect(dev_db)) as conn:
                rows = conn.execute("SELECT status FROM inbox").fetchall()
            if rows == [("done",)]:
                break
            time.sleep(0.1)
        self.assertEqual(rows, [("done",)])
        self.assertFalse(self.db.exists())
        if os.name != "nt":
            process.send_signal(signal.SIGTERM)
            stdout, _ = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, stdout)
