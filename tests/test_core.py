"""Automated unit and fault-tolerance tests for CoolerPulse Gate 1 core."""

from __future__ import annotations

import subprocess
import types
from pathlib import Path
from unittest.mock import patch

import pytest

from coolerpulse import APP_NAME, APP_VERSION, collector, config, cooler_display


class FakeClock:
    """Deterministic monotonic clock for backoff and sleep/wake tests."""

    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeHidDevice:
    """In-memory mock of hid.device() recording all writes and handle closes."""

    def __init__(self, *, fail_open: str | None = None, fail_write: str | None = None) -> None:
        self.fail_open = fail_open
        self.fail_write = fail_write
        self.opened_path: bytes | None = None
        self.nonblocking: int | None = None
        self.writes: list[bytes] = []
        self.closed: bool = False

    def open_path(self, path: bytes) -> None:
        if self.fail_open:
            raise OSError(self.fail_open)
        self.opened_path = path

    def open(self, vid: int, pid: int) -> None:
        if self.fail_open:
            raise OSError(self.fail_open)
        self.opened_path = f"{vid:04x}:{pid:04x}".encode()

    def set_nonblocking(self, flag: int) -> None:
        self.nonblocking = flag

    def write(self, data: bytes) -> int:
        if self.fail_write:
            raise OSError(self.fail_write)
        raw = bytes(data)
        self.writes.append(raw)
        return len(raw)

    def close(self) -> None:
        self.closed = True


class FakeHidBackend:
    """In-memory mock of the hid module."""

    def __init__(
        self,
        devices: list[dict] | None = None,
        *,
        fail_open: str | None = None,
        fail_write: str | None = None,
    ) -> None:
        self.devices = devices if devices is not None else [
            {
                "vendor_id": cooler_display.VENDOR_ID,
                "product_id": cooler_display.PRODUCT_ID,
                "usage_page": cooler_display.REQUIRED_USAGE_PAGE,
                "usage": 1,
                "interface_number": 0,
                "manufacturer_string": "Standard USB",
                "product_string": "Cooler LCD",
                "serial_number": "SN001",
                "path": b"\\\\?\\HID#VID_5131&PID_2007#mock",
            }
        ]
        self.fail_open = fail_open
        self.fail_write = fail_write
        self.created_devices: list[FakeHidDevice] = []

    def enumerate(self, vid: int, pid: int) -> list[dict]:
        return [d for d in self.devices if d["vendor_id"] == vid and d["product_id"] == pid]

    def device(self) -> FakeHidDevice:
        dev = FakeHidDevice(fail_open=self.fail_open, fail_write=self.fail_write)
        self.created_devices.append(dev)
        return dev


# --- 1. Version & Identity ---

def test_package_metadata() -> None:
    assert APP_NAME == "CoolerPulse"
    assert APP_VERSION == "1.0.0"


# --- 2. HID Packet Profiles, Encoding, Clamping & Safety Lock ---

def test_hid_packet_thunder_b2_celsius_and_fahrenheit_and_percent() -> None:
    pkt_c, val_c = cooler_display.build_hid_packet(47.2, unit="C", profile="thunder_b2")
    assert len(pkt_c) == 65
    assert pkt_c[0] == 0x00
    assert pkt_c[1] == 0x01
    assert pkt_c[2] == 47
    assert pkt_c[3] == 0x00
    assert all(b == 0 for b in pkt_c[4:])
    assert val_c == 47

    pkt_f, val_f = cooler_display.build_hid_packet(117.0, unit="F", profile="thunder_b2")
    assert len(pkt_f) == 65
    assert pkt_f[0] == 0x00
    assert pkt_f[1] == 0x01
    assert pkt_f[2] == 117
    assert pkt_f[3] == 0x01
    assert val_f == 117

    pkt_pct, val_pct = cooler_display.build_hid_packet(64.4, unit="%", profile="thunder_b2")
    assert pkt_pct[1] == 0x01
    assert pkt_pct[2] == 64
    assert pkt_pct[3] == 0x00
    assert val_pct == 64


