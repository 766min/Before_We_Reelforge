"""노드는 모두 가짜 값을 돌려준다. 외부 서비스는 부르지 않는다."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any, Literal

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphRecursionError
from langgraph.types import Command

from common.exceptions import ManualRequiredError, RetryableError
from reelforge.evaluation.scoring import Decision
from reelforge.graph import NODES, Node, Update, aggregate, build_graph, run_status
from reelforge.state import AdoptionCheck, AdoptionTarget, Result, State, merge_results

VIDEO: Update = {
    "video_id": "video",
    "video_version": 1,
    "preview_ref": "preview",
    "preview_sha256": "0" * 64,
    "qc": True,
    "caption": "문구",
    "channel_id": "channel",
    "publish_at": "2099-12-25T09:00:00+09:00",
}

TIL_SHA256 = "a" * 64
BASIS = "0" * 64

type Score = int | str | None
type Scores = Score | tuple[Score, ...]


def result(key: str, value: int | str) -> Result:
    """숫자는 점수, 글자는 HOLD 같은 판정이다. 키는 후보@버전이다."""
    name, _, version = key.partition(":")[0].partition("@")
    row: dict[str, Any] = {"candidate_id": name, "revision": int(version or 1)}
    row["evaluation_id"] = f"ev-{key}"
    if isinstance(value, int):
        return {**row, "score": value, "verdict": "SCORED"}  # type: ignore[typeddict-item]
    return {**row, "score": None, "verdict": value}  # type: ignore[typeddict-item]


def new_version(row: Result) -> str:
    return f"{row['candidate_id']}@{row['revision'] + 1}"


def checked(
    verdict: Literal["ADOPTED", "ASK", "BLOCK"],
    reason: str = "",
    *,
    evaluation_id: str = "til-ev-1",
    sha256: str = TIL_SHA256,
    basis_sha256: str = BASIS,
) -> AdoptionCheck:
    return {
        "result": verdict,
        "evaluation_id": evaluation_id,
        "sha256": sha256,
        "basis_sha256": basis_sha256,
        "basis": None,
        "reason": reason,
    }


class Run:
    """가짜 노드로 만든 실행 하나. calls에 노드가 돈 순서가 남는다.

    점수를 여러 개 주면 버전 1부터 차례로 쓰고, 모자라면 마지막 점수를 다시 쓴다.
    refilled는 자료를 채운 뒤 같은 버전을 다시 평가할 때마다 차례로 쓴다.
    """

    def __init__(
        self,
        general: tuple[Scores, Scores, Scores] = (80, 59, 58),
        master: Scores = 80,
        *,
        refilled: tuple[int | str, ...] = (),
        failed_gates: tuple[str, ...] = (),
        can_override: Callable[[State, str], bool] = lambda s, key: True,
        can_produce: Callable[[State], bool] = lambda s: True,
        reevaluated: Callable[[State], dict[str, Result]] = lambda s: {},
        check_adoption: Callable[[State], AdoptionCheck] = lambda s: checked("ADOPTED"),
        save_adoption: Callable[[AdoptionTarget], None] = lambda target: None,
        saver: InMemorySaver | None = None,
        **nodes: Node,
    ) -> None:
        self.calls: list[str] = []
        self.evaluated: list[str] = []
        refills = iter(refilled)
        scores = {**dict(zip(("a", "b", "c"), general, strict=True)), "m": master}

        def write(first: Update) -> Node:
            def run(s: State) -> Update:
                revise = s.get("to_revise", [])
                if not revise:
                    return first
                rows = s["results"]
                return {
                    "expected": [new_version(rows[k]) if k in revise else k for k in s["expected"]]
                }

            return run

        def evaluate(s: State) -> Update:
            found = {}
            for key in s["expected"]:
                if key in s.get("results", {}):
                    continue
                self.evaluated.append(key)
                if ":" in key:
                    found[key] = result(key, next(refills))
                    continue
                name, _, version = key.partition("@")
                values = scores[name]
                values = values if isinstance(values, tuple) else (values,)
                value = values[min(int(version), len(values)) - 1]
                if value is not None:
                    found[key] = result(key, value)
            return {"results": found}

        def judge(s: State, key: str, row: Result) -> Decision:
            score = row["score"] or 0
            if score < 60:
                return "EXCLUDE"
            return "REVISE" if score < 80 or key in failed_gates else "PASS"

        fixed: dict[str, Update] = {
            "A01": {"intake": "NEW"},
            "P01": {"draft_ref": "draft"},
            "P02": {
                "til_status": "READY",
                "normalized_ref": "TIL-DOC-001@1",
                "til_sha256": TIL_SHA256,
            },
            "M01": {"audio_refs": ["audio"]},
            "M02": {"visual_refs": ["visual"]},
            "S01": {"drive_file_id": "drive"},
            "S02": {"notion_id": "notion"},
            "B01": {"buffer_post_id": "post"},
            "V01": {"publication": "PUBLISHED", "permalink": "https://example.com/p"},
            "F01": {},
            "X01": {},
            "C01": {},
        }

        def render(s: State) -> Update:
            version = s.get("video_version", 0) + 1
            return {**VIDEO, "video_version": version, "preview_sha256": f"{version:064x}"}

        own: dict[str, Node] = {
            "P04": write({"phase": "GENERAL", "expected": ["a@1", "b@1", "c@1"]}),
            "P05": write({"phase": "MASTER", "expected": ["m@1"]}),
            "E01": evaluate,
            "M03": render,
        }

        def fake(name: str) -> Node:
            node = nodes.get(name) or own.get(name) or (lambda s: fixed[name])

            def run(s: State) -> Update:
                self.calls.append(name)
                return node(s)

            return run

        self.saver = saver or InMemorySaver()
        self.app = build_graph(
            {name: fake(name) for name in NODES},
            judge=judge,
            can_override=can_override,
            can_produce=can_produce,
            reevaluated=reevaluated,
            check_adoption=check_adoption,
            save_adoption=save_adoption,
            checkpointer=self.saver,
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
        """지금 기다리는 요청에 맞는 관리자의 답을 만든다."""
        base = {"request_id": self.waiting["request_id"], "reviewer_id": "u1", "role": "ADMIN"}
        return {**base, **values}

    def approve(self) -> None:
        self.resume(self.answer(decision="approve", role="USER"))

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
    run = Run((80, 59, 58)).start()
    assert (run.state["selected_id"], run.state["basis"]) == ("a@1", "SINGLE_PASS")
    finish(run)
    assert "P05" not in run.calls


@pytest.mark.parametrize(("general", "best"), [((95, 84, 59), "a@1"), ((80, 84, 95), "c@1")])
def test_highest_score_is_selected_automatically(
    general: tuple[Score, Score, Score], best: str
) -> None:
    run = Run(general).start()
    assert (run.state["selected_id"], run.state["basis"]) == (best, "TOP_SCORE")
    assert (run.state["selected_by"], run.state["role"]) == (None, None)
    finish(run)
    assert "P05" not in run.calls


def test_high_score_that_did_not_pass_is_not_selected() -> None:
    run = Run((95, 84, 81), failed_gates=("a@1", "a@2")).start()
    assert (run.state["selected_id"], run.state["basis"]) == ("b@1", "TOP_SCORE")
    assert run.state["eligible_ids"] == ["b@1", "c@1"]


def test_tied_top_scores_wait_for_an_admin() -> None:
    run = Run((80, 80, 59)).start()
    assert run.status == "PENDING_SELECT"
    assert run.waiting["choices"] == ["a@1", "b@1"]
    assert "M01" not in run.calls
    run.resume(run.answer(decision="select", selected_id="b@1"))
    assert (run.state["selected_id"], run.state["basis"]) == ("b@1", "HUMAN_CHOICE")
    assert (run.state["selected_by"], run.state["role"]) == ("u1", "ADMIN")
    finish(run)
    assert run.calls.count("P04") == 1


def test_only_the_tied_top_scores_can_be_chosen() -> None:
    run = Run((95, 95, 84)).start()
    assert run.waiting["choices"] == ["a@1", "b@1"]
    run.resume(run.answer(decision="select", selected_id="c@1"))
    assert "고를 수 없는" in run.waiting["error"]
    run.resume(run.answer(decision="select", selected_id="b@1"))
    assert (run.state["selected_id"], run.state["production"]) == ("b@1", "PRODUCE")


def test_no_pass_makes_a_master() -> None:
    run = Run((59, 55, 40), master=80).start()
    assert (run.state["selected_id"], run.state["basis"]) == ("m@1", "SINGLE_PASS")
    finish(run)
    assert run.calls.count("P05") == 1


def test_waits_for_the_revision_even_if_another_passed() -> None:  # S05
    run = Run((82, (70, 85), 55)).start()
    assert run.evaluated == ["a@1", "b@1", "c@1", "b@2"]
    assert (run.state["selected_id"], run.state["basis"]) == ("b@2", "TOP_SCORE")


def test_each_candidate_is_revised_once() -> None:  # S04
    run = Run((79, (65, 58), 59), master=80).start()
    assert run.evaluated == ["a@1", "b@1", "c@1", "a@2", "b@2", "m@1"]
    assert run.state["selected_id"] == "m@1"


def test_high_score_with_a_failed_gate_is_revised() -> None:
    run = Run((95, 59, 58), failed_gates=("a@1",)).start()
    assert run.state["selected_id"] == "a@2"


@pytest.mark.parametrize(
    ("scores", "written"),
    [((75, 79, 80), 3), ((75, 80), 2), (80, 1)],  # W4, W1
)
def test_master_is_revised_until_it_passes(scores: Scores, written: int) -> None:
    run = Run((59, 55, 40), master=scores).start()
    assert run.state["selected_id"] == f"m@{written}"
    assert run.state["master_revision_count"] == written


def test_master_stops_after_three_tries() -> None:  # W5, W6
    run = Run((59, 55, 40), master=(75, 79, 79, 85)).start()
    assert run.waiting["override"] is True
    assert run.calls.count("P05") == 3


def test_master_below_60_goes_to_an_admin_at_once() -> None:  # W11
    run = Run((59, 55, 40), master=(55, 85)).start()
    assert run.waiting["override"] is True
    assert run.calls.count("P05") == 1


def test_admin_choice_is_recorded_but_not_produced() -> None:
    run = Run((59, 55, 40), master=79).start()
    good = run.answer(decision="select", selected_id="m@3", role="ADMIN", feedback="이유")
    run.resume({**good, "role": "USER"})
    assert "권한" in run.waiting["error"]
    run.resume({**good, "feedback": ""})
    assert "이유" in run.waiting["error"]
    run.resume({**good, "decision": "regenerate"})
    assert "가능한 답" in run.waiting["error"]
    run.resume(good)
    assert (run.state["basis"], run.state["override_reason"]) == ("ADMIN_OVERRIDE", "이유")
    assert run.state["production"] == "BLOCK"
    assert run.status == "HELD"
    assert "M01" not in run.calls


def test_admin_cannot_choose_a_wrong_or_restricted_storyboard() -> None:
    run = Run((59, 55, 40), master=79, can_override=lambda s, key: False).start()
    assert run.waiting["choices"] == []
    run.resume(run.answer(decision="select", selected_id="m@3", role="ADMIN", feedback="이유"))
    assert "고를 수 없는" in run.waiting["error"]
    run.resume(run.answer(decision="discard", role="ADMIN", feedback="사실 오류"))
    assert run.status == "DISCARDED"


def test_admin_override_rechecks_candidate_after_waiting() -> None:
    allowed = True
    run = Run(
        (59, 55, 40),
        master=55,
        can_override=lambda s, key: allowed,
        can_produce=lambda s: False,
    ).start()
    assert run.waiting["choices"] == ["m@1"]
    allowed = False
    run.resume(run.answer(decision="select", selected_id="m@1", feedback="이유"))
    assert "고를 수 없는" in run.waiting["error"]
    assert not run.state.get("selected_id")
    assert "M01" not in run.calls


def test_unknown_release_can_be_selected_but_cannot_be_produced() -> None:
    release = "UNKNOWN"
    run = Run(
        (59, 55, 40),
        master=55,
        can_override=lambda s, key: release in ("CLEAR", "UNKNOWN"),
        can_produce=lambda s: release == "CLEAR",
    ).start()
    assert run.state["override_ids"] == ["m@1"]
    assert run.waiting["choices"] == ["m@1"]
    run.resume(run.answer(decision="select", selected_id="m@1", feedback="점수 미달 확인"))
    assert (run.state["basis"], run.state["production"]) == ("ADMIN_OVERRIDE", "BLOCK")
    assert run.status == "HELD"
    assert "M01" not in run.calls

    blocked = Run(
        (59, 55, 40),
        master=55,
        can_override=lambda s, key: False,
    ).start()
    assert blocked.state["override_ids"] == []
    assert blocked.waiting["choices"] == []


def test_new_evaluation_while_admin_waits_is_reaggregated_without_accepting_answer() -> None:
    pending = True

    def new_evaluation(s: State) -> dict[str, Result]:
        nonlocal pending
        if not pending or s.get("next_action") != "HUMAN_REVIEW_REQUIRED":
            return {}
        pending = False
        return {"m@1:new": result("m@1:new", 85)}

    run = Run((59, 55, 40), master=55, reevaluated=new_evaluation).start()
    run.resume(run.answer(decision="select", selected_id="m@1", feedback="옛 평가"))
    assert run.state["selected_id"] == "m@1:new"
    assert run.state["basis"] == "SINGLE_PASS"
    assert run.state["decision"] == "reaggregate"
    assert run.state["answers"] == []
    assert run.state.get("closed_selections", []) == []


def test_admin_discard_does_not_reaggregate_while_waiting() -> None:
    def unexpected_reevaluation(s: State) -> dict[str, Result]:
        if s.get("next_action") != "HUMAN_REVIEW_REQUIRED":
            return {}
        raise AssertionError("discard must not read new evaluations")

    run = Run((59, 55, 40), master=55, reevaluated=unexpected_reevaluation).start()
    run.resume(run.answer(decision="discard", feedback="폐기"))
    assert run.status == "DISCARDED"
    assert run.state["answers"][-1]["decision"] == "discard"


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
    assert run.status == "HELD"
    assert run.calls[-1] == "E01"


def test_some_hold_and_one_pass_is_selected() -> None:  # S09
    assert Run(("HOLD", 80, 59)).start().state["selected_id"] == "b@1"


def test_some_hold_and_rest_failed_makes_a_master() -> None:  # S06
    run = Run(("HOLD", (79, 75), 55)).start()
    assert run.evaluated == ["a@1", "b@1", "c@1", "b@2", "m@1"]


def test_master_on_hold_continues_after_the_source_is_checked() -> None:  # M11
    run = Run((59, 55, 40), master=(75, 79, "HOLD", 80)).start()
    assert run.state["next_action"] == "CHECK_INPUT"
    assert run.status == "HELD"
    run.app.update_state(run.config, {"expected": ["m@4"]}, as_node="P05")
    run.app.invoke(None, run.config)
    # 보류는 기록에 남지만 쓴 횟수에는 들어가지 않는다
    assert run.state["results"]["m@3"]["verdict"] == "HOLD"
    assert run.state["master_revision_count"] == 3
    assert run.state["selected_id"] == "m@4"
    finish(run)


@pytest.mark.parametrize("missing", [None, "ERROR"])  # S10
def test_unfinished_evaluation_is_not_a_failure(missing: Score) -> None:
    run = Run((59, 55, missing))
    with pytest.raises(ManualRequiredError):
        run.start()
    assert run.status == "MANUAL_REQUIRED"
    assert "P05" not in run.calls


def test_continues_after_the_missing_evaluation_is_filled() -> None:
    run = Run((59, 55, None))
    with pytest.raises(ManualRequiredError):
        run.start()
    run.app.update_state(run.config, {"results": {"c@1": result("c@1", 81)}}, as_node="E01")
    run.app.invoke(None, run.config)
    assert run.state["selected_id"] == "c@1"
    assert run.calls.count("P04") == 1
    finish(run)


@pytest.mark.parametrize("score", [101, -1, True])
def test_invalid_score_stops(score: int) -> None:
    with pytest.raises(ManualRequiredError):
        Run((score, 59, 58)).start()


def test_pass_below_80_stops() -> None:  # H11
    state: Any = {"phase": "MASTER", "expected": ["m@1"], "results": {"m@1": result("m@1", 79)}}
    with pytest.raises(ManualRequiredError, match="판정"):
        aggregate(state, lambda s, key, row: "PASS", lambda s, key: True)


def test_revision_without_a_new_version_stops() -> None:
    run = Run((70, 59, 58), P04=lambda s: {"phase": "GENERAL", "expected": ["a@1", "b@1", "c@1"]})
    with pytest.raises(ManualRequiredError, match="새 버전"):
        run.start()


def test_handoff_check_can_block_production() -> None:  # H12
    run = Run(can_produce=lambda s: False).start()
    assert run.state["production"] == "BLOCK"
    assert "M01" not in run.calls


def again(**scores: int | str) -> Callable[[State], dict[str, Result]]:
    """제작 직전에 이 점수로 재평가된 기록을 찾는다. 이미 반영했으면 더 없다."""
    found = {}
    for name, score in scores.items():
        row = result(f"{name}@1", score)
        found[f"{name}@1#2"] = {**row, "evaluation_id": f"ev-{name}@1#2"}

    def later(s: State) -> dict[str, Result]:
        # E02도 부르지만 여기서는 고른 뒤 CHECK에서 처음 보이는 경우만 다룬다
        return found if s.get("selected_id") and not found.keys() <= s["results"].keys() else {}  # type: ignore[return-value]

    return later


def test_reevaluation_before_production_selects_again() -> None:
    run = Run((95, 84, 59), reevaluated=again(a=82)).start()
    assert (run.state["selected_id"], run.state["basis"]) == ("b@1", "TOP_SCORE")
    assert run.state["expected"] == ["a@1#2", "b@1", "c@1"]
    assert [old["selected_id"] for old in run.state["closed_selections"]] == ["a@1"]
    assert run.state["results"]["a@1"]["score"] == 95  # 원래 점수는 고치지 않는다
    assert run.calls.count("P04") == run.calls.count("M01") == 1
    finish(run)


def test_same_score_after_reevaluation_still_uses_the_new_record() -> None:
    run = Run((95, 84, 59), reevaluated=again(a=95)).start()
    assert run.state["selected_id"] == "a@1#2"
    assert len(run.state["closed_selections"]) == 1 and run.calls.count("M01") == 1


def test_admin_chooses_again_after_reevaluation() -> None:
    run = Run((90, 90, 59), reevaluated=again(a=90)).start()
    old = run.answer(decision="select", selected_id="a@1")
    run.resume(old)
    assert run.waiting["stage"] == "H01" and "M01" not in run.calls
    assert run.waiting["choices"] == ["a@1#2", "b@1"] and run.state["selected_id"] == ""
    run.resume(old)  # 이전 평가를 보고 보낸 답은 받지 않는다
    assert run.waiting["error"] and "M01" not in run.calls
    run.resume(run.answer(decision="select", selected_id="b@1"))
    assert run.state["selected_id"] == "b@1" and run.calls.count("M01") == 1
    assert run.state["closed_selections"][0]["selected_by"] == "u1"


def test_discard_after_reevaluation_is_not_held() -> None:
    run = Run((90, 90, 59), reevaluated=again(a=90)).start()
    run.resume(run.answer(decision="select", selected_id="a@1"))
    run.resume(run.answer(decision="discard"))
    assert run.status == "DISCARDED"


def test_second_valid_evaluation_leaves_no_revision() -> None:
    run = Run((95, 84, 59), reevaluated=again(a=75)).start()
    assert run.state["results"]["a@1#2"]["score"] == 75
    assert run.state["selected_id"] == "b@1"  # 고친 적은 없지만 평가 2회를 다 썼다
    assert not run.state.get("revision_counts") and run.calls.count("P04") == 1
    finish(run)

    run = Run((95, 59, 58), reevaluated=again(a=75)).start()
    assert run.state["selected_id"] == "m@1" and run.calls.count("P04") == 1


def one_by_one(*found: tuple[str, int | str]) -> Callable[[State], dict[str, Result]]:
    """고른 콘티의 재평가가 하나씩 차례로 들어온다."""

    def later(s: State) -> dict[str, Result]:
        for turn, (key, score) in enumerate(found):
            if f"{key}#{turn}" not in s["results"] and s.get("selected_id", "").startswith(key):
                row = {**result(key, score), "evaluation_id": f"ev-{turn}"}
                return {f"{key}#{turn}": row}  # type: ignore[dict-item]
        return {}

    return later


@pytest.mark.parametrize(
    ("general", "master", "found", "choices"),
    [
        ((95, 84, 59), 80, [("a@1", 90), ("a@1", 99)], ["a@1#1", "b@1"]),
        ((95, 84, 59), 80, [("a@1", 90), ("a@1", 70)], ["b@1"]),
        ((95, 84, 59), 80, [("a@1", 90), ("a@1", 50)], ["b@1"]),
        (((75, 95), 84, 59), 80, [("a@2", 99)], ["a@2#0", "b@1"]),
        (((75, 95), 59, 58), 80, [("a@2", 70)], []),
        ((59, 55, 40), 95, [("m@1", 90), ("m@1", 91), ("m@1", 99)], ["m@1#2"]),
        ((59, 55, 40), 95, [("m@1", 90), ("m@1", 91), ("m@1", 70)], []),
        ((59, 55, 40), (75, 79, 95), [("m@3", 99)], ["m@3#0"]),
    ],
)
def test_valid_evaluation_over_the_limit_waits_for_an_admin(
    general: tuple[Scores, Scores, Scores],
    master: Scores,
    found: list[tuple[str, int]],
    choices: list[str],
) -> None:
    run = Run(general, master=master, reevaluated=one_by_one(*found)).start()
    assert (run.waiting["stage"], run.waiting["reason"]) == ("H01", "OVER_LIMIT")
    assert run.waiting["choices"] == choices and run.waiting["can_regenerate"] is False
    assert run.status == "PENDING_SELECT" and run.state["selected_id"] == ""
    calls = list(run.calls)
    # 자동으로 고치거나 마스터를 새로 부르지 않는다
    assert calls[-1] == "E01" and "M01" not in calls
    # 원래 점수와 끝난 선정은 남긴다
    assert len(run.state["closed_selections"]) == len(found)
    assert len(run.state["results"]) == len(set(run.evaluated)) + len(found)

    old = run.answer(decision="select", selected_id=choices[0] if choices else "a@1")
    run.resume({**old, "role": "USER"})
    assert "권한" in run.waiting["error"]
    run.resume({**old, "decision": "regenerate"})
    assert "가능한 답" in run.waiting["error"]
    if not choices:
        run.resume(old)
        assert "고를 수 없는" in run.waiting["error"] and run.calls == calls
        run.resume(run.answer(decision="discard"))
        assert run.status == "DISCARDED" and run.calls == calls
        return
    run.resume(old)
    run.resume(old)  # 두 번 보내도 제작은 한 번이다
    assert run.waiting["stage"] == "H02" and run.calls.count("M01") == 1
    assert (run.state["selected_id"], run.state["basis"]) == (choices[0], "HUMAN_CHOICE")
    finish(run)


@pytest.mark.parametrize(("score", "choices"), [(99, ["a@1#1", "b@1#2"]), (70, ["a@1#1"])])
def test_reevaluation_after_choosing_over_the_limit_waits_again(
    score: int, choices: list[str]
) -> None:
    found = one_by_one(("a@1", 90), ("a@1", 99), ("b@1", score))
    run = Run((95, 84, 59), reevaluated=found).start()
    old = run.answer(decision="select", selected_id="b@1")
    run.resume(old)
    # b는 아직 상한 안이지만 관리자가 고른 뒤라 자동으로 바꾸거나 고치지 않는다
    assert (run.waiting["reason"], run.waiting["choices"]) == ("OVER_LIMIT", choices)
    run.resume(old)
    assert run.waiting["error"] and "M01" not in run.calls and run.calls.count("P04") == 1
    run.resume(run.answer(decision="select", selected_id="a@1#1"))
    assert run.calls.count("M01") == 1
    finish(run)


def test_hold_after_choosing_over_the_limit_waits_again() -> None:
    found = one_by_one(("m@1", 90), ("m@1", 91), ("m@1", 99), ("m@1", "HOLD"))
    run = Run((59, 55, 40), master=95, reevaluated=found).start()
    run.resume(run.answer(decision="select", selected_id="m@1#2"))
    # 후보가 모두 보류돼도 실행을 끝내지 않고 관리자에게 다시 묻는다
    assert run.status == "PENDING_SELECT" and "M01" not in run.calls
    assert (run.waiting["reason"], run.waiting["choices"]) == ("OVER_LIMIT", [])
    run.resume(run.answer(decision="discard"))
    assert run.status == "DISCARDED" and run.calls.count("P05") == 1


def endless(key: str, score: int | str) -> Callable[[State], dict[str, Result]]:
    """조회할 때마다 새 재평가 기록을 돌려주는 고장 난 연결."""

    def later(s: State) -> dict[str, Result]:
        turn = len(s["results"])
        row = {**result(key, score), "evaluation_id": f"ev-{turn}"}
        return {f"{key}#{turn}": row}  # type: ignore[dict-item]

    return later


def test_endless_reevaluation_never_starts_production() -> None:
    run = Run((95, 84, 59), reevaluated=endless("b@1", 70)).start()
    for _ in range(3):
        assert run.waiting["reason"] == "OVER_LIMIT"
        run.resume(run.answer(decision="select", selected_id="a@1"))
    assert run.status == "PENDING_SELECT" and "M01" not in run.calls


def test_endless_hold_stops_instead_of_looping() -> None:
    run = Run((95, 84, 59), reevaluated=endless("b@1", "HOLD"))
    with pytest.raises(GraphRecursionError):
        run.start()
    assert len(run.state["closed_selections"]) < 100 and "M01" not in run.calls


def test_edit_after_choosing_over_the_limit_follows_the_edit_rule() -> None:
    found = one_by_one(("a@1", 90), ("a@1", 99))
    run = Run(((95, 82), 84, 59), reevaluated=found).start()
    run.resume(run.answer(decision="select", selected_id="a@1#1"))
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert run.waiting["stage"] == "H02" and run.state["selected_id"] == "a@2"


def test_hold_does_not_use_up_the_limit() -> None:
    found = one_by_one(("a@1", "HOLD"), ("b@1", "HOLD"))
    run = Run((95, 84, 80), reevaluated=found).start()
    assert run.state["selected_id"] == "c@1" and run.calls.count("M01") == 1


def test_first_valid_evaluation_after_a_hold_can_be_revised() -> None:
    run = Run((("HOLD", 85), 84, 59), reevaluated=again(a=75)).start()
    assert run.state["expected"] == ["a@2", "b@1", "c@1"]
    assert run.state["selected_id"] == "a@2" and run.calls.count("P04") == 2


@pytest.mark.parametrize(("scores", "last"), [((95, 75, 85), "m@2"), ((75, 95, 85), "m@2")])
def test_master_reevaluation_counts_toward_three(scores: Scores, last: str) -> None:
    def later(s: State) -> dict[str, Result]:
        passed = [k for k, r in s["results"].items() if k[0] == "m" and r["score"] == 95]
        if not passed or f"{passed[0]}#2" in s["results"]:
            return {}
        row = {**result(passed[0], 75), "evaluation_id": "ev-again"}
        return {f"{passed[0]}#2": row}  # type: ignore[dict-item]

    run = Run((59, 55, 40), master=scores, reevaluated=later).start()
    assert run.waiting["override"] is True and run.evaluated[-1] == last
    valid = [k for k, r in run.state["results"].items() if k[0] == "m" and r["score"]]
    assert len(valid) == 3 and "M01" not in run.calls


@pytest.mark.parametrize(
    ("score", "action"), [("HOLD", "NEW_MASTER"), ("VERIFY_TIL", "VERIFY_TIL"), (59, "NEW_MASTER")]
)
def test_reevaluation_that_fails_is_not_produced(score: int | str, action: str) -> None:
    run = Run((80, 59, 58), reevaluated=again(a=score), can_produce=lambda s: False).start()
    assert run.state["next_action"] == ("PRODUCTION_CHECK" if action == "NEW_MASTER" else action)
    assert "M01" not in run.calls and run.calls.count("P05") == (action == "NEW_MASTER")


def test_remaking_only_the_video_keeps_the_selection() -> None:
    late: dict[str, Result] = {}
    run = Run((95, 84, 59), reevaluated=lambda s: late).start()
    late |= again(a=82)({"results": {}})  # type: ignore[typeddict-item]
    run.resume(run.answer(decision="redo_video", feedback="자막 오류"))
    assert run.state["selected_id"] == "a@1" and run.calls.count("M01") == 2


@pytest.mark.parametrize(
    "wrong",
    [
        {"x@1#2": result("x@1", 90)},
        {"a@2": result("a@2", 90)},
        {"a@1": result("a@1", 90)},
        {"a@1#2": result("a@1", 90), "a@1#3": result("a@1", 91)},
        # 이미 반영한 평가를 새 키에 담으면 재평가가 아니다
        {"a@1#2": result("a@1", 95)},
        {"a@1#2": result("a@1", 82)},
        {
            "a@1#2": {**result("a@1", 90), "evaluation_id": "ev-new"},
            "b@1#2": {**result("b@1", 91), "evaluation_id": "ev-new"},
        },
        {"a@1#2": {**result("a@1", 90), "evaluation_id": ""}},
    ],
)
def test_wrong_reevaluation_record_stops(wrong: dict[str, Result]) -> None:
    run = Run((95, 84, 59), reevaluated=lambda s: wrong if s.get("selected_id") else {})
    with pytest.raises(ManualRequiredError, match="재평가"):
        run.start()
    assert "M01" not in run.calls and run.status == "MANUAL_REQUIRED"
    assert run.state["selected_id"] == "a@1"  # 다시 고르기 전에 멈춘다


def test_wrong_selection_is_asked_again() -> None:
    run = Run((80, 80, 59)).start()
    good = run.answer(decision="select", selected_id="a@1")
    for bad in (
        "a@1",
        {**good, "request_id": "other"},
        {**good, "reviewer_id": " "},
        {**good, "role": "GUEST"},
        {**good, "role": "USER"},
        {**good, "role": "USER", "decision": "regenerate"},
        {**good, "role": "USER", "decision": "discard"},
        {**good, "selected_id": "c@1"},
        {**good, "decision": "approve"},
    ):
        run.resume(bad)
        assert run.waiting["stage"] == "H01" and run.waiting["error"]
        assert "selected_id" not in run.state
    assert run.calls.count("P04") == 1
    run.resume(good)
    # 같은 선택이 두 번 와도 영상 승인으로 쓰이거나 제작이 다시 시작되지 않는다
    run.resume(good)
    assert run.waiting["stage"] == "H02"
    assert run.calls.count("M01") == 1


def test_regenerates_at_most_twice() -> None:
    run = Run((80, 80, 80)).start()
    old = run.answer(decision="regenerate", feedback="도입이 약함")
    run.resume(old)
    assert run.waiting["choices"] == ["a@2", "b@2", "c@2"]
    run.resume(old)  # 늦게 다시 온 요청은 받지 않는다
    assert run.state["reselect_count"] == 1
    run.resume(run.answer(decision="regenerate"))
    assert run.waiting["can_regenerate"] is False
    run.resume(run.answer(decision="regenerate"))
    assert run.waiting["error"] and run.calls.count("P04") == 3
    # 사람이 요청한 수정은 평가에서 걸려 고친 횟수가 아니다
    assert not run.state.get("revision_counts")
    run.resume(run.answer(decision="discard"))
    assert run.status == "DISCARDED"


def test_wrong_approval_is_asked_again() -> None:
    run = Run().start()
    good = run.answer(decision="approve")
    for bad in (
        True,
        {**good, "request_id": "f" * 64},
        {**good, "decision": "OK"},
        {**good, "decision": "discard"},
    ):
        run.resume(bad)
        assert run.waiting["stage"] == "H02" and run.waiting["error"]
    assert "S01" not in run.calls
    run.resume(good)
    # 끝난 뒤 승인이 다시 와도 또 예약하지 않는다
    run.resume(good)
    assert run.calls.count("B01") == 1


@pytest.mark.parametrize("decision", ["redo_video", "edit_conti", "discard"])
@pytest.mark.parametrize("role", ["USER", None])
def test_only_an_admin_can_reject_a_video(decision: str, role: str | None) -> None:
    run = Run().start()
    calls = list(run.calls)
    run.resume(run.answer(decision=decision, role=role, feedback="의도와 다름"))
    assert run.waiting["stage"] == "H02" and "권한" in run.waiting["error"]
    assert run.calls == calls
    finish(run)


def test_approval_needs_a_known_role() -> None:
    run = Run().start()
    run.resume(run.answer(decision="approve", role=None))
    assert "권한" in run.waiting["error"] and "S01" not in run.calls


def test_approver_sets_the_publish_time() -> None:
    booked: list[str] = []

    def book(s: State) -> Update:
        booked.append(s["publish_at"])
        return {"buffer_post_id": "post"}

    run = Run(B01=book).start()
    before = run.waiting["request_id"]
    good = run.answer(decision="approve", role="USER", publish_at="2099-12-31T09:00:00+09:00")
    for bad in ("2020-01-01T09:00:00+09:00", "2099-12-31T09:00:00", "내일", "", None):
        run.resume({**run.answer(decision="approve", role="USER"), "publish_at": bad})
        assert "게시 시각" in run.waiting["error"] and "S01" not in run.calls
    run.resume(good)
    assert booked == ["2099-12-31T00:00:00+00:00"]
    assert run.status == "PUBLISHED"
    assert run.state["approval_digest"] == run.state["answers"][0]["target"]
    assert not before.startswith(run.state["approval_digest"])


class Clock(datetime):
    current = datetime(2099, 1, 1, 9, 0, 0, 200_000, tzinfo=UTC)

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Any:
        return cls.current


def test_time_within_the_current_second_is_not_future(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("reelforge.graph.datetime", Clock)
    run = Run().start()
    run.resume(run.answer(decision="approve", publish_at="2099-01-01T09:01:00.900+00:00"))
    assert "게시 시각" in run.waiting["error"] and "S01" not in run.calls
    run.resume(run.answer(decision="approve", publish_at="2099-01-01T09:01:01.100+00:00"))
    assert run.state["publish_at"] == "2099-01-01T09:01:01+00:00"
    assert run.status == "PUBLISHED"


@pytest.mark.parametrize("confirm", [False, True])
def test_time_passed_while_saving_asks_for_a_new_time(
    monkeypatch: pytest.MonkeyPatch, confirm: bool
) -> None:
    monkeypatch.setattr("reelforge.graph.datetime", Clock)
    monkeypatch.setattr(Clock, "current", Clock.current)
    slow = [True]

    def save(s: State) -> Update:
        if slow.pop() if slow else False:
            Clock.current += timedelta(hours=1)
            if confirm:
                raise ManualRequiredError("결과를 알 수 없습니다.")
        return {"notion_id": "notion"}

    run = Run(S02=save).start()
    assert run.waiting["publish_at_passed"] is False
    old = run.answer(decision="approve", publish_at="2099-01-01T09:30:00+00:00")
    run.resume(old)
    if confirm:
        run.resume(confirmed(run, notion_id="found"))
    assert (run.waiting["stage"], run.waiting["publish_at_passed"]) == ("H02", True)
    assert run.waiting["error"] == ""  # 잘못된 답이 아니라 새로 묻는 것이라 알림을 보내야 한다
    run.resume(old)
    run.approve()
    assert "게시 시각" in run.waiting["error"] and "B01" not in run.calls
    run.resume(run.answer(decision="approve", publish_at="2099-01-01T11:00:00+00:00"))
    assert run.calls.count("B01") == 1 and run.status == "PUBLISHED"


@pytest.mark.parametrize("confirm", [False, True])
def test_new_time_reuses_the_saved_file_and_card(
    monkeypatch: pytest.MonkeyPatch, confirm: bool
) -> None:
    monkeypatch.setattr("reelforge.graph.datetime", Clock)
    monkeypatch.setattr(Clock, "current", Clock.current)
    created: list[str] = []
    seen: list[tuple[str, str]] = []
    approvals: list[str] = []
    videos: set[tuple[str, int, str]] = set()

    def visit(name: str, s: State) -> None:
        seen.append((name, s["publish_at"]))
        approvals.append(s["approval_digest"])
        videos.add((s["video_id"], s["video_version"], s["preview_sha256"]))

    def save_file(s: State) -> Update:
        visit("S01", s)
        if s.get("drive_file_id"):
            return {}
        created.append("file")
        return {"drive_file_id": f"file-{len(created)}"}

    def save_card(s: State) -> Update:
        visit("S02", s)
        if s.get("notion_id"):
            return {}
        created.append("card")
        Clock.current += timedelta(hours=1)
        if confirm:  # 카드는 만들어졌지만 응답을 받지 못한 경우
            raise ManualRequiredError("결과를 알 수 없습니다.")
        return {"notion_id": f"card-{len(created)}"}

    def book(s: State) -> Update:
        visit("B01", s)
        return {"buffer_post_id": "post"}

    old, new = "2099-01-01T09:30:00+00:00", "2099-01-01T11:00:00+00:00"
    run = Run(S01=save_file, S02=save_card, B01=book).start()
    run.resume(run.answer(decision="approve", publish_at=old))
    if confirm:
        run.resume(confirmed(run, notion_id="card-2"))
    assert run.waiting["stage"] == "H02"
    run.resume(run.answer(decision="approve", publish_at=new))

    assert created == ["file", "card"]
    assert (run.state["drive_file_id"], run.state["notion_id"]) == ("file-1", "card-2")
    assert seen == [("S01", old), ("S02", old), ("S01", new), ("S02", new), ("B01", new)]
    first, again = set(approvals[:2]), set(approvals[2:])
    assert again == {run.state["approval_digest"]} and first.isdisjoint(again)
    assert len(videos) == 1 and run.calls.count("M03") == 1
    assert run.status == "PUBLISHED"


@pytest.mark.parametrize("decision", ["redo_video", "edit_conti"])
def test_new_video_does_not_reuse_the_old_file_and_card(
    monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    monkeypatch.setattr("reelforge.graph.datetime", Clock)
    monkeypatch.setattr(Clock, "current", Clock.current)

    def render(s: State) -> Update:
        version = s.get("video_version", 0) + 1
        return {**VIDEO, "video_version": version, "preview_sha256": str(version) * 64}

    def save_file(s: State) -> Update:
        return {"drive_file_id": s.get("drive_file_id") or f"file-{s['video_version']}"}

    def save_card(s: State) -> Update:
        if s["video_version"] == 1:
            Clock.current += timedelta(hours=1)
        return {"notion_id": s.get("notion_id") or f"card-{s['video_version']}"}

    run = Run(M03=render, S01=save_file, S02=save_card).start()
    run.resume(run.answer(decision="approve", publish_at="2099-01-01T09:30:00+00:00"))
    assert (run.state["drive_file_id"], run.state["notion_id"]) == ("file-1", "card-1")
    run.resume(run.answer(decision=decision, feedback="다시"))
    assert (run.waiting["stage"], run.state["video_version"]) == ("H02", 2)
    run.approve()

    assert (run.state["drive_file_id"], run.state["notion_id"]) == ("file-2", "card-2")
    assert run.calls.count("B01") == 1 and run.status == "PUBLISHED"


def test_planned_time_already_past_cannot_be_approved() -> None:
    late = {**VIDEO, "publish_at": "2020-01-01T09:00:00+09:00"}
    run = Run(M03=lambda s: late).start()
    run.approve()
    assert "게시 시각" in run.waiting["error"] and "S01" not in run.calls


def test_discarded_video_is_not_scheduled() -> None:
    run = Run().start()
    run.resume(run.answer(decision="discard", feedback="자막 오류"))
    assert (run.state["feedback"], run.state["approval_digest"]) == ("자막 오류", "")
    assert run.status == "DISCARDED"
    assert run.calls[-1] == "M03"


def test_redo_video_keeps_the_storyboard() -> None:
    run = Run().start()
    old = run.answer(decision="approve")
    run.resume(run.answer(decision="redo_video", feedback="자막 오류"))
    assert run.state["selected_id"] == "a@1"
    assert run.calls.count("M01") == 2 and run.calls.count("P04") == 1
    run.resume(old)  # 이전 영상의 승인은 새 영상에 쓰지 않는다
    assert run.waiting["error"] and "S01" not in run.calls
    finish(run)


def test_edited_storyboard_is_evaluated_again() -> None:
    run = Run().start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert run.evaluated[-1] == "a@2"
    assert run.state["selected_id"] == "a@2"
    finish(run)


def test_edited_master_is_evaluated_again() -> None:
    run = Run((59, 55, 40)).start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert run.state["selected_id"] == "m@2"
    assert run.state["master_revision_count"] == 1
    finish(run)


def test_video_is_remade_at_most_twice() -> None:
    run = Run().start()
    for _ in range(2):
        run.resume(run.answer(decision="redo_video", feedback="다시"))
    assert run.waiting["can_retry"] is False
    run.resume(run.answer(decision="edit_conti", feedback="다시"))
    assert run.waiting["error"]
    assert run.calls.count("M01") == 3


def test_failed_qc_cannot_be_approved() -> None:
    run = Run(M03=lambda s: {**VIDEO, "qc": False}).start()
    run.approve()
    assert "품질" in run.waiting["error"]
    assert "S01" not in run.calls


def test_change_after_approval_needs_a_new_approval() -> None:
    run = Run(S02=lambda s: {"notion_id": "notion", "caption": "바뀐 문구"}).start()
    old = run.answer(decision="approve")
    run.resume(old)
    assert run.waiting["caption"] == "바뀐 문구"
    run.resume(old)
    assert "B01" not in run.calls
    run.approve()
    assert run.calls.count("B01") == 1
    assert run.status == "PUBLISHED"


def test_used_approval_is_refused_when_the_same_terms_come_back() -> None:
    captions = iter(["B", "문구", "문구"])
    run = Run(S02=lambda s: {"notion_id": "notion", "caption": next(captions)}).start()
    first = run.answer(decision="approve")
    run.resume(first)  # A 승인 후 B로 바뀜
    run.approve()  # B 승인 후 다시 A로 바뀜
    assert run.waiting["caption"] == "문구"
    run.resume(first)
    assert run.waiting["error"] and "B01" not in run.calls
    run.approve()
    assert run.calls.count("B01") == 1


def test_failed_edit_asks_before_using_another_storyboard() -> None:
    run = Run((80, (80, 59), 59)).start()
    run.resume(run.answer(decision="select", selected_id="b@1"))
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert (run.waiting["stage"], run.waiting["choices"]) == ("H01", ["a@1"])
    assert run.waiting["override"] is False
    assert run.calls.count("M01") == 1
    (closed,) = run.state["closed_selections"]
    assert (closed["selected_id"], closed["basis"]) == ("b@1", "HUMAN_CHOICE")
    assert (closed["selected_by"], closed["role"]) == ("u1", "ADMIN")
    run.resume(run.answer(decision="select", selected_id="a@1"))
    assert (run.state["selected_id"], run.state["basis"]) == ("a@1", "HUMAN_CHOICE")
    finish(run)


@pytest.mark.parametrize("score", [80, 90, 95])
def test_passed_edit_is_used_whatever_the_other_scores_are(score: int) -> None:
    run = Run(((95, score), 90, 85)).start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체", reviewer_id="lead"))
    assert (run.state["selected_id"], run.state["basis"]) == ("a@2", "HUMAN_CHOICE")
    assert (run.state["selected_by"], run.state["role"]) == ("lead", "ADMIN")
    finish(run)


def test_review_shows_the_scores_before_and_after_the_edit() -> None:
    run = Run(((95, 82, 88), 90, 85)).start()
    assert run.waiting["score_change"] is None
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert run.waiting["score_change"] == {"before": 95, "after": 82}
    run.resume(run.answer(decision="redo_video", feedback="자막 오류"))
    assert run.waiting["score_change"] == {"before": 95, "after": 82}


def test_second_edit_is_compared_with_the_first_edit() -> None:
    run = Run(((95, 82, 88), 90, 85)).start()
    for _ in range(2):
        run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert run.waiting["score_change"] == {"before": 82, "after": 88}


def test_reevaluated_edit_is_used_and_compared_with_the_version_before_it() -> None:
    def later(s: State) -> dict[str, Result]:
        if "a@2" not in s["expected"]:
            return {}
        return {"a@2:again": {**result("a@2", 81), "evaluation_id": "ev-again"}}

    run = Run(((95, 82), 90, 85), reevaluated=later).start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert (run.state["selected_id"], run.state["basis"]) == ("a@2:again", "HUMAN_CHOICE")
    assert run.waiting["score_change"] == {"before": 95, "after": 81}


def test_other_storyboards_have_no_score_change() -> None:
    run = Run(((95, 59), 90, 85)).start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    run.resume(run.answer(decision="select", selected_id="b@1"))
    assert run.waiting["score_change"] is None

    run = Run(((95, 59, 95), 90, 85)).start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    run.resume(run.answer(decision="regenerate"))
    assert run.state["selected_id"] == "a@3" and run.waiting["score_change"] is None


def test_edit_with_a_failed_gate_is_not_used() -> None:
    run = Run(((95, 95), 90, 85), failed_gates=("a@2", "a@3")).start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert run.evaluated[-1] == "a@3"  # 남아 있던 고칠 기회 1회를 쓴다
    assert (run.waiting["stage"], run.waiting["choices"]) == ("H01", ["b@1", "c@1"])
    assert run.calls.count("M01") == 1


def test_automatic_selection_clears_the_previous_person() -> None:
    run = Run((80, (80, 59), 59)).start()
    run.resume(run.answer(decision="select", selected_id="b@1"))
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    run.resume(run.answer(decision="select", selected_id="a@1"))
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert (run.state["selected_id"], run.state["basis"]) == ("a@2", "SINGLE_PASS")
    assert (run.state["selected_by"], run.state["role"]) == (None, None)
    finish(run)


def test_single_pass_after_regeneration_is_automatic_even_after_an_edit() -> None:
    run = Run(((80, 59), (80, 90), 59)).start()
    run.resume(run.answer(decision="select", selected_id="a@1"))
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert (run.waiting["stage"], run.waiting["choices"]) == ("H01", ["b@1"])
    run.resume(run.answer(decision="regenerate"))
    assert (run.state["selected_id"], run.state["basis"]) == ("b@2", "SINGLE_PASS")
    assert run.state["selected_by"] is None
    finish(run)


def test_failed_edit_without_another_pass_uses_the_master() -> None:
    run = Run(((80, 59), 59, 58)).start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert (run.state["selected_id"], run.state["basis"]) == ("m@1", "SINGLE_PASS")
    finish(run)


def edit_on_hold(general: tuple[Scores, Scores, Scores], *refilled: int | str) -> Run:
    """a를 고치게 했는데 고친 콘티가 보류된 실행."""

    def write(s: State) -> Update:
        if not s.get("to_revise"):
            keys = ["a@1", "b@1", "c@1"]
            return {
                "phase": "GENERAL",
                "expected": keys,
                "candidates": {k: f"ref-{k}" for k in keys},
            }
        key = f"a@{s['results'][s['to_revise'][0]]['revision'] + 1}"
        scripts = {**s["candidates"], key: f"ref-{key}"}
        return {"expected": [key, "b@1", "c@1"], "candidates": scripts}

    run = Run(general, refilled=refilled, P04=write).start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체", reviewer_id="lead"))
    assert (run.waiting["stage"], run.waiting["reason"]) == ("H01", "EDIT_ON_HOLD")
    assert run.waiting["held_id"] == "a@2" and run.status == "PENDING_SELECT"
    assert run.waiting["can_regenerate"] is False
    assert run.calls.count("M01") == 1 and "P05" not in run.calls
    return run


def test_held_edit_is_used_after_it_is_evaluated_again() -> None:
    run = edit_on_hold(((95, "HOLD"), 90, 85), 82)
    assert run.waiting["choices"] == ["b@1", "c@1"]
    old = run.answer(decision="reevaluate", feedback="근거 추가")
    calls = list(run.calls)
    run.resume({**old, "role": "USER"})
    assert "권한" in run.waiting["error"] and run.calls == calls
    run.resume(old)
    assert run.calls[len(calls) :] == ["E01", "M01", "M02", "M03"]  # 콘티는 새로 쓰지 않는다
    new = run.state["selected_id"]
    assert new != "a@2" and run.state["expected"] == [new, "b@1", "c@1"]
    assert run.state["results"][new]["revision"] == 2
    assert run.state["results"]["a@2"]["verdict"] == "HOLD"
    assert run.state["candidates"][new] == run.state["candidates"]["a@2"] == "ref-a@2"
    # 다시 평가하게 한 사람이 아니라 수정을 요청한 관리자의 결정이다
    assert (run.state["basis"], run.state["selected_by"]) == ("HUMAN_CHOICE", "lead")
    assert run.waiting["score_change"] == {"before": 95, "after": 82}
    assert [(a["decision"], a["target"]) for a in run.state["answers"]][-1] == ("reevaluate", "a@2")
    run.resume(old)
    assert run.waiting["error"] and run.calls.count("M01") == 2
    finish(run)


def test_held_edit_waits_again_when_it_is_held_again() -> None:
    run = edit_on_hold(((95, "HOLD", 88), 90, 85), "HOLD", "HOLD", 75)
    for _ in range(2):
        old = run.answer(decision="reevaluate")
        run.resume(old)
        assert run.waiting["reason"] == "EDIT_ON_HOLD" and run.waiting["error"] == ""
        assert run.waiting["held_id"] == run.state["expected"][0]
        evaluated = len(run.evaluated)
        run.resume(old)  # 이전 보류를 보고 보낸 답은 받지 않는다
        assert run.waiting["error"] and len(run.evaluated) == evaluated
    run.resume(run.answer(decision="reevaluate"))
    # 보류는 상한을 쓰지 않아 남아 있던 고칠 기회 1회를 쓴다
    assert run.state["selected_id"] == "a@3" and run.state["revision_counts"] == {"a": 1}
    finish(run)


@pytest.mark.parametrize("others", [(90, 85), (59, 58)])
def test_held_edit_that_finally_fails_follows_the_failed_edit_rule(others: tuple[int, int]) -> None:
    run = edit_on_hold(((95, "HOLD"), *others), 50)
    run.resume(run.answer(decision="reevaluate"))
    if others == (90, 85):
        assert (run.waiting["reason"], run.waiting["held_id"]) == ("HUMAN_SELECT", "")
        assert run.waiting["choices"] == ["b@1", "c@1"] and "P05" not in run.calls
        run.resume(run.answer(decision="reevaluate"))
        assert "가능한 답" in run.waiting["error"]
    else:
        assert run.state["selected_id"] == "m@1"


def test_admin_uses_another_storyboard_instead_of_the_held_edit() -> None:
    run = edit_on_hold(((95, "HOLD"), 90, 85))
    old = run.answer(decision="select", selected_id="c@1")
    run.resume({**old, "selected_id": "a@2"})
    assert "고를 수 없는" in run.waiting["error"]
    run.resume(old)
    run.resume(old)
    assert (run.state["selected_id"], run.state["basis"]) == ("c@1", "HUMAN_CHOICE")
    assert run.calls.count("M01") == 2 and run.waiting["score_change"] is None
    finish(run)


@pytest.mark.parametrize("others", [(90, 85), (59, 58), ("HOLD", "HOLD")])
def test_held_edit_can_be_discarded(others: tuple[Score, Score]) -> None:
    run = edit_on_hold(((95, "HOLD"), *others))
    assert run.waiting["choices"] == (["b@1", "c@1"] if others == (90, 85) else [])
    calls = list(run.calls)
    run.resume(run.answer(decision="discard"))
    assert run.status == "DISCARDED" and run.calls == calls


def test_edit_held_by_a_later_reevaluation_waits_too() -> None:
    def later(s: State) -> dict[str, Result]:
        if "a@2" not in s["expected"]:
            return {}
        return {"a@2:late": {**result("a@2", "HOLD"), "evaluation_id": "ev-late"}}

    run = Run(((95, 82), 90, 85), refilled=(81,), reevaluated=later).start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert (run.waiting["reason"], run.waiting["held_id"]) == ("EDIT_ON_HOLD", "a@2:late")
    run.resume(run.answer(decision="reevaluate"))
    assert run.state["results"][run.state["selected_id"]]["score"] == 81


def test_held_master_edit_waits_too() -> None:
    run = Run((59, 55, 40), master=(80, "HOLD"), refilled=(85,)).start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert (run.waiting["reason"], run.waiting["held_id"]) == ("EDIT_ON_HOLD", "m@2")
    assert run.waiting["choices"] == []
    run.resume(run.answer(decision="reevaluate"))
    assert run.state["master_revision_count"] == 1 and run.calls.count("P05") == 2
    assert run.state["results"][run.state["selected_id"]]["score"] == 85
    finish(run)


def test_user_cannot_trigger_reevaluation_lookup_at_h01() -> None:
    lookups = 0

    def later(s: State) -> dict[str, Result]:
        nonlocal lookups
        lookups += 1
        return {}

    run = Run((59, 55, 40), master=(80, "HOLD"), refilled=(85,), reevaluated=later).start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert run.waiting["reason"] == "EDIT_ON_HOLD"
    before = lookups
    run.resume(run.answer(decision="reevaluate", role="USER"))
    assert run.waiting["stage"] == "H01"
    assert lookups == before


def test_hold_reevaluation_survives_checkpoint_restore() -> None:
    saver = InMemorySaver()

    def later(s: State) -> dict[str, Result]:
        return (
            {"b@1#1": {**result("b@1", 85), "evaluation_id": "ev-b@1#1"}}
            if "b@1" in s["expected"]
            else {}
        )

    run = Run((95, "HOLD", 59), reevaluated=later, saver=saver).start()
    assert run.waiting["stage"] == "H02"
    restored = Run((95, "HOLD", 59), reevaluated=later, saver=saver)
    assert restored.state["expected"] == ["a@1", "b@1#1", "c@1"]
    assert restored.state["selected_id"] == run.state["selected_id"]


def test_held_edit_never_reuses_an_earlier_evaluation() -> None:
    # H01이 보류된 키에 :H01을 붙이면 앞서 통과한 기록의 키와 같아진다
    found = iter((("m@2:late:H01", 90), ("m@2:late", "HOLD")))

    def later(s: State) -> dict[str, Result]:
        if not any(key.startswith("m@2") for key in s["expected"]):
            return {}
        return {key: result(key, value) for key, value in [next(found, ("", 0))] if key}

    run = Run((59, 55, 40), master=(80, 82), refilled=(81,), reevaluated=later).start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert (run.waiting["reason"], run.waiting["held_id"]) == ("EDIT_ON_HOLD", "m@2:late")
    evaluated = len(run.evaluated)
    run.resume(run.answer(decision="reevaluate"))
    assert len(run.evaluated) == evaluated + 1
    assert run.state["results"][run.state["selected_id"]]["score"] == 81
    assert run.state["results"]["m@2:late:H01"]["score"] == 90


@pytest.mark.parametrize("general", [(75, 95, 82), (95, 82, 82)])
def test_first_evaluation_of_a_held_edit_is_not_blocked(general: tuple[int, int, int]) -> None:
    # 자동 수정이나 재평가로 2회를 다 썼어도 관리자가 고친 새 버전의 첫 점수는 세지 않는다
    def later(s: State) -> dict[str, Result]:
        return {"a@1:late": result("a@1:late", 90)} if "a@1" in s["expected"] else {}

    if general[0] == 75:
        run = Run(((75, 95, "HOLD"), 70, 50), refilled=(82,)).start()
    else:
        run = Run(((95, "HOLD"), 70, 50), refilled=(82,), reevaluated=later).start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert (run.waiting["reason"], run.waiting["held_id"]) == (
        "EDIT_ON_HOLD",
        run.state["expected"][0],
    )
    run.resume(run.answer(decision="reevaluate"))
    assert run.state["results"][run.state["selected_id"]]["score"] == 82
    finish(run)


@pytest.mark.parametrize("others", [(90, 85), (59, 58)])
def test_held_edit_is_not_evaluated_over_the_limit(others: tuple[int, int]) -> None:
    # 고친 버전을 두 번 채점한 뒤 보류됐다. 한 번 더 채점하면 유효 평가가 3회다
    found = iter((("a@2:second", 84), ("a@2:third", "HOLD")))

    def later(s: State) -> dict[str, Result]:
        if "a@1" in s["expected"]:
            return {}
        return {key: result(key, value) for key, value in [next(found, ("", 0))] if key}

    run = Run(((95, 82), *others), reevaluated=later).start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert (run.waiting["reason"], run.waiting["held_id"]) == ("EDIT_ON_HOLD", "")
    assert run.waiting["choices"] == (["b@1", "c@1"] if others == (90, 85) else [])
    evaluated = list(run.evaluated)
    run.resume(run.answer(decision="reevaluate"))
    assert "가능한 답" in run.waiting["error"] and run.evaluated == evaluated
    if others == (90, 85):
        run.resume(run.answer(decision="select", selected_id="b@1"))
        finish(run)
    else:
        run.resume(run.answer(decision="discard"))
        assert run.status == "DISCARDED"


def test_first_master_on_hold_after_a_failed_edit_checks_the_input() -> None:
    run = Run(((80, 59), 59, 58), master="HOLD").start()
    run.resume(run.answer(decision="edit_conti", feedback="비유 교체"))
    assert run.state["next_action"] == "CHECK_INPUT" and run.status == "HELD"


def test_regeneration_request_is_not_a_selection() -> None:
    run = Run(((80, 80), (80, 59), 59)).start()
    run.resume(run.answer(decision="regenerate"))
    assert (run.state["selected_id"], run.state["selected_by"]) == ("a@2", None)


def test_waits_until_published() -> None:
    answers = iter(["PENDING", "PENDING", "PUBLISHED"])
    run = Run(V01=lambda s: {"publication": next(answers), "next_check_at": "later"}).start()
    run.approve()
    assert run.waiting == {"stage": "V01", "next_check_at": "later"}
    run.resume("check")
    assert run.status == "SCHEDULED"
    run.resume("check")
    assert run.status == "PUBLISHED"
    assert run.calls.count("V01") == 3 and run.calls.count("B01") == 1


@pytest.mark.parametrize("publication", ["UNKNOWN", "FAILED"])
def test_unclear_publication_goes_to_a_person(publication: str) -> None:
    run = Run(V01=lambda s: {"publication": publication}).start()
    run.approve()
    assert run.calls[-1] == "X01"
    assert run.status == "MANUAL_REQUIRED"


def test_unclear_booking_is_not_booked_again() -> None:
    run = Run(B01=lambda s: {"publication": "UNKNOWN"}).start()
    run.approve()
    assert run.calls[-2:] == ["B01", "X01"]
    assert run.status == "MANUAL_REQUIRED"


def unknown(s: State) -> Update:
    raise ManualRequiredError("결과를 알 수 없습니다.")


@pytest.mark.parametrize("name", ["B01", "V01"])
def test_unknown_result_error_is_not_retried(name: str) -> None:
    nodes: Any = {name: unknown, "X01": lambda s: {"cleanup_verified": True}}
    run = Run(**nodes).start()
    run.approve()
    assert run.status == "MANUAL_REQUIRED"
    assert run.state["publication_error"] == "결과를 알 수 없습니다."
    before = list(run.calls)
    run.app.invoke(None, run.config)
    assert run.calls == before  # 예약과 조회를 다시 부르지 않는다
    assert run.calls.count("B01") == 1 and "C01" not in run.calls


def confirmed(run: Run, **values: object) -> dict[str, object]:
    return run.answer(decision="done", role="ADMIN", feedback="직접 확인", **values)


def test_unknown_save_is_not_repeated_until_confirmed() -> None:
    run = Run(S01=unknown).start()
    run.approve()
    good = confirmed(run, drive_file_id="found", sha256=run.state["preview_sha256"])
    run.app.invoke(None, run.config)  # 일반 재개
    run.resume("check")  # 스케줄러 재개
    for bad in (
        {**good, "request_id": "other"},
        {**good, "role": "USER"},
        {**good, "feedback": ""},
        {**good, "drive_file_id": ""},
        {**good, "sha256": "f" * 64},
    ):
        run.resume(bad)
        assert run.waiting["stage"] == "CONFIRM" and run.waiting["error"]
        assert run.status == "MANUAL_REQUIRED"
    assert run.calls.count("S01") == 1 and "S02" not in run.calls
    run.resume(good)
    assert run.state["drive_file_id"] == "found"
    assert run.calls.count("S01") == 1
    assert run.status == "PUBLISHED"


def test_confirming_a_save_keeps_the_approver() -> None:
    run = Run(S01=unknown).start()
    run.resume({**run.answer(decision="approve"), "reviewer_id": "A"})
    fields = ("approval_digest", "reviewer_id", "reviewed_at")
    approval = [run.state[field] for field in fields]
    found = {"drive_file_id": "found", "sha256": run.state["preview_sha256"]}
    run.resume({**confirmed(run, **found), "reviewer_id": "B"})
    assert run.status == "PUBLISHED"
    assert [run.state[field] for field in fields] == approval
    assert approval[0] and approval[1] == "A"
    first, second = run.state["answers"]
    assert (first["stage"], first["target"], first["answered_by"]) == ("H02", approval[0], "A")
    assert first["answered_at"] == approval[2]
    assert (second["stage"], second["target"], second["decision"]) == ("CONFIRM", "S01", "done")
    assert (second["answered_by"], second["role"]) == ("B", "ADMIN")
    assert second["feedback"] == "직접 확인" and second["answered_at"]


def test_selecting_or_rejecting_is_not_an_approval() -> None:
    run = Run((80, 80, 59)).start()
    run.resume(run.answer(decision="select", selected_id="a@1"))
    assert "reviewer_id" not in run.state
    run.resume(run.answer(decision="discard", feedback="자막 오류"))
    assert (run.state["approval_digest"], run.state["reviewer_id"]) == ("", "")
    assert [(a["stage"], a["decision"]) for a in run.state["answers"]] == [
        ("H01", "select"),
        ("H02", "discard"),
    ]


def test_saves_again_only_after_confirming_nothing_was_saved() -> None:
    run = Run(S01=unknown).start()
    run.approve()
    answer = run.answer(decision="not_done", role="ADMIN", feedback="파일 없음")
    run.resume(answer)
    assert run.calls.count("S01") == 2
    run.resume(answer)  # 같은 확인을 두 번 쓰지 않는다
    assert run.calls.count("S01") == 2 and run.waiting["error"]


@pytest.mark.parametrize(
    ("name", "found", "status"),
    [("S02", {"notion_id": "row"}, "PUBLISHED"), ("F01", {}, "PUBLISHED")],
)
def test_other_unknown_writes_wait_too(name: str, found: Update, status: str) -> None:
    nodes: Any = {name: unknown}
    run = Run(**nodes).start()
    run.approve()
    run.app.invoke(None, run.config)
    assert (run.status, run.calls.count(name)) == ("MANUAL_REQUIRED", 1)
    run.resume(confirmed(run, **found))
    assert (run.status, run.calls.count(name)) == (status, 1)


def test_unknown_cleanup_waits_too() -> None:
    run = Run(
        V01=lambda s: {"publication": "FAILED"},
        X01=lambda s: {"cleanup_verified": True},
        C01=unknown,
    ).start()
    run.approve()
    run.app.invoke(None, run.config)
    assert (run.status, run.calls.count("C01")) == ("MANUAL_REQUIRED", 1)
    run.resume(confirmed(run))
    assert (run.status, run.calls.count("C01")) == ("COMPENSATED", 1)


def test_confirmed_card_still_checks_the_approval() -> None:
    run = Run(S02=unknown).start()
    run.approve()
    run.app.update_state(run.config, {"caption": "바뀐 문구", "unconfirmed": "S02"}, as_node="S02")
    run.app.invoke(None, run.config)
    run.resume(confirmed(run, notion_id="row"))
    assert run.waiting["stage"] == "H02" and "B01" not in run.calls


def test_cleans_up_only_when_verified() -> None:
    run = Run(
        V01=lambda s: {"publication": "FAILED"}, X01=lambda s: {"cleanup_verified": True}
    ).start()
    run.approve()
    assert run.calls[-1] == "C01"
    assert run.status == "COMPENSATED"


def test_e01_resume_keeps_the_stored_storyboards() -> None:
    attempts = iter([False, True])

    def evaluate(state: State) -> Update:
        if not next(attempts):
            raise RetryableError("콘티 평가 응답의 형식 또는 근거가 맞지 않습니다.")
        return {
            "results": {key: result(key, 80 if key == "a@1" else 59) for key in state["expected"]}
        }

    run = Run(E01=evaluate)
    with pytest.raises(RetryableError):
        run.start()
    assert run.status == "FAILED"
    run.app.invoke(None, run.config)
    assert run.state["selected_id"] == "a@1"
    assert run.calls.count("P04") == 1
    assert run.calls.count("E01") == 2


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
    ("name", "update", "status"),
    [
        ("A01", {"intake": "SKIP"}, "DISCARDED"),
        ("P02", {"til_status": "HOLD"}, "HELD"),
        ("P02", {"til_status": "HOLD", "normalized_ref": "TIL-DOC-001@1"}, "HELD"),
        ("P02", {"til_status": "REJECT", "normalized_ref": "TIL-DOC-001@1"}, "DISCARDED"),
        ("P02", {"til_status": "SKIP"}, "DISCARDED"),
        ("P02", {"til_status": "READY"}, "DISCARDED"),  # 채택본 참조가 없다
    ],
)
def test_ends_without_usable_input(name: str, update: Update, status: str) -> None:
    nodes: Any = {name: lambda s: update}
    run = Run(check_adoption=lambda s: pytest.fail("채택을 확인하면 안 된다"), **nodes).start()
    assert run.calls[-1] == name
    assert run.status == status


class Adoptions:
    """가짜 채택 저장소. 실제 저장소처럼 저장 직전에 latest와 다시 대조한다."""

    def __init__(self, latest: AdoptionCheck | None = None) -> None:
        self.latest = latest or checked("ASK", "비교 결과 없음")
        self.save_calls: list[AdoptionTarget] = []
        self.records: dict[str, AdoptionTarget] = {}
        self.rejected: list[AdoptionTarget] = []
        # 확인한 뒤 저장하기 전에 바뀔 내용
        self.changed_before_save: AdoptionCheck | None = None
        self.fail_after_recording = False

    def check(self, s: State) -> AdoptionCheck:
        if self.latest["result"] == "ASK" and s.get("answers"):
            return {**self.latest, "result": "ADOPTED"}
        return self.latest

    def save(self, target: AdoptionTarget) -> None:
        self.save_calls.append(target)
        if target["approval"] and target["approval"]["decision"] == "reject":
            self.rejected.append(target)
            return
        if self.changed_before_save:
            self.latest, self.changed_before_save = self.changed_before_save, None
        now, approval = self.latest, target["approval"]
        same = (
            now["evaluation_id"] == target["evaluation_id"]
            and now["sha256"] == target["sha256"]
            and now["basis_sha256"] == target["basis_sha256"]
        )
        if now["result"] == "BLOCK" or not same or (now["result"] == "ASK" and not approval):
            raise RetryableError("확인한 뒤 내용이 바뀜")
        key = approval["target"] if approval else target["evaluation_id"]
        # 같은 승인을 다시 기록하면 번호와 시각이 모두 같아야 한다
        assert self.records.setdefault(key, target) == target
        if self.fail_after_recording:
            self.fail_after_recording = False
            raise RetryableError("기록한 직후 끊김")


def test_normal_til_is_adopted_without_waiting() -> None:
    store = Adoptions(checked("ADOPTED"))
    run = Run(check_adoption=store.check, save_adoption=store.save).start()
    assert run.calls[:4] == ["A01", "P01", "P02", "P04"]
    assert store.save_calls == [
        {
            "run_id": "run-1",
            "normalized_ref": "TIL-DOC-001@1",
            "evaluation_id": "til-ev-1",
            "sha256": TIL_SHA256,
            "basis_sha256": BASIS,
            "basis": None,
            "approval": None,
        }
    ]
    assert (run.state["til_status"], run.state["til_adoption"]) == ("READY", "ADOPTED")
    assert run.state["til_evaluation_id"] == "til-ev-1"
    assert run.waiting["stage"] == "H02" and run.state["answers"] == []


@pytest.mark.parametrize("reason", ["누락 의심", "비교 불확실", "비교 결과 없음"])
def test_til_that_needs_a_person_waits_before_p04(reason: str) -> None:
    run = Run(check_adoption=lambda s: checked("ASK", reason)).start()
    assert (run.status, run.calls[-1]) == ("HELD", "P02")
    assert (run.state["til_status"], run.state["til_adoption"]) == ("READY", "ASK")
    waiting = run.waiting
    assert (waiting["stage"], waiting["reason"]) == ("H00", reason)
    for part in ("run-1", "TIL-DOC-001@1", "til-ev-1", TIL_SHA256, BASIS):
        assert part in waiting["request_id"]
    run.app.invoke(None, run.config)  # 일반 재개
    assert (run.status, run.calls[-1]) == ("HELD", "P02")


def test_approved_til_is_checked_again_and_used_once() -> None:
    store = Adoptions()
    run = Run(check_adoption=store.check, save_adoption=store.save).start()
    answer, waiting = run.answer(decision="approve"), run.waiting
    run.resume(answer)
    assert run.calls.count("P02") == run.calls.count("P04") == 1
    assert run.state["til_adoption"] == "ADOPTED"
    (record,) = run.state["answers"]
    assert list(store.records) == [answer["request_id"]] == [record["target"]]
    (target,) = store.save_calls
    assert (target["evaluation_id"], target["approval"]) == ("til-ev-1", record)
    assert target["basis_sha256"] == waiting["basis_sha256"] == BASIS
    assert (record["answered_by"], record["role"]) == ("u1", "ADMIN")
    # TIL 승인이 콘티나 영상에 대한 답으로 남지 않는다
    assert "decision" not in run.state and "feedback" not in run.state
    run.resume(answer)  # 같은 답을 두 번 보냄
    assert run.waiting["stage"] == "H02" and run.waiting["error"]
    assert run.calls.count("P04") == len(store.records) == len(run.state["answers"]) == 1


def test_rejected_til_keeps_the_reason_and_ends() -> None:
    store = Adoptions()
    run = Run(check_adoption=store.check, save_adoption=store.save).start()
    answer = run.answer(decision="reject", feedback="조건이 빠짐")
    run.resume(answer)
    assert (run.status, run.state["til_adoption"]) == ("DISCARDED", "REJECTED")
    (record,) = run.state["answers"]
    assert (record["stage"], record["decision"], record["feedback"]) == (
        *("H00", "reject"),
        "조건이 빠짐",
    )
    run.resume({**answer, "decision": "approve"})  # 끝난 뒤 온 답
    assert run.calls == ["A01", "P01", "P02"] and store.records == {}
    ((target,), status) = store.rejected, run.status
    assert (target["approval"], status) == (record, "DISCARDED")
    assert (target["evaluation_id"], target["basis_sha256"]) == ("til-ev-1", BASIS)


def test_wrong_til_answer_is_asked_again() -> None:
    store = Adoptions()
    run = Run(check_adoption=store.check, save_adoption=store.save).start()
    good = run.answer(decision="approve")
    for bad, message in (
        ("approve", "요청에 대한 답"),
        ({**good, "request_id": "other"}, "요청에 대한 답"),
        ({**good, "reviewer_id": " "}, "누가"),
        ({**good, "decision": "discard"}, "가능한 답"),
        ({**good, "role": "USER"}, "권한"),
        ({**good, "role": None}, "권한"),
        ({**good, "decision": "reject", "role": "USER", "feedback": "이유"}, "권한"),
        ({**good, "decision": "reject"}, "이유"),
        ({**good, "decision": "reject", "feedback": " "}, "이유"),
    ):
        run.resume(bad)
        assert run.waiting["stage"] == "H00" and message in run.waiting["error"]
        assert (run.status, run.calls[-1]) == ("HELD", "P02")
    assert store.save_calls == [] and run.state["answers"] == []
    run.resume(good)
    assert run.calls.count("P04") == 1 and run.state["answer_error"] == ""


BLOCKED = [
    checked("BLOCK", "공유 금지"),
    checked("ADOPTED", sha256="b" * 64),
    checked("ASK", sha256="b" * 64),
    checked("ADOPTED", sha256=""),
    checked("ADOPTED", evaluation_id=""),
    checked("ADOPTED", basis_sha256=""),
    checked("ADOPTED", basis_sha256="A" * 64),
    checked("ASK", basis_sha256="근거"),
]


@pytest.mark.parametrize("found", BLOCKED)
@pytest.mark.parametrize("approved", [False, True])
def test_blocked_til_never_reaches_p04(found: AdoptionCheck, approved: bool) -> None:
    store = Adoptions()
    if not approved:
        store.latest = found
    run = Run(check_adoption=store.check, save_adoption=store.save).start()
    if approved:
        store.latest = found
        run.resume(run.answer(decision="approve"))
    assert (run.status, run.state["til_adoption"]) == ("HELD", "BLOCK")
    assert run.calls == ["A01", "P01", "P02"] and run.state["til_reason"]
    assert not run.app.get_state(run.config).next
    assert store.save_calls == [] and store.records == {}


@pytest.mark.parametrize(
    "saved",
    [{}, *({"til_sha256": v} for v in (None, "", "a" * 63, "A" * 64, "g" * 64, "a" * 64 + "\n"))],
)
def test_wrong_hash_from_p02_is_blocked_before_any_check(saved: Update) -> None:
    run = Run(
        P02=lambda s: {"til_status": "READY", "normalized_ref": "TIL-DOC-001@1", **saved},
        check_adoption=lambda s: pytest.fail("확인하면 안 된다"),
        save_adoption=lambda target: pytest.fail("저장하면 안 된다"),
    ).start()
    assert (run.status, run.state["til_adoption"], run.calls[-1]) == ("HELD", "BLOCK", "P02")
    assert run.state["til_reason"]


@pytest.mark.parametrize("verdict", ["ADOPTED", "ASK"])
def test_reevaluated_til_is_asked_again(verdict: Literal["ADOPTED", "ASK"]) -> None:
    found = iter(
        [
            checked("ASK", "비교 결과 없음"),
            checked(verdict, evaluation_id="til-ev-2"),
            checked("ADOPTED", evaluation_id="til-ev-2"),
        ]
    )
    saved: list[AdoptionTarget] = []
    run = Run(check_adoption=lambda s: next(found), save_adoption=saved.append).start()
    old = run.answer(decision="approve")
    run.resume(old)
    assert (run.status, run.waiting["stage"], run.calls[-1]) == ("HELD", "H00", "P02")
    assert run.waiting["evaluation_id"] == "til-ev-2"
    assert run.waiting["request_id"] != old["request_id"]
    assert saved == []  # 이전 평가의 승인으로 새 평가를 채택했다고 남기지 않는다
    run.resume(old)  # 이전 평가를 보고 한 답
    assert run.waiting["error"] and "P04" not in run.calls and saved == []
    new = run.answer(decision="approve")
    run.resume(new)
    assert run.calls.count("P04") == 1
    (target,) = saved
    assert target["approval"] and target["approval"]["target"] == new["request_id"]
    assert target["evaluation_id"] == "til-ev-2"


def test_reevaluation_just_before_saving_is_asked_again() -> None:
    store = Adoptions()
    run = Run(check_adoption=store.check, save_adoption=store.save).start()
    store.changed_before_save = checked("ASK", evaluation_id="til-ev-2")
    old = run.answer(decision="approve")
    with pytest.raises(RetryableError):
        run.resume(old)
    assert (run.status, run.calls[-1], store.records) == ("FAILED", "P02", {})
    run.app.invoke(None, run.config)  # 이어서 실행하면 확인부터 다시 한다
    assert (run.status, run.waiting["evaluation_id"]) == ("HELD", "til-ev-2")
    assert store.records == {} and len(store.save_calls) == 1
    run.resume(old)
    assert run.waiting["error"] and store.records == {}
    run.resume(run.answer(decision="approve"))
    assert [row["evaluation_id"] for row in store.records.values()] == ["til-ev-2"]
    assert run.calls.count("P04") == 1


@pytest.mark.parametrize(
    "changed", [checked("BLOCK", "공유 금지"), checked("ASK", sha256="b" * 64)]
)
@pytest.mark.parametrize("first", ["ADOPTED", "ASK"])
def test_block_just_before_saving_leaves_no_record(
    first: Literal["ADOPTED", "ASK"], changed: AdoptionCheck
) -> None:
    store = Adoptions(checked(first))
    store.changed_before_save = changed
    run = Run(check_adoption=store.check, save_adoption=store.save)
    with pytest.raises(RetryableError):
        run.start()
        run.resume(run.answer(decision="approve"))
    assert (run.status, store.records) == ("FAILED", {})
    run.app.invoke(None, run.config)
    assert (run.status, run.state["til_adoption"]) == ("HELD", "BLOCK")
    assert run.calls == ["A01", "P01", "P02"] and store.records == {}


# 평가 ID와 정제본 해시는 그대로이고 확인한 근거만 바뀐 경우. 앞이 관리자가 본 것이다
BASIS_CHANGES = [
    pytest.param(
        checked("ASK", "비교 결과 없음", basis_sha256="0" * 64),
        checked("ASK", "누락 의심", basis_sha256="1" * 64),
        id="비교가 없다가 생김",
    ),
    pytest.param(
        checked("ASK", "누락 의심", basis_sha256="1" * 64),
        checked("ASK", "누락 의심", basis_sha256="2" * 64),
        id="다른 비교 기록으로 바뀜",
    ),
    pytest.param(
        checked("ASK", "누락 의심", basis_sha256="2" * 64),
        checked("ASK", "누락 의심", basis_sha256="3" * 64),
        id="공유를 다시 확인함",
    ),
    pytest.param(
        checked("ASK", "비교 결과 없음", basis_sha256="0" * 64),
        checked("ADOPTED", basis_sha256="4" * 64),
        id="비교를 통과함",
    ),
]


@pytest.mark.parametrize(("seen", "changed"), BASIS_CHANGES)
@pytest.mark.parametrize("before_save", [False, True])
def test_changed_basis_is_asked_again(
    seen: AdoptionCheck, changed: AdoptionCheck, before_save: bool
) -> None:
    store = Adoptions(seen)
    run = Run(check_adoption=store.check, save_adoption=store.save).start()
    old = run.answer(decision="approve")
    if before_save:
        store.changed_before_save = changed
        with pytest.raises(RetryableError):
            run.resume(old)
        assert (run.status, store.records) == ("FAILED", {})
        run.app.invoke(None, run.config)
    else:
        store.latest = changed
        run.resume(old)
    assert len(store.save_calls) == before_save and store.records == {}
    assert (run.status, run.waiting["stage"], run.calls[-1]) == ("HELD", "H00", "P02")
    assert run.waiting["basis_sha256"] == changed["basis_sha256"]
    assert run.waiting["request_id"] != old["request_id"]
    run.resume(old)  # 이전 근거를 보고 한 답
    assert run.waiting["error"] and "P04" not in run.calls and store.records == {}
    new = run.answer(decision="approve")
    run.resume(new)  # 근거가 그대로면 승인한 대로 한 번만 채택한다
    ((key, target),) = store.records.items()
    assert (key, target["basis_sha256"]) == (new["request_id"], changed["basis_sha256"])
    assert run.calls.count("P04") == 1


def test_automatic_adoption_is_checked_again_when_the_basis_changes_before_saving() -> None:
    store = Adoptions(checked("ADOPTED"))
    store.changed_before_save = checked("ADOPTED", basis_sha256="1" * 64)
    run = Run(check_adoption=store.check, save_adoption=store.save)
    with pytest.raises(RetryableError):
        run.start()
    assert (run.status, run.calls[-1], store.records) == ("FAILED", "P02", {})
    run.app.invoke(None, run.config)
    ((_, target),) = store.records.items()
    assert target["basis_sha256"] == "1" * 64 and run.calls.count("P04") == 1


def test_missing_basis_is_blocked() -> None:
    found: Any = checked("ADOPTED")
    del found["basis_sha256"]
    store = Adoptions(found)
    run = Run(check_adoption=store.check, save_adoption=store.save).start()
    assert (run.status, run.state["til_adoption"], store.save_calls) == ("HELD", "BLOCK", [])


def test_repeated_approval_does_not_answer_the_next_question() -> None:
    reasons = iter(["비교 결과 없음", "누락 의심"])
    run = Run(check_adoption=lambda s: checked("ASK", next(reasons))).start()
    answer = run.answer(decision="approve")
    run.resume(answer)
    assert run.waiting["reason"] == "누락 의심"
    run.resume(answer)
    assert run.waiting["error"] and len(run.state["answers"]) == 1


def test_rebuilt_graph_continues_after_an_error_right_after_recording() -> None:
    store, saver = Adoptions(), InMemorySaver()
    first = Run(check_adoption=store.check, save_adoption=store.save, saver=saver).start()
    store.fail_after_recording = True
    second = Run(
        check_adoption=store.check, save_adoption=store.save, saver=saver
    )  # 프로그램을 다시 켬
    with pytest.raises(RetryableError):
        second.resume(second.answer(decision="approve"))
    assert (second.status, second.calls, len(store.records)) == ("FAILED", [], 1)
    third = Run(check_adoption=store.check, save_adoption=store.save, saver=saver)
    third.app.invoke(None, third.config)
    assert third.waiting["stage"] == "H02"
    assert third.calls.count("P04") == len(store.records) == len(third.state["answers"]) == 1
    assert first.calls == ["A01", "P01", "P02"] and "P02" not in third.calls


def test_same_result_twice_is_fine_but_a_different_one_stops() -> None:
    first = {"a": result("a", 80)}
    assert merge_results(first, first) == first
    with pytest.raises(ManualRequiredError):
        merge_results(first, {"a": result("a", 79)})


def test_missing_node_is_reported() -> None:
    with pytest.raises(ValueError, match="A01"):
        build_graph(
            {name: lambda s: {} for name in NODES if name != "A01"},
            judge=lambda s, key, row: "PASS",
            can_override=lambda s, key: True,
            can_produce=lambda s: True,
            reevaluated=lambda s: {},
            check_adoption=lambda s: checked("ADOPTED"),
            save_adoption=lambda target: None,
            checkpointer=InMemorySaver(),
        )
