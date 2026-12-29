#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Round 4.9A regression tests: startup preflight guards, foreign-root isolation, env short-circuit."""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import init_demo_db as demo  # noqa: E402
import monitor_ctl as mctl  # noqa: E402
import round46_scheduler as sched  # noqa: E402


class TestStartupGuardsAndIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ecnu_r49a_"))
        self.orig_env_db = os.environ.get("ECNU_DB")

    def tearDown(self) -> None:
        if self.orig_env_db is None:
            os.environ.pop("ECNU_DB", None)
        else:
            os.environ["ECNU_DB"] = self.orig_env_db
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _start_args(self, **kw) -> argparse.Namespace:
        defaults = dict(
            config=str(self.tmp / "missing_monitor_config.json"),
            component="all",
            mode="local_only",
            cycles=0,
            dry_run=False,
            skip_window_check=False,
        )
        defaults.update(kw)
        return argparse.Namespace(**defaults)

    def test_01_server_refuses_missing_db_without_binding(self) -> None:
        env = os.environ.copy()
        env["ECNU_DB"] = str(self.tmp / "does_not_exist.db")
        env["ECNU_PORT"] = "18769"
        env["ECNU_HOST"] = "127.0.0.1"
        cp = subprocess.run(
            [sys.executable, "-u", str(TOOLS / "server.py")],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        self.assertEqual(cp.returncode, 2)
        self.assertIn("Database not found", cp.stdout + cp.stderr)

    def test_02_partition_processes_detects_foreign_root(self) -> None:
        my_root = Path(r"C:\proj\prod_dir")
        procs = [
            {"ProcessId": 101, "CommandLine": r'python.exe -u "C:\proj\prod_dir\tools\server.py"'},
            {"ProcessId": 202, "CommandLine": r'python.exe -u "C:\proj\prod_dir\release_candidate\pkg\tools\server.py"'},
            {"ProcessId": 303, "CommandLine": r'python.exe -u "C:/proj/prod_dir/tools/server.py"'},
        ]
        same, foreign = mctl.partition_processes_by_root(procs, root=my_root)
        self.assertEqual([p["ProcessId"] for p in same], [101, 303])
        self.assertEqual([p["ProcessId"] for p in foreign], [202])
        other_root = Path(r"C:\other_app")
        s2, f2 = mctl.partition_processes_by_root(procs, root=other_root)
        self.assertEqual(s2, [])
        self.assertEqual(len(f2), 3)

    def test_03_cmd_start_refuses_when_prod_write_disabled(self) -> None:
        with mock.patch.object(mctl, "_is_prod_write_enabled", return_value=False):
            rc = mctl.cmd_start(self._start_args(component="all"))
        self.assertEqual(rc, 11)

    def test_04_cmd_start_refuses_demo_db_for_collector(self) -> None:
        os.environ["ECNU_DB"] = str(self.tmp / "demo_ecnu_charger.db")
        rc = mctl.cmd_start(self._start_args(component="all"))
        self.assertEqual(rc, 15)

    def test_05_cmd_start_refuses_missing_db_and_foreign_server(self) -> None:
        os.environ["ECNU_DB"] = str(self.tmp / "missing.db")
        with mock.patch.object(mctl, "_is_prod_write_enabled", return_value=True):
            self.assertEqual(mctl.cmd_start(self._start_args(component="all")), 10)

        valid_db = self.tmp / "demo_ok.db"
        demo.init_demo_db(valid_db)
        os.environ["ECNU_DB"] = str(valid_db)
        foreign_proc = [{"ProcessId": 9999, "CommandLine": r'python.exe -u "C:\elsewhere\tools\server.py"'}]
        with (
            mock.patch.object(mctl, "_is_prod_write_enabled", return_value=True),
            mock.patch.object(mctl, "find_running_processes", side_effect=[foreign_proc, []]),
        ):
            self.assertEqual(mctl.cmd_start(self._start_args(component="server")), 12)

    def test_06_cmd_start_refuses_minimized_window_before_spawning(self) -> None:
        valid_db = self.tmp / "demo_ok2.db"
        demo.init_demo_db(valid_db)
        os.environ["ECNU_DB"] = str(valid_db)
        with (
            mock.patch.object(mctl, "_is_prod_write_enabled", return_value=True),
            mock.patch.object(mctl, "find_running_processes", return_value=[]),
            mock.patch.object(mctl, "_is_port_listening", return_value=False),
            mock.patch.object(mctl, "_check_power_and_window", return_value={"maxichong_window": {"found": True, "is_minimized": True, "is_visible": True, "login_expired": False}}),
            mock.patch.object(mctl, "_spawn_detached") as m_spawn,
        ):
            # Test component='collector' bypassing demo-db check by setting ECNU_DB unset & mocking _db_health
            os.environ.pop("ECNU_DB", None)
            with mock.patch.object(mctl, "_db_health", return_value={"ok": True, "schema_version": 5}):
                rc = mctl.cmd_start(self._start_args(component="collector"))
        self.assertEqual(rc, 14)
        m_spawn.assert_not_called()

    def test_07_scheduler_short_circuits_on_window_minimized(self) -> None:
        demo_db = self.tmp / "demo_sched.db"
        demo.init_demo_db(demo_db)
        conn = sqlite3.connect(str(demo_db))
        conn.row_factory = sqlite3.Row
        try:
            tasks = [
                {"device_id": f"DEMO-A-{i}", "device_name": f"示例{i}", "brand": "BrandM", "qr_code_masked": f"9999******000{i}"}
                for i in range(1, 14)
            ]
            calls = []

            def _fake_collect(t):
                calls.append(t["device_id"])
                return {"status": "ERROR", "error": "click_failed(open_code_entry):window_minimized", "ports": {}}

            out = sched.run_one_cycle(
                conn, tasks, _fake_collect,
                db_path=demo_db, run_id="r49a-short-circuit",
                allow_prod=False, strict_stop_device_on_anomaly=True,
                checkpoint_path=self.tmp / "cp.json",
                alert_log=self.tmp / "alerts.jsonl",
            )
            self.assertEqual(len(calls), 1, "Must short-circuit immediately on device 1 instead of failing all 13!")
            self.assertEqual(out["halted_reason"], "ENV_PRECONDITION_FAILED:window_minimized")
            self.assertEqual(out["counts"]["failed"], 1)
        finally:
            conn.close()

    def test_08_bat_clears_stray_ecnu_db(self) -> None:
        bat_txt = (ROOT / "START_LOCAL_MONITOR.bat").read_text(encoding="utf-8")
        self.assertIn('set "ECNU_DB="', bat_txt)
        self.assertIn('set "ECNU_REMOTE_MODE="', bat_txt)
        self.assertIn("Project Root:", bat_txt)


if __name__ == "__main__":
    unittest.main()
