#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Strict allowlist schema builder & egress leak guard for the Campus Public Dashboard.

Security contract:
- Opens SQLite databases strictly read-only (`?mode=ro` + `PRAGMA query_only = ON`).
- Never selects or emits real device codes, masked codes, QR codes, internal IDs,
  credentials, private keys, file paths, DB filenames, PIDs, raw logs, screenshots,
  or raw error strings.
- Expired, offline, low-confidence, failed, or missing snapshots NEVER count toward
  `confirmed_free` and are honestly tagged as unconfirmed/stale.
- Runs an explicit allowlist rebuild + recursive egress leak scan before returning.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

PUBLIC_SCHEMA_VERSION = "public-v1"
DEFAULT_STALE_TTL_SECONDS = 420
DEFAULT_UI_REFRESH_SECONDS = 30
DEFAULT_COLLECTION_INTERVAL_SECONDS = 300

PUBLIC_DISCLAIMER = (
    "本项目为个人开发的非官方校园便民工具，数据来源于麦希充小程序状态展示，"
    "仅供参考，实际情况以现场为准。"
)

ALLOWED_PORT_STATUSES = frozenset({"FREE", "OCCUPIED", "FAULT", "UNKNOWN"})
ALLOWED_DATA_STATES = frozenset(
    {"FRESH", "STALE", "OFFLINE", "FETCH_ERROR", "LOW_CONFIDENCE", "NO_DATA"}
)
ALLOWED_COLLECTOR_STATES = frozenset({"MONITORING", "STOPPED", "PAUSED", "ERROR", "UNKNOWN"})
ALLOWED_FRESHNESS_SUMMARY = frozenset({"LIVE", "PARTIAL_STALE", "STALE", "NO_DATA", "ERROR"})

PORT_STATUS_LABELS = {
    "FREE": "空闲",
    "OCCUPIED": "占用",
    "FAULT": "故障",
    "UNKNOWN": "未知",
}

DATA_STATE_LABELS = {
    "FRESH": "实时有效",
    "STALE": "已过期",
    "OFFLINE": "设备离线",
    "FETCH_ERROR": "采集失败",
    "LOW_CONFIDENCE": "状态待确认",
    "NO_DATA": "暂无采集",
}

COLLECTOR_STATE_LABELS = {
    "MONITORING": "正常监测中",
    "STOPPED": "采集已停止",
    "PAUSED": "采集已暂停",
    "ERROR": "采集异常",
    "UNKNOWN": "采集状态未知",
}

# Strictly forbidden key names anywhere inside a public JSON payload.
_FORBIDDEN_KEYS = frozenset(
    {
        "device_code",
        "qr_code",
        "qr_code_masked",
        "qrcode",
        "controller_id",
        "legacy_controller_id",
        "device_id",
        "canonical_device_id",
        "socket_id",
        "identifier_id",
        "qr_internal_id",
        "password",
        "passcode",
        "password_hash",
        "salt_b64",
        "hash_b64",
        "secret",
        "token",
        "cookie",
        "sid",
        "session_id",
        "username",
        "auth_config",
        "auth_config_path",
        "tls_key",
        "ca_key",
        "private_key",
        "server_key",
        "cert_path",
        "key_path",
        "db_name",
        "db_path",
        "project_root",
        "file_path",
        "filepath",
        "pid",
        "pid_alive",
        "pids",
        "command",
        "cmdline",
        "command_line",
        "raw_uia",
        "screenshot",
        "screenshots",
        "operator_name",
        "dedup_key",
        "snapshot_id",
        "last_run_id",
        "last_error",
        "error_detail",
        "traceback",
        "stack",
        "ip_address",
        "wlan_ipv4",
        "allow_ips",
        "allow_client_ips",
        "allow_client_cidrs",
        "remote_addr",
        "notes",
        "manufacturer",
        "model",
        "platform",
        "community",
    }
)

