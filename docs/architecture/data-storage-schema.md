# Before We Reelforge | 데이터 저장 구조 및 DB 스키마 V1.2

2026-12-24 · 파일럿 V1 · 저장 설계 개정안 · [설계 안내](README.md) · [저장 항목 대조표](../BEF-34-storage-mapping.md)

원문은 2026-12-23 작성한 `reelforge-data-storage-schema-v1.1.md`다. 문서·버전 식별 규칙과 평가 이력 구조를 유지하고, `2026-12-24-meeting.md` 1~4절과 서인의 80점 포함 확인을 반영했다. V1.2는 이 문서의 개정 번호다.

**확정** — Markdown 파일럿 입력, UI의 상태 변경을 Notion에 반영, 관리자와 이용자 구분, APScheduler 설정 저장, 콘티 선정과 최종 영상 검토, Slack 알림.

**설계 제안** — 아래 저장 위치, 관계, 필드명, 제약, 처리 순서는 구현 검토안이다. PostgreSQL 물리 스키마는 현재 [SQL 파일 `0001`~`0016`](../../src/adapters/migrations/)으로 앱 설정, 문서 ID·버전 발급, `external_resources`, 콘티와 콘티 평가, TIL 채택 결정, 계정·로그인·이메일 인증·시도 제한, 실행 상태와 이벤트, 업로드 파일(수정 판본·논리 삭제 포함), 학습 질문·변경 이력·탐지 커서, TIL 평가 기록, 영상·검수·게시 테이블까지 만들었고, 체크포인트는 LangGraph 공식 체크포인터가 관리한다. `run_manifests`, 원문·최초 정제본 비교 기록([#99](https://github.com/766min/Before_We_Reelforge/issues/99)), `T-X3` 항목별 누락 근거 형식은 아직 없거나 미결정이다. 영상은 승인한 뒤 2절의 `pending`에 저장하고, 예약하면 `approved`, 승인 후 폐기하면 `rejected`로 옮긴다(12/25 서인·민지 합의). 저장, 이동, 휴지통 기능은 있지만 부르는 노드는 아직 없다. 자세한 규칙은 [영상 파일의 생명주기](../BEF-34-storage-mapping.md#영상-파일의-생명주기)에 있다.

## 1. 저장소별 책임

| 저장소 | 원본 또는 책임 | 버전 및 식별 |
|---|---|---|
| Google Drive | 페르소나 MD, TIL 원본·정제본 MD, 콘티 JSON 원본과 MD 사본, 검수·승인·반려 MP4 | 논리 ID, 버전, Drive File ID, SHA-256 |
| Notion | 문서 목록, 관계, 검수 결정 표시, 평가 요약, 게시 현황 | Notion page ID, Relation, 외부 ID 및 URL |
| PostgreSQL | 실행 상태, 체크포인트, 승인 확정, 중복 방지, 외부 작업 및 복구 이력 | run_id, thread_id, 업무 키 |
| GitHub | 코드, MD 템플릿, YAML 정책, 스키마, 평가 테스트셋 | Git commit SHA, 정책 버전 |
| Langfuse | 생성·평가 프롬프트, trace, 상세 평가 및 실험 | prompt name/version, trace ID |
| 로컬 runtime | 렌더링 중간 파일, 음성, 도식, 임시 MP4 | run_id, 파일 해시 |
| Buffer | 미디어 업로드, 예약 및 게시 상태 | buffer_asset_id, buffer_post_id |

Notion에는 MD 본문이나 MP4를 중복 적재하지 않는다. 운영 요약 및 게시 캡션은 예외적으로 저장한다. PostgreSQL은 시스템 상태의 기준이며 Notion은 UI에서 확정한 결정을 표시하는 조회 화면이다. 비밀키와 OAuth 토큰은 서버의 비밀 저장소에서 관리한다.

```mermaid
flowchart TD
    L[LangGraph Orchestrator] <--> P[(PostgreSQL)]
    G[GitHub: templates / YAML / tests] --> L
    L <--> F[Langfuse: prompts / traces / scores]
    L <--> D[Google Drive: MD / MP4]
    L <--> N[Notion: metadata / HITL]
    U[이용자 · 관리자] --> UI[업로드 · 검토 화면]
    UI -->|결정 · 설정 변경| L
    L -->|저장한 실행 시각| A[APScheduler]
    A -->|회차 시작| L
    L --> S[Slack 알림]
    L <--> B[Buffer MCP]
    B --> I[Instagram]
```


### 1.1 식별·버전의 원본 책임(정합성 보완)

| 구분 | 담당 원본 | 기존/연결 식별자 | 확정 또는 제안 |
|---|---|---|---|
| TIL 논리 문서 식별자 | **서버/DB의 원자적 발급 원장** | `document_id` = `TIL-{대주제코드}-{3자리 이상 순번}` | V2.2에서 유지한 문서 ID 규격. 번호 중복/재사용 금지. 원장 구조는 [공통 스키마](../schema.md#6-id-발급-테이블)를 따른다. 테이블과 [발급 코드](../../src/adapters/documents.py)를 P01과 P02 수정 단계에서 사용한다 |
| 원문 | 원본 등록 범위 + 원본 시스템 | `(source_namespace, source_id, revision)` | 템플릿/Manifest의 출처 참조. `revision`은 **문자열** |
| 정제 TIL 버전 | 문서 원장 + Drive 파일 | `(document_id, version)` | `version`은 **양의 정수**, 버전별 MD 및 Notion 행 하나 |
| 파일 위치 | Google Drive | `drive_file_id` + 부모 폴더 ID | Drive 경로명보다 File ID가 외부 참조의 기준 |
| 실행 | PostgreSQL | `run_id`, `thread_id`, `config_rev` | 문서 ID와 결합·동일시하지 않음 |
| 평가 추적 | Langfuse + PostgreSQL | `trace_id`/`review_id` 및 입력 문서 버전 | 원문 판정, 수정 전후 검사, 선택/차단 내역 구분 |

**유일성의 정확한 의미:** 하나의 학습 질문에 부여한 `document_id`는 프로젝트 전체에서 다른 문서에 재할당하지 않는다. 단, 같은 논리 문서의 후속 버전들은 **같은 `document_id`를 반복 사용**한다. 따라서 버전 행의 유일성은 `(document_id, version)`이고, 0023 이후 발급하는 문서는 등록 원장에서 `document_id`와 `(topic_id, source_key)`가 각각 유일하다. 한 대주제 안에서도 최초 원문 묶음에 따라 문서가 나뉜다. Notion Text/Number 속성만으로 SQL 유일성을 강제할 수 없다. 삭제한 ID/번호를 재사용하지 않는다. 카테고리가 바뀌어도 발급 ID는 유지한다.

`document_id`는 `TIL-DOC-001` 같은 **시스템 발급** 값이다. 2.1 샘플 문서/ZIP의 초기 번호와 `manifest.next_document_sequence`·`next_source_sequence`는 **예약된 DB 번호가 아니므로** 실제 발급 시 원장 대조가 필수다. `schema_version: '1.0'`, `template_version: '2.1'`, `version: 3`, 원문 `revision: 'r2'`는 서로 다른 독립 축이며 동등 비교하지 않는다.

### 1.2 원문부터 게시까지의 논리 관계

> 원문 · database-architecture.md의 통합 ERD. 3절은 Notion 행의 연결, 4절은 영속 저장 제약을 다룬다.

~~~mermaid
erDiagram
  RAW }o--o{ DOCUMENT_VERSION : 근거
  RUN ||--o{ DOCUMENT_VERSION : 정제
  DOCUMENT_VERSION ||--o{ STORY_VERSION : 생성
  PERSONA_VERSION ||--o{ STORY_VERSION : 작성
  STORY_VERSION ||--o{ EVALUATION : 평가
  STORY_VERSION ||--o{ VIDEO : 제작
  VIDEO ||--o{ REVIEW : 검토
  VIDEO ||--o{ PUBLICATION : 예약
~~~

한 콘티 버전은 한 화자 버전을 사용한다. 정제본은 여러 원문을 참조할 수 있다. 복수 영상과 예약은 수정·재예약 이력이며 동시 게시 허용을 뜻하지 않는다.

## 2. Google Drive 폴더 구조

```text
Before-We-Reelforge/
├── 01_personas/
│   └── {persona_id}/v{version:03}.md
├── 02_til_raw/
│   └── {source_namespace}/{source_id}/{source_revision_key}/original.md
├── 03_til_normalized/
│   └── {category}/{document_id}/
│       ├── draft/v{version:03}.md             # P01 원형 보존
│       ├── reviewed/v{version:03}.md          # P02 수정·검수본 (미채택 포함)
│       └── adopted/v{version:03}.md           # 최종 채택된 실제 파일 (이동 가능)
├── 04_storyboards/
│   ├── {candidate_id}-v{version:03}.json      # 원본
│   └── {run_id}/{candidate_id}/v{version:03}.md  # 사람이 읽을 사본 (아직 구현하지 않음)
└── 05_media/
    ├── pending/{run_id}/video-v001.mp4
    ├── approved/{run_id}/video-v001.mp4
    └── rejected/{run_id}/video-v001.mp4
```


폴더 경로는 **운영 Drive의 예시 저장 위치**이며 실제 Drive 폴더 ID를 설정에 등록한다. 원본 `source_revision_key`는 문자열 `revision`의 안전한 파일/폴더 표현(동일 값의 일대일 매핑 또는 별도 인덱스)이다. `RAW` 원문은 **절대 재작성하지 않는다**.

**ZIP·Manifest와 Drive 경로는 다른 네임스페이스:** V2.1에서 유지한 V2.2 ZIP 문서 경로는 **`{category}/{document_id}_{topic_id}.md`** 이며 `manifest.documents[].path`는 **해당 ZIP 루트 상대 경로**다. 이 경로는 Drive의 `03_til_normalized/{category}/{document_id}/{stage}/vNNN.md`와 같을 필요가 없고, `manifest.path`를 Drive File ID나 Drive 위치로 쓰면 안 된다. 각 배포 ZIP은 특정 버전의 문서 스냅샷이며, `documents[]`는 Frontmatter 스냅샷과 `path`, **MD 전체 바이트 `sha256`**를 보유한다. ZIP 내 `document_id`·`topic_id`는 각 패키지 안에서 중복하지 않는다(여러 버전을 담을 경우 ZIP 스냅샷을 분리하거나 Manifest의 유일성 규격에 맞게 구성). ZIP의 `sources[]`는 `source_id + revision + contributor + filename + learning_record + public_url`로 출처를 표현한다. `manifest`는 배포 인덱스이지 등록 원장이나 실행 DB가 아니다.

**P01/P02/채택 위치 및 단계:**

| 단계 | Drive 실물 | Document 행의 의미 | 동일 ID/버전 처리 |
|---|---|---|---|
| P01 통합 초안 | `draft/vNNN.md` | `Type=NORMALIZED`, `Version Status=DRAFT`, `Review Status` 비움 | 생성한 원형을 변경 불가로 남기고 `draft_ref`를 버전별 File ID에 해석 |
| P02 검수·보완본 | `reviewed/vMMM.md` | `Review Status`에 현재 V1 결과, `Version Status=DRAFT` | 내용 또는 저장 메타 변경이 있으면 같은 `Document ID`의 **다음 `Version`**, 이전 참조 보존 |
| 최종 채택 정제본 | `adopted/vMMM.md` | `Version Status=ACTIVE`, `Review Status=READY`일 때에만 후보 | 별도 새 내용을 쓰지 않고 최종 검수 파일을 **이동**한다면 File ID/Version 유지; 채택 기록은 별도로 보존 |
| 미채택/대체본 | 원래 `draft/` 또는 `reviewed/` 유지 | `DRAFT` 또는 `SUPERSEDED`; 사실 READY여도 미채택 가능 | 삭제·덮어쓰기 없이 참조/이유 보존 |

예: `TIL-DOC-001`의 P01 초안 v1 → P02 보완본 v2 → **v2 최종 채택**. 이 예시는 단계와 문서 버전을 구분하기 위한 **제안**이며 P02의 실제 반복 횟수/재개 조건을 확정하지 않는다. 동일 저장 요청 재시도는 기존 버전을 재사용하고 내용 변경 없는 평가·채택 이벤트만으로 버전을 올리지 않는다. `normalized_ref`는 **시스템이 최종 READY로 확인한 채택본의 실제 File ID+버전**을 해석 가능하게 기록하며, 사실 판정만 READY인 미채택본에 연결하지 않는다.

폴더 경로는 논리적 예시이며 실제 Drive 폴더 ID를 설정에 등록한다. 영상 이동 시 동일 파일의 부모 폴더를 변경한다. 원본 TIL은 변경하지 않으며 새 버전은 신규 파일로 저장한다. 승인 후 폐기한 영상은 `rejected`로 옮긴다. 폐기를 결정한 시점부터 7일이 지나면 그 결정을 한 관리자에게 알리고, 확인을 받은 뒤에만 휴지통으로 옮긴다(성수·서인 결정, 12월 26일). 자동으로 휴지통에 보내지 않고 영구 삭제도 하지 않는다. 승인 전에 반려·폐기한 영상은 Drive에 올리지 않는다. 지우거나 버리기 전에 확인할 조건은 [대조표](../BEF-34-storage-mapping.md#영상-파일을-지우거나-버리기-전-조건)를 따른다. 알림과 호출 코드는 아직 없다.

## 3. Notion DB 관계

```mermaid
erDiagram
    DOCUMENTS }o--o{ DOCUMENTS : source_documents
    DOCUMENTS }o--o{ STORYBOARDS : source_til
    PERSONAS ||--o{ STORYBOARDS : persona
    STORYBOARDS ||--o{ PUBLICATIONS : selected_storyboard
    DOCUMENTS o|--o{ DOCUMENTS : previous_version
    PERSONAS o|--o{ PERSONAS : previous_version
    PUBLICATIONS o|--o{ PUBLICATIONS : previous_version
```

Notion Relation은 SQL FK와 달리 유일성·참조 무결성을 강제하지 않는다. 코드에서 검증한다. 각 행은 특정 버전 하나를 나타낸다. Documents/Personas는 논리 ID+Version, Storyboards는 Candidate ID+Version, Publications는 Video ID+Video Version을 업무 식별 키로 사용한다. Publication ID는 각 발행 관리 행의 고유 식별자다. 파일럿 콘티는 여러 원문과 화자 한 명을 참조한다. 팟캐스트의 복수 화자 관계는 V2로 이관한다.


**Relation 식별 규칙:** Notion의 `Documents` 한 행은 **한 버전**이며, `Source Documents`/`Source TIL`은 최신본으로 자동 치환하지 않고 평가·생성 당시의 **정확한 버전 행**을 가리킨다. `Source Documents`는 `(source_namespace, source_id, revision, location)` 기준으로 실제 원본과 검증하고, `Previous Version`은 동일 논리 ID의 직전 버전을 가리킨다. Notion 페이지 자체의 ID도 `external_resources`로 추적하고, 페이지 제목은 식별키로 사용하지 않는다.

### 3.1 Documents DB — TIL 원본 및 정제본

| 컬럼명 | Notion 타입 | 설명 |
|---|---|---|
| Title | Title | 문서 제목 |
| Document ID | Text | 논리 문서 ID |
| Version | Number | 문서 버전 |
| Type | Select | RAW / NORMALIZED |
| Category | Select | Docker / RAG / Orchestration 등 |
| Keywords | Multi-select | 세부 주제 |
| Author | Person | 작성자 또는 담당자 |
| Drive File ID | Text | 버전별 파일 ID |
| Drive URL | URL | 열람 링크 |
| Content Hash | Text | SHA-256 |
| Source Documents | Relation → Documents | 정제본의 원본 버전들 |
| Previous Version | Relation → Documents | 직전 버전 |
| Review Status | Select | READY / REJECT / HOLD / SKIP; 미평가 시 비워둠 |
| Version Status | Select | DRAFT / ACTIVE / SUPERSEDED |
| Review Reason | Text | P02 사유 요약 |
| Created At | Created time | 등록 시각 |
| Updated At | Last edited time | 페이지 수정 시각 |
| Source Revision | Text **(조건부 신규 제안)** | **RAW에만** 원문의 실제 `revision` 문자열. 기존 숫자 `Version`으로 이 값을 대체할 수 없어 정확한 조회가 필요한 경우에만 추가 검토. TIL 정제본은 비움. |


**Documents ID 매핑 규칙(신규 테이블 추가 없이 Notion 기존 DB 우선):**

| 문서 종류 | Notion `Document ID` | Notion `Version` | 원본 참조/매핑 |
|---|---|---|---|
| `RAW` | 예: `SRC::{source_namespace}::{source_id}` (제안된 정규화/이스케이프 규칙 적용) | 동일 원문 논리 ID의 수집 등록 회차용 양의 정수 | 실제 원문 버전 문자열 `revision`은 `Source Revision` 또는 등록 원장의 대응표에 보존. `(source_namespace, source_id, revision)` → RAW 한 버전 행 |
| `NORMALIZED` P01/P02/채택 | 실제 Frontmatter `document_id`, 예 `TIL-DOC-001` | 실제 Frontmatter `version` 정수 | 하나의 `document_id`에 버전 행 여러 개. `source_refs[]`는 **소속 원문의 RAW 레코드**로 연결 |

`RAW`의 내부 논리 ID는 **원문 관리용 네임스페이스 키**이지 TIL Frontmatter의 `document_id`에 쓰는 `TIL-...` 값이 아니다. `RAW Version=2`는 **원문 revision='2026-12-23-r3'를 뜻하지 않는다**. 원문 `revision`은 문자열이므로 실제 원문 버전과 숫자 `Version`의 대응을 보존해야 한다. 원문 조회 시 먼저 `(namespace, source_id, revision)`으로 RAW 행/Drive 파일을 결정한 뒤 `location`을 검증한다. `source_id`만으로 다른 namespace의 S01을 결합하면 안 된다.

**유일성 검증:** Notion에서 `(Document ID, Version)` 중복·`Drive File ID` 중복이 발견되면 기록 동기화를 중단하고 PostgreSQL 원장에서 실제 한 건을 확정한다. `topic_id`, `source_namespace`, 전체 Frontmatter `source_refs` 등은 Markdown·Manifest 또는 `run_manifests.source_refs`에 둔다. 기존 `Category`, `Source Documents`, `Review Status`, `Version Status`만으로 운영 목록을 관리하고 Frontmatter 전 필드의 Notion 복제를 금지한다.

### 3.2 Personas DB — 페르소나

| 컬럼명 | Notion 타입 | 설명 |
|---|---|---|
| Name | Title | 페르소나 이름 |
| Persona ID | Text | 마스터와 일반 화자의 고유 ID. 기존 P00 대응은 미정 |
| Version | Number | 버전 |
| Owner | Person | 담당자 |
| Role | Select | COMMON / INDIVIDUAL |
| Drive File ID | Text | MD 파일 ID |
| Drive URL | URL | 원본 링크 |
| Content Hash | Text | SHA-256 |
| Voice ID | Text | ElevenLabs 화자 ID, 비밀키 아님 |
| Previous Version | Relation → Personas | 직전 버전 |
| Status | Select | DRAFT / ACTIVE / SUPERSEDED |
| Created At | Created time | 등록 시각 |

### 3.3 Storyboards DB — 후보 콘티 및 H01

| 컬럼명 | Notion 타입 | 설명 |
|---|---|---|
| Title | Title | 콘티 제목 |
| Candidate ID | Text | 후보 ID |
| Run ID | Text | 실행 ID |
| Version | Number | 후보 버전 |
| Mode | Select | pilot |
| Source TIL | Relation → Documents | 근거 TIL 버전들 |
| Persona | Relation → Personas | 화자별 버전 |
| Drive File ID | Text | 콘티 JSON 원본의 파일 ID |
| Drive URL | URL | 사람이 읽을 콘티 MD 링크 |
| Content Hash | Text | SHA-256 |
| Template Version | Text | Git SHA 및 템플릿 경로 |
| Prompt Version | Text | 생성·평가 프롬프트 버전 참조 |
| Rubric Version | Text | 평가 정책 버전 |
| Evaluation Score | Number | 채점된 경우에만 기록 |
| Verdict | Select | PASS / REVISE / EXCLUDE / HOLD |
| Evaluation Reason | Text | 평가 사유 요약 |
| Langfuse Trace ID | Text | 상세 평가 trace |
| Langfuse URL | URL | 상세 조회 링크 |
| Selection Status | Select | PENDING / SELECTED / NOT_SELECTED / REJECTED |
| Review Comment | Text | 검수자 의견 |
| Reviewer | Person | 검증된 검수자 표시 |
| Reviewed At | Date | 확정 시각 |
| Sync Status | Select | PENDING / PROCESSING / SYNCED / FAILED / UNKNOWN |
| Created At | Created time | 등록 시각 |

Storyboards의 `Source TIL`은 사실 판정 READY 후보가 아니라 **최종 채택되어 공유 가능하며 P04 전달이 허용된** `Documents`의 정확한 버전을 가리킨다. `Evaluation Score`, `Verdict` 등 기존 컬럼은 **콘티 E01** 요약이며 P02 TIL 사실 판정/정제본 채택을 대신하지 않는다. 콘티를 수정·재평가하면 `Candidate ID`는 유지하고 `Version`을 올린 별도 콘티 행을 만들며 `Langfuse Trace ID`와 평가 이력은 버전별로 연결한다. 이전 V1의 R01 폐기·후보당 E01 1회는 과거 계약이다. **팀 합의 전까지 `evals/v2/evaluation.yaml`과 #18에 따라 일반 후보는 수정 1회와 유효 평가 최대 2회, 마스터는 유효 평가 최대 3회를 적용하고 각 평가 이력을 모두 보존한다.** HOLD와 기술 재시도는 횟수에서 제외하되 기록은 남긴다.

**선정 기록** — 80점은 통과 하한에 포함한다. 기존 평가의 최종 PASS와 필수 조건 충족을 함께 확인한다. 최초 선정은 단독 통과(`SINGLE_PASS`)와 최고점(`TOP_SCORE`)을 자동 선정으로, 최고점 동점은 관리자 선택(`HUMAN_CHOICE`)으로 기록한다. 관리자가 수정을 요청한 일반 콘티는 통과하면 다른 통과작과 점수 순위를 다시 비교하지 않고 제작한다([PR #82](https://github.com/766min/Before_We_Reelforge/pull/82)). 다른 통과작이 있으면 수정을 요청한 관리자의 선택(`HUMAN_CHOICE`)으로 남긴다. 일반 후보 최종 통과가 없으면 마스터를 평가한다. 마스터 최종 미달 시 관리자가 미달작을 지정해도(`ADMIN_OVERRIDE`) 원판정과 제작 인계 결과는 별도로 보존하며 현행 `graph.py`는 제작을 차단(`BLOCK`/`HELD`)한다. 저장용 선정 계약은 [`SelectionRecord`](../../src/reelforge/contracts/selection.py)를 따른다.

**추가 필드 제안** — `candidate_kind`로 일반과 마스터를 구분하고 `selection_reason`에 자동 선정·복수 후보 선택·관리자 미달작 지정 사유를 남긴다. 관리자 지정으로 점수나 Verdict를 변경하지 않는다. 실행별로 한 버전만 최종 선정한다. 미평가·오류는 0점으로 저장하지 않는다.

### 3.4 Publications DB — 영상 검수 및 발행

| 컬럼명 | Notion 타입 | 변경 주체 | 설명 |
|---|---|---|---|
| Title | Title | 시스템 | 영상 제목 |
| Publication ID | Text | 시스템 | 발행 관리 행 ID |
| Run ID | Text | 시스템 | 실행 ID |
| Video ID | Text | 시스템 | 논리 영상 ID |
| Video Version | Number | 시스템 | 영상 버전 |
| Storyboard | Relation → Storyboards | 시스템 | 선정 콘티 버전 |
| Previous Version | Relation → Publications | 시스템 | 이전 영상 버전 |
| Drive File ID | Text | 시스템 | 검수·승인 동일 파일 ID |
| Drive Folder ID | Text | 시스템 | 실제 부모 폴더 ID |
| Video URL | URL | 시스템 | 비공개 열람 링크 |
| Video Hash | Text | 시스템 | SHA-256 |
| Review Decision | Select | 검수자 | PENDING / APPROVED / REJECTED |
| Review Comment | Text | 검수자 | 검수 의견 |
| Scheduled At | Date | 검수자 | 희망 예약 시각 |
| Caption | Text | 시스템 | 검수 대상 게시 캡션 |
| Channel | Select | 시스템 | 채널 표시명 |
| Buffer Channel ID | Text | 시스템 | 실제 대상 채널 ID |
| Sync Status | Select | 시스템 | PENDING / PROCESSING / SYNCED / FAILED / UNKNOWN |
| Storage Status | Select | 시스템 | PENDING / APPROVED / REJECTED / TRASHED / UNKNOWN |
| Publish Status | Status | 시스템 | NOT_STARTED / READY_TO_SCHEDULE / SCHEDULED / PUBLISHED / CANCELLED / FAILED / UNKNOWN |
| Reviewed By | Person | 시스템 | 검증된 승인자 |
| Reviewed At | Date | 시스템 | 확정 시각 |
| Synced At | Date | 시스템 | 외부 동기화 확인 시각 |
| Retain Until | Date | 시스템 | 보존 만료 시각 |
| Buffer Asset ID | Text | 시스템 | Buffer 영상 ID |
| Buffer Post ID | Text | 시스템 | 예약 ID |
| Instagram URL | URL | 시스템 | 확인된 게시 링크 |
| Published At | Date | 시스템 | 확인된 게시 시각 |
| Error Summary | Text | 시스템 | 오류·복구 요약 |
| Created At | Created time | 시스템 | 등록 시각 |

검수 결정, 실제 저장 위치, 동기화 상태, 게시 상태는 독립 필드다. 위 상태명은 Notion 표시용 제안이며 기존 LangGraph status enum을 대체하지 않는다. Notion의 컬럼별 변경 주체는 애플리케이션 규칙이며 실제 속성별 접근제어가 보장된다는 뜻은 아니다.

## 4. PostgreSQL 논리 스키마 (구현 제안)

아래 표는 12/24 논리 모델이며 실제 물리 컬럼의 정본은 [`src/adapters/migrations/`](../../src/adapters/migrations/)의 `0001`~`0016` SQL 파일과 [`src/adapters/migrate.py`](../../src/adapters/migrate.py)다. 현재 구현된 SQL 범위와 미구현·미결정 항목은 다음과 같다.

| 마이그레이션 | 테이블 / 변경 | 상태 |
|---|---|---|
| `0001_app_settings.sql` | `app_settings` | 구현됨 |
| `0002_documents.sql` | `document_registry`, `document_versions`, `document_version_requests` | 구현됨 (4.2절) |
| `0003_external_resources.sql` | `external_resources` | 구현됨 (`0007`에서 `run_id` FK 추가) |
| `0004_storyboards.sql` | `storyboard_candidates`, `storyboard_versions`, `storyboard_evaluation_requests`, `storyboard_evaluations` | 구현됨 (`0007`에서 `run_id` FK 추가) |
| `0005_til_adoptions.sql` | `til_adoptions` | 구현됨 (`0007`에서 `run_id` FK 추가) |
| `0006_users.sql` | `users`, `role_changes`, `login_sessions` | 구현됨 |
| `0007_workflow_runs.sql` | `workflow_runs`, `execution_events` 및 위 FK 추가 | 구현됨 (논리 모델 컬럼 중 일부만 생성) |
| `0008_saved_answers.sql` | `execution_events` 응답 순번 `(run_id, answer_no)` 유일성 제약으로 변경 | 구현됨 |
| `0009_uploads.sql` | `uploaded_files` | 구현됨 |
| `0010_til_evaluations.sql` | `til_evaluations` | 구현됨 |
| `0011_videos.sql` | `videos`, `review_records`(H02 영상 검수 전용), `publications` 및 `storyboard_candidates (candidate_id, run_id)` 유일성 제약 | 구현됨 |
| `0012_user_names.sql` | `users.name` 컬럼 추가 | 구현됨 |
| `0013_auth_limits.sql` | `auth_limits`, `signup_codes`, `users.email_verified` 추가 | 구현됨 |
| `0014_upload_revises.sql` | `uploaded_files.revises_source_id` 및 수정 판본 제약 추가 | 구현됨 |
| `0015_learning_topics.sql` | `learning_topics`, `learning_topic_changes`, `uploaded_files.topic_id` 추가 | 구현됨 |
| `0016_topic_discovery.sql` | `uploaded_files.deleted_at`, `learning_topic_discoveries`, `learning_topic_runs` 추가 | 구현됨 |
| LangGraph 체크포인트 표 | 공식 PostgreSQL checkpointer 관리 (`python -m adapters.migrate`가 함께 생성) | 구현됨 |
| `run_manifests` | 실행 당시 입력·설정 버전 고정 테이블 | **미구현** |
| 원문·최초 정제본 비교 저장소([#99](https://github.com/766min/Before_We_Reelforge/issues/99)) | `OriginalComparison` 영속 테이블 | **미구현** (준비 전에는 정상 TIL도 `H00` 대기) |
| `T-X3` 항목별 누락 근거 | 빠진 사실·조건과 근거 위치의 DB 형식 | **미결정** (7.1절) |

[PR #81](https://github.com/766min/Before_We_Reelforge/pull/81)의 공통 계약(`src/reelforge/contracts/`)은 `SourceRef`, `DocumentRef`, `StoredTil`, `TilAdoption`, `OriginalComparison`, `SelectionRecord`, `VideoRef`, `PublicationRequest`, `Approval`, `PublicationState`, `TransmissionCheck`, `RefinementBatch`로 저장소와 단계 간 검증 경계를 맞춘다. `RefinementBatch`는 실제 정제 입력 원문 목록과 검사 결과를 판본·위치까지 1:1로 대조해 모두 `ALLOWED`여야 통과시키며, `TilAdoption`은 `basis_sha256`과 평가 원장·채택 기록·현재 파일 해시 3자를 대조한다. `external_resources.run_id`는 실행에서 만든 것이 아니면 비운다. 아래 논리 표에서 PK/FK/UQ는 기본키/외래키/유일성 제약을 의미한다. 시각은 timestamptz(UTC), 외부 ID는 text를 권장한다.

| 테이블 | 주요 컬럼 | 제약 및 책임 |
|---|---|---|
| workflow_runs | run_id PK, event_id, thread_id, mode, channel_id, topic_id, config_rev, dedup_key, status, selected_id, fallback_used, created_at, updated_at | thread_id UQ; 이벤트 중복과 채널·형식·주제/주차 중복을 별도 검사 |
| run_manifests | run_id PK/FK, code_sha, source_refs jsonb, normalized_ref jsonb, persona_refs jsonb, template_refs jsonb, prompt_refs jsonb, rubric_version, model_id, candidate_ref jsonb, video_ref jsonb | 실행 당시 입력·설정 버전 고정, 단계별 산출 참조 기록 |
| review_records | review_id PK, run_id FK, stage, candidate_id, candidate_version, video_id, video_version, reviewer_id, opinion, decision, reviewed_at, approval_digest, publish_at, is_final | 단계별 의견과 확정 결정 분리; 실행·단계별 최종 결정 1회 (재검수 시 별도 review round 필요) |
| external_resources | resource_id PK, run_id FK, provider, resource_type, external_id, parent_id, url, content_hash, version, operation_key, status, created_at, updated_at | operation_key UQ; provider별 외부 ID 추적, 이번 실행 소유 리소스 식별 |
| execution_events | event_log_id PK, run_id FK, node, status, timestamp, retries, error, external_ref, compensation jsonb | 감사·재시도·복구 이력; 비밀값 제외 |
| LangGraph checkpoint tables | 공식 PostgreSQL checkpointer가 관리하는 thread_id, checkpoint 및 관련 데이터 | 라이브러리 스키마 사용; 임의로 동일 이름의 테이블을 재구현하지 않음 |

#### 4.1 기존 논리 테이블로 보존할 P01/P02 및 평가 기록

| V1 State / 평가 구분 | 원본/저장 위치 | 기존 논리 테이블에서의 참조와 기록 | Notion 표시 |
|---|---|---|---|
| `draft_ref` | Drive `03_til_normalized/.../draft/vNNN.md` | `run_manifests`의 해당 단계 산출 참조(기존 JSONB 활용), `external_resources`로 Drive File ID/해시/버전 연결 | `Documents`: P01 초안 행의 `Document ID`, `Version`, `Drive File ID`, `Version Status=DRAFT` |
| `evidence_refs` | 채택/검수 대상 Markdown Frontmatter·본문의 근거 ID→원문 버전·위치 | 체크포인트 State **그대로 보존**, `run_manifests.source_refs` 또는 기존 JSONB 참조로 입력 스냅샷 연결; 전체 Frontmatter를 테이블 컬럼으로 복제하지 않음 | `Source Documents` Relation으로 원문 버전 연결; 개별 evidence 위치는 파일/trace 조회 |
| `overlap` | P01 판단 및 Frontmatter 상태 | 기존 체크포인트 + `execution_events`의 P01 감사 이벤트 참조; 콘텐츠 중복/발행 중복 구분 | 필요 시 기존 `Review Reason`에 설명만 요약, 별도 컬럼 없음 |
| `normalized_ref` | 최종 채택 Drive `adopted/vNNN.md` | 기존 `run_manifests.normalized_ref` + `external_resources` File ID/해시/버전 | `Documents`: 채택 버전 `ACTIVE`, P02 최종 `READY` |
| `review_log` | P02의 원문 비교·수정·채택/차단 근거 | `execution_events`(P02 실행·변경·사유) + `til_evaluations`([`0010`](../../src/adapters/migrations/0010_til_evaluations.sql)) 및 Langfuse trace. 전후 비교 결과의 원본은 PostgreSQL의 TIL 평가 기록이며 trace는 상세 근거로 연결 | 기존 `Review Reason`에 요약만. Notion 전체 평가 로그를 복제하지 않음 |
| `status` | **현행 V1 State/checkpoint** | `workflow_runs.status`와 체크포인트; 단계 이벤트는 `execution_events.status`. `READY/REJECT/HOLD/SKIP`는 P02 판정 맥락에서만 사용 | `Documents.Review Status`는 P02 상태 요약; `Version Status`와 별개 |
| v2 사실 단독 판정 | Langfuse 상세 평가/trace | `til_evaluations`의 평가 기록 + `execution_events`에서 이전 결과를 덮지 않고 기록 | `Review Status`에 자동 복사하지 않음. 요약은 `Review Reason` |
| 수정 요청 이행 / 기존 사실 보존 / 신규 오류 | PostgreSQL의 [TIL 평가 기록](../schema.md#til-평가-기록)이 원본. 배포용 MD 표는 이 기록으로 만든 표시용 사본 | `til_evaluations`([`0010`](../../src/adapters/migrations/0010_til_evaluations.sql))와 `execution_events`로 버전쌍과 trace ID를 기록 | `Review Reason` 요약; 누락·미실시이면 승인 보류 |
| 최종 정제본 채택 / 공유 제한 | P02 최종 감사 이벤트와 Drive 버전 | [TIL 채택 결정](../schema.md#til-채택-결정) 기록(`til_adoptions`, [`0005`](../../src/adapters/migrations/0005_til_adoptions.sql)) 및 `execution_events`의 공유 허용/차단 판단. 허용 시에만 `normalized_ref`를 채택본에 확정. TIL 평가 `READY` 단독으로 채택하지 않음 | `Version Status=ACTIVE` / 미채택 DRAFT; 실물은 Drive |

**주의:** `0011_videos.sql`로 구현된 `review_records`는 **H02 영상 검수 전용**이며 `stage=P02` 컬럼은 없다. P02 TIL 평가는 `til_evaluations`(`0010`), 채택 결정은 `til_adoptions`(`0005`)에 기록한다. `Langfuse Trace ID` 등 상세 평가 참조는 `execution_events`, `run_manifests` JSONB(미구현), `external_resources` 활용 여부를 스키마 담당자가 검증한다. 새 `fact_verdict`, `fixed`, `preserved`, `new_error`, `accept`, `release` State/Notion 필드를 무단 추가하지 않는다.

#### 4.2 기존 구조로 보장할 수 없는 저장 계약

1. **문서 ID/버전 발급 원장:** `document_registry`, `document_versions`, `document_version_requests`를 둔다. 컬럼과 발급 순서는 [공통 스키마](../schema.md#6-id-발급-테이블)를 따른다. 성수 결정 (2026-12-24). 테이블은 [SQL 파일](../../src/adapters/migrations/0002_documents.sql)로 만들었다.
2. **RAW 원문 revision 문자열 참조:** Notion `Version`은 Number이며 원문 `revision`은 String이다. RAW마다 그 대응을 기존 `run_manifests.source_refs`/`external_resources`로 확실히 복원할 수 있는 경우 새 속성은 불필요하다. Notion에서 RAW 버전 단독 조회가 반드시 필요할 때만 `Documents.Source Revision`(Text) 1개를 제안한다. `source_namespace`는 RAW의 `Document ID`에 이름공간을 내장하므로 별도 컬럼은 추가하지 않는다.
3. **평가 비교·공유 제한 정보:** 두 판의 비교 결과와 공유 판정은 [TIL 평가 기록](../schema.md#til-평가-기록)(`0010_til_evaluations.sql`)에 남긴다. 원문·최초 정제본 자동 비교([#99](https://github.com/766min/Before_We_Reelforge/issues/99)) 기록 저장소는 아직 없으며, 준비되기 전에는 정상 TIL도 `H00`에서 관리자를 기다린다. 빠진 항목별 기록 형식은 7절의 미결정 사항을 따른다.


```mermaid
erDiagram
    WORKFLOW_RUNS ||--|| RUN_MANIFESTS : pins_versions
    WORKFLOW_RUNS ||--o{ REVIEW_RECORDS : records
    WORKFLOW_RUNS ||--o{ EXTERNAL_RESOURCES : owns
    WORKFLOW_RUNS ||--o{ EXECUTION_EVENTS : audits
    WORKFLOW_RUNS ||--o{ CHECKPOINTS : thread_id
```

Notion 페이지 ID, Drive 파일 ID, Buffer 영상·예약 ID는 external_resources에 연결한다. Langfuse trace ID는 실행 및 평가 참조에 기록한다. 대용량 본문·영상은 DB와 체크포인트에 직접 넣지 않는다.

## 5. 버전 및 참조 규칙

- 논리 ID는 유지하고 내용 변경 시 Version을 증가시킨다. Drive에는 새 파일을 생성하고 이전 파일과 해시를 보존한다.
- Notion Relation은 최신 문서가 아니라 실제 사용한 특정 버전의 페이지를 가리킨다.
- 기존 V1의 `source_refs[] = source_id, revision, 위치` 계약을 유지한다. Notion Document ID/Version과의 매핑은 코드에서 정의한다. `evidence_refs`에는 주장별 근거 위치를 유지한다.
- `*_ref`는 위치와 버전의 참조다. Drive ID, 논리 ID, 버전, SHA-256을 함께 기록하는 것을 권장한다.
- 템플릿·정책은 Git SHA, 프롬프트는 Langfuse 실제 버전, 모델은 실행 당시 모델 ID를 기록한다.
- 영상 승인 이후 영상·캡션·채널·예약 시각이 변경되면 재승인한다. 기존 `approval_digest` 계약을 유지한다.


### 5.1 V2.2 Frontmatter/Manifest와 저장 인덱스 검증

| 항목 | 작성·저장 계약 | 저장 동기화 검증 |
|---|---|---|
| Frontmatter `schema_version` | 문자열 `'1.0'` | 문서 스키마 버전, 문서 `version`과 혼동 금지 |
| `template_version` | 작성본은 문자열 '2.2' | manifest 루트와 개별 문서의 버전을 대조한다. JSON Schema는 2.0, 2.1, 2.2를 허용한다 |
| `document_id`, `topic_id`, `category` | 시스템 발급 ID / 안정 slug / 등록 분류 | DB 원장의 논리 ID, 주제 유일성, 카테고리 코드 검증 |
| `version`, `previous_draft_ref`, `draft_ref` | 양의 정수 / 직전 논리 참조 / 초안 논리 참조 | Notion Version과 동일; 참조는 특정 Drive 파일·버전으로 해석 |
| `source_namespace` + `source_refs[]` | 출처 범위 + `source_id`, **문자열** `revision`, `location` | `(namespace,source_id,revision)` 원본 식별, 주장 위치 역참조 |
| `evidence_refs[]` | `evidence_id`와 source_id/revision/location/confirmation_types | 해당 원문 버전에 존재하는 근거 위치 검증, 내용은 MD 그대로 |
| `normalized_ref`, `status` | 원본 파일은 승인 뒤에도 `null`. 최종 P02 판정은 PostgreSQL에 기록하고 배포용 사본에만 채움 | 사실 READY만으로 `normalized_ref` 채우지 않음; 확정 채택본만 연결 |
| `manifest.sources[]` | 원본 버전별 메타 | source_count, 중복 ID/개정, 원본 URL의 공개 범위 검증 |
| `manifest.documents[]` | Frontmatter 전체 사본 + ZIP 상대 `path` + **sha256** | 파일 바이트 해시/문서 수/서명·참조 일치 검사; Drive 원본 식별과 별개 |
| `next_*_sequence` | **패키지용 다음 발급 후보** | 실제 DB 원장과 대조 전 발급 금지 |

**구조 스키마 검증과 내용 품질 판정은 다르다.** `til-frontmatter.schema.json` 또는 `manifest.schema.json` 불일치는 입력/저장 오류로 처리하고 자동으로 P02 `REJECT`에 매핑하지 않는다. Frontmatter 속성은 문서 파일이 정본이므로 Notion에 중복 컬럼으로 증식시키지 않는다. `Manifest.documents[]`의 각 문서는 **동일한 파일 스냅샷과 일치**해야 하며, 하나의 문서 버전이 Drive에서 여러 위치로 이동해도 ID/해시로 연결한다.

#### V2.2 인계 데이터의 저장 위치

근거 문서는 `til-template-v2.2.md`와 `til-template-v2.2-handoff.md`다. 기존 필드와 채택 Markdown으로 추적할 수 있어 이번 개정에서 칼럼을 추가하지 않는다.

| 전달값 | 저장·조회 기준 |
|---|---|
| topic, answer, visual_requirement | 채택본의 Frontmatter question, 본문 한 줄 답과 화면 학습 목표를 인계란과 대조한다. |
| facts → sources | 본문 표의 ref와 text만 전달한다. 각 사실의 EV 연결은 표와 evidence_refs에서 원문 위치까지 추적한다. |
| til_version | run_manifests.normalized_ref와 review_records로 채택본을 찾고 Documents의 Document ID·Version 및 Source TIL 관계로 판본을 확인한다. 최신본으로 대체하지 않는다. |

fact ref는 같은 승인 판본의 `document_id@version#번호`로 1부터 순서대로 부여한다. 개정 시 해당 판본 기준으로 재발급한다. 파일 해시와 평가 fixture의 내용 해시는 계산 대상이 다르다.

**호환성** — [BEF-44](https://github.com/766min/Before_We_Reelforge/pull/55)에서 Frontmatter와 Manifest 루트 및 documents[]에 2.2를 추가했다. 2.0과 2.1도 계속 허용하고 schema_version 1.0을 유지한다. 운영 적용은 담당자 검토 후 결정한다.

**공통 스키마 제안** — document_id와 version을 결합한다. 예를 들어 TIL-DOC-001의 채택 버전이 2라면 til_version은 TIL-DOC-001@2다. 실제 저장 판본과의 연결은 BEF-34에서 검증한다. draft_ref나 원문 revision으로 대체하지 않는다.

### 5.2 출처·참조 무결성: 읽기/쓰기 시 체크리스트

- 새 `document_id`는 DB 트랜잭션에서 카테고리 번호 발급 → 이미 등록된 `topic_id` 확인 → 원장 고정 → MD 생성 순으로 처리한다. 재실행은 `operation_key`로 **기존 등록/버전**을 조회한다.
- P01의 `(draft_ref, evidence_refs, overlap)`는 체크포인트에 보존하고, 초안 MD를 불변 저장한 뒤 `external_resources`와 연결한다. P02 `review_log`는 수정 전 원형과 수정 후 버전쌍의 외부 평가 참조를 남긴다.
- 생성·평가·공유 판단은 정확한 `(document_id,version,drive_file_id,sha256)`을 기준으로 진행한다. `READY`만 보고 항상 최신 문서를 가리키거나, 보류/미채택본을 P04에 넘기지 않는다.
- 내용이 변경되면 새 버전과 새 Drive File ID를 발급하고 이전 `Previous Version` 및 `previous_draft_ref` 링크를 보존한다. **승인에 의한 폴더 이동**만으로 새로운 내용 버전을 만들지는 않는다.
- 해시 불일치·존재하지 않는 원문 참조·중복 Document ID/Version은 **동기화 보류 및 감사 이벤트**로 남기고 콘티·게시를 차단한다. 임의의 평가 정책 결론으로 바꾸지 않는다.

## 6. UI 결정과 외부 저장소 동기화

### 6.1 수집부터 승인까지

| 시점 | 확정 동작 | 저장 방식 제안 |
|---|---|---|
| 업로드 | .md만 받는다. 저장 여부·파일 수·실패 사유를 표시한다. | 제출 시각과 파일별 결과를 남긴다. 실패한 파일은 성공 건수에서 제외한다. |
| 시각 변경 | UI에서 선택한 시각을 저장하고 APScheduler에 적용한다. | 설정 버전, 시간대, 선택값, 변경자, 적용 결과를 기록한다. 실행은 시작 당시 설정을 참조한다. 게시 예약 시각과 분리한다. |
| 정제 | 한 건이거나 부족한 TIL도 원문 범위에서 한 번 개선한다. | P01 초안과 P02 개선본을 연결하고 전후 근거와 판정을 보존한다. 개선을 시도했다는 이유로 자동 채택하지 않는다. |
| H01 | 관리자는 최고점이 같을 때, 고친 콘티가 최종 탈락하고 다른 통과작이 있을 때, 수정본이 보류(`EDIT_ON_HOLD`)되거나 제작 전 재평가가 상한을 넘었을 때(`OVER_LIMIT`), 마스터 미달 후에 답할 수 있다. 고친 일반 콘티가 통과하면 점수 순위를 다시 비교하지 않고 제작하며, 다른 통과작이 있으면 수정을 요청한 관리자의 선택(`HUMAN_CHOICE`)으로 기록한다. | 대상 후보 버전, 결정자, 당시 역할, 사유, 결정 시각을 기록한다. |
| H02 | 사람이 확인한 영상만 이용자가 예약한다. | 영상 해시·캡션·채널·예약안과 승인 기록을 연결한다. 승인 대상 변경 시 기존 승인으로 예약하지 않는다. |

**확정** — [공통 스키마](../schema.md)의 app_settings에 scan_cron을 저장하고 Asia/Seoul 기준으로 해석한다. 저장한 값이 없으면 SCAN_CRON, 그것도 없으면 00시를 쓴다. 선택지는 00시, 06시, 12시, 18시다. APScheduler는 시작 시 저장된 설정을 읽고 UI에서 변경한 값이 저장되면 다음 실행부터 반영한다. 코드는 [`src/reelforge/schedule.py`](../../src/reelforge/schedule.py)에 있다. 실제 앱과 정제 작업에는 아직 연결하지 않았다.

### 6.2 동기화 순서 제안

1. UI에는 변경 가능한 검토 상태와 Notion 행 링크를 제공한다. 서버에서 로그인한 사람의 역할([공통 스키마](../schema.md#계정과-로그인)), 실행 ID, 대상 버전과 현재 상태를 확인한다. 같은 버전에 상충하는 결정이 들어오면 기존 확정값을 유지하고 재조회를 요청한다.
2. 검토 기록과 동기화 대기 이벤트를 함께 저장한다. Notion 행을 갱신한 뒤 다시 읽어 대상 버전과 상태가 일치할 때만 동기화 완료로 표시한다. Notion 행의 직접 편집만으로 게시를 시작하지 않는다.
3. 승인 전에는 서버의 검수본을 기준으로 한다. 승인하면 Drive에 저장하고 파일 ID와 해시를 확인한다. 폴더를 옮길 때는 같은 파일을 이동하고 다시 업로드하지 않는다.
4. Drive 이동이나 Notion 갱신에 실패하면 실패한 작업만 재시도한다. 승인 결정, 실제 파일 위치, 동기화 결과, 게시 상태를 각각 보존한다. 반려는 삭제를 뜻하지 않는다.

### 6.3 게시 및 알림 복구 제안

| 상황 | 확인할 기록 | 복구 |
|---|---|---|
| 예약 결과 불명 | 작업 키, Buffer ID, 채널, 시각 | 외부 상태를 먼저 조회하고 불명확하면 수동 확인한다. 중복 예약하지 않는다. |
| 게시 성공 후 Notion 실패 | 게시 ID, 확인 시각, 링크, 행 ID | 기록만 갱신한다. 게시물을 삭제하거나 재게시하지 않는다. |
| Slack 전송 실패 | 실행 ID, 이벤트 종류, 대상 버전, 전송 결과 | 연결 실패와 429만 재시도한다. 응답 유실·전송 후 시간 초과·5xx는 수동 확인하고 자동 재전송을 막는다. 전사 공지는 게시 확인과 링크 확보 후 발송한다. |

알림 대상 이벤트는 콘티 확정, 영상 완성, 성공·실패와 실패 원인, 관리자 검토 요청, 게시 후 전사 공지다. 오류 요약에서 인증 정보와 원문 본문은 제외한다.

## 7. GitHub / Langfuse 평가 관리

```text
config/
  evaluation/til-policy.yaml
  evaluation/storyboard-rubric.yaml
  storage.yaml
templates/
  til-template.md
  persona-template.md
  storyboard-template.md
tests/evaluation/
  datasets/
  test_til_eval.py
  test_storyboard_eval.py
```

위 경로는 제안이며 기존 문서를 이동시키지 않는다. 평가셋은 운영 Drive/Notion에 적재하지 않아도 되지만 회귀 테스트를 위해 GitHub에 보존한다. Langfuse Dataset은 선택적 실험용이다. 평가 정답표를 운영 LLM 입력으로 전달하지 않는다.

| 구성 | 저장 위치 | 역할 |
|---|---|---|
| P02 정책 | YAML | 점수 없이 READY/REJECT/HOLD/SKIP 분기 |
| E01 평가 지침 | Langfuse Prompt | 후보별 독립 평가, 등급·근거·사유 |
| E02 정책 | YAML + Python | 출력 검증, 점수 재계산 및 분기 |
| 출력 계약 | Pydantic | 후보 ID·버전·등급·사유 등 검증 |
| 테스트셋 | GitHub | 입력·기대 판정·회귀 검증 |
| 상세 결과 | Langfuse + 실행 참조 | trace, score, 근거 |
| 요약 | Notion | 사람 검토용 |

배점, 임계값, 평가 사유 코드 정책은 기존 평가 담당자의 문서와 합의에 따른다. 이 문서는 새 배점이나 판정 기준을 확정하지 않는다.


### 7.1 평가 v2와 운영 감사 기록의 연결 예시

아래 PR #9 자료는 V1.1 당시의 비교 기준이다. 운영 시 실제 평가에 사용한 정책과 커밋을 기록한다.

[평가 v2 검증 절차](../../evals/v2/VALIDATION.md)에서 현재 검증 기준과 과거 사례의 변경 경위를 확인한다. 시험 기대값을 운영 상태로 자동 변환하지 않는다.

전후 비교 결과는 PostgreSQL의 [TIL 평가 기록](../schema.md#til-평가-기록)에서 읽는다. 두 판은 `compared_evaluation_id`로 연결한다. 원본 MD의 비교 표는 항상 평가 전 상태이므로 판정 근거로 읽지 않는다. 배포용 MD의 표는 이 기록으로 만든 표시용 사본이다.

| 별개 검사 | 상세 근거/결과 저장 | 기존 감사/인덱스에 남길 최소 연결 | 저장·전달 판단 |
|---|---|---|---|
| ① 수정 전 **단독 사실 판정** | Langfuse trace + 최초 MD P01 버전·출처 | `run_id`, `document_id`, `before_version`, trace ref, 판단 시점, 근거 ID/위치 | 기존 판정 소급 변경 금지 |
| ② 수정 요청과 수행 | TIL 평가 기록의 `requests_resolved`. 상세 근거는 비교 trace | 요청 ID/사유, `before_ref ↔ after_ref`, 개선 항목별 결과와 검사 시점 | 수정 요청이 해결됐는지 별도 확인 |
| ③ 기존 사실·조건 보존 | TIL 평가 기록의 `facts_and_limits_preserved`. 상세 근거는 비교 trace | 보존 대상 근거 참조, 보존/누락/미확인 및 사유 | 사실 READY이어도 보존 실패면 **미채택** (T-X3) |
| ④ 신규 오류·누락 재검증 | 수정본 **독립 평가**와 버전쌍 비교 | 수정 후 `fact_verdict`, 새 오류 위치·근거, 누락 사유 | 수정본이 새 허위 주장 유발 시 차단 |
| ⑤ 공유 제한 확인 | 비공개 검수 trace 및 차단 감사 이벤트(민감 본문 제외) | 접근 제한 결과/사유 및 공개 가능 버전 | 사실 READY라도 release BLOCK이면 외부 전달 차단(T-M3); 기존 V1 HOLD 매핑은 미합의 |
| ⑥ 최종 채택/전달 | P02 감사 확정 + 채택 파일 File ID | 최종 선택된 정확한 버전/해시, 확정 주체·시간, 비채택 사유 | **기술 사실 READY ≠ 최종 채택**. P04는 채택·공유 가능본만 참조 |

사례 **T-X3**: 잘못된 이유는 고쳤으나 재실행 `17/19` 관찰을 삭제했다면 **사실 판정 READY**, **기존 사실 보존 실패 → 채택 불가**다. 사례 **T-M3**: 기술 판정 READY여도 **외부 공유 BLOCK**이면 콘티/모델/외부 서비스에 금지 내용을 보내지 않는다. 평가셋 `UNRESOLVED`(정답 미합의)는 운영 `HOLD`가 아니므로 동일 필드로 병합하지 않는다.

**T-X3 테스트 기준:** 원본 MD를 읽거나 고치지 않고 TIL 평가 기록만으로 비교한 두 판, `decision=READY`, `facts_and_limits_preserved=false`, `adopted=false`를 복원한다. 기록하기 전과 후에 두 원본 파일의 `sha256`이 같아야 한다.

**미결정:** 빠진 항목(`17/19`)과 근거 위치를 PostgreSQL에 남길 자리는 `schema.md`에 아직 없다. 지금 정의로는 보존 실패라는 결과까지만 복원된다. 항목별 기록의 형식은 스키마 담당자가 정하며, 정해지면 빠진 `17/19`의 근거 참조까지 복원하는 테스트를 추가한다.

[평가 v2 검증 절차](../../evals/v2/VALIDATION.md)에서 C-G1 계열 4개와 C-G3 원문 1개는 합의 전 미결로 취급한다. 113개 개별 내용 사례 중 확정 집계 108개, 44개 전후 비교 중 확정 집계 41개이다. C-G3-F3/F4 및 개별 수정·회귀 사례는 유지한다. 이 숫자는 **평가 실험 결과나 모델 정확도가 아니라 자료 구성·집계 모수**다. 데이터셋 무결성 검사는 문서화됐지만 CI 자동 연결과 운영 모델 평가·LangGraph 실험은 미실행으로 표시한다. 운영 런의 평가 로그와 개발 평가셋 기대값을 하나의 실측 결과로 취급하지 않는다.

**버전 연결:** 운영 trace에는 `rubric_version`, `prompt_version`, 평가셋을 이용한 실험일 때만 `dataset_version`과 `case_id`를 포함한다. 실제 제작 대상에는 평가셋의 정답/기대값을 입력하지 않는다. 검수 결과는 기존 `review_records`/`execution_events`의 버전·근거 참조 및 Notion `Documents.Review Reason` 요약으로 연결한다. 평가 자료는 GitHub `evals/v2/`에서 관리하며 Drive/Notion에 별도 평가셋 DB를 만들지 않는다.

## 8. 미결정 사항

- **실행** — 마감 후 제출 회차, 놓친 회차 처리, 수동 실행, 유효 입력 0건 알림.
- **검토** — 일반 후보와 마스터 재평가 한도 및 HOLD 분기의 변경 여부(합의 전까지 `evals/v2` 유지).
- **저장** — `0001`~`0013` 외 미구현 항목(`run_manifests`, `#99` 원문 비교 기록 저장소, `T-X3` 항목별 누락 근거 형식), Notion 상태 매핑과 직접 편집 충돌 처리.
- **연동** — Buffer·Instagram 권한과 예약 화면, Slack 채널·수신자, 재시도 한도 및 수동 복구 담당.

## 9. 구현 전 검증 사례

점수 예시는 최종 평가와 필수 조건이 확인된 경우다. 관리자 미달작 지정은 제작 허용 여부가 미합의인 기록 사례다.

| 입력 또는 장애 | 기대하는 저장 결과 |
|---|---|
| 같은 원문 revision을 두 번 수집 | RAW 버전 한 건을 재사용하고 두 실행에서 같은 출처를 추적한다. |
| 80·79·65점 | 80점 후보만 자동 선정한다. H02 승인은 비어 있다. |
| 80·80·79점 | 최종 선택 전까지 선정 버전은 없다. 동시 선택에도 한 버전만 확정한다. |
| 일반 전원 미달, 마스터 79점, 관리자 지정 | 79점과 미달 판정을 유지하고 별도 선택 사유를 기록한다. |
| 승인 후 파일 해시 변경 | 이전 승인으로 예약하지 않는다. 새 검토 회차를 생성한다. |
| 게시 성공 후 동기화 재시도 | 게시 ID는 유지하고 Notion 또는 Slack 처리 결과만 갱신한다. |

추가 근거는 `v1-workflow.md` 2절, `2026-12-23-integration-wbs.md` 2절, 팀 `flow-nodes-state.md` v16의 게시 복구 규칙이다.
