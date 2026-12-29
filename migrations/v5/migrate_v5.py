#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ECNU-Charger Schema v5 Migration Script (Round 4.4E).

Safety invariants:
- HARD-BLOCKS direct writes to all protected workspace/production SQLite DBs.
  (There is intentionally NO override flag in Round 4.4E.)
- Creates a verified WAL-safe backup before touching the target staging DB copy.
- Reads frozen Round 4.4D registries strictly read-only.
- Runs ALL DDL + DML inside a single atomic BEGIN IMMEDIATE ... COMMIT transaction.
- Supports --simulate-fail-at <stage> for deterministic failure-rollback verification.
- Strictly idempotent: re-running on an already-migrated v5 DB performs zero mutations.
- Preserves ALL historical rows (snapshots, port_status_history, charging_sessions, poll_logs)
  and keeps MX-01 duplicate_suspect / mixed_code_warning=1 completely UNCHANGED.
- Never fabricates historical states for the 4 new devices / 40 new sockets; initializes
  all 130 sockets and 13 devices' runtime_status/current_status to PENDING_COLLECTION + is_stale=1.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

MIGRATION_VERSION = 5
SCRIPT_VERSION = "round4.4e-migrate-v5-1.0"
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

DEFAULT_MASTER_JSON = PROJECT_ROOT / "data" / "registry" / "device_identity_master.json"
DEFAULT_SOCKETS_JSON = PROJECT_ROOT / "data" / "registry" / "socket_identity_master.json"
DEFAULT_LAYOUT_JSON = PROJECT_ROOT / "data" / "registry" / "physical_layout.json"

# Protected workspace DB paths (resolved case-insensitively on Windows).
PROTECTED_DB_RELPATHS = (
    "data/ecnu_charger.db",
    "data/mock_history.db",
    "data/visual_monitor_test.db",
    "data/monitor_test.db",
    "data/uia_round3g2_test.db",
    "data/reports/round3_9/r39_staging.db",
    "data/reports/round4_2/t1_live/r39_staging.db",
    "data/reports/round4_3/r39_staging.db",
    "data/reports/round4_3/r39_hh_staging.db",
)
PROTECTED_DB_BASENAMES = frozenset({
    "ecnu_charger.db",
    "mock_history.db",
    "visual_monitor_test.db",
    "monitor_test.db",
    "uia_round3g2_test.db",
    "r39_staging.db",
    "r39_hh_staging.db",
})

SIMULATE_FAIL_STAGES = (
    "after_ddl",
    "after_spatial_and_deprecated",
    "after_devices",
    "after_ports",
    "after_history",
    "before_commit",
)

ADDITIVE_COLUMNS: Dict[str, List[Tuple[str, str]]] = {
    "stations": [
        ("building", "TEXT"),
        ("notes", "TEXT"),
    ],
    "areas": [
        ("building", "TEXT"),
    ],
    "shelters": [
        ("description", "TEXT"),
        ("mapping_status", "TEXT NOT NULL DEFAULT 'LEGACY_UNMAPPED'"),
    ],
    "controllers": [
        ("device_id", "TEXT"),
        ("device_name", "TEXT"),
        ("community", "TEXT"),
        ("manufacturer", "TEXT"),
        ("building", "TEXT"),
        ("platform", "TEXT"),
        ("legacy_controller_id", "TEXT"),
        ("qr_internal_id", "TEXT"),
        ("qr_code_resolution_status", "TEXT"),
        ("spatial_group_id", "TEXT"),
        ("intra_group_order", "INTEGER"),
        ("intra_group_direction", "TEXT"),
        ("physical_order_from_right", "INTEGER"),
        ("physical_order_from_left", "INTEGER"),
        ("physical_direction", "TEXT"),
        ("runtime_status", "TEXT NOT NULL DEFAULT 'PENDING_COLLECTION'"),
        ("status_updated_at", "TEXT"),
        ("status_source", "TEXT"),
        ("data_confidence", "TEXT"),
        ("is_stale", "INTEGER NOT NULL DEFAULT 1"),
        ("is_newly_added_v5", "INTEGER NOT NULL DEFAULT 0"),
        ("has_historical_snapshot", "INTEGER NOT NULL DEFAULT 0"),
    ],
    "ports": [
        ("socket_id", "TEXT"),
        ("device_id", "TEXT"),
        ("physical_direction", "TEXT"),
        ("physical_order_from_right", "INTEGER"),
        ("physical_order_from_left", "INTEGER"),
        ("current_status", "TEXT NOT NULL DEFAULT 'PENDING_COLLECTION'"),
        ("status_updated_at", "TEXT"),
        ("status_source", "TEXT"),
        ("data_confidence", "TEXT"),
        ("is_stale", "INTEGER NOT NULL DEFAULT 1"),
        ("is_newly_added_v5", "INTEGER NOT NULL DEFAULT 0"),
    ],
    "snapshots": [
        ("canonical_device_id", "TEXT"),
        ("is_historical", "INTEGER NOT NULL DEFAULT 1"),
        ("data_confidence", "TEXT"),
        ("freshness_status", "TEXT NOT NULL DEFAULT 'HISTORICAL_STALE'"),
        ("source_updated_at", "TEXT"),
    ],
    "port_status_history": [
        ("canonical_device_id", "TEXT"),
        ("socket_id", "TEXT"),
        ("is_historical", "INTEGER NOT NULL DEFAULT 1"),
    ],
    "charging_sessions": [
        ("canonical_device_id", "TEXT"),
        ("socket_id", "TEXT"),
    ],
    "poll_logs": [
        ("canonical_device_id", "TEXT"),
    ],
}

