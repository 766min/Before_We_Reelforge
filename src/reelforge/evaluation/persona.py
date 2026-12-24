"""Bind a current pilot render to independent observations and the scoring policy."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import InitVar, asdict, dataclass, field, replace
from typing import Any
from uuid import uuid4

from storyboard import pilot

from .application import bind_evaluation
from .domain import (
    EvaluationEvent,
    EvaluationFindings,
    Evidence,
    StoryboardIdentity,
    _identifier,
    _refs,
)
from .scoring import StoryboardScore, score_storyboard


@dataclass(frozen=True)
class Request:
    """Application-owned values captured before dispatch and retrieved before saving."""

    request_id: str
    input_sha256: str
    content_sha256: str


@dataclass(frozen=True)
class PersonaEvent(EvaluationEvent):
    request: Request


@dataclass(frozen=True)
class Observation(Evidence):
    """Exact storyboard text, keyed by board:title or board:s4.visual.right."""


@dataclass(frozen=True, repr=False)
class IndependentInput:
    target: StoryboardIdentity
    source: InitVar[pilot.PilotInput]
    saved: InitVar[dict[str, Any]]
    request_id: str = field(default_factory=lambda: uuid4().hex, kw_only=True)
    aliases: tuple[tuple[str, str], ...] = field(default=(), kw_only=True)
    request: Request = field(init=False)
    _snapshot: str = field(init=False)

    def __post_init__(self, source: pilot.PilotInput, saved: dict[str, Any]) -> None:
        _identifier(self.request_id, "request_id")
        data = _snapshot(self.target, source, saved)
        sources = {item["ref"] for item in data["context"]["sources"]}
        if not isinstance(self.aliases, tuple):
            raise ValueError("Expected immutable aliases")
        aliases: dict[str, str] = {}
        for pair in self.aliases:
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise ValueError("Invalid alias pair")
            name, ref = pair
            _identifier(name, "alias")
            if "#" in name or ":" in name or name in aliases or ref not in sources:
                raise ValueError("Invalid source alias")
            aliases[name] = ref
        data["aliases"] = aliases
        snapshot = json.dumps(data, sort_keys=True, separators=(",", ":"))
        identity = json.dumps(asdict(self.target), sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256((identity + "\n" + snapshot).encode("utf-8")).hexdigest()
        object.__setattr__(self, "_snapshot", snapshot)
        object.__setattr__(
            self, "request", Request(self.request_id, digest, data["storyboard"]["content_sha256"])
        )

    def payload(self) -> dict[str, Any]:
        """Give each caller a fresh copy, without revision history or the answer."""
        data: dict[str, Any] = json.loads(self._snapshot)
        return data


def _snapshot(
    target: StoryboardIdentity, source: pilot.PilotInput, saved: dict[str, Any]
) -> dict[str, Any]:
    board = pilot.validate_saved(saved)
    # Validate the current generation fields again, even if a mutable model was edited.
    current = pilot.PilotInput.model_validate(source.model_dump(exclude={"revision"}), strict=True)
    if current.missing():
        raise ValueError("Incomplete pilot context")
    if not isinstance(target, StoryboardIdentity) or (
        board.candidate_id,
        board.version,
        board.persona_version,
        board.template_version,
        board.speaker_id,
    ) != (
        target.candidate_id,
        target.version,
        target.persona_version,
        target.template_version,
        current.persona.speaker_id,
    ):
        raise ValueError("Storyboard identity mismatch")
    refs = {item.ref for item in current.sources}
    if any(ref.split("#")[0] != target.til_version for ref in refs):
        raise ValueError("Source revision mismatch")
    for n, scene in enumerate(board.scenes, 1):
        if scene.scene_id != f"s{n}":
            raise ValueError("Invalid scene order")
        _refs(tuple(scene.evidence_refs), required=False)
        if not refs.issuperset(scene.evidence_refs):
            raise ValueError("Unknown scene reference")
    context = current.model_dump(
        include={"mode", "topic", "channel", "visual_requirement", "persona", "sources"}
    )
    return {"context": context, "storyboard": board.model_dump()}


@dataclass(frozen=True, repr=False)
class Result:
    report: EvaluationFindings
    content_sha256: str
    warnings: tuple[str, ...]
    areas: tuple[tuple[str, int], ...]
    gates: tuple[tuple[str, str], ...]
    evidence_points: int
    fabricated_experience: bool
    fact_reversal: bool
    score: StoryboardScore


def _resolve_evidence(report: EvaluationFindings, data: dict[str, Any]) -> EvaluationFindings:
    saved = data["storyboard"]
    sources = {s["ref"]: s["text"] for s in data["context"]["sources"]}
    fields = {key: saved[key] for key in ("title", "caption", "hook_type")}
    fields.update({scene["scene_id"]: scene for scene in saved["scenes"]})
    resolved: dict[str, str] = {}
    for item in report.evidence:
        if isinstance(item, Observation):
            path = item.ref.removeprefix("board:")
            if path == item.ref or not pilot.has_place(saved, path):
                raise ValueError("Unknown observation location")
            value: Any = fields
            for key in path.split("."):
                if not isinstance(value, dict) or key not in value:
                    raise ValueError("Unknown observation location")
                value = value[key]
            if value != item.text:
                raise ValueError("Mismatched observation text")
            resolved[item.ref] = item.ref
        else:
            ref = data["aliases"].get(item.ref, item.ref)
            if sources.get(ref) != item.text:
                raise ValueError("Mismatched source evidence")
            resolved[item.ref] = ref
    return replace(
        report,
        evidence=tuple(replace(item, ref=resolved[item.ref]) for item in report.evidence),
        findings=tuple(
            replace(f, evidence_refs=tuple(resolved[r] for r in f.evidence_refs))
            for f in report.findings
        ),
    )


def evaluate(
    packet: IndependentInput,
    report: EvaluationFindings,
    areas: Sequence[tuple[str, int]],
    gates: Mapping[str, str],
    *,
    expected: Request,
    evidence_points: int,
    fabricated_experience: bool,
    fact_reversal: bool,
) -> Result:
    bind_evaluation(packet.target, report.event)
    if (
        not isinstance(report.event, PersonaEvent)
        or not isinstance(expected, Request)
        or packet.request != expected
        or report.event.request != expected
    ):
        raise ValueError("Evaluation request or input mismatch")
    data = packet.payload()
    report = _resolve_evidence(report, data)
    saved = data["storyboard"]
    board = pilot.validate_saved(saved)
    for finding in report.findings:
        loc = finding.location
        path = f"{loc.scene_id}.{loc.field}" if loc.scene_id else loc.field
        if not pilot.has_place(saved, "전체" if path == "$" else path):
            raise ValueError("Unknown storyboard location")
    pairs = tuple((name, value) for name, value in areas)
    if not isinstance(gates, Mapping):
        raise ValueError("Expected gate answers as a mapping")
    answers = dict(gates)
    score = score_storyboard(
        pairs,
        answers,
        evidence_points=evidence_points,
        fabricated_experience=fabricated_experience,
        fact_reversal=fact_reversal,
    )
    return Result(
        report,
        board.content_sha256,
        tuple(pilot.render_warnings(board.scenes)),
        pairs,
        tuple(answers.items()),
        evidence_points,
        fabricated_experience,
        fact_reversal,
        score,
    )
