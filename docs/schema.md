# 공통 스키마 제안 (BEF-28)

> **상태** · [첫 제안](https://github.com/766min/Before_We_Reelforge/pull/50)과 [후속 논의](https://github.com/766min/Before_We_Reelforge/pull/67)에 12월 26일까지의 팀 결정과 구현을 반영했다. [실행 이력과 응답 복구](#실행-이력과-응답-복구)는 12월 27일 병합된 PR #150 기준으로 갱신했다. 8절의 미정 항목은 구현에서 확정하지 않는다.

TIL부터 게시까지 각 단계가 주고받는 데이터의 이름과 형식을 정리한다.

| 확인할 내용 | 읽을 곳 |
|---|---|
| 어느 저장소의 값을 기준으로 삼는가? | [저장 위치](#1-저장-위치) · [ID와 버전 규칙](#2-id와-버전-규칙) · [ID 발급 테이블](#6-id-발급-테이블) |
| 단계별로 어떤 값을 주고받는가? | [데이터별 항목](#3-데이터별-항목) · [콘티 선정](#콘티-선정) · [실행 이력과 응답 복구](#실행-이력과-응답-복구) |
| 어떤 결정과 제안이 있었는가? | [V1.1 변경안](#4-v11에서-바꿀-내용) · [당시 검토 답변](#5-v11-93절-검토-답변) · [미정 항목](#8-확인이-필요한-내용) |
| 무엇을 검증해야 하는가? | [테스트 사례](#7-구현할-때-필요한-테스트)는 기대 결과다. 실제 구현은 [작업별 문서](../docs.md)의 코드와 테스트에서 확인한다. |

- 바탕 자료: 데이터 저장 스키마 V1.1(이하 V1.1), 2026-12-24 회의록, [전체 플로우](storyboard/flow-nodes-state.md), [저장 설계](architecture/data-storage-schema.md), [저장 항목 대조표](BEF-34-storage-mapping.md), [TIL 템플릿](til/README.md), [평가 기준](../evals/README.md)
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
| 영상 파일 | 승인 전 서버 볼륨, 승인 후 Drive의 MP4 | 승인 전 관리 화면, 승인 및 Drive 저장 후 Notion `Publications`에서 연결 | 보관 정책. 단계별 연결은 후속 작업 |
| 영상 판본, 검수·승인·게시 이력 | PostgreSQL | 승인한 결과는 Notion에 표시 | [#103](https://github.com/766min/Before_We_Reelforge/issues/103)에서 저장 구현 예정 |
| 실행 상태, 확정된 승인 | PostgreSQL | Notion에 반영 | V1.1, [저장 설계](architecture/data-storage-schema.md) |
| 계정, 역할, 로그인 | PostgreSQL | 이용자·관리자 화면 | 제안. [#126](https://github.com/766min/Before_We_Reelforge/issues/126)에서 구현 |
| 업로드 결과 | PostgreSQL | 이용자·관리자 화면 | [저장·조회 구현](#업로드한-파일). 화면 연결은 후속 |
| 실행 시각 설정 | PostgreSQL | 이용자·관리자 화면 | [앱 설정](#앱-설정) 참고 |
| 콘티 평가 요청·결과 | PostgreSQL | 평가 기록에서 조회 | Langfuse에는 3절에서 허용한 실행 정보만 보낸다 |

### 콘티 저장과 수정

Drive는 원본, PostgreSQL은 코드가 찾아보는 색인, Notion은 사람이 보는 화면이다. 버전 하나마다 Drive에 파일 두 개, PostgreSQL과 Notion에 행 하나씩을 만든다.

**PostgreSQL 콘티 판본 `storyboard_versions`** · [0004](../src/adapters/migrations/0004_storyboards.sql)에서 만든다. 본문은 넣지 않는다.

| 컬럼 | 형식 | 필수 | 뜻 |
|---|---|---|---|
| `candidate_id` | 문자열 | 예 | 콘티 ID. 다른 실행의 콘티와도 겹치지 않는다 |
| `version` | 1 이상의 정수 | 예 | 콘티 버전. `candidate_id`와 묶어 중복 불가 |
| `content_sha256` | 소문자 16진수 64자 | 예 | JSON에 들어 있는 해시 |
| `status` | `RESERVED`, `STORED` | 예 | 버전만 등록했으면 `RESERVED`, Drive 저장까지 끝났으면 `STORED` |
| `drive_file_id` | 문자열 | `STORED`일 때 | JSON 원본의 Drive 파일 ID. 저장 전에 받아 둔 ID는 `external_resources`에 있다 |
| `til_version` | `{document_id}@{version}` | 예 | 이 콘티를 만든 TIL. 평가하기 전에도 공유 여부를 확인할 때 쓴다 |
| `release` | `CLEAR`, `BLOCK`, `UNKNOWN` | 예. 확인 전에는 `UNKNOWN` | 콘티 자체의 제작·공개 가능 여부다. 평가 전에 차단한 판본도 남긴다. 외부 전송 권한은 3절에서 별도로 확인한다 |

점수와 이유, 수정 횟수는 이 테이블에 넣지 않고 3절의 "콘티 평가 기록"과 "콘티 후보"에 저장한다. 탈락하거나 보류한 콘티도 남긴다.

TIL 템플릿을 만들면서 콘티 입력에 맞춘 `visual_requirement`와 `sources`에는 새 컬럼이 필요 없다. `til_version`이 가리키는 TIL 파일에서 다시 읽을 수 있다.

업로드한 원문과 정제 TIL, Notion `Documents` 행을 저장하는 코드도 콘티 저장과 함께 BEF-36에서 만든다. 양이 많아 하위 이슈로 나눈다. 서인님 동의 (2026-12-25).

**Notion `Storyboards`.** V1.1의 컬럼을 그대로 쓴다.

| 컬럼 | 넣는 값 | 근거 |
|---|---|---|
| `Candidate ID`, `Version` | 콘티 ID와 버전 | V1.1 |
| `Drive File ID` | **JSON 원본**의 파일 ID | 성수, 서인님 합의 |
| `Drive URL` | 사람이 읽을 **Markdown**의 링크 | 성수, 서인님 합의 |
| `Content Hash` | JSON에 들어 있는 `content_sha256` | 제안 |

**저장 순서**

1. AI가 쓴 콘티를 로컬 runtime 폴더에 파일로 먼저 남긴다. 다시 실행할 때는 새로 만들지 않고 이 파일을 쓴다.
2. PostgreSQL에 `candidate_id`, `version`, 해시를 `RESERVED`로 등록한다. 이미 있으면 해시를 비교해, 같으면 멈춘 곳부터 이어 하고 다르면 거절한다.
3. JSON과 Markdown의 Drive 파일 ID를 미리 받아 `external_resources`에 적은 뒤, 그 ID로 저장한다.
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
| Drive: 보낸 기록은 있는데 결과를 모름 | 적어 둔 파일 ID로 다시 보낸다. 이미 있다는 응답(409)이 오면 그 ID의 파일을 확인한다. ID를 새로 받지 않는다 |
| Notion: 보낸 기록은 있는데 행이 보이지 않음 | 새로 만들지 않고 `UNKNOWN`으로 둔다 |
| 서비스가 요청을 분명히 거절했고, 결과를 모르는 이전 요청이 없음 | `PENDING`으로 되돌리고 다시 보낼 수 있다. 예: 요청이 너무 많아 거절됨 |
| 두 개 이상 있거나 확인할 수 없음 | `UNKNOWN`으로 둔다 |

- `UNKNOWN`은 `external_resources`의 `status` 값이다. 자동으로 다시 쓰지 않고 사람에게 알린다.
- 찾을 수 있도록 파일과 행에 콘티 ID와 버전을 남긴다.
- 보냈다는 기록은 자기 등록이 아직 유효할 때만 남길 수 있다. 기록에 성공한 쪽만 요청을 보낸다. 기록한 뒤 늦게 보내는 경우까지 막지는 못하므로, 이어받은 쪽은 위 표를 따른다. Drive는 같은 ID로만 다시 보내고 Notion은 새로 만들지 않는다.
- 이미 있는 파일이나 행을 쓸 때는 ID와 내용이 맞는지 확인한다. 다르면 `UNKNOWN`으로 둔다.
- 검색과 일반 TIL 읽기에는 MCP, 파일 저장과 10MB 초과 다운로드에는 일반 Drive API를 쓴다. [Drive 시험 결과](drive.md)를 참고한다.
- Drive API에서는 파일 ID를 미리 받을 수 있다. 같은 ID로 다시 저장해도 파일이 더 생기지 않는다 ([Google 문서](https://developers.google.com/workspace/drive/api/guides/manage-uploads)). Google 문서 형식으로 변환하는 파일에는 쓸 수 없지만 JSON, Markdown, MP4는 변환하지 않으므로 해당하지 않는다.
- 기존 권한으로 폴더 소유자 계정에서 저장, 재시도와 12.5MB 영상 다운로드를 확인했다. 다른 팀원 계정과 연결 중단 시 복구는 미검증이다.
- Notion이 중복 생성을 막는 기능을 제공하는지는 BEF-36에서 확인한다. 확인하기 전에는 위 표를 따른다.

**`external_resources`**

[0003](../src/adapters/migrations/0003_external_resources.sql)과 [작업 기록 코드](../src/adapters/resources.py)에 구현했다. `operation_key`는 `{provider}:{resource_type}:{target_id}:v{version}`이다. 서비스는 `drive`, `notion`, `buffer` 중 하나다.

[저장 연결](../src/adapters/save_once.py)은 Drive 문서와 Notion 행에 적용한다. 작업을 맡고(`claim`), Drive라면 ID를 확보한 뒤(`reserve_id`), `mark_sent`가 성공한 경우에만 외부 요청을 보낸다. 결과에 따라 `done`, `rejected`, `unknown`으로 기록한다. Buffer 예약 연결은 별도 작업이다.

| 컬럼 | 형식 | 필수 | 근거 |
|---|---|---|---|
| `resource_id` | 문자열 | 예. 중복 불가 | V1.1 |
| `run_id` | 문자열 | 실행에서 만든 것일 때 | V1.1. 실행 전에 생기는 페르소나 페이지와 업로드 파일은 비운다. 서인님 동의 (2026-12-25) |
| `provider`, `resource_type` | 문자열 | 예 | V1.1 |
| `operation_key` | 문자열 | 예. 중복 불가 | V1.1 |
| `status` | `PENDING`, `SENT`, `DONE`, `UNKNOWN` | 예 | 0003의 상태 제약 |
| `claimed_by` | 문자열 | `PENDING`, `SENT`일 때 | 제안. 지금 작업하는 쪽 |
| `claim_expires_at` | 시각 | `PENDING`, `SENT`일 때 | 제안 |
| `sent_at` | 시각 | 요청을 보냈을 때 | 제안. 마지막으로 보낸 시각. 분명히 거절되어 `PENDING`으로 되돌릴 때만 비운다 |
| `external_id` | 문자열 | Drive는 요청을 보내기 전, 그 밖에는 `DONE`일 때 | V1.1. Drive는 미리 받은 파일 ID |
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
| 정제 TIL | `document_id`는 `TIL-{대주제 코드}-{3자리 이상 순번}`. 예: `TIL-DOC-001` | [TIL 스키마](til/til-frontmatter.schema.json) |
| TIL의 한 버전 | `{document_id}@{version}`. 예: `TIL-DOC-001@1` | 전체 플로우의 표기 |
| 사실 하나 | `{document_id}@{version}#{번호}`. 예: `TIL-DOC-001@1#3` | 전체 플로우의 표기 |
| 원문 | `source_namespace`, `source_id`, `revision`을 묶어 구분한다 | V1.1 |
| 버전 | 1 이상의 정수. 내용이 바뀌면 1 올린다 | V1.1 |
| 원문의 `revision` | 문자열. 숫자 `version`과 다른 값이다. 예: `r2` | V1.1 |
| 삭제한 ID | 다시 쓰지 않는다 | V1.1 |

시각은 시간대를 포함하고, 외부 서비스의 ID는 문자열로 둔다.

## 3. 데이터별 항목

**코드와의 대응** · 공통 형식은 알 수 없는 항목과 잘못된 자료형을 거절한다. 시각은 시간대가 있는 ISO 8601 문자열로 전달한다. 검증 오류에서 원본 입력이나 상세 오류 객체를 로그에 남기지 않는다.

| 문서 항목 | 코드 | 범위 |
|---|---|---|
| 원문과 정제 TIL | [SourceRef, DocumentRef, StoredTil](../src/reelforge/contracts/documents.py) | 원문 위치, 문서 판본, 저장된 파일 참조 |
| TIL 채택 | [TilAdoption, OriginalComparison](../src/reelforge/contracts/adoption.py) | 평가·파일·원문 비교 근거 대조 |
| 콘티 선정 | [SelectionRecord](../src/reelforge/contracts/selection.py) | 저장용 선정 기록과 평가 대상 대조 |
| 영상·승인·게시 | [VideoRef, PublicationRequest, Approval, PublicationState](../src/reelforge/contracts/publication.py) | 저장 파일, 요청, 승인 한 건, 네 가지 상태 |
| 전송 검사 | [TransmissionCheck](../src/reelforge/contracts/preflight.py) | 한 번의 검사 결과. 전송이나 저장은 하지 않는다 |

### 역할과 권한

문서와 코드에서 이용자(`USER`)는 팀원이고 관리자(`ADMIN`)는 팀장이다.

| 작업 | 팀원 | 팀장 |
|---|---|---|
| 콘티 수동 선택, 다시 만들기, 폐기 | 불가 | 가능 |
| 완성 영상 승인, 게시 시각 설정 | 가능 | 가능 |
| 영상만 다시 만들기, 콘티를 고쳐 영상 다시 만들기, 영상 폐기 | 불가 | 가능 |

게시 시각은 영상 한 편을 게시할 시각이다. 앱 전체의 자동 실행 시각은 관리자만 바꾼다.

### 계정과 로그인

테이블은 [0006_users.sql](../src/adapters/migrations/0006_users.sql)에서 만들고 [계정 코드](../src/adapters/users.py)가 읽고 쓴다. 공통 스키마의 팀 확인은 남아 있다. 사용법은 [회원가입, 로그인과 권한](login.md)에 있다.

**`users`** · 계정 하나에 행 하나다.

| 컬럼 | 형식 | 필수 | 뜻 |
|---|---|---|---|
| `user_id` | 문자열 | 예. 중복 불가 | 자동으로 만들고 바꾸지 않는 ID. 승인·선택·설정 변경 기록에는 이 값을 쓴다 |
| `email` | 소문자 문자열 | 예. 중복 불가 | 로그인에 쓰는 이메일 |
| `password_hash` | 문자열 | 비밀번호로 가입했을 때 | scrypt 해시. 비밀번호 원문은 저장하지 않는다 |
| `google_sub` | 문자열 | 구글로 가입했을 때. 중복 불가 | 구글이 주는 바뀌지 않는 계정 ID |
| `verify_code` | 문자열 | 본인 확인 전 | 가입한 사람에게만 보이는 코드. 관리자가 본인에게 받아 넣으면 비운다. 비어 있지 않으면 역할을 줄 수 없다 |
| `role` | `USER`, `ADMIN` | 승인했을 때 | 비어 있으면 승인 대기 |
| `created_at` | 시각 | 예 | 가입한 시각 |
| `name` | 문자열 | 아니오. 처음 저장하기 전까지 `NULL` | 관리자가 승인한 뒤 화면에서 처음 정하는 이름 또는 별명 |

`password_hash`와 `google_sub` 중 하나만 채운다.

- **DB 저장 규칙** · [0012_user_names.sql](../src/adapters/migrations/0012_user_names.sql)을 적용하면 기존 계정의 `name`은 `NULL`이다. 값이 있으면 2~20자이고 양끝에 스페이스가 없어야 한다. `lower(name)`의 고유 인덱스가 대소문자만 다른 이름도 중복으로 막는다.
- **앱 입력 규칙** · 가입할 때는 이름을 받지 않는다. 승인된 계정에 이름이 없으면 화면이 입력을 요청한다. [이름 저장 API](login.md#api)는 양끝 공백을 빼고 연속된 공백 문자를 스페이스 하나로 바꾼 뒤 유니코드 NFC로 정규화한다. 그 결과가 2~20자이며 표시 가능한 문자로 되어 있어야 한다.
- **최초 저장과 재시도** · 승인된 계정에서 한 번만 이름을 정할 수 있다. 정규화한 결과가 이미 저장된 이름과 같으면 다시 보내도 성공한다. 자신의 이름을 다른 값으로 바꾸거나 다른 계정이 쓰는 이름을 요청하면 거절된다. 승인을 취소해도 저장된 이름은 남는다.
- **사용처** · 승인·선택·설정 변경 기록에는 계속 `user_id`를 쓴다. `name`은 [정제 TIL](#정제-til)의 작성자(`contributors`)에 쓸 표시 이름이다. `contributors`는 같은 이름을 하나로 합치므로 두 사람이 같은 이름을 쓰면 한 사람으로 보일 수 있다. 정제할 때 원문을 올린 사람의 `name`을 읽어 넣는다.

**`role_changes`** · 역할을 바꾼 기록이다. 코드는 행을 추가만 한다.

| 컬럼 | 형식 | 필수 | 뜻 |
|---|---|---|---|
| `change_id` | 자동으로 늘어나는 정수 | 예. 중복 불가 | 기록의 ID |
| `user_id` | 문자열 | 예 | 역할이 바뀐 사람. `users`에 있어야 한다 |
| `old_role`, `new_role` | 문자열 | 역할이 있을 때 | 바꾸기 전과 후의 역할. 비어 있으면 승인 대기 |
| `changed_by` | 문자열 | 예 | 바꾼 관리자의 `user_id`. 명령으로 바꿨으면 `command` |
| `changed_at` | 시각 | 예 | 바꾼 시각 |

**`login_sessions`** · 로그인 하나에 행 하나다.

| 컬럼 | 형식 | 필수 | 뜻 |
|---|---|---|---|
| `token_hash` | 문자열 | 예. 중복 불가 | 쿠키에 든 토큰의 SHA-256 해시. 토큰 원문은 저장하지 않는다 |
| `user_id` | 문자열 | 예 | 로그인한 사람. `users`에 있어야 한다 |
| `expires_at` | 시각 | 예 | 로그인이 끝나는 시각 |

- `reviewer_id`와 역할은 서버가 로그인 정보로 채운다. 화면이 보낸 값을 쓰지 않는다.
- 계정을 삭제하는 기능은 없다. 그래서 지난 승인 기록의 `user_id`가 누구인지 계속 찾을 수 있다.
- `role`을 비우는 것은 일시 정지다. 팀 기능은 바로 막히지만 계정과 로그인은 남는다. 로그인이 끝나기 전에 역할을 다시 주면 새로 로그인하지 않아도 쓸 수 있다.
- 로그인까지 끊는 이용 중단 기능은 아직 없다. 필요하면 그 사람의 `login_sessions` 행을 함께 지우도록 따로 정한다.

기록에 남기는 ID는 사람만 남기는 것과 시스템도 남기는 것을 구분한다.

| 항목 | 들어가는 값 | `users` 외래 키 |
|---|---|---|
| `reviewer_id` | 사람의 `user_id`만 | 검수 기록 테이블을 만들 때 건다. 이미 저장된 행이 있으면 `users`에 있는 값인지 먼저 확인한다 |
| `app_settings.updated_by` | 관리자의 `user_id`. 자동 실행이 남기는 `scan_last_run`은 `scheduler` | 걸지 않는다. 걸면 자동 실행 기록이 실패한다 |
| `role_changes.changed_by` | 관리자의 `user_id`. 명령으로 바꾸면 `command` | 걸지 않는다 |

### 업로드한 파일

[#166](https://github.com/766min/Before_We_Reelforge/pull/166)에서 [`uploaded_files` 테이블](../src/adapters/migrations/0009_uploads.sql)과 [업로드 저장·조회 코드](../src/adapters/uploads.py)를 추가했다. 파일 하나마다 행을 만들고, 파일 수는 같은 `upload_id`의 행을 센다. V1 화면에는 저장 여부, 들어온 파일 수, 실패 사유를 보여 주기로 했다 (12/24 회의). 조회 방법과 API·화면·Drive 연결 상태는 [업로드 기록 보기](database.md#업로드-기록-보기)를 참고한다.

[PR #207](https://github.com/766min/Before_We_Reelforge/pull/207)에서 `revises_source_id`와 아래 수정 판본 규칙을 추가했다. 테이블은 기존 `0009`에 [`0014`](https://github.com/766min/Before_We_Reelforge/blob/b9ffb58313071cee9c8bc94ede39d56eecd00694/src/adapters/migrations/0014_upload_revises.sql)를 적용한 구조다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `upload_id`, `file_number` | 문자열, 1 이상의 정수 | 예. 둘을 묶어 중복 불가 | PostgreSQL | 업로드 테이블의 기본 키 |
| `file_name` | 문자열 | 예 | PostgreSQL | 업로드 테이블 |
| `status` | `PENDING`, `SAVED`, `FAILED` | 예 | PostgreSQL | 회의의 저장 여부 |
| `failure_reason` | 문자열 | `FAILED`일 때 | PostgreSQL | 회의의 실패 사유 |
| `sharing` | `ALLOWED`, `FORBIDDEN`, `UNKNOWN` | 예. 확인 전에는 `UNKNOWN` | PostgreSQL | 공유 가능 여부. 현재 판단에는 처음 등록한 행의 값을 쓴다 |
| `sharing_decided_by`, `sharing_decided_at` | 문자열, 시각 | `sharing`이 `UNKNOWN`이 아닐 때 | PostgreSQL | 공유 여부를 확인한 사람과 시각. `sharing_decided_by`는 `users.user_id` 참조 |
| `source_namespace`, `source_id`, `revision` | "원문 참조"와 같다 | 원문으로 새로 등록했을 때. 셋을 묶어 중복 불가 | PostgreSQL | 원문 조회 키 |
| `original_upload_id`, `original_file_number` | 문자열, 1 이상의 정수 | 이미 등록한 원문을 다시 올렸을 때 | PostgreSQL | 처음 등록한 행을 참조 |
| `revises_source_id` | 빈 문자열이 아닌 문자열 또는 `null` | 새 `r1` 원문 행은 `null`, 새 `r2` 이상 원문 행은 자신의 `source_id`와 같아야 함 | PostgreSQL | [`0014`](https://github.com/766min/Before_We_Reelforge/blob/b9ffb58313071cee9c8bc94ede39d56eecd00694/src/adapters/migrations/0014_upload_revises.sql). 최초 요청의 `NewFile.revises`를 보존. 중복 참조 행과 비 Markdown 실패 행에도 요청한 대상 또는 `null`을 남김 |
| `topic_id` | 문자열 또는 `null` | 아니요 | PostgreSQL | [`0015`](../src/adapters/migrations/0015_learning_topics.sql)에서 추가, [`0021`](../src/adapters/migrations/0021_category_topics.sql)에서 8개 고정 대주제 슬러그(`topic_id = category`)로 통일. `learning_topics.topic_id` 참조. 미연결 행은 `null` |
| `sha256` | 소문자 16진수 64자 | `.md` 파일일 때 | PostgreSQL | 업로드 파일 바이트의 해시 |
| `drive_file_id` | 문자열 | `SAVED`일 때 | Drive | 확인된 저장 파일의 ID |
| `uploaded_by`, `uploaded_at` | 문자열, 시각 | 예 | PostgreSQL | 업로더와 업로드 시각. `uploaded_by`는 `users.user_id` 참조 |
| `deleted_at` | 시각 또는 `null` | 아니요 | PostgreSQL | [`0016`](../src/adapters/migrations/0016_topic_discovery.sql). 논리 삭제 시각. 기존 행은 `null`로 보존 |

`.md`가 아닌 파일은 `FAILED`로 남기고 이유를 적는다.

- [`0015`](../src/adapters/migrations/0015_learning_topics.sql)는 당시 학습 질문 표 `learning_topics(topic_id, question, category, created_at)`와 변경 이력 표 `learning_topic_changes(change_id, topic_id, changed_at)`를 추가했다(아래 `0021`에서 대주제 단일 체계로 대체됨). 기존 `uploaded_files` 행은 `topic_id = null`로 남기며, 소유자나 관리자가 모든 판본의 `topic_id`를 함께 연결·변경할 수 있다.
- [`0016`](../src/adapters/migrations/0016_topic_discovery.sql)은 `uploaded_files.deleted_at`과 탐지 완료 커서 표 `learning_topic_discoveries(topic_id, completed_change_id, updated_at)`, 자동 실행의 주제와 원문 구성을 적는 표 `learning_topic_runs(run_id, topic_id, dedup_key)`를 추가한다. 마지막으로 끝난 실행의 원문 구성이 지금과 다르면 예전에 끝난 구성이라도 새로 실행한다. 삭제·공유 철회·미저장으로 최신 판본이 제외된 원문은 과거 허용 판본으로 대체하지 않는다.
- [`0021`](../src/adapters/migrations/0021_category_topics.sql)은 `learning_topics`를 8개 고정 대주제 슬러그(`docker`, `agent-design`, `langgraph`, `rag`, `testing`, `n8n`, `cicd`, `streamlit`, `topic_id = category`, `question = null`)로 통일한다. `question`의 `NOT NULL`·고유·길이 제약과 `topic_id` 기본값 시퀀스를 제거하고 `topic_id = category` 제약을 걸며, 미완료 구 실행이 있으면 전환을 중단한다. 기존 `topic_id <> category` 참조를 대주제 슬러그로 병합한 뒤 구 질문 행을 지우고, 여러 원문 중 `changes` `"분리"`로만 인용된 남은 원문을 이어서 처리하도록 `learning_topic_pending_splits` 표를 추가한다. P01([정제 노드](../src/reelforge/refine_node.py), [원문 적재](../src/reelforge/raw_topic.py))은 `RawTopic.question` 없이 원문에서 단일 학습 질문을 도출해 분리 대상 원문에 `EV-xx` 근거를 남기고, 실행이 종료 상태(`PUBLISHED`, `DISCARDED`, `COMPENSATED`)로 끝나면 그 정제된 질문만 마친 것으로 본다. 남은 분리 대기 원문(`split_source_refs`)이 있으면 `completed_change_id`를 올리지 않고 `learning_topic_pending_splits`에 적재하며, 분리 대기 원문이 없을 때만 `completed_change_id`를 올린다. 완료 원장을 찾았지만 체크포인트를 확인할 수 없거나, 체크포인트의 `source_refs`가 현재 배치와 다르거나, `split_source_refs`가 유효한 진부분집합 참조 목록이 아니면(`saved_split_refs`가 `None` 또는 검증 실패) 분리 원문 0개로 간주하지 않고 커서를 올리지 않는다(fail-closed). 단일 `.md` 파일 안에 여러 질문이 섞인 경우는 원문을 쪼개지 않고 `changes` `"분리"` 기록으로만 남긴다.

- `uploads.find()`는 원문 참조 세 값으로 처음 등록한 행을 찾아 `drive_file_id`, `sha256`, 현재 `sharing` 등을 돌려준다. Notion의 숫자 `Version`으로는 `r2` 같은 `revision`을 되찾을 수 없다.
- 사용자용 업로드 결과를 연결할 때는 로그인한 사용자의 ID를 `uploads.results()`에 넘긴다. 이 함수는 그 사용자가 올린 해당 `upload_id`의 파일 순번·이름·상태·실패 사유만 돌려준다.
- 현재 [P01 정제 노드](../src/reelforge/refine_node.py)는 호출부가 전달한 원문 목록을 요청 목록과 대조한다. 각 원문의 내용 해시가 일치하고, 공유 상태가 `ALLOWED`이며, 공유 금지 표시가 없어야 정제를 진행한다. 업로드 결과를 조회해 이 입력을 만드는 연결은 후속 작업이다.
- 처음 등록하는 원문의 번호는 `upload`, `S01`, `r1` 형식으로 발급한다. [저장 코드](https://github.com/766min/Before_We_Reelforge/blob/b9ffb58313071cee9c8bc94ede39d56eecd00694/src/adapters/uploads.py)는 수정 대상을 지정하지 않고 기존 원문과 내용이 다른 파일을 올리면 새 원문 번호를 발급한다. 기존 원문을 고친 파일은 아래 규칙으로 판본을 잇는다.

**수정한 원문을 잇는 규칙**

- [저장 코드](https://github.com/766min/Before_We_Reelforge/blob/b9ffb58313071cee9c8bc94ede39d56eecd00694/src/adapters/uploads.py)의 `originals(user_id)`는 본인이 처음 등록한 원문을 하나씩 돌려준다. 이름과 판본은 해당 원문의 가장 최근 판본 기준이고 최근 업로드부터 정렬한다. `NewFile.revises`에 그 `source_id`를 넣으면 소유자를 확인한 뒤 같은 원문의 다음 번호(`r2`, `r3`, …)를 발급한다. 기존 판본의 파일 ID와 해시는 바꾸지 않는다.
- 같은 원문의 어느 기존 판본과 바이트 해시가 같으면 그 판본을 재사용하고 번호를 올리지 않는다. 다른 원문으로 이미 등록된 바이트를 수정본으로 지정하거나, 남의 원문·없는 원문을 수정하려 하면 거절한다. 한 업로드 묶음에서 같은 원문의 수정본을 두 개 지정하거나 같은 바이트에 서로 다른 수정 대상을 지정해도 거절한다.
- 원문 판본 행에는 `source_namespace`, `source_id`, `revision`이 함께 있다. 같은 바이트를 재사용한 **중복 참조 행**은 이 세 값을 비우고 해당 판본의 원문 행을 `original_upload_id`, `original_file_number`로 가리킨다. 이때 `revises_source_id`는 비우는 것이 아니라 최초 요청의 수정 대상(없으면 `null`)을 그대로 남긴다. `.md`가 아닌 실패 행도 요청 대상을 보존한다.
- 같은 `upload_id`를 재시도할 때는 파일 순서와 수, 각 파일의 `uploaded_by`, `file_name`, `sha256`, `revises_source_id`가 최초 요청과 같아야 한다. 중복 참조 행·과거 판본 재사용·비 Markdown 실패 행에서도 수정 대상의 생략·추가·변경은 거절한다.
- [`0014`](https://github.com/766min/Before_We_Reelforge/blob/b9ffb58313071cee9c8bc94ede39d56eecd00694/src/adapters/migrations/0014_upload_revises.sql)는 기존 `0009`를 고치지 않고 컬럼과 제약을 추가한다. 기존 `r1`·중복 참조 행은 `null`로 보존한다. 새 `r2` 이상 원문 행은 `revises_source_id IS NOT DISTINCT FROM source_id` 제약으로 수정 대상의 누락과 불일치를 모두 거절한다. 중복 참조 행은 원문 행의 이 일치 제약과 구분한다.
- 앞선 판본 중 하나라도 `FORBIDDEN`이면 새 판본도 `FORBIDDEN`으로 시작한다. 기존 판본을 나중에 금지해도 이미 있는 뒤 판본까지 금지가 전파되며, 뒤 판본의 금지가 앞 판본으로 거슬러 올라가지는 않는다. 앞선 금지가 없으면 새 판본의 공유 여부는 새 요청에서 확인한 값을 사용하고 이전 `ALLOWED`를 자동으로 물려받지 않는다.
- [사용법](https://github.com/766min/Before_We_Reelforge/blob/b9ffb58313071cee9c8bc94ede39d56eecd00694/docs/database.md#업로드-기록-보기)과 [업로드 테스트](https://github.com/766min/Before_We_Reelforge/blob/b9ffb58313071cee9c8bc94ede39d56eecd00694/tests/adapters/test_uploads.py), [기존 행 보존 테스트](https://github.com/766min/Before_We_Reelforge/blob/b9ffb58313071cee9c8bc94ede39d56eecd00694/tests/adapters/test_migrate.py)에서 이 범위를 확인할 수 있다. 화면·API에서 수정할 원문을 고르고 `revises`로 넘기는 연결은 [#45](https://github.com/766min/Before_We_Reelforge/issues/45)의 후속 범위다.

**같은 원문을 다시 올렸을 때**

- 원문 번호가 있는 행 중에 `source_namespace`와 `sha256`이 같은 행이 있으면 같은 원문으로 본다. 이 둘도 묶어 중복을 막아, 동시에 올려도 원문이 하나만 등록되게 한다.
- 원문 ID는 재사용한다. [현행 업로드 서비스](../src/reelforge/upload_service.py)는 이미 `SAVED`인 원문을 다시 저장하지 않고, 저장이 끝나지 않았으면 같은 원문 ID와 판본의 저장 작업을 이어 쓴다. 실제 Drive에서의 중복 방지 검증과 로컬 테스트 결과는 구분한다.
- 업로드 행은 하나 만들되 원문 번호 세 값은 비우고, 처음 등록한 행을 `original_upload_id`, `original_file_number`로 가리킨다. 저장 성공을 기록할 때 처음 행과 중복 행에 같은 `drive_file_id`와 `SAVED` 상태를 적는다.
- 공유 여부는 처음 등록한 행의 `sharing`을 기준으로 판단한다. 저장 코드는 다시 올린 사람의 확인값에 따라 `UNKNOWN`을 `ALLOWED` 또는 `FORBIDDEN`으로, `ALLOWED`를 `FORBIDDEN`으로 바꾼다. 이때 확인한 사람과 시각도 갱신한다. 같은 파일을 다시 올려도 `FORBIDDEN`은 유지된다. 다른 사람이 처음 등록한 원문의 `UNKNOWN`을 누가 `ALLOWED`로 바꿀 수 있는지는 논의 중이다.

**공유 여부 확인**

- 업로드 화면에서는 "공유 허용"을 미리 골라 두기로 했다 (성수 결정, 2026-12-24). 화면을 연결할 때는 올리는 사람이 직접 확인한 값을 저장 코드에 전달한다. 미리 골라 둔 상태에서 확인을 받지 못했으면 `UNKNOWN`을 전달한다.
- 원문을 외부로 보내기 전에 앱 안에서 "공유 금지" 같은 표시를 찾는다. 있으면 `sharing`이 `ALLOWED`여도 보내지 않고 사람에게 알린다.
- `UNKNOWN`은 공유 여부를 확인하지 않았거나 확인할 수 없다는 뜻이다. 행을 찾지 못하거나 파일의 해시가 다를 때도 `UNKNOWN`으로 다루고, 사람이 확인할 때까지 외부로 보내지 않는다.
- A가 `UNKNOWN`으로 등록한 원문과 같은 파일을 B가 올려 `ALLOWED`로 확인하면, 저장 코드가 최초 행을 `ALLOWED`로 바꿀 수 있다. 이 상태 변경만으로는 B에게 원문을 외부로 보낼 권한이 있다는 사실을 확인할 수 없다. P01에 업로드 조회를 연결하기 전에 그 권한을 확인할 지점과 근거를 정하고, 확인 전에는 이 `ALLOWED`를 전송 허용 근거로 사용하지 않는다.

### 원문 참조

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `source_namespace` | 문자열 | 예 | 원문을 등록한 시스템 | V1.1 |
| `source_id` | `S`와 2자리 이상 숫자. 예: `S01` | 예 | 원문을 등록한 시스템 | TIL 스키마 |
| `revision` | 문자열 | 예 | 원문을 등록한 시스템 | V1.1 |
| `location` | 문자열 | 예 | 정제 TIL | V1.1 |

### 정제 TIL

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `document_id` | 2절의 형식 | 예 | ID 발급 테이블 (6절) | V1.1 |
| `version` | 1 이상의 정수 | 예 | ID 발급 테이블 (6절) | V1.1은 문서 원장과 Drive 파일 |
| `drive_file_id` | 문자열 | 예 | Drive | V1.1 |
| `sha256` | 소문자 16진수 64자 | 예 | Drive 파일로 계산 | V1.1. 평가하고 승인한 파일이 그대로인지 확인할 때도 쓴다 |

머리말(Frontmatter) 항목은 [TIL 스키마](til/til-frontmatter.schema.json)를 따르며 여기에 옮겨 적지 않는다. Notion, PostgreSQL과의 연결은 [대조표](BEF-34-storage-mapping.md)에 있다.

**평가한 파일은 고치지 않는다.** 평가하고 승인한 내용이 그대로인지 파일 전체의 `sha256`으로 확인하기 때문이다.

- 판정, 채택 여부, 승인본 참조의 원본은 PostgreSQL에 두고, Notion에는 표시만 한다. Drive 파일에는 적지 않는다. Drive 원본의 머리말 `status`, `normalized_ref`는 `null`로 두고, 본문의 "정제 전후 비교 및 채택 기록"도 평가 전 상태로 둔다.
- 이 값을 채운 파일이 필요하면 배포 패키지를 만들 때 사본에 채운다. 사본으로 평가하거나 콘티를 만들지 않는다. 사본의 해시는 원본과 다르므로 승인할 때의 `sha256`과 비교하지 않는다.
- 문서 ID, 버전, 사실의 `ref`는 평가 전에 발급해 파일에 넣는다.
- 채택하면서 Drive 폴더를 옮겨도 내용은 바꾸지 않는다. [저장 설계](architecture/data-storage-schema.md) 2절도 새 내용을 쓰지 않고 이동하는 방식을 적었다.

### TIL 평가 기록

[평가 코드](../src/reelforge/evaluation/til.py)는 판정과 공유 결과를, [판본 비교 코드](../src/reelforge/evaluation/revision.py)는 수정 전후 비교 결과를 계산한다. [#168](https://github.com/766min/Before_We_Reelforge/pull/168)에서 [`til_evaluations` 테이블](../src/adapters/migrations/0010_til_evaluations.sql)과 [저장·조회 코드](../src/adapters/til_evaluations.py)를 추가했다. 판정, 공유 허용, 판본 비교 결과와 [TIL 채택 결정](#til-채택-결정)은 각각 기록한다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `evaluation_id` | 문자열 | 예. 중복 불가 | PostgreSQL | 평가 코드 |
| `run_id`, `rubric_version`, `evaluator` | 문자열 | 예 | PostgreSQL | `run_id`는 `workflow_runs`를 참조 |
| `document_id`, `version` | 2절의 형식 | 예 | PostgreSQL | 평가 코드의 `til_version`을 나눈 값. 두 값을 묶어 `document_versions` 참조 |
| `sha256` | 소문자 16진수 64자 | 예 | PostgreSQL | [저장 설계](architecture/data-storage-schema.md) 5절. 평가한 파일의 해시 |
| `decision` | `READY`, `REJECT`, `HOLD` | 예 | PostgreSQL | PR #53 |
| `release` | `CLEAR`, `BLOCK` | 예 | PostgreSQL | PR #53 |
| `compared_evaluation_id` | 문자열 또는 `null` | 이전 판과 비교했을 때 | PostgreSQL | 같은 표의 이전 판 평가 ID 참조 |
| `requests_resolved`, `facts_and_limits_preserved`, `new_errors` | 불리언 또는 `null` | 확인한 항목만 | PostgreSQL | 필수 요청 반영, 사실·조건 보존, 새 오류 여부 |
| `adopted` | 불리언 또는 `null` | 비교 결과가 `ACCEPT` 또는 `REJECT`일 때 | PostgreSQL | 각각 `true`, `false` |
| `created_at` | 시각 | 예 | PostgreSQL | DB가 기록한 평가 저장 시각 |

- [P02 평가 노드](../src/reelforge/review_node.py)는 이번 실행의 첫 초안 판정을 저장한다. 첫 초안이 `READY`와 `CLEAR`면 정제본 참조, 파일 해시, 평가 ID를 다음 단계에 넘긴다. `READY`가 아니고 `CLEAR`면 한 번 고쳐 쓴다. 새 판이 생기면 따로 판정해 이 실행의 첫 초안과 비교한다. 고친 판은 `READY`와 `CLEAR`이고 비교 결과도 `ACCEPT`일 때만 넘긴다. 이 실행의 첫 초안이 이미 v2 이상이어도 그보다 앞선 판과 자동으로 비교하지 않는다.
- 평가 저장 함수는 `document_versions`의 `STORED` 판본과 `external_resources`의 `DONE` Drive 작업에서 평가 대상 파일 ID와 파일 해시를 대조한다. 파일 해시는 문서 판본 발급용 해시와 구분한다.
- `til_evaluations`에는 평가자 이름, 판정·공유 결과, 비교 집계값을 저장한다. P02의 항목별 판정과 근거 위치는 서버의 비공개 판정 JSON에 남는다. DB 행만으로는 근거 위치, `request_id`별 반영 여부, 실제 작성·평가 모델의 불변 버전을 복원할 수 없다.
- 비교를 하지 않았으면 비교 ID와 네 비교 필드를 모두 `null`로 둔다. 비교를 시도했지만 결과가 `HOLD`면 비교 ID와 확인된 관찰값을 남기고 `adopted`를 `null`로 둔다. 현재 `RevisionReview`는 미확인 값을 보류로 처리하고, `til.Comparison`은 세 관찰값이 모두 확인된 경우의 불리언만 받는다.
- 같은 문서의 첫 초안과 고친 판 사이에 `STORED` 판이 있으면 P02는 비교를 건너뛴다. 비교하는 동안 사이 판의 저장이 끝났으면 받은 비교 결과도 쓰지 않는다. 고친 판의 단독 판정만 저장하고 비교 ID와 네 비교 필드를 모두 `null`로 둔다. P02 결과는 `HOLD`이고, 고친 판의 단독 판정이 `REJECT`면 `REJECT`다. 이때 DB의 `decision`은 단독 판정이라 `READY`일 수 있다. 채택 단계는 이 값만으로 고친 판을 통과시키지 않는다.
- `adopted`는 판본 비교 결과다. 콘티에 넘기기 전 아래 "TIL 채택 결정"의 조건을 함께 적용한다.
- [수정 전후 비교](evaluation-examples.md#reviewing-a-revision-after-independent-evaluation)는 이전·현재 평가 이벤트를 각각 저장해 둔 결과와 대조한다. 이전 평가 안의 `request_id`별로 `fixed`를 기록하고, 사실·조건 보존(`preserved`)과 새 오류(`new_error`)를 따로 기록한다. 중복되거나 이전 평가에 없는 요청 ID는 거부한다.
- 필수 요청 결과가 빠지거나 미확인인 경우, 보존·새 오류 여부가 미확인인 경우, 현재 평가가 보류된 경우에는 비교도 `HOLD`다. 미확인을 거짓으로 저장하지 않는다. 선택 조언은 필수 요청에서 제외한다.
- 그 외에는 현재 TIL이 `READY`이거나 현재 콘티가 `PASS`이고, 필수 요청을 모두 반영하고 기존 조건을 보존했으며 새 오류가 없어야 `ACCEPT`다. 나머지는 `REJECT`다. 이 결과로 기존 평가 판정이나 공유 권한을 바꾸지 않는다.
- 판마다 가장 최근 평가를 쓴다.
- 비교하는 두 판의 평가 기록은 `run_id`, `document_id`, `rubric_version`이 같고 뒤의 `version`이 더 커야 한다. 비교 코드와 저장 함수가 이 조건을 검사하며, SQL의 비교 평가 외래키는 참조한 행이 있는지만 확인한다. P02 밖에서 비교를 준비할 때 이전 판에 다른 실행의 평가만 있으면, 지금 실행의 같은 평가표로 다시 평가하거나 이전 실행을 이어서 한다. 다시 평가할 때도 이전 평가에서 나온 고칠 점이 해결됐는지 함께 확인한다.
- 업로드한 원문은 `document_id`가 없으므로 정제 초안과 그 뒤의 판을 비교한다.
- **공유 제한은 뒤의 모든 판에 이어진다.** 원문이나 이전 판 중 하나라도 공유 금지면 다음 판을 평가할 때마다 함께 넘겨 `BLOCK`이 되게 한다. PR #53은 비교하는 두 판만 확인하므로 이 값은 부르는 쪽이 넘겨야 한다.
- 원문 중 하나라도 `sharing`이 `ALLOWED`가 아니면 정제나 평가를 위해 외부 AI나 Langfuse로 보내기 전에 막는다. 프롬프트를 Langfuse에서 관리해도 TIL 본문은 AI 서비스로 전송되므로 이 확인은 필요하다.
- 초안에 고칠 것이 없으면 비교할 다음 판이 없어 `adopted`를 비워 둔다. 새 판을 만들지 않고 원문과 초안을 비교한다.
- 이미 처리한 글이면 평가하지 않으므로 이 기록을 만들지 않는다. PR #53은 이때 `SKIP`을 돌려준다.

### TIL 채택 결정

원문과 최초 정제본의 자동 비교 및 아래 필수 검사를 모두 통과하면 바로 콘티를 만든다. 누락이 의심되거나 비교가 불확실하거나 결과가 없으면 관리자 확인을 기다린다. 자동 비교 구현은 별도 작업이다. 비교 기능이 준비되기 전에는 결과 없음으로 처리한다.

자동 채택과 관리자 확인을 같은 [TilAdoption](../src/reelforge/contracts/adoption.py) 형식으로 남긴다. 정상 최초본은 정제본 간 비교값 `adopted`가 비어 있어도 된다. 시스템 채택 기록을 저장한 뒤에만 P04로 넘긴다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `adoption_id` | 문자열 | 예. 중복 불가 | PostgreSQL | 자동은 `system_id()`, 관리자 결정은 H00의 `request_id`. 둘 다 `basis_sha256`을 포함한다 |
| `run_id` | 문자열 | 예 | PostgreSQL | V1.1 |
| `document_id`, `version`, `sha256` | "정제 TIL"과 같다 | 예 | PostgreSQL | V1.1 7.1절. 확인한 최종본 |
| `evaluation_id` | 문자열 | 예 | PostgreSQL | 제안. 확인할 때 본 평가 |
| `sources` | JSON 목록. 원문마다 `upload_id`, `file_number`, `sha256` | 예 | PostgreSQL | 제안. 비교한 원문. 다시 올린 원문이면 처음 등록한 행을 적는다 |
| `decision` | `APPROVED`, `REJECTED` | 예 | PostgreSQL | 제안 |
| `reason` | 문자열 | `REJECTED`일 때 | PostgreSQL | V1.1 7.1절의 비채택 사유 |
| `actor` | `SYSTEM`, `ADMIN` | 예 | PostgreSQL | 자동 채택은 `SYSTEM`과 `APPROVED`만 함께 쓴다 |
| `comparison_id`, `rule_version` | 문자열 | 원문 비교 기록이 있으면 둘 다 필수 | PostgreSQL | 원문과 최초 정제본의 비교 기록 및 규칙 버전 |
| `comparison_passed` | 참, 거짓 또는 미확인 | 자동 채택은 참과 비교 기록 필수 | PostgreSQL | 누락 의심·불확실·결과 없음은 관리자가 확인한다 |
| `decided_by` | 문자열 | 관리자 결정에만 필수 | PostgreSQL | 자동 채택은 비운다 |
| `decided_at` | 시각 | 예 | PostgreSQL | 결정 시각 |

[채택 ID](../src/reelforge/adoption_ids.py)는 자동일 때 실행·문서·판본·평가 ID·파일 해시·근거 해시로 만든다. 관리자 결정은 실행·H00·정제본 참조·평가 ID·파일 해시·근거 해시·확인 회차를 담은 요청 ID를 그대로 쓴다. 파일 내용이 같아도 근거가 달라질 수 있다. 호출자는 `matches()`와 별도로 `basis_of(record)`가 현재 근거로 다시 계산한 해시와 같은지 확인해야 한다.

[0005](../src/adapters/migrations/0005_til_adoptions.sql)와 [저장·조회 코드](../src/adapters/adoptions.py)가 `til_adoptions`에 결정 이력을 보존한다. 시스템 채택은 `system_key`인 (`run_id`, `document_id`, `version`, `evaluation_id`)에만 저장소에서 조건부 고유 제약을 둔다. 같은 시도는 기존 기록을 읽고 원문·해시·비교 근거가 다르면 중단한다. 재시도로 이후의 관리자 반려를 덮지 않는다. 재평가하면 새 평가 ID로 다시 판단한다. 관리자 결정은 이력을 보존한다.

`matches()`는 최신 평가의 실행·문서·판본·평가 ID·판정·공유 결과를 승인 기록과 대조한다. 평가 원장에서 해당 평가 ID로 따로 읽은 `evaluated_sha256`, 채택 기록의 해시, 현재 파일 해시가 모두 같아야 한다. 관리자 승인에도 같은 검사를 적용한다.

호출자는 최초 정제본 `first`와 원문 비교 원장의 `OriginalComparison`을 독립적으로 조회한다. 채택 기록에서 비교 근거를 복사해 만들지 않는다. 비교 ID·규칙 버전·결과·원문 목록(업로드 ID, 파일 번호, 해시)이 채택 기록과 일치하고 비교 대상의 문서 ID·판본·해시가 최초 정제본과 같아야 한다. 수정판을 채택해도 원문 비교 대상은 최초 정제본이다. 비교 기록이 없을 때는 비교 참조가 없는 관리자 결정만 허용한다. 최신 원문 권한과 이전 판 간 비교 등 아래 나머지 검사는 호출자가 맡는다.

**확인 순서**

1. 자동 검사를 먼저 한다. 아래 조건 중 하나라도 맞지 않으면 관리자도 승인할 수 없다.
   - 가장 최근 평가가 `READY`와 `CLEAR`이고, 평가한 파일의 `sha256`이 지금 파일과 같다.
   - 그 문서의 최초본이 아니면(`document_versions`에 `STORED`인 더 낮은 버전이 있으면 실행이 달라도 최초본이 아니다) 직전 판본(`previous`)의 가장 최근 `release`가 `CLEAR`여야 하고, 최초본과 이전 판의 공유 허용(`earlier_clear`)도 확인되어야 한다. 같은 실행 내 수정판은 이전 판과 비교한 평가(`adopted`가 참이고 비교 평가 ID 일치)여야 한다. 다만 다른 실행(`previous.run_id != run_id`)에서 다시 정제해 `v2` 이상을 만들었고 같은 실행 내 이전 판 비교(`revision`)가 없으면 영구 차단(`BLOCK`)하지 않고 아래 2번에서 관리자 확인(`H00`, `"새 실행에서 다시 정제한 판본이라 관리자가 원문과 대조해 확인해야 합니다."`)으로 보낸다.
   - 모든 원문의 `sharing`이 `ALLOWED`다.
   - 파일에 적힌 문서 ID와 버전, `til_version`, 사실의 `ref`가 평가한 문서 ID와 버전을 가리킨다.
2. 최초 정제(`first.version == ref.version`)에서 원문의 사실이나 조건이 빠지거나 새 오류가 생겼는지 비교한다. 비교 결과가 명확하게 통과이면 기존 반려가 없는 경우 시스템 채택을 기록하고 넘긴다. 반려 이력이 있으면 자동으로 넘기지 않는다. 새 실행에서 다시 정제한 `v2` 이상 판본(`revision` 없음)은 이전 실행의 `OriginalComparison`이 통과였더라도 자동 채택하지 않고 항상 관리자 확인(`H00`)을 거친다. 그 외에 비교 결과가 없거나 불확실한 경우에도 관리자가 원문과 최종본을 대조한다.
3. 사람의 확인이 필요한 경우 가장 최근 결정이 `APPROVED`여야 넘긴다. `REJECTED`면 사유를 남기고 멈춘다. 1번의 공유·무결성·평가 조건은 사람이 우회할 수 없다.

- PR #53의 정제본 간 비교와 원문 대조는 별개다. 정제본끼리만 비교하면 최초 정제에서 빠진 내용을 찾기 어렵다.
- 같은 판에 결정이 여러 개면 가장 최근 결정만 쓴다. 이전 기록은 지우지 않는다.
- 콘티를 만들기 직전에 자동 검사 조건과 `evaluation_id`, `sha256`을 다시 확인한다. 승인한 뒤 다시 평가했으면 결과가 같아도 다시 확인받는다.
- 파일의 `sha256`이 바뀌었으면 다시 확인받는 것으로 끝내지 않는다. 새 버전으로 저장하고 평가부터 다시 한다.
- 콘티에는 [인계 안내](til/til-template-v2.2-handoff.md)가 정한 질문, 답, 화면 요구, 사실 목록만 꺼내 넘긴다. 처리 기록은 넘기지 않는다.
- 정상 건은 야간에 계속 진행한다. 완성 영상은 모든 경로에서 사람이 검수한다.

### 콘티와 평가

콘티 본문의 항목과 `findings`, `requests`의 안쪽 모양은 코드를 따르며 여기에 옮겨 적지 않는다.

- 콘티: [`src/storyboard/pilot.py`](../src/storyboard/pilot.py)의 `SavedStoryboard`
- 평가: [`src/reelforge/evaluation/`](../src/reelforge/evaluation/)의 `StoryboardIdentity`, `EvaluationFindings`와 `scoring.py`의 `StoryboardScore`

**콘티 후보 `storyboard_candidates`** · 수정 횟수처럼 버전이 아니라 후보 전체에 해당하는 값이다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `candidate_id` | 문자열 | 예. 중복 불가 | PostgreSQL | 콘티 코드 |
| `run_id`, `speaker_id` | 문자열 | 예 | PostgreSQL | 전체 플로우 |
| `revision_count` | 0 이상의 정수 | 예 | PostgreSQL | 전체 플로우. 평가에서 걸려 고친 횟수 |
| `technical_retry_count` | 0 이상의 정수 | 예 | PostgreSQL | 전체 플로우. 호출 실패로 다시 부른 횟수 |

`version`으로 수정 횟수를 짐작하지 않는다. 사람이 요청해 고쳐도 `version`은 오르지만 `revision_count`는 그대로다. 마스터가 쓴 횟수는 LangGraph State의 `master_revision_count`가 세고, 마스터 콘티의 `revision_count`는 올리지 않는다.

**콘티 평가 요청 `storyboard_evaluation_requests`** · [콘티 저장 코드](../src/adapters/storyboards.py)는 실행·TIL·콘텐츠 해시가 일치하고 `STORED`이며 `BLOCK`이 아닌 판본만 등록한다. 외부 전송은 별도 검사한다.

| 컬럼 | 형식 | 규칙 |
|---|---|---|
| `request_id` | 문자열 | 기본 키. 같은 ID로 다른 판본이나 입력 해시를 보낼 수 없다 |
| `issued_order` | 정수(bigint) | DB가 발급하는 고유 순번. 결과 도착 순서와 구분한다 |
| `candidate_id`, `version` | 문자열, 양의 정수 | 함께 `storyboard_versions`의 한 판본을 참조한다 |
| `target` | JSON 객체 | 실행과 모든 대상 버전을 포함한 `StoryboardIdentity` |
| `input_sha256` | 소문자 16진수 64자 | 평가 입력 전체의 해시. 콘티 내용 해시와 구분한다 |

**콘티 평가 기록 `storyboard_evaluations`** · 평가 한 번에 행 하나를 만든다. 통과, 탈락, 보류를 모두 남기고 고치지 않는다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `evaluation_id` | 문자열 | 예. 중복 불가 | PostgreSQL | 평가 코드 |
| `request_id` | 문자열 | 예. 중복 불가 | PostgreSQL | 평가 요청 한 건을 참조한다. 개별 수정 요청 ID와 구분한다 |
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
- 독립 평가의 `request_id`는 호출을, `evaluation_id`는 결과를 식별한다. [평가 모듈](../src/reelforge/evaluation/persona.py)은 호출 전에 고정한 요청 ID, 전체 입력의 `input_sha256`, 저장 콘티의 `content_sha256`을 응답과 호출자가 원장에서 읽은 기대값에 대조한다. 저장할 때도 요청의 대상과 입력 해시, 저장한 판본의 내용 해시를 확인한다.
- 호출자가 전달하는 작성자 ID `author`는 입력 해시에 포함한다. 평가자는 작성자와 같은 식별 체계를 쓴다. 페르소나의 `speaker_id`로 작성자를 추정하지 않는다.
- 원문 근거는 결과의 근거 목록과 각 발견 문제 안에서 정규 참조로 변환한다. 별칭과 정규 참조가 겹치면 본문을 각각 검증한 뒤 처음 등장한 순서로 한 번만 남긴다. `board:s1.screen` 같은 콘티 관찰은 위치와 실제 문구를 확인하고, 저장 시 `findings`의 `board_refs`로 분리한다. `evidence_refs`에는 TIL 근거만 남긴다.

- 서로 다른 판본을 비교할 때는 같은 실행·후보·TIL 판본·페르소나·템플릿·평가표·선정 정책에서 콘티 판본만 증가해야 한다. 두 평가 ID와 두 평가 요청 ID는 각각 달라야 한다. 요청 정보와 콘티 해시를 대조한 뒤 3절의 수정 전후 비교 기준을 적용한다. 같은 판본의 재채점은 이 비교에 넣지 않는다.
- 같은 콘티 판본에서는 `issued_order`가 가장 큰 요청의 결과만 쓴다. 늦게 온 예전 결과도 보존한다. 최신 요청에 결과가 없으면 `latest_evaluation()`은 `None`이다. 같은 요청을 재시도하거나 새로 요청하고, 그동안 이전 점수로 선정하지 않는다.
- 상세 기록은 아래 전송 조건을 만족하는 범위에서만 Langfuse에 둔다.
- TIL이 `CLEAR`여도 콘티를 쓰면서 공개하면 안 되는 내용이 들어갈 수 있다. 콘티의 `release`가 `CLEAR`일 때만 제작한다. 통과한 콘티와 관리자가 예외로 고른 콘티 모두 같다. `release`는 1절의 콘티 테이블에 남기고, 확인하는 방법은 BEF-16에서 정한다.

#### 외부 평가·수정과 Langfuse 기록의 사전 전송 검사

1. 최초 전송과 재시도 직전에 아래 원문·TIL 조건을 다시 확인한다. 콘티가 `BLOCK`이면 보내지 않는다. 앱 안에서 공유 금지 표시를 발견하면 `BLOCK`으로 기록하고 중단한다.
2. 해당 콘티 판본과 목적별로 수신 서비스와 프로젝트, 허용된 필드와 사용 목적을 확인한다. 외부 AI 평가, 수정 요청, Langfuse 기록은 각각 확인한다. 평가 허용만으로 trace 기록을 허용하지 않는다. 판본, 수신처 또는 전송 필드가 달라지면 이전 확인 결과를 재사용하지 않는다.
3. 실제 전송할 입력과 출력에서 비밀값과 개인정보를 제거하고 허용된 범위만 남았는지 확인한다. 권한, 범위, 제거 여부 중 하나라도 확인되지 않으면 해당 전송을 중단한다. 자동 추적·로그·오류에도 본문을 싣지 않는다. 로컬에 차단 사유만 남긴다.
4. 위 조건을 모두 충족하면 콘티의 `release`가 `UNKNOWN`이어도 허용된 목적에 한해 전송할 수 있다. 사전 검사 통과나 평가 점수로 `CLEAR`를 부여하지 않는다. 반대로 `CLEAR`도 외부 전송 권한을 대신하지 않는다.

**전송 검사 결과**

TIL 정제·평가, 콘티 생성·평가·수정, Langfuse 기록은 매번 따로 검사한다. 정제 전에는 등록된 원문을 기준으로 확인한다. 생성 전에는 채택 TIL까지, 콘티가 있으면 해당 판본까지 확인한다. 허용 목록을 정하지 않은 기능은 차단한다.

| 항목 | 형식 및 필수 여부 |
|---|---|
| `target_id`, `version` | 정제 TIL 또는 콘티 ID와 양의 정수 판본. 정제 전 원문에는 두 값 대신 `source`(SourceRef)를 사용한다 |
| `purpose` | `REFINE_TIL`, `EVALUATE_TIL`, `GENERATE_STORYBOARD`, `EVALUATE_STORYBOARD`, `REVISE_STORYBOARD`, `LANGFUSE` 중 하나 |
| `service`, `project`, `checked_at` | 수신 서비스, 프로젝트와 검사 시각. 위 항목과 함께 필수 |
| `allowed_fields` | 허용한 필드 이름 목록. 비거나 없으면 차단 |
| `sharing_ok`, `fields_ok`, `redaction_ok` | 권한·범위·민감정보 제거를 각각 확인한 결과. 하나라도 거짓이거나 미확인이면 차단 |
| `allowed`, `reason` | 위 결과로 계산하는 속성. 허용 시 사유 없음. 외부 입력으로 받지 않는다 |

원문을 합쳐 정제할 때는 실제 요청에서 얻은 원문 목록을 `RefinementBatch.sources`에 넣고, 이번 호출 직전에 원문별로 만든 `TransmissionCheck`를 `checks`에 넣는다. 검사 결과에서 입력 목록을 역으로 만들지 않는다. 원문 참조 전체(판본·위치 포함)가 빠짐없이 한 번씩 일치하고, 같은 서비스·프로젝트의 `REFINE_TIL` 검사를 모두 통과해야 한다. 빈 목록, 중복, 추가, 누락, 미확인, 금지 중 하나라도 있으면 호출 전체를 막는다.

`check_fields()`는 허용 목록과 실제 입력·출력의 필드 경로를 대조한다. 실제 전송을 담당하는 쪽에서 최신 권한과 민감정보 제거 여부를 확인하고 검사 결과를 구성한다. 검사 결과에는 본문을 넣지 않는다. [Langfuse 기록](tracing.md)은 아래 일곱 항목만 허용한다. 이 검사에서 막히면 기록만 건너뛴다. AI 작업은 자체 검사를 통과한 경우에만 계속한다. 검사 결과 자체는 실제 입력 검사나 외부 전송 권한을 대신할 수 없다.

- [추적 코드](../src/adapters/tracing.py)가 보내는 앱 정보를 `step`, `model`, `tokens`, `duration`, `error_type`, `tier`, `environment`로 대조한다. 예를 들어 `metadata.tier`는 `tier`로, SDK의 `environment`는 같은 이름으로 본다. 임의의 메타데이터나 오류 문구를 허용하지 않는다.
- `check_trace_fields()`에 이번 호출의 실제 항목 이름, 두 설정값과 승인 환경 목록을 넘겨 `fields_ok`를 구한다. 모델 등급은 `LUNA`, `SOL`, `TERA`만 받는다. 실행 환경은 추적 코드가 `APP_ENV`를 소문자로 바꾼 값이다. 미설정이면 항목을 생략한다. 값이 있으면 별도로 승인한 환경 목록에 있어야 한다. 목록이 비었거나 항목과 값이 어긋나면 차단한다.
- 허용 목록에 `tier`나 `environment`가 있으면 `TransmissionCheck.allowed`는 `fields_ok=True`만으로 허용하지 않는다. 전송 직전에 `allows_trace()`로 권한·범위·민감정보 제거 결과와 이번 전송의 항목 및 값을 함께 확인한다. 내부에서 `check_trace_fields()`를 다시 실행한다.
- 이 함수는 설정값을 저장하지 않는다. 기존 어댑터에 검사를 연결하거나 SDK가 자동으로 추가하는 속성까지 검사하지는 않는다.

**콘티를 만든 뒤에도 공유 여부를 다시 확인한다**

사람의 선택과 영상 승인을 기다리는 동안 원문이나 TIL의 공유가 금지될 수 있다. 다음 작업을 시작하거나 이어서 하기 직전마다 모든 원문의 `sharing`이 `ALLOWED`이고, 그 콘티를 만든 TIL의 가장 최근 `release`가 `CLEAR`인지 확인한다.

- 콘티 수정, 마스터 콘티 작성, 콘티 평가
- 영상 제작
- 게시 예약

하나라도 맞지 않으면 그 작업을 하지 않고 사람에게 알린다. 콘티 자체의 `release`가 `CLEAR`여도 마찬가지다. 제작과 예약 직전에는 콘티의 `release`가 `CLEAR`인지도 다시 확인한다. 평가·수정과 Langfuse 기록에는 위 사전 전송 검사도 적용한다.

### 콘티 선정

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `run_id` | 문자열 | 예 | PostgreSQL | V1.1 |
| `candidate_id` | 문자열 | 예 | PostgreSQL | V1.1 |
| `candidate_version` | 1 이상의 정수 | 예 | PostgreSQL | V1.1 |
| `evaluation_id` | 문자열 | 예 | PostgreSQL | 평가 코드 |
| `rubric_version`, `selection_policy_version` | 문자열 | 예 | PostgreSQL | 평가 코드 |
| `basis` | `SINGLE_PASS`, `TOP_SCORE`, `HUMAN_CHOICE`, `ADMIN_OVERRIDE` | 예 | PostgreSQL | 제안 |
| `selected_by` | 문자열 | 사람이 골랐을 때 | PostgreSQL | 제안 |
| `role` | `ADMIN` | 사람이 골랐을 때 | PostgreSQL | 콘티는 관리자만 고른다 |
| `override_reason` | 문자열 | `ADMIN_OVERRIDE`일 때 | PostgreSQL | 제안 |
| `status` | `ACTIVE`, `STARTED`, `CLOSED` | 예 | PostgreSQL | 제안 |
| `selected_at` | 시각 | 예 | PostgreSQL | 제안 |

80점 이상이고 필수 조건을 모두 충족해 평가 판정이 `PASS`인 콘티만 통과로 센다. 80점도 포함한다.

| 통과한 일반 콘티 수 | 다음 단계 | 선정 기록의 `basis` |
|---|---|---|
| 2개 이상, 최고점 한 편 | 최고점 콘티로 제작 조건을 확인한 뒤 자동 제작한다 | `TOP_SCORE` |
| 최고점 동점 | 최고점인 콘티 중에서만 관리자가 고른다 | `HUMAN_CHOICE` |
| 1개 | 자동으로 선정하고 제작 조건을 확인한 뒤 제작한다 | `SINGLE_PASS` |
| 0개 | 마스터가 새 콘티를 쓴다 | 이때는 선정 기록을 만들지 않는다 |

최초 선정에서 고정된 추가 점수 기준은 없다. 실제 점수는 `evaluation_id`로 조회한다. [그래프](../src/reelforge/graph.py)의 `selected_id`는 평가 결과 키다. 사유가 없으면 빈 문자열을 저장 전에 비운다.

[`SelectionRecord.matches()`](../src/reelforge/contracts/selection.py)는 선정 기록과 콘티 평가의 평가 ID, 실행 ID, 콘티 ID, 판본(`candidate_version`과 `StoryboardIdentity.version`), 평가표 버전, 선정 정책 버전이 모두 일치하는지 확인한다. 평가 ID가 같아도 TIL 평가는 콘티 선정 근거로 쓸 수 없다.

**수정 후 재평가** · 영상 검수에서 관리자가 일반 콘티 수정을 요청한 경우 [#82](https://github.com/766min/Before_We_Reelforge/pull/82)의 규칙을 적용한다. 이전 선정은 닫고 새 판본을 평가한다. 허용된 자동 수정까지 마친 뒤 다음과 같이 처리한다.

| 재평가 결과 | 다음 단계 | 선정 기록 |
|---|---|---|
| 수정본만 통과 | 제작 조건을 확인하고 진행한다 | `SINGLE_PASS` |
| 수정본과 다른 콘티가 함께 통과 | 수정본 점수가 낮거나 같아도 수정본으로 진행한다. 다시 묻지 않는다 | `HUMAN_CHOICE`에 수정을 요청한 관리자 ID와 `ADMIN`을 남긴다 |
| 수정본 최종 탈락, 다른 통과작 있음 | 한 편만 남아도 관리자가 다른 통과작 선택, 허용 횟수 내 세 편 다시 만들기, 폐기 중 고른다 | 다른 통과작을 고르면 `HUMAN_CHOICE` |
| 일반 콘티 모두 최종 탈락 | 마스터가 새로 쓴다 | 아직 선정하지 않는다 |

기존 영상 재검수와 마스터 직접 요청은 V1에서 제공하지 않는다. 공유 금지와 필수 조건 위반은 어떤 선택으로도 우회할 수 없다.

**보류와 재평가 상한** · [#94](https://github.com/766min/Before_We_Reelforge/pull/94)의 그래프는 일반 콘티 2회, 마스터 3회를 상한으로 둔다. 같은 판본의 유효 재평가도 센다. `HOLD`와 사람의 수정 요청 자체는 세지 않고, 수정 요청으로 횟수를 초기화하지 않는다. 관리자가 수정한 새 판본의 첫 유효 점수도 상한에 더하지 않는다. 그 판본에서 두 번째 유효 점수부터는 재채점으로 센다.

- 탈락한 일반 콘티는 같은 판본을 다시 채점해 통과 점수를 받아도 탈락을 유지한다. 유효한 재채점은 평가 횟수에 포함하되, 해당 판본은 자동 선정과 관리자 재선정 후보에서 제외한다.
- 관리자가 고치게 한 콘티가 보류되면 다른 통과작이 있어도 자동 제작하지 않는다. `EDIT_ON_HOLD`로 H01에서 관리자를 기다린다. 자료를 보완해 상한 안에서 재평가하거나, 다른 통과작을 고르거나, 폐기할 수 있다. 수정본 보류가 아닌 일반 평가에서 전부 보류면 입력을 확인한다.
- 제작 전 유효 재평가가 상한을 넘으면 `OVER_LIMIT`로 H01에서 멈춘다. 초과 점수로 다시 선정하지 않고 이전 선정으로도 제작하지 않는다. 관리자가 제시된 통과작 중 다시 고르거나 폐기한다. 두 대기 사유 모두 실행 상태는 `PENDING_SELECT`다.

자동 선정은 `selected_by`와 `role`을 비운다. 마스터 콘티도 미달해 관리자가 예외로 고르면 `ADMIN_OVERRIDE`와 사유를 남긴다. 예외로 고를 수 있는 범위와 제작 허용 여부는 8절에서 확인한다.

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
| 필수 조건 중 하나라도 미달 | 막음. 8절에서 확인 |
| 사실 오류 또는 지어낸 경험 | 막음 |
| 공개 제한 정보 포함 | 막음 |
| 자료 부족으로 보류 | 막음. 자료를 채워 다시 평가한다 |

평가 코드의 `EXCLUDE`는 60점 미만일 때도, 사실 오류나 지어낸 경험일 때도 나온다. 판정값만으로는 위 표를 적용할 수 없으므로, "콘티 평가 기록"의 `gates`, `fact_reversal`, `fabricated_experience`를 함께 본다. 공개 제한은 콘티 채점 코드의 입력에 없으므로 "TIL 평가 기록"의 가장 최근 `release`와 콘티의 `release`를 모두 확인한다.

### 영상

아래는 [#103](https://github.com/766min/Before_We_Reelforge/issues/103)의 저장 기준이다. 영상·검수·게시 이력 테이블은 아직 없다. 승인 전 서버 볼륨에 보관한 영상은 Drive ID 없이 검수한다. `VideoRef`는 Drive 저장을 마친 뒤에만 만든다. 승인과 저장이 끝나면 Notion `Publications`에 표시한다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `run_id` | 문자열 | 예 | PostgreSQL | V1.1 |
| `video_id` | 문자열 | 예 | PostgreSQL | 영상 식별자 |
| `version` | 1 이상의 정수 | 예 | PostgreSQL | 영상별 판본 |
| `candidate_id`, `candidate_version` | 문자열, 1 이상의 정수 | 예 | PostgreSQL | 제작한 콘티 판본 |
| `drive_file_id` | 문자열 | Drive 저장 후 | Drive | 같은 파일을 이동해도 ID 유지 |
| `sha256` | 소문자 16진수 64자 | 예 | PostgreSQL | 검수한 영상 바이트의 해시 |

**보관 기준** · [Drive 이동 및 휴지통 기능](../src/adapters/drive.py)은 구현했다. [#108](https://github.com/766min/Before_We_Reelforge/issues/108)의 기간별 알림과 정리 연결은 남아 있다.

- 미승인 상태가 7일이면 알리되 자동 폐기하지 않는다. 반려·폐기 보관 기간은 해당 결정을 내린 시점부터 7일이다. 승인 전 서버에만 있는 반려·폐기 파일은 기간이 지나면 안전 조건을 확인하고 자동 정리한다.
- 승인한 영상은 Drive `pending`에 저장하고 예약 성공 후 `approved`로 옮긴다. 예약 여부는 PostgreSQL 게시 상태로 판단한다. 이동만 실패하면 예약을 반복하지 않는다. 게시 완료를 확인한 뒤 서버 임시 파일을 정리한다.
- 승인 후 폐기하면 `rejected`로 옮기고 7일 뒤 폐기를 결정한 관리자에게 알린다. 확인을 받아야 휴지통으로 옮기며 영구 삭제하지 않는다. 검수 이력은 보존한다.
- 반려·폐기 파일 정리 직전과 재개 시 미게시, 활성 예약 없음, 정리 권한과 작업 독점, 실행·판본·해시·저장 위치 일치를 확인한다. 예약·게시 결과가 불명확하거나 외부 변경을 막지 못하면 중단한다.

### 게시 요청과 승인

M03까지 준비한 게시안을 [H02](../src/reelforge/graph.py)에서 확인한다. 게시안의 `publish_at`은 비어 있을 수 있다. H02는 승인 답변에 담긴 시각이나 게시안의 기존 시각이 시간대가 있는 미래 시각인지 검사하고, 통과한 시각으로 승인 해시를 계산한다. [#167의 렌더링 제안](https://github.com/766min/Before_We_Reelforge/pull/167)은 시각을 비워 H02로 넘긴다.

아래 표는 [게시 요청과 승인 타입](../src/reelforge/contracts/publication.py)의 필드와 H02의 승인 조건을 정리한다. H02의 `reviewed_at`은 시스템이 기록한 승인 응답 시각(`answered_at`)이다. 영상 렌더 완료 시각은 현재 [State](../src/reelforge/state.py)와 `VideoRef`에 별도 필드가 없다. 그래프는 승인 후 S01, S02 순으로 영상과 Notion 행을 저장하는 단계를 호출하도록 구성돼 있다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `caption` | 문자열 | 예 | PostgreSQL | 검수한 게시 문구. 승인 후 Notion에 표시 |
| `channel_id` | 문자열 | 예 | PostgreSQL | 승인한 채널. Notion의 `Buffer Channel ID`에 표시 |
| `publish_at` | 시간대가 있는 시각 | 승인 시 필수. 그 시점의 미래 시각 | PostgreSQL | H02에서 확정하는 게시 예약 시각 |
| `run_id`, `video_id`, `video_version` | 문자열, 문자열, 1 이상의 정수 | 예 | PostgreSQL | V1.1 |
| `video_sha256` | 소문자 16진수 64자 | 예 | PostgreSQL | 승인 대상의 `sha256` |
| `approval_digest` | 소문자 16진수 64자 | 승인했을 때 | PostgreSQL | V1.1 |
| `reviewer_id` | 문자열 | 승인했을 때 | PostgreSQL | V1.1. 승인한 사람의 `users.user_id` |
| `reviewed_at` | 시각 | 승인했을 때 | PostgreSQL | H02의 승인 응답 시각 |

관리자와 팀원 모두 영상을 승인하고 게시 시각을 정할 수 있다. 누구도 승인받지 않은 영상을 예약할 수 없다.

`approval_digest`는 실행 ID, 영상 ID, 영상 버전, 영상 파일의 해시, 게시 문구, 채널, 게시 시각 순서의 배열로 계산한다. 그래프의 `approval_digest()`를 사용하며 `video_sha256`을 `preview_sha256`에 대응시킨다. 같은 순간이라도 시간대 표기가 달라지면 해시가 달라진다. Drive 파일 ID만으로는 내용이 바뀐 것을 알 수 없어 파일 해시를 넣는다.

- V1.1에 따라 승인한 뒤 영상, 게시 문구, 채널, 게시 시각 중 하나라도 바뀌면 다시 승인받는다.
- 예약하기 직전에 Drive에서 영상을 다시 내려받는다. 확인할 수 없으면 예약하지 않는다. 받은 파일의 SHA-256 해시와 지금의 문구, 채널, 시각으로 `approval_digest`를 다시 계산한다. 승인할 때와 다르면 예약하지 않고 다시 승인받는다. Drive 파일 ID가 같아도 마찬가지다.
- **연동 전** · 현재 [Buffer 코드](../src/adapters/buffer.py)는 서버의 로컬 파일을 해시로 확인하고 확인한 바이트를 올린다. #47과 #103을 연결할 때는 Drive 원본을 다시 확인하는 단계와 실제 업로드 바이트가 그 원본과 같은지 확인하는 단계를 모두 검증한다.
- V1.1이 유지한다고 한 기존 계약 중 다시 승인받는 조건은 [저장 설계](architecture/data-storage-schema.md) 5절에, 예약 직전에 대조하는 규칙은 [그래프 설계](architecture/graph-design.md)에 있다. 해시의 구성은 BEF-35의 코드와 같다. 서인님 확인 (2026-12-25).
- 영상 재제작은 최대 2회다. 새 판본을 만들고 다시 승인받는다. 이전 판본과 승인 이력, 반려 이유는 보존한다.
- 영상을 다시 검수한 회차는 V1.1의 `review_records`에 `review_round`를 더해 남긴다. 받아들인 영상 검수 답만 센다. 중복되거나 잘못된 답, 저장 결과를 확인한 답은 세지 않는다. BEF-35 State의 `review_round`는 저장 결과를 확인한 답도 세므로 그대로 옮기지 않는다. 서인님 동의 (2026-12-25).

### 게시 상태

예약 시각과 실제 게시 시각을 구분한다. [Buffer 조회](../src/adapters/buffer.py)의 `published_at`은 `sentAt`을 읽지 못하면 비워 둔다. 게시가 확인돼도 예약 시각이나 조회 시각을 대신 쓰지 않는다.

현재 [Notion 어댑터](../src/adapters/notion.py)의 `set_publish_info`는 `Scheduled At`, `Published At`, `Buffer Post ID`, `Instagram URL`을 받는다. `None`은 쓰지 않고, 이미 기록된 게시 시각·게시물 ID·링크가 다르면 사람 확인을 요구한다. 그래프는 V01에서 게시가 확인되면 F01을 호출한다. [#171](https://github.com/766min/Before_We_Reelforge/pull/171)의 F01 노드 구현은 열린 제안이다.

V1.1 3.4절처럼 네 상태를 따로 둔다. 게시는 됐지만 기록만 실패한 경우를 표시할 수 있다. Notion에 표시할 값이며 LangGraph의 실행 상태를 대신하지 않는다.

| 상태 | 값 |
|---|---|
| 검수 | `PENDING`, `APPROVED`, `REJECTED` |
| 저장 | `PENDING`, `APPROVED`, `REJECTED`, `TRASHED`, `UNKNOWN` |
| 동기화 | `PENDING`, `PROCESSING`, `SYNCED`, `FAILED`, `UNKNOWN` |
| 게시 | `NOT_STARTED`, `READY_TO_SCHEDULE`, `SCHEDULED`, `PUBLISHED`, `CANCELLED`, `FAILED`, `UNKNOWN` |

PostgreSQL `publications.status`는 [0020_publication_cancelled.sql](../src/adapters/migrations/0020_publication_cancelled.sql)로 `'CANCELLED'`를 추가해 `'SCHEDULED'`, `'PUBLISHED'`, `'CANCELLED'`, `'FAILED'`, `'UNKNOWN'`을 허용한다. 취소로 전환할 때 기존 `buffer_post_id`는 보존하며, `CANCELLED`에서 `SCHEDULED`, `FAILED`, `UNKNOWN`으로 되돌리는 전이는 막고 `CANCELLED` 재기록 또는 실제 게시가 확인된 `PUBLISHED` 전이만 허용한다.

팀장이 예약을 바꾸면 [0022_booking_changes.sql](../src/adapters/migrations/0022_booking_changes.sql)의 `booking_changes`에 실행, 취소(`CANCEL`)·시각 변경(`MOVE`), 옮길 시각, 바꾼 사람을 Buffer에 보내기 전에 적고, Buffer에서 확인하면 `done_at`을 채운다. `done_at`이 비어 있으면 반영됐는지 모르는 것이다. 승인 해시가 가리키는 `review_records.publish_at`은 고치지 않는다. 화면에는 확인된 마지막 `MOVE`의 시각을 보여 주고, 노션 `Scheduled At`도 그 시각으로 고친다([예약 바꾸기](screens.md#예약-바꾸기)).

### 실행

V1.1의 `workflow_runs`를 바탕으로 한다. 여기서는 다른 데이터가 참조하는 항목만 정한다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `run_id` | 문자열 | 예 | PostgreSQL | V1.1 |
| `thread_id` | 문자열 | 예 | PostgreSQL | V1.1. 전체 플로우는 `run_id`를 그대로 쓴다 |
| `status` | 문자열 | 예 | PostgreSQL | 그래프의 `run_status()` 기준. H00은 `HELD`, H01은 `PENDING_SELECT`, H02는 `PENDING_APPROVAL` |
| `created_at`, `updated_at` | 시각 | 예 | PostgreSQL | V1.1 |

화면의 "재처리"는 새 상태값으로 만들지 않는다. 누가 언제 요청했는지 V1.1의 `execution_events`에 남기고, 지금 상태와 체크포인트에 맞는 단계부터 다시 한다. 외부 작업의 결과를 모르면 사람이 먼저 확인한다. 서인님 동의 (2026-12-25).

#### 실행 이력과 응답 복구

[PR #150](https://github.com/766min/Before_We_Reelforge/pull/150)부터 체크포인트에 저장된 사용자 결정만 성공으로 기록한다. `workflow_runs`에는 실행별 현재 상태를, `execution_events`에는 발생한 일을 한 행씩 남긴다. 실행 이력의 어느 필드에도 키·토큰 등 비밀값, 이름·연락처 등 개인정보, TIL·콘티 본문, 사람이 쓴 의견이나 반려 사유를 넣지 않는다. 체크포인트를 저장하기 전에 실행이 끊길 수 있으므로 실행 이력의 마지막 행만으로 승인 여부를 판단하지 않는다. [실행 기록 조회 방법](database.md#실행-기록-보기)도 함께 확인한다.

| 이름 | 형식 | 필수 | 의미 |
|---|---|---|---|
| `event_log_id` | 큰 정수 | 예 | DB가 발급한 행 번호 |
| `run_id`, `node` | 문자열 | 예 | 실행 ID와 단계 |
| `status` | 문자열 | 예 | `STARTED`, `SUCCEEDED`, `FAILED`, `UNKNOWN`, `WAITING`, `NOTIFIED` 중 하나 |
| `created_at` | 시각 | 예 | 행을 저장한 시각 |
| `answer_no` | 정수 | 응답 시 | 저장된 `answers`에서 1부터 시작하는 순번. 한 실행에서 같은 순번의 응답은 한 행만 허용한다 |
| `target`, `decision`, `actor` | 문자열 | 응답 시 | 대상 식별자 또는 해시, 결정 종류(승인·거절 등), 응답자 내부 ID. H01에서 `select`와 `reevaluate` 이외의 결정은 검증하지 않은 선택값을 남기지 않도록 `target`에 빈 문자열을 쓴다 |
| `answered_at` | 시각 | 응답 시 | 복구 시에도 보존하는 원래 응답 시각 |
| `error` | 문자열 | 아니요 | 본문이나 예외 메시지를 제외한 오류 종류 |
| `notice_key` | 문자열 | `NOTIFIED`일 때만 필수 | 실행별 알림 중복을 막는 키. 전송 시도를 기록하며 수신을 보장하지 않는다 |

**기록과 복구**

1. [실행기](../src/reelforge/runs.py)는 체크포인트에 저장된 [응답 목록 `answers`](../src/reelforge/state.py)을 순서대로 읽는다. 기존 응답을 수정하거나 삭제하지 않고 새 응답을 끝에 추가하는 순서를 전제로 한다.
2. [응답 기록 코드](../src/adapters/run_records.py)는 `(run_id, answer_no)`로 응답을 구분한다. 별도 `decision_id`를 발급하지 않는다. 알림은 계속 `(run_id, notice_key)`로 구분한다.
3. 같은 순번의 행이 있으면 `node`, `target`, `decision`, `actor`, `answered_at`을 대조한다. 모두 같으면 추가하지 않는다. 하나라도 다르면 기존 행을 보존하고 해당 순번부터 그 실행의 이력 보완을 멈춘다. 경고 로그의 예외 정보에서 실행 ID와 순번을 확인할 수 있다. 이 불일치만으로 제작과 게시가 중단되지는 않는다.

[저장 중에 실행이 멈췄을 때](database.md#저장-중에-실행이-멈췄을-때)는 응답 이력이 비어 있어도 저장된 상태에 따라 복구 방식이 다르다.

| 중단 시점 | 재개 결과와 [실행 기록 테스트](../tests/test_run_records.py)의 예시 |
|---|---|
| 응답 단계의 결과와 체크포인트 모두 저장되지 않음 | 폐기 시도는 순번을 차지하지 않는다. 같은 시각에 승인이 저장되면 승인만 한 건 남는다. |
| 응답 단계의 결과만 저장됨 | 아직 성공으로 기록하지 않는다. `proceed()`가 저장된 결과로 이어 가고 체크포인트의 `answers`에 반영되면 기록한다. |
| 체크포인트에 응답이 있지만 이력만 누락됨 | 실행이 멈추거나 다시 열릴 때 기존 형식의 `answers`도 순서대로 대조해 누락된 행을 채운다. 두 번 재개해도 같은 답을 다시 기록하지 않는다. 같은 시각에 저장된 두 답도 순번이 다르면 두 건으로 남고 새 답은 다음 순번을 쓴다. |
| 게시 예약(B01) 결과가 저장된 뒤 체크포인트 저장에 실패함 | 두 번 재개해도 기존 예약 ID로 게시를 확인한다. 예약 호출은 총 한 번이고 승인 이력도 한 건이다. |

**이전 DB에서 전환할 때**

[PR #139](https://github.com/766min/Before_We_Reelforge/pull/139) 당시에는 `(run_id, answer_no, answered_at, decision, target, actor)`가 모두 같아야 중복이었다. 체크포인트 저장 직전에 중단되면 같은 순번에 폐기와 승인이 모두 남을 수 있었다.

[0018](../src/adapters/migrations/0018_recovery_verification.sql)은 수동 게시 확인 시작 이벤트에 관리자 ID, 승인 해시, 예약 작업 키, 게시물 ID를 연결한다. 확인 시각은 이벤트 생성 시각이며 의견 원문은 저장하지 않는다. 체크포인트를 저장하기 전에도 실행을 `PUBLISHING`으로 기록해 중단 후 확인 대상으로 찾는다.

[0008](../src/adapters/migrations/0008_saved_answers.sql)은 실행별 응답 순번에 유일성 제약을 건다. [응답 순번 중복 확인](database.md#응답-순번-중복-확인)에서 중복이 나오면 마지막 행만 남기지 말고 체크포인트와 대조한다. 중복이 남아 있으면 `UniqueViolation`으로 적용이 취소된다. [마이그레이션 테스트](../tests/adapters/test_migrate.py)에서 기존 행과 제약이 유지되고 `schema_migrations`에 `0008`이 기록되지 않는 경우와 정상 적용 후 재실행해도 변경이 없는 경우를 확인한다.

**제안** · 요청 시도까지 추적해야 한다면 확정된 결정과 구분할 별도 시도 ID를 검토한다.

### 앱 설정

실행 시각은 실행마다 달라지는 값이 아니라 앱 전체 설정이다. LangGraph State에 넣지 않고 `app_settings`에 둔다. [0001_app_settings.sql](../src/adapters/migrations/0001_app_settings.sql)에서 테이블을 만들고 [설정 코드](../src/adapters/settings.py)는 값을 읽고 갱신한다.

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `key` | 문자열 | 예. 중복 불가 | PostgreSQL | BEF-37 |
| `value` | 문자열 | 예 | PostgreSQL | BEF-37 |
| `updated_by`, `updated_at` | 문자열, 시각 | 예 | PostgreSQL | 제안. `updated_by`는 관리자가 바꾸면 `users.user_id`, 자동 실행이면 `scheduler` |

- 실행 시각의 `key`는 `scan_cron`이고 `value`는 cron 문자열이다.
- 기본값은 매일 24:00이다. cron에는 24시가 없으므로 다음 날 0시인 `0 0 * * *`로 저장한다. 성수 결정 (2026-12-24), 서인님 동의 (2026-12-25).
- 시간대는 `Asia/Seoul`이다. 서버의 시간대를 따르지 않도록 스케줄러에 직접 지정한다. 성수 결정 (2026-12-24).
- DB에 저장한 값이 없을 때만 `.env`의 `SCAN_CRON`을 쓴다 (서인님 제안). `SCAN_CRON`도 비어 있으면 위의 기본값을 쓴다.
- [스케줄러](../src/reelforge/schedule.py)의 선택지는 한국 시간 00시, 06시, 12시, 18시다. 다른 값은 관리자 API에서 거절한다.
- `scan_last_run`은 시스템이 마지막으로 실행을 맡은 예정 시각이다. 시간대가 포함된 문자열로 저장한다. 같은 회차는 한 프로세스만 맡는다. 실행 완료를 뜻하지 않으며 관리자 설정 API로 바꿀 수 없다.
- `scan_cron`은 관리자만 바꿀 수 있다.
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
| 평가 판정에 `REVISE`가 없음 | 평가 코드와 전체 플로우는 `REVISE`를 쓴다 | 추가한다. V1.1에만 있는 `REJECT`, `INVALID`는 [대조표](BEF-34-storage-mapping.md)의 제안대로 넣지 않는다 |
| TIL 평가는 새 테이블보다 `review_records`와 `execution_events`를 먼저 활용 | PR #53이 판정, 공유 허용, 채택을 따로 돌려준다 | "TIL 평가 기록"과 "TIL 채택 결정"을 따로 둔다. 콘티로 넘길지를 이 값으로 판단하므로 바로 찾을 수 있어야 한다 |
| 최종 채택을 사람이 확인하는지 정하지 않음 | 정제본 간 비교만으로 최초 누락을 찾기 어렵다 | 원문 비교에서 누락이 의심되거나 결과가 없거나 불명확할 때 관리자에게 묻는다 |
| 공유가 금지된 내용은 모델에도 보내지 않음 (7.1절 T-M3) | PR #53은 부르는 쪽이 권리와 가림 처리를 확인한 뒤에만 공유 허용을 넘기라고 한다 | 화면에서는 허용을 미리 골라 두되, 올리는 사람이 확인하기 전에는 `UNKNOWN`으로 두고 보내지 않는다 |
| 실행 시각은 정하지 않음 | 회의에서 기본 시각과 선택지는 서인님이 설정하기로 했다 | 기본값은 24:00이고 선택지는 3절을 따른다 |
| `external_resources`의 `run_id`가 실행을 반드시 가리킴 | 페르소나 페이지와 업로드 파일은 실행 전에 생긴다 | 실행에서 만든 것이 아니면 비운다 |
| `review_records`에 검수 회차가 없음 | 영상을 반려하면 다시 검수한다 | `review_round`를 추가한다 |
| `Mode`에 팟캐스트가 있음 | 회의에서 V2로 넘겼다 | V1은 `pilot`만 쓴다 |
| 페르소나 ID `P00`~`P03` | 코드는 `speaker_id`를 쓰고, `P01`, `P02`는 단계 이름과 겹친다 | `speaker_id`를 쓴다 |

[전체 플로우](storyboard/flow-nodes-state.md)와 [콘티 템플릿](storyboard/파일럿_콘티_템플릿.md)은 1절과 같이 PostgreSQL에서 파일 ID를 찾아 Drive에서 이전 콘티 원문을 받는다.

[PR #69](https://github.com/766min/Before_We_Reelforge/pull/69)에서 평가 전 사실 참조를 고정하고 원본과 배포 사본을 구분했다.

[#97](https://github.com/766min/Before_We_Reelforge/pull/97)에서 관리자 확인과 재개 분기를 연결했다. `ADOPT`에서 `ASK`이면 H00에서 기다리고, 승인 후에도 `ADOPT`로 돌아가 다시 검사한다. 반려하면 종료한다. 원문 자동 비교(#99)와 실제 채택 검사·저장 연결(#86)은 남아 있다.

BEF-23의 테이블은 0004에서 만든다. 이슈의 완료 기준은 다음처럼 읽는다.

| BEF-23의 완료 기준 | 이 스키마에서의 뜻 |
|---|---|
| 저장한 콘티를 다시 꺼내면 내용과 `content_sha256`이 같다 | Drive 파일 ID, 해시, 상태를 저장한 그대로 꺼낸다. 본문의 해시 비교는 Drive 어댑터와 연결할 때 확인한다 |
| 같은 콘티 ID와 판 번호를 두 번 저장하면 거절된다 | 내용이 다르면 거절하고, 같으면 기존 결과를 돌려준다 |

## 5. V1.1 9.3절 검토 답변

2026-12-26 기준이다. [공통 마이그레이션](../src/adapters/migrate.py)은 `python -m adapters.migrate`로 번호순 SQL을 적용한다.

1. **ID 발급 테이블** · 0002에 구현했다. 발급과 재시도는 6절을 따른다.
2. **원문의 `revision` 복원:** 지금은 복원할 데이터가 없다. 원문 참조에 문자열로 보존하고, 3절의 "업로드한 파일"에서 Drive 파일과 연결한다. Notion `Source Revision` 추가 여부는 BEF-26과 BEF-34에서 정한다.
3. **원본 위치 추적** · `external_resources`는 0003에서 만든다. `run_manifests`는 미구현이다. 문서 ID, 버전, Drive 파일 ID, 해시를 함께 남긴다.
4. **수정 전후 평가 비교** · [BEF-15 전후 비교](../src/reelforge/evaluation/revision.py)는 TIL과 콘티의 독립 평가 결과를 그대로 두고 3절의 기준으로 비교한다. `review_records`는 아직 없다. `execution_events`는 [실행 이력과 응답 복구](#실행-이력과-응답-복구)를 참고한다. 평가 기록 전달과 제작 인계는 BEF-16에서 다룬다.
5. **정책 충돌:** 흐름 문서는 BEF-29에서 고친다. 평가 기준(`evals/README.md`)과 다른 점은 평가 담당인 성수가 정리한다.
6. **`Source Revision`과 `document_registry`** · 문서 발급은 구현했다. Notion `Source Revision`은 제안으로 둔다.

## 6. ID 발급 테이블

문서 ID와 버전은 [0002_documents.sql](../src/adapters/migrations/0002_documents.sql)과 [발급 코드](../src/adapters/documents.py)에서 관리한다.

- `document_registry`는 문서 하나에 행 하나다. 버전과 발급 요청은 `document_versions`, `document_version_requests`에 남긴다. 본문은 저장하지 않는다.
- 새 주제면 대주제별로 다음 번호를 발급한다. 이미 있는 주제면 기존 ID를 쓰고, 내용이 바뀐 경우에만 버전을 올린다.
- 삭제한 문서의 주제가 다시 들어오면 새 ID를 발급하지 않고 사람에게 알린다.
- 동시에 요청해도 다른 주제나 다른 내용에 같은 문서 판본을 발급하지 않는다.

**`document_registry`**

| 컬럼 | 규칙 | 근거 |
|---|---|---|
| `document_id` | 중복 불가 | V1.1 |
| `topic_id` | 대주제. 여러 문서가 공유한다 | BEF-105 |
| `source_key` | 같은 대주제 안에서 유일한 최초 원문 묶음의 SHA-256 | BEF-112 |
| `category_code` | 필수 | V1.1 |
| `last_issued_version` | 마지막으로 발급한 버전 | V1.1 |
| `created_at` | 필수 | V1.1 |
| `retired_at` | 삭제한 시각. 행은 지우지 않는다 | 제안 |

**`document_versions`**

마지막 번호만 있으면 늦게 다시 온 요청이 어느 버전을 받았는지 알 수 없다. 그래서 발급 기록을 남긴다. V1.1은 버전별 중복 방지를 기존 테이블에서 할 수 없으면 원장에서 관리하도록 했다.

| 컬럼 | 규칙 | 근거 |
|---|---|---|
| `document_id`, `version` | 둘을 묶어 중복 불가 | V1.1 |
| `content_sha256` | 필수. ID, 버전, 시각처럼 발급할 때 붙는 값을 뺀 내용의 해시. 본문에 다시 적은 ID, 버전과 사실의 `ref`도 뺀다. `draft_ref`, `previous_draft_ref`, `change_reason`을 뺄지는 구현할 때 정한다. 같은 내용으로 새 버전을 만들지 않으려고 쓰며, 평가와 승인은 파일의 `sha256`으로 확인한다 | 제안 |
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

버전은 다음 순서로 발급한다. Drive에 저장하기 전까지는 한 트랜잭션에서 처리한다.

1. `document_registry`를 잠그고 대주제와 원문 묶음으로 조회한다. 각 원문의 r1 업로드 ID와 파일 번호 쌍을 정렬해 JSON으로 해시한다. 최초 등록을 찾지 못하면 입력 파일 자체를 쓴다. 예를 들어 cicd의 해시 원문과 그 수정본은 한 문서이고 별도 CI 최적화 원문은 새 문서 1판이다. 원문 추가·제외도 새 묶음이다. 작업 키와 삭제 여부를 확인한 뒤 새 묶음이면 행을 만든다.
   - 배포 전에 기존 정제·수정 작업을 마치고 백업한 뒤 0023을 적용한다. 기존 행은 NULL로 두고 같은 작업 키·주제·내용의 재개와 해당 초안 발급 기록을 확인한 P02 수정만 허용한다. 새 실행부터 별도 발급한다. 기존 혼합 판본과 Drive 링크는 그대로 두며 과거 문서 연결은 원문별 이력을 대조한 뒤 팀 승인을 받아야 한다.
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
| 콘티 저장 | Drive 저장은 됐지만 응답을 받지 못함 | 적어 둔 파일 ID로 다시 보내고, 파일은 하나만 있다 |
| 콘티 저장 | 적어 둔 ID의 파일이 이미 있는데 내용이 다름 | 덮어쓰지 않고 `UNKNOWN`으로 둔다 |
| 콘티 저장 | 외부 쓰기를 등록하고 요청을 보내기 전에 프로그램이 멈춤 | 만료 후 다른 쪽이 이어받아 저장을 마친다 |
| 콘티 저장 | A의 요청이 처리 중일 때 만료되어 B가 이어받았고, 파일이 아직 보이지 않음 | Drive는 B가 같은 파일 ID로 다시 보낸다. Notion은 새로 만들지 않고, 확인되지 않으면 `UNKNOWN`으로 두고 사람에게 알린다. A의 요청이 늦게 끝나도 파일이나 행은 하나다 |
| 콘티 저장 | Notion 반영만 실패 | Notion만 다시 시도하고 콘티는 쓸 수 있다 |
| TIL 버전 | A로 v1, B로 v2를 발급한 뒤 A 요청을 재시도 | v1을 돌려준다 |
| TIL 버전 | 내용이 같아 v1을 받은 요청을 v2 발급 후 재시도 | v1을 돌려준다 |
| TIL 버전 | 같은 `operation_key`를 다른 문서에 씀 | 거절한다 |
| TIL 버전 | 같은 요청이 동시에 두 번 옴 | 버전과 파일이 하나씩만 생긴다 |
| 콘티 선정 | 필수 조건을 충족하고 통과한 두 편이 80점과 100점 | 100점인 콘티를 자동 선정한다. 추가로 100점이지만 필수 조건을 충족하지 못한 콘티가 있어도 통과작에 넣지 않는다 |
| 콘티 선정 | 최초 평가가 95점, 95점, 85점이고 모두 통과 | 관리자에게 95점 두 편만 보여 준다 |
| 콘티 선정 | 팀원이 콘티를 선택하거나 다시 만들거나 폐기하려 함 | 모두 거절하고 제작이나 재생성을 시작하지 않는다 |
| 영상 검수 | 팀원 또는 관리자가 검수를 통과한 영상을 승인하고 게시 시각을 정함 | 두 역할 모두 허용한다. 승인 후 시각이 바뀌면 다시 승인받는다 |
| 영상 검수 | 팀원이 영상만 다시 만들기, 콘티를 고쳐 다시 만들기 또는 폐기를 요청 | 모두 거절하고 검수를 계속 기다린다 |
| 콘티 평가 | 이전 요청이 최신 요청보다 늦게 완료됨 | 두 결과를 남기되 최신 요청의 결과만 쓴다. 최신 결과가 없으면 선정하지 않는다 |
| 콘티 선정 | 수정본 보류, 다른 통과작 한 편 | H01에서 관리자 응답을 기다린다. 상한을 넘는 재평가는 선택할 수 없다 |
| 콘티 선정 | 일반 콘티 2회 소진 뒤 관리자 수정판이 처음부터 보류됨 | 첫 유효 점수까지 평가할 수 있다. 그 뒤 같은 판본이 다시 보류되면 상한을 넘는 재채점은 막는다 |
| 영상 폐기 | 승인 후 폐기한 지 7일, 관리자 확인 없음 | 알림만 보내고 Drive 휴지통으로 이동하지 않는다 |
| 전송 검사 | 승인 목록 밖의 환경 또는 임의 모델 등급 | 추적을 차단하고 별도 허용된 AI 작업은 계속한다 |
| 콘티 선정 | 같은 선택을 두 번 보냄 | 제작이 한 번만 시작된다 |
| 콘티 선정 | 고른 뒤 재평가하거나 정책 버전이 바뀜 | 제작을 막고 다시 고르게 한다 |
| 콘티 선정 | 고른 직후, 제작 시작 전에 프로그램이 멈춤 | 같은 선택을 다시 보내면 제작이 시작된다 |
| 콘티 선정 | 다른 실행의 평가로 고름 | 거절한다 |
| 콘티 선정 | 영상 반려 후 고친 새 버전을 고름 | 이전 선정은 `CLOSED`가 되고 새 버전으로 제작한다 |
| 관리자 예외 | 사실 오류로 제외된 콘티를 고름 | 거절한다 |
| 관리자 예외 | 점수만 미달이고 필수 조건은 모두 충족한 콘티를 관리자가 고름 | 사유와 함께 저장한다 |
| 콘티 평가 | 탈락하거나 보류한 콘티를 저장 | 점수와 이유가 그대로 남는다 |
| 콘티 제작 | TIL은 `CLEAR`인데 콘티의 `release`가 `BLOCK`이거나 `UNKNOWN` | 관리자가 골라도 제작하지 않는다 |
| 콘티 평가 | 사람 요청으로 새 버전을 만듦 | `version`만 오르고 `revision_count`는 그대로다 |
| 외부 쓰기 | 등록을 잃은 쪽이 보냈다는 기록을 남기려 함 | 거절하고 요청을 보내지 않는다 |
| TIL 전달 | `READY`이고 채택됐지만 공유가 `BLOCK` | 관리자도 승인할 수 없고 콘티로 넘기지 않는다 |
| TIL 전달 | 정상 최초본에서 `adopted`가 비고 필수 검사와 원문 비교를 통과하고 반려 이력이 없음 | 시스템 채택 기록을 저장하고 관리자 대기 없이 넘긴다 |
| TIL 전달 | 같은 실행·판본·평가의 자동 채택 재시도 | 시스템 채택 행은 한 개만 남는다 |
| 원문 정제 | A 허용, B 미확인·금지 또는 B 검사 누락 | A와 B를 합친 요청 전체를 막는다 |
| 콘티 선정 | 수정본 80점과 다른 통과작 95점 | 수정본이 필수 조건을 통과하면 수정 요청자를 기록하고 수정본으로 진행한다 |
| 콘티 선정 | 수정본 최종 탈락 후 다른 한 편만 통과 | 자동 제작하지 않고 관리자가 결정한다 |
| TIL 전달 | 누락 의심, 비교 불확실 또는 비교 결과 없음 | 관리자 확인을 기다린다 |
| TIL 전달 | 고칠 것이 없는 v1을 관리자가 승인 | v2를 만들지 않고 v1을 콘티로 넘긴다 |
| TIL 전달 | 원문의 관찰 하나가 최초 정제에서 빠져 관리자가 반려 | 사유를 남기고 콘티로 넘기지 않는다 |
| TIL 전달 | 평가하고 승인함 | Drive 원본의 `sha256`이 평가 전과 같다 |
| TIL 전달 | 파일의 `ref`가 다른 버전을 가리킴 | 승인할 수 없다 |
| TIL 전달 | 평가한 뒤 또는 승인한 뒤 TIL 파일의 `sha256`이 바뀜 | 승인과 전달을 막고 새 버전으로 다시 평가한다 |
| TIL 전달 | 평가 당시 해시 A, 채택 기록과 현재 파일 해시 B | 같은 판본이어도 채택을 거절한다 |
| TIL 전달 | 다른 원문이나 다른 최초 정제본의 비교 기록을 재사용 | 채택을 거절한다 |
| TIL 전달 | 비교에서 떨어진 v2를 비교 없이 다시 평가해 `READY`가 나옴 | 승인할 수 없다 |
| TIL 전달 | v2를 평가한 뒤 v1이 재평가에서 `BLOCK`이 됨 | v2도 콘티로 넘기지 않는다 |
| TIL 전달 | 관리자가 승인했다가 반려로 바꿈 | 콘티로 넘기지 않는다 |
| TIL 전달 | 승인한 뒤 원문의 `sharing`이 `FORBIDDEN`으로 바뀜 | 콘티로 넘기지 않는다 |
| TIL 전달 | v1에 있던 관찰이 v2에서 빠졌는데, 같은 실행에서 비교 없이 v2를 평가해 `READY`만 받음 | 승인할 수 없다(`BLOCK`) |
| TIL 전달 | 새 실행에서 다시 정제해 비교(`revision`)가 없는 `v2` 이상(`previous.release == CLEAR`, `earlier_clear == True`) | 이전 실행의 원문 비교로 자동 채택하지 않고 관리자 확인(`H00`)으로 보낸다 |
| TIL 전달 | 이용자 권한으로 승인 | 거절한다 |
| 콘티 이후 | 콘티를 만든 뒤 원문의 `sharing`이 `FORBIDDEN`이 되거나 TIL이 `BLOCK`이 됨. 콘티의 `release`는 `CLEAR` | 콘티 수정과 평가, 마스터 작성, 영상 제작, 게시 예약을 각각 막는다. 멈춘 제작을 이어 할 때도 막는다 |
| 콘티 평가 | 금지 표시는 없지만 두 수신처 모두 권한·필드 범위·비밀정보 제거 중 하나가 미확인 | 외부 AI와 Langfuse에 본문을 보내지 않는다. 자동 추적과 오류 로그에도 남지 않는다 |
| 콘티 평가 | 원문과 TIL 조건 충족, 콘티는 `UNKNOWN`, 평가용 전송만 사전 확인 완료 | 허용된 입력만 AI에 보내 평가한다. Langfuse에는 본문을 전송하지 않는다. 별도 `CLEAR` 전에는 제작·예약을 막는다 |
| 콘티 평가 | 평가와 기록을 허용한 뒤 콘티를 수정해 새 판본을 만들었고 새 판본의 권한은 미확인 | 이전 판본의 허용을 물려받지 않는다. 새 판본의 본문은 어느 쪽에도 보내지 않는다 |
| 콘티 평가 | 평가용 필드만 허용된 상태에서 원문 전체를 추가로 보내려 함 | 원문 전체를 포함한 요청을 막는다. 허용된 필드만으로 다시 구성하고 전송 전에 재검사한다 |
| 콘티 평가 | 콘티가 `CLEAR`지만 재시도 전에 전송 권한이 철회됨 | 기존 허용 결과를 재사용하지 않고 전송을 막는다 |
| 콘티 평가 | 아직 평가하지 않은 콘티 본문에 "공유 금지" 표시가 있음 | 콘티 테이블의 `release`가 `BLOCK`이 되고 외부 AI와 Langfuse를 한 번도 부르지 않는다 |
| 업로드 | 여러 원문 중 하나의 `sharing`이 `FORBIDDEN`이거나 `UNKNOWN` | 외부 AI와 Langfuse를 한 번도 부르지 않는다 |
| 업로드 | "공유 허용"이 미리 골라져 있지만 올린 사람이 확인하지 않음 | `UNKNOWN`으로 저장하고 외부 AI와 Langfuse를 한 번도 부르지 않는다 |
| 업로드 | `ALLOWED`로 등록한 원문을 `FORBIDDEN`으로 다시 올림 | 원문은 하나이고 처음 행이 `FORBIDDEN`이 된다 |
| 업로드 | `FORBIDDEN`인 원문을 `ALLOWED`로 다시 올림 | `FORBIDDEN`을 유지한다 |
| 업로드 | `UNKNOWN`인 원문을 다시 올리면서 허용을 확인함 | 처음 행이 `ALLOWED`가 되고 확인한 사람과 시각이 남는다 |
| 업로드와 P01 연결 (후속 통합 검증 제안) | A가 `UNKNOWN`으로 등록한 원문을 B가 다시 올려 최초 행이 `ALLOWED`가 됐으나 B의 전송 권한은 미확인 | 외부 AI 호출이 0회인지 검증한다 |
| 업로드 | `ALLOWED`인 원문을 확인 없이 다시 올림 | `ALLOWED`를 유지한다 |
| 업로드 | `FORBIDDEN`인 원문을 고쳐 새 `revision`으로 등록 | `FORBIDDEN`으로 시작한다 |
| 업로드 | 처음 올린 파일의 Drive 저장이 실패한 뒤 같은 파일을 다시 올림 | 같은 원문 번호로 저장을 마치고 파일은 하나다 |
| 업로드 | `ALLOWED`인 원문의 본문에 "공유 금지" 표시가 있음 | 외부 AI와 Langfuse를 한 번도 부르지 않고 사람에게 알린다 |
| 업로드 | 같은 파일을 동시에 두 번 올림 | 원문 번호와 Drive 파일이 하나씩만 생긴다 |
| 업로드 | 원문 참조로 업로드 행을 찾을 수 없음 | `UNKNOWN`으로 다루고 외부로 보내지 않는다 |
| TIL 전달 | v1은 공유 금지, v2와 v3에서는 제한 표시가 빠짐 | v3도 `BLOCK`이고 콘티로 넘기지 않는다 |
| TIL 전달 | 승인한 판을 다시 평가해 `BLOCK`이 나옴 | 콘티로 넘기지 않는다 |
| 외부 쓰기 | Notion이 요청이 많다며 분명히 거절 | 잠시 뒤 다시 보내고 행은 하나만 생긴다 |
| 업로드 | `.md`가 아닌 파일이 섞여 있음 | 그 파일만 `FAILED`로 남기고 이유를 보여 준다 |
| 앱 설정 | DB와 `SCAN_CRON`에 값이 없고 서버 시간대가 UTC | 한국 시간 0시에 한 번 실행한다 |
| 앱 설정 | 선택지에 없는 시각을 저장 | 거부하고 이전 값을 유지한다 |
| 게시 승인 | 저장 결과를 확인한 답, 중복된 답, 잘못된 답이 들어옴 | `review_records`의 `review_round`가 오르지 않는다 |
| 게시 승인 | 승인 후 같은 Drive 파일 ID의 내용이 바뀜 | 예약을 막고 다시 승인받게 한다 |

## 8. 확인이 필요한 내용

답을 받은 질문은 본문에 옮기고 여기에서 지웠다.

| 질문 | 추천 | 확인할 사람 |
|---|---|---|
| 관리자가 예외로 고를 수 있는 범위를 점수 미달로 한정하는가? 필수 조건이 미달인 콘티도 막는가? [그래프 설계](architecture/graph-design.md)는 미달작의 제작을 "미합의"로 두고 막는다 | 둘 다 그렇게 한다 | 전원 |
| H00에서 반려한 TIL을 이후 다시 정제할 수 있게 할 것인가? | 현재 실행은 종료한다. 다시 정제할 절차는 미정이다 | 전원 |
| 공유 여부를 "업로드한 파일"에 적은 대로 확인해도 되는가? 관리자가 TIL을 확인할 때는 이미 외부 AI로 보낸 뒤라 전송을 막지 못한다 | 올리는 사람이 업로드 화면에서 확인하거나 "공유 금지"를 고른다. 원문에 "공유 금지" 같은 표시가 있으면 외부로 보내기 전에 앱 안에서 한 번 더 막는다 | 전원 |
| 원문을 등록한 뒤 공유 여부를 누가 바꿀 수 있는가? 금지한 것을 허용으로 푸는 경우도 정해야 한다 | 추천 없음 | 전원 |
| 게시를 예약했거나 이미 게시한 뒤에 공유가 금지되면 어떻게 하는가? | 추천 없음 | 전원 |
