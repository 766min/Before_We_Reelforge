import json
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import UTC, datetime
from threading import Event
from types import SimpleNamespace
from typing import Any, NamedTuple, cast
from uuid import UUID, uuid4

import pytest

from adapters import adoptions, til_evaluations, uploads
from adapters.uploads import Source
from common.exceptions import ManualRequiredError, RetryableError
from ports.storyboards import EvaluationDispatch, StoredEvaluation, StoredStoryboard
from ports.tracing import TraceScope, bind_run_trace
from reelforge import storyboard_evaluator
from reelforge.contracts.documents import DocumentRef
from reelforge.evaluation.domain import StoryboardIdentity
from reelforge.evaluation.persona import IndependentInput, PersonaEvent, Request, Result
from reelforge.state import State
from reelforge.storyboard_evaluator import StoryboardEvaluator
from reelforge.storyboard_node import AdoptedTil, FoundBody
from reelforge.til_pipeline import ModelBinding
from storyboard import pilot


class Judge:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.scopes: list[tuple[str, str | None, int | None]] = []
        self.trace_ids: list[UUID | None] = []
        self.timeout = False
        self.answer: dict[str, Any] | str = {
            "areas": {"facts": 35, "flow": 25, "visual": 20, "persona": 10, "common": 0},
            "gates": dict.fromkeys(
                "Q1 Q2 Q3 Q4 Q5 speaker evidence template screen_match".split(), "YES"
            ),
            "evidence_points": 10,
            "fabricated_experience": False,
            "fact_reversal": False,
            "evidence": [],
            "findings": [],
        }

    def generate(self, prompt: str) -> str:
        self.calls.append(prompt)
        if self.timeout:
            raise TimeoutError("untrusted detail")
        return self.answer if isinstance(self.answer, str) else json.dumps(self.answer)

    def generate_traced(self, prompt: str, scope: TraceScope) -> str:
        self.scopes.append((scope.step, scope.target_id, scope.version))
        self.trace_ids.append(scope.external_trace_id)
        return self.generate(prompt)


class Ledger:
    def __init__(self, board: StoredStoryboard) -> None:
        self.board = board
        self.additional: dict[tuple[str, int], StoredStoryboard] = {}
        self.pending: set[str] = set()
        self.requests: list[tuple[IndependentInput, EvaluationDispatch]] = []
        self.saved: dict[str, StoredEvaluation] = {}

    def read(self, candidate_id: str, version: int) -> StoredStoryboard | None:
        if (candidate_id, version) == (self.board.candidate_id, self.board.version):
            return self.board
        return self.additional.get((candidate_id, version))

    def block(self, candidate_id: str, version: int) -> None:
        assert self.read(candidate_id, version)
        self.board = replace(self.board, release="BLOCK")

    def latest_evaluation(self, candidate_id: str, version: int) -> StoredEvaluation | None:
        for packet, _ in reversed(self.requests):
            if (packet.target.candidate_id, packet.target.version) == (candidate_id, version):
                return None if candidate_id in self.pending else self.saved.get(packet.request_id)
        return None

    def begin_evaluation(
        self, packet: IndependentInput, dispatch: EvaluationDispatch
    ) -> tuple[Request, StoredEvaluation | None]:
        for previous, configuration in reversed(self.requests):
            if previous.target != packet.target:
                continue
            if (
                configuration == dispatch
                and previous.request.input_sha256 == packet.request.input_sha256
            ):
                return previous.request, self.saved.get(previous.request_id)
            break
        self.requests.append((packet, dispatch))
        return packet.request, None

    def save_evaluation(self, result: Result) -> StoredEvaluation:
        event = result.report.event
        assert isinstance(event, PersonaEvent)
        target = event.target
        assert isinstance(target, StoryboardIdentity)
        assert any(target == p.target and event.request == p.request for p, _ in self.requests)
        saved = StoredEvaluation(
            event.evaluation_id,
            event.request.request_id,
            target.run_id,
            target.candidate_id,
            target.version,
            target.til_version,
            target.persona_version,
            target.template_version,
            target.rubric_version,
            target.selection_policy_version,
            event.evaluator,
            result.score.total,
            result.score.decision,
            dict(result.areas),
            result.evidence_points,
            dict(result.gates),
            result.fabricated_experience,
            result.fact_reversal,
            [asdict(finding) for finding in result.report.findings],
            [],
        )
        self.saved[saved.request_id] = saved
        return saved


class Case(NamedTuple):
    node: StoryboardEvaluator
    state: State
    judge: Judge
    ledger: Ledger


