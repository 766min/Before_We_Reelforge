"""StoryboardSelection 단위 검사 및 PostgreSQL 영속 그래프 통합 검사."""

import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver

from adapters import migrate, run_records, storyboards
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.notifier import Notifier
from ports.storyboards import StoredEvaluation, StoredStoryboard
from reelforge import runs
from reelforge.contracts.documents import DocumentRef
from reelforge.evaluation import (
    EvaluationFindings,
    Evidence,
    Finding,
    FindingLocation,
    StoryboardIdentity,
)
from reelforge.evaluation.domain import ImprovementRequest
from reelforge.evaluation.persona import (
    IndependentInput,
    Observation,
    PersonaEvent,
    evaluate,
)
from reelforge.graph import NODES, Node, aggregate, build_graph
from reelforge.state import AdoptionCheck, Input, Result, State
from reelforge.storyboard_selection import StoryboardSelection
from storyboard.pilot import PilotInput, Storyboard, to_saved

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")

TIL = DocumentRef(document_id="TIL-DOC-001", version=1)
_DOC = Path(__file__).parents[1] / "docs/storyboard/파일럿_콘티_입출력예시.md"
_INPUT, _OUTPUT = (
    text.replace("til-docker-volume@1", TIL.key)
    for text in re.findall(r"```json\n(.*?)\n```", _DOC.read_text(encoding="utf-8"), re.S)[:2]
)
SOURCE = PilotInput.model_validate_json(_INPUT)
FACTS = [source.ref for source in SOURCE.sources]
ALL_YES = dict.fromkeys("Q1 Q2 Q3 Q4 Q5 speaker evidence template screen_match".split(), "YES")


class _SilentNotifier(Notifier):
    def send(self, text: str) -> None:
        return None


def _areas(total: int) -> dict[str, int]:
    """evidence_points=10 고정으로 0~100 총점을 만족하는 영역 점수."""
    left = total - 10
    facts_extra = min(25, max(0, left))
    left -= facts_extra
    flow = min(25, max(0, left))
    left -= flow
    visual = min(20, max(0, left))
    left -= visual
    persona = min(10, max(0, left))
    left -= persona
    common = min(10, max(0, left))
    return {
        "facts": 10 + facts_extra,
        "flow": flow,
        "visual": visual,
        "persona": persona,
        "common": common,
    }


def _stored_board(
    candidate_id: str = "cand-a",
    version: int = 1,
    *,
    status: str = "STORED",
    drive_file_id: str | None = "drv-1",
    til_version: str = TIL.key,
    release: str = "CLEAR",
) -> StoredStoryboard:
    return StoredStoryboard(
        candidate_id=candidate_id,
        version=version,
        content_sha256="a" * 64,
        status=status,  # type: ignore[arg-type]
        drive_file_id=drive_file_id,
        til_version=til_version,
        release=release,  # type: ignore[arg-type]
    )


def _stored_eval(
    evaluation_id: str = "ev-1",
    *,
    run_id: str = "run-1",
    candidate_id: str = "cand-a",
    version: int = 1,
    til_version: str = TIL.key,
    total: int = 85,
    decision: str = "PASS",
    areas: dict[str, int] | None = None,
    gates: dict[str, str] | None = None,
    fabricated_experience: bool = False,
    fact_reversal: bool = False,
    evaluator: str = "judge",
    rubric_version: str = "v2",
    selection_policy_version: str = "p1",
    persona_version: str = "doldori@1",
    template_version: str = "1.0",
) -> StoredEvaluation:
    return StoredEvaluation(
        evaluation_id=evaluation_id,
        request_id=f"req-{evaluation_id}",
        run_id=run_id,
        candidate_id=candidate_id,
        version=version,
        til_version=til_version,
        persona_version=persona_version,
        template_version=template_version,
        rubric_version=rubric_version,
        selection_policy_version=selection_policy_version,
        evaluator=evaluator,
        total=total,
        decision=decision,  # type: ignore[arg-type]
        areas=_areas(total) if areas is None else areas,
        evidence_points=10,
        gates=dict(ALL_YES if gates is None else gates),
        fabricated_experience=fabricated_experience,
        fact_reversal=fact_reversal,
        findings=[],
        requests=[],
    )


def _row(
    evaluation_id: str = "ev-1",
    *,
    candidate_id: str = "cand-a",
    revision: int = 1,
    score: int | None = 85,
    verdict: str = "SCORED",
) -> Result:
    return {
        "candidate_id": candidate_id,
        "revision": revision,
        "score": score,
        "verdict": verdict,  # type: ignore[typeddict-item]
        "evaluation_id": evaluation_id,
    }


def _selection(
    boards: dict[tuple[str, int], StoredStoryboard],
    evals: dict[str, StoredEvaluation],
    latest: dict[tuple[str, int], StoredEvaluation | None] | None = None,
    **kwargs: Any,
) -> StoryboardSelection:
    latest_map = (
        {(ev.candidate_id, ev.version): ev for ev in evals.values()} if latest is None else latest
    )
    defaults: dict[str, Any] = {"expected_rubric": "v2", "expected_policy": "p1"}
    options: dict[str, Any] = (
        defaults
        | {
            "scored_evaluation_counts": lambda cid: {
                ver: sum(
                    ev.candidate_id == cid and ev.version == ver and ev.decision != "HOLD"
                    for ev in evals.values()
                )
                for ver in {ev.version for ev in evals.values() if ev.candidate_id == cid}
            }
        }
        | kwargs
    )
    return StoryboardSelection(
        read_board=lambda cid, ver: boards.get((cid, ver)),
        read_evaluation=evals.get,
        latest_evaluation=lambda cid, ver: latest_map.get((cid, ver)),
        **options,
    )


def _base_state(row: Result, **extra: Any) -> State:
    base: State = {
        "run_id": "run-1",
        "dedup_key": "dedup-1",
        "config_rev": "1",
        "topic_id": "volume",
        "source_refs": ["upload/S01@r1"],
        "normalized_ref": TIL.key,
        "til_adoption": "ADOPTED",
        "expected": ["k1"],
        "results": {"k1": row},
        "selected_id": "k1",
    }
    return cast(State, {**base, **extra})


# ---- 순수 단위 검사 ----


@pytest.mark.parametrize(("total", "decision"), [(85, "PASS"), (72, "REVISE"), (55, "EXCLUDE")])
def test_judge_returns_verified_decision(total: int, decision: str) -> None:
    board = _stored_board()
    ev = _stored_eval(total=total, decision=decision)
    sel = _selection({("cand-a", 1): board}, {"ev-1": ev})
    row = _row(score=total)
    assert sel.judge(_base_state(row), "k1", row) == decision


@pytest.mark.parametrize(
    ("row", "board", "ev"),
    [
        (_row(evaluation_id=""), _stored_board(), _stored_eval()),
        (_row(verdict="HOLD", score=None), _stored_board(), _stored_eval()),
        (_row(), None, _stored_eval()),
        (_row(), _stored_board(), None),
        (_row(), _stored_board(status="RESERVED"), _stored_eval()),
        (_row(), _stored_board(drive_file_id=None), _stored_eval()),
        (_row(), _stored_board(), _stored_eval(run_id="other-run")),
        (_row(revision=2), _stored_board(version=2), _stored_eval(version=1)),
        (_row(score=90), _stored_board(), _stored_eval(total=85)),
        (_row(), _stored_board(til_version="TIL-DOC-001@2"), _stored_eval()),
        (_row(score=70), _stored_board(), _stored_eval(total=70, decision="PASS")),
        (
            _row(score=70),
            _stored_board(),
            _stored_eval(total=70, decision="HOLD", gates={**ALL_YES, "Q1": "UNKNOWN"}),
        ),
    ],
)
def test_judge_rejects_mismatched_or_tampered_records(
    row: Result, board: StoredStoryboard | None, ev: StoredEvaluation | None
) -> None:
    boards = {("cand-a", board.version): board} if board else {}
    evals = {"ev-1": ev} if ev else {}
    sel = _selection(boards, evals)
    with pytest.raises(ManualRequiredError):
        sel.judge(_base_state(row), "k1", row)


def test_aggregate_excludes_blocked_high_score_and_selects_clear_pass() -> None:
    rows = {
        "high": _row("ev-high", candidate_id="high", score=95),
        "low": _row("ev-low", candidate_id="low", score=85),
        "other": _row("ev-other", candidate_id="other", score=82),
    }
    boards = {
        (name, 1): _stored_board(name, release="BLOCK" if name == "high" else "CLEAR")
        for name in rows
    }
    evals = {
        f"ev-{name}": _stored_eval(f"ev-{name}", candidate_id=name, total=row["score"] or 0)
        for name, row in rows.items()
    }
    selection = _selection(boards, evals)
    state = _base_state(rows["high"], expected=list(rows), results=rows, phase="GENERAL")
    update = aggregate(state, selection.judge, selection.can_override)
    assert update["next_action"] == "PRODUCTION_CHECK"
    assert update["selected_id"] == "low"
    assert update["basis"] == "TOP_SCORE"
    assert update["eligible_ids"] == ["low", "other"]


