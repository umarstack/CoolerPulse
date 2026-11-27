"""Ultra-lightweight dark-mode desktop GUI for CoolerPulse v1.0.0.

Engineered for minimal background CPU and RAM:
- Suspends all Tkinter UI polling and Canvas redraws when hidden in System Tray.
- Trims unused UI pages on hide via gc.collect() + Win32 SetProcessWorkingSetSize(-1, -1, -1).
- Built-in LCD Calibration & Safety modal (Device Inspector, lcd_enabled toggle,
  Profile A/B selector, 1-click 3-second Test 42° calibration).
- Dynamic responsive storage grid supporting 1..8 fixed drives without hardcoded letters.
"""

from __future__ import annotations

import ctypes
import gc
import os
import queue
import sys
import threading
import time
import tkinter as tk
from typing import Any

import customtkinter as ctk
from PIL import Image, ImageDraw

from coolerpulse.collector import (
    collect_stats,
    evaluate_system_health,
    resolve_lcd_metric,
    warm_up_cpu,
)
from coolerpulse.config import (
    VALID_LCD_SOURCES,
    VALID_REFRESH_SECS,
    AppConfig,
    load_config,
    save_config,
)
from coolerpulse.cooler_display import (
    PRODUCT_ID,
    PROFILE_OEM_B1,
    PROFILE_THUNDER_B2,
    REQUIRED_USAGE_PAGE,
    VENDOR_ID,
    CoolerDisplayController,
)
from coolerpulse.logger import get_logger
from coolerpulse.version import APP_NAME, APP_VERSION

try:
    import pystray
    _PYSTRAY_ERROR: str | None = None
except Exception as _exc:
    pystray = None  # type: ignore[assignment]
    _PYSTRAY_ERROR = f"pystray unavailable: {_exc}"

_LOG = get_logger("gui_app")

_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_REG_VALUE = "CoolerPulse"
_LEGACY_RUN_VALUE = "PCMonitorGUI"

# Dark telemetry palette
BG_APP = "#0B101D"
BG_CARD = "#121A2D"
BG_SUBCARD = "#0F1627"
BORDER_CARD = "#202E4F"
TEXT_PRIMARY = "#EDF2FB"
TEXT_SECONDARY = "#8FA1C2"
TEXT_DIM = "#647494"
TRACK_RING = "#1C2845"

COLOR_OK = "#22C55E"
COLOR_CYAN = "#38BDF8"
COLOR_WARN = "#F59E0B"
COLOR_DANGER = "#EF4444"
COLOR_MUTED = "#475569"

PROFILE_LABELS = {
    PROFILE_THUNDER_B2: "Profile A: Thunder / Standard (buf[2])",
    PROFILE_OEM_B1: "Profile B: Alternate OEM (buf[1])",
}
LABEL_TO_PROFILE = {v: k for k, v in PROFILE_LABELS.items()}


def _trim_working_set() -> None:
    """Reclaim Python objects and trim unused Win32 UI memory pages in tray mode."""
    try:
        gc.collect()
    except Exception:
        pass
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.SetProcessWorkingSetSize.argtypes = [
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_size_t,
        ]
        kernel32.SetProcessWorkingSetSize.restype = ctypes.c_bool
        kernel32.SetProcessWorkingSetSize(
            ctypes.c_void_p(-1),
            ctypes.c_size_t(-1),
            ctypes.c_size_t(-1),
        )
    except Exception:
        pass


def _get_motherboard_name() -> str:
    """Read motherboard model from HKLM BIOS registry key (read-only, zero WMI cost)."""
    if sys.platform != "win32":
        return ""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"HARDWARE\DESCRIPTION\System\BIOS",
        ) as key:
            product, _ = winreg.QueryValueEx(key, "BaseBoardProduct")
            cleaned = " ".join(str(product).split())
            if cleaned and cleaned.lower() not in ("default string", "to be filled by o.e.m.", "none"):
                return cleaned
    except Exception:
        pass
    return ""


