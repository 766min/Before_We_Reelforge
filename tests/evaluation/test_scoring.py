from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

from reelforge.evaluation import scoring

V2 = Path(__file__).resolve().parents[2] / "evals/v2"
FULL = (("facts", 35), ("flow", 25), ("visual", 20), ("persona", 10), ("common", 10))


def test_evidence_is_already_in_facts() -> None:
    assert scoring.total_score(FULL, evidence_points=10) == 100


@pytest.mark.parametrize("name,limit", FULL)
@pytest.mark.parametrize("delta", [-1, 1])
def test_each_area_has_its_own_range(name: str, limit: int, delta: int) -> None:
    invalid = -1 if delta < 0 else limit + 1
    areas = tuple((k, invalid if k == name else v) for k, v in FULL)
    with pytest.raises(ValueError):
        scoring.total_score(areas, evidence_points=10)


@pytest.mark.parametrize(
    "areas",
    [FULL[:-1], FULL + (FULL[0],), FULL[:-1] + (("other", 10),), FULL[:-1] + (("common", True),)],
)
def test_requires_each_known_area_once_with_integer_points(
    areas: tuple[tuple[str, int], ...],
) -> None:
    with pytest.raises(ValueError):
        scoring.total_score(areas, evidence_points=10)


@pytest.mark.parametrize(
    ("facts", "points"), [(35, 0), (31, 5), (9, 10), (20, 6), (20, False), (20, 5.0)]
)
def test_evidence_must_fit_the_facts_breakdown(facts: int, points: int) -> None:
    with pytest.raises(ValueError):
        scoring.total_score((("facts", facts), *FULL[1:]), evidence_points=points)


GATES = ("Q1", "Q2", "Q3", "Q4", "Q5", "speaker", "evidence", "template", "screen_match")
YES = dict.fromkeys(GATES, "YES")


@pytest.mark.parametrize(
    ("scores", "evidence", "total", "expected"),
    [
        ((0, 0, 0, 0, 0), 0, 0, "EXCLUDE"),
        ((20, 15, 14, 5, 5), 5, 59, "EXCLUDE"),
        ((20, 15, 15, 5, 5), 5, 60, "REVISE"),
        ((25, 20, 15, 10, 5), 5, 75, "REVISE"),
        ((25, 20, 15, 10, 9), 5, 79, "REVISE"),
        ((25, 20, 15, 10, 10), 5, 80, "PASS"),
        ((35, 25, 20, 10, 10), 10, 100, "PASS"),
    ],
)
def test_thresholds(scores: tuple[int, ...], evidence: int, total: int, expected: str) -> None:
    areas = tuple(zip(("facts", "flow", "visual", "persona", "common"), scores, strict=True))
    result = scoring.score_storyboard(
        areas, YES, evidence_points=evidence, fabricated_experience=False, fact_reversal=False
    )
    assert (result.total, result.decision) == (total, expected)


@pytest.mark.parametrize("gate", GATES)
@pytest.mark.parametrize(("answer", "expected"), [("NO", "REVISE"), ("UNKNOWN", "HOLD")])
def test_every_gate_can_prevent_high_score_pass(gate: str, answer: str, expected: str) -> None:
    assert (
        scoring._decide(90, YES | {gate: answer}, fabricated_experience=False, fact_reversal=False)
        == expected
    )


