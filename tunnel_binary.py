"""Install a verified Quick Tunnel binary in the project cache, on demand."""
import hashlib
import logging
import os
import platform
import tempfile

import requests

from config import ROOT

_RELEASE = "2026.11.2"
_ASSETS = {
    ("Linux", "amd64"): ("cloudflared-linux-amd64", "56f13335143ec0e22772963290683a84a04114a35ec64cbc794a4d39ff9bb8cf"),
    ("Linux", "arm64"): ("cloudflared-linux-arm64", "04a7b7f08bce85d56b26ffe1fdbfbb21a074495a363d16f0783c40e25b5c5281"),
    ("Windows", "amd64"): ("cloudflared-windows-amd64.exe", "555b46c85582461d189cac30d14ad05480d612613801be9f110b8ce08c5b2113"),
}
_MAX_SIZE = 100 * 1024 * 1024


def bundled_cloudflared():
    cpu = platform.machine().lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(cpu, cpu)
    try:
        asset, expected = _ASSETS[platform.system(), arch]
    except KeyError:
        raise RuntimeError("Для этой платформы нет встроенной загрузки cloudflared") from None
    cache = ROOT / ".ttbot-tools" / _RELEASE
    target = cache / asset
    if target.is_file():
        with target.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() == expected:
                return str(target)
    cache.mkdir(parents=True, exist_ok=True)
    logging.getLogger(__name__).info("Первый запуск: скачиваю cloudflared")
    pending = None
    try:
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as f:
            pending = cache / os.path.basename(f.name)
            with requests.get(
                f"https://github.com/cloudflare/cloudflared/releases/download/{_RELEASE}/{asset}",
                stream=True, timeout=(10, 30),
            ) as response:
                response.raise_for_status()
                sha = hashlib.sha256()
                size = 0
                for chunk in response.iter_content(chunk_size=65536):
                    size += len(chunk)
                    if size > _MAX_SIZE:
                        raise RuntimeError("Файл cloudflared больше ожидаемого")
                    sha.update(chunk)
                    f.write(chunk)
                if sha.hexdigest() != expected:
                    raise RuntimeError("Контрольная сумма cloudflared не совпала")
        pending.chmod(0o700)
        os.replace(pending, target)
        return str(target)
    except requests.RequestException as error:
        raise RuntimeError("Не удалось скачать cloudflared из официального релиза") from error
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
