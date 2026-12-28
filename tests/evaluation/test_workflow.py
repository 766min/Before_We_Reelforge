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
    Regenerate,
    Reselection,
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
    target: StoryboardIdentity = TARGET,
    request: persona.Request = REQUEST,
    gate: str = "YES",
    visual: int = 10,
) -> persona.Result:
    ev = persona.PersonaEvent(target, "e" + str(target.version), "judge-01", request)
    areas = (("facts", 35), ("flow", 25), ("visual", visual), ("persona", 5), ("common", 5))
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
    invalid_target = {
        "H16": TypeError,
        "H17": TypeError,
        "H21": ValueError,
        "H22": ValueError,
        "H23": ValueError,
        "H24": ValueError,
        "H29": ValueError,
    }.get(row["id"])
    if invalid_target is not None:
        assert row["expected"] == {"action": "BLOCK", "auto_publish": False}
        with pytest.raises(invalid_target):
            StoryboardIdentity(**row["target"])
        return

    target = StoryboardIdentity(**row["target"])
    data = json.loads(record(LATEST))
    assert "action" not in data
    for key in HANDOFF[0]["evaluation"]:
        data.pop(key)
    data.update(row["evaluation"])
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
        ("current", replace(REQUEST, request_id="reissued")),
        ("current", replace(REQUEST, content_sha256="c" * 64)),
        ("current", replace(REQUEST, input_sha256="c" * 64)),
    ],
)
def test_recheck_at_production(key: str, value: Any) -> None:
    assert handoff(record(LATEST), LATEST, replace(CTX, **{key: value})) == {
        "action": "BLOCK",
        "auto_publish": False,
    }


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
    ctx = replace(
        CTX,
        history=(Attempt(old.score), "edit"),
        revision_required=True,
        revision_basis=old.report.event,
    )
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
    ctx = replace(CTX, master=False, history=history, revision_basis=old.report.event)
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
        revision_basis=assessment(TARGET, gate="NO").report.event,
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


def test_over_limit_requires_new_admin_selection_of_current_pass() -> None:
    current = assessment(visual=20)
    assert current.score.total == 90
    first = Attempt(StoryboardScore(85, "PASS"))
    second = Attempt(StoryboardScore(86, "PASS"))
    history: tuple[Event, ...] = (first, "rescore", second, "rescore")
    choice = Reselection("ADMIN", "lead", "HUMAN_CHOICE", current.report.event)
    ctx = replace(CTX, master=False, history=history, reselection=choice)
    payload = record(current)
    assert decide([*history, Attempt(current.score)], master=False).action == "OVER_LIMIT"
    assert handoff(payload, current, ctx)["action"] == "PRODUCE"
    for invalid in (
        None,
        replace(choice, role="USER"),
        replace(choice, selected_by=" "),
        replace(choice, basis="ADMIN_OVERRIDE"),
        replace(choice, event=replace(current.report.event, evaluation_id="old")),
    ):
        assert handoff(payload, current, replace(ctx, reselection=invalid))["action"] == "BLOCK"
    for key, value in (
        ("waiting_reason", "OVER_LIMIT"),
        ("sharing", "UNKNOWN"),
        ("selected_id", "old"),
        ("board_release", "BLOCK"),
    ):
        assert (
            handoff(payload, current, replace(ctx, **cast(dict[str, Any], {key: value})))["action"]
            == "BLOCK"
        )
    failed = assessment(gate="NO", visual=20)
    assert handoff(record(failed), failed, ctx)["action"] == "BLOCK"
    assert handoff(payload, current, replace(ctx, history=(*history, first)))["action"] == "BLOCK"
    assert (
        handoff(payload, current, replace(ctx, history=(*history, first, "rescore")))["action"]
        == "PRODUCE"
    )
    excluded = Attempt(StoryboardScore(59, "EXCLUDE"))
    assert (
        handoff(payload, current, replace(ctx, history=(excluded, "rescore", excluded, "rescore")))[
            "action"
        ]
        == "BLOCK"
    )


def test_revision_requires_the_evaluation_pinned_when_the_edit_was_requested() -> None:
    target = replace(TARGET, version=1)
    saved = persona.Request("basis", "c" * 64, "d" * 64)
    old = assessment(target, saved, "NO")
    ctx = replace(CTX, history=(Attempt(old.score), "edit"), revision_required=True)
    check = RevisionReview(old.report.event, LATEST.report.event, (), True, False)
    assert handoff(record(LATEST), LATEST, ctx, revision=(old, check))["action"] == "BLOCK"
    pinned = replace(ctx, revision_basis=old.report.event)
    assert handoff(record(LATEST), LATEST, pinned, revision=(old, check))["action"] == "PRODUCE"
    for wrong in (
        replace(old.report.event, evaluation_id="earlier"),
        assessment(target, replace(saved, request_id="other"), "NO").report.event,
        assessment(target, replace(saved, input_sha256="f" * 64), "NO").report.event,
        assessment(target, replace(saved, content_sha256="f" * 64), "NO").report.event,
    ):
        assert (
            handoff(
                record(LATEST), LATEST, replace(ctx, revision_basis=wrong), revision=(old, check)
            )["action"]
            == "BLOCK"
        )


