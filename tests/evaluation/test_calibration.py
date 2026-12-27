import hashlib
import json
from pathlib import Path

import yaml  # type: ignore[import-untyped]

V2 = Path(__file__).resolve().parents[2] / "evals/v2/calibration"


def test_learning_requests_and_scoring_populations() -> None:
    rows = (V2 / "learning-input.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 139
    for raw in rows:
        assert {"cases", "expected", "scored", "rubric", "purpose", "packet"}.isdisjoint(
            json.loads(raw)
        )

    keys = yaml.safe_load((V2 / "learning-key.yaml").read_text(encoding="utf-8"))
    assert [row["line"] for row in keys] == list(range(1, len(rows) + 1))
    cases = [case for row in keys for case in row["cases"]]
    assert len(cases) == 157
    excluded = [
        case
        for case in cases
        if case.get("scored") is False or case.get("expected", {}).get("scored") is False
    ]
    unresolved = [
        case for case in cases if case.get("expected", {}).get("decision") == "UNRESOLVED"
    ]
    assert {case["id"] for case in unresolved} == {"C-G1", "C-G1-F3", "C-G1-F4", "C-G1-v2", "C-G3"}
    assert [case for case in excluded if case["task"] != "pairs"] == unresolved
    assert {(case["before"], case["after"]) for case in excluded if case["task"] == "pairs"} == {
        ("C-G1", "C-G1-v2"),
        ("C-G3", "C-G3-v2"),
        ("C-G3", "C-G3-regression"),
    }
    scored = [case for case in cases if case not in excluded]
    assert len(scored) == 149
    assert sum(case["task"] == "pairs" for case in scored) == 41


def test_v2_manifest_matches_fixture_bytes() -> None:
    root = V2.parent.resolve()
    entries = (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    checked = set()
    for entry in entries:
        digest, name = entry.split("  ", 1)
        path = (root / name).resolve()
        assert path.is_relative_to(root) and path not in checked
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, name
        checked.add(path)
    assert len(checked) == 48
    assert {V2 / "learning-input.jsonl", V2 / "learning-key.yaml"} <= checked
