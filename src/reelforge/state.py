"""실행 하나가 노드 사이로 넘기는 값. 파일과 본문은 넣지 않고 참조만 둔다."""

from operator import add
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from common.exceptions import ManualRequiredError


class Result(TypedDict):
    candidate_id: str
    revision: int
    score: int | None
    verdict: Literal["SCORED", "HOLD", "VERIFY_TIL", "ERROR"]
    evaluation_id: str
    scored_evaluation_counts: NotRequired[dict[int, int]]


class AdoptionBasis(TypedDict):
    """확인할 때 본 원문과 비교 기록의 참조. 그 뒤에 근거가 바뀌어도 반려 기록에 그대로 쓴다."""

    sources: list[dict[str, Any]]  # AdoptionSource의 값
    comparison_id: str | None
    rule_version: str | None
    comparison_passed: bool | None


class AdoptionCheck(TypedDict):
    """TIL 채택을 확인한 결과. 가장 최근 평가의 ID와 지금 파일의 해시를 함께 담는다."""

    result: Literal["ADOPTED", "ASK", "BLOCK"]
    evaluation_id: str
    sha256: str
    # 판단할 때 읽은 비교, 원문, 공유 기록의 해시. 넣는 값은 graph-design.md에 있다
    basis_sha256: str
    basis: AdoptionBasis | None
    # 관리자에게 묻거나 막은 이유. 원문은 넣지 않는다
    reason: str


def merge_results(left: dict[str, Result], right: dict[str, Result]) -> dict[str, Result]:
    merged = left.copy()
    for key, row in right.items():
        if key in merged and merged[key] != row:
            raise ManualRequiredError(f"같은 평가 키에 다른 결과가 왔습니다: {key}")
        merged[key] = row
    return merged


class Selection(TypedDict):
    selected_id: str
    basis: Literal["SINGLE_PASS", "TOP_SCORE", "HUMAN_CHOICE", "ADMIN_OVERRIDE"]
    selected_by: str | None
    role: Literal["USER", "ADMIN"] | None
    selected_at: str
    override_reason: str


class HumanAnswer(TypedDict):
    """사람이 답한 기록 하나.

    target은 H00 요청 번호, 콘티 키, 승인 해시, 확인한 노드 이름 중 하나다.
    """

    stage: Literal["H00", "H01", "H02", "CONFIRM", "SHORTEN"]
    target: str
    decision: str
    answered_by: str
    role: Literal["USER", "ADMIN"] | None
    answered_at: str
    feedback: str


class AdoptionTarget(TypedDict):
    """채택 기록을 저장할 대상. approval이 None이면 시스템 채택이다."""

    run_id: str
    normalized_ref: str
    evaluation_id: str
    sha256: str
    basis_sha256: str
    basis: AdoptionBasis | None
    approval: HumanAnswer | None


class Input(TypedDict):
    run_id: str
    dedup_key: str
    config_rev: str
    topic_id: str
    source_refs: list[str]


