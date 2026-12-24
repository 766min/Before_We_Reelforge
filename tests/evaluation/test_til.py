import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from reelforge.evaluation import EvaluationEvent, EvaluationFindings, Evidence, TilIdentity, til

DATA = Path(__file__).resolve().parents[2] / "evals/v2"


def learning(line: int) -> dict[str, Any]:
    rows = (DATA / "calibration/learning-input.jsonl").read_text(encoding="utf-8").splitlines()
    return dict(json.loads(rows[line - 1])["input"])


def assess(line: int = 11, revision: int = 1) -> til.Assessment:
    row = learning(line)
    target = TilIdentity("run", f"docker-til@{revision}", "v2")
    event = EvaluationEvent(target, f"ev{revision}", "judge")
    sources = tuple(Evidence(target, f"E{i}", s["text"]) for i, s in enumerate(row["sources"]))
    return til.Assessment(
        EvaluationFindings(event, sources),
        row["draft"]["markdown"],
        "Which address and response?",
        "Same Compose network",
        (
            til.Claim("DNS", "DOCUMENT", "SUPPORTED", ("E0",)),
            til.Claim("probe response", "EXECUTION", "SUPPORTED", ("E1",)),
        ),
        answers_one_question=True,
        sharing_allowed=True,
    )


def test_claims_determine_the_current_version_only() -> None:
    current = assess()
    assert current.decision == "READY"
    for status in ("MISSING", "CONFLICT"):
        gap = til.Claim("response", "INFERENCE", status, ())
        held = replace(current, claims=(gap,))
        assert held.decision == "HOLD"
        invented = til.Claim("personal test", "EXPERIENCE", "UNSUPPORTED", ())
        assert replace(held, claims=(gap, invented)).decision == "REJECT"
    assert replace(current, answers_one_question=False).decision == "HOLD"


def test_duplicate_has_no_content_result() -> None:
    target = TilIdentity("run", "docker-til@1", "v2")
    assert til.evaluate(target, None, duplicate=True) == "SKIP"
    current = assess()
    assert til.evaluate(target, current, duplicate=False) == current
    with pytest.raises(ValueError):
        til.evaluate(target, None, duplicate=False)


@pytest.mark.parametrize(
    "change",
    [
        {"question": " "},
        {"conditions": ""},
        {"markdown": None},
        {"claims": ()},
        {"claims": []},
        {"answers_one_question": 1},
        {"sharing_allowed": "yes"},
        {"record": None},
    ],
)
def test_invalid_projection_is_not_a_verdict(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        replace(assess(), **change)


@pytest.mark.parametrize(
    "change",
    [
        {"basis": "OTHER"},
        {"support": "READY"},
        {"statement": ""},
        {"refs": ("unknown",)},
        {"refs": ("E1", "E1")},
        {"refs": ()},
    ],
)
def test_claim_requires_valid_observations(change: dict[str, Any]) -> None:
    current = assess()
    with pytest.raises(ValueError):
        replace(current, claims=(replace(current.claims[0], **change),))


def compare(original: til.Assessment, refined: til.Assessment, **changes: bool) -> til.Comparison:
    checks = dict(requests_resolved=True, facts_and_limits_preserved=True, new_errors=False)
    return til.Comparison(original, refined, **(checks | changes))


def test_tm3_keeps_ready_but_blocks_even_after_rewriting() -> None:
    restricted = assess(52)
    assert restricted.decision == "READY"
    assert restricted.release == "BLOCK"
    assert "markdown" not in repr(restricted)
    assert compare(restricted, assess(revision=2)).external_markdown() is None
    assert compare(assess(), assess(52, 2)).external_markdown() is None


def test_only_cleared_and_adopted_markdown_can_leave() -> None:
    original = assess()
    refined = replace(
        assess(revision=2),
        markdown="# Result\nOn the same Compose network, probe received <p>v2</p> from web:80.",
    )
    assert original.release == "CLEAR"
    assert compare(original, refined).external_markdown() == refined.markdown
    for change in (
        dict(requests_resolved=False),
        dict(facts_and_limits_preserved=False),
        dict(new_errors=True),
    ):
        result = compare(original, refined, **change)
        assert result.refined.decision == "READY"
        assert not result.adopted
        assert result.external_markdown() is None
    assert not compare(original, replace(refined, answers_one_question=False)).adopted
    assert compare(original, replace(refined, sharing_allowed=False)).external_markdown() is None


def test_source_restriction_blocks_output() -> None:
    current = assess()
    first, second = current.record.evidence
    record = replace(current.record, evidence=(replace(first, text="[FAKE_ONLY]"), second))
    assert replace(current, record=record).release == "BLOCK"


def test_comparison_requires_distinct_revisions() -> None:
    with pytest.raises(ValueError):
        compare(assess(), assess())


def test_evaluate_binds_the_requested_version() -> None:
    with pytest.raises(ValueError):
        til.evaluate(TilIdentity("run", "other@1", "v2"), assess(), duplicate=False)


@pytest.mark.parametrize(
    "target",
    [
        TilIdentity("other", "docker-til@2", "v2"),
        TilIdentity("run", "other@2", "v2"),
        TilIdentity("run", "docker-til@2", "other"),
    ],
)
def test_cannot_mix_targets(target: TilIdentity) -> None:
    refined = assess(revision=2)
    record = EvaluationFindings(
        replace(refined.record.event, target=target),
        tuple(replace(e, target=target) for e in refined.record.evidence),
    )
    with pytest.raises(ValueError):
        compare(assess(), replace(refined, record=record))


def test_cannot_reuse_an_event_id() -> None:
    refined = assess(revision=2)
    record = replace(refined.record, event=replace(refined.record.event, evaluation_id="ev1"))
    with pytest.raises(ValueError):
        compare(assess(), replace(refined, record=record))


def test_conflicting_logs_distinguish_assertion_from_open_question() -> None:
    asserted = til.Claim("HTML response", "EXECUTION", "UNSUPPORTED", ("E1", "E2"))
    unresolved = replace(asserted, statement="Response unknown", support="CONFLICT")
    original = replace(assess(71), claims=(asserted,))
    refined = replace(assess(101, 2), claims=(unresolved,))
    result = compare(original, refined)
    assert result.original.decision == "REJECT"
    assert result.refined.decision == "HOLD"
    assert result.external_markdown() is None


def test_restriction_across_whitespace() -> None:
    assert replace(assess(), markdown="공유\n금지").release == "BLOCK"
