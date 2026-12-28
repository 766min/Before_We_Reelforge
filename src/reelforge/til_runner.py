"""정해진 시각에 발견한 주제 배치를 실행으로 넘기고, 중복과 배치별 오류를 격리한다."""

import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal, Protocol
from uuid import uuid4

from langgraph.types import StateSnapshot

from adapters import documents
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError
from ports.notifier import Notifier

from . import raw_topic, runs
from .graph import RunStatus, run_status
from .runs import Build
from .state import Input

logger = logging.getLogger(__name__)

_TOPIC_ID = re.compile(documents.TOPIC_ID)
_NON_SPACE = re.compile(r"\S+")
_RUN_ID = re.compile(r"[a-z0-9_-]+")


class StartRun(Protocol):
    def __call__(self, first: Input, build: Build, notifier: Notifier) -> StateSnapshot: ...


@dataclass(frozen=True)
class TopicBatch:
    """자동 실행이 한 번에 묶어 시작할 주제와 원문 참조 목록."""

    topic_id: str
    source_refs: tuple[str, ...]
    dedup_key: str | None = None


@dataclass(frozen=True)
class RunOutcome:
    """배치 하나를 처리한 결과. 실패해도 예외 문구는 담지 않고 종류 이름만 남긴다."""

    topic_id: str
    run_id: str
    dedup_key: str
    status: Literal["STARTED", "SKIPPED", "FAILED"]
    run_status: RunStatus | None = None
    error_type: str | None = None


@dataclass(frozen=True)
class BatchSummary:
    """한 회차의 자동 실행 결과 요약."""

    config_rev: str
    outcomes: tuple[RunOutcome, ...]

    @property
    def started_count(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == "STARTED")

    @property
    def skipped_count(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == "SKIPPED")

    @property
    def failed_count(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == "FAILED")


def _validate_config_rev(config_rev: str) -> None:
    if not _NON_SPACE.fullmatch(config_rev):
        raise FatalError("설정 버전(config_rev)을 확인하세요.")


def _validate_batch_inputs(topic_id: str, source_refs: Sequence[str]) -> tuple[str, ...]:
    if not _TOPIC_ID.fullmatch(topic_id):
        raise FatalError("주제 ID(topic_id) 형식을 확인하세요.")
    refs = tuple(source_refs)
    if not refs:
        raise FatalError("원문 참조(source_refs)가 비어 있습니다.")
    namespaces: set[str] = set()
    for ref in refs:
        matched = raw_topic.REF.fullmatch(ref)
        if not matched:
            raise FatalError("원문 참조(source_refs) 형식을 확인하세요.")
        namespaces.add(matched.group(1))
    if len(set(refs)) != len(refs):
        raise ManualRequiredError("중복된 원문 참조(source_refs)가 있습니다.")
    if len(namespaces) != 1:
        raise ManualRequiredError("서로 다른 출처 공간(source_namespace)의 원문이 섞여 있습니다.")
    return refs


def _canonical_dedup_key(topic_id: str, source_refs: Sequence[str], config_rev: str) -> str:
    payload = json.dumps(
        {
            "config_rev": config_rev,
            "source_refs": sorted(source_refs),
            "topic_id": topic_id,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    return sha256(payload).hexdigest()


def batch_dedup_key(topic_id: str, source_refs: Sequence[str], config_rev: str) -> str:
    """주제, 정렬된 원문 참조, 설정 버전으로 결정적 SHA-256 중복 방지 키를 만든다."""
    refs = _validate_batch_inputs(topic_id, source_refs)
    _validate_config_rev(config_rev)
    return _canonical_dedup_key(topic_id, refs, config_rev)


def _resolve_dedup_key(batch: TopicBatch, config_rev: str) -> str:
    refs = _validate_batch_inputs(batch.topic_id, batch.source_refs)
    if batch.dedup_key is None:
        return _canonical_dedup_key(batch.topic_id, refs, config_rev)
    if not _NON_SPACE.fullmatch(batch.dedup_key):
        raise FatalError("중복 방지 키(dedup_key) 형식을 확인하세요.")
    return batch.dedup_key


def _never_started(dedup_key: str) -> bool:
    return False


def _uuid_run_id(batch: TopicBatch, dedup_key: str) -> str:
    return uuid4().hex


@dataclass(frozen=True)
class TilBatchRunner:
    """ScanSchedule이 호출할 진입점. 배치 하나가 실패해도 나머지 배치는 계속 시작한다."""

    discover: Callable[[], Sequence[TopicBatch]]
    build: Build
    notifier: Notifier
    config_rev: str
    is_already_started: Callable[[str], bool] = _never_started
    new_run_id: Callable[[TopicBatch, str], str] = _uuid_run_id
    start_run: StartRun = runs.start

    def __post_init__(self) -> None:
        _validate_config_rev(self.config_rev)

    def __call__(self) -> BatchSummary:
        batches = tuple(self.discover())
        seen_keys: set[str] = set()
        outcomes: list[RunOutcome] = []
        for batch in batches:
            outcomes.append(self._process(batch, seen_keys))
        return BatchSummary(config_rev=self.config_rev, outcomes=tuple(outcomes))

    def _process(self, batch: TopicBatch, seen_keys: set[str]) -> RunOutcome:
        try:
            dedup_key = _resolve_dedup_key(batch, self.config_rev)
        except ReelforgeError as error:
            error_type = type(error).__name__
            # 예외 문구에는 비공개 자료가 섞일 수 있어 주제와 종류만 남긴다
            logger.warning("배치 검증 실패: %s %s", batch.topic_id, error_type)
            return RunOutcome(
                topic_id=batch.topic_id,
                run_id="",
                dedup_key="",
                status="FAILED",
                error_type=error_type,
            )

        if dedup_key in seen_keys or self.is_already_started(dedup_key):
            return RunOutcome(
                topic_id=batch.topic_id,
                run_id="",
                dedup_key=dedup_key,
                status="SKIPPED",
            )
        seen_keys.add(dedup_key)

        run_id = self.new_run_id(batch, dedup_key)
        if not _RUN_ID.fullmatch(run_id):
            logger.warning("배치 실행 ID 검증 실패: %s %s", batch.topic_id, FatalError.__name__)
            return RunOutcome(
                topic_id=batch.topic_id,
                run_id="",
                dedup_key=dedup_key,
                status="FAILED",
                error_type=FatalError.__name__,
            )

        first: Input = {
            "run_id": run_id,
            "dedup_key": dedup_key,
            "config_rev": self.config_rev,
            "topic_id": batch.topic_id,
            "source_refs": list(batch.source_refs),
        }
        try:
            snapshot = self.start_run(first, self.build, self.notifier)
        except Exception as error:
            error_type = type(error).__name__
            # 예외 문구에는 비공개 자료가 섞일 수 있어 종류만 남긴다
            logger.error("배치 실행 실패: %s %s %s", batch.topic_id, run_id, error_type)
            return RunOutcome(
                topic_id=batch.topic_id,
                run_id=run_id,
                dedup_key=dedup_key,
                status="FAILED",
                error_type=error_type,
            )

        return RunOutcome(
            topic_id=batch.topic_id,
            run_id=run_id,
            dedup_key=dedup_key,
            status="STARTED",
            run_status=run_status(snapshot),
        )
