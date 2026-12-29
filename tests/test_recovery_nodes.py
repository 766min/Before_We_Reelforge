from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal, cast
from unittest.mock import MagicMock, Mock

import pytest
from test_graph import Run  # type: ignore[import-not-found]  # tests is not a package

from adapters import resources, run_records, videos
from common.exceptions import ManualRequiredError, RetryableError
from ports.publisher import PostResult
from reelforge import recovery_nodes
from reelforge.cleanup import VideoTarget
from reelforge.contracts.publication import PublicationRequest
from reelforge.graph import Update, approval_digest
from reelforge.recovery_nodes import CleanupRunVideoNode, RecoverPublicationNode
from reelforge.state import State

VIDEO_BYTES = b"synthetic private video"
type SetBooking = Callable[[videos.Status, resources.Status, str | None, bool], None]


@pytest.fixture
def state(tmp_path: Path) -> State:
    saved = cast(
        State,
        {
            "run_id": "run-1",
            "video_id": "video-1",
            "video_version": 1,
            "preview_ref": str(tmp_path / "run-1" / "video-v001.mp4"),
            "preview_sha256": sha256(VIDEO_BYTES).hexdigest(),
            "caption": "caption",
            "channel_id": "channel",
            "publish_at": "2030-01-01T00:00:00+00:00",
            "reviewer_id": "admin-1",
            "reviewed_at": "2026-12-29T00:00:00+00:00",
            "decision": "approve",
            "qc": True,
            "drive_file_id": "drive-1",
            "notion_id": "notion-1",
            "selected_id": "selected",
            "results": {"selected": {"candidate_id": "candidate-1", "revision": 1}},
            "buffer_post_id": "",
            "publication": "UNKNOWN",
            "cleanup_verified": True,
        },
    )
    saved["approval_digest"] = approval_digest(saved)
    return saved


@pytest.fixture
def ledger(state: State, monkeypatch: pytest.MonkeyPatch) -> SetBooking:
    def set_booking(
        published: videos.Status, status: resources.Status, post_id: str | None, busy: bool
    ) -> None:
        request = PublicationRequest(
            run_id=state["run_id"],
            video_id=state["video_id"],
            video_version=state["video_version"],
            video_sha256=state["preview_sha256"],
            caption=state["caption"],
            channel_id=state["channel_id"],
            publish_at=state["publish_at"],
        )
        selected = state["results"][state["selected_id"]]
        video = videos.Video(
            request.run_id,
            request.video_id,
            request.video_version,
            selected["candidate_id"],
            selected["revision"],
            request.video_sha256,
            state["drive_file_id"],
        )
        review = videos.Review(
            request.run_id,
            1,
            request.video_id,
            request.video_version,
            "approve",
            state["reviewer_id"],
            datetime.fromisoformat(state["reviewed_at"]),
            request=request,
        )
        monkeypatch.setattr(videos, "videos", lambda run: [video] if run == request.run_id else [])
        monkeypatch.setattr(
            videos, "reviews", lambda run: [review] if run == request.run_id else []
        )
        monkeypatch.setattr(
            videos, "publication", lambda run: videos.Publication(run, request.digest(), published)
        )
        key = resources.operation_key(
            "buffer", "publication", f"{request.run_id}:{request.digest()}", request.video_version
        )
        record = resources.Record(key, status, post_id, None, None, request.digest(), busy)
        monkeypatch.setattr(resources, "read", lambda found: record if found == key else None)

    return set_booking


def test_x01_recovers_known_reservation_without_permitting_cleanup(
    state: State,
    ledger: SetBooking,
    tmp_path: Path,
) -> None:
    ledger("UNKNOWN", "DONE", "known-post", False)
    result = Mock(return_value=PostResult("SCHEDULED", None))
    allowed = Mock()

    update = RecoverPublicationNode(result, tmp_path, allowed)(state)

    assert update["buffer_post_id"] == "known-post"
    assert update["publication"] == "PENDING"
    assert update["cleanup_verified"] is False
    result.assert_called_once_with("known-post")
    allowed.assert_not_called()


