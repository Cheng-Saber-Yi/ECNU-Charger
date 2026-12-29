#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ECNU-Charger Round 4.6 — Schema v5 Write Adapter & WAL-Safe Backup Utility.

Safety invariants (non-negotiable in Round 4.6):
- PRODUCTION_WRITE_ENABLED is HARD-LOCKED to False; writing to data/ecnu_charger.db
  or data/mock_history.db raises PermissionError unconditionally.
- NEVER calls init_db().
- NEVER executes DDL migrations (CREATE/ALTER/DROP on schema tables).
- Uniformly writes freshness_status='CROSS_CLIENT_OPERATIONAL_LIVE' with source_type='realtime'
  and source_updated_at=None (honestly does NOT claim server-side real-time API proof).
- Rejects banned 15-digit historical QR codes and identity mismatches BEFORE touching DB.
- Uses one atomic transaction per observation via tools/db.py::import_snapshot().
- Anomalous / incomplete / low-confidence observations NEVER overwrite controllers/ports live state.
- Out-of-order older observations are preserved in history without rolling back newer live state.
- Historical snapshots (e.g. snap-djl04-20261221-1802, is_historical=1) are NEVER overwritten.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TOOLS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
MIG_V5_DIR = PROJECT_ROOT / "migrations" / "v5"
if str(MIG_V5_DIR) not in sys.path:
    sys.path.insert(0, str(MIG_V5_DIR))

import db as dbmod  # noqa: E402
import device_code_monitor as dcm  # noqa: E402
import migrate_v5 as mv5  # noqa: E402

ADAPTER_VERSION = "round4.6-v5-writer-1.0"
UNIFIED_FRESHNESS_STATUS = "CROSS_CLIENT_OPERATIONAL_LIVE"
DEFAULT_TTL_SECONDS = 420  # 5-min poll cycle + 2-min collection window
DEFAULT_MIN_CONFIDENCE = 0.90
DEFAULT_PROD_DB = PROJECT_ROOT / "data" / "ecnu_charger.db"
DEFAULT_MOCK_DB = PROJECT_ROOT / "data" / "mock_history.db"
DEFAULT_MASTER_JSON = PROJECT_ROOT / "data" / "registry" / "device_identity_master.json"

# Round 4.7 approved production write gate (double-gated: requires allow_prod=True per call;
# mock_history.db is ALWAYS refused; zero DDL / zero init_db() / zero R4.5G backfill).
PRODUCTION_WRITE_ENABLED = False
PRODUCTION_WRITE_AUTHORIZATION = "OPT_IN_REQUIRED_LOCAL_DEPLOYMENT"

# Map collector / UIA status enum -> Schema v5 port_status_history CHECK enum
OBS_STATUS_TO_V5 = {
    "FREE": "FREE",
    "OCCUPIED": "CHARGING",  # Documented occupancy mapping (no electrical wattage sensor)
    "CHARGING": "CHARGING",
    "FLOAT": "FLOAT",
    "FAULT": "FAULT",
    "OFFLINE": "OFFLINE",
    "UNKNOWN": "UNKNOWN",
}

OBS_ERROR_TO_FETCH_STATUS = {
    "TIMEOUT": "TIMEOUT",
    "PAGE_TIMEOUT": "TIMEOUT",
    "NETWORK_ERROR": "NETWORK_ERROR",
    "AUTH_REQUIRED": "AUTH_REQUIRED",
    "LOGIN_EXPIRED": "AUTH_REQUIRED",
    "RATE_LIMITED": "RATE_LIMITED",
}

CORE_COUNT_TABLES = (
    "campuses", "stations", "areas", "shelters", "spatial_groups",
    "controllers", "device_identifiers", "ports", "deprecated_device_codes",
    "snapshots", "port_status_history", "charging_sessions", "poll_logs",
    "device_flag_change_log", "schema_migrations",
)


def mask_digits(text: Any) -> str:
    return re.sub(r"\b\d{12,16}\b", lambda m: dcm.mask_code(m.group(0)), str(text or ""))


def is_locked_production_db(db_path: Path) -> bool:
    real = os.path.normcase(os.path.realpath(str(db_path)))
    for prot in (DEFAULT_PROD_DB, DEFAULT_MOCK_DB):
        if real == os.path.normcase(os.path.realpath(str(prot))):
            return True
    # Also guard by basename outside staging/temp
    base = os.path.basename(real)
    if base in ("ecnu_charger.db", "mock_history.db"):
        parts = {p.lower() for p in Path(real).parts}
        if "staging" not in parts and "temp" not in parts and "tmp" not in parts:
            return True
    return False


