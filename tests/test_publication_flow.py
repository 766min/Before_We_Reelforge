"""S01/S02와 운영 B01/V01/F01 조립을 격리한 PostgreSQL에서 확인한다."""

import json
import os
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastmcp import Client
from test_publication_nodes import CONTENT, DUE, HASH, REVIEWED, SENT, Publisher, selected_result  # type: ignore[import-not-found]
from test_publication_nodes import run_id as run_id
from test_publish_record_node import PAGE, REEL  # type: ignore[import-not-found]

from adapters import drive, resources, storyboards, videos
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.publisher import PostResult
from ports.records import (
    GuardedPublicationWrites,
    PublicationWriteGuard,
    RecordStore,
    ScheduleExpectation,
)
from reelforge.contracts.publication import PublicationRequest, VideoRef
from reelforge.graph import approval_digest, run_status
from reelforge.publication_flow import build_publication_nodes
from reelforge.state import Input, State

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="격리한 시험용 DB가 필요하다")
BOARD = "b" * 32
BOARD_HASH = "c" * 64
BOARD_FILE = "storyboard_json_1"
BOARD_SOURCE = "notion_storyboards_data_source_id"


@pytest.fixture(autouse=True)
def _registered_storyboard(run_id: str) -> Iterator[None]:
    storyboards.mark_stored(run_id, 1, BOARD_FILE)
    claim = resources.claim(
        "notion",
        "storyboards",
        run_id,
        1,
        content_hash="a" * 64,
        run_id=run_id,
        parent_id=BOARD_SOURCE,
    )
    resources.mark_sent(claim)
    resources.done(claim, BOARD)
    yield
    with connect() as conn:
        conn.execute("delete from execution_events where run_id = %s", (run_id,))


def storyboard_row(run_id: str) -> dict[str, Any]:
    return {
        "Candidate ID": run_id,
        "Version": 1,
        "Run ID": run_id,
        "url": "https://www.notion.so/Chosen-storyboard-" + BOARD,
        "Content Hash": BOARD_HASH,
        "Drive File ID": BOARD_FILE,
    }


class FakeDrive:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.bodies: dict[str, bytes] = {}
        self.uploads: list[dict[str, Any]] = []
        self.pending: dict[str, Any] = {}
        self.ids = iter(("run-folder", "video-file"))
        self.lose_response = False
        self.reject_ids: set[str] = set()
        self.after_upload: Callable[[], None] = lambda: None

    def http(self, request: httpx.Request) -> httpx.Response:
        import json

        path = request.url.path
        if path.endswith("generateIds"):
            return httpx.Response(200, json={"ids": [next(self.ids)]})
        if request.method == "POST":
            metadata = json.loads(request.content)
            self.uploads.append(metadata)
            if path.startswith("/upload/"):
                self.pending = metadata
                return httpx.Response(200, headers={"Location": drive.API + "upload-session"})
            self.rows[metadata["id"]] = metadata | {"trashed": False}
            return httpx.Response(200, json={"id": metadata["id"]})
        if request.method == "PUT":
            metadata = self.pending
            self.rows[metadata["id"]] = metadata | {
                "trashed": False,
                "sha256Checksum": sha256(request.content).hexdigest(),
            }
            self.bodies[metadata["id"]] = request.content
            self.after_upload()
            if self.lose_response:
                raise httpx.ReadTimeout("synthetic lost upload reply")
            return httpx.Response(200, json={"id": metadata["id"]})
        file_id = path.rsplit("/", 1)[-1]
        if file_id in self.reject_ids or file_id not in self.rows:
            return httpx.Response(404, json={})
        if request.url.params.get("alt") == "media":
            return httpx.Response(200, content=self.bodies[file_id])
        fields = request.url.params.get("fields", "").split(",")
        return httpx.Response(
            200, json={k: v for k, v in self.rows[file_id].items() if k in fields}
        )

    async def call(self, client: Any, tool: str, arguments: dict[str, Any], **kw: Any) -> Any:
        assert tool == "search_files"
        query = arguments["query"]
        folders = {"root": ("05_media", "media"), "media": ("pending", "pending")}
        for parent, (title, file_id) in folders.items():
            if f"parentId = '{parent}'" in query and f"title = '{title}'" in query:
                return {"files": [{"id": file_id, "title": title, "mimeType": drive._FOLDER}]}
        found = [
            {"id": key, "title": row["name"], "mimeType": row["mimeType"]}
            for key, row in self.rows.items()
            if f"parentId = '{row['parents'][0]}'" in query and f"title = '{row['name']}'" in query
        ]
        return {"files": found}


def install_transport(monkeypatch: pytest.MonkeyPatch) -> FakeDrive:
    fake = FakeDrive()

    @asynccontextmanager
    async def connect() -> AsyncIterator[Client[Any]]:
        yield cast(Client[Any], object())

    monkeypatch.setattr(drive, "connect", connect)
    monkeypatch.setattr(drive, "call", fake.call)
    monkeypatch.setattr(
        drive,
        "api",
        lambda: httpx.AsyncClient(base_url=drive.API, transport=httpx.MockTransport(fake.http)),
    )
    return fake


class Storage:
    def __init__(self) -> None:
        self.saved = 0
        self.content: bytes = CONTENT

    def save(self, path: Path, video: videos.Video, *, before_write: Callable[[], None]) -> str:
        before_write()
        assert path.read_bytes() == CONTENT
        self.saved += 1
        return "drive-" + video.run_id

    def read(self, video: VideoRef) -> bytes:
        assert video.drive_file_id == "drive-" + video.run_id
        return self.content


class Cards:
    supports_publication_write_guard = True

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.board = storyboard_row(run_id)
        self.card: dict[str, Any] | None = None
        self.creates = 0
        self.lose_create_reply = False
        self.hide_created = False
        self.finds = 0
        self.writes: list[Any] = []

    def source_id(self, database: str) -> str:
        if database == "Storyboards":
            return BOARD_SOURCE
        assert database == "Publications"
        return "source-publications"

    def find(self, database: str, key: object, *, source_id: str | None = None) -> Any:
        self.finds += 1
        if database == "Storyboards":
            assert key == {"Candidate ID": self.run_id, "Version": 1}
            assert source_id in (None, BOARD_SOURCE)
            return self.board
        assert database == "Publications"
        return None if self.hide_created else self.card

    def create(
        self, database: str, values: Any, *, source_id: str | None = None, before_write: Any = None
    ) -> Any:
        assert source_id == "source-publications"
        if before_write:
            before_write()
        self.creates += 1
        self.card = dict(values) | {"url": "https://www.notion.so/" + PAGE}
        if self.lose_create_reply:
            raise ManualRequiredError("synthetic lost card creation reply")
        return self.card

    def set_publish_info(
        self,
        key: object,
        values: object,
        *,
        page_id: str,
        expected_scheduled_at: ScheduleExpectation | None = None,
        before_write: PublicationWriteGuard | None = None,
    ) -> None:
        assert page_id == PAGE
        if before_write is not None:
            assert self.card is not None
            before_write(self.card)
        self.writes.append(values)
        if self.card is not None and isinstance(values, dict):
            scheduled = values.get("Scheduled At")
            if isinstance(scheduled, datetime):
                self.card["date:Scheduled At:start"] = scheduled.isoformat()
            for field in ("Buffer Post ID", "Instagram URL", "Published At"):
                if field in values:
                    val = values[field]
                    self.card[field] = val.isoformat() if isinstance(val, datetime) else val

    def set_status(
        self,
        database: str,
        key: object,
        column: str,
        value: str,
        *,
        page_id: str,
        before_write: PublicationWriteGuard | None = None,
    ) -> None:
        assert (database, page_id) == ("Publications", PAGE)
        if before_write is not None:
            assert self.card is not None
            before_write(self.card)
        self.writes.append((column, value))
        if self.card is not None:
            self.card[column] = value


def approved(run_id: str, tmp_path: Path) -> State:
    path = tmp_path / "video.mp4"
    path.write_bytes(CONTENT)
    s: State = {
        "run_id": run_id,
        "dedup_key": run_id,
        "topic_id": "topic",
        "config_rev": "1",
        "source_refs": ["source"],
        "selected_id": run_id + "@1",
        "results": {run_id + "@1": selected_result(run_id)},
        "video_id": run_id,
        "video_version": 1,
        "preview_ref": str(path),
        "preview_sha256": HASH,
        "decision": "approve",
        "qc": True,
        "reviewer_id": run_id,
        "reviewed_at": REVIEWED,
        "caption": "문구",
        "channel_id": "channel",
        "publish_at": DUE,
    }
    s["approval_digest"] = approval_digest(s)
    videos.add_video(videos.Video(run_id, run_id, 1, run_id, 1, HASH))
    request = PublicationRequest(
        run_id=run_id,
        video_id=run_id,
        video_version=1,
        video_sha256=HASH,
        caption="문구",
        channel_id="channel",
        publish_at=DUE,
    )
    videos.add_review(
        videos.Review(
            run_id,
            1,
            run_id,
            1,
            "approve",
            run_id,
            datetime.fromisoformat(REVIEWED),
            request=request,
        )
    )
    return s


def nodes(
    storage: Storage,
    cards: Cards,
    publisher: Publisher,
    share: Callable[[State], bool] = lambda s: True,
) -> Any:
    return build_publication_nodes(
        storage=storage, records=cast(RecordStore, cards), publisher=publisher, can_share=share
    ).as_graph_nodes()


def test_publication_flow_stores_approved_video_card_and_uses_real_booking_nodes(
    run_id: str, tmp_path: Path
) -> None:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    assert set(flow) == {"S01", "S02", "B01", "V01", "F01"}
    s.update(flow["S01"](s))
    s.update(flow["S02"](s))
    assert videos.videos(run_id)[-1].drive_file_id == s["drive_file_id"]
    assert cards.card and cards.card["Storyboard"] == [BOARD]
    assert s["notion_id"] == PAGE
    cards.writes.clear()
    s.update(flow["B01"](s))
    assert publisher.schedule_calls == 1 and s["publication"] == "PENDING"
    publisher.post = PostResult("PUBLISHED", REEL, SENT)
    s.update(flow["V01"](s))
    s.update(flow["F01"](s))
    assert cards.writes[-1] == ("Publish Status", "PUBLISHED")
    assert cards.writes[0]["Instagram URL"] == REEL
    restarted = nodes(storage, cards, publisher)
    assert restarted["S01"](s)["drive_file_id"] == s["drive_file_id"]
    assert restarted["S02"](s)["notion_id"] == PAGE
    assert restarted["B01"](s)["buffer_post_id"] == "post"
    assert (storage.saved, cards.creates, publisher.schedule_calls) == (1, 1, 1)


@pytest.mark.parametrize("change", ["approval", "revision", "bytes", "sharing", "drive"])
def test_publication_storage_rejects_changes_before_external_write(
    run_id: str, tmp_path: Path, change: str
) -> None:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    match change:
        case "approval":
            s["caption"] = "changed"
        case "revision":
            s["results"][s["selected_id"]]["revision"] = 2
        case "bytes":
            Path(s["preview_ref"]).write_bytes(b"changed")
        case "drive":
            s["drive_file_id"] = "other-file"
    with pytest.raises((FatalError, ManualRequiredError)):
        nodes(storage, cards, publisher, lambda s: change != "sharing")["S01"](s)
    assert (storage.saved, cards.creates, publisher.schedule_calls) == (0, 0, 0)


@pytest.mark.parametrize("node", ["S01", "S02"])
def test_publication_storage_status_follows_the_drive_evidence(
    run_id: str, tmp_path: Path, node: str
) -> None:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    s.update(flow["S01"](s))
    s.update(flow["S02"](s))
    assert cards.card
    cards.writes.clear()
    storage.content = b"changed in Drive"
    with pytest.raises(ManualRequiredError, match="Drive 영상 바이트"):
        flow[node](s)
    assert cards.writes == [("Storage Status", "UNKNOWN")]
    storage.content = CONTENT
    # 카드를 만든 뒤 체크포인트를 잃어 notion_id가 없는 재시작
    s.pop("notion_id")
    flow["S02"](s)
    assert cards.writes == [("Storage Status", "UNKNOWN"), ("Storage Status", "PENDING")]
    assert cards.card["Publish Status"] == "READY_TO_SCHEDULE"


@pytest.mark.parametrize("case", ["retryable", "APPROVED", "REJECTED", "TRASHED", "foreign"])
def test_publication_storage_status_is_left_alone_without_evidence(
    run_id: str, tmp_path: Path, case: str
) -> None:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    s.update(flow["S01"](s))
    s.update(flow["S02"](s))
    assert cards.card
    cards.writes.clear()
    error: type[Exception] = ManualRequiredError
    storage.content = b"changed in Drive"
    if case == "retryable":
        error = RetryableError

        def fail(_video: VideoRef) -> bytes:
            raise RetryableError("synthetic Drive outage")

        storage.read = fail  # type: ignore[assignment, method-assign]
    elif case == "foreign":
        cards.card["Video Hash"] = "f" * 64
    else:
        cards.card["Storage Status"] = case
    with pytest.raises(error):
        flow["S02"](s)
    assert cards.writes == []


def test_publication_storage_status_write_failure_keeps_the_drive_error(
    run_id: str, tmp_path: Path
) -> None:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    s.update(flow["S01"](s))
    s.update(flow["S02"](s))

    def fail(*_args: object, **_kwargs: object) -> None:
        raise ManualRequiredError("synthetic lost Notion reply")

    cards.set_status = fail  # type: ignore[method-assign]
    storage.content = b"changed in Drive"
    with pytest.raises(ManualRequiredError, match="Drive 영상 바이트"):
        flow["S02"](s)


