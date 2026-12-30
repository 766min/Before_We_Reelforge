"""검수 API에서 승인해 예약까지 간다. Buffer는 실제 어댑터에 가짜 도구를 붙인다."""

import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastmcp import Client
from test_booking_api import Buffer as BookingBuffer  # type: ignore[import-not-found]
from test_booking_api import CardStore, _notion
from test_graph import Run  # type: ignore[import-not-found]
from test_publication_flow import (  # type: ignore[import-not-found]
    _registered_storyboard as _registered_storyboard,
)
from test_publication_flow import install_transport
from test_publication_nodes import (  # type: ignore[import-not-found]
    CONTENT,
    HASH,
    selected_result,
)
from test_publication_nodes import run_id as run_id  # noqa: PLC0414

from adapters import buffer, notion, progress, users, videos
from adapters.approved_video import ApprovedVideos
from adapters.bookings import BookingCards, Post
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import ManualRequiredError, RetryableError
from common.notifications import Alert
from ports.records import RecordStore
from reelforge import auth, graph, runs
from reelforge.booking_api import booking_router
from reelforge.graph import run_status
from reelforge.notices import notice_for
from reelforge.publication_flow import build_publication_nodes
from reelforge.publication_nodes import BookingNode
from reelforge.recovery_nodes import RecoverPublicationNode
from reelforge.review_api import review_router
from reelforge.state import Input, State

offset = timedelta()


class _Real(type):
    def __instancecheck__(cls, value: object) -> bool:
        return isinstance(value, datetime)


class Clock(datetime, metaclass=_Real):
    """offset만큼 앞선 시계."""

    @classmethod
    def now(cls, tz: Any = None) -> "Clock":
        return cast("Clock", datetime.now(tz) + offset)


class Service:
    """Buffer의 도구와 영상 업로드. upload는 전송에 걸리는 시간이다."""

    def __init__(self) -> None:
        self.upload = timedelta()
        self.gate = timedelta()  # 예약 직전 공유 확인에 걸리는 시간
        self.shared = True
        self.lost = False
        self.created: list[datetime] = []

    async def call(
        self, client: Any, tool: str, arguments: dict[str, Any], **options: Any
    ) -> dict[str, Any]:
        if tool == "list_posts":
            return {"edges": [], "pageInfo": {"hasNextPage": False}}
        if tool == "get_channel":
            return {
                "id": "channel",
                "organizationId": "organization-fake",
                "service": "instagram",
                "isDisconnected": False,
                "isLocked": False,
                "type": "business",
            }
        if tool == "upload_asset":
            return {"id": "asset", "upload": {"url": "https://uploads.buffer.com/fake"}}
        if tool == "create_post":
            self.created.append(datetime.fromisoformat(arguments["dueAt"]))
            if self.lost:
                raise ManualRequiredError("create_post 응답을 받지 못했습니다.")
            return {"id": "post"}
        assert tool == "get_post", tool
        return {"id": "post", "status": "scheduled", "dueAt": self.created[-1].isoformat()}

    def can_share(self, state: object) -> bool:
        global offset
        offset += self.gate
        return self.shared

    def put(self, request: httpx.Request) -> httpx.Response:
        global offset
        offset += self.upload
        return httpx.Response(200, json={"status": "ready"})


