#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Atomic read-only exporter: Schema v5 SQLite -> sanitized public_status.json.

Allows optional air-gapped deployment where the public web server reads ONLY the
exported JSON file and has zero direct filesystem access to ecnu_charger.db.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Optional

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from public_status_schema import (  # noqa: E402
    DEFAULT_COLLECTION_INTERVAL_SECONDS,
    DEFAULT_STALE_TTL_SECONDS,
    DEFAULT_UI_REFRESH_SECONDS,
    build_public_status_from_db,
)


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        with tmp.open("w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def export_public_snapshot(
    db_path: Path,
    out_path: Path,
    collector_status_path: Optional[Path] = None,
    stale_ttl_seconds: int = DEFAULT_STALE_TTL_SECONDS,
) -> dict:
    payload = build_public_status_from_db(
        db_path,
        collector_status_path=collector_status_path,
        stale_ttl_seconds=stale_ttl_seconds,
        ui_refresh_seconds=DEFAULT_UI_REFRESH_SECONDS,
        collection_interval_seconds=DEFAULT_COLLECTION_INTERVAL_SECONDS,
    )
    atomic_write_json(out_path, payload)
    return payload


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Export sanitized public charging status JSON.")
    parser.add_argument("--db", default=str(ROOT / "data" / "ecnu_charger.db"))
    parser.add_argument("--out", default=str(ROOT / "data" / "public" / "public_status.json"))
    parser.add_argument("--collector-status", default=str(ROOT / "data" / "logs" / "r47_collector_status.json"))
    parser.add_argument("--stale-ttl", type=int, default=DEFAULT_STALE_TTL_SECONDS)
    args = parser.parse_args(argv)

    col_path = Path(args.collector_status) if args.collector_status else None
    payload = export_public_snapshot(
        Path(args.db), Path(args.out), collector_status_path=col_path, stale_ttl_seconds=args.stale_ttl
    )
    print(json.dumps({
        "ok": True,
        "schema_version": payload["schema_version"],
        "data_freshness": payload["data_freshness"],
        "total_devices": payload["summary"]["total_devices"],
        "confirmed_free": payload["summary"]["confirmed_free"],
        "out": str(Path(args.out)),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
