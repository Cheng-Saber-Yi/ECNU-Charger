#!/usr/bin/env python3
"""ECNU-Charger Round 5.2 · 数据新鲜度验证模块

四种状态严格区分，不得混淆:

1. TREE_READ_SUCCESS  控件树读取成功
   —— UIA 探测返回了结构合法的控件树（页面可能没变）;
2. PAGE_RELOADED      页面重新加载成功
   —— 导航闭环完成后，目标页面的结构特征重新出现
   （例如地图页重新出现 13 台目标设备）;
3. CONTENT_CHANGED    数据发生变化
   —— 与上一轮观测相比，至少一台设备的空闲数发生变化
   （相同数据不代表刷新失败）;
4. SERVER_DATA_VERIFIED 服务端数据新鲜度已验证
   —— 只有证据窗口内的内容变化才能证明服务端数据更新过
   （页面重新打开不必然代表服务端数据已经更新）。

推论（审计要求）:
- 相同数据 != 刷新失败（CONTENT_CHANGED=False 不是错误）;
- 页面重新打开 != 服务端已更新（PAGE_RELOADED=True 不推出
  SERVER_DATA_VERIFIED=True）。
"""

FRESHNESS_NAME = "refresh_freshness"
FRESHNESS_VERSION = "round5.2-1.0"

# 状态常量
TREE_READ_SUCCESS = "tree_read_success"
PAGE_RELOADED = "page_reloaded"
CONTENT_CHANGED = "content_changed"
SERVER_DATA_VERIFIED = "server_data_verified"

FRESHNESS_SCHEMA = """
CREATE TABLE IF NOT EXISTS freshness_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    cycle INTEGER,
    state TEXT NOT NULL,
    value TEXT NOT NULL,
    evidence TEXT
)
"""


def ensure_freshness_table(conn):
    conn.executescript(FRESHNESS_SCHEMA)
    conn.commit()


def record_freshness(conn, cycle, state, value, evidence=""):
    """记录一条新鲜度事件。value 为 'true'/'false'。"""
    from datetime import datetime
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO freshness_events (ts, cycle, state, value, evidence) "
        "VALUES (?, ?, ?, ?, ?)",
        (now, cycle, state, "true" if value else "false", evidence or ""))
    conn.commit()


def get_freshness_events(conn, limit=200):
    rows = conn.execute(
        "SELECT id, ts, cycle, state, value, evidence FROM freshness_events "
        "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    keys = ["id", "ts", "cycle", "state", "value", "evidence"]
    return [dict(zip(keys, r)) for r in rows]


class FreshnessTracker:
    """跟踪并评估一轮刷新循环中的四种新鲜度状态。

    用法（每轮循环）:
        ft = FreshnessTracker(cycle=1)
        ft.mark_tree_read(ok=True, evidence="391 controls, 0 errors")
        ft.mark_page_reloaded(ok=True, evidence="map signals ok")
        ft.mark_content_change(changed, previous, current)
        ft.mark_server_verified(last_change_epoch)
        result = ft.evaluate()      # 四态快照
        ft.record(conn)             # 写日志
    """

    def __init__(self, cycle, now_fn=None, evidence_window_seconds=600):
        import time
        self.cycle = cycle
        self._now_fn = now_fn or time.time
        self.evidence_window_seconds = evidence_window_seconds
        self._states = {
            TREE_READ_SUCCESS: None,
            PAGE_RELOADED: None,
            CONTENT_CHANGED: None,
            SERVER_DATA_VERIFIED: None,
        }
        self._evidence = {}

    # ---------------- 状态标记 ----------------
    def mark_tree_read(self, ok, evidence=""):
        self._states[TREE_READ_SUCCESS] = bool(ok)
        self._evidence[TREE_READ_SUCCESS] = evidence

    def mark_page_reloaded(self, ok, evidence=""):
        self._states[PAGE_RELOADED] = bool(ok)
        self._evidence[PAGE_RELOADED] = evidence

    def mark_content_change(self, changed, previous=None, current=None):
        """changed: 与上一轮相比内容是否发生变化。

        相同数据（changed=False）不是错误，不构成刷新失败。
        """
        self._states[CONTENT_CHANGED] = bool(changed)
        detail = ""
        if previous is not None and current is not None:
            diff = {k: (previous.get(k), current.get(k))
                    for k in current if previous.get(k) != current.get(k)}
            detail = f"{len(diff)} device(s) changed"
        self._evidence[CONTENT_CHANGED] = detail

    def mark_server_verified(self, last_change_epoch, now_epoch=None):
        """只有证据窗口内的内容变化才证明服务端数据更新过。"""
        if last_change_epoch is None:
            self._states[SERVER_DATA_VERIFIED] = False
            self._evidence[SERVER_DATA_VERIFIED] = "no content change ever"
            return
        now_epoch = now_epoch if now_epoch is not None else self._now_fn()
        ok = (now_epoch - last_change_epoch) \
            <= self.evidence_window_seconds
        self._states[SERVER_DATA_VERIFIED] = bool(ok)
        if ok:
            ev = f"change within {self.evidence_window_seconds}s window"
        else:
            ev = "change outside evidence window"
        self._evidence[SERVER_DATA_VERIFIED] = ev

    # ---------------- 读取 ----------------
    def snapshot(self):
        """返回四态快照 dict（未标记的状态为 None=未知）。"""
        return dict(self._states)

    def evaluate(self):
        """评估四态并给出语义解读。"""
        snap = self.snapshot()
        interpretations = {}

        if snap[TREE_READ_SUCCESS] is False:
            interpretations[TREE_READ_SUCCESS] = "控件树读取失败，本轮无数据"
        elif snap[TREE_READ_SUCCESS]:
            interpretations[TREE_READ_SUCCESS] = "控件树读取成功"

        if snap[PAGE_RELOADED]:
            interpretations[PAGE_RELOADED] = \
                "页面重新加载成功（不代表服务端数据已更新）"
        elif snap[PAGE_RELOADED] is False:
            interpretations[PAGE_RELOADED] = "页面未能重新加载"

        if snap[CONTENT_CHANGED]:
            interpretations[CONTENT_CHANGED] = "观测数据发生变化"
        elif snap[CONTENT_CHANGED] is False:
            # 审计要求: 相同数据不代表刷新失败
            interpretations[CONTENT_CHANGED] = \
                "观测数据未变化（相同数据不代表刷新失败）"

        if snap[SERVER_DATA_VERIFIED]:
            interpretations[SERVER_DATA_VERIFIED] = \
                "服务端数据新鲜度已验证（证据窗口内有内容变化）"
        elif snap[SERVER_DATA_VERIFIED] is False:
            interpretations[SERVER_DATA_VERIFIED] = \
                "服务端数据新鲜度未验证（窗口内无内容变化）"

        return {"states": snap, "interpretations": interpretations}

    # ---------------- 记录 ----------------
    def record(self, conn):
        """把已标记的状态写入 freshness_events 日志表。"""
        for state, value in self._states.items():
            if value is None:
                continue
            record_freshness(conn, self.cycle, state, value,
                             self._evidence.get(state, ""))
