"""웹 요청에서 난 예외를 정해진 응답으로 바꾼다. 앱을 만들 때 한 번 등록한다."""

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError

logger = logging.getLogger(__name__)

# 예외 문구에는 설정 이름 같은 내부 정보가 있어 로그에만 남기고, 밖에는 정해진 말만 보낸다
_ANSWERS: dict[type[Exception], tuple[int, str, str]] = {
    RetryableError: (503, "RETRYABLE", "잠시 뒤 다시 시도해 주세요."),
    FatalError: (500, "FATAL", "처리할 수 없습니다. 관리자에게 알려 주세요."),
    ManualRequiredError: (
        500,
        "MANUAL_REQUIRED",
        "결과를 사람이 확인해야 합니다. 다시 시도하지 마세요.",
    ),
}
_UNKNOWN = (500, "INTERNAL_ERROR", "서버 오류가 발생했습니다. 관리자에게 알려 주세요.")


async def _handle_error(request: Request, error: Exception) -> JSONResponse:
    found = (answer for kind, answer in _ANSWERS.items() if isinstance(error, kind))
    status, code, message = next(found, _UNKNOWN)
    logger.error("%s %s 실패 [%s]", request.method, request.url.path, code, exc_info=error)
    return JSONResponse({"code": code, "message": message}, status)


async def _handle_invalid(request: Request, error: Exception) -> JSONResponse:
    # FastAPI 기본 응답은 받은 값을 그대로 돌려줘서, 틀린 칸의 위치만 보낸다
    assert isinstance(error, RequestValidationError)
    fields = [".".join(map(str, item["loc"])) for item in error.errors()]
    content = {"code": "INVALID_REQUEST", "message": "요청 값이 잘못됐습니다.", "fields": fields}
    return JSONResponse(content, 422)


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ReelforgeError, _handle_error)
    app.add_exception_handler(RequestValidationError, _handle_invalid)
    app.add_exception_handler(Exception, _handle_error)