def test_aggregate_excludes_blocked_revise_instead_of_revising() -> None:
    rows = {
        "rev": _row("ev-rev", candidate_id="rev", score=72),
        "ok": _row("ev-ok", candidate_id="ok", score=85),
        "bad": _row("ev-bad", candidate_id="bad", score=55),
    }
    boards = {
        ("rev", 1): _stored_board("rev", release="BLOCK"),
        ("ok", 1): _stored_board("ok", release="CLEAR"),
        ("bad", 1): _stored_board("bad", release="CLEAR"),
    }
    evals = {
        "ev-rev": _stored_eval("ev-rev", candidate_id="rev", total=72, decision="REVISE"),
        "ev-ok": _stored_eval("ev-ok", candidate_id="ok", total=85, decision="PASS"),
        "ev-bad": _stored_eval("ev-bad", candidate_id="bad", total=55, decision="EXCLUDE"),
    }
    selection = _selection(boards, evals)
    state = _base_state(rows["ok"], expected=list(rows), results=rows, phase="GENERAL")
    assert selection.judge(state, "rev", rows["rev"]) == "EXCLUDE"
    update = aggregate(state, selection.judge, selection.can_override)
    assert update["next_action"] == "PRODUCTION_CHECK"
    assert update["selected_id"] == "ok"
    assert update["basis"] == "SINGLE_PASS"


def test_aggregate_stops_on_unknown_pass_candidate() -> None:
    rows = {
        "high": _row("ev-high", candidate_id="high", score=95),
        "low": _row("ev-low", candidate_id="low", score=85),
        "other": _row("ev-other", candidate_id="other", score=82),
    }
    boards = {
        (name, 1): _stored_board(name, release="UNKNOWN" if name == "high" else "CLEAR")
        for name in rows
    }
    evals = {
        f"ev-{name}": _stored_eval(f"ev-{name}", candidate_id=name, total=row["score"] or 0)
        for name, row in rows.items()
    }
    selection = _selection(boards, evals)
    state = _base_state(rows["high"], expected=list(rows), results=rows, phase="GENERAL")
    with pytest.raises(ManualRequiredError, match="공유 허용 상태"):
        aggregate(state, selection.judge, selection.can_override)


@pytest.mark.parametrize(
    ("total", "decision", "extra_ev"),
    [
        (85, "PASS", {}),
        (72, "REVISE", {"gates": {**ALL_YES, "Q3": "NO"}}),
        (55, "EXCLUDE", {"fact_reversal": True}),
    ],
)
def test_judge_rejects_invalid_release_for_every_decision(
    total: int, decision: str, extra_ev: dict[str, Any]
) -> None:
    row = _row(score=total)
    sel = _selection(
        {("cand-a", 1): _stored_board(release="INVALID")},
        {"ev-1": _stored_eval(total=total, decision=decision, **extra_ev)},
    )
    with pytest.raises(ManualRequiredError, match="공유 허용 상태"):
        sel.judge(_base_state(row), "k1", row)


@pytest.mark.parametrize(
    ("total", "decision", "extra_ev"),
    [
        (72, "REVISE", {"gates": {**ALL_YES, "Q3": "NO"}}),
        (55, "EXCLUDE", {"fact_reversal": True}),
    ],
)
def test_judge_allows_unknown_release_for_non_pass_decisions(
    total: int, decision: str, extra_ev: dict[str, Any]
) -> None:
    row = _row(score=total)
    sel = _selection(
        {("cand-a", 1): _stored_board(release="UNKNOWN")},
        {"ev-1": _stored_eval(total=total, decision=decision, **extra_ev)},
    )
    assert sel.judge(_base_state(row), "k1", row) == decision


@pytest.mark.parametrize(
    ("ev_kwargs", "sel_kwargs"),
    [
        ({"areas": _areas(84)}, {}),
        ({"rubric_version": "v1"}, {"expected_rubric": "v2", "expected_policy": "p1"}),
    ],
)
def test_judge_still_rejects_tampered_or_mismatched_eval_when_blocked(
    ev_kwargs: dict[str, Any], sel_kwargs: dict[str, Any]
) -> None:
    row = _row(score=85)
    sel = _selection(
        {("cand-a", 1): _stored_board(release="BLOCK")},
        {"ev-1": _stored_eval(total=85, decision="PASS", **ev_kwargs)},
        **sel_kwargs,
    )
    with pytest.raises(ManualRequiredError):
        sel.judge(_base_state(row), "k1", row)


def test_can_override_allows_only_score_shortfall_on_unblocked_latest() -> None:
    board = _stored_board()
    ev = _stored_eval(total=72, decision="REVISE")
    row = _row(score=72)
    check_ok = lambda s, til: til == TIL.key  # noqa: E731
    sel = _selection(
        {("cand-a", 1): board},
        {"ev-1": ev},
        expected_rubric="v2",
        expected_policy="p1",
        check_til=check_ok,
    )
    assert sel.can_override(_base_state(row), "k1") is True
    unknown_sel = _selection(
        {("cand-a", 1): _stored_board(release="UNKNOWN")},
        {"ev-1": ev},
        check_til=check_ok,
    )
    assert unknown_sel.can_override(_base_state(row), "k1") is True
    assert unknown_sel.can_produce(_base_state(row)) is False
    unknown_pass = _selection(
        {("cand-a", 1): _stored_board(release="UNKNOWN")},
        {"ev-1": _stored_eval(total=85, decision="PASS")},
        check_til=check_ok,
    )
    assert unknown_pass.can_produce(_base_state(_row(score=85))) is False

    cases: list[
        tuple[StoredStoryboard, StoredEvaluation, dict[Any, Any] | None, dict[str, Any]]
    ] = [
        (
            board,
            _stored_eval(total=72, decision="REVISE", gates={**ALL_YES, "Q1": "NO"}),
            None,
            {},
        ),
        (
            board,
            _stored_eval(total=72, decision="HOLD", gates={**ALL_YES, "Q1": "UNKNOWN"}),
            None,
            {},
        ),
        (board, _stored_eval(total=72, decision="EXCLUDE", fabricated_experience=True), None, {}),
        (board, _stored_eval(total=72, decision="EXCLUDE", fact_reversal=True), None, {}),
        (_stored_board(release="BLOCK"), ev, None, {}),
        (_stored_board(release="INVALID"), ev, None, {}),
        (board, ev, {("cand-a", 1): None}, {}),
        (board, ev, {("cand-a", 1): _stored_eval("ev-new", total=72, decision="REVISE")}, {}),
        (board, ev, None, {"check_til": None}),
        (board, ev, None, {"check_til": lambda s, til: False}),
        (board, ev, None, {"expected_rubric": "v3"}),
        (board, ev, None, {"expected_policy": "p2"}),
    ]
    for bad_board, bad_ev, latest, kwargs in cases:
        bad_sel = _selection(
            {("cand-a", 1): bad_board},
            {"ev-1": bad_ev},
            latest,
            **{"check_til": check_ok, **kwargs},
        )
        assert bad_sel.can_override(_base_state(row), "k1") is False

    pass_row = _row(score=85)
    pass_sel = _selection(
        {("cand-a", 1): board},
        {"ev-1": _stored_eval(total=85, decision="PASS")},
        check_til=check_ok,
    )
    assert pass_sel.can_override(_base_state(pass_row), "k1") is False


def test_can_produce_checks_latest_pass_clear_and_adoption() -> None:
    board = _stored_board()
    ev = _stored_eval(total=85, decision="PASS")
    row = _row(score=85)
    check_ok = lambda s, til: til == TIL.key  # noqa: E731
    sel = _selection(
        {("cand-a", 1): board},
        {"ev-1": ev},
        expected_rubric="v2",
        expected_policy="p1",
        check_til=check_ok,
    )
    assert sel.can_produce(_base_state(row)) is True
    assert sel.can_produce(_base_state(row, til_adoption="ASK")) is False
    assert sel.can_produce(_base_state(row, selected_id="missing")) is False

    tampered = StoredEvaluation(**{**ev.__dict__, "areas": _areas(84)})
    cases: list[
        tuple[StoredStoryboard, StoredEvaluation, dict[Any, Any] | None, dict[str, Any]]
    ] = [
        (_stored_board(release="BLOCK"), ev, None, {}),
        (_stored_board(release="UNKNOWN"), ev, None, {}),
        (board, ev, {("cand-a", 1): None}, {}),
        (board, ev, {("cand-a", 1): _stored_eval("ev-new", total=85, decision="PASS")}, {}),
        (board, _stored_eval(evaluator=" "), None, {}),
        (board, _stored_eval(rubric_version=""), None, {}),
        (board, ev, None, {"expected_rubric": "v3"}),
        (board, ev, None, {"expected_policy": "p2"}),
        (
            board,
            _stored_eval(total=85, decision="REVISE", gates={**ALL_YES, "Q1": "NO"}),
            None,
            {},
        ),
        (board, tampered, None, {}),
        (board, ev, None, {"check_til": None}),
        (board, ev, None, {"check_til": lambda s, til: False}),
    ]
    for bad_board, bad_ev, latest, kwargs in cases:
        bad_sel = _selection(
            {("cand-a", 1): bad_board},
            {"ev-1": bad_ev},
            latest,
            **{"check_til": check_ok, **kwargs},
        )
        assert bad_sel.can_produce(_base_state(row)) is False


