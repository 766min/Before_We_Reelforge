# Before We Reelforge | 파일럿 V1 설계 문서 안내

개발자의 학습 기록(TIL)을 짧은 영상으로 만들고, 사람이 승인한 영상만 Instagram에 예약 게시하는 과정을 다룬다. 전체 흐름과 운영 정책은 [통합 설계](project-architecture.md#전체-아키텍처)에서 확인한다. 현재 구현과 테스트가 필요하면 [작업별 문서](../../docs.md)에서 시작한다.

- 누가 콘티를 고르고 게시를 승인하는지는 [역할과 권한](project-architecture.md#하루-운영-흐름과-권한)과 [판정 예시](graph-design.md#판정-예시)를 함께 본다.
- 실행을 다시 시작할 때는 [복구 설계안](graph-design.md#예외-처리와-재시작-제안)과 [실제 실행 기록](../database.md#실행-기록-보기)을 구분한다.
- 필드 이름과 형식은 [공통 스키마](../schema.md#3-데이터별-항목), 원문과 산출물을 보관하는 위치는 [저장소별 책임](data-storage-schema.md#1-저장소별-책임)에서 찾는다.

| 문서 | 주제 | 주요 내용 |
|---|---|---|
| [project-architecture.md](project-architecture.md) | 전체 아키텍처와 운영 정책 | 프로젝트 목표, LLM 배정과 환경변수, 시스템 연동, 하루 운영 흐름, 역할과 권한, 미결정 사항 |
| [data-storage-schema.md](data-storage-schema.md) | 데이터 저장과 추적 | 저장소별 책임, 데이터 관계도(ERD), 원문과 산출물의 버전 관리, 동기화와 복구 |
| [state-design.md](state-design.md) | 노드별 입력과 출력 | state.py 설명, 각 단계가 읽고 기록하는 값, 후보별 평가와 승인 기록, 중단 후 재개에 필요한 상태 |
| [graph-design.md](graph-design.md) | 실행 순서와 분기 | graph.py 설명, 실행 흐름도, 점수별 콘티 선정 예시, 사람의 검토 시점, 실패 시 재시작 경로 |

2026년 12월 24일 기준으로 **확정**, **V1 유지**, **제안**, **미결정**을 구분했고, 2026년 12월 28일 `dev`의 PR #81 공통 계약, PR #82 수정 콘티 선정 규칙, `0001`~`0013` 마이그레이션을 대조 반영했다. 코드 블록은 구현 검토용이다. 저장 구조의 상세 정의는 data-storage-schema.md에서 관리한다. 원문 이름은 출처 표시이며 열람에 별도 파일이 필요하지 않다.

## 팀 검토 항목

- [PR #81](https://github.com/766min/Before_We_Reelforge/pull/81)로 공통 계약(`src/reelforge/contracts/`: `SourceRef`, `DocumentRef`, `StoredTil`, `TilAdoption`, `OriginalComparison`, `SelectionRecord`, `VideoRef`, `PublicationRequest`, `Approval`, `PublicationState`, `TransmissionCheck`, `RefinementBatch`)이 `dev`에 들어갔고, 물리 스키마는 `0001`~`0013` SQL 파일로 만들었다. 예외 선택 범위 등 남은 팀 확인은 [공통 스키마 8절](../schema.md#8-확인이-필요한-내용)에서 다룬다. 원문과 최초 정제본의 자동 비교([#99](https://github.com/766min/Before_We_Reelforge/issues/99))는 아직 미구현이라 정상 TIL도 현재는 관리자 확인(`H00`)을 기다린다.
- [콘티 흐름 문서 v17](../storyboard/flow-nodes-state.md)에 수정 횟수, 마스터 재시도 상한, [PR #82](https://github.com/766min/Before_We_Reelforge/pull/82) 수정 콘티 우선 제작, 보류·상한 대기와 마스터 차단 조건이 반영돼 있다. 마스터 점수 미달 예외 허용 여부와 일부 보류(`S06`)의 최종 정책은 팀 확인이 남았다.
- Notion·Drive의 저장 위치와 [TIL V2.2 계약](https://github.com/766min/Before_We_Reelforge/pull/55)의 문서 ID, 판본, 근거 참조를 대조한 결과는 [저장 항목 대조표](../BEF-34-storage-mapping.md)에 있다.
