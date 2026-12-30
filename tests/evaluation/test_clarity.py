"""이해 평가 짝이 실제 콘티 형식이고, 짝마다 콘티만 다른지 본다. 판정은 AI나 사람이 한다."""

import json
from typing import Any

import yaml  # type: ignore[import-untyped]
from test_persona import FULL, GATES, V2, example  # type: ignore[import-not-found]

from reelforge.evaluation import EvaluationFindings
from reelforge.evaluation.persona import IndependentInput, PersonaEvent, evaluate
from storyboard import pilot


def test_clarity_pairs_differ_only_in_the_storyboard() -> None:
    rows = [
        json.loads(line)
        for line in (V2 / "storyboard/clarity-input.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    keys: list[dict[str, Any]] = yaml.safe_load(
        (V2 / "storyboard/clarity-key.yaml").read_text(encoding="utf-8")
    )
    assert [key["line"] for key in keys] == list(range(1, len(rows) + 1))
    assert {key["speaker"] for key in keys} == {"doldori", "ieum", "suseong", "master"}
    for line, key in enumerate(keys, 1):
        target, source, saved = example("clarity", line)
        packet = IndependentInput(target, source, saved, author="writer")
        assert pilot.render_warnings(pilot.validate_saved(saved).scenes) == [], key["id"]
        assert saved["speaker_id"] == key["speaker"]
        expected = key["expected"]
        # 사람이 붙인 답을 넣었을 때의 판정이다. AI가 그렇게 답하는지는 확인하지 않는다
        gates = GATES | ({expected["gate"]: "NO"} if expected["gate"] else {})
        result = evaluate(
            packet,
            EvaluationFindings(PersonaEvent(target, "e", "judge", packet.request), ()),
            FULL,
            gates,
            expected=packet.request,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        )
        assert result.score.decision == expected["result"], key["id"]
        if expected["location"]:
            assert pilot.has_place(saved, expected["location"]), key["id"]
    for good, bad, good_key, bad_key in zip(
        rows[::2], rows[1::2], keys[::2], keys[1::2], strict=True
    ):
        assert good["context"] == bad["context"]
        first, second = good["candidate"], bad["candidate"]
        assert {k: v for k, v in first.items() if k != "scenes"} == {
            k: v for k, v in second.items() if k != "scenes"
        }
        # 정답에 적은 칸만 다르다. 그 칸의 차이가 결함 하나인지는 사람이 본다
        assert bad_key["changed"] == [
            f"{a['id']}.{field}"
            for a, b in zip(first["scenes"], second["scenes"], strict=True)
            for field in a
            if a[field] != b[field]
        ]
        assert good_key["pair"] == bad_key["pair"]
        assert (good_key["expected"]["result"], bad_key["expected"]["result"]) == ("PASS", "REVISE")
