---
schema_version: '1.0'
template_version: '2.2'
source_namespace: 'sample'
document_id: 'TIL-DOC-001'
topic_id: 'docker-volume-lifecycle'
category: 'docker'
title: 'Docker 볼륨과 컨테이너 삭제'
question: '컨테이너를 지우고 다시 만들면 데이터는 어떻게 되나?'
version: 1
previous_draft_ref: null
change_reason: '템플릿 V2.2의 형식을 보여 주는 예시로 최초 작성'
source_refs:
- source_id: 'S01'
  revision: 'sample-1'
  location: '1절'
- source_id: 'S01'
  revision: 'sample-1'
  location: '2절'
source_count: 1
contributors:
- '예시 작성자'
integration_type: single_source
evidence_refs:
- evidence_id: EV-01
  source_id: 'S01'
  revision: 'sample-1'
  location: '1절'
  confirmation_types:
  - document_study
- evidence_id: EV-02
  source_id: 'S01'
  revision: 'sample-1'
  location: '2절'
  confirmation_types:
  - document_study
evidence_types:
- document_study
keywords:
- 'Docker'
- 'named volume'
learning_records:
- source_id: 'S01'
  record: '미기재'
draft_ref: 'docker-volume-lifecycle@draft-1'
normalized_ref: null
overlap: unknown
status: null
created_at: '2026-12-27'
updated_at: '2026-12-27'
---

# 팀 통합 TIL · Docker / Docker 볼륨과 컨테이너 삭제

## 질문 · 컨테이너를 지우고 다시 만들면 데이터는 어떻게 되나?

형식을 보여 주려고 손으로 쓴 예시다. 원문 S01과 작성자는 가상이고, 문서 ID도 실제로 발급한 번호가 아니다. 평가나 콘티 생성에 넣지 않는다.

- 주제 ID(topic_id) · docker-volume-lifecycle
- 문서 ID(document_id) · TIL-DOC-001
- 초안 ID(draft_ref) · docker-volume-lifecycle@draft-1
- 문서 버전(version) · 1
- 출처 유형(integration_type) · single_source · 원문 1개
- 학습일 · 미기재
- 핵심 키워드 · Docker, named volume
- 한 줄 답 · 컨테이너 안에만 쓴 데이터는 컨테이너를 지우면 같이 없어진다. 남길 데이터는 컨테이너 밖 named volume에 둔다. [EV-01, EV-02]
- 자료 유형 · 문서 학습

## 질문이 나온 상황

컨테이너를 멈췄다 켜는 것과 지우고 새로 만드는 것이 데이터에 어떻게 다른지 헷갈리는 상황을 가정했다. 실제 장애 기록은 아니다.

## 팀이 종합한 답

컨테이너에서 새로 쓴 파일은 그 컨테이너의 쓰기 레이어에 들어간다. 같은 컨테이너를 멈췄다 다시 켜면 남아 있지만, 컨테이너를 삭제하면 없어진다. [EV-01]

named volume에 쓴 데이터는 컨테이너를 지워도 남고, 새 컨테이너가 같은 볼륨을 연결해 읽을 수 있다. [EV-02]

### 작동 원리

쓰기 레이어는 컨테이너에 딸려 있어 컨테이너와 함께 지워진다. [EV-01] named volume은 Docker가 컨테이너와 따로 관리한다. [EV-02]

## 적용 조건 및 예외

- 적용 조건 · 파일을 쓴 경로에 볼륨을 연결하지 않았으면 쓰기 레이어에 들어간다. [EV-01]
- 조건이 달라질 경우 · docker compose down은 named volume을 지우지 않지만, -v를 붙이면 Compose 파일에 선언한 named volume까지 지운다. [EV-02]
- 확인된 예외 · external 볼륨은 -v를 붙여도 지우지 않는다. [EV-02]
- 미확인 범위 · 명령을 직접 실행한 기록은 없다. Docker 버전에 따른 차이도 확인하지 않았다.

## 실무 적용 및 판단 기준

- 판단 기준 · 컨테이너를 지우기 전에 남길 데이터가 어느 경로에 있고 그 경로에 볼륨이 연결됐는지 본다.
- 이유 · 연결되지 않은 경로의 파일은 컨테이너와 함께 없어진다. [EV-01]
- 다음 행동 · Compose 파일에서 데이터 경로에 연결한 볼륨 이름을 찾아본다.

