"""검수 API에서 승인해 게시 요청까지 간다. Buffer는 실제 어댑터에 가짜 도구를 붙인다."""

import json
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastmcp import Client, FastMCP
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

from adapters import buffer, notion, progress, resources, users, videos
from adapters.approved_video import ApprovedVideos
from adapters.bookings import BookingCards, Post
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError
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
        self.on_share: Callable[[], None] = lambda: None
        self.error: Exception | None = None  # create_post가 낼 오류
        self.listed = True  # 만든 게시물이 목록에 보이는지
        self.status = "sending"
        self.created: list[dict[str, Any]] = []
        self.searches: list[dict[str, Any]] = []

    async def call(
        self, client: Any, tool: str, arguments: dict[str, Any], **options: Any
    ) -> dict[str, Any]:
        if tool == "list_posts":
            self.searches.append(arguments)
            posts = [{"node": {"id": "post", "assets": [{"id": "asset"}]}}]
            found = posts if self.listed and self.created else []
            return {"edges": found, "pageInfo": {"hasNextPage": False}}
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
            self.created.append(arguments)
            if self.error:
                raise self.error
            return {"id": "post"}
        assert tool == "get_post", tool
        sent = self.status == "sent"
        return {
            "id": "post",
            "status": self.status,
            "externalLink": "https://www.instagram.com/reel/abc/" if sent else None,
            "sentAt": datetime.now(UTC).isoformat() if sent else None,
        }

    def can_share(self, state: object) -> bool:
        global offset
        offset += self.gate
        self.on_share()
        return self.shared

    def put(self, request: httpx.Request) -> httpx.Response:
        global offset
        offset += self.upload
        return httpx.Response(200, json={"status": "ready"})


class ClearableCards(CardStore):  # type: ignore[misc]
    """예약 시각을 비우는 쓰기까지 반영하는 카드."""

    def set_publish_info(self, key: object, values: dict[str, Any], **options: Any) -> None:
        super().set_publish_info(key, values, **options)
        if "Scheduled At" in values and values["Scheduled At"] is None:
            self.card["date:Scheduled At:start"] = None


class Flow:
    def __init__(self, run_id: str, folder: Path, service: Service) -> None:
        self.run_id, self.cards, self.moves = run_id, ClearableCards(run_id), BookingBuffer()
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
    monkeypatch.setattr(buffer, "FIND_WAIT_SECONDS", 0)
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


def _listed(flow: Flow) -> progress.Progress:
    (row,) = [row for row in progress.runs(None) if row.run_id == flow.run_id]
    return row


def _book(flow: Flow) -> Any:
    """B01을 체크포인트를 남기기 전 상태로 다시 돌린다."""
    node = BookingNode(buffer.BufferPublisher(), lambda _: CONTENT, lambda _: True)
    state = flow.saved().values
    return node(cast(State, {**state, "buffer_post_id": "", "scheduled_at": ""}))


def test_asap_posts_at_once_without_a_time_and_is_followed_until_published(
    flow: Flow, service: Service
) -> None:
    service.upload = timedelta(minutes=4)
    request_id = flow.request_id()
    assert flow.approve("asap", request_id) == 200

    (sent,) = service.created
    assert sent["mode"] == "shareNow" and "dueAt" not in sent
    entry = videos.publication(flow.run_id)
    assert entry and (entry.status, entry.asset_id) == ("SCHEDULED", "asset")
    assert entry.scheduled_at  # 게시를 요청한 시각
    assert run_status(flow.saved()) == "SCHEDULED" and flow.shown() is None
    listed = _listed(flow)
    assert (listed.publish_at, listed.requested_at) == (None, entry.scheduled_at)
    notice = notice_for(flow.saved())
    assert notice and notice.alert is Alert.REQUESTED and "예약" not in notice.details

    # 같은 답이 다시 오거나 체크포인트 전에 멈췄어도 다시 보내지 않는다
    assert flow.approve("asap", request_id) == 409
    resumed = _book(flow)
    assert datetime.fromisoformat(resumed["scheduled_at"]) == entry.scheduled_at
    assert len(service.created) == 1

    flow.moves.saved = Post("scheduled", entry.scheduled_at, ("문구", ("v",)))
    later = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    response = flow.client.post(f"/admin/bookings/{flow.run_id}/time", json={"publish_at": later})
    assert response.status_code == 409 and "바로 올리기" in response.text

    service.status = "sent"
    runs.proceed(flow.run_id, flow.build, flow)
    assert run_status(flow.saved()) == "PUBLISHED"
    assert flow.cards.card["Publish Status"] == "PUBLISHED"


