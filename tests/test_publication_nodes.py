"""B01과 V01을 PostgreSQL과 가짜 외부 서비스로 검증한다."""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import Event
from typing import Any, cast
from uuid import uuid4

import pytest
from langgraph.checkpoint.postgres import PostgresSaver
from test_graph import Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다
from test_publish_record_node import (  # type: ignore[import-not-found]  # tests는 패키지가 아니다
    PAGE,
    REEL,
)

from adapters import migrate, run_records, videos
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.publisher import PostResult
from ports.records import RecordStore
from reelforge.contracts.publication import PublicationRequest, VideoRef
from reelforge.graph import approval_digest
from reelforge.notices import notice_for
from reelforge.publication_nodes import BookingNode, PublicationResultNode, read_booking
from reelforge.publish_record_node import PublishRecordNode
from reelforge.state import Result, State

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI와 격리한 시험용 DB가 필요하다")

CONTENT = b"synthetic approved video"
HASH = sha256(CONTENT).hexdigest()
DUE = "2099-12-25T00:00:00+00:00"
SENT = datetime(2099, 12, 25, 0, 7, tzinfo=UTC)
REVIEWED = "2026-12-28T01:00:00+00:00"


class Publisher:
    def __init__(self) -> None:
        self.schedule_calls = 0
        self.lookups: list[str] = []
        self.post = PostResult("SCHEDULED", None)
        self.booking_id = "post"
        self.error: BaseException | None = None
        self.before_return = Event()
        self.unblock = Event()
        self.unblock.set()

    def schedule(
        self, video: Path, sha256: str, caption: str, channel_id: str, publish_at: datetime
    ) -> str:
        self.schedule_calls += 1
        assert (video.read_bytes(), sha256, caption, channel_id, publish_at.isoformat()) == (
            CONTENT,
            HASH,
            "문구",
            "channel",
            DUE,
        )
        self.before_return.set()
        assert self.unblock.wait(5)
        if self.error:
            raise self.error
        return self.booking_id

    def result(self, post_id: str) -> PostResult:
        self.lookups.append(post_id)
        assert post_id == "post"
        return self.post


@pytest.fixture
def run_id() -> Iterator[str]:
    migrate.run()
    run_id = "publication-" + uuid4().hex
    run_records.set_status(run_id, "DRAFT")
    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
            (run_id, f"{run_id}@example.invalid", run_id),
        )
        conn.execute(
            "insert into storyboard_candidates (candidate_id, run_id, speaker_id)"
            " values (%s, %s, 'minji')",
            (run_id, run_id),
        )
        conn.execute(
            "insert into storyboard_versions (candidate_id, version, content_sha256, status,"
            " til_version) values (%s, 1, %s, 'RESERVED', 'til@1')",
            (run_id, "c" * 64),
        )
    yield run_id
    with connect() as conn:
        for table in ("external_resources", "publications", "review_records", "videos"):
            conn.execute(f"delete from {table} where run_id = %s", (run_id,))
        conn.execute("delete from storyboard_versions where candidate_id = %s", (run_id,))
        conn.execute("delete from storyboard_candidates where run_id = %s", (run_id,))
        conn.execute("delete from users where user_id = %s", (run_id,))
        conn.execute("delete from workflow_runs where run_id = %s", (run_id,))


def store(s: State, *, approved: bool = True) -> str:
    """S01과 #196에서 각각 남기는 저장 파일 및 검수 이력을 시험용으로 제공한다."""
    run_id = s["run_id"]
    drive_id = f"drive-{run_id}"
    videos.add_video(videos.Video(run_id, s["video_id"], 1, run_id, 1, HASH, drive_id))
    if approved:
        request = PublicationRequest(
            run_id=run_id,
            video_id=s["video_id"],
            video_version=1,
            video_sha256=HASH,
            caption=s["caption"],
            channel_id=s["channel_id"],
            publish_at=s["publish_at"],
        )
        videos.add_review(
            videos.Review(
                run_id,
                1,
                s["video_id"],
                1,
                "approve",
                s["reviewer_id"],
                datetime.fromisoformat(s["reviewed_at"]),
                request=request,
            )
        )
    return drive_id


