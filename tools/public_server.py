#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ECNU-Charger Campus Public Student Dashboard Server (Isolated Read-Only Service).

Strictly separated from the private management server (`tools/server.py`, port 8765):
- Independent process, port (default 8766), PID file, log file, and config file.
- Disabled by default (`enabled: false`). Testing defaults strictly to `127.0.0.1`.
- Refuses wildcard binds (`0.0.0.0`, `::`, `*`) and refuses non-loopback campus binds
  unless `allow_campus_bind=true` AND `campus_network_approved=true` are explicitly set.
- Allows ONLY `GET` and `HEAD`; all other HTTP methods return `405 Method Not Allowed`.
- Strict route allowlist: `/`, `/public`, `/student`, `/api/public/status`, `/api/public/health`.
  All private APIs, history endpoints, login routes, dotfiles, and traversal paths are rejected.
- Strictly sanitized allowlist JSON output (zero device codes, masked codes, QR codes,
  credentials, private keys, local file paths, PIDs, raw UIA/logs, or control capabilities).
- In-memory TTL snapshot cache, per-IP sliding-window rate limiter, bounded concurrency
  semaphore, and per-socket timeout for safe multi-student concurrent access.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import signal
import socket
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from public_status_schema import (  # noqa: E402
    DEFAULT_COLLECTION_INTERVAL_SECONDS,
    DEFAULT_STALE_TTL_SECONDS,
    DEFAULT_UI_REFRESH_SECONDS,
    PublicDataSanitizationError,
    PublicDataUnavailableError,
    build_public_status_from_db,
    build_unavailable_payload,
    load_public_status_from_snapshot,
)

DEFAULT_PORT = 8766
DEFAULT_HOST = "127.0.0.1"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
PUBLIC_HTML_PATH = ROOT / "public_dashboard.html"
DEFAULT_DB_PATH = ROOT / "data" / "ecnu_charger.db"
DEFAULT_COLLECTOR_STATUS_PATH = ROOT / "data" / "logs" / "r47_collector_status.json"
DEFAULT_CONFIG_PATH = ROOT / "private" / "public_dashboard_config.json"

ALLOWED_HTML_PATHS = frozenset({"/", "/public", "/student", "/public_dashboard.html"})
FORBIDDEN_QUERY_KEYS = frozenset(
    {
        "token",
        "passcode",
        "password",
        "key",
        "auth",
        "sid",
        "db",
        "path",
        "file",
        "cmd",
        "exec",
        "sql",
        "redirect",
        "url",
    }
)
MAX_URL_LENGTH = 512
MAX_RATE_TRACKED_IPS = 4096
_BAD_PATH_RE = re.compile(r"(\.\.|\\|\x00|%2e|%2f|%5c|%00)", re.I)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


class RateLimiter:
    """Thread-safe bounded sliding-window per-IP rate limiter."""

    def __init__(self, max_requests: int = 30, window_s: float = 10.0, max_ips: int = MAX_RATE_TRACKED_IPS):
        self.max_requests = max(1, int(max_requests))
        self.window_s = max(1.0, float(window_s))
        self.max_ips = max(64, int(max_ips))
        self._hits: Dict[str, Deque[float]] = {}
        self._lock = threading.Lock()
        self._last_prune = time.monotonic()

    def allow(self, client_ip: str) -> Tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - self.window_s
        with self._lock:
            if (now - self._last_prune > self.window_s) or (len(self._hits) >= self.max_ips):
                self._prune_locked(cutoff, now)
            dq = self._hits.get(client_ip)
            if dq is None:
                if len(self._hits) >= self.max_ips:
                    # Evict oldest idle bucket to keep memory strictly bounded
                    oldest_ip = min(self._hits, key=lambda k: self._hits[k][-1] if self._hits[k] else 0.0)
                    self._hits.pop(oldest_ip, None)
                dq = deque()
                self._hits[client_ip] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self.max_requests:
                retry_after = max(1, int(round(self.window_s - (now - dq[0]))))
                return False, retry_after
            dq.append(now)
            return True, 0

    def _prune_locked(self, cutoff: float, now: float) -> None:
        empty = []
        for ip, dq in self._hits.items():
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if not dq:
                empty.append(ip)
        for ip in empty:
            self._hits.pop(ip, None)
        self._last_prune = now


