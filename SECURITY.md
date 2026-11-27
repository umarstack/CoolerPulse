# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `1.0.x` | Yes |

## Architecture & Hardware Safety Guarantees

CoolerPulse is designed from the ground up for safe, transparent, user-mode operation on Windows:

1. **Strictly Read-Only System Telemetry:** Hardware metrics (CPU load, RAM usage, disk utilization, and GPU/CPU temperatures) are collected via standard user-mode APIs (`psutil`, read-only WMI queries, `nvidia-smi`, and optional user-hosted `root\LibreHardwareMonitor` WMI sensors).
2. **Zero Kernel Drivers:** CoolerPulse never installs, loads, or communicates with custom kernel-mode (`Ring-0`) drivers and never invokes `.NET PerformanceCounter` (avoiding `Perflib` event log errors).
3. **Strict USB-HID Device Isolation:** HID write operations are strictly restricted to devices matching **both** `VID=0x5131`, `PID=0x2007`, **and** `usage_page=0xFF00`. Generic USB relays or unrelated HID peripherals on other usage pages are never opened for writes. Users can also disable all HID output at any time via the **Enable Cooler LCD HID Output** toggle inside the **Calibrate** modal.
4. **Local-Only Operation & Zero Telemetry:** CoolerPulse makes zero outbound network connections and collects no analytics. Configuration and rotating logs are stored exclusively under `%LOCALAPPDATA%\CoolerPulse\`.

## Reporting a Vulnerability

If you discover a security issue, unsafe HID write edge case, or privilege-escalation vector in CoolerPulse:

1. **Do not open a public issue** for unpatched security vulnerabilities.
2. Report it privately using GitHub's **Security** tab -> **Report a vulnerability** (Private Vulnerability Reporting) in this repository.
3. Include:
   - Affected CoolerPulse version and Windows build
   - Detailed reproduction steps or proof-of-concept
   - Impact assessment and any suggested remediation

We aim to acknowledge reports within **48 hours** and provide a coordinated fix and release advisory as soon as a patch is verified.
