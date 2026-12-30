"""예약 취소와 시각 변경. 실제 DB와 그래프를 쓰고 Buffer와 Notion만 가짜다."""

import json
import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import StateSnapshot
from test_graph import Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다
from test_publication_flow import (  # type: ignore[import-not-found]
    Cards,
    _registered_storyboard,
    install_transport,
)
from test_publication_nodes import (  # type: ignore[import-not-found]
    CONTENT,
    DUE,
    HASH,
    Publisher,
    run_id,
    selected_result,
)

from adapters import bookings, notion, progress, resources, users, videos
from adapters.approved_video import ApprovedVideos
from adapters.bookings import BookingCards, BufferBookings, Post
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from ports.publisher import PostResult
from ports.records import RecordStore
from reelforge import auth, publication_schedule, runs
from reelforge.booking_api import booking_router
from reelforge.graph import run_status
from reelforge.publication_flow import build_publication_nodes
from reelforge.publication_schedule import PublicationCheckRunner
from reelforge.recovery_nodes import RecoverPublicationNode
from reelforge.state import Input

__all__ = ["_registered_storyboard", "run_id"]

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
LATER = datetime(2099, 12, 27, 9, 30, tzinfo=UTC)


class Buffer(Publisher):  # type: ignore[misc]
    """예약 하나를 들고 있는 Buffer. 지우면 조회를 거절한다."""

    def __init__(self) -> None:
        super().__init__()
        self.saved: Post | None = Post("scheduled", datetime.fromisoformat(DUE), ("문구", ("v",)))
        self.lost = False  # 지우거나 옮겼지만 확인하지 못한 채 끊긴다
        self.deletes = 0
        self.stuck = False  # 시각을 바꿔 달라는 요청이 듣지 않는다
        self.published = False
        self.on_move: Callable[[], None] = lambda: None

    def result(self, post_id: str) -> PostResult:
        if self.saved is None:
            raise FatalError("get_post 요청이 거절됐습니다.")
        if self.published:
            return PostResult("PUBLISHED", "https://www.instagram.com/reel/abc/")
        return PostResult("SCHEDULED", None, due_at=self.saved.due_at)

    def read(self, post_id: str) -> Post | None:
        return self.saved

    def delete(self, post_id: str) -> bool:
        self.deletes += 1
        self.saved = None
        if self.lost:
            raise RetryableError("끊겼다")
        return True

    def move(self, post_id: str, due: datetime) -> Post | None:
        assert self.saved
        self.on_move()
        if not self.stuck:
            self.saved = Post("scheduled", due, self.saved.content)
        if self.lost:
            raise RetryableError("끊겼다")
        return self.saved


class CardStore(Cards):  # type: ignore[misc]
    """그래프와 BookingCards가 함께 쓰는 노션 카드. broken이 있으면 취소 상태를 적지 못한다."""

    broken: ReelforgeError | None = None

    def set_status(self, *args: Any, **kwargs: Any) -> None:
        if self.broken:
            raise self.broken
        super().set_status(*args, **kwargs)


def _notion(cards: CardStore, refuse: list[str]) -> FastMCP[Any]:
    """카드 하나를 든 Notion. refuse에 적은 동기화 상태는 쓰기를 거절한다."""
    server: FastMCP[Any] = FastMCP("notion")

    @server.tool(name="notion-query-data-sources")
    def query(data: dict[str, Any]) -> dict[str, Any]:
        return {"results": [cards.card], "has_more": False}

    @server.tool(name="notion-fetch")
    def fetch(id: str) -> dict[str, Any]:
        assert cards.card
        url = cards.card["url"]
        head = f'<page url="{url}"><ancestor-path><parent-data-source url="collection://cards">'
        body = f"</ancestor-path><properties>{json.dumps(cards.card)}</properties></page>"
        return {"metadata": {"type": "page"}, "url": url, "text": head + body}

    @server.tool(name="notion-update-page")
    def update(page_id: str, command: str, properties: dict[str, Any]) -> dict[str, Any]:
        assert cards.card and command == "update_properties"
        if properties["Sync Status"] in refuse:
            raise ToolError('{"code":"rate_limited"}')
        cards.card.update(properties)
        return {}

    return server


