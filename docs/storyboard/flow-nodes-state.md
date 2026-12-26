# 전체 플로우 v16 (초안)

콘티 형식은 `파일럿_콘티_템플릿.md` v0.9.7, 평가와 다시 만들기 규칙은 평가셋 v2(`evals/README.md`, PR 9번)를 따른다. 둘 다 팀 확인 전이다.

통과한 콘티 중 최고점을 자동으로 쓴다(1개만 통과해도 같다). 최고점이 같은 콘티가 여러 개면 관리자가 고른다. 마스터는 자동으로 최대 3번, 처음 만든 콘티의 보류는 기다리지 않고 기록만 한다.
관리자가 고치게 한 콘티는 통과하면 다른 콘티와 점수를 비교하지 않고 쓴다. 떨어졌는데 통과한 다른 콘티가 있으면 관리자가 고른다. 보류되면 관리자의 답을 기다린다.
통과가 없으면 셋 다 60점 미만이어도 마스터가 TIL부터 새로 쓴다. 마스터도 떨어지면 사람이 확인한다.

```mermaid
flowchart TD
    A["성수, 민지, 서인 TIL<br/>(노션, 트리거)"] --> B{"이미 처리한 글?"}
    B -- 예 --> SKIP["건너뜀"]
    B -- 아니오 --> C["정제<br/>중복 제거, 공식 문서 확인,<br/>사실 번호, 화면 목표 작성"]
    C --> CK{"정제 검증"}
    CK -- "실패하거나<br/>판단하기 어려움" --> ASK["관리자가 TIL 확인"]
    CK -- 통과 --> CAT["대주제 분류<br/>기준 TIL 템플릿"]
    CAT --> D["페르소나별 콘티 3개 생성"]
    P["개인 페르소나 3개"] --> D
    D -- "자료끼리<br/>결론이 다름" --> TILX["콘티 모두 멈춤<br/>사람이 TIL 확인"]
    D --> E{"Eval (콘티마다)<br/>치명 오류, 자료 부족,<br/>점수와 필수 조건 순서로"}
    E -- "80점 이상이고<br/>고칠 문제 없음" --> PASS["통과 리스트"]
    E -- "60~79점, 또는<br/>80점 이상인데 고칠 문제" --> CNT{"고칠 기회 1번<br/>이미 썼나?"}
    CNT -- 아니오 --> RG["고칠 점을 반영해<br/>다시 생성"]
    RG --> E
    CNT -- 예 --> OUT["탈락<br/>저장만 함"]
    E -- "치명 오류 또는<br/>60점 미만" --> OUT
    E -- "판단할 자료 부족" --> HOLD["보류<br/>기록하고 쌓아 둠"]
    HOLD -- "처음 만든 콘티" --> N
    HOLD -- "관리자가 고치게 한 콘티" --> SEL
    E -- "TIL 자체가 틀림" --> TILX
    OUT --> N{"모두 끝난 뒤<br/>통과 개수"}
    PASS --> N
    N -- "0개" --> MS["마스터가 같은 TIL로<br/>콘티를 처음부터 씀"]
    N -- "셋 다 보류" --> CHKIN["사람이 자료 확인"]
    MS --> ME{"같은 기준으로<br/>평가"}
    ME -- "통과" --> V["영상 제작<br/>보이스 생성, 더빙"]
    ME -- "60~79점, 또는<br/>80점 이상인데 고칠 문제" --> MC{"마스터 3번<br/>다 썼나?"}
    ME -- "60점 미만 또는<br/>치명 오류" --> HM{"HITL<br/>사람이 확인"}
    HM -- "고침" --> HE{"새 버전으로<br/>다시 평가"}
    HE -- "통과" --> V
    HE -- "떨어짐" --> HM
    HM -- "자료를 바꿈" --> TILX
    HM -- "폐기" --> END
    MC -- 아니오 --> MR["마스터가 자기 콘티를<br/>고침"]
    MR --> ME
    MC -- 예 --> HM
    N -- "최고점이 하나, 또는<br/>고친 콘티가 통과" --> V
    N -- "최고점이 여러 개, 또는<br/>고친 콘티가 떨어지고<br/>다른 통과작이 있음" --> SEL{"HITL 1<br/>관리자가 선택"}
    SEL -- "선택" --> V
    SEL -- "보류된 콘티의 자료를 채움:<br/>다시 평가" --> E
    SEL -- "다 별로: 다시 생성<br/>(최대 2번)" --> RV
    SEL -- "다 별로: 폐기" --> END
    V --> UP["슬랙으로<br/>영상 완성 알림"]
    UP --> H{"HITL 2<br/>관리 페이지에서<br/>영상 확인"}

    H -- "거절<br/>(관리자만)" --> R["이유 작성"]
    R --> S{"재제작 2번<br/>다 썼나?"}
    S -- 예 --> END["종료"]
    S -- 아니오 --> T{"관리자가 선택"}
    T -- "영상만 다시" --> V
    T -- "콘티 수정" --> RV["코멘트 반영해<br/>콘티 다시 생성"]
    RV --> E
    T -- "폐기" --> END

    H -- "승인<br/>(팀원, 관리자)" --> DRV["승인한 영상만<br/>Drive에 저장"]
    DRV --> I["게시 시간 예약"]
    I --> J["인스타그램 게시"]
    J --> K{"게시 결과"}
    K -- "타임아웃" --> CHK{"올라갔는지 확인"}
    CHK -- "올라감" --> SAVE
    CHK -- "안 올라감" --> FAIL["게시 실패<br/>(지울 것 없음)"]
    CHK -- "확인 안 됨" --> UNK["수동 처리 필요<br/>다시 올리거나 지우지 않고<br/>사람이 확인"]
    K -- "실패" --> FAIL
    K -- "성공" --> SAVE{"게시 후 처리<br/>노션에 링크 저장"}
    SAVE -- 성공 --> DONE["완료<br/>슬랙 알림"]
    SAVE -- 실패 --> RTY{"기록만 다시 시도<br/>(게시는 다시 안 함)"}
    RTY -- 성공 --> DONE
    RTY -- "계속 실패" --> KEEP{"게시물은 그대로 둠<br/>슬랙으로 링크 보내고<br/>사람이 확인"}
    KEEP -- "직접 기록" --> DONE
    KEEP -- "내리기로 함" --> DEL["사람이 인스타그램에서<br/>직접 삭제"]
```

