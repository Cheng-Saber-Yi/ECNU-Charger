#!/usr/bin/env python3
"""ECNU-Charger Round 5.12 · 地图区域状态记录与新鲜度分级

区分四种证据等级:
  F0: 仅截图或 UIA 重新采集（无变化证据）;
  F1: 地图位置、设备排序或设备距离变化（可能仅客户端）;
  F2: 设备列表重新加载（来源新鲜度未知）;
  F3: 同一设备状态变化得到独立对照证据支持（真实验证）。

核心原则:
- 距离变化 ≠ 状态变化;
- 排序变化 ≠ 身份集合变化;
- 列表重新出现 ≠ 服务器数据已刷新;
- freshness_verified 默认 false，仅在 F3 级别才为 true。
"""
import hashlib
import json

# 新鲜度等级
FRESHNESS_F0 = "F0_recollect_only"
FRESHNESS_F1 = "F1_position_or_order_changed"
FRESHNESS_F2 = "F2_list_reloaded"
FRESHNESS_F3 = "F3_status_change_verified"

# 各等级说明
FRESHNESS_DESCRIPTIONS = {
    FRESHNESS_F0: "仅重新采集，无变化证据",
    FRESHNESS_F1: "位置/排序/距离变化（可能仅客户端效果）",
    FRESHNESS_F2: "设备列表重新加载（来源新鲜度未知）",
    FRESHNESS_F3: "同一设备状态变化有独立证据支持（真实验证）",
}


class DeviceListFingerprint:
    """设备列表指纹。

    区分四种维度:
    - 身份集合: 哪些设备出现（顺序无关）;
    - 排序: 设备出现顺序;
    - 距离: 各设备距离值;
    - 状态: 各设备空闲数量。
    """

    def __init__(self, devices):
        """devices: [{community, device_name, distance_m, available_count}]"""
        self.devices = devices
        self.identity = frozenset(
            (d["community"], d["device_name"]) for d in devices)
        self.ordering = [(d["community"], d["device_name"])
                         for d in devices]
        self.distances = {
            (d["community"], d["device_name"]): d.get("distance_m")
            for d in devices}
        self.statuses = {
            (d["community"], d["device_name"]): d.get("available_count")
            for d in devices}

    def compare(self, other):
        """比较两个指纹，返回差异报告。"""
        if not isinstance(other, DeviceListFingerprint):
            return {"error": "type_mismatch"}
        common_keys = self.identity & other.identity
        report = {
            "identity_changed":
                self.identity != other.identity,
            "ordering_changed":
                self.ordering != other.ordering,
            "distance_changed": any(
                self.distances.get(k) != other.distances.get(k)
                for k in common_keys),
            "status_changed": any(
                self.statuses.get(k) != other.statuses.get(k)
                for k in common_keys),
        }
        report["added"] = sorted(other.identity - self.identity)
        report["removed"] = sorted(self.identity - other.identity)
        report["status_changes"] = {
            k: {"before": self.statuses.get(k),
                "after": other.statuses.get(k)}
            for k in common_keys
            if self.statuses.get(k) != other.statuses.get(k)
        }
        return report

    def to_dict(self):
        return {
            "identity": sorted([list(x) for x in self.identity]),
            "ordering": [list(x) for x in self.ordering],
            "distances": {f"{k[0]}|{k[1]}": v
                          for k, v in self.distances.items()},
            "statuses": {f"{k[0]}|{k[1]}": v
                         for k, v in self.statuses.items()},
        }


def classify_freshness(before, after, independent_evidence=None):
    """根据前后两次设备列表指纹判定新鲜度等级。

    Round 6 修复: 同一 UIA 来源的状态变化只能作为候选证据。
    F3 必须有独立对照（independent_evidence），否则降级为 F2。

    参数:
    - before: DeviceListFingerprint 或 None（首次采集）
    - after: DeviceListFingerprint
    - independent_evidence: dict 或 None。
      独立证据必须包含:
        - source: 来源标识（如 "mobile_observation"）
        - device: 设备标识
        - timestamp: 观测时间
        - status: 对应状态值

    返回: (level, description, evidence)
    """
    evidence = {}

    if before is None:
        return (FRESHNESS_F0,
                FRESHNESS_DESCRIPTIONS[FRESHNESS_F0],
                {"reason": "首次采集，无对照"})

    diff = before.compare(after)
    evidence["diff"] = {
        "identity_changed": diff["identity_changed"],
        "ordering_changed": diff["ordering_changed"],
        "distance_changed": diff["distance_changed"],
        "status_changed": diff["status_changed"],
    }

    if diff["status_changed"]:
        if _is_valid_independent_evidence(independent_evidence):
            return (FRESHNESS_F3,
                    FRESHNESS_DESCRIPTIONS[FRESHNESS_F3],
                    evidence)
        # Round 6 修复: 同源状态变化只是候选，不能直接判 F3
        return ("F2_status_change_candidate",
                "同一 UIA 来源观测到状态变化，"
                "缺少独立对照证据，不能确认为 F3",
                evidence)

    if diff["identity_changed"]:
        return (FRESHNESS_F2,
                FRESHNESS_DESCRIPTIONS[FRESHNESS_F2],
                evidence)

    if diff["ordering_changed"] or diff["distance_changed"]:
        return (FRESHNESS_F1,
                FRESHNESS_DESCRIPTIONS[FRESHNESS_F1],
                evidence)

    return (FRESHNESS_F0,
            FRESHNESS_DESCRIPTIONS[FRESHNESS_F0],
            evidence)