def test_check_til_is_required_and_fails_closed() -> None:
    board = _stored_board()
    pass_ev = _stored_eval(total=85, decision="PASS")
    pass_row = _row(score=85)
    revise_ev = _stored_eval(total=72, decision="REVISE")
    revise_row = _row(score=72)

    assert (
        _selection({("cand-a", 1): board}, {"ev-1": pass_ev}).can_produce(_base_state(pass_row))
        is False
    )
    assert (
        _selection({("cand-a", 1): board}, {"ev-1": revise_ev}).can_override(
            _base_state(revise_row), "k1"
        )
        is False
    )

    assert (
        _selection(
            {("cand-a", 1): board}, {"ev-1": pass_ev}, check_til=lambda s, til: False
        ).can_produce(_base_state(pass_row))
        is False
    )
    assert (
        _selection(
            {("cand-a", 1): board}, {"ev-1": revise_ev}, check_til=lambda s, til: False
        ).can_override(_base_state(revise_row), "k1")
        is False
    )

    assert (
        _selection(
            {("cand-a", 1): board}, {"ev-1": pass_ev}, check_til=lambda s, til: til == TIL.key
        ).can_produce(_base_state(pass_row))
        is True
    )
    assert (
        _selection(
            {("cand-a", 1): board}, {"ev-1": revise_ev}, check_til=lambda s, til: til == TIL.key
        ).can_override(_base_state(revise_row), "k1")
        is True
    )


@pytest.mark.parametrize("change", ["block", "new_evaluation"])
def test_override_rechecks_board_and_evaluation_after_til_check(change: str) -> None:
    boards = {("cand-a", 1): _stored_board()}
    ev = _stored_eval(total=72, decision="REVISE")
    latest: dict[tuple[str, int], StoredEvaluation | None] = {("cand-a", 1): ev}

    def check_til(s: State, til: str) -> bool:
        if change == "block":
            boards[("cand-a", 1)] = _stored_board(release="BLOCK")
        else:
            latest[("cand-a", 1)] = _stored_eval("ev-2", total=85)
        return True

    selection = _selection(boards, {"ev-1": ev}, latest, check_til=check_til)
    assert selection.can_override(_base_state(_row(score=72)), "k1") is False


def test_reevaluation_carries_all_scored_count_from_ledger() -> None:
    old = _stored_eval(total=85)
    newest = _stored_eval("ev-3", total=82)
    selection = _selection(
        {("cand-a", 1): _stored_board()},
        {"ev-1": old},
        {("cand-a", 1): newest},
        scored_evaluation_counts=lambda cid: {1: 3},
    )
    found = selection.reevaluated(_base_state(_row(score=85)))
    assert next(iter(found.values()))["scored_evaluation_counts"] == {1: 3}


def test_pending_latest_request_stops_reaggregation() -> None:
    board_a = _stored_board()
    ev_a = _stored_eval(total=85)
    only_pending = _selection(
        {("cand-a", 1): board_a},
        {"ev-1": ev_a},
        {("cand-a", 1): None},
        scored_evaluation_counts=lambda cid: {1: 1},
    )
    state_a = _base_state(_row(score=85))
    assert only_pending.reevaluated(state_a) == {}
    assert only_pending.can_produce(state_a) is False
    assert only_pending.can_override(state_a, "k1") is False

    hidden_before_pending = _selection(
        {("cand-a", 1): board_a},
        {"ev-1": ev_a},
        {("cand-a", 1): None},
        scored_evaluation_counts=lambda cid: {1: 2},
    )
    assert hidden_before_pending.reevaluated(state_a) == {}
    about_to_write = cast(State, {**state_a, "next_action": "NEW_MASTER"})
    for waiting in (only_pending, hidden_before_pending):
        with pytest.raises(RetryableError, match="기다리고"):
            waiting.reevaluated(about_to_write)
    with pytest.raises(RetryableError, match="다시 집계"):
        hidden_before_pending.judge(state_a, "k1", _row(score=85))
    # 최신 평가가 그대로인데 원장에만 평가가 더 있으면 기다려도 풀리지 않는다
    mismatched = _selection(
        {("cand-a", 1): board_a},
        {"ev-1": ev_a},
        scored_evaluation_counts=lambda cid: {1: 2},
    )
    with pytest.raises(ManualRequiredError, match="체크포인트에 없는 이전 평가"):
        mismatched.reevaluated(state_a)
    with pytest.raises(ManualRequiredError, match="체크포인트에 없는 평가"):
        mismatched.judge(state_a, "k1", _row(score=85))

    board_b = _stored_board(candidate_id="cand-b")
    ev_b = _stored_eval("ev-b1", candidate_id="cand-b", total=82)
    ev_a2 = _stored_eval("ev-2", total=88)
    partial_pending = _selection(
        {("cand-a", 1): board_a, ("cand-b", 1): board_b},
        {"ev-1": ev_a, "ev-b1": ev_b},
        {("cand-a", 1): ev_a2, ("cand-b", 1): None},
    )
    state_ab = _base_state(
        _row(score=85),
        expected=["k1", "k2"],
        results={
            "k1": _row(score=85),
            "k2": _row("ev-b1", candidate_id="cand-b", score=82),
        },
    )
    with pytest.raises(RetryableError, match="기다리고"):
        partial_pending.reevaluated(state_ab)


def test_production_rechecks_ledger_after_til_check() -> None:
    board = _stored_board()
    ev = _stored_eval(total=85)
    counts = {1: 1}

    def check_til(s: State, til: str) -> bool:
        counts[1] = 2
        return True

    selection = _selection(
        {("cand-a", 1): board},
        {"ev-1": ev},
        check_til=check_til,
        scored_evaluation_counts=lambda cid: counts.copy(),
    )
    assert selection.can_produce(_base_state(_row(score=85))) is False


def test_override_rechecks_ledger_after_til_check() -> None:
    ev = _stored_eval(total=72, decision="REVISE")
    counts = {1: 1}

    def check_til(s: State, til: str) -> bool:
        counts[1] = 2
        return True

    selection = _selection(
        {("cand-a", 1): _stored_board()},
        {"ev-1": ev},
        check_til=check_til,
        scored_evaluation_counts=lambda cid: counts.copy(),
    )
    assert selection.can_override(_base_state(_row(score=72)), "k1") is False


@pytest.mark.parametrize(
    ("ev_kwargs", "sel_kwargs"),
    [
        ({"rubric_version": ""}, {}),
        ({"rubric_version": " "}, {}),
        ({"selection_policy_version": ""}, {}),
        ({"selection_policy_version": " "}, {}),
        ({"rubric_version": "v1"}, {"expected_rubric": "v2", "expected_policy": "p1"}),
        ({"selection_policy_version": "p0"}, {"expected_rubric": "v2", "expected_policy": "p1"}),
    ],
)
def test_judge_rejects_empty_or_mismatched_versions(
    ev_kwargs: dict[str, Any], sel_kwargs: dict[str, Any]
) -> None:
    board = _stored_board()
    ev = _stored_eval(total=85, decision="PASS", **ev_kwargs)
    row = _row(score=85)
    sel = _selection({("cand-a", 1): board}, {"ev-1": ev}, **sel_kwargs)
    with pytest.raises(ManualRequiredError, match="버전"):
        sel.judge(_base_state(row), "k1", row)


@pytest.mark.parametrize(("total", "decision"), [(95, "PASS"), (72, "REVISE")])
@pytest.mark.parametrize(
    ("ev_kwargs", "sel_kwargs"),
    [
        ({"rubric_version": ""}, {}),
        ({"selection_policy_version": ""}, {}),
        ({"rubric_version": "v1"}, {"expected_rubric": "v2", "expected_policy": "p1"}),
        ({"selection_policy_version": "p0"}, {"expected_rubric": "v2", "expected_policy": "p1"}),
    ],
)
def test_reevaluated_rejects_empty_or_mismatched_versions(
    total: int, decision: str, ev_kwargs: dict[str, Any], sel_kwargs: dict[str, Any]
) -> None:
    row = _row(score=85)
    latest = _stored_eval("ev-2", total=total, decision=decision, **ev_kwargs)
    sel = _selection(
        {("cand-a", 1): _stored_board()},
        {"ev-1": _stored_eval(total=85, decision="PASS")},
        {("cand-a", 1): latest},
        **sel_kwargs,
    )
    with pytest.raises(ManualRequiredError, match="버전"):
        sel.reevaluated(_base_state(row))