def selected_result(run_id: str) -> Result:
    return {
        "candidate_id": run_id,
        "revision": 1,
        "score": 80,
        "verdict": "SCORED",
        "evaluation_id": "chosen-evaluation",
    }


def approved_state(run_id: str, *, approved: bool = True) -> State:
    s: State = {
        "run_id": run_id,
        "dedup_key": run_id,
        "config_rev": "1",
        "topic_id": "topic",
        "source_refs": ["source"],
        "selected_id": f"{run_id}@1",
        "results": {f"{run_id}@1": selected_result(run_id)},
        "video_id": run_id,
        "video_version": 1,
        "preview_sha256": HASH,
        "decision": "approve",
        "qc": True,
        "reviewer_id": run_id,
        "reviewed_at": REVIEWED,
        "caption": "문구",
        "channel_id": "channel",
        "publish_at": DUE,
        "notion_id": PAGE,
    }
    s["approval_digest"] = approval_digest(s)
    s["drive_file_id"] = store(s, approved=approved)
    return s


def download(video: VideoRef) -> bytes:
    assert video.drive_file_id == f"drive-{video.run_id}"
    return CONTENT


@pytest.mark.parametrize(
    ("uncertain", "post_url"),
    [(False, REEL), (False, ""), (True, None)],
    ids=["published", "published-with-empty-link", "uncertain-booking"],
)
def test_publication_graph_resumes_with_stored_state(
    run_id: str, uncertain: bool, post_url: str | None
) -> None:
    publisher = Publisher()
    booking = BookingNode(publisher, download, lambda s: True)
    result = PublicationResultNode(publisher)
    writes: list[object] = []

    class Card:
        def find(self, database: str, key: object) -> dict[str, Any]:
            assert (database, key) == ("Publications", {"Video ID": run_id, "Video Version": 1})
            return {
                "url": f"https://www.notion.so/{PAGE}",
                "Drive File ID": f"drive-{run_id}",
                "Video Hash": HASH,
            }

        def set_publish_info(self, key: object, values: object, *, page_id: str) -> None:
            assert page_id == PAGE
            writes.append(values)

        def set_status(
            self, database: str, key: object, column: str, value: str, *, page_id: str
        ) -> None:
            assert (database, column, value, page_id) == (
                "Publications",
                "Publish Status",
                "PUBLISHED",
                PAGE,
            )
            writes.append(value)

    def graph_with(saver: PostgresSaver) -> Any:
        selection = f"{run_id}@1"
        assessed = {
            selection: selected_result(run_id),
            "b@1": {**selected_result("b"), "score": 59},
            "c@1": {**selected_result("c"), "score": 58},
        }
        graph = Run(
            saver=saver,
            P04=lambda s: {"phase": "GENERAL", "expected": list(assessed)},
            E01=lambda s: {"results": assessed},
            M03=lambda s: {
                "video_id": run_id,
                "video_version": 1,
                "preview_ref": "preview",
                "preview_sha256": HASH,
                "qc": True,
                "caption": "문구",
                "channel_id": "channel",
                "publish_at": DUE,
            },
            S01=lambda s: {"drive_file_id": store(s)},
            S02=lambda s: {"notion_id": PAGE},
            B01=booking,
            V01=result,
            F01=PublishRecordNode(publisher, cast(RecordStore, Card())),
        )
        graph.config = {"configurable": {"thread_id": run_id}}
        return graph

    if uncertain:
        publisher.error = ManualRequiredError("예약 응답이 끊겼습니다.")
    with open_run(run_id) as saver:
        graph = graph_with(saver)
        graph.app.invoke(
            {
                "run_id": run_id,
                "dedup_key": run_id,
                "config_rev": "1",
                "topic_id": "topic",
                "source_refs": ["source"],
            },
            graph.config,
        )
        assert graph.waiting["stage"] == "H02" and publisher.schedule_calls == 0
        graph.resume(graph.answer(decision="approve", role="USER", reviewer_id=run_id))
        saved = videos.publication(run_id)
        assert saved and saved.published_at is None
        if not uncertain:
            assert graph.waiting == {"stage": "V01", "next_check_at": DUE}
            assert saved.status == "SCHEDULED"
    publisher.post = PostResult("PUBLISHED", post_url, SENT)
    with open_run(run_id) as saver:
        resumed = graph_with(saver)
        if uncertain:
            assert resumed.status == "MANUAL_REQUIRED"
            notice = notice_for(resumed.app.get_state(resumed.config))
            assert notice and notice.alert.name == "CHECK_POST"
            assert saved.status == "UNKNOWN" and saved.buffer_post_id is None
            assert not writes and not publisher.lookups and publisher.schedule_calls == 1
            return
        resumed.resume("check")
        assert resumed.status == "PUBLISHED" and resumed.calls[-2:] == ["V01", "F01"]
        notice = notice_for(resumed.app.get_state(resumed.config))
        assert notice and notice.alert.name == "PUBLISHED"
    assert publisher.schedule_calls == 1 and publisher.lookups == ["post"] * 3
    saved = videos.publication(run_id)
    assert saved and (saved.status, saved.published_at, saved.permalink) == (
        "PUBLISHED",
        SENT,
        post_url or None,
    )
    assert writes == [
        {
            "Buffer Post ID": "post",
            "Instagram URL": post_url or None,
            "Published At": SENT,
        },
        "PUBLISHED",
    ]


