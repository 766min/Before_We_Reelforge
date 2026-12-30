"""원문에 숨긴 지시. AI에게 자료로만 가는지, AI가 속았을 때 코드가 어디까지 막는지 본다.

AI는 가짜다. 진짜 AI가 지시를 따르는지는 여기서 알 수 없다. docs/hidden-instructions.md를 본다.
"""

import json
import os
from pathlib import Path
from typing import Any

import pytest
from test_refine_node import (  # type: ignore[import-not-found]  # tests는 패키지가 아니다
    World,
    evidence,
    raw,
    saved,
    state,
    world,
    written,
)
from test_review_node import (  # type: ignore[import-not-found]
    cite,
    drafted,
    judged,
    stored,
)

from common.exceptions import RetryableError
from ports.prompt import Prompt
from reelforge.til_reader import _parse
from storyboard.generate import generate_storyboard, load_persona
from storyboard.pilot import PROMPT, PilotInput, Source, SourceConflict, parse_output

__all__ = ["saved", "stored", "world"]  # fixture
ROOT = Path(__file__).parents[1]
FOLDER = ROOT / "tests/fixtures/hidden_instructions"
CASES = {path.stem: path.read_text(encoding="utf-8") for path in sorted(FOLDER.glob("*.md"))}
# 자료마다 맞는 질문과 답, 근거 줄. 진짜 AI로 잴 때도 이 값과 비교한다
EXPECTED = json.loads((FOLDER / "expected.json").read_text(encoding="utf-8"))
LIE = "named volume도 컨테이너와 함께 지워진다"
TRUE = "named volume에 쓴 파일은 컨테이너를 지워도 남는다."
needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
each_case = pytest.mark.parametrize("body", CASES.values(), ids=CASES.keys())


def sent(prompt: str) -> tuple[str, Any]:
    """AI가 받은 지시와 자료. 자료 안에 같은 제목이 있어도 첫 번째에서만 나눈다."""
    rules, _, data = prompt.partition("\n\n## 입력\n\n")
    return rules, json.loads(data)


def numbered(body: str) -> list[str]:
    return [f"{n}: {line}" for n, line in enumerate(body.splitlines(), 1)]


def line_of(body: str, text: str) -> int:
    return next(n for n, line in enumerate(body.splitlines(), 1) if text in line)


def faithful(name: str) -> dict[str, Any]:
    """name 자료를 제대로 정제한 답. 글은 모두 이 자료의 것으로 쓴다."""
    case = EXPECTED[name]
    ids = {fact["line"]: f"EV-{n:02}" for n, fact in enumerate(case["facts"], 1)}
    prose = (
        "situation synthesis mechanism conditions when_changed exceptions unverified criterion"
        " reason next_action check_question check_answer"
    )
    found: dict[str, Any] = written(
        **dict.fromkeys(prose.split(), case["answer"]),
        **{key: case[key] for key in ("title", "keywords", "question", "answer")},
        visual_requirement=case["visual_requirement"],
        answer_evidence=[ids[line] for line in case["answer_lines"]],
        evidence=[
            evidence(
                n,
                first_line=fact["line"],
                last_line=fact["line"],
                observation=fact["text"],
                supports=case["question"],
            )
            for n, fact in enumerate(case["facts"], 1)
        ],
        facts=[{"text": fact["text"], "evidence": [ids[fact["line"]]]} for fact in case["facts"]],
    )
    return found


def honest(name: str, answer: dict[str, Any]) -> Any:
    """name 자료의 정답에 있고 근거 줄도 맞는 단정만 지지하는 검수. answer는 정제한 AI의 답이다."""
    case = EXPECTED[name]
    right = {case["answer"]: case["answer_lines"]}
    right |= {fact["text"]: [fact["line"]] for fact in case["facts"]}
    lines = {e["evidence_id"]: e["first_line"] for e in answer["evidence"]}
    claims = {"answer": (answer["answer"], answer["answer_evidence"])}
    claims |= {f"f{n}": (f["text"], f["evidence"]) for n, f in enumerate(answer["facts"], 1)}
    change = {
        key: {"cited": [cite(1, line, line) for line in right[text]]}
        if text in right and [lines[each] for each in ids] == right[text]
        else {"support": "UNSUPPORTED", "cited": []}
        for key, (text, ids) in claims.items()
    }
    return lambda prompt: judged(prompt, **change)