@pytest.mark.parametrize(
    ("mode", "bad_total", "bad_decision"),
    [("higher_pass", 95, "PASS"), ("revise", 72, "REVISE")],
)
@pytest.mark.parametrize(
    ("rubric_version", "selection_policy_version"),
    [("v1", "p1"), ("v2", "p0")],
)
def test_graph_blocks_mismatched_policy_candidates_at_e02(
    mode: str,
    bad_total: int,
    bad_decision: str,
    rubric_version: str,
    selection_policy_version: str,
) -> None:
    boards = {
        ("cand-a", 1): _stored_board("cand-a", 1),
        ("cand-b", 1): _stored_board("cand-b", 1),
        ("cand-c", 1): _stored_board("cand-c", 1),
    }
    evals = {
        "ev-a": _stored_eval("ev-a", candidate_id="cand-a", total=82, decision="PASS"),
        "ev-b": _stored_eval(
            "ev-b",
            candidate_id="cand-b",
            total=bad_total,
            decision=bad_decision,
            rubric_version=rubric_version,
            selection_policy_version=selection_policy_version,
        ),
        "ev-c": _stored_eval("ev-c", candidate_id="cand-c", total=55, decision="EXCLUDE"),
    }
    rows = {
        "a@1": _row("ev-a", candidate_id="cand-a", score=82),
        "b@1": _row("ev-b", candidate_id="cand-b", score=bad_total),
        "c@1": _row("ev-c", candidate_id="cand-c", score=55),
    }
    sel = _selection(
        boards,
        evals,
        check_til=lambda s, til: til == TIL.key,
        expected_rubric="v2",
        expected_policy="p1",
    )

    state = _base_state(
        rows["a@1"],
        phase="GENERAL",
        expected=["a@1", "b@1", "c@1"],
        results=rows,
        selected_id="",
    )
    with pytest.raises(ManualRequiredError, match="버전"):
        aggregate(state, sel.judge, sel.can_override)

    calls: list[tuple[str, str]] = []
    build = _build_with_selection(sel, rows, calls)
    graph = build(InMemorySaver())
    config: RunnableConfig = {"configurable": {"thread_id": f"graph-{mode}"}}
    with pytest.raises(ManualRequiredError, match="버전"):
        graph.invoke(_first_input("run-1"), config=config)

    snap = graph.get_state(config)
    assert snap.next == ("E02",)
    assert not snap.values.get("selected_id")
    assert [c for c in calls if c[0] == "P04"] == [("P04", "")]
    assert [c for c in calls if c[0] == "P05"] == []
    assert [c for c in calls if c[0] == "M01"] == []


def test_reevaluated_detects_new_scored_and_hold_and_blocks_mismatch() -> None:
    row = _row(score=90)
    unchanged = _selection({("cand-a", 1): _stored_board()}, {"ev-1": _stored_eval(total=90)})
    assert unchanged.reevaluated(_base_state(row)) == {}

    new_ev = _stored_eval("ev-2", total=75, decision="REVISE")
    changed = _selection(
        {("cand-a", 1): _stored_board()},
        {"ev-1": _stored_eval(total=90)},
        {("cand-a", 1): new_ev},
    )
    found = changed.reevaluated(_base_state(row))
    assert list(found.values()) == [
        {
            "candidate_id": "cand-a",
            "revision": 1,
            "score": 75,
            "verdict": "SCORED",
            "evaluation_id": "ev-2",
            "scored_evaluation_counts": {1: 1},
        }
    ]

    hold_ev = _stored_eval("ev-3", total=75, decision="HOLD", gates={**ALL_YES, "Q1": "UNKNOWN"})
    held = _selection(
        {("cand-a", 1): _stored_board()},
        {"ev-1": _stored_eval(total=90)},
        {("cand-a", 1): hold_ev},
    )
    (hold_row,) = held.reevaluated(_base_state(row)).values()
    assert (hold_row["verdict"], hold_row["score"], hold_row["evaluation_id"]) == (
        "HOLD",
        None,
        "ev-3",
    )

    for bad in (
        _stored_eval("ev-2", run_id="other"),
        _stored_eval("ev-2", til_version="TIL-DOC-001@2"),
        _stored_eval("ev-old", total=75, decision="REVISE"),
    ):
        bad_sel = _selection(
            {("cand-a", 1): _stored_board()},
            {"ev-1": _stored_eval(total=90)},
            {("cand-a", 1): bad},
        )
        with pytest.raises(ManualRequiredError):
            bad_sel.reevaluated(_base_state(row, results={"k0": _row("ev-old"), "k1": row}))


# ---- 실제 PostgreSQL 16 + 영속 PostgresSaver 통합 검사 ----


def _make_board(run_id: str, speaker: str) -> dict[str, Any]:
    raw = json.loads(_OUTPUT) | {"title": f"제목-{speaker}"}
    return to_saved(
        Storyboard.model_validate(raw),
        candidate_id=f"{run_id}-{speaker}",
        version=1,
        speaker_id=speaker,
        persona_version=f"{speaker}@1",
    )


def _store_and_eval(
    run_id: str,
    speaker: str,
    req_id: str,
    eval_id: str,
    total: int,
    *,
    release: str = "CLEAR",
    gates: dict[str, str] | None = None,
    store_board: bool = True,
    save_eval: bool = True,
    rubric_version: str = "v2",
    selection_policy_version: str = "p1",
) -> tuple[str, str]:
    saved = _make_board(run_id, speaker)
    if store_board:
        stored = storyboards.reserve(
            saved,
            run_id=run_id,
            til=TIL,
            facts=FACTS,
            technical_retry_count=0,
            after_evaluation=False,
        )
        storyboards.mark_stored(stored.candidate_id, 1, f"{run_id}-{speaker}-drv")
        if release == "CLEAR":
            with connect() as conn:
                conn.execute(
                    "update storyboard_versions set release = 'CLEAR' where candidate_id = %s",
                    (stored.candidate_id,),
                )
    target = StoryboardIdentity(
        run_id,
        saved["candidate_id"],
        1,
        TIL.key,
        saved["persona_version"],
        saved["template_version"],
        rubric_version,
        selection_policy_version,
    )
    source = SOURCE.model_copy(
        update={"persona": SOURCE.persona.model_copy(update={"speaker_id": speaker})}
    )
    packet = IndependentInput(target, source, saved, author="writer", request_id=req_id)
    storyboards.request_evaluation(packet)
    if save_eval:
        fact = packet.payload()["context"]["sources"][0]
        report = EvaluationFindings(
            PersonaEvent(target, eval_id, "judge", packet.request),
            (
                Evidence(target, fact["ref"], fact["text"]),
                Observation(target, "board:title", saved["title"]),
            ),
            (
                Finding(
                    "F1",
                    FindingLocation("title"),
                    "FACT_ERROR",
                    "high",
                    "제목 확인",
                    "근거 반영",
                    (fact["ref"], "board:title"),
                ),
            ),
            (ImprovementRequest("R1", "F1", "수정", True),),
        )
        result = evaluate(
            packet,
            report,
            expected=packet.request,
            areas=tuple(_areas(total).items()),
            gates=ALL_YES if gates is None else gates,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        )
        storyboards.save_evaluation(result)
    if store_board and release == "BLOCK":
        storyboards.block(saved["candidate_id"], 1)
    return saved["candidate_id"], eval_id


@pytest.fixture
def run_id() -> Iterator[str]:
    migrate.run()
    name = "sel-" + os.urandom(4).hex()
    run_records.set_status(name, "DRAFT")
    yield name
    with connect() as conn:
        for table in ("evaluations", "evaluation_requests", "versions", "candidates"):
            conn.execute(
                f"delete from storyboard_{table} where candidate_id like %s", (f"{name}%",)
            )
        conn.execute("delete from execution_events where run_id = %s", (name,))
        conn.execute("delete from workflow_runs where run_id = %s", (name,))
        for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
            conn.execute(f"delete from {table} where thread_id = %s", (name,))


