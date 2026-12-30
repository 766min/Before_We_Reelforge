"""정해진 시각에 TIL 정제를 시작하고, 관리자가 그 시각을 바꾸게 한다."""

import logging
import traceback
from collections.abc import AsyncIterator, Callable
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime, timedelta
from threading import Event, Lock
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from pydantic import AfterValidator, BaseModel

from adapters import settings
from adapters.checkpoint import open_locked
from common.config import optional
from common.exceptions import FatalError, RetryableError

from .auth import current_admin
from .til_runner import BatchSummary

logger = logging.getLogger(__name__)
# 1분마다 도는 확인 작업이 INFO 로그를 채우지 않게 한다
logging.getLogger("apscheduler.executors").setLevel(logging.WARNING)

# 관리자 화면에서 고를 수 있는 시각 (팀 합의, 2026-12-25)
CHOICES = ("0 0 * * *", "0 6 * * *", "0 12 * * *", "0 18 * * *")
DEFAULT_CRON = "0 0 * * *"
KST = ZoneInfo("Asia/Seoul")  # 서버의 시간대를 따르지 않는다
KEY = "scan_cron"
LAST_RUN_KEY = "scan_last_run"
JOB_ID = "scan"
# 서버가 잠깐 멈췄다 깨어나도 그날 실행을 건너뛰지 않는다 (APScheduler 기본값은 1초)
LATE_LIMIT = timedelta(hours=1)
# DB가 잠깐 끊겨도 그 회차를 놓치지 않게 다시 시도하기 전에 기다리는 초
RETRY_DELAYS = (5, 30, 60)


def _trigger(cron: str) -> CronTrigger:
    # APScheduler는 요일 0을 월요일로, 표준 cron은 일요일로 읽어 숫자를 받으면 하루가 밀린다
    if any(letter.isdigit() for letter in "".join(cron.split()[4:])):
        raise FatalError("실행 시각의 요일은 숫자 대신 mon, sun처럼 적어야 합니다.")
    try:
        return CronTrigger.from_crontab(cron, timezone=KST)
    except ValueError:
        raise FatalError("실행 시각(scan_cron, SCAN_CRON)이 올바른 cron이 아닙니다.") from None


def _slot(cron: str, now: datetime) -> str:
    """지금 맡은 예정 시각. 없으면 빈 문자열. APScheduler는 이 값을 알려 주지 않는다."""
    trigger = _trigger(cron)
    start = slot = now.astimezone(KST) - LATE_LIMIT
    while (fire := trigger.get_next_fire_time(slot, now)) and fire <= now:
        slot = fire
    return slot.isoformat() if slot != start else ""


def _default() -> str:
    return optional("SCAN_CRON", DEFAULT_CRON)


def _saved() -> str:
    return settings.read(KEY) or _default()


def next_run() -> datetime | None:
    """저장한 시각대로면 다음에 정제를 시작할 때."""
    found: datetime | None = _trigger(_saved()).get_next_fire_time(None, datetime.now(KST))
    return found


