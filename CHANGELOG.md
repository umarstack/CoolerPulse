# Changelog

All notable changes to **CoolerPulse** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-11-27

### Added
- **Real-Time USB-HID AIO Cooler LCD Driver (`0x5131:0x2007`)**
  - Strict `VID=0x5131`, `PID=0x2007`, `usage_page=0xFF00` device matching to prevent interference with generic USB relays and unrelated HID devices.
  - Smooth 1.0-second telemetry updates with automatic sleep/wake handle recovery and graceful zero-reset on exit.
  - Supports Thunder AIO (Polaris, Hurricane, Jezebel, Arctic), Gamemax Iceburg Digital Series, and Jonsbo TH-240 / TH-360 Digital Series.
- **5 Display Metric Modes & Live Unit Switching**
  - `Auto` (`CPU Temp -> GPU Temp -> CPU Load %`), `CPU Temp`, `GPU Temp`, `CPU Load %`, and `RAM Used %` with live `°C / °F` toggle.
- **Built-In 1-Click LCD Calibrator**
  - Read-only HID Device Inspector, firmware byte-offset profile switcher (`Profile A: buf[2]` / `Profile B: buf[1]`), safe 3-second `Send Test 42°` verification button, and an **Enable Cooler LCD HID Output** kill switch.
- **Dynamic Multi-Drive & Multi-GPU Telemetry**
  - Automatic discovery of 1 to 8 fixed local drives and multi-vendor GPU telemetry (NVIDIA via `nvidia-smi`, AMD/Intel via read-only WMI fallback).
  - Optional zero-driver CPU Die Temperature (`Tctl/Tdie`) via auto-detected `root\LibreHardwareMonitor` WMI sensor namespace.
- **Ultra-Lightweight System Tray Architecture**
  - Suspends dashboard canvas redraws and trims unused UI working-set memory when minimized to the System Tray (~14 MB footprint, near-0% CPU).
  - Optional `Start with Windows (minimized to tray)` startup toggle (`--minimized`) and clean local persistence under `%LOCALAPPDATA%\CoolerPulse\`.
- **Automated Windows Release Pipeline**
  - GitHub Actions workflow (`windows-latest`) that runs `py_compile`, executes `pytest`, builds standalone `CoolerPulse.exe` via PyInstaller, generates `SHA256SUMS.txt`, and publishes tagged GitHub Releases automatically.
