#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ECNU-Charger Round 4.8D — Standalone Lifecycle Controller (No Antigravity Dependency).

Subcommands:
  detect-ip    Detect active campus WLAN IPv4 (never uses aTrustVNIC / APIPA / 0.0.0.0)
  check-env    Check Python, AC power/sleep, aTrust, Clash Verge, DB, and 麦希充 window (15s timeout)
  status       Show server, collector, DHCP drift, DB, and heartbeat status
  start        Launch dashboard server and/or collector detached from terminal/IDE
  stop         Gracefully stop collector (wait for transaction commit) and/or server
  init-config  Copy MONITOR_CONFIG.example.json -> private/monitor_config.json (never overwrites)

Safety invariants:
- Default mode is local_only (127.0.0.1:8765).
- Remote mode refuses 0.0.0.0/::, requires ECNU_AUTH_ENABLED=1 AND HTTPS cert/key AND exact allow_client_ips.
- Never modifies Windows Firewall, network settings, or DB Schema v5.
- Never calls init_db().
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

CONFIG_EXAMPLE = ROOT / "MONITOR_CONFIG.example.json"
DEFAULT_CONFIG = ROOT / "private" / "monitor_config.json"
LOGS_DIR = ROOT / "data" / "logs"
SERVER_PID_FILE = LOGS_DIR / "r47_server.pid"
COLLECTOR_PID_FILE = LOGS_DIR / "r47_collector.pid"
COLLECTOR_STATUS_FILE = LOGS_DIR / "r47_collector_status.json"
STOP_FLAG_FILE = LOGS_DIR / "r47_stop.flag"
SERVER_LOG_FILE = LOGS_DIR / "r48d_server.log"
COLLECTOR_STDOUT_LOG = LOGS_DIR / "r48d_collector_stdout.log"
PROD_DB = ROOT / "data" / "ecnu_charger.db"
SESSION_PS1 = TOOLS_DIR / "r45f_uia_session.ps1"


def _mask_digits(txt: Any) -> str:
    return re.sub(r"\b\d{12,16}\b", "[REDACTED_CODE]", str(txt or ""))


def _is_pid_alive(pid: Optional[int]) -> bool:
    if not pid or int(pid) <= 0:
        return False
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, int(pid))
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
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _read_pid_file(path: Path) -> Optional[int]:
    if not path.is_file():
        return None
    try:
        v = int(path.read_text(encoding="utf-8").strip())
        return v if v > 0 else None
    except Exception:
        return None


def _run_ps_json(cmd: str, timeout_s: float = 10.0) -> Any:
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", cmd],
            text=True, encoding="utf-8", errors="replace", timeout=timeout_s,
            stderr=subprocess.DEVNULL,
        ).strip()
        return json.loads(out) if out else None
    except Exception:
        return None


def find_running_processes(pattern: str) -> List[Dict[str, Any]]:
    ps = (
        "Get-CimInstance Win32_Process | Where-Object { "
        f"$_.Name -match '^python' -and $_.CommandLine -match '{pattern}' -and $_.CommandLine -notmatch 'Get-CimInstance' "
        "} | Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress"
    )
    data = _run_ps_json(ps, timeout_s=10.0)
    if not data:
        return []
    return data if isinstance(data, list) else [data]