class PublicAppState:
    """Isolated runtime state for a single public dashboard server instance."""

    def __init__(
        self,
        *,
        db_path: Optional[Path] = None,
        snapshot_path: Optional[Path] = None,
        collector_status_path: Optional[Path] = None,
        html_path: Path = PUBLIC_HTML_PATH,
        stale_ttl_seconds: int = DEFAULT_STALE_TTL_SECONDS,
        cache_ttl_seconds: float = 5.0,
        ui_refresh_seconds: int = DEFAULT_UI_REFRESH_SECONDS,
        collection_interval_seconds: int = DEFAULT_COLLECTION_INTERVAL_SECONDS,
        rate_limit_requests: int = 30,
        rate_limit_window_seconds: float = 10.0,
        max_concurrent_requests: int = 64,
        socket_timeout_seconds: float = 5.0,
        allow_client_networks: Optional[List[ipaddress.IPv4Network]] = None,
    ):
        self.db_path = Path(db_path) if db_path else None
        self.snapshot_path = Path(snapshot_path) if snapshot_path else None
        self.collector_status_path = Path(collector_status_path) if collector_status_path else None
        self.html_path = Path(html_path)
        self.stale_ttl_seconds = max(60, int(stale_ttl_seconds))
        self.cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self.ui_refresh_seconds = max(10, int(ui_refresh_seconds))
        self.collection_interval_seconds = max(60, int(collection_interval_seconds))
        self.socket_timeout_seconds = max(1.0, float(socket_timeout_seconds))
        self.allow_client_networks = allow_client_networks or []

        self.rate_limiter = RateLimiter(rate_limit_requests, rate_limit_window_seconds)
        self.concurrency_sem = threading.BoundedSemaphore(max(1, int(max_concurrent_requests)))

        self._cache_lock = threading.Lock()
        self._cached_json: Optional[bytes] = None
        self._cached_ok: bool = False
        self._cached_at: float = 0.0
        self._cached_http_status: int = 503

        self._html_lock = threading.Lock()
        self._html_bytes: Optional[bytes] = None
        self._html_mtime_ns: int = -1

        self.metrics_lock = threading.Lock()
        self.total_requests: int = 0
        self.rate_limited_requests: int = 0

    def is_client_allowed(self, client_ip: str) -> bool:
        if not self.allow_client_networks:
            return True
        if client_ip in LOOPBACK_HOSTS:
            return True
        try:
            addr = ipaddress.IPv4Address(client_ip)
        except ipaddress.AddressValueError:
            return False
        return any(addr in net for net in self.allow_client_networks)

    def get_html(self) -> Optional[bytes]:
        with self._html_lock:
            try:
                st = self.html_path.stat()
            except OSError:
                return None
            if self._html_bytes is None or st.st_mtime_ns != self._html_mtime_ns:
                try:
                    self._html_bytes = self.html_path.read_bytes()
                    self._html_mtime_ns = st.st_mtime_ns
                except OSError:
                    return None
            return self._html_bytes

    def get_status_json(self) -> Tuple[int, bool, bytes]:
        now_m = time.monotonic()
        with self._cache_lock:
            if (
                self._cached_json is not None
                and self.cache_ttl_seconds > 0
                and (now_m - self._cached_at) < self.cache_ttl_seconds
            ):
                return self._cached_http_status, self._cached_ok, self._cached_json

            try:
                if self.snapshot_path is not None:
                    payload = load_public_status_from_snapshot(self.snapshot_path)
                elif self.db_path is not None:
                    payload = build_public_status_from_db(
                        self.db_path,
                        collector_status_path=self.collector_status_path,
                        stale_ttl_seconds=self.stale_ttl_seconds,
                        ui_refresh_seconds=self.ui_refresh_seconds,
                        collection_interval_seconds=self.collection_interval_seconds,
                    )
                else:
                    raise PublicDataUnavailableError("no_source")
                data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                http_code = 200
                ok = True
            except PublicDataSanitizationError:
                data = json.dumps({"error": "sanitization_blocked"}, ensure_ascii=False).encode("utf-8")
                http_code = 500
                ok = False
            except PublicDataUnavailableError:
                payload = build_unavailable_payload(
                    stale_ttl_seconds=self.stale_ttl_seconds,
                    ui_refresh_seconds=self.ui_refresh_seconds,
                    collection_interval_seconds=self.collection_interval_seconds,
                )
                data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                http_code = 503
                ok = False

            self._cached_json = data
            self._cached_ok = ok
            self._cached_http_status = http_code
            self._cached_at = time.monotonic()
            return http_code, ok, data


