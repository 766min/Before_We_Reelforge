"""공통 예외. '다시 해도 되는가'로 나눈다."""


class ReelforgeError(Exception):
    """프로젝트의 모든 예외의 부모."""


class RetryableError(ReelforgeError):
    """시간 초과, 서버 일시 오류처럼 다시 시도해도 되는 경우."""

    retry_after = 0  # 상대가 기다리라고 한 시간(초). 알려 주지 않으면 0


class FatalError(ReelforgeError):
    """키가 틀림, 권한 없음처럼 다시 해도 안 되는 경우."""


class DoesNotFitError(FatalError):
    """콘티의 글이 화면에 다 들어가지 않는 경우. 콘티를 줄여야 한다."""


class ManualRequiredError(ReelforgeError):
    """게시됐는지 모름, 삭제 실패처럼 사람이 확인해야 하는 경우."""
