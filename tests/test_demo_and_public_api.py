#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Public automated tests: Demo Mode, Schema v5 API, Auth/TLS/CSRF/Lockout, DHCP drift."""
from __future__ import annotations

import http.cookiejar
import json
import os
import shutil
import sqlite3
import ssl
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import auth_tls_setup as ats  # noqa: E402
import init_demo_db as demo  # noqa: E402
import monitor_ctl as mctl  # noqa: E402
import round46_prod_writer as r46w  # noqa: E402
import server as srvmod  # noqa: E402


class TestDemoAndPublicSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ecnu_pub_test_"))
        self.demo_db = self.tmp / "demo_test.db"
        self.orig_ecnu_db = os.environ.get("ECNU_DB")
        self.orig_col_status = os.environ.get("ECNU_COLLECTOR_STATUS_PATH")
        self.orig_auth = (srvmod.AUTH_ENABLED, srvmod.AUTH_CONFIG, srvmod.TLS_ENABLED, set(srvmod.ALLOWED_CLIENT_IPS))

    def tearDown(self) -> None:
        if self.orig_ecnu_db is None:
            os.environ.pop("ECNU_DB", None)
        else:
            os.environ["ECNU_DB"] = self.orig_ecnu_db
        if self.orig_col_status is None:
            os.environ.pop("ECNU_COLLECTOR_STATUS_PATH", None)
        else:
            os.environ["ECNU_COLLECTOR_STATUS_PATH"] = self.orig_col_status
        srvmod.AUTH_ENABLED, srvmod.AUTH_CONFIG, srvmod.TLS_ENABLED, ips = self.orig_auth
        srvmod.ALLOWED_CLIENT_IPS = ips
        srvmod._SESSIONS.clear()
        srvmod._LOGIN_FAILS.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_01_demo_db_refuses_protected_names(self) -> None:
        for bad in ("ecnu_charger.db", "mock_history.db", "custom.db"):
            with self.assertRaises(PermissionError):
                demo.init_demo_db(self.tmp / bad)

    def test_02_public_prod_write_defaults_false(self) -> None:
        self.assertFalse(r46w.PRODUCTION_WRITE_ENABLED)

    def test_03_demo_db_schema_triggers_and_apis(self) -> None:
        info = demo.init_demo_db(self.demo_db)
        self.assertTrue(info["created"])
        self.assertEqual(info["devices"], 13)
        self.assertEqual(info["sockets"], 130)
        self.assertEqual(info["snapshots"], 39)

        conn = sqlite3.connect(str(self.demo_db))
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(len(conn.execute("PRAGMA foreign_key_check").fetchall()), 0)
            # Banned fictional code must trigger ABORT
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO device_identifiers(identifier_id, controller_id, platform, device_code, code_source, created_at) "
                    "VALUES ('bad-1', 'MX-01', 'demo_platform', '999900000000001', 'operator', '2026-12-29T00:00:00Z')"
                )
        finally:
            conn.close()

        os.environ["ECNU_DB"] = str(self.demo_db)
        os.environ["ECNU_COLLECTOR_STATUS_PATH"] = str(self.tmp / "nonexistent_status.json")

        ov = srvmod.api_v5_overview()
        self.assertTrue(ov["is_demo"])
        self.assertEqual(ov["campus"]["total_devices"], 13)
        self.assertEqual(ov["campus"]["total_sockets"], 130)
        self.assertEqual(ov["collector"]["state"], "STOPPED")
        self.assertTrue(ov["zones"]["info_building"]["group"]["devices"][0]["qr_code_masked"].startswith("9999"))

        chg = srvmod.api_v5_changes(limit=20)
        self.assertGreater(chg["total_changes"], 0)

        hist = srvmod.api_v5_history(limit=10)
        self.assertEqual(hist["count"], 10)
        self.assertTrue(all(r["freshness_status"] == "DEMO_SIMULATION" and r["source_type"] == "demo" for r in hist["records"]))

    def test_04_parse_bind_config_fail_closed(self) -> None:
        for bad_host in ("0.0.0.0", "::", "*"):
            with self.assertRaises(ValueError):
                srvmod.parse_bind_config({"ECNU_HOSTS": bad_host})
        with self.assertRaises(ValueError):
            srvmod.parse_bind_config({"ECNU_REMOTE_MODE": "1", "ECNU_HOSTS": "192.0.2.10"})
        with self.assertRaises(ValueError):
            srvmod.parse_bind_config({"ECNU_REMOTE_MODE": "1", "ECNU_HOSTS": "192.0.2.10", "ECNU_AUTH_ENABLED": "1"})
        cfg = srvmod.parse_bind_config({})
        self.assertEqual(cfg["hosts"], ["127.0.0.1"])
        self.assertFalse(cfg["has_lan_bind"])

    def test_05_https_auth_csrf_lockout_and_logout(self) -> None:
        demo.init_demo_db(self.demo_db)
        os.environ["ECNU_DB"] = str(self.demo_db)
        os.environ["ECNU_COLLECTOR_STATUS_PATH"] = str(self.tmp / "none.json")

        auth_p = self.tmp / "auth_config.json"
        ats.write_auth_config("DemoPass!23456", path=auth_p, username="owner")
        tls_dir = self.tmp / "tls"
        tls_info = ats.generate_local_ca_and_leaf(["127.0.0.1"], tls_dir=tls_dir)

        srvmod.AUTH_ENABLED = True
        srvmod.AUTH_CONFIG = srvmod.load_auth_config(str(auth_p))
        srvmod.TLS_ENABLED = True
        srvmod.ALLOWED_CLIENT_IPS = {"127.0.0.1"}

        httpd = srvmod._StrictBindThreadingHTTPServer(("127.0.0.1", 0), srvmod.Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(tls_info["server_cert"], str(tls_dir / "server.key"))
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        cctx = ssl.create_default_context(cafile=tls_info["ca_cert"])
        cj = http.cookiejar.CookieJar()
        class _NoRedir(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None
        op = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=cctx),
            urllib.request.HTTPCookieProcessor(cj),
            _NoRedir(),
        )
        base = f"https://127.0.0.1:{port}"
        try:
            # /api/health open
            with op.open(base + "/api/health", timeout=5) as r:
                self.assertEqual(r.status, 200)
            # URL credentials rejected
            with self.assertRaises(urllib.error.HTTPError) as e:
                op.open(base + "/api/v5/overview?token=abc", timeout=5)
            self.assertEqual(e.exception.code, 400)
            # Unauth API -> 401; HTML -> 302 /login
            with self.assertRaises(urllib.error.HTTPError) as e:
                op.open(base + "/api/v5/overview", timeout=5)
            self.assertEqual(e.exception.code, 401)
            with self.assertRaises(urllib.error.HTTPError) as e:
                op.open(base + "/dashboard", timeout=5)
            self.assertEqual(e.exception.code, 302)
            self.assertEqual(e.exception.headers.get("Location"), "/login")
            # CSRF origin mismatch -> 403
            req_csrf = urllib.request.Request(
                base + "/auth/login",
                data=json.dumps({"username": "owner", "passcode": "wrong"}).encode(),
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as e:
                op.open(req_csrf, timeout=5)
            self.assertEqual(e.exception.code, 403)
            # 5 bad logins -> 429 lockout
            for i in range(6):
                req_bad = urllib.request.Request(
                    base + "/auth/login",
                    data=json.dumps({"username": "owner", "passcode": "wrongpass999"}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as e:
                    op.open(req_bad, timeout=5)
                self.assertEqual(e.exception.code, 401 if i < 5 else 429)
            # Reset lockout and login successfully
            srvmod._LOGIN_FAILS.clear()
            req_ok = urllib.request.Request(
                base + "/auth/login",
                data=json.dumps({"username": "owner", "passcode": "DemoPass!23456"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with op.open(req_ok, timeout=5) as r:
                self.assertEqual(r.status, 200)
                set_c = r.headers.get("Set-Cookie", "")
                self.assertIn("HttpOnly", set_c)
                self.assertIn("SameSite=Strict", set_c)
                self.assertIn("Secure", set_c)
            # Authenticated dashboard & API
            with op.open(base + "/dashboard", timeout=5) as r:
                html = r.read().decode("utf-8")
                self.assertIn("DEMO_SIMULATION", html)
                self.assertIn("demoBanner", html)
                self.assertIn("mobile-table", html)
            # Logout clears session
            req_lo = urllib.request.Request(base + "/auth/logout", data=b"", method="POST")
            with op.open(req_lo, timeout=5) as r:
                self.assertEqual(r.status, 200)
            with self.assertRaises(urllib.error.HTTPError) as e:
                op.open(base + "/api/v5/overview", timeout=5)
            self.assertEqual(e.exception.code, 401)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_06_dhcp_drift_detection(self) -> None:
        d = mctl.check_dhcp_drift(
            {"expected_ssid": "TEST-NET", "last_bound_ipv4": "192.0.2.10"},
            {"ssid": "TEST-NET", "wlan_ipv4": "192.0.2.25"},
        )
        self.assertTrue(d["drifted"])
        self.assertIsNotNone(d["action_required"])


if __name__ == "__main__":
    unittest.main()
