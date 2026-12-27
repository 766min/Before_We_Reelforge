# 작업별 문서 찾기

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
| 게시 예약 결과 확인 | [Buffer 호출](docs/buffer.md#코드에서-쓰기) | [어댑터](src/adapters/buffer.py) · [예약 테스트](tests/adapters/test_buffer.py) | 결과가 불명확하면 [실행 기록](docs/database.md#실행-기록-보기) | 예약·게시 시각 구분과 확인이 필요한 상태 |
| 음성 생성이 멈춘 원인 확인 | [멈추는 경우](docs/voice.md#멈추는-경우) | [음성 단계](src/reelforge/voice_node.py) · [음성 테스트](tests/test_voice_node.py) | 재시도 전 [비용과 보관](docs/voice.md#비용과-보관) | 시간표 허용 조건과 재시도 기준 |
| 콘티와 음성으로 영상을 만들거나 멈춘 원인 확인 | [영상 만들기](docs/video.md) | [영상 어댑터](src/adapters/video.py) · [영상 테스트](tests/adapters/test_video.py) | 자막 시각이 맞지 않으면 [음성 단계](docs/voice.md) | 화면 한계, 규격과 아직 정하지 않은 항목 |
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
