"""A01 인테이크 노드와 중복 방지 키 계산을 검증한다. 마지막 시험만 진짜 DB를 쓴다."""

import json
import os
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, cast

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from adapters import migrate, uploads
from adapters.db import connect
from adapters.uploads import NewFile, Source
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from reelforge.graph import NODES, Node, Update, build_graph, run_status
from reelforge.intake_node import IntakeNode, make_dedup_key
from reelforge.state import AdoptionCheck, State

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


def source(number: int, **change: Any) -> Source:
    body = f"본문 {number}".encode()
    base = Source(
        source_namespace="upload",
        source_id=f"S{number:02}",
        revision="r1",
        upload_id="up-1",
        file_number=number,
        sha256=sha256(body).hexdigest(),
        status="SAVED",
        drive_file_id=f"file-{number}",
        sharing="ALLOWED",
        sharing_decided_at=datetime(2026, 12, 1, tzinfo=UTC),
        uploaded_by=f"user-{number}",
        sharing_decided_by=f"user-{number}",
    )
    return replace(base, **change)


def state(*refs: str, **change: Any) -> State:
    base: dict[str, Any] = {
        "run_id": "run-1",
        "config_rev": "1",
        "topic_id": "docker-volume",
        "source_refs": list(refs),
    }
    if "dedup_key" not in change:
        base["dedup_key"] = make_dedup_key("docker-volume", refs, "1") if refs else "dedup-1"
    base.update(change)
    return cast(State, base)


def make_graph(
    intake: IntakeNode,
    *,
    on_p01: Callable[[State], Update] | None = None,
) -> tuple[Any, list[str], InMemorySaver]:
    calls: list[str] = []

    def p01(s: State) -> Update:
        calls.append("P01")
        return on_p01(s) if on_p01 else {"draft_ref": "draft"}

    def p02(s: State) -> Update:
        calls.append("P02")
        return {"til_status": "HOLD"}

    nodes: dict[str, Node] = {name: (lambda s: {}) for name in NODES}
    nodes["A01"] = intake
    nodes["P01"] = p01
    nodes["P02"] = p02

    def no_adoption(s: State) -> AdoptionCheck:
        return {
            "result": "BLOCK",
            "evaluation_id": "",
            "sha256": "",
            "basis_sha256": "",
            "basis": None,
            "reason": "unused",
        }

    saver = InMemorySaver()
    app = build_graph(
        nodes,
        judge=lambda s, key, row: "PASS",
        can_override=lambda s, key: False,
        can_produce=lambda s: False,
        reevaluated=lambda s: {},
        check_adoption=no_adoption,
        save_adoption=lambda target: None,
        checkpointer=saver,
    )
    return app, calls, saver


# ---- make_dedup_key ----


