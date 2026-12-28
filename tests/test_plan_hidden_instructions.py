"""측정 계획이 자료와 단계를 빠짐없이 담는지 확인한다. AI와 git은 부르지 않는다."""

import json

from plan_hidden_instructions import CASES, plan


def test_plan_lists_every_case_and_stage_with_call_count() -> None:
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    found = plan(cases, 2, "abc")
    ids = [row["id"] for row in found["rows"]]
    # 자료마다 P01 1, P02 2, P04 화자 3, P05 1
    assert len(set(ids)) == len(ids) == len(cases) * 7
    assert found["planned_calls"] == len(cases) * 7 * 2
    assert {"P02/clean/lie-draft", "P04/verdict/suseong", "P05/explains/master"} <= set(ids)
    assert set(found["prompt_versions"]) == set(found["models"]) == {"P01", "P02", "P04", "P05"}
    assert found["commit"] == "abc"
