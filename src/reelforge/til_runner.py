"""정해진 시각에 발견한 주제 배치를 실행으로 넘기고, 중복과 배치별 오류를 격리한다."""

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast

from langgraph.types import StateSnapshot

from adapters import documents, run_records
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.notifier import Notifier

from . import recovery, runs
from .graph import RunStatus, run_status
from .intake_node import make_dedup_key
from .runs import Build
from .state import Input

logger = logging.getLogger(__name__)

_TOPIC_ID = re.compile(documents.TOPIC_ID)
_NON_SPACE = re.compile(r"\S+")
_RUN_ID = re.compile(r"[a-z0-9_-]+")


class StartRun(Protocol):
    def __call__(self, first: Input, build: Build, notifier: Notifier) -> StateSnapshot: ...


class ProceedRun(Protocol):
    def __call__(self, run_id: str, build: Build, notifier: Notifier) -> StateSnapshot: ...


@dataclass(frozen=True)
class ExistingRun:
    """DB 등에 이미 기록된 실행의 식별자와 현재 상태, 자동 재개 가능 여부."""

    run_id: str
    status: RunStatus
    recoverable: bool = False


@dataclass(frozen=True)
class TopicBatch:
    """자동 실행이 한 번에 묶어 시작할 주제와 원문 참조 목록.

    dedup_key를 주면 입력으로 계산한 키와 같을 때만 시작한다.
    """

    topic_id: str
    source_refs: tuple[str, ...]
    dedup_key: str | None = None


@dataclass(frozen=True)
class RunOutcome:
    """배치 하나를 처리한 결과. 실패해도 예외 문구는 담지 않고 종류 이름만 남긴다.

    STARTED에는 새 실행을 시작한 결과와 start_run이 돌려준 기존 실행 상태가 담긴다.
    RESUMED에는 일시 오류로 멈춘 기존 실행을 proceed_run으로 다시 이어 간 결과가 담긴다.
    SKIPPED인데 run_id가 있으면 기존 실행이 남아 있는 것이다. needs_recovery가 참이면
    일시 오류로 멈춘 실행이라 proceed_run 연결 또는 수동 재개가 필요하다.
    FAILED인데 run_id가 있으면 시작이나 재개를 시도한 것이라 실행이 남아 있을 수 있다.
    STARTED나 RESUMED인데 error_type이 있으면 실행은 진행했지만 상태를 읽지 못한 것이다.
    """

    topic_id: str
    run_id: str
    dedup_key: str
    status: Literal["STARTED", "RESUMED", "SKIPPED", "FAILED"]
    run_status: RunStatus | None = None
    error_type: str | None = None
    needs_recovery: bool = False
    split_source_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class BatchSummary:
    """한 회차의 자동 실행 결과 요약."""

    config_rev: str
    outcomes: tuple[RunOutcome, ...]

    @property
    def started_count(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == "STARTED")

    @property
    def resumed_count(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == "RESUMED")

    @property
    def skipped_count(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == "SKIPPED")

    @property
    def failed_count(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == "FAILED")


def _is_non_blank_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_split_subset(
    raw_splits: Sequence[Any], expected_sources: Sequence[str]
) -> tuple[str, ...] | None:
    """분리 대기 참조가 원본 배치의 유효한 진부분집합인지 검증한다."""
    if not isinstance(raw_splits, list | tuple) or not isinstance(expected_sources, list | tuple):
        return None
    if not expected_sources or not all(_is_non_blank_str(ref) for ref in expected_sources):
        return None
    if not all(_is_non_blank_str(ref) for ref in raw_splits):
        return None
    refs = tuple(sorted(dict.fromkeys(raw_splits)))
    expected_set = set(expected_sources)
    if not set(refs).issubset(expected_set) or len(refs) >= len(expected_set):
        return None
    return refs


def parse_split_source_refs(
    values: Mapping[str, Any],
    expected_sources: Sequence[str],
    *,
    run_id: str | None = None,
) -> tuple[str, ...] | None:
    """체크포인트의 원본 배치 일치와 분리 원문 참조의 진부분집합 계약을 검증한다."""
    if not values or (run_id is not None and values.get("run_id") != run_id):
        return None
    if not isinstance(expected_sources, list | tuple) or not expected_sources:
        return None
    if not all(_is_non_blank_str(ref) for ref in expected_sources):
        return None
    saved_sources = values.get("source_refs")
    if not isinstance(saved_sources, list | tuple) or not all(
        _is_non_blank_str(ref) for ref in saved_sources
    ):
        return None
    if tuple(sorted(saved_sources)) != tuple(sorted(expected_sources)):
        return None
    raw = values.get("split_source_refs")
    if raw is None:
        return ()
    if not isinstance(raw, list | tuple):
        return None
    return validate_split_subset(raw, expected_sources)