@pytest.fixture
def case() -> Case:
    ref = DocumentRef(document_id="TIL-DOC-001", version=1)
    til = AdoptedTil(
        ref,
        "a" * 64,
        "What survives deletion?",
        "The volume survives.",
        "Show the file.",
        (pilot.Source(ref=ref.fact(1), text="A retained volume keeps its data."),),
    )
    saved = saved_board(til, "ieum")
    ledger = Ledger(
        StoredStoryboard(
            "run-ieum", 1, saved["content_sha256"], "STORED", "drive-1", ref.key, "UNKNOWN"
        )
    )
    state = cast(
        State,
        {
            "run_id": "run",
            "normalized_ref": ref.key,
            "til_sha256": til.sha256,
            "til_adoption": "ADOPTED",
            "expected": ["run-ieum@1"],
            "candidates": {"run-ieum@1": "drive-1"},
        },
    )
    judge = Judge()
    node = StoryboardEvaluator(
        model=ModelBinding(judge, "judge", "openai", "storyboard-eval"),
        approved_destinations=frozenset({("openai", "storyboard-eval")}),
        load_til=lambda _: til,
        find_body=lambda _: FoundBody("drive-1", saved),
        author_for=lambda state, board: "writer",
        store=ledger,
        confirm_til_sharing=lambda _state, _til: True,
    )
    return Case(node, state, judge, ledger)


def saved_board(til: AdoptedTil, speaker: str) -> dict[str, Any]:
    storyboard = pilot.Storyboard(
        status="OK",
        hook_type="question",
        title=til.question,
        caption=til.answer,
        scenes=[
            pilot.TitleCardScene(
                narration=til.answer,
                subtitle="Retain the volume",
                screen="File remains",
                evidence_refs=[til.ref.fact(1)],
                visual_type="title_card",
                visual=pilot.EmptyVisual(),
            )
        ],
    )
    return pilot.to_saved(
        storyboard,
        candidate_id=f"run-{speaker}",
        version=1,
        speaker_id=speaker,
        persona_version=f"{speaker}@1",
    )


@pytest.mark.parametrize("linked", [False, True])
def test_evaluation_worker_uses_the_active_run_approval_scope(case: Case, linked: bool) -> None:
    trace_id = uuid4() if linked else None
    with bind_run_trace(trace_id, enabled=True):
        case.node(case.state)

    assert len(case.judge.calls) == 1
    assert case.judge.trace_ids == ([trace_id] if linked else [])


def test_restart_reuses_saved_evaluation_without_a_model_call(case: Case) -> None:
    node, state, judge, ledger = case
    initial = node(state)
    assert replace(node)(state) == initial
    assert len(judge.calls) == 1
    assert judge.scopes == [
        ("evaluate-storyboard", ledger.board.candidate_id, ledger.board.version)
    ]
    assert (
        initial["results"]["run-ieum@1"]["evaluation_id"]
        == next(iter(ledger.saved.values())).evaluation_id
    )


@pytest.mark.parametrize(
    ("decision", "verdict", "score"),
    [
        ("PASS", "SCORED", 90),
        ("REVISE", "SCORED", 70),
        ("EXCLUDE", "SCORED", 50),
        ("HOLD", "HOLD", None),
    ],
)
def test_callable_returns_graph_verdict_and_persists_the_assessment(
    case: Case,
    decision: str,
    verdict: str,
    score: int | None,
) -> None:
    node, state, judge, ledger = case
    answer = judge.answer
    assert isinstance(answer, dict)
    if decision == "REVISE":
        answer["areas"].update(visual=10, persona=0)
        answer["evidence"] = [{"ref": "board:s1.screen", "text": "File remains"}]
        answer["findings"] = [
            {
                "scene_id": "s1",
                "field": "screen",
                "error_type": "VISUAL_CAUSE",
                "severity": "high",
                "description": "The screen omits the cause.",
                "suggestion": "Show the retained volume.",
                "evidence_refs": ["board:s1.screen"],
            }
        ]
    elif decision == "EXCLUDE":
        answer["areas"].update(flow=15, visual=0, persona=0)
    elif decision == "HOLD":
        answer["gates"]["evidence"] = "UNKNOWN"

    row = node(state)["results"]["run-ieum@1"]
    record = next(iter(ledger.saved.values()))
    assert (row["verdict"], row["score"], row["evaluation_id"]) == (
        verdict,
        score,
        record.evaluation_id,
    )
    assert record.decision == decision and record.total == (90 if score is None else score)
    if decision == "REVISE":
        assert record.findings[0]["evidence_refs"] == ("board:s1.screen",)
    transmitted = json.loads(judge.calls[0].split("\n\n## 입력\n\n", 1)[1])
    assert set(transmitted) == {"context", "storyboard", "aliases"}
    assert {"answer", "comment", "revision", "author"}.isdisjoint(transmitted["context"])


