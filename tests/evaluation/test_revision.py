import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from reelforge.evaluation import (
    EvaluationEvent,
    EvaluationFindings,
    Evidence,
    Finding,
    FindingLocation,
    ImprovementRequest,
    StoryboardIdentity,
    TilIdentity,
    persona,
    til,
)
from reelforge.evaluation.revision import RequestCheck, RevisionReview
from reelforge.evaluation.scoring import score_storyboard

V2 = Path(__file__).resolve().parents[2] / "evals/v2"


def inputs(name: str) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in (V2 / f"{name}-input.jsonl").read_text(encoding="utf-8").splitlines()
    ]


def keys(name: str) -> list[dict[str, Any]]:
    return list(yaml.safe_load((V2 / f"{name}-key.yaml").read_text(encoding="utf-8")))


def record(event: EvaluationEvent, request: str) -> EvaluationFindings:
    finding = Finding("f", FindingLocation("$"), "gap", "major", "missing", request, ("e",))
    return EvaluationFindings(
        event,
        (Evidence(event.target, "e", "source"),),
        (finding,),
        (ImprovementRequest("r", "f", request, True),),
    )


def board(
    version: int,
    *,
    instruction: str = "show result",
    points: int = 10,
    reversal: bool = False,
    gate: str = "YES",
    candidate: str = "a",
) -> persona.Result:
    target = StoryboardIdentity(
        "run", candidate, version, "http@1", "speaker", "template", "v2", "p"
    )
    digest = str(version) * 64
    event = persona.PersonaEvent(
        target, f"ev{version}", "judge", persona.Request(f"request{version}", "a" * 64, digest)
    )
    areas = (("facts", 25 + points), ("flow", 25), ("visual", 20), ("persona", 10), ("common", 10))
    gates = dict.fromkeys("Q1 Q2 Q3 Q4 Q5 speaker evidence template screen_match".split(), "YES")
    gates["evidence"] = gate
    score = score_storyboard(
        areas, gates, evidence_points=points, fabricated_experience=False, fact_reversal=reversal
    )
    return persona.Result(
        record(event, instruction),
        digest,
        (),
        areas,
        tuple(gates.items()),
        points,
        False,
        reversal,
        score,
    )


def review(a: persona.Result, b: persona.Result) -> RevisionReview:
    return RevisionReview(a.report.event, b.report.event, (RequestCheck("r", True),), True, False)


def test_only_current_hold_blocks_a_complete_comparison() -> None:
    previous = board(1, gate="UNKNOWN")
    current = board(2)
    check = review(previous, current)
    assert previous.score.decision == "HOLD"
    assert current.score.decision == "PASS"
    assert check.decide(previous, current) == "ACCEPT"
    assert replace(check, preserved=None).decide(previous, current) == "HOLD"

    previous = board(1)
    current = board(2, gate="UNKNOWN")
    assert review(previous, current).decide(previous, current) == "HOLD"


def test_local_requests_and_unknown_observations() -> None:
    a, b = board(1), board(2)
    original = a.report.requests[0]
    a = replace(
        a, report=replace(a.report, requests=(original, replace(original, request_id="second")))
    )
    check = review(a, b)
    assert check.decide(a, b) == "HOLD"
    assert replace(check, checks=()).decide(a, b) == "HOLD"
    complete = replace(check, checks=(*check.checks, RequestCheck("second", True)))
    assert complete.decide(a, b) == "ACCEPT"
    for value, result in [(None, "HOLD"), (False, "REJECT")]:
        assert (
            replace(check, checks=(*check.checks, RequestCheck("second", value))).decide(a, b)
            == result
        )
    assert replace(complete, preserved=None).decide(a, b) == "HOLD"
    assert replace(complete, new_error=None).decide(a, b) == "HOLD"
    assert replace(complete, new_error=True).decide(a, b) == "REJECT"
    assert replace(complete, preserved=False).decide(a, b) == "REJECT"
    assert complete.decide(a, board(2, gate="UNKNOWN")) == "HOLD"
    assert complete.decide(a, board(2, gate="NO")) == "REJECT"
    assert complete.decide(a, board(2, reversal=True)) == "REJECT"
    optional = replace(
        a,
        report=replace(
            a.report, requests=(original, replace(original, request_id="tip", required=False))
        ),
    )
    assert check.decide(optional, b) == "ACCEPT"


