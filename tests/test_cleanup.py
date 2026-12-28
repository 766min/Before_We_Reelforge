import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt

from adapters import migrate, run_records
from adapters.checkpoint import open_run
from adapters.run_records import Event, EventStatus
from common.exceptions import ManualRequiredError, RetryableError
from reelforge import cleanup
from reelforge.cleanup import (
    RetentionFacts,
    TrashConfirmation,
    VideoTarget,
    delete_local_video,
    process_retention,
    read_pending_approval,
    retention_action,
)
from reelforge.state import State

DECIDED = datetime(2026, 12, 20, tzinfo=UTC)
DUE = DECIDED + timedelta(days=7)
SERVER = VideoTarget("run-1", "video-1", 1, "1" * 64, "SERVER", "private/clip.mp4")
REJECTED = replace(SERVER, place="REJECTED", file_ref="drive-video-1")
DISCARDED = RetentionFacts(
    SERVER,
    "DISCARDED_BEFORE_APPROVAL",
    "UNPUBLISHED",
    DECIDED,
    "review-1",
    owned_video=True,
    cleanup_allowed=True,
    server_only=True,
)
AFTER_APPROVAL = replace(
    DISCARDED, target=REJECTED, disposition="DISCARDED_AFTER_APPROVAL", decided_by="admin-1"
)


def test_discarded_server_video_uses_decision_time_at_seven_day_boundary() -> None:
    assert retention_action(DISCARDED, DUE - timedelta(microseconds=1)) == "WAIT"
    assert retention_action(DISCARDED, DUE) == "DELETE_SERVER"


@contextmanager
def protected(_: VideoTarget) -> Iterator[bool]:
    yield True


@pytest.fixture
def journal(monkeypatch: pytest.MonkeyPatch) -> list[Event]:
    events: list[Event] = []
    notices: set[str] = set()
    locked = False

    @contextmanager
    def open_run(run_id: str) -> Iterator[InMemorySaver]:
        nonlocal locked
        assert run_id == SERVER.run_id
        if locked:
            raise RetryableError("locked")
        locked = True
        try:
            yield InMemorySaver()
        finally:
            locked = False

    def event(_: str, node: str, status: EventStatus, *, error: str | None = None) -> None:
        assert locked
        events.append(Event(node, status, None, None, None, None, None, error, None, DUE))

    def claim_notice(_: str, node: str, key: str) -> bool:
        if key in notices:
            return False
        notices.add(key)
        event(SERVER.run_id, node, "NOTIFIED")
        return True

    def execute(_: str, args: tuple[str, str]) -> None:
        event(args[0], args[1], "STARTED")

    db = MagicMock()
    db.__enter__.return_value.execute.side_effect = execute
    monkeypatch.setattr(cleanup, "open_run", open_run)
    monkeypatch.setattr(cleanup, "connect", lambda: db)
    monkeypatch.setattr(run_records, "read", lambda _: events.copy())
    monkeypatch.setattr(run_records, "finished", event)
    monkeypatch.setattr(run_records, "claim_notice", claim_notice)
    return events


def test_pending_video_notifies_once_without_cleanup(journal: list[Event]) -> None:
    send, effect = Mock(), Mock()
    pending = replace(DISCARDED, disposition="AWAITING_APPROVAL", publication="UNKNOWN")
    for _ in range(2):
        process_retention(
            SERVER, now=DUE, read=lambda _: pending, notify=send, delete_server=effect
        )
    send.assert_called_once_with(SERVER, None, "NOTIFY_APPROVAL")
    effect.assert_not_called()
    assert any(event.status == "NOTIFIED" for event in journal)


def test_discard_alert_names_deciding_admin(journal: list[Event]) -> None:
    send, drive = Mock(), Mock()
    result = process_retention(
        REJECTED, now=DUE, read=lambda _: AFTER_APPROVAL, notify=send, files=drive, hold=protected
    )
    assert result.outcome == "NOTIFIED"
    send.assert_called_once_with(REJECTED, "admin-1", "NOTIFY_DISCARD")
    drive.trash_video.assert_not_called()


def test_valid_admin_confirmation_trashes_same_drive_file(journal: list[Event]) -> None:
    drive = Mock()
    confirmed = TrashConfirmation(REJECTED, "review-1", "admin-1", "ADMIN", DUE, "answer-1")
    result = process_retention(
        REJECTED,
        now=DUE,
        read=lambda _: AFTER_APPROVAL,
        files=drive,
        hold=protected,
        confirmation=confirmed,
        read_confirmation=lambda _saver, _run, _ref: confirmed,
    )
    assert result.outcome == "APPLIED"
    drive.trash_video.assert_called_once_with(
        REJECTED.file_ref, REJECTED.sha256, REJECTED.run_id, REJECTED.version
    )
    assert [event.status for event in journal] == ["STARTED", "SUCCEEDED"]


