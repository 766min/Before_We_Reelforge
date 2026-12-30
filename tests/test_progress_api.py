"""진행 상황 API. 실제 DB와 로그인을 쓰고, 실행은 기록만 넣는다."""

import os
from collections.abc import Iterator

import psycopg
import pytest
from fastapi.testclient import TestClient
from langgraph.graph import START, StateGraph
from psycopg.conninfo import make_conninfo

from adapters import checkpoint, migrate, progress, run_records, users
from adapters.db import connect
from reelforge import auth, server
from reelforge.state import Input

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


@pytest.fixture(autouse=True)
def _empty_db(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    url = os.environ["DATABASE_URL"]
    name = "bef102_" + os.urandom(4).hex()
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"create database {name}".encode())
        monkeypatch.setenv("DATABASE_URL", make_conninfo(url, dbname=name))
        migrate.run()
        yield
        conn.execute(f"drop database {name} with (force)".encode())


def _join(name: str, role: users.Role) -> tuple[str, TestClient]:
    token = users.google_login(name, f"{name}@example.com")
    assert token
    user = users.find(token)
    assert user and users.set_role(user.user_id, role) and users.set_name(user.user_id, name)
    client = TestClient(
        server.create_app(),
        base_url=server.ORIGIN,
        headers={"Cookie": f"{auth.COOKIE}={token}"},
    )
    return user.user_id, client


def _note(number: int, owner: str, sharing: str = "ALLOWED", topic: str = "") -> str:
    """노트 하나를 올린 것으로 적고 질문 ID를 돌려준다. topic을 주지 않으면 새 질문이다."""
    decided = None if sharing == "UNKNOWN" else owner
    with connect() as conn:
        if not topic:
            row = conn.execute(
                "insert into learning_topics (question, category) values (%s, 'docker')"
                " returning topic_id",
                (f"질문 {number}",),
            ).fetchone()
            assert row
            topic = str(row[0])
        conn.execute(
            "insert into uploaded_files (upload_id, file_number, file_name, status, sharing,"
            " sharing_decided_by, sharing_decided_at, source_namespace, source_id, revision,"
            " sha256, drive_file_id, uploaded_by, topic_id) values (%s, 1, 'a.md', 'SAVED', %s,"
            " %s, case when %s::text is null then null else now() end, 'upload', %s, 'r1', %s,"
            " %s, %s, %s)",
            (
                *(f"up-{number}", sharing, decided, decided, f"S0{number}", f"{number}" * 64),
                *(f"drive-{number}", owner, topic),
            ),
        )
        conn.execute("insert into learning_topic_changes (topic_id) values (%s)", (topic,))
    return topic


def _run(run_id: str, topic_id: str, *notes: int) -> None:
    """이 노트들로 시작한 실행. 원문 목록은 운영처럼 체크포인트에 저장한다."""
    first: Input = {
        "run_id": run_id,
        "dedup_key": "a" * 64,
        "config_rev": "1",
        "topic_id": topic_id,
        "source_refs": [f"upload/S0{number}@r1" for number in notes],
    }
    with checkpoint.open_run(run_id) as saver:
        graph = StateGraph(Input).add_node("A01", lambda _: None).add_edge(START, "A01")
        graph.compile(checkpointer=saver).invoke(first, {"configurable": {"thread_id": run_id}})
    with connect() as conn:
        conn.execute(
            "insert into learning_topic_runs (run_id, topic_id, dedup_key) values (%s, %s, %s)",
            (run_id, topic_id, "a" * 64),
        )


def test_shows_the_current_step_and_hides_other_peoples_notes_from_members() -> None:
    mine, member = _join("member", "USER")
    other, lead = _join("lead", "ADMIN")
    _run("run-mine", _note(1, mine), 1)
    _run("run-other", _note(2, other), 2)
    _run("run-review", _note(3, other), 3)
    _note(4, mine, "UNKNOWN")
    run_records.started("run-mine", "P01", "DRAFT")
    run_records.claim_notice("run-mine", "P01", "알림은 단계가 아니다")
    run_records.started("run-other", "M03", "RENDERING")
    run_records.finished("run-other", "M03", "FAILED", error="RetryableError")
    run_records.set_status("run-other", "FAILED")
    run_records.set_status("run-review", "PENDING_APPROVAL")

    with checkpoint.open_locked("run-mine", "쓰는 중"):
        seen = member.get("/progress").json()
    runs = {run["run_id"]: run for run in seen["runs"]}
    # 영상 확인은 팀원도 하므로 남의 노트여도 보인다
    assert runs.keys() == {"run-mine", "run-review"}
    assert (runs["run-mine"]["node"], runs["run-mine"]["node_status"]) == ("P01", "STARTED")
    assert [step["node"] for step in member.get("/progress/run-mine").json()] == ["P01"]
    assert member.get("/progress/run-other").status_code == 404
    assert runs["run-mine"]["working"] and not runs["run-review"]["working"]
    assert [(one["question"], one["state"]) for one in seen["queued"]] == [("질문 4", "UNKNOWN")]
    assert seen["next_run_at"] is None  # 자동 실행을 켜지 않은 서버다

    runs = {run["run_id"]: run for run in lead.get("/progress").json()["runs"]}
    assert runs.keys() == {"run-mine", "run-other", "run-review"}
    assert runs["run-other"]["error"] == "RetryableError"
    assert not runs["run-mine"]["working"]


