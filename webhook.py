import hashlib
import json
import logging
import re
import secrets
import sqlite3
import time

from config import WEBHOOK_SECRET, validate_webhook
import panel
from database import enqueue, get_connection

log = logging.getLogger(__name__)
MAX_BODY = 256 * 1024
EVENT_TYPES = {"message_created", "message_callback", "bot_started"}


def participation_link(update):
    kind = update.get("update_type")
    if kind == "bot_started":
        payload = update.get("payload")
        pattern = r"giveaway_([A-Za-z0-9_-]{24})"
    elif kind == "message_callback":
        callback = update.get("callback")
        payload = callback.get("payload") if isinstance(callback, dict) else None
        pattern = r"ui:[^:]+:check_join:([A-Za-z0-9_-]{24})"
    else:
        return None
    match = re.fullmatch(pattern, payload) if isinstance(payload, str) else None
    return match[1] if match else None


def identify_event(update, body):
    kind = update["update_type"]
    if kind == "message_callback":
        callback = update.get("callback")
        if isinstance(callback, dict) and isinstance(callback.get("callback_id"), str) and callback["callback_id"]:
            return kind + ":" + callback["callback_id"]
    elif kind == "message_created":
        source = update.get("message")
        if isinstance(source, dict):
            message_body = source.get("body")
            if isinstance(message_body, dict) and isinstance(message_body.get("mid"), str) and message_body["mid"]:
                return kind + ":" + message_body["mid"]
    return kind + ":" + hashlib.sha256(body.encode()).hexdigest()


def persist_update(conn, update):
    kind = update.get("update_type")
    if kind not in EVENT_TYPES:
        return
    callback = update.get("callback")
    payload = callback.get("payload") if isinstance(callback, dict) else None
    legacy_join = kind == "message_callback" and isinstance(payload, str) and payload.startswith("join_giveaway:")
    lane = "join" if legacy_join or participation_link(update) else "admin"
    body = json.dumps(update, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    key = identify_event(update, body)
    inserted = conn.execute("""
        INSERT INTO inbox (event_key,body,received_at,lane) VALUES (?,?,?,?)
        ON CONFLICT(event_key) DO NOTHING
    """, (key, body, int(time.time()), lane))

    token = participation_link(update)
    if inserted.rowcount and token and kind == "message_callback":
        callback_id = callback.get("callback_id")
        if isinstance(callback_id,str) and callback_id:
            enqueue(conn,f"progress:{inserted.lastrowid}",callback_id,{"notification":"Проверяю участие…"},endpoint="answers")
    if inserted.rowcount and token and kind == "bot_started":
        row = conn.execute("SELECT title FROM giveaways WHERE join_token=?", (token,)).fetchone()
        user_id = (update.get("user") or {}).get("user_id")
        if row and type(user_id) is int:
            panel.remember_chat(conn, str(user_id), update.get("chat_id"))
            panel.show(conn, str(user_id), f"Проверяю участие в розыгрыше «{row['title']}»…",
                       rows=panel.buttons(("Мои билеты","participant_home")),
                       context=f"join:{token}", replace_on_context_change=True)


def accept_update(update):
    if update.get("update_type") in EVENT_TYPES:
        with get_connection(write=True) as conn:
            persist_update(conn, update)


def application(environ, start_response):
    status = "200 OK"
    if environ.get("PATH_INFO") != "/webhook":
        status = "404 Not Found"
    elif environ.get("REQUEST_METHOD") != "POST":
        status = "405 Method Not Allowed"
    elif not WEBHOOK_SECRET:
        status = "503 Service Unavailable"
    elif not secrets.compare_digest(
        environ.get("HTTP_X_MAX_BOT_API_SECRET", "").encode(), WEBHOOK_SECRET.encode(),
    ):
        status = "403 Forbidden"
    else:
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
            if length > MAX_BODY:
                status = "413 Payload Too Large"
            elif length <= 0:
                status = "400 Bad Request"
            else:
                raw = environ["wsgi.input"].read(length)
                update = json.loads(raw)
                if len(raw) != length or not isinstance(update, dict) or not isinstance(update.get("update_type"), str):
                    raise ValueError("Invalid MAX update")
                accept_update(update)
        except (ValueError, RecursionError):
            status = "400 Bad Request"
        except sqlite3.Error:
            log.exception("webhook_storage_unavailable")
            status = "503 Service Unavailable"
    start_response(status, [("Content-Length", "0")])
    return [b""]


def create_app():
    validate_webhook()
    return application