def test_admin_hold_takes_priority_after_an_over_limit_selection() -> None:
    passed = Attempt(LATEST.score)
    events: list[Event] = [passed, "rescore", passed, "rescore", passed, AdminEdit(2, 3), "hold"]
    assert decide(events, master=False).action == "EDIT_ON_HOLD"


def test_new_admin_version_after_over_limit_selection_clears_wait_only() -> None:
    old = assessment(replace(TARGET, version=1), persona.Request("old", "c" * 64, "d" * 64))
    check = RevisionReview(old.report.event, LATEST.report.event, (), True, False)
    history: tuple[Event, ...] = (
        Attempt(StoryboardScore(95, "PASS")),
        "rescore",
        Attempt(StoryboardScore(90, "PASS")),
        "rescore",
        Attempt(StoryboardScore(99, "PASS")),
        AdminEdit(1, 2),
    )
    accepted = Attempt(LATEST.score, "ACCEPT")
    result = decide([*history, accepted], master=False)
    assert (result.action, result.valid) == ("PASS", 2)
    ctx = replace(CTX, master=False, history=history, revision_basis=old.report.event)
    assert handoff(record(LATEST), LATEST, ctx, revision=(old, check))["action"] == "PRODUCE"
    assert decide([*history, accepted, "rescore", accepted], master=False).action == "OVER_LIMIT"


def _event(version: int, suffix: str = "") -> persona.PersonaEvent:
    return persona.PersonaEvent(
        replace(TARGET, version=version),
        f"e{version}{suffix}",
        "judge-01",
        replace(REQUEST, request_id=f"req-{version}{suffix}"),
    )


def _generation(version: int, suffix: str = "") -> Regenerate:
    return Regenerate(version, version + 1, "HUMAN_SELECT", basis=_event(version, suffix))


def test_h01_regeneration_preserves_previous_automatic_edit_and_cap() -> None:
    first = Attempt(StoryboardScore(75, "REVISE"), event=_event(1))
    edited = Attempt(LATEST.score, "ACCEPT", _event(2))
    generation = _generation(2)
    history: tuple[Event, ...] = (first, "edit", edited, generation)
    passed = Attempt(LATEST.score, event=_event(3))
    result = decide([*history, passed], master=False)
    assert (result.action, result.valid, result.edits) == ("PASS", 2, 1)
    assert decide([*history, replace(first, event=_event(3))], master=False).action == "EXCLUDE"
    late = replace(passed, event=_event(3, "-late"))
    assert decide([*history, passed, "rescore", late], master=False).action == "OVER_LIMIT"

    current = assessment(replace(TARGET, version=3), _event(3).request)
    ctx = replace(
        CTX,
        master=False,
        history=history,
        selected_id="e3",
        target=replace(TARGET, version=3),
        saved=_event(3).request,
        current=_event(3).request,
    )
    assert handoff(record(current), current, ctx)["action"] == "PRODUCE"
    assert (
        handoff(record(LATEST), LATEST, replace(CTX, master=False, history=history))["action"]
        == "BLOCK"
    )
    stale = replace(CTX, master=False, history=(*history[:-1], _generation(1)))
    assert handoff(record(LATEST), LATEST, stale)["action"] == "BLOCK"
    for invalid in (
        replace(generation, basis=None),
        replace(generation, basis=replace(_event(2), evaluation_id="other")),
        replace(generation, basis=replace(_event(2), request=_event(1).request)),
        replace(generation, basis=replace(_event(2), target=replace(TARGET, candidate_id="other"))),
        replace(generation, previous_version=1),
        replace(generation, version=4),
    ):
        bad = replace(ctx, history=(*history[:-1], invalid))
        assert handoff(record(current), current, bad)["action"] == "BLOCK"
    for wrong in (
        None,
        _event(2, "-new-id"),
        _event(2),
        _event(4),
        replace(_event(3), evaluation_id="e2"),
        replace(_event(3), request=_event(2).request),
        replace(_event(3), target=replace(TARGET, version=3, candidate_id="other")),
    ):
        assert decide([*history, replace(passed, event=wrong)], master=False).action == "BLOCK"
    assert (
        decide([first, "edit", replace(edited, event=None), generation], master=False).action
        == "BLOCK"
    )
    assert (
        decide(
            [first, "edit", replace(edited, event=_event(1, "-again")), _generation(1, "-again")],
            master=False,
        ).action
        == "BLOCK"
    )


