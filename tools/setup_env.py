#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Idempotent environment checker, virtualenv creator, and dependency installer.

Designed for fresh Windows PCs (handles Chinese paths, spaces, non-system drives).
Zero dependency on Antigravity, Clash Verge, AI APIs, or developer accounts.
Never silently downloads unverified binaries; hard timeouts on all subprocess calls.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
VENV_DIR = ROOT / ".venv"
REQ_FILE = ROOT / "requirements.txt"
LOGS_DIR = ROOT / "data" / "logs"
REPORT_FILE = LOGS_DIR / "setup_env_report.json"
SESSION_PS1 = TOOLS_DIR / "r45f_uia_session.ps1"

MIN_PYTHON = (3, 11)
OFFICIAL_PYTHON_URL = "https://www.python.org/downloads/windows/"


def _venv_python(root: Path = ROOT) -> Path:
    if os.name == "nt":
        return root / ".venv" / "Scripts" / "python.exe"
    return root / ".venv" / "bin" / "python"


def detect_windows_info() -> Dict[str, Any]:
    return {
        "system": platform.system(),
        "release": platform.release(),
        "version": platform.version(),
        "platform": platform.platform(),
        "is_windows": os.name == "nt",
        "project_root": str(ROOT),
        "has_non_ascii_path": any(ord(ch) > 127 for ch in str(ROOT)),
        "has_spaces_in_path": " " in str(ROOT),
        "drive": ROOT.drive or "",
    }


def check_python_version() -> Dict[str, Any]:
    vi = sys.version_info
    ok = (vi.major, vi.minor) >= MIN_PYTHON
    return {
        "ok": ok,
        "executable": sys.executable,
        "version": f"{vi.major}.{vi.minor}.{vi.micro}",
        "required": f">={MIN_PYTHON[0]}.{MIN_PYTHON[1]}",
        "install_guide": None if ok else OFFICIAL_PYTHON_URL,
    }


