#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ECNU-Charger Round 4.5 — Unified Read-Only UIA Observation Pipeline & Promotion Gate.

Architecture (strictly reuses existing verified modules, zero charging/payment controls):
  navigate → real refresh → UIA read → exact identity match → 10-socket status detection
  → refresh evidence verification → freshness classification → save observation
  → 7-gate official snapshot promotion (default OFF; production DB hard-blocked).

Key invariants:
- Never adds 'uia' to snapshots.source_type DDL.
- Never equates UIA tree_read_success with page_reloaded or server_data_verified.
- Identical consecutive frames after verified refresh are classified UNCHANGED_VERIFIED_REFRESH
  (NOT blindly stale); identical frames without refresh evidence are CACHED_OR_UNVERIFIED.
- Banned 15-digit historical QR codes are rejected in Python (masked logs only).
- Low-confidence or conflicting observations go to needs_review / independent observation table
  and NEVER overwrite official snapshots.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TOOLS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import db as dbmod  # noqa: E402
import device_code_monitor as dcm  # noqa: E402
import refresh_freshness as rf  # noqa: E402

PIPELINE_VERSION = "round4.5-uia-pipeline-1.0"
DEFAULT_MASTER_JSON = PROJECT_ROOT / "data" / "registry" / "device_identity_master.json"
DEFAULT_SOCKETS_JSON = PROJECT_ROOT / "data" / "registry" / "socket_identity_master.json"
DEFAULT_TTL_SECONDS = 180
DEFAULT_MIN_CONFIDENCE = 0.90
DEFAULT_MIN_COMPLETE_NODES = 20
DEFAULT_EVIDENCE_WINDOW_S = 600
MAX_FUTURE_SKEW_S = 60

PROTECTED_PROD_BASENAMES = frozenset({"ecnu_charger.db", "mock_history.db"})

# Freshness classes
FC_FRESH_VERIFIED = "FRESH_VERIFIED"
FC_UNCHANGED_VERIFIED_REFRESH = "UNCHANGED_VERIFIED_REFRESH"
FC_PAGE_RELOADED_UNVERIFIED = "PAGE_RELOADED_UNVERIFIED"
FC_CACHED_OR_UNVERIFIED = "CACHED_OR_UNVERIFIED"
FC_STALE_EXPIRED = "STALE_EXPIRED"
FC_REFRESH_FAILED = "REFRESH_FAILED"
FC_TREE_READ_FAILED = "TREE_READ_FAILED"
FC_IDENTITY_CONFLICT = "IDENTITY_CONFLICT"
FC_BANNED_QR_CODE = "BANNED_QR_CODE"
FC_LOW_CONFIDENCE_NEEDS_REVIEW = "LOW_CONFIDENCE_NEEDS_REVIEW"
FC_SAFETY_ABORT = "SAFETY_ABORT_FORBIDDEN_SCREEN"

# Status mapping from UIA observation enum -> official port_status_history CHECK enum
OBS_TO_SNAPSHOT_STATUS = {
    "FREE": "FREE",
    "OCCUPIED": "CHARGING",  # Documented occupancy mapping (electrical state unverified note added)
    "CHARGING": "CHARGING",
    "FAULT": "FAULT",
    "OFFLINE": "OFFLINE",
    "UNKNOWN": "UNKNOWN",
}

