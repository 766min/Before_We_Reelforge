"""진행 상황 API. 실제 DB와 로그인을 쓰고, 실행은 기록만 넣는다."""

import os
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from langchain_core.runnables import RunnableConfig
from langgraph.graph import START, StateGraph
from psycopg.conninfo import make_conninfo

from adapters import checkpoint, migrate, progress, run_records, uploads, users
from adapters.db import connect
from adapters.learning_topics import CATEGORIES
from reelforge import auth, server
from reelforge.state import Input, State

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
    """노트 하나를 올린 것으로 적고 대주제를 돌려준다. topic을 안 주면 번호마다 다른 대주제다."""
    topic = topic or CATEGORIES[number]
    decided = None if sharing == "UNKNOWN" else owner
    with connect() as conn:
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
    assert [(one["category"], one["state"]) for one in seen["queued"]] == [
        (CATEGORIES[4], "UNKNOWN")
    ]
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

    # 같은 대주제여도 내 노트를 올리기 전에 시작한 실행은 내 것이 아니다
    assert seen(member) == {"run-together"}
    assert member.get("/progress/run-before").status_code == 404
    assert member.get("/progress/run-together").status_code == 200
    assert seen(teammate) == {"run-before", "run-together"}

    waiting = _note(3, other)
    with connect() as conn:  # 실행한 뒤 내 노트를 다른 대주제로 옮겼다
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


DOC = "TIL-RAG-001"
V1, V2 = f"{DOC}@1", f"{DOC}@2"
LOG = [
    f"{V1}#1 · 자료 부족",
    f"{V1}#2 · 지지됨",
    f"한 번 고침 · {V2}",
    "답 · 근거와 다르거나 근거를 벗어남",
    f"{V2}#1 · 지지됨",
    "고칠 점 R1 반영 · 아니오",
    "새 오류 · 아니오",
]


def _change(sql: str, *params: object) -> None:
    """시험 DB의 값을 바꾼다. fixture가 만든 DB가 아니면 아무것도 바꾸지 않는다."""
    with connect() as conn:
        row = conn.execute("select current_database()").fetchone()
        assert row and row[0].startswith("bef102_")
        conn.execute(sql.encode(), params)


def _state(run_id: str, **values: object) -> None:
    """P02가 남긴 것처럼 체크포인트의 값을 바꾼다."""
    builder = StateGraph(State).add_node("noop", lambda _: {}).add_edge(START, "noop")
    with checkpoint.open_run(run_id) as saver:
        config: RunnableConfig = {"configurable": {"thread_id": run_id}}
        builder.compile(checkpointer=saver).update_state(config, values, as_node="noop")


def _evaluation(
    evaluation_id: str,
    version: int,
    run_id: str = "run-1",
    release: str = "CLEAR",
    decision: str = "REJECT",
) -> None:
    _change(
        "insert into document_registry (document_id, topic_id, category_code,"
        " last_issued_version) values (%s, 'TOPIC-RAG', 'RAG', 2) on conflict do nothing",
        DOC,
    )
    _change(
        "insert into document_versions (document_id, version, content_sha256, status)"
        " values (%s, %s, %s, 'RESERVED') on conflict do nothing",
        DOC,
        version,
        str(version) * 64,
    )
    _change(
        "insert into til_evaluations (evaluation_id, run_id, rubric_version, evaluator,"
        " document_id, version, sha256, decision, release)"
        " values (%s, %s, 'v2', 'sol', %s, %s, %s, %s, %s)",
        evaluation_id,
        run_id,
        DOC,
        version,
        "a" * 64,
        decision,
        release,
    )


def _compared(decision: str) -> None:
    """2판 평가를 1판과 비교한 평가로 넣는다."""
    resolved = decision == "READY"
    _evaluation("eval-2", 2, decision=decision)
    _change(
        "update til_evaluations set compared_evaluation_id = 'eval-1', requests_resolved = %s,"
        " facts_and_limits_preserved = true, new_errors = false, adopted = %s"
        " where evaluation_id = 'eval-2'",
        resolved,
        None if decision == "HOLD" else resolved,
    )


