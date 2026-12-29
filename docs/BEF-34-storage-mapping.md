# BEF-34 저장 항목 대조표

검토 기준은 `origin/dev`의 `b58ec77`이다(2026-12-26). [공통 스키마](schema.md), [저장 설계](architecture/data-storage-schema.md), [Notion 컬럼](notion.md), [Drive 연결](drive.md), [TIL V2.2](til/til-template-v2.2.md)를 대조했다. Notion은 [검증용 스키마](../tests/fixtures/notion_schema.json)를 기준으로 했다. 영상과 게시는 [`graph.py`](../src/reelforge/graph.py), [`state.py`](../src/reelforge/state.py), 어댑터 코드와도 대조했다. 실제 서비스에서 쓰기를 확인한 것은 [Drive 영상 저장과 이동, 휴지통](drive.md)뿐이다. Notion 행 생성과 Buffer 예약은 확인 전이다.

영상·게시 절에서는 상태를 넷으로 나눈다.

| 표시 | 뜻 |
|---|---|
| 확정 | 병합된 팀 문서나 이슈에 결정이 있거나 Slack에서 담당자들이 합의했다. 구현했다는 뜻은 아니다 |
| 구현 완료 | `dev` 코드와 테스트로 확인했다. 팀 결정 기록이 있다는 뜻은 아니다 |
| 제안 | 이 문서의 의견이다. 팀이 합의하기 전에는 구현 기준으로 쓰지 않는다 |
| 미결정 | 정한 기록을 찾지 못했다 |