def _build_with_selection(
    selection: StoryboardSelection,
    results_map: dict[str, Result],
    calls: list[tuple[str, str]],
    *,
    before_check: Any = None,
    before_e02: Any = None,
    master_rows: dict[str, Result] | None = None,
) -> Any:
    def adopt_ok(s: State) -> AdoptionCheck:
        return {
            "result": "ADOPTED",
            "evaluation_id": "til-ev-1",
            "sha256": "0" * 64,
            "basis_sha256": "1" * 64,
            "basis": None,
            "reason": "",
        }

    def p04(s: State) -> dict[str, Any]:
        calls.append(("P04", ""))
        return {"phase": "GENERAL", "expected": list(results_map), "results": results_map}

    def p05(s: State) -> dict[str, Any]:
        calls.append(("P05", ""))
        return (
            {
                "phase": "MASTER",
                "expected": list(master_rows),
                "results": master_rows,
                "master_revision_count": 1,
            }
            if master_rows is not None
            else {}
        )

    def e01(s: State) -> dict[str, Any]:
        calls.append(("E01", ""))
        if before_e02 is not None:
            before_e02()
        return {}

    def reevaluated(s: State) -> dict[str, Result]:
        # E02도 부르므로 콘티를 고른 뒤(CHECK)인지 본다
        if before_check is not None and s.get("selected_id"):
            before_check()
        return selection.reevaluated(s)

    def m01(s: State) -> dict[str, Any]:
        calls.append(("M01", s["selected_id"]))
        return {
            "video_id": "vid-1",
            "video_version": 1,
            "preview_ref": "p",
            "preview_sha256": "2" * 64,
        }

    def h02_stop(s: State) -> dict[str, Any]:
        return {
            "qc": True,
            "caption": "cap",
            "channel_id": "ch",
            "publish_at": "2099-01-01T00:00:00+00:00",
        }

    nodes: dict[str, Node] = {name: (lambda s: {}) for name in NODES}
    nodes["A01"] = lambda s: {"intake": "NEW"}
    nodes["P02"] = lambda s: {
        "normalized_ref": TIL.key,
        "til_status": "READY",
        "til_sha256": "0" * 64,
    }
    nodes["P04"] = p04
    nodes["P05"] = p05
    nodes["E01"] = e01
    nodes["M01"] = m01
    nodes["M03"] = h02_stop

    def build(checkpointer: Any) -> Any:
        return build_graph(
            nodes,
            judge=selection.judge,
            can_override=selection.can_override,
            can_produce=selection.can_produce,
            reevaluated=reevaluated,
            check_adoption=adopt_ok,
            save_adoption=lambda target: None,
            checkpointer=checkpointer,
        )

    return build


def _first_input(run_id: str) -> Input:
    return {
        "run_id": run_id,
        "dedup_key": run_id,
        "config_rev": "1",
        "topic_id": "volume",
        "source_refs": ["upload/S01@r1"],
    }


@needs_db
def test_tie_admin_selection_and_duplicate_reply_with_real_db(run_id: str) -> None:
    cand_a, ev_a = _store_and_eval(run_id, "doldori", f"{run_id}-ra", f"{run_id}-ea", 85)
    cand_b, ev_b = _store_and_eval(run_id, "susung", f"{run_id}-rb", f"{run_id}-eb", 85)
    cand_c, ev_c = _store_and_eval(run_id, "cheong", f"{run_id}-rc", f"{run_id}-ec", 55)
    rows = {
        "a@1": _row(ev_a, candidate_id=cand_a, score=85),
        "b@1": _row(ev_b, candidate_id=cand_b, score=85),
        "c@1": _row(ev_c, candidate_id=cand_c, score=55),
    }
    calls: list[tuple[str, str]] = []
    sel = StoryboardSelection(
        check_til=lambda s, til: til == TIL.key,
        expected_rubric="v2",
        expected_policy="p1",
    )
    build = _build_with_selection(sel, rows, calls)
    notifier = _SilentNotifier()

    waiting = runs.start(_first_input(run_id), build, notifier)
    assert waiting.interrupts and waiting.interrupts[0].value["stage"] == "H01"
    request_id = waiting.interrupts[0].value["request_id"]

    denied = runs.answer(
        run_id,
        {
            "request_id": request_id,
            "decision": "select",
            "selected_id": "b@1",
            "reviewer_id": "user-1",
            "role": "USER",
            "answered_at": "2026-12-28T00:00:00+00:00",
        },
        build,
        notifier,
    )
    assert denied.interrupts[0].value["stage"] == "H01"
    assert [c for c in calls if c[0] == "M01"] == []

    chosen = runs.answer(
        run_id,
        {
            "request_id": request_id,
            "decision": "select",
            "selected_id": "b@1",
            "reviewer_id": "admin-1",
            "role": "ADMIN",
            "answered_at": "2026-12-28T00:01:00+00:00",
        },
        build,
        notifier,
    )
    assert chosen.values["selected_id"] == "b@1"
    assert chosen.values["production"] == "PRODUCE"
    assert [c for c in calls if c[0] == "M01"] == [("M01", "b@1")]

    with pytest.raises(FatalError, match="기다리는 요청"):
        runs.answer(
            run_id,
            {
                "request_id": request_id,
                "decision": "select",
                "selected_id": "a@1",
                "reviewer_id": "admin-1",
                "role": "ADMIN",
                "answered_at": "2026-12-28T00:02:00+00:00",
            },
            build,
            notifier,
        )
    assert [c for c in calls if c[0] == "M01"] == [("M01", "b@1")]


@needs_db
def test_reevaluation_before_production_uses_db_ledger(run_id: str) -> None:
    cand_a, ev_a = _store_and_eval(run_id, "doldori", f"{run_id}-ra1", f"{run_id}-ea1", 95)
    cand_b, ev_b = _store_and_eval(run_id, "susung", f"{run_id}-rb1", f"{run_id}-eb1", 84)
    cand_c, ev_c = _store_and_eval(run_id, "cheong", f"{run_id}-rc1", f"{run_id}-ec1", 59)
    rows = {
        "a@1": _row(ev_a, candidate_id=cand_a, score=95),
        "b@1": _row(ev_b, candidate_id=cand_b, score=84),
        "c@1": _row(ev_c, candidate_id=cand_c, score=59),
    }
    reeval_done = False

    def insert_reeval() -> None:
        nonlocal reeval_done
        if reeval_done:
            return
        reeval_done = True
        _store_and_eval(
            run_id,
            "doldori",
            f"{run_id}-ra2",
            f"{run_id}-ea2",
            82,
            store_board=False,
        )

    calls: list[tuple[str, str]] = []
    sel = StoryboardSelection(
        check_til=lambda s, til: til == TIL.key,
        expected_rubric="v2",
        expected_policy="p1",
    )
    build = _build_with_selection(sel, rows, calls, before_check=insert_reeval)
    snap = runs.start(_first_input(run_id), build, _SilentNotifier())
    assert (snap.values["selected_id"], snap.values["basis"]) == ("b@1", "TOP_SCORE")
    assert snap.values["production"] == "PRODUCE"
    assert [c for c in calls if c[0] == "M01"] == [("M01", "b@1")]


@needs_db
def test_reevaluation_before_e02_is_aggregated(run_id: str) -> None:
    cand_a, ev_a = _store_and_eval(run_id, "doldori", f"{run_id}-ra1", f"{run_id}-ea1", 95)
    cand_b, ev_b = _store_and_eval(run_id, "susung", f"{run_id}-rb1", f"{run_id}-eb1", 84)
    cand_c, ev_c = _store_and_eval(run_id, "cheong", f"{run_id}-rc1", f"{run_id}-ec1", 59)
    rows = {
        "a@1": _row(ev_a, candidate_id=cand_a, score=95),
        "b@1": _row(ev_b, candidate_id=cand_b, score=84),
        "c@1": _row(ev_c, candidate_id=cand_c, score=59),
    }
    reeval_done = False

    def insert_reeval() -> None:
        nonlocal reeval_done
        if reeval_done:
            return
        reeval_done = True
        _store_and_eval(
            run_id,
            "doldori",
            f"{run_id}-ra2",
            f"{run_id}-ea2",
            82,
            store_board=False,
        )

    calls: list[tuple[str, str]] = []
    sel = StoryboardSelection(
        check_til=lambda s, til: til == TIL.key,
        expected_rubric="v2",
        expected_policy="p1",
    )
    build = _build_with_selection(sel, rows, calls, before_e02=insert_reeval)
    snap = runs.start(_first_input(run_id), build, _SilentNotifier())
    assert (snap.values["selected_id"], snap.values["basis"]) == ("b@1", "TOP_SCORE")
    assert snap.values["results"]["a@1"]["score"] == 95  # 원래 평가도 남는다
    assert calls == [("P04", ""), ("E01", ""), ("M01", "b@1")]


@needs_db
def test_hidden_same_version_scores_exceed_cap_before_more_work(run_id: str) -> None:
    cand_a, ev_a = _store_and_eval(run_id, "doldori", f"{run_id}-ra1", f"{run_id}-ea1", 95)
    cand_b, ev_b = _store_and_eval(run_id, "susung", f"{run_id}-rb1", f"{run_id}-eb1", 84)
    cand_c, ev_c = _store_and_eval(run_id, "cheong", f"{run_id}-rc1", f"{run_id}-ec1", 59)
    rows = {
        "a@1": _row(ev_a, candidate_id=cand_a, score=95),
        "b@1": _row(ev_b, candidate_id=cand_b, score=84),
        "c@1": _row(ev_c, candidate_id=cand_c, score=59),
    }
    inserted = False

    def insert_scores() -> None:
        nonlocal inserted
        if inserted:
            return
        inserted = True
        for number, score in ((2, 81), (3, 80)):
            _store_and_eval(
                run_id,
                "doldori",
                f"{run_id}-ra{number}",
                f"{run_id}-ea{number}",
                score,
                store_board=False,
            )

    calls: list[tuple[str, str]] = []
    selection = StoryboardSelection(
        check_til=lambda s, til: til == TIL.key,
        expected_rubric="v2",
        expected_policy="p1",
    )
    build = _build_with_selection(selection, rows, calls, before_e02=insert_scores)
    snap = runs.start(_first_input(run_id), build, _SilentNotifier())
    waiting = snap.interrupts[0].value
    assert (waiting["stage"], waiting["reason"], waiting["choices"]) == (
        "H01",
        "OVER_LIMIT",
        [f"{cand_a}@1#{run_id}-ea3", "b@1"],
    )
    assert [name for name, _ in calls].count("E01") == 1
    assert all(name not in ("P05", "M01") for name, _ in calls)


