#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Initialize a 100% synthetic Schema v5-compatible demo database for ECNU-Charger.

- Uses ONLY fictional devices (DEMO-A-1..3, DEMO-B-1..6, DEMO-B-M1..4) and fake 9999... codes.
- Zero real QR codes, zero WeChat, zero campus network required.
- Strictly refuses to write or overwrite data/ecnu_charger.db or data/mock_history.db.
- All generated snapshots carry source_type='demo', freshness_status='DEMO_SIMULATION',
  and operator_name='DEMO_SIMULATION'.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DEMO_DB = ROOT / "data" / "demo_ecnu_charger.db"
TEMPLATE_PATH = ROOT / "data_demo_template" / "device_identity_demo.example.json"
SCHEMA_V5_PATH = ROOT / "migrations" / "v5" / "schema_v5.sql"

FORBIDDEN_BASENAMES = frozenset({"ecnu_charger.db", "mock_history.db", "r45f_staging_v5.db"})

BASE_DDL = """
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
  mapping_status TEXT NOT NULL DEFAULT 'LEGACY_UNMAPPED'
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
  freshness_status    TEXT NOT NULL DEFAULT 'DEMO_SIMULATION',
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
"""


def _assert_safe_demo_path(db_path: Path) -> None:
    name = db_path.name.lower()
    if name in FORBIDDEN_BASENAMES:
        raise PermissionError(f"REFUSED_DEMO_INIT_ON_PROTECTED_DB: {db_path}")
    if not name.startswith("demo"):
        raise PermissionError(
            f"Demo database filename must start with 'demo' to avoid confusion with live DBs: {db_path.name}"
        )


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _synthetic_ports(dev_idx: int, round_idx: int) -> dict[int, str]:
    """Deterministic fictional occupancy pattern with natural transitions across 3 rounds."""
    ports: dict[int, str] = {}
    for pno in range(1, 11):
        val = (dev_idx * 3 + pno * 5 + round_idx * 2) % 10
        ports[pno] = "FREE" if val in (0, 1, 2) else "CHARGING"
    # Ensure at least one visible state change per selected devices between rounds
    if dev_idx in (0, 3, 7, 11) and round_idx == 1:
        ports[4] = "FREE"
    elif dev_idx in (0, 3, 7, 11) and round_idx == 2:
        ports[4] = "CHARGING"
    return ports


