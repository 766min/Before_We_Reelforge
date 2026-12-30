"""B01과 V01을 PostgreSQL과 가짜 외부 서비스로 검증한다."""

import os
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import Event
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from fastmcp import Client
from langgraph.checkpoint.postgres import PostgresSaver
from test_graph import Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다
from test_publish_record_node import (  # type: ignore[import-not-found]  # tests는 패키지가 아니다
    PAGE,
    REEL,
)

from adapters import buffer, migrate, run_records, videos
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.publisher import Immediately, PostResult
from ports.records import RecordStore
from reelforge.contracts.publication import PublicationRequest, VideoRef
from reelforge.graph import Update, approval_digest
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
        self.publication_reads: Iterator[PostResult] | None = None
        self.booking_id = "post"
        self.error: BaseException | None = None
        self.before_return = Event()
        self.unblock = Event()
        self.unblock.set()

    def schedule(
        self,
        video: Path,
        sha256: str,
        caption: str,
        channel_id: str,
        publish_at: datetime | Immediately,
        *,
        before_create: Callable[[], None] | None = None,
    ) -> str:
        self.schedule_calls += 1
        assert isinstance(publish_at, datetime)
        assert (video.read_bytes(), sha256, caption, channel_id, publish_at.isoformat()) == (
            CONTENT,
            HASH,
            "문구",
            "channel",
            DUE,
        )
        if before_create is not None:
            before_create()
        self.before_return.set()
        assert self.unblock.wait(5)
        if self.error:
            raise self.error
        return self.booking_id

    def find(self, asset_id: str, channel_id: str, since: datetime) -> str | None:
        raise AssertionError

    def result(self, post_id: str) -> PostResult:
        self.lookups.append(post_id)
        assert post_id == "post"
        if self.publication_reads is not None:
            return next(self.publication_reads)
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


@pytest.mark.parametrize("change", ["allow", "sharing", "approval", "ownership", "manual"])
def test_booking_rechecks_authorization_after_buffer_upload(
    run_id: str, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    s = approved_state(run_id)
    operations: list[str] = []
    sharing = True

    @asynccontextmanager
    async def fake_connect() -> AsyncIterator[Client[Any]]:
        yield cast(Client[Any], object())

    async def fake_call(
        client: Client[Any], tool: str, arguments: dict[str, Any], **options: Any
    ) -> dict[str, Any]:
        operations.append(tool)
        match tool:
            case "list_posts":
                return {"edges": [], "pageInfo": {"hasNextPage": False}}
            case "get_channel":
                assert arguments == {"channelId": "channel"}
                return {
                    "id": "channel",
                    "organizationId": "organization-fake",
                    "service": "instagram",
                    "isDisconnected": False,
                    "isLocked": False,
                    "type": "business",
                }
            case "upload_asset":
                return {"id": "asset", "upload": {"url": "https://uploads.buffer.com/fake"}}
            case "create_post":
                assert arguments["assets"] == [{"video": {"id": "asset"}}]
                return {"id": "post"}
            case _:
                pytest.fail(f"허용하지 않은 도구: {tool}")

    def put(request: httpx.Request) -> httpx.Response:
        nonlocal sharing
        assert request.content == CONTENT
        operations.append("put")
        booking = read_booking(s)
        assert booking and booking.status == "SENT"
        intent = videos.publication(run_id)
        assert intent and intent.status == "UNKNOWN" and intent.buffer_post_id is None
        if change == "sharing":
            sharing = False
        elif change == "approval":
            videos.add_review(
                videos.Review(
                    run_id, 2, s["video_id"], 1, "discard", s["reviewer_id"], SENT, "회수"
                )
            )
        elif change == "ownership":
            with connect() as conn:
                assert (
                    conn.execute(
                        "update external_resources"
                        " set claim_expires_at = clock_timestamp() - interval '1 second'"
                        " where operation_key = %s",
                        (booking.operation_key,),
                    ).rowcount
                    == 1
                )
        return httpx.Response(200, json={"status": "ready"})

    def can_share(state: State) -> bool:
        if "put" in operations:
            operations.append("guard")
            if change == "manual":
                raise ManualRequiredError("업로드 뒤 공유 조건을 확인할 수 없습니다.")
        return sharing

    client = httpx.AsyncClient
    monkeypatch.setenv("BUFFER_CHANNEL_ID", "channel")
    monkeypatch.setenv("BUFFER_ORGANIZATION_ID", "organization-fake")
    monkeypatch.setattr(buffer, "connect", fake_connect)
    monkeypatch.setattr(buffer, "call", fake_call)
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(put), **kw)
    )
    node = BookingNode(buffer.BufferPublisher(), download, can_share)

    channel_check = ["get_channel"] if hasattr(buffer, "publishing_channel") else []
    expected = ["list_posts", *channel_check, "upload_asset", "put", *channel_check]
    if change != "approval":
        expected.append("guard")
    if change == "manual":
        with pytest.raises(ManualRequiredError):
            node(s)
        saved = videos.publication(run_id)
        assert saved and saved.status == "UNKNOWN" and saved.buffer_post_id is None
        journal = read_booking(s)
        assert journal and journal.status == "UNKNOWN" and journal.external_id is None
        with pytest.raises(ManualRequiredError):
            node(s)
        assert operations == expected
        return

    outcome = node(s)
    assert operations == (expected + ["create_post"] if change == "allow" else expected)
    saved = videos.publication(run_id)
    assert saved
    if change == "allow":
        assert outcome["buffer_post_id"] == saved.buffer_post_id == "post"
        assert saved.status == "SCHEDULED"
    else:
        assert outcome["publication"] == saved.status == "FAILED"
        assert saved.buffer_post_id is None
        journal = read_booking(s)
        assert journal and journal.status == "PENDING" and journal.external_id is None
        assert node(s) == {"publication": "FAILED"}
        assert operations == expected


