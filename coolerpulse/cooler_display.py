"""Thread-safe USB-HID controller for VID=0x5131, PID=0x2007 AIO cooler LCDs.

Strictly locked to VID=0x5131, PID=0x2007, usage_page=0xFF00. Raises ValueError
for any other VID/PID so keyboards, mice, MSI RGB (0x1462), or USB relays are
never written to.

Supported 65-byte Windows HID output report profiles:
  - thunder_b2 (default, live-verified):
      buf[0]=0x00, buf[1]=0x01, buf[2]=val_int, buf[3]=unit_byte, buf[4..64]=0x00
  - oem_b1 (alternate OEM batch):
      buf[0]=0x00, buf[1]=val_int, buf[2]=unit_byte, buf[3]=0x01, buf[4..64]=0x00
where unit_byte = 0x01 only when unit is Fahrenheit ('F' / '°F'), else 0x00,
and val_int is clamped safely to [0, 125].
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from typing import Any

from coolerpulse.logger import get_logger

VENDOR_ID: int = 0x5131
PRODUCT_ID: int = 0x2007
REQUIRED_USAGE_PAGE: int = 0xFF00

REPORT_ID: int = 0x00
HEADER_BYTE: int = 0x01
REPORT_PAYLOAD_BYTES: int = 64
PACKET_LENGTH: int = 1 + REPORT_PAYLOAD_BYTES  # 65 bytes

PROFILE_THUNDER_B2: str = "thunder_b2"
PROFILE_OEM_B1: str = "oem_b1"
VALID_PROFILES: tuple[str, ...] = (PROFILE_THUNDER_B2, PROFILE_OEM_B1)

MIN_DISPLAY_VALUE: int = 0
MAX_DISPLAY_VALUE: int = 125
SLEEP_WAKE_GAP_SEC: float = 10.0
RECONNECT_BACKOFF_SEC: float = 5.0

_LOG = get_logger("cooler_display")

try:
    import hid as _hid_module  # type: ignore[import-not-found]
    _HID_IMPORT_ERROR: str | None = None
except Exception as _exc:
    _hid_module = None
    _HID_IMPORT_ERROR = f"hidapi unavailable: {_exc}"


def build_hid_packet(
    value: float,
    unit: str = "C",
    profile: str = PROFILE_THUNDER_B2,
) -> tuple[bytes, int]:
    """Construct a 65-byte Windows HID output report for the selected profile.

    Args:
        value: Finite numeric value to display (clamped safely to [0, 125]).
        unit: Metric unit ('C', '°C', 'F', '°F', or '%'). Only 'F'/'°F' sets unit_byte=0x01.
        profile: 'thunder_b2' or 'oem_b1'.

    Returns:
        (packet_65_bytes, clamped_int_value)
    """
    if profile not in VALID_PROFILES:
        raise ValueError(f"Unsupported HID profile {profile!r}; expected one of {VALID_PROFILES}")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Display value must be numeric, got {type(value).__name__}")
    if not math.isfinite(value):
        raise ValueError(f"Display value must be finite, got {value!r}")

    val_int = max(MIN_DISPLAY_VALUE, min(MAX_DISPLAY_VALUE, int(round(value))))
    unit_byte = 0x01 if unit in ("F", "°F") else 0x00

    packet = bytearray(PACKET_LENGTH)
    packet[0] = REPORT_ID
    if profile == PROFILE_THUNDER_B2:
        packet[1] = HEADER_BYTE
        packet[2] = val_int
        packet[3] = unit_byte
    else:  # PROFILE_OEM_B1
        packet[1] = val_int
        packet[2] = unit_byte
        packet[3] = HEADER_BYTE

    return bytes(packet), val_int


class CoolerDisplayController:
    """Thread-safe, sleep/wake-resilient HID driver strictly locked to 0x5131:0x2007."""

    def __init__(
        self,
        vendor_id: int = VENDOR_ID,
        product_id: int = PRODUCT_ID,
        reconnect_backoff_sec: float = RECONNECT_BACKOFF_SEC,
        sleep_wake_gap_sec: float = SLEEP_WAKE_GAP_SEC,
        hid_backend: Any | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if vendor_id != VENDOR_ID or product_id != PRODUCT_ID:
            raise ValueError(
                f"Safety violation: only VID=0x{VENDOR_ID:04X}, PID=0x{PRODUCT_ID:04X} is permitted."
            )

        self._vid = vendor_id
        self._pid = product_id
        self._backoff_sec = max(0.1, float(reconnect_backoff_sec))
        self._sleep_gap_sec = max(1.0, float(sleep_wake_gap_sec))
        self._hid = hid_backend if hid_backend is not None else _hid_module
        self._clock = clock

        self._lock = threading.Lock()
        self._device: Any | None = None
        self._device_info: dict[str, Any] | None = None
        self._last_attempt_ts: float | None = None
        self._last_tick_ts: float | None = None
        self._last_logged_state: str | None = None
        self._logged_first_tx: bool = False

        self._connected: bool = False
        self._state: str = "Disconnected"
        self._error: str | None = _HID_IMPORT_ERROR if self._hid is None else None
        self._last_value_sent: int | None = None
        self._last_unit: str = "C"
        self._last_profile: str = PROFILE_THUNDER_B2
        self._last_source: str = ""
        self._last_bytes_written: int | None = None
        self._lcd_enabled: bool = True

        if self._hid is None and _HID_IMPORT_ERROR:
            self._log_state_once("hid_import_error", _HID_IMPORT_ERROR, warning=True)

    def _log_state_once(self, state_key: str, message: str, *, warning: bool = False) -> None:
        if self._last_logged_state == state_key:
            return
        self._last_logged_state = state_key
        if warning:
            _LOG.warning("Cooler LCD: %s", message)
        else:
            _LOG.info("Cooler LCD: %s", message)

    def _select_device_info_locked(self) -> dict[str, Any] | None:
        """Enumerate strictly VID=0x5131, PID=0x2007, usage_page=0xFF00."""
        if self._hid is None:
            return None
        devices = self._hid.enumerate(self._vid, self._pid)
        for item in devices:
            if (
                item.get("vendor_id") == self._vid
                and item.get("product_id") == self._pid
                and item.get("usage_page") == REQUIRED_USAGE_PAGE
            ):
                return dict(item)
        return None

    def inspect_device(self) -> dict[str, Any]:
        """Read-only HID descriptor inspection for the UI Device Inspector (never writes)."""
        with self._lock:
            if self._hid is None:
                return {
                    "found": False,
                    "vendor_id": self._vid,
                    "product_id": self._pid,
                    "usage_page": None,
                    "usage": None,
                    "interface_number": None,
                    "manufacturer_string": "",
                    "product_string": "",
                    "serial_number": "",
                    "path": None,
                    "error": _HID_IMPORT_ERROR or "hidapi unavailable",
                }
            try:
                info = self._select_device_info_locked()
            except Exception as exc:
                return {
                    "found": False,
                    "vendor_id": self._vid,
                    "product_id": self._pid,
                    "usage_page": None,
                    "usage": None,
                    "interface_number": None,
                    "manufacturer_string": "",
                    "product_string": "",
                    "serial_number": "",
                    "path": None,
                    "error": f"HID enumeration failed: {exc}",
                }

            if info is None:
                return {
                    "found": False,
                    "vendor_id": self._vid,
                    "product_id": self._pid,
                    "usage_page": None,
                    "usage": None,
                    "interface_number": None,
                    "manufacturer_string": "",
                    "product_string": "",
                    "serial_number": "",
                    "path": None,
                    "error": (
                        f"No matching HID interface for 0x{self._vid:04X}:0x{self._pid:04X} "
                        f"(usage_page=0x{REQUIRED_USAGE_PAGE:04X})"
                    ),
                }

            raw_path = info.get("path")
            decoded_path = (
                raw_path.decode("utf-8", errors="replace")
                if isinstance(raw_path, (bytes, bytearray))
                else (str(raw_path) if raw_path is not None else None)
            )
            return {
                "found": True,
                "vendor_id": int(info.get("vendor_id", self._vid)),
                "product_id": int(info.get("product_id", self._pid)),
                "usage_page": int(info.get("usage_page", 0)),
                "usage": int(info.get("usage", 0)),
                "interface_number": info.get("interface_number"),
                "manufacturer_string": str(info.get("manufacturer_string") or ""),
                "product_string": str(info.get("product_string") or ""),
                "serial_number": str(info.get("serial_number") or ""),
                "path": decoded_path,
                "error": None,
            }

    def _close_handle_locked(self) -> None:
        if self._device is not None:
            try:
                self._device.close()
            except Exception:
                pass
            self._device = None
        self._connected = False
        self._logged_first_tx = False

    def _ensure_connected_locked(self, force: bool = False) -> bool:
        if self._device is not None and self._connected:
            return True

        if self._hid is None:
            self._state = "Unavailable"
            self._error = _HID_IMPORT_ERROR or "hidapi not installed"
            self._log_state_once("unavailable", self._error, warning=True)
            return False

        now = self._clock()
        if (
            not force
            and self._last_attempt_ts is not None
            and (now - self._last_attempt_ts) < self._backoff_sec
        ):
            return False
        self._last_attempt_ts = now

        try:
            info = self._select_device_info_locked()
        except Exception as exc:
            self._state = "Disconnected"
            self._error = f"HID enumeration failed: {exc}"
            self._log_state_once(f"enum_err:{exc}", self._error, warning=True)
            return False

        if info is None:
            self._state = "Disconnected"
            self._error = (
                f"Device 0x{self._vid:04X}:0x{self._pid:04X} "
                f"(usage_page=0x{REQUIRED_USAGE_PAGE:04X}) not found"
            )
            self._log_state_once("not_found", self._error, warning=False)
            return False

        path = info.get("path")
        dev = None
        try:
            dev = self._hid.device()
            if path:
                dev.open_path(path)
            else:
                dev.open(self._vid, self._pid)
            try:
                dev.set_nonblocking(1)
            except Exception:
                pass

            self._device = dev
            self._device_info = info
            self._connected = True
            self._logged_first_tx = False
            self._state = "Connected"
            self._error = None
            self._log_state_once(
                "connected",
                (
                    f"Connected to 0x{self._vid:04X}:0x{self._pid:04X} "
                    f"(usage_page=0x{int(info.get('usage_page') or 0):04X}, "
                    f"usage=0x{int(info.get('usage') or 0):04X}, "
                    f"interface={info.get('interface_number')})"
                ),
            )
            return True
        except Exception as exc:
            if dev is not None:
                try:
                    dev.close()
                except Exception:
                    pass
            msg = str(exc)
            is_busy = "open failed" in msg.lower() or "access" in msg.lower() or "busy" in msg.lower()
            self._state = "Busy" if is_busy else "Disconnected"
            self._error = f"Could not open 0x{self._vid:04X}:0x{self._pid:04X}: {msg}"
            self._log_state_once(f"open_err:{self._state}:{msg}", self._error, warning=True)
            return False

    def connect(self, force: bool = True) -> bool:
        """Explicitly attempt to connect to the cooler HID device."""
        with self._lock:
            return self._ensure_connected_locked(force=force)

    def send_metric(
        self,
        value: float | None,
        unit: str = "C",
        profile: str = PROFILE_THUNDER_B2,
        source_label: str = "",
        lcd_enabled: bool = True,
    ) -> dict[str, Any]:
        """Validate and send a 65-byte HID report with sleep/wake recovery."""
        with self._lock:
            self._lcd_enabled = bool(lcd_enabled)
            if not self._lcd_enabled:
                # Strict safety: guarantee zero HID writes when disabled (e.g. USB relay safety).
                if self._device is not None:
                    self._close_handle_locked()
                self._state = "Disabled"
                self._error = None
                self._log_state_once("disabled", "HID output disabled by user configuration.")
                return self._status_locked(sent=False)

            now = self._clock()
            # Sleep/wake recovery: if system slept (> 10s monotonic gap), reopen handle cleanly.
            force_reopen = False
            if self._last_tick_ts is not None and (now - self._last_tick_ts) > self._sleep_gap_sec:
                if self._device is not None:
                    _LOG.info(
                        "Cooler LCD: Detected %.1fs tick gap (sleep/wake); reopening HID handle.",
                        now - self._last_tick_ts,
                    )
                    self._close_handle_locked()
                self._last_attempt_ts = None
                force_reopen = True
            self._last_tick_ts = now

            if value is None:
                self._error = "No valid metric available for selected LCD source"
                return self._status_locked(sent=False)

            try:
                packet, display_val = build_hid_packet(value, unit=unit, profile=profile)
            except ValueError as exc:
                self._error = str(exc)
                self._log_state_once(f"invalid_metric:{exc}", self._error, warning=True)
                return self._status_locked(sent=False)

            if not self._ensure_connected_locked(force=force_reopen):
                return self._status_locked(sent=False)

            assert self._device is not None
            try:
                written = int(self._device.write(packet))
                if written <= 0:
                    raise OSError(f"HID write returned {written}")

                clean_unit = "F" if unit in ("F", "°F") else ("%" if unit == "%" else "C")
                self._last_value_sent = display_val
                self._last_unit = clean_unit
                self._last_profile = profile
                self._last_source = source_label
                self._last_bytes_written = written
                self._state = "Connected"
                self._error = None

                if not self._logged_first_tx:
                    self._logged_first_tx = True
                    src_note = f" [{source_label}]" if source_label else ""
                    _LOG.info(
                        "Cooler LCD: Live packet active -> %d %s%s (%d bytes, profile=%s).",
                        display_val,
                        clean_unit,
                        src_note,
                        written,
                        profile,
                    )
                return self._status_locked(sent=True)
            except Exception as exc:
                self._close_handle_locked()
                self._state = "Disconnected"
                self._error = f"HID write failed: {exc}"
                self._last_attempt_ts = self._clock()
                self._log_state_once(f"write_err:{exc}", self._error, warning=True)
                return self._status_locked(sent=False)

    def send_test_value(
        self,
        value: int = 42,
        unit: str = "C",
        profile: str = PROFILE_THUNDER_B2,
        lcd_enabled: bool = True,
    ) -> dict[str, Any]:
        """Built-in 1-click calibration helper (default value 42)."""
        return self.send_metric(
            value=value,
            unit=unit,
            profile=profile,
            source_label="Calibration",
            lcd_enabled=lcd_enabled,
        )

    def _status_locked(self, sent: bool | None = None) -> dict[str, Any]:
        status: dict[str, Any] = {
            "connected": self._connected,
            "state": self._state,
            "lcd_enabled": self._lcd_enabled,
            "last_value_sent": self._last_value_sent,
            "last_unit": self._last_unit,
            "last_profile": self._last_profile,
            "last_source": self._last_source,
            "last_bytes_written": self._last_bytes_written,
            "device_info": dict(self._device_info) if self._device_info else None,
            "error": self._error,
        }
        if sent is not None:
            status["sent"] = sent
        return status

    def get_status(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of cooler HID status."""
        with self._lock:
            return self._status_locked()

    def close(self, lcd_enabled: bool | None = None) -> None:
        """Gracefully send a clean 0 packet (if connected & enabled) and close handle."""
        with self._lock:
            allow_zero_tx = self._lcd_enabled if lcd_enabled is None else bool(lcd_enabled)
            was_connected = self._connected and self._device is not None
            if was_connected and allow_zero_tx:
                try:
                    zero_pkt, _ = build_hid_packet(0, unit="C", profile=self._last_profile)
                    self._device.write(zero_pkt)
                except Exception:
                    pass

            self._close_handle_locked()
            self._state = "Disconnected" if allow_zero_tx else "Disabled"
            if was_connected:
                self._log_state_once("closed", "Sent graceful shutdown packet and closed HID handle.")
