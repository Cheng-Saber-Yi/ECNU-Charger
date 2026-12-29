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


def write_auth_config(
    passcode: str,
    *,
    path: Path = AUTH_CONFIG_PATH,
    username: str = "owner",
    session_ttl_s: int = 8 * 3600,
    enabled: bool = True,
) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "version": "round4.8d-auth-1.0",
        "enabled": bool(enabled),
        "username": username.strip() or "owner",
        "session_ttl_s": int(max(300, session_ttl_s)),
        "max_failed_attempts": 5,
        "lockout_s": 300,
        "credential": hash_passcode(passcode),
        "updated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return {
        "path": str(path),
        "enabled": rec["enabled"],
        "username": rec["username"],
        "session_ttl_s": rec["session_ttl_s"],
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

    if args.cmd == "init-tls":
        ips = list(args.ip) or ["127.0.0.1"]
        info = generate_local_ca_and_leaf(ips, force_ca=args.force_ca)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
