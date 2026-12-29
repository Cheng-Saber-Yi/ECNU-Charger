#!/usr/bin/env python3
"""ECNU-Charger 历史统计模块 · v2.1

Round 2.1 修复：
  BUG-07 配套：时长分布仅统计高置信度（confidence=high 且无观测缺失）会话；
  时长使用保守区间 [max(0,c-b), d-a] 的中点，不再将下界当作精确时长；
  术语改为"观测占用时长"（无功率数据，不称充电时长）。

用法：
  python tools/stats.py --db data/mock_history.db
  python tools/stats.py --db data/mock_history.db --json out.json
"""
import json
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from db import connect  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

COVERAGE_THRESHOLD = 0.5
SHANGHAI_OFFSET_HOURS = 8  # Asia/Shanghai = UTC+8（无夏令时）


def _ts(s):
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    from datetime import datetime
    return datetime.fromisoformat(s)


def to_shanghai(utc_str):
    """将 UTC 时间戳转换为 Asia/Shanghai 时区的 (date_str, hour_str)。
    不依赖运行环境的默认时区。"""
    from datetime import datetime, timedelta, timezone
    dt = _ts(utc_str)
    if dt is None:
        return None, None
    sh_dt = dt + timedelta(hours=SHANGHAI_OFFSET_HOURS)
    return sh_dt.strftime("%Y-%m-%d"), sh_dt.strftime("%Y-%m-%dT%H")


def _valid_snapshots(conn):
    rows = conn.execute(
        "SELECT snapshot_id, controller_id, captured_at, source_type FROM snapshots "
        "WHERE fetch_status = 'SUCCESS' ORDER BY captured_at").fetchall()
    out = []
    for r in rows:
        ports = dict(conn.execute(
            "SELECT port_no, status FROM port_status_history WHERE snapshot_id = ?",
            (r["snapshot_id"],)).fetchall())
        out.append({"snapshot_id": r["snapshot_id"], "controller_id": r["controller_id"],
                    "captured_at": r["captured_at"], "source_type": r["source_type"],
                    "ports": {str(k): v for k, v in ports.items()}})
    return out


def hourly_avg_free(snaps):
    """Asia/Shanghai 时区每小时平均空闲插座数。"""
    buckets = defaultdict(list)
    for s in snaps:
        _, hour = to_shanghai(s["captured_at"])
        if hour is None:
            continue
        free = sum(1 for v in s["ports"].values() if v == "FREE")
        buckets[hour].append(free)
    return {h: round(sum(v) / len(v), 2) for h, v in sorted(buckets.items())}


def daily_free_rate(snaps):
    """Asia/Shanghai 时区每日空闲率。"""
    day_total, day_free = defaultdict(int), defaultdict(int)
    for s in snaps:
        d, _ = to_shanghai(s["captured_at"])
        if d is None:
            continue
        for v in s["ports"].values():
            day_total[d] += 1
            if v == "FREE":
                day_free[d] += 1
    return {d: round(day_free[d] / day_total[d], 4) for d in sorted(day_total) if day_total[d]}


def device_usage(snaps):
    total, charging = defaultdict(int), defaultdict(int)
    for s in snaps:
        cid = s["controller_id"]
        for v in s["ports"].values():
            total[cid] += 1
            if v == "CHARGING":
                charging[cid] += 1
    return {cid: round(charging[cid] / total[cid], 4) for cid in sorted(total) if total[cid]}


def duration_distribution(sessions):
    """观测占用时长分布（小时）。

    BUG-07 配套修复：
    - 仅统计 confidence=high（start/end 已知且无观测缺失区间）的会话；
    - 使用保守区间 [max(0,c-b), d-a] 的中点入桶，不将下界当精确时长；
    - 其余会话计入 not_counted（原因分类）。
    """
    buckets = {"0-1": 0, "1-2": 0, "2-3": 0, "3-4": 0, "4-6": 0, "6-8": 0, "8+": 0}
    not_counted = {"low_confidence": 0, "unknown_bounds": 0, "interrupted": 0, "still_open": 0}
    for s in sessions:
        if s.get("end_reason") == "interrupted":
            not_counted["interrupted"] += 1
            continue
        if s.get("end_reason") == "still_open":
            not_counted["still_open"] += 1
            continue
        if s.get("confidence") != "high":
            not_counted["low_confidence" if (s.get("start_known") or s.get("end_known")) else "unknown_bounds"] += 1
            continue
        if not (s.get("start_known") and s.get("end_known")):
            not_counted["unknown_bounds"] += 1
            continue
        # 保守区间：开始属于(a,b]，结束属于(c,d] → 时长范围 [max(0,c-b), d-a]，中点入桶
        a, b = _ts(s["start_interval_start"]), _ts(s["start_interval_end"])
        c, d = _ts(s["end_interval_start"]), _ts(s["end_interval_end"])
        if not (a and b and c and d):
            not_counted["unknown_bounds"] += 1
            continue
        upper = (d - a).total_seconds()
        lower = max(0.0, (c - b).total_seconds())
        h = (lower + upper) / 2 / 3600
        if h < 1: buckets["0-1"] += 1
        elif h < 2: buckets["1-2"] += 1
        elif h < 3: buckets["2-3"] += 1
        elif h < 4: buckets["3-4"] += 1
        elif h < 6: buckets["4-6"] += 1
        elif h < 8: buckets["6-8"] += 1
        else: buckets["8+"] += 1
    return {"buckets": buckets, "not_counted": not_counted,
            "note": "观测占用时长（非充电时长）；保守区间中点入桶"}


