"""업로드 결과와 공유 여부 저장. docs/schema.md 7절의 업로드 사례를 따른다. DB는 CI에만 있다."""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from adapters import migrate
from adapters.db import connect
from adapters.uploads import (
    NOT_MARKDOWN,
    NOT_SAVED,
    NewFile,
    Result,
    Source,
    add,
    failed,
    find,
    results,
    saved,
)
from common.exceptions import FatalError
from ports.files import Sharing
from reelforge.contracts.documents import SourceRef
from reelforge.preflight import TilPreflight

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


@pytest.fixture
def me() -> Iterator[str]:
    """시험마다 다른 사람. 업로드 ID와 본문의 앞에도 붙인다."""
    migrate.run()
    name = "user-" + os.urandom(4).hex()
    people = [name, f"{name}-other"]
    with connect() as conn:
        for person in people:
            conn.execute(
                "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
                (person, f"{person}@example.com", person),
            )
    yield name
    with connect() as conn:
        # 다시 올린 행이 처음 행을 가리키므로 한꺼번에 지운다
        conn.execute("delete from uploaded_files where uploaded_by = any(%s)", (people,))
        conn.execute("delete from users where user_id = any(%s)", (people,))


def md(me: str, sharing: Sharing = "ALLOWED", name: str = "til.md", body: str = "본문") -> NewFile:
    return NewFile(name, f"{me} {body}".encode(), sharing)


def upload(me: str, number: int, *files: NewFile, by: str = "") -> Source:
    source = add(f"{me}-{number}", by or me, list(files))[0]
    assert source
    return source


def test_each_file_gets_its_own_result(me: str) -> None:
    files = [md(me), NewFile("메모.pdf", b"x", "ALLOWED"), md(me, name="B.MD", body="다른 글")]
    first, pdf, second = add(f"{me}-1", me, files)
    assert first and second and pdf is None
    assert first.source_id != second.source_id
    SourceRef(
        source_namespace=first.source_namespace,
        source_id=first.source_id,
        revision=first.revision,
        location="1행",
    )
    saved(first, f"{me}-file")
    failed(second)
    assert results(f"{me}-1", me) == [
        Result(1, "til.md", "SAVED", None),
        Result(2, "메모.pdf", "FAILED", NOT_MARKDOWN),
        Result(3, "B.MD", "FAILED", NOT_SAVED),
    ]
    assert results(f"{me}-1", f"{me}-other") == []

    found = find(first.source_namespace, first.source_id, first.revision)
    assert found == replace(first, status="SAVED", drive_file_id=f"{me}-file")
    assert found.sharing_decided_at and found.sharing_decided_at.tzinfo
    assert found.sharing_decided_by == me
    assert find(first.source_namespace, first.source_id, "r2") is None


def test_same_request_does_not_add_files(me: str) -> None:
    files = [md(me), md(me), NewFile("a.txt", b"", "UNKNOWN")]
    assert add(f"{me}-1", me, files) == add(f"{me}-1", me, files)
    assert len(results(f"{me}-1", me)) == 3
    for user, changed in [(f"{me}-other", files), (me, files[:2]), (me, [md(me, body="고침")])]:
        with pytest.raises(FatalError, match="같은 업로드 ID"):
            add(f"{me}-1", user, changed)
    assert len(results(f"{me}-1", me)) == 3


