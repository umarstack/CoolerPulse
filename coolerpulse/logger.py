"""Rotating file logger for CoolerPulse.

Writes structured events and errors to %LOCALAPPDATA%/CoolerPulse/logs/coolerpulse.log
(max 2 MiB, 3 backups) so the user's Desktop is never cluttered with a logs folder.
Falls back safely to <project>/logs/coolerpulse.log and finally NullHandler so
logging never crashes the application.
"""

from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from coolerpulse.version import APP_NAME

MAX_BYTES: int = 2 * 1024 * 1024  # 2 MiB
BACKUP_COUNT: int = 3
LOG_FILENAME: str = "coolerpulse.log"

_ROOT_LOGGER_NAME: str = "coolerpulse"
_configured: bool = False
_resolved_log_file: Path | None = None


def get_app_dir() -> Path:
    """Return the runtime application directory (supports PyInstaller --onefile)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_data_dir() -> Path:
    """Return the per-user writable data directory (%LOCALAPPDATA%/CoolerPulse)."""
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app and local_app.strip():
        return Path(local_app.strip()) / APP_NAME
    return Path.home() / f".{APP_NAME.lower()}"


def _is_writable_dir(directory: Path) -> bool:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".write_probe"
        probe.touch(exist_ok=True)
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _resolve_log_file() -> Path | None:
    """Prefer %LOCALAPPDATA%/CoolerPulse/logs, fallback to project logs/."""
    candidates = (
        get_data_dir() / "logs",
        get_app_dir() / "logs",
    )
    for folder in candidates:
        if _is_writable_dir(folder):
            return folder / LOG_FILENAME
    return None


def get_log_file() -> Path:
    """Return the active or expected path to coolerpulse.log."""
    if _resolved_log_file is not None:
        return _resolved_log_file
    return get_data_dir() / "logs" / LOG_FILENAME


def get_logger(name: str = _ROOT_LOGGER_NAME) -> logging.Logger:
    """Return a child logger backed by a single RotatingFileHandler."""
    global _configured, _resolved_log_file

    root = logging.getLogger(_ROOT_LOGGER_NAME)
    if not _configured:
        root.setLevel(logging.INFO)
        root.propagate = False

        log_path = _resolve_log_file()
        if log_path is not None:
            _resolved_log_file = log_path
            try:
                handler: logging.Handler = RotatingFileHandler(
                    filename=log_path,
                    maxBytes=MAX_BYTES,
                    backupCount=BACKUP_COUNT,
                    encoding="utf-8",
                    delay=True,
                )
                handler.setFormatter(
                    logging.Formatter(
                        fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S",
                    )
                )
                root.addHandler(handler)
            except OSError:
                root.addHandler(logging.NullHandler())
        else:
            root.addHandler(logging.NullHandler())

        _configured = True

    if name == _ROOT_LOGGER_NAME or name.startswith(f"{_ROOT_LOGGER_NAME}."):
        return logging.getLogger(name)
    return logging.getLogger(f"{_ROOT_LOGGER_NAME}.{name}")
