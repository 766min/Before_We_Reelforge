"""V01 예약 게시 확인 대기(SCHEDULED) 실행을 주기적으로 점검하고 재개하는 스케줄러."""

import logging
import traceback
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import APIRouter, Depends, FastAPI
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import StateSnapshot

from adapters import run_views
from common.exceptions import FatalError
from ports.notifier import Notifier

from . import runs
from .auth import current_admin
from .graph import RunStatus, run_status
from .runs import Build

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


def _list_scheduled() -> list[str]:
    return run_views.with_status("SCHEDULED")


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


def _require_due_v01(current: datetime) -> Callable[[StateSnapshot], None]:
    def check(snapshot: StateSnapshot) -> None:
        req = _v01_interrupt(snapshot)
        due = _parse_due(req.get("next_check_at")) if req is not None else None
        if due is None or due > current:
            raise _SkipPublicationCheck()

    return check


@dataclass(frozen=True)
class PublicationCheckRunner:
    """확인 시각이 지난 SCHEDULED 실행을 찾아 V01로 재개한다."""

    build: Build
    notifier: Notifier
    now: Callable[[], datetime] = _default_now
    list_scheduled: Callable[[], Sequence[str]] = _list_scheduled
    is_working: Callable[[str], bool] = run_views.is_working
    open_read: Callable[[], AbstractContextManager[BaseCheckpointSaver[Any]]] = (
        run_views.open_to_read
    )
    proceed_run: ProceedRun = runs.proceed

    def __call__(self) -> PublicationCheckSummary:
        outcomes: list[PublicationCheckOutcome] = []
        current = self.now().astimezone(UTC)
        for run_id in self.list_scheduled():
            try:
                if self.is_working(run_id):
                    outcomes.append(PublicationCheckOutcome(run_id=run_id, status="SKIPPED"))
                    continue
                with self.open_read() as saver:
                    graph = self.build(saver)
                    latest = graph.get_state({"configurable": {"thread_id": run_id}})
                    snapshot = graph.get_state(latest.config) if latest.values else latest
                if snapshot.values.get("run_id") != run_id:
                    outcomes.append(PublicationCheckOutcome(run_id=run_id, status="SKIPPED"))
                    continue
                req = _v01_interrupt(snapshot)
                raw_next = req.get("next_check_at") if req is not None else None
                due = _parse_due(raw_next)
                if req is None or due is None or due > current:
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
                    check=_require_due_v01(current),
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
    """게시 확인 스케줄러를 앱 수명주기에 붙이고 상태를 조회하는 관리자 라우터를 만든다."""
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

    return router