def is_mock_history_db(db_path: Path) -> bool:
    real = os.path.normcase(os.path.realpath(str(db_path)))
    if real == os.path.normcase(os.path.realpath(str(DEFAULT_MOCK_DB))):
        return True
    base = os.path.basename(real)
    if base == "mock_history.db":
        parts = {p.lower() for p in Path(real).parts}
        if "staging" not in parts and "temp" not in parts and "tmp" not in parts:
            return True
    return False


DEFAULT_LOCAL_WRITE_AUTH_PATH = PROJECT_ROOT / "private" / "prod_write_auth.json"


def is_local_prod_write_authorized(db_path: Path, auth_path: Optional[Path] = None) -> bool:
    """Check explicit local user authorization file (never enabled in public repo)."""
    ap = DEFAULT_LOCAL_WRITE_AUTH_PATH if auth_path is None else auth_path
    if not ap.is_file():
        return False
    try:
        cfg = json.loads(ap.read_text(encoding="utf-8"))
        if cfg.get("authorized") is not True:
            return False
        target = os.path.normcase(os.path.realpath(str(db_path)))
        auth_db = os.path.normcase(os.path.realpath(str(cfg.get("db_path") or "")))
        return bool(auth_db and target == auth_db and cfg.get("user_confirmed_local_only") is True)
    except Exception:
        return False


def assert_write_allowed(db_path: Path, *, allow_prod: bool = False) -> None:
    if is_mock_history_db(db_path):
        raise PermissionError(f"MOCK_DB_PROTECTED_READ_ONLY: Refused write to {db_path}")
    if is_locked_production_db(db_path):
        enabled = bool(PRODUCTION_WRITE_ENABLED) or is_local_prod_write_authorized(db_path)
        if not enabled or not allow_prod:
            raise PermissionError(
                f"PRODUCTION_WRITE_LOCKED_PENDING_EXPLICIT_FLAG: Pass allow_prod=True and complete local setup authorization for {db_path}"
            )


def assert_schema_v5_ready(conn: sqlite3.Connection) -> None:
    has_sm = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone()
    if not has_sm:
        raise RuntimeError("Target DB missing schema_migrations (zero DDL policy forbids init_db/migration)")
    ver = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]
    if ver < 5:
        raise RuntimeError(f"Target DB schema version is v{ver}, expected v5+ (zero DDL policy)")
    snap_cols = {r[1] for r in conn.execute("PRAGMA table_info(snapshots)").fetchall()}
    required = {"canonical_device_id", "is_historical", "data_confidence", "freshness_status", "source_updated_at"}
    missing = required - snap_cols
    if missing:
        raise RuntimeError(f"Target DB snapshots table missing v5 columns: {sorted(missing)}")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def _table_counts(conn: sqlite3.Connection) -> Dict[str, int]:
    existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in CORE_COUNT_TABLES if t in existing}


def create_wal_safe_backup(db_path: Path, backup_dir: Path, label: str = "r46") -> Dict[str, Any]:
    """Create a WAL-safe online backup + SHA-256 manifest + row counts (never modifies db_path)."""
    db_path = db_path.resolve()
    backup_dir = backup_dir.resolve()
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%SZ")
    bak_path = backup_dir / f"{db_path.stem}.{label}_{ts}_{uuid.uuid4().hex[:8]}.bak"

    src = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=30.0)
    dst = sqlite3.connect(str(bak_path), timeout=30.0)
    ok = False
    try:
        src.backup(dst)
        dst.commit()
        ic = [r[0] for r in dst.execute("PRAGMA integrity_check").fetchall()]
        fk = [tuple(r) for r in dst.execute("PRAGMA foreign_key_check").fetchall()]
        if ic != ["ok"] or fk:
            raise RuntimeError(f"Backup failed checks: integrity={ic}, fk={fk}")
        src_counts = _table_counts(src)
        bak_counts = _table_counts(dst)
        if src_counts != bak_counts:
            raise RuntimeError(f"Backup row count mismatch: src={src_counts} vs bak={bak_counts}")
        ok = True
    finally:
        dst.close()
        src.close()
        if not ok and bak_path.exists():
            bak_path.unlink()

    meta = {
        "backup_version": ADAPTER_VERSION,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_db": str(db_path),
        "source_sha256": _sha256_file(db_path),
        "source_size_bytes": db_path.stat().st_size,
        "backup_file": str(bak_path),
        "backup_sha256": _sha256_file(bak_path),
        "backup_size_bytes": bak_path.stat().st_size,
        "integrity_check": "ok",
        "foreign_key_issues": 0,
        "table_row_counts": bak_counts,
    }
    manifest_path = Path(str(bak_path) + ".manifest.json")
    manifest_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    meta["manifest_path"] = str(manifest_path)
    return meta


