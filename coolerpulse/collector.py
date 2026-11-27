"""Universal, crash-free hardware telemetry collector for CoolerPulse.

Features:
- Dynamic multi-drive discovery (1 to 8 fixed local partitions via psutil, zero
  hardcoded drive letters, 300s capacity cache).
- Universal GPU telemetry: fast nvidia-smi primary + read-only WMI fallback
  (LibreHardwareMonitor/OpenHardwareMonitor + Win32_VideoController) for AMD/Intel GPUs.
- Safe CPU thermal chain: psutil -> LHM WMI -> OHM WMI -> MSAcpi_ThermalZoneTemperature
  with 45s negative-probe backoff.
- Zero-blocking Network throughput delta + 60-point rolling history + Session Min/Peak.
- Smart LCD value resolver supporting Auto, CPU Temp, GPU Temp, CPU Load %, RAM Used %.
"""

from __future__ import annotations

import math
import platform
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any

import psutil

from coolerpulse.logger import get_logger

MAX_DRIVES: int = 8
NVIDIA_SMI_TIMEOUT_SEC: float = 2.0
WMI_TIMEOUT_SEC: float = 2.0
WMI_ACTIVE_CACHE_SEC: float = 2.0
WMI_MISSING_BACKOFF_SEC: float = 45.0
GPU_FALLBACK_CACHE_SEC: float = 30.0
DRIVE_TOTAL_CACHE_SEC: float = 300.0
HISTORY_MAX_POINTS: int = 60

_BYTES_PER_GB: float = 1024.0 ** 3
_BYTES_PER_MB: float = 1024.0 ** 2
_CPU_WARMED_UP: bool = False
_CPU_MODEL_CACHE: str | None = None
_LOG = get_logger("collector")
_STATE_LOCK = threading.Lock()
_LAST_SENSOR_ERRORS: dict[str, str | None] = {}
_DRIVE_TOTAL_CACHE: dict[str, tuple[float, float]] = {}

_WMI_CPU_THERMAL_SCRIPT = (
    "$ErrorActionPreference='Stop';"
    "function Pick-CpuTemp($rows){"
    "  $patterns=@('Tctl/Tdie','Tdie','Package','Core Max','CPU','Cooler');"
    "  foreach($pat in $patterns){"
    "    $m=$rows|Where-Object{$_.Name -like \"*$pat*\" -and $_.Value -gt 10 -and $_.Value -lt 115}|Select-Object -First 1;"
    "    if($m){return [double]$m.Value}"
    "  }"
    "  $any=$rows|Where-Object{$_.Value -gt 10 -and $_.Value -lt 115}|Select-Object -First 1;"
    "  if($any){return [double]$any.Value};return $null"
    "};"
    "try{"
    "  $s=Get-CimInstance -Namespace root\\LibreHardwareMonitor -ClassName Sensor -Filter \"SensorType='Temperature'\";"
    "  $v=Pick-CpuTemp $s;"
    "  if($null -ne $v){Write-Output (\"OK|LHM WMI|\"+[math]::Round($v,1));exit 0}"
    "}catch{}"
    "try{"
    "  $s=Get-CimInstance -Namespace root\\OpenHardwareMonitor -ClassName Sensor -Filter \"SensorType='Temperature'\";"
    "  $v=Pick-CpuTemp $s;"
    "  if($null -ne $v){Write-Output (\"OK|OHM WMI|\"+[math]::Round($v,1));exit 0}"
    "}catch{}"
    "try{"
    "  $z=Get-CimInstance -Namespace root\\wmi -ClassName MSAcpi_ThermalZoneTemperature;"
    "  foreach($row in $z){"
    "    $c=([double]$row.CurrentTemperature/10.0)-273.15;"
    "    if($c -ge 10 -and $c -le 115){Write-Output (\"OK|ACPI|\"+[math]::Round($c,1));exit 0}"
    "  }"
    "}catch{}"
    "Write-Output 'NONE|User Mode Blocked|LHM/OHM WMI inactive and MSAcpi_ThermalZoneTemperature restricted'"
)

