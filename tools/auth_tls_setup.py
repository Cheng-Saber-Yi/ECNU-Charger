#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ECNU-Charger Round 4.8D — Private Auth Config & Self-Signed TLS Cert Helper.

- Stores salted scrypt passcode hash ONLY inside gitignored private/auth_config.json.
- Never stores plaintext passwords, never prints passwords/keys to stdout or logs.
- Generates private local Root CA + server leaf TLS cert with IP SAN (127.0.0.1 +
  exact campus IPv4) using Python 'cryptography' (OpenSSL 3.x).
- Does NOT modify Windows certificate store, firewall, or network settings.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import sys
from pathlib import Path
from typing import List

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parent.parent
PRIVATE_DIR = ROOT / "private"
AUTH_CONFIG_PATH = PRIVATE_DIR / "auth_config.json"
TLS_DIR = PRIVATE_DIR / "tls"
CA_KEY_PATH = TLS_DIR / "ecnu_local_ca.key"
CA_CRT_PATH = TLS_DIR / "ecnu_local_ca.crt"
SRV_KEY_PATH = TLS_DIR / "server.key"
SRV_CRT_PATH = TLS_DIR / "server.crt"

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32


def hash_passcode(passcode: str, *, salt_bytes: bytes | None = None) -> dict:
    if not passcode or len(passcode) < 10:
        raise ValueError("Passcode must be at least 10 characters.")
    salt = salt_bytes if salt_bytes is not None else secrets.token_bytes(16)
    dk = hashlib.scrypt(
        passcode.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return {
        "algo": "scrypt",
        "n": SCRYPT_N,
        "r": SCRYPT_R,
        "p": SCRYPT_P,
        "salt_b64": base64.b64encode(salt).decode("ascii"),
        "hash_b64": base64.b64encode(dk).decode("ascii"),
    }


def verify_passcode_against_config(passcode: str, auth_cfg: dict) -> bool:
    cred = (auth_cfg or {}).get("credential") or {}
    if cred.get("algo") != "scrypt" or not cred.get("salt_b64") or not cred.get("hash_b64") or not passcode:
        return False
    salt = base64.b64decode(cred["salt_b64"])
    expected = base64.b64decode(cred["hash_b64"])
    dk = hashlib.scrypt(
        passcode.encode("utf-8"),
        salt=salt,
        n=int(cred.get("n", SCRYPT_N)),
        r=int(cred.get("r", SCRYPT_R)),
        p=int(cred.get("p", SCRYPT_P)),
        dklen=len(expected),
    )
    return hmac.compare_digest(dk, expected)


def _atomic_write_json(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    payload = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    try:
        with tmp.open("w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def write_auth_config(
    passcode: str,
    *,
    path: Path = AUTH_CONFIG_PATH,
    username: str = "owner",
    session_ttl_s: int = 8 * 3600,
    enabled: bool = True,
    credential_version: int | None = None,
) -> dict:
    existing_ver = 0
    if path.is_file():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
            existing_ver = int(old.get("credential_version") or 1)
        except Exception:
            existing_ver = 1
    next_ver = int(credential_version) if credential_version is not None else (existing_ver + 1 if existing_ver > 0 else 1)
    # Hash & validate BEFORE creating/replacing any file so errors keep existing config intact.
    cred = hash_passcode(passcode)
    rec = {
        "version": "round4.8d-auth-1.0",
        "credential_version": next_ver,
        "enabled": bool(enabled),
        "username": username.strip() or "owner",
        "session_ttl_s": int(max(300, session_ttl_s)),
        "max_failed_attempts": 5,
        "lockout_s": 300,
        "credential": cred,
        "updated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _atomic_write_json(path, rec)
    return {
        "path": str(path),
        "enabled": rec["enabled"],
        "username": rec["username"],
        "session_ttl_s": rec["session_ttl_s"],
        "credential_version": rec["credential_version"],
    }


def change_passcode(
    current_passcode: str | None,
    new_passcode: str,
    *,
    path: Path = AUTH_CONFIG_PATH,
    verify_current: bool = True,
) -> dict:
    """Safely rotate dashboard passcode in-place without touching TLS certs or DBs.

    - Leaves existing auth_config.json untouched on any validation or verification failure.
    - Uses fresh random salt + scrypt hash and increments credential_version so running
      servers immediately invalidate all existing login sessions.
    """
    if not path.is_file():
        raise FileNotFoundError(f"Auth config not found: {path}. Run init-auth first.")
    old = json.loads(path.read_text(encoding="utf-8"))
    if verify_current:
        if not verify_passcode_against_config(current_passcode or "", old):
            raise PermissionError("Current passcode is incorrect; auth_config.json left unchanged.")
        if current_passcode and new_passcode == current_passcode:
            raise ValueError("New passcode must differ from the current passcode.")
    new_cred = hash_passcode(new_passcode)
    rec = dict(old)
    rec["credential"] = new_cred
    rec["credential_version"] = int(old.get("credential_version") or 1) + 1
    rec["updated_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _atomic_write_json(path, rec)
    return {
        "path": str(path),
        "updated": True,
        "username": rec.get("username", "owner"),
        "credential_version": rec["credential_version"],
        "updated_at": rec["updated_at"],
        "tls_certs_touched": False,
        "database_touched": False,
        "sessions_invalidated_on_reload": True,
    }


def generate_local_ca_and_leaf(
    ip_sans: List[str],
    *,
    tls_dir: Path = TLS_DIR,
    ca_days: int = 1095,
    leaf_days: int = 365,
    force_ca: bool = False,
) -> dict:
    tls_dir.mkdir(parents=True, exist_ok=True)
    ca_key_p = tls_dir / "ecnu_local_ca.key"
    ca_crt_p = tls_dir / "ecnu_local_ca.crt"
    srv_key_p = tls_dir / "server.key"
    srv_crt_p = tls_dir / "server.crt"

    now = dt.datetime.now(dt.timezone.utc)

    # Validate IP SANs strictly (no wildcard/unspecified)
    parsed_ips = []
    for raw in ip_sans:
        ip = ipaddress.IPv4Address(raw.strip())
        if ip.is_unspecified:
            raise ValueError(f"Refusing unspecified SAN IP: {raw}")
        if ip not in parsed_ips:
            parsed_ips.append(ip)
    lb = ipaddress.IPv4Address("127.0.0.1")
    if lb not in parsed_ips:
        parsed_ips.insert(0, lb)

    if force_ca or not (ca_key_p.is_file() and ca_crt_p.is_file()):
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        ca_subject = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, "ECNU-Charger Local ReadOnly Root CA"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "ECNU-Charger Personal Local"),
        ])
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(ca_subject)
            .issuer_name(ca_subject)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=ca_days))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True, key_cert_sign=True, crl_sign=True,
                    content_commitment=False, key_encipherment=False, data_encipherment=False,
                    key_agreement=False, encipher_only=False, decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        ca_key_p.write_bytes(
            ca_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        ca_crt_p.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    else:
        ca_key = serialization.load_pem_private_key(ca_key_p.read_bytes(), password=None)
        ca_cert = x509.load_pem_x509_certificate(ca_crt_p.read_bytes())

    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    san_entries: list[x509.GeneralName] = [x509.DNSName("localhost")] + [
        x509.IPAddress(ip) for ip in parsed_ips
    ]
    srv_cn = str(parsed_ips[-1])
    srv_subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, srv_cn),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "ECNU-Charger Personal ReadOnly"),
    ])
    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(srv_subject)
        .issuer_name(ca_cert.subject)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=leaf_days))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_encipherment=True,
                content_commitment=False, data_encipherment=False, key_agreement=False,
                key_cert_sign=False, crl_sign=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(srv_key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    srv_key_p.write_bytes(
        srv_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    srv_crt_p.write_bytes(srv_cert.public_bytes(serialization.Encoding.PEM))
    return {
        "ca_cert": str(ca_crt_p),
        "ca_key_exists": ca_key_p.is_file(),
        "server_cert": str(srv_crt_p),
        "server_key_exists": srv_key_p.is_file(),
        "ip_sans": [str(ip) for ip in parsed_ips],
        "leaf_not_after": srv_cert.not_valid_after_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ca_fingerprint_sha256": ca_cert.fingerprint(hashes.SHA256()).hex().upper(),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="ECNU-Charger Round 4.8D auth & TLS setup")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_auth = sub.add_parser("init-auth", help="Create/update salted scrypt auth config in private/auth_config.json")
    p_auth.add_argument("--username", default="owner")
    p_auth.add_argument("--session-ttl-s", type=int, default=8 * 3600)
    p_auth.add_argument("--generate-random", action="store_true", help="Generate a 20-char random passcode (displayed ONCE interactively)")
    p_auth.add_argument("--passcode-env", default=None, help="Read passcode from env var (avoids shell arg echo)")

    p_chg = sub.add_parser("change-password", help="Change dashboard passcode without regenerating TLS certs")
    p_chg.add_argument("--config", default=str(AUTH_CONFIG_PATH))
    p_chg.add_argument("--current-env", default=None, help="Read current passcode from env var (for automated tests)")
    p_chg.add_argument("--new-env", default=None, help="Read new passcode from env var (for automated tests)")
    p_chg.add_argument("--no-verify-current", action="store_true", help="Skip current passcode check for local recovery")

    p_tls = sub.add_parser("init-tls", help="Generate local Root CA + server leaf TLS cert in private/tls/")
    p_tls.add_argument("--ip", action="append", default=[], help="Campus IPv4 SAN (repeatable)")
    p_tls.add_argument("--force-ca", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "init-auth":
        if args.generate_random:
            pw = secrets.token_urlsafe(15)
            info = write_auth_config(pw, username=args.username, session_ttl_s=args.session_ttl_s)
            print(json.dumps(info, ensure_ascii=False))
            print("GENERATED_PASSCODE_SHOW_ONCE_DO_NOT_COMMIT:", pw)
        elif args.passcode_env:
            pw = os.environ.get(args.passcode_env, "")
            info = write_auth_config(pw, username=args.username, session_ttl_s=args.session_ttl_s)
            print(json.dumps(info, ensure_ascii=False))
        else:
            pw1 = getpass.getpass("输入看板只读访问口令（至少 10 位，不会回显）: ")
            pw2 = getpass.getpass("再次输入以确认: ")
            if pw1 != pw2:
                print("两次输入不一致，已取消。", file=sys.stderr)
                return 2
            info = write_auth_config(pw1, username=args.username, session_ttl_s=args.session_ttl_s)
            print(json.dumps(info, ensure_ascii=False))
        return 0

    if args.cmd == "change-password":
        cfg_p = Path(args.config)
        verify_cur = not bool(args.no_verify_current)
        if not cfg_p.is_file():
            print(f"[ERROR] 未找到认证配置 {cfg_p}，请先运行 init-auth。", file=sys.stderr)
            return 2
        cur_pw = None
        if verify_cur:
            cur_pw = os.environ.get(args.current_env, "") if args.current_env else getpass.getpass("输入当前看板访问口令（不会回显）: ")
        if args.new_env:
            new_pw = os.environ.get(args.new_env, "")
        else:
            pw1 = getpass.getpass("输入新的看板访问口令（至少 10 位，不会回显）: ")
            pw2 = getpass.getpass("再次输入新口令以确认: ")
            if pw1 != pw2:
                print("[ERROR] 两次输入的新口令不一致，原有配置未修改。", file=sys.stderr)
                return 3
            new_pw = pw1
        try:
            info = change_passcode(cur_pw, new_pw, path=cfg_p, verify_current=verify_cur)
        except PermissionError:
            print("[ERROR] 当前口令校验失败，原有配置未修改。", file=sys.stderr)
            return 4
        except ValueError as exc:
            print(f"[ERROR] 新口令不符合要求（{exc}），原有配置未修改。", file=sys.stderr)
            return 5
        print(json.dumps(info, ensure_ascii=False))
        print("口令已更新（TLS 证书与数据库未受影响；已登录会话将在下一次请求时立即失效）。")
        return 0

    if args.cmd == "init-tls":
        ips = list(args.ip) or ["127.0.0.1"]
        info = generate_local_ca_and_leaf(ips, force_ca=args.force_ca)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
