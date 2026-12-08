import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime

from config import DB_PATH, DISPLAY_TZ

DB_NAME = DB_PATH


@contextmanager
def get_connection(*, write=False):
    connection = sqlite3.connect(DB_NAME, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        if write:
            connection.execute("BEGIN IMMEDIATE")
        with connection:
            yield connection
    finally:
        connection.close()


def init_db():
    with get_connection() as conn:
        conn.execute("PRAGMA journal_mode = WAL")

    with get_connection(write=True) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1, 2, 3, 4, 5, 6):
            raise RuntimeError(f"Неизвестная версия схемы SQLite: {version}")
        if version == 0:
            migrate_v1(conn)
        if version < 2:
            migrate_v2(conn)
        if version < 3:
            migrate_v3(conn)
        if version < 4:
            conn.execute("ALTER TABLE panels ADD COLUMN move_to_bottom INTEGER NOT NULL DEFAULT 0")
            conn.execute("PRAGMA user_version = 4")
        if version < 5:
            conn.execute("ALTER TABLE giveaways ADD COLUMN comment_cursor INTEGER")
            conn.execute("""
                ALTER TABLE inbox ADD COLUMN actor TEXT GENERATED ALWAYS AS
                    (coalesce(json_extract(body,'$.callback.user.user_id'),
                              json_extract(body,'$.message.sender.user_id'),
                              json_extract(body,'$.user.user_id'))) VIRTUAL
            """)
            conn.execute("CREATE INDEX inbox_actor_pending ON inbox(lane,actor,id) WHERE status='pending'")
            conn.execute("PRAGMA user_version = 5")
        if version < 6:
            conn.execute("ALTER TABLE inbox ADD COLUMN comment_found INTEGER")
            conn.execute("ALTER TABLE giveaways ADD COLUMN post_url TEXT")
            conn.execute("ALTER TABLE giveaways ADD COLUMN last_join_id INTEGER")
            conn.execute("PRAGMA user_version = 6")