def test_make_dedup_key_is_deterministic_and_order_insensitive() -> None:
    expected_payload = json.dumps(
        {
            "config_rev": "cfg-1",
            "source_refs": ["upload/S01@r1", "upload/S02@r1"],
            "topic_id": "docker-volume",
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    expected = sha256(expected_payload).hexdigest()

    first = make_dedup_key("docker-volume", ["upload/S02@r1", "upload/S01@r1"], "cfg-1")
    second = make_dedup_key("docker-volume", ("upload/S01@r1", "upload/S02@r1"), "cfg-1")
    assert first == second == expected


def test_make_dedup_key_is_sensitive_to_inputs() -> None:
    base = make_dedup_key("docker-volume", ["upload/S01@r1"], "1")
    assert make_dedup_key("docker-network", ["upload/S01@r1"], "1") != base
    assert make_dedup_key("docker-volume", ["upload/S01@r1"], "2") != base
    assert make_dedup_key("docker-volume", ["upload/S01@r1", "upload/S02@r1"], "1") != base
    assert make_dedup_key("docker-volume", ["upload/S01@r2"], "1") != base


@pytest.mark.parametrize(
    "topic_id",
    ["", "Topic", "docker_volume", "-docker", "docker-", "docker volume", "docker\n"],
)
def test_make_dedup_key_rejects_bad_topic_id(topic_id: str) -> None:
    with pytest.raises(FatalError, match="주제 ID"):
        make_dedup_key(topic_id, ["upload/S01@r1"], "1")


@pytest.mark.parametrize("config_rev", ["", "   ", "\t\n"])
def test_make_dedup_key_rejects_blank_config_rev(config_rev: str) -> None:
    with pytest.raises(FatalError, match="설정 버전"):
        make_dedup_key("docker-volume", ["upload/S01@r1"], config_rev)


def test_make_dedup_key_rejects_empty_source_refs() -> None:
    with pytest.raises(FatalError, match="원문 참조"):
        make_dedup_key("docker-volume", [], "1")


@pytest.mark.parametrize(
    "ref",
    ["", "S01@r1", "upload/S1@r1", "upload/S01", "upload/S01@r0", "upload/S01@r1\n", "a b/S01@r1"],
)
def test_make_dedup_key_rejects_malformed_ref(ref: str) -> None:
    with pytest.raises(FatalError, match="형식"):
        make_dedup_key("docker-volume", [ref], "1")


def test_make_dedup_key_rejects_duplicate_refs() -> None:
    with pytest.raises(ManualRequiredError, match="두 번 요청"):
        make_dedup_key("docker-volume", ["upload/S01@r1", "upload/S01@r1"], "1")


def test_make_dedup_key_rejects_mixed_namespaces() -> None:
    with pytest.raises(ManualRequiredError, match="등록 범위"):
        make_dedup_key("docker-volume", ["upload/S01@r1", "manual/S02@r1"], "1")


# ---- IntakeNode unit tests ----


@pytest.mark.parametrize(
    "refs",
    [("upload/S01@r1",), ("upload/S01@r1", "upload/S02@r1")],
)
def test_intake_accepts_valid_shareable_saved_sources(refs: tuple[str, ...]) -> None:
    rows = {f"upload/S{n:02}@r1": source(n) for n in (1, 2)}
    looked_up: list[tuple[str, str, str]] = []

    def find(ns: str, source_id: str, revision: str) -> Source | None:
        looked_up.append((ns, source_id, revision))
        return rows.get(f"{ns}/{source_id}@{revision}")

    node = IntakeNode(find_source=find, is_duplicate=lambda s: False)
    assert node(state(*refs)) == {"intake": "NEW"}
    assert len(looked_up) == len(refs)


def test_intake_skips_empty_source_refs_without_queries() -> None:
    def fail_find(ns: str, source_id: str, revision: str) -> Source | None:
        raise AssertionError("find_source should not be called")

    def fail_dup(s: State) -> bool:
        raise AssertionError("is_duplicate should not be called")

    node = IntakeNode(find_source=fail_find, is_duplicate=fail_dup)
    assert node(state()) == {
        "intake": "SKIP",
        "til_status": "SKIP",
        "til_reason": "처리할 원문이 없습니다.",
    }


def test_intake_skips_duplicate_run_without_querying_sources() -> None:
    def fail_find(ns: str, source_id: str, revision: str) -> Source | None:
        raise AssertionError("find_source should not be called")

    node = IntakeNode(find_source=fail_find, is_duplicate=lambda s: True)
    assert node(state("upload/S01@r1")) == {
        "intake": "SKIP",
        "til_status": "SKIP",
        "til_reason": "이미 처리한 실행입니다.",
    }


@pytest.mark.parametrize(
    ("override", "match"),
    [
        ({"run_id": ""}, "실행 ID"),
        ({"run_id": "Run-1"}, "실행 ID"),
        ({"run_id": "run/1"}, "실행 ID"),
        ({"run_id": "run 1"}, "실행 ID"),
        ({"run_id": "run.1"}, "실행 ID"),
        ({"run_id": "run-1\n"}, "실행 ID"),
        ({"dedup_key": ""}, "중복 방지 키의 형식"),
        ({"dedup_key": "   "}, "중복 방지 키의 형식"),
        ({"dedup_key": "key 1"}, "중복 방지 키의 형식"),
        ({"dedup_key": "key\n"}, "중복 방지 키의 형식"),
        ({"config_rev": ""}, "설정 버전"),
        ({"config_rev": "   \t\n"}, "설정 버전"),
        ({"topic_id": ""}, "주제 ID"),
        ({"topic_id": "Topic"}, "주제 ID"),
        ({"topic_id": "bad_topic"}, "주제 ID"),
        ({"topic_id": "topic\n"}, "주제 ID"),
        ({"source_refs": ["S01@r1"]}, "형식"),
        ({"source_refs": ["upload/S1@r1"]}, "형식"),
        ({"source_refs": ["upload/S01@r1\n"]}, "형식"),
    ],
)
def test_intake_rejects_malformed_state_inputs(override: dict[str, Any], match: str) -> None:
    def fail_find(ns: str, source_id: str, revision: str) -> Source | None:
        raise AssertionError("find_source should not be called")

    def fail_dup(s: State) -> bool:
        raise AssertionError("is_duplicate should not be called")

    node = IntakeNode(find_source=fail_find, is_duplicate=fail_dup)
    with pytest.raises(FatalError, match=match):
        node(state("upload/S01@r1", **override))


@pytest.mark.parametrize(
    ("refs", "match"),
    [
        (("upload/S01@r1", "upload/S01@r1"), "두 번 요청"),
        (("upload/S01@r1", "manual/S02@r1"), "등록 범위"),
    ],
)
def test_intake_rejects_duplicate_or_mixed_namespace_refs_before_queries(
    refs: tuple[str, ...], match: str
) -> None:
    def fail_find(ns: str, source_id: str, revision: str) -> Source | None:
        raise AssertionError("find_source should not be called")

    def fail_dup(s: State) -> bool:
        raise AssertionError("is_duplicate should not be called")

    node = IntakeNode(find_source=fail_find, is_duplicate=fail_dup)
    with pytest.raises(ManualRequiredError, match=match):
        node(state(*refs, dedup_key="unused"))


@pytest.mark.parametrize(
    "change",
    [
        {"topic_id": "docker-network"},
        {"config_rev": "2"},
        {"source_refs": ["upload/S02@r1"]},
        {"dedup_key": "dedup-1"},
    ],
)
def test_intake_rejects_dedup_key_of_other_inputs_before_queries(change: dict[str, Any]) -> None:
    def fail_find(ns: str, source_id: str, revision: str) -> Source | None:
        raise AssertionError("find_source should not be called")

    def fail_dup(s: State) -> bool:
        raise AssertionError("is_duplicate should not be called")

    node = IntakeNode(find_source=fail_find, is_duplicate=fail_dup)
    with pytest.raises(FatalError, match="실행 입력과 다릅니다"):
        node(state("upload/S01@r1", **change))


def test_intake_rejects_same_uploaded_file_under_two_refs() -> None:
    rows = {"upload/S01@r1": source(1), "upload/S02@r1": source(2, file_number=1)}
    node = IntakeNode(find_source=lambda ns, sid, rev: rows.get(f"{ns}/{sid}@{rev}"))
    with pytest.raises(ManualRequiredError, match="두 번 들어 있습니다"):
        node(state("upload/S01@r1", "upload/S02@r1"))


@pytest.mark.parametrize(
    "change", [{"source_namespace": "manual"}, {"source_id": "S02"}, {"revision": "r2"}]
)
def test_intake_rejects_record_of_another_source(change: dict[str, Any]) -> None:
    node = IntakeNode(find_source=lambda ns, sid, rev: source(1, **change))
    with pytest.raises(ManualRequiredError, match="요청과 다른.*upload/S01@r1"):
        node(state("upload/S01@r1"))


def test_intake_rejects_unregistered_source() -> None:
    node = IntakeNode(find_source=lambda ns, sid, rev: None)
    with pytest.raises(ManualRequiredError, match="등록하지 않은.*upload/S01@r1"):
        node(state("upload/S01@r1"))


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"status": "PENDING", "drive_file_id": None}, "Drive에 저장하지 못한"),
        ({"status": "FAILED", "drive_file_id": None}, "Drive에 저장하지 못한"),
        ({"status": "SAVED", "drive_file_id": None}, "Drive에 저장하지 못한"),
        ({"status": "SAVED", "drive_file_id": ""}, "Drive에 저장하지 못한"),
        ({"sharing": "FORBIDDEN"}, "공유가 허용되지"),
        ({"sharing": "UNKNOWN"}, "공유가 허용되지"),
        (
            {"status": "PENDING", "drive_file_id": None, "sharing": "FORBIDDEN"},
            "Drive에 저장하지 못한",
        ),
        ({"sharing_decided_by": "user-9"}, "올린 사람이 공유를 허용한 기록이 없는"),
        ({"sharing_decided_by": None}, "올린 사람이 공유를 허용한 기록이 없는"),
        ({"sharing_decided_at": None}, "올린 사람이 공유를 허용한 기록이 없는"),
        ({"deleted_at": datetime(2026, 12, 28, tzinfo=UTC)}, "삭제된 원문입니다"),
    ],
)
def test_intake_rejects_unsaved_or_unshareable_source(change: dict[str, Any], match: str) -> None:
    rows = {
        "upload/S01@r1": source(1),
        "upload/S02@r1": source(2, **change),
    }
    node = IntakeNode(find_source=lambda ns, sid, rev: rows.get(f"{ns}/{sid}@{rev}"))
    with pytest.raises(ManualRequiredError, match=f"{match}.*upload/S02@r1"):
        node(state("upload/S01@r1", "upload/S02@r1"))


