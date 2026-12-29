# ECNU-Charger

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

An **independent, read-only** campus EV charger occupancy monitoring system featuring a Schema v5 SQLite data model, a private HTTPS + salted `scrypt` management dashboard (port `8765`), an **isolated zero-login campus student shared view** (port `8766`, disabled by default), and a zero-dependency **Demo Mode**.

> **Disclaimer**: `ECNU-Charger` is a **personal, unofficial campus convenience tool** and is **NOT** affiliated with, endorsed by, or an official product of East China Normal University (ECNU) or any charging-pile operator. Status data originates from the 麦希充 mini-program display for reference only; always verify on site. It performs **read-only status observation only** (zero charging start/stop, socket selection, amount selection, or payment control).

## Four Usage Modes at a Glance

| Mode | Audience | Login / Cert Required? | Network & Default | Entry Script |
|---|---|---|---|---|
| **1. Demo Mode** | Anyone evaluating UI/API (100% synthetic data) | **No** | `127.0.0.1:8765` (admin) / `127.0.0.1:8766` (student) | `START_DEMO.bat` / `START_PUBLIC_DASHBOARD.bat --demo` |
| **2. Private Real Monitoring** | Workstation owner monitoring authorized piles | Local loopback or remote HTTPS + `scrypt` login | `127.0.0.1:8765` (or single-IP LAN/aTrust HTTPS) | `START_LOCAL_MONITOR.bat` / `START_MONITOR.bat` |
| **3. Campus Wi-Fi Zero-Login Sharing** | Students on `ECNU-1X` (browser only, no Python/GitHub) | **No** (no personal Root CA needed) | Port `8766`, **disabled by default** (`127.0.0.1`); requires explicit authorization to bind campus IP | `START_PUBLIC_DASHBOARD.bat` |
| **4. Off-Campus Official aTrust Access** | Students off campus via official school `aTrust` | **No** on shared page (school `aTrust` auth handled by university) | Workstation keeps `aTrust` **OFF**; requires school network & resource authorization | `START_PUBLIC_DASHBOARD.bat` |

## Quick Start (`v1.2.0` Simplified 6-Step Flow)

For a fresh Windows 10/11 PC (zero dependency on Antigravity, AI APIs, developer accounts, or developer DBs):

1. Download **`ECNU-Charger-v1.2.0.zip`** from GitHub Releases and extract it (supports Chinese paths, spaces, and non-system drives).
2. Double-click **`SETUP.bat`** — detects Python `3.11+` (guides official install if absent; never silently downloads unverified binaries), creates an isolated `.venv`, installs dependencies, and opens the Tkinter Setup Wizard.
3. Configure **1..N user-owned devices** in the graphical wizard (CRUD or JSON/CSV import; no hardcoded 13-device assumption).
4. Automatically initialize a brand-new **Schema v5** SQLite DB (refuses overwrites, verifies WAL-safe backups, optional explicit local write opt-in `private/prod_write_auth.json`).
5. Double-click **`START_ECNU_CHARGER.bat`** to open the unified **Graphical Control Panel** (`tools/app_launcher_gui.py`).
6. Start independent monitoring (or try **Demo Mode** first without WeChat or real device codes).

### CLI Demo Quick Start (No Wizard)
```bash
git clone https://github.com/Cheng-Saber-Yi/ECNU-Charger.git
cd ECNU-Charger
pip install -r requirements.txt
python tools/init_demo_db.py
START_PUBLIC_DASHBOARD.bat --demo
```
Open `http://127.0.0.1:8766/public`. Check status with `STATUS_PUBLIC_DASHBOARD.bat` and stop independently with `STOP_PUBLIC_DASHBOARD.bat` (never touches private server `8765` or the collector).

## Architecture Highlights (`v1.2.0`)
- **One-Click Setup & Dynamic `1..N` Devices**: Eliminated hardcoded 13-device/130-socket/fixed-zone assumptions across `tools/round45_uia_pipeline.py`, `tools/public_status_schema.py`, `public_dashboard.html`, `tools/server.py`, and `realtime_dashboard.html`. **Live UIA auto-collection is currently verified ONLY for 14-digit codes on 10-port `麦希充` and `电精灵` (`front_view_right_to_left`).** Other device types, port counts, or directions remain **experimental** and are **hard-excluded from the real live collection queue**.
- **Ordered Control Panel Shutdown**: `tools/app_launcher_gui.py` tracks background refresh/diagnostic threads with a shutdown event (`_closing`) and `_safe_after` guards to prevent close-time UI race errors.
- **Strict Dual-Service Isolation**: `tools/public_server.py` (port `8766`) runs separately from unchanged private `tools/server.py` (port `8765`), serving **`GET` / `HEAD` only** (`405` on all other methods).
- **Zero Sensitive Data Exposure**: `tools/public_status_schema.py` opens SQLite strictly read-only (`?mode=ro` + `PRAGMA query_only=ON`), rebuilds JSON from an explicit allowlist, and blocks device codes (full or masked), QR codes, internal IDs, credentials, private keys, local paths, IPv4 addresses, PIDs, logs, and history endpoints. Optional air-gapped snapshot export is available via `tools/public_status_exporter.py`.
- **Responsive Mobile / iPad / Desktop UI**: Verified with zero horizontal scroll (`375px`, `390px`, `768px`, `1024px`, `1440px`), confirmed physical layout (`INFO-N 2→1→3`, 5 library groups without inferred L/R), front-view `10 → 01` socket order, quick "only free" filter + jump chips, inline SVG favicon, 30s UI refresh (300s collection), and mandatory non-official disclaimer.
- **Honest Stale & Partial-Failure Handling**: Stale (`>420s`), stopped, offline, failed, or low-confidence devices contribute **`0`** to `confirmed_free` and display hatched amber `过期` status. Built-in 5s TTL cache, per-IP rate limiting (`429`), and bounded concurrency semaphore.
- **Safe Public Defaults**: `PRODUCTION_WRITE_ENABLED = False`, public dashboard `enabled: false`, bind `127.0.0.1:8766`, wildcard binds refused, non-loopback binds refused without explicit `allow_campus_bind=true` AND `campus_network_approved=true`.

