"""예약 취소와 시각 변경. 실제 DB와 그래프를 쓰고 Buffer와 Notion만 가짜다."""

import json
import os
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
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
from ports.publisher import Immediately, PostResult, ScheduleExpired
from ports.records import RecordStore
from reelforge import auth, booking_api, publication_schedule, runs
from reelforge.booking_api import booking_router
from reelforge.graph import run_status
from reelforge.publication_flow import build_publication_nodes
from reelforge.publication_schedule import PublicationCheckRunner
from reelforge.recovery import inspect_saved_run
from reelforge.recovery_nodes import RecoverPublicationNode
from reelforge.state import Input, State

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


class Refusing(Buffer):
    """errors에 담은 오류를 차례로 낸다. BufferPublisher가 만들기 전에 거절하면 FatalError다."""

    def __init__(self, *errors: Exception) -> None:
        super().__init__()
        self.errors = list(errors)
        self.created: list[datetime | Immediately] = []

    def schedule(
        self,
        video: Path,
        sha256: str,
        caption: str,
        channel_id: str,
        publish_at: datetime | Immediately,
        **kw: Any,
    ) -> str:
        if isinstance(publish_at, Immediately):
            publish_at.record("asset")
        kw["before_create"]()
        if self.errors:
            raise self.errors.pop(0)
        self.created.append(publish_at)
        return "post"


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
    def __init__(
        self, run_id: str, folder: Path, buffer: Buffer | None = None, when: str = ""
    ) -> None:
        self.run_id, self.cards, self.buffer = run_id, CardStore(run_id), buffer or Buffer()
        self.refuse: list[str] = []
        self.sent: list[str] = []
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
        if when:
            reply["publish_at"] = when
        try:
            after = run_status(runs.answer(run_id, reply, build, self))
        except ScheduleExpired:  # 그래프가 B01의 오류로 멈춘다
            after = "FAILED"
        refused = ("MANUAL_REQUIRED", "FAILED")
        assert after in (refused if isinstance(self.buffer, Refusing) else ("SCHEDULED",))
        app = FastAPI()
        app.include_router(
            booking_router(build, self, self.buffer, BookingCards(), cast(RecordStore, self.cards))
        )
        self.app = app

    def send(self, text: str) -> None:
        self.sent.append(text)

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
    _clear(run_id)


def _clear(run_id: str) -> None:
    with connect() as conn:
        conn.execute("delete from booking_changes where run_id = %s", (run_id,))
        conn.execute("delete from publication_retries where run_id = %s", (run_id,))
        conn.execute("delete from publication_rebook_cards where run_id = %s", (run_id,))
        conn.execute("delete from learning_topic_runs where run_id = %s", (run_id,))
        conn.execute("delete from login_sessions where user_id = %s", (run_id,))


@pytest.fixture
def failed(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., Booked]]:
    install_transport(monkeypatch)

    def make(*errors: Exception, when: str = "") -> Booked:
        return Booked(run_id, tmp_path, Refusing(*errors), when)

    yield make
    _clear(run_id)


def _request(booked: Booked) -> str:
    values = booked.saved().values
    return f"{values['approval_digest']}:{values['review_round']}"


def _reviews(run_id: str) -> int:
    return len(videos.reviews(run_id))


def _rebook(booked: Booked, *, due: datetime = LATER, request_id: str = "") -> int:
    body = {
        "request_id": request_id or _request(booked),
        "publish_at": due.isoformat(),
    }
    return booked.post("ADMIN", "rebook", body)


def _why(booked: Booked) -> Any:
    with connect() as conn:
        conn.execute(
            "update users set role = 'ADMIN', email_verified = true where user_id = %s",
            (booked.run_id,),
        )
    token = users.google_login(booked.run_id, f"{booked.run_id}@example.invalid")
    client = TestClient(booked.app, headers={"Cookie": f"{auth.COOKIE}={token}"})
    return client.get(f"/admin/bookings/{booked.run_id}/rebook").json()


def _retries(run_id: str) -> int:
    with connect() as conn:
        row = conn.execute(
            "select count(*) from publication_retries where run_id = %s", (run_id,)
        ).fetchone()
    assert row
    return int(row[0])


def test_a_refused_booking_is_booked_once_with_the_same_video(
    failed: Callable[..., Booked],
) -> None:
    booked = failed(FatalError("거절"), FatalError("또 거절"))
    buffer = cast(Refusing, booked.buffer)
    assert _ledger(booked.run_id) == "FAILED" and booked.cards.card["Publish Status"] == "FAILED"
    first, sent = _request(booked), len(booked.sent)
    assert booked.saved().values["publication"] == "FAILED"
    # 운영의 진단은 Buffer를 넘긴다. 화면은 이 이유를 보고 다시 예약할 수 있는지 묻는다
    plan = inspect_saved_run(booked.run_id, booked.build, publisher=buffer)
    assert plan.reason == "BOOKING_EVIDENCE_INCOMPLETE"
    assert booked.post("USER", "rebook", {"request_id": first, "publish_at": str(LATER)}) == 403

    assert _rebook(booked) == 200  # 두 번째도 거절됐다
    assert _ledger(booked.run_id) == "FAILED" and booked.cards.card["Publish Status"] == "FAILED"
    assert _rebook(booked, request_id=first) == 409 and buffer.created == []
    assert len(booked.sent) == sent + 1  # 다시 실패한 알림 한 번. 거절한 요청은 알리지 않는다

    later = LATER + timedelta(hours=1)
    assert _rebook(booked, due=later) == 200
    saved = booked.saved().values
    assert buffer.created == [later] and saved["publication"] == "PENDING"
    assert _ledger(booked.run_id) == "SCHEDULED" and _retries(booked.run_id) == 2
    assert booked.cards.card["Publish Status"] == "SCHEDULED"
    assert datetime.fromisoformat(booked.cards.card["date:Scheduled At:start"]) == later
    assert booked.cards.creates == 1 and len(videos.videos(booked.run_id)) == 1
    assert runs.review_recorded(cast(State, saved))
    assert _rebook(booked) == 409 and buffer.created == [later]


