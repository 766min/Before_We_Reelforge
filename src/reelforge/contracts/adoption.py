"""원문 비교와 정제본 간 평가를 구별해 저장하는 TIL 채택 기록."""

from typing import Literal, Self

from pydantic import Field, model_validator

from reelforge.evaluation import TilIdentity, til

from .base import Contract, Identifier, Moment, Sha256, Text, Version
from .documents import DocumentRef, StoredTil


class AdoptionSource(Contract):
    upload_id: Identifier
    file_number: Version
    sha256: Sha256


class TilAdoption(DocumentRef):
    adoption_id: Identifier
    run_id: Identifier
    sha256: Sha256
    evaluation_id: Identifier
    sources: tuple[AdoptionSource, ...] = Field(min_length=1)
    actor: Literal["SYSTEM", "ADMIN"]
    comparison_id: Identifier | None = None
    rule_version: Identifier | None = None
    comparison_passed: bool | None = None
    decision: Literal["APPROVED", "REJECTED"]
    reason: Text | None = None
    decided_by: Identifier | None = None
    decided_at: Moment

    @model_validator(mode="after")
    def validate_decision(self) -> Self:
        if len({(s.upload_id, s.file_number) for s in self.sources}) != len(self.sources):
            raise ValueError("같은 원문을 두 번 기록할 수 없습니다")
        if (self.actor == "ADMIN") != (self.decided_by is not None):
            raise ValueError("관리자 결정에만 담당자가 필요합니다")
        if (self.decision == "REJECTED") != (self.reason is not None):
            raise ValueError("반려할 때만 사유가 필요합니다")
        if (self.comparison_id is None) != (self.rule_version is None) or (
            self.comparison_id is None and self.comparison_passed is not None
        ):
            raise ValueError("원문 비교 결과와 규칙 버전을 함께 기록하세요")
        if self.actor == "SYSTEM" and (
            self.decision != "APPROVED" or self.comparison_passed is not True
        ):
            raise ValueError("원문 비교를 통과해야 자동 채택할 수 있습니다")
        return self

    @property
    def system_key(self) -> tuple[str, str, int, str] | None:
        """시스템 채택에만 적용할 저장소의 중복 방지 키."""
        if self.actor == "ADMIN":
            return None
        return self.run_id, self.document_id, self.version, self.evaluation_id

    def matches(self, assessment: til.Assessment, current: StoredTil) -> bool:
        """평가와 파일 대조만 담당한다. 원문 권한과 이전 판 검사는 호출자가 맡는다."""
        event = assessment.record.event
        target = event.target
        return (
            self.decision == "APPROVED"
            and isinstance(target, TilIdentity)
            and target.run_id == self.run_id
            and target.til_version == self.key == current.key
            and event.evaluation_id == self.evaluation_id
            and current.sha256 == self.sha256
            and assessment.decision == "READY"
            and assessment.release == "CLEAR"
        )
