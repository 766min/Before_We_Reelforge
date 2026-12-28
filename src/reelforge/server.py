"""웹 서버. 화면과 로그인, 가입 승인, TIL 올리기 API를 켠다."""

import logging
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from adapters.drive import DriveFiles
from common.exception_handlers import register_exception_handlers
from common.logger import setup_logging

from . import auth
from .upload_api import limit_body, upload_router

logger = logging.getLogger(__name__)
WEB = Path(__file__).parents[2] / "web" / "out"

app = FastAPI()
register_exception_handlers(app)
app.middleware("http")(limit_body)
app.include_router(auth.router)
app.include_router(upload_router(DriveFiles()))
# schedule_router는 정제 작업이 생기면 붙인다. 먼저 붙이면 하지 않은 회차도 실행한 것으로 남는다
# 화면을 만들지 않아도 API는 쓸 수 있다. API 주소를 먼저 찾고, 없을 때만 화면 파일을 찾는다
if WEB.is_dir():
    app.frontend("/", directory=WEB, fallback=None)


def main() -> None:
    setup_logging()
    if not WEB.is_dir():
        logger.warning("화면이 없습니다. web 폴더에서 npm ci와 npm run build를 실행하세요.")
    # 주소와 포트는 구글에 등록한 콜백 주소와 같아야 한다 (docs/login.md)
    # 접속 기록에는 구글이 보낸 로그인 코드가 남고, uvicorn 기본 로그 설정은 비밀값을 가리지 않는다
    uvicorn.run(app, host="localhost", port=8080, access_log=False, log_config=None)


if __name__ == "__main__":
    main()
