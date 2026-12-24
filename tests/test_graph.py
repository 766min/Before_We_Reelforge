"""노드는 모두 가짜 값을 돌려준다. 외부 서비스는 부르지 않는다."""

from collections.abc import Callable
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from common.exceptions import ManualRequiredError, RetryableError
from reelforge.graph import NODES, Node, Update, build_graph, run_status
from reelforge.state import Result, State, merge_results

type Score = int | str | None


def result(key: str, value: int | str) -> Result:
    """숫자는 점수, 글자는 HOLD 같은 판정이다."""
    row: dict[str, Any] = {"candidate_id": key, "revision": 1, "evaluation_id": f"ev-{key}"}
    if isinstance(value, int):
        return {**row, "score": value, "verdict": "SCORED"}  # type: ignore[typeddict-item]
    return {**row, "score": None, "verdict": value}  # type: ignore[typeddict-item]


class Run:
    """가짜 노드로 만든 실행 하나. calls에 노드가 돈 순서가 남는다."""

    def __init__(
        self,
        general: tuple[Score, Score, Score] = (80, 79, 62),
        master: Score = 80,
        *,
        failed_gates: tuple[str, ...] = (),
        can_produce: Callable[[State], bool] = lambda s: True,
        **nodes: Node,
    ) -> None:
        self.calls: list[str] = []
        scores = {**dict(zip(("a", "b", "c"), general, strict=True)), "m": master}

        def evaluate(s: State) -> Update:
            found = {key: scores[key] for key in s["expected"]}
            return {"results": {k: result(k, v) for k, v in found.items() if v is not None}}

        fixed: dict[str, Update] = {
            "A01": {"intake": "NEW"},
            "P01": {"draft_ref": "draft"},
            "P02": {"til_status": "READY", "normalized_ref": "TIL-DOC-001@1"},
            "P04": {"phase": "GENERAL", "expected": ["a", "b", "c"]},
            "P05": {"phase": "MASTER", "expected": ["m"]},
            "M01": {"audio_refs": ["audio"]},
            "M02": {"visual_refs": ["visual"]},
            "M03": {
                "video_id": "video",
                "video_version": 1,
                "preview_ref": "preview",
                "preview_sha256": "0" * 64,
                "qc": True,
                "caption": "문구",
                "channel_id": "channel",
                "publish_at": "2026-12-25T09:00:00+09:00",
            },
            "S01": {"drive_id": "drive"},
            "S02": {"notion_id": "notion"},
            "B01": {"buffer_post_id": "post"},
            "V01": {"publication": "PUBLISHED", "permalink": "https://example.com/p"},
            "F01": {},
            "X01": {},
            "C01": {},
        }

        def fake(name: str) -> Node:
            node = nodes.get(name) or (evaluate if name == "E01" else lambda s: fixed[name])

            def run(s: State) -> Update:
                self.calls.append(name)
                return node(s)

            return run

        self.app = build_graph(
            {name: fake(name) for name in NODES},
            final_pass=lambda s, key, row: key not in failed_gates,
            can_produce=can_produce,
            checkpointer=InMemorySaver(),
        )
        self.config: Any = {"configurable": {"thread_id": "run-1"}}

    def start(self) -> "Run":
        first: State = {
            "run_id": "run-1",
            "dedup_key": "run-1",
            "config_rev": "1",
            "topic_id": "topic",
            "source_refs": ["source"],
        }
        self.app.invoke(first, self.config)
        return self

    def resume(self, answer: object) -> None:
        self.app.invoke(Command(resume=answer), self.config)

    def answer(self, **values: object) -> dict[str, object]:
        """지금 기다리는 요청에 맞는 답을 만든다."""
        return {"request_id": self.waiting["request_id"], "reviewer": "u1", **values}

    def approve(self) -> None:
        self.resume(self.answer(decision="APPROVE"))

    @property
    def waiting(self) -> dict[str, Any]:
        (request,) = self.app.get_state(self.config).interrupts
        value: dict[str, Any] = request.value
        return value

    @property
    def state(self) -> dict[str, Any]:
        return self.app.get_state(self.config).values

    @property
    def status(self) -> str:
        return run_status(self.app.get_state(self.config))


def finish(run: Run) -> None:
    """영상 확인에서 멈췄는지 보고 승인해 끝까지 돌린다."""
    assert run.waiting["stage"] == "H02"
    assert "S01" not in run.calls and "B01" not in run.calls
    run.approve()
    assert run.calls[-5:] == ["S01", "S02", "B01", "V01", "F01"]
    assert run.status == "PUBLISHED"


def test_one_pass_is_selected_automatically() -> None:
    run = Run((80, 79, 62)).start()
    assert (run.state["selected_id"], run.state["selection_reason"]) == ("a", "AUTO")
    finish(run)
    assert "P05" not in run.calls


