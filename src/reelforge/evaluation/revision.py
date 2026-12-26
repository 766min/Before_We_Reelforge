"""Compare already evaluated versions locally, without changing either verdict."""

import re
from dataclasses import dataclass, replace
from typing import Literal

from . import persona, til
from .domain import (
    EvaluationEvent,
    EvaluationFindings,
    StoryboardIdentity,
    TilIdentity,
    _identifier,
)
from .scoring import StoryboardScore, score_storyboard

type Assessment = til.Assessment | persona.Result


def _observation(value: bool | None) -> None:
    if value is not None and type(value) is not bool:
        raise ValueError("Expected a boolean observation or None")


@dataclass(frozen=True)
class RequestCheck:
    request_id: str
    fixed: bool | None

    def __post_init__(self) -> None:
        _identifier(self.request_id, "request_id")
        _observation(self.fixed)


def _validate_pair(previous: EvaluationEvent, current: EvaluationEvent) -> None:
    if not isinstance(previous, EvaluationEvent) or not isinstance(current, EvaluationEvent):
        raise ValueError("Expected evaluation events")
    old, new = previous.target, current.target
    if isinstance(old, TilIdentity):
        til._validate_pair(previous, current)
        return
    if (
        not isinstance(new, StoryboardIdentity)
        or new.version <= old.version
        or replace(old, version=new.version) != new
        or previous.evaluation_id == current.evaluation_id
        or not isinstance(previous, persona.PersonaEvent)
        or not isinstance(current, persona.PersonaEvent)
        or not isinstance(previous.request, persona.Request)
        or not isinstance(current.request, persona.Request)
        or previous.request.request_id == current.request.request_id
    ):
        raise ValueError("Expected distinct requests for later versions of the same storyboard")
    for request in (previous.request, current.request):
        _identifier(request.request_id, "request_id")
        for digest in (request.input_sha256, request.content_sha256):
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("Invalid storyboard request digest")


def _bind(event: EvaluationEvent, assessment: Assessment) -> EvaluationFindings:
    if isinstance(assessment, til.Assessment) and assessment.record.event == event:
        return assessment.record
    if (
        not isinstance(assessment, persona.Result)
        or not isinstance(event, persona.PersonaEvent)
        or not isinstance(event.target, StoryboardIdentity)
        or not isinstance(assessment.report, EvaluationFindings)
        or assessment.report.event != event
        or assessment.content_sha256 != event.request.content_sha256
    ):
        raise ValueError("Assessment does not match the comparison event")
    gates = dict(assessment.gates)
    if len(gates) != len(assessment.gates) or not isinstance(assessment.score, StoryboardScore):
        raise ValueError("Invalid gates or score")
    if assessment.score != score_storyboard(
        assessment.areas,
        gates,
        evidence_points=assessment.evidence_points,
        fabricated_experience=assessment.fabricated_experience,
        fact_reversal=assessment.fact_reversal,
    ):
        raise ValueError("Inconsistent independent score")
    return assessment.report


@dataclass(frozen=True, repr=False)
class RevisionReview:
    """All check IDs belong to the previous event. Missing required checks remain unknown."""

    previous: EvaluationEvent
    current: EvaluationEvent
    checks: tuple[RequestCheck, ...]
    preserved: bool | None
    new_error: bool | None

    def __post_init__(self) -> None:
        _validate_pair(self.previous, self.current)
        _observation(self.preserved)
        _observation(self.new_error)
        if not isinstance(self.checks, tuple) or not all(
            isinstance(c, RequestCheck) for c in self.checks
        ):
            raise ValueError("Expected immutable request checks")
        if len({c.request_id for c in self.checks}) != len(self.checks):
            raise ValueError("Duplicate request check")

    def decide(
        self, previous: Assessment, current: Assessment
    ) -> Literal["ACCEPT", "REJECT", "HOLD"]:
        """Return local revision eligibility only. Never authorize release or production."""
        original = _bind(self.previous, previous)
        _bind(self.current, current)
        fixed = {c.request_id: c.fixed for c in self.checks}
        if fixed.keys() - {r.request_id for r in original.requests}:
            raise ValueError("Unknown request for the previous evaluation")
        required = [fixed.get(r.request_id) for r in original.requests if r.required]
        decision = (
            current.decision if isinstance(current, til.Assessment) else current.score.decision
        )
        if (
            decision == "HOLD"
            or None in required
            or self.preserved is None
            or self.new_error is None
        ):
            return "HOLD"
        if (
            decision in ("READY", "PASS")
            and all(required)
            and self.preserved
            and not self.new_error
        ):
            return "ACCEPT"
        return "REJECT"
