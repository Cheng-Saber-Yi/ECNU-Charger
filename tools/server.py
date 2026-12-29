#!/usr/bin/env python3
"""ECNU-Charger 本地数据服务（Phase 6）

仅使用 Python 标准库。默认监听 127.0.0.1:8765（不对外网开放）。

端点：
  GET /            → app.html
  GET /api/data    → 各设备最新快照（设备码已脱敏）
  GET /api/stats   → 统计数据（is_mock 标识来源；真实数据不足时自动回退模拟库并标注）
  GET /api/health  → 健康检查

启动：python tools/server.py  或  start_app.bat
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import sqlite3
import ssl
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import HTTPServer, ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db as dbmod  # noqa: E402
from db import connect, REAL_DB, MOCK_DB  # noqa: E402
import stats as statsmod  # noqa: E402
import refresh_sessions as rs  # noqa: E402
from device_registry import TARGET_DEVICES  # noqa: E402


def _connect_ro(path):
    """Open SQLite database strictly read-only for GET API handlers."""
    uri = f"file:{os.path.abspath(path)}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_HTML = os.path.join(ROOT, "app.html")
REALTIME_DASHBOARD_HTML = os.path.join(ROOT, "realtime_dashboard.html")
APP_PREVIEW_HTML = os.path.join(ROOT, "app_preview.html")
INDEX_HTML = os.path.join(ROOT, "index.html")
MONITOR_HTML = os.path.join(ROOT, "monitor_test.html")
MONITOR_DB = os.path.join(ROOT, "data", "monitor_test.db")
PORT = int(os.environ.get("ECNU_PORT", "8765"))
HOST = "127.0.0.1"  # 默认仅本地；校园网模式须显式传入 ECNU_HOST / ECNU_HOSTS 与 ECNU_ALLOW_IPS
V5_STALE_TTL_SECONDS = 420
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
ALLOWED_CLIENT_IPS = set(LOOPBACK_HOSTS)
DEFAULT_COLLECTOR_STATUS_PATH = os.path.join(ROOT, "data", "logs", "r47_collector_status.json")
DEFAULT_AUTH_CONFIG_PATH = os.path.join(ROOT, "private", "auth_config.json")
SESSION_COOKIE_NAME = "ecnu_sid"

# Runtime auth / TLS state (loaded cleanly in main() or by tests)
AUTH_ENABLED = False
AUTH_CONFIG = None
AUTH_CONFIG_PATH = None
_AUTH_FILE_SIG = None   # (st_mtime_ns, st_size, st_ino)
_AUTH_CRED_SIG = None   # (credential_version, salt_b64, hash_b64, username)
TLS_ENABLED = False
_SESSIONS = {}          # sid -> {"username": str, "expires_at": float, "ip": str}
_LOGIN_FAILS = {}       # client_ip -> [monotonic_ts, ...]
_AUTH_LOCK = threading.Lock()


def _auth_cred_sig(cfg):
    if not isinstance(cfg, dict):
        return None
    cred = cfg.get("credential") or {}
    return (
        int(cfg.get("credential_version") or 1),
        str(cred.get("salt_b64") or ""),
        str(cred.get("hash_b64") or ""),
        str(cfg.get("username") or "owner"),
    )


def _auth_file_sig(path):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))
    except OSError:
        return None


def _maybe_reload_auth_config_locked():
    """Hot-reload auth_config.json on change and invalidate all sessions if credentials rotated."""
    global AUTH_CONFIG, _AUTH_FILE_SIG, _AUTH_CRED_SIG
    if not AUTH_ENABLED or not AUTH_CONFIG_PATH:
        return
    fsig = _auth_file_sig(AUTH_CONFIG_PATH)
    if fsig is None or fsig == _AUTH_FILE_SIG:
        return
    try:
        new_cfg = load_auth_config(AUTH_CONFIG_PATH)
    except Exception:
        return
    new_csig = _auth_cred_sig(new_cfg)
    _AUTH_FILE_SIG = fsig
    if _AUTH_CRED_SIG is not None and new_csig != _AUTH_CRED_SIG:
        _SESSIONS.clear()
        _LOGIN_FAILS.clear()
    AUTH_CONFIG = new_cfg
    _AUTH_CRED_SIG = new_csig

LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>登录 · ECNU-Charger 只读监测面板</title>
<style>
  * { box-sizing: border-box; }
  body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         padding:20px; background:#F3F5F8; color:#1E242B;
         font-family:"PingFang SC","Microsoft YaHei",system-ui,sans-serif; }
  .card { width:100%; max-width:360px; background:#fff; border:1px solid #E2E7EE;
          border-radius:14px; padding:24px 20px; box-shadow:0 6px 24px rgba(15,23,42,.08); }
  .brand { color:#8F1D32; font-size:18px; font-weight:800; margin:0 0 6px; }
  .sub { font-size:12px; color:#5F6B7A; margin-bottom:18px; line-height:1.5; }
  label { display:block; font-size:12.5px; font-weight:600; margin-bottom:6px; }
  input { width:100%; padding:10px 12px; border:1px solid #CBD5E1; border-radius:8px;
          font-size:15px; margin-bottom:14px; }
  button { width:100%; padding:11px; border:0; border-radius:8px; background:#8F1D32;
           color:#fff; font-size:15px; font-weight:700; cursor:pointer; }
  button:hover { background:#631122; }
  .err { display:none; margin-top:12px; padding:8px 10px; border-radius:8px;
         background:#FEE2E2; color:#991B1B; font-size:12.5px; }
</style>
</head>
<body>
<div class="card">
  <h1 class="brand">ECNU-Charger 只读监测</h1>
  <div class="sub">ECNU-Charger 只读充电桩监测面板（零充电/支付控制）。请输入个人访问口令以继续。</div>
  <form id="f" method="post" action="/auth/login">
    <label for="u">用户名</label>
    <input id="u" name="username" type="text" autocomplete="username" value="owner" required>
    <label for="p">访问口令</label>
    <input id="p" name="passcode" type="password" autocomplete="current-password" required>
    <button type="submit">登录</button>
    <div id="err" class="err"></div>
  </form>
</div>
<script>
document.getElementById("f").addEventListener("submit", function(e){
  e.preventDefault();
  var err = document.getElementById("err");
  err.style.display = "none";
  fetch("/auth/login", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({
      username: document.getElementById("u").value.trim(),
      passcode: document.getElementById("p").value
    })
  }).then(function(r){
    return r.json().catch(function(){ return {}; }).then(function(d){
      if (r.ok && d.ok) { location.href = "/dashboard"; return; }
      err.textContent = d.message || ("登录失败（HTTP " + r.status + "）");
      err.style.display = "block";
    });
  }).catch(function(){
    err.textContent = "网络请求失败，请确认使用 HTTPS 且证书受信任。";
    err.style.display = "block";
  });
});
</script>
</body>
</html>"""


def _is_pid_alive(pid):
    try:
        pid_i = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_i <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_i)
            if not h:
                return False
            try:
                code = ctypes.c_ulong()
                if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return False
                return code.value == STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:
            return False
    try:
        os.kill(pid_i, 0)
        return True
    except OSError:
        return False