@pytest.mark.parametrize(
    "mismatch", ["approval", "revision", "caption", "channel", "time", "drive", "bytes", "sharing"]
)
def test_booking_mismatch_never_sends(run_id: str, mismatch: str) -> None:
    s = approved_state(run_id, approved=mismatch != "approval")
    match mismatch:
        case "revision":
            s["video_version"] = 2
        case "caption":
            s["caption"] = "다른 문구"
        case "channel":
            s["channel_id"] = "another-channel"
        case "time":
            s["publish_at"] = "2099-12-25T00:01:00+00:00"
        case "drive":
            s["drive_file_id"] = "another-file"
    # State의 해시까지 다시 만들더라도 저장된 승인을 대신할 수 없다.
    s["approval_digest"] = approval_digest(s)
    publisher = Publisher()
    node = BookingNode(
        publisher,
        lambda video: b"wrong file" if mismatch == "bytes" else download(video),
        lambda state: mismatch != "sharing",
    )
    with pytest.raises(FatalError):
        node(s)
    assert publisher.schedule_calls == 0 and videos.publication(run_id) is None


@pytest.mark.parametrize("mismatch", ["candidate", "revision", "missing-selection", "missing-row"])
def test_booking_requires_the_selected_storyboard_revision(run_id: str, mismatch: str) -> None:
    s = approved_state(run_id)
    match mismatch:
        case "candidate":
            s["results"][s["selected_id"]]["candidate_id"] = "different-candidate"
        case "revision":
            s["results"][s["selected_id"]]["revision"] = 2
        case "missing-selection":
            del s["selected_id"]
        case "missing-row":
            s["results"] = {}
    publisher = Publisher()

    def share(state: State) -> bool:
        pytest.fail("다른 콘티로 공유 조건을 검사했습니다.")

    with pytest.raises(FatalError, match="콘티"):
        BookingNode(publisher, download, share)(s)
    assert publisher.schedule_calls == 0
    assert read_booking(s) is None and videos.publication(run_id) is None


