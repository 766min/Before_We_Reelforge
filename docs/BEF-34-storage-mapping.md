# BEF-34 저장 항목 대조표

검토 기준은 `origin/dev`의 `3c85745`다. [공통 스키마](schema.md), [저장 설계](architecture/data-storage-schema.md), [Notion 컬럼](notion.md), [Drive 연결](drive.md), [TIL V2.2](til/til-template-v2.2.md)를 대조했다. Notion은 [검증용 스키마](../tests/fixtures/notion_schema.json)를 기준으로 했다. 실제 DB와 Drive의 쓰기 결과는 확인 전이다.

## 저장소별 책임

PostgreSQL 칸은 [공통 스키마](schema.md)와 [저장 설계](architecture/data-storage-schema.md)의 논리 모델이다. 실제 테이블 생성 여부와 분리해 읽는다.

| 데이터 | Drive 원본 | Notion 조회·관리 | PostgreSQL 기록 또는 제안 |
|---|---|---|---|
| 업로드 원문 | `02_til_raw/{source_namespace}/{source_id}/{source_revision_key}/original.md` | Documents의 RAW 행. 파일 ID, 링크, 해시 | `upload_id`와 `file_number`별 저장 결과, 공유 결정(`sharing`), 파일 ID(`drive_file_id`), 해시(`sha256`). 처음 등록한 행에 원문 키(`source_namespace`, `source_id`, `revision`)를 함께 둔다 |
| 정제 TIL | `03_til_normalized/{category}/{document_id}/{stage}/vNNN.md` | Documents의 NORMALIZED 행. 판본별 원문·이전 판본 연결 | `document_registry`는 주제와 문서 ID, `document_versions`는 판본과 파일 ID, `document_version_requests`는 요청과 발급 결과를 연결 |
| 페르소나 | `01_personas/{persona_id}/vNNN.md` | Personas의 ID, 판본, 담당자, 역할, 음성 ID | 실행에서 사용한 판본과 해시를 참조. 실행 전에 만든 페이지는 `run_id`를 비워 `external_resources`에 기록 |
| 콘티 | 후보·판본별 JSON 원본과 사람이 읽을 Markdown | Storyboards의 Drive File ID는 JSON, Drive URL은 Markdown. Source TIL과 Persona는 해당 판본에 연결 | `candidate_id`와 `version`별 파일 ID·내용 해시·저장 상태. 수정 횟수는 후보 단위, 평가와 선정은 별도 기록 |
| 평가·선정 | 채택된 문서와 콘티의 판본을 참조 | Documents와 Storyboards에 판정 요약과 선정 상태 표시 | `evaluation_id`, 실행·대상 판본, 판정·사유·정책 버전. 선정 시 평가 ID, 선택자, 권한, 사유, 상태 보존 |
| 영상·게시 | `05_media/{stage}/{run_id}/video-vNNN.mp4` | Publications의 영상·콘티·이전 판본 연결, 검수·저장·동기화·게시 상태 | 승인한 영상 ID·판본·해시, 채널·문구·시각과 승인 해시 연결. 게시 결과가 불명확하면 자동 재게시 중지 |
| 실행·설정 | 파일 ID와 해시로 참조 | 운영 화면에 필요한 상태만 표시 | `workflow_runs`의 실행 ID와 `app_settings`의 실행 시각을 분리. 실행 당시 적용한 설정 버전은 별도 보존 제안 |

정제본의 `stage`는 `draft`, `reviewed`, `adopted`다. 검수한 파일을 내용 변경 없이 채택 폴더로 옮길 때는 파일 ID와 판본을 유지한다. Drive의 `drive.file` 권한으로 사람이 직접 만든 파일을 이동할 수 있다고 가정하지 않는다.

## TIL V2.2 머리말 25개 항목

모든 값은 해당 판본의 Drive Markdown에 저장하고 배포 시 `manifest.json`의 `documents[]`에 복사한다. 아래 표는 그 밖에 필요한 연결을 표시한다. 빈칸은 별도 복제 제안이 없다는 뜻이다.

