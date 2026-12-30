"""문서 ID와 버전을 DB에서 발급한다. 시험용 DB는 CI에만 있다."""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from psycopg import errors

from adapters import documents, migrate
from adapters.db import connect
from adapters.documents import Issued, issue, mark_stored
from common.exceptions import FatalError, ManualRequiredError
from reelforge.contracts.documents import DocumentRef

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
A, B = "a" * 64, "b" * 64


@pytest.fixture
def code() -> Iterator[str]:
    """시험마다 다른 대주제 코드. 주제와 작업 키의 앞에도 붙인다."""
    migrate.run()
    name = "T" + os.urandom(4).hex().upper()
    yield name
    with connect() as conn:
        for table in ("document_version_requests", "document_versions", "document_registry"):
            conn.execute(f"delete from {table} where document_id like %s", (f"TIL-{name}%",))


def rows(code: str, table: str) -> int:
    with connect() as conn:
        query = f"select count(*) from {table} where document_id like %s"
        row = conn.execute(query, (f"TIL-{code}%",)).fetchone()
    assert row
    return int(row[0])


@pytest.mark.parametrize(
    "args",
    [
        ("", "DOC", A, "k"),
        ("Docker", "DOC", A, "k"),
        ("t", "doc", A, "k"),
        ("t", "D-C", A, "k"),
        ("t", "DOC", "A", "k"),
    ]
    + [("t", "DOC", A, "k 1")],
)
def test_bad_request_is_refused(args: tuple[str, str, str, str]) -> None:
    with pytest.raises(FatalError):
        issue(*args)


@needs_db
def test_new_topics_get_the_next_number(code: str) -> None:
    # 앞부분이 같은 다른 코드의 번호는 섞이지 않는다
    other = issue(f"{code.lower()}-c", code + "X", A, f"{code}-3")
    assert other.document_id == f"TIL-{code}X-001"
    first = issue(f"{code.lower()}-a", code, A, f"{code}-1")
    assert first == Issued(f"TIL-{code}-001", 1, "RESERVED", None, A)
    assert issue(f"{code.lower()}-b", code, A, f"{code}-2").document_id == f"TIL-{code}-002"
    assert DocumentRef(document_id=first.document_id, version=first.version).key.endswith("@1")


@needs_db
def test_read_returns_the_version_as_it_is_now(code: str) -> None:
    first = issue(f"{code.lower()}-a", code, A, f"{code}-1")
    assert documents.read(first.document_id, 1) == first
    assert documents.read(first.document_id, 2) is None
    mark_stored(first.document_id, 1, "file-1")
    assert documents.read(first.document_id, 1) == Issued(
        first.document_id, 1, "STORED", "file-1", A
    )


@needs_db
def test_first_stored_returns_the_lowest_stored_version(code: str) -> None:
    topic = f"{code.lower()}-a"
    assert documents.first_stored(f"TIL-{code}-001") is None
    v1 = issue(topic, code, A, f"{code}-1")
    assert documents.first_stored(v1.document_id) is None
    v2 = issue(topic, code, B, f"{code}-2")
    mark_stored(v2.document_id, 2, f"{code}-file-2")
    assert documents.first_stored(v1.document_id) == Issued(
        v1.document_id, 2, "STORED", f"{code}-file-2", B
    )
    mark_stored(v1.document_id, 1, f"{code}-file-1")
    assert documents.first_stored(v1.document_id) == Issued(
        v1.document_id, 1, "STORED", f"{code}-file-1", A
    )