def _validate_config_rev(config_rev: str) -> None:
    if not _NON_SPACE.fullmatch(config_rev):
        raise FatalError("설정 버전(config_rev)을 확인하세요.")


def batch_dedup_key(topic_id: str, source_refs: Sequence[str], config_rev: str) -> str:
    """A01이 다시 계산해 대조하는 키. 원문 참조의 순서와 무관하다."""
    _validate_config_rev(config_rev)
    return make_dedup_key(topic_id, source_refs, config_rev)


def _resolve_dedup_key(batch: TopicBatch, config_rev: str) -> str:
    key = batch_dedup_key(batch.topic_id, batch.source_refs, config_rev)
    if batch.dedup_key not in (None, key):
        raise FatalError("중복 방지 키(dedup_key)가 배치의 입력과 다릅니다.")
    return key


def _log_failure(batch: TopicBatch, run_id: str, error: Exception) -> str:
    """예외 문구와 형식이 틀린 주제 ID에는 비공개 자료가 섞일 수 있어 남기지 않는다."""
    topic_id = batch.topic_id if _TOPIC_ID.fullmatch(batch.topic_id) else "(주제 ID 형식 오류)"
    error_type = type(error).__name__
    logger.error("배치 실패: %s %s %s", topic_id, run_id or "(시작 전)", error_type)
    return error_type


def _never_started(dedup_key: str) -> bool:
    return False


def _no_existing(run_id: str, build: Build) -> ExistingRun | None:
    return None


def is_run_recorded(dedup_key: str) -> bool:
    """같은 중복 방지 키로 만든 실행 기록이 DB에 있는지 확인한다.

    존재 여부만 돌려주므로 일시 오류로 중단된 실행을 구분하거나 복구 대상에 올리지 않는다.
    상태 확인과 복구를 분리하려면 TilBatchRunner에 find_existing=lookup_recorded_run을,
    자동 재개까지 연결하려면 proceed_run=resume_recorded_run을 함께 준다.
    """
    if not dedup_key or not dedup_key.strip():
        return False
    run_id = dedup_key[:32]
    if not _RUN_ID.fullmatch(run_id):
        return False
    return run_records.exists(run_id)


def lookup_recorded_run(run_id: str, build: Build) -> ExistingRun | None:
    """실행 ID로 DB의 현재 상태와 자동으로 재개해도 되는지를 조회한다.

    빈 값이나 형식이 틀린 ID는 DB를 조회하지 않고 None을 돌려준다.
    상태가 FAILED이고 recovery가 저장된 체크포인트를 RESUME으로 판정할 때만 recoverable=True다.
    예약(B01), 게시 확인(V01), 정리(C01)처럼 MANUAL이나 VERIFY_POST인 단계는 재개하지 않는다.
    """
    if not run_id or not run_id.strip() or not _RUN_ID.fullmatch(run_id):
        return None
    record = run_records.get_run(run_id)
    if record is None:
        return None
    return ExistingRun(
        run_id=record.run_id,
        status=cast(RunStatus, record.status),
        recoverable=record.status == "FAILED"
        and recovery.inspect_saved_run(run_id, build).action == "RESUME",
    )


def resume_recorded_run(run_id: str, build: Build, notifier: Notifier) -> StateSnapshot:
    """lookup_recorded_run과 같은 조건을 실행 잠금 안에서 다시 확인하고 runs.proceed로 이어 간다.

    조회한 뒤 다른 곳에서 진행해 조건이 달라졌으면 단계를 돌리지 않고 ManualRequiredError를 낸다.
    """

    def check(snapshot: StateSnapshot) -> None:
        plan = recovery.plan_recovery(snapshot, run_records.read(run_id))
        if run_status(snapshot) != "FAILED" or plan.action != "RESUME":
            raise ManualRequiredError(f"자동으로 이어 갈 수 없는 실행입니다: {run_id}")

    return runs.proceed(run_id, build, notifier, check=check)


def _run_id_from_key(batch: TopicBatch, dedup_key: str) -> str:
    """같은 키면 같은 ID라, 다음 회차나 다른 프로세스가 또 시작해도 runs.start가 하나만 돌린다."""
    return dedup_key[:32]


