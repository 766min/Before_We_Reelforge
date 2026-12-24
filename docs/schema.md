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
| 콘티의 ID, 버전, 해시 | Notion `Storyboards` | Notion | 성수 결정 (2026-12-24). 나중에 바뀔 수 있다 |
| 원문과 정제 TIL | Drive의 Markdown 파일 | Notion `Documents`에서 연결 | V1.1 |
| 영상 | Drive의 MP4 파일 | Notion `Publications`에서 연결 | V1.1 |
| 실행 상태, 확정된 승인 | PostgreSQL | Notion에 반영 | V1.1, 서인 확인 필요 |
| 평가 상세 기록 | Langfuse | Langfuse | V1.1. 점수와 이유는 전체 플로우와 BEF-23에 따라 DB에도 남긴다 |

### 콘티 저장과 수정

버전 하나마다 Drive에 파일 두 개, Notion `Storyboards`에 행 하나를 만든다.

| Notion 컬럼 (V1.1) | 넣는 값 | 근거 |
|---|---|---|
| `Candidate ID`, `Version` | 콘티 ID와 버전 | V1.1 |
| `Drive File ID` | **JSON 원본**의 파일 ID | 제안 |
| `Drive URL` | 사람이 읽을 **Markdown**의 링크 | 제안 |
| `Content Hash` | JSON에 들어 있는 `content_sha256` | 제안 |

수정할 때는 다음 순서로 이전 원문을 찾는다.

1. `Candidate ID`와 이전 `Version`으로 Notion 행을 찾는다. 행이 없거나 두 개 이상이면 멈춘다.
2. `Drive File ID`로 JSON 원본을 받는다.
3. 내용으로 다시 계산한 해시, 파일의 `content_sha256`, Notion의 `Content Hash`가 모두 같은지 확인한다. 다르면 AI를 부르지 않는다.
4. 수정본은 `Version`을 1 올려 새 파일과 새 행으로 저장한다. 이전 파일과 행은 그대로 둔다.

- Markdown은 JSON에서 만든 사본이다. Markdown을 직접 고쳐도 콘티는 바뀌지 않는다.
- `content_sha256`은 파일 바이트가 아니라 JSON 내용의 해시다. 계산은 [`pilot.py`](../src/storyboard/pilot.py)의 `_content_sha256`이 한다.
- Notion은 같은 ID와 버전이 두 번 저장되는 것을 막지 못한다. 중복은 아래 PostgreSQL 콘티 테이블이 거절한다.

### PostgreSQL 콘티 테이블 (BEF-23)

콘티 본문은 넣지 않고 Drive 파일을 가리키는 값만 둔다. 성수 결정 (2026-12-24).

| 컬럼 | 형식 | 필수 | 뜻 |
|---|---|---|---|
| `candidate_id` | 문자열 | 예 | 콘티 ID |
| `version` | 1 이상의 정수 | 예 | 콘티 버전 |
| `drive_file_id` | 문자열 | 예 | JSON 원본의 Drive 파일 ID |
| `content_sha256` | 소문자 16진수 64자 | 예 | JSON에 들어 있는 해시 |

- `candidate_id`와 `version`의 조합은 중복될 수 없다. 새 버전을 저장해도 이전 버전의 행은 남긴다.
- 점수, 이유, 수정 횟수는 이 테이블에 넣지 않고 따로 저장한다. 탈락하거나 보류한 콘티도 남긴다.
- Drive 저장과 테이블 저장 중 하나만 성공했을 때의 처리는 구현할 때 정한다.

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

나머지 머리말(Frontmatter) 항목은 **템플릿 확인 전**이다. TIL 템플릿 2.1과 JSON 스키마 파일을 받은 뒤 채운다.

### 콘티와 평가

이미 코드에 있어 여기에 항목을 옮겨 적지 않는다.

- 콘티: [`src/storyboard/pilot.py`](../src/storyboard/pilot.py)의 `SavedStoryboard`
- 평가: [`src/reelforge/evaluation/`](../src/reelforge/evaluation/)의 `StoryboardIdentity`, `EvaluationFindings`와 `scoring.py`의 `StoryboardScore`

### 콘티 선정

