#!/usr/bin/env python3
"""ECNU-Charger Round 4.3 · 地图观测数据库（安全加固版）

修复 Round 4.2 遗留缺陷:
- free_count 校验: 必须为 0 ≤ N ≤ capacity 的整数
- observation_id 包含 source_type 防冲突
- fixture 与真实观测严格分离; get_latest_observations 默认排除 fixture
- 无效结果不作为成功观测入库（返回 None + 记录原因）
- 仅允许 13 台目标设备进入正式监测
"""
import sqlite3
from datetime import datetime

try:
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# Round 4.6.1: 数据新鲜度阈值 —— 超过该秒数无新观测视为监测未运行
# （监测程序周期为 60 秒，5 分钟无心跳即视为停止）
MAP_MONITOR_STALE_SECONDS = 300

# Round 5 Task 3: 逐设备观测过期阈值（秒）
DEVICE_STALE_SECONDS = 300

# Round 5 Task 3: 刷新证据适用窗口（秒）。
# 历史上发生过内容变化不代表当前刷新一直有效：只有窗口内的内容变化
# 才能证明"最近一次数据源刷新"有效。
REFRESH_EVIDENCE_WINDOW_SECONDS = 600

SCHEMA = """
CREATE TABLE IF NOT EXISTS map_observations (
    observation_id  TEXT PRIMARY KEY,
    community       TEXT NOT NULL,
    device_name     TEXT NOT NULL,
    free_count      INTEGER,
    capacity        INTEGER,
    status          TEXT,
    observed_at     TEXT NOT NULL,
    source_type     TEXT NOT NULL DEFAULT 'uia',
    query_id        TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    UNIQUE (community, device_name, observed_at, source_type)
);
CREATE INDEX IF NOT EXISTS idx_map_obs_device
    ON map_observations(community, device_name);
CREATE INDEX IF NOT EXISTS idx_map_obs_query
    ON map_observations(query_id);
"""

