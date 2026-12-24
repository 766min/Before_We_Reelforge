"""Scoring policy for one pilot storyboard, independent of workflow state."""

from collections.abc import Mapping, Sequence
from typing import Literal, NamedTuple

_LIMITS = {"facts": 35, "flow": 25, "visual": 20, "persona": 10, "common": 10}


def total_score(areas: Sequence[tuple[str, int]], *, evidence_points: int) -> int:
    """Validate original pairs before duplicate names can be overwritten."""
    scores: dict[str, int] = {}
    for name, points in areas:
        if not isinstance(name, str) or name not in _LIMITS or name in scores:
            raise ValueError("Unknown or duplicate area")
        if type(points) is not int or not 0 <= points <= _LIMITS[name]:
            raise ValueError("Invalid area score")
        scores[name] = points
    if scores.keys() != _LIMITS.keys():
        raise ValueError("Missing area")
    if type(evidence_points) is not int or evidence_points not in (0, 5, 10):
        raise ValueError("Invalid evidence points")
    if not 0 <= scores["facts"] - evidence_points <= 25:
        raise ValueError("Inconsistent facts breakdown")
    return sum(scores.values())


_GATES = frozenset(
    {"Q1", "Q2", "Q3", "Q4", "Q5", "speaker", "evidence", "template", "screen_match"}
)


type Decision = Literal["PASS", "HOLD", "REVISE", "EXCLUDE"]


class StoryboardScore(NamedTuple):
    total: int
    decision: Decision


def score_storyboard(
    areas: Sequence[tuple[str, int]],
    gates: Mapping[str, str],
    *,
    evidence_points: int,
    fabricated_experience: bool,
    fact_reversal: bool,
) -> StoryboardScore:
    """Compute the total and decision from the caller's assessment of one storyboard.

    Set fact_reversal for claims or visuals that contradict evidence, including
    generalizations that contradict an explicit limit in the source. For a correct
    claim with only a wrong citation, set the evidence gate to NO instead.
    Set fabricated_experience for invented first-hand accounts.

    A HOLD total is provisional. Exclude it from selection and do not count
    the hold as a valid evaluation or a revision.
    """
    total = total_score(areas, evidence_points=evidence_points)
    decision = _decide(
        total, gates, fabricated_experience=fabricated_experience, fact_reversal=fact_reversal
    )
    return StoryboardScore(total, decision)


def _decide(
    total: int, gates: Mapping[str, str], *, fabricated_experience: bool, fact_reversal: bool
) -> Decision:
    """Apply the initial candidate policy without consuming a revision."""
    if type(total) is not int or not 0 <= total <= 100:
        raise ValueError("Invalid total")
    if type(fabricated_experience) is not bool or type(fact_reversal) is not bool:
        raise ValueError("Invalid critical flags")
    if not isinstance(gates, Mapping) or gates.keys() != _GATES:
        raise ValueError("Expected all nine gates")
    answers = tuple(gates.values())
    if any(answer not in ("YES", "NO", "UNKNOWN") for answer in answers):
        raise ValueError("Invalid gate answer")
    if fabricated_experience or fact_reversal:
        return "EXCLUDE"
    if "UNKNOWN" in answers:
        return "HOLD"
    if total < 60:
        return "EXCLUDE"
    if total < 80 or "NO" in answers:
        return "REVISE"
    return "PASS"
