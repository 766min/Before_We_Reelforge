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
  E02 -->|일반 1편 통과| PICK[선택 버전 확정]
  E02 -->|일반 2편 이상 통과| H01[사람이 한 편 선택 H01]
  E02 -->|일반 0편 통과| P05[마스터 신규 작성 P05]
  P05 --> E01
  E02 -->|공통 근거 충돌| VERIFY[TIL 근거 확인 VERIFY_TIL]
  E02 -->|평가 대상 전부 보류| INPUT[입력 확인 CHECK_INPUT]
  E02 -->|마스터 통과| PICK
  E02 -->|마스터 최종 미달| ADMIN[관리자 지정 H01]
  H01 --> PICK
  ADMIN --> BLOCK[미달작 제작 허용 미합의]
  PICK --> CHECK{제작 인계 검증}
  CHECK -->|BLOCK| STOP
  CHECK -->|PRODUCE| M01[음성 M01] --> M02[시각 자료 M02] --> M03[렌더링 M03]
  M03 --> H02{사람의 영상 확인 H02}
  H02 -->|반려| WAIT[예약 차단 · 수정 범위 확인]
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

**미결정** — 위 상한과 HOLD 분기의 변경 여부, 복수 통과 선택자, 관리자 선택 대상 범위, 조회 간격과 중단 한도는 확정 전이다.

## 평가와 제작 인계의 경계

`src/reelforge/evaluation/scoring.py`의 기존 판정을 사용한다. 80점이어도 필수 게이트 NO는 REVISE, UNKNOWN은 HOLD가 될 수 있다. 평가 미완료나 수정 대기를 최종 미달로 세지 않는다.

`evals/v2/VALIDATION.md`의 제작 인계 검증은 선정 상태, 대상과 평가의 식별값 일치(til_version 포함), 작성자와 평가자 분리, PASS, 정수 점수 범위와 mandatory_pass를 확인한다. `evals/v2/workflow/handoff.yaml` H12는 80점 PASS여도 필수 조건 미충족이면 BLOCK이다.

**미합의** — 마스터 미달 후 관리자 지정과 제작 허용의 관계는 미결정이다. 기존 인계 검증을 통과하지 못하면 M01로 진행하지 않는다.

## graph.py 뼈대 제안

START는 회차별 진입점이다. P04 내부에서 화자별 생성을 병렬 처리하고 E01 내부에서 후보별 평가를 병렬 실행한다. E02는 해당 회차가 끝나면 한 번 호출한다. 아래 예시는 현행 상한 안에서 수정과 재평가를 마친 각 단계의 최종 평가만 집계한다. 수정 루프는 생략했다.

~~~python
from langgraph.graph import START, END, StateGraph
from langgraph.types import Command, interrupt
from .state import State


def aggregate(s: State, final_pass):
    keys = s["expected"]
    rows = s.get("results", {})
    count = {"GENERAL": 3, "MASTER": 1}[s["phase"]]
    if len(keys) != count or len(set(keys)) != count:
        raise ValueError("집계 대상 확인 필요")
    verdicts = [rows[key]["verdict"] if key in rows else None for key in keys]
    if "VERIFY_TIL" in verdicts:
        return {"eligible_ids": [], "next_action": "VERIFY_TIL"}
    if None in verdicts or "ERROR" in verdicts:
        raise ValueError("미완료 평가")
    passed = []
    for key in keys:
        row = rows[key]
        if row["verdict"] == "HOLD":
            continue
        score = row["score"]
        if type(score) is not int or not 0 <= score <= 100:
            raise ValueError("점수 확인 필요")
        passed_check = final_pass(s, key, row)
        if type(passed_check) is not bool:
            raise ValueError("최종 평가 확인 필요")
        if passed_check and score >= 80:
            passed.append(key)
    if set(verdicts) == {"HOLD"}:
        return {"eligible_ids": [], "next_action": "CHECK_INPUT"}
    if len(passed) == 1:
        return {
            "eligible_ids": passed,
            "next_action": "PRODUCTION_CHECK",
            "selected_id": passed[0],
            "selection_reason": "AUTO",
        }
    if passed:
        action = "HUMAN_SELECT"
    else:
        action = "NEW_MASTER" if s["phase"] == "GENERAL" else "HUMAN_REVIEW_REQUIRED"
    return {"eligible_ids": passed, "next_action": action}


def route(s: State):
    return {
        "PRODUCTION_CHECK": "handoff",
        "HUMAN_SELECT": "H01",
        "HUMAN_REVIEW_REQUIRED": "H01",
        "NEW_MASTER": "P05",
        "CHECK_INPUT": END,
        "VERIFY_TIL": END,
    }[s["next_action"]]


