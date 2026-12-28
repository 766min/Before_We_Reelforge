# Before We Reelforge | 실행 그래프와 복구

2026-12-24 · 파일럿 V1 · [통합 설계](project-architecture.md) · [상태 계약](state-design.md)

## 정상 경로와 사람의 결정

> **원문** · `v1-workflow.md` 1·2절 · `2026-12-24-meeting.md` 1·4절. 기존 팟캐스트 분기를 제외하고 마스터 미달 시 종료 경로를 관리자 선택으로 변경했다.

**확정** — 80점은 통과 하한에 포함한다. 기존 평가의 최종 PASS와 필수 조건 충족을 함께 확인한다. 자동 제작을 포함해 모든 영상은 H02에서 사람이 확인한다. **V1 유지** — 노드 번호와 Buffer 게시 경로. **제안** — 보류, 재검토, 오류 복구의 구체적인 연결 방식.

~~~mermaid
flowchart TD
  T[APScheduler] --> A01[실행 등록 A01]
  A01 -->|중복 또는 입력 없음| STOP[사유 기록 후 종료]
  A01 -->|새 실행| P01[주제별 통합 P01]
  P01 --> P02[근거 검수와 개선 P02]
  P02 -->|보류, 거절, 건너뜀| HOLD[보류 또는 종료]
  P02 -->|READY| ADOPT{채택 확인 ADOPT}
  ADOPT -->|채택 기록 저장됨| P04[세 화자 병렬 생성 P04]
  ADOPT -->|누락 의심, 불확실, 비교 결과 없음| H00[관리자의 TIL 확인 H00]
  ADOPT -->|공유 금지, 파일 변경| HOLD
  H00 -->|승인 · 반려| ADOPT
  ADOPT -->|반려 기록 저장됨| STOP
  P04 --> E01[후보별 독립 평가 E01]
  E01 --> E02{집계 E02}
  E02 -->|고칠 일반 콘티가 남음 · 1회| P04
  E02 -->|마스터 수정 · 3회까지 작성| P05
  E02 -->|일반 1편 통과| PICK[선택 버전 확정]
  E02 -->|일반 2편 이상 통과 · 최고점| PICK
  E02 -->|최고점 동점, 고친 콘티 탈락| H01[관리자가 한 편 선택 H01]
  E02 -->|고친 콘티 통과 · 점수 비교 없음| PICK
  E02 -->|고친 콘티 보류, 상한 넘은 재평가| WAIT[관리자의 답을 기다림 H01]
  WAIT -->|다른 통과작 선택| PICK
  WAIT -->|보류된 콘티 다시 평가| E01
  WAIT -->|폐기| STOP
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
| 95 / 84 / 62 | 없음 | 최고점인 첫 후보 자동 제작 → H02 |
| 80 / 80 / 79 | 없음 | 최고점이 같은 두 편 중에서만 관리자가 H01 선택 → 제작 → H02 |
| 관리자가 수정을 요청한 일반 콘티 통과 (예: 수정본 80 / 다른 통과작 95) | 없음 | 점수 순위를 비교하지 않고 수정본 제작(`HUMAN_CHOICE`, 수정을 요청한 관리자 기록) → H02 |
| 79 / 75 / 60 | 80 | 마스터 자동 제작 → H02 |
| 79 / 75 / 60 | 최종 79 | 관리자 H01 지정 → 현행 인계 조건 미충족으로 제작 차단 |
| 79 / 75 / 응답 없음 | 대기 | 집계 미완료. 미달로 간주하지 않음 |

### 보류·오류·근거 충돌 분기

팀이 새 정책을 확정하기 전까지 `evals/v2/workflow/selection.yaml`의 분기를 그대로 따른다. 아래 순서로 먼저 맞는 조건을 적용한다. #41에서는 행마다 테스트를 따로 둔다.

| 순서 | 일반 후보 판정 | v2 사례 | next_action과 경로 |
|---|---|---|---|
| 1 | 공통 근거 충돌이 하나라도 있음 | S08 | VERIFY_TIL. 다른 후보가 통과했어도 집계를 멈추고 TIL 근거를 확인 |
| 2 | 기술 실패 또는 수정 대기가 남음 | S05, S10 | FINISH_ORDINARY. 예시 코드는 예외로 중단하고 남은 평가를 끝낸 뒤 다시 집계 |
| 3 | 전부 HOLD. 관리자가 고치게 한 콘티의 보류와, 상한을 넘어 관리자에게 물은 뒤의 보류는 아래 "답을 기다리는 경우"를 따름 | S07 | CHECK_INPUT. 마스터를 만들지 않고 입력 자료를 확인 |
| 4 | 일부 HOLD, 나머지 중 한 편 통과 | S09 | PRODUCTION_CHECK. 통과작을 자동 선정 |
| 5 | 일부 HOLD, 나머지 전부 미달 | S06 | NEW_MASTER. P05로 진행 |

