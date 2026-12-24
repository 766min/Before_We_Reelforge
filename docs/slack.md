# Slack 알림

우리 코드가 MCP 서버에 메시지를 넘기면, MCP 서버가 팀 Slack 채널로 보냅니다.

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
실제 팀 채널로 전송됩니다.

### 내 컴퓨터에서
터미널 하나에 서버를 켜 두고, 다른 터미널에서 보냅니다.

```bash
uv run python -m mcp_server.server
```
```bash
uv run python -c "from adapters.slack import SlackNotifier; SlackNotifier().send('테스트')"
```

### 도커에서
```bash
docker compose up -d --build mcp
docker compose run --rm --build app python -c "from adapters.slack import SlackNotifier; SlackNotifier().send('테스트')"
docker compose down
```

## 전송에 실패하면
`send`는 이유에 따라 다른 예외를 냅니다.

| 예외 | 언제 | 확인할 것 |
|---|---|---|
| `RetryableError` | MCP 서버나 Slack에 연결하지 못함, Slack의 429 응답 | MCP 서버가 켜져 있는지. 429면 잠시 뒤에 다시 보냅니다. |
| `ManualRequiredError` | 보낸 뒤 답을 받지 못함, Slack의 5xx 응답 | Slack 채널에 메시지가 왔는지. 자동으로 다시 보내지 않습니다. |
| `FatalError` | Slack의 다른 오류 응답, `SLACK_WEBHOOK_URL`이 비어 있음 | `.env`의 Webhook 주소 |

## 주의할 것
- MCP 서버에는 인증이 없습니다. `compose.yml`의 `mcp`에 `ports`를 추가하지 않습니다.
- `send`는 전송이 끝날 때까지 기다립니다. 비동기 코드에서는 `await asyncio.to_thread(notifier.send, text)`로 불러야 다른 작업이 멈추지 않습니다.
