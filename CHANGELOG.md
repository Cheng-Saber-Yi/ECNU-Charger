# Changelog

All notable changes to the public `ECNU-Charger` codebase are documented here.
(Internal deployment logs, real device codes, personal IPs, and screenshots are intentionally excluded.)

## [1.2.0] - 2026-12-29
### Released
- Promoted **`ECNU-Charger v1.2.0`** (MIT License) after completing Round 7.1 development, Round 7.2 clean-install cross-drive GUI + live 2-device acceptance, and Round 7.3 shutdown lifecycle hardening.
- **Final Fix in `v1.2.0` (`tools/app_launcher_gui.py`)**:
  - Replaced unguarded background thread `self.after(...)` callbacks with an ordered shutdown event (`_closing`), `WM_DELETE_WINDOW` handler (`_on_close`), `destroy()` override, active daemon thread tracking (`_track_thread`), safe exception message capture, and `_safe_after()` guards against `RuntimeError`/`tk.TclError`.
  - Audited `expected_modal_got_home` in `tools/round45f_code_entry_collector.py:1062–1078` (root cause: single UIA click dropped during mini-program transition/idle animation, polls `10 × 0.45s = 4.5s`, recovers cleanly to home and fail-closes with zero dirty writes and automatic recovery on next 300s cycle). Kept all safety gates strictly unchanged.
  - Added `test_16_control_panel_clean_shutdown_race` and `test_17_control_panel_diag_safe_after_when_closing` (**`49/49`** tests passing).
- **Verified Scope & Honest Limitations**:
  - Live UIA auto-collection is verified **only for 14-digit codes on 10-port `麦希充` and `电精灵` (`front_view_right_to_left`)**; other device types/port counts/directions remain experimental and are hard-excluded from the live collection queue.
  - Independent cross-drive clean-install live run (2 devices × 3 cycles × 300s): **`5/6` (`83.3%`)** (`INFO-N-1` `3/3`, `LIB-E-M1` `2/3`; Cycles 2–3 both **`2/2`**, `0` mismatches between `8765` and `8766`).
  - Cross-drive isolated install (Chinese + space path): **PASS**; second physical PC: **`NOT_TESTED`**; Python-missing prompt: **`SIMULATED_PASS`**; Clash Verge disabled standalone test: **`NOT_TESTED`**.
  - Public student shared dashboard remains **disabled by default** (`127.0.0.1:8766`); long-term campus sharing requires appropriate authorization.

## [1.2.0-rc2] - 2026-12-29
### Fixed (Round 7.2 Real Clean-Install & GUI Visual Acceptance)
- **Tkinter Wizard Layout & DPI Fixes (`tools/setup_wizard_gui.py`)**:
  - Packed footer buttons (`上一步` / `下一步` / `保存全部配置并关闭`) with `side="bottom"` before notebook expansion and increased default geometry to `1080×760` (`minsize 960×660`) so footer buttons never clip on high-DPI Windows.
  - Wrapped long mode radio descriptions into separate non-clipped `ttk.Label`s; wrapped Tab 3 write-auth checkbox cleanly onto two lines.
  - Added horizontal/vertical scrollbars and widened Tab 2 Treeview columns (`脱敏编码` `170px`, `顺序` `72px`, short direction labels `10→01`/`01→末尾`); normalized `display_name`/`device_name` and capability badge safely inside `_refresh_device_tree()`.
- **Unified Control Panel Layout (`tools/app_launcher_gui.py`)**:
  - Increased default geometry to `980×680` (`minsize 900×600`), wrapped header subtitle onto two lines, changed initial placeholders to `读取中…`, and kept the bottom output log box generously visible.
- **Headless Installer Output Polish (`SETUP.bat`)**:
  - Moved `[INFO] Launching GUI Setup Wizard...` message below the `--no-gui` / `--check-only` / `--json` early exit guard.
- **Live Collection Queue Hardening (`tools/round45_uia_pipeline.py`, `tools/round45f_code_entry_collector.py`)**:
  - Tagged `collection_capability_verified` strictly on every loaded task and hard-excluded experimental/unverified devices (non-10-port, non-`麦希充`/`电精灵`, non-14-digit, or `front_view_left_to_right`) from the real live collection queue (`NO_VERIFIED_LIVE_DEVICES_IN_REGISTRY` fail-closed if zero verified devices remain).
- Added `tests/test_v120_setup_and_wizard.py::test_15_experimental_excluded_from_live_queue` (**`47`** automated tests total).

