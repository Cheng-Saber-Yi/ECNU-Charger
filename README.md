# ECNU-Charger

An **independent, read-only** campus EV charger occupancy monitoring system featuring a Schema v5 SQLite data model, a responsive desktop/mobile dashboard, HTTPS + `scrypt` authentication for optional remote viewing, and a zero-dependency **Demo Mode**.

> **Disclaimer**: `ECNU-Charger` is an independent personal project and is **NOT** affiliated with, endorsed by, or an official product of East China Normal University (ECNU) or any charging-pile vendor. It performs **read-only status observation only** (no charging start/stop, no socket selection, no amount selection, and no payment control).

## Quick Start (Demo Mode — No Real Devices Required)

Works out of the box on Windows / macOS / Linux with Python 3.11+ and **zero real QR codes, zero WeChat, and zero campus network**:

```bash
pip install -r requirements.txt
python tools/init_demo_db.py
```

On Windows, simply double-click **`START_DEMO.bat`**, or run manually:

```bash
# Linux / macOS
ECNU_DB=./data/demo_ecnu_charger.db python -u tools/server.py

# Windows PowerShell
$env:ECNU_DB = "$PWD\data\demo_ecnu_charger.db"
python -u tools/server.py
```

Open `http://127.0.0.1:8765/dashboard`. A blue **`DEMO_SIMULATION`** banner indicates that all 13 devices and 130 sockets are 100% fictional demo data (`9999...` placeholder codes). Press `Ctrl+C` to stop.

## Key Features
- **Schema v5 Model**: Separates physical devices (`device_id`), sockets (`socket_id`, `front_view_right_to_left`), spatial groups (preserving confirmed group order without inferring unspecified left/right layout), and banned historical device codes (SQLite triggers).
- **Honest Operational Semantics (`CROSS_CLIENT_OPERATIONAL_LIVE`)**: Clearly separates live HTTP server status from collector process heartbeat (`MONITORING` / `STOPPED` / `PAUSED` / `ERROR`) and marks stale data explicitly instead of posing as live.
- **Hardened Read-Only Web Server (`tools/server.py`)**: Default `127.0.0.1:8765` bind; refuses `0.0.0.0`/`::`; optional remote mode enforces exact IPv4 allowlist + salted `scrypt` login + `TLS 1.2+` + `HttpOnly; SameSite=Strict; Secure` cookies + `429` lockout + CSRF Origin check + masked device codes.
- **Bounded-Timeout UIA Collector & Scheduler (Windows)**: Unified code-entry read-only workflow with hard IPC timeouts, dual stdout/stderr reader threads, bounded `hit_other_window` retry, rotating masked logs, checkpoint resume, and WAL-safe backups.
- **Mobile-Responsive UI**: Desktop grid and `<=700px` card-stack tables with labeled iOS Safari date-time controls.

## Running Automated Tests

```bash
python -m unittest discover -s tests -v
```

## Documentation
- 中文说明：[README_ZH.md](README_ZH.md)
- 安装与配置指南：[docs/INSTALL_AND_CONFIG_ZH.md](docs/INSTALL_AND_CONFIG_ZH.md)
- 用户操作手册：[docs/USER_GUIDE_ZH.md](docs/USER_GUIDE_ZH.md)
- 架构说明：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- 安全策略：[SECURITY.md](SECURITY.md)
- 开源许可证：[MIT License](LICENSE)

## Release Status (`v1.0.0`)
- Licensed under the [MIT License](LICENSE).
- All sensitive deployment artifacts (real QR codes, `private/`, databases, TLS keys, IPs, screenshots, logs) are strictly excluded.
- Standalone Windows operation verified (6 consecutive `13/13` cycles, 30+ minutes unattended without IDE or desktop VPN; transient first-cycle UI focus/modal glitches fail closed with zero bad writes and auto-recovered on subsequent cycles).
- Known non-blocking note: iPad landscape layout of the refreshed UI and off-campus iPad + VPN access remain `NOT_TESTED`.
