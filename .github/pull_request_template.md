## Summary

<!-- Briefly describe what this PR changes and why. -->

Fixes #(issue)

## Type of Change

- [ ] Bug fix (non-breaking change fixing an issue)
- [ ] New feature / hardware support (non-breaking change adding functionality)
- [ ] Performance or reliability improvement
- [ ] Documentation or CI/CD update

## Verification Checklist

- [ ] `.\.venv\Scripts\pytest.exe -v tests/test_core.py` passes (100% PASS)
- [ ] `python -m py_compile` passes across all modified `.py` files
- [ ] Zero hardcoded personal paths (e.g., `C:\Users\<name>`), credentials, or secrets in any file
- [ ] USB-HID safety preserved: writes remain strictly scoped to validated `VID:PID` + `usage_page=0xFF00` devices with kill-switch support
- [ ] Zero kernel drivers and zero `.NET PerformanceCounter` dependencies introduced
- [ ] Tested on Windows 10/11 (dashboard UI, System Tray mode, and graceful shutdown)