def ensure_venv(root: Path = ROOT, *, dry_run: bool = False) -> Dict[str, Any]:
    vdir = root / ".venv"
    vpy = _venv_python(root)
    if vpy.is_file():
        return {"ok": True, "created": False, "python": str(vpy), "venv_dir": str(vdir)}
    if dry_run:
        return {"ok": True, "created": False, "would_create": True, "venv_dir": str(vdir)}
    try:
        cp = subprocess.run(
            [sys.executable, "-m", "venv", str(vdir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90.0,
        )
        if cp.returncode != 0 or not vpy.is_file():
            return {
                "ok": False,
                "created": False,
                "error": (cp.stderr or cp.stdout or "venv_failed")[:400],
                "hint": "请确认磁盘有写入权限且 Python 包含 venv 模块，然后重新运行 SETUP.bat。",
            }
        return {"ok": True, "created": True, "python": str(vpy), "venv_dir": str(vdir)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "created": False, "error": "venv_timeout_90s"}
    except OSError as exc:
        return {"ok": False, "created": False, "error": str(exc)}


def install_requirements(vpy: Path, req_file: Path = REQ_FILE, *, skip: bool = False) -> Dict[str, Any]:
    if skip:
        return {"ok": True, "skipped": True}
    if not req_file.is_file():
        return {"ok": False, "error": f"requirements_missing:{req_file.name}"}
    try:
        cp = subprocess.run(
            [str(vpy), "-m", "pip", "install", "-r", str(req_file), "--disable-pip-version-check"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180.0,
        )
        if cp.returncode != 0:
            return {
                "ok": False,
                "error": (cp.stderr or cp.stdout or "pip_failed")[-500:],
                "hint": "请检查网络连接后重试 SETUP.bat；若无外网，仅需 Python 标准库即可运行演示模式与学生端看板。",
            }
        return {"ok": True, "skipped": False}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "pip_timeout_180s", "hint": "依赖安装超时，请检查网络或手动执行 pip install -r requirements.txt。"}


def verify_modules(py_exe: Path) -> Dict[str, Any]:
    code = (
        "import json, importlib.util; "
        "mods = ['sqlite3','json','ssl','http.server','tkinter','cryptography']; "
        "print(json.dumps({m: bool(importlib.util.find_spec(m)) for m in mods}))"
    )
    try:
        cp = subprocess.run(
            [str(py_exe), "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15.0,
        )
        if cp.returncode != 0:
            return {"ok": False, "error": (cp.stderr or "module_check_failed")[:300]}
        res = json.loads(cp.stdout.strip())
        missing_core = [k for k in ("sqlite3", "json", "ssl", "http.server") if not res.get(k)]
        return {
            "ok": len(missing_core) == 0,
            "modules": res,
            "missing_core": missing_core,
            "cryptography_ok": bool(res.get("cryptography")),
            "tkinter_ok": bool(res.get("tkinter")),
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _is_port_free(host: str, port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.4)
    try:
        s.bind((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def detect_available_ports(candidates: Optional[List[int]] = None) -> Dict[str, Any]:
    ports = candidates or [8765, 8766, 8767, 8768, 8769]
    status = {str(p): _is_port_free("127.0.0.1", p) for p in ports}
    free_list = [p for p in ports if status[str(p)]]
    return {
        "private_default_8765_free": status.get("8765", False),
        "public_default_8766_free": status.get("8766", False),
        "recommended_private_port": 8765 if status.get("8765") else (free_list[0] if free_list else None),
        "recommended_public_port": 8766 if status.get("8766") else (
            next((p for p in free_list if p != 8765), None)
        ),
        "status": status,
    }


def detect_desktop_runtime(*, skip_uia: bool = False) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "powershell_available": bool(shutil.which("powershell")),
        "powershell_version": None,
        "wechat_running": False,
        "uia_probe_ok": None,
        "maxichong_window_found": None,
        "maxichong_note": None,
        "campus_network": {"ssid": None, "wlan_ipv4": None, "atrust_status": "unknown"},
    }
    if os.name != "nt" or not out["powershell_available"]:
        out["maxichong_note"] = "非 Windows 或缺少 PowerShell，仅可使用模拟演示/看板浏览模式。"
        return out

    try:
        ps_cmd = (
            "$wx = @(Get-Process -Name 'WeChat','Weixin' -ErrorAction SilentlyContinue).Count; "
            "$ip = Get-NetIPAddress -InterfaceAlias 'WLAN' -AddressFamily IPv4 -ErrorAction SilentlyContinue "
            "| Where-Object { $_.AddressState -eq 'Preferred' -and $_.IPAddress -notmatch '^169\\.254\\.' } | Select-Object -First 1; "
            "$at = Get-NetAdapter -Name 'aTrustVNIC' -ErrorAction SilentlyContinue | Select-Object -First 1; "
            "@{ psv=$PSVersionTable.PSVersion.ToString(); wx=$wx; "
            "ip=if($ip){$ip.IPAddress}else{$null}; at=if($at){$at.Status.ToString()}else{'NotInstalled'} } "
            "| ConvertTo-Json -Compress"
        )
        cp = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
        )
        if cp.returncode == 0 and cp.stdout.strip():
            d = json.loads(cp.stdout.strip())
            out["powershell_version"] = d.get("psv")
            out["wechat_running"] = int(d.get("wx") or 0) > 0
            out["campus_network"]["wlan_ipv4"] = d.get("ip")
            out["campus_network"]["atrust_status"] = d.get("at") or "unknown"
    except Exception:
        pass

    try:
        cp_w = subprocess.run(
            ["netsh", "wlan", "show", "interfaces"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6.0,
        )
        if cp_w.returncode == 0:
            for ln in cp_w.stdout.splitlines():
                if ln.strip().startswith("SSID") and not ln.strip().startswith("BSSID"):
                    parts = ln.split(":", 1)
                    if len(parts) == 2 and parts[1].strip():
                        out["campus_network"]["ssid"] = parts[1].strip()
                        break
    except Exception:
        pass

    if not skip_uia and SESSION_PS1.is_file():
        p = subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SESSION_PS1), "-WindowTitle", "麦希充"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            so, _se = p.communicate(input='{"cmd":"ping"}\n{"cmd":"probe","include_empty_edits":false}\n{"cmd":"quit"}\n', timeout=15.0)
            lines = [ln.lstrip("\ufeff").strip() for ln in so.splitlines() if ln.strip()]
            if lines:
                out["uia_probe_ok"] = bool(json.loads(lines[0]).get("ok"))
            if len(lines) >= 2:
                pr = json.loads(lines[1])
                out["maxichong_window_found"] = bool(pr.get("ok"))
                if pr.get("ok"):
                    out["maxichong_note"] = "已检测到麦希充窗口（最小化状态：" + ("是，请还原至前台" if pr.get("is_minimized") else "否，可见") + "）"
                else:
                    out["maxichong_note"] = "未检测到打开的麦希充小程序窗口（仅影响真实采集，不影响演示与配置向导）"
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate(timeout=3.0)
            out["uia_probe_ok"] = False
            out["maxichong_note"] = "UIA 探测 15 秒超时（可先继续配置，稍后在控制面板运行故障诊断）"
        except Exception:
            out["uia_probe_ok"] = False
            out["maxichong_note"] = "UIA 探测异常"
        finally:
            if p.stdout:
                p.stdout.close()
            if p.stderr:
                p.stderr.close()
            if p.stdin:
                p.stdin.close()
    return out


def run_setup(
    *,
    root: Path = ROOT,
    check_only: bool = False,
    skip_pip: bool = False,
    skip_uia: bool = False,
    save_report: bool = True,
) -> Dict[str, Any]:
    win = detect_windows_info()
    py_chk = check_python_version()
    if not py_chk["ok"]:
        return {
            "ok": False,
            "stage": "python_check",
            "windows": win,
            "python": py_chk,
            "error": "Python 3.11+ required.",
        }

    venv_info = ensure_venv(root=root, dry_run=check_only)
    if not venv_info.get("ok"):
        return {"ok": False, "stage": "venv", "windows": win, "python": py_chk, "venv": venv_info}

    target_py = _venv_python(root) if _venv_python(root).is_file() else Path(sys.executable)
    pip_info = {"ok": True, "skipped": True} if check_only else install_requirements(target_py, root / "requirements.txt", skip=skip_pip)
    mod_info = verify_modules(target_py)
    ports = detect_available_ports()
    runtime = detect_desktop_runtime(skip_uia=skip_uia)

    # Preserve existing user data directories without touching contents
    existing_data = {
        "has_private_config": (root / "private" / "local_deployment.json").is_file(),
        "has_registry": (root / "data" / "registry" / "device_identity_master.json").is_file(),
        "has_prod_db": (root / "data" / "ecnu_charger.db").is_file(),
        "has_demo_db": (root / "data" / "demo_ecnu_charger.db").is_file(),
    }

    overall_ok = bool(py_chk["ok"] and venv_info["ok"] and pip_info["ok"] and mod_info["ok"])
    report = {
        "ok": overall_ok,
        "checked_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "windows": win,
        "python": py_chk,
        "venv": venv_info,
        "pip": pip_info,
        "modules": mod_info,
        "ports": ports,
        "runtime": runtime,
        "existing_data_preserved": existing_data,
        "independence_note": "正常运行不依赖 Antigravity、Clash Verge、任何 AI API 或开发者账号。",
    }
    if save_report and not check_only:
        logs = root / "data" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "setup_env_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ECNU-Charger v1.2.0 environment setup utility.")
    parser.add_argument("--check-only", action="store_true", help="Inspect without creating venv or installing packages.")
    parser.add_argument("--skip-pip", action="store_true", help="Skip pip install (useful for offline tests).")
    parser.add_argument("--skip-uia", action="store_true", help="Skip Windows UIA probe.")
    parser.add_argument("--no-gui", action="store_true", help="Handled by SETUP.bat wrapper.")
    parser.add_argument("--json", action="store_true", help="Output JSON summary.")
    args = parser.parse_args(argv)

    rep = run_setup(check_only=args.check_only, skip_pip=args.skip_pip, skip_uia=args.skip_uia)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(f"[Windows] {rep['windows']['platform']} (中文路径={rep['windows']['has_non_ascii_path']}, 空格={rep['windows']['has_spaces_in_path']})")
        print(f"[Python]  {rep['python']['version']} ({'OK' if rep['python']['ok'] else 'TOO OLD'}) -> {rep['python']['executable']}")
        print(f"[Venv]    {'OK' if rep.get('venv',{}).get('ok') else 'FAIL'} created={rep.get('venv',{}).get('created')} dir={rep.get('venv',{}).get('venv_dir')}")
        if not args.check_only:
            print(f"[Deps]    {'OK' if rep.get('pip',{}).get('ok') else 'FAIL'} cryptography={rep.get('modules',{}).get('cryptography_ok')} tkinter={rep.get('modules',{}).get('tkinter_ok')}")
        p = rep.get("ports", {})
        print(f"[Ports]   8765_free={p.get('private_default_8765_free')} 8766_free={p.get('public_default_8766_free')}")
        cn = rep.get("runtime", {}).get("campus_network", {})
        print(f"[Network] SSID={cn.get('ssid') or '未知'} WLAN_IPv4={cn.get('wlan_ipv4') or '未连接'} aTrust={cn.get('atrust_status')}")
        print(f"[WeChat]  running={rep.get('runtime',{}).get('wechat_running')} UIA={rep.get('runtime',{}).get('uia_probe_ok')} | {rep.get('runtime',{}).get('maxichong_note') or ''}")
        if not rep["ok"]:
            print("[ERROR] Setup incomplete. See data/logs/setup_env_report.json", file=sys.stderr)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