@pytest.mark.parametrize(
    ("before", "again", "after"),
    [
        ("ALLOWED", "FORBIDDEN", "FORBIDDEN"),
        ("FORBIDDEN", "ALLOWED", "FORBIDDEN"),
        ("UNKNOWN", "ALLOWED", "ALLOWED"),
        ("UNKNOWN", "FORBIDDEN", "FORBIDDEN"),
        ("ALLOWED", "UNKNOWN", "ALLOWED"),
    ],
)
def test_uploading_again_never_lifts_a_ban(
    me: str, before: Sharing, again: Sharing, after: Sharing
) -> None:
    first = upload(me, 1, md(me, before))
    assert (first.sharing, first.sharing_decided_at is None) == (before, before == "UNKNOWN")
    assert first.sharing_decided_by == (None if before == "UNKNOWN" else me)
    second = upload(me, 2, md(me, again), by=f"{me}-other")
    assert second.sharing == after
    assert second.sharing_decided_by == (me if after == before else f"{me}-other")
    assert (second.source_id, second.upload_id) == (first.source_id, first.upload_id)
    with connect() as conn:
        row = conn.execute(
            "select sharing_decided_by from uploaded_files where upload_id = %s", (f"{me}-1",)
        ).fetchone()
    assert row == (me if after == before else f"{me}-other",)


def test_first_uploader_can_confirm_what_another_person_allowed(me: str) -> None:
    other = f"{me}-other"
    check = TilPreflight(frozenset({("ai", "project")}))
    seen = []
    steps: list[tuple[str, Sharing]] = [
        *((me, "UNKNOWN"), (other, "ALLOWED"), (me, "ALLOWED")),
        *((other, "ALLOWED"), (other, "FORBIDDEN"), (me, "ALLOWED")),
    ]
    for number, (user, sharing) in enumerate(steps, start=1):
        source = upload(me, number, md(me, sharing), by=user)
        saved(source, f"{me}-file")
        ref = SourceRef(
            source_namespace=source.source_namespace,
            source_id=source.source_id,
            revision=source.revision,
            location="1행",
        )
        sent = check.refine("{}", sources=(ref,), service="ai", project="project")
        seen.append((source.sharing_decided_by, sent.checks[0].sharing_ok))
    # 외부 AI로는 처음 올린 사람이 허용한 동안에만 보낼 수 있고, 금지는 풀리지 않는다
    assert seen == [
        *((None, False), (other, False), (me, True)),
        *((me, True), (other, False), (other, False)),
    ]


@pytest.mark.parametrize("order", [("ALLOWED", "FORBIDDEN"), ("FORBIDDEN", "ALLOWED")])
def test_same_file_twice_in_one_upload_shows_the_final_decision(
    me: str, order: tuple[Sharing, Sharing]
) -> None:
    first, second = add(f"{me}-1", me, [md(me, sharing) for sharing in order])
    assert first and first.sharing == "FORBIDDEN"
    assert first == second == find(first.source_namespace, first.source_id, first.revision)


def test_failed_save_is_finished_by_uploading_again(me: str) -> None:
    failed(upload(me, 1, md(me)))
    again = upload(me, 2, md(me), by=f"{me}-other")
    assert again.drive_file_id is None
    failed(again)
    for number, user in [(1, me), (2, f"{me}-other")]:
        assert results(f"{me}-{number}", user) == [Result(1, "til.md", "FAILED", NOT_SAVED)]
    for _ in range(2):
        saved(again, f"{me}-file")
    failed(again)  # 늦게 온 실패
    upload(me, 3, md(me))
    for number, user in [(1, me), (2, f"{me}-other"), (3, me)]:
        assert results(f"{me}-{number}", user) == [Result(1, "til.md", "SAVED", None)]


def test_drive_file_belongs_to_one_source(me: str) -> None:
    first, second = upload(me, 1, md(me)), upload(me, 2, md(me, body="다른 글"))
    saved(first, f"{me}-file")
    with pytest.raises(FatalError, match="다른 파일로 저장"):
        saved(first, f"{me}-file2")
    with pytest.raises(FatalError, match="이미 쓴 Drive"):
        saved(second, f"{me}-file")


def test_uploading_at_once_registers_one_source(me: str) -> None:
    with ThreadPoolExecutor(8) as pool:
        same = list(pool.map(lambda n: upload(me, n, md(me)).source_id, range(8)))
        other = list(pool.map(lambda n: upload(me, n, md(me, body=str(n))).source_id, range(8, 16)))
    assert len(set(same)) == 1
    assert len({*same, *other}) == 9
