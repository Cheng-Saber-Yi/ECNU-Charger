# ECNU-Charger

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

An **independent, read-only** campus EV charger occupancy monitoring system featuring a Schema v5 SQLite data model, a responsive desktop/mobile dashboard, HTTPS + salted `scrypt` authentication for optional remote viewing, and a zero-dependency **Demo Mode**.

> **Disclaimer**: `ECNU-Charger` is an independent personal project and is **NOT** affiliated with, endorsed by, or an official product of East China Normal University (ECNU) or any charging-pile vendor. It performs **read-only status observation only** (no charging start/stop, no socket selection, no amount selection, and no payment control).

## Four Usage Modes at a Glance

| Mode | Who it's for | Real QR Codes / WeChat Needed? | Network | Entry Script |
|---|---|---|---|---|
| **1. Demo Mode** | Anyone evaluating the UI/API | **No** (100% fictional data) | Localhost only (`127.0.0.1`) | `START_DEMO.bat` |
| **2. Local Live Mode** | Users monitoring authorized piles on their own Windows PC | Yes (user-owned `data/registry/` + WeChat mini-program) | Localhost only (`127.0.0.1`) | `START_LOCAL_MONITOR.bat` |
| **3. Campus LAN HTTPS** | Checking status from phone/iPad on campus Wi-Fi | Yes (same workstation collector) | Campus Wi-Fi + single-IP allowlist + TLS + passcode | `START_MONITOR.bat` |
| **4. Off-Campus aTrust HTTPS** | Checking status off campus via official school VPN | Yes (workstation keeps aTrust **OFF**, phone turns aTrust **ON**) | Official aTrust + single-IP allowlist + TLS + passcode | `START_MONITOR.bat` |

## Quick Start (Demo Mode — Recommended First Step)

Works on Windows / macOS / Linux with Python 3.11+ and **zero real QR codes, zero WeChat, and zero campus network**:

```bash
git clone https://github.com/Cheng-Saber-Yi/ECNU-Charger.git
cd ECNU-Charger
pip install -r requirements.txt
python tools/init_demo_db.py
```

- **Windows**: Double-click **`START_DEMO.bat`**.
- **macOS / Linux / PowerShell**:
  ```bash
  ECNU_DB=./data/demo_ecnu_charger.db python -u tools/server.py
  ```
Open `http://127.0.0.1:8765/dashboard`. A blue **`DEMO_SIMULATION`** banner indicates that all 13 devices and 130 sockets are fictional placeholders (`9999...`). Press `Ctrl+C` to stop.

## Note for ECNU Students & Other Deployers
- Real device QR codes/numbers are **NOT** shipped in this repository. To monitor real chargers, create your own gitignored `data/registry/device_identity_master.json` and `socket_identity_master.json` following `data_demo_template/`.
- You do **NOT** have to configure all 13 devices — any subset (`1..N`) of chargers you are authorized to access and verify on site works.
- See [docs/INSTALL_AND_CONFIG_ZH.md](docs/INSTALL_AND_CONFIG_ZH.md) and [docs/USER_GUIDE_ZH.md](docs/USER_GUIDE_ZH.md) for step-by-step setup, password rotation (`python tools/auth_tls_setup.py change-password`), TLS renewal, and minimal firewall rules.

## Key Features
- **Schema v5 Data Model**: Separates physical devices (`device_id`), sockets (`socket_id`, `front_view_right_to_left`), spatial groups, and banned historical codes (SQLite triggers).
- **Honest Operational Semantics (`CROSS_CLIENT_OPERATIONAL_LIVE`)**: Distinguishes HTTP dashboard availability from live collector heartbeat (`MONITORING` / `STOPPED` / `PAUSED` / `ERROR`).
- **Hardened Read-Only Web Server**: Default `127.0.0.1:8765` bind; refuses `0.0.0.0`/`::` and missing DBs; remote mode enforces exact IPv4 allowlist + `scrypt` login + `TLS 1.2+` + `HttpOnly; SameSite=Strict; Secure` cookie + `429` lockout + CSRF Origin check; live passcode rotation via `change-password` immediately invalidates old sessions.
- **Bounded-Timeout UIA Collector & Startup Guards (Windows)**: Hard IPC timeouts (`15s`/`2s`), dual stdout/stderr readers, bounded `hit_other_window` retry, global environment short-circuiting, rotating masked logs, and WAL-safe backups.

## Automated Tests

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
- Verified with standalone Windows operation (no IDE, no desktop VPN; 6 consecutive `13/13` cycles, 30+ minutes; transient first-cycle UI timing glitches fail closed with zero bad writes and auto-recover).
- Known non-blocking notes: iPad landscape layout of the refreshed UI and off-campus iPad + aTrust access remain `NOT_TESTED`.
