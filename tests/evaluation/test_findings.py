import json
from dataclasses import replace
from pathlib import Path

import pytest

import reelforge.evaluation as ev

DATA = Path(__file__).resolve().parents[2] / "evals/v2"
TIL = ev.TilIdentity("run", "volume@1", "v2")
EVENT = ev.EvaluationEvent(TIL, "ev1", "judge")


def til_sources(line: int) -> list[dict[str, str]]:
    lines = (DATA / "til/evidence-input.jsonl").read_text().splitlines()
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


def test_scene_fields_use_only_registered_refs() -> None:
    line = (DATA / "storyboard/pilot-input.jsonl").read_text().splitlines()[15]  # V9
    row = json.loads(line)
    evidence = tuple(ev.Evidence(BOARD, k, v) for k, v in row["context"]["sources"].items())
    scenes = {s["id"]: tuple(s["refs"]) for s in row["candidate"]["scenes"]}
    visual = ev.Finding(
        "F1",
        ev.FindingLocation("visual", "s4"),
        "conflict",
        "high",
        "Files disappear",
        "Show retained files",
        scenes["s4"],
    )
    screen = replace(visual, finding_id="F2", location=ev.FindingLocation("screen", "s4"))
    record = ev.EvaluationFindings(PILOT, evidence, (visual, screen))
    assert {issue.location.field for issue in record.findings} == {"screen", "visual"}
    assert not hasattr(record, "verdict")
    invalid = replace(visual, location=ev.FindingLocation("refs", "s5"), evidence_refs=scenes["s5"])
    with pytest.raises(ValueError):
        ev.EvaluationFindings(PILOT, evidence, (invalid,))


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
            EVENT, (source,), (replace(issue, location=ev.FindingLocation("visual", 3)),)
        )
    for refs in ((), ("E01", "E01"), (" ",)):
        with pytest.raises(ValueError):
            replace(issue, evidence_refs=refs)


def test_requests_track_required_and_optional_edits_separately() -> None:
    note = ev.Finding(
        "F1",
        ev.FindingLocation("subtitle", 3),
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
        ev.FindingLocation("visual", 3),
        "conflict",
        "high",
        "File disappears",
        "Show file",
        ("E01",),
    )
    record = ev.EvaluationFindings(
        PILOT, (ev.Evidence(BOARD, "E01", "File remains"),), (note, conflict), (edit, fix)
    )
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
