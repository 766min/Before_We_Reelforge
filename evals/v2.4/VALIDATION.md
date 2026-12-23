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
inputs_by_name = {}
%w[judge revision current compat].each do |name|
  inputs = File.readlines(name + "-input.jsonl").map { |s| JSON.parse(s) }
  inputs_by_name[name] = inputs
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
judge = inputs_by_name.fetch("judge").first
current = inputs_by_name.fetch("current")
comparison = inputs_by_name.fetch("revision")
raise unless current.size == 5 && comparison.size == 5
current_keys = data("current-key")
revision_keys = data("revision-key")
expected_scores = [["PASS",10], ["REVISE",5], ["EXCLUDE",0], ["EXCLUDE",0], ["REVISE",5]]
comparison.each_with_index do |pair,i|
  id = "REV%02d" % (i + 1)
  raise id unless current_keys[i]["id"] == id && revision_keys[i]["id"] == id
  candidate = pair.fetch("candidate")
  raise id unless candidate.keys.sort == judge.fetch("candidate").keys.sort &&
    candidate["candidate_id"] == inputs_by_name["judge"][6]["candidate"]["candidate_id"] &&
    candidate["version"] == 2 && candidate["scenes"].all? { |scene|
      scene.keys.sort == judge["candidate"]["scenes"].first.keys.sort
    }
  raise id unless current[i] == {
    "instruction" => judge.fetch("instruction"), "context" => judge.fetch("context"),
    "rubric" => judge.fetch("rubric"), "candidate" => pair.fetch("candidate")
  }
  raise id unless %w[context rubric].all? { |k| pair[k] == current[i][k] }
  raise id unless pair["instruction"].start_with?("이전본과 현재본을 근거에 대조한다.") &&
    pair["revision_count"] == 1 && pair.dig("revision","previous_version") == 1 &&
    pair.dig("revision","previous_storyboard") == inputs_by_name["judge"][6]["candidate"] &&
    pair.dig("revision","feedback").is_a?(Array) && !pair["revision"]["feedback"].empty?
  score = current_keys[i].fetch("expected")
  raise id unless score.keys.sort == %w[evidence_points reason result] &&
    score.values_at("result","evidence_points") == expected_scores[i]
  flags = revision_keys[i]
  fixed = id != "REV02"
  regression = %w[REV03 REV04 REV05].include?(id)
  raise id unless flags.keys.sort == %w[can_accept_if_passed fixed id line new_error preserved] &&
    flags.values_at("fixed","preserved","new_error","can_accept_if_passed") ==
      [fixed, !regression, regression, fixed && !regression]
end

def identifier?(value)
  value.is_a?(String) && value.match?(/\A[^[:space:]]+\z/)
end
def valid_record?(record)
  fields = %w[run_id candidate_id til_version persona_version template_version rubric_version selection_policy_version]
  record.is_a?(Hash) && fields.all? { |key| identifier?(record[key]) } &&
    record["version"].is_a?(Integer) && record["version"].positive?
end
cases = data("handoff")
raise unless cases.map { |r| r["id"] } == (1..29).map { |n| "H%02d" % n }
cases.each do |r|
  t, e = r.values_at("target","evaluation")
  ok = r["state"] == "selected" && valid_record?(t) && valid_record?(e) &&
    t.all? { |k,v| e[k] == v } && identifier?(r["author"]) &&
    identifier?(e["evaluator"]) && e["evaluator"] != r["author"] &&
    e["result"] == "PASS" && e["score"].is_a?(Integer) &&
    e["score"].between?(policy["scoring"]["pass_min"],100) && e["mandatory_pass"] == true
  raise r["id"] unless r["expected"] == {"action" => (ok ? "PRODUCE" : "BLOCK"), "auto_publish" => false}
