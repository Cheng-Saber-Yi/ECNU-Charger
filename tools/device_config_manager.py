#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Headless Device Configuration & Registry Generator (1..N user-owned devices).

Zero hardcoded 13-device assumptions. Supports add/update/delete/import (JSON/CSV),
strict validation (duplicate codes, malformed codes, missing fields, port bounds),
and honest capability tagging (only 10-port 麦希充/电精灵 front_view_right_to_left
are tagged as collector-verified).

Never uploads any device code anywhere; writes strictly to local gitignored paths.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MASTER_JSON = ROOT / "data" / "registry" / "device_identity_master.json"
DEFAULT_SOCKETS_JSON = ROOT / "data" / "registry" / "socket_identity_master.json"
DEFAULT_PRIVATE_CODES = ROOT / "private" / "device_codes.json"
DEFAULT_LOCAL_DEPLOY_CFG = ROOT / "private" / "local_deployment.json"

VERIFIED_BRANDS = frozenset({"麦希充", "电精灵"})
VALID_DIRECTIONS = frozenset({"front_view_right_to_left", "front_view_left_to_right"})
BANNED_PLACEHOLDER_PREFIXES = ("0000000000", "1234567890")
ALLOWED_MODES = frozenset({"demo", "private_live", "campus_shared"})


def _slug(text: str, prefix: str = "id") -> str:
    clean = re.sub(r"[^a-zA-Z0-9]+", "_", str(text or "")).strip("_").lower()
    if clean:
        return f"{prefix}_{clean[:24]}"
    digest = hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:8]
    return f"{prefix}_{digest}"


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def mask_code(code: Any) -> str:
    s = str(code or "").strip()
    if len(s) < 8:
        return "*" * len(s)
    return s[:4] + "******" + s[-4:]


def is_collection_verified(brand: str, port_count: int, qr_code: str, direction: str) -> bool:
    """Honest capability flag: ONLY 10-port 麦希充/电精灵 14-digit right-to-left are verified."""
    return (
        str(brand or "").strip() in VERIFIED_BRANDS
        and int(port_count) == 10
        and bool(re.fullmatch(r"\d{14}", str(qr_code or "").strip()))
        and str(direction or "") == "front_view_right_to_left"
    )


