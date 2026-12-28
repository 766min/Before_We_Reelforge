"""변경된 학습 질문을 탐지하고 최신 유효 원문 전체로 실행 배치를 만든다."""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from psycopg import Connection

from adapters import documents, uploads
from adapters.db import connect
from adapters.settings import LOCK_TIMEOUT
from adapters.uploads import Source
from common.exceptions import FatalError
from ports.notifier import Notifier

from . import runs
from .graph import RunStatus
from .preflight import _same_uploader
from .runs import Build
from .til_runner import (
    BatchSummary,
    ExistingRun,
    StartRun,
    TilBatchRunner,
    TopicBatch,
    lookup_recorded_run,
    resume_recorded_run,
)
from .upload_service import source_ref

TERMINAL_STATUSES: frozenset[RunStatus] = frozenset({"PUBLISHED", "DISCARDED", "COMPENSATED"})


@dataclass(frozen=True)
class EmptyTopic:
    """변경됐지만 최신 유효 원문이 하나도 없어 배치를 만들지 않은 학습 질문."""

    topic_id: str
    change_id: int
    latest_sources: tuple[Source, ...]


@dataclass(frozen=True)
class DiscoveredTopic:
    """변경됐고 최신 유효 원문이 있어 실행 배치로 넘길 학습 질문."""

    batch: TopicBatch
    change_id: int
    sources: tuple[Source, ...]


@dataclass(frozen=True)
class DiscoveryResult:
    """변경 탐지 결과. 실행 대상 배치와 유효 원문이 없는 빈 주제를 구분한다."""

    topics: tuple[DiscoveredTopic, ...]
    empty_topics: tuple[EmptyTopic, ...]

    @property
    def batches(self) -> tuple[TopicBatch, ...]:
        return tuple(item.batch for item in self.topics)


def _is_valid_source(source: Source) -> bool:
    # A01과 같은 기준이다. 하나라도 A01에서 막히면 그 질문의 다른 원문도 정제되지 않는다
    return (
        source.deleted_at is None
        and source.sharing == "ALLOWED"
        and source.sharing_decided_at is not None
        and _same_uploader(source)
        and source.status == "SAVED"
        and bool(source.drive_file_id and source.drive_file_id.strip())
    )


def _changed_topics_in(conn: Connection[tuple[Any, ...]]) -> list[tuple[str, int]]:
    rows = conn.execute(
        "select c.topic_id, max(c.change_id) as latest_change_id"
        " from learning_topic_changes c"
        " left join learning_topic_discoveries d on d.topic_id = c.topic_id"
        " group by c.topic_id, d.completed_change_id"
        " having max(c.change_id) > coalesce(d.completed_change_id, 0)"
        " order by max(c.change_id), c.topic_id"
    ).fetchall()
    return [(str(topic_id), int(change_id)) for topic_id, change_id in rows]


def changed_topics() -> list[tuple[str, int]]:
    """완료 커서(completed_change_id)보다 큰 변경이 있는 질문과 최신 change_id를 읽는다."""
    with connect() as conn:
        return _changed_topics_in(conn)


def _valid_refs(latest: Sequence[Source]) -> tuple[str, ...]:
    return tuple(sorted(source_ref(source) for source in latest if _is_valid_source(source)))


def discover_topics(
    read_changed: Callable[[], Sequence[tuple[str, int]]] = changed_topics,
    read_latest: Callable[[str], Sequence[Source]] = uploads.latest_for_topic,
) -> DiscoveryResult:
    """변경된 학습 질문만 찾아 원문별 최신 판본이 유효한 것만 배치로 묶는다.

    최신 판본이 삭제·공유 금지·저장 실패·저장 대기·Drive ID 누락이면 과거 허용 판본으로
    대체하지 않고 해당 원문을 제외한다. 유효한 원문이 남지 않은 주제는 empty_topics에 남기고
    빈 TopicBatch를 만들지 않는다. DB 조회 오류는 삼키지 않고 그대로 전파한다.
    """
    if read_changed is changed_topics and read_latest is uploads.latest_for_topic:
        # change_id와 원문별 최신 판본을 같은 읽기 스냅샷에서 읽어 경계 불일치를 막는다.
        with connect() as conn:
            conn.execute("set transaction isolation level repeatable read read only")
            changed = _changed_topics_in(conn)
            entries = [
                (topic_id, change_id, tuple(uploads._latest_for_topic(conn, topic_id)))
                for topic_id, change_id in changed
            ]
    else:
        entries = [
            (topic_id, change_id, tuple(read_latest(topic_id)))
            for topic_id, change_id in read_changed()
        ]
    topics: list[DiscoveredTopic] = []
    empty_topics: list[EmptyTopic] = []
    for topic_id, change_id, latest in entries:
        valid = tuple(source for source in latest if _is_valid_source(source))
        if not valid:
            empty_topics.append(
                EmptyTopic(topic_id=topic_id, change_id=change_id, latest_sources=latest)
            )
            continue
        topics.append(
            DiscoveredTopic(
                batch=TopicBatch(topic_id=topic_id, source_refs=_valid_refs(valid)),
                change_id=change_id,
                sources=valid,
            )
        )
    return DiscoveryResult(topics=tuple(topics), empty_topics=tuple(empty_topics))