@needs_db
def test_previous_stored_skips_reserved_versions(code: str) -> None:
    topic = f"{code.lower()}-a"
    c = "c" * 64
    v1 = issue(topic, code, A, f"{code}-1")
    issue(topic, code, B, f"{code}-2")
    issue(topic, code, c, f"{code}-3")
    mark_stored(v1.document_id, 1, f"{code}-file-1")
    mark_stored(v1.document_id, 3, f"{code}-file-3")
    assert documents.previous_stored(v1.document_id, 1) is None
    assert documents.previous_stored(v1.document_id, 2) == Issued(
        v1.document_id, 1, "STORED", f"{code}-file-1", A
    )
    assert documents.previous_stored(v1.document_id, 3) == Issued(
        v1.document_id, 1, "STORED", f"{code}-file-1", A
    )
    mark_stored(v1.document_id, 2, f"{code}-file-2")
    assert documents.previous_stored(v1.document_id, 3) == Issued(
        v1.document_id, 2, "STORED", f"{code}-file-2", B
    )


@needs_db
def test_numbers_after_999_do_not_repeat(code: str) -> None:
    with connect() as conn:
        for number in ("999", "1000"):
            conn.execute(
                "insert into document_registry values (%s, %s, %s, 0)",
                (f"TIL-{code}-{number}", f"{code}-{number}", code),
            )
    assert issue(f"{code.lower()}-a", code, A, f"{code}-1").document_id == f"TIL-{code}-1001"


@needs_db
def test_changed_content_gets_a_new_version_and_late_retry_gets_the_old_one(code: str) -> None:
    topic = f"{code.lower()}-a"
    v1 = issue(topic, code, A, f"{code}-1")
    mark_stored(v1.document_id, 1, "file-1")
    same = issue(topic, code, A, f"{code}-same")
    assert (same.version, same.drive_file_id) == (1, "file-1")
    v2 = issue(topic, code, B, f"{code}-2")
    assert v2 == Issued(v1.document_id, 2, "RESERVED", None, B)
    for key in ("1", "same"):
        late = issue(topic, code, A, f"{code}-{key}")
        assert late == Issued(v1.document_id, 1, "STORED", "file-1", A)
    # 예전 내용으로 돌아간 새 요청은 최신 버전과 다르므로 새 버전이다
    assert issue(topic, code, A, f"{code}-3").version == 3
    assert rows(code, "document_versions") == 3


@needs_db
def test_topic_keeps_its_id_when_the_category_changes(code: str) -> None:
    first = issue(f"{code.lower()}-a", code, A, f"{code}-1")
    moved = issue(f"{code.lower()}-a", code + "X", B, f"{code}-2")
    assert (moved.document_id, moved.version) == (first.document_id, 2)


@needs_db
@pytest.mark.parametrize("topic, sha256", [("b", A), ("a", B)])
def test_key_used_for_something_else_changes_nothing(code: str, topic: str, sha256: str) -> None:
    issue(f"{code.lower()}-a", code, A, f"{code}-1")
    with pytest.raises(FatalError):
        issue(f"{code.lower()}-{topic}", code, sha256, f"{code}-1")
    assert rows(code, "document_registry") == rows(code, "document_versions") == 1


@needs_db
def test_same_request_at_once_issues_one_version(code: str) -> None:
    with ThreadPoolExecutor(8) as pool:
        issued = list(
            pool.map(lambda _: issue(f"{code.lower()}-a", code, A, f"{code}-1"), range(8))
        )
    assert set(issued) == {Issued(f"TIL-{code}-001", 1, "RESERVED", None, A)}
    assert rows(code, "document_versions") == rows(code, "document_version_requests") == 1


@needs_db
def test_different_requests_at_once_never_share_a_number(code: str) -> None:
    def new_topic(number: int) -> str:
        return issue(f"{code.lower()}-{number}", code, A, f"{code}-t{number}").document_id

    def new_content(number: int) -> int:
        return issue(f"{code.lower()}-0", code, f"{number:064x}", f"{code}-c{number}").version

    with ThreadPoolExecutor(8) as pool:
        ids = list(pool.map(new_topic, range(8)))
        versions = list(pool.map(new_content, range(8)))
    assert sorted(ids) == [f"TIL-{code}-{number:03d}" for number in range(1, 9)]
    assert sorted(versions) == list(range(2, 10))


