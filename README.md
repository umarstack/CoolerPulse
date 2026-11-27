# CoolerPulse

[![Release v1.0.0](https://img.shields.io/github/v/release/umerjuttx/CoolerPulse?style=flat-square&color=38BDF8&label=Release)](https://github.com/umerjuttx/CoolerPulse/releases/latest)
[![Windows Build CI](https://img.shields.io/github/actions/workflow/status/umerjuttx/CoolerPulse/release.yml?style=flat-square&label=Windows%20Build%20CI)](https://github.com/umerjuttx/CoolerPulse/actions/workflows/release.yml)
[![Downloads](https://img.shields.io/github/downloads/umerjuttx/CoolerPulse/total?style=flat-square&color=22C55E&label=Downloads)](https://github.com/umerjuttx/CoolerPulse/releases)
[![Windows 10/11](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-0078D6?style=flat-square)](https://github.com/umerjuttx/CoolerPulse)
[![License: MIT](https://img.shields.io/badge/License-MIT-38BDF8?style=flat-square)](LICENSE)

**CoolerPulse** is a fast, crash-free, open-source Windows hardware telemetry dashboard and real-time USB-HID LCD controller for digital AIO liquid coolers (`VID:0x5131 / PID:0x2007`). Built with zero kernel drivers and zero `.NET PerformanceCounter` bloat, it keeps your cooler LCD updated smoothly while running at an **ultra-light ~14 MB System Tray footprint** and near-0% background CPU.

---

## Direct Download (`v1.0.0`)

- **Windows 10 / 11 Standalone Executable:** [Download `CoolerPulse.exe`](https://github.com/umerjuttx/CoolerPulse/releases/latest/download/CoolerPulse.exe)
- **Checksums:** [Download `SHA256SUMS.txt`](https://github.com/umerjuttx/CoolerPulse/releases/latest/download/SHA256SUMS.txt)
- **All Releases & Release Notes:** [GitHub Releases](https://github.com/umerjuttx/CoolerPulse/releases)

### Verify SHA-256 Integrity (Recommended)

After downloading `CoolerPulse.exe`, verify its checksum in PowerShell against the published hash in `SHA256SUMS.txt`:

```powershell
Get-FileHash .\CoolerPulse.exe -Algorithm SHA256
```

---

## Supported Hardware

| USB Identifier | HID Interface | Compatible Cooler Families |
|---|---|---|
| `VID:0x5131` / `PID:0x2007` | Usage Page `0xFF00` | Thunder AIO (Polaris, Hurricane, Jezebel, Arctic) |
| `VID:0x5131` / `PID:0x2007` | Usage Page `0xFF00` | Gamemax Iceburg Digital Series |
| `VID:0x5131` / `PID:0x2007` | Usage Page `0xFF00` | Jonsbo TH-240 / TH-360 Digital Series |

> **USB Relay Safety Note:** Some generic USB relay modules reuse `VID:0x5131 / PID:0x2007`. CoolerPulse strictly restricts HID writes to `usage_page=0xFF00` and provides an **Enable Cooler LCD HID Output** kill-switch inside the **Calibrate** modal so you can disable HID writes completely whenever needed.

Have another digital AIO cooler display you would like supported? Open a [Hardware Support Request](https://github.com/umerjuttx/CoolerPulse/issues/new?template=hardware_support.yml).

---

## Key Features

- **Ultra-Light ~14 MB System Tray Footprint** — Suspends UI widget/canvas redraws and trims unused UI working-set memory when minimized to the System Tray, keeping background CPU near `0%`.
- **Real-Time Cooler LCD Telemetry** — Streams smooth 1.0s USB-HID updates with automatic sleep/wake handle recovery and graceful zero-reset on exit.
- **5 Metric Modes** — Choose `Auto` (`CPU Temp → GPU Temp → CPU Load %`), `CPU Temp`, `GPU Temp`, `CPU Load %`, or `RAM Used %`, with live `°C / °F` switching.
- **Built-In 1-Click LCD Calibrator** — Read-only HID Device Inspector, firmware profile switcher (`Profile A: buf[2]` / `Profile B: buf[1]`), and a safe 3-second `Send Test 42°` button.
- **Dynamic Multi-Drive & Multi-GPU Support** — Automatically discovers 1 to 8 local fixed drives and supports NVIDIA (`nvidia-smi`) plus AMD/Intel GPUs via read-only WMI fallback.
- **Zero Kernel Drivers & Zero Bloat** — Never uses `.NET PerformanceCounter` (no `Perflib 1023` event-log errors), makes zero outbound network calls, and stores settings/logs cleanly in `%LOCALAPPDATA%\CoolerPulse\`.

---

## Quick Start

1. Download **[CoolerPulse.exe](https://github.com/umerjuttx/CoolerPulse/releases/latest/download/CoolerPulse.exe)** and optionally verify its SHA-256 hash.
2. Double-click **`CoolerPulse.exe`** to open the live dashboard and connect automatically to your cooler LCD.
3. *(Optional)* Enable **`Start with Windows (minimized to tray)`** in the bottom bar for silent boot startup (`--minimized`), and close the window (`X`) anytime to keep your cooler LCD running in the System Tray.

### Optional: Live CPU Die Temperature (`Tctl/Tdie`)

Windows 11 restricts standard user-mode applications from reading AMD Ryzen / Intel CPU die thermal MSR registers directly. If you want live CPU die temperatures in CoolerPulse without installing custom drivers:

1. Run the open-source **[LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor)** in the background (with its default WMI sensor server enabled).
2. CoolerPulse automatically detects `root\LibreHardwareMonitor` within 45 seconds and switches seamlessly from `User Mode Blocked` to live CPU die temperature.

---

## Build from Source

Requires Python 3.12+ on Windows 10/11:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# Run automated tests
.\.venv\Scripts\pytest.exe -v tests/test_core.py

# Run directly from source
.\.venv\Scripts\python.exe app.py

# Build standalone CoolerPulse.exe
.\.venv\Scripts\pyinstaller.exe --noconfirm --clean --onefile --noconsole --paths . `
  --collect-all customtkinter --collect-all hidapi `
  --hidden-import hid --hidden-import pystray._win32 --hidden-import PIL `
  --exclude-module matplotlib --exclude-module numpy --exclude-module pandas `
  --exclude-module scipy --exclude-module tkinter.test --exclude-module unittest `
  --name CoolerPulse app.py
```

---

## Security, Changelog & Contributing

- **Security & Hardware Safety:** See [SECURITY.md](SECURITY.md) for read-only telemetry guarantees, strict HID isolation, and private vulnerability reporting.
- **Release History:** See [CHANGELOG.md](CHANGELOG.md).
- **Bug Reports & Hardware Requests:** Use the structured templates in [GitHub Issues](https://github.com/umerjuttx/CoolerPulse/issues).

---

## License

Released under the [MIT License](LICENSE).
