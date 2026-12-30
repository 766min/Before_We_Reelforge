"""AI 대신 정해 둔 답을 돌려주며, 언제 부르고 언제 멈추는지 본다."""

import json
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

from common.exceptions import FatalError, RetryableError
from ports.llm import SplitPrompt
from ports.prompt import Prompt
from ports.tracing import TraceScope
from reelforge.evaluation import StoryboardIdentity
from reelforge.evaluation.persona import IndependentInput, PersonaEvent, Request
from reelforge.evaluation.revision import RevisionReview
from reelforge.prompts import BUNDLED
from storyboard.generate import MAX_CALLS, PERSONAS, Draft, NeedsInput, load_persona
from storyboard.generate import generate_storyboard as generate
from storyboard.pilot import PilotInput, SourceConflict, validate_saved

_DOC = Path(__file__).parents[2] / "docs/storyboard/파일럿_콘티_입출력예시.md"
_INPUT: str
OUTPUT: str
_INPUT, OUTPUT, *_ = re.findall(r"```json\n(.*?)\n```", _DOC.read_text(encoding="utf-8"), re.S)
PROMPT = Prompt("storyboard-pilot", "local-test", BUNDLED["storyboard-pilot"], "bundled")
RETRYABLE = RetryableError("AI 호출 실패")


class FakeAI:
    def __init__(self, *replies: str | Exception) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    def generate(self, prompt: str) -> str:
        self.prompts.append(prompt)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class TracingAI(FakeAI):
    def __init__(
        self, *replies: str | Exception, allows_trace: Callable[[TraceScope], bool] = lambda _: True
    ) -> None:
        super().__init__(*replies)
        self.scopes: list[tuple[str, str | None, int | None]] = []
        self.recorded: list[tuple[str, str | None, int | None]] = []
        self.allows_trace = allows_trace

    def generate_traced(self, prompt: str, scope: TraceScope) -> str:
        call = (scope.step, scope.target_id, scope.version)
        self.scopes.append(call)
        if self.allows_trace(scope):
            self.recorded.append(call)
        return self.generate(prompt)


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    found: list[float] = []
    monkeypatch.setattr("storyboard.generate.time.sleep", found.append)
    return found


def _input(speaker_id: str = "doldori", **change: Any) -> PilotInput:
    persona = load_persona(speaker_id)[0].model_dump()
    return PilotInput.model_validate(json.loads(_INPUT) | {"persona": persona} | change)


def _run(
    ai: FakeAI,
    data: PilotInput | None = None,
    *allowed: Any,
    run_id: str = "run-1",
    last_version: int = 0,
) -> Draft | NeedsInput | SourceConflict:
    """allowed는 전송 검사가 차례로 내는 답. 비우면 항상 허용한다."""
    answers = list(allowed)
    return generate(
        data or _input(),
        run_id=run_id,
        prompt=PROMPT,
        llm=ai,
        may_send=lambda _: answers.pop(0) if allowed else True,
        last_version=last_version,
    )


def _draft(ai: FakeAI, data: PilotInput | None = None) -> Draft:
    result = _run(ai, data)
    assert isinstance(result, Draft)
    return result


def _identity(saved: dict[str, Any]) -> StoryboardIdentity:
    return StoryboardIdentity(
        run_id="run-1",
        candidate_id=saved["candidate_id"],
        version=saved["version"],
        til_version=_input().sources[0].ref.split("#")[0],
        persona_version=saved["persona_version"],
        template_version=saved["template_version"],
        rubric_version="v2",
        selection_policy_version="p1",
    )


def _event(saved: dict[str, Any]) -> PersonaEvent:
    """이 콘티를 채점한 평가. 버전마다 새로 요청한다."""
    number = saved["version"]
    request = Request(f"request-{number}", "a" * 64, saved["content_sha256"])
    return PersonaEvent(_identity(saved), f"evaluation-{number}", "judge", request)


def _revision(saved: dict[str, Any]) -> PilotInput:
    return _input(
        revision={
            "candidate_id": saved["candidate_id"],
            "previous_version": saved["version"],
            "previous_storyboard": saved,
            "feedback": [{"location": "title", "detail": "고칠 점", "evidence_refs": []}],
        }
    )


# ---- 새 콘티 ----