@needs_db
def test_retired_topic_is_not_issued_again(code: str) -> None:
    first = issue(f"{code.lower()}-a", code, A, f"{code}-1")
    with connect() as conn:
        query = "update document_registry set retired_at = now() where document_id = %s"
        conn.execute(query, (first.document_id,))
    for key in ("1", "2"):
        with pytest.raises(ManualRequiredError):
            issue(f"{code.lower()}-a", code, A, f"{code}-{key}")
    assert rows(code, "document_version_requests") == 1
    assert issue(f"{code.lower()}-b", code, A, f"{code}-3").document_id == f"TIL-{code}-002"


@needs_db
def test_stored_file_is_not_replaced(code: str) -> None:
    first = issue(f"{code.lower()}-a", code, A, f"{code}-1")
    issue(f"{code.lower()}-a", code, B, f"{code}-2")
    mark_stored(first.document_id, 1, "file-1")
    mark_stored(first.document_id, 1, "file-1")
    for version, file_id in ((1, "file-2"), (3, "file-3"), (2, "")):
        with pytest.raises(FatalError):
            mark_stored(first.document_id, version, file_id)
    assert issue(f"{code.lower()}-a", code, A, f"{code}-1").drive_file_id == "file-1"
    assert issue(f"{code.lower()}-a", code, B, f"{code}-2").status == "RESERVED"


@needs_db
def test_file_belongs_to_one_version(code: str) -> None:
    first = issue(f"{code.lower()}-a", code, A, f"{code}-1")
    issue(f"{code.lower()}-a", code, B, f"{code}-2")
    other = issue(f"{code.lower()}-b", code, A, f"{code}-3")
    mark_stored(first.document_id, 1, f"{code}-file")
    for document_id, version in ((first.document_id, 2), (other.document_id, 1)):
        with pytest.raises(FatalError, match="다른 버전"):
            mark_stored(document_id, version, f"{code}-file")
    mark_stored(first.document_id, 1, f"{code}-file")
    # 거절된 버전은 자기 파일로 저장할 수 있다
    assert issue(f"{code.lower()}-a", code, B, f"{code}-2").status == "RESERVED"
    mark_stored(first.document_id, 2, f"{code}-file-2")


@needs_db
def test_same_file_at_once_is_stored_for_one_version(code: str) -> None:
    topic = f"{code.lower()}-a"
    document_id = [issue(topic, code, f"{n:064x}", f"{code}-{n}") for n in range(8)][0].document_id

    def store(version: int) -> bool:
        try:
            mark_stored(document_id, version, f"{code}-file")
        except FatalError:
            return False
        return True

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(store, range(1, 9))) == 1


@needs_db
def test_failed_issue_leaves_no_number(code: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """요청을 기록하지 못하면 문서 ID와 버전도 남지 않는다."""
    original = documents._version

    def fail(*_: object) -> None:
        raise errors.OutOfMemory

    monkeypatch.setattr(documents, "_version", fail)
    with pytest.raises(Exception, match="OutOfMemory"):
        issue(f"{code.lower()}-a", code, A, f"{code}-1")
    assert rows(code, "document_registry") == 0
    monkeypatch.setattr(documents, "_version", original)
    assert issue(f"{code.lower()}-a", code, A, f"{code}-1").document_id == f"TIL-{code}-001"


@needs_db
def test_legacy_replay_and_revision_stay_on_original_document(code: str) -> None:
    topic = code.lower()
    first = issue(topic, code, A, code, (("old", 1),))
    with connect() as conn:
        conn.execute(
            "update document_registry set source_key = null where document_id = %s",
            (first.document_id,),
        )
    new = issue(topic, code, B, code + "-new", (("old", 1),))
    assert new.document_id != first.document_id and new.version == 1
    assert issue(topic, code, A, code, (("old", 1),)) == first
    revised = issue(topic, code, B, code + "-fix", (("old", 1),), code)
    assert (revised.document_id, revised.version) == (first.document_id, 2)
