import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import reelforge.evaluation as ev

DATA = Path(__file__).resolve().parents[2] / "evals/v2"
TIL = ev.TilIdentity("run", "volume@1", "v2")
EVENT = ev.EvaluationEvent(TIL, "ev1", "judge")


def til_sources(line: int) -> list[dict[str, str]]:
    lines = (DATA / "til/evidence-input.jsonl").read_text(encoding="utf-8").splitlines()
    sources: list[dict[str, str]] = json.loads(lines[line - 1])["draft"]["sources"]
    return sources


def test_f1_preserves_evidence_text_by_id() -> None:
    sources = til_sources(1)
    evidence = tuple(ev.Evidence(TIL, s["ref"], s["text"]) for s in sources)
    record = ev.EvaluationFindings(EVENT, evidence)
    assert {e.ref: e.text for e in record.evidence} == {s["ref"]: s["text"] for s in sources}


def test_f5_duplicate_id_is_not_overwritten() -> None:
    evidence = tuple(ev.Evidence(TIL, s["ref"], s["text"]) for s in til_sources(5))
    with pytest.raises(ValueError):
        ev.EvaluationFindings(EVENT, evidence)


@pytest.mark.parametrize(("ref", "text"), [("", "ok"), (" ", "ok"), ("E01", " "), ("E01", "")])
def test_evidence_requires_ref_and_body(ref: str, text: str) -> None:
    with pytest.raises(ValueError):
        ev.Evidence(TIL, ref, text)


def test_evidence_cannot_cross_targets() -> None:
    other = replace(TIL, run_id="other")
    with pytest.raises(ValueError):
        ev.EvaluationFindings(EVENT, (ev.Evidence(other, "E01", "body"),))
    with pytest.raises(ValueError):
        ev.Evidence(TIL, "volume@2#1", "body")


BOARD = ev.StoryboardIdentity("run", "pilot", 1, "volume@1", "p", "t", "v2", "s")
PILOT = replace(EVENT, target=BOARD)


def pilot_scene(line: int, scene_id: str) -> tuple[tuple[ev.Evidence, ...], dict[str, Any]]:
    lines = (DATA / "storyboard/pilot-input.jsonl").read_text(encoding="utf-8").splitlines()
    row = json.loads(lines[line - 1])
    evidence = tuple(ev.Evidence(BOARD, k, v) for k, v in row["context"]["sources"].items())
    scene = next(s for s in row["candidate"]["scenes"] if s["id"] == scene_id)
    return evidence, scene


@pytest.mark.parametrize(
    ("line", "field", "wrong_value"),
    [
        pytest.param(8, "visual.right", "named volume 파일: 없어짐", id="V1"),
        pytest.param(9, "screen", "양쪽 모두 없어짐을 표시한다.", id="V2"),
    ],
)
def test_pilot_preserves_the_field_that_reverses_the_result(
    line: int, field: str, wrong_value: str
) -> None:
    evidence, scene = pilot_scene(line, "s4")
    value = scene["visual"]["right"] if field == "visual.right" else scene["screen"]
    assert value == wrong_value
    issue = ev.Finding(
        "F1",
        ev.FindingLocation(field, scene["id"]),
        "conflict",
        "high",
        value,
        "Show retained files",
        tuple(scene["refs"]),
    )
    record = ev.EvaluationFindings(PILOT, evidence, (issue,))
    (saved,) = record.findings
    assert (saved.location.scene_id, saved.location.field) == ("s4", field)
    assert saved.evidence_refs == ("volume@1#3", "volume@1#4")


def test_v9_rejects_unregistered_scene_evidence() -> None:
    evidence, scene = pilot_scene(16, "s5")
    assert scene["refs"] == ["volume@9#6"]
    issue = ev.Finding(
        "F1",
        ev.FindingLocation("refs", scene["id"]),
        "reference",
        "high",
        "Unknown revision",
        "Check the source version",
        tuple(scene["refs"]),
    )
    with pytest.raises(ValueError):
        ev.EvaluationFindings(PILOT, evidence, (issue,))


