import io
import json
import secrets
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
                INSERT INTO giveaways (title,text,chat_id,end_at,active,status,post_id,owner_id,join_token)
                VALUES ('Example','Announcement',?,?,?,?,?,?,?)
            """, (CHANNEL, end_at, status == "open", status,
                  "mid.post" if status == "open" else None, str(ADMIN), secrets.token_urlsafe(18))).lastrowid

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
        self.allow_panel_delivery()
        with patch.object(max_api, "request", return_value={"success": True}) as request:
            self.assertTrue(service.next_panel())
        self.assertEqual(request.call_args.args, ("PUT", "/messages"))
        self.assertEqual(request.call_args.kwargs["params"], {"message_id": "mid.menu"})
        self.assertEqual(request.call_args.kwargs["body"]["text"],
                         "Мои билеты\n\nУ тебя пока нет билетов.\n\nСейчас нет активных розыгрышей.")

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
        with patch.object(service, "preflight"), patch.object(max_api, "bot_username", return_value="test_bot"), \
             patch.object(max_api, "request", side_effect=requests.Timeout):
            service.next_publication()
        self.assertEqual(self.rows("SELECT status,post_id FROM giveaways"), [("publication_uncertain", None)])
        with database.get_connection(write=True) as conn:
            conn.execute("UPDATE giveaways SET next_attempt=0")
        token = self.rows("SELECT join_token FROM giveaways WHERE id=?", (ident,))[0][0]
        source = {"recipient": {"chat_type": "chat", "chat_id": int(CHANNEL)},
                  "body": {"mid": "mid.confirmed", "attachments": bot.publication_payload({
                      "join_token": token, "text": "Announcement", "title":"Example","end_at":bot.now()+90,"winners_count":1,"require_comment":False,
                  }, "test_bot")["attachments"]}}
        with patch.object(max_api, "request", return_value={"messages": [source]}) as http:
            service.next_publication()
        self.assertEqual(http.call_args.args[:2], ("GET", "/messages"))
        self.assertEqual(self.rows("SELECT status,post_id FROM giveaways"), [("open", "mid.confirmed")])

    def test_group_publication_and_personal_participation_from_its_link(self):
        self.start_panel()
        self.start_panel(USER)
        data = dict(title="Example", text="Announcement", chat_id=CHANNEL,
                    end_at=bot.now() + 3600, winners_count=1)
        with database.get_connection(write=True) as conn:
            bot.set_draft(conn, str(ADMIN), "ready", "preview", data)
        self.process(self.tap("publish", "publish:ready"))
        with patch.object(max_api, "request", side_effect=[
            {"type": "chat"}, {"is_admin": True}, {"username": "test_bot"},
            {"message": {"body": {"mid": "mid.post"}}},
        ]) as request:
            self.assertTrue(service.next_publication())
        method, path = request.call_args.args
        self.assertEqual((method, path), ("POST", "/messages"))
        self.assertEqual(request.call_args.kwargs["params"], {"chat_id": CHANNEL})
        [join_button] = request.call_args.kwargs["body"]["attachments"][0]["payload"]["buttons"][0]
        self.assertEqual(join_button["type"], "link")
        token = self.rows("SELECT join_token FROM giveaways")[0][0]
        self.assertEqual(join_button["url"], f"https://max.ru/test_bot?start=giveaway_{token}")
        self.allow_panel_delivery()
        with patch.object(max_api, "request", return_value={"success": True}) as request:
            self.assertTrue(service.next_panel())
        self.assertIn("опубликован", request.call_args.kwargs["body"]["text"])

        start = {"update_type": "bot_started", "timestamp": 1, "chat_id": 1,
                 "user": {"user_id": USER}, "payload": join_button["url"].split("start=")[1]}
        with patch.object(max_api, "subscribed", return_value=False):
            self.process(start, "join")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM participants"), [(0,)])
        body = json.loads(self.rows("SELECT body FROM panels WHERE user_id=?", (str(USER),))[0][0])
        self.assertIn("Ты пока не в игре", body["text"])
        [retry] = body["attachments"][0]["payload"]["buttons"][0]
        self.assertEqual(retry["text"], "Проверить снова")
        self.assertEqual(self.rows("SELECT mid FROM panels WHERE user_id=?", (str(USER),)), [(None,)])
        with patch.object(max_api, "request", return_value={"message": {"body": {"mid": "mid.personal"}}}) as request:
            self.assertTrue(service.next_panel())
        self.assertEqual(request.call_args.args, ("POST", "/messages"))
        self.assertEqual(request.call_args.kwargs["params"], {"user_id": str(USER)})

        tap = callback("retry", retry["payload"], USER, mid="mid.personal")
        with patch.object(max_api, "subscribed", return_value=True):
            wrong = callback("wrong-chat", retry["payload"], USER, "chat", int(CHANNEL), "mid.personal")
            self.process(wrong, "join")
            self.assertEqual(self.rows("SELECT COUNT(*) FROM participants"), [(0,)])
            self.process(tap, "join")
        self.allow_panel_delivery()
        with patch.object(max_api, "request", return_value={"success": True}) as request:
            self.assertTrue(service.next_panel())
        self.assertEqual(request.call_args.args, ("PUT", "/messages"))
        self.assertEqual(request.call_args.kwargs["params"], {"message_id": "mid.personal"})
        self.assertIn("Ты в игре", request.call_args.kwargs["body"]["text"])

        with patch.object(max_api, "subscribed") as subscribed:
            self.process(dict(start, timestamp=2), "join")
            subscribed.assert_not_called()
        self.assertEqual(self.rows("SELECT ticket_number FROM participants"), [(1,)])
        self.assertEqual(self.rows("SELECT mid FROM panels WHERE user_id=?", (str(USER),)), [("mid.personal",)])

    def test_link_after_deadline_shows_closed_without_membership_request(self):
        ident = self.giveaway(end_at=bot.now() - 1)
        token = self.rows("SELECT join_token FROM giveaways WHERE id=?", (ident,))[0][0]
        start = {"update_type": "bot_started", "chat_id": 1, "user": {"user_id": USER},
                 "payload": f"giveaway_{token}"}
        with patch.object(max_api, "subscribed") as subscribed:
            self.process(start, "join")
            subscribed.assert_not_called()
        body = json.loads(self.rows("SELECT body FROM panels")[0][0])
        self.assertIn("Приём заявок закрыт", body["text"])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM participants"), [(0,)])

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

    def test_closing_waits_for_received_application(self):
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
        self.assertEqual(self.rows("SELECT COUNT(*) FROM participants"), [(1,)])
        self.assertTrue(service.next_draw())
        self.assertEqual(self.rows("SELECT eligible_count FROM giveaways"), [(1,)])

    def test_pending_applications_share_scan_and_finish_after_deadline(self):
        ident = self.giveaway()
        token = self.rows("SELECT join_token FROM giveaways")[0][0]
        for user in (USER, USER+1):
            webhook.accept_update({"update_type":"bot_started","user":{"user_id":user},
                                   "chat_id":user,"payload":f"giveaway_{token}"})
        self.assertTrue(all("Проверяю участие" in body for (body,) in self.rows("SELECT body FROM panels")))
        with database.get_connection(write=True) as conn:
            conn.execute("UPDATE giveaways SET require_comment=1,end_at=?", (bot.now(),))
            conn.execute("UPDATE inbox SET received_at=?", (bot.now()-1,))
        self.assertFalse(service.next_draw())
        with patch.object(max_api,"subscribed",return_value=True), patch.object(
            max_api,"commenting_users",return_value={str(USER)}
        ) as scan:
            self.assertTrue(service.next_event("join"))
            self.assertTrue(service.next_event("join"))
            scan.assert_called_once()
        self.assertEqual(self.rows("SELECT user_id FROM participants WHERE giveaway_id=?", (ident,)), [(str(USER),)])

    def test_finished_ticket_shows_disqualification_and_archive(self):
        ident = self.giveaway()
        with database.get_connection(write=True) as conn:
            row = conn.execute("SELECT * FROM giveaways WHERE id=?", (ident,)).fetchone()
            bot.issue_ticket(conn, row, {"user_id": USER})
            conn.execute("UPDATE giveaways SET status='finished', require_comment=1")
            conn.execute("UPDATE participants SET draw_eligible=0")
            row = conn.execute("SELECT * FROM giveaways WHERE id=?", (ident,)).fetchone()
            self.assertIn("не допущен", bot.participation_status(conn, row, str(USER)))
            bot.show_tickets(conn, str(USER), archive=True)
            body = json.loads(conn.execute("SELECT body FROM panels WHERE user_id=?", (str(USER),)).fetchone()[0])
            self.assertIn("Билет №1 не допущен", body["text"])

    def test_publication_failure_survives_menu_navigation(self):
        ident = self.giveaway()
        with database.get_connection(write=True) as conn:
            row = conn.execute("SELECT * FROM giveaways WHERE id=?", (ident,)).fetchone()
            bot.respond(conn, None, str(ADMIN), "Публикую", context=f"publication:{ident}")
        service.publication_state(row,"publication_failed",error="MAX HTTP 403",notify=True)
        self.start_panel()
        notices = self.rows("SELECT body FROM outbox WHERE endpoint='messages'")
        self.assertTrue(any("403" in body for (body,) in notices))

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

    def test_draft_moves_below_the_answer_and_deletes_the_previous_bot_message(self):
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
        missing = requests.Response()
        missing.status_code = 404
        with patch.object(max_api, "request", side_effect=requests.HTTPError(response=missing)):
            self.assertTrue(service.next_panel())
        self.assertEqual(self.rows("SELECT mid FROM panels"), [("mid.menu",)])
        self.assertFalse(service.next_delivery("delete_draft_panel"))

        self.allow_panel_delivery()
        with patch.object(max_api, "request", return_value={"message": {"body": {"mid": "mid.next"}}}) as request:
            self.assertTrue(service.next_panel())
        self.assertEqual(request.call_args.args, ("POST", "/messages"))
        self.assertEqual(request.call_args.kwargs["params"], {"user_id": str(ADMIN)})
        self.assertIn("Название: Test title", request.call_args.kwargs["body"]["text"])
        self.assertIn("Отправь текст публикации.", request.call_args.kwargs["body"]["text"])
        self.assertEqual(self.rows("SELECT mid FROM panels"), [("mid.next",)])
        self.assertEqual(self.rows("SELECT recipient FROM outbox WHERE endpoint='delete_draft_panel'"), [("mid.menu",)])
        with patch.object(max_api, "request", return_value={"success": True}) as request:
            self.assertTrue(service.next_delivery("delete_draft_panel"))
        request.assert_called_once_with("DELETE", "/messages", params={"message_id": "mid.menu"})
        self.assertEqual(self.rows("SELECT COUNT(*) FROM outbox WHERE endpoint='messages'"), [(0,)])

        self.process({"update_type": "message_created", "message": {
            "recipient": {"chat_type": "dialog", "chat_id": 1},
            "sender": {"user_id": ADMIN}, "body": {"mid": "mid.input2", "text": "Test post"},
        }})
        self.allow_panel_delivery()
        with patch.object(max_api, "request", return_value={"message": {"body": {"mid": "mid.third"}}}) as request:
            self.assertTrue(service.next_panel())
        text = request.call_args.kwargs["body"]["text"]
        self.assertIn("Название: Test title", text)
        self.assertIn("Текст публикации:\nTest post", text)
        self.assertIn("Отправь ID группы или канала", text)
        self.assertEqual(self.rows("SELECT recipient FROM outbox WHERE status='pending' AND endpoint='delete_draft_panel'"),
                         [("mid.next",)])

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
            "🎁 Создать розыгрыш", "📋 Розыгрыши", "👥 Участники", "🏁 Завершить розыгрыш", "🏆 Итоги",
        ])
        self.process(callback("list", buttons[1]["payload"]))
        text, buttons = screen()
        self.assertTrue(text.startswith("📋 РОЗЫГРЫШИ TECH TEAM"))
        self.assertEqual([item["text"] for item in buttons], [f"Открыть №{ident}", "Назад"])
        self.process(callback("back", buttons[-1]["payload"]))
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
        with database.get_connection(write=True) as conn:
            bot.start_closing(conn, ident, automatic=False)
        self.assertTrue(service.next_draw())
        self.process(self.tap("results-list", "choose_results:0"))
        _, buttons = screen()
        self.assertEqual(buttons[0]["text"], f"🏆 №{ident} — Example")
        self.process(callback("results", buttons[0]["payload"]))
        self.assertIn("ИТОГИ", screen()[0])

    def test_draft_always_asks_about_comments_and_keeps_group_draft_open(self):
        self.start_panel()
        self.process(self.tap("create", "create_giveaway"))
        [(nonce,)] = self.rows("SELECT nonce FROM drafts")
        data = dict(title="Example", text="Announcement", chat_id=CHANNEL, end_at=bot.now() + 3600)
        with database.get_connection(write=True) as conn:
            bot.set_draft(conn, str(ADMIN), nonce, "winners", data)
        self.process({"update_type": "message_created", "message": {
            "recipient": {"chat_type": "dialog", "chat_id": 1},
            "sender": {"user_id": ADMIN}, "body": {"mid": "mid.input", "text": "2"},
        }})
        self.assertEqual(self.rows("SELECT step FROM drafts"), [("comment",)])
        with patch.object(max_api, "request", return_value={"type": "chat"}) as request:
            self.process(self.tap("yes-in-group", f"comment_yes:{nonce}"))
        request.assert_called_once_with("GET", f"/chats/{CHANNEL}")
        self.assertEqual(self.rows("SELECT step FROM drafts"), [("comment",)])
        text = json.loads(self.rows("SELECT body FROM panels")[0][0])["text"]
        self.assertIn("Для группы выбери «Нет»", text)
        with patch.object(max_api, "request") as request:
            self.process(self.tap("no-in-group", f"comment_no:{nonce}"))
            request.assert_not_called()
        self.assertEqual(self.rows("SELECT step,json_extract(data,'$.require_comment') FROM drafts"), [("preview", 0)])

        self.process(self.tap("back-to-comment", f"draft_back:{nonce}"))
        with patch.object(max_api, "request", return_value={"type": "channel"}):
            self.process(self.tap("yes-in-channel", f"comment_yes:{nonce}"))
        self.assertEqual(self.rows("SELECT step,json_extract(data,'$.require_comment') FROM drafts"), [("preview", 1)])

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

    def test_long_join_shows_progress_and_sends_new_private_message(self):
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
        with patch.object(max_api, "request", return_value={"message": {"body": {"mid": "mid.result"}}}) as request:
            self.assertTrue(service.next_delivery("messages"))
        self.assertEqual(request.call_args.args, ("POST", "/messages"))
        self.assertEqual(request.call_args.kwargs["params"], {"user_id": str(USER)})
        self.assertIn("Твой номер участника: №1", request.call_args.kwargs["body"]["text"])
        self.assertEqual(self.rows("SELECT post_id FROM giveaways"), [("mid.post",)])

    def test_fast_join_queues_final_toast_and_private_message_without_panel(self):
        ident = self.giveaway()
        with patch.object(max_api, "subscribed", return_value=True):
            self.process(callback("join", f"join_giveaway:{ident}", USER, "channel", int(CHANNEL), "mid.post"), "join")
        toast, private = self.rows("SELECT endpoint,recipient,body,next_attempt FROM outbox ORDER BY id")
        self.assertEqual((toast[0], toast[1], toast[3]), ("answers", "join", 0))
        self.assertEqual((private[0], private[1], private[3]), ("messages", str(USER), 0))
        self.assertIn("Твой номер участника: №1", json.loads(private[2])["text"])
        self.assertEqual(json.loads(toast[2])["notification"], json.loads(private[2])["text"])
        self.assertEqual(self.rows("SELECT * FROM panels"), [])

    def test_unavailable_giveaway_sends_private_reply_once_per_event(self):
        update = callback("missing", "join_giveaway:42", USER, "chat", int(CHANNEL), "mid.post")
        self.process(update, "join")
        webhook.accept_update(update)
        self.assertFalse(service.next_event("join"))
        [(recipient, body)] = self.rows("SELECT recipient,body FROM outbox WHERE endpoint='messages'")
        self.assertEqual(recipient, str(USER))
        self.assertEqual(json.loads(body)["text"], "Кнопка не относится к активной публикации.")

    def test_draw_resumes_comment_pages_after_error_and_finishes_after_3000(self):
        ident = self.giveaway()
        with database.get_connection(write=True) as conn:
            conn.execute("UPDATE giveaways SET status='closing',close_at=10000,require_comment=1")
            conn.execute("INSERT INTO participants(giveaway_id,user_id,ticket_number) VALUES (?,?,1)",
                         (ident, str(USER)))
        calls = []
        def request(method, path, *, params):
            upper = params["before"]
            calls.append(upper)
            if len(calls) == 2:
                raise requests.Timeout
            if upper < 6900:
                return {"messages": []}
            return {"messages": [{"timestamp": upper - n, "sender": {"user_id": USER}} for n in range(100)]}
        with patch.object(max_api, "request", side_effect=request):
            self.assertTrue(service.next_draw())
            self.assertTrue(service.next_draw())
            with database.get_connection(write=True) as conn:
                conn.execute("UPDATE giveaways SET next_attempt=0")
            for _ in range(36):
                service.next_draw()
        self.assertEqual(calls[:3], [10000, 9902, 9902])
        self.assertGreater(len(calls), 31)
        self.assertEqual(self.rows("SELECT status,eligible_count FROM giveaways"), [("finished", 1)])

    def test_draft_input_order_survives_transient_failure(self):
        self.start_panel()
        self.process(self.tap("create", "create_giveaway"))
        for mid, text in (("one", "Title"), ("two", "Post")):
            webhook.accept_update({"update_type": "message_created", "message": {
                "recipient": {"chat_type": "dialog", "chat_id": 1},
                "sender": {"user_id": ADMIN}, "body": {"mid": mid, "text": text}}})
        with patch.object(bot, "prepare_update", side_effect=sqlite3.OperationalError("busy")):
            service.next_event("admin")
        self.assertFalse(service.next_event("admin"))
        with database.get_connection(write=True) as conn:
            conn.execute("UPDATE inbox SET next_attempt=0")
            conn.execute("UPDATE drafts SET expires=1")
        service.prune()
        service.next_event("admin")
        service.next_event("admin")
        self.assertEqual(self.rows("SELECT json_extract(data,'$.title'),json_extract(data,'$.text') FROM drafts"),
                         [("Title", "Post")])

    def test_start_recovers_unknown_panel_and_publication_failure_reaches_owner(self):
        self.start_panel()
        with database.get_connection(write=True) as conn:
            conn.execute("UPDATE panels SET mid=NULL,creating_revision=revision,attempts=8,dirty=0")
        self.process({"update_type": "message_created", "message": {
            "recipient": {"chat_type": "dialog", "chat_id": 1}, "sender": {"user_id": ADMIN},
            "body": {"mid": "mid.start", "text": "/start"}}})
        with patch.object(max_api, "request", return_value={"message": {"body": {"mid": "mid.new"}}}) as api:
            self.assertTrue(service.next_panel())
        self.assertEqual(api.call_args.args, ("POST", "/messages"))
        ident = self.giveaway()
        with database.get_connection() as conn:
            row = conn.execute("SELECT * FROM giveaways WHERE id=?", (ident,)).fetchone()
        service.publication_state(row, "publication_failed", error="MAX HTTP 403", notify=True)
        [(recipient, body)] = self.rows("SELECT recipient,body FROM outbox WHERE endpoint='messages'")
        self.assertEqual(recipient, str(ADMIN))
        self.assertIn("403", json.loads(body)["text"])
        self.assertEqual(json.loads(body)["attachments"][0]["payload"]["buttons"][0][0]["text"], "Повторить")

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
