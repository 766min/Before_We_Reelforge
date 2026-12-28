"""변경된 학습 질문을 탐지하고 최신 유효 원문 전체로 실행 배치를 만든다."""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, cast

from psycopg import Connection

from adapters import documents, uploads
from adapters.db import connect
from adapters.uploads import Source
from common.exceptions import FatalError
from ports.notifier import Notifier

from . import runs
from .graph import RunStatus
from .pipeline import til_build
from .preflight import _same_uploader
from .runs import Build
from .schedule import ScanSchedule
from .til_pipeline import TilNodes
from .til_runner import BatchSummary, StartRun, TilBatchRunner, TopicBatch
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
        refs = tuple(sorted(source_ref(source) for source in valid))
        topics.append(
            DiscoveredTopic(
                batch=TopicBatch(topic_id=topic_id, source_refs=refs),
                change_id=change_id,
                sources=valid,
            )
        )
    return DiscoveryResult(topics=tuple(topics), empty_topics=tuple(empty_topics))


def discover_batches(
    read_changed: Callable[[], Sequence[tuple[str, int]]] = changed_topics,
    read_latest: Callable[[str], Sequence[Source]] = uploads.latest_for_topic,
) -> tuple[TopicBatch, ...]:
    """TilBatchRunner.discover에 바로 넘길 수 있는 배치 목록만 돌려준다."""
    return discover_topics(read_changed=read_changed, read_latest=read_latest).batches


def is_batch_started(dedup_key: str) -> bool:
    """같은 중복 방지 키로 이미 시작한 실행이 workflow_runs에 있는지 확인한다."""
    if not dedup_key.strip():
        raise FatalError("중복 방지 키를 확인하세요.")
    run_id = dedup_key[:32]
    with connect() as conn:
        row = conn.execute(
            "select 1 from workflow_runs where run_id = %s",
            (run_id,),
        ).fetchone()
    return row is not None


def recorded_run_status(dedup_key: str) -> RunStatus | None:
    """같은 중복 방지 키의 실행 상태를 workflow_runs에서 읽는다."""
    if not dedup_key.strip():
        raise FatalError("중복 방지 키를 확인하세요.")
    run_id = dedup_key[:32]
    with connect() as conn:
        row = conn.execute(
            "select status from workflow_runs where run_id = %s",
            (run_id,),
        ).fetchone()
    return cast(RunStatus, str(row[0])) if row else None


def mark_topic_completed(
    topic_id: str,
    change_id: int,
    status: RunStatus | str | None = None,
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
    """변경된 학습 질문을 찾아 TilBatchRunner로 실행하고 종료된 주제의 커서만 올린다."""

    build: Build
    notifier: Notifier
    config_rev: str
    discover: Callable[[], DiscoveryResult] = discover_topics
    is_already_started: Callable[[str], bool] = is_batch_started
    start_run: StartRun = runs.start
    complete_topic: Callable[[str, int, RunStatus | str | None], bool] = mark_topic_completed
    read_run_status: Callable[[str], RunStatus | None] | None = None
    complete_empty_topics: bool = True

    def __call__(self) -> BatchSummary:
        found = self.discover()
        change_ids = {item.batch.topic_id: item.change_id for item in found.topics}
        runner = TilBatchRunner(
            discover=lambda: found.batches,
            build=self.build,
            notifier=self.notifier,
            config_rev=self.config_rev,
            is_already_started=self.is_already_started,
            start_run=self.start_run,
        )
        summary = runner()
        status_reader = (
            self.read_run_status
            if self.read_run_status is not None
            else (recorded_run_status if self.is_already_started is is_batch_started else None)
        )
        for outcome in summary.outcomes:
            change_id = change_ids.get(outcome.topic_id)
            if change_id is None:
                continue
            if outcome.status == "STARTED" and outcome.error_type is None:
                if outcome.run_status in TERMINAL_STATUSES:
                    self.complete_topic(outcome.topic_id, change_id, outcome.run_status)
            elif outcome.status == "SKIPPED" and outcome.dedup_key and status_reader is not None:
                existing = status_reader(outcome.dedup_key)
                if existing in TERMINAL_STATUSES:
                    self.complete_topic(outcome.topic_id, change_id, existing)
        if self.complete_empty_topics:
            for empty in found.empty_topics:
                self.complete_topic(empty.topic_id, empty.change_id, "DISCARDED")
        return summary


def build_discovery_runner(
    *,
    notifier: Notifier,
    config_rev: str,
    til: TilNodes | None = None,
    build: Build | None = None,
    discover: Callable[[], DiscoveryResult] = discover_topics,
    is_already_started: Callable[[str], bool] = is_batch_started,
    start_run: StartRun = runs.start,
    complete_topic: Callable[[str, int, RunStatus | str | None], bool] = mark_topic_completed,
    read_run_status: Callable[[str], RunStatus | None] | None = None,
    complete_empty_topics: bool = True,
) -> TopicDiscoveryRunner:
    """A01·P01을 유지하고 재정제 시 B01 전에 멈추는 그래프를 실행기에 연결한다."""
    if (til is None) == (build is None):
        raise FatalError("til 또는 build 중 하나를 지정해야 합니다.")
    if build is None:
        if til is None:
            raise FatalError("til 또는 build 중 하나를 지정해야 합니다.")
        resolved_build = til_build(til, config_rev=config_rev)
    else:
        resolved_build = build
    return TopicDiscoveryRunner(
        build=resolved_build,
        notifier=notifier,
        config_rev=config_rev,
        discover=discover,
        is_already_started=is_already_started,
        start_run=start_run,
        complete_topic=complete_topic,
        read_run_status=read_run_status,
        complete_empty_topics=complete_empty_topics,
    )


def build_discovery_schedule(
    *,
    notifier: Notifier,
    config_rev: str,
    til: TilNodes | None = None,
    build: Build | None = None,
    discover: Callable[[], DiscoveryResult] = discover_topics,
    is_already_started: Callable[[str], bool] = is_batch_started,
    start_run: StartRun = runs.start,
    complete_topic: Callable[[str, int, RunStatus | str | None], bool] = mark_topic_completed,
    read_run_status: Callable[[str], RunStatus | None] | None = None,
    complete_empty_topics: bool = True,
) -> ScanSchedule:
    """탐지 실행기를 ScanSchedule에 연결한다."""
    runner = build_discovery_runner(
        notifier=notifier,
        config_rev=config_rev,
        til=til,
        build=build,
        discover=discover,
        is_already_started=is_already_started,
        start_run=start_run,
        complete_topic=complete_topic,
        read_run_status=read_run_status,
        complete_empty_topics=complete_empty_topics,
    )
    return ScanSchedule(runner)
