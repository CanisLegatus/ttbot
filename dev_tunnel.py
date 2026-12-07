"""Opt-in local test tunnel. Never replaces an unrelated MAX subscription."""
import getpass
import hashlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import warnings
from collections import deque
from contextlib import contextmanager
from urllib.parse import urlsplit

import max_api
import requests
from config import CONFIGURED_WEBHOOK_SECRET, MAX_BOT_TOKEN

log = logging.getLogger(__name__)
HOST = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.trycloudflare\.com"
ORIGIN = re.compile(r"https://" + HOST)
BANNER = re.compile(r"\|\s*(https://" + HOST + r")\s*\|")
CALLBACK = re.compile(r"https://" + HOST + r"/webhook")


def subscriptions():
    response = max_api.request("GET", "/subscriptions")
    rows = max_api.list_field(response, "subscriptions")
    active = {}
    for row in rows:
        url, kinds = row.get("url"), row.get("update_types")
        if not isinstance(url, str) or not url or (
            kinds is not None and (not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds))
        ):
            raise max_api.InvalidResponse("MAX вернул неполные данные о подписке")
        if url in active:
            raise max_api.InvalidResponse("MAX вернул повторяющиеся адреса подписок")
        active[url] = sorted(kinds) if kinds is not None else None
    return active


def remove_subscription(url):
    response = max_api.request("DELETE", "/subscriptions", params={"url": url})
    if response.get("success") is not True:
        raise max_api.InvalidResponse("MAX не подтвердил снятие тестовой подписки")


def load_record(state, key):
    try:
        record = json.loads(state.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(record, dict):
        raise RuntimeError("Не удалось прочитать состояние тестового вебхука")
    if record.get("bot") != key:
        if record.get("previous") is not None:
            raise RuntimeError("Незавершённое переключение привязано к другому тестовому токену")
        return {}
    url = record.get("url")
    if not isinstance(url, str) or not CALLBACK.fullmatch(url):
        raise RuntimeError("Некорректный сохранённый адрес тестового туннеля")
    return record


def safe_endpoint(url):
    if not isinstance(url, str) or not url.isascii() or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise RuntimeError("Неподдерживаемый адрес предыдущего вебхука")
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname or p.username or p.password or p.port is not None or p.query or p.fragment:
        raise RuntimeError("Неподдерживаемый адрес предыдущего вебхука")
    return p


def ask_for_previous_secret(url, *, recovering=False):
    parsed = safe_endpoint(url)
    display = parsed.geturl()
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise SystemExit("Есть настроенный вебхук. Для изменения запусти бота из терминала.")
    prompt = (
        f"Предыдущее переключение не завершилось. Восстановить вебхук {display}?"
        if recovering
        else f"У тестового бота есть вебхук {display}. Временно переключить на локальный туннель?"
    )
    previous_secret = os.getenv("MAX_PREVIOUS_WEBHOOK_SECRET", "")
    configured_secret = (CONFIGURED_WEBHOOK_SECRET
                         if re.fullmatch(r"[A-Za-z0-9_-]{5,256}", CONFIGURED_WEBHOOK_SECRET) else "")
    if not previous_secret and configured_secret:
        prompt += " Если прежний секрет совпадает с MAX_WEBHOOK_SECRET, ответь «да»; иначе «секрет»."
    try:
        answer = input(prompt + " [д/Н/секрет] ")
        answer = answer.strip().casefold()
        if answer not in {"д", "да", "y", "yes", "секрет", "secret"}:
            raise SystemExit("Подписки MAX оставлены без изменений.")
        # MAX does not return the previous secret in GET /subscriptions.
        secret = (previous_secret or configured_secret) if answer not in {"секрет", "secret"} else ""
        if not secret:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                secret = getpass.getpass("Секрет прежнего вебхука (для восстановления; Enter отменяет): ")
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        raise SystemExit("Подписки MAX оставлены без изменений.") from None
    if not re.fullmatch(r"[A-Za-z0-9_-]{5,256}", secret):
        raise SystemExit("Секрет не указан или некорректен. Подписки MAX не изменены.")
    return secret


def restore_previous(url, kinds, secret):
    body = {"url": url, "secret": secret}
    if kinds is not None:
        body["update_types"] = kinds
    result = max_api.request("POST", "/subscriptions", body=body)
    if result.get("success") is not True:
        raise max_api.InvalidResponse("MAX не подтвердил восстановление прежней подписки")


def rollback_switch(state, temporary, previous, secret):
    old_url, old_kinds = previous
    safe_endpoint(old_url)
    active = subscriptions()
    if active.keys() - {temporary, old_url} or (old_url in active and active[old_url] != old_kinds):
        raise RuntimeError("Подписки поменялись; автоматическое восстановление отменено")
    if old_url not in active and secret is None:
        raise RuntimeError("Для восстановления нужен секрет прежнего вебхука")
    if temporary in active:
        remove_subscription(temporary)
    if old_url not in active:
        restore_previous(old_url, old_kinds, secret)
    state.unlink(missing_ok=True)
    log.info("Предыдущая подписка MAX восстановлена")


def prepare_switch(state, key):
    record = load_record(state, key)
    owned = record.get("url")
    active = subscriptions()
    if record.get("previous") is not None:
        url, kinds = record["previous"]
        safe_endpoint(url)
        if kinds is not None and (not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds)):
            raise RuntimeError("Некорректный список событий предыдущего вебхука")
        if active.keys() - {owned, url} or (url in active and active[url] != kinds):
            raise RuntimeError("Подписки поменялись; восстановление отменено")
        if owned not in active and url in active:
            state.unlink(missing_ok=True)
        else:
            secret = None if url in active else ask_for_previous_secret(url, recovering=True)
            rollback_switch(state, owned, (url, kinds), secret)
            raise SystemExit("Прежняя подписка восстановлена. Для нового теста запусти бота ещё раз.")
    foreign = {url: kinds for url, kinds in active.items() if url != owned}
    if len(foreign) > 1:
        raise SystemExit("Найдено несколько чужих вебхуков; подписки MAX не изменены.")
    previous = next(iter(foreign.items()), None)
    secret = ask_for_previous_secret(previous[0]) if previous else None
    if owned in active:
        remove_subscription(owned)
    return previous, secret


