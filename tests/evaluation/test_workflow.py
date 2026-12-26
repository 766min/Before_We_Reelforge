import json
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, cast

import pytest
import yaml  # type: ignore[import-untyped]

from reelforge.evaluation import EvaluationFindings, StoryboardIdentity, persona
from reelforge.evaluation.revision import RevisionReview
from reelforge.evaluation.scoring import StoryboardScore, score_storyboard
from reelforge.evaluation.workflow import (
    AdminEdit,
    Attempt,
    Context,
    Event,
    decide,
    handoff,
    record,
)


def cases(name: str) -> list[dict[str, Any]]:
    path = Path(__file__).resolve().parents[2] / f"evals/v2/workflow/{name}.yaml"
    return list(yaml.safe_load(path.read_text(encoding="utf-8")))


def event(value: int | str, edited: bool) -> Event:
    if isinstance(value, str) and value in ("edit", "retry", "attach", "warn", "error", "self"):
        return cast(Event, value)
    if value in ("conflict", "source_conflict"):
        return "source_conflict"
    if value == "hold":
        return Attempt(StoryboardScore(0, "HOLD"))
    if value == "critical":
        value = "95:critical"
    points, _, flag = str(value).partition(":")
    total = int(points)
    score = StoryboardScore(
        total,
        "EXCLUDE"
        if total < 60 or flag == "critical"
        else "REVISE"
        if total < 80 or flag == "visual"
        else "PASS",
    )
    return Attempt(
        score, ("REJECT" if flag in ("regression", "unresolved") else "ACCEPT") if edited else None
    )


@pytest.mark.parametrize("row", cases("ordinary") + cases("master"), ids=lambda r: r["id"])
def test_attempts(row: dict[str, Any]) -> None:
    events = row["events"]
    history = [event(e, "edit" in events[:i]) for i, e in enumerate(events)]
    master = not row["id"].startswith("O")
    result = decide(history, master=master)
    if master:
        assert (result.action, result.valid) == (row["expected"], row["valid"])
    else:
        expected = row["expected"]
        assert (result.action, result.valid, result.edits) == (
            expected["action"],
            expected["valid"],
            expected["edits"],
        )


def test_revision_needs_comparison_and_retries_do_not_spend_attempts() -> None:
    revise = Attempt(StoryboardScore(75, "REVISE"))
    passed = Attempt(StoryboardScore(90, "PASS"))
    assert decide([revise], master=False).action == "REVISE"
    assert (
        decide([revise, "edit", replace(revise, comparison="REJECT")], master=False).action
        == "EXCLUDE"
    )
    for comparison in (None, "HOLD"):
        outcome = decide([revise, "edit", replace(passed, comparison=comparison)], master=False)
        assert (outcome.action, outcome.valid, outcome.edits) == ("HOLD", 2, 1)
        pending = replace(passed, comparison=comparison)
        assert decide([revise, "edit", pending, "attach", passed], master=False).action == "BLOCK"
    assert decide([passed, "retry", passed], master=True).action == "BLOCK"


TARGET = StoryboardIdentity(
    "pilot-01",
    "master-01",
    2,
    "http@1",
    "master@draft",
    "pilot@2.4-draft",
    "2.4-draft",
    "2.4-draft",
)
REQUEST = persona.Request("req", "a" * 64, "b" * 64)


def assessment(
    target: StoryboardIdentity = TARGET, request: persona.Request = REQUEST, gate: str = "YES"
) -> persona.Result:
    ev = persona.PersonaEvent(target, "e" + str(target.version), "judge-01", request)
    areas = (("facts", 35), ("flow", 25), ("visual", 10), ("persona", 5), ("common", 5))
    gates = dict.fromkeys("Q1 Q2 Q3 Q4 Q5 speaker evidence template screen_match".split(), "YES")
    gates["Q1"] = gate
    score = score_storyboard(
        areas, gates, evidence_points=10, fabricated_experience=False, fact_reversal=False
    )
    return persona.Result(
        EvaluationFindings(ev, ()),
        request.content_sha256,
        (),
        areas,
        tuple(gates.items()),
        10,
        False,
        False,
        score,
    )


LATEST = assessment()
CTX = Context(
    target=TARGET,
    state="selected",
    author="master",
    selected_id="e2",
    saved=REQUEST,
    current=REQUEST,
    sharing="ALLOWED",
    til_release="CLEAR",
    board_release="CLEAR",
    master=True,
    history=(),
    revision_required=False,
    waiting_reason=None,
)


HANDOFF = cases("handoff")


