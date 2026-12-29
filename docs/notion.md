# Notion 연결

Notion이 운영하는 MCP 서버로 콘티와 영상의 상태를 관리합니다. 처음 연결할 때는 [접속 확인](#연결-확인)과 [컬럼 대조](#컬럼)를 순서대로 진행하세요. [아직 확인하지 않은 항목](#아직-확인하지-않은-것)은 별도로 표시했습니다.

## 준비
`.env`에 값을 넣습니다.

| 이름 | 필수 | 뜻 |
|---|---|---|
| `NOTION_DOCUMENTS_DATA_SOURCE_ID` | 예 | TIL 원본과 정제본 |
| `NOTION_PERSONAS_DATA_SOURCE_ID` | 예 | 페르소나 |
| `NOTION_STORYBOARDS_DATA_SOURCE_ID` | 예 | 콘티 |
| `NOTION_PUBLICATIONS_DATA_SOURCE_ID` | 예 | 영상과 게시 |
| `NOTION_MCP_MODE` | 아니요 | 비우거나 `oauth`면 Notion 공식 OAuth MCP 서버, `local`이면 우리 MCP 서버(`MCP_SERVER_URL`)를 씁니다. |
| `NOTION_LOCAL_MCP_URL` | 아니요 | `NOTION_MCP_MODE=local`일 때 쓸 별도 MCP 주소. 비우면 `MCP_SERVER_URL`(`http://127.0.0.1:8000/mcp`)을 씁니다. |
| `NOTION_MCP_TOKEN` | 조건부 | `NOTION_MCP_MODE=local`일 때 우리 MCP 서버가 Notion REST API(`2025-09-03`)에 보내는 통합(integration) 토큰(`ntn_...`). 커밋하지 않습니다. |
| `NOTION_TOKEN_DIR` | 아니요 | `oauth` 모드에서 로그인 토큰이 저장되는 폴더. 비우면 `secrets/notion`. 커밋되지 않으며 서로 복사하지 않습니다. |

### 기본 모드(`oauth`, Notion 공식 MCP 서버)
- 로그인 토큰이 다른 곳으로 가지 않도록 서버 주소는 `https://mcp.notion.com/mcp`로 코드에 고정했습니다.
- 요금제와 관계없이 쓸 수 있도록 각자 Notion 계정으로 로그인(OAuth)합니다. 그 계정이 네 DB를 볼 수 있어야 하고, 게스트 계정은 연결할 수 없습니다.
- 일반 API용 통합(integration) 토큰으로는 `https://mcp.notion.com/mcp`에 연결되지 않습니다.
- 데이터 소스 ID는 데이터베이스 ID나 보기(view) ID와 다릅니다.

### 자체 로컬 MCP 모드(`NOTION_MCP_MODE=local`)
게스트 계정이 있거나 통합 토큰으로 연결할 때는 우리 MCP 서버(`src/mcp_server/server.py`)의 Notion 도구를 씁니다.
- 워크스페이스 소유자(또는 멤버)가 Notion 내부 통합(Internal Integration)을 만들어 **네 DB(`Documents`, `Personas`, `Storyboards`, `Publications`)에만** 필요한 읽기·쓰기 권한으로 연결(Connections)한 뒤 발급한 `NOTION_MCP_TOKEN`을 각자 `.env`에 넣습니다.
- 우리 MCP 서버는 `.env`에 등록된 네 `NOTION_*_DATA_SOURCE_ID` 범위 밖의 데이터 소스·페이지 조회와 수정을 거절합니다.
- 터미널에서 `uv run python -m mcp_server.server`를 먼저 띄운 뒤 앱이나 `uv run python -m adapters.notion`을 실행합니다.
- `MCP_AUTH_TOKEN`을 설정하면 MCP 서버가 Bearer 토큰이 일치하는 요청만 허용합니다. Docker Compose나 `0.0.0.0`처럼 루프백 외 주소로 MCP 서버를 열 때는 `MCP_AUTH_TOKEN`이 필수이며, `mcp` 컨테이너는 필요한 Notion·Slack 값만 전달받습니다.
- 이 모드에서는 브라우저 OAuth 로그인을 하지 않으며, 수정 결과는 실제 Notion DB에 반영되어 팀원 모두에게 보입니다. (단, 작성자 표시는 개인 계정이 아닌 통합 봇으로 남습니다.)

## 연결 확인
```bash
uv run python -m adapters.notion
```

처음에는 브라우저가 열리고, 그다음부터는 저장한 토큰을 씁니다. 네 DB를 읽기만 하고 행이나 컬럼을 바꾸지 않습니다.

다른 코드에서 `connect()`를 부르면 브라우저를 열지 않습니다. 로그인이 풀렸으면 위 명령을 다시 실행합니다.

갱신 토큰은 쓸 때마다 바뀌고, 이미 바뀐 토큰을 다시 보내면 Notion이 [로그인을 끊을 수 있습니다](https://developers.notion.com/guides/mcp/build-mcp-client). 그래서 `NotionRecords`의 호출은 연결부터 닫기까지 한 번에 하나씩 하고, 나머지는 순서를 기다립니다.

- 기다리는 시간에는 제한이 없습니다. 앞 호출의 응답이 늦으면 몇 분을 기다릴 수도 있습니다.
- 기다리는 사이에 작업을 맡은 시간(10분)이 지날 수 있습니다. 그래서 `save_once.create_row`는 행을 만들기 직전에 아직 맡고 있는지 다시 확인하고, 맡은 시간을 그때부터 10분으로 다시 잡습니다. 이미 지났거나 다른 쪽이 이어받았으면 만들지 않고 `RetryableError`를 냅니다.
- **프로세스 하나 안에서만 막습니다.** 앱을 여러 개 띄우거나, 앱이 Notion을 쓰는 동안 같은 토큰 폴더로 위 명령을 실행하지 않습니다.

토큰 폴더는 본인 전용으로 만듭니다. 이미 있는 폴더를 다른 사용자도 쓸 수 있으면 멈추므로, `NOTION_TOKEN_DIR`을 아직 없는 폴더로 바꿉니다.

## 컬럼
이름과 형식은 [데이터 저장 구조 3절](architecture/data-storage-schema.md#3-notion-db-관계)을 따릅니다.

2026-12-24에 네 DB에 등록했습니다. 연결 확인 명령이 아래 표와 실제 DB의 컬럼 이름, 형식, 선택지, 연결 대상을 비교하고, 다르면 그 컬럼 이름을 알려 줍니다. 표에 없는 컬럼을 더 만든 것은 오류로 보지 않습니다.

> **팀 승인 전입니다.** 승인되면 이 줄을 승인 기록 링크로 바꿉니다.

### Documents (17개)

| 형식 | 컬럼 | 선택지 또는 연결 대상 |
|---|---|---|
| title | `Title` |  |
| text | `Document ID`, `Drive File ID`, `Content Hash`, `Review Reason` |  |
| number | `Version` |  |
| url | `Drive URL` |  |
| person | `Author` |  |
| created_time | `Created At` |  |
| last_edited_time | `Updated At` |  |
| select | `Type` | `RAW`, `NORMALIZED` |
| select | `Category` | 미정 |
| multi_select | `Keywords` | 미정 |
| select | `Review Status` | `READY`, `REJECT`, `HOLD`, `SKIP` |
| select | `Version Status` | `DRAFT`, `ACTIVE`, `SUPERSEDED` |
| relation | `Source Documents`, `Previous Version` | → Documents |

### Personas (12개)

| 형식 | 컬럼 | 선택지 또는 연결 대상 |
|---|---|---|
| title | `Name` |  |
| text | `Persona ID`, `Drive File ID`, `Content Hash`, `Voice ID` |  |
| number | `Version` |  |
| url | `Drive URL` |  |
| person | `Owner` |  |
| created_time | `Created At` |  |
| select | `Role` | `COMMON`, `INDIVIDUAL` |
| select | `Status` | `DRAFT`, `ACTIVE`, `SUPERSEDED` |
| relation | `Previous Version` | → Personas |

### Storyboards (24개)

| 형식 | 컬럼 | 선택지 또는 연결 대상 |
|---|---|---|
| title | `Title` |  |
| text | `Candidate ID`, `Run ID`, `Drive File ID`, `Content Hash`, `Template Version`, `Prompt Version`, `Rubric Version`, `Evaluation Reason`, `Langfuse Trace ID`, `Review Comment` |  |
| number | `Version`, `Evaluation Score` |  |
| url | `Drive URL`, `Langfuse URL` |  |
| person | `Reviewer` |  |
| date | `Reviewed At` |  |
| created_time | `Created At` |  |
| select | `Mode` | `pilot` |
| select | `Verdict` | `PASS`, `REVISE`, `EXCLUDE`, `HOLD` |
| select | `Selection Status` | `PENDING`, `SELECTED`, `NOT_SELECTED`, `REJECTED` |
| select | `Sync Status` | `PENDING`, `PROCESSING`, `SYNCED`, `FAILED`, `UNKNOWN` |
| relation | `Source TIL` | → Documents |
| relation | `Persona` | → Personas |

### Publications (30개)

| 형식 | 컬럼 | 선택지 또는 연결 대상 |
|---|---|---|
| title | `Title` |  |
| text | `Publication ID`, `Run ID`, `Video ID`, `Drive File ID`, `Drive Folder ID`, `Video Hash`, `Review Comment`, `Caption`, `Buffer Channel ID`, `Buffer Asset ID`, `Buffer Post ID`, `Error Summary` |  |
| number | `Video Version` |  |
| url | `Video URL`, `Instagram URL` |  |
| person | `Reviewed By` |  |
| date | `Scheduled At`, `Reviewed At`, `Synced At`, `Retain Until`, `Published At` |  |
| created_time | `Created At` |  |
| select | `Review Decision` | `PENDING`, `APPROVED`, `REJECTED` |
| select | `Channel` | 미정 |
| select | `Sync Status` | `PENDING`, `PROCESSING`, `SYNCED`, `FAILED`, `UNKNOWN` |
| select | `Storage Status` | `PENDING`, `APPROVED`, `REJECTED`, `TRASHED`, `UNKNOWN` |
| status | `Publish Status` | `NOT_STARTED`, `READY_TO_SCHEDULE`, `SCHEDULED`, `PUBLISHED`, `CANCELLED`, `FAILED`, `UNKNOWN` |
| relation | `Storyboard` | → Storyboards |
| relation | `Previous Version` | → Publications |

### 아직 정하지 않은 것
- Documents의 `Source Revision` 컬럼: [공통 스키마 5절](schema.md#5-v11-93절-검토-답변)에 제안으로 남아 있습니다. 지금은 없습니다.
- `Category`, `Keywords`, `Channel`의 값 목록: 선택지 없이 만들었고, 연결 확인도 형식만 봅니다.

Storyboards `Verdict`에 `REJECT`, `INVALID`는 넣지 않고([공통 스키마 4절](schema.md#4-v11에서-바꿀-내용)), 화면의 "재처리"는 새 상태값으로 만들지 않습니다([공통 스키마 3절](schema.md#실행)).

## 아직 확인하지 않은 것
2026-12-25에 Documents에 시험 행 하나를 코드로 만들어, 같은 키로 다시 요청하면 그 행을 쓰고 해시가 다르면 막는 것을 확인했습니다. 이때는 만든 행을 `rows`로 확인했습니다. 2026-12-28에는 같은 행의 `Review Status`를 `set_status`로 바꾸고, 쓴 뒤 `notion-fetch`로 다시 읽어 확인하는 지금 방식이 동작하는 것을 확인했습니다. 시험 행은 휴지통으로 옮겼습니다. `notion-fetch`로 확인하는 방식의 새 행 만들기는 같은 날 [Personas](#페르소나-판본-저장)에서 확인했습니다. 날짜 쓰기는 아직 실제로 해 보지 않았습니다. 확인한 응답 모양은 [코드에서 쓰기](#코드에서-쓰기) 끝에 있습니다.

날짜를 적고 읽는 형식은 이렇게 나뉩니다.

| 항목 | 근거 |
|---|---|
| 날짜는 `date:컬럼:start`와 `date:컬럼:is_datetime`(시각이 있으면 1)으로 나눠 적음 | MCP `notion-update-page` 도구 설명 |
| 저장한 날짜가 `date:컬럼:start`라는 이름으로 돌아옴 | [페이지 도구 문서](https://developers.notion.com/guides/mcp/tools-pages-reference)의 행 생성 응답과 MCP `notion-query-data-sources` 도구 설명의 SQL 조회. 우리가 쓰는 `rows` 조회와 `notion-fetch`의 날짜 이름은 문서에 없어 **미확인** |
| 시각에 `+00:00`을 붙여 적을 수 있음 | [일반 API 문서](https://developers.notion.com/reference/page-property-values). MCP에서도 같은지, 읽을 때 어떤 시간대로 오는지는 **미확인** |
| 초는 저장되지 않을 수 있음 | [커스텀 블록 문서](https://developers.notion.com/custom-blocks/reference/pages#notes). MCP에서는 **미확인** |

**`set_publish_info`를 노드에 연결하기 전의 필수 조건:** 실제 Notion에서 시험 행을 `rows`와 `notion-fetch`로 각각 읽어, 빈 컬럼과 형식이 달라 읽지 못한 컬럼을 구분할 수 있는지 확인합니다. 지금 코드는 `Published At`, `Buffer Post ID`, `Instagram URL`이 `notion-fetch` 응답에 없으면 빈 칸으로 봅니다. 값이 있는데 다른 이름으로 오면 기존 기록을 덮어쓸 수 있으므로, 구분할 수 없으면 코드를 먼저 고칩니다.

## 코드에서 쓰기
`adapters.notion.NotionRecords`가 `ports.records.RecordStore`를 채웁니다.

```python
key = {"Video ID": "video-1", "Video Version": 2}
NotionRecords().set_status("Publications", key, "Review Decision", "APPROVED")
```

- `create`는 행을 만들고 그 행을 돌려줍니다. ID와 버전이 같은 행이 있으면 새로 만들지 않고 그 행을 돌려줍니다. 이때 아래 표의 값이 하나라도 다르면 멈춥니다. 상태와 메모는 만든 뒤에 바뀌므로 비교하지 않습니다.

  | DB | 꼭 넣고 비교하는 값 | 있을 때만 넣지만 항상 비교하는 값 |
  |---|---|---|
  | Documents | `Type`, `Drive File ID`, `Content Hash`, 정제본의 `Source Documents` | 원문의 `Source Documents`, `Previous Version` |
  | Personas | `Drive File ID`, `Content Hash`, `Drive URL` | `Previous Version` |
  | Storyboards | `Run ID`, `Drive File ID`, `Content Hash`, `Source TIL`, `Persona` | |
  | Publications | `Drive File ID`, `Video Hash`, `Storyboard` | `Previous Version` |

- `create`와 `create_row`는 아래 규칙에 맞지 않는 값을 쓰기 전에 `FatalError`로 거절합니다.
  - `Drive URL`은 `https://drive.google.com/file/d/파일 ID/view` 모양이어야 합니다. 뒤에 `?usp=drivesdk` 같은 값이 붙어도 됩니다. 파일 ID는 `Drive File ID`와 같아야 하고, JSON과 Markdown 파일이 따로 있는 Storyboards만 달라도 됩니다.
  - `Content Hash`와 `Video Hash`는 소문자 16진수 64자리 SHA-256이어야 합니다.
  - `Previous Version`은 첫 판본이면 비우고, 다음 판본부터는 하나만 넣습니다. Personas는 다음 판본부터 꼭 넣어야 합니다.
- Documents에 `Drive URL`을 넘기면 행의 링크가 같은 파일을 가리키는지도 봅니다. 파일 ID만 비교하므로 `/view`나 `?usp=` 뒤의 값은 달라도 됩니다. 다른 파일이거나 파일 ID를 읽을 수 없는 링크면 `ManualRequiredError`를 냅니다. 행의 링크가 비어 있거나 링크를 넘기지 않았으면 비교하지 않고, 빈 링크를 채우지도 않습니다.
- 연결한 페이지는 주소가 아니라 페이지 ID로 비교합니다. 연결한 행이 맞는 버전인지는 부르는 쪽이 정합니다.
- `create`에서 `FatalError`나 `RetryableError`가 나면 만들어지지 않은 것이고, `ManualRequiredError`면 이미 만들어졌거나 내용이 다른 행이 있을 수 있어 **다시 부르지 않습니다.** 사람이 Notion에서 확인합니다.
- 조회 한도(`usage_limit_reached`)나 요청 한도(`rate_limited`)를 넘으면 `RetryableError`를 냅니다. Notion이 기다릴 시간을 알려 주면 `retry_after`에 초로 넣습니다. 조회 한도는 한 시간 가까이 기다려야 할 수도 있으므로, 부르는 쪽이 이 값을 보고 다시 시도합니다. 쓴 뒤 확인하다가 한도를 넘으면 이미 반영됐으므로 `ManualRequiredError`입니다.
- `read`는 이미 아는 페이지를 ID로 다시 읽습니다. `rows`를 쓰지 않아 시간당 조회 한도에 들어가지 않습니다. 같은 키의 행이 더 생겼는지는 알 수 없으므로, 처음 찾을 때는 `find`를 씁니다.
- 2026-12-29에 실제 Drive와 Notion에 시험 콘티 하나를 `StoryboardRecords.save`로 저장했습니다. 작업 기록은 임시 DB에 남겼습니다.
  - Drive의 JSON·Markdown 내용과 `Storyboards` 행의 파일 ID, 링크, 해시, `Source TIL`, `Persona`가 모두 맞았습니다.
  - 한 번 더 저장하면 새로 만들지 않고 같은 결과를 돌려줬습니다. `rows`는 두 번 모두 3번 썼습니다.
- 휴지통에 있는 행은 `rows`에는 나오지 않지만, `notion-fetch`는 `<page url="..." deleted>`로 표시만 하고 내용을 그대로 줍니다(2026-12-29에 이전 시험 행으로 확인). 이 표시가 있으면 `ManualRequiredError`를 냅니다.
- 조건으로 행을 찾는 조회(`rows`)는 `find`, `create`, `set_status`, `set_publish_info` 모두 한 번 부를 때 1번만 씁니다. Business와 Enterprise 요금제에 Notion AI가 있는 경우가 아니면 이 조회는 시간당 횟수가 정해져 있고, 작업 공간의 모든 사람과 앱이 함께 씁니다([Notion 안내](https://developers.notion.com/guides/mcp/tools-databases-reference#query-across-data-sources)). 저장된 보기(`view`)에는 이 한도가 없지만, 다른 DB의 보기거나 필터가 행을 가려도 응답으로 알 수 없어 쓰지 않습니다.
- ID와 버전이 맞아도 행의 `url`에서 페이지 ID 하나를 확인할 수 없으면 직접 읽거나 쓰기 전에 `ManualRequiredError`를 냅니다. `save_once.create_row`는 이때 작업을 `UNKNOWN`으로 기록합니다.
- `rows`로 찾은 행은 `notion-fetch`로 그 페이지를 직접 읽어 확인한 뒤에만 돌려주거나 고칩니다. 이미 적힌 값과 상태도 이때 읽은 값으로 판단합니다. 쓴 뒤에도 같은 페이지를 다시 읽습니다. 안내에는 시간당 한도가 `rows`와 SQL 조회에만 있습니다. 분당 요청 수 같은 [일반 한도](https://developers.notion.com/reference/request-limits)는 똑같이 적용됩니다.
  - 페이지 ID, 페이지가 속한 데이터 소스, ID와 버전이 모두 맞아야 성공입니다. 하나라도 다르거나 응답 형식을 모르면 `ManualRequiredError`를 냅니다. 쓰기 전이면 아무것도 쓰지 않습니다.
  - 쓰기 전에 페이지를 읽다가 한도를 넘거나 일시 오류가 나면 `RetryableError`, 읽을 수 없다고 거절되면 `FatalError`입니다. 둘 다 쓰지 않은 것입니다.
  - 직접 읽는 횟수는 `find`와 이미 있는 행을 쓰는 `create`가 1번, 새 행을 만드는 `create`가 1번, 값을 바꾸는 `set_status`와 `set_publish_info`가 2번입니다. 이미 같은 값이면 1번입니다. 새 값이 늦게 보이면 2번까지 더 읽습니다.
  - 읽고 나서 쓰기까지의 아주 짧은 사이에 페이지를 옮기거나 고치는 것은 막지 못합니다. 부르는 쪽이 같은 행을 동시에 고치지 않게 해야 합니다.
  - 데이터 소스 설정은 호출마다 한 번만 읽습니다. 도중에 설정이 바뀌어도 처음 읽은 값으로 찾고, 만들고, 대조합니다.
  - 쓰는 사이에 다른 실행이 같은 키의 행을 더 만든 것은 이 확인으로 알 수 없습니다. 다음에 그 행을 찾을 때 멈춥니다.
- `create`는 한 번의 호출 안에서만 중복을 막습니다. 재시작과 동시 실행의 중복은 BEF-50과 BEF-51에서 `external_resources` 기록으로 막습니다.
- 사람, 날짜, 선택지를 정하지 않은 컬럼(`Category`, `Keywords`, `Channel`)은 `create`에 넣을 수 없습니다.
- `find`와 `create`에 `source_id`를 넘기면 지금 설정된 데이터 소스가 그것과 같을 때만 요청을 보내고, 다르면 `FatalError`를 냅니다. 하이픈, 대소문자, `collection://` 표기만 다른 것은 같은 ID로 봅니다. 설정은 호출마다 한 번만 읽고, 비교한 그 값으로 조회하고 만듭니다.
- 상태를 바꿀 때는 ID와 버전을 함께 넘깁니다. Documents는 `Document ID`, Personas는 `Persona ID`, Storyboards는 `Candidate ID`와 `Version`이고, Publications는 `Video ID`와 `Video Version`입니다.
- `set_status`와 `set_publish_info`에 `page_id`를 넘기면 찾은 행이 그 페이지일 때만 쓰고, 다르면 쓰지 않고 `ManualRequiredError`를 냅니다. 전에 만든 행의 ID를 알면 넘깁니다. 페이지 ID(하이픈은 있어도 없어도 됨)나 `https://app.notion.com/p/ID`, `https://www.notion.so/ID` 주소만 받고, 다른 모양이면 쓰지 않습니다.
- 같은 행이 여러 개거나 결과가 더 남아 있으면 고치지 않고 `ManualRequiredError`를 냅니다.
- 위 표에 있는 선택지만 넣을 수 있고, 바꾼 뒤 다시 읽어 확인합니다. `set_status`에서 `ManualRequiredError`가 나면 이미 바뀌었을 수 있습니다. 오류는 아닌데 응답을 읽을 수 없을 때도 다시 읽어 보고 판단합니다.
- `set_publish_info`는 이미 있는 Publications 행에 `Scheduled At`, `Published At`, `Buffer Post ID`, `Instagram URL`만 적습니다.

  ```python
  result = BufferPublisher().result(post_id)
  NotionRecords().set_publish_info(
      key, {"Published At": result.published_at, "Instagram URL": result.url}
  )
  ```

  - 날짜는 시간대가 있는 `datetime`으로 넘기고 UTC로 적습니다. 같은 시각인지는 분까지만 비교합니다.
  - `None`은 아직 모른다는 뜻입니다. 그 컬럼은 적지도 지우지도 않습니다. 실제 게시 시각을 모르면 예약 시각이나 조회한 시각을 넣지 말고 `None`을 넘깁니다. 나중에 알게 되면 다시 불러 빈 칸을 채웁니다.
  - `Published At`, `Buffer Post ID`, `Instagram URL`에 이미 다른 값이 있으면 덮어쓰지 않고 `ManualRequiredError`를 냅니다.
  - `Scheduled At`은 `Publish Status`가 `NOT_STARTED`나 `READY_TO_SCHEDULE`이고 위 세 값이 모두 비어 있을 때만 새로 적거나 고칩니다. 그 밖에는 칸이 비어 있어도 `ManualRequiredError`를 냅니다. 이미 같은 시각이면 상태와 관계없이 성공입니다.
    - `CANCELLED`와 `FAILED`는 살아 있는 예약이 없다는 뜻으로 정한 문서가 없어 막습니다. 상태가 비었거나 읽을 수 없거나 모르는 값이어도 막습니다.
    - 예약 시각은 예약을 보내기 전에, 상태를 `SCHEDULED`로 바꾸기 전에 적습니다.
  - **부르는 쪽의 책임:** 새 예약 시각이 다시 승인받은 값인지 확인합니다. 예약을 보낸 뒤 Notion 상태를 바꾸지 못했을 수도 있으므로, 이 함수가 허용했다고 예약이 없다고 보지 않습니다.
  - 바꾼 뒤 다시 읽어, 쓰기 전과 같은 페이지이고 넘긴 값이 모두 맞는지 확인합니다. 새로 적지 않은 값도 함께 봅니다. 다르면 `ManualRequiredError`를 냅니다.
  - 이 확인은 다른 실행이나 사람이 동시에 바꾼 것을 **알아챌 뿐 막지 못합니다.** 넘기지 않은 컬럼과 `Publish Status`가 그사이 바뀐 것은 알아채지 못합니다. 부르는 쪽이 작업 잠금이나 편집 제한으로 같은 행을 동시에 고치지 않게 해야 합니다.
  - 답을 잃었어도 다시 읽은 값이 모두 맞으면 성공입니다. `FatalError`와 `RetryableError`는 적지 않은 것이고, `ManualRequiredError`는 이미 적혔을 수 있거나, 다른 기록이 있거나, 찾은 페이지를 확인하지 못한 것입니다.
- 2026-12-26에 Documents의 시험 행 하나를 `rows`와 `notion-fetch`로 한 번씩 읽어 아래를 확인했습니다. 코드는 이 모양만 받고, 다르면 추측하지 않고 `ManualRequiredError`를 냅니다.

  ```text
  {"metadata": {"type": "page"}, "url": "페이지 주소?pvs=204", "text": "아래 글"}

  안내 한 줄
  <page url="페이지 주소">
  <ancestor-path>
  <parent-data-source url="collection://데이터 소스 ID" name="..."/>
  </ancestor-path>
  <properties>
  {"컬럼": "값"}
  </properties>
  <content> (본문이 없으면 <blank-page>)
  ```

  - 페이지 주소는 `https://app.notion.com/p/페이지 ID` 모양입니다.
  - 글, 숫자, 선택지, `created_time`은 두 조회의 이름과 값이 같습니다.
  - 빈 글과 URL 컬럼은 `""`로 오고, 빈 관계, 선택지, 사람 컬럼은 응답에서 빠집니다.
  - 글에 든 특수 문자 앞에는 두 조회 모두 `\[시험\]`처럼 `\`가 붙습니다. 대상은 ``\ * ~ ` $ [ ] < > { } | ^``입니다([Notion 안내](https://developers.notion.com/guides/data-apis/enhanced-markdown)). 안내에 없는 `_`에도 붙는 것을 2026-12-29에 `_`가 하나 든 Drive 파일 ID와 두 개 든 것으로 확인했습니다. 코드는 두 조회에서 이 `\`를 떼고 비교합니다.
  - 글을 쓸 때는 Markdown으로 읽습니다. 제목에 `*기호*`를 넣으면 기울임으로 저장되고 `<i>기호</i>`로 돌아옵니다. 제목은 비교하지 않습니다.
  - 이름이 `url`이나 `id`인 컬럼만 `userDefined:URL`처럼 바뀝니다(MCP `notion-update-page` 도구 설명). 네 DB에는 그런 이름이 없습니다.
- 2026-12-28에 같은 시험 행으로 아래를 확인했습니다. 답을 잃은 경우는 실제로 쓴 뒤 코드에서 오류를 내어 만들었습니다.
  - `Review Status`를 바꾼 직후의 첫 `notion-fetch`에 새 값이 보였습니다(두 번 모두). 같은 값으로 다시 부르면 쓰지 않습니다.
  - 답을 읽지 못하면 다시 읽어 성공으로 끝납니다. 연결이 끊기면 `RetryableError`이고, 다시 부르면 이미 바뀐 값을 보고 쓰지 않습니다.
  - 값이 있는 관계 컬럼은 `notion-fetch`에서 `["페이지 주소"]` 목록으로, `rows`에서 `"[\"페이지 주소\"]"` JSON 글로 옵니다. `Source Documents`에 자기 자신을 한 건 연결해 보았고, 여러 건은 확인하지 않았습니다.
- 아직 **미확인**입니다: 날짜 컬럼의 이름과 모양(값이 있을 때와 비었을 때), 한도를 넘었을 때의 실제 응답. 날짜는 `date:컬럼:start`와 컬럼 이름을 모두 보고, 연결한 페이지는 목록과 JSON 글을 모두 읽습니다. 쓴 뒤 확인할 때 값이 예상과 다르면 성공으로 보지 않습니다. 쓰기 전에 날짜가 다른 이름으로 오면 빈 칸으로 볼 수 있어, 위의 `set_publish_info` 필수 조건은 그대로 남아 있습니다.

### 페르소나 판본 저장

콘티의 `persona_version`이 `ieum@1`이면 Personas의 키는 `{"Persona ID": "ieum", "Version": 1}`입니다. 호출자가 이 판본의 Markdown 파일 ID, SHA-256 해시, 읽기 링크를 확인해 함께 넘깁니다. 실행 전에 등록하므로 `run_id`는 생략합니다.

```python
from adapters.notion import NotionRecords
from adapters.save_once import create_row

row = create_row(
    NotionRecords(),
    "Personas",
    {
        "Name": "이음",
        "Persona ID": "ieum",
        "Version": 1,
        "Drive File ID": file_id,
        "Content Hash": sha256,
        "Drive URL": drive_url,
    },
)
```

첫 판본은 `Previous Version`을 생략합니다. 다음 판본은 새 파일의 세 값과 새 버전을 넣고, 같은 페르소나의 직전 판본 페이지 ID를 `"Previous Version": [previous_page_id]`로 넘깁니다. 직전 페이지가 맞는지는 호출자가 확인합니다. Storyboards의 `Persona` 연결은 #85에서 다룹니다.

- `external_resources`의 작업 키는 `notion:personas:ieum:v1`입니다. 같은 키에 파일 ID, 해시, 링크 문자열, 이전 페이지가 모두 같으면 기존 행을 돌려줍니다.
- 행이 여러 개거나 읽은 값이 다르면 `UNKNOWN`으로 기록하고 `ManualRequiredError`를 냅니다. 생성 응답을 잃으면 조회로 확인하며, 행이 보이지 않아도 다시 만들지 않습니다.
- 같은 키로 다른 값을 요청하면 `FatalError`로 멈춥니다. `Drive URL`을 비교하기 전에 등록한 작업도 비교용 해시가 달라 이 경우에 해당합니다. 기존 기록을 지우거나 다시 만들지 않고, 사람이 저장된 행과 원본을 대조합니다.
- 2026-12-28에 실제 Personas에 시험 행 하나를 `create_row`로 만들어 아래를 확인했습니다. 작업 기록은 임시 DB에 남겼고, 시험 행은 휴지통으로 옮겼습니다.
  - `?usp=drivesdk`가 붙은 `Drive URL`이 넣은 글자 그대로 돌아왔습니다.
  - 같은 값으로 다시 부르거나, 작업 기록이 결과를 모르는 `SENT`이거나, 작업 기록 없이 행만 있을 때 모두 새로 만들지 않고 그 행을 돌려줬습니다. `SENT`는 임시 DB의 기록을 바꿔 만들었습니다.
  - 해시가 다르면 작업 기록이 있을 때는 `FatalError`, `create`로 Notion의 행과 직접 비교할 때는 `ManualRequiredError`로 멈췄습니다.
  - 두 번째 판본과 `Previous Version`, 같은 키의 행이 여러 개인 경우는 실제 Notion에서 해 보지 않았습니다. 가짜 응답 테스트로만 확인했습니다.

현재 저장소의 4화자(`doldori`, `ieum`, `suseong`, `master` `@1`)를 Drive에 올리고 `Personas`에 일괄 등록하거나 이미 등록된 행을 확인하려면 [`scripts/register_personas.py`](../scripts/register_personas.py)를 씁니다.

```bash
# Notion Personas DB에 현재 판본과 해시가 등록돼 있는지 확인 (외부 쓰기 없음)
uv run python scripts/register_personas.py --check

# Drive 01_personas(또는 01_persona) 폴더에 올리고 Notion Personas에 등록 (external_resources 기록 포함)
uv run python scripts/register_personas.py
```

- `--folder-id`를 주지 않으면 `DRIVE_PERSONAS_FOLDER_ID`를 쓰고, 없으면 `DRIVE_ROOT_FOLDER_ID` 아래의 `01_personas`와 `01_persona` 폴더를 찾습니다. 둘 중 하나만 있으면 그 폴더를 쓰고, 둘 다 있으면 `ManualRequiredError`, 둘 다 없으면 `FatalError`로 멈춥니다. 선택한 폴더 아래에 `{speaker_id}` 하위 폴더가 미리 있으면 `vNNN.md`로, 없으면 그 폴더 바로 아래에 `{speaker_id}-vNNN.md`로 저장합니다.
- `--include-voice-ids`를 함께 넘기면 `.env`의 `TTS_VOICE_ID_*` 값을 최초 등록 시 `Voice ID` 컬럼에 적습니다. 이미 등록된 행의 `Voice ID`가 요청값과 다르면 수정하지 않고 `ManualRequiredError`로 멈춥니다.
- 실제 `register_personas.py` 4화자 일괄 실행은 가짜 Drive·Notion과 임시 DB로만 확인했고, 운영 Drive·Notion에서의 일괄 실행은 확인 전입니다.

### 정제 TIL 행 저장

[`til_documents.register`](../src/reelforge/til_documents.py)는 채택한 정제본의 NORMALIZED 행을 확인하거나 만들고 페이지 ID를 돌려줍니다. 필요한 원문(RAW) 행과 앞 판본의 행도 먼저 만듭니다. 아직 부르는 노드는 없습니다. 채택이 지금도 유효한지는 부르는 쪽이 먼저 확인합니다.

| 행 | `Document ID` | `Version` | `Title` | `Previous Version` |
|---|---|---|---|---|
| 원문 | `SRC::{source_namespace}::{source_id}` | 업로드할 때 발급한 `rN`의 N | `{source_id} rN` | 바로 앞 `r(N-1)`을 저장했을 때만 |
| 정제본 | 정제본의 `document_id` | 정제본의 `version` | 채택한 판의 질문. 앞 판본도 같음 | 저장을 마친 바로 앞 판 |

- 업로드한 파일 이름과 올린 사람은 보내지 않습니다.
- 같은 `document_id`의 등록과 상태 동기화는 PostgreSQL 세션 advisory lock(`open_locked`, 키 `til_documents:{document_id}`)으로 직렬화해 Notion I/O 중 DB 트랜잭션을 열어 두지 않습니다. 같은 문서를 다른 곳에서 등록 중이면 기다리지 않고 `RetryableError`를 냅니다.
- `Version Status`는 더 높은 저장 판본 중 최신 채택 결정이 `APPROVED`이면서 실제 Notion 행 존재(`DONE`은 직접 읽기, `SENT`는 조회), 원장·고정 컬럼(`work.content_hash`, `Type`, `Drive File ID`, `Content Hash`, `Source Documents`, `Previous Version`, `Drive URL`) 일치, `ACTIVE` 상태가 검증된 경우에만 `SUPERSEDED`, 아직 행이 없거나 `ACTIVE`가 아니면 `ACTIVE`로 두며, 앞 판본은 `DRAFT`로 만듭니다. 대상 판본의 행을 만들거나 검증한 뒤 상태 반영 직전과 `ACTIVE` 쓰기 직후에 더 높은 승인 판본의 `ACTIVE` 여부를 다시 확인해 외부 조회 중 상위 상태가 바뀌거나 지연된 쓰기가 있어도 무효한 강등 없이 최종 `ACTIVE`가 하나로 수렴하게 하고, `Review Status`(최근 평가가 있을 때)를 DB 기준으로 동기화합니다. 앞 판본 중 승인 기록이 있거나 현재 `ACTIVE`인 행은 대상 판본이 `ACTIVE`로 검증된 뒤에만 `SUPERSEDED`로 바꿉니다.
- 더 높은 판본의 채택이 없거나 반려로 바뀌었는데 그 Notion 행이 아직 `ACTIVE`면 상태를 바꾸지 않고 `ManualRequiredError`로 멈춥니다. 사람이 그 행의 상태를 정리한 뒤 다시 부르면 이어집니다.
- 더 높은 판본의 행을 만들었는지 모르면 없다고 보지 않습니다. 작업 기록이 `UNKNOWN`이면 페이지 ID가 없어도 `ManualRequiredError`, `SENT`인데 조회에 안 보이면 `RetryableError`로 멈추고 상태를 바꾸지 않습니다.
- 더 높은 판본의 행은 원본과 관계를 모두 확인한 뒤 마지막에 읽습니다. 그다음 채택 결정, 저장 기록, 작업 기록을 DB에서 다시 읽어 처음과 다르면 그 결과를 쓰지 않고 `RetryableError`를 냅니다.
- 채택한 정제본과 그 앞 판본, 거기에 쓴 원문과 원문의 앞 revision까지 모두 공유가 허용돼 있어야 행을 만듭니다. 정제본은 가장 최근 평가의 `release`가 `CLEAR`이고, 원문은 지우지 않았으며 `sharing`이 `ALLOWED`여야 합니다. 하나라도 아니면 어느 행도 만들지 않고 `ManualRequiredError`를 냅니다. [공유 제한은 뒤의 모든 판에 이어진다](schema.md#til-평가-기록)는 규칙을 따릅니다. Notion을 조회하는 사이 철회될 수 있어 행을 만들기 직전에 다시 확인하고, 그때 바뀌어 있으면 만들지 않고 `RetryableError`를 냅니다. 이미 만든 행은 지우지 않습니다.
- 이미 있는 행도 `Version Status`와 `Review Status`를 바꾸기 직전, 페이지 ID를 돌려주기 직전에 같은 공유 조건을 다시 확인합니다. 철회됐으면 바꾸지 않고 `ManualRequiredError`로 멈춥니다. 그때 대상 행이 `ACTIVE`면(새로 만들었거나 방금 바꾼 경우 포함) 채택본으로 보이지 않게 `DRAFT`로 내리고, 앞 판본은 강등하지 않습니다. `DRAFT`로 내리지 못했으면 `ACTIVE`로 남았을 수 있다는 `ManualRequiredError`를 내고 사람이 정리합니다. `Review Status`와 DB의 평가 판정은 바꾸지 않습니다. 이미 `SUPERSEDED`로 바꾼 앞 판본은 자동으로 되돌리지 않으며, 그 판본을 다시 등록하면 `ACTIVE`가 됩니다.
- 이미 끝난(`DONE`) 원문·앞 판본·대상 행은 작업 기록의 해시와 데이터 소스가 같으면 다시 쓰기 전에 `RecordStore.read`로 페이지를 직접 읽어 데이터 소스, ID·버전, 고정 컬럼, `Drive URL`이 맞고 휴지통에 없는지 확인합니다. 다르거나 휴지통에 있으면 작업을 `UNKNOWN`으로 남기고 `ManualRequiredError`를 냅니다. 작업 기록의 해시나 데이터 소스가 다르면 행을 건드리지 않고 `FatalError`로 멈춥니다. 모두 만든 뒤에 다시 부르면 `rows` 조회 없이 직접 읽기만 씁니다(`rows` 0번).
- 채택한 파일의 해시가 다르거나, 원문을 저장하지 않았거나, revision이 `rN` 모양이 아니면 `ManualRequiredError`를 냅니다. 나머지 오류의 뜻은 `create_row`와 같습니다.
- 가짜 Notion으로만 시험했습니다. 실제 Notion에서는 확인하지 않았습니다.