_WMI_GPU_FALLBACK_SCRIPT = (
    "$ErrorActionPreference='Stop';"
    "$adapter='Generic GPU';$vramMb='';"
    "try{"
    "  $vc=Get-CimInstance -Namespace root\\cimv2 -ClassName Win32_VideoController | Select-Object -First 1;"
    "  if($vc -and $vc.Name){$adapter=($vc.Name -replace '\\|',' ').Trim()};"
    "  if($vc -and $vc.AdapterRAM -and $vc.AdapterRAM -gt 0){$vramMb=[math]::Round([double]$vc.AdapterRAM/1MB,0)}"
    "}catch{}"
    "$temp='';$load='';$src='Win32_VideoController';"
    "foreach($pair in @(@('root\\LibreHardwareMonitor','LHM WMI'),@('root\\OpenHardwareMonitor','OHM WMI'))){"
    "  try{"
    "    $rows=Get-CimInstance -Namespace $pair[0] -ClassName Sensor;"
    "    $t=$rows|Where-Object{$_.SensorType -eq 'Temperature' -and $_.Name -like '*GPU*' -and $_.Value -gt 10 -and $_.Value -lt 115}|Select-Object -First 1;"
    "    $l=$rows|Where-Object{$_.SensorType -eq 'Load' -and $_.Name -like '*GPU*'}|Select-Object -First 1;"
    "    if($t -or $l){"
    "      if($t){$temp=[math]::Round([double]$t.Value,1)};"
    "      if($l){$load=[math]::Round([double]$l.Value,1)};"
    "      $src=$pair[1];break"
    "    }"
    "  }catch{}"
    "}"
    "Write-Output (\"GPU|$adapter|$temp|$load|$vramMb|$src\")"
)


def _record_sensor_state(
    sensor_key: str,
    error_msg: str | None,
    *,
    info_only: bool = False,
) -> None:
    """Log sensor transitions once on change and recovery once."""
    with _STATE_LOCK:
        previous = _LAST_SENSOR_ERRORS.get(sensor_key)
        if previous == error_msg:
            return
        _LAST_SENSOR_ERRORS[sensor_key] = error_msg

    if error_msg is not None:
        if info_only:
            _LOG.info("Sensor '%s' status: %s", sensor_key, error_msg)
        else:
            _LOG.warning("Sensor '%s' unavailable: %s", sensor_key, error_msg)
    elif previous is not None:
        _LOG.info("Sensor '%s' recovered.", sensor_key)


def _safe_float(raw: str) -> float | None:
    cleaned = raw.strip()
    if not cleaned or "n/a" in cleaned.lower() or "not supported" in cleaned.lower():
        return None
    try:
        val = float(cleaned)
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def _format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts)


def warm_up_cpu() -> None:
    """Prime psutil's non-blocking CPU counter."""
    global _CPU_WARMED_UP
    try:
        psutil.cpu_percent(interval=None)
        _CPU_WARMED_UP = True
    except Exception:
        pass


def _get_cpu_model_name() -> str:
    global _CPU_MODEL_CACHE
    if _CPU_MODEL_CACHE is not None:
        return _CPU_MODEL_CACHE

    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "ProcessorNameString")
                cleaned = " ".join(str(value).split())
                if cleaned:
                    _CPU_MODEL_CACHE = cleaned
                    return _CPU_MODEL_CACHE
        except Exception:
            pass

    fallback = platform.processor() or "CPU"
    _CPU_MODEL_CACHE = " ".join(fallback.split())
    return _CPU_MODEL_CACHE


def _run_ps_query(script: str, timeout_sec: float = WMI_TIMEOUT_SEC) -> tuple[str | None, str | None]:
    """Execute a short read-only PowerShell CIM query safely with timeout."""
    if sys.platform != "win32":
        return None, "WMI unavailable on non-Windows platform"

    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        script,
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
            creationflags=creationflags,
        )
    except FileNotFoundError:
        return None, "powershell.exe not found"
    except subprocess.TimeoutExpired:
        return None, f"WMI query timed out after {timeout_sec:.1f}s"
    except Exception as exc:
        return None, f"WMI query error: {exc}"

    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        return None, "WMI query returned no output"
    return lines[-1], None


def _read_psutil_cpu_temp_c() -> float | None:
    sensors_fn = getattr(psutil, "sensors_temperatures", None)
    if not callable(sensors_fn):
        return None
    try:
        temps = sensors_fn()
        if not temps:
            return None
        for key in ("k10temp", "zenpower", "coretemp", "cpu_thermal", "acpitz"):
            entries = temps.get(key)
            if entries:
                for entry in entries:
                    cur = getattr(entry, "current", None)
                    if isinstance(cur, (int, float)) and math.isfinite(cur) and 10.0 <= cur <= 115.0:
                        return round(float(cur), 1)
    except Exception:
        return None
    return None