def _is_valid_independent_evidence(evidence):
    """验证独立证据是否有效。

    独立证据必须:
    1. 非 None、非空 dict;
    2. 包含 source（来源标识）;
    3. 包含 device（设备标识）;
    4. 包含 timestamp（观测时间）;
    5. 包含 status（对应状态值）;
    6. source 不能与 UIA 采集相同（非 "uia"）。
    """
    if not evidence or not isinstance(evidence, dict):
        return False
    required = ("source", "device", "timestamp", "status")
    for key in required:
        if key not in evidence or not evidence[key]:
            return False
    if evidence["source"] == "uia":
        return False  # 同源不算独立
    return True


def compute_region_hash(image_bytes):
    """计算地图区域截图的哈希指纹。"""
    return hashlib.sha256(image_bytes).hexdigest()


def is_safe_drag_area(win_rect, x, y, margin=30):
    """判断坐标是否在安全拖动区域内。

    安全区域条件:
    - 在窗口内部;
    - 避开顶部导航栏（上 12%）;
    - 避开底部设备列表（下 35%）;
    - 避开左右边缘（左右 15%）;
    - 避开右下角定位按钮区域。
    """
    if not win_rect:
        return False, "no_window_rect"
    w = win_rect["right"] - win_rect["left"]
    h = win_rect["bottom"] - win_rect["top"]
    if w <= 0 or h <= 0:
        return False, "invalid_window_rect"

    rel_x = (x - win_rect["left"]) / w
    rel_y = (y - win_rect["top"]) / h

    if rel_y < 0.12:
        return False, "too_close_to_nav_bar"
    if rel_y > 0.65:
        return False, "too_close_to_device_list"
    if rel_x < 0.15 or rel_x > 0.85:
        return False, "too_close_to_edge"
    # 避开右下角
    if rel_x > 0.75 and rel_y > 0.50:
        return False, "near_location_button"
    return True, "safe"


def compute_drag_plan(win_rect, drag_pixels=40):
    """计算 A→B→A 拖动计划。

    返回:
    {
        "center": (x, y),           地图安全区域中心
        "start": (x, y),           拖动起点（中心偏左）
        "end": (x, y),             拖动终点（中心偏右）
        "drag_distance": int,       拖动像素数
    }
    """
    if not win_rect:
        return None
    w = win_rect["right"] - win_rect["left"]
    h = win_rect["bottom"] - win_rect["top"]
    if w <= 0 or h <= 0:
        return None

    # 地图安全区域中心: 窗口中偏上（避开底部设备列表）
    center_x = win_rect["left"] + w // 2
    center_y = win_rect["top"] + int(h * 0.35)  # 上 1/3 与下 2/3 之间

    # 验证中心点安全
    ok, reason = is_safe_drag_area(win_rect, center_x, center_y)
    if not ok:
        return None

    half = drag_pixels // 2
    return {
        "center": (center_x, center_y),
        "start": (center_x - half, center_y),
        "end": (center_x + half, center_y),
        "drag_distance": drag_pixels,
    }


def validate_drag_plan(plan, win_rect):
    """验证拖动计划的安全性。

    返回 (ok, errors)。
    """
    errors = []
    if not plan:
        return False, ["plan_is_none"]
    for point_name in ("start", "end"):
        point = plan.get(point_name)
        if not point or len(point) != 2:
            errors.append(f"{point_name}_invalid")
            continue
        ok, reason = is_safe_drag_area(win_rect, point[0], point[1])
        if not ok:
            errors.append(f"{point_name}_unsafe:{reason}")
    if plan.get("drag_distance", 0) > 50:
        errors.append("drag_distance_too_large")
    if plan.get("drag_distance", 0) < 10:
        errors.append("drag_distance_too_small")
    return len(errors) == 0, errors
