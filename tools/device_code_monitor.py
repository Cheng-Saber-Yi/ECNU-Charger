#!/usr/bin/env python3
"""ECNU-Charger Round 3.3 · 设备编号直达只读采集器

核心设计原则（严格安全与诚实边界）:
1. 地图定位不再是正常监测的必要前置条件；以注册表设备白名单为依据。
2. 仅支持「只读打开设备详情/选口页」→「核验设备名称与编号」→「提取逐口状态」。
3. 严禁自动选择插座、严禁启动/停止充电、严禁支付、严禁修改设备设置。
4. 「输入编码充电」入口在未完成人工确认其不会直接触发充电前，
   默认禁用（entry_mode_verified=False，fail-closed）。
5. 界面显示「占用」时，标准化状态保留 OCCUPIED（绝不直接推断为正在充电）。
   完整枚举: FREE / OCCUPIED / FAULT / UNKNOWN。
6. 支持可变插座容量（如 10 口、16 口）；不可识别端口标记 UNKNOWN，绝不猜测。
7. 拒绝 UIA 壳页面（如 9 节点）、编号重复、格式错误、设备不存在、身份不匹配、
   重复/缓存快照（SHA-256 相同且无新采集证据）。
8. 单台设备失败不影响其他设备；数据库写入使用独立测试库 + BEGIN IMMEDIATE 原子事务，
   严格拒绝受保护正式数据库。
9. UIA 为主数据源，OCR 仅做辅助核对，绝不覆盖可靠的 UIA 结果。
"""
import hashlib
import json
import os
import re
import sqlite3
import sys
import uuid
from datetime import datetime, timezone

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

MODULE_VERSION = "round3.4-1.0"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_REGISTRY_JSON = os.path.join(ROOT, "device_code_registry.json")
DEFAULT_PRIVATE_CODES = os.path.join(ROOT, "private", "device_codes.json")
DEFAULT_MIN_COMPLETE_NODES = 20

# 受保护数据库（严禁本模块直接写入，必须经 approval_guard.authorize_and_execute_formal_write）
PROTECTED_DB_NAMES = frozenset({
    "ecnu_charger.db",
    "visual_monitor_test.db",
    "mock_history.db",
    "monitor_test.db",
})

# 新鲜度诚实分类（严禁仅凭截图 SHA-256 或 UIA 文本变化宣称服务端更新）
FRESH_NOT_VERIFIED = "NOT_VERIFIED"
FRESH_CACHED_DUPLICATE = "CACHED_DUPLICATE"
FRESH_PAGE_RELOADED_UNVERIFIED = "PAGE_RELOADED_UNVERIFIED"
FRESH_SERVER_UPDATE_VERIFIED = "SERVER_UPDATE_VERIFIED"

# 插座标准化状态枚举（「占用」保留 OCCUPIED，不推断为正在充电）
PORT_FREE = "FREE"
PORT_OCCUPIED = "OCCUPIED"
PORT_FAULT = "FAULT"
PORT_UNKNOWN = "UNKNOWN"

LABEL_TO_PORT_STATUS = {
    "空闲": PORT_FREE,
    "可用": PORT_FREE,
    "占用": PORT_OCCUPIED,
    "使用中": PORT_OCCUPIED,
    "充电中": PORT_OCCUPIED,
    "故障": PORT_FAULT,
    "离线": PORT_FAULT,
    "停用": PORT_FAULT,
    "维修": PORT_FAULT,
    "异常": PORT_FAULT,
}

# 禁止触碰的业务操作关键词（导航层安全校验）
FORBIDDEN_ACTION_KEYWORDS = (
    "立即充电", "启动充电", "开始充电", "停止充电", "断电",
    "支付", "付款", "充值", "结算", "确认", "订单", "自定义金额",
    "￥1元", "￥2元", "￥3元",
)

