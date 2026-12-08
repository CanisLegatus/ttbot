import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import service

ROOT = Path(__file__).resolve().parents[1]
URL = "https://example.org/webhook"


class AutoStartupTest(unittest.TestCase):
    def test_address_selects_server_and_absence_selects_tunnel(self):
        env = dict(os.environ, MAX_BOT_TOKEN="test-only", ADMIN_IDS="123", DEV_TUNNEL="")
        env.pop("MAX_DEV_BOT_TOKEN", None)
        for url, mode in ((URL, "False test-only"), ("", "True test-only")):
            with self.subTest(url=url):
                result = subprocess.run(
                    [sys.executable, "-c", "from config import *; print(DEV_POLLING, MAX_BOT_TOKEN)"],
                    cwd=ROOT, env=dict(env, MAX_WEBHOOK_URL=url), capture_output=True,
                    text=True, timeout=8, check=True,
                )
                self.assertEqual(result.stdout.strip(), mode)

    def test_fixed_address_registers_only_if_needed(self):
        for active, calls in (({}, 1), ({URL: None}, 0)):
            with patch("max_api.subscriptions", return_value=active), patch("service.register_webhook") as register:
                service.ensure_fixed_webhook(URL)
                self.assertEqual(register.call_count, calls)
        with patch("max_api.subscriptions", return_value={"https://other.example/webhook": None}), \
             patch("service.register_webhook") as register:
            with self.assertRaisesRegex(RuntimeError, "Подписки не изменены"):
                service.ensure_fixed_webhook(URL)
            register.assert_not_called()

    def test_existing_webhook_without_buttons_warns_without_reregistering(self):
        with patch("max_api.subscriptions", return_value={URL: ["bot_started", "message_created"]}), \
             patch("service.register_webhook") as register, self.assertLogs("service", "WARNING") as logs:
            service.ensure_fixed_webhook(URL)
        self.assertIn("не подписан на message_callback", logs.output[0])
        register.assert_not_called()

    def test_fixed_address_does_not_invent_new_secret(self):
        env = dict(os.environ, MAX_WEBHOOK_URL=URL, MAX_WEBHOOK_SECRET="", DEV_TUNNEL="")
        result = subprocess.run(
            [sys.executable, "-c", "from config import validate_webhook; validate_webhook()"],
            cwd=ROOT, env=env, capture_output=True, timeout=8,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"MAX_WEBHOOK_SECRET", result.stderr)
