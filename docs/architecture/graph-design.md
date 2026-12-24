# Before We ReelForge | 실행 그래프와 복구

2026-12-24 · 파일럿 V1 · 통합 설계 `project-architecture.md` · 상태 계약 `state-design.md`

## 정상 경로와 사람의 결정

> **원문** · `v1-workflow.md` 1·2절 · `2026-12-24-meeting.md` 1·4절. 기존 팟캐스트 분기를 제외하고 마스터 미달 시 종료 경로를 관리자 선택으로 변경했다.

**확정** — 80점은 통과 하한에 포함한다. 기존 평가의 최종 PASS와 필수 조건 충족을 함께 확인한다. 자동 제작을 포함해 모든 영상은 H02에서 사람이 확인한다. **V1 유지** — 노드 번호와 Buffer 게시 경로. **제안** — 보류, 재검토, 오류 복구의 구체적인 연결 방식.

~~~mermaid
flowchart TD
  T[APScheduler] --> A01[실행 등록 A01]
  A01 -->|중복 또는 입력 없음| STOP[사유 기록 후 종료]
  A01 -->|새 실행| P01[주제별 통합 P01]
  P01 --> P02[근거 검수와 개선 P02]
  P02 -->|미채택| HOLD[보류 또는 종료]
  P02 -->|채택| P04[세 화자 병렬 생성 P04]
  P04 --> E01[후보별 독립 평가 E01]
  E01 --> E02{집계 E02}
  E02 -->|고칠 일반 콘티가 남음 · 1회| P04
  E02 -->|마스터 수정 · 3회까지 작성| P05
  E02 -->|일반 1편 통과| PICK[선택 버전 확정]
  E02 -->|일반 2편 이상 통과| H01[사람이 한 편 선택 H01]
  E02 -->|일반 0편 통과| P05[마스터 신규 작성 P05]
  P05 --> E01
  E02 -->|공통 근거 충돌| VERIFY[TIL 근거 확인 VERIFY_TIL]
  E02 -->|평가 대상 전부 보류| INPUT[입력 확인 CHECK_INPUT]
  E02 -->|마스터 통과| PICK
  E02 -->|마스터 최종 미달| ADMIN[관리자 지정 H01]
  H01 --> PICK
  H01 -->|다시 생성 · 2회까지| P04
  H01 -->|폐기| STOP
  ADMIN --> BLOCK[미달작 제작 허용 미합의]
  PICK --> CHECK{제작 인계 검증}
  CHECK -->|BLOCK| STOP
  CHECK -->|PRODUCE| M01[음성 M01] --> M02[시각 자료 M02] --> M03[렌더링 M03]
  M03 --> H02{사람의 영상 확인 H02}
  H02 -->|영상만 다시 · 2회까지| CHECK
  H02 -->|콘티 수정 · 2회까지| REWRITE[해당 콘티만 새 버전 P04·P05] --> E01
  H02 -->|폐기| STOP
  H02 -->|승인| S01[영상 저장 S01] --> S02[발행 카드 S02]
  S02 --> B01[Buffer 예약 B01] --> V01{게시 조회 V01}
  V01 -->|예약 유지| LATER[다음 조회 대기] --> V01
  V01 -->|게시 확인| F01[기록과 전사 공지 F01]
  V01 -->|결과 불명| X01[수동 확인 X01]
~~~

E02는 일반과 마스터 단계를 구별한다. 일반 후보를 모두 평가한 뒤에만 0편 분기를 적용한다. 마스터 최종 미달은 관리자 선택으로 끝나며 P05로 무한 회귀하지 않는다. 기존 W01·W02 팟캐스트와 직접 게시 경로는 V1에서 제외한다.

## 판정 예시

> **원문** · `2026-12-24-meeting.md` 1절 「콘티 선정과 사람 검토」. 회의록 3절에 남았던 경계값은 12/24 서인의 후속 답변 “80점 포함이야”로 확정했다. 표의 점수 조합은 분기 확인용으로 새로 구성했다.

별도 표시가 없으면 최종 판정과 필수 조건이 점수 예시에 부합하는 최신 버전 기준이다. 점수 외에 근거 충돌이나 평가 오류가 남아 있으면 별도 검토한다.

| 일반 후보 점수 | 마스터 | 기대 경로 |
|---|---|---|
| 80점이지만 mandatory_pass=false (H12) | 해당 없음 | 선정 기록이 있어도 제작 인계 BLOCK |
| 80 / 79 / 62 | 없음 | 첫 후보 자동 제작 → H02 |
| 80 / 80 / 79 | 없음 | 통과한 두 편 중 H01 선택 → 제작 → H02 |
| 79 / 75 / 60 | 80 | 마스터 자동 제작 → H02 |
| 79 / 75 / 60 | 최종 79 | 관리자 H01 지정 → 현행 인계 조건 미충족으로 제작 차단 |
| 79 / 75 / 응답 없음 | 대기 | 집계 미완료. 미달로 간주하지 않음 |