class Flow:
    def __init__(self, run_id: str, folder: Path, service: Service) -> None:
        self.run_id, self.cards, self.moves = run_id, CardStore(run_id), BookingBuffer()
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
            **{"channel_id": "channel", "publish_at": ""},
        }

        def build(saver: Any) -> Any:
            flow = build_publication_nodes(
                storage=ApprovedVideos(root_folder_id="root"),
                records=cast(RecordStore, self.cards),
                publisher=buffer.BufferPublisher(),
                can_share=service.can_share,
            )
            return Run(
                saver=saver,
                P04=lambda _: {"phase": "GENERAL", "expected": list(assessed)},
                E01=lambda _: {"results": assessed},
                M03=lambda _: made,
                **flow.as_graph_nodes(),
                X01=RecoverPublicationNode(
                    buffer.BufferPublisher().result, folder, lambda _: False
                ),
            ).app

        self.build = build
        first: Input = {
            "run_id": run_id,
            "dedup_key": run_id,
            "config_rev": "1",
            "topic_id": "topic",
            "source_refs": ["source"],
        }
        with connect() as conn:
            conn.execute(
                "insert into learning_topic_runs (run_id, topic_id, dedup_key)"
                " values (%s, 'docker', %s)",
                (run_id, run_id[-32:] * 2),
            )
        runs.start(first, build, self)
        app = FastAPI()
        app.include_router(review_router(build, self))
        app.include_router(
            booking_router(build, self, self.moves, BookingCards(), cast(RecordStore, self.cards))
        )
        with connect() as conn:
            conn.execute(
                "update users set role = 'ADMIN', email_verified = true where user_id = %s",
                (run_id,),
            )
        token = users.google_login(run_id, f"{run_id}@example.invalid")
        self.client = TestClient(app, headers={"Cookie": f"{auth.COOKIE}={token}"})

    def send(self, text: str) -> None:
        pass

    def request_id(self) -> str:
        return str(self.saved().interrupts[0].value["request_id"])

    def approve(self, publish_at: str, request_id: str = "") -> int:
        body = {
            "request_id": request_id or self.request_id(),
            "decision": "approve",
            "publish_at": publish_at,
        }
        response = self.client.post(f"/reviews/{self.run_id}", json=body)
        status = response.status_code
        # 답은 뒤에서 이어 실행된다. 실행의 잠금이 풀릴 때까지 기다린다
        for _ in range(200):
            time.sleep(0.05)
            try:
                with open_run(self.run_id):
                    return status
            except RetryableError:
                pass
        pytest.fail("실행이 끝나지 않았습니다")

    def saved(self) -> Any:
        with open_run(self.run_id) as saver:
            app: runs.Graph = self.build(saver)
            return app.get_state({"configurable": {"thread_id": self.run_id}})

    def shown(self) -> datetime | None:
        value = self.cards.card.get("date:Scheduled At:start")
        return datetime.fromisoformat(value) if value else None


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Service:
    global offset
    offset = timedelta()
    service = Service()

    @asynccontextmanager
    async def fake_connect() -> AsyncIterator[Client[Any]]:
        yield cast(Client[Any], object())

    client = httpx.AsyncClient
    monkeypatch.setenv("BUFFER_CHANNEL_ID", "channel")
    monkeypatch.setenv("BUFFER_ORGANIZATION_ID", "organization-fake")
    monkeypatch.setattr(buffer, "connect", fake_connect)
    monkeypatch.setattr(buffer, "call", service.call)
    monkeypatch.setattr(buffer, "datetime", Clock)
    monkeypatch.setattr(graph, "datetime", Clock)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        # Drive 가짜는 자기 transport를 넘긴다
        lambda **kw: client(**{"transport": httpx.MockTransport(service.put), **kw}),
    )
    return service


@pytest.fixture
def flow(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: Service
) -> Iterator[Flow]:
    install_transport(monkeypatch)
    flow = Flow(run_id, tmp_path, service)
    server = _notion(flow.cards, [])
    monkeypatch.setattr(notion, "connect", lambda: Client(server))
    monkeypatch.setattr(notion, "_READ_BACK_WAITS", (0,))
    monkeypatch.setenv("NOTION_PUBLICATIONS_DATA_SOURCE_ID", "cards")
    yield flow
    with connect() as conn:
        conn.execute("delete from booking_changes where run_id = %s", (run_id,))
        conn.execute("delete from learning_topic_runs where run_id = %s", (run_id,))
        conn.execute("delete from execution_events where run_id = %s", (run_id,))
        conn.execute("delete from login_sessions where user_id = %s", (run_id,))


def test_asap_books_after_a_slow_upload_at_one_time_everywhere(
    flow: Flow, service: Service
) -> None:
    service.upload = timedelta(minutes=4)
    request_id = flow.request_id()
    assert flow.approve("asap", request_id) == 200

    (due,) = service.created
    wait = due - Clock.now(UTC)
    assert timedelta(seconds=110) < wait <= timedelta(minutes=3) and due.second == 0
    entry = videos.publication(flow.run_id)
    assert entry and (entry.status, entry.scheduled_at) == ("SCHEDULED", due)
    state = flow.saved()
    assert run_status(state) == "SCHEDULED" and flow.shown() == due
    assert datetime.fromisoformat(state.values["scheduled_at"]) == due
    (listed,) = [row for row in progress.runs(None) if row.run_id == flow.run_id]
    assert listed.publish_at == due

    # 같은 답이 다시 와도 새 예약을 만들지 않는다
    assert flow.approve("asap", request_id) == 409
    assert len(service.created) == 1

    # 예약한 뒤 체크포인트를 남기기 전에 멈춰도 정한 시각을 되찾고 다시 보내지 않는다
    node = BookingNode(buffer.BufferPublisher(), lambda _: CONTENT, lambda _: True)
    before = cast(State, {**state.values, "buffer_post_id": "", "scheduled_at": ""})
    resumed = node(before)
    assert datetime.fromisoformat(resumed["scheduled_at"]) == due and len(service.created) == 1

    # 전송 뒤에 정한 시각의 예약도 팀장이 옮길 수 있다
    flow.moves.saved = Post("scheduled", due, ("문구", ("v",)))
    later = due + timedelta(days=1)
    response = flow.client.post(
        f"/admin/bookings/{flow.run_id}/time", json={"publish_at": later.isoformat()}
    )
    assert response.status_code == 204, response.text
    assert flow.shown() == later


