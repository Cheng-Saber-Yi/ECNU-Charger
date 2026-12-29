#!/usr/bin/env python3
"""ECNU-Charger Round 5.2 · 设备注册表（单一事实来源）

职责:
- 已确认目标设备（13 台）及其注册容量（每台 10 口，来自 Round 3 逐口
  实测确认，而非假设）;
- 区域层级（图书馆充电区 / 信息楼充电区）;
- 待确认设备表（pending_devices）: 控件树中出现但未注册的设备只进
  待确认表，绝不自动进入正式监测，也绝不覆盖已有设备映射;
- 地图级数据与插座级数据严格区分: 本模块只处理地图级（设备空闲数），
  不推断插座编号。

容量原则（Round 5.2 审计要求）:
- 容量只能来自人工核验的注册信息，未知容量为 None;
- 不得根据当前空闲数量反推总容量
  （真实数据已出现空闲 11 与 12 的设备）;
- validate_free_count 仅在容量已知时检查上界。
"""

# ================================================================
# 已确认目标设备（community, device_name, capacity）
# capacity=10 来自 Round 3 逐口观测确认（每台 10 个插座），
# 是注册信息而非假设。
# ================================================================

_REGISTERED = [
    ("闵行华师大", "图书馆东侧1号机", 10),
    ("闵行华师大", "图书馆东侧2号机", 10),
    ("闵行华师大", "图书馆东侧3号机", 10),
    ("闵行华师大", "图书馆东侧4号机", 10),
    ("华东师范大学闵行校区", "图书馆东侧1号", 10),
    ("华东师范大学闵行校区", "图书馆东侧2号", 10),
    ("华东师范大学闵行校区", "图书馆东侧3号", 10),
    ("华东师范大学闵行校区", "图书馆东侧4号", 10),
    ("华东师范大学闵行校区", "图书馆东侧5号", 10),
    ("华东师范大学闵行校区", "图书馆东侧6号", 10),
    ("华东师范大学闵行校区", "信息楼北侧1号", 10),
    ("华东师范大学闵行校区", "信息楼北侧2号", 10),
    ("华东师范大学闵行校区", "信息楼北侧3号", 10),
]

LIBRARY_ZONE = "library"
INFO_ZONE = "info_building"

_ZONE_OF_DEVICE = {}
for _comm, _name, _cap in _REGISTERED:
    if _name.startswith("信息楼"):
        _ZONE_OF_DEVICE[(_comm, _name)] = INFO_ZONE
    else:
        _ZONE_OF_DEVICE[(_comm, _name)] = LIBRARY_ZONE

ZONE_NAMES = {
    LIBRARY_ZONE: "图书馆充电区",
    INFO_ZONE: "信息楼充电区",
}

# 区域物理容量（来自注册容量合计，13 台 × 10 口）
LIBRARY_CAPACITY = sum(cap for c, n, cap in _REGISTERED
                       if _ZONE_OF_DEVICE[(c, n)] == LIBRARY_ZONE)   # 100
INFO_CAPACITY = sum(cap for c, n, cap in _REGISTERED
                    if _ZONE_OF_DEVICE[(c, n)] == INFO_ZONE)        # 30
TOTAL_CAPACITY = LIBRARY_CAPACITY + INFO_CAPACITY                    # 130

REGISTRY_NAME = "device_registry"
REGISTRY_VERSION = "round5.2-1.0"

# 兼容导出: {(community, device_name)} 集合
TARGET_DEVICES = frozenset((c, n) for c, n, _cap in _REGISTERED)


def registered_devices():
    """返回已注册目标设备列表（含容量与区域）。"""
    return [
        {"community": c, "device_name": n, "capacity": cap,
         "zone": _ZONE_OF_DEVICE[(c, n)]}
        for c, n, cap in _REGISTERED
    ]


def target_devices():
    """已注册目标设备集合 {(community, device_name)}。"""
    return TARGET_DEVICES


def capacity_of(community, device_name):
    """已注册设备的容量; 未注册设备返回 None（容量未知）。"""
    for c, n, cap in _REGISTERED:
        if c == community and n == device_name:
            return cap
    return None


def zone_of(community, device_name):
    """设备所属区域; 未注册返回 None。"""
    return _ZONE_OF_DEVICE.get((community, device_name))


def is_registered(community, device_name):
    """设备名称保留原始文本，不做模糊合并:
    "图书馆东侧1号" 与 "图书馆东侧1号机" 是两台不同设备。"""
    return (community, device_name) in target_devices()


# ---------------- 待确认设备表 ----------------

PENDING_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_devices (
    community TEXT NOT NULL,
    device_name TEXT NOT NULL,
    first_observed_at TEXT NOT NULL,
    last_observed_at TEXT NOT NULL,
    observation_count INTEGER DEFAULT 1,
    latest_free_count INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    note TEXT,
    PRIMARY KEY (community, device_name)
)
"""


def ensure_pending_table(conn):
    conn.executescript(PENDING_SCHEMA)
    conn.commit()


def upsert_pending_device(conn, community, device_name, free_count,
                          observed_at, note=""):
    """记录/更新待确认设备。只新增或更新待确认表，不影响正式注册映射。

    返回 observation_count（累计观测次数）。
    """
    from datetime import datetime
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    observed_at = observed_at or now
    row = conn.execute(
        "SELECT observation_count FROM pending_devices "
        "WHERE community = ? AND device_name = ?",
        (community, device_name)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO pending_devices (community, device_name, "
            "first_observed_at, last_observed_at, observation_count, "
            "latest_free_count, status, note) VALUES (?, ?, ?, ?, 1, ?, "
            "'pending', ?)",
            (community, device_name, observed_at, now, free_count, note))
        count = 1
    else:
        count = row[0] + 1
        conn.execute(
            "UPDATE pending_devices SET last_observed_at = ?, "
            "observation_count = ?, latest_free_count = ?, status = "
            "'pending' WHERE community = ? AND device_name = ?",
            (now, count, free_count, community, device_name))
    conn.commit()
    return count


def list_pending_devices(conn):
    rows = conn.execute(
        "SELECT community, device_name, first_observed_at, last_observed_at, "
        "observation_count, latest_free_count, status, note "
        "FROM pending_devices ORDER BY observation_count DESC, "
        "community, device_name").fetchall()
    keys = ["community", "device_name", "first_observed_at",
            "last_observed_at", "observation_count", "latest_free_count",
            "status", "note"]
    return [dict(zip(keys, r)) for r in rows]


def split_registered_and_pending(devices):
    """把解析出的设备列表分为 (已注册目标, 待确认)。

    设备名称保留原始文本，不做合并;
    待确认设备不进入正式监测，也不修改已有注册映射。
    """
    targets, pending = [], []
    for d in devices:
        key = (d.get("community"), d.get("device_name"))
        if key in target_devices():
            targets.append(d)
        else:
            pending.append(d)
    return targets, pending
