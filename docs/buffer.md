# Buffer 연결

Buffer가 운영하는 MCP 서버로 Instagram에 예약 게시합니다.

## 준비
`.env`에 값을 넣습니다.

| 이름 | 필수 | 뜻 |
|---|---|---|
| `BUFFER_API_KEY` | 예 | Buffer의 Settings → API에서 만든 키. 계정 전체에 접근하므로 공유하거나 커밋하지 않습니다. |
| `BUFFER_ORGANIZATION_ID` | 예 | 조직 ID |
| `BUFFER_CHANNEL_ID` | 예 | 게시할 Instagram 채널 ID |
| `BUFFER_MCP_URL` | 아니요 | 비우면 `https://mcp.buffer.com/mcp` |

## 연결 확인
```bash
uv run python -m adapters.buffer
```

채널과 게시물을 읽기만 합니다. 예약하거나 지우지 않습니다.

## 확인 결과 (2026-12-24)

| 항목 | 결과 | 근거 |
|---|---|---|
| API 키로 MCP 연결 | 됨 | 실제 호출. 공식 문서에는 OAuth만 적혀 있어 바뀔 수 있습니다. |
| Instagram 계정 | 됨. 비즈니스 계정이고 연결된 상태 | `get_channel` 실제 호출 |
| 게시물 목록 조회 | 됨 | `list_posts` 실제 호출 |
| 예약 | **미확인**. `create_post` 도구는 있음 | 도구 목록 |
| 예약한 게시물의 결과 조회 | **미확인**. `get_post` 도구는 있음 | 도구 목록 |
| 삭제 | **미확인**. `delete_post` 도구는 있음 | 도구 목록 |

예약, 결과 조회, 삭제는 실제 계정에 게시물을 만들어야 확인할 수 있어 팀 확인 후 시험합니다.

## 예약 화면을 정할 때 볼 것
- MCP로 예약, 조회, 삭제 도구가 모두 제공되므로 자체 화면을 만들 수 있을 것으로 보입니다. 위 미확인 항목을 시험한 뒤 정합니다.
- 지금 요금제는 예약을 한 번에 **10개**까지만 쌓아 둘 수 있습니다.
- `delete_post`는 Buffer에서만 지웁니다. **이미 Instagram에 올라간 게시물은 남습니다.**
- 영상은 먼저 Buffer에 올리고, 받은 ID를 예약에 넣습니다. 영상 한 개짜리 피드 게시물은 `reel`로 보내야 합니다.
