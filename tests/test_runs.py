"""실제 제작 그래프를 DB에 저장하고 다른 프로세스에서 이어 간다. 시험용 DB는 CI에만 있다."""

import hashlib
import json
import os
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from multiprocessing import get_context
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from typing import Any, cast
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from test_graph import Run, checked  # type: ignore[import-not-found]  # tests는 패키지가 아니다

from adapters import migrate, resources, run_records, save_once, slack, users, videos
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from reelforge.auth import COOKIE, current_admin
from reelforge.graph import run_status
from reelforge.runs import Build, StaleAnswerError, _approved, answer, proceed, start
from reelforge.server import ORIGIN, create_app
from reelforge.state import Input, State

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


@contextmanager
def reviewable(run_id: str) -> Iterator[None]:
    """영상 검수를 남길 때 가리키는 검수자와 콘티. test_graph의 가짜 노드가 쓰는 이름이다."""
    run_records.set_status(run_id, "DRAFT")
    with connect() as conn:
        conn.execute("insert into users (user_id, email, google_sub) values ('u1', 'u1@x.y', 'u1')")
        conn.execute(
            "insert into storyboard_candidates (candidate_id, run_id, speaker_id)"
            " select id, %s, id from unnest(array['a', 'b', 'c', 'm']) id",
            (run_id,),
        )
        conn.execute(
            "insert into storyboard_versions (candidate_id, version, content_sha256, status,"
            " til_version) select candidate_id, version, %s, 'RESERVED', 'til@1'"
            " from storyboard_candidates, generate_series(1, 3) version where run_id = %s",
            ("c" * 64, run_id),
        )
    yield
    with connect() as conn:
        for table in ("publications", "review_records", "videos"):
            conn.execute(f"delete from {table} where run_id = %s", (run_id,))
        conn.execute("delete from storyboard_versions where candidate_id in ('a', 'b', 'c', 'm')")
        conn.execute("delete from storyboard_candidates where run_id = %s", (run_id,))
        conn.execute("delete from users where user_id = 'u1'")


@pytest.fixture
def run_id(made_runs: list[str]) -> Iterator[str]:
    migrate.run()
    name = "bef66_" + os.urandom(4).hex()
    made_runs += [name, name + "_other"]
    with reviewable(name):
        yield name
    for each in (name, name + "_other"):
        with open_run(each) as saver:
            saver.delete_thread(each)


def first(run_id: str) -> Input:
    return {
        "run_id": run_id,
        "dedup_key": run_id,
        "config_rev": "1",
        "topic_id": "topic",
        "source_refs": ["source"],
    }


class Quiet:
    def send(self, text: str) -> None:
        pass


class Recorder:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, text: str) -> None:
        self.sent.append(text)


QUIET = Quiet()


def _workflow_row(run_id: str) -> Any:
    with connect() as conn:
        return conn.execute(
            "select run_id, thread_id, status, updated_at from workflow_runs where run_id = %s",
            (run_id,),
        ).fetchone()


def _saved_state(run_id: str, run: Any) -> Any:
    with open_run(run_id) as saver:
        return on_db(run)(saver).get_state({"configurable": {"thread_id": run_id}})


def on_db(run: Any) -> Build:
    return lambda saver: run.app.builder.compile(checkpointer=saver)


def reply(snapshot: Any, **values: object) -> dict[str, object]:
    request = snapshot.interrupts[0].value["request_id"]
    return {"request_id": request, "reviewer_id": "u1", "role": "ADMIN", **values}


def _child(
    run_id: str, scores: tuple[int, int, int], stops_in: str, error: Exception | None
) -> None:
    def stop(s: Any) -> Any:
        if error:
            raise error
        os._exit(9)

    try:
        start(first(run_id), on_db(Run(scores, **({stops_in: stop} if stops_in else {}))), QUIET)
    except Exception:
        os._exit(9)
    os._exit(0)


def in_another_process(
    run_id: str,
    scores: tuple[int, int, int],
    stops_in: str = "",
    error: Exception | None = None,
) -> None:
    child = get_context("spawn").Process(target=_child, args=(run_id, scores, stops_in, error))
    child.start()
    child.join(30)
    assert child.exitcode == (9 if stops_in else 0)