def topic_run_id(batch: TopicBatch, dedup_key: str, change_id: int) -> str | None:
    """이 원문 구성으로 이어 쓸 실행의 ID. 없으면 새 ID를 정해 적는다.

    change_id는 이 배치를 찾을 때의 값이다. 그 뒤 원문이나 완료 커서가 바뀌었으면 None이고,
    시작하지 않으면 다음 회차가 최신 원문으로 다시 찾는다.

    같은 구성의 끝나지 않은 실행이 있거나 마지막으로 끝난 실행이 같은 구성이면 그 실행을 쓴다.
    새 ID는 마지막으로 끝난 실행에 이어지는 값이라 다시 불러도 같고, 예전에 끝난 구성으로
    돌아오면 달라진다.
    """
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        # 같은 질문의 실행을 한 번에 하나씩 고른다. 원문 표는 잠그지 않고 읽기만 하며, 질문 행도
        # 외래 키 확인과 겹치지 않게 잠가 원문을 등록하는 쪽과 서로 기다리지 않는다
        conn.execute(
            "select 1 from learning_topics where topic_id = %s for no key update",
            (batch.topic_id,),
        )
        if (batch.topic_id, change_id) not in _changed_topics_in(conn) or _valid_refs(
            uploads._latest_for_topic(conn, batch.topic_id)
        ) != tuple(sorted(batch.source_refs)):
            return None
        rows = conn.execute(
            "select r.run_id, r.dedup_key, coalesce(w.status = any(%s), false)"
            " from learning_topic_runs r left join workflow_runs w on w.run_id = r.run_id"
            " where r.topic_id = %s order by w.updated_at desc nulls first",
            (list(TERMINAL_STATUSES), batch.topic_id),
        ).fetchall()
        for run_id, key, finished in rows:
            if key == dedup_key and not finished:
                return str(run_id)
        last = next(((run_id, key) for run_id, key, finished in rows if finished), None)
        if last and last[1] == dedup_key:
            return str(last[0])
        new_id = sha256(f"{dedup_key}:{last[0]}".encode()).hexdigest() if last else dedup_key
        conn.execute(
            "insert into learning_topic_runs (run_id, topic_id, dedup_key) values (%s, %s, %s)"
            " on conflict (run_id) do nothing",
            (new_id[:32], batch.topic_id, dedup_key),
        )
    return new_id[:32]


def mark_topic_completed(
    topic_id: str,
    change_id: int,
    status: RunStatus | None = None,
) -> bool:
    """종료 상태(PUBLISHED, DISCARDED, COMPENSATED)일 때만 완료 커서를 단조 증가시킨다.

    FAILED나 대기 상태(HELD, PENDING_APPROVAL 등)에서는 커서를 올리지 않고 False를 돌려준다.
    """
    if not re.fullmatch(documents.TOPIC_ID, topic_id):
        raise FatalError("주제 ID의 형식을 확인하세요.")
    if change_id < 0:
        raise FatalError("변경 커서(change_id)는 0 이상이어야 합니다.")
    if status not in TERMINAL_STATUSES:
        return False
    with connect() as conn:
        conn.execute(
            "insert into learning_topic_discoveries (topic_id, completed_change_id, updated_at)"
            " values (%s, %s, now())"
            " on conflict (topic_id) do update"
            " set completed_change_id = greatest("
            "     learning_topic_discoveries.completed_change_id,"
            "     excluded.completed_change_id"
            " ),"
            " updated_at = now()",
            (topic_id, change_id),
        )
    return True


@dataclass(frozen=True)
class TopicDiscoveryRunner:
    """변경된 학습 질문을 찾아 TilBatchRunner로 실행하고 종료된 주제의 커서만 올린다.

    일시 오류로 멈춘 실행은 다음 회차에 잇고, 사람의 확인이 필요한 실행은 그대로 둔다.
    """

    build: Build
    notifier: Notifier
    config_rev: str
    discover: Callable[[], DiscoveryResult] = discover_topics
    new_run_id: Callable[[TopicBatch, str, int], str | None] = topic_run_id
    find_existing: Callable[[str, Build], ExistingRun | None] = lookup_recorded_run
    start_run: StartRun = runs.start
    complete_topic: Callable[[str, int, RunStatus | None], bool] = mark_topic_completed

    def __call__(self) -> BatchSummary:
        found = self.discover()
        change_ids = {item.batch.topic_id: item.change_id for item in found.topics}
        summary = TilBatchRunner(
            discover=lambda: found.batches,
            build=self.build,
            notifier=self.notifier,
            config_rev=self.config_rev,
            new_run_id=lambda batch, key: self.new_run_id(batch, key, change_ids[batch.topic_id]),
            find_existing=self.find_existing,
            start_run=self.start_run,
            proceed_run=resume_recorded_run,
        )()
        for outcome in summary.outcomes:
            self.complete_topic(outcome.topic_id, change_ids[outcome.topic_id], outcome.run_status)
        for empty in found.empty_topics:
            self.complete_topic(empty.topic_id, empty.change_id, "DISCARDED")
        return summary
