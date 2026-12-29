"""V01 게시 확인을 기다리거나 확인하다 멈춘 실행을 주기적으로 점검하고 재개하는 스케줄러."""

import logging
import traceback
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, cast

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import APIRouter, Depends, FastAPI
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import StateSnapshot

from adapters import run_records, run_views, videos
from common.exceptions import FatalError, ManualRequiredError
from ports.notifier import Notifier

from . import runs
from .auth import Token, current_admin, recheck_admin
from .graph import RunStatus, run_status
from .publication_nodes import read_booking
from .runs import Build
from .state import State

logger = logging.getLogger(__name__)
JOB_ID = "publication-check"


class _SkipPublicationCheck(Exception):
    """잠금 안에서 상태를 다시 확인하니 지금 점검할 대상이 아니다."""


class ProceedRun(Protocol):
    def __call__(
        self,
        run_id: str,
        build: Build,
        notifier: Notifier,
        *,
        check: Callable[[StateSnapshot], None] | None = None,
    ) -> StateSnapshot: ...


@dataclass(frozen=True)
class PublicationCheckOutcome:
    """실행 한 건의 게시 확인 점검 결과."""

    run_id: str
    status: Literal["CHECKED", "SKIPPED", "FAILED"]
    run_status: RunStatus | None = None
    next_check_at: str | None = None
    error_type: str | None = None


@dataclass(frozen=True)
class PublicationCheckSummary:
    """한 번의 예약 게시 확인 회차 결과 요약."""

    outcomes: tuple[PublicationCheckOutcome, ...]

    @property
    def checked_count(self) -> int:
        return sum(1 for item in self.outcomes if item.status == "CHECKED")

    @property
    def skipped_count(self) -> int:
        return sum(1 for item in self.outcomes if item.status == "SKIPPED")

    @property
    def failed_count(self) -> int:
        return sum(1 for item in self.outcomes if item.status == "FAILED")


def _default_now() -> datetime:
    return datetime.now(UTC)


def _with_statuses(*statuses: str) -> list[str]:
    """상태를 하나씩 읽는 사이에 상태가 바뀐 실행도 한 번만 넣는다."""
    return list(dict.fromkeys(run_id for s in statuses for run_id in run_views.with_status(s)))


def _list_candidates() -> list[str]:
    """V01에서 꺼지면 PUBLISHING, 조회가 실패하면 FAILED로 남는다."""
    # shortcut: 다른 단계에서 멈춘 FAILED도 매번 열어 본다. 느려지면 단계를 DB에서 거른다
    return _with_statuses("SCHEDULED", "PUBLISHING", "FAILED")