def test_hid_packet_oem_b1_layout() -> None:
    pkt_c, val_c = cooler_display.build_hid_packet(58, unit="C", profile="oem_b1")
    assert len(pkt_c) == 65
    assert pkt_c[0] == 0x00
    assert pkt_c[1] == 58
    assert pkt_c[2] == 0x00
    assert pkt_c[3] == 0x01
    assert all(b == 0 for b in pkt_c[4:])
    assert val_c == 58

    pkt_f, _ = cooler_display.build_hid_packet(112, unit="F", profile="oem_b1")
    assert pkt_f[1] == 112
    assert pkt_f[2] == 0x01
    assert pkt_f[3] == 0x01


def test_hid_packet_clamping_and_invalid_inputs() -> None:
    low_pkt, low_val = cooler_display.build_hid_packet(-25.0, unit="C", profile="thunder_b2")
    assert low_val == 0 and low_pkt[2] == 0

    high_pkt, high_val = cooler_display.build_hid_packet(210.0, unit="C", profile="thunder_b2")
    assert high_val == 125 and high_pkt[2] == 125

    for bad in (float("nan"), float("inf"), True, "42"):
        with pytest.raises(ValueError):
            cooler_display.build_hid_packet(bad)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        cooler_display.build_hid_packet(42, profile="unknown_profile")


def test_strict_vid_pid_safety_lock() -> None:
    with pytest.raises(ValueError):
        cooler_display.CoolerDisplayController(vendor_id=0x1462, product_id=0x7C91)
    with pytest.raises(ValueError):
        cooler_display.CoolerDisplayController(vendor_id=0x5131, product_id=0x9999)


def test_lcd_disabled_guarantees_zero_hid_writes() -> None:
    backend = FakeHidBackend()
    ctrl = cooler_display.CoolerDisplayController(hid_backend=backend)
    res = ctrl.send_metric(48, unit="C", profile="thunder_b2", lcd_enabled=False)
    assert res["sent"] is False
    assert res["state"] == "Disabled"
    assert len(backend.created_devices) == 0

    cal = ctrl.send_test_value(42, lcd_enabled=False)
    assert cal["sent"] is False
    assert len(backend.created_devices) == 0
    ctrl.close()


def test_inspect_device_is_read_only_and_checks_usage_page() -> None:
    backend = FakeHidBackend()
    ctrl = cooler_display.CoolerDisplayController(hid_backend=backend)
    info = ctrl.inspect_device()
    assert info["found"] is True
    assert info["vendor_id"] == 0x5131
    assert info["product_id"] == 0x2007
    assert info["usage_page"] == 0xFF00
    assert len(backend.created_devices) == 0  # Read-only: never opened or wrote

    wrong_page_backend = FakeHidBackend(
        devices=[
            {
                "vendor_id": 0x5131,
                "product_id": 0x2007,
                "usage_page": 0x0001,  # Wrong usage page (e.g. generic desktop)
                "usage": 1,
                "interface_number": 0,
                "path": b"wrong",
            }
        ]
    )
    ctrl2 = cooler_display.CoolerDisplayController(hid_backend=wrong_page_backend)
    assert ctrl2.inspect_device()["found"] is False


def test_sleep_wake_reopen_and_graceful_zero_on_close() -> None:
    clock = FakeClock(100.0)
    backend = FakeHidBackend()
    ctrl = cooler_display.CoolerDisplayController(
        hid_backend=backend,
        clock=clock,
        sleep_wake_gap_sec=10.0,
        reconnect_backoff_sec=5.0,
    )

    r1 = ctrl.send_metric(47, unit="C", profile="thunder_b2", source_label="GPU Temp")
    assert r1["sent"] is True
    assert r1["last_bytes_written"] == 65
    assert len(backend.created_devices) == 1
    first_dev = backend.created_devices[0]
    assert first_dev.writes[-1][2] == 47

    # Simulate sleep/wake (> 10s monotonic jump)
    clock.advance(15.0)
    r2 = ctrl.send_metric(52, unit="C", profile="thunder_b2", source_label="GPU Temp")
    assert r2["sent"] is True
    assert first_dev.closed is True
    assert len(backend.created_devices) == 2
    second_dev = backend.created_devices[1]
    assert second_dev.writes[-1][2] == 52

    # Calibration test value
    cal = ctrl.send_test_value(42, unit="C", profile="oem_b1")
    assert cal["sent"] is True
    assert second_dev.writes[-1][1] == 42
    assert second_dev.writes[-1][3] == 0x01

    # Graceful shutdown sends a single 0 packet before closing
    ctrl.close()
    assert second_dev.closed is True
    assert second_dev.writes[-1][1] == 0  # oem_b1 last profile -> buf[1] == 0


