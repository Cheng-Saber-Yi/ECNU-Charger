#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ECNU-Charger Round 4.6 — Configurable Scheduler Wrapping Verified Round 4.5G Engine.

Features:
- Reuses Round 4.5F unified '输入编码充电' driver & Round 4.5G timing/change logic.
- Configurable polling interval (default 300s = 5 minutes).
- Supports checkpoint resume (--resume), single-device failure isolation, and rotating masked logs.
- Persists to isolated Schema v5 shadow DB via round46_prod_writer (production DB HARD-LOCKED).
- Never calls init_db(), never executes DDL, never performs charging/payment/socket clicks.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import os
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

TOOLS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import round45f_code_entry_collector as r45f  # noqa: E402
import round46_prod_writer as r46w  # noqa: E402

SCHEDULER_VERSION = "round4.7-scheduler-1.0"
DEFAULT_INTERVAL_S = 300.0
DEFAULT_TTL_SECONDS = 420
DEFAULT_DEVICE_TIMEOUT_S = 45.0
DEFAULT_SHADOW_DB = PROJECT_ROOT / "data" / "staging" / "round46" / "shadow_ecnu_charger.db"
DEFAULT_PROD_DB = PROJECT_ROOT / "data" / "ecnu_charger.db"
DEFAULT_LOG_PATH = PROJECT_ROOT / "data" / "logs" / "r47_scheduler.log"
DEFAULT_ALERT_LOG = PROJECT_ROOT / "data" / "logs" / "r47_alerts.jsonl"
DEFAULT_CHECKPOINT_PATH = PROJECT_ROOT / "data" / "logs" / "r47_scheduler_checkpoint.json"
DEFAULT_STATUS_PATH = PROJECT_ROOT / "data" / "logs" / "r47_collector_status.json"
DEFAULT_STOP_FLAG = PROJECT_ROOT / "data" / "logs" / "r47_stop.flag"
DEFAULT_PID_FILE = PROJECT_ROOT / "data" / "logs" / "r47_collector.pid"
DEFAULT_AUTO_BACKUP_DIR = PROJECT_ROOT / "data" / "backups" / "round47_auto_backups"
DEFAULT_EVIDENCE_DIR = PROJECT_ROOT / "data" / "staging" / "round47" / "live_latest"