## [1.2.0-rc1] - 2026-12-29
### Added (Round 7.1 — One-Click Setup & Standalone Deployment Wizard)
- **Windows One-Click Installer (`SETUP.bat`, `tools/setup_env.py`)**:
  - Checks Windows version and Python `3.11+` (displays official `python.org` / `winget` guidance if missing; never silently downloads unverified binaries).
  - Creates isolated `.venv` (idempotent rerun, preserves existing configs/registry/DBs), installs `requirements.txt`, verifies `sqlite3`/`json`/`ssl`/`http.server`/`tkinter`/`cryptography`, detects free ports & WLAN IPv4/SSID/aTrust, probes WeChat/PowerShell/UIA with hard timeouts (`10s`/`6s`/`15s`), and supports Chinese paths, spaces, and non-system drives.
  - Clears inherited `ECNU_*` env vars; zero dependency on Antigravity, Clash Verge, AI APIs, or developer accounts.
- **Tkinter Graphical Configuration Wizard (`tools/setup_wizard_gui.py`) & Headless Core (`tools/device_config_manager.py`, `tools/db_bootstrap.py`)**:
  - 4-step wizard: (1) mode selection (`demo` / `private_live` / `campus_shared`), (2) `1..N` user-owned device CRUD + JSON/CSV import with strict validation (duplicates, malformed/placeholder/banned codes, port bounds, honest capability flagging), (3) safe Schema v5 DB creation (refuses overwrites, WAL-safe backup & independent temp restore verification before upgrade check, explicit local opt-in `private/prod_write_auth.json` refusing `mock_history.db` and `demo*` DBs), (4) network/port/DHCP detection plus GUI `scrypt` password rotation and local CA/TLS issuance (no manual JSON edits, no automatic firewall modification).
- **Unified Graphical Control Panel (`START_ECNU_CHARGER.bat`, `tools/app_launcher_gui.py`)**:
  - One-click start/stop monitoring (checks WeChat/麦希充 foreground, prevents duplicates), open private (`8765`) & toggle/open public (`8766`) dashboards, launch wizard, inspect status, export sanitized `public_status.json`, verified WAL-safe backup, diagnostics, and read-only update check (`5s` timeout, zero telemetry).
- **Dynamic `1..N` Device & Custom Area Support**:
  - Removed hardcoded 13-device / 130-socket / fixed-zone assumptions in `tools/round45_uia_pipeline.py`, `tools/public_status_schema.py`, `public_dashboard.html`, `tools/server.py`, and `realtime_dashboard.html`; cleared `"expected_ssid"` default in `PUBLIC_DASHBOARD_CONFIG.example.json` and `tools/public_ctl.py`.
  - Honestly keeps verified live UIA collection scope limited to **10-port 麦希充/电精灵 14-digit codes (`front_view_right_to_left`)** while labeling other brands/port counts/directions as experimental.
- **New User Documentation & Tests**:
  - Added `docs/QUICK_START_ZH.md`, `docs/SETUP_GUIDE_ZH.md`, `docs/TROUBLESHOOTING_ZH.md`; updated `README.md`, `README_ZH.md`, `SECURITY.md`, `docs/ARCHITECTURE.md`.
  - Added `tests/test_v120_setup_and_wizard.py` (**14** new tests; total suite **`46`** tests).
- Note: Pending Round 7.2 real-machine fresh-install acceptance before formal `v1.2.0` release.

## [1.1.0] - 2026-12-29
### Released
- Promoted **`ECNU-Charger v1.1.0`** (MIT License) after completing controlled campus Wi-Fi (`ECNU-1X`), off-campus 4G/5G + official ECNU `aTrust`, and 3-cycle live collector integration verification (building on `v1.1.0-rc1` and `v1.1.0-rc2`).
- Highlights:
  - Isolated zero-login campus student shared server (`tools/public_server.py`, default disabled, `127.0.0.1:8766`) completely decoupled from unchanged private management server (`tools/server.py`, HTTPS + `scrypt`, port `8765`).
  - Strict read-only allowlist serializer & egress leak guard (`tools/public_status_schema.py`) plus optional air-gapped snapshot exporter (`tools/public_status_exporter.py`).
  - Mobile/iPad/desktop-responsive student UI (`public_dashboard.html`) with confirmed physical layout (`INFO-N 2→1→3`, 5 library groups without inferred L/R), `10 → 01` front-view sockets, quick-free filter & jump chips, inline SVG favicon, 30s UI refresh (300s collection), and mandatory non-official disclaimer.
  - Honest staleness/partial-failure handling (expired, offline, failed, or low-confidence devices contribute `0` to `confirmed_free`).
  - Live 3-cycle controlled integration achieved **`38/39` device reads (`97.4%`)**, `380/390` sockets, `0` duplicates, `0` bad writes (Cycle 1: `12/13` with one transient `expected_modal_got_home` fail-closed cleanly as `PARTIAL_STALE`; Cycles 2–3: auto-recovered to `13/13` `100%` `LIVE`).
  - Independent launcher scripts (`START_PUBLIC_DASHBOARD.bat`, `STOP_PUBLIC_DASHBOARD.bat`, `STATUS_PUBLIC_DASHBOARD.bat`, `tools/public_ctl.py`), **`32/32`** automated tests passing, and clean privacy scan.