def test_two_passes_wait_for_a_person() -> None:
    run = Run((80, 80, 79)).start()
    assert run.status == "WAITING"
    assert run.waiting["stage"] == "H01"
    assert run.waiting["choices"] == ["a", "b"]
    assert "M01" not in run.calls
    run.resume(run.answer(selected_id="b", role="USER"))
    assert (run.state["selected_id"], run.state["selection_reason"]) == ("b", "HUMAN")
    assert (run.state["selected_by"], run.state["selector_role"]) == ("u1", "USER")
    finish(run)
    assert run.calls.count("P04") == 1


def test_no_pass_makes_a_master() -> None:
    run = Run((79, 75, 60), master=80).start()
    assert (run.state["selected_id"], run.state["selection_reason"]) == ("m", "AUTO")
    finish(run)
    assert run.calls.count("P05") == 1


def test_failed_master_needs_an_admin_and_is_not_produced() -> None:
    run = Run((79, 75, 60), master=79).start()
    assert run.waiting["admin_only"] is True
    run.resume(run.answer(selected_id="m", role="USER", reason="이유"))
    assert "권한" in run.waiting["error"]
    run.resume(run.answer(selected_id="m", role="ADMIN"))
    assert "이유" in run.waiting["error"]
    run.resume(run.answer(selected_id="m", role="ADMIN", reason="이유"))
    assert (run.state["selection_reason"], run.state["override_reason"]) == ("ADMIN", "이유")
    assert run.state["production"] == "BLOCK"
    assert run.status == "STOPPED"
    assert run.calls.count("P05") == 1 and "M01" not in run.calls


@pytest.mark.parametrize(
    ("general", "action"),
    [
        (("VERIFY_TIL", 80, 90), "VERIFY_TIL"),  # S08
        (("VERIFY_TIL", None, "ERROR"), "VERIFY_TIL"),
        (("HOLD", "HOLD", "HOLD"), "CHECK_INPUT"),  # S07
    ],
)
def test_stops_to_check_the_source(general: tuple[Score, Score, Score], action: str) -> None:
    run = Run(general).start()
    assert run.state["next_action"] == action
    assert run.status == "STOPPED"
    assert run.calls[-1] == "E01"


def test_some_hold_and_one_pass_is_selected() -> None:  # S09
    assert Run(("HOLD", 80, 59)).start().state["selected_id"] == "b"


def test_some_hold_and_rest_failed_makes_a_master() -> None:  # S06
    assert "P05" in Run(("HOLD", 79, 55)).start().calls


def test_master_on_hold_is_not_a_failure() -> None:
    run = Run((79, 75, 60), master="HOLD").start()
    assert run.state["next_action"] == "CHECK_INPUT"
    assert run.status == "STOPPED"


@pytest.mark.parametrize("missing", [None, "ERROR"])  # S05, S10
def test_unfinished_evaluation_is_not_a_failure(missing: Score) -> None:
    run = Run((79, 75, missing))
    with pytest.raises(ManualRequiredError):
        run.start()
    assert run.status == "FAILED"
    assert "P05" not in run.calls


def test_continues_after_the_missing_evaluation_is_filled() -> None:
    run = Run((79, 75, None))
    with pytest.raises(ManualRequiredError):
        run.start()
    run.app.update_state(run.config, {"results": {"c": result("c", 81)}}, as_node="E01")
    run.app.invoke(None, run.config)
    assert run.state["selected_id"] == "c"
    assert run.calls.count("P04") == 1
    finish(run)


@pytest.mark.parametrize("score", [101, -1, True])
def test_invalid_score_stops(score: int) -> None:
    with pytest.raises(ManualRequiredError):
        Run((score, 79, 62)).start()


def test_high_score_with_a_failed_gate_does_not_pass() -> None:
    assert "P05" in Run((80, 79, 62), failed_gates=("a",)).start().calls


def test_handoff_check_can_block_production() -> None:  # H12
    run = Run(can_produce=lambda s: False).start()
    assert run.state["production"] == "BLOCK"
    assert "M01" not in run.calls


def test_wrong_selection_is_asked_again() -> None:
    run = Run((80, 80, 79)).start()
    good = run.answer(selected_id="a", role="USER")
    for bad in (
        "a",
        {**good, "request_id": "other"},
        {**good, "reviewer": " "},
        {**good, "role": "GUEST"},
        {**good, "selected_id": "c"},
    ):
        run.resume(bad)
        assert run.waiting["stage"] == "H01" and run.waiting["error"]
        assert "selected_id" not in run.state
    run.resume(good)
    # 같은 선택이 두 번 와도 영상 승인으로 쓰이거나 제작이 다시 시작되지 않는다
    run.resume(good)
    assert run.waiting["stage"] == "H02"
    assert run.calls.count("M01") == 1