def when_free(work: Callable[[], Any]) -> Any:
    """꺼진 프로세스의 잠금은 DB가 연결이 끊긴 것을 알아챈 뒤 풀린다."""
    limit = monotonic() + 10
    while True:
        try:
            return work()
        except RetryableError:
            if monotonic() > limit:
                raise
            sleep(0.05)


def test_people_answer_after_a_restart(run_id: str) -> None:
    in_another_process(run_id, (80, 80, 59))
    run = Run((80, 80, 59))
    waiting = when_free(lambda: proceed(run_id, on_db(run), QUIET))
    assert (run_status(waiting), run.calls) == ("PENDING_SELECT", [])
    chosen = answer(run_id, reply(waiting, decision="select", selected_id="b@1"), on_db(run), QUIET)
    assert (run_status(chosen), run.calls) == ("PENDING_APPROVAL", ["M01", "M02", "M03"])
    after = Run((80, 80, 59))
    done = answer(run_id, reply(chosen, decision="approve"), on_db(after), QUIET)
    assert (run_status(done), done.values["selected_id"]) == ("PUBLISHED", "b@1")
    assert after.calls == ["S01", "S02", "B01", "V01", "F01"]


@pytest.mark.parametrize("dies_in", ["A01", "M02"])
def test_killed_run_continues_from_the_stopped_step(run_id: str, dies_in: str) -> None:
    in_another_process(run_id, (80, 59, 58), dies_in)
    run = Run((80, 59, 58))
    snapshot = when_free(lambda: proceed(run_id, on_db(run), QUIET))
    assert run_status(snapshot) == "PENDING_APPROVAL"
    assert run.calls[0] == dies_in
    assert run.calls[-1] == "M03"


def test_each_step_is_saved_before_the_next_one_starts(run_id: str) -> None:
    seen: list[object] = []

    def render_images(s: Any) -> Any:
        with connect() as conn:
            query = (
                "select checkpoint->'channel_versions' ? 'audio_refs' from checkpoints"
                " where thread_id = %s order by checkpoint_id desc limit 1"
            )
            seen.append(conn.execute(query, (run_id,)).fetchone())
        return {"visual_refs": ["visual"]}

    start(first(run_id), on_db(Run(M02=render_images)), QUIET)
    assert seen == [(True,)]


def test_missing_run_is_refused(run_id: str) -> None:
    run = Run()
    with pytest.raises(FatalError, match="저장된 실행이 없습니다"):
        proceed(run_id, on_db(run), QUIET)
    with pytest.raises(FatalError, match="저장된 실행이 없습니다"):
        answer(run_id, {"request_id": "x"}, on_db(run), QUIET)
    assert run.calls == []


def test_state_of_another_run_is_refused(run_id: str) -> None:
    run = Run()
    with open_run(run_id) as saver:
        on_db(run)(saver).invoke(
            cast(State, first("someone-else")), {"configurable": {"thread_id": run_id}}
        )
    run.calls.clear()
    with pytest.raises(FatalError, match="다른 실행"):
        proceed(run_id, on_db(run), QUIET)
    assert run.calls == []


def test_answer_for_another_run_changes_neither(run_id: str) -> None:
    run, other = Run(), Run()
    mine = start(first(run_id), on_db(run), QUIET)
    theirs = start(first(run_id + "_other"), on_db(other), QUIET)
    run.calls.clear()
    other.calls.clear()
    with pytest.raises(FatalError, match="기다리는 요청"):
        answer(run_id, reply(theirs, decision="approve"), on_db(run), QUIET)
    assert proceed(run_id, on_db(run), QUIET).config == mine.config
    assert proceed(run_id + "_other", on_db(other), QUIET).config == theirs.config
    assert run.calls == other.calls == []


def test_answer_for_wrong_stage_does_not_resume(run_id: str) -> None:
    run = Run()
    waiting = start(first(run_id), on_db(run), QUIET)
    run.calls.clear()
    with pytest.raises(FatalError, match="기다리는 요청"):
        answer(
            run_id,
            reply(waiting, decision="approve"),
            on_db(run),
            QUIET,
            expected_stage="H00",
        )
    assert run.calls == []