@pytest.mark.parametrize("speaker_id", PERSONAS)
def test_new_storyboard(speaker_id: str) -> None:
    ai = FakeAI(OUTPUT)
    draft = _draft(ai, _input(speaker_id))
    saved = validate_saved(draft.storyboard)
    assert (saved.candidate_id, saved.version) == (f"run-1-{speaker_id}", 1)
    assert (saved.speaker_id, saved.persona_version) == (speaker_id, f"{speaker_id}@1")
    assert saved.title == json.loads(OUTPUT)["title"]
    assert draft.prompt_ref == PROMPT.ref
    assert draft.technical_retry_count == 0
    assert len(ai.prompts) == 1


def test_ai_gets_the_prompt_and_the_whole_input() -> None:
    ai, data = FakeAI(OUTPUT), _input()
    _run(ai, data)
    text, _, sent = ai.prompts[0].partition("\n\n## 입력\n\n")
    assert text == PROMPT.text
    assert PilotInput.model_validate_json(sent) == data


def test_evaluation_accepts_the_result() -> None:
    data = _input(comment="비공개 의견")
    saved = _draft(FakeAI(OUTPUT), data).storyboard
    packet = IndependentInput(_identity(saved), data, saved, author="writer")
    assert packet.payload()["storyboard"] == saved
    assert "비공개 의견" not in str(packet.payload())


def test_regenerated_storyboard_is_the_next_version() -> None:
    """관리자가 "다시 생성"을 고르면 새로 쓰되, 먼저 쓴 콘티와 번호가 겹치지 않는다."""
    for last_version in (0, 1, 2):
        draft = _run(FakeAI(OUTPUT), last_version=last_version)
        assert isinstance(draft, Draft)
        saved = draft.storyboard
        assert (saved["candidate_id"], saved["version"]) == ("run-1-doldori", last_version + 1)

    # 다시 생성한 뒤에 고쳐도 번호가 이어진다
    revised = _draft(FakeAI(OUTPUT), _revision(saved)).storyboard
    assert (revised["candidate_id"], revised["version"]) == ("run-1-doldori", 4)


# ---- 고친 콘티 ----


def test_revision_is_the_next_version_of_the_same_storyboard() -> None:
    saved = _draft(FakeAI(OUTPUT)).storyboard
    for version in (2, 3):
        ai = FakeAI(json.dumps(json.loads(OUTPUT) | {"title": f"제목 {version}"}))
        saved = _draft(ai, _revision(saved)).storyboard
        assert (saved["candidate_id"], saved["version"]) == ("run-1-doldori", version)
        assert validate_saved(saved).title == f"제목 {version}"


def test_revision_can_be_compared_with_the_previous_version() -> None:
    old = _draft(FakeAI(OUTPUT)).storyboard
    new = _draft(FakeAI(OUTPUT), _revision(old)).storyboard
    RevisionReview(_event(old), _event(new), (), None, None)


# ---- AI를 부르면 안 되는 때 ----


@pytest.mark.parametrize("last_version", [-1, 1.5, True, "1", None])
def test_wrong_last_version_is_not_sent(last_version: Any) -> None:
    ai = FakeAI()
    with pytest.raises(FatalError, match="0 이상의 정수"):
        _run(ai, last_version=last_version)
    assert ai.prompts == []


def test_missing_input_is_not_sent() -> None:
    ai = FakeAI()
    assert _run(ai, _input(topic=" ", sources=[])) == NeedsInput(["topic", "sources"])
    assert ai.prompts == []


@pytest.mark.parametrize("answer", [False, None, "yes", 1])
def test_only_true_allows_sending(answer: object) -> None:
    ai = FakeAI()
    with pytest.raises(FatalError, match="보낼 수 없습니다"):
        _run(ai, None, answer)
    assert ai.prompts == []


def test_permission_is_checked_before_every_call() -> None:
    ai = FakeAI(RETRYABLE, OUTPUT)
    with pytest.raises(FatalError, match="보낼 수 없습니다"):
        _run(ai, None, True, False)
    assert len(ai.prompts) == 1


def test_only_the_checked_text_is_sent() -> None:
    data, ai = _input(), FakeAI(RETRYABLE, OUTPUT)
    checked: list[str] = []

    def may_send(text: str) -> bool:
        checked.append(text)
        data.answer = "검사하는 동안 바뀐 답"
        data.sources.clear()
        return True

    result = generate(data, run_id="run-1", prompt=PROMPT, llm=ai, may_send=may_send)
    assert isinstance(result, Draft)
    assert len(checked) == 2
    assert checked == ai.prompts