@pytest.mark.parametrize("gone", ["deleted", "trashed"])
def test_publication_storage_status_is_unknown_when_the_drive_file_is_gone(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: str
) -> None:
    from adapters.approved_video import ApprovedVideos

    fake = install_transport(monkeypatch)
    s = approved(run_id, tmp_path)
    cards = Cards(run_id)
    flow = nodes(cast(Storage, ApprovedVideos(root_folder_id="root")), cards, Publisher())
    s.update(flow["S01"](s))
    s.update(flow["S02"](s))
    assert cards.card
    cards.writes.clear()
    if gone == "deleted":
        fake.reject_ids.add(s["drive_file_id"])
    else:
        fake.rows[s["drive_file_id"]]["trashed"] = True
    with pytest.raises(ManualRequiredError) as caught:
        flow["S02"](s)
    assert type(caught.value) is ManualRequiredError
    assert cards.writes == [("Storage Status", "UNKNOWN")]


@pytest.mark.parametrize("change", ["bytes", "sharing", "lookup"])
def test_publication_storage_status_is_not_restored_on_stale_evidence(
    run_id: str, tmp_path: Path, change: str
) -> None:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    shared = [True]
    flow = nodes(storage, cards, publisher, lambda _s: shared[0])
    s.update(flow["S01"](s))
    s.update(flow["S02"](s))
    assert cards.card
    cards.card["Storage Status"] = "UNKNOWN"
    cards.writes.clear()
    write = cards.set_status

    def fail(_video: VideoRef) -> bytes:
        raise RetryableError("synthetic Drive outage")

    def change_before_write(*args: Any, **kwargs: Any) -> None:
        # 첫 확인들이 끝나고 상태를 쓰기 직전에 근거가 바뀐다
        if change == "bytes":
            storage.content = b"changed in Drive"
        elif change == "sharing":
            shared[0] = False
        else:
            storage.read = fail  # type: ignore[assignment, method-assign]
        write(*args, **kwargs)

    cards.set_status = change_before_write  # type: ignore[method-assign]
    flow["S02"](s)
    assert cards.writes == [] and cards.card["Storage Status"] == "UNKNOWN"


def test_publication_booking_rejects_card_ownership_change(run_id: str, tmp_path: Path) -> None:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    s.update(flow["S01"](s))
    s.update(flow["S02"](s))
    assert cards.card
    cards.card["Storyboard"] = ["c" * 32]
    with pytest.raises(ManualRequiredError):
        flow["B01"](s)
    assert publisher.schedule_calls == 0 and videos.publication(run_id) is None


def test_publication_card_requires_s01_output(run_id: str, tmp_path: Path) -> None:
    s = approved(run_id, tmp_path)
    cards, publisher = Cards(run_id), Publisher()
    with pytest.raises(FatalError, match="S01에서 확인한 영상의 Drive ID"):
        nodes(Storage(), cards, publisher)["S02"](s)
    assert cards.creates == publisher.schedule_calls == 0


@pytest.mark.parametrize("change", ["hash", "drive", "same-run-revision", "page", "registration"])
def test_publication_card_requires_the_registered_storyboard(
    run_id: str, tmp_path: Path, change: str
) -> None:
    s = approved(run_id, tmp_path)
    cards, publisher = Cards(run_id), Publisher()
    flow = nodes(Storage(), cards, publisher)
    s.update(flow["S01"](s))
    match change:
        case "hash":
            cards.board["Content Hash"] = "d" * 64
        case "drive":
            cards.board["Drive File ID"] = "another_file"
        case "same-run-revision":
            with connect() as conn:
                conn.execute(
                    "insert into storyboard_versions (candidate_id, version, content_sha256,"
                    " status, drive_file_id, til_version)"
                    " values (%s, 2, %s, 'STORED', %s, 'til@1')",
                    (run_id, "d" * 64, "storyboard_json_2"),
                )
            other = storyboards.read(run_id, 2)
            assert other is not None
            cards.board.update(
                {"Content Hash": other.content_sha256, "Drive File ID": other.drive_file_id}
            )
        case "page":
            cards.board["url"] = "https://www.notion.so/" + "d" * 32
        case "registration":
            claim = resources.claim(
                "notion", "storyboards", run_id, 1, content_hash="a" * 64, parent_id=BOARD_SOURCE
            )
            resources.unknown(claim)
    with pytest.raises(ManualRequiredError):
        flow["S02"](s)
    assert cards.creates == publisher.schedule_calls == 0


