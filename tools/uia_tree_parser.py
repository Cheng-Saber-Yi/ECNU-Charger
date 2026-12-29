#!/usr/bin/env python3
"""ECNU-Charger Round 5.2 · UIA 控件树正式解析模块

从 refresh_nav_probe.ps1 采集的真实控件树中提取结构化数据:
- 探测文件解析（PAGE / CONTROL / SUMMARY / PROBE_ERROR 行）;
- 设备条目提取（小区名称 / 设备名称 / 地址 / 空闲数量 / 已满）;
- 页面识别（基于结构特征，不依赖单一文本存在性）;
- 解析统计（总数 / 成功 / 重复 / 异常）。

设计约束（Round 5.2 审计要求）:
- "已满" 解析为 available_count = 0;
- 不假定设备容量为 10（真实数据已出现空闲 11 与 12），容量未知为 None;
- 保留设备原始名称，不合并 "图书馆东侧1号" 与 "图书馆东侧1号机";
- 不得仅根据 "首页" 或 "设备地图" 文本是否存在判断页面
  （两页控件树同时包含主页背景控件与底部导航）。

本模块只做只读解析，不点击任何内容。
"""
import json
import re
from collections import Counter

try:
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ADAPTER_NAME = "uia_tree_parser"
ADAPTER_VERSION = "round5.2-1.0"

# ---------------- 探测文件解析 ----------------

class UiaCapture:
    """一次控件树采集的结果。"""

    def __init__(self, page_info, controls, summary, errors):
        self.page_info = page_info
        self.controls = controls
        self.summary = summary
        self.errors = errors

    def names(self):
        return [c["name"] for c in self.controls]


def parse_probe_line(line):
    """解析单行探测输出，返回 (kind, data) 或 None。"""
    line = line.strip()
    for prefix in ("PAGE,", "CONTROL,", "SUMMARY,", "PROBE_ERROR,"):
        if line.startswith(prefix):
            kind = prefix[:-1]
            try:
                return kind, json.loads(line[len(prefix):])
            except json.JSONDecodeError:
                return kind, None
    return None


def parse_probe_file(path, encoding="utf-8"):
    """解析探测输出文件。返回 UiaCapture。"""
    page_info, summary, errors = None, {}, []
    controls = []
    with open(path, encoding=encoding) as f:
        for line in f:
            parsed = parse_probe_line(line)
            if not parsed:
                continue
            kind, data = parsed
            if kind == "PAGE":
                page_info = data
            elif kind == "CONTROL":
                if data is not None:
                    controls.append(data)
            elif kind == "SUMMARY":
                summary = data or {}
            elif kind == "PROBE_ERROR":
                errors.append(data)
    return UiaCapture(page_info, controls, summary, errors)


# ---------------- 设备条目提取 ----------------

_COMMUNITY_RE = re.compile(r"^小区名称[：:]\s*(.+)$")
_DEVICE_RE = re.compile(r"^设备名称[：:]\s*(.+?)\s*[（(](\d+)米[)）]$")
_FREE_RE = re.compile(r"^空闲[（(](\d+)[)）]$")
_FULL_TEXT = "已满"
# 状态行与设备行之间的辅助文本节点（图标字体等），提取时跳过
_MAX_GAP = 4


def extract_devices(controls):
    """从控件列表提取设备条目。

    返回:
      {
        "devices": [{community, device_name, distance_m, address,
                     available_count, status, capacity}],
        "issues": [str],           # 异常（缺状态、缺地址、重复等）
        "stats": {total, parsed_ok, duplicates, anomalies},
      }

    - "已满" → available_count = 0, status = "FULL";
    - capacity 一律为 None（容量未知），不由空闲数反推;
    - 设备名称保留原始文本，不做合并。
    """
    devices = []
    issues = []
    cur = None
    current_community = None  # 小区名称行位于设备名称行之前，需跨设备持久跟踪

    for c in controls:
        name = (c.get("name") or "").strip()
        if not name:
            continue
        m = _COMMUNITY_RE.match(name)
        if m:
            current_community = m.group(1).strip()
            continue
        m = _DEVICE_RE.match(name)
        if m:
            if cur is not None:
                issues.append(f"设备 {cur['device_name']} 缺少状态文本")
                cur["quality"] = "missing_status"
                devices.append(cur)
            cur = {
                "community": current_community,
                "device_name": m.group(1),
                "distance_m": int(m.group(2)),
                "address": None,
                "available_count": None,
                "status": None,
                "capacity": None,
                "quality": "ok",
            }
            continue
        if cur is None:
            continue
        m = _FREE_RE.match(name)
        if m:
            cur["available_count"] = int(m.group(1))
            cur["status"] = "FREE"
            devices.append(cur)
            cur = None
            continue
        if name == _FULL_TEXT:
            cur["available_count"] = 0
            cur["status"] = "FULL"
            devices.append(cur)
            cur = None
            continue
        if cur["address"] is None and _looks_like_address(name):
            cur["address"] = name
            continue

    if cur is not None:
        issues.append(f"设备 {cur['device_name']} 缺少状态文本")
        cur["quality"] = "missing_status"
        devices.append(cur)

    # 统计（按复合键 community|device_name 去重，避免跨小区同名误判）
    key_counts = Counter(
        (d.get("community"), d.get("device_name")) for d in devices)
    duplicates = sorted(
        f"{k[0]}|{k[1]}" for k, cnt in key_counts.items() if cnt > 1)
    for d in devices:
        is_dup = key_counts[(d.get("community"), d.get("device_name"))] > 1
        d["is_duplicate"] = is_dup
        if is_dup and d["quality"] == "ok":
            d["quality"] = "duplicate"
    parsed_ok = sum(1 for d in devices
                    if d["status"] is not None and d["quality"] == "ok")
    anomalies = [d for d in devices if d["status"] is None]
    for d in anomalies:
        issues.append(f"设备 {d['device_name']} 未解析到状态")

    stats = {
        "total": len(devices),
        "parsed_ok": parsed_ok,
        "duplicates": len(duplicates),
        "duplicate_names": duplicates,
        "anomalies": len(anomalies),
    }
    return {"devices": devices, "issues": issues, "stats": stats}