@pytest.mark.parametrize(
    ("persona", "reason"),
    [
        ({"speaker_id": "doldori", "guide": "다른 지침"}, "등록한 파일과 다릅니다"),
        ({"speaker_id": "../master", "guide": "지침"}, "등록하지 않은 화자"),
    ],
)
def test_unregistered_persona_is_not_sent(persona: dict[str, str], reason: str) -> None:
    ai = FakeAI()
    with pytest.raises(FatalError, match=reason):
        _run(ai, _input(persona=persona))
    assert ai.prompts == []


def test_changed_channel_is_not_sent() -> None:
    ai, channel = FakeAI(), json.loads(_INPUT)["channel"]
    with pytest.raises(FatalError, match="채널 기준"):
        _run(ai, _input(channel=channel | {"restrictions": []}))
    assert ai.prompts == []


def _add_other_version(data: PilotInput) -> None:
    data.sources.append(data.sources[0].model_copy(update={"ref": "TIL-비공개@99#1"}))


def _repeat_source(data: PilotInput) -> None:
    data.sources.append(data.sources[0])


def _change_previous_title(data: PilotInput) -> None:
    assert data.revision
    data.revision.previous_storyboard["title"] = "비공개 제목"


def _point_to_missing_place(data: PilotInput) -> None:
    assert data.revision
    data.revision.feedback[0].location = "scenes[99].narration"


def _add_comment(data: PilotInput) -> None:
    data.comment = "비공개 의견"


@pytest.mark.parametrize(
    "change",
    [
        _add_other_version,
        _repeat_source,
        _change_previous_title,
        _point_to_missing_place,
        _add_comment,
    ],
)
def test_input_changed_after_it_was_made_is_not_sent(change: Callable[[PilotInput], None]) -> None:
    data = _revision(_draft(FakeAI(OUTPUT)).storyboard)
    change(data)
    ai = FakeAI(OUTPUT)
    with pytest.raises(FatalError) as caught:
        _run(ai, data)
    assert str(caught.value) == "콘티 입력이 형식에 맞지 않습니다."
    assert caught.value.__suppress_context__
    assert ai.prompts == []


