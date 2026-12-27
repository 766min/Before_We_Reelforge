from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

from reelforge.graph import aggregate
from reelforge.state import State

V2 = Path(__file__).resolve().parents[2] / "evals/v2"


@pytest.mark.parametrize(
    ("case", "rule", "action"),
    [
        ("S01", "single", "PRODUCTION_CHECK"),
        ("S02", "top_tie", "HUMAN_SELECT"),
        ("S03", "multiple", "PRODUCTION_CHECK"),
        ("S04", "none", "NEW_MASTER"),
    ],
)
def test_initial_selection_matches_graph(case: str, rule: str, action: str) -> None:
    policy = yaml.safe_load((V2 / "evaluation.yaml").read_text(encoding="utf-8"))
    path = V2 / policy["workflow"]["selection"]
    rows = yaml.safe_load(path.read_text(encoding="utf-8"))
    row = next(item for item in rows if item["id"] == case)
    keys = ["A", "B", "C"]
    decisions = dict(zip(keys, row["ordinary"], strict=True))
    state: State = {
        "run_id": case,
        "dedup_key": case,
        "config_rev": "v2",
        "topic_id": "selection",
        "source_refs": ["til@1"],
        "phase": "GENERAL",
        "expected": keys,
        "results": {
            key: {
                "candidate_id": key,
                "revision": len(history),
                "score": history[-1],
                "verdict": "SCORED",
                "evaluation_id": f"eval-{key}",
            }
            for key, history in zip(keys, row["histories"], strict=True)
        },
    }
    result = aggregate(state, lambda _, key, __: decisions[key], lambda *_: False)
    assert result["next_action"] == action == row["expected"] == policy["selection"][rule]
    if case == "S03":
        assert row["histories"] == [[80], [81], [82]]
        assert result["basis"] == row["basis"] == "TOP_SCORE"
        assert result["selected_id"] == "C"
        assert state["results"]["C"]["score"] == row["selected_score"] == 82
    elif case == "S02":
        assert result["eligible_ids"] == ["A", "B"]
        assert not result.get("selected_id")
