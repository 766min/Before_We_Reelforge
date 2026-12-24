# Notion 연결

Notion이 운영하는 MCP 서버로 콘티와 영상의 상태를 관리합니다.

## 준비
`.env`에 값을 넣습니다.

| 이름 | 필수 | 뜻 |
|---|---|---|
| `NOTION_DOCUMENTS_DATA_SOURCE_ID` | 예 | TIL 원본과 정제본 |
| `NOTION_PERSONAS_DATA_SOURCE_ID` | 예 | 페르소나 |
| `NOTION_STORYBOARDS_DATA_SOURCE_ID` | 예 | 콘티 |
| `NOTION_PUBLICATIONS_DATA_SOURCE_ID` | 예 | 영상과 게시 |
| `NOTION_TOKEN_DIR` | 아니요 | 로그인하면 토큰이 저장되는 폴더. 비우면 `secrets/notion`. 커밋되지 않으며 서로 복사하지 않습니다. |
| `NOTION_MCP_URL` | 아니요 | 비우면 `https://mcp.notion.com/mcp` |

- 요금제와 관계없이 쓸 수 있도록 각자 Notion 계정으로 로그인(OAuth)합니다. 그 계정이 네 DB를 볼 수 있어야 하고, 게스트 계정은 연결할 수 없습니다.
- 일반 API용 통합(integration) 토큰으로는 이 서버에 연결되지 않습니다.
- 데이터 소스 ID는 데이터베이스 ID나 보기(view) ID와 다릅니다.

## 연결 확인
```bash
uv run python -m adapters.notion
```

처음에는 브라우저가 열리고, 그다음부터는 저장한 토큰을 씁니다. 네 DB를 읽기만 하고 행이나 컬럼을 바꾸지 않습니다.

다른 코드에서 `connect()`를 부르면 브라우저를 열지 않습니다. 로그인이 풀렸으면 위 명령을 다시 실행합니다.

## 컬럼
이름과 형식은 [데이터 저장 구조 3절](architecture/data-storage-schema.md#3-notion-db-관계)을 따릅니다.

2026-12-24에 아래와 같이 등록했습니다. 모든 DB의 제목 컬럼 이름도 문서에 맞췄습니다.

| DB | 등록한 컬럼 수 | 보류 |
|---|---|---|
| Documents | 17 | `Source Revision` 컬럼. 추가 여부를 BEF-34에서 정합니다. |
| Personas | 12 | 없음 |
| Storyboards | 24 | `Verdict`의 `REJECT`, `INVALID` 선택지. BEF-34에서 정합니다. |
| Publications | 30 | 화면의 "재처리"를 나타낼 상태값. 정해지지 않았습니다. |

`Category`, `Keywords`, `Channel`은 값 목록이 정해지지 않아 선택지 없이 만들었습니다.
