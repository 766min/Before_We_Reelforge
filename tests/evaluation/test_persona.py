import json
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from reelforge.evaluation import EvaluationEvent, EvaluationFindings, StoryboardIdentity
from reelforge.evaluation.persona import IndependentInput, Observation, PersonaEvent, evaluate
from storyboard import pilot

V2 = Path(__file__).resolve().parents[2] / "evals/v2"
FULL = (("facts", 35), ("flow", 25), ("visual", 20), ("persona", 10), ("common", 10))
GATES = dict.fromkeys("Q1 Q2 Q3 Q4 Q5 speaker evidence template screen_match".split(), "YES")


def example(
    suite: str = "pilot", line: int = 1
) -> tuple[StoryboardIdentity, pilot.PilotInput, dict[str, Any]]:
    rows = (V2 / f"storyboard/{suite}-input.jsonl").read_text(encoding="utf-8").splitlines()
    row = json.loads(rows[line - 1])
    c, b = row["context"], row["candidate"]
    source = pilot.PilotInput.model_validate(
        dict(
            topic=c["question"],
            answer="hidden answer",
            visual_requirement=c["visual_requirement"],
            channel=c["channel"],
            persona=dict(speaker_id=b["speaker_id"], guide=c["profile"]),
            sources=[dict(ref=k, text=v) for k, v in c["sources"].items()],
        )
    )
    for scene in b["scenes"]:
        scene["evidence_refs"] = scene.pop("refs")
        scene.pop("id")
    board = pilot.Storyboard.model_validate(
        dict(
            status="OK",
            hook_type="question",
            title=b["title"],
            caption=b["caption"],
            scenes=b["scenes"],
        )
    )
    saved = pilot.to_saved(
        board,
        candidate_id=b["candidate_id"],
        version=b["version"],
        speaker_id=b["speaker_id"],
        persona_version=b["persona_version"],
    )
    target = StoryboardIdentity(
        "run",
        b["candidate_id"],
        b["version"],
        source.sources[0].ref.split("#")[0],
        b["persona_version"],
        saved["template_version"],
        "v2",
        "p1",
    )
    return target, source, saved


@pytest.mark.parametrize("suite", ["pilot", "practice"])
def test_only_current_render_and_context(suite: str) -> None:
    target, source, saved = example(suite)
    packet = IndependentInput(target, source, saved)
    payload = packet.payload()
    assert payload["storyboard"] == saved
    assert payload["context"] == source.model_dump(exclude={"answer", "revision"})
    source.sources.clear()
    payload["storyboard"]["scenes"].clear()
    assert packet.payload()["storyboard"] == saved
    assert packet.payload()["context"]["sources"]


@pytest.mark.parametrize("line", [1, 8, 9])
def test_semantic_reversal_is_an_observation(line: int) -> None:
    target, source, saved = example(line=line)
    packet = IndependentInput(target, source, saved)
    report = EvaluationFindings(PersonaEvent(target, "e", "judge", packet.request), ())
    result = evaluate(
        packet,
        report,
        FULL,
        GATES,
        expected=packet.request,
        evidence_points=10,
        fabricated_experience=False,
        fact_reversal=line != 1,
    )
    assert result.score.decision == ("PASS" if line == 1 else "EXCLUDE")
    assert result.report == report
    assert result.content_sha256 == saved["content_sha256"]


def test_unknown_reference_and_invalid_highlight() -> None:
    with pytest.raises(ValueError, match="reference"):
        IndependentInput(*example(line=16))
    target, source, saved = example()
    saved["scenes"][1]["visual"]["highlight_steps"] = [99]
    with pytest.raises(ValueError, match="highlight_steps"):
        IndependentInput(target, source, saved)


@pytest.mark.parametrize(
    "key",
    [
        "title",
        "version",
        "candidate_id",
        "persona_version",
        "speaker_id",
        "template_version",
        "content_sha256",
    ],
)
def test_wrong_snapshot(key: str) -> None:
    target, source, saved = example()
    saved[key] = 2 if key == "version" else "changed"
    if key not in {"title", "content_sha256"}:
        saved["content_sha256"] = pilot._content_sha256(saved)
    with pytest.raises(ValueError):
        IndependentInput(target, source, saved)