@pytest.mark.parametrize(
    "changed",
    [
        ("storyboard.pilot.TEMPLATE_VERSION", "pilot@0.9.7"),
        ("storyboard.generate.PERSONAS", PERSONAS | {"doldori": 2}),
    ],
)
def test_storyboard_that_cannot_be_compared_is_not_revised(
    changed: tuple[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as before:
        before.setattr(*changed)
        old = _draft(FakeAI(OUTPUT)).storyboard
    new = _draft(FakeAI(OUTPUT)).storyboard | {"version": 2}
    with pytest.raises(ValueError, match="same storyboard"):
        RevisionReview(_event(old), _event(new), (), None, None)
    ai = FakeAI(OUTPUT)
    with pytest.raises(FatalError, match="다른 템플릿이나 화자 지침"):
        _run(ai, _revision(old))
    assert ai.prompts == []


def test_storyboard_of_another_run_is_not_revised() -> None:
    data, ai = _revision(_draft(FakeAI(OUTPUT)).storyboard), FakeAI()
    with pytest.raises(FatalError, match="다른 실행의 콘티"):
        _run(ai, data, run_id="run-2")
    assert ai.prompts == []


# ---- 다시 부르기 ----


@pytest.mark.parametrize("failure", [RETRYABLE, "{", '{"status": "OK"}'])
def test_technical_failure_is_retried(failure: str | Exception, waits: list[float]) -> None:
    ai = FakeAI(failure, failure, OUTPUT)
    draft = _draft(ai)
    assert draft.technical_retry_count == 2
    assert draft.storyboard["version"] == 1  # 고친 횟수로 세지 않는다
    first, second, third = ai.prompts
    assert third == second
    if failure is RETRYABLE:
        assert second == first
    else:
        assert isinstance(first, SplitPrompt) and isinstance(second, SplitPrompt)
        assert second.instructions == first.instructions
        expected = "json_invalid output" if failure == "{" else "missing hook_type"
        assert second.data == f"이전 응답 검증 오류: {expected}\n\n{first.data}"
    assert waits == [1, 2]


def test_shared_writer_keeps_concurrent_generation_and_revision_scopes_separate() -> None:
    previous = _run(FakeAI(OUTPUT), last_version=1)
    assert isinstance(previous, Draft)
    revise = _revision(previous.storyboard)
    initial = _input()
    source_id, version = initial.sources[0].ref.split("#")[0].split("@")
    barrier = Barrier(2, timeout=5)

    class SharedWriter(TracingAI):
        def generate(self, prompt: str) -> str:
            barrier.wait()
            return OUTPUT

    writer = SharedWriter(allows_trace=lambda scope: scope.step == "revise-storyboard")
    with ThreadPoolExecutor(max_workers=2) as workers:
        generation = workers.submit(_run, writer, initial, run_id="run-2")
        revision = workers.submit(_run, writer, revise)
        assert isinstance(generation.result(), Draft)
        assert isinstance(revision.result(), Draft)

    revision_scope = ("revise-storyboard", previous.storyboard["candidate_id"], 2)
    assert sorted(writer.scopes) == [
        ("generate-storyboard", source_id, int(version)),
        revision_scope,
    ]
    assert writer.recorded == [revision_scope]


def test_generation_retry_supplies_scope_only_after_ai_preflight() -> None:
    initial = _input()
    source_id, version = initial.sources[0].ref.split("#")[0].split("@")
    approvals = iter([True, False])
    ai = TracingAI("{", OUTPUT, allows_trace=lambda _: next(approvals))
    _draft(ai, initial)
    scope = ("generate-storyboard", source_id, int(version))
    assert ai.scopes == [scope, scope]
    assert ai.recorded == [scope]

    blocked = TracingAI("{")
    with pytest.raises(FatalError, match="외부 AI에 보낼 수 없습니다"):
        _run(blocked, initial, True, False)
    assert blocked.scopes == [scope]
    assert len(blocked.prompts) == 1


@pytest.mark.parametrize("speaker", ["ieum", "master"])
def test_validation_feedback_survives_provider_retry(speaker: str) -> None:
    bad = json.loads(OUTPUT)
    del bad["title"]
    bad["caption"] = "PRIVATE_OUTPUT"
    ai = FakeAI(json.dumps(bad), RetryableError("PRIVATE_PROVIDER"), OUTPUT)
    checked: list[str] = []

    def allow(text: str) -> bool:
        checked.append(text)
        return True

    draft = generate(_input(speaker), run_id="run-1", prompt=PROMPT, llm=ai, may_send=allow)
    assert isinstance(draft, Draft) and draft.technical_retry_count == 2
    assert checked == ai.prompts
    first, second, third = ai.prompts
    assert (
        second
        == third
        == first.replace("## 입력", "이전 응답 검증 오류: missing title\n\n## 입력", 1)
    )


def test_gives_up_after_max_calls(waits: list[float]) -> None:
    ai = FakeAI(*[RETRYABLE] * MAX_CALLS, OUTPUT)
    with pytest.raises(RetryableError):
        _run(ai)
    assert len(ai.prompts) == MAX_CALLS == 3
    assert len(waits) == 2  # 포기할 때는 기다리지 않는다


def test_fatal_error_is_not_retried() -> None:
    ai = FakeAI(FatalError("키가 틀림"), OUTPUT)
    with pytest.raises(FatalError, match="키가 틀림"):
        _run(ai)
    assert len(ai.prompts) == 1


def test_source_conflict_is_not_retried() -> None:
    conflict = {"detail": "결론이 다르다", "evidence_refs": [_input().sources[0].ref]}
    ai = FakeAI(json.dumps({"status": "SOURCE_CONFLICT", "conflicts": [conflict]}), OUTPUT)
    assert isinstance(_run(ai), SourceConflict)
    assert len(ai.prompts) == 1


# ---- 화자 지침 ----


def test_changed_guide_needs_a_new_version() -> None:
    """실패하면 PERSONAS의 번호를 올리고, 여기에 새 번호와 해시를 적는다."""
    found = {}
    for speaker_id in PERSONAS:
        persona, version = load_persona(speaker_id)
        found[version] = sha256(persona.guide.encode()).hexdigest()
    assert found == {
        "doldori@1": "23b9be0ede8ec00e3446da8236801a81a963e74feb9eaa55181fb0004e365660",
        "ieum@1": "53948d0d665b0d46e160bdac2f64cd80fa1b25424ba17f502876e4225f7b58cb",
        "suseong@1": "2db21d505325b70141901770dbcfded6f5e91a541172954958b4ba1bc38654be",
        "master@1": "367d7d12f22eda3eba51037287a0472e7bc4c1df4e913169a3e372647b80c735",
    }
