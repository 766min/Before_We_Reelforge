# 로그인과 권한

팀원 화면과 관리자 화면에서 누가 요청했는지 서버가 확인합니다. 회원가입은 없고, 아래 명령으로 만든 계정만 로그인할 수 있습니다.

## 계정 만들기
1. DB를 켜고 표를 만듭니다. 방법은 [DB 표 만들기와 바꾸기](database.md)에 있습니다.
2. 아이디와 역할을 적어 실행합니다. 역할은 `USER`(팀원) 또는 `ADMIN`(팀장)입니다.

   ```bash
   uv run python -m adapters.users minji USER
   ```

3. 비밀번호를 두 번 입력합니다. 10~128자이고, 입력하는 동안 화면에 보이지 않습니다.

아이디는 영어 소문자, 숫자, `-`, `_`로 2~30자입니다. 승인 기록에 이 아이디가 남으니 사람마다 하나씩 만들고 같이 쓰지 않습니다.

비밀번호를 잊었거나 역할을 바꾸려면 같은 아이디로 명령을 다시 실행합니다. 그 계정의 로그인은 모두 끊깁니다.

## API

| 주소 | 하는 일 | 결과 |
|---|---|---|
| `POST /auth/login` | `{"user_id": "...", "password": "..."}`로 로그인 | 204와 쿠키. 틀리면 401 |
| `POST /auth/logout` | 로그아웃 | 204 |
| `GET /auth/me` | 로그인한 사람 확인 | `{"user_id": "...", "role": "USER"}`. 로그인하지 않았으면 401 |

로그인은 12시간 동안 유지됩니다. 쿠키는 `https` 주소와 내 컴퓨터의 `localhost`에서만 유지됩니다. 서버를 다른 주소로 열려면 HTTPS가 필요합니다.

## 다른 API에 붙이기
앱을 만들 때 `app.include_router(auth.router)`를 한 번 부릅니다. 그다음 API마다 필요한 권한을 적습니다.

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

- `reviewer_id`와 `role`은 이 값으로만 채웁니다. 요청 본문에서 받지 않습니다.
- 로그인하지 않으면 401, 관리자가 아니면 403이 나옵니다.
- 실행 시각 변경 API(`/admin/schedule`)에는 이미 붙어 있습니다.

## 아직 없는 것
- 로그인 화면과 실제 앱. 화면(#45, #46)과 앱을 연결하는 작업에서 붙입니다.
- 비밀번호를 여러 번 틀렸을 때 막는 기능. 인터넷에 공개하기 전에 추가합니다.
