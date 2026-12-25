from typing import Literal, Self

from pydantic import model_validator

from reelforge.evaluation import EvaluationEvent, StoryboardIdentity

from .base import Contract, Identifier, Moment, Text, Version


class SelectionRecord(Contract):
    """실행 중인 Selection과 달리 저장할 때는 판본과 평가를 명시한다."""

    run_id: Identifier
    candidate_id: Identifier
    candidate_version: Version
    evaluation_id: Identifier
    rubric_version: Identifier
    selection_policy_version: Identifier
    basis: Literal["SINGLE_PASS", "TOP_SCORE", "HUMAN_CHOICE", "ADMIN_OVERRIDE"]
    selected_by: Identifier | None = None
    role: Literal["ADMIN"] | None = None
    override_reason: Text | None = None
    status: Literal["ACTIVE", "STARTED", "CLOSED"]
    selected_at: Moment

    @model_validator(mode="after")
    def check_actor(self) -> Self:
        manual = self.basis in ("HUMAN_CHOICE", "ADMIN_OVERRIDE")
        if (self.selected_by is not None) != manual or (self.role is not None) != manual:
            raise ValueError("수동 선정에만 관리자 정보가 필요합니다")
        if (self.override_reason is not None) != (self.basis == "ADMIN_OVERRIDE"):
            raise ValueError("예외 선정에만 사유가 필요합니다")
        return self

    def matches(self, event: EvaluationEvent) -> bool:
        target = event.target
        return (
            isinstance(target, StoryboardIdentity)
            and event.evaluation_id == self.evaluation_id
            and target.run_id == self.run_id
            and target.candidate_id == self.candidate_id
            and target.version == self.candidate_version
            and target.rubric_version == self.rubric_version
            and target.selection_policy_version == self.selection_policy_version
        )
