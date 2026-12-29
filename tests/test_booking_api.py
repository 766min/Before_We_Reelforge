"""예약 취소와 시각 변경. 실제 DB와 그래프를 쓰고 Buffer와 Notion만 가짜다."""

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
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

from adapters import bookings, users, videos
from adapters.approved_video import ApprovedVideos
from adapters.bookings import BufferBookings, Post
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import FatalError, RetryableError
from ports.publisher import PostResult
from ports.records import RecordStore
from reelforge import auth, runs
from reelforge.booking_api import booking_router
from reelforge.graph import run_status
from reelforge.publication_flow import build_publication_nodes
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
        self.lost = False  # 지웠지만 확인하지 못한 채 끊긴다
        self.deletes = 0

    def result(self, post_id: str) -> PostResult:
        if self.saved is None:
            raise FatalError("get_post 요청이 거절됐습니다.")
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
        self.saved = Post("scheduled", due, self.saved.content)
        return self.saved


class Booked:
    def __init__(self, run_id: str, folder: Path) -> None:
        self.run_id, self.cards, self.buffer = run_id, Cards(run_id), Buffer()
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
        app.include_router(booking_router(build, self, self.buffer))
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

    def saved(self) -> StateSnapshot:
        with open_run(self.run_id) as saver:
            graph: runs.Graph = self.build(saver)
            return graph.get_state({"configurable": {"thread_id": self.run_id}})


@pytest.fixture
def booked(run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Booked]:
    install_transport(monkeypatch)
    yield Booked(run_id, tmp_path)
    with connect() as conn:
        conn.execute("delete from booking_changes where run_id = %s", (run_id,))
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
    assert booked.post("ADMIN", "cancel") == 204  # 옮긴 뒤에도 취소할 수 있다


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