## 아직 안 정한 것
- 게시 후 처리를 "노션에 링크 저장"으로 할지 (제안)
- 게시가 실패하면 재시도할지
- 노션 기록을 몇 번까지 다시 시도할지

---

# 노드 정리 (LangGraph, 초안)

마름모 분기는 노드가 아니라 **조건부 엣지**다. 노드는 일을 하는 곳만 만든다.

| # | 노드 | 하는 일 | 읽는 state | 쓰는 state | 다음 |
|---|---|---|---|---|---|
| 1 | `collect` | 제출된 TIL 조회, 처리한 글 제외 | - | `sources` | 새 글 없으면 종료 |
| 2 | `refine` | 중복 제거, 공식 문서 확인, 검증. AI가 사실을 나눠 번호를 붙이고 `visual_requirement`도 만듦 | `sources` | `til`, `error` | 문제가 없으면 `classify`. 실패하거나 판단하기 어려우면 `notify`로 알리고 관리자가 확인 |
| 3 | `classify` | 대주제 분류 | `til` | `til.category` | `generate` |
| 4 | `generate` | 콘티 생성, 다시 만들기, 마스터 콘티 작성. ID, 버전, 화자는 코드가 붙임 | `til`, `contis`, `feedback` | `contis`, `master_revision_count`, `error` | `evaluate`, 자료 충돌 → `notify` |
| 5 | `evaluate` | 형식 검사(코드) → 채점과 문제 찾기(AI) → 판정(코드) | `til`, `contis` | `contis`, `error` | 다시 만들기, 통과 0개 → `generate`(마스터) / 최고점이 하나이거나 고친 콘티가 통과 → `render` / 최고점이 여러 개, 고친 콘티가 떨어지고 다른 통과작이 있음, 고친 콘티가 보류, 평가 횟수를 넘은 재평가, 마스터 콘티 60점 미만이거나 3번 다 떨어짐 → `select_conti` / TIL 문제, 셋 다 보류 → `notify` |
| 6 | `select_conti` (HITL 1) | 관리자가 선택, 다시 생성, 폐기 (interrupt). 고친 콘티가 보류됐으면 자료를 채운 뒤 다시 평가. 마스터 콘티가 60점 미만이거나 3번 다 떨어졌을 때도 여기서 확인 | `contis` | `selected_id`, `reselect_count` | 선택 / 다시 생성 / 다시 평가, 사람이 고친 콘티 → `evaluate` / 폐기 |
| 7 | `render` | 음성, 더빙, 영상 | `contis`, `selected_id`, `feedback` | `video` | `review_video` |
| 8 | `review_video` (HITL 2) | 승인은 팀원과 관리자, 영상만 다시·콘티 수정·폐기는 관리자만 (interrupt) | `video` | `approval`, `feedback`, `video_retry` | 승인 / 영상만 / 콘티 수정 / 폐기 |
| 9 | `publish` | 승인한 영상을 Drive에 저장하고 예약 시간에 게시, 타임아웃이면 작업 ID로 다시 조회 | `video`, `approval` | `post`, `status` | 실패, 결과 확인 안 됨(`MANUAL_REQUIRED`) → `notify` |
| 10 | `record` | 노션에 링크 저장. 실패하면 기록만 다시 시도 | `post` | `status`, `error` | 계속 실패(`MANUAL_REQUIRED`) → `notify`. **게시물은 지우지 않는다** |
| 11 | `compensate` | 게시되지 않은 것을 확인했을 때만 이번 실행에서 만든 파일과 기록을 정리. **올라간 게시물은 지우지 않는다.** 내려야 하면 사람이 인스타그램에서 직접 지운다 | `post` | `status` | `notify` |
| 12 | `notify` | 슬랙 알림 | `status`, `error`, `post` | - | 종료 |