def _judged_run(second: str | None = "REJECT", **state: object) -> tuple[TestClient, TestClient]:
    """첫 판과 고친 판이 모두 탈락한 실행 하나. 팀장과 그 노트를 올린 팀원을 돌려준다."""
    owner, member = _join("member", "USER")
    _, admin = _join("lead", "ADMIN")
    _run("run-1", _note(1, owner), 1)
    for node in ("P01", "P02"):
        run_records.started("run-1", node, "DRAFT")
        run_records.finished("run-1", node, "SUCCEEDED")
    run_records.set_status("run-1", "DISCARDED")
    _evaluation("eval-1", 1)
    if second:
        _compared(second)
    _state("run-1", **{"review_log": LOG, "draft_ref": V1, "til_status": "REJECT", **state})
    return admin, member


def _diagnosis(client: TestClient) -> dict[str, Any]:
    found = client.get("/progress/run-1/diagnosis")
    assert found.status_code == 200, found.text
    assert found.headers["cache-control"] == "no-store"
    return dict(found.json())


def _comparison(found: dict[str, Any]) -> list[object]:
    fields = ("requests_resolved", "facts_and_limits_preserved", "new_errors", "adopted")
    return [found["evaluations"][-1][name] for name in fields]


@pytest.mark.parametrize(
    "decision, compared",
    [("READY", [True, True, False, True]), ("HOLD", [False, True, False, None])],
)
def test_diagnosis_shows_how_the_revision_ended(decision: str, compared: list[object]) -> None:
    final = {"til_status": decision, "til_evaluation_id": "eval-2"}
    admin, _ = _judged_run(second=decision, **final)
    found = _diagnosis(admin)
    assert (found["record"], found["til_status"], found["blocked"]) == ("OK", decision, False)
    assert [one["key"] for one in found["rounds"]] == [V1, V2]
    assert _comparison(found) == compared


def test_diagnosis_reads_a_run_that_was_not_revised() -> None:
    admin, _ = _judged_run(second=None, review_log=LOG[:2])
    found = _diagnosis(admin)
    assert (found["record"], [one["key"] for one in found["rounds"]]) == ("OK", [V1])


def test_diagnosis_shows_what_each_version_failed() -> None:
    admin, _ = _judged_run()
    found = _diagnosis(admin)
    assert (found["record"], found["blocked"], found["til_status"]) == ("OK", False, "REJECT")
    assert [one["evaluation_id"] for one in found["evaluations"]] == ["eval-1", "eval-2"]
    assert found["rounds"] == [
        {"key": V1, "findings": [f"{V1}#1 · 자료 부족"]},
        {"key": V2, "findings": ["답 · 근거와 다르거나 근거를 벗어남"]},
    ]
    assert _comparison(found) == [False, True, False, False]
    assert _diagnosis(admin) == found  # 다시 읽어도 늘거나 순서가 바뀌지 않는다
    with connect() as conn:
        assert conn.execute("select count(*) from execution_events").fetchone() == (4,)


@pytest.mark.parametrize(
    "state",
    [
        {"draft_ref": V2},
        {"review_log": [f"{V2}#1 · 자료 부족", *LOG[2:]]},
        {"review_log": LOG[:2]},
        {"til_status": "READY", "til_evaluation_id": "eval-1"},
    ],
    ids=["draft", "fact", "missing-round", "final-id"],
)
def test_diagnosis_attaches_no_findings_when_the_records_disagree(
    state: dict[str, Any],
) -> None:
    admin, _ = _judged_run(**state)
    found = _diagnosis(admin)
    assert (found["record"], found["rounds"]) == ("MISMATCH", [])


def test_diagnosis_says_what_is_missing_instead_of_guessing() -> None:
    admin, _ = _judged_run(review_log=[], til_status=None)
    found = _diagnosis(admin)
    assert (found["record"], found["til_status"], found["blocked"]) == ("PARTIAL", None, False)
    _evaluation("eval-3", 2)
    _state("run-1", review_log=LOG)
    found = _diagnosis(admin)
    assert (found["duplicate"], found["record"]) == (True, "MISMATCH")

    run_records.started("run-bare", "P01", "DRAFT")  # 체크포인트도 평가도 없다
    bare = admin.get("/progress/run-bare/diagnosis").json()
    assert (bare["record"], bare["blocked"], bare["evaluations"]) == ("NONE", False, [])
    assert admin.get("/progress/no-such-run/diagnosis").status_code == 404