# ---- Graph integration tests ----


def test_graph_routes_new_intake_to_p01() -> None:
    rows = {"upload/S01@r1": source(1)}
    intake = IntakeNode(find_source=lambda ns, sid, rev: rows.get(f"{ns}/{sid}@{rev}"))
    app, calls, _ = make_graph(intake)
    config: Any = {"configurable": {"thread_id": "run-new"}}
    app.invoke(state("upload/S01@r1", run_id="run-new"), config)
    snapshot = app.get_state(config)
    assert calls.count("P01") == 1
    assert snapshot.values["intake"] == "NEW"


@pytest.mark.parametrize(
    ("refs", "is_dup", "reason"),
    [
        ((), False, "처리할 원문이 없습니다."),
        (("upload/S01@r1",), True, "이미 처리한 실행입니다."),
    ],
)
def test_graph_ends_on_skip_without_calling_p01(
    refs: tuple[str, ...], is_dup: bool, reason: str
) -> None:
    intake = IntakeNode(
        find_source=lambda ns, sid, rev: source(1),
        is_duplicate=lambda s: is_dup,
    )
    app, calls, _ = make_graph(intake)
    config: Any = {"configurable": {"thread_id": f"run-skip-{is_dup}"}}
    app.invoke(state(*refs, run_id=f"run-skip-{int(is_dup)}"), config)
    snapshot = app.get_state(config)
    assert calls == []
    assert run_status(snapshot) == "DISCARDED"
    assert snapshot.values["intake"] == "SKIP"
    assert snapshot.values["til_status"] == "SKIP"
    assert snapshot.values["til_reason"] == reason


