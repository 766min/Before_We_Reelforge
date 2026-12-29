# Before We Reelforge | 파일럿 V1 통합 설계

2026-12-24 KST · 설계 기준일 (2026-12-28 PR #81·#82 및 `0001`~`0013` 대조 반영) · 구현 완료 여부는 [작업별 문서](../../docs.md)의 코드와 테스트로 별도 확인

개발자 세 명의 학습 기록(TIL)에서 하나의 질문과 답을 추출하고, 서로 다른 캐릭터가 설명하는 짧은 영상 한 편을 만든다. 편집자는 원문 근거와 후보별 평가를 비교할 수 있어야 한다. 테스트 Instagram에는 사람이 확인한 영상만 예약한다.

| 설계 질문 | 상세 문서 |
|---|---|
| 원문에서 게시물까지 어떤 버전을 추적하는가? | 데이터와 저장소 [data-storage-schema.md](data-storage-schema.md) |
| 각 노드는 무엇을 읽고 남기는가? | 노드별 상태 계약 [state-design.md](state-design.md) |
| 어디서 분기하고 사람의 결정을 기다리는가? | 실행 그래프와 복구 [graph-design.md](graph-design.md) |

## 해결하려는 문제

여러 사람이 같은 주제를 기록하면 출처와 표현이 뒤섞이기 쉽다. 원문 근거를 유지한 채 화자별 설명을 비교하고, 검토자가 선택한 대본과 승인한 영상이 실제 게시물까지 이어지는지 추적한다. 모델은 내용을 생성·평가하고, 실행기는 분기와 중복 방지를 맡으며, 게시 권한은 사람의 승인에 묶는다.

## 결정 기준

> **원문** · `PROJECT_CONTEXT.md` 「제작 흐름과 결정 근거」 · `v1-workflow.md` 1절 · `2026-12-24-meeting.md` 1·4절. 회의록 3절에 남았던 경계값은 12/24 서인의 후속 답변 “80점 포함이야”로 확정했다.

**확정**은 12/24 회의 결정과 이후 서인의 80점 포함 확인이다. **V1 유지**는 이번 결정과 충돌하지 않는 기존 설계다. **제안**은 구현 검토안이며 **미결정**은 팀 합의가 더 필요한 항목이다. 네 문서에 같은 구분을 적용한다.

## 전체 아키텍처

> **원문** · `architecture.md` 「연결 방식」 · `v1-workflow.md` 1·3절 · `2026-12-24-meeting.md` 1·2절 · `Before-We-ReelForge-LLM.md` 1·2절 · `reelforge-data-storage-schema-v1.1.md` 1·4절. 구성도는 이 자료들을 종합해 새로 그렸다.

~~~mermaid
flowchart LR
  U[이용자와 관리자] --> UI[업로드 · 검토 · 예약 UI]
  UI -->|Markdown| D[Google Drive]
  UI -->|저장한 시각 선택값| A[APScheduler]
  A --> G[LangGraph]
  UI -->|선택 · 승인 · 재처리| G
  G <--> D
  G <--> N[Notion 상태와 행 링크]
  G <--> L[TIL 정제 · 콘티 생성 · 독립 평가]
  G --> M[음성 · 시각 자료 · 영상 렌더링]
  M -->|검수본| G
  G -.-> P[PostgreSQL 실행 기록 제안]
  G --> S[Slack 알림]
  G -->|H02 승인 후| B[Buffer MCP]
  B --> I[테스트 Instagram]
~~~

화살표는 논리적 데이터 흐름이다. 화면에서 외부 서비스에 직접 접근하는 방식은 확정하지 않았다.

**확정** — V1은 Markdown 파일럿에 집중한다. 팟캐스트, 업로드 양식 검사, PDF·HTML 변환은 V2로 넘긴다. APScheduler가 저장된 시각에 실행하며 캘린더 MCP는 사용하지 않는다. UI는 정해진 시각 목록에서 고른 값을 이벤트로 전달한다. 자동 실행 시각과 영상 게시 예약 시각은 별도로 관리한다.

**V1 유지** — LangGraph가 분기와 재개를 관리한다. 생성과 평가는 대화 기록을 분리하고 집계는 코드로 한다. 외부 도구는 서로 다른 MCP 3개 이상을 사용하는 요구가 있다. Buffer가 단일 게시 경로다. Meta API 직접 게시와 시리즈 자동화는 V2 범위다.

**연동 계획** — Drive·Notion·Buffer·Slack MCP 연결과 권한을 각각 확인한다. Drive MCP가 무인 저장과 10MB가 넘는 내려받기를 거절해 영상 저장과 확인에는 일반 Drive API를 쓴다. 검색과 TIL 읽기는 MCP를 쓴다. Langfuse에서 프롬프트를 관리한다. TERA 정제, SOL 검수·생성·평가, LUNA 알림 문구 보조는 제안이다. 모델 ID·비용·구조화 출력 지원은 검증 전이다. 기존 음성·영상 후보는 ElevenLabs와 Remotion이다.

## 하루 운영 흐름과 권한

> **원문** · `2026-12-24-meeting.md` 1절과 4절 · `2026-12-23-integration-wbs.md` 2절. 중간 Slack 알림과 마스터 미달 시 관리자 선택은 12/24 결정을 우선했다.

1. **업로드** — 이용자가 .md 파일을 올린다. 파일별로 기존 학습 질문을 고르거나 새 질문·대주제를 등록한다. 기존 미연결 원문(`topic_id = NULL`)은 자동 실행에서 제외되며 소유자·관리자가 연결·삭제할 수 있다. 화면에는 저장 여부, 파일 수, 실패 사유를 보여준다. 내부 노드 진행 내역은 숨긴다.
2. **야간 실행** — [`topic_discovery.py`](../../src/reelforge/topic_discovery.py)가 `learning_topic_changes`에서 `completed_change_id` 이후 변경이 있는 질문만 찾고, 질문별 최신 판본(`latest_for_topic`) 가운데 삭제·공유 금지·저장 실패/대기·Drive ID 누락을 뺀 유효 원문 전체로 배치를 만든다(최신 판본이 제외돼도 과거 허용 판본으로 대체하지 않는다). 유효 원문이 없는 빈 주제와 미연결 원문은 배치를 만들지 않고, DB 조회 오류는 그대로 전파한다. `TilBatchRunner`와 `ScanSchedule`은 `A01`·`P01`을 실행하고 완료 커서는 종료 상태(`PUBLISHED`, `DISCARDED`, `COMPENSATED`)에서만 올린다. 한 건이거나 부족해도 원문 범위에서 한 번은 개선한다. 근거가 없는 경험을 추가하지 않는다. 정제한 TIL은 문제가 있을 때만 관리자가 확인하기로 합의했다(12/25 팀 합의). 다만 원문과 최초 정제본의 자동 비교([#99](https://github.com/766min/Before_We_Reelforge/issues/99))는 아직 구현되지 않아, 비교 기록이 없는 현재 상태에서는 정상 TIL도 관리자 확인(`H00`)을 기다린다.
3. **콘티 선정** — 세 화자가 같은 질문으로 한 편씩 작성한다. 80점은 통과 하한에 포함한다. 기존 평가의 최종 PASS와 필수 조건 충족을 함께 확인한다. 통과 한 편은 자동 선정(`SINGLE_PASS`)하고 여러 편이면 최고점을 자동 선정(`TOP_SCORE`)한다(12/25 팀 결정). 최초 평가에서 최고점이 같으면 그중에서 관리자가 고른다(`HUMAN_CHOICE`). 관리자가 수정을 요청한 일반 콘티는 통과하면 다른 통과작과 점수 순위를 다시 비교하지 않고 제작한다(12/25 팀 합의, [PR #82](https://github.com/766min/Before_We_Reelforge/pull/82)). 다른 통과작이 있으면 수정을 요청한 관리자의 선택(`HUMAN_CHOICE`)으로 남긴다. 최종 통과작이 없으면 마스터가 채택 TIL에서 새로 작성한다. 선정 후에는 제작 인계 검증을 거친다.
4. **오전 검토** — 사람이 필요한 건은 다음 날 오전 처리한다. 관리자는 미달작 선택과 상태 변경을 맡는다. 검토 화면에는 변경 가능한 상태와 Notion 행 링크를 제공하며 변경을 Notion에 반영한다.
5. **영상 승인과 게시** — 모든 경로에서 사람이 완성 영상을 확인한다. 이용자는 승인된 영상만 예약한다. 예약 접수와 실제 게시 성공을 구분한다.

**확정된 알림** — 콘티 확정, 영상 완성, 성공·실패와 실패 원인, 관리자 검토 요청은 Slack으로 보낸다. 게시 확인 후 영상 링크를 전사에 공지한다. 이전의 승인 전 Slack 보류안은 이 결정으로 갱신한다. 검수본은 서버에 두고 승인한 영상만 Drive에 저장한다.

### TIL V2.2 인계 및 공통 계약 기준

ADOPT에서 채택·공유가 확인된 정제본을 기준으로 P04와 P05에 같은 질문, 답, 화면 학습 목표와 사실 목록을 전달한다. 초안, 다른 판본의 사실, 원문 EV 번호를 섞지 않는다. 필드 대응은 state-design.md, 판본과 감사 근거는 data-storage-schema.md에서 확인한다.

[PR #81](https://github.com/766min/Before_We_Reelforge/pull/81) 공통 계약(`src/reelforge/contracts/`)은 단계 간 경계 데이터를 검증한다.

- **참조·선정·게시 계약** — `SourceRef`, `DocumentRef`, `StoredTil`, `SelectionRecord`, `VideoRef`, `PublicationRequest`, `Approval`, `PublicationState`를 사용한다.
- **복수 원문 전송 검사** — `TransmissionCheck`와 `RefinementBatch`는 실제 정제 입력 원문 목록과 검사 대상 원문이 판본·위치까지 빠짐없이 1:1로 일치하고, 같은 서비스·프로젝트의 `REFINE_TIL` 검사가 모두 허용(`ALLOWED`)돼야 통과한다.
- **재정제 전송 검사** — P02가 통과하지 못한 초안을 고칠 때는 같은 글을 [`TilPreflight`](../../src/reelforge/preflight.py)의 `refine`과 `review`로 모두 검사한다. 등록된 학습 질문이 있으면 입력에 `question`이 들어가며, 두 검사 모두 이 형식을 허용한다. 정해진 형식 밖의 항목이 있으면 차단한다.
- **시스템 자동 채택 계약** — `TilAdoption`은 `actor="SYSTEM"` 채택 기록과 `basis_sha256`을 요구하고, 평가 원장의 파일 해시·채택 기록 해시·현재 파일 해시 3자 일치와 `OriginalComparison`의 최초 정제본·원문 일치를 대조한다. 원문·최초 정제본 자동 비교([#99](https://github.com/766min/Before_We_Reelforge/issues/99))는 아직 미구현이므로 종단 자동 채택이 운영되는 상태는 아니며, 비교 기록이 없으면 정상 TIL도 `H00`에서 관리자를 기다린다.

**미합의** — 12/24 회의의 관리자 지정은 선택 권한에 관한 결정이다. 점수만 미달한 마스터 콘티를 제작할 수 있는지는 별도 합의가 필요하다. 현행 `graph.py`는 관리자의 선택과 사유(`ADMIN_OVERRIDE`)를 기록해도 제작 인계에서 `BLOCK`/`HELD`로 멈추며 `evals/v2/VALIDATION.md`의 제작 인계 조건을 우회하지 않는다.

## LLM 상세 설계와 공통 설정

> 원문 · Before-We-ReelForge-LLM.md 1·2절, 12/23 서인·성수 검토안. 아래 설정 경로와 변수는 제안이다. 지금 [`src/adapters/llm.py`](../../src/adapters/llm.py)는 `LLM_PROVIDER`, `LLM_API_KEY`와 별칭별 `LLM_MODEL_SOL`·`LLM_MODEL_TERA`·`LLM_MODEL_LUNA`를 읽는다. `LLM_BASE_URL`과 작업별 매핑 파일은 아직 없다.

12/24 기준으로 W02는 V2 전용이다. 평가·수정 상한은 팀 합의 전까지 `evals/v2/evaluation.yaml`을 따른다. 일반 후보는 수정 1회와 유효 평가 최대 2회, 마스터는 유효 평가 최대 3회다. 아래 그림은 모델 호출에 집중한다. 평가 통과작 선정, 마스터 미달 시 관리자 선택, 모든 영상의 H02 승인 규칙은 앞 절과 같다. Slack 문구 보조는 콘티 확정·실패·관리자 요청에도 적용할 수 있으나 상태값은 바꾸지 않는다.

성수님이 제공한 API를 활용해 **원문 정리는 TERA, 콘티 생성과 근거 검수는 SOL, 짧은 알림 문구 보조는 LUNA**로 나누는 안입니다. SOL·TERA·LUNA는 팀에서 사용하는 별칭입니다. 실제 모델 ID, 구조화 출력 지원 여부, 비용 한도는 첫 연동에서 확인합니다.

### 1. 역할별 모델 배정

Creator는 생성, Evaluator는 검수를 담당합니다. 같은 SOL을 사용해도 생성과 평가의 대화 기록은 분리합니다.

#### 단계별 LLM 호출 위치

서인·성수가 함께 논의하고 성수의 제안을 반영한 배정안입니다. 색상은 모델별 호출을, 회색은 코드 처리와 사람의 결정을 표시합니다. 점선은 조건부 호출입니다.

```mermaid
flowchart TD
    A["P01 · TERA · 생성<br/>TIL 추출·주제별 통합"] --> B["P02 · SOL · 검수<br/>원문 대조·근거 보완"]
    B -->|READY 및 채택 판본 대조| C["P04 · SOL · 생성<br/>화자 3명 × 콘티 1편"]
    C --> D["E01 · SOL · 평가<br/>후보별 독립 채점"]
    D --> E["E02 · 코드<br/>점수 집계·분기"]
    E -.->|일반 후보별 최대 1회| F["P04 · SOL · 수정<br/>평가 피드백 반영"]
    F --> D
    E -.->|일반 후보 최종 통과 0편| G["P05 · SOL · 생성<br/>마스터 콘티 신규 작성"]
    G --> D
    E -->|마스터 최종 미달| O["H01 · 관리자 지정 · 제작 허용 미합의"]
    E -->|선정 및 제작 인계 검증 통과| H["영상 제작 · 기존 캡션 확인"]
    H -.->|새 캡션 필요 시| I["H02 전 · SOL · 생성 또는 검수<br/>Instagram 캡션"]
    H -->|기존 캡션 사용| J["H02 · 사람 승인"]
    I --> J
    J -->|승인| K["B01 예약 · V01 게시 확인"]
    H -.->|영상 생성 완료| L["Slack · 고정 양식<br/>상태·시각·링크 확정"]
    K -.->|예약 완료 또는 게시 확인| L
    L -.->|표현 보완 시| M["Slack 전송 전 · LUNA<br/>알림 문구 다듬기"]
    K -.->|V2 전용 · 주간 게시 확인분| N["W02 · SOL · 생성 예정<br/>팟캐스트 콘티"]
    classDef sol fill:#dbeafe,stroke:#2563eb,color:#172554
    classDef tera fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef luna fill:#f3e8ff,stroke:#9333ea,color:#581c87
    classDef other fill:#f1f5f9,stroke:#64748b,color:#0f172a
    class A tera
    class B,C,D,F,G,I,N sol
    class M luna
    class E,H,J,K,L,O other
```

| 역할 | 호출 위치 | 배정안 | 작업 및 제약 |
|---|---|---|---|
| Creator | P01 TIL 정리 | TERA | 공통 템플릿으로 추출하고 개념·질문별로 통합합니다. |
| Evaluator | P02 TIL 검수·보완 | SOL | 원문에서 확인되는 사실만 보완합니다. 수정 전후와 출처를 남깁니다. |
| Creator | P04 파일럿 | SOL | 정제본 하나로 화자별 콘티 3편을 생성합니다. |
| Creator | P04 수정 | SOL | 원래 화자와 근거를 유지하고 감점 사유를 반영합니다. |
| Creator | P05 마스터 | SOL | 탈락한 콘티를 재사용하지 않고 새 후보 ID로 작성합니다. |
| Creator | W02 팟캐스트 (V2) | SOL | 게시가 확인된 파일럿의 화자와 대사로 구성합니다. 아직 미구현입니다. |
| Evaluator | E01 콘티 평가 | SOL | 일반·수정·마스터 후보를 각각 채점합니다. 수정본은 기존 사실 보존과 피드백 이행도 확인합니다. |
| Creator | Instagram 캡션 | SOL 우선 | 기존 콘티의 캡션을 우선 사용합니다. 별도 생성 시 LUNA 초안과 SOL 검수도 가능합니다. 별도 템플릿은 미작성입니다. |
| Creator | Slack 알림 | 고정 양식 + LUNA 선택 | 영상 생성·예약·게시 상태, 시각, 링크는 코드로 채웁니다. LUNA는 표현만 다듬습니다. 알림 양식은 [Slack 알림](../slack.md)에 있습니다. |
| 실행 제어 | E02·H01·H02·게시 | Python / LangGraph | 점수 합산, 분기, 중복 방지, 권한 확인과 게시 결과 판정은 코드가 담당합니다. 승인 결정은 사람이 내립니다. |

**호출량 예시** · 파일럿 후보 3편이 모두 첫 평가에서 통과하면 TIL 정리 1회, 검수 1회, 생성 3회, 평가 3회로 총 8회입니다. 후보 한 편을 수정하면 생성과 평가가 1회씩 추가됩니다. TTS, 별도 캡션, 기술 재시도는 제외한 계산입니다.

### 2. 모델 정의와 환경변수 관리

공통 설정 파일 `src/reelforge/settings.py`에서 작업명과 모델 별칭을 연결합니다. 공급자의 실제 모델 ID는 환경변수에서 읽습니다. 아래는 단일 API 게이트웨이를 가정한 예시입니다.

#### 작업별 모델 매핑 예시

```python
MODEL_BY_TASK = {
    "normalize_til": "TERA",
    "review_til": "SOL",
    "plan_pilot": "SOL",
    "revise_story": "SOL",
    "plan_common": "SOL",  # P05 마스터
    "plan_podcast": "SOL",  # V2 전용, 파일럿에서 호출하지 않음
    "eval_story": "SOL",
    "instagram_caption": "SOL",
    "slack_message": "LUNA",
}
```

#### .env.example에 추가할 변수

```dotenv
LLM_BASE_URL=
LLM_API_KEY=
LLM_MODEL_SOL=
LLM_MODEL_TERA=
LLM_MODEL_LUNA=
```

- 필요한 별칭이 비어 있으면 호출 전에 중단합니다.
- 실제 키는 로컬 .env 또는 배포 환경의 비밀 저장소에서만 관리합니다. 개인 원키는 공유하지 않고 가능하면 예산 제한 프로젝트 키를 사용합니다.
- Langfuse에는 실행 ID, 노드, 후보 버전, 모델 ID, 프롬프트 버전, 토큰 사용량, 비용, 소요 시간을 기록합니다. 인증정보와 민감한 원문은 제외합니다.
- PR 검사는 모의 응답으로 진행하고 실제 모델 평가는 비용 한도를 정한 뒤 별도로 실행하는 안입니다.

### 3. 그래프까지 서버 켜기

`uv run python -m reelforge.server`는 기본으로 로그인과 업로드만 켠다. `.env`에 `REELFORGE_GRAPH_ENABLED=true`를 적으면 [`graph_server.py`](../../src/reelforge/graph_server.py)가 A01~F01·X01·C01 그래프, 자동 실행, 게시 확인, 답을 받는 API(H00·H01·H02·CONFIRM), 복구 진단·재개 API(`/admin/recovery`)를 같은 그래프로 묶어 켠다.

- 필요한 이름은 `graph_server.py`의 `SETTINGS`와 `ACCESS`에 있고 설명은 [`.env.example`](../../.env.example)에 있다. 하나라도 비면 외부를 부르지 않고 빠진 이름을 모두 알려 주며 멈춘다. `REELFORGE_PROMPT_LABEL`을 쓰면 Langfuse 키와 주소도 필요하다. 값이 맞는지, Drive·Notion에 로그인했는지, Notion Personas에 화자 4명의 행이 있는지는 켤 때 확인하지 않는다.
- `REELFORGE_VIDEO_CLEANUP_ENABLED`는 선택 값(`""`, `"false"`, `"true"`)이며 기본은 `false`다. `true`이고 전용 영상 폴더 권한(`others_allowed` 거짓), PostgreSQL 저장소 권고 잠금(`video_storage:<target_key>`), 영상 원장 소유권이 모두 맞을 때만 C01의 서버 MP4 정리와 `CONFIRM=done` 정합이 허용된다.
- `APPROVED_DESTINATIONS`에는 자료를 보내도 된다고 사람이 확인한 `서비스/프로젝트`만 적는다. AI와 음성이 실제로 보내는 곳이 여기에 없으면 켜지지 않는다.
- P01·P04·P05는 TERA, P02·E01은 SOL을 쓴다. 위 배정안은 P04·P05와 E01을 모두 SOL로 두지만, 쓴 모델로는 평가할 수 없게 막혀 있어 쓰는 쪽을 TERA로 뒀다. 두 모델 이름은 달라야 한다.
- `config_rev`는 비밀값을 뺀 `SETTINGS`와 프롬프트 라벨로 만들고 정리가 활성화되면 `REELFORGE_VIDEO_CLEANUP_ENABLED=true`도 포함한 해시다. 비활성화 상태의 해시는 #269 서버와 같다. 라벨을 쓰면 Langfuse 주소와 공개 키도 넣어, 다른 저장소의 프롬프트로 이어 가지 않게 한다. 이 설정을 바꾸고 다시 켜면 그 전에 시작한 실행은 이어 갈 수 없고, 되돌리면 다시 이어 간다. 비밀 키만 바꾸는 것은 괜찮다.
- `/admin/recovery/{run_id}`는 읽기 전용 `RecoveryPlan`을 반환하고, `POST /admin/recovery/{run_id}/verify-publication`은 X01 이후 완료된 Buffer 예약(`DONE`)을 다시 확인한 뒤 `B01`을 다시 돌리지 않고 `V01`부터 이어 간다. 세부 규칙은 [`docs/recovery.md`](../recovery.md)에 있다.
- 자동 실행은 0시, 6시, 12시, 18시 중 저장한 시각에 바뀐 학습 질문을 찾아 시작한다. 수동 시작 버튼은 없다. 관리자가 시각을 저장한 적이 없으면 `SCAN_CRON`을 따른다.

## 미결정 사항과 영향

> **원문** · `2026-12-24-meeting.md` 3절 · `2026-12-23-integration-wbs.md` 2절 · `v1-workflow.md` 5절. 후속 확인으로 해결된 80점 포함 여부는 목록에서 제외했다.

| 영역 | 남은 결정 |
|---|---|
| 실행 | 마감 후 제출 회차, 놓친 회차 처리, 수동 시작, 유효 입력 0건 알림 |
| 평가 | 일반 후보 수정 및 마스터 재평가 한도와 보류·근거 충돌 분기의 변경 여부(합의 전까지 `evals/v2` 유지) |
| 검토 | Notion 상태 목록과 충돌 처리 |
| 게시 | Buffer·Instagram 권한 확인 후 자체 예약 화면 또는 Buffer 링크 결정, 캡션 양식 |
| 알림 | 이벤트별 채널·수신자·문구 담당 |
| 저장 | `0001`~`0016` 외 미구현 테이블(`run_manifests`, `#99` 원문 비교 기록, `T-X3` 항목별 누락 근거 형식)과 스키마 최종 팀 합의 |

### V2 검토 항목 (학습 질문 분류 확장)

- **LLM 질문 추출** — 업로드 시 원문 내용에서 학습 질문 후보를 자동으로 추출한다.
- **유사 질문·대주제 추천** — 기존 `learning_topics`와 유사도를 비교해 연결할 질문과 대주제를 추천한다.
- **구간별 N:M 연결** — 단일 원문 내 서로 다른 구간을 여러 학습 질문과 N:M으로 연결한다.
- **사용자 최종 확인** — V1의 명시적 선택과 마찬가지로, 자동 추출·추천 결과도 업로더의 최종 확인 후 확정한다.

## 협업과 근거

> **원문** · `2026-12-24-meeting.md` 1절의 작업 방식과 2절의 담당·미배정 업무.

서인은 MCP·저장 구조·LangGraph·스케줄러·관리자 선택 후 재개, 성수는 공통 스키마·평가·Langfuse, 민지는 문제 정의·Slack·콘티 생성·WBS 초안을 맡는다. 화면, 예약 게시 연결, 캡션, 종단 검증, WBS 유지 담당은 미정이다. Linear에 담당자와 마일스톤을 등록하고 변경 문서와 테스트를 PR에 포함한다. 다른 담당자 문서에 대한 의견은 PR이나 Slack으로 전달한다.
