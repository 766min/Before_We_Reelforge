"""웹 서버. 화면과 로그인, 가입 승인, TIL 올리기 API를 켠다."""

import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from fastapi import APIRouter, FastAPI, Request, Response
from starlette.middleware.base import RequestResponseEndpoint

from adapters.drive import DriveFiles
from common.config import optional
from common.exception_handlers import register_exception_handlers
from common.exceptions import FatalError
from common.logger import setup_logging
from ports.files import FileStore
from ports.notifier import Notifier

from . import auth
from .adoption_api import adoption_router
from .progress_api import progress_router
from .runs import Build
from .schedule import schedule_router
from .upload_api import limit_body, upload_router

logger = logging.getLogger(__name__)
WEB = Path(__file__).parents[2] / "web" / "out"


def _origin() -> str:
    origin = optional("APP_ORIGIN", "http://localhost:8080").rstrip("/").lower()
    url = urlsplit(origin)
    local = url.hostname in ("localhost", "127.0.0.1", "::1")
    if (
        not url.hostname
        or url.username is not None
        or "*" in origin
        or origin != f"{url.scheme}://{url.netloc}"
        or not (url.scheme == "https" or (local and url.scheme == "http"))
    ):
        raise ValueError("APP_ORIGIN에는 서비스의 HTTPS 주소를 지정하세요.")
    return origin


ORIGIN = _origin()


async def protect(request: Request, call_next: RequestResponseEndpoint) -> Response:
    hosts = request.headers.getlist("host")
    origins = request.headers.getlist("origin")
    if len(hosts) != 1 or hosts[0].lower() != urlsplit(ORIGIN).netloc:
        response = Response(status_code=400)
    elif origins and origins != [ORIGIN]:
        response = Response(status_code=403)
    elif (
        request.method not in ("GET", "HEAD")
        and request.headers.get("sec-fetch-site") == "cross-site"
    ):
        response = Response(status_code=403)
    else:
        response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'"
    )
    if ORIGIN.startswith("https://"):
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    if request.url.path.startswith(("/auth/", "/admin/")):
        response.headers["Cache-Control"] = "no-store"
    return response


def create_app(
    *,
    files: FileStore | None = None,
    scheduled_run: Callable[[], object] | None = None,
    adoption: tuple[Build, Notifier] | None = None,
    extra_routers: Sequence[APIRouter] = (),
) -> FastAPI:
    """웹 앱을 조립한다. 스케줄 라우터와 TIL 채택 API는 넘겨받은 것만 켠다."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    register_exception_handlers(app)
    app.middleware("http")(limit_body)
    # 나중에 붙인 것이 먼저 돈다. 크기로 거절한 답에도 보안 헤더가 붙는다
    app.middleware("http")(protect)
    app.include_router(auth.router)
    app.include_router(upload_router(files if files is not None else DriveFiles()))
    app.include_router(progress_router(scheduled=scheduled_run is not None))
    if adoption:
        app.include_router(adoption_router(*adoption))
    # schedule_router는 정제 작업이 생기면 붙인다. 먼저 붙이면 하지 않은 회차도 실행한 것으로 남는다
    if scheduled_run is not None:
        app.include_router(schedule_router(scheduled_run))
    for router in extra_routers:
        app.include_router(router)
    # API 주소를 먼저 찾고, 없을 때만 화면 파일을 찾는다
    if WEB.is_dir():
        app.frontend("/", directory=WEB, fallback=None)
    return app


app = create_app()


def _app_to_run() -> FastAPI:
    """REELFORGE_GRAPH_ENABLED=true일 때만 그래프와 스케줄러까지 켠다."""
    enabled = optional("REELFORGE_GRAPH_ENABLED", "false").lower()
    if enabled not in ("true", "false"):
        raise FatalError("REELFORGE_GRAPH_ENABLED에는 true나 false를 적으세요.")
    if enabled == "false":
        return app
    from adapters.trace_policy import runtime_approval

    from .graph_server import graph_app_from_env  # 그 모듈이 이 파일의 create_app을 쓴다

    return graph_app_from_env(runtime=runtime_approval())


def main() -> None:
    setup_logging()
    if not WEB.is_dir():
        logger.warning("화면이 없습니다. web 폴더에서 npm ci와 npm run build를 실행하세요.")
    # 주소와 포트는 구글에 등록한 콜백 주소와 같아야 한다 (docs/login.md)
    # 접속 기록에는 구글이 보낸 로그인 코드가 남고, uvicorn 기본 로그 설정은 비밀값을 가리지 않는다
    uvicorn.run(_app_to_run(), host="localhost", port=8080, access_log=False, log_config=None)


if __name__ == "__main__":
    main()
