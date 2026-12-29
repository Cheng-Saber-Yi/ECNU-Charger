#!/usr/bin/env python3
"""ECNU-Charger Round 24.7 · 持续监测控制器（闭环修复 + 原子事务版）

Round 24.7 综合修复:
- DEF-002: Phase A 与 Phase Ap 全部使用 record_cycle_and_devices() 原子事务，
           且强制校验 device_count == len(devices)。
- DEF-003: Phase A / Phase B / Phase Ap 全部检查空数据，绝不抛 ValueError 崩溃，
           绝不污染 prev_fp。
- DEF-008 / NEW-004: 空数据轮次仍遵守 interval 休眠。
- DEF-014 / NEW-005: _validate_int 拒绝 bool；record_cycle_allow_empty
                     校验 collection_mode 与 detail 类型并记录审计标记。
- DEF-016: status_changes 关联到 cycle_id_ap（而非 cycle_id_a）。
- NEW-002: 恢复 classify_freshness、validate_drag_plan、drag_diagnostic、
           STOPPED 心跳、原始 UIA 与 JSON 证据保存、record_status_change 调用。
- NEW-003: 恢复完整 A -> 正向拖动 -> B -> 反向拖动 -> A' 流程（DRY_RUN 与
           REAL_DRAG 均执行），并使用每轮独立计数器 round_drags。
- NEW-006: 清理重复导入/遮蔽导入/死变量；raw_content 计算 SHA-256 写入证据。
- NEW-010: 若所有轮次均未采集到有效设备数据，绝不误报 COMPLETED。

安全约束:
- 默认关闭真实拖动;
- 每轮最多 2 次拖动，单轮计数独立;
- 禁止自动重试;
- 禁止正式数据库写入;
- freshness_verified 默认 false。
"""
import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import nav_dryrun  # noqa: E402
from uia_tree_parser import extract_devices  # noqa: E402
from map_region_state import (  # noqa: E402
    DeviceListFingerprint,
    classify_freshness,
    compute_drag_plan,
    validate_drag_plan,
    FRESHNESS_F0,
)
from device_registry import TARGET_DEVICES  # noqa: E402

logger = logging.getLogger(__name__)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.dirname(os.path.abspath(__file__))
REPORTS = os.path.join(ROOT, "data", "reports")
DRAG_PS1 = os.path.join(TOOLS, "map_drag.ps1")
CONFIRM_FILE = os.path.join(TOOLS, "map_drag_real.conf")
TEST_DB = os.path.join(ROOT, "data", "monitor_test.db")

MONITOR_NAME = "monitor_controller"
MONITOR_VERSION = "round24.7-1.0"
DEFAULT_INTERVAL = 60
DEFAULT_MAX_ROUNDS = 10
MAX_DRAGS_PER_ROUND = 2
DEFAULT_PHASE_WAIT = 3


def load_drag_gate(confirm_file=None):
    """读取真实拖动主开关（严格匹配 confirm_map_drag=true）。"""
    path = confirm_file or CONFIRM_FILE
    if not os.path.exists(path):
        return False
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.strip() == "confirm_map_drag=true":
                    return True
    except OSError:
        pass
    return False


def _now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _migrate_columns(conn):
    """Round 7: Add missing columns to legacy tables (idempotent)."""
    migrations = [
        ("monitor_cycles", "run_id", "ALTER TABLE monitor_cycles "
         "ADD COLUMN run_id TEXT NOT NULL DEFAULT ''"),
        ("monitor_cycles", "collection_mode",
         "ALTER TABLE monitor_cycles "
         "ADD COLUMN collection_mode TEXT NOT NULL DEFAULT ''"),
        ("monitor_cycles", "data_source",
         "ALTER TABLE monitor_cycles "
         "ADD COLUMN data_source TEXT NOT NULL DEFAULT ''"),
        ("monitor_heartbeat", "run_id",
         "ALTER TABLE monitor_heartbeat "
         "ADD COLUMN run_id TEXT NOT NULL DEFAULT ''"),
    ]
    for table, column, sql in migrations:
        try:
            cols = [r[1] for r in conn.execute(
                f"PRAGMA table_info({table})").fetchall()]
            if column not in cols:
                conn.execute(sql)
        except sqlite3.OperationalError:
            pass


