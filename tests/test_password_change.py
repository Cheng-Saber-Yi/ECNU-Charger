#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for safe passcode rotation & immediate session invalidation."""
from __future__ import annotations

import hashlib
import http.cookiejar
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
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
import server as srvmod  # noqa: E402


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


class TestPasswordChangeAndInvalidation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ecnu_pwchg_"))
        self.auth_p = self.tmp / "auth_config.json"
        self.tls_dir = self.tmp / "tls"
        self.demo_db = self.tmp / "demo_pw.db"
        self.orig_env_db = os.environ.get("ECNU_DB")
        self.orig_state = (
            srvmod.AUTH_ENABLED,
            srvmod.AUTH_CONFIG,
            srvmod.AUTH_CONFIG_PATH,
            srvmod._AUTH_FILE_SIG,
            srvmod._AUTH_CRED_SIG,
            srvmod.TLS_ENABLED,
            set(srvmod.ALLOWED_CLIENT_IPS),
        )

    def tearDown(self) -> None:
        if self.orig_env_db is None:
            os.environ.pop("ECNU_DB", None)
        else:
            os.environ["ECNU_DB"] = self.orig_env_db
        (
            srvmod.AUTH_ENABLED,
            srvmod.AUTH_CONFIG,
            srvmod.AUTH_CONFIG_PATH,
            srvmod._AUTH_FILE_SIG,
            srvmod._AUTH_CRED_SIG,
            srvmod.TLS_ENABLED,
            ips,
        ) = self.orig_state
        srvmod.ALLOWED_CLIENT_IPS = ips
        srvmod._SESSIONS.clear()
        srvmod._LOGIN_FAILS.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_01_change_passcode_preserves_config_on_error_and_leaves_tls_db_untouched(self) -> None:
        demo.init_demo_db(self.demo_db)
        tls_info = ats.generate_local_ca_and_leaf(["127.0.0.1"], tls_dir=self.tls_dir)
        ats.write_auth_config("OldPass!12345", path=self.auth_p, username="owner")

        orig_auth_bytes = self.auth_p.read_bytes()
        orig_cert_sha = _sha(Path(tls_info["server_cert"]))
        orig_key_sha = _sha(self.tls_dir / "server.key")
        orig_db_sha = _sha(self.demo_db)

        # Wrong current password -> PermissionError, file unchanged
        with self.assertRaises(PermissionError):
            ats.change_passcode("WrongPass!999", "NewPass!67890", path=self.auth_p)
        self.assertEqual(self.auth_p.read_bytes(), orig_auth_bytes)

        # Too short new password -> ValueError, file unchanged
        with self.assertRaises(ValueError):
            ats.change_passcode("OldPass!12345", "short", path=self.auth_p)
        self.assertEqual(self.auth_p.read_bytes(), orig_auth_bytes)

        # Same as current -> ValueError, file unchanged
        with self.assertRaises(ValueError):
            ats.change_passcode("OldPass!12345", "OldPass!12345", path=self.auth_p)
        self.assertEqual(self.auth_p.read_bytes(), orig_auth_bytes)

        # Valid change -> fresh hash + bumped version + no plaintext + TLS/DB untouched
        res = ats.change_passcode("OldPass!12345", "NewPass!67890", path=self.auth_p)
        self.assertTrue(res["updated"])
        self.assertEqual(res["credential_version"], 2)
        raw_txt = self.auth_p.read_text(encoding="utf-8")
        self.assertNotIn("OldPass!12345", raw_txt)
        self.assertNotIn("NewPass!67890", raw_txt)
        self.assertEqual(_sha(Path(tls_info["server_cert"])), orig_cert_sha)
        self.assertEqual(_sha(self.tls_dir / "server.key"), orig_key_sha)
        self.assertEqual(_sha(self.demo_db), orig_db_sha)

    def test_02_cli_change_password_no_leak_and_error_exit(self) -> None:
        ats.write_auth_config("InitPass!1234", path=self.auth_p, username="owner")
        env = os.environ.copy()
        env["TEST_CUR"] = "WrongCur!0000"
        env["TEST_NEW"] = "BrandNew!5678"
        bad = subprocess.run(
            [sys.executable, str(TOOLS / "auth_tls_setup.py"), "change-password", "--config", str(self.auth_p), "--current-env", "TEST_CUR", "--new-env", "TEST_NEW"],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        self.assertEqual(bad.returncode, 4)
        self.assertNotIn("BrandNew!5678", bad.stdout + bad.stderr)

        env["TEST_CUR"] = "InitPass!1234"
        ok = subprocess.run(
            [sys.executable, str(TOOLS / "auth_tls_setup.py"), "change-password", "--config", str(self.auth_p), "--current-env", "TEST_CUR", "--new-env", "TEST_NEW"],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        self.assertEqual(ok.returncode, 0, msg=ok.stderr)
        self.assertNotIn("InitPass!1234", ok.stdout + ok.stderr)
        self.assertNotIn("BrandNew!5678", ok.stdout + ok.stderr)

    def test_03_live_server_invalidates_old_session_immediately(self) -> None:
        demo.init_demo_db(self.demo_db)
        os.environ["ECNU_DB"] = str(self.demo_db)
        tls_info = ats.generate_local_ca_and_leaf(["127.0.0.1"], tls_dir=self.tls_dir)
        ats.write_auth_config("FirstPass!111", path=self.auth_p, username="owner")

        srvmod.AUTH_ENABLED = True
        srvmod.AUTH_CONFIG_PATH = str(self.auth_p)
        srvmod.AUTH_CONFIG = srvmod.load_auth_config(str(self.auth_p))
        srvmod._AUTH_FILE_SIG = srvmod._auth_file_sig(str(self.auth_p))
        srvmod._AUTH_CRED_SIG = srvmod._auth_cred_sig(srvmod.AUTH_CONFIG)
        srvmod.TLS_ENABLED = True
        srvmod.ALLOWED_CLIENT_IPS = {"127.0.0.1"}

        httpd = srvmod._StrictBindThreadingHTTPServer(("127.0.0.1", 0), srvmod.Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(tls_info["server_cert"], str(self.tls_dir / "server.key"))
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        cctx = ssl.create_default_context(cafile=tls_info["ca_cert"])
        cj = http.cookiejar.CookieJar()
        op = urllib.request.build_opener(urllib.request.HTTPSHandler(context=cctx), urllib.request.HTTPCookieProcessor(cj))
        base = f"https://127.0.0.1:{port}"
        try:
            # Login with old passcode
            req1 = urllib.request.Request(
                base + "/auth/login",
                data=json.dumps({"username": "owner", "passcode": "FirstPass!111"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with op.open(req1, timeout=5) as r:
                self.assertEqual(r.status, 200)
            with op.open(base + "/api/v5/overview", timeout=5) as r:
                self.assertEqual(r.status, 200)

            # Rotate passcode on disk while server stays running
            time.sleep(0.05)
            ats.change_passcode("FirstPass!111", "SecondPass!222", path=self.auth_p)

            # Existing session cookie must immediately be rejected (401)
            with self.assertRaises(urllib.error.HTTPError) as e:
                op.open(base + "/api/v5/overview", timeout=5)
            self.assertEqual(e.exception.code, 401)

            # Old passcode must be rejected (401)
            req_old = urllib.request.Request(
                base + "/auth/login",
                data=json.dumps({"username": "owner", "passcode": "FirstPass!111"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as e:
                op.open(req_old, timeout=5)
            self.assertEqual(e.exception.code, 401)

            # New passcode succeeds immediately without restart
            req_new = urllib.request.Request(
                base + "/auth/login",
                data=json.dumps({"username": "owner", "passcode": "SecondPass!222"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with op.open(req_new, timeout=5) as r:
                self.assertEqual(r.status, 200)
            with op.open(base + "/api/v5/overview", timeout=5) as r:
                self.assertEqual(r.status, 200)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
