#!/usr/bin/env python3
"""ECNU-Charger 数据库操作模块（SQLite）· v2.1

Round 2.1 修复：
  BUG-02 设备码私有化：公开代码使用占位码，真实码仅存 private/device_codes.json
  BUG-05 来源守卫：真实库拒绝 demo；模拟库拒绝非 demo；JSON 导入禁止伪造 realtime
  BUG-06 UTC 规范化：所有时间戳统一为 UTC(Z) 后再存储/排序/去重

约定：
  - 真实库：data/ecnu_charger.db（screenshot/manual 来源）
  - 模拟库：data/mock_history.db（仅 demo 来源），与真实库严格隔离
  - 数据获取状态(fetch_status)与插座业务状态(ports)分离
"""
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA = os.path.join(ROOT, "tools", "schema.sql")
REAL_DB = os.path.join(ROOT, "data", "ecnu_charger.db")
MOCK_DB = os.path.join(ROOT, "data", "mock_history.db")
PRIVATE_CODES = os.path.join(ROOT, "private", "device_codes.json")

STATUSES = ("FREE", "CHARGING", "FLOAT", "FAULT", "OFFLINE", "UNKNOWN")
FETCH_STATUSES = ("SUCCESS", "NETWORK_ERROR", "TIMEOUT", "AUTH_REQUIRED", "RATE_LIMITED", "PARSE_ERROR")
SOURCE_TYPES = ("demo", "screenshot", "photo_inferred", "manual", "realtime", "uia")
REAL_SOURCES = ("screenshot", "manual", "realtime")

SEED_CAMPUS = ("ecnu_minhang", "华东师范大学闵行校区")
SEED_STATION = ("st_lib_east", "ecnu_minhang", "图书馆东侧车棚（名称待确认）",
                "站点名来自小程序页面标题“图书馆东侧2号机/3号机”；完整边界待确认", 0)
SEED_STATIONS = [
    SEED_STATION,
    ("st_info_north", "ecnu_minhang", "信息楼北侧充电区",
     "Round 4.4D 最终确认：正面左→右 2号→1号→3号；右→左 3号→1号→2号", 1),
]

# BUG-02 修复：公开源码使用占位码；真实码仅存 private/device_codes.json（不入公开压缩包）
PLACEHOLDER_CODE = "00000000000000"

# Round 4.5 更新：13 台权威设备（麦希充 9 + 电精灵 4），MX-01 标志已按 Round 4.4H Option A 解除
# (controller_id, brand, model, confirm_status, duplicate_group)
SEED_CONTROLLERS = [
    ("MX-01", "麦希充", "DJL-200-10", "confirmed", None),
    ("MX-02", "麦希充", "DJL-200-10", "confirmed", None),
    ("MX-03", "麦希充", "DJL-200-10", "confirmed", None),
    ("MX-04", "麦希充", "DJL-200-10", "confirmed", None),
    ("MX-05", "麦希充", "DJL-200-10", "confirmed", None),
    ("LIB-E-1", "麦希充", "DJL-200-10", "confirmed", None),
    ("LIB-E-2", "麦希充", "DJL-200-10", "confirmed", None),
    ("LIB-E-3", "麦希充", "DJL-200-10", "confirmed", None),
    ("LIB-E-4", "麦希充", "DJL-200-10", "confirmed", None),
    ("DJL-01", "电精灵", "DJL-100-10", "confirmed", None),
    ("DJL-02", "电精灵", "DJL-100-10", "confirmed", None),
    ("DJL-03", "电精灵", "DJL-100-10", "confirmed", None),
    ("DJL-04", "电精灵", "DJL-100-10", "confirmed", None),
]
SEED_STATION_BY_CONTROLLER = {
    "MX-01": "st_info_north",
    "MX-02": "st_info_north",
    "MX-05": "st_info_north",
}
SEED_QR_KEY_BY_CONTROLLER = {
    "LIB-E-1": "MX-CAND-28",
    "LIB-E-2": "MX-CAND-27",
    "LIB-E-3": "MX-CAND-26",
    "LIB-E-4": "MX-CAND-25",
}