def test_adoption_http_wrong_stage_does_not_run_cleanup(run_id: str) -> None:
    run, notifier = Run(), Recorder()
    waiting = start(first(run_id), on_db(run), notifier)
    assert waiting.interrupts[0].value["stage"] == "H02"
    with connect() as conn:
        deleted = conn.execute(
            "delete from execution_events where run_id = %s and status = 'NOTIFIED'",
            (run_id,),
        )
        assert deleted.rowcount >= 1
    run.calls.clear()
    row = _workflow_row(run_id)
    events = run_records.read(run_id)
    reviews = videos.reviews(run_id)
    before = _saved_state(run_id, run)
    sent = notifier.sent.copy()

    app = create_app(adoption=(on_db(run), notifier))
    app.dependency_overrides[current_admin] = lambda: "u1"
    client = TestClient(app, base_url=ORIGIN)
    response = client.post(
        f"/admin/til-adoptions/{run_id}",
        json={"request_id": waiting.interrupts[0].value["request_id"], "decision": "approve"},
    )
    assert response.status_code == 409
    assert run.calls == []
    assert _saved_state(run_id, run) == before
    assert videos.reviews(run_id) == reviews
    assert run_records.read(run_id) == events
    assert _workflow_row(run_id) == row
    assert notifier.sent == sent