@pytest.mark.parametrize(
    ("found", "match"),
    [
        (source(1, sharing="FORBIDDEN"), "공유가 허용되지"),
        (source(1, sharing="UNKNOWN"), "공유가 허용되지"),
        (source(1, sharing_decided_by="user-9"), "올린 사람이"),
        (source(1, sharing_decided_at=None), "올린 사람이"),
        (source(1, deleted_at=datetime(2026, 12, 28, tzinfo=UTC)), "삭제된 원문"),
        (source(2), "요청과 다른"),
        (None, "등록하지 않은"),
    ],
)
def test_graph_stops_on_manual_required_without_calling_p01(
    found: Source | None, match: str
) -> None:
    intake = IntakeNode(find_source=lambda ns, sid, rev: found)
    app, calls, _ = make_graph(intake)
    config: Any = {"configurable": {"thread_id": f"run-manual-{match}"}}
    with pytest.raises(ManualRequiredError, match=match):
        app.invoke(state("upload/S01@r1", run_id="run-manual"), config)
    snapshot = app.get_state(config)
    assert calls == []
    assert run_status(snapshot) == "MANUAL_REQUIRED"


def test_graph_resumes_same_run_but_skips_other_run_with_same_key() -> None:
    owners: dict[str, str] = {}
    failures = [RetryableError("DB 연결 끊김")]

    def taken(s: State) -> bool:
        return owners.setdefault(s["dedup_key"], s["run_id"]) != s["run_id"]

    def find(ns: str, source_id: str, revision: str) -> Source | None:
        if failures:
            raise failures.pop()
        return source(1)

    app, calls, _ = make_graph(IntakeNode(find_source=find, is_duplicate=taken))
    first: Any = {"configurable": {"thread_id": "run-1"}}
    other: Any = {"configurable": {"thread_id": "run-2"}}
    with pytest.raises(RetryableError):
        app.invoke(state("upload/S01@r1"), first)
    app.invoke(state("upload/S01@r1", run_id="run-2"), other)
    assert app.get_state(other).values["intake"] == "SKIP"
    assert calls == []
    app.invoke(None, first)
    assert app.get_state(first).values["intake"] == "NEW"
    assert calls.count("P01") == 1