| 이름 | 형식 | 필수 | 원본 | 근거 |
|---|---|---|---|---|
| `run_id` | 문자열 | 예 | PostgreSQL | V1.1 |
| `candidate_id` | 문자열 | 예 | PostgreSQL | V1.1 |
| `candidate_version` | 1 이상의 정수 | 예 | PostgreSQL | V1.1 |
| `basis` | `SINGLE_PASS`, `HUMAN_CHOICE`, `ADMIN_OVERRIDE` | 예 | PostgreSQL | 제안 |
| `selected_by` | 문자열 | 사람이 골랐을 때 | PostgreSQL | 제안 |
| `role` | `USER`, `ADMIN` | 사람이 골랐을 때 | PostgreSQL | 회의의 두 권한 |
| `selected_at` | 시각 | 예 | PostgreSQL | 제안 |

`basis`는 회의에서 정한 세 경우를 구분한다. 통과가 1개면 `SINGLE_PASS`, 2개 이상에서 사람이 고르면 `HUMAN_CHOICE`, 마스터 콘티도 미달이라 관리자가 고르면 `ADMIN_OVERRIDE`다.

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
| `approval_digest` | 소문자 16진수 64자 | 승인했을 때 | PostgreSQL | V1.1 |
| `reviewer_id` | 문자열 | 승인했을 때 | PostgreSQL | V1.1 |
| `reviewed_at` | 시각 | 승인했을 때 | PostgreSQL | V1.1 |

V1.1에 따라 승인한 뒤 영상, 게시 문구, 채널, 게시 시각 중 하나라도 바뀌면 다시 승인받는다. `approval_digest`는 이 네 가지를 함께 계산한 해시로 제안한다. V1.1은 "기존 계약을 유지한다"고 했지만 그 계약의 내용이 없어, `v1-workflow.md`를 받으면 대조한다.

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

## 4. V1.1에서 바꿀 내용

| V1.1 | 지금 | 제안 |
|---|---|---|
| 콘티를 Markdown으로 저장 | 코드는 JSON 내용으로 해시를 계산한다 | Drive에 JSON 원본과 Markdown 사본을 함께 둔다 |
| 후보마다 평가 1회, 다시 쓰지 않음 | 평가 기준은 1회 수정과 재평가를 허용한다 | 후보 ID는 그대로 두고 버전을 올린다 |
| 통과 1개는 자동 선택하되, 사람이 고르는 안과 합의 전 | 회의에서 자동으로 정했다 | 선정 이유를 `basis`에 남긴다 |
| 마스터 콘티도 미달일 때 미정 | 회의에서 관리자가 고르기로 했다 | `ADMIN_OVERRIDE`로 남긴다. 평가 기준과 전체 플로우는 이때 제작을 막으므로 두 문서도 맞춰야 한다 |
| Notion에서 검수 결정을 입력 | 회의에서 UI로 바꾸고 Notion에 반영하기로 했다 | PostgreSQL에서 확정하고 Notion에 반영한다 |
| 평가 판정에 `REVISE`가 없음 | 평가 코드와 전체 플로우는 `REVISE`를 쓴다 | 추가한다. V1.1에만 있는 `REJECT`, `INVALID`를 남길지는 BEF-34에서 정한다 |
| `Mode`에 팟캐스트가 있음 | 회의에서 V2로 넘겼다 | V1은 `pilot`만 쓴다 |
| 페르소나 ID `P00`~`P03` | 코드는 `speaker_id`를 쓰고, `P01`, `P02`는 단계 이름과 겹친다 | `speaker_id`를 쓴다 |

[전체 플로우](storyboard/flow-nodes-state.md)와 [콘티 템플릿](storyboard/파일럿_콘티_템플릿.md)은 이전 콘티 원문을 DB에서 찾는다고 적었다. 1절의 결정은 이를 Drive와 Notion에서 찾는 것으로 바꾼다. 승인되면 두 문서와 BEF-23도 고친다.

## 5. V1.1 9.3절 검토 답변

2026-12-24에 저장소를 확인한 결과다.