마스터 한 편이 HOLD이면 3번과 같이 자료를 확인한다. 최종 미달로 세거나 H01로 보내지 않는다. 관리자가 고치게 한 마스터이거나 상한을 넘어 관리자에게 물은 뒤이면 아래처럼 H01에서 기다린다.

### 답을 기다리는 경우

**12/25 팀 합의** — 아래 두 경우에는 다른 콘티를 자동으로 고르거나 고치지 않고 마스터도 부르지 않는다. H01에서 관리자의 답을 기다린다. 두 경우가 아니면 처음 만든 콘티의 보류는 기다리지 않고 위 표를 따른다.

| next_action | 상황 | 관리자가 할 수 있는 일 |
|---|---|---|
| OVER_LIMIT | 유효 평가 상한을 넘은 재평가가 제작 전에 들어옴 | 최신 평가가 통과인 콘티 선택, 폐기. 통과작이 없으면 폐기만. 고른 뒤 제작 전에 재평가가 또 오면 상한 안이거나 후보가 모두 보류돼도 다시 묻는다 |
| EDIT_ON_HOLD | 관리자가 고치게 한 콘티의 최신 평가가 HOLD | 자료를 채운 뒤 다시 평가(reevaluate), 통과한 다른 콘티 선택, 폐기. 다시 보류되면 또 기다린다. 다시 채점하면 유효 평가 상한을 넘는 경우에는 다시 평가할 수 없다 |

- 1번과 2번은 먼저 적용한다. 두 경우가 겹치면 EDIT_ON_HOLD로 묻는다.
- H01 요청의 reason에 next_action을, held_id에 보류된 콘티의 키를 담는다. 다시 평가할 수 없으면 held_id가 비어 있고 reevaluate를 받지 않는다.
- 관리자가 고친 새 버전의 첫 점수는 상한에 세지 않으므로, 앞서 2회를 다 썼어도 그 버전이 처음부터 보류됐으면 다시 평가할 수 있다. 그 버전을 이미 채점해 상한을 다 쓴 뒤 보류됐으면 막는다.
- reevaluate를 받으면 같은 버전에 이전 평가와 겹치지 않는 새 평가 키를 주고 E01부터 다시 돈다. P04는 부르지 않는다. 통과하거나 떨어지면 콘티 수정의 기존 규칙을 따른다.
- 자료를 채우는 일은 그래프 밖에서 한다. 다시 평가하기 전에 자료가 바뀌었는지는 확인하지 않는다.

## 예외 처리와 재시작 제안

> **원문** · `v1-workflow.md` 2절 B01·V01·F01·C01·X01 · `flow-nodes-state.md` (팀 초안 v16, 커밋 `53a081b`) 「지킬 것」 · `2026-12-24-meeting.md` 4절 · `2026-12-23-integration-wbs.md` 2절. 반려 후 재개 지점은 제안이다.

| 상황 | 처리와 재개 지점 |
|---|---|
| TIL 한 건 또는 근거 부족 | P02에서 원문 안에서 한 번 개선한다. 여전히 근거가 없으면 채택하지 않는다. |
| TIL 채택 확인 중 오류 | 원인을 고친 뒤 이어서 실행하면 ADOPT부터 다시 돈다. 관리자에게 다시 묻지 않고, 같은 승인은 같은 채택 ID와 시각으로 기록한다. |
| 후보 수정 | 해당 P04 결과만 새 버전으로 만들고 E01 재평가 후 E02에서 최신 결과를 합친다. 횟수는 아래 평가·수정 상한을 따른다. |
| 영상 반려 | 영상만 수정하면 해당 제작 단계부터, 대본을 바꾸면 평가부터 다시 거친다. 기존 H02 승인을 승계하지 않는다. |
| 예약 응답 유실 | 외부 ID와 채널을 조회한다. 예약 존재 여부가 불명확하면 X01에서 확인하고 자동 재예약하지 않는다. |
| 게시 전 중단 | 미게시와 활성 예약 부재가 모두 확인된 경우에만 C01에서 이번 실행의 생성 자원을 역순 정리한다. 원문과 기존 자원은 보존한다. |
| 게시 후 기록·공지 실패 | F01에서 실패한 기록 또는 공지만 복구한다. 게시물을 지우거나 재게시하지 않는다. 링크 미수신 시 조회 후 공지한다. |

