"""웹 요청에서 난 예외를 정해진 응답으로 바꾼다. 앱을 만들 때 한 번 등록한다."""

import logging
import traceback
from typing import Any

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
}
_UNKNOWN = (500, "INTERNAL_ERROR", "서버 오류가 발생했습니다. 관리자에게 알려 주세요.")


def _known_names(node: Any) -> set[str]:
    """API 문서(OpenAPI)에 적힌 칸 이름. 이미 공개된 이름이라 응답에 적어도 된다."""
    if isinstance(node, list):
        return set().union(*map(_known_names, node))
    if not isinstance(node, dict):
        return set()
    names = set(node.get("properties", {}))
    if "in" in node and isinstance(node.get("name"), str):
        names.add(node["name"])
    return names.union(*map(_known_names, node.values()))


async def _handle_error(request: Request, error: Exception) -> JSONResponse:
    found = (answer for kind, answer in _ANSWERS.items() if isinstance(error, kind))
    status, code, message = next(found, _UNKNOWN)
    # 예외 문구와 실제 주소에는 비공개 자료가 섞일 수 있어, 종류와 코드 위치만 남긴다
    path = getattr(request.scope.get("route"), "path", "알 수 없는 주소")
    where = "".join(traceback.format_tb(error.__traceback__))
    logger.error("%s %s [%s] %s\n%s", request.method, path, code, type(error).__name__, where)
    return JSONResponse({"code": code, "message": message}, status)


async def _handle_invalid(request: Request, error: Exception) -> JSONResponse:
    # 받은 값과 모르는 칸 이름은 돌려주지 않는다
    assert isinstance(error, RequestValidationError)
    known = _known_names(request.app.openapi())
    fields = []
    for item in error.errors():
        source, *names = item["loc"]
        shown = [str(n) if isinstance(n, int) or n in known else "알 수 없는 필드" for n in names]
        fields.append(".".join([str(source), *shown]))
    content = {"code": "INVALID_REQUEST", "message": "요청 값이 잘못됐습니다.", "fields": fields}
    return JSONResponse(content, 422)


async def _catch_unknown(request: Request, call_next: RequestResponseEndpoint) -> Response:
    # Exception으로 등록하면 응답한 뒤 다시 던져져서, 웹 서버가 원래 문구를 로그에 남긴다
    try:
        return await call_next(request)
    except Exception as error:
        return await _handle_error(request, error)


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ReelforgeError, _handle_error)
    app.add_exception_handler(RequestValidationError, _handle_invalid)
    app.middleware("http")(_catch_unknown)