def detect_campus_network() -> Dict[str, Any]:
    """Detect active physical WLAN SSID/IPv4/profile, explicitly excluding aTrustVNIC & APIPA."""
    info: Dict[str, Any] = {
        "ssid": None,
        "wlan_ipv4": None,
        "prefix_len": None,
        "profile_category": None,
        "gateway": None,
        "atrust_status": "unknown",
        "clash_running": False,
        "warning": None,
    }
    try:
        wlan_txt = subprocess.check_output(
            ["netsh", "wlan", "show", "interfaces"],
            text=True, encoding="utf-8", errors="replace", timeout=6.0,
        )
        m = re.search(r"^\s*SSID\s*:\s*(.+)$", wlan_txt, re.M)
        if m:
            info["ssid"] = m.group(1).strip()
    except Exception:
        pass

    ps_net = (
        "$ip = Get-NetIPAddress -InterfaceAlias 'WLAN' -AddressFamily IPv4 -ErrorAction SilentlyContinue "
        "| Where-Object { $_.AddressState -eq 'Preferred' -and $_.IPAddress -notmatch '^169\\.254\\.' } | Select-Object -First 1; "
        "$prof = Get-NetConnectionProfile -InterfaceAlias 'WLAN' -ErrorAction SilentlyContinue | Select-Object -First 1; "
        "$rt = Get-NetRoute -InterfaceAlias 'WLAN' -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | Select-Object -First 1; "
        "$at = Get-NetAdapter -Name 'aTrustVNIC' -ErrorAction SilentlyContinue | Select-Object -First 1; "
        "$cl = @(Get-Process -Name 'clash-verge','verge-mihomo' -ErrorAction SilentlyContinue).Count; "
        "@{ ip=if($ip){$ip.IPAddress}else{$null}; prefix=if($ip){$ip.PrefixLength}else{$null}; "
        "cat=if($prof){$prof.NetworkCategory.ToString()}else{$null}; "
        "gw=if($rt){$rt.NextHop}else{$null}; "
        "atrust=if($at){$at.Status.ToString()}else{'NotInstalled'}; "
        "clash=$cl } | ConvertTo-Json -Compress"
    )
    d = _run_ps_json(ps_net, timeout_s=10.0) or {}
    info["wlan_ipv4"] = d.get("ip")
    info["prefix_len"] = d.get("prefix")
    info["profile_category"] = d.get("cat")
    info["gateway"] = d.get("gw")
    info["atrust_status"] = d.get("atrust") or "unknown"
    info["clash_running"] = int(d.get("clash") or 0) > 0
    if info["atrust_status"] == "Up":
        info["warning"] = "检测到电脑端 aTrust 已连接（建议长期部署时关闭，以避免 220+ 条分流路由绕行校园网）。"
    if not info["wlan_ipv4"]:
        info["warning"] = "未检测到活跃 WLAN IPv4 地址（仅可使用 local_only 127.0.0.1 模式）。"
    return info


def load_config(config_path: Path) -> Dict[str, Any]:
    if not config_path.is_file():
        return {
            "mode": "local_only",
            "port": 8765,
            "expected_ssid": "",
            "last_bound_ipv4": "",
            "allow_client_ips": [],
            "auth_enabled": False,
            "auth_config_path": "private/auth_config.json",
            "tls_enabled": False,
            "tls_cert_path": "private/tls/server.crt",
            "tls_key_path": "private/tls/server.key",
            "collector_interval_s": 300,
            "auto_backup_every": 12,
            "strict_stop_anomaly": True,
        }
    return json.loads(config_path.read_text(encoding="utf-8"))


def check_dhcp_drift(cfg: Dict[str, Any], net: Dict[str, Any]) -> Dict[str, Any]:
    last_ip = str(cfg.get("last_bound_ipv4") or "").strip()
    cur_ip = str(net.get("wlan_ipv4") or "").strip()
    drifted = bool(last_ip and cur_ip and last_ip != cur_ip)
    out: Dict[str, Any] = {
        "expected_ssid": cfg.get("expected_ssid"),
        "actual_ssid": net.get("ssid"),
        "last_bound_ipv4": last_ip or None,
        "current_ipv4": cur_ip or None,
        "drifted": drifted,
        "action_required": None,
    }
    if drifted:
        out["action_required"] = (
            f"校园网 DHCP IP 已从 {last_ip} 变更为 {cur_ip}！请勿开放整个网段；"
            f"更新 private/monitor_config.json 的 last_bound_ipv4，用 tools/auth_tls_setup.py init-tls --ip {cur_ip} "
            "重签 TLS 证书，并在管理员 PowerShell 更新对应单 IP 防火墙规则。"
        )
    elif cfg.get("expected_ssid") and net.get("ssid") and cfg["expected_ssid"] != net["ssid"]:
        out["action_required"] = f"当前 SSID 为 {net['ssid']}（配置预期 {cfg['expected_ssid']}），请核对网络后再启用远程监听。"
    return out