def validate_device_entry(entry: Dict[str, Any], *, allow_demo_codes: bool = False) -> Tuple[bool, List[str], Dict[str, Any]]:
    """Validate and normalize one device dict. Returns (ok, errors, normalized)."""
    errors: List[str] = []
    area_name = str(entry.get("area_name") or entry.get("area") or "").strip()
    group_label = str(entry.get("group_label") or entry.get("shelter") or entry.get("group") or "").strip()
    display_name = str(entry.get("display_name") or entry.get("device_name") or "").strip()
    brand = str(entry.get("brand") or "").strip()
    model = str(entry.get("model") or "").strip()
    qr_code = str(entry.get("qr_code") or "").strip()
    direction = str(entry.get("physical_direction") or "front_view_right_to_left").strip()

    if not area_name:
        errors.append("所属区域不能为空。")
    if not group_label:
        errors.append("所属车棚/分组不能为空。")
    if not display_name:
        errors.append("设备展示名称不能为空。")
    if not brand:
        errors.append("品牌不能为空。")

    try:
        port_count = int(entry.get("port_count", 10))
        if isinstance(entry.get("port_count"), bool) or port_count < 1 or port_count > 100:
            raise ValueError("out_of_range")
    except (TypeError, ValueError):
        port_count = 10
        errors.append("插口数量必须为 1–100 的整数。")

    if direction not in VALID_DIRECTIONS:
        errors.append("插口编号方向仅支持 front_view_right_to_left 或 front_view_left_to_right。")

    if not qr_code:
        errors.append("真实设备编码不能为空。")
    elif not re.fullmatch(r"\d{12,16}", qr_code):
        errors.append("设备编码必须为 12–16 位纯数字（与采集校验器一致；已验证麦希充/电精灵要求 14 位数字）。")
    else:
        if len(set(qr_code)) == 1 or any(qr_code.startswith(pfx) for pfx in BANNED_PLACEHOLDER_PREFIXES):
            errors.append("禁止使用明显占位/重复单数字假编码（0000.../1234.../同数字）。")
        if (not allow_demo_codes) and qr_code.startswith("9999"):
            errors.append("禁止将 9999... 演示占位编码作为真实设备编码保存。")
        if brand in VERIFIED_BRANDS and not re.fullmatch(r"\d{14}", qr_code):
            errors.append(f"品牌「{brand}」已验证的「输入编码充电」编码通常为 14 位纯数字，当前为 {len(qr_code)} 位。")

    order_raw = entry.get("physical_order_from_left")
    order_left: Optional[int] = None
    if order_raw not in (None, ""):
        try:
            order_left = int(order_raw)
            if order_left < 1:
                raise ValueError("non_positive")
        except (TypeError, ValueError):
            errors.append("物理排列顺序必须为正整数或留空。")

    intra_raw = entry.get("intra_group_order")
    intra_order: Optional[int] = None
    if intra_raw not in (None, ""):
        try:
            intra_order = int(intra_raw)
            if intra_order < 1:
                raise ValueError("non_positive")
        except (TypeError, ValueError):
            errors.append("组内顺序必须为正整数或留空。")

    did = str(entry.get("device_id") or "").strip() or _slug(f"{area_name}_{display_name}", "DEV").upper()
    cid = str(entry.get("legacy_controller_id") or "").strip() or did
    area_id = str(entry.get("area_id") or "").strip() or _slug(area_name, "area")
    group_id = str(entry.get("spatial_group_id") or "").strip() or _slug(f"{area_name}_{group_label}", "GRP").upper()
    verified = is_collection_verified(brand, port_count, qr_code, direction)

    norm = {
        "device_id": did,
        "legacy_controller_id": cid,
        "device_name": display_name,
        "area_id": area_id,
        "area_name": area_name,
        "building": area_name,
        "spatial_group_id": group_id,
        "group_label": group_label,
        "brand": brand,
        "manufacturer": str(entry.get("manufacturer") or brand).strip(),
        "model": model or ("STD-10" if port_count == 10 else f"CUSTOM-{port_count}"),
        "qr_code": qr_code,
        "port_count": port_count,
        "physical_direction": direction,
        "physical_order_from_left": order_left,
        "physical_order_from_right": None,
        "intra_group_order": intra_order,
        "intra_group_direction": (
            direction if order_left is not None else "UNSPECIFIED_DO_NOT_INFER"
        ),
        "collection_capability_verified": verified,
        "capability_note": (
            "已验证采集能力（麦希充/电精灵 10口 14位码）"
            if verified
            else "实验性/未验证采集（仅建档与界面支持，不宣称自动采集已验证）"
        ),
    }
    return len(errors) == 0, errors, norm