def test_publication_card_rechecks_storyboard_before_create(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    s.update(flow["S01"](s))
    original_read = storage.read

    def changed_while_reading_video(video: VideoRef) -> bytes:
        cards.board["Drive File ID"] = "another_file"
        return original_read(video)

    monkeypatch.setattr(storage, "read", changed_while_reading_video)
    with pytest.raises(ManualRequiredError):
        flow["S02"](s)
    assert cards.creates == publisher.schedule_calls == 0


@pytest.mark.parametrize(
    "scenario",
    [
        "published",
        "unknown-booking",
        "record-retry",
        "stored-retry",
        "lost-drive-reply",
        "lost-card-reply-hidden",
        "lost-card-reply-visible",
        "s02-time-same",
        "s02-time-equivalent",
        "s02-time-changed",
        "s02-time-cleared",
        "s02-initial-time-retry",
        "reapproved-time",
        "reapproved-manual-time",
        "reapproved-cleared-time",
        "reapproved-time-retry",
        "reapproved-unresolved",
    ],
)
def test_publication_production_nodes_reopen_postgres_graph_without_repeating_effects(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    from test_graph import Clock, Run  # type: ignore[import-not-found]

    from adapters import resources, run_records
    from adapters.approved_video import ApprovedVideos
    from common.exceptions import RetryableError
    from reelforge import runs

    fake: FakeDrive = install_transport(monkeypatch)
    path = tmp_path / "approved.mp4"
    path.write_bytes(CONTENT)
    cards, publisher = Cards(run_id), Publisher()
    effects: list[str] = []
    reapproval = scenario.startswith("reapproved-")
    new_due = (datetime.fromisoformat(DUE) + timedelta(hours=2)).isoformat()
    expire_time = reapproval
    lose_reapproval_checkpoint = scenario == "reapproved-time-retry"
    if reapproval:
        monkeypatch.setattr("reelforge.graph.datetime", Clock)
        monkeypatch.setattr(Clock, "current", datetime.fromisoformat(DUE) - timedelta(minutes=30))
    lose_card_checkpoint = scenario.startswith("s02-time-") or scenario == "lost-card-reply-visible"
    fail_initial_time = scenario == "s02-initial-time-retry"
    set_initial_time = cards.set_publish_info

    def initial_time(key: object, values: Any, *, page_id: str, **kwargs: Any) -> None:
        nonlocal fail_initial_time
        if fail_initial_time:
            fail_initial_time = False
            raise RetryableError("synthetic interruption before first schedule write")
        set_initial_time(key, values, page_id=page_id, **kwargs)

    monkeypatch.setattr(cards, "set_publish_info", initial_time)

    class Notifier:
        def send(self, text: str) -> None:
            effects.append(text)

    def build(saver: Any) -> Any:
        flow = build_publication_nodes(
            storage=ApprovedVideos(root_folder_id="root"),
            records=cast(RecordStore, cards),
            publisher=publisher,
            can_share=lambda s: True,
        )
        graph_nodes = flow.as_graph_nodes()
        card_node = graph_nodes["S02"]

        def card_then_stop(s: State) -> Any:
            nonlocal lose_card_checkpoint, expire_time, lose_reapproval_checkpoint
            update = card_node(s)
            if expire_time:
                expire_time = False
                Clock.current = datetime.fromisoformat(DUE) + timedelta(hours=1)
            if lose_reapproval_checkpoint and s["publish_at"] == new_due:
                lose_reapproval_checkpoint = False
                raise RetryableError("synthetic lost reapproved S02 checkpoint")
            if lose_card_checkpoint:
                lose_card_checkpoint = False
                raise RetryableError("synthetic lost S02 checkpoint after schedule write")
            return update

        graph_nodes["S02"] = card_then_stop
        selection = run_id + "@1"
        assessed = {
            selection: selected_result(run_id),
            "b@1": {**selected_result("b"), "score": 59},
            "c@1": {**selected_result("c"), "score": 58},
        }
        return Run(
            saver=saver,
            P04=lambda s: {"phase": "GENERAL", "expected": list(assessed)},
            E01=lambda s: {"results": assessed},
            M03=lambda s: {
                "video_id": run_id,
                "video_version": 1,
                "preview_ref": str(path),
                "preview_sha256": HASH,
                "qc": True,
                "caption": "문구",
                "channel_id": "channel",
                "publish_at": DUE,
            },
            **graph_nodes,
        ).app

    first: Input = {
        "run_id": run_id,
        "dedup_key": run_id,
        "config_rev": "1",
        "topic_id": "topic",
        "source_refs": ["source"],
    }
    notifier = Notifier()
    pending = runs.start(first, build, notifier)
    assert pending.interrupts[0].value["stage"] == "H02"
    assert publisher.schedule_calls == cards.creates == len(fake.uploads) == 0
    if scenario == "unknown-booking":
        publisher.error = ManualRequiredError("synthetic lost booking reply")
    original = videos.stored
    fail_stored = scenario == "stored-retry"

    def store(*args: Any) -> None:
        nonlocal fail_stored
        if fail_stored:
            fail_stored = False
            raise RetryableError("synthetic DB result loss after Drive DONE")
        original(*args)

    monkeypatch.setattr(videos, "stored", store)
    reply = {
        "request_id": pending.interrupts[0].value["request_id"],
        "decision": "approve",
        "reviewer_id": run_id,
        "role": "USER",
    }
    if scenario.startswith("lost-"):
        fake.lose_response = scenario == "lost-drive-reply"
        cards.lose_create_reply = scenario.startswith("lost-card-reply-")
        cards.hide_created = scenario == "lost-card-reply-hidden"
        if scenario == "lost-card-reply-visible":
            # 카드를 다시 찾은 뒤 S02 체크포인트 직전에서 멈춰 예약과 구분한다.
            with pytest.raises(RetryableError, match="lost S02 checkpoint"):
                runs.answer(run_id, reply, build, notifier)
            pending = runs.start(first, build, notifier)
            assert pending.next == ("S02",) and not pending.values.get("notion_id")
            lose_card_checkpoint = True
            with pytest.raises(RetryableError, match="lost S02 checkpoint"):
                runs.proceed(run_id, build, notifier)
            receipt = resources.read(resources.operation_key("notion", "publications", run_id, 1))
            assert receipt and receipt.status == "DONE" and receipt.external_id == PAGE
            assert cards.writes == [{"Scheduled At": datetime.fromisoformat(DUE)}]
        else:
            pending = runs.answer(run_id, reply, build, notifier)
            waiting = pending.interrupts[0].value
            assert waiting["stage"] == "CONFIRM"
            assert waiting["node"] == ("S01" if fake.lose_response else "S02")
            before = list(fake.uploads)
            assert runs.proceed(run_id, build, notifier).interrupts == pending.interrupts
            assert fake.uploads == before and not cards.writes

        assert fake.bodies == {"video-file": path.read_bytes()}
        assert sha256(fake.bodies["video-file"]).hexdigest() == pending.values["preview_sha256"]
        upload_ids = [row["id"] for row in fake.uploads]
        assert upload_ids == ["run-folder", "video-file"] + (
            ["video-file"] if fake.lose_response else []
        )
        assert publisher.schedule_calls == 0 and not publisher.lookups
        assert videos.publication(run_id) is None
        if fake.lose_response:
            assert cards.creates == 0 and cards.card is None
        else:
            video = videos.videos(run_id)[-1]
            assert cards.creates == 1 and cards.card
            assert cards.card["Drive File ID"] == video.drive_file_id == "video-file"
            assert cards.card["Video Hash"] == video.sha256 == HASH
            assert cards.card["Video Version"] == video.version == 1
            assert (video.candidate_id, video.candidate_version) == (run_id, 1)
            assert cards.card["Storyboard"] == [BOARD]
            assert cards.card["Publish Status"] == "READY_TO_SCHEDULE"
        return
    if reapproval:
        pending = runs.answer(run_id, reply, build, notifier)
        assert pending.interrupts[0].value["stage"] == "H02"
        assert pending.interrupts[0].value["publish_at_passed"]
        assert pending.values["notion_id"] == PAGE
        assert cards.card and cards.card["date:Scheduled At:start"] == DUE
        assert cards.creates == len(cards.writes) == 1 and publisher.schedule_calls == 0
        previous = videos.reviews(run_id)[-1].request
        assert previous
        if scenario == "reapproved-manual-time":
            cards.card["date:Scheduled At:start"] = (
                datetime.fromisoformat(DUE) + timedelta(minutes=30)
            ).isoformat()
        if scenario == "reapproved-cleared-time":
            cards.card["date:Scheduled At:start"] = None
        if scenario == "reapproved-unresolved":
            claim = resources.claim(
                "buffer",
                "publication",
                f"{run_id}:{previous.digest()}",
                1,
                content_hash=previous.digest(),
                run_id=run_id,
            )
            resources.mark_sent(claim)
            resources.unknown(claim)
        existing_time = cards.card["date:Scheduled At:start"]
        monkeypatch.setattr("test_publication_nodes.DUE", new_due)
        again = {
            **reply,
            "request_id": pending.interrupts[0].value["request_id"],
            "publish_at": new_due,
        }
        if scenario == "reapproved-time-retry":
            with pytest.raises(RetryableError):
                runs.answer(run_id, again, build, notifier)
            checkpoint = runs.start(first, build, notifier)
            assert checkpoint.next == ("S02",) and checkpoint.values["notion_id"] == PAGE
            assert cards.card["date:Scheduled At:start"] == new_due
            assert len(cards.writes) == 2 and publisher.schedule_calls == 0
            pending = runs.proceed(run_id, build, notifier)
        else:
            pending = runs.answer(run_id, again, build, notifier)
        current = videos.reviews(run_id)[-1].request
        assert current and current.publish_at == new_due and current.digest() != previous.digest()
        if scenario in (
            "reapproved-manual-time",
            "reapproved-cleared-time",
            "reapproved-unresolved",
        ):
            assert pending.interrupts[0].value["stage"] == "CONFIRM"
            assert pending.interrupts[0].value["node"] == "S02"
            assert cards.card["date:Scheduled At:start"] == existing_time
            assert len(cards.writes) == 1 and publisher.schedule_calls == 0
            assert videos.publication(run_id) is None
            return
        assert cards.card["date:Scheduled At:start"] == new_due
        assert len(cards.writes) == 4
        assert cards.writes[2:] == [
            {"Buffer Post ID": "post"},
            ("Publish Status", "SCHEDULED"),
        ]
    elif scenario.startswith("s02-"):
        with pytest.raises(RetryableError):
            runs.answer(run_id, reply, build, notifier)
        checkpoint = runs.start(first, build, notifier)
        assert checkpoint.next == ("S02",) and not checkpoint.values.get("notion_id")
        assert cards.card and cards.creates == 1 and publisher.schedule_calls == 0
        assert videos.publication(run_id) is None
        if scenario == "s02-initial-time-retry":
            assert not cards.writes and not cards.card.get("date:Scheduled At:start")
        else:
            assert len(cards.writes) == 1 and cards.card["date:Scheduled At:start"] == DUE
            changed = {
                "s02-time-same": DUE,
                "s02-time-equivalent": "2099-12-25T09:00:00+09:00",
                "s02-time-changed": "2099-12-25T01:00:00+00:00",
                "s02-time-cleared": None,
            }[scenario]
            cards.card["date:Scheduled At:start"] = changed
        writes_before_resume = len(cards.writes)
        pending = runs.proceed(run_id, build, notifier)
        if scenario in ("s02-time-changed", "s02-time-cleared"):
            assert pending.interrupts[0].value["stage"] == "CONFIRM"
            assert pending.interrupts[0].value["node"] == "S02"
            assert cards.card["date:Scheduled At:start"] == changed
            assert len(cards.writes) == writes_before_resume
            assert publisher.schedule_calls == 0 and videos.publication(run_id) is None
            assert runs.proceed(run_id, build, notifier).interrupts == pending.interrupts
            assert (len(fake.uploads), cards.creates, publisher.schedule_calls) == (2, 1, 0)
            return
        if scenario != "s02-initial-time-retry":
            assert cards.card["date:Scheduled At:start"] == changed
            assert len(cards.writes) == writes_before_resume + 2
            assert cards.writes[writes_before_resume:] == [
                {"Buffer Post ID": "post"},
                ("Publish Status", "SCHEDULED"),
            ]
    elif scenario == "stored-retry":
        with pytest.raises(RetryableError):
            runs.answer(run_id, reply, build, notifier)
        assert len(fake.uploads) == 2 and publisher.schedule_calls == 0
        pending = runs.proceed(run_id, build, notifier)
    else:
        pending = runs.answer(run_id, reply, build, notifier)
    assert len(fake.uploads) == 2 and cards.creates == 1 and publisher.schedule_calls == 1
    journal = resources.read(resources.operation_key("drive", "approved_video", run_id, 1))
    assert journal and journal.status == "DONE" and journal.external_id == "video-file"
    assert len(videos.reviews(run_id)) == (2 if reapproval else 1)
    if scenario == "unknown-booking":
        assert pending.values["publication"] == "UNKNOWN"
        assert not pending.interrupts
        assert runs.proceed(run_id, build, notifier).values["publication"] == "UNKNOWN"
        assert publisher.schedule_calls == 1
        saved = videos.publication(run_id)
        assert saved and saved.status == "UNKNOWN"
        from common.notifications import Alert

        assert any(Alert.CHECK_POST in message for message in effects)
        return
    assert pending.interrupts[0].value == {
        "stage": "V01",
        "next_check_at": new_due if reapproval else DUE,
    }
    publisher.post = PostResult("PUBLISHED", REEL, SENT)
    set_info = cards.set_publish_info
    fail_record = scenario == "record-retry"

    def publish_info(
        key: object, values: Any, *, page_id: str, before_write: PublicationWriteGuard | None = None
    ) -> None:
        nonlocal fail_record
        if fail_record and "Buffer Post ID" in values:
            fail_record = False
            raise RetryableError("synthetic Notion write failure")
        set_info(key, values, page_id=page_id, before_write=before_write)

    monkeypatch.setattr(cards, "set_publish_info", publish_info)
    if scenario == "record-retry":
        with pytest.raises(RetryableError):
            runs.proceed(run_id, build, notifier)
        saved = videos.publication(run_id)
        assert saved and (saved.status, saved.permalink, saved.published_at) == (
            "PUBLISHED",
            REEL,
            SENT,
        )
    finished = runs.proceed(run_id, build, notifier)
    assert finished.values["publication"] == "PUBLISHED" and not finished.next
    assert cards.writes[-1] == ("Publish Status", "PUBLISHED")
    assert (len(fake.uploads), cards.creates, publisher.schedule_calls) == (2, 1, 1)
    history = run_records.read(run_id)
    assert any(event.node == "H02" and event.decision == "approve" for event in history)
    assert any(event.node == "S01" and event.status == "SUCCEEDED" for event in history)
    assert any(event.node == "F01" and event.status == "SUCCEEDED" for event in history)


@pytest.mark.parametrize("reference", [None, "", "unrelated-booking"])
def test_publication_finish_rejects_invalid_reference_before_any_external_io(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reference: str | None
) -> None:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    s["drive_file_id"] = flow["S01"](s)["drive_file_id"]
    s["notion_id"] = flow["S02"](s)["notion_id"]
    booked = flow["B01"](s)
    s["buffer_post_id"] = booked["buffer_post_id"]
    s["publication"] = booked["publication"]
    publisher.post = PostResult("PUBLISHED", REEL, SENT)
    s.update(flow["V01"](s))
    if reference is None:
        del s["verification_ref"]
    else:
        s["verification_ref"] = reference

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("invalid verification_ref reached an external service")

    monkeypatch.setattr(cards, "find", forbidden)
    monkeypatch.setattr(cards, "source_id", forbidden)
    monkeypatch.setattr(publisher, "result", forbidden)
    with pytest.raises(ManualRequiredError):
        flow["F01"](s)


def test_publication_finish_preserves_late_fields_before_extended_card_lookup_retry(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from common.exceptions import RetryableError

    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    s["drive_file_id"] = flow["S01"](s)["drive_file_id"]
    s["notion_id"] = flow["S02"](s)["notion_id"]
    booked = flow["B01"](s)
    s["buffer_post_id"] = booked["buffer_post_id"]
    s["publication"] = booked["publication"]
    publisher.post = PostResult("PUBLISHED", None)
    s.update(flow["V01"](s))
    publisher.post = PostResult("PUBLISHED", REEL, SENT)
    find = cards.find

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise RetryableError("synthetic Notion outage before expanded card check")

    monkeypatch.setattr(cards, "find", unavailable)
    with pytest.raises(RetryableError):
        flow["F01"](s)
    saved = videos.publication(run_id)
    assert saved and (saved.status, saved.permalink, saved.published_at) == (
        "PUBLISHED",
        REEL,
        SENT,
    )
    monkeypatch.setattr(cards, "find", find)
    publisher.post = PostResult("PUBLISHED", None)
    flow["F01"](s)
    assert cards.writes[-2]["Instagram URL"] == REEL
    assert cards.writes[-2]["Published At"] == SENT
    assert publisher.schedule_calls == 1


@pytest.mark.parametrize("tampered", ["page-and-relation", "json-file"])
def test_publication_finish_preserves_post_and_rejects_changed_storyboard_identity(
    run_id: str, tmp_path: Path, tampered: str
) -> None:
    s = approved(run_id, tmp_path)
    cards, publisher = Cards(run_id), Publisher()
    flow = nodes(Storage(), cards, publisher)
    s.update(flow["S01"](s))
    s.update(flow["S02"](s))
    s.update(flow["B01"](s))
    publisher.post = PostResult("PUBLISHED", None)
    s.update(flow["V01"](s))
    publisher.post = PostResult("PUBLISHED", REEL, SENT)
    assert cards.card is not None
    writes = cards.writes.copy()

    if tampered == "page-and-relation":
        replacement = "d" * 32
        cards.board["url"] = "https://www.notion.so/" + replacement
        cards.card["Storyboard"] = [replacement]
    else:
        cards.board["Drive File ID"] = "different_json"

    with pytest.raises(ManualRequiredError):
        flow["F01"](s)
    assert cards.writes == writes
    saved = videos.publication(run_id)
    assert saved and (saved.status, saved.buffer_post_id, saved.permalink, saved.published_at) == (
        "PUBLISHED",
        "post",
        REEL,
        SENT,
    )

    cards.board = storyboard_row(run_id)
    cards.card["Storyboard"] = [BOARD]
    publisher.post = PostResult("PUBLISHED", None)
    flow["F01"](s)
    assert cards.writes[-2]["Instagram URL"] == REEL
    assert cards.writes[-2]["Published At"] == SENT
    assert publisher.schedule_calls == 1


@pytest.mark.parametrize("storyboard_changed", [False, True])
def test_publication_finish_preserves_ledger_when_video_card_does_not_match(
    run_id: str, tmp_path: Path, storyboard_changed: bool
) -> None:
    s = approved(run_id, tmp_path)
    cards, publisher = Cards(run_id), Publisher()
    flow = nodes(Storage(), cards, publisher)
    for step in ("S01", "S02", "B01"):
        s.update(flow[step](s))
    publisher.post = PostResult("PUBLISHED", None)
    s.update(flow["V01"](s))
    before = videos.publication(run_id)
    writes = cards.writes.copy()
    assert before and before.status == "PUBLISHED" and before.permalink is None
    assert cards.card is not None
    cards.card["Drive File ID"] = "another_video"
    if storyboard_changed:
        cards.board["Drive File ID"] = "another_storyboard"
    publisher.post = PostResult("PUBLISHED", REEL, SENT)

    with pytest.raises(ManualRequiredError, match="승인한 영상"):
        flow["F01"](s)
    assert cards.writes == writes
    assert videos.publication(run_id) == before


@pytest.mark.parametrize(
    ("change", "late", "expected", "message"),
    [
        ("video", False, ManualRequiredError, "승인한 영상"),
        ("video", True, ManualRequiredError, "승인한 영상"),
        ("board-mismatch-and-video", True, ManualRequiredError, "승인한 영상"),
        ("board-retry-and-video", True, ManualRequiredError, "승인한 영상"),
        ("previous", True, ManualRequiredError, "이전 영상 판본"),
        ("board-relation", True, ManualRequiredError, "콘티 판본"),
        ("board-retry", True, RetryableError, "storyboard temporarily unavailable"),
        ("ownership-retry", True, RetryableError, "ownership read temporarily unavailable"),
    ],
    ids=[
        "replaced-video-known-result",
        "replaced-video-late-result",
        "replaced-video-and-storyboard",
        "replaced-video-and-storyboard-retry",
        "changed-previous-video",
        "changed-storyboard-relation",
        "storyboard-retry-with-owned-video",
        "ownership-retry",
    ],
)
def test_publication_finish_rechecks_latest_card_after_storyboard(
    run_id: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    late: bool,
    expected: type[Exception],
    message: str,
) -> None:
    s = approved(run_id, tmp_path)
    cards, publisher = Cards(run_id), Publisher()
    flow = nodes(Storage(), cards, publisher)
    for step in ("S01", "S02", "B01"):
        s.update(flow[step](s))
    publisher.post = PostResult("PUBLISHED", None if late else REEL, None if late else SENT)
    s.update(flow["V01"](s))
    before = videos.publication(run_id)
    writes = cards.writes.copy()
    publisher.post = PostResult("PUBLISHED", REEL, SENT)
    assert before is not None and cards.card is not None
    card = cards.card
    find = cards.find
    storyboard_read = False
    unavailable = RetryableError("ownership read temporarily unavailable")
    unavailable.retry_after = 11

    def find_snapshot(database: str, key: object, *, source_id: str | None = None) -> Any:
        nonlocal storyboard_read
        if database == "Storyboards" and not storyboard_read:
            storyboard_read = True
            if change in ("video", "board-mismatch-and-video", "board-retry-and-video"):
                card["Drive File ID"] = "different-approved-video"
            if change == "board-mismatch-and-video":
                cards.board["Drive File ID"] = "different-storyboard-json"
            if change in ("board-retry", "board-retry-and-video"):
                raise RetryableError("storyboard temporarily unavailable")
            if change == "previous":
                card["Previous Version"] = ["d" * 32]
            if change == "board-relation":
                card["Storyboard"] = ["d" * 32]
        if database == "Publications" and storyboard_read and change == "ownership-retry":
            raise unavailable
        row = find(database, key, source_id=source_id)
        # The real adapter returns a snapshot of each query, independent of later card edits.
        return row.copy() if row is not None else None

    monkeypatch.setattr(cards, "find", find_snapshot)
    with pytest.raises(expected, match=message) as stopped:
        flow["F01"](s)
    assert storyboard_read and cards.writes == writes
    after = videos.publication(run_id)
    if change in ("board-relation", "board-retry"):
        assert after and (after.permalink, after.published_at) == (REEL, SENT)
    else:
        assert after == before
    if change == "ownership-retry":
        assert stopped.value is unavailable


@pytest.mark.parametrize(
    "change",
    [
        "allow",
        "sharing",
        "sharing-during-card-check",
        "card-time-during-storyboard-query",
        "card-post-during-storyboard-query",
        "card",
        "caption",
        "channel",
        "review",
        "storyboard",
        "duplicate-storyboard",
        "storyboard-during-create-lookup",
        "booked",
        "time",
        "time-tz",
        "time-minute",
        "s02-first-edit",
        "s02-reapproval-edit",
        "s02-reapproval-clear",
        "s02-reapproval-equivalent",
        "s02-post-create-drive",
        "s02-post-create-hash",
        "s02-post-create-time",
        "s02-reapproval-drive",
        "s02-reapproval-storyboard",
        "s02-reapproval-previous",
        "r2-s02-drive",
        "r2-s02-hash",
        "r2-s02-combined-time",
        "r2-s02-combined-booking",
        "r2-reapproval-relation",
        "r2-reapproval-combined-time",
        "r2-f01-info-hash",
        "r2-f01-info-storyboard",
        "r2-f01-info-noop",
        "r2-f01-status-relation",
        "r2-f01-status-drive",
        "r2-f01-equivalent-relation",
    ],
)
def test_publication_real_notion_adapter_inside_buffer_async_guard(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    import json
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    import httpx
    from fastmcp import Client

    from adapters import buffer, notion

    s = approved(run_id, tmp_path)
    storage = Storage()
    sharing = True
    operations: list[str] = []
    card: dict[str, Any] | None = None
    card_edit_during_storyboard = {
        "s02-post-create-drive": (1, "Drive File ID", "other-video"),
        "s02-post-create-hash": (1, "Video Hash", "e" * 64),
        "s02-post-create-time": (1, "date:Scheduled At:start", "2099-12-25T01:00:00+00:00"),
        "s02-reapproval-drive": (3, "Drive File ID", "other-video"),
        "s02-reapproval-storyboard": (3, "Storyboard", json.dumps(["d" * 32])),
        "s02-reapproval-previous": (3, "Previous Version", json.dumps(["d" * 32])),
    }.get(change)
    post_create_storyboard_reads = 0
    card_edited = False
    write_edit = {
        "r2-s02-drive": ("info", "Drive File ID", "other-video"),
        "r2-s02-hash": ("info", "Video Hash", "e" * 64),
        "r2-s02-combined-time": ("info", "Drive File ID", "other-video"),
        "r2-s02-combined-booking": ("info", "Drive File ID", "other-video"),
        "r2-reapproval-relation": ("info", "Previous Version", json.dumps(["d" * 32])),
        "r2-reapproval-combined-time": ("info", "Drive File ID", "other-video"),
        "r2-f01-info-hash": ("info", "Video Hash", "e" * 64),
        "r2-f01-info-storyboard": ("info", "Storyboard", json.dumps(["d" * 32])),
        "r2-f01-info-noop": ("info", "Drive File ID", "other-video"),
        "r2-f01-status-relation": ("status", "Storyboard", json.dumps(["d" * 32])),
        "r2-f01-status-drive": ("status", "Drive File ID", "other-video"),
        "r2-f01-equivalent-relation": ("status", "Storyboard", json.dumps([BOARD])),
    }.get(change)
    write_active: str | None = None
    inject_at_final_fetch = False
    publisher = Publisher()
    source = "notion_publications_data_source_id"
    board = storyboard_row(run_id)
    board["Drive File ID"] = BOARD_FILE.replace("_", r"\_")
    for name in notion.DATA_SOURCES:
        monkeypatch.setenv(name, name.lower())
    monkeypatch.setenv("BUFFER_ORGANIZATION_ID", "organization-fake")
    monkeypatch.setenv("BUFFER_CHANNEL_ID", "channel")

    @asynccontextmanager
    async def connection() -> AsyncIterator[Client[Any]]:
        yield cast(Client[Any], object())

    async def notion_call(client: Any, tool: str, arguments: dict[str, Any], **kw: Any) -> Any:
        nonlocal card, sharing, post_create_storyboard_reads, card_edited
        if "put" in operations:
            operations.append("notion-after-upload")
            if change == "sharing-during-card-check":
                sharing = False
        if tool == "notion-query-data-sources":
            query = arguments["data"]
            is_board = query["data_source_url"] == "collection://" + BOARD_SOURCE
            row = board if is_board else card
            if is_board and card is not None and card_edit_during_storyboard is not None:
                post_create_storyboard_reads += 1
                read_number, field, value = card_edit_during_storyboard
                if post_create_storyboard_reads == read_number:
                    card[field] = value
                    card_edited = True
            if is_board and "put" in operations and card is not None:
                if change == "card-time-during-storyboard-query":
                    card["date:Scheduled At:start"] = "2099-12-25T01:00:00+00:00"
                elif change == "card-post-during-storyboard-query":
                    card["Buffer Post ID"] = "already-scheduled"
            if not is_board and card is None and change == "storyboard-during-create-lookup":
                board["Content Hash"] = "d" * 64
            expected = {f["property"]: f["value"]["value"] for f in query["filter"]["filters"]}
            matched = row is not None and all(row.get(k) == v for k, v in expected.items())
            if is_board and change == "duplicate-storyboard":
                return {"results": [board, board], "has_more": False}
            return {"results": [row] if matched else [], "has_more": False}
        if tool == "notion-fetch":
            is_board = arguments["id"].endswith(BOARD)
            row = board if is_board else card
            assert row
            if not is_board and inject_at_final_fetch and write_edit is not None:
                operation, field, value = write_edit
                if write_active == operation and not card_edited:
                    row[field] = value
                    if change.endswith("combined-time"):
                        row["date:Scheduled At:start"] = "2099-12-25T01:00:00+00:00"
                    elif change == "r2-s02-combined-booking":
                        row["Buffer Post ID"] = "already-booked"
                    card_edited = True
            owner = BOARD_SOURCE if is_board else source
            return {
                "metadata": {"type": "page"},
                "url": row["url"],
                "text": (
                    f'<page url="{row["url"]}"><ancestor-path>'
                    f'<parent-data-source url="collection://{owner}"></parent-data-source>'
                    "</ancestor-path><properties>" + json.dumps(row) + "</properties></page>"
                ),
            }
        if tool == "notion-create-pages":
            assert arguments["parent"] == {"type": "data_source_id", "data_source_id": source}
            card = dict(arguments["pages"][0]["properties"])
            # 실제 Notion MCP의 fetch는 relation을 JSON 문자열로 돌려줄 수 있다.
            card["Storyboard"] = json.dumps(["https://www.notion.so/Chosen-storyboard-" + BOARD])
            card["Previous Version"] = "[]"
            card["url"] = "https://www.notion.so/" + PAGE
            return {"pages": [{"id": PAGE}]}
        if tool == "notion-update-page":
            assert card
            operations.append(tool)
            card.update(arguments["properties"])
            return {}
        pytest.fail("unexpected Notion tool " + tool)

    async def buffer_call(client: Any, tool: str, arguments: dict[str, Any], **kw: Any) -> Any:
        operations.append(tool)
        match tool:
            case "list_posts":
                return {"edges": [], "pageInfo": {"hasNextPage": False}}
            case "get_channel":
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
                return {"id": "post"}
            case _:
                pytest.fail("unexpected Buffer tool " + tool)

    def put(request: httpx.Request) -> httpx.Response:
        nonlocal sharing
        operations.append("put")
        assert request.content == CONTENT and card
        if change == "sharing":
            sharing = False
        elif change == "card":
            card["Storyboard"] = json.dumps(["c" * 32])
        elif change == "caption":
            card["Caption"] = "changed during upload"
        elif change == "channel":
            card["Buffer Channel ID"] = "other-channel"
        elif change == "review":
            card["Review Decision"] = "REJECTED"
        elif change == "storyboard":
            board["Content Hash"] = "d" * 64
        elif change == "booked":
            card["Buffer Post ID"] = "already-scheduled"
        elif change == "time":
            card["date:Scheduled At:start"] = "2099-12-25T01:00:00+00:00"
        elif change == "time-tz":
            card["date:Scheduled At:start"] = "2099-12-25T09:00:00+09:00"
        elif change == "time-minute":
            card["date:Scheduled At:start"] = "2099-12-25T00:00:59+00:00"
        return httpx.Response(200, json={"status": "ready"})

    monkeypatch.setattr(notion, "connect", connection)
    monkeypatch.setattr(notion, "call", notion_call)
    monkeypatch.setattr(buffer, "connect", connection)
    monkeypatch.setattr(buffer, "call", buffer_call)
    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original_client(transport=httpx.MockTransport(put), **kw)
    )
    records = notion.NotionRecords()
    assert (
        isinstance(records, GuardedPublicationWrites) and records.supports_publication_write_guard
    )
    set_publish_info = records.set_publish_info
    set_status = records.set_status
    edited_time = {
        "s02-first-edit": "2099-12-25T01:00:00+00:00",
        "s02-reapproval-edit": "2099-12-25T01:00:00+00:00",
        "s02-reapproval-clear": None,
        "s02-reapproval-equivalent": "2099-12-25T09:00:59+09:00",
    }
    edit_before_write = change == "s02-first-edit"

    def edit_then_write(*args: Any, **kwargs: Any) -> None:
        nonlocal write_active
        if edit_before_write:
            assert card is not None
            card["date:Scheduled At:start"] = edited_time[change]
        write_active = "info"
        try:
            set_publish_info(*args, **kwargs)
        finally:
            write_active = None

    def status_with_final_fetch(*args: Any, **kwargs: Any) -> None:
        nonlocal write_active
        write_active = "status"
        try:
            set_status(*args, **kwargs)
        finally:
            write_active = None

    monkeypatch.setattr(records, "set_publish_info", edit_then_write)
    monkeypatch.setattr(records, "set_status", status_with_final_fetch)
    flow = build_publication_nodes(
        storage=storage,
        records=records,
        publisher=publisher if write_edit is not None else buffer.BufferPublisher(),
        can_share=lambda s: sharing,
    ).as_graph_nodes()
    s["drive_file_id"] = flow["S01"](s)["drive_file_id"]
    if change == "storyboard-during-create-lookup":
        with pytest.raises(ManualRequiredError):
            flow["S02"](s)
        assert card is None and "create_post" not in operations
        key = resources.operation_key("notion", "publications", run_id, 1)
        saved = resources.read(key)
        assert saved and (saved.status, saved.external_id) == ("PENDING", None)
        return
    if change == "duplicate-storyboard":
        with pytest.raises(ManualRequiredError, match="행이 여러 개"):
            flow["S02"](s)
        assert card is None and "create_post" not in operations
        return
    if change.startswith(("s02-reapproval-", "r2-reapproval-")):
        s["notion_id"] = flow["S02"](s)["notion_id"]
        review = videos.reviews(run_id)[-1]
        assert review.request is not None
        new_time = (datetime.fromisoformat(DUE) + timedelta(hours=2)).isoformat()
        reviewed_at = review.reviewed_at + timedelta(minutes=1)
        videos.add_review(
            videos.Review(
                run_id,
                2,
                run_id,
                1,
                "approve",
                run_id,
                reviewed_at,
                request=review.request.model_copy(update={"publish_at": new_time}),
            )
        )
        s["publish_at"] = new_time
        s["reviewed_at"] = reviewed_at.isoformat()
        s["approval_digest"] = approval_digest(s)
        edit_before_write = change in edited_time
        post_create_storyboard_reads = 0
        operations.clear()
    if write_edit is not None:
        if change.startswith("r2-f01-"):
            s.update(cast(State, flow["S02"](s)))
            s.update(cast(State, flow["B01"](s)))
            publisher.post = PostResult("PUBLISHED", REEL, SENT)
            s.update(cast(State, flow["V01"](s)))
            if change == "r2-f01-info-noop":
                assert card is not None
                card.update(
                    {
                        "Buffer Post ID": s["buffer_post_id"],
                        "Instagram URL": REEL,
                        "date:Published At:start": SENT.isoformat(),
                    }
                )
            stage = "F01"
        else:
            stage = "S02"
        first_schedule = resources.operation_key("notion", "publication_first_schedule", run_id, 1)
        schedule_before = resources.read(first_schedule)
        ledger_before = videos.publication(run_id)
        operations.clear()
        inject_at_final_fetch = True
        if change == "r2-f01-equivalent-relation":
            assert flow[stage](s)["permalink"] == REEL
            assert card_edited and card is not None and card["Publish Status"] == "PUBLISHED"
            assert operations.count("notion-update-page") == 2
            return
        message = "쓰기 전에"
        if change.endswith("combined-time"):
            message = "예약 시각이 바뀌었습니다"
        elif change == "r2-s02-combined-booking":
            message = "예약이 없는 것이 분명하지 않아"
        with pytest.raises(ManualRequiredError, match=message):
            flow[stage](s)
        assert card is not None and card_edited
        updates = operations.count("notion-update-page")
        if write_edit[0] == "status":
            assert updates == 1 and card["Publish Status"] != "PUBLISHED"
            assert card["Instagram URL"] == REEL
        else:
            assert updates == 0
        assert videos.publication(run_id) == ledger_before
        schedule_after = resources.read(first_schedule)
        if change.startswith("r2-s02-combined"):
            assert schedule_after and schedule_after.status == "UNKNOWN"
            card["Drive File ID"] = s["drive_file_id"]
            card.pop("date:Scheduled At:start", None)
            card.pop("Buffer Post ID", None)
            with pytest.raises(ManualRequiredError, match="다시 승인"):
                flow["S02"](s)
            assert operations.count("notion-update-page") == 0 and publisher.schedule_calls == 0
            assert resources.read(first_schedule) == schedule_after
        elif change == "r2-reapproval-combined-time":
            assert schedule_after == schedule_before
            assert card["date:Scheduled At:start"] == "2099-12-25T01:00:00+00:00"
        elif change.startswith("r2-s02-"):
            assert card.get("date:Scheduled At:start") is None and schedule_before is None
            assert schedule_after and (schedule_after.status, schedule_after.in_progress) == (
                "PENDING",
                False,
            )
        else:
            assert schedule_after == schedule_before
            assert card["date:Scheduled At:start"] == DUE
        return
    if card_edit_during_storyboard is not None:
        first_schedule = resources.operation_key("notion", "publication_first_schedule", run_id, 1)
        prior_schedule = resources.read(first_schedule)
        with pytest.raises(ManualRequiredError):
            flow["S02"](s)
        assert card_edited and card is not None
        expected_time = DUE if change.startswith("s02-reapproval-") else None
        if change == "s02-post-create-time":
            expected_time = str(card_edit_during_storyboard[2])
        assert card.get("date:Scheduled At:start") == expected_time
        assert "notion-update-page" not in operations and "create_post" not in operations
        assert resources.read(first_schedule) == prior_schedule
        assert videos.publication(run_id) is None
        return
    if change in edited_time and change != "s02-reapproval-equivalent":
        with pytest.raises(ManualRequiredError):
            s["notion_id"] = flow["S02"](s)["notion_id"]
            flow["B01"](s)
        assert card and card["date:Scheduled At:start"] == edited_time[change]
        assert "notion-update-page" not in operations
        assert "create_post" not in operations
        assert videos.publication(run_id) is None
        return
    s["notion_id"] = flow["S02"](s)["notion_id"]
    assert card and card["Review Decision"] == "APPROVED"
    assert card["date:Scheduled At:start"] == s["publish_at"]
    accepted = change in ("allow", "time-tz", "time-minute", "s02-reapproval-equivalent")
    if change in (
        "card",
        "caption",
        "channel",
        "review",
        "storyboard",
        "booked",
        "time",
        "card-time-during-storyboard-query",
        "card-post-during-storyboard-query",
    ):
        with pytest.raises(ManualRequiredError):
            flow["B01"](s)
    else:
        outcome = flow["B01"](s)
        assert outcome["publication"] == ("PENDING" if accepted else "FAILED")
    assert "notion-after-upload" in operations
    assert operations.count("create_post") == (1 if accepted else 0)


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("Buffer Post ID", "already-scheduled"),
        ("Instagram URL", REEL),
        ("Published At", SENT.isoformat()),
        ("date:Published At:start", SENT.isoformat()),
        ("Publish Status", "SCHEDULED"),
        ("Publish Status", "PUBLISHED"),
        ("Publish Status", "UNKNOWN"),
        ("Publish Status", "FAILED"),
        ("Publish Status", "CANCELLED"),
    ],
)
def test_publication_new_booking_rejects_remote_booking_evidence(
    run_id: str, tmp_path: Path, column: str, value: str
) -> None:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    s.update(flow["S01"](s))
    s.update(flow["S02"](s))
    assert cards.card
    cards.card["date:Scheduled At:start"] = DUE
    cards.card[column] = value
    with pytest.raises(ManualRequiredError):
        flow["B01"](s)
    assert publisher.schedule_calls == 0
    assert videos.publication(run_id) is None


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("Caption", "different caption"),
        ("Buffer Channel ID", "other-channel"),
        ("Review Decision", "REJECTED"),
    ],
)
@pytest.mark.parametrize("stage", ["existing-card", "before-upload"])
def test_publication_card_requires_current_approval_fields(
    run_id: str, tmp_path: Path, column: str, value: str, stage: str
) -> None:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    s.update(flow["S01"](s))
    s.update(flow["S02"](s))
    assert cards.card
    cards.card[column] = value
    with pytest.raises(ManualRequiredError):
        flow["S02" if stage == "existing-card" else "B01"](s)
    assert publisher.schedule_calls == 0