def read_collector_status(status_path=None, now_utc=None, stale_devices=0):
    """Determine honest collector status (HTTP server OK != collector running!)."""
    import datetime as _dt
    now_dt = now_utc or _dt.datetime.now(_dt.timezone.utc)
    path = status_path or os.environ.get("ECNU_COLLECTOR_STATUS_PATH") or DEFAULT_COLLECTOR_STATUS_PATH
    if not os.path.exists(path):
        return {
            "state": "STOPPED",
            "label": "采集已停止",
            "detail": "未检测到活跃采集器（HTTP 看板正常不代表正在实时采集）",
            "pid_alive": False,
            "pid": None,
            "last_success_at": None,
            "next_poll_at": None,
            "interval_s": 300,
            "last_error": None,
        }
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {
            "state": "ERROR",
            "label": "采集异常",
            "detail": "采集器状态文件无法读取",
            "pid_alive": False,
            "pid": None,
            "last_success_at": None,
            "next_poll_at": None,
            "interval_s": 300,
            "last_error": "status_file_unreadable",
        }

    pid = raw.get("pid")
    alive = _is_pid_alive(pid)
    raw_state = str(raw.get("state") or "STOPPED").upper()
    interval_s = float(raw.get("interval_s") or 300.0)
    upd_dt = _parse_iso_utc(raw.get("updated_at"))
    hb_age_s = int((now_dt - upd_dt).total_seconds()) if upd_dt else None
    hb_stale = (hb_age_s is None) or (hb_age_s > max(480, int(interval_s + 240)))

    if not alive or raw_state == "STOPPED":
        state, label = "STOPPED", "采集已停止"
        detail = "采集器未运行；当前展示为历史最近快照（HTTP 看板正常 ≠ 正在实时采集）"
    elif raw_state == "PAUSED":
        state, label = "PAUSED", "采集暂停"
        detail = "采集器处于暂停状态"
    elif raw_state in ("ERROR", "HALTED"):
        state, label = "ERROR", "采集异常"
        detail = f"采集器报告 {raw_state}：{raw.get('last_error') or '请查看告警日志'}"
    elif hb_stale:
        state, label = "ERROR", "采集异常"
        detail = f"采集心跳超时（已 {hb_age_s} 秒未更新）"
    else:
        state, label = "MONITORING", "正常监测中"
        detail = f"采集器运行中（每 {int(interval_s)} 秒轮询一次）" + (f"，当前有 {stale_devices} 台数据待刷新" if stale_devices else "")

    return {
        "state": state,
        "label": label,
        "detail": detail,
        "pid_alive": alive,
        "pid": pid if alive else None,
        "raw_state": raw_state,
        "heartbeat_age_s": hb_age_s,
        "last_cycle": raw.get("last_cycle"),
        "last_success_at": raw.get("last_success_at"),
        "next_poll_at": raw.get("next_poll_at") if alive and state == "MONITORING" else None,
        "interval_s": int(interval_s),
        "last_counts": raw.get("last_counts"),
        "last_error": raw.get("last_error"),
    }


def load_auth_config(path):
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cred = cfg.get("credential") or {}
    if cred.get("algo") != "scrypt" or not cred.get("salt_b64") or not cred.get("hash_b64"):
        raise ValueError("Invalid auth_config.json: scrypt credential missing.")
    return cfg


def verify_passcode_scrypt(passcode, auth_cfg):
    cred = auth_cfg.get("credential") or {}
    salt = base64.b64decode(cred["salt_b64"])
    expected = base64.b64decode(cred["hash_b64"])
    dk = hashlib.scrypt(
        passcode.encode("utf-8"),
        salt=salt,
        n=int(cred.get("n", 16384)),
        r=int(cred.get("r", 8)),
        p=int(cred.get("p", 1)),
        dklen=len(expected),
    )
    return hmac.compare_digest(dk, expected)


def _prune_sessions(now_ts=None):
    t = time.time() if now_ts is None else now_ts
    expired = [k for k, v in _SESSIONS.items() if v["expires_at"] <= t]
    for k in expired:
        _SESSIONS.pop(k, None)


def parse_bind_config(env=None):
    """Parse & validate bind hosts, allowlist, auth & TLS (fail-closed; refuses 0.0.0.0/::)."""
    e = os.environ if env is None else env
    raw_hosts = (e.get("ECNU_HOSTS") or e.get("ECNU_HOST") or HOST).strip()
    hosts = []
    for part in raw_hosts.split(","):
        cand = part.strip()
        if not cand:
            continue
        if cand in ("0.0.0.0", "::", "*"):
            raise ValueError(f"Refusing wildcard bind address '{cand}'; specify exact interface IPv4.")
        try:
            ip = ipaddress.IPv4Address(cand)
        except ipaddress.AddressValueError as exc:
            raise ValueError(f"Invalid bind IPv4 address '{cand}'") from exc
        if ip.is_unspecified:
            raise ValueError(f"Refusing unspecified bind address '{cand}'.")
        s = str(ip)
        if s not in hosts:
            hosts.append(s)
    if not hosts:
        hosts = [HOST]
    # Always preserve localhost access unless explicitly opted out
    if e.get("ECNU_NO_LOOPBACK") != "1" and "127.0.0.1" not in hosts:
        hosts.insert(0, "127.0.0.1")

    allow_ips = set(LOOPBACK_HOSTS)
    raw_allow = (e.get("ECNU_ALLOW_IPS") or "").strip()
    if raw_allow:
        for part in raw_allow.split(","):
            cand = part.strip()
            if not cand:
                continue
            try:
                ip = ipaddress.IPv4Address(cand)
            except ipaddress.AddressValueError as exc:
                raise ValueError(f"Invalid allowlist IPv4 address '{cand}'") from exc
            if ip.is_unspecified:
                raise ValueError(f"Refusing wildcard allowlist address '{cand}'.")
            allow_ips.add(str(ip))

    auth_enabled = e.get("ECNU_AUTH_ENABLED") == "1"
    auth_cfg_path = (e.get("ECNU_AUTH_CONFIG") or DEFAULT_AUTH_CONFIG_PATH).strip()
    tls_cert = (e.get("ECNU_TLS_CERT") or "").strip() or None
    tls_key = (e.get("ECNU_TLS_KEY") or "").strip() or None
    if (tls_cert and not tls_key) or (tls_key and not tls_cert):
        raise ValueError("Both ECNU_TLS_CERT and ECNU_TLS_KEY must be set together.")

    has_lan_bind = any(h not in LOOPBACK_HOSTS for h in hosts)
    if e.get("ECNU_REMOTE_MODE") == "1":
        if not has_lan_bind:
            raise ValueError("ECNU_REMOTE_MODE=1 requires a specific campus IPv4 bind address.")
        if not auth_enabled:
            raise ValueError("ECNU_REMOTE_MODE=1 requires ECNU_AUTH_ENABLED=1.")
        if not (tls_cert and tls_key):
            raise ValueError("ECNU_REMOTE_MODE=1 requires HTTPS (ECNU_TLS_CERT and ECNU_TLS_KEY).")

    return {
        "hosts": hosts,
        "port": int(e.get("ECNU_PORT", str(PORT))),
        "allow_ips": allow_ips,
        "has_lan_bind": has_lan_bind,
        "auth_enabled": auth_enabled,
        "auth_config_path": auth_cfg_path,
        "tls_cert": tls_cert,
        "tls_key": tls_key,
        "tls_enabled": bool(tls_cert and tls_key),
        "pid_file": (e.get("ECNU_PID_FILE") or "").strip() or None,
    }


class _StrictBindThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def _get_real_db_path():
    return os.environ.get("ECNU_DB") or REAL_DB


