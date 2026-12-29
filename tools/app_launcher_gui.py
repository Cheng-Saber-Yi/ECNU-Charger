#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ECNU-Charger v1.2.0 — Unified Graphical Runtime Control Panel (Tkinter).

Provides one-click controls without Antigravity, Clash Verge, or AI APIs:
  - Start / Stop monitoring (checks WeChat/麦希充 foreground, prevents duplicates)
  - Open private admin dashboard (8765) / Open & toggle student shared dashboard (8766)
  - Edit device configuration (launches Setup Wizard)
  - View runtime status / Check updates (read-only, 5s hard timeout, zero telemetry)
  - Export sanitized public_status.json / Backup DB (WAL-safe verified) / Diagnostics
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import tkinter as tk
import urllib.request
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import db_bootstrap as dbb  # noqa: E402
import device_config_manager as dcm  # noqa: E402
import public_status_exporter as pexp  # noqa: E402
import public_status_schema as pschema  # noqa: E402
import setup_env as senv  # noqa: E402

REPO_LATEST_RELEASE_API = "https://api.github.com/repos/Cheng-Saber-Yi/ECNU-Charger/releases/latest"


def _read_local_version() -> str:
    vf = ROOT / "VERSION"
    return vf.read_text(encoding="utf-8").strip() if vf.is_file() else "unknown"


class ControlPanelApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.ver = _read_local_version()
        self.title(f"ECNU-Charger v{self.ver} — 统一运行控制面板（非官方校园工具）")
        self.geometry("980x680")
        self.minsize(900, 600)
        self._busy = False
        self._closing = threading.Event()
        self._active_threads: list[threading.Thread] = []
        self._last_status: Dict[str, Any] = {}
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.vars = {
            "mode": tk.StringVar(value="读取中…"),
            "network": tk.StringVar(value="检测中…"),
            "devices": tk.StringVar(value="读取中…"),
            "freshness": tk.StringVar(value="读取中…"),
            "last_cap": tk.StringVar(value="读取中…"),
            "collector": tk.StringVar(value="读取中…"),
            "priv_srv": tk.StringVar(value="读取中…"),
            "pub_srv": tk.StringVar(value="读取中…"),
        }

        self._build_ui()
        self._refresh_job = self.after(200, self._refresh_async)

    def _safe_after(self, callback) -> bool:
        """Schedule UI callback only while window is alive and not closing."""
        if self._closing.is_set():
            return False
        try:
            if not self.winfo_exists():
                return False
            self.after(0, lambda: (None if self._closing.is_set() else callback()))
            return True
        except (RuntimeError, tk.TclError):
            return False

    def _on_close(self) -> None:
        self._closing.set()
        job = getattr(self, "_refresh_job", None)
        if job is not None:
            try:
                self.after_cancel(job)
            except (RuntimeError, tk.TclError):
                pass
            self._refresh_job = None
        super().destroy()

    def destroy(self) -> None:
        self._closing.set()
        job = getattr(self, "_refresh_job", None)
        if job is not None:
            try:
                self.after_cancel(job)
            except (RuntimeError, tk.TclError):
                pass
            self._refresh_job = None
        super().destroy()

    def _track_thread(self, target) -> threading.Thread:
        def _wrapped():
            try:
                target()
            finally:
                try:
                    self._active_threads.remove(t)
                except ValueError:
                    pass
        t = threading.Thread(target=_wrapped, daemon=True)
        self._active_threads.append(t)
        t.start()
        return t

    def _build_ui(self) -> None:
        hdr = ttk.Frame(self, padding=(14, 10))
        hdr.pack(fill="x")
        ttk.Label(hdr, text=f"ECNU-Charger v{self.ver} 运行控制面板", font=("Microsoft YaHei UI", 14, "bold")).pack(anchor="w")
        ttk.Label(
            hdr,
            text="独立运行 · 不依赖 Antigravity / Clash Verge / AI API\n默认采集间隔 300 秒（请勿多机高频重复采集同一批设备）",
            foreground="#64748B",
            justify="left",
        ).pack(anchor="w")

        grid = ttk.LabelFrame(self, text="实时状态概览", padding=10)
        grid.pack(fill="x", padx=14, pady=6)
        items = [
            ("当前模式：", "mode", 0, 0), ("网络 / IP：", "network", 0, 2),
            ("建档设备 / 插口：", "devices", 1, 0), ("数据新鲜度：", "freshness", 1, 2),
            ("最近采集时间：", "last_cap", 2, 0), ("采集器状态：", "collector", 2, 2),
            ("私人管理端：", "priv_srv", 3, 0), ("学生共享端：", "pub_srv", 3, 2),
        ]
        for lbl, key, r, c in items:
            ttk.Label(grid, text=lbl, foreground="#475569").grid(row=r, column=c, sticky="w", padx=(8, 2), pady=4)
            ttk.Label(grid, textvariable=self.vars[key], font=("Microsoft YaHei UI", 9, "bold")).grid(row=r, column=c + 1, sticky="w", padx=(2, 18), pady=4)

        act = ttk.LabelFrame(self, text="常用操作", padding=10)
        act.pack(fill="x", padx=14, pady=6)
        btns = [
            ("启动监测", self._start_monitor, 0, 0),
            ("停止监测", self._stop_monitor, 0, 1),
            ("打开私人管理端", self._open_private, 0, 2),
            ("打开学生共享端", self._open_public, 0, 3),
            ("编辑设备配置", self._open_wizard, 1, 0),
            ("查看运行状态", self._show_status_detail, 1, 1),
            ("导出脱敏数据", self._export_sanitized, 1, 2),
            ("数据库备份", self._backup_db, 1, 3),
            ("故障诊断", self._run_diag, 2, 0),
            ("检查更新", self._check_updates, 2, 1),
            ("启停学生共享端", self._toggle_public_server, 2, 2),
            ("刷新状态", self._refresh_async, 2, 3),
        ]
        for txt, cmd, r, c in btns:
            ttk.Button(act, text=txt, command=cmd, width=18).grid(row=r, column=c, padx=6, pady=6, sticky="ew")
        for c in range(4):
            act.columnconfigure(c, weight=1)

        log_box = ttk.LabelFrame(self, text="操作输出", padding=6)
        log_box.pack(fill="both", expand=True, padx=14, pady=(4, 12))
        self.log_txt = tk.Text(log_box, height=8, wrap="word")
        self.log_txt.pack(fill="both", expand=True)

    def _log(self, msg: str) -> None:
        if self._closing.is_set():
            return
        try:
            self.log_txt.insert("end", msg + "\n")
            self.log_txt.see("end")
        except (RuntimeError, tk.TclError):
            pass

    def _py(self) -> str:
        vpy = ROOT / ".venv" / "Scripts" / "python.exe"
        return str(vpy) if vpy.is_file() else sys.executable

    def _run_ctl_json(self, args: list[str], timeout_s: float = 20.0) -> tuple[int, str]:
        cp = subprocess.run(
            [self._py(), "-u"] + args,
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout_s,
        )
        return cp.returncode, (cp.stdout + cp.stderr).strip()

    def _refresh_async(self) -> None:
        if self._busy or self._closing.is_set():
            return
        self._busy = True

        def _worker():
            try:
                cfg = dcm.load_local_deployment_config(ROOT)
                if self._closing.is_set():
                    return
                db_p = Path(cfg.get("db_path") or "data/demo_ecnu_charger.db")
                if not db_p.is_absolute():
                    db_p = ROOT / db_p
                rc_m, out_m = self._run_ctl_json([str(TOOLS_DIR / "monitor_ctl.py"), "status"], timeout_s=15.0)
                if self._closing.is_set():
                    return
                st_m = json.loads(out_m) if rc_m == 0 and out_m.startswith("{") else {}
                rc_p, out_p = self._run_ctl_json([str(TOOLS_DIR / "public_ctl.py"), "status"], timeout_s=15.0)
                if self._closing.is_set():
                    return
                st_p = json.loads(out_p) if rc_p == 0 and out_p.startswith("{") else {}
                pub_sum = {}
                if db_p.is_file():
                    try:
                        pub_sum = pschema.build_public_status_from_db(db_p, ROOT / "data" / "logs" / "r47_collector_status.json")
                    except Exception:
                        pub_sum = {}
                self._last_status = {"deploy": cfg, "monitor": st_m, "public": st_p, "summary": pub_sum}
                self._safe_after(self._apply_status)
            except Exception as exc:
                err_msg = str(exc)
                self._safe_after(lambda m=err_msg: self._log(f"[WARN] 状态刷新异常：{m}"))
            finally:
                self._busy = False

        self._track_thread(_worker)

    def _apply_status(self) -> None:
        cfg = self._last_status.get("deploy") or {}
        st_m = self._last_status.get("monitor") or {}
        st_p = self._last_status.get("public") or {}
        ps = self._last_status.get("summary") or {}
        net = st_m.get("network") or {}
        drift = st_m.get("dhcp_drift") or {}

        mode_labels = {"demo": "模拟演示", "private_live": "私人真实监测", "campus_shared": "校园网学生共享"}
        self.vars["mode"].set(mode_labels.get(cfg.get("mode", "demo"), cfg.get("mode", "-")))
        ip_txt = f"{net.get('wlan_ipv4') or '未连WLAN'} ({net.get('ssid') or '未知'})"
        if drift.get("drifted"):
            ip_txt += " [IP已漂移!]"
        self.vars["network"].set(ip_txt)

        sm = ps.get("summary") or {}
        self.vars["devices"].set(f"{sm.get('total_devices', 0)} 台 / {sm.get('total_sockets', 0)} 口" if sm else "未初始化")
        self.vars["freshness"].set(ps.get("data_freshness") or "-")
        self.vars["last_cap"].set(ps.get("latest_captured_at") or "暂无")

        col = st_m.get("collector") or {}
        self.vars["collector"].set("运行中" if col.get("running") else "已停止")
        srv = st_m.get("server") or {}
        self.vars["priv_srv"].set("运行中" if srv.get("running") else "未运行")
        psrv = st_p.get("public_server") or {}
        self.vars["pub_srv"].set("运行中" if psrv.get("running") else ("已关闭（默认）" if not st_p.get("enabled_by_config") else "未运行"))

    def _start_monitor(self) -> None:
        cfg = dcm.load_local_deployment_config(ROOT)
        if cfg.get("mode") == "demo":
            self._log("[INFO] 模拟演示模式启动：http://127.0.0.1:8765/dashboard")
            subprocess.Popen(["cmd", "/c", "start", "", str(ROOT / "START_DEMO.bat")], cwd=str(ROOT))
            return
        if not messagebox.askyesno(
            "启动监测确认",
            "即将启动本机监测服务与 300 秒周期采集器。\n\n"
            "请确认：\n1. 微信已登录且「麦希充」小程序停留在首页并可见、未最小化；\n"
            "2. 已与同校区其他部署者分工，避免重复高频采集同一批设备。\n\n继续启动？",
            parent=self,
        ):
            return
        mode_arg = "remote" if cfg.get("private_remote_enabled") else "local_only"
        rc, out = self._run_ctl_json([str(TOOLS_DIR / "monitor_ctl.py"), "start", "--component", "all", "--mode", mode_arg], timeout_s=35.0)
        self._log(f"[start rc={rc}] {out}")
        if rc == 14:
            messagebox.showwarning("请先还原麦希充窗口", "未检测到可见的「麦希充」首页窗口，或窗口处于最小化状态！\n请先将其还原到主屏幕前台后再重试。", parent=self)
        elif rc != 0:
            messagebox.showerror("启动失败", out[-400:], parent=self)
        self._refresh_async()

    def _stop_monitor(self) -> None:
        rc, out = self._run_ctl_json([str(TOOLS_DIR / "monitor_ctl.py"), "stop", "--component", "all"], timeout_s=35.0)
        self._log(f"[stop rc={rc}] {out}")
        self._refresh_async()

    def _open_private(self) -> None:
        cfg = dcm.load_local_deployment_config(ROOT)
        port = int(cfg.get("private_port") or 8765)
        scheme = "https" if cfg.get("private_remote_enabled") else "http"
        webbrowser.open(f"{scheme}://127.0.0.1:{port}/dashboard")

    def _open_public(self) -> None:
        cfg = dcm.load_local_deployment_config(ROOT)
        port = int(cfg.get("public_port") or 8766)
        webbrowser.open(f"http://127.0.0.1:{port}/public")

    def _toggle_public_server(self) -> None:
        st_p = (self._last_status.get("public") or {}).get("public_server") or {}
        if st_p.get("running"):
            rc, out = self._run_ctl_json([str(TOOLS_DIR / "public_ctl.py"), "stop"], timeout_s=15.0)
            self._log(f"[public stop rc={rc}] {out}")
        else:
            cfg = dcm.load_local_deployment_config(ROOT)
            cmd = [str(TOOLS_DIR / "public_ctl.py"), "start"]
            if cfg.get("mode") == "demo":
                cmd.append("--demo")
            else:
                cmd.append("--allow-disabled")
            rc, out = self._run_ctl_json(cmd, timeout_s=20.0)
            self._log(f"[public start rc={rc}] {out}")
        self._refresh_async()

    def _open_wizard(self) -> None:
        subprocess.Popen([self._py(), "-u", str(TOOLS_DIR / "setup_wizard_gui.py")], cwd=str(ROOT))

    def _show_status_detail(self) -> None:
        messagebox.showinfo("运行状态详情", json.dumps(self._last_status, ensure_ascii=False, indent=2)[:2500], parent=self)

    def _export_sanitized(self) -> None:
        cfg = dcm.load_local_deployment_config(ROOT)
        db_p = Path(cfg.get("db_path") or "data/demo_ecnu_charger.db")
        if not db_p.is_absolute():
            db_p = ROOT / db_p
        fp = filedialog.asksaveasfilename(title="导出脱敏共享快照", initialfile="public_status.json", defaultextension=".json", filetypes=[("JSON", "*.json")], parent=self)
        if not fp:
            return
        try:
            payload = pexp.export_public_snapshot(db_p, Path(fp), ROOT / "data" / "logs" / "r47_collector_status.json")
            self._log(f"[export OK] {fp} (devices={payload['summary']['total_devices']}, freshness={payload['data_freshness']})")
            messagebox.showinfo("导出成功", "已导出严格脱敏数据（零设备码、零隐私）。", parent=self)
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc), parent=self)

    def _backup_db(self) -> None:
        cfg = dcm.load_local_deployment_config(ROOT)
        db_p = Path(cfg.get("db_path") or "data/ecnu_charger.db")
        if not db_p.is_absolute():
            db_p = ROOT / db_p
        try:
            meta = dbb.backup_database_verified(db_p, ROOT / "data" / "backups" / "manual_gui", label="gui")
            self._log(f"[backup OK] {meta['backup_file']} sha={meta['backup_sha256'][:12]}")
            messagebox.showinfo("备份成功", f"WAL-safe 备份及独立恢复校验通过！\n{meta['backup_file']}", parent=self)
        except Exception as exc:
            messagebox.showerror("备份失败", str(exc), parent=self)

    def _run_diag(self) -> None:
        if self._closing.is_set():
            return
        self._log("[diag] 正在执行环境与窗口诊断…")
        def _w():
            if self._closing.is_set():
                return
            rep = senv.run_setup(check_only=True, skip_pip=True, skip_uia=False, save_report=False)
            txt = json.dumps(rep, ensure_ascii=False, indent=2)[:1800]
            self._safe_after(lambda t=txt: self._log(t))
        self._track_thread(_w)

    def _check_updates(self) -> None:
        try:
            with urllib.request.urlopen(REPO_LATEST_RELEASE_API, timeout=5.0) as r:
                doc = json.loads(r.read().decode("utf-8"))
            tag = doc.get("tag_name") or "unknown"
            url = doc.get("html_url") or ""
            messagebox.showinfo("版本检查", f"当前本地版本：v{self.ver}\nGitHub 最新版本：{tag}\n{url}", parent=self)
        except Exception as exc:
            messagebox.showinfo("检查更新", f"当前本地版本：v{self.ver}\n暂无法连接 GitHub（不影响本地运行）：{type(exc).__name__}", parent=self)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check-imports", action="store_true", help="Verify module imports without opening GUI.")
    args = ap.parse_args(argv)
    if args.check_imports:
        print("app_launcher_gui imports OK")
        return 0
    app = ControlPanelApp()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