### 보류·오류·근거 충돌 분기

팀이 새 정책을 확정하기 전까지 `evals/v2/workflow/selection.yaml`의 분기를 그대로 따른다. 아래 순서로 먼저 맞는 조건을 적용한다. #41에서는 행마다 테스트를 따로 둔다.

| 순서 | 일반 후보 판정 | v2 사례 | next_action과 경로 |
|---|---|---|---|
| 1 | 공통 근거 충돌이 하나라도 있음 | S08 | VERIFY_TIL. 다른 후보가 통과했어도 집계를 멈추고 TIL 근거를 확인 |
| 2 | 기술 실패 또는 수정 대기가 남음 | S05, S10 | FINISH_ORDINARY. 예시 코드는 예외로 중단하고 남은 평가를 끝낸 뒤 다시 집계 |
| 3 | 전부 HOLD | S07 | CHECK_INPUT. 마스터를 만들지 않고 입력 자료를 확인 |
| 4 | 일부 HOLD, 나머지 중 한 편 통과 | S09 | PRODUCTION_CHECK. 통과작을 자동 선정 |
| 5 | 일부 HOLD, 나머지 전부 미달 | S06 | NEW_MASTER. P05로 진행 |

마스터 한 편이 HOLD이면 3번과 같이 자료를 확인한다. 최종 미달로 세거나 H01로 보내지 않는다.

## 예외 처리와 재시작 제안

> **원문** · `v1-workflow.md` 2절 B01·V01·F01·C01·X01 · `flow-nodes-state.md` (팀 초안 v16, 커밋 `53a081b`) 「지킬 것」 · `2026-12-24-meeting.md` 4절 · `2026-12-23-integration-wbs.md` 2절. 반려 후 재개 지점은 제안이다.

| 상황 | 처리와 재개 지점 |
|---|---|
| TIL 한 건 또는 근거 부족 | P02에서 원문 안에서 한 번 개선한다. 여전히 근거가 없으면 채택하지 않는다. |
| 후보 수정 | 해당 P04 결과만 새 버전으로 만들고 E01 재평가 후 E02에서 최신 결과를 합친다. 횟수는 아래 평가·수정 상한을 따른다. |
| 영상 반려 | 영상만 수정하면 해당 제작 단계부터, 대본을 바꾸면 평가부터 다시 거친다. 기존 H02 승인을 승계하지 않는다. |
| 예약 응답 유실 | 외부 ID와 채널을 조회한다. 예약 존재 여부가 불명확하면 X01에서 확인하고 자동 재예약하지 않는다. |
| 게시 전 중단 | 미게시와 활성 예약 부재가 모두 확인된 경우에만 C01에서 이번 실행의 생성 자원을 역순 정리한다. 원문과 기존 자원은 보존한다. |
| 게시 후 기록·공지 실패 | F01에서 실패한 기록 또는 공지만 복구한다. 게시물을 지우거나 재게시하지 않는다. 링크 미수신 시 조회 후 공지한다. |

**현행 평가·수정 상한** — `evals/v2/evaluation.yaml`과 #18을 기준으로 일반 후보는 수정 1회와 유효 평가 최대 2회, 마스터는 유효 평가 최대 3회다. HOLD와 기술 재시도는 횟수에서 제외한다. 후보당 E01을 한 번만 실행하던 이전 V1 규칙은 과거 계약이며 적용하지 않는다. 팀이 정책을 바꾸기로 합의하면 관련 문서와 fixture 버전을 함께 갱신한다.

**미결정** — 위 상한과 HOLD 분기의 변경 여부, 복수 통과 선택자(정할 때까지 이용자와 관리자 모두 허용), 관리자의 마스터 재작성 범위, 조회 간격과 중단 한도는 확정 전이다.

## 평가와 제작 인계의 경계

`src/reelforge/evaluation/scoring.py`의 기존 판정을 사용한다. 80점이어도 필수 게이트 NO는 REVISE, UNKNOWN은 HOLD가 될 수 있다. 평가 미완료나 수정 대기를 최종 미달로 세지 않는다.

`evals/v2/VALIDATION.md`의 제작 인계 검증은 선정 상태, 대상과 평가의 식별값 일치(til_version 포함), 작성자와 평가자 분리, PASS, 정수 점수 범위와 mandatory_pass를 확인한다. `evals/v2/workflow/handoff.yaml` H12는 80점 PASS여도 필수 조건 미충족이면 BLOCK이다.