SEED_OPERATOR_NAMES = {
    "MX-01": "信息楼北侧1号",
    "MX-02": "信息楼北侧2号",
    "MX-03": "图书馆东侧6号",
    "MX-04": "图书馆东侧5号",
    "MX-05": "信息楼北侧3号",
    "LIB-E-1": "图书馆东侧1号",
    "LIB-E-2": "图书馆东侧2号",
    "LIB-E-3": "图书馆东侧3号",
    "LIB-E-4": "图书馆东侧4号",
    "DJL-01": "图书馆东侧1号机",
    "DJL-02": "图书馆东侧2号机",
    "DJL-03": "图书馆东侧4号机",
    "DJL-04": "图书馆东侧3号机",
}


def load_private_codes():
    """加载私有设备码配置；不存在则返回空（公开版本运行占位码）。"""
    if os.path.exists(PRIVATE_CODES):
        try:
            with open(PRIVATE_CODES, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


SEED_CONTROLLER_IDS = [c[0] for c in SEED_CONTROLLERS]

def get_device_code(controller_id):
    """取设备码：优先私有配置，否则生成互不相同的虚构占位码（BUG-14 修复）。

    占位码格式：PUB<序号>，确保 UNIQUE(platform, device_code) 不冲突。
    未在真实码配置中的设备不创建真实标识绑定。
    """
    codes = load_private_codes()
    if controller_id in codes:
        return codes[controller_id]
    # 公开版本：生成互不相同且跨进程稳定的虚构占位码
    if controller_id in SEED_CONTROLLER_IDS:
        idx = SEED_CONTROLLER_IDS.index(controller_id)
        return f"PUB{idx + 1:011d}"
    digest = hashlib.sha256(str(controller_id).encode("utf-8")).hexdigest()
    return f"PUB{int(digest[:12], 16) % 99999999999:011d}"


def normalize_timestamp(ts):
    """BUG-06 修复：任意 ISO8601 时间戳统一为 UTC 'Z' 后缀格式。
    '2026-12-19T18:02:00+08:00' → '2026-12-19T10:02:00Z'（同一时刻，字符串可直接排序比较）。"""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, TypeError):
        return None


def connect(path):
    dirname = os.path.dirname(path)
    if dirname:
        os.makedirs(dirname, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.row_factory = sqlite3.Row
    return conn


def _is_schema_v5(conn):
    """Detect whether conn points to a Schema v5+ database."""
    try:
        has_sm = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        if not has_sm:
            return False
        ver = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]
        if ver >= 5:
            return True
        snap_cols = {r[1] for r in conn.execute("PRAGMA table_info(snapshots)").fetchall()}
        return "canonical_device_id" in snap_cols and "freshness_status" in snap_cols
    except sqlite3.Error:
        return False