def _looks_like_address(text):
    """启发式判断是否为地址文本（含 '路'/'号'/'校区' 等，且非设备/状态行）。"""
    if _DEVICE_RE.match(text) or _COMMUNITY_RE.match(text) \
            or _FREE_RE.match(text) or text == _FULL_TEXT:
        return False
    return ("路" in text or "号" in text or "校区" in text or "镇" in text) \
        and len(text) >= 6


def parse_probe_devices(path):
    """解析探测文件并提取设备（便捷入口）。"""
    capture = parse_probe_file(path)
    parsed = extract_devices(capture.controls)
    parsed["page_info"] = capture.page_info
    parsed["summary"] = capture.summary
    parsed["probe_errors"] = capture.errors
    return parsed


# ---------------- 页面识别（结构特征） ----------------

def _visible_indices(controls):
    """返回未离屏控件的索引（无 offscreen 信息时视为可见）。"""
    return [i for i, c in enumerate(controls)
            if not c.get("offscreen")]


def identify_page(controls):
    """基于结构特征识别当前页面（Round 5.3 改进版）。

    审计约束:
    - 不得仅根据 "首页" 或 "设备地图" 文本是否存在判断页面
      （两页控件树同时包含主页背景控件与底部导航）;
    - 不得使用固定控件数量作为页面判断条件
      （真实主页已出现 43 控件与 392 控件两个形态）;
    - 允许主页存在后台地图控件，也允许主页完全没有设备列表;
    - 不能确认页面时返回 unknown，不得猜测。

    结构信号（优先使用当前可见控件，即 offscreen != true）:
      map:   可见 "地图" 标题之后紧跟可见 Image 控件（地图本体）;
      home:  无可见地图 Image，且存在主页内容特征
             （"常用设备" 标题 / 设备列表 / 横幅图片占位 之一）。

    返回:
      {"page": "map"|"home"|"unknown",
       "signals": {...}, "reason": str}
    """
    names = [(c.get("name") or "").strip() for c in controls]
    n = len(names)
    vis = _visible_indices(controls)

    # 信号 1: 可见 "地图" 标题之后紧跟可见 Image 控件（地图本体）
    map_image_after_map_title = False
    for i in vis:
        if names[i] == "地图" and i + 1 < n:
            j = i + 1
            if j in vis and controls[j].get("type") == "ControlType.Image":
                map_image_after_map_title = True
            break

    # 信号 2: 可见版权行之前的图片占位文本数量
    banner_images_before_copyright = 0
    copyright_idx = None
    for i in vis:
        if names[i].startswith("©") and "Tencent" in names[i]:
            copyright_idx = i
            break
    if copyright_idx is not None:
        for i in vis:
            if i >= copyright_idx:
                break
            if names[i].startswith("要获取缺失的图片说明"):
                banner_images_before_copyright += 1

    # 信号 3: 设备列表（允许后台存在，仅作参考信号）
    has_device_list = any(_DEVICE_RE.match(names[i]) for i in vis)

    # 信号 4: 主页内容特征（Round 5.3: 覆盖 43 控件主页形态）
    has_home_content = any(names[i] == "常用设备" for i in vis)

    # 信号 5: "地图" 标题存在（弱信号，不强判 map）
    has_map_title = any(names[i] == "地图" for i in vis)

    signals = {
        "map_image_after_map_title": map_image_after_map_title,
        "banner_images_before_copyright": banner_images_before_copyright,
        "has_device_list": has_device_list,
        "has_home_content": has_home_content,
        "has_map_title": has_map_title,
        "control_count": n,
    }

    # Round 5.7 判定规则:
    # map: 可见地图 Image → 强信号
    # home: 无地图 Image + 无设备列表 + 有主页特征 → 弱但可信
    # unknown/ambiguous: 有设备列表但无地图 Image（可能是地图页
    #   Image 加载延迟，也可能是主页后台设备列表）→ 不猜测
    if map_image_after_map_title:
        return {"page": "map", "signals": signals,
                "reason": "可见地图标题后存在地图 Image"}
    if has_device_list:
        # 有设备列表但无地图 Image: 可能是地图页 Image 加载中，
        # 也可能是主页后台设备列表 → 不猜测
        if has_home_content:
            return {"page": "ambiguous", "signals": signals,
                    "reason": "有设备列表与主页特征但无地图 Image，"
                              "可能是地图页 Image 加载中或主页后台列表"}
        return {"page": "unknown", "signals": signals,
                "reason": "有设备列表但无地图 Image 且无主页特征"}
    if has_home_content or banner_images_before_copyright >= 1:
        return {"page": "home", "signals": signals,
                "reason": "无地图 Image 且无设备列表，存在主页特征"}
    return {"page": "unknown", "signals": signals,
            "reason": "结构信号不足或相互矛盾，需人工确认"}