def _check_power_and_window() -> Dict[str, Any]:
    res: Dict[str, Any] = {"power": {}, "maxichong_window": {}}
    ps_pwr = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$ps = [System.Windows.Forms.SystemInformation]::PowerStatus; "
        "$slp = (powercfg /q SCHEME_CURRENT SUB_SLEEP STANDBYIDLE | Select-String '当前交流电源设置索引|Current AC Power Setting Index' | Select-Object -First 1); "
        "$hib = (powercfg /q SCHEME_CURRENT SUB_SLEEP HIBERNATEIDLE | Select-String '当前交流电源设置索引|Current AC Power Setting Index' | Select-Object -First 1); "
        "@{ ac_line=$ps.PowerLineStatus.ToString(); battery_pct=[math]::Round($ps.BatteryLifePercent*100,1); "
        "standby_ac=if($slp){$slp.Line.Trim()}else{'unknown'}; hibernate_ac=if($hib){$hib.Line.Trim()}else{'unknown'} } | ConvertTo-Json -Compress"
    )
    res["power"] = _run_ps_json(ps_pwr, timeout_s=8.0) or {}

    # Timed isolated read-only probe via r45f_uia_session.ps1 (15s hard timeout)
    if SESSION_PS1.is_file():
        p = subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SESSION_PS1), "-WindowTitle", "麦希充"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
        try:
            payload = json.dumps({"cmd": "probe", "include_empty_edits": False}) + "\n" + json.dumps({"cmd": "quit"}) + "\n"
            out, _err = p.communicate(input=payload, timeout=15.0)
            lines = [ln.lstrip("\ufeff").strip() for ln in out.splitlines() if ln.strip()]
            if lines:
                pr = json.loads(lines[0])
                if pr.get("ok"):
                    ctls = pr.get("controls", [])
                    names = {str(c.get("name") or "").strip() for c in ctls}
                    login_expired = any(any(tok in nm for tok in ("请重新登录", "登录已过期")) for nm in names)
                    on_home = ("输入编码充电" in names and "扫码用电" in names)
                    res["maxichong_window"] = {
                        "found": True,
                        "is_minimized": pr.get("is_minimized"),
                        "is_visible": pr.get("is_visible"),
                        "rect": pr.get("win32_rect"),
                        "on_home": on_home,
                        "login_expired": login_expired,
                    }
                else:
                    res["maxichong_window"] = {"found": False, "error": pr.get("error")}
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate(timeout=3)
            res["maxichong_window"] = {"found": False, "error": "probe_timeout_15s"}
        except Exception as exc:
            res["maxichong_window"] = {"found": False, "error": _mask_digits(exc)}
    return res


def _normalize_cmd(cmd: Any) -> str:
    return str(cmd or "").replace("/", "\\").lower()