@pytest.mark.parametrize(
    ("status", "post_id", "busy"),
    [("DONE", "post", True), ("SENT", None, False), ("UNKNOWN", None, False)],
)
def test_x01_holds_without_lookup_when_the_booking_is_unresolved(
    state: State,
    ledger: SetBooking,
    tmp_path: Path,
    status: resources.Status,
    post_id: str | None,
    busy: bool,
) -> None:
    ledger("UNKNOWN", status, post_id, busy)
    result = Mock()
    update = RecoverPublicationNode(result, tmp_path, Mock())(state)
    assert update["publication"] == "UNKNOWN" and update["cleanup_verified"] is False
    result.assert_not_called()


@pytest.mark.parametrize("status", ["PUBLISHED", "UNKNOWN", "FAILED", None])
def test_x01_readback_cannot_complete_f01_or_prove_reservation_absence(
    state: State,
    ledger: SetBooking,
    tmp_path: Path,
    status: Literal["PUBLISHED", "UNKNOWN", "FAILED"] | None,
) -> None:
    ledger("UNKNOWN", "DONE", "post", False)
    result = Mock(return_value=PostResult(status or "UNKNOWN", None))
    if status is None:
        result.side_effect = RetryableError("provider unavailable")
    update = RecoverPublicationNode(result, tmp_path, Mock())(state)
    assert update["publication"] == "UNKNOWN" and update["cleanup_verified"] is False
    assert "verification_ref" not in update
    result.assert_called_once_with("post")


def test_x01_holds_if_checkpoint_has_a_different_post(
    state: State, ledger: SetBooking, tmp_path: Path
) -> None:
    ledger("UNKNOWN", "DONE", "post", False)
    state["buffer_post_id"] = "other-post"
    result = Mock()
    update = RecoverPublicationNode(result, tmp_path, Mock())(state)
    assert update["publication"] == "UNKNOWN" and update["cleanup_verified"] is False
    result.assert_not_called()


@pytest.fixture
def journal(monkeypatch: pytest.MonkeyPatch) -> list[run_records.Event]:
    events: list[run_records.Event] = []

    def append(node: str, status: run_records.EventStatus, error: str | None = None) -> None:
        events.append(
            run_records.Event(
                node, status, None, None, None, None, None, error, None, datetime.now(UTC)
            )
        )

    db = MagicMock()
    db.__enter__.return_value.execute.side_effect = lambda _, args: append(args[1], "STARTED")
    monkeypatch.setattr(recovery_nodes, "connect", lambda: db)
    monkeypatch.setattr(run_records, "read", lambda _: events.copy())
    monkeypatch.setattr(
        run_records,
        "finished",
        lambda run, node, status, *, error=None: append(node, status, error),
    )
    return events


@pytest.fixture
def video_file(state: State) -> Path:
    target = Path(state["preview_ref"])
    target.parent.mkdir()
    target.write_bytes(VIDEO_BYTES)
    return target


def test_c01_records_intent_before_effect_and_reuses_completed_effect(
    state: State,
    ledger: SetBooking,
    journal: list[run_records.Event],
    video_file: Path,
    tmp_path: Path,
) -> None:
    ledger("FAILED", "PENDING", None, False)
    result = Mock()
    allowed = Mock(return_value=True)
    state.update(RecoverPublicationNode(result, tmp_path, allowed)(state))  # type: ignore[typeddict-item]
    assert state["cleanup_verified"] is True

    def remove(target: VideoTarget) -> None:
        assert target.file_ref == str(video_file)
        assert [event.status for event in journal] == ["STARTED"]
        video_file.rename(video_file.with_name("removed-in-test.mp4"))

    remove_video = Mock(side_effect=remove)
    cleanup = CleanupRunVideoNode(tmp_path, allowed, lambda _: nullcontext(True), remove_video)
    assert cleanup(state) == {}
    assert cleanup(state) == {}
    remove_video.assert_called_once()
    result.assert_not_called()
    assert [event.status for event in journal] == ["STARTED", "SUCCEEDED"]
    assert journal[0].node == journal[1].node