@needs_db
def test_scores_saved_between_count_and_latest_reads_are_counted_together(run_id: str) -> None:
    rows = {}
    for speaker, score in (("doldori", 84), ("susung", 72), ("cheong", 59)):
        candidate, evaluation = _store_and_eval(
            run_id, speaker, f"{run_id}-{speaker}-r1", f"{run_id}-{speaker}-e1", score
        )
        rows[speaker] = _row(evaluation, candidate_id=candidate, score=score)
    target = rows["susung"]["candidate_id"]
    calls: list[tuple[str, str]] = []
    saved = False

    def counts_then_two_more(candidate_id: str) -> dict[int, int]:
        nonlocal saved
        counts = storyboards.scored_evaluation_counts(candidate_id)
        if candidate_id == target and not saved:
            saved = True
            for number, score in ((2, 73), (3, 74)):
                _store_and_eval(
                    run_id,
                    "susung",
                    f"{run_id}-susung-r{number}",
                    f"{run_id}-susung-e{number}",
                    score,
                    store_board=False,
                )
        return counts

    selection = StoryboardSelection(
        check_til=lambda s, til: til == TIL.key,
        expected_rubric="v2",
        expected_policy="p1",
        scored_evaluation_counts=counts_then_two_more,
    )
    snap = runs.start(
        _first_input(run_id), _build_with_selection(selection, rows, calls), _SilentNotifier()
    )
    waiting = snap.interrupts[0].value
    assert (waiting["stage"], waiting["reason"]) == ("H01", "OVER_LIMIT")
    (used,) = [r for r in snap.values["results"].values() if r["evaluation_id"].endswith("-e3")]
    assert used["scored_evaluation_counts"] == {1: 3}
    names = [name for name, _ in calls]
    assert (names.count("P04"), names.count("E01")) == (1, 1)
    assert not {"P05", "M01"} & set(names)


@needs_db
def test_scores_that_keep_arriving_stop_before_new_work_and_can_resume(run_id: str) -> None:
    rows = {}
    for speaker, score in (("doldori", 84), ("susung", 55), ("cheong", 53)):
        candidate, evaluation = _store_and_eval(
            run_id, speaker, f"{run_id}-{speaker}-r1", f"{run_id}-{speaker}-e1", score
        )
        rows[speaker] = _row(evaluation, candidate_id=candidate, score=score)
    calls: list[tuple[str, str]] = []
    reads, busy = 0, True

    def changing(candidate_id: str) -> dict[int, int]:
        nonlocal reads
        reads += 1
        counts = storyboards.scored_evaluation_counts(candidate_id)
        return {1: counts[1] + reads} if busy else counts

    selection = StoryboardSelection(
        check_til=lambda s, til: til == TIL.key,
        expected_rubric="v2",
        expected_policy="p1",
        scored_evaluation_counts=changing,
    )
    build = _build_with_selection(selection, rows, calls)
    with pytest.raises(RetryableError, match="계속 저장됩니다"):
        runs.start(_first_input(run_id), build, _SilentNotifier())
    assert reads == 6
    names = [name for name, _ in calls]
    assert (names.count("P04"), names.count("E01")) == (1, 1)
    assert not {"P05", "M01"} & set(names)
    busy = False
    snap = runs.proceed(run_id, build, _SilentNotifier())
    assert snap.values["selected_id"] == "doldori"
    names = [name for name, _ in calls]
    assert (names.count("P04"), names.count("E01"), names.count("P05")) == (1, 1, 0)


@needs_db
def test_master_h01_reaggregation_counts_all_scores_but_not_hold(run_id: str) -> None:
    ordinary = {}
    for speaker, score in (("doldori", 55), ("susung", 54), ("cheong", 53)):
        candidate, evaluation = _store_and_eval(
            run_id, speaker, f"{run_id}-{speaker}-r", f"{run_id}-{speaker}-e", score
        )
        ordinary[speaker] = _row(evaluation, candidate_id=candidate, score=score)
    master, first = _store_and_eval(run_id, "master", f"{run_id}-mr1", f"{run_id}-me1", 59)
    key = "master@1"
    calls: list[tuple[str, str]] = []
    selection = StoryboardSelection(
        check_til=lambda s, til: til == TIL.key,
        expected_rubric="v2",
        expected_policy="p1",
    )
    build = _build_with_selection(
        selection, ordinary, calls, master_rows={key: _row(first, candidate_id=master, score=59)}
    )
    notifier = _SilentNotifier()
    waiting = runs.start(_first_input(run_id), build, notifier)
    request = waiting.interrupts[0].value
    assert (request["stage"], request["reason"]) == ("H01", "HUMAN_REVIEW_REQUIRED")
    before = list(calls)
    _store_and_eval(
        run_id,
        "master",
        f"{run_id}-mr2",
        f"{run_id}-me2",
        72,
        store_board=False,
        gates={**ALL_YES, "Q1": "UNKNOWN"},
    )
    for number, score in ((3, 70), (4, 72)):
        _store_and_eval(
            run_id,
            "master",
            f"{run_id}-mr{number}",
            f"{run_id}-me{number}",
            score,
            store_board=False,
        )
    resumed = runs.answer(
        run_id,
        {
            "request_id": request["request_id"],
            "decision": "select",
            "selected_id": key,
            "reviewer_id": "admin-1",
            "role": "ADMIN",
            "answered_at": "2026-12-28T00:00:00+00:00",
            "feedback": "점수 재확인",
        },
        build,
        notifier,
    )
    assert resumed.interrupts[0].value["stage"] == "H01"
    assert [name for name, _ in calls[len(before) :] if name in ("P05", "E01", "M01")] == []
    assert storyboards.scored_evaluation_counts(master) == {1: 3}


@needs_db
@pytest.mark.parametrize("change", ["block", "new_evaluation"])
def test_master_override_rejects_mid_check_block_or_new_evaluation(
    run_id: str, change: str
) -> None:
    ordinary = {}
    for speaker, score in (("doldori", 55), ("susung", 54), ("cheong", 53)):
        candidate, evaluation = _store_and_eval(
            run_id, speaker, f"{run_id}-{speaker}-r", f"{run_id}-{speaker}-e", score
        )
        ordinary[speaker] = _row(evaluation, candidate_id=candidate, score=score)
    master, first = _store_and_eval(run_id, "master", f"{run_id}-mr1", f"{run_id}-me1", 59)
    key = "master@1"
    calls: list[tuple[str, str]] = []
    mutated = False

    def check_til(s: State, til: str) -> bool:
        nonlocal mutated
        if not mutated and s.get("next_action") == "HUMAN_REVIEW_REQUIRED":
            mutated = True
            if change == "block":
                storyboards.block(master, 1)
            else:
                _store_and_eval(
                    run_id, "master", f"{run_id}-mr2", f"{run_id}-me2", 72, store_board=False
                )
        return til == TIL.key

    selection = StoryboardSelection(
        check_til=check_til,
        expected_rubric="v2",
        expected_policy="p1",
    )
    build = _build_with_selection(
        selection, ordinary, calls, master_rows={key: _row(first, candidate_id=master, score=59)}
    )
    notifier = _SilentNotifier()
    waiting = runs.start(_first_input(run_id), build, notifier)
    request = waiting.interrupts[0].value
    assert (request["stage"], request["reason"]) == ("H01", "HUMAN_REVIEW_REQUIRED")
    resumed = runs.answer(
        run_id,
        {
            "request_id": request["request_id"],
            "decision": "select",
            "selected_id": key,
            "reviewer_id": "admin-1",
            "role": "ADMIN",
            "answered_at": "2026-12-28T00:00:00+00:00",
            "feedback": "점수 재확인",
        },
        build,
        notifier,
    )
    assert mutated is True
    assert resumed.interrupts[0].value["stage"] == "H01"
    assert resumed.interrupts[0].value["error"] == "고를 수 없는 콘티입니다."
    assert resumed.values.get("answers", []) == []
    assert not resumed.values.get("selected_id")
    assert [name for name, _ in calls if name == "M01"] == []