OBSERVATION_DDL = """
CREATE TABLE IF NOT EXISTS r45_uia_observations (
    observation_id          TEXT PRIMARY KEY,
    run_id                  TEXT NOT NULL,
    device_id               TEXT NOT NULL,
    controller_id           TEXT NOT NULL,
    device_name             TEXT NOT NULL,
    qr_code_masked          TEXT,
    brand                   TEXT,
    model                   TEXT,
    observed_at             TEXT NOT NULL,
    source_mode             TEXT NOT NULL,
    navigation_ok           INTEGER NOT NULL DEFAULT 0,
    tree_read_success       INTEGER NOT NULL DEFAULT 0,
    page_reloaded           INTEGER NOT NULL DEFAULT 0,
    server_data_verified    INTEGER NOT NULL DEFAULT 0,
    socket_state_changed    INTEGER NOT NULL DEFAULT 0,
    refresh_latency_ms      INTEGER,
    refresh_evidence_json   TEXT,
    source_updated_at       TEXT,
    server_version_token    TEXT,
    canonical_ports_sha256  TEXT,
    freshness_class         TEXT NOT NULL,
    confidence              REAL,
    needs_review            INTEGER NOT NULL DEFAULT 0,
    identity_matched        INTEGER NOT NULL DEFAULT 0,
    sockets_matched         INTEGER NOT NULL DEFAULT 0,
    identity_error          TEXT,
    dedup_key               TEXT NOT NULL UNIQUE,
    promotion_status        TEXT NOT NULL,
    promotion_reason        TEXT,
    promoted_snapshot_id    TEXT,
    created_at              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_r45_obs_dev_time ON r45_uia_observations(device_id, observed_at);

CREATE TABLE IF NOT EXISTS r45_uia_port_observations (
    observation_id      TEXT NOT NULL REFERENCES r45_uia_observations(observation_id),
    socket_id           TEXT NOT NULL,
    device_id           TEXT NOT NULL,
    port_no             INTEGER NOT NULL,
    physical_direction  TEXT NOT NULL,
    raw_label           TEXT,
    status              TEXT NOT NULL,
    confidence          REAL,
    needs_review        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (observation_id, port_no)
);

CREATE TABLE IF NOT EXISTS r45_promotion_audit (
    audit_id              TEXT PRIMARY KEY,
    observation_id        TEXT NOT NULL REFERENCES r45_uia_observations(observation_id),
    device_id             TEXT NOT NULL,
    decision              TEXT NOT NULL CHECK (decision IN ('PROMOTED', 'ELIGIBLE_DRY_RUN', 'DENIED')),
    failed_gates_json     TEXT NOT NULL,
    promoted_snapshot_id  TEXT,
    decided_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS r45_alerts (
    alert_id        TEXT PRIMARY KEY,
    alert_type      TEXT NOT NULL,
    severity        TEXT NOT NULL CHECK (severity IN ('INFO', 'WARN', 'ERROR', 'CRITICAL')),
    device_id       TEXT,
    message_masked  TEXT NOT NULL,
    observation_id  TEXT,
    created_at      TEXT NOT NULL,
    acknowledged    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS r45_runner_checkpoints (
    run_id               TEXT NOT NULL,
    device_id            TEXT NOT NULL,
    status               TEXT NOT NULL,
    attempts             INTEGER NOT NULL DEFAULT 0,
    last_observation_id  TEXT,
    last_error           TEXT,
    updated_at           TEXT NOT NULL,
    PRIMARY KEY (run_id, device_id)
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def scrub_long_digits(text: str) -> str:
    """Mask any 12-16 digit numeric string so logs never leak full QR codes."""
    if not text:
        return ""
    return re.sub(r"\b\d{12,16}\b", lambda m: dcm.mask_code(m.group(0)), str(text))


def is_protected_prod_db(db_path: Path) -> bool:
    base = os.path.basename(os.path.normcase(os.path.realpath(str(db_path))))
    if base in PROTECTED_PROD_BASENAMES:
        lower_parts = {p.lower() for p in Path(os.path.realpath(str(db_path))).parts}
        if "staging" not in lower_parts and "temp" not in lower_parts:
            return True
    return False


def ensure_r45_tables(conn: sqlite3.Connection, db_path: Optional[Path] = None) -> None:
    """Create independent Round 4.5 observation tables (blocked on prod DB)."""
    if db_path and is_protected_prod_db(db_path):
        raise PermissionError(f"REFUSED_R45_TABLES_ON_PROD: {db_path}")
    conn.executescript(OBSERVATION_DDL)
    conn.commit()


def load_authoritative_tasks(
    master_json: Path = DEFAULT_MASTER_JSON,
    sockets_json: Path = DEFAULT_SOCKETS_JSON,
    *,
    expected_device_count: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Load 1..N configured devices and their sockets strictly from registry (zero hardcoded 13)."""
    master = json.loads(master_json.read_text(encoding="utf-8"))
    sockets_doc = json.loads(sockets_json.read_text(encoding="utf-8"))
    devices = master.get("devices", [])
    if not devices:
        raise ValueError("Master registry contains 0 devices; configure at least 1 device first.")
    if expected_device_count is not None and len(devices) != int(expected_device_count):
        raise ValueError(f"Expected {expected_device_count} devices in master registry, got {len(devices)}")

    by_dev: Dict[str, List[Dict[str, Any]]] = {}
    for s in sockets_doc.get("sockets", []):
        by_dev.setdefault(s["device_id"], []).append(s)

    seen_dids: set[str] = set()
    seen_qrs: set[str] = set()
    tasks: List[Dict[str, Any]] = []
    for d in devices:
        did = str(d["device_id"]).strip()
        if did in seen_dids:
            raise ValueError(f"Duplicate device_id in master registry: {did}")
        seen_dids.add(did)
        qr = str(d["qr_code"]).strip()
        if qr in seen_qrs:
            raise ValueError(f"Duplicate qr_code in master registry for {did}")
        seen_qrs.add(qr)
        ok_fmt, fmt_err = dcm.validate_device_code_format(qr, master_json_path=str(master_json))
        if not ok_fmt:
            raise ValueError(f"Authoritative master code rejected for {did}: {fmt_err}")
        expected_ports = int(d.get("port_count") or 10)
        if expected_ports < 1 or expected_ports > 100:
            raise ValueError(f"Invalid port_count ({expected_ports}) for {did}")
        dev_sockets = sorted(by_dev.get(did, []), key=lambda x: int(x["socket_number"]))
        if len(dev_sockets) != expected_ports:
            raise ValueError(f"Expected {expected_ports} sockets for {did}, got {len(dev_sockets)}")
        for idx, s in enumerate(dev_sockets, 1):
            pdir = s.get("physical_direction") or "front_view_right_to_left"
            if int(s["socket_number"]) != idx or pdir not in ("front_view_right_to_left", "front_view_left_to_right"):
                raise ValueError(f"Socket order/direction invalid on {did}: {s}")
        pdir_primary = dev_sockets[0].get("physical_direction") or "front_view_right_to_left"
        explicit_ver = d.get("collection_capability_verified")
        if explicit_ver is False:
            cap_verified = False
        else:
            cap_verified = (
                str(d.get("brand") or "").strip() in ("麦希充", "电精灵")
                and expected_ports == 10
                and bool(re.fullmatch(r"\d{14}", qr))
                and pdir_primary == "front_view_right_to_left"
                and all((s.get("physical_direction") or "front_view_right_to_left") == "front_view_right_to_left" for s in dev_sockets)
            )
        tasks.append({
            "device_id": did,
            "controller_id": d.get("legacy_controller_id") or did,
            "device_name": d["device_name"],
            "brand": d["brand"],
            "model": d.get("model") or "",
            "building": d.get("building") or "",
            "area": d.get("area") or d.get("area_name") or "",
            "spatial_group_id": d["spatial_group_id"],
            "qr_code": qr,
            "qr_code_masked": dcm.mask_code(qr),
            "socket_count": expected_ports,
            "collection_capability_verified": cap_verified,
            "sockets": [
                {
                    "port_no": int(s["socket_number"]),
                    "socket_id": s["socket_id"],
                    "physical_direction": s.get("physical_direction") or "front_view_right_to_left",
                    "physical_order_from_right": int(s["physical_order_from_right"]),
                    "physical_order_from_left": int(s["physical_order_from_left"]),
                }
                for s in dev_sockets
            ],
        })
    return tasks