def init_demo_db(db_path: Path = DEFAULT_DEMO_DB, *, force: bool = False) -> dict:
    _assert_safe_demo_path(db_path)
    if db_path.exists():
        if not force:
            return {"created": False, "path": str(db_path), "reason": "already_exists"}
        db_path.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    tpl = json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))
    devices = tpl["devices"]
    dep_codes = tpl["deprecated_or_superseded_codes"]

    now = datetime.now(timezone.utc)
    t_rounds = [now - timedelta(minutes=11), now - timedelta(minutes=6), now - timedelta(minutes=1)]

    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(BASE_DDL)
        # Apply spatial_groups, deprecated_device_codes, v5_migration_log, triggers, views from schema_v5.sql
        if SCHEMA_V5_PATH.is_file():
            conn.executescript(SCHEMA_V5_PATH.read_text(encoding="utf-8"))
        conn.execute("PRAGMA foreign_keys = ON")

        ts0 = _iso_utc(t_rounds[0])
        for v in (2, 3, 4, 5):
            conn.execute("INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)", (v, ts0))

        conn.execute("INSERT INTO campuses(campus_id, name) VALUES (?, ?)", ("demo_campus", "示例校区（虚构演示数据）"))
        conn.execute(
            "INSERT INTO stations(station_id, campus_id, name, location_note, layout_confirmed, building) VALUES (?,?,?,?,?,?)",
            ("st_info_north", "demo_campus", "示例A区（虚构）", "DEMO_SIMULATION", 1, "演示楼A"),
        )
        conn.execute(
            "INSERT INTO stations(station_id, campus_id, name, location_note, layout_confirmed, building) VALUES (?,?,?,?,?,?)",
            ("st_lib_east", "demo_campus", "示例B区（虚构）", "DEMO_SIMULATION", 1, "演示楼B"),
        )
        conn.execute("INSERT INTO areas(area_id, campus_id, name, building) VALUES (?,?,?,?)", ("area_xinxilou", "demo_campus", "示例A区", "演示楼A"))
        conn.execute("INSERT INTO areas(area_id, campus_id, name, building) VALUES (?,?,?,?)", ("area_tushuguan", "demo_campus", "示例B区", "演示楼B"))

        # Insert spatial_groups preserving canonical ordering semantics with fictional labels
        groups_meta = [
            ("INFO-NORTH-ROW", "area_xinxilou", "示例A区北侧（演示排）", "BrandM", "front_view_right_to_left",
             ["DEMO-A-3", "DEMO-A-1", "DEMO-A-2"], ["示例A区3号", "示例A区1号", "示例A区2号"],
             ["DEMO-A-2", "DEMO-A-1", "DEMO-A-3"], ["DEMO-A-3", "DEMO-A-1", "DEMO-A-2"]),
            ("LIB-EAST-G1", "area_tushuguan", "示例第1组", "BrandD", "UNSPECIFIED_DO_NOT_INFER",
             ["DEMO-B-M3", "DEMO-B-M4"], ["示例B区3号机", "示例B区4号机"], None, None),
            ("LIB-EAST-G2", "area_tushuguan", "示例第2组", "BrandD", "UNSPECIFIED_DO_NOT_INFER",
             ["DEMO-B-M1", "DEMO-B-M2"], ["示例B区1号机", "示例B区2号机"], None, None),
            ("LIB-EAST-G3", "area_tushuguan", "示例第3组", "BrandM", "UNSPECIFIED_DO_NOT_INFER",
             ["DEMO-B-6", "DEMO-B-5"], ["示例B区6号", "示例B区5号"], None, None),
            ("LIB-EAST-G4", "area_tushuguan", "示例第4组", "BrandM", "UNSPECIFIED_DO_NOT_INFER",
             ["DEMO-B-4", "DEMO-B-3"], ["示例B区4号", "示例B区3号"], None, None),
            ("LIB-EAST-G5", "area_tushuguan", "示例第5组", "BrandM", "UNSPECIFIED_DO_NOT_INFER",
             ["DEMO-B-2", "DEMO-B-1"], ["示例B区2号", "示例B区1号"], None, None),
        ]
        for gid, aid, glbl, brand, gdir, id_ord, nm_ord, lr, rl in groups_meta:
            conn.execute(
                "INSERT INTO spatial_groups(group_id, area_id, group_label, brand, ordered_device_ids_json, "
                "ordered_device_names_json, intra_group_direction, left_to_right_order_json, right_to_left_order_json, notes) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (gid, aid, glbl, brand, json.dumps(id_ord), json.dumps(nm_ord, ensure_ascii=False),
                 gdir, json.dumps(lr) if lr else None, json.dumps(rl) if rl else None, "DEMO_SIMULATION"),
            )

        for dep in dep_codes:
            conn.execute(
                "INSERT INTO deprecated_device_codes(error_code, device_id, device_name, replacement_qr_code, status, reason, source, recorded_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (dep["error_code"], dep["device_id"], dep["device_id"], dep["replacement_qr_code"],
                 dep["status"], "Synthetic test entry for banned-code trigger verification", "demo_template", ts0),
            )

        for idx, d in enumerate(devices):
            cid = d["legacy_controller_id"]
            did = d["device_id"]
            st_id = "st_info_north" if d["area_id"] == "area_xinxilou" else "st_lib_east"
            conn.execute(
                "INSERT INTO controllers(controller_id, station_id, area_id, brand, model, port_count, confirm_status, created_at, "
                "device_id, device_name, community, manufacturer, building, platform, legacy_controller_id, qr_code_resolution_status, "
                "spatial_group_id, intra_group_order, intra_group_direction, physical_order_from_right, physical_order_from_left, "
                "physical_direction, runtime_status, status_updated_at, status_source, data_confidence, is_stale, is_newly_added_v5, has_historical_snapshot) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cid, st_id, d["area_id"], d["brand"], d["model"], 10, "confirmed", ts0,
                 did, d["device_name"], "DEMO_CAMPUS", d["manufacturer"], d["building"], "demo_platform", cid, "DEMO_SYNTHETIC",
                 d["spatial_group_id"], idx + 1, d["intra_group_direction"], d["physical_order_from_right"], d["physical_order_from_left"],
                 "front_view_right_to_left", "ONLINE", _iso_utc(t_rounds[-1]), "demo", "high", 0, 1, 0),
            )
            conn.execute(
                "INSERT INTO device_identifiers(identifier_id, controller_id, platform, device_code, code_source, verified, mixed_code_warning, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (f"demo-id-{idx+1:02d}", cid, "demo_platform", d["qr_code"], "operator", 1, 0, ts0),
            )
            final_ports = _synthetic_ports(idx, len(t_rounds) - 1)
            for pno in range(1, 11):
                conn.execute(
                    "INSERT INTO ports(controller_id, port_no, panel_position, direction_confirmed, socket_id, device_id, "
                    "physical_direction, physical_order_from_right, physical_order_from_left, current_status, status_updated_at, "
                    "status_source, data_confidence, is_stale, is_newly_added_v5) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (cid, pno, f"slot-{pno:02d}", 1, f"{did}-S{pno:02d}", did,
                     "front_view_right_to_left", pno, 11 - pno, final_ports[pno], _iso_utc(t_rounds[-1]),
                     "demo", "high", 0, 1),
                )

            for r_idx, r_dt in enumerate(t_rounds):
                cap = _iso_utc(r_dt + timedelta(seconds=idx * 2))
                exp = _iso_utc(r_dt + timedelta(minutes=8))
                pmap = _synthetic_ports(idx, r_idx)
                phash = hashlib.sha256(json.dumps(pmap, sort_keys=True).encode("utf-8")).hexdigest()[:12]
                sid = f"demo-{did}-r{r_idx+1}"
                dkey = f"demo:{cid}:{cap}:{phash}"
                conn.execute(
                    "INSERT INTO snapshots(snapshot_id, controller_id, source_type, fetch_status, captured_at, imported_at, expires_at, "
                    "stale, last_success_at, device_online, operator_name, notes, dedup_key, canonical_device_id, is_historical, "
                    "data_confidence, freshness_status, source_updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (sid, cid, "demo", "SUCCESS", cap, cap, exp, 0, cap, 1, "DEMO_SIMULATION",
                     "SYNTHETIC DEMO RECORD — NOT REAL DEVICE DATA", dkey, did, 0, "high", "DEMO_SIMULATION", None),
                )
                for pno, st in pmap.items():
                    conn.execute(
                        "INSERT INTO port_status_history(snapshot_id, controller_id, port_no, status, canonical_device_id, socket_id, is_historical) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (sid, cid, pno, st, did, f"{did}-S{pno:02d}", 0),
                    )
                conn.execute(
                    "INSERT INTO poll_logs(controller_id, requested_at, fetch_status, duration_ms, snapshot_id, canonical_device_id) "
                    "VALUES (?,?,?,?,?,?)",
                    (cid, cap, "SUCCESS", 180 + idx * 15, sid, did),
                )

        conn.commit()
    finally:
        conn.close()

    return {
        "created": True,
        "path": str(db_path),
        "devices": len(devices),
        "sockets": len(devices) * 10,
        "rounds": len(t_rounds),
        "snapshots": len(devices) * len(t_rounds),
        "semantic": "DEMO_SIMULATION",
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Create synthetic Schema v5 demo DB (never touches prod DB).")
    parser.add_argument("--db", default=str(DEFAULT_DEMO_DB))
    parser.add_argument("--force", action="store_true", help="Recreate existing demo DB.")
    args = parser.parse_args(argv)
    info = init_demo_db(Path(args.db), force=args.force)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
