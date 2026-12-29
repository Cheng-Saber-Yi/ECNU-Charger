#!/usr/bin/env python3
"""ECNU-Charger Round 24.9 · 正式数据库写入授权与审批审计守卫

职责:
- 管理正式写入审批请求状态机（PENDING_REVIEW -> APPROVED / REJECTED /
  EXPIRED / SUPERSEDED；APPROVED -> EXECUTED / REVOKED / FAILED / EXPIRED）。
- 正式数据库写入严格 fail-closed：没有有效人工审批记录、匹配 token、
  匹配 payload SHA-256、未过期、非模拟数据、低置信度人工确认及显式
  explicit_confirm=True 时，一律拒绝并记录拦截日志。
- 保留完整不可变审批审计日志（approval_audit_log，仅追加，不删除）。
- 并发安全：EXECUTE 使用 BEGIN IMMEDIATE 原子检查与状态切换，防止双重执行。
"""
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_APPROVAL_DB = os.path.join(ROOT, "data", "half_hour_monitor.db")

# 受保护数据库 basename（规范化小写），禁止任何未经明确授权的写入
PROTECTED_DB_NAMES = frozenset({
    "ecnu_charger.db",
    "visual_monitor_test.db",
    "mock_history.db",
    "monitor_test.db",
})

# 禁止作为人工审批人的自动化/空标识
FORBIDDEN_APPROVERS = frozenset({
    "", "auto", "system", "bot", "agent", "cron", "scheduler", "none", "null",
    "unknown",
})

# 审批状态机
ST_PENDING_REVIEW = "PENDING_REVIEW"
ST_APPROVED = "APPROVED"
ST_REJECTED = "REJECTED"
ST_EXECUTED = "EXECUTED"
ST_REVOKED = "REVOKED"
ST_EXPIRED = "EXPIRED"
ST_SUPERSEDED = "SUPERSEDED"
ST_FAILED = "FAILED"

VALID_STATES = frozenset({
    ST_PENDING_REVIEW,
    ST_APPROVED,
    ST_REJECTED,
    ST_EXECUTED,
    ST_REVOKED,
    ST_EXPIRED,
    ST_SUPERSEDED,
    ST_FAILED,
})

ALLOWED_TRANSITIONS = {
    ST_PENDING_REVIEW: frozenset({
        ST_APPROVED, ST_REJECTED, ST_EXPIRED, ST_SUPERSEDED,
    }),
    ST_APPROVED: frozenset({
        ST_EXECUTED, ST_REVOKED, ST_FAILED, ST_EXPIRED,
    }),
    ST_REJECTED: frozenset(),
    ST_EXECUTED: frozenset(),
    ST_REVOKED: frozenset(),
    ST_EXPIRED: frozenset(),
    ST_SUPERSEDED: frozenset(),
    ST_FAILED: frozenset(),
}

# 禁止写入正式数据库的数据来源/新鲜度分类
BLOCKED_FORMAL_FRESHNESS = frozenset({"SIMULATED"})


class ApprovalError(Exception):
    """审批体系通用异常。"""


class InvalidApprovalTransition(ApprovalError):
    """非法审批状态机转换。"""


class UnauthorizedWriteError(ApprovalError):
    """未经授权或校验失败的正式数据库写入拦截。"""


def _now_dt():
    return datetime.now(timezone.utc)


def _now_iso():
    return _now_dt().strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts):
    if not ts or not isinstance(ts, str):
        return None
    norm = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    dt = datetime.fromisoformat(norm)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_db_scope(path):
    return os.path.normcase(os.path.realpath(str(path)))


def compute_payload_sha256(payload):
    """计算规范化 JSON payload 的 SHA-256（防止审批后数据被篡改）。"""
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _validate_human_approver(approver):
    if not isinstance(approver, str):
        raise UnauthorizedWriteError("审批人必须为非空字符串")
    cleaned = approver.strip()
    if not cleaned or cleaned.lower() in FORBIDDEN_APPROVERS:
        raise UnauthorizedWriteError(
            f"禁止使用空/自动化标识作为审批人: {approver!r}")
    return cleaned


def is_protected_db(db_path):
    base = os.path.basename(normalize_db_scope(db_path))
    return base in PROTECTED_DB_NAMES


