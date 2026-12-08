import re
import threading
import time

import truststore

from config import MAX_API_BASE, MAX_BOT_TOKEN

# urllib3 captures ssl.SSLContext when Requests is imported.
truststore.inject_into_ssl()
import requests

_local = threading.local()
_rate_lock = threading.Lock()
_next_request = 0.0


class InvalidResponse(RuntimeError):
    pass


def request(method, path, *, params=None, body=None):
    global _next_request
    if not hasattr(_local, "session"):
        _local.session = requests.Session()
    with _rate_lock:
        now = time.monotonic()
        slot = max(now, _next_request)
        _next_request = slot + 0.05
    time.sleep(max(0, slot - time.monotonic()))
    response = _local.session.request(
        method, MAX_API_BASE + path, params=params, json=body,
        headers={"Authorization": MAX_BOT_TOKEN},
        timeout=(4, 10), allow_redirects=False,
    )
    if 300 <= response.status_code < 400:
        raise InvalidResponse("Unexpected redirect from MAX")
    response.raise_for_status()
    try:
        data = response.json()
    except ValueError as exc:
        raise InvalidResponse("Invalid JSON from MAX") from exc
    if not isinstance(data, dict):
        raise InvalidResponse("Invalid response object from MAX")
    if data.get("success") is False:
        raise InvalidResponse("MAX reported an unsuccessful operation")
    return data


def list_field(data, key):
    values = data.get(key)
    if not isinstance(values, list) or any(not isinstance(value, dict) for value in values):
        raise InvalidResponse(f"Invalid {key} list from MAX")
    return values


def subscriptions():
    rows = list_field(request("GET", "/subscriptions"), "subscriptions")
    urls = {}
    for row in rows:
        url = row.get("url")
        if not isinstance(url, str) or not url:
            raise InvalidResponse("MAX вернул подписку без адреса")
        types = row.get("update_types")
        if types is not None and (not isinstance(types, list) or not all(isinstance(item, str) for item in types)):
            raise InvalidResponse("MAX вернул неверный список событий вебхука")
        urls[url] = types
    return urls


def bot_username():
    username = request("GET", "/me").get("username")
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", username):
        raise ValueError("MAX не вернул никнейм бота для ссылки «Участвовать».")
    return username


def post_id(data):
    message = data.get("message")
    body = message.get("body") if isinstance(message, dict) else None
    mid = body.get("mid") if isinstance(body, dict) else None
    if not isinstance(mid, str) or not mid:
        raise InvalidResponse("MAX did not return a message ID")
    return mid


def subscribed(user_id, chat_id):
    members = list_field(request("GET", f"/chats/{chat_id}/members", params={"user_ids": user_id}), "members")
    return any(str(member.get("user_id")) == user_id for member in members)


class CommentPaginationStalled(InvalidResponse):
    pass


def comment_page(mid, cutoff, upper):
    data = request("GET", f"/messages/{mid}/comments", params={"before": upper, "count": 100})
    comments = list_field(data, "messages")
    users = set()
    timestamps = []
    for comment in comments:
        timestamp = comment.get("timestamp")
        if type(timestamp) is not int or not 0 <= timestamp <= upper:
            raise InvalidResponse("Comment timestamp violates the requested interval")
        timestamps.append(timestamp)
        author = (comment.get("sender") or {}).get("user_id")
        if author is not None and timestamp < cutoff:
            users.add(str(author))
    if len(comments) < 100:
        if data.get("marker") is not None:
            raise InvalidResponse("Unexpected comment continuation")
        return users, None
    return users, min(timestamps) + 1


def commenting_users(mid, cutoff, *, stop_after=None, targets=None):
    users = set()
    upper = cutoff
    while True:
        page, following = comment_page(mid, cutoff, upper)
        users.update(page)
        if following is None or stop_after in users or (targets and targets <= users):
            return users
        if following >= upper:
            raise CommentPaginationStalled("MAX повторил границу страницы комментариев")
        upper = following
