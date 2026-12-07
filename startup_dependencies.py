"""Prepare the local Python environment before importing the bot."""
import importlib
import importlib.util
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
REQUIRED = (
    "certifi", "charset_normalizer", "dotenv", "idna",
    "requests", "truststore", "urllib3", "waitress",
) + (("tzdata",) if os.name == "nt" else ())


def missing_dependencies():
    return [name for name in REQUIRED if importlib.util.find_spec(name) is None]


def ensure_dependencies():
    missing = missing_dependencies()
    if not missing:
        return

    venv = ROOT / ".venv"
    venv_python = (venv / "Scripts" / "python.exe" if os.name == "nt"
                   else venv / "bin" / "python")
    try:
        if sys.prefix == sys.base_prefix:
            print("Подготавливаю локальное окружение Python…", file=sys.stderr, flush=True)
            if not venv_python.is_file():
                subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
            argv = [str(venv_python), str(ROOT / "bot.py"), *sys.argv[1:]]
            if os.name == "nt":
                raise SystemExit(subprocess.call(argv))
            os.execv(argv[0], argv)

        print("Устанавливаю недостающие зависимости: " + ", ".join(missing),
              file=sys.stderr, flush=True)
        subprocess.run(
            [sys.executable, "-m", "pip", "--disable-pip-version-check", "install",
             "-r", str(ROOT / "requirements.txt")],
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(
            "Не удалось подготовить зависимости. Проверь сообщения установки выше."
        ) from error

    importlib.invalidate_caches()
    if missing_dependencies():
        raise SystemExit("Зависимости не появились в текущем окружении Python.")