def test_a_chosen_time_that_passes_during_upload_is_not_moved(flow: Flow, service: Service) -> None:
    service.upload = timedelta(minutes=4)
    chosen = (datetime.now(UTC) + timedelta(minutes=3)).replace(microsecond=0)
    assert flow.approve(chosen.isoformat()) == 200

    assert not service.created
    entry = videos.publication(flow.run_id)
    assert entry and (entry.status, entry.scheduled_at) == ("FAILED", None)
    state = flow.saved()
    assert run_status(state) == "FAILED" and state.next == ("B01",)
    assert state.values["publish_at"] == chosen.isoformat()
    notice = notice_for(state)
    assert notice and notice.alert is Alert.FAILED
    assert "게시 시각이 지나" in notice.details["이유"] and "주의" not in notice.details
    (listed,) = [row for row in progress.runs(None) if row.run_id == flow.run_id]
    assert listed.error == "ScheduleExpired"


def test_asap_picks_the_time_after_a_slow_check(flow: Flow, service: Service) -> None:
    service.gate = timedelta(minutes=5)
    update = flow.cards.set_publish_info

    def saved(*args: Any, **kwargs: Any) -> None:
        service.gate = timedelta()  # 시각을 정한 뒤의 마지막 확인은 여유 안에 끝난다
        update(*args, **kwargs)

    flow.cards.set_publish_info = saved
    assert flow.approve("asap") == 200

    (due,) = service.created
    assert due > Clock.now(UTC) and run_status(flow.saved()) == "SCHEDULED"


def test_asap_does_not_book_when_saving_the_time_outlasts_the_margin(
    flow: Flow, service: Service
) -> None:
    update = flow.cards.set_publish_info

    def slow_card(*args: Any, **kwargs: Any) -> None:
        global offset
        update(*args, **kwargs)
        offset += timedelta(minutes=10)

    flow.cards.set_publish_info = slow_card
    assert flow.approve("asap") == 200

    assert not service.created
    entry = videos.publication(flow.run_id)
    assert entry and entry.status == "FAILED"
    (listed,) = [row for row in progress.runs(None) if row.run_id == flow.run_id]
    assert (listed.error, listed.publish_at) == ("ScheduleExpired", None)


@pytest.mark.parametrize(
    ("change", "ledger"),
    [("sharing", "FAILED"), ("approval", "FAILED"), ("time", "UNKNOWN"), ("post", "UNKNOWN")],
)
def test_asap_checks_again_after_the_time_is_saved(
    flow: Flow, service: Service, change: str, ledger: str
) -> None:
    update = flow.cards.set_publish_info

    def changed_while_saving(*args: Any, **kwargs: Any) -> None:
        update(*args, **kwargs)
        if change == "sharing":
            service.shared = False
        elif change == "approval":
            withdrawn = videos.Review(
                flow.run_id, 2, flow.run_id, 1, "discard", flow.run_id, datetime.now(UTC), "회수"
            )
            videos.add_review(withdrawn)
        elif change == "time":
            flow.cards.card["date:Scheduled At:start"] = "2099-12-25T00:00:00+00:00"
        else:
            flow.cards.card["Buffer Post ID"] = "other"

    flow.cards.set_publish_info = changed_while_saving
    assert flow.approve("asap") == 200

    assert not service.created
    entry = videos.publication(flow.run_id)
    assert entry and entry.status == ledger


def test_a_fixed_approval_sent_again_is_rejected(flow: Flow, service: Service) -> None:
    request_id, chosen = flow.request_id(), "2099-12-25T00:00:00+00:00"
    assert flow.approve(chosen, request_id) == 200
    assert flow.approve(chosen, request_id) == 409
    assert len(service.created) == 1


def test_a_lost_answer_is_unknown_and_never_sent_again(flow: Flow, service: Service) -> None:
    service.lost = True
    assert flow.approve("asap") == 200

    entry = videos.publication(flow.run_id)
    assert entry and entry.status == "UNKNOWN" and entry.scheduled_at == service.created[0]
    assert run_status(flow.saved()) == "MANUAL_REQUIRED"
    runs.proceed(flow.run_id, flow.build, flow)
    assert len(service.created) == 1


def test_an_expired_chosen_time_can_be_approved_again_as_asap(flow: Flow, service: Service) -> None:
    update = flow.cards.set_publish_info

    def slow_card(*args: Any, **kwargs: Any) -> None:
        global offset
        update(*args, **kwargs)
        offset += timedelta(minutes=10)

    flow.cards.set_publish_info = slow_card
    chosen = (datetime.now(UTC) + timedelta(minutes=3)).replace(second=0, microsecond=0)
    server_time = chosen.isoformat()
    assert flow.approve(server_time) == 200
    assert flow.saved().interrupts[0].value["stage"] == "H02" and not service.created

    flow.cards.set_publish_info = update
    assert flow.approve("asap") == 200

    (due,) = service.created
    assert run_status(flow.saved()) == "SCHEDULED" and due != chosen and flow.shown() == due
