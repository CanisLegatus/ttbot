import io
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import dev_tunnel

URL = "https://river-copper-field.trycloudflare.com/webhook"
FOREIGN = "https://example.org/webhook"
STATE_BOT = dev_tunnel.hashlib.sha256(dev_tunnel.MAX_BOT_TOKEN.encode()).hexdigest()


class TunnelTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.lock = directory / "demo.worker.lock"
        self.state = self.lock.with_suffix(".dev-webhook.json")
        self.stop = threading.Event()

    def test_banner_accepts_only_cloudflared_host(self):
        pipe = io.StringIO(
            "https://river.trycloudflare.com.evil.example\n"
            "2026-01-01 INF | https://river-copper-field.trycloudflare.com |\n"
        )
        output = queue.Queue()
        dev_tunnel.read_origin(pipe, output)
        self.assertEqual(output.get_nowait() + "/webhook", URL)
        self.assertTrue(output.empty())

    def test_refuses_foreign_subscription_without_starting_child(self):
        with patch("dev_tunnel.shutil.which", return_value="cloudflared"), \
             patch("dev_tunnel.subscriptions", return_value={FOREIGN}), \
             patch("dev_tunnel.subprocess.Popen") as popen:
            with self.assertRaisesRegex(RuntimeError, "другой вебхук"):
                with dev_tunnel.dev_tunnel(8080, self.lock, self.stop):
                    self.fail("Foreign subscription was ignored")
            popen.assert_not_called()

    def test_registers_public_url_and_removes_only_its_own(self):
        process = Mock(stdout=io.StringIO())
        process.poll.return_value = None
        with patch("dev_tunnel.shutil.which", return_value="cloudflared"), \
             patch("dev_tunnel.subprocess.Popen", return_value=process) as popen, \
             patch("dev_tunnel.wait_origin", return_value=URL.removesuffix("/webhook")), \
             patch("dev_tunnel.wait_ready") as ready, \
             patch("dev_tunnel.subscriptions", side_effect=[set(), set(), {URL, FOREIGN}]), \
             patch("service.register_webhook") as register, \
             patch("dev_tunnel.remove_subscription") as remove, \
             patch.dict("os.environ", {"MAX_DEV_BOT_TOKEN": "should-not-be-passed"}):
            with dev_tunnel.dev_tunnel(8080, self.lock, self.stop):
                register.assert_called_once_with(URL)
                ready.assert_called_once_with(URL, process, self.stop)
                self.assertTrue(self.state.exists())
            remove.assert_called_once_with(URL)
            self.assertFalse(self.state.exists())
            self.assertNotIn("MAX_DEV_BOT_TOKEN", popen.call_args.kwargs["env"])
            process.terminate.assert_called_once()

    def test_reclaims_own_url_after_unclean_exit(self):
        dev_tunnel.save_owned(self.state, STATE_BOT, URL)
        with patch("dev_tunnel.subscriptions", return_value={URL}), \
             patch("dev_tunnel.max_api.request", return_value={"success": True}) as api:
            dev_tunnel.clean_previous(self.state, STATE_BOT)
            self.assertEqual(api.call_args_list, [call("DELETE", "/subscriptions", params={"url": URL})])

    def test_failed_registration_does_not_leave_tunnel_running(self):
        process = Mock(stdout=io.StringIO())
        process.poll.return_value = None
        with patch("dev_tunnel.shutil.which", return_value="cloudflared"), \
             patch("dev_tunnel.subprocess.Popen", return_value=process), \
             patch("dev_tunnel.wait_origin", return_value=URL.removesuffix("/webhook")), \
             patch("dev_tunnel.wait_ready"), \
             patch("dev_tunnel.subscriptions", side_effect=[set(), set(), set()]), \
             patch("service.register_webhook", side_effect=RuntimeError("test failure")):
            with self.assertRaisesRegex(RuntimeError, "test failure"):
                with dev_tunnel.dev_tunnel(8080, self.lock, self.stop):
                    self.fail("Failed registration was ignored")
            process.terminate.assert_called_once()
            self.assertTrue(self.state.exists())  # ambiguous POST can be recovered next time