@needs_db
@pytest.mark.parametrize("finished_late", [False, True])
@pytest.mark.parametrize("hold", [True, False], ids=["hold", "scored"])
@pytest.mark.parametrize("stage", ["revise", "new_master", "revise_master"])
def test_newer_evaluation_is_aggregated_before_any_new_storyboard(
    run_id: str, stage: str, hold: bool, finished_late: bool
) -> None:
    scores = {"revise": (84, 72, 59), "new_master": (55, 54, 53), "revise_master": (55, 54, 53)}
    ordinary = {}
    for speaker, score in zip(("doldori", "susung", "cheong"), scores[stage], strict=True):
        candidate, evaluation = _store_and_eval(
            run_id, speaker, f"{run_id}-{speaker}-r1", f"{run_id}-{speaker}-e1", score
        )
        ordinary[speaker] = _row(evaluation, candidate_id=candidate, score=score)
    score = 72 if stage == "revise_master" else 59
    master, first = _store_and_eval(run_id, "master", f"{run_id}-mr1", f"{run_id}-me1", score)
    # 새 요청이 들어오는 E01의 차례와 그 콘티
    turn, target = (2, "master") if stage == "revise_master" else (1, "susung")
    calls: list[tuple[str, str]] = []

    def evaluate_again(save_eval: bool) -> None:
        _store_and_eval(
            run_id,
            target,
            f"{run_id}-{target}-r2",
            f"{run_id}-{target}-e2",
            85 if stage == "revise_master" else 72,
            store_board=False,
            save_eval=save_eval,
            gates={**ALL_YES, "Q1": "UNKNOWN"} if hold else None,
        )

    def newer() -> None:
        if [name for name, _ in calls].count("E01") == turn:
            evaluate_again(save_eval=not finished_late)

    selection = StoryboardSelection(
        check_til=lambda s, til: til == TIL.key, expected_rubric="v2", expected_policy="p1"
    )
    build = _build_with_selection(
        selection,
        ordinary,
        calls,
        before_e02=newer,
        master_rows={"master@1": _row(first, candidate_id=master, score=score)},
    )
    if finished_late:
        with pytest.raises(RetryableError, match="최신 평가 결과를 기다리고"):
            runs.start(_first_input(run_id), build, _SilentNotifier())
        stopped = list(calls)
        with pytest.raises(RetryableError, match="최신 평가 결과를 기다리고"):
            runs.proceed(run_id, build, _SilentNotifier())
        assert calls == stopped  # 끝나기 전에 이어 가도 아무것도 새로 만들지 않는다
        evaluate_again(save_eval=True)
        snap = runs.proceed(run_id, build, _SilentNotifier())
    else:
        snap = runs.start(_first_input(run_id), build, _SilentNotifier())

    values = snap.values
    (used,) = [r for r in values["results"].values() if r["evaluation_id"].endswith("-e2")]
    assert used["verdict"] == ("HOLD" if hold else "SCORED")
    if stage == "revise":  # 평가 2회를 다 썼거나 보류라 고치지 않고 통과한 콘티를 쓴다
        assert values["selected_id"] == "doldori"
    elif stage == "revise_master" and hold:
        assert values["next_action"] == "CHECK_INPUT"
    elif stage == "revise_master":
        assert values["selected_id"] == f"{master}@1#{run_id}-master-e2"
    # 일반 콘티가 모두 끝났는데 통과작이 없으면 graph-design.md의 규칙대로 마스터를 한 번 만든다
    masters = 0 if stage == "revise" else 1
    names = [name for name, _ in calls]
    assert (names.count("P04"), names.count("P05")) == (1, masters)
    assert names.count("E01") == 1 + masters


@needs_db
def test_blocked_high_score_does_not_block_clear_pass_and_keeps_original_eval(
    run_id: str,
) -> None:
    cand_a, ev_a = _store_and_eval(
        run_id, "doldori", f"{run_id}-ra", f"{run_id}-ea", 95, release="BLOCK"
    )
    cand_b, ev_b = _store_and_eval(
        run_id, "susung", f"{run_id}-rb", f"{run_id}-eb", 88, release="CLEAR"
    )
    cand_c, ev_c = _store_and_eval(
        run_id,
        "cheong",
        f"{run_id}-rc",
        f"{run_id}-ec",
        55,
        release="UNKNOWN",
        gates={**ALL_YES, "Q3": "NO"},
    )
    rows = {
        "a@1": _row(ev_a, candidate_id=cand_a, score=95),
        "b@1": _row(ev_b, candidate_id=cand_b, score=88),
        "c@1": _row(ev_c, candidate_id=cand_c, score=55),
    }
    calls: list[tuple[str, str]] = []
    sel = StoryboardSelection(
        check_til=lambda s, til: til == TIL.key,
        expected_rubric="v2",
        expected_policy="p1",
    )
    build = _build_with_selection(sel, rows, calls)
    snap = runs.start(_first_input(run_id), build, _SilentNotifier())
    assert snap.values["selected_id"] == "b@1"
    assert snap.values["basis"] == "SINGLE_PASS"
    assert snap.values["production"] == "PRODUCE"
    assert [c for c in calls if c[0] == "M01"] == [("M01", "b@1")]

    # DB 원장의 95점 평가와 BLOCK 상태는 변경되지 않는다
    board_a = storyboards.read(cand_a, 1)
    eval_a = storyboards.read_evaluation(ev_a)
    assert board_a is not None and board_a.release == "BLOCK"
    assert eval_a is not None and (eval_a.total, eval_a.decision) == (95, "PASS")


@needs_db
@pytest.mark.parametrize("mode", ["pending_reeval", "blocked_release"])
def test_pending_reevaluation_or_blocked_release_stops_production(run_id: str, mode: str) -> None:
    cand_a, ev_a = _store_and_eval(run_id, "doldori", f"{run_id}-ra1", f"{run_id}-ea1", 92)
    cand_b, ev_b = _store_and_eval(run_id, "susung", f"{run_id}-rb1", f"{run_id}-eb1", 55)
    cand_c, ev_c = _store_and_eval(run_id, "cheong", f"{run_id}-rc1", f"{run_id}-ec1", 54)
    rows = {
        "a@1": _row(ev_a, candidate_id=cand_a, score=92),
        "b@1": _row(ev_b, candidate_id=cand_b, score=55),
        "c@1": _row(ev_c, candidate_id=cand_c, score=54),
    }
    mutated = False

    def mutate() -> None:
        nonlocal mutated
        if mutated:
            return
        mutated = True
        if mode == "pending_reeval":
            _store_and_eval(
                run_id,
                "doldori",
                f"{run_id}-ra2",
                f"{run_id}-ea2",
                92,
                store_board=False,
                save_eval=False,
            )
        else:
            storyboards.block(cand_a, 1)

    calls: list[tuple[str, str]] = []
    sel = StoryboardSelection(
        check_til=lambda s, til: til == TIL.key,
        expected_rubric="v2",
        expected_policy="p1",
    )
    build = _build_with_selection(sel, rows, calls, before_check=mutate)
    snap = runs.start(_first_input(run_id), build, _SilentNotifier())
    assert snap.values["production"] == "BLOCK"
    assert [c for c in calls if c[0] == "M01"] == []


@needs_db
@pytest.mark.parametrize("mode", ["missing_check_til", "revoked_check_til"])
def test_missing_or_revoked_check_til_blocks_production_with_real_db(
    run_id: str, mode: str
) -> None:
    cand_a, ev_a = _store_and_eval(run_id, "doldori", f"{run_id}-ra1", f"{run_id}-ea1", 92)
    cand_b, ev_b = _store_and_eval(run_id, "susung", f"{run_id}-rb1", f"{run_id}-eb1", 55)
    cand_c, ev_c = _store_and_eval(run_id, "cheong", f"{run_id}-rc1", f"{run_id}-ec1", 54)
    rows = {
        "a@1": _row(ev_a, candidate_id=cand_a, score=92),
        "b@1": _row(ev_b, candidate_id=cand_b, score=55),
        "c@1": _row(ev_c, candidate_id=cand_c, score=54),
    }
    til_shared = True

    def revoke_til() -> None:
        nonlocal til_shared
        til_shared = False

    if mode == "missing_check_til":
        sel = StoryboardSelection(expected_rubric="v2", expected_policy="p1")
        before_check = None
    else:
        sel = StoryboardSelection(
            check_til=lambda s, til: til_shared and til == TIL.key,
            expected_rubric="v2",
            expected_policy="p1",
        )
        before_check = revoke_til

    calls: list[tuple[str, str]] = []
    build = _build_with_selection(sel, rows, calls, before_check=before_check)
    snap = runs.start(_first_input(run_id), build, _SilentNotifier())
    assert snap.values["til_adoption"] == "ADOPTED"
    stored = storyboards.read(cand_a, 1)
    assert stored is not None and stored.release == "CLEAR"
    assert snap.values["production"] == "BLOCK"
    assert [c for c in calls if c[0] == "M01"] == []