def test_limits() -> None:
    rows = yaml.safe_load((V2 / "workflow/boundaries.yaml").read_text(encoding="utf-8"))
    for row in rows:
        assert bool(pilot.length_warnings(row["narration_by_scene"])) == (
            row["expected"]["action"] == "WARN"
        ), row["id"]


def test_revision_is_private_and_report_must_match() -> None:
    from dataclasses import replace

    target, source, saved = example()
    source.revision = pilot.Revision(
        candidate_id=target.candidate_id,
        previous_version=1,
        previous_storyboard=saved,
        feedback=[pilot.Feedback(location="title", detail="private", evidence_refs=[])],
    )
    next_board = {**saved, "version": 2}
    next_board["content_sha256"] = pilot._content_sha256(next_board)
    packet = IndependentInput(replace(target, version=2), source, next_board)
    assert "private" not in json.dumps(packet.payload())
    with pytest.raises(ValueError, match="target"):
        evaluate(
            packet,
            EvaluationFindings(PersonaEvent(target, "e", "judge", packet.request), ()),
            FULL,
            GATES,
            expected=packet.request,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        )


@pytest.mark.parametrize("size", [20, 21])
def test_short_board_and_subtitles_only_warn(size: int) -> None:
    target, source, saved = example()
    saved["scenes"] = saved["scenes"][:1]
    saved["scenes"][0]["subtitle"] = "가 " * size
    saved["content_sha256"] = pilot._content_sha256(saved)
    packet = IndependentInput(target, source, saved)
    result = evaluate(
        packet,
        EvaluationFindings(PersonaEvent(target, "e", "judge", packet.request), ()),
        FULL,
        GATES,
        expected=packet.request,
        evidence_points=10,
        fabricated_experience=False,
        fact_reversal=False,
    )
    assert result.score.decision == "PASS"
    assert any("subtitle" in w for w in result.warnings) == (size > 20)
    assert any("200" in w for w in result.warnings)
    assert any("장면" in w for w in result.warnings)


@pytest.mark.parametrize(
    "field,text_changed",
    [("visual.right", False), ("visual.missing", False), ("visual.right", True)],
)
def test_result_evidence_and_location(field: str, text_changed: bool) -> None:
    from reelforge.evaluation import Evidence, Finding, FindingLocation

    target, source, saved = example(line=8)
    ref = source.sources[3]
    evidence = Evidence(target, ref.ref, "wrong" if text_changed else ref.text)
    finding = Finding(
        "F1",
        FindingLocation(field, "s4"),
        "conflict",
        "high",
        "wrong outcome",
        "show retained files",
        (ref.ref,),
    )
    packet = IndependentInput(target, source, saved)
    report = EvaluationFindings(
        PersonaEvent(target, "e", "judge", packet.request), (evidence,), (finding,)
    )
    if text_changed or field.endswith("missing"):
        with pytest.raises(ValueError, match="evidence|location"):
            evaluate(
                packet,
                report,
                FULL,
                GATES,
                expected=packet.request,
                evidence_points=10,
                fabricated_experience=False,
                fact_reversal=True,
            )
    else:
        assert (
            evaluate(
                packet,
                report,
                FULL,
                GATES,
                expected=packet.request,
                evidence_points=10,
                fabricated_experience=False,
                fact_reversal=True,
            ).report
            == report
        )


def test_whole_board_location() -> None:
    from reelforge.evaluation import Finding, FindingLocation

    target, source, saved = example()
    packet = IndependentInput(target, source, saved)
    event = PersonaEvent(target, "e", "judge", packet.request)
    issue = Finding("F", FindingLocation("$"), "flow", "low", "two topics", "choose one", (), False)
    report = EvaluationFindings(event, (), (issue,))
    assert (
        evaluate(
            packet,
            report,
            FULL,
            GATES,
            expected=packet.request,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        ).report
        == report
    )


def test_duplicate_gate_list_is_not_a_mapping() -> None:
    target, source, saved = example()
    packet = IndependentInput(target, source, saved)
    report = EvaluationFindings(PersonaEvent(target, "e", "judge", packet.request), ())
    with pytest.raises(ValueError):
        evaluate(
            packet,
            report,
            FULL,
            [("Q1", "NO"), *GATES.items()],  # type: ignore[arg-type]
            expected=packet.request,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        )


