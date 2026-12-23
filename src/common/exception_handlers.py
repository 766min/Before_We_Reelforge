"""웹 요청에서 난 예외를 정해진 응답으로 바꾼다. 앱을 만들 때 한 번 등록한다."""

import logging
import traceback

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.middleware.base import RequestResponseEndpoint

from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError

logger = logging.getLogger(__name__)

# 예외 문구에는 내부 정보가 섞일 수 있어 정해진 말만 보낸다
_ANSWERS: dict[type[Exception], tuple[int, str, str]] = {
    RetryableError: (503, "RETRYABLE", "잠시 뒤 다시 시도해 주세요."),
    FatalError: (500, "FATAL", "처리할 수 없습니다. 관리자에게 알려 주세요."),
    ManualRequiredError: (
        500,
        "MANUAL_REQUIRED",
        "결과를 사람이 확인해야 합니다. 다시 시도하지 마세요.",
    ),
    # FastAPI 기본 응답은 받은 값을 그대로 돌려줘서 바꾼다
    RequestValidationError: (422, "INVALID_REQUEST", "요청 값이 잘못됐습니다."),
}
_UNKNOWN = (500, "INTERNAL_ERROR", "서버 오류가 발생했습니다. 관리자에게 알려 주세요.")


async def _handle_error(request: Request, error: Exception) -> JSONResponse:
    found = (answer for kind, answer in _ANSWERS.items() if isinstance(error, kind))
    status, code, message = next(found, _UNKNOWN)
    # 예외 문구와 실제 주소에는 비공개 자료가 섞일 수 있어, 종류와 코드 위치만 남긴다
    path = getattr(request.scope.get("route"), "path", "알 수 없는 주소")
    where = "".join(traceback.format_tb(error.__traceback__))
    logger.error("%s %s [%s] %s\n%s", request.method, path, code, type(error).__name__, where)
    return JSONResponse({"code": code, "message": message}, status)


async def _catch_unknown(request: Request, call_next: RequestResponseEndpoint) -> Response:
    # Exception으로 등록하면 응답한 뒤 다시 던져져서, 웹 서버가 원래 문구를 로그에 남긴다
    try:
        return await call_next(request)
    except Exception as error:
        return await _handle_error(request, error)


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ReelforgeError, _handle_error)
    app.add_exception_handler(RequestValidationError, _handle_error)
    app.middleware("http")(_catch_unknown)