@pytest.mark.parametrize("lost_response", [False, True])
def test_trash_audit_keeps_the_confirmation_used_for_the_only_effect(
    lost_response: bool, journal: list[Event]
) -> None:
    drive = Mock()
    if lost_response:
        drive.trash_video.side_effect = RetryableError("private provider response")
    first = TrashConfirmation(REJECTED, "review-1", "admin-2", "ADMIN", DUE, "answer-1")
    second = replace(first, actor="admin-3", at=DUE + timedelta(seconds=1), answer_ref="answer-2")
    stored = {first.answer_ref: first, second.answer_ref: second}

    def apply(confirmation: TrashConfirmation) -> cleanup.RetentionResult:
        return process_retention(
            REJECTED,
            now=second.at,
            read=lambda _: AFTER_APPROVAL,
            files=drive,
            hold=protected,
            confirmation=confirmation,
            read_confirmation=lambda _saver, _run, ref: stored.get(ref),
        )

    assert apply(first).outcome == ("MANUAL" if lost_response else "APPLIED")
    assert apply(second).outcome == ("MANUAL" if lost_response else "ALREADY_RECORDED")
    drive.trash_video.assert_called_once()
    assert [event.status for event in journal] == [
        "STARTED",
        "UNKNOWN" if lost_response else "SUCCEEDED",
    ]
    intent, result = journal
    assert intent.node == result.node
    _, delimiter, evidence = result.node.partition(":CONFIRMATION:")
    assert delimiter
    assert json.loads(evidence) == {
        "answer_ref": first.answer_ref,
        "actor": first.actor,
        "at": first.at.isoformat(),
    }
    assert intent.answer_no is None and result.answer_no is None
    assert result.error == ("EFFECT_RESULT_UNVERIFIED" if lost_response else None)


@pytest.mark.parametrize("different_record", [False, True])
def test_trash_requires_the_matching_persisted_confirmation(
    different_record: bool, journal: list[Event]
) -> None:
    drive = Mock()
    confirmation = TrashConfirmation(REJECTED, "review-1", "admin-1", "ADMIN", DUE, "answer-1")
    lookup = (
        Mock(return_value=replace(confirmation, actor="other-admin")) if different_record else None
    )
    result = process_retention(
        REJECTED,
        now=DUE,
        read=lambda _: AFTER_APPROVAL,
        files=drive,
        hold=protected,
        confirmation=confirmation,
        read_confirmation=lookup,
    )
    assert result.reason == "CONFIRMATION_RECORD_UNVERIFIED"
    assert [event.status for event in journal] == ["WAITING"]
    drive.trash_video.assert_not_called()


@pytest.mark.parametrize(
    "variant", ["user", "early", "old_decision", "different_file", "invalid_actor", "invalid_ref"]
)
def test_trash_confirmation_must_match_current_target_and_policy(variant: str) -> None:
    accepted = TrashConfirmation(REJECTED, "review-1", "admin-1", "ADMIN", DUE, "answer-1")
    rejected = {
        "user": replace(accepted, role="USER"),
        "early": replace(accepted, at=DUE - timedelta(seconds=1)),
        "old_decision": replace(accepted, decision_ref="review-0"),
        "different_file": replace(accepted, target=replace(REJECTED, file_ref="drive-video-2")),
        "invalid_actor": replace(accepted, actor="admin@example.invalid"),
        "invalid_ref": replace(accepted, answer_ref="private/answer-1"),
    }[variant]
    assert retention_action(AFTER_APPROVAL, DUE, rejected) == "MANUAL"


def test_after_approval_move_uses_existing_id_and_no_early_trash(journal: list[Event]) -> None:
    drive = Mock()
    approved = replace(REJECTED, place="APPROVED")
    result = process_retention(
        approved,
        now=DECIDED,
        read=lambda _: replace(AFTER_APPROVAL, target=approved),
        files=drive,
        hold=protected,
    )
    assert result.action == "MOVE_REJECTED"
    drive.move_video.assert_called_once_with(
        approved.file_ref, approved.sha256, approved.run_id, approved.version, "rejected"
    )
    drive.trash_video.assert_not_called()