### 조건을 바꾼 확인 질문

- 질문 · 지우지 않고 멈췄다 다시 켜면 컨테이너 안에 쓴 파일은 남을까?
- 답 · 남는다. 쓰기 레이어는 컨테이너를 삭제할 때 없어진다. [EV-01]
- 구분 · 설명을 위한 가상 조건

## 원문별 근거와 결론

| 근거 ID | 출처와 위치 | 확인 유형 | 확인 방법과 관찰 사실 | 뒷받침하는 주장과 적용 조건 |
|---|---|---|---|---|
| EV-01 | S01@sample-1·1절 | 문서 학습 | 쓰기 레이어의 수명을 설명한 부분을 읽음 | 볼륨을 연결하지 않은 경로의 파일은 컨테이너를 지우면 없어진다 |
| EV-02 | S01@sample-1·2절 | 문서 학습 | named volume과 docker compose down을 설명한 부분을 읽음 | named volume의 데이터는 컨테이너를 지워도 남는다. -v와 external의 차이를 포함한다 |

### 출처 간 교차 검증 및 남은 쟁점

단일 출처: 독립 교차 검증 미실시

## 콘티 인계용 공통 학습 자료

- topic · 컨테이너를 지우고 다시 만들면 데이터는 어떻게 되나?
- answer · 컨테이너 안에만 쓴 데이터는 컨테이너를 지우면 같이 없어진다. 남길 데이터는 컨테이너 밖 named volume에 둔다.
- visual_requirement · 컨테이너를 지운 뒤 컨테이너 안에 쓴 파일은 없어지고 볼륨에 쓴 파일은 남는다는 차이를 화면만 보고 알 수 있다.
- til_version · TIL-DOC-001@1

| ref | text | 원문 근거 ID |
|---|---|---|
| TIL-DOC-001@1#1 | 컨테이너에서 새로 쓴 파일은 그 컨테이너의 쓰기 레이어에 들어간다. | EV-01 |
| TIL-DOC-001@1#2 | 같은 컨테이너를 멈췄다 다시 켜면 그 파일은 남아 있다. | EV-01 |
| TIL-DOC-001@1#3 | 컨테이너를 삭제하면 쓰기 레이어의 파일도 없어진다. | EV-01 |
| TIL-DOC-001@1#4 | named volume에 쓴 데이터는 컨테이너를 지워도 남고, 새 컨테이너가 같은 볼륨을 연결해 읽을 수 있다. | EV-02 |
| TIL-DOC-001@1#5 | docker compose down은 named volume을 지우지 않는다. -v를 붙이면 Compose 파일에 선언한 named volume까지 지우고, external 볼륨은 지우지 않는다. | EV-02 |

## P01·P02 처리 기록 (시스템 작성)

- P01 · S01@sample-1의 1절과 2절 · 통합할 다른 원문 없음 · 분리한 질문 없음
- 과거 대본 비교(overlap) · unknown · 비교하지 않음
- P02 · 미실시 · 정제본(normalized_ref) 없음

### 통합·정정·보완 이력

변경 없음

### 정제 전후 비교 및 채택 기록 (시스템·평가 담당 작성)

| 항목 | 확인 내용 / 실제 결과 | 근거 ID·원문 위치 또는 감사 기록 참조 |
|---|---|---|
| 수정 전 버전 | S01@sample-1 / docker-volume-lifecycle@draft-1 | S01@sample-1 |
| 최초 사실 판정 | 미실시 | 없음 |
| 수정 요청 | 미실시 | 없음 |
| 보존 목록 | 미실시 | 없음 |
| 수정 후 버전 | 미실시 | 없음 |
| 수정본 단독 사실 판정 | 미실시 | 없음 |
| 수정 요청 이행 | 미실시 | 없음 |
| 기존 사실·조건 보존 | 미실시 | 없음 |
| 새 오류·누락 | 미실시 | 없음 |
| 공유 제한 확인 | 미확정 | 없음 |
| 채택 검토 | 미확정 | 없음 |

- 처리 결과 · 미평가(null) · 미발급 · 해당 없음