def build_graph(nodes, validate, checkpointer, final_pass, can_produce):
    graph = StateGraph(State)
    for name in "A01 P01 P02 P04 P05 E01 M01 M02 M03 S01 S02 B01 V01 F01 X01 C01".split():
        graph.add_node(name, nodes[name])
    graph.add_node("E02", lambda s: aggregate(s, final_pass))

    def select(s):
        answer = interrupt(
            {
                "stage": "H01",
                "run": s["run_id"],
                "eligible": s["eligible_ids"],
                "targets": s["expected"],
            }
        )
        return validate("H01", s, answer)

    def approve(s):
        answer = interrupt(
            {
                "stage": "H02",
                "run": s["run_id"],
                "hash": s["preview_sha256"],
                "preview": s["preview_ref"],
            }
        )
        return validate("H02", s, answer)

    graph.add_node("H01", select)
    graph.add_node("H02", approve)
    for chain in (
        [START, "A01"],
        ["P01", "P02"],
        ["P04", "E01", "E02"],
        ["P05", "E01"],
        ["M01", "M02", "M03", "H02"],
        ["S01", "S02", "B01", "V01"],
        ["F01", END],
        ["C01", END],
    ):
        for a, b in zip(chain, chain[1:]):
            graph.add_edge(a, b)
    graph.add_conditional_edges("A01", lambda s: "P01" if s["intake"] == "NEW" else END)
    graph.add_conditional_edges(
        "P02", lambda s: "P04" if s["til_status"] == "READY" and s.get("normalized_ref") else END
    )

    def handoff(s):
        return "M01" if can_produce(s) is True else END

    def after_evaluation(s):
        next_step = route(s)
        return handoff(s) if next_step == "handoff" else next_step

    graph.add_conditional_edges("E02", after_evaluation, ["M01", "P05", "H01", END])
    graph.add_conditional_edges("H01", handoff, ["M01", END])
    graph.add_conditional_edges(
        "H02", lambda s: "S01" if s.get("approval_digest") and s["qc"] else END
    )
    graph.add_conditional_edges(
        "V01", lambda s: "F01" if s["publication"] == "PUBLISHED" else "X01"
    )
    graph.add_conditional_edges("X01", lambda s: "C01" if s.get("cleanup_verified") else END)
    return graph.compile(checkpointer=checkpointer)
~~~

### 연결 조건과 재개

- final_pass와 can_produce는 기존 판정 확인 위치를 보여 주는 예시 인자다. 실제 호출 방식은 미합의다. 전자는 평가 ID와 대상 버전을 대조한 후 필수 조건을 충족한 최종 PASS만 참으로 반환한다. 수정 대기·미완료·불일치는 예외로 집계를 중단한다. 후자는 자동 선정과 H01 모두에서 위 제작 인계 검증을 확인한다.
- P02의 READY와 normalized_ref는 진입 전제다. P04·P05 호출 전 state-design.md의 승인 판본과 입력 대조를 완료한다.

- nodes는 노드 ID를 키로 받고 State에서 변경 필드만 반환하는 함수 사전이다. 노드별 입력과 출력은 state-design.md를 따른다. validate와 영속 checkpointer는 구현 시 주입한다.
- H01은 선택 가능한 버전과 인증된 역할을 서버에서 재검증한다. 마스터 미달 시 관리자만 허용한다. H02는 현재 영상·캡션·채널·예약안과 검토자를 대조한다. 반려 시 approval_digest를 빈 문자열로 초기화하고 반려 사유를 기록한다. B01도 예약 직전 승인 대상이 같은지 검증한다.
- 같은 thread_id로 아래처럼 재개한다. interrupt 이전 코드는 재실행될 수 있으므로 외부 쓰기를 두지 않는다. 동시 검토와 중복 응답은 요청 ID와 대상 버전으로 차단한다.

~~~python
config = {"configurable": {"thread_id": run_id}}
app.invoke(initial_state, config=config)
# 검토 요청을 확인하고 인증된 응답을 받은 시점
app.invoke(Command(resume=answer), config=config)
~~~

- V01은 예약 유지 중 다음 조회 시각까지 중단하고 스케줄러가 재개한다. 확인된 게시 또는 조회 한도 도달 후 반환한다. 미확인 예약을 B01로 되돌리지 않는다. X01은 미게시·활성 예약 부재·정리 권한을 모두 확인한 경우만 cleanup_verified를 참으로 설정한다.
- 입력 부재, 미채택, 반려 시 END로 현재 실행을 마치고 사유를 보존한다. VERIFY_TIL과 CHECK_INPUT도 END로 마치되 next_action을 남긴다. 확인 후 재개 지점은 미결정이다. 집계 예외는 실행을 중단해 조사하고 누락된 평가를 복구한 뒤 재개한다. 기술 재시도와 내용 수정은 별도 집계한다.