def _parse_utc(ts: Optional[str]) -> Optional[datetime]:
    norm = dbmod.normalize_timestamp(ts)
    if not norm:
        return None
    return datetime.fromisoformat(norm[:-1] + "+00:00")


def _record_alert(
    conn: sqlite3.Connection,
    alert_type: str,
    severity: str,
    device_id: Optional[str],
    message: str,
    observation_id: Optional[str] = None,
) -> None:
    conn.execute(
        "INSERT INTO r45_alerts (alert_id, alert_type, severity, device_id, message_masked, observation_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            f"alrt-{uuid.uuid4().hex[:10]}",
            alert_type,
            severity,
            device_id,
            scrub_long_digits(message),
            observation_id,
            utc_now_iso(),
        ),
    )


def _get_previous_valid_obs(conn: sqlite3.Connection, device_id: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM r45_uia_observations "
        "WHERE device_id = ? AND identity_matched = 1 AND sockets_matched = 1 AND tree_read_success = 1 "
        "ORDER BY observed_at DESC, created_at DESC LIMIT 1",
        (device_id,),
    ).fetchone()


def verify_device_identity(
    target_task: Dict[str, Any],
    observed: Dict[str, Any],
    master_json: Path = DEFAULT_MASTER_JSON,
) -> Tuple[bool, Optional[str], bool]:
    """Strict exact identity verification (no fuzzy matching, rejects banned QR codes)."""
    obs_code = observed.get("device_code")
    if obs_code is not None:
        is_dep, dep_status = dcm.is_deprecated_device_code(str(obs_code), master_json_path=str(master_json))
        if is_dep:
            return False, f"banned_historical_qr_code:{dcm.mask_code(str(obs_code))}:{dep_status}", True
        ok_fmt, fmt_err = dcm.validate_device_code_format(str(obs_code), master_json_path=str(master_json))
        if not ok_fmt:
            return False, f"invalid_observed_code:{fmt_err}", False
        if str(obs_code) != target_task["qr_code"]:
            return (
                False,
                f"qr_code_mismatch(expected={target_task['qr_code_masked']},observed={dcm.mask_code(str(obs_code))})",
                False,
            )
    else:
        return False, "missing_observed_qr_code", False

    obs_name = str(observed.get("device_name") or "").strip()
    if obs_name != target_task["device_name"]:
        return False, f"device_name_mismatch(expected={target_task['device_name']},observed={obs_name})", False

    obs_brand = observed.get("brand")
    if obs_brand is not None and str(obs_brand).strip() != target_task["brand"]:
        return False, f"brand_mismatch(expected={target_task['brand']},observed={obs_brand})", False

    obs_did = observed.get("device_id")
    if obs_did is not None and str(obs_did).strip() != target_task["device_id"]:
        return False, f"device_id_mismatch(expected={target_task['device_id']},observed={obs_did})", False

    return True, None, False


