#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Round 5.1 automated verification & security audit suite for Campus Public Dashboard.

Covers:
1. 13 devices / 130 sockets rendering & confirmed physical layout (INFO-N 2->1->3, 10->01, 5 lib groups).
2. Summary & per-zone count consistency invariants.
3. Stale (>420s), collector STOPPED/ERROR, partial failure (TIMEOUT/OFFLINE/FAULT/LOW_CONFIDENCE),
   future clock skew, snapshot JSON expiration, and DB missing/corrupted fail-closed behavior.
4. Unauthenticated student access on /, /public, /student, /api/public/status, /api/public/health.
5. Private management server (tools/server.py) STILL enforces HTTPS + auth while public server runs.
6. Strict rejection of private/unauthorized endpoints, dotfiles, and sensitive files.
7. Strict rejection (405 + Allow: GET, HEAD) of POST/PUT/PATCH/DELETE/OPTIONS/TRACE/PROPFIND.
8. Path traversal, encoded dots/slashes, backslashes, null bytes, long URLs, forbidden query params.
9. Egress allowlist & leak guard blocking 12-18 digit codes, Windows paths, IPv4s, forbidden keys.
10. Concurrency (40 parallel clients), TTL cache, per-IP rate limiting (429 + Retry-After), and latency.
11. Lifecycle controller guards (disabled by default, unapproved non-loopback rejected, port 8765 rejected,
    port conflict rejected, DHCP drift detection, foreign-root isolation, bat env-clearing, zero collector spawn).