@pytest.mark.parametrize(
    ("defect", "diagnostic"),
    [
        ("json", "JSON 형식"),
        ("citation", "evidence[].text"),
        ("schema", "gates 필드 형식"),
        ("extra", "$ 필드 형식"),
        ("source", "evidence[].ref/text"),
        ("timeout", "모델 호출"),
    ],
)
def test_retry_uses_the_same_pending_request_without_inventing_a_result(
    case: Case, defect: str, diagnostic: str
) -> None:
    node, state, judge, ledger = case
    answer = judge.answer
    assert isinstance(answer, dict)
    if defect == "json":
        judge.answer = "not JSON: untrusted detail"
    elif defect == "schema":
        judge.answer = answer | {"gates": {"untrusted detail": "invalid"}}
    elif defect == "extra":
        judge.answer = answer | {"untrusted detail": "invalid"}
    elif defect in ("citation", "source"):
        ref = "board:s1.screen" if defect == "citation" else "TIL-DOC-001@1#1"
        judge.answer = answer | {"evidence": [{"ref": ref, "text": "untrusted detail"}]}
    else:
        judge.timeout = True

    with pytest.raises(RetryableError) as raised:
        node(state)
    assert "untrusted detail" not in str(raised.value)
    assert diagnostic in str(raised.value)
    assert len(ledger.requests) == 1 and not ledger.saved
    pending = ledger.requests[0][0].request_id
    judge.answer, judge.timeout = answer, False
    row = replace(node)(state)["results"]["run-ieum@1"]
    assert list(ledger.saved) == [pending]
    assert row["evaluation_id"] == ledger.saved[pending].evaluation_id and len(judge.calls) == 2
    expected_scope = ("evaluate-storyboard", ledger.board.candidate_id, ledger.board.version)
    assert judge.scopes == [expected_scope, expected_scope]


@pytest.mark.parametrize(
    "denial", ["destination", "writer", "blocked", "file", "til-change", "redaction"]
)
def test_verification_denial_never_reaches_the_model(case: Case, denial: str) -> None:
    node, state, judge, ledger = case
    if denial == "destination":
        node = replace(node, approved_destinations=frozenset())
    elif denial == "writer":
        node = replace(node, author_for=lambda *_: "JUDGE")
    elif denial == "blocked":
        ledger.block("run-ieum", 1)
    elif denial == "file":
        state = state | {"candidates": {"run-ieum@1": "different-file"}}
    elif denial == "til-change":
        til = node.load_til(state)
        reads = iter((til, replace(til, sha256="f" * 64)))
        node = replace(node, load_til=lambda _: next(reads))
    else:
        til = replace(node.load_til(state), question="Contact test@example.test.")
        node = replace(node, load_til=lambda _: til)
    with pytest.raises(ManualRequiredError):
        node(state)
    assert not judge.calls and not judge.scopes and not ledger.saved


def test_reevaluation_key_changes_the_request_for_the_same_stored_file(case: Case) -> None:
    node, state, judge, ledger = case
    first = node(state)["results"]["run-ieum@1"]
    key = "run-ieum@1:H01:H01"
    reevaluation = state | {
        "expected": [key],
        "candidates": {"run-ieum@1": "drive-1", key: "drive-1"},
        "results": {"run-ieum@1": first},
    }
    row = node(reevaluation)["results"][key]
    assert (row["candidate_id"], row["revision"]) == (first["candidate_id"], first["revision"])
    assert row["evaluation_id"] != first["evaluation_id"]
    assert len(judge.calls) == len(ledger.requests) == 2
    expected_scope = ("evaluate-storyboard", ledger.board.candidate_id, ledger.board.version)
    assert judge.scopes == [expected_scope, expected_scope]


def test_revocation_during_the_final_body_read_stops_the_model_call(case: Case) -> None:
    node, state, judge, ledger = case
    reads = 0

    def revoke_after_read(row: StoredStoryboard) -> FoundBody | None:
        nonlocal reads
        reads += 1
        body = node.find_body(row)
        if reads == 2:
            ledger.block(row.candidate_id, row.version)
        return body

    with pytest.raises(ManualRequiredError):
        replace(node, find_body=revoke_after_read)(state)
    assert not judge.calls and not ledger.saved


