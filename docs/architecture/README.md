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

2026년 12월 24일 기준으로 **확정**, **V1 유지**, **제안**, **미결정**을 구분했다. 코드 블록은 구현 검토용이다. 저장 구조의 상세 정의는 data-storage-schema.md에서 관리한다. 원문 이름은 출처 표시이며 열람에 별도 파일이 필요하지 않다.

## 팀 검토 항목

- [BEF-28 공통 스키마 제안](https://github.com/766min/Before_We_Reelforge/pull/50)과 실행 설정, 원문 참조, 후보 판본의 식별 방식을 맞춘다. 물리 스키마는 담당자와 협의한다.
- BEF-29에서 V1 흐름 문서를 갱신할 때 [콘티 흐름과 State 초안](../storyboard/flow-nodes-state.md)의 수정 횟수, 마스터 재시도 상한과 관리자 선택 후 제작 조건을 함께 검토한다.
- Notion·Drive의 저장 위치와 [TIL V2.2 계약](https://github.com/766min/Before_We_Reelforge/pull/55)의 문서 ID, 판본, 근거 참조를 대조한 결과는 [저장 항목 대조표](../BEF-34-storage-mapping.md)에 있다.