_FORBIDDEN_VALUE_PATTERNS = (
    re.compile(r"(?<!\d)\d{12,18}(?!\d)"),  # 12-18 digit real/fake charger codes
    re.compile(r"[A-Za-z]:\\"),              # Windows absolute path
    re.compile(r"(?:^|[\s\"'])/(?:Users|home|etc|var|opt|root)/"),
    re.compile(r"BEGIN\s+[A-Z ]*PRIVATE\s+KEY", re.I),
    re.compile(r"(?:ecnu_charger\.db|mock_history\.db|auth_config\.json|monitor_config\.json|ecnu_local_ca\.key|server\.key)", re.I),
    re.compile(r"r47_scheduler\.log|r47_alerts\.jsonl|r47_collector_status\.json|device_identity_master|socket_identity_master|device_code_registry", re.I),
    re.compile(r"private[\\/]", re.I),
    re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"),  # IPv4 addresses must never leak in public payload
)


class PublicDataSanitizationError(RuntimeError):
    """Raised when egress validation detects a disallowed key or sensitive value."""


class PublicDataUnavailableError(RuntimeError):
    """Raised when the read-only data source cannot be opened or queried safely."""


def _parse_iso_utc(ts: Any) -> Optional[_dt.datetime]:
    if not ts or not isinstance(ts, str):
        return None
    try:
        s = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
        dt = _dt.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return dt.astimezone(_dt.timezone.utc)
    except (ValueError, TypeError):
        return None


