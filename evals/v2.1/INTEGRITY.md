# 모델 호출 없이 평가 자료 검사하기

저장소의 `evals/v2.1` 폴더에서 실행합니다. 공개 파일만 사용하며 정답의 기술적 타당성이나 모델 성능은 측정하지 않습니다. 아래 명령은 jq 1.7과 shasum으로 확인했습니다. 현재 저장소의 자동 검사에는 포함되지 않습니다.

## 1. 전달받은 자료가 검증한 버전과 같은가?

```sh
shasum -a 256 -c SHA256SUMS
```

10개 파일 모두 정상이어야 합니다. 공백이나 줄 순서가 달라도 실패합니다. 변경이 의도된 경우에는 먼저 차이를 읽고 아래 검사를 진행합니다. 검사에 실패한 채로 기준 해시를 다시 만들면 오류까지 정상으로 인정하게 됩니다.

## 2. 정답이 섞이거나 사례 연결이 끊겼는가?

각 명령의 정상 결과는 `true`입니다. JSONL은 물리적인 한 줄에 객체 하나만 허용합니다. 장면 번호와 TIL 작성자의 답은 입력에 필요하므로 남깁니다. 채점자용 정답·판정·사례 정보는 입력의 어느 깊이에도 들어가면 안 됩니다.

```sh
jq -Rne 'all(inputs; (fromjson | type) == "object")' *.jsonl
jq -se 'all(.[]; has("instruction") and
  (keys == ["input","instruction"] or
   keys == ["after","before","instruction","request","retain"])) and
  ([.. | objects | keys[] | select(test("^(expected(Output)?|metadata|prior|decision|reason|scored|fixed|preserved|accept|recheck|new_error|packet|checks|also_accept|observed)$"))] | length == 0)' blind.jsonl
```

다음 명령은 연결표의 행 번호와 요청 식별자가 일대일인지 확인합니다. 원본과 정제본이 완전히 같은 입력을 공유할 수 있으므로 사례 번호와 요청 식별자의 수가 같을 필요는 없습니다.

```sh
jq -se --slurpfile idx index.jsonl --slurpfile blind blind.jsonl --slurpfile pairs pairs.jsonl '
  INDEX(.[]; .id) as $cases |
  INDEX($idx[]; .packet) as $lookup |
  def payload: $blind[$lookup[.packet].line - 1];
  (length == 113 and ($cases | length) == length) and
  ($pairs | length == 44) and ($blind | length == 139) and
  ($idx | map(.line) | sort) == [range(1; 140)] and
  ($lookup | length == 139) and ($idx | length == 139) and
  ($pairs | map(.after) | unique | length == 44) and
  ([.[] | select(.expected.scored != false)] | length == 108) and
  ([.[] | select(.expected.scored == false)] | length == 5) and
  ((. + $pairs) | map(.packet) | unique) == ($lookup | keys) and
  all(.[]; (.id | type == "string") and .input != null and .input == payload.input) and
  all($pairs[]; $cases[.before] != null and $cases[.after] != null and
    .prior == $cases[.before].expected.decision and
    .recheck == $cases[.after].expected.decision and
    payload.before == $cases[.before].input and payload.after == $cases[.after].input and
    payload.request == .request and payload.retain == .retain) and
  ([.[] | select(.expected.decision == "UNRESOLVED")] |
    all(.[]; .expected.scored == false) and
    (map(.id) | sort) == ["C-G1","C-G1-F3","C-G1-F4","C-G1-v2","C-G3"]) and
  all($pairs[]; if .prior == "UNRESOLVED" or .recheck == "UNRESOLVED"
    then .scored == false and .accept == null and .fixed == null and
         .preserved == null and .new_error == null
    else .scored != false and .accept == (.fixed and .preserved and
         (.new_error | not) and (.recheck == "READY" or .recheck == "PASS")) end)
' til.jsonl storyboard.jsonl persona.jsonl recheck.jsonl regression.jsonl
```

## 3. 자료 보완과 재시도가 수정 횟수에 섞였는가?

첫 수정만 허용합니다. 두 번째 수정 요청이나 허용 횟수를 넘는 평가는 차단하고, 차단된 시도는 횟수에 더하지 않습니다. 보류와 호출 오류는 유효 평가에 넣지 않습니다. 기술 재시도는 별도로 셉니다.

```sh
jq -se 'length == 34 and (map(.id) | unique | length == 34) and
  all(.[]; .input.events as $e |
    ($e | map(select(. == "edit")) | length) as $edits |
    ($e | map(select(test("^[0-9]+(:|$)") and (endswith(":unknown") | not))) | length) as $scores |
    .expected.edits == ([$edits,1] | min) and
    .expected.retries == ($e | map(select(. == "retry")) | length) and
    .expected.valid == ([$scores,2] | min) and
    (if $edits > 1 or $scores > 2 then .expected.action == "BLOCK" else true end))' workflow.jsonl
```

이 명령은 현재 사례의 횟수를 대조합니다. 새로운 사건 유형을 도입하면 집계 규칙도 검토합니다. 마스터 후보 선택과 실제 서비스의 상태 전이를 실행하지는 않습니다.

## 4. 검사 자체가 잘못된 수정을 발견하는가?

정상 자료의 통과를 먼저 확인합니다. 원본을 보존하고 임시 사본 하나에 아래 변경 하나만 적용합니다. 해시 검사를 건너뛰고 해당 항목의 명령이 실패하는지 확인합니다. 변경할 때마다 깨끗한 사본에서 다시 시작합니다.

| 사본에 넣을 오류 | 실패해야 하는 검사 |
| --- | --- |
| TIL 첫 행의 닫는 중괄호 삭제 | 한 줄씩 JSON 읽기 |
| T-A0의 사례 번호를 T-B0으로 교체 | 사례 번호 중복 |
| 연결표 첫 행의 줄 번호를 2로 변경 | 행 번호 중복 |
| 평가기 입력 첫 행에 정답 필드 `expected` 추가 | 정답 분리 |
| C-G3 원문에 통과 판정 복원 | 미결 판정 및 전후 연결 |
| H4의 수정 횟수를 2로 변경 | 두 번째 수정 차단 |
| E2의 기술 재시도 횟수를 0으로 변경 | 재시도 집계 |

후속 자동화에서는 위 정상 자료와 변조 사본을 같은 조건으로 검사하고, 실패한 사례 번호와 항목을 표시합니다. 평가셋을 확장할 때는 행 수와 미결 목록을 의도적으로 갱신하고 [집계 기준](VALIDATION.md)과 대조합니다.
