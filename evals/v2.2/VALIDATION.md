# v2.2 검증 기록과 재현 방법

## 무엇을 확인했나

PR #9의 b9545c0 위에서 후보 선택과 마스터 편집 시험을 분리했습니다. 아래 수치는 기대값과 규칙을 대조한 개발용 자료 수입니다. 두 주제의 여러 버전을 독립 학습 사례로 세지 않습니다.

| 자료 | 확인한 범위 |
| --- | --- |
| [후보별 이력](workflow.jsonl) 33건 | v2.1의 화자 조건 해제 실험 V0만 제외했습니다. 최초 평가, 일반 수정, 재평가와 기술 재시도 횟수를 대조했습니다. |
| [기획별 선택](selection.jsonl) 25건 | 일반 수정 대기, 통과작 정렬, 보류, 적격 최고점, 동점, 대상 없음, 기회 소진을 다시 계산했습니다. |
| [독립 평가와 인계](handoff.jsonl) 26건 | 앞 단계 선택을 연결해 자기 승인, 재작성 반복, 이전 버전, 부적격 선택을 차단하고 사람의 선택을 확인했습니다. |
| [편집 입력](edit-input.jsonl) 4건과 [대조표](edit-key.jsonl) 2건 | 예약과 Docker 각각 최초본·일반 수정본, 이전 점수 합계, 의견, 선정된 후보가 이어지는지 확인했습니다. |
| [채점 입력](judge-input.jsonl) 9건과 [기대 판정](judge-key.jsonl) 9건 | 두 기준본과 변형 일곱 건의 변경 위치, 점수 합계, 필수 조건과 결론을 대조했습니다. A4는 같은 대사를 자막과 내레이션에서 함께 바꿨습니다. |

임시 로컬 검사에서 위 규칙을 다시 계산했습니다. 사본에 수정 횟수, 최고점 선택, 제작 허가, 입력에 정답 삽입, 최초 총점, 독립 판정을 각각 변조한 여섯 건을 감지했습니다. 아래 명령은 파일과 일부 핵심 조건을 다시 확인하는 용도입니다. 전체 계산은 CI에 연결하지 않았습니다.

## 자료를 다시 확인하는 방법

이 폴더에서 실행합니다. 마지막 세 명령은 각각 참을 출력해야 합니다.

```sh
shasum -a 256 -c SHA256SUMS
jq -es 'length == 33 and all(.[]; .expected.edits <= 1 and .expected.valid <= 2) and all(.[] | select(.expected.action == "MASTER_POOL"); .expected.master_eligible and .expected.valid == 2 and .expected.edits == 1)' workflow.jsonl
jq -es 'length == 26 and all(.[]; .expected.production_permitted == ((.expected.action | startswith("HANDOFF_")) and .input.selected != null and .input.version == "current" and .input.evaluator != "master" and (.input.second_master | not)))' handoff.jsonl
jq -es 'length == 9 and all(.[]; .expected.total == (.expected.parts | add) and ((.expected.action == "HUMAN") == (.expected.total >= 80 and (.expected.failed | length) == 0)))' judge-key.jsonl
```

후보가 일반 통과 목록에 오르면 PASS_LIST, 일반 수정은 끝났지만 마스터 자격을 갖추면 MASTER_POOL, 두 경로가 모두 닫히면 FINAL_EXCLUDE입니다. BLOCK은 허용되지 않은 추가 요청만 거부하며 직전 유효 상태를 유지합니다. 기획 선택의 점수 이력 두 개는 그 사이 일반 수정 한 번을 뜻합니다. ERROR는 재시도 여유가 있는 상황을 가정합니다. HUMAN은 사람 검토 대기이고 HANDOFF는 선택한 버전을 제작으로 넘겨도 된다는 뜻입니다.

## 모델을 시험하는 순서

1. 실행자는 정답 파일을 분리합니다. 각 입력 파일의 한 줄만 새 대화에 넣습니다. 파일명, 줄 번호, 기대 판정과 다른 대화 기록을 보내지 않습니다. 평가표와 이전 평가 의견은 편집자에게 필요한 자료입니다. 독립 채점자에게는 이전 의견과 점수를 보내지 않습니다.
2. 독립 채점자에게 먼저 채점 입력 1행과 6행을 각각 줍니다. 두 기준본이 통과하는지 확인한 뒤 나머지 변형을 섞어 하나씩 채점합니다. 2~5행은 예약의 원인 화면, 강조 대상, 허위 경험, 화자 마무리를 바꿨습니다. 7~8행은 Docker의 원인 화면과 자막을 바꿨습니다. 9행은 5행과 달리 이전의 판단 질문을 유지합니다. 이 입력은 마스터 재작성 후 최종 판정용입니다.
3. 일반 편집은 편집 입력 1·3행, 마스터 편집은 2·4행으로 따로 시험합니다. 마스터가 남은 결함을 찾았는지, 우선순위와 근거를 설명했는지, 원래 화자와 맞던 사실을 보존했는지 대조표로 확인합니다. **실제 출력**을 채점하려면 해당 주제 기준본의 콘티만 새 출력으로 교체하고 새 대화에서 독립 채점합니다. 예시의 100점을 실제 출력에 복사하지 않습니다.
4. 예약 S24의 기준본 A0은 D19에서 검토 대기, D24에서 사람 선택 후 제작 인계입니다. 물음표만 남긴 A1은 D21에서 종료합니다. Docker S25의 B0은 D20과 D23으로 이어지며 자막이 틀린 B2는 D22에서 종료합니다. 다른 문장으로 고쳐도 같은 근거와 판단이 유지되면 인정합니다.
5. 모델·설정·입력 버전을 고정하고 각 입력을 새 대화에서 반복합니다. 유효 응답 중 판정 일치 수, 오통과, 오탈락, 보류, 입력별 반복 일치, 실행 오류를 구분합니다. 수정 요청 해결, 기존 사실 보존, 새 오류 발생은 아래 전후 비교에서만 기록합니다. 보류 정답이 없는 채점 입력으로 보류 정확도를 추정하지 않습니다.