def detect_and_validate_sockets(
    target_task: Dict[str, Any],
    raw_ports: Any,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
) -> Tuple[bool, List[Dict[str, Any]], float, bool, Optional[str]]:
    """Strictly match 10 sockets (01..10) to authoritative socket_ids & physical direction."""
    if not isinstance(raw_ports, (dict, list)):
        return False, [], 0.0, True, "ports_missing_or_invalid_type"

    parsed: Dict[int, Dict[str, Any]] = {}
    if isinstance(raw_ports, dict):
        for k, v in raw_ports.items():
            if not str(k).strip().isdigit():
                return False, [], 0.0, True, f"non_numeric_port_key:{k}"
            pno = int(str(k).strip())
            if isinstance(v, dict):
                st = str(v.get("status") or "UNKNOWN").upper()
                raw_label = str(v.get("raw_label") or "")
                conf = float(v.get("confidence", 1.0))
            else:
                st = str(v or "UNKNOWN").upper()
                raw_label = ""
                conf = 1.0
            parsed[pno] = {"status": st, "raw_label": raw_label, "confidence": conf}
    else:
        for item in raw_ports:
            if not isinstance(item, dict) or item.get("port_no") is None:
                return False, [], 0.0, True, "port_list_item_missing_port_no"
            pno = int(item["port_no"])
            parsed[pno] = {
                "status": str(item.get("status") or "UNKNOWN").upper(),
                "raw_label": str(item.get("raw_label") or ""),
                "confidence": float(item.get("confidence", 1.0)),
            }

    expected_nos = [s["port_no"] for s in target_task["sockets"]]
    if sorted(parsed.keys()) != expected_nos:
        return False, [], 0.0, True, f"socket_set_mismatch(expected=1..10,got={sorted(parsed.keys())})"

    rows: List[Dict[str, Any]] = []
    min_conf = 1.0
    needs_review = False
    for spec in target_task["sockets"]:
        pno = spec["port_no"]
        p = parsed[pno]
        st = p["status"]
        if st not in ("FREE", "OCCUPIED", "CHARGING", "FAULT", "OFFLINE", "UNKNOWN"):
            st = "UNKNOWN"
        conf = max(0.0, min(1.0, p["confidence"]))
        port_review = (conf < min_confidence) or (st == "UNKNOWN")
        if port_review:
            needs_review = True
        min_conf = min(min_conf, conf)
        rows.append({
            "socket_id": spec["socket_id"],
            "device_id": target_task["device_id"],
            "port_no": pno,
            "physical_direction": spec["physical_direction"],
            "raw_label": p["raw_label"],
            "status": st,
            "confidence": round(conf, 4),
            "needs_review": 1 if port_review else 0,
        })
    return True, rows, round(min_conf, 4), needs_review, None


