import json
import secrets


def buttons(*rows):
    return [[{"type": "callback", "text": text, "payload": action}] for text, action in rows]


def get(conn, user_id):
    return conn.execute("SELECT * FROM panels WHERE user_id=?", (user_id,)).fetchone()


def remember_chat(conn, user_id, chat_id):
    if type(chat_id) is int:
        conn.execute("""
            INSERT INTO panels (user_id,chat_id) VALUES (?,?)
            ON CONFLICT(user_id) DO UPDATE SET chat_id=excluded.chat_id
        """, (user_id, str(chat_id)))


def show(conn, user_id, text, rows=(), *, context="screen",
         replace_on_context_change=False, move_to_bottom=False):
    revision = secrets.token_urlsafe(12)
    encoded_rows = [
        [dict(item, payload=f"ui:{revision}:{item['payload']}") if "payload" in item else item for item in row]
        for row in rows
    ]
    body = {
        "text": text,
        "notify": False,
        "attachments": [{"type": "inline_keyboard", "payload": {"buttons": encoded_rows}}],
    }
    if replace_on_context_change:
        conn.execute("""
            UPDATE panels SET mid=NULL,creating_revision=NULL,edited_at=0,move_to_bottom=0
            WHERE user_id=? AND context IS NOT ?
        """, (user_id, context))
    conn.execute("""
        INSERT INTO panels(user_id,revision,context,body,dirty,move_to_bottom) VALUES (?,?,?,?,1,?)
        ON CONFLICT(user_id) DO UPDATE SET revision=excluded.revision,context=excluded.context,
            body=excluded.body,callback_id=NULL,dirty=1,attempts=0,next_attempt=0,error=NULL,
            move_to_bottom=MAX(panels.move_to_bottom,excluded.move_to_bottom)
    """, (user_id, revision, context, json.dumps(body, ensure_ascii=False), int(move_to_bottom)))


def active(conn, user_id, callback_mid, payload):
    prefix, _, tail = payload.partition(":")
    revision, _, action = tail.partition(":")
    if prefix != "ui" or not action:
        return None
    current = get(conn, user_id)
    if current and current["mid"] and callback_mid == current["mid"] and revision == current["revision"]:
        return current, action
    return None


def attach_callback(conn, user_id, revision, callback_id):
    if isinstance(callback_id, str) and callback_id:
        conn.execute("UPDATE panels SET callback_id=? WHERE user_id=? AND revision=?",
                     (callback_id, user_id, revision))
