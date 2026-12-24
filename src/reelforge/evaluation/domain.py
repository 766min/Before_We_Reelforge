import re
from dataclasses import dataclass


def _identifier(value: object, name: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"\S+", value):
        raise ValueError(f"Invalid {name}")


def _source(run_id: str, til_version: str, rubric_version: str) -> None:
    _identifier(run_id, "run_id")
    _identifier(rubric_version, "rubric_version")
    if not isinstance(til_version, str) or not re.fullmatch(r"[^@#\s]+@[1-9][0-9]*", til_version):
        raise ValueError("Invalid til_version")


@dataclass(frozen=True)
class TilIdentity:
    run_id: str
    til_version: str
    rubric_version: str

    def __post_init__(self) -> None:
        _source(self.run_id, self.til_version, self.rubric_version)


@dataclass(frozen=True)
class StoryboardIdentity:
    run_id: str
    candidate_id: str
    version: int
    til_version: str
    persona_version: str
    template_version: str
    rubric_version: str
    selection_policy_version: str

    def __post_init__(self) -> None:
        _source(self.run_id, self.til_version, self.rubric_version)
        _identifier(self.candidate_id, "candidate_id")
        _identifier(self.persona_version, "persona_version")
        _identifier(self.template_version, "template_version")
        _identifier(self.selection_policy_version, "selection_policy_version")
        if type(self.version) is not int or self.version <= 0:
            raise ValueError("Invalid version")


type Target = TilIdentity | StoryboardIdentity


@dataclass(frozen=True)
class EvaluationEvent:
    target: Target
    evaluation_id: str
    evaluator: str

    def __post_init__(self) -> None:
        if not isinstance(self.target, TilIdentity | StoryboardIdentity):
            raise ValueError("Invalid target")
        _identifier(self.evaluation_id, "evaluation_id")
        _identifier(self.evaluator, "evaluator")


def _text(value: object, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid {name}")


@dataclass(frozen=True)
class Evidence:
    target: Target
    ref: str
    text: str

    def __post_init__(self) -> None:
        if not isinstance(self.target, TilIdentity | StoryboardIdentity):
            raise ValueError("Invalid evidence target")
        _identifier(self.ref, "ref")
        _text(self.text, "text")
        if "#" in self.ref:
            source, number = self.ref.split("#", 1)
            if source != self.target.til_version or not re.fullmatch("[1-9][0-9]*", number):
                raise ValueError("Invalid source revision or evidence number")


def _refs(values: tuple[str, ...], required: bool) -> None:
    if not isinstance(values, tuple) or (required and not values):
        raise ValueError("Missing references")
    for value in values:
        _identifier(value, "reference")
    if len(set(values)) != len(values):
        raise ValueError("Duplicate reference")


@dataclass(frozen=True)
class FindingLocation:
    field: str
    scene_id: str | None = None

    def __post_init__(self) -> None:
        _identifier(self.field, "field")
        if self.scene_id is not None and (
            not isinstance(self.scene_id, str) or not re.fullmatch(r"s[1-9][0-9]*", self.scene_id)
        ):
            raise ValueError("Invalid scene_id")


@dataclass(frozen=True)
class Finding:
    finding_id: str
    location: FindingLocation
    error_type: str
    severity: str
    description: str
    suggestion: str
    evidence_refs: tuple[str, ...]
    evidence_required: bool = True

    def __post_init__(self) -> None:
        _identifier(self.finding_id, "finding_id")
        if (
            not isinstance(self.location, FindingLocation)
            or type(self.evidence_required) is not bool
        ):
            raise ValueError("Invalid location or evidence requirement")
        _text(self.error_type, "error_type")
        _text(self.severity, "severity")
        _text(self.description, "description")
        _text(self.suggestion, "suggestion")
        _refs(self.evidence_refs, self.evidence_required)


@dataclass(frozen=True)
class ImprovementRequest:
    request_id: str
    finding_id: str
    instruction: str
    required: bool

    def __post_init__(self) -> None:
        _identifier(self.request_id, "request_id")
        _identifier(self.finding_id, "finding_id")
        _text(self.instruction, "instruction")
        if type(self.required) is not bool:
            raise ValueError("Invalid required flag")


@dataclass(frozen=True)
class EvaluationFindings:
    """One event with local IDs. Structural validity implies no verdict."""

    event: EvaluationEvent
    evidence: tuple[Evidence, ...]
    findings: tuple[Finding, ...] = ()
    requests: tuple[ImprovementRequest, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.event, EvaluationEvent):
            raise ValueError("Invalid event")
        if not isinstance(self.evidence, tuple) or any(
            not isinstance(item, Evidence) or item.target != self.event.target
            for item in self.evidence
        ):
            raise ValueError("Invalid evidence for target")
        refs = {item.ref for item in self.evidence}
        if len(refs) != len(self.evidence):
            raise ValueError("Duplicate evidence ref")
        if not isinstance(self.findings, tuple):
            raise ValueError("Invalid findings")
        ids: set[str] = set()
        for finding in self.findings:
            if not isinstance(finding, Finding) or finding.finding_id in ids:
                raise ValueError("Invalid or duplicate finding")
            ids.add(finding.finding_id)
            if isinstance(self.event.target, TilIdentity) and finding.location.scene_id is not None:
                raise ValueError("A TIL has no scenes")
            if not refs.issuperset(finding.evidence_refs):
                raise ValueError("Unknown evidence")
        if not isinstance(self.requests, tuple):
            raise ValueError("Invalid requests")
        request_ids: set[str] = set()
        for request in self.requests:
            if not isinstance(request, ImprovementRequest) or request.request_id in request_ids:
                raise ValueError("Invalid or duplicate request")
            request_ids.add(request.request_id)
            if request.finding_id not in ids:
                raise ValueError("Unknown finding")
