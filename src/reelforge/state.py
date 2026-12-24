"""실행 하나가 노드 사이로 넘기는 값. 파일과 본문은 넣지 않고 참조만 둔다."""

from typing import Annotated, Literal, TypedDict

from common.exceptions import ManualRequiredError


class Result(TypedDict):
    candidate_id: str
    revision: int
    score: int | None
    verdict: Literal["SCORED", "HOLD", "VERIFY_TIL", "ERROR"]
    evaluation_id: str


def merge_results(left: dict[str, Result], right: dict[str, Result]) -> dict[str, Result]:
    merged = left.copy()
    for key, row in right.items():
        if key in merged and merged[key] != row:
            raise ManualRequiredError(f"같은 평가 키에 다른 결과가 왔습니다: {key}")
        merged[key] = row
    return merged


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
    normalized_ref: str
    review_log: list[str]
    til_status: Literal["READY", "HOLD", "REJECT", "SKIP"]

    # 후보 키는 후보 버전과 평가 회차마다 새로 만든다. expected는 이번에 집계할 키다
    phase: Literal["GENERAL", "MASTER"]
    expected: list[str]
    candidates: dict[str, str]
    results: Annotated[dict[str, Result], merge_results]
    eligible_ids: list[str]
    next_action: Literal[
        "PRODUCTION_CHECK",
        "HUMAN_SELECT",
        "NEW_MASTER",
        "HUMAN_REVIEW_REQUIRED",
        "CHECK_INPUT",
        "VERIFY_TIL",
    ]

    selected_id: str
    selection_reason: Literal["AUTO", "HUMAN", "ADMIN"]
    selected_by: str
    selector_role: Literal["USER", "ADMIN"]
    selected_at: str
    override_reason: str
    production: Literal["PRODUCE", "BLOCK"]

    audio_refs: list[str]
    visual_refs: list[str]
    video_id: str
    video_version: int
    preview_ref: str
    preview_sha256: str
    qc: bool

    caption: str
    channel_id: str
    publish_at: str
    approval_digest: str
    reviewer: str
    decided_at: str
    reject_reason: str
    # 사람의 응답을 받아들이지 않은 이유. 다시 물을 때 함께 보여 준다
    answer_error: str

    drive_id: str
    notion_id: str
    buffer_post_id: str
    publication: Literal["PENDING", "PUBLISHED", "UNKNOWN", "FAILED"]
    next_check_at: str
    verification_ref: str
    permalink: str
    cleanup_verified: bool
