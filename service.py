import json
import logging
import os
import random
import signal
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit

import max_api
import requests

import bot
import database
from runtime import webhook_server, worker_lock
import panel
from config import ADMIN_IDS, CHANNEL_IDS, DEV_TUNNEL, WEBHOOK_SECRET, WEBHOOK_URL, validate_webhook, validate_worker

log = logging.getLogger(__name__)
EIGHT_HOURS = 8 * 3600
THIRTY_DAYS = 30 * 86400


def error_code(error):
    if isinstance(error, requests.HTTPError) and error.response is not None:
        return f"MAX HTTP {error.response.status_code}"
    return type(error).__name__


def response_status(error):
    return error.response.status_code if isinstance(error, requests.HTTPError) and error.response is not None else None


def wait_before_retry(attempt, error=None):
    delay = min(3600, 2 ** min(attempt, 12))
    if response_status(error) == 429:
        value = error.response.headers.get("Retry-After", "")
        if value.isascii() and value.isdigit() and len(value) <= 8:
            delay = max(delay, min(86400, int(value)))
    return delay + random.randint(0, min(30, delay // 4))


def next_event(lane):
    with database.get_connection() as conn:
        row = conn.execute("""
            SELECT * FROM inbox WHERE lane=? AND status='pending' AND next_attempt<=?
            ORDER BY id LIMIT 1
        """, (lane, bot.now())).fetchone()
    if row is None:
        return False
    update = json.loads(row["body"])
    try:
        if lane == "join":
            with database.get_connection(write=True) as conn:
                bot.queue_join_progress(conn, row["id"], update)
        prepared = bot.prepare_update(update)
        with database.get_connection(write=True) as conn:
            bot.handle_update(conn, row["id"], update, prepared)
            conn.execute("UPDATE inbox SET status='done', body=NULL, error=NULL WHERE id=?", (row["id"],))
    except Exception as error:
        attempt = row["attempts"] + 1
        terminal = attempt >= 8 or (lane == "join" and bot.now() - row["received_at"] >= 300)
        with database.get_connection(write=True) as conn:
            conn.execute("""
                UPDATE inbox SET status=?, attempts=?, next_attempt=?, error=? WHERE id=?
            """, ("failed" if terminal else "pending", attempt, bot.now() + wait_before_retry(attempt, error),
                  error_code(error), row["id"]))
            callback = update.get("callback")
            if terminal and isinstance(callback, dict):
                text = "Не удалось обработать запрос. Попробуй ещё раз."
                if lane == "join" and isinstance(callback.get("user"), dict) and isinstance(callback.get("payload"), str):
                    bot.join_answer(conn, row["id"], update, text)
                else:
                    bot.answer(conn, row["id"], callback.get("callback_id"), text)
        log.warning("event_failed event=%s lane=%s attempt=%s terminal=%s error=%s",
                    row["id"], lane, attempt, terminal, error_code(error))
    return True


def preflight(row):
    channel = row["chat_id"]
    if CHANNEL_IDS and channel not in CHANNEL_IDS:
        raise ValueError("Channel is outside the allowlist")
    chat = max_api.request("GET", f"/chats/{channel}")
    if chat.get("type") != "channel":
        raise ValueError("Publication destination is not a channel")
    member = max_api.request("GET", f"/chats/{channel}/members/me")
    if not (member.get("is_admin") or member.get("is_owner")):
        raise ValueError("Bot is not a channel administrator")
    if not member.get("is_owner"):
        permissions = member.get("permissions") or []
        if not {"write", "post_edit_delete_message"}.intersection(permissions):
            raise ValueError("Bot lacks write permission")
        if row["require_comment"] and "read_all_messages" not in permissions:
            raise ValueError("Bot lacks read_all_messages permission")


def publication_state(row, status, *, error=None, delay=0, notify=False):
    ident = row["id"]
    with database.get_connection(write=True) as conn:
        conn.execute("""
            UPDATE giveaways SET status=?, error=?, attempts=attempts+1, next_attempt=? WHERE id=?
        """, (status, error, bot.now() + delay, ident))
        if notify:
            if status == "publication_uncertain":
                text = f"Ответ MAX о публикации №{ident} потерялся. Ищу пост в канале."
                action = ("Проверить снова", f"recover_publication:{ident}")
            else:
                text = f"Публикация розыгрыша №{ident} отклонена ({error})."
                action = ("Повторить", f"retry_publication:{ident}")
            publication_feedback(conn, ident, text, action, keep_waiting=status == "publication_uncertain")
    log.warning("publication_state giveaway=%s status=%s error=%s", ident, status, error)


def publication_feedback(conn, ident, text, action=None, *, keep_waiting=False):
    context = f"publication:{ident}"
    for recipient in conn.execute("SELECT user_id FROM panels WHERE context=?", (context,)).fetchall():
        user_id = recipient["user_id"]
        bot.respond(conn, None, user_id, text, panel.buttons(action) if action else (),
                    context=context if keep_waiting else "screen")


def activate(row, mid):
    ident = row["id"]
    with database.get_connection(write=True) as conn:
        cursor = conn.execute("""
            UPDATE giveaways SET post_id=?, active=1,
                status=CASE WHEN end_at IS NULL THEN 'needs_deadline' ELSE 'open' END,
                error=NULL, next_attempt=0, recovery_mid=NULL
            WHERE id=? AND status IN ('publishing','publication_uncertain','needs_post','needs_deadline')
                AND recovery_mid IS ?
        """, (mid, ident, row["recovery_mid"]))
        if cursor.rowcount:
            publication_feedback(
                conn, ident, f"🎉 Розыгрыш №{ident} опубликован!\n\n"
                f"ID поста сохранён: {mid}\nПроверь публикацию в канале MAX.",
            )
    if cursor.rowcount:
        log.info("publication_confirmed giveaway=%s", ident)


def publish(row):
    if row["end_at"] <= bot.now():
        publication_state(row, "publication_failed", error="дедлайн прошёл", notify=True)
        return
    try:
        preflight(row)
    except Exception as error:
        code = response_status(error)
        if isinstance(error, ValueError) or code in {400, 403, 404} or row["attempts"] >= 7:
            publication_state(row, "publication_failed", error=error_code(error), notify=True)
        else:
            publication_state(row, "pending_publication", error=error_code(error),
                              delay=wait_before_retry(row["attempts"] + 1, error))
        return
    with database.get_connection(write=True) as conn:
        if row["end_at"] <= bot.now():
            return
        conn.execute("""
            UPDATE giveaways SET status='publishing', publication_started=?, recovery_mid=NULL
            WHERE id=? AND status='pending_publication'
        """, (bot.now(), row["id"]))
    try:
        data = max_api.request("POST", "/messages", params={"chat_id": row["chat_id"]},
                               body=bot.publication_payload(row))
        mid = max_api.post_id(data)
    except Exception as error:
        code = response_status(error)
        if code in {400, 401, 403, 404, 405, 413, 422}:
            publication_state(row, "publication_failed", error=error_code(error), notify=True)
        elif code == 429:
            publication_state(row, "pending_publication", error=error_code(error),
                              delay=wait_before_retry(row["attempts"] + 1, error))
        else:
            publication_state(row, "publication_uncertain", error=error_code(error), delay=5, notify=True)
        return
    activate(row, mid)


def matches_post(row, source):
    recipient = source.get("recipient") or {}
    body = source.get("body") or {}
    if recipient.get("chat_type") != "channel" or str(recipient.get("chat_id")) != row["chat_id"]:
        return False
    return any(
        button.get("type") == "callback" and button.get("payload") == f"join_giveaway:{row['id']}"
        for attachment in (body.get("attachments") or []) if attachment.get("type") == "inline_keyboard"
        for group in ((attachment.get("payload") or {}).get("buttons") or [])
        for button in group
    )


def find_publication(row):
    if row["recovery_mid"]:
        data = max_api.request("GET", "/messages", params={"message_ids": row["recovery_mid"]})
        matches = [post for post in max_api.list_field(data, "messages") if matches_post(row, post)]
        return max_api.post_id({"message": matches[0]}) if len(matches) == 1 else None
    lower = max(0, (row["publication_started"] - 10) * 1000)
    found = set()
    params = {"chat_id": row["chat_id"], "to": lower, "count": 100}
    for _ in range(10):
        posts = max_api.list_field(max_api.request("GET", "/messages", params=params), "messages")
        for post in posts:
            if matches_post(row, post):
                found.add(max_api.post_id({"message": post}))
        if len(found) > 1:
            raise max_api.InvalidResponse("Multiple matching publications")
        if len(posts) < 100:
            return next(iter(found), None)
        timestamps = [post.get("timestamp") for post in posts]
        if any(type(value) is not int or value < lower for value in timestamps):
            raise max_api.InvalidResponse("Invalid publication search interval")
        upper = min(timestamps) + 1
        if "from" in params and upper >= params["from"]:
            raise max_api.InvalidResponse("Cannot safely advance publication search")
        params["from"] = upper
    raise max_api.InvalidResponse("Publication search exceeded its page budget")


def recover(row):
    try:
        mid = find_publication(row)
    except Exception as error:
        mid = None
        reason = error_code(error)
    else:
        reason = "post_not_found"
    if mid:
        activate(row, mid)
        return
    attempt = row["attempts"] + 1
    delay = wait_before_retry(attempt) if attempt < 8 else EIGHT_HOURS
    if row["status"] in {"needs_post", "needs_deadline"}:
        with database.get_connection(write=True) as conn:
            if conn.execute("""
                UPDATE giveaways SET recovery_mid=NULL, error=?
                WHERE id=? AND recovery_mid=? AND status IN ('needs_post','needs_deadline')
            """, (reason, row["id"], row["recovery_mid"])).rowcount:
                publication_feedback(conn, row["id"],
                                     f"Не удалось подтвердить старый пост для №{row['id']} ({reason}).",
                                     ("Розыгрыши", "list:0"))
    else:
        with database.get_connection(write=True) as conn:
            conn.execute("""
                UPDATE giveaways SET status='publication_uncertain', error=?, attempts=attempts+1, next_attempt=?
                WHERE id=? AND recovery_mid IS ?
            """, (reason, bot.now() + delay, row["id"], row["recovery_mid"]))
            if attempt == 1 or row["recovery_mid"]:
                publication_feedback(conn, row["id"], f"Пост розыгрыша №{row['id']} пока не найден.",
                                     ("Проверить снова", f"recover_publication:{row['id']}"), keep_waiting=True)


def next_publication():
    with database.get_connection() as conn:
        row = conn.execute("""
            SELECT * FROM giveaways WHERE (status IN ('pending_publication','publishing','publication_uncertain')
                 OR (status IN ('needs_post','needs_deadline') AND recovery_mid IS NOT NULL))
            AND next_attempt<=? ORDER BY next_attempt,id LIMIT 1
        """, (bot.now(),)).fetchone()
    if not row:
        return False
    if row["status"] == "pending_publication":
        publish(row)
    else:
        # On restart, a POST that was in flight is already an uncertain publication.
        recover(row)
    return True


def next_draw():
    timestamp = bot.now()
    with database.get_connection(write=True) as conn:
        due = conn.execute("SELECT id FROM giveaways WHERE status='open' AND end_at<=?", (timestamp,)).fetchall()
        for giveaway in due:
            bot.start_closing(conn, giveaway["id"], automatic=True)
        row = conn.execute("""
            SELECT * FROM giveaways WHERE status='closing' AND next_attempt<=?
            ORDER BY next_attempt,id LIMIT 1
        """, (timestamp,)).fetchone()
    if not row:
        return False
    try:
        bot.complete_draw(row)
    except Exception as error:
        attempt = row["attempts"] + 1
        code = error_code(error)
        with database.get_connection(write=True) as conn:
            conn.execute("""
                UPDATE giveaways SET attempts=?, next_attempt=?, error=? WHERE id=? AND status='closing'
            """, (attempt, timestamp + wait_before_retry(attempt, error), code, row["id"]))
            if attempt == 3:
                for admin in sorted(ADMIN_IDS):
                    current = panel.get(conn, admin)
                    if current and current["context"] == f"draw:{row['id']}":
                        bot.respond(conn, None, admin, f"Итоги №{row['id']} задерживаются: {code}. Повторю проверку.",
                                    panel.buttons(("Повторить сейчас", f"retry_draw:{row['id']}")),
                                    context=f"draw:{row['id']}")
        log.warning("draw_delayed giveaway=%s attempt=%s error=%s", row["id"], attempt, code)
    return True


def panel_missing(error):
    if response_status(error) == 404:
        return True
    if response_status(error) != 400:
        return False
    try:
        response = error.response.json()
    except ValueError:
        return False
    return isinstance(response, dict) and response.get("code") == "message.not.found"


def recover_panel(row):
    if not row["chat_id"]:
        return None
    data = max_api.request("GET", "/messages", params={"chat_id": row["chat_id"], "count": 30})
    prefix = f"ui:{row['creating_revision']}:"
    for source in max_api.list_field(data, "messages"):
        body = source.get("body") or {}
        for attachment in body.get("attachments") or []:
            if attachment.get("type") != "inline_keyboard":
                continue
            rows = (attachment.get("payload") or {}).get("buttons") or []
            if any(str(item.get("payload", "")).startswith(prefix) for group in rows for item in group):
                return max_api.post_id({"message": source})
    return None


def record_panel(row, mid, *, rendered):
    with database.get_connection(write=True) as conn:
        conn.execute("""
            UPDATE panels SET mid=?,creating_revision=NULL,edited_at=?,
                dirty=CASE WHEN revision=? AND ? THEN 0 ELSE 1 END,
                callback_id=CASE WHEN revision=? AND ? THEN NULL ELSE callback_id END,
                attempts=0,next_attempt=0,error=NULL
            WHERE user_id=?
        """, (mid, time.time(), row["revision"], rendered, row["revision"], rendered, row["user_id"]))


def defer_panel(row, error):
    attempt = row["attempts"] + 1
    with database.get_connection(write=True) as conn:
        conn.execute("""
            UPDATE panels SET attempts=?,next_attempt=?,dirty=?,error=?
            WHERE user_id=? AND revision=?
        """, (attempt, time.time() + wait_before_retry(attempt, error), int(attempt < 8),
              error_code(error), row["user_id"], row["revision"]))
    log.warning("panel_delivery_failed attempt=%s error=%s", attempt, error_code(error))


def next_panel():
    with database.get_connection() as conn:
        row = conn.execute("""
            SELECT * FROM panels WHERE dirty=1 AND next_attempt<=? AND edited_at<=?
            ORDER BY edited_at,user_id LIMIT 1
        """, (time.time(), time.time() - 0.55)).fetchone()
    if not row:
        return False
    body = json.loads(row["body"])
    try:
        if row["creating_revision"]:
            mid = recover_panel(row)
            if not mid:
                raise max_api.InvalidResponse("Panel creation outcome unknown")
            record_panel(row, mid, rendered=row["revision"] == row["creating_revision"])
        elif not row["mid"]:
            with database.get_connection(write=True) as conn:
                if not conn.execute("""
                    UPDATE panels SET creating_revision=? WHERE user_id=? AND revision=?
                """, (row["revision"], row["user_id"], row["revision"])).rowcount:
                    return True
            try:
                data = max_api.request("POST", "/messages", params={"user_id": row["user_id"]}, body=body)
                mid = max_api.post_id(data)
            except requests.HTTPError as error:
                if response_status(error) in {400, 401, 403, 404, 413, 422, 429}:
                    with database.get_connection(write=True) as conn:
                        conn.execute("UPDATE panels SET creating_revision=NULL WHERE user_id=?", (row["user_id"],))
                raise
            record_panel(row, mid, rendered=True)
        else:
            callback_id = row["callback_id"]
            if callback_id:
                # An expired callback can still be rendered using the persistent message ID.
                try:
                    max_api.request("POST", "/answers", params={"callback_id": callback_id}, body={"message": body})
                except (requests.RequestException, max_api.InvalidResponse) as error:
                    if response_status(error) == 429:
                        raise
                    callback_id = None
            if not callback_id:
                max_api.request("PUT", "/messages", params={"message_id": row["mid"]}, body=body)
            record_panel(row, row["mid"], rendered=True)
    except (requests.RequestException, max_api.InvalidResponse) as error:
        if row["mid"] and panel_missing(error):
            with database.get_connection(write=True) as conn:
                conn.execute("""
                    UPDATE panels SET mid=NULL,callback_id=NULL,dirty=1,attempts=0,next_attempt=0 WHERE user_id=?
                """, (row["user_id"],))
        else:
            defer_panel(row, error)
    return True


def next_delivery(endpoint):
    with database.get_connection(write=True) as conn:
        row = conn.execute("""
            SELECT * FROM outbox WHERE endpoint=? AND status='pending' AND next_attempt<=?
            ORDER BY id LIMIT 1
        """, (endpoint, bot.now())).fetchone()
        if row and endpoint == "answers":
            conn.execute("UPDATE outbox SET status='sending' WHERE id=?", (row["id"],))
    if not row:
        return False
    parameter = "callback_id" if endpoint == "answers" else "user_id"
    try:
        data = max_api.request("POST", "/" + endpoint, params={parameter: row["recipient"]}, body=json.loads(row["body"]))
        if endpoint == "messages":
            max_api.post_id(data)
    except Exception as error:
        attempt = row["attempts"] + 1
        code = error_code(error)
        finished = attempt >= 8 or response_status(error) in {400, 403, 404, 405, 413, 422}
        with database.get_connection(write=True) as conn:
            conn.execute("""
                UPDATE outbox SET status=?, attempts=?, next_attempt=?, error=?, finished_at=? WHERE id=?
            """, ("failed" if finished else "pending", attempt, bot.now() + wait_before_retry(attempt, error),
                  code, bot.now() if finished else None, row["id"]))
        log.warning("delivery_failed job=%s endpoint=%s attempt=%s terminal=%s error=%s",
                    row["id"], endpoint, attempt, finished, code)
    else:
        with database.get_connection(write=True) as conn:
            conn.execute("""
                UPDATE outbox SET status='sent', body=NULL, recipient='', error=NULL, finished_at=? WHERE id=?
            """, (bot.now(), row["id"]))
    return True


def prune():
    cutoff = bot.now() - THIRTY_DAYS
    with database.get_connection(write=True) as conn:
        conn.execute("DELETE FROM join_feedback WHERE expires<=?", (bot.now(),))
        conn.execute("DELETE FROM drafts WHERE expires<=?", (bot.now(),))
        conn.execute("DELETE FROM confirmations WHERE expires<=?", (bot.now(),))
        conn.execute("DELETE FROM inbox WHERE status IN ('done','failed') AND received_at<?", (cutoff,))
        conn.execute("DELETE FROM outbox WHERE status IN ('sent','failed') AND finished_at<?", (cutoff,))


def metrics():
    with database.get_connection() as conn:
        result = {
            table: dict(conn.execute(f"SELECT status,COUNT(*) FROM {table} GROUP BY status"))
            for table in ("inbox", "outbox", "giveaways")
        }
        for table, column in (("inbox", "received_at"), ("outbox", "created_at")):
            oldest = conn.execute(f"SELECT MIN({column}) FROM {table} WHERE status='pending'").fetchone()[0]
            result[f"{table}_oldest_pending_seconds"] = bot.now() - oldest if oldest is not None else 0
        result["panels_pending"] = conn.execute("SELECT COUNT(*) FROM panels WHERE dirty=1").fetchone()[0]
        result["panels_failed"] = conn.execute("SELECT COUNT(*) FROM panels WHERE dirty=0 AND error IS NOT NULL").fetchone()[0]
        result["overdue_giveaways"] = conn.execute("""
            SELECT COUNT(*) FROM giveaways
            WHERE (status='open' AND end_at<=?) OR status='closing'
        """, (bot.now(),)).fetchone()[0]
    return result


def validate_webhook_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.port is not None or parsed.path != "/webhook" or parsed.query or parsed.fragment):
        raise ValueError("Укажи URL вида https://example.org/webhook без порта и параметров")


def register_webhook(url):
    validate_worker()
    validate_webhook()
    validate_webhook_url(url)
    result = max_api.request("POST", "/subscriptions", body={
        "url": url, "secret": WEBHOOK_SECRET,
        "update_types": ["bot_started", "message_created", "message_callback"],
    })
    if result.get("success") is not True:
        raise max_api.InvalidResponse("MAX не подтвердил подписку")


def ensure_fixed_webhook(url):
    from dev_tunnel import subscriptions

    validate_webhook_url(url)
    active = subscriptions()
    if url in active:
        log.info("Вебхук MAX уже зарегистрирован: %s", url)
        return
    if active:
        raise RuntimeError("У бота уже настроен другой вебхук MAX. Подписки не изменены.")
    register_webhook(url)
    log.info("Вебхук MAX зарегистрирован: %s", url)


def run_worker(*, with_webhook=False):
    validate_worker()
    if DEV_TUNNEL and not with_webhook:
        raise SystemExit("DEV_TUNNEL запускается командой python bot.py без аргументов")
    if with_webhook:
        validate_webhook()
        if WEBHOOK_URL:
            validate_webhook_url(WEBHOOK_URL)
    lock_path = Path(database.DB_NAME).with_suffix(".worker.lock")
    with ExitStack() as stack:
        stack.enter_context(worker_lock(lock_path))
        database.init_db()
        with database.get_connection(write=True) as conn:
            conn.execute("UPDATE outbox SET status='pending',attempts=attempts+1 WHERE status='sending'")
        stop = threading.Event()
        serving = False

        def shutdown(signum, frame):
            stop.set()
            if serving:
                raise KeyboardInterrupt

        def loop(work, interval):
            while not stop.is_set():
                try:
                    if work():
                        continue
                except Exception:
                    log.exception("worker_iteration_failed job=%s", threading.current_thread().name)
                stop.wait(interval)

        signals = [signal.SIGTERM, signal.SIGINT]
        if os.name == "nt":
            signals.append(signal.SIGBREAK)
        for sig in signals:
            previous = signal.signal(sig, shutdown)
            stack.callback(signal.signal, sig, previous)
        http, http_thread = stack.enter_context(webhook_server(background=bool(DEV_TUNNEL or WEBHOOK_URL))) if with_webhook else (None, None)
        tunnel = None
        if with_webhook and WEBHOOK_URL:
            ensure_fixed_webhook(WEBHOOK_URL)
        if DEV_TUNNEL:
            from dev_tunnel import TunnelStartupError, dev_tunnel

            try:
                tunnel = stack.enter_context(dev_tunnel(http.effective_port, lock_path, stop))
            except TunnelStartupError as error:
                raise SystemExit(str(error)) from None
        if stop.is_set():
            return
        jobs = (
            ("admin-events", lambda: next_event("admin"), 0.5),
            ("joins", lambda: next_event("join"), 0.5),
            ("draws", next_draw, 1),
            ("publications", next_publication, 1),
            ("callbacks", lambda: next_delivery("answers"), 0.25),
            ("panels", next_panel, 0.2),
            ("messages", lambda: next_delivery("messages"), 0.5),
            ("retention", prune, 3600),
        )
        threads = [threading.Thread(target=loop, args=(work, interval), name=name)
                   for name, work, interval in jobs]
        started = []
        try:
            for thread in threads:
                thread.start()
                started.append(thread)
            log.info("worker_started")
            if tunnel is not None:
                while not stop.wait(0.25):
                    if tunnel.poll() is not None or not http_thread.is_alive():
                        raise RuntimeError("Тестовый туннель или приёмник остановился")
            elif http_thread is not None:
                while not stop.wait(0.25):
                    if not http_thread.is_alive():
                        raise RuntimeError("Приёмник вебхука остановился")
            elif http:
                log.info("webhook_listening url=http://127.0.0.1:%s/webhook", http.effective_port)
                if not stop.is_set():
                    serving = True
                    http.run()
            else:
                stop.wait()
        except KeyboardInterrupt:
            pass
        finally:
            serving = False
            stop.set()
            for thread in started:
                thread.join()