**현행 평가·수정 상한** — `evals/v2/evaluation.yaml`과 #18을 기준으로 일반 후보는 수정 1회와 유효 평가 최대 2회, 마스터는 유효 평가 최대 3회다. HOLD와 기술 재시도는 횟수에서 제외한다. 후보당 E01을 한 번만 실행하던 이전 V1 규칙은 과거 계약이며 적용하지 않는다. 팀이 정책을 바꾸기로 합의하면 관련 문서와 fixture 버전을 함께 갱신한다.

**미결정** — 관리자의 마스터 재작성 범위, 조회 간격과 중단 한도는 확정 전이다.

## 평가와 제작 인계의 경계

`src/reelforge/evaluation/scoring.py`의 기존 판정을 사용한다. 80점이어도 필수 게이트 NO는 REVISE, UNKNOWN은 HOLD가 될 수 있다. 평가 미완료나 수정 대기를 최종 미달로 세지 않는다.

`evals/v2/VALIDATION.md`의 제작 인계 검증은 선정 상태, 대상과 평가의 식별값 일치(til_version 포함), 작성자와 평가자 분리, PASS, 정수 점수 범위와 mandatory_pass를 확인한다. `evals/v2/workflow/handoff.yaml` H12는 80점 PASS여도 필수 조건 미충족이면 BLOCK이다.

**미합의** — 마스터 미달 후 관리자 지정과 제작 허용의 관계는 미결정이다. 기존 인계 검증을 통과하지 못하면 M01로 진행하지 않는다.

## graph.py

코드는 [`src/reelforge/graph.py`](../../src/reelforge/graph.py), 경로별 테스트는 [`tests/test_graph.py`](../../tests/test_graph.py)에 있다. START는 회차별 진입점이다. P04 내부에서 화자별 생성을 병렬 처리하고 E01 내부에서 후보별 평가를 병렬 실행한다. E02는 해당 회차가 끝나면 한 번 호출한다.

### TIL 채택과 관리자 확인

P02의 READY는 자료 판정이고 채택이 아니다. P04로 가기 직전에 ADOPT가 아래 순서로 확인한다. 결과는 til_adoption에 따로 남긴다.

1. P02가 남긴 til_sha256이 없거나 소문자 16진수 64자가 아니면 아무 함수도 부르지 않고 막는다.
2. `check_adoption`이 가장 최근 평가, 공유 여부, 파일 해시, 원문 비교를 읽어 판단하고, 읽은 근거의 해시(basis_sha256)를 함께 돌려준다. 저장은 하지 않는다.
3. 그래프가 그 결과를 P02의 해시, 관리자에게 보여 준 평가 ID와 근거 해시와 대조한다.
4. 그래도 ADOPTED일 때만 `save_adoption`에 대조를 마친 대상을 넘겨 채택 기록을 저장한다. 저장이 끝나야 P04로 간다.

| til_adoption | 상황 | 경로와 run_status |
|---|---|---|
| ADOPTED | 필수 검사와 비교를 모두 통과했거나 관리자가 승인했고, 채택 기록을 저장함 | P04로 간다 |
| ASK | 누락 의심, 비교 불확실, 비교 결과 없음. 관리자에게 물은 뒤 다시 평가됐거나 근거가 바뀜 | H00에서 기다린다. HELD |
| BLOCK | 공유 금지 등 관리자도 승인할 수 없는 조건. 파일 해시가 P02가 남긴 값과 다름. 평가 ID, 파일 해시, 근거 해시가 없거나 해시 형식이 다름 | END. HELD |
| REJECTED | 관리자가 반려했고, 반려 기록을 저장함 | END. DISCARDED. V1은 다시 정제하지 않는다 |