class ScanSchedule:
    """DB에 저장한 시각이 기준이고, 스케줄러는 1분마다 그 값에 맞춘다."""

    def __init__(self, run: Callable[[], object], *, shared: bool = False) -> None:
        self._shared = shared
        self._run = run
        self._lock = Lock()  # 저장과 적용 사이에 옛 값이 끼어들지 못하게 한다
        self._stopping = Event()
        self._scheduler: Any = BackgroundScheduler(timezone=KST)

    def start(self) -> None:
        self.sync()
        # 적용 실패와 다른 프로세스에서 바꾼 값을 따라잡는다
        self._scheduler.add_job(
            self.sync, "interval", minutes=1, id="scan-sync", replace_existing=True
        )
        self._scheduler.start()

    def stop(self) -> None:
        self._stopping.set()
        self._scheduler.shutdown(wait=False)

    def sync(self) -> None:
        with self._lock:
            self._apply(_saved())

    def change(self, cron: str, updated_by: str) -> None:
        with self._lock:
            settings.write(KEY, cron, updated_by)
            try:
                self._apply(cron)
            except Exception as error:
                raise RetryableError("실행 시각을 저장했지만 아직 적용하지 못했습니다.") from error

    def status(self) -> dict[str, Any]:
        """saved와 applied가 다르면 저장한 시각이 아직 적용되지 않은 것이다."""
        job = self._scheduler.get_job(JOB_ID)
        return {
            "saved": _saved(),
            "applied": self._applied(),
            "next_run_at": job.next_run_time if job else None,
            "timezone": KST.key,
            "choices": CHOICES,
        }

    def _applied(self) -> str | None:
        job = self._scheduler.get_job(JOB_ID)
        return job.args[0] if job else None

    def _apply(self, cron: str) -> None:
        # 같은 값을 다시 등록하면 막 시작하려던 실행이 다음 날로 밀릴 수 있다
        if cron == self._applied():
            return
        self._scheduler.add_job(
            self._fire,
            _trigger(cron),
            args=[cron],
            id=JOB_ID,
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=int(LATE_LIMIT.total_seconds()),
        )

    def _fire(self, cron: str) -> None:
        slot = _slot(cron, datetime.now(KST))
        try:
            # 실행하기 전에 기록한다. 중간에 실패해도 같은 시각에 두 번 실행하지 않는다
            with ExitStack() as stack:
                while self._shared and slot:
                    try:
                        stack.enter_context(open_locked("til:refinement", "정제가 진행 중입니다."))
                        break
                    except RetryableError as error:
                        if str(error) != "정제가 진행 중입니다.":
                            raise
                        if self._stopping.wait(2):
                            return
                if slot and self._claim(cron, slot):
                    logger.info("TIL 정제 자동 실행 시작: %s", slot)
                    self._run()
                else:
                    logger.info("시각이 바뀌었거나 이미 맡은 회차라 건너뜁니다: %s", slot)
        except Exception as error:
            # 예외 문구에는 비공개 자료가 섞일 수 있어 종류와 코드 위치만 남긴다
            where = "".join(traceback.format_tb(error.__traceback__))
            logger.error("TIL 정제 자동 실행 실패: %s %s\n%s", slot, type(error).__name__, where)

    def _claim(self, cron: str, slot: str) -> bool:
        """시각 변경과 겹치면 DB에 먼저 저장된 쪽을 따른다. 변경이 먼저면 실행하지 않는다."""
        for delay in (*RETRY_DELAYS, None):
            try:
                return settings.advance(
                    LAST_RUN_KEY, slot, "scheduler", given=(KEY, cron, _default())
                )
            except RetryableError:
                if delay is None or self._stopping.wait(delay):
                    raise
        return False


def _allowed(cron: str) -> str:
    if cron not in CHOICES:
        raise ValueError("선택지에 없는 시각")
    return cron


class ScheduleChange(BaseModel, extra="forbid"):
    # scan_last_run처럼 시스템이 관리하는 값은 받지 않는다
    scan_cron: Annotated[str, AfterValidator(_allowed)]


def schedule_router(
    run: Callable[[], object], admin: Callable[..., str] = current_admin
) -> APIRouter:
    """앱에 붙이면 앱과 함께 스케줄러가 켜지고 꺼진다.

    admin은 요청한 관리자의 ID를 돌려주고, 관리자가 아니면 HTTPException을 내야 한다.
    """

    def execute() -> object:
        # 예약 회차 기록과 별개로 서버 간 동시 진입을 막는다.
        with open_locked("til:refinement", "정제가 진행 중입니다."):
            return run()

    schedule = ScanSchedule(run, shared=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        schedule.start()
        try:
            yield
        finally:
            schedule.stop()

    router = APIRouter(prefix="/admin/schedule", lifespan=lifespan)

    @router.get("", dependencies=[Depends(admin)])
    def show() -> dict[str, Any]:
        return schedule.status()

    @router.put("")
    def change(body: ScheduleChange, admin_id: Annotated[str, Depends(admin)]) -> dict[str, Any]:
        schedule.change(body.scan_cron, admin_id)
        return schedule.status()

    @router.post("/run", dependencies=[Depends(admin)])
    def start_now(body: dict[str, Any]) -> dict[str, str]:
        if body:
            raise HTTPException(422, "실행 설정은 받지 않습니다.")
        try:
            result = execute()
        except RetryableError as error:
            if str(error) == "정제가 진행 중입니다.":
                return {"status": "busy"}
            raise HTTPException(503, "정제 상태를 확인할 수 없습니다.") from None
        except Exception:
            raise HTTPException(500, "정제 중 오류가 발생했습니다.") from None
        if isinstance(result, BatchSummary):
            if result.failed_count or any(item.error_type for item in result.outcomes):
                raise HTTPException(500, "일부 정제 작업에 실패했습니다.")
            if not (result.started_count or result.resumed_count):
                if result.skipped_count:
                    return {"status": "skipped"}
                return {"status": "empty"}
        return {"status": "started"}

    return router