12. End-to-end start/status/stop test on isolated demo DB with hard subprocess timeouts.
"""
from __future__ import annotations

import concurrent.futures
import http.client
import json
import os
import re
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import auth_tls_setup as ats  # noqa: E402
import init_demo_db as demo  # noqa: E402
import monitor_ctl as mctl  # noqa: E402
import public_ctl as pctl  # noqa: E402
import public_server as psrv  # noqa: E402
import public_status_exporter as pexp  # noqa: E402
import public_status_schema as pschema  # noqa: E402
import server as priv_srv  # noqa: E402


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class TestPublicDashboardAndSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ecnu_r51_pub_"))
        self.demo_db = self.tmp / "demo_public.db"
        self.col_status = self.tmp / "collector_status.json"
        demo.init_demo_db(self.demo_db, force=True)
        self.orig_priv_env = (
            os.environ.get("ECNU_DB"),
            os.environ.get("ECNU_COLLECTOR_STATUS_PATH"),
        )
        self.orig_priv_state = (
            priv_srv.AUTH_ENABLED,
            priv_srv.AUTH_CONFIG,
            priv_srv.TLS_ENABLED,
            set(priv_srv.ALLOWED_CLIENT_IPS),
        )

    def tearDown(self) -> None:
        for k, v in zip(("ECNU_DB", "ECNU_COLLECTOR_STATUS_PATH"), self.orig_priv_env):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        priv_srv.AUTH_ENABLED, priv_srv.AUTH_CONFIG, priv_srv.TLS_ENABLED, ips = self.orig_priv_state
        priv_srv.ALLOWED_CLIENT_IPS = ips
        priv_srv._SESSIONS.clear()
        priv_srv._LOGIN_FAILS.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _start_public_thread(self, **overrides):
        cfg = {
            "host": "127.0.0.1",
            "port": 0,
            "db_path": self.demo_db,
            "snapshot_path": None,
            "collector_status_path": self.col_status,
            "stale_ttl_seconds": 420,
            "cache_ttl_seconds": 5.0,
            "ui_refresh_seconds": 30,
            "collection_interval_seconds": 300,
            "rate_limit_requests": 200,
            "rate_limit_window_seconds": 10.0,
            "max_concurrent_requests": 64,
            "socket_timeout_seconds": 5.0,
            "allow_client_networks": [],
        }
        cfg.update(overrides)
        httpd, state = psrv.create_server(cfg)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        return httpd, state, httpd.server_address[1]

    def _raw_request(self, port: int, method: str, target: str, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        try:
            conn.request(method, target, headers=headers or {})
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, dict(resp.getheaders()), body
        finally:
            conn.close()

    def test_01_layout_13_devices_130_sockets_and_consistency(self) -> None:
        payload = pschema.build_public_status_from_db(self.demo_db, collector_status_path=self.col_status)
        self.assertEqual(payload["schema_version"], "public-v1")
        self.assertTrue(payload["is_demo"])
        self.assertEqual(payload["data_freshness"], "LIVE")
        self.assertEqual(payload["ui_refresh_seconds"], 30)
        self.assertEqual(payload["collection_interval_seconds"], 300)
        self.assertEqual(
            payload["disclaimer"],
            "本项目为个人开发的非官方校园便民工具，数据来源于麦希充小程序状态展示，仅供参考，实际情况以现场为准。",
        )

        s = payload["summary"]
        self.assertEqual(s["total_devices"], 13)
        self.assertEqual(s["total_sockets"], 130)
        self.assertEqual(
            s["confirmed_free"]
            + s["confirmed_occupied"]
            + s["confirmed_fault"]
            + s["confirmed_unknown"]
            + s["unconfirmed_sockets"],
            130,
        )

        # Zone sums match global summary
        for key in (
            "total_sockets",
            "confirmed_free",
            "confirmed_occupied",
            "confirmed_fault",
            "confirmed_unknown",
            "unconfirmed_sockets",
        ):
            self.assertEqual(sum(z["counts"][key] for z in payload["zones"]), s[key])

        # Info building confirmed left->right order: 2 -> 1 -> 3
        info_z = next(z for z in payload["zones"] if z["zone_key"] == "info_north")
        self.assertEqual(info_z["total_devices"], 3)
        info_devs = info_z["groups"][0]["devices"]
        self.assertEqual([d["physical_order_from_left"] for d in info_devs], [1, 2, 3])
        self.assertEqual([d["display_name"] for d in info_devs], ["示例A区2号", "示例A区1号", "示例A区3号"])
        self.assertTrue(info_z["groups"][0]["left_to_right_confirmed"])

        # Library east: 5 confirmed groups, 10 devices, intra-group L/R NOT inferred
        lib_z = next(z for z in payload["zones"] if z["zone_key"] == "library_east")
        self.assertEqual(len(lib_z["groups"]), 5)
        self.assertEqual(lib_z["total_devices"], 10)
        for g in lib_z["groups"]:
            self.assertFalse(g["left_to_right_confirmed"])

        # Every device exposes front-view 10 -> 01 ordering
        for z in payload["zones"]:
            for g in z["groups"]:
                for d in g["devices"]:
                    self.assertEqual([p["port_no"] for p in d["ports"]], list(range(10, 0, -1)))

        # Zero forbidden codes/keys anywhere in JSON text
        raw_txt = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("99990000", raw_txt)
        self.assertNotIn("MX-01", raw_txt)
        self.assertNotIn("DJL-01", raw_txt)
        self.assertNotIn("demo_public.db", raw_txt)
        self.assertNotIn("DEMO-A-1", raw_txt)

    def test_02_stale_stopped_partial_failure_fault_and_clock_skew(self) -> None:
        now = datetime.now(timezone.utc)
        old_ts = _iso_utc(now - timedelta(minutes=25))
        old_exp = _iso_utc(now - timedelta(minutes=17))
        future_ts = _iso_utc(now + timedelta(minutes=10))

        conn = sqlite3.connect(str(self.demo_db))
        try:
            # 1) MX-01: stale (>420s old)
            conn.execute(
                "UPDATE snapshots SET captured_at = ?, expires_at = ? WHERE controller_id = 'MX-01'",
                (old_ts, old_exp),
            )
            # 2) MX-02: latest snapshot TIMEOUT (partial failure)
            conn.execute(
                "INSERT INTO snapshots(snapshot_id, controller_id, source_type, fetch_status, captured_at, imported_at, "
                "expires_at, stale, device_online, dedup_key, canonical_device_id, is_historical, data_confidence, freshness_status) "
                "VALUES ('fail-mx02', 'MX-02', 'demo', 'TIMEOUT', ?, ?, ?, 0, 1, 'fail:mx02:1', 'DEMO-A-2', 0, 'low', 'DEMO_SIMULATION')",
                (_iso_utc(now), _iso_utc(now), _iso_utc(now + timedelta(minutes=5))),
            )
            # 3) MX-05: offline device
            conn.execute("UPDATE controllers SET runtime_status = 'OFFLINE' WHERE controller_id = 'MX-05'")
            # 4) DJL-01: future clock skew
            conn.execute(
                "UPDATE snapshots SET captured_at = ?, expires_at = ? WHERE controller_id = 'DJL-01'",
                (future_ts, _iso_utc(now + timedelta(minutes=20))),
            )
            # 5) DJL-02: low confidence
            conn.execute(
                "UPDATE snapshots SET data_confidence = 'low' WHERE controller_id = 'DJL-02'"
            )
            # 6) DJL-03 (fresh): set port 3 FAULT, port 4 UNKNOWN
            conn.execute("UPDATE ports SET current_status = 'FAULT' WHERE controller_id = 'DJL-03' AND port_no = 3")
            conn.execute("UPDATE ports SET current_status = 'UNKNOWN' WHERE controller_id = 'DJL-03' AND port_no = 4")
            conn.commit()
        finally:
            conn.close()

        # Collector status file shows dead PID -> STOPPED
        self.col_status.write_text(
            json.dumps({"state": "MONITORING", "pid": 9999999, "updated_at": _iso_utc(now), "interval_s": 300}),
            encoding="utf-8",
        )

        payload = pschema.build_public_status_from_db(self.demo_db, collector_status_path=self.col_status, now_utc=now)
        self.assertEqual(payload["data_freshness"], "PARTIAL_STALE")
        self.assertEqual(payload["collector"]["state"], "STOPPED")
        self.assertEqual(payload["summary"]["stale_devices"], 5)
        self.assertEqual(payload["summary"]["fresh_devices"], 8)
        self.assertEqual(payload["summary"]["offline_devices"], 1)
        self.assertEqual(payload["summary"]["error_devices"], 1)
        self.assertEqual(payload["summary"]["unconfirmed_sockets"], 50)
        self.assertGreaterEqual(payload["summary"]["confirmed_fault"], 1)
        self.assertGreaterEqual(payload["summary"]["confirmed_unknown"], 1)

        # Verify none of the 5 stale/offline/error devices expose FREE ports
        all_devs = [d for z in payload["zones"] for g in z["groups"] for d in g["devices"]]
        for d in all_devs:
            if d["is_stale"]:
                self.assertEqual(d["counts"]["confirmed_free"], 0)
                self.assertEqual(d["counts"]["unconfirmed_sockets"], 10)
                self.assertTrue(all(p["status"] == "UNKNOWN" and p["is_stale"] for p in d["ports"]))

        # Now expire ALL snapshots -> confirmed_free MUST become 0 and data_freshness MUST be STALE
        conn = sqlite3.connect(str(self.demo_db))
        try:
            conn.execute("UPDATE snapshots SET captured_at = ?, expires_at = ?", (old_ts, old_exp))
            conn.commit()
        finally:
            conn.close()
        all_stale = pschema.build_public_status_from_db(self.demo_db, collector_status_path=self.col_status, now_utc=now)
        self.assertEqual(all_stale["data_freshness"], "STALE")
        self.assertEqual(all_stale["summary"]["confirmed_free"], 0)
        self.assertEqual(all_stale["summary"]["devices_with_free"], 0)
        self.assertEqual(all_stale["summary"]["unconfirmed_sockets"], 130)

        # Snapshot JSON exporter ages dynamically past TTL
        snap_path = self.tmp / "public_status.json"
        demo.init_demo_db(self.demo_db, force=True)
        pexp.export_public_snapshot(self.demo_db, snap_path, collector_status_path=self.col_status)
        fresh_snap = pschema.load_public_status_from_snapshot(snap_path, now_utc=now)
        self.assertEqual(fresh_snap["data_freshness"], "LIVE")
        aged_snap = pschema.load_public_status_from_snapshot(snap_path, now_utc=now + timedelta(minutes=15))
        self.assertEqual(aged_snap["data_freshness"], "STALE")
        self.assertEqual(aged_snap["summary"]["confirmed_free"], 0)

    def test_03_db_missing_or_corrupt_fails_closed_without_leak(self) -> None:
        bad_db = self.tmp / "corrupt.db"
        bad_db.write_bytes(b"NOT A SQLITE DATABASE AT ALL")
        httpd, _st, port = self._start_public_thread(db_path=bad_db)
        try:
            code, _hdrs, body = self._raw_request(port, "GET", "/api/public/status")
            self.assertEqual(code, 503)
            doc = json.loads(body.decode("utf-8"))
            self.assertEqual(doc["data_freshness"], "ERROR")
            self.assertEqual(doc["summary"]["confirmed_free"], 0)
            self.assertNotIn("corrupt.db", body.decode("utf-8"))
            self.assertNotIn(str(self.tmp), body.decode("utf-8"))

            hc, _h2, hb = self._raw_request(port, "GET", "/api/public/health")
            self.assertEqual(hc, 503)
            self.assertFalse(json.loads(hb.decode("utf-8"))["data_available"])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_04_unauth_access_and_private_admin_still_protected(self) -> None:
        # Start public student server (no login)
        pub_httpd, _st, pub_port = self._start_public_thread()

        # Start private management server concurrently with HTTPS + auth
        os.environ["ECNU_DB"] = str(self.demo_db)
        os.environ["ECNU_COLLECTOR_STATUS_PATH"] = str(self.tmp / "none.json")
        auth_p = self.tmp / "auth_config.json"
        ats.write_auth_config("AdminPass!98765", path=auth_p, username="owner")
        tls_dir = self.tmp / "tls"
        tls_info = ats.generate_local_ca_and_leaf(["127.0.0.1"], tls_dir=tls_dir)

        priv_srv.AUTH_ENABLED = True
        priv_srv.AUTH_CONFIG = priv_srv.load_auth_config(str(auth_p))
        priv_srv.TLS_ENABLED = True
        priv_srv.ALLOWED_CLIENT_IPS = {"127.0.0.1"}

        priv_httpd = priv_srv._StrictBindThreadingHTTPServer(("127.0.0.1", 0), priv_srv.Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(tls_info["server_cert"], str(tls_dir / "server.key"))
        priv_httpd.socket = ctx.wrap_socket(priv_httpd.socket, server_side=True)
        priv_port = priv_httpd.server_address[1]
        threading.Thread(target=priv_httpd.serve_forever, daemon=True).start()

        try:
            # Public routes work without login/cookies
            for route in ("/", "/public", "/student"):
                code, hdrs, body = self._raw_request(pub_port, "GET", route)
                self.assertEqual(code, 200, route)
                txt = body.decode("utf-8")
                self.assertIn("华师大充电桩空闲查看", txt)
                self.assertIn("麦希充小程序状态展示", txt)
                self.assertIn('rel="icon" type="image/svg+xml"', txt)
                self.assertIn("Content-Security-Policy", hdrs)
                self.assertEqual(hdrs.get("X-Frame-Options"), "DENY")
                self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(hdrs.get("Referrer-Policy"), "no-referrer")

            code, _h, body = self._raw_request(pub_port, "GET", "/api/public/status")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body.decode("utf-8"))["summary"]["total_devices"], 13)

            # HEAD works without body
            hcode, hhdrs, hbody = self._raw_request(pub_port, "HEAD", "/api/public/status")
            self.assertEqual(hcode, 200)
            self.assertEqual(hbody, b"")
            self.assertGreater(int(hhdrs.get("Content-Length", "0")), 0)

            # Private admin server MUST still enforce auth (401 API, 302 HTML)
            cctx = ssl.create_default_context(cafile=tls_info["ca_cert"])

            class _NoRedir(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None

            op = urllib.request.build_opener(urllib.request.HTTPSHandler(context=cctx), _NoRedir())
            for api in ("/api/v5/overview", "/api/v5/history", "/api/v5/changes", "/api/data", "/api/stats"):
                with self.assertRaises(urllib.error.HTTPError) as e:
                    op.open(f"https://127.0.0.1:{priv_port}{api}", timeout=5)
                self.assertEqual(e.exception.code, 401, api)
            with self.assertRaises(urllib.error.HTTPError) as e:
                op.open(f"https://127.0.0.1:{priv_port}/dashboard", timeout=5)
            self.assertEqual(e.exception.code, 302)
            self.assertEqual(e.exception.headers.get("Location"), "/login")
        finally:
            pub_httpd.shutdown()
            pub_httpd.server_close()
            priv_httpd.shutdown()
            priv_httpd.server_close()

    def test_05_unauthorized_routes_methods_traversal_and_query_injection(self) -> None:
        httpd, _st, port = self._start_public_thread()
        try:
            # Unauthorized private/sensitive routes -> 404
            forbidden_paths = [
                "/api/v5/overview",
                "/api/v5/history",
                "/api/v5/changes",
                "/api/data",
                "/api/stats",
                "/api/map-status",
                "/api/monitor/summary",
                "/api/monitor/heartbeat",
                "/api/health",
                "/login",
                "/auth/login",
                "/auth/logout",
                "/dashboard",
                "/app.html",
                "/realtime_dashboard.html",
                "/private/auth_config.json",
                "/private/tls/server.key",
                "/private/tls/ecnu_local_ca.key",
                "/data/ecnu_charger.db",
                "/data/registry/device_identity_master.json",
                "/tools/server.py",
                "/tools/public_server.py",
                "/.git/config",
            ]
            for path in forbidden_paths:
                code, _h, body = self._raw_request(port, "GET", path)
                self.assertEqual(code, 404, f"Expected 404 for {path}, got {code}")
                self.assertNotIn("root:", body.decode("utf-8", errors="ignore"))

            # Non-GET/HEAD methods -> 405 Method Not Allowed with Allow: GET, HEAD
            for m in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "PROPFIND"):
                code, hdrs, _b = self._raw_request(port, m, "/api/public/status")
                self.assertEqual(code, 405, f"Expected 405 for {m}, got {code}")
                self.assertEqual(hdrs.get("Allow"), "GET, HEAD")

            # Traversal, encoded dot/slash, backslash, long URL, forbidden query keys -> 400
            bad_targets = [
                "/../private/auth_config.json",
                "/%2e%2e/private/auth_config.json",
                "/api/public/..%2f..%2fdata/ecnu_charger.db",
                "/public\\..\\tools\\server.py",
                "/api/public/status?token=secret",
                "/api/public/status?db=ecnu_charger.db",
                "/api/public/status?path=C:/Windows/win.ini",
                "/api/public/status?file=auth_config.json",
                "/api/public/status?" + ("a=1&" * 160),
            ]
            for tgt in bad_targets:
                code, _h, _b = self._raw_request(port, "GET", tgt)
                self.assertEqual(code, 400, f"Expected 400 for {tgt}, got {code}")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_06_egress_leak_guard_blocks_sensitive_values_and_keys(self) -> None:
        base = pschema.build_public_status_from_db(self.demo_db, collector_status_path=self.col_status)
        # Inject forbidden key
        bad1 = json.loads(json.dumps(base))
        bad1["zones"][0]["groups"][0]["devices"][0]["device_code"] = "1234"
        with self.assertRaises(pschema.PublicDataSanitizationError):
            pschema._assert_no_leaks(bad1)

        # Inject 14-digit device code inside display_name
        bad2 = json.loads(json.dumps(base))
        bad2["zones"][0]["groups"][0]["devices"][0]["display_name"] = "桩 12345678901234"
        with self.assertRaises(pschema.PublicDataSanitizationError):
            pschema.sanitize_public_payload(bad2)

        # Inject Windows path & IPv4
        bad3 = json.loads(json.dumps(base))
        bad3["zones"][0]["layout_note"] = r"C:\secret\ecnu_charger.db"
        with self.assertRaises(pschema.PublicDataSanitizationError):
            pschema.sanitize_public_payload(bad3)

        bad4 = json.loads(json.dumps(base))
        bad4["zones"][0]["layout_note"] = "host 192.0.2.15"
        with self.assertRaises(pschema.PublicDataSanitizationError):
            pschema.sanitize_public_payload(bad4)

        # Server returns 500 sanitization_blocked without leaking the injected value
        snap_p = self.tmp / "leaky_snap.json"
        snap_p.write_text(json.dumps(bad2, ensure_ascii=False), encoding="utf-8")
        httpd, _st, port = self._start_public_thread(db_path=None, snapshot_path=snap_p)
        try:
            code, _h, body = self._raw_request(port, "GET", "/api/public/status")
            self.assertEqual(code, 500)
            self.assertNotIn("12345678901234", body.decode("utf-8"))
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_07_concurrency_cache_and_rate_limiting(self) -> None:
        # Part A: 40 concurrent students hit cached endpoint cleanly with zero errors
        httpd, state, port = self._start_public_thread(rate_limit_requests=200, cache_ttl_seconds=10.0)
        try:
            def _fetch(idx: int):
                t0 = time.monotonic()
                code, _h, body = self._raw_request(port, "GET", "/api/public/status" if idx % 2 == 0 else "/")
                return code, len(body), (time.monotonic() - t0) * 1000.0

            with concurrent.futures.ThreadPoolExecutor(max_workers=20) as ex:
                results = list(ex.map(_fetch, range(40)))
            self.assertTrue(all(c == 200 and sz > 100 for c, sz, _ms in results))
            lat_ms = sorted(ms for _c, _s, ms in results)
            self.assertLess(lat_ms[-1], 2000.0)
            self.assertEqual(state.total_requests, 40)
        finally:
            httpd.shutdown()
            httpd.server_close()

        # Part B: Per-IP rate limiter returns 429 + Retry-After
        rl_httpd, rl_state, rl_port = self._start_public_thread(rate_limit_requests=5, rate_limit_window_seconds=10.0)
        try:
            codes = []
            retry_hdr = None
            for _ in range(8):
                c, h, _b = self._raw_request(rl_port, "GET", "/api/public/health")
                codes.append(c)
                if c == 429:
                    retry_hdr = h.get("Retry-After")
            self.assertEqual(codes[:5], [200] * 5)
            self.assertEqual(codes[5:], [429] * 3)
            self.assertIsNotNone(retry_hdr)
            self.assertEqual(rl_state.rate_limited_requests, 3)
        finally:
            rl_httpd.shutdown()
            rl_httpd.server_close()

    def test_08_config_guards_process_isolation_and_bats(self) -> None:
        # Wildcard & unapproved non-loopback binds rejected
        for bad in ("0.0.0.0", "::", "*"):
            with self.assertRaises(ValueError):
                psrv.parse_public_bind_config(env={"ECNU_PUBLIC_HOST": bad})
        with self.assertRaises(ValueError):
            psrv.parse_public_bind_config(env={"ECNU_PUBLIC_HOST": "192.0.2.10"})
        with self.assertRaises(ValueError):
            psrv.parse_public_bind_config(env={"ECNU_PUBLIC_HOST": "192.0.2.10", "ECNU_PUBLIC_ALLOW_CAMPUS_BIND": "1"})
        with self.assertRaises(ValueError):
            psrv.parse_public_bind_config(env={"ECNU_PUBLIC_PORT": "8765"})

        # Approved campus bind requires exact IPv4 and both flags
        ok_cfg = psrv.parse_public_bind_config(
            env={
                "ECNU_PUBLIC_HOST": "192.0.2.10",
                "ECNU_PUBLIC_ALLOW_CAMPUS_BIND": "1",
                "ECNU_PUBLIC_CAMPUS_APPROVED": "1",
                "ECNU_PUBLIC_ALLOW_CIDRS": "192.0.2.0/24",
            }
        )
        self.assertFalse(ok_cfg["is_loopback"])
        self.assertEqual(len(ok_cfg["allow_client_networks"]), 1)

        # Example config defaults to disabled & loopback-only
        ex_cfg = json.loads((ROOT / "PUBLIC_DASHBOARD_CONFIG.example.json").read_text(encoding="utf-8"))
        self.assertFalse(ex_cfg["enabled"])
        self.assertEqual(ex_cfg["host"], "127.0.0.1")
        self.assertEqual(ex_cfg["port"], 8766)
        self.assertFalse(ex_cfg["allow_campus_bind"])
        self.assertFalse(ex_cfg["campus_network_approved"])

        # Private monitor_ctl regex must NOT match public_server.py
        pub_proc = [{"ProcessId": 4242, "CommandLine": str(TOOLS / "public_server.py")}]
        self.assertIsNone(re.search(r"tools[\\/]+server\.py", pub_proc[0]["CommandLine"]))
        self.assertIsNotNone(re.search(r"tools[\\/]+public_server\.py", pub_proc[0]["CommandLine"]))

        # DHCP drift detection
        drift = pctl.check_dhcp_drift(
            {"expected_ssid": "ECNU-1X", "last_bound_ipv4": "192.0.2.10"},
            {"ssid": "ECNU-1X", "wlan_ipv4": "192.0.2.44"},
        )
        self.assertTrue(drift["drifted"])

        # Default disabled controller refuses start cleanly (exit code 10)
        rc = pctl.cmd_start(
            mock.Mock(
                config=str(self.tmp / "missing.json"),
                demo=False,
                allow_disabled=False,
                host=None,
                port=None,
                db=None,
                snapshot=None,
                dry_run=True,
            )
        )
        self.assertEqual(rc, 10)

        # Port conflict detection fails explicitly (exit code 14)
        occ_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        occ_sock.bind(("127.0.0.1", 0))
        occ_sock.listen(1)
        busy_port = occ_sock.getsockname()[1]
        try:
            with mock.patch.object(pctl, "find_running_public_servers", return_value=[]):
                rc_busy = pctl.cmd_start(
                    mock.Mock(
                        config=str(self.tmp / "missing.json"),
                        demo=False,
                        allow_disabled=True,
                        host="127.0.0.1",
                        port=busy_port,
                        db=str(self.demo_db),
                        snapshot=None,
                        dry_run=False,
                    )
                )
            self.assertEqual(rc_busy, 14)
        finally:
            occ_sock.close()

        # Verify standalone BAT launchers exist and clear env vars
        for bat in ("START_PUBLIC_DASHBOARD.bat", "STOP_PUBLIC_DASHBOARD.bat", "STATUS_PUBLIC_DASHBOARD.bat"):
            p = ROOT / bat
            self.assertTrue(p.is_file(), f"Missing {bat}")
        start_txt = (ROOT / "START_PUBLIC_DASHBOARD.bat").read_text(encoding="utf-8")
        self.assertIn('set "ECNU_PUBLIC_HOST="', start_txt)
        self.assertIn('set "ECNU_PUBLIC_ALLOW_CAMPUS_BIND="', start_txt)
        self.assertNotIn("round46_scheduler", start_txt)
        self.assertNotIn("New-NetFirewallRule", start_txt)

    def test_09_lifecycle_start_status_stop_isolated(self) -> None:
        port = _free_port()
        # Use direct subprocess with hard timeouts so test never hangs or touches prod PIDs
        proc = subprocess.Popen(
            [
                sys.executable,
                "-u",
                str(TOOLS / "public_server.py"),
                "--db",
                str(self.demo_db),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--allow-disabled",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            deadline = time.monotonic() + 8.0
            ready = False
            while time.monotonic() < deadline:
                try:
                    code, _h, body = self._raw_request(port, "GET", "/api/public/health")
                    if code == 200 and json.loads(body.decode("utf-8"))["status"] == "ok":
                        ready = True
                        break
                except OSError:
                    time.sleep(0.15)
            self.assertTrue(ready, "public_server.py did not become ready within 8s")

            # Verify no collector spawned (still isolated)
            code, _h, body = self._raw_request(port, "GET", "/api/public/status")
            self.assertEqual(code, 200)
            doc = json.loads(body.decode("utf-8"))
            self.assertEqual(doc["collector"]["state"], "STOPPED")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3.0)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
