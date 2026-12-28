"""Read real checkpoints and ledgers; only graph effects and publisher responses are fake."""

import os
from collections.abc import Iterator
from typing import cast
from unittest.mock import Mock

import pytest
from test_graph import Run  # type: ignore[import-not-found]  # tests is not a package
from test_runs import on_db  # type: ignore[import-not-found]
from test_video_reviews import Reviewing, run_id  # type: ignore[import-not-found]

from adapters import resources, run_records, videos
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import ManualRequiredError, RetryableError
from ports.publisher import PostResult
from reelforge import recovery
from reelforge.state import State

__all__ = ["run_id"]  # pytest discovers the shared isolated-run fixture.

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="Requires isolated PostgreSQL")


@pytest.fixture
def recovery_id(run_id: str) -> Iterator[str]:
    yield run_id
    with connect() as conn:
        conn.execute("delete from external_resources where run_id = %s", (run_id,))


def test_recovery_reads_missing_discard_then_reopens_after_proceed_repairs_it(
    recovery_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = Reviewing(recovery_id)
    with monkeypatch.context() as patch:
        patch.setattr(videos, "add_review", Mock(side_effect=RetryableError("interrupted write")))
        review.answer("discard", feedback="synthetic discard reason")
    assert videos.reviews(recovery_id) == []
    review.run.calls.clear()
    state = review.now.values.copy()
    events = run_records.read(recovery_id)
    sent = review.slack.sent.copy()
    publisher = Mock()

    for _ in range(2):
        diagnostic = Run()
        plan = recovery.inspect_saved_run(recovery_id, on_db(diagnostic), publisher=publisher)
        assert (plan.action, plan.reason) == ("MANUAL", "VIDEO_REVIEW_NOT_RECORDED")
        assert diagnostic.calls == []
        assert videos.reviews(recovery_id) == []
        assert run_records.read(recovery_id) == events

    # A fresh graph opens a fresh connection; only the existing execution path repairs the row.
    review.proceed()
    recorded = videos.reviews(recovery_id)
    assert len(recorded) == 1
    assert (recorded[0].decision, recorded[0].video_version) == ("discard", 1)
    assert recorded[0].reason == "synthetic discard reason"
    for _ in range(2):
        diagnostic = Run()
        plan = recovery.inspect_saved_run(recovery_id, on_db(diagnostic), publisher=publisher)
        assert (plan.action, plan.reason) == ("COMPLETE", "NO_SAVED_STEP")
        assert diagnostic.calls == []
        assert review.proceed().values == state
        assert videos.reviews(recovery_id) == recorded
    assert review.run.calls == []
    assert review.slack.sent == sent
    assert not publisher.mock_calls
    assert run_records.read(recovery_id) == events
    assert len(videos.videos(recovery_id)) == 1


def test_recovery_preserves_conflicting_discard_evidence(recovery_id: str) -> None:
    review = Reviewing(recovery_id)
    review.answer("discard", feedback="saved decision")
    with connect() as conn:
        conn.execute(
            "update review_records set reason = 'conflicting record' where run_id = %s",
            (recovery_id,),
        )
    before = videos.reviews(recovery_id)
    events = run_records.read(recovery_id)

    plan = recovery.inspect_saved_run(recovery_id, on_db(Run()))

    assert (plan.action, plan.reason) == ("MANUAL", "VIDEO_REVIEW_UNVERIFIED")
    assert videos.reviews(recovery_id) == before
    assert run_records.read(recovery_id) == events


@pytest.mark.parametrize(
    "error, reason",
    [
        (RetryableError("temporary read outage"), "VIDEO_REVIEW_LOOKUP_FAILED"),
        (ManualRequiredError("read outcome unknown"), "VIDEO_REVIEW_UNVERIFIED"),
    ],
)
def test_recovery_holds_on_review_lookup_errors(
    recovery_id: str, monkeypatch: pytest.MonkeyPatch, error: Exception, reason: str
) -> None:
    review = Reviewing(recovery_id)
    review.answer("discard", feedback="saved decision")
    before = videos.reviews(recovery_id)
    with monkeypatch.context() as patch:
        patch.setattr(videos, "reviews", Mock(side_effect=error))
        plan = recovery.inspect_saved_run(recovery_id, on_db(Run()))
    assert (plan.action, plan.reason) == ("MANUAL", reason)
    assert videos.reviews(recovery_id) == before
    assert recovery.inspect_saved_run(recovery_id, on_db(Run())).action == "COMPLETE"


@pytest.mark.parametrize("evidence", ["missing", "busy", "mismatch", "done", "unknown", "outage"])
def test_recovery_binds_booking_to_saved_approval_without_repeating_effects(
    recovery_id: str, evidence: str
) -> None:
    def later(_: State) -> State:
        raise RetryableError("stopped before result lookup")

    review = Reviewing(recovery_id, Run(V01=later))
    with pytest.raises(RetryableError):
        review.answer("approve")
    # answer raised before Reviewing could replace now; read the saved state on a fresh connection.
    with open_run(recovery_id) as saver:
        state = cast(
            State,
            on_db(Run())(saver).get_state({"configurable": {"thread_id": recovery_id}}).values,
        )
    assert state["buffer_post_id"]
    request = videos.reviews(recovery_id)[-1].request
    assert request is not None
    claim = None
    if evidence != "missing":
        claim = resources.claim(
            "buffer",
            "publication",
            f"{recovery_id}:{request.digest()}",
            request.video_version,
            content_hash=request.digest(),
            run_id=recovery_id,
        )
        if evidence != "busy":
            resources.mark_sent(claim)
            resources.done(claim, state["buffer_post_id"])
        if evidence == "mismatch":
            with connect() as conn:
                conn.execute(
                    "update external_resources set content_hash = %s where operation_key = %s",
                    ("f" * 64, claim.operation_key),
                )
    events = run_records.read(recovery_id)
    records = videos.reviews(recovery_id)
    booking = resources.read(claim.operation_key) if claim else None
    publisher = Mock()
    publisher.result.return_value = PostResult(
        "UNKNOWN" if evidence == "unknown" else "PUBLISHED", None
    )
    if evidence == "outage":
        publisher.result.side_effect = RetryableError("temporary provider outage")
    review.run.calls.clear()

    diagnostic = Run()
    plan = recovery.inspect_saved_run(recovery_id, on_db(diagnostic), publisher=publisher)

    expected = {
        "missing": ("MANUAL", "BOOKING_EVIDENCE_INCOMPLETE"),
        "busy": ("MANUAL", "BOOKING_IN_PROGRESS"),
        "mismatch": ("MANUAL", "POST_LOOKUP_FAILED"),
        "done": ("VERIFY_POST", "LOOK_UP_POST_BEFORE_RESUMING"),
        "unknown": ("MANUAL", "POST_STATUS_UNKNOWN"),
        "outage": ("MANUAL", "POST_LOOKUP_FAILED"),
    }
    assert (plan.action, plan.reason) == expected[evidence]
    if evidence in ("done", "unknown", "outage"):
        publisher.result.assert_called_once_with(state["buffer_post_id"])
    else:
        publisher.result.assert_not_called()
    publisher.schedule.assert_not_called()
    assert videos.reviews(recovery_id) == records
    assert run_records.read(recovery_id) == events
    assert diagnostic.calls == []
    assert not review.run.calls
    if claim:
        assert resources.read(claim.operation_key) == booking