def ensure_approval_tables(conn):
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS approval_requests (
        request_id TEXT PRIMARY KEY,
        round_id TEXT,
        target_db_scope TEXT NOT NULL,
        freshness_class TEXT NOT NULL,
        requires_human_review INTEGER NOT NULL DEFAULT 1,
        low_confidence_count INTEGER NOT NULL DEFAULT 0,
        payload_sha256 TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        evidence_summary_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL CHECK (status IN (
            'PENDING_REVIEW','APPROVED','REJECTED','EXECUTED',
            'REVOKED','EXPIRED','SUPERSEDED','FAILED'
        )),
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        reviewed_by TEXT,
        reviewed_at TEXT,
        review_note TEXT,
        low_confidence_ack INTEGER NOT NULL DEFAULT 0,
        token_sha256 TEXT,
        executed_at TEXT,
        execution_detail TEXT
    );

    CREATE TABLE IF NOT EXISTS approval_audit_log (
        audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        request_id TEXT,
        action TEXT NOT NULL,
        actor TEXT NOT NULL,
        from_status TEXT,
        to_status TEXT,
        target_db_scope TEXT,
        payload_sha256 TEXT,
        decision TEXT NOT NULL,
        reason TEXT NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_approval_status
        ON approval_requests(status);
    CREATE INDEX IF NOT EXISTS idx_approval_audit_req
        ON approval_audit_log(request_id);
    """)
    conn.commit()


def _log_audit(conn, request_id, action, actor, from_status, to_status,
               target_db_scope, payload_sha256, decision, reason):
    conn.execute(
        "INSERT INTO approval_audit_log "
        "(ts, request_id, action, actor, from_status, to_status, "
        "target_db_scope, payload_sha256, decision, reason) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (_now_iso(), request_id, action, actor or "unknown",
         from_status, to_status, target_db_scope, payload_sha256,
         decision, reason),
    )


def create_approval_request(
    conn,
    target_db_path,
    payload,
    freshness_class,
    requires_human_review=True,
    low_confidence_count=0,
    round_id=None,
    evidence_summary=None,
    ttl_seconds=86400,
    actor="monitor_system",
):
    """创建待审批请求（始终以 PENDING_REVIEW 开始，绝不自动批准）。"""
    if isinstance(low_confidence_count, bool) or not isinstance(
        low_confidence_count, int
    ) or low_confidence_count < 0:
        raise ValueError("low_confidence_count 必须为非负整数")
    if isinstance(ttl_seconds, bool) or not isinstance(
        ttl_seconds, int
    ) or ttl_seconds <= 0:
        raise ValueError("ttl_seconds 必须为正整数")
    if not isinstance(freshness_class, str) or not freshness_class:
        raise ValueError("freshness_class 不能为空")

    scope = normalize_db_scope(target_db_path)
    payload_sha = compute_payload_sha256(payload)
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    ev_json = json.dumps(evidence_summary or {}, ensure_ascii=False, sort_keys=True)
    request_id = f"apr-{uuid.uuid4().hex[:12]}"
    created_at = _now_dt()
    expires_at = created_at + timedelta(seconds=ttl_seconds)

    # 低置信度记录必须强制人工审核
    must_review = 1 if (requires_human_review or low_confidence_count > 0) else 0

    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO approval_requests "
            "(request_id, round_id, target_db_scope, freshness_class, "
            "requires_human_review, low_confidence_count, payload_sha256, "
            "payload_json, evidence_summary_json, status, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                request_id, round_id, scope, freshness_class,
                must_review, low_confidence_count, payload_sha,
                payload_json, ev_json, ST_PENDING_REVIEW,
                created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                expires_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )
        _log_audit(
            conn, request_id, "CREATE_REQUEST", actor,
            None, ST_PENDING_REVIEW, scope, payload_sha,
            "RECORDED",
            f"freshness={freshness_class} low_conf={low_confidence_count} "
            f"requires_review={bool(must_review)}",
        )
        conn.commit()
        return {
            "request_id": request_id,
            "status": ST_PENDING_REVIEW,
            "target_db_scope": scope,
            "payload_sha256": payload_sha,
            "freshness_class": freshness_class,
            "requires_human_review": bool(must_review),
            "expires_at": expires_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def approve_request(
    conn,
    request_id,
    approver,
    review_note="",
    low_confidence_ack=False,
    explicit_confirm=False,
):
    """人工批准审批请求，生成一次性审批令牌（仅返回一次，库内仅存 SHA-256）。"""
    if not explicit_confirm:
        raise UnauthorizedWriteError("批准操作必须显式传入 explicit_confirm=True")
    human = _validate_human_approver(approver)
    note = (review_note or "").strip() if isinstance(review_note, str) else ""

    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM approval_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if row is None:
            _log_audit(
                conn, request_id, "APPROVE", human, None, None, None, None,
                "DENIED", "request_not_found",
            )
            conn.commit()
            raise ApprovalError(f"审批单不存在: {request_id}")

        cur_status = row[9]  # status
        scope = row[2]
        freshness_class = row[3]
        requires_review = bool(row[4])
        low_conf_count = int(row[5])
        payload_sha = row[6]
        expires_at = _parse_iso(row[11])

        if cur_status != ST_PENDING_REVIEW:
            _log_audit(
                conn, request_id, "APPROVE", human, cur_status, ST_APPROVED,
                scope, payload_sha, "DENIED",
                f"invalid_transition:{cur_status}->APPROVED",
            )
            conn.commit()
            raise InvalidApprovalTransition(
                f"非法状态转换: {cur_status} -> {ST_APPROVED}")

        if expires_at is None or _now_dt() >= expires_at:
            conn.execute(
                "UPDATE approval_requests SET status = ? WHERE request_id = ?",
                (ST_EXPIRED, request_id),
            )
            _log_audit(
                conn, request_id, "APPROVE", human, cur_status, ST_EXPIRED,
                scope, payload_sha, "DENIED", "request_expired",
            )
            conn.commit()
            raise UnauthorizedWriteError(f"审批单已过期: {request_id}")

        if freshness_class in BLOCKED_FORMAL_FRESHNESS:
            _log_audit(
                conn, request_id, "APPROVE", human, cur_status, cur_status,
                scope, payload_sha, "DENIED",
                f"blocked_freshness:{freshness_class}",
            )
            conn.commit()
            raise UnauthorizedWriteError(
                f"禁止将 {freshness_class} 数据批准写入正式库")

        if (requires_review or low_conf_count > 0) and (
            not low_confidence_ack or not note
        ):
            _log_audit(
                conn, request_id, "APPROVE", human, cur_status, cur_status,
                scope, payload_sha, "DENIED",
                "low_confidence_or_review_requires_ack_and_note",
            )
            conn.commit()
            raise UnauthorizedWriteError(
                "该请求包含低置信度或需人工审核结果，"
                "必须同时提供 low_confidence_ack=True 和非空 review_note")

        token = secrets.token_urlsafe(24)
        token_hash = _hash_token(token)
        now = _now_iso()
        conn.execute(
            "UPDATE approval_requests SET status=?, reviewed_by=?, reviewed_at=?, "
            "review_note=?, low_confidence_ack=?, token_sha256=? "
            "WHERE request_id=?",
            (ST_APPROVED, human, now, note, 1 if low_confidence_ack else 0,
             token_hash, request_id),
        )
        _log_audit(
            conn, request_id, "APPROVE", human, ST_PENDING_REVIEW, ST_APPROVED,
            scope, payload_sha, "ALLOWED",
            f"approved_by={human} low_conf_ack={bool(low_confidence_ack)}",
        )
        conn.commit()
        return {
            "request_id": request_id,
            "status": ST_APPROVED,
            "reviewed_by": human,
            "reviewed_at": now,
            "payload_sha256": payload_sha,
            "approval_token": token,
        }
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def transition_request_status(conn, request_id, to_status, actor, reason=""):
    """受控状态转换（用于 REJECTED / REVOKED / EXPIRED / SUPERSEDED）。"""
    if to_status not in VALID_STATES:
        raise InvalidApprovalTransition(f"未知状态: {to_status}")
    if to_status in (ST_APPROVED, ST_EXECUTED):
        raise InvalidApprovalTransition(
            f"禁止绕过专用授权函数直接切换至 {to_status}")
    actor_str = (actor or "").strip() if isinstance(actor, str) else ""
    if not actor_str:
        raise ValueError("actor 不能为空")

    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status, target_db_scope, payload_sha256 "
            "FROM approval_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if row is None:
            raise ApprovalError(f"审批单不存在: {request_id}")
        cur_status, scope, payload_sha = row[0], row[1], row[2]
        if to_status not in ALLOWED_TRANSITIONS.get(cur_status, frozenset()):
            _log_audit(
                conn, request_id, f"TRANSITION_{to_status}", actor_str,
                cur_status, to_status, scope, payload_sha, "DENIED",
                f"invalid_transition:{cur_status}->{to_status}",
            )
            conn.commit()
            raise InvalidApprovalTransition(
                f"非法状态转换: {cur_status} -> {to_status}")

        conn.execute(
            "UPDATE approval_requests SET status=?, reviewed_by=?, reviewed_at=?, "
            "review_note=? WHERE request_id=?",
            (to_status, actor_str, _now_iso(), reason or "", request_id),
        )
        _log_audit(
            conn, request_id, f"TRANSITION_{to_status}", actor_str,
            cur_status, to_status, scope, payload_sha, "ALLOWED",
            reason or to_status,
        )
        conn.commit()
        return {"request_id": request_id, "status": to_status}
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def reject_request(conn, request_id, reviewer, reason=""):
    human = _validate_human_approver(reviewer)
    return transition_request_status(
        conn, request_id, ST_REJECTED, human, reason or "rejected")


def revoke_request(conn, request_id, reviewer, reason=""):
    human = _validate_human_approver(reviewer)
    return transition_request_status(
        conn, request_id, ST_REVOKED, human, reason or "revoked")


def authorize_and_execute_formal_write(
    conn,
    request_id,
    target_db_path,
    payload,
    approval_token,
    actor,
    write_fn,
    explicit_confirm=False,
):
    """fail-closed 授权检查 + 一次性原子执行正式数据库写入。

    若任意校验失败：
    - 绝不调用 write_fn；
    - 写入 approval_audit_log（decision='DENIED'）；
    - 抛出 UnauthorizedWriteError / InvalidApprovalTransition。
    若 write_fn 执行失败：
    - 将审批单标记为 FAILED（绝不误标 EXECUTED）；
    - 记录 FAILED 审计日志并重抛异常。
    """
    scope = normalize_db_scope(target_db_path)
    actual_sha = compute_payload_sha256(payload)
    actor_str = (actor or "").strip() if isinstance(actor, str) else "unknown"

    def _deny(reason, cur_status=None, exc_cls=UnauthorizedWriteError):
        try:
            _log_audit(
                conn, request_id, "FORMAL_WRITE", actor_str,
                cur_status, cur_status, scope, actual_sha, "DENIED", reason,
            )
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
        raise exc_cls(f"正式数据库写入被拦截: {reason}")

    if not explicit_confirm:
        _deny("explicit_confirm_required")
    if not request_id or not isinstance(request_id, str):
        _deny("missing_request_id")
    if not approval_token or not isinstance(approval_token, str):
        _deny("missing_approval_token")

    try:
        _validate_human_approver(actor)
    except UnauthorizedWriteError as e:
        _deny(f"invalid_actor:{e}")

    # Phase 1: BEGIN IMMEDIATE 原子核验并检查状态
    row = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT target_db_scope, freshness_class, requires_human_review, "
            "low_confidence_count, payload_sha256, status, expires_at, "
            "reviewed_by, review_note, low_confidence_ack, token_sha256 "
            "FROM approval_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if row is None:
            _deny("approval_request_not_found")

        (rec_scope, freshness_class, requires_review, low_conf_count,
         rec_sha, cur_status, expires_at_str, reviewed_by, review_note,
         low_conf_ack, stored_token_hash) = row

        if cur_status != ST_APPROVED:
            _deny(
                f"invalid_approval_status:{cur_status}",
                cur_status=cur_status,
                exc_cls=InvalidApprovalTransition,
            )

        expires_at = _parse_iso(expires_at_str)
        if expires_at is None or _now_dt() >= expires_at:
            conn.execute(
                "UPDATE approval_requests SET status=? WHERE request_id=?",
                (ST_EXPIRED, request_id),
            )
            _log_audit(
                conn, request_id, "FORMAL_WRITE", actor_str,
                cur_status, ST_EXPIRED, scope, actual_sha,
                "DENIED", "approval_expired",
            )
            conn.commit()
            raise UnauthorizedWriteError("正式数据库写入被拦截: approval_expired")

        if rec_scope != scope:
            _deny(f"target_db_scope_mismatch", cur_status=cur_status)

        if freshness_class in BLOCKED_FORMAL_FRESHNESS:
            _deny(f"blocked_freshness:{freshness_class}", cur_status=cur_status)

        if not hmac.compare_digest(rec_sha, actual_sha):
            _deny("payload_sha256_mismatch", cur_status=cur_status)

        if not stored_token_hash:
            _deny("approval_already_consumed_or_missing_token", cur_status=cur_status)
        if not hmac.compare_digest(
            stored_token_hash, _hash_token(approval_token)
        ):
            _deny("invalid_approval_token", cur_status=cur_status)

        if not reviewed_by or reviewed_by.lower() in FORBIDDEN_APPROVERS:
            _deny("invalid_reviewer", cur_status=cur_status)

        if (requires_review or low_conf_count > 0) and (
            not low_conf_ack or not (review_note or "").strip()
        ):
            _deny("missing_low_confidence_human_ack", cur_status=cur_status)

        # 锁定执行权：在释放 BEGIN IMMEDIATE 之前先原子消费token并置为 EXECUTED
        # 占位？不可误标 EXECUTED！使用条件 UPDATE token_sha256=NULL 防止双线程并发重放
        cur = conn.execute(
            "UPDATE approval_requests SET token_sha256 = NULL, execution_detail = 'in_progress' "
            "WHERE request_id = ? AND status = ? AND token_sha256 IS NOT NULL",
            (request_id, ST_APPROVED),
        )
        if cur.rowcount != 1:
            _deny("approval_already_claimed_or_consumed", cur_status=cur_status)
        conn.commit()
    except ApprovalError:
        if conn.in_transaction:
            conn.rollback()
        raise
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise

    # Phase 2: 执行受控写入回调（失败则置 FAILED，绝不置 EXECUTED）
    try:
        result = write_fn(target_db_path, payload)
    except Exception as e:
        err_msg = f"{type(e).__name__}: {e}"
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE approval_requests SET status=?, executed_at=?, "
                "execution_detail=? WHERE request_id=?",
                (ST_FAILED, _now_iso(), err_msg, request_id),
            )
            _log_audit(
                conn, request_id, "FORMAL_WRITE", actor_str,
                ST_APPROVED, ST_FAILED, scope, actual_sha,
                "FAILED", err_msg,
            )
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
        raise

    now = _now_iso()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE approval_requests SET status=?, executed_at=?, "
            "execution_detail=? WHERE request_id=?",
            (ST_EXECUTED, now, "ok", request_id),
        )
        _log_audit(
            conn, request_id, "FORMAL_WRITE", actor_str,
            ST_APPROVED, ST_EXECUTED, scope, actual_sha,
            "ALLOWED", "write_committed_ok",
        )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    return {"request_id": request_id, "status": ST_EXECUTED, "result": result}


def guard_production_db_write(target_db_path, approval_conn=None, **kwargs):
    """便捷 fail-closed 拦截函数：未经授权一律拒绝写入受保护正式库。"""
    if approval_conn is None or not kwargs.get("request_id"):
        if approval_conn is not None:
            try:
                _log_audit(
                    approval_conn,
                    kwargs.get("request_id"),
                    "FORMAL_WRITE_GUARD",
                    str(kwargs.get("actor") or "unknown"),
                    None, None,
                    normalize_db_scope(target_db_path),
                    compute_payload_sha256(kwargs.get("payload", {})),
                    "DENIED",
                    "no_authorization_provided",
                )
                approval_conn.commit()
            except Exception:
                if approval_conn.in_transaction:
                    approval_conn.rollback()
        raise UnauthorizedWriteError(
            f"未经授权禁止写入数据库: {target_db_path}")
    return authorize_and_execute_formal_write(
        approval_conn,
        request_id=kwargs["request_id"],
        target_db_path=target_db_path,
        payload=kwargs["payload"],
        approval_token=kwargs.get("approval_token"),
        actor=kwargs.get("actor"),
        write_fn=kwargs["write_fn"],
        explicit_confirm=bool(kwargs.get("explicit_confirm", False)),
    )


def get_audit_trail(conn, request_id=None, limit=200):
    if request_id:
        rows = conn.execute(
            "SELECT audit_id, ts, request_id, action, actor, from_status, "
            "to_status, target_db_scope, payload_sha256, decision, reason "
            "FROM approval_audit_log WHERE request_id = ? "
            "ORDER BY audit_id ASC LIMIT ?",
            (request_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT audit_id, ts, request_id, action, actor, from_status, "
            "to_status, target_db_scope, payload_sha256, decision, reason "
            "FROM approval_audit_log ORDER BY audit_id ASC LIMIT ?",
            (limit,),
        ).fetchall()
    keys = (
        "audit_id", "ts", "request_id", "action", "actor", "from_status",
        "to_status", "target_db_scope", "payload_sha256", "decision", "reason",
    )
    return [dict(zip(keys, r)) for r in rows]


def list_pending_reviews(conn):
    rows = conn.execute(
        "SELECT request_id, round_id, target_db_scope, freshness_class, "
        "requires_human_review, low_confidence_count, payload_sha256, "
        "status, created_at, expires_at "
        "FROM approval_requests WHERE status = ? ORDER BY created_at ASC",
        (ST_PENDING_REVIEW,),
    ).fetchall()
    keys = (
        "request_id", "round_id", "target_db_scope", "freshness_class",
        "requires_human_review", "low_confidence_count", "payload_sha256",
        "status", "created_at", "expires_at",
    )
    return [dict(zip(keys, r)) for r in rows]