- H00은 관리자의 approve와 reject만 받는다. reject에는 이유가 필요하다. H00은 외부에 아무것도 쓰지 않는다.
- 승인해도 바로 P04로 가지 않고 ADOPT에서 처음부터 다시 확인한다. 그사이 공유가 금지됐거나 파일이 바뀌었으면 막는다. 다시 평가됐거나 근거가 바뀌었으면 결과가 통과여도 새 요청으로 다시 묻는다.
- 반려해도 바로 끝내지 않고 ADOPT가 `save_adoption`으로 반려를 저장한 뒤 끝낸다. 사유, 답한 사람, 시각은 answers의 값이고 근거 해시는 채택 ID에 들어 있다. 저장하지 못하면 FAILED로 멈추고, 이어서 실행하면 같은 기록 한 건만 남는다. 그사이 근거가 바뀌었거나 읽을 수 없어도 다시 묻지 않는다. 물을 때 til_basis에 남긴 원문과 비교 기록의 참조로 저장한다.
- request_id는 실행 ID, 문서 ID와 버전, 평가 ID, 파일 해시, 근거 해시, review_round를 합친 값이다. 늦게 온 답, 두 번 보낸 답, 이전 평가나 근거를 보고 한 답은 받지 않는다.
- 관리자의 답은 answers에 남는다. `save_adoption`은 그 답의 target을 채택 ID로, answered_at을 결정 시각으로 쓴다. 기록한 직후 오류가 나 다시 불려도 같은 기록이 된다.
- `save_adoption`은 저장하기 직전에 근거를 다시 읽는다. 지금 조건을 통과하는지뿐 아니라 평가 ID, 파일 해시, 근거 해시가 확인했던 값과 같은지도 대조한다. 하나라도 다르면 저장하지 않고 RetryableError를 낸다. 실행 상태는 FAILED이고, 이어서 실행하면 ADOPT의 확인부터 다시 돌아 바뀐 내용으로 판단한다.
- 채택 결정 테이블은 [SQL 파일](../../src/adapters/migrations/0005_til_adoptions.sql)로 만들고, 저장·조회는 [채택 기록 코드](../../src/adapters/adoptions.py)가 맡는다. `check_adoption`과 `save_adoption`은 [채택 노드](../../src/reelforge/adoption_node.py)의 `check`와 `save`다. 근거를 읽는 `read`는 [근거 조회 코드](../../src/reelforge/adoption_evidence.py)이고, [조립 코드](../../src/reelforge/pipeline.py)가 A01·P01·P02와 함께 그래프에 잇는다. P04부터는 아직 잇지 않아 채택한 뒤 멈춘다. TIL 평가는 [평가 기록 코드](../../src/adapters/til_evaluations.py)로 저장하고 읽는다. 원문 비교([#99](https://github.com/766min/Before_We_Reelforge/issues/99)) 기록을 저장하는 테이블이 아직 없어 비교 결과는 언제나 없음으로 읽는다. 비교 기록이 없으면 언제나 관리자에게 묻는다.

**basis_sha256에 넣는 값** — 확인할 때 읽은 근거가 그대로인지 가리는 값이다. `check_adoption`과 `save_adoption`이 같은 방법으로 계산한다. 이름은 `OriginalComparison`과 `schema.md`를 따른다.

| 키 | 값 |
|---|---|
| comparison | 원문 비교 기록의 comparison_id, rule_version, comparison_passed, document_id, version, sha256, sources(upload_id, file_number, sha256). 기록이 없으면 null |
| first | 최초 정제본의 document_id, version, sha256 |
| sources | 모든 원문의 upload_id, file_number, sha256, sharing, sharing_decided_at |
| previous_evaluation_id | 이전 판이 있으면 공유 판정을 확인한 그 판의 가장 최근 평가 ID. 없으면 null |

- 두 sources는 각각 upload_id와 file_number 순으로 정렬한다. 시각은 UTC로 맞춘다. 키를 이름순으로 정렬하고 공백을 뺀 UTF-8 JSON의 SHA-256을 소문자 16진수로 쓴다. 읽은 순서가 달라도 값이 같다.
- 값이 없으면 키를 빼지 않고 null을 넣는다. 원문, 비교 내용, 사람 이름은 넣지 않는다.
- 관리자의 승인과 반려는 넣지 않는다. 넣으면 승인할 때마다 값이 바뀌어 계속 다시 묻는다.
- 이 TIL의 평가 ID와 파일 해시는 따로 대조하므로 넣지 않는다.

**실제 저장소를 연결할 때의 조건** — 기본 항목은 `schema.md`의 "TIL 채택 결정"과 `TilAdoption`([`adoption.py`](../../src/reelforge/contracts/adoption.py))에 이미 있다. [PR #81](https://github.com/766min/Before_We_Reelforge/pull/81)에 따라 `TilAdoption.matches()`는 평가 원장의 `evaluated_sha256`, 채택 기록의 `sha256`, 현재 파일의 `sha256` 3자를 모두 대조하고 `OriginalComparison`이 최초 정제본·원문과 일치하는지 확인한다. 여러 원문을 합쳐 정제할 때는 `RefinementBatch`([`preflight.py`](../../src/reelforge/contracts/preflight.py))로 실제 입력 원문과 `TransmissionCheck`가 1:1로 일치하고 전원 `ALLOWED`인지 전송 직전에 확인한다. 연결하는 작업에서 아래를 갖추고 시험한다.

- `adoption_id`는 중복될 수 없다. 시스템 채택에만 (`run_id`, `document_id`, `version`, `evaluation_id`)의 조건부 고유 제약을 둔다.
- 관리자의 승인과 반려 이력을 모두 보존한다. 반려는 answers뿐 아니라 테이블에도 저장하고, 다음 실행은 이전 반려가 있으면 자동 채택하지 않고 관리자에게 묻는다.
- 다시 실행했을 때 기록이 이미 있으면 원문, 해시, 비교 근거를 대조한다. 같으면 그대로 쓰고 다르면 멈춘다.
- 근거 해시(basis_sha256)는 자동 채택과 관리자의 승인·반려 모두 필수이고 `adoption_id`에 넣어 저장한다. ID를 만들고 근거 해시를 꺼내는 일은 [채택 ID 코드](../../src/reelforge/adoption_ids.py)가 맡고, H00과 채택 기록이 함께 쓴다. ID가 아래 형식이 아니거나 기록의 값과 다르면 저장하지 않고, 이미 저장된 행이면 조회를 FatalError로 멈춘다. 건너뛰면 반려를 놓칠 수 있다.
  - 자동 채택: `실행 ID:문서 ID:버전:평가 ID:파일 해시:근거 해시`. `system_id`로 만든다. 근거만 바뀐 재시도는 ID가 달라 거절하고 기존 기록은 그대로 둔다.
  - 관리자 결정: H00의 request_id인 `실행 ID:H00:문서 ID@버전:평가 ID:파일 해시:근거 해시:review_round`. 근거가 바뀌어 다시 물은 결정은 새 기록으로 쌓는다.
  - 각 값에 든 `%`는 `%25`, `:`은 `%3A`로 바꾼 뒤 합친다. 서로 다른 결정의 ID가 같아지지 않는다.
- 자동 채택을 저장한 뒤 같은 실행에서 다시 평가했거나 근거가 바뀌면 필수 검사가 유효할 때는 새 ASK, 공유 금지나 파일·평가 불일치면 BLOCK이다. 기존 기록은 덮어쓰지 않는다. 승인하거나 자동으로 채택한 뒤 같은 판본에 다른 결정이 저장돼도 새 ASK다. 이 판단은 [채택 노드](../../src/reelforge/adoption_node.py)가 한다.
- 채택 기록 코드의 `save`는 그 판본의 최신 결정을 돌려준다. 그 뒤의 반려나 다른 실행, 다른 평가의 승인이 돌아올 수 있으므로 APPROVED만 보고 P04로 보내지 않는다. `save_adoption`은 평가, 파일, 비교 기록을 새로 읽어 `matches()`로 같은 실행과 최신 평가인지 확인한다. `matches()`는 근거 해시를 보지 않으므로, basis_sha256을 새로 계산해 `basis_of`로 꺼낸 값과 같은지도 대조한다. 하나라도 다르면 정상으로 끝내지 않는다.
- 같은 판본의 결정 시각이 같으면 반려를 최신으로 본다(성수 확인). 결정 시각은 화면이나 요청에서 받지 않고 서버가 정한다. 관리자의 answered_at은 이미 그렇게 하고 있고, 자동 채택도 `save_adoption`이 서버 시각을 넣는다.
- 원문과 최초 정제본의 비교를 연결한다.
- 최초본이 아니면 이전 판과 비교한 기록의 두 평가 ID가 이 판과 이전 판의 가장 최근 평가와 같아야 한다. 비교한 뒤 어느 쪽이든 다시 평가했으면 BLOCK이다.
- 위 basis_sha256을 한 함수로 만들어 확인과 저장이 함께 쓰고, 순서만 다른 근거의 값이 같은지 시험한다.
- 마지막으로 다시 읽은 뒤 저장할 때까지 근거가 바뀌지 않게 할 수 있는지 따로 확인한다. PostgreSQL 기록은 한 트랜잭션에서 다룰 수 있지만 Drive 파일 같은 외부 상태는 DB 트랜잭션이 고정하지 못한다.
- P04나 P05를 다시 부를 때도 최신 공유 여부와 채택한 판본을 다시 확인한다. 지금 ADOPT는 처음 P04로 갈 때만 확인한다.

### 다시 만드는 경로

| 상황 | 경로 | 상한과 근거 |
|---|---|---|
| 일반 콘티가 REVISE | 다른 후보가 통과했어도 FINISH_ORDINARY로 P04에서 그 콘티만 고친다 | 후보당 1회. `evals/v2/evaluation.yaml` |
| 마스터가 REVISE | REVISE_MASTER로 P05에서 고친다. EXCLUDE면 바로 H01로 간다 | 처음 쓴 것까지 3회. 같은 파일 |
| H01에서 다시 생성 | 일반 세 편을 P04에서 새 버전으로 만든다. 앞서 콘티를 수정한 적이 있어도 최고점을 자동 선정한다 | 2회. `flow-nodes-state.md` |
| 고른 뒤 제작 전에 재평가됨 | CHECK에서 새 평가로 바꾸고 E02에서 다시 고른다. 이전 평가는 results에, 끝난 선정은 closed_selections에 남긴다. 재평가도 유효 평가 횟수에 넣어, 상한을 다 썼으면 자동으로 고치지 않고 다른 통과작이나 마스터로 넘어간다. 마스터면 H01로 간다. 상한을 넘은 유효 평가가 들어오면 새 평가로 바꾸고 H01에서 관리자에게 다시 묻는다(12/25 팀 합의). 후보나 평가 ID가 맞지 않는 기록이면 선정을 바꾸지 않고 멈춘다. 영상만 다시 만들 때는 이미 제작을 시작한 선정을 그대로 쓴다 | 일반 2회, 마스터 3회. `schema.md` 3절, `evals/v2/evaluation.yaml` |
| H02에서 영상만 다시 | 같은 선정으로 CHECK와 M01부터 다시 한다 | 콘티 수정과 합쳐 2회. `flow-nodes-state.md` |
| H02에서 콘티 수정 | 고른 콘티만 새 버전으로 만들어 평가하고 다시 선정한다. 고친 콘티가 통과하면 다른 콘티의 점수가 같거나 더 높아도 그대로 제작한다(12/25 팀 합의). 통과작이 더 있으면 수정을 요청한 관리자의 선택(HUMAN_CHOICE)으로 기록한다. 고친 일반 콘티가 최종 탈락하면 통과한 다른 콘티를 모두 보여 주며 H01에서 다시 묻고, 통과작이 없으면 마스터가 새로 쓴다. 고친 콘티가 보류되면 H01에서 기다린다(12/25 팀 합의). 이전 영상 재검수와 마스터 직접 요청은 V1에 넣지 않는다 | 위와 같음. `schema.md` 3절 |

- P04와 P05는 to_revise가 있으면 그 키만 새 버전의 키로 바꾼 expected를 돌려준다. 키가 그대로면 E02가 멈춘다. E01은 results에 없는 키만 평가한다.
- 사람이 요청한 수정, 보류, 기술 재시도는 revision_counts와 master_revision_count에 넣지 않는다.
- 관리자가 콘티 수정을 요청해도 앞서 쓴 평가와 수정 횟수를 0으로 되돌리지 않는다(12/25 팀 합의).
- 한 번 실행하거나 재개할 때 노드를 100번까지만 돈다. 보류는 상한에 세지 않으므로, 재평가 조회가 보류 기록을 끝없이 새로 돌려주면 제작하지 않고 GraphRecursionError로 멈춘다.
- 상한을 넘으면 폐기만 받는다. H02는 승인도 받는다.

### 뼈대와 달라진 점

- 제작 인계 검증을 `CHECK` 노드로 두고 결과를 production에 남긴다. 통과하지 못한 콘티는 관리자가 골라도 BLOCK이다.
- 관리자는 점수만 미달한 마스터 콘티를 고를 수 있다(`schema.md` 3절). 필수 조건, 사실, 공유에 문제가 있으면 폐기만 할 수 있다.
- H01과 H02의 응답 검증을 그래프 안에 두었다. 잘못된 응답은 answer_error에 이유를 남기고 다시 묻는다.
- 품질 검사를 통과하지 못한 영상은 승인할 수 없다.
- S02 뒤에 승인 해시를 다시 비교한다. 영상, 문구, 채널, 게시 시각이 바뀌었으면 H02로 돌아가고, 다시 승인하면 S01부터 돈다. S01과 S02는 영상 버전과 해시가 저장할 때와 같을 때만 기존 외부 ID를 다시 쓴다. 게시 시각만 바뀌었으면 파일과 카드를 새로 만들지 않고 카드의 예약 정보를 갱신한다.
- H02에서 영상만 다시 또는 콘티 수정을 고르면 drive_file_id와 notion_id를 비운다. 이전 파일과 카드를 지운다는 뜻은 아니다. 이전 것의 버전과 상태는 `external_resources`에 남기고, 발행에는 마지막으로 승인한 버전만 연결한다. 이 기록은 실제 S01·S02를 연결할 때 구현한다.
- B01이 buffer_post_id를 남기지 못하거나 B01·V01이 ManualRequiredError를 내면 publication을 UNKNOWN으로 두고 X01로 간다. 재개해도 다시 예약하지 않는다. X01이 미게시를 확인해 FAILED로 바꾸고 cleanup_verified를 참으로 둔 경우에만 정리한다.
- S01·S02·F01·C01이 ManualRequiredError를 내면 `CONFIRM`에서 멈춘다. 일반 재개로는 그 노드를 다시 부르지 않는다. 관리자가 됐다고 확인하면(done) 외부 ID를 받아 다음으로 가고, 안 됐다고 확인하면(not_done) 그 노드를 다시 부른다. S01은 저장된 파일의 해시가 승인한 영상과 같아야 한다. 응답의 sha256은 서버가 Drive 파일로 계산해 채운다.
- approval_digest, reviewer_id, reviewed_at은 H02 승인 한 건을 뜻하며 승인할 때만 채운다. 반려하면 셋을 함께 비운다. H00·H01·H02·CONFIRM에서 받은 답은 모두 answers에 단계, 대상, 판정, 답한 사람, 시각, 근거와 함께 쌓는다.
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
| HELD | 관리자의 TIL 확인(H00)을 기다림. 자료 보류, 근거 확인, TIL 채택 차단, 제작 차단으로 멈춤 |
| DISCARDED | 중복 입력, 미채택, 사람의 폐기나 TIL 반려로 끝남 |
| FAILED | 노드에서 오류가 나 멈춤. 원인을 고친 뒤 이어서 실행 |
| MANUAL_REQUIRED | 저장, 예약, 게시 결과를 모르거나 평가가 맞지 않아 사람이 확인해야 함 |
| COMPENSATED | 미게시를 확인하고 이번 실행의 자원을 정리함 |

### 연결 조건과 재개

- judge, can_override, can_produce, reevaluated, check_adoption, save_adoption은 밖에서 받는 함수다. 콘티 평가를 저장하고 찾는 코드는 [`src/adapters/storyboards.py`](../../src/adapters/storyboards.py)에 있지만 그래프와 연결하는 방식은 미합의다. judge는 평가 ID와 대상 버전을 대조한 뒤 PASS, REVISE, EXCLUDE를 돌려주고 어긋나면 예외를 낸다. can_produce는 자동 선정과 H01 모두에서 위 제작 인계 검증과 콘티의 공유 판정을 확인한다. 단계 간 공통 계약(`SourceRef`, `DocumentRef`, `StoredTil`, `SelectionRecord`, `VideoRef`, `PublicationRequest`, `Approval`, `PublicationState`, `TransmissionCheck`, `RefinementBatch`, `TilAdoption`)은 `src/reelforge/contracts/`에 있다.
- TIL은 문제가 있을 때만 관리자가 확인하기로 합의했다(12/25 팀 합의). 설계상 원문과 첫 정제본의 비교를 포함한 자동 검사를 모두 통과하면 사람을 기다리지 않고 P04로 간다. 다만 원문·최초 정제본 자동 비교([#99](https://github.com/766min/Before_We_Reelforge/issues/99))는 아직 구현되지 않아, 비교 기록이 없는 현재는 정상 TIL도 `H00`에서 관리자를 기다린다. 공유 금지와 파일 변경은 관리자도 승인할 수 없다.
- 자동 검사 결과와 채택 결정은 따로 남긴다. 자동으로 통과해도 시스템이 채택했다는 기록이 있어야 P04로 간다. 기록 형식은 `schema.md`의 "TIL 채택 결정"을 따른다. 시스템 채택과 관리자 결정이 같은 형식을 쓴다.
- 실제 `check_adoption`과 `save_adoption`을 연결할 때 세 경우를 다시 시험한다. 정상인 최초 정제본은 사람을 기다리지 않고 채택 기록을 남긴 뒤 P04로 간다. 원문의 사실이 빠진 최초 정제본은 관리자를 기다린다. 공유 금지이거나 해시가 다른 판본은 관리자가 승인해도 P04로 가지 않는다.
- P02가 READY가 아니면 지금처럼 END로 마친다. 자료 부족(HOLD)은 관리자 확인 대상이 아니다.
- P02의 READY, normalized_ref, til_sha256은 ADOPT의 진입 전제다. P04·P05 호출 전 state-design.md의 승인 판본과 입력 대조를 완료한다.
- 자동 탐지 연결은 [`topic_discovery.py`](../../src/reelforge/topic_discovery.py)가 맡는다. `learning_topic_changes`에서 `completed_change_id` 이후 변경된 질문만 골라 원문별 최신 판본 중 삭제·공유 금지·저장 실패/대기·Drive ID 누락을 뺀 유효 원문으로 `TopicBatch`를 만들고, 빈 주제는 배치를 생략하며 조회 오류는 그대로 전파한다. `build_discovery_schedule`은 `TilBatchRunner.discover`와 `ScanSchedule`을 잇고 `til_build`로 `A01`·`P01`을 유지해 재정제 시 `B01` 전에 멈추며, `is_batch_started`로 중복 실행을 막고 종료 상태(`PUBLISHED`, `DISCARDED`, `COMPENSATED`)에서만 `completed_change_id`를 단조 증가시킨다.

- nodes는 노드 ID를 키로 받고 State에서 변경 필드만 반환하는 함수 사전이다. 노드별 입력과 출력은 state-design.md를 따른다. checkpointer는 [`src/adapters/checkpoint.py`](../../src/adapters/checkpoint.py)의 `open_run(run_id)`으로 연다. 표는 공식 PostgreSQL 체크포인터가 관리하며 배포할 때 `python -m adapters.migrate`를 한 번 실행해 만든다.
- 응답에는 요청에 담긴 request_id를 그대로 돌려보낸다. reviewer_id와 role은 화면이 보낸 값을 믿지 말고 서버가 로그인 정보로 채운다. 채우는 방법은 [로그인 문서](../login.md#다른-api에-붙이기)에 있다.
- 관리자가 고치게 한 콘티의 영상이면 H02 요청의 score_change에 수정 전후 점수를 before와 after로 담는다. 그 밖에는 None이다.
- H01은 선택 가능한 버전과 역할을 다시 확인한다. 선택, 다시 생성, 다시 평가, 폐기 모두 관리자만 받는다. H02는 현재 영상·캡션·채널·예약안과 검토자를 대조한다. 승인은 팀원과 관리자에게, 영상 다시 만들기·콘티 수정·폐기는 관리자에게만 받는다. 승인할 때 publish_at을 함께 보내면 그 시각으로 승인한다. 시간대가 있는 미래 시각만 받고 UTC 초 단위로 저장한다. S01·S02를 저장하는 동안 그 시각이 지나면 예약하지 않고 H02로 돌아가 새 시각을 받는다. 이때 publish_at_passed가 참이다. 반려 시 approval_digest를 빈 문자열로 초기화하고 반려 사유를 기록한다. B01도 예약 직전 승인 대상이 같은지 검증한다.
- 같은 thread_id로 아래처럼 재개한다. interrupt 이전 코드는 재실행될 수 있으므로 외부 쓰기를 두지 않는다. 중복 응답은 request_id로 차단한다. 실행은 [`src/reelforge/runs.py`](../../src/reelforge/runs.py)로만 시작하고 재개한다. 같은 실행을 동시에 열면 RetryableError, 없는 실행이나 지금 기다리는 요청이 아닌 답은 FatalError로 막는다. 노드가 끝날 때마다 DB에 저장한 뒤 다음 노드를 시작한다.

~~~python
def build(checkpointer):
    return build_graph(..., checkpointer=checkpointer)


notifier = SlackNotifier()  # 멈추면 사람이 봐야 할 일을 Slack으로 알린다
start(first_input, build, notifier)
# 검토 요청을 확인하고 인증된 응답을 받은 시점
answer(run_id, reply, build, notifier)
# 프로그램이 꺼졌거나 다시 시도할 오류로 멈췄을 때, 게시를 다시 확인할 시각이 됐을 때
proceed(run_id, build, notifier)
~~~

- `proceed`는 멈춘 노드를 처음부터 다시 돌린다. 외부에 쓰던 중에 꺼졌을 수 있으므로 S01·S02·B01은 `external_resources` 기록으로 중복을 막아야 한다. 오류 없이 꺼졌거나 RetryableError로 멈춘 실행만 이어 간다. ManualRequiredError면 사람이 확인하고, FatalError와 알 수 없는 오류면 원인을 고칠 때까지 다시 돌리지 않는다. 원인을 고친 뒤 다시 여는 기능은 아직 없다. `build`는 저장된 `config_rev`의 설정으로 그래프를 만들어야 한다. 조립 코드가 그래프에 적은 버전을 `start`, `answer`, `proceed`가 그래프를 돌리기 전에 저장된 값과 대조하고, 다르면 FatalError로 막는다. 기다리던 요청과 저장된 답은 그대로 남아 맞는 설정으로 이어 갈 수 있다.

- V01은 예약 유지 중 다음 조회 시각까지 중단하고 스케줄러가 재개한다. 확인된 게시 또는 조회 한도 도달 후 반환한다. 미확인 예약을 B01로 되돌리지 않는다. X01은 미게시·활성 예약 부재·정리 권한을 모두 확인한 경우만 cleanup_verified를 참으로 설정한다.
- 입력 부재, 미채택, 폐기 시 END로 현재 실행을 마치고 사유를 보존한다. VERIFY_TIL과 CHECK_INPUT도 END로 마치되 next_action을 남긴다. CHECK_INPUT은 자료를 확인한 뒤 새 키를 담은 expected를 P04나 P05의 결과로 넣고(`update_state(..., as_node="P05")`) 이어서 실행하면 E01부터 다시 평가한다. VERIFY_TIL 뒤의 재개 지점은 미결정이다. 집계 예외는 실행을 중단해 조사하고 누락된 평가를 복구한 뒤 재개한다. 기술 재시도와 내용 수정은 별도 집계한다.