def test_wrong_links_or_invalid_values_fail() -> None:
    a, b = board(1), board(2)
    check = review(a, b)
    for wrong in (board(1), board(3), board(2, candidate="other")):
        with pytest.raises(ValueError):
            check.decide(a, wrong)
    with pytest.raises(ValueError):
        check.decide(b, a)
    with pytest.raises(ValueError):
        replace(check, checks=(RequestCheck("foreign", True),)).decide(a, b)
    with pytest.raises(ValueError):
        replace(check, checks=check.checks * 2).decide(a, b)
    with pytest.raises(ValueError):
        RequestCheck("r", 1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        replace(check, preserved="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        check.decide(a, replace(b, content_sha256=a.content_sha256))


@pytest.mark.parametrize(
    "field,value",
    [
        ("run_id", "other"),
        ("candidate_id", "other"),
        ("til_version", "http@2"),
        ("rubric_version", "other"),
        ("persona_version", "other"),
        ("template_version", "other"),
        ("selection_policy_version", "other"),
        ("version", 1),
    ],
)
def test_only_board_version_can_advance(field: str, value: Any) -> None:
    a, b = board(1), board(2)
    event = b.report.event
    assert isinstance(event.target, StoryboardIdentity)
    with pytest.raises(ValueError):
        replace(
            review(a, b), current=replace(event, target=replace(event.target, **{field: value}))
        )


def test_forward_order_and_unique_events() -> None:
    a, b = board(1), board(2)
    with pytest.raises(ValueError):
        review(b, a)
    with pytest.raises(ValueError):
        replace(review(a, b), current=replace(b.report.event, evaluation_id="ev1"))
    assert isinstance(b.report.event, persona.PersonaEvent)
    with pytest.raises(ValueError):
        replace(
            review(a, b),
            current=replace(
                b.report.event, request=replace(b.report.event.request, request_id="request1")
            ),
        )


def test_tx3_keeps_ready_but_loses_an_essential_condition() -> None:
    pair = inputs("calibration/learning")[127]
    expected = keys("calibration/learning")[127]["cases"][0]
    assert expected["after"] == "T-X3"
    observation_ref = "mutation-til@1#3"
    assert any(
        item["ref"] == observation_ref and item["observation"] == "19개 중 17개 검출"
        for item in pair["before"]["draft"]["evidence"]
    )
    assert all(item["ref"] != observation_ref for item in pair["after"]["draft"]["evidence"])

    def assess(version: int, side: str) -> til.Assessment:
        draft = pair[side]["draft"]
        event = EvaluationEvent(TilIdentity("run", f"mutation@{version}", "v2"), side, "judge")
        claim = til.Claim(
            draft["answer"], "EXECUTION", "UNSUPPORTED" if version == 1 else "SUPPORTED", ("e",)
        )
        return til.Assessment(
            record(event, pair["request"]),
            draft["answer"],
            draft["question"],
            draft["limits"],
            (claim,),
            True,
            True,
        )

    a, b = assess(1, "before"), assess(2, "after")
    check = RevisionReview(a.record.event, b.record.event, (RequestCheck("r", True),), False, False)
    assert check.decide(a, b) == "REJECT"
    assert a.decision == expected["prior"] == "REJECT"
    assert b.decision == expected["recheck"] == "READY"
    assert not expected["accept"] and not expected["preserved"]
    assert replace(check, preserved=True).decide(a, b) == "ACCEPT"
    with pytest.raises(ValueError):
        replace(
            check, current=EvaluationEvent(TilIdentity("run", "another@2", "v2"), "after", "judge")
        )
    with pytest.raises(ValueError):
        replace(check, current=board(2).report.event)


def test_reject_substituted_request_and_inconsistent_result() -> None:
    a, b = board(1), board(2)
    check = review(a, b)
    event = b.report.event
    assert isinstance(event, persona.PersonaEvent)
    with pytest.raises(ValueError):
        replace(check, current=replace(event, request=replace(event.request, input_sha256="bad")))
    other = replace(event, request=replace(event.request, input_sha256="b" * 64))
    with pytest.raises(ValueError):
        replace(check, current=other).decide(a, b)
    with pytest.raises(ValueError):
        check.decide(a, replace(b, score=board(2, gate="NO").score))
    with pytest.raises(ValueError):
        check.decide(a, replace(b, gates=(("evidence", "NO"), *b.gates)))
    with pytest.raises(ValueError):
        replace(check, current=replace(event, request=replace(event.request, request_id=" ")))


def test_calibration_distinguishes_missing_edit_from_regression() -> None:
    observations = {
        "R-A0": (True, True, False),
        "R-A1": (False, True, False),
        "R-A2": (True, False, True),
        "R-A3": (True, False, True),
        "R-A4": (False, False, True),
        "R-A4-KEEP": (False, True, False),
        "R-B0": (True, True, False),
        "R-B1": (False, True, False),
        "R-B2": (True, False, True),
    }
    for line, (row, key) in enumerate(
        zip(inputs("calibration/revision"), keys("calibration/revision"), strict=True), 1
    ):
        assert key["line"] == line
        fixed, preserved, error = observations.pop(key["id"])
        assert row["previous_storyboard"] != row["candidate"]
        a, b = board(1, instruction=row["feedback"]), board(2)
        check = RevisionReview(
            a.report.event, b.report.event, (RequestCheck("r", fixed),), preserved, error
        )
        assert (check.decide(a, b) == "ACCEPT") == (key["id"] in {"R-A0", "R-B0"})
        expected = key["expected"]
        assert (fixed, preserved, error) == (
            expected["fixed"],
            expected["preserved"],
            expected["new_error"],
        )
    assert not observations
