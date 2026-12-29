#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ECNU-Charger Round 4.5F — Unified '输入编码充电' Read-Only Collector & 13-Device Scheduler.

Formal architecture decision:
- Deprecates '常用设备' (favorites) completely for discovery, scheduling, and identity.
- All 13 devices are accessed uniformly via 麦希充 mini-program '输入编码充电'.
- Exact identity comes strictly from frozen data/registry/device_identity_master.json
  and socket_identity_master.json (zero name guessing; banned 15-digit codes blocked).

Safety invariants (non-negotiable):
- NEVER clicks sockets (01..10), amounts (1元/2元/3元/自定义金额), 确认充电, 支付, 启动/停止充电.
- Allowlisted clicks ONLY: '输入编码充电', code Edit box, '我知道了' (only with '按时间计费'),
  close icon '\\ue87e' (modal/drawer), and top-left '首页' (y < 180) to return safely.
- Any forbidden screen keyword, unexpected popup, or identity mismatch aborts immediately.
- Never echoes or logs plaintext 12-16 digit QR codes.
- Never calls init_db(), never modifies data/ecnu_charger.db or mock_history.db.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import hashlib
import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

TOOLS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import device_code_monitor as dcm  # noqa: E402
import round45_uia_pipeline as r45p  # noqa: E402
import single_device_collector as sdc  # noqa: E402

COLLECTOR_VERSION = "round4.5f-unified-code-entry-1.0"
DEFAULT_MASTER_JSON = PROJECT_ROOT / "data" / "registry" / "device_identity_master.json"
DEFAULT_SOCKETS_JSON = PROJECT_ROOT / "data" / "registry" / "socket_identity_master.json"
DEFAULT_PROD_DB = PROJECT_ROOT / "data" / "ecnu_charger.db"
DEFAULT_STAGING_DB = PROJECT_ROOT / "data" / "staging" / "round45f" / "r45f_staging_v5.db"
DEFAULT_EVIDENCE_DIR = PROJECT_ROOT / "data" / "staging" / "round45f" / "live_13"
DEFAULT_SESSION_PS1 = TOOLS_DIR / "r45f_uia_session.ps1"
DEFAULT_TTL_SECONDS = 180
DEFAULT_DEVICE_TIMEOUT_S = 30.0
DEFAULT_IPC_TIMEOUT_S = 15.0
DEFAULT_QUIT_TIMEOUT_S = 2.0
DEFAULT_STDERR_TAIL_LINES = 50
DEFAULT_MIN_CONFIDENCE = 0.90
HIT_OTHER_WINDOW_RETRY_WAIT_S = 2.0
HIT_OTHER_WINDOW_MAX_RETRIES = 2


class SessionIPCError(RuntimeError):
    """Base error for PowerShell UIA session IPC failures."""


class SessionTimeoutError(SessionIPCError):
    """Raised when a session command exceeds its hard timeout."""


class SessionExitedError(SessionIPCError):
    """Raised when the session subprocess exited or closed stdout unexpectedly."""


class SessionEmptyResponseError(SessionIPCError):
    """Raised when the session subprocess returned an empty/blank response."""


class SessionInvalidJsonError(SessionIPCError):
    """Raised when the session subprocess returned invalid or non-object JSON."""

# Explicit allowlist for interactive targets in Round 4.5F
ALLOWED_CLICK_PURPOSES = frozenset({
    "open_code_entry",       # '输入编码充电' on home page
    "focus_code_edit",       # Edit box inside '输入编码' modal
    "dismiss_billing_popup", # '我知道了' ONLY when '按时间计费' popup is visible
    "close_drawer_or_modal", # '\ue87e' icon ONLY on drawer or popup
    "return_home_top",       # '首页' ONLY top-left header (y < 180)
})

# Explicit extra forbidden labels (in addition to sdc.EXTENDED_FORBIDDEN_TAP_KEYWORDS)
FORBIDDEN_CLICK_SUBSTRINGS = tuple(dict.fromkeys(
    sdc.EXTENDED_FORBIDDEN_TAP_KEYWORDS + (
        "￥", "元", "自定义金额", "金额", "充电", "支付", "确认", "启动", "停止", "断电",
        "收费详情", "客服咨询", "扫码用电", "个人中心", "常用设备", "设备地图",
        "联系我们", "不再提示", "点击了解详情", "解锁", "红包",
    )
))

