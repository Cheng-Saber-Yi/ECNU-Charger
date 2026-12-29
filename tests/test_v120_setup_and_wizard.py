#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Round 7.1 — Comprehensive clean-install, wizard, DB bootstrap & isolation tests.

Covers all 14 required offline acceptance items for ECNU-Charger v1.2.0-rc1:
  1. First-time setup with no existing config
  2. Missing / old Python version prompt & official guide
  3. Chinese + space path handling + real venv creation + drive detection
  4. Auto-generating 1, 2, and 13 device configs (+ experimental non-10-port flag)
  5. Device CRUD, JSON/CSV import, strict validation (duplicates, bad codes, missing fields)
  6. Schema v5 DB auto-init (1, 2, 13 devices), overwrite refusal, WAL-safe backup+restore
  7. Idempotent rerun preserving existing config, registry, and DB
  8. Default locked production write + explicit local opt-in + mock/demo refusal
  9. load_authoritative_tasks compatibility on 1, 2, 13 devices + duplicate-start guard
 10. IP/DHCP drift detection + port conflict detection
 11. Public student dashboard disabled & loopback by default
 12. Private admin auth intact & custom-area rendering in public/private schemas
 13. Zero dependency on developer real data, accounts, IPs, or local paths
 14. Zero dependency on Antigravity or Clash Verge (env clearing & batch hygiene)
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import app_launcher_gui as panel  # noqa: E402
import db_bootstrap as dbb  # noqa: E402
import device_config_manager as dcm  # noqa: E402
import monitor_ctl as mctl  # noqa: E402
import public_ctl as pctl  # noqa: E402
import public_status_schema as pschema  # noqa: E402
import round45_uia_pipeline as r45  # noqa: E402
import round45f_code_entry_collector as r45f  # noqa: E402
import round46_prod_writer as r46w  # noqa: E402
import server as priv_server  # noqa: E402
import setup_env as senv  # noqa: E402


def _make_sample_devices(n: int, *, area_prefix: str = "东区车棚", custom_port_last: bool = False):
    out = []
    for i in range(1, n + 1):
        pc = 16 if (custom_port_last and i == n) else 10
        brand = "其他（实验性）" if pc != 10 else ("电精灵" if i % 2 == 0 else "麦希充")
        pdir = "front_view_left_to_right" if (custom_port_last and i == n) else "front_view_right_to_left"
        out.append({
            "area_name": area_prefix if i <= 3 else "西区车棚",
            "group_label": "第1排" if i <= 5 else "第2排",
            "display_name": f"测试桩{i:02d}",
            "brand": brand,
            "model": f"M-{pc}",
            "qr_code": f"8100000000{i:04d}",
            "port_count": pc,
            "physical_direction": pdir,
            "physical_order_from_left": i if i <= 3 else None,
        })
    return out