def validate_device_list(
    entries: List[Dict[str, Any]], *, allow_demo_codes: bool = False
) -> Tuple[bool, List[str], List[Dict[str, Any]]]:
    """Validate full list of 1..N devices including cross-device uniqueness checks."""
    if not entries:
        return False, ["请至少配置 1 台充电桩设备。"], []
    all_errors: List[str] = []
    normalized: List[Dict[str, Any]] = []
    seen_codes: Dict[str, str] = {}
    seen_names: Dict[str, str] = {}
    seen_ids: Dict[str, str] = {}

    for idx, raw in enumerate(entries, 1):
        ok, errs, norm = validate_device_entry(raw, allow_demo_codes=allow_demo_codes)
        prefix = f"第 {idx} 台设备（{norm['device_name'] or '未命名'}）"
        for e in errs:
            all_errors.append(f"{prefix}：{e}")
        # Assign deterministic fallback unique device_id if auto-slug collided
        if norm["device_id"] in seen_ids:
            norm["device_id"] = f"{norm['device_id']}_{idx:02d}"
            norm["legacy_controller_id"] = norm["device_id"]
        seen_ids[norm["device_id"]] = norm["device_name"]

        code = norm["qr_code"]
        if code:
            if code in seen_codes:
                all_errors.append(f"{prefix}：设备编码与「{seen_codes[code]}」重复。")
            else:
                seen_codes[code] = norm["device_name"] or f"#{idx}"
        nm = norm["device_name"]
        if nm:
            if nm in seen_names:
                all_errors.append(f"{prefix}：设备展示名称与「{seen_names[nm]}」重复。")
            else:
                seen_names[nm] = f"#{idx}"
        normalized.append(norm)

    # Compute intra_group_order & physical_order_from_right cleanly per group
    by_grp: Dict[str, List[Dict[str, Any]]] = {}
    for d in normalized:
        by_grp.setdefault(d["spatial_group_id"], []).append(d)
    for _gid, glist in by_grp.items():
        if all(x["physical_order_from_left"] is not None for x in glist):
            glist.sort(key=lambda x: int(x["physical_order_from_left"]))
            n = len(glist)
            for i, x in enumerate(glist, 1):
                x["physical_order_from_left"] = i
                x["physical_order_from_right"] = n - i + 1
                x["intra_group_order"] = i
                x["intra_group_direction"] = x["physical_direction"]
        else:
            for i, x in enumerate(glist, 1):
                if x["intra_group_order"] is None:
                    x["intra_group_order"] = i
                x["intra_group_direction"] = "UNSPECIFIED_DO_NOT_INFER"

    return len(all_errors) == 0, all_errors, normalized