def test_a_run_belongs_to_the_people_whose_notes_it_used() -> None:
    mine, member = _join("member", "USER")
    other, teammate = _join("teammate", "USER")
    topic = _note(1, other)
    _run("run-before", topic, 1)
    _note(2, mine, topic=topic)
    _run("run-together", topic, 1, 2)
    for run_id in ("run-before", "run-together"):
        run_records.started(run_id, "P01", "DRAFT")

    def seen(client: TestClient) -> set[str]:
        return {run["run_id"] for run in client.get("/progress").json()["runs"]}

    # 같은 질문이어도 내 노트를 올리기 전에 시작한 실행은 내 것이 아니다
    assert seen(member) == {"run-together"}
    assert member.get("/progress/run-before").status_code == 404
    assert member.get("/progress/run-together").status_code == 200
    assert seen(teammate) == {"run-before", "run-together"}

    waiting = _note(3, other)
    with connect() as conn:  # 실행한 뒤 내 노트를 다른 질문으로 옮겼다
        conn.execute("update uploaded_files set topic_id = %s where source_id = 'S02'", (waiting,))
    _run("run-moved", waiting, 3)
    run_records.started("run-moved", "P01", "DRAFT")
    assert seen(member) == {"run-together"}


def test_a_waiting_note_shows_its_own_state_not_a_teammates() -> None:
    mine, member = _join("member", "USER")
    other, teammate = _join("teammate", "USER")
    topic = _note(1, other)
    _note(2, mine, "UNKNOWN", topic)

    def waiting(client: TestClient) -> list[str]:
        return [one["state"] for one in client.get("/progress").json()["queued"]]

    assert (waiting(member), waiting(teammate)) == (["UNKNOWN"], ["READY"])


def test_steps_carry_why_the_last_draft_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, member = _join("member", "USER")
    _run("run-1", _note(1, owner), 1)
    for node in ("P01", "P02", "ADOPT"):
        run_records.started("run-1", node, "DRAFT")
        run_records.finished("run-1", node, "SUCCEEDED")
    log = [
        "본문 9번째 줄 · 자료 부족",
        "한 번 고침 · T@2",
        "답 · 지지됨",
        "질문 하나에 맞게 답하지 않음",
    ]
    log += ["고칠 점 R1 반영 · 아니오", "새 오류 · 아니오"]
    monkeypatch.setattr(progress, "reasons", lambda run_id: (log, "비교한 결과가 없습니다."))

    found = [step["findings"] for step in member.get("/progress/run-1").json()]
    assert found == [[], [], [], ["질문 하나에 맞게 답하지 않음"], [], ["비교한 결과가 없습니다."]]


def test_a_note_waits_for_the_next_run_until_a_run_starts_or_after_it_changes() -> None:
    owner, member = _join("member", "USER")
    topic = _note(1, owner)

    def waiting() -> list[str]:
        return [one["state"] for one in member.get("/progress").json()["queued"]]

    assert waiting() == ["READY"]
    _run("run-1", topic, 1)
    run_records.started("run-1", "A01", "DRAFT")
    assert waiting() == []
    with connect() as conn:  # 수정판을 올렸다
        conn.execute("insert into learning_topic_changes (topic_id) values (%s)", (topic,))
    assert waiting() == ["READY"]


def test_people_without_a_role_cannot_read_progress() -> None:
    token = users.google_login("new", "new@example.com")
    client = TestClient(server.create_app(), base_url=server.ORIGIN)
    assert client.get("/progress").status_code == 401
    client.headers["Cookie"] = f"{auth.COOKIE}={token}"
    assert client.get("/progress").status_code == 403
