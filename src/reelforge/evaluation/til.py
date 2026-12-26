"""Local TIL assessments from evaluator observations, independent of storyboard scoring."""

import re
from dataclasses import astuple, dataclass
from typing import Literal

from .application import bind_evaluation
from .domain import EvaluationEvent, EvaluationFindings, TilIdentity, _refs, _text


@dataclass(frozen=True, repr=False)
class Claim:
    statement: str
    basis: Literal["DOCUMENT", "EXECUTION", "EXPERIENCE", "INFERENCE"]
    support: Literal["SUPPORTED", "UNSUPPORTED", "MISSING", "CONFLICT"]
    refs: tuple[str, ...]

    def __post_init__(self) -> None:
        _text(self.statement, "statement")
        if self.basis not in ("DOCUMENT", "EXECUTION", "EXPERIENCE", "INFERENCE"):
            raise ValueError("Invalid basis")
        if self.support not in ("SUPPORTED", "UNSUPPORTED", "MISSING", "CONFLICT"):
            raise ValueError("Invalid support")
        _refs(self.refs, required=self.support == "SUPPORTED")


def _restricted(value: object) -> bool:
    # Walk the local record before serialization can escape whitespace in a marker.
    if isinstance(value, tuple):
        return any(_restricted(item) for item in value)
    return isinstance(value, str) and re.search(r"공유\s*금지|\[FAKE_ONLY\]", value) is not None


@dataclass(frozen=True, repr=False)
class Assessment:
    record: EvaluationFindings
    markdown: str
    question: str
    conditions: str
    claims: tuple[Claim, ...]
    answers_one_question: bool
    sharing_allowed: bool

    def __post_init__(self) -> None:
        if not isinstance(self.record, EvaluationFindings) or not isinstance(
            self.record.event.target, TilIdentity
        ):
            raise ValueError("Expected a TIL evaluation")
        _text(self.markdown, "markdown")
        _text(self.question, "question")
        _text(self.conditions, "conditions")
        if type(self.answers_one_question) is not bool or type(self.sharing_allowed) is not bool:
            raise ValueError("Explicit answers required")
        if not isinstance(self.claims, tuple) or not self.claims:
            raise ValueError("Missing claims")
        registered = {e.ref for e in self.record.evidence}
        for claim in self.claims:
            if not isinstance(claim, Claim) or not registered.issuperset(claim.refs):
                raise ValueError("Invalid claim or unknown evidence")

    @property
    def release(self) -> Literal["CLEAR", "BLOCK"]:
        if not self.sharing_allowed or _restricted(astuple(self)):
            return "BLOCK"
        return "CLEAR"

    @property
    def decision(self) -> Literal["READY", "REJECT", "HOLD"]:
        if any(c.support == "UNSUPPORTED" for c in self.claims):
            return "REJECT"
        if not self.answers_one_question or any(c.support != "SUPPORTED" for c in self.claims):
            return "HOLD"
        return "READY"


def evaluate(
    target: TilIdentity, current: Assessment | None, *, duplicate: bool
) -> Assessment | Literal["SKIP"]:
    if type(duplicate) is not bool:
        raise ValueError("Invalid duplicate flag")
    if duplicate:
        return "SKIP"
    if not isinstance(current, Assessment):
        raise ValueError("Missing assessment")
    bind_evaluation(target, current.record.event)
    return current


def _validate_pair(before: EvaluationEvent, after: EvaluationEvent) -> None:
    if not isinstance(before.target, TilIdentity) or not isinstance(after.target, TilIdentity):
        raise ValueError("Expected two TIL events")
    old = before.target
    new = after.target
    name, version = old.til_version.split("@")
    revised_name, revision = new.til_version.split("@")
    if (
        before.evaluation_id == after.evaluation_id
        or old.run_id != new.run_id
        or old.rubric_version != new.rubric_version
        or name != revised_name
        or int(revision) <= int(version)
    ):
        raise ValueError("Expected a later evaluation of the same TIL")


@dataclass(frozen=True)
class Comparison:
    original: Assessment
    refined: Assessment
    requests_resolved: bool
    facts_and_limits_preserved: bool
    new_errors: bool

    def __post_init__(self) -> None:
        checks = (self.requests_resolved, self.facts_and_limits_preserved, self.new_errors)
        if any(type(value) is not bool for value in checks):
            raise ValueError("Explicit comparison required")
        if not isinstance(self.original, Assessment) or not isinstance(self.refined, Assessment):
            raise ValueError("Expected two assessments")
        _validate_pair(self.original.record.event, self.refined.record.event)

    @property
    def adopted(self) -> bool:
        return (
            self.refined.decision == "READY"
            and self.requests_resolved
            and self.facts_and_limits_preserved
            and not self.new_errors
        )

    def external_markdown(self) -> str | None:
        if not self.adopted or self.original.release != "CLEAR" or self.refined.release != "CLEAR":
            return None
        return self.refined.markdown
