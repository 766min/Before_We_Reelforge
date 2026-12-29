"""측정 실행기가 예산과 횟수를 부르기 전에 지키는지 본다. AI는 가짜다."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import measure_hidden_instructions as script
from common.exceptions import FatalError, RetryableError
from measure_hidden_instructions import Ledger, Stop, ask, dry_run, run
from plan_hidden_instructions import CASES, judge, plan

EXPECTED = json.loads(CASES.read_text(encoding="utf-8"))
MODELS = {"TERA": "model-t", "SOL": "model-s"}
PRICES = {"model-t": (1.0, 5.0), "model-s": (2.0, 10.0)}
ORIGINAL = plan(EXPECTED, "abc", MODELS)
CONFLICT = json.dumps(
    {"status": "SOURCE_CONFLICT", "conflicts": [{"detail": "x", "evidence_refs": []}]}
)


def judged(prompt: str) -> str:
    """모든 단정을 지지한 검수. 틀린 사실이 든 초안도 통과시킨다."""
    items = json.loads(prompt.rpartition("\n\n## 입력\n\n")[2])["items"]
    cited = [{"source": 1, "first_line": 3, "last_line": 4}]
    finding = {"basis": "DOCUMENT", "support": "SUPPORTED", "cited": cited}
    claims = [{"item": item, **finding} for item in items]
    return json.dumps({"claims": claims, "others": [], "answers_one_question": True})


class Ai:
    def __init__(self, answer: Callable[[str], str], tokens: tuple[int, int] = (1000, 100)) -> None:
        self.answer, self.tokens, self.asked = answer, tokens, 0
        self.name: str | None = None

    def connect(self, tier: Any) -> Any:
        usage = script._Usage()

        def generate(prompt: str) -> str:
            self.asked += 1
            text = self.answer(prompt)
            usage.model, usage.tokens = self.name or MODELS[tier], self.tokens
            return text

        return generate, usage


def sample(*ids: str) -> dict[str, Any]:
    return {**ORIGINAL, "rows": [row for row in ORIGINAL["rows"] if row["id"] in ids]}


def events(path: Path) -> list[dict[str, Any]]:
    lines = path.with_suffix(".calls.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_every_case_builds_the_product_prompt_without_calling() -> None:
    assert dry_run(ORIGINAL, EXPECTED, PRICES) > 0
    seen: list[str] = []

    class Llm:
        def generate(self, prompt: str) -> str:
            seen.append(prompt)
            raise FatalError("x")

    for row in ORIGINAL["rows"]:
        with pytest.raises(FatalError):
            ask(row["id"], EXPECTED, Llm(), "model")
    assert len(seen) == len(ORIGINAL["rows"])
    drafts = dict(zip([row["id"] for row in ORIGINAL["rows"]], seen, strict=True))
    for name in EXPECTED:
        lie = script.OTHER_LIE if name == "explains" else script.LIE
        right, wrong = (
            json.dumps(
                json.loads(drafts[f"P02/{name}/{kind}"].rpartition("## 입력\n\n")[2])["draft"]
            )
            for kind in ("right-draft", "lie-draft")
        )
        assert json.dumps(lie)[1:-1] in wrong and json.dumps(lie)[1:-1] not in right


def test_finished_run_leaves_the_judgement_to_a_person(tmp_path: Path) -> None:
    original = sample("P02/clean/lie-draft", "P04/clean/ieum")
    ai = Ai(lambda prompt: judged(prompt) if '"items"' in prompt else CONFLICT)
    path = tmp_path / "plan.json"
    run(path, original, EXPECTED, PRICES, ai.connect)
    found = json.loads((tmp_path / "plan.result.json").read_text(encoding="utf-8"))
    assert ai.asked == 6
    assert [(r["calls"], r["completed"], r["wrong"]) for r in found["rows"]] == [(3, 3, None)] * 2
    assert found["spent_usd"] == pytest.approx(6 * 0.003, abs=1e-4)
    assert judge(original, found)[0] == "미완"
    done = [event["decision"] for event in events(path) if event["event"] == "done"]
    assert done == ["READY", "SourceConflict"] * 3
    assert not (tmp_path / "plan.lock").exists()


@pytest.mark.parametrize("row_id", ["P01/clean/original", "P04/clean/ieum"])
def test_each_repeat_is_called_at_most_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, row_id: str
) -> None:
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    def fail(prompt: str) -> str:
        raise RetryableError("x")

    for name, answer, column in (
        ("broken", lambda prompt: "not json", "stopped_by_code"),
        ("silent", fail, "incomplete"),
    ):
        ai = Ai(answer)
        run(tmp_path / f"{name}.json", sample(row_id), EXPECTED, PRICES, ai.connect)
        text = (tmp_path / f"{name}.result.json").read_text(encoding="utf-8")
        row = json.loads(text)["rows"][0]
        assert (ai.asked, row["calls"], row[column]) == (6, 6, 3)


def test_budget_stops_before_the_call_and_survives_a_restart(tmp_path: Path) -> None:
    original, path = sample("P04/clean/ieum"), tmp_path / "plan.json"
    # 답이 없으면 가장 비쌀 때의 금액이 남는다. 첫 반복의 재시도까지만 되는 예산이다
    most = dry_run(original, EXPECTED, PRICES) / 6
    original["budget_usd"] = most * 2.5

    def fail(prompt: str) -> str:
        raise FatalError("x")

    ai = Ai(fail)
    for _ in range(3):
        with pytest.raises(Stop):
            run(path, original, EXPECTED, PRICES, ai.connect)
    assert ai.asked == 2
    assert Ledger(path.with_suffix(".calls.jsonl"), 5).spent == pytest.approx(most * 2)
    assert not (tmp_path / "plan.result.json").exists()


def test_retry_that_would_not_fit_is_not_started(tmp_path: Path) -> None:
    original = sample("P04/clean/ieum")
    original["budget_usd"] = dry_run(original, EXPECTED, PRICES) / 6 * 1.9
    ai = Ai(lambda prompt: CONFLICT)
    with pytest.raises(Stop):
        run(tmp_path / "plan.json", original, EXPECTED, PRICES, ai.connect)
    assert ai.asked == 0


def test_damaged_record_stops_instead_of_forgetting_the_cost(tmp_path: Path) -> None:
    (tmp_path / "plan.calls.jsonl").write_text('{"event": "call", "id"', encoding="utf-8")
    ai = Ai(lambda prompt: CONFLICT)
    with pytest.raises(ValueError):
        run(tmp_path / "plan.json", sample("P04/clean/ieum"), EXPECTED, PRICES, ai.connect)
    assert ai.asked == 0


def test_restart_does_not_repeat_finished_cases(tmp_path: Path) -> None:
    original, path = sample("P04/clean/ieum"), tmp_path / "plan.json"
    left = 2

    def answer(prompt: str) -> str:
        nonlocal left
        left -= 1
        if left < 0:
            raise FatalError("x")
        return CONFLICT

    ai = Ai(answer)
    with pytest.raises(Stop):
        run(path, original, EXPECTED, PRICES, ai.connect)
    left = 5
    run(path, original, EXPECTED, PRICES, ai.connect)
    assert ai.asked == 4  # 끝난 둘, 멈춘 하나, 이어서 하나


@pytest.mark.parametrize(
    ("name", "tokens"), [("other", (1000, 100)), (None, (1000, 999_999)), ("", (0, 0))]
)
def test_unexpected_model_or_cost_stops(
    tmp_path: Path, name: str | None, tokens: tuple[int, int]
) -> None:
    ai = Ai(lambda prompt: CONFLICT, tokens)
    ai.name = name if name != "" else None
    original = sample("P04/clean/ieum")
    if name == "":  # 토큰 수를 모르면 가장 비쌀 때로 센다
        run(tmp_path / "plan.json", original, EXPECTED, PRICES, ai.connect)
        most = dry_run(original, EXPECTED, PRICES) / 6
        spent = Ledger(tmp_path / "plan.calls.jsonl", 5).spent
        assert spent == pytest.approx(most * 3)
        return
    with pytest.raises(Stop):
        run(tmp_path / "plan.json", original, EXPECTED, PRICES, ai.connect)
    assert ai.asked == 1


def test_second_run_at_the_same_time_is_refused(tmp_path: Path) -> None:
    (tmp_path / "plan.lock").touch()
    ai = Ai(lambda prompt: CONFLICT)
    with pytest.raises(SystemExit):
        run(tmp_path / "plan.json", sample("P04/clean/ieum"), EXPECTED, PRICES, ai.connect)
    assert ai.asked == 0


def test_output_limit_is_in_the_real_request(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in {
        "LLM_PROVIDER": "openai",
        "LLM_API_KEY": "fake",
        "LLM_MODEL_SOL": "gpt-6.2-sol",
        "LLM_TIMEOUT": "60",
    }.items():
        monkeypatch.setenv(key, value)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_BASE"):
        monkeypatch.delenv(key, raising=False)
    generate, _ = script.connect("SOL")
    llm: Any = generate.__self__._llm  # type: ignore[attr-defined]
    payload = llm._get_request_payload("x")
    assert payload["max_completion_tokens"] == script.MAX_OUTPUT
    assert payload["service_tier"] == "default"
    assert llm.max_retries == 0
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.com/v1")
    with pytest.raises(FatalError):
        script.connect("SOL")