def test_h01_new_generation_starts_fresh_content_not_a_new_quota() -> None:
    passed = Attempt(LATEST.score, event=_event(1))
    history: list[Event] = [
        passed,
        AdminEdit(1, 2),
        Attempt(StoryboardScore(59, "EXCLUDE"), "REJECT", _event(2)),
        _generation(2),
    ]
    fresh = replace(passed, event=_event(3))
    assert decide([*history, "hold"], master=False).action == "HOLD"
    result = decide([*history, "hold", "attach", fresh], master=False)
    assert (result.action, result.valid, result.edits) == ("PASS", 1, 0)
    assert (
        decide(
            [*history, fresh, "rescore", replace(fresh, event=_event(3, "-new"))], master=False
        ).valid
        == 2
    )
    twice: list[Event] = [*history, fresh, _generation(3), replace(passed, event=_event(4))]
    assert decide(twice, master=False).action == "PASS"
    assert decide([*twice, _generation(4)], master=False).action == "BLOCK"
    assert decide([passed, _generation(1)], master=True).action == "BLOCK"
    assert decide([passed, replace(_generation(1), version=1)], master=False).action == "BLOCK"
    assert (
        decide(
            [passed, _generation(1), replace(passed, event=_event(2)), _generation(1)], master=False
        ).action
        == "BLOCK"
    )


def test_regeneration_after_held_rescore_drops_only_old_edit_requirement() -> None:
    history: tuple[Event, ...] = (
        Attempt(StoryboardScore(75, "REVISE"), event=_event(1)),
        "rescore",
        Attempt(StoryboardScore(0, "HOLD"), event=_event(1, "-held")),
        _generation(1, "-held"),
    )
    ctx = replace(CTX, master=False, history=history)
    assert handoff(record(LATEST), LATEST, ctx)["action"] == "PRODUCE"
    for prior in (history[:-2] + ("hold", history[-1]), history[:-1] + (_generation(1),)):
        assert handoff(record(LATEST), LATEST, replace(ctx, history=prior))["action"] == "BLOCK"


def test_automatic_edit_after_regeneration_requires_new_comparison() -> None:
    old = assessment(gate="NO")
    req = persona.Request("latest", "f" * 64, "d" * 64)
    current = assessment(replace(TARGET, version=3), req)
    history: tuple[Event, ...] = (
        Attempt(LATEST.score, event=_event(1)),
        _generation(1),
        Attempt(old.score, event=old.report.event),
        "edit",
    )
    ctx = replace(
        CTX,
        master=False,
        history=history,
        target=replace(TARGET, version=3),
        saved=req,
        current=req,
        selected_id="e3",
    )
    assert handoff(record(current), current, ctx)["action"] == "BLOCK"
    review = RevisionReview(old.report.event, current.report.event, (), True, False)
    pinned = replace(ctx, revision_basis=old.report.event)
    assert handoff(record(current), current, pinned, revision=(old, review))["action"] == "PRODUCE"

    for other in (
        replace(
            old, report=replace(old.report, event=replace(old.report.event, evaluation_id="e2-old"))
        ),
        assessment(request=replace(REQUEST, request_id="old"), gate="NO"),
        assessment(request=replace(REQUEST, input_sha256="c" * 64), gate="NO"),
        assessment(request=replace(REQUEST, content_sha256="c" * 64), gate="NO"),
    ):
        wrong = replace(review, previous=other.report.event)
        assert wrong.decide(other, current) == "ACCEPT"
        stale = replace(ctx, revision_basis=other.report.event)
        assert (
            handoff(record(current), current, stale, revision=(other, wrong))["action"] == "BLOCK"
        )

    # A hold and attachment on the edited board do not move the original edit basis.
    resumed = replace(pinned, history=(*history, "hold", "attach"))
    assert handoff(record(current), current, resumed, revision=(old, review))["action"] == "PRODUCE"


def test_group_regeneration_after_another_candidate_resolves_over_limit() -> None:
    passed = Attempt(LATEST.score, event=_event(2))
    history: tuple[Event, ...] = (
        replace(passed, event=_event(1)),
        "rescore",
        replace(passed, event=_event(1, "-b")),
        "rescore",
        replace(passed, event=_event(1, "-c")),
    )
    assert decide(history, master=False).action == "OVER_LIMIT"
    for reason in ("OVER_LIMIT", "EDIT_ON_HOLD", ""):
        assert (
            decide(
                [*history, replace(_generation(1, "-c"), group_action=reason), passed], master=False
            ).action
            == "BLOCK"
        )
    fresh = (*history, _generation(1, "-c"))
    result = decide([*fresh, passed], master=False)
    assert (result.action, result.valid, result.edits) == ("PASS", 2, 0)
    assert (
        handoff(record(LATEST), LATEST, replace(CTX, master=False, history=fresh))["action"]
        == "PRODUCE"
    )
    assert (
        decide(
            [*fresh, passed, "rescore", replace(passed, event=_event(2, "-late"))], master=False
        ).action
        == "OVER_LIMIT"
    )