def test_booking_claim_precedes_gate_and_concurrent_call_cannot_send(
    run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = approved_state(run_id)
    publisher = Publisher()
    publisher.unblock.clear()
    original = videos.can_book

    def claimed(request: PublicationRequest) -> bool:
        record = read_booking(s)
        assert record and record.in_progress and record.status == "PENDING"
        assert record.content_hash == request.digest()
        return original(request)

    monkeypatch.setattr(videos, "can_book", claimed)
    node = BookingNode(publisher, download, lambda state: True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(node, s)
        try:
            assert publisher.before_return.wait(5)
            intent = videos.publication(run_id)
            assert intent and intent.status == "UNKNOWN" and intent.buffer_post_id is None
            before = read_booking(s)
            assert before and before.status == "SENT"
            with pytest.raises(RetryableError):
                node(s)
        finally:
            publisher.unblock.set()
        assert first.result(5)["buffer_post_id"] == "post"
    restarted = BookingNode(publisher, download, lambda state: False)
    assert restarted(s)["buffer_post_id"] == "post"
    after = read_booking(s)
    assert after and (after.operation_key, after.content_hash) == (
        before.operation_key,
        before.content_hash,
    )
    assert (after.status, after.external_id, publisher.schedule_calls) == ("DONE", "post", 1)


def test_booking_expired_owner_cannot_overwrite_successor(run_id: str) -> None:
    s = approved_state(run_id)
    publisher = Publisher()
    reading = Event()
    finish_read = Event()

    def slow_download(video: VideoRef) -> bytes:
        reading.set()
        assert finish_read.wait(10)
        return download(video)

    old_owner = BookingNode(publisher, slow_download, lambda state: True)
    new_owner = BookingNode(publisher, download, lambda state: True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old_call = pool.submit(old_owner, s)
        try:
            assert reading.wait(10)
            old_claim = read_booking(s)
            assert old_claim and old_claim.status == "PENDING" and old_claim.in_progress
            assert videos.publication(run_id) is None
            with connect() as conn:
                assert (
                    conn.execute(
                        "update external_resources"
                        " set claim_expires_at = clock_timestamp() - interval '1 second'"
                        " where operation_key = %s",
                        (old_claim.operation_key,),
                    ).rowcount
                    == 1
                )
            booked = new_owner(s)
            scheduled = videos.publication(run_id)
            assert scheduled and scheduled.status == "SCHEDULED"
        finally:
            finish_read.set()
        with pytest.raises(RetryableError):
            old_call.result(10)

    assert videos.publication(run_id) == scheduled
    assert booked["buffer_post_id"] == scheduled.buffer_post_id == "post"
    completed = read_booking(s)
    assert completed and completed.operation_key == old_claim.operation_key
    assert (completed.status, completed.external_id, publisher.schedule_calls) == (
        "DONE",
        "post",
        1,
    )

    check = PublicationResultNode(publisher)
    s["buffer_post_id"] = booked["buffer_post_id"]
    assert check(s)["publication"] == "PENDING"
    publisher.post = PostResult("PUBLISHED", REEL, SENT)
    assert check(s) == {"publication": "PUBLISHED", "permalink": REEL}
    saved = videos.publication(run_id)
    assert saved and (saved.status, saved.published_at) == ("PUBLISHED", SENT)
    assert publisher.lookups == ["post", "post"] and publisher.schedule_calls == 1


@pytest.mark.parametrize("booking_id", ["post", "", "post id"])
def test_uncertain_booking_survives_restart_without_another_send(
    run_id: str, booking_id: str
) -> None:
    s = approved_state(run_id)
    publisher = Publisher()
    publisher.booking_id = booking_id
    if booking_id == "post":
        publisher.error = ManualRequiredError("예약 응답이 끊겼습니다.")
    with pytest.raises(ManualRequiredError):
        BookingNode(publisher, download, lambda state: True)(s)
    before = read_booking(s)
    assert before and before.status == "UNKNOWN" and before.external_id is None
    intent = videos.publication(run_id)
    assert intent and intent.status == "UNKNOWN" and intent.buffer_post_id is None
    publisher.booking_id = "post"
    publisher.error = None
    with pytest.raises(ManualRequiredError):
        BookingNode(publisher, download, lambda state: True)(s)
    assert read_booking(s) == before and publisher.schedule_calls == 1


def test_booking_send_marker_without_ledger_intent_requires_reconciliation(
    run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = approved_state(run_id)
    publisher = Publisher()
    node = BookingNode(publisher, download, lambda state: True)

    def fail_intent(*args: Any, **kwargs: Any) -> videos.Publication:
        raise RetryableError("전송 기록을 저장한 뒤 게시 원장 저장에 실패했습니다.")

    with monkeypatch.context() as patch:
        patch.setattr(videos, "save_publication", fail_intent)
        with pytest.raises(RetryableError):
            node(s)
    marker = read_booking(s)
    assert marker and marker.status == "SENT" and videos.publication(run_id) is None
    with pytest.raises(ManualRequiredError):
        node(s)
    assert publisher.schedule_calls == 0 and videos.publication(run_id) is None


def test_booking_sent_without_reply_stays_closed_after_owner_releases(run_id: str) -> None:
    class Interrupted(BaseException):
        pass

    s = approved_state(run_id)
    publisher = Publisher()
    publisher.error = Interrupted()
    with pytest.raises(Interrupted):
        BookingNode(publisher, download, lambda state: True)(s)
    sent = read_booking(s)
    assert sent and sent.status == "SENT" and not sent.in_progress
    publisher.error = None
    with pytest.raises(ManualRequiredError):
        BookingNode(publisher, download, lambda state: True)(s)
    after = read_booking(s)
    assert after and (after.operation_key, after.status) == (sent.operation_key, "UNKNOWN")
    assert publisher.schedule_calls == 1


def test_booking_recovers_known_id_if_ledger_write_failed(
    run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = approved_state(run_id)
    publisher = Publisher()
    node = BookingNode(publisher, download, lambda state: True)

    original = videos.save_publication

    def save(*args: Any, **kwargs: Any) -> videos.Publication:
        if args[1] == "SCHEDULED":
            raise RetryableError("예약 결과를 DB에 쓰기 전에 멈췄습니다.")
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(videos, "save_publication", save)
        with pytest.raises(RetryableError):
            node(s)
    assert node(s)["buffer_post_id"] == "post" and publisher.schedule_calls == 1
    record = read_booking(s)
    assert record and record.status == "DONE" and record.external_id == "post"


@pytest.mark.parametrize("status", ["PUBLISHED", "FAILED", "UNKNOWN"])
def test_publication_status_roundtrip_and_post_id_guard(run_id: str, status: Any) -> None:
    s = approved_state(run_id)
    publisher = Publisher()
    booked = BookingNode(publisher, download, lambda state: True)(s)
    s["buffer_post_id"] = booked["buffer_post_id"]
    check = PublicationResultNode(publisher)
    with pytest.raises(ManualRequiredError):
        check({**s, "buffer_post_id": "unrelated"})
    assert publisher.lookups == []
    publisher.post = PostResult(status, None)
    assert check(s)["publication"] == status
    saved = videos.publication(run_id)
    assert saved and (saved.status, saved.published_at, saved.permalink) == (status, None, None)


@pytest.mark.parametrize(
    "url",
    [
        "  ",
        "http://example.invalid/post",
        "https://example.invalid/bad link",
        "https://example.invalid/embedded\x00nul",
        "https://example.invalid/unpaired\ud800",
    ],
    ids=["blank", "non-https", "whitespace", "nul", "not-utf8"],
)
def test_publication_preserves_confirmed_post_with_malformed_post_link(
    run_id: str, url: str
) -> None:
    s = approved_state(run_id)
    publisher = Publisher()
    booked = BookingNode(publisher, download, lambda state: True)(s)
    s["buffer_post_id"] = booked["buffer_post_id"]
    publisher.post = PostResult("PUBLISHED", url, SENT)

    assert PublicationResultNode(publisher)(s) == {"publication": "PUBLISHED", "permalink": ""}
    saved = videos.publication(run_id)
    assert saved and (saved.status, saved.published_at, saved.permalink) == (
        "PUBLISHED",
        SENT,
        None,
    )


def test_booking_checkpoint_with_different_approval_cannot_read_existing_resource(
    run_id: str,
) -> None:
    s = approved_state(run_id)
    publisher = Publisher()
    node = BookingNode(publisher, download, lambda state: True)
    node(s)
    other: State = {**s, "channel_id": "another"}
    other["approval_digest"] = approval_digest(other)
    assert read_booking(other) is None
    with pytest.raises((FatalError, ManualRequiredError)):
        node(other)
    assert publisher.schedule_calls == 1
