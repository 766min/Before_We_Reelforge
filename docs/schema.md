# 공통 스키마 제안 (BEF-28)

> **상태: 제안.** 민지와 서인이 승인하기 전에는 코드, DB 테이블, Notion 컬럼을 만들지 않는다.

TIL, 콘티, 평가, 영상, 게시 데이터를 주고받을 때 쓰는 이름과 형식이다.

- 바탕 자료: 데이터 저장 스키마 V1.1(이하 V1.1), 2026-12-24 회의록, [전체 플로우](storyboard/flow-nodes-state.md), [평가 기준](../evals/README.md)
- V1.1과 회의록은 저장소에 없는 팀 내부 자료다.
- 자료끼리 다르면 회의 결정과 그 뒤의 담당자 결정을 따르고, 다른 점을 4절에 적는다.
- "근거"는 이름과 뜻의 출처다. "제안"이면 자료에 없어서 새로 제안한 내용이다.
- V1.1에는 필수 여부가 없고 형식도 일부만 있다. "필수" 열 전체와 "1 이상의 정수", "소문자 16진수 64자" 같은 세부 형식은 제안이다.
- "원본"은 그 항목의 기준값을 두는 곳이다.

## 1. 저장 위치

| 데이터 | 원본 | 사람이 보는 곳 | 상태 |
|---|---|---|---|
| 콘티 | Drive의 JSON 파일 | Drive의 Markdown 파일 | 성수 결정 (2026-12-24). 나중에 바뀔 수 있다 |
| 콘티의 ID, 버전, 파일 ID, 해시 | PostgreSQL 콘티 테이블 | Notion `Storyboards` | 성수 결정 (2026-12-24). 나중에 바뀔 수 있다 |
| 원문과 정제 TIL | Drive의 Markdown 파일 | Notion `Documents`에서 연결 | V1.1 |
| 영상 | Drive의 MP4 파일 | Notion `Publications`에서 연결 | V1.1 |
| 실행 상태, 확정된 승인 | PostgreSQL | Notion에 반영 | V1.1, 서인 확인 필요 |
| 업로드 결과, 실행 시각 설정 | PostgreSQL | 이용자·관리자 화면 | 제안 |
| 평가 상세 기록 | Langfuse | Langfuse | V1.1. 점수와 이유는 전체 플로우와 BEF-23에 따라 DB에도 남긴다 |

### 콘티 저장과 수정

Drive는 원본, PostgreSQL은 코드가 찾아보는 색인, Notion은 사람이 보는 화면이다. 버전 하나마다 Drive에 파일 두 개, PostgreSQL과 Notion에 행 하나씩을 만든다.

**PostgreSQL 콘티 테이블 (BEF-23).** 본문은 넣지 않는다.

| 컬럼 | 형식 | 필수 | 뜻 |
|---|---|---|---|
| `candidate_id` | 문자열 | 예 | 콘티 ID. 다른 실행의 콘티와도 겹치지 않는다 |
| `version` | 1 이상의 정수 | 예 | 콘티 버전. `candidate_id`와 묶어 중복 불가 |
| `content_sha256` | 소문자 16진수 64자 | 예 | JSON에 들어 있는 해시 |
| `status` | `RESERVED`, `STORED` | 예 | 버전만 등록했으면 `RESERVED`, Drive 저장까지 끝났으면 `STORED` |
| `drive_file_id` | 문자열 | `STORED`일 때 | JSON 원본의 Drive 파일 ID |

점수와 이유, 수정 횟수는 이 테이블에 넣지 않고 3절의 "콘티 평가 기록"과 "콘티 후보"에 저장한다. 탈락하거나 보류한 콘티도 남긴다.

**Notion `Storyboards`.** V1.1의 컬럼을 그대로 쓴다.

| 컬럼 | 넣는 값 | 근거 |
|---|---|---|
| `Candidate ID`, `Version` | 콘티 ID와 버전 | V1.1 |
| `Drive File ID` | **JSON 원본**의 파일 ID | 제안 |
| `Drive URL` | 사람이 읽을 **Markdown**의 링크 | 제안 |
| `Content Hash` | JSON에 들어 있는 `content_sha256` | 제안 |

**저장 순서**

1. AI가 쓴 콘티를 로컬 runtime 폴더에 파일로 먼저 남긴다. 다시 실행할 때는 새로 만들지 않고 이 파일을 쓴다.
2. PostgreSQL에 `candidate_id`, `version`, 해시를 `RESERVED`로 등록한다. 이미 있으면 해시를 비교해, 같으면 멈춘 곳부터 이어 하고 다르면 거절한다.
3. Drive에 JSON과 Markdown을 저장한다.
4. PostgreSQL 행에 JSON의 파일 ID를 적고 `STORED`로 바꾼다.
5. Notion 행을 만든다. 실패하면 이 단계만 다시 한다. 콘티는 이미 저장된 것으로 본다.

`RESERVED`에서 멈췄는데 로컬 파일도 Drive 파일도 없으면 다른 내용으로 덮어쓰지 않고 사람에게 알린다.

**외부 쓰기가 두 번 되지 않게 하는 규칙**

PostgreSQL의 중복 불가 조건은 DB 행만 막는다. Drive 파일과 Notion 행은 다음 규칙으로 막는다.

- JSON, Markdown, Notion 행마다 작업 키를 하나씩 정한다. 같은 콘티와 버전이면 다시 실행해도 같은 키가 나온다.
- 쓰기 전에 V1.1 `external_resources`의 `operation_key`에 키를 등록한다. 이 값은 중복될 수 없으므로 먼저 등록한 쪽만 쓰고, 나머지는 그 결과를 기다린다.
- 등록에는 만료 시각을 둔다. 만료되면 다른 쪽이 작업을 이어받고, 등록을 잃은 쪽은 새 요청을 보내지 않는다. 만료는 작업할 권한만 넘긴다. 이전에 보낸 요청이 실행되지 않았다는 뜻은 아니다.
- 외부 서비스에 요청을 보내기 직전에 보냈다는 기록을 남긴다. 이어받거나 응답을 받지 못했으면 다음처럼 처리한다.