def partition_processes_by_root(procs: List[Dict[str, Any]], root: Path = ROOT) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Split matching python processes into (same_project_root, foreign_project_root).

    Matches exact '<root>\\tools\\' so nested subdirectories like '<root>\\release_candidate\\...\\tools\\'
    are strictly classified as FOREIGN processes!
    """
    tools_norm = str((root / "tools").resolve()).replace("/", "\\").rstrip("\\").lower() + "\\"
    same: List[Dict[str, Any]] = []
    foreign: List[Dict[str, Any]] = []
    for p in procs:
        cl = _normalize_cmd(p.get("CommandLine"))
        if tools_norm in cl:
            same.append(p)
        else:
            foreign.append(p)
    return same, foreign


def _is_port_listening(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.8)
    try:
        s.connect(("127.0.0.1", int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _is_prod_write_enabled() -> bool:
    try:
        import round46_prod_writer as r46w  # noqa: E402
        if bool(getattr(r46w, "PRODUCTION_WRITE_ENABLED", False)):
            return True
        fn = getattr(r46w, "is_local_prod_write_authorized", None)
        target_db = Path(os.environ.get("ECNU_DB") or PROD_DB)
        return bool(fn and fn(target_db))
    except Exception:
        return False


def _db_health(db_path: Optional[Path] = None) -> Dict[str, Any]:
    target = Path(db_path) if db_path is not None else Path(os.environ.get("ECNU_DB") or PROD_DB)
    if not target.is_file():
        return {"ok": False, "path": str(target), "error": "prod_db_missing"}
    uri = "file:" + quote(target.resolve().as_posix(), safe="/:") + "?mode=ro&immutable=1"
    c = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        ic = [r[0] for r in c.execute("PRAGMA integrity_check").fetchall()]
        fk = len(c.execute("PRAGMA foreign_key_check").fetchall())
        has_sm = bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone())
        schema_ver = c.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0] if has_sm else 0
        snaps = c.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] if has_sm else 0
        last_cap = c.execute("SELECT MAX(captured_at) FROM snapshots WHERE fetch_status='SUCCESS' AND is_historical=0").fetchone()[0] if schema_ver >= 5 else None
    except Exception as exc:
        return {"ok": False, "path": str(target), "error": _mask_digits(exc)}
    finally:
        c.close()
    return {
        "ok": (ic == ["ok"] and fk == 0 and schema_ver >= 5),
        "path": str(target),
        "size_bytes": target.stat().st_size,
        "schema_version": schema_ver,
        "integrity_check": ic,
        "foreign_key_issues": fk,
        "snapshots": snaps,
        "latest_captured_at": last_cap,
    }


def _http_health(port: int) -> Dict[str, Any]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2.5) as r:
            return {"ok": r.status == 200, "status": r.status, "scheme": "http"}
    except Exception:
        # Try HTTPS on 127.0.0.1 (ignoring cert hostname solely for local self-probe status)
        import ssl
        try:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            with urllib.request.urlopen(f"https://127.0.0.1:{port}/api/health", timeout=2.5, context=ctx) as r:
                return {"ok": r.status == 200, "status": r.status, "scheme": "https"}
        except Exception as e:
            return {"ok": False, "error": type(e).__name__}


def _build_status(config_path: Path) -> Dict[str, Any]:
    cfg = load_config(config_path)
    port = int(cfg.get("port", 8765))
    net = detect_campus_network()
    drift = check_dhcp_drift(cfg, net)
    srv_procs, srv_foreign = partition_processes_by_root(find_running_processes(r"tools[\\/]+server\.py"))
    col_procs, col_foreign = partition_processes_by_root(find_running_processes(r"tools[\\/]+round46_scheduler\.py"))
    col_hb = None
    if COLLECTOR_STATUS_FILE.is_file():
        try:
            col_hb = json.loads(COLLECTOR_STATUS_FILE.read_text(encoding="utf-8"))
        except Exception:
            col_hb = {"state": "UNREADABLE"}
    return {
        "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "python": sys.executable,
        "python_version": sys.version.split()[0],
        "project_root": str(ROOT),
        "config_path": str(config_path),
        "config_exists": config_path.is_file(),
        "mode": cfg.get("mode", "local_only"),
        "network": net,
        "dhcp_drift": drift,
        "server": {
            "running": len(srv_procs) > 0,
            "pids": [p["ProcessId"] for p in srv_procs],
            "foreign_pids": [p["ProcessId"] for p in srv_foreign],
            "pid_file": _read_pid_file(SERVER_PID_FILE),
            "health": _http_health(port) if (srv_procs or srv_foreign) else {"ok": False},
        },
        "collector": {
            "running": len(col_procs) > 0,
            "pids": [p["ProcessId"] for p in col_procs],
            "foreign_pids": [p["ProcessId"] for p in col_foreign],
            "pid_file": _read_pid_file(COLLECTOR_PID_FILE),
            "heartbeat": col_hb,
        },
        "clash_note": "Clash Verge 仅用于 Antigravity 开发环境，监测系统运行不依赖 Clash Verge。",
        "database": _db_health(),
    }


def _spawn_detached(cmd: List[str], env: Dict[str, str], log_file: Path) -> int:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    lf = log_file.open("a", encoding="utf-8")
    try:
        if os.name == "nt":
            base_flags = 0x00000200 | 0x00000008  # CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
            breakaway = base_flags | 0x01000000   # CREATE_BREAKAWAY_FROM_JOB
            try:
                proc = subprocess.Popen(
                    cmd, cwd=str(ROOT), env=env,
                    stdin=subprocess.DEVNULL, stdout=lf, stderr=lf,
                    creationflags=breakaway, close_fds=True,
                )
            except OSError:
                proc = subprocess.Popen(
                    cmd, cwd=str(ROOT), env=env,
                    stdin=subprocess.DEVNULL, stdout=lf, stderr=lf,
                    creationflags=base_flags, close_fds=True,
                )
        else:
            proc = subprocess.Popen(
                cmd, cwd=str(ROOT), env=env,
                stdin=subprocess.DEVNULL, stdout=lf, stderr=lf,
                start_new_session=True, close_fds=True,
            )
        return proc.pid
    finally:
        lf.close()


def _overview_db_ok(port: int, scheme: str = "http") -> Dict[str, Any]:
    try:
        url = f"{scheme}://127.0.0.1:{port}/api/v5/overview"
        if scheme == "https":
            import ssl
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            req = urllib.request.urlopen(url, timeout=3.0, context=ctx)
        else:
            req = urllib.request.urlopen(url, timeout=3.0)
        with req as r:
            body = json.loads(r.read().decode("utf-8"))
        if body.get("error"):
            return {"ok": False, "error": body.get("error")}
        return {"ok": True, "db_name": body.get("db_name"), "is_demo": body.get("is_demo", False)}
    except urllib.error.HTTPError as he:
        # 401 is expected in remote auth-enabled mode (DB preflight already verified!)
        if he.code == 401:
            return {"ok": True, "auth_required": True}
        return {"ok": False, "error": f"http_{he.code}"}
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}


def cmd_start(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config)
    cfg = load_config(cfg_path)
    mode = args.mode or cfg.get("mode", "local_only")
    port = int(cfg.get("port", 8765))
    component = args.component

    # Preflight 1: Target database check BEFORE launching either server or collector.
    env_db = (os.environ.get("ECNU_DB") or "").strip()
    target_db = Path(env_db) if env_db else PROD_DB
    if component in ("all", "collector") and env_db and target_db.name.lower().startswith("demo"):
        print(f"[ERROR] 检测到 ECNU_DB 指向演示库 ({target_db.name})，禁止启动生产采集器！请清空 ECNU_DB。", file=sys.stderr)
        return 15
    if component in ("all", "collector") and not _is_prod_write_enabled():
        print(
            "[ERROR] 当前目录为脱敏发布候选/模板目录（PRODUCTION_WRITE_ENABLED=False），"
            "禁止在此启动生产采集或生产看板。体验演示请运行 START_DEMO.bat，实机采集请切换到原始生产项目目录。",
            file=sys.stderr,
        )
        return 11
    dbh = _db_health(target_db)
    if not dbh.get("ok"):
        print(f"[ERROR] 目标数据库预检失败，拒绝启动服务/采集器: {json.dumps(dbh, ensure_ascii=False)}", file=sys.stderr)
        return 10

    # Preflight 2: Reject foreign-root processes or port conflict before spawning anything.
    existing_srv, foreign_srv = partition_processes_by_root(find_running_processes(r"tools[\\/]+server\.py"))
    existing_col, foreign_col = partition_processes_by_root(find_running_processes(r"tools[\\/]+round46_scheduler\.py"))
    if component in ("all", "server") and foreign_srv:
        print(
            f"[ERROR] 检测到其他目录的 server.py 正在占用服务（PID={[p['ProcessId'] for p in foreign_srv]}），"
            "拒绝启动或错误复用！请先停止冲突进程。",
            file=sys.stderr,
        )
        return 12
    if component in ("all", "collector") and foreign_col:
        print(
            f"[ERROR] 检测到其他目录的 round46_scheduler.py 正在运行（PID={[p['ProcessId'] for p in foreign_col]}），"
            "拒绝并发启动！",
            file=sys.stderr,
        )
        return 12
    if component in ("all", "server") and not existing_srv and _is_port_listening(port):
        print(f"[ERROR] 端口 127.0.0.1:{port} 已被其他进程占用，拒绝启动。", file=sys.stderr)
        return 13

    # Preflight 3: Fail fast if 麦希充 window is missing, minimized, hidden, or logged out (before spawning anything).
    if component in ("all", "collector") and not args.dry_run and not getattr(args, "skip_window_check", False):
        mw = _check_power_and_window().get("maxichong_window") or {}
        if not mw.get("found"):
            print(f"[ERROR] 未检测到麦希充小程序窗口（{mw.get('error') or 'not_found'}），已阻止启动无效采集。", file=sys.stderr)
            return 14
        if mw.get("is_minimized"):
            print("[ERROR] 麦希充小程序窗口当前处于最小化状态！请先将其还原至主屏幕可见区域（底边在任务栏上方），再重新运行 START_LOCAL_MONITOR.bat。", file=sys.stderr)
            return 14
        if mw.get("is_visible") is False:
            print("[ERROR] 麦希充小程序窗口当前不可见，已阻止启动无效采集。", file=sys.stderr)
            return 14
        if mw.get("login_expired"):
            print("[ERROR] 麦希充小程序登录已过期，请重新登录后再启动。", file=sys.stderr)
            return 14

    if component in ("all", "server"):
        if existing_srv:
            print(json.dumps({"server": "already_running", "project_root": str(ROOT), "db_path": str(target_db), "pids": [p["ProcessId"] for p in existing_srv]}, ensure_ascii=False))
        else:
            env = os.environ.copy()
            env["ECNU_PORT"] = str(port)
            env["ECNU_PID_FILE"] = str(SERVER_PID_FILE)
            env["ECNU_DB"] = str(target_db.resolve())
            for k in ("ECNU_HOST", "ECNU_HOSTS", "ECNU_ALLOW_IPS", "ECNU_AUTH_ENABLED", "ECNU_AUTH_CONFIG", "ECNU_TLS_CERT", "ECNU_TLS_KEY", "ECNU_REMOTE_MODE"):
                env.pop(k, None)

            if mode == "remote":
                net = detect_campus_network()
                drift = check_dhcp_drift(cfg, net)
                cur_ip = net.get("wlan_ipv4")
                if not cur_ip:
                    print("[ERROR] 未检测到活跃 WLAN IPv4，拒绝启动远程模式。", file=sys.stderr)
                    return 2
                if drift["drifted"]:
                    print(f"[ERROR] {drift['action_required']}", file=sys.stderr)
                    return 3
                allow_ips = [str(ipaddress.IPv4Address(x)) for x in (cfg.get("allow_client_ips") or [])]
                if not allow_ips:
                    print("[ERROR] private/monitor_config.json 未配置 allow_client_ips（禁止无条件放开网段）。", file=sys.stderr)
                    return 4
                auth_cfg = ROOT / str(cfg.get("auth_config_path") or "private/auth_config.json")
                tls_cert = ROOT / str(cfg.get("tls_cert_path") or "private/tls/server.crt")
                tls_key = ROOT / str(cfg.get("tls_key_path") or "private/tls/server.key")
                if not cfg.get("auth_enabled") or not auth_cfg.is_file():
                    print("[ERROR] 远程模式必须启用认证且存在 private/auth_config.json（先运行 tools/auth_tls_setup.py init-auth）。", file=sys.stderr)
                    return 5
                if not cfg.get("tls_enabled") or not tls_cert.is_file() or not tls_key.is_file():
                    print("[ERROR] 远程模式必须启用 HTTPS（先运行 tools/auth_tls_setup.py init-tls）。", file=sys.stderr)
                    return 6
                env["ECNU_HOSTS"] = f"127.0.0.1,{cur_ip}"
                env["ECNU_ALLOW_IPS"] = ",".join(allow_ips)
                env["ECNU_AUTH_ENABLED"] = "1"
                env["ECNU_AUTH_CONFIG"] = str(auth_cfg)
                env["ECNU_TLS_CERT"] = str(tls_cert)
                env["ECNU_TLS_KEY"] = str(tls_key)
                env["ECNU_REMOTE_MODE"] = "1"

            if args.dry_run:
                print(json.dumps({"dry_run": True, "component": "server", "project_root": str(ROOT), "db_path": str(target_db), "mode": mode, "hosts": env.get("ECNU_HOSTS", "127.0.0.1"), "port": port}, ensure_ascii=False))
            else:
                pid = _spawn_detached([sys.executable, "-u", str(TOOLS_DIR / "server.py")], env, SERVER_LOG_FILE)
                time.sleep(1.5)
                hp = _http_health(port)
                ov = _overview_db_ok(port, hp.get("scheme", "http")) if hp.get("ok") else {"ok": False, "error": "health_failed"}
                ok_srv = bool(hp.get("ok") and ov.get("ok"))
                print(json.dumps({"server": "started" if ok_srv else "check_log", "pid": pid, "project_root": str(ROOT), "db_path": str(target_db), "mode": mode, "health": hp, "overview_check": ov, "log": str(SERVER_LOG_FILE)}, ensure_ascii=False))
                if not ok_srv:
                    print("[ERROR] HTTP 服务启动自检失败，已中止后续采集器启动。", file=sys.stderr)
                    return 16

    if component in ("all", "collector"):
        if existing_col:
            print(json.dumps({"collector": "already_running", "project_root": str(ROOT), "pids": [p["ProcessId"] for p in existing_col]}, ensure_ascii=False))
        else:
            cmd = [
                sys.executable, "-u", str(TOOLS_DIR / "round46_scheduler.py"),
                "--live", "--prod", "--allow-prod-write",
                "--cycles", str(args.cycles),
                "--interval-s", str(cfg.get("collector_interval_s", 300)),
                "--auto-backup-every", str(cfg.get("auto_backup_every", 12)),
                "--status-path", str(COLLECTOR_STATUS_FILE),
                "--stop-flag", str(STOP_FLAG_FILE),
                "--pid-file", str(COLLECTOR_PID_FILE),
            ]
            if cfg.get("strict_stop_anomaly", True):
                cmd.append("--strict-stop-anomaly")
            if args.dry_run:
                print(json.dumps({"dry_run": True, "component": "collector", "project_root": str(ROOT), "db_path": str(target_db), "cmd": cmd}, ensure_ascii=False))
            else:
                if STOP_FLAG_FILE.exists():
                    STOP_FLAG_FILE.unlink()
                cenv = os.environ.copy()
                cenv.pop("ECNU_DB", None)
                pid = _spawn_detached(cmd, cenv, COLLECTOR_STDOUT_LOG)
                print(json.dumps({"collector": "started", "pid": pid, "project_root": str(ROOT), "cycles": args.cycles, "log": str(COLLECTOR_STDOUT_LOG)}, ensure_ascii=False))
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    component = args.component
    wait_s = float(args.wait_s)
    out: Dict[str, Any] = {}

    if component in ("all", "collector"):
        col_procs, col_foreign = partition_processes_by_root(find_running_processes(r"tools[\\/]+round46_scheduler\.py"))
        if not col_procs:
            out["collector"] = "not_running"
        else:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            STOP_FLAG_FILE.write_text(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), encoding="utf-8")
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                cur_same, _ = partition_processes_by_root(find_running_processes(r"tools[\\/]+round46_scheduler\.py"))
                if not cur_same:
                    break
                time.sleep(1.0)
            rem, _ = partition_processes_by_root(find_running_processes(r"tools[\\/]+round46_scheduler\.py"))
            if not rem:
                out["collector"] = "stopped_gracefully"
                try:
                    STOP_FLAG_FILE.unlink()
                except OSError:
                    pass
            else:
                out["collector"] = {"status": "still_exiting", "pids": [p["ProcessId"] for p in rem], "note": "未强制强杀以保护正在提交的数据库事务，请稍后重试 status/stop。"}
        if col_foreign:
            out["collector_foreign_warning"] = {"pids": [p["ProcessId"] for p in col_foreign], "note": "发现其他目录的采集器进程，未自动终止。"}

    if component in ("all", "server"):
        srv_procs, srv_foreign = partition_processes_by_root(find_running_processes(r"tools[\\/]+server\.py"))
        if not srv_procs:
            out["server"] = "not_running"
        else:
            stopped = []
            for p in srv_procs:
                pid = int(p["ProcessId"])
                try:
                    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
                    stopped.append(pid)
                except Exception:
                    pass
            if SERVER_PID_FILE.exists():
                try:
                    SERVER_PID_FILE.unlink()
                except OSError:
                    pass
            out["server"] = {"stopped_pids": stopped}
        if srv_foreign:
            out["server_foreign_warning"] = {"pids": [p["ProcessId"] for p in srv_foreign], "note": "发现其他目录的 server.py 进程，未自动终止，请核对。"}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ECNU-Charger Round 4.8D standalone monitor controller")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("detect-ip", help="Detect active campus WLAN IPv4 (no aTrustVNIC)")
    sub.add_parser("check-env", help="Check power, sleep, window, DB, aTrust, and Clash Verge")
    sub.add_parser("status", help="Show server, collector, DHCP drift, and DB status")
    sub.add_parser("init-config", help="Copy MONITOR_CONFIG.example.json -> private/monitor_config.json")

    p_st = sub.add_parser("start", help="Start server and/or collector detached from IDE")
    p_st.add_argument("--component", choices=("all", "server", "collector"), default="all")
    p_st.add_argument("--mode", choices=("local_only", "remote"), default=None)
    p_st.add_argument("--cycles", type=int, default=0, help="0 = continuous 5-min polling")
    p_st.add_argument("--dry-run", action="store_true")
    p_st.add_argument("--skip-window-check", action="store_true")

    p_sp = sub.add_parser("stop", help="Gracefully stop collector and/or server")
    p_sp.add_argument("--component", choices=("all", "server", "collector"), default="all")
    p_sp.add_argument("--wait-s", type=float, default=60.0)

    args = parser.parse_args(argv)
    if args.cmd == "detect-ip":
        print(json.dumps(detect_campus_network(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "check-env":
        out = {
            "status": _build_status(Path(args.config)),
            "host_env": _check_power_and_window(),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "status":
        print(json.dumps(_build_status(Path(args.config)), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "init-config":
        dst = Path(args.config)
        if dst.exists():
            print(json.dumps({"ok": False, "reason": "config_already_exists", "path": str(dst)}, ensure_ascii=False))
            return 1
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(CONFIG_EXAMPLE, dst)
        print(json.dumps({"ok": True, "path": str(dst)}, ensure_ascii=False))
        return 0
    if args.cmd == "start":
        return cmd_start(args)
    if args.cmd == "stop":
        return cmd_stop(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