@pytest.mark.parametrize(
    "changed",
    [
        replace(SERVER, sha256="2" * 64),
        replace(SERVER, run_id="run-2"),
        replace(SERVER, file_ref="private/other.mp4"),
    ],
)
def test_changed_file_is_held_after_guard_is_acquired(
    changed: VideoTarget, journal: list[Event]
) -> None:
    delete = Mock()
    read = Mock(side_effect=[DISCARDED, replace(DISCARDED, target=changed)])
    result = process_retention(SERVER, now=DUE, read=read, hold=protected, delete_server=delete)
    assert result.reason == "EVIDENCE_CHANGED"
    assert journal[-1].error == "EVIDENCE_CHANGED"
    delete.assert_not_called()


@pytest.mark.parametrize(
    "facts",
    [
        replace(DISCARDED, owned_video=False),
        replace(DISCARDED, cleanup_allowed=False),
        replace(DISCARDED, publication="ACTIVE"),
        replace(DISCARDED, publication="UNKNOWN"),
        replace(DISCARDED, server_only=False),
    ],
)
def test_unsupported_cleanup_has_no_effect(facts: RetentionFacts, journal: list[Event]) -> None:
    delete = Mock()
    result = process_retention(
        SERVER, now=DUE, read=lambda _: facts, hold=protected, delete_server=delete
    )
    assert result.outcome == "MANUAL"
    delete.assert_not_called()
    assert journal[-1].status == "WAITING"


def test_drive_write_requires_exclusive_control(journal: list[Event]) -> None:
    drive = Mock()
    approved = replace(REJECTED, place="APPROVED")
    result = process_retention(
        approved,
        now=DECIDED,
        read=lambda _: replace(AFTER_APPROVAL, target=approved),
        files=drive,
    )
    assert result.outcome == "MANUAL"
    drive.move_video.assert_not_called()


def test_published_server_cleanup_reuses_same_run_lock_and_is_idempotent(
    journal: list[Event],
) -> None:
    published = replace(DISCARDED, disposition="PUBLISHED", publication="PUBLISHED")

    def run(effect: Mock) -> cleanup.RetentionResult:
        return process_retention(
            SERVER, now=DECIDED, read=lambda _: published, hold=protected, delete_server=effect
        )

    def nested(_: VideoTarget) -> None:
        with pytest.raises(RetryableError, match="locked"):
            run(delete)

    delete = Mock(side_effect=nested)
    assert run(delete).outcome == "APPLIED"
    assert run(delete).outcome == "ALREADY_RECORDED"
    delete.assert_called_once_with(SERVER)


def test_lost_cleanup_response_is_recorded_and_never_replayed(journal: list[Event]) -> None:
    delete = Mock(side_effect=RetryableError("simulated response loss"))
    for _ in range(2):
        result = process_retention(
            SERVER, now=DUE, read=lambda _: DISCARDED, hold=protected, delete_server=delete
        )
        assert result.outcome == "MANUAL"
    delete.assert_called_once_with(SERVER)
    assert [event.status for event in journal] == ["STARTED", "UNKNOWN"]


def test_unknown_delete_blocks_a_new_decision_for_the_same_file(journal: list[Event]) -> None:
    delete = Mock(side_effect=RetryableError("simulated response loss"))
    first = process_retention(
        SERVER, now=DUE, read=lambda _: DISCARDED, hold=protected, delete_server=delete
    )
    assert first.reason == "EFFECT_RESULT_UNVERIFIED"

    revised = replace(DISCARDED, decision_ref="review-2")
    retry = Mock()
    held = process_retention(
        SERVER, now=DUE, read=lambda _: revised, hold=protected, delete_server=retry
    )
    assert held.reason == "PRIOR_EFFECT_UNVERIFIED"
    retry.assert_not_called()


def test_unknown_move_blocks_trash_after_location_changes(journal: list[Event]) -> None:
    drive = Mock()
    drive.move_video.side_effect = RetryableError("simulated response loss")
    approved = replace(REJECTED, place="APPROVED")
    moving = replace(AFTER_APPROVAL, target=approved)
    first = process_retention(
        approved, now=DECIDED, read=lambda _: moving, hold=protected, files=drive
    )
    assert first.reason == "EFFECT_RESULT_UNVERIFIED"

    confirmed = TrashConfirmation(REJECTED, "review-1", "admin-1", "ADMIN", DUE, "answer-1")

    def trash() -> cleanup.RetentionResult:
        return process_retention(
            REJECTED,
            now=DUE,
            read=lambda _: AFTER_APPROVAL,
            hold=protected,
            files=drive,
            confirmation=confirmed,
            read_confirmation=lambda _saver, _run, _ref: confirmed,
        )

    lost = journal[-1]
    other_intent = "RETENTION:MOVE_REJECTED:v1:" + "0" * 64
    journal.append(replace(lost, node=other_intent, status="SUCCEEDED", error=None))
    assert trash().reason == "PRIOR_EFFECT_UNVERIFIED"
    drive.trash_video.assert_not_called()
    journal.append(replace(lost, status="SUCCEEDED", error=None))
    assert trash().outcome == "APPLIED"
    drive.trash_video.assert_called_once()