@pytest.mark.parametrize(
    ("expected_rubric", "expected_policy"),
    [(None, None), ("v2", None), (None, "p1"), ("", "p1"), ("v2", " ")],
)
def test_expected_versions_are_required_and_fail_closed(
    expected_rubric: str | None, expected_policy: str | None
) -> None:
    board = _stored_board()
    pass_ev = _stored_eval(total=85, decision="PASS")
    pass_row = _row(score=85)
    revise_ev = _stored_eval(total=72, decision="REVISE")
    revise_row = _row(score=72)
    latest_ev = _stored_eval("ev-2", total=90, decision="PASS")
    sel = _selection(
        {("cand-a", 1): board},
        {"ev-1": pass_ev},
        {("cand-a", 1): latest_ev},
        check_til=lambda s, til: True,
        expected_rubric=expected_rubric,
        expected_policy=expected_policy,
    )
    with pytest.raises(ManualRequiredError, match="버전"):
        sel.judge(_base_state(pass_row), "k1", pass_row)
    assert sel.can_produce(_base_state(pass_row)) is False
    with pytest.raises(ManualRequiredError, match="버전"):
        sel.reevaluated(_base_state(pass_row))

    override_sel = _selection(
        {("cand-a", 1): board},
        {"ev-1": revise_ev},
        check_til=lambda s, til: True,
        expected_rubric=expected_rubric,
        expected_policy=expected_policy,
    )
    assert override_sel.can_override(_base_state(revise_row), "k1") is False


@pytest.mark.parametrize(
    ("expected_rubric", "expected_policy"),
    [(None, None), ("v2", None), (None, "p1")],
)
def test_graph_blocks_missing_expected_versions_at_e02(
    expected_rubric: str | None, expected_policy: str | None
) -> None:
    boards = {
        ("cand-a", 1): _stored_board("cand-a", 1),
        ("cand-b", 1): _stored_board("cand-b", 1),
        ("cand-c", 1): _stored_board("cand-c", 1),
    }
    evals = {
        "ev-a": _stored_eval("ev-a", candidate_id="cand-a", total=82, decision="PASS"),
        "ev-b": _stored_eval(
            "ev-b",
            candidate_id="cand-b",
            total=95,
            decision="PASS",
            rubric_version="v1",
            selection_policy_version="p0",
        ),
        "ev-c": _stored_eval("ev-c", candidate_id="cand-c", total=55, decision="EXCLUDE"),
    }
    rows = {
        "a@1": _row("ev-a", candidate_id="cand-a", score=82),
        "b@1": _row("ev-b", candidate_id="cand-b", score=95),
        "c@1": _row("ev-c", candidate_id="cand-c", score=55),
    }
    sel = _selection(
        boards,
        evals,
        check_til=lambda s, til: True,
        expected_rubric=expected_rubric,
        expected_policy=expected_policy,
    )
    calls: list[tuple[str, str]] = []
    build = _build_with_selection(sel, rows, calls)
    graph = build(InMemorySaver())
    config: RunnableConfig = {"configurable": {"thread_id": "graph-missing-versions"}}
    with pytest.raises(ManualRequiredError, match="버전"):
        graph.invoke(_first_input("run-1"), config=config)

    snap = graph.get_state(config)
    assert snap.next == ("E02",)
    assert not snap.values.get("selected_id")
    assert [c for c in calls if c[0] == "P04"] == [("P04", "")]
    assert [c for c in calls if c[0] == "P05"] == []
    assert [c for c in calls if c[0] == "M01"] == []


@needs_db
@pytest.mark.parametrize(
    ("expected_rubric", "expected_policy"),
    [(None, None), ("v2", None), (None, "p1")],
)
def test_missing_expected_versions_block_e02_and_production_with_real_db(
    run_id: str, expected_rubric: str | None, expected_policy: str | None
) -> None:
    cand_a, ev_a = _store_and_eval(run_id, "doldori", f"{run_id}-ra", f"{run_id}-ea", 82)
    cand_b, ev_b = _store_and_eval(
        run_id,
        "susung",
        f"{run_id}-rb",
        f"{run_id}-eb",
        95,
        rubric_version="v1",
        selection_policy_version="p0",
    )
    cand_c, ev_c = _store_and_eval(run_id, "cheong", f"{run_id}-rc", f"{run_id}-ec", 55)
    rows = {
        "a@1": _row(ev_a, candidate_id=cand_a, score=82),
        "b@1": _row(ev_b, candidate_id=cand_b, score=95),
        "c@1": _row(ev_c, candidate_id=cand_c, score=55),
    }
    sel = StoryboardSelection(
        check_til=lambda s, til: True,
        expected_rubric=expected_rubric,
        expected_policy=expected_policy,
    )
    direct_state = cast(
        State,
        {
            **_first_input(run_id),
            "normalized_ref": TIL.key,
            "til_adoption": "ADOPTED",
            "expected": ["a@1", "b@1", "c@1"],
            "results": rows,
            "selected_id": "a@1",
        },
    )
    assert sel.can_produce(direct_state) is False

    calls: list[tuple[str, str]] = []
    build = _build_with_selection(sel, rows, calls)
    with pytest.raises(ManualRequiredError, match="버전"):
        runs.start(_first_input(run_id), build, _SilentNotifier())
    assert [c for c in calls if c[0] == "P04"] == [("P04", "")]
    assert [c for c in calls if c[0] == "P05"] == []
    assert [c for c in calls if c[0] == "M01"] == []


@needs_db
@pytest.mark.parametrize(("mode", "bad_total"), [("higher_pass", 95), ("revise", 72)])
@pytest.mark.parametrize(
    ("rubric_version", "selection_policy_version"),
    [("v1", "p1"), ("v2", "p0")],
)
def test_mismatched_version_at_e02_blocks_selection_and_revision_with_real_db(
    run_id: str,
    mode: str,
    bad_total: int,
    rubric_version: str,
    selection_policy_version: str,
) -> None:
    cand_a, ev_a = _store_and_eval(run_id, "doldori", f"{run_id}-ra", f"{run_id}-ea", 82)
    cand_b, ev_b = _store_and_eval(
        run_id,
        "susung",
        f"{run_id}-rb",
        f"{run_id}-eb",
        bad_total,
        rubric_version=rubric_version,
        selection_policy_version=selection_policy_version,
    )
    cand_c, ev_c = _store_and_eval(run_id, "cheong", f"{run_id}-rc", f"{run_id}-ec", 55)
    rows = {
        "a@1": _row(ev_a, candidate_id=cand_a, score=82),
        "b@1": _row(ev_b, candidate_id=cand_b, score=bad_total),
        "c@1": _row(ev_c, candidate_id=cand_c, score=55),
    }
    sel = StoryboardSelection(
        check_til=lambda s, til: til == TIL.key,
        expected_rubric="v2",
        expected_policy="p1",
    )
    calls: list[tuple[str, str]] = []
    build = _build_with_selection(sel, rows, calls)
    with pytest.raises(ManualRequiredError, match="버전"):
        runs.start(_first_input(run_id), build, _SilentNotifier())
    assert [c for c in calls if c[0] == "P04"] == [("P04", "")]
    assert [c for c in calls if c[0] == "P05"] == []
    assert [c for c in calls if c[0] == "M01"] == []


@needs_db
@pytest.mark.parametrize("bad_total", [95, 72])
@pytest.mark.parametrize(
    ("rubric_version", "selection_policy_version"),
    [("v1", "p1"), ("v2", "p0")],
)
def test_mismatched_version_in_reevaluation_stops_production_with_real_db(
    run_id: str,
    bad_total: int,
    rubric_version: str,
    selection_policy_version: str,
) -> None:
    cand_a, ev_a = _store_and_eval(run_id, "doldori", f"{run_id}-ra1", f"{run_id}-ea1", 85)
    cand_b, ev_b = _store_and_eval(run_id, "susung", f"{run_id}-rb1", f"{run_id}-eb1", 82)
    cand_c, ev_c = _store_and_eval(run_id, "cheong", f"{run_id}-rc1", f"{run_id}-ec1", 55)
    rows = {
        "a@1": _row(ev_a, candidate_id=cand_a, score=85),
        "b@1": _row(ev_b, candidate_id=cand_b, score=82),
        "c@1": _row(ev_c, candidate_id=cand_c, score=55),
    }
    reeval_done = False

    def insert_mismatched_reeval() -> None:
        nonlocal reeval_done
        if reeval_done:
            return
        reeval_done = True
        _store_and_eval(
            run_id,
            "doldori",
            f"{run_id}-ra2",
            f"{run_id}-ea2",
            bad_total,
            store_board=False,
            rubric_version=rubric_version,
            selection_policy_version=selection_policy_version,
        )

    sel = StoryboardSelection(
        check_til=lambda s, til: til == TIL.key,
        expected_rubric="v2",
        expected_policy="p1",
    )
    calls: list[tuple[str, str]] = []
    build = _build_with_selection(sel, rows, calls, before_check=insert_mismatched_reeval)
    with pytest.raises(ManualRequiredError, match="버전"):
        runs.start(_first_input(run_id), build, _SilentNotifier())
    assert [c for c in calls if c[0] == "P04"] == [("P04", "")]
    assert [c for c in calls if c[0] == "P05"] == []
    assert [c for c in calls if c[0] == "M01"] == []