@pytest.mark.parametrize("row", HANDOFF, ids=lambda r: r["id"])
def test_handoff(row: dict[str, Any]) -> None:
    data = json.loads(record(LATEST))
    assert "action" not in data
    for key in HANDOFF[0]["evaluation"]:
        data.pop(key)
    data.update(row["evaluation"])
    try:
        target = StoryboardIdentity(**row["target"])
    except (ValueError, TypeError):
        assert row["expected"]["action"] == "BLOCK"
        return
    ctx = replace(CTX, target=target, state=row["state"], author=row.get("author", ""))
    assert handoff(json.dumps(data), LATEST, ctx) == row["expected"]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("sharing", "FORBIDDEN"),
        ("til_release", "BLOCK"),
        ("board_release", "UNKNOWN"),
        ("selected_id", "old"),
        ("author", "judge-01"),
        ("revision_required", True),
        ("history", ("source_conflict",)),
        ("history", (Attempt(StoryboardScore(75, "REVISE")), "edit")),
        ("saved", replace(REQUEST, request_id="old")),
        ("saved", replace(REQUEST, input_sha256="c" * 64)),
        ("saved", replace(REQUEST, content_sha256="c" * 64)),
        ("current", replace(REQUEST, content_sha256="c" * 64)),
        ("current", replace(REQUEST, input_sha256="c" * 64)),
    ],
)
def test_recheck_at_production(key: str, value: Any) -> None:
    assert handoff(record(LATEST), LATEST, replace(CTX, **{key: value}))["action"] == "BLOCK"


def test_recheck_latest_and_reject_corruption() -> None:
    data = json.loads(record(LATEST))
    assert data["request"] == asdict(REQUEST)
    for payload in ("{", "null", json.dumps(dict(data, score=80.0)), record(assessment(gate="NO"))):
        assert handoff(payload, LATEST, CTX)["action"] == "BLOCK"
    failed = assessment(gate="NO")
    assert handoff(record(failed), failed, CTX)["action"] == "BLOCK"
    assert handoff(record(LATEST), failed, CTX)["action"] == "BLOCK"


def test_comparison_bound_to_latest() -> None:
    old = assessment(replace(TARGET, version=1), persona.Request("old", "c" * 64, "d" * 64), "NO")
    review = RevisionReview(old.report.event, LATEST.report.event, (), True, False)
    ctx = replace(CTX, history=(Attempt(old.score), "edit"), revision_required=True)
    for check, expected in [
        (review, "PRODUCE"),
        (replace(review, new_error=True), "BLOCK"),
        (replace(review, preserved=None), "BLOCK"),
    ]:
        assert handoff(record(LATEST), LATEST, ctx, revision=(old, check))["action"] == expected


def test_missing_latest_and_duplicate_keys_block() -> None:
    payload = record(LATEST)
    assert handoff(payload, None, CTX)["action"] == "BLOCK"
    assert handoff('{"score":10,' + payload[1:], LATEST, CTX)["action"] == "BLOCK"
    assert handoff(payload, LATEST, replace(CTX, history=("error",)))["action"] == "BLOCK"
    assert handoff(payload, LATEST, replace(CTX, history=("error", "retry")))["action"] == "PRODUCE"


@pytest.mark.parametrize("master", [False, True])
@pytest.mark.parametrize("comparison", [None, "HOLD"])
def test_comparison_cannot_refund_a_valid_attempt(master: bool, comparison: Any) -> None:
    initial = Attempt(StoryboardScore(75, "REVISE"))
    history: list[Event] = [initial, "edit"]
    if master:
        history.extend([replace(initial, comparison="REJECT"), "edit"])
    final = StoryboardScore(95, "EXCLUDE") if master else initial.score
    history.append(Attempt(final, comparison))
    result = decide(history, master=master)
    assert result.valid == (3 if master else 2)
    assert result.action == ("HUMAN_REVIEW_REQUIRED" if master else "EXCLUDE")
    history.append("attach")
    assert decide([*history, Attempt(LATEST.score, "ACCEPT")], master=master).action == "BLOCK"
    old = assessment(replace(TARGET, version=1), persona.Request("old", "c" * 64, "d" * 64), "NO")
    review = RevisionReview(old.report.event, LATEST.report.event, (), True, False)
    ctx = replace(CTX, master=master, history=tuple(history), revision_required=True)
    assert handoff(record(LATEST), LATEST, ctx, revision=(old, review))["action"] == "BLOCK"


