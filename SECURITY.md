# Security Policy / 安全策略

> **Disclaimer / 免责声明**：`ECNU-Charger` is an **independent, read-only monitoring tool** developed for personal convenience. It is **NOT** an official product of East China Normal University (ECNU) or any charging-pile vendor.

## Non-Negotiable Safety Invariants
1. **Strictly read-only**: Zero endpoints, UI controls, or automation actions exist for starting/stopping charging, selecting sockets, choosing amounts, or making payments.
2. **Default loopback binding**: `tools/server.py` defaults strictly to `127.0.0.1:8765`. Wildcard binds (`0.0.0.0`, `::`, `*`) are hard-rejected.
3. **Fail-closed remote access**: Enabling `ECNU_REMOTE_MODE=1` refuses to start unless **all** of the following are configured: exact campus interface IPv4, explicit client IP allowlist (`ECNU_ALLOW_IPS`), salted `scrypt` authentication (`ECNU_AUTH_ENABLED=1`), and `TLS 1.2+` (`ECNU_TLS_CERT` / `ECNU_TLS_KEY`).
4. **No secret leakage**: Plaintext passwords, private keys, real QR device codes, session cookies, and URL query tokens (`?token=...`) are never committed or logged; API responses mask device codes.
5. **Production DB double-gate & explicit local opt-in (`v1.2.0`)**: In this public release, `PRODUCTION_WRITE_ENABLED` in `tools/round46_prod_writer.py` defaults to `False`. Users enabling live local monitoring must explicitly opt in via the Setup Wizard, writing gitignored `private/prod_write_auth.json` bound to an exact DB path (`mock_history.db` and `demo*` DBs are hard-rejected). `init_demo_db.py` refuses production/historical database filenames (`ecnu_charger.db`, `mock_history.db`). `db_bootstrap.py` strictly refuses to overwrite any existing DB and takes a verified WAL-safe backup before upgrade checks.
   - `SETUP.bat` never silently downloads unverified binaries and clears inherited `ECNU_*` env vars.
6. **Banned-code protection**: Schema v5 SQLite triggers (`trg_di_reject_deprecated_insert/update`) and Python guards block deprecated/superseded device codes from matching active devices.
7. **Minimal Windows Firewall**: Never disable Windows Firewall and never allow entire campus subnets. Allow only exact single client IPv4 addresses on exact local interface IPv4 / TCP port.
8. **Campus Shared View Isolation (`v1.1.0`)**:
   - The optional student-facing shared service (`tools/public_server.py`, port `8766`) runs as a separate process, is **disabled by default**, and binds strictly to `127.0.0.1` unless BOTH `allow_campus_bind=true` and `campus_network_approved=true` are explicitly configured after campus network approval.
   - Serves `GET`/`HEAD` only (`405` on all other methods), enforces strict route allowlisting, per-IP rate limiting, bounded concurrency, and recursive egress leak sanitization (zero device codes, masked codes, internal IDs, credentials, paths, IPv4s, PIDs, logs, or history endpoints).
   - Never weakens or alters `tools/server.py` (port `8765`) authentication, TLS, CSRF, or session invalidation.

## Local Private Root CA Handling
- Never share `private/tls/ecnu_local_ca.key` or `private/tls/server.key`.
- Only transfer the public `ecnu_local_ca.crt` to your personal device.
- Archive the Root CA private key offline if you stop issuing leaf certificates, and delete the profile/trust entry on iOS/macOS when no longer needed.

## Reporting Security Issues
Please do not open public issues containing real device codes, IPs, credentials, or certificates. Remove all sensitive details before sharing a minimal reproduction.