end
puts "OK"
RUBY
```

## 사례별 실행 방법

- [분량 16건](boundaries.yaml)은 대사와 장면 수 전용입니다. SCN4~11은 같은 250자 대사를 다시 나눴습니다. 장면별 교육 품질을 채점하지 않습니다.
- [콘티 10건](judge-input.jsonl)은 첫 행의 실습 기준본과 8행의 문서 기준본부터 시작합니다. 새 대화에 한 줄만 전달하고 [기대값](judge-key.yaml)은 실행자만 봅니다. 항목 점수와 필수 조건을 기록합니다. 근거 활용 배점은 전체 결과와 따로 비교합니다.
- [이전 사례 3건](compat-input.jsonl)은 v2.3 D2, D4, A4-B의 대사만 보완해 길이 미달을 제거했습니다. [변경 장면과 원래 결함](compat-key.yaml)을 대조합니다. 원본 v2.3은 그대로 둡니다.
- [현재본 5건](current-input.jsonl)은 새 대화에서 한 행씩 평가합니다. 독립 채점 지시는 일반 평가 첫 행과 같고 같은 주제의 맥락과 평가표, 해당 수정본만 제공합니다. [독립 정답](current-key.yaml)과 비교할 때 현재 판정과 근거 활용 점수(0·5·10)를 따로 기록합니다. 수정 횟수에 따른 최종 분기는 이후에 적용합니다.
- [전후 비교 5쌍](revision-input.jsonl)은 별도 대화에 비교 지시와 이전본·피드백을 포함한 한 행 전체를 줍니다. [비교 정답](revision-key.yaml)으로 요청 해결, 보존, 새 오류를 검사합니다. 실행자가 두 결과를 시험 회차와 REV 번호로 연결합니다. 같은 후보 ID와 판본이 반복되므로 둘만으로 연결하지 않습니다. 정답과 REV 번호는 모델에 주지 않습니다. REV01 정상, REV02 요청 누락, REV03 자막 오류, REV04 화면 오류, REV05 기존 관찰 삭제입니다.
- [일반 후보 18건](ordinary.yaml)은 숫자가 유효 평가이고 뒤의 설명은 결함입니다. edit은 내용 수정, error와 retry는 기술 실패와 재호출, hold와 attach는 보류와 자료 보완입니다. [선정 10건](selection.yaml)은 일반 후보의 결과를 합칩니다.
- [마스터 생성](master-input.jsonl)은 [검토 기준](master-key.yaml)과 분리합니다. [평가 후 행동 10건](master-events.yaml)은 허용된 시도 수를 추정하지 않습니다. [사람 개입 9건](human.yaml)은 수동 수정·취소와 영상 검수를 구분합니다.
- [인계 29건](handoff.yaml)은 선택된 한 편의 제작 가능 여부를 검사합니다. H01은 정상, H02~15는 불일치와 미승인, H16~29는 누락·빈 값·잘못된 타입 등으로 차단합니다.

### 제작 인계 필수값

대상과 승인 기록 각각에서 실행 회차(run_id), 후보(candidate_id), TIL·화자·템플릿·평가표·선정 정책 버전(til_version, persona_version, template_version, rubric_version, selection_policy_version)은 공백 없는 비어 있지 않은 문자열이어야 합니다. 콘티 판본(version)은 양의 정수입니다. 여덟 값이 모두 유효한 뒤 서로 대조합니다. H16처럼 양쪽에 선정 정책 버전이 없어도 차단합니다.

작성자(author)와 승인 기록의 평가자(evaluator)도 공백 없는 비어 있지 않은 문자열이며 서로 달라야 합니다. 선택 완료(selected), 통과(PASS), 정수 점수 80~100, 필수 조건 충족(불리언 true)을 모두 요구합니다. H19의 빈 평가자는 승인으로 인정하지 않습니다. 이 검사는 기록 형식을 확인하며 실제 계정의 신원까지 인증하지 않습니다.

모든 자료는 공개 개발용입니다. 실제 요청을 보내거나 모델을 호출하지 않았습니다. 기존 통과 예시는 독립 시험 표본으로 세지 않습니다. 모델 실험에서는 오통과, 오탈락, 보류, 실행 오류, 반복 일치, 수정 반영 및 보존을 따로 집계합니다.

## 이번 로컬 검사 결과

- YAML 12개와 JSONL 5개의 해시를 확인했습니다. 위 명령으로 분량 16건, 입력과 대조표의 연결, 제작 인계 29건을 확인했습니다.
- 별도 임시 검사에서 일반 후보 18건, 후보 선정 10건, 마스터 단계 10건의 다음 행동을 입력으로부터 다시 계산했습니다. 수정 전후 5쌍의 이전본과 요청 반영 여부, 기존 사례 3건의 변경 위치와 기대 판정, D0 참고 자료도 대조했습니다.
- 해시 검사를 제외하고 통과점, 글자 수 정답, 실행 회차, 자동 발행 허용 여부, 근거 번호, 정답 줄 번호를 사본에서 각각 바꿨습니다. 위 Ruby 검사에서 6건을 모두 감지했습니다.
- 추가로 정상 인계 사례에서 양쪽 선정 정책 누락, 빈 평가자, 문자열 판본, 작성자 누락(null)을 각각 시험했습니다. REV05에는 비교 지시문, 수정 자료, 이전 의견, 수정 횟수를 따로 섞고 독립 점수와 보존 판정도 각각 바꿨습니다. 해시 검사 없이 인계 4건과 채점 6건 모두 해당 사례에서 검사 실패를 확인했습니다.
- 사람 검토 9건은 제안한 행동 목록입니다. Notion이나 Drive에서 처리한 기록이 아닙니다. 외부 시스템, 실제 생성 모델, 독립 평가자, LangGraph 및 CI 연동은 미검증입니다.