**미합의** — 마스터 미달 후 관리자 지정과 제작 허용의 관계는 미결정이다. 기존 인계 검증을 통과하지 못하면 M01로 진행하지 않는다.

## graph.py

코드는 [`src/reelforge/graph.py`](../../src/reelforge/graph.py), 경로별 테스트는 [`tests/test_graph.py`](../../tests/test_graph.py)에 있다. START는 회차별 진입점이다. P04 내부에서 화자별 생성을 병렬 처리하고 E01 내부에서 후보별 평가를 병렬 실행한다. E02는 해당 회차가 끝나면 한 번 호출한다.

### 다시 만드는 경로

| 상황 | 경로 | 상한과 근거 |
|---|---|---|
| 일반 콘티가 REVISE | 다른 후보가 통과했어도 FINISH_ORDINARY로 P04에서 그 콘티만 고친다 | 후보당 1회. `evals/v2/evaluation.yaml` |
| 마스터가 REVISE | REVISE_MASTER로 P05에서 고친다. EXCLUDE면 바로 H01로 간다 | 처음 쓴 것까지 3회. 같은 파일 |
| H01에서 다시 생성 | 일반 세 편을 P04에서 새 버전으로 만든다 | 2회. `flow-nodes-state.md` |
| H02에서 영상만 다시 | 같은 선정으로 CHECK와 M01부터 다시 한다 | 콘티 수정과 합쳐 2회. `flow-nodes-state.md` |
| H02에서 콘티 수정 | 고른 콘티만 새 버전으로 만들어 평가하고 다시 선정한다 | 위와 같음. `schema.md` 3절 |

- P04와 P05는 to_revise가 있으면 그 키만 새 버전의 키로 바꾼 expected를 돌려준다. 키가 그대로면 E02가 멈춘다. E01은 results에 없는 키만 평가한다.
- 사람이 요청한 수정, 보류, 기술 재시도는 revision_counts와 master_revision_count에 넣지 않는다.
- 상한을 넘으면 폐기만 받는다. H02는 승인도 받는다.

### 뼈대와 달라진 점

- 제작 인계 검증을 `CHECK` 노드로 두고 결과를 production에 남긴다. 통과하지 못한 콘티는 관리자가 골라도 BLOCK이다.
- 관리자는 점수만 미달한 마스터 콘티를 고를 수 있다(`schema.md` 3절). 필수 조건, 사실, 공유에 문제가 있으면 폐기만 할 수 있다.
- H01과 H02의 응답 검증을 그래프 안에 두었다. 잘못된 응답은 answer_error에 이유를 남기고 다시 묻는다.
- 품질 검사를 통과하지 못한 영상은 승인할 수 없다.
- S02 뒤에 승인 해시를 다시 비교한다. 영상, 문구, 채널, 게시 시각이 바뀌었으면 H02로 돌아가고, 다시 승인하면 S01부터 돈다. S01과 S02는 이미 있는 외부 ID를 다시 써야 한다.
- B01이 buffer_post_id를 남기지 못하거나 B01·V01이 ManualRequiredError를 내면 publication을 UNKNOWN으로 두고 X01로 간다. 재개해도 다시 예약하지 않는다. X01이 미게시를 확인해 FAILED로 바꾸고 cleanup_verified를 참으로 둔 경우에만 정리한다.
- S01·S02·F01·C01이 ManualRequiredError를 내면 `CONFIRM`에서 멈춘다. 일반 재개로는 그 노드를 다시 부르지 않는다. 관리자가 됐다고 확인하면(done) 외부 ID를 받아 다음으로 가고, 안 됐다고 확인하면(not_done) 그 노드를 다시 부른다. S01은 저장된 파일의 해시가 승인한 영상과 같아야 한다. 응답의 sha256은 서버가 Drive 파일로 계산해 채운다.
- approval_digest, reviewer_id, reviewed_at은 H02 승인 한 건을 뜻하며 승인할 때만 채운다. 반려하면 셋을 함께 비운다. H01·H02·CONFIRM에서 받은 답은 모두 answers에 단계, 대상, 판정, 답한 사람, 시각, 근거와 함께 쌓는다.
- H02의 request_id는 승인 해시와 review_round를 합친 값이다. 답을 받을 때마다 회차가 올라 같은 게시 조건으로 돌아와도 이전 승인을 다시 쓸 수 없다.
- 콘티 수정으로 끝난 선정은 closed_selections에 남기고, 자동 선정이면 selected_by와 role을 비운다.
- 예약 유지(PENDING)는 `LATER`에서 멈춘다. 재개하면 V01이 다시 조회한다.