class TunnelStartupError(RuntimeError):
    pass


def read_origin(pipe, found, diagnostics=None):
    for line in pipe:
        field = line.strip()
        if field and diagnostics is not None:
            diagnostics.append(field[:1000])
        match = BANNER.search(field)
        origin = match.group(1) if match else field
        if ORIGIN.fullmatch(origin) and found.empty():
            try:
                found.put_nowait(origin)
            except queue.Full:
                pass


def wait_origin(process, found, stop):
    end = time.monotonic() + 30
    while time.monotonic() < end and not stop.is_set():
        if process.poll() is not None:
            raise RuntimeError("cloudflared завершился до выдачи публичного адреса")
        try:
            return found.get(timeout=0.25)
        except queue.Empty:
            continue
    raise RuntimeError("Не получен публичный адрес cloudflared")


def wait_ready(url, process, stop):
    end = time.monotonic() + 25
    while time.monotonic() < end and not stop.is_set() and process.poll() is None:
        try:
            # GET is intentionally rejected by this webhook. No tokens or
            # secrets are sent in the readiness probe.
            with requests.get(url, timeout=(2, 2), allow_redirects=False) as response:
                if response.status_code == 405:
                    return
        except requests.RequestException:
            pass
        stop.wait(0.5)
    raise RuntimeError("Публичный адрес туннеля не отвечает от имени локального вебхука")


def save_owned(state, key, url, previous=None):
    temp = state.with_suffix(".tmp")
    temp.write_text(json.dumps({"bot": key, "url": url, "previous": previous}), encoding="utf-8")
    temp.replace(state)


@contextmanager
def dev_tunnel(port, lock_path, stop):
    from service import register_webhook

    state = lock_path.with_suffix(".dev-webhook.json")
    key = hashlib.sha256(MAX_BOT_TOKEN.encode()).hexdigest()
    previous, secret = prepare_switch(state, key)
    if stop.is_set():
        raise RuntimeError("Запуск туннеля остановлен")

    from tunnel_binary import bundled_cloudflared

    binary = shutil.which("cloudflared") or bundled_cloudflared()
    private_keys = {"MAX_BOT_TOKEN", "MAX_DEV_BOT_TOKEN", "MAX_WEBHOOK_SECRET", "MAX_PREVIOUS_WEBHOOK_SECRET"}
    child_env = {name: val for name, val in os.environ.items() if name.upper() not in private_keys}
    process = subprocess.Popen(
        [binary, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
        env=child_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
    )
    reader = None
    diagnostics = deque(maxlen=16)
    url = None
    attempted = False
    try:
        found = queue.Queue(maxsize=1)
        reader = threading.Thread(target=read_origin, args=(process.stdout, found, diagnostics), daemon=True)
        reader.start()
        try:
            url = wait_origin(process, found, stop) + "/webhook"
            wait_ready(url, process, stop)
        except RuntimeError as error:
            code = process.poll()
            if code is not None:
                reader.join(timeout=1)
            lines = diagnostics.copy()
            detail = "\n".join(list(lines)[-8:])
            for value in (MAX_BOT_TOKEN, CONFIGURED_WEBHOOK_SECRET,
                          os.getenv("MAX_PREVIOUS_WEBHOOK_SECRET", "")):
                if value:
                    detail = detail.replace(value, "[скрыто]")
            detail = "".join(c if c.isprintable() or c == "\n" else "?" for c in detail)
            message = str(error) + (f" (код выхода {code})" if code is not None else "")
            if detail:
                message += "\nПоследние сообщения cloudflared:\n" + detail
            raise TunnelStartupError(message) from None
        expected = dict([previous]) if previous else {}
        if subscriptions() != expected:
            raise RuntimeError("За время запуска подписки MAX изменились; они оставлены как есть")
        if stop.is_set():
            raise RuntimeError("Запуск туннеля остановлен")
        save_owned(state, key, url, previous)
        attempted = True
        if previous:
            remove_subscription(previous[0])
        register_webhook(url)
        log.info("dev_webhook_registered url=%s", url)
        yield process
    finally:
        try:
            if attempted and previous:
                rollback_switch(state, url, previous, secret)
            elif attempted and url in subscriptions():
                remove_subscription(url)
                state.unlink(missing_ok=True)
        except Exception as error:
            log.warning("Не удалось восстановить подписки MAX; проверь при следующем запуске (%s)",
                        type(error).__name__)
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            if reader is not None:
                reader.join(timeout=3)
            process.stdout.close()
