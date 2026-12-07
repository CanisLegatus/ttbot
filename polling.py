"""Receive MAX updates without exposing a local HTTP endpoint."""
import hashlib
import logging
import sqlite3

import requests

import database
import max_api
from config import MAX_BOT_TOKEN
from max_api import subscriptions
from webhook import persist_update

log = logging.getLogger(__name__)


class Poller:
    def __init__(self):
        if subscriptions():
            raise SystemExit(
                "У этого бота уже есть вебхук MAX. Polling не запускается. "
                "Укажи его адрес в MAX_WEBHOOK_URL или используй токен отдельного "
                "тестового бота без вебхука. Подписки не изменены."
            )
        self.key = hashlib.sha256(MAX_BOT_TOKEN.encode()).hexdigest()
        with database.get_connection(write=True) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS polling_cursor (
                    bot TEXT PRIMARY KEY, marker INTEGER NOT NULL
                )""")
            row = conn.execute("SELECT marker FROM polling_cursor WHERE bot=?", (self.key,)).fetchone()
        self.marker = row["marker"] if row is not None else None

    def poll_once(self):
        params = {"timeout": 5, "limit": 100}
        if self.marker is not None:
            params["marker"] = self.marker
        result = max_api.request("GET", "/updates", params=params)
        updates = max_api.list_field(result, "updates")
        marker = result.get("marker")
        if marker is not None and (type(marker) is not int or not -(2**63) <= marker < 2**63):
            raise max_api.InvalidResponse("Некорректный маркер обновлений MAX")
        if any(not isinstance(update.get("update_type"), str) for update in updates):
            raise max_api.InvalidResponse("MAX вернул обновление без типа")
        advanced = marker is not None and marker != self.marker
        if updates or advanced:
            # Do not acknowledge the batch upstream until the queue and cursor are durable.
            with database.get_connection(write=True) as conn:
                for update in updates:
                    persist_update(conn, update)
                if advanced:
                    conn.execute("""
                        INSERT INTO polling_cursor (bot, marker) VALUES (?, ?)
                        ON CONFLICT(bot) DO UPDATE SET marker=excluded.marker
                    """, (self.key, marker))
        if advanced:
            self.marker = marker
        return bool(updates and advanced)

    def run(self, stop):
        log.info("MAX: polling без туннеля. Для проверки открой бота и нажми «Старт».")
        delay = 1
        while not stop.is_set():
            try:
                progress = self.poll_once()
            except requests.HTTPError as error:
                status = error.response.status_code if error.response is not None else None
                if status is not None and 400 <= status < 500 and status not in {408, 429}:
                    raise SystemExit(f"MAX отклонил polling (HTTP {status}). Проверь токен и подписки.") from None
                log.warning("MAX polling: HTTP %s, повтор через %d с", status, delay)
            except (requests.RequestException, sqlite3.Error, max_api.InvalidResponse) as error:
                log.warning("MAX polling: %s, повтор через %d с", type(error).__name__, delay)
            else:
                delay = 1
                if not progress:
                    stop.wait(0.25)
                continue
            stop.wait(delay)
            delay = min(30, delay * 2)
