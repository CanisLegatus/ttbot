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

    def test_failed_process_reports_diagnostics_without_secrets_or_registration(self):
        process = Mock(stdout=io.StringIO("ERR could not resolve api.trycloudflare.com token=private-bot-token\n"))
        process.poll.return_value = 1
        with patch("dev_tunnel.shutil.which", return_value="cloudflared"), \
             patch("dev_tunnel.subprocess.Popen", return_value=process), \
             patch("dev_tunnel.subscriptions", return_value={}), \
             patch("dev_tunnel.MAX_BOT_TOKEN", "private-bot-token"), \
             patch("service.register_webhook") as register:
            with self.assertRaises(dev_tunnel.TunnelStartupError) as error:
                with dev_tunnel.dev_tunnel(8080, self.lock, self.stop):
                    self.fail("Exited child was treated as ready")
        self.assertIn("код выхода 1", str(error.exception))
        self.assertIn("could not resolve api.trycloudflare.com", str(error.exception))
        self.assertNotIn("private-bot-token", str(error.exception))
        register.assert_not_called()

    def test_refuses_foreign_subscription_without_starting_child(self):
        with patch("dev_tunnel.shutil.which", return_value="cloudflared"), \
             patch("dev_tunnel.subscriptions", return_value={FOREIGN: None}), \
             patch("dev_tunnel.sys.stdin.isatty", return_value=False), \
             patch("dev_tunnel.subprocess.Popen") as popen:
            with self.assertRaisesRegex(SystemExit, "из терминала"):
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
             patch("dev_tunnel.subscriptions", side_effect=[{}, {}, {URL: None, FOREIGN: None}]), \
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
        with patch("dev_tunnel.subscriptions", return_value={URL: None}), \
             patch("dev_tunnel.max_api.request", return_value={"success": True}) as api:
            dev_tunnel.prepare_switch(self.state, STATE_BOT)
            self.assertEqual(api.call_args_list, [call("DELETE", "/subscriptions", params={"url": URL})])

    def test_failed_registration_does_not_leave_tunnel_running(self):
        process = Mock(stdout=io.StringIO())
        process.poll.return_value = None
        with patch("dev_tunnel.shutil.which", return_value="cloudflared"), \
             patch("dev_tunnel.subprocess.Popen", return_value=process), \
             patch("dev_tunnel.wait_origin", return_value=URL.removesuffix("/webhook")), \
             patch("dev_tunnel.wait_ready"), \
             patch("dev_tunnel.subscriptions", side_effect=[{}, {}, {}]), \
             patch("service.register_webhook", side_effect=RuntimeError("test failure")):
            with self.assertRaisesRegex(RuntimeError, "test failure"):
                with dev_tunnel.dev_tunnel(8080, self.lock, self.stop):
                    self.fail("Failed registration was ignored")
            process.terminate.assert_called_once()
            self.assertTrue(self.state.exists())  # ambiguous POST can be recovered next time

    def test_enter_leaves_existing_webhook_unchanged(self):
        with patch("dev_tunnel.shutil.which", return_value="cloudflared"), \
             patch("dev_tunnel.subscriptions", return_value={FOREIGN: None}), \
             patch("dev_tunnel.sys.stdin.isatty", return_value=True), \
             patch("dev_tunnel.sys.stderr.isatty", return_value=True), \
             patch("builtins.input", return_value="") as prompt, \
             patch("dev_tunnel.subprocess.Popen") as popen, \
             patch("dev_tunnel.remove_subscription") as remove:
            with self.assertRaisesRegex(SystemExit, "без изменений"):
                with dev_tunnel.dev_tunnel(8080, self.lock, self.stop):
                    self.fail("Default answer must not start a tunnel")
            self.assertIn(FOREIGN, prompt.call_args.args[0])
            popen.assert_not_called()
            remove.assert_not_called()

    def test_confirmed_switch_restores_original_events_and_secret(self):
        process = Mock(stdout=io.StringIO())
        process.poll.return_value = None
        old = {FOREIGN: ["bot_started"]}
        calls = Mock()
        calls.api.return_value = {"success": True}
        with patch("dev_tunnel.shutil.which", return_value="cloudflared"), \
             patch("dev_tunnel.subprocess.Popen", return_value=process), \
             patch("dev_tunnel.wait_origin", return_value=URL.removesuffix("/webhook")), \
             patch("dev_tunnel.wait_ready", calls.ready), \
             patch("dev_tunnel.subscriptions", side_effect=[old, old, {URL: None}]), \
             patch("dev_tunnel.sys.stdin.isatty", return_value=True), \
             patch("dev_tunnel.sys.stderr.isatty", return_value=True), \
             patch("builtins.input", return_value="секрет"), \
             patch("dev_tunnel.getpass.getpass", return_value="previous_secret"), \
             patch("service.register_webhook", calls.register), \
             patch("dev_tunnel.max_api.request", calls.api):
            with dev_tunnel.dev_tunnel(8080, self.lock, self.stop):
                self.assertNotIn("previous_secret", self.state.read_text())
            self.assertEqual(calls.mock_calls, [
                call.ready(URL, process, self.stop),
                call.api("DELETE", "/subscriptions", params={"url": FOREIGN}),
                call.register(URL),
                call.api("DELETE", "/subscriptions", params={"url": URL}),
                call.api("POST", "/subscriptions",
                         body={"url": FOREIGN, "secret": "previous_secret", "update_types": ["bot_started"]}),
            ])
            self.assertFalse(self.state.exists())

    def test_registration_failure_rolls_back_old_hook(self):
        process = Mock(stdout=io.StringIO())
        process.poll.return_value = None
        old = {FOREIGN: None}
        with patch("dev_tunnel.shutil.which", return_value="cloudflared"), \
             patch("dev_tunnel.subprocess.Popen", return_value=process), \
             patch("dev_tunnel.wait_origin", return_value=URL.removesuffix("/webhook")), \
             patch("dev_tunnel.wait_ready"), \
             patch("dev_tunnel.subscriptions", side_effect=[old, old, {}]), \
             patch("dev_tunnel.ask_for_previous_secret", return_value="previous_secret"), \
             patch("service.register_webhook", side_effect=RuntimeError("test failure")), \
             patch("dev_tunnel.max_api.request", return_value={"success": True}) as api:
            with self.assertRaisesRegex(RuntimeError, "test failure"):
                with dev_tunnel.dev_tunnel(8080, self.lock, self.stop):
                    self.fail("Failed to register")
            self.assertEqual(api.call_args_list, [
                call("DELETE", "/subscriptions", params={"url": FOREIGN}),
                call("POST", "/subscriptions", body={"url": FOREIGN, "secret": "previous_secret"}),
            ])
            self.assertFalse(self.state.exists())

    def test_restart_prompts_to_restore_interrupted_switch(self):
        dev_tunnel.save_owned(self.state, STATE_BOT, URL, (FOREIGN, ["bot_started"]))
        with patch("dev_tunnel.subscriptions", return_value={URL: None}), \
             patch("dev_tunnel.ask_for_previous_secret", return_value="previous_secret") as ask, \
             patch("dev_tunnel.max_api.request", return_value={"success": True}) as api:
            with self.assertRaisesRegex(SystemExit, "восстановлена"):
                dev_tunnel.prepare_switch(self.state, STATE_BOT)
            ask.assert_called_once_with(FOREIGN, recovering=True)
            self.assertEqual(api.call_args_list, [
                call("DELETE", "/subscriptions", params={"url": URL}),
                call("POST", "/subscriptions",
                     body={"url": FOREIGN, "secret": "previous_secret", "update_types": ["bot_started"]}),
            ])
            self.assertFalse(self.state.exists())

    def test_remote_change_during_startup_does_not_replace_subscription(self):
        process = Mock(stdout=io.StringIO())
        process.poll.return_value = None
        with patch("dev_tunnel.shutil.which", return_value="cloudflared"), \
             patch("dev_tunnel.subprocess.Popen", return_value=process), \
             patch("dev_tunnel.wait_origin", return_value=URL.removesuffix("/webhook")), \
             patch("dev_tunnel.wait_ready"), \
             patch("dev_tunnel.subscriptions", side_effect=[{FOREIGN: None}, {"https://changed.example": None}]), \
             patch("dev_tunnel.ask_for_previous_secret", return_value="previous_secret"), \
             patch("service.register_webhook") as register, \
             patch("dev_tunnel.remove_subscription") as remove:
            with self.assertRaisesRegex(RuntimeError, "подписки MAX изменились"):
                with dev_tunnel.dev_tunnel(8080, self.lock, self.stop):
                    self.fail("Concurrent edit was ignored")
            register.assert_not_called()
            remove.assert_not_called()
            self.assertFalse(self.state.exists())
            process.terminate.assert_called_once()