def test_til_rejects_scene_and_duplicate_findings() -> None:
    source = ev.Evidence(TIL, "E01", "Volume persists")
    issue = ev.Finding(
        "F1",
        ev.FindingLocation("answer"),
        "claim",
        "high",
        "Wrong lifetime",
        "Separate lifetimes",
        ("E01",),
    )
    assert ev.EvaluationFindings(EVENT, (source,), (issue,)).findings == (issue,)
    with pytest.raises(ValueError):
        ev.EvaluationFindings(EVENT, (source,), (issue, issue))
    with pytest.raises(ValueError):
        ev.EvaluationFindings(
            EVENT, (source,), (replace(issue, location=ev.FindingLocation("visual", "s3")),)
        )
    for refs in ((), ("E01", "E01"), (" ",)):
        with pytest.raises(ValueError):
            replace(issue, evidence_refs=refs)


def test_requests_track_required_and_optional_edits_separately() -> None:
    note = ev.Finding(
        "F1",
        ev.FindingLocation("subtitle", "s3"),
        "length",
        "warn",
        "Hard to read",
        "Shorten",
        (),
        evidence_required=False,
    )
    edit = ev.ImprovementRequest("R1", "F1", "Shorten subtitle", False)
    fix = ev.ImprovementRequest("R2", "F2", "Keep the file visible", True)
    conflict = ev.Finding(
        "F2",
        ev.FindingLocation("visual", "s3"),
        "conflict",
        "high",
        "File disappears",
        "Show file",
        ("E01",),
    )
    record = ev.EvaluationFindings(
        PILOT, (ev.Evidence(BOARD, "E01", "File remains"),), (note, conflict), (edit, fix)
    )
    assert {f.finding_id for f in record.findings} == {"F1", "F2"}
    assert not hasattr(record, "verdict")
    assert {r.request_id: r.required for r in record.requests} == {"R1": False, "R2": True}
    assert replace(record, requests=()).findings == record.findings
    with pytest.raises(ValueError):
        replace(record, requests=(edit, replace(fix, request_id="R1")))
    with pytest.raises(ValueError):
        replace(record, requests=(replace(edit, finding_id="F99"),))
    with pytest.raises(ValueError):
        replace(edit, required=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        replace(edit, instruction=" ")
    with pytest.raises(ValueError):
        replace(edit, request_id="")


@pytest.mark.parametrize(
    "field", ["finding_id", "error_type", "severity", "description", "suggestion"]
)
def test_finding_requires_meaningful_details(field: str) -> None:
    issue = ev.Finding(
        "F1",
        ev.FindingLocation("answer"),
        "claim",
        "high",
        "Wrong lifetime",
        "Separate lifetimes",
        ("E01",),
    )
    with pytest.raises(ValueError):
        replace(issue, **{field: " "})  # type: ignore[arg-type]


def test_optional_evidence_still_rejects_unknown_refs() -> None:
    note = ev.Finding(
        "F1",
        ev.FindingLocation("title"),
        "copy",
        "warn",
        "Too long",
        "Shorten",
        ("unknown",),
        evidence_required=False,
    )
    with pytest.raises(ValueError):
        ev.EvaluationFindings(EVENT, (), (note,))


@pytest.mark.parametrize(
    "scene_id", [3, 0, -1, True, "", "3", "s", "s0", "s01", "s-1", "S1", "s1.2", "s１", "s1\n"]
)
def test_rejects_noncanonical_scene_ids(scene_id: object) -> None:
    with pytest.raises(ValueError):
        ev.FindingLocation("visual", scene_id)  # type: ignore[arg-type]


@pytest.mark.parametrize("scene_id", [None, "s1", "s10"])
def test_preserves_optional_scene_id(scene_id: str | None) -> None:
    assert ev.FindingLocation("screen", scene_id).scene_id == scene_id


def test_two_requests_for_one_finding_keep_distinct_ids() -> None:
    issue = ev.Finding(
        "F1",
        ev.FindingLocation("visual.right", "s4"),
        "conflict",
        "high",
        "File disappears",
        "Show the retained file",
        ("E01",),
    )
    requests = (
        ev.ImprovementRequest("R1", "F1", "Restore the file", True),
        ev.ImprovementRequest("R2", "F1", "Highlight the volume", False),
    )
    record = ev.EvaluationFindings(
        PILOT, (ev.Evidence(BOARD, "E01", "File remains"),), (issue,), requests
    )
    assert {r.request_id: (r.finding_id, r.required) for r in record.requests} == {
        "R1": ("F1", True),
        "R2": ("F1", False),
    }
