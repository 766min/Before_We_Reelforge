import json
import os
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Interrupt, PregelTask, StateSnapshot
from test_graph import Run, unknown  # type: ignore[import-not-found]  # tests is not a package
from test_runs import QUIET, first, on_db, reply, reviewable  # type: ignore[import-not-found]

from adapters import migrate, resources, run_records
from adapters.checkpoint import open_run
from adapters.resources import Record
from adapters.run_records import Event
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.publisher import PostResult
from reelforge import recovery, runs
from reelforge.recovery import inspect_recovery, plan_recovery

SAVED = StateSnapshot(
    {"run_id": "run-1"},
    ("B01",),
    {"configurable": {"thread_id": "run-1", "checkpoint_id": "saved"}},
    None,
    None,
    None,
    (),
    (),
)
BOOKING = Record("buffer:booking:run-1:v1", "DONE", "post-1", None, None, "1" * 64, False)


def test_interrupted_booking_requires_reconciliation() -> None:
    event = Event(
        "B01",
        "STARTED",
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        datetime(2026, 12, 20, tzinfo=UTC),
    )
    plan = plan_recovery(SAVED, [event])
    assert plan.action == "MANUAL"
    assert plan.stage == "B01"
    assert plan.last_event == "STARTED"


@pytest.fixture
def locked_run(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(recovery, "open_run", lambda _: nullcontext(InMemorySaver()))
    monkeypatch.setattr(run_records, "read", lambda _: [])
    build = Mock()
    build.return_value.get_state.return_value = SAVED._replace(
        values={"run_id": "run-1", "buffer_post_id": "post-1", "approval_digest": "1" * 64}
    )
    return build


@pytest.mark.parametrize(
    "record",
    [
        None,
        replace(BOOKING, status="SENT"),
        replace(BOOKING, external_id="post-2"),
        replace(BOOKING, content_hash="2" * 64),
        replace(BOOKING, in_progress=True),
    ],
)
def test_unproven_booking_does_not_query_or_resend(record: Record | None, locked_run: Mock) -> None:
    publisher = Mock()
    plan = inspect_recovery("run-1", locked_run, read_booking=lambda _: record, publisher=publisher)
    assert plan.action == "MANUAL"
    publisher.result.assert_not_called()
    publisher.schedule.assert_not_called()


def test_booked_post_is_only_looked_up(locked_run: Mock) -> None:
    publisher = Mock()
    publisher.result.return_value = PostResult("PUBLISHED", None, None)
    plan = inspect_recovery(
        "run-1", locked_run, read_booking=lambda _: BOOKING, publisher=publisher
    )
    publisher.result.assert_called_once_with("post-1")
    publisher.schedule.assert_not_called()
    assert plan.action == "MANUAL"
    assert plan.post == PostResult("PUBLISHED", None, None)


def test_lookup_error_remains_unverified(locked_run: Mock) -> None:
    publisher = Mock()
    publisher.result.side_effect = RetryableError("temporary outage")
    plan = inspect_recovery(
        "run-1", locked_run, read_booking=lambda _: BOOKING, publisher=publisher
    )
    assert plan.action == "MANUAL"
    assert plan.reason == "POST_LOOKUP_FAILED"
    publisher.schedule.assert_not_called()


def test_different_saved_run_is_rejected(locked_run: Mock) -> None:
    with pytest.raises(FatalError):
        inspect_recovery("different-run", locked_run)


def test_saved_run_inspection_binds_read_only_production_evidence(locked_run: Mock) -> None:
    from reelforge.publication_nodes import read_booking

    publisher = Mock()
    with pytest.MonkeyPatch.context() as patch:
        inspect = Mock(return_value=recovery.RecoveryPlan("MANUAL", "B01", "BOOKING_IN_PROGRESS"))
        patch.setattr(recovery, "inspect_recovery", inspect)
        plan = recovery.inspect_saved_run("run-1", locked_run, publisher=publisher)

    inspect.assert_called_once_with(
        "run-1",
        locked_run,
        read_booking=read_booking,
        publisher=publisher,
        review_recorded=recovery._saved_review_recorded,
        read_cancelled_sync=recovery._saved_cancelled_sync,
        read_publication_card=recovery._saved_publication_card,
    )
    assert plan == inspect.return_value
    assert not publisher.mock_calls


def test_saved_run_inspection_does_not_enable_external_lookup_implicitly(locked_run: Mock) -> None:
    plan = recovery.inspect_saved_run("run-1", locked_run)

    assert (plan.action, plan.reason) == ("MANUAL", "BOOKING_OR_PUBLICATION_UNCERTAIN")


@pytest.fixture
def discarded_run(monkeypatch: pytest.MonkeyPatch) -> Run:
    run = Run().start()
    run.resume(run.answer(decision="discard", feedback="Incorrect captions"))
    monkeypatch.setattr(recovery, "open_run", lambda _: nullcontext(run.saver))
    monkeypatch.setattr(run_records, "read", lambda _: [])
    return run


def test_discard_without_review_lookup_requires_manual_confirmation(discarded_run: Run) -> None:
    prior_calls = discarded_run.calls.copy()

    plan = inspect_recovery("run-1", on_db(discarded_run))

    assert (plan.action, plan.reason) == ("MANUAL", "VIDEO_REVIEW_LOOKUP_REQUIRED")
    assert discarded_run.calls == prior_calls


@pytest.mark.parametrize(
    "recorded, error, expected",
    [
        (True, None, ("COMPLETE", "NO_SAVED_STEP")),
        (False, None, ("MANUAL", "VIDEO_REVIEW_NOT_RECORDED")),
        (False, ManualRequiredError(), ("MANUAL", "VIDEO_REVIEW_UNVERIFIED")),
        (
            False,
            ManualRequiredError("read connection interrupted"),
            ("MANUAL", "VIDEO_REVIEW_UNVERIFIED"),
        ),
        (False, ManualRequiredError("mismatch"), ("MANUAL", "VIDEO_REVIEW_UNVERIFIED")),
        (False, RetryableError("database unavailable"), ("MANUAL", "VIDEO_REVIEW_LOOKUP_FAILED")),
        (False, ValueError("invalid evidence"), ("MANUAL", "VIDEO_REVIEW_LOOKUP_FAILED")),
    ],
)
def test_discard_recovery_requires_exact_review_evidence(
    discarded_run: Run, recorded: bool, error: Exception | None, expected: tuple[str, str]
) -> None:
    state = discarded_run.state
    prior_calls = discarded_run.calls.copy()
    review_recorded = Mock(return_value=recorded, side_effect=error)
    publisher = Mock()

    plan = inspect_recovery(
        "run-1", on_db(discarded_run), review_recorded=review_recorded, publisher=publisher
    )

    assert (plan.action, plan.reason) == expected
    review_recorded.assert_called_once_with(state)
    assert discarded_run.state == state
    assert discarded_run.calls == prior_calls
    assert not publisher.mock_calls


def test_storyboard_discard_does_not_require_a_video_review(locked_run: Mock) -> None:
    locked_run.return_value.get_state.return_value = SAVED._replace(
        values={"run_id": "run-1", "answers": [{"stage": "H01", "decision": "discard"}]},
        next=(),
    )
    review_recorded = Mock()

    plan = inspect_recovery("run-1", locked_run, review_recorded=review_recorded)

    assert (plan.action, plan.reason) == ("COMPLETE", "NO_SAVED_STEP")
    review_recorded.assert_not_called()


@pytest.mark.parametrize("node, expected", [("C01", "MANUAL"), ("S01", "ANSWER")])
def test_external_confirmation_route_depends_on_the_waiting_node(node: str, expected: str) -> None:
    saved = SAVED._replace(
        values={"run_id": "run-1", "unconfirmed": node},
        next=("CONFIRM",),
        interrupts=(Interrupt({"stage": "CONFIRM", "node": node}, id="pending-id"),),
    )
    plan = plan_recovery(saved, [])
    assert plan.action == expected
    if node == "C01":
        assert plan.reason == "REVALIDATE_CLEANUP_BEFORE_RESUMING"


@pytest.mark.parametrize(
    "node, decision, expected",
    [("C01", "not_done", "MANUAL"), ("S01", "not_done", "RESUME"), ("C01", "done", "RESUME")],
)
def test_saved_confirmation_routes_by_target_and_decision(
    node: str, decision: str, expected: str
) -> None:
    saved = SAVED._replace(
        values={
            "run_id": "run-1",
            "publication": "FAILED",
            "unconfirmed": "",
            "answers": [{"stage": "CONFIRM", "target": node, "decision": decision}],
        },
        next=(),
        tasks=(PregelTask("confirm-task", "CONFIRM", ()),),
    )
    plan = plan_recovery(saved, [])
    assert plan.action == expected
    if expected == "MANUAL":
        assert plan.reason == "REVALIDATE_CLEANUP_BEFORE_RESUMING"


@pytest.fixture
def recovery_run_id(made_runs: list[str]) -> Iterator[str]:
    migrate.run()
    run_id = f"recovery_{uuid4().hex}"
    made_runs.append(run_id)
    with reviewable(run_id):
        yield run_id
    with open_run(run_id) as saver:
        saver.delete_thread(run_id)


@pytest.mark.skipif("CI" not in os.environ, reason="CI provides the isolated PostgreSQL database")
@pytest.mark.parametrize(
    "node, waiting_route, saved_route", [("C01", "MANUAL", "MANUAL"), ("S01", "ANSWER", "RESUME")]
)
def test_recovery_after_confirmation_write_before_checkpoint(
    recovery_run_id: str,
    monkeypatch: pytest.MonkeyPatch,
    node: str,
    waiting_route: str,
    saved_route: str,
) -> None:
    run_id = recovery_run_id
    graph = Run(
        **{node: unknown},
        V01=lambda _: {"publication": "FAILED"},
        X01=lambda _: {"cleanup_verified": True},
    )
    build = on_db(graph)
    h02 = runs.start(first(run_id), build, QUIET)
    confirm = runs.answer(run_id, reply(h02, decision="approve"), build, QUIET)
    assert confirm.interrupts[0].value["node"] == node
    assert inspect_recovery(run_id, build).action == waiting_route

    def fail_checkpoint(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("simulated checkpoint write failure")

    with monkeypatch.context() as patch:
        patch.setattr(PostgresSaver, "put", fail_checkpoint)
        with pytest.raises(RuntimeError, match="simulated checkpoint write failure"):
            response = reply(confirm, decision="not_done", feedback="checked the operation")
            runs.answer(run_id, response, build, QUIET)

    # Compare the checkpoint to the current projection on a fresh connection.
    with open_run(run_id) as saver:
        compiled = build(saver)
        live = compiled.get_state({"configurable": {"thread_id": run_id}})
        checkpoint = compiled.get_state(live.config)
        assert checkpoint.values["unconfirmed"] == node
        assert not live.next and not live.interrupts and live.values["unconfirmed"] == ""
        (task,) = live.tasks
        assert task.name == "CONFIRM"
        *prior, saved = live.values["answers"]
        assert checkpoint.values["answers"] == prior
        assert (saved["stage"], saved["target"], saved["decision"]) == ("CONFIRM", node, "not_done")
        persisted = saver.get_tuple(live.config)
        assert persisted is not None
        assert (task.id, "answers", [saved]) in (persisted.pending_writes or [])

    plan = inspect_recovery(run_id, build)
    assert plan.action == saved_route
    if node == "C01":
        assert plan.reason == "REVALIDATE_CLEANUP_BEFORE_RESUMING"
    assert graph.calls.count(node) == 1


@pytest.mark.parametrize(
    "state, expected",
    [
        ({"next_action": "CHECK_INPUT"}, "MANUAL"),
        ({"next_action": "VERIFY_TIL"}, "MANUAL"),
        ({"til_status": "HOLD"}, "MANUAL"),
        ({"production": "BLOCK"}, "MANUAL"),
        ({"til_adoption": "BLOCK"}, "MANUAL"),
        ({"publication": "PUBLISHED"}, "COMPLETE"),
        ({"decision": "discard"}, "COMPLETE"),
    ],
)
def test_terminal_recovery_distinguishes_held_and_completed_runs(
    state: dict[str, str], expected: str
) -> None:
    saved = SAVED._replace(values={"run_id": "run-1", **state}, next=())
    assert plan_recovery(saved, []).action == expected


@pytest.mark.parametrize(
    "resolution, expected", [(None, "MANUAL"), ("UNKNOWN", "MANUAL"), ("SUCCEEDED", "COMPLETE")]
)
def test_published_recovery_reports_unresolved_file_effect(
    resolution: run_records.EventStatus | None,
    expected: str,
    locked_run: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = SAVED._replace(
        values={"run_id": "run-1", "publication": "PUBLISHED", "buffer_post_id": "post-1"}, next=()
    )
    locked_run.return_value.get_state.return_value = snapshot
    node = "RETENTION:DELETE_SERVER:v1:" + "1" * 64
    intent = Event(
        node,
        "STARTED",
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        datetime(2026, 12, 20, tzinfo=UTC),
    )
    events = [intent] if resolution is None else [intent, replace(intent, status=resolution)]
    monkeypatch.setattr(run_records, "read", lambda _: events)
    booking, publisher = Mock(), Mock()

    plan = inspect_recovery("run-1", locked_run, read_booking=booking, publisher=publisher)

    assert plan.action == expected
    if expected == "MANUAL":
        assert plan.reason == "RETENTION_EFFECT_UNVERIFIED"
        assert plan.last_event == (resolution or "STARTED")
        assert plan.retention_event == node
    booking.assert_not_called()
    publisher.result.assert_not_called()
    publisher.schedule.assert_not_called()


def test_cancelled_publication_requires_review_and_inspects_post(locked_run: Mock) -> None:
    snapshot = SAVED._replace(
        values={
            "run_id": "run-1",
            "approval_digest": "1" * 64,
            "buffer_post_id": "post-1",
            "publication": "CANCELLED",
        },
        next=(),
    )
    plan = plan_recovery(snapshot, [])
    assert (plan.action, plan.reason) == ("MANUAL", "BOOKING_CANCELLED_REQUIRES_REVIEW")

    locked_run.return_value.get_state.return_value = snapshot
    publisher = Mock()
    publisher.result.return_value = PostResult("CANCELLED", None)
    inspected = inspect_recovery(
        "run-1", locked_run, read_booking=lambda _: BOOKING, publisher=publisher
    )
    publisher.result.assert_called_once_with("post-1")
    publisher.schedule.assert_not_called()
    assert (inspected.action, inspected.reason, inspected.post) == (
        "MANUAL",
        "POST_CANCELLED",
        PostResult("CANCELLED", None),
    )

    publisher.result.reset_mock()
    publisher.result.return_value = PostResult("PUBLISHED", None)
    published_plan = inspect_recovery(
        "run-1", locked_run, read_booking=lambda _: BOOKING, publisher=publisher
    )
    assert (published_plan.action, published_plan.reason, published_plan.post) == (
        "MANUAL",
        "BOOKING_CANCELLED_REQUIRES_REVIEW",
        PostResult("PUBLISHED", None),
    )


@pytest.mark.parametrize(
    "sync_status, expected_checked, expected_unchecked",
    [
        (None, "POST_CANCELLED_NOTION_UNSYNCED", "BOOKING_CANCELLED_NOTION_UNSYNCED"),
        ("PENDING", "POST_CANCELLED_NOTION_UNSYNCED", "BOOKING_CANCELLED_NOTION_UNSYNCED"),
        ("SENT", "POST_CANCELLED_NOTION_UNSYNCED", "BOOKING_CANCELLED_NOTION_UNSYNCED"),
        ("DONE", "POST_CANCELLED", "BOOKING_CANCELLED_REQUIRES_REVIEW"),
        ("UNKNOWN", "POST_CANCELLED_NOTION_UNKNOWN", "BOOKING_CANCELLED_NOTION_UNKNOWN"),
    ],
)
def test_cancelled_publication_reports_notion_sync_status(
    locked_run: Mock,
    sync_status: resources.Status | None,
    expected_checked: str,
    expected_unchecked: str,
) -> None:
    page_id = "a" * 32
    expected_digest = sha256(
        json.dumps([page_id, "post-1", "CANCELLED"]).encode("utf-8")
    ).hexdigest()
    card_record = resources.Record(
        "notion:publications:video-1:v1", "DONE", page_id, None, "source-1", "3" * 64, False
    )
    snapshot = SAVED._replace(
        values={
            "run_id": "run-1",
            "approval_digest": "1" * 64,
            "buffer_post_id": "post-1",
            "notion_id": page_id,
            "video_id": "video-1",
            "video_version": 1,
            "publication": "CANCELLED",
        },
        next=(),
    )
    locked_run.return_value.get_state.return_value = snapshot
    record = (
        None
        if sync_status is None
        else resources.Record(
            "notion:publication_cancelled:video-1:v1",
            sync_status,
            page_id,
            None,
            "source-1",
            expected_digest,
            False,
        )
    )
    publisher = Mock()
    publisher.result.return_value = PostResult("CANCELLED", None)
    checked = inspect_recovery(
        "run-1",
        locked_run,
        read_booking=lambda _: BOOKING,
        publisher=publisher,
        read_cancelled_sync=lambda _: record,
        read_publication_card=lambda _: card_record,
    )
    assert (checked.action, checked.reason, checked.post) == (
        "MANUAL",
        expected_checked,
        PostResult("CANCELLED", None),
    )

    unchecked = inspect_recovery(
        "run-1",
        locked_run,
        read_booking=lambda _: BOOKING,
        publisher=None,
        read_cancelled_sync=lambda _: record,
        read_publication_card=lambda _: card_record,
    )
    assert (unchecked.action, unchecked.reason, unchecked.post) == (
        "MANUAL",
        expected_unchecked,
        None,
    )


@pytest.mark.parametrize(
    "case",
    [
        "wrong_page_id",
        "wrong_parent_id",
        "wrong_content_hash",
        "missing_card",
        "card_not_done",
        "no_card_reader",
    ],
)
def test_cancelled_publication_done_evidence_mismatch_is_unverified(
    locked_run: Mock, case: str
) -> None:
    page_id = "a" * 32
    expected_digest = sha256(
        json.dumps([page_id, "post-1", "CANCELLED"]).encode("utf-8")
    ).hexdigest()
    snapshot = SAVED._replace(
        values={
            "run_id": "run-1",
            "approval_digest": "1" * 64,
            "buffer_post_id": "post-1",
            "notion_id": page_id,
            "video_id": "video-1",
            "video_version": 1,
            "publication": "CANCELLED",
        },
        next=(),
    )
    locked_run.return_value.get_state.return_value = snapshot
    sync_record = resources.Record(
        "notion:publication_cancelled:video-1:v1",
        "DONE",
        "b" * 32 if case == "wrong_page_id" else page_id,
        None,
        "other-source" if case == "wrong_parent_id" else "source-1",
        "0" * 64 if case == "wrong_content_hash" else expected_digest,
        False,
    )
    card_record: resources.Record | None = (
        None
        if case == "missing_card"
        else resources.Record(
            "notion:publications:video-1:v1",
            "SENT" if case == "card_not_done" else "DONE",
            page_id,
            None,
            "source-1",
            "3" * 64,
            False,
        )
    )
    card_reader: recovery.BookingLookup | None = (
        None if case == "no_card_reader" else (lambda _: card_record)
    )
    publisher = Mock()
    publisher.result.return_value = PostResult("CANCELLED", None)

    checked = inspect_recovery(
        "run-1",
        locked_run,
        read_booking=lambda _: BOOKING,
        publisher=publisher,
        read_cancelled_sync=lambda _: sync_record,
        read_publication_card=card_reader,
    )
    assert (checked.action, checked.reason, checked.post) == (
        "MANUAL",
        "POST_CANCELLED_NOTION_UNVERIFIED",
        PostResult("CANCELLED", None),
    )

    unchecked = inspect_recovery(
        "run-1",
        locked_run,
        read_booking=lambda _: BOOKING,
        publisher=None,
        read_cancelled_sync=lambda _: sync_record,
        read_publication_card=card_reader,
    )
    assert (unchecked.action, unchecked.reason, unchecked.post) == (
        "MANUAL",
        "BOOKING_CANCELLED_NOTION_UNVERIFIED",
        None,
    )
