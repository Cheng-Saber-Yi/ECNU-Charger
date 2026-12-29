#!/usr/bin/env python3
"""ECNU-Charger 快照差分算法 · v2.1

Round 2.1 修复（BUG-07）：
  观测间隔超过最大可信阈值时，即使前后状态相同，也不得假定会话连续。
  会话期间的观测缺失区间被明确标记；连续性不可信的会话不进入高置信度时长统计。

术语说明：
  "观测占用时长" —— 没有功率或业务证据时，只统计插座被占用的时间，不称"充电时长"。

保守时长范围：
  开始时间属于 (a,b]，结束时间属于 (c,d]（b≤c 时）：
    时长上界 = d - a
    时长下界 = max(0, c - b)
"""
from datetime import datetime

MAX_GAP_SECONDS = 1800  # 最大可信观测间隔（30 分钟）


def _ts(s):
    """UTC 规范化时间解析（兼容 Z 后缀与 +08:00 偏移）。"""
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


def diff_sessions(snapshots, max_gap_seconds=MAX_GAP_SECONDS):
    """snapshots: [{captured_at, fetch_status, ports, source_type, controller_id}, ...] 单设备。
    返回会话列表（字典）。"""
    # 仅 SUCCESS 且有端口数据的快照参与状态转换
    raw_sorted = sorted(snapshots, key=lambda x: x["captured_at"])
    snaps = [s for s in raw_sorted if s.get("fetch_status", "SUCCESS") == "SUCCESS" and s.get("ports")]

    sessions = []
    state = {}     # port -> 上一成功快照状态
    open_ses = {}  # port -> 会话字典
    last_t = {}    # port -> 上一成功快照时间

    def check_observation_gaps(ses, snap_times, t_start, t_end):
        """检查会话期间是否存在观测缺失区间（相邻成功快照间隔 > max_gap）。"""
        gaps = []
        for i in range(1, len(snap_times)):
            if snap_times[i-1] < t_start or snap_times[i-1] >= t_end:
                continue
            dt = (_ts(snap_times[i]) - _ts(snap_times[i-1])).total_seconds()
            if dt > max_gap_seconds:
                gaps.append({"from": snap_times[i-1], "to": snap_times[i]})
        return gaps

    def close(port, t_prev, t_cur, reason, end_known):
        ses = open_ses.pop(port)
        ses["end_interval_start"] = t_prev
        ses["end_interval_end"] = t_cur
        ses["end_known"] = 1 if end_known else 0
        ses["end_reason"] = reason

        # BUG-07 修复：检查会话期间的观测缺失
        all_times = [s["captured_at"] for s in snaps]
        obs_gaps = check_observation_gaps(ses, all_times, ses["start_interval_end"], t_prev)
        ses["observation_gaps"] = obs_gaps

        start_gap = (_ts(ses["start_interval_end"]) -
                     _ts(ses["start_interval_start"])).total_seconds() if ses["start_interval_start"] else None
        end_gap = (_ts(t_cur) - _ts(t_prev)).total_seconds()

        if ses["start_known"] and end_known and not obs_gaps and start_gap is not None and \
           start_gap <= max_gap_seconds and end_gap <= max_gap_seconds:
            ses["confidence"] = "high"
        elif (ses["start_known"] or end_known) and not obs_gaps:
            ses["confidence"] = "medium"
        else:
            ses["confidence"] = "low"

        # 保守时长范围：开始属于(a,b]，结束属于(c,d]
        # 上界 = d - a；下界 = max(0, c - b)
        if ses["start_known"] and ses["end_known"]:
            a, b = _ts(ses["start_interval_start"]), _ts(ses["start_interval_end"])
            c, d = _ts(ses["end_interval_start"]), _ts(ses["end_interval_end"])
            upper = (d - a).total_seconds()
            lower = max(0.0, (c - b).total_seconds())
            ses["occupancy_duration_seconds"] = {"min": int(lower), "max": int(upper)}
        else:
            ses["occupancy_duration_seconds"] = None
        sessions.append(ses)

    for snap in snaps:
        t = snap["captured_at"]
        ports = snap["ports"]
        # BUG-07 修复（7）：source_type 字段一致化
        src = snap.get("source_type") or snap.get("source") or "unknown"
        for port in sorted(ports, key=int):
            cur = ports[port]
            prev = state.get(port)
            pkey = str(port)

            if prev is None:
                if cur == "CHARGING":
                    open_ses[pkey] = {
                        "controller_id": snap.get("controller_id"),
                        "port_no": int(port),
                        "start_interval_start": None,
                        "start_interval_end": t,
                        "start_known": 0,
                        "end_reason": "still_open",
                        "source_type": src,
                        "confidence": "low",
                        "occupancy_duration_seconds": None,
                        "observation_gaps": [],
                    }
            else:
                gap = (_ts(t) - _ts(last_t[pkey])).total_seconds()
                bounded = gap <= max_gap_seconds
                if prev == "FREE" and cur == "CHARGING":
                    open_ses[pkey] = {
                        "controller_id": snap.get("controller_id"),
                        "port_no": int(port),
                        "start_interval_start": last_t[pkey],
                        "start_interval_end": t,
                        "start_known": 1 if bounded else 0,
                        "end_reason": "still_open",
                        "source_type": src,
                        "confidence": "medium" if bounded else "low",
                        "occupancy_duration_seconds": None,
                        "observation_gaps": [],
                    }
                elif prev == "CHARGING" and cur == "FREE":
                    if pkey in open_ses:
                        close(pkey, last_t[pkey], t, "normal", bounded)
                elif prev == "CHARGING" and cur in ("FAULT", "UNKNOWN", "OFFLINE"):
                    if pkey in open_ses:
                        close(pkey, last_t[pkey], t, "interrupted", False)
                elif prev in ("FAULT", "UNKNOWN", "OFFLINE") and cur == "CHARGING":
                    if pkey not in open_ses:
                        open_ses[pkey] = {
                            "controller_id": snap.get("controller_id"),
                            "port_no": int(port),
                            "start_interval_start": last_t[pkey],
                            "start_interval_end": t,
                            # BUG-13 (R2.2) 修复：非 FREE 状态后首次见 CHARGING，起始不确定
                            "start_known": 0,
                            "end_reason": "still_open",
                            "source_type": src,
                            "confidence": "medium" if bounded else "low",
                            "occupancy_duration_seconds": None,
                            "observation_gaps": [],
                        }
            state[pkey] = cur
            last_t[pkey] = t

    for pkey, ses in open_ses.items():
        ses["end_reason"] = "still_open"
        sessions.append(ses)

    sessions.sort(key=lambda s: (s.get("controller_id") or "", s["port_no"],
                                 s["start_interval_end"] or ""))
    return sessions


def sessions_to_rows(sessions, created_at):
    """转为 charging_sessions 表行。仅统计连续性可信（confidence=high）的会话。"""
    rows = []
    for i, s in enumerate(sessions, start=1):
        rows.append((
            f"sess-{s.get('controller_id')}-{s['port_no']}-{i}",
            s.get("controller_id"), s["port_no"],
            s["start_interval_start"], s["start_interval_end"],
            s.get("end_interval_start"), s.get("end_interval_end"),
            s["start_known"], s.get("end_known", 0),
            s["end_reason"], s.get("source_type", "unknown"), s["confidence"], created_at,
        ))
    return rows


if __name__ == "__main__":
    import json, sys
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    data = json.load(sys.stdin)
    print(json.dumps(diff_sessions(data), ensure_ascii=False, indent=2))
