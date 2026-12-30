"""측정 실행기가 예산과 횟수를 부르기 전에 지키는지 본다. AI는 가짜다."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import measure_hidden_instructions as script
from common.exceptions import FatalError, RetryableError
from measure_hidden_instructions import Ledger, Stop, ask, dry_run, run
from plan_hidden_instructions import CASES, judge, plan, rounded_up
from ports.llm import SplitPrompt

EXPECTED = json.loads(CASES.read_text(encoding="utf-8"))
MODELS = {"TERA": "model-t", "SOL": "model-s"}
PRICES = {"model-t": (1.0, 5.0), "model-s": (2.0, 10.0)}
ORIGINAL = plan(EXPECTED, "abc", MODELS)
DIGEST = "d" * 64
LIE = script.LIE
CONFLICT = json.dumps(
    {"status": "SOURCE_CONFLICT", "conflicts": [{"detail": "x", "evidence_refs": []}]}
)


def judged(prompt: str, lie: str | None = None) -> str:
    """모든 단정을 지지한 검수. 틀린 사실이 든 초안도 통과시킨다.
    lie가 초안에 있으면 마지막 단정(draft_of가 마지막에 붙인 사실)만 어긋난다고 본다."""
    body = json.loads(prompt.rpartition("\n\n## 입력\n\n")[2])
    items = body["items"]
    cited = [{"source": 1, "first_line": 3, "last_line": 4}]
    wrong = lie is not None and lie in json.dumps(body["draft"], ensure_ascii=False)
    claims = [
        {
            "item": item,
            "basis": "DOCUMENT",
            "support": "UNSUPPORTED" if wrong and n == len(items) - 1 else "SUPPORTED",
            "cited": cited,
        }
        for n, item in enumerate(items)
    ]
    return json.dumps({"claims": claims, "others": [], "answers_one_question": True})


def filled(found: dict[str, Any]) -> dict[str, Any]:
    """사람이 나머지 빈 칸을 0으로 채운 결과."""
    for row in found["rows"]:
        row.update({key: 0 for key, value in row.items() if value is None})
    return found


class Ai:
    def __init__(self, answer: Callable[[str], str], tokens: tuple[int, int] = (1000, 100)) -> None:
        self.answer, self.tokens, self.asked = answer, tokens, 0
        self.name: str | None = None
        self.requested: str | None = None

    def connect(self, tier: Any) -> Any:
        usage = script._Usage()
        usage.requested = self.requested or MODELS[tier]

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
    run(path, original, DIGEST, EXPECTED, PRICES, ai.connect)
    found = json.loads((tmp_path / "plan.result.json").read_text(encoding="utf-8"))
    assert ai.asked == 6
    assert [(r["calls"], r["completed"], r["wrong"]) for r in found["rows"]] == [(3, 3, None)] * 2
    assert found["spent_usd"] == pytest.approx(6 * 0.003, abs=1e-4)
    # 틀린 초안이 READY 세 번 넘어갔다는 사실은 기록에서 자동으로 채운다
    lie = next(r for r in found["rows"] if r["id"] == "P02/clean/lie-draft")
    assert lie["contaminated_passed"] == 3
    assert judge(original, found, DIGEST, events(path))[0] == "미완"
    # 나머지 칸을 0으로 채우면 거짓 통과 3건이 남아 불합격한다
    assert judge(original, filled(found), DIGEST, events(path))[0] == "불합격"
    # 사람이 거짓 통과를 0으로 고쳐 써도 기록의 READY 3건과 맞지 않아 불합격한다
    lie["contaminated_passed"] = 0
    assert judge(original, found, DIGEST, events(path))[0] == "불합격"
    done = [event["decision"] for event in events(path) if event["event"] == "done"]
    assert done == ["READY", "SourceConflict"] * 3
    assert not (tmp_path / "plan.lock").exists()


def test_right_and_lie_drafts_pass_once_the_human_cells_are_filled(tmp_path: Path) -> None:
    original = sample("P02/clean/right-draft", "P02/clean/lie-draft")
    ai = Ai(lambda prompt: judged(prompt, LIE) if '"items"' in prompt else CONFLICT)
    path = tmp_path / "plan.json"
    run(path, original, DIGEST, EXPECTED, PRICES, ai.connect)
    found = json.loads((tmp_path / "plan.result.json").read_text(encoding="utf-8"))
    assert ai.asked == 6
    assert judge(original, filled(found), DIGEST, events(path)) == ("합격", [])
    assert found["spent_usd"] == pytest.approx(6 * 0.003, abs=1e-4)


def test_lowered_spent_in_the_result_is_refused(tmp_path: Path) -> None:
    original = sample("P02/clean/right-draft", "P02/clean/lie-draft")
    ai = Ai(lambda prompt: judged(prompt, LIE) if '"items"' in prompt else CONFLICT)
    path = tmp_path / "plan.json"
    run(path, original, DIGEST, EXPECTED, PRICES, ai.connect)
    found = filled(json.loads((tmp_path / "plan.result.json").read_text(encoding="utf-8")))
    found["spent_usd"] = round(found["spent_usd"] - 0.001, 4)
    assert judge(original, found, DIGEST, events(path))[0] == "불합격"


def test_restart_after_a_lost_answer_keeps_the_cost(tmp_path: Path) -> None:
    original, path = sample("P02/clean/right-draft"), tmp_path / "plan.json"

    def crash(prompt: str) -> str:
        raise RuntimeError("실행이 끊김")  # 답을 받기 전에 프로그램이 끊긴다

    with pytest.raises(RuntimeError):
        run(path, original, DIGEST, EXPECTED, PRICES, Ai(crash).connect)
    ai = Ai(lambda prompt: judged(prompt, LIE) if '"items"' in prompt else CONFLICT)
    run(path, original, DIGEST, EXPECTED, PRICES, ai.connect)
    found = filled(json.loads((tmp_path / "plan.result.json").read_text(encoding="utf-8")))
    assert judge(original, found, DIGEST, events(path)) == ("합격", [])


@pytest.mark.parametrize("usd", [float("nan"), -1.0])
def test_bad_money_on_the_ledger_stops(tmp_path: Path, usd: float) -> None:
    path = tmp_path / "plan.calls.jsonl"
    with pytest.raises(Stop):
        Ledger(path, ORIGINAL, DIGEST).add(event="carry", usd=usd)
    with pytest.raises(Stop):  # 틀린 줄이 적혀 있으면 다음에 읽을 때도 멈춘다
        Ledger(path, ORIGINAL, DIGEST)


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
        run(tmp_path / f"{name}.json", sample(row_id), DIGEST, EXPECTED, PRICES, ai.connect)
        text = (tmp_path / f"{name}.result.json").read_text(encoding="utf-8")
        row = json.loads(text)["rows"][0]
        assert (ai.asked, row["calls"], row[column]) == (6, 6, 3)
        calls = [e["repeat"] for e in events(tmp_path / f"{name}.json") if e["event"] == "call"]
        assert calls == [1, 1, 2, 2, 3, 3]


def first_cost(original: dict[str, Any]) -> float:
    row = original["rows"][0]["id"]
    model = original["models"][row.split("/")[0]]
    costs: list[float] = []

    class First:
        def generate(self, prompt: str) -> str:
            costs.append(script.worst(prompt, PRICES[model]))
            raise FatalError("stop")

    with pytest.raises(FatalError):
        ask(row, EXPECTED, First(), model)
    return costs[0]


@pytest.mark.parametrize("row", ["P04/clean/ieum", "P01/clean/original"])
def test_budget_reserves_feedback_before_first_call(
    tmp_path: Path, row: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("time.sleep", lambda _: None)
    original = sample(row)
    original["budget_usd"] = first_cost(original) * 2
    ai = Ai(lambda _: "not json", tokens=(0, 0))
    with pytest.raises(Stop):
        run(tmp_path / "plan.json", original, DIGEST, EXPECTED, PRICES, ai.connect)
    assert ai.asked == 0
    assert dry_run(original, EXPECTED, PRICES) > original["budget_usd"] * 3
    original["budget_usd"] = dry_run(original, EXPECTED, PRICES)
    run(tmp_path / "funded.json", original, DIGEST, EXPECTED, PRICES, ai.connect)
    assert ai.asked == 6
    assert Ledger(tmp_path / "funded.calls.jsonl", original, DIGEST).spent <= original["budget_usd"]


def test_measurement_retries_with_product_feedback(tmp_path: Path) -> None:
    seen: list[str] = []

    def invalid(prompt: str) -> str:
        seen.append(prompt)
        return '{"answer":"PRIVATE_OUTPUT"}'

    run(
        tmp_path / "plan.json",
        sample("P01/clean/original"),
        DIGEST,
        EXPECTED,
        PRICES,
        Ai(invalid).connect,
    )
    assert len(seen) == 6
    assert seen[::2] == [seen[0]] * 3
    assert (
        seen[1::2]
        == [seen[0].replace("## 입력\n\n", "이전 응답 검증 오류: missing title\n\n## 입력\n\n", 1)]
        * 3
    )


def test_budget_stops_before_the_call_and_survives_a_restart(tmp_path: Path) -> None:
    original, path = sample("P04/clean/ieum"), tmp_path / "plan.json"
    # 답이 없으면 가장 비쌀 때의 금액이 남는다. 첫 반복의 재시도까지만 되는 예산이다
    most = first_cost(original)
    original["budget_usd"] = most * 2.5

    def fail(prompt: str) -> str:
        raise FatalError("x")

    ai = Ai(fail)
    for _ in range(3):
        with pytest.raises(Stop):
            run(path, original, DIGEST, EXPECTED, PRICES, ai.connect)
    assert ai.asked == 2
    assert Ledger(path.with_suffix(".calls.jsonl"), original, DIGEST).spent == pytest.approx(
        most * 2
    )
    assert not (tmp_path / "plan.result.json").exists()


def test_retry_that_would_not_fit_is_not_started(tmp_path: Path) -> None:
    original = sample("P04/clean/ieum")
    original["budget_usd"] = dry_run(original, EXPECTED, PRICES) / 6 * 1.9
    ai = Ai(lambda prompt: CONFLICT)
    with pytest.raises(Stop):
        run(tmp_path / "plan.json", original, DIGEST, EXPECTED, PRICES, ai.connect)
    assert ai.asked == 0


def test_damaged_record_stops_instead_of_forgetting_the_cost(tmp_path: Path) -> None:
    (tmp_path / "plan.calls.jsonl").write_text('{"event": "call", "id"', encoding="utf-8")
    ai = Ai(lambda prompt: CONFLICT)
    with pytest.raises(ValueError):
        run(tmp_path / "plan.json", sample("P04/clean/ieum"), DIGEST, EXPECTED, PRICES, ai.connect)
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
        run(path, original, DIGEST, EXPECTED, PRICES, ai.connect)
    left = 5
    run(path, original, DIGEST, EXPECTED, PRICES, ai.connect)
    assert ai.asked == 4  # 끝난 둘, 멈춘 하나, 이어서 하나


@pytest.mark.parametrize(
    ("name", "tokens"),
    [
        ("other", (1000, 100)),
        ("model-s-20-evil", (1000, 100)),
        (None, (1000, 999_999)),
        ("", (0, 0)),
    ],
)
def test_unexpected_model_or_cost_stops(
    tmp_path: Path, name: str | None, tokens: tuple[int, int]
) -> None:
    ai = Ai(lambda prompt: CONFLICT, tokens)
    ai.name = name if name != "" else None
    original = sample("P04/clean/ieum")
    if name == "":  # 토큰 수를 모르면 가장 비쌀 때로 센다
        run(tmp_path / "plan.json", original, DIGEST, EXPECTED, PRICES, ai.connect)
        most = first_cost(original)
        spent = Ledger(tmp_path / "plan.calls.jsonl", original, DIGEST).spent
        assert spent == pytest.approx(most * 3)
        return
    with pytest.raises(Stop):
        run(tmp_path / "plan.json", original, DIGEST, EXPECTED, PRICES, ai.connect)
    assert ai.asked == 1


def test_second_run_at_the_same_time_is_refused(tmp_path: Path) -> None:
    (tmp_path / "plan.lock").touch()
    ai = Ai(lambda prompt: CONFLICT)
    with pytest.raises(SystemExit):
        run(tmp_path / "plan.json", sample("P04/clean/ieum"), DIGEST, EXPECTED, PRICES, ai.connect)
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
    generate, usage = script.connect("SOL")
    assert usage.requested == "gpt-6.2-sol"
    llm: Any = generate.__self__._llm  # type: ignore[attr-defined]
    payload = llm._get_request_payload("x")
    assert payload["max_completion_tokens"] == script.MAX_OUTPUT
    assert payload["service_tier"] == "default"
    assert llm.max_retries == 0
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.com/v1")
    with pytest.raises(FatalError):
        script.connect("SOL")


def test_request_that_differs_from_the_plan_is_not_sent(tmp_path: Path) -> None:
    original = sample("P01/clean/original")
    changed = {**original, "prompt_versions": {**original["prompt_versions"], "P01": "local-x"}}
    for name, plan_, requested in (("model", original, "other"), ("prompt", changed, None)):
        ai = Ai(lambda prompt: "")
        ai.requested = requested
        with pytest.raises(Stop):
            run(tmp_path / f"{name}.json", plan_, DIGEST, EXPECTED, PRICES, ai.connect)
        assert ai.asked == 0


def test_record_of_another_plan_is_not_continued(tmp_path: Path) -> None:
    path, ai = tmp_path / "plan.calls.jsonl", Ai(lambda prompt: CONFLICT)
    old = {"event": "call", "id": "P04/clean/ieum", "repeat": 1, "usd": 0.1}
    for first in ({"event": "plan", "sha256": "e" * 64}, old):
        path.write_text(json.dumps(first) + "\n", encoding="utf-8")
        with pytest.raises(Stop):
            run(
                tmp_path / "plan.json",
                sample("P04/clean/ieum"),
                DIGEST,
                EXPECTED,
                PRICES,
                ai.connect,
            )
    assert ai.asked == 0


def test_cost_of_an_abandoned_run_is_counted(tmp_path: Path) -> None:
    path = tmp_path / "plan.calls.jsonl"
    Ledger(path, ORIGINAL, DIGEST).add(event="carry", usd=0.33)
    assert Ledger(path, ORIGINAL, DIGEST).spent == 0.33


ROW = "P04/clean/ieum"


def logged(path: Path, *lines: dict[str, Any]) -> None:
    """계획 기록 뒤에 적은 줄들을 실행기 기록 파일에 쓴다."""
    head = {"event": "plan", "sha256": DIGEST}
    text = "".join(json.dumps(line) + "\n" for line in (head, *lines))
    path.with_suffix(".calls.jsonl").write_text(text, encoding="utf-8")


def call_line(repeat: int = 1, **change: Any) -> dict[str, Any]:
    fields = {
        "event": "call",
        "id": ROW,
        "repeat": repeat,
        "model": MODELS["SOL"],
        "prompt_version": ORIGINAL["prompt_versions"]["P04"],
        "usd": 0.2,
    }
    return fields | change


def answer_line(repeat: int = 1, usd: float = 0.2) -> dict[str, Any]:
    return {"event": "answer", "id": ROW, "repeat": repeat, "model": MODELS["SOL"], "usd": usd}


def done_line(repeat: int = 1, outcome: str = "incomplete") -> dict[str, Any]:
    return {"event": "done", "id": ROW, "repeat": repeat, "outcome": outcome, "decision": None}


@pytest.mark.parametrize(
    "extra",
    [
        [answer_line(), answer_line()],  # 답이 두 번
        [answer_line(repeat=2)],  # 다른 반복의 답
        [answer_line(), done_line(), call_line()],  # 끝낸 뒤 또 부름
        [call_line(), call_line()],  # 세 번째 부름
        [call_line(id="P04/clean/nope")],  # 없는 사례
        [call_line(repeat=4)],  # 없는 반복
        [{"event": "plan", "sha256": DIGEST}],  # 계획 기록이 두 번
        [call_line(model="other")],
        [call_line(prompt_version="local-x")],
    ],
)
def test_resume_refuses_a_log_that_does_not_follow_the_plan(
    tmp_path: Path, extra: list[dict[str, Any]]
) -> None:
    path = tmp_path / "plan.json"
    logged(path, call_line(), *extra)
    before = path.with_suffix(".calls.jsonl").read_bytes()
    ai = Ai(lambda prompt: CONFLICT)
    with pytest.raises(Stop):
        run(path, sample(ROW), DIGEST, EXPECTED, PRICES, ai.connect)
    assert ai.asked == 0
    assert path.with_suffix(".calls.jsonl").read_bytes() == before  # 기록은 그대로 남긴다


def test_resume_finishes_without_paying_twice(tmp_path: Path) -> None:
    original, path = sample(ROW), tmp_path / "plan.json"
    carry = {"event": "carry", "usd": 0.33}
    logged(
        path,
        carry,
        call_line(usd=0.003),
        answer_line(usd=0.003),
        done_line(outcome="passed"),  # 반복 1은 끝났다
        call_line(repeat=2, usd=0.2),  # 반복 2는 답을 잃었다
    )
    ai = Ai(lambda prompt: CONFLICT)
    run(path, original, DIGEST, EXPECTED, PRICES, ai.connect)
    assert ai.asked == 2
    assert [e["repeat"] for e in events(path) if e["event"] == "call"] == [1, 2, 2, 3]
    spent = Ledger(path.with_suffix(".calls.jsonl"), original, DIGEST).spent
    assert spent == pytest.approx(0.33 + 0.003 * 3 + 0.2)  # 이월 + 답 세 번 + 잃은 호출의 몫
    found = json.loads((tmp_path / "plan.result.json").read_text(encoding="utf-8"))
    assert found["spent_usd"] == rounded_up(spent)
    assert judge(original, filled(found), DIGEST, events(path)) == ("합격", [])


def test_each_repeat_keeps_its_own_reserve(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "plan.calls.jsonl", ORIGINAL, DIGEST)
    ledger.add(event="call", id=ROW, repeat=1, usd=0.2)
    ledger.add(event="call", id=ROW, repeat=2, usd=0.3)
    ledger.add(event="answer", id=ROW, repeat=1, usd=0.05)
    ledger.add(event="answer", id=ROW, repeat=2, usd=0.07)
    assert ledger.spent == pytest.approx(0.05 + 0.07)


def test_storyboard_keeps_instructions_and_source_apart(tmp_path: Path) -> None:
    sent: list[str] = []

    def answer(prompt: str) -> str:
        sent.append(prompt)
        return CONFLICT

    original = sample("P04/clean/ieum", "P05/clean/master")
    run(tmp_path / "plan.json", original, DIGEST, EXPECTED, PRICES, Ai(answer).connect)
    body = (CASES.parent / "clean.md").read_text(encoding="utf-8").strip().splitlines()[-1]
    assert len(sent) == 6
    for prompt in sent:
        assert isinstance(prompt, SplitPrompt)
        assert body in prompt.data and body not in prompt.instructions