| 상황 | 처리 |
|---|---|
| 보냈다는 기록이 없음 | 새로 쓴다 |
| 파일이나 행이 하나 있음 | 그것을 쓴다 |
| 보낸 기록은 있는데 파일이나 행이 보이지 않음 | 외부 서비스가 같은 키나 미리 정한 ID로 중복 생성을 막아 줄 때만 같은 값으로 다시 보낸다. 아니면 새로 만들지 않고 `UNKNOWN`으로 둔다 |
| 서비스가 요청을 분명히 거절했고, 결과를 모르는 이전 요청이 없음 | `PENDING`으로 되돌리고 다시 보낼 수 있다. 예: 요청이 너무 많아 거절됨 |
| 두 개 이상 있거나 확인할 수 없음 | `UNKNOWN`으로 둔다 |

- `UNKNOWN`은 `external_resources`의 `status` 값이다. 자동으로 다시 쓰지 않고 사람에게 알린다.
- 찾을 수 있도록 파일과 행에 콘티 ID와 버전을 남긴다.
- 보냈다는 기록은 자기 등록이 아직 유효할 때만 남길 수 있다. 기록에 성공한 쪽만 요청을 보낸다. 기록한 뒤 늦게 보내는 경우까지 막지는 못하므로, 이어받은 쪽은 위 표에 따라 새로 만들지 않는다.
- 이미 있는 파일이나 행을 쓸 때는 ID와 내용이 맞는지 확인한다. 다르면 `UNKNOWN`으로 둔다.
- Drive와 Notion이 중복 생성을 막는 기능을 제공하는지는 어댑터(BEF-36)를 만들 때 확인한다.

**`external_resources`**

V1.1의 컬럼에 위 규칙에 필요한 세 컬럼을 더한다.

| 컬럼 | 형식 | 필수 | 근거 |
|---|---|---|---|
| `resource_id` | 문자열 | 예. 중복 불가 | V1.1 |
| `run_id` | 문자열 | 6번 질문에서 확인 | V1.1 |
| `provider`, `resource_type` | 문자열 | 예 | V1.1 |
| `operation_key` | 문자열 | 예. 중복 불가 | V1.1 |
| `status` | `PENDING`, `SENT`, `DONE`, `UNKNOWN` | 예 | 이름은 V1.1, 값은 제안 |
| `claimed_by` | 문자열 | `PENDING`, `SENT`일 때 | 제안. 지금 작업하는 쪽 |
| `claim_expires_at` | 시각 | `PENDING`, `SENT`일 때 | 제안 |
| `sent_at` | 시각 | 요청을 보냈을 때 | 제안. 마지막으로 보낸 시각. 분명히 거절되어 `PENDING`으로 되돌릴 때만 비운다 |
| `external_id` | 문자열 | `DONE`일 때 | V1.1 |
| `parent_id`, `url`, `content_hash`, `version` | V1.1을 따른다 | 아니요 | V1.1 |
| `created_at`, `updated_at` | 시각 | 예 | V1.1 |

**수정할 때**

1. PostgreSQL에서 `candidate_id`와 이전 `version`의 `STORED` 행을 찾는다. 없으면 멈춘다.
2. `drive_file_id`로 JSON 원본을 받는다.
3. 내용으로 다시 계산한 해시, 파일의 `content_sha256`, PostgreSQL의 `content_sha256`이 모두 같은지 확인한다. 다르면 AI를 부르지 않는다.
4. 수정본은 `version`을 1 올려 새로 저장한다. 이전 파일과 행은 그대로 둔다.

- Markdown은 JSON에서 만든 사본이다. Markdown이나 Notion 값을 직접 고쳐도 콘티는 바뀌지 않는다.
- `content_sha256`은 파일 바이트가 아니라 JSON 내용의 해시다. 계산은 [`pilot.py`](../src/storyboard/pilot.py)의 `_content_sha256`이 한다.

## 2. ID와 버전 규칙

| 대상 | 규칙 | 근거 |
|---|---|---|
| 정제 TIL | `document_id`는 `TIL-{대주제 코드}-{3자리 이상 순번}`. 예: `TIL-DOC-001` | V1.1 |
| TIL의 한 버전 | `{document_id}@{version}`. 예: `TIL-DOC-001@1` | 전체 플로우의 표기 |
| 사실 하나 | `{document_id}@{version}#{번호}`. 예: `TIL-DOC-001@1#3` | 전체 플로우의 표기 |
| 원문 | `source_namespace`, `source_id`, `revision`을 묶어 구분한다 | V1.1 |
| 버전 | 1 이상의 정수. 내용이 바뀌면 1 올린다 | V1.1 |
| 원문의 `revision` | 문자열. 숫자 `version`과 다른 값이다. 예: `r2` | V1.1 |
| 삭제한 ID | 다시 쓰지 않는다 | V1.1 |

시각은 시간대를 포함하고, 외부 서비스의 ID는 문자열로 둔다.

## 3. 데이터별 항목

### 업로드한 파일