def _fmt_iso_utc(dt: Optional[_dt.datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise PublicDataUnavailableError("db_missing")
    uri = "file:" + quote(db_path.resolve().as_posix(), safe="/:") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=3.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA busy_timeout = 3000")
    return conn


def _map_port_status(raw_status: Any) -> str:
    s = str(raw_status or "").upper()
    if s == "FREE":
        return "FREE"
    if s in ("CHARGING", "FLOAT", "OCCUPIED"):
        return "OCCUPIED"
    if s == "FAULT":
        return "FAULT"
    return "UNKNOWN"


def _is_pid_alive(pid: Any) -> bool:
    try:
        pid_i = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_i <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, pid_i)
            if not h:
                return False
            try:
                code = ctypes.c_ulong()
                if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return False
                return code.value == 259
            finally:
                k32.CloseHandle(h)
        except Exception:
            return False
    try:
        os.kill(pid_i, 0)
        return True
    except OSError:
        return False


def _read_sanitized_collector_state(
    status_path: Optional[Path],
    now_utc: _dt.datetime,
    interval_default: int = DEFAULT_COLLECTION_INTERVAL_SECONDS,
) -> Dict[str, Any]:
    """Read only safe high-level collector lifecycle fields (never PIDs, paths, or errors)."""
    if status_path is None or not status_path.is_file():
        return {
            "state": "STOPPED",
            "label": COLLECTOR_STATE_LABELS["STOPPED"],
            "last_success_at": None,
            "interval_seconds": int(interval_default),
        }
    try:
        raw = json.loads(status_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("not_object")
    except Exception:
        return {
            "state": "ERROR",
            "label": COLLECTOR_STATE_LABELS["ERROR"],
            "last_success_at": None,
            "interval_seconds": int(interval_default),
        }

    alive = _is_pid_alive(raw.get("pid"))
    raw_state = str(raw.get("state") or "STOPPED").upper()
    try:
        interval_s = max(60, min(3600, int(float(raw.get("interval_s") or interval_default))))
    except (TypeError, ValueError):
        interval_s = int(interval_default)

    upd_dt = _parse_iso_utc(raw.get("updated_at"))
    hb_age_s = int((now_utc - upd_dt).total_seconds()) if upd_dt else None
    hb_stale = (hb_age_s is None) or (hb_age_s > max(480, interval_s + 240)) or (hb_age_s < -60)

    if not alive or raw_state == "STOPPED":
        state = "STOPPED"
    elif raw_state == "PAUSED":
        state = "PAUSED"
    elif raw_state in ("ERROR", "HALTED"):
        state = "ERROR"
    elif hb_stale:
        state = "ERROR"
    elif raw_state in ("RUNNING", "MONITORING", "STARTING"):
        state = "MONITORING"
    else:
        state = "UNKNOWN"

    last_ok_dt = _parse_iso_utc(raw.get("last_success_at"))
    return {
        "state": state,
        "label": COLLECTOR_STATE_LABELS[state],
        "last_success_at": _fmt_iso_utc(last_ok_dt),
        "interval_seconds": interval_s,
    }


def _evaluate_freshness(
    latest_any_snap: Optional[sqlite3.Row],
    latest_ok_live: Optional[sqlite3.Row],
    runtime_status: str,
    confirm_status: str,
    now_utc: _dt.datetime,
    stale_ttl_seconds: int,
) -> Tuple[str, bool, Optional[str], Optional[int]]:
    """Determine (data_state, is_stale, captured_at_iso, age_seconds)."""
    cap_src = latest_ok_live if latest_ok_live is not None else latest_any_snap
    cap_dt = _parse_iso_utc(cap_src["captured_at"]) if cap_src is not None else None
    cap_iso = _fmt_iso_utc(cap_dt)

    age_s: Optional[int] = None
    if cap_dt is not None:
        raw_age = int((now_utc - cap_dt).total_seconds())
        if raw_age < -60:
            # Future clock skew — treat as untrusted/stale rather than negative age.
            return "STALE", True, cap_iso, None
        age_s = max(0, raw_age)

    if str(runtime_status or "").upper() == "OFFLINE":
        return "OFFLINE", True, cap_iso, age_s
    if latest_any_snap is not None and latest_any_snap["device_online"] == 0:
        return "OFFLINE", True, cap_iso, age_s
    if latest_any_snap is None:
        return "NO_DATA", True, None, None
    if str(latest_any_snap["fetch_status"] or "").upper() != "SUCCESS":
        return "FETCH_ERROR", True, cap_iso, age_s
    if latest_ok_live is None:
        return "NO_DATA", True, cap_iso, age_s
    if str(latest_ok_live["data_confidence"] or "").lower() == "low":
        return "LOW_CONFIDENCE", True, cap_iso, age_s
    if str(confirm_status or "").lower() == "duplicate_suspect":
        return "LOW_CONFIDENCE", True, cap_iso, age_s

    exp_dt = _parse_iso_utc(latest_ok_live["expires_at"])
    if exp_dt is not None:
        if now_utc > exp_dt:
            return "STALE", True, cap_iso, age_s
    if age_s is None or age_s > stale_ttl_seconds:
        return "STALE", True, cap_iso, age_s
    return "FRESH", False, cap_iso, age_s


def _empty_counts(total: int = 0) -> Dict[str, int]:
    return {
        "total_sockets": int(total),
        "confirmed_free": 0,
        "confirmed_occupied": 0,
        "confirmed_fault": 0,
        "confirmed_unknown": 0,
        "unconfirmed_sockets": int(total),
    }


def _zone_key_for_area(area_id: str, custom_map: Optional[Dict[str, str]] = None) -> str:
    if area_id == "area_xinxilou":
        return "info_north"
    if area_id == "area_tushuguan":
        return "library_east"
    if custom_map is not None:
        if area_id not in custom_map:
            custom_map[area_id] = f"zone-{len(custom_map) + 1:02d}"
        return custom_map[area_id]
    return "other"


def _assert_no_leaks(obj: Any, path: str = "$") -> None:
    """Recursively verify zero forbidden keys or sensitive string patterns exist."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k)
            if ks.lower() in _FORBIDDEN_KEYS:
                raise PublicDataSanitizationError(f"forbidden_key:{path}.{ks}")
            _assert_no_leaks(v, f"{path}.{ks}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_leaks(item, f"{path}[{idx}]")
    elif isinstance(obj, str):
        for pat in _FORBIDDEN_VALUE_PATTERNS:
            if pat.search(obj):
                raise PublicDataSanitizationError(f"forbidden_value:{path}")


def sanitize_public_payload(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Rebuild payload strictly from the public allowlist schema and run leak scan."""
    if not isinstance(raw, dict):
        raise PublicDataSanitizationError("payload_not_dict")

    def _clean_counts(c: Dict[str, Any]) -> Dict[str, int]:
        return {
            "total_sockets": max(0, int(c.get("total_sockets") or 0)),
            "confirmed_free": max(0, int(c.get("confirmed_free") or 0)),
            "confirmed_occupied": max(0, int(c.get("confirmed_occupied") or 0)),
            "confirmed_fault": max(0, int(c.get("confirmed_fault") or 0)),
            "confirmed_unknown": max(0, int(c.get("confirmed_unknown") or 0)),
            "unconfirmed_sockets": max(0, int(c.get("unconfirmed_sockets") or 0)),
        }

    def _clean_port(p: Dict[str, Any]) -> Dict[str, Any]:
        st = str(p.get("status") or "UNKNOWN").upper()
        if st not in ALLOWED_PORT_STATUSES:
            st = "UNKNOWN"
        is_stale = bool(p.get("is_stale", True))
        if is_stale:
            st = "UNKNOWN"
        pno = max(1, min(100, int(p.get("port_no") or 1)))
        return {
            "port_no": pno,
            "status": st,
            "status_label": PORT_STATUS_LABELS[st],
            "is_stale": is_stale,
        }

    def _clean_device(d: Dict[str, Any]) -> Dict[str, Any]:
        ds = str(d.get("data_state") or "NO_DATA").upper()
        if ds not in ALLOWED_DATA_STATES:
            ds = "NO_DATA"
        is_stale = bool(d.get("is_stale", True)) or (ds != "FRESH")
        pdir = str(d.get("socket_direction_rule") or "front_view_right_to_left")
        if pdir not in ("front_view_right_to_left", "front_view_left_to_right"):
            pdir = "front_view_right_to_left"
        ports = [_clean_port(p) for p in (d.get("ports") or [])]
        # Respect device's confirmed front-view display ordering
        ports.sort(key=lambda x: x["port_no"], reverse=(pdir == "front_view_right_to_left"))
        c_free = c_occ = c_flt = c_unk = unconf = 0
        for p in ports:
            if p["is_stale"] or is_stale:
                unconf += 1
            elif p["status"] == "FREE":
                c_free += 1
            elif p["status"] == "OCCUPIED":
                c_occ += 1
            elif p["status"] == "FAULT":
                c_flt += 1
            else:
                c_unk += 1
        out_dev: Dict[str, Any] = {
            "device_key": str(d.get("device_key") or ""),
            "display_name": str(d.get("display_name") or "未命名设备")[:64],
            "physical_order_from_left": (
                int(d["physical_order_from_left"])
                if d.get("physical_order_from_left") is not None
                else None
            ),
            "physical_order_from_right": (
                int(d["physical_order_from_right"])
                if d.get("physical_order_from_right") is not None
                else None
            ),
            "socket_direction_rule": pdir,
            "data_state": ds,
            "data_state_label": DATA_STATE_LABELS[ds],
            "is_stale": is_stale,
            "last_captured_at": _fmt_iso_utc(_parse_iso_utc(d.get("last_captured_at"))),
            "age_seconds": (
                max(0, int(d["age_seconds"]))
                if d.get("age_seconds") is not None
                else None
            ),
            "counts": {
                "total_sockets": len(ports),
                "confirmed_free": c_free,
                "confirmed_occupied": c_occ,
                "confirmed_fault": c_flt,
                "confirmed_unknown": c_unk,
                "unconfirmed_sockets": unconf,
            },
            "ports": ports,
        }
        return out_dev

    zones_out: List[Dict[str, Any]] = []
    tot_devices = fresh_devices = stale_devices = offline_devices = error_devices = 0
    grand = _empty_counts(0)

    for z in raw.get("zones") or []:
        groups_out: List[Dict[str, Any]] = []
        z_counts = _empty_counts(0)
        z_devs = z_fresh = z_stale = 0
        for g in z.get("groups") or []:
            devs_clean = [_clean_device(d) for d in (g.get("devices") or [])]
            g_counts = _empty_counts(0)
            for dv in devs_clean:
                z_devs += 1
                tot_devices += 1
                if dv["is_stale"]:
                    z_stale += 1
                    stale_devices += 1
                    if dv["data_state"] == "OFFLINE":
                        offline_devices += 1
                    elif dv["data_state"] == "FETCH_ERROR":
                        error_devices += 1
                else:
                    z_fresh += 1
                    fresh_devices += 1
                for k in g_counts:
                    g_counts[k] += dv["counts"][k]
                    z_counts[k] += dv["counts"][k]
                    grand[k] += dv["counts"][k]
            groups_out.append(
                {
                    "group_key": str(g.get("group_key") or ""),
                    "group_label": str(g.get("group_label") or "")[:64],
                    "left_to_right_confirmed": bool(g.get("left_to_right_confirmed", False)),
                    "direction_note": str(g.get("direction_note") or "")[:120],
                    "counts": _clean_counts(g_counts),
                    "devices": devs_clean,
                }
            )
        zones_out.append(
            {
                "zone_key": str(z.get("zone_key") or "other"),
                "zone_name": str(z.get("zone_name") or "")[:64],
                "layout_note": str(z.get("layout_note") or "")[:160],
                "total_devices": z_devs,
                "fresh_devices": z_fresh,
                "stale_devices": z_stale,
                "counts": _clean_counts(z_counts),
                "groups": groups_out,
            }
        )

    col_raw = raw.get("collector") or {}
    c_state = str(col_raw.get("state") or "UNKNOWN").upper()
    if c_state not in ALLOWED_COLLECTOR_STATES:
        c_state = "UNKNOWN"

    if tot_devices == 0:
        freshness_sum = "NO_DATA"
    elif fresh_devices == tot_devices:
        freshness_sum = "LIVE"
    elif fresh_devices > 0:
        freshness_sum = "PARTIAL_STALE"
    else:
        freshness_sum = "STALE"

    raw_fs = str(raw.get("data_freshness") or freshness_sum).upper()
    if raw_fs in ("NO_DATA", "ERROR"):
        freshness_sum = raw_fs
    elif raw_fs not in ALLOWED_FRESHNESS_SUMMARY:
        raw_fs = freshness_sum

    clean = {
        "schema_version": PUBLIC_SCHEMA_VERSION,
        "is_demo": bool(raw.get("is_demo", False)),
        "server_now": _fmt_iso_utc(_parse_iso_utc(raw.get("server_now"))) or _fmt_iso_utc(_dt.datetime.now(_dt.timezone.utc)),
        "latest_captured_at": _fmt_iso_utc(_parse_iso_utc(raw.get("latest_captured_at"))),
        "data_age_seconds": (
            max(0, int(raw["data_age_seconds"]))
            if raw.get("data_age_seconds") is not None
            else None
        ),
        "data_freshness": freshness_sum,
        "stale_ttl_seconds": max(60, min(3600, int(raw.get("stale_ttl_seconds") or DEFAULT_STALE_TTL_SECONDS))),
        "ui_refresh_seconds": max(10, min(300, int(raw.get("ui_refresh_seconds") or DEFAULT_UI_REFRESH_SECONDS))),
        "collection_interval_seconds": max(60, min(3600, int(raw.get("collection_interval_seconds") or DEFAULT_COLLECTION_INTERVAL_SECONDS))),
        "socket_direction_rule": "front_view_right_to_left",
        "socket_direction_note": "正面面向设备从左至右为 10 → 01（物理右 → 左为 01 → 10）",
        "collector": {
            "state": c_state,
            "label": COLLECTOR_STATE_LABELS[c_state],
            "last_success_at": _fmt_iso_utc(_parse_iso_utc(col_raw.get("last_success_at"))),
            "interval_seconds": max(60, min(3600, int(col_raw.get("interval_seconds") or DEFAULT_COLLECTION_INTERVAL_SECONDS))),
        },
        "summary": {
            "total_devices": tot_devices,
            "fresh_devices": fresh_devices,
            "stale_devices": stale_devices,
            "offline_devices": offline_devices,
            "error_devices": error_devices,
            "total_sockets": grand["total_sockets"],
            "confirmed_free": grand["confirmed_free"],
            "confirmed_occupied": grand["confirmed_occupied"],
            "confirmed_fault": grand["confirmed_fault"],
            "confirmed_unknown": grand["confirmed_unknown"],
            "unconfirmed_sockets": grand["unconfirmed_sockets"],
            "devices_with_free": sum(
                1
                for z in zones_out
                for g in z["groups"]
                for d in g["devices"]
                if (not d["is_stale"]) and d["counts"]["confirmed_free"] > 0
            ),
        },
        "zones": zones_out,
        "disclaimer": PUBLIC_DISCLAIMER,
    }

    _assert_no_leaks(clean)
    return clean


def build_public_status_from_db(
    db_path: Path,
    collector_status_path: Optional[Path] = None,
    *,
    now_utc: Optional[_dt.datetime] = None,
    stale_ttl_seconds: int = DEFAULT_STALE_TTL_SECONDS,
    ui_refresh_seconds: int = DEFAULT_UI_REFRESH_SECONDS,
    collection_interval_seconds: int = DEFAULT_COLLECTION_INTERVAL_SECONDS,
) -> Dict[str, Any]:
    """Read Schema v5 DB strictly read-only and build sanitized public status."""
    now_dt = now_utc or _dt.datetime.now(_dt.timezone.utc)
    try:
        conn = _connect_ro(db_path)
    except PublicDataUnavailableError:
        raise
    except sqlite3.Error as exc:
        raise PublicDataUnavailableError("db_open_failed") from exc

    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        required = {"spatial_groups", "controllers", "ports", "snapshots"}
        if not required.issubset(tables):
            raise PublicDataUnavailableError("schema_v5_missing")

        area_names: Dict[str, str] = {}
        if "areas" in tables:
            for ar in conn.execute("SELECT area_id, name FROM areas").fetchall():
                area_names[str(ar["area_id"])] = str(ar["name"] or ar["area_id"])
        groups_rows = conn.execute(
            "SELECT group_id, area_id, group_label, ordered_device_ids_json, "
            "intra_group_direction FROM spatial_groups ORDER BY group_id"
        ).fetchall()
        # Deliberately never SELECT device_code, qr_internal_id, operator_name, notes, error.
        ctrl_rows = conn.execute(
            "SELECT controller_id, device_id, device_name, area_id, spatial_group_id, "
            "intra_group_order, physical_order_from_left, physical_order_from_right, "
            "physical_direction, runtime_status, confirm_status "
            "FROM controllers ORDER BY spatial_group_id, intra_group_order, controller_id"
        ).fetchall()

        is_demo_db = db_path.name.lower().startswith("demo")
        if not is_demo_db and ctrl_rows:
            demo_snap = conn.execute(
                "SELECT 1 FROM snapshots WHERE freshness_status = 'DEMO_SIMULATION' LIMIT 1"
            ).fetchone()
            if demo_snap is not None:
                is_demo_db = True

        latest_capture_dt: Optional[_dt.datetime] = None
        dev_by_internal_id: Dict[str, Dict[str, Any]] = {}
        dev_area_by_internal_id: Dict[str, str] = {}
        seq_idx = 0

        for c in ctrl_rows:
            seq_idx += 1
            cid = c["controller_id"]
            did = c["device_id"] or cid
            latest_any_snap = conn.execute(
                "SELECT fetch_status, captured_at, expires_at, device_online, "
                "data_confidence, is_historical "
                "FROM snapshots WHERE controller_id = ? "
                "ORDER BY captured_at DESC, rowid DESC LIMIT 1",
                (cid,),
            ).fetchone()
            latest_ok_live = conn.execute(
                "SELECT fetch_status, captured_at, expires_at, device_online, "
                "data_confidence, is_historical "
                "FROM snapshots WHERE controller_id = ? AND fetch_status = 'SUCCESS' "
                "AND is_historical = 0 ORDER BY captured_at DESC, rowid DESC LIMIT 1",
                (cid,),
            ).fetchone()
            port_rows = conn.execute(
                "SELECT port_no, current_status FROM ports "
                "WHERE controller_id = ? ORDER BY port_no ASC",
                (cid,),
            ).fetchall()

            data_state, is_stale, cap_iso, age_s = _evaluate_freshness(
                latest_any_snap,
                latest_ok_live,
                c["runtime_status"],
                c["confirm_status"],
                now_dt,
                stale_ttl_seconds,
            )
            cap_dt = _parse_iso_utc(cap_iso)
            if cap_dt is not None and (latest_capture_dt is None or cap_dt > latest_capture_dt):
                latest_capture_dt = cap_dt

            ports_out: List[Dict[str, Any]] = []
            for pr in port_rows:
                mapped = "UNKNOWN" if is_stale else _map_port_status(pr["current_status"])
                ports_out.append(
                    {
                        "port_no": int(pr["port_no"]),
                        "status": mapped,
                        "is_stale": is_stale,
                    }
                )

            dev_by_internal_id[did] = {
                "device_key": f"d-{seq_idx:02d}",
                "display_name": c["device_name"] or f"设备 {seq_idx:02d}",
                "physical_order_from_left": c["physical_order_from_left"],
                "physical_order_from_right": c["physical_order_from_right"],
                "socket_direction_rule": c["physical_direction"] or "front_view_right_to_left",
                "data_state": data_state,
                "is_stale": is_stale,
                "last_captured_at": cap_iso,
                "age_seconds": age_s,
                "ports": ports_out,
            }
            dev_area_by_internal_id[did] = c["area_id"] or "other"

        placed_ids: set[str] = set()
        custom_zone_map: Dict[str, str] = {}
        zones_map: Dict[str, Dict[str, Any]] = {}

        def _ensure_zone(area_id: str) -> str:
            zkey = _zone_key_for_area(area_id, custom_zone_map)
            if zkey not in zones_map:
                if zkey == "info_north":
                    zname = "示例A区（虚构演示）" if is_demo_db else (area_names.get(area_id) or "信息楼北侧")
                    lnote = "正面面向设备按已确认左 → 右顺序展示"
                elif zkey == "library_east":
                    zname = "示例B区（虚构演示）" if is_demo_db else (area_names.get(area_id) or "图书馆东侧")
                    lnote = "保留已确认分组及组内顺序，未推断组内左右方向"
                else:
                    zname = area_names.get(area_id) or "监测区域"
                    lnote = "按用户配置的区域与分组顺序展示"
                zones_map[zkey] = {
                    "zone_key": zkey,
                    "zone_name": zname,
                    "layout_note": lnote,
                    "groups": [],
                }
            return zkey

        group_seq = 0
        for g in groups_rows:
            group_seq += 1
            try:
                ids = json.loads(g["ordered_device_ids_json"] or "[]")
            except (ValueError, TypeError):
                ids = []
            zkey = _ensure_zone(g["area_id"] or "other")
            g_devs = [dev_by_internal_id[d] for d in ids if d in dev_by_internal_id]
            placed_ids.update(d for d in ids if d in dev_by_internal_id)
            lr_confirmed = g["intra_group_direction"] in (
                "front_view_right_to_left",
                "front_view_left_to_right",
            )
            if lr_confirmed:
                g_devs.sort(
                    key=lambda x: (
                        x["physical_order_from_left"]
                        if x["physical_order_from_left"] is not None
                        else 999
                    )
                )
                lr_names = " → ".join(x["display_name"] for x in g_devs)
                d_note = f"正面视角左 → 右：{lr_names}" if lr_names else "正面视角已确认左 → 右"
            else:
                d_note = "仅保留确认分组顺序，未推断组内左右方向"
            zones_map[zkey]["groups"].append(
                {
                    "group_key": f"g-{group_seq:02d}",
                    "group_label": g["group_label"] or f"分组 {group_seq}",
                    "left_to_right_confirmed": lr_confirmed,
                    "direction_note": d_note,
                    "devices": g_devs,
                }
            )

        # Ensure any ungrouped device (e.g., student subset configs) still displays honestly
        ungrouped = [d for d in dev_by_internal_id if d not in placed_ids]
        if ungrouped:
            by_zone: Dict[str, List[Dict[str, Any]]] = {}
            for did in ungrouped:
                zk = _ensure_zone(dev_area_by_internal_id.get(did, "other"))
                by_zone.setdefault(zk, []).append(dev_by_internal_id[did])
            for zk, dlist in by_zone.items():
                group_seq += 1
                zones_map[zk]["groups"].append(
                    {
                        "group_key": f"g-{group_seq:02d}",
                        "group_label": "未分组设备",
                        "left_to_right_confirmed": False,
                        "direction_note": "未配置组内左右方向",
                        "devices": dlist,
                    }
                )

        ordered_zones = [
            zones_map[k]
            for k in ["info_north", "library_east"] + [k for k in zones_map if k not in ("info_north", "library_east")]
            if k in zones_map and zones_map[k]["groups"]
        ]

        data_age_s: Optional[int] = None
        if latest_capture_dt is not None:
            raw_age = int((now_dt - latest_capture_dt).total_seconds())
            data_age_s = max(0, raw_age) if raw_age >= -60 else None

        collector = _read_sanitized_collector_state(
            collector_status_path, now_dt, interval_default=collection_interval_seconds
        )
        raw = {
            "is_demo": is_demo_db,
            "server_now": _fmt_iso_utc(now_dt),
            "latest_captured_at": _fmt_iso_utc(latest_capture_dt),
            "data_age_seconds": data_age_s,
            "stale_ttl_seconds": stale_ttl_seconds,
            "ui_refresh_seconds": ui_refresh_seconds,
            "collection_interval_seconds": collection_interval_seconds,
            "collector": collector,
            "zones": ordered_zones,
        }
        return sanitize_public_payload(raw)
    except (PublicDataUnavailableError, PublicDataSanitizationError):
        raise
    except sqlite3.Error as exc:
        raise PublicDataUnavailableError("db_query_failed") from exc
    finally:
        conn.close()


def load_public_status_from_snapshot(
    snapshot_path: Path,
    *,
    now_utc: Optional[_dt.datetime] = None,
    stale_ttl_seconds: int = DEFAULT_STALE_TTL_SECONDS,
) -> Dict[str, Any]:
    """Load an exported snapshot JSON, re-evaluate staleness against now, and re-sanitize."""
    if not snapshot_path.is_file():
        raise PublicDataUnavailableError("snapshot_missing")
    try:
        raw = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise PublicDataUnavailableError("snapshot_unreadable") from exc
    if not isinstance(raw, dict):
        raise PublicDataUnavailableError("snapshot_invalid")

    now_dt = now_utc or _dt.datetime.now(_dt.timezone.utc)
    ttl = max(60, min(3600, int(raw.get("stale_ttl_seconds") or stale_ttl_seconds)))

    # Re-evaluate age & staleness dynamically so a stale JSON file can never masquerade as LIVE.
    latest_dt = _parse_iso_utc(raw.get("latest_captured_at"))
    if latest_dt is not None:
        raw_age = int((now_dt - latest_dt).total_seconds())
        raw["data_age_seconds"] = max(0, raw_age) if raw_age >= -60 else None
    else:
        raw["data_age_seconds"] = None
    raw["server_now"] = _fmt_iso_utc(now_dt)

    for z in raw.get("zones") or []:
        if not isinstance(z, dict):
            continue
        for g in z.get("groups") or []:
            if not isinstance(g, dict):
                continue
            for d in g.get("devices") or []:
                if not isinstance(d, dict):
                    continue
                cap_dt = _parse_iso_utc(d.get("last_captured_at"))
                if cap_dt is None:
                    d["age_seconds"] = None
                    d["is_stale"] = True
                    if d.get("data_state") == "FRESH":
                        d["data_state"] = "NO_DATA"
                else:
                    r_age = int((now_dt - cap_dt).total_seconds())
                    if r_age < -60 or r_age > ttl:
                        d["age_seconds"] = max(0, r_age) if r_age >= -60 else None
                        d["is_stale"] = True
                        if d.get("data_state") == "FRESH":
                            d["data_state"] = "STALE"
                    else:
                        d["age_seconds"] = max(0, r_age)
                if d.get("is_stale"):
                    for p in d.get("ports") or []:
                        if isinstance(p, dict):
                            p["is_stale"] = True
                            p["status"] = "UNKNOWN"

    # Recompute overall data_freshness cleanly inside sanitize_public_payload.
    if raw.get("data_freshness") not in ("ERROR", "NO_DATA"):
        raw.pop("data_freshness", None)
    return sanitize_public_payload(raw)


def build_unavailable_payload(
    *,
    now_utc: Optional[_dt.datetime] = None,
    stale_ttl_seconds: int = DEFAULT_STALE_TTL_SECONDS,
    ui_refresh_seconds: int = DEFAULT_UI_REFRESH_SECONDS,
    collection_interval_seconds: int = DEFAULT_COLLECTION_INTERVAL_SECONDS,
) -> Dict[str, Any]:
    """Honest fail-closed public payload when database/snapshot is unavailable."""
    now_dt = now_utc or _dt.datetime.now(_dt.timezone.utc)
    return sanitize_public_payload(
        {
            "is_demo": False,
            "server_now": _fmt_iso_utc(now_dt),
            "latest_captured_at": None,
            "data_age_seconds": None,
            "data_freshness": "ERROR",
            "stale_ttl_seconds": stale_ttl_seconds,
            "ui_refresh_seconds": ui_refresh_seconds,
            "collection_interval_seconds": collection_interval_seconds,
            "collector": {
                "state": "UNKNOWN",
                "last_success_at": None,
                "interval_seconds": collection_interval_seconds,
            },
            "zones": [],
        }
    )