def evaluate_promotion_gates(
    *,
    identity_matched: bool,
    is_banned: bool,
    identity_error: Optional[str],
    sockets_matched: bool,
    page_reloaded: bool,
    server_data_verified: bool,
    observed_at_str: Optional[str],
    now_dt: datetime,
    ttl_seconds: int,
    confidence: float,
    min_confidence: float,
    needs_review: bool,
) -> Tuple[bool, List[str]]:
    """Enforce all 7 mandatory Round 4.5 promotion gates (fail-closed)."""
    failed: List[str] = []
    if not identity_matched:
        failed.append("GATE_1_IDENTITY_MATCH_FAILED")
    if not sockets_matched:
        failed.append("GATE_2_SOCKETS_NOT_10_OF_10")
    if not (page_reloaded and server_data_verified):
        failed.append("GATE_3_REFRESH_EVIDENCE_INSUFFICIENT")

    obs_dt = _parse_utc(observed_at_str)
    if obs_dt is None:
        failed.append("GATE_4_OBSERVED_AT_INVALID")
        failed.append("GATE_5_FRESHNESS_TTL_UNVERIFIABLE")
    else:
        age_s = (now_dt - obs_dt).total_seconds()
        if age_s < -MAX_FUTURE_SKEW_S:
            failed.append("GATE_4_OBSERVED_AT_IN_FUTURE")
        if age_s > ttl_seconds:
            failed.append(f"GATE_5_EXPIRED_STALE(age={int(age_s)}s>ttl={ttl_seconds}s)")

    if needs_review or confidence < min_confidence:
        failed.append(f"GATE_6_CONFIDENCE_BELOW_THRESHOLD({confidence:.3f}<{min_confidence:.2f})")

    if is_banned or identity_error:
        failed.append("GATE_7_IDENTITY_OR_BANNED_CODE_CONFLICT")

    return (len(failed) == 0), failed