@pytest.mark.parametrize("lost_ledger", [False, True])
def test_publication_done_booking_recovers_without_external_io_before_v01(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost_ledger: bool
) -> None:
    from adapters import resources
    from common.exceptions import RetryableError
    from reelforge.publication_nodes import read_booking

    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    s.update(flow["S01"](s))
    s.update(flow["S02"](s))
    original = videos.save_publication

    def fail_ledger(*args: Any, **kw: Any) -> Any:
        if args[1] == "SCHEDULED":
            raise RetryableError("synthetic loss after resources.done")
        return original(*args, **kw)

    if lost_ledger:
        with monkeypatch.context() as patch:
            patch.setattr(videos, "save_publication", fail_ledger)
            with pytest.raises(RetryableError):
                flow["B01"](s)
    else:
        assert flow["B01"](s)["buffer_post_id"] == "post"
    before = read_booking(s)
    assert before and (before.status, before.external_id) == ("DONE", "post")
    assert cards.card
    cards.card["date:Scheduled At:start"] = "2099-12-25T01:00:00+00:00"

    def forbidden(*args: Any, **kw: Any) -> Any:
        pytest.fail("DONE recovery performed external I/O or a fresh authorization read")

    with monkeypatch.context() as patch:
        patch.setattr(cards, "find", forbidden)
        patch.setattr(cards, "source_id", forbidden)
        patch.setattr(storage, "read", forbidden)
        patch.setattr(publisher, "schedule", forbidden)
        recovered = nodes(storage, cards, publisher, forbidden)["B01"](s)
    assert recovered["buffer_post_id"] == "post"
    assert recovered["publication"] == "PENDING"
    assert resources.read(before.operation_key) == before
    assert publisher.schedule_calls == 1
    saved = videos.publication(run_id)
    assert saved and (saved.status, saved.buffer_post_id) == ("SCHEDULED", "post")
    s.update(recovered)
    with pytest.raises(ManualRequiredError):
        flow["V01"](s)
    cards.card["date:Scheduled At:start"] = DUE
    assert flow["V01"](s)["publication"] == "PENDING"
    assert publisher.lookups == ["post", "post"]


