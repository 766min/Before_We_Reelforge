"""실행의 상태와 있었던 일을 DB에 남긴다. 쌓은 기록은 고치거나 지우지 않는다."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from psycopg import Connection

from .db import connect

EventStatus = Literal["STARTED", "SUCCEEDED", "FAILED", "UNKNOWN", "WAITING", "NOTIFIED"]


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


def finished(
    run_id: str,
    node: str,
    status: Literal["SUCCEEDED", "FAILED", "UNKNOWN", "WAITING"],
    *,
    answer_no: int | None = None,
    target: str | None = None,
    decision: str | None = None,
    actor: str | None = None,
    answered_at: str | None = None,
    error: str | None = None,
) -> None:
    """단계의 결과를 적는다. 같은 답은 다시 불러도 한 번만 남긴다."""
    with connect() as conn:
        conn.execute(
            "insert into execution_events"
            " (run_id, node, status, answer_no, target, decision, actor, answered_at, error)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " on conflict (run_id, answer_no, answered_at, decision, target, actor) do nothing",
            (run_id, node, status, answer_no, target, decision, actor, answered_at, error),
        )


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