V1은 `.md` 파일만 받는다. 화면에는 저장 여부, 들어온 파일 수, 실패 사유를 보여 준다 (12/24 회의). 파일 하나에 행 하나를 만들고, 파일 수는 같은 `upload_id`의 행을 센다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `upload_id`, `file_number` | 문자열, 1 이상의 정수 | 예. 둘을 묶어 중복 불가 | PostgreSQL | 제안 |
| `file_name` | 문자열 | 예 | PostgreSQL | 제안 |
| `status` | `PENDING`, `SAVED`, `FAILED` | 예 | PostgreSQL | 회의의 저장 여부 |
| `failure_reason` | 문자열 | `FAILED`일 때 | PostgreSQL | 회의의 실패 사유 |
| `sharing` | `ALLOWED`, `FORBIDDEN`, `UNKNOWN` | 예. 기본값은 `UNKNOWN` | PostgreSQL | 제안. 외부 공유를 허용했는지 |
| `drive_file_id`, `sha256` | 문자열, 소문자 16진수 64자 | `SAVED`일 때 | Drive | 제안 |
| `uploaded_by`, `uploaded_at` | 문자열, 시각 | 예 | PostgreSQL | 제안 |

`.md`가 아닌 파일은 `FAILED`로 남기고 이유를 적는다. 저장한 파일을 아래 "원문 참조"와 연결하는 방법은 TIL 템플릿(#52)을 받은 뒤 정한다.

### 원문 참조

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `source_namespace` | 문자열 | 예 | 원문을 등록한 시스템 | V1.1 |
| `source_id` | 문자열 | 예 | 원문을 등록한 시스템 | V1.1 |
| `revision` | 문자열 | 예 | 원문을 등록한 시스템 | V1.1 |
| `location` | 문자열 | 예 | 정제 TIL | V1.1 |

### 정제 TIL

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `document_id` | 2절의 형식 | 예 | ID 발급 테이블 (6절) | V1.1 |
| `version` | 1 이상의 정수 | 예 | ID 발급 테이블 (6절) | V1.1은 문서 원장과 Drive 파일 |
| `drive_file_id` | 문자열 | 예 | Drive | V1.1 |
| `sha256` | 소문자 16진수 64자 | 예 | Drive 파일로 계산 | V1.1 |

나머지 머리말(Frontmatter) 항목은 **템플릿 확인 전**이다. #52에서 TIL 템플릿과 JSON 스키마가 등록되면 채운다.

### TIL 평가 기록

[PR #53](https://github.com/766min/Before_We_Reelforge/pull/53)의 결과를 저장한다. 병합 전이라 이름이 바뀌면 여기도 고친다. 판정, 공유 허용, 채택은 서로 다른 값이라 하나로 합치지 않는다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `evaluation_id` | 문자열 | 예. 중복 불가 | PostgreSQL | 평가 코드 |
| `run_id`, `rubric_version`, `evaluator` | 문자열 | 예 | PostgreSQL | 평가 코드 |
| `document_id`, `version` | 2절의 형식 | 예 | PostgreSQL | 평가 코드의 `til_version`을 나눈 값 |
| `decision` | `READY`, `REJECT`, `HOLD` | 예 | PostgreSQL | PR #53 |
| `release` | `CLEAR`, `BLOCK` | 예 | PostgreSQL | PR #53 |
| `compared_evaluation_id` | 문자열 | 이전 판과 비교했을 때 | PostgreSQL | 제안. 이전 판의 평가 |
| `requests_resolved`, `facts_and_limits_preserved`, `new_errors`, `adopted` | 참 또는 거짓 | 이전 판과 비교했을 때 | PostgreSQL | PR #53 |
| `created_at` | 시각 | 예 | PostgreSQL | 제안 |

- 콘티에는 `adopted`가 참이고, 비교한 두 판의 `release`가 모두 `CLEAR`인 TIL만 넘긴다. `READY`만으로는 넘기지 않는다.
- 판마다 가장 최근 평가를 쓴다. 채택한 뒤 다시 평가해 `BLOCK`이 되거나 `READY`가 아니게 되면 이전 채택은 효력이 없다.
- 비교하는 두 판은 `run_id`, `document_id`, `rubric_version`이 같고 뒤의 `version`이 더 커야 한다. 업로드한 원문은 `document_id`가 없으므로 정제 초안과 그 뒤의 판을 비교한다.
- **공유 제한은 뒤의 모든 판에 이어진다.** 원문이나 이전 판 중 하나라도 공유 금지면 다음 판을 평가할 때마다 함께 넘겨 `BLOCK`이 되게 한다. PR #53은 비교하는 두 판만 확인하므로 이 값은 부르는 쪽이 넘겨야 한다.
- 원문의 `sharing`이 `ALLOWED`가 아니면 정제나 평가를 위해 외부 AI나 Langfuse로 보내기 전에 막는다.
- 초안에 고칠 것이 없으면 비교할 다음 판이 없어 `adopted`를 정할 수 없다. 이때의 처리는 16번 질문에서 정한다.
- 이미 처리한 글이면 평가하지 않으므로 이 기록을 만들지 않는다. PR #53은 이때 `SKIP`을 돌려준다.

### 콘티와 평가

콘티 본문의 항목과 `findings`, `requests`의 안쪽 모양은 코드를 따르며 여기에 옮겨 적지 않는다.

- 콘티: [`src/storyboard/pilot.py`](../src/storyboard/pilot.py)의 `SavedStoryboard`
- 평가: [`src/reelforge/evaluation/`](../src/reelforge/evaluation/)의 `StoryboardIdentity`, `EvaluationFindings`와 `scoring.py`의 `StoryboardScore`

**콘티 후보.** 수정 횟수처럼 버전이 아니라 후보 전체에 해당하는 값이다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `candidate_id` | 문자열 | 예. 중복 불가 | PostgreSQL | 콘티 코드 |
| `run_id`, `speaker_id` | 문자열 | 예 | PostgreSQL | 전체 플로우 |
| `revision_count` | 0 이상의 정수 | 예 | PostgreSQL | 전체 플로우. 평가에서 걸려 고친 횟수 |
| `technical_retry_count` | 0 이상의 정수 | 예 | PostgreSQL | 전체 플로우. 호출 실패로 다시 부른 횟수 |

`version`으로 수정 횟수를 짐작하지 않는다. 사람이 요청해 고쳐도 `version`은 오르지만 `revision_count`는 그대로다. 마스터가 쓴 횟수는 LangGraph State의 `master_revision_count`가 세고, 마스터 콘티의 `revision_count`는 올리지 않는다.

**콘티 평가 기록.** 평가 한 번에 행 하나를 만든다. 통과, 탈락, 보류를 모두 남기고 고치지 않는다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `evaluation_id` | 문자열 | 예. 중복 불가 | PostgreSQL | 평가 코드 |
| `run_id`, `candidate_id` | 문자열 | 예 | PostgreSQL | 평가 코드 |
| `version` | 1 이상의 정수 | 예 | PostgreSQL | 평가 코드. `candidate_id`와 묶어 1절의 콘티를 가리킨다 |
| `til_version`, `persona_version`, `template_version`, `rubric_version`, `selection_policy_version` | 문자열 | 예 | PostgreSQL | 평가 코드 |
| `evaluator` | 문자열 | 예 | PostgreSQL | 평가 코드 |
| `total` | 0~100의 정수 | 예 | PostgreSQL | 평가 코드. `HOLD`면 임시 점수다 |
| `decision` | `PASS`, `HOLD`, `REVISE`, `EXCLUDE` | 예 | PostgreSQL | 평가 코드 |
| `areas` | JSON. `facts`, `flow`, `visual`, `persona`, `common`의 점수 | 예 | PostgreSQL | 평가 코드 |
| `evidence_points` | 0, 5, 10 중 하나 | 예 | PostgreSQL | 평가 코드 |
| `gates` | JSON. 필수 조건 9개의 `YES`, `NO`, `UNKNOWN` | 예 | PostgreSQL | 평가 코드 |
| `fabricated_experience`, `fact_reversal` | 참 또는 거짓 | 예 | PostgreSQL | 평가 코드 |
| `findings`, `requests` | JSON 목록. 문제가 없으면 빈 목록 | 예 | PostgreSQL | 평가 코드. 점수를 깎은 이유와 고칠 점 |
| `created_at` | 시각 | 예 | PostgreSQL | 제안 |

- 근거 원문은 넣지 않는다. 대신 `findings`의 `evidence_refs`는 2절의 `{document_id}@{version}#{번호}` 형식으로 저장해 TIL을 찾을 수 있게 한다. 평가 코드는 `E01` 같은 짧은 번호도 받으므로, 저장하기 전에 바꾼다.
- 독립 평가의 `request_id`는 호출을, `evaluation_id`는 결과를 식별한다. [평가 모듈](../src/reelforge/evaluation/persona.py)은 호출 전에 고정한 요청 ID, 전체 입력의 `input_sha256`, 저장 콘티의 `content_sha256`을 응답과 호출자가 원장에서 읽은 기대값에 대조한다. 이 검증은 물리 테이블이나 새 열을 정의하지 않는다.
- 호출자가 전달하는 작성자 ID `author`는 입력 해시에 포함한다. 평가자는 작성자와 같은 식별 체계를 쓴다. 페르소나의 `speaker_id`로 작성자를 추정하지 않는다.
- 원문 근거는 결과의 근거 목록과 각 발견 문제 안에서 정규 참조로 변환한다. 별칭과 정규 참조가 겹치면 본문을 각각 검증한 뒤 처음 등장한 순서로 한 번만 남긴다. `board:s1.screen` 같은 콘티 관찰은 위치와 실제 문구를 확인하고, 저장 시 TIL 근거 목록에서 분리한다.

- 같은 콘티 버전을 여러 번 평가했으면 가장 최근 평가를 쓴다.
- 상세 기록은 Langfuse에 둔다.

### 콘티 선정

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `run_id` | 문자열 | 예 | PostgreSQL | V1.1 |
| `candidate_id` | 문자열 | 예 | PostgreSQL | V1.1 |
| `candidate_version` | 1 이상의 정수 | 예 | PostgreSQL | V1.1 |
| `evaluation_id` | 문자열 | 예 | PostgreSQL | 평가 코드 |
| `rubric_version`, `selection_policy_version` | 문자열 | 예 | PostgreSQL | 평가 코드 |
| `basis` | `SINGLE_PASS`, `HUMAN_CHOICE`, `ADMIN_OVERRIDE` | 예 | PostgreSQL | 제안 |
| `selected_by` | 문자열 | 사람이 골랐을 때 | PostgreSQL | 제안 |
| `role` | `USER`, `ADMIN` | 사람이 골랐을 때 | PostgreSQL | 회의의 두 권한 |
| `override_reason` | 문자열 | `ADMIN_OVERRIDE`일 때 | PostgreSQL | 제안 |
| `status` | `ACTIVE`, `STARTED`, `CLOSED` | 예 | PostgreSQL | 제안 |
| `selected_at` | 시각 | 예 | PostgreSQL | 제안 |

`basis`는 회의에서 정한 세 경우를 구분한다. 통과가 1개면 `SINGLE_PASS`, 2개 이상에서 사람이 고르면 `HUMAN_CHOICE`, 마스터 콘티도 미달이라 관리자가 고르면 `ADMIN_OVERRIDE`다.

**어느 평가를 보고 골랐는지 고정한다**

- `evaluation_id`의 평가는 고른 콘티를 채점한 것이어야 한다. 실행, 콘티 ID와 버전, TIL, 페르소나, 템플릿, 평가표, 선정 규칙의 버전이 모두 같은지 고를 때와 제작 직전에 확인한다.
- 하나라도 다르거나, 고른 뒤 제작 전에 재평가했으면 다시 고른다.
- 원래 점수와 판정은 고치지 않는다. 제작은 따로 남긴 선정 기록으로만 허용한다.

**두 번 골라도 제작은 한 번만 시작한다**

| 상태 | 뜻 |
|---|---|
| `ACTIVE` | 골랐지만 제작을 시작하지 않았다 |
| `STARTED` | 제작을 시작했다 |
| `CLOSED` | 다시 골랐거나 영상이 반려되어 끝난 선정이다. 기록은 지우지 않는다 |

- 실행 하나에 `CLOSED`가 아닌 선정은 하나만 둔다.
- 위의 버전 확인과 `ACTIVE`에서 `STARTED`로 바꾸는 일은 한 트랜잭션에서 한다. 바꾸는 데 성공한 쪽만 제작을 시작한다.
- 같은 선택이 다시 오면 기존 기록을 쓴다. `ACTIVE`면 제작을 시작하고, `STARTED`면 새로 시작하지 않고 멈춘 제작을 이어 한다.
- `STARTED`일 때 다른 콘티나 다른 버전을 고르면 거절한다.
- 영상 확인에서 "콘티 수정"을 고르면 지금 선정을 `CLOSED`로 바꾸고, 새 버전을 평가한 뒤 다시 선정한다. "영상만 다시"는 같은 선정을 그대로 쓴다.

**관리자가 예외로 고를 수 있는 범위** (성수 결정 2026-12-24, 팀 확인 필요)

| 미달한 이유 | 예외 선택 |
|---|---|
| 점수만 80점 미만이고 필수 조건은 모두 충족 | 허용. 사유를 적는다 |
| 필수 조건 중 하나라도 미달 | 막음. 11번 질문에서 확인 |
| 사실 오류 또는 지어낸 경험 | 막음 |
| 공개 제한 정보 포함 | 막음 |
| 자료 부족으로 보류 | 막음. 자료를 채워 다시 평가한다 |

평가 코드의 `EXCLUDE`는 60점 미만일 때도, 사실 오류나 지어낸 경험일 때도 나온다. 판정값만으로는 위 표를 적용할 수 없으므로, "콘티 평가 기록"의 `gates`, `fact_reversal`, `fabricated_experience`를 함께 본다. 공개 제한은 콘티 채점 코드의 입력에 없으므로 "TIL 평가 기록"의 가장 최근 `release`로 확인한다. 콘티에 새로 들어간 공개 제한 정보를 확인하는 방법은 BEF-16에서 정한다.

### 영상

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `run_id` | 문자열 | 예 | PostgreSQL | V1.1 |
| `video_id` | 문자열 | 예 | Notion `Publications` | V1.1 |
| `version` | 1 이상의 정수 | 예 | Notion `Publications` | V1.1 |
| `candidate_id`, `candidate_version` | 문자열, 1 이상의 정수 | 예 | Notion `Publications`의 콘티 연결 | V1.1 |
| `drive_file_id` | 문자열 | 예 | Drive | V1.1 |
| `sha256` | 소문자 16진수 64자 | 예 | Drive 파일로 계산 | V1.1 |

### 게시 요청과 승인

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `caption` | 문자열 | 예 | Notion `Publications` | V1.1 |
| `channel_id` | 문자열 | 예 | Notion `Publications`의 `Buffer Channel ID` | V1.1 |
| `publish_at` | 시각 | 예 | PostgreSQL | V1.1 |
| `run_id`, `video_id`, `video_version` | 문자열, 문자열, 1 이상의 정수 | 예 | PostgreSQL | V1.1 |
| `video_sha256` | 소문자 16진수 64자 | 예 | Drive 파일로 계산 | V1.1 |
| `approval_digest` | 소문자 16진수 64자 | 승인했을 때 | PostgreSQL | V1.1 |
| `reviewer_id` | 문자열 | 승인했을 때 | PostgreSQL | V1.1 |
| `reviewed_at` | 시각 | 승인했을 때 | PostgreSQL | V1.1 |

`approval_digest`는 실행 ID, 영상 ID, 영상 버전, 영상 파일의 해시, 게시 문구, 채널, 게시 시각을 함께 계산한 해시로 제안한다. Drive 파일 ID만으로는 내용이 바뀐 것을 알 수 없어 파일 해시를 넣는다.

- V1.1에 따라 승인한 뒤 영상, 게시 문구, 채널, 게시 시각 중 하나라도 바뀌면 다시 승인받는다.
- 예약하기 직전에 Drive에서 받은 파일의 해시와 지금의 문구, 채널, 시각으로 `approval_digest`를 다시 계산한다. 승인할 때와 다르면 예약하지 않고 다시 승인받는다. Drive 파일 ID가 같아도 마찬가지다.
- V1.1은 "기존 계약을 유지한다"고 했지만 그 계약의 내용이 없어, `v1-workflow.md`를 받으면 대조한다.

### 게시 상태

V1.1 3.4절처럼 네 상태를 따로 둔다. 게시는 됐지만 기록만 실패한 경우를 표시할 수 있다. Notion에 표시할 값이며 LangGraph의 실행 상태를 대신하지 않는다.

| 상태 | 값 |
|---|---|
| 검수 | `PENDING`, `APPROVED`, `REJECTED` |
| 저장 | `PENDING`, `APPROVED`, `REJECTED`, `TRASHED`, `UNKNOWN` |
| 동기화 | `PENDING`, `PROCESSING`, `SYNCED`, `FAILED`, `UNKNOWN` |
| 게시 | `NOT_STARTED`, `READY_TO_SCHEDULE`, `SCHEDULED`, `PUBLISHED`, `CANCELLED`, `FAILED`, `UNKNOWN` |

### 실행

V1.1의 `workflow_runs`를 바탕으로 한다. 여기서는 다른 데이터가 참조하는 항목만 정한다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `run_id` | 문자열 | 예 | PostgreSQL | V1.1 |
| `thread_id` | 문자열 | 예 | PostgreSQL | V1.1. 전체 플로우는 `run_id`를 그대로 쓴다 |
| `status` | 문자열 | 예 | PostgreSQL | 값은 BEF-35에서 정한다 |
| `created_at`, `updated_at` | 시각 | 예 | PostgreSQL | V1.1 |

### 앱 설정

실행 시각은 실행마다 달라지는 값이 아니라 앱 전체 설정이다. LangGraph State에 넣지 않고 `app_settings`에 둔다. BEF-37에서 사용한다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `key` | 문자열 | 예. 중복 불가 | PostgreSQL | BEF-37 |
| `value` | 문자열 | 예 | PostgreSQL | BEF-37 |
| `updated_by`, `updated_at` | 문자열, 시각 | 예 | PostgreSQL | 제안 |

- 실행 시각의 `key`는 `scan_cron`이고 `value`는 cron 문자열이다. 이름은 제안이다.
- 화면에서 고를 수 있는 시각만 저장한다. 선택지에 없는 값이나 잘못된 cron은 저장하기 전에 거부한다.
- 관리자만 바꿀 수 있다.
- 비밀번호, 키, 토큰은 넣지 않는다.
- 이전 값의 변경 이력을 남길지는 BEF-37에서 정한다.

## 4. V1.1에서 바꿀 내용

| V1.1 | 지금 | 제안 |
|---|---|---|
| 콘티를 Markdown으로 저장 | 코드는 JSON 내용으로 해시를 계산한다 | Drive에 JSON 원본과 Markdown 사본을 함께 둔다 |
| 후보마다 평가 1회, 다시 쓰지 않음 | 평가 기준은 1회 수정과 재평가를 허용한다 | 후보 ID는 그대로 두고 버전을 올린다 |
| 통과 1개는 자동 선택하되, 사람이 고르는 안과 합의 전 | 회의에서 자동으로 정했다 | 선정 이유를 `basis`에 남긴다 |
| 마스터 콘티도 미달일 때 미정 | 회의에서 관리자가 고르기로 했다 | `ADMIN_OVERRIDE`로 남긴다. 평가 기준과 전체 플로우는 이때 제작을 막으므로 두 문서도 맞춰야 한다 |
| Notion에서 검수 결정을 입력 | 회의에서 UI로 바꾸고 Notion에 반영하기로 했다 | PostgreSQL에서 확정하고 Notion에 반영한다 |
| 평가 판정에 `REVISE`가 없음 | 평가 코드와 전체 플로우는 `REVISE`를 쓴다 | 추가한다. V1.1에만 있는 `REJECT`, `INVALID`를 남길지는 BEF-34에서 정한다 |
| TIL 평가는 새 테이블보다 `review_records`와 `execution_events`를 먼저 활용 | PR #53이 판정, 공유 허용, 채택을 따로 돌려준다 | "TIL 평가 기록"을 따로 둔다. 콘티로 넘길지를 이 값으로 판단하므로 바로 찾을 수 있어야 한다 |
| `Mode`에 팟캐스트가 있음 | 회의에서 V2로 넘겼다 | V1은 `pilot`만 쓴다 |
| 페르소나 ID `P00`~`P03` | 코드는 `speaker_id`를 쓰고, `P01`, `P02`는 단계 이름과 겹친다 | `speaker_id`를 쓴다 |

[전체 플로우](storyboard/flow-nodes-state.md)와 [콘티 템플릿](storyboard/파일럿_콘티_템플릿.md)은 이전 콘티 원문을 DB에서 찾는다고 적었다. 1절의 결정은 이를 PostgreSQL에서 파일 ID를 찾아 Drive에서 받는 것으로 바꾼다. 승인되면 두 문서도 고친다.

BEF-23은 이 스키마에 맞춰 테이블을 만든다. 이슈의 완료 기준은 다음처럼 읽는다.

| BEF-23의 완료 기준 | 이 스키마에서의 뜻 |
|---|---|
| 저장한 콘티를 다시 꺼내면 내용과 `content_sha256`이 같다 | Drive 파일 ID, 해시, 상태를 저장한 그대로 꺼낸다. 본문의 해시 비교는 Drive 어댑터와 연결할 때 확인한다 |
| 같은 콘티 ID와 판 번호를 두 번 저장하면 거절된다 | 내용이 다르면 거절하고, 같으면 기존 결과를 돌려준다 |

## 5. V1.1 9.3절 검토 답변

2026-12-24에 저장소를 확인한 결과다.

1. **ID 발급 테이블:** 없다. 테이블, 마이그레이션, 시퀀스가 하나도 없고 DB 연결 코드만 있다. 6절의 테이블을 만든다.
2. **원문의 `revision` 복원:** 지금은 복원할 데이터가 없다. 원문 참조에 문자열로 보존한다. Notion `Source Revision` 추가 여부는 BEF-26과 BEF-34에서 정한다.
3. **원본 위치 추적:** `run_manifests`와 `external_resources`가 아직 없다. 참조에는 문서 ID, 버전, Drive 파일 ID, 해시를 함께 남긴다.
4. **수정 전후 평가 비교:** `review_records`와 `execution_events`가 아직 없다. TIL의 전후 비교 결과는 3절의 "TIL 평가 기록"에 남긴다. 콘티의 전후 비교 방식은 BEF-15와 BEF-16에서 정한다.
5. **정책 충돌:** 흐름 문서는 BEF-29에서 고친다. 평가 기준(`evals/README.md`)과 다른 점은 평가 담당인 성수가 정리한다.
6. **`Source Revision`과 `document_registry`:** `document_registry`는 만들기로 했고, 팀 승인 후 구현한다. `Source Revision`은 제안으로 둔다.

## 6. ID 발급 테이블

문서 ID가 겹치지 않도록 PostgreSQL에 `document_registry`를 만든다. 성수 결정 (2026-12-24). 테이블 구현은 팀 승인 후 별도 이슈로 한다.

- `document_registry`는 문서 하나에 행 하나다. 버전과 발급 요청은 `document_versions`, `document_version_requests`에 남긴다. 본문은 저장하지 않는다.
- 새 주제면 대주제별로 다음 번호를 발급한다. 이미 있는 주제면 기존 ID를 쓰고, 내용이 바뀐 경우에만 버전을 올린다.
- 삭제한 문서의 주제가 다시 들어오면 새 ID를 발급하지 않고 사람에게 알린다.
- 동시에 요청해도 같은 번호나 버전이 나오지 않아야 한다. 번호를 올리는 방법은 구현할 때 정한다.

**`document_registry`**

| 컬럼 | 규칙 | 근거 |
|---|---|---|
| `document_id` | 중복 불가 | V1.1 |
| `topic_id` | 중복 불가 | V1.1 |
| `category_code` | 필수 | V1.1 |
| `last_issued_version` | 마지막으로 발급한 버전 | V1.1 |
| `created_at` | 필수 | V1.1 |
| `retired_at` | 삭제한 시각. 행은 지우지 않는다 | 제안 |

**`document_versions`**

마지막 번호만 있으면 늦게 다시 온 요청이 어느 버전을 받았는지 알 수 없다. 그래서 발급 기록을 남긴다. V1.1은 버전별 중복 방지를 기존 테이블에서 할 수 없으면 원장에서 관리하도록 했다.

| 컬럼 | 규칙 | 근거 |
|---|---|---|
| `document_id`, `version` | 둘을 묶어 중복 불가 | V1.1 |
| `content_sha256` | 필수. ID, 버전, 시각처럼 발급할 때 붙는 값을 뺀 내용의 해시 | 제안 |
| `status` | `RESERVED`, `STORED` | 제안 |
| `drive_file_id` | `STORED`일 때 필수 | V1.1 |
| `created_at` | 필수 | 제안 |

**`document_version_requests`**

요청마다 어느 버전을 받았는지 남긴다. 내용이 같으면 여러 요청이 한 버전을 받을 수 있어 `document_versions`와 나눈다.

| 컬럼 | 규칙 | 근거 |
|---|---|---|
| `operation_key` | 중복 불가. 같은 요청을 다시 실행해도 같은 값이다 | V1.1의 재실행 규칙 |
| `document_id`, `version` | `document_versions`의 한 행을 가리킨다 | 제안 |
| `created_at` | 필수 | 제안 |

버전은 다음 순서로 발급하며, 1~4번은 한 트랜잭션에서 처리한다.

1. 그 문서의 `document_registry` 행을 잠근다. 새 주제면 행을 먼저 만든다.
2. `operation_key`가 이미 있으면 그때 발급한 버전을 돌려준다. 요청한 문서나 내용 해시가 그때와 다르면 거절한다.
3. 없는 키이고 내용이 최신 버전과 같으면 새 버전을 만들지 않는다. 요청이 최신 버전을 받았다고 기록하고 그 버전을 돌려준다.
4. 내용이 다르면 `last_issued_version`을 1 올리고, 새 버전을 `RESERVED`로 기록하고 요청도 기록한다.
5. Drive에 저장한 뒤 `STORED`로 바꾼다. 외부 쓰기 규칙은 1절과 같다.

AI는 같은 입력에도 다른 글을 쓸 수 있다. 그래서 1절의 콘티처럼 만든 글을 로컬 runtime 폴더에 먼저 남기고, 다시 실행할 때 그 파일을 쓴다.

예: A 내용으로 v1, B 내용으로 v2를 발급한 뒤 A 요청이 늦게 다시 오면 `operation_key`가 같으므로 v3이 아니라 v1을 돌려준다.

## 7. 구현할 때 필요한 테스트

| 대상 | 상황 | 기대 결과 |
|---|---|---|
| 콘티 저장 | 같은 콘티와 버전을 동시에 두 번 저장 | DB 행, Drive의 JSON과 Markdown, Notion 행이 하나씩만 생긴다 |
| 콘티 저장 | 같은 ID와 버전에 다른 내용을 저장 | 거절한다 |
| 콘티 저장 | Drive 저장은 됐지만 응답을 받지 못함 | 기존 파일을 찾아 쓰고, 보이지 않아도 새로 만들지 않는다 |
| 콘티 저장 | 외부 쓰기를 등록하고 요청을 보내기 전에 프로그램이 멈춤 | 만료 후 다른 쪽이 이어받아 저장을 마친다 |
| 콘티 저장 | A의 요청이 처리 중일 때 만료되어 B가 이어받았고, 파일이 아직 보이지 않음 | B는 새로 만들지 않는다. A의 요청이 늦게 끝나도 파일이나 행은 하나다. 확인되지 않으면 `UNKNOWN`으로 두고 사람에게 알린다 |
| 콘티 저장 | Notion 반영만 실패 | Notion만 다시 시도하고 콘티는 쓸 수 있다 |
| TIL 버전 | A로 v1, B로 v2를 발급한 뒤 A 요청을 재시도 | v1을 돌려준다 |
| TIL 버전 | 내용이 같아 v1을 받은 요청을 v2 발급 후 재시도 | v1을 돌려준다 |
| TIL 버전 | 같은 `operation_key`를 다른 문서에 씀 | 거절한다 |
| TIL 버전 | 같은 요청이 동시에 두 번 옴 | 버전과 파일이 하나씩만 생긴다 |
| 콘티 선정 | 같은 선택을 두 번 보냄 | 제작이 한 번만 시작된다 |
| 콘티 선정 | 고른 뒤 재평가하거나 정책 버전이 바뀜 | 제작을 막고 다시 고르게 한다 |
| 콘티 선정 | 고른 직후, 제작 시작 전에 프로그램이 멈춤 | 같은 선택을 다시 보내면 제작이 시작된다 |
| 콘티 선정 | 다른 실행의 평가로 고름 | 거절한다 |
| 콘티 선정 | 영상 반려 후 고친 새 버전을 고름 | 이전 선정은 `CLOSED`가 되고 새 버전으로 제작한다 |
| 관리자 예외 | 사실 오류로 제외된 콘티를 고름 | 거절한다 |
| 관리자 예외 | 점수만 미달이고 필수 조건은 모두 충족한 콘티를 관리자가 고름 | 사유와 함께 저장한다 |
| 콘티 평가 | 탈락하거나 보류한 콘티를 저장 | 점수와 이유가 그대로 남는다 |
| 콘티 평가 | 사람 요청으로 새 버전을 만듦 | `version`만 오르고 `revision_count`는 그대로다 |
| 외부 쓰기 | 등록을 잃은 쪽이 보냈다는 기록을 남기려 함 | 거절하고 요청을 보내지 않는다 |
| TIL 전달 | `READY`이고 채택됐지만 공유가 `BLOCK` | 콘티로 넘기지 않는다 |
| TIL 전달 | v1은 공유 금지, v2와 v3에서는 제한 표시가 빠짐 | v3도 `BLOCK`이고 콘티로 넘기지 않는다 |
| TIL 전달 | 채택한 판을 다시 평가해 `BLOCK`이 나옴 | 콘티로 넘기지 않는다 |
| 외부 쓰기 | Notion이 요청이 많다며 분명히 거절 | 잠시 뒤 다시 보내고 행은 하나만 생긴다 |
| 업로드 | `.md`가 아닌 파일이 섞여 있음 | 그 파일만 `FAILED`로 남기고 이유를 보여 준다 |
| 앱 설정 | 선택지에 없는 시각을 저장 | 거부하고 이전 값을 유지한다 |
| 게시 승인 | 승인 후 같은 Drive 파일 ID의 내용이 바뀜 | 예약을 막고 다시 승인받게 한다 |

## 8. 확인이 필요한 내용

| # | 질문 | 추천 | 확인할 사람 |
|---|---|---|---|
| 1 | 콘티의 `Drive File ID`는 JSON, `Drive URL`은 Markdown에 연결해도 되는가? | 그렇게 한다. 새 컬럼이 필요 없다 | 서인 |
| 2 | 승인은 PostgreSQL에서 확정하고 Notion에 반영하는가? | 그렇게 한다 | 서인 |
| 3 | TIL ID를 2절의 형식으로 하는가? | 그렇게 한다. 현재 콘티와 평가 코드의 검사를 통과한다 | 서인 |
| 4 | 영상 테이블을 PostgreSQL에도 두는가? | 추천 없음 | 전원 |
| 5 | 재검수 회차를 어느 컬럼에 남기는가? | `review_records`에 `review_round`를 추가한다 | 서인 |
| 6 | 실행 전에 생기는 페르소나 페이지와 업로드 파일도 `external_resources`에 넣는가? V1.1에서는 실행 하나에 반드시 연결된다 | 추천 없음 | 서인 |
| 7 | 콘티 쪽 스키마 변경점 약 3개는 무엇인가? | 받은 뒤 반영한다 | 서인 |
| 8 | TIL 템플릿, JSON 스키마 2개와 `v1-workflow.md`를 언제 받을 수 있는가? | #52와 #51(BEF-43)에서 등록되면 3절과 승인 규칙을 다시 대조한다 | 서인 |
| 9 | 통과한 콘티가 2개 이상일 때 관리자만 고르는가, 이용자도 고르는가? | 정할 때까지 `role`은 둘 다 허용한다 | 전원 |
| 10 | UI의 "재처리"를 어느 상태값으로 남기는가? 3절의 네 상태에는 없다 | 추천 없음 | 서인 |
| 11 | 관리자가 예외로 고를 수 있는 범위를 점수 미달로 한정하는가? 필수 조건이 미달인 콘티도 막는가? | 둘 다 그렇게 한다 | 전원 |
| 12 | `external_resources`는 어느 이슈에서 만드는가? 콘티와 TIL의 외부 쓰기 규칙에 필요하지만 담당 이슈가 없다 | 6절의 테이블과 함께 새 이슈로 만든다 | 전원 |
| 13 | BEF-36에 콘티 저장을 추가해도 되는가? 지금은 Drive의 TIL 조회와 영상 저장, Notion의 행 조회와 상태값 변경만 있어 콘티를 저장할 이슈가 없다. 업로드 원문과 정제 TIL의 Drive 저장, `Documents` 행 만들기도 없다 | Drive의 콘티 JSON·Markdown 저장과 JSON 조회, Notion의 콘티 행 만들기를 추가한다. 원문과 TIL 저장도 함께 정한다 | 서인 |
| 14 | 실행 시각을 `app_settings`에 cron으로 저장하는가? 어느 시간대로 해석하는가? | `scan_cron`으로 저장하고 한국 시간으로 해석한다. 저장한 값이 없을 때 `.env`의 `SCAN_CRON`을 쓸지도 정한다 | 서인 |
| 15 | 업로드 결과 테이블은 어느 이슈에서 만드는가? | 이용자 화면 이슈(BEF-39)에서 만든다 | 전원 |
| 16 | 정제 초안에 고칠 것이 없으면 어떻게 채택하는가? PR #53은 다음 판이 있어야 채택을 정한다 | `READY`이고 `CLEAR`면 사람이 확인해 채택한다 | 성수 |
| 17 | 원문의 공유 허용 여부는 누가 언제 정하는가? `UNKNOWN`이면 외부 AI로 정제할 수 없다 | 올리는 사람이 업로드 화면에서 고른다 | 전원 |
