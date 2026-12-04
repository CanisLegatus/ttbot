"""Opt-in local test tunnel. Never replaces an unrelated MAX subscription."""
import hashlib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager

import max_api
import requests
from config import MAX_BOT_TOKEN

log = logging.getLogger(__name__)
HOST = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.trycloudflare\.com"
ORIGIN = re.compile(r"https://" + HOST)
BANNER = re.compile(r"\|\s*(https://" + HOST + r")\s*\|")
CALLBACK = re.compile(r"https://" + HOST + r"/webhook")


def subscriptions():
    response = max_api.request("GET", "/subscriptions")
    rows = max_api.list_field(response, "subscriptions")
    if any(not isinstance(row.get("url"), str) or not row["url"] for row in rows):
        raise max_api.InvalidResponse("MAX вернул подписку без адреса")
    return {row["url"] for row in rows}


def remove_subscription(url):
    response = max_api.request("DELETE", "/subscriptions", params={"url": url})
    if response.get("success") is not True:
        raise max_api.InvalidResponse("MAX не подтвердил снятие тестовой подписки")


def load_owned(state, key):
    try:
        record = json.loads(state.read_text("utf-8"))
    except FileNotFoundError:
        return None
    if isinstance(record, dict) and record.get("bot") == key:
        url = record.get("url")
        if isinstance(url, str) and CALLBACK.fullmatch(url):
            return url
    return None


def clean_previous(state, key):
    owned = load_owned(state, key)
    active = subscriptions()
    if active - {owned}:
        raise RuntimeError("У тестового бота уже настроен другой вебхук. Туннель ничего не заменил.")
    if owned in active:
        remove_subscription(owned)


def read_origin(pipe, found):
    for line in pipe:
        field = line.strip()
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


def save_owned(state, key, url):
    temp = state.with_suffix(".tmp")
    temp.write_text(json.dumps({"bot": key, "url": url}), encoding="utf-8")
    temp.replace(state)


@contextmanager
def dev_tunnel(port, lock_path, stop):
    from service import register_webhook

    binary = shutil.which("cloudflared")
    if not binary:
        raise RuntimeError("Установи cloudflared и добавь его в PATH")
    state = lock_path.with_suffix(".dev-webhook.json")
    key = hashlib.sha256(MAX_BOT_TOKEN.encode()).hexdigest()
    clean_previous(state, key)
    if stop.is_set():
        raise RuntimeError("Запуск туннеля остановлен")

    private_keys = {"MAX_BOT_TOKEN", "MAX_DEV_BOT_TOKEN", "MAX_WEBHOOK_SECRET"}
    child_env = {name: val for name, val in os.environ.items() if name.upper() not in private_keys}
    process = subprocess.Popen(
        [binary, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
        env=child_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
    )
    reader = None
    url = None
    attempted = False
    try:
        found = queue.Queue(maxsize=1)
        reader = threading.Thread(target=read_origin, args=(process.stdout, found), daemon=True)
        reader.start()
        url = wait_origin(process, found, stop) + "/webhook"
        wait_ready(url, process, stop)
        if subscriptions():
            raise RuntimeError("За время запуска в MAX появился другой вебхук; он не изменён")
        if stop.is_set():
            raise RuntimeError("Запуск туннеля остановлен")
        save_owned(state, key, url)
        attempted = True
        register_webhook(url)
        log.info("dev_webhook_registered url=%s", url)
        yield process
    finally:
        try:
            if attempted and url in subscriptions():
                remove_subscription(url)
                state.unlink(missing_ok=True)
        except Exception as error:
            log.warning("Не удалось снять тестовую подписку; повторим при следующем запуске (%s)",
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
