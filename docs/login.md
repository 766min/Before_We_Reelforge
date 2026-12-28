# 회원가입, 로그인과 권한

이메일과 비밀번호, 또는 구글 계정으로 가입합니다. 가입 후 로그인해도 관리자가 역할을 부여하기 전까지는 영상 승인 등 보호된 기능을 사용할 수 없습니다.

- 승인 대기 중이라면 [가입 승인 절차](#가입-승인하기)를 확인하세요. [내 계정 조회](#api)에서 `role`이 `null`이면 승인 대기 상태입니다.
- 보호된 API에서 401이 나오면 로그인 상태를, 403이 나오면 승인 여부와 [필요한 역할](#다른-api에-붙이기)을 확인하세요.

| 역할 | 뜻 | 할 수 있는 일 |
|---|---|---|
| 없음 | 승인 대기 | 로그인과 내 정보 확인만 |
| `USER` | 팀원 | 팀원 기능 |
| `ADMIN` | 팀장 | 팀원 기능, 관리자 기능, 가입 승인 |

## 이름(별명)
TIL 정제본의 작성자(`contributors`)에 쓸 이름입니다. `users.name`에 저장하고, 실명이 아니어도 됩니다.

- 가입할 때는 받지 않습니다. 관리자가 승인한 뒤 처음 들어오면 화면이 묻고, 저장해야 다음 화면으로 넘어갑니다. 승인 전에 받으면 모르는 사람이 팀원의 이름을 먼저 차지할 수 있기 때문입니다.
- 한 번 정하면 바꿀 수 없고, 승인을 취소해도 이름은 남습니다. 비운 이름을 다른 사람이 쓰면 전에 만든 정제본의 작성자와 구분할 수 없기 때문입니다.
- 2~20자이고, 앞뒤 빈칸은 지우고 이어진 빈칸은 하나로 줄입니다. 줄바꿈 말고 다른 보이지 않는 문자는 받지 않습니다.
- 다른 사람과 같은 이름은 쓸 수 없습니다. 대소문자만 달라도 같은 이름으로 봅니다. `contributors`가 같은 이름을 하나로 합쳐서, 겹치면 두 사람이 한 명으로 보이기 때문입니다. DB도 막습니다.

## 서버 켜기
[화면](screens.md)과 로그인, 가입 승인 API를 [server.py](../src/reelforge/server.py)로 켭니다. 화면을 만들 때는 [Node.js](https://nodejs.org/) 20.9 이상이 필요합니다. 끌 때는 Ctrl+C를 누릅니다.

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
관리자로 로그인하면 보이는 **팀원 관리** 화면에서 승인합니다. 비밀번호로 가입할 때는 이메일 주인인지 확인하지 않아서, 남의 이메일로 가입했을 수 있습니다. 그래서 그런 사람은 목록에 확인 코드 칸이 있고, 맞는 코드를 넣어야 승인됩니다.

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
| `POST /auth/signup` | `{"email": "...", "password": "..."}`로 가입. 비밀번호는 10~128자 | 204. 이미 있으면 409 |
| `POST /auth/login` | 같은 형식으로 로그인 | 204와 쿠키. 틀리면 401 |
| `GET /auth/google` | 구글 로그인 화면으로 이동. 버튼에 이 주소를 연결합니다 | 끝나면 쿠키를 받고 `/`로 이동. 실패하면 쿠키 없이 `/?error=이유`로 이동하고 화면이 안내. 구글 연결, 설정, DB 오류도 같고 오류 종류는 서버 로그에 남습니다 |
| `POST /auth/logout` | 로그아웃 | 204 |
| `GET /auth/me` | 로그인한 사람 | `user_id`, `email`, `role`, `verify_code`, `name`. `role`이 `null`이면 승인 대기, 승인됐는데 `name`이 `null`이면 이름을 물어야 함 |
| `PUT /auth/me/name` | `{"name": "..."}`으로 내 [이름](#이름별명)을 한 번 저장 | 204. 승인 전이면 403, 쓸 수 없는 이름이면 422, 다른 사람이 쓰거나 이미 다른 이름을 정했으면 409 |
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
- 이름을 TIL 정제본의 `contributors`에 넣는 연결. 업로드한 원문을 정제 작업에 넘기는 코드를 만들 때 붙입니다.
- 잘못 정한 이름을 고치는 기능.
- 실행 시각 API와 자동 실행. 시작할 TIL 정제 작업이 생기면 `server.py`에 `app.include_router(schedule_router(정제 함수))`로 붙입니다. 먼저 붙이면 작업 없이도 그 회차를 실행한 것으로 기록해, 나중에 다시 실행되지 않습니다.
- 영상 확인 API. 만들었지만 실제 그래프가 생겨야 서버에 붙입니다([설명](screens.md#영상-확인-api)).
- `docker compose`로 서버 켜기. 지금은 위 명령으로 내 컴퓨터에서 켭니다. Docker 이미지에는 화면 파일도 아직 없습니다.
- 가입과 로그인을 너무 많이 시도할 때 막는 기능, 이메일 주인인지 확인하는 메일. 인터넷에 공개하기 전에 추가합니다.
