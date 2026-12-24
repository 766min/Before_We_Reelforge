"""작업 결과를 사람에게 알린다. 알림이 실패해도 본 작업은 계속한다."""

import logging

from common.logger import mask
from ports.notifier import Notifier

logger = logging.getLogger(__name__)


def notify(notifier: Notifier, run_id: str, status: str, reason: str = "") -> None:
    text = f"[{status}] 실행 ID: {run_id}"
    if reason:
        text += f"\n이유: {reason}"
    try:
        notifier.send(mask(text))
    except Exception:
        logger.warning("알림 전송 실패: 실행 ID %s, 상태 %s", run_id, status, exc_info=True)