class _CpuThermalCache:
    """Thread-safe CPU thermal reader with active cache and 45s negative backoff."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_check: float = 0.0
        self._has_sensor: bool = False
        self._cached: tuple[float | None, str | None, str, str | None] = (
            None,
            None,
            "User Mode Blocked",
            None,
        )

    def reset(self) -> None:
        with self._lock:
            self._last_check = 0.0
            self._has_sensor = False

    def read(self) -> tuple[float | None, str | None, str, str | None]:
        ps_temp = _read_psutil_cpu_temp_c()
        if ps_temp is not None:
            _record_sensor_state("cpu_temp", None, info_only=True)
            return ps_temp, "psutil", "psutil", None

        now = time.monotonic()
        with self._lock:
            ttl = WMI_ACTIVE_CACHE_SEC if self._has_sensor else WMI_MISSING_BACKOFF_SEC
            if self._last_check > 0.0 and (now - self._last_check) < ttl:
                return self._cached

        line, err = _run_ps_query(_WMI_CPU_THERMAL_SCRIPT, timeout_sec=WMI_TIMEOUT_SEC)
        if err is not None or not line:
            result = (None, None, "User Mode Blocked", err or "WMI thermal unavailable")
        else:
            parts = line.split("|", 2)
            if len(parts) == 3 and parts[0] == "OK":
                val = _safe_float(parts[2])
                if val is not None and 10.0 <= val <= 115.0:
                    src = parts[1].strip()
                    result = (round(val, 1), src, src, None)
                else:
                    result = (None, None, "User Mode Blocked", f"Out-of-range WMI temp: {parts[2]}")
            else:
                status = parts[1].strip() if len(parts) >= 2 and parts[1].strip() else "User Mode Blocked"
                diag = parts[2].strip() if len(parts) >= 3 else "No WMI thermal provider active"
                result = (None, None, status, diag)

        with self._lock:
            self._cached = result
            self._last_check = time.monotonic()
            self._has_sensor = result[0] is not None

        if result[0] is not None:
            _record_sensor_state("cpu_temp", None, info_only=True)
        else:
            _record_sensor_state("cpu_temp", result[3] or result[2], info_only=True)
        return result


class _GpuFallbackCache:
    """Read-only WMI fallback for non-NVIDIA GPUs (AMD Radeon / Intel Arc / iGPU)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_check: float = 0.0
        self._cached: dict[str, Any] | None = None

    def reset(self) -> None:
        with self._lock:
            self._last_check = 0.0
            self._cached = None

    def read(self, nvidia_err: str) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if self._cached is not None and (now - self._last_check) < GPU_FALLBACK_CACHE_SEC:
                return dict(self._cached)

        line, err = _run_ps_query(_WMI_GPU_FALLBACK_SCRIPT, timeout_sec=WMI_TIMEOUT_SEC)
        result: dict[str, Any] = {
            "available": False,
            "name": "GPU",
            "source": "Fallback",
            "temperature_c": None,
            "load_percent": None,
            "vram_used_mb": None,
            "vram_total_mb": None,
            "vram_used_gb": None,
            "vram_total_gb": None,
            "vram_percent": None,
            "clock_graphics_mhz": None,
            "clock_memory_mhz": None,
            "power_draw_w": None,
            "fan_speed_pct": None,
            "error": nvidia_err,
        }

        if err is None and line and line.startswith("GPU|"):
            parts = line.split("|")
            if len(parts) >= 6:
                adapter = parts[1].strip() or "GPU"
                temp_c = _safe_float(parts[2])
                load_pct = _safe_float(parts[3])
                vram_total_mb = _safe_float(parts[4])
                source = parts[5].strip() or "WMI"
                has_adapter_info = adapter != "Generic GPU" or temp_c is not None or load_pct is not None
                result.update(
                    {
                        "available": has_adapter_info,
                        "name": adapter,
                        "source": source,
                        "temperature_c": round(temp_c, 1) if temp_c is not None else None,
                        "load_percent": round(load_pct, 1) if load_pct is not None else None,
                        "vram_total_mb": round(vram_total_mb, 0) if vram_total_mb is not None else None,
                        "vram_total_gb": round(vram_total_mb / 1024.0, 2) if vram_total_mb is not None else None,
                        "error": None if has_adapter_info else nvidia_err,
                    }
                )

        with self._lock:
            self._cached = result
            self._last_check = time.monotonic()

        if result["available"]:
            _record_sensor_state("gpu", f"Using {result['source']} fallback ({result['name']})", info_only=True)
        else:
            _record_sensor_state("gpu", result["error"] or nvidia_err)

        return dict(result)