@pytest.mark.parametrize("master", [False, True])
def test_admin_revision_preserves_limit_through_holds_and_errors(master: bool) -> None:
    passed = Attempt(LATEST.score)
    accepted = replace(passed, comparison="ACCEPT")
    history: list[Event] = [passed, AdminEdit(1, 7), "error", "retry", "hold"]
    assert decide(history, master=master).action == "EDIT_ON_HOLD"
    history.extend(["attach", Attempt(StoryboardScore(0, "HOLD")), "attach", accepted])
    outcome = decide(history, master=master)
    assert (outcome.action, outcome.valid, outcome.edits) == (
        "PRODUCTION_CHECK" if master else "PASS",
        1,
        0,
    )
    for count in range(2, 4 if master else 3):
        history.extend(["rescore", accepted])
        assert decide(history, master=master).valid == count
    assert decide([*history, "rescore", accepted], master=master).action == "OVER_LIMIT"
    assert decide([*history, "rescore", "hold"], master=master).action == "EDIT_ON_HOLD"


def test_admin_edit_after_automatic_limit_and_reselection() -> None:
    old = assessment(replace(TARGET, version=1), persona.Request("old", "c" * 64, "d" * 64))
    review = RevisionReview(old.report.event, LATEST.report.event, (), True, False)
    history: tuple[Event, ...] = (
        Attempt(StoryboardScore(75, "REVISE")),
        "edit",
        Attempt(old.score, "ACCEPT"),
        AdminEdit(1, 2),
    )
    ctx = replace(CTX, master=False, history=history)
    assert handoff(record(LATEST), LATEST, ctx)["action"] == "BLOCK"
    assert handoff(record(LATEST), LATEST, ctx, revision=(old, review))["action"] == "PRODUCE"
    retries: list[tuple[Event, ...]] = [("rescore",), ("rescore", "hold", "attach")]
    for suffix in retries:
        extra = replace(ctx, history=(*history, Attempt(LATEST.score, "ACCEPT"), *suffix))
        assert handoff(record(LATEST), LATEST, extra, revision=(old, review))["action"] == "BLOCK"
    wrong = replace(ctx, history=(*history[:-1], AdminEdit(1, 3)))
    assert handoff(record(LATEST), LATEST, wrong, revision=(old, review))["action"] == "BLOCK"


@pytest.mark.parametrize("reason", ["EDIT_ON_HOLD", "OVER_LIMIT"])
def test_pending_group_decision_also_blocks_another_pass(reason: str) -> None:
    assert handoff(record(LATEST), LATEST, replace(CTX, waiting_reason=reason))["action"] == "BLOCK"


def test_explicit_reassessment_only_and_no_repeated_admin_exemption() -> None:
    passed = Attempt(LATEST.score)
    accepted = replace(passed, comparison="ACCEPT")
    assert decide([passed, passed], master=False).action == "BLOCK"
    assert decide([passed, "rescore", passed], master=False).valid == 2
    for edit in (AdminEdit(1, 1), AdminEdit(2, 1), AdminEdit(1, True)):
        assert decide([passed, edit, accepted], master=False).action == "BLOCK"
    assert (
        decide([passed, AdminEdit(1, 2), accepted, AdminEdit(1, 2), accepted], master=False).action
        == "BLOCK"
    )
    assert (
        decide([passed, AdminEdit(1, 2), replace(accepted, comparison="HOLD")], master=False).action
        == "EDIT_ON_HOLD"
    )
    assert (
        decide(
            [passed, AdminEdit(1, 2), replace(accepted, comparison="HOLD"), "attach", accepted],
            master=False,
        ).action
        == "BLOCK"
    )


@pytest.mark.parametrize("master", [False, True])
def test_admin_wait_survives_automatic_edit(master: bool) -> None:
    history: tuple[Event, ...] = (
        Attempt(StoryboardScore(95, "PASS")),
        AdminEdit(1, 2),
        Attempt(StoryboardScore(75, "REVISE"), "REJECT"),
        "edit",
    )
    for hold in ("hold", Attempt(StoryboardScore(0, "HOLD"))):
        pending = decide([*history, cast(Event, hold)], master=master)
        assert (pending.action, pending.valid, pending.edits) == ("EDIT_ON_HOLD", 1, 1)
    comparison = decide([*history, Attempt(LATEST.score, "HOLD")], master=master)
    assert (comparison.action, comparison.valid, comparison.edits) == ("EDIT_ON_HOLD", 2, 1)

    current = assessment(replace(TARGET, version=3), persona.Request("new", "c" * 64, "d" * 64))
    ctx = replace(
        CTX,
        master=master,
        history=(*history, "hold", "attach"),
        target=replace(TARGET, version=3),
        selected_id="e3",
        saved=persona.Request("new", "c" * 64, "d" * 64),
        current=persona.Request("new", "c" * 64, "d" * 64),
    )
    for version, action in [(1, "BLOCK"), (2, "PRODUCE")]:
        previous = assessment(replace(TARGET, version=version), gate="NO")
        review = RevisionReview(previous.report.event, current.report.event, (), True, False)
        assert (
            handoff(record(current), current, ctx, revision=(previous, review))["action"] == action
        )


