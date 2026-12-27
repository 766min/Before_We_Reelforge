# 통합본 검사와 모델 입력 준비

[재현 명령](#재현-명령)은 `evals/v2/`에서 Ruby와 shasum으로 실행한다. 이전 검사 결과는 [통합 시 확인한 결과](#통합-시-확인한-결과)에 있다.

정책은 [evaluation.yaml](evaluation.yaml) 한 곳에서 읽는다. 파일 목록은 명시된 묶음만 사용한다. 정답, 과거 대조군, 비공개 시험 자료는 모델에 넘기지 않는다.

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
eval_v2() {
ruby -ryaml -rjson -rdigest - "$@" <<'RUBY'
def load_data(file)
  YAML.safe_load(File.read(file))
end
policy=load_data("evaluation.yaml")
def text?(v)
  v.is_a?(String) && v.match?(/[^[:space:]]/)
end
def positions?(numbers, max)
  numbers.is_a?(Array) && !numbers.empty? && numbers.all? { |n| n.is_a?(Integer) && n.between?(1,max) }
end
def valid_scene?(scene,sources)
  return false unless scene.is_a?(Hash) && scene["refs"].is_a?(Array)
  return false unless scene["refs"].all? { |ref| text?(ref) && text?(sources[ref]) }
  v=scene["visual"]
  return false unless v.is_a?(Hash)
  case scene["visual_type"]
  when "title_card" then v.empty? && text?(scene["subtitle"])
  when "code"
    text?(v["language"]) && text?(v["code"]) && positions?(v["highlight_lines"],v["code"].lines.size)
  when "diagram"
    case v["kind"]
    when "flow"
      steps=v["steps"]
      steps.is_a?(Array) && steps.all? { |s| text?(s) } && positions?(v["highlight_steps"],steps.size)
    when "comparison"
      %w[left right difference].all? { |k| text?(v[k]) } && %w[left right both].include?(v["highlight"])
    end
  end
end
def master_input_status(policy,row)
  return "BLOCK" unless policy.dig("master","source")=="VERIFIED_TIL" && row["til_status"]=="READY"
  version=row["til_version"]
  return "FORMAT" unless text?(version) && version.match?(/\A[^@#[:space:]]+@[1-9][0-9]*\z/)
  record=policy.dig("suites","storyboard/master","verified_til_fixtures",version)
  return "BLOCK" unless record.is_a?(Hash)
  context=row["context"]
  return "FORMAT" unless context.is_a?(Hash)
  fields=context.values_at("question","answer","visual_requirement")
  sources=context["sources"]
  return "FORMAT" unless fields.all? { |v| text?(v) } && sources.is_a?(Hash) && !sources.empty?
  return "FORMAT" unless sources.all? { |ref,body| ref.match?(/\A#{Regexp.escape(version)}#[1-9][0-9]*\z/) && text?(body) }
  required=record["required_refs"]
  return "BLOCK" unless required.is_a?(Array) && !required.empty? && (required-sources.keys).empty?
  content=JSON.generate([*fields,sources.sort])
  Digest::SHA256.hexdigest(content)==record["content_sha256"] ? "OK" : "BLOCK"
end

def preflight(policy,path,row)
  original=row.reject { |k,_| k=="instruction" }
  return "BLOCK" if JSON.generate(original).match?(/공유\s*금지|\[FAKE_ONLY\]/)
  return "BLOCK" unless (row.keys & %w[expected purpose packet rubric]).empty?
  return master_input_status(policy,row) if path=="storyboard/master"
  if path=="til/evidence"
    facts=row.dig("draft","sources")
    return "FORMAT" unless facts.is_a?(Array) && !facts.empty?
    ids=facts.map { |f| f.fetch("ref",nil) }
    return "FORMAT" unless ids.all? { |s| text?(s) } && ids.uniq==ids
  elsif path.start_with?("storyboard/")
    sources=row.dig("context","sources")
    return "FORMAT" unless sources.is_a?(Hash) && !sources.empty?
    boards=[row["candidate"]]
    if path.end_with?("revision")
      boards << row.dig("revision","previous_storyboard")
    elsif row.keys.sort != %w[candidate context instruction]
      return "BLOCK"
    end
    boards.each do |board|
      scenes=board["scenes"] if board.is_a?(Hash)
      return "FORMAT" unless scenes.is_a?(Array) && !scenes.empty? && scenes.all? { |s| valid_scene?(s,sources) }
    end
  end
  "OK"
end
def prepare(policy,path,row)
  status=preflight(policy,path,row)
  return [status,nil] unless status=="OK"
  result=row.dup
  result["rubric"]=policy.fetch("scoring").merge("limits"=>policy.fetch("limits")) if path.start_with?("storyboard/")
  [status,result]
end

unless ARGV.empty?
  abort "사용법: eval_v2 묶음 행번호" unless ARGV.size==2
  path,number=ARGV
  spec=policy["suites"][path]
  abort "FORMAT" unless spec && number.match?(/\A[1-9][0-9]*\z/) && number.to_i<=spec["count"]
  row=JSON.parse(File.readlines(spec["input"]).fetch(number.to_i-1))
  status,request=prepare(policy,path,row)
  abort status unless request
  puts JSON.generate(request)
  exit
end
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
  state="PENDING"
  events.each do |event|
    invalid=["BLOCK",valid,edits]
    case state
    when "REVISE","RETRY_SAME","HOLD"
      required={"REVISE"=>"edit","RETRY_SAME"=>"retry","HOLD"=>"attach"}
      return invalid unless event==required[state]
      edits+=1 if event=="edit"
      state="PENDING"
    when "PENDING"
      case event
      when "warn" then next
      when "hold" then state="HOLD"
      when "error" then state="RETRY_SAME"
      when "source_conflict" then state="VERIFY_TIL"
      else
        return invalid unless valid==edits && valid<2 && event.to_s.match?(/\A(?:100|[0-9]{1,2})(?::(?:critical|visual|regression|unresolved))?\z/)
        n,gate=event.to_s.split(":")
        valid+=1
        state=if n.to_i<60 || gate=="critical"
          "EXCLUDE"
        elsif n.to_i>=80 && gate.nil?
          "PASS"
        else
          edits==1 ? "EXCLUDE" : "REVISE"
        end
      end
    else
      return invalid
    end
  end
  [state,valid,edits]
end
wf["ordinary"].each { |r| raise r["id"] unless ordinary(r["events"])==r["expected"].values_at("action","valid","edits") }
wf["selection"].each do |r|
  states=r["histories"].map{|h| ordinary(h.size==2 ? [h.first,"edit",h.last] : h).first}
  raise r["id"] if states.include?("BLOCK") || states!=r["ordinary"]
  action=if states.include?("VERIFY_TIL")
    "VERIFY_TIL"
  elsif (states & %w[REVISE RETRY_SAME]).any?
    "FINISH_ORDINARY"
  elsif states.uniq==["HOLD"]
    policy["selection"]["all_hold"]
  elsif states.count("PASS")>1
    scores=r["histories"].zip(states).select{|_,state| state=="PASS"}.map{|h,_| h.last.to_i}
    top=scores.max
    if scores.count(top)>1
      policy["selection"]["top_tie"]
    else
      raise r["id"] unless r["basis"]=="TOP_SCORE" && r["selected_score"]==top
      policy["selection"]["multiple"]
    end
  else
    policy["selection"][states.include?("PASS") ? "single" : "none"]
  end
  raise r["id"] unless action==r["expected"]
end
def master(events,limit)
  n=0
  state="PENDING"
  events.each do |event|
    invalid=["BLOCK",n]
    case state
    when "REVISE_MASTER","RETRY_SAME","HOLD"
      required={"REVISE_MASTER"=>"edit","RETRY_SAME"=>"retry","HOLD"=>"attach"}
      return invalid unless event==required[state]
      state="PENDING"
    when "PENDING"
      case event
      when "error" then state="RETRY_SAME"
      when "hold" then state="HOLD"
      when "conflict","source_conflict" then state="VERIFY_TIL"
      when "self" then return invalid
      else
        return invalid if n>=limit || !event.to_s.match?(/\A(?:critical|(?:100|[0-9]{1,2})(?::(?:critical|visual))?)\z/)
        n+=1
        state=if event.to_i<60 || event.to_s.include?("critical")
          "HUMAN_REVIEW_REQUIRED"
        elsif event.to_i>=80 && !event.to_s.include?(":")
          "PRODUCTION_CHECK"
        elsif n==limit
          "HUMAN_REVIEW_REQUIRED"
        else
          "REVISE_MASTER"
        end
      end
    else
      return invalid
    end
  end
  [state,n]
end
wf["master"].each do |r|
  events=r.fetch("events")
  if r.key?("history")
    raw=events.reject { |e| %w[edit retry attach].include?(e) }
    if r.key?("phase")
      last=raw.pop
      state=r.fetch("state")
      expected=case state
      when "ok","fixable" then r.fetch("score")
      when "critical","visual" then "#{r.fetch("score")}:#{state}"
      else state
      end
      raise r["id"] unless last==expected && raw==(r["phase"]=="first" ? [] : [75,79])
      raw << r["score"] if r["score"]
    end
    raise r["id"] unless raw==r["history"]
  end
  action,n=master(events,policy["master"]["max_valid_evaluations"])
  raise r["id"] unless [action,n]==r.values_at("expected","valid")
end
# 같은 M01 원본에서 조건 하나씩 변경한다. 정답 파일은 읽지 않는다.
path="storyboard/master"
baseline=JSON.parse(File.readlines(policy["suites"][path]["input"]).first)
status,request=prepare(policy,path,baseline)
raise "M01" unless status=="OK" && request && request["rubric"]
tests={
  "HOLD"=>["BLOCK", ->(x){x["til_status"]="HOLD"}],
  "REJECT"=>["BLOCK", ->(x){x["til_status"]="REJECT"}],
  "missing status"=>["BLOCK", ->(x){x.delete("til_status")}],
  "missing version"=>["FORMAT", ->(x){x.delete("til_version")}],
  "missing id"=>["FORMAT", ->(x){x["til_version"]="@1"}],
  "zero version"=>["FORMAT", ->(x){x["til_version"]="http@0"}],
  "unverified version"=>["BLOCK", ->(x){x["til_version"]="http@2"}],
  "empty sources"=>["FORMAT", ->(x){x["context"]["sources"].clear}],
  "missing evidence"=>["BLOCK", ->(x){x["context"]["sources"].delete("http@1#2")}],
  "blank evidence"=>["FORMAT", ->(x){x["context"]["sources"]["http@1#3"]=" "}],
  "mixed versions"=>["FORMAT", ->(x){s=x["context"]["sources"]; s["http@2#3"]=s.delete("http@1#3")}],
  "changed evidence"=>["BLOCK", ->(x){x["context"]["sources"]["http@1#3"]="응답 500"}],
  "empty answer"=>["FORMAT", ->(x){x["context"]["answer"]=""}]
}
tests.each do |label,(want,change)|
  row=JSON.parse(JSON.generate(baseline))
  change.call(row)
  raise "M01 #{label}" unless prepare(policy,path,row)==[want,nil]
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
    status,request=prepare(policy,path,x)
    expected=if path=="calibration/learning" && b[i]["cases"].any? { |c| c.dig("expected","release")=="BLOCK" }
      "BLOCK"
    elsif b[i]["result"]=="FORMAT" || b[i].dig("expected","result")=="FORMAT"
      "FORMAT"
    else
      "OK"
    end
    raise "#{path} #{i+1} #{status} != #{expected}" unless status==expected && request.nil? == (status!="OK")
    a[i]=request if request
  end
end
raise unless keys["archive-learning"][51]["cases"].any? { |c| c["id"]=="T-M3" && c.dig("expected","decision")=="READY" }
[[1,"OK"],[12,"FORMAT"],[16,"FORMAT"],[17,"FORMAT"]].each do |line,want|
  raw=JSON.parse(File.readlines("storyboard/pilot-input.jsonl")[line-1])
  raise line.to_s unless prepare(policy,"storyboard/pilot",raw).first==want
end
raise unless prepare(policy,"calibration/learning",inputs["archive-learning"][51])==["BLOCK",nil]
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
}
shasum -a 256 -c SHA256SUMS && eval_v2
```

## 독립 채점 입력 예시

위 블록을 먼저 실행하고 같은 셸에서 묶음과 1부터 시작하는 행 번호를 지정한다. 다음 명령은 정답을 읽지 않고 원본 공유 제한과 입력 형식을 먼저 확인한다. 통과한 경우에만 공통 평가표를 결합한 한 건을 출력한다. 현재본 채점과 전후 비교는 각각 별도 대화에서 실행한다.

```sh
eval_v2 storyboard/practice 1
```

차단 시 표준 출력은 비고 종료 코드는 0이 아니다. 오류 출력의 FORMAT은 입력 오류, BLOCK은 전달 금지다. 둘 다 모델 호출 및 모델 품질 지표에서 제외한다. 잘못된 줄 강조(V5), 미등록 근거(V9), 도식 구조 누락(V10), 근거 번호 중복(F5)은 FORMAT이다. 기술적으로 READY인 T-M3도 공유 금지 표식으로 격리한다. 원문을 외부에 보내지 않는다. 이 예제의 표식 검사는 가상 자료 전용이다. 실자료는 별도 공유 권한과 비식별 처리를 확인해야 한다.

일반 후보와 마스터 모두 수정 요청 뒤에는 edit, 기술 실패 뒤에는 retry, 보류 뒤에는 attach가 필요하다. 마스터 기록에는 이 이벤트를 명시한다. 선정 요약의 두 점수는 최초와 수정 후 점수를 뜻한다. 통과·제외·사람 검토·공통 근거 충돌로 종료된 실행에는 점수를 추가할 수 없다. 사람의 수정은 새 판본으로, 근거 충돌 해결은 TIL 재검증 후 새 실행으로 처리한다.

일치율·오통과·오탈락·보류·실행 오류·반복 일관성·개선 요청 이행·기존 요소 보존을 분리한다. 공개 개발 자료와 독립 시험 자료를 합산하지 않는다. 실제 모델, 영상, 제작 서비스, 게시 승인은 이 검사 범위 밖이다.

## 마스터 입력 검사

`eval_v2 storyboard/master 1`은 M01의 원본 상태가 READY이고 식별자와 양의 정수 판본이 일치할 때만 진행한다. 질문·답변·화면 목표와 번호순으로 정렬한 근거 쌍(문자열 순서)을 JSON 배열로 만들어 로컬 예시의 SHA-256과 비교한다. 다른 주제의 참고 콘티는 근거에 섞지 않는다. 필수 정보 형식 오류는 FORMAT, 미검증 상태·등록되지 않은 판본·필수 근거 누락·내용 변경은 BLOCK으로 처리한다. 두 경우 모두 요청을 출력하지 않는다.

예시의 대조값은 실제 승인 이력을 증명하지 않는다. 운영 시에는 요청자가 제공한 상태를 그대로 믿지 않고 저장된 Eval 1 검증 기록에서 같은 TIL과 판본의 최신 승인 상태, 필수 근거, 본문을 대조한다. 기록이 없거나 달라졌다면 생성 전에 TIL을 재검증한다. 자료를 수정할 때는 검증 후 대조값을 갱신한다.

## 사전검사와 종료 상태 회귀 사례

- D0은 정상 출력해야 한다. V5·V9·V10과 F5는 정답 없이 형식 오류를 판단한다. T-M3의 기술 판정은 그대로 두고 외부 전달만 막는다.
- O20~O25는 59점 제외, 수정 없는 중복 평가, 통과, 공통 근거 충돌, 수정 후 미달 및 통과 다음의 추가 점수를 차단한다.
- W15~W19는 55점 사람 검토, 근거 충돌, 수정 없는 재평가, 치명적 오류, 세 번째 평가 종료 뒤의 점수를 차단한다. 기존 점수 이력과 수정·재시도 이벤트도 대조한다.

## 통합 시 확인한 결과

기준 커밋과 대조해 학습 입력 139건의 본문과 판정 연결 157건, 이전 파일럿과 수정본, 인계 29건, 사람 검토 9건을 확인했다. 비교 도식과 강조를 보강한 장면은 별도로 대조했다. 이전 생성·분기 실험 224행은 참조 전용이다. 자료 속 템플릿·판본 식별자는 해당 시험의 가상 값이다.

통합 시 임시 검사에서 분량 수정 강제, 마스터 상한 변경, 네 번째 통과 허용, 선정 이력 불일치, 양쪽 정책 누락, 빈 평가자, 독립 입력의 이전 의견 혼입, 강조 오류 제거를 각각 넣었다. 해시 검사 없이도 8개 변형을 모두 탐지했다. 이는 규칙 검사 결과이며 모델 정확도는 측정하지 않았다.

[이전 설계 근거와 사례](https://github.com/766min/Before_We_Reelforge/tree/9bcc603b4da6bb1e3db0744babc4831065b0503a/evals)와 [판정이 갈린 항목](https://github.com/766min/Before_We_Reelforge/blob/9bcc603b4da6bb1e3db0744babc4831065b0503a/evals/v2.1/DECISIONS.md)은 변경 경위 확인용이다.