@pytest.mark.parametrize("storyboard_edited", [False, True])
def test_publication_f01_accepts_legitimate_published_card_evidence(
    run_id: str, tmp_path: Path, storyboard_edited: bool
) -> None:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    s["drive_file_id"] = flow["S01"](s)["drive_file_id"]
    s["notion_id"] = flow["S02"](s)["notion_id"]
    booked = flow["B01"](s)
    s["buffer_post_id"] = booked["buffer_post_id"]
    s["publication"] = booked["publication"]
    publisher.post = PostResult("PUBLISHED", REEL, SENT)
    s.update(flow["V01"](s))
    if storyboard_edited:
        cards.board["Content Hash"] = "d" * 64
    assert cards.card
    cards.card.update(
        {
            "Buffer Post ID": "post",
            "Instagram URL": REEL,
            "date:Published At:start": SENT.isoformat(),
            "Publish Status": "PUBLISHED",
            "date:Scheduled At:start": "2099-12-25T01:00:00+00:00",
        }
    )
    flow["F01"](s)
    assert cards.writes[-1] == ("Publish Status", "PUBLISHED")
    assert publisher.schedule_calls == 1
    saved = videos.publication(run_id)
    assert saved and (saved.status, saved.buffer_post_id, saved.permalink) == (
        "PUBLISHED",
        "post",
        REEL,
    )


@pytest.mark.parametrize(
    "dates",
    [
        {"date:Scheduled At:start": "2099-12-25T01:00:00+00:00"},
        {"Scheduled At": "2099-12-25T01:00:00+00:00"},
        {},
        {"date:Scheduled At:start": "2099-12-25T00:00:00"},
        {"date:Scheduled At:start": "not-a-date"},
        {"date:Scheduled At:start": DUE, "date:Scheduled At:end": "2099-12-25T01:00:00+00:00"},
    ],
    ids=["changed", "raw-changed", "missing", "naive", "malformed", "range"],
)
def test_publication_schedule_mismatch_never_sends(
    run_id: str, tmp_path: Path, dates: dict[str, str]
) -> None:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    s.update(flow["S01"](s))
    s.update(flow["S02"](s))
    assert cards.card
    for column in ("Scheduled At", "date:Scheduled At:start", "date:Scheduled At:end"):
        cards.card.pop(column, None)
    cards.card.update(dates)
    with pytest.raises(ManualRequiredError):
        flow["B01"](s)
    assert publisher.schedule_calls == 0 and videos.publication(run_id) is None


@pytest.mark.parametrize("column", ["Scheduled At", "date:Scheduled At:start"])
@pytest.mark.parametrize(
    "due",
    [DUE, "2099-12-25T09:00:00+09:00", "2099-12-25T00:00:59+00:00"],
    ids=["exact", "same-instant-other-zone", "notion-minute"],
)
def test_publication_schedule_accepts_notion_timezone_and_minute_precision(
    run_id: str, tmp_path: Path, column: str, due: str
) -> None:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    s.update(flow["S01"](s))
    s.update(flow["S02"](s))
    assert cards.card
    cards.card.pop("date:Scheduled At:start", None)
    cards.card[column] = due
    assert flow["B01"](s)["buffer_post_id"] == "post"
    assert publisher.schedule_calls == 1


