# DB 표 만들기와 바꾸기

모든 표는 `src/adapters/migrations/`의 SQL 파일로 만들고, 명령 하나로 적용합니다. 파일은 번호 순서대로 한 번씩만 실행됩니다.

## 무엇을 확인하려고 하나요?

- 처음 DB를 만들 때는 [준비](#준비)와 [적용하기](#적용하기)를 순서대로 진행합니다. 표 구조를 바꾸려면 [새 SQL 파일을 추가하는 절차](#표를-추가하거나-바꾸기)를 따릅니다.
- 실행이 멈추면 [중단 시점](#저장-중에-실행이-멈췄을-때)을 확인하고 [실행 기록](#실행-기록-보기)에서 현재 상태와 단계별 이력을 구분합니다. `workflow_runs.status`는 현재 상태이고 `execution_events`의 행은 각 시점에 남긴 기록입니다.
- 실제로 반영된 사용자 결정은 체크포인트의 `answers`에서 확인합니다. 응답 시각은 `answered_at`, 기록을 저장한 시각은 `created_at`입니다. [응답 복구 기준](schema.md#실행-이력과-응답-복구)에서 저장 중 중단된 경우와 이력만 누락된 경우를 구분해 확인하세요.

## 팀 공용 PostgreSQL 선택

같은 Notion과 Drive에 쓰는 모든 앱과 재시도 작업은 같은 팀 DB와 스키마를 사용합니다. 아래 [준비](#준비)는 로컬 개발용입니다. 각 PC의 localhost:5442와 Compose의 db:5432는 각자 다른 원장입니다. 로컬 개발에는 분리된 시험용 외부 저장소나 모의를 사용하세요.

### 첫 전환 전

현재 공용 서버 접속 정보가 없어 전환을 보류한 상태입니다. 설정 검사는 가짜 주소로 수행했습니다. 실제 Windows·macOS·컨테이너 접속과 동시 발급, 여러 서버의 예약 실행은 아래 절차로 확인해야 합니다. 기존 DB·Notion·Drive 데이터를 자동으로 옮기거나 삭제하는 단계는 없습니다.

1. 팀 운영자가 기존 기준 DB와 백업·복구 지점, PostgreSQL 16 접속 주소, DB명, 계정, 인증서, 사설망 접근 권한을 확인합니다. 세션 잠금을 쓰므로 직접 연결 또는 세션 단위 풀을 사용합니다. 트랜잭션 단위 풀은 피합니다.
2. 모든 PC와 서버의 업로드, 예약 실행, 재시도를 멈추고 진행 중 작업이 끝났는지 확인합니다. 각 DB에서 아래 결과와 document_version_requests의 작업 키 매핑을 읽기 전용으로 추출합니다.

```sql
SELECT r.document_id, r.topic_id, r.category_code, r.last_issued_version, r.retired_at,
       v.version, v.status, v.content_sha256, v.drive_file_id
FROM document_registry r LEFT JOIN document_versions v USING (document_id)
ORDER BY r.document_id, v.version;
```

3. Notion 페이지 ID와 문서 ID·판본, Drive 파일 ID와 원문을 대조합니다. DOC 001·002와 CICD 001~003부터 확인하고 전체 대주제로 확장합니다. 같은 번호에 다른 주제나 본문, 같은 주제에 다른 번호, 외부에만 있는 문서, 누락된 판본, 예약 중인 건과 폐기 번호를 기록합니다. DB의 해시는 판본 정보를 붙이기 전 값이라 Drive 파일 해시와 직접 비교할 수 없습니다.
4. 불일치가 있으면 전환을 보류합니다. 운영자가 보존할 매핑과 누락 원장 반영안을 별도 승인받고 재대조합니다. 빈 원장이나 최대 번호만 맞춘 상태에서 시작하면 기존 번호를 다시 쓸 수 있습니다. 스키마 변경도 백업·대조 후 담당자 한 명이 별도로 진행합니다. 복구 시 쓰기를 멈추고 마지막 대조 이후의 외부 저장분까지 확인합니다.

대조가 끝날 때까지 기존 행과 파일을 덮어쓰거나 원장을 초기화하지 마세요. `0021` 적용 전의 개별 주제와 적용 후의 대주제 매핑도 함께 확인하세요. 위 조회는 문서 표가 있는 DB에서만 실행합니다. 조회 결과와 접속 주소를 이슈, PR, 로그에 붙이지 마세요.

### 연결 설정

운영자가 발급한 전체 주소를 비밀 관리 도구로 실행 프로세스에 주입합니다. 형식은 `postgresql://USER:PASSWORD@HOST:5432/DBNAME?sslmode=verify-full`입니다. 특수 문자는 URL 인코딩하고 각 실행 환경에 신뢰할 CA를 설치하세요. 셸 변수가 .env보다 우선하므로 기존 설정도 확인합니다.

직접 실행하는 앱은 `DATABASE_URL`을 읽습니다. 아래 예시는 `SHARED_DATABASE_URL`에서 팀 주소를 받아 앱에 전달합니다. 팀 주소를 설정한 셸에서 pytest를 실행하지 마세요.

직접 실행할 때는 아래처럼 검사와 실행을 한 묶음으로 처리합니다. 주소가 비어 있으면 중단됩니다. 공용 주소는 실행할 때만 주입하고 기존 로컬 설정 파일은 보존합니다.

Windows PowerShell

```powershell
if ([string]::IsNullOrWhiteSpace($env:SHARED_DATABASE_URL)) { throw 'Missing shared URL' }
$previousDatabaseUrl = $env:DATABASE_URL
try {
    $env:DATABASE_URL = $env:SHARED_DATABASE_URL
    uv run python -m reelforge.server
} finally {
    $env:DATABASE_URL = $previousDatabaseUrl
    Remove-Variable previousDatabaseUrl
}
```

PowerShell은 서버가 정상 종료되거나 실행 중 오류가 나면 기존 `DATABASE_URL`을 복원합니다. 원래 없었다면 변수를 제거합니다.

macOS

```sh
DATABASE_URL="${SHARED_DATABASE_URL:?Missing shared URL}" uv run python -m reelforge.server
```

Docker에서 대상 확인

Docker Compose 2.24.4 이상에서 `SHARED_DATABASE_URL`에 팀 주소를 지정합니다. 기본 파일의 필수 변수 `POSTGRES_PASSWORD`와 `MCP_AUTH_TOKEN`도 필요합니다. 두 파일을 매번 함께 지정하세요. 기본 파일만 쓰면 기존 로컬 모드입니다. 공용 모드는 로컬 DB를 시작하지 않고 앱의 `PGPASSWORD`를 비웁니다. 공용 주소가 비면 설정 검사에서 중단됩니다.

```sh
docker compose -f compose.yml -f compose.shared.yml config -q
docker compose -f compose.yml -f compose.shared.yml run --rm --no-deps app python -c "from adapters.db import connect
with connect() as c:
    print(c.execute('SELECT current_database(), current_schema(), inet_server_addr(), inet_server_port()').fetchone())"
```

첫 명령은 설정만 검사합니다. 두 번째는 운영자가 접속 권한을 준비한 뒤 실행합니다. 직접 실행 시에는 같은 명령에서 `python -c`부터 사용하세요. 결과를 팀 접속 정보와 대조하고 컨테이너에서도 DNS와 TLS가 동작하는지 확인합니다. 전체 config 출력에는 비밀값이 포함됩니다.

### 실행 서버와 승인 전 영상

팀원은 **고정된 실행 서버 한 대**의 화면과 API를 사용합니다. 업로드, 예약 작업, 검수와 재개를 모두 이 서버에서 처리합니다. 다른 PC에서 팀 주소로 별도 실행기를 켜지 마세요. 공용 설정은 DB만 연결합니다. 승인 전 영상은 각 장비의 `videos` 볼륨에 남습니다. 다른 장비에서 경로가 같아도 파일이 없으면 H02 검수 화면에서 영상을 읽거나 승인할 수 없습니다. 실행을 시작할 때와 설정 버전이 달라도 재개가 중단됩니다.

장애 시 원래 실행기를 멈추고 설정 버전과 영상 경로를 확인합니다. 백업에서 해당 판본을 격리된 복구 경로에 복원한 뒤 `preview_sha256`과 대조하세요. 원본을 덮어쓰지 말고 일치하는 파일을 원래 경로에서 읽을 수 있을 때만 재개하세요.

실행기를 늘리기 전에는 승인 전 파일을 공유하거나 실행별 담당 서버로 요청을 보내는 방식을 준비합니다. 격리 환경에서 A가 만든 H02 대기 건을 B에서 열어 영상 조회와 승인 재개, 저장까지 확인하고 장애 복구 후에도 같은 시험을 반복합니다. 파일 누락·해시 불일치 시에는 승인이 중단되고 대기 요청이 유지되는지 확인하세요. 이 검증이 끝나기 전에는 한 대만 가동합니다.

문서 발급은 같은 DB에서 원장을 잠그고 대주제별 최대 번호에 1을 더합니다. 재시도에는 원래 작업 키와 같은 내용을 사용합니다. 정제 스케줄러는 같은 예정 시각을 한 번만 선점하며 선점 직후 중단되면 누락될 수 있습니다. 게시 확인은 실행별 잠금과 상태 재검사를 거칩니다. 외부 저장 응답이 끊기면 Drive와 Notion을 먼저 조회하세요.

전환 승인 전에는 운영자가 승인한 격리 환경에서 두 클라이언트로 같은 대주제·같은 작업 키를 동시에 요청해 같은 문서와 판본이 돌아오는지 확인합니다. 기존 주제 체계를 지원하는 환경에서는 같은 코드의 서로 다른 주제에 각기 다른 번호가 발급되는지도 확인합니다. 같은 예약 시각에 두 인스턴스를 실행해 실행 기록이 하나인지, 같은 실행을 동시에 재개할 때 하나가 건너뛰는지 확인합니다. 실제 팀 원장에는 시험용 문서를 쓰지 마세요.

## 준비
1. `.env`의 `POSTGRES_PASSWORD`에 DB 비밀번호를, `MCP_AUTH_TOKEN`에 MCP 서비스용 비밀값을 정하고 저장소 루트에서 DB를 켭니다(Compose는 실행할 때 `compose.yml` 전체의 필수 변수를 검사합니다). PostgreSQL 16이고 데이터는 Docker 볼륨 `pgdata`에 남습니다. 비어 있으면 켜지지 않고, 이미 볼륨이 있으면 [그 DB에 설정된 비밀번호](login.md#서버-켜기)를 적습니다.

   ```bash
   docker compose up -d --wait db
   ```

2. `.env`에 나머지 값을 넣습니다.

| 이름 | 필수 | 뜻 |
|---|---|---|
| `DATABASE_URL` | 예 | DB 주소. 내 컴퓨터에서는 계정 `postgres`, 위에서 정한 비밀번호, `compose.yml`의 DB 이름, 주소 `127.0.0.1:5442`를 씁니다. |
| `DB_CONNECT_TIMEOUT` | 아니요 | 연결을 기다리는 시간(초). 비우면 5 |
| `DB_POOL_SIZE` | 아니요 | 프로세스마다 일반 쿼리에 동시에 쓸 연결 수. 비우면 8, 1 이상의 정수 |

일반 쿼리는 저장하거나 취소한 뒤 연결을 반납합니다. 모두 사용 중이면 `DB_CONNECT_TIMEOUT`초까지 기다립니다. 중첩 작업은 동시에 여러 연결을 쓰므로 여유를 두세요. 예를 들어 작업자 2개가 각각 8개를 쓰면 일반 연결은 최대 16개입니다. 체크포인트와 세션 잠금은 별도 연결이므로 DB 한도를 계산할 때 추가로 고려하세요. 주소나 제한 설정을 바꾸면 기존 연결은 반납 시 닫히며 프로세스 종료 때 유휴 연결을 닫습니다. 시험 종료 시에는 `adapters.db.close_pool()`로 정리할 수 있습니다.


컨테이너 안의 앱은 `compose.yml`에 적힌 주소를 쓰고, CI는 시험용 DB를 따로 켭니다. 시험용이 아닌 DB의 비밀번호는 `.env`에만 적습니다. 오류 메시지에는 주소, 비밀번호, 저장하려던 값이 나오지 않습니다.

## 적용하기
최신 `dev`를 받은 뒤 실행하세요. 기존 DB에 [응답 순번 제약](#응답-순번-중복-확인)을 처음 적용한다면 중복 여부를 먼저 확인하세요. 빈 DB는 바로 아래 명령으로 시작합니다.

처음 만들 때, `dev`를 새로 받았을 때, 배포할 때 실행합니다. 이미 적용한 파일은 건너뛰므로 여러 번 실행해도 됩니다.

```bash
uv run python -m adapters.migrate
```

앱 컨테이너로 실행하려면 다음 명령을 씁니다.

```bash
docker compose run --rm --build app python -m adapters.migrate
```

`DB 준비 완료`와 새로 적용한 파일 이름이 나오면 됩니다. LangGraph의 체크포인트 표도 함께 만듭니다. 이 표는 라이브러리가 관리하므로 SQL 파일을 만들지 않습니다.

전에 `python -m adapters.settings`나 `adapters.documents`로 표를 만든 DB도 그대로 실행하면 됩니다. 데이터는 남고 Drive 파일 ID의 고유 규칙이 붙습니다. 표의 컬럼이나 규칙이 새로 만든 표와 다르면 아무것도 바꾸지 않고 멈춥니다.

무엇을 언제 적용했는지는 `schema_migrations` 표에 있습니다.

```bash
docker compose exec db psql -U postgres -d reelforge -c "select name, applied_at from schema_migrations order by name"
```

## 저장 중에 실행이 멈췄을 때

[실행 기록](#실행-기록-보기)에 응답이 없어도 먼저 저장된 단계 결과가 있는지 확인합니다. 같은 결정을 다시 제출하기 전에 [실행기](../src/reelforge/runs.py)의 `proceed()`가 이어서 처리할 수 있는 상태인지 구분하세요.

| 중단 시점 | 재개 시 동작 |
|---|---|
| 단계 결과와 체크포인트 모두 저장되지 않음 | 그 응답은 이력에 남지 않습니다. 다음에 저장되는 결정이 해당 순번을 사용합니다. |
| 단계 결과만 저장됨 | 다음 단계가 비어 있어도 남아 있는 작업을 확인합니다. 재개 후 체크포인트에 반영되면 해당 결정을 기록합니다. |
| 체크포인트에 저장됐지만 응답 이력이 빠짐 | 저장된 응답을 순서대로 대조해 빠진 행을 채웁니다. 이미 완료한 예약을 다시 요청하지 않습니다. |

[실행 기록 테스트](../tests/test_run_records.py)에서 세 경우와 기존 기록이 체크포인트와 다른 경우를 확인할 수 있습니다.

## 실행 기록 보기
[`runs.py`](../src/reelforge/runs.py)로 실행을 시작하거나 이어 하면 두 표에 기록이 남습니다. `execution_events`의 컬럼은 [공통 스키마](schema.md#실행-이력과-응답-복구)에 있습니다.

- `workflow_runs`: 실행마다 한 줄. 지금 상태(`status`)가 있습니다.
- `execution_events`: 있었던 일을 차례로 쌓습니다. 단계의 시작과 결과, 사람의 답, 보내려고 한 알림입니다.

```bash
docker compose exec db psql -U postgres -d reelforge -c "select node, status, answer_no, target, decision, actor, answered_at, error, created_at from execution_events where run_id = '실행 ID' order by event_log_id"
```

| `status` | 뜻 |
|---|---|
| `STARTED`, `SUCCEEDED`, `FAILED` | 단계를 시작함, 끝냄, 오류로 멈춤 |
| `WAITING` | 사람의 답이나 다음 확인 시각을 기다림 |
| `UNKNOWN` | 저장이나 게시가 됐는지 몰라 사람이 확인해야 함 |
| `NOTIFIED` | Slack 알림을 보내려고 함. 실제로 갔는지는 모름 |

TIL과 콘티 본문, 사람이 쓴 의견은 남기지 않습니다. `error`에는 `RetryableError`처럼 예외의 종류만 남기고 문구는 남기지 않습니다. `STARTED` 뒤에 결과가 없으면 단계 중간에 꺼졌거나 결과를 적지 못한 것입니다.

팀장은 진행 상황의 **지나온 단계**에서도 [멈춘 기록](screens.md#진행-상황)을 봅니다. `FAILED`부터 같은 실행·같은 단계의 다음 `STARTED`까지를 멈춘 시간으로 보여 주며, 처리 시간은 아닙니다.

사람의 답은 단계의 결과와 같은 줄에 남깁니다.

| 컬럼 | 뜻 |
|---|---|
| `answer_no` | 그 실행에서 받아들인 몇 번째 답인지 |
| `target` | 무엇에 답했는지. `H00`은 요청 번호, `H01`은 고르거나 다시 평가하게 한 콘티, `H02`는 영상과 게시 조건을 묶은 해시, `CONFIRM`은 확인한 노드 이름. `H01`에서 폐기하거나 다시 만들게 했으면 비어 있음 |
| `decision`, `actor`, `answered_at` | 결정, 답한 사람의 ID, 답한 시각 |

답은 체크포인트에 저장된 뒤에만 적습니다. 저장하기 전에 꺼진 답은 남지 않고, 다음 답이 그 번호를 씁니다. 번호 하나에는 한 줄만 있습니다.

답을 적지 못했으면 `runs.py`가 멈출 때나 그 실행을 다시 열 때 체크포인트에 있는 답으로 채웁니다. 같은 번호에 이미 적힌 내용이 체크포인트의 답과 다르면 고치지 않습니다. 그 실행의 답은 더 채우지 않고 로그에 이유를 남기며, 제작과 게시는 계속합니다. 이미 한 예약은 다시 하지 않습니다. 나중에 채운 줄은 뒤에 쌓이므로, 답한 때는 `created_at`이 아니라 `answered_at`을 봅니다.

`external_resources`, `storyboard_candidates`, `til_adoptions`, `til_evaluations`, `original_comparisons`에 새로 넣는 행은 `run_id`가 `workflow_runs`에 있어야 합니다. `runs.py`로 돌리면 먼저 만들어집니다. 테스트에서 직접 넣을 때는 `run_records.set_status(run_id, "DRAFT")`를 먼저 부릅니다. 테스트가 만든 평가·원문 비교 등 실행을 참조하는 행을 먼저 지우면 `made_runs` 픽스처가 등록된 실행 기록을 정리합니다.

### 원문 비교 결과 (`0019_original_comparisons.sql`)

- `0019_original_comparisons.sql`은 원문 전체와 최초 정제본의 비교 결과를 저장하는 `original_comparisons` 표와 조회 인덱스 `original_comparisons_lookup (document_id, version, sha256, rule_version, created_at)`를 추가합니다.
- 읽고 쓰는 코드는 [`original_comparisons.py`](../src/adapters/original_comparisons.py)에 있습니다. 저장한 기록은 고치거나 지우지 않으며, 본문 대신 원문 목록(`sources`), 참조(`source_refs`), 판정(`finding`), 통과 여부(`comparison_passed`), 근거 줄 번호(`source_lines`, `first_line`), 평가자(`evaluator`)만 남깁니다.
- `finding`과 `comparison_passed`의 짝(`preserved`→`true`, `omission`/`error`→`false`, `unknown`→`null`)과 비어 있지 않은 같은 길이의 JSON 배열(`sources`, `source_refs`, `source_lines`)을 DB 제약과 Python 코드에서 함께 검사합니다.
- 저장할 때 가장 낮은 저장 판본인지 확인하고, 원문마다 업로드 ID·파일 번호·해시와 참조의 네임스페이스·원문 ID·revision을 같은 업로드 행에서 대조합니다.
- 되돌려야 할 때는 앱 코드를 내린 뒤 `original_comparisons` 표를 제거합니다. 이미 쌓인 원문 비교 기록이 사라지므로 필요하면 먼저 [백업](#백업)합니다.

## 업로드 기록 보기
[`uploads.py`](../src/adapters/uploads.py)가 올린 파일마다 `uploaded_files`에 한 줄씩 남깁니다. 컬럼과 규칙은 [공통 스키마](schema.md#업로드한-파일)에 있습니다. 본문은 저장하지 않고 해시(`sha256`)만 남깁니다.

```bash
docker compose exec db psql -U postgres -d reelforge -c "select file_number, file_name, status, failure_reason, sharing, source_id, original_upload_id from uploaded_files where upload_id = '업로드 ID' order by file_number"
```

지난 업로드 결과는 화면의 **업로드 기록** 메뉴([`upload-history.tsx`](../web/app/upload-history.tsx))에서 최신순으로 봅니다. API는 [`upload_history.py`](../src/reelforge/upload_history.py)에 있습니다.

| 요청 | 누가 | 보이는 기록 |
|---|---|---|
| `GET /uploads/history` | 팀원, 팀장 | 본인이 올린 것 |
| `GET /admin/uploads` | 설정을 켠 서버의 팀장 | 모든 사람이 올린 것 |

- **팀장도 기본으로는 본인 기록만 봅니다.** 서버의 `.env`에 `UPLOAD_HISTORY_ADMIN_ALL=true`를 적고 다시 켜야 팀장 화면에 **모든 사람 기록 보기** 버튼이 나옵니다. 비어 있거나 `true`가 아닌 값이면 꺼진 것으로 보고 `GET /admin/uploads`는 팀장에게도 `403`입니다. 팀이 권한 표와 #101의 완료 기준을 확정한 뒤에 켭니다.
- 업로드마다 ID, 올린 사람의 이름, 올린 시각과 파일별 순번·이름·상태·실패 이유를 줍니다. 원문 본문, 이메일, 원문 번호, 해시, Drive 파일 ID는 주지 않습니다.
- 올린 지 1년이 지난 업로드는 두 요청 모두에서 숨깁니다. **DB의 기록과 Drive의 원문은 지우지 않습니다.** 수정판을 올릴 때 고르는 원문 목록에도 그대로 나옵니다.
- 한 번에 업로드 20개까지 줍니다. 임시로 정한 값입니다. 더 있으면 답의 `next`를 다음 요청의 `before`에 넣습니다. 볼 수 없는 업로드를 `before`에 넣으면 없는 ID와 똑같이 `404`입니다.
- 로그인하지 않았으면 `401`, 승인 전이거나 팀원이 `GET /admin/uploads`를 부르면 설정과 관계없이 `403`입니다. 읽는 사이에 로그아웃했거나 권한을 잃어도 같습니다.

| 함수 | 언제 부르나 |
|---|---|
| `add` | 파일을 받은 직후. 한 번에 올린 파일을 모두 넘깁니다. `.md`가 아니면 `FAILED`로 남깁니다 |
| `saved`, `failed`, `unsaved` | Drive 저장이 끝났을 때, 저장을 시도할 수 없는 파일일 때, 저장 요청이 오류로 끝났을 때. `unsaved`는 작업 기록(`external_resources`)을 보고 저장되지 않은 것이 분명하면 `FAILED`, 아니면 `PENDING`으로 적습니다. 같은 원문을 다시 올린 줄도 함께 바뀝니다. 실패 이유는 다른 사람에게도 보여서 정해진 문구만 남기고, 자세한 오류는 부르는 쪽이 로그에 남깁니다 |
| `outcomes` | 저장을 마친 뒤 올린 사람에게 결과를 돌려줄 때. `results`와 같은 결과에 원문 정보를 붙여 한 번에 읽습니다. 화면에는 결과만 보냅니다 |
| `results` | 결과만 다시 볼 때. `upload_id`와 로그인한 사용자 ID가 모두 맞는 행의 파일 순번·이름·상태·실패 사유만 돌려줍니다. 다른 사용자의 업로드는 빈 목록입니다. 지난 업로드를 보는 화면은 `upload_history.py`를 쓰므로, 이 함수는 테스트에서만 부릅니다 |
| `find` | 원문 번호로 파일과 지금의 공유 여부를 찾을 때. 공유 여부는 바뀔 수 있으므로 외부로 보내기 전에 매번 다시 부릅니다 |
| `originals` | 고친 파일을 올릴 때 고를 본인 원문 목록을 최근 것부터 보여 줄 때. 이름·판본과 연결된 `topic_id`는 가장 최근 판본의 값이며, 삭제된 원문(`deleted_at`)은 제외하고, 같은 시각이면 원문 번호가 큰 것부터 돌려줍니다 |
| `latest_for_topic` | 대주제(`topic_id`)에 속한 원문별 최신 판본 목록을 읽을 때. 삭제·금지·실패·대기 행도 포함하므로 호출부가 이후 조건을 확인합니다 |
| `latest_for_source` | 원문 하나의 최신 판본을 찾을 때 |
| `topic_changes` | `change_id` 이후에 추가·공유 변경·저장 상태 변경·연결 변경·삭제가 일어난 `topic_id`를 순서대로 읽을 때. `learning_topic_changes` 기록은 트랜잭션의 마지막 쓰기에서 표 잠금(`SHARE ROW EXCLUSIVE`)으로 직렬화하므로 높은 `change_id`가 낮은 ID보다 먼저 커밋되지 않습니다 |
| `assign_topic` | 기존 원문의 모든 판본과 같은 바이트를 가리키는 중복 참조 행에 등록된 대주제를 연결하거나 다른 대주제로 옮길 때. 소유자 또는 관리자(`is_admin=True`)만 허용하며 변경 전·후 `topic_id`를 `learning_topic_changes`에 남깁니다 |
| `delete_source` | 소유자 또는 관리자(`is_admin=True`)가 원문의 모든 판본과 같은 바이트를 가리키는 중복 참조 행에 `deleted_at = now()`를 기록해 논리 삭제할 때. 영향받은 `topic_id`를 `learning_topic_changes`에 남깁니다 |

- 원문 번호는 `upload`, `S01`, `r1` 모양으로 발급합니다. 내용이 같은 파일을 다시 올리면 새 번호를 만들지 않고 처음 줄을 가리킵니다.
- 응답을 받지 못해 다시 부를 때는 같은 `upload_id`를 씁니다. 줄이 늘지 않습니다. 다른 사람이나 다른 파일, 다른 수정 대상, 다른 대주제에 쓰면 거절합니다. 이미 다른 원문으로 등록한 내용을 수정본으로 올리거나 같은 바이트를 다른 대주제로 올려도 거절합니다. 모두 `UploadConflict`이고 새 줄이 남지 않으며, `POST /uploads`는 저장 장애(500)와 구분해 409로 답합니다.
- `user_id`는 로그인한 사용자의 서버 측 인증 정보에서 가져옵니다. `uploaded_by`와 `sharing_decided_by`는 `users.user_id`를 참조합니다. 공유 여부는 올린 사람이 직접 확인했을 때만 `ALLOWED`나 `FORBIDDEN`으로 넘기고, 아니면 `UNKNOWN`입니다.

### 원문의 Notion Document ID

원문 번호(`S01`)는 DB마다 따로 발급합니다. 팀이 같이 쓰는 Notion Documents에서 다른 DB의 원문과 겹치지 않게, RAW 행의 `Document ID`는 아래처럼 정합니다. 업로드 기록의 번호와 저장한 Markdown은 바뀌지 않습니다.

| 이 DB의 작업 기록(`external_resources`) | `Document ID` |
|---|---|
| 그 원문의 어느 판본이든 예전 ID로 `SENT`, `DONE`, `UNKNOWN` | `SRC::upload::S01` (기존 행, 링크, 다음 판본까지 그대로) |
| 없거나 `PENDING`(보낸 적 없음)뿐 | `SRC::upload::S01::{16자리}` |

16자리는 첫 판본 업로드 행의 `upload_id`와 `file_number`의 SHA-256 앞부분입니다. DB를 복제하거나 옮겨도 같습니다. 기존 번호를 다시 발급하거나 기존 Notion 행과 Drive 파일을 고치지 않습니다.

DB, Notion, Drive가 맞는지는 아래로 확인합니다. 세 곳에 쓰지 않으며 파일 이름과 올린 사람은 출력하지 않습니다. 원문마다 Notion 조회를 쓰므로 조회 한도가 있으면 원문 ID를 지정합니다. 끝난(`DONE`) 작업은 P04 저장 검증과 같이 기록한 페이지 ID, 데이터 소스, 저장 값 해시, 이전 판본 연결까지 대조합니다. 다르거나, 지정한 원문 ID가 이 DB에 없으면 `점검 필요`로 표시하고 종료 코드 1을 냅니다.

```bash
uv run python scripts/check_source_ids.py S01
```

#### 다른 DB의 행과 겹쳐 `UNKNOWN`이 된 원문

예전 코드가 `SRC::upload::S01`로 등록하려다 다른 DB의 행을 만나면 작업 기록이 `UNKNOWN`으로 남고, 새 코드도 계속 멈춥니다. **기본은 `UNKNOWN`을 그대로 두는 것입니다.** `UNKNOWN`에 페이지 ID가 없다는 것은 외부 생성 결과를 확인하지 못했다는 뜻일 뿐, Notion의 기존 행이 남의 것이라는 뜻이 아닙니다. 점검 결과만으로는 지우지 않습니다.

원장 복구는 **운영 DB를 고치는 일이라 아래 근거를 모두 갖추고 팀 승인을 받은 뒤** 사람이 합니다. 하나라도 확인할 수 없으면 `UNKNOWN`을 유지합니다.

1. 이 DB를 쓰는 실행 서버와 관련 실행을 모두 멈춥니다. 복구를 마칠 때까지 다시 켜지 않습니다.
2. 점검을 다시 실행해 예전 ID가 `작업 기록 UNKNOWN, Notion 다른 파일의 행`인지 확인합니다. `UNKNOWN(페이지 ID 있음)`, `읽지 못함`(행이 여러 개, 휴지통 등), `행 없음`, `일치`이면 지우지 않습니다.
3. 그 행이 다른 작업의 것임을 생성 이력으로 확인합니다.
   - 다른 DB의 `external_resources`에 그 페이지 ID로 끝난(`DONE`) 작업이 있고, 행의 `Drive File ID`가 그 DB의 파일이어야 합니다.
   - 이 DB 작업의 `sent_at` 뒤에 이 DB의 파일로 만든 행이 Notion(휴지통 포함)에 없어야 합니다. 페이지의 생성 시각과 변경 이력도 대조합니다.
4. 같은 원문의 예전 ID 작업 기록에 `DONE`이나 `SENT`가 없는지 확인합니다. 있으면 지우지 않습니다.
5. 확인한 근거와 지울 행의 내용을 남기고 DB를 백업한 뒤, 해당 행만 지웁니다. `UNKNOWN`인 판본마다 `v1`을 바꿔 실행하고, 지운 행이 1개가 아니면 되돌립니다.

```sql
delete from external_resources
 where status = 'UNKNOWN' and external_id is null and operation_key = 'notion:documents:SRC::upload::S01:v1';
```

6. 점검을 다시 실행해 상태를 확인한 뒤 실행 서버를 켜고, 멈췄던 등록을 다시 실행합니다. 새 ID로 행이 만들어지면 점검을 한 번 더 실행합니다.

알려진 한계:

- 정제본의 `TIL-{분류}-{번호}`도 DB마다 발급합니다. 두 DB의 정제본 ID가 같으면 다른 내용을 덮어쓰지 않고 멈추며, 이 절의 방법으로는 풀리지 않습니다.
- `external_resources` 없이 업로드 기록만 옮긴 DB는 예전에 만든 행을 알아보지 못해 새 ID의 행을 하나 더 만듭니다. 두 표는 함께 옮깁니다.
- 예전 ID로 등록한 뒤 복제한 두 DB가 같은 원문을 각각 고치면 새 판본은 여전히 겹쳐 멈춥니다.
- 같은 DB를 쓰는 실행 서버는 함께 새 코드로 바꿉니다. 예전 코드는 예전 ID로 행을 만듭니다.

### 학습 질문 등록과 원문 연결 (`0015_learning_topics.sql`, 이후 `0021`로 대체)

> 이 절은 `0015_learning_topics.sql` 도입 당시의 자유 입력 질문 모델을 기록한 이력입니다. 현재 운영 구조는 [대주제 단일 체계 통일 (`0021_category_topics.sql`)](#대주제-단일-체계-통일-0021_category_topicssql)이 대체하며, `create`, `validate_new`, `TopicConflict`와 `question` 필수·고유 제약은 제거되었습니다.

- 당시 [`learning_topics.py`](../src/adapters/learning_topics.py)는 공개 학습 질문(`learning_topics`)을 조회(`list_topics`, `find`, `get`)하고 동시 호출에 안전하게 등록(`create`)했습니다. 질문은 앞뒤 공백을 제거한 1~500자이며, 대주제는 `docker`, `agent-design`, `langgraph`, `rag`, `testing`, `n8n`, `cicd`, `streamlit`만 허용했습니다. 같은 질문이 다른 대주제로 이미 등록돼 있으면 `TopicConflict`(409)를 냈습니다.
- `0015_learning_topics.sql`을 적용하면 기존 `uploaded_files` 행은 모두 `topic_id = NULL`로 보존됩니다. `.md`가 아닌 파일은 입력 형식과 존재 여부만 확인하고 새 행을 만들지 않으며 `topic_id = NULL`로 남겼습니다.
- 도입 당시 API는 `GET /uploads/topics`(공개 질문 목록, `Cache-Control: no-store`), `POST /uploads/originals/{source_id}/topic`(본인·관리자 기존 원문 연결), `POST /uploads`의 `topics`(수정판이 아닐 때 파일별 기존 `topic_id` 또는 새 `question`+`category` JSON 목록)를 제공했습니다.
- `0015`만 단독으로 되돌릴 때는 앱 코드를 이전 판으로 내린 뒤 `learning_topic_changes`, `uploaded_files_topic_id`, `uploaded_files.topic_id`, `learning_topics`, `learning_topic_ids` 순서로 제거하는 절차를 썼습니다. `uploaded_files`의 기존 행과 다른 컬럼은 그대로 남지만, 매핑과 변경 이력은 사라지므로 먼저 [백업](#백업)합니다.

### 변경 질문 탐지와 완료 커서 (`0016_topic_discovery.sql`)

> `0021_category_topics.sql` 적용 이후 [`topic_discovery.py`](../src/reelforge/topic_discovery.py)는 자유 입력 질문이 아니라 8개 고정 대주제 슬러그(`topic_id = category`) 단위로 변경을 탐지합니다.

- `0016_topic_discovery.sql`은 `uploaded_files.deleted_at`(nullable `timestamptz`, 기존 행은 `NULL` 보존)과 `learning_topic_discoveries(topic_id, completed_change_id, updated_at)`, `learning_topic_runs(run_id, topic_id, dedup_key)`를 추가합니다.
- [`topic_discovery.py`](../src/reelforge/topic_discovery.py)는 `learning_topic_changes`에서 `max(change_id) > coalesce(completed_change_id, 0)`인 대주제만 골라 `latest_for_topic`으로 원문별 최신 판본을 읽습니다. 최신 판본이 삭제(`deleted_at`)·공유 금지(`FORBIDDEN`/`UNKNOWN`)·저장 실패/대기(`status <> 'SAVED'`)·Drive ID 누락이면 과거 허용 판본으로 대체하지 않고 제외하며, 남은 유효 원문이 없는 빈 주제는 빈 배치를 만들지 않습니다.
- `completed_change_id`는 `mark_topic_completed()`가 `greatest(...)`로 단조 증가시키되 실제 종료 상태(`PUBLISHED`, `DISCARDED`, `COMPENSATED`)일 때만 올립니다. `FAILED`나 대기 상태(`HELD`, `PENDING_APPROVAL` 등)에서는 커서를 올리지 않습니다.
- `topic_run_id()`는 시작하기 전에 실행 ID와 원문 구성을 `learning_topic_runs`에 적습니다. 같은 구성의 끝나지 않은 실행이 있거나 마지막으로 끝난 실행의 구성이 같으면 그 실행을 다시 써서 중복 시작을 막습니다. 마지막으로 끝난 실행과 구성이 다르면 예전에 끝난 구성이라도 새로 실행합니다.
- 일시 오류로 `FAILED`가 된 실행은 다음 회차에 이어 갑니다. 사람의 확인이나 승인을 기다리는 실행은 자동으로 잇지 않습니다.
- 되돌려야 할 때는 앱 코드를 내린 뒤 `learning_topic_runs`, `learning_topic_discoveries`와 `uploaded_files.deleted_at`을 제거합니다. 완료 커서와 논리 삭제 시각이 사라지므로 필요하면 먼저 [백업](#백업)합니다.

### 대주제 단일 체계 통일 (`0021_category_topics.sql`)

- [`0021_category_topics.sql`](../src/adapters/migrations/0021_category_topics.sql)은 TIL 분류·묶기 단위를 8개 고정 대주제 슬러그(`docker`, `agent-design`, `langgraph`, `rag`, `testing`, `n8n`, `cicd`, `streamlit`)로 통일하며 `topic_id = category`를 강제합니다. 기존 `0001`~`0020` 파일은 그대로 둡니다.
  - `learning_topics`에서 `learning_topics_question_key`와 `learning_topics_question_check` 제약을 지우고 `question`의 `NOT NULL`을 풀어, 8개 고정 행(`topic_id = category`, `question = NULL`)을 삽입(`on conflict (topic_id) do nothing`)합니다.
  - 기존 `topic_id <> category` 행을 가리키던 `uploaded_files`, `learning_topic_changes`, `learning_topic_runs`의 `topic_id`를 해당 `category`로 옮깁니다.
  - `learning_topic_discoveries`는 `greatest(completed_change_id)`·`greatest(updated_at)`으로 대주제별 커서를 병합한 뒤 기존 질문 기준 행을 삭제합니다. 새 `learning_topic_changes` 재탐지 행은 여러 `topic_id`의 업로드가 한 대주제로 병합됐거나 미완료 구 변경(`max(change_id) > coalesce(completed_change_id, 0)`)이 있는 대주제에만 남겨, 이미 끝난 단일 질문 주제가 중복 재실행되지 않게 합니다.
  - `topic_id <> category`인 구 `learning_topics` 행을 삭제한 뒤 `topic_id` 기본값 시퀀스를 제거하고 `learning_topics_topic_id_matches_category check (topic_id = category)`를 추가합니다.
  - 같은 대주제의 여러 원문 중 한 질문만 정제하고 나머지를 `changes("분리")`로 남긴 경우를 이어서 처리하기 위해 `learning_topic_pending_splits(topic_id, change_id, parent_run_id, source_refs, updated_at)` 표를 추가합니다. `DISCARDED`(H00/H01 등 반려)와 `COMPENSATED` 종료도 분리된 원문의 `learning_topic_pending_splits`를 유지하며, 완료 원장만 있고 체크포인트를 확인할 수 없으면 커서를 올리지 않습니다(fail-closed).
- **적용 전 미완료 실행 확인(필수):** `0021_category_topics.sql`은 구 `learning_topics` 행(`topic_id <> category`)에 연결된 미완료 실행(`PUBLISHED`, `DISCARDED`, `COMPENSATED` 외 상태)이 `learning_topic_runs`, `til_evaluations`+`document_registry`, `til_adoptions`+`document_registry` 중 하나라도 남아 있으면 표를 바꾸지 않고 예외로 중단합니다. 적용 전에 아래 조회로 대상 실행을 확인하고 기존 코드에서 `H00` 확인·재개·종료를 마친 뒤 `0021`을 적용합니다.

```sql
select distinct t.topic_id, r.run_id, coalesce(w.status, 'DRAFT') as status
from learning_topics t
join learning_topic_runs r on r.topic_id = t.topic_id
left join workflow_runs w on w.run_id = r.run_id
where t.topic_id <> t.category
  and coalesce(w.status, 'DRAFT') not in ('PUBLISHED', 'DISCARDED', 'COMPENSATED')
union
select distinct t.topic_id, e.run_id, w.status
from learning_topics t
join document_registry dr on dr.topic_id = t.topic_id
join til_evaluations e on e.document_id = dr.document_id
join workflow_runs w on w.run_id = e.run_id
where t.topic_id <> t.category
  and w.status not in ('PUBLISHED', 'DISCARDED', 'COMPENSATED')
union
select distinct t.topic_id, a.run_id, w.status
from learning_topics t
join document_registry dr on dr.topic_id = t.topic_id
join til_adoptions a on a.document_id = dr.document_id
join workflow_runs w on w.run_id = a.run_id
where t.topic_id <> t.category
  and w.status not in ('PUBLISHED', 'DISCARDED', 'COMPENSATED');
```
- [`learning_topics.py`](../src/adapters/learning_topics.py)는 `CATEGORY_CODES`와 `CATEGORIES`의 단일 기준(SSOT)입니다. `Topic`은 `(topic_id, category)`만 가지며 `create()`, `validate_new()`, `TopicConflict`는 제거되었습니다. `validate_category()`가 등록된 슬러그를 검사하고, `list_topics()`는 `CATEGORIES` 정의 순서로 8개 행을 돌려줍니다. `uploads.NewFile`에서도 `question`과 `category` 필드를 제거했고, `revises` 업로드 시 원문의 `topic_id`를 이어받으며 `revises`와 `topic_id`를 함께 주면 `InvalidTopic`으로 거절합니다.
- [`upload_api.py`](../src/reelforge/upload_api.py)의 `GET /uploads/topics`는 정해진 순서의 8개 `{topic_id, category}` 목록(`Cache-Control: no-store`)을 돌려줍니다. `POST /uploads`는 `revises`가 없을 때 `topics` JSON 배열의 각 항목을 `{"topic_id": "<category>"}`만 허용하며, 자유 입력 `question`+`category`나 미등록 슬러그는 `422`로 거절합니다. `POST /uploads/originals/{source_id}/topic`은 소유자나 관리자가 기존 원문(모든 판본과 중복 참조 행 포함)을 등록된 대주제 슬러그에 연결·이동할 때 쓰며, 잘못된 형식·미등록 대주제는 `422`, 없는 원문·주제는 `404`로 답합니다.
- **되돌리기 주의사항:** `0021_category_topics.sql`은 구 `learning_topics` 행(`topic_id <> category`)과 질문 문구·질문별 매핑을 대주제 단위로 병합한 뒤 삭제하므로, 적용 후에는 SQL 제약만 되돌려도 삭제된 질문 목록과 원문별 구 `topic_id` 매핑을 복원할 수 없습니다. 되돌려야 하면 반드시 적용 전에 [백업](#백업)한 덤프로 복구한 뒤 앱 코드를 이전 판으로 내립니다.

화면, API, Drive 저장은 [TIL 올리기](screens.md#til-올리기)에 있습니다. 고친 파일은 `NewFile.revises`에 본인이 처음 등록한 원문 ID를 넣어 올리면 같은 `source_id`의 다음 판본(`r2`, `r3`, …)으로 등록합니다. 기존 판본의 파일 ID와 해시는 바꾸지 않고, 앞선 판본 중 하나라도 `FORBIDDEN`이면 새 판본과 뒤 판본도 `FORBIDDEN`을 이어받습니다(뒤 판본을 금지해도 앞선 판본은 바꾸지 않습니다). API는 `GET /uploads/originals`로 고를 원문을 돌려주고 `POST /uploads`의 `revises`로 받습니다. 화면에서 고르는 연결은 #45에서 이어서 합니다. 등록한 뒤 공유 여부만 따로 바꾸는 기능도 없습니다. 확인하지 않은(`UNKNOWN`) 원문은 같은 파일을 다시 올린 다른 사람도 `ALLOWED`로 바꿀 수 있습니다. 그 뒤 처음 올린 사람이 직접 허용하면 확인한 사람이 그 사람으로 바뀝니다. 이 경우 P01을 연결하기 전에 확인할 전송 권한은 [공통 스키마의 공유 여부 확인](schema.md#업로드한-파일)에 정리했습니다.

## 영상과 게시 기록 보기
[`videos.py`](../src/adapters/videos.py)가 세 표에 남깁니다. 컬럼의 기준은 [공통 스키마](schema.md#영상)에 있습니다. 저장하고 조회하는 코드까지만 있고, 아직 부르는 노드가 없어 실제로 돌려도 행이 생기지 않습니다.

- `videos`: 영상 버전마다 한 줄. 다시 만들면 새 줄이 생기고 이전 줄은 남습니다.
- `review_records`: 영상을 승인하거나 반려한 답마다 한 줄. 누가 언제 정했는지와 반려 이유가 있습니다.
- `publications`: 예약을 시도한 실행마다 한 줄. 예약 전이면 줄이 없습니다.

```bash
docker compose exec db psql -U postgres -d reelforge -c "select review_round, video_version, decision, reviewer_id, reviewed_at, reason from review_records where run_id = '실행 ID' order by review_round"
docker compose exec db psql -U postgres -d reelforge -c "select status, buffer_post_id, scheduled_at, published_at, permalink from publications where run_id = '실행 ID'"
```

| `publications.status` | 뜻 |
|---|---|
| `SCHEDULED` | 예약됨 |
| `PUBLISHED` | 게시됨. `published_at`이 비어 있으면 실제 게시 시각을 아직 모르는 것입니다. 예약 시각은 아래를 봅니다 |
| `FAILED` | 게시되지 않음 |
| `UNKNOWN` | 예약이나 게시가 됐는지 몰라 사람이 확인해야 함 |

지정한 시각으로 승인하면 예약 시각은 `review_records.publish_at`입니다. 바로 올리기(`review_records.publish_asap`이 참)면 `publish_at`은 승인한 때이고 예약 시각은 없습니다. `publications.scheduled_at`(게시 요청 시각)과 `publications.asset_id`(올린 영상 자산 ID)는 요청 전 마지막 확인 바로 앞에 적습니다. 그 확인에서 거절되면 보내지 않고도 값이 남으므로, 값만으로 요청을 보냈다고 보지 않습니다. 응답을 잃으면 이 자산 ID로 게시물을 다시 찾습니다([`0024_publication_time.sql`](../src/adapters/migrations/0024_publication_time.sql)).

팀장이 화면에서 예약을 취소하거나 시각을 옮기면 `booking_changes`에 한 줄씩 남습니다([`0022_booking_changes.sql`](../src/adapters/migrations/0022_booking_changes.sql)). 옮긴 시각은 여기와 노션 카드에 있고, `review_records.publish_at`은 승인한 시각 그대로입니다. 컬럼의 뜻은 [게시 상태](schema.md#게시-상태), 처리 순서는 [예약 바꾸기](screens.md#예약-바꾸기)에 있습니다. 읽고 쓰는 코드는 [`bookings.py`](../src/adapters/bookings.py)입니다.

```bash
docker compose exec db psql -U postgres -d reelforge -c "select action, publish_at, actor, created_at, done_at from booking_changes where run_id = '실행 ID' order by change_id"
```

되돌릴 때는 앱 코드를 먼저 내립니다. 표는 남겨 두어도 됩니다. 지우면 누가 예약을 바꿨는지가 사라지므로 먼저 [백업](#백업)합니다.

부르는 쪽이 지킬 것:
- 영상 검수의 답은 다시 만든 영상이 State를 덮기 전에 저장합니다. `answers`에는 어느 영상에 답했는지가 없어 나중에 채울 수 없습니다.
- `review_round`에는 `answers`에서 `H02` 답만 센 순번을 넣습니다. State의 `review_round`는 `H00`과 `CONFIRM`의 답도 셉니다.
- 실행 하나에 영상 ID는 하나이고, 버전은 1부터 빠짐없이 올립니다. 콘티는 같은 실행의 것이어야 합니다.
- 콘티가 `STORED`이고 `CLEAR`인지는 [제작하기 전에](schema.md#콘티와-평가) 확인합니다. `add_video()`는 이미 만든 영상을 남기는 것이라 두 값을 보지 않습니다.
- 예약할 때는 아래 순서를 지킵니다. 승인한 뒤 영상, 문구, 채널, 게시 시각이 바뀌었거나 저장한 승인 해시가 다르거나, 이미 예약을 시도했으면 `can_book()`이 거짓입니다.
  1. `resources.claim("buffer", "post", request.digest(), 1, content_hash=request.digest(), run_id=request.run_id)`로 [`external_resources`](schema.md#콘티-저장과-수정)에 작업을 맡습니다. 같은 승인으로 동시에 온 요청은 하나만 맡습니다.
  2. `can_book()`을 확인합니다.
  3. `save_publication(request, "UNKNOWN")`을 먼저 남깁니다. 여기서 승인을 다시 확인합니다. 보낸 뒤 결과를 적기 전에 멈춰도 다시 승인받아 또 예약하지 않습니다.
  4. `resources.mark_sent()` 뒤에 Buffer에 예약하고, 결과를 `save_publication()`으로 적습니다.
- 게시를 확인한 뒤 다시 불분명해져도 `PUBLISHED`를 되돌리지 않습니다. 이때 무엇을 더 남길지는 아직 정하지 않았습니다.
- 한 실행에 게시 기록은 하나입니다. 게시물이 만들어지기 전에 거절된 기록만 `publication_retries`로 옮기고(`scheduled_at`, `asset_id`도 함께) [새 승인으로 다시 예약](screens.md#예약-바꾸기)합니다. 이전 승인과 작업 기록은 지우지 않습니다. 예약된 게시물이 게시에 실패한 뒤 다시 예약할지는 [아직 정하지 않았습니다](storyboard/flow-nodes-state.md#아직-안-정한-것).

## 표를 추가하거나 바꾸기
1. `src/adapters/migrations/`에 다음 번호로 파일을 만듭니다. 예: `0014_이름.sql`
2. SQL을 적습니다. 컬럼과 규칙은 [공통 스키마](schema.md)에서 정한 것을 따릅니다.
3. `src/adapters/migrate.py`의 `REQUIRED`에 파일 이름을 넣습니다. 배포에서 그 파일이 빠지면 DB에 연결하기 전에 멈춥니다. 넣지 않으면 테스트가 실패합니다.
4. 표를 읽고 쓰는 코드의 테스트는 먼저 `migrate.run()`을 부릅니다.
5. 적용해 보고 PR을 올립니다.

지킬 것:
- **`dev`에 머지된 파일은 고치거나 지우지 않습니다.** 바꿀 것이 있으면 다음 번호로 새 파일을 만듭니다.
- 번호는 빠지거나 겹치면 안 됩니다. 다른 PR이 같은 번호로 먼저 머지되면 내 파일의 번호를 올립니다.
- `if not exists`를 쓰지 않습니다. 모양이 다른 표가 이미 있어도 조용히 지나갑니다. 0001과 0002에만 예전 DB 때문에 들어 있습니다.
- `begin`, `commit`, `rollback`, `create index concurrently`를 쓰지 않습니다. 파일 하나를 한꺼번에 저장하거나 취소하도록, 이런 문장이 있으면 실행이 거절됩니다. 함수 본문의 `begin … end`는 써도 됩니다.
- 데이터를 지우거나 옮기는 SQL이면 PR에 적고, 적용하기 전에 아래처럼 백업합니다.

2026년 12월 28일 [#166](https://github.com/766min/Before_We_Reelforge/pull/166)이 병합될 때 업로드 SQL과 평가 SQL이 둘 다 `0009`를 사용하고 있었습니다. 병합된 `0009_uploads.sql`을 보존하고, [#168](https://github.com/766min/Before_We_Reelforge/pull/168)은 평가 SQL을 `0010_til_evaluations.sql`로 옮겨 병합했습니다. [#172](https://github.com/766min/Before_We_Reelforge/pull/172)가 병합된 뒤에도 이 평가 SQL은 [마이그레이션 폴더](../src/adapters/migrations/)와 `REQUIRED`에 각각 한 번씩 들어 있습니다.

## 실패했을 때
실패한 파일은 전부 취소되고, 앞에서 끝난 파일과 원래 데이터는 남습니다. 원인을 고치고 같은 명령을 다시 실행합니다.

| 메시지 | 할 일 |
|---|---|
| `…sql을 적용하지 못했습니다` | 뒤에 나온 오류 종류를 보고 그 파일을 고칩니다. 이미 머지된 파일이면 데이터가 새 규칙에 맞는지 봅니다. |
| `0008_saved_answers.sql`에서 `UniqueViolation` | [실행별 응답 순번 중복](#응답-순번-중복-확인)을 확인합니다. 기존 기록을 임의로 삭제하지 마세요. |
| `0002_documents.sql`에서 `UniqueViolation` | 한 Drive 파일을 여러 버전에 적은 데이터가 있습니다. 아래 명령으로 찾아 어느 버전의 파일인지 확인하고 바로잡습니다. |
| `DB에 적용한 파일과 지금 파일이 다릅니다` | 적용한 뒤 파일을 고쳤거나, 지웠거나, 번호를 바꿨거나, DB보다 오래된 코드로 실행한 것입니다. 파일을 되돌리거나 최신 `dev`를 받습니다. |
| `FeatureNotSupported` | 파일에서 `commit`, `rollback` 같은 문장을 지웁니다. |
| `이미 있는 표의 모양이 다릅니다` | 예전에 만든 표를 누가 고친 것입니다. 메시지의 "없는 것"과 "더 있는 것"을 보고 표를 맞춘 뒤 다시 합니다. |
| `SQL 파일이 없습니다` | 이미지나 배포한 폴더의 `src/adapters/migrations/`에 메시지에 나온 파일이 들어 있는지 봅니다. |
| `DuplicateTable` | 예전 `setup()`으로 이미 만든 표입니다. 컬럼과 규칙이 파일과 같은지, 데이터가 필요한지 먼저 봅니다. 내 컴퓨터의 DB이고 데이터가 필요 없으면 아래처럼 비웁니다. |
| `파일 번호가 겹치거나 빠졌습니다` | 내 파일의 번호를 다음 번호로 바꿉니다. |
| `다른 곳에서 표를 만드는 중입니다` | 다른 실행이 끝난 뒤 다시 합니다. |
| `LockNotAvailable` | 앱이 표를 쓰고 있습니다. 잠시 뒤 다시 합니다. |

```bash
docker compose exec db psql -U postgres -d reelforge -c "select drive_file_id, array_agg(document_id || '@' || version) from document_versions group by 1 having count(*) > 1 and drive_file_id is not null"
```

### 응답 순번 중복 확인

`0007`까지 적용한 DB에서 [0008_saved_answers.sql](https://github.com/766min/Before_We_Reelforge/blob/1c00ca548eff9dea1b6a76eec08a7761f18b933c/src/adapters/migrations/0008_saved_answers.sql)을 적용하기 전에 아래 조회로 중복을 찾을 수 있습니다. 순번이 없는 일반 이벤트는 제외합니다.

```sql
SELECT run_id, answer_no, COUNT(*) AS records
FROM execution_events
WHERE answer_no IS NOT NULL
GROUP BY run_id, answer_no
HAVING COUNT(*) > 1;
```

결과가 없으면 [적용하기](#적용하기)로 돌아갑니다. 결과가 있으면 해당 실행의 체크포인트와 이력을 대조하고 [백업](#백업)한 뒤 담당자와 정리 방법을 결정하세요. 같은 순번에서 마지막 행만 남기면 실제로 반영된 결정을 잃을 수 있습니다. 중복이 남아 있으면 `0008` 적용이 취소되고 기존 행과 제약은 그대로 유지됩니다. [마이그레이션 테스트](../tests/adapters/test_migrate.py)에서 이 동작을 확인할 수 있습니다.

### 백업
컨테이너 안에 저장한 뒤 꺼냅니다. `backup.dump`에는 실제 데이터가 있으니 커밋하지 않습니다.

```bash
docker compose exec db pg_dump -U postgres -d reelforge -Fc -f /tmp/backup.dump
docker compose cp db:/tmp/backup.dump ./backup.dump
```

### 내 컴퓨터의 DB 비우기
브랜치를 옮겨 다니다 파일이 어긋났고, 안의 데이터가 필요 없을 때만 씁니다. **`reelforge` DB의 데이터가 모두 지워집니다.** `docker compose down -v`는 로그 같은 다른 볼륨까지 지우므로 쓰지 않습니다.

```bash
docker compose exec db dropdb -U postgres --force reelforge
docker compose exec db createdb -U postgres reelforge
uv run python -m adapters.migrate
```
