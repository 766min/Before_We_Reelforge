# 회원가입, 로그인과 권한

이메일과 비밀번호, 또는 구글 계정으로 가입합니다. 가입 후 로그인해도 관리자가 역할을 부여하기 전까지는 영상 승인 등 보호된 기능을 사용할 수 없습니다.

- 승인 대기 중이라면 [가입 승인 절차](#가입-승인하기)를 확인하세요. [내 계정 조회](#api)에서 `role`이 `null`이면 승인 대기 상태입니다.
- 보호된 API에서 401이 나오면 로그인 상태를, 403이 나오면 승인 여부와 [필요한 역할](#다른-api에-붙이기)을 확인하세요.

| 역할 | 뜻 | 할 수 있는 일 |
|---|---|---|
| 없음 | 승인 대기 | 로그인과 내 정보 확인만 |
| `USER` | 팀원 | 팀원 기능 |
| `ADMIN` | 팀장 | 팀원 기능, 관리자 기능, 가입 승인 |

## 서버 켜기
[화면](screens.md)과 로그인, 가입 승인 API를 [server.py](../src/reelforge/server.py)로 켭니다. 화면을 만들 때는 [Node.js](https://nodejs.org/) 20.9 이상이 필요합니다. 끌 때는 Ctrl+C를 누릅니다.

먼저 서버용 환경 파일에 다음 값을 지정합니다. 실제 값은 커밋하지 않습니다.

- `POSTGRES_PASSWORD`는 Compose에서 필수입니다. 비어 있으면 컨테이너를 시작하지 않습니다.
  기존 볼륨은 환경변수를 바꿔도 DB 비밀번호가 바뀌지 않습니다. DB에 설정된 값과 맞추세요.
- 로컬 앱의 `DATABASE_URL`은 `127.0.0.1:5442`의 `reelforge` DB에 연결합니다.
  컨테이너 앱은 `db:5432`로 연결하고 `PGPASSWORD`에 같은 비밀번호를 전달합니다.
- 비밀번호 가입과 기존 계정 확인에는 [인증 메일 설정](#가입-인증과-시도-제한)이 필요합니다.
  **0012 적용 전에 메일을 준비하세요.** 기존 비밀번호 계정의 세션은 종료됩니다.

```bash
npm --prefix web ci
npm --prefix web run build
docker compose up -d --wait db
uv run python -m adapters.migrate
uv run python -m reelforge.server
```

- 브라우저에서 `http://localhost:8080/`을 열어 가입하거나 로그인합니다. `127.0.0.1`로 열면 구글 로그인이 되지 않습니다.
- `npm` 두 줄은 처음과 화면이 바뀌었을 때만 실행합니다. 하지 않아도 서버와 API는 켜지지만 화면은 404가 나옵니다. 서버를 켠 뒤에 처음 빌드했으면 서버를 다시 켭니다.
- DB가 꺼져 있어도 서버는 켜지지만 가입과 로그인은 503이 나옵니다.

## 첫 관리자 만들기
처음에는 승인해 줄 사람이 없어서 명령으로 정합니다. DB를 켜고 표를 만드는 방법은 [DB 표 만들기와 바꾸기](database.md)에 있습니다.

1. 관리자가 될 사람이 먼저 가입하고 로그인합니다. 비밀번호로 가입했으면 승인 대기 화면에 보이는 확인 코드를 적어 둡니다.
2. 가입한 이메일로 실행하고 코드를 입력합니다. 입력하는 코드는 터미널에 보이지 않습니다. 구글로 가입했으면 묻지 않습니다.

   ```bash
   uv run python -m adapters.users 이메일 --role ADMIN
   ```

## 가입 승인하기
관리자가 **팀원 관리** 화면에서 승인하면 `PUT /admin/users/{user_id}`를 호출합니다. 가입 메일 인증과 팀원 신원 확인은 별개입니다. 목록에서 `verified`가 `false`인 사람은 확인 코드가 있어야 승인됩니다.

1. 가입한 사람이 로그인하면 본인에게만 확인 코드가 보입니다.
2. 관리자가 원래 알던 연락처(Slack 등)로 물어 코드를 받습니다. **모르는 사람이 먼저 보낸 코드는 쓰지 않습니다.**
3. 받은 코드를 넣어 승인합니다. 한 번 확인하면 다시 묻지 않습니다.

구글로 가입한 사람은 구글이 이메일을 확인했으므로 코드가 없습니다. 누가 누구의 역할을 언제 바꿨는지는 `role_changes` 표에 남습니다.

비밀번호를 잊으면 관리자가 새로 정합니다. 그 계정의 로그인은 모두 끊깁니다.

```bash
uv run python -m adapters.users 이메일 --password
```

## 구글 로그인 설정
이메일 가입만 쓰면 하지 않아도 됩니다.

1. [Google Cloud Console](https://console.cloud.google.com/)의 사용자 인증 정보에서 OAuth 클라이언트 ID를 만듭니다. 유형은 **웹 애플리케이션**입니다. Drive에 쓰는 클라이언트와 따로 만듭니다.
2. 승인된 리디렉션 URI에 `http://localhost:8080/auth/google/callback`을 넣습니다. 8000은 MCP 서버가 기본으로 쓰는 포트라 로그인 앱은 8080으로 켭니다.
3. OAuth 동의 화면의 대상은 **외부**로 둡니다. 이메일만 요청하므로 테스트 상태여도 [테스트 사용자로 등록하지 않은 계정이 로그인할 수 있습니다](https://support.google.com/cloud/answer/15549945). 가입해도 관리자가 승인하기 전에는 쓸 수 없습니다.
4. `.env`에 값을 넣습니다. 비밀값은 커밋하거나 채팅에 올리지 않습니다.

| 이름 | 뜻 |
|---|---|
| `GOOGLE_LOGIN_CLIENT_ID` | 클라이언트 ID |
| `GOOGLE_LOGIN_CLIENT_SECRET` | 클라이언트 보안 비밀번호 |
| `GOOGLE_LOGIN_REDIRECT_URI` | 2번에서 넣은 주소와 글자까지 똑같이 |

`localhost`가 아닌 주소는 HTTPS여야 하고, IP 주소는 쓸 수 없습니다.

## API

| 주소 | 하는 일 | 결과 |
|---|---|---|
| `POST /auth/email-code` | `{"email": "..."}`로 가입 인증 메일 요청 | 204 |
| `POST /auth/signup` | `{"email": "...", "password": "...", "email_code": "..."}`로 가입. 코드 오류·만료 시 400. 비밀번호는 10~128자 | 204. 이미 있으면 409 |
| `POST /auth/login` | 이메일과 비밀번호로 로그인. 기존 미인증 계정은 `email_code` 추가 | 204와 쿠키. 자격 증명 오류 401, 메일 확인 필요 403 |
| `GET /auth/google` | 구글 로그인 화면으로 이동. 버튼에 이 주소를 연결합니다 | 끝나면 쿠키를 받고 `/`로 이동. 실패하면 쿠키 없이 `/?error=이유`로 이동하고 화면이 안내. 구글 연결, 설정, DB 오류도 같고 오류 종류는 서버 로그에 남습니다 |
| `POST /auth/logout` | 로그아웃 | 204 |
| `GET /auth/me` | 로그인한 사람 | `user_id`, `email`, `role`, `verify_code`. `role`이 `null`이면 승인 대기 |
| `GET /admin/users` | 가입한 사람 목록 (관리자) | `user_id`, `email`, `role`, `verified` |
| `PUT /admin/users/{user_id}` | `{"role": "USER", "code": "..."}`로 승인, `role`이 `null`이면 취소 (관리자) | 204. 코드가 없거나 틀리면 409. 자기 역할도 바꿀 수 없어 409 |

- 로그인은 12시간 동안 유지됩니다. 쿠키는 `https` 주소와 내 컴퓨터의 `localhost`에서만 유지됩니다.
- 이메일 하나에는 가입 방법이 하나입니다. 비밀번호로 가입한 이메일로 구글 로그인을 하면 비밀번호로 로그인하라고 안내합니다. 합치면 남의 이메일로 먼저 가입한 사람이 그 계정을 함께 쓰게 됩니다.

## 다른 API에 붙이기
새 API는 라우터로 만들어 [server.py](../src/reelforge/server.py)에 `app.include_router(...)` 한 줄로 붙입니다. API마다 필요한 권한을 적습니다.

```python
from adapters.users import User
from reelforge.auth import current_admin, current_user


@router.post("/videos/approve")
def approve(user: Annotated[User, Depends(current_user)]) -> ...:  # 팀원과 관리자
    ...  # reviewer_id=user.user_id, role=user.role


@router.post("/storyboards/select")
def select(admin_id: Annotated[str, Depends(current_admin)]) -> ...:  # 관리자만
    ...
```

- `reviewer_id`와 `role`은 이 값으로만 채웁니다. 요청 본문에서 받지 않습니다. `user_id`는 자동으로 만든 값이라 승인 기록에 이메일이 남지 않습니다.
- 로그인하지 않으면 401, 승인받지 않았거나 권한이 없으면 403이 나옵니다.
- 실행 시각 변경 API(`/admin/schedule`)에는 권한 검사가 이미 붙어 있습니다. API 자체는 아직 서버에 붙이지 않았습니다.

## 아직 없는 것
- 실행 시각 API와 자동 실행. 시작할 TIL 정제 작업이 생기면 `server.py`에 `app.include_router(schedule_router(정제 함수))`로 붙입니다. 먼저 붙이면 작업 없이도 그 회차를 실행한 것으로 기록해, 나중에 다시 실행되지 않습니다.
- `docker compose`로 서버 켜기. 지금은 위 명령으로 내 컴퓨터에서 켭니다.

## 가입 인증과 시도 제한

먼저 `uv run python -m adapters.migrate`로 DB에 0012을 적용합니다.
메일 서버의 `SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`을 서버 환경에 설정합니다.
`SMTP_PORT` 기본값은 465이며 연결 시작부터 TLS를 쓰는 SMTP 서버가 필요합니다.
설정이 없으면 가입 인증 메일을 보낼 수 없습니다. 비밀번호와 코드는 로그에 남기지 마세요.

가입 화면에서 이메일을 보내고 메일에 적힌 32자리 코드를 가입 요청의 `email_code`에 넣습니다.
코드는 10분 동안 한 번만 쓸 수 있고 재발송하면 이전 코드는 만료됩니다.
가입 후 관리자에게 전달하는 `verify_code`는 다른 코드입니다. 기존 비밀번호 계정은 관리자도 첫 로그인 때 메일을 확인해야 합니다. Google은 제공자가 이메일을 확인한 경우에만 로그인합니다.

첫 시도부터 10분간 이메일별로 메일 3회, 가입 5회, 로그인 10회까지 허용합니다.
IP별 한도는 각각 9회, 15회, 30회이며 Google 콜백은 IP별 30회입니다.
초과 시 429를 반환합니다. PostgreSQL에 주소와 IP를 해시로 저장해 서버 간에 공유합니다.
프록시 뒤에서는 신뢰하는 프록시에서만 실제 클라이언트 IP를 전달받도록 설정하세요.
API 문서 경로 `/docs`, `/redoc`, `/openapi.json`은 로컬에서도 닫혀 있습니다.

## 허용 주소와 공개 환경

`APP_ORIGIN` 기본값은 `http://localhost:8080`입니다. 공개 환경에서는 브라우저가 접속할 HTTPS 주소 하나를 지정합니다.
예를 들어 `https://app.example.org`를 사용하면 Google 리디렉션 주소도 같은 도메인의 `/auth/google/callback`으로 등록합니다.
서버는 로컬에서 실행하므로 앞단 프록시에서 HTTPS를 처리하고 원래 Host를 보존해야 합니다.
Host가 다르면 400, Origin 헤더가 있으면서 주소가 다르면 403입니다. 다른 사이트에서 보내는 쓰기 요청도 거부합니다.
Origin이 없는 직접 요청도 있어 보호 API에서는 세션과 역할 확인을 계속 적용합니다.

화면 삽입, 콘텐츠 유형 추측, 리퍼러 전송을 제한합니다. 인증·관리자 응답에는 캐시 금지를 적용하고
공개 HTTPS 설정에서는 HTTPS 재접속 정책을 보냅니다. Google 콜백의 상태값과 쿠키를 함께 확인합니다.

## 검증 범위

[서버 테스트](../tests/test_server.py)는 빌드한 화면과 정적 파일, 주소 거부, 보안 헤더 및 Google 리디렉션을 확인합니다.
[로그인 테스트](../tests/test_login.py)는 시험용 PostgreSQL로 코드 만료·재사용, 기존 계정의 접근 차단, 관리자 승인과 세션을 확인합니다.
실제 메일 수신과 Google 동의 화면, 공개 프록시의 주소 전달은 배포 환경에서 별도로 확인해야 합니다.
시도 횟수와 제한 시간은 이 브랜치의 구현값입니다. 운영 기준은 팀 확인이 필요합니다.