| 머리말 키 | Notion Documents | PostgreSQL 또는 확인 규칙 |
|---|---|---|
| `schema_version`, `template_version` | | 저장 형식 1.0과 작성 양식 2.2를 구분한다. 콘티 템플릿 버전과도 별개다. |
| `source_namespace` | RAW의 논리 ID에 포함하는 방안 검토 | 원문 등록 범위. `source_id`, `revision`과 함께 원문을 찾는다. |
| `document_id`, `version` | Document ID, Version | 문서 원장 및 판본 기록. `document_id@version`으로 평가 대상을 식별한다. |
| `topic_id`, `category` | Category | 원장의 `topic_id`, `category_code`와 대조한다. 분류 변경 시 기존 ID는 유지한다. |
| `title`, `question` | Title은 제목만 표시 | 콘티의 `topic`은 승인된 질문에서 읽는다. |
| `previous_draft_ref`, `change_reason` | Previous Version은 확인된 직전 판본과 연결 | 초안 참조와 실제 판본을 대조한다. 변경 이유는 Markdown에서 확인한다. |
| `source_refs`, `source_count` | Source Documents에 원문 판본별로 연결 | `source_id`, `revision`, `location`과 등록 범위를 대조한다. 같은 원문의 여러 위치는 한 건으로 센다. |
| `contributors`, `integration_type` | Author는 계정이 확인된 경우에만 연결 | 작성자와 원문 수를 구분하고 단일·복수 출처 표기를 확인한다. |
| `evidence_refs`, `evidence_types` | | 근거 ID와 출처·위치·확인 유형을 문서 안에서 대조한다. `EV-01`과 콘티의 사실 번호는 별개다. |
| `keywords`, `learning_records` | Keywords는 등록된 선택지만 사용 | 학습 기록은 원문별로 보존한다. |
| `draft_ref`, `normalized_ref` | Version Status는 판본의 운영 상태를 표시 | 실행별 초안·채택본 참조를 보존한다. 최종 READY일 때만 채택본 참조를 기록한다. |
| `overlap` | | 이전 콘텐츠와의 중복 여부를 보존한다. 미비교 상태는 `unknown`이다. |
| `status` | Review Status. 미평가 시 비움 | 평가의 `decision`, `release`, `adopted`를 분리한다. 사실 READY만으로 콘티를 생성하지 않는다. |
| `created_at`, `updated_at` | Created At과 Updated At은 Notion 자체 시각 | 문서 시각은 Markdown에서 읽는다. DB 발급 시각과 페이지 수정 시각으로 덮어쓰지 않는다. |

본문의 한 줄 답, 화면 학습 목표, 사실 목록은 승인된 동일 판본에서 읽어 `answer`, `visual_requirement`, `sources`로 전달한다. 사실의 `ref`는 `document_id@version#번호` 형식이다. 검수 기록과 원문 근거 번호는 내부 추적용이다.

## 원문 공유 제한과 후속 판본