## Automated Tests

```bash
python -m unittest discover -s tests -v
```
`v1.2.0` passes **`49/49`** automated tests (**`32`** `v1.1.0` regressions + **`17`** setup wizard, DB bootstrap, validation, live-queue exclusion, and GUI clean-shutdown tests).

## Verification Scope & Honest Limitations (`v1.2.0`)
- **Independent Clean-Install Live Verification (Same PC, Cross-Drive Chinese+Space Path)**: **PASS** — 3 cycles × 300s on 2 verified real 10-port devices (`麦希充` + `电精灵`) achieved **`5/6` (`83.3%`)** (`50/60` sockets, `0` duplicates; Cycle 1 hit one transient `expected_modal_got_home` fail-closed cleanly, Cycles 2–3 both auto-recovered **`2/2`**, `0` mismatches between `8765` and `8766`).
- **Second Physical Windows PC**: **`NOT_TESTED`** (only verified inside an isolated cross-drive directory on the development PC).
- **Missing Python Environment**: **`SIMULATED_PASS`** (simulated via `cmd.exe` with `PATH=C:\Windows\System32`; not tested on a physically Python-free PC).
- **Clash Verge Turned Off Standalone Run**: **`NOT_TESTED`** (not disabled during automated acceptance to keep the session online; codebase has zero proxy/AI API dependencies).
- **Student Shared Dashboard**: **Disabled by default** (`127.0.0.1:8766`); long-term campus-wide sharing requires appropriate university network authorization.

## Verification Status vs. Long-Term Deployment
- **Completed (Controlled Real-Environment Verification)**:
  - Campus Wi-Fi (`ECNU-1X`) zero-login phone & iPad access (Safari + WeChat built-in browser).
  - Off-campus 4G/5G + official school `aTrust` zero-login phone access (private port `8765` unreachable).
  - 3-cycle × 300s live collector integration: **`38/39` device reads (`97.4%`)**, `380/390` sockets, `0` duplicates, `0` bad writes. Cycle 1 hit one transient `expected_modal_got_home` glitch safely blocked by the write gate (`PARTIAL_STALE`, `collector: ERROR`), and Cycles 2–3 auto-recovered to **`13/13` (`100%`)** (`LIVE`), with natural occupancy transitions `13 → 16 → 19` free and `0` mismatches between `8765` and `8766`.
- **Not Yet Implemented (Requires School Approval)**:
  - Campus-wide open deployment, static intranet domain/address, and trusted HTTPS (reverse proxy/PKI — never ask students to install a personal Root CA). Long-term campus sharing must comply with school network management and resource authorization policies.

## Documentation
- 中文说明：[README_ZH.md](README_ZH.md)
- 快速入门（v1.2.0）：[docs/QUICK_START_ZH.md](docs/QUICK_START_ZH.md)
- 完整安装与独立部署指南：[docs/SETUP_GUIDE_ZH.md](docs/SETUP_GUIDE_ZH.md)
- 常见故障排查：[docs/TROUBLESHOOTING_ZH.md](docs/TROUBLESHOOTING_ZH.md)
- 学生使用指南：[docs/STUDENT_GUIDE_ZH.md](docs/STUDENT_GUIDE_ZH.md)
- 管理员部署指南：[docs/ADMIN_DEPLOYMENT_GUIDE_ZH.md](docs/ADMIN_DEPLOYMENT_GUIDE_ZH.md)
- 公开数据字段说明：[docs/PUBLIC_DATA_FIELDS.md](docs/PUBLIC_DATA_FIELDS.md)
- 系统架构说明：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 安全策略：[SECURITY.md](SECURITY.md)
- 变更日志：[CHANGELOG.md](CHANGELOG.md)
- 开源许可证：[MIT License](LICENSE)