def parse_public_bind_config(env: Optional[Dict[str, str]] = None, file_cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Validate public dashboard bind settings (fail-closed; loopback by default)."""
    e = os.environ if env is None else env
    fc = file_cfg or {}

    raw_host = str(e.get("ECNU_PUBLIC_HOST") or fc.get("host") or DEFAULT_HOST).strip()
    if raw_host in ("0.0.0.0", "::", "*", ""):
        raise ValueError(f"Refusing wildcard or empty bind address '{raw_host}'.")
    try:
        ip = ipaddress.IPv4Address(raw_host)
    except ipaddress.AddressValueError as exc:
        raise ValueError(f"Invalid bind IPv4 address '{raw_host}'.") from exc
    if ip.is_unspecified:
        raise ValueError(f"Refusing unspecified bind address '{raw_host}'.")
    host = str(ip)

    is_loopback = host in LOOPBACK_HOSTS
    allow_campus = (e.get("ECNU_PUBLIC_ALLOW_CAMPUS_BIND") == "1") or bool(fc.get("allow_campus_bind", False))
    campus_approved = (e.get("ECNU_PUBLIC_CAMPUS_APPROVED") == "1") or bool(fc.get("campus_network_approved", False))
    if not is_loopback and not (allow_campus and campus_approved):
        raise ValueError(
            "Refusing non-loopback bind without BOTH allow_campus_bind=true AND campus_network_approved=true."
        )

    raw_port = e.get("ECNU_PUBLIC_PORT") or fc.get("port") or DEFAULT_PORT
    port = int(raw_port)
    if port < 0 or port > 65535:
        raise ValueError(f"Invalid port {port}.")
    if port == 8765:
        raise ValueError("Refusing port 8765 (reserved for private management server).")

    cidrs_raw = e.get("ECNU_PUBLIC_ALLOW_CIDRS")
    cidr_list: List[str]
    if cidrs_raw is not None:
        cidr_list = [x.strip() for x in cidrs_raw.split(",") if x.strip()]
    else:
        cidr_list = [str(x).strip() for x in (fc.get("allow_client_cidrs") or []) if str(x).strip()]
    networks: List[ipaddress.IPv4Network] = []
    for c in cidr_list:
        net = ipaddress.ip_network(c, strict=False)
        if not isinstance(net, ipaddress.IPv4Network):
            raise ValueError(f"Only IPv4 allow_client_cidrs supported: {c}")
        if net.prefixlen == 0:
            raise ValueError("Refusing 0.0.0.0/0 wildcard allow_client_cidrs.")
        networks.append(net)

    snapshot_raw = str(e.get("ECNU_PUBLIC_SNAPSHOT_PATH") or fc.get("snapshot_path") or "").strip()
    db_raw = str(e.get("ECNU_PUBLIC_DB") or fc.get("db_path") or DEFAULT_DB_PATH).strip()
    col_raw = str(e.get("ECNU_PUBLIC_COLLECTOR_STATUS_PATH") or fc.get("collector_status_path") or DEFAULT_COLLECTOR_STATUS_PATH).strip()

    def _resolve_rel(p_str: str) -> Path:
        p = Path(p_str)
        return p if p.is_absolute() else (ROOT / p)

    return {
        "enabled": bool(fc.get("enabled", True)) if file_cfg is not None else True,
        "host": host,
        "port": port,
        "is_loopback": is_loopback,
        "allow_campus_bind": allow_campus,
        "campus_network_approved": campus_approved,
        "allow_client_networks": networks,
        "db_path": _resolve_rel(db_raw) if not snapshot_raw else None,
        "snapshot_path": _resolve_rel(snapshot_raw) if snapshot_raw else None,
        "collector_status_path": _resolve_rel(col_raw) if col_raw else None,
        "stale_ttl_seconds": int(e.get("ECNU_PUBLIC_STALE_TTL") or fc.get("stale_ttl_seconds") or DEFAULT_STALE_TTL_SECONDS),
        "cache_ttl_seconds": float(e.get("ECNU_PUBLIC_CACHE_TTL") or fc.get("cache_ttl_seconds") or 5.0),
        "ui_refresh_seconds": int(fc.get("ui_refresh_seconds") or DEFAULT_UI_REFRESH_SECONDS),
        "collection_interval_seconds": int(fc.get("collection_interval_seconds") or DEFAULT_COLLECTION_INTERVAL_SECONDS),
        "rate_limit_requests": int(e.get("ECNU_PUBLIC_RATE_LIMIT") or fc.get("rate_limit_requests") or 30),
        "rate_limit_window_seconds": float(e.get("ECNU_PUBLIC_RATE_WINDOW") or fc.get("rate_limit_window_seconds") or 10.0),
        "max_concurrent_requests": int(fc.get("max_concurrent_requests") or 64),
        "socket_timeout_seconds": float(fc.get("socket_timeout_seconds") or 5.0),
        "pid_file": (e.get("ECNU_PUBLIC_PID_FILE") or "").strip() or None,
    }


def make_handler(state: PublicAppState):
    class PublicHandler(BaseHTTPRequestHandler):
        server_version = "ECNU-Charger-Public"
        sys_version = ""
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            super().setup()
            try:
                self.connection.settimeout(state.socket_timeout_seconds)
            except OSError:
                pass

        def _send_bytes(
            self,
            code: int,
            data: bytes,
            ctype: str = "application/json; charset=utf-8",
            *,
            head_only: bool = False,
            cache_ctrl: str = "no-store",
            extra_headers: Optional[List[Tuple[str, str]]] = None,
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_ctrl)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            )
            self.send_header("Connection", "close")
            if extra_headers:
                for k, v in extra_headers:
                    self.send_header(k, v)
            self.end_headers()
            if not head_only and data:
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

        def _send_json(self, code: int, obj: dict, *, head_only: bool = False, extra_headers=None) -> None:
            body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._send_bytes(code, body, "application/json; charset=utf-8", head_only=head_only, extra_headers=extra_headers)

        def _reject_method(self) -> None:
            self._send_json(
                405,
                {"error": "method_not_allowed"},
                extra_headers=[("Allow", "GET, HEAD")],
            )

        def _handle_read(self, *, head_only: bool) -> None:
            with state.metrics_lock:
                state.total_requests += 1

            if not state.concurrency_sem.acquire(blocking=False):
                self._send_json(503, {"error": "server_busy"}, head_only=head_only, extra_headers=[("Retry-After", "2")])
                return
            try:
                client_ip = self.client_address[0] if self.client_address else ""
                if not state.is_client_allowed(client_ip):
                    self._send_json(403, {"error": "forbidden"}, head_only=head_only)
                    return

                allowed, retry_after = state.rate_limiter.allow(client_ip)
                if not allowed:
                    with state.metrics_lock:
                        state.rate_limited_requests += 1
                    self._send_json(
                        429,
                        {"error": "rate_limited"},
                        head_only=head_only,
                        extra_headers=[("Retry-After", str(retry_after))],
                    )
                    return

                raw_target = self.path or ""
                if len(raw_target) > MAX_URL_LENGTH:
                    self._send_json(400, {"error": "request_too_long"}, head_only=head_only)
                    return
                if _BAD_PATH_RE.search(raw_target):
                    self._send_json(400, {"error": "invalid_path"}, head_only=head_only)
                    return
                decoded = unquote(raw_target)
                if _BAD_PATH_RE.search(decoded):
                    self._send_json(400, {"error": "invalid_path"}, head_only=head_only)
                    return

                parsed = urlparse(raw_target)
                path = parsed.path
                qs = parse_qs(parsed.query, keep_blank_values=True)
                if any(k.lower() in FORBIDDEN_QUERY_KEYS for k in qs):
                    self._send_json(400, {"error": "forbidden_query_parameter"}, head_only=head_only)
                    return

                if path == "/api/public/health":
                    code, ok, _ = state.get_status_json()
                    self._send_json(
                        200 if ok else 503,
                        {
                            "status": "ok" if ok else "degraded",
                            "service": "ecnu-charger-public",
                            "data_available": ok,
                        },
                        head_only=head_only,
                    )
                    return

                if path == "/api/public/status":
                    code, _ok, body = state.get_status_json()
                    self._send_bytes(code, body, "application/json; charset=utf-8", head_only=head_only)
                    return

                if path in ALLOWED_HTML_PATHS:
                    html = state.get_html()
                    if html is None:
                        self._send_json(503, {"error": "ui_unavailable"}, head_only=head_only)
                        return
                    self._send_bytes(
                        200,
                        html,
                        "text/html; charset=utf-8",
                        head_only=head_only,
                        cache_ctrl="no-cache",
                    )
                    return

                self._send_json(404, {"error": "not_found"}, head_only=head_only)
            finally:
                state.concurrency_sem.release()

        def do_GET(self) -> None:
            self._handle_read(head_only=False)

        def do_HEAD(self) -> None:
            self._handle_read(head_only=True)

        def do_POST(self) -> None:
            self._reject_method()

        def do_PUT(self) -> None:
            self._reject_method()

        def do_PATCH(self) -> None:
            self._reject_method()

        def do_DELETE(self) -> None:
            self._reject_method()

        def do_OPTIONS(self) -> None:
            self._reject_method()

        def do_TRACE(self) -> None:
            self._reject_method()

        def send_error(self, code: int, message: Optional[str] = None, explain: Optional[str] = None) -> None:
            if code == 501:
                self._reject_method()
                return
            self._send_json(code, {"error": "bad_request" if code < 500 else "server_error"})

        def do_CONNECT(self) -> None:
            self._reject_method()

        def log_message(self, fmt: str, *args: Any) -> None:
            pass  # Silent access log — never records client IPs or URLs

    return PublicHandler


class StrictPublicThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True
    request_queue_size = 64


def load_config_file(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("public_dashboard_config.json must be a JSON object.")
    return data


def create_server(cfg: Dict[str, Any]) -> Tuple[StrictPublicThreadingHTTPServer, PublicAppState]:
    state = PublicAppState(
        db_path=cfg["db_path"],
        snapshot_path=cfg["snapshot_path"],
        collector_status_path=cfg["collector_status_path"],
        stale_ttl_seconds=cfg["stale_ttl_seconds"],
        cache_ttl_seconds=cfg["cache_ttl_seconds"],
        ui_refresh_seconds=cfg["ui_refresh_seconds"],
        collection_interval_seconds=cfg["collection_interval_seconds"],
        rate_limit_requests=cfg["rate_limit_requests"],
        rate_limit_window_seconds=cfg["rate_limit_window_seconds"],
        max_concurrent_requests=cfg["max_concurrent_requests"],
        socket_timeout_seconds=cfg["socket_timeout_seconds"],
        allow_client_networks=cfg["allow_client_networks"],
    )
    httpd = StrictPublicThreadingHTTPServer((cfg["host"], cfg["port"]), make_handler(state))
    return httpd, state


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="ECNU-Charger Campus Public Student Dashboard Server")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--db", default=None, help="Override read-only SQLite DB path")
    parser.add_argument("--snapshot", default=None, help="Override read-only exported snapshot JSON path")
    parser.add_argument("--host", default=None, help="Override bind IPv4 (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Override port (default 8766; 8765 forbidden)")
    parser.add_argument("--check-config", action="store_true")
    parser.add_argument("--allow-missing-db", action="store_true")
    parser.add_argument("--allow-disabled", action="store_true", help="Allow loopback testing even if config enabled=false")
    args = parser.parse_args(argv)

    cfg_path = Path(args.config)
    file_cfg = load_config_file(cfg_path)
    env = os.environ.copy()
    if args.db:
        env["ECNU_PUBLIC_DB"] = args.db
        env.pop("ECNU_PUBLIC_SNAPSHOT_PATH", None)
    if args.snapshot:
        env["ECNU_PUBLIC_SNAPSHOT_PATH"] = args.snapshot
    if args.host:
        env["ECNU_PUBLIC_HOST"] = args.host
    if args.port is not None:
        env["ECNU_PUBLIC_PORT"] = str(args.port)

    try:
        cfg = parse_public_bind_config(env=env, file_cfg=file_cfg)
    except ValueError as exc:
        print(f"[ERROR] Invalid public dashboard config: {exc}", file=sys.stderr)
        return 2

    if args.check_config:
        print(json.dumps({
            "enabled": cfg["enabled"],
            "host": cfg["host"],
            "port": cfg["port"],
            "is_loopback": cfg["is_loopback"],
            "mode": "loopback_only" if cfg["is_loopback"] else "campus_approved",
            "source": "snapshot" if cfg["snapshot_path"] else "db_readonly",
        }, ensure_ascii=False))
        return 0

    if file_cfg is not None and not cfg["enabled"] and not args.allow_disabled:
        print("[INFO] Public dashboard is disabled by config (enabled=false). Exiting cleanly.")
        return 0

    if not args.allow_missing_db:
        src = cfg["snapshot_path"] or cfg["db_path"]
        if src is None or not Path(src).is_file():
            print(f"[ERROR] Data source not found: {src}", file=sys.stderr)
            return 3

    try:
        httpd, _state = create_server(cfg)
    except OSError as exc:
        print(f"[ERROR] Failed to bind {cfg['host']}:{cfg['port']}: {exc}", file=sys.stderr)
        return 4

    # Self-check TCP listener
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(2.0)
        try:
            sock.connect((cfg["host"], httpd.server_address[1]))
        finally:
            sock.close()
    except OSError as exc:
        print(f"[ERROR] Listener self-check failed: {exc}", file=sys.stderr)
        httpd.server_close()
        return 4

    pid_file = cfg.get("pid_file")
    if pid_file:
        try:
            pf = Path(pid_file)
            pf.parent.mkdir(parents=True, exist_ok=True)
            pf.write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pass

    def _handle_term(_signum, _frame):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_term)
        except Exception:
            pass

    print(f"ECNU-Charger public dashboard OK: http://{cfg['host']}:{httpd.server_address[1]}/")
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        if pid_file:
            pf = Path(pid_file)
            try:
                if pf.is_file() and pf.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    pf.unlink()
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