@pytest.mark.parametrize(
    ("uncertain", "post_url", "refresh", "written_url", "scenario"),
    [
        (False, REEL, PostResult("PUBLISHED", REEL, SENT), REEL, ""),
        (False, "", PostResult("PUBLISHED", "", SENT), None, ""),
        (True, None, None, None, ""),
        (False, REEL, PostResult("PUBLISHED", REEL), REEL, ""),
        (False, REEL + "\x00", PostResult("PUBLISHED", REEL + "\ud800"), None, ""),
        (False, None, PostResult("PUBLISHED", REEL), REEL, ""),
        (
            False,
            REEL,
            PostResult("PUBLISHED", "https://www.instagram.com/reel/other/"),
            None,
            "conflict",
        ),
        (False, None, PostResult("PUBLISHED", REEL, SENT), REEL, "retry-find"),
        (False, None, PostResult("PUBLISHED", REEL, SENT), REEL, "retry-write"),
        (False, REEL, PostResult("PUBLISHED", REEL, SENT), None, "missing-ref"),
        (False, REEL, PostResult("PUBLISHED", REEL, SENT), None, "empty-ref"),
        (False, REEL, PostResult("PUBLISHED", REEL, SENT), None, "wrong-ref"),
        (False, None, PostResult("PUBLISHED", REEL, SENT), None, "wrong-card"),
    ],
    ids=[
        "published",
        "published-with-empty-link",
        "uncertain-booking",
        "time-omitted-on-refresh",
        "both-links-unstoreable",
        "late-link",
        "conflicting-post",
        "late-fields-durable-after-first-find-failure",
        "late-fields-durable-after-write-failure",
        "missing-ref",
        "empty-ref",
        "wrong-ref",
        "wrong-card",
    ],
)
def test_publication_graph_resumes_with_stored_state(
    run_id: str,
    uncertain: bool,
    post_url: str | None,
    refresh: PostResult | None,
    written_url: str | None,
    scenario: str,
) -> None:
    publisher = Publisher()
    booking = BookingNode(publisher, download, lambda s: True)
    result = PublicationResultNode(publisher)
    writes: list[object] = []
    card_reads: list[object] = []
    fail_write = scenario == "retry-write"
    retry = scenario in ("retry-find", "retry-write")

    class Card:
        def find(self, database: str, key: object) -> dict[str, Any]:
            assert (database, key) == ("Publications", {"Video ID": run_id, "Video Version": 1})
            card_reads.append(key)
            if scenario == "retry-find" and len(card_reads) == 1:
                raise RetryableError("Notion에서 카드를 처음 찾지 못했습니다.")
            return {
                "url": f"https://www.notion.so/{PAGE}",
                "Drive File ID": "wrong-drive" if scenario == "wrong-card" else f"drive-{run_id}",
                "Video Hash": HASH,
            }

        def set_publish_info(self, key: object, values: object, *, page_id: str) -> None:
            nonlocal fail_write
            assert page_id == PAGE
            if fail_write:
                fail_write = False
                raise RetryableError("Notion 기록에 한 번 실패했습니다.")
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
        record = PublishRecordNode(publisher, cast(RecordStore, Card()), require_ledger=True)

        def f01(s: State) -> Update:
            changed = s.copy()
            match scenario:
                case "missing-ref":
                    del changed["verification_ref"]
                case "empty-ref":
                    changed["verification_ref"] = ""
                case "wrong-ref":
                    changed["verification_ref"] = "different-booking"
            return record(changed)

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
            F01=f01,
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
    initial_time = None if retry or scenario == "wrong-card" else SENT
    if refresh is not None:
        publisher.publication_reads = iter(
            (PostResult("PUBLISHED", post_url, initial_time), refresh)
        )
    with open_run(run_id) as saver:
        resumed = graph_with(saver)
        if uncertain:
            assert resumed.status == "MANUAL_REQUIRED"
            notice = notice_for(resumed.app.get_state(resumed.config))
            assert notice and notice.alert.name == "CHECK_POST"
            assert saved.status == "UNKNOWN" and saved.buffer_post_id is None
            assert not writes and not publisher.lookups and publisher.schedule_calls == 1
            return
        if retry:
            with pytest.raises(RetryableError, match="Notion"):
                resumed.resume("check")
            assert publisher.lookups == ["post"] * 3 and not writes
            if scenario == "retry-find":
                assert card_reads == [{"Video ID": run_id, "Video Version": 1}]
            saved = videos.publication(run_id)
            assert saved and (saved.status, saved.buffer_post_id) == ("PUBLISHED", "post")
            assert (saved.published_at, saved.permalink) == (SENT, REEL)
        else:
            resumed.resume("check")
            assert resumed.calls[-2:] == ["V01", "F01"]
            if scenario in ("missing-ref", "empty-ref", "wrong-ref"):
                assert resumed.status == "MANUAL_REQUIRED"
                assert publisher.lookups == ["post"] * 2 and not card_reads and not writes
                return
            if scenario in ("conflict", "wrong-card"):
                assert resumed.status == "MANUAL_REQUIRED" and not writes
                assert videos.publication(run_id) == videos.Publication(
                    run_id,
                    resumed.state["approval_digest"],
                    "PUBLISHED",
                    "post",
                    initial_time,
                    post_url,
                )
                return
            assert resumed.status == "PUBLISHED"
            notice = notice_for(resumed.app.get_state(resumed.config))
            assert notice and notice.alert.name == "PUBLISHED"
    if retry:
        publisher.publication_reads = iter((PostResult("PUBLISHED", None),))
        with open_run(run_id) as saver:
            retried = graph_with(saver)
            retried.app.invoke(None, retried.config)
            assert retried.status == "PUBLISHED" and retried.calls == ["F01"]
    assert publisher.schedule_calls == 1
    assert publisher.lookups == ["post"] * (4 if retry else 3)
    saved = videos.publication(run_id)
    assert saved and (saved.status, saved.published_at, saved.permalink) == (
        "PUBLISHED",
        SENT,
        written_url,
    )
    assert writes == [
        {
            "Buffer Post ID": "post",
            "Instagram URL": written_url,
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
    assert check(s) == {
        "publication": "PUBLISHED",
        "permalink": REEL,
        "verification_ref": completed.operation_key,
    }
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

    booking = read_booking(s)
    assert booking
    assert PublicationResultNode(publisher)(s) == {
        "publication": "PUBLISHED",
        "permalink": "",
        "verification_ref": booking.operation_key,
    }
    saved = videos.publication(run_id)
    assert saved and (saved.status, saved.published_at, saved.permalink) == (
        "PUBLISHED",
        SENT,
        None,
    )


@pytest.mark.parametrize("changed", ["revision", "post", "verification"])
def test_publication_record_rejects_mismatched_ledger_before_any_external_call(
    run_id: str, changed: str
) -> None:
    s = approved_state(run_id)
    publisher = Publisher()
    s["buffer_post_id"] = BookingNode(publisher, download, lambda state: True)(s)["buffer_post_id"]
    publisher.post = PostResult("PUBLISHED", REEL, SENT)
    verified = PublicationResultNode(publisher)(s)
    s["verification_ref"] = verified["verification_ref"]

    match changed:
        case "revision":
            s["video_version"] = 2
            s["approval_digest"] = approval_digest(s)
        case "post":
            s["buffer_post_id"] = "different-post"
        case "verification":
            s["verification_ref"] = "different-verification"

    with pytest.raises(ManualRequiredError):
        PublishRecordNode(publisher, cast(RecordStore, object()), require_ledger=True)(s)
    assert publisher.lookups == ["post"]


@pytest.mark.parametrize("verification_ref", ["unrelated-booking", ""], ids=["wrong", "empty"])
def test_default_publication_record_rejects_present_invalid_reference(
    run_id: str, verification_ref: str
) -> None:
    s = approved_state(run_id)
    publisher = Publisher()
    s["buffer_post_id"] = BookingNode(publisher, download, lambda state: True)(s)["buffer_post_id"]
    publisher.post = PostResult("PUBLISHED", REEL, SENT)
    PublicationResultNode(publisher)(s)
    s["verification_ref"] = verification_ref

    class NoCard:
        def find(self, database: str, key: object) -> None:
            pytest.fail("잘못된 확인 참조로 Notion 카드를 조회했습니다.")

    with pytest.raises(ManualRequiredError):
        PublishRecordNode(publisher, cast(RecordStore, NoCard()))(s)
    assert publisher.lookups == ["post"]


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


@pytest.mark.parametrize("follow_up", ["SCHEDULED", "CANCELLED", "FAILED", "UNKNOWN", "manual"])
def test_v01_saves_cancelled_and_protects_cancelled_ledger(
    run_id: str, monkeypatch: pytest.MonkeyPatch, follow_up: str
) -> None:
    s = approved_state(run_id)
    publisher = Publisher()
    booking = BookingNode(publisher, download, lambda state: True)
    s["buffer_post_id"] = booking(s)["buffer_post_id"]
    check = PublicationResultNode(publisher)

    publisher.post = PostResult("CANCELLED", None)
    assert check(s) == {"publication": "CANCELLED"}
    saved = videos.publication(run_id)
    assert saved and (saved.status, saved.buffer_post_id) == ("CANCELLED", "post")

    if follow_up == "manual":
        monkeypatch.setattr(
            publisher,
            "result",
            lambda post_id: (_ for _ in ()).throw(ManualRequiredError("uncertain")),
        )
    else:
        publisher.post = PostResult(cast(Any, follow_up), None)
    assert check(s) == {"publication": "CANCELLED"}
    after = videos.publication(run_id)
    assert after == saved

    assert booking(s) == {"buffer_post_id": "post", "publication": "CANCELLED"}
    assert publisher.schedule_calls == 1


def test_v01_promotes_cancelled_entry_only_on_published(run_id: str) -> None:
    s = approved_state(run_id)
    publisher = Publisher()
    s["buffer_post_id"] = BookingNode(publisher, download, lambda state: True)(s)["buffer_post_id"]
    check = PublicationResultNode(publisher)

    publisher.post = PostResult("CANCELLED", None)
    assert check(s) == {"publication": "CANCELLED"}

    publisher.post = PostResult("PUBLISHED", REEL, SENT)
    booking = read_booking(s)
    assert booking is not None
    assert check(s) == {
        "publication": "PUBLISHED",
        "permalink": REEL,
        "verification_ref": booking.operation_key,
    }
    saved = videos.publication(run_id)
    assert saved and (saved.status, saved.buffer_post_id, saved.published_at, saved.permalink) == (
        "PUBLISHED",
        "post",
        SENT,
        REEL,
    )