class State(Input, total=False):
    """필드가 없으면 아직 그 단계가 끝나지 않았다는 뜻이다."""

    intake: Literal["NEW", "SKIP"]
    draft_ref: str
    evidence_refs: list[str]
    split_source_refs: list[str]
    normalized_ref: str
    review_log: list[str]
    # 자료 판정이다. 채택 결정은 til_adoption에 따로 남긴다
    til_status: Literal["READY", "HOLD", "REJECT", "SKIP"]
    # P02가 평가한 파일의 해시. normalized_ref, til_evaluation_id와 함께 채택 대상을 가리킨다
    til_sha256: str
    til_evaluation_id: str
    # 관리자에게 물은 뒤 근거가 바뀌었는지 가리는 값
    til_basis_sha256: str
    til_basis: AdoptionBasis | None
    til_adoption: Literal["ADOPTED", "ASK", "BLOCK", "REJECTED"]
    til_reason: str

    # 후보 키는 후보 버전과 평가 회차마다 새로 만든다. expected는 이번에 집계할 키다
    phase: Literal["GENERAL", "MASTER"]
    expected: list[str]
    candidates: dict[str, str]
    results: Annotated[dict[str, Result], merge_results]
    eligible_ids: list[str]
    # 점수만 미달해 관리자가 예외로 고를 수 있는 후보
    override_ids: list[str]
    # 비어 있지 않으면 P04나 P05가 이 키의 콘티만 새 버전으로 고친다
    to_revise: list[str]
    # 평가에서 걸려 고친 횟수. 사람이 요청한 수정은 세지 않는다
    revision_counts: dict[str, int]
    master_revision_count: int
    next_action: Literal[
        "FINISH_ORDINARY",
        "REVISE_MASTER",
        "PRODUCTION_CHECK",
        "HUMAN_SELECT",
        "NEW_MASTER",
        "HUMAN_REVIEW_REQUIRED",
        # 유효 평가 상한을 넘은 재평가가 왔거나, 관리자가 고치게 한 콘티가 보류돼 답을 기다린다
        "OVER_LIMIT",
        "EDIT_ON_HOLD",
        "CHECK_INPUT",
        "VERIFY_TIL",
    ]

    # H01·H02의 결정. reaggregate는 H01 대기 중 새 평가를 발견한 내부 분기이며 사람의 답이 아니다
    decision: Literal[
        "select",
        "regenerate",
        "reevaluate",
        "approve",
        "redo_video",
        "edit_conti",
        "discard",
        "reaggregate",
    ]
    feedback: str
    # 받아들인 답을 차례로 쌓는다. 지우거나 고치지 않는다
    fit_error: str  # M03에서 글이 화면에 넘쳐 콘티 수정을 기다리는 이유
    answers: Annotated[list[HumanAnswer], add]
    # 사람의 응답을 받아들이지 않은 이유. 다시 물을 때 함께 보여 준다
    answer_error: str
    reselect_count: int
    video_retry: int
    # H00, H02, CONFIRM에서 답을 받은 횟수. 같은 것을 다시 물어도 요청 번호가 달라진다
    review_round: int

    selected_id: str
    basis: Literal["SINGLE_PASS", "TOP_SCORE", "HUMAN_CHOICE", "ADMIN_OVERRIDE"]
    # 자동으로 뽑혔으면 None이다
    selected_by: str | None
    role: Literal["USER", "ADMIN"] | None
    selected_at: str
    override_reason: str
    # 콘티 수정이나 재평가로 끝난 이전 선정. 지우거나 고치지 않는다
    closed_selections: list[Selection]
    production: Literal["PRODUCE", "BLOCK"]

    # 장면 순서의 소리 파일과, 장면과 단어의 시각을 적은 JSON 파일. 소리 파일의 해시도 JSON에 있다
    audio_refs: list[str]
    timings_ref: str
    timings_sha256: str
    visual_refs: list[str]
    video_id: str
    video_version: int
    preview_ref: str
    preview_sha256: str
    qc: bool

    caption: str
    channel_id: str
    publish_at: str
    publish_asap: bool
    scheduled_at: str
    # 아래 셋은 H02 승인 한 건이다. 따로 바꾸지 않는다
    approval_digest: str
    reviewer_id: str
    reviewed_at: str

    # 결과를 모르는 외부 쓰기 노드와 그 이유. 비어 있으면 없다
    unconfirmed: str
    unconfirmed_error: str
    drive_file_id: str
    notion_id: str
    buffer_post_id: str
    publication: Literal["PENDING", "PUBLISHED", "CANCELLED", "UNKNOWN", "FAILED"]
    publication_error: str
    next_check_at: str
    # Notion 예약 상태 동기화 재시도 가능 시각(UTC ISO). Buffer 확인 시각과 분리
    scheduled_sync_after: str
    verification_ref: str
    permalink: str
    cleanup_verified: bool
