# MCP 호출 실패 기록

Notion, Drive, Buffer, Slack MCP 호출이 실패하면 서버 로그에 경고 한 줄이 남습니다. 외부 서비스 장애인지, 요청이 거절된 것인지, 처리됐는지 모르는 것인지 가릴 때 봅니다. 코드는 [`mcp_log.py`](../src/adapters/mcp_log.py)입니다.

```text
MCP 호출 실패 {"service": "notion", "tool": "notion-fetch", "outcome": "temporary", "error": "ToolError", "code": "rate_limited", "status": 429, "run_id": "run-12", "elapsed_ms": 231, "retryable": true}
```

| 항목 | 뜻 |
|---|---|
| `service`, `tool` | 코드의 목록에 있는 이름만 적습니다. 그 밖은 `unknown`입니다. 연결하다 실패하면 `tool`이 `connect`이고, 연결한 뒤 어느 도구인지 모르는 오류가 나면 `unknown`입니다. |
| `outcome` | `temporary`(일시), `permanent`(영구), `unconfirmed`(처리됐는지 모름) |
| `retryable` | `outcome`이 `temporary`일 때만 `true`입니다. 실제 재시도 여부가 아니라 다시 해도 되는 오류인지를 뜻합니다. |
| `error` | 예외 종류 이름. 서버가 거절하면 `ToolError`, 응답을 읽지 못하면 `UnreadableAnswer`입니다. |
| `code` | 서버가 준 코드가 목록에 있으면 그대로, 목록에 없으면 `other`, 없으면 `null` |
| `status` | 서버가 준 HTTP 상태(400~599). 없으면 `null` |
| `run_id` | 실행을 연([`open_run`](../src/adapters/checkpoint.py)) 동안과 그 실행의 알림([`notify`](../src/common/notifications.py))을 보내는 동안의 실행 ID. 그 밖의 호출은 `null` |
| `elapsed_ms` | 호출(연결 실패는 연결)을 시작해 실패하기까지 걸린 시간. 시각은 로그 줄 앞에 있습니다. |

오류 문구, 요청 인자, 응답 본문, URL, 토큰은 남기지 않습니다. 새 MCP 도구를 부르면 `mcp_log.py`의 도구 목록에도 넣습니다. 새 오류 코드를 보려면 코드 목록에 더합니다.

## 남지 않는 것

- 호출은 성공했지만 응답 내용이 예상과 달라 어댑터가 멈춘 경우
- `python -m adapters.notion`, `python -m adapters.drive` 같은 연결 확인 명령의 실패. 결과를 화면에 바로 보여 줍니다.
- 지우려던 예약 게시물이 이미 없는지 다시 묻는 조회(`bookings._missing`)의 거절 응답. 연결이 끊기면 `tool`이 `unknown`인 줄이 남습니다.

로그를 쓰지 못하면 그 줄만 빠집니다. 기존의 예외 종류, 재시도, 대기 시간, 공유 검사는 그대로입니다. 이 기록은 Langfuse로 보내지 않습니다.