def test_preexisting_graph_row_cannot_hide_a_pending_latest_request(case: Case) -> None:
    node, state, judge, ledger = case
    first = node(state)
    ledger.pending.add("run-ieum")

    with pytest.raises(ManualRequiredError):
        node(state | {"results": first["results"]})
    assert len(judge.calls) == 1


def test_reevaluation_counts_cannot_hide_a_changed_score(case: Case) -> None:
    node, state, judge, _ = case
    row = node(state)["results"]["run-ieum@1"]
    row["scored_evaluation_counts"] = {1: 2}
    row["score"] = 91
    with pytest.raises(ManualRequiredError):
        node(state | {"results": {"run-ieum@1": row}})
    assert len(judge.calls) == 1


def test_invalid_board_path_resumes_with_the_exact_scene_quote(case: Case) -> None:
    node, state, judge, ledger = case
    answer = judge.answer
    assert isinstance(answer, dict)
    citation = {"ref": "board:scenes[0].screen", "text": "File remains"}
    answer["evidence"] = [citation]
    with pytest.raises(RetryableError, match=r"evidence\[\].ref") as error:
        node(state)
    assert not ledger.saved
    assert "scenes[0]" not in str(error.value)
    assert "File remains" not in str(error.value)
    instructions = judge.calls[0].split("\n\n## 입력", 1)[0]
    assert "board:<scene_id>.<field>" in instructions
    assert "one-based" in instructions
    citation["ref"] = "board:s1.screen"
    result = node(state)
    assert result["results"]["run-ieum@1"]["verdict"] == "SCORED"
    assert len(ledger.requests) == len(ledger.saved) == 1


def test_duplicate_score_fields_are_a_retryable_reply_error(case: Case) -> None:
    node, state, judge, ledger = case
    judge.answer = json.dumps(judge.answer).replace('"facts": 35', '"facts": 10, "facts": 35')
    with pytest.raises(RetryableError):
        node(state)
    assert not ledger.saved


def test_legacy_evaluation_id_with_at_sign_remains_opaque(case: Case) -> None:
    node, state, _, _ = case
    key = "run-ieum@1#ev-run-ieum@2:H01"
    row = node(state | {"expected": [key], "candidates": {key: "drive-1"}})["results"][key]
    assert (row["candidate_id"], row["revision"]) == ("run-ieum", 1)


def with_two_candidates(case: Case) -> Case:
    node, state, judge, ledger = case
    til = node.load_til(state)
    body = saved_board(til, "doldori")
    ledger.additional[("run-doldori", 1)] = StoredStoryboard(
        "run-doldori", 1, body["content_sha256"], "STORED", "drive-2", til.ref.key, "UNKNOWN"
    )

    def find(row: StoredStoryboard) -> FoundBody | None:
        return (
            FoundBody("drive-2", body) if row.candidate_id == "run-doldori" else node.find_body(row)
        )

    return Case(
        replace(node, find_body=find),
        state
        | {
            "expected": ["run-ieum@1", "run-doldori@1"],
            "candidates": {"run-ieum@1": "drive-1", "run-doldori@1": "drive-2"},
        },
        judge,
        ledger,
    )


def test_failed_candidate_does_not_stop_another_candidates_evaluation(case: Case) -> None:
    node, state, judge, ledger = with_two_candidates(case)
    other_called = Event()

    class PartialJudge:
        def generate(self, prompt: str) -> str:
            candidate = json.loads(prompt.split("\n\n## 입력\n\n", 1)[1])["storyboard"][
                "candidate_id"
            ]
            if candidate == "run-ieum":
                other_called.wait(3)
                raise TimeoutError()
            other_called.set()
            return judge.generate(prompt)

    with pytest.raises(RetryableError):
        replace(node, model=replace(node.model, llm=PartialJudge()))(state)
    assert ledger.latest_evaluation("run-ieum", 1) is None
    assert ledger.latest_evaluation("run-doldori", 1) is not None