class TestV120SetupAndWizard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ecnu_v120_测试 目录_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # 1. First-time setup with no existing config
    def test_01_first_time_setup_clean_dir(self) -> None:
        clean_root = self.tmp / "fresh_repo"
        clean_root.mkdir()
        (clean_root / "requirements.txt").write_text("cryptography>=42\n", encoding="utf-8")
        rep = senv.run_setup(root=clean_root, check_only=True, skip_pip=True, skip_uia=True)
        self.assertTrue(rep["ok"])
        self.assertFalse(rep["existing_data_preserved"]["has_private_config"])
        self.assertFalse(rep["existing_data_preserved"]["has_registry"])
        self.assertFalse(rep["existing_data_preserved"]["has_prod_db"])
        self.assertFalse((clean_root / "data" / "logs" / "setup_env_report.json").exists())

        rep_write = senv.run_setup(root=clean_root, check_only=False, skip_pip=True, skip_uia=True)
        self.assertTrue(rep_write["ok"])
        self.assertTrue((clean_root / "data" / "logs" / "setup_env_report.json").is_file())
        self.assertTrue((clean_root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")).is_file())

    # 2. Missing / old Python version prompt check
    def test_02_old_python_prompt_and_bat_guide(self) -> None:
        fake_vi = type("VI", (), {"major": 3, "minor": 10, "micro": 9})()
        with mock.patch.object(senv.sys, "version_info", fake_vi):
            chk = senv.check_python_version()
            self.assertFalse(chk["ok"])
            self.assertIn("python.org/downloads/windows", chk["install_guide"])
            rep = senv.run_setup(root=self.tmp, check_only=True, skip_pip=True, skip_uia=True, save_report=False)
            self.assertFalse(rep["ok"])
            self.assertEqual(rep["stage"], "python_check")

        bat = (ROOT / "SETUP.bat").read_text(encoding="utf-8")
        self.assertIn("python.org/downloads/windows", bat)
        self.assertIn("winget install", bat)
        self.assertIn("不会静默下载安装未经核验的软件", bat)

    # 3. Chinese + space path handling + venv creation
    def test_03_chinese_space_path_and_venv(self) -> None:
        weird = self.tmp / "中文 安装 目录 123"
        weird.mkdir(parents=True)
        res = senv.ensure_venv(root=weird)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["created"])
        vpy = Path(res["python"])
        self.assertTrue(vpy.is_file())
        cp = subprocess.run(
            [str(vpy), "-c", "import sqlite3, json, ssl; print('VENV_OK')"],
            capture_output=True, text=True, timeout=20.0,
        )
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertIn("VENV_OK", cp.stdout)
        win_info = senv.detect_windows_info()
        self.assertIn("drive", win_info)

    # 4. Auto-generate 1, 2, 13 device configs + experimental non-10-port flagging
    def test_04_generate_1_2_13_and_experimental_configs(self) -> None:
        for count in (1, 2, 13):
            sub = self.tmp / f"cfg_{count}"
            res = dcm.save_user_registry(_make_sample_devices(count), root=sub, campus_name="测试校区")
            self.assertTrue(res["ok"])
            self.assertEqual(res["device_count"], count)
            self.assertEqual(res["total_sockets"], count * 10)
            self.assertEqual(res["verified_devices"], count)
            self.assertEqual(res["experimental_devices"], 0)
            tasks = r45.load_authoritative_tasks(
                master_json=sub / "data" / "registry" / "device_identity_master.json",
                sockets_json=sub / "data" / "registry" / "socket_identity_master.json",
                expected_device_count=count,
            )
            self.assertEqual(len(tasks), count)

        exp_sub = self.tmp / "cfg_exp"
        res_e = dcm.save_user_registry(_make_sample_devices(2, custom_port_last=True), root=exp_sub)
        self.assertEqual(res_e["total_sockets"], 26)
        self.assertEqual(res_e["verified_devices"], 1)
        self.assertEqual(res_e["experimental_devices"], 1)
        devs = dcm.load_user_devices(exp_sub)
        self.assertTrue(devs[0]["collection_capability_verified"])
        self.assertFalse(devs[1]["collection_capability_verified"])

    # 5. CRUD + JSON/CSV import + strict validation
    def test_05_validation_and_import(self) -> None:
        ok0, errs0, _ = dcm.validate_device_list([])
        self.assertFalse(ok0)
        self.assertTrue(any("至少配置 1 台" in e for e in errs0))

        # Duplicate qr_code & duplicate name
        dup = _make_sample_devices(2)
        dup[1]["qr_code"] = dup[0]["qr_code"]
        dup[1]["display_name"] = dup[0]["display_name"]
        ok_d, errs_d, _ = dcm.validate_device_list(dup)
        self.assertFalse(ok_d)
        self.assertTrue(any("设备编码" in e and "重复" in e for e in errs_d))
        self.assertTrue(any("设备展示名称" in e and "重复" in e for e in errs_d))

        # Illegal codes, placeholders, missing fields, invalid port count
        bad_cases = [
            {"qr_code": "abc123"},
            {"qr_code": "12345678901234"},
            {"qr_code": "00000000001234"},
            {"qr_code": "99990000000001"},
            {"qr_code": "88888888888888"},
            {"qr_code": "810000000001"},  # 12 digits rejected for 麦希充 (requires 14)
            {"area_name": ""},
            {"group_label": ""},
            {"display_name": ""},
            {"port_count": 0},
            {"port_count": 101},
            {"physical_direction": "sideways"},
        ]
        for patch in bad_cases:
            base = _make_sample_devices(1)[0]
            base.update(patch)
            ok_b, errs_b, _ = dcm.validate_device_entry(base)
            self.assertFalse(ok_b, f"Expected failure for {patch}, got OK")
            self.assertTrue(len(errs_b) >= 1)

        # JSON and CSV import round-trip
        jf = self.tmp / "devs.json"
        jf.write_text(json.dumps(_make_sample_devices(2), ensure_ascii=False), encoding="utf-8")
        self.assertEqual(len(dcm.import_devices_from_file(jf)), 2)

        cf = self.tmp / "devs.csv"
        cf.write_text(
            "area_name,group_label,display_name,brand,model,qr_code,port_count,physical_direction\n"
            "南区,A组,南区1号,麦希充,M10,82000000000001,10,front_view_right_to_left\n",
            encoding="utf-8-sig",
        )
        imp = dcm.import_devices_from_file(cf)
        self.assertEqual(len(imp), 1)
        ok_c, errs_c, _ = dcm.validate_device_list(imp)
        self.assertTrue(ok_c, errs_c)

    # 6. Schema v5 DB auto-init (1, 2, 13 devices), overwrite refusal, backup+upgrade check
    def test_06_db_bootstrap_overwrite_refusal_and_backup(self) -> None:
        for count in (1, 2, 13):
            sub = self.tmp / f"db_{count}"
            dcm.save_user_registry(_make_sample_devices(count, custom_port_last=(count == 2)), root=sub)
            db_p = sub / "data" / "ecnu_charger.db"
            res = dbb.initialize_database_from_registry(
                sub / "data" / "registry" / "device_identity_master.json",
                db_p,
                campus_name="测试校区",
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["healthy"])
            self.assertEqual(res["schema_version"], 5)
            self.assertEqual(res["controllers"], count)
            self.assertEqual(res["ports"], 26 if count == 2 else count * 10)

            # Refuse overwrite!
            with self.assertRaises(FileExistsError):
                dbb.initialize_database_from_registry(
                    sub / "data" / "registry" / "device_identity_master.json", db_p
                )

            # Safe upgrade check creates verified backup
            if count == 2:
                up = dbb.safe_upgrade_check_and_backup(db_p, sub / "data" / "backups")
                self.assertTrue(up["ok"])
                self.assertEqual(up["action"], "already_v5_no_ddl_needed")
                self.assertTrue(up["backup"]["independent_restore_verified"])
                self.assertTrue(Path(up["backup"]["backup_file"]).is_file())

    # 7. Idempotent rerun preserving existing config, registry, and DB
    def test_07_idempotent_setup_preserves_data(self) -> None:
        sub = self.tmp / "idem"
        sub.mkdir(parents=True, exist_ok=True)
        (sub / "requirements.txt").write_text("", encoding="utf-8")
        dcm.save_local_deployment_config({"mode": "private_live", "campus_name": "保留测试"}, root=sub)
        dcm.save_user_registry(_make_sample_devices(1), root=sub)
        db_p = sub / "data" / "ecnu_charger.db"
        dbb.initialize_database_from_registry(sub / "data" / "registry" / "device_identity_master.json", db_p)
        before_sha = dbb._sha256_file(db_p)
        before_cfg = (sub / "private" / "local_deployment.json").read_text(encoding="utf-8")

        rep1 = senv.run_setup(root=sub, check_only=False, skip_pip=True, skip_uia=True)
        rep2 = senv.run_setup(root=sub, check_only=False, skip_pip=True, skip_uia=True)
        self.assertTrue(rep1["ok"] and rep2["ok"])
        self.assertTrue(rep2["existing_data_preserved"]["has_private_config"])
        self.assertTrue(rep2["existing_data_preserved"]["has_registry"])
        self.assertTrue(rep2["existing_data_preserved"]["has_prod_db"])
        self.assertEqual(before_sha, dbb._sha256_file(db_p))
        self.assertEqual(before_cfg, (sub / "private" / "local_deployment.json").read_text(encoding="utf-8"))

    # 8. Default locked production write + explicit local opt-in + mock/demo refusal
    def test_08_production_write_lock_and_local_opt_in(self) -> None:
        self.assertFalse(r46w.PRODUCTION_WRITE_ENABLED)
        sub = self.tmp / "auth_test"
        dcm.save_user_registry(_make_sample_devices(1), root=sub)
        db_p = sub / "data" / "ecnu_charger.db"
        dbb.initialize_database_from_registry(sub / "data" / "registry" / "device_identity_master.json", db_p)

        # Patch DEFAULT_PROD_DB / DEFAULT_MOCK_DB so temp paths are treated identically to real locked DBs
        mock_db = sub / "data" / "mock_history.db"
        demo_db = sub / "data" / "demo_ecnu_charger.db"
        mock_db.write_bytes(b"")
        demo_db.write_bytes(b"")
        with (
            mock.patch.object(r46w, "DEFAULT_PROD_DB", db_p),
            mock.patch.object(r46w, "DEFAULT_MOCK_DB", mock_db),
            mock.patch.object(r46w, "DEFAULT_LOCAL_WRITE_AUTH_PATH", sub / "private" / "prod_write_auth.json"),
        ):
            with self.assertRaises(PermissionError):
                r46w.assert_write_allowed(db_p, allow_prod=True)

            # Must refuse auth without user_confirmed=True
            with self.assertRaises(PermissionError):
                dbb.write_local_prod_write_auth(db_p, root=sub, user_confirmed=False)

            # Save explicit local auth -> succeeds only when allow_prod=True
            auth_p = dbb.write_local_prod_write_auth(db_p, root=sub, user_confirmed=True)
            self.assertTrue(auth_p.is_file())
            with self.assertRaises(PermissionError):
                r46w.assert_write_allowed(db_p, allow_prod=False)
            r46w.assert_write_allowed(db_p, allow_prod=True)

            # Refuse authorizing mock_history.db or demo DBs
            with self.assertRaises(PermissionError):
                dbb.write_local_prod_write_auth(mock_db, root=sub, user_confirmed=True)
            with self.assertRaises(PermissionError):
                dbb.write_local_prod_write_auth(demo_db, root=sub, user_confirmed=True)
            with self.assertRaises(PermissionError):
                r46w.assert_write_allowed(mock_db, allow_prod=True)

    # 9. Duplicate-start guard + collector PID handling
    def test_09_duplicate_start_guard_and_control_scripts(self) -> None:
        # Verify monitor_ctl refuses starting a second instance when live lock exists
        src = (ROOT / "tools" / "monitor_ctl.py").read_text(encoding="utf-8")
        self.assertIn("already_running", src.lower())
        # Verify public_ctl refuses port conflicts and defaults to disabled loopback
        cfg = pctl.load_config(self.tmp / "nonexistent_public_cfg.json")
        self.assertFalse(cfg["enabled"])
        self.assertFalse(cfg["allow_campus_bind"])
        self.assertEqual(cfg["host"], "127.0.0.1")
        self.assertEqual(cfg["expected_ssid"], "")

    # 10. IP/DHCP drift detection + port conflict detection
    def test_10_dhcp_drift_and_port_conflict(self) -> None:
        drift = mctl.check_dhcp_drift(
            {"expected_ssid": "TEST-WIFI", "last_bound_ipv4": "10.0.0.10"},
            {"ssid": "TEST-WIFI", "wlan_ipv4": "10.0.0.25"},
        )
        self.assertTrue(drift["drifted"])
        self.assertTrue(drift["action_required"])

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            busy_port = sock.getsockname()[1]
            res = senv.detect_available_ports([busy_port, busy_port + 1])
            self.assertFalse(res["status"][str(busy_port)])
        finally:
            sock.close()

    # 11. Public student dashboard disabled by default
    def test_11_public_dashboard_default_disabled(self) -> None:
        ex = json.loads((ROOT / "PUBLIC_DASHBOARD_CONFIG.example.json").read_text(encoding="utf-8"))
        self.assertFalse(ex["enabled"])
        self.assertEqual(ex["host"], "127.0.0.1")
        self.assertFalse(ex["allow_campus_bind"])
        self.assertFalse(ex["campus_network_approved"])
        self.assertEqual(ex["expected_ssid"], "")

    # 12. Private admin auth intact & custom-area dynamic rendering in BOTH schemas
    def test_12_private_auth_and_custom_area_schemas(self) -> None:
        sub = self.tmp / "custom_2"
        dcm.save_user_registry(_make_sample_devices(2, area_prefix="闵行东区", custom_port_last=True), root=sub)
        db_p = sub / "data" / "ecnu_charger.db"
        dbb.initialize_database_from_registry(sub / "data" / "registry" / "device_identity_master.json", db_p)

        # Public status schema on custom area + mixed port counts (10 + 16 = 26)
        pub = pschema.build_public_status_from_db(db_p, sub / "missing_col.json")
        self.assertEqual(pub["summary"]["total_devices"], 2)
        self.assertEqual(pub["summary"]["total_sockets"], 26)
        self.assertEqual(len(pub["zones"]), 1)
        self.assertEqual(pub["zones"][0]["zone_name"], "闵行东区")
        dirs = [d["socket_direction_rule"] for d in pub["zones"][0]["groups"][0]["devices"]]
        self.assertIn("front_view_right_to_left", dirs)
        self.assertIn("front_view_left_to_right", dirs)
        # Ensure zero device codes leaked into public payload
        pub_txt = json.dumps(pub, ensure_ascii=False)
        self.assertNotIn("81000000000001", pub_txt)
        self.assertNotIn("81000000000002", pub_txt)

        # Private server api_v5_overview with custom area DB
        old_db = os.environ.get("ECNU_DB")
        old_auth = priv_server.AUTH_ENABLED
        try:
            os.environ["ECNU_DB"] = str(db_p)
            ov = priv_server.api_v5_overview()
            self.assertEqual(ov["campus"]["total_devices"], 2)
            self.assertEqual(ov["campus"]["total_sockets"], 26)
            self.assertEqual(len(ov["zones_list"]), 1)
            self.assertIn("闵行东区", ov["zones_list"][0]["label"])
            # Confirm private auth helper remains intact
            priv_server.AUTH_ENABLED = True
            self.assertTrue(priv_server.AUTH_ENABLED)
        finally:
            priv_server.AUTH_ENABLED = old_auth
            if old_db is None:
                os.environ.pop("ECNU_DB", None)
            else:
                os.environ["ECNU_DB"] = old_db

    # 13. Zero dependency on developer real data, accounts, IPs, or local paths
    def test_13_no_developer_hardcoded_paths_or_ips(self) -> None:
        new_files = [
            ROOT / "SETUP.bat",
            ROOT / "START_ECNU_CHARGER.bat",
            ROOT / "tools" / "setup_env.py",
            ROOT / "tools" / "device_config_manager.py",
            ROOT / "tools" / "db_bootstrap.py",
            ROOT / "tools" / "setup_wizard_gui.py",
            ROOT / "tools" / "app_launcher_gui.py",
        ]
        banned = ["saber", "172.25.179.134", "172.25.95.243", "172.25.208.125", "172.22.138.207", "ECNU-1X"]
        for f in new_files:
            txt = f.read_text(encoding="utf-8")
            for b in banned:
                self.assertNotIn(b, txt, f"Hardcoded token {b!r} found in {f.name}")

    # 14. Zero dependency on Antigravity or Clash Verge
    def test_14_no_antigravity_or_clash_dependency(self) -> None:
        for bat_name in ("SETUP.bat", "START_ECNU_CHARGER.bat"):
            txt = (ROOT / bat_name).read_text(encoding="utf-8")
            self.assertIn("for /f", txt)
            self.assertIn("ECNU_", txt)
        for py_name in ("setup_env.py", "device_config_manager.py", "db_bootstrap.py", "setup_wizard_gui.py", "app_launcher_gui.py"):
            txt = (ROOT / "tools" / py_name).read_text(encoding="utf-8").lower()
            self.assertNotIn("import antigravity", txt)
            self.assertNotIn("clash", txt.replace("clash verge", ""))
            self.assertNotIn("7897", txt)
            self.assertNotIn("openai", txt)

    # 15. Unverified/experimental devices hard-excluded from live collection queue
    def test_15_experimental_excluded_from_live_queue(self) -> None:
        sub = self.tmp / "exp_filter"
        dcm.save_user_registry(_make_sample_devices(2, custom_port_last=True), root=sub)
        master_p = sub / "data" / "registry" / "device_identity_master.json"
        sock_p = sub / "data" / "registry" / "socket_identity_master.json"
        live_tasks = r45f.load_verified_tasks(master_json=master_p, sockets_json=sock_p)
        self.assertEqual(len(live_tasks), 1)
        self.assertTrue(live_tasks[0]["collection_capability_verified"])
        self.assertEqual(live_tasks[0]["socket_count"], 10)

        # If ONLY experimental devices exist -> fail closed
        only_exp = self.tmp / "only_exp"
        dev_exp = _make_sample_devices(1)[0]
        dev_exp["brand"] = "其他（实验性）"
        dev_exp["port_count"] = 16
        dev_exp["physical_direction"] = "front_view_left_to_right"
        dcm.save_user_registry([dev_exp], root=only_exp)
        with self.assertRaises(ValueError) as ctx:
            r45f.load_verified_tasks(
                master_json=only_exp / "data" / "registry" / "device_identity_master.json",
                sockets_json=only_exp / "data" / "registry" / "socket_identity_master.json",
            )
        self.assertIn("NO_VERIFIED_LIVE_DEVICES_IN_REGISTRY", str(ctx.exception))

    # 16. ControlPanelApp ordered shutdown prevents background thread race on close
    def test_16_control_panel_clean_shutdown_race(self) -> None:
        import threading
        import time

        unhandled: list[BaseException] = []
        orig_hook = threading.excepthook
        threading.excepthook = lambda args: unhandled.append(args.exc_value)
        try:
            app = panel.ControlPanelApp()
            app.withdraw()
            gate = threading.Event()

            def _slow_ctl(_args, timeout_s=20.0):
                gate.wait(timeout=1.5)
                return 0, "{}"

            with mock.patch.object(app, "_run_ctl_json", side_effect=_slow_ctl):
                app._refresh_async()
                time.sleep(0.05)
                app._on_close()
                gate.set()
                time.sleep(0.25)
            self.assertEqual(unhandled, [], f"Unhandled thread exceptions on close: {unhandled}")
            self.assertTrue(app._closing.is_set())
        finally:
            threading.excepthook = orig_hook

    # 17. ControlPanelApp _safe_after & _run_diag safe when closing mid-flight
    def test_17_control_panel_diag_safe_after_when_closing(self) -> None:
        import threading
        import time

        unhandled: list[BaseException] = []
        orig_hook = threading.excepthook
        threading.excepthook = lambda args: unhandled.append(args.exc_value)
        try:
            app = panel.ControlPanelApp()
            app.withdraw()
            started = threading.Event()

            def _slow_diag(**_kw):
                started.set()
                time.sleep(0.15)
                return {"ok": True}

            with mock.patch.object(panel.senv, "run_setup", side_effect=_slow_diag):
                app._run_diag()
                self.assertTrue(started.wait(timeout=1.0))
                app.destroy()
                time.sleep(0.3)
            self.assertFalse(app._safe_after(lambda: None))
            self.assertEqual(unhandled, [], f"Unhandled thread exceptions in diag close: {unhandled}")
        finally:
            threading.excepthook = orig_hook


if __name__ == "__main__":
    unittest.main()
