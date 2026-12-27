"""웹 서버. 로그인, 가입 승인, 실행 시각 API를 한 앱으로 켠다."""

import logging

import uvicorn
from fastapi import FastAPI

from common.exception_handlers import register_exception_handlers
from common.logger import setup_logging

from . import auth
from .schedule import schedule_router

logger = logging.getLogger(__name__)


def _refine() -> None:
    # shortcut: 정제 작업이 아직 없어 경고만 남긴다. 그래프를 연결할 때 이 함수를 바꾼다
    logger.warning("정제 작업이 아직 연결되지 않아 이번 회차는 아무것도 하지 않았습니다.")


app = FastAPI()
register_exception_handlers(app)
app.include_router(auth.router)
app.include_router(schedule_router(_refine))


def main() -> None:
    setup_logging()
    # 주소와 포트는 구글에 등록한 콜백 주소와 같아야 한다 (docs/login.md)
    # 접속 기록에는 구글이 보낸 로그인 코드가 남고, uvicorn 기본 로그 설정은 비밀값을 가리지 않는다
    uvicorn.run(app, host="localhost", port=8080, access_log=False, log_config=None)


if __name__ == "__main__":
    main()