def test_explicit_late_rescore_of_excluded_candidate_stops_group() -> None:
    failed = Attempt(StoryboardScore(70, "REVISE"))
    history: tuple[Event, ...] = (Attempt(StoryboardScore(84, "PASS")), "rescore", failed)
    assert decide(history, master=False).action == "EXCLUDE"
    assert decide([*history, failed], master=False).action == "BLOCK"
    for result in (failed, Attempt(LATEST.score)):
        over = decide([*history, "rescore", result], master=False)
        assert (over.action, over.valid) == ("OVER_LIMIT", 2)
        assert (
            handoff(record(LATEST), LATEST, replace(CTX, waiting_reason=over.action))["action"]
            == "BLOCK"
        )
    assert decide([*history, "rescore", "hold"], master=False).action == "HOLD"


@pytest.mark.parametrize("master", [False, True])
def test_early_failure_counts_explicit_rescores_without_reopening(master: bool) -> None:
    terminal = "HUMAN_REVIEW_REQUIRED" if master else "EXCLUDE"
    limit = 3 if master else 2
    failed = Attempt(StoryboardScore(59, "EXCLUDE"))
    history: list[Event] = [failed]
    assert decide([failed, Attempt(LATEST.score)], master=master).action == "BLOCK"
    for count in range(2, limit + 1):
        history.append("rescore")
        for late in (Attempt(LATEST.score), Attempt(StoryboardScore(75, "REVISE"))):
            outcome = decide([*history, late], master=master)
            assert (outcome.action, outcome.valid, outcome.edits) == (terminal, count, 0)
        ctx = replace(CTX, master=master, history=tuple(history))
        assert handoff(record(LATEST), LATEST, ctx)["action"] == "BLOCK"
        history.append(Attempt(StoryboardScore(55, "EXCLUDE")))
        outcome = decide(history, master=master)
        assert (outcome.action, outcome.valid) == (terminal, count)
    over = decide([*history, "rescore", Attempt(StoryboardScore(52, "EXCLUDE"))], master=master)
    assert (over.action, over.valid) == ("OVER_LIMIT", limit)


def test_late_rescore_retains_failure_through_retry_and_hold() -> None:
    history: list[Event] = [
        Attempt(StoryboardScore(59, "EXCLUDE")),
        "rescore",
        "error",
        "retry",
        "hold",
        "attach",
        Attempt(LATEST.score),
    ]
    result = decide(history, master=False)
    assert (result.action, result.valid) == ("EXCLUDE", 2)
    assert decide([*history, "rescore", Attempt(LATEST.score)], master=False).action == "OVER_LIMIT"


@pytest.mark.parametrize("master", [False, True])
@pytest.mark.parametrize("admin", [False, True])
def test_rescore_while_revision_due_counts_without_granting_an_edit(
    master: bool, admin: bool
) -> None:
    revise = Attempt(StoryboardScore(75, "REVISE"), "REJECT" if admin else None)
    history: list[Event] = [Attempt(LATEST.score), AdminEdit(1, 2)] if admin else []
    history.append(revise)
    limit = 3 if master else 2
    terminal = "HUMAN_REVIEW_REQUIRED" if master else "EXCLUDE"
    assert decide([*history, revise], master=master).action == "BLOCK"
    for count in range(2, limit + 1):
        history.extend(["rescore", revise])
        result = decide(history, master=master)
        assert (result.valid, result.edits) == (count, 0)
        assert result.action == (terminal if count == limit else "REVISE_MASTER")
    assert decide([*history, "rescore", revise], master=master).action == "OVER_LIMIT"


def test_pending_revision_cannot_be_skipped_by_late_pass() -> None:
    history: tuple[Event, ...] = (
        Attempt(StoryboardScore(75, "REVISE")),
        "rescore",
        "hold",
        "attach",
    )
    assert handoff(record(LATEST), LATEST, replace(CTX, history=history))["action"] == "BLOCK"
    outcome = decide([*history, Attempt(LATEST.score)], master=True)
    assert (outcome.action, outcome.valid) == ("REVISE_MASTER", 2)


def test_fresh_request_after_pending_comparison_counts_but_attach_cannot_rescore() -> None:
    history: list[Event] = [
        Attempt(StoryboardScore(75, "REVISE")),
        "edit",
        Attempt(LATEST.score, "HOLD"),
    ]
    accepted = Attempt(LATEST.score, "ACCEPT")
    assert decide([*history, "attach", accepted], master=False).action == "BLOCK"
    assert decide([*history, "rescore", accepted], master=False).action == "OVER_LIMIT"
