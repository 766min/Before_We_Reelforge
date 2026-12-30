"""DB 두 개가 Notion 하나를 같이 쓸 때의 원문 Document ID. DB는 진짜고 Drive와 Notion은 가짜다."""

import os
from collections.abc import Callable, Iterator
from typing import Any, cast

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from test_til_rows import Drive, Notion, World, page, source_id  # type: ignore[import-not-found]

import check_source_ids
from adapters import migrate, resources, run_records, uploads
from adapters import notion as notion_adapter
from adapters.db import connect
from check_source_ids import check_source, sources
from common.exceptions import FatalError, ManualRequiredError
from reelforge import til_documents

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
LEGACY = "SRC::upload::S01"
# docs/database.md의 승인 후 복구 SQL
RECOVERY = (
    "delete from external_resources where status = 'UNKNOWN' and external_id is null"
    " and operation_key = %s"
)


class ReadableDrive(Drive):  # type: ignore[misc]
    def read_til(self, file_id: str, sha256: str, sharing: str) -> str:
        return "원문"  # 해시 대조는 DriveFiles의 시험이 맡는다


class SharedNotion(Notion):  # type: ignore[misc]
    """NotionRecords.create처럼 같은 키의 행이 있으면 만들지 않고 내용을 대조한다."""

    def create(self, database: str, values: dict[str, Any], **options: Any) -> Any:
        key = {name: values[name] for name in ("Document ID", "Version")}
        for row in self.made:
            if key.items() <= row.items():
                return notion_adapter._same_content(cast(Any, database), row, values)
        return super().create(database, values, **options)


@pytest.fixture
def two(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[int], World]]:
    """원문 번호가 S01부터 시작하는 새 DB 두 개. 돌려준 함수로 쓸 DB를 고른다."""
    base = os.environ["DATABASE_URL"]
    names = [f"bef111_{os.urandom(4).hex()}" for _ in range(2)]
    urls = [make_conninfo(base, dbname=name) for name in names]
    notion, drive = SharedNotion(), ReadableDrive()
    worlds: list[World] = []
    with psycopg.connect(base, autocommit=True) as admin:
        for name in names:
            admin.execute(f"create database {name}")
        try:
            for url in urls:
                monkeypatch.setenv("DATABASE_URL", url)
                migrate.run()
                me = "user-" + os.urandom(4).hex()
                with connect() as conn:
                    conn.execute(
                        "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
                        (me, f"{me}@example.com", me),
                    )
                run_records.set_status(me, "DRAFT")
                world = World(me)
                world.notion, world.drive = notion, drive
                worlds.append(world)

            def use(number: int) -> World:
                monkeypatch.setenv("DATABASE_URL", urls[number])
                return worlds[number]

            yield use
        finally:
            monkeypatch.setenv("DATABASE_URL", base)
            for name in names:
                admin.execute(f"drop database if exists {name} with (force)")


def raw_ids(world: World) -> list[str]:
    return [row["Document ID"] for row in world.rows("RAW")]


