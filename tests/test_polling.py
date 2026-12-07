import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import database
from polling import Poller


class PollingTest(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = path / "test.db"
        self.enterContext(patch.object(database, "DB_NAME", self.db))
        database.init_db()
        self.status = self.enterContext(patch("polling.subscriptions", return_value={}))
        self.api = self.enterContext(patch("polling.max_api.request"))

    def test_existing_webhook_is_left_unchanged(self):
        self.status.return_value = {"https://example.org/webhook": None}
        with self.assertRaisesRegex(SystemExit, "Подписки не изменены"):
            Poller()
        self.api.assert_not_called()

    def test_marker_and_updates_commit_together_and_resume(self):
        update = {"update_type": "message_callback",
                  "callback": {"callback_id": "id", "payload": "join_giveaway:1"}}
        self.api.side_effect = [
            {"marker": 7, "updates": [update]},
            {"marker": 8, "updates": [update]},
        ]
        self.assertTrue(Poller().poll_once())
        self.assertTrue(Poller().poll_once())
        self.assertNotIn("marker", self.api.call_args_list[0].kwargs["params"])
        self.assertEqual(self.api.call_args_list[1].kwargs["params"]["marker"], 7)
        with database.get_connection() as conn:
            self.assertEqual(conn.execute("SELECT lane FROM inbox").fetchall()[0][0], "join")
            self.assertEqual(conn.execute("SELECT count(*) FROM inbox").fetchone()[0], 1)
        self.assertEqual(Poller().marker, 8)

    def test_storage_failure_leaves_cursor_to_retry(self):
        update = {"update_type": "bot_started", "user": {"user_id": 123}}
        self.api.return_value = {"marker": 7, "updates": [update, update]}
        poller = Poller()
        from webhook import persist_update

        def fail_second(conn, event):
            if conn.execute("SELECT count(*) FROM inbox").fetchone()[0]:
                raise sqlite3.OperationalError("simulated write failure")
            persist_update(conn, event)

        with patch("polling.persist_update", side_effect=fail_second), self.assertRaises(sqlite3.OperationalError):
            poller.poll_once()
        self.assertIsNone(poller.marker)
        with database.get_connection() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM inbox").fetchone()[0], 0)
        self.assertIsNone(Poller().marker)

    def test_bare_start_processes_polled_event_without_a_webhook(self):
        script = """
import runpy, time
from unittest.mock import patch
from threading import Event
import database
import polling

def run(self, stop):
    self.poll_once()
    for _ in range(35):
        with database.get_connection() as conn:
            rows = conn.execute('SELECT status FROM inbox').fetchall()
        if rows and rows[0][0] == 'done':
            return
        time.sleep(0.1)
    raise AssertionError('The normal worker did not handle the polled event')

with patch('polling.subscriptions', return_value={}), \\
     patch('polling.max_api.request', return_value={'updates': [{'update_type':'bot_started'}], 'marker': 1}), \\
     patch.object(polling.Poller, 'run', run), \\
     patch('runtime.webhook_server', side_effect=AssertionError('unexpected webhook')):
    runpy.run_path('bot.py', run_name='__main__')
"""
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1],
            env=dict(os.environ, MAX_BOT_TOKEN="fake", MAX_DEV_BOT_TOKEN="", ADMIN_IDS="123",
                     MAX_WEBHOOK_URL="", MAX_WEBHOOK_SECRET="", MAX_DEV_TRANSPORT="", DEV_TUNNEL="1",
                     GIVEAWAY_DEV_DB_PATH=str(self.db)),
            capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