def _snapshots_allows_source_type(conn, source_type):
    """Check whether snapshots table CHECK constraint permits source_type."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='snapshots'").fetchone()
    if not row or not row[0]:
        return True
    ddl = row[0]
    if "source_type" not in ddl or "CHECK" not in ddl.upper():
        return True
    return f"'{source_type}'" in ddl


def _is_protected_real_db_path(path):
    if not path:
        return False
    return os.path.normcase(os.path.realpath(str(path))) == os.path.normcase(os.path.realpath(REAL_DB))


def init_db(path=REAL_DB):
    """初始化独立数据库（幂等）。

    Round 4.5 安全硬护栏：
    - 严禁对正式生产库 data/ecnu_charger.db 执行 init_db()（防止重建/覆盖/混入旧种子）。
    - 严禁对任意已升级至 Schema v5 的数据库执行 init_db()。
    """
    if _is_protected_real_db_path(path):
        raise PermissionError(
            f"REFUSED_INIT_DB_ON_PROD: 严禁通过 init_db() 覆盖或重建生产库 {path}"
        )
    if os.path.isfile(path):
        chk = sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True)
        try:
            if _is_schema_v5(chk):
                raise PermissionError(
                    f"REFUSED_INIT_DB_ON_V5_DB: 严禁对已升级至 Schema v5 的数据库执行 init_db(): {path}"
                )
        finally:
            chk.close()

    conn = connect(path)
    with open(SCHEMA, "r", encoding="utf-8") as f:
        conn.executescript(f.read())
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    cur = conn.execute("SELECT COALESCE(MAX(version),0) AS v FROM schema_migrations").fetchone()
    if cur["v"] < 2:
        conn.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (2, ?)", (now,))

    conn.execute("INSERT OR IGNORE INTO campuses (campus_id, name) VALUES (?, ?)", SEED_CAMPUS)
    for st_row in SEED_STATIONS:
        conn.execute(
            "INSERT OR IGNORE INTO stations (station_id, campus_id, name, location_note, layout_confirmed) "
            "VALUES (?, ?, ?, ?, ?)", st_row)

    for cid, brand, model, confirm, dup in SEED_CONTROLLERS:
        st_id = SEED_STATION_BY_CONTROLLER.get(cid, SEED_STATION[0])
        conn.execute(
            "INSERT OR IGNORE INTO controllers (controller_id, station_id, brand, model, port_count, "
            "duplicate_group, confirm_status, created_at) VALUES (?, ?, ?, ?, 10, ?, ?, ?)",
            (cid, st_id, brand, model, dup, confirm, now))
        code = get_device_code(SEED_QR_KEY_BY_CONTROLLER.get(cid, cid))
        conn.execute(
            "INSERT OR IGNORE INTO device_identifiers (identifier_id, controller_id, platform, device_code, "
            "code_source, verified, mixed_code_warning, created_at) VALUES (?, ?, 'beidiancloud', ?, 'qr_photo', 0, ?, ?)",
            (f"ident-{cid}", cid, code, 1 if dup else 0, now))
        for port in range(1, 11):
            conn.execute(
                "INSERT OR IGNORE INTO ports (controller_id, port_no, panel_position, direction_confirmed) "
                "VALUES (?, ?, ?, 0)",
                (cid, port, ("上排1-5" if port <= 5 else "下排6-10") +
                 f"（从左到右第{port if port <= 5 else port - 5}位）"))

    # 兼容迁移：旧库中的真实设备码自动导出到 private/，公开代码不再持有
    _migrate_private_codes(conn)

    conn.commit()
    return conn


def _migrate_private_codes(conn):
    """兼容迁移：把库中现存的非占位设备码导出到 private/device_codes.json（不覆盖已有文件）。"""
    try:
        if os.path.exists(PRIVATE_CODES):
            return
        codes = {}
        rows = conn.execute("SELECT controller_id, device_code FROM device_identifiers").fetchall()
        for r in rows:
            code = r["device_code"]
            if code and code != PLACEHOLDER_CODE:
                codes[r["controller_id"]] = code
        if codes:
            os.makedirs(os.path.dirname(PRIVATE_CODES), exist_ok=True)
            with open(PRIVATE_CODES, "w", encoding="utf-8") as f:
                json.dump(codes, f, ensure_ascii=False, indent=1)
    except Exception:
        pass  # 迁移失败不阻断主流程；真实码仍在数据库中，不丢失


def dedup_key(controller_id, captured_at, source_type, ports):
    """快照去重键：设备 + UTC规范化采集时刻 + 来源 + 端口状态哈希。"""
    payload = json.dumps({"c": controller_id, "t": captured_at, "s": source_type,
                          "p": {str(k): v for k, v in sorted((ports or {}).items())}},
                         ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_mock_db(conn):
    try:
        db_path = conn.execute("PRAGMA database_list").fetchone()[2]
        return os.path.basename(str(db_path)) == "mock_history.db"
    except Exception:
        return False


def import_snapshot(conn, snap):
    """导入一条快照（标准化 JSON 字典）。重复导入返回 {'duplicate': True}。

    Round 4.5 完整适配 Schema v5：
    - 自动识别 Schema v5 与历史 v2-v4 数据库；
    - v5 下严格校验 controller_id ↔ canonical_device_id、port_no ↔ socket_id 外键完整性；
    - v5 下完整写入 canonical_device_id, socket_id, is_historical, data_confidence,
      freshness_status, source_updated_at；拒绝未被 DDL CHECK 允许的 source_type（如 'uia'）；
    - 仅当 promote_current_state=True 且非历史快照且 fetch_status=='SUCCESS' 时，
      在同一原子事务内更新 controllers/ports 当前状态；
    - 任何异常完整回滚事务，绝不留下半写入状态。
    """
    is_v5 = _is_schema_v5(conn)
    cid = snap["controller_id"]
    source = snap.get("source_type", "manual")
    fetch = snap.get("fetch_status", "SUCCESS")
    captured_raw = snap["captured_at"]
    ports = snap.get("ports")
    if ports is None:
        ports = {}
    if not isinstance(ports, dict):
        raise ValueError("ports 必须为 dict")

    if source not in SOURCE_TYPES:
        raise ValueError(f"非法 source_type: {source}")
    if fetch not in FETCH_STATUSES:
        raise ValueError(f"非法 fetch_status: {fetch}")
    if not _snapshots_allows_source_type(conn, source):
        raise ValueError(f"当前数据库 snapshots.source_type 约束不允许写入来源: {source}")

    # —— BUG-05 来源守卫 ——
    if _is_mock_db(conn):
        if source != "demo":
            raise ValueError(f"模拟库拒绝非 demo 来源: {source}")
    else:
        if source == "demo":
            raise ValueError("真实库拒绝 demo 来源（模拟数据必须导入 data/mock_history.db）")
        if source == "realtime" and not snap.get("_authorized_adapter"):
            raise ValueError("禁止通过 JSON 导入伪造 realtime 来源（真实自动数据须由授权适配器写入）")

    # —— 端口号合法性校验（v5 按控制器注册容量/1..100，旧库保持 1..10 兼容） ——
    for k, v in ports.items():
        if not str(k).isdigit():
            raise ValueError(f"非法端口号: {k}")
        pno = int(k)
        if is_v5:
            if not (1 <= pno <= 100):
                raise ValueError(f"非法端口号: {k}")
        else:
            if k not in {str(i) for i in range(1, 11)}:
                raise ValueError(f"非法端口号: {k}")
        if v not in STATUSES:
            raise ValueError(f"非法状态: {v}")

    # —— BUG-06 UTC 规范化 ——
    captured = normalize_timestamp(captured_raw)
    if not captured:
        raise ValueError(f"非法时间戳: {captured_raw}")
    imported = normalize_timestamp(snap.get("imported_at")) or \
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    expires = normalize_timestamp(snap.get("expires_at"))
    last_success = normalize_timestamp(snap.get("last_success_at"))
    source_updated_at = normalize_timestamp(snap.get("source_updated_at"))
    is_historical = 1 if snap.get("is_historical") else 0
    data_confidence = snap.get("data_confidence")
    if data_confidence is not None and data_confidence not in ("high", "medium", "low"):
        raise ValueError(f"非法 data_confidence: {data_confidence}")
    freshness_status = snap.get("freshness_status") or (
        "HISTORICAL_STALE" if is_historical else "UNVERIFIED"
    )
    promote_live = bool(snap.get("promote_current_state")) and (fetch == "SUCCESS") and (not is_historical)

    key = dedup_key(cid, captured, source, ports if fetch == "SUCCESS" else None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        dup = conn.execute("SELECT 1 FROM snapshots WHERE dedup_key = ?", (key,)).fetchone()
        if dup:
            conn.rollback()
            return {"duplicate": True, "snapshot_id": None}

        canonical_did = None
        socket_id_by_port = {}
        if is_v5:
            ctrl_row = conn.execute(
                "SELECT controller_id, device_id, port_count FROM controllers WHERE controller_id = ?",
                (cid,),
            ).fetchone()
            if not ctrl_row:
                raise ValueError(f"v5 外键校验失败: 未知 controller_id={cid}")
            canonical_did = ctrl_row["device_id"]
            if snap.get("canonical_device_id") and snap["canonical_device_id"] != canonical_did:
                raise ValueError(
                    f"v5 设备身份错配: controller_id={cid} 绑定 {canonical_did}, 提交 {snap['canonical_device_id']}"
                )
            if fetch == "SUCCESS" and ports:
                for k in sorted(ports, key=int):
                    pno = int(k)
                    if ctrl_row["port_count"] and pno > ctrl_row["port_count"]:
                        raise ValueError(f"v5 插口越界: {cid} 容量 {ctrl_row['port_count']}, 提交插口 {pno}")
                    prow = conn.execute(
                        "SELECT socket_id, device_id FROM ports WHERE controller_id = ? AND port_no = ?",
                        (cid, pno),
                    ).fetchone()
                    if not prow or not prow["socket_id"] or prow["device_id"] != canonical_did:
                        raise ValueError(f"v5 插口外键校验失败: ({cid}, {pno})")
                    socket_id_by_port[pno] = prow["socket_id"]

        # BUG-04 修复：ID 含来源与哈希前缀 → 同设备同时刻不同来源不再主键冲突
        sid = snap.get("snapshot_id") or (
            f"snap-{cid}-{captured.replace(':', '').replace('-', '')[:15]}"
            f"-{source}-{key[:8]}")

        if is_v5:
            conn.execute(
                "INSERT INTO snapshots (snapshot_id, controller_id, source_type, fetch_status, captured_at, "
                "imported_at, expires_at, stale, last_success_at, device_online, error, operator_name, notes, dedup_key, "
                "canonical_device_id, is_historical, data_confidence, freshness_status, source_updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (sid, cid, source, fetch, captured, imported, expires,
                 1 if snap.get("stale") else 0, last_success,
                 None if snap.get("device_online") is None else (1 if snap.get("device_online") else 0),
                 snap.get("error"), snap.get("operator_name"), snap.get("notes", ""), key,
                 canonical_did, is_historical, data_confidence, freshness_status, source_updated_at))
            if fetch == "SUCCESS":
                for k in sorted(ports, key=int):
                    pno = int(k)
                    conn.execute(
                        "INSERT INTO port_status_history "
                        "(snapshot_id, controller_id, port_no, status, canonical_device_id, socket_id, is_historical) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (sid, cid, pno, ports[k], canonical_did, socket_id_by_port[pno], is_historical))
            conn.execute(
                "INSERT INTO poll_logs (controller_id, requested_at, fetch_status, error, snapshot_id, canonical_device_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (cid, imported, fetch, snap.get("error"), sid, canonical_did))
            if promote_live:
                is_stale_val = 1 if snap.get("stale") else 0
                conn.execute(
                    "UPDATE controllers SET runtime_status = 'ONLINE', status_updated_at = ?, "
                    "status_source = ?, data_confidence = ?, is_stale = ? WHERE controller_id = ?",
                    (captured, source, data_confidence, is_stale_val, cid))
                for k in sorted(ports, key=int):
                    pno = int(k)
                    conn.execute(
                        "UPDATE ports SET current_status = ?, status_updated_at = ?, "
                        "status_source = ?, data_confidence = ?, is_stale = ? "
                        "WHERE controller_id = ? AND port_no = ?",
                        (ports[k], captured, source, data_confidence, is_stale_val, cid, pno))
        else:
            conn.execute(
                "INSERT INTO snapshots (snapshot_id, controller_id, source_type, fetch_status, captured_at, "
                "imported_at, expires_at, stale, last_success_at, device_online, error, operator_name, notes, dedup_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (sid, cid, source, fetch, captured, imported, expires,
                 1 if snap.get("stale") else 0, last_success,
                 None if snap.get("device_online") is None else (1 if snap.get("device_online") else 0),
                 snap.get("error"), snap.get("operator_name"), snap.get("notes", ""), key))
            if fetch == "SUCCESS":
                for k in sorted(ports, key=int):
                    conn.execute(
                        "INSERT INTO port_status_history (snapshot_id, controller_id, port_no, status) "
                        "VALUES (?, ?, ?, ?)", (sid, cid, int(k), ports[k]))
            conn.execute(
                "INSERT INTO poll_logs (controller_id, requested_at, fetch_status, error, snapshot_id) "
                "VALUES (?, ?, ?, ?, ?)", (cid, imported, fetch, snap.get("error"), sid))

        conn.commit()
        return {"duplicate": False, "snapshot_id": sid, "schema_v5": is_v5, "promoted_live": promote_live}
    except sqlite3.IntegrityError as e:
        if conn.in_transaction:
            conn.rollback()
        raise ValueError(f"快照写入失败: {e}")
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def latest_snapshot(conn, controller_id, source_types=None):
    """某设备最新一条 SUCCESS 快照（可限定来源）。"""
    q = ("SELECT * FROM snapshots WHERE controller_id = ? AND fetch_status = 'SUCCESS'")
    args = [controller_id]
    if source_types:
        q += " AND source_type IN (%s)" % ",".join("?" * len(source_types))
        args += source_types
    q += " ORDER BY captured_at DESC LIMIT 1"
    return conn.execute(q, args).fetchone()


def last_success_by_device(conn):
    rows = conn.execute(
        "SELECT controller_id, MAX(captured_at) AS last_success_at, COUNT(*) AS n "
        "FROM snapshots WHERE fetch_status = 'SUCCESS' GROUP BY controller_id").fetchall()
    return {r["controller_id"]: {"last_success_at": r["last_success_at"], "snapshots": r["n"]} for r in rows}


def counts_by_source(conn):
    rows = conn.execute("SELECT source_type, COUNT(*) AS n FROM snapshots GROUP BY source_type").fetchall()
    return {r["source_type"]: r["n"] for r in rows}


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    path = MOCK_DB if "--mock" in sys.argv else REAL_DB
    conn = init_db(path)
    print("已初始化:", path)
    print("来源统计:", counts_by_source(conn))
    conn.close()