@pytest.mark.parametrize("legacy", [False, True])
def test_unknown_file_effect_holds_the_run_only_without_a_target_key(
    legacy: bool, journal: list[Event]
) -> None:
    first = process_retention(
        SERVER,
        now=DUE,
        read=lambda _: DISCARDED,
        hold=protected,
        delete_server=Mock(side_effect=RetryableError("simulated response loss")),
    )
    assert first.reason == "EFFECT_RESULT_UNVERIFIED"
    if legacy:
        old_node = "RETENTION:DELETE_SERVER:v1:" + "1" * 64
        journal[:] = [replace(event, node=old_node) for event in journal]

    other_file = replace(SERVER, video_id="video-2", file_ref="private/other.mp4")
    other = replace(DISCARDED, target=other_file)
    delete = Mock()
    result = process_retention(
        other_file, now=DUE, read=lambda _: other, hold=protected, delete_server=delete
    )
    if legacy:
        assert result.reason == "PRIOR_EFFECT_UNVERIFIED"
        delete.assert_not_called()
    else:
        assert result.outcome == "APPLIED"
        delete.assert_called_once_with(other_file)


@pytest.mark.skipif("CI" not in os.environ, reason="CI provides the isolated PostgreSQL database")
def test_retention_records_intent_and_result_with_real_run_lock(made_runs: list[str]) -> None:
    migrate.run()
    target = replace(SERVER, run_id=f"retention_{uuid4().hex}")
    made_runs.append(target.run_id)
    run_records.set_status(target.run_id, "DISCARDED")
    facts = replace(DISCARDED, target=target)
    effect = Mock()

    def apply() -> cleanup.RetentionResult:
        return process_retention(
            target, now=DUE, read=lambda _: facts, hold=protected, delete_server=effect
        )

    with open_run(target.run_id), pytest.raises(RetryableError):
        apply()
    effect.assert_not_called()
    assert apply().outcome == "APPLIED"
    assert apply().outcome == "ALREADY_RECORDED"
    effect.assert_called_once_with(target)
    assert [event.status for event in run_records.read(target.run_id)] == ["STARTED", "SUCCEEDED"]


def test_pending_approval_reader_uses_saved_h02_request() -> None:
    saver = InMemorySaver()
    graph: StateGraph[State, None, State, State] = StateGraph(State)

    def h02(state: State) -> dict[str, str]:
        interrupt({"stage": "H02", "request_id": "saved-h02"})
        return {}

    graph.add_node("H02", h02)
    graph.add_edge(START, "H02")
    compiled = graph.compile(checkpointer=saver)

    def build(_: Any) -> CompiledStateGraph[State, None, State, State]:
        return compiled

    compiled.invoke(
        {
            "run_id": SERVER.run_id,
            "dedup_key": "one-topic",
            "config_rev": "one-revision",
            "topic_id": "topic-1",
            "source_refs": [],
            "video_id": SERVER.video_id,
            "video_version": SERVER.version,
            "preview_sha256": SERVER.sha256,
            "preview_ref": SERVER.file_ref,
        },
        {"configurable": {"thread_id": SERVER.run_id}},
    )
    facts = read_pending_approval(SERVER.run_id, build, saver)
    assert facts.target == SERVER
    assert facts.decision_ref == "saved-h02"
    assert retention_action(facts, facts.since + timedelta(days=7)) == "NOTIFY_APPROVAL"


def test_local_delete_checks_bytes_before_invoking_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"test video")
    unlink = Mock()
    monkeypatch.setattr(Path, "unlink", unlink)
    target = replace(SERVER, file_ref=str(video.resolve()))
    with pytest.raises(ManualRequiredError):
        delete_local_video(tmp_path, target)
    unlink.assert_not_called()
    delete_local_video(tmp_path, replace(target, sha256=sha256(b"test video").hexdigest()))
    unlink.assert_called_once_with()
