# v2.4 개발 자료 검사

이 폴더에서 실행합니다. Ruby의 YAML 파서와 JSON 모듈을 사용합니다. 해시 검사는 파일 변경을 찾습니다. 두 번째 검사는 분량과 인계 조건을 다시 계산합니다. 모델의 의미 판정 성능은 별도 실험입니다.

```sh
shasum -a 256 -c SHA256SUMS
ruby -ryaml -rjson <<'RUBY'
def data(name)
  YAML.safe_load(File.read(name + ".yaml"))
end
def chars(lines)
  lines.join.gsub(/[[:space:]]/, "").length
end
policy = data("policy")
limits = policy.fetch("limits")
raise unless limits["narration"] == [200,500] && limits["scenes"] == [5,10]
raise unless policy["scoring"]["weights"].values.sum == 100
raise unless policy["scoring"].values_at("revise_min","pass_min") == [60,80]
data("boundaries").each do |r|
  lines = r.fetch("narration_by_scene")
  n = chars(lines)
  raise r["id"] unless r["expected"].values_at("chars","scenes","in_range") ==
    [n,lines.length,n.between?(200,500) && lines.length.between?(5,10)]
end
%w[judge revision compat].each do |name|
  inputs = File.readlines(name + "-input.jsonl").map { |s| JSON.parse(s) }
  keys = data(name + "-key")
  raise unless inputs.length == keys.length
  inputs.each_with_index do |x,i|
    scenes = x.fetch("candidate").fetch("scenes")
    raise unless keys[i]["line"] == i+1 && !x.key?("expected")
    raise unless scenes.size.between?(5,10) && chars(scenes.map { |s| s.fetch("narration") }).between?(200,500)
    raise unless x["rubric"]["weights"] == policy["scoring"]["weights"]
    raise unless scenes.all? { |s| (s.fetch("refs") - x["context"]["sources"].keys).empty? }
  end
end
data("handoff").each do |r|
  e = r.fetch("evaluation")
  ok = r["state"] == "selected" && r["target"].all? { |k,v| e[k] == v } &&
    e["result"] == "PASS" && e["score"].between?(80,100) &&
    e["mandatory_pass"] == true && e["evaluator"] != r["author"]
  raise r["id"] unless r["expected"] == {"action" => (ok ? "PRODUCE" : "BLOCK"), "auto_publish" => false}
end
puts "OK"
RUBY
```

## 사례별 실행 방법

- [분량 16건](boundaries.yaml)은 대사와 장면 수 전용입니다. SCN4~11은 같은 250자 대사를 다시 나눴습니다. 장면별 교육 품질을 채점하지 않습니다.
- [콘티 10건](judge-input.jsonl)은 첫 행의 실습 기준본과 8행의 문서 기준본부터 시작합니다. 새 대화에 한 줄만 전달하고 [기대값](judge-key.yaml)은 실행자만 봅니다. 항목 점수와 필수 조건을 기록합니다. 근거 활용 배점은 전체 결과와 따로 비교합니다.
- [이전 사례 3건](compat-input.jsonl)은 v2.3 D2, D4, A4-B의 대사만 보완해 길이 미달을 제거했습니다. [변경 장면과 원래 결함](compat-key.yaml)을 대조합니다. 원본 v2.3은 그대로 둡니다.
- [수정 입력 5쌍](revision-input.jsonl)의 현재본을 독립 채점할 때는 이전 자료를 제거합니다. [정답](revision-key.yaml)은 요청 해결, 보존, 새 오류를 따로 검사합니다. REV01 정상, REV02 요청 누락, REV03 자막 오류, REV04 화면 오류, REV05 기존 관찰 삭제입니다.
- [일반 후보 18건](ordinary.yaml)은 숫자가 유효 평가이고 뒤의 설명은 결함입니다. edit은 내용 수정, error와 retry는 기술 실패와 재호출, hold와 attach는 보류와 자료 보완입니다. [선정 10건](selection.yaml)은 일반 후보의 결과를 합칩니다.
- [마스터 생성](master-input.jsonl)은 [검토 기준](master-key.yaml)과 분리합니다. [평가 후 행동 10건](master-events.yaml)은 허용된 시도 수를 추정하지 않습니다. [사람 개입 9건](human.yaml)은 수동 수정·취소와 영상 검수를 구분합니다.
- [인계 15건](handoff.yaml)은 현재 선택된 한 편을 가정합니다. 일치하는 버전과 통과 기록이 있어야 제작할 수 있습니다.

모든 자료는 공개 개발용입니다. 실제 요청을 보내거나 모델을 호출하지 않았습니다. 기존 통과 예시는 독립 시험 표본으로 세지 않습니다. 모델 실험에서는 오통과, 오탈락, 보류, 실행 오류, 반복 일치, 수정 반영 및 보존을 따로 집계합니다.

## 이번 로컬 검사 결과

- YAML 11개와 JSONL 4개의 해시를 확인했습니다. 위 명령으로 분량 16건, 입력과 대조표의 연결, 제작 인계 15건을 확인했습니다.
- 별도 임시 검사에서 일반 후보 18건, 후보 선정 10건, 마스터 단계 10건의 다음 행동을 입력으로부터 다시 계산했습니다. 수정 전후 5쌍의 이전본과 요청 반영 여부, 기존 사례 3건의 변경 위치와 기대 판정, D0 참고 자료도 대조했습니다.
- 해시 검사를 제외하고 통과점, 글자 수 정답, 실행 회차, 자동 발행 허용 여부, 근거 번호, 정답 줄 번호를 사본에서 각각 바꿨습니다. 위 Ruby 검사에서 6건을 모두 감지했습니다.
- 사람 검토 9건은 제안한 행동 목록입니다. Notion이나 Drive에서 처리한 기록이 아닙니다. 외부 시스템, 실제 생성 모델, 독립 평가자, LangGraph 및 CI 연동은 미검증입니다.