def _table_columns(conn, table):
    try:
        return {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
    except sqlite3.Error:
        return set()


def _parse_iso_utc(ts):
    import datetime as _dt
    if not ts:
        return None
    try:
        s = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
        dt = _dt.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return dt.astimezone(_dt.timezone.utc)
    except (ValueError, TypeError):
        return None


def _is_v5_dynamic_stale(snap, now_utc, ttl_seconds=V5_STALE_TTL_SECONDS):
    if not snap:
        return True, None
    exp_dt = _parse_iso_utc(snap["expires_at"]) if "expires_at" in snap.keys() else None
    cap_dt = _parse_iso_utc(snap["captured_at"]) if "captured_at" in snap.keys() else None
    age_s = int((now_utc - cap_dt).total_seconds()) if cap_dt else None
    if exp_dt is not None:
        return (now_utc > exp_dt), age_s
    if age_s is not None:
        return (age_s > ttl_seconds), age_s
    return True, None


def mask_code(code):
    """脱敏设备码：保留前 4 位与后 4 位。"""
    if not code or len(code) < 10:
        return code or ""
    return code[:4] + "******" + code[-4:]


def api_data():
    db_path = _get_real_db_path()
    if not os.path.exists(db_path):
        return {"controllers": [], "server": "ECNU-Charger local"}
    conn = _connect_ro(db_path)
    try:
        import datetime as _dt
        now_utc = _dt.datetime.now(_dt.timezone.utc)
        c_cols = _table_columns(conn, "controllers")
        s_cols = _table_columns(conn, "snapshots")
        is_v5 = "device_id" in c_cols and "freshness_status" in s_cols
        controllers = conn.execute(
            "SELECT c.* FROM controllers c ORDER BY c.controller_id").fetchall()
        out = []
        for c in controllers:
            c_keys = set(c.keys())
            snap = conn.execute(
                "SELECT * FROM snapshots WHERE controller_id = ? "
                "ORDER BY captured_at DESC, rowid DESC LIMIT 1",
                (c["controller_id"],)).fetchone()
            op_row = conn.execute(
                "SELECT operator_name FROM snapshots "
                "WHERE controller_id = ? AND operator_name IS NOT NULL "
                "ORDER BY captured_at DESC, rowid DESC LIMIT 1",
                (c["controller_id"],)).fetchone()
            ident = conn.execute(
                "SELECT device_code FROM device_identifiers WHERE controller_id = ? LIMIT 1",
                (c["controller_id"],)).fetchone()
            op_name = op_row["operator_name"] if op_row else (c["device_name"] if "device_name" in c_keys else "")
            entry = {
                "id": c["controller_id"], "brand": c["brand"],
                "code": mask_code(ident["device_code"]) if ident else "",
                "note": (op_name or "") +
                        ("（疑似重号）" if c["confirm_status"] == "duplicate_suspect" else ""),
            }
            if is_v5:
                stale_flag, age_s = _is_v5_dynamic_stale(snap, now_utc)
                entry.update({
                    "device_id": c["device_id"],
                    "device_name": c["device_name"],
                    "model": c["model"],
                    "spatial_group_id": c["spatial_group_id"],
                    "intra_group_order": c["intra_group_order"],
                    "intra_group_direction": c["intra_group_direction"],
                    "physical_order_from_left": c["physical_order_from_left"],
                    "physical_order_from_right": c["physical_order_from_right"],
                    "physical_direction": c["physical_direction"],
                    "runtime_status": c["runtime_status"],
                    "last_success_at": c["status_updated_at"],
                    "data_confidence": c["data_confidence"],
                    "is_stale": stale_flag,
                    "age_seconds": age_s,
                })
            if snap:
                ports = dict(conn.execute(
                    "SELECT port_no, status FROM port_status_history WHERE snapshot_id = ?",
                    (snap["snapshot_id"],)).fetchall())
                snap_obj = {
                    "controller_id": c["controller_id"],
                    "ports": {str(k): v for k, v in ports.items()},
                    "source_type": snap["source_type"],
                    "fetch_status": snap["fetch_status"],
                    "captured_at": snap["captured_at"],
                    "expires_at": snap["expires_at"],
                    "last_success_at": snap["last_success_at"],
                    "device_online": (None if snap["device_online"] is None
                                      else bool(snap["device_online"])),
                    "operator_name": snap["operator_name"],
                }
                if is_v5:
                    snap_obj["freshness_status"] = snap["freshness_status"]
                    snap_obj["is_historical"] = bool(snap["is_historical"])
                    snap_obj["data_confidence"] = snap["data_confidence"]
                entry["snapshot"] = snap_obj
            out.append(entry)
        return {"controllers": out, "server": "ECNU-Charger local", "schema_v5": is_v5}
    finally:
        conn.close()


def api_stats(mode="real"):
    """统计数据：根据 mode 参数严格分离真实/模拟。
    BUG-11 (R2.2) 修复：删除自动回退，显式模式选择。"""
    if mode == "demo":
        db = MOCK_DB
        if not os.path.exists(db):
            dbmod.init_db(db)
    else:
        db = _get_real_db_path()
    try:
        result = statsmod.analyze(db)
        return result
    except Exception as e:
        return {"error": str(e), "valid_snapshots": 0, "is_mock": mode == "demo",
                "daily_free_rate": {}, "device_usage": {}, "duration_buckets": {},
                "duration_not_counted": {}, "peak_hours": [],
                "coverage": {"expected": 0, "actual": 0, "rate": 0, "sample_insufficient": True}}



def api_map_status():
    """Round 4.3/24.8: /api/map-status — 全站地图观测状态（只读）。"""
    from map_observations_db import get_map_status
    map_db = os.environ.get("ECNU_MAP_DB") or \
        os.path.join(ROOT, "data", "visual_monitor_test.db")
    if not os.path.exists(map_db):
        import datetime as _dt
        from device_registry import INFO_CAPACITY, LIBRARY_CAPACITY, TOTAL_CAPACITY
        return {"error": "no map database", "total_capacity": TOTAL_CAPACITY,
                "library": {"capacity": LIBRARY_CAPACITY, "observed": 0, "free": 0},
                "info_building": {"capacity": INFO_CAPACITY, "observed": 0, "free": 0},
                "devices": [], "unobserved_devices": [], "last_query_at": None,
                "last_read_at": None, "last_content_change_at": None,
                "refresh_verified": False, "monitor_active": False,
                "server_now": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                "observation_count": 0}
    conn = _connect_ro(map_db)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='map_observations'"
        ).fetchone()
        if not has_table:
            import datetime as _dt
            from device_registry import INFO_CAPACITY, LIBRARY_CAPACITY, TOTAL_CAPACITY
            return {"error": "no map_observations table", "total_capacity": TOTAL_CAPACITY,
                    "library": {"capacity": LIBRARY_CAPACITY, "observed": 0, "free": 0},
                    "info_building": {"capacity": INFO_CAPACITY, "observed": 0, "free": 0},
                    "devices": [], "unobserved_devices": [], "last_query_at": None,
                    "last_read_at": None, "last_content_change_at": None,
                    "refresh_verified": False, "monitor_active": False,
                    "server_now": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                    "observation_count": 0}
        return get_map_status(conn)
    finally:
        conn.close()


def api_monitor_heartbeat():
    """Round 7/24.8: 监测心跳记录（只读）。"""
    if not os.path.exists(MONITOR_DB):
        return []
    conn = _connect_ro(MONITOR_DB)
    try:
        try:
            rows = conn.execute(
                "SELECT run_id, ts, round_num, status, detail "
                "FROM monitor_heartbeat ORDER BY id DESC LIMIT 50").fetchall()
        except sqlite3.OperationalError:
            try:
                rows = conn.execute(
                    "SELECT '' as run_id, ts, round_num, status, detail "
                    "FROM monitor_heartbeat ORDER BY id DESC LIMIT 50"
                ).fetchall()
            except sqlite3.OperationalError:
                return []
        return [dict(r) for r in rows]
    finally:
        conn.close()