def test_wrong_approval_is_asked_again() -> None:
    run = Run().start()
    good = run.answer(decision="APPROVE")
    for bad in (
        True,
        {**good, "request_id": "f" * 64},
        {**good, "decision": "OK"},
        {**good, "decision": "REJECT"},
    ):
        run.resume(bad)
        assert run.waiting["stage"] == "H02" and run.waiting["error"]
    assert "S01" not in run.calls
    run.resume(good)
    # 끝난 뒤 승인이 다시 와도 또 예약하지 않는다
    run.resume(good)
    assert run.calls.count("B01") == 1


def test_rejected_video_is_not_scheduled() -> None:
    run = Run().start()
    run.resume(run.answer(decision="REJECT", reason="자막 오류"))
    assert (run.state["reject_reason"], run.state["approval_digest"]) == ("자막 오류", "")
    assert run.status == "STOPPED"
    assert run.calls[-1] == "M03"


def test_failed_qc_cannot_be_approved() -> None:
    video = {"video_id": "v", "video_version": 1, "preview_ref": "p", "preview_sha256": "0" * 64}
    post = {"caption": "문구", "channel_id": "c", "publish_at": "t"}
    run = Run(M03=lambda s: {**video, **post, "qc": False}).start()
    run.approve()
    assert "품질" in run.waiting["error"]
    assert "S01" not in run.calls


def test_change_after_approval_needs_a_new_approval() -> None:
    run = Run(S02=lambda s: {"notion_id": "notion", "caption": "바뀐 문구"}).start()
    old = run.answer(decision="APPROVE")
    run.resume(old)
    assert run.waiting["caption"] == "바뀐 문구"
    run.resume(old)
    assert "B01" not in run.calls
    run.approve()
    assert run.calls.count("B01") == 1
    assert run.status == "PUBLISHED"


def test_waits_until_published() -> None:
    answers = iter(["PENDING", "PENDING", "PUBLISHED"])
    run = Run(V01=lambda s: {"publication": next(answers), "next_check_at": "later"}).start()
    run.approve()
    assert run.waiting == {"stage": "V01", "next_check_at": "later"}
    run.resume("check")
    assert run.status == "WAITING"
    run.resume("check")
    assert run.status == "PUBLISHED"
    assert run.calls.count("V01") == 3 and run.calls.count("B01") == 1


@pytest.mark.parametrize("publication", ["UNKNOWN", "FAILED"])
def test_unclear_publication_goes_to_a_person(publication: str) -> None:
    run = Run(V01=lambda s: {"publication": publication}).start()
    run.approve()
    assert run.calls[-1] == "X01"
    assert run.status == "MANUAL"


def test_unclear_booking_is_not_booked_again() -> None:
    run = Run(B01=lambda s: {"publication": "UNKNOWN"}).start()
    run.approve()
    assert run.calls[-2:] == ["B01", "X01"]
    assert run.status == "MANUAL"


def test_cleans_up_only_when_verified() -> None:
    run = Run(
        V01=lambda s: {"publication": "FAILED"}, X01=lambda s: {"cleanup_verified": True}
    ).start()
    run.approve()
    assert run.calls[-1] == "C01"
    assert run.status == "STOPPED"


def test_resumes_from_the_failed_step() -> None:
    tries = iter([RetryableError("일시 오류"), None])

    def book(s: State) -> Update:
        if error := next(tries):
            raise error
        return {"buffer_post_id": "post"}

    run = Run(B01=book).start()
    with pytest.raises(RetryableError):
        run.approve()
    assert run.status == "FAILED"
    run.app.invoke(None, run.config)
    assert run.status == "PUBLISHED"
    assert run.calls.count("S01") == 1


@pytest.mark.parametrize(
    ("name", "update"),
    [
        ("A01", {"intake": "SKIP"}),
        ("P02", {"til_status": "HOLD"}),
        ("P02", {"til_status": "READY"}),  # 채택본 참조가 없다
    ],
)
def test_ends_without_usable_input(name: str, update: Update) -> None:
    nodes: Any = {name: lambda s: update}
    run = Run(**nodes).start()
    assert run.calls[-1] == name
    assert run.status == "STOPPED"


def test_same_result_twice_is_fine_but_a_different_one_stops() -> None:
    first = {"a": result("a", 80)}
    assert merge_results(first, first) == first
    with pytest.raises(ManualRequiredError):
        merge_results(first, {"a": result("a", 79)})


def test_missing_node_is_reported() -> None:
    with pytest.raises(ValueError, match="A01"):
        build_graph(
            {name: lambda s: {} for name in NODES if name != "A01"},
            final_pass=lambda s, key, row: True,
            can_produce=lambda s: True,
            checkpointer=InMemorySaver(),
        )