class Booked:
    def __init__(self, run_id: str, folder: Path) -> None:
        self.run_id, self.cards, self.buffer = run_id, CardStore(run_id), Buffer()
        self.refuse: list[str] = []
        path = folder / "approved.mp4"
        path.write_bytes(CONTENT)
        assessed = {
            run_id + "@1": selected_result(run_id),
            "b@1": {**selected_result("b"), "score": 59},
            "c@1": {**selected_result("c"), "score": 58},
        }
        made = {
            **{"video_id": run_id, "video_version": 1, "preview_ref": str(path)},
            **{"preview_sha256": HASH, "qc": True, "caption": "문구"},
            **{"channel_id": "channel", "publish_at": DUE},
        }

        def build(saver: Any) -> Any:
            flow = build_publication_nodes(
                storage=ApprovedVideos(root_folder_id="root"),
                records=cast(RecordStore, self.cards),
                publisher=self.buffer,
                can_share=lambda _: True,
            )
            return Run(
                saver=saver,
                P04=lambda _: {"phase": "GENERAL", "expected": list(assessed)},
                E01=lambda _: {"results": assessed},
                M03=lambda _: made,
                **flow.as_graph_nodes(),
                X01=RecoverPublicationNode(self.buffer.result, folder, lambda _: True),
            ).app

        self.build = build
        first: Input = {
            "run_id": run_id,
            "dedup_key": run_id,
            "config_rev": "1",
            "topic_id": "topic",
            "source_refs": ["source"],
        }
        waiting = runs.start(first, build, self)
        reply = {
            "request_id": waiting.interrupts[0].value["request_id"],
            **{"decision": "approve", "reviewer_id": run_id, "role": "USER"},
        }
        assert run_status(runs.answer(run_id, reply, build, self)) == "SCHEDULED"
        app = FastAPI()
        app.include_router(
            booking_router(build, self, self.buffer, BookingCards(), cast(RecordStore, self.cards))
        )
        self.app = app

    def send(self, text: str) -> None:
        pass

    def post(self, role: users.Role, what: str, body: Any = None) -> int:
        with connect() as conn:
            conn.execute(
                "update users set role = %s, email_verified = true where user_id = %s",
                (role, self.run_id),
            )
        token = users.google_login(self.run_id, f"{self.run_id}@example.invalid")
        client = TestClient(
            self.app,
            headers={"Cookie": f"{auth.COOKIE}={token}"},
            raise_server_exceptions=False,
        )
        return client.post(f"/admin/bookings/{self.run_id}/{what}", json=body).status_code

    def card(self) -> tuple[datetime, str]:
        """노션 카드에 보이는 예약 시각과 동기화 상태."""
        row = self.cards.card
        return datetime.fromisoformat(row["date:Scheduled At:start"]), row["Sync Status"]

    def saved(self) -> StateSnapshot:
        with open_run(self.run_id) as saver:
            graph: runs.Graph = self.build(saver)
            return graph.get_state({"configurable": {"thread_id": self.run_id}})


@pytest.fixture
def booked(run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Booked]:
    install_transport(monkeypatch)
    booked = Booked(run_id, tmp_path)
    server = _notion(booked.cards, booked.refuse)
    monkeypatch.setattr(notion, "connect", lambda: Client(server))
    monkeypatch.setattr(notion, "_READ_BACK_WAITS", (0,))
    monkeypatch.setenv("NOTION_PUBLICATIONS_DATA_SOURCE_ID", "cards")
    yield booked
    with connect() as conn:
        conn.execute("delete from booking_changes where run_id = %s", (run_id,))
        conn.execute("delete from learning_topic_runs where run_id = %s", (run_id,))
        conn.execute("delete from login_sessions where user_id = %s", (run_id,))


def _ledger(run_id: str) -> str:
    entry = videos.publication(run_id)
    assert entry
    return entry.status


def test_cancel_deletes_the_post_and_marks_the_ledger_and_card(booked: Booked) -> None:
    assert booked.post("USER", "cancel") == 403
    assert booked.buffer.deletes == 0

    assert booked.post("ADMIN", "cancel") == 204

    assert booked.buffer.saved is None and _ledger(booked.run_id) == "CANCELLED"
    assert booked.cards.card and booked.cards.card["Publish Status"] == "CANCELLED"
    assert booked.saved().values["publication"] == "CANCELLED"
    assert booked.post("ADMIN", "cancel") == 409


def test_progress_tells_bookings_of_one_category_apart(booked: Booked, run_id: str) -> None:
    with connect() as conn:
        conn.execute(
            "insert into learning_topic_runs (run_id, topic_id, dedup_key)"
            " values (%s, 'docker', %s)",
            (run_id, "a" * 64),
        )
    [seen] = [one for one in progress.runs(None) if one.run_id == run_id]
    assert (seen.category, seen.video_version, seen.caption) == ("docker", 1, "문구")
    assert seen.publish_at == datetime.fromisoformat(DUE)


