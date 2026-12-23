# 파일럿 평가 자료를 다시 확인하는 순서

1. [정제 입력](til-input.jsonl) 7건에서 사실과 화면 목표를 확인합니다. F5의 중복 번호는 변환 전에 차단합니다. [정제 기대값](til-key.jsonl)은 실행자만 봅니다.
2. [콘티 입력](judge-input.jsonl) 26건에서 먼저 1행의 기준본을 확인합니다. 다음에는 순서를 섞어 새 대화마다 한 줄씩 전달합니다. [대조표](judge-key.jsonl)의 줄 번호는 원본 파일 기준입니다. FORMAT은 모델 호출 전 형식 검사로, WARN과 STYLE은 경고와 표현 검토로 구분합니다. PASS는 해당 조건을 충족하는 예시이며 실제 총점 측정값이 아닙니다.
3. [수정 전후](revision-input.jsonl) 3쌍에서 동일 후보의 두 버전을 비교합니다. [기대값](revision-key.jsonl)은 실제 화면 수정, 설명만 수정, 자막에 새 오류 추가 순입니다.
4. [마스터 편집](master-input.jsonl) 4건은 최고점 개선, 신규 작성, 두 번째와 세 번째 시도를 각각 연습합니다. [대조표](master-key.jsonl)의 체크 항목으로 결과를 확인합니다. 생성된 콘티는 독립 채점자에게 현재 버전, 기준과 근거만 넘깁니다. 이전 의견과 정답은 제외합니다.
5. [후보 선정](selection.jsonl) 19건, [마스터 시도](workflow.jsonl) 14건, [제작 인계](handoff.jsonl) 12건은 코드 분기용 비교 자료입니다. 각 입력만 사용해 다음 행동을 구하고 기대값과 대조합니다. 선정 이력의 두 점수 사이에는 일반 수정 한 번이 있습니다. 마스터의 오류·보류·공통 충돌은 유효 시도에 포함하지 않습니다. 인계 자료는 앞 두 파일의 ID로 입력을 찾습니다. 모든 경로에서 발행은 별도 사람 승인 대상입니다.

이 폴더에서 파일 해시, 입력과 정답의 줄 연결, 시도 상한과 발행 금지를 확인할 수 있습니다.

```sh
set -e
shasum -a 256 -c SHA256SUMS
for name in til judge revision master
do
  jq -es --slurpfile key "$name-key.jsonl" 'length == ($key|length) and all(.[]; (has("expected") or has("baseline") or has("result")) | not) and ($key | map(.line) == [range(1;length+1)])' "$name-input.jsonl"
done
jq -es 'length==14 and all(.[]; .expected.attempts<=3)' workflow.jsonl
jq -es 'length==12 and all(.[]; .expected.auto_publish==false)' handoff.jsonl
```

로컬에서 형식, 근거 연결과 의도된 오류, 버전 연결, 분기와 횟수를 대조했습니다. 위 명령은 그중 일부를 재현합니다. 모델 판정, 실제 제작, 영상 품질, 학습 효과와 운영 자동화는 시험하지 않았습니다. 같은 주제의 변형은 독립 표본으로 세지 않습니다. 실제 실험에서는 오통과·오탈락·보류 적중·호출 오류·반복 일치·수정 반영·기존 사실 보존을 따로 기록합니다.