def test_group_regeneration_after_another_candidate_resolves_edit_hold() -> None:
    passed = Attempt(LATEST.score, event=_event(1))
    for held in (
        Attempt(StoryboardScore(0, "HOLD"), event=_event(2)),
        replace(passed, comparison="HOLD", event=_event(2)),
    ):
        history: tuple[Event, ...] = (passed, AdminEdit(1, 2), held)
        assert decide(history, master=False).action == "EDIT_ON_HOLD"
        assert (
            decide(
                [*history, replace(_generation(2), group_action="EDIT_ON_HOLD")], master=False
            ).action
            == "BLOCK"
        )
        fresh = _generation(2)
        result = decide(
            [*history, fresh, "hold", "attach", replace(passed, event=_event(3))], master=False
        )
        assert (result.action, result.valid, result.edits) == ("PASS", 1, 0)


def test_regeneration_after_unscored_automatic_edit_preserves_spent_edit() -> None:
    revise = Attempt(StoryboardScore(75, "REVISE"), event=_event(3))
    passed = Attempt(StoryboardScore(85, "PASS"), event=_event(3))
    history: tuple[Event, ...] = (
        replace(revise, event=_event(1)),
        "edit",
        Attempt(StoryboardScore(0, "HOLD"), event=_event(2)),
        _generation(2),
    )
    waiting = decide(history, master=False)
    assert (waiting.valid, waiting.edits) == (1, 1)
    failed = decide([*history, revise], master=False)
    assert (failed.action, failed.valid, failed.edits) == ("EXCLUDE", 2, 1)
    assert decide([*history, revise, "edit"], master=False).action == "BLOCK"
    success = decide([*history, "hold", "attach", passed], master=False)
    assert (success.action, success.valid, success.edits) == ("PASS", 2, 1)
    assert (
        decide(
            [*history, passed, "rescore", replace(passed, event=_event(3, "-late"))], master=False
        ).action
        == "OVER_LIMIT"
    )


def test_regenerated_version_can_be_reselected_after_policy_rescore() -> None:
    history: tuple[Event, ...] = (
        Attempt(LATEST.score, event=_event(1)),
        _generation(1),
        Attempt(LATEST.score, event=_event(2, "-old")),
        "rescore",
    )
    target = replace(TARGET, selection_policy_version="policy-2", rubric_version="rubric-2")
    request = replace(REQUEST, request_id="rescore", input_sha256="d" * 64)
    new = assessment(target, request)
    ctx = replace(CTX, master=False, history=history, target=target, current=request, saved=request)
    payload = record(new)
    assert handoff(payload, new, replace(ctx, selected_id="e2-old"))["action"] == "BLOCK"
    assert handoff(payload, new, replace(ctx, target=TARGET))["action"] == "BLOCK"
    assert handoff(payload, new, ctx)["action"] == "PRODUCE"
    result = decide([*history, Attempt(new.score, event=new.report.event)], master=False)
    assert (result.action, result.valid, result.edits) == ("PASS", 2, 0)
    changed = replace(request, content_sha256="e" * 64)
    different = assessment(target, changed)
    mismatched = replace(ctx, current=changed, saved=changed)
    assert handoff(record(different), different, mismatched)["action"] == "BLOCK"


def test_new_generation_can_use_current_instructions_but_rescore_cannot_change_them() -> None:
    history: tuple[Event, ...] = (Attempt(LATEST.score, event=_event(1)), _generation(1))
    updated = replace(TARGET, template_version="new-template", persona_version="new-persona")
    current = assessment(updated)
    ctx = replace(CTX, master=False, history=history, target=updated)
    assert handoff(record(current), current, ctx)["action"] == "PRODUCE"
    for wrong in (replace(updated, run_id="other"), replace(updated, til_version="http@2")):
        assert (
            handoff(record(assessment(wrong)), assessment(wrong), replace(ctx, target=wrong))[
                "action"
            ]
            == "BLOCK"
        )
    old = Attempt(LATEST.score, event=_event(2, "-old"))
    rescore = replace(ctx, history=(*history, old, "rescore"))
    assert handoff(record(current), current, rescore)["action"] == "BLOCK"
    wrong_basis = replace(_event(1), target=replace(updated, version=1))
    stale = replace(ctx, history=(history[0], replace(_generation(1), basis=wrong_basis)))
    assert handoff(record(current), current, stale)["action"] == "BLOCK"