def _write_collector_status(status_path: Optional[Path], payload: Dict[str, Any]) -> None:
    if status_path is None:
        return
    try:
        status_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = status_path.with_suffix(status_path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(status_path)
    except Exception:
        pass


def _stop_requested(stop_flag: Optional[Path]) -> bool:
    return bool(stop_flag is not None and stop_flag.exists())


def _sleep_interruptible(seconds: float, stop_flag: Optional[Path]) -> bool:
    """Sleep in <=1s steps; return True if stop_flag appeared."""
    end = time.monotonic() + max(0.0, seconds)
    while True:
        if _stop_requested(stop_flag):
            return True
        rem = end - time.monotonic()
        if rem <= 0:
            return False
        time.sleep(min(1.0, rem))


def _emit_alert(alert_log: Optional[Path], severity: str, event_type: str, device_id: Optional[str], detail: Any) -> None:
    if alert_log is None:
        return
    try:
        alert_log.parent.mkdir(parents=True, exist_ok=True)
        rec = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "severity": severity,
            "event_type": event_type,
            "device_id": device_id,
            "detail": r46w.mask_digits(detail),
        }
        with alert_log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _prune_old_backups(backup_dir: Path, keep_latest: int = 24) -> None:
    baks = sorted(backup_dir.glob("*.bak"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in baks[keep_latest:]:
        try:
            old.unlink()
            mf = Path(str(old) + ".manifest.json")
            if mf.exists():
                mf.unlink()
        except OSError:
            pass


class _QrMaskingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = r46w.mask_digits(record.getMessage())
            record.args = ()
        except Exception:
            pass
        return True


def setup_rotating_logger(
    log_path: Path = DEFAULT_LOG_PATH,
    max_bytes: int = 2 * 1024 * 1024,
    backup_count: int = 5,
) -> logging.Logger:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(f"ecnu.r46.{log_path.stem}.{uuid.uuid4().hex[:6]}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = RotatingFileHandler(str(log_path), maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    handler.addFilter(_QrMaskingFilter())
    logger.addHandler(handler)
    return logger


def _load_checkpoint(cp_path: Path, run_id: str) -> set[str]:
    if not cp_path.is_file():
        return set()
    try:
        data = json.loads(cp_path.read_text(encoding="utf-8"))
        if data.get("run_id") == run_id:
            return set(data.get("completed_device_ids", []))
    except Exception:
        pass
    return set()


GLOBAL_ENV_ERROR_TOKENS = (
    "window_minimized",
    "window_not_visible",
    "login_expired",
    "no_target_window",
    "session_not_found",
    "window_lost",
)


def _match_global_env_error(err_text: Any) -> Optional[str]:
    s = str(err_text or "").lower()
    for tok in GLOBAL_ENV_ERROR_TOKENS:
        if tok in s:
            return tok
    return None


def _save_checkpoint(cp_path: Path, run_id: str, completed: List[str]) -> None:
    cp_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cp_path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"run_id": run_id, "completed_device_ids": completed, "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(cp_path)


def run_one_cycle(
    conn: sqlite3.Connection,
    tasks: List[Dict[str, Any]],
    collect_fn: Callable[[Dict[str, Any]], Dict[str, Any]],
    *,
    db_path: Path,
    run_id: str,
    allow_prod: bool = False,
    strict_stop_device_on_anomaly: bool = False,
    resume: bool = False,
    checkpoint_path: Path = DEFAULT_CHECKPOINT_PATH,
    alert_log: Optional[Path] = DEFAULT_ALERT_LOG,
    stop_flag: Optional[Path] = None,
    device_timeout_s: float = DEFAULT_DEVICE_TIMEOUT_S,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    logger: Optional[logging.Logger] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> Dict[str, Any]:
    r46w.assert_write_allowed(db_path, allow_prod=allow_prod)
    r46w.assert_schema_v5_ready(conn)
    now_fn = now_fn or (lambda: datetime.now(timezone.utc))
    done = _load_checkpoint(checkpoint_path, run_id) if resume else set()
    completed_list = sorted(done)
    counts = {"total": len(tasks), "skipped_resume": 0, "ok": 0, "duplicate": 0, "failed": 0, "anomaly_logged": 0}
    window_stats: Dict[str, Any] = {
        "anomalies": 0,
        "retries": 0,
        "recovered": 0,
        "persistent_occlusions": 0,
        "blocker_events": [],
    }
    halted_reason: Optional[str] = None
    stopped_gracefully = False
    results: List[Dict[str, Any]] = []

    for task in tasks:
        if _stop_requested(stop_flag):
            stopped_gracefully = True
            break
        did = task["device_id"]
        if did in done:
            counts["skipped_resume"] += 1
            continue
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                obs = ex.submit(collect_fn, task).result(timeout=device_timeout_s)
        except concurrent.futures.TimeoutError:
            obs = {
                "run_id": run_id, "device_id": did, "device_name": task["device_name"],
                "brand": task["brand"], "qr_code_masked": task["qr_code_masked"],
                "observed_at": now_fn().strftime("%Y-%m-%dT%H:%M:%SZ"),
                "status": "TIMEOUT", "error": f"timeout_after_{device_timeout_s}s",
                "needs_review": True, "ports": {},
            }
        except Exception as exc:
            obs = {
                "run_id": run_id, "device_id": did, "device_name": task["device_name"],
                "brand": task["brand"], "qr_code_masked": task["qr_code_masked"],
                "observed_at": now_fn().strftime("%Y-%m-%dT%H:%M:%SZ"),
                "status": "PARSE_ERROR", "error": r46w.mask_digits(exc),
                "needs_review": True, "ports": {},
            }

        obs.setdefault("run_id", run_id)
        obs.setdefault("device_id", did)
        obs.setdefault("device_name", task["device_name"])
        obs.setdefault("brand", task["brand"])
        obs.setdefault("qr_code_masked", task["qr_code_masked"])
        obs.setdefault("observed_at", now_fn().strftime("%Y-%m-%dT%H:%M:%SZ"))

        dev_win_anom = int(obs.get("window_anomalies") or 0)
        dev_retries = int(obs.get("hit_other_window_retries") or 0)
        dev_recovered = int(obs.get("hit_other_window_recovered") or 0)
        dev_blockers = obs.get("blocker_events") or []
        window_stats["anomalies"] += dev_win_anom
        window_stats["retries"] += dev_retries
        window_stats["recovered"] += dev_recovered
        for ev in dev_blockers:
            if not isinstance(ev, dict):
                continue
            ev_rec = {"device_id": did, **ev}
            window_stats["blocker_events"].append(ev_rec)
            is_persistent = bool(ev.get("persistent"))
            if is_persistent:
                window_stats["persistent_occlusions"] += 1
            ev_type = "PERSISTENT_WINDOW_OCCLUSION" if is_persistent else (
                "TRANSIENT_WINDOW_OCCLUSION_RECOVERED" if ev.get("recovered") else "WINDOW_OCCLUSION_EVENT"
            )
            ev_sev = "ERROR" if is_persistent else "WARN"
            _emit_alert(alert_log, ev_sev, ev_type, did, json.dumps(ev_rec, ensure_ascii=False))
            if logger:
                b = ev.get("blocker") or {}
                logger.warning(
                    f"run={run_id} dev={did} window_blocker purpose={ev.get('purpose')} "
                    f"attempt={ev.get('attempt')}/{ev.get('max_attempts')} persistent={is_persistent} "
                    f"recovered={ev.get('recovered')} proc={b.get('hit_proc')} cls={b.get('hit_class')} "
                    f"root_cls={b.get('hit_root_class')} pid={b.get('hit_pid')} title={b.get('hit_title')}"
                )

        try:
            wres = r46w.write_observation_v5(
                conn, obs, db_path=db_path, allow_prod=allow_prod,
                ttl_seconds=ttl_seconds, now_dt=now_fn(),
                reject_anomaly_without_write=strict_stop_device_on_anomaly,
            )
            if wres.get("duplicate"):
                counts["duplicate"] += 1
                completed_list.append(did)
                done.add(did)
            elif wres["fetch_status"] == "SUCCESS":
                counts["ok"] += 1
                completed_list.append(did)
                done.add(did)
            else:
                counts["anomaly_logged"] += 1
                _emit_alert(alert_log, "WARN", "DEVICE_ANOMALY_NOT_PROMOTED", did, obs.get("error") or wres["fetch_status"])
            if logger:
                extra = f" win_retries={dev_retries} win_recovered={dev_recovered}" if (dev_retries or dev_recovered or dev_win_anom) else ""
                logger.info(f"run={run_id} dev={did} qr={task['qr_code_masked']} fetch={wres['fetch_status']} dup={wres.get('duplicate')} promoted={wres.get('promoted_live')}{extra}")
            results.append({"device_id": did, **wres})
        except Exception as exc:
            counts["failed"] += 1
            msg = r46w.mask_digits(exc)
            _emit_alert(alert_log, "ERROR", "DEVICE_WRITE_STOPPED", did, msg)
            if logger:
                logger.error(f"run={run_id} dev={did} write_stopped err={msg}")
            results.append({"device_id": did, "write_error": msg, "fetch_status": "STOPPED"})

        _save_checkpoint(checkpoint_path, run_id, sorted(set(completed_list)))
        env_tok = _match_global_env_error(obs.get("error"))
        if env_tok:
            halted_reason = f"ENV_PRECONDITION_FAILED:{env_tok}"
            _emit_alert(alert_log, "CRITICAL", "CYCLE_HALTED_ENV", did, halted_reason)
            if logger:
                logger.error(f"run={run_id} dev={did} cycle_short_circuited reason={halted_reason}")
            break
        if obs.get("status") in ("SAFETY_ABORT", "IDENTITY_MISMATCH"):
            halted_reason = f"{obs.get('status')}:{did}"
            _emit_alert(alert_log, "CRITICAL", "CYCLE_HALTED", did, halted_reason)
            break

    return {"run_id": run_id, "version": SCHEDULER_VERSION, "halted_reason": halted_reason, "stopped_gracefully": stopped_gracefully, "counts": counts, "window_stats": window_stats, "results": results}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ECNU-Charger Round 4.7 configurable scheduler")
    parser.add_argument("--interval-s", type=float, default=DEFAULT_INTERVAL_S, help="Polling interval in seconds (default 300s)")
    parser.add_argument("--initial-delay-s", type=float, default=0.0, help="Initial wait before first cycle in daemon mode")
    parser.add_argument("--cycles", type=int, default=1, help="Number of cycles (0 = run continuously)")
    parser.add_argument("--ttl-seconds", type=int, default=DEFAULT_TTL_SECONDS)
    parser.add_argument("--prod", action="store_true", help="Target real production DB data/ecnu_charger.db")
    parser.add_argument("--allow-prod-write", action="store_true", help="Explicit opt-in required for production writes")
    parser.add_argument("--strict-stop-anomaly", action="store_true", help="Skip DB write completely if any device observation is anomalous")
    parser.add_argument("--target-db", default=None)
    parser.add_argument("--evidence-dir", default=str(DEFAULT_EVIDENCE_DIR))
    parser.add_argument("--log-path", default=str(DEFAULT_LOG_PATH))
    parser.add_argument("--alert-log", default=str(DEFAULT_ALERT_LOG))
    parser.add_argument("--checkpoint-path", default=str(DEFAULT_CHECKPOINT_PATH))
    parser.add_argument("--status-path", default=str(DEFAULT_STATUS_PATH))
    parser.add_argument("--stop-flag", default=str(DEFAULT_STOP_FLAG))
    parser.add_argument("--pid-file", default=str(DEFAULT_PID_FILE))
    parser.add_argument("--auto-backup-dir", default=str(DEFAULT_AUTO_BACKUP_DIR))
    parser.add_argument("--auto-backup-every", type=int, default=12, help="Run WAL-safe backup every N cycles (0=off)")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--live", action="store_true", help="Required for live desktop UIA collection")
    args = parser.parse_args(argv)

    target_db = Path(args.target_db) if args.target_db else (DEFAULT_PROD_DB if args.prod else DEFAULT_SHADOW_DB)
    allow_prod = bool(args.prod and args.allow_prod_write)
    r46w.assert_write_allowed(target_db, allow_prod=allow_prod)
    if args.live and not target_db.is_file():
        print(f"[ERROR] Target DB not found: {target_db}", file=sys.stderr)
        return 2

    if not args.live:
        print(json.dumps({
            "mode": "dry_run_config",
            "production_write_enabled": r46w.PRODUCTION_WRITE_ENABLED,
            "allow_prod": allow_prod,
            "interval_s": args.interval_s,
            "initial_delay_s": args.initial_delay_s,
            "cycles": args.cycles,
            "ttl_seconds": args.ttl_seconds,
            "target_db": str(target_db),
            "log_path": args.log_path,
            "alert_log": args.alert_log,
            "status_path": args.status_path,
            "stop_flag": args.stop_flag,
            "pid_file": args.pid_file,
            "auto_backup_dir": args.auto_backup_dir,
        }, ensure_ascii=False, indent=2))
        return 0

    logger = setup_rotating_logger(Path(args.log_path))
    alert_log = Path(args.alert_log)
    status_path = Path(args.status_path)
    stop_flag = Path(args.stop_flag)
    pid_file = Path(args.pid_file)
    backup_dir = Path(args.auto_backup_dir)
    if stop_flag.exists():
        try:
            stop_flag.unlink()
        except OSError:
            pass
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    started_at_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    status_state: Dict[str, Any] = {
        "state": "RUNNING",
        "pid": os.getpid(),
        "started_at": started_at_iso,
        "updated_at": started_at_iso,
        "interval_s": float(args.interval_s),
        "last_cycle": 0,
        "last_run_id": None,
        "last_success_at": None,
        "next_poll_at": None,
        "last_counts": None,
        "last_error": None,
        "stop_requested": False,
    }
    _write_collector_status(status_path, status_state)

    tasks = r45f.load_verified_tasks()
    conn = sqlite3.connect(str(target_db), timeout=30.0)
    conn.row_factory = sqlite3.Row
    driver = r45f.LiveCodeEntryDriver(evidence_dir=Path(args.evidence_dir))
    exit_code = 0
    try:
        if args.initial_delay_s > 0:
            logger.info(f"scheduler startup delay={args.initial_delay_s}s target={target_db.name}")
            status_state["next_poll_at"] = (datetime.now(timezone.utc) + timedelta(seconds=float(args.initial_delay_s))).strftime("%Y-%m-%dT%H:%M:%SZ")
            status_state["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            _write_collector_status(status_path, status_state)
            if _sleep_interruptible(args.initial_delay_s, stop_flag):
                status_state["state"] = "STOPPED"
                status_state["stop_requested"] = True
                return 0

        driver.start()
        cycle = 0
        while args.cycles == 0 or cycle < args.cycles:
            if _stop_requested(stop_flag):
                status_state["state"] = "STOPPED"
                status_state["stop_requested"] = True
                break
            cycle += 1
            t0 = time.monotonic()
            if args.auto_backup_every > 0 and ((cycle - 1) % args.auto_backup_every == 0):
                try:
                    bak = r46w.create_wal_safe_backup(target_db, backup_dir, label=f"auto_c{cycle}")
                    _prune_old_backups(backup_dir, keep_latest=24)
                    logger.info(f"auto_backup ok file={Path(bak['backup_file']).name} sha={bak['backup_sha256'][:12]}")
                except Exception as bexc:
                    _emit_alert(alert_log, "WARN", "AUTO_BACKUP_FAILED", None, bexc)
                    logger.warning(f"auto_backup_failed err={r46w.mask_digits(bexc)}")

            rid = args.run_id or f"r47-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-c{cycle}"
            status_state["state"] = "RUNNING"
            status_state["last_cycle"] = cycle
            status_state["last_run_id"] = rid
            status_state["next_poll_at"] = None
            status_state["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            _write_collector_status(status_path, status_state)

            out = run_one_cycle(
                conn, tasks, driver.collect_device,
                db_path=target_db, run_id=rid, allow_prod=allow_prod,
                strict_stop_device_on_anomaly=bool(args.strict_stop_anomaly),
                resume=(args.resume and cycle == 1),
                checkpoint_path=Path(args.checkpoint_path), alert_log=alert_log,
                stop_flag=stop_flag,
                ttl_seconds=args.ttl_seconds, logger=logger,
            )
            ws = out["window_stats"]
            now_utc = datetime.now(timezone.utc)
            status_state["updated_at"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            status_state["last_counts"] = out["counts"]
            if int(out["counts"].get("ok") or 0) > 0:
                status_state["last_success_at"] = status_state["updated_at"]
            if int(out["counts"].get("failed") or 0) > 0 or int(out["counts"].get("anomaly_logged") or 0) > 0:
                status_state["state"] = "ERROR"
                status_state["last_error"] = f"c{cycle}: failed={out['counts'].get('failed')} anomaly={out['counts'].get('anomaly_logged')}"
            else:
                status_state["last_error"] = None

            print(json.dumps({
                "cycle": cycle,
                "run_id": rid,
                "counts": out["counts"],
                "window_stats": {
                    "anomalies": ws["anomalies"],
                    "retries": ws["retries"],
                    "recovered": ws["recovered"],
                    "persistent_occlusions": ws["persistent_occlusions"],
                },
                "halted": out["halted_reason"],
                "stopped_gracefully": out["stopped_gracefully"],
            }, ensure_ascii=False), flush=True)
            if out["halted_reason"]:
                status_state["state"] = "HALTED"
                status_state["last_error"] = out["halted_reason"]
                exit_code = 2
                break
            if out["stopped_gracefully"] or _stop_requested(stop_flag):
                status_state["state"] = "STOPPED"
                status_state["stop_requested"] = True
                break
            if args.cycles == 0 or cycle < args.cycles:
                wait = max(0.0, args.interval_s - (time.monotonic() - t0))
                status_state["next_poll_at"] = (now_utc + timedelta(seconds=wait)).strftime("%Y-%m-%dT%H:%M:%SZ")
                _write_collector_status(status_path, status_state)
                if wait > 0 and _sleep_interruptible(wait, stop_flag):
                    status_state["state"] = "STOPPED"
                    status_state["stop_requested"] = True
                    break
        if status_state["state"] not in ("HALTED", "ERROR"):
            status_state["state"] = "STOPPED"
    except Exception as exc:
        status_state["state"] = "ERROR"
        status_state["last_error"] = r46w.mask_digits(exc)
        exit_code = 1
        raise
    finally:
        status_state["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        status_state["next_poll_at"] = None
        _write_collector_status(status_path, status_state)
        driver.close()
        conn.close()
        try:
            if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
