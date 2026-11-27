"""Atomic JSON configuration persistence with strict schema validation.

Persists user preferences to %LOCALAPPDATA%/CoolerPulse/config.json using
atomic temporary-file writes (.tmp -> os.replace). Automatically recovers
to safe defaults if config.json is missing, unreadable, or corrupted.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from coolerpulse.logger import get_data_dir, get_logger

_LOG = get_logger("config")

VALID_TEMP_UNITS: tuple[str, ...] = ("C", "F")
VALID_REFRESH_SECS: tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)
VALID_LCD_SOURCES: tuple[str, ...] = (
    "Auto",
    "CPU Temp",
    "GPU Temp",
    "CPU Load %",
    "RAM Used %",
)
VALID_LCD_PROFILES: tuple[str, ...] = ("thunder_b2", "oem_b1")

CONFIG_FILENAME: str = "config.json"


def get_default_config_path() -> Path:
    """Return %LOCALAPPDATA%/CoolerPulse/config.json."""
    return get_data_dir() / CONFIG_FILENAME


@dataclass
class AppConfig:
    """Validated CoolerPulse runtime configuration."""

    temp_unit: str = "C"
    refresh_sec: float = 1.0
    lcd_source: str = "Auto"
    lcd_profile: str = "thunder_b2"
    lcd_enabled: bool = True
    close_to_tray: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Any) -> AppConfig:
        """Build a validated AppConfig from an untrusted JSON object."""
        defaults = cls()
        if not isinstance(raw, dict):
            _LOG.warning("Config root is not a JSON object; using defaults.")
            return defaults

        # temp_unit
        raw_unit = raw.get("temp_unit", defaults.temp_unit)
        temp_unit = (
            raw_unit if isinstance(raw_unit, str) and raw_unit in VALID_TEMP_UNITS else defaults.temp_unit
        )

        # refresh_sec
        raw_refresh = raw.get("refresh_sec", defaults.refresh_sec)
        refresh_sec = defaults.refresh_sec
        if not isinstance(raw_refresh, bool) and isinstance(raw_refresh, (int, float)):
            candidate = float(raw_refresh)
            if math.isfinite(candidate) and candidate in VALID_REFRESH_SECS:
                refresh_sec = candidate

        # lcd_source
        raw_source = raw.get("lcd_source", defaults.lcd_source)
        lcd_source = (
            raw_source
            if isinstance(raw_source, str) and raw_source in VALID_LCD_SOURCES
            else defaults.lcd_source
        )

        # lcd_profile
        raw_profile = raw.get("lcd_profile", defaults.lcd_profile)
        lcd_profile = (
            raw_profile
            if isinstance(raw_profile, str) and raw_profile in VALID_LCD_PROFILES
            else defaults.lcd_profile
        )

        # booleans (strict bool check so strings like "false" don't coerce to True)
        raw_lcd_en = raw.get("lcd_enabled", defaults.lcd_enabled)
        lcd_enabled = raw_lcd_en if isinstance(raw_lcd_en, bool) else defaults.lcd_enabled

        raw_tray = raw.get("close_to_tray", defaults.close_to_tray)
        close_to_tray = raw_tray if isinstance(raw_tray, bool) else defaults.close_to_tray

        return cls(
            temp_unit=temp_unit,
            refresh_sec=refresh_sec,
            lcd_source=lcd_source,
            lcd_profile=lcd_profile,
            lcd_enabled=lcd_enabled,
            close_to_tray=close_to_tray,
        )


def load_config(config_path: Path | None = None) -> AppConfig:
    """Load and validate config.json, recovering safely to defaults on any error."""
    target = config_path or get_default_config_path()
    if not target.is_file():
        return AppConfig()

    try:
        raw_text = target.read_text(encoding="utf-8-sig")
        parsed = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _LOG.warning("Failed to load %s (%s); recovering safely to defaults.", target, exc)
        return AppConfig()

    return AppConfig.from_dict(parsed)


def save_config(config: AppConfig, config_path: Path | None = None) -> bool:
    """Atomically write validated config.json via temporary file + os.replace."""
    target = config_path or get_default_config_path()
    validated = AppConfig.from_dict(config.to_dict())
    tmp_path = target.with_suffix(target.suffix + ".tmp")

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(validated.to_dict(), indent=2) + "\n"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        return True
    except OSError as exc:
        _LOG.warning("Failed to save config to %s: %s", target, exc)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return False
