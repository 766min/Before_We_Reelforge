"""영상 검수 API를 실제 DB로 확인한다. 노드는 test_graph의 가짜다. 시험용 DB는 CI에만 있다."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from threading import Event, Thread
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langgraph.checkpoint.postgres import PostgresSaver
from test_graph import VIDEO, Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다
from test_runs import reviewable  # type: ignore[import-not-found]

from adapters import migrate, run_records, users, videos
from adapters.checkpoint import open_run
from adapters.users import Role, User
from common.exception_handlers import register_exception_handlers
from common.exceptions import FatalError
from reelforge import runs, waiting
from reelforge.auth import COOKIE
from reelforge.review_api import review_router
from reelforge.runs import start

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


class Quiet:
    def send(self, text: str) -> None:
        pass


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(users, "find", lambda token: Site.sessions.get(token))
    yield
    Site.sessions.clear()


class Site:
    """영상 검수에서 멈춘 실행 하나와 그것을 보는 화면."""

    sessions: dict[str, User] = {}

    def __init__(self, run_id: str, preview: Path, **nodes: Any) -> None:
        preview.write_bytes(b"0123456789")
        made = {
            **VIDEO,
            "preview_ref": str(preview),
            "preview_sha256": sha256(b"0123456789").hexdigest(),
            **nodes.pop("video", {}),
        }
        self.run = Run(M03=lambda s: made, **nodes)
        self.run_id, self.url = run_id, f"/reviews/{run_id}"
        self.app = FastAPI()
        register_exception_handlers(self.app)

        def build(saver: Any) -> Any:
            return self.run.app.builder.compile(checkpointer=saver)

        self.app.include_router(review_router(build, Quiet()))
        first = {"dedup_key": run_id, "config_rev": "1", "topic_id": "t", "source_refs": ["s"]}
        start({"run_id": run_id, **first}, build, Quiet())  # type: ignore[typeddict-item]
        self.run.calls.clear()
        self.client = TestClient(self.app)
        self.login("USER")

    def login(self, role: Role | None) -> None:
        self.client.cookies.set(COOKIE, self.run_id)
        self.sessions[self.run_id] = User("u1", "u1@x.test", role, None, "유")

    def request(self) -> dict[str, Any]:
        found: dict[str, Any] = self.client.get(self.url).json()["request"]
        return found

    def send(self, decision: str, **values: object) -> Any:
        body = {"request_id": self.request()["request_id"], "decision": decision, **values}
        return self.client.post(self.url, json=body)


@pytest.fixture
def run_id(sessions: None, made_runs: list[str]) -> Iterator[str]:
    migrate.run()
    name = "review_" + os.urandom(4).hex()
    made_runs.append(name)
    with reviewable(name):
        yield name
    with open_run(name) as saver:
        saver.delete_thread(name)


def test_login_is_required() -> None:
    app = FastAPI()
    app.include_router(review_router(lambda saver: pytest.fail("열지 않는다"), Quiet()))
    client = TestClient(app)
    body = {"request_id": "x", "decision": "approve"}
    assert client.get("/reviews").status_code == 401
    assert client.get("/reviews/r/video", params={"request_id": "x"}).status_code == 401
    assert client.post("/reviews/r", json=body).status_code == 401


@needs_db
def test_member_watches_and_approves_with_a_new_time(run_id: str, tmp_path: Path) -> None:
    site = Site(run_id, tmp_path / "v.mp4", video={"publish_at": ""})
    (shown,) = [row for row in site.client.get("/reviews").json() if row["run_id"] == run_id]
    assert (shown["working"], shown["request"]["publish_at_passed"]) == (False, True)
    assert str(tmp_path) not in str(shown)
    watched = site.client.get(
        site.url + "/video",
        params={"request_id": shown["request"]["request_id"]},
        headers={"Range": "bytes=2-4"},
    )
    assert (watched.status_code, watched.content) == (206, b"234")
    done = site.send("approve", publish_at="2099-12-25T09:00:00+09:00").json()
    assert (done["status"], done["request"]) == ("PUBLISHED", None)
    with open_run(run_id) as saver:
        saved = site.run.app.builder.compile(checkpointer=saver).get_state(
            {"configurable": {"thread_id": run_id}}
        )
    assert "S01" in site.run.calls
    assert saved.values["reviewer_id"] == "u1"
    assert saved.values["publish_at"] == "2099-12-25T00:00:00+00:00"


@needs_db
@pytest.mark.parametrize(
    ("video", "decision", "values", "error"),
    [
        ({}, "discard", {"feedback": "이유"}, "권한"),
        ({}, "approve", {"publish_at": "2020-01-01T09:00:00+09:00"}, "미래 시각"),
        ({"qc": False}, "approve", {}, "품질 검사"),
    ],
)
def test_refused_answer_is_not_reported_as_done(
    run_id: str,
    tmp_path: Path,
    video: dict[str, object],
    decision: str,
    values: dict[str, object],
    error: str,
) -> None:
    site = Site(run_id, tmp_path / "v.mp4", video=video)
    asked = site.request()["request_id"]
    after = site.send(decision, **values).json()["request"]
    assert after["request_id"] == asked
    assert error in after["error"]
    assert site.run.calls == []


@needs_db
def test_admin_sends_it_back_and_the_old_request_is_refused(run_id: str, tmp_path: Path) -> None:
    site = Site(run_id, tmp_path / "v.mp4")
    site.login("ADMIN")
    old = site.request()["request_id"]
    after = site.send("redo_video", feedback="자막이 잘려요").json()["request"]
    assert after["request_id"] != old
    body = {"request_id": old, "decision": "approve"}
    assert site.client.post(site.url, json=body).status_code == 409
    params = {"request_id": old}
    assert site.client.get(site.url + "/video", params=params).status_code == 409
    assert "S01" not in site.run.calls


@needs_db
def test_changed_or_missing_file_is_not_shown(run_id: str, tmp_path: Path) -> None:
    preview = tmp_path / "v.mp4"
    site = Site(run_id, preview)
    params = {"request_id": site.request()["request_id"]}
    preview.write_bytes(b"other")
    assert site.client.get(site.url + "/video", params=params).status_code == 409
    preview.unlink()
    assert site.client.get(site.url + "/video", params=params).status_code == 404


@needs_db
@pytest.mark.parametrize("status", [404, 409])
@pytest.mark.parametrize("watch", [False, True])
def test_approval_rechecks_the_preview(
    run_id: str, tmp_path: Path, status: int, watch: bool
) -> None:
    preview = tmp_path / "v.mp4"
    site = Site(run_id, preview)
    request = site.request()["request_id"]
    if watch:
        assert (
            site.client.get(site.url + "/video", params={"request_id": request}).status_code == 200
        )
    if status == 404:
        preview.unlink()
    else:
        preview.write_bytes(b"other")
    response = site.client.post(site.url, json={"request_id": request, "decision": "approve"})
    assert response.status_code == status
    assert site.request()["request_id"] == request
    with open_run(run_id) as saver:
        state = (
            site.run.app.builder.compile(checkpointer=saver)
            .get_state({"configurable": {"thread_id": run_id}})
            .values
        )
    assert not any(a["stage"] == "H02" for a in state.get("answers", []))
    assert not state.get("approval_digest")
    assert videos.reviews(run_id) == []
    assert "S01" not in site.run.calls
    site.login("ADMIN")
    assert site.send("redo_video", feedback="파일 오류").json()["request"]["request_id"] != request
    assert "M03" in site.run.calls and "S01" not in site.run.calls


@needs_db
def test_pending_answer_is_not_an_approval(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(run_id, tmp_path / "v.mp4")
    asked = site.request()["request_id"]
    original = PostgresSaver.put
    failed = Event()

    def fail_after_answer(self: PostgresSaver, config: Any, checkpoint: Any, *rest: Any) -> Any:
        if checkpoint["channel_values"].get("answers"):
            failed.set()
            raise OSError("checkpoint interrupted")
        return original(self, config, checkpoint, *rest)

    monkeypatch.setattr(PostgresSaver, "put", fail_after_answer)
    response = site.send("approve")
    assert failed.is_set()
    with open_run(run_id) as saver:
        graph = site.run.app.builder.compile(checkpointer=saver)
        latest = graph.get_state({"configurable": {"thread_id": run_id}})
        saved = graph.get_state(latest.config)
    assert latest.values.get("answers") and not saved.values.get("answers")
    assert response.status_code == 409 or response.json()["request"]["request_id"] == asked


@needs_db
def test_long_work_goes_on_after_the_reply(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(waiting, "WAIT_SECONDS", 1)
    go = Event()

    def save(s: Any) -> Any:
        assert go.wait(20)
        raise FatalError("저장하지 못함")

    site = Site(run_id, tmp_path / "v.mp4", S01=save)
    try:
        assert site.send("approve").json()["working"] is True
        # 보는 사람은 돌고 있는 실행을 막지 않고, 실행도 보는 것을 막지 않는다
        assert site.client.get(site.url).json()["working"] is True
    finally:
        go.set()
    for _ in range(100):
        if not (found := site.client.get(site.url).json())["working"]:
            break
    assert (found["status"], found["request"]) == ("FAILED", None)


@needs_db
def test_loser_of_two_answers_is_told(run_id: str, tmp_path: Path) -> None:
    saving, go = Event(), Event()

    def save(s: Any) -> Any:
        saving.set()
        assert go.wait(20)
        return {"drive_file_id": "drive"}

    site = Site(run_id, tmp_path / "v.mp4", S01=save)
    asked = site.request()["request_id"]
    with open_run(run_id):  # 먼저 답한 사람이 실행을 잡고 있다
        assert site.send("approve").status_code == 409
    assert site.run.calls == []
    first = Thread(target=site.send, args=("approve",))
    first.start()
    try:
        assert saving.wait(20)
        site.sessions[run_id] = User("u2", "u2@x", "ADMIN", None, "나")
        body = {"request_id": asked, "decision": "discard", "feedback": "이유"}
        assert site.client.post(site.url, json=body).status_code == 409
    finally:
        go.set()
        first.join()


@needs_db
def test_record_without_a_saved_run_does_not_hide_the_others(
    run_id: str, made_runs: list[str], tmp_path: Path
) -> None:
    site = Site(run_id, tmp_path / "v.mp4")
    made_runs.append(run_id + "_lost")
    run_records.set_status(run_id + "_lost", "PENDING_APPROVAL")
    found = site.client.get("/reviews")
    assert found.status_code == 200
    assert run_id in [row["run_id"] for row in found.json()]


@needs_db
def test_unknown_run_and_extra_fields(run_id: str, tmp_path: Path) -> None:
    site = Site(run_id, tmp_path / "v.mp4")
    assert site.client.get("/reviews/none").status_code == 404
    assert site.send("approve", role="ADMIN").status_code == 422
    assert site.send("approve", reviewer_id="other").status_code == 422


@needs_db
def test_same_user_in_two_tabs_gets_conflict(
    tmp_path: Path, run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(run_id, tmp_path / "v.mp4")
    first, second = (
        "2099-12-25T09:00:00+09:00",
        "2099-12-25T10:00:00+09:00",
    )
    request_id = site.request()["request_id"]
    original = waiting.Waiting.asked
    other: list[int] = []

    def overlap(
        self: waiting.Waiting, key: str, asked: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        # 먼저 연 탭이 요청을 읽은 직후, 다른 탭이 같은 계정으로 먼저 저장한다.
        snapshot = original(self, key, asked)
        monkeypatch.setattr(waiting.Waiting, "asked", original)
        body = {"request_id": request_id, "decision": "approve", "publish_at": first}
        other.append(site.client.post(site.url, json=body).status_code)
        return snapshot

    monkeypatch.setattr(waiting.Waiting, "asked", overlap)
    body = {"request_id": request_id, "decision": "approve", "publish_at": second}
    assert site.client.post(site.url, json=body).status_code == 409
    assert other == [200]
    assert site.run.calls.count("S01") == 1
    (saved,) = videos.reviews(run_id)
    assert saved.request and saved.request.publish_at == "2099-12-25T00:00:00+00:00"


@needs_db
@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("approve", [False, True])
def test_recheck_after_hash(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, approve: bool
) -> None:
    site = Site(run_id, tmp_path / "v.mp4")
    request = site.request()["request_id"]
    original = Path.open

    def open_file(path: Path, *args: Any, **kwargs: Any) -> Any:
        file = original(path, *args, **kwargs)
        if path == tmp_path / "v.mp4":
            if status == 401:
                del site.sessions[run_id]
            else:
                site.login(None)
        return file

    monkeypatch.setattr(Path, "open", open_file)
    if approve:
        response = site.send("approve")
    else:
        response = site.client.get(site.url + "/video", params={"request_id": request})
    assert response.status_code == status
    assert b"0123456789" not in response.content
    site.login("USER")
    assert site.request()["request_id"] == request
    assert videos.reviews(run_id) == []
    assert not site.run.calls


@needs_db
@pytest.mark.parametrize("single", [True, False])
@pytest.mark.parametrize("status", [401, 403])
def test_revoke_during_read(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, single: bool, status: int
) -> None:
    site = Site(run_id, tmp_path / "v.mp4")
    original = waiting.Waiting._view

    def change(self: waiting.Waiting, saver: Any, key: str) -> Any:
        result = original(self, saver, key)
        if status == 401:
            site.sessions.pop(run_id, None)
        else:
            site.login(None)
        return result

    monkeypatch.setattr(waiting.Waiting, "_view", change)
    response = site.client.get(site.url if single else "/reviews")
    assert response.status_code == status
    assert run_id not in response.text


@needs_db
@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("after_read", [False, True])
def test_revoke_inside_run_lock(
    run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, after_read: bool
) -> None:
    site = Site(run_id, tmp_path / "v.mp4")
    request = site.request()["request_id"]
    original = open_run
    saved = runs._saved
    entered = []

    def revoke(key: str) -> None:
        entered.append(key)
        if status == 401:
            del site.sessions[run_id]
        else:
            site.login(None)

    @contextmanager
    def locked(key: str) -> Iterator[Any]:
        with original(key) as saver:
            if not after_read:
                revoke(key)
            yield saver

    def read(graph: Any, config: Any, key: str) -> Any:
        snapshot = saved(graph, config, key)
        if after_read:
            revoke(key)
        return snapshot

    monkeypatch.setattr(runs, "_saved", read)
    monkeypatch.setattr(runs, "open_run", locked)
    assert site.send("approve").status_code == status
    assert entered == [run_id]
    site.login("USER")
    assert videos.reviews(run_id) == []
    assert not site.run.calls

    with open_run(run_id) as saver:
        graph = site.run.app.builder.compile(checkpointer=saver)
        state = graph.get_state({"configurable": {"thread_id": run_id}})
    assert not any(answer["stage"] == "H02" for answer in state.values.get("answers", []))

    assert site.request()["request_id"] == request