def test_c01_holds_if_file_reappears_after_recorded_success(
    state: State,
    ledger: SetBooking,
    journal: list[run_records.Event],
    video_file: Path,
    tmp_path: Path,
) -> None:
    ledger("FAILED", "PENDING", None, False)
    state["publication"] = "FAILED"
    remove = Mock(side_effect=lambda _: video_file.rename(video_file.with_name("removed.mp4")))
    cleanup = CleanupRunVideoNode(
        tmp_path, Mock(return_value=True), lambda _: nullcontext(True), remove
    )
    assert cleanup(state) == {}
    video_file.write_bytes(b"replacement video")

    with pytest.raises(ManualRequiredError):
        cleanup(state)

    remove.assert_called_once()
    assert [event.status for event in journal] == ["STARTED", "SUCCEEDED"]


def test_c01_holds_if_storage_guard_suppresses_an_effect_error(
    state: State,
    ledger: SetBooking,
    journal: list[run_records.Event],
    video_file: Path,
    tmp_path: Path,
) -> None:
    ledger("FAILED", "PENDING", None, False)
    state["publication"] = "FAILED"

    @contextmanager
    def hold(_: VideoTarget) -> Iterator[bool]:
        try:
            yield True
        except ManualRequiredError:
            pass

    remove = Mock(side_effect=RetryableError("effect response lost"))
    with pytest.raises(ManualRequiredError):
        CleanupRunVideoNode(tmp_path, Mock(return_value=True), hold, remove)(state)

    remove.assert_called_once()
    assert [event.status for event in journal] == ["STARTED", "UNKNOWN"]


@pytest.mark.parametrize("change", ["file", "booking", "authority", "guard"])
def test_c01_checks_current_protected_evidence_before_any_effect(
    state: State,
    ledger: SetBooking,
    journal: list[run_records.Event],
    video_file: Path,
    tmp_path: Path,
    change: str,
) -> None:
    ledger("FAILED", "PENDING", None, False)
    state["publication"] = "FAILED"
    allowed = Mock(return_value=True)

    @contextmanager
    def hold(target: VideoTarget) -> Iterator[bool]:
        if change == "file":
            video_file.write_bytes(b"new bytes")
        if change == "booking":
            ledger("UNKNOWN", "DONE", "active-post", False)
        if change == "authority":
            allowed.return_value = False
        yield change != "guard"

    remove = Mock()
    with pytest.raises(ManualRequiredError):
        CleanupRunVideoNode(tmp_path, allowed, hold, remove)(state)
    assert not journal
    remove.assert_not_called()


@pytest.mark.parametrize("change", ["run", "version", "selection", "path"])
def test_c01_rejects_a_target_outside_the_current_approval(
    state: State, ledger: SetBooking, video_file: Path, tmp_path: Path, change: str
) -> None:
    ledger("FAILED", "PENDING", None, False)
    state["publication"] = "FAILED"
    if change == "run":
        state["run_id"] = "run-2"
    elif change == "version":
        state["video_version"] = 2
    elif change == "selection":
        state["results"][state["selected_id"]]["revision"] = 2
    else:
        state["preview_ref"] = str(video_file.with_name("unowned.mp4"))
    state["approval_digest"] = approval_digest(state)
    remove = Mock()
    with pytest.raises(ManualRequiredError):
        CleanupRunVideoNode(tmp_path, Mock(return_value=True), lambda _: nullcontext(True), remove)(
            state
        )
    remove.assert_not_called()


@pytest.mark.parametrize("loss", ["effect_reply", "result_record"])
def test_c01_does_not_repeat_effect_after_an_unconfirmed_result(
    state: State,
    ledger: SetBooking,
    journal: list[run_records.Event],
    video_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    loss: str,
) -> None:
    ledger("FAILED", "PENDING", None, False)
    state["publication"] = "FAILED"
    remove = Mock()
    if loss == "effect_reply":
        remove.side_effect = RetryableError("effect response lost")
    else:
        monkeypatch.setattr(
            run_records, "finished", Mock(side_effect=RetryableError("write failed"))
        )
    cleanup = CleanupRunVideoNode(
        tmp_path, Mock(return_value=True), lambda _: nullcontext(True), remove
    )
    for _ in range(2):
        with pytest.raises(ManualRequiredError):
            cleanup(state)
    remove.assert_called_once()
    assert [event.status for event in journal] == (
        ["STARTED", "UNKNOWN"] if loss == "effect_reply" else ["STARTED"]
    )


