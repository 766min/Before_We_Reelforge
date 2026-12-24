"""Bind a current pilot render to independent observations and the scoring policy."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import InitVar, dataclass, field
from typing import Any

from storyboard import pilot

from .application import bind_evaluation
from .domain import EvaluationFindings, StoryboardIdentity, _refs
from .scoring import StoryboardScore, score_storyboard


@dataclass(frozen=True, repr=False)
class IndependentInput:
    target: StoryboardIdentity
    source: InitVar[pilot.PilotInput]
    saved: InitVar[dict[str, Any]]
    _snapshot: str = field(init=False)

    def __post_init__(self, source: pilot.PilotInput, saved: dict[str, Any]) -> None:
        object.__setattr__(self, "_snapshot", _snapshot(self.target, source, saved))

    def payload(self) -> dict[str, Any]:
        """Give each caller a fresh copy, without revision history or the answer."""
        data: dict[str, Any] = json.loads(self._snapshot)
        return data


def _snapshot(target: StoryboardIdentity, source: pilot.PilotInput, saved: dict[str, Any]) -> str:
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
    return json.dumps({"context": context, "storyboard": board.model_dump()})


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


def evaluate(
    packet: IndependentInput,
    report: EvaluationFindings,
    areas: Sequence[tuple[str, int]],
    gates: Mapping[str, str],
    *,
    evidence_points: int,
    fabricated_experience: bool,
    fact_reversal: bool,
) -> Result:
    bind_evaluation(packet.target, report.event)
    data = packet.payload()
    saved = data["storyboard"]
    board = pilot.validate_saved(saved)
    sources = {s["ref"]: s["text"] for s in data["context"]["sources"]}
    for item in report.evidence:
        if "#" in item.ref and sources.get(item.ref) != item.text:
            raise ValueError("Mismatched source evidence")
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