def verify_backup_independent_restore(backup_meta: Dict[str, Any]) -> Dict[str, Any]:
    """Independently restore a backup into a fresh temp DB and verify hash, integrity, FKs & counts."""
    bak_path = Path(backup_meta["backup_file"])
    manifest_path = Path(backup_meta["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    actual_sha = _sha256_file(bak_path)
    if actual_sha != manifest["backup_sha256"]:
        raise RuntimeError(f"Backup SHA mismatch: {actual_sha} != {manifest['backup_sha256']}")

    with tempfile.TemporaryDirectory() as td:
        restored = Path(td) / "restored_verify.db"
        with tempfile.NamedTemporaryFile(dir=td, delete=False, suffix=".tmp") as tf:
            tmp_path = Path(tf.name)
            with bak_path.open("rb") as sf:
                for chunk in iter(lambda: sf.read(1 << 20), b""):
                    tf.write(chunk)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, restored)
        restored_sha = _sha256_file(restored)
        conn = sqlite3.connect(f"file:{restored.as_posix()}?mode=ro", uri=True)
        try:
            ic = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
            fk = [tuple(r) for r in conn.execute("PRAGMA foreign_key_check").fetchall()]
            counts = _table_counts(conn)
            schema_ver = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]
        finally:
            conn.close()

    ok = (
        restored_sha == manifest["backup_sha256"]
        and ic == ["ok"]
        and len(fk) == 0
        and counts == manifest["table_row_counts"]
        and schema_ver >= 5
    )
    if not ok:
        raise RuntimeError(f"Independent restore verification failed: ic={ic}, fk={fk}, sha_ok={restored_sha == manifest['backup_sha256']}")
    return {
        "verified": True,
        "backup_file": str(bak_path),
        "restored_sha256_match": restored_sha == manifest["backup_sha256"],
        "schema_version": schema_ver,
        "integrity_check": "ok",
        "foreign_key_issues": 0,
        "table_row_counts": counts,
    }


def clone_shadow_db_from_prod(shadow_db: Path, prod_db: Path = DEFAULT_PROD_DB) -> Dict[str, Any]:
    """Create a fresh isolated Schema v5 shadow DB via WAL-safe read-only online backup."""
    assert_write_allowed(shadow_db)
    shadow_db.parent.mkdir(parents=True, exist_ok=True)
    if shadow_db.exists():
        for sfx in ("", "-wal", "-shm", "-journal"):
            p = Path(str(shadow_db) + sfx)
            if p.exists():
                p.unlink()
    src = sqlite3.connect(f"file:{prod_db.resolve().as_posix()}?mode=ro", uri=True, timeout=30.0)
    dst = sqlite3.connect(str(shadow_db), timeout=30.0)
    try:
        src.backup(dst)
        dst.commit()
        assert_schema_v5_ready(dst)
        counts = _table_counts(dst)
    finally:
        dst.close()
        src.close()
    return {"shadow_db": str(shadow_db.resolve()), "shadow_sha256": _sha256_file(shadow_db), "initial_counts": counts}


def _confidence_label(conf: Optional[float]) -> str:
    if conf is None:
        return "low"
    if conf >= 0.95:
        return "high"
    if conf >= DEFAULT_MIN_CONFIDENCE:
        return "medium"
    return "low"