def test_publication_unconfirmed_first_schedule_is_not_written_again(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """시각을 썼는지 모르는 채 멈추면, 빈 카드를 보고 다시 쓰지 않고 사람이 확인하게 한다."""
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    attempts = 0

    def unsure(*args: Any, **kwargs: Any) -> None:
        nonlocal attempts
        attempts += 1
        raise ManualRequiredError("synthetic unconfirmed schedule write")

    monkeypatch.setattr(cards, "set_publish_info", unsure)
    s.update(nodes(storage, cards, publisher)["S01"](s))
    for _ in range(2):
        with pytest.raises(ManualRequiredError):
            nodes(storage, cards, publisher)["S02"](s)
    assert attempts == 1

    # 사람이 승인한 시각을 직접 넣으면 그 값을 확인하고 이어 간다
    assert cards.card
    cards.card["date:Scheduled At:start"] = DUE
    assert nodes(storage, cards, publisher)["S02"](s)["notion_id"] == PAGE
    assert attempts == 1


def test_publication_legacy_finish_keeps_existing_result_setter_signature(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = approved(run_id, tmp_path)
    cards, publisher = Cards(run_id), Publisher()
    monkeypatch.setattr(cards, "supports_publication_write_guard", False)
    flow = nodes(Storage(), cards, publisher)
    for step in ("S01", "S02", "B01"):
        s.update(flow[step](s))
    publisher.post = PostResult("PUBLISHED", REEL, SENT)
    s.update(flow["V01"](s))
    publish_info = cards.set_publish_info

    def legacy_result(key: object, values: object, *, page_id: str) -> None:
        publish_info(key, values, page_id=page_id)

    monkeypatch.setattr(cards, "set_publish_info", legacy_result)
    assert flow["F01"](s)["permalink"] == REEL
    assert cards.writes[-2]["Instagram URL"] == REEL
    assert cards.writes[-1] == ("Publish Status", "PUBLISHED")


def test_publication_legacy_schedule_check_keeps_combined_conflict_blocked(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = approved(run_id, tmp_path)
    cards, publisher = Cards(run_id), Publisher()
    monkeypatch.setattr(cards, "supports_publication_write_guard", False)
    flow = nodes(Storage(), cards, publisher)
    s.update(flow["S01"](s))
    schedule_key = resources.operation_key("notion", "publication_first_schedule", run_id, 1)
    find = cards.find

    def edit_at_legacy_write(database: str, key: object, *, source_id: str | None = None) -> Any:
        row = find(database, key, source_id=source_id)
        if database == "Publications" and row is not None:
            work = resources.read(schedule_key)
            if work and work.status == "SENT":
                row["Drive File ID"] = "different-video"
                row["date:Scheduled At:start"] = "2099-12-25T01:00:00+00:00"
        return row

    monkeypatch.setattr(cards, "find", edit_at_legacy_write)
    with pytest.raises(ManualRequiredError, match="쓰기 전에"):
        flow["S02"](s)
    work = resources.read(schedule_key)
    assert work and work.status == "UNKNOWN"
    assert cards.card is not None
    cards.card["Drive File ID"] = s["drive_file_id"]
    cards.card.pop("date:Scheduled At:start")
    with pytest.raises(ManualRequiredError, match="다시 승인"):
        flow["S02"](s)
    assert cards.writes == [] and publisher.schedule_calls == 0


def test_publication_keeps_time_set_while_sharing_is_rechecked(run_id: str, tmp_path: Path) -> None:
    """첫 시각을 쓰기 전 공유를 다시 확인하는 동안 담당자가 넣은 시각을 덮어쓰지 않는다."""
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    changed = "2099-12-25T01:00:00+00:00"

    def share(_: State) -> bool:
        if cards.card is not None:
            cards.card["date:Scheduled At:start"] = changed
        return True

    flow = nodes(storage, cards, publisher, share)
    s.update(flow["S01"](s))
    with pytest.raises(ManualRequiredError):
        flow["S02"](s)
    assert cards.card and cards.card["date:Scheduled At:start"] == changed
    assert cards.writes == []


def _booked(run_id: str, tmp_path: Path) -> tuple[State, Storage, Cards, Publisher, Any, str]:
    s = approved(run_id, tmp_path)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    flow = nodes(storage, cards, publisher)
    s["drive_file_id"] = flow["S01"](s)["drive_file_id"]
    s["notion_id"] = flow["S02"](s)["notion_id"]
    booked = flow["B01"](s)
    s["buffer_post_id"] = booked["buffer_post_id"]
    s["publication"] = booked["publication"]
    key = resources.operation_key(
        "notion", "publication_scheduled", s["video_id"], s["video_version"]
    )
    return s, storage, cards, publisher, flow, key


def test_publication_scheduled_sync_happy_path(run_id: str, tmp_path: Path) -> None:
    """B01 직후 V01(verify)이 Buffer PENDING을 보고 Notion에 Buffer Post ID와 SCHEDULED를 쓴다."""
    s, _storage, cards, _publisher, flow, key = _booked(run_id, tmp_path)
    assert cards.card and cards.card["Publish Status"] == "READY_TO_SCHEDULE"
    assert resources.read(key) is None

    update = flow["V01"](s)
    assert update == {"publication": "PENDING", "next_check_at": DUE}
    assert cards.card["Buffer Post ID"] == "post"
    assert cards.card["Publish Status"] == "SCHEDULED"
    assert cards.writes[-2:] == [{"Buffer Post ID": "post"}, ("Publish Status", "SCHEDULED")]
    record = resources.read(key)
    assert record is not None and (record.status, record.external_id) == ("DONE", PAGE)

    finds_before, writes_before = cards.finds, len(cards.writes)
    assert flow["V01"](s) == update
    assert cards.finds == finds_before and len(cards.writes) == writes_before


def test_publication_scheduled_sync_already_scheduled(run_id: str, tmp_path: Path) -> None:
    """카드가 이미 알맞은 Buffer Post ID와 SCHEDULED 상태면 Notion 쓰기 없이 DONE 저널을 남긴다."""
    s, _storage, cards, _publisher, flow, key = _booked(run_id, tmp_path)
    assert cards.card
    cards.card["Buffer Post ID"] = "post"
    cards.card["Publish Status"] = "SCHEDULED"
    writes_before = len(cards.writes)

    update = flow["V01"](s)
    assert update == {"publication": "PENDING", "next_check_at": DUE}
    assert len(cards.writes) == writes_before
    record = resources.read(key)
    assert record is not None and (record.status, record.external_id) == ("DONE", PAGE)


def test_publication_scheduled_sync_existing_post_id_only_sets_status(
    run_id: str, tmp_path: Path
) -> None:
    """Buffer Post ID가 이미 일치하고 상태가 READY_TO_SCHEDULE이면 set_status만 호출한다."""
    s, _storage, cards, _publisher, flow, key = _booked(run_id, tmp_path)
    assert cards.card
    cards.card["Buffer Post ID"] = "post"
    writes_before = len(cards.writes)

    update = flow["V01"](s)
    assert update == {"publication": "PENDING", "next_check_at": DUE}
    assert cards.writes[writes_before:] == [("Publish Status", "SCHEDULED")]
    assert cards.card["Publish Status"] == "SCHEDULED"
    record = resources.read(key)
    assert record is not None and (record.status, record.external_id) == ("DONE", PAGE)


@pytest.mark.parametrize(
    "case",
    ["done-parent", "done-external", "done-hash", "unknown", "claim-done-external"],
)
def test_publication_scheduled_sync_journal_mismatch_and_unknown(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """DONE 불일치(fast-path 및 claim), UNKNOWN fast-path는 0회 쓰기로 ManualRequiredError."""
    s, _storage, cards, _publisher, flow, key = _booked(run_id, tmp_path)
    digest = sha256(json.dumps([PAGE, "post"]).encode("utf-8")).hexdigest()
    source_id = cards.source_id("Publications")
    parent = "other-source" if case == "done-parent" else source_id
    content_hash = "f" * 64 if case == "done-hash" else digest
    claim = resources.claim(
        "notion",
        "publication_scheduled",
        s["video_id"],
        s["video_version"],
        content_hash=content_hash,
        run_id=s["run_id"],
        parent_id=parent,
    )
    if case == "unknown":
        resources.unknown(claim)
    else:
        resources.mark_sent(claim)
        ext = "e" * 32 if case in ("done-external", "claim-done-external") else PAGE
        resources.done(claim, ext)

    if case == "claim-done-external":
        original_read = resources.read

        def skip_fast_path(read_key: str) -> resources.Record | None:
            if read_key == key:
                return None
            return original_read(read_key)

        monkeypatch.setattr(resources, "read", skip_fast_path)

    writes_before = len(cards.writes)
    with pytest.raises(ManualRequiredError):
        flow["V01"](s)
    assert len(cards.writes) == writes_before


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("Publish Status", "CANCELLED"),
        ("Publish Status", "FAILED"),
        ("Publish Status", "PUBLISHED"),
        ("Publish Status", "UNKNOWN"),
        ("Publish Status", ""),
        ("Publish Status", None),
        ("Buffer Post ID", "other-post"),
        ("Instagram URL", "https://instagram.com/p/123"),
        ("Published At", SENT.isoformat()),
        ("date:Published At:start", SENT.isoformat()),
        ("date:Published At:end", SENT.isoformat()),
        ("date:Scheduled At:start", "2099-12-25T02:00:00+00:00"),
    ],
)
def test_publication_scheduled_sync_refuses_invalid_card_states(
    run_id: str, tmp_path: Path, field: str, bad_value: Any
) -> None:
    """잘못된 카드 상태·게시 근거·ID·시각은 0회 쓰기로 거부하고 저널을 PENDING으로 남긴다."""
    s, _storage, cards, _publisher, flow, key = _booked(run_id, tmp_path)
    assert cards.card
    cards.card[field] = bad_value
    writes_before = len(cards.writes)

    with pytest.raises(ManualRequiredError):
        flow["V01"](s)
    assert len(cards.writes) == writes_before
    record = resources.read(key)
    assert record is not None and record.status == "PENDING" and not record.in_progress


@pytest.mark.parametrize(
    ("field", "value", "allowed"),
    [
        ("Content Hash", "changed", True),
        ("Drive File ID", "other", False),
    ],
)
def test_publication_scheduled_sync_ignores_storyboard_modifications(
    run_id: str, tmp_path: Path, field: str, value: str, allowed: bool
) -> None:
    """예약 후 콘티 해시 변경은 허용하되 Drive 파일 ID 변경은 0회 쓰기로 거부한다."""
    s, _storage, cards, _publisher, flow, key = _booked(run_id, tmp_path)
    cards.board[field] = value
    writes_before = len(cards.writes)

    if allowed:
        update = flow["V01"](s)
        assert update.get("publication") == "PENDING"
        assert cards.card and cards.card["Buffer Post ID"] == "post"
        assert cards.card["Publish Status"] == "SCHEDULED"
        record = resources.read(key)
        assert record is not None and (record.status, record.external_id) == ("DONE", PAGE)
    else:
        with pytest.raises(ManualRequiredError):
            flow["V01"](s)
        assert len(cards.writes) == writes_before
        record = resources.read(key)
        assert record is not None and record.status == "PENDING" and not record.in_progress


def _retryable(message: str, retry_after: int) -> RetryableError:
    error = RetryableError(message)
    error.retry_after = retry_after
    return error


@pytest.mark.parametrize("point", ["claim", "check", "set_publish_info", "set_status", "done"])
def test_publication_scheduled_sync_retryable_error_and_timing(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    """RetryableError 지점별(claim/check/write/done) 지연 시각과 저널 전이를 검증한다."""
    s, _storage, cards, _publisher, flow, key = _booked(run_id, tmp_path)
    digest = sha256(json.dumps([PAGE, "post"]).encode("utf-8")).hexdigest()
    source_id = cards.source_id("Publications")
    held: resources.Claim | None = None
    calls = 0

    if point == "claim":
        held = resources.claim(
            "notion",
            "publication_scheduled",
            s["video_id"],
            s["video_version"],
            content_hash=digest,
            run_id=s["run_id"],
            parent_id=source_id,
        )
    elif point == "check":
        orig_find = cards.find

        def flaky_find(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _retryable("temp find", 900)
            return orig_find(*args, **kwargs)

        monkeypatch.setattr(cards, "find", flaky_find)
    elif point == "set_publish_info":
        orig_info = cards.set_publish_info

        def flaky_info(*args: Any, **kwargs: Any) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _retryable("temp info", 900)
            orig_info(*args, **kwargs)

        monkeypatch.setattr(cards, "set_publish_info", flaky_info)
    elif point == "set_status":
        orig_status = cards.set_status

        def flaky_status(*args: Any, **kwargs: Any) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _retryable("temp status", 900)
            orig_status(*args, **kwargs)

        monkeypatch.setattr(cards, "set_status", flaky_status)
    elif point == "done":
        orig_done = resources.done

        def flaky_done(*args: Any, **kwargs: Any) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _retryable("temp done", 900)
            orig_done(*args, **kwargs)

        monkeypatch.setattr(resources, "done", flaky_done)

    before = datetime.now(UTC)
    update = flow["V01"](s)
    after = datetime.now(UTC)
    assert update.get("publication") == "PENDING"
    next_at = datetime.fromisoformat(update["next_check_at"])
    backoff_at = datetime.fromisoformat(update["scheduled_sync_after"])
    assert next_at < datetime.fromisoformat(DUE)
    expected_min_delay = 300 if point == "claim" else 900
    assert before + timedelta(seconds=expected_min_delay - 2) <= next_at
    assert next_at <= after + timedelta(seconds=expected_min_delay + 2)
    assert backoff_at == next_at

    record = resources.read(key)
    assert record is not None
    if point == "done":
        assert record.status == "SENT"
    else:
        assert record.status == "PENDING"

    if held is not None:
        resources.release(held)
    # 백오프 시각 전에는 Notion을 다시 부르지 않고 Buffer만 확인한다.
    finds_before_skip, writes_before_skip = cards.finds, len(cards.writes)
    skipped = flow["V01"]({**s, "scheduled_sync_after": update["scheduled_sync_after"]})
    assert skipped["publication"] == "PENDING"
    assert (cards.finds, len(cards.writes)) == (finds_before_skip, writes_before_skip)

    # 백오프 시각이 지난 뒤에는 Notion을 재시도하고 scheduled_sync_after를 비운다.
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    writes_after_first = len(cards.writes)
    update2 = flow["V01"]({**s, "scheduled_sync_after": past})
    assert update2 == {
        "publication": "PENDING",
        "next_check_at": DUE,
        "scheduled_sync_after": "",
    }
    assert cards.card and cards.card["Buffer Post ID"] == "post"
    assert cards.card["Publish Status"] == "SCHEDULED"
    done_record = resources.read(key)
    assert done_record is not None and done_record.status == "DONE"
    if point == "done":
        assert len(cards.writes) == writes_after_first


def test_publication_scheduled_sync_does_not_delay_past_publish_at(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """게시 시각이 지났거나 더 빠르면 Buffer 확인 시각은 유지하고 Notion 백오프만 분리한다."""
    s, storage, cards, publisher, _flow, _key = _booked(run_id, tmp_path)
    pub_nodes = build_publication_nodes(
        storage=storage,
        records=cast(RecordStore, cards),
        publisher=publisher,
        can_share=lambda _s: True,
    )
    monkeypatch.setattr(
        cards,
        "set_status",
        lambda *args, **kwargs: (_ for _ in ()).throw(_retryable("temp", 900)),
    )
    before = datetime.now(UTC)
    soon = (before + timedelta(seconds=45)).isoformat()
    deferred = pub_nodes._sync_scheduled_card(s, {"publication": "PENDING", "next_check_at": soon})
    after = datetime.now(UTC)
    assert deferred["publication"] == "PENDING"
    assert deferred["next_check_at"] == soon
    backoff_at = datetime.fromisoformat(deferred["scheduled_sync_after"])
    assert before + timedelta(seconds=898) <= backoff_at <= after + timedelta(seconds=902)


def test_publication_scheduled_sync_respects_notion_backoff_after_publish_at(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """게시 시각이 지난 뒤에도 긴 Retry-After 동안 Notion 호출 없이 Buffer만 1분 간격으로 본다."""
    s, _storage, cards, publisher, flow, key = _booked(run_id, tmp_path)
    past_due = (datetime.now(UTC) - timedelta(minutes=5)).replace(microsecond=0).isoformat()
    review = videos.reviews(run_id)[-1]
    assert review.request is not None
    reviewed_at = review.reviewed_at + timedelta(minutes=1)
    updated_req = review.request.model_copy(update={"publish_at": past_due})
    videos.add_review(
        videos.Review(run_id, 2, run_id, 1, "approve", run_id, reviewed_at, request=updated_req)
    )
    s["publish_at"] = past_due
    s["reviewed_at"] = reviewed_at.isoformat()
    s["approval_digest"] = approval_digest(s)
    assert cards.card is not None
    cards.card["date:Scheduled At:start"] = past_due
    # 새 승인 해시로 예약 원장을 다시 준비한다.
    booking_key = resources.operation_key(
        "buffer", "publication", f"{run_id}:{s['approval_digest']}", 1
    )
    claim = resources.claim(
        "buffer",
        "publication",
        f"{run_id}:{s['approval_digest']}",
        1,
        content_hash=s["approval_digest"],
        run_id=run_id,
    )
    resources.done(resources.mark_sent(claim).claim, "post")
    with connect() as conn:
        conn.execute(
            "update publications set approval_digest = %s, review_round = 2 where run_id = %s",
            (s["approval_digest"], run_id),
        )
    assert resources.read(booking_key) is not None

    monkeypatch.setattr(
        cards,
        "set_status",
        lambda *args, **kwargs: (_ for _ in ()).throw(_retryable("rate limited", 900)),
    )
    before = datetime.now(UTC)
    first = flow["V01"](s)
    after = datetime.now(UTC)
    next_at = datetime.fromisoformat(first["next_check_at"])
    backoff_at = datetime.fromisoformat(first["scheduled_sync_after"])
    assert before + timedelta(seconds=55) <= next_at <= after + timedelta(seconds=65)
    assert before + timedelta(seconds=898) <= backoff_at <= after + timedelta(seconds=902)

    s.update(first)
    finds_before, writes_before, lookups_before = (
        cards.finds,
        len(cards.writes),
        len(publisher.lookups),
    )
    monkeypatch.setattr(cards, "source_id", lambda _db: pytest.fail("백오프 중 Notion 호출"))
    skipped = flow["V01"](s)
    assert len(publisher.lookups) == lookups_before + 1
    assert (cards.finds, len(cards.writes)) == (finds_before, writes_before)
    assert "scheduled_sync_after" not in skipped
    assert datetime.fromisoformat(skipped["next_check_at"]) < backoff_at
    record = resources.read(key)
    assert record is not None and record.status == "PENDING"


def test_publication_scheduled_sync_pg_graph_retry_completes_cleanly(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PG 그래프(runs.start/answer/proceed)에서 RetryableError 후 SCHEDULED 유지 및 재시도 완료."""
    from test_graph import Run

    from adapters.approved_video import ApprovedVideos
    from reelforge import runs

    install_transport(monkeypatch)
    path = tmp_path / "approved.mp4"
    path.write_bytes(CONTENT)
    cards, publisher = Cards(run_id), Publisher()
    effects: list[str] = []
    fail_once = True
    orig_set_status = cards.set_status

    def flaky_set_status(*args: Any, **kwargs: Any) -> None:
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise _retryable("transient notion status error", 600)
        orig_set_status(*args, **kwargs)

    monkeypatch.setattr(cards, "set_status", flaky_set_status)

    class Notifier:
        def send(self, text: str) -> None:
            effects.append(text)

    def build(saver: Any) -> Any:
        flow = build_publication_nodes(
            storage=ApprovedVideos(root_folder_id="root"),
            records=cast(RecordStore, cards),
            publisher=publisher,
            can_share=lambda _s: True,
        )
        assessed = {
            run_id + "@1": selected_result(run_id),
            "b@1": {**selected_result("b"), "score": 59},
            "c@1": {**selected_result("c"), "score": 58},
        }
        return Run(
            saver=saver,
            P04=lambda _s: {"phase": "GENERAL", "expected": list(assessed)},
            E01=lambda _s: {"results": assessed},
            M03=lambda _s: {
                "video_id": run_id,
                "video_version": 1,
                "preview_ref": str(path),
                "preview_sha256": HASH,
                "qc": True,
                "caption": "문구",
                "channel_id": "channel",
                "publish_at": DUE,
            },
            **flow.as_graph_nodes(),
        ).app

    first: Input = {
        "run_id": run_id,
        "dedup_key": run_id,
        "config_rev": "1",
        "topic_id": "topic",
        "source_refs": ["source"],
    }
    notifier = Notifier()
    waiting = runs.start(first, build, notifier)
    reply = {
        "request_id": waiting.interrupts[0].value["request_id"],
        "decision": "approve",
        "reviewer_id": run_id,
        "role": "USER",
    }
    pending = runs.answer(run_id, reply, build, notifier)
    assert run_status(pending) == "SCHEDULED"
    assert pending.interrupts[0].value["stage"] == "V01"
    assert datetime.fromisoformat(pending.interrupts[0].value["next_check_at"]) < (
        datetime.fromisoformat(DUE)
    )
    key = resources.operation_key("notion", "publication_scheduled", run_id, 1)
    mid_record = resources.read(key)
    assert mid_record is not None and mid_record.status == "PENDING"
    assert pending.values.get("scheduled_sync_after")

    # 백오프가 남아 있는 동안에는 Notion을 다시 호출하지 않고 SCHEDULED를 유지한다.
    finds_before = cards.finds
    still_waiting = runs.proceed(run_id, build, notifier)
    assert run_status(still_waiting) == "SCHEDULED"
    assert cards.finds == finds_before
    assert cards.card and cards.card["Publish Status"] == "READY_TO_SCHEDULE"

    # 백오프가 지난 뒤 재개하면 Notion에 반영하고 scheduled_sync_after를 비운다.
    from adapters.checkpoint import open_run

    with open_run(run_id) as saver:
        build(saver).update_state(
            {"configurable": {"thread_id": run_id}},
            {"scheduled_sync_after": (datetime.now(UTC) - timedelta(seconds=1)).isoformat()},
            as_node="LATER",
        )
    pending2 = runs.proceed(run_id, build, notifier)
    assert run_status(pending2) == "SCHEDULED"
    assert pending2.interrupts[0].value == {"stage": "V01", "next_check_at": DUE}
    assert pending2.values.get("scheduled_sync_after") == ""
    assert cards.card and cards.card["Buffer Post ID"] == "post"
    assert cards.card["Publish Status"] == "SCHEDULED"
    done_record = resources.read(key)
    assert done_record is not None and done_record.status == "DONE"

    publisher.post = PostResult("PUBLISHED", REEL, SENT)
    finished = runs.proceed(run_id, build, notifier)
    assert finished.values["publication"] == "PUBLISHED" and not finished.next
    assert cards.card["Publish Status"] == "PUBLISHED"


@pytest.mark.parametrize("matches", [True, False])
def test_publication_scheduled_sync_crash_recovery_sent(
    run_id: str, tmp_path: Path, matches: bool
) -> None:
    """크래시 복구: SENT 저널에서 매칭 카드는 0회 쓰기로 DONE, 불일치는 0회 쓰기로 UNKNOWN."""
    s, _storage, cards, _publisher, flow, key = _booked(run_id, tmp_path)
    digest = sha256(json.dumps([PAGE, "post"]).encode("utf-8")).hexdigest()
    claim = resources.claim(
        "notion",
        "publication_scheduled",
        s["video_id"],
        s["video_version"],
        content_hash=digest,
        run_id=s["run_id"],
        parent_id=cards.source_id("Publications"),
    )
    resources.mark_sent(claim)
    with connect() as conn:
        conn.execute(
            "update external_resources set claim_expires_at = clock_timestamp()"
            " - interval '1 minute' where operation_key = %s",
            (key,),
        )

    assert cards.card
    if matches:
        cards.card["Buffer Post ID"] = "post"
        cards.card["Publish Status"] = "SCHEDULED"
    writes_before = len(cards.writes)

    if matches:
        update = flow["V01"](s)
        assert update.get("publication") == "PENDING"
        assert len(cards.writes) == writes_before
        record = resources.read(key)
        assert record is not None and (record.status, record.external_id) == ("DONE", PAGE)
    else:
        with pytest.raises(ManualRequiredError):
            flow["V01"](s)
        assert len(cards.writes) == writes_before
        record = resources.read(key)
        assert record is not None and record.status == "UNKNOWN"


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [(FatalError("boom"), "PENDING"), (ManualRequiredError("manual"), "UNKNOWN")],
)
def test_publication_scheduled_sync_post_mark_sent_errors(
    run_id: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
    expected_status: str,
) -> None:
    """mark_sent 이후 FatalError는 rejected(PENDING), ManualRequiredError는 unknown(UNKNOWN)."""
    s, _storage, cards, _publisher, flow, key = _booked(run_id, tmp_path)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(cards, "set_status", fail)
    with pytest.raises(type(error)):
        flow["V01"](s)
    record = resources.read(key)
    assert record is not None and record.status == expected_status


def test_publication_scheduled_sync_elapsed_published_skips(run_id: str, tmp_path: Path) -> None:
    """publish_at 경과 후 Buffer가 PUBLISHED를 반환하면 SCHEDULED 동기화 없이 F01로 진행한다."""
    s, _storage, cards, publisher, flow, key = _booked(run_id, tmp_path)
    publisher.post = PostResult("PUBLISHED", REEL, SENT)
    writes_before = len(cards.writes)

    update = flow["V01"](s)
    assert update.get("publication") == "PUBLISHED"
    assert resources.read(key) is None
    assert len(cards.writes) == writes_before


@pytest.mark.parametrize(
    ("stage", "column", "value"),
    [
        ("write1", "Drive File ID", "other-drive-file"),
        ("write1", "Storyboard", json.dumps(["c" * 32])),
        ("write1", "date:Scheduled At:start", "2099-12-25T01:00:00+00:00"),
        ("write1", "Publish Status", "CANCELLED"),
        ("write2", "Publish Status", "CANCELLED"),
        ("write2", "Buffer Post ID", "other-post"),
        ("write2", "Drive File ID", "other-drive-file"),
        ("write2", "Instagram URL", REEL),
        ("write2", "date:Scheduled At:start", "2099-12-25T01:00:00+00:00"),
    ],
)
def test_publication_scheduled_sync_real_notion_guard_blocks_stale_write(
    run_id: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    column: str,
    value: Any,
) -> None:
    """실제 NotionRecords 최종 조회에서 카드가 달라지면 해당 갱신 요청을 보내지 않는다."""
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from fastmcp import Client

    from adapters import notion

    s = approved(run_id, tmp_path)
    storage, publisher = Storage(), Publisher()
    source = "notion_publications_data_source_id"
    board = storyboard_row(run_id)
    board["Drive File ID"] = BOARD_FILE.replace("_", r"\_")
    card: dict[str, Any] | None = None
    updates: list[dict[str, Any]] = []
    mutate_on_fetch = False
    for name in notion.DATA_SOURCES:
        monkeypatch.setenv(name, name.lower())

    @asynccontextmanager
    async def connection() -> AsyncIterator[Client[Any]]:
        yield cast(Client[Any], object())

    async def notion_call(client: Any, tool: str, arguments: dict[str, Any], **kw: Any) -> Any:
        nonlocal card, mutate_on_fetch
        if tool == "notion-query-data-sources":
            query = arguments["data"]
            is_board = query["data_source_url"] == "collection://" + BOARD_SOURCE
            row = board if is_board else card
            expected = {f["property"]: f["value"]["value"] for f in query["filter"]["filters"]}
            matched = row is not None and all(row.get(k) == v for k, v in expected.items())
            return {"results": [row] if matched else [], "has_more": False}
        if tool == "notion-fetch":
            is_board = arguments["id"].endswith(BOARD)
            row = board if is_board else card
            assert row is not None
            if not is_board and mutate_on_fetch:
                mutate_on_fetch = False
                row[column] = value
            owner = BOARD_SOURCE if is_board else source
            return {
                "metadata": {"type": "page"},
                "url": row["url"],
                "text": (
                    f'<page url="{row["url"]}"><ancestor-path>'
                    f'<parent-data-source url="collection://{owner}"></parent-data-source>'
                    "</ancestor-path><properties>" + json.dumps(row) + "</properties></page>"
                ),
            }
        if tool == "notion-create-pages":
            card = dict(arguments["pages"][0]["properties"])
            card["Storyboard"] = json.dumps(["https://www.notion.so/Chosen-storyboard-" + BOARD])
            card["Previous Version"] = "[]"
            card["url"] = "https://www.notion.so/" + PAGE
            return {"pages": [{"id": PAGE}]}
        if tool == "notion-update-page":
            assert card is not None
            updates.append(dict(arguments["properties"]))
            card.update(arguments["properties"])
            return {}
        pytest.fail("unexpected Notion tool " + tool)

    monkeypatch.setattr(notion, "connect", connection)
    monkeypatch.setattr(notion, "call", notion_call)
    records = notion.NotionRecords()
    orig_set_publish_info = records.set_publish_info
    orig_set_status = records.set_status

    def hooked_publish_info(*args: Any, **kwargs: Any) -> None:
        nonlocal mutate_on_fetch
        if stage == "write1":
            mutate_on_fetch = True
        orig_set_publish_info(*args, **kwargs)

    def hooked_set_status(*args: Any, **kwargs: Any) -> None:
        nonlocal mutate_on_fetch
        if stage == "write2":
            mutate_on_fetch = True
        orig_set_status(*args, **kwargs)

    flow = build_publication_nodes(
        storage=storage,
        records=cast(RecordStore, records),
        publisher=publisher,
        can_share=lambda _s: True,
    ).as_graph_nodes()
    s["drive_file_id"] = flow["S01"](s)["drive_file_id"]
    s["notion_id"] = flow["S02"](s)["notion_id"]
    booked = flow["B01"](s)
    s["buffer_post_id"] = booked["buffer_post_id"]
    s["publication"] = booked["publication"]
    assert card is not None
    # S02가 최초 예약 시각을 한 번 갱신한 이후의 쓰기만 센다.
    updates.clear()
    monkeypatch.setattr(records, "set_publish_info", hooked_publish_info)
    monkeypatch.setattr(records, "set_status", hooked_set_status)

    with pytest.raises(ManualRequiredError):
        flow["V01"](s)

    key = resources.operation_key("notion", "publication_scheduled", s["video_id"], 1)
    record = resources.read(key)
    assert record is not None
    if stage == "write1":
        assert updates == []
        assert record.status == "PENDING"
    else:
        assert updates == [{"Buffer Post ID": "post"}]
        assert record.status == "UNKNOWN"


def test_publication_cancelled_sync_pg_graph_end_to_end(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PG 그래프에서 V01(CANCELLED)이 Notion 반영 후 X01 -> END(MANUAL_REQUIRED)로 끝난다."""
    from test_graph import Run

    from adapters.approved_video import ApprovedVideos
    from reelforge import runs, topic_discovery
    from reelforge.recovery_nodes import RecoverPublicationNode

    install_transport(monkeypatch)
    path = tmp_path / "approved.mp4"
    path.write_bytes(CONTENT)
    cards, publisher = Cards(run_id), Publisher()
    effects: list[str] = []

    class Notifier:
        def send(self, text: str) -> None:
            effects.append(text)

    def build(saver: Any) -> Any:
        flow = build_publication_nodes(
            storage=ApprovedVideos(root_folder_id="root"),
            records=cast(RecordStore, cards),
            publisher=publisher,
            can_share=lambda _s: True,
        )
        assessed = {
            run_id + "@1": selected_result(run_id),
            "b@1": {**selected_result("b"), "score": 59},
            "c@1": {**selected_result("c"), "score": 58},
        }
        return Run(
            saver=saver,
            P04=lambda _s: {"phase": "GENERAL", "expected": list(assessed)},
            E01=lambda _s: {"results": assessed},
            M03=lambda _s: {
                "video_id": run_id,
                "video_version": 1,
                "preview_ref": str(path),
                "preview_sha256": HASH,
                "qc": True,
                "caption": "문구",
                "channel_id": "channel",
                "publish_at": DUE,
            },
            **flow.as_graph_nodes(),
            X01=RecoverPublicationNode(publisher.result, tmp_path, lambda _t: True),
        ).app

    first: Input = {
        "run_id": run_id,
        "dedup_key": run_id,
        "config_rev": "1",
        "topic_id": "topic",
        "source_refs": ["source"],
    }
    notifier = Notifier()
    waiting = runs.start(first, build, notifier)
    reply = {
        "request_id": waiting.interrupts[0].value["request_id"],
        "decision": "approve",
        "reviewer_id": run_id,
        "role": "USER",
    }
    scheduled = runs.answer(run_id, reply, build, notifier)
    assert run_status(scheduled) == "SCHEDULED"
    assert cards.card and cards.card["Publish Status"] == "SCHEDULED"
    # 운영자가 Notion Scheduled At을 바꿔도 CANCELLED 동기화는 실패하지 않는다
    edited_time = "2099-12-26T03:00:00+00:00"
    cards.card["date:Scheduled At:start"] = edited_time

    publisher.post = PostResult("CANCELLED", None)
    stopped = runs.proceed(run_id, build, notifier)
    assert run_status(stopped) == "MANUAL_REQUIRED"
    assert not stopped.next and not stopped.interrupts
    assert stopped.values["publication"] == "CANCELLED"
    assert stopped.values["cleanup_verified"] is False
    assert "MANUAL_REQUIRED" not in topic_discovery.TERMINAL_STATUSES

    assert cards.card["Publish Status"] == "CANCELLED"
    assert cards.card["Buffer Post ID"] == "post"
    assert cards.card["date:Scheduled At:start"] == edited_time
    assert cards.card["Storage Status"] == "PENDING"
    saved = videos.publication(run_id)
    assert saved and (saved.status, saved.buffer_post_id) == ("CANCELLED", "post")
    cancel_key = resources.operation_key("notion", "publication_cancelled", run_id, 1)
    cancel_record = resources.read(cancel_key)
    assert cancel_record is not None and (cancel_record.status, cancel_record.external_id) == (
        "DONE",
        PAGE,
    )
    assert any("게시가 취소됐어요" in text for text in effects)


def test_publication_cancelled_sync_retryable_error_keeps_run_at_v01(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Notion CANCELLED 동기화 중 RetryableError면 V01에 멈춰 재시도한다."""
    from test_graph import Run

    from adapters import run_records
    from adapters.approved_video import ApprovedVideos
    from reelforge import runs
    from reelforge.recovery_nodes import RecoverPublicationNode

    install_transport(monkeypatch)
    path = tmp_path / "approved.mp4"
    path.write_bytes(CONTENT)
    cards, publisher = Cards(run_id), Publisher()
    effects: list[str] = []
    fail_cancel = True
    orig_set_status = cards.set_status

    def flaky_set_status(
        database: Any,
        key: Any,
        column: str,
        value: str,
        *,
        page_id: str,
        before_write: PublicationWriteGuard | None = None,
    ) -> None:
        nonlocal fail_cancel
        if value == "CANCELLED" and fail_cancel:
            fail_cancel = False
            raise _retryable("transient cancel sync error", 600)
        orig_set_status(database, key, column, value, page_id=page_id, before_write=before_write)

    monkeypatch.setattr(cards, "set_status", flaky_set_status)

    class Notifier:
        def send(self, text: str) -> None:
            effects.append(text)

    def build(saver: Any) -> Any:
        flow = build_publication_nodes(
            storage=ApprovedVideos(root_folder_id="root"),
            records=cast(RecordStore, cards),
            publisher=publisher,
            can_share=lambda _s: True,
        )
        assessed = {
            run_id + "@1": selected_result(run_id),
            "b@1": {**selected_result("b"), "score": 59},
            "c@1": {**selected_result("c"), "score": 58},
        }
        return Run(
            saver=saver,
            P04=lambda _s: {"phase": "GENERAL", "expected": list(assessed)},
            E01=lambda _s: {"results": assessed},
            M03=lambda _s: {
                "video_id": run_id,
                "video_version": 1,
                "preview_ref": str(path),
                "preview_sha256": HASH,
                "qc": True,
                "caption": "문구",
                "channel_id": "channel",
                "publish_at": DUE,
            },
            **flow.as_graph_nodes(),
            X01=RecoverPublicationNode(publisher.result, tmp_path, lambda _t: True),
        ).app

    first: Input = {
        "run_id": run_id,
        "dedup_key": run_id,
        "config_rev": "1",
        "topic_id": "topic",
        "source_refs": ["source"],
    }
    notifier = Notifier()
    waiting = runs.start(first, build, notifier)
    reply = {
        "request_id": waiting.interrupts[0].value["request_id"],
        "decision": "approve",
        "reviewer_id": run_id,
        "role": "USER",
    }
    runs.answer(run_id, reply, build, notifier)

    publisher.post = PostResult("CANCELLED", None)
    with pytest.raises(RetryableError, match="transient cancel sync error"):
        runs.proceed(run_id, build, notifier)
    rec = run_records.get_run(run_id)
    assert rec is not None and rec.status == "FAILED"
    cancel_key = resources.operation_key("notion", "publication_cancelled", run_id, 1)
    mid_record = resources.read(cancel_key)
    assert mid_record is not None and mid_record.status == "PENDING"
    assert cards.card and cards.card["Publish Status"] == "SCHEDULED"

    done = runs.proceed(run_id, build, notifier)
    assert run_status(done) == "MANUAL_REQUIRED"
    assert done.values["publication"] == "CANCELLED"
    assert cards.card["Publish Status"] == "CANCELLED"
    done_record = resources.read(cancel_key)
    assert done_record is not None and done_record.status == "DONE"


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("Publish Status", "PUBLISHED"),
        ("Publish Status", "FAILED"),
        ("Publish Status", "UNKNOWN"),
        ("Publish Status", ""),
        ("Publish Status", None),
        ("Buffer Post ID", "other-post"),
        ("Instagram URL", "https://instagram.com/p/123"),
        ("Published At", SENT.isoformat()),
    ],
)
def test_publication_cancelled_sync_refuses_invalid_card_states(
    run_id: str, tmp_path: Path, field: str, bad_value: Any
) -> None:
    """CANCELLED 동기화는 PUBLISHED/충돌 Buffer Post ID/게시 근거를 0회 쓰기로 거부한다."""
    s, _storage, cards, publisher, flow, _sched_key = _booked(run_id, tmp_path)
    publisher.post = PostResult("CANCELLED", None)
    assert cards.card
    cards.card[field] = bad_value
    writes_before = len(cards.writes)

    with pytest.raises(ManualRequiredError):
        flow["V01"](s)
    assert len(cards.writes) == writes_before
    cancel_key = resources.operation_key(
        "notion", "publication_cancelled", s["video_id"], s["video_version"]
    )
    record = resources.read(cancel_key)
    assert record is not None and record.status == "PENDING" and not record.in_progress


@pytest.mark.parametrize("matches", [True, False])
def test_publication_cancelled_sync_crash_recovery_sent(
    run_id: str, tmp_path: Path, matches: bool
) -> None:
    """CANCELLED 동기화 크래시 복구: SENT 저널에서 매칭 카드는 0회 쓰기로 DONE, 불일치는 UNKNOWN."""
    s, _storage, cards, publisher, flow, _sched_key = _booked(run_id, tmp_path)
    publisher.post = PostResult("CANCELLED", None)
    cancel_key = resources.operation_key(
        "notion", "publication_cancelled", s["video_id"], s["video_version"]
    )
    digest = sha256(json.dumps([PAGE, "post", "CANCELLED"]).encode("utf-8")).hexdigest()
    claim = resources.claim(
        "notion",
        "publication_cancelled",
        s["video_id"],
        s["video_version"],
        content_hash=digest,
        run_id=s["run_id"],
        parent_id=cards.source_id("Publications"),
    )
    resources.mark_sent(claim)
    with connect() as conn:
        conn.execute(
            "update external_resources set claim_expires_at = clock_timestamp()"
            " - interval '1 minute' where operation_key = %s",
            (cancel_key,),
        )

    assert cards.card
    if matches:
        cards.card["Buffer Post ID"] = "post"
        cards.card["Publish Status"] = "CANCELLED"
        cards.card["date:Scheduled At:start"] = "2099-12-26T04:00:00+00:00"
    else:
        cards.card["Buffer Post ID"] = "post"
        cards.card["Publish Status"] = "SCHEDULED"
    writes_before = len(cards.writes)

    if matches:
        assert flow["V01"](s) == {"publication": "CANCELLED"}
        assert len(cards.writes) == writes_before
        record = resources.read(cancel_key)
        assert record is not None and (record.status, record.external_id) == ("DONE", PAGE)
    else:
        with pytest.raises(ManualRequiredError):
            flow["V01"](s)
        assert len(cards.writes) == writes_before
        record = resources.read(cancel_key)
        assert record is not None and record.status == "UNKNOWN"


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("Publish Status", "PUBLISHED"),
        ("Buffer Post ID", "other-post"),
        ("Drive File ID", "other-drive-file"),
        ("Instagram URL", REEL),
    ],
)
def test_publication_cancelled_sync_real_notion_guard_blocks_stale_write2(
    run_id: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    column: str,
    value: Any,
) -> None:
    """CANCELLED 동기화에서 write1 이후 write2 최종 조회 행이 달라지면 상태 쓰기를 막는다."""
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from fastmcp import Client

    from adapters import notion

    s = approved(run_id, tmp_path)
    storage, publisher = Storage(), Publisher()
    source = "notion_publications_data_source_id"
    board = storyboard_row(run_id)
    board["Drive File ID"] = BOARD_FILE.replace("_", r"\_")
    card: dict[str, Any] | None = None
    updates: list[dict[str, Any]] = []
    mutate_on_fetch = False
    for name in notion.DATA_SOURCES:
        monkeypatch.setenv(name, name.lower())

    @asynccontextmanager
    async def connection() -> AsyncIterator[Client[Any]]:
        yield cast(Client[Any], object())

    async def notion_call(client: Any, tool: str, arguments: dict[str, Any], **kw: Any) -> Any:
        nonlocal card, mutate_on_fetch
        if tool == "notion-query-data-sources":
            query = arguments["data"]
            is_board = query["data_source_url"] == "collection://" + BOARD_SOURCE
            row = board if is_board else card
            expected = {f["property"]: f["value"]["value"] for f in query["filter"]["filters"]}
            matched = row is not None and all(row.get(k) == v for k, v in expected.items())
            return {"results": [row] if matched else [], "has_more": False}
        if tool == "notion-fetch":
            is_board = arguments["id"].endswith(BOARD)
            row = board if is_board else card
            assert row is not None
            if not is_board and mutate_on_fetch:
                mutate_on_fetch = False
                row[column] = value
            owner = BOARD_SOURCE if is_board else source
            return {
                "metadata": {"type": "page"},
                "url": row["url"],
                "text": (
                    f'<page url="{row["url"]}"><ancestor-path>'
                    f'<parent-data-source url="collection://{owner}"></parent-data-source>'
                    "</ancestor-path><properties>" + json.dumps(row) + "</properties></page>"
                ),
            }
        if tool == "notion-create-pages":
            card = dict(arguments["pages"][0]["properties"])
            card["Storyboard"] = json.dumps(["https://www.notion.so/Chosen-storyboard-" + BOARD])
            card["Previous Version"] = "[]"
            card["url"] = "https://www.notion.so/" + PAGE
            return {"pages": [{"id": PAGE}]}
        if tool == "notion-update-page":
            assert card is not None
            updates.append(dict(arguments["properties"]))
            card.update(arguments["properties"])
            return {}
        pytest.fail("unexpected Notion tool " + tool)

    monkeypatch.setattr(notion, "connect", connection)
    monkeypatch.setattr(notion, "call", notion_call)
    records = notion.NotionRecords()
    orig_set_status = records.set_status

    def hooked_set_status(*args: Any, **kwargs: Any) -> None:
        nonlocal mutate_on_fetch
        mutate_on_fetch = True
        orig_set_status(*args, **kwargs)

    flow = build_publication_nodes(
        storage=storage,
        records=cast(RecordStore, records),
        publisher=publisher,
        can_share=lambda _s: True,
    ).as_graph_nodes()
    s["drive_file_id"] = flow["S01"](s)["drive_file_id"]
    s["notion_id"] = flow["S02"](s)["notion_id"]
    booked = flow["B01"](s)
    s["buffer_post_id"] = booked["buffer_post_id"]
    s["publication"] = booked["publication"]
    assert card is not None
    updates.clear()
    publisher.post = PostResult("CANCELLED", None)
    monkeypatch.setattr(records, "set_status", hooked_set_status)

    with pytest.raises(ManualRequiredError):
        flow["V01"](s)

    cancel_key = resources.operation_key("notion", "publication_cancelled", s["video_id"], 1)
    record = resources.read(cancel_key)
    assert record is not None and record.status == "UNKNOWN"
    assert updates == [{"Buffer Post ID": "post"}]


def test_publication_graph_confirm_to_booking_restores_the_storage_status(
    run_id: str, tmp_path: Path
) -> None:
    from test_graph import Run

    from reelforge import runs
    from reelforge.recovery_nodes import RecoverPublicationNode

    path = tmp_path / "approved.mp4"
    path.write_bytes(CONTENT)
    storage, cards, publisher = Storage(), Cards(run_id), Publisher()
    write_time = cards.set_publish_info
    lost = [True]

    def lose_first_reply(*args: Any, **kwargs: Any) -> None:
        write_time(*args, **kwargs)
        if lost.pop() if lost else False:
            raise ManualRequiredError("synthetic lost schedule reply")

    cards.set_publish_info = lose_first_reply  # type: ignore[method-assign]

    class Notifier:
        def send(self, text: str) -> None:
            pass

    def build(saver: Any) -> Any:
        flow = build_publication_nodes(
            storage=storage,
            records=cast(RecordStore, cards),
            publisher=publisher,
            can_share=lambda _s: True,
        )
        assessed = {
            run_id + "@1": selected_result(run_id),
            "b@1": {**selected_result("b"), "score": 59},
            "c@1": {**selected_result("c"), "score": 58},
        }
        return Run(
            saver=saver,
            P04=lambda _s: {"phase": "GENERAL", "expected": list(assessed)},
            E01=lambda _s: {"results": assessed},
            M03=lambda _s: {
                "video_id": run_id,
                "video_version": 1,
                "preview_ref": str(path),
                "preview_sha256": HASH,
                "qc": True,
                "caption": "문구",
                "channel_id": "channel",
                "publish_at": DUE,
            },
            **flow.as_graph_nodes(),
            X01=RecoverPublicationNode(publisher.result, tmp_path, lambda _t: True),
        ).app

    first: Input = {
        "run_id": run_id,
        "dedup_key": run_id,
        "config_rev": "1",
        "topic_id": "topic",
        "source_refs": ["source"],
    }
    notifier = Notifier()

    def answer(decision: str, **extra: str) -> Any:
        reply = {
            "request_id": waiting.interrupts[0].value["request_id"],
            "decision": decision,
            "reviewer_id": run_id,
            "role": "ADMIN",
            "feedback": "Drive와 Notion을 확인함",
            **extra,
        }
        return runs.answer(run_id, reply, build, notifier)

    waiting = runs.start(first, build, notifier)
    waiting = answer("approve")
    assert waiting.interrupts[0].value["node"] == "S02" and cards.card
    storage.content = b"changed in Drive"
    waiting = answer("not_done")
    assert waiting.interrupts[0].value["node"] == "S02"
    assert cards.card["Storage Status"] == "UNKNOWN"
    storage.content = CONTENT
    answer("done", notion_id=PAGE)

    assert publisher.schedule_calls == 1
    assert cards.card["Storage Status"] == "PENDING"