R45F_STAGING_DDL = """
CREATE TABLE IF NOT EXISTS r45f_observations (
    observation_id      TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL,
    device_id           TEXT NOT NULL,
    device_name         TEXT NOT NULL,
    brand               TEXT NOT NULL,
    model               TEXT NOT NULL,
    qr_code_masked      TEXT NOT NULL,
    entry_mode          TEXT NOT NULL CHECK (entry_mode = 'code_input'),
    observed_at         TEXT NOT NULL,
    status              TEXT NOT NULL,
    identity_matched    INTEGER NOT NULL DEFAULT 0,
    code_matched        INTEGER NOT NULL DEFAULT 0,
    name_matched        INTEGER NOT NULL DEFAULT 0,
    sockets_parsed      INTEGER NOT NULL DEFAULT 0,
    free_count          INTEGER,
    occupied_count      INTEGER,
    fault_count         INTEGER,
    unknown_count       INTEGER,
    popup_dismissed     INTEGER NOT NULL DEFAULT 0,
    confidence          REAL,
    needs_review        INTEGER NOT NULL DEFAULT 0,
    is_stale            INTEGER NOT NULL DEFAULT 0,
    error_detail        TEXT,
    screenshot_path     TEXT,
    uia_json_path       TEXT,
    canonical_sha256    TEXT,
    dedup_key           TEXT NOT NULL UNIQUE,
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_r45f_obs_dev_time ON r45f_observations(device_id, observed_at);

CREATE TABLE IF NOT EXISTS r45f_port_observations (
    observation_id      TEXT NOT NULL REFERENCES r45f_observations(observation_id),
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

CREATE TABLE IF NOT EXISTS r45f_device_state (
    device_id               TEXT PRIMARY KEY,
    device_name             TEXT NOT NULL,
    brand                   TEXT NOT NULL,
    model                   TEXT NOT NULL,
    qr_code_masked          TEXT NOT NULL,
    last_attempt_at         TEXT,
    last_success_at         TEXT,
    last_observation_id     TEXT,
    last_status             TEXT,
    last_free_count         INTEGER,
    last_occupied_count     INTEGER,
    needs_review            INTEGER NOT NULL DEFAULT 0,
    consecutive_failures    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS r45f_checkpoints (
    run_id          TEXT NOT NULL,
    device_id       TEXT NOT NULL,
    status          TEXT NOT NULL,
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (run_id, device_id)
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mask_digits(text: str, extra_secret: Optional[str] = None) -> str:
    out = str(text or "")
    if extra_secret:
        out = out.replace(extra_secret, dcm.mask_code(extra_secret))
    return re.sub(r"\b\d{12,16}\b", lambda m: dcm.mask_code(m.group(0)), out)


def validate_r45f_click(purpose: str, label: str, rect: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
    """Fail-closed click validator for Round 4.5F unified code-entry automation."""
    if purpose not in ALLOWED_CLICK_PURPOSES:
        return False, f"disallowed_purpose:{purpose}"
    nm = str(label or "").strip()

    if purpose == "open_code_entry":
        if nm != "输入编码充电":
            return False, f"expected_code_entry_label_got:{nm!r}"
        return True, "ok_open_code_entry"

    if purpose == "focus_code_edit":
        if nm != "ControlType.Edit":
            return False, f"expected_edit_control_got:{nm!r}"
        return True, "ok_focus_code_edit"

    if purpose == "dismiss_billing_popup":
        if nm != "我知道了":
            return False, f"expected_billing_dismiss_got:{nm!r}"
        return True, "ok_dismiss_billing_popup"

    if purpose == "close_drawer_or_modal":
        if nm != "\ue87e":
            return False, f"expected_close_glyph_got:{nm!r}"
        return True, "ok_close_glyph"

    if purpose == "return_home_top":
        if nm != "首页":
            return False, f"expected_home_label_got:{nm!r}"
        top = (rect or {}).get("top")
        if top is None or float(top) >= 180:
            return False, f"home_label_not_top_header:top={top}"
        return True, "ok_return_home_top"

    # Extra defense-in-depth (never reached for valid allowlist cases)
    if re.fullmatch(r"(0[1-9]|[1-9]\d)", nm):
        return False, "socket_click_forbidden"
    for kw in FORBIDDEN_CLICK_SUBSTRINGS:
        if kw in nm:
            return False, f"forbidden_click_keyword:{kw}"
    return False, "unhandled_click"


def clone_schema_v5_staging_db(staging_db: Path, source_prod_db: Path = DEFAULT_PROD_DB) -> None:
    """Create isolated Schema v5 staging copy without ever modifying prod DB or calling init_db()."""
    if r45p.is_protected_prod_db(staging_db):
        raise PermissionError(f"REFUSED_PROD_DB_AS_STAGING: {staging_db}")
    staging_db.parent.mkdir(parents=True, exist_ok=True)
    if not staging_db.exists():
        # Read-only SQLite online backup from prod DB to isolated staging DB
        src = sqlite3.connect(f"file:{source_prod_db}?mode=ro", uri=True)
        dst = sqlite3.connect(str(staging_db))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
    conn = sqlite3.connect(str(staging_db))
    try:
        conn.executescript(R45F_STAGING_DDL)
        conn.commit()
    finally:
        conn.close()


def ensure_r45f_tables(conn: sqlite3.Connection, db_path: Optional[Path] = None) -> None:
    if db_path and r45p.is_protected_prod_db(db_path):
        raise PermissionError(f"REFUSED_R45F_TABLES_ON_PROD: {db_path}")
    conn.executescript(R45F_STAGING_DDL)
    conn.commit()


def load_verified_tasks(
    master_json: Path = DEFAULT_MASTER_JSON,
    sockets_json: Path = DEFAULT_SOCKETS_JSON,
    *,
    include_experimental: bool = False,
) -> List[Dict[str, Any]]:
    """Load verified live collection tasks strictly from authoritative registry (favorites ignored).

    Experimental/unverified device types, port counts (!=10), code formats (!=14 digits),
    or unverified socket directions are hard-excluded from the real collection queue.
    """
    raw_tasks = r45p.load_authoritative_tasks(master_json=master_json, sockets_json=sockets_json)
    tasks: List[Dict[str, Any]] = []
    skipped: List[str] = []
    for t in raw_tasks:
        is_dep, dep_st = dcm.is_deprecated_device_code(t["qr_code"], master_json_path=str(master_json))
        if is_dep:
            raise ValueError(f"Registry contains deprecated code for {t['device_id']}: {dep_st}")
        if not include_experimental and not t.get("collection_capability_verified", False):
            skipped.append(f"{t['device_name']}({t['brand']}/{t['socket_count']}口)")
            continue
        tasks.append(t)
    if skipped:
        print(
            "[WARN] Skipped experimental/unverified devices from live collection queue: "
            + ", ".join(skipped),
            file=sys.stderr,
        )
    if not tasks:
        raise ValueError(
            "NO_VERIFIED_LIVE_DEVICES_IN_REGISTRY: Only 10-port 麦希充/电精灵 14-digit right-to-left devices are verified for live collection."
        )
    return tasks


def validate_code_before_typing(code: str, master_json: Path = DEFAULT_MASTER_JSON) -> Tuple[bool, str]:
    """Reject banned 15-digit codes and any malformed code BEFORE sending keystrokes."""
    s = str(code or "").strip()
    is_dep, dep_st = dcm.is_deprecated_device_code(s, master_json_path=str(master_json))
    if is_dep:
        return False, f"banned_historical_qr_code:{dep_st}"
    ok_fmt, fmt_err = dcm.validate_device_code_format(s, master_json_path=str(master_json))
    if not ok_fmt:
        return False, f"invalid_code_format:{fmt_err}"
    if not re.fullmatch(r"\d{14}", s):
        return False, f"code_must_be_14_digits_got_len_{len(s)}"
    return True, "ok"


def detect_page_state(controls: List[Dict[str, Any]]) -> Tuple[str, Dict[str, Any]]:
    """Classify current page strictly from UIA controls (safety-first)."""
    safe, _reason, matched = sdc.inspect_page_safety(controls)
    if not safe:
        return "forbidden", {"matched": matched}

    names = [str(c.get("name") or "").strip() for c in controls]
    name_set = set(names)

    # Check visible error prompts / unexpected popups
    for nm in names:
        if any(tok in nm for tok in ("设备不存在", "编码错误", "暂无设备", "网络异常", "请重新登录", "登录已过期", "系统繁忙")):
            return "error_popup", {"message": mask_digits(nm)}

    has_billing_popup = "按时间计费" in name_set and "我知道了" in name_set
    has_socket_page = "换插座" in name_set
    has_code_modal = "输入编码" in name_set and any(c.get("type") == "ControlType.Edit" and not c.get("offscreen") for c in controls)
    has_home = "输入编码充电" in name_set and "扫码用电" in name_set and not has_socket_page

    if has_socket_page:
        return "device_socket_page", {"has_billing_popup": has_billing_popup}
    if has_code_modal:
        return "code_entry_modal", {}
    if has_home:
        return "home", {}
    return "unknown", {"control_names_sample": [mask_digits(x) for x in names[:10]]}


def parse_socket_page(
    controls: List[Dict[str, Any]],
    target_task: Dict[str, Any],
) -> Dict[str, Any]:
    """Extract device name, 14-digit code (split across 2 nodes), and sockets 01..10."""
    # Find '换插座' index inside the active device page
    sw_indices = [i for i, c in enumerate(controls) if str(c.get("name") or "").strip() == "换插座"]
    if not sw_indices:
        return {"ok": False, "error": "switch_socket_marker_missing", "ports": {}, "name_matched": False, "code_matched": False}
    sw_idx = sw_indices[-1]

    # Walk backwards up to 6 nodes to recover split QR code + exact device name
    raw_name = ""
    code_candidates: List[str] = []
    header_slice = controls[max(0, sw_idx - 6):sw_idx]
    for c in header_slice:
        nm = str(c.get("name") or "").strip()
        if re.fullmatch(r"\d+", nm):
            code_candidates.append(nm)
        elif nm == target_task["device_name"]:
            raw_name = nm
        elif nm and nm not in ("首页", "麦希充", "\ue7fd", "\ue87e") and not raw_name:
            # Capture actual seen name for honest mismatch reporting (exclude pure glyphs)
            if re.search(r"[\u4e00-\u9fff]", nm):
                raw_name = nm

    reconstructed_code = ""
    if len(code_candidates) >= 2:
        cand = code_candidates[-2] + code_candidates[-1]
        if re.fullmatch(r"\d{14,15}", cand):
            reconstructed_code = cand
    elif len(code_candidates) == 1 and re.fullmatch(r"\d{14,15}", code_candidates[0]):
        reconstructed_code = code_candidates[0]

    # Check if reconstructed code is a banned historical typo
    is_dep, dep_st = dcm.is_deprecated_device_code(reconstructed_code) if reconstructed_code else (False, None)
    name_matched = (raw_name == target_task["device_name"])
    code_matched = (bool(reconstructed_code) and not is_dep and reconstructed_code == target_task["qr_code"])

    # Parse 01..10 strictly between '换插座' and drawer close '\ue87e' (or '预计不超过')
    ports: Dict[int, Dict[str, Any]] = {}
    for i in range(sw_idx + 1, len(controls)):
        nm = str(controls[i].get("name") or "").strip()
        if nm in ("\ue87e", "预计不超过0.00小时", "收费详情") or nm.startswith("预计不超过"):
            break
        if re.fullmatch(r"(0[1-9]|10)", nm):
            pno = int(nm)
            prev_lbl = str(controls[i - 1].get("name") or "").strip() if i > sw_idx + 1 else ""
            if prev_lbl in dcm.LABEL_TO_PORT_STATUS:
                st = dcm.LABEL_TO_PORT_STATUS[prev_lbl]
                ports[pno] = {"raw_label": prev_lbl, "status": st, "confidence": 1.0}
            else:
                ports[pno] = {"raw_label": prev_lbl, "status": "UNKNOWN", "confidence": 0.0}

    unknown_count = sum(1 for v in ports.values() if v["status"] == "UNKNOWN")
    free_count = sum(1 for v in ports.values() if v["status"] == "FREE")
    occ_count = sum(1 for v in ports.values() if v["status"] in ("OCCUPIED", "CHARGING"))
    fault_count = sum(1 for v in ports.values() if v["status"] == "FAULT")
    all_10 = (sorted(ports.keys()) == list(range(1, 11)))
    identity_matched = name_matched and code_matched

    return {
        "ok": identity_matched and all_10 and unknown_count == 0,
        "observed_device_name": raw_name,
        "observed_code_masked": dcm.mask_code(reconstructed_code) if reconstructed_code else "MISSING",
        "banned_code_detected": is_dep,
        "banned_status": dep_st,
        "name_matched": name_matched,
        "code_matched": code_matched,
        "identity_matched": identity_matched,
        "ports_count": len(ports),
        "all_10_present": all_10,
        "free_count": free_count,
        "occupied_count": occ_count,
        "fault_count": fault_count,
        "unknown_count": unknown_count,
        "confidence": 1.0 if (all_10 and unknown_count == 0) else (0.5 if len(ports) >= 8 else 0.0),
        "ports": ports,
        "error": None if (identity_matched and all_10 and unknown_count == 0) else (
            f"banned_code:{dep_st}" if is_dep else
            f"name_mismatch(got={raw_name!r},exp={target_task['device_name']!r})" if not name_matched else
            f"code_mismatch(got={dcm.mask_code(reconstructed_code) if reconstructed_code else 'MISSING'},exp={target_task['qr_code_masked']})" if not code_matched else
            f"sockets_incomplete(count={len(ports)},unknown={unknown_count})"
        ),
    }


def compute_is_stale(observed_at: Optional[str], now_dt: Optional[datetime] = None, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> bool:
    """Explicit staleness check: never treat expired observations as realtime."""
    if not observed_at:
        return True
    try:
        norm = observed_at[:-1] + "+00:00" if observed_at.endswith("Z") else observed_at
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            return True
        now = now_dt or datetime.now(timezone.utc)
        return (now - dt.astimezone(timezone.utc)).total_seconds() > ttl_seconds
    except Exception:
        return True


def _persist_observation(
    conn: sqlite3.Connection,
    task: Dict[str, Any],
    run_id: str,
    result: Dict[str, Any],
    now_dt: Optional[datetime] = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> Dict[str, Any]:
    now_dt = now_dt or datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    obs_at = result.get("observed_at") or now_iso
    ports = result.get("ports") or {}
    c_sha = None
    if result.get("ports_count") == 10:
        norm_for_sha = [
            {"port_label": f"{p:02d}", "raw_label": ports[p]["raw_label"], "status": ports[p]["status"]}
            for p in range(1, 11)
        ]
        c_sha = dcm.compute_target_ports_canonical_sha256(task["device_id"], norm_for_sha, device_name=task["device_name"])

    dedup_raw = json.dumps({
        "d": task["device_id"], "t": obs_at, "s": result["status"], "sha": c_sha, "m": "code_input",
    }, sort_keys=True)
    dkey = hashlib.sha256(dedup_raw.encode("utf-8")).hexdigest()
    dup = conn.execute("SELECT observation_id FROM r45f_observations WHERE dedup_key = ?", (dkey,)).fetchone()
    if dup:
        return {"duplicate": True, "observation_id": dup[0]}

    obs_id = f"r45f-{task['device_id']}-{uuid.uuid4().hex[:10]}"
    stale = 1 if compute_is_stale(obs_at, now_dt=now_dt, ttl_seconds=ttl_seconds) else 0
    needs_review = 1 if (result.get("needs_review") or result["status"] != "OK") else 0
    err_masked = mask_digits(result.get("error") or "", task["qr_code"])

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO r45f_observations ("
            " observation_id, run_id, device_id, device_name, brand, model, qr_code_masked, entry_mode,"
            " observed_at, status, identity_matched, code_matched, name_matched, sockets_parsed,"
            " free_count, occupied_count, fault_count, unknown_count, popup_dismissed, confidence,"
            " needs_review, is_stale, error_detail, screenshot_path, uia_json_path, canonical_sha256,"
            " dedup_key, created_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                obs_id, run_id, task["device_id"], task["device_name"], task["brand"], task["model"],
                task["qr_code_masked"], "code_input", obs_at, result["status"],
                1 if result.get("identity_matched") else 0,
                1 if result.get("code_matched") else 0,
                1 if result.get("name_matched") else 0,
                int(result.get("ports_count") or 0),
                result.get("free_count"), result.get("occupied_count"),
                result.get("fault_count"), result.get("unknown_count"),
                1 if result.get("popup_dismissed") else 0,
                result.get("confidence"), needs_review, stale, err_masked,
                result.get("screenshot_path"), result.get("uia_json_path"),
                c_sha, dkey, now_iso,
            ),
        )
        for pno, pinfo in sorted(ports.items()):
            spec = task["sockets"][int(pno) - 1]
            conn.execute(
                "INSERT INTO r45f_port_observations "
                "(observation_id, socket_id, device_id, port_no, physical_direction, raw_label, status, confidence, needs_review) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    obs_id, spec["socket_id"], task["device_id"], int(pno), spec["physical_direction"],
                    pinfo["raw_label"], pinfo["status"], pinfo["confidence"],
                    1 if pinfo["status"] == "UNKNOWN" else 0,
                ),
            )
        prev_st = conn.execute(
            "SELECT last_success_at, consecutive_failures FROM r45f_device_state WHERE device_id = ?",
            (task["device_id"],),
        ).fetchone()
        if result["status"] == "OK":
            last_succ = obs_at
            fails = 0
        else:
            last_succ = prev_st[0] if prev_st else None
            fails = (int(prev_st[1]) if prev_st else 0) + 1
        conn.execute(
            "INSERT OR REPLACE INTO r45f_device_state ("
            " device_id, device_name, brand, model, qr_code_masked, last_attempt_at, last_success_at,"
            " last_observation_id, last_status, last_free_count, last_occupied_count, needs_review, consecutive_failures"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                task["device_id"], task["device_name"], task["brand"], task["model"],
                task["qr_code_masked"], now_iso, last_succ, obs_id, result["status"],
                result.get("free_count"), result.get("occupied_count"), needs_review, fails,
            ),
        )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    return {"duplicate": False, "observation_id": obs_id, "is_stale": bool(stale)}


class LiveCodeEntryDriver:
    """Persistent single-PowerShell driver strictly executing the 9-step read-only code-entry flow."""

    def __init__(
        self,
        session_ps1: Path = DEFAULT_SESSION_PS1,
        evidence_dir: Path = DEFAULT_EVIDENCE_DIR,
        window_title: str = "麦希充",
        retry_wait_s: float = HIT_OTHER_WINDOW_RETRY_WAIT_S,
        max_hit_other_window_retries: int = HIT_OTHER_WINDOW_MAX_RETRIES,
        ipc_timeout_s: float = DEFAULT_IPC_TIMEOUT_S,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ):
        self.session_ps1 = session_ps1
        self.evidence_dir = evidence_dir
        self.window_title = window_title
        self.retry_wait_s = retry_wait_s
        self.max_hit_other_window_retries = max_hit_other_window_retries
        self.ipc_timeout_s = float(ipc_timeout_s)
        self._sleep_fn = sleep_fn or time.sleep
        self.proc: Optional[subprocess.Popen[str]] = None
        self._io_proc: Optional[subprocess.Popen[str]] = None
        self._io_lock = threading.Lock()
        self._stdout_q: "queue.Queue[Optional[str]]" = queue.Queue()
        self._stderr_lock = threading.Lock()
        self._stderr_tail: "collections.deque[str]" = collections.deque(maxlen=DEFAULT_STDERR_TAIL_LINES)
        self._stdout_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._reset_window_metrics()

    def _reset_window_metrics(self) -> None:
        self._window_anomalies = 0
        self._click_retries = 0
        self._click_recoveries = 0
        self._blocker_events: List[Dict[str, Any]] = []

    def _window_metrics_snapshot(self) -> Dict[str, Any]:
        return {
            "window_anomalies": self._window_anomalies,
            "hit_other_window_retries": self._click_retries,
            "hit_other_window_recovered": self._click_recoveries,
            "blocker_events": [dict(ev) for ev in self._blocker_events],
        }

    @staticmethod
    def _sanitize_blocker(blocker: Any) -> Dict[str, Any]:
        if not isinstance(blocker, dict):
            return {}
        out: Dict[str, Any] = {}
        for k in (
            "hit_hwnd", "hit_root_hwnd", "hit_pid", "hit_proc", "hit_class",
            "hit_root_class", "hit_title", "hit_rect", "is_known_overlay",
            "target_hwnd", "target_x", "target_y", "target_rect",
        ):
            if k not in blocker:
                continue
            v = blocker[k]
            out[k] = mask_digits(v) if isinstance(v, str) else v
        return out

    @staticmethod
    def _relocate_target_rect(
        purpose: str,
        label: str,
        ctls: List[Dict[str, Any]],
        fallback_rect: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        state, info = detect_page_state(ctls)
        if state == "forbidden":
            raise PermissionError(f"CLICK_BLOCKED:forbidden_page_on_retry:{mask_digits(json.dumps(info, ensure_ascii=False))}")
        if purpose == "open_code_entry":
            for c in ctls:
                r = c.get("rect") or {}
                if (
                    c.get("name", "").strip() == "输入编码充电"
                    and not c.get("offscreen")
                    and r.get("top") is not None and r.get("bottom") is not None
                    and r["top"] > 120 and r["bottom"] < 875
                ):
                    return r
            return None
        if purpose == "focus_code_edit":
            if state != "code_entry_modal":
                return None
            for c in ctls:
                if c.get("type") == "ControlType.Edit" and not c.get("offscreen") and isinstance(c.get("rect"), dict):
                    return c["rect"]
            return None
        if purpose == "dismiss_billing_popup":
            if not info.get("has_billing_popup"):
                return None
            for c in ctls:
                if c.get("name", "").strip() == "我知道了" and not c.get("offscreen") and isinstance(c.get("rect"), dict):
                    return c["rect"]
            return None
        if purpose == "close_drawer_or_modal":
            fb_top = (fallback_rect or {}).get("top", 0)
            cands = [c for c in ctls if c.get("name") == "\ue87e" and not c.get("offscreen") and isinstance(c.get("rect"), dict)]
            if fb_top > 600:
                lower = [c for c in cands if (c["rect"].get("top") or 0) > 600]
                if lower:
                    return lower[0]["rect"]
            return cands[0]["rect"] if cands else None
        if purpose == "return_home_top":
            for c in ctls:
                r = c.get("rect") or {}
                if c.get("name", "").strip() == "首页" and not c.get("offscreen") and (r.get("top") or 999) < 180:
                    return r
            return None
        return fallback_rect

    @staticmethod
    def _click_point(purpose: str, rect: Dict[str, Any]) -> Tuple[int, int]:
        cx = int(rect["left"] + min(120, max(10, (rect["right"] - rect["left"]) / 2))) if purpose == "focus_code_edit" else int((rect["left"] + rect["right"]) / 2)
        cy = int((rect["top"] + rect["bottom"]) / 2)
        return cx, cy

    def _safe_click(
        self,
        purpose: str,
        label: str,
        rect: Dict[str, Any],
        *,
        retry_sleep_fn: Optional[Callable[[float], None]] = None,
    ) -> Dict[str, Any]:
        sleep_fn = retry_sleep_fn or self._sleep_fn
        cur_rect = rect
        max_attempts = 1 + max(0, int(self.max_hit_other_window_retries))
        pending_events: List[Dict[str, Any]] = []

        for attempt in range(1, max_attempts + 1):
            ok, reason = validate_r45f_click(purpose, label, cur_rect)
            if not ok:
                raise PermissionError(f"CLICK_BLOCKED:{reason}")
            cx, cy = self._click_point(purpose, cur_rect)
            res = self._send({"cmd": "click", "x": cx, "y": cy})
            if res.get("ok"):
                if pending_events:
                    self._click_recoveries += 1
                    for ev in pending_events:
                        ev["recovered"] = True
                        ev["recovered_on_attempt"] = attempt
                return res

            err = str(res.get("error") or "unknown_click_error")
            if err != "hit_other_window":
                # Strictly NO retries for any non-hit_other_window error!
                raise RuntimeError(f"click_failed({purpose}):{mask_digits(err)}")

            blocker = self._sanitize_blocker(res.get("blocker"))
            self._window_anomalies += 1
            is_final = (attempt >= max_attempts)
            ev = {
                "ts": utc_now_iso(),
                "purpose": purpose,
                "attempt": attempt,
                "max_attempts": max_attempts,
                "wait_s": 0.0 if is_final else float(self.retry_wait_s),
                "persistent": is_final,
                "recovered": False,
                "target_x": cx,
                "target_y": cy,
                "blocker": blocker,
            }
            self._blocker_events.append(ev)
            pending_events.append(ev)

            if is_final:
                b_txt = mask_digits(json.dumps(blocker, ensure_ascii=False, separators=(",", ":")))
                raise RuntimeError(
                    f"click_failed({purpose}):hit_other_window:persistent=true,attempts={attempt},blocker={b_txt}"
                )

            self._click_retries += 1
            sleep_fn(self.retry_wait_s)

            # Before retrying, re-verify window rect, visibility, foreground state, and target safety.
            probe = self._send({"cmd": "probe", "include_empty_edits": (purpose == "focus_code_edit")})
            if not probe.get("ok"):
                raise RuntimeError(f"click_failed({purpose}):probe_failed_on_retry:{mask_digits(probe.get('error'))}")
            if probe.get("is_minimized"):
                raise RuntimeError(f"click_failed({purpose}):window_minimized_on_retry")
            if probe.get("is_visible") is False:
                raise RuntimeError(f"click_failed({purpose}):window_not_visible_on_retry")
            if probe.get("is_foreground") is False:
                raise RuntimeError(f"click_failed({purpose}):not_foreground_on_retry")

            new_rect = self._relocate_target_rect(purpose, label, probe.get("controls", []), cur_rect)
            if not new_rect:
                raise RuntimeError(f"click_failed({purpose}):target_missing_on_retry")
            ok_r, reason_r = validate_r45f_click(purpose, label, new_rect)
            if not ok_r:
                raise PermissionError(f"CLICK_BLOCKED:{reason_r}")
            ncx, ncy = self._click_point(purpose, new_rect)
            wr = probe.get("win32_rect")
            if isinstance(wr, dict) and all(wr.get(k) is not None for k in ("left", "top", "right", "bottom")):
                if ncx < wr["left"] or ncx > wr["right"] or ncy < wr["top"] or ncy > wr["bottom"]:
                    raise RuntimeError(f"click_failed({purpose}):point_outside_window_on_retry")
            cur_rect = new_rect

        raise RuntimeError(f"click_failed({purpose}):hit_other_window:exhausted")

    def _attach_io_threads(self, proc: subprocess.Popen[str]) -> None:
        self._stdout_q = queue.Queue()
        with self._stderr_lock:
            self._stderr_tail.clear()
        self._io_proc = proc

        def _read_stdout() -> None:
            try:
                assert proc.stdout is not None
                for ln in iter(proc.stdout.readline, ""):
                    self._stdout_q.put(ln)
            except Exception as exc:
                with self._stderr_lock:
                    self._stderr_tail.append(f"[stdout_reader_error] {mask_digits(exc)}")
            finally:
                self._stdout_q.put(None)

        def _read_stderr() -> None:
            try:
                assert proc.stderr is not None
                for ln in iter(proc.stderr.readline, ""):
                    cleaned = mask_digits(ln.rstrip("\r\n"))
                    if cleaned:
                        with self._stderr_lock:
                            self._stderr_tail.append(cleaned)
            except Exception:
                pass

        self._stdout_thread = threading.Thread(target=_read_stdout, name="r45f-stdout", daemon=True)
        self._stderr_thread = threading.Thread(target=_read_stderr, name="r45f-stderr", daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _stderr_summary(self, max_chars: int = 400) -> str:
        with self._stderr_lock:
            txt = " | ".join(self._stderr_tail)
        return mask_digits(txt[-max_chars:]) if txt else ""

    def _cleanup_proc(self, *, force: bool = False) -> None:
        with self._io_lock:
            proc = self.proc
            stdout_t = self._stdout_thread
            stderr_t = self._stderr_thread
            self.proc = None
            self._io_proc = None
            self._stdout_thread = None
            self._stderr_thread = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            if not force:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=3.0)
                except Exception:
                    pass
        else:
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
        for t in (stdout_t, stderr_t):
            if t is not None and t.is_alive():
                t.join(timeout=0.5)
        for st in (proc.stdout, proc.stderr):
            if st is not None:
                try:
                    st.close()
                except Exception:
                    pass

    def start(self) -> None:
        self._cleanup_proc(force=True)
        proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(self.session_ps1), "-WindowTitle", self.window_title],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        self.proc = proc
        self._attach_io_threads(proc)
        try:
            pong = self._send({"cmd": "ping"}, timeout_s=self.ipc_timeout_s)
            if not pong.get("ok"):
                raise SessionIPCError(f"ps1 ping failed: {mask_digits(pong)}")
        except Exception:
            self._cleanup_proc(force=True)
            raise

    def close(self) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.poll() is None:
                self._send({"cmd": "quit"}, timeout_s=DEFAULT_QUIT_TIMEOUT_S)
        except Exception:
            pass
        finally:
            self._cleanup_proc(force=False)

    def _send(self, obj: Dict[str, Any], *, timeout_s: Optional[float] = None) -> Dict[str, Any]:
        proc = self.proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            raise SessionExitedError("Driver not started")
        if self._io_proc is not proc:
            self._attach_io_threads(proc)
        cmd_name = str(obj.get("cmd") or "unknown")
        eff_timeout = float(self.ipc_timeout_s if timeout_s is None else timeout_s)
        if eff_timeout <= 0:
            raise ValueError(f"ipc timeout must be > 0, got {eff_timeout}")

        rc = proc.poll()
        if rc is not None:
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=0.3)
            err_tail = self._stderr_summary()
            self._cleanup_proc(force=True)
            raise SessionExitedError(
                f"r45f_uia_session.ps1 already exited (rc={rc}) before cmd={cmd_name}"
                + (f" stderr={err_tail}" if err_tail else "")
            )

        payload = json.dumps(obj, ensure_ascii=False) + "\n"
        try:
            proc.stdin.write(payload)
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=0.3)
            err_tail = self._stderr_summary()
            rc_after = proc.poll()
            self._cleanup_proc(force=True)
            raise SessionExitedError(
                f"Failed writing cmd={cmd_name} to r45f_uia_session.ps1 (rc={rc_after}): {mask_digits(exc)}"
                + (f" stderr={err_tail}" if err_tail else "")
            ) from exc

        try:
            line = self._stdout_q.get(timeout=eff_timeout)
        except queue.Empty as exc:
            rc_now = proc.poll()
            if rc_now is not None:
                if self._stderr_thread is not None:
                    self._stderr_thread.join(timeout=0.3)
                err_tail = self._stderr_summary()
                self._cleanup_proc(force=True)
                raise SessionExitedError(
                    f"r45f_uia_session.ps1 exited without output (rc={rc_now}) cmd={cmd_name}"
                    + (f" stderr={err_tail}" if err_tail else "")
                ) from exc
            self._cleanup_proc(force=True)
            err_tail = self._stderr_summary()
            raise SessionTimeoutError(
                f"r45f_uia_session.ps1 timeout after {eff_timeout:.1f}s cmd={cmd_name}"
                + (f" stderr={err_tail}" if err_tail else "")
            ) from exc

        if line is None:
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=0.3)
            err_tail = self._stderr_summary()
            rc_eof = proc.poll()
            self._cleanup_proc(force=True)
            raise SessionExitedError(
                f"EOF from r45f_uia_session.ps1 (rc={rc_eof}) cmd={cmd_name}"
                + (f" stderr={err_tail}" if err_tail else "")
            )

        cleaned = line.lstrip("\ufeff").strip()
        if not cleaned:
            err_tail = self._stderr_summary()
            self._cleanup_proc(force=True)
            raise SessionEmptyResponseError(
                f"Empty response from r45f_uia_session.ps1 cmd={cmd_name}"
                + (f" stderr={err_tail}" if err_tail else "")
            )

        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            err_tail = self._stderr_summary()
            snippet = mask_digits(cleaned[:200])
            self._cleanup_proc(force=True)
            raise SessionInvalidJsonError(
                f"Invalid JSON from r45f_uia_session.ps1 cmd={cmd_name}: {snippet!r} ({exc.msg})"
                + (f" stderr={err_tail}" if err_tail else "")
            ) from exc
        if not isinstance(parsed, dict):
            err_tail = self._stderr_summary()
            self._cleanup_proc(force=True)
            raise SessionInvalidJsonError(
                f"Non-object JSON from r45f_uia_session.ps1 cmd={cmd_name}: {type(parsed).__name__}"
                + (f" stderr={err_tail}" if err_tail else "")
            )
        return parsed

    def _recover_to_home(self) -> bool:
        for _ in range(4):
            p = self._send({"cmd": "probe", "include_empty_edits": True})
            if not p.get("ok"):
                return False
            ctls = p.get("controls", [])
            state, info = detect_page_state(ctls)
            if state == "forbidden":
                return False
            if state == "home":
                return True
            if state == "device_socket_page":
                if info.get("has_billing_popup"):
                    know = next((c for c in ctls if c.get("name") == "我知道了" and not c.get("offscreen")), None)
                    if know:
                        self._safe_click("dismiss_billing_popup", "我知道了", know["rect"])
                        time.sleep(0.5)
                        continue
                close_x = [c for c in ctls if c.get("name") == "\ue87e" and not c.get("offscreen") and c["rect"].get("top", 0) > 600]
                if close_x:
                    self._safe_click("close_drawer_or_modal", "\ue87e", close_x[0]["rect"])
                    time.sleep(0.4)
                    continue
                home_top = [c for c in ctls if c.get("name") == "首页" and not c.get("offscreen") and c["rect"].get("top", 999) < 180]
                if home_top:
                    self._safe_click("return_home_top", "首页", home_top[0]["rect"])
                    time.sleep(0.9)
                    continue
            if state in ("code_entry_modal", "error_popup"):
                close_x = [c for c in ctls if c.get("name") == "\ue87e" and not c.get("offscreen")]
                if close_x:
                    self._safe_click("close_drawer_or_modal", "\ue87e", close_x[0]["rect"])
                    time.sleep(0.4)
                    continue
            time.sleep(0.4)
        return False

    def collect_device(self, task: Dict[str, Any]) -> Dict[str, Any]:
        self._reset_window_metrics()
        # Step 0: Registry & blacklist check BEFORE touching UI
        ok_code, code_err = validate_code_before_typing(task["qr_code"])
        if not ok_code:
            return {"status": "BANNED_OR_INVALID_CODE", "error": code_err, "needs_review": True, "ports": {}, "ports_count": 0, **self._window_metrics_snapshot()}

        try:
            return self._collect_device_inner(task)
        except RuntimeError as exc:
            msg = str(exc)
            if msg.startswith("click_failed("):
                st = "WINDOW_OCCLUDED" if ":hit_other_window" in msg else "CLICK_FAILED"
                return {
                    "status": st,
                    "error": mask_digits(msg, task["qr_code"]),
                    "needs_review": True,
                    "ports": {},
                    "ports_count": 0,
                    **self._window_metrics_snapshot(),
                }
            raise

    def _collect_device_inner(self, task: Dict[str, Any]) -> Dict[str, Any]:
        dev_dir = self.evidence_dir / task["device_id"]
        dev_dir.mkdir(parents=True, exist_ok=True)
        popup_dismissed = False

        # Step 1: Ensure we are cleanly on 'home'
        if not self._recover_to_home():
            return {"status": "NAV_HOME_FAILED", "error": "could_not_reach_home_safely", "needs_review": True, "ports": {}, "ports_count": 0, **self._window_metrics_snapshot()}

        p_home = self._send({"cmd": "probe", "include_empty_edits": False})
        def _find_visible_entry(probe_doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            for c in probe_doc.get("controls", []):
                if c.get("name", "").strip() == "输入编码充电" and not c.get("offscreen"):
                    r = c.get("rect") or {}
                    if r.get("bottom") is not None and r.get("top") is not None and r["bottom"] < 875 and r["top"] > 120:
                        return c
            return None

        entry = _find_visible_entry(p_home)
        if not entry:
            # Self-heal if home scroll offset reset (banner pushes 输入编码充电 behind bottom nav bar)
            wr = p_home.get("win32_rect") or {}
            sx = int((wr.get("left", 1420) + wr.get("right", 1970)) / 2)
            sy = int((wr.get("top", 20) + wr.get("bottom", 1000)) / 2)
            for _ in range(4):
                sres = self._send({"cmd": "scroll", "x": sx, "y": sy, "delta": -240})
                if not sres.get("ok") and sres.get("error") == "hit_other_window":
                    self._window_anomalies += 1
                    self._blocker_events.append({
                        "ts": utc_now_iso(),
                        "purpose": "scroll_home",
                        "attempt": 1,
                        "max_attempts": 1,
                        "wait_s": 0.0,
                        "persistent": False,
                        "recovered": False,
                        "target_x": sx,
                        "target_y": sy,
                        "blocker": self._sanitize_blocker(sres.get("blocker")),
                    })
                time.sleep(0.35)
                p_home = self._send({"cmd": "probe", "include_empty_edits": False})
                entry = _find_visible_entry(p_home)
                if entry:
                    break
        if not entry:
            return {"status": "ENTRY_NOT_FOUND", "error": "code_entry_button_missing", "needs_review": True, "ports": {}, "ports_count": 0, **self._window_metrics_snapshot()}
        self._safe_click("open_code_entry", "输入编码充电", entry["rect"])

        # Step 2: Poll up to 4.5s for code-entry modal to open (mini-program animation takes ~0.8-1.5s)
        p_modal = None
        st_m = "home"
        info_m: Dict[str, Any] = {}
        for _ in range(10):
            time.sleep(0.45)
            p_modal = self._send({"cmd": "probe", "include_empty_edits": True})
            st_m, info_m = detect_page_state(p_modal.get("controls", []))
            if st_m in ("code_entry_modal", "forbidden", "error_popup"):
                break
        if st_m == "forbidden":
            return {"status": "SAFETY_ABORT", "error": str(info_m), "needs_review": True, "ports": {}, "ports_count": 0, **self._window_metrics_snapshot()}
        if st_m != "code_entry_modal":
            self._recover_to_home()
            return {"status": "MODAL_NOT_OPENED", "error": f"expected_modal_got_{st_m}", "needs_review": True, "ports": {}, "ports_count": 0, **self._window_metrics_snapshot()}

        edits = [c for c in p_modal.get("controls", []) if c.get("type") == "ControlType.Edit" and not c.get("offscreen")]
        if not edits:
            self._recover_to_home()
            return {"status": "EDIT_BOX_MISSING", "error": "no_visible_edit", "needs_review": True, "ports": {}, "ports_count": 0, **self._window_metrics_snapshot()}

        # Step 3: Focus Edit box & send 14 numeric keystrokes (auto-submits on 14th digit)
        self._safe_click("focus_code_edit", "ControlType.Edit", edits[0]["rect"])
        time.sleep(0.25)
        t_res = self._send({"cmd": "type_digits", "digits": task["qr_code"], "method": "keybd_digits"})
        if not t_res.get("ok"):
            self._recover_to_home()
            return {"status": "TYPE_FAILED", "error": str(t_res.get("error")), "needs_review": True, "ports": {}, "ports_count": 0, **self._window_metrics_snapshot()}

        # Step 4: Poll up to 8s for hydrated device_socket_page (wait until billing popup OR 10 sockets appear!)
        p_dev = None
        st_d = "unknown"
        info_d: Dict[str, Any] = {}
        for _ in range(16):
            time.sleep(0.5)
            p_dev = self._send({"cmd": "probe", "include_empty_edits": False})
            st_d, info_d = detect_page_state(p_dev.get("controls", []))
            if st_d in ("forbidden", "error_popup"):
                break
            if st_d == "device_socket_page":
                if info_d.get("has_billing_popup"):
                    break
                tmp_parsed = parse_socket_page(p_dev.get("controls", []), task)
                if tmp_parsed["ports_count"] == 10:
                    break

        if st_d == "forbidden":
            return {"status": "SAFETY_ABORT", "error": str(info_d), "needs_review": True, "ports": {}, "ports_count": 0, **self._window_metrics_snapshot()}
        if st_d != "device_socket_page":
            shot_err = str(dev_dir / "error_state.png")
            self._send({"cmd": "screenshot", "path": shot_err, "bring_front": False})
            self._recover_to_home()
            return {
                "status": "QUERY_FAILED" if st_d == "error_popup" else "PAGE_TIMEOUT",
                "error": f"state={st_d},info={mask_digits(json.dumps(info_d, ensure_ascii=False))}",
                "screenshot_path": shot_err,
                "needs_review": True,
                "ports": {},
                "ports_count": 0,
                **self._window_metrics_snapshot(),
            }

        # Step 5 & 6: Handle '按时间计费' popup via '我知道了' ONLY (wait for slide-up animation to finish)
        if info_d.get("has_billing_popup"):
            know = None
            for _ in range(8):
                know = next(
                    (c for c in p_dev.get("controls", [])
                     if c.get("name", "").strip() == "我知道了" and not c.get("offscreen")
                     and (c.get("rect") or {}).get("top") is not None),
                    None,
                )
                if know:
                    break
                time.sleep(0.35)
                p_dev = self._send({"cmd": "probe", "include_empty_edits": False})
                st_tmp, info_tmp = detect_page_state(p_dev.get("controls", []))
                if st_tmp == "forbidden":
                    return {"status": "SAFETY_ABORT", "error": str(info_tmp), "needs_review": True, "ports": {}, "ports_count": 0, **self._window_metrics_snapshot()}
                if st_tmp == "device_socket_page" and not info_tmp.get("has_billing_popup"):
                    know = None
                    break
            if know:
                self._safe_click("dismiss_billing_popup", "我知道了", know["rect"])
                popup_dismissed = True
                time.sleep(0.6)
                p_dev = self._send({"cmd": "probe", "include_empty_edits": False})
                st_after, info_after = detect_page_state(p_dev.get("controls", []))
                if st_after == "forbidden":
                    return {"status": "SAFETY_ABORT", "error": str(info_after), "needs_review": True, "ports": {}, "ports_count": 0, **self._window_metrics_snapshot()}
                if st_after != "device_socket_page":
                    self._recover_to_home()
                    return {"status": "UNEXPECTED_AFTER_POPUP", "error": f"got_{st_after}", "needs_review": True, "ports": {}, "ports_count": 0, **self._window_metrics_snapshot()}
            elif info_d.get("has_billing_popup"):
                # Re-check whether popup is still blocking sockets or already closed
                st_re, info_re = detect_page_state(p_dev.get("controls", []))
                if st_re == "device_socket_page" and info_re.get("has_billing_popup"):
                    self._recover_to_home()
                    return {"status": "POPUP_DISMISS_FAILED", "error": "know_button_missing_after_wait", "needs_review": True, "ports": {}, "ports_count": 0, **self._window_metrics_snapshot()}

        # Step 7 & 8: Save clean screenshot, masked UIA JSON, capture time, and parse 01..10
        obs_at = p_dev.get("captured_at") or utc_now_iso()
        shot_path = str(dev_dir / "clean_sockets.png")
        uia_path = str(dev_dir / "clean_sockets_uia.json")
        self._send({"cmd": "screenshot", "path": shot_path, "bring_front": False})
        Path(uia_path).write_text(mask_digits(json.dumps(p_dev, ensure_ascii=False, indent=2), task["qr_code"]), encoding="utf-8")

        parsed = parse_socket_page(p_dev.get("controls", []), task)

        # Step 9: Safely return home for the next device
        returned_ok = self._recover_to_home()

        if parsed["banned_code_detected"]:
            status = "SAFETY_ABORT"
        elif not parsed["identity_matched"]:
            status = "IDENTITY_MISMATCH"
        elif not parsed["ok"]:
            status = "NEEDS_REVIEW"
        elif not returned_ok:
            status = "RETURN_HOME_FAILED"
        else:
            status = "OK"

        return {
            **parsed,
            "status": status,
            "observed_at": obs_at,
            "popup_dismissed": popup_dismissed,
            "returned_home": returned_ok,
            "needs_review": (status != "OK"),
            "screenshot_path": shot_path,
            "uia_json_path": uia_path,
            "control_count": p_dev.get("total_descendants", 0),
            **self._window_metrics_snapshot(),
        }


def run_scheduler_cycle(
    conn: sqlite3.Connection,
    tasks: List[Dict[str, Any]],
    collect_fn: Callable[[Dict[str, Any]], Dict[str, Any]],
    *,
    run_id: Optional[str] = None,
    resume: bool = False,
    device_timeout_s: float = DEFAULT_DEVICE_TIMEOUT_S,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    staging_db_path: Optional[Path] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> Dict[str, Any]:
    """Unified 13-device scheduler with timeout, failure isolation, resume, dedup & staleness."""
    ensure_r45f_tables(conn, db_path=staging_db_path)
    run_id = run_id or f"r45f-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
    now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    done_ids = set()
    if resume:
        done_ids = {
            r[0] for r in conn.execute(
                "SELECT device_id FROM r45f_checkpoints WHERE run_id = ? AND status IN ('OK', 'DUPLICATE')",
                (run_id,),
            ).fetchall()
        }

    results: List[Dict[str, Any]] = []
    halted_reason = None
    counts = {"total": len(tasks), "skipped_resume": 0, "ok": 0, "needs_review": 0, "duplicate": 0, "failed": 0}

    for task in tasks:
        did = task["device_id"]
        if did in done_ids:
            counts["skipped_resume"] += 1
            continue

        # Pre-flight banned QR check inside scheduler too
        ok_code, code_err = validate_code_before_typing(task["qr_code"])
        if not ok_code:
            res = {"status": "BANNED_OR_INVALID_CODE", "error": code_err, "needs_review": True, "ports": {}, "ports_count": 0}
        else:
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                    fut = ex.submit(collect_fn, task)
                    res = fut.result(timeout=device_timeout_s)
            except concurrent.futures.TimeoutError:
                res = {"status": "TIMEOUT", "error": f"timeout_after_{device_timeout_s}s", "needs_review": True, "ports": {}, "ports_count": 0}
            except Exception as exc:
                res = {"status": "ERROR", "error": mask_digits(str(exc), task["qr_code"]), "needs_review": True, "ports": {}, "ports_count": 0}

        persist = _persist_observation(conn, task, run_id, res, now_dt=now_fn(), ttl_seconds=ttl_seconds)
        if persist["duplicate"]:
            counts["duplicate"] += 1
            ck = "DUPLICATE"
        elif res["status"] == "OK":
            counts["ok"] += 1
            ck = "OK"
        elif res["status"] in ("NEEDS_REVIEW", "IDENTITY_MISMATCH", "BANNED_OR_INVALID_CODE"):
            counts["needs_review"] += 1
            ck = "NEEDS_REVIEW"
        else:
            counts["failed"] += 1
            ck = "FAILED"

        conn.execute(
            "INSERT OR REPLACE INTO r45f_checkpoints (run_id, device_id, status, attempts, last_error, updated_at) VALUES (?,?,?,?,?,?)",
            (run_id, did, ck, 1, mask_digits(res.get("error") or "", task["qr_code"]), utc_now_iso()),
        )
        conn.commit()
        results.append({
            "device_id": did,
            "device_name": task["device_name"],
            "brand": task["brand"],
            "model": task["model"],
            "qr_code_masked": task["qr_code_masked"],
            "status": res["status"],
            "identity_matched": res.get("identity_matched", False),
            "name_matched": res.get("name_matched", False),
            "code_matched": res.get("code_matched", False),
            "ports_count": res.get("ports_count", 0),
            "free_count": res.get("free_count"),
            "occupied_count": res.get("occupied_count"),
            "popup_dismissed": res.get("popup_dismissed", False),
            "needs_review": bool(res.get("needs_review") or res["status"] != "OK"),
            "duplicate": persist["duplicate"],
            "is_stale": persist.get("is_stale", False),
            "observed_at": res.get("observed_at"),
            "error": mask_digits(res.get("error") or "", task["qr_code"]),
            "ports": res.get("ports", {}),
        })

        if res["status"] in ("SAFETY_ABORT", "IDENTITY_MISMATCH"):
            halted_reason = f"{res['status']}:{did}"
            break

    return {"run_id": run_id, "version": COLLECTOR_VERSION, "halted_reason": halted_reason, "counts": counts, "results": results}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ECNU-Charger Round 4.5F unified '输入编码充电' collector")
    parser.add_argument("--live", action="store_true", help="Run live read-only collection via r45f_uia_session.ps1")
    parser.add_argument("--devices", default="all", help="Comma-separated device_ids or 'all'")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--staging-db", default=str(DEFAULT_STAGING_DB))
    parser.add_argument("--out-json", default=str(PROJECT_ROOT / "data" / "staging" / "round45f" / "live_13_summary.json"))
    args = parser.parse_args(argv)

    tasks = load_verified_tasks()
    if args.devices != "all":
        want = {x.strip() for x in args.devices.split(",") if x.strip()}
        tasks = [t for t in tasks if t["device_id"] in want]
        if not tasks:
            raise SystemExit("No matching device_ids")

    staging_db = Path(args.staging_db)
    if not args.live:
        print(json.dumps({
            "mode": "plan_only",
            "entry_mode": "code_input",
            "total_devices": len(tasks),
            "devices": [{"device_id": t["device_id"], "device_name": t["device_name"], "brand": t["brand"], "qr_code_masked": t["qr_code_masked"]} for t in tasks],
        }, ensure_ascii=False, indent=2))
        return 0

    clone_schema_v5_staging_db(staging_db)
    conn = sqlite3.connect(str(staging_db))
    driver = LiveCodeEntryDriver()
    try:
        driver.start()
        summary = run_scheduler_cycle(
            conn, tasks, driver.collect_device,
            run_id=args.run_id, resume=args.resume, staging_db_path=staging_db,
        )
    finally:
        driver.close()
        conn.close()

    out_path = Path(args.out_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(mask_digits(json.dumps(summary, ensure_ascii=False, indent=2)), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("run_id", "halted_reason", "counts")}, ensure_ascii=False, indent=2))
    return 0 if summary["halted_reason"] is None and summary["counts"]["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