1. **ID 발급 테이블:** 없다. 테이블, 마이그레이션, 시퀀스가 하나도 없고 DB 연결 코드만 있다. 6절의 테이블을 만든다.
2. **원문의 `revision` 복원:** 지금은 복원할 데이터가 없다. 원문 참조에 문자열로 보존한다. Notion `Source Revision` 추가 여부는 BEF-26과 BEF-34에서 정한다.
3. **원본 위치 추적:** `run_manifests`와 `external_resources`가 아직 없다. 참조에는 문서 ID, 버전, Drive 파일 ID, 해시를 함께 남긴다.
4. **수정 전후 평가 비교:** `review_records`와 `execution_events`가 아직 없다. 비교 방식은 BEF-15와 BEF-16에서 정한다.
5. **정책 충돌:** 흐름 문서는 BEF-29에서 고친다. 평가 기준(`evals/README.md`)과 다른 점은 평가 담당인 성수가 정리한다.
6. **`Source Revision`과 `document_registry`:** `document_registry`는 만들기로 했고, 팀 승인 후 구현한다. `Source Revision`은 제안으로 둔다.

## 6. ID 발급 테이블

문서 ID가 겹치지 않도록 PostgreSQL에 `document_registry`를 만든다. 성수 결정 (2026-12-24). 테이블 구현은 팀 승인 후 별도 이슈로 한다.

- 문서 하나에 행 하나다. 본문은 저장하지 않는다.
- 새 주제면 대주제별로 다음 번호를 발급한다. 이미 있는 주제면 기존 ID를 쓰고, 내용이 바뀐 경우에만 버전을 올린다. 같은 요청을 다시 실행하면 기존 버전을 쓴다.
- 동시에 요청해도 같은 번호나 버전이 나오지 않아야 한다. 번호를 올리는 방법은 구현할 때 정한다.

| 컬럼 | 규칙 | 근거 |
|---|---|---|
| `document_id` | 중복 불가 | V1.1 |
| `topic_id` | 중복 불가 | V1.1 |
| `category_code` | 필수 | V1.1 |
| `last_issued_version` | 마지막으로 발급한 버전 | V1.1 |
| `created_at` | 필수 | V1.1 |
| `retired_at` | 삭제한 시각. 행은 지우지 않는다 | 제안 |

## 7. 확인이 필요한 내용

| # | 질문 | 추천 | 확인할 사람 |
|---|---|---|---|
| 1 | BEF-23의 완료 기준 "저장한 콘티를 다시 꺼내면 내용과 `content_sha256`이 같다"를 1절에 맞게 바꿔도 되는가? | "Drive 파일 ID와 해시를 저장하고 그대로 꺼낸다"로 바꾼다. 본문을 받아 해시를 비교하는 일은 Drive 어댑터(BEF-36)와 연결할 때 확인한다 | 민지 |
| 2 | 콘티의 `Drive File ID`는 JSON, `Drive URL`은 Markdown에 연결해도 되는가? | 그렇게 한다. 새 컬럼이 필요 없다 | 서인 |
| 3 | 승인은 PostgreSQL에서 확정하고 Notion에 반영하는가? | 그렇게 한다 | 서인 |
| 4 | TIL ID를 2절의 형식으로 하는가? | 그렇게 한다. 현재 콘티와 평가 코드의 검사를 통과한다 | 민지, 서인 |
| 5 | 영상 테이블을 PostgreSQL에도 두는가? | 추천 없음 | 전원 |
| 6 | 재검수 회차를 어느 컬럼에 남기는가? | `review_records`에 `review_round`를 추가한다 | 서인 |
| 7 | 실행 전에 있는 페르소나 페이지도 `external_resources`에 넣는가? V1.1에서는 실행 하나에 반드시 연결된다 | 추천 없음 | 서인 |
| 8 | 콘티 쪽 스키마 변경점 약 3개는 무엇인가? | 받은 뒤 반영한다 | 서인 |
| 9 | TIL 템플릿 2.1, JSON 스키마 2개, `v1-workflow.md`는 어디에 있는가? | 받은 뒤 3절을 채운다 | 전원 |
| 10 | 통과한 콘티가 2개 이상일 때 관리자만 고르는가, 이용자도 고르는가? | 정할 때까지 `role`은 둘 다 허용한다 | 전원 |
| 11 | UI의 "재처리"를 어느 상태값으로 남기는가? 3절의 네 상태에는 없다 | 추천 없음 | 서인 |
| 12 | 코드가 이전 콘티를 찾을 때 Notion과 PostgreSQL 중 어디를 보는가? 두 곳에 같은 ID, 버전, 파일 ID, 해시가 있다. 1절은 Notion 기준으로 적었다 | PostgreSQL에서 찾고 Notion은 사람이 보는 용도로 쓴다 | 성수 |