def test_adoption_http_on_discarded_run_skips_review_and_notice_cleanup(
    run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, notifier = Run(), Recorder()
    waiting = start(first(run_id), on_db(run), notifier)
    assert waiting.interrupts[0].value["stage"] == "H02"
    with monkeypatch.context() as patch:
        patch.setattr(videos, "add_review", Mock(side_effect=RetryableError("interrupted write")))
        discarded = answer(
            run_id,
            reply(waiting, decision="discard", feedback="폐기 사유"),
            on_db(run),
            notifier,
        )
    assert run_status(discarded) == "DISCARDED"
    assert videos.reviews(run_id) == []
    run.calls.clear()
    row = _workflow_row(run_id)
    events = run_records.read(run_id)
    before = _saved_state(run_id, run)
    sent = notifier.sent.copy()

    app = create_app(adoption=(on_db(run), notifier))
    app.dependency_overrides[current_admin] = lambda: "u1"
    client = TestClient(app, base_url=ORIGIN)
    stale = {"request_id": waiting.interrupts[0].value["request_id"], "decision": "approve"}
    assert client.post(f"/admin/til-adoptions/{run_id}", json=stale).status_code == 409
    with pytest.raises(StaleAnswerError, match="기다리는 요청"):
        answer(
            run_id,
            reply(waiting, decision="approve"),
            on_db(run),
            notifier,
            expected_stage="H00",
        )
    assert run.calls == []
    assert videos.reviews(run_id) == []
    assert _saved_state(run_id, run) == before
    assert run_records.read(run_id) == events
    assert _workflow_row(run_id) == row
    assert notifier.sent == sent

    repaired = proceed(run_id, on_db(run), notifier)
    assert run_status(repaired) == "DISCARDED"
    assert len(videos.reviews(run_id)) == 1
    assert videos.reviews(run_id)[0].decision == "discard"


@pytest.mark.parametrize(
    ("decision", "expected"), [("approve", "PENDING_APPROVAL"), ("reject", "DISCARDED")]
)
def test_adoption_http_answer_resumes_saved_run(
    run_id: str, monkeypatch: pytest.MonkeyPatch, decision: str, expected: str
) -> None:
    """HTTP부터 체크포인트 재개까지. 근거 검증과 채택 저장은 test_adoption_node가 확인한다."""
    saved: list[object] = []

    def check(state: State) -> Any:
        return checked(
            "ADOPTED" if state.get("answers") and decision == "approve" else "ASK", "확인 필요"
        )

    run = Run(check_adoption=check, save_adoption=saved.append)
    waiting = start(first(run_id), on_db(run), QUIET)
    assert waiting.interrupts[0].value["stage"] == "H00"
    run.calls.clear()
    admin = users.User("u1", "u1@x.y", "ADMIN", None, None)
    monkeypatch.setattr(users, "find", {"admin-token": admin}.get)
    app = create_app(adoption=(on_db(run), QUIET))
    client = TestClient(app, base_url=ORIGIN, cookies={COOKIE: "admin-token"})
    path = f"/admin/til-adoptions/{run_id}"
    body = {"request_id": waiting.interrupts[0].value["request_id"], "decision": decision}
    if decision == "reject":
        body["feedback"] = "근거가 부족함"
    response = client.post(path, json=body)
    assert response.status_code == 200
    assert response.json() == {"run_status": expected}
    assert len(saved) == 1
    if decision == "reject":
        assert run.calls == []
    else:
        assert "P04" in run.calls
    assert client.post(path, json=body).status_code == 409
    assert client.post(path, json={**body, "request_id": "wrong"}).status_code == 409


@pytest.mark.parametrize("case", ["waiting", "failed", "start_error"])
def test_adoption_outcome_before_notice(
    run_id: str, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from common.notifications import Alert
    from reelforge import waiting

    monkeypatch.setattr(waiting, "WAIT_SECONDS", 3)
    sending, release = Event(), Event()
    saved: list[object] = []

    def send(text: str) -> None:
        if not text.startswith((Alert.CHECK_VIDEO, Alert.FAILED)):
            return
        sending.set()
        assert release.wait(10)

    def write(state: State) -> Any:
        if case == "failed":
            raise RetryableError("generation")
        return {"phase": "GENERAL", "expected": ["a@1", "b@1", "c@1"]}

    run = Run(
        check_adoption=lambda s: checked("ADOPTED" if s.get("answers") else "ASK", "확인 필요"),
        save_adoption=saved.append,
        P04=write,
    )
    build = on_db(run)
    asked = start(first(run_id), build, QUIET).interrupts[0].value
    started = run_records.started

    def record(key: str, node: str, status: str) -> None:
        if case == "start_error" and node == "P04":
            raise RetryableError("record")
        started(key, node, status)

    monkeypatch.setattr(run_records, "started", record)
    admin = users.User("u1", "u1@x.y", "ADMIN", None, None)
    monkeypatch.setattr(users, "find", {"admin-token": admin}.get)
    app = create_app(adoption=(build, Mock(send=send)))
    body = {"request_id": asked["request_id"], "decision": "approve"}
    with (
        TestClient(app, base_url=ORIGIN, cookies={COOKIE: "admin-token"}) as client,
        ThreadPoolExecutor(1) as pool,
    ):
        pending = pool.submit(client.post, f"/admin/til-adoptions/{run_id}", json=body)
        try:
            if case != "start_error":
                assert sending.wait(5)
            response = pending.result(timeout=5)
            assert response.status_code == 200
            if case == "waiting":
                assert response.json() == {"run_status": "PENDING_APPROVAL"}
            else:
                assert response.json() == {
                    "run_status": "FAILED",
                    "working": False,
                    "adoption_saved": True,
                }
        finally:
            release.set()
    if case == "start_error":
        assert "P04" not in run.calls
        monkeypatch.setattr(run_records, "started", started)
        resumed = proceed(run_id, build, QUIET)
        assert resumed.interrupts[0].value["stage"] == "H02"
        assert len(resumed.values["answers"]) == len(saved) == run.calls.count("P04") == 1


def test_adoption_ack_waits_for_save_but_not_generation(
    run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters import run_views
    from reelforge import waiting

    monkeypatch.setattr(waiting, "WAIT_SECONDS", 0.05)
    saving, commit, writing, release = Event(), Event(), Event(), Event()
    saved: list[object] = []

    def save(target: object) -> None:
        saving.set()
        assert commit.wait(15)
        saved.append(target)

    def write(state: State) -> Any:
        writing.set()
        assert release.wait(15)
        return {"phase": "GENERAL", "expected": ["a@1", "b@1", "c@1"]}

    run = Run(
        check_adoption=lambda s: checked("ADOPTED" if s.get("answers") else "ASK", "확인 필요"),
        save_adoption=save,
        P04=write,
    )
    build = on_db(run)
    asked = start(first(run_id), build, QUIET).interrupts[0].value
    admin = users.User("u1", "u1@x.y", "ADMIN", None, None)
    monkeypatch.setattr(users, "find", {"admin-token": admin}.get)
    path = f"/admin/til-adoptions/{run_id}"
    body = {"request_id": asked["request_id"], "decision": "approve"}
    app = create_app(adoption=(build, QUIET))
    with (
        TestClient(app, base_url=ORIGIN, cookies={COOKIE: "admin-token"}) as client,
        ThreadPoolExecutor(1) as pool,
    ):
        pending = pool.submit(client.post, path, json=body)
        try:
            assert saving.wait(5)
            assert not writing.wait(0.15) and not pending.done()
            commit.set()
            assert writing.wait(5)
            response = pending.result(timeout=2)
            assert response.status_code == 200
            assert response.json() == {
                "run_status": "DRAFT",
                "adoption_saved": True,
                "working": True,
            }
            with run_views.open_to_read() as saver:
                graph = build(saver)
                latest = graph.get_state({"configurable": {"thread_id": run_id}})
                pinned = graph.get_state(latest.config)
            assert pinned.next == ("P04",) and pinned.values["til_adoption"] == "ADOPTED"
            assert pinned.values["answers"][-1]["target"] == asked["request_id"]
            submitted = {**body, "reviewer_id": "u1"}
            assert _approved(pinned, run_id, submitted)
            for field in ("request_id", "reviewer_id", "decision", "feedback"):
                assert not _approved(pinned, run_id, {**submitted, field: "different"})
            assert not _approved(pinned, run_id + "_other", submitted)
            assert client.post(path, json=body).status_code == 503
        finally:
            commit.set()
            release.set()

    fresh = Run(save_adoption=saved.append)
    resumed = proceed(run_id, on_db(fresh), QUIET)
    assert resumed.interrupts[0].value["stage"] == "H02"
    assert len(resumed.values["answers"]) == len(saved) == run.calls.count("P04") == 1
    assert not fresh.calls
    with pytest.raises(StaleAnswerError):
        answer(run_id, body, on_db(fresh), QUIET, expected_stage="H00")


@pytest.mark.parametrize(("role", "expected"), [(None, 401), ("USER", 403)])
def test_admin_revoked_while_adopting_cannot_answer(
    run_id: str, monkeypatch: pytest.MonkeyPatch, role: Any, expected: int
) -> None:
    """실행을 여는 사이에 로그아웃하거나 역할이 바뀌면 채택도 다음 단계도 없다."""
    saved: list[object] = []
    run = Run(
        check_adoption=lambda s: checked("ADOPTED" if s.get("answers") else "ASK", "확인 필요"),
        save_adoption=saved.append,
    )
    waiting = start(first(run_id), on_db(run), QUIET)
    run.calls.clear()
    row, events = _workflow_row(run_id), run_records.read(run_id)
    before = _saved_state(run_id, run)
    accounts = {"admin-token": users.User("u1", "u1@x.y", "ADMIN", None, None)}
    monkeypatch.setattr(users, "find", accounts.get)

    def revoked_open(run_id: str) -> Any:
        accounts.clear()
        if role:
            accounts["admin-token"] = users.User("u1", "u1@x.y", role, None, None)
        return open_run(run_id)

    app = create_app(adoption=(on_db(run), QUIET))
    client = TestClient(app, base_url=ORIGIN, cookies={COOKIE: "admin-token"})
    with monkeypatch.context() as patch:
        patch.setattr("reelforge.runs.open_run", revoked_open)
        response = client.post(
            f"/admin/til-adoptions/{run_id}",
            json={"request_id": waiting.interrupts[0].value["request_id"], "decision": "approve"},
        )
    assert response.status_code == expected
    assert (saved, run.calls) == ([], [])
    assert _saved_state(run_id, run) == before
    assert (_workflow_row(run_id), run_records.read(run_id)) == (row, events)


def test_repeated_answers_book_once(run_id: str) -> None:
    run = Run(V01=lambda s: {"publication": "PENDING", "next_check_at": "later"})
    approval = reply(start(first(run_id), on_db(run), QUIET), decision="approve")

    def send(_: int) -> str:
        try:
            return run_status(answer(run_id, approval, on_db(run), QUIET))
        except (FatalError, RetryableError) as error:
            return type(error).__name__

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(send, range(4)))
    assert results.count("SCHEDULED") == 1
    # 게시 확인을 기다릴 때 늦게 온 같은 답은 확인을 앞당기지 않는다
    assert send(0) == "FatalError"
    assert (run.calls.count("B01"), run.calls.count("V01")) == (1, 1)
    proceed(run_id, on_db(run), QUIET)
    assert (run.calls.count("B01"), run.calls.count("V01")) == (1, 2)


def test_starting_again_runs_nothing(run_id: str) -> None:
    run = Run()
    saved = start(first(run_id), on_db(run), QUIET)
    run.calls.clear()
    assert start(first(run_id), on_db(run), QUIET).config == saved.config
    with pytest.raises(FatalError, match="다른 입력"):
        start({**first(run_id), "topic_id": "other"}, on_db(run), QUIET)
    assert run.calls == []


@pytest.mark.parametrize(
    ("publication", "status"), [("PUBLISHED", "PUBLISHED"), ("FAILED", "MANUAL_REQUIRED")]
)
def test_finished_run_stays_finished(run_id: str, publication: str, status: str) -> None:
    run = Run(V01=lambda s: {"publication": publication})
    approval = reply(start(first(run_id), on_db(run), QUIET), decision="approve")
    answer(run_id, approval, on_db(run), QUIET)
    run.calls.clear()
    assert run_status(proceed(run_id, on_db(run), QUIET)) == status
    with pytest.raises(FatalError, match="기다리는 요청"):
        answer(run_id, approval, on_db(run), QUIET)
    assert run.calls == []


@pytest.mark.parametrize(
    ("error", "refused", "status"),
    [
        (ManualRequiredError("결과 모름"), ManualRequiredError, "MANUAL_REQUIRED"),
        (FatalError("권한 없음"), FatalError, "FAILED"),
        (FatalError("앞선 RetryableError('잠시 뒤') 뒤에 거절됨"), FatalError, "FAILED"),
        (KeyError("알 수 없음"), FatalError, "FAILED"),
    ],
)
def test_run_stopped_by_other_errors_is_not_continued(
    run_id: str, error: Exception, refused: type[Exception], status: str
) -> None:
    in_another_process(run_id, (80, 59, 58), "M01", error)
    run = Run()
    config: Any = {"configurable": {"thread_id": run_id}}

    def saved() -> Any:
        with open_run(run_id) as saver:
            return on_db(run)(saver).get_state(config)

    before = when_free(saved)
    for _ in range(2):
        with pytest.raises(refused):
            proceed(run_id, on_db(run), QUIET)
    assert run.calls == []
    assert saved() == before
    assert run_status(before) == status
    assert before.tasks[0].error == repr(error)


def test_run_stopped_by_a_temporary_error_is_continued(run_id: str) -> None:
    in_another_process(run_id, (80, 59, 58), "M01", RetryableError("잠시 뒤"))
    run = Run()
    snapshot = when_free(lambda: proceed(run_id, on_db(run), QUIET))
    assert (run_status(snapshot), run.calls) == ("PENDING_APPROVAL", ["M01", "M02", "M03"])


def test_lost_db_connection_can_be_continued(run_id: str) -> None:
    def cut(s: Any) -> Any:
        with connect() as conn:
            conn.execute(
                "select pg_terminate_backend(pid) from pg_locks where locktype = 'advisory'"
                " and ((classid::bigint << 32) | objid::bigint) = hashtextextended(%s, 0)",
                (run_id,),
            )
        return {"visual_refs": ["visual"]}

    with pytest.raises(RetryableError):
        start(first(run_id), on_db(Run(M02=cut)), QUIET)
    run = Run()
    assert run_status(when_free(lambda: proceed(run_id, on_db(run), QUIET))) == "PENDING_APPROVAL"
    assert run.calls == ["M02", "M03"]


class _ExternalFileStore:
    """프로세스 사이에서 파일 저장 횟수와 저장된 내용을 공유하는 가짜 외부 저장소."""

    def __init__(self, root: Path, *, fail_after_write: bool = False) -> None:
        self.root = root
        self.fail_after_write = fail_after_write

    def new_file_id(self) -> str:
        return "file-" + os.urandom(4).hex()

    def save_document(self, content: bytes, sha256: str, **values: Any) -> None:
        file_id = values["file_id"]
        data = self.root / f"{file_id}.bin"
        meta = self.root / f"{file_id}.json"
        if data.exists() or meta.exists():
            self.check_document(sha256, **values)
        else:
            data.write_bytes(content)
            meta.write_text(json.dumps(values), encoding="utf-8")
        with (self.root / "writes.log").open("a", encoding="utf-8") as log:
            log.write(f"{file_id}\n")
        if self.fail_after_write:
            self.fail_after_write = False
            raise RetryableError("외부 저장 응답 유실")

    def check_document(self, sha256: str, **values: Any) -> None:
        file_id = values["file_id"]
        data = self.root / f"{file_id}.bin"
        meta = self.root / f"{file_id}.json"
        if not data.exists() or not meta.exists():
            raise ManualRequiredError("없음")
        if hashlib.sha256(data.read_bytes()).hexdigest() != sha256:
            raise ManualRequiredError("다른 내용")
        if json.loads(meta.read_text(encoding="utf-8")) != values:
            raise ManualRequiredError("다른 정보")

    def write_ids(self) -> list[str]:
        path = self.root / "writes.log"
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()


def _save_and_drop_child(run_id: str, root: str, mode: str) -> None:
    store = _ExternalFileStore(Path(root), fail_after_write=(mode == "SENT"))

    def m02_save_and_drop(s: Any) -> Any:
        try:
            file_id = save_once.save_document(
                cast(Any, store),
                b'{"visual": "frame"}',
                kind="application/json",
                folder_id="folder-1",
                name="visual.json",
                resource_type="til_normalized",
                target_id=run_id,
                version=1,
            )
            return {"visual_refs": [file_id]}
        finally:
            with connect() as conn:
                conn.execute(
                    "select pg_terminate_backend(pid) from pg_locks where locktype = 'advisory'"
                    " and ((classid::bigint << 32) | objid::bigint) = hashtextextended(%s, 0)",
                    (run_id,),
                )

    try:
        start(first(run_id), on_db(Run(M02=m02_save_and_drop)), QUIET)
    except RetryableError:
        os._exit(0)
    os._exit(9)


@pytest.mark.parametrize("mode", ["DONE", "SENT"])
def test_worker_replacement_after_db_disconnect_deduplicates_external_writes(
    run_id: str, tmp_path: Path, mode: str
) -> None:
    op_key = resources.operation_key("drive", "til_normalized", run_id, 1)
    child = get_context("spawn").Process(
        target=_save_and_drop_child, args=(run_id, str(tmp_path), mode)
    )
    child.start()
    child.join(30)
    assert child.exitcode == 0

    store = _ExternalFileStore(tmp_path)
    try:
        with connect() as conn:
            row = conn.execute(
                "select status, external_id from external_resources where operation_key = %s",
                (op_key,),
            ).fetchone()
            assert row == (mode, store.write_ids()[0])
            if mode == "SENT":
                conn.execute(
                    "update external_resources"
                    " set claim_expires_at = now() - interval '1 second'"
                    " where operation_key = %s",
                    (op_key,),
                )

        def m02_resume(s: Any) -> Any:
            file_id = save_once.save_document(
                cast(Any, store),
                b'{"visual": "frame"}',
                kind="application/json",
                folder_id="folder-1",
                name="visual.json",
                resource_type="til_normalized",
                target_id=run_id,
                version=1,
            )
            return {"visual_refs": [file_id]}

        worker2 = Run(M02=m02_resume)
        waiting = when_free(lambda: proceed(run_id, on_db(worker2), QUIET))
        assert run_status(waiting) == "PENDING_APPROVAL"
        assert worker2.calls == ["M02", "M03"]
        file_ids = store.write_ids()
        assert len(list(tmp_path.glob("*.bin"))) == 1
        assert len(file_ids) == (1 if mode == "DONE" else 2)
        assert len(set(file_ids)) == 1
        assert waiting.values["visual_refs"] == [file_ids[0]]
        with connect() as conn:
            done_row = conn.execute(
                "select status, external_id from external_resources where operation_key = %s",
                (op_key,),
            ).fetchone()
        assert done_row == ("DONE", file_ids[0])

        done = answer(run_id, reply(waiting, decision="approve"), on_db(worker2), QUIET)
        assert run_status(done) == "PUBLISHED"
    finally:
        with connect() as conn:
            conn.execute("delete from external_resources where operation_key = %s", (op_key,))


def _pinned(run: Any, config_rev: str) -> Build:
    return lambda saver: run.app.builder.compile(checkpointer=saver).with_config(
        {"metadata": {"config_rev": config_rev}}
    )


def test_config_rev_mismatch_keeps_waiting_run_and_resumes_with_matching_config(
    run_id: str,
) -> None:
    run = Run()
    waiting = start(first(run_id), _pinned(run, "1"), QUIET)
    assert run_status(waiting) == "PENDING_APPROVAL"
    run.calls.clear()

    row, events, saved = _workflow_row(run_id), run_records.read(run_id), _saved_state(run_id, run)
    approval = reply(waiting, decision="approve")
    mismatched = _pinned(run, "2")

    with pytest.raises(FatalError, match="설정 버전"):
        answer(run_id, approval, mismatched, QUIET)
    assert (_workflow_row(run_id), run_records.read(run_id)) == (row, events)

    calls: tuple[Callable[[], Any], ...] = (
        lambda: start(first(run_id), mismatched, QUIET),
        lambda: start({**first(run_id), "config_rev": "2"}, mismatched, QUIET),
        lambda: proceed(run_id, mismatched, QUIET),
    )
    for call in calls:
        with pytest.raises(FatalError, match="설정 버전"):
            call()

    assert run.calls == []
    assert (_workflow_row(run_id)[:3], run_records.read(run_id)) == (row[:3], events)
    assert _saved_state(run_id, run) == saved

    done = answer(run_id, approval, _pinned(run, "1"), QUIET)
    assert run_status(done) == "PUBLISHED"
    assert run.calls == ["S01", "S02", "B01", "V01", "F01"]


def test_config_rev_mismatch_on_new_start_records_nothing(run_id: str) -> None:
    fresh_id = run_id + "_other"
    run = Run()
    with pytest.raises(FatalError, match="설정 버전"):
        start(first(fresh_id), _pinned(run, "2"), QUIET)
    missing_rev = cast(Input, {k: v for k, v in first(fresh_id).items() if k != "config_rev"})
    with pytest.raises(FatalError, match="설정 버전"):
        start(missing_rev, _pinned(run, "1"), QUIET)
    assert run.calls == []
    assert _workflow_row(fresh_id) is None
    assert run_records.read(fresh_id) == []


def test_notice_failures_after_the_lock_keep_the_run_id(
    run_id: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    server = FastMCP("fake")

    @server.tool()
    def send_slack_message(text: str) -> str:
        raise ToolError("RetryableError: HTTP 429")

    monkeypatch.setattr(slack, "Client", lambda *args, **kwargs: Client(server))
    monkeypatch.setattr("common.notifications.time.sleep", lambda seconds: None)
    notifier = slack.SlackNotifier()
    run = Run(
        check_adoption=lambda s: checked("ADOPTED" if s.get("answers") else "ASK", "확인 필요"),
        save_adoption=lambda target: None,
    )
    deferred: list[Callable[[], None]] = []

    def failures() -> list[str]:
        lines = [r.getMessage() for r in caplog.records if r.name == "adapters.mcp_log"]
        caplog.clear()
        return [json.loads(line.removeprefix("MCP 호출 실패 "))["run_id"] for line in lines]

    asked = start(first(run_id), on_db(run), notifier)
    assert failures() == [run_id] * 3  # 처음과 재전송 두 번
    answer(
        run_id,
        reply(asked, decision="approve"),
        on_db(run),
        notifier,
        defer_notice=deferred.append,
    )
    assert failures() == [run_id] * 3  # 콘티 확정 알림은 실행 중에 바로 간다
    deferred[0]()
    assert failures() == [run_id] * 3