def _parse_due(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _v01_interrupt(snapshot: StateSnapshot) -> Mapping[str, Any] | None:
    if not snapshot.interrupts:
        return None
    req = snapshot.interrupts[0].value
    if not isinstance(req, Mapping) or req.get("stage") != "V01":
        return None
    return req


def _next_step(snapshot: StateSnapshot, current: datetime) -> Literal["CHECK", "SKIP", "MANUAL"]:
    """지금 이어 가도 되는지. CHECK인 단계는 조회만 하므로 다시 돌려도 예약하지 않는다."""
    if snapshot.interrupts:
        req = _v01_interrupt(snapshot)
        due = _parse_due(req.get("next_check_at")) if req is not None else None
        return "CHECK" if due is not None and due <= current else "SKIP"
    stages = snapshot.next or tuple(task.name for task in snapshot.tasks)
    if not stages:  # X01까지 돌고도 게시도 정리도 확인하지 못한 채 끝났다
        return "MANUAL" if run_status(snapshot) == "MANUAL_REQUIRED" else "SKIP"
    if stages in (("B01",), ("X01",)):  # 예약됐는지 모르거나 이미 사람이 확인할 차례다
        return "MANUAL"
    if stages not in (("V01",), ("LATER",)):
        return "SKIP"
    # runs.proceed도 RetryableError로 멈춘 단계만 다시 돌린다
    errors = [str(task.error) for task in snapshot.tasks if task.error]
    return "CHECK" if all(e.startswith("RetryableError(") for e in errors) else "MANUAL"


def _verification_matches(snapshot: StateSnapshot) -> bool:
    intent = run_records.pending_verification(snapshot.values["run_id"])
    if intent is None:
        return True
    try:
        booking = read_booking(cast(State, snapshot.values))
    except (FatalError, ManualRequiredError):
        return False
    return bool(
        snapshot.next == ("V01",)
        and booking is not None
        and booking.status == "DONE"
        and not booking.in_progress
        and (
            snapshot.values.get("approval_digest"),
            booking.operation_key,
            snapshot.values.get("buffer_post_id"),
        )
        == intent
        and booking.external_id == intent[2]
    )


def _require_check(current: datetime) -> Callable[[StateSnapshot], None]:
    def check(snapshot: StateSnapshot) -> None:
        if _next_step(snapshot, current) != "CHECK" or not _verification_matches(snapshot):
            raise _SkipPublicationCheck()

    return check


def _read_committed(graph: runs.Graph, run_id: str) -> StateSnapshot:
    latest = graph.get_state({"configurable": {"thread_id": run_id}})
    return graph.get_state(latest.config) if latest.values else latest


def unresolved(build: Build) -> list[dict[str, Any]]:
    """예약했거나 예약했을 수 있는데 게시를 확인하지 못하고 멈춘 실행. 읽기만 한다.

    RETRY는 다음 회차에 다시 조회하고, MANUAL은 사람이 Buffer를 확인해야 한다.
    CONFIRM에서 기다리는 실행은 확인 API가 보여 주므로 넣지 않는다.
    """
    found = []
    with run_views.open_to_read() as saver:
        graph = build(saver)
        # shortcut: 다른 단계에서 멈춘 실행도 모두 열어 본다. 느려지면 단계를 DB에서 거른다
        for run_id in _with_statuses("PUBLISHING", "FAILED", "MANUAL_REQUIRED"):
            snapshot = _read_committed(graph, run_id)
            step = _next_step(snapshot, _default_now())
            if step == "SKIP" or snapshot.interrupts or run_views.is_working(run_id):
                continue
            stages = snapshot.next or tuple(task.name for task in snapshot.tasks)
            recorded = videos.publication(run_id)
            mismatch = step == "CHECK" and not _verification_matches(snapshot)
            found.append(
                {
                    "run_id": run_id,
                    "action": "RETRY" if step == "CHECK" and not mismatch else "MANUAL",
                    **({"reason": "VERIFICATION_MISMATCH"} if mismatch else {}),
                    "stage": stages[0] if stages else None,
                    "publication": snapshot.values.get("publication"),
                    # 체크포인트와 게시 원장의 게시물 ID가 다르면 둘 다 보고 판단한다
                    "buffer_post_id": snapshot.values.get("buffer_post_id"),
                    "recorded_post_id": recorded.buffer_post_id if recorded else None,
                }
            )
    return found


@dataclass(frozen=True)
class PublicationCheckRunner:
    """확인 시각이 지났거나 V01에서 꺼진 실행을 찾아 V01부터 재개한다.

    게시물 ID와 원장이 맞는지는 V01이 조회하기 전에 대조하고, 다르면 X01로 보내 사람에게 알린다.
    자동으로 이어 갈 수 없는 실행은 돌리지 않는다. 관리자에게는 unresolved가 보여 준다.
    """

    build: Build
    notifier: Notifier
    now: Callable[[], datetime] = _default_now
    list_candidates: Callable[[], Sequence[str]] = _list_candidates
    is_working: Callable[[str], bool] = run_views.is_working
    open_read: Callable[[], AbstractContextManager[BaseCheckpointSaver[Any]]] = (
        run_views.open_to_read
    )
    proceed_run: ProceedRun = runs.proceed

    def __call__(self) -> PublicationCheckSummary:
        outcomes: list[PublicationCheckOutcome] = []
        current = self.now().astimezone(UTC)
        for run_id in self.list_candidates():
            try:
                if self.is_working(run_id):
                    outcomes.append(PublicationCheckOutcome(run_id=run_id, status="SKIPPED"))
                    continue
                with self.open_read() as saver:
                    snapshot = _read_committed(self.build(saver), run_id)
                if snapshot.values.get("run_id") != run_id:
                    outcomes.append(PublicationCheckOutcome(run_id=run_id, status="SKIPPED"))
                    continue
                if _next_step(snapshot, current) != "CHECK":
                    req = _v01_interrupt(snapshot)
                    raw_next = req.get("next_check_at") if req is not None else None
                    outcomes.append(
                        PublicationCheckOutcome(
                            run_id=run_id,
                            status="SKIPPED",
                            next_check_at=raw_next if isinstance(raw_next, str) else None,
                        )
                    )
                    continue
                after = self.proceed_run(
                    run_id,
                    self.build,
                    self.notifier,
                    check=_require_check(current),
                )
            except _SkipPublicationCheck:
                outcomes.append(PublicationCheckOutcome(run_id=run_id, status="SKIPPED"))
            except Exception as error:
                where = "".join(traceback.format_tb(error.__traceback__))
                logger.error(
                    "게시 확인 실행 실패: %s %s\n%s",
                    run_id,
                    type(error).__name__,
                    where,
                )
                outcomes.append(
                    PublicationCheckOutcome(
                        run_id=run_id,
                        status="FAILED",
                        error_type=type(error).__name__,
                    )
                )
            else:
                after_req = _v01_interrupt(after)
                after_next = after_req.get("next_check_at") if after_req is not None else None
                outcomes.append(
                    PublicationCheckOutcome(
                        run_id=run_id,
                        status="CHECKED",
                        run_status=run_status(after),
                        next_check_at=after_next if isinstance(after_next, str) else None,
                    )
                )
        return PublicationCheckSummary(outcomes=tuple(outcomes))


class PublicationCheckSchedule:
    """정해진 초 간격으로 게시 확인 러너를 실행하는 백그라운드 스케줄러."""

    def __init__(self, run: Callable[[], object], *, interval_seconds: int = 60) -> None:
        if type(interval_seconds) is not int or not 1 <= interval_seconds <= 3600:
            raise FatalError("게시 확인 주기는 1초에서 3600초 사이의 정수여야 합니다.")
        self._run = run
        self._interval_seconds = interval_seconds
        self._scheduler: Any = BackgroundScheduler(timezone=UTC)

    def start(self) -> None:
        self._scheduler.add_job(
            self._fire,
            "interval",
            seconds=self._interval_seconds,
            id=JOB_ID,
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        if not self._scheduler.running:
            self._scheduler.start()

    def stop(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    def status(self) -> dict[str, Any]:
        job = self._scheduler.get_job(JOB_ID)
        return {
            "running": bool(self._scheduler.running),
            "interval_seconds": self._interval_seconds,
            "next_run_at": job.next_run_time if job else None,
        }

    def _fire(self) -> None:
        try:
            self._run()
        except Exception as error:
            where = "".join(traceback.format_tb(error.__traceback__))
            logger.error("게시 확인 스케줄 실행 실패: %s\n%s", type(error).__name__, where)


def publication_schedule_router(
    build: Build,
    notifier: Notifier,
    *,
    interval_seconds: int = 60,
    admin: Callable[..., str] = current_admin,
    runner: Callable[[], object] | None = None,
) -> APIRouter:
    """게시 확인 스케줄러를 앱 수명주기에 붙이고 상태와 멈춘 실행을 보여 주는 라우터를 만든다."""
    run = runner if runner is not None else PublicationCheckRunner(build, notifier)
    schedule = PublicationCheckSchedule(run, interval_seconds=interval_seconds)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        schedule.start()
        try:
            yield
        finally:
            schedule.stop()

    router = APIRouter(prefix="/admin/publications", lifespan=lifespan)

    @router.get("/schedule", dependencies=[Depends(admin)])
    def show() -> dict[str, Any]:
        return schedule.status()

    @router.get("/unresolved", dependencies=[Depends(admin)])
    def show_unresolved(token: Token = None) -> list[dict[str, Any]]:
        found = unresolved(build)
        recheck_admin(token)
        return found

    return router