def test_cannot_replay_pass_on_different_valid_board() -> None:
    target, source, saved = example()
    original = IndependentInput(target, source, saved)
    report = EvaluationFindings(PersonaEvent(original.target, "e", "judge", original.request), ())
    saved["title"] = "Different title"
    saved["content_sha256"] = pilot._content_sha256(saved)
    other = IndependentInput(target, source, saved, request_id=original.request_id)
    with pytest.raises(ValueError):
        evaluate(
            other,
            report,
            FULL,
            GATES,
            expected=other.request,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        )


def test_unregistered_short_reference() -> None:
    from reelforge.evaluation import Evidence

    target, source, saved = example()
    packet = IndependentInput(target, source, saved)
    report = EvaluationFindings(
        PersonaEvent(target, "e", "judge", packet.request), (Evidence(target, "E01", "fake"),)
    )
    with pytest.raises(ValueError):
        evaluate(
            packet,
            report,
            FULL,
            GATES,
            expected=packet.request,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        )


@pytest.mark.parametrize(
    "change", ["source", "guide", "visual", "aliases", "request_id", "ledger", "content", "unbound"]
)
def test_input_and_recorded_request_must_both_match(change: str) -> None:
    target, source, saved = example()
    first = IndependentInput(target, source, saved)
    from dataclasses import replace

    if change == "source":
        source.sources[0].text = "Different text"
    elif change == "guide":
        source.persona.guide = "Other persona"
    elif change == "visual":
        source.visual_requirement = "Other requirement"
    next_input = IndependentInput(
        target,
        source,
        saved,
        request_id="another" if change == "request_id" else first.request_id,
        aliases=(("E01", source.sources[0].ref),) if change == "aliases" else (),
    )
    event: EvaluationEvent = PersonaEvent(target, "e", "judge", first.request)
    expected = next_input.request
    if change == "ledger":
        expected = replace(expected, input_sha256="0" * 64)
    elif change == "content":
        expected = replace(expected, content_sha256="0" * 64)
    elif change == "unbound":
        event = EvaluationEvent(target, "e", "judge")
    with pytest.raises(ValueError, match="request"):
        evaluate(
            next_input,
            EvaluationFindings(event, ()),
            FULL,
            GATES,
            expected=expected,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        )


@pytest.mark.parametrize(
    "case", ["alias", "unknown", "wrong", "duplicate", "observation", "fake", "spoof"]
)
def test_source_aliases_and_observations(case: str) -> None:
    from reelforge.evaluation import Evidence, Finding, FindingLocation

    target, source, saved = example()
    ref = source.sources[0]
    aliases = (("E01", ref.ref),)
    if case in ("unknown", "duplicate"):
        with pytest.raises(ValueError, match="alias"):
            IndependentInput(
                target,
                source,
                saved,
                aliases=aliases * 2 if case == "duplicate" else (("E01", "volume@1#999"),),
            )
        return
    packet = IndependentInput(target, source, saved, aliases=aliases)
    item = Evidence(target, "E01", ref.text if case != "wrong" else source.sources[1].text)
    if case in ("observation", "fake", "spoof"):
        kind = Evidence if case == "spoof" else Observation
        item = kind(
            target, "board:s1.screen", "fake" if case == "fake" else saved["scenes"][0]["screen"]
        )
    finding = Finding(
        "f", FindingLocation("screen", "s1"), "flow", "low", "detail", "fix", (item.ref,)
    )
    report = EvaluationFindings(
        PersonaEvent(target, "e", "judge", packet.request), (item,), (finding,)
    )
    if case in ("wrong", "fake", "spoof"):
        with pytest.raises(ValueError):
            evaluate(
                packet,
                report,
                FULL,
                GATES,
                expected=packet.request,
                evidence_points=10,
                fabricated_experience=False,
                fact_reversal=False,
            )
        return
    result = evaluate(
        packet,
        report,
        FULL,
        GATES,
        expected=packet.request,
        evidence_points=10,
        fabricated_experience=False,
        fact_reversal=False,
    )
    canonical = ref.ref if case == "alias" else "board:s1.screen"
    assert result.report.findings[0].evidence_refs == (canonical,)
    assert result.report.evidence[0].ref == canonical
    assert isinstance(result.report.evidence[0], Observation) == (case == "observation")