_CODE_RE = re.compile(r"^\d{12,16}$")
_PORT_NUM_RE = re.compile(r"^(0[1-9]|[1-9]\d)$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS dcm_runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    status TEXT NOT NULL,
    total_attempted INTEGER NOT NULL DEFAULT 0,
    succeeded INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    entry_mode TEXT NOT NULL,
    safety_controls_triggered INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS dcm_device_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES dcm_runs(run_id),
    device_id TEXT NOT NULL,
    device_name TEXT NOT NULL,
    device_code_masked TEXT NOT NULL,
    status TEXT NOT NULL,
    capacity_expected INTEGER,
    detected_ports INTEGER NOT NULL DEFAULT 0,
    free_count INTEGER NOT NULL DEFAULT 0,
    occupied_count INTEGER NOT NULL DEFAULT 0,
    fault_count INTEGER NOT NULL DEFAULT 0,
    unknown_count INTEGER NOT NULL DEFAULT 0,
    raw_sha256 TEXT,
    target_ports_canonical_sha256 TEXT,
    screenshot_sha256 TEXT,
    page_reloaded INTEGER NOT NULL DEFAULT 0,
    freshness_status TEXT NOT NULL DEFAULT 'NOT_VERIFIED',
    server_updated_at TEXT,
    approval_request_id TEXT,
    is_duplicate_frame INTEGER NOT NULL DEFAULT 0,
    captured_at TEXT NOT NULL,
    evidence_dir TEXT,
    error_detail TEXT,
    dedup_key TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS dcm_port_states (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id TEXT NOT NULL REFERENCES dcm_device_snapshots(snapshot_id),
    port_no INTEGER NOT NULL,
    port_label TEXT NOT NULL,
    raw_label TEXT,
    status TEXT NOT NULL CHECK (status IN ('FREE','OCCUPIED','FAULT','UNKNOWN')),
    source TEXT NOT NULL DEFAULT 'uia',
    ocr_check_status TEXT,
    UNIQUE (snapshot_id, port_no)
);
"""


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


DEFAULT_MASTER_IDENTITY_JSON = os.path.join(
    ROOT, "data", "registry", "device_identity_master.json"
)
# Irreversible SHA-256 fallback digests for the two banned 15-digit historical error codes
# (no plaintext banned codes hardcoded in Python source; also loaded dynamically from master JSON).
_FALLBACK_DEPRECATED_CODE_SHA256 = {
    "25B36531E3CCCE9110A3DA16205C66291BE936AE16C425D9504DFB6D01FBA702": "DEPRECATED_HISTORICAL_ERROR",
    "04A36DB8F2A4AABA7F8243162C00897F88648303491CCA6F675517AB8412DDF0": "SUPERSEDED_USER_TYPO",
}


def mask_code(code):
    """脱敏显示设备编号（前 4 位 + *号 + 后 4 位；14 位用 6 个星号，15 位用 7 个星号）。"""
    s = str(code or "").strip()
    if len(s) < 10:
        return "INVALID"
    stars = "*" * max(6, len(s) - 8)
    return s[:4] + stars + s[-4:]


def load_deprecated_qr_code_hashes(master_json_path=DEFAULT_MASTER_IDENTITY_JSON):
    """加载历史错误/作废二维码的 SHA-256 黑名单（与 Schema v5 deprecated_device_codes 保持一致）。"""
    hashes = dict(_FALLBACK_DEPRECATED_CODE_SHA256)
    if master_json_path and os.path.isfile(master_json_path):
        try:
            with open(master_json_path, "r", encoding="utf-8") as f:
                master = json.load(f)
            for err_code, meta in (master.get("deprecated_historical_error_codes") or {}).items():
                dig = hashlib.sha256(str(err_code).strip().encode("utf-8")).hexdigest().upper()
                hashes[dig] = str((meta or {}).get("status") or "DEPRECATED_HISTORICAL_ERROR")
        except (OSError, json.JSONDecodeError):
            pass
    return hashes


def is_deprecated_device_code(code, master_json_path=DEFAULT_MASTER_IDENTITY_JSON):
    """检查编号是否命中历史错误二维码黑名单（全程脱敏，绝不返回/打印完整编号）。"""
    if not isinstance(code, str):
        return False, ""
    cleaned = code.strip()
    if not cleaned:
        return False, ""
    dig = hashlib.sha256(cleaned.encode("utf-8")).hexdigest().upper()
    banned = load_deprecated_qr_code_hashes(master_json_path=master_json_path)
    if dig in banned:
        return True, banned[dig]
    return False, ""


def validate_device_code_format(code, master_json_path=DEFAULT_MASTER_IDENTITY_JSON):
    """校验设备编号格式与黑名单（12-16 位纯数字 + 拒绝历史错误/作废二维码，全程脱敏）。"""
    if not isinstance(code, str):
        return False, f"device_code_not_str:{type(code).__name__}"
    cleaned = code.strip()
    if cleaned != code:
        return False, "device_code_has_whitespace"
    if not _CODE_RE.fullmatch(cleaned):
        return False, f"device_code_invalid_format:{mask_code(cleaned)}"
    is_dep, dep_status = is_deprecated_device_code(cleaned, master_json_path=master_json_path)
    if is_dep:
        return False, f"deprecated_historical_error_code:{mask_code(cleaned)}:{dep_status}"
    return True, ""


def is_protected_db(db_path):
    base = os.path.basename(os.path.normcase(os.path.realpath(str(db_path))))
    return base in PROTECTED_DB_NAMES


def init_isolated_db(db_path):
    """初始化独立测试库（拒绝任何受保护正式数据库）。"""
    if is_protected_db(db_path):
        raise ValueError(f"device_code_monitor 拒绝写入受保护数据库: {db_path}")
    d = os.path.dirname(os.path.abspath(db_path))
    if d:
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    # 幂等迁移旧 Round 3.3 隔离库新增列
    snap_cols = {r[1] for r in conn.execute("PRAGMA table_info(dcm_device_snapshots)")}
    for col, decl in (
        ("target_ports_canonical_sha256", "TEXT"),
        ("screenshot_sha256", "TEXT"),
        ("page_reloaded", "INTEGER NOT NULL DEFAULT 0"),
        ("freshness_status", "TEXT NOT NULL DEFAULT 'NOT_VERIFIED'"),
        ("server_updated_at", "TEXT"),
        ("approval_request_id", "TEXT"),
    ):
        if snap_cols and col not in snap_cols:
            conn.execute(f"ALTER TABLE dcm_device_snapshots ADD COLUMN {col} {decl}")
    import approval_guard
    approval_guard.ensure_approval_tables(conn)
    conn.commit()
    return conn


def load_whitelist(registry_path=DEFAULT_REGISTRY_JSON,
                   private_codes_path=DEFAULT_PRIVATE_CODES):
    """加载 13 台目标设备白名单并与本地私有编号合并。

    严格校验：
    - 拒绝重复 device_code（同一编号被两台设备绑定则标冲突并报错）
    - 拒绝 DUPLICATE_SUSPECT 状态的设备编号进入自动采集
    - 缺失编号或未验证设备明确保留 MISSING 状态（不猜测、不填补）
    """
    with open(registry_path, "r", encoding="utf-8") as f:
        reg = json.load(f)

    priv_codes = {}
    if private_codes_path and os.path.exists(private_codes_path):
        with open(private_codes_path, "r", encoding="utf-8") as f:
            priv_codes = json.load(f)

    entries = []
    seen_codes = {}
    duplicate_errors = []

    for d in reg.get("devices", []):
        pk = d.get("private_code_key")
        full_code = d.get("device_code") or (priv_codes.get(pk) if pk else None)
        vstatus = d.get("verification_status", "MISSING")
        entry = {
            "device_id": d["device_id"],
            "community": d.get("community"),
            "device_name": d["device_name"],
            "device_code": full_code,
            "device_code_masked": mask_code(full_code) if full_code else None,
            "location": d.get("location"),
            "area": d.get("area"),
            "shelter": d.get("shelter"),
            "capacity": d.get("capacity"),
            "verification_status": vstatus,
        }
        if full_code is not None:
            ok, reason = validate_device_code_format(full_code)
            if not ok:
                entry["format_error"] = reason
            elif full_code in seen_codes:
                duplicate_errors.append(
                    f"duplicate_code:{mask_code(full_code)} "
                    f"({seen_codes[full_code]} vs {entry['device_id']})"
                )
            else:
                seen_codes[full_code] = entry["device_id"]
        entries.append(entry)

    if duplicate_errors:
        raise ValueError("; ".join(duplicate_errors))
    return entries


VALID_PORT_STATUSES = (PORT_FREE, PORT_OCCUPIED, PORT_FAULT, PORT_UNKNOWN)


def _normalize_port_label(raw_key, fallback_no=None):
    """规范化插座编号为两位零填充字符串（如 1/'1'/'01' → '01'），拒绝 0/00 及非法空值。"""
    val = raw_key if raw_key not in (None, "") else fallback_no
    if isinstance(val, bool) or val is None:
        raise ValueError(f"invalid_port_label:{val!r}")
    s = str(val).strip()
    if not s:
        raise ValueError("empty_port_label")
    if s.isdigit():
        num = int(s)
        if num <= 0:
            raise ValueError(f"invalid_port_number_zero:{val!r}")
        return f"{num:02d}"
    return s


def _normalize_raw_label(raw_label):
    if raw_label is None:
        return ""
    s = str(raw_label).replace("\u00a0", " ")
    return re.sub(r"\s+", " ", s).strip()


def normalize_port_records(ports):
    """提取目标设备逐口核心字段并按插座编号确定性排序。

    仅保留: port_label, raw_label, status。
    严格排除: 时间戳、窗口句柄、PID、控件坐标/rect、背景卡片及一切额外动态字段。
    """
    items = []
    if isinstance(ports, dict):
        for k, v in ports.items():
            if isinstance(v, dict):
                raw_pl = v.get("port_label")
                label = _normalize_port_label(raw_pl if raw_pl not in (None, "") else k, fallback_no=v.get("port_no"))
                raw_label = _normalize_raw_label(v.get("raw_label"))
                status_val = v.get("status")
            else:
                label = _normalize_port_label(k)
                raw_label = ""
                status_val = v
            st = str(status_val or "").strip().upper()
            if st not in VALID_PORT_STATUSES:
                raise ValueError(f"unsupported_port_status:{status_val!r}")
            items.append({"port_label": label, "raw_label": raw_label, "status": st})
    elif isinstance(ports, (list, tuple)):
        for entry in ports:
            if not isinstance(entry, dict):
                raise ValueError(f"invalid_port_entry:{type(entry).__name__}")
            label = _normalize_port_label(entry.get("port_label"), fallback_no=entry.get("port_no"))
            raw_label = _normalize_raw_label(entry.get("raw_label"))
            status_val = entry.get("status")
            st = str(status_val or "").strip().upper()
            if st not in VALID_PORT_STATUSES:
                raise ValueError(f"unsupported_port_status:{status_val!r}")
            items.append({"port_label": label, "raw_label": raw_label, "status": st})
    else:
        raise ValueError(f"unsupported_ports_container:{type(ports).__name__}")

    seen = set()
    for it in items:
        if it["port_label"] in seen:
            raise ValueError(f"duplicate_port_label:{it['port_label']}")
        seen.add(it["port_label"])

    items.sort(key=lambda x: (0, int(x["port_label"]), x["port_label"]) if x["port_label"].isdigit() else (1, 0, x["port_label"]))
    return items


def compute_target_ports_canonical_sha256(device_id, ports, device_name=""):
    """计算目标设备规范化逐口状态 SHA-256（schema: ecnu-target-ports-canonical-v1）。

    仅纳入目标设备身份（device_id、device_name）、插座编号（port_label）、
    原始状态标签（raw_label）与规范化状态（status）；排序规范化使节点顺序不影响结果，
    并完全隔离 captured_at、hwnd、控件坐标及背景卡片等易变信息。
    """
    if not isinstance(device_id, str) or not device_id.strip():
        raise ValueError(f"invalid_device_id:{device_id!r}")
    payload = {
        "schema": "ecnu-target-ports-canonical-v1",
        "device_id": device_id.strip(),
        "device_name": str(device_name or "").strip(),
        "ports": normalize_port_records(ports),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def classify_direct_freshness(prev_uia_sha, curr_uia_sha,
                                prev_shot_sha=None, curr_shot_sha=None,
                                prev_canonical_sha=None, curr_canonical_sha=None,
                                page_reloaded=False,
                                independent_server_evidence=None,
                                device_state_changed=False):
    """严格区分五类新鲜度维度（绝不仅凭截图 SHA-256 宣称服务端更新）:

    1. UIA 相同（prev_uia_sha == curr_uia_sha） → CACHED_DUPLICATE
    2. 截图变化但 UIA 未变 → 仍为 CACHED_DUPLICATE（截图变化≠数据刷新）
    3. 存在独立非 UIA 证据证实服务端更新 + 设备状态变化 → SERVER_UPDATE_VERIFIED
    4. 仅页面重新加载但无独立服务端证据 → PAGE_RELOADED_UNVERIFIED
    5. 其余一切无法证实服务端更新的情况 → NOT_VERIFIED

    附加输出（Round 4.0）: canonical_same 与 canonical_ports_changed，
    用于隔离 raw_sha256 中 captured_at 与背景卡片等无关变动。
    """
    screenshot_same = (
        prev_shot_sha is not None and curr_shot_sha is not None
        and prev_shot_sha == curr_shot_sha
    )
    uia_same = (prev_uia_sha is not None and prev_uia_sha == curr_uia_sha)
    has_canonical = (prev_canonical_sha is not None and curr_canonical_sha is not None)
    canonical_same = (prev_canonical_sha == curr_canonical_sha) if has_canonical else None
    canonical_ports_changed = (prev_canonical_sha != curr_canonical_sha) if has_canonical else None

    if uia_same:
        return {
            "freshness_status": FRESH_CACHED_DUPLICATE,
            "freshness_verified": False,
            "uia_same": True,
            "screenshot_same": screenshot_same,
            "canonical_same": canonical_same,
            "canonical_ports_changed": canonical_ports_changed,
            "page_reloaded": bool(page_reloaded),
            "device_state_changed": False,
            "server_updated_at": None,
            "reason": "uia_content_identical_to_previous_frame",
        }

    if (
        isinstance(independent_server_evidence, dict)
        and independent_server_evidence.get("source")
        and independent_server_evidence.get("source") not in ("uia", "screenshot")
        and independent_server_evidence.get("timestamp")
        and device_state_changed
    ):
        return {
            "freshness_status": FRESH_SERVER_UPDATE_VERIFIED,
            "freshness_verified": True,
            "uia_same": False,
            "screenshot_same": screenshot_same,
            "canonical_same": canonical_same,
            "canonical_ports_changed": canonical_ports_changed,
            "page_reloaded": bool(page_reloaded),
            "device_state_changed": True,
            "server_updated_at": independent_server_evidence["timestamp"],
            "reason": "verified_by_independent_non_uia_evidence",
        }

    if page_reloaded:
        return {
            "freshness_status": FRESH_PAGE_RELOADED_UNVERIFIED,
            "freshness_verified": False,
            "uia_same": False,
            "screenshot_same": screenshot_same,
            "canonical_same": canonical_same,
            "canonical_ports_changed": canonical_ports_changed,
            "page_reloaded": True,
            "device_state_changed": bool(device_state_changed),
            "server_updated_at": None,
            "reason": "page_reloaded_without_independent_server_evidence",
        }

    return {
        "freshness_status": FRESH_NOT_VERIFIED,
        "freshness_verified": False,
        "uia_same": False,
        "screenshot_same": screenshot_same,
        "canonical_same": canonical_same,
        "canonical_ports_changed": canonical_ports_changed,
        "page_reloaded": False,
        "device_state_changed": bool(device_state_changed),
        "server_updated_at": None,
        "reason": "server_freshness_not_verified",
    }


def check_whitelist_integrity(entries):
    """校验传入的设备条目列表是否存在重复编号、格式错误或缺失。"""
    seen = {}
    issues = []
    for e in entries:
        code = e.get("device_code")
        did = e.get("device_id") or e.get("device_name")
        if code is None:
            issues.append(f"missing_code:{did}")
            continue
        ok, reason = validate_device_code_format(code)
        if not ok:
            issues.append(f"{did}:{reason}")
            continue
        if code in seen:
            issues.append(f"duplicate_code:{mask_code(code)}({seen[code]},{did})")
        else:
            seen[code] = did
    return len(issues) == 0, issues


def parse_port_page_nodes(nodes, expected_device_name, expected_device_code,
                          expected_capacity=None,
                          min_nodes=DEFAULT_MIN_COMPLETE_NODES):
    """只读解析单台设备选口页 UIA 节点（支持可变容量，如 10 口 / 16 口）。

    规则:
    - 节点数 < min_nodes（如 9 节点壳页面）返回 status="INCOMPLETE_SHELL"，绝不误判。
    - 检测到「设备不存在」「二维码无效」「未找到设备」等文本返回 DEVICE_NOT_FOUND。
    - 严格核验返回设备名称与 12-16 位编号均与期望一致，否则 IDENTITY_MISMATCH。
    - 界面显示「占用」映射为 OCCUPIED（不得断言为正在充电）。
    - 不可识别/缺失状态或缺失编号的端口一律标记 UNKNOWN（绝不猜测）。
    """
    if not nodes or len(nodes) < min_nodes:
        return {
            "status": "INCOMPLETE_SHELL",
            "data_valid": False,
            "device_name": None,
            "device_code": None,
            "ports": {},
            "capacity_detected": 0,
            "issues": [f"shell_page_or_insufficient_nodes({len(nodes or [])}<{min_nodes})"],
        }

    names = [str(n.get("name") or "").strip() for n in nodes]

    # 检测设备不存在错误提示
    not_found_kws = ("设备不存在", "未找到设备", "编码无效", "二维码无效", "编号错误")
    for text in names:
        if any(kw in text for kw in not_found_kws):
            return {
                "status": "DEVICE_NOT_FOUND",
                "data_valid": False,
                "device_name": None,
                "device_code": None,
                "ports": {},
                "capacity_detected": 0,
                "issues": [f"ui_error:{text}"],
            }

    # 从选口页「换插座」锚点附近优先定位设备名与编号（避开背景「常用设备」列表污染）
    anchor = None
    for i, t in enumerate(names):
        if t == "换插座":
            anchor = i
            break
    search_start = max(0, anchor - 6) if anchor is not None else 0
    search_end = min(len(names), anchor + 4) if anchor is not None else len(names)
    header_slice = names[search_start:search_end]

    # 提取设备名称（精确匹配优先，其次取含"号机"/"号"的短标题）
    found_name = None
    for t in header_slice:
        if expected_device_name and t == expected_device_name:
            found_name = t
            break
    if found_name is None:
        for t in header_slice:
            if t.startswith("设备名称："):
                continue
            if ("号机" in t or "号" in t) and len(t) <= 24 and "编号" not in t:
                found_name = t
                break

    # 提取 12-16 位设备编号（支持分段节点拼接，如 "999900000001" + "00"）
    found_code = None
    for i, t in enumerate(header_slice):
        if re.fullmatch(r"\d{6,}", t):
            seg = t
            for j in range(i + 1, min(i + 4, len(header_slice))):
                nxt = header_slice[j]
                if re.fullmatch(r"\d+", nxt):
                    seg += nxt
                else:
                    break
                if 12 <= len(seg) <= 16:
                    found_code = seg
                    break
            if found_code:
                break
        m = re.search(r"(\d{12,16})", t)
        if m:
            found_code = m.group(1)
            break

    # 身份强核验：必须在提取插座状态前完成
    if expected_device_name and found_name != expected_device_name:
        return {
            "status": "IDENTITY_MISMATCH",
            "data_valid": False,
            "device_name": found_name,
            "device_code": found_code,
            "ports": {},
            "capacity_detected": 0,
            "issues": [f"name_mismatch:expected={expected_device_name!r},got={found_name!r}"],
        }
    if expected_device_code and found_code != expected_device_code:
        return {
            "status": "IDENTITY_MISMATCH",
            "data_valid": False,
            "device_name": found_name,
            "device_code": found_code,
            "ports": {},
            "capacity_detected": 0,
            "issues": [
                f"code_mismatch:expected={mask_code(expected_device_code)},"
                f"got={mask_code(found_code) if found_code else None}"
            ],
        }

    # 定位插座区域（换插座之后，截止到「预计不超过」/「收费详情」/「请选择充电」等金额区）
    port_start = (anchor + 1) if anchor is not None else 0
    stop_kws = ("预计不超过", "收费详情", "请选择充电", "账户余额", "充电钱包")
    port_end = len(names)
    for i in range(port_start, len(names)):
        if any(names[i].startswith(kw) for kw in stop_kws):
            port_end = i
            break
    port_tokens = names[port_start:port_end]

    # 按两位数字（01..99）定位，自动适应 10 口 / 16 口 / 其它容量
    port_indices = [i for i, t in enumerate(port_tokens) if _PORT_NUM_RE.fullmatch(t)]

    def _find_label(i, direction):
        rng = (
            range(i - 1, max(i - 4, -1), -1)
            if direction == "backward"
            else range(i + 1, min(i + 4, len(port_tokens)))
        )
        for j in rng:
            lbl = port_tokens[j]
            if _PORT_NUM_RE.fullmatch(lbl):
                break
            if lbl in LABEL_TO_PORT_STATUS:
                return lbl, LABEL_TO_PORT_STATUS[lbl]
            if lbl and len(lbl) <= 4 and lbl not in ("", ""):
                # 出现未识别文本标签 → 保守返回 UNKNOWN
                return lbl, PORT_UNKNOWN
        return None, PORT_UNKNOWN

    if port_indices:
        first_lbl, first_st = _find_label(port_indices[0], "backward")
        layout = "backward" if first_lbl is not None else "forward"
    else:
        layout = "none"

    ports = {}
    issues = []
    for i in port_indices:
        pno = int(port_tokens[i])
        if pno in ports:
            issues.append(f"duplicate_port:{pno:02d}")
            continue
        raw_lbl, st = _find_label(i, layout if layout in ("backward", "forward") else "backward")
        if st == PORT_UNKNOWN:
            issues.append(f"unknown_port_status:{pno:02d}:{raw_lbl!r}")
        ports[pno] = {
            "port_no": pno,
            "port_label": f"{pno:02d}",
            "raw_label": raw_lbl,
            "status": st,
            "source": "uia",
        }

    # 如果已知期望容量，补齐缺失口为 UNKNOWN（绝不猜测）
    target_cap = expected_capacity if (isinstance(expected_capacity, int) and expected_capacity > 0) else (
        max(ports.keys()) if ports else 0
    )
    if target_cap > 0:
        for pno in range(1, target_cap + 1):
            if pno not in ports:
                ports[pno] = {
                    "port_no": pno,
                    "port_label": f"{pno:02d}",
                    "raw_label": None,
                    "status": PORT_UNKNOWN,
                    "source": "uia",
                }
                issues.append(f"missing_port:{pno:02d}")

    if not ports:
        return {
            "status": "NO_PORTS_FOUND",
            "data_valid": False,
            "device_name": found_name,
            "device_code": found_code,
            "ports": {},
            "capacity_detected": 0,
            "issues": ["no_ports_detected"],
        }

    unknown_cnt = sum(1 for p in ports.values() if p["status"] == PORT_UNKNOWN)
    status = "OK" if (unknown_cnt == 0 and not issues) else "PARTIAL"
    return {
        "status": status,
        "data_valid": status == "OK",
        "device_name": found_name,
        "device_code": found_code,
        "ports": dict(sorted(ports.items())),
        "capacity_detected": len(ports),
        "issues": issues,
    }


def cross_check_ports_with_ocr(uia_parsed, ocr_ports):
    """OCR 辅助核对（绝不覆盖可靠的 UIA 结果）。"""
    uia_ports = uia_parsed.get("ports") or {}
    if not ocr_ports:
        return {"role": "auxiliary_only", "overrode_uia": False, "status": "OCR_UNAVAILABLE", "discrepancies": []}
    discrepancies = []
    matched = 0
    for pno, pinfo in uia_ports.items():
        if pno in ocr_ports:
            matched += 1
            if ocr_ports[pno] != pinfo["status"]:
                discrepancies.append({
                    "port_no": pno,
                    "uia_status": pinfo["status"],
                    "ocr_status": ocr_ports[pno],
                    "kept_source": "uia",
                })
    return {
        "role": "auxiliary_only",
        "overrode_uia": False,
        "status": "DISCREPANCY_REVIEW" if discrepancies else ("CONSISTENT" if matched else "NO_OVERLAP"),
        "discrepancies": discrepancies,
    }


def _atomic_write_text(path, content):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


class DeviceCodeMonitor:
    """13 台设备编号直达只读采集控制器。

    安全门控:
    - entry_mode="code_input" 仅当 entry_mode_verified=True 且显式传入 open_device_fn 时可用；
      默认 entry_mode_verified=False（fail-closed，防止未验证入口意外触发充电）。
    - 本类不包含任何点击插座、支付、启动/停止充电代码。
    """

    def __init__(self, db_path, evidence_dir,
                 open_device_fn=None,
                 read_nodes_fn=None,
                 ocr_ports_fn=None,
                 screenshot_sha_fn=None,
                 independent_evidence_fn=None,
                 formal_target_db=None,
                 entry_mode="favorites_readonly",
                 entry_mode_verified=False,
                 min_nodes=DEFAULT_MIN_COMPLETE_NODES,
                 approval_ttl_seconds=86400):
        # fail-closed: 拒绝将任何受保护正式数据库作为暂存库
        if is_protected_db(db_path):
            raise ValueError(f"拒绝将受保护数据库作为暂存库: {db_path}")
        self.db_path = db_path
        self.evidence_dir = evidence_dir
        self.open_device_fn = open_device_fn
        self.read_nodes_fn = read_nodes_fn
        self.ocr_ports_fn = ocr_ports_fn
        self.screenshot_sha_fn = screenshot_sha_fn
        self.independent_evidence_fn = independent_evidence_fn
        self.formal_target_db = formal_target_db
        self.entry_mode = entry_mode
        self.entry_mode_verified = bool(entry_mode_verified)
        self.min_nodes = min_nodes
        self.approval_ttl_seconds = approval_ttl_seconds

    def run_batch(self, devices, run_id=None, stop_on_interrupt=True,
                  page_reloaded=False, create_approval_requests=True):
        """按白名单逐台执行只读采集；单台失败不影响其余设备。

        安全保证:
        - DUPLICATE_SUSPECT 设备一律跳过（SKIPPED_DUPLICATE_SUSPECT），不得进入采集。
        - MISSING 设备跳过（SKIPPED_MISSING_CODE），绝不猜测编号。
        - 有效非缓存快照仅在暂存库生成 PENDING_REVIEW 审批单（绑定 run_id / device_id /
          raw_sha256），绝不自动写入正式数据库。
        """
        import approval_guard

        # 启动前白名单重复编号检查（允许缺失编号并逐台标记 SKIPPED_MISSING_CODE）
        seen_codes = {}
        for d in devices:
            code = d.get("device_code")
            if code is None:
                continue
            ok, _ = validate_device_code_format(code)
            if ok:
                if code in seen_codes:
                    raise ValueError(
                        f"白名单存在重复编号: {mask_code(code)} "
                        f"({seen_codes[code]} vs {d.get('device_id')})"
                    )
                seen_codes[code] = d.get("device_id")

        if self.entry_mode == "code_input" and not self.entry_mode_verified:
            raise PermissionError(
                "安全拦截：「输入编码充电」入口尚未经人工确认不会直接触发充电，"
                "禁止自动启用 (entry_mode_verified=False)"
            )

        rid = run_id or f"dcm-{uuid.uuid4().hex[:8]}"
        started_at = _now_iso()
        conn = init_isolated_db(self.db_path)
        try:
            # 从持久化库加载每台设备上一条有效快照的 UIA SHA-256、规范化逐口哈希与截图 SHA-256
            prev_hashes = {}
            prev_canonical_hashes = {}
            prev_shot_hashes = {}
            prev_port_maps = {}
            for row in conn.execute(
                "SELECT snapshot_id, device_id, raw_sha256, target_ports_canonical_sha256, screenshot_sha256 "
                "FROM dcm_device_snapshots "
                "WHERE raw_sha256 IS NOT NULL AND status IN ('OK','PARTIAL') "
                "ORDER BY rowid ASC"
            ):
                prev_hashes[row["device_id"]] = row["raw_sha256"]
                prev_canonical_hashes[row["device_id"]] = row["target_ports_canonical_sha256"]
                prev_shot_hashes[row["device_id"]] = row["screenshot_sha256"]
                pmap = {
                    pr[0]: pr[1]
                    for pr in conn.execute(
                        "SELECT port_no, status FROM dcm_port_states WHERE snapshot_id = ?",
                        (row["snapshot_id"],),
                    )
                }
                prev_port_maps[row["device_id"]] = pmap

            conn.execute(
                "INSERT INTO dcm_runs (run_id, started_at, status, entry_mode) "
                "VALUES (?, ?, 'RUNNING', ?)",
                (rid, started_at, self.entry_mode),
            )
            conn.commit()

            results = []
            succeeded = failed = skipped = 0
            interrupted = False

            for dev in devices:
                did = dev["device_id"]
                dname = dev["device_name"]
                code = dev.get("device_code")
                cap = dev.get("capacity")
                vstatus = dev.get("verification_status", "")
                cap_at = _now_iso()

                if vstatus == "DUPLICATE_SUSPECT":
                    skipped += 1
                    rec = self._record_failure(
                        conn, rid, did, dname, mask_code(code) if code else "DUPLICATE_SUSPECT",
                        "SKIPPED_DUPLICATE_SUSPECT", cap, cap_at, "duplicate_suspect_blocked",
                    )
                    results.append(rec)
                    continue

                if not code:
                    skipped += 1
                    rec = self._record_failure(
                        conn, rid, did, dname, "MISSING", "SKIPPED_MISSING_CODE",
                        cap, cap_at, "device_code_missing",
                    )
                    results.append(rec)
                    continue

                ok_fmt, fmt_err = validate_device_code_format(code)
                if not ok_fmt:
                    failed += 1
                    rec = self._record_failure(
                        conn, rid, did, dname, mask_code(code), "INVALID_CODE",
                        cap, cap_at, fmt_err,
                    )
                    results.append(rec)
                    continue

                try:
                    # 1. 打开设备页面（只读导航回调，由人工确认安全入口提供）
                    if self.open_device_fn is not None:
                        opened = self.open_device_fn(dev)
                        if not opened:
                            failed += 1
                            rec = self._record_failure(
                                conn, rid, did, dname, mask_code(code),
                                "OPEN_FAILED", cap, cap_at, "open_device_returned_false",
                            )
                            results.append(rec)
                            continue

                    # 2. 只读采集 UIA 节点
                    if self.read_nodes_fn is None:
                        raise RuntimeError("read_nodes_fn_not_configured")
                    nodes = self.read_nodes_fn(dev)
                except KeyboardInterrupt:
                    interrupted = True
                    if stop_on_interrupt:
                        break
                    continue
                except Exception as e:
                    failed += 1
                    rec = self._record_failure(
                        conn, rid, did, dname, mask_code(code),
                        "ACCESS_FAILED", cap, cap_at, f"{type(e).__name__}: {e}",
                    )
                    results.append(rec)
                    continue

                raw_json = json.dumps(nodes, ensure_ascii=False, sort_keys=True)
                raw_sha = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
                shot_sha = (
                    self.screenshot_sha_fn(dev)
                    if self.screenshot_sha_fn is not None else None
                )
                prev_uia_sha = prev_hashes.get(did)
                prev_shot_sha = prev_shot_hashes.get(did)

                ev_dir = os.path.join(self.evidence_dir, f"{rid}_{did}_{uuid.uuid4().hex[:6]}")
                _atomic_write_text(os.path.join(ev_dir, "raw_uia_nodes.json"), raw_json)

                # 3. 核验设备身份 + 解析逐口状态
                parsed = parse_port_page_nodes(
                    nodes,
                    expected_device_name=dname,
                    expected_device_code=code,
                    expected_capacity=cap,
                    min_nodes=self.min_nodes,
                )

                # 4. 新鲜度五维判定（绝不仅凭截图 SHA-256 宣称更新；同时计算规范化逐口哈希）
                curr_port_map = {
                    pno: p["status"] for pno, p in (parsed.get("ports") or {}).items()
                }
                canonical_sha = (
                    compute_target_ports_canonical_sha256(
                        did, list(parsed["ports"].values()), device_name=dname
                    )
                    if parsed.get("ports") else None
                )
                prev_canonical_sha = prev_canonical_hashes.get(did)
                prev_pm = prev_port_maps.get(did)
                device_state_changed = bool(
                    prev_pm is not None and curr_port_map and curr_port_map != prev_pm
                )
                indep_ev = (
                    self.independent_evidence_fn(dev, parsed)
                    if self.independent_evidence_fn is not None else None
                )
                freshness_info = classify_direct_freshness(
                    prev_uia_sha=prev_uia_sha,
                    curr_uia_sha=raw_sha,
                    prev_shot_sha=prev_shot_sha,
                    curr_shot_sha=shot_sha,
                    prev_canonical_sha=prev_canonical_sha,
                    curr_canonical_sha=canonical_sha,
                    page_reloaded=page_reloaded,
                    independent_server_evidence=indep_ev,
                    device_state_changed=device_state_changed,
                )
                is_dup_frame = freshness_info["uia_same"]
                freshness_status = freshness_info["freshness_status"]

                # 5. OCR 辅助核对（绝不覆盖可靠 UIA）
                ocr_check = None
                if self.ocr_ports_fn is not None and parsed["ports"]:
                    try:
                        ocr_check = cross_check_ports_with_ocr(parsed, self.ocr_ports_fn(dev))
                    except Exception as e:
                        ocr_check = {"role": "auxiliary_only", "overrode_uia": False,
                                     "status": "OCR_ERROR", "detail": str(e)}

                if parsed["status"] in ("OK", "PARTIAL") and not is_dup_frame:
                    snap_status = parsed["status"]
                    prev_hashes[did] = raw_sha
                    prev_canonical_hashes[did] = canonical_sha
                    prev_shot_hashes[did] = shot_sha
                    prev_port_maps[did] = curr_port_map
                    if snap_status == "OK":
                        succeeded += 1
                    else:
                        failed += 1
                elif is_dup_frame and parsed["status"] in ("OK", "PARTIAL"):
                    # 缓存页面绝不记为新有效快照，也不创建正式写入审批单
                    snap_status = "CACHED_DUPLICATE_FRAME"
                    skipped += 1
                else:
                    snap_status = parsed["status"]
                    failed += 1

                # 6. 若为有效非缓存快照且启用审批，仅生成 PENDING_REVIEW 审批单（fail-closed）
                approval_req_id = None
                if (
                    create_approval_requests
                    and self.formal_target_db
                    and snap_status in ("OK", "PARTIAL")
                ):
                    payload = self.build_formal_payload(
                        run_id=rid, dev=dev, parsed=parsed,
                        raw_sha256=raw_sha, captured_at=cap_at,
                        freshness_status=freshness_status,
                    )
                    low_conf = 1 if (
                        snap_status == "PARTIAL"
                        or (ocr_check and ocr_check.get("status") == "DISCREPANCY_REVIEW")
                    ) else 0
                    apr = approval_guard.create_approval_request(
                        conn,
                        target_db_path=self.formal_target_db,
                        payload=payload,
                        freshness_class=freshness_status,
                        requires_human_review=True,
                        low_confidence_count=low_conf,
                        round_id=f"{rid}:{did}",
                        evidence_summary={
                            "run_id": rid,
                            "device_id": did,
                            "raw_sha256": raw_sha,
                            "target_ports_canonical_sha256": canonical_sha,
                            "screenshot_sha256": shot_sha,
                            "evidence_dir": ev_dir,
                        },
                        ttl_seconds=self.approval_ttl_seconds,
                        actor="device_code_monitor",
                    )
                    approval_req_id = apr["request_id"]

                _atomic_write_text(
                    os.path.join(ev_dir, "parsed_result.json"),
                    json.dumps(
                        {"parsed": parsed, "ocr_check": ocr_check,
                         "raw_sha256": raw_sha,
                         "target_ports_canonical_sha256": canonical_sha,
                         "screenshot_sha256": shot_sha,
                         "freshness": freshness_info,
                         "approval_request_id": approval_req_id,
                         "is_duplicate_frame": is_dup_frame,
                         "captured_at": cap_at},
                        ensure_ascii=False, indent=2,
                    ),
                )

                rec = self._record_snapshot(
                    conn, rid, did, dname, mask_code(code), snap_status,
                    cap, parsed, raw_sha, is_dup_frame, cap_at, ev_dir, ocr_check,
                    screenshot_sha256=shot_sha,
                    target_ports_canonical_sha256=canonical_sha,
                    page_reloaded=page_reloaded,
                    freshness_status=freshness_status,
                    server_updated_at=freshness_info.get("server_updated_at"),
                    approval_request_id=approval_req_id,
                )
                results.append(rec)

            final_status = (
                "INTERRUPTED" if interrupted
                else ("COMPLETED" if failed == 0 and succeeded > 0
                      else ("PARTIAL" if succeeded > 0 else "FAILED"))
            )
            conn.execute(
                "UPDATE dcm_runs SET completed_at=?, status=?, total_attempted=?, "
                "succeeded=?, failed=?, skipped=? WHERE run_id=?",
                (_now_iso(), final_status, len(results), succeeded, failed, skipped, rid),
            )
            conn.commit()
            return {
                "run_id": rid,
                "status": final_status,
                "total_attempted": len(results),
                "succeeded": succeeded,
                "failed": failed,
                "skipped": skipped,
                "results": results,
            }
        finally:
            conn.close()

    @staticmethod
    def build_formal_payload(run_id, dev, parsed, raw_sha256,
                             captured_at, freshness_status):
        """构造绑定具体轮次、设备身份、数据哈希与端口状态的不可篡改审批载荷。"""
        ports = parsed.get("ports") or {}
        free_c = sum(1 for p in ports.values() if p["status"] == PORT_FREE)
        occ_c = sum(1 for p in ports.values() if p["status"] == PORT_OCCUPIED)
        flt_c = sum(1 for p in ports.values() if p["status"] == PORT_FAULT)
        unk_c = sum(1 for p in ports.values() if p["status"] == PORT_UNKNOWN)
        return {
            "source": "device_code_monitor",
            "run_id": run_id,
            "device_id": dev["device_id"],
            "community": dev.get("community"),
            "device_name": dev["device_name"],
            "device_code_masked": mask_code(dev.get("device_code")),
            "raw_sha256": raw_sha256,
            "captured_at": captured_at,
            "freshness_status": freshness_status,
            "capacity_detected": len(ports),
            "free_count": free_c,
            "occupied_count": occ_c,
            "fault_count": flt_c,
            "unknown_count": unk_c,
            "ports": {str(k): ports[k]["status"] for k in sorted(ports)},
        }

    def commit_approved_to_monitor_db(self, approval_conn, request_id,
                                      target_db_path, payload, approval_token,
                                      actor, explicit_confirm=False,
                                      round_num=1):
        """唯一正式/监控库写入入口（fail-closed，强绑定 approval_guard）。

        内部通过 monitor_controller.record_cycle_and_devices() 原子事务写入，
        杜绝绕过审批或非原子孤儿记录。
        """
        import approval_guard
        from monitor_controller import ensure_monitor_db, record_cycle_and_devices

        # 拒绝旧缓存/重复快照被当成新采集提交
        if payload.get("freshness_status") == FRESH_CACHED_DUPLICATE:
            raise approval_guard.UnauthorizedWriteError(
                "禁止将 CACHED_DUPLICATE 旧快照作为新采集结果提交"
            )

        def _atomic_write(dest_db, approved_payload):
            dest_conn = sqlite3.connect(dest_db, timeout=30.0)
            dest_conn.execute("PRAGMA foreign_keys = ON")
            try:
                ensure_monitor_db(dest_conn)
                dev_row = {
                    "community": approved_payload.get("community") or "",
                    "device_name": approved_payload["device_name"],
                    "available_count": approved_payload["free_count"],
                    "distance_m": None,
                }
                cycle_id = record_cycle_and_devices(
                    dest_conn,
                    run_id=approved_payload["run_id"],
                    round_num=round_num,
                    phase="DIRECT_CODE_APPROVED",
                    collection_mode="DEVICE_CODE_DIRECT",
                    hwnd=None,
                    control_count=approved_payload.get("capacity_detected", 0),
                    device_count=1,
                    target_count=1,
                    status_changed=False,
                    freshness_level=approved_payload.get("freshness_status", FRESH_NOT_VERIFIED),
                    freshness_description=(
                        f"approved_req={request_id} raw_sha256={approved_payload.get('raw_sha256')}"
                    ),
                    devices=[dev_row],
                    observed_at=approved_payload["captured_at"],
                    detail=f"approval_request_id={request_id}",
                )
                return {"cycle_id": cycle_id}
            finally:
                dest_conn.close()

        return approval_guard.authorize_and_execute_formal_write(
            approval_conn,
            request_id=request_id,
            target_db_path=target_db_path,
            payload=payload,
            approval_token=approval_token,
            actor=actor,
            write_fn=_atomic_write,
            explicit_confirm=explicit_confirm,
        )

    def _record_failure(self, conn, run_id, did, dname, code_masked,
                        status, cap, captured_at, error_detail):
        snap_id = f"snap-{uuid.uuid4().hex[:12]}"
        dkey = hashlib.sha256(f"{run_id}|{did}|{captured_at}|{uuid.uuid4().hex}".encode()).hexdigest()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO dcm_device_snapshots "
                "(snapshot_id, run_id, device_id, device_name, device_code_masked, "
                "status, capacity_expected, detected_ports, free_count, occupied_count, "
                "fault_count, unknown_count, captured_at, error_detail, dedup_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0, ?, ?, ?)",
                (snap_id, run_id, did, dname, code_masked, status, cap,
                 captured_at, error_detail, dkey),
            )
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        return {
            "snapshot_id": snap_id, "device_id": did, "device_name": dname,
            "status": status, "error_detail": error_detail,
        }

    def _record_snapshot(self, conn, run_id, did, dname, code_masked,
                         status, cap, parsed, raw_sha, is_dup_frame,
                         captured_at, ev_dir, ocr_check,
                         screenshot_sha256=None, page_reloaded=False,
                         freshness_status=FRESH_NOT_VERIFIED,
                         server_updated_at=None, approval_request_id=None,
                         target_ports_canonical_sha256=None):
        ports = parsed.get("ports") or {}
        free_c = sum(1 for p in ports.values() if p["status"] == PORT_FREE)
        occ_c = sum(1 for p in ports.values() if p["status"] == PORT_OCCUPIED)
        flt_c = sum(1 for p in ports.values() if p["status"] == PORT_FAULT)
        unk_c = sum(1 for p in ports.values() if p["status"] == PORT_UNKNOWN)
        snap_id = f"snap-{uuid.uuid4().hex[:12]}"
        dkey = hashlib.sha256(f"{run_id}|{did}|{raw_sha}".encode()).hexdigest()
        ocr_status = ocr_check.get("status") if isinstance(ocr_check, dict) else None
        err = "; ".join(parsed.get("issues") or []) or None

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO dcm_device_snapshots "
                "(snapshot_id, run_id, device_id, device_name, device_code_masked, "
                "status, capacity_expected, detected_ports, free_count, occupied_count, "
                "fault_count, unknown_count, raw_sha256, target_ports_canonical_sha256, screenshot_sha256, "
                "page_reloaded, freshness_status, server_updated_at, "
                "approval_request_id, is_duplicate_frame, "
                "captured_at, evidence_dir, error_detail, dedup_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (snap_id, run_id, did, dname, code_masked, status, cap,
                 len(ports), free_c, occ_c, flt_c, unk_c, raw_sha,
                 target_ports_canonical_sha256, screenshot_sha256,
                 1 if page_reloaded else 0, freshness_status, server_updated_at,
                 approval_request_id, 1 if is_dup_frame else 0, captured_at, ev_dir, err, dkey),
            )
            for pno in sorted(ports):
                p = ports[pno]
                conn.execute(
                    "INSERT INTO dcm_port_states "
                    "(snapshot_id, port_no, port_label, raw_label, status, source, ocr_check_status) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (snap_id, pno, p["port_label"], p.get("raw_label"),
                     p["status"], p.get("source", "uia"), ocr_status),
                )
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        return {
            "snapshot_id": snap_id,
            "device_id": did,
            "device_name": dname,
            "status": status,
            "detected_ports": len(ports),
            "free_count": free_c,
            "occupied_count": occ_c,
            "fault_count": flt_c,
            "unknown_count": unk_c,
            "freshness_status": freshness_status,
            "target_ports_canonical_sha256": target_ports_canonical_sha256,
            "approval_request_id": approval_request_id,
            "is_duplicate_frame": is_dup_frame,
            "ocr_check": ocr_check,
        }


if __name__ == "__main__":
    print(json.dumps({
        "module": "device_code_monitor",
        "version": MODULE_VERSION,
        "safety": "read-only; code_input disabled until human verification",
    }, ensure_ascii=False, indent=2))
