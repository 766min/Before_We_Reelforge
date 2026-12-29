"""실행의 상태와 있었던 일을 DB에 남긴다. 쌓은 기록은 고치거나 지우지 않는다."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from psycopg import Connection

from common.exceptions import FatalError

from .db import connect

EventStatus = Literal["STARTED", "SUCCEEDED", "FAILED", "UNKNOWN", "WAITING", "NOTIFIED"]


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    thread_id: str
    status: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class Event:
    node: str
    status: EventStatus
    answer_no: int | None
    target: str | None
    decision: str | None
    actor: str | None
    answered_at: datetime | None
    error: str | None
    notice_key: str | None
    created_at: datetime


def get_run(run_id: str) -> RunRecord | None:
    """실행 하나의 현재 상태를 읽는다. 빈 ID면 DB를 찾지 않고 None을 돌려준다."""
    if not run_id or not run_id.strip():
        return None
    with connect() as conn:
        row = conn.execute(
            "select run_id, thread_id, status, created_at, updated_at"
            " from workflow_runs where run_id = %s",
            (run_id,),
        ).fetchone()
    return RunRecord(*row) if row else None


def exists(run_id: str) -> bool:
    """실행 기록이 있는지 확인한다. 빈 ID면 DB를 찾지 않고 False를 돌려준다."""
    if not run_id or not run_id.strip():
        return False
    with connect() as conn:
        row = conn.execute(
            "select 1 from workflow_runs where run_id = %s",
            (run_id,),
        ).fetchone()
    return row is not None


def list_runs(limit: int = 50) -> list[RunRecord]:
    """최근 실행부터 차례로 읽는다."""
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
        raise FatalError("조회 개수는 1~200 사이여야 합니다.")
    with connect() as conn:
        rows = conn.execute(
            "select run_id, thread_id, status, created_at, updated_at"
            " from workflow_runs order by created_at desc, run_id desc limit %s",
            (limit,),
        ).fetchall()
    return [RunRecord(*row) for row in rows]


def set_status(run_id: str, status: str) -> None:
    with connect() as conn:
        _set_status(conn, run_id, status)


def started(run_id: str, node: str, status: str) -> None:
    """단계를 시작하기 직전에 부른다. status는 지금 실행의 상태다."""
    with connect() as conn:
        _set_status(conn, run_id, status)
        conn.execute(
            "insert into execution_events (run_id, node, status) values (%s, %s, 'STARTED')",
            (run_id, node),
        )


def start_verification(
    run_id: str, actor: str, approval_digest: str, booking_key: str, post_id: str
) -> None:
    """재개 의도와 감사 근거를 함께 저장해 중단 후 게시 확인을 찾게 한다."""
    with connect() as conn:
        _set_status(conn, run_id, "PUBLISHING")
        row = conn.execute(
            "insert into execution_events (run_id, node, status)"
            " values (%s, 'RECOVERY:VERIFY_POST', 'STARTED') returning event_log_id",
            (run_id,),
        ).fetchone()
        assert row is not None
        conn.execute(
            "insert into recovery_verifications"
            " (event_log_id, actor, approval_digest, booking_key, post_id)"
            " values (%s, %s, %s, %s, %s)",
            (row[0], actor, approval_digest, booking_key, post_id),
        )


def pending_verification(run_id: str) -> tuple[str, str, str] | None:
    """V01이 아직 시작하지 않은 마지막 확인 의도만 돌려준다."""
    with connect() as conn:
        row = conn.execute(
            "select v.approval_digest, v.booking_key, v.post_id"
            " from execution_events e left join recovery_verifications v using (event_log_id)"
            " where e.run_id = %s and e.status = 'STARTED'"
            " and e.node in ('RECOVERY:VERIFY_POST', 'V01')"
            " order by e.event_log_id desc limit 1",
            (run_id,),
        ).fetchone()
    return tuple(row) if row and row[0] is not None else None


def finished(
    run_id: str,
    node: str,
    status: Literal["SUCCEEDED", "FAILED", "UNKNOWN", "WAITING"],
    *,
    error: str | None = None,
) -> None:
    """단계의 결과를 적는다. 사람의 답을 받은 결과는 answered로 적는다."""
    with connect() as conn:
        conn.execute(
            "insert into execution_events (run_id, node, status, error) values (%s, %s, %s, %s)",
            (run_id, node, status, error),
        )


def answered(
    run_id: str,
    node: str,
    answer_no: int,
    *,
    target: str,
    decision: str,
    actor: str,
    answered_at: str,
) -> None:
    """체크포인트에 저장된 답을 적는다. 이미 적은 답이면 그대로 두고, 내용이 다르면 FatalError다."""
    said = (node, target, decision, actor, answered_at)
    with connect() as conn:
        added = conn.execute(
            "insert into execution_events"
            " (run_id, answer_no, status, node, target, decision, actor, answered_at)"
            " values (%s, %s, 'SUCCEEDED', %s, %s, %s, %s, %s)"
            " on conflict (run_id, answer_no) do nothing",
            (run_id, answer_no, *said),
        )
        if added.rowcount:
            return
        same = conn.execute(
            "select 1 from execution_events where run_id = %s and answer_no = %s and node = %s"
            " and target = %s and decision = %s and actor = %s and answered_at = %s",
            (run_id, answer_no, *said),
        ).fetchone()
    if not same:
        raise FatalError(f"이미 적힌 기록이 저장된 답과 다릅니다: {run_id}, {answer_no}번째 답")


def claim_notice(run_id: str, node: str, key: str) -> bool:
    """알림을 보내기 직전에 적는다. 이미 적힌 알림이면 False이고, 그때는 보내지 않는다."""
    with connect() as conn:
        added = conn.execute(
            "insert into execution_events (run_id, node, status, notice_key)"
            " values (%s, %s, 'NOTIFIED', %s) on conflict (run_id, notice_key) do nothing",
            (run_id, node, key),
        )
        return added.rowcount == 1


def read(run_id: str) -> list[Event]:
    """실행 하나에서 있었던 일을 처음부터 차례로 읽는다."""
    with connect() as conn:
        rows = conn.execute(
            "select node, status, answer_no, target, decision, actor, answered_at, error,"
            " notice_key, created_at"
            " from execution_events where run_id = %s order by event_log_id",
            (run_id,),
        ).fetchall()
    return [Event(*row) for row in rows]


def _set_status(conn: Connection[tuple[Any, ...]], run_id: str, status: str) -> None:
    # 전체 플로우의 thread_id는 run_id와 같다
    conn.execute(
        "insert into workflow_runs (run_id, thread_id, status) values (%s, %s, %s)"
        " on conflict (run_id) do update set status = excluded.status, updated_at = now()",
        (run_id, run_id, status),
    )