# Round 5.1 Task 3: 监测运行状态表（单行）。
# 正常停止与安全停止立即写入状态，不再只依赖心跳超时判定"监测已停止"。
# 若停止标记之后又出现新的心跳（例如重启监测程序），以更新的者为准。
MONITOR_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS map_monitor_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    state TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    reason TEXT
)
"""

OBSERVATION_SOURCES = ("uia", "manual", "fixture")
REAL_SOURCES = ("uia", "manual")

# 13 台目标设备（community, device_name）
# Round 5.2: 由 device_registry 提供单一事实来源
from device_registry import (  # noqa: E402,F401
    INFO_CAPACITY,
    LIBRARY_CAPACITY,
    TOTAL_CAPACITY,
    TARGET_DEVICES,
)
from device_registry import capacity_of as _registry_capacity  # noqa: E402
from device_registry import zone_of as _registry_zone  # noqa: E402
from device_registry import LIBRARY_ZONE  # noqa: E402


def validate_free_count(free_count, capacity=None):
    """校验 free_count。返回 (ok, reason)。

    Round 5.2: 容量未知（capacity=None）时只检查非负整数，
    不再假定容量为 10（真实数据已出现空闲 11 与 12 的设备）。
    容量已知时才检查上界。
    """
    if free_count is None:
        return False, "free_count 为 None"
    if isinstance(free_count, bool):
        return False, f"free_count 不能为 bool: {free_count!r}"
    if isinstance(capacity, bool):
        return False, f"capacity 不能为 bool: {capacity!r}"
    if not isinstance(free_count, int):
        if isinstance(free_count, float) and free_count.is_integer():
            free_count = int(free_count)
        else:
            return False, f"free_count 不是整数: {free_count!r}"
    if free_count < 0:
        return False, f"free_count 为负: {free_count}"
    if capacity is not None and free_count > capacity:
        return False, f"free_count 超过容量: {free_count} > {capacity}"
    return True, ""


def is_target_device(community, device_name):
    """判断是否为 13 台目标设备之一。"""
    return (community, device_name) in TARGET_DEVICES


def ensure_map_tables(conn):
    conn.executescript(SCHEMA)
    conn.executescript(MONITOR_STATE_SCHEMA)
    conn.commit()


def set_monitor_state(conn, state, reason=""):
    """Round 5.1 Task 3: 写入监测运行状态（running / stopped）。

    正常停止与安全停止时立即调用，使 get_map_status 立即反映停止状态，
    不必等待心跳超时。重复写入即覆盖单行记录。
    """
    from datetime import datetime
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        conn.execute(
            "INSERT INTO map_monitor_state (id, state, updated_at, reason) "
            "VALUES (1, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "state=excluded.state, updated_at=excluded.updated_at, "
            "reason=excluded.reason",
            (state, now, reason))
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def get_monitor_state(conn):
    """读取监测状态行。返回 dict 或 None。"""
    try:
        row = conn.execute(
            "SELECT state, updated_at, reason FROM map_monitor_state "
            "WHERE id = 1").fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    return {"state": row[0], "updated_at": row[1], "reason": row[2]}


def insert_map_observation(conn, community, device_name, free_count,
                           capacity=None, status=None, observed_at=None,
                           source_type="uia", query_id="",
                           auto_commit=True):
    """插入一条地图观测。返回 observation_id 或 None（无效/重复）。

    capacity=None 表示容量未知（Round 5.2: 不假定 10）。
    auto_commit=False 供批量事务原子提交使用。
    """
    if observed_at is None:
        observed_at = datetime.now().astimezone().isoformat(timespec="seconds")
    created_at = datetime.now().astimezone().isoformat(timespec="seconds")
    if source_type not in OBSERVATION_SOURCES:
        raise ValueError(f"非法 source_type: {source_type}")
    if capacity is None:
        capacity = _registry_capacity(community, device_name)
    ok, reason = validate_free_count(free_count, capacity)
    if not ok:
        return None
    import uuid
    obs_id = f"mapobs-{community}-{device_name}-{observed_at}-{source_type}"
    obs_id = obs_id.replace(" ", "_").replace(":", "")
    obs_id += "-" + uuid.uuid4().hex[:8]
    try:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO map_observations "
            "(observation_id, community, device_name, free_count, capacity, "
            "status, observed_at, source_type, query_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (obs_id, community, device_name, free_count, capacity,
             status, observed_at, source_type, query_id, created_at))
        if auto_commit:
            conn.commit()
        if cursor.rowcount == 0:
            return None
        return obs_id
    except sqlite3.IntegrityError:
        if not auto_commit:
            raise
        if conn.in_transaction:
            conn.rollback()
        return None


def insert_map_batch(conn, devices, source_type="uia", query_id="",
                     observed_at=None, strict=True, auto_commit=True):
    """批量插入地图观测（单事务原子提交）。

    strict=True: 仅插入 13 台目标设备的观测（未知设备跳过并计数）。
    strict=False: 允许所有设备（测试用）。
    """
    if observed_at is None:
        observed_at = datetime.now().astimezone().isoformat(timespec="seconds")
    inserted = 0
    started_tx = False
    try:
        if auto_commit and not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_tx = True
        for d in devices:
            comm = d.get("community", "")
            name = d.get("device_name", "")
            if strict and not is_target_device(comm, name):
                continue
            capacity = d.get("capacity")
            if capacity is None:
                capacity = _registry_capacity(comm, name)
            result = insert_map_observation(
                conn, comm, name, d.get("free_count"),
                capacity=capacity, status=d.get("status"),
                observed_at=observed_at,
                source_type=source_type, query_id=query_id,
                auto_commit=False)
            if result:
                inserted += 1
        if started_tx:
            conn.commit()
        return inserted
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise


def get_latest_observations(conn, include_fixture=False):
    """获取每台设备的最新观测（同时刻按 rowid 去重，每设备最多一条）。"""
    if include_fixture:
        rows = conn.execute("""
            SELECT mo.community, mo.device_name, mo.free_count, mo.capacity,
                   mo.status, mo.observed_at, mo.source_type
            FROM map_observations mo
            INNER JOIN (
                SELECT community, device_name, MAX(rowid) AS max_rid
                FROM (
                    SELECT m1.rowid, m1.community, m1.device_name
                    FROM map_observations m1
                    INNER JOIN (
                        SELECT community, device_name, MAX(observed_at) AS max_at
                        FROM map_observations
                        GROUP BY community, device_name
                    ) l1 ON m1.community = l1.community
                        AND m1.device_name = l1.device_name
                        AND m1.observed_at = l1.max_at
                )
                GROUP BY community, device_name
            ) latest ON mo.rowid = latest.max_rid
        """).fetchall()
    else:
        rows = conn.execute("""
            SELECT mo.community, mo.device_name, mo.free_count, mo.capacity,
                   mo.status, mo.observed_at, mo.source_type
            FROM map_observations mo
            INNER JOIN (
                SELECT community, device_name, MAX(rowid) AS max_rid
                FROM (
                    SELECT m1.rowid, m1.community, m1.device_name
                    FROM map_observations m1
                    INNER JOIN (
                        SELECT community, device_name, MAX(observed_at) AS max_at
                        FROM map_observations
                        WHERE source_type IN ('uia', 'manual')
                        GROUP BY community, device_name
                    ) l1 ON m1.community = l1.community
                        AND m1.device_name = l1.device_name
                        AND m1.observed_at = l1.max_at
                    WHERE m1.source_type IN ('uia', 'manual')
                )
                GROUP BY community, device_name
            ) latest ON mo.rowid = latest.max_rid
        """).fetchall()
    return [dict(zip(
        ["community", "device_name", "free_count", "capacity",
         "status", "observed_at", "source_type"], row)) for row in rows]


def _last_content_change(conn):
    """Round 4.6.1: 计算最近内容变化时间。

    对每台设备，找当前值所在连续读取段的的首个时间；仅当此前存在不同数值时，
    该时间才是"内容变化时间"。重复读取同一数值不构成内容变化。

    返回各设备内容变化时间的最大值（全局最近一次内容变化），无任何变化返回 None。
    """
    rows = conn.execute(
        "SELECT community, device_name, free_count, observed_at "
        "FROM map_observations WHERE source_type IN ('uia', 'manual') "
        "ORDER BY community, device_name, observed_at").fetchall()
    per_device = {}
    for r in rows:
        per_device.setdefault((r[0], r[1]), []).append((r[2], r[3]))
    latest_change = None
    for hist in per_device.values():
        if len(hist) < 2:
            continue
        current = hist[-1][0]
        if all(v == current for v, _ in hist):
            continue  # 从未变化
        # 当前值连续段的首个时间
        i = len(hist) - 1
        while i > 0 and hist[i][0] == current and hist[i - 1][0] == current:
            i -= 1
        t = hist[i][1]
        if latest_change is None or t > latest_change:
            latest_change = t
    return latest_change


def _last_heartbeat_at(conn):
    """Round 5 Task 3: 读取监测心跳表最近一次心跳时间。

    监测运行状态只由独立的心跳表决定；
    手动写入观测数据不能伪造"监测进程正在运行"。
    表不存在或无心跳记录返回 None。
    """
    try:
        row = conn.execute(
            "SELECT beat_at FROM map_heartbeat ORDER BY id DESC LIMIT 1"
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def _parse_iso(value):
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def get_map_status(conn):
    """获取全站地图状态摘要（供 /api/map-status 使用）。

    Round 4.6.1 新鲜度字段:
      - last_read_at:           UIA 最近读取时间（各设备最新观测的最大值）
      - last_content_change_at: 页面内容最近发生变化的时间（重复读取不算变化）
      - refresh_verified:       数据源刷新是否已验证
      - monitor_active:         监测程序心跳（最近心跳是否在阈值内）
      - server_now:             服务器当前时间（供前端计算展示）
      - observation_count:      真实（非 fixture）观测总条数

    Round 5 Task 3 修正:
      1. monitor_active 改由独立的 map_heartbeat 心跳表判断，
         手动写入观测数据不再影响运行状态。
      2. refresh_verified 限定证据窗口 REFRESH_EVIDENCE_WINDOW_SECONDS，
         历史上发生过内容变化不代表当前刷新一直有效。
      3. 逐设备维护 observed_at 与 stale 过期标志；
         一台设备更新不会把其余 12 台旧记录当成新数据。

    Round 5.1 Task 3 修正:
      1. 正常停止与安全停止立即写入 map_monitor_state，心跳未超时也立即
         判定为"监测已停止"（停止标记晚于最近心跳时生效）;
      2. 历史观测汇总（library / info_building）与有效近期观测汇总
         （library_recent / info_building_recent / recent_free）分离，
         部分设备过期时旧数据不混入近期空闲总数。

    Round 5.2 修正:
      1. 区域归类与容量合计改由 device_registry 提供
         （注册信息为唯一事实来源，不再硬编码设备名单与 130/100/30）;
      2. capacity 为 None 表示容量未知，不由空闲数反推。
    """
    obs = get_latest_observations(conn, include_fixture=False)
    obs_map = {(d["community"], d["device_name"]): d for d in obs}

    lib_free = lib_obs = info_free = info_obs = 0
    # Round 5.1: 有效近期观测汇总（仅统计未过期的设备）
    lib_free_recent = lib_obs_recent = 0
    info_free_recent = info_obs_recent = 0
    # Round 5.2: 已观测容量（按注册表逐台合计，容量未知按 0 计）
    lib_cap_obs = info_cap_obs = 0
    devices = []
    unobserved = []
    last_query = None
    now = datetime.now().astimezone()

    # Round 5 Task 3 #3: 逐设备观测时间与过期状态
    stale_device_count = 0
    fresh_device_count = 0

    for comm, name in sorted(TARGET_DEVICES):
        key = (comm, name)
        # Round 5.2: 区域归类由注册表提供
        zone = _registry_zone(comm, name)
        if key in obs_map:
            d = obs_map[key]
            observed_dt = _parse_iso(d["observed_at"])
            if observed_dt is not None:
                dev_stale = (now - observed_dt).total_seconds() > DEVICE_STALE_SECONDS
            else:
                dev_stale = True
            if dev_stale:
                stale_device_count += 1
            else:
                fresh_device_count += 1
            devices.append({
                "community": comm, "device_name": name,
                "free_count": d["free_count"],
                "observed_at": d["observed_at"],
                "status": d["status"],
                "stale": dev_stale,
            })
            if zone == LIBRARY_ZONE:
                lib_free += d["free_count"]
                lib_obs += 1
                lib_cap_obs += _registry_capacity(comm, name) or 0
            else:
                info_free += d["free_count"]
                info_obs += 1
                info_cap_obs += _registry_capacity(comm, name) or 0
            # Round 5.1: 近期汇总: 过期设备的不混入
            if not dev_stale:
                if zone == LIBRARY_ZONE:
                    lib_free_recent += d["free_count"]
                    lib_obs_recent += 1
                else:
                    info_free_recent += d["free_count"]
                    info_obs_recent += 1
            if last_query is None or d["observed_at"] > last_query:
                last_query = d["observed_at"]
        else:
            unobserved.append({"community": comm, "device_name": name})
            devices.append({
                "community": comm, "device_name": name,
                "free_count": None, "observed_at": None, "status": "unobserved",
                "stale": True,
            })

    # Round 5 Task 3 #1: 监测运行状态只看独立心跳表
    heartbeat_at = _last_heartbeat_at(conn)
    monitor_active = False
    if heartbeat_at is not None:
        hb_dt = _parse_iso(heartbeat_at)
        if hb_dt is not None:
            monitor_active = (now - hb_dt).total_seconds() <= MAP_MONITOR_STALE_SECONDS

    # Round 5.1 Task 3 #1: 正常停止/安全停止立即生效
    # 停止标记不早于最近一次心跳（同一秒也算停止），立即判定监测已停止；
    # 若停止标记之后又出现新的心跳（监测重启），仍按心跳判定运行。
    monitor_state_row = get_monitor_state(conn)
    monitor_state = None
    if monitor_state_row is not None:
        monitor_state = monitor_state_row["state"]
        if monitor_state_row["state"] == "stopped" and \
                (heartbeat_at is None or
                 monitor_state_row["updated_at"] >= heartbeat_at):
            monitor_active = False

    # Round 5 Task 3 #2: 刷新证据限定适用窗口
    last_content_change = _last_content_change(conn)
    refresh_verified = False
    lcc_dt = _parse_iso(last_content_change)
    if lcc_dt is not None:
        refresh_verified = (now - lcc_dt).total_seconds() <= REFRESH_EVIDENCE_WINDOW_SECONDS

    observation_count = conn.execute(
        "SELECT COUNT(*) FROM map_observations WHERE source_type IN ('uia', 'manual')"
    ).fetchone()[0]

    all_devices_stale = (len(obs_map) > 0 and fresh_device_count == 0)

    return {
        "total_capacity": TOTAL_CAPACITY,
        "total_observed": len(obs_map),
        "library": {"capacity": LIBRARY_CAPACITY, "observed": lib_obs,
                    "free": lib_free, "observed_capacity": lib_cap_obs},
        "info_building": {"capacity": INFO_CAPACITY, "observed": info_obs,
                          "free": info_free,
                          "observed_capacity": info_cap_obs},
        "library_recent": {"capacity": LIBRARY_CAPACITY,
                           "observed": lib_obs_recent,
                           "free": lib_free_recent},
        "info_building_recent": {"capacity": INFO_CAPACITY,
                                 "observed": info_obs_recent,
                                 "free": info_free_recent},
        "recent_free": lib_free_recent + info_free_recent,
        "recent_observed_devices": lib_obs_recent + info_obs_recent,
        "stale_free": (lib_free - lib_free_recent) +
                      (info_free - info_free_recent),
        "devices": devices,
        "unobserved_devices": unobserved,
        "last_query_at": last_query,
        "last_read_at": last_query,
        "last_content_change_at": last_content_change,
        "refresh_verified": refresh_verified,
        "refresh_evidence_window_seconds": REFRESH_EVIDENCE_WINDOW_SECONDS,
        "monitor_active": monitor_active,
        "monitor_state": monitor_state,
        "last_heartbeat_at": heartbeat_at,
        "fresh_device_count": fresh_device_count,
        "stale_device_count": stale_device_count,
        "all_devices_stale": all_devices_stale,
        "server_now": now.isoformat(timespec="seconds"),
        "observation_count": observation_count,
    }


def count_observations(conn):
    return conn.execute("SELECT COUNT(*) FROM map_observations").fetchone()[0]


def get_devices_with_observations(conn):
    return conn.execute(
        "SELECT COUNT(DISTINCT community || '|' || device_name) "
        "FROM map_observations").fetchone()[0]
