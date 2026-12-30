# Buffer 연결

Buffer가 운영하는 MCP 서버를 통해 Instagram 게시를 예약하는 방법을 설명합니다. [연결 확인](#연결-확인)은 조회 권한을 확인하는 단계입니다. 실제 예약까지 검증했는지는 [기능별 확인 결과](#확인-결과-2026-12-24)를 보세요.

## 준비
`.env`에 값을 넣습니다.

| 이름 | 필수 | 뜻 |
|---|---|---|
| `BUFFER_API_KEY` | 예 | Buffer의 Settings → API에서 만든 키. 계정 전체에 접근하므로 공유하거나 커밋하지 않습니다. |
| `BUFFER_ORGANIZATION_ID` | 예 | 조직 ID |
| `BUFFER_CHANNEL_ID` | 예 | 게시할 Instagram 채널 ID |

키가 다른 곳으로 가지 않도록 서버 주소는 `https://mcp.buffer.com/mcp`로 코드에 고정했습니다.

## 연결 확인
```bash
uv run python -m adapters.buffer
```

채널과 게시물을 읽기만 합니다. 예약하거나 지우지 않습니다. 연결된 Instagram **비즈니스** 계정일 때만 통과하고, 응답에 값이 없거나 모르는 값이면 실패합니다.

## 확인 결과 (2026-12-24)

| 항목 | 결과 | 근거 |
|---|---|---|
| API 키로 MCP 연결 | 됨 | 실제 호출. 공식 문서에는 OAuth만 적혀 있어 바뀔 수 있습니다. |
| Instagram 계정 | 됨. 비즈니스 계정이고 연결된 상태 | `get_channel` 실제 호출 |
| 게시물 목록 조회 | 됨 | `list_posts` 실제 호출 |
| 예약 | 됨(2026-12-30). 46.6MB 영상을 `create_post`로 예약하고 Buffer 목록에 한 건만 생긴 것을 확인 | 실제 호출 |
| 예약 시각 변경 | 됨(2026-12-30). 같은 게시물 ID의 `dueAt`만 바뀜 | 실제 호출 |
| 예약한 게시물의 결과 조회 | 예약 상태는 됨(2026-12-30). `scheduled`가 오고 `sentAt`은 `null`. 게시된 뒤의 결과는 **미확인** | `get_post` 실제 호출 |
| 삭제 | 됨(2026-12-30). 지운 뒤 `get_post`는 404 `Post not found`를 돌려줌 | `delete_post` 실제 호출 |
| 실제 게시 시각 | **미확인**. 공식 API 문서의 `Post`에는 `sentAt`이 있지만 `get_post` 응답에도 오는지는 모름 | [Buffer API 문서](https://developers.buffer.com/reference.html) |

예약, 시각 변경, 삭제는 팀 확인을 받고 시험 영상 한 편으로 확인한 뒤 지웠습니다. 실제 게시는 계정에 공개로 올라가므로 팀 확인 후 시험합니다.

## 예약 화면을 정할 때 볼 것
- MCP로 예약, 조회, 삭제 도구가 모두 제공되므로 자체 화면을 만들 수 있을 것으로 보입니다. 위 미확인 항목을 시험한 뒤 정합니다.
- 지금 요금제는 예약을 한 번에 **10개**까지만 쌓아 둘 수 있습니다.
- `delete_post`는 Buffer에서만 지웁니다. **이미 Instagram에 올라간 게시물은 남습니다.**
- 영상은 먼저 Buffer에 올리고, 받은 ID를 예약에 넣습니다. 영상 한 개짜리 피드 게시물은 `reel`로 보내야 합니다.

## 코드에서 쓰기
`adapters.buffer.BufferPublisher`가 `ports.publisher.Publisher`를 채웁니다.

| 예외 | 뜻 | 할 일 |
|---|---|---|
| `RetryableError` | 예약 요청을 보내기 전에 실패 | 다시 불러도 됩니다. |
| `FatalError` | 영상이 승인할 때와 다르거나, 시각이나 설정이 잘못됨 | 고친 뒤 부릅니다. |
| `ManualRequiredError` | 이미 예약됐을 수 있음 | **다시 부르지 않습니다.** 사람이 Buffer에서 확인합니다. |

예약 응답을 받지 못하면 다시 보내지 않고 게시물 목록만 한 번 조회합니다. 이번에 올린 영상의 자산 ID까지 같은 예약만 내 예약으로 봅니다. 자산 ID를 확인할 수 없으면 `ManualRequiredError`를 냅니다. 문구, 채널, 시각의 승인 여부(`approval_digest`)는 부르는 쪽이 예약 직전에 확인합니다.

`result`는 요청한 것과 다른 게시물이 오면 `ManualRequiredError`를 냅니다. 게시된 뒤에는 실제 게시 시각(`published_at`)도 돌려줍니다. Buffer가 준 `sentAt`만 쓰고, 값이 없거나 읽을 수 없으면 `None`입니다. 이때도 상태는 `PUBLISHED`입니다. 예약 시각이나 조회한 시각으로 대신 채우지 않습니다.