def test_hid_busy_and_write_failure_backoff() -> None:
    clock = FakeClock(50.0)
    busy_backend = FakeHidBackend(fail_open="open failed: device busy")
    ctrl = cooler_display.CoolerDisplayController(
        hid_backend=busy_backend,
        clock=clock,
        reconnect_backoff_sec=5.0,
    )
    r1 = ctrl.send_metric(45)
    assert r1["sent"] is False
    assert r1["state"] == "Busy"
    assert len(busy_backend.created_devices) == 1

    # Within 5s backoff -> should not retry open immediately
    clock.advance(2.0)
    r2 = ctrl.send_metric(45)
    assert r2["sent"] is False
    assert len(busy_backend.created_devices) == 1

    # After 5s backoff -> retries open cleanly
    clock.advance(4.0)
    ctrl.send_metric(45)
    assert len(busy_backend.created_devices) == 2


# --- 3. Config Persistence & Corruption Recovery ---

def test_config_corrupted_recovery_and_atomic_roundtrip(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.json"

    # Missing file -> defaults
    default_cfg = config.load_config(cfg_file)
    assert default_cfg == config.AppConfig()

    # Corrupted JSON -> recovers to defaults
    cfg_file.write_text("{corrupt json!!!", encoding="utf-8")
    recovered = config.load_config(cfg_file)
    assert recovered == config.AppConfig()

    # Invalid field values -> sanitized back to defaults
    cfg_file.write_text(
        '{"temp_unit":"K","refresh_sec":99,"lcd_source":"Bogus","lcd_profile":"bad","lcd_enabled":"no","close_to_tray":1}',
        encoding="utf-8",
    )
    sanitized = config.load_config(cfg_file)
    assert sanitized == config.AppConfig()

    # Valid atomic save & reload roundtrip
    custom = config.AppConfig(
        temp_unit="F",
        refresh_sec=2.0,
        lcd_source="GPU Temp",
        lcd_profile="oem_b1",
        lcd_enabled=False,
        close_to_tray=False,
    )
    assert config.save_config(custom, cfg_file) is True
    assert not cfg_file.with_suffix(".json.tmp").exists()
    reloaded = config.load_config(cfg_file)
    assert reloaded == custom


# --- 4. Dynamic Drives, Universal GPU Fallback, Network & LCD Resolver ---

@pytest.mark.parametrize("drive_count", [1, 4, 6])
def test_dynamic_drive_discovery_across_pc_layouts(drive_count: int) -> None:
    collector._DRIVE_TOTAL_CACHE.clear()
    fake_parts = [
        types.SimpleNamespace(
            device=f"DEV{i}",
            mountpoint=f"VOL{i}:\\",
            fstype="NTFS",
            opts="rw,fixed",
        )
        for i in range(drive_count)
    ]
    # Add removable and empty fstype entries that must be filtered out
    fake_parts.append(types.SimpleNamespace(device="USB", mountpoint="USB0:\\", fstype="FAT32", opts="rw,removable"))
    fake_parts.append(types.SimpleNamespace(device="CD", mountpoint="CD0:\\", fstype="", opts="ro,cdrom"))

    fake_usage = types.SimpleNamespace(
        total=500 * (1024**3),
        used=200 * (1024**3),
        free=300 * (1024**3),
        percent=40.0,
    )

    with (
        patch.object(collector.psutil, "disk_partitions", return_value=fake_parts),
        patch.object(collector.psutil, "disk_usage", return_value=fake_usage),
    ):
        drives = collector.collect_drives()

    assert len(drives) == drive_count
    assert all(d["available"] and d["free_gb"] == 300.0 and d["total_gb"] == 500.0 for d in drives)


def test_non_nvidia_gpu_fallback_handles_amd_intel_cleanly() -> None:
    collector._GPU_FALLBACK.reset()
    with (
        patch.object(collector.subprocess, "run", side_effect=FileNotFoundError("no nvidia-smi")),
        patch.object(
            collector,
            "_run_ps_query",
            return_value=("GPU|AMD Radeon RX 7800 XT|56.5|32.0|16384|LHM WMI", None),
        ),
    ):
        gpu = collector.collect_gpu()

    assert gpu["available"] is True
    assert gpu["name"] == "AMD Radeon RX 7800 XT"
    assert gpu["source"] == "LHM WMI"
    assert gpu["temperature_c"] == 56.5
    assert gpu["load_percent"] == 32.0
    assert gpu["vram_total_gb"] == 16.0
    assert gpu["error"] is None


def test_network_delta_zero_dt_safe() -> None:
    collector._NET_TRACKER.reset()
    fake_io = types.SimpleNamespace(bytes_recv=1_000_000, bytes_sent=500_000)
    with (
        patch.object(collector.psutil, "net_io_counters", return_value=fake_io),
        patch.object(collector.time, "monotonic", return_value=200.0),
    ):
        n1 = collector.collect_network()
        n2 = collector.collect_network()
    assert n1["available"] and n2["available"]
    assert n2["down_mb_s"] == 0.0 and n2["up_mb_s"] == 0.0


def test_resolve_lcd_metric_all_five_modes_and_auto_cascade() -> None:
    full_snap = {
        "cpu": {"available": True, "temperature_c": 60.0, "percent": 25.0},
        "gpu": {"available": True, "temperature_c": 48.0},
        "ram": {"available": True, "percent": 41.5},
    }

    # Auto -> picks CPU Temp first
    m_auto_c = collector.resolve_lcd_metric(full_snap, "Auto", "C")
    assert m_auto_c == {"value": 60.0, "unit": "C", "source": "CPU Temp", "available": True}

    # Auto in F -> converts to Fahrenheit
    m_auto_f = collector.resolve_lcd_metric(full_snap, "Auto", "F")
    assert m_auto_f == {"value": 140.0, "unit": "F", "source": "CPU Temp", "available": True}

    # Auto when CPU Temp blocked -> cascades to GPU Temp
    no_cpu_temp = {
        "cpu": {"available": True, "temperature_c": None, "percent": 25.0},
        "gpu": {"available": True, "temperature_c": 48.0},
        "ram": {"available": True, "percent": 41.5},
    }
    m_gpu_fb = collector.resolve_lcd_metric(no_cpu_temp, "Auto", "C")
    assert m_gpu_fb == {"value": 48.0, "unit": "C", "source": "GPU Temp", "available": True}

    # Auto when both CPU & GPU Temps unavailable -> cascades to CPU Load %
    no_temps = {
        "cpu": {"available": True, "temperature_c": None, "percent": 33.2},
        "gpu": {"available": True, "temperature_c": None},
        "ram": {"available": True, "percent": 41.5},
    }
    m_load_fb = collector.resolve_lcd_metric(no_temps, "Auto", "C")
    assert m_load_fb == {"value": 33.2, "unit": "%", "source": "CPU Load %", "available": True}

    # Explicit modes
    assert collector.resolve_lcd_metric(full_snap, "CPU Temp", "C")["value"] == 60.0
    assert collector.resolve_lcd_metric(full_snap, "GPU Temp", "F")["value"] == 118.4
    assert collector.resolve_lcd_metric(full_snap, "CPU Load %", "F") == {
        "value": 25.0,
        "unit": "%",
        "source": "CPU Load %",
        "available": True,
    }
    assert collector.resolve_lcd_metric(full_snap, "RAM Used %", "C") == {
        "value": 41.5,
        "unit": "%",
        "source": "RAM Used %",
        "available": True,
    }