def test_cancel_finishes_when_pressed_again_after_a_lost_answer(booked: Booked) -> None:
    booked.buffer.lost = True
    assert booked.post("ADMIN", "cancel") == 500
    assert _ledger(booked.run_id) == "SCHEDULED"

    assert booked.post("ADMIN", "cancel") == 204

    assert booked.buffer.deletes == 1 and _ledger(booked.run_id) == "CANCELLED"


def test_a_post_missing_without_our_cancel_is_not_called_cancelled(booked: Booked) -> None:
    booked.buffer.saved = None
    assert booked.post("ADMIN", "cancel") == 409
    assert _ledger(booked.run_id) == "SCHEDULED"


@pytest.mark.parametrize("status, due", [("sending", LATER), ("scheduled", datetime.now(UTC))])
def test_a_post_about_to_go_out_is_left_alone(booked: Booked, status: str, due: datetime) -> None:
    booked.buffer.saved = post = Post(status, due, ("문구", ("v",)))
    assert booked.post("ADMIN", "cancel") == 409
    assert booked.post("ADMIN", "time", {"publish_at": LATER.isoformat()}) == 409
    assert booked.buffer.saved == post and booked.buffer.deletes == 0


def test_moving_keeps_the_approval_and_checks_at_the_new_time(booked: Booked) -> None:
    before = booked.saved().values
    body = {"publish_at": "2099-12-27T18:30:00+09:00"}
    assert booked.post("USER", "time", body) == 403
    assert booked.post("ADMIN", "time", {"publish_at": "2020-01-01T00:00:00Z"}) == 422

    assert booked.post("ADMIN", "time", body) == 204

    assert booked.buffer.saved and booked.buffer.saved.due_at == LATER
    after = booked.saved()
    assert after.interrupts[0].value["next_check_at"] == LATER.isoformat()
    assert after.values["approval_digest"] == before["approval_digest"]
    assert _ledger(booked.run_id) == "SCHEDULED"
    assert booked.card() == (LATER, "SYNCED")
    assert booked.post("ADMIN", "cancel") == 204  # 옮긴 뒤에도 취소할 수 있다


MOVE = {"publish_at": LATER.isoformat()}
APPROVED = datetime.fromisoformat(DUE)


def test_buffer_is_not_moved_when_notion_cannot_be_marked_first(booked: Booked) -> None:
    booked.refuse.append("PROCESSING")
    assert booked.post("ADMIN", "time", MOVE) == 503
    assert booked.buffer.saved and booked.buffer.saved.due_at == APPROVED
    assert booked.card() == (APPROVED, "SYNCED")


@pytest.mark.parametrize(
    "refuse, left", [(["SYNCED"], "FAILED"), (["SYNCED", "FAILED"], "PROCESSING")]
)
def test_a_time_not_written_to_notion_is_a_failure_until_pressed_again(
    booked: Booked, refuse: list[str], left: str
) -> None:
    booked.refuse.extend(refuse)
    assert booked.post("ADMIN", "time", MOVE) == 502
    assert booked.buffer.saved and booked.buffer.saved.due_at == LATER
    assert booked.card() == (APPROVED, left)
    # 게시 확인은 그래도 옮긴 시각에 한다
    assert booked.saved().interrupts[0].value["next_check_at"] == LATER.isoformat()

    booked.refuse.clear()
    assert booked.post("ADMIN", "time", MOVE) == 204
    assert booked.card() == (LATER, "SYNCED")


def test_a_move_buffer_ignored_leaves_the_card_as_it_was(booked: Booked) -> None:
    booked.buffer.stuck = True
    assert booked.post("ADMIN", "time", MOVE) == 502
    assert booked.card() == (APPROVED, "SYNCED")


def test_a_move_with_a_lost_answer_is_unknown_until_pressed_again(booked: Booked) -> None:
    booked.buffer.lost = True
    assert booked.post("ADMIN", "time", MOVE) == 500
    assert booked.card() == (APPROVED, "UNKNOWN")

    booked.buffer.lost = False
    assert booked.post("ADMIN", "time", MOVE) == 204
    assert booked.card() == (LATER, "SYNCED")


def test_nothing_moves_before_the_booking_is_written_to_notion(booked: Booked) -> None:
    key = resources.operation_key("notion", "publication_scheduled", booked.run_id, 1)
    with connect() as conn:
        conn.execute(
            "update external_resources set status = 'UNKNOWN' where operation_key = %s", (key,)
        )
    assert booked.post("ADMIN", "time", MOVE) == 409
    assert booked.buffer.saved and booked.buffer.saved.due_at == APPROVED
    assert booked.card() == (APPROVED, "SYNCED")