CORE_SNAPSHOT_TABLES = (
    "schema_migrations",
    "campuses",
    "stations",
    "areas",
    "shelters",
    "controllers",
    "device_identifiers",
    "ports",
    "snapshots",
    "port_status_history",
    "charging_sessions",
    "poll_logs",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def is_protected_db_path(target_path: Path, project_root: Path = PROJECT_ROOT) -> Tuple[bool, str]:
    norm_target = os.path.normcase(os.path.realpath(str(target_path)))
    for rel in PROTECTED_DB_RELPATHS:
        p = os.path.normcase(os.path.realpath(str(project_root / rel)))
        if norm_target == p:
            return True, f"Matches protected workspace DB path: {rel}"
    if target_path.name.lower() in PROTECTED_DB_BASENAMES:
        # Resolve symlinks/junctions and compare path segments case-insensitively on Windows
        resolved_target = Path(os.path.realpath(str(target_path)))
        lower_parts = {p.lower() for p in resolved_target.parts}
        data_root = os.path.normcase(os.path.realpath(str(project_root / "data")))
        parent = os.path.normcase(os.path.realpath(str(target_path.parent)))
        if parent == data_root or parent.startswith(data_root + os.sep):
            if "staging" not in lower_parts and "backups" not in lower_parts:
                return True, f"Protected DB basename under workspace data/: {target_path.name}"
        if target_path.name.lower() == "ecnu_charger.db" and "staging" not in lower_parts:
            return True, f"Protected production DB filename outside staging/: {target_path}"
    return False, ""


def wal_safe_backup(db_path: Path, backup_dir: Path) -> Dict[str, Any]:
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%SZ")
    bak_path = backup_dir / f"{db_path.stem}.pre_v5_{ts}_{uuid.uuid4().hex[:8]}.bak"
    src = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=ro", uri=True, timeout=30.0)
    dst = sqlite3.connect(str(bak_path), timeout=30.0)
    ok = False
    try:
        src.backup(dst)
        dst.commit()
        ic = [r[0] for r in dst.execute("PRAGMA integrity_check").fetchall()]
        if ic != ["ok"]:
            raise RuntimeError(f"Backup integrity_check failed: {ic}")
        ok = True
    finally:
        dst.close()
        src.close()
        if not ok and bak_path.exists():
            bak_path.unlink()

    src_sha = sha256_file(db_path)
    bak_sha = sha256_file(bak_path)
    meta = {
        "created_at": utc_now_iso(),
        "source_db": str(db_path.resolve()),
        "source_size_bytes": db_path.stat().st_size,
        "source_sha256": src_sha,
        "backup_file": str(bak_path.resolve()),
        "backup_size_bytes": bak_path.stat().st_size,
        "backup_sha256": bak_sha,
        "integrity_check": "ok",
    }
    meta_path = Path(str(bak_path) + ".manifest.json")
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    meta["manifest_path"] = str(meta_path.resolve())
    return meta


def capture_logical_snapshot(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Capture exact pre-migration schema & rows for deterministic rollback and auditing."""
    existing_tables = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    table_ddls = {
        r[0]: r[1] for r in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    }
    index_ddls = [
        {"name": r[0], "tbl_name": r[1], "sql": r[2]}
        for r in conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL ORDER BY name"
        ).fetchall()
    ]
    rows: Dict[str, List[Dict[str, Any]]] = {}
    row_counts: Dict[str, int] = {}
    for tbl in CORE_SNAPSHOT_TABLES:
        if tbl not in existing_tables:
            continue
        cur = conn.execute(f'SELECT * FROM "{tbl}"')
        cols = [d[0] for d in cur.description]
        data = [dict(zip(cols, r)) for r in cur.fetchall()]
        rows[tbl] = data
        row_counts[tbl] = len(data)
    return {
        "captured_at": utc_now_iso(),
        "table_ddls": table_ddls,
        "index_ddls": index_ddls,
        "row_counts": row_counts,
        "rows": rows,
    }


def load_round44d_registries(
    master_json: Path = DEFAULT_MASTER_JSON,
    sockets_json: Path = DEFAULT_SOCKETS_JSON,
    layout_json: Path = DEFAULT_LAYOUT_JSON,
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    master = json.loads(master_json.read_text(encoding="utf-8"))
    sockets = json.loads(sockets_json.read_text(encoding="utf-8"))
    layout = json.loads(layout_json.read_text(encoding="utf-8"))
    # Sanity check frozen registries before touching any DB copy
    if len(master.get("devices", [])) != 13:
        raise ValueError(f"Expected 13 devices in master registry, got {len(master.get('devices', []))}")
    if len(sockets.get("sockets", [])) != 130:
        raise ValueError(f"Expected 130 sockets in socket registry, got {len(sockets.get('sockets', []))}")
    deprecated = master.get("deprecated_historical_error_codes", {})
    for d in master["devices"]:
        if d["qr_code"] in deprecated:
            raise ValueError(f"Master registry contains banned QR code {d['qr_code']} on {d['device_id']}")
    return master, sockets, layout


def _ensure_column(conn: sqlite3.Connection, table: str, col: str, col_def: str) -> bool:
    existing = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
    if col in existing:
        return False
    conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col}" {col_def}')
    return True


def _validate_target_db(conn: sqlite3.Connection, master: Dict[str, Any]) -> Dict[str, Any]:
    fk_issues = [tuple(x) for x in conn.execute("PRAGMA foreign_key_check").fetchall()]
    ic = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
    ctrls = conn.execute("SELECT COUNT(*) FROM controllers").fetchone()[0]
    idents = conn.execute("SELECT COUNT(*) FROM device_identifiers").fetchone()[0]
    unique_codes = conn.execute("SELECT COUNT(DISTINCT device_code) FROM device_identifiers").fetchone()[0]
    ports_n = conn.execute("SELECT COUNT(*) FROM ports").fetchone()[0]
    unique_sids = conn.execute("SELECT COUNT(DISTINCT socket_id) FROM ports").fetchone()[0]
    groups_n = conn.execute("SELECT COUNT(*) FROM spatial_groups").fetchone()[0]
    dep_n = conn.execute("SELECT COUNT(*) FROM deprecated_device_codes").fetchone()[0]
    mx_n = conn.execute("SELECT COUNT(*) FROM controllers WHERE brand = '麦希充'").fetchone()[0]
    djl_n = conn.execute("SELECT COUNT(*) FROM controllers WHERE brand = '电精灵'").fetchone()[0]
    mx01_status = conn.execute(
        "SELECT c.confirm_status, di.mixed_code_warning FROM controllers c "
        "JOIN device_identifiers di ON di.controller_id = c.controller_id WHERE c.controller_id = 'MX-01'"
    ).fetchone()
    dep_active = conn.execute(
        "SELECT COUNT(*) FROM device_identifiers di JOIN deprecated_device_codes d ON d.error_code = di.device_code"
    ).fetchone()[0]
    checks = {
        "integrity_ok": ic == ["ok"],
        "foreign_key_ok": len(fk_issues) == 0,
        "controllers_13": ctrls == 13,
        "device_identifiers_13": idents == 13 and unique_codes == 13,
        "brand_counts_9_4": mx_n == 9 and djl_n == 4,
        "ports_130_unique_socket_id": ports_n == 130 and unique_sids == 130,
        "spatial_groups_6": groups_n == 6,
        "deprecated_codes_2_seeded": dep_n == 2,
        "no_active_deprecated_code": dep_active == 0,
        "mx01_flag_preserved": bool(mx01_status and mx01_status[0] == "duplicate_suspect" and mx01_status[1] == 1),
    }
    return {
        "all_passed": all(checks.values()),
        "checks": checks,
        "integrity_check": ic,
        "foreign_key_issues": fk_issues,
        "counts": {
            "controllers": ctrls,
            "device_identifiers": idents,
            "unique_device_codes": unique_codes,
            "ports": ports_n,
            "unique_socket_ids": unique_sids,
            "spatial_groups": groups_n,
            "deprecated_device_codes": dep_n,
            "maxichong": mx_n,
            "dianjingling": djl_n,
        },
    }


def migrate_v5(
    db_path: Path,
    backup_dir: Optional[Path] = None,
    master_json: Path = DEFAULT_MASTER_JSON,
    sockets_json: Path = DEFAULT_SOCKETS_JSON,
    layout_json: Path = DEFAULT_LAYOUT_JSON,
    simulate_fail_at: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    db_path = db_path.resolve()
    blocked, reason = is_protected_db_path(db_path)
    if blocked:
        raise PermissionError(f"BLOCKED: {reason}. Round 4.4E forbids modifying protected/production DBs.")
    if not db_path.is_file():
        raise FileNotFoundError(f"Target DB not found: {db_path}")
    if simulate_fail_at and simulate_fail_at not in SIMULATE_FAIL_STAGES:
        raise ValueError(f"Unknown simulate_fail_at stage: {simulate_fail_at}")

    master, sockets_payload, layout = load_round44d_registries(master_json, sockets_json, layout_json)
    devices = master["devices"]
    sockets_list = sockets_payload["sockets"]
    deprecated_codes = master["deprecated_historical_error_codes"]

    pre_sha = sha256_file(db_path)
    conn_ro = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        cur_v = conn_ro.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]
    finally:
        conn_ro.close()

    if cur_v >= MIGRATION_VERSION:
        conn_chk = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            validation = _validate_target_db(conn_chk, master)
        finally:
            conn_chk.close()
        return {
            "status": "ALREADY_MIGRATED_IDEMPOTENT",
            "migration_version": cur_v,
            "db_path": str(db_path),
            "sha256_before": pre_sha,
            "sha256_after": sha256_file(db_path),
            "mutated": False,
            "validation": validation,
        }

    if dry_run:
        return {
            "status": "DRY_RUN_NO_CHANGES",
            "migration_version_current": cur_v,
            "migration_version_target": MIGRATION_VERSION,
            "db_path": str(db_path),
            "sha256": pre_sha,
            "planned_devices": len(devices),
            "planned_sockets": len(sockets_list),
            "planned_deprecated_codes": sorted(deprecated_codes.keys()),
            "mutated": False,
        }

    if backup_dir is None:
        backup_dir = db_path.parent / "backups"
    backup_meta = wal_safe_backup(db_path, backup_dir)

    run_id = f"v5-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    now = utc_now_iso()

    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    columns_added: Dict[str, List[str]] = {}
    inserted_devices: List[str] = []
    updated_devices: List[str] = []
    inserted_ports = 0
    updated_ports = 0

    try:
        conn.execute("PRAGMA foreign_keys = ON")
        pre_snapshot = capture_logical_snapshot(conn)
        conn.execute("BEGIN IMMEDIATE")

        # ── Stage 1: Additive DDL (tables + columns) ──
        conn.execute("""
            CREATE TABLE IF NOT EXISTS spatial_groups (
              group_id                  TEXT PRIMARY KEY,
              area_id                   TEXT NOT NULL REFERENCES areas(area_id),
              group_label               TEXT NOT NULL,
              brand                     TEXT,
              ordered_device_ids_json   TEXT NOT NULL,
              ordered_device_names_json TEXT NOT NULL,
              intra_group_direction     TEXT NOT NULL
                                        CHECK (intra_group_direction IN ('front_view_right_to_left','UNSPECIFIED_DO_NOT_INFER')),
              left_to_right_order_json  TEXT,
              right_to_left_order_json  TEXT,
              shelter_id_binding        TEXT NOT NULL DEFAULT 'PENDING_FIELD_CHECK',
              notes                     TEXT
            )
        """)
        conn.execute("""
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
            )
        """)
        conn.execute("""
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
            )
        """)

        for tbl, cols in ADDITIVE_COLUMNS.items():
            added_list = []
            for col_name, col_def in cols:
                if _ensure_column(conn, tbl, col_name, col_def):
                    added_list.append(col_name)
            if added_list:
                columns_added[tbl] = added_list

        # Record pre-migration logical snapshot inside transaction
        conn.execute(
            "INSERT INTO v5_migration_log "
            "(run_id, migration_version, applied_at, status, source_registry_version, "
            " pre_migration_backup_path, pre_migration_db_sha256, pre_migration_snapshot_json, notes) "
            "VALUES (?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?)",
            (
                run_id,
                MIGRATION_VERSION,
                now,
                master.get("schema_version"),
                backup_meta["backup_file"],
                pre_sha,
                json.dumps(pre_snapshot, ensure_ascii=False),
                "Round 4.4E Schema v5 additive migration rehearsal (MX-01 duplicate_suspect preserved unchanged)",
            ),
        )

        if simulate_fail_at == "after_ddl":
            raise RuntimeError("SIMULATED_FAILURE: after_ddl")

        # ── Stage 2: Seed deprecated codes, stations, areas, legacy shelters note, spatial_groups ──
        for err_code, meta in sorted(deprecated_codes.items()):
            conn.execute(
                "INSERT INTO deprecated_device_codes "
                "(error_code, device_id, device_name, replacement_qr_code, status, reason, source, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    err_code,
                    meta["device_id"],
                    meta["device_name"],
                    meta["replacement_qr_code"],
                    meta["status"],
                    meta["reason"],
                    meta["source"],
                    now,
                ),
            )

        # Install guard triggers BEFORE inserting/updating device_identifiers and ports
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_di_reject_deprecated_insert
            BEFORE INSERT ON device_identifiers
            WHEN EXISTS (SELECT 1 FROM deprecated_device_codes WHERE error_code = NEW.device_code)
            BEGIN
              SELECT RAISE(ABORT, 'REJECTED_DEPRECATED_OR_SUPERSEDED_QR_CODE');
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_di_reject_deprecated_update
            BEFORE UPDATE OF device_code ON device_identifiers
            WHEN EXISTS (SELECT 1 FROM deprecated_device_codes WHERE error_code = NEW.device_code)
            BEGIN
              SELECT RAISE(ABORT, 'REJECTED_DEPRECATED_OR_SUPERSEDED_QR_CODE');
            END
        """)

        conn.execute(
            "INSERT OR IGNORE INTO stations (station_id, campus_id, name, location_note, layout_confirmed, building, notes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "st_info_north",
                "ecnu_minhang",
                "信息楼北侧充电区",
                "Round 4.4D 最终确认：正面左→右 2号→1号→3号；右→左 3号→1号→2号",
                1,
                "信息楼",
                "Schema v5 新增站点，修正此前信息楼 3 台设备误挂 st_lib_east 的问题",
            ),
        )
        conn.execute(
            "UPDATE stations SET building = '图书馆', "
            "notes = 'Schema v5 保留历史站点 ID；仅归属图书馆东侧 10 台设备（4 电精灵 + 6 麦希充）' "
            "WHERE station_id = 'st_lib_east'"
        )
        conn.execute(
            "UPDATE areas SET building = '信息楼', "
            "description = '信息楼北侧 3 台麦希充（正面左→右：2号→1号→3号；右→左：3号→1号→2号）', confirmed = 1 "
            "WHERE area_id = 'area_xinxilou'"
        )
        conn.execute(
            "UPDATE areas SET building = '图书馆', "
            "description = '图书馆东侧 10 台（5 组：电精灵 4 台 + 麦希充 6 台；组内左右方向及车棚编号待现场确认）', confirmed = 1 "
            "WHERE area_id = 'area_tushuguan'"
        )
        # Preserve legacy shelter_1..3 rows without deleting them; annotate as legacy unmapped
        conn.execute(
            "UPDATE shelters SET mapping_status = 'LEGACY_UNMAPPED_PRESERVED', "
            "position_confirmed = 0, "
            "description = '旧 v4 遗留 3 车棚占位记录（未与 Round 4.4D 的 5 个空间分组绑定，保留作历史兼容）'"
        )

        # Insert 6 authoritative spatial groups (Info North 1 row + Library East 5 groups)
        info_layout = layout["areas"]["info_building_north"]
        conn.execute(
            "INSERT INTO spatial_groups "
            "(group_id, area_id, group_label, brand, ordered_device_ids_json, ordered_device_names_json, "
            " intra_group_direction, left_to_right_order_json, right_to_left_order_json, shelter_id_binding, notes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "INFO-NORTH-ROW",
                "area_xinxilou",
                "信息楼北侧一排",
                "麦希充",
                json.dumps(info_layout["ordered_device_ids_right_to_left"], ensure_ascii=False),
                json.dumps(info_layout["ordered_device_names_right_to_left"], ensure_ascii=False),
                "front_view_right_to_left",
                json.dumps(info_layout["ordered_device_names_left_to_right"], ensure_ascii=False),
                json.dumps(info_layout["ordered_device_names_right_to_left"], ensure_ascii=False),
                "INFO_NORTH_ROW",
                info_layout["description"],
            ),
        )
        for g in layout["areas"]["library_east"]["groups"]:
            conn.execute(
                "INSERT INTO spatial_groups "
                "(group_id, area_id, group_label, brand, ordered_device_ids_json, ordered_device_names_json, "
                " intra_group_direction, left_to_right_order_json, right_to_left_order_json, shelter_id_binding, notes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    g["group_id"],
                    "area_tushuguan",
                    g["group_label"],
                    g["brand"],
                    json.dumps(g["ordered_device_ids"], ensure_ascii=False),
                    json.dumps(g["ordered_device_names"], ensure_ascii=False),
                    g["intra_group_direction"],
                    None,
                    None,
                    g["shelter_id_binding"],
                    g["note"],
                ),
            )

        if simulate_fail_at == "after_spatial_and_deprecated":
            raise RuntimeError("SIMULATED_FAILURE: after_spatial_and_deprecated")

        # ── Stage 3: Update 9 legacy devices & insert 4 new devices ──
        # Build snapshot count map so has_historical_snapshot reflects reality (only DJL-04 = 1)
        snap_counts = {
            r[0]: r[1]
            for r in conn.execute("SELECT controller_id, COUNT(*) FROM snapshots GROUP BY controller_id").fetchall()
        }
        existing_ctrls = {
            r[0] for r in conn.execute("SELECT controller_id FROM controllers").fetchall()
        }
        cid_by_device_id: Dict[str, str] = {}

        for d in devices:
            did = d["device_id"]
            legacy_cid = d.get("legacy_controller_id")
            station_id = "st_info_north" if d["area_id"] == "area_xinxilou" else "st_lib_east"
            pos_right = d["physical_order_from_right"]
            pos_left = (4 - pos_right) if (d["area_id"] == "area_xinxilou" and pos_right is not None) else None

            if legacy_cid and legacy_cid in existing_ctrls:
                cid = legacy_cid
                cid_by_device_id[did] = cid
                # Verify existing QR code matches authoritative 14-digit code (fail closed if mismatch!)
                cur_di = conn.execute(
                    "SELECT device_code FROM device_identifiers WHERE controller_id = ?", (cid,)
                ).fetchone()
                if not cur_di or cur_di[0] != d["qr_code"]:
                    raise RuntimeError(
                        f"QR mismatch on legacy controller {cid}: db={cur_di[0] if cur_di else None} vs master={d['qr_code']}"
                    )
                # IMPORTANT: do NOT alter confirm_status, duplicate_group, or mixed_code_warning for MX-01!
                has_hist = 1 if snap_counts.get(cid, 0) > 0 else 0
                conn.execute(
                    "UPDATE controllers SET "
                    "station_id = ?, brand = ?, model = ?, port_count = ?, area_id = ?, "
                    "position_confirmed = ?, device_id = ?, device_name = ?, community = ?, "
                    "manufacturer = ?, building = ?, platform = ?, legacy_controller_id = ?, "
                    "qr_internal_id = ?, qr_code_resolution_status = ?, spatial_group_id = ?, "
                    "intra_group_order = ?, intra_group_direction = ?, "
                    "physical_order_from_right = ?, physical_order_from_left = ?, "
                    "physical_direction = ?, runtime_status = 'PENDING_COLLECTION', "
                    "status_updated_at = NULL, status_source = NULL, data_confidence = NULL, "
                    "is_stale = 1, is_newly_added_v5 = 0, has_historical_snapshot = ? "
                    "WHERE controller_id = ?",
                    (
                        station_id,
                        d["brand"],
                        d["model"],
                        d["socket_count"],
                        d["area_id"],
                        1 if d["area_id"] == "area_xinxilou" else 0,
                        did,
                        d["device_name"],
                        d["community"],
                        d["manufacturer"],
                        d["building"],
                        d["platform"],
                        legacy_cid,
                        d["qr_internal_id"],
                        d["qr_code_resolution_status"],
                        d["spatial_group_id"],
                        d["intra_group_order"],
                        d["intra_group_direction"],
                        pos_right,
                        pos_left,
                        d["physical_direction"],
                        has_hist,
                        cid,
                    ),
                )
                updated_devices.append(cid)
            else:
                cid = did
                cid_by_device_id[did] = cid
                conn.execute(
                    "INSERT INTO controllers "
                    "(controller_id, station_id, brand, model, port_count, physical_note, duplicate_group, "
                    " confirm_status, created_at, area_id, shelter_id, row_position, column_position, facing, "
                    " position_confirmed, device_id, device_name, community, manufacturer, building, platform, "
                    " legacy_controller_id, qr_internal_id, qr_code_resolution_status, spatial_group_id, "
                    " intra_group_order, intra_group_direction, physical_order_from_right, "
                    " physical_order_from_left, physical_direction, runtime_status, status_updated_at, "
                    " status_source, data_confidence, is_stale, is_newly_added_v5, has_historical_snapshot) "
                    "VALUES (?, ?, ?, ?, ?, ?, NULL, 'confirmed', ?, ?, NULL, NULL, NULL, NULL, 0, "
                    "        ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, NULL, NULL, ?, "
                    "        'PENDING_COLLECTION', NULL, NULL, NULL, 1, 1, 0)",
                    (
                        cid,
                        station_id,
                        d["brand"],
                        d["model"],
                        d["socket_count"],
                        f"Round 4.4E Schema v5 新增权威设备 ({d['spatial_group_id']} #{d['intra_group_order']})",
                        now,
                        d["area_id"],
                        did,
                        d["device_name"],
                        d["community"],
                        d["manufacturer"],
                        d["building"],
                        d["platform"],
                        d["qr_internal_id"],
                        d["qr_code_resolution_status"],
                        d["spatial_group_id"],
                        d["intra_group_order"],
                        d["intra_group_direction"],
                        d["physical_direction"],
                    ),
                )
                conn.execute(
                    "INSERT INTO device_identifiers "
                    "(identifier_id, controller_id, platform, device_code, code_source, verified, mixed_code_warning, created_at) "
                    "VALUES (?, ?, 'beidiancloud', ?, 'qr_photo', 1, 0, ?)",
                    (f"ident-{cid}", cid, d["qr_code"], now),
                )
                inserted_devices.append(cid)

        if simulate_fail_at == "after_devices":
            raise RuntimeError("SIMULATED_FAILURE: after_devices")

        # ── Stage 4: Update 90 legacy ports & insert 40 new ports ──
        existing_ports = {
            (r[0], r[1]) for r in conn.execute("SELECT controller_id, port_no FROM ports").fetchall()
        }
        for s in sockets_list:
            did = s["device_id"]
            cid = cid_by_device_id[did]
            pno = int(s["socket_number"])
            if (cid, pno) in existing_ports:
                conn.execute(
                    "UPDATE ports SET socket_id = ?, device_id = ?, physical_direction = ?, "
                    "physical_order_from_right = ?, physical_order_from_left = ?, "
                    "direction_confirmed = 1, current_status = 'PENDING_COLLECTION', "
                    "status_updated_at = NULL, status_source = NULL, data_confidence = NULL, "
                    "is_stale = 1, is_newly_added_v5 = 0 "
                    "WHERE controller_id = ? AND port_no = ?",
                    (
                        s["socket_id"],
                        did,
                        s["physical_direction"],
                        s["physical_order_from_right"],
                        s["physical_order_from_left"],
                        cid,
                        pno,
                    ),
                )
                updated_ports += 1
            else:
                panel_pos = ("上排1-5" if pno <= 5 else "下排6-10") + f"（从左到右第{pno if pno <= 5 else pno - 5}位）"
                conn.execute(
                    "INSERT INTO ports "
                    "(controller_id, port_no, panel_position, direction_confirmed, socket_id, device_id, "
                    " physical_direction, physical_order_from_right, physical_order_from_left, "
                    " current_status, status_updated_at, status_source, data_confidence, is_stale, is_newly_added_v5) "
                    "VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, 'PENDING_COLLECTION', NULL, NULL, NULL, 1, 1)",
                    (
                        cid,
                        pno,
                        panel_pos,
                        s["socket_id"],
                        did,
                        s["physical_direction"],
                        s["physical_order_from_right"],
                        s["physical_order_from_left"],
                    ),
                )
                inserted_ports += 1

        if simulate_fail_at == "after_ports":
            raise RuntimeError("SIMULATED_FAILURE: after_ports")

        # ── Stage 5: Annotate historical records WITHOUT altering or deleting any status/timestamp ──
        cid_to_did = {cid: did for did, cid in cid_by_device_id.items()}
        for cid, did in cid_to_did.items():
            conn.execute(
                "UPDATE snapshots SET canonical_device_id = ?, is_historical = 1, "
                "data_confidence = COALESCE(data_confidence, 'low'), "
                "freshness_status = 'HISTORICAL_STALE' "
                "WHERE controller_id = ?",
                (did, cid),
            )
            conn.execute(
                "UPDATE port_status_history SET canonical_device_id = ?, "
                "socket_id = ? || '-S' || printf('%02d', port_no), is_historical = 1 "
                "WHERE controller_id = ?",
                (did, did, cid),
            )
            conn.execute(
                "UPDATE charging_sessions SET canonical_device_id = ?, "
                "socket_id = ? || '-S' || printf('%02d', port_no) "
                "WHERE controller_id = ?",
                (did, did, cid),
            )
            conn.execute(
                "UPDATE poll_logs SET canonical_device_id = ? WHERE controller_id = ?",
                (did, cid),
            )

        if simulate_fail_at == "after_history":
            raise RuntimeError("SIMULATED_FAILURE: after_history")

        # ── Stage 6: Create indexes, port guard triggers, convenience views & bump schema_migrations ──
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_controllers_device_id ON controllers(device_id)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_controllers_device_name ON controllers(device_name)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_di_device_code ON device_identifiers(device_code)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ports_socket_id ON ports(socket_id)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ports_device_port ON ports(device_id, port_no)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_controllers_group ON controllers(spatial_group_id, intra_group_order)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_psh_socket_id ON port_status_history(socket_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_canonical_dev ON snapshots(canonical_device_id, captured_at)")

        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_ports_validate_direction_insert
            BEFORE INSERT ON ports
            WHEN NEW.physical_direction IS NOT NULL AND NEW.physical_direction != 'front_view_right_to_left'
            BEGIN
              SELECT RAISE(ABORT, 'INVALID_SOCKET_PHYSICAL_DIRECTION');
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_ports_validate_direction_update
            BEFORE UPDATE OF physical_direction ON ports
            WHEN NEW.physical_direction IS NOT NULL AND NEW.physical_direction != 'front_view_right_to_left'
            BEGIN
              SELECT RAISE(ABORT, 'INVALID_SOCKET_PHYSICAL_DIRECTION');
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS trg_ports_no_cross_device_reassign
            BEFORE UPDATE OF controller_id, device_id, socket_id ON ports
            WHEN (OLD.controller_id != NEW.controller_id)
              OR (OLD.device_id IS NOT NULL AND NEW.device_id IS NOT OLD.device_id)
              OR (OLD.socket_id IS NOT NULL AND NEW.socket_id IS NOT OLD.socket_id)
            BEGIN
              SELECT RAISE(ABORT, 'SOCKET_CROSS_DEVICE_REASSIGN_FORBIDDEN');
            END
        """)

        conn.execute("""
            CREATE VIEW IF NOT EXISTS v_device_identity_v5 AS
            SELECT
              c.device_id, c.controller_id, c.legacy_controller_id, c.device_name,
              c.community, c.brand, c.manufacturer, c.model, c.port_count,
              di.device_code AS qr_code, di.verified AS qr_verified, di.mixed_code_warning,
              c.confirm_status, c.duplicate_group, c.qr_internal_id, c.qr_code_resolution_status,
              c.building, c.station_id, s.name AS station_name, c.area_id, a.name AS area_name,
              c.spatial_group_id, sg.group_label, c.intra_group_order, c.intra_group_direction,
              c.physical_order_from_left, c.physical_order_from_right, c.physical_direction,
              c.runtime_status, c.status_updated_at, c.status_source, c.data_confidence,
              c.is_stale, c.is_newly_added_v5, c.has_historical_snapshot
            FROM controllers c
            LEFT JOIN device_identifiers di ON di.controller_id = c.controller_id
            LEFT JOIN stations s ON s.station_id = c.station_id
            LEFT JOIN areas a ON a.area_id = c.area_id
            LEFT JOIN spatial_groups sg ON sg.group_id = c.spatial_group_id
        """)
        conn.execute("""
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
            LEFT JOIN areas a ON a.area_id = c.area_id
        """)

        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (MIGRATION_VERSION, now),
        )

        validation = _validate_target_db(conn, master)
        if not validation["all_passed"]:
            raise RuntimeError(f"Post-migration validation failed before commit: {validation}")

        if simulate_fail_at == "before_commit":
            raise RuntimeError("SIMULATED_FAILURE: before_commit")

        conn.execute("COMMIT")
    except Exception as exc:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()
        post_sha = sha256_file(db_path)
        return {
            "status": "ROLLED_BACK_ON_ERROR",
            "run_id": run_id,
            "error": str(exc),
            "simulate_fail_at": simulate_fail_at,
            "db_path": str(db_path),
            "backup": backup_meta,
            "sha256_before": pre_sha,
            "sha256_after": post_sha,
            "mutated": False,
        }

    post_sha = sha256_file(db_path)
    conn.close()
    return {
        "status": "MIGRATED_TO_V5",
        "run_id": run_id,
        "script_version": SCRIPT_VERSION,
        "migration_version": MIGRATION_VERSION,
        "db_path": str(db_path),
        "backup": backup_meta,
        "sha256_before": pre_sha,
        "sha256_after": post_sha,
        "columns_added": columns_added,
        "updated_devices": updated_devices,
        "inserted_devices": inserted_devices,
        "updated_ports": updated_ports,
        "inserted_ports": inserted_ports,
        "mutated": True,
        "validation": validation,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ECNU-Charger Schema v5 migration script (staging copies only)")
    parser.add_argument("--db", required=True, help="Path to isolated staging DB copy")
    parser.add_argument("--backup-dir", help="Directory for WAL-safe pre-migration backup")
    parser.add_argument("--master-json", default=str(DEFAULT_MASTER_JSON))
    parser.add_argument("--sockets-json", default=str(DEFAULT_SOCKETS_JSON))
    parser.add_argument("--layout-json", default=str(DEFAULT_LAYOUT_JSON))
    parser.add_argument("--simulate-fail-at", choices=SIMULATE_FAIL_STAGES)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    try:
        res = migrate_v5(
            db_path=Path(args.db),
            backup_dir=Path(args.backup_dir) if args.backup_dir else None,
            master_json=Path(args.master_json),
            sockets_json=Path(args.sockets_json),
            layout_json=Path(args.layout_json),
            simulate_fail_at=args.simulate_fail_at,
            dry_run=args.dry_run,
        )
    except PermissionError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(res, ensure_ascii=False, indent=2))
    if res["status"] == "ROLLED_BACK_ON_ERROR":
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
