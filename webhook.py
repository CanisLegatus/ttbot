import hashlib
import json
import logging
import secrets
import sqlite3
import time

from config import WEBHOOK_SECRET, validate_webhook
from database import get_connection

log = logging.getLogger(__name__)
MAX_BODY = 256 * 1024
EVENT_TYPES = {"message_created", "message_callback", "bot_started"}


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
    lane = "join" if kind == "message_callback" and isinstance(payload, str) and payload.startswith("join_giveaway:") else "admin"
    body = json.dumps(update, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    key = identify_event(update, body)
    conn.execute("""
        INSERT INTO inbox (event_key,body,received_at,lane) VALUES (?,?,?,?)
        ON CONFLICT(event_key) DO NOTHING
    """, (key, body, int(time.time()), lane))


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
