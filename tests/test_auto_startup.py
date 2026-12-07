import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import dev_tunnel
import service
import tunnel_binary

ROOT = Path(__file__).resolve().parents[1]
URL = "https://example.org/webhook"


class AutoStartupTest(unittest.TestCase):
    def test_address_selects_server_and_absence_selects_tunnel(self):
        env = dict(os.environ, MAX_BOT_TOKEN="test-only", ADMIN_IDS="123", DEV_TUNNEL="")
        env.pop("MAX_DEV_BOT_TOKEN", None)
        for url, mode in ((URL, "False test-only"), ("", "True test-only")):
            with self.subTest(url=url):
                result = subprocess.run(
                    [sys.executable, "-c", "from config import *; print(DEV_TUNNEL, MAX_BOT_TOKEN)"],
                    cwd=ROOT, env=dict(env, MAX_WEBHOOK_URL=url), capture_output=True,
                    text=True, timeout=8, check=True,
                )
                self.assertEqual(result.stdout.strip(), mode)

    def test_fixed_address_registers_only_if_needed(self):
        for active, calls in (({}, 1), ({URL: None}, 0)):
            with patch("dev_tunnel.subscriptions", return_value=active), patch("service.register_webhook") as register:
                service.ensure_fixed_webhook(URL)
                self.assertEqual(register.call_count, calls)
        with patch("dev_tunnel.subscriptions", return_value={"https://other.example/webhook": None}), \
             patch("service.register_webhook") as register:
            with self.assertRaisesRegex(RuntimeError, "Подписки не изменены"):
                service.ensure_fixed_webhook(URL)
            register.assert_not_called()

    def test_binary_verification_cache_and_corrupt_download(self):
        data = b"official test bytes"
        expected = hashlib.sha256(data).hexdigest()
        response = Mock()
        response.iter_content.side_effect = lambda **_: iter([data])
        context = MagicMock()
        context.__enter__.return_value = response
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(tunnel_binary, "ROOT", Path(folder)), \
             patch.object(tunnel_binary, "_ASSETS", {("Linux", "amd64"): ("cloudflared", expected)}), \
             patch("tunnel_binary.platform.system", return_value="Linux"), \
             patch("tunnel_binary.platform.machine", return_value="x86_64"), \
             patch("tunnel_binary.requests.get", return_value=context) as get:
            found = Path(tunnel_binary.bundled_cloudflared())
            self.assertEqual(found.read_bytes(), data)
            self.assertEqual(Path(tunnel_binary.bundled_cloudflared()), found)
            get.assert_called_once()
            found.unlink()
            response.iter_content.side_effect = lambda **_: iter([b"corrupt"])
            with self.assertRaisesRegex(RuntimeError, "Контрольная сумма"):
                tunnel_binary.bundled_cloudflared()
            self.assertFalse(found.exists())


    def test_confirm_reuses_configured_secret_without_second_prompt(self):
        for configured in ("", "existing_secret"):
            with patch.dict(os.environ, {"MAX_PREVIOUS_WEBHOOK_SECRET": configured}), \
                 patch.object(dev_tunnel, "WEBHOOK_SECRET", "same_secret"), \
                 patch("dev_tunnel.sys.stdin.isatty", return_value=True), \
                 patch("dev_tunnel.sys.stderr.isatty", return_value=True), \
                 patch("builtins.input", return_value="да"), \
                 patch("dev_tunnel.getpass.getpass") as ask:
                self.assertEqual(dev_tunnel.ask_for_previous_secret(URL), configured or "same_secret")
                ask.assert_not_called()
