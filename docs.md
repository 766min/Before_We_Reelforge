# 작업별 문서 찾기

## V1 작업 범위와 담당 (2026-12-27)

V1에서는 다음 흐름을 목표로 한다. 정상 흐름에서는 정제된 TIL을 사람이 매번 검수하지 않는다. 원문 근거와 공유 조건을 자동으로 확인한 뒤 채택된 정제본에 페르소나를 적용해 화자별 콘티를 만든다. 각 콘티를 평가하고, 개선이 필요한 콘티는 평가 결과에 따라 수정·재평가한다. 선정된 콘티로 영상을 만든 뒤 사람이 완성 영상을 확인한다.

| 단계 | 작업 범위와 담당 | 확인할 곳 |
|---|---|---|
| TIL 수집·정제 | [#104]는 대주제별로 원문을 정제하고 평가 근거를 채택 단계에 전달한다. [#99]의 원문과 첫 정제본 자동 비교는 kssk3님이 맡는다. [#86]은 최신 평가(READY·CLEAR), 모든 원문의 공유 허용, 판본·파일 해시·근거 일치 등 필수 검사를 먼저 한다. 실패하면 관리자도 채택할 수 없다. 검사 후 원문 비교를 통과하고 반려 이력이 없으면 자동 채택한다. 비교 결과가 없거나 불확실할 때, 누락·새 오류가 의심될 때, 반려 이력이 있을 때, 또는 새 실행에서 다시 정제한 `v2` 이상 판본(`revision` 없음, 이전 판·초기 판본 모두 `CLEAR`)일 때는 이전 실행의 원문 비교로 자동 채택하지 않고 관리자가 확인한다. **자동 채택 후** 같은 실행에서 같은 판본을 다시 평가하거나 채택 근거가 바뀌면 필수 검사를 통과해도 [관리자가 다시 확인한다](docs/architecture/graph-design.md#til-채택과-관리자-확인). | [채택 결정](docs/schema.md#til-채택-결정) · [채택 단계](src/reelforge/adoption_node.py) |
| 콘티 생성·개선·선정 | [#105]에서 정제본을 화자별 콘티로 만들고 [#18]에서 평가 이력과 제작 인계 조건을 확인한다. 최초 통과작 중 단독 최고점은 자동 선정하고 최고점 동점은 팀장이 고른다. 일반 후보가 탈락해 통과작이 없으면 [#122]의 마스터 경로로 넘어간다. | [평가와 개선](evals/README.md) · [분기 예시](docs/architecture/graph-design.md#판정-예시) |
| 이용자·관리자 화면 | 766min님이 [이용자 화면 #45](https://github.com/766min/Before_We_Reelforge/issues/45)과 [관리자 화면 #46](https://github.com/766min/Before_We_Reelforge/issues/46)을 모두 맡는다. | [로그인과 권한](docs/login.md) · [콘티 제작 차단 안내](docs/selection-reasons.md) |
| 완성 영상 확인·예약·게시 | [#103]은 판본별 결정과 게시 결과 저장, [#47]은 승인한 영상의 예약과 게시 결과 확인을 다룬다. 영상 승인과 예약 운영은 팀장 역할(ADMIN)을 가진 사용자가 담당한다. 현행 권한상 팀원(USER)도 품질 검사를 통과한 영상을 승인하고 게시 시각을 정할 수 있다. 재제작·콘티 수정 요청·폐기는 팀장만 가능하다. | [역할별 처리](src/reelforge/graph.py) · [권한 표](docs/schema.md) |

### 콘티 선정과 제작의 경계

- **최초 선정** — 현재 그래프는 통과작 없이 탈락한 후보가 한 편 이상이면 마스터를 호출한다. 일부 보류와 탈락이 섞인 경우의 정책은 논의 중이다. 모든 후보가 근거 부족으로 보류된 경우에는 [입력 자료부터 확인한다](docs/storyboard/flow-nodes-state.md).
- **팀장이 수정을 요청한 일반 콘티** — 수정본이 통과하면 다른 후보와 점수를 다시 비교하지 않고 그 수정본으로 제작한다. 최종 탈락하고 다른 통과작이 있으면 팀장이 그중에서 고를 수 있다. 공유 금지와 필수 조건 위반은 팀장도 우회할 수 없다.
- **마스터도 미달한 경우** — [12월 24일 회의 결정을 옮긴 #35](https://github.com/766min/Before_We_Reelforge/issues/35)에는 관리자가 한 편을 골라 제작한다고 적혀 있다. [현재 그래프 테스트](tests/test_graph.py#L318-L331)는 팀장의 선택과 사유를 기록한 뒤에도 제작을 차단한다(`BLOCK`, `HELD`). [점수만 미달한 경우의 예외 범위](docs/storyboard/flow-nodes-state.md#아직-안-정한-것)는 아직 미정이다.

[#104]: https://github.com/766min/Before_We_Reelforge/issues/104
[#99]: https://github.com/766min/Before_We_Reelforge/issues/99
[#86]: https://github.com/766min/Before_We_Reelforge/issues/86
[#105]: https://github.com/766min/Before_We_Reelforge/issues/105
[#18]: https://github.com/766min/Before_We_Reelforge/issues/18
[#122]: https://github.com/766min/Before_We_Reelforge/issues/122
[#103]: https://github.com/766min/Before_We_Reelforge/issues/103
[#47]: https://github.com/766min/Before_We_Reelforge/issues/47

## 작업별 참고 자료

질문과 가장 가까운 행의 첫 문서에서 시작하세요. 현재 동작은 같은 행의 구현과 테스트에서 확인하세요. 변경이 다른 단계에 영향을 주거나 근거가 서로 다를 때만 관련 문서를 더 읽으세요.

| 하려는 일 | 먼저 읽을 곳 | 구현과 테스트 | 더 읽을 때 | 변경 시 갱신할 내용 |
|---|---|---|---|---|
| 중단된 실행에서 어떤 결정을 반영했는지 확인 | [실행 기록 보기](docs/database.md#실행-기록-보기) | [runs.py](src/reelforge/runs.py) · [기록 테스트](tests/test_run_records.py) | 응답 누락과 충돌은 [응답 복구 기준](docs/schema.md#실행-이력과-응답-복구), 재시작과 중복 예약은 [재개 테스트](tests/test_runs.py), 상태 설계는 [중단과 재개 제안](docs/architecture/state-design.md#중단과-재개-제안) | 실행 기록의 해석, 누락 복구 조건과 중복 방지 사례 |
| 최초 콘티 선정과 동점 처리 확인 | [판정 예시](docs/architecture/graph-design.md#판정-예시) | [최초 분기 aggregate · 관리자 선택 select](src/reelforge/graph.py) · [분기 테스트](tests/test_graph.py) | 평가와 분기가 다르면 [선정 대조 테스트](tests/evaluation/test_selection.py)와 [제작 인계 조건](docs/architecture/graph-design.md#평가와-제작-인계의-경계) | 단독 최고점·동점·필수 조건 탈락 예시와 선택 가능 후보 |
| 관리자가 수정을 요청한 콘티를 다시 평가 | [수정과 제작 인계](evals/README.md#수정과-제작-인계) | [그래프](src/reelforge/graph.py) · [평가 흐름 테스트](tests/evaluation/test_workflow.py) | 재선정이나 보류가 생기면 [전체 흐름](docs/storyboard/flow-nodes-state.md) | 수정 횟수, 보류 시점과 제작 인계 조건 |
| 로그인 후 API 접근이 거절되는 이유 확인 | [다른 API에 붙이기](docs/login.md#다른-api에-붙이기) | [권한 검사](src/reelforge/auth.py) · [로그인 테스트](tests/test_login.py) | 승인 대기는 [가입 승인하기](docs/login.md#가입-승인하기), Google 리디렉션 오류는 [로그인 앱 포트와 콜백 설정](docs/login.md#구글-로그인-설정), 로그인 자체가 실패하면 [API](docs/login.md#api) | 필요한 역할, 응답 코드와 승인 절차 |
| TIL 채택과 평가 결과 구분 | [원문과 정제본 판정](evals/README.md#1-원문을-먼저-판정하고-고친-글은-다시-읽는다) | [채택 단계](src/reelforge/adoption_node.py) · [채택 테스트](tests/test_adoption_node.py) | 입력 형식이 바뀌면 [TIL 계약](docs/til/README.md)과 [채택 계약](src/reelforge/contracts/adoption.py) | 원문 근거, 정제본 판본과 승인·반려 사례 |
| 필드와 판본 규칙 확인 | [데이터별 항목](docs/schema.md#3-데이터별-항목) | [공통 계약](src/reelforge/contracts/) · [계약 테스트](tests/contracts/) | 식별자는 [ID와 버전](docs/schema.md#2-id와-버전-규칙), 합의 여부는 [미정 항목](docs/schema.md#8-확인이-필요한-내용) | 필드 정의, 생산·소비 단계와 [검증 사례](docs/schema.md#7-구현할-때-필요한-테스트) |
| DB 표 추가·변경 | [표를 추가하거나 바꾸기](docs/database.md#표를-추가하거나-바꾸기) | [적용 순서](src/adapters/migrate.py) · [마이그레이션 테스트](tests/adapters/test_migrate.py) | 기존 DB의 `0008` 적용 전 [응답 순번 중복 확인](docs/database.md#응답-순번-중복-확인), 저장 위치까지 바뀌면 [저장 위치](docs/schema.md#1-저장-위치) | 새 파일과 적용 방법, 필드 계약. dev에 병합한 SQL은 보존 |
| Drive 파일이나 Notion 행의 중복 저장 조사 | [Drive 호출](docs/drive.md#코드에서-쓰기) 또는 [Notion 호출](docs/notion.md#코드에서-쓰기) | [저장 처리](src/adapters/save_once.py) · [저장 테스트](tests/adapters/test_save_once.py) | 저장소 간 필드가 다르면 [저장 항목 대조표](docs/BEF-34-storage-mapping.md) | 재시도 시 기존 항목을 찾는 기준과 저장 위치 |
| MCP 호출이 왜 실패했는지 확인 | [MCP 호출 실패 기록](docs/mcp-diagnostics.md) | [진단 기록](src/adapters/mcp_log.py) · [진단 테스트](tests/adapters/test_mcp_log.py) | 실패 분기와 재시도는 [호출 처리](src/adapters/mcp_call.py) | 도구·코드 목록과 로그 항목 |
| 게시 예약 결과 확인 | [Buffer 호출](docs/buffer.md#코드에서-쓰기) | [어댑터](src/adapters/buffer.py) · [예약 테스트](tests/adapters/test_buffer.py) | 결과가 불명확하면 [실행 기록](docs/database.md#실행-기록-보기) | 예약·게시 시각 구분과 확인이 필요한 상태 |
| 음성 생성이 멈춘 원인 확인 | [멈추는 경우](docs/voice.md#멈추는-경우) | [음성 단계](src/reelforge/voice_node.py) · [음성 테스트](tests/test_voice_node.py) | 재시도 전 [비용과 보관](docs/voice.md#비용과-보관) | 시간표 허용 조건과 재시도 기준 |
| 페르소나 누락이나 화면 넘침으로 멈춘 실행 다시 잇기 | [멈춘 실행 다시 잇기](docs/video.md#멈춘-실행-다시-잇기) | [복구 API](src/reelforge/recovery_api.py) · [재개 테스트](tests/test_resume_stage.py) | 다른 오류로 멈췄으면 [실행 기록](docs/database.md#실행-기록-보기) | 다시 돌릴 수 있는 오류와 확인 조건 |
| 콘티와 음성으로 영상을 만들거나 멈춘 원인 확인 | [영상 만들기](docs/video.md) | [영상 단계](src/reelforge/video_node.py) · [영상 어댑터](src/adapters/video.py) · [단계 테스트](tests/test_video_node.py) · [영상 테스트](tests/adapters/test_video.py) | 자막 시각이 맞지 않으면 [음성 단계](docs/voice.md) | 화면 한계, 규격과 아직 정하지 않은 항목 |
| 콘티 AI에 지시와 원문이 어떻게 전달되는지 확인 | [지시와 자료를 나눠 보내기](docs/hidden-instructions.md#지시와-자료를-나눠-보내기) | [콘티 생성](src/storyboard/generate.py) · [AI 어댑터](src/adapters/llm.py) · [전송 검사](src/reelforge/storyboard_preflight.py) · [역할 테스트](tests/adapters/test_storyboard_roles.py) | 따르지 않는지의 확인 범위는 [원문에 숨긴 지시 시험](docs/hidden-instructions.md) | 메시지 역할, 검사하는 글과 보내는 글의 일치 |
| 프롬프트 버전 변경 | [고치고 시험하기](docs/prompts.md#고치고-시험하기) | [프롬프트](src/adapters/prompts.py) · [버전 테스트](tests/adapters/test_prompts.py) | 추적 항목도 바뀌면 [보내는 것](docs/tracing.md#보내는-것) | 승인한 버전과 추적 항목 |

시스템 경계는 [아키텍처](docs/architecture/README.md), 작업 순서와 필수 검사는 [기여 규칙](CONTRIBUTING.md)을 따르세요. 다른 담당자의 문서는 변경이 필요한 부분을 담당자에게 알리세요.

## 작성과 인계

| 작업 | 시작할 문서 | 다음에 확인할 내용 |
|---|---|---|
| TIL 작성 | [작성 순서](docs/til/README.md#작성-순서) · [양식](docs/til/til-template-v2.2.md) | [승인된 판본과 전달 값 대조](docs/til/til-template-v2.2-handoff.md#전달-전-대조) |
| 콘티 작성 | [콘티 템플릿](docs/storyboard/파일럿_콘티_템플릿.md) · [작성 예시](docs/storyboard/파일럿_콘티_입출력예시.md) | [아직 정하지 않은 예외](docs/storyboard/flow-nodes-state.md#아직-안-정한-것) |
| 평가 사례 검증 | [팀 평가 기준](evals/TEAM-EVALUATION.md) · [검증 명령](evals/v2/VALIDATION.md#재현-명령) | [기대 판정의 근거](evals/v2/INSIGHTS.md) · [실제 검증 결과](evals/v2/VALIDATION.md#통합-시-확인한-결과) |
| 변경 제안 | [기여 규칙](CONTRIBUTING.md#작업-순서) · [이슈 작성 절차](docs/issue-workflow.md#이슈-만들기) | [PR 작성 기준](CONTRIBUTING.md#pr) · [병합 후 확인](docs/issue-workflow.md#머지한-뒤-확인) |

## 설계와 운영 자료

- [프로젝트의 목표](docs/problem.md)와 [전체 설계](docs/architecture/project-architecture.md#전체-아키텍처)에서 각 단계의 책임을 확인하세요. [실행 순서](docs/architecture/graph-design.md), [단계별 상태](docs/architecture/state-design.md), [저장소별 책임](docs/architecture/data-storage-schema.md#1-저장소별-책임)은 필요한 부분만 찾아보세요. 설계의 제안과 미결정 항목은 구현 여부를 따로 확인하세요.
- 평가 규칙은 [팀 평가 기준과 사례](evals/README.md), [v2 정책과 데이터 목록](evals/v2/evaluation.yaml), [검증 절차](evals/v2/VALIDATION.md)를 참고하세요. [실행 예시](docs/evaluation-examples.md)에는 평가 요청부터 수정 전후 비교와 제작 인계까지의 코드가 있습니다.
- 처음 설정할 때는 [DB 준비](docs/database.md#준비), [Google 로그인 설정](docs/login.md#구글-로그인-설정), [알림 설정](docs/slack.md#준비), [AI 호출 기록](docs/tracing.md#켜는-방법), [음성 합성](docs/voice.md#설정) 중 필요한 항목을 선택하세요.

## 문서를 고칠 때

- 동작·설정·사용법을 바꾼 PR에서 해당 설명과 예시를 갱신하세요. 문서 경로나 제목이 달라지면 이 표와 그 절을 가리키는 링크도 확인하세요.
- 설계 제안이나 당시 검증 결과를 현재 동작으로 단정하지 마세요. 합의가 필요한 내용은 해당 문서의 미결 항목에 남기고, 구현 여부는 코드와 테스트에서 확인하세요.
- 소개가 바뀌면 [영어 소개](README.md)와 [한국어 소개](README.ko.md)를 함께 고치세요. 예시와 구현 세부 사항은 해당 주제 문서에 두세요.
