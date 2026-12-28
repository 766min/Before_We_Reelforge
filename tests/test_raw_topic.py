"""업로드 기록과 Drive를 가짜로 바꿔 원문 읽기만 본다. 마지막 시험만 진짜 DB를 쓴다."""

import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from hashlib import sha256
from typing import Any

import pytest

from adapters import migrate, uploads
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


@pytest.mark.parametrize("change", [{"sharing": "FORBIDDEN"}, {"drive_file_id": "file-9"}])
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