def peak_hours(snaps, top=3):
    """Asia/Shanghai 时区高峰时段。"""
    hourly_charging = defaultdict(int)
    for s in snaps:
        _, hour = to_shanghai(s["captured_at"])
        if hour is None:
            continue
        hourly_charging[hour] += sum(1 for v in s["ports"].values() if v == "CHARGING")
    ranked = sorted(hourly_charging.items(), key=lambda kv: -kv[1])[:top]
    return [{"hour": h, "charging_observations": n} for h, n in ranked]


def coverage(snaps, controllers_n=9, interval_minutes=10, days=7, threshold=COVERAGE_THRESHOLD):
    expected = controllers_n * days * 24 * 60 // interval_minutes
    actual = len(snaps)
    rate = actual / expected if expected else 0
    return {"expected": expected, "actual": actual, "rate": round(rate, 4),
            "sample_insufficient": rate < threshold}


def analyze(db_path, interval_minutes=10, days=7):
    """输出统计结果。is_mock 标识数据来源（前端禁止真实模式展示模拟统计）。"""
    conn = connect(db_path)
    try:
        snaps = _valid_snapshots(conn)
        sessions = conn.execute(
            "SELECT controller_id, port_no, start_interval_start, start_interval_end, "
            "end_interval_start, end_interval_end, start_known, end_known, end_reason, "
            "source AS source_type, confidence FROM charging_sessions").fetchall()
        sessions = [dict(r) for r in sessions]
        n_controllers = conn.execute("SELECT COUNT(*) AS n FROM controllers").fetchone()["n"]
        is_mock = "mock" in os.path.basename(db_path)

        result = {
            "db": os.path.basename(db_path),
            "is_mock": is_mock,
            "valid_snapshots": len(snaps),
            "hourly_avg_free": hourly_avg_free(snaps),
            "daily_free_rate": daily_free_rate(snaps),
            "device_usage": device_usage(snaps),
            "duration_buckets": (duration_distribution(sessions).get("buckets", {})),
            "duration_not_counted": (duration_distribution(sessions).get("not_counted", {})),
            "peak_hours": peak_hours(snaps),
            "coverage": coverage(snaps, controllers_n=n_controllers,
                                 interval_minutes=interval_minutes, days=days),
        }
        if result["coverage"]["sample_insufficient"]:
            result["warning"] = "样本不足：有效覆盖率低于 50%，统计结论仅供参考"
        return result
    finally:
        conn.close()


def render(result):
    lines = []
    lines.append(f"库: {result['db']}  有效快照: {result['valid_snapshots']}  "
                 f"{'（模拟数据）' if result.get('is_mock') else '（真实数据）'}")
    if result.get("warning"):
        lines.append("⚠ " + result["warning"])
    lines.append("\n[每小时平均空闲插座数]")
    for h, v in result["hourly_avg_free"].items():
        lines.append(f"  {h}: {v}")
    lines.append("\n[每日空闲率]")
    for d, v in result["daily_free_rate"].items():
        lines.append(f"  {d}: {v * 100:.1f}%")
    lines.append("\n[各设备使用率]")
    for cid, v in result["device_usage"].items():
        lines.append(f"  {cid}: {v * 100:.1f}%")
    lines.append("\n[观测占用时长分布（保守区间中点）]")
    for k, v in result["duration_buckets"].items():
        lines.append(f"  {k}h: {v}")
    nc = result.get("duration_not_counted", {})
    if nc:
        lines.append(f"  未计入: {nc}")
    lines.append("\n[高峰时段（充电观测最多）]")
    for p in result["peak_hours"]:
        lines.append(f"  {p['hour']}: 充电观测 {p['charging_observations']}")
    c = result["coverage"]
    lines.append(f"\n[覆盖率] 期望 {c['expected']}，实际 {c['actual']}，覆盖率 {c['rate'] * 100:.1f}%"
                 + ("（样本不足）" if c["sample_insufficient"] else ""))
    return "\n".join(lines)


if __name__ == "__main__":
    args = sys.argv[1:]
    db_path = "data/mock_history.db"
    if "--db" in args:
        db_path = args[args.index("--db") + 1]
    result = analyze(db_path)
    print(render(result))
    if "--json" in args:
        out = args[args.index("--json") + 1]
        with open(out, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        print("\nJSON 已写入:", out)
