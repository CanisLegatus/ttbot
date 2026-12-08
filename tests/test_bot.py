import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import requests

import bot
import database
import max_api
import service
import webhook

ADMIN = 1234
USER = 2345
CHANNEL = "-999"


def callback(key, payload, user=ADMIN, chat_type="dialog", chat_id=1, mid="mid.menu"):
    return {
        "update_type": "message_callback",
        "callback": {"callback_id": key, "user": {"user_id": user, "first_name": "Тест"}, "payload": payload},
        "message": {
            "recipient": {"chat_type": chat_type, "chat_id": chat_id, "user_id": user},
            "body": {"mid": mid},
        },
    }


class BotTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(database, "DB_NAME", Path(directory) / "test.db"))
        self.enterContext(patch.object(bot, "ADMIN_IDS", {str(ADMIN)}))
        self.enterContext(patch.object(service, "ADMIN_IDS", {str(ADMIN)}))
        self.enterContext(patch.object(bot, "CHANNEL_IDS", frozenset()))
        self.enterContext(patch.object(webhook, "WEBHOOK_SECRET", "example-secret"))
        database.init_db()

    def rows(self, sql, params=()):
        with database.get_connection() as conn:
            return [tuple(row) for row in conn.execute(sql, params)]

    def giveaway(self, status="open", end_at=None):
        if end_at is None:
            end_at = bot.now() + 3600
        with database.get_connection(write=True) as conn:
            return conn.execute("""
                INSERT INTO giveaways (title,text,chat_id,end_at,active,status,post_id,owner_id)
                VALUES ('Example','Announcement',?,?,?,?,?,?)
            """, (CHANNEL, end_at, status == "open", status,
                  "mid.post" if status == "open" else None, str(ADMIN))).lastrowid

    def request(self, update, secret="example-secret"):
        raw = json.dumps(update).encode()
        status = []
        webhook.application(
            {"PATH_INFO": "/webhook", "REQUEST_METHOD": "POST", "CONTENT_LENGTH": str(len(raw)),
             "HTTP_X_MAX_BOT_API_SECRET": secret, "wsgi.input": io.BytesIO(raw)},
            lambda code, headers: status.append(code),
        )
        return status[0]

    def process(self, update, lane="admin"):
        webhook.accept_update(update)
        self.assertTrue(service.next_event(lane))

    def start_panel(self, user=ADMIN):
        self.process({"update_type": "bot_started", "chat_id": 1, "user": {"user_id": user}})
        with patch.object(max_api, "request", return_value={"message": {"body": {"mid": "mid.menu"}}}):
            self.assertTrue(service.next_panel())
        return self.rows("SELECT revision FROM panels WHERE user_id=?", (str(user),))[0][0]

    def tap(self, key, action, revision=None):
        if revision is None:
            revision = self.rows("SELECT revision FROM panels WHERE user_id=?", (str(ADMIN),))[0][0]
        return callback(key, f"ui:{revision}:{action}")

    def allow_panel_delivery(self):
        with database.get_connection(write=True) as conn:
            conn.execute("UPDATE panels SET edited_at=0, next_attempt=0")

    def test_private_button_uses_remembered_chat_if_recipient_user_missing(self):
        revision = self.start_panel(USER)
        update = callback("tickets", f"ui:{revision}:participant_home", USER)
        del update["message"]["recipient"]["user_id"]
        wrong = callback("wrong-chat", f"ui:{revision}:participant_home", USER, chat_id=999)
        del wrong["message"]["recipient"]["user_id"]
        self.process(wrong)
        self.assertEqual(self.rows("SELECT revision FROM panels"), [(revision,)])
        self.process(update)
        self.assertNotEqual(self.rows("SELECT revision FROM panels"), [(revision,)])

    def test_webhook_authentication_deduplication_and_retry(self):
        self.start_panel()
        update = self.tap("event", "create_giveaway")
        self.assertEqual(self.request(update, "wrong"), "403 Forbidden")
        self.assertEqual(self.request(update), "200 OK")
        self.assertEqual(self.request(update), "200 OK")
        self.assertEqual(self.rows("SELECT status FROM inbox WHERE event_key LIKE 'message_callback:%'"), [("pending",)])
        with patch.object(bot, "handle_update", side_effect=RuntimeError):
            self.assertTrue(service.next_event("admin"))
        self.assertEqual(self.rows("SELECT attempts,status FROM inbox WHERE event_key LIKE 'message_callback:%'"), [(1, "pending")])
        with database.get_connection(write=True) as conn:
            conn.execute("UPDATE inbox SET next_attempt=0")
        self.assertTrue(service.next_event("admin"))
        self.assertFalse(service.next_event("admin"))
        self.assertEqual(self.rows("SELECT status,body FROM inbox WHERE event_key LIKE 'message_callback:%'"), [("done", None)])
        self.assertEqual(self.rows("SELECT step FROM drafts"), [("title",)])
        self.assertEqual(self.rows("SELECT mid,callback_id FROM panels"), [("mid.menu", "event")])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM outbox"), [(0,)])

    def test_stale_button_and_non_dialog_admin_are_rejected(self):
        webhook.accept_update(callback("group", "create_giveaway", chat_type="chat"))
        service.next_event("admin")
        self.assertEqual(self.rows("SELECT * FROM drafts"), [])
        self.start_panel()
        data = dict(title="New", text="Post", chat_id=CHANNEL, end_at=bot.now() + 100, winners_count=1)
        with database.get_connection(write=True) as conn:
            bot.set_draft(conn, str(ADMIN), "current", "preview", data)
        webhook.accept_update(self.tap("stale", "publish:old"))
        service.next_event("admin")
        self.assertEqual(self.rows("SELECT id FROM giveaways"), [])
        webhook.accept_update(self.tap("current", "publish:current"))
        service.next_event("admin")
        self.assertEqual(self.rows("SELECT status FROM giveaways"), [("pending_publication",)])

    def test_ambiguous_publish_recovers_without_second_post(self):
        ident = self.giveaway("pending_publication")
        with patch.object(service, "preflight"), patch.object(max_api, "request", side_effect=requests.Timeout):
            service.next_publication()
        self.assertEqual(self.rows("SELECT status,post_id FROM giveaways"), [("publication_uncertain", None)])
        with database.get_connection(write=True) as conn:
            conn.execute("UPDATE giveaways SET next_attempt=0")
        source = {"recipient": {"chat_type": "channel", "chat_id": int(CHANNEL)},
                  "body": {"mid": "mid.confirmed", "attachments": bot.publication_payload({
                      "id": ident, "text": "Announcement",
                  })["attachments"]}}
        with patch.object(max_api, "request", return_value={"messages": [source]}) as http:
            service.next_publication()
        self.assertEqual(http.call_args.args[:2], ("GET", "/messages"))
        self.assertEqual(self.rows("SELECT status,post_id FROM giveaways"), [("open", "mid.confirmed")])

    def test_join_requires_right_post_and_deadline_at_commit(self):
        ident = self.giveaway(end_at=100)
        wrong = callback("wrong", f"join_giveaway:{ident}", USER, "channel", int(CHANNEL), "mid.other")
        right = callback("right", f"join_giveaway:{ident}", USER, "channel", int(CHANNEL), "mid.post")
        with patch.object(max_api, "subscribed", return_value=True) as subscribed:
            webhook.accept_update(wrong)
            service.next_event("join")
            subscribed.assert_not_called()
            webhook.accept_update(right)
            current_time = [99]
            def subscription_crosses_deadline(*args):
                current_time[0] = 100
                return True
            subscribed.side_effect = subscription_crosses_deadline
            with patch.object(bot, "now", side_effect=lambda: current_time[0]):
                service.next_event("join")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM participants"), [(0,)])

    def test_closing_between_subscription_and_insert_blocks_ticket(self):
        ident = self.giveaway()
        update = callback("join", f"join_giveaway:{ident}", USER, "channel", int(CHANNEL), "mid.post")

        def subscribed(user_id, chat_id):
            with database.get_connection(write=True) as conn:
                self.assertTrue(bot.start_closing(conn, ident, automatic=False))
            return True

        webhook.accept_update(update)
        with patch.object(max_api, "subscribed", side_effect=subscribed):
            self.assertTrue(service.next_event("join"))
        self.assertEqual(self.rows("SELECT status FROM giveaways"), [("closing",)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM participants"), [(0,)])

    def test_draw_and_message_retry_do_not_draw_again(self):
        ident = self.giveaway()
        update = callback("join", f"join_giveaway:{ident}", USER, "channel", int(CHANNEL), "mid.post")
        webhook.accept_update(update)
        with patch.object(max_api, "subscribed", return_value=True):
            service.next_event("join")
        with database.get_connection(write=True) as conn:
            self.assertTrue(bot.start_closing(conn, ident, automatic=False))
        self.assertTrue(service.next_draw())
        self.assertFalse(service.next_draw())
        self.assertEqual(self.rows("SELECT user_id,place FROM winners"), [(str(USER), 1)])
        with database.get_connection(write=True) as conn:
            conn.execute("DELETE FROM outbox WHERE dedup_key NOT LIKE 'result:%'")
        with patch.object(max_api, "request", side_effect=requests.Timeout):
            service.next_delivery("messages")
        self.assertEqual(self.rows("SELECT attempts,status FROM outbox ORDER BY id"), [(1, "pending")])
        with database.get_connection(write=True) as conn:
            conn.execute("UPDATE outbox SET next_attempt=0")
        with patch.object(max_api, "request", return_value={"message": {"body": {"mid": "mid.notice"}}}):
            service.next_delivery("messages")
            service.next_delivery("messages")
        self.assertEqual(self.rows("SELECT status,body FROM outbox ORDER BY id"), [("sent", None)])
        self.assertEqual(self.rows("SELECT user_id,place FROM winners"), [(str(USER), 1)])

    def test_partial_comment_scan_fails_closed(self):
        page = [{"timestamp": 50, "sender": {"user_id": i}} for i in range(100)]
        with patch.object(max_api, "request", return_value={"messages": page}):
            with self.assertRaises(max_api.InvalidResponse):
                max_api.commenting_users("mid.post", 100)
        newer = [{"timestamp": i, "sender": {"user_id": i}} for i in range(100, 200)]
        older = [{"timestamp": 100, "sender": {"user_id": 100}}, {"timestamp": 20, "sender": {"user_id": 20}}]
        with patch.object(max_api, "request", side_effect=[{"messages": newer}, {"messages": older}]):
            self.assertIn("20", max_api.commenting_users("mid.post", 200))

    def test_menu_and_draft_edit_one_message_and_reject_repeated_tap(self):
        revision = self.start_panel()
        self.process(self.tap("create", "create_giveaway"))
        self.process(self.tap("repeat", "create_giveaway", revision))
        self.allow_panel_delivery()
        with patch.object(max_api, "request", return_value={"success": True}) as request:
            self.assertTrue(service.next_panel())
        self.assertEqual(request.call_args.args, ("POST", "/answers"))
        self.assertIn("Как назовём", request.call_args.kwargs["body"]["message"]["text"])
        self.process({"update_type": "message_created", "message": {
            "recipient": {"chat_type": "dialog", "chat_id": 1},
            "sender": {"user_id": ADMIN}, "body": {"mid": "mid.input", "text": "Test title"},
        }})
        self.allow_panel_delivery()
        with patch.object(max_api, "request", return_value={"success": True}) as request:
            self.assertTrue(service.next_panel())
        self.assertEqual(request.call_args.args, ("PUT", "/messages"))
        self.assertEqual(request.call_args.kwargs["params"], {"message_id": "mid.menu"})
        self.assertEqual(self.rows("SELECT mid FROM panels"), [("mid.menu",)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM outbox WHERE endpoint='messages'"), [(0,)])

    def test_original_menu_and_separate_participant_and_finish_screens(self):
        self.start_panel()
        ident = self.giveaway()

        def screen():
            body = json.loads(self.rows("SELECT body FROM panels WHERE user_id=?", (str(ADMIN),))[0][0])
            buttons = body["attachments"][0]["payload"]["buttons"]
            return body["text"], [row[0] for row in buttons]

        text, buttons = screen()
        self.assertEqual(text, "🎁 УПРАВЛЕНИЕ РОЗЫГРЫШАМИ TECH TEAM\n\nВыберите действие:")
        self.assertEqual([item["text"] for item in buttons], [
            "🎁 Создать розыгрыш", "📋 Активные розыгрыши", "👥 Участники", "🏁 Завершить розыгрыш",
        ])
        self.process(callback("list", buttons[1]["payload"]))
        text, buttons = screen()
        self.assertTrue(text.startswith("📋 АКТИВНЫЕ РОЗЫГРЫШИ TECH TEAM"))
        self.assertEqual([item["text"] for item in buttons], ["Назад"])
        self.process(callback("back", buttons[0]["payload"]))
        self.process(callback("participants", screen()[1][2]["payload"]))
        text, buttons = screen()
        self.assertTrue(text.startswith("👥 Выбери розыгрыш"))
        self.assertEqual(buttons[0]["text"], f"🎁 №{ident} — Example")
        self.process(callback("participants-back", buttons[-1]["payload"]))
        self.process(callback("finish", screen()[1][3]["payload"]))
        text, buttons = screen()
        self.assertTrue(text.startswith("🏁 Выбери розыгрыш"))
        self.assertEqual(buttons[0]["text"], f"🏁 №{ident} — Example")
        self.process(callback("finish-select", buttons[0]["payload"]))
        self.assertEqual([item["text"] for item in screen()[1]], ["✅ Да, завершить и выбрать", "❌ Отмена"])
        self.assertEqual(self.rows("SELECT mid FROM panels"), [("mid.menu",)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM outbox WHERE endpoint='messages'"), [(0,)])

    def test_removed_panel_is_recreated_once(self):
        self.start_panel()
        self.process({"update_type": "message_created", "message": {
            "recipient": {"chat_type": "dialog", "chat_id": 1},
            "sender": {"user_id": ADMIN}, "body": {"mid": "mid.input", "text": "/start"},
        }})
        self.allow_panel_delivery()
        missing = requests.Response()
        missing.status_code = 404
        with patch.object(max_api, "request", side_effect=[
            requests.HTTPError(response=missing), {"message": {"body": {"mid": "mid.replacement"}}},
        ]) as request:
            self.assertTrue(service.next_panel())
            self.assertTrue(service.next_panel())
            self.assertFalse(service.next_panel())
        self.assertEqual([call.args for call in request.call_args_list],
                         [("PUT", "/messages"), ("POST", "/messages")])
        self.assertEqual(self.rows("SELECT mid FROM panels"), [("mid.replacement",)])

    def test_panel_creation_timeout_reconciles_before_repeating(self):
        self.process({"update_type": "bot_started", "chat_id": 1, "user": {"user_id": ADMIN}})
        with patch.object(max_api, "request", side_effect=requests.Timeout):
            self.assertTrue(service.next_panel())
        self.allow_panel_delivery()
        rendered = json.loads(self.rows("SELECT body FROM panels")[0][0])
        source = {"body": {"mid": "mid.recovered", "attachments": rendered["attachments"]}}
        with patch.object(max_api, "request", return_value={"messages": [source]}) as request:
            self.assertTrue(service.next_panel())
            self.assertFalse(service.next_panel())
        self.assertEqual(request.call_args.args, ("GET", "/messages"))
        self.assertEqual(self.rows("SELECT mid FROM panels"), [("mid.recovered",)])

    def test_long_join_shows_private_progress_and_updates_private_panel(self):
        self.start_panel(USER)
        ident = self.giveaway()
        join = callback("join", f"join_giveaway:{ident}", USER, "channel", int(CHANNEL), "mid.post")

        def subscribed(user_id, chat_id):
            with database.get_connection(write=True) as conn:
                conn.execute("UPDATE outbox SET next_attempt=0")
            with patch.object(max_api, "request", return_value={"success": True}) as request:
                self.assertTrue(service.next_delivery("answers"))
            self.assertEqual(request.call_args.args, ("POST", "/answers"))
            self.assertIn("Проверяю", request.call_args.kwargs["body"]["notification"])
            return True

        with patch.object(max_api, "subscribed", side_effect=subscribed):
            self.process(join, "join")
        private = json.loads(self.rows("SELECT body FROM panels WHERE user_id=?", (str(USER),))[0][0])
        self.assertIn("Твой номер участника: №1", private["text"])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM outbox WHERE endpoint='messages'"), [(0,)])
        self.assertEqual(self.rows("SELECT post_id FROM giveaways"), [("mid.post",)])

    def test_fast_join_replaces_progress_with_one_final_toast(self):
        ident = self.giveaway()
        with patch.object(max_api, "subscribed", return_value=True):
            self.process(callback("join", f"join_giveaway:{ident}", USER, "channel", int(CHANNEL), "mid.post"), "join")
        result = self.rows("SELECT endpoint,body,next_attempt FROM outbox")
        self.assertEqual(len(result), 1)
        self.assertEqual((result[0][0], result[0][2]), ("answers", 0))
        self.assertIn("Твой номер участника: №1", json.loads(result[0][1])["notification"])

    def test_legacy_migration_keeps_existing_tickets(self):
        legacy = Path(database.DB_NAME).with_name("legacy.db")
        with closing(sqlite3.connect(legacy)) as conn, conn:
            conn.executescript("""
                CREATE TABLE giveaways (id INTEGER PRIMARY KEY, title TEXT, chat_id TEXT, active INTEGER);
                INSERT INTO giveaways VALUES (7,'legacy','-1',1);
                CREATE TABLE participants (
                    id INTEGER PRIMARY KEY, giveaway_id INTEGER NOT NULL REFERENCES giveaways(id),
                    user_id TEXT, display_name TEXT, ticket_number INTEGER, joined_at TEXT
                );
                INSERT INTO participants VALUES (1,7,'100','name',12,'2026-01-01');
            """)
        with patch.object(database, "DB_NAME", legacy):
            database.init_db()
            database.init_db()
            self.assertEqual(self.rows("SELECT id,status FROM giveaways"), [(7, "needs_deadline")])
            self.assertEqual(self.rows("SELECT giveaway_id,ticket_number FROM participants"), [(7, 12)])
            self.assertEqual(self.rows("PRAGMA foreign_key_check"), [])


if __name__ == "__main__":
    unittest.main()