def build_registry_documents(
    normalized_devices: List[Dict[str, Any]],
    *,
    campus_name: str = "我的校区",
    deprecated_codes: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, str]]:
    """Build device_identity_master.json, socket_identity_master.json, and device_codes.json."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    groups_map: Dict[str, Dict[str, Any]] = {}
    sockets: List[Dict[str, Any]] = []
    codes_map: Dict[str, str] = {}

    for d in normalized_devices:
        gid = d["spatial_group_id"]
        if gid not in groups_map:
            groups_map[gid] = {
                "group_id": gid,
                "area_id": d["area_id"],
                "area_name": d["area_name"],
                "group_label": d["group_label"],
                "brand": d["brand"],
                "intra_group_direction": d["intra_group_direction"],
                "ordered_device_ids": [],
                "ordered_device_names": [],
            }
        groups_map[gid]["ordered_device_ids"].append(d["device_id"])
        groups_map[gid]["ordered_device_names"].append(d["device_name"])
        codes_map[d["legacy_controller_id"]] = d["qr_code"]

        pc = int(d["port_count"])
        pdir = d["physical_direction"]
        for pno in range(1, pc + 1):
            if pdir == "front_view_right_to_left":
                pos_r, pos_l = pno, pc - pno + 1
            else:
                pos_l, pos_r = pno, pc - pno + 1
            sockets.append({
                "socket_id": f"{d['device_id']}-S{pno:02d}",
                "device_id": d["device_id"],
                "controller_id": d["legacy_controller_id"],
                "socket_number": pno,
                "physical_direction": pdir,
                "physical_order_from_right": pos_r,
                "physical_order_from_left": pos_l,
                "panel_position": f"slot-{pno:02d}",
            })

    master_doc = {
        "schema_version": "user-registry-v1.2",
        "generated_at": ts,
        "campus_name": campus_name,
        "is_demo_synthetic": False,
        "privacy_notice": "LOCAL ONLY — gitignored; NEVER upload real device codes to GitHub or any remote server.",
        "device_count": len(normalized_devices),
        "total_sockets": len(sockets),
        "spatial_groups": list(groups_map.values()),
        "devices": normalized_devices,
        "deprecated_or_superseded_codes": deprecated_codes or [],
    }
    sockets_doc = {
        "schema_version": "user-socket-registry-v1.2",
        "generated_at": ts,
        "socket_count": len(sockets),
        "sockets": sockets,
    }
    return master_doc, sockets_doc, codes_map


def save_user_registry(
    entries: List[Dict[str, Any]],
    *,
    root: Path = ROOT,
    campus_name: str = "我的校区",
    allow_demo_codes: bool = False,
) -> Dict[str, Any]:
    ok, errs, norm = validate_device_list(entries, allow_demo_codes=allow_demo_codes)
    if not ok:
        raise ValueError("设备配置校验失败：\n- " + "\n- ".join(errs))

    master_doc, sockets_doc, codes_map = build_registry_documents(norm, campus_name=campus_name)
    master_path = root / "data" / "registry" / "device_identity_master.json"
    sockets_path = root / "data" / "registry" / "socket_identity_master.json"
    codes_path = root / "private" / "device_codes.json"
    _atomic_write_json(master_path, master_doc)
    _atomic_write_json(sockets_path, sockets_doc)
    _atomic_write_json(codes_path, codes_map)
    return {
        "ok": True,
        "device_count": len(norm),
        "total_sockets": sockets_doc["socket_count"],
        "verified_devices": sum(1 for d in norm if d["collection_capability_verified"]),
        "experimental_devices": sum(1 for d in norm if not d["collection_capability_verified"]),
        "master_path": str(master_path),
        "sockets_path": str(sockets_path),
        "private_codes_path": str(codes_path),
    }


def load_user_devices(root: Path = ROOT) -> List[Dict[str, Any]]:
    master_path = root / "data" / "registry" / "device_identity_master.json"
    if not master_path.is_file():
        return []
    doc = json.loads(master_path.read_text(encoding="utf-8"))
    return list(doc.get("devices") or [])


def import_devices_from_file(path: Path) -> List[Dict[str, Any]]:
    """Import device entries from JSON or UTF-8 CSV file."""
    if not path.is_file():
        raise FileNotFoundError(str(path))
    if path.suffix.lower() == ".json":
        doc = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(doc, list):
            return doc
        if isinstance(doc, dict) and isinstance(doc.get("devices"), list):
            return doc["devices"]
        raise ValueError("JSON 文件必须为设备数组，或包含 'devices' 数组的对象。")
    if path.suffix.lower() == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            return [dict(row) for row in reader]
    raise ValueError("仅支持导入 .json 或 .csv 文件。")


def save_local_deployment_config(cfg: Dict[str, Any], root: Path = ROOT) -> Path:
    mode = str(cfg.get("mode") or "demo")
    if mode not in ALLOWED_MODES:
        raise ValueError(f"Unsupported mode: {mode}")
    path = root / "private" / "local_deployment.json"
    clean = {
        "schema_version": "1.2",
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": mode,
        "campus_name": str(cfg.get("campus_name") or "我的校区"),
        "db_path": str(cfg.get("db_path") or ("data/demo_ecnu_charger.db" if mode == "demo" else "data/ecnu_charger.db")),
        "private_port": int(cfg.get("private_port") or 8765),
        "private_remote_enabled": bool(cfg.get("private_remote_enabled", False)),
        "public_port": int(cfg.get("public_port") or 8766),
        "public_enabled": bool(cfg.get("public_enabled", False)),
        "expected_ssid": str(cfg.get("expected_ssid") or ""),
        "last_bound_ipv4": str(cfg.get("last_bound_ipv4") or ""),
        "privacy_notice": "LOCAL ONLY — never upload to GitHub.",
    }
    _atomic_write_json(path, clean)
    return path


def load_local_deployment_config(root: Path = ROOT) -> Dict[str, Any]:
    path = root / "private" / "local_deployment.json"
    if not path.is_file():
        return {
            "mode": "demo",
            "campus_name": "我的校区",
            "db_path": "data/demo_ecnu_charger.db",
            "private_port": 8765,
            "private_remote_enabled": False,
            "public_port": 8766,
            "public_enabled": False,
            "expected_ssid": "",
            "last_bound_ipv4": "",
        }
    return json.loads(path.read_text(encoding="utf-8"))
