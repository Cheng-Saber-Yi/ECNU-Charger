#!/usr/bin/env python3
"""ECNU-Charger 会话刷新工具（Phase 6 / Round 24.8 原子事务加固）

从快照差分生成充电会话并写入 charging_sessions 表。
幂等且原子：在 BEGIN IMMEDIATE 事务中先清后算，失败自动回滚。

用法：python tools/refresh_sessions.py [--db 路径]
"""
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from db import connect, REAL_DB, MOCK_DB  # noqa: E402
from snapshot_diff import diff_sessions, sessions_to_rows  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def refresh_sessions(db_path):
    """原子重算指定库的全部会话（先清后算，幂等）。返回写入条数。"""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        controllers = [
            r["controller_id"] for r in conn.execute(
                "SELECT controller_id FROM controllers ORDER BY controller_id"
            ).fetchall()
        ]
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        all_rows = 0
        conn.execute("DELETE FROM charging_sessions")
        for cid in controllers:
            rows = conn.execute(
                "SELECT snapshot_id, controller_id, captured_at, source_type FROM snapshots "
                "WHERE controller_id = ? AND fetch_status = 'SUCCESS' ORDER BY captured_at",
                (cid,),
            ).fetchall()
            if not rows:
                continue
            snaps = []
            for r in rows:
                ports = dict(conn.execute(
                    "SELECT port_no, status FROM port_status_history WHERE snapshot_id = ?",
                    (r["snapshot_id"],),
                ).fetchall())
                snaps.append({
                    "controller_id": cid,
                    "captured_at": r["captured_at"],
                    "source_type": r["source_type"],
                    "fetch_status": "SUCCESS",
                    "ports": {str(k): v for k, v in ports.items()},
                })
            sessions = diff_sessions(snaps)
            for row in sessions_to_rows(sessions, now):
                conn.execute(
                    "INSERT OR IGNORE INTO charging_sessions "
                    "(session_id, controller_id, port_no, start_interval_start, start_interval_end, "
                    "end_interval_start, end_interval_end, start_known, end_known, end_reason, "
                    "source, confidence, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    row,
                )
                all_rows += 1
        conn.commit()
        return all_rows
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--db" in args:
        path = args[args.index("--db") + 1]
    elif "--mock" in args:
        path = MOCK_DB
    else:
        path = REAL_DB
    n = refresh_sessions(path)
    print(f"会话已刷新: {path} → {n} 条")
