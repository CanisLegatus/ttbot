import sys
import unittest
from unittest.mock import patch

import startup_dependencies as startup


class DependenciesTest(unittest.TestCase):
    def test_existing_dependencies_skip_install(self):
        with patch.object(startup, "missing_dependencies", return_value=[]), \
             patch("startup_dependencies.subprocess.run") as run:
            startup.ensure_dependencies()
        run.assert_not_called()

    def test_missing_waitress_is_installed_into_current_venv(self):
        with patch.object(startup, "missing_dependencies", side_effect=[["waitress"], []]), \
             patch("startup_dependencies.sys.prefix", "/venv"), \
             patch("startup_dependencies.sys.base_prefix", "/base"), \
             patch("startup_dependencies.subprocess.run") as run:
            startup.ensure_dependencies()
        run.assert_called_once_with(
            [sys.executable, "-m", "pip", "--disable-pip-version-check", "install",
             "-r", str(startup.ROOT / "requirements.txt")], check=True,
        )
