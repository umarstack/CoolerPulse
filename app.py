"""Production entry point for CoolerPulse v1.0.0.

Handles --noconsole stdio guarding, single-instance Windows mutex enforcement,
and CLI flags (--minimized, --exit-on-close).
"""

from __future__ import annotations

import argparse
import ctypes
import io
import os
import sys

# PyInstaller --noconsole sets sys.stdout / sys.stderr to None on Windows.
# Guard stdio before importing customtkinter, which may emit font warnings to sys.stderr.
for _stream_name in ("stdout", "stderr"):
    if getattr(sys, _stream_name, None) is None:
        try:
            setattr(sys, _stream_name, open(os.devnull, "w", encoding="utf-8"))
        except OSError:
            setattr(sys, _stream_name, io.StringIO())

from coolerpulse.gui_app import CoolerPulseApp
from coolerpulse.logger import get_logger
from coolerpulse.version import APP_NAME, APP_VERSION

_LOG = get_logger("app")
_MUTEX_NAME = "Local\\CoolerPulse_SingleInstance"
_ERROR_ALREADY_EXISTS = 183


class SingleInstanceGuard:
    """Named Windows mutex preventing duplicate CoolerPulse instances."""

    def __init__(self, name: str = _MUTEX_NAME) -> None:
        self._name = name
        self._handle: int | None = None
        self.already_running: bool = False

    def acquire(self) -> bool:
        if sys.platform != "win32":
            return True
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            handle = kernel32.CreateMutexW(None, False, self._name)
            last_err = ctypes.get_last_error()
            if not handle:
                return True
            self._handle = int(handle)
            if last_err == _ERROR_ALREADY_EXISTS:
                self.already_running = True
                self.release()
                return False
            return True
        except Exception as exc:
            _LOG.warning("Single-instance mutex check skipped: %s", exc)
            return True

    def release(self) -> None:
        if self._handle is None or sys.platform != "win32":
            return
        try:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self._handle))
        except Exception:
            pass
        self._handle = None


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=f"{APP_NAME} v{APP_VERSION} — Workstation Telemetry & AIO Cooler LCD Controller."
    )
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="Start minimized in the Windows System Tray with UI suspended.",
    )
    parser.add_argument(
        "--exit-on-close",
        action="store_true",
        help="Exit the process when the main window closes instead of minimizing to tray.",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    guard = SingleInstanceGuard()
    if not guard.acquire():
        _LOG.info("Another instance of %s is already running; exiting cleanly.", APP_NAME)
        return 0

    try:
        app = CoolerPulseApp(
            start_minimized=args.minimized,
            exit_on_close=args.exit_on_close,
        )
        app.mainloop()
        return 0
    except KeyboardInterrupt:
        _LOG.info("%s stopped via KeyboardInterrupt.", APP_NAME)
        return 0
    except Exception as exc:
        _LOG.exception("Fatal unhandled error in %s: %s", APP_NAME, exc)
        return 1
    finally:
        guard.release()


if __name__ == "__main__":
    raise SystemExit(main())