def test_batch_does_not_return_a_result_replaced_while_another_candidate_finishes(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    node, state, judge, ledger = with_two_candidates(case)
    first_checked = Event()
    lookup = ledger.latest_evaluation

    def latest(candidate_id: str, version: int) -> StoredEvaluation | None:
        stored = lookup(candidate_id, version)
        if candidate_id == "run-ieum" and stored is not None:
            first_checked.set()
        return stored

    class ChangedLatestJudge:
        def generate(self, prompt: str) -> str:
            candidate = json.loads(prompt.split("\n\n## 입력\n\n", 1)[1])["storyboard"][
                "candidate_id"
            ]
            if candidate == "run-doldori":
                assert first_checked.wait(5)
                ledger.pending.add("run-ieum")
            return judge.generate(prompt)

    monkeypatch.setattr(ledger, "latest_evaluation", latest)
    with pytest.raises(ManualRequiredError):
        replace(node, model=replace(node.model, llm=ChangedLatestJudge()))(state)
    assert len(ledger.saved) == 2


@pytest.mark.parametrize(
    "invalid", ["\0", "\ud800", "\udc00"], ids=["nul", "high-surrogate", "low-surrogate"]
)
def test_unstorable_finding_can_be_retried_without_saving(case: Case, invalid: str) -> None:
    node, state, judge, ledger = case
    answer = judge.answer
    assert isinstance(answer, dict)
    answer["areas"].update(visual=10, persona=0)
    answer["evidence"] = [{"ref": "board:s1.screen", "text": "File remains"}]
    finding = {
        "scene_id": "s1",
        "field": "screen",
        "error_type": "VISUAL_CAUSE",
        "severity": "high",
        "description": "The screen omits the cause.",
        "suggestion": f"Show the retained volume.{invalid}",
        "evidence_refs": ["board:s1.screen"],
    }
    answer["findings"] = [finding]

    with pytest.raises(RetryableError):
        node(state)
    assert len(ledger.requests) == 1 and not ledger.saved
    pending = ledger.requests[0][0].request_id

    finding["suggestion"] = "Show the retained volume. 📦"
    node(state)
    assert len(ledger.requests) == 1 and list(ledger.saved) == [pending]
    assert ledger.saved[pending].findings[0]["suggestion"] == finding["suggestion"]


def test_last_til_read_cannot_hide_a_sharing_revocation(case: Case) -> None:
    node, state, judge, ledger = case
    reads = 0
    sharing_allowed = True
    check_calls: list[int] = []

    def load_til(current: State) -> AdoptedTil:
        nonlocal reads, sharing_allowed
        til = node.load_til(current)
        reads += 1
        if reads == 2:
            sharing_allowed = False
        return til

    def confirm_sharing(_state: State, _til: AdoptedTil) -> bool:
        check_calls.append(reads)
        return sharing_allowed

    with pytest.raises(ManualRequiredError):
        replace(node, load_til=load_til, confirm_til_sharing=confirm_sharing)(state)
    assert check_calls == [2]
    assert not judge.calls and not ledger.saved


def test_current_sharing_rechecks_the_original_revision_and_adoption(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    node, state, _, _ = case
    til = node.load_til(state)
    state = state | {
        "topic_id": "topic",
        "til_evaluation_id": "eval-1",
        "source_refs": ["upload/S01@r1"],
    }
    original = Source(
        "upload",
        "S01",
        "r1",
        "upload-1",
        1,
        "b" * 64,
        "SAVED",
        "drive-source",
        "ALLOWED",
        datetime.now(UTC),
        "writer",
        "writer",
        "topic",
    )
    adoption = SimpleNamespace(
        run_id=state["run_id"],
        sha256=til.sha256,
        evaluation_id="eval-1",
        decision="APPROVED",
        sources=[original],
    )
    evaluation = SimpleNamespace(
        run_id=state["run_id"],
        sha256=til.sha256,
        evaluation_id="eval-1",
        decision="READY",
        release="CLEAR",
    )
    monkeypatch.setattr(storyboard_evaluator, "connect", nullcontext)
    monkeypatch.setattr(adoptions, "latest", lambda *_: adoption)
    monkeypatch.setattr(til_evaluations, "latest", lambda *_: evaluation)
    monkeypatch.setattr(uploads, "find", lambda *_: original)
    monkeypatch.setattr(uploads, "latest_for_source", lambda _: original)

    assert storyboard_evaluator.confirm_current_til_sharing(state, til)
    monkeypatch.setattr(
        uploads,
        "latest_for_source",
        lambda _: replace(original, revision="r2"),
    )
    with pytest.raises(ManualRequiredError):
        storyboard_evaluator.confirm_current_til_sharing(state, til)
    monkeypatch.setattr(uploads, "latest_for_source", lambda _: original)
    adoption.decision = "REJECTED"
    assert not storyboard_evaluator.confirm_current_til_sharing(state, til)