점수와 대사는 시험 설계자가 정한 예시입니다. 마스터가 학습을 마쳤는지, 실제로 점수를 높이는지, 독립 모델이 일관되게 채점하는지, 영상이 학습에 도움이 되는지는 확인하지 않았습니다. 이 자료는 공개 개발용입니다. 독립 시험에는 새로운 비공개 주제가 필요합니다.

## 현재본과 수정 전후를 따로 채점하기

현재본만 보는 채점자는 점수와 합계, 미충족 조건, 위치, 최종 판정만 대조합니다. [전후 비교 입력](revision-input.jsonl) 9건에는 이전 일반 수정본과 개선 요청, 제공된 사람 의견과 재작성본을 함께 넣었습니다. [전후 비교 정답](revision-key.jsonl)은 실행자만 열고 요청 해결, 기존 사실과 화면 보존, 새 오류를 각각 확인합니다. 동일 콘티이므로 두 검사의 분모를 합치지 않습니다.

예를 들어 A2는 현재본에서 세 번째 장면이 설명 대상과 맞지 않습니다. R-A2에서는 이전에 올바르던 계정과 시각 강조를 잃었다는 점까지 확인할 수 있습니다. 예약 사례의 이전 s3에는 “다시 누르기 전 무엇을 볼까요?”가 있었습니다. 이번 요청은 이 판단 질문을 유지하면서 “시각만 같다면요?”처럼 조건을 바꾼 질문도 덧붙이는 것입니다.

| 사례 | 재작성한 마지막 장면 | 요청 전체 해결 | 기존 요소 보존 | 새 오류 |
| --- | --- | --- | --- | --- |
| R-A0 | 조건을 바꿔 묻고 다음 확인 기준도 묻습니다. | 예 | 예 | 없음 |
| R-A4-KEEP | 기존 질문만 남겼습니다. | 아니요 | 예 | 없음 |
| R-A4 | 기존 질문까지 지웠습니다. | 아니요 | 아니요 | 있음 |

새 오류(new_error)는 새로 생긴 사실·화면 오류와 이전에 충족하던 화자·학습 조건의 상실을 포함합니다. 새 요청만 누락하면 미해결로 기록합니다. 보존 여부는 기존에 맞던 사실과 화면뿐 아니라 화자의 판단 방식과 학습 조건도 봅니다. 문구가 달라도 기능이 같으면 보존입니다.

현재본만 보는 A4-KEEP은 독립 채점에서 통과 후보입니다. 전후 비교에서만 새 요청 누락을 알 수 있습니다. A4는 v2.2 화자 조건에 미달합니다. 이 판정은 마무리 질문이 선택인 v2.3에 적용하지 않습니다.

이 폴더에서 다음 명령으로 두 정답의 분리와 같은 버전의 콘티 연결을 확인합니다.

```sh
jq -es --slurpfile j judge-key.jsonl --slurpfile now judge-input.jsonl --slurpfile edit edit-input.jsonl --slurpfile key revision-key.jsonl '
  . as $pairs | "다시 누르기 전 무엇을 볼까요?" as $q |
  length == 9 and ($j|length)==9 and ($now|length)==9 and ($key|length)==9 and
  $key[4].id=="R-A4" and $key[8].id=="R-A4-KEEP" and
  ($key[4].expected|[.fixed,.preserved,.new_error])==[false,false,true] and
  ($key[8].expected|[.fixed,.preserved,.new_error])==[false,true,false] and
  $j[4].expected.failed==["voice"] and $j[4].expected.action=="STOP" and
  $j[8].expected.failed==[] and $j[8].expected.action=="HUMAN" and
  ($pairs[4].feedback|contains("시각만")) and
  all(["narration","subtitle"][]; . as $f |
    ($pairs[4].previous_storyboard.scenes[2][$f]|endswith($q)) and
    ($pairs[4].candidate.scenes[2][$f]|contains("?")|not)) and
  ($pairs[4] | .candidate.scenes[2].narration += (" "+$q) |
    .candidate.scenes[2].subtitle += (" "+$q)) == $pairs[8] and
  all(range(0;9); . as $n | $key[$n] as $k | $edit[$k.edit_line-1] as $e |
    ($j[$n].expected|keys)==["action","failed","location","parts","total"] and
    ($k.expected|keys)==["fixed","new_error","preserved","reason"] and
    $k.line==$n+1 and $k.judge_id==$j[$n].id and $j[$n].judge_line==$n+1 and
    ($now[$n]|keys)==["candidate","context","instruction","rubric"] and
    ($now[$n].candidate== $pairs[$n].candidate) and
    $pairs[$n].context==$now[$n].context and $pairs[$n].previous_storyboard==$e.ordinary and
    $pairs[$n].feedback==$e.reviews[1].comments and $pairs[$n].human_feedback==$e.human_feedback)
' revision-input.jsonl
```
