import argparse
import json
import logging
import random
import re
import secrets
import time
from datetime import datetime

if __name__ == "__main__":
    from startup_dependencies import ensure_dependencies

    ensure_dependencies()


import max_api
import panel
from config import ADMIN_IDS, CHANNEL_IDS, COMMENTS_ENABLED, DISPLAY_TZ
from database import enqueue, get_connection, init_db

log = logging.getLogger(__name__)
DRAFT_TTL = 3600
CONFIRM_TTL = 600


def now():
    return int(time.time())


def date_text(timestamp):
    return datetime.fromtimestamp(timestamp, DISPLAY_TZ).strftime("%d.%m.%Y %H:%M")


def parse_date(text):
    local = datetime.strptime(text, "%d.%m.%Y %H:%M")
    earlier = local.replace(tzinfo=DISPLAY_TZ, fold=0)
    later = local.replace(tzinfo=DISPLAY_TZ, fold=1)
    if earlier.utcoffset() != later.utcoffset():
        raise ValueError("Неоднозначное локальное время")
    timestamp = int(earlier.timestamp())
    if timestamp <= now():
        raise ValueError("Дата прошла")
    return timestamp


def button(text, payload):
    return [{"type": "callback", "text": text, "payload": payload}]


def message(text, buttons=()):
    body = {"text": text}
    if buttons:
        body["attachments"] = [{"type": "inline_keyboard", "payload": {"buttons": buttons}}]
    return body


def respond(conn, event_id, user_id, text, buttons=(), *, context="screen"):
    rows = list(buttons)
    if context != "menu" and not any(
        item["text"] in {"Назад", "❌ Отмена", "❌ Отменить"} for row in rows for item in row
    ):
        rows.extend(panel.buttons(("Назад", "menu")))
    panel.show(conn, user_id, text, rows, context=context)


def participant_home(conn, user_id, notice=None):
    tickets = conn.execute("""
        SELECT g.id,g.title,p.ticket_number FROM participants p JOIN giveaways g ON g.id=p.giveaway_id
        WHERE p.user_id=? ORDER BY p.id DESC LIMIT 10
    """, (user_id,)).fetchall()
    if notice:
        text = notice
    elif tickets:
        text = "Мои билеты\n\n" + "\n".join(
            f"Розыгрыш №{row['id']} «{row['title'][:120]}» — билет №{row['ticket_number']}"
            for row in tickets
        )
    else:
        text = "Чтобы участвовать в розыгрыше, нажми кнопку под постом в канале."
    panel.show(conn, user_id, text, panel.buttons(("Мои билеты", "participant_home")), context="participant")


def queue_join_progress(conn, event_id, update):
    callback = update.get("callback") or {}
    callback_id = callback.get("callback_id")
    if not isinstance(callback_id, str) or not callback_id:
        return
    enqueue(conn, f"callback:{event_id}", callback_id, {"notification": "⏳ Проверяю участие… Если итог не появился, нажми ещё раз."},
            endpoint="answers")
    conn.execute("""
        UPDATE outbox SET next_attempt=? WHERE dedup_key=? AND status='pending' AND attempts=0
    """, (now() + 2, f"callback:{event_id}"))


def join_answer(conn, event_id, update, text):
    callback = update["callback"]
    key = f"callback:{event_id}"
    queued = conn.execute("SELECT status,attempts FROM outbox WHERE dedup_key=?", (key,)).fetchone()
    if not queued:
        answer(conn, event_id, callback.get("callback_id"), text)
    elif queued["status"] == "pending" and queued["attempts"] == 0:
        conn.execute("UPDATE outbox SET body=?, next_attempt=0 WHERE dedup_key=?",
                     (json.dumps({"notification": text}, ensure_ascii=False), key))
    else:
        user_id = str(callback["user"]["user_id"])
        try:
            ident = giveaway_id(callback["payload"].partition(":")[2])
        except ValueError:
            return
        conn.execute("""
            INSERT INTO join_feedback (user_id,giveaway_id,text,expires)
            SELECT ?,?,?,? WHERE EXISTS (SELECT 1 FROM giveaways WHERE id=?)
            ON CONFLICT(user_id,giveaway_id) DO UPDATE SET text=excluded.text,expires=excluded.expires
        """, (user_id, ident, text, now() + 120, ident))
        current = panel.get(conn, user_id)
        if current and current["context"] == "participant":
            participant_home(conn, user_id, text)


def answer(conn, event_id, callback_id, text):
    if isinstance(callback_id, str) and callback_id:
        enqueue(conn, f"callback:{event_id}", callback_id, {"notification": text}, endpoint="answers")


def giveaway_id(text):
    if not re.fullmatch(r"[0-9]{1,19}", text):
        raise ValueError("Неверный ID")
    number = int(text)
    if not 0 < number <= 2**63 - 1:
        raise ValueError("ID вне диапазона")
    return number