def is_autostart_enabled() -> bool:
    """Return True if HKCU Run\\CoolerPulse is currently registered."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, _RUN_REG_VALUE)
            return bool(str(val).strip())
    except OSError:
        return False


def set_autostart(enabled: bool) -> tuple[bool, str]:
    """Safely configure HKCU Run\\CoolerPulse and retire legacy PCMonitorGUI entry."""
    if sys.platform != "win32":
        return False, "Windows only"
    if not getattr(sys, "frozen", False):
        return False, "Available in standalone .exe only"

    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            _RUN_REG_PATH,
            0,
            winreg.KEY_SET_VALUE | winreg.KEY_READ,
        ) as key:
            # Cleanly retire any legacy startup entry so no duplicate runs on boot.
            try:
                winreg.DeleteValue(key, _LEGACY_RUN_VALUE)
                _LOG.info("Removed legacy HKCU Run entry '%s'.", _LEGACY_RUN_VALUE)
            except FileNotFoundError:
                pass

            if enabled:
                exe_path = os.path.abspath(sys.executable)
                cmd = f'"{exe_path}" --minimized'
                winreg.SetValueEx(key, _RUN_REG_VALUE, 0, winreg.REG_SZ, cmd)
                _LOG.info("Enabled Start with Windows (HKCU Run\\%s).", _RUN_REG_VALUE)
                return True, "Enabled"

            try:
                winreg.DeleteValue(key, _RUN_REG_VALUE)
                _LOG.info("Disabled Start with Windows (removed HKCU Run\\%s).", _RUN_REG_VALUE)
            except FileNotFoundError:
                pass
            return True, "Disabled"
    except OSError as exc:
        _LOG.warning("Failed to update Start with Windows registry key: %s", exc)
        return False, f"Registry error: {exc}"


def _create_tray_icon_image() -> Image.Image:
    """Generate a crisp 64x64 programmatic tray icon with zero external asset files."""
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((2, 2, size - 3, size - 3), fill=(11, 16, 29, 255), outline=(32, 46, 79, 255), width=3)
    draw.arc((10, 10, size - 11, size - 11), start=135, end=40, fill=(56, 189, 248, 255), width=6)
    draw.ellipse((25, 25, 39, 39), fill=(34, 197, 94, 255))
    return img


def _color_for_percent(pct: float | None, accent_low: str = COLOR_CYAN) -> str:
    if pct is None:
        return COLOR_MUTED
    if pct >= 85.0:
        return COLOR_DANGER
    if pct >= 68.0:
        return COLOR_WARN
    return accent_low


def _color_for_temp_c(temp_c: float | None) -> str:
    if temp_c is None:
        return COLOR_MUTED
    if temp_c >= 82.0:
        return COLOR_DANGER
    if temp_c >= 70.0:
        return COLOR_WARN
    return COLOR_OK


def _format_temp(temp_c: float | None, unit: str) -> str:
    if temp_c is None:
        return "N/A"
    if unit in ("F", "°F"):
        return f"{(temp_c * 9.0 / 5.0) + 32.0:.0f}°F"
    return f"{temp_c:.0f}°C"


def _format_net_rate(mb_s: float) -> str:
    if mb_s >= 1.0:
        return f"{mb_s:.2f} MB/s"
    return f"{mb_s * 1024.0:.0f} KB/s"


def _format_metric_unit(unit: str) -> str:
    if unit == "F":
        return "°F"
    if unit == "C":
        return "°C"
    return unit


class CircularGauge(tk.Canvas):
    """Vector 270-degree circular gauge drawn on a Tkinter Canvas."""

    def __init__(
        self,
        master: tk.Misc,
        size: int = 142,
        thickness: int = 12,
        title: str = "",
        bg_color: str = BG_CARD,
    ) -> None:
        super().__init__(
            master,
            width=size,
            height=size,
            bg=bg_color,
            highlightthickness=0,
            bd=0,
        )
        pad = thickness // 2 + 6
        bbox = (pad, pad, size - pad, size - pad)

        self._track_id = self.create_arc(
            *bbox,
            start=225,
            extent=-270,
            style=tk.ARC,
            outline=TRACK_RING,
            width=thickness,
        )
        self._value_arc_id = self.create_arc(
            *bbox,
            start=225,
            extent=0,
            style=tk.ARC,
            outline=COLOR_CYAN,
            width=thickness,
        )

        cx = size / 2
        cy = size / 2
        main_font = 20 if size >= 138 else 17
        sub_font = 9 if size >= 138 else 8

        self._value_text_id = self.create_text(
            cx,
            cy - 6,
            text="--",
            fill=TEXT_PRIMARY,
            font=("Segoe UI", main_font, "bold"),
        )
        self._sub_text_id = self.create_text(
            cx,
            cy + (17 if size >= 138 else 15),
            text=title,
            fill=TEXT_SECONDARY,
            font=("Segoe UI", sub_font, "bold"),
        )

    def update_gauge(
        self,
        fraction: float | None,
        value_text: str,
        color: str,
        subtitle: str | None = None,
    ) -> None:
        extent = 0.0 if fraction is None else (-270.0 * max(0.0, min(1.0, fraction)))
        self.itemconfigure(self._value_arc_id, extent=extent, outline=color)
        self.itemconfigure(self._value_text_id, text=value_text)
        if subtitle is not None:
            self.itemconfigure(self._sub_text_id, text=subtitle)


class SparklineCanvas(tk.Canvas):
    """Lightweight 60-point vector polyline sparkline (zero matplotlib overhead)."""

    def __init__(
        self,
        master: tk.Misc,
        height: int = 44,
        min_val: float = 0.0,
        max_val: float = 100.0,
        line_color: str = COLOR_CYAN,
        label: str = "",
    ) -> None:
        super().__init__(
            master,
            height=height,
            bg=BG_SUBCARD,
            highlightthickness=1,
            highlightbackground=BORDER_CARD,
            bd=0,
        )
        self._height = height
        self._min_val = min_val
        self._max_val = max_val
        self._line_color = line_color
        self._label = label
        self._last_points: list[float] = []
        self.bind("<Configure>", lambda _e: self._redraw())

    def update_series(self, points: list[float], line_color: str | None = None) -> None:
        self._last_points = points[-60:] if points else []
        if line_color is not None:
            self._line_color = line_color
        self._redraw()

    def _redraw(self) -> None:
        self.delete("all")
        w = max(60, self.winfo_width())
        h = max(24, self.winfo_height() or self._height)
        self.create_line(4, h / 2, w - 4, h / 2, fill="#1A2642", dash=(2, 4))

        if self._label:
            self.create_text(
                6,
                4,
                text=self._label,
                fill=TEXT_DIM,
                font=("Segoe UI", 8, "bold"),
                anchor="nw",
            )

        pts = self._last_points
        if len(pts) < 2:
            return

        span = max(1.0, self._max_val - self._min_val)
        pad_x = 4.0
        pad_y = 6.0
        usable_w = max(1.0, w - 2 * pad_x)
        usable_h = max(1.0, h - 2 * pad_y)
        n = len(pts)

        coords: list[float] = []
        for idx, val in enumerate(pts):
            x = pad_x + (idx / max(1, n - 1)) * usable_w
            norm = max(0.0, min(1.0, (val - self._min_val) / span))
            y = (h - pad_y) - (norm * usable_h)
            coords.extend((x, y))

        self.create_line(*coords, fill=self._line_color, width=2, smooth=False)


class DriveCard(ctk.CTkFrame):
    """Dynamic drive telemetry sub-card."""

    def __init__(self, master: tk.Misc, drive_label: str) -> None:
        super().__init__(
            master,
            fg_color=BG_SUBCARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=12,
        )
        self.grid_columnconfigure(0, weight=1)

        top = ctk.CTkFrame(self, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=12, pady=(8, 2))
        top.grid_columnconfigure(0, weight=1)

        self._title_lbl = ctk.CTkLabel(
            top,
            text=f"Drive {drive_label}",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        self._title_lbl.grid(row=0, column=0, sticky="w")

        self._pct_lbl = ctk.CTkLabel(
            top,
            text="--%",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_SECONDARY,
            anchor="e",
        )
        self._pct_lbl.grid(row=0, column=1, sticky="e")

        self._free_lbl = ctk.CTkLabel(
            self,
            text="-- GB free",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=COLOR_CYAN,
            anchor="w",
        )
        self._free_lbl.grid(row=1, column=0, sticky="w", padx=12, pady=(0, 1))

        self._detail_lbl = ctk.CTkLabel(
            self,
            text="-- / -- GB used",
            font=ctk.CTkFont(family="Segoe UI", size=10),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self._detail_lbl.grid(row=2, column=0, sticky="w", padx=12, pady=(0, 6))

        self._bar = ctk.CTkProgressBar(
            self,
            height=7,
            corner_radius=4,
            fg_color=TRACK_RING,
            progress_color=COLOR_OK,
        )
        self._bar.set(0.0)
        self._bar.grid(row=3, column=0, sticky="ew", padx=12, pady=(0, 9))

    def update_drive(self, drive_data: dict[str, Any]) -> None:
        label = drive_data.get("drive", "?")
        self._title_lbl.configure(text=f"Drive {label}")

        if not drive_data.get("available"):
            self._pct_lbl.configure(text="OFFLINE", text_color=COLOR_DANGER)
            self._free_lbl.configure(text="Unavailable", text_color=TEXT_DIM)
            self._detail_lbl.configure(text="Drive offline or unreadable", text_color=COLOR_DANGER)
            self._bar.set(0.0)
            self._bar.configure(progress_color=COLOR_MUTED)
            return

        pct = float(drive_data.get("percent") or 0.0)
        free_gb = float(drive_data.get("free_gb") or 0.0)
        used_gb = float(drive_data.get("used_gb") or 0.0)
        total_gb = float(drive_data.get("total_gb") or 0.0)
        color = _color_for_percent(pct, accent_low=COLOR_OK)

        self._pct_lbl.configure(text=f"{pct:.1f}%", text_color=color)
        self._free_lbl.configure(text=f"{free_gb:.1f} GB free", text_color=TEXT_PRIMARY)
        self._detail_lbl.configure(
            text=f"{used_gb:.1f} / {total_gb:.1f} GB used",
            text_color=TEXT_SECONDARY,
        )
        self._bar.set(max(0.0, min(1.0, pct / 100.0)))
        self._bar.configure(progress_color=color)


class CalibrationDialog(ctk.CTkToplevel):
    """Built-in LCD Calibration, HID Device Inspector, and USB Relay Safety modal."""

    def __init__(self, parent: CoolerPulseApp) -> None:
        super().__init__(parent)
        self._parent = parent
        self.title(f"{APP_NAME} — LCD Calibration & HID Safety")
        self.geometry("540x430")
        self.resizable(False, False)
        self.configure(fg_color=BG_APP)
        self.transient(parent)
        self.grab_set()

        self.grid_columnconfigure(0, weight=1)

        # Device Inspector Card
        insp_card = ctk.CTkFrame(
            self,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=12,
        )
        insp_card.grid(row=0, column=0, sticky="ew", padx=18, pady=(16, 10))
        insp_card.grid_columnconfigure(0, weight=1)

        hdr = ctk.CTkFrame(insp_card, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 6))
        hdr.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            hdr,
            text="HID DEVICE INSPECTOR (READ-ONLY)",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=COLOR_CYAN,
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkButton(
            hdr,
            text="Refresh",
            width=72,
            height=26,
            command=self._refresh_inspector,
            fg_color="#1E2B48",
            hover_color="#2A3C63",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        ).grid(row=0, column=1, sticky="e")

        self._insp_text = ctk.CTkLabel(
            insp_card,
            text="Inspecting HID descriptor...",
            font=ctk.CTkFont(family="Consolas", size=11),
            text_color=TEXT_PRIMARY,
            justify="left",
            anchor="w",
        )
        self._insp_text.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 12))

        # Safety & Profile Card
        ctrl_card = ctk.CTkFrame(
            self,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=12,
        )
        ctrl_card.grid(row=1, column=0, sticky="ew", padx=18, pady=(0, 10))
        ctrl_card.grid_columnconfigure(0, weight=1)

        self._enabled_var = ctk.BooleanVar(value=parent._config.lcd_enabled)
        ctk.CTkSwitch(
            ctrl_card,
            text="Enable Cooler LCD HID Output (0x5131:0x2007)",
            variable=self._enabled_var,
            command=self._on_lcd_enabled_change,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
            progress_color=COLOR_OK,
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(12, 4))

        ctk.CTkLabel(
            ctrl_card,
            text="USB Relay Safety: Disable this switch if a USB relay board shares VID:5131 PID:2007.\n"
                 "CoolerPulse also restricts writes strictly to usage_page=0xFF00.",
            font=ctk.CTkFont(family="Segoe UI", size=10),
            text_color=TEXT_SECONDARY,
            justify="left",
            anchor="w",
        ).grid(row=1, column=0, sticky="w", padx=14, pady=(0, 10))

        ctk.CTkLabel(
            ctrl_card,
            text="Firmware Packet Profile:",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_SECONDARY,
        ).grid(row=2, column=0, sticky="w", padx=14, pady=(0, 4))

        self._profile_menu = ctk.CTkOptionMenu(
            ctrl_card,
            values=list(PROFILE_LABELS.values()),
            command=self._on_profile_change,
            height=32,
            fg_color=BG_SUBCARD,
            button_color="#1F2E50",
            button_hover_color="#2B3E6B",
            dropdown_fg_color=BG_CARD,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        )
        self._profile_menu.set(PROFILE_LABELS.get(parent._config.lcd_profile, PROFILE_LABELS[PROFILE_THUNDER_B2]))
        self._profile_menu.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 12))

        # 1-Click Safe Calibration Row
        test_row = ctk.CTkFrame(self, fg_color="transparent")
        test_row.grid(row=2, column=0, sticky="ew", padx=18, pady=(4, 14))
        test_row.grid_columnconfigure(0, weight=1)

        self._test_btn = ctk.CTkButton(
            test_row,
            text="Send Test 42° to LCD (3s)",
            command=self._on_send_test,
            height=36,
            fg_color="#1D4ED8",
            hover_color="#2563EB",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
        )
        self._test_btn.grid(row=0, column=0, sticky="ew", padx=(0, 8))

        ctk.CTkButton(
            test_row,
            text="Close",
            command=self.destroy,
            width=96,
            height=36,
            fg_color="#1E2B48",
            hover_color="#2A3C63",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
        ).grid(row=0, column=1, sticky="e")

        self._test_status = ctk.CTkLabel(
            self,
            text="",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=COLOR_CYAN,
        )
        self._test_status.grid(row=3, column=0, sticky="w", padx=20, pady=(0, 10))

        self._refresh_inspector()

    def _refresh_inspector(self) -> None:
        info = self._parent._cooler.inspect_device()
        status = self._parent._cooler.get_status()
        if info.get("found"):
            summary = (
                f"Target : VID=0x{VENDOR_ID:04X}  PID=0x{PRODUCT_ID:04X}  "
                f"UsagePage=0x{info['usage_page']:04X} (Interface {info.get('interface_number')})\n"
                f"Status : {status.get('state')}   "
                f"Manufacturer: {info.get('manufacturer_string') or '(Standard HID)'}\n"
                f"Product: {info.get('product_string') or '(Digital Cooler LCD)'}"
            )
            self._insp_text.configure(text=summary, text_color=COLOR_OK)
        else:
            err = info.get("error") or f"No HID device matching 0x{VENDOR_ID:04X}:0x{PRODUCT_ID:04X} (0x{REQUIRED_USAGE_PAGE:04X})"
            self._insp_text.configure(text=f"Status: Not Detected\n{err}", text_color=COLOR_WARN)

    def _on_lcd_enabled_change(self) -> None:
        self._parent.set_lcd_enabled(bool(self._enabled_var.get()))
        self._refresh_inspector()

    def _on_profile_change(self, label: str) -> None:
        profile = LABEL_TO_PROFILE.get(label, PROFILE_THUNDER_B2)
        self._parent.set_lcd_profile(profile)
        self._test_status.configure(text=f"Active profile saved: {profile}", text_color=COLOR_CYAN)

    def _on_send_test(self) -> None:
        res = self._parent.trigger_calibration_test(42, duration_sec=3.0)
        if res.get("sent"):
            self._test_status.configure(
                text=f"Sent 42° ({res.get('last_bytes_written')} bytes, profile={res.get('last_profile')}) — holding for 3s!",
                text_color=COLOR_OK,
            )
        else:
            self._test_status.configure(
                text=f"Test skipped/failed: {res.get('error') or res.get('state')}",
                text_color=COLOR_WARN,
            )
        self._refresh_inspector()


class CpuSensorHelpDialog(ctk.CTkToplevel):
    """Lightweight info modal explaining optional LibreHardwareMonitor WMI CPU die temp."""

    def __init__(self, parent: CoolerPulseApp) -> None:
        super().__init__(parent)
        self.title(f"{APP_NAME} — Optional CPU Die Temp Setup")
        self.geometry("490x280")
        self.resizable(False, False)
        self.configure(fg_color=BG_APP)
        self.transient(parent)
        self.grab_set()

        card = ctk.CTkFrame(
            self,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=12,
        )
        card.pack(fill="both", expand=True, padx=16, pady=16)

        ctk.CTkLabel(
            card,
            text="Why does CPU Temp show 'User Mode Blocked'?",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).pack(fill="x", padx=14, pady=(14, 6))

        body = (
            "Windows 11 restricts standard user-mode apps from reading AMD Ryzen / Intel\n"
            "CPU die temperature MSR registers directly. CoolerPulse intentionally avoids\n"
            "bundling kernel drivers or fragile .NET PerformanceCounter calls.\n\n"
            "Optional: To enable live CPU Die Temp (Tctl/Tdie) automatically:\n"
            "  1. Download and run LibreHardwareMonitor (open-source, as Administrator).\n"
            "  2. Leave its default WMI sensor server enabled in the background.\n"
            "  3. CoolerPulse auto-detects root\\LibreHardwareMonitor within 45 seconds\n"
            "     and switches seamlessly to live CPU temperature — zero restarts needed."
        )
        ctk.CTkLabel(
            card,
            text=body,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_SECONDARY,
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=14, pady=(0, 12))

        ctk.CTkButton(
            card,
            text="Got It",
            command=self.destroy,
            width=100,
            height=32,
            fg_color="#1D4ED8",
            hover_color="#2563EB",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        ).pack(anchor="e", padx=14, pady=(0, 12))


class CoolerPulseApp(ctk.CTk):
    """Main ultra-lightweight CoolerPulse v1.0.0 desktop & tray application."""

    def __init__(self, *, start_minimized: bool = False, exit_on_close: bool = False) -> None:
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("dark-blue")

        self._config: AppConfig = load_config()
        if exit_on_close:
            self._config.close_to_tray = False

        self._paused: bool = False
        self._lcd_paused: bool = False
        self._ui_suspended: bool = False
        self._shutting_down: bool = False
        self._last_stats: dict[str, Any] | None = None
        self._motherboard: str = _get_motherboard_name()

        self._cooler = CoolerDisplayController()
        self._tray_icon: Any | None = None
        self._tray_status_text: str = "Cooler LCD: Initializing..."
        self._calibration_until: float = 0.0
        self._calibration_value: int = 42

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._stats_queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        self._after_id: str | None = None

        self._drive_cards: dict[str, DriveCard] = {}
        self._drive_order: list[str] = []

        self.title(f"{APP_NAME} v{APP_VERSION} — Hardware Telemetry & Cooler LCD")
        self.geometry("1240x780")
        self.minsize(1060, 690)
        self.configure(fg_color=BG_APP)
        self.protocol("WM_DELETE_WINDOW", self._on_window_close)

        self._build_layout()

        if start_minimized:
            self._ui_suspended = True
            self.withdraw()
            self._start_tray_icon()
            _trim_working_set()
            _LOG.info("%s v%s launched minimized in System Tray.", APP_NAME, APP_VERSION)
        else:
            # Map visible Tkinter window first so Windows registers it as MainWindowHandle
            # before pystray creates its hidden Win32 tray message window.
            self.update()
            self.after(150, self._start_tray_icon)
            self._schedule_queue_poll()

        self._start_worker()
        _LOG.info(
            "%s v%s started (refresh=%.1fs, source=%s, profile=%s, lcd_enabled=%s, close_to_tray=%s).",
            APP_NAME,
            APP_VERSION,
            self._config.refresh_sec,
            self._config.lcd_source,
            self._config.lcd_profile,
            self._config.lcd_enabled,
            self._config.close_to_tray,
        )

    def _persist_config(self) -> None:
        save_config(self._config)

    # --- Layout ---

    def _build_layout(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        # Row 0: Header Bar
        header = ctk.CTkFrame(
            self,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=14,
        )
        header.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 8))
        header.grid_columnconfigure(0, weight=1)

        left_hdr = ctk.CTkFrame(header, fg_color="transparent")
        left_hdr.grid(row=0, column=0, sticky="w", padx=14, pady=10)

        title_row = ctk.CTkFrame(left_hdr, fg_color="transparent")
        title_row.pack(anchor="w")

        self._live_dot = ctk.CTkLabel(
            title_row,
            text="●",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=COLOR_OK,
        )
        self._live_dot.pack(side="left", padx=(0, 8))

        ctk.CTkLabel(
            title_row,
            text=f"{APP_NAME} v{APP_VERSION}",
            font=ctk.CTkFont(family="Segoe UI", size=19, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(side="left")

        self._host_subtitle = ctk.CTkLabel(
            left_hdr,
            text="Initializing hardware sensors...",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_SECONDARY,
        )
        self._host_subtitle.pack(anchor="w", pady=(2, 0))

        controls = ctk.CTkFrame(header, fg_color="transparent")
        controls.grid(row=0, column=1, sticky="e", padx=14, pady=10)

        self._cooler_badge = ctk.CTkLabel(
            controls,
            text="Cooler LCD: Checking...",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color=BG_SUBCARD,
            text_color=TEXT_SECONDARY,
            corner_radius=8,
            padx=10,
            pady=5,
        )
        self._cooler_badge.pack(side="left", padx=(0, 8))

        self._lcd_source_menu = ctk.CTkOptionMenu(
            controls,
            values=list(VALID_LCD_SOURCES),
            command=self._on_lcd_source_change,
            width=116,
            height=30,
            fg_color=BG_SUBCARD,
            button_color="#1F2E50",
            button_hover_color="#2B3E6B",
            dropdown_fg_color=BG_CARD,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        )
        self._lcd_source_menu.set(self._config.lcd_source)
        self._lcd_source_menu.pack(side="left", padx=(0, 7))

        self._unit_toggle = ctk.CTkSegmentedButton(
            controls,
            values=["°C", "°F"],
            command=self._on_unit_change,
            width=72,
            height=30,
            fg_color=BG_SUBCARD,
            selected_color="#1D4ED8",
            selected_hover_color="#2563EB",
            unselected_color=BG_SUBCARD,
            unselected_hover_color="#1B2742",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        )
        self._unit_toggle.set("°F" if self._config.temp_unit == "F" else "°C")
        self._unit_toggle.pack(side="left", padx=(0, 7))

        refresh_labels = [f"{sec:.1f}s" for sec in VALID_REFRESH_SECS]
        self._interval_menu = ctk.CTkOptionMenu(
            controls,
            values=refresh_labels,
            command=self._on_interval_change,
            width=68,
            height=30,
            fg_color=BG_SUBCARD,
            button_color="#1F2E50",
            button_hover_color="#2B3E6B",
            dropdown_fg_color=BG_CARD,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        )
        self._interval_menu.set(f"{self._config.refresh_sec:.1f}s")
        self._interval_menu.pack(side="left", padx=(0, 7))

        ctk.CTkButton(
            controls,
            text="Calibrate",
            command=self._open_calibration_modal,
            width=78,
            height=30,
            fg_color="#16325C",
            hover_color="#1F457D",
            border_width=1,
            border_color="#28508C",
            text_color="#93C5FD",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        ).pack(side="left", padx=(0, 6))

        self._pause_btn = ctk.CTkButton(
            controls,
            text="Pause",
            command=self._on_toggle_pause,
            width=66,
            height=30,
            fg_color="#1E2B48",
            hover_color="#2A3C63",
            border_width=1,
            border_color=BORDER_CARD,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        )
        self._pause_btn.pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            controls,
            text="Quit",
            command=self._quit_app,
            width=54,
            height=30,
            fg_color="#3B1620",
            hover_color="#5B1F2E",
            border_width=1,
            border_color="#7F1D1D",
            text_color="#FCA5A5",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        ).pack(side="left")

        # Row 1: Offline Health & Live Network Strip
        health_bar = ctk.CTkFrame(
            self,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=12,
        )
        health_bar.grid(row=1, column=0, sticky="ew", padx=18, pady=(0, 8))
        health_bar.grid_columnconfigure(1, weight=1)

        self._health_badge = ctk.CTkLabel(
            health_bar,
            text="HEALTH: CHECKING",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color="#1B2845",
            text_color=COLOR_CYAN,
            corner_radius=8,
            padx=10,
            pady=4,
        )
        self._health_badge.grid(row=0, column=0, padx=(12, 10), pady=8, sticky="w")

        self._health_summary = ctk.CTkLabel(
            health_bar,
            text="Collecting initial workstation telemetry...",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        self._health_summary.grid(row=0, column=1, sticky="ew", pady=8)

        self._net_lbl = ctk.CTkLabel(
            health_bar,
            text="NET: ↓ 0 KB/s  ↑ 0 KB/s",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color=BG_SUBCARD,
            text_color=COLOR_CYAN,
            corner_radius=8,
            padx=10,
            pady=4,
        )
        self._net_lbl.grid(row=0, column=2, padx=(10, 10), pady=8, sticky="e")

        self._updated_lbl = ctk.CTkLabel(
            health_bar,
            text="Updated: --:--:--",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_SECONDARY,
        )
        self._updated_lbl.grid(row=0, column=3, padx=(0, 12), pady=8, sticky="e")

        # Row 2: Main 3 Telemetry Hero Cards (CPU, RAM, GPU)
        hero_row = ctk.CTkFrame(self, fg_color="transparent")
        hero_row.grid(row=2, column=0, sticky="nsew", padx=18, pady=(0, 8))
        hero_row.grid_columnconfigure(0, weight=1)
        hero_row.grid_columnconfigure(1, weight=1)
        hero_row.grid_columnconfigure(2, weight=2)
        hero_row.grid_rowconfigure(0, weight=1)

        self._build_cpu_card(hero_row)
        self._build_ram_card(hero_row)
        self._build_gpu_card(hero_row)

        # Row 3: Dynamic Storage Drives Section (1..8 local fixed drives)
        drives_card = ctk.CTkFrame(
            self,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=14,
        )
        drives_card.grid(row=3, column=0, sticky="ew", padx=18, pady=(0, 8))
        drives_card.grid_columnconfigure(0, weight=1)

        self._drives_header = ctk.CTkLabel(
            drives_card,
            text="LOCAL FIXED STORAGE DRIVES",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self._drives_header.grid(row=0, column=0, sticky="w", padx=14, pady=(10, 6))

        self._drives_grid = ctk.CTkFrame(drives_card, fg_color="transparent")
        self._drives_grid.grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 10))

        # Row 4: Utility Footer
        footer = ctk.CTkFrame(
            self,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=12,
        )
        footer.grid(row=4, column=0, sticky="ew", padx=18, pady=(0, 14))
        footer.grid_columnconfigure(2, weight=1)

        self._close_to_tray_var = ctk.BooleanVar(value=self._config.close_to_tray)
        ctk.CTkSwitch(
            footer,
            text="Close to Tray (ultra-low RAM background mode)",
            variable=self._close_to_tray_var,
            command=self._on_close_to_tray_toggle,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_PRIMARY,
            progress_color="#1D4ED8",
        ).grid(row=0, column=0, padx=(14, 18), pady=8, sticky="w")

        frozen_exe = bool(getattr(sys, "frozen", False))
        self._autostart_var = ctk.BooleanVar(value=is_autostart_enabled() if frozen_exe else False)
        autostart_label = (
            "Start with Windows (minimized to tray)"
            if frozen_exe
            else "Start with Windows (.exe only)"
        )
        ctk.CTkSwitch(
            footer,
            text=autostart_label,
            variable=self._autostart_var,
            command=self._on_autostart_toggle,
            state="normal" if frozen_exe else "disabled",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_PRIMARY if frozen_exe else TEXT_DIM,
            progress_color=COLOR_OK,
        ).grid(row=0, column=1, padx=(0, 16), pady=8, sticky="w")

        self._footer_note = ctk.CTkLabel(
            footer,
            text=f"HID Lock: 0x{VENDOR_ID:04X}:0x{PRODUCT_ID:04X} (0x{REQUIRED_USAGE_PAGE:04X}) • Zero Kernel Drivers",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_DIM,
            anchor="e",
        )
        self._footer_note.grid(row=0, column=2, padx=14, pady=8, sticky="e")

    def _build_cpu_card(self, parent: ctk.CTkFrame) -> None:
        card = ctk.CTkFrame(
            parent,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=14,
        )
        card.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        card.grid_columnconfigure(0, weight=1)

        top = ctk.CTkFrame(card, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 2))
        top.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            top,
            text="CPU TELEMETRY",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=0, sticky="w")

        self._cpu_temp_pill = ctk.CTkLabel(
            top,
            text="Probing temp...",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            fg_color=BG_SUBCARD,
            text_color=TEXT_SECONDARY,
            corner_radius=8,
            padx=8,
            pady=3,
            cursor="hand2",
        )
        self._cpu_temp_pill.grid(row=0, column=1, sticky="e")
        self._cpu_temp_pill.bind("<Button-1>", self._on_cpu_temp_pill_click)

        self._cpu_gauge = CircularGauge(card, size=142, thickness=12, title="CPU LOAD")
        self._cpu_gauge.grid(row=1, column=0, pady=(4, 2))

        self._cpu_model_lbl = ctk.CTkLabel(
            card,
            text="Detecting CPU...",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=TEXT_PRIMARY,
            wraplength=235,
        )
        self._cpu_model_lbl.grid(row=2, column=0, padx=12, pady=(2, 1))

        self._cpu_meta_lbl = ctk.CTkLabel(
            card,
            text="Cores: --  •  Clock: -- MHz",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_SECONDARY,
        )
        self._cpu_meta_lbl.grid(row=3, column=0, padx=12, pady=(0, 6))

        self._cpu_spark = SparklineCanvas(
            card,
            height=44,
            min_val=0.0,
            max_val=100.0,
            line_color=COLOR_CYAN,
            label="CPU % (60s)",
        )
        self._cpu_spark.grid(row=4, column=0, sticky="ew", padx=14, pady=(0, 8))

        self._cpu_bar = ctk.CTkProgressBar(
            card,
            height=7,
            corner_radius=4,
            fg_color=TRACK_RING,
            progress_color=COLOR_CYAN,
        )
        self._cpu_bar.set(0.0)
        self._cpu_bar.grid(row=5, column=0, sticky="ew", padx=14, pady=(0, 12))

    def _build_ram_card(self, parent: ctk.CTkFrame) -> None:
        card = ctk.CTkFrame(
            parent,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=14,
        )
        card.grid(row=0, column=1, sticky="nsew", padx=4)
        card.grid_columnconfigure(0, weight=1)

        top = ctk.CTkFrame(card, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 2))
        top.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            top,
            text="MEMORY (RAM)",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_SECONDARY,
        ).grid(row=0, column=0, sticky="w")

        self._ram_avail_pill = ctk.CTkLabel(
            top,
            text="Free: -- GB",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            fg_color=BG_SUBCARD,
            text_color=COLOR_OK,
            corner_radius=8,
            padx=8,
            pady=3,
        )
        self._ram_avail_pill.grid(row=0, column=1, sticky="e")

        self._ram_gauge = CircularGauge(card, size=142, thickness=12, title="RAM USED")
        self._ram_gauge.grid(row=1, column=0, pady=(4, 2))

        self._ram_gb_lbl = ctk.CTkLabel(
            card,
            text="-- / -- GB",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
        )
        self._ram_gb_lbl.grid(row=2, column=0, padx=12, pady=(2, 2))

        self._ram_meta_lbl = ctk.CTkLabel(
            card,
            text="Physical System Memory",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_SECONDARY,
        )
        self._ram_meta_lbl.grid(row=3, column=0, padx=12, pady=(0, 12))

        self._ram_bar = ctk.CTkProgressBar(
            card,
            height=8,
            corner_radius=4,
            fg_color=TRACK_RING,
            progress_color=COLOR_OK,
        )
        self._ram_bar.set(0.0)
        self._ram_bar.grid(row=4, column=0, sticky="ew", padx=14, pady=(0, 12))

    def _build_gpu_card(self, parent: ctk.CTkFrame) -> None:
        card = ctk.CTkFrame(
            parent,
            fg_color=BG_CARD,
            border_color=BORDER_CARD,
            border_width=1,
            corner_radius=14,
        )
        card.grid(row=0, column=2, sticky="nsew", padx=(6, 0))
        card.grid_columnconfigure(0, weight=1)

        top = ctk.CTkFrame(card, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 2))
        top.grid_columnconfigure(0, weight=1)

        self._gpu_title_lbl = ctk.CTkLabel(
            top,
            text="GPU TELEMETRY",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_SECONDARY,
            anchor="w",
        )
        self._gpu_title_lbl.grid(row=0, column=0, sticky="w")

        self._gpu_minmax_pill = ctk.CTkLabel(
            top,
            text="Min: --  •  Peak: --",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            fg_color=BG_SUBCARD,
            text_color=COLOR_CYAN,
            corner_radius=8,
            padx=9,
            pady=3,
        )
        self._gpu_minmax_pill.grid(row=0, column=1, sticky="e", padx=(0, 6))

        self._gpu_status_pill = ctk.CTkLabel(
            top,
            text="Detecting",
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            fg_color=BG_SUBCARD,
            text_color=COLOR_OK,
            corner_radius=8,
            padx=8,
            pady=3,
        )
        self._gpu_status_pill.grid(row=0, column=2, sticky="e")

        gauges_frame = ctk.CTkFrame(card, fg_color="transparent")
        gauges_frame.grid(row=1, column=0, pady=(2, 2))

        self._gpu_temp_gauge = CircularGauge(gauges_frame, size=134, thickness=12, title="GPU TEMP")
        self._gpu_temp_gauge.pack(side="left", padx=12)

        self._gpu_load_gauge = CircularGauge(gauges_frame, size=134, thickness=12, title="GPU LOAD")
        self._gpu_load_gauge.pack(side="left", padx=12)

        self._gpu_spark = SparklineCanvas(
            card,
            height=44,
            min_val=20.0,
            max_val=95.0,
            line_color=COLOR_OK,
            label="GPU TEMP TREND (60s)",
        )
        self._gpu_spark.grid(row=2, column=0, sticky="ew", padx=14, pady=(2, 6))

        vram_box = ctk.CTkFrame(card, fg_color=BG_SUBCARD, corner_radius=10)
        vram_box.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 6))
        vram_box.grid_columnconfigure(0, weight=1)

        vram_hdr = ctk.CTkFrame(vram_box, fg_color="transparent")
        vram_hdr.grid(row=0, column=0, sticky="ew", padx=10, pady=(6, 3))
        vram_hdr.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            vram_hdr,
            text="VRAM Usage",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).grid(row=0, column=0, sticky="w")

        self._gpu_vram_lbl = ctk.CTkLabel(
            vram_hdr,
            text="-- / -- GB",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=COLOR_CYAN,
        )
        self._gpu_vram_lbl.grid(row=0, column=1, sticky="e")

        self._gpu_vram_bar = ctk.CTkProgressBar(
            vram_box,
            height=8,
            corner_radius=4,
            fg_color=TRACK_RING,
            progress_color=COLOR_CYAN,
        )
        self._gpu_vram_bar.set(0.0)
        self._gpu_vram_bar.grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 8))

        self._gpu_clocks_lbl = ctk.CTkLabel(
            card,
            text="Core: -- MHz  •  Mem: -- MHz  •  Power: -- W  •  Fan: --%",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_SECONDARY,
        )
        self._gpu_clocks_lbl.grid(row=4, column=0, padx=14, pady=(0, 10))

    def _sync_drive_cards(self, drives: list[dict[str, Any]]) -> None:
        """Dynamically build a clean responsive grid for 1..8 discovered fixed drives."""
        labels = [str(d.get("drive", f"D{i}")) for i, d in enumerate(drives)]
        if labels != self._drive_order:
            for child in self._drives_grid.winfo_children():
                child.destroy()
            self._drive_cards.clear()
            self._drive_order = labels

            count = len(labels)
            cols = min(4, max(1, count))
            for col in range(4):
                self._drives_grid.grid_columnconfigure(
                    col,
                    weight=1 if col < cols else 0,
                    uniform="drives" if col < cols else "",
                )

            for idx, lbl in enumerate(labels):
                r, c = divmod(idx, cols)
                card = DriveCard(self._drives_grid, lbl)
                card.grid(row=r, column=c, sticky="ew", padx=4, pady=(0, 6 if count > 4 else 0))
                self._drive_cards[lbl] = card

            self._drives_header.configure(
                text=f"LOCAL FIXED STORAGE DRIVES ({count} DETECTED)"
                if count
                else "LOCAL FIXED STORAGE DRIVES (NONE DETECTED)"
            )

        for drv in drives:
            card = self._drive_cards.get(str(drv.get("drive", "")))
            if card is not None:
                card.update_drive(drv)

    # --- Modals & Public Calibration Hooks ---

    def _open_calibration_modal(self) -> None:
        CalibrationDialog(self)

    def _on_cpu_temp_pill_click(self, _event: Any = None) -> None:
        cpu = (self._last_stats or {}).get("cpu", {})
        if cpu.get("temperature_c") is None:
            CpuSensorHelpDialog(self)

    def set_lcd_enabled(self, enabled: bool) -> None:
        self._config.lcd_enabled = bool(enabled)
        self._persist_config()
        self._wake_event.set()

    def set_lcd_profile(self, profile: str) -> None:
        self._config.lcd_profile = profile
        self._persist_config()
        self._wake_event.set()

    def trigger_calibration_test(self, value: int = 42, duration_sec: float = 3.0) -> dict[str, Any]:
        self._calibration_value = value
        self._calibration_until = time.monotonic() + max(0.5, duration_sec)
        res = self._cooler.send_test_value(
            value=value,
            unit=self._config.temp_unit,
            profile=self._config.lcd_profile,
            lcd_enabled=self._config.lcd_enabled,
        )
        self._update_tray_status(res)
        return res

    # --- System Tray & Ultra-Low-RAM Suspension ---

    def _start_tray_icon(self) -> None:
        if pystray is None or self._tray_icon is not None:
            if pystray is None:
                _LOG.warning("System Tray disabled: %s", _PYSTRAY_ERROR)
            return
        try:
            menu = pystray.Menu(
                pystray.MenuItem("Open Dashboard", self._tray_open_dashboard, default=True),
                pystray.MenuItem(lambda _item: self._tray_status_text, None, enabled=False),
                pystray.MenuItem(
                    lambda _item: "Resume LCD" if self._lcd_paused else "Pause LCD",
                    self._tray_toggle_lcd,
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(f"Quit {APP_NAME}", self._tray_quit),
            )
            self._tray_icon = pystray.Icon(
                name=APP_NAME,
                icon=_create_tray_icon_image(),
                title=f"{APP_NAME} — Initializing",
                menu=menu,
            )
            self._tray_icon.run_detached()
            _LOG.info("System Tray icon active (pystray + Pillow).")
        except Exception as exc:
            _LOG.warning("Could not initialize System Tray icon: %s", exc)
            self._tray_icon = None

    def _tray_open_dashboard(self, _icon: Any = None, _item: Any = None) -> None:
        if not self._shutting_down:
            self.after(0, self._show_window)

    def _tray_toggle_lcd(self, _icon: Any = None, _item: Any = None) -> None:
        if not self._shutting_down:
            self.after(0, self._toggle_lcd_pause)

    def _tray_quit(self, _icon: Any = None, _item: Any = None) -> None:
        if not self._shutting_down:
            self.after(0, self._quit_app)

    def _hide_to_tray(self) -> None:
        """Suspend all UI updates, hide window, and trim working-set RAM."""
        self._ui_suspended = True
        if self._after_id is not None:
            try:
                self.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        self.withdraw()
        _trim_working_set()
        _LOG.info("Window hidden to System Tray (UI suspended & working set trimmed).")

    def _show_window(self) -> None:
        """Restore dashboard window and resume live UI rendering."""
        self._ui_suspended = False
        try:
            self.deiconify()
            self.lift()
            self.focus_force()
        except Exception:
            pass
        if self._last_stats is not None:
            self._render_stats(self._last_stats)
        if self._after_id is None:
            self._schedule_queue_poll()
        self._wake_event.set()

    def _toggle_lcd_pause(self) -> None:
        self._lcd_paused = not self._lcd_paused
        self._wake_event.set()
        _LOG.info("Cooler LCD updates %s from tray.", "paused" if self._lcd_paused else "resumed")

    # --- UI Event Handlers ---

    def _on_unit_change(self, unit_label: str) -> None:
        self._config.temp_unit = "F" if "F" in unit_label else "C"
        self._persist_config()
        self._wake_event.set()
        if self._last_stats is not None and not self._ui_suspended:
            self._render_stats(self._last_stats)

    def _on_lcd_source_change(self, choice: str) -> None:
        if choice in VALID_LCD_SOURCES:
            self._config.lcd_source = choice
            self._persist_config()
            self._wake_event.set()
            _LOG.info("Cooler LCD source changed to %s.", choice)

    def _on_interval_change(self, choice: str) -> None:
        try:
            sec = float(choice.rstrip("s"))
            if sec in VALID_REFRESH_SECS:
                self._config.refresh_sec = sec
                self._persist_config()
                self._wake_event.set()
                _LOG.info("Refresh interval changed to %.1fs.", sec)
        except ValueError:
            pass

    def _on_toggle_pause(self) -> None:
        self._paused = not self._paused
        if self._paused:
            self._pause_btn.configure(text="Resume", fg_color="#78350F", hover_color="#92400E")
            self._live_dot.configure(text_color=COLOR_WARN)
            _LOG.info("Telemetry polling paused by user.")
        else:
            self._pause_btn.configure(text="Pause", fg_color="#1E2B48", hover_color="#2A3C63")
            self._live_dot.configure(text_color=COLOR_OK)
            self._wake_event.set()
            _LOG.info("Telemetry polling resumed by user.")

    def _on_close_to_tray_toggle(self) -> None:
        self._config.close_to_tray = bool(self._close_to_tray_var.get())
        self._persist_config()

    def _on_autostart_toggle(self) -> None:
        desired = bool(self._autostart_var.get())
        ok, status = set_autostart(desired)
        if not ok:
            self._autostart_var.set(is_autostart_enabled())
            self._footer_note.configure(text=f"Start with Windows: {status}", text_color=COLOR_WARN)
        else:
            self._footer_note.configure(
                text=f"Start with Windows: {status} (HKCU\\...\\Run\\{_RUN_REG_VALUE})",
                text_color=COLOR_OK if desired else TEXT_DIM,
            )

    # --- Background Worker & UI Queue ---

    def _start_worker(self) -> None:
        warm_up_cpu()
        self._worker = threading.Thread(
            target=self._worker_loop,
            name="CoolerPulseWorker",
            daemon=True,
        )
        self._worker.start()

    def _worker_loop(self) -> None:
        first_run = True
        while not self._stop_event.is_set():
            if not self._paused:
                try:
                    interval = 0.2 if first_run else None
                    first_run = False
                    snapshot = collect_stats(
                        cpu_sample_interval=interval,
                        temp_unit=self._config.temp_unit,
                    )

                    now = time.monotonic()
                    if self._lcd_paused:
                        cooler_status = self._cooler.get_status()
                        cooler_status["state"] = "Paused"
                    elif now < self._calibration_until:
                        cooler_status = self._cooler.send_test_value(
                            value=self._calibration_value,
                            unit=self._config.temp_unit,
                            profile=self._config.lcd_profile,
                            lcd_enabled=self._config.lcd_enabled,
                        )
                    else:
                        metric = resolve_lcd_metric(
                            snapshot,
                            lcd_source=self._config.lcd_source,
                            temp_unit=self._config.temp_unit,
                        )
                        cooler_status = self._cooler.send_metric(
                            value=metric["value"],
                            unit=metric["unit"],
                            profile=self._config.lcd_profile,
                            source_label=metric["source"],
                            lcd_enabled=self._config.lcd_enabled,
                        )

                    snapshot["cooler"] = cooler_status
                    self._last_stats = snapshot
                    self._update_tray_status(cooler_status)

                    # Only enqueue for UI rendering when dashboard is visible (zero UI cost in tray!)
                    if not self._ui_suspended:
                        try:
                            self._stats_queue.get_nowait()
                        except queue.Empty:
                            pass
                        self._stats_queue.put_nowait(snapshot)
                except Exception as exc:
                    _LOG.exception("Background telemetry tick error: %s", exc)

            self._wake_event.wait(timeout=self._config.refresh_sec)
            self._wake_event.clear()

    def _update_tray_status(self, cooler: dict[str, Any]) -> None:
        state = cooler.get("state", "Disconnected")
        if state in ("Paused", "Disabled"):
            status_txt = f"Cooler LCD: {state}"
        elif cooler.get("connected") and cooler.get("last_value_sent") is not None:
            unit_str = _format_metric_unit(str(cooler.get("last_unit") or "C"))
            src = cooler.get("last_source") or ""
            tag = f" ({src})" if src else ""
            status_txt = f"Cooler LCD: {cooler['last_value_sent']}{unit_str}{tag}"
        else:
            status_txt = f"Cooler LCD: {state}"

        self._tray_status_text = status_txt
        if self._tray_icon is not None:
            try:
                self._tray_icon.title = f"{APP_NAME} • {status_txt}"
            except Exception:
                pass

    def _schedule_queue_poll(self) -> None:
        if self._stop_event.is_set() or self._ui_suspended:
            self._after_id = None
            return
        try:
            snapshot = self._stats_queue.get_nowait()
            self._render_stats(snapshot)
        except queue.Empty:
            pass
        except Exception as exc:
            _LOG.exception("UI render error: %s", exc)

        self._after_id = self.after(100, self._schedule_queue_poll)

    def _render_stats(self, stats: dict[str, Any]) -> None:
        if self._ui_suspended or self._shutting_down:
            return

        unit = self._config.temp_unit
        sys_info = stats.get("system", {})
        cpu = stats.get("cpu", {})
        ram = stats.get("ram", {})
        gpu = stats.get("gpu", {})
        drives = stats.get("drives", [])
        net = stats.get("network", {})
        session = stats.get("session", {})
        history = stats.get("history", {})
        health = evaluate_system_health(stats, temp_unit=unit)

        # Cooler LCD Pill
        cooler = stats.get("cooler") or self._cooler.get_status()
        c_state = cooler.get("state", "Disconnected")
        if c_state == "Disabled":
            self._cooler_badge.configure(
                text="Cooler LCD: Disabled",
                text_color=TEXT_DIM,
                fg_color=BG_SUBCARD,
            )
        elif c_state == "Paused":
            self._cooler_badge.configure(
                text="Cooler LCD: Paused",
                text_color=COLOR_WARN,
                fg_color="#3A280D",
            )
        elif cooler.get("connected") and cooler.get("last_value_sent") is not None:
            u_str = _format_metric_unit(str(cooler.get("last_unit") or "C"))
            src = cooler.get("last_source") or ""
            tag = f" ({src})" if src else ""
            self._cooler_badge.configure(
                text=f"Cooler LCD: {cooler['last_value_sent']}{u_str}{tag}",
                text_color=COLOR_OK,
                fg_color="#113325",
            )
        elif c_state == "Busy":
            self._cooler_badge.configure(
                text="Cooler LCD: Busy",
                text_color=COLOR_WARN,
                fg_color="#3A280D",
            )
        else:
            self._cooler_badge.configure(
                text="Cooler LCD: Disconnected",
                text_color=TEXT_SECONDARY,
                fg_color=BG_SUBCARD,
            )

        # Subtitle
        os_name = sys_info.get("os") or "Windows"
        uptime = sys_info.get("uptime") or "N/A"
        board_part = f"  •  {self._motherboard}" if self._motherboard else ""
        self._host_subtitle.configure(text=f"{os_name}{board_part}  •  Uptime: {uptime}")
        self._updated_lbl.configure(text=f"Updated: {sys_info.get('display_time') or '--'}")

        # Network
        if net.get("available"):
            down_str = _format_net_rate(float(net.get("down_mb_s") or 0.0))
            up_str = _format_net_rate(float(net.get("up_mb_s") or 0.0))
            self._net_lbl.configure(text=f"NET: ↓ {down_str}  ↑ {up_str}", text_color=COLOR_CYAN)
        else:
            self._net_lbl.configure(text="NET: N/A", text_color=TEXT_DIM)

        # Health Banner
        h_status = health.get("status", "OPTIMAL")
        h_score = health.get("score", 100)
        badge_colors = {
            "OPTIMAL": (COLOR_OK, "#113325"),
            "ELEVATED": (COLOR_WARN, "#3A280D"),
            "DEGRADED": (COLOR_CYAN, "#122B40"),
            "WARNING": (COLOR_DANGER, "#3D151B"),
        }
        fg_c, bg_c = badge_colors.get(h_status, (COLOR_CYAN, "#1B2845"))
        self._health_badge.configure(
            text=f"HEALTH: {h_status} ({h_score}/100)",
            text_color=fg_c,
            fg_color=bg_c,
        )
        self._health_summary.configure(text=health.get("summary", "All systems nominal."))

        # CPU Card
        if cpu.get("available"):
            cpu_pct = float(cpu.get("percent") or 0.0)
            cpu_color = _color_for_percent(cpu_pct, accent_low=COLOR_CYAN)
            self._cpu_gauge.update_gauge(cpu_pct / 100.0, f"{cpu_pct:.1f}%", cpu_color, "CPU LOAD")
            self._cpu_bar.set(max(0.0, min(1.0, cpu_pct / 100.0)))
            self._cpu_bar.configure(progress_color=cpu_color)
            self._cpu_spark.update_series(history.get("cpu_percent", []), line_color=cpu_color)

            cpu_temp_c = cpu.get("temperature_c")
            if cpu_temp_c is not None:
                c_min = session.get("cpu_temp_min_c")
                c_max = session.get("cpu_temp_max_c")
                mm = (
                    f" ({_format_temp(c_min, unit)}/{_format_temp(c_max, unit)})"
                    if c_min is not None and c_max is not None
                    else ""
                )
                self._cpu_temp_pill.configure(
                    text=f"Temp: {_format_temp(cpu_temp_c, unit)}{mm}",
                    text_color=_color_for_temp_c(cpu_temp_c),
                )
            else:
                status_lbl = cpu.get("temp_status") or "User Mode Blocked"
                self._cpu_temp_pill.configure(text=f"{status_lbl} (?)", text_color=TEXT_SECONDARY)

            self._cpu_model_lbl.configure(text=cpu.get("name") or "Processor")
            cores = f"{cpu.get('physical_cores') or '?'}C / {cpu.get('logical_cores') or '?'}T"
            freq = f"{int(cpu['freq_mhz'])} MHz" if cpu.get("freq_mhz") else "N/A"
            src = f"  •  {cpu['temp_source']}" if cpu.get("temp_source") else ""
            self._cpu_meta_lbl.configure(text=f"{cores}  •  Clock: {freq}{src}")
        else:
            self._cpu_gauge.update_gauge(None, "N/A", COLOR_MUTED, "CPU OFFLINE")
            self._cpu_bar.set(0.0)
            self._cpu_temp_pill.configure(text="CPU Offline", text_color=COLOR_DANGER)
            self._cpu_meta_lbl.configure(text=cpu.get("error") or "CPU sensor unavailable")

        # RAM Card
        if ram.get("available"):
            ram_pct = float(ram.get("percent") or 0.0)
            ram_color = _color_for_percent(ram_pct, accent_low=COLOR_OK)
            self._ram_gauge.update_gauge(ram_pct / 100.0, f"{ram_pct:.1f}%", ram_color, "RAM USED")
            self._ram_bar.set(max(0.0, min(1.0, ram_pct / 100.0)))
            self._ram_bar.configure(progress_color=ram_color)
            self._ram_avail_pill.configure(text=f"Free: {ram.get('available_gb', 0.0):.2f} GB", text_color=COLOR_OK)
            self._ram_gb_lbl.configure(text=f"{ram.get('used_gb', 0.0):.2f} / {ram.get('total_gb', 0.0):.2f} GB")
        else:
            self._ram_gauge.update_gauge(None, "N/A", COLOR_MUTED, "RAM OFFLINE")
            self._ram_bar.set(0.0)
            self._ram_gb_lbl.configure(text="Unavailable")

        # GPU Card
        gpu_name = gpu.get("name") or "GPU"
        self._gpu_title_lbl.configure(text=gpu_name.upper())
        if gpu.get("available"):
            self._gpu_status_pill.configure(text=str(gpu.get("source") or "ONLINE"), text_color=COLOR_OK)

            temp_c = gpu.get("temperature_c")
            temp_color = _color_for_temp_c(temp_c)
            self._gpu_temp_gauge.update_gauge(
                (temp_c / 100.0) if temp_c is not None else None,
                _format_temp(temp_c, unit),
                temp_color,
                "GPU TEMP",
            )
            self._gpu_spark.update_series(history.get("gpu_temp_c", []), line_color=temp_color)

            g_min = session.get("gpu_temp_min_c")
            g_max = session.get("gpu_temp_max_c")
            if g_min is not None and g_max is not None:
                self._gpu_minmax_pill.configure(
                    text=f"Min: {_format_temp(g_min, unit)}  •  Peak: {_format_temp(g_max, unit)}",
                    text_color=COLOR_CYAN,
                )

            load_pct = gpu.get("load_percent")
            self._gpu_load_gauge.update_gauge(
                (load_pct / 100.0) if load_pct is not None else None,
                f"{load_pct:.0f}%" if load_pct is not None else "N/A",
                _color_for_percent(load_pct, accent_low=COLOR_CYAN),
                "GPU LOAD",
            )

            vram_pct = gpu.get("vram_percent")
            if gpu.get("vram_used_gb") is not None and gpu.get("vram_total_gb") is not None:
                vram_text = (
                    f"{gpu['vram_used_gb']:.2f} / {gpu['vram_total_gb']:.2f} GB ({vram_pct:.1f}%)"
                    if vram_pct is not None
                    else f"{gpu['vram_used_gb']:.2f} / {gpu['vram_total_gb']:.2f} GB"
                )
            elif gpu.get("vram_total_gb") is not None:
                vram_text = f"Total: {gpu['vram_total_gb']:.2f} GB"
            else:
                vram_text = "N/A"
            vram_color = _color_for_percent(vram_pct, accent_low=COLOR_CYAN)
            self._gpu_vram_lbl.configure(text=vram_text, text_color=vram_color)
            self._gpu_vram_bar.set(max(0.0, min(1.0, (vram_pct or 0.0) / 100.0)))
            self._gpu_vram_bar.configure(progress_color=vram_color)

            gfx_clk = f"{int(gpu['clock_graphics_mhz'])} MHz" if gpu.get("clock_graphics_mhz") is not None else "N/A"
            mem_clk = f"{int(gpu['clock_memory_mhz'])} MHz" if gpu.get("clock_memory_mhz") is not None else "N/A"
            pwr = f"{gpu['power_draw_w']:.1f} W" if gpu.get("power_draw_w") is not None else "N/A"
            fan = f"{int(gpu['fan_speed_pct'])}%" if gpu.get("fan_speed_pct") is not None else "N/A"
            self._gpu_clocks_lbl.configure(
                text=f"Core: {gfx_clk}  •  Mem: {mem_clk}  •  Power: {pwr}  •  Fan: {fan}",
                text_color=TEXT_SECONDARY,
            )
        else:
            self._gpu_status_pill.configure(text="OFFLINE", text_color=COLOR_DANGER)
            self._gpu_temp_gauge.update_gauge(None, "N/A", COLOR_MUTED, "GPU TEMP")
            self._gpu_load_gauge.update_gauge(None, "N/A", COLOR_MUTED, "GPU LOAD")
            self._gpu_vram_lbl.configure(text="Unavailable", text_color=TEXT_DIM)
            self._gpu_vram_bar.set(0.0)
            self._gpu_clocks_lbl.configure(text=gpu.get("error") or "GPU unavailable", text_color=COLOR_DANGER)

        # Dynamic Drives
        self._sync_drive_cards(drives)

    # --- Window Close & Clean Full Shutdown ---

    def _on_window_close(self) -> None:
        if self._config.close_to_tray and self._tray_icon is not None:
            self._hide_to_tray()
            return
        self._quit_app()

    def _quit_app(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self._ui_suspended = True
        self._stop_event.set()
        self._wake_event.set()

        if self._after_id is not None:
            try:
                self.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

        worker = getattr(self, "_worker", None)
        if worker is not None and worker.is_alive():
            worker.join(timeout=1.5)

        self._cooler.close(lcd_enabled=self._config.lcd_enabled)

        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
            self._tray_icon = None

        _LOG.info("%s closed cleanly by user.", APP_NAME)
        try:
            self.quit()
        except Exception:
            pass
        self.destroy()