`generate`는 P04(세 화자)와 P05(마스터)로 나눠 [`storyboard_node.py`](../../src/reelforge/storyboard_node.py)에 만들었다. 아직 그래프에는 연결하지 않았다. 저장하고 이어서 하는 방법은 [콘티 템플릿](파일럿_콘티_템플릿.md#그래프에서-부를-때-p04-p05)에 있다.

`refine`이 만든 `Til`은 `generate`에서 콘티 입력(`PilotInput`)으로 이렇게 옮긴다.

| `Til` | `PilotInput` |
|---|---|
| `question` | `topic` |
| `answer` | `answer` |
| `visual_requirement` | `visual_requirement` |
| `facts` | `sources` |
| `version` | 넣는 칸이 없다. 모든 `sources[].ref`의 `#` 앞부분이 승인된 이 버전과 같은지 부르기 전에 대조한다 |

# State (노드끼리 주고받는 값)

State는 **하나**를 같이 쓰고, 각 노드는 **자기가 바꾼 키만** 돌려준다. 이게 팀의 프로토콜이다.

```python
from typing import Literal, NotRequired, TypedDict

Status = Literal[
    "DRAFT",
    "PENDING_SELECT",
    "RENDERING",
    "PENDING_APPROVAL",
    "SCHEDULED",
    "PUBLISHING",
    "PUBLISHED",
    "HELD",
    "DISCARDED",
    "FAILED",
    "COMPENSATED",
    "MANUAL_REQUIRED",
]


class Source(TypedDict):
    page_id: str
    author: str
    body: str


class Fact(TypedDict):
    ref: str  # 예: til-docker-volume@1#3
    text: str  # 사실 하나


class Til(TypedDict):
    version: str  # 예: til-docker-volume@1
    facts: list[Fact]  # 콘티 입력의 sources
    visual_requirement: str  # 화면만 봐도 알 수 있어야 하는 원리
    title: str
    question: str
    answer: str
    body: str
    category: NotRequired[str]


class Scene(TypedDict):
    scene_id: str  # s1, s2, ... 코드가 붙임
    narration: str
    screen: str  # 화면에서 벌어지는 일을 문장으로. 평가가 읽음
    subtitle: str  # 강조 문구. 음성 자막은 render에서 따로 만든다
    visual_type: Literal["title_card", "code", "diagram"]
    visual: dict  # 영상 제작용. visual_type마다 칸이 다름 (템플릿 4번)
    evidence_refs: list[str]  # 묻기만 하는 장면은 빈 목록


class Finding(TypedDict):
    location: str  # 콘티에 있는 곳 하나. 예: s5.narration
    detail: str
    evidence_refs: list[str]


class Evaluation(TypedDict):
    # 무엇을 어떤 기준으로 채점했는지. 제작 전에 지금 값과 모두 같은지 대조한다
    run_id: str
    candidate_id: str
    version: int  # 몇 번째 판을 채점했는지
    til_version: str
    persona_version: str
    template_version: str
    rubric_version: str  # 평가표 버전
    selection_policy_version: str  # 선정 규칙 버전
    evaluator: str  # 콘티를 쓴 쪽과 달라야 한다
    checks: dict[str, Literal["YES", "NO", "UNKNOWN"]]  # Q1~Q5
    persona_fit: bool  # 그 화자다운가
    critical: bool  # 틀린 사실, 지어낸 경험, 공유 금지 정보
    components: dict[str, int]  # 사실 35, 흐름 25, 화면 20, 페르소나 10, 공통 10
    findings: list[Finding]  # 다시 만들 때 AI에게 넘긴다
    total: int  # 코드가 더함
    decision: Literal["PASS", "REVISE", "EXCLUDE", "HOLD"]  # 코드가 판정


class Storyboard(TypedDict):  # 콘티 원문. to_saved가 만든 그대로. 저장한 뒤에는 고치지 않는다
    candidate_id: str  # 다시 만들어도 그대로
    version: int  # 몇 번째 판인지. 다시 만들 때마다 +1
    speaker_id: str  # 마스터 콘티는 마스터의 ID
    persona_version: str
    template_version: str
    hook_type: str  # 도입에 쓴 방식
    title: str
    caption: str  # 인스타 본문
    scenes: list[Scene]
    content_sha256: str  # 저장한 내용이 빠지거나 바뀌지 않았는지 확인용


class Conti(TypedDict):  # 원문 + 평가와 실행 관리 정보
    storyboard: Storyboard  # 지금 판의 원문. 이전 판은 Drive에 남긴다
    evaluations: list[Evaluation]  # 유효한 채점만 쌓는다
    revision_count: int  # 평가에서 걸려 고친 횟수. 0 또는 1
    technical_retry_count: int  # 호출 실패, 깨진 JSON으로 다시 부른 횟수. 고친 횟수와 따로 센다


class Video(TypedDict):
    path: str  # 파일 자체가 아니라 위치
    sha256: str  # 승인한 영상 확인용
    candidate_id: str
    conti_version: int


class Approval(TypedDict):
    decision: Literal["approve", "redo_video", "edit_conti", "discard"]
    reviewer: str
    video_sha256: str
    publish_at: NotRequired[str]  # ISO 8601, 시간대 포함


class Post(TypedDict):
    media_id: str
    url: str


class State(TypedDict):
    run_id: str  # LangGraph thread_id 로도 사용
    status: Status
    sources: NotRequired[list[Source]]
    til: NotRequired[Til]
    contis: NotRequired[list[Conti]]
    master_revision_count: NotRequired[int]  # 마스터가 쓴 횟수. 주제 하나에 최대 3
    selected_id: NotRequired[str]  # 고른 콘티의 candidate_id
    reselect_count: NotRequired[int]  # HITL 1 "다 별로", 최대 2
    video: NotRequired[Video]
    video_retry: NotRequired[int]  # HITL 2 거절, 최대 2
    feedback: NotRequired[str]  # 사람이 쓴 의견 (HITL 1, 2)
    approval: NotRequired[Approval]
    post: NotRequired[Post]
    error: NotRequired[str]
```

## 지킬 것
- 채널 값(시청자, 콘셉트, 금지 사항)은 State가 아니라 설정 파일에 둔다. 모든 콘티가 같은 값을 쓴다.
- `version`과 `revision_count`는 다르다. 사람이 "콘티 수정"이나 "다 별로"를 고르면 `version`은 올라가지만 평가에서 걸린 횟수는 아니다. 고칠 기회를 썼는지는 `revision_count`로 본다.
- "콘티 수정" 뒤에는 새 판을 평가한다. 고친 콘티가 통과하면 다른 콘티의 점수가 같거나 더 높아도 그대로 영상으로 간다. 관리자가 그 콘티를 고쳐 쓰기로 정했기 때문이다. 떨어졌는데 통과한 다른 콘티가 있으면 관리자가 고르고, 통과가 없으면 마스터가 새로 쓴다.
- 사람이 요청해 고친 콘티가 평가에서 걸리면 아직 쓰지 않은 고칠 기회만 쓴다. 기회를 새로 주지 않는다.
- "다 별로: 다시 생성" 뒤에는 앞서 콘티를 수정한 적이 있어도 최고점을 자동으로 쓴다.
- 처음 만든 콘티가 보류되면 기다리지 않는다. 그날은 빼고 나머지로 진행한다.
- 아래 두 경우에는 다른 콘티를 자동으로 고르지 않고 마스터도 부르지 않는다. 관리자의 답을 기다린다(12/25 팀 합의). 이때 "다 별로: 다시 생성"은 고를 수 없다.
  - 관리자가 고치게 한 콘티가 보류됨: 자료를 채운 뒤 다시 평가, 통과한 다른 콘티 선택, 폐기 중에 고른다. 다시 평가하면 평가 횟수를 넘는 콘티는 다시 평가할 수 없다.
  - 평가 횟수(일반 2번, 마스터 3번)를 넘은 재평가가 영상 제작 전에 들어옴: 가장 최근 평가에서 통과한 콘티 선택, 폐기 중에 고른다. 통과한 콘티가 없으면 폐기만 할 수 있다.
- 통과, 탈락, 보류한 콘티는 모두 저장한다. **콘티 원문은 Drive에, 점수와 이유는 DB에** 둔다. DB에는 Drive 파일 ID도 적어 코드가 다시 찾을 수 있게 한다.
- Langfuse에는 단계 이름, 모델, 토큰 수, 시간, 오류 종류만 기록한다. 질문과 답은 보내지 않는다(`docs/tracing.md`).
- 영상이 만들어지면 서버에 두고 슬랙으로 알린다. 사람이 관리 페이지에서 보고 승인한 영상만 Drive에 저장하고 예약, 게시한다. 승인하기 전에 다시 만들거나 폐기한 영상은 Drive에 올리지 않는다.
- 승인해서 Drive에 저장한 뒤 다시 만들거나 폐기하면(예: 예약하기 전에 게시 시각이 지나 다시 확인할 때) 그 파일을 `rejected` 폴더로 옮긴다. 지우는 시점 같은 자세한 규칙은 [영상 파일의 생명주기](../BEF-34-storage-mapping.md#영상-파일의-생명주기)를 따른다.
- 7일이 지나도 승인하지 않은 영상은 슬랙으로 알린다. 자동으로 폐기하지 않는다.
- 키나 개인정보가 든 내용은 가리고 남긴다.
- 마스터라고 통과 기준을 낮추지 않는다. 마스터 콘티가 60점 미만이거나, 내용이 틀리거나, 3번 다 떨어지면 사람이 확인한다. 다른 콘티를 자동으로 대신 쓰지 않는다.
- 마스터에게는 앞의 세 콘티와 평가 의견을 주지 않는다. 다른 화자의 말투가 섞이지 않게 TIL부터 새로 쓴다. 다른 주제에서 통과한 콘티는 설명 구성만 참고한다.
- 콘티 3개를 동시에 만들 거면 `contis`를 합치는 규칙(reducer)이 필요하다. 없으면 LangGraph가 동시에 쓰기 오류를 낸다.
- 콘티의 `version`이 올라가면 **반드시 다시 평가**한다. 이전 판의 통과를 새 판에 쓰지 않는다.
- 제작 전에 `Evaluation`의 실행 회차, 콘티, TIL, 화자, 템플릿, 평가표, 선정 규칙 버전을 지금 값과 대조한다. 하나라도 다르거나 비어 있으면, 평가자가 작성자와 같으면, 또는 필수 조건을 못 채웠으면 제작하지 않는다.
- 게시 결과를 확인하지 못하면 실패로 보지 않는다. 다시 올리거나 지우지 않고 `MANUAL_REQUIRED`로 두고 사람이 확인한다. 두 번 게시되는 것을 막기 위해서다.
- 게시에 성공했으면 노션 기록이 실패해도 **게시물을 자동으로 지우지 않는다.** 기록만 다시 시도하고, 계속 실패하면 게시물 링크(`post`)를 남긴 채 `MANUAL_REQUIRED`로 두고 사람이 확인한다.
- 콘티 원문(`Storyboard`)과 평가, 실행 관리 정보(`evaluations`, `revision_count`, `technical_retry_count`)는 **나눠서** 저장한다. 관리 정보를 원문에 넣지 않는다.
- `previous_storyboard`에는 **원문만** 넣는다. `Conti` 전체를 넣으면 "모르는 칸이 있다" 오류로 막힌다. 고칠 점은 `feedback`으로 따로 준다.
- 콘티를 고칠 때 이전 원문은 `candidate_id`와 `version`으로 DB에서 Drive 파일 ID를 찾고, **Drive에서 받은 원문을 그대로** 넣는다. 손으로 다시 만들지 않는다. `content_sha256`이 저장할 때와 다르면 AI를 부르지 않는다. 콘티 저장을 만들 때 마지막 장면이 빠진 경우와 내용이 바뀐 경우를 꼭 테스트한다.
- 장면 길이(초)는 콘티에 적지 않는다. `render`에서 음성을 만든 뒤 잰다.
- 영상, 음성 파일은 state에 넣지 않고 **경로만** 넣는다.
- 토큰, API 키는 state에 넣지 않는다 (state는 DB에 저장된다).
- `interrupt`가 있는 노드에서는 외부에 쓰지 않는다. 재개하면 노드가 처음부터 다시 실행된다.
- 게시 전에 `approval.video_sha256`과 `video.sha256`이 같은지 확인한다.

## 팀이 정하는 순서
1. State 키 이름과 타입
2. 가짜 값을 돌려주는 빈 노드 12개를 만들어 그래프 연결
3. 승인, 거절, 게시 실패 경로가 도는지 테스트
4. 노드를 나눠 맡아 실제 코드로 교체

## 정할 것
- 호출 실패 때 몇 번까지 다시 부를지 (콘티 생성 코드는 처음 부른 것까지 3번으로 임시로 정했다)
- 마스터의 캐릭터와 목소리 (실제 인물 목소리 복제는 하지 않는다)
