# 콘티 평가 결과가 다를 때 (BEF-118)

비슷한 근거의 콘티가 다른 점수나 판정을 받았을 때, 무엇이 달랐는지 기록으로 확인하는 방법이다. E01의 동작과 계약은 [콘티 평가 노드](evaluator.md)에 있다.

## 지금까지의 결론

- **실제 QA에서 결과가 달랐던 원인은 확인하지 못했다.** 2026-12-30에 확인한 QA 파일에는 평가 원장의 점수, 조건 답, 평가 설정이 남아 있지 않았다. 저장 콘티 파일에서는 실행마다 채택 TIL이 다르고 수정 판본마다 본문이 달라, 같은 입력을 두 번 평가한 사례를 찾지 못했다.
- **코드에서 집계나 재사용이 섞이는 결함은 찾지 못했다.** 총점은 영역 점수의 합으로, 판정은 `score_storyboard`로 계산한다. 저장한 결과는 입력 해시, 대상 판본, 그래프 키, 모델·서비스·프로젝트, 지침 해시가 모두 같을 때만 다시 쓴다.
- 고정 응답 시험이 통과해도 실제 QA의 차이가 모델 변동성이라는 증거는 아니다. 실제 AI를 반복 호출한 확인은 하지 않았다.

## 비교하기 전에 알아 둘 것

| 사실 | 의미 |
|---|---|
| `input_sha256`에는 `run_id`, `candidate_id`, `version`, 작성 모델이 들어간다 | 콘티 내용이 같아도 실행이 다르면 해시가 다르다 |
| 모델에 보내는 콘티에도 `candidate_id`, `version`, `content_sha256`이 있다 | 다른 실행끼리는 모델 입력이 글자까지 같지 않다 |
| 총점과 판정은 따로 정한다 | 총점이 100점이어도 조건에 `NO`가 있으면 `REVISE`, `UNKNOWN`이 있으면 `HOLD`, 치명 표시가 있으면 `EXCLUDE`다 |

## 두 평가를 비교한다

운영 담당자가 읽기 전용으로 평가 두 건을 내보낸다. 결과에는 지적 문장이 들어 있으므로 저장소, 이슈, Langfuse에 올리지 않는다.

```sql
select to_jsonb(e) || jsonb_build_object(
    'input_sha256', r.input_sha256,
    'dispatch', r.dispatch,
    'content_sha256', v.content_sha256)
from storyboard_evaluations e
join storyboard_evaluation_requests r using (request_id)
join storyboard_versions v
    on v.candidate_id = r.candidate_id and v.version = r.version
where e.evaluation_id = '<평가 ID>';
```

행의 JSON 값만 `a.json`, `b.json`으로 저장하고, 가능하면 각 평가의 저장 콘티 파일도 함께 준다.

```bash
uv run --locked python scripts/compare_evaluations.py a.json b.json --board-a a-board.json --board-b b-board.json
```

도구는 DB와 AI에 접속하지 않고 값도 출력하지 않는다. 칸마다 `같음`, `다름`, `미확인`만 보여 준다. 콘티 파일은 저장 형식과 본문 해시를 다시 확인하며, 해시나 콘티 ID, 판본이 평가 기록과 다르면 비교하지 않는다. 콘티 파일이 없으면 내용은 `미확인`이다.

| 결과 | 해석 |
|---|---|
| 요청 ID와 비교한 칸이 모두 같다 | 같은 요청의 저장 결과다. 재시도를 포함한 모델 호출 횟수는 알 수 없다 |
| 요청 ID는 같은데 다른 칸이 있다 | 기록 불일치다. 재사용으로 보지 말고 내보낸 기록을 확인한다 |
| 입력 해시는 같은데 콘티 해시, 대상 판본, 실행 식별자, 내용 중 다른 칸이 있다 | 기록 불일치다. 평가 편차로 보지 않는다 |
| 입력 해시와 평가 설정이 같고 결과가 다르다 | 같은 입력에 다른 응답이 저장됐다. 아래의 기록 한계 때문에 원인은 구분하지 못한다 |
| 그 밖에 결과가 다르다 | 출력된 다른 칸부터 확인한다. 평가 편차로 결론 내리지 않는다 |

## 지금 기록으로 알 수 없는 것

아래는 진단의 한계이며 QA 차이의 원인으로 확인한 것이 아니다. 고치려면 평가 원장이나 모델 설정 계약이 바뀌므로 이 문서에서는 바꾸지 않았다.

- `dispatch`에는 설정한 모델 이름만 있다. 제공자가 실제로 쓴 모델 판본은 남지 않는다. [`get_llm`](../../src/adapters/llm.py)은 temperature와 seed를 지정하지 않는다.
- 응답 형식이 틀려 다시 시도하면 같은 요청 ID로 모델을 다시 부른다. 버린 응답은 원장에 남지 않는다.
- 저장 평가에는 인용한 근거 전체가 없고 지적(`findings`)의 참조만 있다. 지적 없이 통과한 평가는 어떤 근거를 인용했는지 비교할 수 없다.

## 확인한 시험

| 확인 | 시험 |
|---|---|
| 저장한 평가는 모델 호출 없이 다시 쓴다 | [`test_storyboard_evaluator.py`](../../tests/test_storyboard_evaluator.py)의 `test_restart_reuses_saved_evaluation_without_a_model_call` |
| 설정이 바뀌면 새 요청을 만든다 | [`test_storyboards.py`](../../tests/adapters/test_storyboards.py)의 `test_e01_dispatch_changes_create_a_new_latest_request` (PostgreSQL) |
| 같은 내용과 고정 응답은 실행이 달라도 같은 점수다. 식별자, 조건, 설정 차이를 나눠 보여 준다 | [`test_compare_evaluations.py`](../../tests/test_compare_evaluations.py) |
