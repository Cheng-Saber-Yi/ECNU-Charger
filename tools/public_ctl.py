#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Standalone lifecycle controller for the Campus Public Dashboard (port 8766).

Completely decoupled from:
- Private management server (`tools/server.py`, port 8765)
- Collector (`tools/round46_scheduler.py`)
- Antigravity / Clash Verge / AI APIs

Never modifies Windows Firewall, never spawns the collector, never writes to DB,
and refuses non-loopback campus binds unless explicitly approved in config.
"""
from __future__ import annotations

import argparse
import ctypes
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

CONFIG_EXAMPLE = ROOT / "PUBLIC_DASHBOARD_CONFIG.example.json"
DEFAULT_CONFIG = ROOT / "private" / "public_dashboard_config.json"
LOGS_DIR = ROOT / "data" / "logs"
PUBLIC_PID_FILE = LOGS_DIR / "public_dashboard.pid"
PUBLIC_LOG_FILE = LOGS_DIR / "public_dashboard.log"
DEMO_DB = ROOT / "data" / "demo_ecnu_charger.db"
PUBLIC_SERVER = TOOLS_DIR / "public_server.py"
PUBLIC_EXPORTER = TOOLS_DIR / "public_status_exporter.py"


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
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            stderr=subprocess.DEVNULL,
        ).strip()
        return json.loads(out) if out else None
    except Exception:
        return None


def find_running_public_servers() -> List[Dict[str, Any]]:
    ps = (
        "Get-CimInstance Win32_Process | Where-Object { "
        "$_.Name -match '^python' -and $_.CommandLine -match 'tools[\\\\/]+public_server\\.py' "
        "-and $_.CommandLine -notmatch 'Get-CimInstance' "
        "} | Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress"
    )
    data = _run_ps_json(ps, timeout_s=10.0)
    if not data:
        return []
    return data if isinstance(data, list) else [data]


def partition_processes_by_root(
    procs: List[Dict[str, Any]], root: Path = ROOT
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    tools_norm = str((root / "tools").resolve()).replace("/", "\\").rstrip("\\").lower() + "\\"
    same: List[Dict[str, Any]] = []
    foreign: List[Dict[str, Any]] = []
    for p in procs:
        cl = str(p.get("CommandLine") or "").replace("/", "\\").lower()
        if tools_norm in cl:
            same.append(p)
        else:
            foreign.append(p)
    return same, foreign


def detect_campus_network() -> Dict[str, Any]:
    """Detect active WLAN IPv4 (ignores aTrustVNIC & APIPA 169.254.x.x)."""
    info: Dict[str, Any] = {
        "ssid": None,
        "wlan_ipv4": None,
        "prefix_len": None,
        "profile_category": None,
        "atrust_status": "unknown",
        "clash_running": False,
    }
    try:
        wlan_txt = subprocess.check_output(
            ["netsh", "wlan", "show", "interfaces"],
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6.0,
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
        "$at = Get-NetAdapter -Name 'aTrustVNIC' -ErrorAction SilentlyContinue | Select-Object -First 1; "
        "$cl = @(Get-Process -Name 'clash-verge','verge-mihomo' -ErrorAction SilentlyContinue).Count; "
        "@{ ip=if($ip){$ip.IPAddress}else{$null}; prefix=if($ip){$ip.PrefixLength}else{$null}; "
        "cat=if($prof){$prof.NetworkCategory.ToString()}else{$null}; "
        "atrust=if($at){$at.Status.ToString()}else{'NotInstalled'}; "
        "clash=$cl } | ConvertTo-Json -Compress"
    )
    d = _run_ps_json(ps_net, timeout_s=10.0) or {}
    info["wlan_ipv4"] = d.get("ip")
    info["prefix_len"] = d.get("prefix")
    info["profile_category"] = d.get("cat")
    info["atrust_status"] = d.get("atrust") or "unknown"
    info["clash_running"] = int(d.get("clash") or 0) > 0
    return info


def check_dhcp_drift(cfg: Dict[str, Any], net: Dict[str, Any]) -> Dict[str, Any]:
    last_ip = str(cfg.get("last_bound_ipv4") or "").strip()
    cur_ip = str(net.get("wlan_ipv4") or "").strip()
    drifted = bool(last_ip and cur_ip and last_ip != cur_ip)
    msg = None
    if drifted:
        msg = (
            f"校园网 IPv4 已从 {last_ip} 变更为 {cur_ip}。"
            "未自动修改配置或防火墙；请核对后更新配置与经批准的访问范围。"
        )
    elif cfg.get("expected_ssid") and net.get("ssid") and cfg["expected_ssid"] != net["ssid"]:
        msg = f"当前 SSID 为 {net['ssid']}（预期 {cfg['expected_ssid']}），请勿擅自扩大监听范围。"
    return {
        "expected_ssid": cfg.get("expected_ssid"),
        "actual_ssid": net.get("ssid"),
        "last_bound_ipv4": last_ip or None,
        "current_ipv4": cur_ip or None,
        "drifted": drifted,
        "action_required": msg,
    }


def load_config(config_path: Path) -> Dict[str, Any]:
    if not config_path.is_file():
        return {
            "enabled": False,
            "host": "127.0.0.1",
            "port": 8766,
            "allow_campus_bind": False,
            "campus_network_approved": False,
            "expected_ssid": "ECNU-1X",
            "last_bound_ipv4": "",
            "allow_client_cidrs": [],
            "db_path": "data/ecnu_charger.db",
            "snapshot_path": "",
            "collector_status_path": "data/logs/r47_collector_status.json",
            "stale_ttl_seconds": 420,
            "cache_ttl_seconds": 5,
            "ui_refresh_seconds": 30,
            "collection_interval_seconds": 300,
        }
    return json.loads(config_path.read_text(encoding="utf-8"))


def _is_port_listening(host: str, port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.8)
    try:
        s.connect((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _http_health(host: str, port: int) -> Dict[str, Any]:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/public/health", timeout=2.5) as r:
            body = json.loads(r.read().decode("utf-8"))
            return {"ok": r.status == 200, "status": r.status, "body": body}
    except urllib.error.HTTPError as he:
        return {"ok": False, "status": he.code, "error": f"http_{he.code}"}
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}


def _spawn_detached(cmd: List[str], env: Dict[str, str], log_file: Path) -> int:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    lf = log_file.open("a", encoding="utf-8")
    try:
        if os.name == "nt":
            base_flags = 0x00000200 | 0x00000008  # CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
            breakaway = base_flags | 0x01000000   # CREATE_BREAKAWAY_FROM_JOB
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(ROOT),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=lf,
                    stderr=lf,
                    creationflags=breakaway,
                    close_fds=True,
                )
            except OSError:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(ROOT),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=lf,
                    stderr=lf,
                    creationflags=base_flags,
                    close_fds=True,
                )
        else:
            proc = subprocess.Popen(
                cmd,
                cwd=str(ROOT),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=lf,
                stderr=lf,
                start_new_session=True,
                close_fds=True,
            )
        return proc.pid
    finally:
        lf.close()


def _build_status(config_path: Path) -> Dict[str, Any]:
    cfg = load_config(config_path)
    host = str(cfg.get("host") or "127.0.0.1")
    port = int(cfg.get("port") or 8766)
    net = detect_campus_network()
    drift = check_dhcp_drift(cfg, net)
    procs, foreign = partition_processes_by_root(find_running_public_servers())
    health = _http_health(host, port) if procs else {"ok": False}
    return {
        "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "project_root": str(ROOT),
        "config_path": str(config_path),
        "config_exists": config_path.is_file(),
        "enabled_by_config": bool(cfg.get("enabled", False)),
        "host": host,
        "port": port,
        "allow_campus_bind": bool(cfg.get("allow_campus_bind", False)),
        "campus_network_approved": bool(cfg.get("campus_network_approved", False)),
        "network": net,
        "dhcp_drift": drift,
        "public_server": {
            "running": len(procs) > 0,
            "pids": [p["ProcessId"] for p in procs],
            "foreign_pids": [p["ProcessId"] for p in foreign],
            "pid_file": _read_pid_file(PUBLIC_PID_FILE),
            "port_in_use": _is_port_listening(host, port),
            "health": health,
        },
        "dependencies_note": "独立运行，不依赖 Antigravity、Clash Verge 或 AI API，也不启动采集器。",
        "firewall_note": "本控制器不会自动修改 Windows 防火墙或开放公网端口。",
    }


def cmd_start(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config)
    cfg = load_config(cfg_path)
    host = str(args.host or cfg.get("host") or "127.0.0.1").strip()
    port = int(args.port if args.port is not None else (cfg.get("port") or 8766))

    if port == 8765:
        print("[ERROR] 端口 8765 为私人管理端保留，共享端必须使用独立端口（默认 8766）。", file=sys.stderr)
        return 2

    if not args.demo and not args.allow_disabled and not bool(cfg.get("enabled", False)):
        print(
            "[ERROR] 校园共享服务默认关闭（enabled=false）。"
            "如需本机隔离测试，请传 --demo 或 --allow-disabled；"
            "如需长期启用，请在 private/public_dashboard_config.json 中显式设置 enabled=true。",
            file=sys.stderr,
        )
        return 10

    if host in ("0.0.0.0", "::", "*"):
        print(f"[ERROR] 禁止通配监听地址 {host}。", file=sys.stderr)
        return 2
    try:
        ip = ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError:
        print(f"[ERROR] 无效的监听 IPv4 地址：{host}", file=sys.stderr)
        return 2
    is_loopback = str(ip) in ("127.0.0.1",)
    if not is_loopback:
        if not (bool(cfg.get("allow_campus_bind", False)) and bool(cfg.get("campus_network_approved", False))):
            print(
                "[ERROR] 未经校园网络授权确认，拒绝将共享服务监听地址扩大到非 127.0.0.1 地址！"
                "请先完成审批并显式配置 allow_campus_bind=true 与 campus_network_approved=true。",
                file=sys.stderr,
            )
            return 11
        net = detect_campus_network()
        drift = check_dhcp_drift(cfg, net)
        if drift["drifted"]:
            print(f"[ERROR] {drift['action_required']}", file=sys.stderr)
            return 12

    existing, foreign = partition_processes_by_root(find_running_public_servers())
    if foreign:
        print(
            f"[ERROR] 检测到其他目录的 public_server.py 正在运行（PID={[p['ProcessId'] for p in foreign]}），拒绝冲突启动。",
            file=sys.stderr,
        )
        return 13
    if existing:
        print(json.dumps({"public_server": "already_running", "pids": [p["ProcessId"] for p in existing]}, ensure_ascii=False))
        return 0
    if _is_port_listening(host, port):
        print(f"[ERROR] 端口 {host}:{port} 已被其他进程占用，请先排查端口冲突。", file=sys.stderr)
        return 14

    env = os.environ.copy()
    for k in list(env):
        if k.startswith("ECNU_"):
            env.pop(k, None)

    cmd = [sys.executable, "-u", str(PUBLIC_SERVER), "--host", host, "--port", str(port)]
    if args.demo:
        if not DEMO_DB.is_file():
            print(f"[ERROR] 演示数据库不存在：{DEMO_DB}。请先运行 python tools/init_demo_db.py", file=sys.stderr)
            return 15
        env["ECNU_PUBLIC_DB"] = str(DEMO_DB.resolve())
        env["ECNU_PUBLIC_COLLECTOR_STATUS_PATH"] = str((LOGS_DIR / "demo_collector_status.json").resolve())
        cmd.extend(["--db", str(DEMO_DB.resolve()), "--allow-disabled"])
    else:
        if args.snapshot:
            snap_p = Path(args.snapshot).resolve()
            if not snap_p.is_file():
                print(f"[ERROR] 共享快照文件不存在：{snap_p}", file=sys.stderr)
                return 15
            cmd.extend(["--snapshot", str(snap_p)])
        elif args.db:
            db_p = Path(args.db).resolve()
            if not db_p.is_file():
                print(f"[ERROR] 数据源数据库不存在：{db_p}", file=sys.stderr)
                return 15
            cmd.extend(["--db", str(db_p)])
        elif cfg.get("snapshot_path"):
            snap_p = Path(cfg["snapshot_path"])
            if not snap_p.is_absolute():
                snap_p = ROOT / snap_p
            if not snap_p.is_file():
                print(f"[ERROR] 共享快照文件不存在：{snap_p}", file=sys.stderr)
                return 15
            cmd.extend(["--snapshot", str(snap_p)])
        else:
            db_p = Path(cfg.get("db_path") or "data/ecnu_charger.db")
            if not db_p.is_absolute():
                db_p = ROOT / db_p
            if not db_p.is_file():
                print(f"[ERROR] 数据源数据库不存在：{db_p}", file=sys.stderr)
                return 15
            cmd.extend(["--db", str(db_p)])
        if args.allow_disabled:
            cmd.append("--allow-disabled")
        if cfg_path.is_file():
            cmd.extend(["--config", str(cfg_path)])

    env["ECNU_PUBLIC_PID_FILE"] = str(PUBLIC_PID_FILE)
    if args.dry_run:
        print(json.dumps({"dry_run": True, "host": host, "port": port, "cmd": cmd}, ensure_ascii=False))
        return 0

    pid = _spawn_detached(cmd, env, PUBLIC_LOG_FILE)
    time.sleep(1.5)
    hp = _http_health(host, port)
    ok = bool(hp.get("ok") or hp.get("status") == 503)  # 503 means bound & honestly reporting degraded data
    print(json.dumps({
        "public_server": "started" if ok else "check_log",
        "pid": pid,
        "url": f"http://{host}:{port}/",
        "health": hp,
        "log": str(PUBLIC_LOG_FILE),
    }, ensure_ascii=False))
    return 0 if ok else 16


def cmd_stop(args: argparse.Namespace) -> int:
    procs, foreign = partition_processes_by_root(find_running_public_servers())
    out: Dict[str, Any] = {}
    if not procs:
        out["public_server"] = "not_running"
    else:
        stopped = []
        for p in procs:
            pid = int(p["ProcessId"])
            try:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=8,
                    )
                else:
                    os.kill(pid, 15)
                stopped.append(pid)
            except Exception:
                pass
        if PUBLIC_PID_FILE.exists():
            try:
                PUBLIC_PID_FILE.unlink()
            except OSError:
                pass
        out["public_server"] = {"stopped_pids": stopped}
    if foreign:
        out["foreign_warning"] = {
            "pids": [p["ProcessId"] for p in foreign],
            "note": "发现其他目录的 public_server.py，未自动终止。",
        }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ECNU-Charger Campus Public Dashboard Controller")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("detect-ip", help="Detect campus WLAN IPv4 (no aTrustVNIC)")
    sub.add_parser("status", help="Show public dashboard status, DHCP drift, and port state")
    sub.add_parser("init-config", help="Copy PUBLIC_DASHBOARD_CONFIG.example.json -> private/public_dashboard_config.json")

    p_st = sub.add_parser("start", help="Start isolated public dashboard service")
    p_st.add_argument("--demo", action="store_true", help="Loopback-only test mode using synthetic demo DB")
    p_st.add_argument("--allow-disabled", action="store_true", help="Allow loopback start even when config enabled=false")
    p_st.add_argument("--host", default=None)
    p_st.add_argument("--port", type=int, default=None)
    p_st.add_argument("--db", default=None)
    p_st.add_argument("--snapshot", default=None)
    p_st.add_argument("--dry-run", action="store_true")

    sub.add_parser("stop", help="Stop public dashboard service (does not touch private server or collector)")

    p_ex = sub.add_parser("export-snapshot", help="One-shot export of sanitized public_status.json")
    p_ex.add_argument("--db", default=str(ROOT / "data" / "ecnu_charger.db"))
    p_ex.add_argument("--out", default=str(ROOT / "data" / "public" / "public_status.json"))

    args = parser.parse_args(argv)
    if args.cmd == "detect-ip":
        print(json.dumps(detect_campus_network(), ensure_ascii=False, indent=2))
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
    if args.cmd == "export-snapshot":
        cp = subprocess.run(
            [sys.executable, "-u", str(PUBLIC_EXPORTER), "--db", args.db, "--out", args.out],
            timeout=15.0,
        )
        return cp.returncode
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