저장 위치는 [저장소별 책임](#저장소별-책임), 복구는 [체크포인트와 재개](#체크포인트와-재개), 영상 삭제 조건은 [영상 파일의 생명주기](#영상-파일의-생명주기)에서 찾는다. 이 문서의 검증 결과는 위 기준 시점에 해당한다.

## 저장소별 책임

PostgreSQL 칸은 [공통 스키마](schema.md)와 [저장 설계](architecture/data-storage-schema.md)의 논리 모델이다. 실제 테이블 생성 여부와 분리해 읽는다. 지금 [SQL 파일](../src/adapters/migrations/)로 만드는 것은 앱 설정, 문서 ID·버전 발급, `external_resources`, 콘티와 콘티 평가, TIL 채택 결정 테이블이다. 앱 설정은 스케줄러 코드가 쓰고, 나머지를 부르는 노드는 아직 없다.

| 데이터 | Drive 원본 | Notion 조회·관리 | PostgreSQL 기록 또는 제안 |
|---|---|---|---|
| 업로드 원문 | `02_til_raw/{source_namespace}/{source_id}/{source_revision_key}/original.md` | Documents의 RAW 행. 파일 ID, 링크, 해시 | `upload_id`와 `file_number`별 저장 결과, 공유 결정(`sharing`), 파일 ID(`drive_file_id`), 해시(`sha256`). 처음 등록한 행에 원문 키(`source_namespace`, `source_id`, `revision`)를 함께 둔다 |
| 정제 TIL | `03_til_normalized/{category}/{document_id}/{stage}/vNNN.md` | Documents의 NORMALIZED 행. 판본별 원문·이전 판본 연결 | `document_registry`는 주제와 문서 ID, `document_versions`는 판본과 파일 ID(판본마다 다른 파일), `document_version_requests`는 요청과 발급 결과를 연결 |
| 페르소나 | `01_personas/{persona_id}/vNNN.md` | Personas의 ID, 판본, 담당자, 역할, 음성 ID | 실행에서 사용한 판본과 해시를 참조. 실행 전에 만든 페이지는 `run_id`를 비워 `external_resources`에 기록 |
| 콘티 | 후보·판본별 JSON 원본과 사람이 읽을 Markdown | Storyboards의 Drive File ID는 JSON, Drive URL은 Markdown. Source TIL과 Persona는 해당 판본에 연결 | `candidate_id`와 `version`별 파일 ID·내용 해시·저장 상태. 수정 횟수는 후보 단위, 평가와 선정은 별도 기록 |
| 평가·선정 | 채택된 문서와 콘티의 판본을 참조 | Documents와 Storyboards에 판정 요약과 선정 상태 표시 | `evaluation_id`, 실행·대상 판본, 판정·사유·정책 버전. 선정 시 평가 ID, 선택자, 권한, 사유, 상태 보존 |
| 영상·게시 | 승인한 영상만 `05_media/pending/{run_id}/video-vNNN.mp4`. 예약하면 `approved`, 승인 후 폐기하면 `rejected`로 옮긴다. 옮기는 기능은 있고 부르는 노드는 없다([영상 파일의 생명주기](#영상-파일의-생명주기)) | Publications의 영상·콘티·이전 판본 연결, 검수·저장·동기화·게시 상태 | 승인한 영상 ID·판본·해시, 채널·문구·시각과 승인 해시 연결. 게시 결과가 불명확하면 자동 재게시 중지 |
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

문서 발급용 `content_sha256`은 발급 시 붙는 ID·버전·시각을 제외한 내용 해시다. 발급하기 전, 즉 이 값과 `draft_ref`, `previous_draft_ref`, `change_reason`을 넣기 전의 내용으로 계산해 [발급 코드](../src/adapters/documents.py)에 넘긴다. `change_reason`은 자동으로 채운 값만 뺀다. 사람이 고친 변경 사유는 해시에 넣어 새 판본으로 남긴다. Drive의 Markdown 전체 바이트 해시와 구분한다. 콘티의 Content Hash는 JSON 내용 해시다. 영상은 MP4 바이트 해시로 승인 대상을 확인한다.

## 영상 승인과 재제작 규칙

모두 `dev`에 있는 동작이다. 새로 정한 것은 없다. 근거 테스트는 [`tests/test_graph.py`](../tests/test_graph.py)에 있다.

| 규칙 | 상태 | 코드의 동작 | 근거 테스트 |
|---|---|---|---|
| 역할 | 확정([#47](https://github.com/766min/Before_We_Reelforge/issues/47)), 구현 완료 | 승인과 게시 시각 설정은 `USER`와 `ADMIN`, `redo_video`·`edit_conti`·`discard`는 `ADMIN`만 한다. 반려에는 이유가 필요하다 | `test_only_an_admin_can_reject_a_video`, `test_approval_needs_a_known_role` |
| 재제작 횟수 | 구현 완료 | `redo_video`와 `edit_conti`를 합쳐 최대 2회(`MAX_VIDEO_RETRIES`). 다 쓰면 승인과 폐기만 받는다. [콘티 흐름 초안](storyboard/flow-nodes-state.md)의 횟수와 같다 | `test_video_is_remade_at_most_twice` |
| 분기 | 구현 완료 | `redo_video`는 콘티를 유지하고 `CHECK`를 거쳐 M01로 간다. `edit_conti`는 P04나 P05에서 새 판을 쓰고 다시 평가한다. `discard`는 실행을 끝낸다 | `test_redo_video_keeps_the_storyboard`, `test_edited_storyboard_is_evaluated_again`, `test_discarded_video_is_not_scheduled` |
| 재승인 | 확정([공통 스키마](schema.md#게시-요청과-승인)), 구현 완료 | S02 뒤에 승인 해시를 다시 계산한다. 영상, 문구, 채널, 게시 시각이 바뀌었거나 시각이 지났으면 예약하지 않고 H02로 돌아간다 | `test_change_after_approval_needs_a_new_approval`, `test_time_passed_while_saving_asks_for_a_new_time` |
| 승인 정보 초기화 | 구현 완료 | 반려하거나 잘못 답하면 `approval_digest`, `reviewer_id`, `reviewed_at`을 함께 비운다 | `test_selecting_or_rejecting_is_not_an_approval` |
| 외부 참조 초기화 | 구현 완료 | 재제작을 고르면 `drive_file_id`와 `notion_id`를 비운다. 이미 저장한 파일과 카드는 지우지 않는다. `buffer_post_id`는 예약 뒤에 H02로 돌아가는 경로가 없어 비울 일이 없다 | `test_new_video_does_not_reuse_the_old_file_and_card` |
| 중복 게시 방지 | 확정([#47](https://github.com/766min/Before_We_Reelforge/issues/47)), 구현 완료 | 예약이나 게시 결과를 모르면 `publication=UNKNOWN`으로 X01에 간다. B01로 되돌아가지 않는다 | `test_unclear_booking_is_not_booked_again`, `test_unknown_result_error_is_not_retried` |
| 이력 보존 | 구현 완료(체크포인트까지) | H00·H01·H02·CONFIRM의 답을 `answers`에 쌓고, 콘티 수정이나 재평가로 끝난 선정은 `closed_selections`에 남긴다. `review_records` 테이블은 아직 없다 | `test_selecting_or_rejecting_is_not_an_approval`, `test_confirming_a_save_keeps_the_approver` |

`answers`는 승인 해시만 남기고 영상 버전, 파일 해시, Drive 파일 ID는 남기지 않는다. 재제작하면 State의 이 값들도 새 영상의 값으로 바뀐다. 어느 영상을 반려했는지 업무 기록으로 찾으려면 `review_records`와 `external_resources`가 필요하다.

## 노드별 저장 계약

노드 ID와 경로는 [그래프 설계](architecture/graph-design.md)를 따른다. S01부터 C01까지의 실제 노드는 아직 없다. "읽는 값"과 "돌려주는 값"은 그래프와 어댑터가 요구하는 것만 적었고, 노드 안의 처리 순서는 노드 담당자가 정한다. PostgreSQL 칸의 `external_resources`는 테이블과 [기록 코드](../src/adapters/resources.py)가 있지만 부르는 노드가 없다. `execution_events`에는 [`runs.py`](../src/reelforge/runs.py)가 단계의 시작과 결과, 사람의 결정을 남긴다. V01의 조회 결과와 X01의 확인 근거는 아직 남기지 않는다.

### 입력과 저장 대상

| 노드 | 읽는 State | 돌려주는 State | 외부 쓰기·조회 | PostgreSQL에 남길 것(제안) |
|---|---|---|---|---|
| S01 영상 저장 | `run_id`, `video_version`, `preview_ref`, `preview_sha256`, `drive_file_id` | `drive_file_id` | Drive `save_video`. H02 승인 직후 | `external_resources`에 작업 키, 파일 ID, 해시, 영상 버전 |
| S02 발행 카드 | `run_id`, `video_id`, `video_version`, `preview_sha256`, `drive_file_id`, `selected_id`, `caption`, `channel_id`, `publish_at`, `notion_id` | `notion_id` | Notion Publications `create`. S01 직후 | `external_resources`에 작업 키와 행 ID |
| B01 예약 | 승인 해시의 일곱 값, `approval_digest`, `preview_ref` | `buffer_post_id` | Buffer `schedule`. S02 뒤 승인 해시가 같고 시각이 남았을 때 | `external_resources`에 작업 키와 게시물 ID |
| V01 게시 확인 | `buffer_post_id` | `publication`, `next_check_at`, `verification_ref`, `permalink` | Buffer `result` 조회만. 예약 직후와 `next_check_at`마다 | `execution_events`에 조회 결과 |
| F01 결과 기록 | `notion_id`, `video_id`, `video_version`, `permalink`, `verification_ref` | 필수 없음 | Notion 상태와 링크 갱신. 게시를 확인한 뒤 | 게시 결과. 테이블 미결정 |
| X01 수동 복구 | `publication`, `publication_error`, `buffer_post_id` | `publication`, `cleanup_verified` | 쓰지 않는다. 사람이 Buffer와 Instagram을 확인 | `execution_events`에 [정리 조건](#정리-조건)의 확인 근거 |
| C01 정리 | `cleanup_verified`, `drive_file_id`, `notion_id` | 필수 없음 | 이번 실행이 만든 자원만 정리. [정리 조건](#정리-조건)을 모두 확인했을 때만 | `external_resources`로 이번 실행의 자원을 찾음 |

- **ID와 해시:** Drive 파일은 경로가 아니라 `drive_file_id`로 가리키고 내용은 `preview_sha256`으로 확인한다. Publications 행은 `Video ID`와 `Video Version`으로 찾고 `Drive File ID`, `Video Hash`, `Storyboard`, `Previous Version`이 다르면 멈춘다.
- **영상 버전:** M03은 다시 만들 때마다 `video_version`을 올려야 한다. 같은 실행과 버전에 다른 내용을 넣으면 `save_video`가 `FatalError`로 거절한다.
- **게시 시각만 바뀐 재승인:** S01과 S02가 다시 돈다. 이미 있는 `drive_file_id`와 `notion_id`를 다시 쓰고 카드의 예약 정보만 고친다.
- **상태 이름:** Buffer 어댑터의 `SCHEDULED`는 State에서 `PENDING`이다. V01이 바꿔 돌려준다.

### 실패와 복구

`RetryableError`와 `FatalError`는 실행을 `FAILED`로 멈춘다. 그래프는 자동으로 다시 시도하지 않고, 재개하면 멈춘 노드부터 다시 돈다. `ManualRequiredError`의 처리는 노드마다 다르다.

| 노드 | `ManualRequiredError`가 나면 | 중복을 막는 방법 | 복구 조건 |
|---|---|---|---|
| S01 | `CONFIRM`에서 관리자를 기다린다 | 같은 내용이면 기존 파일 ID를 돌려주고, 다르면 거절한다 | 저장됨: 파일 ID와 승인한 영상의 해시가 모두 맞아야 S02로 간다. 저장 안 됨: S01을 다시 부른다 |
| S02 | `CONFIRM` | 같은 영상 ID와 버전의 행을 다시 쓴다. 재시작과 동시 실행은 [`create_row`](../src/adapters/save_once.py)로 만들어야 막는다 | 행 ID를 받아 승인 해시를 다시 비교한다. 만들어지지 않음: S02를 다시 부른다 |
| B01 | `UNKNOWN`으로 X01 | 같은 채널·문구·시각의 예약이 있으면 새로 만들지 않는다 | 자동으로 다시 예약하지 않는다 |
| V01 | `UNKNOWN`으로 X01 | 조회만 한다 | `PENDING`이면 `LATER`에서 기다렸다가 다시 조회한다 |
| F01 | `CONFIRM` | 기록만 다시 한다. 게시는 다시 하지 않는다 | 관리자가 기록을 확인하면 끝낸다 |
| X01 | 실행이 멈추고 상태는 `MANUAL_REQUIRED` | 외부에 쓰지 않는다 | [정리 조건](#정리-조건)을 모두 확인해 `publication=FAILED`와 `cleanup_verified=true`를 돌려줄 때만 C01로 간다. 그 밖에는 실행을 끝내고 `MANUAL_REQUIRED`로 남긴다 |
| C01 | `CONFIRM` | 게시됐거나, 예약이 남아 있거나, 결과를 모르면 정리하지 않는다 | 관리자가 정리를 확인하면 끝낸다. 안 됐으면 C01을 다시 부르고, C01은 정리 조건을 다시 확인한다 |

### 정리 조건

[그래프 설계](architecture/graph-design.md)에서 정한 대로 X01은 아래 세 가지를 모두 확인한 경우에만 `cleanup_verified`를 참으로 돌려준다. 게시되지 않았다는 사실만으로 예약이 없다고 보지 않는다.

1. 게시되지 않았다.
2. 살아 있는 예약이 없다. 미래 예약이 있거나 조회 결과가 분명하지 않으면 정리하지 않는다.
3. 확인한 사람에게 정리할 권한이 있다.

- **확인 근거(제안):** 실행 ID, 영상 ID와 버전, Buffer 게시물 ID, 정리할 Drive 파일 ID와 Notion 행 ID, 확인한 사람과 시각, 조회 결과를 `execution_events`에 남긴다. 게시물 ID가 없으면 채널, 문구, 예약 시각으로 찾은 결과를 남긴다.
- **다시 확인(제안):** C01은 정리하기 직전과 재개할 때마다 근거가 같은 실행, 영상 버전, 외부 자원의 것인지 대조하고 예약과 게시 상태를 다시 조회한다. 하나라도 다르거나 분명하지 않으면 아무것도 지우지 않고 관리자에게 넘긴다.
- **지금 코드:** 그래프는 `cleanup_verified`와 `publication` 값만 보고 근거는 확인하지 않는다. 두 노드는 아직 없다.
- **노드를 만들 때 필요한 테스트:** 미래 예약이 남은 경우, 예약 조회가 불명확한 경우, 권한이 없는 경우, 다른 영상 버전의 근거인 경우, 정리가 멈춘 사이 예약이나 게시가 확인된 경우에 정리하지 않는지 본다.

### 게시 시각

시각 세 가지를 구분하고 서로 대신 쓰지 않는다.

| 시각 | 값의 출처 | 남길 곳 |
|---|---|---|
| 예약 시각 | 승인받은 `publish_at` | Notion `Scheduled At` |
| 실제 게시 시각 | Buffer가 준 `sentAt` | Notion `Published At`. DB에 둘 곳은 미결정 |
| 관측 시각 | V01이 게시를 처음 확인한 때 | `execution_events`(제안) |

- **시각이 오지 않으면:** 게시 상태는 `PUBLISHED`로 두고 `Published At`은 비운다. 예약 시각이나 관측 시각으로 채우지 않고, 실제 게시 시각을 모른다는 것과 관측 시각을 DB에 남긴다.
- **확인한 것:** [Buffer API 문서](https://developers.buffer.com/reference.html)의 `Post`에는 `sentAt`이 있고 값이 없을 수 있다. 우리가 쓰는 MCP `get_post` 응답에도 오는지는 실제 게시 시험에서 확인한다.
- **지금 코드:** `PostResult.published_at`이 `sentAt`을 돌려주고, 값이 없으면 비어 있다. State에는 이 시각을 담을 곳이 없다. F01까지 넘기는 방법은 노드를 만들 때 정한다.
- **구현할 때 필요한 테스트:** 예약보다 늦게 게시된 경우와 시각이 오지 않은 경우를 본다.

### 책임 경계

| 맡는 쪽 | 책임 |
|---|---|
| 그래프(서인, BEF-35) | 노드 순서, 승인 해시 재비교, 재제작 횟수, 결과를 모를 때 멈추는 경로 |
| 어댑터(서인, BEF-36·BEF-49) | 파일·행·예약 하나를 정확히 쓰고 읽기, 해시 확인, 결과를 모르는 쓰기를 구분하기 |
| 노드 담당(미정, [BEF-41](https://github.com/766min/Before_We_Reelforge/issues/47)) | State 값을 어댑터 인자로 바꾸고, 외부 쓰기 전후 기록을 남기고, 위 표의 값만 돌려주기 |
| 공통 스키마(성수, BEF-28) | `external_resources`, `review_records` 등의 컬럼과 제약. `external_resources`는 [SQL 파일](../src/adapters/migrations/0003_external_resources.sql)로 만들었다. 영상·검수·게시 기록은 [#103](https://github.com/766min/Before_We_Reelforge/issues/103)에서 만들며 담당은 미정이다 |
| 화면(미정, BEF-39·BEF-40) | 로그인한 사람의 ID와 역할을 서버가 채우기([방법](login.md#다른-api에-붙이기)), 영상 재생, CONFIRM 답 받기 |

### 구현 전에 풀어야 할 어긋남

| 항목 | 지금 | 필요한 결정이나 작업 |
|---|---|---|
| 카드에 날짜·링크 쓰기 | `RecordStore.set_publish_info`로 `Scheduled At`, `Published At`, `Instagram URL`, `Buffer Post ID`를 기존 행에 쓸 수 있다([Notion 안내](notion.md#코드에서-쓰기)). 부르는 노드는 없고 실제 Notion에서는 확인하지 않았다 | S02의 예약 정보 갱신과 F01을 만들 때 부른다 |
| 예약 직전 Drive 대조 | [공통 스키마](schema.md#게시-요청과-승인)는 Drive에서 받은 파일로 승인 해시를 다시 계산하라고 한다. `schedule`은 서버 파일의 해시만 보고, `FileStore`에는 영상을 내려받는 기능이 없다 | S01의 저장 직후 확인만으로는 그 뒤에 파일이 바뀌지 않았다고 볼 수 없다. 예약 직전에 파일 ID와 내용 해시를 확인하는 것을 성수가 권했다(#91 리뷰). 꼭 필요한 조건으로 할지 정하고, 하기로 하면 `FileStore`에 확인 기능을 추가한다 |
| 예약 직전 공유 확인 | 예약 직전에 원문과 TIL의 공유 여부를 다시 확인하고, 금지됐으면 예약하지 않기로 했다([공통 스키마 7절](schema.md#7-구현할-때-필요한-테스트), [#47](https://github.com/766min/Before_We_Reelforge/issues/47)). 그래프는 콘티를 만들기 전 `ADOPT`와 제작 전 `CHECK`에서만 확인하고 S02와 B01 사이에는 확인이 없다 | 확인할 곳과, 막혔을 때 State에 남길 값을 BEF-41에서 정한다 |
| 이동과 정리 | Drive에는 폴더 이동과 휴지통 기능이 있다([Drive 안내](drive.md#코드에서-쓰기)). 부르는 노드는 없고, Notion과 Buffer에는 지우는 기능이 없다 | 예약 뒤 이동과 폐기 뒤 이동을 부를 곳을 정한다. C01이 카드와 예약까지 정리할지도 정한다 |
| 수동 확인 뒤 재개 | X01이 예약이나 게시를 확인해도 V01·F01로 이어지는 경로가 없다 | 관리 화면에서 처리할지 그래프에 경로를 둘지 정한다 |
| 예약 직전에 시각이 지남 | S02 뒤에는 H02로 돌아가지만, B01에서 멈춘 사이에 시각이 지나면 재개해도 B01이 같은 오류로 실패한다 | 다시 승인받는 경로가 필요한지 정한다 |
| State에 없는 이름 | [State 설계](architecture/state-design.md)의 `overlap`, `timeline`은 `state.py`에 없다. M01의 시각은 [`timings_ref`](voice.md#결과)로 넘긴다 | 다음 노드로 넘기는 방법을 P01, M02의 담당자와 정한다 |

## 영상 파일의 생명주기

12월 25일 Slack에서 서인과 민지가 합의했다. 반려하거나 폐기한 영상의 7일 규칙은 성수·서인 결정(12월 26일)이다. 7일은 반려나 폐기를 결정한 시점부터 센다. 서버 파일을 지우거나 휴지통으로 옮기는 단계에는 모두 [아래 공통 조건](#영상-파일을-지우거나-버리기-전-조건)을 적용한다. "지금 코드" 칸에 없다고 적은 것은 정책만 정했고 구현하지 않았다.

| 단계 | 확정한 정책 | 지금 코드 |
|---|---|---|
| 제작 완료 | 서버의 `/app/videos/{run_id}/video-vNNN.mp4`에만 둔다. 컨테이너를 새로 만들어도 남도록 Docker Volume을 쓴다 | 승인 전 Drive에 쓰는 경로가 없다. 볼륨은 [`compose.yml`](../compose.yml)의 `videos`를 `/app/videos`에 연결했다(#117) |
| 승인 | `05_media/pending/{run_id}/video-vNNN.mp4`에 저장한다. 여기서 `pending`은 예약 대기를 뜻한다 | 구현 완료(`save_video`) |
| 예약 성공 | 같은 파일을 `approved`로 옮긴다. File ID는 그대로다. 이동만 실패하면 예약을 다시 하지 않고 이동만 다시 시도한다 | 옮기는 기능은 구현 완료(`move_video`). 부르는 노드가 없다 |
| 예약 여부 판단 | Drive 폴더가 아니라 DB의 게시 상태로 판단한다 | 체크포인트의 State만 있다 |
| 승인 전 반려·폐기 | Drive에 올리지 않고 서버에 둔다. 결정한 시점부터 7일 뒤 [공통 조건](#영상-파일을-지우거나-버리기-전-조건)이 맞으면 사람의 확인 없이 자동으로 지운다 | 지우는 기능이 없다 |
| 승인 후 폐기·재제작 | 이미 저장한 파일을 `rejected`로 옮긴다. 결정한 시점부터 7일이 지나면 폐기를 결정한 관리자에게 알리고, 확인을 받고 [공통 조건](#영상-파일을-지우거나-버리기-전-조건)이 맞을 때만 휴지통으로 옮긴다. 자동으로 휴지통에 보내지 않고 영구 삭제도 하지 않는다. 민지도 [#92](https://github.com/766min/Before_We_Reelforge/pull/92)에서 관리자 확인에 동의했다 | 옮기기와 휴지통 기능은 구현 완료(`move_video`, `trash_video`). 부르는 코드와 7일 알림은 없다 |
| 게시 확인 | [공통 조건](#영상-파일을-지우거나-버리기-전-조건)이 맞으면 서버 파일을 지운다. `UNKNOWN`과 `FAILED`는 게시를 확인한 것이 아니므로 남긴다 | 지우는 기능이 없다 |
| 오래 승인하지 않음 | 7일이 지나면 알린다. 자동으로 폐기하지 않는다 | H02는 기한 없이 기다리고 알림은 없다 |
| 재제작 | 새 버전으로 만들고 다시 승인받는다. 이전 버전과 반려 이유는 DB에 남긴다 | 새 버전과 재승인은 그래프 테스트로 확인했다. DB 기록은 없다 |
| 중복 방지 | File ID와 SHA-256으로 확인한다 | 한 번의 호출 안에서는 구현 완료. 재시작과 동시 실행은 영상 저장을 [작업 기록 코드](../src/adapters/resources.py)에 이어야 막는다. 문서 저장과 Notion 행 생성만 이었고 영상 저장은 아직 잇지 않았다 |
| Publications 행 | 최종 승인 때 만든다 | 그래프는 S01 저장 뒤 S02에서 만든다. 어댑터도 `Drive File ID`를 요구한다. S02 노드는 없다 |

**승인 후 폐기·재제작이 생기는 경우:** 승인해 S01이 저장한 뒤 게시 시각이 지나면 H02로 돌아온다. 이때 관리자가 재제작이나 폐기를 고르면 파일이 이미 `pending`에 있다. 재제작은 State의 `drive_file_id`를 비우고 폐기는 바로 실행을 끝내며, 둘 다 C01을 거치지 않는다. `rejected`로 옮길 파일은 `external_resources`에서 찾아야 한다.

**담당:** Docker Volume은 민지, 재배포 뒤 복구와 서버·Drive 파일 정리는 서인이 맡는다.

### 영상 파일을 지우거나 버리기 전 조건

[#108](https://github.com/766min/Before_We_Reelforge/issues/108)과 [#92](https://github.com/766min/Before_We_Reelforge/pull/92) 리뷰에서 정한 조건이다. 서버 파일 삭제와 Drive 휴지통 이동에 똑같이 적용한다. **아직 구현하지 않았다.** `trash_video`가 파일 ID·이름·버전·해시·폴더를 확인하는 것이 전부이고, 나머지 조건을 확인하고 정리를 실행하는 코드는 없다.

- 살아 있는 예약이 있거나 예약·게시 결과가 분명하지 않으면 중단한다.
- 정리하기 직전에 실행 ID, 영상 ID·판본·해시, 파일 위치, 소유·정리 권한, 예약·게시 상태를 다시 대조한다. 하나라도 다르면 중단한다.
- 같은 실행의 정리와 이동은 동시에 하지 않는다. DB 작업권과 외부 편집 제한을 보장할 수 없거나 대조한 값이 다르면 실행하지 않고 사람이 확인하도록 넘긴다.
- 승인 전 반려·폐기한 영상의 자동 삭제는 사람의 확인만 생략한다. 위 조건은 생략하지 않는다.
- 승인 후 폐기한 영상에 대한 관리자의 확인은 확인할 때의 대상과 판본에만 유효하다. 달라졌으면 다시 확인받는다.

7일 알림을 받고 확인하는 사람은 폐기를 결정한 관리자다(서인 결정). #108의 "최종 관리자"도 이 사람을 뜻한다.

### 아직 정할 것

| 항목 | 지금까지 정해진 것 | 정할 것 |
|---|---|---|
| 영상 정보와 검수 기록의 원본 | 서인과 민지는 PostgreSQL에 두기로 했다 | 성수의 확인. 영상 테이블을 따로 둘지([공통 스키마 8절](schema.md#8-확인이-필요한-내용)), `external_resources`와 `review_records`로 충분한지, 이전 승인과 영상 버전을 잇는 컬럼. 공통 형식의 [`VideoRef`](../src/reelforge/contracts/publication.py)는 `drive_file_id`가 필수라 승인 전 영상에는 쓸 수 없다 |
| `external_resources` | 서인이 [공통 스키마 1절](schema.md#콘티-저장과-수정)의 컬럼과 상태값으로 [구현했다](../src/adapters/resources.py). 작업 키는 `서비스:종류:대상 ID:v버전`이고, 맡은 작업은 10분 뒤 다른 쪽이 이어받을 수 있다. 문서 저장과 Notion 행 생성은 [연결 함수](../src/adapters/save_once.py) `save_document`, `create_row`로 이었고, 콘티 JSON은 [콘티 저장 함수](drive.md#콘티-json-저장과-조회)가 이것으로 저장하고 다시 찾는다. 부르는 노드는 아직 없다. 끝난 작업(`DONE`)을 다시 부르면 읽기만 하고, 없거나 다르면 `UNKNOWN`으로 바꾸며, 조회가 실패하면 `DONE`으로 둔다. Notion 행의 주소에서 페이지 ID 하나를 알 수 없을 때도 `UNKNOWN`이다. `parent_id`에는 Drive 폴더 ID나 처음 등록할 때의 Notion 데이터 소스 ID를 적고, 설정이 다른 데이터 소스로 바뀌면 만들지 않고 멈춘다. Drive 문서의 종류는 `til_raw`, `til_normalized`, `storyboard_json`, `storyboard_markdown`, `persona_markdown`이다. 영상 저장과 Buffer 예약은 잇지 않았다 | `UNKNOWN`을 사람이 확인한 뒤 푸는 방법 |
| 재배포 뒤 복구 | 체크포인트는 `pgdata` 볼륨에, 영상은 `videos` 볼륨에 남긴다 | 영상이 없을 때의 처리. 지금은 S01이 `FatalError`로 멈추고 다시 렌더링하는 경로가 없다 |
| 파일 정리 | 기간, 세기 시작하는 시점, 담당은 위와 같다 | 정리를 실행할 곳과 주기, DB 작업권과 외부 편집 제한을 보장하는 방법, 결정한 시각과 사람을 읽어 올 업무 기록. 지금은 체크포인트의 `answers`에만 있다 |
| 이전 카드 연결 | 재제작하면 새 행을 만든다 | `Previous Version`으로 이전 카드를 이을지 여부 |
| 예약하거나 게시한 뒤 공유 금지 | 예약 전에는 막는다 | 이미 만든 예약과 게시물을 어떻게 할지([공통 스키마 8절](schema.md#8-확인이-필요한-내용)) |

## 체크포인트와 재개

| 구간 | 재개 시 확인할 값 |
|---|---|
| 실행 시작 | `thread_id`와 `run_id` 연결, 중복 키, 입력 판본, 실행 당시 설정 |
| 정제·평가 | 원문 키와 업로드 행의 공유 결정·파일 ID·해시, 이전 판본의 제한과 최신 평가, 후보별 평가 ID·버전, 보류·오류·근거 충돌, 다음 작업 |
| 사람의 판단 | H01 선택 대상과 평가 ID, H02 영상 판본과 승인 해시, 요청·결정·재검수 회차 |
| 외부 저장·예약 | 작업 키, 요청 전송 여부, 외부 ID, 확인 결과. 결과가 불명확하면 조회 또는 수동 확인 |

체크포인트에는 재개에 필요한 참조만 보존한다. 재개할 때는 저장된 참조로 업로드 행과 평가 기록을 다시 조회해 외부 호출 전에 공유 가능 여부를 판정한다. 파일 본문, 인증정보, 외부 서비스 응답 원문은 제외한다. 테이블 구조는 공식 체크포인터에 맡기고 업무 기록은 별도 관리한다.

## 어댑터 구현 전 확인할 사항

Drive는 폴더를 소유한 계정으로 영상 저장을 확인했고 다른 팀원 계정은 확인 전이다. BEF-26은 시험 행 변경 후 재조회, BEF-27은 예약·결과 조회·삭제 확인이 남아 있다. 아래 내용은 문서와 검증용 스키마의 대조 결과다. 실제 계정에서 쓰기 권한을 확인한 결과는 별도로 기록한다.

| 쟁점 | 제안 및 확인 대상 |
|---|---|
| 원문 판본 | 현재 Documents에는 Source Revision이 없다. 원문 키와 Drive 파일 ID를 연결하는 영속 기록이 필요하다. RAW 조회에 필요하면 Source Revision을 표시용으로 추가하고 DB 원장과 대조한다. 숫자 Version으로 문자열 revision을 추정하지 않는다. |
| 콘티 판정 | 평가 코드, DB의 콘티 평가 테이블, Storyboards 검증용 스키마는 PASS, REVISE, EXCLUDE, HOLD 네 값으로 일치한다. [공통 스키마 4절](schema.md#4-v11에서-바꿀-내용)에 따라 REJECT와 INVALID는 추가하지 않는다. 기존 값이 있으면 이관 방식을 먼저 확인한다. |
| 콘티 파일 | Drive File ID에는 JSON ID를, Drive URL에는 Markdown 링크를 넣기로 합의했다(공통 스키마 1절). 같은 후보·판본 경로에 두 파일을 저장하는 안은 제안이다. |
| 업로드와 재시도 | 외부 쓰기 기록은 [작업 기록 코드](../src/adapters/resources.py)로 구현해 [문서 저장과 Notion 행 생성](../src/adapters/save_once.py)에 이었고, 실행 전에 만드는 파일은 `run_id`를 비워 같은 방식으로 적는다. 업로드 행은 [#101](https://github.com/766min/Before_We_Reelforge/issues/101)에서 만들며 담당은 미정이다. |
| 승인과 재처리 | 재검수 회차는 영상 검수 답만 세고, 재처리는 새 상태값 없이 요청 기록만 남기기로 했다(공통 스키마 3절). TIL 채택을 확인하고 저장하는 순서는 그래프에 있고(BEF-52), 채택 결정 [테이블](../src/adapters/migrations/0005_til_adoptions.sql)과 [저장·조회 코드](../src/adapters/adoptions.py)도 있다. 그래프에 넣을 [`check_adoption`과 `save_adoption`](../src/reelforge/adoption_node.py)도 있다. [TIL 평가 테이블](../src/adapters/migrations/0010_til_evaluations.sql)은 있지만 원문 비교 테이블이 없어 근거를 읽는 함수는 아직 잇지 않았다. 관리자의 반려도 `til_adoptions`에 저장한 뒤 실행을 끝낸다. 저장·동기화·게시 상태를 한 값으로 합치지 않는다. |
| Notion 선택지 | Category, Keywords, Channel의 허용값과 작성자 계정 연결을 확인한다. 실제 행 변경 후 다시 읽는 검증은 별도 진행한다. |