def display_name(user):
    parts = [user.get("first_name"), user.get("last_name")]
    name = " ".join(part for part in parts if isinstance(part, str))
    return " ".join(name.split())[:200] or None


def publication_payload(giveaway):
    return message(giveaway["text"], [button("🎁 Участвовать", f"join_giveaway:{giveaway['id']}")])


def bind_join(giveaway, source):
    recipient = source.get("recipient") or {}
    body = source.get("body") or {}
    return (
        recipient.get("chat_type") == "channel"
        and str(recipient.get("chat_id")) == giveaway["chat_id"]
        and giveaway["post_id"] is not None
        and body.get("mid") == giveaway["post_id"]
    )


def join_status(conn, update):
    callback = update["callback"]
    user = callback["user"]
    user_id = str(user["user_id"])
    try:
        ident = giveaway_id(callback["payload"].partition(":")[2])
    except ValueError:
        return "Не удалось определить розыгрыш.", None
    row = conn.execute("SELECT * FROM giveaways WHERE id=?", (ident,)).fetchone()
    if row is None or not bind_join(row, update.get("message") or {}):
        return "Кнопка не относится к активной публикации.", None
    feedback = conn.execute("""
        SELECT text FROM join_feedback WHERE user_id=? AND giveaway_id=? AND expires>?
    """, (user_id, ident, now())).fetchone()
    if feedback:
        return feedback["text"], None
    existing = conn.execute(
        "SELECT ticket_number FROM participants WHERE giveaway_id=? AND user_id=?", (ident, user_id),
    ).fetchone()
    if existing:
        return f"Ты уже участвуешь! Твой номер: №{existing['ticket_number']}", None
    if row["status"] != "open" or now() >= row["end_at"]:
        return "Приём заявок закрыт.", None
    return None, row