### 실행 상태

`run_status`가 `workflow_runs.status`에 넣을 값을 구한다. 이름은 `flow-nodes-state.md`의 Status를 따른다.

| 값 | 뜻 |
|---|---|
| DRAFT | TIL 정제부터 콘티 선정까지 진행 중 |
| PENDING_SELECT, PENDING_APPROVAL | H01 또는 H02의 답을 기다림 |
| RENDERING, PUBLISHING | 영상 제작 중, 승인 후 저장과 예약 진행 중 |
| SCHEDULED | 예약했고 다음 조회 시각을 기다림 |
| PUBLISHED | 게시와 기록을 마침 |
| HELD | 자료 보류, 근거 확인, 제작 차단으로 멈춤 |
| DISCARDED | 중복 입력, 미채택, 사람의 폐기로 끝남 |
| FAILED | 노드에서 오류가 나 멈춤. 원인을 고친 뒤 이어서 실행 |
| MANUAL_REQUIRED | 저장, 예약, 게시 결과를 모르거나 평가가 맞지 않아 사람이 확인해야 함 |
| COMPENSATED | 미게시를 확인하고 이번 실행의 자원을 정리함 |

### 연결 조건과 재개

- judge, can_override, can_produce는 밖에서 받는 함수다. 평가 저장소와 연결하는 방식은 미합의다. judge는 평가 ID와 대상 버전을 대조한 뒤 PASS, REVISE, EXCLUDE를 돌려주고 어긋나면 예외를 낸다. can_produce는 자동 선정과 H01 모두에서 위 제작 인계 검증과 콘티의 공유 판정을 확인한다.
- P02의 READY와 normalized_ref는 진입 전제다. P04·P05 호출 전 state-design.md의 승인 판본과 입력 대조를 완료한다.

- nodes는 노드 ID를 키로 받고 State에서 변경 필드만 반환하는 함수 사전이다. 노드별 입력과 출력은 state-design.md를 따른다. checkpointer는 [`src/adapters/checkpoint.py`](../../src/adapters/checkpoint.py)의 `open_run(run_id)`으로 연다. 표는 공식 PostgreSQL 체크포인터가 관리하며 배포할 때 `python -m adapters.checkpoint`를 한 번 실행해 만든다.
- 응답에는 요청에 담긴 request_id를 그대로 돌려보낸다. reviewer_id와 role은 화면이 보낸 값을 믿지 말고 서버가 로그인 정보로 채운다.
- H01은 선택 가능한 버전과 역할을 다시 확인한다. 마스터 미달 시 관리자만 허용한다. H02는 현재 영상·캡션·채널·예약안과 검토자를 대조한다. 반려 시 approval_digest를 빈 문자열로 초기화하고 반려 사유를 기록한다. B01도 예약 직전 승인 대상이 같은지 검증한다.
- 같은 thread_id로 아래처럼 재개한다. interrupt 이전 코드는 재실행될 수 있으므로 외부 쓰기를 두지 않는다. 중복 응답은 request_id로 차단한다. 같은 실행을 동시에 열면 `open_run`이 RetryableError로 막는다.

~~~python
config = {"configurable": {"thread_id": run_id}}
with open_run(run_id) as checkpointer:
    build_graph(..., checkpointer=checkpointer).invoke(initial_state, config)
# 검토 요청을 확인하고 인증된 응답을 받은 시점
with open_run(run_id) as checkpointer:
    build_graph(..., checkpointer=checkpointer).invoke(Command(resume=answer), config)
~~~

- V01은 예약 유지 중 다음 조회 시각까지 중단하고 스케줄러가 재개한다. 확인된 게시 또는 조회 한도 도달 후 반환한다. 미확인 예약을 B01로 되돌리지 않는다. X01은 미게시·활성 예약 부재·정리 권한을 모두 확인한 경우만 cleanup_verified를 참으로 설정한다.
- 입력 부재, 미채택, 폐기 시 END로 현재 실행을 마치고 사유를 보존한다. VERIFY_TIL과 CHECK_INPUT도 END로 마치되 next_action을 남긴다. CHECK_INPUT은 자료를 확인한 뒤 새 키를 담은 expected를 P04나 P05의 결과로 넣고(`update_state(..., as_node="P05")`) 이어서 실행하면 E01부터 다시 평가한다. VERIFY_TIL 뒤의 재개 지점은 미결정이다. 집계 예외는 실행을 중단해 조사하고 누락된 평가를 복구한 뒤 재개한다. 기술 재시도와 내용 수정은 별도 집계한다.
