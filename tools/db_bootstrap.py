#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Safe Schema v5 Database Initializer, Inspector, Backup & Local Write Auth Manager.

Guarantees:
- Supports arbitrary 1..N devices, 1..100 sockets/device, arbitrary areas/groups.
- Never overwrites an existing database.
- Automatically creates & independently verifies a WAL-safe backup before any upgrade.
- Supports both `front_view_right_to_left` (verified default) and `front_view_left_to_right`.
- Manages explicit local opt-in `private/prod_write_auth.json` without editing Python source.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent

GENERIC_V5_DDL = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS schema_migrations (
  version    INTEGER PRIMARY KEY,
  applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS campuses (
  campus_id TEXT PRIMARY KEY,
  name      TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS stations (
  station_id       TEXT PRIMARY KEY,
  campus_id        TEXT NOT NULL REFERENCES campuses(campus_id),
  name             TEXT NOT NULL,
  location_note    TEXT,
  layout_confirmed INTEGER NOT NULL DEFAULT 0,
  building         TEXT,
  notes            TEXT
);
CREATE TABLE IF NOT EXISTS areas (
  area_id   TEXT PRIMARY KEY,
  campus_id TEXT NOT NULL REFERENCES campuses(campus_id),
  name      TEXT NOT NULL,
  building  TEXT
);
CREATE TABLE IF NOT EXISTS shelters (
  shelter_id     TEXT PRIMARY KEY,
  area_id        TEXT REFERENCES areas(area_id),
  name           TEXT NOT NULL,
  description    TEXT,
  mapping_status TEXT NOT NULL DEFAULT 'CONFIGURED'
);
CREATE TABLE IF NOT EXISTS spatial_groups (
  group_id                  TEXT PRIMARY KEY,
  area_id                   TEXT NOT NULL REFERENCES areas(area_id),
  group_label               TEXT NOT NULL,
  brand                     TEXT,
  ordered_device_ids_json   TEXT NOT NULL,
  ordered_device_names_json TEXT NOT NULL,
  intra_group_direction     TEXT NOT NULL
                            CHECK (intra_group_direction IN ('front_view_right_to_left','front_view_left_to_right','UNSPECIFIED_DO_NOT_INFER')),
  left_to_right_order_json  TEXT,
  right_to_left_order_json  TEXT,
  shelter_id_binding        TEXT NOT NULL DEFAULT 'PENDING_FIELD_CHECK',
  notes                     TEXT
);
CREATE TABLE IF NOT EXISTS deprecated_device_codes (
  error_code          TEXT PRIMARY KEY,
  device_id           TEXT NOT NULL,
  device_name         TEXT NOT NULL,
  replacement_qr_code TEXT NOT NULL,
  status              TEXT NOT NULL
                      CHECK (status IN ('DEPRECATED_HISTORICAL_ERROR','SUPERSEDED_USER_TYPO')),
  reason              TEXT NOT NULL,
  source              TEXT NOT NULL,
  recorded_at         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS v5_migration_log (
  run_id                      TEXT PRIMARY KEY,
  migration_version           INTEGER NOT NULL,
  applied_at                  TEXT NOT NULL,
  status                      TEXT NOT NULL
                              CHECK (status IN ('APPLIED','ROLLED_BACK','FAILED')),
  source_registry_version     TEXT,
  pre_migration_backup_path   TEXT,
  pre_migration_db_sha256     TEXT,
  pre_migration_snapshot_json TEXT NOT NULL,
  notes                       TEXT
);
CREATE TABLE IF NOT EXISTS controllers (
  controller_id             TEXT PRIMARY KEY,
  station_id                TEXT NOT NULL REFERENCES stations(station_id),
  area_id                   TEXT REFERENCES areas(area_id),
  brand                     TEXT NOT NULL,
  model                     TEXT,
  port_count                INTEGER NOT NULL DEFAULT 10 CHECK (port_count > 0),
  physical_note             TEXT,
  duplicate_group           TEXT,
  confirm_status            TEXT NOT NULL DEFAULT 'confirmed'
                            CHECK (confirm_status IN ('confirmed','duplicate_suspect','unverified')),
  created_at                TEXT NOT NULL,
  device_id                 TEXT,
  device_name               TEXT,
  community                 TEXT,
  manufacturer              TEXT,
  building                  TEXT,
  platform                  TEXT,
  legacy_controller_id      TEXT,
  qr_internal_id            TEXT,
  qr_code_resolution_status TEXT,
  spatial_group_id          TEXT,
  intra_group_order         INTEGER,
  intra_group_direction     TEXT,
  physical_order_from_right INTEGER,
  physical_order_from_left  INTEGER,
  physical_direction        TEXT,
  runtime_status            TEXT NOT NULL DEFAULT 'PENDING_COLLECTION',
  status_updated_at         TEXT,
  status_source             TEXT,
  data_confidence           TEXT,
  is_stale                  INTEGER NOT NULL DEFAULT 1,
  is_newly_added_v5         INTEGER NOT NULL DEFAULT 0,
  has_historical_snapshot   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS device_identifiers (
  identifier_id      TEXT PRIMARY KEY,
  controller_id      TEXT NOT NULL REFERENCES controllers(controller_id),
  platform           TEXT NOT NULL,
  device_code        TEXT NOT NULL CHECK (length(device_code) >= 8),
  code_source        TEXT NOT NULL CHECK (code_source IN ('qr_photo','mini_program','operator')),
  verified           INTEGER NOT NULL DEFAULT 0,
  mixed_code_warning INTEGER NOT NULL DEFAULT 0,
  created_at         TEXT NOT NULL,
  UNIQUE (platform, device_code)
);
CREATE TABLE IF NOT EXISTS ports (
  controller_id             TEXT NOT NULL REFERENCES controllers(controller_id),
  port_no                   INTEGER NOT NULL CHECK (port_no BETWEEN 1 AND 100),
  panel_position            TEXT,
  direction_confirmed       INTEGER NOT NULL DEFAULT 0,
  socket_id                 TEXT,
  device_id                 TEXT,
  physical_direction        TEXT,
  physical_order_from_right INTEGER,
  physical_order_from_left  INTEGER,
  current_status            TEXT NOT NULL DEFAULT 'PENDING_COLLECTION',
  status_updated_at         TEXT,
  status_source             TEXT,
  data_confidence           TEXT,
  is_stale                  INTEGER NOT NULL DEFAULT 1,
  is_newly_added_v5         INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (controller_id, port_no)
);
CREATE TABLE IF NOT EXISTS snapshots (
  snapshot_id         TEXT PRIMARY KEY,
  controller_id       TEXT NOT NULL REFERENCES controllers(controller_id),
  source_type         TEXT NOT NULL
                      CHECK (source_type IN ('demo','screenshot','photo_inferred','manual','realtime','uia')),
  fetch_status        TEXT NOT NULL DEFAULT 'SUCCESS'
                      CHECK (fetch_status IN ('SUCCESS','NETWORK_ERROR','TIMEOUT','AUTH_REQUIRED','RATE_LIMITED','PARSE_ERROR')),
  captured_at         TEXT NOT NULL,
  imported_at         TEXT NOT NULL,
  expires_at          TEXT,
  stale               INTEGER NOT NULL DEFAULT 0,
  last_success_at     TEXT,
  device_online       INTEGER,
  error               TEXT,
  operator_name       TEXT,
  notes               TEXT,
  dedup_key           TEXT NOT NULL UNIQUE,
  canonical_device_id TEXT,
  is_historical       INTEGER NOT NULL DEFAULT 0,
  data_confidence     TEXT,
  freshness_status    TEXT NOT NULL DEFAULT 'CROSS_CLIENT_OPERATIONAL_LIVE',
  source_updated_at   TEXT
);
CREATE TABLE IF NOT EXISTS port_status_history (
  id                  INTEGER PRIMARY KEY AUTOINCREMENT,
  snapshot_id         TEXT NOT NULL REFERENCES snapshots(snapshot_id),
  controller_id       TEXT NOT NULL,
  port_no             INTEGER NOT NULL,
  status              TEXT NOT NULL
                      CHECK (status IN ('FREE','CHARGING','FLOAT','FAULT','OFFLINE','UNKNOWN')),
  canonical_device_id TEXT,
  socket_id           TEXT,
  is_historical       INTEGER NOT NULL DEFAULT 0,
  UNIQUE (snapshot_id, controller_id, port_no)
);
CREATE TABLE IF NOT EXISTS charging_sessions (
  session_id           TEXT PRIMARY KEY,
  controller_id        TEXT NOT NULL REFERENCES controllers(controller_id),
  port_no              INTEGER NOT NULL,
  start_interval_start TEXT,
  start_interval_end   TEXT,
  end_interval_start   TEXT,
  end_interval_end     TEXT,
  start_known          INTEGER NOT NULL DEFAULT 0,
  end_known            INTEGER NOT NULL DEFAULT 0,
  end_reason           TEXT,
  source               TEXT NOT NULL,
  confidence           TEXT NOT NULL DEFAULT 'low' CHECK (confidence IN ('high','medium','low')),
  created_at           TEXT NOT NULL,
  canonical_device_id  TEXT,
  socket_id            TEXT,
  UNIQUE (controller_id, port_no, start_interval_start, start_interval_end)
);
CREATE TABLE IF NOT EXISTS poll_logs (
  poll_id             INTEGER PRIMARY KEY AUTOINCREMENT,
  controller_id       TEXT NOT NULL REFERENCES controllers(controller_id),
  requested_at        TEXT NOT NULL,
  fetch_status        TEXT NOT NULL,
  error               TEXT,
  duration_ms         INTEGER,
  snapshot_id         TEXT REFERENCES snapshots(snapshot_id),
  canonical_device_id TEXT
);
CREATE TABLE IF NOT EXISTS device_flag_change_log (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id   TEXT NOT NULL,
  field_name  TEXT NOT NULL,
  old_value   TEXT,
  new_value   TEXT,
  reason      TEXT,
  changed_at  TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_controllers_device_id   ON controllers(device_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_controllers_device_name ON controllers(device_name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_di_device_code          ON device_identifiers(device_code);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ports_socket_id         ON ports(socket_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ports_device_port       ON ports(device_id, port_no);
CREATE INDEX        IF NOT EXISTS idx_controllers_group       ON controllers(spatial_group_id, intra_group_order);
CREATE INDEX        IF NOT EXISTS idx_psh_socket_id           ON port_status_history(socket_id);
CREATE INDEX        IF NOT EXISTS idx_snapshots_canonical_dev ON snapshots(canonical_device_id, captured_at);

CREATE TRIGGER IF NOT EXISTS trg_di_reject_deprecated_insert
BEFORE INSERT ON device_identifiers
WHEN EXISTS (SELECT 1 FROM deprecated_device_codes WHERE error_code = NEW.device_code)
BEGIN
  SELECT RAISE(ABORT, 'REJECTED_DEPRECATED_OR_SUPERSEDED_QR_CODE');
END;

CREATE TRIGGER IF NOT EXISTS trg_di_reject_deprecated_update
BEFORE UPDATE OF device_code ON device_identifiers
WHEN EXISTS (SELECT 1 FROM deprecated_device_codes WHERE error_code = NEW.device_code)
BEGIN
  SELECT RAISE(ABORT, 'REJECTED_DEPRECATED_OR_SUPERSEDED_QR_CODE');
END;

CREATE TRIGGER IF NOT EXISTS trg_ports_validate_direction_insert
BEFORE INSERT ON ports
WHEN NEW.physical_direction IS NOT NULL AND NEW.physical_direction NOT IN ('front_view_right_to_left','front_view_left_to_right')
BEGIN
  SELECT RAISE(ABORT, 'INVALID_SOCKET_PHYSICAL_DIRECTION');
END;

CREATE TRIGGER IF NOT EXISTS trg_ports_validate_direction_update
BEFORE UPDATE OF physical_direction ON ports
WHEN NEW.physical_direction IS NOT NULL AND NEW.physical_direction NOT IN ('front_view_right_to_left','front_view_left_to_right')
BEGIN
  SELECT RAISE(ABORT, 'INVALID_SOCKET_PHYSICAL_DIRECTION');
END;

CREATE TRIGGER IF NOT EXISTS trg_ports_no_cross_device_reassign
BEFORE UPDATE OF controller_id, device_id, socket_id ON ports
WHEN (OLD.controller_id != NEW.controller_id)
  OR (OLD.device_id IS NOT NULL AND NEW.device_id IS NOT OLD.device_id)
  OR (OLD.socket_id IS NOT NULL AND NEW.socket_id IS NOT OLD.socket_id)
BEGIN
  SELECT RAISE(ABORT, 'SOCKET_CROSS_DEVICE_REASSIGN_FORBIDDEN');
END;

CREATE VIEW IF NOT EXISTS v_device_identity_v5 AS
SELECT
  c.device_id, c.controller_id, c.legacy_controller_id, c.device_name,
  c.community, c.brand, c.manufacturer, c.model, c.port_count,
  di.device_code AS qr_code, di.verified AS qr_verified, di.mixed_code_warning,
  c.confirm_status, c.duplicate_group, c.building, c.station_id,
  s.name AS station_name, c.area_id, a.name AS area_name,
  c.spatial_group_id, sg.group_label, c.intra_group_order,
  c.intra_group_direction, c.physical_order_from_left,
  c.physical_order_from_right, c.physical_direction,
  c.runtime_status, c.status_updated_at, c.status_source,
  c.data_confidence, c.is_stale, c.is_newly_added_v5, c.has_historical_snapshot
FROM controllers c
LEFT JOIN device_identifiers di ON di.controller_id = c.controller_id
LEFT JOIN stations s ON s.station_id = c.station_id
LEFT JOIN areas a ON a.area_id = c.area_id
LEFT JOIN spatial_groups sg ON sg.group_id = c.spatial_group_id;

CREATE VIEW IF NOT EXISTS v_socket_identity_v5 AS
SELECT
  p.socket_id, p.device_id, p.controller_id, c.device_name,
  di.device_code AS qr_code, p.port_no AS socket_number,
  p.physical_direction, p.physical_order_from_right, p.physical_order_from_left,
  p.direction_confirmed, p.panel_position, c.building, a.name AS area_name,
  c.area_id, c.spatial_group_id, c.brand, c.model, c.manufacturer,
  p.current_status, p.status_updated_at, p.status_source,
  p.data_confidence, p.is_stale, p.is_newly_added_v5
FROM ports p
JOIN controllers c ON c.controller_id = p.controller_id
LEFT JOIN device_identifiers di ON di.controller_id = c.controller_id
LEFT JOIN areas a ON a.area_id = c.area_id;
"""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def inspect_database(db_path: Path) -> Dict[str, Any]:
    if not db_path.is_file():
        return {"exists": False, "path": str(db_path)}
    uri = "file:" + quote(db_path.resolve().as_posix(), safe="/:") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    try:
        ic = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
        fk = len(conn.execute("PRAGMA foreign_key_check").fetchall())
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        sv = 0
        if "schema_migrations" in tables:
            sv = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]
        ctrls = conn.execute("SELECT COUNT(*) FROM controllers").fetchone()[0] if "controllers" in tables else 0
        ports = conn.execute("SELECT COUNT(*) FROM ports").fetchone()[0] if "ports" in tables else 0
        snaps = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] if "snapshots" in tables else 0
        return {
            "exists": True,
            "path": str(db_path),
            "size_bytes": db_path.stat().st_size,
            "sha256": _sha256_file(db_path),
            "schema_version": sv,
            "integrity_check": ic,
            "foreign_key_issues": fk,
            "controllers": ctrls,
            "ports": ports,
            "snapshots": snaps,
            "healthy": (ic == ["ok"] and fk == 0 and sv >= 5),
        }
    except sqlite3.Error as exc:
        return {"exists": True, "path": str(db_path), "healthy": False, "error": str(exc)}
    finally:
        conn.close()


def backup_database_verified(db_path: Path, backup_dir: Path, label: str = "wizard") -> Dict[str, Any]:
    """WAL-safe online backup + independent temp restore verification."""
    if not db_path.is_file():
        raise FileNotFoundError(str(db_path))
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%SZ")
    bak_path = backup_dir / f"{db_path.stem}.{label}_{ts}_{uuid.uuid4().hex[:6]}.bak"

    src = sqlite3.connect("file:" + quote(db_path.resolve().as_posix(), safe="/:") + "?mode=ro", uri=True, timeout=15.0)
    dst = sqlite3.connect(str(bak_path), timeout=15.0)
    try:
        src.backup(dst, pages=0)
    finally:
        dst.close()
        src.close()

    tmp_dir = Path(tempfile.mkdtemp(prefix="ecnu_bak_chk_"))
    try:
        restored = tmp_dir / "restored.db"
        shutil.copy2(bak_path, restored)
        info = inspect_database(restored)
        if info.get("integrity_check") != ["ok"] or info.get("foreign_key_issues") != 0:
            bak_path.unlink(missing_ok=True)
            raise RuntimeError(f"Backup verification failed: {info}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    meta = {
        "ok": True,
        "backup_file": str(bak_path),
        "backup_sha256": _sha256_file(bak_path),
        "size_bytes": bak_path.stat().st_size,
        "independent_restore_verified": True,
    }
    Path(str(bak_path) + ".manifest.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def initialize_database_from_registry(
    master_json: Path,
    db_path: Path,
    *,
    campus_id: str = "my_campus",
    campus_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a brand-new Schema v5 SQLite database from a user registry JSON.

    STRICTLY refuses to overwrite any existing file.
    """
    if db_path.exists():
        raise FileExistsError(f"REFUSED_OVERWRITE_EXISTING_DB: {db_path} already exists.")
    if not master_json.is_file():
        raise FileNotFoundError(f"Registry file missing: {master_json}")

    master = json.loads(master_json.read_text(encoding="utf-8"))
    devices = master.get("devices") or []
    if not devices:
        raise ValueError("Cannot initialize DB with 0 devices.")
    groups = master.get("spatial_groups") or []
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    c_name = campus_name or master.get("campus_name") or "我的校区"

    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = db_path.with_name(f".{db_path.name}.init.{uuid.uuid4().hex[:8]}")
    conn = sqlite3.connect(str(tmp_db))
    try:
        conn.executescript(GENERIC_V5_DDL)
        conn.execute("PRAGMA foreign_keys = ON")
        for v in (2, 3, 4, 5):
            conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)", (v, ts))
        conn.execute("INSERT INTO campuses(campus_id, name) VALUES (?, ?)", (campus_id, c_name))

        seen_areas: set[str] = set()
        for d in devices:
            aid = d["area_id"]
            if aid not in seen_areas:
                seen_areas.add(aid)
                conn.execute("INSERT INTO areas(area_id, campus_id, name, building) VALUES (?,?,?,?)", (aid, campus_id, d["area_name"], d["area_name"]))
                conn.execute(
                    "INSERT INTO stations(station_id, campus_id, name, location_note, layout_confirmed, building) VALUES (?,?,?,?,?,?)",
                    (f"st_{aid}", campus_id, d["area_name"], "user_configured", 1, d["area_name"]),
                )

        for g in groups:
            gdir = g.get("intra_group_direction") or "UNSPECIFIED_DO_NOT_INFER"
            if gdir not in ("front_view_right_to_left", "front_view_left_to_right", "UNSPECIFIED_DO_NOT_INFER"):
                gdir = "UNSPECIFIED_DO_NOT_INFER"
            conn.execute(
                "INSERT INTO spatial_groups(group_id, area_id, group_label, brand, ordered_device_ids_json, "
                "ordered_device_names_json, intra_group_direction, left_to_right_order_json, right_to_left_order_json, notes) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    g["group_id"], g["area_id"], g["group_label"], g.get("brand"),
                    json.dumps(g["ordered_device_ids"]), json.dumps(g["ordered_device_names"], ensure_ascii=False),
                    gdir,
                    json.dumps(g["ordered_device_names"], ensure_ascii=False) if gdir != "UNSPECIFIED_DO_NOT_INFER" else None,
                    json.dumps(list(reversed(g["ordered_device_names"])), ensure_ascii=False) if gdir != "UNSPECIFIED_DO_NOT_INFER" else None,
                    "initialized_by_setup_wizard",
                ),
            )

        for idx, d in enumerate(devices, 1):
            did = d["device_id"]
            cid = d.get("legacy_controller_id") or did
            aid = d["area_id"]
            pc = int(d["port_count"])
            pdir = d.get("physical_direction") or "front_view_right_to_left"
            conn.execute(
                "INSERT INTO controllers(controller_id, station_id, area_id, brand, model, port_count, confirm_status, created_at, "
                "device_id, device_name, community, manufacturer, building, platform, legacy_controller_id, qr_code_resolution_status, "
                "spatial_group_id, intra_group_order, intra_group_direction, physical_order_from_right, physical_order_from_left, "
                "physical_direction, runtime_status, status_updated_at, status_source, data_confidence, is_stale, is_newly_added_v5, has_historical_snapshot) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cid, f"st_{aid}", aid, d["brand"], d.get("model") or "", pc, "confirmed", ts,
                    did, d["device_name"], c_name, d.get("manufacturer") or d["brand"], d["area_name"], "user_configured",
                    cid, "USER_VERIFIED", d["spatial_group_id"], d.get("intra_group_order") or idx,
                    d.get("intra_group_direction") or "UNSPECIFIED_DO_NOT_INFER",
                    d.get("physical_order_from_right"), d.get("physical_order_from_left"), pdir,
                    "PENDING_COLLECTION", None, "setup_wizard", "low", 1, 1, 0,
                ),
            )
            conn.execute(
                "INSERT INTO device_identifiers(identifier_id, controller_id, platform, device_code, code_source, verified, mixed_code_warning, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (f"uid-{idx:03d}", cid, "user_configured", d["qr_code"], "operator", 1, 0, ts),
            )
            for pno in range(1, pc + 1):
                pos_r, pos_l = (pno, pc - pno + 1) if pdir == "front_view_right_to_left" else (pc - pno + 1, pno)
                conn.execute(
                    "INSERT INTO ports(controller_id, port_no, panel_position, direction_confirmed, socket_id, device_id, "
                    "physical_direction, physical_order_from_right, physical_order_from_left, current_status, status_updated_at, "
                    "status_source, data_confidence, is_stale, is_newly_added_v5) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        cid, pno, f"slot-{pno:02d}", 1 if pdir == "front_view_right_to_left" else 0,
                        f"{did}-S{pno:02d}", did, pdir, pos_r, pos_l,
                        "PENDING_COLLECTION", None, "setup_wizard", "low", 1, 1,
                    ),
                )

        conn.execute(
            "INSERT INTO v5_migration_log(run_id, migration_version, applied_at, status, source_registry_version, pre_migration_snapshot_json, notes) "
            "VALUES (?,?,?,?,?,?,?)",
            (f"init-{uuid.uuid4().hex[:8]}", 5, ts, "APPLIED", master.get("schema_version") or "1.2", "{}", "Fresh Schema v5 DB created by Setup Wizard"),
        )
        conn.commit()
    except Exception:
        conn.close()
        tmp_db.unlink(missing_ok=True)
        raise
    else:
        conn.close()

    os.replace(tmp_db, db_path)
    info = inspect_database(db_path)
    if not info.get("healthy"):
        raise RuntimeError(f"Initialized DB failed integrity check: {info}")
    return {"ok": True, "created": True, **info}


def safe_upgrade_check_and_backup(db_path: Path, backup_dir: Path) -> Dict[str, Any]:
    """Inspect existing DB; always take verified WAL-safe backup before returning upgrade plan."""
    info = inspect_database(db_path)
    if not info.get("exists"):
        return {"ok": False, "reason": "db_not_found"}
    bak = backup_database_verified(db_path, backup_dir, label="pre_upgrade")
    if info.get("schema_version", 0) >= 5:
        return {"ok": True, "action": "already_v5_no_ddl_needed", "db": info, "backup": bak}
    return {
        "ok": True,
        "action": "upgrade_required_use_migrations_v5",
        "db": info,
        "backup": bak,
        "note": "已自动完成备份并验证可恢复；旧版数据库请使用 migrations/v5/migrate_v5.py 在确认后原子迁移，绝不自动覆盖。",
    }


def write_local_prod_write_auth(
    db_path: Path,
    *,
    root: Path = ROOT,
    user_confirmed: bool = False,
) -> Path:
    """Write explicit local-only opt-in authorization file for real collection."""
    if not user_confirmed:
        raise PermissionError("必须由用户显式勾选确认本地授权后，才能启用真实监测写入。")
    if not db_path.is_file():
        raise FileNotFoundError(str(db_path))
    low_name = db_path.name.lower()
    if low_name == "mock_history.db" or low_name.startswith("demo"):
        raise PermissionError(f"REFUSED_WRITE_AUTH_ON_NON_PROD_DB: 不允许对演示/只读历史库启用生产写入授权 ({db_path.name})。")
    auth_path = root / "private" / "prod_write_auth.json"
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "authorized": True,
        "user_confirmed_local_only": True,
        "authorized_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "db_path": str(db_path.resolve()),
        "db_sha256_at_auth": _sha256_file(db_path),
        "privacy_notice": "LOCAL ONLY — gitignored; NEVER commit or upload.",
    }
    tmp = auth_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, auth_path)
    return auth_path
