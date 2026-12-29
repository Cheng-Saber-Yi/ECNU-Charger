#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ECNU-Charger Schema v5 Rollback Script (Round 4.4E).

Supports two independent rollback modes (both hard-block protected/production DBs):
1. --mode restore-backup   : Restores the exact pre-migration WAL-safe backup (verified via SHA-256 manifest).
2. --mode logical-downgrade: Rebuilds core tables in-DB from v5 back to exact v4 DDL and original rows
                             captured in v5_migration_log.pre_migration_snapshot_json, removing all
                             v5 tables/triggers/views/indexes/columns cleanly inside an atomic transaction.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

from migrate_v5 import (  # noqa: E402
    CORE_SNAPSHOT_TABLES,
    is_protected_db_path,
    sha256_file,
    utc_now_iso,
)

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


def _fsync_parent_dir(dir_path: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def restore_from_backup(db_path: Path, backup_file: Path, manifest_path: Optional[Path] = None) -> Dict[str, Any]:
    db_path = db_path.resolve()
    backup_file = backup_file.resolve()
    blocked, reason = is_protected_db_path(db_path)
    if blocked:
        raise PermissionError(f"BLOCKED: {reason}. Round 4.4G forbids modifying protected/production DBs.")
    if not backup_file.is_file():
        raise FileNotFoundError(f"Backup file not found: {backup_file}")

    if manifest_path is None:
        cand = Path(str(backup_file) + ".manifest.json")
        if cand.is_file():
            manifest_path = cand

    bak_sha = sha256_file(backup_file)
    expected_sha = None
    if manifest_path and manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        expected_sha = manifest.get("backup_sha256")
        if expected_sha and bak_sha != expected_sha:
            raise RuntimeError(f"Backup SHA-256 mismatch: {bak_sha} != {expected_sha}")

    # Verify backup SQLite integrity before staging a restore copy
    chk = sqlite3.connect(f"file:{backup_file.as_posix()}?mode=ro", uri=True)
    try:
        ic = [r[0] for r in chk.execute("PRAGMA integrity_check").fetchall()]
        if ic != ["ok"]:
            raise RuntimeError(f"Backup failed integrity_check: {ic}")
    finally:
        chk.close()

    pre_sha = sha256_file(db_path) if db_path.is_file() else None
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Create temp file in the SAME directory as db_path so os.replace() stays atomic on one volume
    tmp_path: Optional[Path] = None
    moved_sidecars: List[Tuple[Path, Path]] = []
    nonce = uuid.uuid4().hex[:8]
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(db_path.parent),
            prefix=f".{db_path.name}.restore_{nonce}_",
            suffix=".tmp",
            delete=False,
        ) as dst_f:
            tmp_path = Path(dst_f.name)
            with backup_file.open("rb") as src_f:
                for chunk in iter(lambda: src_f.read(1 << 20), b""):
                    dst_f.write(chunk)
            dst_f.flush()
            os.fsync(dst_f.fileno())

        # Validate staged temp file hash and SQLite integrity BEFORE touching target DB or sidecars
        tmp_sha = sha256_file(tmp_path)
        if tmp_sha != bak_sha:
            raise RuntimeError(f"Staged temp SHA-256 mismatch: {tmp_sha} != {bak_sha}")
        tmp_chk = sqlite3.connect(f"file:{tmp_path.as_posix()}?mode=ro", uri=True)
        try:
            ic_tmp = [r[0] for r in tmp_chk.execute("PRAGMA integrity_check").fetchall()]
            if ic_tmp != ["ok"]:
                raise RuntimeError(f"Staged temp DB failed integrity_check: {ic_tmp}")
        finally:
            tmp_chk.close()

        # Move existing sidecar files aside reversibly right before atomic replace
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(db_path) + suffix)
            if sidecar.exists():
                aside = db_path.parent / f".{sidecar.name}.restore_aside_{nonce}"
                os.replace(sidecar, aside)
                moved_sidecars.append((sidecar, aside))

        os.replace(tmp_path, db_path)
        tmp_path = None
        _fsync_parent_dir(db_path.parent)
    except Exception:
        # Roll back any sidecars moved aside and remove temp file on any failure
        for sidecar, aside in reversed(moved_sidecars):
            if aside.exists() and not sidecar.exists():
                try:
                    os.replace(aside, sidecar)
                except OSError:
                    pass
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    else:
        for _, aside in moved_sidecars:
            if aside.exists():
                try:
                    aside.unlink()
                except OSError:
                    pass

    post_sha = sha256_file(db_path)
    if post_sha != bak_sha:
        raise RuntimeError(f"Restored SHA-256 mismatch: {post_sha} != {bak_sha}")

    verify = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        ic_after = [r[0] for r in verify.execute("PRAGMA integrity_check").fetchall()]
        fk_after = [tuple(x) for x in verify.execute("PRAGMA foreign_key_check").fetchall()]
        if ic_after != ["ok"] or fk_after:
            raise RuntimeError(f"Restored DB failed verification: ic={ic_after}, fk={fk_after}")
        ver = verify.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]
    finally:
        verify.close()

    return {
        "mode": "restore-backup",
        "status": "ROLLED_BACK_FROM_BACKUP",
        "atomic_replace": True,
        "temp_file_cleaned": True,
        "db_path": str(db_path),
        "backup_file": str(backup_file),
        "sha256_before_restore": pre_sha,
        "sha256_after_restore": post_sha,
        "matches_backup_sha256": post_sha == bak_sha,
        "matches_manifest_sha256": (post_sha == expected_sha) if expected_sha else None,
        "schema_version_after": ver,
        "integrity_check": ic_after,
        "foreign_key_issues": fk_after,
        "completed_at": utc_now_iso(),
    }