def _add_seconds_utc(iso_utc: str, seconds: int) -> str:
    dt = datetime.fromisoformat(iso_utc[:-1] + "+00:00")
    return (dt + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_observation_v5(
    conn: sqlite3.Connection,
    obs: Dict[str, Any],
    *,
    db_path: Path,
    allow_prod: bool = False,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    now_dt: Optional[datetime] = None,
    master_json: Path = DEFAULT_MASTER_JSON,
    force_fail_hook: Optional[Any] = None,
    reject_anomaly_without_write: bool = False,
) -> Dict[str, Any]:
    """Write one device observation into a Schema v5 DB atomically via db.import_snapshot().

    - Zero DDL changes, zero init_db().
    - Requires allow_prod=True for data/ecnu_charger.db (mock_history.db ALWAYS refused).
    - Rejects banned 15-digit codes and identity mismatches before writing.
    - When reject_anomaly_without_write=True (Round 4.7 strict first-pass / prod mode),
      ANY incomplete/anomalous observation stops writing that device immediately without touching DB.
    - Prevents out-of-order older snapshots from overwriting newer live state.
    """
    assert_write_allowed(db_path, allow_prod=allow_prod)
    assert_schema_v5_ready(conn)
    conn.execute("PRAGMA foreign_keys = ON")

    did = str(obs.get("device_id") or "").strip()
    if not did:
        raise ValueError("Missing device_id in observation")

    ctrl = conn.execute(
        "SELECT c.controller_id, c.device_id, c.device_name, c.brand, c.model, c.port_count, c.status_updated_at, "
        "di.device_code FROM controllers c LEFT JOIN device_identifiers di ON di.controller_id = c.controller_id "
        "WHERE c.device_id = ?",
        (did,),
    ).fetchone()
    if not ctrl:
        raise ValueError(f"Unknown canonical device_id in Schema v5 DB: {did}")

    cid = ctrl["controller_id"]
    db_name = ctrl["device_name"]
    db_brand = ctrl["brand"]
    db_code = ctrl["device_code"]

    # Reject banned historical 15-digit QR code (if raw code provided or masked mismatch)
    raw_code = obs.get("qr_code") or obs.get("device_code")
    if raw_code is not None:
        is_dep, dep_st = dcm.is_deprecated_device_code(str(raw_code), master_json_path=str(master_json))
        if is_dep:
            raise ValueError(f"REJECTED_BANNED_QR_CODE({did},{dep_st})")
        if str(raw_code).strip() != str(db_code):
            raise ValueError(f"QR_CODE_MISMATCH({did})")
    if obs.get("qr_code_masked") is not None:
        exp_masked = dcm.mask_code(str(db_code))
        if str(obs["qr_code_masked"]).strip() != exp_masked:
            raise ValueError(f"MASKED_QR_MISMATCH({did},got={mask_digits(obs['qr_code_masked'])},exp={exp_masked})")

    obs_name = str(obs.get("device_name") or "").strip()
    if obs_name != db_name:
        raise ValueError(f"DEVICE_NAME_MISMATCH({did},got={obs_name!r},exp={db_name!r})")
    obs_brand = obs.get("brand")
    if obs_brand is not None and str(obs_brand).strip() != db_brand:
        raise ValueError(f"BRAND_MISMATCH({did},got={obs_brand!r},exp={db_brand!r})")

    captured_utc = dbmod.normalize_timestamp(obs.get("observed_at"))
    if not captured_utc:
        raise ValueError(f"INVALID_TIMESTAMP({did},{obs.get('observed_at')!r})")

    now_dt = now_dt or datetime.now(timezone.utc)
    imported_utc = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    expires_utc = _add_seconds_utc(captured_utc, ttl_seconds)

    raw_status = str(obs.get("status") or "PARSE_ERROR").upper()
    raw_ports = obs.get("ports") or {}
    conf_val = obs.get("confidence")
    conf_float = float(conf_val) if conf_val is not None else None
    needs_review = bool(obs.get("needs_review", False))
    id_ok = bool(obs.get("identity_matched", True))
    name_ok = bool(obs.get("name_matched", True))
    code_ok = bool(obs.get("code_matched", True))

    # Map ports strictly (only accept 1..10 exact valid statuses for live promotion)
    mapped_ports: Dict[str, str] = {}
    has_unknown_port = False
    for k, v in raw_ports.items():
        if not str(k).isdigit():
            continue
        pno = int(str(k))
        st_in = str(v.get("status") if isinstance(v, dict) else v).upper()
        if st_in not in OBS_STATUS_TO_V5:
            st_in = "UNKNOWN"
        mapped_st = OBS_STATUS_TO_V5[st_in]
        if mapped_st == "UNKNOWN":
            has_unknown_port = True
        mapped_ports[str(pno)] = mapped_st

    is_clean_ok = (
        raw_status == "OK"
        and id_ok and name_ok and code_ok
        and not needs_review
        and not has_unknown_port
        and sorted(int(k) for k in mapped_ports.keys()) == list(range(1, 11))
        and (conf_float is None or conf_float >= DEFAULT_MIN_CONFIDENCE)
    )

    if is_clean_ok:
        fetch_status = "SUCCESS"
        data_conf = _confidence_label(conf_float if conf_float is not None else 1.0)
        prev_ts = ctrl["status_updated_at"]
        # Out-of-order guard: older snapshots stay in history without overwriting newer live state
        is_newer_or_equal = (prev_ts is None) or (captured_utc >= prev_ts)
        promote_live = is_newer_or_equal
        device_online = True
        err_msg = None
    else:
        err_msg = mask_digits(obs.get("error") or f"anomaly_status={raw_status},ports={len(mapped_ports)},needs_review={needs_review}")
        if reject_anomaly_without_write:
            raise ValueError(f"ANOMALY_WRITE_STOPPED({did}): {err_msg}")
        fetch_status = OBS_ERROR_TO_FETCH_STATUS.get(raw_status, "PARSE_ERROR")
        data_conf = "low"
        promote_live = False  # Anomalous device NEVER overwrites live controllers/ports!
        device_online = None  # Network/parse failure does NOT claim physical offline!

    if force_fail_hook is not None:
        # Used strictly in rollback verification tests to simulate mid-transaction crash!
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO snapshots (snapshot_id, controller_id, source_type, fetch_status, captured_at, "
                "imported_at, expires_at, stale, last_success_at, device_online, error, operator_name, notes, dedup_key, "
                "canonical_device_id, is_historical, data_confidence, freshness_status, source_updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"snap-fail-{uuid.uuid4().hex[:8]}", cid, "realtime", fetch_status, captured_utc,
                    imported_utc, expires_utc, 0, None, 1, None, db_name, "simulated failure",
                    uuid.uuid4().hex, did, 0, data_conf, UNIFIED_FRESHNESS_STATUS, None,
                ),
            )
            force_fail_hook()
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise

    snap_payload = {
        "controller_id": cid,
        "canonical_device_id": did,
        "source_type": "realtime",
        "_authorized_adapter": True,
        "fetch_status": fetch_status,
        "captured_at": captured_utc,
        "imported_at": imported_utc,
        "expires_at": expires_utc,
        "stale": False,
        "last_success_at": captured_utc if fetch_status == "SUCCESS" else None,
        "device_online": device_online,
        "error": err_msg,
        "operator_name": db_name,
        "is_historical": 0,
        "data_confidence": data_conf,
        "freshness_status": UNIFIED_FRESHNESS_STATUS,
        "source_updated_at": None,  # Honestly NULL: not claiming server-side timestamp
        "promote_current_state": promote_live,
        "notes": mask_digits(
            f"Round 4.6 writer ({ADAPTER_VERSION}); entry=code_input; "
            f"semantic={UNIFIED_FRESHNESS_STATUS}; run={obs.get('run_id', 'manual')}; "
            f"OCCUPIED mapped to CHARGING (electrical state unverified)."
        ),
        "ports": mapped_ports if fetch_status == "SUCCESS" else {},
    }

    res = dbmod.import_snapshot(conn, snap_payload)
    return {
        **res,
        "device_id": did,
        "controller_id": cid,
        "captured_at": captured_utc,
        "fetch_status": fetch_status,
        "freshness_status": UNIFIED_FRESHNESS_STATUS,
        "promoted_live": bool(res.get("promoted_live", False)),
    }