def process_device_observation(
    conn: sqlite3.Connection,
    target_task: Dict[str, Any],
    raw_obs: Dict[str, Any],
    *,
    run_id: str,
    now_dt: Optional[datetime] = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    min_complete_nodes: int = DEFAULT_MIN_COMPLETE_NODES,
    allow_snapshot_write: bool = False,
    target_db_path: Optional[Path] = None,
    master_json: Path = DEFAULT_MASTER_JSON,
) -> Dict[str, Any]:
    """Execute the full 9-stage observation + freshness + promotion pipeline for 1 device."""
    ensure_r45_tables(conn, db_path=target_db_path)
    now_dt = now_dt or datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    obs_at = dbmod.normalize_timestamp(raw_obs.get("observed_at")) or now_iso
    source_mode = str(raw_obs.get("source_mode") or "simulated_uia")

    # Stage 1: Navigation & safety screen gate
    nav_ok = bool(raw_obs.get("navigation_ok", True))
    safety_abort = bool(raw_obs.get("safety_abort", False))

    # Stage 2: Refresh action metadata
    refresh_executed = bool(raw_obs.get("refresh_executed", False))
    page_reloaded = bool(raw_obs.get("page_reloaded", False)) and refresh_executed
    refresh_error = raw_obs.get("refresh_error")
    refresh_latency_ms = raw_obs.get("refresh_latency_ms")
    source_updated_at = dbmod.normalize_timestamp(raw_obs.get("source_updated_at"))
    server_version_token = raw_obs.get("server_version_token")
    f3_verified = bool(raw_obs.get("f3_verified", False))

    # Stage 3: UIA read check (distinct from reload & server update!)
    control_count = int(raw_obs.get("control_count", 0))
    tree_read_ok = bool(raw_obs.get("tree_read_success", False)) and (control_count >= min_complete_nodes)

    # Stage 4: Exact identity match (rejects banned codes)
    id_ok, id_err, is_banned = verify_device_identity(target_task, raw_obs, master_json=master_json)

    # Stage 5: 10-socket detection & mapping
    obs_overall_conf = float(raw_obs.get("confidence", 1.0))
    sock_ok, port_rows, sock_min_conf, sock_review, sock_err = detect_and_validate_sockets(
        target_task, raw_obs.get("ports"), min_confidence=min_confidence
    )
    confidence = round(min(obs_overall_conf, sock_min_conf if sock_ok else 0.0), 4)
    needs_review = bool(raw_obs.get("needs_review", False)) or sock_review or (confidence < min_confidence)

    canonical_sha = None
    if sock_ok:
        norm_for_sha = [
            {"port_label": f"{r['port_no']:02d}", "raw_label": r["raw_label"], "status": "OCCUPIED" if r["status"] == "CHARGING" else r["status"]}
            for r in port_rows
        ]
        canonical_sha = dcm.compute_target_ports_canonical_sha256(
            target_task["device_id"], norm_for_sha, device_name=target_task["device_name"]
        )

    # Stage 6: Refresh evidence verification using existing FreshnessTracker
    prev = _get_previous_valid_obs(conn, target_task["device_id"])
    prev_sha = prev["canonical_ports_sha256"] if prev else None
    prev_src_ts = prev["source_updated_at"] if prev else None
    prev_ver_tok = prev["server_version_token"] if prev else None

    socket_state_changed = bool(canonical_sha and prev_sha and canonical_sha != prev_sha)
    src_ts_advanced = bool(source_updated_at and prev_src_ts and source_updated_at > prev_src_ts)
    ver_tok_changed = bool(server_version_token and prev_ver_tok and server_version_token != prev_ver_tok)
    first_verified_ts = bool(source_updated_at and prev is None and page_reloaded)

    # Crucial rule: tree_read_success NEVER implies server_data_verified!
    server_data_verified = bool(
        page_reloaded and (
            f3_verified
            or src_ts_advanced
            or ver_tok_changed
            or socket_state_changed
            or first_verified_ts
            or bool(raw_obs.get("server_refresh_confirmed", False))
        )
    )

    ft = rf.FreshnessTracker(cycle=1, evidence_window_seconds=DEFAULT_EVIDENCE_WINDOW_S)
    ft.mark_tree_read(tree_read_ok, f"controls={control_count}")
    ft.mark_page_reloaded(page_reloaded, f"refresh_executed={refresh_executed},err={refresh_error}")
    ft.mark_content_change(socket_state_changed)
    ft.mark_server_verified(now_dt.timestamp() if server_data_verified else None, now_epoch=now_dt.timestamp())

    # Stage 7: Honest freshness classification
    obs_dt = _parse_utc(obs_at)
    age_s = (now_dt - obs_dt).total_seconds() if obs_dt else float("inf")
    if safety_abort:
        fclass = FC_SAFETY_ABORT
    elif is_banned:
        fclass = FC_BANNED_QR_CODE
    elif not id_ok:
        fclass = FC_IDENTITY_CONFLICT
    elif not nav_ok or refresh_error or (refresh_executed and not page_reloaded):
        fclass = FC_REFRESH_FAILED
    elif not tree_read_ok:
        fclass = FC_TREE_READ_FAILED
    elif not sock_ok or needs_review:
        fclass = FC_LOW_CONFIDENCE_NEEDS_REVIEW
    elif age_s > ttl_seconds:
        fclass = FC_STALE_EXPIRED
    elif page_reloaded and server_data_verified and socket_state_changed:
        fclass = FC_FRESH_VERIFIED
    elif page_reloaded and server_data_verified and not socket_state_changed:
        # Identical frame AFTER verified refresh is NOT blindly stale!
        fclass = FC_UNCHANGED_VERIFIED_REFRESH
    elif page_reloaded and not server_data_verified:
        fclass = FC_PAGE_RELOADED_UNVERIFIED
    else:
        fclass = FC_CACHED_OR_UNVERIFIED

    refresh_ev_doc = {
        "pipeline_version": PIPELINE_VERSION,
        "freshness_tracker": ft.evaluate(),
        "refresh_executed": refresh_executed,
        "refresh_error": refresh_error,
        "page_reloaded": page_reloaded,
        "source_updated_at": source_updated_at,
        "src_ts_advanced": src_ts_advanced,
        "server_version_token": server_version_token,
        "ver_tok_changed": ver_tok_changed,
        "f3_verified": f3_verified,
        "socket_state_changed": socket_state_changed,
        "previous_sha256": prev_sha,
        "current_sha256": canonical_sha,
        "age_seconds": round(age_s, 1) if obs_dt else None,
        "socket_error": sock_err,
    }

    # Dedup key (never includes plaintext QR code)
    dedup_raw = json.dumps({
        "d": target_task["device_id"],
        "t": obs_at,
        "m": source_mode,
        "p": canonical_sha,
        "r": page_reloaded,
        "v": server_version_token,
        "f": fclass,
    }, sort_keys=True)
    dkey = hashlib.sha256(dedup_raw.encode("utf-8")).hexdigest()

    # Check duplicate observation before inserting
    dup_row = conn.execute(
        "SELECT observation_id, promotion_status FROM r45_uia_observations WHERE dedup_key = ?",
        (dkey,),
    ).fetchone()
    if dup_row:
        return {
            "duplicate": True,
            "observation_id": dup_row[0],
            "device_id": target_task["device_id"],
            "freshness_class": fclass,
            "promotion_status": dup_row[1],
            "promoted_snapshot_id": None,
        }

    # Stage 9a: Evaluate 7-gate promotion decision
    eligible, failed_gates = evaluate_promotion_gates(
        identity_matched=id_ok,
        is_banned=is_banned,
        identity_error=id_err or sock_err,
        sockets_matched=sock_ok,
        page_reloaded=page_reloaded,
        server_data_verified=server_data_verified,
        observed_at_str=obs_at,
        now_dt=now_dt,
        ttl_seconds=ttl_seconds,
        confidence=confidence,
        min_confidence=min_confidence,
        needs_review=needs_review,
    )

    obs_id = f"r45obs-{target_task['device_id']}-{uuid.uuid4().hex[:10]}"
    promoted_sid = None
    if eligible:
        if allow_snapshot_write:
            if target_db_path and is_protected_prod_db(target_db_path):
                raise PermissionError(f"REFUSED_UNAPPROVED_PROD_SNAPSHOT_WRITE: {target_db_path}")
            snap_ports = {str(r["port_no"]): OBS_TO_SNAPSHOT_STATUS[r["status"]] for r in port_rows}
            snap_payload = {
                "controller_id": target_task["controller_id"],
                "canonical_device_id": target_task["device_id"],
                "source_type": "realtime",  # Never mutates snapshots.source_type DDL to add 'uia'!
                "_authorized_adapter": True,
                "fetch_status": "SUCCESS",
                "captured_at": obs_at,
                "imported_at": now_iso,
                "stale": False,
                "last_success_at": obs_at,
                "device_online": True,
                "operator_name": target_task["device_name"],
                "data_confidence": "high" if confidence >= 0.95 else "medium",
                "freshness_status": fclass,
                "source_updated_at": source_updated_at or obs_at,
                "is_historical": 0,
                "promote_current_state": True,
                "notes": (
                    f"Round 4.5 7-gate promoted observation ({obs_id}, mode={source_mode}, "
                    f"confidence={confidence:.3f}); OCCUPIED mapped to CHARGING (electrical state unverified)."
                ),
                "ports": snap_ports,
            }
            sres = dbmod.import_snapshot(conn, snap_payload)
            promoted_sid = sres.get("snapshot_id")
            promo_status = "PROMOTED"
            promo_reason = "ALL_7_GATES_PASSED_PROMOTED_ISOLATED_V5"
        else:
            promo_status = "ELIGIBLE_DRY_RUN"
            promo_reason = "ALL_7_GATES_PASSED_DRY_RUN_NO_SNAPSHOT_WRITE"
    else:
        promo_status = "DENIED"
        promo_reason = ";".join(failed_gates)

    # Stage 8: Persist observation, port rows, promotion audit & alerts atomically
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO r45_uia_observations ("
            " observation_id, run_id, device_id, controller_id, device_name, qr_code_masked, brand, model,"
            " observed_at, source_mode, navigation_ok, tree_read_success, page_reloaded, server_data_verified,"
            " socket_state_changed, refresh_latency_ms, refresh_evidence_json, source_updated_at, server_version_token,"
            " canonical_ports_sha256, freshness_class, confidence, needs_review, identity_matched, sockets_matched,"
            " identity_error, dedup_key, promotion_status, promotion_reason, promoted_snapshot_id, created_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                obs_id, run_id, target_task["device_id"], target_task["controller_id"], target_task["device_name"],
                target_task["qr_code_masked"], target_task["brand"], target_task["model"],
                obs_at, source_mode, 1 if nav_ok else 0, 1 if tree_read_ok else 0,
                1 if page_reloaded else 0, 1 if server_data_verified else 0,
                1 if socket_state_changed else 0, refresh_latency_ms,
                json.dumps(refresh_ev_doc, ensure_ascii=False), source_updated_at, server_version_token,
                canonical_sha, fclass, confidence, 1 if needs_review else 0,
                1 if id_ok else 0, 1 if sock_ok else 0, scrub_long_digits(id_err or sock_err or ""),
                dkey, promo_status, promo_reason, promoted_sid, now_iso,
            ),
        )
        for r in port_rows:
            conn.execute(
                "INSERT INTO r45_uia_port_observations "
                "(observation_id, socket_id, device_id, port_no, physical_direction, raw_label, status, confidence, needs_review) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    obs_id, r["socket_id"], r["device_id"], r["port_no"], r["physical_direction"],
                    r["raw_label"], r["status"], r["confidence"], r["needs_review"],
                ),
            )
        conn.execute(
            "INSERT INTO r45_promotion_audit "
            "(audit_id, observation_id, device_id, decision, failed_gates_json, promoted_snapshot_id, decided_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                f"pa-{uuid.uuid4().hex[:10]}", obs_id, target_task["device_id"],
                promo_status, json.dumps(failed_gates, ensure_ascii=False), promoted_sid, now_iso,
            ),
        )
        # Alerts
        if fclass == FC_SAFETY_ABORT:
            _record_alert(conn, "SAFETY_ABORT", "CRITICAL", target_task["device_id"], "Forbidden screen detected; halted safely", obs_id)
        elif fclass == FC_BANNED_QR_CODE:
            _record_alert(conn, "BANNED_QR_CODE", "CRITICAL", target_task["device_id"], id_err or "banned code", obs_id)
        elif fclass == FC_IDENTITY_CONFLICT:
            _record_alert(conn, "IDENTITY_CONFLICT", "ERROR", target_task["device_id"], id_err or "identity conflict", obs_id)
        elif fclass == FC_REFRESH_FAILED:
            _record_alert(conn, "REFRESH_FAILED", "WARN", target_task["device_id"], f"Refresh failed: {refresh_error}", obs_id)
        elif fclass == FC_STALE_EXPIRED:
            _record_alert(conn, "STALE_DATA", "WARN", target_task["device_id"], f"Observation expired age={int(age_s)}s", obs_id)
        elif fclass == FC_LOW_CONFIDENCE_NEEDS_REVIEW:
            _record_alert(conn, "LOW_CONFIDENCE_NEEDS_REVIEW", "WARN", target_task["device_id"], f"conf={confidence:.3f} err={sock_err}", obs_id)
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise

    return {
        "duplicate": False,
        "observation_id": obs_id,
        "device_id": target_task["device_id"],
        "controller_id": target_task["controller_id"],
        "device_name": target_task["device_name"],
        "qr_code_masked": target_task["qr_code_masked"],
        "freshness_class": fclass,
        "tree_read_success": tree_read_ok,
        "page_reloaded": page_reloaded,
        "server_data_verified": server_data_verified,
        "socket_state_changed": socket_state_changed,
        "confidence": confidence,
        "needs_review": needs_review,
        "identity_matched": id_ok,
        "sockets_matched": sock_ok,
        "promotion_status": promo_status,
        "failed_gates": failed_gates,
        "promoted_snapshot_id": promoted_sid,
    }
