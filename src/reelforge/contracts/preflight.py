"""전송 직전의 검사 결과. 보관한 결과를 다음 전송의 권한으로 쓰지 않는다."""

from typing import Literal, Self

from pydantic import model_validator

from .base import Contract, Identifier, Moment, Version
from .documents import DocumentRef, SourceRef

type Purpose = Literal[
    "REFINE_TIL",
    "EVALUATE_TIL",
    "GENERATE_STORYBOARD",
    "EVALUATE_STORYBOARD",
    "REVISE_STORYBOARD",
    "SYNTHESIZE_VOICE",
    "LANGFUSE",
]
TRACE_FIELDS = frozenset(
    {"step", "model", "tokens", "duration", "error_type", "tier", "environment"}
)


def check_fields(allowed: tuple[str, ...], actual: set[str]) -> bool:
    """실제 입력과 출력의 필드 경로를 합쳐 대조한다. 값은 받지 않는다."""
    return bool(actual) and actual.issubset(allowed)


def check_trace_fields(
    allowed: tuple[str, ...],
    actual: set[str],
    *,
    tier: str | None = None,
    environment: str | None = None,
    approved_environments: frozenset[str] = frozenset(),
) -> bool:
    """이번에 보낼 논리 필드와 두 설정값을 확인한다. 검사 기록에는 값이 남지 않는다."""
    if not TRACE_FIELDS.issuperset(allowed) or not check_fields(allowed, actual):
        return False
    if ("tier" in actual) != (tier is not None):
        return False
    if tier is not None and tier not in ("LUNA", "SOL", "TERA"):
        return False
    if ("environment" in actual) != (environment is not None):
        return False
    if environment is None:
        return True
    return (
        isinstance(environment, str)
        and bool(environment.strip())
        and isinstance(approved_environments, frozenset)
        and environment in approved_environments
    )


class TransmissionCheck(Contract):
    source: SourceRef | None = None
    target_id: Identifier | None = None
    version: Version | None = None
    purpose: Purpose
    service: Identifier
    project: Identifier
    checked_at: Moment
    allowed_fields: tuple[Identifier, ...] = ()
    sharing_ok: bool | None = None
    fields_ok: bool | None = None
    redaction_ok: bool | None = None

    @model_validator(mode="after")
    def check_target(self) -> Self:
        if self.source is not None:
            if (
                self.purpose not in ("REFINE_TIL", "LANGFUSE")
                or self.target_id is not None
                or self.version is not None
            ):
                raise ValueError("원문과 정제본의 참조를 혼용할 수 없습니다")
        elif self.target_id is None or self.version is None or self.purpose == "REFINE_TIL":
            raise ValueError("대상과 판본을 확인해야 합니다")
        elif self.purpose in ("EVALUATE_TIL", "GENERATE_STORYBOARD"):
            DocumentRef(document_id=self.target_id, version=self.version)
        return self

    @property
    def _common_reason(self) -> str | None:
        if self.sharing_ok is not True:
            return "SHARING_UNVERIFIED"
        if not self.allowed_fields or self.fields_ok is not True:
            return "FIELDS_UNVERIFIED"
        if self.purpose == "LANGFUSE" and not TRACE_FIELDS.issuperset(self.allowed_fields):
            return "TRACE_FIELD_DENIED"
        if self.redaction_ok is not True:
            return "REDACTION_UNVERIFIED"
        return None

    @property
    def reason(self) -> str | None:
        if reason := self._common_reason:
            return reason
        if self.purpose == "LANGFUSE" and {"tier", "environment"}.intersection(self.allowed_fields):
            return "TRACE_VALUES_UNVERIFIED"
        return None

    def allows_trace(
        self,
        actual: set[str],
        *,
        tier: str | None = None,
        environment: str | None = None,
        approved_environments: frozenset[str] = frozenset(),
    ) -> bool:
        """저장된 검사 결과와 이번 전송의 실제 항목 및 설정값을 함께 확인한다."""
        return (
            self.purpose == "LANGFUSE"
            and self._common_reason is None
            and check_trace_fields(
                self.allowed_fields,
                actual,
                tier=tier,
                environment=environment,
                approved_environments=approved_environments,
            )
        )

    @property
    def allowed(self) -> bool:
        return self.reason is None


class RefinementBatch(Contract):
    """한 정제 요청의 실제 원문 목록과 이번 호출에 대한 개별 검사 결과."""

    sources: tuple[SourceRef, ...]
    service: Identifier
    project: Identifier
    checks: tuple[TransmissionCheck, ...]

    @property
    def allowed(self) -> bool:
        expected = set(self.sources)
        return (
            bool(expected)
            and len(expected) == len(self.sources) == len(self.checks)
            and expected == {check.source for check in self.checks}
            and all(
                check.purpose == "REFINE_TIL"
                and check.service == self.service
                and check.project == self.project
                and check.allowed
                for check in self.checks
            )
        )