def _assert_hidden(client: TestClient) -> None:
    text = client.get("/progress/run-1/diagnosis").text
    found = _diagnosis(client)
    assert (found["blocked"], found["rounds"]) == (True, [])
    assert "자료 부족" not in text and "근거와 다르거나" not in text
    assert [one["evaluation_id"] for one in found["evaluations"]] == ["eval-1", "eval-2"]
    assert _comparison(found) == [None] * 4


@pytest.mark.parametrize("case", ["first", "second", "another-run", "log"])
def test_diagnosis_hides_findings_when_an_evaluation_blocks_sharing(case: str) -> None:
    admin, _ = _judged_run()
    if case in ("first", "second"):
        _change(
            "update til_evaluations set release = 'BLOCK' where evaluation_id = %s",
            "eval-1" if case == "first" else "eval-2",
        )
    elif case == "another-run":
        run_records.started("run-2", "P02", "DRAFT")
        _evaluation("eval-later", 1, run_id="run-2", release="BLOCK")
    else:
        _state("run-1", review_log=[*LOG, "공유 제한으로 넘기지 않음"])
    _assert_hidden(admin)


@pytest.mark.parametrize(
    "change",
    [
        "update uploaded_files set sharing = 'FORBIDDEN'",
        "update uploaded_files set deleted_at = now()",
        "insert into uploaded_files (upload_id, file_number, file_name, status, sharing,"
        " source_namespace, source_id, revision, sha256, drive_file_id, uploaded_by, topic_id,"
        " revises_source_id) select 'up-new', 1, file_name, status, 'UNKNOWN', source_namespace,"
        " source_id, 'r2', repeat('9', 64), 'drive-new', uploaded_by, topic_id, source_id"
        " from uploaded_files",
    ],
    ids=["forbidden", "deleted", "new-revision"],
)
def test_diagnosis_hides_findings_when_the_note_can_no_longer_be_shared(change: str) -> None:
    admin, member = _judged_run()
    before = member.get("/progress/run-1").json()
    _change(change)
    _assert_hidden(admin)
    # 기존 응답의 계약은 바꾸지 않는다
    assert member.get("/progress/run-1").json() == before


@pytest.mark.parametrize("state", [{"source_refs": []}, {"source_refs": ["upload/S09@r1"]}])
def test_diagnosis_hides_findings_without_a_usable_source(state: dict[str, Any]) -> None:
    admin, _ = _judged_run(**state)
    _assert_hidden(admin)


@pytest.mark.parametrize("broken", [(uploads, "find"), (progress, "judged")], ids=["note", "state"])
def test_diagnosis_hides_findings_when_a_lookup_fails(
    broken: tuple[object, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    admin, _ = _judged_run()

    def fail(*_: object) -> None:
        raise ValueError("secret-sentinel")

    monkeypatch.setattr(*broken, fail)
    _assert_hidden(admin)
    assert "secret-sentinel" not in admin.get("/progress/run-1/diagnosis").text


def test_diagnosis_lists_stops_without_exception_text() -> None:
    admin, _ = _judged_run()
    for error in ("RetryableError", "FatalError", "ManualRequiredError", "secret-sentinel"):
        run_records.started("run-1", "P01", "DRAFT")
        run_records.finished("run-1", "P01", "FAILED", error=error)
    response = admin.get("/progress/run-1/diagnosis")
    stops = response.json()["stops"]
    assert [one["kind"] for one in stops] == ["TEMPORARY", "PERMANENT", "MANUAL", "UNKNOWN"]
    assert [one["resumed_at"] is None for one in stops] == [False, False, False, True]
    assert "secret-sentinel" not in response.text


def test_only_someone_who_is_still_a_lead_reads_the_diagnosis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin, member = _judged_run()
    run_records.set_status("run-1", "PENDING_APPROVAL")
    anonymous = TestClient(server.create_app(), base_url=server.ORIGIN)
    assert anonymous.get("/progress/run-1/diagnosis").status_code == 401
    assert member.get("/progress/run-1/diagnosis").status_code == 403

    def demoted(run_id: str) -> str:
        _change("update users set role = 'USER'")  # 읽는 사이에 역할이 바뀌었다
        return "DISCARDED"

    monkeypatch.setattr(progress, "run_status", demoted)
    assert admin.get("/progress/run-1/diagnosis").status_code == 403
