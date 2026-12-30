"""콘티 고르기 API를 실제 DB로 확인한다. 노드와 저장한 콘티는 가짜다. 시험용 DB는 CI에만 있다."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_graph import Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다

from adapters import migrate, storyboards, users
from adapters.checkpoint import open_run
from adapters.users import Role, User
from common.exception_handlers import register_exception_handlers
from common.exceptions import RetryableError
from reelforge import runs, waiting
from reelforge.auth import COOKIE
from reelforge.runs import start
from reelforge.selection_api import selection_router
from reelforge.storyboard_node import FoundBody

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


class Quiet:
    def send(self, text: str) -> None:
        pass


def body(row: Any) -> FoundBody:
    if row.candidate_id == "c":
        raise RetryableError("비공개 문구")
    scene = {"scene_id": "s1", "narration": "말", "subtitle": "자막", "screen": "화면"}
    board = {"speaker_id": "ieum", "title": row.candidate_id, "caption": "글"}
    return FoundBody("file", {**board, "scenes": [{**scene, "visual": {}}], "content_sha256": "x"})


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(users, "find", lambda token: Site.sessions.get(token))
    yield
    Site.sessions.clear()


class Site:
    sessions: dict[str, User] = {}

    def __init__(self, run_id: str, run: Run, reader: Any = body) -> None:
        self.run_id = run_id
        self.run, self.url = run, f"/admin/selections/{run_id}"
        self.app = FastAPI()
        register_exception_handlers(self.app)

        def build(saver: Any) -> Any:
            return run.app.builder.compile(checkpointer=saver)

        self.app.include_router(selection_router(build, Quiet(), reader))
        first = {"dedup_key": run_id, "config_rev": "1", "topic_id": "t", "source_refs": ["s"]}
        start({"run_id": run_id, **first}, build, Quiet())  # type: ignore[typeddict-item]
        run.calls.clear()
        self.client = TestClient(self.app)
        self.login("ADMIN")

    def login(self, role: Role) -> None:
        self.client.cookies.set(COOKIE, self.run_id)
        self.sessions[self.run_id] = User("u1", "u1@x.test", role, None, "유")

    def request(self) -> dict[str, Any]:
        found: dict[str, Any] = self.client.get(self.url).json()["request"]
        return found

    def send(self, decision: str, **values: object) -> Any:
        said = {"request_id": self.request()["request_id"], "decision": decision, **values}
        return self.client.post(self.url, json=said)


@pytest.fixture
def run_id(sessions: None, made_runs: list[str], monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    finding = {
        "location": {"field": "narration", "scene_id": "s1"},
        "description": "근거가 약함",
        "suggestion": "예시 추가",
        "evidence_refs": ["TIL-DOC-001@1#1"],
    }
    monkeypatch.setattr(
        storyboards,
        "read",
        lambda id_, version: SimpleNamespace(
            candidate_id=id_,
            version=version,
            release="UNKNOWN",
            status="STORED",
            drive_file_id="file",
            til_version="v",
            content_sha256="x",
        ),
    )
    monkeypatch.setattr(
        storyboards, "read_evaluation", lambda id_: SimpleNamespace(findings=[finding])
    )
    monkeypatch.setattr(
        storyboards, "latest_evaluation", lambda *_: SimpleNamespace(evaluation_id="new")
    )
    migrate.run()
    name = "select_" + os.urandom(4).hex()
    made_runs.append(name)
    yield name
    with open_run(name) as saver:
        saver.delete_thread(name)


def test_admin_compares_and_picks_one(run_id: str) -> None:
    site = Site(run_id, Run((80, 80, 59)))
    listed = [row for row in site.client.get("/admin/selections").json() if row["run_id"] == run_id]
    (asked,) = [row["request"] for row in listed]
    assert (asked["choices"], asked["override"]) == (["a@1", "b@1"], False)
    params = {"request_id": asked["request_id"]}
    a, b, c = site.client.get(site.url + "/storyboards", params=params).json()
    assert a["release_reason"] == "EVALUATION_CHANGED"
    assert c["release_reason"] == "UNVERIFIED"
    assert (a["key"], a["score"], a["board"]["title"]) == ("a@1", 80, "a")
    assert a["board"]["scenes"] == [
        {"scene_id": "s1", "narration": "말", "subtitle": "자막", "screen": "화면"}
    ]
    assert a["findings"] == [
        {"scene_id": "s1", "description": "근거가 약함", "suggestion": "예시 추가"}
    ]
    # 한 편을 못 읽어도 나머지를 보여 주고, 못 읽은 것은 비워 둔다
    assert (b["board"]["title"], c["key"].partition("@")[0], c["board"]) == ("b", "c", None)
    done = site.send("select", selected_id="b@1").json()
    assert (done["status"], done["request"]) == ("PENDING_APPROVAL", None)
    assert site.run.calls == ["M01", "M02", "M03"]
    assert site.client.get(site.url + "/storyboards", params=params).status_code == 409


def test_member_cannot_see_or_answer(run_id: str) -> None:
    site = Site(run_id, Run((80, 80, 59)))
    said = {"request_id": site.request()["request_id"], "decision": "discard"}
    site.login("USER")
    assert site.client.get("/admin/selections").status_code == 403
    assert site.client.get(site.url).status_code == 403
    params = {"request_id": said["request_id"]}
    assert site.client.get(site.url + "/storyboards", params=params).status_code == 403
    assert site.client.post(site.url, json=said).status_code == 403
    assert site.run.calls == []


def test_low_score_needs_a_reason_and_is_not_produced(run_id: str) -> None:
    site = Site(run_id, Run((59, 58, 57), 59))
    asked = site.request()
    assert (asked["choices"], asked["override"]) == (["m@1"], True)
    refused = site.send("select", selected_id="m@1").json()["request"]
    assert refused["request_id"] == asked["request_id"]
    assert "이유가 필요" in refused["error"]
    done = site.send("select", selected_id="m@1", feedback="시연에 필요해요").json()
    assert (done["status"], done["request"]) == ("HELD", None)
    assert site.run.calls == []


def test_someone_elses_earlier_answer_is_not_taken_for_mine(run_id: str) -> None:
    """전에 같은 사람이 같은 답을 했어도, 이번 답이 버려졌으면 알린다."""
    site = Site(run_id, Run((80, 80, 59)))
    first = site.request()["request_id"]
    again = site.send("regenerate").json()["request"]
    assert again["request_id"] != first
    with open_run(run_id):
        assert site.send("regenerate").status_code == 409


def test_same_user_in_two_tabs_gets_conflict(run_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    site = Site(run_id, Run((80, 80, 59)))
    first, second = "a@1", "b@1"
    request_id = site.request()["request_id"]
    original = waiting.Waiting.asked
    other: list[int] = []

    def overlap(
        self: waiting.Waiting, key: str, asked: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        # 먼저 연 탭이 요청을 읽은 직후, 다른 탭이 같은 계정으로 먼저 저장한다.
        snapshot = original(self, key, asked)
        monkeypatch.setattr(waiting.Waiting, "asked", original)
        body = {"request_id": request_id, "decision": "select", "selected_id": first}
        other.append(site.client.post(site.url, json=body).status_code)
        return snapshot

    monkeypatch.setattr(waiting.Waiting, "asked", overlap)
    body = {"request_id": request_id, "decision": "select", "selected_id": second}
    assert site.client.post(site.url, json=body).status_code == 409
    assert other == [200]
    assert site.run.calls.count("M01") == 1
    with open_run(run_id) as saver:
        state = (
            site.run.app.builder.compile(checkpointer=saver)
            .get_state({"configurable": {"thread_id": run_id}})
            .values
        )
    assert state["answers"][-1]["target"] == first


@pytest.mark.parametrize("status", [401, 403, 409])
def test_recheck_after_storyboard_read(
    run_id: str, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    site = Site(run_id, Run((80, 80, 59)))
    request = site.request()["request_id"]
    original = storyboards.read

    def read(*args: Any) -> Any:
        row = original(*args)
        monkeypatch.setattr(storyboards, "read", original)
        if status == 401:
            del site.sessions[run_id]
        elif status == 403:
            site.login("USER")
        else:
            assert site.send("select", selected_id="a@1").status_code == 200
        return row

    monkeypatch.setattr(storyboards, "read", read)
    response = site.client.get(site.url + "/storyboards", params={"request_id": request})
    assert response.status_code == status
    assert "a@1" not in response.text
    if status != 409:
        assert not site.run.calls
        site.login("ADMIN")
        assert site.request()["request_id"] == request


@pytest.mark.parametrize("status", [401, 403])
def test_recheck_before_selection(
    run_id: str, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    site = Site(run_id, Run((80, 80, 59)))
    request = site.request()["request_id"]
    original = waiting.Waiting.asked

    def revoke(self: waiting.Waiting, run_id: str, request_id: str) -> Any:
        result = original(self, run_id, request_id)
        monkeypatch.setattr(waiting.Waiting, "asked", original)
        if status == 401:
            del site.sessions[run_id]
        else:
            site.login("USER")
        return result

    monkeypatch.setattr(waiting.Waiting, "asked", revoke)
    assert site.send("select", selected_id="a@1").status_code == status
    site.login("ADMIN")
    assert site.request()["request_id"] == request
    assert not site.run.calls


@pytest.mark.parametrize("single", [True, False])
@pytest.mark.parametrize("status", [401, 403])
def test_revoke_during_read(
    run_id: str, monkeypatch: pytest.MonkeyPatch, single: bool, status: int
) -> None:
    site = Site(run_id, Run((80, 80, 59)))
    original = waiting.Waiting._view

    def change(self: waiting.Waiting, saver: Any, key: str) -> Any:
        result = original(self, saver, key)
        if status == 401:
            site.sessions.pop(run_id, None)
        else:
            site.login("USER")
        return result

    monkeypatch.setattr(waiting.Waiting, "_view", change)
    response = site.client.get(site.url if single else "/admin/selections")
    assert response.status_code == status
    assert run_id not in response.text


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("after_read", [False, True])
def test_revoke_inside_run_lock(
    run_id: str, monkeypatch: pytest.MonkeyPatch, status: int, after_read: bool
) -> None:
    site = Site(run_id, Run((80, 80, 59)))
    request = site.request()["request_id"]
    original = open_run
    saved = runs._saved
    entered = []

    def revoke(key: str) -> None:
        entered.append(key)
        if status == 401:
            del site.sessions[run_id]
        else:
            site.login("USER")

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
    assert site.send("select", selected_id="a@1").status_code == status
    assert entered == [run_id]
    site.login("ADMIN")
    assert not site.run.calls

    with open_run(run_id) as saver:
        graph = site.run.app.builder.compile(checkpointer=saver)
        state = graph.get_state({"configurable": {"thread_id": run_id}})
    assert not any(answer["stage"] == "H01" for answer in state.values.get("answers", []))

    assert site.request()["request_id"] == request


def test_read_only_mismatch(run_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from adapters import resources
    from adapters.storyboard_bodies import StoryboardBodies
    from ports.files import FileStore

    files = Mock(spec=FileStore)
    files.read_document.side_effect = [b"private", RetryableError("private"), b"private"]
    work = SimpleNamespace(
        status="DONE",
        in_progress=False,
        external_id="file",
        parent_id="folder",
        content_hash="different",
    )
    monkeypatch.setattr(resources, "read", lambda _: work)
    site = Site(run_id, Run((80, 80, 59)), StoryboardBodies(files, "folder").find_body)
    params = {"request_id": site.request()["request_id"]}
    response = site.client.get(site.url + "/storyboards", params=params)
    assert response.status_code == 200
    assert "private" not in response.text
    assert [row["release_reason"] for row in response.json()] == [
        "RECORD_MISMATCH",
        "UNVERIFIED",
        "RECORD_MISMATCH",
    ]