def prepare_join(update):
    with get_connection() as conn:
        text, row = join_status(conn, update)
    if text:
        return text, False
    user_id = str(update["callback"]["user"]["user_id"])
    if not max_api.subscribed(user_id, row["chat_id"]):
        return "Подпишись на канал и нажми «Участвовать» ещё раз.", False
    if row["require_comment"]:
        if not COMMENTS_ENABLED:
            return "Проверка комментариев временно недоступна.", False
        users = max_api.commenting_users(
            row["post_id"], min(row["end_at"] * 1000, time.time_ns() // 1_000_000 + 1),
            stop_after=user_id,
        )
        if user_id not in users:
            return "Оставь комментарий под постом и нажми «Участвовать» ещё раз.", False
    return None, True


def apply_join(conn, event_id, update, prepared):
    text, verified = prepared
    callback = update["callback"]
    if verified:
        text, row = join_status(conn, update)
        if row:
            user = callback["user"]
            user_id = str(user["user_id"])
            username = user.get("username")
            ticket = conn.execute(
                "SELECT COALESCE(MAX(ticket_number), 0) + 1 FROM participants WHERE giveaway_id=?",
                (row["id"],),
            ).fetchone()[0]
            conn.execute("""
                INSERT INTO participants (giveaway_id,user_id,display_name,username,ticket_number)
                VALUES (?,?,?,?,?)
            """, (row["id"], user_id, display_name(user), username[:100] if isinstance(username, str) else None, ticket))
            text = f"🎉 Ты зарегистрирован в розыгрыше!\nТвой номер участника: №{ticket}"
    try:
        ident = giveaway_id(callback["payload"].partition(":")[2])
    except ValueError:
        pass
    else:
        if not verified:
            source = conn.execute("SELECT * FROM giveaways WHERE id=?", (ident,)).fetchone()
            if source and bind_join(source, update.get("message") or {}):
                conn.execute("DELETE FROM join_feedback WHERE user_id=? AND giveaway_id=?",
                             (str(callback["user"]["user_id"]), ident))
    join_answer(conn, event_id, update, text)


def draft(conn, user_id):
    return conn.execute(
        "SELECT * FROM drafts WHERE user_id=? AND expires>?", (user_id, now()),
    ).fetchone()


def set_draft(conn, user_id, nonce, step, data):
    conn.execute("""
        INSERT INTO drafts (user_id,nonce,step,data,expires) VALUES (?,?,?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET nonce=excluded.nonce, step=excluded.step, data=excluded.data, expires=excluded.expires
    """, (user_id, nonce, step, json.dumps(data, ensure_ascii=False), now() + DRAFT_TTL))


def preview(data):
    return (
        "🎁 ПРЕДПРОСМОТР РОЗЫГРЫША\n\n"
        f"Название: {data['title']}\n\n"
        f"Текст публикации:\n{data['text']}\n\n"
        f"Канал: {data['chat_id']}\n"
        f"Окончание: {date_text(data['end_at'])}\n"
        f"Количество победителей: {data['winners_count']}\n"
        f"Комментарий обязателен: {'Да' if data.get('require_comment') else 'Нет'}\n\n"
        "Проверь данные перед публикацией."
    )


def advance_draft(conn, event_id, user_id, text):
    current = draft(conn, user_id)
    if not current:
        return
    data = json.loads(current["data"])
    nonce = current["nonce"]
    step = current["step"]
    try:
        if step == "title":
            if not 1 <= len(text) <= 150:
                raise ValueError("Название должно содержать 1–150 символов.")
            data["title"] = text
            next_step = "text"
        elif step == "text":
            if not text or len(text.encode("utf-16-le")) // 2 > 3300:
                raise ValueError("Текст публикации должен содержать 1–3300 символов.")
            data["text"] = text
            next_step = "channel"
        elif step == "channel":
            if not re.fullmatch(r"-?[0-9]{1,19}", text) or not -(2**63) <= int(text) <= 2**63 - 1:
                raise ValueError("Проверь ID канала.")
            channel = str(int(text))
            if CHANNEL_IDS and channel not in CHANNEL_IDS:
                raise ValueError("Этот канал отсутствует в списке разрешённых.")
            data["chat_id"] = channel
            next_step = "date"
        elif step == "date":
            try:
                data["end_at"] = parse_date(text)
            except ValueError:
                raise ValueError("Укажи будущую дату в формате ДД.ММ.ГГГГ ЧЧ:ММ.") from None
            next_step = "winners"
        elif step == "winners":
            if not re.fullmatch(r"[0-9]{1,3}", text) or not 1 <= int(text) <= 100:
                raise ValueError("Укажи от 1 до 100 победителей.")
            data["winners_count"] = int(text)
            next_step = "comment" if COMMENTS_ENABLED else "preview"
        else:
            return
    except ValueError as exc:
        draft_screen(conn, event_id, user_id, nonce, step, data, override=str(exc))
        return
    set_draft(conn, user_id, nonce, next_step, data)
    draft_screen(conn, event_id, user_id, nonce, next_step, data)


def draft_screen(conn, event_id, user_id, nonce, step, data, *, override=None):
    prompts = {
        "title": "🎁 Начинаем создание розыгрыша!\n\nКак назовём его?",
        "text": "Отлично! Теперь отправь текст публикации.",
        "channel": "Теперь отправь ID канала MAX, в котором будет розыгрыш.",
        "date": "Канал сохранён!\n\nУкажи дату и время окончания розыгрыша.\nФормат: 25.12.2026 18:00",
        "winners": "Дата сохранена! Сколько будет победителей?",
        "comment": (
            "💬 Нужно ли требовать комментарий под публикацией?\n\n"
            "Если выберешь «Да», участник должен оставить комментарий под постом, чтобы зарегистрироваться."
        ),
    }
    if step == "preview":
        respond(conn, event_id, user_id, override or preview(data), preview_buttons(nonce), context="draft")
        return
    rows = []
    if step == "comment":
        rows.extend(panel.buttons(("✅ Да, комментарий обязателен", f"comment_yes:{nonce}"),
                                  ("Нет, без комментария", f"comment_no:{nonce}")))
    if step != "title":
        rows.extend(panel.buttons(("Назад", f"draft_back:{nonce}")))
    respond(conn, event_id, user_id, override or prompts[step], rows, context="draft")


def preview_buttons(nonce):
    return panel.buttons(("🚀 Опубликовать", f"publish:{nonce}"), ("❌ Отменить", f"cancel:{nonce}"))


def admin_draft_callback(conn, event_id, user_id, action, nonce):
    current = draft(conn, user_id)
    if not current or not secrets.compare_digest(current["nonce"], nonce):
        return "Срок действия этой кнопки истёк."
    data = json.loads(current["data"])
    if action == "cancel":
        conn.execute("DELETE FROM drafts WHERE user_id=?", (user_id,))
        menu(conn, event_id, user_id)
        return None
    if action == "draft_back":
        previous = {"title": None, "text": "title", "channel": "text", "date": "channel",
                    "winners": "date", "comment": "winners",
                    "preview": "comment" if COMMENTS_ENABLED else "winners"}[current["step"]]
        if previous:
            set_draft(conn, user_id, nonce, previous, data)
            draft_screen(conn, event_id, user_id, nonce, previous, data)
        else:
            menu(conn, event_id, user_id)
        return None
    if action in {"comment_yes", "comment_no"} and current["step"] == "comment":
        data["require_comment"] = action == "comment_yes"
        if data["require_comment"] and not COMMENTS_ENABLED:
            return "Проверка комментариев отключена."
        set_draft(conn, user_id, nonce, "preview", data)
        draft_screen(conn, event_id, user_id, nonce, "preview", data)
        return None
    if action != "publish" or current["step"] != "preview":
        return "Эта кнопка уже не действует."
    if data["end_at"] <= now():
        return "Дедлайн прошёл. Создай новый черновик."
    if CHANNEL_IDS and data["chat_id"] not in CHANNEL_IDS:
        return "Канал отсутствует в списке разрешённых."
    if data.get("require_comment") and not COMMENTS_ENABLED:
        return "Проверка комментариев отключена."
    ident = conn.execute("""
        INSERT INTO giveaways (title,text,chat_id,end_at,winners_count,require_comment,active,status,owner_id)
        VALUES (?,?,?,?,?,?,0,'pending_publication',?)
    """, (data["title"], data["text"], data["chat_id"], data["end_at"], data["winners_count"],
          int(data.get("require_comment", False)), user_id)).lastrowid
    conn.execute("DELETE FROM drafts WHERE user_id=?", (user_id,))
    log.info("publication_requested giveaway=%s admin=%s", ident, user_id)
    respond(conn, event_id, user_id, f"⏳ Публикую розыгрыш №{ident}…",
            context=f"publication:{ident}")
    return None


def menu(conn, event_id, user_id):
    respond(
        conn, event_id, user_id, "🎁 УПРАВЛЕНИЕ РОЗЫГРЫШАМИ TECH TEAM\n\nВыберите действие:",
        panel.buttons(
            ("🎁 Создать розыгрыш", "create_giveaway"),
            ("📋 Активные розыгрыши", "list:0"),
            ("👥 Участники", "choose_participants:0"),
            ("🏁 Завершить розыгрыш", "choose_finish:0"),
        ), context="menu",
    )


def help_screen(conn, event_id, user_id):
    respond(
        conn, event_id, user_id,
        "/participants ID [страница] — участники\n/results ID — итоги\n"
        "/retry_notifications ID — повтор недоставленных уведомлений\n"
        "/deadline ID ДД.ММ.ГГГГ ЧЧ:ММ — дата для старого розыгрыша\n"
        "/recover ID [ID_ПОСТА] — найти опубликованный пост\n"
        "/link_post ID ID_ПОСТА — привязать старый пост\n"
        "/retry_publication ID — повтор после отказа MAX",
    )


def list_giveaways(conn, event_id, user_id, offset, *, action="list"):
    rows = conn.execute("""
        SELECT g.id,g.title,g.end_at,g.end_date,g.winners_count,g.require_comment,
               (SELECT COUNT(*) FROM participants p WHERE p.giveaway_id=g.id) AS participants_count
        FROM giveaways g WHERE g.status IN ('open','needs_deadline','needs_post')
        ORDER BY g.id DESC LIMIT 7 OFFSET ?
    """, (offset,)).fetchall()
    if not rows:
        text = {
            "list": "📋 Сейчас нет активных розыгрышей.",
            "choose_finish": "🏁 Сейчас нет активных розыгрышей.",
            "choose_participants": "Сейчас нет активных розыгрышей.",
        }[action]
        respond(conn, event_id, user_id, text)
        return
    controls = []
    if action == "list":
        lines = ["📋 АКТИВНЫЕ РОЗЫГРЫШИ TECH TEAM", ""]
        for row in rows[:6]:
            end_date = date_text(row["end_at"]) if row["end_at"] is not None else row["end_date"] or "Не указана"
            lines.extend([
                f"🎁 Розыгрыш №{row['id']}",
                f"Название: {row['title'][:150]}",
                f"Окончание: {end_date}",
                f"Участников: {row['participants_count']}",
                f"Победителей: {row['winners_count']}",
                f"Комментарий обязателен: {'Да' if row['require_comment'] else 'Нет'}",
                "",
            ])
        text = "\n".join(lines).rstrip()
    else:
        participants = action == "choose_participants"
        text = (
            "👥 Выбери розыгрыш, участников которого хочешь посмотреть:"
            if participants else "🏁 Выбери розыгрыш, который нужно завершить:"
        )
        for row in rows[:6]:
            prefix = "🎁" if participants else "🏁"
            destination = f"participants:{row['id']}:1:{offset}" if participants else f"finish_select:{row['id']}:{offset}"
            controls.append((f"{prefix} №{row['id']} — {row['title'][:35]}", destination))
    if offset:
        controls.append(("Предыдущая", f"{action}:{max(0, offset - 6)}"))
    if len(rows) > 6:
        controls.append(("Следующая", f"{action}:{offset + 6}"))
    respond(conn, event_id, user_id, text, panel.buttons(*controls))


def details(conn, event_id, user_id, ident, offset=0):
    row = conn.execute("SELECT * FROM giveaways WHERE id=?", (ident,)).fetchone()
    if not row:
        respond(conn, event_id, user_id, "Розыгрыш не найден.")
        return
    status = row["status"]
    date = date_text(row["end_at"]) if row["end_at"] is not None else "не задан"
    actions = [("Участники", f"participants:{ident}:1")]
    if status == "finished":
        actions.append(("Итоги", f"results:{ident}:1"))
    if status in {"open", "needs_deadline", "needs_post"}:
        actions.append(("Завершить", f"finish_select:{ident}"))
    if status == "publication_uncertain":
        actions.append(("Проверить пост", f"recover_publication:{ident}"))
    if status == "publication_failed" and row["end_at"] > now():
        actions.append(("Повторить", f"retry_publication:{ident}"))
    actions.append(("Назад", f"list:{offset}"))
    respond(conn, event_id, user_id, f"Розыгрыш №{ident}\n{row['title']}\n\nДедлайн: {date}",
            panel.buttons(*actions))


def show_participants(conn, event_id, user_id, ident, page, offset=0):
    giveaway = conn.execute("SELECT title FROM giveaways WHERE id=?", (ident,)).fetchone()
    if not giveaway:
        respond(conn, event_id, user_id, "Розыгрыш не найден.")
        return
    count = conn.execute("SELECT COUNT(*) FROM participants WHERE giveaway_id=?", (ident,)).fetchone()[0]
    items = conn.execute("""
        SELECT * FROM participants WHERE giveaway_id=? ORDER BY ticket_number LIMIT 11 OFFSET ?
    """, (ident, (page - 1) * 10)).fetchall()
    if not count:
        text = f"👥 В розыгрыше «{giveaway['title']}» пока нет участников."
    else:
        lines = [f"👥 УЧАСТНИКИ РОЗЫГРЫША №{ident}", giveaway["title"], f"Всего участников: {count}", ""]
        lines.extend(
            f"№{item['ticket_number']} — {(item['display_name'] or 'Имя пока не получено')[:100]} "
            f"(ID: {item['user_id']})"
            for item in items[:10]
        )
        text = "\n".join(lines).rstrip()
    actions = []
    if page > 1:
        actions.append(("Предыдущая", f"participants:{ident}:{page - 1}:{offset}"))
    if len(items) > 10:
        actions.append(("Следующая", f"participants:{ident}:{page + 1}:{offset}"))
    actions.append(("Назад", f"choose_participants:{offset}"))
    respond(conn, event_id, user_id, text, panel.buttons(*actions))


def show_results(conn, event_id, user_id, row, page=1):
    ident = row["id"]
    if row["status"] != "finished":
        respond(conn, event_id, user_id, "Итоги ещё не готовы.", panel.buttons(("Назад", f"details:{ident}:0")))
        return
    winners = conn.execute("""
        SELECT * FROM winners WHERE giveaway_id=? ORDER BY place LIMIT 11 OFFSET ?
    """, (ident, (page - 1) * 10)).fetchall()
    actions = []
    if page > 1:
        actions.append(("Предыдущая", f"results:{ident}:{page - 1}"))
    if len(winners) > 10:
        actions.append(("Следующая", f"results:{ident}:{page + 1}"))
    actions.append(("Назад", f"details:{ident}:0"))
    total = conn.execute("SELECT COUNT(*) FROM winners WHERE giveaway_id=?", (ident,)).fetchone()[0]
    respond(conn, event_id, user_id, results_text(row, winners[:10], total), panel.buttons(*actions))


def start_closing(conn, ident, *, automatic):
    timestamp = now()
    if automatic:
        cursor = conn.execute("""
            UPDATE giveaways SET status='closing', active=0, close_at=end_at*1000,
                attempts=0, next_attempt=0, error=NULL
            WHERE id=? AND status='open' AND end_at<=?
        """, (ident, timestamp))
    else:
        cutoff = time.time_ns() // 1_000_000
        cursor = conn.execute("""
            UPDATE giveaways SET status='closing', active=0,
                close_at=min(COALESCE(end_at*1000, ?), ?), attempts=0, next_attempt=0, error=NULL
            WHERE id=? AND status IN ('open','needs_deadline','needs_post')
        """, (cutoff, cutoff, ident))
    return cursor.rowcount == 1


def admin_callback(conn, event_id, user_id, action, argument):
    if action in {"menu", "participant_home"}:
        menu(conn, event_id, user_id)
        return None
    if action == "create_giveaway":
        current = draft(conn, user_id)
        if current:
            draft_screen(conn, event_id, user_id, current["nonce"], current["step"], json.loads(current["data"]))
        else:
            nonce = secrets.token_urlsafe(18)
            set_draft(conn, user_id, nonce, "title", {})
            draft_screen(conn, event_id, user_id, nonce, "title", {})
        return None
    if action in {"list", "choose_participants", "choose_finish"} and re.fullmatch(r"[0-9]{1,6}", argument):
        list_giveaways(conn, event_id, user_id, int(argument), action=action)
        return None
    if action in {"details", "participants", "results"}:
        args = argument.split(":")
        if not 2 <= len(args) <= 3 or any(not re.fullmatch(r"[0-9]{1,6}", part) for part in args[1:]):
            raise ValueError("Неверный номер страницы")
        ident, page = giveaway_id(args[0]), int(args[1])
        if action == "details":
            details(conn, event_id, user_id, ident, page)
        elif action == "participants" and page:
            show_participants(conn, event_id, user_id, ident, page, int(args[2]) if len(args) == 3 else 0)
        elif action == "results" and page:
            row = conn.execute("SELECT * FROM giveaways WHERE id=?", (ident,)).fetchone()
            if row:
                show_results(conn, event_id, user_id, row, page)
        return None
    if action == "retry_draw":
        ident = giveaway_id(argument)
        if conn.execute("UPDATE giveaways SET next_attempt=0 WHERE id=? AND status='closing'", (ident,)).rowcount:
            respond(conn, event_id, user_id, f"⏳ Повторяю проверку розыгрыша №{ident}…", context=f"draw:{ident}")
        else:
            details(conn, event_id, user_id, ident)
        return None
    if action in {"retry_publication", "recover_publication"}:
        command = "/retry_publication" if action == "retry_publication" else "/recover"
        admin_command(conn, event_id, user_id, f"{command} {giveaway_id(argument)}")
        return None
    if action == "finish_select":
        raw_id, _, raw_offset = argument.partition(":")
        ident = giveaway_id(raw_id)
        offset = int(raw_offset) if re.fullmatch(r"[0-9]{1,6}", raw_offset) else 0
        row = conn.execute("SELECT title,status,winners_count FROM giveaways WHERE id=?", (ident,)).fetchone()
        if row is None or row["status"] not in {"open", "needs_deadline", "needs_post"}:
            return "Розыгрыш больше не открыт."
        nonce = secrets.token_urlsafe(18)
        conn.execute("DELETE FROM confirmations WHERE user_id=?", (user_id,))
        conn.execute("INSERT INTO confirmations VALUES (?,?,?,?)", (nonce, user_id, ident, now() + CONFIRM_TTL))
        count = conn.execute("SELECT COUNT(*) FROM participants WHERE giveaway_id=?", (ident,)).fetchone()[0]
        if count:
            text = (
                f"🏁 ЗАВЕРШЕНИЕ РОЗЫГРЫША №{ident}\n\n"
                f"Название: {row['title']}\nУчастников: {count}\n"
                f"Планируется победителей: {row['winners_count']}\n\n"
                "Перед завершением бот проверит комментарии, если это условие было включено."
            )
        else:
            text = f"В розыгрыше «{row['title']}» пока нет участников. Завершить его без выбора победителей?"
        respond(conn, event_id, user_id, text + "\n\nПодтвердить действие?",
                panel.buttons(("✅ Да, завершить и выбрать", f"finish_confirm:{nonce}"),
                              ("❌ Отмена", f"finish_cancel:{nonce}:{offset}")))
        return None
    if action in {"finish_confirm", "finish_cancel"}:
        nonce, _, raw_offset = argument.partition(":")
        row = conn.execute("SELECT * FROM confirmations WHERE nonce=? AND user_id=? AND expires>?",
                           (nonce, user_id, now())).fetchone()
        if not row:
            return "Подтверждение устарело."
        ident = row["giveaway_id"]
        conn.execute("DELETE FROM confirmations WHERE nonce=?", (nonce,))
        if action == "finish_cancel":
            offset = int(raw_offset) if re.fullmatch(r"[0-9]{1,6}", raw_offset) else 0
            list_giveaways(conn, event_id, user_id, offset, action="choose_finish")
            return None
        if start_closing(conn, ident, automatic=False):
            log.info("closing_requested giveaway=%s admin=%s", ident, user_id)
            respond(conn, event_id, user_id, f"⏳ Подвожу итоги розыгрыша №{ident}…", context=f"draw:{ident}")
            return None
        return "Розыгрыш уже закрыт."
    if action in {"publish", "cancel", "comment_yes", "comment_no", "draft_back"}:
        return admin_draft_callback(conn, event_id, user_id, action, argument)
    return "Эта кнопка устарела. Открой /start."


def admin_command(conn, event_id, user_id, text):
    command, *arguments = text.split(maxsplit=2)
    if command == "/start":
        menu(conn, event_id, user_id)
        return
    if command == "/help":
        help_screen(conn, event_id, user_id)
        return
    try:
        if not arguments:
            raise ValueError("Укажи номер розыгрыша.")
        ident = giveaway_id(arguments[0])
        row = conn.execute("SELECT * FROM giveaways WHERE id=?", (ident,)).fetchone()
        if not row:
            raise ValueError("Розыгрыш не найден.")
        if command == "/deadline" and len(arguments) == 2:
            if row["status"] != "needs_deadline":
                raise ValueError("У этого розыгрыша уже есть дедлайн.")
            try:
                end_at = parse_date(arguments[1])
            except ValueError:
                raise ValueError("Укажи будущую дату в формате ДД.ММ.ГГГГ ЧЧ:ММ.") from None
            conn.execute("UPDATE giveaways SET end_at=?, status=? WHERE id=?",
                         (end_at, "open" if row["post_id"] else "needs_post", ident))
            log.info("legacy_deadline_set giveaway=%s admin=%s", ident, user_id)
            reply = f"Новый дедлайн: {date_text(end_at)}."
        elif command in {"/participants", "/results"}:
            page = giveaway_id(arguments[1]) if len(arguments) == 2 else 1
            if page > 999999:
                raise ValueError("Номер страницы слишком большой.")
            if command == "/participants":
                show_participants(conn, event_id, user_id, ident, page)
            else:
                show_results(conn, event_id, user_id, row, page)
            return
        elif ((command == "/recover" and row["status"] == "publication_uncertain")
              or (command == "/link_post" and row["status"] in {"needs_post", "needs_deadline"}
                  and row["post_id"] is None and len(arguments) == 2)):
            mid = arguments[1] if len(arguments) == 2 else None
            if mid is not None and not re.fullmatch(r"(?:mid\.)?[a-zA-Z0-9_-]{1,200}", mid):
                raise ValueError("Некорректный ID поста.")
            conn.execute("""
                UPDATE giveaways SET next_attempt=0, attempts=0, recovery_mid=?, owner_id=COALESCE(owner_id, ?)
                WHERE id=?
            """, (mid, user_id, ident))
            respond(conn, event_id, user_id, f"⏳ Ищу пост розыгрыша №{ident}…", context=f"publication:{ident}")
            return
        elif command == "/retry_publication" and row["status"] == "publication_failed" and row["end_at"] > now():
            conn.execute("""
                UPDATE giveaways SET status='pending_publication', next_attempt=0, attempts=0, error=NULL WHERE id=?
            """, (ident,))
            respond(conn, event_id, user_id, f"⏳ Публикую розыгрыш №{ident}…", context=f"publication:{ident}")
            return
        elif command == "/retry_notifications" and row["status"] == "finished":
            count = conn.execute("""
                UPDATE outbox SET status='pending', attempts=0, next_attempt=0, error=NULL, finished_at=NULL
                WHERE dedup_key GLOB ? AND status='failed' AND body IS NOT NULL
            """, (f"result:{ident}:*",)).rowcount
            reply = f"Возвращено в очередь: {count}."
        else:
            raise ValueError("Команда недоступна для этого розыгрыша. Список команд: /help.")
    except ValueError as exc:
        reply = str(exc)
    respond(conn, event_id, user_id, reply)


def results_text(row, winners, total):
    lines = [f"🏆 ИТОГИ РОЗЫГРЫША №{row['id']}", row["title"], ""]
    if row["participant_count"] is not None:
        lines.extend([
            f"Всего зарегистрировано: {row['participant_count']}",
            f"Допущено после проверки: {row['eligible_count']}",
            f"Не прошли проверку комментария: {row['participant_count'] - row['eligible_count']}",
        ])
    lines.extend([f"Выбрано победителей: {total}", ""])
    if not total:
        lines.append("Подходящих участников не осталось. Победители не выбраны.")
    for winner in winners:
        name = (winner["display_name"] or "Имя не получено")[:100]
        username = f"@{winner['username'][:50]}" if winner["username"] else "Ник не указан"
        lines.extend([
            f"🏆 {winner['place']}-е место: {name}",
            f"Ник: {username}",
            f"Номер участника: №{winner['ticket_number']}",
            f"ID: {winner['user_id']}",
            "",
        ])
    return "\n".join(lines).rstrip()


def complete_draw(row):
    ident = row["id"]
    with get_connection() as conn:
        participants = conn.execute(
            "SELECT * FROM participants WHERE giveaway_id=? ORDER BY ticket_number", (ident,),
        ).fetchall()
    eligible = participants
    if row["require_comment"] and participants:
        if not COMMENTS_ENABLED:
            raise RuntimeError("Проверка комментариев отключена")
        users = max_api.commenting_users(row["post_id"], row["close_at"])
        eligible = [participant for participant in participants if participant["user_id"] in users]
    count = max(0, min(row["winners_count"], len(eligible)))
    selected = random.SystemRandom().sample(eligible, count)
    with get_connection(write=True) as conn:
        cursor = conn.execute("""
            UPDATE giveaways SET status='finished', participant_count=?, eligible_count=?, error=NULL
            WHERE id=? AND status='closing'
        """, (len(participants), len(eligible), ident))
        if cursor.rowcount != 1:
            return
        eligible_ids = {participant["id"] for participant in eligible}
        conn.executemany("UPDATE participants SET draw_eligible=? WHERE id=?",
                         ((int(participant["id"] in eligible_ids), participant["id"]) for participant in participants))
        for place, winner in enumerate(selected, start=1):
            conn.execute("""
                INSERT INTO winners (giveaway_id,user_id,display_name,username,ticket_number,place) VALUES (?,?,?,?,?,?)
            """, (ident, winner["user_id"], winner["display_name"], winner["username"], winner["ticket_number"], place))
            enqueue(conn, f"result:{ident}:winner:{winner['user_id']}", winner["user_id"], message(
                "🏆 ПОЗДРАВЛЯЕМ!\n\n"
                "Ты стал победителем розыгрыша Tech Team!\n\n"
                f"Розыгрыш: {row['title']}\n"
                f"Твоё место: {place}\n"
                f"Твой номер участника: №{winner['ticket_number']}\n\n"
                "Чтобы узнать, как получить свой приз, свяжись с организаторами Tech Team.\n\n"
                "Поздравляем с победой!",
            ))
        finished = conn.execute("SELECT * FROM giveaways WHERE id=?", (ident,)).fetchone()
        for admin in sorted(ADMIN_IDS):
            current = panel.get(conn, admin)
            if current and current["context"] == f"draw:{ident}":
                show_results(conn, None, admin, finished)
    log.info("draw_finished giveaway=%s participants=%s eligible=%s winners=%s", ident, len(participants), len(eligible), count)


def prepare_update(update):
    if update.get("update_type") == "message_callback":
        source = update.get("callback") or {}
        payload = source.get("payload")
        user = source.get("user") or {}
        if (
            type(user.get("user_id")) is int and user["user_id"] > 0
            and isinstance(payload, str) and payload.startswith("join_giveaway:")
        ):
            return prepare_join(update)
    return None


def handle_update(conn, event_id, update, prepared):
    kind = update.get("update_type")
    source = update.get("message") or {}
    recipient = source.get("recipient") or {}
    if kind == "bot_started":
        user = update.get("user") or {}
        if type(user.get("user_id")) is int and user["user_id"] > 0:
            user_id = str(user["user_id"])
            panel.remember_chat(conn, user_id, update.get("chat_id"))
            if user_id in ADMIN_IDS:
                menu(conn, event_id, user_id)
            else:
                participant_home(conn, user_id)
        return
    if kind == "message_created":
        user = source.get("sender") or {}
        user_id = str(user.get("user_id"))
        text = (source.get("body") or {}).get("text")
        if recipient.get("chat_type") != "dialog" or not isinstance(text, str) or not text.strip():
            return
        text = text.strip()
        if user_id in ADMIN_IDS:
            panel.remember_chat(conn, user_id, recipient.get("chat_id"))
            if text.startswith("/"):
                admin_command(conn, event_id, user_id, text)
            else:
                current = panel.get(conn, user_id)
                if current and current["context"] == "draft":
                    advance_draft(conn, event_id, user_id, text)
        elif text in {"/start", "/tickets"} and type(user.get("user_id")) is int:
            panel.remember_chat(conn, user_id, recipient.get("chat_id"))
            participant_home(conn, user_id)
        return
    if kind != "message_callback":
        return
    callback = update.get("callback") or {}
    user = callback.get("user") or {}
    user_id = str(user.get("user_id"))
    payload = callback.get("payload")
    callback_id = callback.get("callback_id")
    if not isinstance(payload, str):
        return
    if payload.startswith("join_giveaway:"):
        if prepared is not None:
            apply_join(conn, event_id, update, prepared)
        return
    if recipient.get("chat_type") != "dialog" or type(user.get("user_id")) is not int:
        log.info("button_ignored event=%s reason=not_private_panel", event_id)
        return
    if str(recipient.get("user_id")) != user_id:
        remembered = panel.get(conn, user_id)
        if not remembered or not remembered["chat_id"] or str(recipient.get("chat_id")) != remembered["chat_id"]:
            log.info("button_ignored event=%s reason=private_chat_mismatch", event_id)
            return
    match = panel.active(conn, user_id, (source.get("body") or {}).get("mid"), payload)
    if not match:
        log.info("button_ignored event=%s reason=stale_panel", event_id)
        answer(conn, event_id, callback_id, "Эта кнопка устарела. Открой /start.")
        return
    current, command = match
    action, _, argument = command.partition(":")
    panel.remember_chat(conn, user_id, recipient.get("chat_id"))
    if user_id not in ADMIN_IDS:
        if action != "participant_home":
            return
        participant_home(conn, user_id)
        reply = None
    else:
        try:
            reply = admin_callback(conn, event_id, user_id, action, argument)
        except ValueError:
            reply = "Не удалось определить розыгрыш."
    updated = panel.get(conn, user_id)
    if updated["revision"] != current["revision"]:
        panel.attach_callback(conn, user_id, updated["revision"], callback_id)
    elif reply:
        answer(conn, event_id, callback_id, reply)


def main():
    from service import metrics, register_webhook, run_worker

    parser = argparse.ArgumentParser(description="Бот розыгрышей MAX")
    parser.add_argument("command", nargs="?", choices=["worker", "migrate", "status", "register-webhook"])
    parser.add_argument("url", nargs="?", help="Публичный HTTPS-адрес для команды register-webhook")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.command == "register-webhook":
        if not args.url:
            parser.error("register-webhook требует публичный HTTPS-адрес")
        register_webhook(args.url)
        print("MAX подтвердил подписку на вебхук.")
    elif args.command == "status":
        print(json.dumps(metrics(), ensure_ascii=False, indent=2))
    elif args.command == "migrate":
        init_db()
    else:
        run_worker(with_webhook=args.command is None)


if __name__ == "__main__":
    main()