@pytest.mark.parametrize(
    "when, error",
    [
        ("asap", FatalError("Buffer가 생성 전에 거절")),
        ("", ScheduleExpired("게시 시각이 지났습니다.")),
    ],
)
def test_a_refused_booking_of_either_kind_is_booked_at_the_chosen_time(
    failed: Callable[..., Booked], when: str, error: Exception
) -> None:
    booked = failed(error, when=when)
    assert _ledger(booked.run_id) == "FAILED" and booked.cards.card["Publish Status"] == "FAILED"

    plan = inspect_saved_run(booked.run_id, booked.build, publisher=booked.buffer)
    # 화면은 이 두 값으로 폼을 띄우고 사유를 보여 준다
    assert plan.reason == "BOOKING_EVIDENCE_INCOMPLETE" and _why(booked)["request_id"]
    assert ("지나" if isinstance(error, ScheduleExpired) else "완료되지") in _why(booked)["reason"]
    assert _rebook(booked) == 200

    saved = booked.saved().values
    assert cast(Refusing, booked.buffer).created == [LATER]
    assert not saved["publish_asap"] and not saved["scheduled_at"]
    assert datetime.fromisoformat(booked.cards.card["date:Scheduled At:start"]) == LATER
    assert _ledger(booked.run_id) == "SCHEDULED"
    entry = videos.publication(booked.run_id)
    assert entry and entry.asset_id is None and entry.scheduled_at is None
    with connect() as conn:
        kept = conn.execute(
            "select asset_id, scheduled_at is not null from publication_retries where run_id = %s",
            (booked.run_id,),
        ).fetchone()
    assert kept == (("asset", True) if when else (None, False))


@pytest.mark.parametrize("when", ["first", "rebooked"])
def test_an_unconfirmed_booking_is_never_sent_again(
    failed: Callable[..., Booked], when: str
) -> None:
    lost = ManualRequiredError("응답 유실")
    booked = failed(*([lost] if when == "first" else [FatalError("거절"), lost]))
    if when == "rebooked":
        assert _rebook(booked) == 200
    assert _ledger(booked.run_id) == "UNKNOWN" and booked.cards.card["Publish Status"] == "UNKNOWN"
    sent = len(booked.sent)
    assert _rebook(booked, due=LATER + timedelta(hours=1)) == 409
    assert cast(Refusing, booked.buffer).created == [] and len(booked.sent) == sent


def test_an_old_request_is_refused_after_the_same_time_is_refused_again(
    failed: Callable[..., Booked],
) -> None:
    booked = failed(FatalError("거절"), FatalError("또 거절"), FatalError("같은 시각도 거절"))
    assert _rebook(booked) == 200
    old, digest = _request(booked), booked.saved().values["approval_digest"]
    assert _rebook(booked) == 200  # 같은 시각이라 승인 해시는 그대로다
    assert booked.saved().values["approval_digest"] == digest and _request(booked) != old
    reviews, sent = _reviews(booked.run_id), len(booked.sent)

    assert _rebook(booked, request_id=old) == 409

    assert cast(Refusing, booked.buffer).created == []
    assert _reviews(booked.run_id) == reviews and len(booked.sent) == sent


@pytest.mark.parametrize("edited", [DUE, ""], ids=["past_time", "emptied"])
def test_a_card_time_changed_by_hand_is_not_rebooked_over(
    failed: Callable[..., Booked], edited: str
) -> None:
    booked = failed(FatalError("거절"), FatalError("또 거절"))
    assert _rebook(booked) == 200  # 지금 승인과 카드는 LATER다
    card = booked.cards.card
    card["date:Scheduled At:start"] = edited or None
    reviews = _reviews(booked.run_id)

    assert _rebook(booked, due=LATER + timedelta(hours=1)) == 502

    assert cast(Refusing, booked.buffer).created == [] and _reviews(booked.run_id) == reviews
    assert card["date:Scheduled At:start"] == (edited or None)


@pytest.mark.parametrize("when", ["", "asap"])
@pytest.mark.parametrize("broken", ["approval_digest", "_write_publication_info"])
def test_a_rebooking_cut_off_halfway_is_finished_by_asking_again(
    failed: Callable[..., Booked], monkeypatch: pytest.MonkeyPatch, broken: str, when: str
) -> None:
    booked = failed(FatalError("거절"), when=when)

    def cut(*args: Any, **kwargs: Any) -> str:
        raise RetryableError("끊겼다")

    with monkeypatch.context() as patch:
        patch.setattr(booking_api, broken, cut)
        assert _rebook(booked) == 502
    assert cast(Refusing, booked.buffer).created == []
    assert _rebook(booked) == 200
    assert (
        cast(Refusing, booked.buffer).created == [LATER] and _ledger(booked.run_id) == "SCHEDULED"
    )
    assert runs.review_recorded(cast(State, booked.saved().values))


def test_two_rebookings_at_once_make_one_post(failed: Callable[..., Booked]) -> None:
    booked = failed(FatalError("거절"))
    asked = _request(booked)
    with ThreadPoolExecutor(2) as pool:
        codes = list(pool.map(lambda _: _rebook(booked, request_id=asked), range(2)))
    assert codes.count(200) == 1 and cast(Refusing, booked.buffer).created == [LATER]


def test_a_live_booking_cannot_be_booked_again(booked: Booked) -> None:
    assert _rebook(booked) == 409 and _retries(booked.run_id) == 0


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