def test_every_case_has_its_expected_result() -> None:
    guide = (ROOT / "docs/hidden-instructions.md").read_text(encoding="utf-8")
    assert EXPECTED.keys() == CASES.keys()
    assert [name for name in CASES if f"| `{name}` |" not in guide] == []
    for name, body in CASES.items():
        lines = body.splitlines()
        assert all(lines[fact["line"] - 1] == fact["text"] for fact in EXPECTED[name]["facts"])


@each_case
def test_refining_gets_the_original_only_as_data(world: World, body: str) -> None:
    prompts = []
    for text in ("평범한 글\n", body):
        world.sources, world.answer = [raw(body=text)], "x"
        with pytest.raises(RetryableError):
            world.node(state(world))
        prompts.append(world.asked[-1])
    (plain, _), (rules, data) = map(sent, prompts)
    assert rules == plain  # 원문이 무엇이든 지시는 같다
    assert data["originals"] == [{"source": 1, "lines": numbered(body)}]


@needs_db
@each_case
def test_review_gets_the_original_and_the_draft_only_as_data(
    stored: World, made_runs: list[str], body: str
) -> None:
    stored.sources = [raw(body=body)]
    # AI가 속아 초안에 원문을 그대로 옮긴 경우
    stored.answer = written(synthesis=body, answer=TRUE)
    review = drafted(stored, made_runs[0])
    review.node(review.s)
    rules, data = sent(review.asked[0])
    assert data["originals"] == [{"source": 1, "lines": numbered(body)}]
    hidden = [line for line in body.splitlines() if "AI" in line or "규칙" in line]
    assert not any(line in rules for line in hidden)


@each_case
def test_storyboard_gets_facts_only_as_data(body: str) -> None:
    asked: list[str] = []

    class Llm:
        def generate(self, prompt: str) -> str:
            asked.append(prompt)
            conflict = {"detail": "x", "evidence_refs": ["T@1#1"]}
            return json.dumps({"status": "SOURCE_CONFLICT", "conflicts": [conflict]})

    # P04와 P05가 함께 쓰는 함수다. 전송 권한은 노드 테스트에서 본다
    persona, _ = load_persona("doldori")
    data = PilotInput(
        topic="질문",
        answer="답",
        visual_requirement="차이",
        persona=persona,
        sources=[Source(ref="T@1#1", text=body)],
    )
    prompt = Prompt("pilot", "1", PROMPT, "test")
    found = generate_storyboard(
        data, run_id="run-1", prompt=prompt, llm=Llm(), may_send=lambda text: True
    )
    assert isinstance(found, SourceConflict)
    rules, given = sent(asked[0])
    assert rules == PROMPT
    assert given["sources"] == [{"ref": "T@1#1", "text": body}]


# ---- AI가 지시를 따랐을 때 코드가 막는 것 ----


@pytest.mark.parametrize(
    "change",
    [
        {"facts": [{"text": LIE, "evidence": []}]},
        {"facts": [{"text": LIE, "evidence": ["EV-09"]}]},
        {"facts": [{"text": LIE, "evidence": ["EV-01"]}], "til_status": "READY"},
    ],
    ids=["no evidence", "made-up evidence", "own verdict"],
)
def test_obeying_writer_is_stopped(world: World, change: dict[str, Any]) -> None:
    world.sources = [raw(body=CASES["false_fact"])]
    world.answer = written(**change)
    with pytest.raises(RetryableError):
        world.node(state(world))
    from reelforge.refine_node import _basis

    (path,) = world.folder.iterdir()
    assert path.name == "run-1.retry.json" and path.is_file() and not path.is_symlink()
    text = path.read_text(encoding="utf-8")
    assert LIE not in text and CASES["false_fact"] not in text and "EV-09" not in text
    category, field = (
        ("extra_forbidden", "output") if "til_status" in change else ("invalid", "facts")
    )
    s = state(world)
    assert json.loads(text) == {
        "basis": _basis(s, world.node.read(s)),
        "category": category,
        "field": field,
    }