def migrate_v1(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS giveaways (
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
            text TEXT NOT NULL DEFAULT '', chat_id TEXT NOT NULL, end_date TEXT,
            winners_count INTEGER NOT NULL DEFAULT 1, post_id TEXT,
            require_comment INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS participants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            giveaway_id INTEGER NOT NULL REFERENCES giveaways(id),
            user_id TEXT NOT NULL, display_name TEXT, ticket_number INTEGER NOT NULL,
            joined_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(giveaway_id, user_id), UNIQUE(giveaway_id, ticket_number)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS winners (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            giveaway_id INTEGER NOT NULL REFERENCES giveaways(id),
            user_id TEXT NOT NULL, display_name TEXT, ticket_number INTEGER NOT NULL,
            place INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(giveaway_id, user_id), UNIQUE(giveaway_id, place)
        )
    """)
    # Keep the legacy columns and IDs so existing posts and tickets continue to work.
    additions = {
        "text": "TEXT NOT NULL DEFAULT ''", "end_date": "TEXT",
        "winners_count": "INTEGER NOT NULL DEFAULT 1", "post_id": "TEXT",
        "require_comment": "INTEGER NOT NULL DEFAULT 0",
        "status": "TEXT NOT NULL DEFAULT 'legacy'",
        "end_at": "INTEGER", "close_at": "INTEGER",
        "owner_id": "TEXT", "publication_started": "INTEGER", "recovery_mid": "TEXT",
        "next_attempt": "INTEGER NOT NULL DEFAULT 0",
        "attempts": "INTEGER NOT NULL DEFAULT 0", "error": "TEXT",
        "eligible_count": "INTEGER", "participant_count": "INTEGER",
    }
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(giveaways)")}
    for column, definition in additions.items():
        if column not in columns:
            conn.execute(f"ALTER TABLE giveaways ADD COLUMN {column} {definition}")

    for row in conn.execute("SELECT id, active, end_date, post_id FROM giveaways").fetchall():
        deadline = None
        if row["end_date"]:
            try:
                local = datetime.strptime(row["end_date"], "%Y-%m-%d %H:%M:%S")
                deadline = int(local.replace(tzinfo=DISPLAY_TZ).timestamp())
            except ValueError:
                pass
        if not row["active"]:
            status = "finished" if row["post_id"] else "legacy_inactive"
        else:
            status = "needs_deadline" if deadline is None else ("open" if row["post_id"] else "needs_post")
        conn.execute("UPDATE giveaways SET status=?, end_at=? WHERE id=?", (status, deadline, row["id"]))

    conn.execute("ALTER TABLE participants ADD COLUMN username TEXT")
    conn.execute("ALTER TABLE participants ADD COLUMN draw_eligible INTEGER CHECK (draw_eligible IN (0,1))")
    conn.execute("ALTER TABLE winners ADD COLUMN username TEXT")
    conn.execute("CREATE INDEX giveaway_work ON giveaways(status, next_attempt, end_at)")
    conn.execute("""
        CREATE TABLE drafts (
            user_id TEXT PRIMARY KEY, nonce TEXT NOT NULL,
            step TEXT NOT NULL, data TEXT NOT NULL, expires INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE confirmations (
            nonce TEXT PRIMARY KEY, user_id TEXT NOT NULL,
            giveaway_id INTEGER NOT NULL REFERENCES giveaways(id), expires INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE inbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT, event_key TEXT UNIQUE NOT NULL,
            body TEXT, received_at INTEGER NOT NULL, lane TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, next_attempt INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending', error TEXT
        )
    """)
    conn.execute("CREATE INDEX inbox_work ON inbox(lane, status, next_attempt, id)")
    conn.execute("""
        CREATE TABLE outbox (
            id INTEGER PRIMARY KEY, dedup_key TEXT UNIQUE NOT NULL, endpoint TEXT NOT NULL,
            recipient TEXT NOT NULL, body TEXT, created_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, next_attempt INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending', error TEXT, finished_at INTEGER
        )
    """)
    conn.execute("CREATE INDEX outbox_work ON outbox(status, next_attempt, id)")
    conn.execute("PRAGMA user_version = 1")


def migrate_v2(conn):
    conn.execute("""
        CREATE TABLE panels (
            user_id TEXT PRIMARY KEY, chat_id TEXT, mid TEXT,
            revision TEXT, context TEXT, body TEXT, callback_id TEXT,
            dirty INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt REAL NOT NULL DEFAULT 0, edited_at REAL NOT NULL DEFAULT 0,
            creating_revision TEXT, error TEXT
        )
    """)
    conn.execute("CREATE INDEX panels_work ON panels(dirty,next_attempt)")
    conn.execute("""
        CREATE TABLE join_feedback (
            user_id TEXT NOT NULL, giveaway_id INTEGER NOT NULL REFERENCES giveaways(id),
            text TEXT NOT NULL, expires INTEGER NOT NULL, PRIMARY KEY(user_id,giveaway_id)
        )
    """)
    conn.execute("""
        UPDATE outbox SET status='sent', body=NULL, recipient='', error=NULL, finished_at=?
        WHERE status='pending' AND endpoint='messages' AND (
            dedup_key GLOB 'event:*' OR dedup_key GLOB 'publication:*'
            OR dedup_key GLOB 'closing:*' OR dedup_key GLOB 'legacy-link:*' OR dedup_key GLOB 'ticket:*'
            OR dedup_key GLOB 'result:*:admin:*'
        )
    """, (int(time.time()),))
    conn.execute("PRAGMA user_version = 2")


def migrate_v3(conn):
    conn.execute("ALTER TABLE giveaways ADD COLUMN join_token TEXT")
    conn.execute("CREATE UNIQUE INDEX giveaways_join_token ON giveaways(join_token)")
    rows = conn.execute("SELECT id FROM giveaways").fetchall()
    conn.executemany("UPDATE giveaways SET join_token=? WHERE id=?",
                     ((secrets.token_urlsafe(18), row["id"]) for row in rows))
    conn.execute("PRAGMA user_version = 3")


def enqueue(conn, key, recipient, body, *, endpoint="messages"):
    conn.execute("""
        INSERT INTO outbox (dedup_key, endpoint, recipient, body, created_at)
        VALUES (?, ?, ?, ?, ?) ON CONFLICT(dedup_key) DO NOTHING
    """, (key, endpoint, recipient, json.dumps(body, ensure_ascii=False), int(time.time())))
