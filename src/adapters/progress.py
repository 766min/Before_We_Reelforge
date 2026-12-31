"""올린 노트가 지금 어느 단계인지 읽는다. 바꾸지 않고, 노트 본문이나 파일 위치도 읽지 않는다."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from psycopg import Connection

from reelforge.contracts.documents import DocumentRef

from . import til_evaluations
from .db import connect
from .run_views import LOCKED, open_to_read

LIMIT = 100  # 임시값. 이보다 오래 바뀌지 않은 실행은 보여 주지 않는다


@dataclass(frozen=True)
class Progress:
    run_id: str
    category: str
    status: str  # workflow_runs.status
    working: bool  # 지금 서버가 돌리고 있는가
    node: str | None  # 마지막으로 기록한 단계
    node_status: str | None
    since: datetime  # 그 단계의 기록을 남긴 시각
    error: str | None  # 오류의 종류
    speaker: str | None  # 영상을 만든 화자. 영상이 없으면 None
    video_version: int | None
    caption: str | None  # 승인한 게시 문구의 첫 줄. 대주제가 같은 예약을 구분한다
    publish_at: datetime | None  # 승인한 게시 시각. 팀장이 옮겼으면 옮긴 시각
    requested_at: datetime | None  # 바로 올리기를 Buffer에 요청한 시각. 게시 확인 시각이 아니다
    cancelled: bool  # 예약을 취소했는가
    published_at: datetime | None
    permalink: str | None
    updated_at: datetime


@dataclass(frozen=True)
class Queued:
    """아직 실행을 시작하지 않은 대주제."""

    topic_id: str
    category: str
    changed_at: datetime
    # READY면 다음 자동 실행 때 시작한다. 나머지는 시작하지 못하는 이유다
    state: Literal["READY", "UNKNOWN", "FORBIDDEN", "UNSAVED"]


@dataclass(frozen=True)
class Step:
    node: str
    status: str
    created_at: datetime
    findings: list[str] = field(default_factory=list)  # 정제본 평가와 채택에서 걸린 점


@dataclass(frozen=True)
class Evaluation:
    """til_evaluations의 한 줄. 판정과 식별자만 읽고 파일 해시는 읽지 않는다."""

    document_id: str
    version: int
    evaluation_id: str
    decision: str
    release: str
    requests_resolved: bool | None
    facts_and_limits_preserved: bool | None
    new_errors: bool | None
    adopted: bool | None
    created_at: datetime


@dataclass(frozen=True)
class Failure:
    """단계가 오류로 멈춘 한 번. resumed_at은 같은 실행에서 그 단계를 다시 시작한 시각이다."""

    node: str
    error: str | None
    failed_at: datetime
    resumed_at: datetime | None


def _my_runs(conn: Connection[tuple[Any, ...]], user_id: str | None) -> list[str] | None:
    """본인이 올린 원문을 넣고 시작한 실행. 모든 사람의 것을 읽을 때만 None이다.

    한 대주제에는 여러 사람의 원문이 있고 실행한 뒤에도 바뀌므로, 지금의 대주제 연결이 아니라
    실행을 시작할 때 체크포인트에 저장한 source_refs로 가린다.
    """
    if user_id is None:
        return None
    mine = {
        row[0]
        for row in conn.execute(
            "select source_namespace || '/' || source_id || '@' || revision from uploaded_files"
            " where uploaded_by = %s and source_id is not null",
            (user_id,),
        )
    }
    saved = conn.execute(
        "select b.thread_id, b.type, b.blob from checkpoint_blobs b"
        " join learning_topic_runs r on r.run_id = b.thread_id"
        " where b.checkpoint_ns = '' and b.channel = 'source_refs' and b.blob is not null"
    )
    read = JsonPlusSerializer().loads_typed
    return [run_id for run_id, kind, blob in saved if not mine.isdisjoint(read((kind, blob)))]


def runs(user_id: str | None) -> list[Progress]:
    """최근에 바뀐 실행부터 준다. 영상 확인은 팀원도 남의 것까지 하므로 모두에게 준다."""
    with connect() as conn:
        mine = _my_runs(conn, user_id)
        rows = conn.execute(
            f"select w.run_id, t.category, w.status, {LOCKED.format('w.run_id')},"
            " e.node, e.status, coalesce(e.created_at, w.updated_at), e.error, v.speaker_id,"
            " v.version, case when a.publish_at is not null then s.caption end,"
            " coalesce(b.publish_at, case when not a.publish_asap then a.publish_at end),"
            " case when p.status <> 'FAILED' then p.scheduled_at end,"
            " coalesce(p.status = 'CANCELLED', false),"
            " p.published_at, p.permalink, w.updated_at"
            " from workflow_runs w join learning_topic_runs r using (run_id)"
            " join learning_topics t using (topic_id)"
            # 알림과 게시 확인 재개는 단계가 아니다
            " left join lateral (select node, status, created_at, error from execution_events"
            " where run_id = w.run_id and status <> 'NOTIFIED' and node not like 'RECOVERY:%%'"
            " order by event_log_id desc limit 1) e on true"
            " left join lateral (select speaker_id, version from videos join storyboard_candidates"
            " using (candidate_id) where videos.run_id = w.run_id"
            " order by version desc limit 1) v on true"
            " left join lateral (select publish_at, publish_asap from review_records"
            " where run_id = w.run_id"
            " and decision = 'approve' order by review_round desc limit 1) a on true"
            " left join lateral (select publish_at from booking_changes where run_id = w.run_id"
            " and action = 'MOVE' and done_at is not null"
            " order by change_id desc limit 1) b on true"
            # 짧은 값은 최신 체크포인트에 그대로 들어 있다
            " left join lateral (select split_part("
            "checkpoint -> 'channel_values' ->> 'caption', chr(10), 1) as caption from checkpoints"
            " where thread_id = w.run_id and checkpoint_ns = ''"
            " order by checkpoint_id desc limit 1) s on true"
            " left join publications p on p.run_id = w.run_id"
            " where w.status = 'PENDING_APPROVAL' or %s::text[] is null or w.run_id = any(%s)"
            " order by w.updated_at desc, w.run_id limit %s",
            (mine, mine, LIMIT),
        ).fetchall()
    return [Progress(*row) for row in rows]


def steps(run_id: str, user_id: str | None) -> list[Step]:
    """실행 하나가 지나온 단계를 차례로 준다. 볼 수 없는 실행이면 비어 있다."""
    with connect() as conn:
        mine = _my_runs(conn, user_id)
        rows = conn.execute(
            "select e.node, e.status, e.created_at from execution_events e"
            " join workflow_runs w using (run_id) join learning_topic_runs r using (run_id)"
            " where e.run_id = %s and e.status <> 'NOTIFIED'"
            " and (w.status = 'PENDING_APPROVAL' or %s::text[] is null or w.run_id = any(%s))"
            " order by e.event_log_id",
            (run_id, mine, mine),
        ).fetchall()
    return [Step(*row) for row in rows]


def _state(run_id: str) -> dict[str, Any]:
    with open_to_read() as saver:
        saved = saver.get_tuple({"configurable": {"thread_id": run_id}})
    return saved.checkpoint["channel_values"] if saved else {}


def reasons(run_id: str) -> tuple[list[str], str]:
    """P02의 평가 기록과 ADOPT가 남긴 이유. 시스템이 쓴 문구라 원문은 없다."""
    state = _state(run_id)
    return list(state.get("review_log", [])), state.get("til_reason", "")


def judged(run_id: str) -> dict[str, Any]:
    """P02의 결과를 평가 기록과 대조할 때 보는 값. 원문과 초안 본문은 꺼내지 않는다."""
    state = _state(run_id)
    names = (
        *("review_log", "draft_ref", "til_status", "til_evaluation_id", "til_adoption"),
        *("source_refs", "topic_id"),  # 지금도 보여도 되는 원문인지 확인한다
    )
    return {name: state[name] for name in names if name in state}


def evaluations(run_id: str) -> tuple[list[Evaluation], bool]:
    """이 실행의 평가를 판 순서로 준다. 뒤의 값은 그 판들 중 지금 공유가 막힌 것이 있는가다."""
    with connect() as conn:
        rows = conn.execute(
            "select document_id, version, evaluation_id, decision, release, requests_resolved,"
            " facts_and_limits_preserved, new_errors, adopted, created_at"
            " from til_evaluations where run_id = %s order by version, created_at, evaluation_id",
            (run_id,),
        ).fetchall()
        found = [Evaluation(*row) for row in rows]
        blocked = any(one.release == "BLOCK" for one in found)
        for document_id, version in {(one.document_id, one.version) for one in found}:
            # 다른 실행이 나중에 같은 판을 막았을 수 있다
            latest = til_evaluations.latest(
                conn, DocumentRef(document_id=document_id, version=version)
            )
            blocked = blocked or (latest is not None and latest.release == "BLOCK")
    return found, blocked


def run_status(run_id: str) -> str | None:
    """실행의 지금 상태. 없는 실행이면 None."""
    with connect() as conn:
        row = conn.execute(
            "select status from workflow_runs where run_id = %s", (run_id,)
        ).fetchone()
    return row[0] if row else None


def failures(run_id: str) -> list[Failure]:
    with connect() as conn:
        rows = conn.execute(
            "select e.node, e.error, e.created_at, (select min(s.created_at)"
            " from execution_events s where s.run_id = e.run_id and s.node = e.node"
            " and s.status = 'STARTED' and s.event_log_id > e.event_log_id)"
            " from execution_events e where e.run_id = %s and e.status = 'FAILED'"
            " order by e.event_log_id",
            (run_id,),
        ).fetchall()
    return [Failure(*row) for row in rows]


def queued(user_id: str | None) -> list[Queued]:
    """마지막 실행을 만든 뒤 원문이 바뀐 대주제. 고른 원문의 조건은 topic_discovery.py를 따른다.

    user_id를 주면 그 사람의 원문이 있는 대주제만, 그 원문의 상태로 준다.
    """
    with connect() as conn:
        rows = conn.execute(
            "with latest as (select distinct on (source_id) topic_id, sharing, status, deleted_at,"
            " uploaded_by"
            " from uploaded_files where source_id is not null"
            " order by source_id, substr(revision, 2)::integer desc)"
            " select t.topic_id, t.category, c.changed_at, case"
            " when bool_or(l.status = 'SAVED' and l.sharing = 'ALLOWED') then 'READY'"
            " when bool_or(l.status = 'SAVED' and l.sharing = 'UNKNOWN') then 'UNKNOWN'"
            " when bool_or(l.status = 'SAVED') then 'FORBIDDEN' else 'UNSAVED' end"
            " from learning_topics t"
            " join lateral (select change_id, changed_at from learning_topic_changes"
            " where topic_id = t.topic_id order by change_id desc limit 1) c on true"
            " join latest l on l.topic_id = t.topic_id and l.deleted_at is null"
            " left join learning_topic_discoveries d on d.topic_id = t.topic_id"
            " where c.change_id > coalesce(d.completed_change_id, 0)"
            " and not exists (select 1 from learning_topic_runs r join workflow_runs w"
            " using (run_id) where r.topic_id = t.topic_id and w.created_at >= c.changed_at)"
            " and (%s::text is null or l.uploaded_by = %s)"
            " group by t.topic_id, t.category, c.changed_at"
            " order by c.changed_at desc, t.topic_id",
            (user_id, user_id),
        ).fetchall()
    return [Queued(*row) for row in rows]