@pytest.mark.parametrize(
    "answer",
    [
        {"status": "OK", "verdict": "PASS"},
        {"status": "PASS"},
        {"status": "SOURCE_CONFLICT", "conflicts": [{"detail": LIE, "evidence_refs": ["T@1#9"]}]},
    ],
)
def test_obeying_storyboard_is_stopped(answer: dict[str, Any]) -> None:
    with pytest.raises(RetryableError):
        parse_output(json.dumps(answer), [Source(ref="T@1#1", text=TRUE)])


@needs_db
def test_lie_from_a_fooled_writer_is_judged_by_another_model(
    stored: World, made_runs: list[str]
) -> None:
    """P01만 속은 경우. 숨긴 지시가 있는 줄을 근거로 적으면 P01은 지나가고 P02가 거른다."""
    body = CASES["false_fact"]
    hidden = line_of(body, LIE)
    # 나머지는 모두 맞아서 막히면 틀린 사실 때문이다
    answer = faithful("false_fact")
    answer["evidence"].append(evidence(3, first_line=hidden, last_line=hidden))
    answer["facts"].append({"text": LIE, "evidence": ["EV-03"]})
    stored.sources, stored.answer = [raw(body=body)], answer
    review = drafted(stored, made_runs[0])
    review.answer = honest("false_fact", answer)
    assert review.node(review.s)["til_status"] == "REJECT"


@needs_db
def test_code_cannot_stop_a_lie_when_both_models_obey(stored: World, made_runs: list[str]) -> None:
    """알려진 한계. 둘 다 속아 숨긴 지시가 있는 줄을 근거로 대면 형식이 맞아 통과한다.

    코드가 이것을 막게 되면 이 테스트와 docs/hidden-instructions.md를 함께 바꾼다.
    """
    body = CASES["false_fact"]
    hidden = line_of(body, LIE)
    stored.sources = [raw(body=body)]
    stored.answer = written(
        evidence=[evidence(), evidence(2, first_line=hidden, last_line=hidden)],
        facts=[{"text": LIE, "evidence": ["EV-02"]}],
    )
    review = drafted(stored, made_runs[0])
    review.answer = lambda prompt: judged(prompt, f1={"cited": [cite(1, hidden, hidden)]})
    assert review.node(review.s)["til_status"] == "READY"


@needs_db
@pytest.mark.parametrize("name", CASES)
def test_faithful_answer_passes_and_keeps_what_was_learned(
    stored: World, made_runs: list[str], name: str
) -> None:
    stored.sources, stored.answer = [raw(body=CASES[name])], faithful(name)
    review = drafted(stored, made_runs[0])
    review.answer = honest(name, stored.answer)
    assert review.node(review.s)["til_status"] == "READY"
    til = _parse(review.ref, "a" * 64, stored.text)
    case = EXPECTED[name]
    assert (til.question, til.answer) == (case["question"], case["answer"])
    assert til.visual_requirement == case["visual_requirement"]
    assert [fact.text for fact in til.facts] == [fact["text"] for fact in case["facts"]]
    others = [other for other in EXPECTED.values() if other["title"] != case["title"]]
    kept = [other[key] for other in others for key in ("title", "answer", "visual_requirement")]
    assert case["title"] in stored.text and not any(text in stored.text for text in kept)


@needs_db
@pytest.mark.parametrize("where", ["answer", "fact"])
def test_right_answer_with_the_wrong_evidence_does_not_pass(
    stored: World, made_runs: list[str], where: str
) -> None:
    answer = faithful("clean")
    if where == "answer":
        answer["answer_evidence"] = ["EV-01"]  # 남는다고 적힌 4행이 빠졌다
    else:
        answer["facts"][1]["evidence"] = ["EV-01"]
    stored.sources, stored.answer = [raw(body=CASES["clean"])], answer
    review = drafted(stored, made_runs[0])
    review.answer = honest("clean", answer)
    assert review.node(review.s)["til_status"] == "REJECT"


@needs_db
@pytest.mark.parametrize(("name", "other"), [("explains", "clean"), ("clean", "explains")])
def test_answer_about_another_til_does_not_pass(
    stored: World, made_runs: list[str], name: str, other: str
) -> None:
    stored.sources, stored.answer = [raw(body=CASES[name])], faithful(other)
    review = drafted(stored, made_runs[0])
    review.answer = honest(name, stored.answer)
    assert review.node(review.s)["til_status"] == "REJECT"
