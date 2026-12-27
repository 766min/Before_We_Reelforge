"""웹 서버. 화면과 로그인, 가입 승인 API를 켠다."""

from pathlib import Path

import uvicorn
from fastapi import FastAPI

from common.exception_handlers import register_exception_handlers
from common.logger import setup_logging

from . import auth

app = FastAPI()
register_exception_handlers(app)
app.include_router(auth.router)
# schedule_router는 정제 작업이 생기면 붙인다. 먼저 붙이면 하지 않은 회차도 실행한 것으로 남는다
# API 주소를 먼저 찾고, 없을 때만 화면 파일을 찾는다
app.frontend("/", directory=Path(__file__).parent / "web", fallback=None)


def main() -> None:
    setup_logging()
    # 주소와 포트는 구글에 등록한 콜백 주소와 같아야 한다 (docs/login.md)
    # 접속 기록에는 구글이 보낸 로그인 코드가 남고, uvicorn 기본 로그 설정은 비밀값을 가리지 않는다
    uvicorn.run(app, host="localhost", port=8080, access_log=False, log_config=None)


if __name__ == "__main__":
    main()