[공통 스키마의 TIL 평가 기록](schema.md#til-평가-기록)에 따라 정제·평가를 시작하거나 재개할 때 다음 순서로 확인한다.

1. 각 원문의 `(source_namespace, source_id, revision)`으로 업로드 행 `(upload_id, file_number)`을 찾는다. 저장된 `drive_file_id`와 `sha256`이 실제 원문과 일치하는지 확인하고 해당 행의 `sharing`을 읽는다. 원문 키는 [업로드 행](schema.md#업로드한-파일)에 함께 저장한다.
2. 원문 중 하나라도 `sharing`이 `FORBIDDEN` 또는 `UNKNOWN`이면 외부 AI 정제·평가와 Langfuse 전송을 호출 전에 차단한다. 원문 또는 공유 결정을 확인할 수 없을 때도 호출을 보류한다.
3. 새 판본을 평가할 때는 원문과 모든 이전 판본의 공유 제한을 함께 확인한다. 한 번이라도 공유가 금지되면 이후 판본에 제한 표시가 빠져도 `release`는 `BLOCK`이다. 직전 두 판만 비교하는 평가 코드에는 호출 측이 누적 제한을 전달한다.
4. 콘티 인계 직전에 최신 평가와 채택 기록을 다시 확인한다. `decision=READY`이고 `adopted=true`여도 공유 제한이 있으면 전달을 막는다. 비교한 두 판 모두 `release=CLEAR`여야 한다.

### 어댑터 인계 시 검증할 사례

| 입력 | 기대 결과 |
|---|---|
| 여러 원문 중 하나가 `FORBIDDEN` 또는 `UNKNOWN` | 두 경우를 각각 검증한다. 정제·평가 외부 AI 호출 0회, Langfuse 호출 0회 |
| v1이 `BLOCK`이고 v2·v3에서 제한 표시가 빠짐 | v2와 v3 모두 `BLOCK`을 유지한다. v3이 READY이고 채택됐어도 콘티에 전달하지 않는다. |
| 채택 후 재평가에서 `BLOCK`으로 변경된 판본을 체크포인트에서 재개 | 최신 평가를 다시 읽고 이전 채택 기록으로 콘티 생성을 재개하지 않는다. |

## 배포 인덱스와 저장 검증

| Manifest 항목 | 대조 기준 |
|---|---|
| `schema_version`, `template_version`, `source_namespace`, `generated_at` | 문서의 형식·양식·등록 범위와 패키지 생성 시각 |
| `document_count`, `source_count` | 문서 수와 서로 다른 원문 ID 수. 원문 판본 수와 구분 |
| `category_codes`, `next_document_sequence`, `next_source_sequence` | 분류 코드와 다음 발급 후보. 실제 발급은 원장과 대조 |
| `sources` | `source_id`, `revision`, `contributor`, `filename`, `learning_record`, `public_url`을 원문별로 대조 |
| `documents` | 머리말 전체, 상대 `path`, Markdown 전체 바이트의 `sha256`을 대조. 패키지 경로와 Drive 파일 ID는 별개 |

문서 발급용 `content_sha256`은 발급 시 붙는 ID·버전·시각을 제외한 내용 해시다. Drive의 Markdown 전체 바이트 해시와 구분한다. 콘티의 Content Hash는 JSON 내용 해시다. 영상은 MP4 바이트 해시로 승인 대상을 확인한다.

## 체크포인트와 재개

| 구간 | 재개 시 확인할 값 |
|---|---|
| 실행 시작 | `thread_id`와 `run_id` 연결, 중복 키, 입력 판본, 실행 당시 설정 |
| 정제·평가 | 원문 키와 업로드 행의 공유 결정·파일 ID·해시, 이전 판본의 제한과 최신 평가, 후보별 평가 ID·버전, 보류·오류·근거 충돌, 다음 작업 |
| 사람의 판단 | H01 선택 대상과 평가 ID, H02 영상 판본과 승인 해시, 요청·결정·재검수 회차 |
| 외부 저장·예약 | 작업 키, 요청 전송 여부, 외부 ID, 확인 결과. 결과가 불명확하면 조회 또는 수동 확인 |

체크포인트에는 재개에 필요한 참조만 보존한다. 재개할 때는 저장된 참조로 업로드 행과 평가 기록을 다시 조회해 외부 호출 전에 공유 가능 여부를 판정한다. 파일 본문, 인증정보, 외부 서비스 응답 원문은 제외한다. 테이블 구조는 공식 체크포인터에 맡기고 업무 기록은 별도 관리한다.

## 어댑터 구현 전 확인할 사항

BEF-25는 팀원별 Drive 인증, BEF-26은 시험 행 변경 후 재조회, BEF-27은 예약·결과 조회·삭제 확인이 남아 있다. 아래 내용은 문서와 검증용 스키마의 대조 결과다. 실제 계정에서 쓰기 권한을 확인한 결과는 별도로 기록한다.

| 쟁점 | 제안 및 확인 대상 |
|---|---|
| 원문 판본 | 현재 Documents에는 Source Revision이 없다. 원문 키와 Drive 파일 ID를 연결하는 영속 기록이 필요하다. RAW 조회에 필요하면 Source Revision을 표시용으로 추가하고 DB 원장과 대조한다. 숫자 Version으로 문자열 revision을 추정하지 않는다. |
| 콘티 판정 | 저장 설계 3.3절에는 여섯 값이 있다. 실제 평가 코드와 Storyboards 검증용 스키마는 PASS, REVISE, EXCLUDE, HOLD 네 값으로 일치한다. REJECT와 INVALID는 추가하지 않는 안을 제안한다. 기존 값이 있으면 이관 방식을 먼저 확인한다. |
| 콘티 파일 | 저장 설계 3.3절은 Drive File ID를 Markdown ID로 설명한다. 공통 스키마 1절은 JSON ID를 사용한다. JSON ID와 Markdown URL을 분리하고 같은 후보·판본 경로에 두 파일을 저장하는 안을 제안한다. |
| 업로드와 재시도 | 업로드 행에서 원문 키를 찾는 방법, 실행 전 파일의 작업 키 관리, 외부 쓰기 기록을 구현할 담당 이슈를 확정한다. |
| 승인과 재처리 | 초안에 수정이 없을 때의 채택 규칙, 재검수 회차, 화면의 재처리 요청과 기존 게시 상태의 관계를 확인한다. 저장·동기화·게시 상태를 한 값으로 합치지 않는다. |
| Notion 선택지 | Category, Keywords, Channel의 허용값과 작성자 계정 연결을 확인한다. 실제 행 변경 후 다시 읽는 검증은 별도 진행한다. |