@pytest.mark.parametrize(
    "change",
    [
        {"date:Scheduled At:start": "2099-01-01T00:00:00+00:00"},  # 사람이 고친 시각
        {"Publish Status": "PUBLISHED"},
        {"Buffer Post ID": "other"},
        {"Instagram URL": "https://www.instagram.com/reel/abc/"},
        {"Video Hash": "d" * 64},  # 여기부터는 승인한 영상이나 판본과 다르다
        {"Caption": "다른 문구"},
        {"Storyboard": ["d" * 32]},
        {"Previous Version": ["d" * 32]},
    ],
)
def test_a_card_that_is_not_this_booking_is_not_overwritten(
    booked: Booked, change: dict[str, Any]
) -> None:
    booked.cards.card.update(change)
    before = dict(booked.cards.card)
    assert booked.post("ADMIN", "time", MOVE) == 409
    assert booked.cards.card == before
    assert booked.buffer.saved and booked.buffer.saved.due_at == APPROVED


@pytest.mark.parametrize("change", [{"Video Hash": "d" * 64}, {"Storyboard": ["d" * 32]}])
def test_a_card_changed_while_moving_is_not_written(booked: Booked, change: dict[str, Any]) -> None:
    booked.buffer.on_move = lambda: booked.cards.card.update(change)
    assert booked.post("ADMIN", "time", MOVE) == 502
    assert booked.buffer.saved and booked.buffer.saved.due_at == LATER
    assert booked.card() == (APPROVED, "PROCESSING")


@pytest.mark.parametrize("again", ["button", "schedule"])
def test_a_cancel_not_saved_to_the_run_is_not_a_success(
    booked: Booked, monkeypatch: pytest.MonkeyPatch, again: str
) -> None:
    put = PostgresSaver.put

    def lost(self: Any, config: Any, saved: Any, *rest: Any) -> Any:
        if saved["channel_values"].get("publication") == "CANCELLED":
            raise RetryableError("끊겼다")
        return put(self, config, saved, *rest)

    with monkeypatch.context() as broken:
        broken.setattr(PostgresSaver, "put", lost)
        assert booked.post("ADMIN", "cancel") == 502
    assert booked.cards.card["Publish Status"] == "CANCELLED"  # 노션까지는 적었다

    assert booked.post("ADMIN", "time", MOVE) == 409
    if again == "button":
        assert booked.post("ADMIN", "cancel") == 204
    else:
        assert booked.run_id in publication_schedule._list_candidates()
        PublicationCheckRunner(booked.build, booked, list_candidates=lambda: [booked.run_id])()
    after = booked.saved()
    assert after.values["publication"] == "CANCELLED" and not after.tasks
    assert booked.buffer.deletes == 1


@pytest.mark.parametrize("error", [RetryableError("끊겼다"), ManualRequiredError("모른다")])
def test_a_cancel_not_written_to_notion_is_not_a_success(
    booked: Booked, error: ReelforgeError
) -> None:
    booked.cards.broken = error
    assert booked.post("ADMIN", "cancel") == 502
    assert booked.buffer.saved is None and _ledger(booked.run_id) == "CANCELLED"
    assert booked.cards.card["Publish Status"] == "SCHEDULED"


def test_a_moved_post_is_still_recorded_when_published(booked: Booked) -> None:
    assert booked.post("ADMIN", "time", MOVE) == 204
    booked.buffer.published = True
    runs.proceed(booked.run_id, booked.build, booked)
    assert booked.cards.card["Publish Status"] == "PUBLISHED"
    assert booked.card() == (LATER, "SYNCED")


def test_buffer_edits_are_judged_by_reading_the_post_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server: FastMCP[Any] = FastMCP("buffer")
    posts = {
        "p": {
            **{"id": "p", "status": "scheduled", "text": "문구", "assets": [{"id": "v"}]},
            "dueAt": "2099-12-25T00:00:00.000Z",
        }
    }
    broken = False

    @server.tool
    def get_post(postId: str) -> dict[str, Any]:
        if broken:
            raise ToolError('{"error":"no access","httpCode":403}')
        if postId not in posts:
            raise ToolError('{"error":"Post not found","httpCode":404}')
        return posts[postId]

    @server.tool
    def edit_post(postId: str, mode: str, dueAt: str) -> dict[str, Any]:
        assert mode == "customScheduled"
        posts[postId]["dueAt"] = dueAt
        raise ToolError("응답을 잃었다")

    @server.tool
    def delete_post(postId: str) -> str:
        del posts[postId]
        return "deleted"

    monkeypatch.setattr(bookings, "connect", lambda: Client(server))
    found = BufferBookings()
    assert found.move("p", LATER) == Post("scheduled", LATER, ("문구", ("v",)))
    assert found.delete("p")
    broken = True  # 권한 오류를 지워진 것으로 읽지 않는다
    with pytest.raises(FatalError):
        found.read("p")