def test_a_lost_answer_is_found_by_the_uploaded_asset(flow: Flow, service: Service) -> None:
    service.error = ManualRequiredError("create_post 응답을 받지 못했습니다.")
    assert flow.approve("asap") == 200

    entry = videos.publication(flow.run_id)
    assert entry and (entry.status, entry.buffer_post_id) == ("SCHEDULED", "post")
    assert len(service.created) == 1
    assert set(service.searches[-1]["createdAt"]) == {"start", "end"}


def test_a_lost_answer_not_found_is_unknown_and_never_sent_again(
    flow: Flow, service: Service
) -> None:
    service.error = ManualRequiredError("create_post 응답을 받지 못했습니다.")
    service.listed = False
    assert flow.approve("asap") == 200

    entry = videos.publication(flow.run_id)
    assert entry and (entry.status, entry.asset_id) == ("UNKNOWN", "asset")
    assert run_status(flow.saved()) == "MANUAL_REQUIRED"
    assert len(service.searches) == buffer.FIND_TRIES
    runs.proceed(flow.run_id, flow.build, flow)
    assert len(service.created) == 1


@pytest.mark.parametrize("answer", ["found", "missing", "unreachable"])
def test_a_stop_after_sending_only_looks_the_post_up(
    flow: Flow, service: Service, answer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert flow.approve("asap") == 200
    # 게시를 요청한 직후 프로세스가 꺼진 때의 기록
    with connect() as conn:
        row = conn.execute(
            "select operation_key from external_resources"
            " where run_id = %s and provider = 'buffer'",
            (flow.run_id,),
        ).fetchone()
        assert row
        key = row[0]
        conn.execute(
            "update external_resources set status = 'SENT', external_id = null,"
            " claimed_by = 'stopped', claim_expires_at = clock_timestamp()"
            " where operation_key = %s",
            (key,),
        )
        conn.execute(
            "update publications set status = 'UNKNOWN', buffer_post_id = null where run_id = %s",
            (flow.run_id,),
        )
    if answer == "found":
        assert _book(flow)["buffer_post_id"] == "post"
    elif answer == "missing":
        service.listed = False
        with pytest.raises(ManualRequiredError):
            _book(flow)
    else:

        def down(*args: object) -> None:
            raise RetryableError("Buffer에 연결하지 못했습니다.")

        monkeypatch.setattr(buffer.BufferPublisher, "find", down)
        with pytest.raises(RetryableError):
            _book(flow)
    record = resources.read(key)
    expected = {"found": "DONE", "missing": "UNKNOWN", "unreachable": "SENT"}[answer]
    assert record and record.status == expected and len(service.created) == 1


@pytest.mark.parametrize(
    ("change", "ledger"), [("sharing", "FAILED"), ("approval", "FAILED"), ("card", "UNKNOWN")]
)
def test_asap_is_not_sent_when_withdrawn_while_the_asset_is_recorded(
    flow: Flow, service: Service, change: str, ledger: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    save = videos.save_publication

    def slow_record(*args: Any, **kwargs: Any) -> videos.Publication:
        entry = save(*args, **kwargs)
        if not kwargs.get("asset_id"):
            return entry
        if change == "sharing":
            service.shared = False
        elif change == "approval":
            withdrawn = videos.Review(
                *(flow.run_id, 2, flow.run_id, 1),
                *("discard", flow.run_id, datetime.now(UTC), "회수"),
            )
            videos.add_review(withdrawn)
        else:
            flow.cards.card["Buffer Post ID"] = "other"
        return entry

    monkeypatch.setattr(videos, "save_publication", slow_record)
    assert flow.approve("asap") == 200

    assert not service.created
    entry = videos.publication(flow.run_id)
    assert entry and (entry.status, entry.asset_id) == (ledger, "asset")


def test_a_refused_asap_is_failed_not_unknown(flow: Flow, service: Service) -> None:
    service.error = FatalError("Buffer가 거절했습니다.")
    assert flow.approve("asap") == 200

    entry = videos.publication(flow.run_id)
    assert entry and entry.status == "FAILED" and _listed(flow).requested_at is None


def test_a_time_too_close_is_refused_at_approval(flow: Flow, service: Service) -> None:
    soon = (datetime.now(UTC) + timedelta(seconds=30)).isoformat()
    flow.approve(soon)

    waiting = flow.saved().interrupts[0].value
    assert waiting["stage"] == "H02" and "1분 뒤 이후" in waiting["error"]
    assert not service.created and videos.publication(flow.run_id) is None


def test_a_chosen_time_that_passes_during_upload_is_not_moved(flow: Flow, service: Service) -> None:
    service.upload = timedelta(minutes=4)
    chosen = (datetime.now(UTC) + timedelta(minutes=3)).replace(microsecond=0)
    assert flow.approve(chosen.isoformat()) == 200

    assert not service.created
    entry = videos.publication(flow.run_id)
    assert entry and (entry.status, entry.scheduled_at) == ("FAILED", None)
    state = flow.saved()
    assert run_status(state) == "FAILED" and state.next == ("B01",)
    notice = notice_for(state)
    assert notice and notice.alert is Alert.FAILED
    assert "게시 시각이 지나" in notice.details["이유"] and "주의" not in notice.details
    assert _listed(flow).error == "ScheduleExpired"


def test_a_fixed_time_is_kept_and_sent_once(flow: Flow, service: Service) -> None:
    request_id, chosen = flow.request_id(), "2099-12-25T00:00:00+00:00"
    assert flow.approve(chosen, request_id) == 200
    assert flow.approve(chosen, request_id) == 409

    (sent,) = service.created
    assert (sent["mode"], sent["dueAt"]) == ("customScheduled", "2099-12-25T00:00:00Z")
    assert flow.shown() == datetime.fromisoformat(chosen)


@pytest.mark.parametrize("edited", [False, True])
def test_an_expired_chosen_time_is_cleared_when_approved_again_as_asap(
    flow: Flow, service: Service, edited: bool
) -> None:
    update = flow.cards.set_publish_info

    def slow_card(*args: Any, **kwargs: Any) -> None:
        global offset
        update(*args, **kwargs)
        offset += timedelta(minutes=10)

    flow.cards.set_publish_info = slow_card  # type: ignore[method-assign]
    chosen = (datetime.now(UTC) + timedelta(minutes=3)).replace(second=0, microsecond=0)
    assert flow.approve(chosen.isoformat()) == 200
    assert flow.saved().interrupts[0].value["stage"] == "H02" and not service.created

    flow.cards.set_publish_info = update  # type: ignore[method-assign]
    assert flow.shown() == chosen
    if edited:  # 사람이 고친 시각은 지우지 않는다
        flow.cards.card["date:Scheduled At:start"] = "2099-12-25T00:00:00+00:00"
    assert flow.approve("asap") == 200

    if edited:
        assert not service.created and flow.shown() is not None
        return
    (sent,) = service.created
    assert sent["mode"] == "shareNow" and run_status(flow.saved()) == "SCHEDULED"
    assert flow.shown() is None


@pytest.mark.parametrize("booked", [False, True])
@pytest.mark.parametrize(
    "current", ["2099-12-25T09:00:00+00:00", None, "2099-12-26T09:00:00+00:00"]
)
def test_the_notion_adapter_clears_only_the_expected_time(
    current: str | None, booked: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = "https://www.notion.so/" + "a" * 32
    card: dict[str, Any] = {
        "Video ID": "v",
        "Video Version": 1,
        "url": page,
        "Publish Status": "NOT_STARTED",
        "date:Scheduled At:start": current,
        "Buffer Post ID": "post" if booked else None,
    }
    writes: list[dict[str, Any]] = []
    server: FastMCP[Any] = FastMCP("notion")

    @server.tool(name="notion-query-data-sources")
    def query(data: dict[str, Any]) -> dict[str, Any]:
        return {"results": [card], "has_more": False}

    @server.tool(name="notion-fetch")
    def fetch(id: str) -> dict[str, Any]:
        head = f'<page url="{page}"><ancestor-path><parent-data-source url="collection://cards">'
        body = f"</ancestor-path><properties>{json.dumps(card)}</properties></page>"
        return {"metadata": {"type": "page"}, "url": page, "text": head + body}

    @server.tool(name="notion-update-page")
    def update(page_id: str, command: str, properties: dict[str, Any]) -> dict[str, Any]:
        writes.append(properties)
        card.update(properties)
        return {}

    monkeypatch.setattr(notion, "connect", lambda: Client(server))
    monkeypatch.setattr(notion, "_READ_BACK_WAITS", (0,))
    monkeypatch.setenv("NOTION_PUBLICATIONS_DATA_SOURCE_ID", "cards")

    def clear() -> None:
        notion.NotionRecords().set_publish_info(
            {"Video ID": "v", "Video Version": 1},
            {"Scheduled At": None},
            expected_scheduled_at=datetime.fromisoformat("2099-12-25T09:00:00+00:00"),
        )

    # 다른 시각이거나, 지울 시각이 있는데 예약 근거가 있으면 쓰지 않는다
    if current and (booked or current.startswith("2099-12-26")):
        with pytest.raises(ManualRequiredError):
            clear()
        assert not writes
    else:
        clear()
        assert card["date:Scheduled At:start"] is None
        assert writes == ([{"date:Scheduled At:start": None}] if current else [])
