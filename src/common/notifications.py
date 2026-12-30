"""작업 결과를 사람에게 알린다. 알림이 실패해도 본 작업은 계속한다."""

import logging
import time
from collections.abc import Callable, Mapping
from enum import StrEnum

from common.exceptions import RetryableError
from common.run_context import for_run
from ports.notifier import Notifier

logger = logging.getLogger(__name__)

_MAX_WAIT = 60  # 이보다 오래 기다리라고 하면 본 작업이 밀리지 않게 포기한다


class Alert(StrEnum):
    CHECK_TIL = "👀 *TIL을 확인해 주세요*"
    SELECT_STORYBOARD = "👀 *콘티를 골라 주세요*"
    CHECK_STORYBOARD = "👀 *콘티를 확인해 주세요*\n마스터 콘티도 통과하지 못했어요."
    CHECK_VIDEO = "👀 *영상을 확인해 주세요*\n확인해야 인스타그램에 올라가요."
    CHECK_POST = (
        "👀 *올라갔는지 확인해 주세요*\n"
        "인스타그램에서 답이 안 왔어요. 두 번 올라갈 수 있으니 확인하기 전에 다시 올리지 마세요."
    )
    CHECK_RESULT = (
        "👀 *제대로 됐는지 확인해 주세요*\n답이 안 와서 결과를 몰라요. 확인해야 다음으로 넘어가요."
    )
    CHECK_RECORD = (
        "👀 *노션에 기록됐는지 확인해 주세요*\n"
        "인스타그램에는 올라갔어요. 기록이 없을 때만 직접 적어 주세요."
    )
    RECORD_FAILED = (
        "🚨 *노션에 기록하지 못했어요*\n인스타그램에는 올라갔어요. 영상을 다시 올리지 마세요."
    )
    STORYBOARD_SELECTED = "📝 *콘티가 정해졌어요*"
    SCHEDULED = "📅 *게시가 예약됐어요*"
    REQUESTED = "📤 *바로 게시를 요청했어요. 게시 확인 중이에요*"
    PUBLISHED = "🎉 *인스타그램에 올라갔어요*"
    PUBLISH_CANCELLED = (
        "🚫 *게시가 취소됐어요*\n"
        "Buffer와 인스타그램을 확인하세요. "
        "다시 올릴 때는 중복 게시를 확인한 뒤 새 실행으로 진행하세요."
    )
    PUBLISH_FAILED = "🚨 *인스타그램에 올리지 못했어요*"
    FAILED = "🚨 *작업이 중간에 멈췄어요*"


def _send(notifier: Notifier, text: Callable[[], str]) -> None:
    """안 간 것이 확실할 때만 다시 보낸다. 갔는지 모를 때 다시 보내면 두 번 갈 수 있다."""
    for wait in (2, 5):
        try:
            return notifier.send(text())
        except RetryableError as error:
            if error.retry_after > _MAX_WAIT:
                raise
            time.sleep(max(wait, error.retry_after))
    notifier.send(text())


def notify(
    notifier: Notifier,
    run_id: str,
    alert: Alert,
    details: Mapping[str, str] | Callable[[], Mapping[str, str]] | None = None,
) -> None:
    """details는 {"제목": ..., "영상": ...}처럼 보여 줄 순서대로 넣는다."""

    def text() -> str:
        current = details() if callable(details) else details
        lines = [
            f"⏰ *`{value}`*" if label == "예약" else f"{label}: {value}"
            for label, value in (current or {}).items()
        ]
        return "\n\n".join(filter(None, [alert, "\n".join(lines), f"`실행 ID: {run_id}`"]))

    try:
        # 실행의 잠금을 푼 뒤나 미뤄서 보낼 때도 전송 실패에 실행 ID가 남게 한다
        with for_run(run_id):
            _send(notifier, text)
    except Exception as error:
        logger.warning(
            "알림 전송 실패: 실행 ID %s, %s, %s", run_id, alert.name, type(error).__name__
        )