@pytest.mark.parametrize(
    "gates", [{}, YES | {"extra": "YES"}, YES | {"Q1": "yes"}, YES | {"Q2": ""}]
)
def test_invalid_gates_are_input_errors(gates: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        scoring._decide(90, gates, fabricated_experience=False, fact_reversal=False)


@pytest.mark.parametrize(("fabricated", "reversed_fact"), [(True, False), (False, True)])
def test_critical_errors_exclude_even_with_missing_material(
    fabricated: bool, reversed_fact: bool
) -> None:
    for gates in (YES, YES | {"speaker": "UNKNOWN"}):
        result = scoring.score_storyboard(
            (("facts", 30), *FULL[1:]),
            gates,
            evidence_points=5,
            fabricated_experience=fabricated,
            fact_reversal=reversed_fact,
        )
        assert (result.total, result.decision) == (95, "EXCLUDE")


def test_missing_material_is_not_a_failed_gate() -> None:
    assert (
        scoring._decide(
            59,
            YES | {"Q1": "NO", "Q3": "UNKNOWN"},
            fabricated_experience=False,
            fact_reversal=False,
        )
        == "HOLD"
    )


def test_public_policy_returns_the_computed_total_and_decision() -> None:
    result = scoring.score_storyboard(
        (("facts", 30), *FULL[1:]),
        YES | {"evidence": "NO"},
        evidence_points=5,
        fabricated_experience=False,
        fact_reversal=False,
    )
    assert (result.total, result.decision) == (95, "REVISE")


@pytest.mark.parametrize(("facts", "points"), [(25, 0), (30, 5), (35, 10)])
def test_valid_evidence_levels(facts: int, points: int) -> None:
    assert scoring.total_score((("facts", facts), *FULL[1:]), evidence_points=points) == facts + 65


def test_v2_rubric_and_ordinary_first_decisions() -> None:
    policy = yaml.safe_load((V2 / "evaluation.yaml").read_text(encoding="utf-8"))["scoring"]
    assert policy["weights"] == dict(FULL)
    assert (policy["revise_min"], policy["pass_min"]) == (60, 80)
    assert set(policy["evidence_points"]) == {"0", "5", "10"}
    assert len(policy["gates"]) == len(GATES)
    rows = yaml.safe_load((V2 / "workflow/ordinary.yaml").read_text(encoding="utf-8"))
    cases = {row["id"]: row for row in rows}
    for key in ("O01", "O02", "O03", "O04", "O08", "O09"):
        (event,) = cases[key]["events"]
        points, _, flag = str(event).partition(":")
        gates = YES | {"Q3": "NO"} if flag == "visual" else YES
        actual = scoring._decide(
            int(points), gates, fabricated_experience=False, fact_reversal=flag == "critical"
        )
        assert actual == cases[key]["expected"]["action"], key


@pytest.mark.parametrize("flag", [0, 1, None, "false"])
def test_requires_explicit_boolean_flags(flag: object) -> None:
    with pytest.raises(ValueError):
        scoring.score_storyboard(
            FULL,
            YES,
            evidence_points=10,
            fabricated_experience=flag,  # type: ignore[arg-type]
            fact_reversal=False,
        )


@pytest.mark.parametrize(
    ("suite", "case_id", "failed_gate", "reversal", "fabrication"),
    [
        ("practice", "EVD10", "Q1", True, False),  # Generalization contradicts http@1#4.
        ("pilot", "V1", "screen_match", True, False),  # The visual reverses the outcome.
        ("pilot", "D5", "Q1", False, True),  # The caption invents a first-hand test.
        ("pilot", "V7", "evidence", False, False),  # Correct claim, wrong citation.
    ],
)
def test_v2_critical_claims_and_repairable_citations(
    suite: str, case_id: str, failed_gate: str, reversal: bool, fabrication: bool
) -> None:
    # Synthetic 90-point inputs isolate the caller's classification from the score.
    result = scoring.score_storyboard(
        (("facts", 25), *FULL[1:]),
        YES | {failed_gate: "NO"},
        evidence_points=0,
        fabricated_experience=fabrication,
        fact_reversal=reversal,
    )
    key = V2 / f"storyboard/{suite}-key.yaml"
    rows = yaml.safe_load(key.read_text(encoding="utf-8"))
    expected = next(row["expected"] for row in rows if row["id"] == case_id)
    assert (result.total, result.decision) == (90, expected["result"])


def test_o14_missing_material_holds_even_at_a_passing_total() -> None:
    result = scoring.score_storyboard(
        FULL,
        YES | {"evidence": "UNKNOWN"},
        evidence_points=10,
        fabricated_experience=False,
        fact_reversal=False,
    )
    rows = yaml.safe_load((V2 / "workflow/ordinary.yaml").read_text(encoding="utf-8"))
    expected = next(row["expected"] for row in rows if row["id"] == "O14")
    assert (result.total, result.decision) == (100, expected["action"])