def test_graph_confirm_not_done_rechecks_c01_without_repeating_x01_or_booking(
    state: State,
    ledger: SetBooking,
    journal: list[run_records.Event],
    video_file: Path,
    tmp_path: Path,
) -> None:
    def book(saved: State) -> Update:
        state.update(saved)
        ledger("FAILED", "PENDING", None, False)
        return {"publication": "FAILED"}

    def render(_: State) -> Update:
        return {
            "video_id": state["video_id"],
            "video_version": state["video_version"],
            "preview_ref": state["preview_ref"],
            "preview_sha256": state["preview_sha256"],
            "caption": state["caption"],
            "channel_id": state["channel_id"],
            "publish_at": state["publish_at"],
            "qc": True,
        }

    result = Mock()
    remove = Mock()
    allowed = Mock(side_effect=[True, False, True, True])
    run = Run(
        M03=render,
        B01=book,
        X01=RecoverPublicationNode(result, tmp_path, allowed),
        C01=CleanupRunVideoNode(tmp_path, allowed, lambda _: nullcontext(True), remove),
    ).start()
    run.approve()
    assert run.waiting["node"] == "C01"
    video_file.write_bytes(b"changed while waiting")
    run.resume(run.answer(decision="not_done", feedback="Checked the original target"))
    assert run.waiting["node"] == "C01"
    assert run.calls.count("B01") == run.calls.count("X01") == 1
    assert run.calls.count("C01") == 2 and not journal
    remove.assert_not_called()
    result.assert_not_called()


@pytest.mark.parametrize(
    ("lookup", "expected_error"),
    [
        (PostResult("CANCELLED", None), "예약이 취소됐습니다. Buffer와 인스타그램을 확인하세요."),
        (PostResult("SCHEDULED", None), "예약이 취소됐습니다. Buffer와 인스타그램을 확인하세요."),
        (PostResult("PUBLISHED", None), "게시가 확인되었습니다. 게시 기록을 확인하세요."),
        (RetryableError("temp"), "예약이 취소됐습니다. Buffer와 인스타그램을 확인하세요."),
        (ManualRequiredError("manual"), "예약이 취소됐습니다. Buffer와 인스타그램을 확인하세요."),
        (OSError("net"), "예약이 취소됐습니다. Buffer와 인스타그램을 확인하세요."),
    ],
)
def test_x01_preserves_cancelled_ledger_even_on_result_error(
    state: State,
    ledger: SetBooking,
    tmp_path: Path,
    lookup: PostResult | BaseException,
    expected_error: str,
) -> None:
    ledger("CANCELLED", "DONE", "known-post", False)
    result = (
        Mock(side_effect=lookup) if isinstance(lookup, BaseException) else Mock(return_value=lookup)
    )
    allowed = Mock()

    update = RecoverPublicationNode(result, tmp_path, allowed)(state)

    assert update == {
        "buffer_post_id": "known-post",
        "publication": "CANCELLED",
        "cleanup_verified": False,
        "publication_error": expected_error,
    }
    result.assert_called_once_with("known-post")
    allowed.assert_not_called()


def test_x01_records_cancelled_from_lookup_when_ledger_not_cancelled(
    state: State,
    ledger: SetBooking,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ledger("SCHEDULED", "DONE", "known-post", False)
    saved: list[tuple[str, str | None]] = []

    def record_cancel(
        request: object, status: str, *, buffer_post_id: str | None = None, **kw: object
    ) -> object:
        saved.append((status, buffer_post_id))
        return object()

    monkeypatch.setattr("reelforge.recovery_nodes.videos.save_publication", record_cancel)
    result = Mock(return_value=PostResult("CANCELLED", None))
    update = RecoverPublicationNode(result, tmp_path, Mock())(state)
    assert update == {
        "buffer_post_id": "known-post",
        "publication": "CANCELLED",
        "cleanup_verified": False,
        "publication_error": "예약이 취소됐습니다. Buffer와 인스타그램을 확인하세요.",
    }
    assert saved == [("CANCELLED", "known-post")]
