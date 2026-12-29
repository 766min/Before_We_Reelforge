"""업로드 기록과 Drive를 가짜로 바꿔 원문 읽기만 본다. 마지막 시험만 진짜 DB를 쓴다."""

import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

import pytest

from adapters import learning_topics, migrate, uploads, users
from adapters.db import connect
from adapters.uploads import NewFile, Source
from common.exceptions import FatalError, ManualRequiredError
from reelforge.raw_topic import LoadTopic
from reelforge.refine_node import read_sources
from reelforge.state import State

REAL_FIND = uploads.find


def source(number: int, **change: Any) -> Source:
    body = f"본문 {number}".encode()
    first = Source(
        source_namespace="upload",
        source_id=f"S{number:02}",
        revision="r1",
        upload_id="up-1",
        file_number=number,
        sha256=sha256(body).hexdigest(),
        status="SAVED",
        drive_file_id=f"file-{number}",
        sharing="ALLOWED",
        sharing_decided_at=None,
        uploaded_by=f"user-{number}",
    )
    return replace(first, **change)


@dataclass
class World:
    rows: dict[str, Source] = field(default_factory=dict)
    opened: list[str] = field(default_factory=list)
    while_reading: Callable[[], None] = lambda: None

    def find(self, namespace: str, source_id: str, revision: str) -> Source | None:
        return self.rows.get(f"{namespace}/{source_id}@{revision}")

    def read_til(self, file_id: str, digest: str, sharing: str) -> str:
        self.opened.append(file_id)
        self.while_reading()
        return f"본문 {file_id.removeprefix('file-')}"

    @property
    def load(self) -> LoadTopic:
        return LoadTopic(
            self,  # type: ignore[arg-type]  # 쓰는 함수만 있다
            category={"volume": "docker"}.__getitem__,
            contributor=lambda user_id: f"{user_id}의 별명",
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    made = World({f"upload/S{n:02}@r1": source(n) for n in (1, 2)})
    monkeypatch.setattr(uploads, "find", made.find)
    return made


def state(*refs: str) -> State:
    return {
        "run_id": "run-1",
        "dedup_key": "run-1",
        "config_rev": "1",
        "topic_id": "volume",
        "source_refs": list(refs),
    }


def test_reads_every_requested_source(world: World) -> None:
    # P01과 P02가 읽은 뒤에 하는 검사까지 통과해야 한다
    topic = read_sources(world.load, state("upload/S02@r1", "upload/S01@r1"))
    assert topic.category == "docker"
    assert [
        (raw.requested, raw.ref.source_id, raw.source.file_number, raw.contributor, raw.body)
        for raw in topic.sources
    ] == [
        ("upload/S02@r1", "S02", 2, "user-2의 별명", "본문 2"),
        ("upload/S01@r1", "S01", 1, "user-1의 별명", "본문 1"),
    ]
    assert {raw.learned for raw in topic.sources} == {"미기재"}


@pytest.mark.parametrize(
    "change",
    [
        {"sharing": "FORBIDDEN"},
        {"sharing": "UNKNOWN"},
        {"status": "PENDING", "drive_file_id": None},
        {"status": "FAILED", "drive_file_id": None},
        {"deleted_at": datetime(2026, 12, 28, tzinfo=UTC)},
    ],
)
def test_one_bad_source_stops_before_reading_any(world: World, change: dict[str, Any]) -> None:
    world.rows["upload/S02@r1"] = source(2, **change)
    with pytest.raises(ManualRequiredError, match="upload/S02@r1"):
        world.load(state("upload/S01@r1", "upload/S02@r1"))
    assert world.opened == []


def test_unregistered_source_stops(world: World) -> None:
    with pytest.raises(ManualRequiredError, match="등록하지 않은"):
        world.load(state("upload/S03@r1"))


@pytest.mark.parametrize("ref", ["", "S01@r1", "upload/S1@r1", "upload/S01", "upload/S01@r1\n"])
def test_malformed_reference_is_refused(world: World, ref: str) -> None:
    with pytest.raises(FatalError, match="형식"):
        world.load(state(ref))


@pytest.mark.parametrize(
    "change",
    [
        {"sharing": "FORBIDDEN"},
        {"drive_file_id": "file-9"},
        {"deleted_at": datetime(2026, 12, 28, tzinfo=UTC)},
    ],
)
def test_change_while_reading_stops(world: World, change: dict[str, Any]) -> None:
    world.while_reading = lambda: world.rows.update({"upload/S01@r1": source(1, **change)})
    with pytest.raises(ManualRequiredError):
        world.load(state("upload/S01@r1", "upload/S02@r1"))


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_forbidding_an_uploaded_file_stops_the_next_read(world: World) -> None:
    """진짜 업로드 기록. 다시 올려도 원문은 하나이고, 금지는 다음에 읽을 때 바로 반영된다."""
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
        again = uploads.add(f"{me}-2", me, [file])[0]
        assert again and (again.source_id, again.upload_id) == (first.source_id, f"{me}-1")
        ref = f"upload/{first.source_id}@{first.revision}"
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(uploads, "find", REAL_FIND)
            (raw,) = world.load(state(ref)).sources
            assert (raw.source.upload_id, raw.source.sha256) == (f"{me}-1", file.sha256)
            uploads.add(f"{me}-3", me, [replace(file, sharing="FORBIDDEN")])
            with pytest.raises(ManualRequiredError, match="공유가 허용되지"):
                world.load(state(ref))
    finally:
        with connect() as conn:
            conn.execute("delete from uploaded_files where uploaded_by = %s", (me,))
            conn.execute("delete from users where user_id = %s", (me,))


def default_load(world: World) -> LoadTopic:
    return LoadTopic(
        world,  # type: ignore[arg-type]  # 쓰는 함수만 있다
        category={"volume": "docker"}.__getitem__,
    )


def test_default_contributor_reads_name_and_normalizes_whitespace(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def fake_name_of(user_id: str) -> str | None:
        seen.append(user_id)
        return "  서인   개발자  "

    monkeypatch.setattr(users, "name_of", fake_name_of)
    (raw,) = default_load(world)(state("upload/S01@r1")).sources
    assert seen == ["user-1"]
    assert raw.contributor == "서인 개발자"


def test_missing_contributor_name_stops_before_reading_any(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    names: dict[str, str | None] = {"user-1": "첫번째", "user-2": None}
    monkeypatch.setattr(users, "name_of", names.get)
    with pytest.raises(
        ManualRequiredError, match="원문 작성자의 이름이 등록되지 않았습니다"
    ) as err:
        default_load(world)(state("upload/S01@r1", "upload/S02@r1"))
    assert "user-2" not in str(err.value)
    assert world.opened == []


@pytest.mark.parametrize("bad", ["a@b.co", "user@example.com", "팀원 user@example.com"])
def test_email_in_contributor_name_is_blocked_without_leaking(
    world: World, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    monkeypatch.setattr(users, "name_of", lambda user_id: bad)
    with pytest.raises(ManualRequiredError, match="작성자 이름에 쓸 수 없는 값이 있습니다") as err:
        default_load(world)(state("upload/S01@r1"))
    assert bad not in str(err.value)
    assert world.opened == []


@pytest.mark.parametrize(
    "bad", ["user@example.com", "", "   ", "가", "가" * 21, "서인\x00", "서인\x1b"]
)
def test_custom_contributor_is_also_validated_before_reading(world: World, bad: str) -> None:
    loader = LoadTopic(
        world,  # type: ignore[arg-type]  # 쓰는 함수만 있다
        category={"volume": "docker"}.__getitem__,
        contributor=lambda user_id: bad,
    )
    with pytest.raises(ManualRequiredError, match="작성자 이름에 쓸 수 없는 값이 있습니다") as err:
        loader(state("upload/S01@r1"))
    if bad.strip():
        assert bad not in str(err.value)
    assert world.opened == []


@pytest.mark.parametrize("blank_user", ["", "   "])
def test_name_of_blank_user_id_returns_none_without_db(
    monkeypatch: pytest.MonkeyPatch, blank_user: str
) -> None:
    monkeypatch.setattr(users, "connect", lambda: pytest.fail("DB를 열면 안 된다"))
    assert users.name_of(blank_user) is None


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_users_name_of_and_load_topic_contributor_with_real_db(world: World) -> None:
    """실제 users.name만 읽어 작성자에 넣고 이메일은 읽지도 내보내지도 않는다."""
    me = "user-" + os.urandom(4).hex()
    email = f"{me}@example.com"
    nickname = f"별명{os.urandom(3).hex()}"
    file = NewFile("til.md", f"{me} 본문".encode(), "ALLOWED")
    migrate.run()
    assert users.name_of(f"missing-{me}") is None
    assert users.name_of("   ") is None
    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
            (me, email, me),
        )
    try:
        first = uploads.add(f"{me}-1", me, [file])[0]
        assert first
        uploads.saved(first, f"{me}-file")
        ref = f"upload/{first.source_id}@{first.revision}"
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(uploads, "find", REAL_FIND)
            assert users.name_of(me) is None
            with pytest.raises(
                ManualRequiredError, match="원문 작성자의 이름이 등록되지 않았습니다"
            ) as err:
                default_load(world)(state(ref))
            assert email not in str(err.value)
            assert me not in str(err.value)
            assert world.opened == []

            assert users.set_role(me, "USER") is True
            assert users.set_name(me, nickname) is True
            assert users.name_of(me) == nickname
            topic = default_load(world)(state(ref))
            (raw,) = topic.sources
            assert raw.contributor == nickname
            assert email not in topic.model_dump_json()
    finally:
        with connect() as conn:
            conn.execute("delete from uploaded_files where uploaded_by = %s", (me,))
            conn.execute("delete from role_changes where user_id = %s", (me,))
            conn.execute("delete from users where user_id = %s", (me,))


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_legacy_invalid_name_blocks_then_recovers_after_fix(world: World) -> None:
    """기존에 잘못 저장된 이메일형 이름은 차단하고, 관리자 정정 후에만 정제를 재개한다."""
    me = "user-" + os.urandom(4).hex()
    admin = "admin-" + os.urandom(4).hex()
    email = f"{me}@example.com"
    legacy_name = f"{os.urandom(3).hex()}@a.co"
    nickname = f"별명{os.urandom(3).hex()}"
    file = NewFile("til.md", f"{me} 본문".encode(), "ALLOWED")
    migrate.run()
    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, role, google_sub, name)"
            " values (%s, %s, 'USER', %s, %s)",
            (me, email, me, legacy_name),
        )
        conn.execute(
            "insert into users (user_id, email, role, google_sub) values (%s, %s, 'ADMIN', %s)",
            (admin, f"{admin}@example.com", admin),
        )
    try:
        first = uploads.add(f"{me}-1", me, [file])[0]
        assert first
        uploads.saved(first, f"{me}-file")
        ref = f"upload/{first.source_id}@{first.revision}"
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(uploads, "find", REAL_FIND)
            with pytest.raises(
                ManualRequiredError, match="작성자 이름에 쓸 수 없는 값이 있습니다"
            ) as err:
                default_load(world)(state(ref))
            assert legacy_name not in str(err.value)
            assert email not in str(err.value)
            assert world.opened == []

            assert users.fix_invalid_name(me, nickname, admin_id=admin) is True
            topic = default_load(world)(state(ref))
            (raw,) = topic.sources
            assert raw.contributor == nickname
            serialized = topic.model_dump_json()
            assert legacy_name not in serialized
            assert email not in serialized
    finally:
        with connect() as conn:
            conn.execute("delete from uploaded_files where uploaded_by = %s", (me,))
            conn.execute("delete from users where user_id in (%s, %s)", (me, admin))


def test_linked_topic_loads_registered_question_and_checks_latest_and_changes(world: World) -> None:
    registered = learning_topics.Topic("topic-1", "볼륨은 왜 남나요?", "docker")
    s1 = source(1, topic_id="topic-1")
    s2 = source(2, topic_id="topic-1")
    rows = {"upload/S01@r1": s1, "upload/S02@r1": s2}
    latest_rows = {"S01": s1, "S02": s2}
    topics_db = {"topic-1": registered}

    def make_loader() -> LoadTopic:
        return LoadTopic(
            world,  # type: ignore[arg-type]
            category=lambda tid: "docker",
            contributor=lambda uid: f"{uid}의 별명",
            find_source=lambda ns, sid, rev: rows.get(f"{ns}/{sid}@{rev}"),
            find_latest=latest_rows.get,
            find_topic=lambda tid: topics_db[tid],
        )

    topic_state: State = {
        "run_id": "run-1",
        "dedup_key": "run-1",
        "config_rev": "1",
        "topic_id": "topic-1",
        "source_refs": ["upload/S01@r1", "upload/S02@r1"],
    }
    loaded = make_loader()(topic_state)
    assert loaded.question == "볼륨은 왜 남나요?"
    world.opened.clear()

    # 혼합(연결 + 미연결) 차단
    rows["upload/S02@r1"] = source(2, topic_id=None)
    with pytest.raises(ManualRequiredError, match="질문 연결"):
        make_loader()(topic_state)
    assert world.opened == []

    # 다른 topic_id 차단
    rows["upload/S02@r1"] = source(2, topic_id="topic-2")
    with pytest.raises(ManualRequiredError, match="질문이나 최신 판본"):
        make_loader()(topic_state)
    assert world.opened == []

    # 최신 판본이 아니면 차단
    rows["upload/S02@r1"] = s2
    latest_rows["S02"] = source(2, revision="r2", topic_id="topic-1")
    with pytest.raises(ManualRequiredError, match="질문이나 최신 판본"):
        make_loader()(topic_state)
    assert world.opened == []

    # 대주제 불일치 차단
    latest_rows["S02"] = s2
    topics_db["topic-1"] = learning_topics.Topic("topic-1", "질문", "testing")
    with pytest.raises(ManualRequiredError, match="질문 연결"):
        make_loader()(topic_state)
    assert world.opened == []

    # 본문을 읽는 사이에 질문이 바뀌면 차단
    topics_db["topic-1"] = registered
    world.while_reading = lambda: topics_db.update(
        {"topic-1": learning_topics.Topic("topic-1", "바뀐 질문?", "docker")}
    )
    with pytest.raises(ManualRequiredError, match="업로드 기록이 바뀌었습니다"):
        make_loader()(topic_state)