# ---- Real DB test ----


@needs_db
def test_intake_reads_live_uploads_from_db() -> None:
    """진짜 업로드 기록. 저장·공유 허용이면 NEW이고, 금지로 다시 올리면 바로 막힌다."""
    me = "user-" + os.urandom(4).hex()
    file = NewFile("til.md", f"{me} 본문".encode(), "ALLOWED")
    migrate.run()
    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
            (me, f"{me}@example.com", me),
        )
    try:
        first = uploads.add(f"{me}-1", me, [file])[0]
        assert first
        uploads.saved(first, f"{me}-file")
        ref = f"upload/{first.source_id}@{first.revision}"
        intake = IntakeNode()
        assert intake(state(ref, run_id=f"run-{me}")) == {"intake": "NEW"}
        uploads.add(f"{me}-2", me, [replace(file, sharing="FORBIDDEN")])
        with pytest.raises(ManualRequiredError, match="공유가 허용되지"):
            intake(state(ref, run_id=f"run-{me}"))
    finally:
        with connect() as conn:
            conn.execute("delete from uploaded_files where uploaded_by = %s", (me,))
            conn.execute("delete from users where user_id = %s", (me,))


@needs_db
def test_intake_blocks_sharing_allowed_by_another_user_in_db() -> None:
    """처음 올린 사람이 정하지 않은 원문은 다른 사람이 허용으로 다시 올려도 막힌다."""
    me = "user-" + os.urandom(4).hex()
    other = f"{me}-other"
    file = NewFile("til.md", f"{me} 본문".encode(), "UNKNOWN")
    migrate.run()
    with connect() as conn:
        for user in (me, other):
            conn.execute(
                "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
                (user, f"{user}@example.com", user),
            )
    try:
        first = uploads.add(f"{me}-1", me, [file])[0]
        assert first
        uploads.saved(first, f"{me}-file")
        again = uploads.add(f"{me}-2", other, [replace(file, sharing="ALLOWED")])[0]
        assert again and again.sharing == "ALLOWED"
        ref = f"upload/{first.source_id}@{first.revision}"
        with pytest.raises(ManualRequiredError, match="올린 사람이"):
            IntakeNode()(state(ref, run_id=f"run-{me}"))
    finally:
        with connect() as conn:
            # 다시 올린 행이 처음 행을 가리키므로 먼저 지운다
            conn.execute("delete from uploaded_files where uploaded_by = %s", (other,))
            conn.execute("delete from uploaded_files where uploaded_by = %s", (me,))
            conn.execute("delete from users where user_id = any(%s)", ([me, other],))
