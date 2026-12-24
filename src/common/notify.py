"""작업 결과를 사람에게 알린다. 알림이 실패해도 본 작업은 계속한다."""

import logging
from enum import StrEnum

from common.logger import mask
from ports.notifier import Notifier

logger = logging.getLogger(__name__)


class Alert(StrEnum):
    SELECT_STORYBOARD = "[확인 필요] 콘티를 골라 주세요"
    CHECK_STORYBOARD = "[확인 필요] 마스터 콘티도 떨어졌어요. 콘티를 확인해 주세요"
    CHECK_VIDEO = "[확인 필요] 영상이 완성됐어요. 올리기 전에 확인해 주세요"
    CHECK_TIL = "[확인 필요] TIL을 확인해 주세요"
    CHECK_POST = "[확인 필요] 게시됐는지 알 수 없어요. 인스타그램에서 확인해 주세요"
    CHECK_RECORD = "[확인 필요] 게시했지만 노션에 기록하지 못했어요. 직접 기록해 주세요"
    SCHEDULED = "[예약] 게시 시간이 정해졌어요"
    PUBLISHED = "[완료] 인스타그램에 올라갔어요"
    PUBLISH_FAILED = "[실패] 인스타그램에 올리지 못했어요"
    FAILED = "[실패] 작업이 중간에 멈췄어요"


def notify(notifier: Notifier, run_id: str, alert: Alert, detail: str = "") -> None:
    text = f"{alert}\n실행 ID: {run_id}"
    if detail:
        text += f"\n내용: {detail}"
    try:
        notifier.send(mask(text))
    except Exception:
        logger.warning("알림 전송 실패: 실행 ID %s, %s", run_id, alert, exc_info=True)
