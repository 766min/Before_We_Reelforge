# Slack 알림

실행기가 알림을 요청하면 MCP 서버가 팀 채널로 전송합니다. [알림 조건](#상황별-알림-보내기)과 [전송 실패 처리](#전송에-실패하면)를 구분해서 확인하세요. 실행 이력의 [NOTIFIED](database.md#실행-기록-보기)는 전송 시도를 뜻하며 수신을 보장하지 않습니다.

```text
우리 코드 (SlackNotifier) → MCP 서버 (send_slack_message) → Slack
```

## 준비
`.env`에 값을 넣습니다. Slack 전송에는 `SLACK_WEBHOOK_URL`만 있으면 됩니다.

| 이름 | 필수 | 뜻 |
|---|---|---|
| `SLACK_WEBHOOK_URL` | 예 | 메시지를 보낼 채널의 Incoming Webhook 주소. 비밀값이라 공유하거나 커밋하지 않습니다. |
| `MCP_HOST`, `MCP_PORT` | 아니요 | MCP 서버를 켤 주소. 비우면 `127.0.0.1:8000` |
| `MCP_SERVER_URL` | 아니요 | 우리 코드가 부를 MCP 서버 주소. 비우면 `http://127.0.0.1:8000/mcp` |

도커에서는 `compose.yml`이 `MCP_`로 시작하는 값을 대신 넣습니다. `mcp` 컨테이너에는 `.env` 전체가 아니라 `compose.yml`에 적은 값만 들어가므로, 도구가 새 값을 쓰면 거기에도 적습니다.

## 시험 메시지 보내기
실제 팀 채널로 전송됩니다. 서버에 처음 올리거나 Webhook 주소를 바꾸면 꼭 한 번 보내 채널에 오는지 확인합니다. 주소가 틀리면 어떤 알림도 가지 않고 로그에만 남습니다. 2026-12-29에 개발 PC에서 앱의 `SlackNotifier` → 로컬 MCP 서버 → 기존 Webhook으로 시험 문구 한 건을 보냈고, 팀 채널에 한 번만 온 것을 확인했습니다. 운영 서버에서 전체 그래프를 돌려 나가는 알림과 게시까지 이어지는 흐름은 아직 확인하지 않았습니다.

### 내 컴퓨터에서
터미널 하나에 서버를 켜 두고, 다른 터미널에서 보냅니다.

```bash
uv run python -m mcp_server.server
```
```bash
uv run python -c "from adapters.slack import SlackNotifier; SlackNotifier().send('테스트')"
```

### 도커에서
`docker compose` 명령은 `.env`에 [`POSTGRES_PASSWORD`](database.md#준비)와 `MCP_AUTH_TOKEN`이 모두 있어야 실행됩니다. 기존 `.env`에서 전환할 때도 `MCP_AUTH_TOKEN`에 임의의 공유 비밀값을 먼저 넣으세요.

```bash
docker compose up -d --build mcp
docker compose run --rm --build app python -c "from adapters.slack import SlackNotifier; SlackNotifier().send('테스트')"
docker compose down
```

## 상황별 알림 보내기
작업 결과를 알릴 때는 `send` 대신 `notify`를 부릅니다. 문구와 모양은 `src/common/notifications.py`에서 관리합니다.

```python
from adapters.slack import SlackNotifier
from common.notifications import Alert, notify

notify(
    SlackNotifier(),
    "run-12",
    Alert.CHECK_VIDEO,
    {"제목": "콘티 제목", "영상": "https://example.com/video"},
)
```

- 네 번째 값은 메시지에 보일 줄입니다. 넣은 순서대로 보이고, 넣지 않은 값은 나오지 않습니다.
- `예약`으로 넣은 값만 ⏰와 함께 눈에 띄게 보입니다. 예: `{"예약": "12월 25일 (금) 18:00"}`
- 링크는 팀원이 열 수 있는 `https://` 주소로 넣습니다. 서버 안의 파일 위치는 Slack에서 열리지 않습니다.
- MCP 서버나 Slack에 연결하지 못하거나 429 응답을 받으면 2초, 5초 뒤에 다시 보냅니다. 처음까지 합쳐 최대 3번입니다. Slack이 더 기다리라고 하면(`Retry-After`) 그만큼 기다리고, 60초를 넘으면 다시 보내지 않습니다. 초 단위 숫자가 아닌 값은 무시합니다.
- 그래도 실패하면 예외를 내지 않고 로그만 남깁니다. 본 작업은 계속됩니다.

실행을 돌리는 [`runs.py`](../src/reelforge/runs.py)가 아래 상황에서 `notify`를 부릅니다. 노드 안에서는 부르지 않습니다. 화면이나 명령에서 실행을 시작하고 이어 하는 코드는 아직 없어서, 지금 실제로 가는 알림은 없습니다.

표의 "넣을 값"은 공유해도 되는 자료일 때 넣을 수 있는 값입니다. 현재는 모두 [공유할 수 없는 자료](#공유할-수-없는-자료)로 보고 보냅니다.

| `Alert` | 언제 | 넣을 값 |
|---|---|---|
| `CHECK_TIL` | 정제하면서 빠진 내용이 의심되거나 판단하기 어려워 관리자가 확인해야 하거나, TIL끼리 결론이 다르거나 자료가 부족함 | 제목, 이유, TIL |
| `SELECT_STORYBOARD` | 최고점이 같은 콘티가 여러 개이거나, 관리자가 고치게 한 콘티가 떨어졌는데 통과한 다른 콘티가 있음. 그 콘티가 보류됐거나 평가 횟수를 넘은 재평가가 들어와도 보냄 | 후보 1, 후보 2, …. 보류나 횟수 초과면 이유도 |
| `CHECK_STORYBOARD` | 마스터 콘티도 통과하지 못함 | 제목, 이유 |
| `STORYBOARD_SELECTED` | 제작할 콘티가 자동으로 또는 사람의 선택으로 정해짐 | 제목, 콘티 |
| `CHECK_VIDEO` | 영상이 완성돼 사람의 승인이 필요함 | 제목, 영상 |
| `SCHEDULED` | Buffer에 예약된 것을 확인함 | 제목, 예약, 영상 |
| `REQUESTED` | 바로 올리기를 Buffer에 요청했고 게시는 확인 중임 | 제목, 게시 요청, 영상 |
| `PUBLISHED` | 게시에 성공함 | 제목, 릴스 |
| `PUBLISH_CANCELLED` | 예약한 게시가 취소됨 | 제목, 영상 |
| `PUBLISH_FAILED` | 게시 실패 | 제목, 이유, 영상 |
| `CHECK_POST` | 게시됐는지 확인되지 않음 | 제목, 영상 |
| `CHECK_RESULT` | 저장이나 정리가 됐는지 확인되지 않음 | 제목, 확인할 것 |
| `CHECK_RECORD` | 게시했지만 Notion에 기록됐는지 확인되지 않음 | 제목, 릴스 |
| `RECORD_FAILED` | 게시했지만 Notion에 기록하다가 오류가 남 | 제목, 릴스, 이유 |
| `FAILED` | 그 밖의 이유로 작업이 멈춤 | 제목, 이유. 이미 예약됐을 수 있으면 주의도 |

`Alert`마다 완성된 메시지를 [`test_notifications.py`](../tests/common/test_notifications.py)에서 모두 비교합니다. `Alert`를 더하면 그 시험의 `SAMPLES`에도 이벤트 이름(`Alert.__members__`)마다 넣어야 통과합니다. 기존 메시지를 재사용하는 새 이름도 마찬가지입니다.

### 아직 문구가 없는 알림
보내기로 정했지만 `Alert`에 없고, 보내는 코드도 없습니다.

| 언제 | 받는 사람 |
|---|---|
| 영상을 7일 동안 승인하지 않음 | 아직 정하지 않음 |
| 승인한 영상을 폐기한 지 7일이 지남 | 폐기를 결정한 관리자 |

게시 완료 영상 링크는 기존 Webhook 채널에 공지하기로 했습니다(민지 확인, 2026-12-29). [현재 전송 조건](#그래프가-멈췄을-때)을 따릅니다.

### 그래프가 멈췄을 때
아래 알림은 노드 안에서 부르지 않고, 그래프가 멈춘 뒤 `reelforge.graph`의 `run_status`를 보고 부릅니다. 고르는 규칙은 [`notices.py`](../src/reelforge/notices.py)에 있고, 표를 바꾸면 이 코드와 `tests/test_notices.py`도 함께 바꿉니다. 사람을 기다리는 노드(`interrupt`)는 답을 받으면 처음부터 다시 실행돼서, 안에서 부르면 알림이 두 번 갑니다. 잘못된 답 때문에 다시 묻는 경우(`error`가 있음)에도 또 보내지 않습니다.

| 멈춘 상태 | `Alert` |
|---|---|
| `PENDING_SELECT` | `SELECT_STORYBOARD`. 마스터 콘티도 통과하지 못했으면(`override`가 참) `CHECK_STORYBOARD`. `reason`이 `EDIT_ON_HOLD`(고친 콘티 보류)나 `OVER_LIMIT`(평가 횟수 초과)이면 고를 콘티가 없을 수 있으니 `이유`를 꼭 넣습니다 |
| `PENDING_APPROVAL` | `CHECK_VIDEO` |
| `SCHEDULED` | `SCHEDULED`. 바로 올리기면 `REQUESTED`. 예약 상태를 다시 조회할 때마다 이 상태로 멈추니 처음 한 번만 보냅니다 |
| `PUBLISHED` | `PUBLISHED` |
| `HELD`이고 `production`이 `BLOCK` | `FAILED` |
| 그 밖의 `HELD` | `CHECK_TIL` |
| `F01`에서 오류가 남 | `RECORD_FAILED`. 게시는 끝났으니 다시 올리지 말라고 알립니다 |
| 다른 노드에서 오류가 남 | `FAILED`. 이미 예약됐을 수 있으면 `주의`를 꼭 넣습니다 |
| `MANUAL_REQUIRED`이고 `CONFIRM`에서 기다림 | `CHECK_RESULT`. `F01`이면 `CHECK_RECORD` |
| `MANUAL_REQUIRED`이고 `publication`이 `UNKNOWN`이거나, 승인했는데(`approval_digest`가 있음) `publication`이 없음 | `CHECK_POST` |
| `MANUAL_REQUIRED`나 `COMPENSATED`이고 `publication`이 `CANCELLED` | `PUBLISH_CANCELLED` |
| `MANUAL_REQUIRED`나 `COMPENSATED`이고 `publication`이 `FAILED` | `PUBLISH_FAILED` |
| 그 밖의 `MANUAL_REQUIRED`, `FAILED` | `FAILED` |

위에서부터 먼저 맞는 것을 보내고, 표에 없는 상태에서는 보내지 않습니다. 게시 시간(`publish_at`)은 승인할 때 정해지고 예약은 그 뒤에 하므로, 그 값만 보고 `SCHEDULED`를 보내지 않습니다.

`PUBLISH_CANCELLED`([#300](https://github.com/766min/Before_We_Reelforge/pull/300))는 자동 테스트만 있고, 실제 Buffer에서 취소한 예약을 감지해 Slack에 알림이 가는 것은 아직 확인하지 않았습니다.

`STORYBOARD_SELECTED`만 멈춘 뒤가 아니라 음성 제작(`M01`)을 시작할 때 보냅니다. 영상만 다시 만들 때는 콘티가 같으니 또 보내지 않습니다.

`주의`에는 "Buffer 예약과 인스타그램을 확인하기 전에 다시 올리지 마세요"라고 적습니다. 실패한 줄 알고 직접 올리면 같은 영상이 두 번 게시될 수 있습니다. 게시를 확인하는 `V01`과 `X01`에서 난 오류에는 모두 넣습니다. 예약하는 `B01`에서는 `RetryableError`와 `FatalError`면 예약되지 않은 것이라 넣지 않고, 그 밖의 오류면 넣습니다.

게시 완료 알림은 같은 체크포인트에서 한 번입니다. Buffer의 sent와 externalLink로는 현재 계정의 공개 여부와 원문 공유 철회를 확인할 수 없습니다. 예약할 때의 승인과 TIL 채택 기록만으로는 공개를 판단할 수 없어 기존 채널에 게시 완료 문구만 보내고 주소는 생략합니다. 주소가 없으면 링크 확인 필요라고 표시합니다.

서버는 `graph_app_from_env`에서 `PublicationSharing`을 실행 그래프와 함께 전달합니다. 최초 발송과 재시도마다 같은 실행·승인·Buffer 게시물·채널·릴스 주소에 대해 현재 공개 여부를 확인할 수 있어야 합니다. 공개 조회가 연결되면 `_reviewed`로 승인 영상과 검수 이력을 대조하고 `videos.publication`으로 게시 기록을 확인합니다. 공개 조회가 같은 게시물을 반환한 뒤 `TilReader`와 `confirm_current_til_sharing`으로 채택본과 모든 원문의 최신 공유 결정을 다시 확인합니다. 조회 실패나 철회 시 상세를 생략합니다.

현재 `Publisher.result`의 `PostResult`에는 Instagram 계정과 릴스의 현재 공개 범위가 없습니다. 따라서 운영 서버는 공개 조회를 비워 두고 알림용 Drive·DB 추가 조회도 생략합니다. 공개 조회 담당자가 같은 게시물과 채널의 현재 공개 여부를 확인할 수 있는 읽기 전용 함수를 제공해야 합니다. Slack 채널에 공개하도록 검토한 제목도 별도 근거가 필요합니다. 영상 설명이나 원문에서 제목을 추출하지 않습니다.

`CHECK_RESULT`는 `확인할 것`이 없으면 무엇을 봐야 하는지 알 수 없으니 꼭 넣습니다.

| 결과를 모르는 노드 | 확인할 것 |
|---|---|
| `S01` | Drive에 영상이 저장됐는지 |
| `S02` | 노션에 발행 카드가 만들어졌는지 |
| `C01` | 이번에 만든 파일이 지워졌는지 |

### 같은 알림을 두 번 보내지 않기
`notify`는 보냈는지 기억하지 않고, 결과도 돌려주지 않습니다. 그래서 `runs.py`가 보내기 직전에 `execution_events` 표에 `NOTIFIED`를 적고, 이미 적힌 알림이면 보내지 않습니다. 사람에게 묻는 알림은 질문마다, 실패 알림은 멈춘 곳과 오류 종류마다, 예약 알림은 실행마다 한 번입니다. 적은 뒤 전송에 실패하거나 프로그램이 꺼지면 그 알림은 다시 가지 않습니다. 이 기록만으로는 실제로 갔는지 알 수 없습니다. DB에 `NOTIFIED`를 적지 못하면 알림을 보내지 않고, 제작과 게시는 계속합니다. 전송 결과까지 남기려면 그때 `notify`가 성공, 안 감, 모름을 돌려주도록 바꿉니다.

### 공유할 수 없는 자료
아래 중 하나라도 해당하면 제목, 이유, 링크를 넣지 않습니다.

- 원문의 `sharing`이 `ALLOWED`가 아님
- TIL의 `release`가 `CLEAR`가 아님
- 콘티의 `release`가 `BLOCK`임
- 콘티의 `release`가 `UNKNOWN`이고, 그 제목이나 링크를 Slack에 공유해도 되는지 확인하지 않음

이때는 실행 ID와 `확인할 것`처럼 정해진 문구만 보냅니다. 예: `notify(SlackNotifier(), "run-12", Alert.CHECK_TIL)`

정해진 안내 문구와 실행 ID, 단계, 예약 시각만 사용합니다. 릴스 주소와 예외 본문은 제외합니다.

### 가려지는 값
`notify`와 `send` 모두 키, 토큰, 이메일, 휴대폰 번호를 `***`로 바꿔 보냅니다. 번호는 `010-0000-0000`처럼 `01`로 시작하는 것과 `+82 10-0000-0000`만 가리고, 일반 전화나 다른 나라 번호는 가리지 않습니다. 사람 이름이나 글의 내용은 가려지지 않고, 처음 보는 모양의 비밀값도 놓칠 수 있습니다. TIL 원문이나 예외 전체를 넣지 않고, `이유`는 짧게 직접 적습니다.

## 전송에 실패하면
`send`는 이유에 따라 다른 예외를 냅니다. `notify`는 `RetryableError`일 때만 다시 보내고, 끝내 실패하면 `알림 전송 실패`와 함께 실행 ID, 알림 종류, 예외 클래스 이름만 로그에 남깁니다. 예외 메시지에 포함될 수 있는 응답 본문과 인증 정보는 기록하지 않습니다.

| 예외 | 언제 | 확인할 것 |
|---|---|---|
| `RetryableError` | MCP 서버나 Slack에 연결하지 못함, Slack의 429 응답 | MCP 서버가 켜져 있는지. 429면 예외의 `retry_after`초 뒤에 다시 보냅니다. 0이면 Slack이 시간을 알려 주지 않은 것입니다. |
| `ManualRequiredError` | 보낸 뒤 답을 받지 못함, Slack의 5xx 응답 | Slack 채널에 메시지가 왔는지. 두 번 갈 수 있어 자동으로 다시 보내지 않습니다. |
| `FatalError` | Slack의 다른 오류 응답, `SLACK_WEBHOOK_URL`이 비어 있음 | `.env`의 Webhook 주소 |

## 주의할 것
- MCP 서버에는 인증이 없습니다. `compose.yml`의 `mcp`에 `ports`를 추가하지 않습니다.
- `send`와 `notify`는 전송이 끝날 때까지 기다립니다. 다시 보내는 `notify`는 1분 가까이, Slack이 더 기다리라고 하면 3분 가까이 걸릴 수 있습니다. 비동기 코드에서는 `await asyncio.to_thread(notify, ...)`로 불러야 다른 작업이 멈추지 않습니다.
