# 통합본 검사와 모델 입력 준비

이 폴더에서 Ruby와 shasum을 사용한다. 정책은 [evaluation.yaml](evaluation.yaml) 한 곳에서 읽는다. 파일 목록은 명시된 묶음만 사용한다. 정답, 과거 대조군, 비공개 시험 자료는 모델에 넘기지 않는다.

## 원본 대조와 집계 범위

기준은 [PR 9의 통합 전 커밋](https://github.com/766min/Before_We_Reelforge/tree/9bcc603b4da6bb1e3db0744babc4831065b0503a/evals)이다. 이름이 겹치는 사례는 묶음과 행을 함께 사용한다.

|기존 자료|통합 위치와 용도|
|---|---|
|초기와 원본 v2|reference의 초기 대조군, 근거 검색, 학습 전이, 정제 및 자체 감사 자료를 보존한다. 단독 운영 판정에 쓰지 않는다.|
|사실 검증과 회귀|calibration/learning에서 139개 요청과 157개 판정의 연결을 유지한다. 113개 단독 판정 중 C-G1 계열 4건과 C-G3 원문을 빼고 108건, 전후 비교 44쌍 중 연결된 3쌍을 빼고 41쌍만 집계한다. 개별 또는 expected 안의 scored가 false이면 제외한다. 같은 입력은 한 번만 보내고 과제별로 연결한다.|
|예약·도커 수정|calibration의 judge와 revision 각 9건은 판단 방식 등 결함 위치와 보존 여부만 본다. R-A4는 기존 판단이 사라졌고 R-A4-KEEP은 새 요청만 누락했다. 과거 점수와 후보 선정 지시는 사용하지 않는다.|
|파일럿|til/evidence의 사실·화면 목표 7건, storyboard의 pilot 26건과 pilot-revision 3쌍을 유지한다. compat 3건은 대사를 바꾼 연관 사례이므로 독립 표본으로 더하지 않는다. FORMAT은 호출 전 차단, WARN과 STYLE은 주의 표시다.|
|실습 근거와 수정|practice 10건에 강조만 바꾼 EVD11을 더했다. EVD01과 문서 학습 EVD08부터 확인한다. current와 revision은 같은 수정본 5개를 별도 대화에서 평가한다. 비교 결과로 현재본 점수를 덮어쓰지 않는다.|
|선정·마스터·인계|workflow에서 일반 수정, 후보별 점수 이력, 마스터 W1~W14 및 기존 상태 시험, 인계 29건과 사람 검토를 확인한다. reference/historical은 이전 분기 및 생성 실험의 원형을 담은 비채점 기록이다. 새 운영 정책과 섞지 않는다.|

제작 대상과 평가 기록에 실행 회차, 후보, TIL·화자·템플릿·평가표·선정 정책 버전이 공백 없는 문자열로 있어야 한다. 판본은 양의 정수, 점수는 80~100의 정수다. 작성자와 평가자는 서로 다른 유효한 문자열이어야 한다. 선택 완료와 필수 조건 충족도 확인한다.

## 재현 명령

아래 검사는 분량, 입력과 정답 연결, 선정 이력, 마스터 상한, 제작 인계 등을 다시 계산한다. 모델이나 외부 API를 호출하지 않는다. EXPECTED나 정답 파일은 실행자만 사용한다.

```sh
shasum -a 256 -c SHA256SUMS
ruby -ryaml -rjson <<'RUBY'
def load_data(file)
  YAML.safe_load(File.read(file))
end
policy=load_data("evaluation.yaml")
score=policy.fetch("scoring")
raise unless score["weights"].values == [35,25,20,10,10] && score.values_at("revise_min","pass_min")==[60,80]
raise unless score["gates"].size==9 && !score["closing_question_required"] && !policy["auto_publish"]
raise unless policy["ordinary"].values_at("max_edits","max_valid_evaluations")==[1,2]
raise unless policy["master"].values_at("max_revisions","max_valid_evaluations","source","reuse_failed_candidate","final_failure")==[2,3,"VERIFIED_TIL",false,"HUMAN_REVIEW_REQUIRED"]
limits=policy["limits"]
raise unless limits.values_at("narration","scenes","on_violation")==[[200,500],[5,10],"WARN"]
wf=policy["workflow"].transform_values { |f| load_data(f) }
wf.each { |name,a| raise name unless a.map{|r|r.fetch("id")}.uniq.size==a.size }
wf["boundaries"].each do |r|
  lines=r["narration_by_scene"]
  n=lines.join.gsub(/[[:space:]]/,"").length
  ok=n.between?(200,500) && lines.size.between?(5,10)
  raise r["id"] unless r["expected"].values_at("chars","scenes","in_range","action","edits")==[n,lines.size,ok,ok ? "OK" : "WARN",0]
end
def ordinary(events)
  edits=valid=0
  state=nil
  events.each do |event|
    case event
    when "warn","attach","retry" then next
    when "edit"
      return ["BLOCK",valid,edits] unless state=="REVISE" && edits==0
      edits+=1
    when "hold" then state="HOLD"
    when "error" then state="RETRY_SAME"
    when "source_conflict" then state="VERIFY_TIL"
    else
      n,gate=event.to_s.split(":")
      valid+=1
      state=if Integer(n)<60 || gate=="critical"
        "EXCLUDE"
      elsif n.to_i>=80 && gate.nil?
        "PASS"
      else
        edits==1 ? "EXCLUDE" : "REVISE"
      end
    end
  end
  [state,valid,edits]
end
wf["ordinary"].each { |r| raise r["id"] unless ordinary(r["events"])==r["expected"].values_at("action","valid","edits") }
wf["selection"].each do |r|
  states=r["histories"].map{|h| ordinary(h.size==2 ? [h.first,"edit",h.last] : h).first}
  raise r["id"] unless states==r["ordinary"]
  action=if states.include?("VERIFY_TIL")
    "VERIFY_TIL"
  elsif (states & %w[REVISE RETRY_SAME]).any?
    "FINISH_ORDINARY"
  elsif states.uniq==["HOLD"]
    policy["selection"]["all_hold"]
  else
    policy["selection"][[ "none","single","multiple" ][[states.count("PASS"),2].min]]
  end
  raise r["id"] unless action==r["expected"]
end
wf["master"].each do |r|
  h=r["history"]
  n=0
  action=nil
  h.each do |e|
    if n>=3 || action=="PRODUCTION_CHECK"
      action="BLOCK"
      break
    end
    if %w[error conflict hold].include?(e)
      action={"error"=>"RETRY_SAME","conflict"=>"VERIFY_TIL","hold"=>"HOLD"}[e]
      next
    end
    n+=1
    action=if e=="critical" || e.to_i<60
      "HUMAN_REVIEW_REQUIRED"
    elsif e.to_i>=80 && !e.to_s.include?(":") && !(n==h.size && %w[critical visual].include?(r["state"]))
      "PRODUCTION_CHECK"
    else
      n==3 ? "HUMAN_REVIEW_REQUIRED" : "REVISE_MASTER"
    end
  end
  if r["phase"]
    raise r["id"] unless h==(r["phase"]=="first" ? [] : [75,79])+[r["score"]].compact
    action={"self"=>"BLOCK","source_conflict"=>"VERIFY_TIL","hold"=>"HOLD","error"=>"RETRY_SAME"}.fetch(r["state"],action)
  end
  raise r["id"] unless action==r["expected"] && n==r.fetch("valid",n)
end
inputs={}
keys={}
policy["suites"].each do |path,d|
  name=File.basename(path)
  name="archive-"+name if path.start_with?("calibration/")
  a=inputs[name]=File.readlines(d["input"]).map{|line| JSON.parse(line)}
  b=keys[name]=load_data(d["key"])
  raise path unless a.size==b.size && a.size==d["count"]
  a.each_with_index do |x,i|
    raise path unless b[i]["line"]==i+1 && (x.keys & %w[expected rubric purpose packet]).empty?
    next unless path.start_with?("storyboard/")
    x["rubric"]=score.merge("limits"=>limits)
    next if name=="master"
    scenes=x.fetch("candidate").fetch("scenes")
    scenes.each do |s|
      v=s.fetch("visual",{})
      raise path if v["kind"]=="flow" && !v.fetch("highlight_steps").all?{|j|j.between?(1,v.fetch("steps").size)}
      raise path if v["kind"]=="comparison" && !%w[left right both].include?(v["highlight"])
      next if b[i].dig("expected","result")=="FORMAT"
      raise path unless (s.fetch("refs")-x["context"]["sources"].keys).empty?
    end
  end
end
raise unless keys["archive-learning"].sum{|x|x["cases"].size}==157
raise unless keys["archive-learning"].flat_map{|x|x["cases"]}.count{|r|r["scored"]==false || r.dig("expected","scored")==false}==8
raise unless keys["archive-revision"].select{|x|x["id"].start_with?("R-A4")}.map{|r|r["expected"].values_at("fixed","preserved","new_error")}==[[false,false,true],[false,true,false]]
judge=inputs["practice"].first
v=inputs["practice"][7]["candidate"]["scenes"][3]["visual"]
raise unless v["kind"]=="comparison" && v["highlight"]=="right"
bad=JSON.parse(JSON.generate(judge))
bad["candidate"]["scenes"][3]["visual"]["highlight"]="left"
raise unless bad==inputs["practice"].last && keys["practice"].last["expected"]["result"]=="REVISE"
current=inputs["current"]
comparison=inputs["revision"]
current_keys=keys["current"]
revision_keys=keys["revision"]
inputs_by_name={"judge"=>inputs["practice"]}
raise unless current.size==5 && comparison.size==5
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
cases = wf["handoff"]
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

## 독립 채점 입력 예시

평가 요청을 한 건만 출력한다. 각 대화에는 출력한 JSON만 전달한다. 수정 의견과 이전본은 비교 과제에만 들어간다. 마스터 생성 예시도 채점과 별도로 다룬다. 직접 JSONL을 보내면 공통 평가표가 빠지므로 다음과 같이 결합한다.

```sh
ruby -ryaml -rjson <<'RUBY'
policy=YAML.safe_load(File.read("evaluation.yaml"))
suite="storyboard/practice"
line=1
file=policy.fetch("suites").fetch(suite).fetch("input")
row=JSON.parse(File.readlines(file).fetch(line-1))
row["rubric"]=policy.fetch("scoring").merge("limits"=>policy.fetch("limits")) if suite.start_with?("storyboard/")
puts JSON.generate(row)
RUBY
```

일치율·오통과·오탈락·보류·실행 오류·반복 일관성·개선 요청 이행·기존 요소 보존을 분리한다. 공개 개발 자료와 독립 시험 자료를 합산하지 않는다. 실제 모델, 영상, 제작 서비스, 게시 승인은 이 검사 범위 밖이다.

## 통합 시 확인한 결과

기준 커밋과 대조해 학습 입력 139건의 본문과 판정 연결 157건, 이전 파일럿과 수정본, 인계 29건, 사람 검토 9건을 확인했다. 비교 도식과 강조를 보강한 장면은 별도로 대조했다. 이전 생성·분기 실험 224행은 참조 전용이다. 자료 속 템플릿·판본 식별자는 해당 시험의 가상 값이다.

통합 시 임시 검사에서 분량 수정 강제, 마스터 상한 변경, 네 번째 통과 허용, 선정 이력 불일치, 양쪽 정책 누락, 빈 평가자, 독립 입력의 이전 의견 혼입, 강조 오류 제거를 각각 넣었다. 해시 검사 없이도 8개 변형을 모두 탐지했다. 이는 규칙 검사 결과이며 모델 정확도는 측정하지 않았다.

[이전 설계 근거와 사례](https://github.com/766min/Before_We_Reelforge/tree/9bcc603b4da6bb1e3db0744babc4831065b0503a/evals)와 [판정이 갈린 항목](https://github.com/766min/Before_We_Reelforge/blob/9bcc603b4da6bb1e3db0744babc4831065b0503a/evals/v2.1/DECISIONS.md)은 변경 경위 확인용이다.