class _NetworkRateTracker:
    """Zero-blocking delta calculator for network throughput."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._prev_recv: int | None = None
        self._prev_sent: int | None = None
        self._prev_ts: float | None = None

    def reset(self) -> None:
        with self._lock:
            self._prev_recv = None
            self._prev_sent = None
            self._prev_ts = None

    def sample(self) -> dict[str, Any]:
        try:
            counters = psutil.net_io_counters()
            if counters is None:
                raise RuntimeError("net_io_counters returned None")
            now = time.monotonic()

            with self._lock:
                down_bps = 0.0
                up_bps = 0.0
                if (
                    self._prev_ts is not None
                    and self._prev_recv is not None
                    and self._prev_sent is not None
                ):
                    dt = now - self._prev_ts
                    if dt > 0.001:
                        down_bps = max(0.0, float(counters.bytes_recv - self._prev_recv) / dt)
                        up_bps = max(0.0, float(counters.bytes_sent - self._prev_sent) / dt)

                self._prev_recv = int(counters.bytes_recv)
                self._prev_sent = int(counters.bytes_sent)
                self._prev_ts = now

            _record_sensor_state("network", None)
            return {
                "available": True,
                "down_mb_s": round(down_bps / _BYTES_PER_MB, 3),
                "up_mb_s": round(up_bps / _BYTES_PER_MB, 3),
                "down_mbps": round((down_bps * 8.0) / 1_000_000.0, 2),
                "up_mbps": round((up_bps * 8.0) / 1_000_000.0, 2),
                "error": None,
            }
        except Exception as exc:
            err = f"Network read failed: {exc}"
            _record_sensor_state("network", err)
            return {
                "available": False,
                "down_mb_s": 0.0,
                "up_mb_s": 0.0,
                "down_mbps": 0.0,
                "up_mbps": 0.0,
                "error": err,
            }


class _TelemetryHistory:
    """Thread-safe 60-point rolling history and Session Min/Peak tracker."""

    def __init__(self, maxlen: int = HISTORY_MAX_POINTS) -> None:
        self._lock = threading.Lock()
        self._cpu_percent: deque[float] = deque(maxlen=maxlen)
        self._gpu_load: deque[float] = deque(maxlen=maxlen)
        self._gpu_temp_c: deque[float] = deque(maxlen=maxlen)
        self._cpu_temp_c: deque[float] = deque(maxlen=maxlen)
        self._cpu_temp_min: float | None = None
        self._cpu_temp_max: float | None = None
        self._gpu_temp_min: float | None = None
        self._gpu_temp_max: float | None = None

    def reset(self) -> None:
        with self._lock:
            self._cpu_percent.clear()
            self._gpu_load.clear()
            self._gpu_temp_c.clear()
            self._cpu_temp_c.clear()
            self._cpu_temp_min = None
            self._cpu_temp_max = None
            self._gpu_temp_min = None
            self._gpu_temp_max = None

    def record(self, cpu: dict[str, Any], gpu: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        with self._lock:
            if cpu.get("available") and cpu.get("percent") is not None:
                self._cpu_percent.append(float(cpu["percent"]))

            cpu_t = cpu.get("temperature_c") if cpu.get("available") else None
            if cpu_t is not None:
                ct = float(cpu_t)
                self._cpu_temp_c.append(ct)
                self._cpu_temp_min = ct if self._cpu_temp_min is None else min(self._cpu_temp_min, ct)
                self._cpu_temp_max = ct if self._cpu_temp_max is None else max(self._cpu_temp_max, ct)

            if gpu.get("available") and gpu.get("load_percent") is not None:
                self._gpu_load.append(float(gpu["load_percent"]))

            gpu_t = gpu.get("temperature_c") if gpu.get("available") else None
            if gpu_t is not None:
                gt = float(gpu_t)
                self._gpu_temp_c.append(gt)
                self._gpu_temp_min = gt if self._gpu_temp_min is None else min(self._gpu_temp_min, gt)
                self._gpu_temp_max = gt if self._gpu_temp_max is None else max(self._gpu_temp_max, gt)

            session = {
                "cpu_temp_min_c": self._cpu_temp_min,
                "cpu_temp_max_c": self._cpu_temp_max,
                "gpu_temp_min_c": self._gpu_temp_min,
                "gpu_temp_max_c": self._gpu_temp_max,
            }
            history = {
                "cpu_percent": list(self._cpu_percent),
                "gpu_load": list(self._gpu_load),
                "gpu_temp_c": list(self._gpu_temp_c),
                "cpu_temp_c": list(self._cpu_temp_c),
            }
            return session, history


_CPU_THERMAL = _CpuThermalCache()
_GPU_FALLBACK = _GpuFallbackCache()
_NET_TRACKER = _NetworkRateTracker()
_HISTORY = _TelemetryHistory()


def collect_cpu(sample_interval: float | None = 0.2) -> dict[str, Any]:
    """Collect CPU utilization, model, cores, frequency, and safe thermal chain."""
    global _CPU_WARMED_UP
    try:
        if sample_interval is None and not _CPU_WARMED_UP:
            psutil.cpu_percent(interval=None)
            time.sleep(0.15)
            _CPU_WARMED_UP = True
            usage = psutil.cpu_percent(interval=None)
        else:
            usage = psutil.cpu_percent(interval=sample_interval)
            _CPU_WARMED_UP = True

        physical_cores = psutil.cpu_count(logical=False)
        logical_cores = psutil.cpu_count(logical=True)

        freq_mhz: float | None = None
        try:
            freq = psutil.cpu_freq()
            if freq and freq.current:
                freq_mhz = round(float(freq.current), 0)
        except Exception:
            freq_mhz = None

        temp_c, temp_source, temp_status, temp_diag = _CPU_THERMAL.read()
        _record_sensor_state("cpu", None)
        return {
            "available": True,
            "name": _get_cpu_model_name(),
            "percent": round(float(usage), 1),
            "temperature_c": temp_c,
            "temp_source": temp_source,
            "temp_status": temp_status,
            "temp_diagnostic": temp_diag,
            "physical_cores": physical_cores,
            "logical_cores": logical_cores,
            "freq_mhz": freq_mhz,
            "error": None,
        }
    except Exception as exc:
        err = f"CPU read failed: {exc}"
        _record_sensor_state("cpu", err)
        return {
            "available": False,
            "name": _get_cpu_model_name(),
            "percent": None,
            "temperature_c": None,
            "temp_source": None,
            "temp_status": "CPU Offline",
            "temp_diagnostic": err,
            "physical_cores": None,
            "logical_cores": None,
            "freq_mhz": None,
            "error": err,
        }


def collect_ram() -> dict[str, Any]:
    """Collect RAM used, total, available GB, and percentage."""
    try:
        mem = psutil.virtual_memory()
        _record_sensor_state("ram", None)
        return {
            "available": True,
            "used_gb": round(mem.used / _BYTES_PER_GB, 2),
            "total_gb": round(mem.total / _BYTES_PER_GB, 2),
            "available_gb": round(mem.available / _BYTES_PER_GB, 2),
            "percent": round(float(mem.percent), 1),
            "error": None,
        }
    except Exception as exc:
        err = f"RAM read failed: {exc}"
        _record_sensor_state("ram", err)
        return {
            "available": False,
            "used_gb": None,
            "total_gb": None,
            "available_gb": None,
            "percent": None,
            "error": err,
        }


def collect_gpu(timeout_sec: float = NVIDIA_SMI_TIMEOUT_SEC) -> dict[str, Any]:
    """Collect NVIDIA GPU via nvidia-smi, falling back cleanly to WMI for AMD/Intel GPUs."""
    cmd = [
        "nvidia-smi",
        "--query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total,"
        "clocks.current.graphics,clocks.current.memory,power.draw,fan.speed",
        "--format=csv,noheader,nounits",
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0

    nvidia_err: str | None = None
    proc = None
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
            creationflags=creationflags,
        )
    except FileNotFoundError:
        nvidia_err = "nvidia-smi not found on PATH"
    except subprocess.TimeoutExpired:
        nvidia_err = f"nvidia-smi timed out after {timeout_sec:.1f}s"
    except Exception as exc:
        nvidia_err = f"nvidia-smi error: {exc}"

    if nvidia_err is None and proc is not None and proc.returncode == 0:
        lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
        if lines:
            parts = [part.strip() for part in lines[0].split(",")]
            if len(parts) >= 5:
                name = parts[0] or "NVIDIA GPU"
                temp_c = _safe_float(parts[1])
                load_pct = _safe_float(parts[2])
                vram_used_mb = _safe_float(parts[3])
                vram_total_mb = _safe_float(parts[4])
                clock_gfx = _safe_float(parts[5]) if len(parts) > 5 else None
                clock_mem = _safe_float(parts[6]) if len(parts) > 6 else None
                power_w = _safe_float(parts[7]) if len(parts) > 7 else None
                fan_pct = _safe_float(parts[8]) if len(parts) > 8 else None

                vram_used_gb = round(vram_used_mb / 1024.0, 2) if vram_used_mb is not None else None
                vram_total_gb = round(vram_total_mb / 1024.0, 2) if vram_total_mb is not None else None
                vram_percent = (
                    round((vram_used_mb / vram_total_mb) * 100.0, 1)
                    if vram_used_mb is not None and vram_total_mb and vram_total_mb > 0
                    else None
                )

                _record_sensor_state("gpu", None)
                return {
                    "available": True,
                    "name": name,
                    "source": "nvidia-smi",
                    "temperature_c": round(temp_c, 1) if temp_c is not None else None,
                    "load_percent": round(load_pct, 1) if load_pct is not None else None,
                    "vram_used_mb": round(vram_used_mb, 0) if vram_used_mb is not None else None,
                    "vram_total_mb": round(vram_total_mb, 0) if vram_total_mb is not None else None,
                    "vram_used_gb": vram_used_gb,
                    "vram_total_gb": vram_total_gb,
                    "vram_percent": vram_percent,
                    "clock_graphics_mhz": round(clock_gfx, 0) if clock_gfx is not None else None,
                    "clock_memory_mhz": round(clock_mem, 0) if clock_mem is not None else None,
                    "power_draw_w": round(power_w, 1) if power_w is not None else None,
                    "fan_speed_pct": round(fan_pct, 0) if fan_pct is not None else None,
                    "error": None,
                }
        nvidia_err = "nvidia-smi returned unexpected output"
    elif nvidia_err is None and proc is not None:
        nvidia_err = (proc.stderr or proc.stdout or "").strip() or f"nvidia-smi exit {proc.returncode}"

    return _GPU_FALLBACK.read(nvidia_err or "nvidia-smi unavailable")


def collect_drives(max_drives: int = MAX_DRIVES) -> list[dict[str, Any]]:
    """Dynamically discover fixed local drives (1..8) with 300s capacity caching."""
    results: list[dict[str, Any]] = []
    now = time.monotonic()

    try:
        partitions = psutil.disk_partitions(all=False)
    except Exception as exc:
        _record_sensor_state("drives_enum", f"disk_partitions failed: {exc}")
        return results

    seen: set[str] = set()
    fixed_parts = []
    for part in partitions:
        opts_lower = (part.opts or "").lower()
        fstype = (part.fstype or "").strip()
        mount = (part.mountpoint or "").strip()
        if not fstype or not mount:
            continue
        if "fixed" not in opts_lower:
            continue
        label = mount.rstrip("\\/").upper()
        if label in seen:
            continue
        seen.add(label)
        fixed_parts.append((label, mount))

    fixed_parts.sort(key=lambda item: item[0])

    for label, mount in fixed_parts[: max(1, max_drives)]:
        sensor_key = f"drive:{label}"
        try:
            usage = psutil.disk_usage(mount)
            free_gb = usage.free / _BYTES_PER_GB
            used_gb = usage.used / _BYTES_PER_GB

            cached = _DRIVE_TOTAL_CACHE.get(label)
            if cached is not None and (now - cached[1]) < DRIVE_TOTAL_CACHE_SEC:
                total_gb = cached[0]
            else:
                total_gb = round(usage.total / _BYTES_PER_GB, 2)
                _DRIVE_TOTAL_CACHE[label] = (total_gb, now)

            _record_sensor_state(sensor_key, None)
            results.append(
                {
                    "drive": label,
                    "mountpoint": mount,
                    "available": True,
                    "free_gb": round(free_gb, 2),
                    "used_gb": round(used_gb, 2),
                    "total_gb": total_gb,
                    "percent": round(float(usage.percent), 1),
                    "error": None,
                }
            )
        except Exception as exc:
            _DRIVE_TOTAL_CACHE.pop(label, None)
            err = f"Drive {label} unavailable: {exc}"
            _record_sensor_state(sensor_key, err)
            results.append(
                {
                    "drive": label,
                    "mountpoint": mount,
                    "available": False,
                    "free_gb": None,
                    "used_gb": None,
                    "total_gb": None,
                    "percent": None,
                    "error": err,
                }
            )

    return results


def collect_network() -> dict[str, Any]:
    """Collect real-time network download/upload speeds without blocking."""
    return _NET_TRACKER.sample()


def collect_system_info() -> dict[str, Any]:
    now = datetime.now()
    uptime_str: str | None = None
    try:
        uptime_str = _format_uptime(time.time() - psutil.boot_time())
    except Exception:
        uptime_str = None

    return {
        "hostname": platform.node() or "Windows PC",
        "os": f"{platform.system()} {platform.release()}",
        "timestamp": now.isoformat(timespec="seconds"),
        "display_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "uptime": uptime_str,
    }


def _convert_temp(temp_c: float, temp_unit: str) -> tuple[float, str]:
    if temp_unit in ("F", "°F"):
        return round((temp_c * 9.0 / 5.0) + 32.0, 1), "F"
    return round(temp_c, 1), "C"


def resolve_lcd_metric(
    snapshot: dict[str, Any],
    lcd_source: str = "Auto",
    temp_unit: str = "C",
) -> dict[str, Any]:
    """Resolve the exact display metric for the cooler LCD across all 5 modes.

    Auto cascades: CPU Temp -> GPU Temp -> CPU Load % so every PC gets a live readout.
    """
    cpu = snapshot.get("cpu", {})
    ram = snapshot.get("ram", {})
    gpu = snapshot.get("gpu", {})

    cpu_temp = cpu.get("temperature_c") if cpu.get("available") else None
    gpu_temp = gpu.get("temperature_c") if gpu.get("available") else None
    cpu_load = cpu.get("percent") if cpu.get("available") else None
    ram_pct = ram.get("percent") if ram.get("available") else None

    unit_norm = "F" if temp_unit in ("F", "°F") else "C"

    if lcd_source == "CPU Temp":
        if cpu_temp is not None:
            val, u = _convert_temp(float(cpu_temp), unit_norm)
            return {"value": val, "unit": u, "source": "CPU Temp", "available": True}
        return {"value": None, "unit": unit_norm, "source": "CPU Temp", "available": False}

    if lcd_source == "GPU Temp":
        if gpu_temp is not None:
            val, u = _convert_temp(float(gpu_temp), unit_norm)
            return {"value": val, "unit": u, "source": "GPU Temp", "available": True}
        return {"value": None, "unit": unit_norm, "source": "GPU Temp", "available": False}

    if lcd_source == "CPU Load %":
        if cpu_load is not None:
            return {"value": round(float(cpu_load), 1), "unit": "%", "source": "CPU Load %", "available": True}
        return {"value": None, "unit": "%", "source": "CPU Load %", "available": False}

    if lcd_source == "RAM Used %":
        if ram_pct is not None:
            return {"value": round(float(ram_pct), 1), "unit": "%", "source": "RAM Used %", "available": True}
        return {"value": None, "unit": "%", "source": "RAM Used %", "available": False}

    # Default / Auto cascade: CPU Temp -> GPU Temp -> CPU Load %
    if cpu_temp is not None:
        val, u = _convert_temp(float(cpu_temp), unit_norm)
        return {"value": val, "unit": u, "source": "CPU Temp", "available": True}
    if gpu_temp is not None:
        val, u = _convert_temp(float(gpu_temp), unit_norm)
        return {"value": val, "unit": u, "source": "GPU Temp", "available": True}
    if cpu_load is not None:
        return {"value": round(float(cpu_load), 1), "unit": "%", "source": "CPU Load %", "available": True}

    return {"value": None, "unit": unit_norm, "source": "Auto", "available": False}


def evaluate_system_health(
    stats: dict[str, Any],
    temp_unit: str = "C",
) -> dict[str, Any]:
    """Compute a 100% offline-safe system health score and diagnostic summary."""
    score = 100
    warnings: list[str] = []
    notes: list[str] = []
    sensor_offline = False

    def fmt_t(c_val: float) -> str:
        val, u = _convert_temp(c_val, temp_unit)
        return f"{val:.0f}°{u}"

    cpu = stats.get("cpu", {})
    ram = stats.get("ram", {})
    gpu = stats.get("gpu", {})
    drives = stats.get("drives", [])

    if not cpu.get("available"):
        sensor_offline = True
        score -= 10
        notes.append("CPU sensor offline")
    else:
        cpu_pct = cpu.get("percent") or 0.0
        if cpu_pct >= 90.0:
            score -= 20
            warnings.append(f"High CPU load ({cpu_pct:.0f}%)")
        elif cpu_pct >= 75.0:
            score -= 8
            notes.append(f"Elevated CPU load ({cpu_pct:.0f}%)")
        cpu_temp = cpu.get("temperature_c")
        if cpu_temp is not None:
            if cpu_temp >= 88.0:
                score -= 25
                warnings.append(f"CPU hot ({fmt_t(cpu_temp)})")
            elif cpu_temp >= 78.0:
                score -= 10
                notes.append(f"CPU warm ({fmt_t(cpu_temp)})")

    if not ram.get("available"):
        sensor_offline = True
        score -= 10
        notes.append("RAM sensor offline")
    else:
        ram_pct = ram.get("percent") or 0.0
        if ram_pct >= 90.0:
            score -= 22
            warnings.append(f"RAM nearly full ({ram_pct:.0f}%)")
        elif ram_pct >= 78.0:
            score -= 10
            notes.append(f"Elevated RAM usage ({ram_pct:.0f}%)")

    if not gpu.get("available"):
        sensor_offline = True
        score -= 8
        notes.append("GPU telemetry offline")
    else:
        gpu_temp = gpu.get("temperature_c")
        if gpu_temp is not None:
            if gpu_temp >= 83.0:
                score -= 25
                warnings.append(f"GPU hot ({fmt_t(gpu_temp)})")
            elif gpu_temp >= 74.0:
                score -= 10
                notes.append(f"GPU warm ({fmt_t(gpu_temp)})")
        vram_pct = gpu.get("vram_percent")
        if vram_pct is not None and vram_pct >= 92.0:
            score -= 12
            warnings.append(f"VRAM saturated ({vram_pct:.0f}%)")

    for drv in drives:
        letter = drv.get("drive", "?:")
        if not drv.get("available"):
            sensor_offline = True
            score -= 6
            notes.append(f"Drive {letter} offline")
            continue
        pct = drv.get("percent") or 0.0
        free_gb = drv.get("free_gb") or 0.0
        if pct >= 92.0 or free_gb < 20.0:
            score -= 15
            warnings.append(f"Drive {letter} low space ({free_gb:.0f} GB free)")
        elif pct >= 85.0:
            score -= 5
            notes.append(f"Drive {letter} {pct:.0f}% full")

    score = max(0, min(100, score))

    if warnings:
        status = "WARNING"
        summary = " • ".join(warnings[:2])
    elif score < 85 or notes:
        status = "DEGRADED" if sensor_offline and score >= 80 else "ELEVATED"
        summary = " • ".join(notes[:2])
    else:
        status = "OPTIMAL"
        parts: list[str] = []
        if cpu.get("available") and cpu.get("temperature_c") is not None:
            parts.append(f"CPU {fmt_t(cpu['temperature_c'])}")
        if gpu.get("available") and gpu.get("temperature_c") is not None:
            parts.append(f"GPU {fmt_t(gpu['temperature_c'])}")
        prefix = f"{', '.join(parts)} • " if parts else ""
        summary = f"{prefix}Thermals, memory, and all drives are running smoothly."

    return {"status": status, "score": score, "summary": summary}


def collect_stats(
    cpu_sample_interval: float | None = 0.2,
    temp_unit: str = "C",
) -> dict[str, Any]:
    """Collect a complete, universal, crash-safe telemetry snapshot."""
    cpu = collect_cpu(sample_interval=cpu_sample_interval)
    ram = collect_ram()
    gpu = collect_gpu()
    drives = collect_drives()
    network = collect_network()
    session, history = _HISTORY.record(cpu, gpu)

    stats: dict[str, Any] = {
        "system": collect_system_info(),
        "cpu": cpu,
        "ram": ram,
        "gpu": gpu,
        "drives": drives,
        "network": network,
        "session": session,
        "history": history,
    }
    stats["health"] = evaluate_system_health(stats, temp_unit=temp_unit)
    return stats