- Note: Campus-wide long-term deployment (stable address/domain, trusted HTTPS via school reverse proxy/PKI, and formal network authorization) is **not yet implemented** and remains a separate operational phase.

## [1.1.0-rc2] - 2026-12-29
### Fixed & Polished (Round 5.2 Real-Environment Verification)
- Added inline SVG data-URI favicon to `public_dashboard.html` to eliminate harmless browser `/favicon.ico` `404` requests observed on mobile/iPad browsers.
- Updated `docs/STUDENT_GUIDE_ZH.md` and `docs/ADMIN_DEPLOYMENT_GUIDE_ZH.md` with Round 5.2 verified behavior:
  - Campus Wi-Fi (`ECNU-1X`) zero-login phone + iPad access (Safari + WeChat built-in browser).
  - Off-campus 4G/5G + official ECNU `aTrust` verified with workstation aTrust kept `Disconnected`.
  - 3-cycle live collector integration verified (`38/39` device reads, `380/390` sockets, `0` duplicates, `0` bad writes; transient Cycle 1 `expected_modal_got_home` fail-closed cleanly and auto-recovered on Cycles 2–3).
  - Verified live `PARTIAL_STALE` vs `LIVE` transitions and exact `0` mismatch between private (`8765`) and public (`8766`) fresh device counts.

## [1.1.0-rc1] - 2026-12-29
### Added
- **Isolated Campus Public Student Shared View (`tools/public_server.py`, `public_dashboard.html`)**:
  - Separate process & port (`127.0.0.1:8766`, **disabled by default**) so private management server (`tools/server.py`, port `8765`) security posture remains completely unchanged.
  - Zero-login responsive UI for phone (`375px`/`390px`), iPad (`768px`/`1024px`), and desktop (`1440px`) with zero horizontal scroll, confirmed layout (`INFO-N 2→1→3`, 5 library groups without inferred L/R), front-view `10 → 01` socket ordering, quick "only free" filter + jump chips, distinct color/symbol semantics (`FREE`/`OCCUPIED`/`FAULT`/`UNKNOWN`/`STALE`), 30s UI polling (300s collection), and mandatory non-official disclaimer.
- **Strict Allowlist Schema & Egress Leak Guard (`tools/public_status_schema.py`)**:
  - Opens SQLite strictly read-only (`?mode=ro` + `PRAGMA query_only = ON`), rebuilds payload from explicit allowlist, blocks 12–18 digit codes / paths / IPv4s / private keys / forbidden keys, and never counts stale, offline, failed, or low-confidence devices toward `confirmed_free`.
- **Optional Air-Gapped Snapshot Exporter (`tools/public_status_exporter.py`)**:
  - Atomic JSON export with dynamic staleness re-evaluation on read so the web server never needs direct DB filesystem access if separated later.
- **HTTP Hardening & Concurrency Protection**:
  - Allows `GET`/`HEAD` only (`405` + `Allow: GET, HEAD`), strict route allowlist (`404`/`400` on private routes, traversal, null bytes, backslashes, forbidden query params), CSP/security headers, 5s in-memory cache, per-IP sliding-window rate limiter (`429` + `Retry-After`), bounded concurrency semaphore, and socket timeouts.
- **Standalone Lifecycle Scripts (`tools/public_ctl.py`, `START_PUBLIC_DASHBOARD.bat`, `STOP_PUBLIC_DASHBOARD.bat`, `STATUS_PUBLIC_DASHBOARD.bat`, `PUBLIC_DASHBOARD_CONFIG.example.json`)**:
  - Disabled by default; refuses wildcard binds, port `8765`, and non-loopback campus binds without explicit `allow_campus_bind=true` AND `campus_network_approved=true`; detects DHCP drift; never modifies firewall; never spawns collector.
- **Documentation & Automated Tests**:
  - Added `docs/STUDENT_GUIDE_ZH.md`, `docs/ADMIN_DEPLOYMENT_GUIDE_ZH.md`, `docs/PUBLIC_DATA_FIELDS.md`, updated `README.md`, `README_ZH.md`, `docs/ARCHITECTURE.md`, `SECURITY.md`.
  - Added `tests/test_public_dashboard.py` (9 test suites; total suite now **`32/32`** passing).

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
