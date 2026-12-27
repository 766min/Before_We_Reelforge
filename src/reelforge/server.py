"""웹 서버. 로그인과 가입 승인 API를 켠다."""

import uvicorn
from fastapi import FastAPI

from common.exception_handlers import register_exception_handlers
from common.logger import setup_logging

from . import auth

app = FastAPI()
register_exception_handlers(app)
app.include_router(auth.router)
# schedule_router는 정제 작업이 생기면 붙인다. 먼저 붙이면 작업 없이도 그 회차를 실행한 것으로 기록한다


def main() -> None:
    setup_logging()
    # 주소와 포트는 구글에 등록한 콜백 주소와 같아야 한다 (docs/login.md)
    # 접속 기록에는 구글이 보낸 로그인 코드가 남고, uvicorn 기본 로그 설정은 비밀값을 가리지 않는다
    uvicorn.run(app, host="localhost", port=8080, access_log=False, log_config=None)


if __name__ == "__main__":
    main()