def _insert_rows(conn: sqlite3.Connection, table: str, rows: List[Dict[str, Any]]) -> None:
    if not rows:
        return
    cols = list(rows[0].keys())
    col_sql = ", ".join(f'"{c}"' for c in cols)
    placeholders = ", ".join("?" for _ in cols)
    sql = f'INSERT INTO "{table}" ({col_sql}) VALUES ({placeholders})'
    conn.executemany(sql, [tuple(r.get(c) for c in cols) for r in rows])


def _canon_row(cols: List[str], row_dict: Dict[str, Any]) -> str:
    return json.dumps([row_dict.get(c) for c in cols], ensure_ascii=False, separators=(",", ":"))


def _detect_post_v5_business_writes(
    conn: sqlite3.Connection,
    snap: Dict[str, Any],
    table_ddls: Dict[str, str],
) -> List[str]:
    """Detect any new business writes or schema drift after Schema v5 migration.

    Logical downgrade reconstructs exact v4 tables/rows from pre_migration_snapshot_json,
    which would silently destroy any post-v5 rows or status updates if allowed to run.
    """
    issues: List[str] = []
    allowed_tables = set(table_ddls.keys()) | {"spatial_groups", "deprecated_device_codes", "v5_migration_log"}
    cur_tables = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    extra_tables = sorted(cur_tables - allowed_tables)
    if extra_tables:
        issues.append(f"extra_tables_present:{extra_tables}")

    # 1. Schema version must not have moved past v5
    snap_rows: Dict[str, List[Dict[str, Any]]] = snap.get("rows") or {}
    if "schema_migrations" in cur_tables and "schema_migrations" in snap_rows:
        max_ver = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]
        if max_ver > 5:
            issues.append(f"schema_version_exceeds_v5:{max_ver}")
        pre_vers = {r.get("version") for r in snap_rows["schema_migrations"]}
        cur_vers = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
        unexpected_vers = sorted(v for v in (cur_vers - pre_vers) if v != 5)
        if unexpected_vers:
            issues.append(f"unexpected_schema_migrations:{unexpected_vers}")

    # 2. Pure historical/business-write tables must match pre-migration rows identically on legacy columns
    strict_match_tables = (
        "campuses",
        "snapshots",
        "port_status_history",
        "charging_sessions",
        "poll_logs",
    )
    for tbl in strict_match_tables:
        if tbl not in table_ddls:
            continue
        if tbl not in cur_tables:
            issues.append(f"missing_table:{tbl}")
            continue
        pre_data = snap_rows.get(tbl, [])
        pre_cnt = len(pre_data)
        cur_cnt = conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
        if cur_cnt != pre_cnt:
            issues.append(f"row_count_changed:{tbl}(pre={pre_cnt},cur={cur_cnt})")
            continue
        if pre_data:
            cols = list(pre_data[0].keys())
            col_sql = ", ".join(f'"{c}"' for c in cols)
            pre_counter = Counter(_canon_row(cols, r) for r in pre_data)
            cur_counter = Counter(
                json.dumps(list(r), ensure_ascii=False, separators=(",", ":"))
                for r in conn.execute(f'SELECT {col_sql} FROM "{tbl}"').fetchall()
            )
            if cur_counter != pre_counter:
                issues.append(f"row_content_changed:{tbl}")

    # 3. Controllers must still be untouched post-v5 baseline (13 rows, no live status updates, legacy flags unchanged)
    if "controllers" in cur_tables:
        ctrl_n = conn.execute("SELECT COUNT(*) FROM controllers").fetchone()[0]
        if ctrl_n != 13:
            issues.append(f"controllers_count_changed:{ctrl_n}")
        live_ctrl_n = conn.execute(
            "SELECT COUNT(*) FROM controllers "
            "WHERE runtime_status != 'PENDING_COLLECTION' "
            "   OR status_updated_at IS NOT NULL "
            "   OR status_source IS NOT NULL "
            "   OR data_confidence IS NOT NULL "
            "   OR is_stale != 1"
        ).fetchone()[0]
        if live_ctrl_n:
            issues.append(f"controllers_runtime_state_updated:{live_ctrl_n}")
        for pre_c in snap_rows.get("controllers", []):
            cid = pre_c["controller_id"]
            cur_c = conn.execute(
                "SELECT confirm_status, duplicate_group, physical_note, created_at "
                "FROM controllers WHERE controller_id = ?",
                (cid,),
            ).fetchone()
            if not cur_c:
                issues.append(f"legacy_controller_missing:{cid}")
            elif (
                cur_c[0] != pre_c.get("confirm_status")
                or cur_c[1] != pre_c.get("duplicate_group")
                or cur_c[2] != pre_c.get("physical_note")
                or cur_c[3] != pre_c.get("created_at")
            ):
                issues.append(f"legacy_controller_modified:{cid}")

    # 4. Device identifiers must still be untouched post-v5 baseline (13 rows, legacy attributes unchanged)
    if "device_identifiers" in cur_tables:
        di_n = conn.execute("SELECT COUNT(*) FROM device_identifiers").fetchone()[0]
        if di_n != 13:
            issues.append(f"device_identifiers_count_changed:{di_n}")
        for pre_di in snap_rows.get("device_identifiers", []):
            iid = pre_di["identifier_id"]
            cur_di = conn.execute(
                "SELECT controller_id, platform, device_code, code_source, verified, mixed_code_warning, created_at "
                "FROM device_identifiers WHERE identifier_id = ?",
                (iid,),
            ).fetchone()
            if not cur_di:
                issues.append(f"legacy_identifier_missing:{iid}")
            elif (
                cur_di[0] != pre_di.get("controller_id")
                or cur_di[1] != pre_di.get("platform")
                or cur_di[2] != pre_di.get("device_code")
                or cur_di[3] != pre_di.get("code_source")
                or cur_di[4] != pre_di.get("verified")
                or cur_di[5] != pre_di.get("mixed_code_warning")
                or cur_di[6] != pre_di.get("created_at")
            ):
                issues.append(f"legacy_identifier_modified:{iid}")

    # 5. Ports must still be untouched post-v5 baseline (130 rows, all PENDING_COLLECTION + stale)
    if "ports" in cur_tables:
        ports_n = conn.execute("SELECT COUNT(*) FROM ports").fetchone()[0]
        if ports_n != 130:
            issues.append(f"ports_count_changed:{ports_n}")
        live_ports_n = conn.execute(
            "SELECT COUNT(*) FROM ports "
            "WHERE current_status != 'PENDING_COLLECTION' "
            "   OR status_updated_at IS NOT NULL "
            "   OR status_source IS NOT NULL "
            "   OR data_confidence IS NOT NULL "
            "   OR is_stale != 1"
        ).fetchone()[0]
        if live_ports_n:
            issues.append(f"ports_runtime_state_updated:{live_ports_n}")

    # 6. Check stations / areas / shelters counts did not drift past v5 migration
    if "stations" in cur_tables and "stations" in snap_rows:
        pre_st_ids = {r["station_id"] for r in snap_rows["stations"]}
        cur_st_ids = {r[0] for r in conn.execute("SELECT station_id FROM stations").fetchall()}
        if cur_st_ids != (pre_st_ids | {"st_info_north"}):
            issues.append(f"stations_changed:{sorted(cur_st_ids)}")
    if "areas" in cur_tables and "areas" in snap_rows:
        pre_a_ids = {r["area_id"] for r in snap_rows["areas"]}
        cur_a_ids = {r[0] for r in conn.execute("SELECT area_id FROM areas").fetchall()}
        if cur_a_ids != pre_a_ids:
            issues.append(f"areas_changed:{sorted(cur_a_ids)}")
    if "shelters" in cur_tables and "shelters" in snap_rows:
        pre_sh_ids = {r["shelter_id"] for r in snap_rows["shelters"]}
        cur_sh_ids = {r[0] for r in conn.execute("SELECT shelter_id FROM shelters").fetchall()}
        if cur_sh_ids != pre_sh_ids:
            issues.append(f"shelters_changed:{sorted(cur_sh_ids)}")

    return issues


