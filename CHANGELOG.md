# Changelog

All notable changes to the public `ECNU-Charger` codebase are documented here.
(Internal deployment logs, real device codes, personal IPs, and screenshots are intentionally excluded.)

## [1.0.0-rc2] - 2026-12-29
### Changed
- Adopted the **MIT License** (`LICENSE`, `pyproject.toml`) and removed `LICENSE.PROPOSAL.md`.
- Updated documentation and version metadata (`VERSION`, `pyproject.toml`, `README.md`, `README_ZH.md`) to `1.0.0-rc2`.
- Note: Pending manual VPN-off 3-cycle standalone live verification and final maintainer upload approval before tagging `v1.0.0`.

## [1.0.0-rc1] - 2026-12-29
### Added
- **Isolated Demo Mode**: `tools/init_demo_db.py`, `data_demo_template/`, and `START_DEMO.bat` generating 100% fictional 13-device / 130-socket Schema v5 data tagged `DEMO_SIMULATION` (zero real QR codes, zero WeChat, zero campus network required).
- **Dashboard Demo Banner & `/` Redirect**: Clear `DEMO_SIMULATION` visual banner and non-official disclaimer footer in `realtime_dashboard.html`; `/` redirects cleanly to `/dashboard` when legacy `app.html` is absent.
- **Standalone Engineering & Docs**: `README.md`, `README_ZH.md`, `SECURITY.md`, `LICENSE.PROPOSAL.md`, `requirements.txt`, `pyproject.toml`, `docs/INSTALL_AND_CONFIG_ZH.md`, `docs/USER_GUIDE_ZH.md`, `docs/ARCHITECTURE.md`.
- **Public Verification Suite**: `tests/test_demo_and_public_api.py` and `tests/test_ipc_and_retry.py` covering demo initialization, API endpoints, auth/TLS/CSRF/lockout, DHCP drift, IPC hard timeouts, and bounded `hit_other_window` retries.
- **Fail-Closed Public Default**: `PRODUCTION_WRITE_ENABLED = False` by default in `tools/round46_prod_writer.py`.

### Included Core Capabilities
- Schema v5 additive database design (`spatial_groups`, `deprecated_device_codes`, integrity triggers, views) with WAL-safe backup utility.
- Unified read-only `'输入编码充电'` UIA collector & scheduler with `CROSS_CLIENT_OPERATIONAL_LIVE` semantics, hard IPC timeouts (`15s` command / `2s` quit), dual stdout/stderr reader threads, and `hit_other_window` (`2s x 2`) bounded retry.
- Hardened read-only dashboard server (`scrypt` auth, `HttpOnly; SameSite=Strict; Secure` cookie, CSRF Origin check, `429` lockout, security headers, honest PID-verified collector heartbeat).
- Responsive mobile-friendly card layout (`<=700px`), labeled iOS date-time inputs, and standalone Windows launcher scripts (`START_LOCAL_MONITOR.bat`, `START_MONITOR.bat`, `STATUS_MONITOR.bat`, `STOP_MONITOR.bat`).
- Note: Pending final maintainer open-source license selection and manual VPN-off standalone live verification gate before final `v1.0.0` tag.