def api_monitor_latest_devices():
    """Round 7/24.8: 最新设备观测（只读，按最新 cycle）。"""
    if not os.path.exists(MONITOR_DB):
        return []
    conn = _connect_ro(MONITOR_DB)
    try:
        latest = conn.execute(
            "SELECT id FROM monitor_cycles ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not latest:
            return []
        rows = conn.execute(
            "SELECT ds.community, ds.device_name, ds.available_count, "
            "ds.distance_m, ds.is_target, mc.ts as observed_at, "
            "mc.round_num, mc.phase, mc.freshness_level "
            "FROM device_snapshots ds "
            "JOIN monitor_cycles mc ON ds.cycle_id = mc.id "
            "WHERE ds.cycle_id = ? ORDER BY ds.is_target DESC, ds.community, ds.device_name",
            (latest["id"],)).fetchall()
        result = []
        from device_registry import zone_of
        ZONE_NAMES = {"library": "图书馆充电区",
                      "info_building": "信息楼充电区"}
        for r in rows:
            d = dict(r)
            d["zone"] = zone_of(d["community"], d["device_name"]) or "unknown"
            d["zone_name"] = ZONE_NAMES.get(d["zone"], "未知区域")
            d["freshness_verified"] = False
            result.append(d)
        return result
    finally:
        conn.close()


def api_monitor_status_changes():
    """Round 7/24.8: 状态变化记录（只读）。"""
    if not os.path.exists(MONITOR_DB):
        return []
    conn = _connect_ro(MONITOR_DB)
    try:
        rows = conn.execute(
            "SELECT ts, community, device_name, before_count, after_count "
            "FROM status_changes ORDER BY id DESC LIMIT 50").fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _determine_lifecycle(last_hb, server_now):
    """Round 8: 判定监测生命周期状态。

    区分 STARTING/RUNNING/COMPLETED/STOPPED/FAILED/INTERRUPTED/STALE。
    服务器运行状态与监测进程状态独立。
    """
    import datetime as _dt
    if not last_hb:
        return "UNKNOWN", "无心跳记录"

    # sqlite3.Row 转 dict（安全访问）
    hb = dict(last_hb) if hasattr(last_hb, "keys") else last_hb
    status = hb.get("status", "")
    hb_ts = hb.get("ts", "")

    # 终止状态: 心跳中有明确的终止记录
    if status in ("COMPLETED", "STOPPED", "FAILED", "INTERRUPTED"):
        return status, status

    # 运行中状态: OK 或 ABORTED
    if status in ("OK", "STARTING"):
        # 检查心跳过期（超过 120 秒无新心跳 → STALE）
        try:
            hb_time = _dt.datetime.fromisoformat(hb_ts)
            elapsed = (server_now - hb_time).total_seconds()
            if elapsed > 120:
                return "STALE", (
                    f"心跳已过期 {int(elapsed)} 秒，监测可能已停止")
            return "RUNNING", "监测运行中"
        except (ValueError, TypeError):
            return "RUNNING", "监测运行中（时间解析失败）"

    if status == "ABORTED":
        return "STOPPED", "监测因异常停止"

    return "UNKNOWN", f"未知状态 {status}"


def api_monitor_summary():
    """Round 7/8/24.8: 监测汇总（13 台试点设备分区统计，只读 + 去重）。"""
    import datetime
    server_now = datetime.datetime.now().astimezone()
    if not os.path.exists(MONITOR_DB):
        return {"error": "no monitor database",
                "monitor_active": False,
                "lifecycle_state": "UNKNOWN",
                "server_now": server_now.isoformat(timespec="seconds")}
    conn = _connect_ro(MONITOR_DB)
    try:
        latest = conn.execute(
            "SELECT * FROM monitor_cycles ORDER BY id DESC LIMIT 1").fetchone()
        if not latest:
            return {"error": "no cycles",
                    "monitor_active": False,
                    "lifecycle_state": "UNKNOWN",
                    "server_now": server_now.isoformat(timespec="seconds")}

        last_hb = conn.execute(
            "SELECT * FROM monitor_heartbeat ORDER BY id DESC LIMIT 1"
        ).fetchone()

        lifecycle, lifecycle_detail = _determine_lifecycle(
            last_hb, server_now) if last_hb else ("UNKNOWN", "无心跳")

        from device_registry import zone_of
        target_rows = conn.execute(
            "SELECT community, device_name, available_count "
            "FROM device_snapshots "
            "WHERE cycle_id = ? AND is_target = 1 ORDER BY id DESC",
            (latest["id"],)).fetchall()
        zone_stats = {"library": {"devices": 0, "free": 0},
                      "info_building": {"devices": 0, "free": 0}}
        seen_targets = set()
        for tr in target_rows:
            key = (tr["community"], tr["device_name"])
            if key in seen_targets:
                continue
            seen_targets.add(key)
            z = zone_of(tr["community"], tr["device_name"])
            if z in zone_stats:
                zone_stats[z]["devices"] += 1
                zone_stats[z]["free"] += (tr["available_count"] or 0)

        target_seen = len(seen_targets)
        total_seen = conn.execute(
            "SELECT COUNT(*) FROM device_snapshots "
            "WHERE cycle_id = ?",
            (latest["id"],)).fetchone()[0]

        last_obs_ts = latest["ts"]
        monitor_mode = latest["collection_mode"] if "collection_mode" \
            in latest.keys() else ""

        data_age_seconds = None
        data_age_text = "未知"
        try:
            obs_time = datetime.datetime.fromisoformat(last_obs_ts)
            data_age_seconds = (server_now - obs_time).total_seconds()
            hours = int(data_age_seconds // 3600)
            minutes = int((data_age_seconds % 3600) // 60)
            if hours > 0:
                data_age_text = f"{hours}小时{minutes}分钟"
            else:
                data_age_text = f"{minutes}分钟"
        except (ValueError, TypeError):
            pass

        DATA_STALE_THRESHOLD = 300
        data_stale = (data_age_seconds is not None
                      and data_age_seconds > DATA_STALE_THRESHOLD)
        target_expected = len(TARGET_DEVICES)

        return {
            "monitor_active": lifecycle in ("RUNNING", "STARTING"),
            "lifecycle_state": lifecycle,
            "lifecycle_detail": lifecycle_detail,
            "monitor_mode": monitor_mode,
            "last_round": latest["round_num"],
            "last_freshness": latest["freshness_level"],
            "last_observed_at": last_obs_ts,
            "data_age_seconds": data_age_seconds,
            "data_age_text": data_age_text,
            "data_stale": data_stale,
            "total_devices": total_seen,
            "target_devices": target_seen,
            "target_expected": target_expected,
            "coverage": f"{target_seen}/{target_expected}",
            "zone_stats": {
                "library": {
                    "name": "图书馆充电区",
                    "devices": zone_stats["library"]["devices"],
                    "free": zone_stats["library"]["free"]},
                "info_building": {
                    "name": "信息楼充电区",
                    "devices": zone_stats["info_building"]["devices"],
                    "free": zone_stats["info_building"]["free"]},
            },
            "freshness_verified": False,
            "server_now": datetime.datetime.now().astimezone().isoformat(
                timespec="seconds"),
        }
    finally:
        conn.close()


def api_v5_overview():
    """Round 4.6: Schema v5 全校 13 台 / 130 口实时监测只读总览（严格按已确认物理布局）。"""
    import datetime as _dt
    db_path = _get_real_db_path()
    now_utc = _dt.datetime.now(_dt.timezone.utc)
    server_now = now_utc.astimezone().isoformat(timespec="seconds")
    if not os.path.exists(db_path):
        return {"error": "database_not_found", "server_now": server_now, "total_devices": 0, "total_sockets": 0}
    conn = _connect_ro(db_path)
    try:
        if "spatial_groups" not in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}:
            return {"error": "not_schema_v5", "server_now": server_now}

        groups_rows = conn.execute("SELECT * FROM spatial_groups ORDER BY group_id").fetchall()
        ctrl_rows = conn.execute(
            "SELECT c.*, di.device_code FROM controllers c "
            "LEFT JOIN device_identifiers di ON di.controller_id = c.controller_id"
        ).fetchall()
        ctrl_by_did = {}
        alerts = []
        latest_capture_any = None

        area_rows = []
        if "areas" in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}:
            area_rows = conn.execute("SELECT area_id, name FROM areas ORDER BY area_id").fetchall()
        area_name_map = {str(r["area_id"]): str(r["name"] or r["area_id"]) for r in area_rows}

        campus = {
            "total_devices": len(ctrl_rows), "total_sockets": 0,
            "free": 0, "occupied": 0, "fault": 0, "offline": 0, "unknown": 0, "pending": 0,
            "stale_devices": 0, "anomaly_devices": 0, "offline_devices": 0,
        }
        zone_totals = {
            "area_xinxilou": {"devices": 0, "sockets": 0, "free": 0, "occupied": 0, "pending": 0, "stale": 0},
            "area_tushuguan": {"devices": 0, "sockets": 0, "free": 0, "occupied": 0, "pending": 0, "stale": 0},
        }
        for aid in area_name_map:
            zone_totals.setdefault(aid, {"devices": 0, "sockets": 0, "free": 0, "occupied": 0, "pending": 0, "stale": 0})

        for c in ctrl_rows:
            did = c["device_id"]
            cid = c["controller_id"]
            latest_any_snap = conn.execute(
                "SELECT * FROM snapshots WHERE controller_id = ? ORDER BY captured_at DESC, rowid DESC LIMIT 1",
                (cid,),
            ).fetchone()
            latest_ok_live = conn.execute(
                "SELECT * FROM snapshots WHERE controller_id = ? AND fetch_status = 'SUCCESS' AND is_historical = 0 "
                "ORDER BY captured_at DESC, rowid DESC LIMIT 1",
                (cid,),
            ).fetchone()
            port_rows = conn.execute(
                "SELECT port_no, socket_id, physical_direction, current_status, status_updated_at, "
                "status_source, data_confidence, is_stale FROM ports WHERE controller_id = ? ORDER BY port_no ASC",
                (cid,),
            ).fetchall()

            ref_snap = latest_ok_live or latest_any_snap
            is_stale, age_s = _is_v5_dynamic_stale(latest_ok_live, now_utc)
            cap_ts = latest_ok_live["captured_at"] if latest_ok_live else (latest_any_snap["captured_at"] if latest_any_snap else None)
            if cap_ts and (latest_capture_any is None or cap_ts > latest_capture_any):
                latest_capture_any = cap_ts

            is_offline = (c["runtime_status"] == "OFFLINE") or (latest_any_snap is not None and latest_any_snap["device_online"] == 0)
            has_anomaly = bool(
                (latest_any_snap is not None and latest_any_snap["fetch_status"] != "SUCCESS")
                or (latest_ok_live is not None and latest_ok_live["data_confidence"] == "low")
                or (c["confirm_status"] == "duplicate_suspect")
            )

            ports_list = []
            d_free = d_occ = d_fault = d_off = d_unk = d_pend = 0
            for pr in port_rows:
                st = pr["current_status"]
                if st == "FREE":
                    d_free += 1
                elif st in ("CHARGING", "FLOAT"):
                    d_occ += 1
                elif st == "FAULT":
                    d_fault += 1
                elif st == "OFFLINE":
                    d_off += 1
                elif st == "PENDING_COLLECTION":
                    d_pend += 1
                else:
                    d_unk += 1
                ports_list.append({
                    "port_no": pr["port_no"],
                    "socket_id": pr["socket_id"],
                    "physical_direction": pr["physical_direction"],
                    "status": st,
                    "status_label": {"FREE": "空闲", "CHARGING": "占用/充电中", "FLOAT": "浮充", "FAULT": "故障", "OFFLINE": "离线", "PENDING_COLLECTION": "待采集", "UNKNOWN": "未知"}.get(st, st),
                    "updated_at": pr["status_updated_at"],
                    "is_stale": is_stale,
                })

            dev_obj = {
                "device_id": did,
                "controller_id": cid,
                "device_name": c["device_name"],
                "brand": c["brand"],
                "model": c["model"],
                "building": c["building"],
                "area_id": c["area_id"],
                "qr_code_masked": mask_code(c["device_code"]),
                "spatial_group_id": c["spatial_group_id"],
                "intra_group_order": c["intra_group_order"],
                "intra_group_direction": c["intra_group_direction"],
                "physical_order_from_left": c["physical_order_from_left"],
                "physical_order_from_right": c["physical_order_from_right"],
                "physical_direction": c["physical_direction"] or "front_view_right_to_left",
                "runtime_status": c["runtime_status"],
                "freshness_status": (latest_ok_live["freshness_status"] if latest_ok_live else (latest_any_snap["freshness_status"] if latest_any_snap else "PENDING_COLLECTION")),
                "source_type": (latest_ok_live["source_type"] if latest_ok_live else (latest_any_snap["source_type"] if latest_any_snap else None)),
                "last_captured_at": cap_ts,
                "last_success_at": c["status_updated_at"],
                "data_confidence": c["data_confidence"],
                "age_seconds": age_s,
                "is_stale": is_stale,
                "is_offline": is_offline,
                "has_anomaly": has_anomaly,
                "latest_error": (latest_any_snap["error"] if (latest_any_snap and latest_any_snap["fetch_status"] != "SUCCESS") else None),
                "counts": {"total": len(ports_list), "free": d_free, "occupied": d_occ, "fault": d_fault, "offline": d_off, "unknown": d_unk, "pending": d_pend},
                "ports": ports_list,
            }
            ctrl_by_did[did] = dev_obj

            campus["total_sockets"] += len(ports_list)
            campus["free"] += d_free
            campus["occupied"] += d_occ
            campus["fault"] += d_fault
            campus["offline"] += d_off
            campus["unknown"] += d_unk
            campus["pending"] += d_pend
            if is_stale:
                campus["stale_devices"] += 1
            if has_anomaly:
                campus["anomaly_devices"] += 1
            if is_offline:
                campus["offline_devices"] += 1

            zt = zone_totals.get(c["area_id"])
            if zt is not None:
                zt["devices"] += 1
                zt["sockets"] += len(ports_list)
                zt["free"] += d_free
                zt["occupied"] += d_occ
                zt["pending"] += d_pend
                if is_stale:
                    zt["stale"] += 1

            if is_offline:
                alerts.append({"type": "DEVICE_OFFLINE", "severity": "ERROR", "device_id": did, "device_name": c["device_name"], "message": "设备离线"})
            if has_anomaly:
                alerts.append({"type": "RECOGNITION_ANOMALY", "severity": "WARN", "device_id": did, "device_name": c["device_name"], "message": dev_obj["latest_error"] or "识别异常/低置信度"})
            if is_stale:
                msg = f"数据已过期（距上次采集 {int(age_s // 60)} 分钟）" if age_s is not None else "尚无实时采集记录（待采集）"
                alerts.append({"type": "DATA_STALE", "severity": "WARN", "device_id": did, "device_name": c["device_name"], "message": msg})

        info_group = None
        lib_groups = []
        custom_groups_by_area = {}
        for g in groups_rows:
            ids = json.loads(g["ordered_device_ids_json"])
            devs = [ctrl_by_did[d] for d in ids if d in ctrl_by_did]
            if g["group_id"] == "INFO-NORTH-ROW" or (g["area_id"] == "area_xinxilou" and info_group is None):
                lr_devs = sorted(
                    devs,
                    key=lambda x: (x["physical_order_from_left"] if x["physical_order_from_left"] is not None else 999),
                )
                lr_note = " → ".join(x["device_name"] for x in lr_devs)
                rl_note = " → ".join(x["device_name"] for x in reversed(lr_devs))
                info_group = {
                    "group_id": g["group_id"],
                    "group_label": g["group_label"],
                    "intra_group_direction": g["intra_group_direction"],
                    "left_to_right_note": f"正面面向设备从左向右：{lr_note}" if lr_note else "",
                    "right_to_left_note": f"正面面向设备从右向左：{rl_note}" if rl_note else "",
                    "devices": lr_devs,
                }
            elif g["area_id"] == "area_tushuguan":
                lib_groups.append({
                    "group_id": g["group_id"],
                    "group_label": g["group_label"],
                    "brand": g["brand"],
                    "intra_group_direction": g["intra_group_direction"],
                    "direction_note": "仅保留分组及组内顺序，未推断左右方向",
                    "devices": devs,
                })
            else:
                custom_groups_by_area.setdefault(g["area_id"], []).append({
                    "group_id": g["group_id"],
                    "group_label": g["group_label"],
                    "brand": g["brand"],
                    "intra_group_direction": g["intra_group_direction"],
                    "direction_note": (
                        "正面已确认顺序"
                        if g["intra_group_direction"] in ("front_view_right_to_left", "front_view_left_to_right")
                        else "仅保留分组及组内顺序"
                    ),
                    "devices": devs,
                })

        collector = read_collector_status(now_utc=now_utc, stale_devices=campus["stale_devices"])
        is_demo_db = os.path.basename(db_path).lower().startswith("demo")
        info_n = zone_totals["area_xinxilou"]["devices"]
        lib_n = zone_totals["area_tushuguan"]["devices"]
        info_lbl = f"示例A区（{info_n}台演示设备 · 虚构数据）" if is_demo_db else (f"{area_name_map.get('area_xinxilou', '信息楼北侧')}（{info_n}台）")
        lib_lbl = f"示例B区（{len(lib_groups)}组 · {lib_n}台演示设备 · 虚构数据）" if is_demo_db else (f"{area_name_map.get('area_tushuguan', '图书馆东侧')}（{len(lib_groups)}组 · {lib_n}台）")

        zones_list = []
        if info_n > 0 or info_group is not None:
            zones_list.append({**zone_totals["area_xinxilou"], "area_id": "area_xinxilou", "label": info_lbl, "groups": [info_group] if info_group else []})
        if lib_n > 0 or lib_groups:
            zones_list.append({**zone_totals["area_tushuguan"], "area_id": "area_tushuguan", "label": lib_lbl, "groups": lib_groups})
        for aid, grps in custom_groups_by_area.items():
            zt = zone_totals.get(aid, {"devices": 0, "sockets": 0, "free": 0, "occupied": 0, "pending": 0, "stale": 0})
            zones_list.append({**zt, "area_id": aid, "label": f"{area_name_map.get(aid, aid)}（{len(grps)}组 · {zt['devices']}台）", "groups": grps})

        return {
            "schema_version": "v5",
            "db_name": os.path.basename(db_path),
            "is_demo": is_demo_db,
            "acceptance_semantic": "CROSS_CLIENT_OPERATIONAL_LIVE",
            "socket_direction_rule": "front_view_right_to_left",
            "socket_direction_note": "默认站在充电桩正面面向设备，从右向左依次为 1..N（画面从左至右展示 N → 01）",
            "server_now": server_now,
            "latest_captured_at": latest_capture_any,
            "stale_ttl_seconds": V5_STALE_TTL_SECONDS,
            "auth_enabled": bool(AUTH_ENABLED),
            "collector": collector,
            "campus": campus,
            "zones": {
                "info_building": {**zone_totals["area_xinxilou"], "label": info_lbl, "group": info_group},
                "library": {**zone_totals["area_tushuguan"], "label": lib_lbl, "groups": lib_groups},
            },
            "zones_list": zones_list,
            "alerts": alerts,
        }
    finally:
        conn.close()


def api_v5_changes(limit=50):
    """Round 4.6: 从 Schema v5 历史快照动态计算最近状态变化（逐口前后对照）。"""
    db_path = _get_real_db_path()
    if not os.path.exists(db_path):
        return {"changes": [], "count": 0}
    conn = _connect_ro(db_path)
    try:
        rows = conn.execute(
            "SELECT s.snapshot_id, s.controller_id, s.canonical_device_id, c.device_name, c.brand, s.captured_at, s.freshness_status "
            "FROM snapshots s JOIN controllers c ON c.controller_id = s.controller_id "
            "WHERE s.fetch_status = 'SUCCESS' AND s.is_historical = 0 "
            "ORDER BY s.controller_id ASC, s.captured_at ASC, s.rowid ASC"
        ).fetchall()
        prev_by_dev = {}
        changes = []
        for r in rows:
            ports = dict(conn.execute(
                "SELECT port_no, status FROM port_status_history WHERE snapshot_id = ? ORDER BY port_no ASC",
                (r["snapshot_id"],),
            ).fetchall())
            did = r["canonical_device_id"] or r["controller_id"]
            if did in prev_by_dev:
                prev = prev_by_dev[did]
                diffs = []
                for pno in sorted(set(prev["ports"]) | set(ports)):
                    b = prev["ports"].get(pno)
                    a = ports.get(pno)
                    if b and a and b != a:
                        diffs.append({"port_no": pno, "before": b, "after": a})
                if diffs:
                    changes.append({
                        "device_id": did,
                        "device_name": r["device_name"],
                        "brand": r["brand"],
                        "before_captured_at": prev["captured_at"],
                        "after_captured_at": r["captured_at"],
                        "before_free": sum(1 for v in prev["ports"].values() if v == "FREE"),
                        "after_free": sum(1 for v in ports.values() if v == "FREE"),
                        "changed_ports": diffs,
                        "freshness_status": r["freshness_status"],
                    })
            prev_by_dev[did] = {"captured_at": r["captured_at"], "ports": ports}
        changes.sort(key=lambda x: x["after_captured_at"], reverse=True)
        lim = max(1, min(200, int(limit)))
        return {"changes": changes[:lim], "total_changes": len(changes)}
    finally:
        conn.close()


def api_v5_history(device_id=None, limit=50, from_ts=None, to_ts=None):
    """Round 4.6: 历史状态查询接口（区分历史截图与 CROSS_CLIENT_OPERATIONAL_LIVE）。"""
    db_path = _get_real_db_path()
    if not os.path.exists(db_path):
        return {"records": [], "count": 0}
    conn = _connect_ro(db_path)
    try:
        where = ["1=1"]
        args = []
        if device_id:
            where.append("(s.canonical_device_id = ? OR s.controller_id = ?)")
            args.extend([device_id, device_id])
        if from_ts:
            norm_from = dbmod.normalize_timestamp(from_ts)
            if norm_from:
                where.append("s.captured_at >= ?")
                args.append(norm_from)
        if to_ts:
            norm_to = dbmod.normalize_timestamp(to_ts)
            if norm_to:
                where.append("s.captured_at <= ?")
                args.append(norm_to)
        lim = max(1, min(200, int(limit)))
        sql = (
            "SELECT s.snapshot_id, s.controller_id, s.canonical_device_id, c.device_name, c.brand, "
            "di.device_code, s.source_type, s.fetch_status, s.captured_at, s.is_historical, "
            "s.data_confidence, s.freshness_status, s.error "
            "FROM snapshots s "
            "JOIN controllers c ON c.controller_id = s.controller_id "
            "LEFT JOIN device_identifiers di ON di.controller_id = s.controller_id "
            f"WHERE {' AND '.join(where)} ORDER BY s.captured_at DESC, s.rowid DESC LIMIT ?"
        )
        args.append(lim)
        rows = conn.execute(sql, args).fetchall()
        records = []
        for r in rows:
            ports = dict(conn.execute(
                "SELECT port_no, status FROM port_status_history WHERE snapshot_id = ? ORDER BY port_no ASC",
                (r["snapshot_id"],),
            ).fetchall())
            free_c = sum(1 for v in ports.values() if v == "FREE")
            occ_c = sum(1 for v in ports.values() if v in ("CHARGING", "FLOAT"))
            records.append({
                "snapshot_id": r["snapshot_id"],
                "device_id": r["canonical_device_id"] or r["controller_id"],
                "device_name": r["device_name"],
                "brand": r["brand"],
                "qr_code_masked": mask_code(r["device_code"]),
                "source_type": r["source_type"],
                "fetch_status": r["fetch_status"],
                "captured_at": r["captured_at"],
                "is_historical": bool(r["is_historical"]),
                "data_confidence": r["data_confidence"],
                "freshness_status": r["freshness_status"],
                "error": r["error"],
                "free_count": free_c,
                "occupied_count": occ_c,
                "ports": {str(k): v for k, v in ports.items()},
            })
        return {"records": records, "count": len(records)}
    finally:
        conn.close()


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8", extra_headers=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _get_session(self):
        if not AUTH_ENABLED:
            return {"username": "local"}
        raw_cookie = self.headers.get("Cookie") or ""
        if not raw_cookie:
            return None
        c = SimpleCookie()
        try:
            c.load(raw_cookie)
        except Exception:
            return None
        morsel = c.get(SESSION_COOKIE_NAME)
        if not morsel or not morsel.value:
            return None
        sid = morsel.value
        with _AUTH_LOCK:
            _maybe_reload_auth_config_locked()
            _prune_sessions()
            sess = _SESSIONS.get(sid)
            if not sess:
                return None
            return dict(sess, sid=sid)

    def _check_origin_same_host(self):
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        try:
            op = urlparse(origin)
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            return op.netloc.lower() == host_hdr
        except Exception:
            return False

    def do_POST(self):
        client_ip = self.client_address[0] if self.client_address else ""
        if client_ip not in ALLOWED_CLIENT_IPS:
            self._send(403, json.dumps({"error": "forbidden"}))
            return
        parsed = urlparse(self.path)
        path = parsed.path
        if not AUTH_ENABLED:
            self._send(501, json.dumps({"error": "unsupported_method"}))
            return
        if path == "/auth/logout":
            sess = self._get_session()
            if sess and sess.get("sid"):
                with _AUTH_LOCK:
                    _SESSIONS.pop(sess["sid"], None)
            cookie = f"{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
            if TLS_ENABLED:
                cookie += "; Secure"
            self._send(200, json.dumps({"ok": True}), extra_headers=[("Set-Cookie", cookie)])
            return
        if path != "/auth/login":
            self._send(404, json.dumps({"error": "not found"}))
            return
        if not self._check_origin_same_host():
            self._send(403, json.dumps({"error": "csrf_origin_mismatch"}))
            return
        # Refuse plaintext HTTP password transmission from non-loopback clients
        if (not TLS_ENABLED) and (client_ip not in LOOPBACK_HOSTS):
            self._send(426, json.dumps({"error": "https_required_for_login", "message": "远程登录必须使用 HTTPS 加密传输。"}))
            return

        now_m = time.monotonic()
        max_fails = int((AUTH_CONFIG or {}).get("max_failed_attempts", 5))
        lockout_s = int((AUTH_CONFIG or {}).get("lockout_s", 300))
        with _AUTH_LOCK:
            _maybe_reload_auth_config_locked()
            recent = [t for t in _LOGIN_FAILS.get(client_ip, []) if now_m - t < lockout_s]
            _LOGIN_FAILS[client_ip] = recent
            if len(recent) >= max_fails:
                self._send(429, json.dumps({"error": "too_many_attempts", "message": "失败次数过多，请 5 分钟后再试。"}))
                return

        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length <= 0 or length > 4096:
            self._send(400, json.dumps({"error": "invalid_body"}))
            return
        raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
        ctype = (self.headers.get("Content-Type") or "").lower()
        username = ""
        passcode = ""
        if "application/json" in ctype:
            try:
                doc = json.loads(raw_body)
                username = str(doc.get("username") or "").strip()
                passcode = str(doc.get("passcode") or "")
            except Exception:
                self._send(400, json.dumps({"error": "invalid_json"}))
                return
        else:
            form = parse_qs(raw_body)
            username = (form.get("username") or [""])[0].strip()
            passcode = (form.get("passcode") or [""])[0]

        exp_user = str((AUTH_CONFIG or {}).get("username") or "owner")
        ok_user = hmac.compare_digest(username.encode("utf-8"), exp_user.encode("utf-8"))
        ok_pw = verify_passcode_scrypt(passcode, AUTH_CONFIG) if (AUTH_CONFIG and passcode) else False
        if not (ok_user and ok_pw):
            with _AUTH_LOCK:
                _LOGIN_FAILS.setdefault(client_ip, []).append(time.monotonic())
            self._send(401, json.dumps({"error": "invalid_credentials", "message": "用户名或口令错误。"}))
            return

        ttl_s = int((AUTH_CONFIG or {}).get("session_ttl_s", 8 * 3600))
        sid = secrets.token_urlsafe(32)
        with _AUTH_LOCK:
            _LOGIN_FAILS.pop(client_ip, None)
            _prune_sessions()
            _SESSIONS[sid] = {"username": exp_user, "expires_at": time.time() + ttl_s, "ip": client_ip}
        cookie = f"{SESSION_COOKIE_NAME}={sid}; Path=/; HttpOnly; SameSite=Strict; Max-Age={ttl_s}"
        if TLS_ENABLED:
            cookie += "; Secure"
        self._send(200, json.dumps({"ok": True}), extra_headers=[("Set-Cookie", cookie)])

    def do_GET(self):
        client_ip = self.client_address[0] if self.client_address else ""
        if client_ip not in ALLOWED_CLIENT_IPS:
            self._send(403, json.dumps({"error": "forbidden"}))
            return
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        # Explicitly reject credentials/tokens passed in URL query string
        if any(k.lower() in ("token", "passcode", "password", "key", "auth", "sid") for k in qs):
            self._send(400, json.dumps({"error": "credentials_in_url_forbidden"}))
            return

        # Minimal unauthenticated health & login page
        if path == "/api/health":
            self._send(200, json.dumps({"status": "ok", "port": PORT}))
            return
        if path == "/login":
            self._send(200, LOGIN_HTML, "text/html; charset=utf-8")
            return

        # Auth gate for ALL device, HTML, and historical endpoints
        if AUTH_ENABLED and self._get_session() is None:
            if path.startswith("/api/"):
                self._send(401, json.dumps({"error": "authentication_required"}))
            else:
                self._send(302, "", "text/plain; charset=utf-8", extra_headers=[("Location", "/login")])
            return

        if path == "/" or path == "/app.html":
            try:
                with open(APP_HTML, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(302, "", "text/plain; charset=utf-8", extra_headers=[("Location", "/dashboard")])
        elif path == "/api/data":
            self._send(200, json.dumps(api_data(), ensure_ascii=False))
        elif path == "/api/stats":
            mode = "demo" if qs.get("mode", ["real"])[0] == "demo" else "real"
            self._send(200, json.dumps(api_stats(mode), ensure_ascii=False))
        elif path == "/api/map-status":
            self._send(200, json.dumps(api_map_status(), ensure_ascii=False))
        elif path == "/monitor_test.html":
            try:
                with open(MONITOR_HTML, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(404, "monitor_test.html not found",
                           "text/plain; charset=utf-8")
        elif path == "/app_preview.html" or path == "/preview":
            try:
                with open(APP_PREVIEW_HTML, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(404, "app_preview.html not found",
                           "text/plain; charset=utf-8")
        elif path == "/index.html" or path == "/ecnu":
            try:
                with open(INDEX_HTML, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(404, "index.html not found",
                           "text/plain; charset=utf-8")
        elif path == "/api/monitor/heartbeat":
            self._send(200, json.dumps(
                api_monitor_heartbeat(), ensure_ascii=False))
        elif path == "/api/monitor/latest-devices":
            self._send(200, json.dumps(
                api_monitor_latest_devices(), ensure_ascii=False))
        elif path == "/api/monitor/status-changes":
            self._send(200, json.dumps(
                api_monitor_status_changes(), ensure_ascii=False))
        elif path == "/api/monitor/summary":
            self._send(200, json.dumps(
                api_monitor_summary(), ensure_ascii=False))
        elif path in ("/realtime", "/dashboard", "/realtime_dashboard.html"):
            try:
                with open(REALTIME_DASHBOARD_HTML, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(404, "realtime_dashboard.html not found", "text/plain; charset=utf-8")
        elif path == "/api/v5/overview":
            self._send(200, json.dumps(api_v5_overview(), ensure_ascii=False))
        elif path == "/api/v5/changes":
            lim = qs.get("limit", ["50"])[0]
            try:
                lim_i = int(lim)
            except ValueError:
                lim_i = 50
            self._send(200, json.dumps(api_v5_changes(limit=lim_i), ensure_ascii=False))
        elif path == "/api/v5/history":
            did = qs.get("device_id", [None])[0] or None
            from_ts = qs.get("from", [None])[0] or None
            to_ts = qs.get("to", [None])[0] or None
            lim = qs.get("limit", ["50"])[0]
            try:
                lim_i = int(lim)
            except ValueError:
                lim_i = 50
            self._send(200, json.dumps(api_v5_history(device_id=did, limit=lim_i, from_ts=from_ts, to_ts=to_ts), ensure_ascii=False))
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def log_message(self, fmt, *args):
        pass  # 静默访问日志


def main():
    global ALLOWED_CLIENT_IPS, PORT, AUTH_ENABLED, AUTH_CONFIG, AUTH_CONFIG_PATH, _AUTH_FILE_SIG, _AUTH_CRED_SIG, TLS_ENABLED
    cfg = parse_bind_config()
    if "--check-config" in sys.argv:
        print(json.dumps({
            "hosts": cfg["hosts"],
            "port": cfg["port"],
            "has_lan_bind": cfg["has_lan_bind"],
            "allow_ips": sorted(cfg["allow_ips"]),
            "auth_enabled": cfg["auth_enabled"],
            "tls_enabled": cfg["tls_enabled"],
            "mode": "campus_lan_dual" if cfg["has_lan_bind"] else "local_only",
        }, ensure_ascii=False))
        return

    import socket
    PORT = cfg["port"]
    ALLOWED_CLIENT_IPS = set(cfg["allow_ips"])
    AUTH_ENABLED = bool(cfg["auth_enabled"])
    TLS_ENABLED = bool(cfg["tls_enabled"])
    AUTH_CONFIG_PATH = cfg["auth_config_path"] if AUTH_ENABLED else None
    AUTH_CONFIG = load_auth_config(AUTH_CONFIG_PATH) if AUTH_ENABLED else None
    _AUTH_FILE_SIG = _auth_file_sig(AUTH_CONFIG_PATH) if AUTH_ENABLED else None
    _AUTH_CRED_SIG = _auth_cred_sig(AUTH_CONFIG) if AUTH_ENABLED else None

    db_path = _get_real_db_path()
    if "--allow-missing-db" not in sys.argv and not os.path.isfile(db_path):
        print(f"[ERROR] Database not found: {db_path}")
        print("[ERROR] Refusing to bind port without a valid SQLite database (use START_DEMO.bat for demo mode).")
        sys.exit(2)

    ssl_ctx = None
    if TLS_ENABLED:
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ssl_ctx.load_cert_chain(certfile=cfg["tls_cert"], keyfile=cfg["tls_key"])

    servers = []
    threads = []
    try:
        for bind_host in cfg["hosts"]:
            srv = _StrictBindThreadingHTTPServer((bind_host, PORT), Handler)
            if ssl_ctx is not None:
                srv.socket = ssl_ctx.wrap_socket(srv.socket, server_side=True)
            servers.append((bind_host, srv))
        # Verify actual binding on every listener before serving
        for bind_host, _srv in servers:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(2.0)
            try:
                sock.connect((bind_host, PORT))
            finally:
                sock.close()
    except (ConnectionRefusedError, OSError, ValueError, ssl.SSLError) as e:
        print(f"[ERROR] Server bind/verification failed: {e}")
        for _bh, srv in servers:
            try:
                srv.server_close()
            except Exception:
                pass
        sys.exit(1)

    pid_file = cfg.get("pid_file")
    if pid_file:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(pid_file)), exist_ok=True)
            with open(pid_file, "w", encoding="utf-8") as pf:
                pf.write(str(os.getpid()))
        except OSError:
            pass

    scheme = "https" if TLS_ENABLED else "http"
    for bind_host, srv in servers:
        print(f"ECNU-Charger server OK: {scheme}://{bind_host}:{PORT}/")
    if cfg["has_lan_bind"]:
        print(f"Allowlist IPs: {sorted(ALLOWED_CLIENT_IPS)} auth={AUTH_ENABLED} tls={TLS_ENABLED}")
    print("Press Ctrl+C to stop.")

    for _bh, srv in servers[1:]:
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        threads.append(t)

    try:
        servers[0][1].serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped.")
    finally:
        for _bh, srv in servers:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        if pid_file and os.path.exists(pid_file):
            try:
                with open(pid_file, "r", encoding="utf-8") as pf:
                    owner = pf.read().strip()
                if owner == str(os.getpid()):
                    os.unlink(pid_file)
            except OSError:
                pass


if __name__ == "__main__":
    main()