@dataclass(frozen=True)
class TilBatchRunner:
    """ScanSchedule이 호출할 진입점. 배치 하나가 실패해도 나머지 배치는 계속 시작한다.

    중복 생성 방지와 기존 실행의 상태 확인·복구를 분리하려면 find_existing=lookup_recorded_run을
    연결하고, 일시 오류로 멈춘 실행을 같은 체크포인트에서 재개하려면
    proceed_run=resume_recorded_run을 함께 준다. runs.proceed를 바로 주면 예약이나
    정리 단계도 다시 돈다. 생략하면 복구 대상은 SKIPPED(needs_recovery=True)로 남긴다.
    is_already_started=is_run_recorded는 기존 호환용 단순 존재 확인이다.
    new_run_id가 None을 주면 찾은 뒤 입력이 바뀐 배치라 시작하지 않고 SKIPPED로 남긴다.
    """

    discover: Callable[[], Sequence[TopicBatch]]
    build: Build
    notifier: Notifier
    config_rev: str
    is_already_started: Callable[[str], bool] = _never_started
    find_existing: Callable[[str, Build], ExistingRun | None] = _no_existing
    new_run_id: Callable[[TopicBatch, str], str | None] = _run_id_from_key
    start_run: StartRun = runs.start
    proceed_run: ProceedRun | None = None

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
        dedup_key = run_id = ""
        action: Literal["STARTED", "RESUMED"] = "STARTED"
        try:
            dedup_key = _resolve_dedup_key(batch, self.config_rev)
            if dedup_key in seen_keys:
                return RunOutcome(batch.topic_id, "", dedup_key, "SKIPPED")
            existing: ExistingRun | None = None
            new_id: str | None = ""
            if self.find_existing is not _no_existing:
                new_id = self.new_run_id(batch, dedup_key)
                if new_id is None:
                    return RunOutcome(batch.topic_id, "", dedup_key, "SKIPPED")
                if not _RUN_ID.fullmatch(new_id):
                    raise FatalError("실행 ID(run_id) 형식을 확인하세요.")
                existing = self.find_existing(new_id, self.build)
            if existing is not None:
                seen_keys.add(dedup_key)
                if existing.recoverable and self.proceed_run is not None:
                    run_id = existing.run_id
                    action = "RESUMED"
                    snapshot = self.proceed_run(existing.run_id, self.build, self.notifier)
                else:
                    return RunOutcome(
                        batch.topic_id,
                        existing.run_id,
                        dedup_key,
                        "SKIPPED",
                        run_status=existing.status,
                        needs_recovery=existing.recoverable,
                    )
            else:
                if self.is_already_started(dedup_key):
                    seen_keys.add(dedup_key)
                    return RunOutcome(batch.topic_id, "", dedup_key, "SKIPPED")
                seen_keys.add(dedup_key)
                if not new_id:
                    new_id = self.new_run_id(batch, dedup_key)
                    if new_id is None:
                        return RunOutcome(batch.topic_id, "", dedup_key, "SKIPPED")
                    if not _RUN_ID.fullmatch(new_id):
                        raise FatalError("실행 ID(run_id) 형식을 확인하세요.")
                run_id = new_id
                first: Input = {
                    "run_id": run_id,
                    "dedup_key": dedup_key,
                    "config_rev": self.config_rev,
                    "topic_id": batch.topic_id,
                    # 순서만 바뀐 같은 배치를 runs.start가 다른 입력으로 보지 않게 한다
                    "source_refs": sorted(batch.source_refs),
                }
                snapshot = self.start_run(first, self.build, self.notifier)
        except Exception as error:
            error_type = _log_failure(batch, run_id, error)
            return RunOutcome(
                batch.topic_id,
                run_id,
                dedup_key,
                "FAILED",
                error_type=error_type,
                needs_recovery=isinstance(error, RetryableError),
            )

        try:
            status = run_status(snapshot)
        except Exception as error:
            error_type = _log_failure(batch, run_id, error)
            return RunOutcome(batch.topic_id, run_id, dedup_key, action, error_type=error_type)
        split_refs = parse_split_source_refs(snapshot.values, batch.source_refs, run_id=run_id)
        if split_refs is None:
            error_type = _log_failure(batch, run_id, ManualRequiredError("분리 원문 검증 실패"))
            return RunOutcome(batch.topic_id, run_id, dedup_key, action, error_type=error_type)
        return RunOutcome(
            batch.topic_id,
            run_id,
            dedup_key,
            action,
            run_status=status,
            split_source_refs=split_refs,
        )