def old_code(world: World, source: uploads.Source, topic: str = "old") -> None:
    """이 변경 전처럼 `SRC::upload::S01`로 등록한다."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            til_documents,
            "source_document_id",
            lambda reader, namespace, source_id: f"SRC::{namespace}::{source_id}",
        )
        world.register(world.document(source, topic=topic))


@pytest.mark.parametrize("same_bytes", [False, True])
def test_same_source_number_from_two_databases_makes_two_rows(
    two: Callable[[int], World], same_bytes: bool
) -> None:
    ids, refs = [], []
    for number in (0, 1):
        world = two(number)
        name = f"{world.me}-upload"
        content = b"same" if same_bytes else name.encode()
        (source,) = uploads.add(name, world.me, [uploads.NewFile("a.md", content, "ALLOWED")])
        assert source and source.source_id == "S01"
        uploads.saved(source, f"{name}-file")
        refs.append(world.document(source))
        world.register(refs[-1])
        ids.append(raw_ids(world)[-1])
        if number == 0:
            first_row = dict(world.rows("RAW")[0])

    assert len(set(ids)) == 2 and all(made.startswith(f"{LEGACY}::") for made in ids)
    assert world.rows("RAW")[0] == first_row
    count = len(world.notion.made)
    for number in (0, 1):
        two(number).register(refs[number])
    assert len(world.notion.made) == count


def test_source_registered_under_the_old_id_keeps_it(two: Callable[[int], World]) -> None:
    world = two(0)
    first = world.source()
    old_code(world, first)
    count = len(world.notion.made)

    second = world.source(first)
    world.register(world.document(second, topic="b"))

    assert raw_ids(world) == [LEGACY, LEGACY]
    assert len(world.notion.made) == count + 2  # r2 원문과 새 정제본만
    assert world.row(LEGACY, 2)["Previous Version"] == [page(world.row(LEGACY, 1))]


def test_unsent_old_record_does_not_keep_the_old_id(two: Callable[[int], World]) -> None:
    world = two(0)
    source = world.source()
    resources.claim("notion", "documents", LEGACY, 1, content_hash="a" * 64)

    world.register(world.document(source))

    assert raw_ids(world)[0].startswith(f"{LEGACY}::")


def test_collision_waits_for_a_person_then_recovers(two: Callable[[int], World]) -> None:
    other = two(0)
    old_code(other, other.source())
    theirs = dict(other.row(LEGACY, 1))
    world = two(1)
    source = world.source()
    with pytest.raises((FatalError, ManualRequiredError)):  # 실제 P04
        old_code(world, source)
    ref = world.document(source, topic="b")
    count = len(world.notion.made)

    with pytest.raises(ManualRequiredError, match="사람이 확인"):
        world.register(ref)

    # 진단은 아무것도 바꾸지 않는다
    def ledger() -> list[tuple[Any, ...]]:
        with connect() as conn:
            return conn.execute("select * from external_resources order by 1").fetchall()

    before = ledger(), [dict(row) for row in world.notion.made]
    (found,) = sources()
    ok, lines = check_source(cast(Any, world.notion), cast(Any, world.drive), found)
    assert not ok and "UNKNOWN, Notion 다른 파일의 행" in "\n".join(lines)
    assert (ledger(), world.notion.made) == before

    # 승인 후 복구: 이 DB의 옛 ID 작업 기록만 지운다
    with connect() as conn:
        conn.execute(
            RECOVERY,
            (f"notion:documents:{LEGACY}:v1",),
        )
    world.register(ref)

    assert world.row(LEGACY, 1) == theirs
    assert len(world.notion.made) == count + 2
    (found,) = sources()
    ok, lines = check_source(cast(Any, world.notion), cast(Any, world.drive), found)
    assert ok, lines


def test_recovery_keeps_the_record_of_our_own_changed_row(two: Callable[[int], World]) -> None:
    world = two(0)
    source = world.source()
    old_code(world, source)
    world.row(LEGACY, 1)["Drive File ID"] = "changed-by-someone"
    with pytest.raises(ManualRequiredError):
        world.register(world.document(source, topic="b"))  # 기록이 UNKNOWN이 된다
    count = len(world.notion.made)

    (found,) = sources()
    ok, lines = check_source(cast(Any, world.notion), cast(Any, world.drive), found)
    assert not ok and "UNKNOWN(페이지 ID 있음), Notion 다른 파일의 행" in "\n".join(lines)
    with connect() as conn:
        assert conn.execute(RECOVERY, (f"notion:documents:{LEGACY}:v1",)).rowcount == 0
    with pytest.raises(ManualRequiredError, match="사람이 확인"):
        world.register(world.document(source, topic="c"))
    assert len(world.notion.made) == count


def test_row_without_its_ledger_record_is_reported(two: Callable[[int], World]) -> None:
    world = two(0)
    source = world.source()
    old_code(world, source)
    with connect() as conn:
        conn.execute("delete from external_resources where provider = 'notion'")

    (found,) = sources()
    ok, _ = check_source(cast(Any, world.notion), cast(Any, world.drive), found)

    assert not ok


def test_check_script_connections_cannot_write(
    two: Callable[[int], World], monkeypatch: pytest.MonkeyPatch
) -> None:
    two(0)
    monkeypatch.setenv("PGOPTIONS", "")  # main이 바꾼 값을 시험 뒤에 되돌린다
    monkeypatch.setattr(check_source_ids, "NotionRecords", lambda: None)
    monkeypatch.setattr(check_source_ids, "DriveFiles", lambda: None)
    monkeypatch.setattr(check_source_ids, "sources", lambda only: [])

    assert check_source_ids.main([]) == 0
    with pytest.raises(FatalError, match="ReadOnlySqlTransaction"), connect() as conn:
        conn.execute("delete from external_resources")


@pytest.mark.parametrize(
    ("revision", "column", "value"),
    [
        (2, "external_id", "f" * 32),
        (2, "parent_id", "other-data-source"),
        (2, "content_hash", "b" * 64),
        (1, "external_id", "f" * 32),  # r2의 이전 판본 연결이 달라진다
    ],
)
def test_check_reports_what_registration_would_reject(
    two: Callable[[int], World], revision: int, column: str, value: str
) -> None:
    world = two(0)
    first = world.source()
    second = world.source(first)
    world.register(world.document(second))
    records, files = cast(Any, world.notion), cast(Any, world.drive)
    assert all(check_source(records, files, source)[0] for source in sources())
    key = f"notion:documents:{source_id(first)}:v{revision}"
    with connect() as conn:
        conn.execute(
            f"update external_resources set {column} = %s where operation_key = %s", (value, key)
        )
    before = resources.read(key)

    assert not check_source(records, files, sources()[-1])[0]
    assert resources.read(key) == before


def test_check_script_fails_for_a_source_it_cannot_find(
    two: Callable[[int], World],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = two(0)
    world.source()
    monkeypatch.setenv("PGOPTIONS", "")
    monkeypatch.setattr(check_source_ids, "NotionRecords", lambda: world.notion)
    monkeypatch.setattr(check_source_ids, "DriveFiles", lambda: world.drive)

    assert check_source_ids.main(["S01"]) == 0
    assert check_source_ids.main(["S01", "S99"]) == 1
    assert "S99: 이 DB에 없는 원문 ID" in capsys.readouterr().out


def test_unsaved_source_without_a_finished_record_is_not_reported(
    two: Callable[[int], World],
) -> None:
    world = two(0)
    world.source(save=False)

    (found,) = sources()
    ok, lines = check_source(cast(Any, world.notion), cast(Any, world.drive), found)

    assert ok, lines