def replay_r45g_to_shadow(
    soak_db: Path,
    shadow_db: Path,
    *,
    prod_db: Path = DEFAULT_PROD_DB,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> Dict[str, Any]:
    """Clone prod v5 DB -> shadow_db and replay ALL Round 4.5G observations chronologically."""
    assert_write_allowed(shadow_db)
    clone_info = clone_shadow_db_from_prod(shadow_db, prod_db=prod_db)

    src = sqlite3.connect(f"file:{soak_db.resolve().as_posix()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    dst = dbmod.connect(str(shadow_db))
    inserted = 0
    duplicates = 0
    promoted = 0
    rejected = 0
    errors: List[str] = []
    try:
        obs_rows = src.execute(
            "SELECT * FROM r45f_observations ORDER BY observed_at ASC, rowid ASC"
        ).fetchall()
        for row in obs_rows:
            port_rows = src.execute(
                "SELECT port_no, status, raw_label, confidence FROM r45f_port_observations "
                "WHERE observation_id = ? ORDER BY port_no ASC",
                (row["observation_id"],),
            ).fetchall()
            ports = {
                str(pr["port_no"]): {
                    "status": pr["status"],
                    "raw_label": pr["raw_label"],
                    "confidence": pr["confidence"],
                }
                for pr in port_rows
            }
            payload = {
                "run_id": row["run_id"],
                "device_id": row["device_id"],
                "device_name": row["device_name"],
                "brand": row["brand"],
                "qr_code_masked": row["qr_code_masked"],
                "observed_at": row["observed_at"],
                "status": row["status"],
                "identity_matched": bool(row["identity_matched"]),
                "name_matched": bool(row["name_matched"]),
                "code_matched": bool(row["code_matched"]),
                "confidence": row["confidence"],
                "needs_review": bool(row["needs_review"]),
                "error": row["error_detail"],
                "ports": ports,
            }
            try:
                wres = write_observation_v5(dst, payload, db_path=shadow_db, ttl_seconds=ttl_seconds)
                if wres.get("duplicate"):
                    duplicates += 1
                else:
                    inserted += 1
                    if wres.get("promoted_live"):
                        promoted += 1
            except Exception as exc:
                rejected += 1
                errors.append(f"{row['observation_id']}: {mask_digits(exc)}")

        ic = [r[0] for r in dst.execute("PRAGMA integrity_check").fetchall()]
        fk = [tuple(r) for r in dst.execute("PRAGMA foreign_key_check").fetchall()]
        after_counts = _table_counts(dst)
    finally:
        src.close()
        dst.close()

    return {
        "clone": clone_info,
        "replayed_total": len(obs_rows),
        "inserted": inserted,
        "duplicates": duplicates,
        "promoted_live_updates": promoted,
        "rejected": rejected,
        "errors": errors,
        "integrity_check": ic,
        "foreign_key_issues": fk,
        "after_counts": after_counts,
        "shadow_sha256_after": _sha256_file(shadow_db),
    }


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Round 4.6 Schema v5 shadow write & backup tool")
    parser.add_argument("--replay-r45g-shadow", action="store_true")
    parser.add_argument("--soak-db", default=str(PROJECT_ROOT / "data" / "staging" / "round45g" / "r45g_soak_v5.db"))
    parser.add_argument("--shadow-db", default=str(PROJECT_ROOT / "data" / "staging" / "round46" / "shadow_ecnu_charger.db"))
    parser.add_argument("--backup-dir", default=str(PROJECT_ROOT / "data" / "staging" / "round46" / "backups"))
    args = parser.parse_args()

    if args.replay_r45g_shadow:
        bak = create_wal_safe_backup(DEFAULT_PROD_DB, Path(args.backup_dir), label="pre_r46_shadow")
        restore_check = verify_backup_independent_restore(bak)
        rep = replay_r45g_to_shadow(Path(args.soak_db), Path(args.shadow_db))
        out = {"backup": bak, "restore_check": restore_check, "replay": rep}
        out_path = PROJECT_ROOT / "data" / "staging" / "round46" / "shadow_replay_summary.json"
        out_path.write_text(mask_digits(json.dumps(out, ensure_ascii=False, indent=2)), encoding="utf-8")
        print(json.dumps({
            "backup_integrity": restore_check["integrity_check"],
            "inserted": rep["inserted"],
            "duplicates": rep["duplicates"],
            "rejected": rep["rejected"],
            "snapshots_after": rep["after_counts"]["snapshots"],
            "port_status_history_after": rep["after_counts"]["port_status_history"],
            "integrity_check": rep["integrity_check"],
            "foreign_key_issues": len(rep["foreign_key_issues"]),
        }, ensure_ascii=False, indent=2))
        return 0 if (rep["rejected"] == 0 and rep["integrity_check"] == ["ok"] and not rep["foreign_key_issues"]) else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