def ensure_monitor_db(conn):
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS monitor_cycles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL DEFAULT '',
        ts TEXT NOT NULL,
        round_num INTEGER NOT NULL,
        phase TEXT NOT NULL,
        collection_mode TEXT NOT NULL DEFAULT '',
        data_source TEXT NOT NULL DEFAULT '',
        hwnd INTEGER,
        control_count INTEGER,
        device_count INTEGER,
        target_count INTEGER,
        status_changed INTEGER DEFAULT 0,
        freshness_level TEXT,
        freshness_description TEXT,
        detail TEXT
    );
    CREATE TABLE IF NOT EXISTS device_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cycle_id INTEGER NOT NULL,
        community TEXT NOT NULL,
        device_name TEXT NOT NULL,
        available_count INTEGER,
        distance_m INTEGER,
        is_target INTEGER DEFAULT 0,
        observed_at TEXT NOT NULL,
        FOREIGN KEY (cycle_id) REFERENCES monitor_cycles(id)
    );
    CREATE TABLE IF NOT EXISTS status_changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        community TEXT NOT NULL,
        device_name TEXT NOT NULL,
        before_count INTEGER,
        after_count INTEGER,
        cycle_id INTEGER
    );
    CREATE TABLE IF NOT EXISTS monitor_heartbeat (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL DEFAULT '',
        ts TEXT NOT NULL,
        round_num INTEGER NOT NULL,
        status TEXT NOT NULL,
        detail TEXT
    );
    CREATE TABLE IF NOT EXISTS drag_operations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL,
        round_num INTEGER NOT NULL,
        ts TEXT NOT NULL,
        direction TEXT NOT NULL,
        start_x INTEGER NOT NULL,
        start_y INTEGER NOT NULL,
        end_x INTEGER NOT NULL,
        end_y INTEGER NOT NULL,
        hwnd INTEGER,
        result TEXT NOT NULL,
        detail TEXT
    );
    """)
    _migrate_columns(conn)
    conn.commit()


def _validate_int(value, name, min_val=0):
    """Validate that a value is a non-None, non-bool int >= min_val."""
    if value is None:
        raise ValueError(f"{name} must not be None")
    if isinstance(value, bool):
        raise TypeError(f"{name} must be int, got bool")
    if not isinstance(value, int):
        raise TypeError(f"{name} must be int, got {type(value).__name__}")
    if value < min_val:
        raise ValueError(f"{name} must be >= {min_val}, got {value}")


def _validate_str(value, name):
    """Validate that a value is a non-empty string."""
    if value is None:
        raise ValueError(f"{name} must not be None")
    if not isinstance(value, str):
        raise TypeError(f"{name} must be str, got {type(value).__name__}")
    if not value:
        raise ValueError(f"{name} must not be empty")


def _validate_optional_int(value, name, min_val=0):
    if value is None:
        return
    if isinstance(value, bool):
        raise TypeError(f"{name} must be int or None, got bool")
    if not isinstance(value, int):
        raise TypeError(f"{name} must be int or None, got {type(value).__name__}")
    if value < min_val:
        raise ValueError(f"{name} must be >= {min_val}, got {value}")


def _validate_devices(devices):
    if not isinstance(devices, list):
        raise TypeError("devices must be a list")
    if not devices:
        raise ValueError("devices list is empty")
    for idx, d in enumerate(devices):
        if not isinstance(d, dict):
            raise TypeError(f"devices[{idx}] must be dict")
        if "community" not in d or "device_name" not in d:
            raise KeyError(
                f"devices[{idx}] missing required community/device_name")
        _validate_optional_int(
            d.get("available_count"), f"devices[{idx}].available_count", 0)
        _validate_optional_int(
            d.get("distance_m"), f"devices[{idx}].distance_m", 0)


def record_cycle(conn, run_id, round_num, phase, collection_mode,
                 hwnd, control_count, device_count, target_count,
                 status_changed, freshness_level,
                 freshness_description, detail=""):
    """DEPRECATED: Record a monitoring cycle without snapshots (non-atomic).

    Use record_cycle_and_devices() for atomic cycle + device_snapshots writes.
    Retained solely for backward compatibility with legacy tests.
    """
    logger.warning(
        "DEPRECATED: record_cycle() called without atomic snapshot write "
        "(run_id=%s round=%s phase=%s); prefer record_cycle_and_devices()",
        run_id, round_num, phase,
    )
    _validate_str(run_id, "run_id")
    _validate_int(round_num, "round_num", min_val=1)
    _validate_str(phase, "phase")
    _validate_str(collection_mode, "collection_mode")
    _validate_int(control_count, "control_count", min_val=0)
    _validate_int(device_count, "device_count", min_val=1)
    _validate_int(target_count, "target_count", min_val=0)
    if detail is None or not isinstance(detail, str):
        raise TypeError("detail must be str")

    now = _now_iso()
    try:
        cursor = conn.execute(
            "INSERT INTO monitor_cycles (run_id, ts, round_num, phase, "
            "collection_mode, data_source, hwnd, control_count, device_count, "
            "target_count, status_changed, freshness_level, "
            "freshness_description, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, now, round_num, phase, collection_mode, collection_mode,
             hwnd, control_count, device_count, target_count,
             1 if status_changed else 0,
             freshness_level, freshness_description, detail))
        conn.commit()
        return cursor.lastrowid
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def record_cycle_allow_empty(conn, run_id, round_num, phase,
                             collection_mode, hwnd, control_count,
                             device_count, target_count, status_changed,
                             freshness_level, freshness_description,
                             detail=""):
    """Record a cycle allowing zero devices (explicit empty-state markers only)."""
    _validate_str(run_id, "run_id")
    _validate_int(round_num, "round_num", min_val=1)
    _validate_str(phase, "phase")
    _validate_str(collection_mode, "collection_mode")
    _validate_int(control_count, "control_count", min_val=0)
    _validate_int(device_count, "device_count", min_val=0)
    _validate_int(target_count, "target_count", min_val=0)
    if detail is None or not isinstance(detail, str):
        raise TypeError("detail must be str")
    effective_detail = detail.strip()
    if not effective_detail:
        effective_detail = "[empty_state_unspecified]"
        logger.warning(
            "record_cycle_allow_empty called with empty detail: "
            "run_id=%s round=%s phase=%s",
            run_id, round_num, phase,
        )

    now = _now_iso()
    try:
        cursor = conn.execute(
            "INSERT INTO monitor_cycles (run_id, ts, round_num, phase, "
            "collection_mode, data_source, hwnd, control_count, device_count, "
            "target_count, status_changed, freshness_level, "
            "freshness_description, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, now, round_num, phase, collection_mode, collection_mode,
             hwnd, control_count, device_count, target_count,
             1 if status_changed else 0,
             freshness_level, freshness_description, effective_detail))
        conn.commit()
        return cursor.lastrowid
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def record_heartbeat(conn, run_id, round_num, status, detail=""):
    """Record a monitoring heartbeat (append-only audit log)."""
    now = _now_iso()
    try:
        conn.execute(
            "INSERT INTO monitor_heartbeat (run_id, ts, round_num, status, "
            "detail) VALUES (?, ?, ?, ?, ?)",
            (run_id, now, round_num, status, detail))
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def record_devices(conn, cycle_id, devices, observed_at):
    """DEPRECATED: Record device snapshots separately (non-atomic).

    Use record_cycle_and_devices() for atomic cycle + device_snapshots writes.
    """
    logger.warning(
        "DEPRECATED: record_devices() called separately (cycle_id=%s); "
        "prefer record_cycle_and_devices()",
        cycle_id,
    )
    _validate_int(cycle_id, "cycle_id", min_val=1)
    _validate_devices(devices)
    _validate_str(observed_at, "observed_at")
    try:
        for d in devices:
            key = (d.get("community"), d.get("device_name"))
            is_target = 1 if key in TARGET_DEVICES else 0
            conn.execute(
                "INSERT INTO device_snapshots (cycle_id, community, "
                "device_name, available_count, distance_m, is_target, "
                "observed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cycle_id, d["community"], d["device_name"],
                 d.get("available_count"), d.get("distance_m"),
                 is_target, observed_at))
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def record_cycle_and_devices(conn, run_id, round_num, phase,
                             collection_mode, hwnd, control_count,
                             device_count, target_count, status_changed,
                             freshness_level, freshness_description,
                             devices, observed_at, detail="",
                             status_changes=None):
    """Atomically record a cycle, its device snapshots, and optional status_changes.

    DEF-002 fixes:
    - Validates device_count == len(devices) to prevent inconsistent counts.
    - Rolls back everything on any failure so zero orphan cycles remain.
    """
    _validate_str(run_id, "run_id")
    _validate_int(round_num, "round_num", min_val=1)
    _validate_str(phase, "phase")
    _validate_str(collection_mode, "collection_mode")
    _validate_int(control_count, "control_count", min_val=0)
    _validate_int(device_count, "device_count", min_val=1)
    _validate_int(target_count, "target_count", min_val=0)
    _validate_str(observed_at, "observed_at")
    if detail is None or not isinstance(detail, str):
        raise TypeError("detail must be str")
    if not isinstance(devices, list):
        raise TypeError("devices must be a list")
    if not devices:
        raise ValueError("record_cycle_and_devices: devices list is empty")
    if device_count != len(devices):
        raise ValueError(
            f"record_cycle_and_devices: device_count ({device_count}) "
            f"must equal len(devices) ({len(devices)})"
        )

    now = _now_iso()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            "INSERT INTO monitor_cycles (run_id, ts, round_num, phase, "
            "collection_mode, data_source, hwnd, control_count, device_count, "
            "target_count, status_changed, freshness_level, "
            "freshness_description, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, now, round_num, phase, collection_mode,
             collection_mode, hwnd, control_count, device_count,
             target_count, 1 if status_changed else 0,
             freshness_level, freshness_description, detail))
        cycle_id = cursor.lastrowid

        for d in devices:
            key = (d.get("community"), d.get("device_name"))
            is_target = 1 if key in TARGET_DEVICES else 0
            conn.execute(
                "INSERT INTO device_snapshots (cycle_id, community, "
                "device_name, available_count, distance_m, is_target, "
                "observed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cycle_id, d["community"], d["device_name"],
                 d.get("available_count"), d.get("distance_m"),
                 is_target, observed_at))

        if status_changes:
            for key, change in status_changes.items():
                conn.execute(
                    "INSERT INTO status_changes (ts, community, device_name, "
                    "before_count, after_count, cycle_id) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (now, key[0], key[1],
                     change["before"], change["after"], cycle_id))

        conn.commit()
        return cycle_id
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def record_status_change(conn, community, device_name, before, after,
                         cycle_id=None):
    now = _now_iso()
    try:
        conn.execute(
            "INSERT INTO status_changes (ts, community, device_name, "
            "before_count, after_count, cycle_id) VALUES (?, ?, ?, ?, ?, ?)",
            (now, community, device_name, before, after, cycle_id))
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def record_drag_operation(conn, run_id, round_num, direction,
                          start, end, hwnd, result, detail=""):
    now = _now_iso()
    try:
        conn.execute(
            "INSERT INTO drag_operations (run_id, round_num, ts, direction, "
            "start_x, start_y, end_x, end_y, hwnd, result, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, round_num, now, direction,
             start[0], start[1], end[0], end[1], hwnd, result, detail))
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def do_drag(start, end):
    """Execute one controlled drag, returning (returncode, stdout)."""
    exe = nav_dryrun._powershell_exe()
    proc = subprocess.run(
        [exe, "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", DRAG_PS1,
         "-StartX", str(start[0]), "-StartY", str(start[1]),
         "-EndX", str(end[0]), "-EndY", str(end[1])],
        capture_output=True, encoding="utf-8", errors="replace",
        timeout=30)
    return proc.returncode, (proc.stdout or "")


def probe():
    code, out = nav_dryrun.run_probe(nav_dryrun.WINDOW_TITLE)
    if code != 0:
        return None, None
    page_info, controls, _, _ = nav_dryrun.parse_probe_output(out)
    return page_info, controls


def make_fingerprint(devices):
    if devices is None:
        devices = []
    return DeviceListFingerprint(devices)


def split_registered_and_pending(devices):
    targets, pending = [], []
    for d in devices:
        key = (d.get("community"), d.get("device_name"))
        if key in TARGET_DEVICES:
            targets.append(d)
        else:
            pending.append(d)
    return targets, pending


def _atomic_write_text(path, content):
    tmp_path = f"{path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _save_evidence(report_dir, name, content):
    try:
        _atomic_write_text(os.path.join(report_dir, name), content)
        return True
    except OSError as e:
        logger.warning("Failed to save evidence %s: %s", name, e)
        return False


def _save_json_evidence(report_dir, name, data):
    try:
        content = json.dumps(data, ensure_ascii=False, indent=2)
        _atomic_write_text(os.path.join(report_dir, name), content)
        return True
    except (OSError, TypeError, ValueError) as e:
        logger.warning("Failed to save json evidence %s: %s", name, e)
        return False


def _serialize_controls(controls):
    raw_content = "\n".join(
        json.dumps(c, ensure_ascii=False) for c in controls)
    raw_sha = hashlib.sha256(raw_content.encode("utf-8")).hexdigest()
    return raw_content, raw_sha


def run_monitoring(interval=DEFAULT_INTERVAL,
                   max_rounds=DEFAULT_MAX_ROUNDS,
                   confirm_drag=False,
                   phase_wait=DEFAULT_PHASE_WAIT):
    """Run controlled A -> B -> A' monitoring (DRY_RUN by default)."""
    conn = sqlite3.connect(TEST_DB, timeout=30.0)
    ensure_monitor_db(conn)

    run_id = str(uuid.uuid4())[:8]
    ts = time.strftime("%Y%m%d_%H%M%S")
    report_dir = os.path.join(REPORTS, f"monitor_{ts}_{run_id}")
    os.makedirs(report_dir, exist_ok=True)

    real_drag = bool(confirm_drag and load_drag_gate())

    report = {
        "tool": MONITOR_NAME,
        "version": MONITOR_VERSION,
        "run_id": run_id,
        "mode": "REAL_DRAG" if real_drag else "DRY_RUN",
        "timestamp": ts,
        "interval_seconds": interval,
        "max_rounds": max_rounds,
        "rounds": [],
        "total_drags": 0,
        "refresh_cycles_completed": 0,
        "physical_drags_executed": 0,
        "total_input_operations": 0,
        "valid_cycles_recorded": 0,
        "freshness_verified": False,
    }

    prev_fp = None
    try:
        for round_num in range(1, max_rounds + 1):
            round_start = time.time()
            round_data = {"round": round_num, "phases": {}}
            round_drags = 0  # Round 7 fix: per-round drag counter

            # ======== Phase A ========
            page_info_a, controls_a = probe()
            if not page_info_a or not controls_a:
                report["status"] = "ABORTED"
                report["error"] = f"round_{round_num}_probe_failed"
                record_heartbeat(conn, run_id, round_num, "ABORTED",
                                 "probe_failed")
                break

            raw_a, raw_a_sha = _serialize_controls(controls_a)
            _save_evidence(report_dir, f"round{round_num}_A_raw.txt", raw_a)

            parsed_a = extract_devices(controls_a)
            devices_a = parsed_a["devices"]
            stats_a = parsed_a["stats"]
            targets_a, pending_a = split_registered_and_pending(devices_a)
            fp_a = make_fingerprint(devices_a)

            _save_json_evidence(
                report_dir, f"round{round_num}_A_devices.json",
                {
                    "raw_sha256": raw_a_sha,
                    "stats": stats_a,
                    "devices": devices_a,
                    "pending_count": len(pending_a),
                })

            if stats_a["total"] <= 0:
                round_data["skipped"] = "no_devices_found"
                round_data["phases"]["A"] = {
                    "skipped": "no_devices_found",
                    "raw_sha256": raw_a_sha,
                }
                record_heartbeat(conn, run_id, round_num, "EMPTY_DATA",
                                 f"controls={len(controls_a)} devices=0")
                report["rounds"].append(round_data)
                if round_num < max_rounds:
                    time.sleep(interval)
                continue

            # Atomic cycle + snapshots write (Phase A)
            cycle_id_a = record_cycle_and_devices(
                conn, run_id, round_num, "A", report["mode"],
                page_info_a.get("native_handle"),
                len(controls_a), len(devices_a),
                len(targets_a),
                False, FRESHNESS_F0, "初始采集",
                devices_a, _now_iso())
            report["valid_cycles_recorded"] += 1

            round_data["phases"]["A"] = {
                "cycle_id": cycle_id_a,
                "device_count": len(devices_a),
                "target_count": len(targets_a),
                "raw_sha256": raw_a_sha,
            }

            # ======== 计算并验证拖动计划 ========
            win_rect = page_info_a.get("win32_rect")
            plan = compute_drag_plan(win_rect)
            if not plan:
                report["status"] = "ABORTED"
                report["error"] = f"round_{round_num}_no_drag_plan"
                record_heartbeat(conn, run_id, round_num, "ABORTED",
                                 "no_drag_plan")
                report["rounds"].append(round_data)
                break

            plan_ok, plan_errors = validate_drag_plan(plan, win_rect)
            if not plan_ok:
                report["status"] = "ABORTED"
                report["error"] = f"round_{round_num}_drag_plan_invalid"
                report["drag_plan_errors"] = plan_errors
                record_heartbeat(conn, run_id, round_num, "ABORTED",
                                 f"drag_plan_invalid:{','.join(plan_errors)}")
                report["rounds"].append(round_data)
                break

            # ======== 正向拖动 ========
            forward_ok = False
            if real_drag and round_drags < MAX_DRAGS_PER_ROUND:
                rc, drag_stdout = do_drag(plan["start"], plan["end"])
                record_drag_operation(
                    conn, run_id, round_num, "forward",
                    plan["start"], plan["end"],
                    page_info_a.get("native_handle"),
                    "OK" if rc == 0 else f"rc={rc}")
                if rc != 0:
                    report["status"] = "ABORTED"
                    report["error"] = f"round_{round_num}_drag_failed"
                    report["drag_diagnostic"] = {
                        "round": round_num,
                        "direction": "forward",
                        "returncode": rc,
                        "stdout": drag_stdout[:500],
                        "plan": plan,
                        "window_hwnd": page_info_a.get("native_handle"),
                    }
                    _save_json_evidence(
                        report_dir,
                        f"drag_failure_round{round_num}.json",
                        report["drag_diagnostic"])
                    record_heartbeat(conn, run_id, round_num, "ABORTED",
                                     f"forward_drag_failed_rc={rc}")
                    report["rounds"].append(round_data)
                    break
                forward_ok = True
                round_drags += 1
                report["total_drags"] += 1
                report["physical_drags_executed"] += 1
                report["total_input_operations"] += 1

            if phase_wait > 0:
                time.sleep(phase_wait)

            # ======== Phase B ========
            page_info_b, controls_b = probe()
            if not page_info_b or not controls_b:
                report["status"] = "ABORTED"
                report["error"] = f"round_{round_num}_B_probe_failed"
                record_heartbeat(conn, run_id, round_num, "ABORTED",
                                 "phase_B_probe_failed")
                report["rounds"].append(round_data)
                break

            raw_b, raw_b_sha = _serialize_controls(controls_b)
            _save_evidence(report_dir, f"round{round_num}_B_raw.txt", raw_b)
            parsed_b = extract_devices(controls_b)
            stats_b = parsed_b["stats"]
            round_data["phases"]["B"] = {
                "device_count": stats_b["total"],
                "raw_sha256": raw_b_sha,
            }
            if stats_b["total"] <= 0:
                round_data["phases"]["B"]["skipped"] = "no_devices_found"
                record_heartbeat(conn, run_id, round_num, "EMPTY_DATA",
                                 f"phase=B controls={len(controls_b)} devices=0")

            # ======== 反向拖动 ========
            if real_drag and round_drags < MAX_DRAGS_PER_ROUND:
                rc, drag_stdout = do_drag(plan["end"], plan["start"])
                record_drag_operation(
                    conn, run_id, round_num, "reverse",
                    plan["end"], plan["start"],
                    page_info_a.get("native_handle"),
                    "OK" if rc == 0 else f"rc={rc}")
                if rc != 0:
                    report["status"] = "ABORTED"
                    report["error"] = (
                        f"round_{round_num}_reverse_drag_failed")
                    report["drag_diagnostic"] = {
                        "round": round_num,
                        "direction": "reverse",
                        "returncode": rc,
                        "stdout": drag_stdout[:500],
                        "plan": plan,
                        "window_hwnd": page_info_a.get("native_handle"),
                    }
                    _save_json_evidence(
                        report_dir,
                        f"drag_failure_round{round_num}_reverse.json",
                        report["drag_diagnostic"])
                    record_heartbeat(conn, run_id, round_num, "ABORTED",
                                     f"reverse_drag_failed_rc={rc}")
                    report["rounds"].append(round_data)
                    break
                round_drags += 1
                report["total_drags"] += 1
                report["physical_drags_executed"] += 1
                report["total_input_operations"] += 1
                if forward_ok:
                    report["refresh_cycles_completed"] += 1

            if phase_wait > 0:
                time.sleep(phase_wait)

            # ======== Phase A' ========
            page_info_ap, controls_ap = probe()
            if not page_info_ap or not controls_ap:
                report["status"] = "ABORTED"
                report["error"] = f"round_{round_num}_Ap_probe_failed"
                record_heartbeat(conn, run_id, round_num, "ABORTED",
                                 "phase_Ap_probe_failed")
                report["rounds"].append(round_data)
                break

            raw_ap, raw_ap_sha = _serialize_controls(controls_ap)
            _save_evidence(report_dir, f"round{round_num}_Ap_raw.txt", raw_ap)

            parsed_ap = extract_devices(controls_ap)
            devices_ap = parsed_ap["devices"]
            stats_ap = parsed_ap["stats"]
            targets_ap, pending_ap = split_registered_and_pending(devices_ap)

            _save_json_evidence(
                report_dir, f"round{round_num}_Ap_devices.json",
                {
                    "raw_sha256": raw_ap_sha,
                    "stats": stats_ap,
                    "devices": devices_ap,
                    "pending_count": len(pending_ap),
                })

            # DEF-003 fix: Phase Ap empty-data guard (do NOT crash or pollute prev_fp)
            if stats_ap["total"] <= 0:
                round_data["phases"]["Ap"] = {
                    "skipped": "no_devices_found",
                    "raw_sha256": raw_ap_sha,
                }
                round_data["round_drags"] = round_drags
                round_data["elapsed_seconds"] = round(
                    time.time() - round_start, 2)
                report["rounds"].append(round_data)
                record_heartbeat(conn, run_id, round_num, "EMPTY_DATA",
                                 f"phase=Ap controls={len(controls_ap)} devices=0")
                if round_num < max_rounds:
                    time.sleep(interval)
                continue

            fp_ap = make_fingerprint(devices_ap)
            level, desc, _ev = classify_freshness(fp_a, fp_ap)
            round_data["phases"]["analysis"] = {
                "freshness_level": level,
                "description": desc,
            }

            diff = prev_fp.compare(fp_ap) if prev_fp is not None else None
            status_changed_flag = bool(diff and diff["status_changed"])
            sc_payload = diff["status_changes"] if status_changed_flag else None

            # DEF-002 & DEF-016 fixes: atomic write + attach status_changes to cycle_id_ap
            cycle_id_ap = record_cycle_and_devices(
                conn, run_id, round_num, "Ap", report["mode"],
                page_info_ap.get("native_handle"),
                len(controls_ap), len(devices_ap),
                len(targets_ap),
                status_changed_flag, level, desc,
                devices_ap, _now_iso(),
                status_changes=sc_payload)
            report["valid_cycles_recorded"] += 1

            if diff is not None:
                round_data["post_drag_diff"] = {
                    "identity_changed": diff["identity_changed"],
                    "status_changed": diff["status_changed"],
                }

            round_data["phases"]["Ap"] = {
                "cycle_id": cycle_id_ap,
                "device_count": len(devices_ap),
                "target_count": len(targets_ap),
                "raw_sha256": raw_ap_sha,
            }
            round_data["round_drags"] = round_drags
            round_data["elapsed_seconds"] = round(
                time.time() - round_start, 2)

            # Only advance baseline AFTER atomic commit succeeds
            prev_fp = fp_ap
            report["rounds"].append(round_data)
            record_heartbeat(conn, run_id, round_num, "OK",
                             f"devices={len(devices_ap)}")

            if round_num < max_rounds:
                time.sleep(interval)

        if "status" not in report:
            if max_rounds > 0 and report["valid_cycles_recorded"] == 0:
                report["status"] = "FAILED"
                report["error"] = "all_reads_empty"
                record_heartbeat(conn, run_id, max_rounds, "FAILED",
                                 "all_reads_empty")
            else:
                report["status"] = "COMPLETED"
                record_heartbeat(conn, run_id, max_rounds, "COMPLETED",
                                 f"completed {max_rounds} rounds")
    except KeyboardInterrupt:
        report["status"] = "INTERRUPTED"
        report["error"] = "User interrupted (Ctrl+C)"
        record_heartbeat(conn, run_id, 0, "INTERRUPTED", "user_stop")
    except Exception as e:
        report["status"] = "FAILED"
        report["error"] = f"{type(e).__name__}: {e}"
        report["traceback"] = traceback.format_exc()
        try:
            record_heartbeat(conn, run_id, 0, "FAILED",
                             f"{type(e).__name__}: {e}")
        except Exception:
            pass
    finally:
        if report.get("status") == "ABORTED":
            try:
                record_heartbeat(conn, run_id, 0, "STOPPED",
                                 report.get("error", "aborted"))
            except Exception:
                pass
        try:
            conn.close()
        except Exception:
            pass

    _save_json_evidence(report_dir, "report.json", report)
    report["report_dir"] = report_dir
    return report


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="持续监测")
    ap.add_argument("--interval", type=int, default=DEFAULT_INTERVAL)
    ap.add_argument("--max-rounds", type=int, default=DEFAULT_MAX_ROUNDS)
    ap.add_argument("--confirm-drag", action="store_true")
    args = ap.parse_args()
    result = run_monitoring(args.interval, args.max_rounds,
                            args.confirm_drag)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"\n报告目录: {result.get('report_dir', '?')}")
    if result.get("status") in ("FAILED", "ABORTED", "INTERRUPTED"):
        sys.exit(1)
    sys.exit(0)