def logical_downgrade_v5_to_v4(db_path: Path) -> Dict[str, Any]:
    """Deterministically downgrade a pristine v5 staging DB back to its exact v4 DDL and data rows.

    Refuses to run if any post-migration business writes or schema drift are detected.
    """
    db_path = db_path.resolve()
    blocked, reason = is_protected_db_path(db_path)
    if blocked:
        raise PermissionError(f"BLOCKED: {reason}. Round 4.4G forbids modifying protected/production DBs.")
    if not db_path.is_file():
        raise FileNotFoundError(f"Target DB not found: {db_path}")

    pre_sha = sha256_file(db_path)
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        has_log = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v5_migration_log'"
        ).fetchone()
        if not has_log:
            raise RuntimeError("No v5_migration_log table found; cannot perform logical downgrade.")
        log_row = conn.execute(
            "SELECT run_id, pre_migration_snapshot_json FROM v5_migration_log "
            "WHERE status = 'APPLIED' ORDER BY applied_at DESC LIMIT 1"
        ).fetchone()
        if not log_row:
            raise RuntimeError("No APPLIED v5 migration snapshot found in v5_migration_log.")

        snap = json.loads(log_row["pre_migration_snapshot_json"])
        table_ddls: Dict[str, str] = snap["table_ddls"]
        index_ddls: List[Dict[str, str]] = snap["index_ddls"]
        rows: Dict[str, List[Dict[str, Any]]] = snap["rows"]

        # SQLite requires changing PRAGMA foreign_keys outside an active transaction
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        write_issues = _detect_post_v5_business_writes(conn, snap, table_ddls)
        if write_issues:
            raise RuntimeError(
                "BLOCKED_NEW_BUSINESS_DATA_DETECTED: Direct logical downgrade refused because post-v5 "
                f"writes or schema changes were detected: {write_issues}. "
                "Safe recovery steps: (1) Take a fresh WAL-safe backup of the current v5 DB immediately; "
                "(2) Export all post-cutover rows/changes for archival or replay; "
                "(3) Do NOT bypass this guard with destructive drops; "
                "(4) Use --mode restore-backup ONLY after confirming post-v5 data has been preserved."
            )

        # Drop v5 views, triggers, indexes, and new tables
        for v in [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='view'").fetchall()]:
            conn.execute(f'DROP VIEW IF EXISTS "{v}"')
        for trg in [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()]:
            conn.execute(f'DROP TRIGGER IF EXISTS "{trg}"')
        for tbl in ("spatial_groups", "deprecated_device_codes", "v5_migration_log"):
            conn.execute(f'DROP TABLE IF EXISTS "{tbl}"')

        # Recreate all original core tables in safe reverse-FK order
        drop_order = [
            "poll_logs",
            "charging_sessions",
            "port_status_history",
            "snapshots",
            "ports",
            "device_identifiers",
            "controllers",
            "shelters",
            "areas",
            "stations",
            "campuses",
            "schema_migrations",
        ]
        for tbl in drop_order:
            if tbl in table_ddls:
                conn.execute(f'DROP TABLE IF EXISTS "{tbl}"')

        create_order = list(reversed(drop_order))
        for tbl in create_order:
            if tbl in table_ddls:
                conn.execute(table_ddls[tbl])
        for tbl in create_order:
            if tbl in rows:
                _insert_rows(conn, tbl, rows[tbl])
        for idx in index_ddls:
            if idx.get("sql"):
                conn.execute(idx["sql"])

        # Verify restored tables and row counts strictly match pre-migration snapshot
        fk_issues = [tuple(x) for x in conn.execute("PRAGMA foreign_key_check").fetchall()]
        ic = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
        if ic != ["ok"] or fk_issues:
            raise RuntimeError(f"Downgrade integrity/FK failure: ic={ic}, fk={fk_issues}")

        counts_after = {}
        for tbl in CORE_SNAPSHOT_TABLES:
            if tbl in table_ddls:
                c = conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
                counts_after[tbl] = c
                if c != snap["row_counts"].get(tbl):
                    raise RuntimeError(f"Row count mismatch after downgrade on {tbl}: {c} != {snap['row_counts'].get(tbl)}")

        conn.execute("COMMIT")
        conn.execute("PRAGMA foreign_keys = ON")
        ver = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    return {
        "mode": "logical-downgrade",
        "status": "ROLLED_BACK_TO_V4_LOGICAL",
        "run_id_rolled_back": log_row["run_id"],
        "db_path": str(db_path),
        "sha256_before_rollback": pre_sha,
        "sha256_after_rollback": sha256_file(db_path),
        "schema_version_after": ver,
        "row_counts_after": counts_after,
        "integrity_check": ["ok"],
        "foreign_key_issues": [],
        "completed_at": utc_now_iso(),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ECNU-Charger Schema v5 rollback script (staging copies only)")
    parser.add_argument("--db", required=True, help="Target isolated staging DB copy")
    parser.add_argument("--mode", choices=("restore-backup", "logical-downgrade"), required=True)
    parser.add_argument("--backup-file", help="Required for --mode restore-backup")
    parser.add_argument("--manifest", help="Optional .manifest.json for backup verification")
    args = parser.parse_args(argv)

    try:
        if args.mode == "restore-backup":
            if not args.backup_file:
                raise ValueError("--backup-file is required when --mode restore-backup")
            res = restore_from_backup(
                db_path=Path(args.db),
                backup_file=Path(args.backup_file),
                manifest_path=Path(args.manifest) if args.manifest else None,
            )
        else:
            res = logical_downgrade_v5_to_v4(Path(args.db))
    except PermissionError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
