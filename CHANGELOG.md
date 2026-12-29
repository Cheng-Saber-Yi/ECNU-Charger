# Changelog

All notable changes to the public `ECNU-Charger` codebase are documented here.
(Internal deployment logs, real device codes, personal IPs, and screenshots are intentionally excluded.)

## [1.0.0] - 2026-12-29
### Added & Refined
- **Safe passcode rotation (`tools/auth_tls_setup.py change-password`)**: Interactive zero-echo rotation with current passcode verification, fresh salted `scrypt` hash, atomic `os.replace()` write, `credential_version` bump, zero TLS cert/DB impact, and automatic rollback-safe error handling.
- **Immediate live session invalidation (`tools/server.py`)**: Hot-reloads `private/auth_config.json` on `(mtime_ns, size, inode)` change and clears active sessions immediately when credentials rotate (zero restart required).
- **4-Mode Onboarding Documentation**: Clarified Demo Mode, Local Live Mode, Campus LAN HTTPS Mode, and Off-Campus aTrust HTTPS Mode plus ECNU student subset-device setup in `README.md`, `README_ZH.md`, `docs/INSTALL_AND_CONFIG_ZH.md`, and `docs/USER_GUIDE_ZH.md`.
- Added `tests/test_password_change.py` (3 regression tests; public suite now `23/23`).

### Released
- Promoted `ECNU-Charger` to formal **`v1.0.0`** under the **MIT License** after completing standalone Windows verification (no IDE, no desktop VPN; 6 consecutive `13/13` cycles after transient first-cycle UI timing errors failed closed and auto-recovered cleanly).
- Includes isolated `DEMO_SIMULATION` mode (`START_DEMO.bat`), Schema v5 additive model with banned-code triggers, hardened optional HTTPS + `scrypt` dashboard, IPC hard timeouts (`15s`/`2s`), bounded `hit_other_window` retries, startup preflight & directory-ownership guards, global environment short-circuiting, and `20/20` public automated tests.
- Known notes: optional bounded retry for transient `expected_modal_got_home` / `RETURN_HOME_FAILED` UI timing glitches may be added in `v1.0.1`; iPad landscape UI refresh and off-campus iPad + VPN remain `NOT_TESTED`.

## [1.0.0-rc3] - 2026-12-29
### Fixed
- **Startup preflight & isolation guards (`tools/server.py`, `tools/monitor_ctl.py`, `START_LOCAL_MONITOR.bat`, `START_MONITOR.bat`)**:
  - `server.py` refuses to bind its port if the target SQLite database is missing (eliminating zombie `database_not_found` listeners).
  - `monitor_ctl.py` partitions running processes by exact `<root>\tools\` path (preventing nested RC/staging processes from hijacking production), verifies DB health and `PRODUCTION_WRITE_ENABLED`, verifies the target window is found/visible/not minimized/logged in before launching the collector, and checks `/api/v5/overview` after startup.
  - `START_LOCAL_MONITOR.bat` clears inherited `ECNU_*` env vars, prints resolved `Project Root`, and propagates non-zero exit codes cleanly.
  - `round46_scheduler.py` short-circuits immediately on global window/environment failures (e.g. `window_minimized`) instead of failing all 13 devices sequentially.
- Added `tests/test_startup_guards.py` (8 regression tests; public suite now `20/20`).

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
